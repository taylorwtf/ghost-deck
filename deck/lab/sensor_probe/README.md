# Lab 9-DOF & Barometer Hardware Probe

Isolated R&D lab under `deck/lab/sensor_probe/` for verifying 9-DOF inertial orientation, tilt-compensated compass heading, and optional barometric altitude on the Lenovo TB-X704V Ubuntu 22.04 arm64 chroot without touching production daemons (`:8400`, `/dev/diag`, `deck_watchdog.sh`, or `boot/99-deck.sh`).

## Guardrails

- **ZERO-MOCK**: Absent hardware, unmounted `/sys`, or missing/stale/malformed bridge snapshots always report explicit `STANDBY_*` status (`STANDBY_NO_HARDWARE`, `STANDBY_SYSFS_UNAVAILABLE`, `STANDBY_ENABLE_FAILED`, `STANDBY_NO_DATA`, `STANDBY_READ_ERROR`, `STANDBY_BRIDGE_MISSING`, `STANDBY_BRIDGE_STALE`, `STANDBY_BRIDGE_INVALID`) with `null` values.
- **OFFLINE-FIRST**: Pure Python 3 standard library only (zero third-party packages).
- **SELF-HEALING**: Single-instance `flock` (`/data/local/lab/sensor_probe/sensor_probe.lock`), atomic JSON state snapshots (`/data/local/lab/sensor_probe/sensor_state.json`), clean sensor disable on `SIGINT`/`SIGTERM`, and FD-safe re-scan on transient read errors.

## Android SensorManager Local Unix Socket Bridge

On TB-X704V (`MSM8953`, kernel `3.18.140`), kernel IIO is disabled (`CONFIG_IIO=n`) and inertial sensors run through SLPI/QMI userspace services. Because the Ubuntu chroot shares the host network namespace via `chroot`, `deck/lab/sensor_probe/android_helper/` provides an isolated Android `SensorManager` helper (`com.local.sensorbridge`) that streams bounded snapshots over a local abstract Unix domain socket without modifying the kernel or production daemons (`boot/99-deck.sh`, `deck_watchdog.sh`, `:8400`, `/dev/diag`) and without requiring `INTERNET` permission or `/data/data` bind mounts:

- Build offline with `bash deck/lab/sensor_probe/android_helper/build.sh` (`aapt2`, `javac`, `d8`, `zipalign`, `apksigner`, zero network downloads) to produce `build/sensor-bridge-debug.apk`.
- `SensorBridgeService` binds an Android `LocalServerSocket` to abstract namespace name `ghostdeck.sensorbridge.v1` (`@ghostdeck.sensorbridge.v1`) and serves bounded UTF-8 JSON snapshots (`<= 64 KiB`, `schema_version: 1`) on demand with zero disk writes to `/data/data/com.local.sensorbridge/files`.
- Sensor timestamps are derived from monotonic `event.timestamp` anchored to wall-clock time via `EventTimeAnchor` so NTP clock steps do not corrupt gyroscope integration.
- `android_helper/sensor_bridge_ctl.sh` starts, stops, and probes the service (`start`, `stop`, `status`, `probe`) without creating or bind-mounting `/data/data/com.local.sensorbridge/files`. Verify SELinux policy on TB-X704V permits chroot processes to connect to an app-owned `LocalServerSocket` before rolling out.
- `SensorBridgeBackend` connects to `AF_UNIX` `\0ghostdeck.sensorbridge.v1` by default (overridable via `--bridge-socket` or `DECK_LAB_SENSOR_BRIDGE_SOCKET`) with non-blocking timeouts, strict 64 KiB payload caps, SI unit validation, and staleness detection (`STANDBY_BRIDGE_MISSING`, `STANDBY_BRIDGE_STALE`, `STANDBY_BRIDGE_INVALID`). An explicit `--bridge-dir` (or `DECK_LAB_SENSOR_BRIDGE_DIR`) remains supported for legacy file-snapshot testing.

### Bounded JSON Schema (`@ghostdeck.sensorbridge.v1`, max 64 KiB)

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
# Auto-detects both sysfs/evdev/IIO and Android SensorManager Unix socket bridge
python3 /root/deck/lab/sensor_probe/probe.py --json
# Explicit abstract Unix socket override
python3 /root/deck/lab/sensor_probe/probe.py --json --bridge-socket ghostdeck.sensorbridge.v1
# Optional: test enabling/disabling sysfs sensor nodes safely
python3 /root/deck/lab/sensor_probe/probe.py --test-enable --json
```

If `/sys` is not mounted inside the chroot (default in `boot/99-deck.sh`) and the Android bridge is not active, the probe reports `STANDBY_SYSFS_UNAVAILABLE` rather than fabricating data.

### 2. Run the isolated 9-DOF fusion daemon

```sh
# Auto-selects sysfs/evdev/IIO or Android SensorManager Unix socket bridge
python3 /root/deck/lab/sensor_probe/fusion_daemon.py
# Or explicitly force the Android SensorManager Unix socket bridge backend
python3 /root/deck/lab/sensor_probe/fusion_daemon.py --backend bridge --bridge-socket ghostdeck.sensorbridge.v1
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
