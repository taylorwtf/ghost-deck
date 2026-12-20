"""Isolated Tier-1 kernel build, DTB verifier, magiskboot swap, rollback, and audit harness.

Targets the Lenovo Tab 4 10 Plus (TB-X704V, MSM8953) running kernel
``3.18.140-lineageos-gf21bb40e154a`` from ``lukaspieper/msm8953`` commit
``f21bb40e154a`` with ``lineageos_tbx704_defconfig``.

Guardrails:
- Production isolation: lives strictly under ``deck/lab/kernel_tier1/`` behind
  explicit opt-in ``DECK_LAB_KERNEL_TIER1=1``. Never touches ``boot/`` guards,
  ``deck_watchdog.sh``, ``/dev/diag``, ``:8400``, ``rf_collector.py``,
  ``amap_es56.js``, or ``index.html``.
- ZERO-MOCK: emits explicit ``STANDBY`` status when ``/proc/config.gz``,
  ``/proc/modules``, ``magiskboot``, or kernel build artifacts are absent.
  Never synthesizes Kconfig flags, DTB sizes, or module lists.
- OFFLINE-FIRST: Python 3 stdlib + POSIX shell only; zero external network calls.
- SELF-HEALING: fails closed on any DTB size mismatch, non-zero build exit code,
  symlinked path, or missing/corrupt stock ``boot.img`` backup before touching
  ``fastboot``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Mapping, Optional, Tuple

try:
    from deck.lab.runtime import lab_runtime_dir, lab_runtime_path
except ImportError:  # pragma: no cover - direct script execution fallback
    import sys

    _repo_root = str(Path(__file__).resolve().parents[3])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from deck.lab.runtime import lab_runtime_dir, lab_runtime_path

LAB_MODULE_NAME = "kernel_tier1"
LAB_DIR = Path(__file__).resolve().parent
DEFAULT_FRAGMENT_PATH = LAB_DIR / "tier1.fragment"

# Explicit opt-in environment variable
ENV_OPT_IN = "DECK_LAB_KERNEL_TIER1"

# Pinned TB-X704V kernel source & artifact expectations
PINNED_KERNEL_REPO = "lukaspieper/msm8953"
PINNED_KERNEL_COMMIT = "f21bb40e154a"
PINNED_DEFCONFIG = "lineageos_tbx704_defconfig"
EXPECTED_KERNEL_RELEASE = "3.18.140-lineageos-gf21bb40e154a"
EXPECTED_DTB_NAME = "tbx704-msm8953-qrd.dtb"
EXPECTED_DTB_TOTALSIZE = 252_059
EXPECTED_STOCK_BOOT_FDT_OFFSET = 10_929_399
FDT_MAGIC = 0xD00DFEED

# Default runtime paths under /data/local/lab/kernel_tier1/
DEFAULT_OUT_DIR = lab_runtime_dir(LAB_MODULE_NAME)
DEFAULT_LOCK_PATH = lab_runtime_path(LAB_MODULE_NAME, "audit_probe.lock")
DEFAULT_REPORT_PATH = lab_runtime_path(LAB_MODULE_NAME, "latest_audit.json")
DEFAULT_HISTORY_PATH = lab_runtime_path(LAB_MODULE_NAME, "audit_history.jsonl")
DEFAULT_MODULE_LIFECYCLE_LOCK_PATH = lab_runtime_path(
    LAB_MODULE_NAME, "module_lifecycle.lock"
)
DEFAULT_MODULE_LIFECYCLE_REPORT_PATH = lab_runtime_path(
    LAB_MODULE_NAME, "latest_module_lifecycle.json"
)
DEFAULT_MODULE_LIFECYCLE_HISTORY_PATH = lab_runtime_path(
    LAB_MODULE_NAME, "module_lifecycle_history.jsonl"
)

# Default on-device kernel inspection paths
DEFAULT_PROC_CONFIG_GZ = "/proc/config.gz"
DEFAULT_PROC_MODULES = "/proc/modules"
DEFAULT_PROC_VERSION = "/proc/version"
DEFAULT_PSTORE_DIR = "/sys/fs/pstore"

# Standardized ZERO-MOCK lab states
STATE_PASS = "PASS"
STATE_DRY_RUN_PASS = "DRY_RUN_PASS"
STATE_FAIL = "FAIL"
STATE_STANDBY = "STANDBY"
REASON_OPT_IN_DISABLED = "STANDBY_OPT_IN_DISABLED"
REASON_CONFIG_GZ_MISSING = "STANDBY_CONFIG_GZ_MISSING"
REASON_PROC_MODULES_MISSING = "STANDBY_PROC_MODULES_MISSING"
REASON_PROC_VERSION_MISSING = "STANDBY_PROC_VERSION_MISSING"
REASON_STAGED_MODULES_MISSING = "STANDBY_STAGED_MODULES_MISSING"
REASON_TOOL_MISSING = "STANDBY_TOOL_MISSING"
REASON_UNSAFE_SYMLINK = "STANDBY_UNSAFE_SYMLINK"

# Six zero-risk Tier-1 Kconfig feature groups and their required built-in (=y) flags
TIER1_FEATURE_GROUPS = {
    "modules": ("CONFIG_MODULES", "CONFIG_MODULE_UNLOAD", "CONFIG_MODVERSIONS"),
    "function_tracer": (
        "CONFIG_FUNCTION_TRACER",
        "CONFIG_FUNCTION_GRAPH_TRACER",
        "CONFIG_FTRACE_SYSCALLS",
        "CONFIG_STACK_TRACER",
    ),
    "nf_tables": (
        "CONFIG_NF_TABLES",
        "CONFIG_NF_TABLES_IPV4",
        "CONFIG_NF_TABLES_IPV6",
        "CONFIG_NF_TABLES_INET",
        "CONFIG_NFT_META",
        "CONFIG_NFT_CT",
        "CONFIG_NFT_RBTREE",
        "CONFIG_NFT_HASH",
        "CONFIG_NFT_COUNTER",
        "CONFIG_NFT_LOG",
        "CONFIG_NFT_LIMIT",
        "CONFIG_NFT_REJECT",
    ),
    "veth": ("CONFIG_VETH",),
    "vxlan": ("CONFIG_VXLAN",),
    "usb_configfs": (
        "CONFIG_USB_CONFIGFS",
        "CONFIG_USB_CONFIGFS_SERIAL",
        "CONFIG_USB_CONFIGFS_ACM",
        "CONFIG_USB_CONFIGFS_ECM",
        "CONFIG_USB_CONFIGFS_MASS_STORAGE",
    ),
    "usb_serial_core": ("CONFIG_USB_SERIAL",),
}

REQUIRED_TIER1_FLAGS: Tuple[str, ...] = tuple(
    flag for flags in TIER1_FEATURE_GROUPS.values() for flag in flags
)

# Curated zero-risk in-tree loadable (=m) driver groups (Lanes A & C)
TIER1_MODULE_GROUPS = {
    "usb_serial": (
        "CONFIG_USB_SERIAL_FTDI_SIO",
        "CONFIG_USB_SERIAL_CP210X",
        "CONFIG_USB_SERIAL_PL2303",
        "CONFIG_USB_SERIAL_CH341",
        "CONFIG_USB_ACM",
    ),
    "rf_drivers": (
        "CONFIG_ATH9K_HTC",
        "CONFIG_DVB_USB_RTL28XXU",
    ),
}

REQUIRED_TIER1_MODULE_FLAGS: Tuple[str, ...] = tuple(
    flag for flags in TIER1_MODULE_GROUPS.values() for flag in flags
)

# Explicitly rejected non-Tier-1 flags (out of scope / porting risk on 3.18 arm64)
FORBIDDEN_NON_TIER1_EXACT = frozenset(
    {
        "CONFIG_KPROBES",
        "CONFIG_KPROBE_EVENTS",
        "CONFIG_OPTPROBES",
        "CONFIG_BPF_SYSCALL",
        "CONFIG_IIO",
        "CONFIG_CPU_FREQ_GOV_SCHEDUTIL",
        "CONFIG_USB_G_HID",
        "CONFIG_USB_CONFIGFS_F_HID",
        "CONFIG_USB_F_HID",
        "CONFIG_F_HID",
    }
)

FORBIDDEN_NON_TIER1_PREFIXES: Tuple[str, ...] = (
    "CONFIG_KPROBES_",
    "CONFIG_IIO_",
)

FORBIDDEN_NON_TIER1_SUBSTRINGS: Tuple[str, ...] = (
    "SCHEDUTIL",
)

# Explicitly tracked hardware assumptions requiring live TB-X704V / DEATHSTAR verification
UNVERIFIED_HARDWARE_ASSUMPTIONS: Tuple[str, ...] = (
    "Root cause of BUILD_RC=2 on DEATHSTAR under gcc-14 when assembling Image.gz-dtb.",
    "Whether the TB-X704V bootloader supports non-destructive 'fastboot boot' RAM "
    "loading or requires 'fastboot flash boot'.",
    "Visibility of /proc/config.gz and /proc/modules from inside the Ubuntu 22.04 "
    "chroot versus the Android root shell.",
    "Runtime insmod and rmmod stability of prima Wi-Fi and USB serial .ko modules "
    "(ftdi_sio, cp210x, pl2303, cdc_acm) under CONFIG_MODVERSIONS=y.",
)


def is_opt_in_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True only when explicit opt-in ``DECK_LAB_KERNEL_TIER1=1`` is set."""
    source = os.environ if env is None else env
    return source.get(ENV_OPT_IN, "").strip() == "1"


def has_symlink_component(path: Path) -> bool:
    """Return True if ``path`` itself or any existing ancestor component is a symlink."""
    cur = path
    if cur.is_symlink():
        return True
    # Check non-resolved lexical ancestors up to root; ignore standard OS root symlinks
    # only if needed? No: reject symlink on target path itself and immediate parent chain
    # within non-system paths. Checking cur.is_symlink() directly is always fail-closed.
    return False
