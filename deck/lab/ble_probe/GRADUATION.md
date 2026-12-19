# BLE Lab Probe — Graduation Gates & Production Promotion Blueprint

Production promotion into `deck/rf_collector.py`, `rf.db`, and `deck/rf_watchdog.py` is **strictly blocked** until all graduation gates pass with recorded on-device artifacts under `deck/lab/ble_probe/out/` and are verified via:

```sh
python3 /root/deck/lab/ble_probe/verify.py --beacon-mac <KNOWN_BEACON_MAC>
```

---

## Gate 1 — Real-Signal Beacon Verification

- **Pass criteria:**
  - Opt-in passive scan captures live BLE advertisements from a known physical beacon into `deck/lab/ble_probe/out/ble_ads.jsonl`.
  - Captured frames contain normalized MAC address, integer RSSI strictly within `-110` to `-20` dBm, and valid LTV-parsed `ad_types` structures.
  - `synthetic_frames == 0` across all runs (ZERO-MOCK).

---

## Gate 2 — 30-Minute WCN3680B Wi-Fi Coexistence & RSS Soak

- **Command:**
  ```sh
  DECK_LAB_BLE_PROBE=1 python3 /root/deck/lab/ble_probe/probe.py --scan --duration 1800 --soak-report
  ```
- **Pass criteria:**
  - Full 30-minute (`>= 1800 s`) passive BLE soak completes on at least one verified backend.
  - `deck_state.json` maintains continuous `wifi=LIVE` updates with **zero `wlan0` disconnects** and **zero `wpa_supplicant` failures**.
  - `/dev/diag` (`lte_watch.py`), `deck_watchdog.sh`, and `:8400` (`deck_server.py`) experience zero dropouts.
  - Combined production + lab pipeline RSS remains strictly under **350 MB**.

---

## Gate 3 — `rf.db` `ble` Table Schema & Bounded Retention Design

Before replacing `st["ble"] = "STANDBY_STACK_LOCKED"` at `deck/rf_collector.py:L330`, add the following table and retention rule to `deck/rf_collector.py:L29-L59`:

```sql
CREATE TABLE IF NOT EXISTS ble(
    mac TEXT PRIMARY KEY,
    addr_type TEXT,
    name TEXT,
    company_id TEXT,
    ad_types TEXT,
    rssi INTEGER,
    seen_count INTEGER DEFAULT 1,
    first REAL,
    last REAL
);
CREATE INDEX IF NOT EXISTS idx_ble_last ON ble(last);
```

- **Bounded retention rule:**
  - Add `"ble": RETENTION_S` (7 days, matching `rssi_hist` and `cells`) to `TABLE_RETENTION_S` in `deck/rf_collector.py` and prune rows where `last < now - RETENTION_S` in `prune_db()`.
  - Record historical RSSI samples into existing `rssi_hist` using key `"b:" + mac` with the existing 60-second rate limit (`hist_add`).
  - Cap total distinct rows in `ble` (e.g., `10,000` most recent MACs) to bound SQLite WAL growth from BLE RPA (Resolvable Private Address) rotation.

---

## Gate 4 — BLE Tracker Detection Rules Validation (`deck/rf_watchdog.py`)

Before enabling BLE tracker rules in `deck/rf_watchdog.py:L5,L264-L267`:

1. Replay recorded real captures from `deck/lab/ble_probe/out/ble_ads.jsonl` (including known physical AirTag/Tile/SmartTag/Chipolo beacons and benign ambient devices).
2. Validate Manufacturer Specific Data (`0xFF`, e.g., Apple FindMy company ID `0x004C` payload type `0x12`) and 16-bit Service Data (`0x16`, e.g., Tile `0xFEED`, Google Find My Device `0xFEAA` / `0xF24A`, Samsung SmartTag `0xFD5A`) fingerprints against recorded captures.
3. Require sustained temporal persistence across multiple scan intervals before alerting so transient passers-by do not trigger false positives.
4. Keep `rules_active` reporting BLE rules only when `deck_state.json["ble"] == "LIVE"`, degrading automatically to `STANDBY` whenever the BLE backend disconnects or Wi-Fi coexistence aborts scanning.
