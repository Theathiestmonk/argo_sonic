import rclpy
from rclpy.node import Node
from action_msgs.srv import CancelGoal
from geometry_msgs.msg import Twist, TransformStamped
from nav_msgs.msg import Odometry
from sensor_msgs.msg import Range
from std_msgs.msg import Bool, Float32MultiArray
from tf2_ros import TransformBroadcaster
import serial
import math
import time
import signal

# Nominal radius of the 7 in diameter tyres (not yet tape-calibrated).
WHEEL_RADIUS    = 0.0889
WHEEL_BASE      = 0.41
POLE_PAIRS      = 15
TICKS_PER_REV   = POLE_PAIRS * 6   # 90 ticks/rev (15 pole pairs x 6 Hall edges)
METERS_PER_TICK = (2 * math.pi * WHEEL_RADIUS) / TICKS_PER_REV

# IMU complementary filter ? how much to trust IMU gyro vs wheel odometry for angle
# 0.0 = 100% wheels,  1.0 = 100% IMU,  0.95 = recommended
IMU_ALPHA = 0.95
STILL_SECONDS  = 1.0    # wheels still this long before the robot counts as parked
STILL_GYRO_MAX = 0.05   # rad/s; a faster reading means it really is turning
BIAS_TAU       = 5.0    # s; how quickly the resting bias estimate follows

# Manual override
TELEOP_HOLD_S = 1.0   # s; autonomy stays blocked at least this long after the last teleop message
AUTO_QUIET_S  = 0.5   # s; and until autonomy has sent no motion for this long

# Velocity limits
VMAX   = 3.0    # m/s – cap wheel speed (raised for teleop; nav2 vx_max is still 0.5; firmware DAC_MAX=135 is the real ceiling)


class SerialBridge(Node):
    def __init__(self):
        super().__init__('serial_bridge')

        self.declare_parameter('port', '/dev/esp32')
        self.declare_parameter('baud', 115200)
        self.declare_parameter('forward_only', False)
        self.declare_parameter('left_tick_scale', 1.0)
        self.declare_parameter('disable_tank_turns', False)
        # Default True: the MPU6050 is mounted such that a left (CCW) turn reads
        # negative (verified 2026-11-12 by hand-turning left: gyro integrated -102 deg).
        # Can't remount it, so the sign is corrected here.
        self.declare_parameter('imu_flip_z', True)
        # Per-wheel direction flip for a motor wired/mounted backwards — flips
        # the RPM sent to the ESP32 AND the sign of that wheel's encoder ticks
        # (ticks are signed by real rotation direction, so a reversed motor
        # also counts backwards; odometry must see forward as positive).
        self.declare_parameter('invert_left', False)
        # Default True: right motor spins opposite to left after the Oct-2026 rebuild.
        self.declare_parameter('invert_right', True)
        # Swap which end is the front: forward/back reverse, turning is unchanged.
        self.declare_parameter('reverse_drive', False)
        self.reverse_drive = self.get_parameter('reverse_drive').value
        port = self.get_parameter('port').value
        baud = self.get_parameter('baud').value
        self.forward_only       = self.get_parameter('forward_only').value
        self.left_tick_scale    = self.get_parameter('left_tick_scale').value
        self.disable_tank_turns = self.get_parameter('disable_tank_turns').value
        self.imu_flip_z         = self.get_parameter('imu_flip_z').value
        # True turn / gyro-reported turn; measure by rotating the robot 10 times.
        self.declare_parameter('gyro_scale', 1.0)
        self.gyro_scale         = self.get_parameter('gyro_scale').value
        self._gyro_bias         = 0.0   # residual MPU6050 bias, learned at rest
        self._still_time        = 0.0   # seconds with no encoder tick and no turn
        self.invert_left        = self.get_parameter('invert_left').value
        self.invert_right       = self.get_parameter('invert_right').value

        if self.forward_only:
            self.get_logger().info('forward_only=true: reverse commands blocked')
        if self.left_tick_scale != 1.0:
            self.get_logger().info(f'left_tick_scale={self.left_tick_scale:.3f} (odometry only)')
        if self.disable_tank_turns:
            self.get_logger().info('disable_tank_turns=true')

        self.ser = None
        max_attempts = 5
        for attempt in range(max_attempts):
            try:
                self.ser = serial.Serial(port, baud, timeout=0.05)
                time.sleep(2.0)
                self.ser.reset_input_buffer()
                self.get_logger().info(f'Connected to ESP32 on {port}')
                break
            except serial.SerialException as e:
                if attempt < max_attempts - 1:
                    wait_time = min(2 ** attempt, 8)  # exponential backoff: 1s, 2s, 4s, 8s, 8s
                    self.get_logger().warn(
                        f'Attempt {attempt + 1}/{max_attempts}: Cannot open {port}: {e} — '
                        f'retrying in {wait_time}s (device may still be initializing)')
                    time.sleep(wait_time)
                else:
                    self.get_logger().error(f'Failed to connect to ESP32 on {port} after {max_attempts} attempts: {e}')
                    raise

        self.odom_pub       = self.create_publisher(Odometry, '/odom', 10)
        # Per-wheel measured speed (m/s) — /odom's twist.linear.x/angular.z
        # only carries the combined chassis velocity, not each wheel
        # individually; dashboard telemetry wants both sides separately.
        self.wheel_speed_pub = self.create_publisher(Float32MultiArray, '/wheel_speeds', 10)
        self.tf_broadcaster = TransformBroadcaster(self)
        # /cmd_vel is autonomy (safety shield), /cmd_vel_teleop is the operator.
        # Teleop always wins and cancels the active Nav2 goal.
        self.cmd_sub        = self.create_subscription(
            Twist, '/cmd_vel', self.auto_cmd_cb, 10)
        self.teleop_sub     = self.create_subscription(
            Twist, '/cmd_vel_teleop', self.teleop_cmd_cb, 10)
        self._override        = False
        self._last_teleop     = 0.0
        self._last_auto_move  = 0.0
        self._last_cancel     = 0.0
        self._cancel_clients  = [
            self.create_client(CancelGoal, f'/{name}/_action/cancel_goal')
            for name in ('navigate_to_pose', 'navigate_through_poses')
        ]

        # Ultrasonic Range publishers ? FL, FR, BL, BR
        _us_names = ['front_left', 'front_right', 'back_left', 'back_right']
        self._us_frame_ids = ['us_fl', 'us_fr', 'us_bl', 'us_br']
        self._us_pubs = [
            self.create_publisher(Range, f'/us/{n}', 10) for n in _us_names
        ]

        # Light relay on a back ultrasonic echo pin (GPIO5 = back-left slot,
        # GPIO17 = back-right slot). std_msgs/Bool: true = light on. Not tied to
        # the cmd_vel watchdog, so the light stays as set when driving stops.
        self.create_subscription(
            Bool, '/light/gpio5', lambda m: self._set_light(5, m.data), 10)
        self.create_subscription(
            Bool, '/light/gpio17', lambda m: self._set_light(17, m.data), 10)

        # Auto light: on as soon as the bridge is up, off when it shuts down.
        # Set auto_light_gpio to 0 to disable (then drive it via /light/gpio17).
        self.declare_parameter('auto_light_gpio', 17)
        # Relay wiring is inverted vs the firmware's "1 = light on": the light
        # went OFF when ON was sent. Flip the level here (no reflash needed).
        self.declare_parameter('light_invert', True)
        self._light_invert = bool(self.get_parameter('light_invert').value)
        self._auto_light = int(self.get_parameter('auto_light_gpio').value)
        if self._auto_light:
            self._set_light(self._auto_light, True)

        self.x          = 0.0
        self.y          = 0.0
        self.theta      = 0.0
        self.prev_left  = None
        self.prev_right = None
        self._bad_tick_streak = 0
        self._rx_buf = b''
        self.last_time  = self.get_clock().now()
        self.last_cmd        = self.get_clock().now()
        self._last_watchdog_stop = False
        self._out_rpm_l = 0.0   # last RPM actually sent (used for direction-change ramp)
        self._out_rpm_r = 0.0
        self._RPM_RAMP  = 5.0   # RPM per cmd_cb call when stepping through zero

        self.create_timer(0.02, self.publish_tf)
        self.create_timer(0.01, self.read_serial)
        self.create_timer(0.10, self.watchdog)

        self.get_logger().info('SerialBridge ready (RPM mode).')

    def _set_light(self, gpio: int, on: bool):
        try:
            level = (not on) if self._light_invert else on
            self.ser.write(f"L{gpio} {1 if level else 0}\n".encode())
            self.ser.flush()
            self.get_logger().info(f'light gpio{gpio} -> {"ON" if on else "OFF"}')
        except serial.SerialException as e:
            self.get_logger().error(f'Light write error: {e}')

    def publish_tf(self):
        now = self.get_clock().now()
        qz  = math.sin(self.theta / 2.0)
        qw  = math.cos(self.theta / 2.0)
        tf = TransformStamped()
        tf.header.stamp    = now.to_msg()
        tf.header.frame_id = 'odom'
        tf.child_frame_id  = 'base_footprint'
        tf.transform.translation.x = self.x
        tf.transform.translation.y = self.y
        tf.transform.translation.z = 0.0
        tf.transform.rotation.x    = 0.0
        tf.transform.rotation.y    = 0.0
        tf.transform.rotation.z    = qz
        tf.transform.rotation.w    = qw
        self.tf_broadcaster.sendTransform(tf)

    def watchdog(self):
        elapsed = (self.get_clock().now() - self.last_cmd).nanoseconds / 1e9
        if elapsed > 1.0 and not self._last_watchdog_stop:
            try:
                self.ser.write(b'S\n')
                self.ser.flush()
                self._last_watchdog_stop = True
            except Exception:
                pass

    def _ramp_rpm(self, current: float, target: float) -> float:
        """Step RPM toward target; on direction flip, reset through zero first.
        Nav2 commands already smoothed by velocity_smoother arrive in tiny steps
        (< _RPM_RAMP) so they pass through unchanged. Only large jumps (direct
        teleop, or any sudden sign change) are slowed down ? matching backup."""
        if current * target < 0:   # direction change: treat current as zero
            current = 0.0
        diff = target - current
        if abs(diff) <= self._RPM_RAMP:
            return target
        return current + math.copysign(self._RPM_RAMP, diff)

    def _v_to_rpm(self, v: float) -> float:
        """Convert wheel velocity (m/s) to RPM.

        Deliberately no per-wheel deadband here: cmd_cb already zeros both
        wheels together when the whole robot should stop (abs(lin) < 0.01
        and abs(ang) < 0.01). A deadband applied per-wheel instead cuts
        whichever wheel's differential-drive speed (lin ? ang*WHEEL_BASE/2)
        happens to pass near zero during an ordinary turn, hard-stopping
        that wheel while the other keeps driving — turning a smooth curve
        into a lurch/pivot around the stalled wheel. Confirmed on-robot:
        this produced a visible straight/turn/straight/turn "polygon" path
        even though the commanded /cmd_vel curve itself was smooth.
        """
        return v * 60.0 / (2.0 * math.pi * WHEEL_RADIUS)

    def teleop_cmd_cb(self, msg: Twist):
        now = time.monotonic()
        if not self._override:
            self._override = True
            self.get_logger().warn('Manual override: autonomy blocked, cancelling navigation goals')
        self._last_teleop = now
        # Repeated while teleop is active, so a goal sent meanwhile is cancelled too.
        if now - self._last_cancel >= 1.0:
            self._last_cancel = now
            self._cancel_nav_goals()
        self.cmd_cb(msg)

    def auto_cmd_cb(self, msg: Twist):
        if self._override:
            now = time.monotonic()
            released = (now - self._last_teleop > TELEOP_HOLD_S
                        and now - self._last_auto_move > AUTO_QUIET_S)
            moving = abs(msg.linear.x) >= 0.01 or abs(msg.angular.z) >= 0.01
            if moving:
                self._last_auto_move = now
            if not released:
                return
            self._override = False
            self.get_logger().info('Manual override released: accepting autonomy commands')
        self.cmd_cb(msg)

    def _cancel_nav_goals(self):
        for client in self._cancel_clients:
            if client.service_is_ready():
                # An all-zero goal id and stamp means "cancel every goal".
                client.call_async(CancelGoal.Request())

    def cmd_cb(self, msg: Twist):
        self.last_cmd = self.get_clock().now()
        self._last_watchdog_stop = False
        lin = msg.linear.x
        ang = msg.angular.z
        self.get_logger().debug(f'cmd_cb: lin={lin:.3f} ang={ang:.3f}')

        if self.forward_only and lin < 0.0:
            lin = 0.0

        if self.reverse_drive:
            lin = -lin

        if abs(lin) < 0.01 and abs(ang) < 0.01:
            rpm_l, rpm_r = 0.0, 0.0
        else:
            # Differential-drive kinematics
            v_l = lin - ang * (WHEEL_BASE / 2.0)
            v_r = lin + ang * (WHEEL_BASE / 2.0)

            if self.disable_tank_turns:
                if v_l * v_r < 0:
                    max_ang = abs(lin) * (WHEEL_BASE / 2.0) if abs(lin) > 0.05 else 0.0
                    if abs(ang) > max_ang and max_ang < 0.01:
                        ang = 0.0
                        v_l = lin
                        v_r = lin

            # Cap to VMAX ? scale both wheels proportionally if either exceeds limit
            peak = max(abs(v_l), abs(v_r))
            if peak > VMAX:
                v_l = v_l / peak * VMAX
                v_r = v_r / peak * VMAX

            rpm_l = self._v_to_rpm(v_l)
            rpm_r = self._v_to_rpm(v_r)

        if self.invert_left:
            rpm_l = -rpm_l
        if self.invert_right:
            rpm_r = -rpm_r

        # Ramp through zero on direction change so ESC accepts reverse
        rpm_l = self._ramp_rpm(self._out_rpm_l, rpm_l)
        rpm_r = self._ramp_rpm(self._out_rpm_r, rpm_r)
        self._out_rpm_l = rpm_l
        self._out_rpm_r = rpm_r

        try:
            cmd_str = f"V {rpm_l:.2f} {rpm_r:.2f}\n"
            self.get_logger().debug(f'Sending: {cmd_str.strip()}')
            self.ser.write(cmd_str.encode())
            self.ser.flush()
        except serial.SerialException as e:
            self.get_logger().error(f'Write error: {e}')

    def read_serial(self):
        # Never block here. pyserial's readline() only times out *between*
        # bytes, so on a line that streams bytes without a newline (garbage
        # from the ESP32 UART right after a reset, or a wrong baud) it never
        # returns -- which froze this whole single-threaded node, including the
        # 50 Hz odom->base_footprint TF, for ~1 min on a first start after
        # boot. Instead take whatever is already buffered, split it into lines
        # ourselves, and drop anything that cannot be a valid line.
        try:
            waiting = self.ser.in_waiting
            if waiting > 400:
                self.ser.reset_input_buffer()
                self._rx_buf = b''
                return
            if waiting:
                self._rx_buf += self.ser.read(waiting)
            *lines, self._rx_buf = self._rx_buf.split(b'\n')
            if len(self._rx_buf) > 120:       # no newline in 120 bytes: not our protocol
                self._rx_buf = b''
            for chunk in lines:
                raw = chunk.decode('utf-8', errors='ignore').strip()
                if not raw:
                    continue
                if raw.startswith('O '):
                    parts = raw.split()
                    if len(parts) == 4:
                        gz = float(parts[3])
                        if self.imu_flip_z:
                            gz = -gz
                        self.update_odom(*self._signed_ticks(parts[1], parts[2]), gz)
                    elif len(parts) == 3:
                        self.update_odom(*self._signed_ticks(parts[1], parts[2]))
                elif raw.startswith('U '):
                    self._publish_us(raw)
        except Exception as e:
            self.get_logger().warn(f'Read error: {e}')

    def _signed_ticks(self, left, right):
        l, r = int(left), int(right)
        return (-l if self.invert_left else l), (-r if self.invert_right else r)

    def _publish_us(self, raw: str):
        parts = raw.split()
        if len(parts) != 5:
            return
        now = self.get_clock().now().to_msg()
        for i in range(4):
            # Firmware slots 0/1 (front) are wired to the physically opposite
            # sensor - the wire labelled "front_left" on the board is actually
            # mounted on the robot's right, and vice versa. Swap here rather
            # than at the harness so every downstream topic (/us/front_left,
            # /us/front_right) reports the side it's actually named after.
            # Back pair (slots 2/3) confirmed correctly wired - untouched.
            src = {0: 1, 1: 0}.get(i, i)
            cm = int(parts[src + 1])
            msg = Range()
            msg.header.stamp = now
            msg.header.frame_id = self._us_frame_ids[i]
            msg.radiation_type = Range.ULTRASOUND
            msg.field_of_view = 0.26   # ~15� ? typical HC-SR04 cone
            msg.min_range = 0.02
            msg.max_range = 4.0
            # -1 from firmware means no echo / out of range ? publish +inf
            msg.range = (cm / 100.0) if cm > 0 else float('inf')
            self._us_pubs[i].publish(msg)

    def update_odom(self, left_ticks, right_ticks, gyro_z=None):
        if self.prev_left is None:
            self.prev_left  = left_ticks
            self.prev_right = right_ticks
            return

        dl = (left_ticks  - self.prev_left)  * METERS_PER_TICK * self.left_tick_scale
        dr = (right_ticks - self.prev_right) * METERS_PER_TICK

        if abs(dl) > 0.10 or abs(dr) > 0.10:
            # Deliberately NOT committing prev_left/prev_right here: a single
            # corrupted serial line (bit error, not a real reboot) used to
            # get adopted as the new baseline unconditionally, which just
            # relocated the bad delta onto the NEXT (good) reading instead
            # of discarding it — seen on-robot as two consecutive warnings
            # with mirrored signs (e.g. dr=-1.78 immediately followed by
            # dr=+1.78), one real glitch corrupting two cycles instead of
            # one. Keep comparing against the last known-good baseline so
            # an isolated bad line is fully discarded.
            self._bad_tick_streak += 1
            self.get_logger().warn(
                f'Implausible tick delta dl={dl:.3f} dr={dr:.3f} ? '
                f'skipping (streak={self._bad_tick_streak})')
            # A single corrupted line self-corrects next cycle against the
            # unchanged baseline above. But a genuine ESP32 brown-out/reboot
            # resets its tick counters near zero and STAYS there, so it
            # would fail this same check forever without ever resyncing.
            # After a few consecutive failures, trust it's a real reboot —
            # adopt the new counts as the baseline (robot's integrated
            # x/y/theta pose is untouched; only the raw tick reference
            # resets, exactly like a fresh serial_bridge start).
            if self._bad_tick_streak >= 3:
                self.get_logger().warn(
                    'Sustained implausible ticks ? treating as a genuine '
                    'ESP32 reboot and resyncing tick baseline (pose kept).')
                self.prev_left  = left_ticks
                self.prev_right = right_ticks
                self._bad_tick_streak = 0
            return

        self._bad_tick_streak = 0
        self.prev_left  = left_ticks
        self.prev_right = right_ticks

        # Same 180-degree flip for odometry: the wheels trade sides and signs, so
        # distance changes sign while the turn (dr - dl) stays the same.
        if self.reverse_drive:
            dl, dr = -dr, -dl

        d_center      = (dl + dr) / 2.0
        d_theta_wheel = (dr - dl) / WHEEL_BASE

        now = self.get_clock().now()
        dt  = (now - self.last_time).nanoseconds / 1e9
        self.last_time = now

        if gyro_z is not None and dt > 0:
            rate = gyro_z - self._gyro_bias
            # Zero-velocity update: the MPU6050 bias drifts with temperature and
            # the firmware only measures it at boot. With both wheels still, any
            # small rate is bias: learn it and hold the heading.
            if dl == 0 and dr == 0 and abs(rate) < STILL_GYRO_MAX:
                self._still_time += dt
            else:
                self._still_time = 0.0
            if self._still_time > STILL_SECONDS:
                self._gyro_bias += min(dt / BIAS_TAU, 1.0) * rate
                d_theta = 0.0
            else:
                d_theta = (IMU_ALPHA * (rate * self.gyro_scale * dt)
                           + (1.0 - IMU_ALPHA) * d_theta_wheel)
        else:
            d_theta = d_theta_wheel

        self.x     += d_center * math.cos(self.theta + d_theta / 2.0)
        self.y     += d_center * math.sin(self.theta + d_theta / 2.0)
        self.theta += d_theta

        v  = d_center / dt if dt > 0 else 0.0
        w  = d_theta  / dt if dt > 0 else 0.0
        v_left  = dl / dt if dt > 0 else 0.0
        v_right = dr / dt if dt > 0 else 0.0
        qz = math.sin(self.theta / 2.0)
        qw = math.cos(self.theta / 2.0)

        odom = Odometry()
        odom.header.stamp            = now.to_msg()
        odom.header.frame_id         = 'odom'
        odom.child_frame_id          = 'base_footprint'
        odom.pose.pose.position.x    = self.x
        odom.pose.pose.position.y    = self.y
        odom.pose.pose.position.z    = 0.0
        odom.pose.pose.orientation.x = 0.0
        odom.pose.pose.orientation.y = 0.0
        odom.pose.pose.orientation.z = qz
        odom.pose.pose.orientation.w = qw
        odom.twist.twist.linear.x    = v
        odom.twist.twist.angular.z   = w
        odom.pose.covariance[0]      = 0.05
        odom.pose.covariance[7]      = 0.05
        odom.pose.covariance[35]     = 0.1
        odom.twist.covariance[0]     = 0.05
        odom.twist.covariance[35]    = 0.1
        self.odom_pub.publish(odom)

        wheel_msg = Float32MultiArray()
        wheel_msg.data = [v_left, v_right]
        self.wheel_speed_pub.publish(wheel_msg)


def _on_sigterm(signum, frame):
    # Route SIGTERM (launcher / systemd / pkill stop) through the same clean
    # shutdown path as Ctrl+C so the light is switched off.
    raise KeyboardInterrupt


def main():
    rclpy.init()
    signal.signal(signal.SIGTERM, _on_sigterm)
    node = SerialBridge()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            node.ser.write(b"S\n")
            node.ser.flush()
            if node._auto_light:
                node._set_light(node._auto_light, False)
            node.destroy_node()
        except Exception:
            pass
        rclpy.shutdown()


if __name__ == '__main__':
    main()
