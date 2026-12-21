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
import json
import math
import os
import sys
from typing import Any, Dict, List, Mapping, Optional

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

from deck.lab.sensor_probe import (
    DEFAULT_JSONL_FILE,
    DEFAULT_LOCK_FILE,
    DEFAULT_STATE_FILE,
    STATUS_LIVE,
)
from deck.lab.sensor_probe.io_utils import is_lock_held
from deck.lab.terminal_layout import (
    render_banner,
    render_kv_section,
    resolve_terminal_width,
)

TARGET_GRAVITY_MPS2 = 9.81
GRAVITY_TOLERANCE_MPS2 = 0.5
CARDINAL_BEARINGS = (0.0, 90.0, 180.0, 270.0)
CARDINAL_TOLERANCE_DEG = 15.0


def angular_distance_deg(a: float, b: float) -> float:
    """Return shortest unsigned angular distance in [0, 180]."""
    diff = abs((a - b + 180.0) % 360.0 - 180.0)
    return diff


def load_jsonl(path: str) -> List[Dict[str, Any]]:
    records: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            records.append(json.loads(line))
    return records


def verify_gravity(
    ticks: List[Dict[str, Any]],
    min_duration_s: float = 30.0,
    target_g: float = TARGET_GRAVITY_MPS2,
    tolerance: float = GRAVITY_TOLERANCE_MPS2,
) -> Dict[str, Any]:
    """Verify consecutive stationary gravity readings stay within 9.81 +/- 0.5 m/s^2."""
    samples: List[tuple[float, float]] = []
    for rec in ticks:
        g = rec.get("gravity_mps2")
        if g is None and isinstance(rec.get("accel"), dict):
            a = rec["accel"]
            g = math.sqrt(a["x"] ** 2 + a["y"] ** 2 + a["z"] ** 2)
        if g is not None and rec.get("ts") is not None:
            samples.append((float(rec["ts"]), float(g)))

    if not samples:
        return {
            "passed": False,
            "reason": "no_gravity_samples",
            "sample_count": 0,
            "max_consecutive_s": 0.0,
        }

    samples.sort(key=lambda item: item[0])
    best_span = 0.0
    run_start: Optional[float] = None
    in_bounds_vals: List[float] = []
    out_of_bounds = 0

    for ts, g in samples:
        if abs(g - target_g) <= tolerance:
            in_bounds_vals.append(g)
            if run_start is None:
                run_start = ts
            span = ts - run_start
            if span > best_span:
                best_span = span
        else:
            out_of_bounds += 1
            run_start = None

    mean_g = (
        sum(in_bounds_vals) / len(in_bounds_vals) if in_bounds_vals else None
    )
    passed = best_span >= min_duration_s and len(in_bounds_vals) > 0
    return {
        "passed": passed,
        "reason": "ok" if passed else "insufficient_consecutive_gravity_window",
        "sample_count": len(samples),
        "in_bounds_count": len(in_bounds_vals),
        "out_of_bounds_count": out_of_bounds,
        "mean_gravity_mps2": round(mean_g, 4) if mean_g is not None else None,
        "max_consecutive_s": round(best_span, 3),
        "required_consecutive_s": min_duration_s,
    }


def verify_heading_sweep(
    ticks: List[Dict[str, Any]],
    cardinal_tolerance_deg: float = CARDINAL_TOLERANCE_DEG,
    max_step_deg: float = 45.0,
) -> Dict[str, Any]:
    """Verify 360-degree heading sweep covers all cardinal bearings smoothly."""
    headings: List[float] = [
        float(rec["heading_deg"])
        for rec in ticks
        if rec.get("heading_deg") is not None
    ]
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
        signed_steps.append(step)
        if abs(step) > max_jump:
            max_jump = abs(step)

    net_sweep = abs(sum(signed_steps))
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
    pressures: List[float] = [
        float(rec["pressure_hpa"])
        for rec in ticks
        if rec.get("pressure_hpa") is not None
    ]
    baro_statuses = {
        rec.get("status", {}).get("baro")
        for rec in ticks
        if isinstance(rec.get("status"), dict) and rec.get("status", {}).get("baro")
    }
    if state and isinstance(state.get("barometer"), dict):
        st = state["barometer"].get("status")
        if st:
            baro_statuses.add(st)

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

    # If pressures were emitted, barometer must NOT claim STANDBY_NO_HARDWARE
    if STATUS_LIVE not in baro_statuses and any(
        s.startswith("STANDBY") for s in baro_statuses
    ):
        return {
            "passed": False,
            "mode": "LIVE",
            "reason": "zero_mock_violation_pressure_emitted_while_standby",
            "statuses": sorted(baro_statuses),
            "sample_count": len(pressures),
            "delta_hpa": round(max(pressures) - min(pressures), 4),
        }

    delta_hpa = max(pressures) - min(pressures)
    passed = delta_hpa >= min_delta_hpa
    return {
        "passed": passed,
        "mode": "LIVE",
        "reason": "ok" if passed else "barometer_delta_below_threshold",
        "statuses": sorted(baro_statuses),
        "sample_count": len(pressures),
        "min_hpa": round(min(pressures), 3),
        "max_hpa": round(max(pressures), 3),
        "delta_hpa": round(delta_hpa, 4),
        "required_delta_hpa": min_delta_hpa,
    }


def verify_shutdown_cleanup(
    state: Optional[Dict[str, Any]] = None,
    lock_file: Optional[str] = None,
) -> Dict[str, Any]:
    """Verify flock is released and any activated sysfs enable nodes now read '0'."""
    lock_released = True
    if lock_file:
        lock_released = not is_lock_held(lock_file)

    enable_checks: List[Dict[str, Any]] = []
    all_disabled = True
    if state and isinstance(state.get("disabled_on_exit"), list):
        for item in state["disabled_on_exit"]:
            ep = item.get("enable_path")
            current_val: Optional[str] = None
            if ep and os.path.exists(ep):
                try:
                    with open(ep, "r", encoding="ascii") as handle:
                        current_val = handle.read().strip()
                except OSError:
                    current_val = None
            is_zero = current_val == "0" if current_val is not None else bool(item.get("disabled"))
            if not is_zero:
                all_disabled = False
            enable_checks.append(
                {
                    "enable_path": ep,
                    "current_value": current_val,
                    "disabled": is_zero,
                }
            )

    passed = lock_released and all_disabled
    return {
        "passed": passed,
        "lock_released": lock_released,
        "enable_nodes_disabled": all_disabled,
        "enable_checks": enable_checks,
    }


def verify_run(
    jsonl_file: str = DEFAULT_JSONL_FILE,
    state_file: Optional[str] = DEFAULT_STATE_FILE,
    lock_file: Optional[str] = DEFAULT_LOCK_FILE,
    min_gravity_duration_s: float = 30.0,
    min_baro_delta_hpa: float = 0.05,
    check_shutdown: bool = True,
) -> Dict[str, Any]:
    records = load_jsonl(jsonl_file)
    ticks = [r for r in records if r.get("type") == "fusion_tick"]
    state: Optional[Dict[str, Any]] = None
    if state_file and os.path.exists(state_file):
        with open(state_file, "r", encoding="utf-8") as handle:
            state = json.load(handle)

    grav = verify_gravity(ticks, min_duration_s=min_gravity_duration_s)
    heading = verify_heading_sweep(ticks)
    baro = verify_barometer(ticks, state=state, min_delta_hpa=min_baro_delta_hpa)
    shutdown = (
        verify_shutdown_cleanup(state=state, lock_file=lock_file)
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


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify Ghost Deck lab 9-DOF + barometer fusion logs."
    )
    parser.add_argument("--jsonl-file", default=DEFAULT_JSONL_FILE)
    parser.add_argument("--state-file", default=DEFAULT_STATE_FILE)
    parser.add_argument("--lock-file", default=DEFAULT_LOCK_FILE)
    parser.add_argument("--min-gravity-duration", type=float, default=30.0)
    parser.add_argument("--min-baro-delta", type=float, default=0.05)
    parser.add_argument("--skip-shutdown-check", action="store_true")
    parser.add_argument("--json", action="store_true")
    return parser


def _format_gravity_check(grav: Mapping[str, Any]) -> str:
    status = "PASS" if grav.get("passed") else "FAIL"
    parts: List[str] = []
    if grav.get("reason"):
        parts.append(str(grav["reason"]))
    samples = grav.get("sample_count")
    if samples is not None:
        in_bounds = grav.get("in_bounds_count")
        if in_bounds is not None:
            parts.append(f"in_bounds={in_bounds}/{samples}")
        else:
            parts.append(f"samples={samples}")
    mean_g = grav.get("mean_gravity_mps2")
    if mean_g is not None:
        parts.append(f"mean={mean_g} m/s^2")
    max_s = grav.get("max_consecutive_s")
    req_s = grav.get("required_consecutive_s")
    if max_s is not None:
        if req_s is not None:
            parts.append(f"span={max_s}s/{req_s}s")
        else:
            parts.append(f"span={max_s}s")
    return f"{status} ({', '.join(parts)})" if parts else status


def _format_heading_check(heading: Mapping[str, Any]) -> str:
    status = "PASS" if heading.get("passed") else "FAIL"
    parts: List[str] = []
    if heading.get("reason"):
        parts.append(str(heading["reason"]))
    samples = heading.get("sample_count")
    if samples is not None:
        parts.append(f"samples={samples}")
    if heading.get("net_sweep_deg") is not None:
        parts.append(f"sweep={heading['net_sweep_deg']} deg")
    if heading.get("max_step_deg") is not None:
        parts.append(f"max_step={heading['max_step_deg']} deg")
    cardinals = heading.get("cardinal_min_error_deg")
    if isinstance(cardinals, Mapping) and cardinals:
        card_str = " ".join(f"{k}:{v}" for k, v in cardinals.items())
        parts.append(f"cardinals={card_str}")
    return f"{status} ({', '.join(parts)})" if parts else status


def _format_barometer_check(baro: Mapping[str, Any]) -> str:
    status = "PASS" if baro.get("passed") else "FAIL"
    parts: List[str] = []
    if baro.get("mode"):
        parts.append(f"mode={baro['mode']}")
    if baro.get("reason"):
        parts.append(str(baro["reason"]))
    if baro.get("sample_count") is not None:
        parts.append(f"samples={baro['sample_count']}")
    if baro.get("delta_hpa") is not None:
        req = baro.get("required_delta_hpa")
        if req is not None:
            parts.append(f"delta={baro['delta_hpa']}/{req} hPa")
        else:
            parts.append(f"delta={baro['delta_hpa']} hPa")
    statuses = baro.get("statuses")
    if isinstance(statuses, list) and statuses:
        parts.append(f"statuses={','.join(str(s) for s in statuses)}")
    return f"{status} ({', '.join(parts)})" if parts else status


def _format_shutdown_check(shutdown: Mapping[str, Any]) -> str:
    status = "PASS" if shutdown.get("passed") else "FAIL"
    if shutdown.get("skipped"):
        return f"{status} (skipped)"
    parts: List[str] = []
    if "lock_released" in shutdown:
        parts.append(f"lock_released={shutdown['lock_released']}")
    if "enable_nodes_disabled" in shutdown:
        parts.append(f"nodes_disabled={shutdown['enable_nodes_disabled']}")
    checks = shutdown.get("enable_checks")
    if isinstance(checks, list) and checks:
        disabled_n = sum(1 for item in checks if isinstance(item, Mapping) and item.get("disabled"))
        parts.append(f"nodes={disabled_n}/{len(checks)}")
    return f"{status} ({', '.join(parts)})" if parts else status


def format_verification_report(
    report: Mapping[str, Any],
    width: Optional[int] = None,
) -> str:
    """Format a 9-DOF & barometer verification report without raw dict dumps."""
    w = resolve_terminal_width(width)
    status = "PASS" if report.get("passed") else "FAIL"
    lines: List[str] = []
    lines.extend(
        render_banner(
            f"Lab 9-DOF & Barometer Verification: {status}",
            width=w,
            compact_title=f"9-DOF & Baro Verify: {status}",
        )
    )
    kv_items = [
        ("Ticks analyzed", report.get("tick_count", 0)),
        ("Gravity check", _format_gravity_check(report.get("gravity") or {})),
        ("Heading sweep", _format_heading_check(report.get("heading_sweep") or {})),
        ("Barometer", _format_barometer_check(report.get("barometer") or {})),
        ("Shutdown clean", _format_shutdown_check(report.get("shutdown_cleanup") or {})),
    ]
    lines.extend(render_kv_section(kv_items, width=w, label_width=14))
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = verify_run(
        jsonl_file=args.jsonl_file,
        state_file=args.state_file,
        lock_file=args.lock_file,
        min_gravity_duration_s=args.min_gravity_duration,
        min_baro_delta_hpa=args.min_baro_delta,
        check_shutdown=not args.skip_shutdown_check,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_verification_report(report))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
