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
    from deck.lab.runtime import (
        JSON_LOAD_MISSING,
        JSON_LOAD_OK,
        lab_runtime_dir,
        load_json_with_status,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import (  # type: ignore
        JSON_LOAD_MISSING,
        JSON_LOAD_OK,
        lab_runtime_dir,
        load_json_with_status,
    )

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


def as_finite_number(value: Any) -> Optional[float]:
    """Return finite float if value is a real numeric value (excluding bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        fval = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return fval if math.isfinite(fval) else None


def as_strict_int(value: Any) -> Optional[int]:
    """Return int if value is an integer-valued finite number (excluding bool), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return None
    return None


def as_non_negative_int(value: Any) -> Optional[int]:
    """Return non-negative int if value is an integer-valued finite number (excluding bool)."""
    ival = as_strict_int(value)
    return ival if ival is not None and ival >= 0 else None


def as_positive_int(value: Any) -> Optional[int]:
    """Return positive int (> 0) if value is an integer-valued finite number (excluding bool)."""
    ival = as_strict_int(value)
    return ival if ival is not None and ival > 0 else None


def is_strict_true(value: Any) -> bool:
    """Return True only if value is strictly the boolean True."""
    return value is True


def is_strict_false(value: Any) -> bool:
    """Return True only if value is strictly the boolean False."""
    return value is False


_as_finite_number = as_finite_number
_as_non_negative_int = as_non_negative_int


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

        int_val = as_non_negative_int(raw)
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
                proc_count = as_non_negative_int(proc_val)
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
    load_res = load_json_with_status(soak_path)
    if load_res.status == JSON_LOAD_MISSING:
        return {
            "gate": gate_number,
            "name": gate_name,
            "status": "PENDING",
            "reason": f"no soak report found at {soak_path}",
        }
    if load_res.status != JSON_LOAD_OK or load_res.data is None:
        return {
            "gate": gate_number,
            "name": gate_name,
            "status": "FAIL",
            "reason": load_res.reason or f"invalid soak report at {soak_path}",
        }
    soak = load_res.data

    failures: List[str] = []
    if soak.get("status") != "PASS":
        failures.append(f"soak status={soak.get('status')}")

    has_elapsed = "elapsed_sec" in soak
    has_nominal = "duration_nominal_sec" in soak
    parsed_elapsed = as_finite_number(soak.get("elapsed_sec")) if has_elapsed else None
    parsed_nominal = (
        as_finite_number(soak.get("duration_nominal_sec")) if has_nominal else None
    )

    duration: float = 0.0
    duration_valid = True
    if use_nominal_duration:
        candidates: List[float] = []
        if has_elapsed:
            if parsed_elapsed is None:
                duration_valid = False
                failures.append(
                    f"elapsed_sec is non-numeric or non-finite ({soak.get('elapsed_sec')!r})"
                )
            else:
                candidates.append(parsed_elapsed)
        if has_nominal:
            if parsed_nominal is None:
                duration_valid = False
                failures.append(
                    "duration_nominal_sec is non-numeric or non-finite "
                    f"({soak.get('duration_nominal_sec')!r})"
                )
            else:
                candidates.append(parsed_nominal)
        if not candidates:
            if duration_valid:
                duration_valid = False
                failures.append(
                    "soak duration (elapsed_sec / duration_nominal_sec) is missing"
                )
        else:
            duration = max(candidates)
    else:
        if not has_elapsed or parsed_elapsed is None:
            duration_valid = False
            failures.append(
                f"elapsed_sec is missing or non-finite ({soak.get('elapsed_sec')!r})"
            )
        else:
            duration = parsed_elapsed
        if has_nominal and parsed_nominal is None:
            failures.append(
                "duration_nominal_sec is non-numeric or non-finite "
                f"({soak.get('duration_nominal_sec')!r})"
            )

    if duration_valid and duration < min_duration_sec:
        failures.append(
            f"soak duration {duration}s < required {min_duration_sec}s (20 min)"
        )

    cpu_pct: Optional[float] = None
    if max_cpu_pct is not None:
        raw_cpu = soak.get("lab_cpu_pct")
        parsed_cpu = as_finite_number(raw_cpu)
        if parsed_cpu is None:
            cpu_pct = 0.0
            failures.append(
                f"lab_cpu_pct is missing or non-finite ({raw_cpu!r})"
            )
        else:
            cpu_pct = parsed_cpu
            if cpu_pct < 0.0:
                failures.append(f"lab CPU overhead {cpu_pct}% must be >= 0.0%")
            elif cpu_pct >= max_cpu_pct:
                failures.append(
                    f"lab CPU overhead {cpu_pct}% >= {max_cpu_pct}% budget"
                )

    raw_rss = soak.get("peak_total_rss_mb")
    parsed_rss = as_finite_number(raw_rss)
    if parsed_rss is None:
        peak_rss = 0.0
        failures.append(
            f"peak_total_rss_mb is missing or non-numeric ({raw_rss!r})"
        )
    else:
        peak_rss = parsed_rss
        if require_positive_rss:
            if peak_rss <= 0.0:
                failures.append(
                    f"peak total RSS {peak_rss} MB must be > 0.0 MB"
                )
        elif peak_rss < 0.0:
            failures.append(f"peak total RSS {peak_rss} MB must be >= 0.0 MB")
        if peak_rss >= rss_budget_mb:
            failures.append(
                f"peak total RSS {peak_rss} MB >= {rss_budget_mb} MB budget"
            )

    remaining_tp: Optional[int] = None
    if require_zero_tracepoints:
        raw_tp = soak.get("enabled_after_teardown")
        parsed_tp = as_non_negative_int(raw_tp)
        if parsed_tp is None:
            remaining_tp = 0
            failures.append(
                f"enabled_after_teardown is missing or invalid ({raw_tp!r})"
            )
        else:
            remaining_tp = parsed_tp
            if remaining_tp != 0:
                failures.append(
                    f"{remaining_tp} tracepoint(s) still enabled after teardown"
                )

    if "new_oom_events" not in soak:
        failures.append("new_oom_events is missing from soak report")
    else:
        raw_oom = soak["new_oom_events"]
        if isinstance(raw_oom, list):
            if not all(isinstance(item, str) for item in raw_oom):
                failures.append(
                    f"new_oom_events list contains non-string entries ({raw_oom!r})"
                )
            elif len(raw_oom) > 0:
                failures.append(f"{len(raw_oom)} OOM event(s) detected")
        else:
            oom_count = as_non_negative_int(raw_oom)
            if oom_count is None:
                failures.append(
                    f"new_oom_events is invalid ({raw_oom!r}); expected list of strings or non-negative integer"
                )
            elif oom_count > 0:
                failures.append(f"{oom_count} OOM event(s) detected")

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
        fallback_cpu = as_finite_number(soak.get("lab_cpu_pct"))
        fallback_tp = as_non_negative_int(soak.get("enabled_after_teardown"))
        metrics = {
            "elapsed_sec": duration,
            "lab_cpu_pct": (
                cpu_pct
                if cpu_pct is not None
                else (fallback_cpu if fallback_cpu is not None else 0.0)
            ),
            "peak_total_rss_mb": peak_rss,
            "enabled_after_teardown": (
                remaining_tp
                if remaining_tp is not None
                else (fallback_tp if fallback_tp is not None else 0)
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


def evaluate_wifi_monitor_smoke_gate(
    out_dir: Optional[Union[str, Path]] = None,
    *,
    gate_number: int = 1,
    gate_name: str = "wifi_monitor_smoke",
    smoke_filename: str = "latest_smoke.json",
    min_valid_frames: int = 1,
    require_rollback_verified: bool = True,
) -> Dict[str, Any]:
    """Evaluate persisted ``wifi_monitor_smoke.py`` hardware verification results."""
    resolved_dir = (
        Path(out_dir)
        if out_dir is not None
        else lab_runtime_dir("wifi_monitor_smoke")
    )
    smoke_path = resolved_dir / smoke_filename
    load_res = load_json_with_status(smoke_path)
    if load_res.status == JSON_LOAD_MISSING:
        return {
            "gate": gate_number,
            "name": gate_name,
            "status": "PENDING",
            "reason": f"no wifi_monitor_smoke report found at {smoke_path}",
        }
    if load_res.status != JSON_LOAD_OK or load_res.data is None:
        return {
            "gate": gate_number,
            "name": gate_name,
            "status": "FAIL",
            "reason": load_res.reason or f"invalid smoke report at {smoke_path}",
        }
    smoke = load_res.data

    failures: List[str] = []
    if smoke.get("status") != "PASS":
        failures.append(f"smoke status={smoke.get('status')!r}")
    if not is_strict_true(smoke.get("passed")):
        failures.append(f"passed is not True ({smoke.get('passed')!r})")
    if not is_strict_true(smoke.get("firmware_accepted_monitor")):
        failures.append(
            "firmware_accepted_monitor is not True "
            f"({smoke.get('firmware_accepted_monitor')!r})"
        )

    valid_frames = as_non_negative_int(smoke.get("valid_radiotap_frames"))
    if valid_frames is None:
        failures.append(
            "valid_radiotap_frames is missing or invalid "
            f"({smoke.get('valid_radiotap_frames')!r})"
        )
        valid_frames = 0
    elif valid_frames < min_valid_frames:
        failures.append(
            f"valid_radiotap_frames {valid_frames} < required {min_valid_frames}"
        )

    raw_packets = as_non_negative_int(smoke.get("raw_packets_received"))
    if raw_packets is None:
        raw_packets = 0

    rollback_ok = is_strict_true(smoke.get("rollback_verified"))
    con_mode_after = as_non_negative_int(smoke.get("con_mode_after"))
    if require_rollback_verified:
        if not rollback_ok:
            failures.append(
                f"rollback_verified is not True ({smoke.get('rollback_verified')!r})"
            )
        if con_mode_after != 0:
            failures.append(
                f"con_mode_after={smoke.get('con_mode_after')!r} (expected 0)"
            )

    metrics: Dict[str, Any] = {
        "valid_radiotap_frames": valid_frames,
        "raw_packets_received": raw_packets,
        "firmware_accepted_monitor": is_strict_true(
            smoke.get("firmware_accepted_monitor")
        ),
        "rollback_verified": rollback_ok,
        "con_mode_after": con_mode_after,
    }

    if failures:
        return {
            "gate": gate_number,
            "name": gate_name,
            "status": "FAIL",
            "reason": "; ".join(failures),
            **metrics,
        }

    return {
        "gate": gate_number,
        "name": gate_name,
        "status": "PASS",
        "reason": (
            f"wifi monitor smoke passed ({valid_frames} valid radiotap frames, "
            "firmware accepted con_mode=4, rollback to con_mode=0 verified)"
        ),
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
    "as_finite_number",
    "as_non_negative_int",
    "as_positive_int",
    "as_strict_int",
    "assemble_gate_report",
    "evaluate_soak_gate",
    "evaluate_wifi_monitor_smoke_gate",
    "is_strict_false",
    "is_strict_true",
    "run_gates_cli",
]
