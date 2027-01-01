"""Isolated two-stage SMD AT and QMI capability probe for TB-X704V (MSM8953).

This lab package lives under ``deck/lab/modem_ctrl_probe/`` and does NOT modify or
disturb production ``rild``, ``qmuxd``, ``/dev/diag``, ``deck/lte/lte_watch.py``,
``deck/rf_collector.py``, ``deck/modem_log.py``, ``deck/deck_watchdog.sh``,
``deck/amap_es56.js``, ``deck/index.html``, or ``:8400``.

Operating rules:
- ZERO-MOCK: Never fabricate firmware strings, RF bands, RSSI, RSRP, RSRQ, or cell IDs.
  Return explicit ``STANDBY_*`` states whenever hardware hooks are unavailable.
- OFFLINE-FIRST: Python 3 standard library only; zero external network calls.
- SELF-HEALING: Strict read-only AT allowlist, non-blocking exclusive ``flock`` lockfile,
  ``/proc`` open-FD holder contention guard, bounded ``select`` timeouts, and clean FD /
  QMI client ID release on exit, timeout, ``SIGTERM``, or ``SIGINT``.
"""

from __future__ import annotations

import os
import sys
from typing import Dict, Tuple

try:
    from deck.lab.runtime import lab_runtime_dir, lab_runtime_path
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import lab_runtime_dir, lab_runtime_path  # type: ignore

# Opt-in environment variable gating Stage 2 active I/O.
ENV_OPT_IN = "DECK_LAB_MODEM_PROBE"

# Default TB-X704V Ghost Deck lab paths.
DEFAULT_OUT_DIR = str(lab_runtime_dir("modem_ctrl_probe"))
DEFAULT_LOCKFILE = str(lab_runtime_path("modem_ctrl_probe", "modem_ctrl_lab.lock"))
DEFAULT_SOAK_LOCKFILE = str(lab_runtime_path("modem_ctrl_probe", "modem_ctrl_soak.lock"))
DEFAULT_REPORT_PATH = str(lab_runtime_path("modem_ctrl_probe", "modem_ctrl_lab_report.json"))
DEFAULT_SOAK_REPORT_PATH = str(lab_runtime_path("modem_ctrl_probe", "latest_soak.json"))
RSS_BUDGET_MB = 350.0
SOAK_DURATION_S = 30 * 60  # 1800 seconds

# Default Stage 1 passive inventory glob patterns.
DEFAULT_SMD_GLOBS: Tuple[str, ...] = (
    "/dev/smd*",
    "/dev/smdcntl*",
    "/dev/at_usb*",
)
# Default MSM8953 /dev/smd* AT port basenames allowed for Stage 2 active AT probing.
DEFAULT_SMD_AT_PORTS: Tuple[str, ...] = (
    "smd0",
    "smd7",
)
DEFAULT_QMUX_SOCKET_GLOBS: Tuple[str, ...] = (
    "/dev/socket/qmux_radio/*",
    "/var/run/qmux_radio/*",
)

# Protected production daemons that must never be disturbed.
PROTECTED_HOLDER_NAMES = frozenset({"rild", "qmuxd", "lte_watch.py"})

# Strict read-only AT command allowlist (Requirement 5).
READONLY_AT_COMMANDS: Tuple[str, ...] = (
    "AT",
    "ATI",
    "AT+CGMR",
    "AT+CSQ",
    "AT+CFUN?",
)
READONLY_AT_ALLOWLIST = frozenset(READONLY_AT_COMMANDS)

# Default per-query timeouts (seconds).
DEFAULT_AT_TIMEOUT = 1.5
DEFAULT_QMI_TIMEOUT = 1.5

# Explicit ZERO-MOCK standby status codes.
STANDBY_OPT_IN_REQUIRED = "STANDBY_OPT_IN_REQUIRED"
STANDBY_LOCK_CONTENDED = "STANDBY_LOCK_CONTENDED"
STANDBY_NODE_ABSENT = "STANDBY_NODE_ABSENT"
STANDBY_NODE_BUSY = "STANDBY_NODE_BUSY"
STANDBY_NO_LISTENER = "STANDBY_NO_LISTENER"
STANDBY_PERMISSION_DENIED = "STANDBY_PERMISSION_DENIED"
STANDBY_UNSUPPORTED = "STANDBY_UNSUPPORTED"

# Explicitly recorded unverified hardware assumptions until on-device runs.
UNVERIFIED_HARDWARE_ASSUMPTIONS: Tuple[str, ...] = (
    "Presence, POSIX permissions, SELinux labels, and rild/qmuxd contention for "
    "/dev/smd*, /dev/smdcntl*, /dev/at_usb*, and qmuxd Unix sockets inside the "
    "TB-X704V chroot are unverified hardware assumptions until Stage 1 passive "
    "inventory is executed on-device.",
    "Whether any uncontested /dev/smd* or /dev/at_usb* serial node answers "
    "read-only AT queries (AT, ATI, AT+CGMR, AT+CSQ, AT+CFUN?) without USB "
    "tethering is unverified until Stage 2 is executed with DECK_LAB_MODEM_PROBE=1.",
    "Whether any uncontested /dev/smdcntl* endpoint or qmuxd Unix socket accepts "
    "QMUX CTL client ID allocation and read-only DMS (0x02) / NAS (0x03) queries "
    "without disturbing rild or qmuxd is unverified until Stage 2 is executed on-device.",
)

# Graduation criteria required before modifying any production file.
GRADUATION_CRITERIA: Dict[str, object] = {
    "require_verified_live_dms_or_nas": True,
    "min_periodic_polling_minutes": 30,
    "max_rild_qmuxd_restarts": 0,
    "max_diag_interference_events": 0,
    "require_cold_reboot_soak_test": True,
    "target_production_files": [
        "deck/rf_collector.py",
        "deck/modem_log.py",
        "deck/amap_es56.js",
        "deck/index.html",
    ],
}

__all__ = [
    "DEFAULT_AT_TIMEOUT",
    "DEFAULT_LOCKFILE",
    "DEFAULT_OUT_DIR",
    "DEFAULT_QMI_TIMEOUT",
    "DEFAULT_QMUX_SOCKET_GLOBS",
    "DEFAULT_REPORT_PATH",
    "DEFAULT_SMD_AT_PORTS",
    "DEFAULT_SMD_GLOBS",
    "DEFAULT_SOAK_LOCKFILE",
    "DEFAULT_SOAK_REPORT_PATH",
    "ENV_OPT_IN",
    "GRADUATION_CRITERIA",
    "PROTECTED_HOLDER_NAMES",
    "READONLY_AT_ALLOWLIST",
    "READONLY_AT_COMMANDS",
    "RSS_BUDGET_MB",
    "SOAK_DURATION_S",
    "STANDBY_LOCK_CONTENDED",
    "STANDBY_NODE_ABSENT",
    "STANDBY_NODE_BUSY",
    "STANDBY_NO_LISTENER",
    "STANDBY_OPT_IN_REQUIRED",
    "STANDBY_PERMISSION_DENIED",
    "STANDBY_UNSUPPORTED",
    "UNVERIFIED_HARDWARE_ASSUMPTIONS",
]
