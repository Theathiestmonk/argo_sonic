#!/usr/bin/env python3
"""
Mode 1: NTFields Global Planner Node.

Lifecycle node that replaces Nav2's planner_server.
Advertises the same ComputePathToPose action so the BT Navigator works
without any change to Nav2's core stack.

Node name: planner_server  (matches lifecycle manager expectations)
Action:    /compute_path_to_pose  (same as nav2_planner)
"""

import os
import time
import threading

import numpy as np
import rclpy
from rclpy.lifecycle import LifecycleNode, TransitionCallbackReturn, State
from rclpy.action import ActionServer, CancelResponse, GoalResponse
from rclpy.executors import MultiThreadedExecutor
from geometry_msgs.msg import PoseStamped
from nav_msgs.msg import Path
from nav2_msgs.action import ComputePathToPose
import tf2_ros
from tf2_ros import TransformException

from .ntfields_model import NTFieldsModel, CoordNormalizer

# Route preview: once planning requests stop (goal cancelled, e.g. by manual
# teleop), keep drawing the route from the robot to that goal. Display only.
PREVIEW_IDLE_S  = 3.0    # s without a planning request before previewing
PREVIEW_PERIOD  = 1.0    # s between preview updates
PREVIEW_REACHED = 0.40   # m; goal counts as reached, so the route is cleared


def _chaikin_smooth(points: list, iterations: int = 3) -> list:
    """Chaikin's corner-cutting: replaces each interior corner with two
    points 1/4 and 3/4 along its adjoining segments, repeated a few times
    to converge toward a smooth curve. predict_path()'s fixed-step
    gradient descent (~0.30m/step, see ntfields.yaml) locks in direction
    per step and only bends sharply right at a learned obstacle boundary
    — this turns that "polygon" path into one that curves through turns
    instead of cornering through them.

    Deliberately geometric, not obstacle-aware: each new point is a
    weighted average of two existing points, so it can never land outside
    the original polyline's own convex hull — it rounds corners without
    ever bulging past the space the original (already obstacle-avoiding)
    path swept out. Endpoints are kept exact — start is the robot's real
    pose and goal is the exact requested destination, not approximations.
    """
    if len(points) < 3:
        return points
    for _ in range(iterations):
        smoothed = [points[0]]
        for p0, p1 in zip(points[:-1], points[1:]):
            smoothed.append((0.75 * p0[0] + 0.25 * p1[0], 0.75 * p0[1] + 0.25 * p1[1]))
            smoothed.append((0.25 * p0[0] + 0.75 * p1[0], 0.25 * p0[1] + 0.75 * p1[1]))
        smoothed.append(points[-1])
        points = smoothed
    return points


class NTFieldsPlannerNode(LifecycleNode):
    """
    Drop-in Python replacement for nav2_planner/planner_server.

    On activate: loads the pre-trained NTFields model and opens the
    ComputePathToPose action server. All path requests are answered via
    bidirectional gradient descent; typical latency < 30 ms on Jetson Orin.
    """

    def __init__(self):
        # Same node name as planner_server so lifecycle manager calls work
        super().__init__('planner_server')

    # ── configure ─────────────────────────────────────────────────────────────

    def on_configure(self, state: State) -> TransitionCallbackReturn:
        self.declare_parameter('model_path', '')
        self.declare_parameter('device',     'cuda')
        self.declare_parameter('step_size',  0.015)
        self.declare_parameter('tol',        0.025)
        self.declare_parameter('max_iter',   400)

        self._model_path = os.path.expanduser(
            self.get_parameter('model_path').value)
        self._device     = self.get_parameter('device').value
        self._step_size  = self.get_parameter('step_size').value
        self._tol        = self.get_parameter('tol').value
        self._max_iter   = int(self.get_parameter('max_iter').value)

        self._model      = None
        self._norm       = None
        self._tf_buf     = tf2_ros.Buffer()
        self._tf_listen  = tf2_ros.TransformListener(self._tf_buf, self)
        # Republishes each computed path on a plain topic, purely for
        # visualization (RViz's usual "Path" display, or the web UI's
        # MapCanvas.jsx via rosbridge) — ComputePathToPose's own result
        # only reaches bt_navigator, nothing external ever sees it otherwise.
        self._plan_pub   = self.create_publisher(Path, 'plan', 10)

        # Load model at configure time so on_activate is instant
        if not self._model_path or not os.path.exists(self._model_path):
            self.get_logger().error(
                f'[NTFieldsPlanner] model not found: {self._model_path}')
            return TransitionCallbackReturn.FAILURE

        t0 = time.time()
        self.get_logger().info(f'[NTFieldsPlanner] loading {self._model_path}…')

        # Run the load on a worker thread with a hard deadline instead of
        # calling it inline: a stale/corrupted CUDA JIT cache on Jetson
        # (~/.nv/ComputeCache) can make the very first CUDA kernel compile
        # in a fresh process hang indefinitely at the driver level, with no
        # exception and no log output — confirmed on this exact board.
        # Without this, that hang blocks on_configure forever, which blocks
        # the lifecycle service call forever, which leaves the whole nav
        # stack silently stuck with zero diagnostic signal. join(timeout=...)
        # lets us give up and report FAILURE cleanly instead; the hung
        # thread is daemonized so it can't block process shutdown either.
        result = {}
        def _load():
            try:
                model = NTFieldsModel(dim=2, device=self._device)
                result['model'] = model
                result['norm']  = model.load(self._model_path)
            except Exception as e:
                result['error'] = e

        load_thread = threading.Thread(target=_load, daemon=True)
        load_thread.start()
        load_thread.join(timeout=60.0)

        if load_thread.is_alive():
            self.get_logger().error(
                f'[NTFieldsPlanner] model load hung past 60s on device={self._device} — '
                'likely a stale CUDA JIT cache on this board; try: '
                'rm -rf ~/.nv/ComputeCache ~/.cache/torch_extensions, then retry')
            return TransitionCallbackReturn.FAILURE

        if 'error' in result:
            self.get_logger().error(f'[NTFieldsPlanner] model load failed: {result["error"]}')
            return TransitionCallbackReturn.FAILURE

        self._model = result['model']
        self._norm  = result['norm']

        if self._norm is None:
            self.get_logger().error(
                '[NTFieldsPlanner] model has no CoordNormalizer – '
                'retrain with ntfields_offline_train.py')
            return TransitionCallbackReturn.FAILURE

        self.get_logger().info(
            f'[NTFieldsPlanner] configured  model loaded in {time.time()-t0:.2f}s  '
            f'epoch={self._model.epoch}  scale={self._norm.scale:.2f}m  '
            f'device={self._device}')
        return TransitionCallbackReturn.SUCCESS

    # ── activate ──────────────────────────────────────────────────────────────

    def on_activate(self, state: State) -> TransitionCallbackReturn:
        if self._model is None:
            self.get_logger().error('[NTFieldsPlanner] model not loaded – configure first')
            return TransitionCallbackReturn.FAILURE

        self._action_server = ActionServer(
            self,
            ComputePathToPose,
            'compute_path_to_pose',
            execute_callback = self._execute_cb,
            goal_callback    = lambda _req: GoalResponse.ACCEPT,
            cancel_callback  = lambda _req: CancelResponse.ACCEPT,
        )
        self._route_goal    = None   # (x, y) of the last goal planned from the robot
        self._last_request  = 0.0
        self._preview_timer = self.create_timer(PREVIEW_PERIOD, self._preview_route)
        self.get_logger().info('[NTFieldsPlanner] ACTIVE – ready for ComputePathToPose')
        return TransitionCallbackReturn.SUCCESS

    # ── deactivate / cleanup ───────────────────────────────────────────────────

    def on_deactivate(self, state: State) -> TransitionCallbackReturn:
        if hasattr(self, '_action_server'):
            self._action_server.destroy()
        if hasattr(self, '_preview_timer'):
            self.destroy_timer(self._preview_timer)
        return TransitionCallbackReturn.SUCCESS

    def on_cleanup(self, state: State) -> TransitionCallbackReturn:
        self._model = None
        self._norm  = None
        return TransitionCallbackReturn.SUCCESS

    def on_shutdown(self, state: State) -> TransitionCallbackReturn:
        return TransitionCallbackReturn.SUCCESS

    # ── Action callback ────────────────────────────────────────────────────────

    def _execute_cb(self, goal_handle):
        req    = goal_handle.request
        result = ComputePathToPose.Result()
        t0     = time.time()
        self._last_request = time.monotonic()

        goal_xy = np.array([req.goal.pose.position.x,
                             req.goal.pose.position.y], dtype=np.float32)

        self.get_logger().info(
            f'[NTFieldsPlanner] plan to ({goal_xy[0]:.2f}, {goal_xy[1]:.2f})')

        # Start pose
        if req.use_start:
            start_xy = np.array([req.start.pose.position.x,
                                  req.start.pose.position.y], dtype=np.float32)
        else:
            start_xy = self._robot_xy()
            if start_xy is None:
                self.get_logger().error('[NTFieldsPlanner] TF lookup failed')
                goal_handle.abort()
                return result

        # Domain check
        if not self._in_domain(start_xy) or not self._in_domain(goal_xy):
            self.get_logger().warn(
                '[NTFieldsPlanner] start or goal outside map domain')
            goal_handle.abort()
            return result

        smoothed_pts = self._compute_points(start_xy, goal_xy)
        if smoothed_pts is None:
            self.get_logger().warn('[NTFieldsPlanner] predict_path returned empty path')
            goal_handle.abort()
            return result

        path_msg = self._to_path(smoothed_pts)

        # Nav2's goal checker and MPPI's GoalAngleCritic take the goal from the
        # path's LAST pose, so the requested heading must be carried there.
        q = req.goal.pose.orientation
        if q.z == 0.0 and q.w in (0.0, 1.0):
            # No heading requested (places clicked on the map): arrive facing
            # the direction of travel, or stay as is when already close.
            yaw = None
            if np.linalg.norm(goal_xy - start_xy) < 0.5:
                yaw = self._robot_yaw()
            if yaw is None:
                back = next((p for p in reversed(smoothed_pts)
                             if np.hypot(goal_xy[0] - p[0], goal_xy[1] - p[1]) > 0.2),
                            smoothed_pts[0])
                yaw = float(np.arctan2(goal_xy[1] - back[1], goal_xy[0] - back[0]))
            path_msg.poses[-1].pose.orientation.z = float(np.sin(yaw / 2.0))
            path_msg.poses[-1].pose.orientation.w = float(np.cos(yaw / 2.0))
        else:
            path_msg.poses[-1].pose.orientation = q

        elapsed = time.time() - t0
        self.get_logger().info(
            f'[NTFieldsPlanner] path ready  '
            f'waypoints={len(smoothed_pts)} (smoothed)  t={elapsed*1000:.1f}ms')

        self._plan_pub.publish(path_msg)
        if not req.use_start:
            self._route_goal   = (float(goal_xy[0]), float(goal_xy[1]))
            self._last_request = time.monotonic()
        result.path = path_msg
        result.planning_time.sec     = int(elapsed)
        result.planning_time.nanosec = int((elapsed % 1.0) * 1e9)
        goal_handle.succeed()
        return result

    # ── Path computation ───────────────────────────────────────────────────────

    def _compute_points(self, start_xy, goal_xy):
        # Gradient-descent path in normalised model space
        path_n = self._model.predict_path(
            self._norm.to_model(start_xy),
            self._norm.to_model(goal_xy),
            step_size = self._step_size,
            tol       = self._tol,
            max_iter  = self._max_iter,
        )
        if path_n is None or len(path_n) < 2:
            return None
        # World-space points, then smoothed: predict_path()'s fixed-step
        # descent produces a "polygon", and Chaikin smoothing rounds its
        # corners into a curve MPPI can track without sharp heading snaps.
        return _chaikin_smooth([tuple(self._norm.to_world(p)) for p in path_n])

    def _to_path(self, points):
        path_msg                 = Path()
        path_msg.header.frame_id = 'map'
        path_msg.header.stamp    = self.get_clock().now().to_msg()
        for x, y in points:
            pose  = PoseStamped()
            pose.header             = path_msg.header
            pose.pose.position.x    = float(x)
            pose.pose.position.y    = float(y)
            pose.pose.orientation.w = 1.0
            path_msg.poses.append(pose)
        return path_msg

    def _preview_route(self):
        if self._route_goal is None or time.monotonic() - self._last_request < PREVIEW_IDLE_S:
            return
        start_xy = self._robot_xy()
        if start_xy is None:
            return
        goal_xy = np.array(self._route_goal, dtype=np.float32)
        if np.linalg.norm(goal_xy - start_xy) <= PREVIEW_REACHED:
            self._route_goal = None
            self._plan_pub.publish(self._to_path([]))   # empty path clears the map
            return
        if not self._in_domain(start_xy):
            return
        points = self._compute_points(start_xy, goal_xy)
        if points is not None:
            self._plan_pub.publish(self._to_path(points))

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _robot_xy(self):
        try:
            t = self._tf_buf.lookup_transform(
                'map', 'base_link', rclpy.time.Time())
            return np.array([t.transform.translation.x,
                             t.transform.translation.y], dtype=np.float32)
        except TransformException:
            return None

    def _robot_yaw(self):
        try:
            q = self._tf_buf.lookup_transform(
                'map', 'base_link', rclpy.time.Time()).transform.rotation
            return float(np.arctan2(2 * (q.w * q.z + q.x * q.y),
                                    1 - 2 * (q.y * q.y + q.z * q.z)))
        except TransformException:
            return None

    def _in_domain(self, xy: np.ndarray) -> bool:
        n = self._norm.to_model(xy)
        return bool(np.all(np.abs(n) <= 0.60))   # slight margin beyond ±0.5


def main(args=None):
    rclpy.init(args=args)
    node = NTFieldsPlannerNode()
    executor = MultiThreadedExecutor()
    executor.add_node(node)
    try:
        executor.spin()
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == '__main__':
    main()
