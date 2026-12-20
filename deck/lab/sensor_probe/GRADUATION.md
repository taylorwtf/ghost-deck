# Sensor Probe (9-DOF & Barometer) Lab Spike — Graduation Gates & Production Promotion Plan

Production promotion is **strictly blocked** until all prerequisite on-device gates (Gates 1–3) pass with recorded artifacts under `/data/local/lab/sensor_probe/` and are verified via:

```sh
python3 /root/deck/lab/sensor_probe/gates.py --json
```

---

## Gate 1 — Hardware Feasibility & Sysfs Discovery Probe
- **Command:**
  ```sh
  python3 /root/deck/lab/sensor_probe/probe.py --test-enable --json \
    --output /data/local/lab/sensor_probe/latest_probe.json
  ```
- **Pass criteria:**
  - `latest_probe.json` confirms `/sys` is mounted inside the chroot (`sysfs.mounted == true`).
  - Core 9-DOF sensors (`accel`, `gyro`, `mag`) report `READY` or `LIVE` with valid evdev/IIO nodes and clean enable/disable teardown.
  - Zero-mock compliance: absent barometer or unmounted `/sys` reports explicit `STANDBY_*` codes with `null` values.

---

## Gate 2 — Real-Signal 9-DOF & Barometer Verification
- **Command:**
  ```sh
  python3 /root/deck/lab/sensor_probe/fusion_daemon.py
  # After 30s stationary gravity hold + full 360-degree compass sweep, stop cleanly (SIGINT/SIGTERM) and run:
  python3 /root/deck/lab/sensor_probe/verify.py \
    --jsonl-file /data/local/lab/sensor_probe/sensor_fusion.jsonl \
    --state-file /data/local/lab/sensor_probe/sensor_state.json \
    --lock-file /data/local/lab/sensor_probe/sensor_probe.lock --json
  ```
- **Pass criteria:**
  - Stationary accelerometer gravity stays within `9.81 +/- 0.5 m/s^2` for `>= 30s`.
  - Tilt-compensated compass heading sweep covers all four cardinal bearings (`0`, `90`, `180`, `270` deg) smoothly within `+/- 15` deg.
  - Barometer passes live elevation delta when present, or explicit `STANDBY_*` with `pressure_hpa == null`.
  - Clean shutdown verified: `sensor_probe.lock` released and activated `/sys/class/sensors/*/enable` nodes disabled (`0`).

---

## Gate 3 — 20-Minute Memory & Stability Soak
- **Command (run alongside active `fusion_daemon.py` and normal production stack):**
  ```sh
  python3 /root/deck/lab/sensor_probe/soak.py --samples 21 --interval 60
  ```
- **Pass criteria:**
  - Combined production + lab pipeline RSS remains strictly under **350 MB** across the full 20-minute window (`elapsed_sec` / `duration_nominal_sec >= 1200`).
  - Zero OOM killer events (`new_oom_events == []`) and zero disturbance to `deck_watchdog.sh`, `/dev/diag`, or `:8400`.
  - Artifact recorded at `latest_soak.json` with `status == "PASS"`.

---

## Gate 4 — Production Promotion Blueprint (Blocked Until Gates 1–3 Pass)

Once `gates.py` reports `graduation_ready=True`, promote verified 9-DOF orientation and barometer ingestion into production with minimal blast radius:

1. **`deck/sensor_daemon.py`**
   - Replace/extend sensor ingestion with verified evdev/IIO scale discovery and 9-DOF complementary fusion, retaining clean `STANDBY_*` degradation on missing hardware.
2. **`deck/rf_collector.py`**
   - Surface non-blocking orientation and heading fields in local state payloads.
3. **`boot/99-deck.sh`**
   - Add optional non-fatal `/sys` bind-mount if required for chroot sensor access while keeping `tests/test_boot_mounts.sh` passing.
4. **`deck/index.html`**
   - Render offline compass heading and attitude telemetry from local `/api/stage2`.
