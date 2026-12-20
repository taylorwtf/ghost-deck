# Wi-Fi Monitor Lab Spike — Graduation Gates & Production Promotion Plan

Promotion into `deck/rf_collector.py`, `deck/amap_es56.js`, and `deck/index.html` is **strictly blocked** until Gates 1–4 all pass with recorded on-device artifacts under `deck/lab/wifi_monitor_probe/out/` and are verified via:

```sh
python3 deck/lab/wifi_monitor_probe/gates.py --json
```

---

## Gate 1 — Real-Signal Radiotap Capture Verification

- **Command (Android host over ADB shell):**
  ```sh
  DECK_LAB_WIFI_MONITOR=1 python3 /data/local/linux/root/deck/lab/wifi_monitor_probe/probe.py --duration 60 --json
  ```
- **Pass criteria:**
  - WCN firmware accepts `con_mode=4` (no `STANDBY_FW_REJECTED`).
  - Captured `.pcap` files under `out/` contain a valid libpcap global header with `DLT_IEEE802_11_RADIO` (`127`) and valid radiotap packets.
  - Captured `.jsonl` files under `out/` contain:
    - `>= 1` real AP beacon (`frame_type == "beacon"`) with valid radiotap header and RSSI in `[-100, -15]` dBm.
    - `>= 1` real client probe request (`frame_type == "probe_req"`) with valid radiotap header and RSSI in `[-100, -15]` dBm.
  - Zero fabricated or synthetic frames.

---

## Gate 2 — Rollback Reliability (3 Consecutive Clean Cycles + `SIGKILL` Drill)

- **Procedure:**
  1. Run 2 normal bounded monitor probes and 1 crash-recovery drill where the capture worker receives `SIGKILL` mid-capture while `con_mode=4` is active.
  2. Confirm the independent forked watchdog in `rollback.py` restores `con_mode=0` and `wlan0` IPv4 connectivity within **15 seconds**.
- **Pass criteria:**
  - `out/rollback_history.jsonl` ends with **>= 3 consecutive** entries where `clean == true`, `con_mode_after == 0`, and `recovery_elapsed_sec <= 15.0`.
  - Production daemons (`deck_watchdog.sh`, `/dev/diag`, `:8400`) remain healthy across all cycles.

---

## Gate 3 — Memory & Disk Budget

- **Pass criteria:**
  - Peak combined production + lab RSS recorded in `out/latest_probe.json` is strictly `< 350.0 MB`.
  - Total ring artifacts (`wifi_mon_*.pcap` + `wifi_mon_*.jsonl`) under `out/` remain `<= 50 MiB` (`52,428,800` bytes) with oldest-first eviction verified.

---

## Gate 4 — Resolved Uplink Policy

Switching internal `wlan0` to `con_mode=4` drops Wi-Fi LAN uplink (`ssh :2222` and HTTP `:8400`). Before graduating monitor capture into production, one of two uplink policies must be resolved and recorded:

1. **Dual-Radio USB Policy (`dual_radio_usb`) — Preferred:**
   - External AR9271 (`0cf3:9271`) USB adapter attached and `CONFIG_MODULES=y` + `ath9k_htc` kernel support landed so `usb_audit.py` records `status == "LIVE_READY"` in `out/latest_usb_audit.json`.
   - Internal `wlan0` remains in `con_mode=0` STA mode for uninterrupted LAN UI/SSH uplink while `wlan1`/`mon0` handles continuous passive monitor capture.
2. **Scheduled Maintenance Window Policy (`scheduled_maintenance_window`):**
   - Operator explicitly approves time-bounded maintenance windows (with ADB/RNDIS fallback and `RollbackSupervisor` enabled) by recording `out/uplink_policy.json`:
     ```json
     {
       "policy": "scheduled_maintenance_window",
       "approved": true,
       "notes": "Operator-approved scheduled windows with ADB/RNDIS recovery."
     }
     ```

---

## Gate 5 — Production Integration Blueprint (Blocked Until Gates 1–4 Pass)

Once `gates.py` reports `graduation_ready=True`:

1. **`deck/rf_collector.py` (`L151–L226`):**
   - Add an optional, non-blocking passive monitor summary reader (or dedicated dual-radio `wlan1` worker) that ingests client probe requests, deauth/disassoc events, and radiotap RSSI/channel metadata into `rf.db` without blocking `wpa_supplicant` `SCAN_RESULTS`.
   - Preserve `STANDBY_*` reporting whenever the monitor radio is absent or disabled.
2. **`deck/index.html`:**
   - Surface passive client probe counts, deauth/disassoc alert indicators, and monitor-radio status in the `WIFI-BLE` and `TACTICAL` panels using strict ES5 syntax (`var`/`function`, offline-first, zero raw PCAP streaming over `:8400`).
3. **`deck/amap_es56.js`:**
   - Optionally overlay passive client probe RSSI / deauth anomaly indicators onto the local tactical map layer from `/api/stage2` without external network calls.
