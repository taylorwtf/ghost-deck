"""Isolated userspace libusb RTL-SDR probe and capture lab spike.

Runs manually outside deck/deck_watchdog.sh. Enforces:
- Hardware feasibility first (OTG VBUS, /dev/bus/usb, /sys, libusb, rtl_test)
- Zero-mock (STANDBY when hardware absent or unreadable; zero synthetic frames)
- Offline-first (local binaries only; zero outbound network calls)
- Self-healing (clean libusb teardown + capped exponential backoff)
"""

import sys
from pathlib import Path

try:
    from deck.lab.runtime import lab_runtime_dir
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = Path(__file__).resolve().parent.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    from runtime import lab_runtime_dir  # type: ignore

LAB_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = lab_runtime_dir("rtl_sdr")
DEFAULT_LOCK_FILE = DEFAULT_OUT_DIR / "rtl_sdr_capture.lock"

# RTL2832U VID/PID pairs matching deck/rf_collector.py:L199 plus common RTL-SDR dongles.
PRIMARY_RTL_VID_PIDS = frozenset({
    ("0bda", "2832"),
    ("0bda", "2838"),
    ("0bda", "b838"),
    ("0bda", "b832"),
})

EXTENDED_RTL_VID_PIDS = PRIMARY_RTL_VID_PIDS | frozenset({
    ("0ccd", "00a9"),  # TerraTec NOXON DAB/DAB+ USB dongle
    ("0ccd", "00b3"),  # TerraTec NOXON DAB/DAB+ USB dongle rev 2
    ("0ccd", "00d7"),  # TerraTec Cinergy T Stick+
    ("1d19", "1101"),  # Dexatek DK DVB-T Dongle
    ("1f4d", "b803"),  # GTek T803
    ("1f4d", "c803"),  # Lifeview LV5TDeluxe
    ("1b80", "d3a4"),  # Twintech UT-40
})

# Standardized lab states (zero-mock compliant)
STATE_STANDBY = "STANDBY"
STATE_PROBING = "PROBING"
STATE_CAPTURING = "CAPTURING"
STATE_RECOVERING = "RECOVERING"
STATE_ERROR = "ERROR"

# Memory guardrail from deck/STAGE2_REPORT.md:L15, L73-L74
RSS_BUDGET_MB = 350.0
DEFAULT_RSS_CEILING_MB = 340.0

# Shared rtl_test sample/byte loss thresholds for probe and Gate 1
DEFAULT_MAX_LOSS_PCT = 0.5
DEFAULT_MAX_LOST_BYTES = 65536

# Production process patterns matching deck/soak_sample.py + lte_decode
PRODUCTION_PROC_PATTERNS = (
    "deck_server",
    "rf_collector",
    "rf_watchdog",
    "lte_watch",
    "lte_decode",
    "qcsuper",
    "usb_pull",
    "talk_ptt",
)

LAB_PROC_PATTERNS = (
    "rtl_test",
    "rtl_433",
    "dump1090",
    "readsb",
    "rtl_sdr/probe.py",
    "rtl_sdr/capture.py",
    "rtl_sdr.probe",
    "rtl_sdr.capture",
)
