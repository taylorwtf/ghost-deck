"""Stdlib-only I/O, locking, atomic JSON, artifact rotation, CPU, and RSS helpers."""

from __future__ import annotations

import errno
import fcntl
import json
import os
import resource
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from . import (
    DEFAULT_OUT_CAP_BYTES,
    ENV_OPT_IN,
    LAB_PROC_PATTERNS,
    PRODUCTION_PROC_PATTERNS,
)

# Files under out/ that are critical provenance state and must NEVER be pruned
# by rotating log caps.
PROTECTED_OUT_FILES = frozenset(
    {
        "vault_ledger.jsonl",
        "vault_key.json",
        "status.json",
        "latest_probe.json",
        "latest_soak.json",
        "latest_tamper_check.json",
        "vault_sentinel.lock",
    }
)


def utc_iso(ts: Optional[float] = None) -> str:
    """Return an ISO-8601 UTC timestamp string."""
    when = time.time() if ts is None else ts
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))


def is_opt_in_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True iff ``DECK_LAB_VAULT_SENTINEL=1`` is explicitly set."""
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


def write_json_atomic(
    path: Union[str, Path],
    payload: Dict[str, Any],
    mode: int = 0o644,
) -> None:
    """Atomically write JSON to ``path`` using a PID-scoped temp file + ``os.replace``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.tmp.{os.getpid()}"
    data = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd = os.open(str(tmp_path), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, mode)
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


def load_json_opt(path: Union[str, Path]) -> Optional[Dict[str, Any]]:
    """Load a JSON object file if present and valid, else return None."""
    target = Path(path)
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def load_jsonl(path: Union[str, Path]) -> List[Dict[str, Any]]:
    """Read a JSONL file into a list of dicts, skipping blank lines."""
    target = Path(path)
    if not target.is_file():
        return []
    out: List[Dict[str, Any]] = []
    with open(target, "r", encoding="utf-8") as fh:
        for line in fh:
            text = line.strip()
            if not text:
                continue
            obj = json.loads(text)
            if isinstance(obj, dict):
                out.append(obj)
    return out


def append_jsonl(path: Union[str, Path], record: Dict[str, Any]) -> None:
    """Append a single JSON object line to ``path`` and flush immediately."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    with open(target, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()


def append_bounded_jsonl(
    path: Union[str, Path],
    record: Dict[str, Any],
    max_file_bytes: int = 1024 * 1024,
    max_dir_bytes: int = DEFAULT_OUT_CAP_BYTES,
) -> List[str]:
    """Append a JSONL record with oldest-first rotation and directory byte cap.

    Rotates ``path`` to ``<path>.<epoch_ms>.rot`` when ``path`` reaches
    ``max_file_bytes``, then enforces ``max_dir_bytes`` across non-protected
    files in ``path.parent`` by deleting oldest files first.
    Returns a list of deleted rotated filenames (if any).
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    line_bytes = len(line.encode("utf-8"))

    if max_file_bytes > 0 and target.is_file():
        try:
            cur_size = target.stat().st_size
        except OSError:
            cur_size = 0
        if cur_size > 0 and (cur_size + line_bytes) > max_file_bytes:
            stamp = int(time.time() * 1000)
            rotated = target.parent / f"{target.name}.{stamp}.rot"
            seq = 0
            while rotated.exists():
                seq += 1
                rotated = target.parent / f"{target.name}.{stamp}_{seq}.rot"
            try:
                os.replace(str(target), str(rotated))
            except OSError:
                pass

    with open(target, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()

    return enforce_out_cap(
        target.parent, max_bytes=max_dir_bytes, keep_file=target.name
    )


def enforce_out_cap(
    out_dir: Union[str, Path],
    max_bytes: int = DEFAULT_OUT_CAP_BYTES,
    keep_file: Optional[str] = None,
) -> List[str]:
    """Enforce oldest-first byte cap on rotatable files under ``out_dir``.

    Never removes ``PROTECTED_OUT_FILES`` (ledger, key, status, soak reports,
    or lockfile). Returns list of removed file paths.
    """
    root = Path(out_dir)
    if max_bytes <= 0 or not root.is_dir():
        return []

    candidates: List[Tuple[float, int, Path]] = []
    total_bytes = 0
    for entry in root.iterdir():
        if not entry.is_file() or entry.is_symlink():
            continue
        if entry.name in PROTECTED_OUT_FILES:
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        total_bytes += st.st_size
        # Prefer pruning rotated files before active keep_file
        priority = 1 if (keep_file and entry.name == keep_file) else 0
        candidates.append((priority, st.st_mtime, st.st_size, entry))  # type: ignore[arg-type]

    if total_bytes <= max_bytes:
        return []

    candidates.sort(key=lambda item: (item[0], item[1]))  # type: ignore[index]
    removed: List[str] = []
    for _prio, _mtime, size, path in candidates:  # type: ignore[misc]
        if total_bytes <= max_bytes:
            break
        if keep_file and path.name == keep_file:
            # Truncate active file only if even after pruning all rotated files we exceed cap
            try:
                os.truncate(str(path), 0)
                total_bytes -= size
                removed.append(f"{path.name}:truncated")
            except OSError:
                pass
            continue
        try:
            path.unlink()
            total_bytes -= size
            removed.append(path.name)
        except OSError:
            pass
    return removed


def process_cpu_seconds() -> float:
    """Return cumulative user+system CPU seconds consumed by this process."""
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return float(usage.ru_utime + usage.ru_stime)


def compute_cpu_overhead_pct(
    cpu_delta_sec: float,
    wall_delta_sec: float,
) -> float:
    """Compute percentage CPU overhead over wall elapsed time."""
    if wall_delta_sec <= 0.0:
        return 0.0
    return round((max(0.0, cpu_delta_sec) / wall_delta_sec) * 100.0, 3)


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
