"""Isolated dual-path GNSS lab probe for USB-C OTG serial and MSM8953 modem audit.

Runs manually outside ``deck/deck_watchdog.sh`` and ``deck/deck_supervisor.py``.
Enforces:
- Explicit opt-in guard: ``DECK_LAB_GNSS_PROBE=1``
- Hardware feasibility first: USB serial drivers, OTG VBUS, and read-only modem audit
- Zero ``/dev/diag`` contention: never opens ``/dev/diag`` while ``lte_watch.py`` or any
  other process holds it in ``/proc``
- ZERO-MOCK: explicit ``STANDBY_*`` states with ``null`` measurements; zero synthetic rows
- OFFLINE-FIRST: Python 3 standard library only; zero outbound network calls
- SELF-HEALING: non-blocking ``flock`` lockfile, clean FD teardown, capped exponential backoff
- Memory budget: combined production + lab RSS strictly under 350 MB
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Dict, Tuple

try:
    from deck.lab.runtime import lab_runtime_dir
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = Path(__file__).resolve().parent.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    from runtime import lab_runtime_dir  # type: ignore

LAB_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = lab_runtime_dir("gnss_probe")
DEFAULT_STATUS_PATH = DEFAULT_OUT_DIR / "status.json"
DEFAULT_JSONL_PATH = DEFAULT_OUT_DIR / "gnss_lab.jsonl"
DEFAULT_EVENTS_PATH = DEFAULT_OUT_DIR / "events.jsonl"
DEFAULT_MODEM_AUDIT_PATH = DEFAULT_OUT_DIR / "modem_audit.json"
DEFAULT_PROBE_REPORT_PATH = DEFAULT_OUT_DIR / "latest_probe.json"
DEFAULT_SOAK_REPORT_PATH = DEFAULT_OUT_DIR / "latest_soak.json"
DEFAULT_LOCK_PATH = DEFAULT_OUT_DIR / "gnss_probe.lock"

# Explicit opt-in environment variable
ENV_OPT_IN = "DECK_LAB_GNSS_PROBE"

# Standardized ZERO-MOCK lab states
STATE_STANDBY_OPT_IN_DISABLED = "STANDBY_OPT_IN_DISABLED"
STATE_STANDBY_LOCK_CONTENTION = "STANDBY_LOCK_CONTENTION"
STATE_STANDBY_NO_USB_SERIAL = "STANDBY_NO_USB_SERIAL"
STATE_STANDBY_USB_PERM_DENIED = "STANDBY_USB_PERM_DENIED"
STATE_STANDBY_NO_FIX = "STANDBY_NO_FIX"
STATE_STANDBY_DIAG_BUSY = "STANDBY_DIAG_BUSY"
STATE_STANDBY_NO_QMI_LOC = "STANDBY_NO_QMI_LOC"
STATE_STANDBY_QMI_LOC_PERM_DENIED = "STANDBY_QMI_LOC_PERM_DENIED"
STATE_LIVE_USB_NMEA = "LIVE_USB_NMEA"
STATE_LIVE_USB_UBX = "LIVE_USB_UBX"
STATE_LIVE_MODEM_QMI_LOC = "LIVE_MODEM_QMI_LOC"

STANDBY_STATES = frozenset(
    {
        STATE_STANDBY_OPT_IN_DISABLED,
        STATE_STANDBY_LOCK_CONTENTION,
        STATE_STANDBY_NO_USB_SERIAL,
        STATE_STANDBY_USB_PERM_DENIED,
        STATE_STANDBY_NO_FIX,
        STATE_STANDBY_DIAG_BUSY,
        STATE_STANDBY_NO_QMI_LOC,
        STATE_STANDBY_QMI_LOC_PERM_DENIED,
    }
)

LIVE_STATES = frozenset(
    {
        STATE_LIVE_USB_NMEA,
        STATE_LIVE_USB_UBX,
        STATE_LIVE_MODEM_QMI_LOC,
    }
)

# Kernel USB serial drivers relevant to external USB-C OTG GNSS receivers
SERIAL_DRIVER_NAMES: Tuple[str, ...] = (
    "cdc_acm",
    "usbserial",
    "ftdi_sio",
    "cp210x",
    "pl2303",
)

# MSM8953 Qualcomm DIAG GNSS subsystem and log codes (vendored QCSuper subsystems.py:L106)
DIAG_SUBSYS_GNSS_SOC = 92
DIAG_GNSS_LOG_CODES: Dict[int, str] = {
    0x1476: "GNSS_POSITION_REPORT",
    0x1477: "GNSS_MEASUREMENT_REPORT",
    0x1478: "GNSS_CLOCK_SV_REPORT",
}

# Memory budget from deck/STAGE2_REPORT.md:L15
RSS_BUDGET_MB = 350.0

# Production + lab process patterns for combined RSS accounting
PRODUCTION_PROC_PATTERNS: Tuple[str, ...] = (
    "deck_server",
    "rf_collector",
    "rf_watchdog",
    "lte_watch",
    "lte_decode",
    "qcsuper",
    "usb_pull",
    "talk_ptt",
)

LAB_PROC_PATTERNS: Tuple[str, ...] = (
    "gnss_probe/probe.py",
    "gnss_probe/nmea_capture.py",
    "gnss_probe/qmi_loc_capture.py",
    "gnss_probe/modem_audit.py",
    "gnss_probe.probe",
    "gnss_probe.nmea_capture",
    "gnss_probe.qmi_loc_capture",
    "gnss_probe.modem_audit",
)

# Explicitly tracked unverified hardware assumptions until on-device TB-X704V execution
UNVERIFIED_HARDWARE_ASSUMPTIONS: Tuple[str, ...] = (
    "Kernel cdc_acm / usbserial / ftdi_sio / cp210x / pl2303 driver availability on "
    "TB-X704V kernel is unverified until probe.py runs on-device.",
    "USB-C OTG VBUS host sourcing stability and /dev/ttyACM* / /dev/ttyUSB* permissions "
    "inside the Ubuntu 22.04 arm64 chroot are unverified until on-device outdoor test.",
    "Native MSM8953 QMI LOC (/dev/smdcntl*, qmuxd) and Qualcomm DIAG GNSS log codes "
    "(0x1476, 0x1477, 0x1478 under DIAG_SUBSYS_GNSS_SOC=92) availability are unverified "
    "until modem_audit.py runs on-device and any DIAG capture runs in a maintenance window.",
)
