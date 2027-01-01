#!/usr/bin/env python3
"""Offline real-signal verification script for deck/lab/optical_probe/.

Evaluates recorded Stage B outputs under ``/data/local/lab/optical_probe/``:
1. Lens-covered vs. lit-room luminance delta: verifies ``max_luma - min_luma``
   exceeds the measurable real-signal delta threshold with zero synthetic values.
2. Hand-wave motion energy spike: verifies peak ``motion_energy`` rises clearly
   above the static baseline noise floor.
3. Alert-correlation timestamp alignment: verifies at least one recorded
   ``rf_optical_witness`` links a target ``deck/rf_watchdog.py`` alert rule to
   a live optical witness window within ``--max-align-sec``.
4. Storage cap and lock hygiene: verifies JSONL storage stays strictly within
   the ``RotatingJsonlWriter`` cap and the ``flock`` lockfile is released.
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import stat
import statistics
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

if __package__ in (None, ""):
    sys.path.insert(
        0,
        os.path.dirname(
            os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            )
        ),
    )

from deck.lab.optical_probe import (
    DEFAULT_LOCK_FILE,
    DEFAULT_MAX_JSONL_BYTES,
    DEFAULT_SAMPLES_JSONL,
    DEFAULT_WITNESS_JSONL,
    STATUS_LIVE,
    TARGET_ALERT_RULES,
)
from deck.lab.runtime import (
    DEFAULT_MAX_JSONL_READ_BYTES,
    is_lock_held,
    load_jsonl,
)

DEFAULT_MIN_LUMA_DELTA = 25.0
DEFAULT_MIN_MOTION_DELTA = 5.0
DEFAULT_MIN_MOTION_SNR = 2.5
DEFAULT_MAX_ALIGN_SEC = 15.0


def _parse_finite_float(value: Any) -> Optional[float]:
    """Return ``float(value)`` for finite non-boolean numbers, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        parsed = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _parse_positive_finite_float(value: Any) -> Optional[float]:
    """Return ``float(value)`` for strictly positive finite non-boolean numbers."""
    parsed = _parse_finite_float(value)
    if parsed is None or parsed <= 0.0:
        return None
    return parsed


def _parse_positive_int(value: Any) -> Optional[int]:
    """Return ``value`` for strictly positive non-boolean integers, else ``None``."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value <= 0:
        return None
    return value


def load_jsonl_stream(
    base_path: str,
    *,
    max_bytes: int = DEFAULT_MAX_JSONL_READ_BYTES,
    prefer_newest: bool = False,
) -> List[Dict[str, Any]]:
    """Load records from an active JSONL file and any rotated ``.N`` backups."""
    parsed_max_bytes = _parse_positive_int(max_bytes)
    if parsed_max_bytes is None:
        return []

    backups: List[tuple[int, str]] = []
    for candidate in glob.glob(f"{glob.escape(base_path)}.*"):
        suffix = candidate[len(base_path) + 1 :]
        if suffix.isdigit():
            backups.append((int(suffix), candidate))

    if prefer_newest:
        # Inspect active file first, then newest-to-oldest backups (.1, .2, ..., .N)
        candidate_paths = [base_path] + [p for _, p in sorted(backups)]
    else:
        # Oldest backup first, active file last
        candidate_paths = [p for _, p in sorted(backups, reverse=True)]
        candidate_paths.append(base_path)

    remaining_bytes = parsed_max_bytes
    selected: List[tuple[str, int]] = []
    for path in candidate_paths:
        if remaining_bytes <= 0:
            break
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if st.st_size > remaining_bytes:
            continue
        selected.append((path, st.st_size))
        remaining_bytes = max(0, remaining_bytes - st.st_size)

    if prefer_newest:
        # Load selected segments in chronological order (oldest selected backup first, active file last)
        selected.reverse()

    records: List[Dict[str, Any]] = []
    load_remaining = parsed_max_bytes
    for path, seg_size in selected:
        if load_remaining <= 0:
            break
        segment_records = load_jsonl(
            path,
            skip_invalid=True,
            max_bytes=load_remaining,
        )
        records.extend(segment_records)
        load_remaining = max(0, load_remaining - seg_size)
    return records


def deduplicate_live_samples(
    samples: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Return unique ``STATUS_LIVE`` records deduplicated by ``(backend, ts)``."""
    unique: List[Dict[str, Any]] = []
    seen_keys: set[tuple[Optional[str], float]] = set()
    for rec in samples:
        if not isinstance(rec, dict):
            continue
        if rec.get("status") != STATUS_LIVE:
            continue
        if rec.get("is_duplicate") is True:
            continue
        parsed_ts = _parse_finite_float(rec.get("ts"))
        if parsed_ts is None or parsed_ts < 0.0:
            continue
        backend = rec.get("backend")
        if backend is not None and not isinstance(backend, str):
            continue
        key = (backend, parsed_ts)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        unique.append(rec)
    return unique


def verify_luminance_delta(
    samples: List[Dict[str, Any]],
    *,
    min_delta: float = DEFAULT_MIN_LUMA_DELTA,
) -> Dict[str, Any]:
    """Check lens-covered (dark) vs. lit-room luminance separation."""
    parsed_min_delta = _parse_positive_finite_float(min_delta)
    if parsed_min_delta is None:
        return {
            "passed": False,
            "reason": "invalid_min_delta_threshold",
            "sample_count": 0,
            "min_luma": None,
            "max_luma": None,
            "delta_luma": None,
            "required_min_delta": None,
        }
    live_samples = deduplicate_live_samples(samples)
    lumas: List[float] = []
    for rec in live_samples:
        luma_val = _parse_finite_float(rec.get("mean_luma"))
        if luma_val is not None and 0.0 <= luma_val <= 255.0:
            lumas.append(luma_val)
    if len(lumas) < 2:
        return {
            "passed": False,
            "reason": "insufficient_live_luma_samples",
            "sample_count": len(lumas),
            "min_luma": None,
            "max_luma": None,
            "delta_luma": None,
            "required_min_delta": parsed_min_delta,
        }
    min_l = min(lumas)
    max_l = max(lumas)
    delta = max_l - min_l
    passed = delta >= parsed_min_delta
    return {
        "passed": passed,
        "reason": "ok" if passed else "luminance_delta_below_threshold",
        "sample_count": len(lumas),
        "min_luma": round(min_l, 4),
        "max_luma": round(max_l, 4),
        "delta_luma": round(delta, 4),
        "required_min_delta": parsed_min_delta,
    }


def verify_motion_energy_spike(
    samples: List[Dict[str, Any]],
    *,
    min_delta: float = DEFAULT_MIN_MOTION_DELTA,
    min_snr: float = DEFAULT_MIN_MOTION_SNR,
) -> Dict[str, Any]:
    """Check hand-wave motion energy spike above the static noise floor."""
    parsed_min_delta = _parse_positive_finite_float(min_delta)
    parsed_min_snr = _parse_positive_finite_float(min_snr)
    if parsed_min_delta is None or parsed_min_snr is None:
        return {
            "passed": False,
            "reason": (
                "invalid_min_delta_threshold"
                if parsed_min_delta is None
                else "invalid_min_snr_threshold"
            ),
            "sample_count": 0,
            "static_floor": None,
            "peak_motion_energy": None,
            "spike_delta": None,
            "snr": None,
            "required_min_delta": parsed_min_delta,
            "required_min_snr": parsed_min_snr,
        }
    live_samples = deduplicate_live_samples(samples)
    motions: List[float] = []
    for rec in live_samples:
        motion_val = _parse_finite_float(rec.get("motion_energy"))
        if motion_val is not None and motion_val >= 0.0:
            motions.append(motion_val)
    if len(motions) < 2:
        return {
            "passed": False,
            "reason": "insufficient_motion_samples",
            "sample_count": len(motions),
            "static_floor": None,
            "peak_motion_energy": None,
            "spike_delta": None,
            "snr": None,
        }

    # Estimate static noise floor as the median of the lower half of readings
    sorted_m = sorted(motions)
    lower_half = sorted_m[: max(1, len(sorted_m) // 2)]
    floor = statistics.median(lower_half)
    peak = sorted_m[-1]
    spike_delta = peak - floor
    snr = peak / max(floor, 0.1)
    passed = spike_delta >= parsed_min_delta and snr >= parsed_min_snr
    return {
        "passed": passed,
        "reason": "ok" if passed else "motion_spike_below_threshold",
        "sample_count": len(motions),
        "static_floor": round(floor, 4),
        "peak_motion_energy": round(peak, 4),
        "spike_delta": round(spike_delta, 4),
        "snr": round(snr, 3),
        "required_min_delta": parsed_min_delta,
        "required_min_snr": parsed_min_snr,
    }


def verify_alert_correlation(
    witness_records: List[Dict[str, Any]],
    *,
    max_align_sec: float = DEFAULT_MAX_ALIGN_SEC,
) -> Dict[str, Any]:
    """Check that at least one target RF alert aligns to a live optical window."""
    parsed_max_align = _parse_positive_finite_float(max_align_sec)
    if parsed_max_align is None:
        return {
            "passed": False,
            "reason": "invalid_max_align_sec_threshold",
            "aligned_count": 0,
            "unaligned_count": 0,
            "rules_matched": [],
            "best_abs_delta_s": None,
            "max_align_sec": None,
        }
    target_set = set(TARGET_ALERT_RULES)
    aligned: List[Dict[str, Any]] = []
    unaligned_count = 0

    for rec in witness_records:
        if not isinstance(rec, dict):
            continue
        if rec.get("record_type") != "rf_optical_witness":
            continue
        raw_alert = rec.get("alert")
        alert = raw_alert if isinstance(raw_alert, dict) else {}
        raw_window = rec.get("optical_window")
        window = raw_window if isinstance(raw_window, dict) else {}
        rule = str(alert.get("rule") or "")
        if rule not in target_set:
            continue
        luma_val = _parse_finite_float(window.get("mean_luma"))
        delta_val = _parse_finite_float(window.get("nearest_sample_delta_s"))
        raw_peak_motion = window.get("peak_motion_energy")
        if raw_peak_motion is None:
            peak_motion_val: Optional[float] = None
            peak_motion_ok = True
        else:
            peak_motion_val = _parse_finite_float(raw_peak_motion)
            peak_motion_ok = peak_motion_val is not None and peak_motion_val >= 0.0
        if (
            window.get("correlated") is True
            and window.get("optical_status") == STATUS_LIVE
            and luma_val is not None
            and 0.0 <= luma_val <= 255.0
            and delta_val is not None
            and abs(delta_val) <= parsed_max_align
            and peak_motion_ok
        ):
            aligned.append(
                {
                    "rule": rule,
                    "nearest_sample_delta_s": delta_val,
                    "mean_luma": luma_val,
                    "peak_motion_energy": peak_motion_val,
                }
            )
        else:
            unaligned_count += 1

    passed = len(aligned) >= 1
    best_delta = (
        min(abs(item["nearest_sample_delta_s"]) for item in aligned)
        if aligned
        else None
    )
    return {
        "passed": passed,
        "reason": "ok" if passed else "no_aligned_rf_optical_witness",
        "aligned_count": len(aligned),
        "unaligned_count": unaligned_count,
        "rules_matched": sorted({item["rule"] for item in aligned}),
        "best_abs_delta_s": round(best_delta, 3) if best_delta is not None else None,
        "max_align_sec": parsed_max_align,
    }


def verify_storage_and_lock(
    samples_path: str,
    witness_path: str,
    lock_path: str,
    *,
    max_total_bytes: int = DEFAULT_MAX_JSONL_BYTES,
) -> Dict[str, Any]:
    """Verify aggregate JSONL bytes <= cap and flock lockfile is released."""
    parsed_max_total_bytes = _parse_positive_int(max_total_bytes)
    total_bytes = 0
    for base in (samples_path, witness_path):
        candidates = [base] + glob.glob(f"{glob.escape(base)}.*")
        for p in set(candidates):
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                total_bytes += st.st_size

    lock_held = is_lock_held(lock_path)
    if parsed_max_total_bytes is None:
        return {
            "passed": False,
            "reason": "invalid_max_total_bytes",
            "total_jsonl_bytes": total_bytes,
            "max_total_bytes": None,
            "lock_held": lock_held,
        }
    within_cap = total_bytes <= parsed_max_total_bytes
    passed = within_cap and not lock_held
    reason = "ok"
    if not within_cap:
        reason = "storage_cap_exceeded"
    elif lock_held:
        reason = "lockfile_still_held"
    return {
        "passed": passed,
        "reason": reason,
        "total_jsonl_bytes": total_bytes,
        "max_total_bytes": parsed_max_total_bytes,
        "lock_held": lock_held,
    }


def run_verification(
    *,
    samples_jsonl: str = str(DEFAULT_SAMPLES_JSONL),
    witness_jsonl: str = str(DEFAULT_WITNESS_JSONL),
    lock_file: str = str(DEFAULT_LOCK_FILE),
    min_luma_delta: float = DEFAULT_MIN_LUMA_DELTA,
    min_motion_delta: float = DEFAULT_MIN_MOTION_DELTA,
    min_motion_snr: float = DEFAULT_MIN_MOTION_SNR,
    max_align_sec: float = DEFAULT_MAX_ALIGN_SEC,
    max_total_bytes: int = DEFAULT_MAX_JSONL_BYTES,
) -> Dict[str, Any]:
    parsed_stream_budget = _parse_positive_int(max_total_bytes)
    stream_max_bytes = (
        parsed_stream_budget
        if parsed_stream_budget is not None
        else DEFAULT_MAX_JSONL_READ_BYTES
    )
    samples = load_jsonl_stream(
        samples_jsonl,
        max_bytes=stream_max_bytes,
        prefer_newest=True,
    )
    witness_records = load_jsonl_stream(
        witness_jsonl,
        max_bytes=stream_max_bytes,
        prefer_newest=True,
    )

    luma_res = verify_luminance_delta(samples, min_delta=min_luma_delta)
    motion_res = verify_motion_energy_spike(
        samples, min_delta=min_motion_delta, min_snr=min_motion_snr
    )
    corr_res = verify_alert_correlation(
        witness_records, max_align_sec=max_align_sec
    )
    hygiene_res = verify_storage_and_lock(
        samples_jsonl, witness_jsonl, lock_file, max_total_bytes=max_total_bytes
    )

    all_passed = (
        luma_res["passed"]
        and motion_res["passed"]
        and corr_res["passed"]
        and hygiene_res["passed"]
    )
    return {
        "status": "PASS" if all_passed else "FAIL",
        "passed": all_passed,
        "checks": {
            "luminance_delta": luma_res,
            "motion_energy_spike": motion_res,
            "alert_correlation": corr_res,
            "storage_and_lock": hygiene_res,
        },
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Offline real-signal verifier for deck/lab/optical_probe/."
    )
    parser.add_argument(
        "--samples-jsonl",
        default=str(DEFAULT_SAMPLES_JSONL),
        help=f"Path to optical_samples.jsonl (default: {DEFAULT_SAMPLES_JSONL}).",
    )
    parser.add_argument(
        "--witness-jsonl",
        default=str(DEFAULT_WITNESS_JSONL),
        help=f"Path to optical_witness.jsonl (default: {DEFAULT_WITNESS_JSONL}).",
    )
    parser.add_argument(
        "--lock-file",
        default=str(DEFAULT_LOCK_FILE),
        help=f"Path to optical_probe.lock (default: {DEFAULT_LOCK_FILE}).",
    )
    parser.add_argument(
        "--min-luma-delta",
        type=float,
        default=DEFAULT_MIN_LUMA_DELTA,
        help="Minimum lens-covered vs. lit-room luminance delta (default: 25.0).",
    )
    parser.add_argument(
        "--min-motion-delta",
        type=float,
        default=DEFAULT_MIN_MOTION_DELTA,
        help="Minimum hand-wave motion spike delta above floor (default: 5.0).",
    )
    parser.add_argument(
        "--min-motion-snr",
        type=float,
        default=DEFAULT_MIN_MOTION_SNR,
        help="Minimum peak-to-floor motion SNR ratio (default: 2.5).",
    )
    parser.add_argument(
        "--max-align-sec",
        type=float,
        default=DEFAULT_MAX_ALIGN_SEC,
        help="Maximum alert-to-optical timestamp delta in seconds (default: 15.0).",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_JSONL_BYTES,
        help=f"Maximum aggregate JSONL bytes (default: {DEFAULT_MAX_JSONL_BYTES}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON verification report.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_verification(
        samples_jsonl=args.samples_jsonl,
        witness_jsonl=args.witness_jsonl,
        lock_file=args.lock_file,
        min_luma_delta=args.min_luma_delta,
        min_motion_delta=args.min_motion_delta,
        min_motion_snr=args.min_motion_snr,
        max_align_sec=args.max_align_sec,
        max_total_bytes=args.max_bytes,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    else:
        print(f"=== Optical Probe Real-Signal Verification: {report['status']} ===")
        for name, detail in report["checks"].items():
            mark = "PASS" if detail["passed"] else "FAIL"
            print(f"  [{mark}] {name}: {detail['reason']}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
