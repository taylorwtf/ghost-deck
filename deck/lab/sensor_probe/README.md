# Lab 9-DOF & Barometer Hardware Probe

Isolated R&D lab under `deck/lab/sensor_probe/` for verifying 9-DOF inertial orientation, tilt-compensated compass heading, and optional barometric altitude on the Lenovo TB-X704V Ubuntu 22.04 arm64 chroot without touching production daemons (`:8400`, `/dev/diag`, `deck_watchdog.sh`, or `boot/99-deck.sh`).

## Guardrails

- **ZERO-MOCK**: Absent hardware, unmounted `/sys`, or missing/stale/malformed bridge snapshots always report explicit `STANDBY_*` status (`STANDBY_NO_HARDWARE`, `STANDBY_SYSFS_UNAVAILABLE`, `STANDBY_ENABLE_FAILED`, `STANDBY_NO_DATA`, `STANDBY_READ_ERROR`, `STANDBY_BRIDGE_MISSING`, `STANDBY_BRIDGE_STALE`, `STANDBY_BRIDGE_INVALID`, `STANDBY_SENSOR_BRIDGE_REQUIRED`) with `null` values.
- **DUMPSYS FALLBACK**: When `/sys` or IIO nodes are absent and the Android `SensorManager` bridge is not yet running, `probe.py` invokes read-only `dumpsys sensorservice` with a short timeout (`--dumpsys-timeout`, default `3.0s`) to inventory SLPI/QMI sensors and recent diagnostic samples. When only `dumpsys` inventory is available, `probe.py` and `fusion_daemon.py` emit `STANDBY_SENSOR_BRIDGE_REQUIRED` because `dumpsys` polling cannot sustain deterministic 20-50 Hz gyroscope integration.
- **OFFLINE-FIRST**: Pure Python 3 standard library only (zero third-party packages).
- **SELF-HEALING**: Single-instance `flock` (`/data/local/lab/sensor_probe/sensor_probe.lock`), atomic JSON state snapshots (`/data/local/lab/sensor_probe/sensor_state.json`), clean sensor disable on `SIGINT`/`SIGTERM`, and FD-safe re-scan on transient read errors.

## Android SensorManager Bind-Mount Bridge

On TB-X704V (`MSM8953`, kernel `3.18.140`), kernel IIO is disabled (`CONFIG_IIO=n`) and inertial sensors run through SLPI/QMI userspace services, while `/sys` is unmounted inside the default chroot. To expose live accelerometer, gyroscope, magnetometer, and optional barometer samples without modifying the kernel or production daemons (`boot/99-deck.sh`, `deck_watchdog.sh`, `:8400`, `/dev/diag`), `deck/lab/sensor_probe/android_helper/` provides an isolated Android `SensorManager` helper (`com.local.sensorbridge`) mirroring the `com.local.wifiscan` bind-mount pattern:

- Android helper writes bounded JSON (`<= 64 KiB`) atomically via unique `0600` temporary files (`tmp` + `renameTo`, intentionally omitting `fsync` at 20 Hz to protect TB-X704V eMMC wear) to `/data/data/com.local.sensorbridge/files/sensor_bridge.json`; on sudden power loss, `SensorBridgeBackend` detects any empty or truncated snapshot and fails closed with `STANDBY_BRIDGE_INVALID`.
- `android_helper/sensor_bridge_ctl.sh` bind-mounts that directory into the chroot at `/data/adb/edge-core/sensor_bridge/` (overridable via `--bridge-dir` or `DECK_LAB_SENSOR_BRIDGE_DIR`).
- `SensorBridgeBackend` reads `sensor_bridge.json` with `lstat` directory checks, `O_NOFOLLOW | O_NONBLOCK`, `fstat` regular-file verification, strict 64 KiB size caps, SI unit validation, and staleness detection (`STANDBY_BRIDGE_MISSING`, `STANDBY_BRIDGE_STALE`, `STANDBY_BRIDGE_INVALID`).

### Bounded JSON Schema (`sensor_bridge.json`, max 64 KiB)

```json
{
  "schema_version": 1,
  "ts": 1766198400.25,
  "source": "android_sensor_manager",
  "status": "LIVE",
  "stale_after_s": 5.0,
  "accel": {
    "x": 0.02,
    "y": -0.05,
    "z": 9.81,
    "unit": "m/s^2",
    "ts": 1766198400.24,
    "accuracy": 3,
    "stale": false,
    "sensor_name": "BMI160 Accelerometer"
  },
  "gyro": {
    "x": 0.001,
    "y": -0.002,
    "z": 0.0,
    "unit": "rad/s",
    "ts": 1766198400.24,
    "accuracy": 3,
    "stale": false,
    "sensor_name": "BMI160 Gyroscope"
  },
  "mag": {
    "x": 22.5,
    "y": -4.1,
    "z": -41.2,
    "unit": "uT",
    "ts": 1766198400.23,
    "accuracy": 2,
    "stale": false,
    "sensor_name": "AK09911 Magnetometer"
  },
  "baro": null
}
```

## Usage (inside TB-X704V chroot)

### 1. Hardware feasibility probe (read-only)

```sh
# Auto-detects both sysfs/evdev/IIO and Android SensorManager bridge
python3 /root/deck/lab/sensor_probe/probe.py --json
# Explicit bridge directory override
python3 /root/deck/lab/sensor_probe/probe.py --json --bridge-dir /data/adb/edge-core/sensor_bridge
# Optional: test enabling/disabling sysfs sensor nodes safely
python3 /root/deck/lab/sensor_probe/probe.py --test-enable --json
```

If `/sys` is not mounted inside the chroot (default in `boot/99-deck.sh`) and the Android bridge is not active, the probe reports `STANDBY_SYSFS_UNAVAILABLE` rather than fabricating data.

### 2. Run the isolated 9-DOF fusion daemon

```sh
# Auto-selects sysfs/evdev/IIO or Android SensorManager bridge
python3 /root/deck/lab/sensor_probe/fusion_daemon.py
# Or explicitly force the Android SensorManager bridge backend
python3 /root/deck/lab/sensor_probe/fusion_daemon.py --backend bridge --bridge-dir /data/adb/edge-core/sensor_bridge
```

Outputs:
- `/data/local/lab/sensor_state.json` (atomic state snapshot)
- `/data/local/lab/sensor_fusion.jsonl` (structured fusion log)
- `/data/local/lab/sensor_probe.lock` (`flock` guard)

Press `Ctrl-C` (`SIGINT`) or send `SIGTERM` to cleanly disable all activated `/sys/class/sensors/*/enable` nodes and release the lock.

### 3. Verify recorded real-signal run

```sh
python3 /root/deck/lab/sensor_probe/verify.py \
  --jsonl-file /data/local/lab/sensor_fusion.jsonl \
  --state-file /data/local/lab/sensor_state.json \
  --lock-file /data/local/lab/sensor_probe.lock
```
