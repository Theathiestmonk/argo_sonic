# test1: wheel speed mismatch diagnosis (paused 2026-11-26)

Status: **waiting for the Hall wiring to be checked.** To continue, say "read test1.md".

## Current state of the robot (read first)

- **The ESP32 has the TEST sketch (`diag_fixed_dac`), not the normal firmware.**
  Manual Mode and nav will not drive the robot until the normal firmware is flashed back.
- The test page server is **stopped**; `/dev/esp32` was free when these notes were saved.
- `argo-launcher.service` is running with the current `backend/launcher.py`.

## Problem

One wheel ran much faster than the other at higher speed (also erratic in nav).
Normal/low speed looked fine.

## Findings: fixed-throttle test (motors on, no speed controller)

Robot runs well at all tested speeds with equal fixed DAC (user's observation).
Counts per sensor wire A / B / C:

| DAC | Time | Left | Right | Too-fast edges L / R |
|---|---|---|---|---|
| 108 | 4 s | 37 / 43 / 37 | 44 / 44 / **0** | 6 / 0 |
| 112 | 4 s | 56 / 63 / 56 | 65 / 65 / **0** | 7 / 0 |
| 116 | 4 s | 84 / 102 / 85 | 84 / 84 / **0** | 19 / 0 |
| 120 | 3 s | 72 / 86 / 72 | 72 / 72 / **0** | 14 / 0 |
| 125 | 3 s | 90 / 117 / 90 | 90 / 90 / **0** | 28 / 0 |
| 130 | 3 s | 100 / 132 / 100 | 100 / 100 / **0** | 31 / 0 |

1. **Right wire C (ESP32 GPIO27) counted nothing in any run.**
2. **Left wire B (GPIO34) has extra counts**, closely matching the too-fast (<1 ms) edges.
3. Left A and right A totals are identical at DAC 116-130, so motors look well matched
   there. At 108/112 left A was about 15% lower than right A.

Pins: Left A/B/C = GPIO 32 / 34 / 35. Right A/B/C = GPIO 13 / 14 / 27.

## Interpretation (inference, not yet proven)

- Right reports 2 wires and left 3: 2/3 = 0.667. `LEFT_TICK_SCALE 0.66` was
  compensating for the dead wire. Push tests (motor power off) gave right/left
  0.659 and 0.671.
- The closed-loop firmware is probably upset by the left false counts (about 6-11%
  extra at DAC 116-130) and the uneven right signal, with a strong controller
  (KP 3, KI 2, 50 ms window, no filtering). How much each contributes is unknown,
  and may not explain all of the earlier large mismatch.
- Each wire probably gives ~30 counts per wheel turn (90 total, 15 pole pairs),
  not 60 total as the code assumes. Based on a 6 ft push (208 right ticks, 2 wires)
  and a wheel radius near 0.084 m. **Not yet verified.**
- Earlier in the session Claude said Hall wiring was "probably not" the cause, and
  suspected `0.66` was wrong. The wire test shows a real sensor signal fault.

## Next steps

### 1. Check wiring (ALL power off)
- Right C -> GPIO27: wire, connector, solder joint, pin. Compare with right A and B.
  A damaged ESP32 input is also possible.
- Left B -> GPIO34: loose joint, ground, routing near motor wires. GPIO34 has no
  internal pull-up. Before adding a resistor/filter, check how the sensor signals are
  wired and their voltage. **ESP32 inputs must not receive 5 V.**

### 2. Verify with the test page
Motor power OFF, ESP32 powered by USB:

    python3 /home/argo/my_project/argo_sonic/src/argo_mini/firmware/diag_fixed_dac/dac_ui.py

Open the printed link (the key changes on every start). Ctrl+C quits and frees the port.
- Both channels "off", 4 s, tick "Path ahead is clear", Run.
- Turn a wheel by hand (or push the robot). All 3 wires should count about equally.
- Mark a tyre and turn it exactly once: expect ~30 per wire (checks the 90/turn idea).
- A hand test will not show motor noise: repeat powered runs at 116-130 to check left B.

### 3. After the repair (change firmware and Jetson code TOGETHER)
**Do not keep `0.66` once right C works**, or the right wheel will read 1.5x.
- Firmware: `LEFT_TICK_SCALE`, `POLE_PAIRS` / `TICKS_PER_REV` (per measured counts).
- `serial_bridge.py`: `POLE_PAIRS`, `WHEEL_RADIUS` (re-measure; 6 ft push suggested
  ~0.084 m if 90/turn, current 0.08255).
- `left_tick_scale` in `argo_sonic_nav.py` (SERIAL_BRIDGE_CMD) and
  `SERIAL_LEFT_TICK_SCALE` in `backend/launcher.py`.
  (Also hardcoded in `src/argo_mini/launch/nav.launch.py` and `slam.launch.py`
  and older start scripts, if those are ever used.)
- Consider rejecting too-fast edges in the firmware.
- Flash the normal firmware, then test Manual Mode, then nav.

### Flashing the normal firmware
Stop Manual Mode, nav and the test page first (`fuser /dev/esp32` should show nothing).
Motor power off if it can be switched separately.

    cd /home/argo/my_project/argo_sonic
    S=src/argo_mini/firmware/esp32_motor_controller
    ~/.local/bin/arduino-cli compile --fqbn esp32:esp32:esp32 --output-dir /tmp/fw $S
    ~/.local/bin/arduino-cli upload -p /dev/esp32 --fqbn esp32:esp32:esp32:UploadSpeed=115200 --input-dir /tmp/fw $S

arduino-cli 1.6.0, ESP32 core 3.3.8.

## What was changed today (nothing committed or pushed)

Restored from `62fbbab` (26 Oct; user said it worked very well at end of October):
`serial_bridge.py`, `safety_shield.py`, `nav2.yaml`, `argo_sonic_nav.py`,
`esp32_motor_controller.ino`.

Changes on top of `62fbbab`:
- `reverse_drive` (camera end = front) is ON for both nav (`argo_sonic_nav.py`) and
  Manual Mode (`backend/launcher.py`), implemented in `serial_bridge.py`.
  User confirmed Manual Mode drives correctly. **Nav direction not yet confirmed on
  the robot.**
- `imu_flip_z:=true` in both start commands (no effect with the 26 Oct firmware,
  which sends no IMU data).
- `SERIAL_LEFT_TICK_SCALE` = 0.66 in `launcher.py`.
- **TEMP logging in `serial_bridge.py`** (lines marked TEMP, plus `_log_wheels`).
  Remove after diagnosis, then `colcon build --packages-select argo_mini`.
- New, untracked: `src/argo_mini/firmware/diag_fixed_dac/`
  (`diag_fixed_dac.ino`, `dac_ui.py`, `fixed_dac.py`).

Before nav, still to check: a box in front of the camera end shows in front on the map;
pushing toward the camera and turning left move the map icon the same way.

Cautions with the restored code:
- The 26 Oct firmware turn rule forces equal wheel targets when the two commands have
  opposite signs, so **nav cannot make normal curves while driving**.
- Obstacle stop distances are shorter than the 18 Nov code (lidar 0.50 m, front
  ultrasonic 0.30 m), lidar corridor narrower, rear ultrasonic gating is back.
- Newer lidar startup handling and the depth shield check are gone; nav may report
  "ready" early.
- 74 reset messages were seen once in the first 8 s after opening the serial port
  (none in the following 30 s), and full flash reads failed with transfer errors.
  If the board drops out, check USB cable and power.

## Files and backups

- Pre-restore backup: `/home/argo/argo_sonic_backup_20261126_224333/`
  and git ref `refs/backup/pre-revert-20261126`
  (`flash_parts/` inside it is an incomplete flash read, not a usable backup;
  user said they have their own firmware backup).
- Fixed-DAC results: `/home/argo/argo_dac_tests.jsonl`
- Drive logs: `/home/argo/argo_wheel_log_run1.csv`, `argo_wheel_log.csv`, `argo_cmd_log.csv`
