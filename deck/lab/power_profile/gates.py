#!/usr/bin/env python3
"""Graduation gate evaluator for promoting ``deck/lab/power_profile`` into production.

Reuses ``deck/lab/gates.py`` to evaluate Gates 1–4 against recorded on-device
artifacts in ``lab_runtime_dir("power_profile")``:

- Gate 1: Stage 1 capability manifest reports ``status == "OK"`` and
          ``baseline_benchmark.jsonl`` contains real ``mW`` and thermal samples.
- Gate 2: Stage 2 ``profile_session.jsonl`` verifies clean baseline restoration
          and ``battery_guard.jsonl`` records thermal and USB telemetry checks
          with zero write errors.
- Gate 3: Soak report (``latest_soak.json``) passes minimum soak duration,
          combined RSS budget (< 350 MB), and zero OOM events.
- Gate 4: Production promotion into ``deck/deck_server.py`` and
          ``boot/99-deck.sh`` (``BLOCKED`` until Gates 1–3 all ``PASS``).

Guardrails:
- OFFLINE-FIRST: Python 3 standard library only; zero network calls.
- ZERO-MOCK: Missing artifacts report ``PENDING``; corrupt or incomplete
  artifacts report ``FAIL``.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gates import (
    DEFAULT_MIN_SOAK_DURATION_SEC,
    as_finite_number,
    as_non_negative_int,
    assemble_gate_report,
    evaluate_soak_gate,
    run_gates_cli,
)
from deck.lab.power_profile import (
    MODULE_NAME,
    RSS_BUDGET_MB,
    STATUS_OK,
    lab_runtime_dir,
)
from deck.lab.runtime import (
    JSON_LOAD_MISSING,
    JSON_LOAD_OK,
    load_json_with_status,
    load_jsonl,
)

MIN_SOAK_DURATION_SEC = DEFAULT_MIN_SOAK_DURATION_SEC
MANIFEST_FILENAME = "capability_manifest.json"
BENCHMARK_FILENAME = "baseline_benchmark.jsonl"
PROFILE_LOG_FILENAME = "profile_session.jsonl"
GUARD_LOG_FILENAME = "battery_guard.jsonl"
SOAK_FILENAME = "latest_soak.json"


def _load_jsonl_checked(path: Path) -> Tuple[str, List[Dict[str, Any]], Optional[str]]:
    """Load a regular JSONL file, distinguishing MISSING from invalid/unsafe files."""
    if not os.path.lexists(path):
        return "MISSING", [], None
    try:
        st = os.lstat(path)
    except OSError as exc:
        return "ERROR", [], f"cannot stat {path}: {exc}"
    if stat.S_ISLNK(st.st_mode):
        return "ERROR", [], f"refusing symlink JSONL artifact at {path}"
    if not stat.S_ISREG(st.st_mode):
        return "ERROR", [], f"non-regular JSONL artifact at {path}"
    try:
        records = load_jsonl(path, skip_invalid=False)
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return "ERROR", [], f"invalid JSONL at {path}: {exc}"
    return "OK", records, None


def _has_real_thermal_sample(record: Dict[str, Any]) -> bool:
    """Return True if a benchmark record contains a real finite thermal reading."""
    if as_finite_number(record.get("max_temp_c")) is not None:
        return True
    zones = record.get("thermal_zones")
    if isinstance(zones, list):
        for zone in zones:
            if isinstance(zone, dict) and as_finite_number(zone.get("c")) is not None:
                return True
    return False


def _is_valid_usb_flag(value: Any) -> bool:
    """Return True if value is a recorded 0 or 1 USB power flag."""
    ival = as_non_negative_int(value)
    return ival in (0, 1)


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: capability_manifest.json status=='OK' and real mW + thermal samples."""
    manifest_path = out_dir / MANIFEST_FILENAME
    bench_path = out_dir / BENCHMARK_FILENAME

    manifest_res = load_json_with_status(manifest_path)
    if manifest_res.status == JSON_LOAD_MISSING:
        return {
            "gate": 1,
            "name": "stage1_probe_and_baseline_benchmark",
            "status": "PENDING",
            "reason": f"no capability manifest found at {manifest_path}",
        }
    if manifest_res.status != JSON_LOAD_OK or manifest_res.data is None:
        return {
            "gate": 1,
            "name": "stage1_probe_and_baseline_benchmark",
            "status": "FAIL",
            "reason": manifest_res.reason or f"invalid capability manifest at {manifest_path}",
        }

    bench_status, bench_records, bench_err = _load_jsonl_checked(bench_path)
    if bench_status == "MISSING":
        return {
            "gate": 1,
            "name": "stage1_probe_and_baseline_benchmark",
            "status": "PENDING",
            "reason": f"no baseline benchmark log found at {bench_path}",
        }

    manifest = manifest_res.data
    failures: List[str] = []
    manifest_status = manifest.get("status")
    if manifest_status != STATUS_OK:
        failures.append(
            f"capability_manifest status={manifest_status!r} (expected {STATUS_OK!r})"
        )

    valid_mw_samples = 0
    valid_thermal_samples = 0
    total_samples = 0
    if bench_status != "OK":
        failures.append(bench_err or f"unreadable benchmark log at {bench_path}")
    else:
        for rec in bench_records:
            event = rec.get("event")
            if event is not None and event != "baseline_sample":
                continue
            total_samples += 1
            if as_finite_number(rec.get("mW")) is not None:
                valid_mw_samples += 1
            if _has_real_thermal_sample(rec):
                valid_thermal_samples += 1
        if total_samples == 0:
            failures.append("baseline_benchmark.jsonl contains zero baseline samples")
        if valid_mw_samples == 0:
            failures.append("baseline_benchmark.jsonl contains zero valid mW samples")
        if valid_thermal_samples == 0:
            failures.append(
                "baseline_benchmark.jsonl contains zero valid thermal samples"
            )

    if failures:
        return {
            "gate": 1,
            "name": "stage1_probe_and_baseline_benchmark",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "manifest_status": manifest_status,
            "total_samples": total_samples,
            "valid_mw_samples": valid_mw_samples,
            "valid_thermal_samples": valid_thermal_samples,
        }

    return {
        "gate": 1,
        "name": "stage1_probe_and_baseline_benchmark",
        "status": "PASS",
        "reason": (
            f"capability manifest OK with {valid_mw_samples} mW and "
            f"{valid_thermal_samples} thermal baseline sample(s)"
        ),
        "manifest_status": manifest_status,
        "total_samples": total_samples,
        "valid_mw_samples": valid_mw_samples,
        "valid_thermal_samples": valid_thermal_samples,
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: clean baseline restoration in profile_session.jsonl and thermal+USB guard checks."""
    profile_path = out_dir / PROFILE_LOG_FILENAME
    guard_path = out_dir / GUARD_LOG_FILENAME

    prof_status, prof_records, prof_err = _load_jsonl_checked(profile_path)
    if prof_status == "MISSING":
        return {
            "gate": 2,
            "name": "stage2_profile_restore_and_battery_guard",
            "status": "PENDING",
            "reason": f"no profile session log found at {profile_path}",
        }

    guard_status, guard_records, guard_err = _load_jsonl_checked(guard_path)
    if guard_status == "MISSING":
        return {
            "gate": 2,
            "name": "stage2_profile_restore_and_battery_guard",
            "status": "PENDING",
            "reason": f"no battery guard log found at {guard_path}",
        }

    failures: List[str] = []
    clean_restores = 0
    failed_restores = 0
    if prof_status != "OK":
        failures.append(prof_err or f"unreadable profile session log at {profile_path}")
    else:
        for rec in prof_records:
            if rec.get("event") != "baseline_restored":
                continue
            err_count = as_non_negative_int(rec.get("error_count"))
            if err_count == 0:
                clean_restores += 1
            else:
                failed_restores += 1
        if clean_restores == 0:
            failures.append(
                "profile_session.jsonl has no clean baseline_restored event (error_count == 0)"
            )
        if failed_restores > 0:
            failures.append(
                f"profile_session.jsonl recorded {failed_restores} baseline restoration error(s)"
            )

    guard_ticks = 0
    thermal_checked_ticks = 0
    usb_checked_ticks = 0
    guard_write_errors = 0
    if guard_status != "OK":
        failures.append(guard_err or f"unreadable battery guard log at {guard_path}")
    else:
        for rec in guard_records:
            event = rec.get("event")
            if event in ("pmic_restore_error", "write_error", "pmic_write_error"):
                guard_write_errors += 1
                continue
            if event != "guard_tick":
                continue
            guard_ticks += 1
            if rec.get("guard_state_written") is False or rec.get("guard_state_error"):
                guard_write_errors += 1
            if rec.get("error"):
                guard_write_errors += 1
            if as_finite_number(rec.get("temp_c")) is not None:
                thermal_checked_ticks += 1
            if _is_valid_usb_flag(rec.get("usb_online")) and _is_valid_usb_flag(
                rec.get("usb_present")
            ):
                usb_checked_ticks += 1

        if guard_ticks == 0:
            failures.append("battery_guard.jsonl contains zero guard_tick records")
        if thermal_checked_ticks == 0:
            failures.append(
                "battery_guard.jsonl has zero guard_tick records with valid temp_c"
            )
        if usb_checked_ticks == 0:
            failures.append(
                "battery_guard.jsonl has zero guard_tick records with valid usb_online/usb_present"
            )
        if guard_write_errors > 0:
            failures.append(
                f"battery_guard.jsonl recorded {guard_write_errors} write error(s)"
            )

    if failures:
        return {
            "gate": 2,
            "name": "stage2_profile_restore_and_battery_guard",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "clean_restores": clean_restores,
            "failed_restores": failed_restores,
            "guard_ticks": guard_ticks,
            "thermal_checked_ticks": thermal_checked_ticks,
            "usb_checked_ticks": usb_checked_ticks,
            "guard_write_errors": guard_write_errors,
        }

    return {
        "gate": 2,
        "name": "stage2_profile_restore_and_battery_guard",
        "status": "PASS",
        "reason": (
            f"verified {clean_restores} clean baseline restore(s) and "
            f"{guard_ticks} battery guard tick(s) with thermal ({thermal_checked_ticks}) "
            f"and USB ({usb_checked_ticks}) checks and zero write errors"
        ),
        "clean_restores": clean_restores,
        "failed_restores": failed_restores,
        "guard_ticks": guard_ticks,
        "thermal_checked_ticks": thermal_checked_ticks,
        "usb_checked_ticks": usb_checked_ticks,
        "guard_write_errors": guard_write_errors,
    }


def evaluate_gate_3(out_dir: Path) -> Dict[str, Any]:
    """Gate 3: Soak report meets minimum duration, RSS < 350 MB, and zero OOM events."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=3,
        gate_name="soak_20m_rss_under_350mb",
        soak_filename=SOAK_FILENAME,
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=RSS_BUDGET_MB,
    )


def evaluate_all_gates(out_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Evaluate Gates 1–3 and assemble Gate 4 production promotion readiness."""
    resolved_out_dir = (
        Path(out_dir) if out_dir is not None else lab_runtime_dir(MODULE_NAME)
    )
    g1 = evaluate_gate_1(resolved_out_dir)
    g2 = evaluate_gate_2(resolved_out_dir)
    g3 = evaluate_gate_3(resolved_out_dir)
    return assemble_gate_report(
        resolved_out_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; eligible for production promotion into "
            "deck/deck_server.py and boot/99-deck.sh"
        ),
        targets=[
            "deck/deck_server.py",
            "boot/99-deck.sh",
        ],
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate power_profile lab graduation gates (Gates 1-4).",
        banner="POWER-PROFILE GATES",
        default_out_dir=lab_runtime_dir(MODULE_NAME),
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
