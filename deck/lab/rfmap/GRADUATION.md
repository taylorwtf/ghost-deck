# RFMap 3D Room Occupancy Lab — Graduation Gates & Production Promotion Plan

Production wiring into `deck/deck_server.py` (`/api/stage2`) and `deck/amap_es56.js` is **strictly blocked** until Gates 1–3 all pass with recorded artifacts under `/data/local/lab/rfmap/` (or `--out-dir`) and are verified via:

```sh
python3 /root/deck/lab/rfmap/gates.py --json
```

---

## Operating Guardrails

- **Strict ZERO-MOCK**: Uncalibrated rooms emit `STANDBY` (`UNCALIBRATED`) with `null` probability and `null` 3D volume confidence. Missing or stale RF observations emit `STANDBY` (`NO_RF_INPUT` / `STALE_RF_INPUT`) across all 8 rooms.
- **OFFLINE-FIRST & stdlib-only**: Python 3 standard library only (zero NumPy/SciPy dependency inside the TB-X704V Ubuntu 22.04 arm64 chroot; zero outbound network calls).
- **Production Isolation**: All code and runtime artifacts remain strictly under `deck/lab/rfmap/` and `/data/local/lab/rfmap/` until Gate 4 is `READY`.

---

## Gate 1 — Offline Model, 8-Room Geometry Parity, Zero-Mock Standby & Isolation

- **What it verifies (offline):**
  - Shared floorplan geometry in `deck/lab/rfmap/floorplan.py` matches all 8 room polygons in `deck/amap_es56.js:L81-L92` (`closet`, `bathroom`, `kitchen`, `dining_room`, `hallway`, `bedroom`, `living_room`, `patio`) with positive extruded 3D bounding volumes (`z_m`).
  - Deterministic 8-room synthetic calibration fixtures attribute all 8 rooms accurately (`OCCUPIED`), classify quiet-baseline inputs as `QUIET`, and enforce `STANDBY` when uncalibrated or when RF inputs are stale.
  - Production files (`deck/deck_server.py`, `deck/amap_es56.js`, `deck/rf_collector.py`, `deck/deck_watchdog.sh`, `deck/deck_supervisor.py`) contain zero premature references to `deck/lab/rfmap`.
- **Command:**
  ```sh
  python3 -m unittest tests/test_rfmap_lab.py tests/test_lab_runtime_and_isolation.py
  python3 deck/lab/rfmap/gates.py --json
  ```

---

## Gate 2 — On-Device Stationary Calibration & Zero-Mock Live Inference

- **Operator calibration workflow (stationary tablet):**
  ```sh
  # 1. Record quiet apartment baseline (empty rooms)
  python3 /root/deck/lab/rfmap/calibrate.py \
    --mode quiet \
    --ceiling-z 2.6 \
    --tablet-anchor 8.5,5.5,0.9 \
    --samples 15 --interval-s 1.0

  # 2. Record walk-through perturbation profile for each calibrated room
  python3 /root/deck/lab/rfmap/calibrate.py \
    --mode room --room-id living_room --samples 15 --interval-s 1.0

  # 3. Run stationary live inference worker (opt-in required)
  DECK_LAB_RFMAP=1 python3 /root/deck/lab/rfmap/worker.py --once --json
  ```
- **Pass criteria:**
  - `/data/local/lab/rfmap/room_calibration.json` contains a valid `quiet_baseline` and at least one calibrated room profile with real measured per-BSSID RSSI variance.
  - `/data/local/lab/rfmap/occupancy_state.json` reports all 8 rooms with valid states (`OCCUPIED`, `QUIET`, `STANDBY`) and strictly enforces `STANDBY` for any uncalibrated room.

---

## Gate 3 — 20-Minute Memory & Stability Soak

- **Command (run alongside production stack + RFMap worker):**
  ```sh
  python3 /root/deck/lab/rfmap/soak.py \
    --samples 21 --interval 60 \
    --out-dir /data/local/lab/rfmap \
    --rss-budget-mb 350
  ```
- **Pass criteria (evaluated via `deck.lab.gates.evaluate_soak_gate`):**
  - Continuous 20-minute (`>= 1200s`) soak alongside the production stack recorded at `/data/local/lab/rfmap/latest_soak.json` with `status == "PASS"`.
  - Combined production + lab pipeline RSS remains strictly under **350 MB** (`deck/STAGE2_REPORT.md:L15`). When bridging both lab engines (`rf_room_map.py` feeding `rfmap/worker.py --room-map-state /data/local/lab/rf_room_map/room_map_state.json`), both daemons must run concurrently during the 20-minute soak and are jointly counted via `LAB_PROC_PATTERNS` inside the 350 MB budget.
  - Zero OOM events (`new_oom_events == []`) and zero restarts of `deck_server.py`, `rf_collector.py`, or `lte_watch.py`.

---

## Gate 4 — Production Promotion Blueprint (Blocked Until Gates 1–3 Pass)

> **Decoupled read-only status exception (permitted prior to Gate 4):**
> `deck/deck_server.py` may expose a standalone, read-only `GET /api/rfmap` endpoint (strictly isolated from `/api/stage2`, `s2_bundle`, `get_s2_snapshot`, and `meta_api`, and enforcing `STANDBY` with `null` probabilities/confidences whenever uncalibrated, stale, or Gate 4 is `BLOCKED`), paired with an opt-in, off-by-default `RF MAP` toggle overlay in `deck/map_es56.html` and `deck/amap_es56.js`. Live production wiring into `/api/stage2` remains **strictly blocked** until Gates 1–3 all pass.

Once `deck/lab/rfmap/gates.py` reports `graduation_ready: true`:

1. **`deck/deck_server.py` (`L3459` `/api/stage2` and `L3597` `meta_api`)**
   - Read `/data/local/lab/rfmap/occupancy_state.json` (read-only, non-blocking, staleness-checked) and attach a `rfmap_occupancy` field to `/api/stage2` (defaulting to `{"overall_state": "STANDBY", "reason": "NO_RF_INPUT"}` when absent or stale).
2. **`deck/amap_es56.js` (`L81–L92`)**
   - Promote the opt-in read-only occupancy overlay layer coloring the 8 room polygons by `OCCUPIED` / `QUIET` / `STANDBY` state and displaying per-room probability and 3D volume confidence (strictly offline, Chrome 56 ES5 compatible) with live `/api/rfmap` data once Gate 4 is `READY`.
