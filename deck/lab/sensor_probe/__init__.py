"""Isolated chroot lab 9-DOF inertial + barometer hardware probe.

Offline-first, stdlib-only, zero-mock sensor discovery, evdev/IIO ingestion,
9-DOF complementary fusion, and real-signal verification under /data/local/lab/.
"""
from __future__ import annotations

DEFAULT_LAB_DIR = "/data/local/lab"
DEFAULT_STATE_FILE = f"{DEFAULT_LAB_DIR}/sensor_state.json"
DEFAULT_JSONL_FILE = f"{DEFAULT_LAB_DIR}/sensor_fusion.jsonl"
DEFAULT_LOCK_FILE = f"{DEFAULT_LAB_DIR}/sensor_probe.lock"

SENSOR_TYPES = ("accel", "gyro", "mag", "baro")

# Explicit ZERO-MOCK status codes
STATUS_LIVE = "LIVE"
STATUS_READY = "READY"
STATUS_STANDBY_NO_HARDWARE = "STANDBY_NO_HARDWARE"
STATUS_STANDBY_SYSFS_UNAVAILABLE = "STANDBY_SYSFS_UNAVAILABLE"
STATUS_STANDBY_ENABLE_FAILED = "STANDBY_ENABLE_FAILED"
STATUS_STANDBY_NO_DATA = "STANDBY_NO_DATA"
STATUS_STANDBY_READ_ERROR = "STANDBY_READ_ERROR"
STATUS_STOPPED = "STOPPED"
