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

# Android SensorManager bind-mount bridge contract (mirrors com.local.wifiscan)
ENV_BRIDGE_DIR = "DECK_LAB_SENSOR_BRIDGE_DIR"
DEFAULT_BRIDGE_DIR = "/data/adb/edge-core/sensor_bridge"
DEFAULT_BRIDGE_FILENAME = "sensor_bridge.json"
MAX_BRIDGE_FILE_BYTES = 64 * 1024  # 64 KiB strict ceiling
DEFAULT_BRIDGE_STALE_SEC = 5.0
DEFAULT_BRIDGE_FUTURE_SKEW_SEC = 1.0

SENSOR_TYPES = ("accel", "gyro", "mag", "baro")

# Explicit ZERO-MOCK status codes
STATUS_LIVE = "LIVE"
STATUS_READY = "READY"
STATUS_STANDBY_NO_HARDWARE = "STANDBY_NO_HARDWARE"
STATUS_STANDBY_SYSFS_UNAVAILABLE = "STANDBY_SYSFS_UNAVAILABLE"
STATUS_STANDBY_ENABLE_FAILED = "STANDBY_ENABLE_FAILED"
STATUS_STANDBY_NO_DATA = "STANDBY_NO_DATA"
STATUS_STANDBY_READ_ERROR = "STANDBY_READ_ERROR"
STATUS_STANDBY_BRIDGE_MISSING = "STANDBY_BRIDGE_MISSING"
STATUS_STANDBY_BRIDGE_STALE = "STANDBY_BRIDGE_STALE"
STATUS_STANDBY_BRIDGE_INVALID = "STANDBY_BRIDGE_INVALID"
STATUS_STOPPED = "STOPPED"


def get_bridge_dir(env: Optional[Mapping[str, str]] = None) -> str:
    """Resolve Android SensorManager bridge directory, honoring env override."""
    source = os.environ if env is None else env
    raw = source.get(ENV_BRIDGE_DIR, "").strip()
    return raw if raw else DEFAULT_BRIDGE_DIR
