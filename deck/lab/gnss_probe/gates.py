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

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gnss_probe import (
    DEFAULT_EVENTS_PATH,
    DEFAULT_JSONL_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_SOAK_REPORT_PATH,
    RSS_BUDGET_MB,
)
from deck.lab.gnss_probe.verify import (
    MIN_CONSECUTIVE_3D_FIXES,
    load_json_opt,
    load_jsonl,
    verify_consecutive_fixes,
    verify_geojson_projection,
    verify_unplug_replug_recovery,
)

MIN_SOAK_DURATION_SEC = 20 * 60.0  # 1200 seconds


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: >= 10 consecutive 3D fixes + clean unplug-replug recovery."""
    jsonl_path = out_dir / DEFAULT_JSONL_PATH.name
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
    fixes = verify_consecutive_fixes(records, min_consecutive=MIN_CONSECUTIVE_3D_FIXES)
    recovery = verify_unplug_replug_recovery(events)

    failures: List[str] = []
    if not fixes["passed"]:
        failures.append(fixes["reason"])
    if not recovery["passed"]:
        failures.append(recovery["reason"])

    if failures:
        return {
            "gate": 1,
            "name": "real_signal_outdoor_and_recovery",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "max_consecutive_3d_fixes": fixes["max_consecutive_3d_fixes"],
            "recovery_stage": recovery["stage_reached"],
        }

    return {
        "gate": 1,
        "name": "real_signal_outdoor_and_recovery",
        "status": "PASS",
        "reason": (
            f"verified {fixes['max_consecutive_3d_fixes']} consecutive 3D fixes "
            "and clean unplug-replug recovery"
        ),
        "max_consecutive_3d_fixes": fixes["max_consecutive_3d_fixes"],
        "recovery_stage": recovery["stage_reached"],
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: 20-minute soak keeps combined RSS < 350 MB with zero OOM events."""
    soak_path = out_dir / DEFAULT_SOAK_REPORT_PATH.name
    soak = load_json_opt(soak_path)
    if not soak:
        return {
            "gate": 2,
            "name": "soak_20m_rss_under_350mb",
            "status": "PENDING",
            "reason": f"no soak report found at {soak_path}",
        }

    peak = float(soak.get("peak_total_rss_mb") or 0.0)
    oom_events = soak.get("new_oom_events") or []
    duration = max(
        float(soak.get("duration_nominal_sec") or 0.0),
        float(soak.get("elapsed_sec") or 0.0),
    )

    failures: List[str] = []
    if soak.get("status") != "PASS":
        failures.append(f"soak status={soak.get('status')}")
    if duration < MIN_SOAK_DURATION_SEC:
        failures.append(f"soak duration {duration}s < required {MIN_SOAK_DURATION_SEC}s (20 min)")
    if peak >= RSS_BUDGET_MB:
        failures.append(f"peak total RSS {peak} MB >= {RSS_BUDGET_MB} MB budget")
    if oom_events:
        failures.append(f"{len(oom_events)} OOM event(s) detected")

    if failures:
        return {
            "gate": 2,
            "name": "soak_20m_rss_under_350mb",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "peak_total_rss_mb": peak,
            "duration_sec": duration,
        }

    return {
        "gate": 2,
        "name": "soak_20m_rss_under_350mb",
        "status": "PASS",
        "reason": f"soak passed ({duration}s, peak RSS {peak} MB < {RSS_BUDGET_MB} MB, 0 OOM)",
        "peak_total_rss_mb": peak,
        "duration_sec": duration,
    }


def evaluate_gate_3(out_dir: Path) -> Dict[str, Any]:
    """Gate 3: Verified lab rows project into valid GeoJSON Point features."""
    jsonl_path = out_dir / DEFAULT_JSONL_PATH.name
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
    ready = all(g["status"] == "PASS" for g in (g1, g2, g3))
    g4 = {
        "gate": 4,
        "name": "production_promotion",
        "status": "READY" if ready else "BLOCKED",
        "reason": (
            "Gates 1-3 passed; eligible for production promotion into deck/rf_collector.py, "
            "rf.db table gnss, and /api/export/geojson"
            if ready
            else "blocked until Gates 1, 2, and 3 all PASS"
        ),
        "targets": [
            'deck/rf_collector.py:L282 (st["gnss"])',
            "rf.db table gnss(ts,lat,lon,alt,sats,cn0)",
            "deck/deck_server.py:L1310-L1320 (/api/export/geojson)",
        ],
    }
    return {
        "out_dir": str(out_dir),
        "graduation_ready": ready,
        "gates": [g1, g2, g3, g4],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate GNSS lab probe graduation gates (Gates 1-4)."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Lab output directory to inspect.",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    args = parser.parse_args(argv)

    result = evaluate_all_gates(args.out_dir)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"[GNSS-LAB GATES] graduation_ready={result['graduation_ready']}")
        for g in result["gates"]:
            print(f"  Gate {g['gate']} ({g['name']}): {g['status']} — {g['reason']}")
    return 0 if result["graduation_ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
