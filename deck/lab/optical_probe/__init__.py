"""Isolated two-stage optical capability probe and RF-correlated witness lab.

Lives strictly under ``deck/lab/optical_probe/`` and uses ``deck/lab/runtime.py``
for single-instance ``flock`` locking and size-capped JSONL output under
``/data/local/lab/optical_probe/``.

Guardrails:
- HARDWARE FEASIBILITY FIRST: Stage A (``probe.py``) inspects ``/dev/video*``,
  ``/dev/media*``, ``/sys/class/video4linux/*``, ``dumpsys media.camera``, and
  ``/sys/class/leds/*`` in read-only mode without touching production daemons.
- OPT-IN GATE: Stage B (``witness.py``) requires ``DECK_LAB_OPTICAL_PROBE=1``;
  when unset it remains in ``STANDBY`` with zero capture.
- ZERO-MOCK: Never fabricates luminance, motion energy, or camera frames.
- OFFLINE-FIRST: Pure Python 3 standard library; zero external network calls.
- SELF-HEALING: Recovers cleanly from missing/busy camera backends, stale
  Camera2 bridge files, or missing ``watchdog_state.json``; releases
  ``LabInstanceLock`` on exit, ``SIGINT``, or ``SIGTERM``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping, Optional, Tuple

from deck.lab.runtime import (
    DEFAULT_MAX_JSONL_BYTES,
    STANDBY_LOCK_CONTENDED,
    lab_runtime_dir,
    lab_runtime_path,
)

MODULE_NAME = "optical_probe"

# Opt-in environment gate for Stage B capture
ENV_OPT_IN = "DECK_LAB_OPTICAL_PROBE"
ENV_BRIDGE_DIR = "DECK_LAB_OPTICAL_BRIDGE_DIR"

# Default runtime paths strictly under /data/local/lab/optical_probe/
DEFAULT_RUNTIME_DIR: Path = lab_runtime_dir(MODULE_NAME)
DEFAULT_LOCK_FILE: Path = lab_runtime_path(MODULE_NAME, "optical_probe.lock")
DEFAULT_CAPABILITY_REPORT: Path = lab_runtime_path(
    MODULE_NAME, "capability_report.json"
)
DEFAULT_STATE_FILE: Path = lab_runtime_path(MODULE_NAME, "optical_state.json")
DEFAULT_SAMPLES_JSONL: Path = lab_runtime_path(
    MODULE_NAME, "optical_samples.jsonl"
)
DEFAULT_WITNESS_JSONL: Path = lab_runtime_path(
    MODULE_NAME, "optical_witness.jsonl"
)

# Read-only external inputs (never modified by this lab module)
DEFAULT_WATCHDOG_STATE = "/data/adb/edge-core/watchdog_state.json"
DEFAULT_BRIDGE_DIR = "/data/adb/edge-core/camera2_bridge"
DEFAULT_BRIDGE_FILENAME = "optical_frame.json"

# Target RF alert rules emitted by deck/rf_watchdog.py
TARGET_ALERT_RULES: Tuple[str, ...] = (
    "WATCHLIST_SEEN",
    "NEW_BSSID",
    "EVIL_TWIN",
    "NEW_CELL",
    "CELL_RECONFIG",
    "PAGING_SPIKE",
)

# Explicit status / reason codes (ZERO-MOCK)
STATUS_LIVE = "LIVE"
STATUS_READY = "READY"
STATUS_STANDBY = "STANDBY"

REASON_OPT_IN_REQUIRED = "STANDBY_OPT_IN_REQUIRED"
REASON_LOCK_CONTENDED = STANDBY_LOCK_CONTENDED
REASON_NO_CAMERA_NODES = "STANDBY_NO_CAMERA_NODES"
REASON_PERMISSION_DENIED = "STANDBY_PERMISSION_DENIED"
REASON_DAEMON_LOCKED = "STANDBY_DAEMON_LOCKED"
REASON_CAMERA_BUSY = "STANDBY_CAMERA_BUSY"
REASON_V4L2_UNAVAILABLE = "STANDBY_V4L2_UNAVAILABLE"
REASON_BRIDGE_MISSING = "STANDBY_BRIDGE_MISSING"
REASON_BRIDGE_STALE = "STANDBY_BRIDGE_STALE"
REASON_BRIDGE_INVALID = "STANDBY_BRIDGE_INVALID"
REASON_NO_BACKEND = "STANDBY_NO_BACKEND"

# Ownership classifications for Stage A report
OWNERSHIP_DIRECT_V4L2 = "DIRECT_V4L2_AVAILABLE"
OWNERSHIP_ANDROID_DAEMON_LOCKED = "ANDROID_CAMERA_DAEMON_LOCKED"
OWNERSHIP_PERMISSION_DENIED = "PERMISSION_DENIED"
OWNERSHIP_NO_CAMERA_NODES = "NO_CAMERA_NODES"
OWNERSHIP_UNVERIFIED_OFF_DEVICE = "UNVERIFIED_OFF_DEVICE"

# Explicitly tracked hardware assumptions until Stage A runs on live TB-X704V
UNVERIFIED_ON_DEVICE_ASSUMPTIONS: Tuple[str, ...] = (
    "Direct Ubuntu 22.04 chroot open/read permissions on /dev/video* and /dev/media* "
    "on TB-X704V (MSM8953, kernel 3.18.140) remain unverified until Stage A runs on-device.",
    "Qualcomm msm_camera V4L2 pixel format support (YUYV/NV12/GREY/RGB24) and read(2) "
    "vs. streaming ioctl support remain unverified until Stage A runs on-device.",
    "Android mm-qcamera-daemon / cameraserver sensor lock contention and Camera2 "
    "bind-mount helper availability remain unverified until Stage A runs on-device.",
)


def is_opt_in_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True only when ``DECK_LAB_OPTICAL_PROBE=1`` is explicitly set."""
    source = os.environ if env is None else env
    return source.get(ENV_OPT_IN, "").strip() == "1"


def get_bridge_dir(env: Optional[Mapping[str, str]] = None) -> str:
    """Resolve Android Camera2 bridge directory, honoring env override."""
    source = os.environ if env is None else env
    raw = source.get(ENV_BRIDGE_DIR, "").strip()
    return raw if raw else DEFAULT_BRIDGE_DIR


def atomic_write_json(path: Any, payload: Any, fsync: bool = True) -> None:
    """Atomically write JSON via a sibling temporary file and ``os.replace``."""
    target = os.fspath(path)
    parent = os.path.dirname(os.path.abspath(target))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{target}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        if fsync:
            os.fsync(fh.fileno())
    os.replace(tmp, target)


__all__ = [
    "DEFAULT_BRIDGE_DIR",
    "DEFAULT_BRIDGE_FILENAME",
    "DEFAULT_CAPABILITY_REPORT",
    "DEFAULT_LOCK_FILE",
    "DEFAULT_MAX_JSONL_BYTES",
    "DEFAULT_RUNTIME_DIR",
    "DEFAULT_SAMPLES_JSONL",
    "DEFAULT_STATE_FILE",
    "DEFAULT_WATCHDOG_STATE",
    "DEFAULT_WITNESS_JSONL",
    "ENV_BRIDGE_DIR",
    "ENV_OPT_IN",
    "MODULE_NAME",
    "OWNERSHIP_ANDROID_DAEMON_LOCKED",
    "OWNERSHIP_DIRECT_V4L2",
    "OWNERSHIP_NO_CAMERA_NODES",
    "OWNERSHIP_PERMISSION_DENIED",
    "OWNERSHIP_UNVERIFIED_OFF_DEVICE",
    "REASON_BRIDGE_INVALID",
    "REASON_BRIDGE_MISSING",
    "REASON_BRIDGE_STALE",
    "REASON_CAMERA_BUSY",
    "REASON_DAEMON_LOCKED",
    "REASON_LOCK_CONTENDED",
    "REASON_NO_BACKEND",
    "REASON_NO_CAMERA_NODES",
    "REASON_OPT_IN_REQUIRED",
    "REASON_PERMISSION_DENIED",
    "REASON_V4L2_UNAVAILABLE",
    "STATUS_LIVE",
    "STATUS_READY",
    "STATUS_STANDBY",
    "TARGET_ALERT_RULES",
    "UNVERIFIED_ON_DEVICE_ASSUMPTIONS",
    "atomic_write_json",
    "get_bridge_dir",
    "is_opt_in_enabled",
]
