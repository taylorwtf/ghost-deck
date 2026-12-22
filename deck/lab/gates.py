"""Shared stdlib-only graduation gate primitives for Ghost Deck lab modules.

Centralizes:
- Parameterized 20-minute soak evaluation (``evaluate_soak_gate``) enforcing
  duration, combined pipeline RSS budget, OOM-free execution, and optional CPU
  overhead and tracepoint teardown checks.
- Gate 4 production promotion readiness assembly (``assemble_gate_report``).
- Reusable ``--out-dir`` / ``--json`` CLI runner (``run_gates_cli``) with
  optional package-specific CLI arguments.

Guardrails:
- OFFLINE-FIRST: Python 3 standard library only; zero external dependencies and
  zero network calls.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

try:
    from deck.lab.runtime import load_json_opt
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import load_json_opt  # type: ignore

DEFAULT_MIN_SOAK_DURATION_SEC = 20 * 60.0  # 1200 seconds
DEFAULT_RSS_BUDGET_MB = 350.0
DEFAULT_PRODUCTION_RESTART_PROCESSES: Tuple[str, ...] = (
    "deck_server.py",
    "rf_collector.py",
    "lte_watch.py",
)
_RESTART_TELEMETRY_KEYS: Tuple[str, ...] = (
    "production_restarts",
    "production_restart_count",
    "process_restarts",
    "restarted_processes",
    "production_restarted_processes",
    "daemon_restarts",
)


def _as_finite_number(value: Any) -> Optional[float]:
    """Return finite float if value is a JSON numeric value (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def _as_non_negative_int(value: Any) -> Optional[int]:
    """Return non-negative int if value is an integer-valued finite number (excluding bool)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if math.isfinite(value) and value >= 0.0 and value.is_integer():
            return int(value)
    return None


def _extract_production_restarts(
    soak: Dict[str, Any],
    required_processes: Sequence[str] = DEFAULT_PRODUCTION_RESTART_PROCESSES,
) -> Tuple[Optional[int], List[str]]:
    """Extract recorded production daemon restart count from a soak report.

    Supports integer counts, restarted-process lists, and per-process restart
    count mappings (verifying coverage of ``required_processes``). Inspects all
    present restart telemetry keys so contradictory entries cannot bypass the
    guardrail.
    """
    errors: List[str] = []
    counts: List[int] = []
    found_any = False

    for key in _RESTART_TELEMETRY_KEYS:
        if key not in soak:
            continue
        raw = soak[key]
        if raw is None:
            continue
        found_any = True

        int_val = _as_non_negative_int(raw)
        if int_val is not None:
            counts.append(int_val)
            continue

        if isinstance(raw, list):
            counts.append(len(raw))
            continue

        if isinstance(raw, dict):
            total = 0
            dict_valid = True
            for proc_name, proc_val in raw.items():
                proc_count = _as_non_negative_int(proc_val)
                if proc_count is None:
                    errors.append(
                        f"invalid restart count for {proc_name!r} in {key}: {proc_val!r}"
                    )
                    dict_valid = False
                else:
                    total += proc_count
            present_names = {str(k) for k in raw.keys()}
            missing_procs = [
                proc
                for proc in required_processes
                if proc not in present_names
                and (proc[:-3] if proc.endswith(".py") else proc) not in present_names
            ]
            if missing_procs:
                errors.append(
                    f"{key} missing required production process telemetry: "
                    f"{', '.join(missing_procs)}"
                )
            if dict_valid:
                counts.append(total)
            continue

        errors.append(f"invalid restart telemetry in {key}: {raw!r}")

    if not found_any:
        errors.append(
            "production restart telemetry is missing from soak report "
            "(expected production_restarts / restarted_processes covering "
            f"{', '.join(required_processes)})"
        )
        return None, errors

    return (max(counts) if counts else None), errors


def evaluate_soak_gate(
    out_dir: Union[str, Path],
    *,
    gate_number: int,
    gate_name: str,
    soak_filename: str = "latest_soak.json",
    min_duration_sec: float = DEFAULT_MIN_SOAK_DURATION_SEC,
    rss_budget_mb: float = DEFAULT_RSS_BUDGET_MB,
    use_nominal_duration: bool = True,
    max_cpu_pct: Optional[float] = None,
    require_zero_tracepoints: bool = False,
    require_positive_rss: bool = False,
    max_production_restarts: Optional[int] = None,
) -> Dict[str, Any]:
    """Evaluate a recorded soak report against duration, RSS, OOM, and optional budgets."""
    soak_path = Path(out_dir) / soak_filename
    soak = load_json_opt(soak_path)
    if not soak:
        return {
            "gate": gate_number,
            "name": gate_name,
            "status": "PENDING",
            "reason": f"no soak report found at {soak_path}",
        }

    elapsed = float(soak.get("elapsed_sec") or 0.0)
    duration = (
        max(float(soak.get("duration_nominal_sec") or 0.0), elapsed)
        if use_nominal_duration
        else elapsed
    )
    oom_events = soak.get("new_oom_events") or []

    failures: List[str] = []
    if soak.get("status") != "PASS":
        failures.append(f"soak status={soak.get('status')}")
    if duration < min_duration_sec:
        failures.append(
            f"soak duration {duration}s < required {min_duration_sec}s (20 min)"
        )

    cpu_pct: Optional[float] = None
    if max_cpu_pct is not None:
        cpu_pct = float(soak.get("lab_cpu_pct") or 0.0)
        if cpu_pct >= max_cpu_pct:
            failures.append(
                f"lab CPU overhead {cpu_pct}% >= {max_cpu_pct}% budget"
            )

    if require_positive_rss:
        raw_rss = soak.get("peak_total_rss_mb")
        parsed_rss = _as_finite_number(raw_rss)
        if parsed_rss is None:
            peak_rss = 0.0
            failures.append(
                f"peak_total_rss_mb is missing or non-numeric ({raw_rss!r})"
            )
        else:
            peak_rss = parsed_rss
            if peak_rss <= 0.0:
                failures.append(
                    f"peak total RSS {peak_rss} MB must be > 0.0 MB"
                )
    else:
        peak_rss = float(soak.get("peak_total_rss_mb") or 0.0)

    if peak_rss >= rss_budget_mb:
        failures.append(f"peak total RSS {peak_rss} MB >= {rss_budget_mb} MB budget")

    remaining_tp: Optional[int] = None
    if require_zero_tracepoints:
        remaining_tp = int(soak.get("enabled_after_teardown") or 0)
        if remaining_tp != 0:
            failures.append(
                f"{remaining_tp} tracepoint(s) still enabled after teardown"
            )

    if oom_events:
        failures.append(f"{len(oom_events)} OOM event(s) detected")

    restart_count: Optional[int] = None
    if max_production_restarts is not None:
        restart_count, restart_errors = _extract_production_restarts(soak)
        failures.extend(restart_errors)
        if restart_count is not None and restart_count > max_production_restarts:
            failures.append(
                f"production restarts {restart_count} > allowed {max_production_restarts}"
            )

    extended = max_cpu_pct is not None or require_zero_tracepoints
    metrics: Dict[str, Any]
    if extended:
        metrics = {
            "elapsed_sec": duration,
            "lab_cpu_pct": cpu_pct if cpu_pct is not None else float(soak.get("lab_cpu_pct") or 0.0),
            "peak_total_rss_mb": peak_rss,
            "enabled_after_teardown": (
                remaining_tp
                if remaining_tp is not None
                else int(soak.get("enabled_after_teardown") or 0)
            ),
        }
    else:
        metrics = {
            "peak_total_rss_mb": peak_rss,
            "duration_sec": duration,
        }
    if max_production_restarts is not None:
        metrics["production_restarts"] = restart_count

    if failures:
        return {
            "gate": gate_number,
            "name": gate_name,
            "status": "FAIL",
            "reason": "; ".join(failures),
            **metrics,
        }

    if extended:
        parts = [f"{duration}s"]
        if max_cpu_pct is not None and cpu_pct is not None:
            parts.append(f"CPU {cpu_pct}% < {max_cpu_pct}%")
        parts.append(f"RSS {peak_rss} MB < {rss_budget_mb} MB")
        if require_zero_tracepoints:
            parts.append("0 tracepoints left enabled")
        if max_production_restarts is not None and restart_count is not None:
            parts.append(f"{restart_count} production restarts")
        reason = f"soak passed ({', '.join(parts)})"
    else:
        restart_suffix = (
            f", {restart_count} production restarts"
            if max_production_restarts is not None and restart_count is not None
            else ""
        )
        reason = (
            f"soak passed ({duration}s, peak RSS {peak_rss} MB "
            f"< {rss_budget_mb} MB, 0 OOM{restart_suffix})"
        )

    return {
        "gate": gate_number,
        "name": gate_name,
        "status": "PASS",
        "reason": reason,
        **metrics,
    }


def assemble_gate_report(
    out_dir: Union[str, Path],
    gates: Sequence[Dict[str, Any]],
    *,
    gate4_name: str = "production_promotion",
    ready_reason: str,
    targets: Sequence[str],
    blocked_reason: str = "blocked until Gates 1, 2, and 3 all PASS",
) -> Dict[str, Any]:
    """Assemble Gates 1-3 with Gate 4 production promotion readiness status."""
    gate_list = list(gates)
    ready = all(g.get("status") == "PASS" for g in gate_list)
    g4 = {
        "gate": len(gate_list) + 1,
        "name": gate4_name,
        "status": "READY" if ready else "BLOCKED",
        "reason": ready_reason if ready else blocked_reason,
        "targets": list(targets),
    }
    return {
        "out_dir": str(out_dir),
        "graduation_ready": ready,
        "gates": [*gate_list, g4],
    }


def run_gates_cli(
    *,
    description: str,
    banner: str,
    default_out_dir: Path,
    evaluate_fn: Callable[[argparse.Namespace], Dict[str, Any]],
    extra_args_fn: Optional[Callable[[argparse.ArgumentParser], None]] = None,
    argv: Optional[Sequence[str]] = None,
) -> int:
    """Parse standard ``--out-dir`` / ``--json`` flags, evaluate gates, and print output."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=default_out_dir,
        help="Lab output directory to inspect.",
    )
    if extra_args_fn is not None:
        extra_args_fn(parser)
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    args = parser.parse_args(argv)

    result = evaluate_fn(args)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"[{banner}] graduation_ready={result['graduation_ready']}")
        for g in result["gates"]:
            print(f"  Gate {g['gate']} ({g['name']}): {g['status']} — {g['reason']}")
    return 0 if result["graduation_ready"] else 1


__all__ = [
    "DEFAULT_MIN_SOAK_DURATION_SEC",
    "DEFAULT_RSS_BUDGET_MB",
    "assemble_gate_report",
    "evaluate_soak_gate",
    "run_gates_cli",
]
