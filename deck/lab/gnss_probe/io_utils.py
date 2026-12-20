"""Stdlib-only I/O, locking, atomic JSON, and RSS accounting utilities."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple, Union

from . import ENV_OPT_IN, LAB_PROC_PATTERNS, PRODUCTION_PROC_PATTERNS

try:
    from deck.lab.runtime import (
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        RotatingJsonlWriter,
        acquire_exclusive_lock,
        append_jsonl as _runtime_append_jsonl,
        is_lock_held,
        is_opt_in_enabled as _runtime_is_opt_in_enabled,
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
        measure_pipeline_rss_mb as _runtime_measure_pipeline_rss_mb,
        measure_self_rss_mb,
        release_exclusive_lock,
        utc_iso,
        write_json_atomic as _runtime_write_json_atomic,
    )


def is_opt_in_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True iff ``DECK_LAB_GNSS_PROBE=1`` is explicitly set."""
    return _runtime_is_opt_in_enabled(ENV_OPT_IN, env=env)


def write_json_atomic(path: Union[str, Path], payload: Dict[str, Any]) -> None:
    """Atomically write JSON to ``path`` via sibling temp file + ``os.fsync`` + ``os.replace``."""
    _runtime_write_json_atomic(path, payload, mode=0o644)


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


def measure_pipeline_rss_mb(
    proc_root: str = "/proc",
    patterns: Sequence[str] = PRODUCTION_PROC_PATTERNS + LAB_PROC_PATTERNS,
) -> Tuple[float, Dict[str, float]]:
    """Measure combined RSS (MiB) of matching production + lab processes in ``proc_root``."""
    return _runtime_measure_pipeline_rss_mb(proc_root=proc_root, patterns=patterns)


__all__ = [
    "acquire_exclusive_lock",
    "append_jsonl",
    "is_lock_held",
    "is_opt_in_enabled",
    "measure_pipeline_rss_mb",
    "measure_self_rss_mb",
    "release_exclusive_lock",
    "utc_iso",
    "write_json_atomic",
]
