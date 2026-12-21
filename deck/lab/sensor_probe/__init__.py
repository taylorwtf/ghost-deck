"""Isolated chroot lab 9-DOF inertial + barometer hardware probe.

Offline-first, stdlib-only, zero-mock sensor discovery, evdev/IIO ingestion,
9-DOF complementary fusion, and real-signal verification under /data/local/lab/.
"""
from __future__ import annotations

import os
import sys

from typing import Mapping, Optional

try:
    from deck.lab.runtime import (
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        lab_runtime_dir,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import (  # type: ignore
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        lab_runtime_dir,
    )

DEFAULT_LAB_DIR = str(lab_runtime_dir("sensor_probe"))
DEFAULT_STATE_FILE = f"{DEFAULT_LAB_DIR}/sensor_state.json"
DEFAULT_JSONL_FILE = f"{DEFAULT_LAB_DIR}/sensor_fusion.jsonl"
DEFAULT_LOCK_FILE = f"{DEFAULT_LAB_DIR}/sensor_probe.lock"
DEFAULT_JSONL_MAX_BYTES = DEFAULT_MAX_JSONL_BYTES

try:
    from deck.sensor_bridge import (
        DEFAULT_BRIDGE_DIR,
        DEFAULT_BRIDGE_FILENAME,
        DEFAULT_BRIDGE_STALE_SEC,
        ENV_LAB_SENSOR_BRIDGE_DIR as ENV_BRIDGE_DIR,
        MAX_BRIDGE_FILE_BYTES,
        SENSOR_TYPES,
        STATUS_LIVE,
        STATUS_STANDBY_BRIDGE_INVALID,
        STATUS_STANDBY_BRIDGE_MISSING,
        STATUS_STANDBY_BRIDGE_STALE,
        STATUS_STANDBY_NO_HARDWARE,
        get_bridge_dir,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _deck_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if _deck_dir not in sys.path:
        sys.path.append(_deck_dir)
    from sensor_bridge import (  # type: ignore
        DEFAULT_BRIDGE_DIR,
        DEFAULT_BRIDGE_FILENAME,
        DEFAULT_BRIDGE_STALE_SEC,
        ENV_LAB_SENSOR_BRIDGE_DIR as ENV_BRIDGE_DIR,
        MAX_BRIDGE_FILE_BYTES,
        SENSOR_TYPES,
        STATUS_LIVE,
        STATUS_STANDBY_BRIDGE_INVALID,
        STATUS_STANDBY_BRIDGE_MISSING,
        STATUS_STANDBY_BRIDGE_STALE,
        STATUS_STANDBY_NO_HARDWARE,
        get_bridge_dir,
    )

# Additional lab-specific ZERO-MOCK status codes
STATUS_READY = "READY"
STATUS_STANDBY_SYSFS_UNAVAILABLE = "STANDBY_SYSFS_UNAVAILABLE"
STATUS_STANDBY_ENABLE_FAILED = "STANDBY_ENABLE_FAILED"
STATUS_STANDBY_NO_DATA = "STANDBY_NO_DATA"
STATUS_STANDBY_READ_ERROR = "STANDBY_READ_ERROR"
STATUS_STOPPED = "STOPPED"
