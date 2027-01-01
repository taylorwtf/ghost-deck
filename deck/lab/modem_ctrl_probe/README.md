# Ghost Deck Lab Spike: Isolated Two-Stage SMD AT & QMI Capability Probe

## Purpose

On the Lenovo TB-X704V (`MSM8953`), production `deck/modem_log.py` only tails passive
DLF rings, `dumpsys telephony.registry` returns no cell data, Android `rfprobe` hits
binder denial under Magisk `su`, and orphaned scripts (`deck/atdrv.py`, `deck/atdrv2.py`)
hardcode `/dev/at_usb0` without SMD/QMI enumeration or contention guards.

`deck/lab/modem_ctrl_probe/` is an isolated, Python 3 stdlib-only, two-stage R&D probe
that safely inventories internal Qualcomm SMD, AT, and QMI channels inside the chroot
and—only when explicitly opted in—queries uncontested channels for live firmware and RF
status without disturbing `rild`, `qmuxd`, `/dev/diag`, `lte_watch.py`,
`deck_watchdog.sh`, or `:8400`.

## Safety & Opt-In Guards

- **Two-stage separation**:
  - **Stage 1 (passive inventory)**: Always runs read-only using `lstat`/`stat` (plus
    best-effort SELinux xattr read) over `/dev/smd*`, `/dev/smdcntl*`, `/dev/at_usb*`,
    `/dev/socket/qmux_radio/*`, and `/var/run/qmux_radio/*`, and inspects
    `/proc/<pid>/fd` for active holders. Performs **zero** device opens or writes.
  - **Stage 2 (active read-only probe)**: Strictly gated behind
    `DECK_LAB_MODEM_PROBE=1` **and** explicit `--target-node <path>` selection for
    `/dev/smd*` serial nodes. When `DECK_LAB_MODEM_PROBE=1` is unset, the probe writes
    the atomic Stage 1 report and exits cleanly with `STANDBY_OPT_IN_REQUIRED`. When
    `DECK_LAB_MODEM_PROBE=1` is set without `--target-node`, non-control `/dev/smd*`
    nodes are classified neutrally as `smd_char` and skipped with
    `STANDBY_OPT_IN_REQUIRED` and **zero** `os.open()` calls.
- **Exclusive lockfile**: Acquires a non-blocking exclusive `flock` on
  `/data/adb/edge-core/modem_ctrl_lab.lock` refusing symlinks via `O_NOFOLLOW`; exits
  cleanly with `STANDBY_LOCK_CONTENDED` on contention.
- **Per-node `/proc` open-FD contention guard**: Re-scans `/proc/<pid>/fd` under the
  exclusive `flock` immediately before opening each targeted node so mid-run daemon
  claims are never disturbed. Any exclusive character device node held by `rild`,
  `qmuxd`, `lte_watch.py`, or any other process is skipped with `STANDBY_NODE_BUSY`.
  Shared `qmuxd`-held Unix domain sockets (`qmux_socket`) remain connectable for
  read-only QMI client sessions (or report `STANDBY_NO_LISTENER` if no listener is
  active).
- **Strict read-only AT allowlist & serial hygiene**: Only `AT`, `ATI`, `AT+CGMR`,
  `AT+CSQ`, and `AT+CFUN?` are permitted. Any mutating, chained, or unknown command
  (e.g., `AT+CFUN=`, `AT+COPS=`, `AT$QCNV`) raises `ValueError`. Each query is bounded
  to 1.5 seconds via `select`, flushes unread RX bytes before writing, scans all
  response lines for terminal AT codes (`OK`, `ERROR`, `+CME ERROR:`, `+CMS ERROR:`) so
  trailing URCs do not cause false timeouts, aborts remaining commands if the initial
  `AT` times out, and saves/restores TTY `termios` attributes in `finally`.
- **Read-only QMI QMUX framing**: Minimal stdlib QMUX CTL/DMS/NAS implementation
  supporting DMS (`0x02`) device revision (`0x0023`) and operating mode (`0x002D`) plus
  NAS (`0x03`) serving system (`0x0024`) and signal strength (`0x0020`). Every allocated
  QMI client ID is released via `QMI_CTL_RELEASE_CLIENT_ID` (`0x0023`) in `finally`,
  including on timeout, `SIGTERM`, or `SIGINT`.
- **ZERO-MOCK & OFFLINE-FIRST**: Python 3 standard library only, zero network calls,
  and zero fabricated firmware strings, RF bands, RSSI, RSRP, RSRQ, or cell IDs.
  Unavailable hooks always return explicit `STANDBY_*` codes
  (`STANDBY_OPT_IN_REQUIRED`, `STANDBY_LOCK_CONTENDED`, `STANDBY_NODE_ABSENT`,
  `STANDBY_NODE_BUSY`, `STANDBY_NO_LISTENER`, `STANDBY_PERMISSION_DENIED`,
  `STANDBY_UNSUPPORTED`).

## Unverified Hardware Assumptions

Until an operator executes both stages on the TB-X704V device, the following remain
**unverified hardware assumptions**:

1. Presence, POSIX permissions, SELinux labels, and `rild`/`qmuxd` open-FD contention
   for `/dev/smd*`, `/dev/smdcntl*`, `/dev/at_usb*`, and `qmuxd` Unix sockets inside
   the chroot.
2. Whether any uncontested `/dev/smd*` or `/dev/at_usb*` serial node answers read-only
   AT queries without USB tethering.
3. Whether any uncontested `/dev/smdcntl*` endpoint or `qmuxd` Unix socket accepts QMUX
   client ID allocation and read-only DMS/NAS queries without disturbing `rild` or
   `qmuxd`.

## Real-Signal On-Device Verification Plan

Run Stage 1 first (passive, zero writes) to inspect available nodes and identify
uncontested candidate paths before opting into Stage 2 with explicit `--target-node`
arguments:

```sh
# Stage 1: Passive inventory only (zero device writes, exits with STANDBY_OPT_IN_REQUIRED)
python3 -m deck.lab.modem_ctrl_probe

# Inspect /data/adb/edge-core/modem_ctrl_lab_report.json and confirm:
# - Candidate nodes under /dev/smd* (labeled neutrally as smd_char), /dev/smdcntl*,
#   /dev/at_usb*, or qmux_radio sockets
# - Which specific /dev/smd* path(s) have "busy": false (not held by rild, qmuxd, or lte_watch.py)

# Stage 2: Opt-in read-only AT & QMI probe targeting only operator-approved /dev/smd* paths
# (repeatable --target-node; unselected /dev/smd* nodes are never opened)
DECK_LAB_MODEM_PROBE=1 python3 -m deck.lab.modem_ctrl_probe --target-node /dev/smd7
```

Real-signal verification checks in `/data/adb/edge-core/modem_ctrl_lab_report.json`:
- Live `MSM8953` or `MPSS` firmware strings returned by `ATI` / `AT+CGMR` or QMI DMS
  `Get Device Rev ID` (`0x0023`), **or**
- Valid QMI NAS Serving System (`0x0024`) RF radio interface / PLMN TLVs and Signal
  Strength (`0x0020`) RSSI/RSRP/RSRQ TLVs.
- Zero crashes or restarts of `rild`, `qmuxd`, `lte_watch.py`, `deck_watchdog.sh`, or
  `:8400` during and after the run.

## Graduation Criteria

Do **not** modify production `deck/rf_collector.py`, `deck/modem_log.py`,
`deck/amap_es56.js`, or `deck/index.html` until all of the following pass on-device:

1. Verified live DMS or NAS responses across **30 minutes** of periodic polling.
2. **Zero** `rild` or `qmuxd` restarts during the polling window.
3. **Zero** `/dev/diag` interference with `lte_watch.py` or `deck/lab/standalone_diag_probe.py`.
4. Clean **cold-reboot soak test** with automatic recovery and zero leaked QMI client IDs.

## Offline Verification

Run the offline unit test suite on any host without modem hardware:

```sh
pytest tests/test_lab_modem_ctrl_probe.py -v
```
