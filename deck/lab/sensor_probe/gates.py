#!/usr/bin/env python3
"""Graduation gate evaluator for promoting sensor_probe into production.

Evaluates recorded on-device artifacts under ``/data/local/lab/sensor_probe/``
against:
- Gate 1: Hardware feasibility probe (``latest_probe.json``) verifies ``/sys``
          is mounted and core 9-DOF sensors (accel, gyro, mag) are READY/LIVE.
- Gate 2: Real-signal verification (``verify.py``) passes stationary gravity,
          360-degree tilt-compensated compass heading sweep, barometer
          (LIVE delta or explicit ZERO-MOCK STANDBY), and clean shutdown checks.
- Gate 3: 20-minute soak keeps combined pipeline RSS < 350 MB with zero OOM
          events (recorded in ``latest_soak.json``).
- Gate 4: Production promotion into ``deck/sensor_daemon.py``,
          ``deck/rf_collector.py``, ``boot/99-deck.sh``, and ``deck/index.html``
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
from deck.lab.runtime import load_json_opt
from deck.lab.sensor_probe import (
    DEFAULT_JSONL_FILE,
    DEFAULT_LAB_DIR,
    DEFAULT_LOCK_FILE,
    DEFAULT_STATE_FILE,
    STATUS_LIVE,
    STATUS_READY,
)
from deck.lab.sensor_probe.verify import verify_run

MIN_SOAK_DURATION_SEC = DEFAULT_MIN_SOAK_DURATION_SEC
RSS_BUDGET_MB = DEFAULT_RSS_BUDGET_MB
CORE_9DOF_SENSORS = ("accel", "gyro", "mag")


def evaluate_gate_1(out_dir: Path) -> Dict[str, Any]:
    """Gate 1: Hardware feasibility probe verifies /sys mount and 9-DOF sensors."""
    probe_path = Path(out_dir) / "latest_probe.json"
    report = load_json_opt(probe_path)
    if not report:
        return {
            "gate": 1,
            "name": "hardware_feasibility_probe",
            "status": "PENDING",
            "reason": f"no hardware probe report found at {probe_path}",
        }

    sysfs = report.get("sysfs") or {}
    sensors = report.get("sensors") or {}
    failures: List[str] = []

    if not sysfs.get("mounted"):
        failures.append(f"sysfs unavailable ({sysfs.get('reason') or 'not mounted'})")

    ready_sensors: List[str] = []
    for stype in CORE_9DOF_SENSORS:
        st = str((sensors.get(stype) or {}).get("status") or "MISSING")
        if st in (STATUS_READY, STATUS_LIVE):
            ready_sensors.append(stype)
        else:
            failures.append(f"{stype}={st}")

    if failures:
        return {
            "gate": 1,
            "name": "hardware_feasibility_probe",
            "status": "FAIL",
            "reason": "; ".join(failures),
            "ready_sensors": ready_sensors,
        }

    return {
        "gate": 1,
        "name": "hardware_feasibility_probe",
        "status": "PASS",
        "reason": f"sysfs mounted and 9-DOF sensors ready ({', '.join(ready_sensors)})",
        "ready_sensors": ready_sensors,
    }


def evaluate_gate_2(out_dir: Path) -> Dict[str, Any]:
    """Gate 2: Real-signal 9-DOF gravity, compass sweep, barometer, and shutdown verify."""
    base = Path(out_dir)
    jsonl_path = base / Path(DEFAULT_JSONL_FILE).name
    state_path = base / Path(DEFAULT_STATE_FILE).name
    lock_path = base / Path(DEFAULT_LOCK_FILE).name

    if not jsonl_path.is_file():
        return {
            "gate": 2,
            "name": "real_signal_9dof_verification",
            "status": "PENDING",
            "reason": f"no sensor fusion log found at {jsonl_path}",
        }

    ver = verify_run(
        jsonl_file=str(jsonl_path),
        state_file=str(state_path) if state_path.is_file() else None,
        lock_file=str(lock_path),
    )
    subchecks = ("gravity", "heading_sweep", "barometer", "shutdown_cleanup")
    failed = [name for name in subchecks if not (ver.get(name) or {}).get("passed")]
    if ver.get("passed"):
        return {
            "gate": 2,
            "name": "real_signal_9dof_verification",
            "status": "PASS",
            "reason": (
                f"verified {ver.get('tick_count', 0)} fusion ticks "
                "(gravity, 360-deg heading sweep, barometer, clean shutdown)"
            ),
            "tick_count": ver.get("tick_count", 0),
        }

    return {
        "gate": 2,
        "name": "real_signal_9dof_verification",
        "status": "FAIL",
        "reason": f"9-DOF verification failed: {', '.join(failed)}",
        "tick_count": ver.get("tick_count", 0),
        "failed_checks": failed,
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


def evaluate_all_gates(out_dir: Path = Path(DEFAULT_LAB_DIR)) -> Dict[str, Any]:
    g1 = evaluate_gate_1(out_dir)
    g2 = evaluate_gate_2(out_dir)
    g3 = evaluate_gate_3(out_dir)
    return assemble_gate_report(
        out_dir,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; eligible for production promotion into "
            "deck/sensor_daemon.py, deck/rf_collector.py, boot/99-deck.sh, and deck/index.html"
        ),
        targets=[
            "deck/sensor_daemon.py (9-DOF complementary fusion + barometer ingestion)",
            "deck/rf_collector.py (orientation/heading telemetry fields)",
            "boot/99-deck.sh (optional read-only /sys bind-mount for sensor nodes)",
            "deck/index.html (compass heading & attitude HUD overlay)",
        ],
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    return run_gates_cli(
        description="Evaluate sensor_probe lab graduation gates (Gates 1-4).",
        banner="SENSOR-PROBE GATES",
        default_out_dir=Path(DEFAULT_LAB_DIR),
        evaluate_fn=lambda args: evaluate_all_gates(args.out_dir),
        argv=argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
