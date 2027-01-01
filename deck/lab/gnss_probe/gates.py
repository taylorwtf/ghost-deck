#!/usr/bin/env python3
"""Graduation gate evaluator for promoting the GNSS lab probe into production.

Evaluates recorded on-device artifacts in ``deck/lab/gnss_probe/out/`` against:
- Gate 1: Outdoor real-signal USB-C OTG capture (>= 10 consecutive valid 3D fixes
          with non-null lat/lon/alt, sats >= 4, cn0 > 0) + unplug-replug recovery
          (LIVE_USB_NMEA -> STANDBY_NO_USB_SERIAL -> LIVE_USB_NMEA)
- Gate 2: 20-minute soak keeps combined production + lab RSS < 350 MB with 0 OOM events
- Gate 3: GeoJSON export dry-run from verified lab rows via ``gnss(ts,lat,lon,alt,sats,cn0)``
          emits valid GeoJSON ``Point`` features matching ``/api/export/geojson``
- Gate 4: Production promotion into ``deck/rf_collector.py`` (``st["gnss"]``),
          ``rf.db`` table ``gnss``, and ``/api/export/geojson`` (BLOCKED until Gates 1–3 PASS)
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gates import (
    assemble_gate_report,
    evaluate_soak_gate,
    run_gates_cli,
)
from deck.lab.gnss_probe import (
    DEFAULT_EVENTS_PATH,
    DEFAULT_JSONL_PATH,
    DEFAULT_MODEM_AUDIT_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_SOAK_REPORT_PATH,
    DEFAULT_STATUS_PATH,
    RSS_BUDGET_MB,
)
from deck.lab.gnss_probe.verify import (
    MIN_CONSECUTIVE_3D_FIXES,
    load_jsonl,
    resolve_jsonl_path,
    verify_consecutive_fixes,
    verify_geojson_projection,
    verify_modem_audit_artifact,
    verify_unplug_replug_recovery,
    verify_zero_mock_status,
)
from deck.lab.runtime import load_json_opt

MIN_SOAK_DURATION_SEC = 20 * 60.0  # 1200 seconds


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: >= 10 consecutive 3D fixes, unplug-replug recovery, zero-mock, and read-only audit."""
    jsonl_path = resolve_jsonl_path(out_dir)
    events_path = out_dir / DEFAULT_EVENTS_PATH.name
    if not jsonl_path.is_file():
        return {
            "gate": 1,
            "name": "real_signal_outdoor_and_recovery",
            "status": "PENDING",
            "reason": f"no capture log found at {jsonl_path}",
        }

    records = load_jsonl(jsonl_path)
    events = load_jsonl(events_path)
    status = load_json_opt(out_dir / DEFAULT_STATUS_PATH.name)
    audit = load_json_opt(out_dir / DEFAULT_MODEM_AUDIT_PATH.name)
    fixes = verify_consecutive_fixes(records, min_consecutive=MIN_CONSECUTIVE_3D_FIXES)
    recovery = verify_unplug_replug_recovery(events)
    zero_mock = verify_zero_mock_status(status)
    modem_audit = verify_modem_audit_artifact(audit)

    failures: List[str] = []
    if not fixes["passed"]:
        failures.append(fixes["reason"])
    if not recovery["passed"]:
        failures.append(recovery["reason"])
    if not zero_mock["passed"]:
        failures.append(zero_mock["reason"])
    if not modem_audit["passed"]:
        failures.append(modem_audit["reason"])

    if failures:
        return {
            "gate": 1,
            "name": "real_signal_outdoor_and_recovery",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "max_consecutive_3d_fixes": fixes["max_consecutive_3d_fixes"],
            "recovery_stage": recovery["stage_reached"],
            "zero_mock_passed": zero_mock["passed"],
            "modem_audit_passed": modem_audit["passed"],
        }

    return {
        "gate": 1,
        "name": "real_signal_outdoor_and_recovery",
        "status": "PASS",
        "reason": (
            f"verified {fixes['max_consecutive_3d_fixes']} consecutive 3D fixes, "
            "clean unplug-replug recovery, zero-mock status, and read-only modem audit"
        ),
        "max_consecutive_3d_fixes": fixes["max_consecutive_3d_fixes"],
        "recovery_stage": recovery["stage_reached"],
        "zero_mock_passed": zero_mock["passed"],
        "modem_audit_passed": modem_audit["passed"],
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: 20-minute soak keeps combined RSS < 350 MB with zero OOM events and zero restarts."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=2,
        gate_name="soak_20m_rss_under_350mb",
        soak_filename=DEFAULT_SOAK_REPORT_PATH.name,
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=RSS_BUDGET_MB,
        use_nominal_duration=False,
        require_positive_rss=True,
        max_production_restarts=0,
    )


def evaluate_gate_3(out_dir: Path) -> Dict[str, Any]:
    """Gate 3: Verified lab rows project into valid GeoJSON Point features."""
    jsonl_path = resolve_jsonl_path(out_dir)
    if not jsonl_path.is_file():
        return {
            "gate": 3,
            "name": "geojson_export_dry_run",
            "status": "PENDING",
            "reason": f"no capture log found at {jsonl_path}",
        }

    records = load_jsonl(jsonl_path)
    proj = verify_geojson_projection(records)
    if not proj["passed"]:
        return {
            "gate": 3,
            "name": "geojson_export_dry_run",
            "status": "FAIL",
            "reason": proj["reason"],
            "feature_count": proj.get("feature_count", 0),
        }

    return {
        "gate": 3,
        "name": "geojson_export_dry_run",
        "status": "PASS",
        "reason": proj["reason"],
        "feature_count": proj["feature_count"],
    }


def evaluate_all_gates(out_dir: Path = DEFAULT_OUT_DIR) -> Dict[str, Any]:
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    g3 = evaluate_gate_3(out_dir)
    return assemble_gate_report(
        out_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; eligible for production promotion into deck/rf_collector.py, "
            "rf.db table gnss, and /api/export/geojson"
        ),
        targets=[
            'deck/rf_collector.py:L282 (st["gnss"])',
            "rf.db table gnss(ts,lat,lon,alt,sats,cn0)",
            "deck/deck_server.py:L1310-L1320 (/api/export/geojson)",
        ],
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate GNSS lab probe graduation gates (Gates 1-4).",
        banner="GNSS-LAB GATES",
        default_out_dir=DEFAULT_OUT_DIR,
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
