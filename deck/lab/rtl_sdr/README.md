# `deck/lab/rtl_sdr` — Userspace `libusb` RTL-SDR Probe & Capture Spike

Isolated R&D spike for validating userspace `librtlsdr` / `libusb` access to RTL2832U USB dongles on the Lenovo Tab 4 10 Plus (`TB-X704V`, LineageOS 18.1, Ubuntu 22.04 arm64 chroot) **without** compiling `dvb_usb_rtl28xxu.ko` or modifying any production daemon.

## Guardrails
- **Isolated:** Runs manually outside `deck/deck_watchdog.sh`. Never touches `/dev/diag`, `boot/99-deck.sh`, or `:8400`.
- **Zero-Mock:** Reports `STANDBY` and emits zero frames when no RTL2832U dongle is attached or preflight checks fail.
- **Offline-First:** Uses only locally installed binaries (`rtl_test`, `rtl_433`, `dump1090`/`readsb`). Zero outbound network calls at runtime.
- **Self-Healing:** Closes `libusb` handles cleanly on disconnect/brownout, logs to `out/events.jsonl`, and retries with capped exponential backoff.
- **Memory-Bounded:** Monitors combined production + lab RSS against the 350 MB budget (`deck/STAGE2_REPORT.md:L15`).

## Offline Chroot Prerequisites (TB-X704V Ubuntu 22.04 arm64)
Pre-install packages offline (or via local `.deb` cache pushed over `adb`) inside `/data/local/linux`:
- `libusb-1.0-0` + `rtl-sdr` (provides `librtlsdr` and `rtl_test`)
- `rtl-433` (for 433 MHz ISM decoding) and/or `dump1090-fa` / `dump1090-mutability` / `readsb` (for 1090 MHz ADS-B decoding)

> **Chroot `/sys` note:** `boot/99-deck.sh:L194` bind-mounts `/dev` (exposing `/dev/bus/usb`) into `$CH/dev` but does not mount `/sys`. Both `probe.py` and `capture.py` enumerate RTL2832U devices via `libusb` and direct 18-byte USB descriptor reads from `/dev/bus/usb/BBB/DDD`, so they still function even if `/sys/bus/usb/devices` is absent.

> **OTG VBUS power note:** `boot/99-deck.sh:L201` writes `input_current_max` (charging input limit, not OTG host VBUS output). RTL2832U dongles draw ~250–300 mA. Always test with `--power-mode direct-otg` first, and switch to `--power-mode powered-y-cable` if USB resets or brownouts occur.

## Usage (inside TB-X704V chroot at `/root/deck`)

### 1. Hardware Feasibility Probe (Gate 1)
```sh
# 60-second sustained rtl_test + OTG VBUS + /dev/bus/usb + libusb probe
python3 /root/deck/lab/rtl_sdr/probe.py --power-mode direct-otg --duration 60

# Environment-only check (no rtl_test)
python3 /root/deck/lab/rtl_sdr/probe.py --skip-rtl-test
```
Outputs structured JSON to `deck/lab/rtl_sdr/out/probe_<ts>.json` and `out/latest_probe.json`.

### 2. Real-Signal Offline Capture (Gate 2)
```sh
# 433.92 MHz ISM sensors via local rtl_433
python3 /root/deck/lab/rtl_sdr/capture.py --mode ism433

# 1090 MHz ADS-B frames via local dump1090/readsb (strictly offline, no --net)
python3 /root/deck/lab/rtl_sdr/capture.py --mode adsb1090

# Single-shot STANDBY / preflight check
python3 /root/deck/lab/rtl_sdr/capture.py --mode ism433 --once
```
Outputs:
- Authentic decoded frames: `out/capture_<mode>_<ts>.jsonl`
- Live status: `out/status.json`
- Disconnect/recovery events: `out/events.jsonl`

### 3. 20-Minute RSS & OOM Soak Monitor (Gate 3)
```sh
python3 /root/deck/lab/rtl_sdr/soak.py --samples 21 --interval 60
```

### 4. Evaluate Graduation Gates (Gates 1–4)
```sh
python3 /root/deck/lab/rtl_sdr/gates.py
```
See [`GRADUATION.md`](GRADUATION.md) for the full promotion criteria into `deck/rf_collector.py`, `deck/index.html`, and `deck/amap_es56.js`.
