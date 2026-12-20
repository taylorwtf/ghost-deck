#!/usr/bin/env python3
"""Graduation gate evaluator for promoting the power_profile lab package into production.

Evaluates recorded on-device artifacts in ``/data/local/lab/power_profile/``
(or ``DECK_LAB_RUNTIME_ROOT/power_profile/``) against:
- Gate 1: Verified Stage 1 capability manifest (``capability_manifest.json``)
          with ``status == "OK"`` and at least one verified writable control
- Gate 2: Stage 2 profile session log (``profile_session.jsonl``) with clean
          baseline restoration (``error_count == 0``) and real mW or thermal
          telemetry samples
- Gate 3: Soak stability (duration, combined RSS budget, zero OOM events) via
          ``deck.lab.gates.evaluate_soak_gate``
- Gate 4: Production promotion into ``deck/deck_server.py`` and
          ``boot/99-deck.sh`` (BLOCKED until Gates 1–3 PASS)
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gates import (
    DEFAULT_MIN_SOAK_DURATION_SEC,
    DEFAULT_RSS_BUDGET_MB,
    assemble_gate_report,
    evaluate_soak_gate,
    run_gates_cli,
)
from deck.lab.power_profile import (
    DEFAULT_BENCHMARK_LOG_PATH,
    DEFAULT_MANIFEST_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_PROFILE_LOG_PATH,
    DEFAULT_SOAK_REPORT_PATH,
    STATUS_OK,
)
from deck.lab.runtime import load_json_opt, load_jsonl

MIN_SOAK_DURATION_SEC = DEFAULT_MIN_SOAK_DURATION_SEC
RSS_BUDGET_MB = DEFAULT_RSS_BUDGET_MB


def _is_numeric(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def evaluate_gate_1(out_dir: Union[str, Path]) -> Dict[str, Any]:
    """Gate 1: Verified Stage 1 capability manifest with writable controls."""
    manifest_path = Path(out_dir) / Path(DEFAULT_MANIFEST_PATH).name
    manifest = load_json_opt(manifest_path)
    if not manifest:
        return {
            "gate": 1,
            "name": "stage1_capability_manifest",
            "status": "PENDING",
            "reason": f"no capability manifest found at {manifest_path}",
        }

    summary = manifest.get("summary") if isinstance(manifest.get("summary"), dict) else {}
    writable_cpu = int(
        summary.get("writable_cpu_governor_count")
        if summary.get("writable_cpu_governor_count") is not None
        else len(manifest.get("cpufreq", {}).get("writable_governor_paths") or [])
    )
    writable_devfreq = int(
        summary.get("writable_devfreq_control_count")
        if summary.get("writable_devfreq_control_count") is not None
        else len(manifest.get("devfreq", {}).get("writable_controls") or [])
    )
    writable_pmic = int(
        summary.get("writable_pmic_control_count")
        if summary.get("writable_pmic_control_count") is not None
        else len(manifest.get("power_supply", {}).get("writable_pmic_controls") or [])
    )
    total_writable = writable_cpu + writable_devfreq + writable_pmic

    failures: List[str] = []
    if manifest.get("status") != STATUS_OK:
        failures.append(f"manifest status={manifest.get('status')}")
    if total_writable <= 0:
        failures.append("no verified writable cpufreq, devfreq, or PMIC controls")

    metrics = {
        "writable_cpu_governor_count": writable_cpu,
        "writable_devfreq_control_count": writable_devfreq,
        "writable_pmic_control_count": writable_pmic,
    }
    if failures:
        return {
            "gate": 1,
            "name": "stage1_capability_manifest",
            "status": "FAIL",
            "reason": "; ".join(failures),
            **metrics,
        }

    return {
        "gate": 1,
        "name": "stage1_capability_manifest",
        "status": "PASS",
        "reason": (
            f"verified Stage 1 manifest ({writable_cpu} cpu, "
            f"{writable_devfreq} devfreq, {writable_pmic} PMIC writable controls)"
        ),
        **metrics,
    }


def evaluate_gate_2(out_dir: Union[str, Path]) -> Dict[str, Any]:
    """Gate 2: Stage 2 profile baseline restoration and real mW or thermal log presence."""
    out_path = Path(out_dir)
    profile_log_path = out_path / Path(DEFAULT_PROFILE_LOG_PATH).name
    if not profile_log_path.is_file():
        return {
            "gate": 2,
            "name": "stage2_profile_restoration_and_telemetry",
            "status": "PENDING",
            "reason": f"no profile session log found at {profile_log_path}",
        }

    profile_records = load_jsonl(profile_log_path, skip_invalid=True)
    benchmark_log_path = out_path / Path(DEFAULT_BENCHMARK_LOG_PATH).name
    benchmark_records = (
        load_jsonl(benchmark_log_path, skip_invalid=True)
        if benchmark_log_path.is_file()
        else []
    )

    restore_events = [
        rec for rec in profile_records if rec.get("event") == "baseline_restored"
    ]
    clean_restores = [
        rec
        for rec in restore_events
        if int(rec.get("error_count") or 0) == 0
        and int(rec.get("restored_count") or 0) > 0
    ]

    all_telemetry_records = profile_records + benchmark_records
    real_mw_samples = sum(
        1
        for rec in all_telemetry_records
        if _is_numeric(rec.get("mW")) or _is_numeric(rec.get("baseline_mW"))
    )
    real_thermal_samples = sum(
        1
        for rec in all_telemetry_records
        if _is_numeric(rec.get("max_temp_c"))
        or _is_numeric(rec.get("baseline_max_temp_c"))
    )

    failures: List[str] = []
    if not restore_events:
        failures.append("no baseline_restored event recorded in profile_session.jsonl")
    elif not clean_restores:
        failures.append("baseline restoration reported errors or zero restored controls")
    if real_mw_samples == 0 and real_thermal_samples == 0:
        failures.append("no real mW or thermal telemetry samples recorded")

    metrics = {
        "clean_restore_events": len(clean_restores),
        "real_mw_samples": real_mw_samples,
        "real_thermal_samples": real_thermal_samples,
    }
    if failures:
        return {
            "gate": 2,
            "name": "stage2_profile_restoration_and_telemetry",
            "status": "FAIL",
            "reason": "; ".join(failures),
            **metrics,
        }

    return {
        "gate": 2,
        "name": "stage2_profile_restoration_and_telemetry",
        "status": "PASS",
        "reason": (
            f"verified {len(clean_restores)} clean baseline restoration(s) with "
            f"{real_mw_samples} mW and {real_thermal_samples} thermal sample(s)"
        ),
        **metrics,
    }


def evaluate_gate_3(out_dir: Union[str, Path]) -> Dict[str, Any]:
    """Gate 3: Soak duration, RSS budget, and zero OOM events."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=3,
        gate_name="soak_rss_and_oom_stability",
        soak_filename=Path(DEFAULT_SOAK_REPORT_PATH).name,
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=RSS_BUDGET_MB,
        use_nominal_duration=True,
    )


def evaluate_all_gates(
    out_dir: Union[str, Path] = DEFAULT_OUT_DIR,
) -> Dict[str, Any]:
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    g3 = evaluate_gate_3(out_dir)
    return assemble_gate_report(
        out_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; eligible for production promotion into "
            "deck/deck_server.py and boot/99-deck.sh"
        ),
        targets=[
            "deck/deck_server.py:L1055-L1077",
            "boot/99-deck.sh:L482-L562",
        ],
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate power_profile lab graduation gates (Gates 1-4).",
        banner="POWER-PROFILE-LAB GATES",
        default_out_dir=Path(DEFAULT_OUT_DIR),
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
