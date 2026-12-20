# Optical Probe Lab Spike — Graduation Gates & Production Promotion Plan

Production promotion is **strictly blocked** until all prerequisite on-device gates (Gates 1–3) pass with recorded artifacts under `/data/local/lab/optical_probe/` and are verified via:

```sh
python3 /root/deck/lab/optical_probe/gates.py --json
```

---

## Gate 1 — Stage A Camera Feasibility & Ownership Probe
- **Command:**
  ```sh
  python3 /root/deck/lab/optical_probe/probe.py --json \
    --output /data/local/lab/optical_probe/capability_report.json
  ```
- **Pass criteria:**
  - `capability_report.json` confirms a viable capture backend (`ownership.recommended_backend` in `{"v4l2", "camera2_bridge"}`) on the live TB-X704V device.
  - Zero-mock compliance: absent camera nodes or permission errors report explicit `STANDBY_*` reason codes.

---

## Gate 2 — Stage B Real-Signal Witness & RF Correlation Verification
- **Command:**
  ```sh
  DECK_LAB_OPTICAL_PROBE=1 python3 /root/deck/lab/optical_probe/witness.py --interval 1.0
  # After covering/uncovering lens and waving hand during an RF alert, stop cleanly and run:
  python3 /root/deck/lab/optical_probe/verify.py --json
  ```
- **Pass criteria:**
  - `verify.py` passes all four checks on `optical_samples.jsonl` and `optical_witness.jsonl`:
    1. Lens-covered vs. lit-room luminance delta exceeds threshold.
    2. Hand-wave motion energy spike rises above the static noise floor.
    3. At least one RF alert (`WATCHLIST_SEEN`, `NEW_BSSID`, `EVIL_TWIN`, `NEW_CELL`, `CELL_RECONFIG`, or `PAGING_SPIKE`) correlates within the alignment window.
    4. Aggregate JSONL storage stays within the `RotatingJsonlWriter` byte cap and `optical_probe.lock` is cleanly released.

---

## Gate 3 — 20-Minute Memory & Stability Soak
- **Command (run alongside active Stage B witness and normal production stack):**
  ```sh
  python3 /root/deck/lab/optical_probe/soak.py --samples 21 --interval 60
  ```
- **Pass criteria:**
  - Combined production + lab pipeline RSS remains strictly under **350 MB** across the full 20-minute window (`elapsed_sec` / `duration_nominal_sec >= 1200`).
  - Zero OOM killer events (`new_oom_events == []`) and zero downtime or lock contention on `deck_watchdog.sh`, `/dev/diag`, or `:8400`.
  - Artifact recorded at `latest_soak.json` with `status == "PASS"`.

---

## Gate 4 — Production Promotion Blueprint (Blocked Until Gates 1–3 Pass)

Once `gates.py` reports `graduation_ready=True`, promote verified optical witness capabilities into production with minimal blast radius:

1. **`deck/rf_collector.py`**
   - Consume bounded scalar optical witness state from `/data/local/lab/optical_probe/optical_state.json` without blocking existing RF polling loops.
2. **`deck/rf_watchdog.py`**
   - Attach optional optical luminance/motion correlation metadata to matching RF alerts with zero synthetic fields when the backend is in `STANDBY`.
3. **`boot/99-deck.sh`**
   - Add optional non-fatal Camera2 bridge bind-mount setup if Stage A selected `camera2_bridge`.
4. **`deck/index.html`**
   - Surface a concise offline optical witness status indicator consuming local `/api/stage2` data.
