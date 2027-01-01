"""Shared read-only file contract under ``/data/local/lab/power_profile/``.

Defines the file layout and safe I/O helpers exchanged between:
  - Android host-side power daemon (``boot/98-power-daemon.sh``) with direct
    host ``/sys`` access (writer).
  - Chroot tools (``deck/deck_server.py``, ``deck/lab/power_profile/gates.py``)
    that inspect power probe snapshots, active profile status, and battery
    guard state strictly read-only without requiring ``/sys`` mounts inside
    the chroot.

Guardrails:
  - OFFLINE-FIRST: Python 3 standard library only.
  - ZERO-MOCK: Never synthesizes telemetry when artifacts are missing.
  - SYMLINK-SAFE: Uses ``deck.lab.runtime`` bounded/no-follow file readers and
    atomic JSON writers.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple, Union

try:
    from deck.lab.runtime import (
        JSON_LOAD_MISSING,
        JSON_LOAD_OK,
        load_json_with_status,
        read_bounded_regular_file,
        utc_iso,
        write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import (  # type: ignore
        JSON_LOAD_MISSING,
        JSON_LOAD_OK,
        load_json_with_status,
        read_bounded_regular_file,
        utc_iso,
        write_json_atomic,
    )

CONTRACT_SCHEMA_VERSION = 1

MANIFEST_FILENAME = "capability_manifest.json"
PROFILE_STATUS_FILENAME = "profile_status.json"
GUARD_STATE_FILENAME = "guard.state"
GUARD_STATUS_FILENAME = "guard_status.json"
SOAK_REPORT_FILENAME = "latest_soak.json"

VALID_GUARD_STATE_TOKENS: Tuple[str, ...] = ("charging", "paused", "standby", "off")
VALID_EXECUTION_CONTEXTS: Tuple[str, ...] = ("android_host", "chroot")
MAX_GUARD_STATE_BYTES = 4096


def shared_state_paths(state_dir: Union[str, Path]) -> Dict[str, Path]:
    """Return canonical paths for all shared power_profile state artifacts."""
    root = Path(state_dir)
    return {
        "dir": root,
        "manifest": root / MANIFEST_FILENAME,
        "profile_status": root / PROFILE_STATUS_FILENAME,
        "guard_state": root / GUARD_STATE_FILENAME,
        "guard_status": root / GUARD_STATUS_FILENAME,
        "soak_report": root / SOAK_REPORT_FILENAME,
    }


def parse_guard_state_text(raw: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Parse whitespace-delimited ``<state_token> <capacity> <unix_ts>`` text."""
    if not isinstance(raw, str):
        return None, "guard.state content must be a string"
    stripped = raw.strip()
    if not stripped:
        return None, "guard.state is empty"
    parts = stripped.split()
    if len(parts) < 3:
        return (
            None,
            f"guard.state expected 3 fields (<token> <capacity> <unix_ts>), got {len(parts)}",
        )
    token, raw_cap, raw_ts = parts[0], parts[1], parts[2]
    if token not in VALID_GUARD_STATE_TOKENS:
        return (
            None,
            f"guard.state invalid token {token!r} (expected one of {VALID_GUARD_STATE_TOKENS})",
        )
    try:
        capacity_pct = int(raw_cap)
    except ValueError:
        return None, f"guard.state invalid capacity {raw_cap!r}"
    if not (0 <= capacity_pct <= 100):
        return None, f"guard.state capacity out of 0..100 range: {capacity_pct}"
    try:
        unix_ts = int(raw_ts)
    except ValueError:
        return None, f"guard.state invalid unix_ts {raw_ts!r}"
    if unix_ts <= 0:
        return None, f"guard.state unix_ts must be positive, got {unix_ts}"
    return {
        "token": token,
        "capacity_pct": capacity_pct,
        "unix_ts": unix_ts,
    }, None


def read_probe_manifest(
    state_dir: Union[str, Path],
) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    """Safely read ``capability_manifest.json`` from ``state_dir``."""
    path = Path(state_dir) / MANIFEST_FILENAME
    res = load_json_with_status(path)
    return res.status, res.data, res.reason


def read_profile_status(
    state_dir: Union[str, Path],
) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    """Safely read ``profile_status.json`` from ``state_dir``."""
    path = Path(state_dir) / PROFILE_STATUS_FILENAME
    res = load_json_with_status(path)
    return res.status, res.data, res.reason


def read_guard_status(
    state_dir: Union[str, Path],
) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    """Safely read ``guard_status.json`` from ``state_dir``."""
    path = Path(state_dir) / GUARD_STATUS_FILENAME
    res = load_json_with_status(path)
    return res.status, res.data, res.reason


def read_guard_state(
    state_dir: Union[str, Path],
    *,
    guard_state_path: Optional[Union[str, Path]] = None,
) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    """Safely read and parse ``guard.state`` without following symlinks."""
    path = (
        Path(guard_state_path)
        if guard_state_path is not None
        else Path(state_dir) / GUARD_STATE_FILENAME
    )
    raw_bytes, read_err = read_bounded_regular_file(path, max_bytes=MAX_GUARD_STATE_BYTES)
    if read_err is not None:
        if read_err.startswith("MISSING_FILE:"):
            return JSON_LOAD_MISSING, None, read_err
        return "ERROR", None, read_err
    if raw_bytes is None:
        return "ERROR", None, f"failed to read {path}"
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return "ERROR", None, f"invalid UTF-8 in {path}: {exc}"
    parsed, err = parse_guard_state_text(text)
    if err is not None or parsed is None:
        return "ERROR", None, err
    parsed["path"] = str(path)
    return JSON_LOAD_OK, parsed, None


def read_shared_power_state(state_dir: Union[str, Path]) -> Dict[str, Any]:
    """Read all shared power_profile artifacts from ``state_dir`` without touching ``/sys``."""
    m_status, manifest, m_err = read_probe_manifest(state_dir)
    p_status, profile_status, p_err = read_profile_status(state_dir)
    gs_status, guard_state, gs_err = read_guard_state(state_dir)
    gj_status, guard_status, gj_err = read_guard_status(state_dir)
    return {
        "state_dir": str(state_dir),
        "manifest": {"status": m_status, "data": manifest, "error": m_err},
        "profile_status": {"status": p_status, "data": profile_status, "error": p_err},
        "guard_state": {"status": gs_status, "data": guard_state, "error": gs_err},
        "guard_status": {"status": gj_status, "data": guard_status, "error": gj_err},
    }


def write_profile_status(
    state_dir: Union[str, Path],
    *,
    status: str,
    active_profile: Optional[str],
    baseline_restored: bool,
    reason: str,
    execution_context: str = "android_host",
    pid: Optional[int] = None,
    extra: Optional[Mapping[str, Any]] = None,
) -> Path:
    """Atomically write ``profile_status.json`` into ``state_dir``."""
    path = Path(state_dir) / PROFILE_STATUS_FILENAME
    payload: Dict[str, Any] = {
        "schema_version": CONTRACT_SCHEMA_VERSION,
        "utc": utc_iso(),
        "execution_context": execution_context,
        "status": status,
        "active_profile": active_profile,
        "baseline_restored": bool(baseline_restored),
        "reason": reason,
        "pid": os.getpid() if pid is None else int(pid),
    }
    if extra:
        payload.update(extra)
    write_json_atomic(path, payload, prefix=".tmp_power_profile_")
    return path


def write_guard_status(
    state_dir: Union[str, Path],
    *,
    status: str,
    mode: str,
    capacity_pct: Optional[int],
    pmic_control: Optional[str],
    reason: str,
    guard_state_path: Union[str, Path],
    execution_context: str = "android_host",
    pid: Optional[int] = None,
    extra: Optional[Mapping[str, Any]] = None,
) -> Path:
    """Atomically write ``guard_status.json`` into ``state_dir``."""
    path = Path(state_dir) / GUARD_STATUS_FILENAME
    payload: Dict[str, Any] = {
        "schema_version": CONTRACT_SCHEMA_VERSION,
        "utc": utc_iso(),
        "execution_context": execution_context,
        "status": status,
        "mode": mode,
        "capacity_pct": capacity_pct,
        "pmic_control": pmic_control,
        "reason": reason,
        "guard_state_path": str(guard_state_path),
        "pid": os.getpid() if pid is None else int(pid),
    }
    if extra:
        payload.update(extra)
    write_json_atomic(path, payload, prefix=".tmp_power_profile_")
    return path


__all__ = [
    "CONTRACT_SCHEMA_VERSION",
    "GUARD_STATE_FILENAME",
    "GUARD_STATUS_FILENAME",
    "MANIFEST_FILENAME",
    "MAX_GUARD_STATE_BYTES",
    "PROFILE_STATUS_FILENAME",
    "SOAK_REPORT_FILENAME",
    "VALID_EXECUTION_CONTEXTS",
    "VALID_GUARD_STATE_TOKENS",
    "parse_guard_state_text",
    "read_guard_state",
    "read_guard_status",
    "read_probe_manifest",
    "read_profile_status",
    "read_shared_power_state",
    "shared_state_paths",
    "write_guard_status",
    "write_profile_status",
]
