# Chronometer Lab Spike — Graduation Gates & Production Promotion Plan

Production promotion is **strictly blocked** until all prerequisite on-device gates (Gates 1–3) pass with recorded artifacts under `deck/lab/chronometer/out/` and are verified via:

```sh
python3 /root/deck/lab/chronometer/gates.py --json
```

---

## Gate 1 — Non-Destructive Timekeeping Capability Probe
- **Command:**
  ```sh
  DECK_LAB_CHRONOMETER=1 python3 /root/deck/lab/chronometer/probe.py --once --json
  ```
- **Pass criteria:**
  - `out/capabilities.json` parses `/proc/self/status` cleanly (`proc_capabilities.ok == true`) and confirms at least one usable timekeeping path (`can_discipline == true` via `CAP_SYS_TIME` + `adjtimex(2)`/`clock_adjtime(2)`, or `/dev/rtc0` read access `rtc.read_ok == true`).
  - Zero `EPERM` crash loops when Android seccomp blocks privileged syscalls.

---

## Gate 2 — Offline GNSS / Modem QC Fusion & LAN NTPv4 Verification
- **Command:**
  ```sh
  DECK_LAB_CHRONOMETER=1 \
  DECK_LAB_CHRONOMETER_NTP_BIND=127.0.0.1 \
  DECK_LAB_CHRONOMETER_NTP_PORT=1123 \
  python3 /root/deck/lab/chronometer/probe.py --interval 2.0
  ```
- **Pass criteria:**
  - `out/status.json` (or `out/chronometer_lab.jsonl`) records a verified live reference lock (`state` in `{"LIVE_GNSS", "LIVE_MODEM_QC"}`) with finite `offset_s` and `synthetic_rows == 0`.
  - Zero-mock compliance: when no verified source is available, status degrades to `STANDBY` and LAN NTPv4 responds with `LI=3`, `stratum=16`, `ref_id=INIT`.
  - Zero outbound WAN traffic or DNS lookups (never contacts `129.6.1.1:123`).

---

## Gate 3 — 20-Minute Memory & Stability Soak
- **Command (run alongside active chronometer probe and normal production stack):**
  ```sh
  python3 /root/deck/lab/chronometer/soak.py --samples 21 --interval 60
  ```
- **Pass criteria:**
  - Combined production + lab pipeline RSS remains strictly under **350 MB** across the full 20-minute window (`elapsed_sec` / `duration_nominal_sec >= 1200`).
  - Zero OOM killer events (`new_oom_events == []`) and zero disturbance to `deck_watchdog.sh`, `/dev/diag`, or `:8400`.
  - Artifact recorded at `out/latest_soak.json` with `status == "PASS"`.

---

## Gate 4 — Production Promotion Blueprint (Blocked Until Gates 1–3 Pass)

Once `gates.py` reports `graduation_ready=True`, promote verified offline chronometer logic into production with minimal blast radius:

1. **`deck/deck_supervisor.py` (`L128–L141`)**
   - Replace hardcoded public NIST `129.6.1.1:123` polling with offline GNSS / modem `qc_offset` fusion and bounded RTC holdover.
2. **`deck/rf_collector.py`**
   - Expose non-blocking chronometer lock state, stratum, and offset telemetry in local state snapshots.
3. **`deck/index.html`**
   - Display concise offline time-sync status (`LIVE_GNSS`, `LIVE_MODEM_QC`, or `STANDBY`) from local `/api/stage2`.
