"""Isolated two-stage WireGuard, TUN, and HTB QoS lab probe for TB-X704V.

This lab package lives under ``deck/lab/net_mesh_probe/`` and validates kernel
networking capabilities (``/dev/net/tun``, WireGuard generic netlink, Linux
bridge, and ``tc`` HTB ``qdisc``) inside the Ubuntu 22.04 chroot on TB-X704V
(``3.18.140-lineageos-gf21bb40e154a``) without modifying production
``boot/99-deck.sh``, ``deck/rndis_keep.py``, ``deck/deck_server.py``,
``deck/deck_watchdog.sh``, ``deck/rf_collector.py``, ``deck/index.html``, or
``/dev/diag``.

Operating rules:
- ZERO-MOCK: Never fabricate handshake timestamps, packet counters, RTT
  measurements, or qdisc drop stats. Report explicit ``STANDBY`` states and
  machine-readable reason codes whenever hardware hooks or binaries are absent.
- OFFLINE-FIRST: Python 3 standard library only; zero external network calls.
- SELF-HEALING: Single-instance ``LabInstanceLock``, explicit dual opt-in for
  Stage 2 (``DECK_LAB_NET_MESH_PROBE=1`` and ``--stage2-active``), bounded
  deadman duration (default 60s, max 300s), and deterministic teardown via
  ``atexit``, ``SIGINT``/``SIGTERM`` handlers, and a detached deadman watchdog
  subprocess.
- KERNEL-CONSTRAINED: Never uses ``veth``, ``vxlan``, ``nftables``, or loadable
  kernel modules (``MODULES``, ``NF_TABLES``, ``VETH``, ``VXLAN`` are disabled
  on TB-X704V kernel ``3.18.140-lineageos-gf21bb40e154a``).
"""

from __future__ import annotations

import os
import sys
from typing import Dict, Tuple

try:
    from deck.lab.runtime import (
        DEFAULT_MAX_JSONL_BYTES,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_dir,
        lab_runtime_path,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import (  # type: ignore
        DEFAULT_MAX_JSONL_BYTES,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_dir,
        lab_runtime_path,
    )

MODULE_NAME = "net_mesh_probe"

# Dual opt-in gate for Stage 2 active mutations.
ENV_OPT_IN = "DECK_LAB_NET_MESH_PROBE"

# Mandatory bounded deadman duration (seconds).
MIN_DURATION_S = 1
DEFAULT_DURATION_S = 60
MAX_DURATION_S = 300

# Explicit soak mode ceiling (30-minute graduation soak).
DEFAULT_SOAK_DURATION_S = 1800
MAX_SOAK_DURATION_S = 1800
DEFAULT_SOAK_INTERVAL_S = 60.0
RSS_BUDGET_MB = 350.0

# Default runtime paths under /data/local/lab/net_mesh_probe/.
DEFAULT_RUNTIME_DIR = str(lab_runtime_dir(MODULE_NAME))
DEFAULT_LOCKFILE = str(lab_runtime_path(MODULE_NAME, "net_mesh_probe.lock"))
DEFAULT_REPORT_PATH = str(lab_runtime_path(MODULE_NAME, "net_mesh_probe_report.json"))
DEFAULT_SOAK_REPORT_PATH = str(lab_runtime_path(MODULE_NAME, "latest_soak.json"))
DEFAULT_JSONL_PATH = str(lab_runtime_path(MODULE_NAME, "net_mesh_probe.jsonl"))
DEFAULT_KEY_DIR = str(lab_runtime_path(MODULE_NAME, "keys"))
DEFAULT_JSONL_CAP_BYTES = DEFAULT_MAX_JSONL_BYTES  # 10 MiB

# Default ephemeral WireGuard test topology (non-conflicting with rndis0 10.77.77.0/24).
DEFAULT_WG_IFACE = "wg-lab0"
DEFAULT_WG_PEER_IFACE = "wg-lab1"
DEFAULT_WG_LOCAL_CIDR = "10.99.77.1/30"
DEFAULT_WG_PEER_CIDR = "10.99.77.2/30"
DEFAULT_WG_LOCAL_PORT = 51820
DEFAULT_WG_PEER_PORT = 51821

# Production non-interference expectations.
EXPECTED_RNDIS_IFACE = "rndis0"
EXPECTED_RNDIS_CIDR = "10.77.77.2/24"
EXPECTED_DECK_HOST = "127.0.0.1"
EXPECTED_DECK_PORT = 8400
EXPECTED_SSH_PORT = 2222
EXPECTED_DIAG_PATH = "/dev/diag"
DEFAULT_TUN_PATH = "/dev/net/tun"

# Required chroot binaries for full capability verification.
REQUIRED_BINARIES: Tuple[str, ...] = ("ip", "tc", "wg", "bridge")

# Strictly forbidden interface prefixes for HTB qdisc mutation.
FORBIDDEN_QDISC_PREFIXES: Tuple[str, ...] = (
    "wlan",
    "rmnet_data",
    "rmnet",
)

# Machine-readable ZERO-MOCK STANDBY reason codes.
STANDBY_OPT_IN_REQUIRED = "STANDBY_OPT_IN_REQUIRED"
STANDBY_STAGE2_FLAG_REQUIRED = "STANDBY_STAGE2_FLAG_REQUIRED"
STANDBY_BINARY_MISSING = "STANDBY_BINARY_MISSING"
STANDBY_TUN_ABSENT = "STANDBY_TUN_ABSENT"
STANDBY_TUN_PERMISSION_DENIED = "STANDBY_TUN_PERMISSION_DENIED"
STANDBY_TUN_INVALID_NODE = "STANDBY_TUN_INVALID_NODE"
STANDBY_WG_NETLINK_ABSENT = "STANDBY_WG_NETLINK_ABSENT"
STANDBY_WG_NETLINK_UNAVAILABLE = "STANDBY_WG_NETLINK_UNAVAILABLE"
STANDBY_PERMISSION_DENIED = "STANDBY_PERMISSION_DENIED"
STANDBY_INTERFACE_PROTECTED = "STANDBY_INTERFACE_PROTECTED"
STANDBY_HANDSHAKE_TIMEOUT = "STANDBY_HANDSHAKE_TIMEOUT"
STANDBY_NETNS_UNAVAILABLE = "STANDBY_NETNS_UNAVAILABLE"
STANDBY_WG_SETUP_FAILED = "STANDBY_WG_SETUP_FAILED"
STANDBY_HTB_SETUP_FAILED = "STANDBY_HTB_SETUP_FAILED"
STANDBY_HTB_COUNTERS_ZERO = "STANDBY_HTB_COUNTERS_ZERO"
HTB_CONTROL_P95_EXCEEDED = "HTB_CONTROL_P95_EXCEEDED"
STANDBY_BENCHMARK_TARGET_UNREACHABLE = "STANDBY_BENCHMARK_TARGET_UNREACHABLE"
STANDBY_BENCHMARK_ROUTE_MISMATCH = "STANDBY_BENCHMARK_ROUTE_MISMATCH"
STANDBY_INVALID_DURATION = "STANDBY_INVALID_DURATION"

# Explicitly tracked unverified hardware assumptions until executed on TB-X704V.
UNVERIFIED_HARDWARE_ASSUMPTIONS: Tuple[Dict[str, str], ...] = (
    {
        "id": "netd_chroot_coexistence",
        "status": "UNVERIFIED",
        "assumption": (
            "Whether Android netd overwrites or purges chroot-created wg-lab0 "
            "interfaces, routes, or tc qdisc hierarchies during Wi-Fi or USB "
            "state transitions."
        ),
    },
    {
        "id": "chroot_dev_net_tun_binding",
        "status": "UNVERIFIED",
        "assumption": (
            "Whether /dev/net/tun exists with accessible major/minor device "
            "numbers inside $CH/dev after boot/99-deck.sh bind-mounts /dev."
        ),
    },
    {
        "id": "chroot_userspace_kernel_3_18_compat",
        "status": "UNVERIFIED",
        "assumption": (
            "Whether wireguard-tools (wg), iproute2 (ip, tc, bridge), and HTB "
            "tc schedulers are installed in the Ubuntu 22.04 chroot image and "
            "compatible with kernel 3.18.140."
        ),
    },
)

# Graduation criteria required before modifying any production networking file.
GRADUATION_CRITERIA: Dict[str, object] = {
    "soak_test_minutes": 30,
    "max_netd_route_or_qdisc_resets": 0,
    "max_control_api_p95_ms_under_bulk_load": 100.0,
    "require_cold_reboot_clean_recovery": True,
    "target_production_files": [
        "deck/rndis_keep.py",
        "boot/99-deck.sh",
        "deck/deck_server.py",
    ],
    "blocked_until_graduated": [
        "deck/rf_collector.py",
        "deck/index.html",
    ],
}

__all__ = [
    "DEFAULT_DURATION_S",
    "DEFAULT_JSONL_CAP_BYTES",
    "DEFAULT_JSONL_PATH",
    "DEFAULT_KEY_DIR",
    "DEFAULT_LOCKFILE",
    "DEFAULT_REPORT_PATH",
    "DEFAULT_RUNTIME_DIR",
    "DEFAULT_SOAK_DURATION_S",
    "DEFAULT_SOAK_INTERVAL_S",
    "DEFAULT_SOAK_REPORT_PATH",
    "DEFAULT_TUN_PATH",
    "DEFAULT_WG_IFACE",
    "DEFAULT_WG_LOCAL_CIDR",
    "DEFAULT_WG_LOCAL_PORT",
    "DEFAULT_WG_PEER_CIDR",
    "DEFAULT_WG_PEER_IFACE",
    "DEFAULT_WG_PEER_PORT",
    "ENV_OPT_IN",
    "EXPECTED_DECK_HOST",
    "EXPECTED_DECK_PORT",
    "EXPECTED_DIAG_PATH",
    "EXPECTED_RNDIS_CIDR",
    "EXPECTED_RNDIS_IFACE",
    "EXPECTED_SSH_PORT",
    "FORBIDDEN_QDISC_PREFIXES",
    "GRADUATION_CRITERIA",
    "HTB_CONTROL_P95_EXCEEDED",
    "LabInstanceLock",
    "MAX_DURATION_S",
    "MAX_SOAK_DURATION_S",
    "MIN_DURATION_S",
    "MODULE_NAME",
    "REQUIRED_BINARIES",
    "RSS_BUDGET_MB",
    "RotatingJsonlWriter",
    "STANDBY_BENCHMARK_ROUTE_MISMATCH",
    "STANDBY_BENCHMARK_TARGET_UNREACHABLE",
    "STANDBY_BINARY_MISSING",
    "STANDBY_HANDSHAKE_TIMEOUT",
    "STANDBY_HTB_COUNTERS_ZERO",
    "STANDBY_HTB_SETUP_FAILED",
    "STANDBY_INTERFACE_PROTECTED",
    "STANDBY_INVALID_DURATION",
    "STANDBY_LOCK_CONTENDED",
    "STANDBY_NETNS_UNAVAILABLE",
    "STANDBY_OPT_IN_REQUIRED",
    "STANDBY_PERMISSION_DENIED",
    "STANDBY_STAGE2_FLAG_REQUIRED",
    "STANDBY_TUN_ABSENT",
    "STANDBY_TUN_INVALID_NODE",
    "STANDBY_TUN_PERMISSION_DENIED",
    "STANDBY_WG_NETLINK_ABSENT",
    "STANDBY_WG_NETLINK_UNAVAILABLE",
    "STANDBY_WG_SETUP_FAILED",
    "UNVERIFIED_HARDWARE_ASSUMPTIONS",
    "lab_runtime_dir",
    "lab_runtime_path",
]
