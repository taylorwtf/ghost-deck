# Isolated Dual-Path GNSS Lab Probe (`deck/lab/gnss_probe/`)

Isolated Python 3 standard-library R&D spike for restoring real offline GNSS fixes, satellite C/N0 telemetry, and geotagged GeoJSON exports on the Lenovo TB-X704V without touching production daemons (`deck/deck_watchdog.sh`, `deck/deck_supervisor.py`, `deck/rf_collector.py`, `deck/gnss_log.py`, `/dev/diag`, or `:8400`).

## Dual-Path Architecture

1. **Path A — USB-C OTG Serial GNSS (`probe.py` + `nmea_capture.py`)**:
   - Hardware preflight for `/dev/ttyACM*`, `/dev/ttyUSB*`, `/dev/bus/usb`, kernel serial drivers (`cdc_acm`, `usbserial`, `ftdi_sio`, `cp210x`, `pl2303`), and OTG VBUS permissions.
   - Pure POSIX `termios` + `select` serial reader with strict NMEA-0183 checksum validation (GGA, GSV, RMC) and optional UBX `NAV-PVT` frame decoding.
   - Atomic status snapshots (`/data/local/lab/gnss_probe/status.json`), verified-only fix log (`/data/local/lab/gnss_probe/gnss_lab.jsonl`), and lifecycle/recovery events (`/data/local/lab/gnss_probe/events.jsonl`).
2. **Path B — Non-Intrusive Read-Only MSM8953 Modem Audit (`modem_audit.py`)**:
   - Inspects `/dev/smdcntl*`, `qmuxd` sockets, and `/proc` holders of `/dev/diag`.
   - Never opens `/dev/diag`; skips DIAG probing safely (`STANDBY_DIAG_BUSY`) whenever `lte_watch.py` or another process holds `/dev/diag`.
   - Records QMI LOC and DIAG GNSS log code (`0x1476`, `0x1477`, `0x1478`) maintenance-window readiness to `/data/local/lab/gnss_probe/modem_audit.json`.

## Guardrails

- **Opt-in required**: Must set `DECK_LAB_GNSS_PROBE=1`; otherwise exits `0` with `STANDBY_OPT_IN_DISABLED` and zero synthetic rows.
- **ZERO-MOCK**: Absent receivers or indoor no-fix conditions report explicit `STANDBY_*` states (`STANDBY_OPT_IN_DISABLED`, `STANDBY_NO_USB_SERIAL`, `STANDBY_USB_PERM_DENIED`, `STANDBY_NO_FIX`, `STANDBY_DIAG_BUSY`, `STANDBY_LOCK_CONTENTION`) with `null` coordinates and zero synthetic rows.
- **OFFLINE-FIRST**: Python 3 standard library only (`termios`, `select`, `fcntl`, `json`, `sqlite3`, `struct`); zero outbound network calls.
- **SELF-HEALING**: Non-blocking exclusive `flock` lockfile, clean FD teardown on USB disconnect or `SIGTERM`/`SIGINT`, and capped exponential backoff reconnect.
- **Memory budget**: Combined production + lab RSS strictly under 350 MB.

## Usage (inside TB-X704V chroot)

```sh
# 1. Preflight + read-only modem audit (no capture)
DECK_LAB_GNSS_PROBE=1 python3 /root/deck/lab/gnss_probe/probe.py --preflight-only --json

# 2. Outdoor USB-C OTG serial capture (180 seconds)
DECK_LAB_GNSS_PROBE=1 python3 /root/deck/lab/gnss_probe/probe.py --capture-seconds 180

# 3. Standalone read-only MSM8953 modem audit
python3 /root/deck/lab/gnss_probe/modem_audit.py --json

# 4. Gate 2 20-minute RSS/OOM/restart soak (run in parallel with probe.py capture)
python3 /root/deck/lab/gnss_probe/soak.py --samples 21 --interval 60 --json

# 5. Offline verification & graduation gate check
python3 /root/deck/lab/gnss_probe/verify.py
python3 /root/deck/lab/gnss_probe/gates.py
```

See `GRADUATION.md` for Gate 1–4 promotion criteria.
