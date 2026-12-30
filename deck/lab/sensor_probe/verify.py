#!/usr/bin/env python3
"""Real-signal verification script for the lab 9-DOF + barometer probe.

Validates recorded /data/local/lab/sensor_fusion.jsonl and
/data/local/lab/sensor_state.json against acceptance criteria:
  1. Stationary accelerometer gravity magnitude within 9.81 +/- 0.5 m/s^2
     across the required consecutive duration (default 30 s).
  2. 360-degree tilt-compensated compass heading sweep covering all four
     cardinal bearings (0, 90, 180, 270 deg) within +/- 15 deg with smooth
     progression.
  3. Barometer elevation delta when LIVE, OR explicit STANDBY_* status with
     pressure_hpa == None (ZERO-MOCK verification).
  4. Clean shutdown verification: flock released and activated enable nodes
     disabled ('0').
"""
from __future__ import annotations

import argparse
import errno
import json
import math
import os
import stat
import sys
from typing import Any, Dict, List, Optional, Union

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

from deck.lab.sensor_probe import (
    DEFAULT_JSONL_FILE,
    DEFAULT_LOCK_FILE,
    DEFAULT_STATE_FILE,
    STATUS_LIVE,
    STATUS_STOPPED,
)
from deck.lab.sensor_probe.io_utils import is_lock_held

try:
    from deck.lab.validation import (
        argparse_non_negative_float,
        argparse_positive_float,
        parse_finite_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from validation import (  # type: ignore
        argparse_non_negative_float,
        argparse_positive_float,
        parse_finite_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )

try:
    from deck.lab.runtime import (
        DEFAULT_MAX_JSON_READ_BYTES,
        DEFAULT_MAX_JSONL_READ_BYTES,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import (  # type: ignore
        DEFAULT_MAX_JSON_READ_BYTES,
        DEFAULT_MAX_JSONL_READ_BYTES,
    )

DEFAULT_MAX_ENABLE_NODE_READ_BYTES = 4096

TARGET_GRAVITY_MPS2 = 9.81
GRAVITY_TOLERANCE_MPS2 = 0.5
DEFAULT_MAX_GRAVITY_GAP_S = 2.0
CARDINAL_BEARINGS = (0.0, 90.0, 180.0, 270.0)
CARDINAL_TOLERANCE_DEG = 15.0


def angular_distance_deg(a: float, b: float) -> float:
    """Return shortest unsigned angular distance in [0, 180]."""
    diff = abs((a - b + 180.0) % 360.0 - 180.0)
    return diff


def _read_regular_file_bytes(
    path: Union[str, os.PathLike[str]],
    *,
    max_bytes: int,
) -> bytes:
    """Read a regular file without following leaf symlinks or blocking on special files.

    Raises ``OSError`` on symlinks, non-regular files, or I/O errors, and
    ``ValueError`` when the file exceeds ``max_bytes`` (or ``max_bytes < 0``).
    """
    if max_bytes < 0:
        raise ValueError(f"max_bytes must be non-negative, got {max_bytes}")

    path_str = os.fspath(path)
    pre_st = os.lstat(path_str)
    if stat.S_ISLNK(pre_st.st_mode):
        raise OSError(errno.ELOOP, f"Refusing to follow symlink: {path_str}", path_str)
    if not stat.S_ISREG(pre_st.st_mode):
        err_no = errno.EISDIR if stat.S_ISDIR(pre_st.st_mode) else errno.EINVAL
        raise OSError(
            err_no, f"Refusing to read non-regular file: {path_str}", path_str
        )

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK

    fd = os.open(path_str, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            err_no = errno.EISDIR if stat.S_ISDIR(st.st_mode) else errno.EINVAL
            raise OSError(
                err_no, f"Refusing to read non-regular file: {path_str}", path_str
            )
        if st.st_size > max_bytes:
            raise ValueError(
                f"File exceeds maximum allowed size of {max_bytes} bytes: "
                f"{path_str} ({st.st_size} bytes)"
            )
        chunks: List[bytes] = []
        total = 0
        while True:
            remaining = max_bytes - total
            chunk = os.read(fd, min(65536, remaining + 1))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"File exceeds maximum allowed size of {max_bytes} bytes: "
                    f"{path_str}"
                )
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def load_jsonl(
    path: Union[str, os.PathLike[str]],
    *,
    max_bytes: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Load dict records from rotated ``.N`` backups (oldest-first) and the active JSONL file."""
    budget = DEFAULT_MAX_JSONL_READ_BYTES if max_bytes is None else max_bytes
    if budget < 0:
        raise ValueError(f"max_bytes must be non-negative, got {budget}")

    base_path = os.fspath(path)
    parent_dir = os.path.dirname(base_path)
    base_name = os.path.basename(base_path)
    backups: List[tuple[int, str]] = []

    if base_name:
        scan_dir = parent_dir or "."
        prefix = f"{base_name}."
        try:
            entries = os.listdir(scan_dir)
        except OSError:
            entries = []
        for entry in entries:
            if not entry.startswith(prefix):
                continue
            suffix = entry[len(prefix) :]
            if not (suffix.isascii() and suffix.isdigit()):
                continue
            candidate = os.path.join(parent_dir, entry) if parent_dir else entry
            try:
                cand_st = os.lstat(candidate)
            except OSError:
                continue
            if stat.S_ISREG(cand_st.st_mode):
                backups.append((int(suffix), candidate))

    # Oldest rotated backup first (highest numeric suffix), active file last.
    ordered_paths = [p for _, p in sorted(backups, reverse=True)]
    try:
        base_st = os.lstat(base_path)
    except FileNotFoundError:
        base_st = None
    if base_st is not None:
        if stat.S_ISLNK(base_st.st_mode):
            raise OSError(
                errno.ELOOP, f"Refusing to follow symlink: {base_path}", base_path
            )
        if not stat.S_ISREG(base_st.st_mode):
            err_no = errno.EISDIR if stat.S_ISDIR(base_st.st_mode) else errno.EINVAL
            raise OSError(
                err_no, f"Refusing to read non-regular file: {base_path}", base_path
            )
        ordered_paths.append(base_path)

    if not ordered_paths:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), base_path)

    remaining_budget = budget
    records: List[Dict[str, Any]] = []
    for seg_path in ordered_paths:
        raw = _read_regular_file_bytes(seg_path, max_bytes=remaining_budget)
        remaining_budget -= len(raw)
        decoded = (
            raw.decode("utf-8", errors="replace")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
        )
        for line in decoded.split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict):
                records.append(rec)
    return records


def verify_gravity(
    ticks: List[Dict[str, Any]],
    min_duration_s: float = 30.0,
    target_g: float = TARGET_GRAVITY_MPS2,
    tolerance: float = GRAVITY_TOLERANCE_MPS2,
    max_gap_s: float = DEFAULT_MAX_GRAVITY_GAP_S,
    min_samples: Optional[int] = None,
) -> Dict[str, Any]:
    """Verify consecutive stationary gravity readings stay within 9.81 +/- 0.5 m/s^2."""
    min_duration_s = require_non_negative_float(min_duration_s, "min_duration_s")
    target_g = require_positive_float(target_g, "target_g")
    tolerance = require_non_negative_float(tolerance, "tolerance")
    max_gap_s = require_non_negative_float(max_gap_s, "max_gap_s")

    if min_samples is not None:
        required_min_samples = require_int(min_samples, "min_samples", min_value=1)
    elif min_duration_s > 0:
        if math.isfinite(max_gap_s) and max_gap_s > 0:
            required_min_samples = max(2, math.ceil(min_duration_s / max_gap_s) + 1)
        else:
            required_min_samples = 2
    else:
        required_min_samples = 1

    timeline: List[tuple[float, Optional[float]]] = []
    gravity_sample_count = 0
    for rec in ticks:
        if not isinstance(rec, dict):
            continue
        raw_ts = rec.get("ts")
        if raw_ts is None or isinstance(raw_ts, bool):
            continue
        try:
            ts = float(raw_ts)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(ts):
            continue

        g: Optional[float] = None
        raw_g = rec.get("gravity_mps2")
        if raw_g is not None and not isinstance(raw_g, bool):
            try:
                cand = float(raw_g)
                if math.isfinite(cand):
                    g = cand
            except (TypeError, ValueError):
                g = None
        elif raw_g is None and isinstance(rec.get("accel"), dict):
            a = rec["accel"]
            ax = parse_finite_float(a.get("x"), allow_str=True)
            ay = parse_finite_float(a.get("y"), allow_str=True)
            az = parse_finite_float(a.get("z"), allow_str=True)
            if ax is not None and ay is not None and az is not None:
                cand = math.hypot(ax, ay, az)
                if math.isfinite(cand):
                    g = cand

        if g is not None:
            gravity_sample_count += 1
        timeline.append((ts, g))

    if gravity_sample_count == 0:
        return {
            "passed": False,
            "reason": "no_gravity_samples",
            "sample_count": 0,
            "max_consecutive_s": 0.0,
            "required_consecutive_s": min_duration_s,
            "max_gap_s": max_gap_s,
            "observed_max_gap_s": 0.0,
            "gap_breaks": 0,
            "best_window_samples": 0,
            "required_min_samples": required_min_samples,
        }

    timeline.sort(key=lambda item: item[0])
    best_qualifies = False
    best_span = 0.0
    best_window_samples = 0
    run_start: Optional[float] = None
    run_samples = 0
    prev_ts: Optional[float] = None
    observed_max_gap_s = 0.0
    gap_breaks = 0
    in_bounds_vals: List[float] = []
    out_of_bounds = 0

    for ts, g in timeline:
        gap_exceeded = False
        if prev_ts is not None:
            dt = ts - prev_ts
            if dt > observed_max_gap_s:
                observed_max_gap_s = dt
            if math.isnan(max_gap_s) or dt > max_gap_s:
                gap_exceeded = True
                gap_breaks += 1
        prev_ts = ts

        if g is None:
            run_start = None
            run_samples = 0
            continue

        if abs(g - target_g) <= tolerance:
            in_bounds_vals.append(g)
            if run_start is None or gap_exceeded:
                run_start = ts
                run_samples = 1
            else:
                run_samples += 1
            span = ts - run_start
            qualifies = span >= min_duration_s and run_samples >= required_min_samples
            if (qualifies, span, run_samples) > (
                best_qualifies,
                best_span,
                best_window_samples,
            ):
                best_qualifies = qualifies
                best_span = span
                best_window_samples = run_samples
        else:
            out_of_bounds += 1
            run_start = None
            run_samples = 0

    mean_g = (
        sum(in_bounds_vals) / len(in_bounds_vals) if in_bounds_vals else None
    )
    passed = (
        best_span >= min_duration_s
        and best_window_samples >= required_min_samples
        and len(in_bounds_vals) > 0
    )
    return {
        "passed": passed,
        "reason": "ok" if passed else "insufficient_consecutive_gravity_window",
        "sample_count": gravity_sample_count,
        "in_bounds_count": len(in_bounds_vals),
        "out_of_bounds_count": out_of_bounds,
        "mean_gravity_mps2": round(mean_g, 4) if mean_g is not None else None,
        "max_consecutive_s": round(best_span, 3),
        "required_consecutive_s": min_duration_s,
        "max_gap_s": max_gap_s,
        "observed_max_gap_s": round(observed_max_gap_s, 3),
        "gap_breaks": gap_breaks,
        "best_window_samples": best_window_samples,
        "required_min_samples": required_min_samples,
    }


def verify_heading_sweep(
    ticks: List[Dict[str, Any]],
    cardinal_tolerance_deg: float = CARDINAL_TOLERANCE_DEG,
    max_step_deg: float = 45.0,
) -> Dict[str, Any]:
    """Verify 360-degree heading sweep covers all cardinal bearings smoothly."""
    cardinal_tolerance_deg = require_non_negative_float(
        cardinal_tolerance_deg, "cardinal_tolerance_deg"
    )
    max_step_deg = require_positive_float(max_step_deg, "max_step_deg")
    headings: List[float] = []
    invalid_sample_count = 0
    for rec in ticks:
        if not isinstance(rec, dict):
            continue
        raw_heading = rec.get("heading_deg")
        if raw_heading is None:
            continue
        parsed = parse_finite_float(raw_heading, allow_str=True)
        if parsed is None:
            invalid_sample_count += 1
        else:
            headings.append(parsed)

    if invalid_sample_count > 0:
        return {
            "passed": False,
            "reason": "invalid_heading_sample",
            "sample_count": len(headings),
            "invalid_sample_count": invalid_sample_count,
        }

    if len(headings) < 4:
        return {
            "passed": False,
            "reason": "insufficient_heading_samples",
            "sample_count": len(headings),
        }

    cardinal_errors: Dict[str, float] = {}
    for bearing in CARDINAL_BEARINGS:
        best = min(angular_distance_deg(h, bearing) for h in headings)
        cardinal_errors[str(int(bearing))] = round(best, 3)

    all_cardinals_hit = all(
        err <= cardinal_tolerance_deg for err in cardinal_errors.values()
    )

    # Check smooth progression and net angular sweep
    signed_steps: List[float] = []
    max_jump = 0.0
    for prev, curr in zip(headings, headings[1:]):
        step = (curr - prev + 180.0) % 360.0 - 180.0
        if not math.isfinite(step):
            return {
                "passed": False,
                "reason": "invalid_heading_sample",
                "sample_count": len(headings),
                "invalid_sample_count": invalid_sample_count + 1,
            }
        signed_steps.append(step)
        if abs(step) > max_jump:
            max_jump = abs(step)

    net_sweep = abs(sum(signed_steps))
    if not (math.isfinite(net_sweep) and math.isfinite(max_jump)):
        return {
            "passed": False,
            "reason": "invalid_heading_sample",
            "sample_count": len(headings),
            "invalid_sample_count": invalid_sample_count + 1,
        }
    smooth = max_jump <= max_step_deg
    passed = all_cardinals_hit and smooth and net_sweep >= 300.0
    reason = "ok"
    if not all_cardinals_hit:
        reason = "cardinal_bearings_not_covered"
    elif not smooth:
        reason = "heading_jump_exceeded_threshold"
    elif net_sweep < 300.0:
        reason = "incomplete_360_sweep"

    return {
        "passed": passed,
        "reason": reason,
        "sample_count": len(headings),
        "cardinal_min_error_deg": cardinal_errors,
        "net_sweep_deg": round(net_sweep, 2),
        "max_step_deg": round(max_jump, 2),
    }


def verify_barometer(
    ticks: List[Dict[str, Any]],
    state: Optional[Dict[str, Any]] = None,
    min_delta_hpa: float = 0.05,
) -> Dict[str, Any]:
    """Verify barometer either logs a real elevation delta or reports STANDBY cleanly."""
    min_delta_hpa = require_positive_float(min_delta_hpa, "min_delta_hpa")
    pressures: List[float] = []
    baro_statuses: set[str] = set()
    standby_pressure_violations = 0
    invalid_sample_count = 0

    for rec in ticks:
        if not isinstance(rec, dict):
            continue
        status_obj = rec.get("status")
        baro_status = (
            status_obj.get("baro") if isinstance(status_obj, dict) else None
        )
        if isinstance(baro_status, str) and baro_status:
            baro_statuses.add(baro_status)

        raw_pressure = rec.get("pressure_hpa")
        if raw_pressure is not None:
            if isinstance(baro_status, str) and baro_status.startswith("STANDBY"):
                standby_pressure_violations += 1
            parsed = parse_finite_float(raw_pressure, allow_str=True)
            if parsed is None or parsed <= 0.0:
                invalid_sample_count += 1
            else:
                pressures.append(parsed)

    if isinstance(state, dict) and isinstance(state.get("barometer"), dict):
        st = state["barometer"].get("status")
        if isinstance(st, str) and st:
            baro_statuses.add(st)

    has_pressure_emission = bool(pressures) or invalid_sample_count > 0

    # Per-tick ZERO-MOCK check: fail whenever any STANDBY tick emits a pressure value,
    # or when pressures are emitted while only STANDBY status is reported.
    if standby_pressure_violations > 0 or (
        has_pressure_emission
        and STATUS_LIVE not in baro_statuses
        and any(s.startswith("STANDBY") for s in baro_statuses)
    ):
        raw_delta = (max(pressures) - min(pressures)) if pressures else None
        delta_hpa = (
            round(raw_delta, 4)
            if raw_delta is not None and math.isfinite(raw_delta)
            else None
        )
        return {
            "passed": False,
            "mode": "LIVE",
            "reason": "zero_mock_violation_pressure_emitted_while_standby",
            "statuses": sorted(baro_statuses),
            "sample_count": len(pressures),
            "standby_pressure_violations": standby_pressure_violations,
            "delta_hpa": delta_hpa,
        }

    if invalid_sample_count > 0:
        return {
            "passed": False,
            "mode": "LIVE",
            "reason": "invalid_pressure_sample",
            "statuses": sorted(baro_statuses),
            "sample_count": len(pressures),
            "invalid_sample_count": invalid_sample_count,
            "delta_hpa": None,
        }

    if not pressures:
        standby_ok = bool(baro_statuses) and all(
            s.startswith("STANDBY") for s in baro_statuses
        )
        return {
            "passed": standby_ok,
            "mode": "STANDBY",
            "reason": "standby_zero_mock_verified"
            if standby_ok
            else "missing_standby_status",
            "statuses": sorted(baro_statuses),
            "sample_count": 0,
            "delta_hpa": None,
        }

    min_hpa = min(pressures)
    max_hpa = max(pressures)
    delta_hpa = max_hpa - min_hpa
    if not math.isfinite(delta_hpa):
        return {
            "passed": False,
            "mode": "LIVE",
            "reason": "invalid_pressure_sample",
            "statuses": sorted(baro_statuses),
            "sample_count": len(pressures),
            "invalid_sample_count": invalid_sample_count,
            "delta_hpa": None,
        }

    passed = delta_hpa >= min_delta_hpa
    return {
        "passed": passed,
        "mode": "LIVE",
        "reason": "ok" if passed else "barometer_delta_below_threshold",
        "statuses": sorted(baro_statuses),
        "sample_count": len(pressures),
        "min_hpa": round(min_hpa, 3),
        "max_hpa": round(max_hpa, 3),
        "delta_hpa": round(delta_hpa, 4),
        "required_delta_hpa": min_delta_hpa,
    }


def _read_enable_node(enable_path: str) -> Optional[str]:
    """Read a sysfs enable node value, returning None if unreadable."""
    try:
        raw = _read_regular_file_bytes(
            enable_path, max_bytes=DEFAULT_MAX_ENABLE_NODE_READ_BYTES
        )
        return raw.decode("ascii").strip()
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def verify_shutdown_cleanup(
    state: Optional[Dict[str, Any]] = None,
    lock_file: Optional[str] = None,
    state_error: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify flock is released, clean STOPPED state is recorded, and enable nodes read '0'."""
    lock_released = True
    if lock_file:
        lock_released = not is_lock_held(lock_file)

    state_present = isinstance(state, dict) and state_error is None
    daemon_status = state.get("daemon_status") if state_present else None
    disabled_on_exit = state.get("disabled_on_exit") if state_present else None
    clean_exit_recorded = (
        state_present
        and daemon_status == STATUS_STOPPED
        and isinstance(disabled_on_exit, list)
    )

    enable_checks: List[Dict[str, Any]] = []
    seen_paths: set[str] = set()
    all_disabled = True

    if isinstance(disabled_on_exit, list):
        for item in disabled_on_exit:
            if not isinstance(item, dict):
                all_disabled = False
                enable_checks.append(
                    {
                        "enable_path": None,
                        "current_value": None,
                        "disabled": False,
                    }
                )
                continue
            ep = item.get("enable_path")
            if isinstance(ep, str) and ep:
                if ep in seen_paths:
                    continue
                seen_paths.add(ep)
            path_exists = bool(isinstance(ep, str) and ep and os.path.lexists(ep))
            current_val = _read_enable_node(ep) if path_exists else None
            is_zero = (
                current_val == "0"
                if path_exists
                else (item.get("disabled") is True)
            )
            if not is_zero:
                all_disabled = False
            enable_checks.append(
                {
                    "enable_path": ep,
                    "current_value": current_val,
                    "disabled": is_zero,
                }
            )

    stats = state.get("stats") if state_present else None
    active_nodes = stats.get("active_enable_nodes") if isinstance(stats, dict) else None
    if isinstance(active_nodes, list):
        for ep in active_nodes:
            if not isinstance(ep, str) or not ep:
                all_disabled = False
                enable_checks.append(
                    {
                        "enable_path": ep,
                        "current_value": None,
                        "disabled": False,
                    }
                )
                continue
            if ep in seen_paths:
                continue
            seen_paths.add(ep)
            current_val = _read_enable_node(ep) if os.path.lexists(ep) else None
            is_zero = current_val == "0"
            if not is_zero:
                all_disabled = False
            enable_checks.append(
                {
                    "enable_path": ep,
                    "current_value": current_val,
                    "disabled": is_zero,
                }
            )

    passed = (
        lock_released
        and state_error is None
        and clean_exit_recorded
        and all_disabled
    )
    reason = "ok"
    if not lock_released:
        reason = "lock_still_held"
    elif state_error is not None:
        reason = "corrupt_state_file"
    elif not state_present:
        reason = "missing_state"
    elif daemon_status != STATUS_STOPPED:
        reason = "daemon_not_stopped"
    elif not isinstance(disabled_on_exit, list):
        reason = "missing_disabled_on_exit"
    elif not all_disabled:
        reason = "enable_nodes_still_active"

    result: Dict[str, Any] = {
        "passed": passed,
        "reason": reason,
        "lock_released": lock_released,
        "state_present": state_present,
        "daemon_status": daemon_status,
        "clean_exit_recorded": clean_exit_recorded,
        "enable_nodes_disabled": all_disabled,
        "enable_checks": enable_checks,
    }
    if state_error is not None:
        result["state_error"] = state_error
    return result


def verify_run(
    jsonl_file: str = DEFAULT_JSONL_FILE,
    state_file: Optional[str] = DEFAULT_STATE_FILE,
    lock_file: Optional[str] = DEFAULT_LOCK_FILE,
    min_gravity_duration_s: float = 30.0,
    min_baro_delta_hpa: float = 0.05,
    check_shutdown: bool = True,
    max_gravity_gap_s: float = DEFAULT_MAX_GRAVITY_GAP_S,
    min_gravity_samples: Optional[int] = None,
) -> Dict[str, Any]:
    records = load_jsonl(jsonl_file)
    ticks = [r for r in records if r.get("type") == "fusion_tick"]
    state: Optional[Dict[str, Any]] = None
    state_error: Optional[str] = None
    if state_file and os.path.lexists(state_file):
        try:
            raw_state = _read_regular_file_bytes(
                state_file, max_bytes=DEFAULT_MAX_JSON_READ_BYTES
            )
            loaded_state = json.loads(raw_state.decode("utf-8"))
        except (OSError, ValueError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            state_error = f"{type(exc).__name__}: {exc}"
        else:
            if isinstance(loaded_state, dict):
                state = loaded_state
            else:
                state_error = (
                    f"Expected JSON object in state file, got {type(loaded_state).__name__}"
                )

    grav = verify_gravity(
        ticks,
        min_duration_s=min_gravity_duration_s,
        max_gap_s=max_gravity_gap_s,
        min_samples=min_gravity_samples,
    )
    heading = verify_heading_sweep(ticks)
    baro = verify_barometer(ticks, state=state, min_delta_hpa=min_baro_delta_hpa)
    shutdown = (
        verify_shutdown_cleanup(
            state=state,
            lock_file=lock_file,
            state_error=state_error,
        )
        if check_shutdown
        else {"passed": True, "skipped": True}
    )

    overall = (
        grav["passed"]
        and heading["passed"]
        and baro["passed"]
        and shutdown["passed"]
    )
    return {
        "passed": overall,
        "tick_count": len(ticks),
        "gravity": grav,
        "heading_sweep": heading,
        "barometer": baro,
        "shutdown_cleanup": shutdown,
    }


def _argparse_positive_int(raw: str) -> int:
    """argparse ``type=`` converter accepting only integers >= 1."""
    try:
        return require_int(raw, "value", min_value=1)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify Ghost Deck lab 9-DOF + barometer fusion logs."
    )
    parser.add_argument("--jsonl-file", default=DEFAULT_JSONL_FILE)
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    parser.add_argument("--lock-file", default=DEFAULT_LOCK_FILE)
    parser.add_argument(
        "--min-gravity-duration",
        type=argparse_non_negative_float,
        default=30.0,
    )
    parser.add_argument(
        "--max-gravity-gap",
        type=argparse_non_negative_float,
        default=DEFAULT_MAX_GRAVITY_GAP_S,
    )
    parser.add_argument(
        "--min-gravity-samples",
        type=_argparse_positive_int,
        default=None,
    )
    parser.add_argument(
        "--min-baro-delta",
        type=argparse_positive_float,
        default=0.05,
    )
    parser.add_argument("--skip-shutdown-check", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = verify_run(
        jsonl_file=args.jsonl_file,
        state_file=args.state_file,
        lock_file=args.lock_file,
        min_gravity_duration_s=args.min_gravity_duration,
        min_baro_delta_hpa=args.min_baro_delta,
        check_shutdown=not args.skip_shutdown_check,
        max_gravity_gap_s=args.max_gravity_gap,
        min_gravity_samples=args.min_gravity_samples,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    else:
        status = "PASS" if report["passed"] else "FAIL"
        print(f"=== Lab 9-DOF & Barometer Verification: {status} ===")
        print(f"Ticks analyzed : {report['tick_count']}")
        print(f"Gravity check  : {'PASS' if report['gravity']['passed'] else 'FAIL'} ({report['gravity']})")
        print(f"Heading sweep  : {'PASS' if report['heading_sweep']['passed'] else 'FAIL'} ({report['heading_sweep']})")
        print(f"Barometer      : {'PASS' if report['barometer']['passed'] else 'FAIL'} ({report['barometer']})")
        print(f"Shutdown clean : {'PASS' if report['shutdown_cleanup']['passed'] else 'FAIL'} ({report['shutdown_cleanup']})")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
