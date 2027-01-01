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

# Android SensorManager bridge contract (local abstract Unix socket primary,
# optional legacy bind-mount file fallback when bridge_dir is explicitly set)
ENV_BRIDGE_SOCKET = "DECK_LAB_SENSOR_BRIDGE_SOCKET"
DEFAULT_BRIDGE_SOCKET = "ghostdeck.sensorbridge.v1"
DEFAULT_BRIDGE_SOCKET_TIMEOUT_SEC = 0.25
MAX_BRIDGE_SOCKET_NAME_BYTES = 107  # Linux sun_path (108) minus leading NUL byte

ENV_BRIDGE_DIR = "DECK_LAB_SENSOR_BRIDGE_DIR"
DEFAULT_BRIDGE_DIR = "/data/adb/edge-core/sensor_bridge"
DEFAULT_BRIDGE_FILENAME = "sensor_bridge.json"
MAX_BRIDGE_FILE_BYTES = 64 * 1024  # 64 KiB strict ceiling
DEFAULT_BRIDGE_STALE_SEC = 5.0
DEFAULT_BRIDGE_FUTURE_SKEW_SEC = 1.0

# Coordinate-frame contract and static mounting orientations
COORDINATE_FRAME_ANDROID_SENSOR_MANAGER = "android_sensor_manager"
COORDINATE_FRAME_BODY_FLU = "body_flu"
DEFAULT_BRIDGE_COORDINATE_FRAME = COORDINATE_FRAME_ANDROID_SENSOR_MANAGER
VALID_COORDINATE_FRAMES = (
    COORDINATE_FRAME_ANDROID_SENSOR_MANAGER,
    COORDINATE_FRAME_BODY_FLU,
)

ENV_MOUNT_ORIENTATION = "DECK_LAB_SENSOR_MOUNT_ORIENTATION"
DEFAULT_MOUNT_ORIENTATION = "portrait"
VALID_MOUNT_ORIENTATIONS = (
    "portrait",
    "landscape",
    "portrait_inverted",
    "landscape_inverted",
)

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


def normalize_bridge_socket(value: str) -> str:
    """Normalize and validate an abstract Unix domain socket name."""
    if not isinstance(value, str):
        raise ValueError(f"bridge_socket must be a non-empty string, got {type(value).__name__}")
    cleaned = value.strip()
    while cleaned.startswith("@") or cleaned.startswith("\0"):
        cleaned = cleaned[1:]
    cleaned = cleaned.strip()
    if not cleaned:
        raise ValueError("bridge_socket must be a non-empty socket name")
    if "\0" in cleaned:
        raise ValueError("bridge_socket must not contain embedded NUL bytes")
    encoded_len = len(cleaned.encode("utf-8"))
    if encoded_len > MAX_BRIDGE_SOCKET_NAME_BYTES:
        raise ValueError(
            f"bridge_socket exceeds Linux sun_path limit ({encoded_len} > {MAX_BRIDGE_SOCKET_NAME_BYTES} bytes)"
        )
    return cleaned


def get_bridge_socket(env: Optional[Mapping[str, str]] = None) -> str:
    """Resolve Android SensorManager abstract Unix socket name, honoring env override."""
    source = os.environ if env is None else env
    raw = source.get(ENV_BRIDGE_SOCKET, "").strip()
    return normalize_bridge_socket(raw) if raw else DEFAULT_BRIDGE_SOCKET


def get_bridge_dir(env: Optional[Mapping[str, str]] = None) -> str:
    """Resolve Android SensorManager bridge directory, honoring env override."""
    source = os.environ if env is None else env
    raw = source.get(ENV_BRIDGE_DIR, "").strip()
    return raw if raw else DEFAULT_BRIDGE_DIR


def normalize_mount_orientation(value: str) -> str:
    """Normalize and validate a static tablet mounting orientation."""
    if not isinstance(value, str):
        raise ValueError(f"Unsupported mount_orientation: {value!r}")
    normalized = value.strip().lower()
    if normalized not in VALID_MOUNT_ORIENTATIONS:
        raise ValueError(
            f"Unsupported mount_orientation: {value!r}; "
            f"expected one of {VALID_MOUNT_ORIENTATIONS}"
        )
    return normalized


def get_mount_orientation(env: Optional[Mapping[str, str]] = None) -> str:
    """Resolve static mounting orientation, honoring DECK_LAB_SENSOR_MOUNT_ORIENTATION."""
    source = os.environ if env is None else env
    raw = source.get(ENV_MOUNT_ORIENTATION, "").strip()
    if not raw:
        return DEFAULT_MOUNT_ORIENTATION
    return normalize_mount_orientation(raw)
