#!/usr/bin/env python3
"""Graduation gate evaluator for promoting chronometer into production.

Evaluates recorded on-device artifacts under ``deck/lab/chronometer/out/``
against:
- Gate 1: Non-destructive capability probe (``capabilities.json``) verifies
          process capability parsing and at least one usable timekeeping path
          (kernel ``adjtimex``/``clock_adjtime`` + ``CAP_SYS_TIME`` or
          ``/dev/rtc0`` read access).
- Gate 2: Offline source fusion & LAN NTPv4 probe (``status.json`` /
          ``chronometer_lab.jsonl``) verifies a live GNSS or modem QC reference
          with finite offset and zero synthetic rows.
- Gate 3: 20-minute soak keeps combined pipeline RSS < 350 MB with zero OOM
          events (recorded in ``latest_soak.json``).
- Gate 4: Production promotion into ``deck/deck_supervisor.py``,
          ``deck/rf_collector.py``, and ``deck/index.html``
          (BLOCKED until Gates 1-3 all PASS).
"""

from __future__ import annotations

import math
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.chronometer import (
    DEFAULT_CAPABILITIES_PATH,
    DEFAULT_JSONL_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_STATUS_PATH,
    LIVE_STATES,
    STANDBY_STATES,
)
from deck.lab.gates import (
    DEFAULT_MIN_SOAK_DURATION_SEC,
    DEFAULT_RSS_BUDGET_MB,
    assemble_gate_report,
    evaluate_soak_gate,
    run_gates_cli,
)
from deck.lab.runtime import load_json_opt, load_jsonl

MIN_SOAK_DURATION_SEC = DEFAULT_MIN_SOAK_DURATION_SEC
RSS_BUDGET_MB = DEFAULT_RSS_BUDGET_MB


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: Capability probe verified kernel discipline or /dev/rtc0 read path."""
    caps_path = Path(out_dir) / DEFAULT_CAPABILITIES_PATH.name
    caps = load_json_opt(caps_path)
    if not caps:
        return {
            "gate": 1,
            "name": "timekeeping_capability_probe",
            "status": "PENDING",
            "reason": f"no capability report found at {caps_path}",
        }

    proc_caps = caps.get("proc_capabilities") or {}
    rtc = caps.get("rtc") or {}
    can_discipline = bool(caps.get("can_discipline"))
    rtc_read_ok = bool(rtc.get("read_ok"))

    failures: List[str] = []
    if not proc_caps.get("ok"):
        failures.append(
            f"/proc/self/status parse failed ({proc_caps.get('errno_name')})"
        )
    if not can_discipline and not rtc_read_ok:
        failures.append("neither kernel clock discipline nor /dev/rtc0 read_ok is available")

    if failures:
        return {
            "gate": 1,
            "name": "timekeeping_capability_probe",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "can_discipline": can_discipline,
            "rtc_read_ok": rtc_read_ok,
        }

    paths: List[str] = []
    if can_discipline:
        paths.append("kernel_discipline")
    if rtc_read_ok:
        paths.append("rtc_read")
    return {
        "gate": 1,
        "name": "timekeeping_capability_probe",
        "status": "PASS",
        "reason": f"verified offline timekeeping capability path(s): {', '.join(paths)}",
        "can_discipline": can_discipline,
        "rtc_read_ok": rtc_read_ok,
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: Offline GNSS or modem QC source lock verified with zero synthetic rows."""
    base = Path(out_dir)
    status_path = base / DEFAULT_STATUS_PATH.name
    jsonl_path = base / DEFAULT_JSONL_PATH.name
    status = load_json_opt(status_path)
    if not status:
        return {
            "gate": 2,
            "name": "offline_source_fusion_and_ntp",
            "status": "PENDING",
            "reason": f"no chronometer status found at {status_path}",
        }

    state = str(status.get("state") or "")
    synthetic_rows = int(status.get("synthetic_rows") or 0)
    if synthetic_rows != 0:
        return {
            "gate": 2,
            "name": "offline_source_fusion_and_ntp",
            "status": "FAIL",
            "reason": f"zero-mock violation: synthetic_rows={synthetic_rows}",
            "state": state,
        }

    live_record: Optional[Dict[str, Any]] = None
    if state in LIVE_STATES:
        live_record = status
    elif jsonl_path.is_file():
        for rec in reversed(load_jsonl(jsonl_path, skip_invalid=True)):
            if str(rec.get("state") or "") in LIVE_STATES:
                live_record = rec
                break

    if live_record is None:
        if state in STANDBY_STATES:
            return {
                "gate": 2,
                "name": "offline_source_fusion_and_ntp",
                "status": "PENDING",
                "reason": f"chronometer in standby ({state}); no live GNSS or modem QC lock yet",
                "state": state,
            }
        return {
            "gate": 2,
            "name": "offline_source_fusion_and_ntp",
            "status": "FAIL",
            "reason": f"unexpected chronometer state={state!r} with no live source lock",
            "state": state,
        }

    offset_s = live_record.get("offset_s")
    if not isinstance(offset_s, (int, float)) or isinstance(offset_s, bool) or not math.isfinite(float(offset_s)):
        return {
            "gate": 2,
            "name": "offline_source_fusion_and_ntp",
            "status": "FAIL",
            "reason": f"live state {live_record.get('state')} missing finite offset_s",
            "state": live_record.get("state"),
        }

    return {
        "gate": 2,
        "name": "offline_source_fusion_and_ntp",
        "status": "PASS",
        "reason": (
            f"verified offline lock via {live_record.get('state')} "
            f"(source={live_record.get('active_source')}, offset_s={round(float(offset_s), 4)})"
        ),
        "state": live_record.get("state"),
        "active_source": live_record.get("active_source"),
        "offset_s": round(float(offset_s), 6),
    }


def evaluate_gate_3(out_dir: Path) -> Dict[str, Any]:
    """Gate 3: 20-minute soak keeps combined pipeline RSS < 350 MB with zero OOM events."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=3,
        gate_name="soak_20m_rss_under_350mb",
        soak_filename="latest_soak.json",
        min_duration_sec=MIN_SOAK_DURATION_SEC,
        rss_budget_mb=RSS_BUDGET_MB,
        use_nominal_duration=True,
    )


def evaluate_all_gates(out_dir: Path = DEFAULT_OUT_DIR) -> Dict[str, Any]:
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    g3 = evaluate_gate_3(out_dir)
    return assemble_gate_report(
        out_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; eligible for production promotion into "
            "deck/deck_supervisor.py, deck/rf_collector.py, and deck/index.html"
        ),
        targets=[
            "deck/deck_supervisor.py:L128-L141 (replace WAN NIST poll with offline chronometer)",
            "deck/rf_collector.py (chronometer stratum & offset telemetry)",
            "deck/index.html (offline time-sync status indicator)",
        ],
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate chronometer lab graduation gates (Gates 1-4).",
        banner="CHRONOMETER-LAB GATES",
        default_out_dir=DEFAULT_OUT_DIR,
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
