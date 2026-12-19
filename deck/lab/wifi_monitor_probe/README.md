# `deck/lab/wifi_monitor_probe` — Dual-Mode Wi-Fi Monitor Lab Spike

Isolated R&D spike for the Lenovo Tab 4 10 Plus (`TB-X704V`, kernel `3.18.140`, `prima` Wi-Fi driver) to:
1. Safely test zero-rebuild `prima` monitor mode (`/sys/module/wlan/parameters/con_mode=4`) over an out-of-band control plane (**ADB** or **USB RNDIS**) with an independent forked rollback watchdog.
2. Capture raw IEEE 802.11 radiotap frames (AP beacons, client probe requests, deauth/disassoc) via `AF_PACKET` (`ETH_P_ALL`) into a 50 MB size-capped PCAP + JSONL ring.
3. Audit external USB monitor adapter readiness (Atheros AR9271 `0cf3:9271` + `CONFIG_MODULES=y` / `ath9k_htc`) in read-only mode without touching `wlan0`.

## Guardrails

- **Hardware Feasibility First:** WCN firmware acceptance of `con_mode=4` and radiotap header emission remain unverified on-device until the first ADB probe run completes.
- **Production Isolation:** All code lives inside `deck/lab/wifi_monitor_probe/`. Never modifies `boot/99-deck.sh`, `deck/deck_watchdog.sh`, `deck/rf_collector.py`, `deck/deck_server.py`, `/dev/diag`, or `:8400`.
- **ZERO-MOCK:** Never synthesizes fake probe requests, deauth frames, or radiotap records. Emits explicit `STANDBY_*` states whenever opt-in, control plane, sysfs, firmware, or kernel drivers are unavailable.
- **OFFLINE-FIRST:** Python 3 standard library only (`socket`, `struct`, `fcntl`, `signal`, `json`, `os`, `subprocess`, `gzip`). Zero external network calls.
- **SELF-HEALING:** Enforces a hard maximum monitor window (default 60s, max 300s), exclusive `flock` lockfile, atomic JSON writes, and a detached forked watchdog that restores `con_mode=0` and `wlan0` uplink on normal exit, timeout, `SIGINT`, `SIGTERM`, or `SIGKILL`.
- **Memory & Disk Bounds:** Combined production + lab RSS `< 350 MB`; ring artifacts trimmed oldest-first at `50 MB`.
- **Non-Goal:** Does not inject 802.11 frames, crack handshakes, or stream raw PCAP over HTTP `:8400`.

## Chroot `/sys` Limitation

`boot/99-deck.sh:L482-L540` mounts `/proc`, `/dev`, `/dev/pts`, and `/data/misc/wifi/sockets` into the Ubuntu chroot, **omitting `/sys`**. Running `probe.py` inside the standard chroot detects that `/sys/module/wlan/parameters/con_mode` is absent, leaves `wlan0` untouched, and exits `0` with `STANDBY_SYSFS_ABSENT`, instructing the operator to run from the Android host over ADB.

`usb_audit.py` reads 18-byte USB device descriptors directly from `/dev/bus/usb/BBB/DDD`, so it works both inside the chroot and on the Android host.

## Usage

### 1. Zero-Rebuild `prima` Monitor Probe (Android host over ADB or USB RNDIS)

```sh
# Dry-run without opt-in -> exits 0 with STANDBY_OPT_IN_DISABLED
python3 deck/lab/wifi_monitor_probe/probe.py --json

# Live bounded 60-second probe over ADB shell (requires root + active ADB or USB RNDIS)
DECK_LAB_WIFI_MONITOR=1 python3 deck/lab/wifi_monitor_probe/probe.py --duration 60 --json
```

Outputs under `deck/lab/wifi_monitor_probe/out/`:
- `wifi_mon_<ts>_<seg>.pcap` (`DLT_IEEE802_11_RADIO` = 127) and `.jsonl` (50 MB oldest-first ring cap)
- `status.json` and `latest_probe.json` (atomic writes)
- `rollback_history.jsonl` and `rollback_status.json`

### 2. Read-Only External USB Monitor Adapter Audit

```sh
# Safe to run inside chroot or Android host; never touches wlan0
python3 deck/lab/wifi_monitor_probe/usb_audit.py --json
```

### 3. Manual Rollback / Out-of-Band Control-Plane Check

```sh
# Check active ADB / USB RNDIS control plane
python3 deck/lab/wifi_monitor_probe/rollback.py --check-oob --json

# Emergency manual restore of con_mode=0 and wlan0 STA uplink
python3 deck/lab/wifi_monitor_probe/rollback.py --restore --json
```

### 4. Evaluate Graduation Gates

```sh
python3 deck/lab/wifi_monitor_probe/gates.py --json
```

## Standardized Status Values

| Status | Meaning |
|---|---|
| `STANDBY_OPT_IN_DISABLED` | `DECK_LAB_WIFI_MONITOR=1` is not set. Exits `0`; zero frames written. |
| `STANDBY_LOCK_CONTENTION` | Another probe holds `out/wifi_monitor_probe.lock`. Exits `0`. |
| `STANDBY_NO_OOB_CONTROL` | No active ADB daemon or USB RNDIS interface (e.g. Wi-Fi LAN SSH only). `con_mode` untouched. |
| `STANDBY_SYSFS_ABSENT` | `/sys/module/wlan/parameters/con_mode` is missing (Ubuntu chroot without `/sys`). |
| `STANDBY_FW_REJECTED` | `prima` driver / WCN firmware rejected `con_mode=4` write or readback; rolled back to `0`. |
| `STANDBY_NO_KERNEL_DRIVER` | `usb_audit.py` found missing `CONFIG_MODULES=y` or `ath9k_htc` driver. |
| `STANDBY_NO_USB_ADAPTER` | Kernel module support present, but no USB Wi-Fi monitor adapter is attached. |
| `LIVE_MONITOR` | Bounded `prima` monitor probe completed with clean `con_mode=0` rollback. |
| `LIVE_READY` | External USB monitor adapter (e.g. AR9271 `0cf3:9271`) and kernel driver are ready. |

See [`GRADUATION.md`](GRADUATION.md) for full real-signal verification and promotion criteria.
