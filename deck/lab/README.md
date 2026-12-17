# `deck/lab/` — Isolated RF & Spatial Sensing Sandbox

An isolated workspace for passive hardware capability audits and experimental sensing prototypes on the TB-X704V (`LineageOS 18.1` / Ubuntu 22.04 chroot) stack.

## Operating Guarantees
- **ZERO-MOCK**: Every capability field is measured live or explicitly marked `STANDBY` / `UNAVAILABLE` with its measured reason.
- **OFFLINE-FIRST**: Standard library + on-device binaries only; zero external network requests.
- **SELF-HEALING**: Never stops or restarts supervised production daemons (`deck_supervisor.py` / `deck_watchdog.sh`), never opens `/dev/diag`, and never writes to `/root/deck/rf.db`, `/data/adb/edge-core/*.json`, or `/root/deck/lte/ring/`.

## Directory Layout
```
deck/lab/
├── audit/
│   └── passive_audit.py   # Single-command passive read-only hardware auditor
├── experiments/           # Active experimental sensing prototypes
├── legacy/                # Quarantined ad-hoc probes (fail-closed)
├── data/                  # Gitignored runtime outputs & raw audit evidence logs
├── lab_guard.py           # Execution guard (production write-blocker + daemon PID monitor)
└── README.md
```

## Usage

### 1. Run the Passive Capability Audit
```sh
python3 /root/deck/lab/audit/passive_audit.py
```
Outputs:
- `/root/deck/lab/rf_capabilities.json` — structured capability report covering Wi-Fi (`SIGNAL_POLL`, `STATUS`, `SCAN_RESULTS`, 802.11mc RTT via `nl80211`, `con_mode` sysfs permissions), BLE, LTE DIAG (without opening `/dev/diag`), GNSS, and SLPI/QMI IMU.
- `/root/deck/lab/data/audit_<YYYYMMDD_HHMMSS>/` — raw evidence logs and daemon PID continuity report.

### 2. Run an Experimental Sensing Script Safely
Place prototypes in `deck/lab/experiments/` and launch them through `lab_guard.py`:
```sh
python3 /root/deck/lab/lab_guard.py /root/deck/lab/experiments/my_probe.py
```
`lab_guard.py` snapshots all five supervised production daemon PIDs before and after the run, injects a runtime write-blocker for production telemetry paths and `/dev/diag`, and exposes an isolated output directory via `GHOST_LAB_DATA_DIR`.
