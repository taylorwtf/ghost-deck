"""Isolated stationary 3D room/zone RF occupancy model and graduation lab.

Runs manually outside ``deck/deck_watchdog.sh`` and ``deck/deck_supervisor.py``.
Enforces:
- Grounded 3D floorplan geometry matching the 8 apartment room polygons in
  ``deck/amap_es56.js:L81-L92`` extruded to configurable ceiling height ``z_m``.
- Strict ZERO-MOCK: uncalibrated rooms emit ``STANDBY`` (``UNCALIBRATED``),
  stale or missing RF inputs emit ``STANDBY`` (``STALE_RF_INPUT`` /
  ``NO_RF_INPUT``), never synthetic occupancy.
- OFFLINE-FIRST: Python 3 standard library only (no NumPy/SciPy dependency on
  tablet chroot); zero outbound network calls.
- ISOLATED: Writes only under ``/data/local/lab/rfmap/`` (or
  ``DECK_LAB_RUNTIME_ROOT/rfmap/``) until Gate 4 graduation passes.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Tuple

try:
    from deck.lab.runtime import lab_runtime_dir
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = Path(__file__).resolve().parent.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    from runtime import lab_runtime_dir  # type: ignore

LAB_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = lab_runtime_dir("rfmap")
DEFAULT_CALIBRATION_PATH = DEFAULT_OUT_DIR / "room_calibration.json"
DEFAULT_STATE_PATH = DEFAULT_OUT_DIR / "occupancy_state.json"
DEFAULT_EVENTS_PATH = DEFAULT_OUT_DIR / "occupancy_events.jsonl"
DEFAULT_SOAK_REPORT_PATH = DEFAULT_OUT_DIR / "latest_soak.json"
DEFAULT_LOCK_PATH = DEFAULT_OUT_DIR / "rfmap.lock"

# Explicit opt-in environment variable for live daemon runs
ENV_OPT_IN = "DECK_LAB_RFMAP"

# Standardized ZERO-MOCK room occupancy states
STATE_OCCUPIED = "OCCUPIED"
STATE_QUIET = "QUIET"
STATE_STANDBY = "STANDBY"

VALID_ROOM_STATES = frozenset({STATE_OCCUPIED, STATE_QUIET, STATE_STANDBY})

# Standardized standby / diagnostic reason codes
REASON_UNCALIBRATED = "UNCALIBRATED"
REASON_STALE_RF_INPUT = "STALE_RF_INPUT"
REASON_NO_RF_INPUT = "NO_RF_INPUT"
REASON_NO_OVERLAPPING_BSSIDS = "NO_OVERLAPPING_BSSIDS"
REASON_OPT_IN_DISABLED = "OPT_IN_DISABLED"
REASON_LOCK_CONTENDED = "STANDBY_LOCK_CONTENDED"
REASON_OK = "OK"

VALID_STANDBY_REASONS = frozenset(
    {
        REASON_UNCALIBRATED,
        REASON_STALE_RF_INPUT,
        REASON_NO_RF_INPUT,
        REASON_NO_OVERLAPPING_BSSIDS,
        REASON_OPT_IN_DISABLED,
        REASON_LOCK_CONTENDED,
    }
)

# Memory guardrail from deck/STAGE2_REPORT.md:L15, L73-L74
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
    "rfmap/worker.py",
    "rfmap/calibrate.py",
    "rfmap.worker",
    "rfmap.calibrate",
    "wifi_motion_lab.py",
)

# Explicitly tracked on-device verification items for TB-X704V
UNVERIFIED_ON_DEVICE_ASSUMPTIONS: Tuple[str, ...] = (
    "Stationary multi-BSSID perturbation SNR across all 8 apartment rooms on "
    "TB-X704V (prima 3.18.140) requires on-device walk-through calibration.",
    "20-minute combined production + rfmap worker RSS soak (< 350 MB, 0 OOM) "
    "requires on-device verification before Gate 4 promotion.",
)
