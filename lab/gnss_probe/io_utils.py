"""Stdlib-only I/O, locking, atomic JSON, and RSS accounting utilities."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union

from . import ENV_OPT_IN, LAB_PROC_PATTERNS, PRODUCTION_PROC_PATTERNS


def utc_iso(ts: Optional[float] = None) -> str:
    """Return an ISO-8601 UTC timestamp string."""
    when = time.time() if ts is None else ts
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))


def is_opt_in_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True iff ``DECK_LAB_GNSS_PROBE=1`` is explicitly set."""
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


def measure_self_rss_mb(proc_root: str = "/proc") -> Optional[float]:
    """Return current process RSS in MiB, or None if unreadable."""
    kb = _read_vmrss_kb(Path(proc_root) / str(os.getpid()) / "status")
    if kb is None:
        return None
    return round(kb / 1024.0, 2)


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

    for entry in os.listdir(root):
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
