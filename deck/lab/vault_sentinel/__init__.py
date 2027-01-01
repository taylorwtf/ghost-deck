"""Isolated dual tracepoint sentinel and signed RF archaeology vault lab spike.

Runs manually outside ``deck/deck_watchdog.sh``, ``deck/deck_server.py``,
``deck/lte_decode.py``, and ``deck/rf_watchdog.py``.

Enforces:
- Explicit opt-in guard: ``DECK_LAB_VAULT_SENTINEL=1``
- Hardware feasibility first: read-only preflight for ``/dev/hwrng``,
  ``debugfs`` / ``tracefs`` tracepoints, and ``ring_manifest``
- ZERO-MOCK: never fabricates tracepoint counts, kernel events, or hardware RNG
  entropy bytes; emits explicit ``STANDBY_*`` states when interfaces are absent
  or busy
- OFFLINE-FIRST: Python 3 standard library only; zero outbound network calls
- SELF-HEALING: non-blocking exclusive ``flock`` lockfile and guaranteed
  tracepoint teardown on exit, ``SIGTERM``, or ``SIGINT``
- Resource budgets: lab CPU overhead < 2.0%, combined pipeline RSS < 350 MB,
  and oldest-first rotation cap for sentinel artifacts under ``out/``
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Dict, Tuple

try:
    from deck.lab.runtime import lab_runtime_dir
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = Path(__file__).resolve().parent.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    from runtime import lab_runtime_dir  # type: ignore

LAB_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = lab_runtime_dir("vault_sentinel")
DEFAULT_STATUS_PATH = DEFAULT_OUT_DIR / "status.json"
DEFAULT_PROBE_REPORT_PATH = DEFAULT_OUT_DIR / "latest_probe.json"
DEFAULT_LEDGER_PATH = DEFAULT_OUT_DIR / "vault_ledger.jsonl"
DEFAULT_KEY_PATH = DEFAULT_OUT_DIR / "vault_key.json"
DEFAULT_ANOMALIES_PATH = DEFAULT_OUT_DIR / "anomalies.jsonl"
DEFAULT_EVENTS_PATH = DEFAULT_OUT_DIR / "events.jsonl"
DEFAULT_SOAK_REPORT_PATH = DEFAULT_OUT_DIR / "latest_soak.json"
DEFAULT_TAMPER_REPORT_PATH = DEFAULT_OUT_DIR / "latest_tamper_check.json"
DEFAULT_LOCK_PATH = DEFAULT_OUT_DIR / "vault_sentinel.lock"

# Default Ghost Deck production paths (read-only in lab spike)
DEFAULT_RFDB_PATH = "/root/deck/rf.db"
DEFAULT_RING_DIR = "/root/deck/lte/ring"
DEFAULT_USB_RING_DIR = "/root/deck/lte/usb_ring"
DEFAULT_USB_STATE_PATH = "/data/adb/edge-core/usb_pull_state.json"
DEFAULT_USB_EVICTION_KEY_PATH = "/data/adb/edge-core/usb-pull-auth/usb_pull_token"
DEFAULT_HWRNG_PATH = "/dev/hwrng"
DEFAULT_DEBUGFS_TRACING_DIR = "/sys/kernel/debug/tracing"
DEFAULT_TRACEFS_TRACING_DIR = "/sys/kernel/tracing"

# Explicit opt-in environment variable
ENV_OPT_IN = "DECK_LAB_VAULT_SENTINEL"

# Standardized ZERO-MOCK lab states
STATE_STANDBY_OPT_IN_DISABLED = "STANDBY_OPT_IN_DISABLED"
STATE_STANDBY_LOCK_CONTENTION = "STANDBY_LOCK_CONTENTION"
STATE_STANDBY_NO_HWRNG = "STANDBY_NO_HWRNG"
STATE_STANDBY_NO_DEBUGFS = "STANDBY_NO_DEBUGFS"
STATE_PREFLIGHT_READY = "PREFLIGHT_READY"
STATE_PREFLIGHT_DEGRADED = "PREFLIGHT_DEGRADED"
STATE_DEGRADED_LEDGER_CORRUPT = "DEGRADED_LEDGER_CORRUPT"
STATE_LIVE_VAULT_SEALED = "LIVE_VAULT_SEALED"
STATE_LIVE_SENTINEL = "LIVE_SENTINEL"

STANDBY_STATES = frozenset(
    {
        STATE_STANDBY_OPT_IN_DISABLED,
        STATE_STANDBY_LOCK_CONTENTION,
        STATE_STANDBY_NO_HWRNG,
        STATE_STANDBY_NO_DEBUGFS,
    }
)

# Curated low-overhead kernel tracepoint subset (irq, sched, net, power)
CURATED_TRACEPOINTS: Dict[str, Tuple[str, ...]] = {
    "irq": ("irq_handler_entry", "softirq_entry"),
    "sched": ("sched_switch", "sched_wakeup"),
    "net": ("netif_rx", "net_dev_xmit"),
    "power": ("cpu_frequency", "cpu_idle"),
}

# Cryptographic / verification constants
LEDGER_GENESIS_HASH = "0" * 64
HWRNG_KEY_BYTES = 32
HWRNG_NONCE_BYTES = 16
VAULT_HASH_CHUNK_SIZE = 65536
VAULT_MAX_FILE_BYTES = 256 * 1024 * 1024  # 256 MiB cap matching deck_server.py

# Resource & graduation budgets
CPU_OVERHEAD_BUDGET_PCT = 2.0
RSS_BUDGET_MB = 350.0
MIN_SEALED_SEGMENTS = 5
MIN_SOAK_DURATION_SEC = 20 * 60.0  # 1200 seconds
DEFAULT_OUT_CAP_BYTES = 10 * 1024 * 1024  # 10 MiB cap for rotating sentinel logs
DEFAULT_MAX_TRACE_READ_BYTES = 256 * 1024  # 256 KiB per poll cap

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
    "vault_sentinel/probe.py",
    "vault_sentinel/sentinel.py",
    "vault_sentinel/vault_ledger.py",
    "vault_sentinel.probe",
    "vault_sentinel.sentinel",
    "vault_sentinel.vault_ledger",
)

# Explicitly tracked unverified hardware assumptions until on-device TB-X704V preflight
UNVERIFIED_HARDWARE_ASSUMPTIONS: Tuple[str, ...] = (
    "/dev/hwrng character device presence, permissions, and non-blocking entropy "
    "readability inside the Ubuntu 22.04 arm64 chroot are unverified until "
    "probe.py runs on-device.",
    "Host-to-chroot debugfs (/sys/kernel/debug/tracing/events) or tracefs mount "
    "availability is unverified until probe.py runs on-device (boot/99-deck.sh "
    "does not mount /sys or debugfs by default).",
    "Curated irq/sched/net/power tracepoint event overhead (<2% CPU) and "
    "devfreq sysfs node availability on TB-X704V kernel 3.18.140 are unverified "
    "until the 20-minute on-device soak completes.",
)
