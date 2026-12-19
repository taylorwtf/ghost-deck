# RTL-SDR Lab Spike — Graduation Gates & Production Promotion Plan

Production promotion is **strictly blocked** until all prerequisite on-device gates (Gates 1–3) pass with recorded artifacts under `deck/lab/rtl_sdr/out/` and are verified via:

```sh
python3 /root/deck/lab/rtl_sdr/gates.py
```

---

## Gate 1 — Sustained `rtl_test` Stability & OTG VBUS Verification
- **Command:**
  ```sh
  python3 /root/deck/lab/rtl_sdr/probe.py --power-mode direct-otg --duration 60
  # If direct-otg shows USB resets or brownouts, retest with a powered OTG Y-cable:
  python3 /root/deck/lab/rtl_sdr/probe.py --power-mode powered-y-cable --duration 60
  ```
- **Pass criteria:**
  - `/dev/bus/usb` node for the RTL2832U dongle has `R/W` permissions inside the Ubuntu 22.04 chroot.
  - `rtl_test` detects tuner, reports crystal PPM offset, and sustains **>= 60 seconds** at target sample rate with acceptable sample loss (`<= 0.5%` or `<= 65536` lost bytes) and **zero fatal `libusb` errors**.
  - Zero USB bus resets, re-enumerations, or `dmesg` VBUS overcurrent/brownout warnings.
  - Artifact recorded at `deck/lab/rtl_sdr/out/latest_probe.json` with `overall_status == "PASS"`.
- **Power budget note:** Do **not** rely on `boot/99-deck.sh:L201` (`input_current_max`), which configures charging input current rather than USB-C OTG VBUS host sourcing.

---

## Gate 2 — Offline Real-Signal Decode Verification
- **Command (choose 433 MHz ISM or 1090 MHz ADS-B):**
  ```sh
  # 433 MHz ISM (offline rtl_433)
  python3 /root/deck/lab/rtl_sdr/capture.py --mode ism433

  # OR 1090 MHz ADS-B (offline dump1090 / readsb)
  python3 /root/deck/lab/rtl_sdr/capture.py --mode adsb1090
  ```
- **Pass criteria:**
  - At least **1 authentic decoded 433 MHz ISM frame** (`rtl_433 -F json`) or **1 authentic 1090 MHz Mode-S / ADS-B frame** (`dump1090 --raw`) is captured locally with zero outbound network calls and logged to `deck/lab/rtl_sdr/out/capture_*.jsonl`.
  - Zero-mock verification: running `capture.py --once` with no dongle attached reports `STANDBY` and writes zero frame lines.
  - Self-healing verification: unplugging and replugging the dongle during capture logs a disconnect event to `out/events.jsonl`, transitions to `STANDBY`, retries with capped exponential backoff, and recovers cleanly without affecting `deck_watchdog.sh`, `/dev/diag`, or `:8400`.

---

## Gate 3 — 20-Minute Memory & Stability Soak
- **Command (run alongside live capture and normal production stack):**
  ```sh
  python3 /root/deck/lab/rtl_sdr/soak.py --samples 21 --interval 60
  ```
- **Pass criteria:**
  - Combined production + lab pipeline RSS remains strictly under **350 MB** (`deck/STAGE2_REPORT.md:L15, L73-L74`) across the full 20-minute window.
  - Zero OOM killer events (`dmesg` / `last_kmsg` clean) and zero restarts of `deck_watchdog.sh`, `/dev/diag` (`lte_watch.py` / `qcsuper`), or `:8400` (`deck_server.py`).
  - Artifact recorded at `deck/lab/rtl_sdr/out/latest_soak.json` with `status == "PASS"`.

---

## Gate 4 — Production Integration Blueprint (Blocked Until Gates 1–3 Pass)

Once `gates.py` reports `graduation_ready=True`, promote verified userspace RTL-SDR code into production with minimal blast radius:

1. **`deck/rf_collector.py` (`L193–L212`, specifically `L204`)**
   - Replace hardcoded `st["rtl_sdr"] = "PRESENT_NO_KERNEL_DRIVER"` at `L204` with live userspace state derived from `/dev/bus/usb` permission check + optional sidecar status (`deck/lab/rtl_sdr/out/status.json` or promoted collector worker):
     - `STANDBY_NOT_PRESENT` — no RTL2832U dongle enumerated (via `/sys/bus/usb/devices` or `/dev/bus/usb` descriptor fallback).
     - `STANDBY_USB_PERM_DENIED` — dongle present but `/dev/bus/usb` node lacks R/W access.
     - `PRESENT_LIBUSB_READY` — dongle enumerated and `/dev/bus/usb` R/W verified, worker idle.
     - `LIVE_ISM433` / `LIVE_ADSB1090` — active offline capture worker streaming frames.
   - Keep `rf_collector.py` non-blocking (never spawn long-running `rtl_test` inside `usb_poll()`).

2. **`deck/index.html` (`L906`, `L1026`, `L1993`)**
   - `L906` (TACTICAL ribbon): `rbItem("SDR", s.rtl_sdr, ...)` already treats non-`STANDBY` / non-`DOWN` states as live; add concise sub-label (e.g. frame count or mode `433M` / `1090M` when live).
   - `L1026` (WIFI-BLE sensor cards): update the `"RTL-SDR"` tile subtitle from `"hot-plug poll live"` to reflect active userspace `libusb` mode/frame count or `STANDBY`.
   - `L1993` (boot module bay check): `ok = v.indexOf("LIVE") >= 0 || v.indexOf("OK") >= 0` will automatically light up the `rtl_sdr` bay once `s.rtl_sdr` transitions to `LIVE_ISM433` or `LIVE_ADSB1090`.

3. **`deck/amap_es56.js` (Optional ADS-B Track Overlay)**
   - If Gate 2 verified 1090 MHz ADS-B decoding with position-bearing DF17 frames (CPR lat/lon), add an optional offline SVG/canvas track layer in `deck/amap_es56.js` consuming local `/api/stage2` ADS-B contacts (zero external map tiles or API calls; ES5/ES6 compatible).
