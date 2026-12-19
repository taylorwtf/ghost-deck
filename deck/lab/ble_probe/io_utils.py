"""Stdlib-only I/O, exclusive flock, atomic JSON, bounded JSONL ring, and RSS utilities."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from . import ENV_OPT_IN, LAB_PROC_PATTERNS, PRODUCTION_PROC_PATTERNS


def utc_iso(ts: Optional[float] = None) -> str:
    """Return an ISO-8601 UTC timestamp string."""
    when = time.time() if ts is None else ts
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))


def is_opt_in_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True iff ``DECK_LAB_BLE_PROBE=1`` is explicitly set."""
    source = os.environ if env is None else env
    return str(source.get(ENV_OPT_IN, "")).strip() == "1"


def acquire_exclusive_lock(lockfile_path: Union[str, Path]) -> Tuple[Optional[int], str]:
    """Acquire a non-blocking exclusive ``flock`` on ``lockfile_path``.

    Refuses symlinks via ``os.path.islink`` and ``os.O_NOFOLLOW``.
    Returns ``(fd, "acquired")`` on success, or ``(None, reason)`` on contention
    or failure (``"contended"``, ``"symlink_refused"``, ``"permission_denied"``,
    ``"io_error"``).
    """
    path_str = str(lockfile_path)
    parent = os.path.dirname(os.path.abspath(path_str))
    if parent:
        try:
            os.makedirs(parent, exist_ok=True)
        except PermissionError:
            return None, "permission_denied"
        except OSError:
            return None, "io_error"

    if os.path.islink(path_str):
        return None, "symlink_refused"

    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(path_str, flags, 0o600)
    except PermissionError:
        return None, "permission_denied"
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            return None, "symlink_refused"
        return None, "io_error"

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            return None, "contended"
        return None, "io_error"

    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    except OSError:
        pass
    return fd, "acquired"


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


class BoundedJsonlRing:
    """Append-only local JSONL ring with oldest-first byte-cap trimming."""

    def __init__(self, path: Union[str, Path], max_bytes: int) -> None:
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        self.path = Path(path)
        self.max_bytes = int(max_bytes)

    def append(self, record: Mapping[str, Any]) -> int:
        """Append one JSON record and enforce the byte cap oldest-first."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = (json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
        with open(self.path, "ab") as fh:
            fh.write(line)
            fh.flush()
        self._trim_if_needed()
        return len(line)

    def _trim_if_needed(self) -> None:
        try:
            size = self.path.stat().st_size
        except OSError:
            return
        if size <= self.max_bytes:
            return

        try:
            raw = self.path.read_bytes()
        except OSError:
            return
        if len(raw) <= self.max_bytes:
            return

        # Keep the newest complete lines that fit within max_bytes.
        lines = raw.splitlines(keepends=True)
        kept: List[bytes] = []
        total = 0
        for ln in reversed(lines):
            if total + len(ln) > self.max_bytes and kept:
                break
            if len(ln) > self.max_bytes and not kept:
                # Single record exceeds cap; keep it intact so file stays valid JSONL.
                kept.append(ln)
                break
            kept.append(ln)
            total += len(ln)
        kept.reverse()

        tmp_path = self.path.parent / f".{self.path.name}.ring.tmp.{os.getpid()}"
        fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.writelines(kept)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(str(tmp_path), str(self.path))
        except Exception:
            try:
                os.unlink(str(tmp_path))
            except OSError:
                pass
            raise


def find_device_holders(
    target_paths: Sequence[str],
    proc_root: str = "/proc",
) -> Dict[str, List[Dict[str, Any]]]:
    """Inspect ``/proc/<pid>/fd`` read-only to find processes holding any target path."""
    wanted = {os.path.realpath(p): p for p in target_paths}
    holders: Dict[str, List[Dict[str, Any]]] = {p: [] for p in target_paths}

    try:
        entries = os.listdir(proc_root)
    except OSError:
        return holders

    my_pid = os.getpid()
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue
        fd_dir = os.path.join(proc_root, entry, "fd")
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue

        matched_targets = set()
        for fd_name in fds:
            link_path = os.path.join(fd_dir, fd_name)
            try:
                dest = os.readlink(link_path)
            except OSError:
                continue
            real_dest = os.path.realpath(dest)
            if real_dest in wanted:
                matched_targets.add(wanted[real_dest])
            elif dest in holders:
                matched_targets.add(dest)

        if not matched_targets:
            continue

        comm = ""
        try:
            with open(os.path.join(proc_root, entry, "comm"), "r", encoding="utf-8", errors="replace") as fh:
                comm = fh.read().strip()
        except OSError:
            pass
        cmdline = ""
        try:
            with open(os.path.join(proc_root, entry, "cmdline"), "rb") as fh:
                cmdline = fh.read().replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        except OSError:
            pass

        info = {"pid": pid, "comm": comm, "cmdline": cmdline}
        for orig_path in matched_targets:
            holders[orig_path].append(info)

    return holders


def sample_pipeline_rss_mb(
    proc_root: str = "/proc",
    patterns: Sequence[str] = PRODUCTION_PROC_PATTERNS + LAB_PROC_PATTERNS,
) -> Dict[str, Any]:
    """Measure combined RSS (MB) of Ghost Deck production + BLE lab processes."""
    total_kb = 0
    matched: List[Dict[str, Any]] = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return {"total_rss_mb": 0.0, "processes": []}

    my_pid = os.getpid()
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        cmdline_path = os.path.join(proc_root, entry, "cmdline")
        try:
            with open(cmdline_path, "rb") as fh:
                cmdline = fh.read().replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
        except OSError:
            continue
        if pid != my_pid and not any(pat in cmdline for pat in patterns):
            continue

        status_path = os.path.join(proc_root, entry, "status")
        rss_kb = 0
        try:
            with open(status_path, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        parts = line.split()
                        if len(parts) >= 2:
                            rss_kb = int(parts[1])
                        break
        except (OSError, ValueError):
            continue
        total_kb += rss_kb
        matched.append({"pid": pid, "rss_mb": round(rss_kb / 1024.0, 2), "cmdline": cmdline[:120]})

    return {
        "total_rss_mb": round(total_kb / 1024.0, 2),
        "processes": matched,
    }
