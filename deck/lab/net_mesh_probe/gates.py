"""Graduation gate evaluator for the isolated net_mesh_probe lab spike.

Evaluates recorded on-device artifacts under ``/data/local/lab/net_mesh_probe/``:
- Gate 1: Recorded WireGuard/TUN/HTB capability and non-interference probe
  report (``net_mesh_probe_report.json``).
- Gate 2: 20-minute soak (``latest_soak.json``) keeping combined pipeline RSS
  under 350 MB with zero OOM events and zero production daemon restarts.
- Gate 3: Production promotion readiness (``BLOCKED`` until Gates 1-2 ``PASS``).

Guardrails:
- ZERO-MOCK: Missing on-device artifacts report ``PENDING`` and ``BLOCKED``.
- OFFLINE-FIRST: Python 3 standard library only; zero network calls.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

try:
    from deck.lab.gates import (
        DEFAULT_MIN_SOAK_DURATION_SEC,
        DEFAULT_RSS_BUDGET_MB,
        assemble_gate_report,
        evaluate_soak_gate,
        run_gates_cli,
    )
    from deck.lab.net_mesh_probe import (
        DEFAULT_REPORT_PATH,
        DEFAULT_RUNTIME_DIR,
    )
    from deck.lab.runtime import (
        JSON_LOAD_MISSING,
        JSON_LOAD_OK,
        load_json_with_status,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from gates import (  # type: ignore
        DEFAULT_MIN_SOAK_DURATION_SEC,
        DEFAULT_RSS_BUDGET_MB,
        assemble_gate_report,
        evaluate_soak_gate,
        run_gates_cli,
    )
    from net_mesh_probe import (  # type: ignore
        DEFAULT_REPORT_PATH,
        DEFAULT_RUNTIME_DIR,
    )
    from runtime import (  # type: ignore
        JSON_LOAD_MISSING,
        JSON_LOAD_OK,
        load_json_with_status,
    )


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: Recorded on-device net_mesh_probe capability & non-interference report."""
    report_path = Path(out_dir) / Path(DEFAULT_REPORT_PATH).name
    load_res = load_json_with_status(report_path)
    if load_res.status == JSON_LOAD_MISSING:
        return {
            "gate": 1,
            "name": "net_mesh_capability_and_non_interference",
            "status": "PENDING",
            "reason": f"no net_mesh_probe report found at {report_path}",
        }
    if load_res.status != JSON_LOAD_OK or load_res.data is None:
        return {
            "gate": 1,
            "name": "net_mesh_capability_and_non_interference",
            "status": "FAIL",
            "reason": load_res.reason or f"invalid probe report at {report_path}",
        }

    status = load_res.data.get("overall_status") or load_res.data.get("status")
    if status not in ("PASS", "OK"):
        return {
            "gate": 1,
            "name": "net_mesh_capability_and_non_interference",
            "status": "FAIL",
            "reason": f"net_mesh_probe status={status!r} (expected PASS/OK)",
        }

    return {
        "gate": 1,
        "name": "net_mesh_capability_and_non_interference",
        "status": "PASS",
        "reason": f"recorded net_mesh_probe report passed (status={status})",
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: 20-minute soak keeps combined RSS < 350 MB with 0 OOM and 0 restarts."""
    return evaluate_soak_gate(
        out_dir,
        gate_number=2,
        gate_name="soak_20m_rss_under_350mb",
        soak_filename="latest_soak.json",
        min_duration_sec=DEFAULT_MIN_SOAK_DURATION_SEC,
        rss_budget_mb=DEFAULT_RSS_BUDGET_MB,
        use_nominal_duration=False,
        max_production_restarts=0,
    )


def evaluate_all_gates(out_dir: Path = Path(DEFAULT_RUNTIME_DIR)) -> Dict[str, Any]:
    """Evaluate net_mesh_probe Gates 1-2 and assemble promotion readiness."""
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    return assemble_gate_report(
        out_dir,
        [g1, g2],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-2 passed; eligible for WireGuard/TUN mesh promotion review"
        ),
        blocked_reason="blocked until Gates 1 and 2 all PASS",
        targets=[
            "deck/rndis_keep.py (non-interfering mesh tunnel coexistence)",
            "boot/99-deck.sh (optional TUN/WireGuard interface bring-up)",
        ],
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate net_mesh_probe lab graduation gates.",
        banner="NET-MESH-PROBE-LAB GATES",
        default_out_dir=Path(DEFAULT_RUNTIME_DIR),
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
