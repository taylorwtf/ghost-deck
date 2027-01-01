"""Isolated power profile switcher and versioned battery guard lab package.

All modules in this package are strictly opt-in behind ``DECK_LAB_POWER_PROFILE=1``
and operate completely offline using Python 3 standard library modules only.
Production files (``deck/deck_server.py``, ``boot/99-deck.sh``,
``deck/deck_watchdog.sh``, ``/dev/diag``, and ``:8400``) are never modified.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

try:
    from deck.lab.runtime import lab_runtime_dir
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import lab_runtime_dir  # type: ignore

MODULE_NAME = "power_profile"
ENV_OPT_IN = "DECK_LAB_POWER_PROFILE"

# High-level status values
STATUS_OK = "OK"
STATUS_STANDBY = "STANDBY"

# Explicit STANDBY reason codes (ZERO-MOCK, SELF-HEALING)
STANDBY_OPT_IN_DISABLED = "STANDBY_OPT_IN_DISABLED"
STANDBY_SYSFS_UNAVAILABLE = "STANDBY_SYSFS_UNAVAILABLE"
STANDBY_LOCK_CONTENTION = "STANDBY_LOCK_CONTENTION"
STANDBY_NO_WRITABLE_CONTROLS = "STANDBY_NO_WRITABLE_CONTROLS"
STANDBY_NO_WRITABLE_PMIC = "STANDBY_NO_WRITABLE_PMIC"
STANDBY_WRITE_ERROR = "STANDBY_WRITE_ERROR"
STANDBY_UNREADABLE_TELEMETRY = "STANDBY_UNREADABLE_TELEMETRY"

# Verification statuses for sysfs attributes
VERIFY_WRITABLE = "verified_writable"
VERIFY_READONLY = "verified_readonly"
VERIFY_MISSING = "missing"
VERIFY_UNVERIFIED = "unverified"

# Default paths
PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = str(lab_runtime_dir(MODULE_NAME))
DEFAULT_LOCK_DIR_NAME = "locks"
DEFAULT_LOCK_DIR = os.path.join(DEFAULT_OUT_DIR, DEFAULT_LOCK_DIR_NAME)
DEFAULT_PROFILES_LOCK_NAME = "profiles.lock"
DEFAULT_BATTERY_GUARD_LOCK_NAME = "battery_guard.lock"
DEFAULT_PROFILES_LOCK_PATH = os.path.join(DEFAULT_OUT_DIR, DEFAULT_PROFILES_LOCK_NAME)
DEFAULT_BATTERY_GUARD_LOCK_PATH = os.path.join(
    DEFAULT_OUT_DIR, DEFAULT_BATTERY_GUARD_LOCK_NAME
)

# Domain-keyed sysfs lock registry (independent writer domains)
DOMAIN_LOCK_FILENAMES = {
    "cpufreq": "cpufreq.lock",
    "devfreq": "devfreq.lock",
    "pmic": "pmic.lock",
}
LOCK_DOMAINS = tuple(sorted(DOMAIN_LOCK_FILENAMES))
BATTERY_GUARD_LOCK_DOMAINS = ("pmic",)
PROFILES_LOCK_DOMAINS = ("cpufreq", "devfreq")
DEFAULT_MANIFEST_PATH = os.path.join(DEFAULT_OUT_DIR, "capability_manifest.json")
DEFAULT_BENCHMARK_LOG_PATH = os.path.join(DEFAULT_OUT_DIR, "baseline_benchmark.jsonl")
DEFAULT_SNAPSHOT_PATH = os.path.join(DEFAULT_OUT_DIR, "baseline_snapshot.json")
DEFAULT_PROFILE_LOG_PATH = os.path.join(DEFAULT_OUT_DIR, "profile_session.jsonl")
DEFAULT_GUARD_LOG_PATH = os.path.join(DEFAULT_OUT_DIR, "battery_guard.jsonl")
DEFAULT_GUARD_STATE_PATH = "/var/log/sentinel/guard.state"
DEFAULT_SHARED_GUARD_STATE_PATH = os.path.join(DEFAULT_OUT_DIR, "guard.state")
DEFAULT_GUARD_STATUS_PATH = os.path.join(DEFAULT_OUT_DIR, "guard_status.json")
DEFAULT_PROFILE_STATUS_PATH = os.path.join(DEFAULT_OUT_DIR, "profile_status.json")
DEFAULT_SOAK_REPORT_PATH = os.path.join(DEFAULT_OUT_DIR, "latest_soak.json")
RSS_BUDGET_MB = 350.0

# Target sysfs attribute groups
PMIC_CONTROL_ATTRS = (
    "charging_enabled",
    "input_suspend",
    "constant_charge_current_max",
)

DEVFREQ_CONTROL_ATTRS = (
    "governor",
    "available_governors",
    "min_freq",
    "max_freq",
)

DEVFREQ_INFO_ATTRS = (
    "cur_freq",
    "available_frequencies",
    "polling_interval",
)

CPUFREQ_CONTROL_ATTRS = (
    "scaling_governor",
    "scaling_available_governors",
    "scaling_min_freq",
    "scaling_max_freq",
)

CPUFREQ_INFO_ATTRS = (
    "scaling_cur_freq",
    "scaling_available_frequencies",
    "cpuinfo_min_freq",
    "cpuinfo_max_freq",
    "affected_cpus",
    "related_cpus",
)

BATTERY_TELEMETRY_ATTRS = (
    "capacity",
    "voltage_now",
    "current_now",
    "temp",
    "status",
    "charge_full",
    "health",
)

USB_TELEMETRY_ATTRS = (
    "online",
    "present",
    "type",
    "voltage_now",
    "current_now",
    "input_current_max",
    "current_max",
)

PROFILES = ("recon_low_heat", "balanced", "burst")

DEFAULT_LOW_PCT = 40
DEFAULT_HIGH_PCT = 80
DEFAULT_DEADMAN_SECONDS = 300.0

UNVERIFIED_HARDWARE_ASSUMPTIONS = (
    "Writable PMIC charging attributes (charging_enabled, input_suspend, "
    "constant_charge_current_max) remain unverified until Stage 1 probe.py "
    "inspects existence, mode bits, and write eligibility on TB-X704V.",
    "Writable devfreq controls (governor, available_governors, min_freq, max_freq) "
    "under /sys/class/devfreq/* remain unverified until Stage 1 probe.py runs on-device.",
    "Ubuntu chroot /sys mount availability is unverified because boot/99-deck.sh:L482-L540 "
    "omits mounting /sys into the chroot.",
)
