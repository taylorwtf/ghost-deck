"""Graduation gate evaluator for the isolated offline chronometer lab spike.

Evaluates recorded on-device artifacts under ``/data/local/lab/chronometer/``:
- Gate 1: Capability & live reference preflight (``capabilities.json`` and
  ``status.json`` showing verified GNSS or modem_qc time reference).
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
from typing import Any, Dict, List, Optional, Sequence

try:
    from deck.lab.chronometer import (
        DEFAULT_CAPABILITIES_PATH,
        DEFAULT_OUT_DIR,
        DEFAULT_STATUS_PATH,
        LIVE_STATES,
    )
    from deck.lab.gates import (
        DEFAULT_MIN_SOAK_DURATION_SEC,
        DEFAULT_RSS_BUDGET_MB,
        assemble_gate_report,
        evaluate_soak_gate,
        run_gates_cli,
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
    from chronometer import (  # type: ignore
        DEFAULT_CAPABILITIES_PATH,
        DEFAULT_OUT_DIR,
        DEFAULT_STATUS_PATH,
        LIVE_STATES,
    )
    from gates import (  # type: ignore
        DEFAULT_MIN_SOAK_DURATION_SEC,
        DEFAULT_RSS_BUDGET_MB,
        assemble_gate_report,
        evaluate_soak_gate,
        run_gates_cli,
    )
    from runtime import (  # type: ignore
        JSON_LOAD_MISSING,
        JSON_LOAD_OK,
        load_json_with_status,
    )


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: Recorded on-device chronometer status & capability preflight."""
    status_path = Path(out_dir) / DEFAULT_STATUS_PATH.name
    cap_path = Path(out_dir) / DEFAULT_CAPABILITIES_PATH.name

    status_res = load_json_with_status(status_path)
    cap_res = load_json_with_status(cap_path)

    if status_res.status == JSON_LOAD_MISSING and cap_res.status == JSON_LOAD_MISSING:
        return {
            "gate": 1,
            "name": "offline_reference_preflight",
            "status": "PENDING",
            "reason": (
                f"no chronometer artifacts found at {status_path} or {cap_path}"
            ),
        }

    failures: List[str] = []
    if status_res.status != JSON_LOAD_OK or status_res.data is None:
        failures.append(
            status_res.reason or f"missing or invalid status report at {status_path}"
        )
    else:
        state = status_res.data.get("state")
        if state not in LIVE_STATES:
            failures.append(
                f"chronometer state={state!r} (expected one of {sorted(LIVE_STATES)})"
            )

    if cap_res.status == JSON_LOAD_MISSING:
        failures.append(f"capability report missing at {cap_path}")
    elif cap_res.status != JSON_LOAD_OK or cap_res.data is None:
        failures.append(
            cap_res.reason or f"invalid capability report at {cap_path}"
        )

    if failures:
        return {
            "gate": 1,
            "name": "offline_reference_preflight",
            "status": "FAIL",
            "reason": "; ".join(failures),
        }

    assert status_res.data is not None
    return {
        "gate": 1,
        "name": "offline_reference_preflight",
        "status": "PASS",
        "reason": (
            f"verified live offline reference state={status_res.data.get('state')} "
            "with capability preflight recorded"
        ),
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


def evaluate_all_gates(out_dir: Path = DEFAULT_OUT_DIR) -> Dict[str, Any]:
    """Evaluate chronometer Gates 1-2 and assemble promotion readiness."""
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    return assemble_gate_report(
        out_dir,
        [g1, g2],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-2 passed; eligible for opt-in chronometer discipline promotion"
        ),
        blocked_reason="blocked until Gates 1 and 2 all PASS",
        targets=[
            "deck/deck_server.py (read-only chronometer status surface)",
            "deck/rf_collector.py (optional reference clock provenance)",
        ],
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate chronometer lab graduation gates.",
        banner="CHRONOMETER-LAB GATES",
        default_out_dir=Path(DEFAULT_OUT_DIR),
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
