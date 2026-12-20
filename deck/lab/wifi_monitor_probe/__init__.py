"""Isolated dual-mode Wi-Fi monitor lab spike for TB-X704V (prima con_mode=4 & USB AR9271).

Runs manually outside ``deck/deck_watchdog.sh`` and ``deck/deck_supervisor.py``.
Enforces:
- Hardware feasibility first: WCN firmware acceptance of ``con_mode=4`` and radiotap
  emission remain unverified until the first on-device ADB probe run completes.
- Explicit opt-in guard: ``DECK_LAB_WIFI_MONITOR=1`` + exclusive ``flock`` lockfile.
- Out-of-band control-plane safety: requires active ADB or USB RNDIS before touching
  ``/sys/module/wlan/parameters/con_mode``; refuses Wi-Fi LAN SSH-only sessions.
- ZERO-MOCK: explicit ``STANDBY_*`` status values; zero synthetic 802.11 or radiotap frames.
- OFFLINE-FIRST: Python 3 standard library only; zero outbound network calls.
- SELF-HEALING: independent forked watchdog restores ``con_mode=0`` and ``wlan0`` uplink on
  normal exit, timeout (default 60s, max 300s), SIGINT, SIGTERM, or parent death (SIGKILL).
- Memory & disk bounds: combined production + lab RSS < 350 MB; 50 MB oldest-first ring cap.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union

LAB_DIR = Path(__file__).resolve().parent
DEFAULT_OUT_DIR = LAB_DIR / "out"
DEFAULT_LOCK_PATH = DEFAULT_OUT_DIR / "wifi_monitor_probe.lock"
DEFAULT_STATUS_PATH = DEFAULT_OUT_DIR / "status.json"
DEFAULT_PROBE_REPORT_PATH = DEFAULT_OUT_DIR / "latest_probe.json"
DEFAULT_USB_AUDIT_PATH = DEFAULT_OUT_DIR / "latest_usb_audit.json"
DEFAULT_ROLLBACK_HISTORY_PATH = DEFAULT_OUT_DIR / "rollback_history.jsonl"
DEFAULT_UPLINK_POLICY_PATH = DEFAULT_OUT_DIR / "uplink_policy.json"

DEFAULT_CON_MODE_PATH = Path("/sys/module/wlan/parameters/con_mode")
DEFAULT_INTERFACE = "wlan0"

# Explicit opt-in environment variable
ENV_OPT_IN = "DECK_LAB_WIFI_MONITOR"

# Bounded monitor window (seconds)
DEFAULT_DURATION_SEC = 60.0
MAX_DURATION_SEC = 300.0
ROLLBACK_RECOVERY_DEADLINE_SEC = 15.0

# Disk and memory guardrails
RING_CAP_BYTES = 50 * 1024 * 1024  # 50 MiB
DEFAULT_SEGMENT_BYTES = 5 * 1024 * 1024  # 5 MiB per ring segment
RSS_BUDGET_MB = 350.0

# Real-signal RSSI plausibility bounds (dBm)
MIN_VALID_RSSI_DBM = -100
MAX_VALID_RSSI_DBM = -15
REQUIRED_CLEAN_ROLLBACK_CYCLES = 3

# Standardized ZERO-MOCK lab states
STATE_STANDBY_OPT_IN_DISABLED = "STANDBY_OPT_IN_DISABLED"
STATE_STANDBY_LOCK_CONTENTION = "STANDBY_LOCK_CONTENTION"
STATE_STANDBY_NO_OOB_CONTROL = "STANDBY_NO_OOB_CONTROL"
STATE_STANDBY_SYSFS_ABSENT = "STANDBY_SYSFS_ABSENT"
STATE_STANDBY_FW_REJECTED = "STANDBY_FW_REJECTED"
STATE_STANDBY_NO_KERNEL_DRIVER = "STANDBY_NO_KERNEL_DRIVER"
STATE_STANDBY_NO_USB_ADAPTER = "STANDBY_NO_USB_ADAPTER"
STATE_STANDBY_CAPTURE_ERROR = "STANDBY_CAPTURE_ERROR"
STATE_LIVE_MONITOR = "LIVE_MONITOR"
STATE_LIVE_READY = "LIVE_READY"

STANDBY_STATES = frozenset(
    {
        STATE_STANDBY_OPT_IN_DISABLED,
        STATE_STANDBY_LOCK_CONTENTION,
        STATE_STANDBY_NO_OOB_CONTROL,
        STATE_STANDBY_SYSFS_ABSENT,
        STATE_STANDBY_FW_REJECTED,
        STATE_STANDBY_NO_KERNEL_DRIVER,
        STATE_STANDBY_NO_USB_ADAPTER,
        STATE_STANDBY_CAPTURE_ERROR,
    }
)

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
    "wifi_monitor_probe/probe.py",
    "wifi_monitor_probe/capture.py",
    "wifi_monitor_probe/rollback.py",
    "wifi_monitor_probe/usb_audit.py",
    "wifi_monitor_probe.probe",
    "wifi_monitor_probe.capture",
    "wifi_monitor_probe.rollback",
    "wifi_monitor_probe.usb_audit",
)

# Explicitly tracked unverified hardware assumptions until first on-device ADB probe
UNVERIFIED_HARDWARE_ASSUMPTIONS: Tuple[str, ...] = (
    "TB-X704V WCN3680/prima firmware acceptance of /sys/module/wlan/parameters/con_mode=4 "
    "is unverified until the first on-device ADB maintenance probe completes.",
    "Emission of valid IEEE 802.11 radiotap headers (DLT_IEEE802_11_RADIO) and client "
    "probe request frames on wlan0 under con_mode=4 is unverified until on-device capture.",
    "Kernel CONFIG_MODULES=y and ath9k_htc driver support for external AR9271 (0cf3:9271) "
    "USB monitor adapters are unverified until usb_audit.py runs on-device.",
)


def utc_iso(ts: Optional[float] = None) -> str:
    """Return an ISO-8601 UTC timestamp string."""
    when = time.time() if ts is None else ts
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))


def is_opt_in_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True iff ``DECK_LAB_WIFI_MONITOR=1`` is explicitly set."""
    source = os.environ if env is None else env
    return str(source.get(ENV_OPT_IN, "")).strip() == "1"


def acquire_exclusive_lock(lockfile_path: Union[str, Path]) -> Optional[int]:
    """Acquire a non-blocking exclusive ``flock`` on ``lockfile_path``.

    Refuses symlinks via ``O_NOFOLLOW``. Returns open fd on success, or ``None``
    on contention or unsafe path.
    """
    path_str = str(lockfile_path)
    parent = os.path.dirname(os.path.abspath(path_str))
    if parent:
        os.makedirs(parent, exist_ok=True)
    if os.path.islink(path_str):
        return None
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path_str, flags, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    except OSError:
        pass
    return fd


def release_exclusive_lock(fd: Optional[int]) -> None:
    """Release and close an exclusive lock file descriptor."""
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def is_lock_held(lockfile_path: Union[str, Path]) -> bool:
    """Return True if another process currently holds an exclusive ``flock``."""
    path_str = str(lockfile_path)
    if not os.path.exists(path_str) or os.path.islink(path_str):
        return False
    flags = os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path_str, flags)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            return True
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def write_json_atomic(path: Union[str, Path], payload: Dict[str, Any]) -> None:
    """Atomically write JSON to ``path`` using a PID-scoped temp file + ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.tmp.{os.getpid()}"
    data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(target))
    except Exception:
        try:
            os.unlink(str(tmp_path))
        except OSError:
            pass
        raise


def append_jsonl(path: Union[str, Path], record: Dict[str, Any]) -> None:
    """Append a single JSON object line to ``path`` and flush immediately."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True) + "\n"
    with open(target, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()


def _read_vmrss_kb(status_path: Path) -> Optional[int]:
    try:
        text = status_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return int(parts[1])
    return None


def measure_pipeline_rss_mb(
    proc_root: str = "/proc",
    patterns: Sequence[str] = PRODUCTION_PROC_PATTERNS + LAB_PROC_PATTERNS,
) -> Tuple[float, Dict[str, float]]:
    """Measure combined RSS (MiB) of matching production + lab processes in ``proc_root``."""
    root = Path(proc_root)
    if not root.is_dir():
        return 0.0, {}

    per_proc: Dict[str, float] = {}
    total_kb = 0
    my_pid = os.getpid()

    try:
        entries = os.listdir(root)
    except OSError:
        return 0.0, {}

    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        pdir = root / entry
        try:
            raw_cmd = (pdir / "cmdline").read_bytes()
        except OSError:
            continue
        cmdline = " ".join(
            tok.decode("utf-8", "replace") for tok in raw_cmd.split(b"\0") if tok
        )
        matched = pid == my_pid or any(pat in cmdline for pat in patterns)
        if not matched:
            continue
        kb = _read_vmrss_kb(pdir / "status")
        if kb is None:
            continue
        total_kb += kb
        label = f"{pid}:{cmdline[:60]}" if cmdline else f"{pid}:self"
        per_proc[label] = round(kb / 1024.0, 2)

    return round(total_kb / 1024.0, 2), per_proc
