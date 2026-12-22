"""Stdlib-only I/O, locking, atomic JSON, artifact rotation, CPU, and RSS helpers."""

from __future__ import annotations

import errno
import fnmatch
import json
import os
import resource
import stat
import sys
import time
from pathlib import Path
from typing import IO, Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from . import (
    DEFAULT_OUT_CAP_BYTES,
    ENV_OPT_IN,
    LAB_PROC_PATTERNS,
    PRODUCTION_PROC_PATTERNS,
)

try:
    from deck.lab.runtime import (
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        RotatingJsonlWriter,
        acquire_exclusive_lock,
        append_jsonl as _runtime_append_jsonl,
        is_lock_held,
        is_opt_in_enabled as _runtime_is_opt_in_enabled,
        load_json_opt,
        load_jsonl,
        measure_pipeline_rss_mb as _runtime_measure_pipeline_rss_mb,
        measure_self_rss_mb,
        release_exclusive_lock,
        utc_iso,
        write_json_atomic as _runtime_write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import (  # type: ignore
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        RotatingJsonlWriter,
        acquire_exclusive_lock,
        append_jsonl as _runtime_append_jsonl,
        is_lock_held,
        is_opt_in_enabled as _runtime_is_opt_in_enabled,
        load_json_opt,
        load_jsonl,
        measure_pipeline_rss_mb as _runtime_measure_pipeline_rss_mb,
        measure_self_rss_mb,
        release_exclusive_lock,
        utc_iso,
        write_json_atomic as _runtime_write_json_atomic,
    )

# Files under out/ that are critical provenance state and must NEVER be pruned
# by rotating log caps.
PROTECTED_OUT_FILES = frozenset(
    {
        "vault_ledger.jsonl",
        "vault_ledger.rollover.staging.jsonl",
        "vault_key.json",
        "status.json",
        "latest_probe.json",
        "latest_soak.json",
        "latest_tamper_check.json",
        "vault_sentinel.lock",
    }
)

PROTECTED_LEDGER_EPOCH_GLOB = "vault_ledger.*.jsonl"
PROTECTED_LEDGER_STAGING_GLOB = "*.rollover.staging.jsonl"


def is_protected_out_file(name: str) -> bool:
    """Return True if ``name`` is a protected provenance or ledger epoch file."""
    if name in PROTECTED_OUT_FILES:
        return True
    return fnmatch.fnmatchcase(name, PROTECTED_LEDGER_EPOCH_GLOB) or fnmatch.fnmatchcase(
        name, PROTECTED_LEDGER_STAGING_GLOB
    )


def is_opt_in_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True iff ``DECK_LAB_VAULT_SENTINEL=1`` is explicitly set."""
    return _runtime_is_opt_in_enabled(ENV_OPT_IN, env=env)


def write_json_atomic(
    path: Union[str, Path],
    payload: Dict[str, Any],
    mode: int = 0o644,
) -> None:
    """Atomically write JSON to ``path`` via sibling temp file + ``os.fsync`` + ``os.replace``."""
    _runtime_write_json_atomic(path, payload, mode=mode)


def open_regular_readonly(path: Union[str, Path]) -> IO[str]:
    """Open ``path`` for UTF-8 reading with ``O_NOFOLLOW`` and ``S_ISREG`` checks.

    Raises ``OSError(errno.ELOOP, ...)`` for symlinks, ``FileNotFoundError`` if
    missing, and ``OSError(errno.EINVAL, ...)`` if the descriptor is not a
    regular file.
    """
    target = Path(path)
    if target.is_symlink():
        raise OSError(errno.ELOOP, "refusing symlink file", str(target))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(target))
        return os.fdopen(fd, "r", encoding="utf-8")
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def write_jsonl_durable_new(
    path: Union[str, Path],
    record: Dict[str, Any],
    mode: int = 0o644,
) -> int:
    """Create/replace ``path`` with a single compact JSONL row and fsync it (refusing symlinks)."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        raise OSError(errno.ELOOP, "refusing symlink target", str(target))
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    encoded = line.encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags, mode)
    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(target))
        fh = os.fdopen(fd, "wb")
        fd_owned = False
        with fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    return len(encoded)


def append_jsonl_durable(
    path: Union[str, Path],
    record: Dict[str, Any],
) -> int:
    """Append a single compact JSON record without rotation, flushing and fsyncing per row."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        raise OSError(errno.ELOOP, "refusing symlink target", str(target))
    line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    encoded = line.encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(target), flags, 0o644)
    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(target))
        fh = os.fdopen(fd, "ab")
        fd_owned = False
        with fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
        raise
    return len(encoded)


def append_jsonl(
    path: Union[str, Path],
    record: Dict[str, Any],
    *,
    max_total_bytes: int = DEFAULT_MAX_JSONL_BYTES,
    backup_count: int = DEFAULT_JSONL_BACKUPS,
    writer: Optional[RotatingJsonlWriter] = None,
) -> None:
    """Append a single compact JSON record through the size-capped rotating writer."""
    _runtime_append_jsonl(
        path,
        record,
        max_total_bytes=max_total_bytes,
        backup_count=backup_count,
        writer=writer,
    )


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
        if is_protected_out_file(entry.name):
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


def measure_pipeline_rss_mb(
    proc_root: str = "/proc",
    patterns: Sequence[str] = PRODUCTION_PROC_PATTERNS + LAB_PROC_PATTERNS,
) -> Tuple[float, Dict[str, float]]:
    """Measure combined RSS (MiB) of matching production + lab processes in ``proc_root``."""
    return _runtime_measure_pipeline_rss_mb(proc_root=proc_root, patterns=patterns)


__all__ = [
    "PROTECTED_LEDGER_EPOCH_GLOB",
    "PROTECTED_LEDGER_STAGING_GLOB",
    "PROTECTED_OUT_FILES",
    "acquire_exclusive_lock",
    "append_bounded_jsonl",
    "append_jsonl",
    "append_jsonl_durable",
    "compute_cpu_overhead_pct",
    "enforce_out_cap",
    "is_lock_held",
    "is_opt_in_enabled",
    "is_protected_out_file",
    "load_json_opt",
    "load_jsonl",
    "measure_pipeline_rss_mb",
    "measure_self_rss_mb",
    "open_regular_readonly",
    "process_cpu_seconds",
    "release_exclusive_lock",
    "utc_iso",
    "write_json_atomic",
    "write_jsonl_durable_new",
]
