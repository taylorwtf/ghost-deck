#!/usr/bin/env python3
"""Graduation gate evaluator for promoting optical_probe into production.

Evaluates recorded on-device artifacts under ``/data/local/lab/optical_probe/``
against:
- Gate 1: Stage A capability probe confirms a reliable capture backend
          (direct V4L2 or Android Camera2 bind-mount bridge) on-device.
- Gate 2: Stage B offline real-signal verification (``verify.py``) passes
          luminance delta, hand-wave motion spike, RF alert correlation, and
          storage/lock hygiene checks.
- Gate 3: 20-minute soak keeps combined pipeline RSS < 350 MB with zero OOM
          events (recorded in ``latest_soak.json``).
- Gate 4: Production promotion into ``deck/rf_collector.py``,
          ``deck/rf_watchdog.py``, ``boot/99-deck.sh``, and ``deck/index.html``
          (BLOCKED until Gates 1-3 all PASS).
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
    DEFAULT_MIN_SOAK_DURATION_SEC,
    DEFAULT_RSS_BUDGET_MB,
    assemble_gate_report,
    evaluate_soak_gate,
    run_gates_cli,
)
from deck.lab.optical_probe import (
    DEFAULT_CAPABILITY_REPORT,
    DEFAULT_LOCK_FILE,
    DEFAULT_RUNTIME_DIR,
    DEFAULT_SAMPLES_JSONL,
    DEFAULT_WITNESS_JSONL,
    OWNERSHIP_ANDROID_DAEMON_LOCKED,
    OWNERSHIP_DIRECT_V4L2,
    STATUS_LIVE,
    STATUS_READY,
)
from deck.lab.optical_probe.verify import run_verification
from deck.lab.runtime import load_json_opt

MIN_SOAK_DURATION_SEC = DEFAULT_MIN_SOAK_DURATION_SEC
RSS_BUDGET_MB = DEFAULT_RSS_BUDGET_MB
_VALID_BACKENDS = frozenset({"v4l2", "camera2_bridge"})


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: Stage A capability probe confirms a usable V4L2 or Camera2 bridge backend."""
    cap_path = Path(out_dir) / DEFAULT_CAPABILITY_REPORT.name
    report = load_json_opt(cap_path)
    if not report:
        return {
            "gate": 1,
            "name": "stage_a_camera_feasibility",
            "status": "PENDING",
            "reason": f"no Stage A capability report found at {cap_path}",
        }

    ownership = report.get("ownership") or {}
    backend = str(ownership.get("recommended_backend") or "none")
    own_class = str(ownership.get("ownership_class") or "")
    status = str(report.get("status") or "")

    backend_ready = backend in _VALID_BACKENDS and (
        status in (STATUS_READY, STATUS_LIVE)
        or own_class in (OWNERSHIP_DIRECT_V4L2, OWNERSHIP_ANDROID_DAEMON_LOCKED)
    )
    if backend_ready:
        return {
            "gate": 1,
            "name": "stage_a_camera_feasibility",
            "status": "PASS",
            "reason": f"Stage A confirmed backend={backend} (ownership={own_class})",
            "recommended_backend": backend,
            "ownership_class": own_class,
        }

    return {
        "gate": 1,
        "name": "stage_a_camera_feasibility",
        "status": "FAIL",
        "reason": (
            f"Stage A found no usable capture backend "
            f"(status={status}, reason={report.get('reason')}, backend={backend})"
        ),
        "recommended_backend": backend,
        "ownership_class": own_class,
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: Stage B real-signal luminance, motion, RF correlation, and hygiene pass."""
    base = Path(out_dir)
    samples_path = base / DEFAULT_SAMPLES_JSONL.name
    witness_path = base / DEFAULT_WITNESS_JSONL.name
    lock_path = base / DEFAULT_LOCK_FILE.name

    if not samples_path.is_file() and not witness_path.is_file():
        return {
            "gate": 2,
            "name": "stage_b_real_signal_verification",
            "status": "PENDING",
            "reason": f"no Stage B sample or witness logs found in {base}",
        }

    ver = run_verification(
        samples_jsonl=str(samples_path),
        witness_jsonl=str(witness_path),
        lock_file=str(lock_path),
    )
    checks = ver.get("checks") or {}
    failed = [
        f"{name}({detail.get('reason')})"
        for name, detail in checks.items()
        if not detail.get("passed")
    ]
    if ver.get("passed"):
        return {
            "gate": 2,
            "name": "stage_b_real_signal_verification",
            "status": "PASS",
            "reason": "verified luminance delta, motion spike, RF alert correlation, and storage/lock hygiene",
            "checks": {k: bool(v.get("passed")) for k, v in checks.items()},
        }

    return {
        "gate": 2,
        "name": "stage_b_real_signal_verification",
        "status": "FAIL",
        "reason": f"real-signal verification failed: {', '.join(failed)}",
        "checks": {k: bool(v.get("passed")) for k, v in checks.items()},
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


def evaluate_all_gates(out_dir: Path = DEFAULT_RUNTIME_DIR) -> Dict[str, Any]:
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    g3 = evaluate_gate_3(out_dir)
    return assemble_gate_report(
        out_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; eligible for production promotion into "
            "deck/rf_collector.py, deck/rf_watchdog.py, boot/99-deck.sh, and deck/index.html"
        ),
        targets=[
            "deck/rf_collector.py (optical witness state integration)",
            "deck/rf_watchdog.py (RF-optical alert correlation hooks)",
            "boot/99-deck.sh (optional Camera2 bridge bind-mount)",
            "deck/index.html (optional optical witness status indicator)",
        ],
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate optical_probe lab graduation gates (Gates 1-4).",
        banner="OPTICAL-PROBE GATES",
        default_out_dir=DEFAULT_RUNTIME_DIR,
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
