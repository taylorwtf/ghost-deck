# GNSS Lab Probe — Graduation Gates & Production Promotion Plan

Production promotion into `deck/rf_collector.py`, `rf.db` table `gnss`, and `/api/export/geojson` is **strictly blocked** until Gates 1–3 all pass with recorded on-device artifacts under `lab_runtime_dir("gnss_probe")` (default `/data/local/lab/gnss_probe/`, overridable via `DECK_LAB_RUNTIME_ROOT`) and are verified via:

```sh
python3 /root/deck/lab/gnss_probe/gates.py
```

---

## Gate 1 — Real-Signal Outdoor Verification & Unplug-Replug Recovery

- **Command (outdoors with USB-C OTG NMEA-0183 / UBX receiver attached):**
  ```sh
  DECK_LAB_GNSS_PROBE=1 python3 /root/deck/lab/gnss_probe/probe.py --capture-seconds 180
  ```
- **Pass criteria:**
  - Records at least **10 consecutive valid 3D fixes** in `lab_runtime_dir("gnss_probe") / "gnss_lab.jsonl"` (`/data/local/lab/gnss_probe/gnss_lab.jsonl`) with non-null `lat`, `lon`, `alt`, `sats >= 4`, and `cn0 > 0`.
  - Clean unplug-replug recovery logged in `lab_runtime_dir("gnss_probe") / "events.jsonl"` (`/data/local/lab/gnss_probe/events.jsonl`): `LIVE_USB_NMEA` (or `LIVE_USB_UBX`) -> `STANDBY_NO_USB_SERIAL` -> `LIVE_USB_NMEA` (or `LIVE_USB_UBX`) with zero leaked file descriptors.
  - Zero-mock compliance: `status.json` reports `synthetic_rows == 0`, and any `STANDBY_*` snapshot (including `STANDBY_NO_USB_DRIVER`) has `lat=null`, `lon=null`, `alt=null`.
  - Read-only MSM8953 modem audit (`lab_runtime_dir("gnss_probe") / "modem_audit.json"`) completes with `diag_opened == false` and skips `/dev/diag` safely whenever `lte_watch.py` holds it.
- **Verification:**
  ```sh
  python3 /root/deck/lab/gnss_probe/verify.py
  ```

---

## Gate 2 — 20-Minute Memory & Stability Soak

- **Pass criteria:**
  - Combined production + lab pipeline RSS remains strictly under **350 MB** (`deck/STAGE2_REPORT.md:L15`) across a full **20-minute (1200 s)** capture soak.
  - Zero OOM killer events (`new_oom_events == []`) and zero disturbances to `deck/deck_watchdog.sh`, `/dev/diag` (`lte_watch.py`), or `:8400` (`deck_server.py`).
  - Artifact recorded at `lab_runtime_dir("gnss_probe") / "latest_soak.json"` (`/data/local/lab/gnss_probe/latest_soak.json`) with `status == "PASS"`.

---

## Gate 3 — GeoJSON Export Dry-Run

- **Pass criteria:**
  - Verified rows from `lab_runtime_dir("gnss_probe") / "gnss_lab.jsonl"` load cleanly into the exact `rf.db` schema `gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL)` (`deck/rf_collector.py::db_init`).
  - Projected output forms a valid GeoJSON `FeatureCollection` of `Point` features (`coordinates: [lon, lat]`, non-null `alt`, `sats >= 4`, `cn0 > 0`) matching `deck/deck_server.py::iter_geojson_export` / `deck/deck_server.py::geojson_export`.

---

## Gate 4 — Production Promotion Blueprint (Blocked Until Gates 1–3 Pass)

Once `gates.py` reports `graduation_ready=True` (including programmatic AST verification of the production symbol targets), promote verified GNSS capture into production with minimal blast radius:

1. **`deck/rf_collector.py::main` (`st["gnss"]`)**
   - Replace hardcoded `st["gnss"] = "STANDBY_NO_CLIENT_PATH"` with live state derived from the verified USB serial GNSS worker / atomic `status.json` sidecar under `lab_runtime_dir("gnss_probe")`:
     - `STANDBY_NO_USB_DRIVER` — stock kernel lacks USB serial drivers (`cdc_acm`, `usbserial`, `ftdi_sio`, `cp210x`, `pl2303`).
     - `STANDBY_NO_USB_SERIAL` — USB serial driver present but no USB-C OTG receiver enumerated.
     - `STANDBY_USB_PERM_DENIED` — receiver present but lacks required device permissions.
     - `STANDBY_NO_FIX` — receiver connected indoors / acquiring satellites.
     - `LIVE_USB_NMEA` / `LIVE_USB_UBX` — valid 3D fix with real `sats` and `cn0`.
2. **`deck/rf_collector.py::db_init` (`rf.db` table `gnss(ts,lat,lon,alt,sats,cn0)`)**
   - Insert only verified fixes (`fix_valid=True`, non-null `lat`, `lon`, `alt`, `sats`, `cn0`) — never synthetic rows or `nofix` placeholders.
3. **`/api/export/geojson` (`deck/deck_server.py::iter_geojson_export`, `deck/deck_server.py::geojson_export`) and `/api/export/gnss` (`deck/deck_server.py::iter_csv_export`)**
   - Automatically begin emitting real geotagged GeoJSON `Point` features with real `alt`, `sats`, and `cn0` telemetry once `rf.db` table `gnss` receives verified rows.

---

## Optional Maintenance-Window MSM8953 DIAG GNSS Follow-Up

- If `lab_runtime_dir("gnss_probe") / "modem_audit.json"` shows `diag_gnss.diag_node.exists == true`, an operator may schedule a dedicated `lte_watch.py` maintenance window to test read-only DIAG GNSS log codes (`0x1476`, `0x1477`, `0x1478` under `DIAG_SUBSYS_GNSS_SOC = 92`) using the same single-consumer guard pattern as `deck/lab/standalone_diag_probe.py`.
- Replacing Android `libloc_stub.so` or modifying LineageOS system partitions remains explicitly out of scope.
