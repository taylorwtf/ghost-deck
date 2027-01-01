"""Isolated offline chronometer and opt-in LAN NTPv4 probe.

Runs manually outside ``deck/deck_watchdog.sh`` and ``deck/deck_supervisor.py``.
Enforces Ghost Deck operating rules:
- **Opt-in guard**: Requires ``DECK_LAB_CHRONOMETER=1`` and acquires a non-blocking
  ``flock`` lockfile (exits cleanly with ``STANDBY_*`` otherwise).
- **ZERO-MOCK**: Never synthesizes fake UTC timestamps, GNSS locks, ``qc_offset``
  values, or stratum 1 responses. Reports ``STANDBY`` and NTP stratum ``16``
  (``LI=3``) when no verified hardware time source is active.
- **OFFLINE-FIRST**: Pure Python 3 standard library; zero outbound WAN requests,
  zero DNS lookups, zero calls to ``129.6.1.1:123``. Optional LAN NTPv4 server
  binds only to loopback or explicit local LAN interfaces.
- **SELF-HEALING**: Catches missing files, serial disconnects, stale
  ``decode_state.json`` timestamps, and ``EPERM`` syscall failures cleanly without
  disturbing production daemons.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Mapping, Optional, Tuple, Union

try:
    from deck.lab.runtime import (
        ResolvedArtifactPath,
        lab_runtime_dir,
        resolve_lab_artifact_path,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = Path(__file__).resolve().parent.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    from runtime import (  # type: ignore
        ResolvedArtifactPath,
        lab_runtime_dir,
        resolve_lab_artifact_path,
    )

LAB_DIR = Path(__file__).resolve().parent
LEGACY_OUT_DIR = LAB_DIR / "out"
DEFAULT_OUT_DIR = lab_runtime_dir("chronometer")
DEFAULT_STATUS_PATH = DEFAULT_OUT_DIR / "status.json"
DEFAULT_JSONL_PATH = DEFAULT_OUT_DIR / "chronometer_lab.jsonl"
DEFAULT_CAPABILITIES_PATH = DEFAULT_OUT_DIR / "capabilities.json"
DEFAULT_LOCK_PATH = DEFAULT_OUT_DIR / "chronometer.lock"

# Upstream reference source defaults (runtime dir first, legacy repo out/ fallback)
LEGACY_GNSS_OUT_DIR = LAB_DIR.parent / "gnss_probe" / "out"
DEFAULT_GNSS_OUT_DIR = lab_runtime_dir("gnss_probe")
DEFAULT_GNSS_STATUS_PATH = DEFAULT_GNSS_OUT_DIR / "status.json"
DEFAULT_GNSS_JSONL_PATH = DEFAULT_GNSS_OUT_DIR / "gnss_lab.jsonl"
DEFAULT_DECODE_STATE_PATH = Path("/data/adb/edge-core/decode_state.json")
DEFAULT_RTC_PATH = Path("/dev/rtc0")


def resolve_gnss_artifact_dir(
    *,
    env: Optional[Mapping[str, str]] = None,
    legacy_dir: Optional[Union[str, Path]] = LEGACY_GNSS_OUT_DIR,
) -> ResolvedArtifactPath:
    """Resolve upstream ``gnss_probe`` artifact directory with legacy ``out/`` fallback."""
    return resolve_lab_artifact_path(
        "gnss_probe",
        legacy_dir=legacy_dir,
        probe_filename="status.json",
        env=env,
    )

# Explicit opt-in & control environment variables
ENV_OPT_IN = "DECK_LAB_CHRONOMETER"
ENV_APPLY = "DECK_LAB_CHRONOMETER_APPLY"
ENV_NTP_ENABLE = "DECK_LAB_CHRONOMETER_NTP_ENABLE"
ENV_NTP_PORT = "DECK_LAB_CHRONOMETER_NTP_PORT"
ENV_NTP_BIND = "DECK_LAB_CHRONOMETER_NTP_BIND"

# Defaults for optional local LAN NTPv4 server
DEFAULT_NTP_BIND = "127.0.0.1"
DEFAULT_NTP_PORT = 1123

# Telemetry rotation bounds (copy-truncate)
DEFAULT_JSONL_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB
DEFAULT_JSONL_MAX_BACKUPS = 2

# Source staleness thresholds (seconds)
DEFAULT_MAX_GNSS_AGE_S = 30.0
DEFAULT_MAX_DECODE_STATE_AGE_S = 120.0

# Conservative NTP stratum advertised for secondary modem_qc offset source
MODEM_QC_STRATUM = 12

# Standardized ZERO-MOCK chronometer states
STATE_STANDBY_OPT_IN_DISABLED = "STANDBY_OPT_IN_DISABLED"
STATE_STANDBY_LOCK_CONTENTION = "STANDBY_LOCK_CONTENTION"
STATE_STANDBY = "STANDBY"
STATE_LIVE_GNSS = "LIVE_GNSS"
STATE_LIVE_MODEM_QC = "LIVE_MODEM_QC"

STANDBY_STATES = frozenset(
    {
        STATE_STANDBY_OPT_IN_DISABLED,
        STATE_STANDBY_LOCK_CONTENTION,
        STATE_STANDBY,
    }
)

LIVE_STATES = frozenset(
    {
        STATE_LIVE_GNSS,
        STATE_LIVE_MODEM_QC,
    }
)

# Linux capability bit numbers (include/uapi/linux/capability.h)
CAP_NET_BIND_SERVICE = 10
CAP_SYS_TIME = 25

# Memory budget for isolated chronometer spike
RSS_BUDGET_MB = 30.0

# Explicitly tracked unverified hardware assumptions until on-device TB-X704V execution
UNVERIFIED_HARDWARE_ASSUMPTIONS: Tuple[str, ...] = (
    "Android seccomp inside the TB-X704V Ubuntu 22.04 chroot (3.18.140-lineageos) is "
    "proven to block reboot(2) with EPERM (deck/STAGE2_5_REPORT.md:L41-L42); support for "
    "adjtimex(2), clock_adjtime(2), and CAP_SYS_TIME remains unverified until probed on-device.",
    "CAP_NET_BIND_SERVICE for binding privileged UDP port 123 inside the chroot remains "
    "unverified until probed on-device (defaulting to unprivileged UDP port 1123).",
    "/dev/rtc0 read (RTC_RD_TIME) and write access inside the TB-X704V chroot remain "
    "unverified until probed on-device.",
)
