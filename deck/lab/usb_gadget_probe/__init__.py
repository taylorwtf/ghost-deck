"""Isolated two-stage USB gadget probe with deadman-switch rollback for TB-X704V.

This lab package lives under ``deck/lab/usb_gadget_probe/`` and does NOT modify or
disturb production ``deck/rndis_keep.py``, ``boot/99-deck.sh``,
``boot/stage2-service.sh``, ``deck/deck_watchdog.sh``, ``/dev/diag``, or ``:8400``.

Operating rules:
- ZERO-MOCK: Never fabricate USB gadget states, function directories, or host
  enumeration results. Return explicit ``STANDBY_*`` codes whenever sysfs,
  permissions, opt-in, or safety gates are not satisfied.
- OFFLINE-FIRST: Python 3 standard library only; zero external network calls.
- SELF-HEALING: Strict profile allowlist (``adb`` mandatory, ``diag`` forbidden),
  ``/proc`` ``/dev/diag`` & ``lte_watch.py`` contention guard, non-blocking
  exclusive ``flock`` lockfile with ``O_NOFOLLOW``, baseline snapshot before any
  write, and independent deadman-switch rollback timer (default 30s, max 120s)
  with ``SIGTERM``/``SIGINT``/error restoration and zero orphaned lockfiles.
"""

from __future__ import annotations

from typing import Dict, FrozenSet, Tuple

# Opt-in environment variable gating Stage 2 sysfs writes.
ENV_OPT_IN = "DECK_LAB_USB_GADGET_PROBE"

# Default TB-X704V legacy android_usb sysfs and Ghost Deck lab paths.
DEFAULT_SYSFS_ROOT = "/sys/class/android_usb/android0"
DEFAULT_NET_SYSFS_ROOT = "/sys/class/net"
DEFAULT_LOCKFILE = "/data/adb/edge-core/usb_gadget_lab.lock"
DEFAULT_REPORT_PATH = "/data/adb/edge-core/usb_gadget_lab_report.json"
DEFAULT_DIAG_PATH = "/dev/diag"
DEFAULT_RNDIS_IFACE = "rndis0"
DEFAULT_RNDIS_IP = "10.77.77.2"

# Stage 2 deadman-switch timer bounds (seconds).
DEFAULT_DURATION_SECONDS = 30.0
MAX_DURATION_SECONDS = 120.0
DEFAULT_POLL_INTERVAL = 1.0
MAX_MONITOR_SAMPLES = 240

# Stage 1 read-only android0 sysfs attributes.
SYSFS_ATTRIBUTES: Tuple[str, ...] = (
    "functions",
    "enable",
    "state",
    "idVendor",
    "idProduct",
    "bDeviceClass",
)

# Strict Stage 2 composite profile allowlist. Every allowlisted profile MUST
# include ``adb`` and MUST NOT include ``diag``.
ALLOWED_PROFILES: Tuple[str, ...] = (
    "rndis,adb",
    "rndis,adb,acm",
    "rndis,adb,mass_storage",
    "rndis,adb,serial",
    "rndis,adb,gps",
    "mtp,adb",
    "mtp,adb,acm",
)
ALLOWED_PROFILES_SET: FrozenSet[str] = frozenset(ALLOWED_PROFILES)

# Protected process names checked for /dev/diag contention.
PROTECTED_DIAG_HOLDERS: FrozenSet[str] = frozenset({"lte_watch.py"})

# Explicit ZERO-MOCK standby status codes.
STANDBY_OPT_IN_REQUIRED = "STANDBY_OPT_IN_REQUIRED"
STANDBY_SYSFS_ABSENT = "STANDBY_SYSFS_ABSENT"
STANDBY_LOCK_CONTENDED = "STANDBY_LOCK_CONTENDED"
STANDBY_DIAG_ACTIVE = "STANDBY_DIAG_ACTIVE"
STANDBY_UNSAFE_PROFILE = "STANDBY_UNSAFE_PROFILE"
STANDBY_PERMISSION_DENIED = "STANDBY_PERMISSION_DENIED"

# Explicitly recorded unverified hardware assumptions until on-device runs.
UNVERIFIED_HARDWARE_ASSUMPTIONS: Tuple[str, ...] = (
    "Exact exposed function names among the 24 compiled-in kernel roles under "
    "/sys/class/android_usb/android0/f_* on TB-X704V (3.18.140-lineageos-gf21bb40e154a), "
    "including whether adb is exposed as f_adb or f_ffs, are unverified until Stage 1 "
    "inventory is executed on-device.",
    "Device node paths created by composite gadget functions (e.g., /dev/ttyGS* for "
    "acm/serial or f_gps NMEA endpoints) are unverified until Stage 2 composite "
    "enumeration is tested on-device.",
    "Whether Android init (sys.usb.config property triggers) overwrites direct writes "
    "to /sys/class/android_usb/android0/ during a bounded probe window is unverified "
    "until Stage 2 is executed on-device.",
    "Because boot/99-deck.sh:L482-L539 does not bind-mount /sys into the Ubuntu chroot, "
    "running inside the chroot may report STANDBY_SYSFS_ABSENT until executed from the "
    "Android root shell via android_probe.sh or with /sys mounted.",
)

# Graduation criteria required before modifying any production file.
GRADUATION_CRITERIA: Dict[str, object] = {
    "min_consecutive_bounded_runs": 3,
    "max_lost_adb_sessions": 0,
    "min_soak_minutes": 20,
    "max_diag_or_service_interference_events": 0,
    "require_cold_reboot_usb_recovery_test": True,
    "max_rss_mb": 30,
    "target_production_files": [
        "deck/rndis_keep.py",
        "deck/rf_collector.py",
        "deck/index.html",
    ],
}

__all__ = [
    "ALLOWED_PROFILES",
    "ALLOWED_PROFILES_SET",
    "DEFAULT_DIAG_PATH",
    "DEFAULT_DURATION_SECONDS",
    "DEFAULT_LOCKFILE",
    "DEFAULT_NET_SYSFS_ROOT",
    "DEFAULT_POLL_INTERVAL",
    "DEFAULT_REPORT_PATH",
    "DEFAULT_RNDIS_IFACE",
    "DEFAULT_RNDIS_IP",
    "DEFAULT_SYSFS_ROOT",
    "ENV_OPT_IN",
    "GRADUATION_CRITERIA",
    "MAX_DURATION_SECONDS",
    "MAX_MONITOR_SAMPLES",
    "PROTECTED_DIAG_HOLDERS",
    "STANDBY_DIAG_ACTIVE",
    "STANDBY_LOCK_CONTENDED",
    "STANDBY_OPT_IN_REQUIRED",
    "STANDBY_PERMISSION_DENIED",
    "STANDBY_SYSFS_ABSENT",
    "STANDBY_UNSAFE_PROFILE",
    "SYSFS_ATTRIBUTES",
    "UNVERIFIED_HARDWARE_ASSUMPTIONS",
]
