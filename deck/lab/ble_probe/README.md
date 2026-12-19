# Ghost Deck Lab Spike: Multi-Backend Isolated BLE Capability Probe & Passive Scanner

## Purpose

Production `deck/rf_collector.py:L330` currently hardcodes `st["ble"] = "STANDBY_STACK_LOCKED"` based on an obsolete stock Android 7.1.1 assumption (`deck/STAGE2_REPORT.md:L20-L21`), leaving BLE tracker detection rules dormant at `deck/rf_watchdog.py:L5`. The Lenovo Tab 4 10 Plus (`TB-X704V`) now runs LineageOS 18.1 on kernel `3.18.140` with live QMI and SMD plumbing and a shared WCN3680B Wi-Fi/Bluetooth combo chip.

`deck/lab/ble_probe/` is an isolated, stdlib-only, offline-first R&D spike that:
1. Audits all four candidate BLE control planes in **read-only discovery mode by default** (< 5 s, zero radio state changes, zero `wlan0` disturbance).
2. Runs an **explicit opt-in passive BLE advertisement scanner** (`DECK_LAB_BLE_PROBE=1` + `--scan`) with continuous WCN3680B Wi-Fi coexistence monitoring and bounded local JSONL ring storage.
3. Never touches production `deck/rf_collector.py`, `deck/rf_watchdog.py`, `deck/index.html`, `deck_watchdog.sh`, `/dev/diag`, or `:8400` until graduation passes.

## Candidate Backends Probed (Read-Only Discovery)

| Backend | On-Device Hook | Status Values |
|---|---|---|
| `android_cli` | `cmd bluetooth_manager help` and `dumpsys bluetooth_manager` | `verified` / `unavailable` / `permission_denied` |
| `linux_hci` | `AF_BLUETOOTH` / `BTPROTO_HCI` raw socket, `/sys/class/bluetooth/hci*`, `btmon` | `verified` / `unavailable` / `permission_denied` |
| `wcnss_smd` | `/dev/smd2` and `/dev/smd3` `lstat`, R/W permissions, `/proc/<pid>/fd` holders | `verified` / `unavailable` / `permission_denied` |
| `usb_otg` | `/sys/bus/usb/devices` Bluetooth class `e0` and USB `hci*` enumeration | `verified` / `unavailable` / `permission_denied` |

## Unverified Hardware Assumptions

Five on-device hooks remain unverified until probed on the live TB-X704V tablet:
1. Android 11 `cmd bluetooth_manager` and `dumpsys bluetooth_manager` accessibility from the Ubuntu chroot.
2. `/dev/smd2` and `/dev/smd3` presence, permissions, and Bluetooth HAL contention.
3. Kernel `3.18.140` `AF_BLUETOOTH` / raw HCI socket and `hci0` support.
4. USB-C OTG external Bluetooth adapter enumeration (USB class `e0` + `hci*`).
5. 2.4 GHz coexistence with `wlan0` on the shared WCN3680B combo chip over a 30-minute passive BLE soak.

## Safety & Opt-In Guardrails

- **Read-only by default**: Running without `--scan` performs read-only capability discovery only and never modifies Bluetooth power state.
- **Explicit opt-in required for scanning**: `--scan` requires `DECK_LAB_BLE_PROBE=1`; otherwise exits cleanly with `STANDBY_OPT_IN_REQUIRED` and zero synthetic frames.
- **Exclusive lockfile**: Acquires non-blocking `flock` on `/data/adb/edge-core/ble_lab.lock` (refusing symlinks via `O_NOFOLLOW`); concurrent runs exit cleanly with `STANDBY_LOCK_CONTENDED`.
- **WCN3680B Wi-Fi coexistence guard**: Continuously polls `wpa_supplicant` (`PING`/`STATUS` only, never `SCAN`) and `/data/adb/edge-core/deck_state.json` (`wifi == "LIVE"` and fresh). Aborts immediately to `STANDBY` if `wlan0` drops, `wpa_supplicant` stops responding, or the BLE backend disconnects.
- **ZERO-MOCK**: Never emits synthetic MACs, fake RSSI values, or mock tracker alerts.
- **OFFLINE-FIRST**: Stdlib-only Python with zero network calls.
- **SELF-HEALING**: Restores prior Bluetooth state on normal exit, exception, or `SIGTERM`/`SIGINT`, and writes bounded JSONL rings under `deck/lab/ble_probe/out/`.
- **Passive-only**: Raw HCI scanning strictly sets `LE_Scan_Type = 0x00` (passive). Active GATT, pairing, and BLE TX/spoofing are out of scope.

## Usage

### 1. Read-Only Capability Discovery (Safe Default)

```sh
python3 -m deck.lab.ble_probe
# or:
python3 /root/deck/lab/ble_probe/probe.py
```

Writes `deck/lab/ble_probe/out/capability_matrix.json` and prints the JSON matrix.

### 2. Opt-In Passive BLE Scan

```sh
DECK_LAB_BLE_PROBE=1 python3 -m deck.lab.ble_probe --scan --duration 60
```

### 3. 30-Minute Coexistence Soak & Graduation Gate Check

```sh
DECK_LAB_BLE_PROBE=1 python3 -m deck.lab.ble_probe --scan --duration 1800 --soak-report
python3 -m deck.lab.ble_probe.verify --beacon-mac AA:BB:CC:DD:EE:FF
```
