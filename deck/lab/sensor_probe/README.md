# Lab 9-DOF & Barometer Hardware Probe

Isolated R&D lab under `deck/lab/sensor_probe/` for verifying 9-DOF inertial orientation, tilt-compensated compass heading, and optional barometric altitude on the Lenovo TB-X704V Ubuntu 22.04 arm64 chroot without touching production daemons (`:8400`, `/dev/diag`, `deck_watchdog.sh`, or `boot/99-deck.sh`).

## Guardrails

- **ZERO-MOCK**: Absent hardware or unmounted `/sys` always reports explicit `STANDBY_*` status (`STANDBY_NO_HARDWARE`, `STANDBY_SYSFS_UNAVAILABLE`, `STANDBY_ENABLE_FAILED`, `STANDBY_NO_DATA`, `STANDBY_READ_ERROR`) with `null` values.
- **OFFLINE-FIRST**: Pure Python 3 standard library only (zero third-party packages).
- **SELF-HEALING**: Single-instance `flock` (`/data/local/lab/sensor_probe.lock`), atomic JSON state snapshots (`/data/local/lab/sensor_state.json`), clean sensor disable on `SIGINT`/`SIGTERM`, and FD-safe re-scan on transient read errors.

## Usage (inside TB-X704V chroot)

### 1. Hardware feasibility probe

```sh
python3 /root/deck/lab/sensor_probe/probe.py
# Optional: test enabling/disabling sysfs sensor nodes safely
python3 /root/deck/lab/sensor_probe/probe.py --test-enable --json
```

If `/sys` is not mounted inside the chroot (default in `boot/99-deck.sh`), the probe reports `STANDBY_SYSFS_UNAVAILABLE` rather than fabricating data. For lab testing only, bind-mount `/sys` manually from Android root before launching the probe.

### 2. Run the isolated 9-DOF fusion daemon

```sh
python3 /root/deck/lab/sensor_probe/fusion_daemon.py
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
