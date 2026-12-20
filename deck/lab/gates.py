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
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

try:
    from deck.lab.runtime import (
        load_json_opt,
        measure_pipeline_rss_mb,
        write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import (  # type: ignore
        load_json_opt,
        measure_pipeline_rss_mb,
        write_json_atomic,
    )

DEFAULT_MIN_SOAK_DURATION_SEC = 20 * 60.0  # 1200 seconds
DEFAULT_RSS_BUDGET_MB = 350.0
DEFAULT_PIPELINE_PROC_PATTERNS: Tuple[str, ...] = (
    "deck_server.py",
    "rf_collector.py",
    "lte_watch.py",
    "lte_decode.py",
    "rf_watchdog.py",
    "deck_supervisor.py",
    "sensor_daemon.py",
)
_OOM_RE = re.compile(r"(out of memory|oom-killer|killed process)", re.IGNORECASE)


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
    peak_rss = float(soak.get("peak_total_rss_mb") or 0.0)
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
        reason = f"soak passed ({', '.join(parts)})"
    else:
        reason = (
            f"soak passed ({duration}s, peak RSS {peak_rss} MB "
            f"< {rss_budget_mb} MB, 0 OOM)"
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


def check_dmesg_oom() -> Dict[str, Any]:
    """Best-effort scan of ``dmesg`` for kernel OOM-killer events."""
    try:
        proc = subprocess.run(
            ["dmesg"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode != 0:
            return {"accessible": False, "oom_events": []}
        hits = [
            line.strip()
            for line in proc.stdout.splitlines()
            if _OOM_RE.search(line)
        ]
        return {"accessible": True, "oom_events": hits[-20:]}
    except (OSError, subprocess.SubprocessError):
        return {"accessible": False, "oom_events": []}


def run_rss_soak(
    *,
    module_name: str,
    out_dir: Union[str, Path],
    samples_count: int = 21,
    interval_sec: float = 60.0,
    soak_seconds: Optional[float] = None,
    rss_budget_mb: float = DEFAULT_RSS_BUDGET_MB,
    proc_patterns: Sequence[str] = DEFAULT_PIPELINE_PROC_PATTERNS,
    proc_root: Union[str, Path] = "/proc",
    sample_fn: Optional[Callable[[], Tuple[float, Dict[str, float]]]] = None,
    oom_fn: Callable[[], Dict[str, Any]] = check_dmesg_oom,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Run a bounded combined-pipeline RSS & OOM soak and write ``latest_soak.json``."""
    eff_samples = max(1, int(samples_count))
    eff_interval = max(0.0, float(interval_sec))
    if soak_seconds is not None:
        target_sec = max(0.0, float(soak_seconds))
        if target_sec == 0.0:
            eff_samples = 1
            eff_interval = 0.0
        else:
            step = eff_interval if eff_interval > 0.0 else min(60.0, target_sec)
            eff_samples = max(2, int(round(target_sec / step)) + 1)
            eff_interval = target_sec / (eff_samples - 1)

    sampler = sample_fn or (
        lambda: measure_pipeline_rss_mb(proc_root=proc_root, patterns=proc_patterns)
    )

    ts_start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    t0 = time.monotonic()

    oom_pre = oom_fn()
    samples: List[Dict[str, Any]] = []
    peak_total_mb = 0.0

    for idx in range(eff_samples):
        total_mb, per_proc = sampler()
        total_val = round(float(total_mb), 2)
        samples.append(
            {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "total_rss_mb": total_val,
                "process_count": len(per_proc),
            }
        )
        peak_total_mb = max(peak_total_mb, total_val)
        if idx + 1 < eff_samples and eff_interval > 0.0:
            sleep_fn(eff_interval)

    oom_post = oom_fn()
    pre_events = list(oom_pre.get("oom_events") or [])
    post_events = list(oom_post.get("oom_events") or [])
    new_oom = [e for e in post_events if e not in pre_events]

    elapsed_sec = round(time.monotonic() - t0, 2)
    duration_nominal_sec = round(max(0, eff_samples - 1) * eff_interval, 2)
    passed = peak_total_mb < float(rss_budget_mb) and len(new_oom) == 0

    report: Dict[str, Any] = {
        "schema_version": 1,
        "module": module_name,
        "ts_start": ts_start,
        "ts_end": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "status": "PASS" if passed else "FAIL",
        "rss_budget_mb": float(rss_budget_mb),
        "peak_total_rss_mb": round(peak_total_mb, 2),
        "samples_count": len(samples),
        "interval_sec": round(eff_interval, 4),
        "duration_nominal_sec": duration_nominal_sec,
        "elapsed_sec": elapsed_sec,
        "dmesg_accessible": bool(oom_post.get("accessible")),
        "new_oom_events": new_oom,
        "samples": samples,
    }

    out_path = Path(out_dir)
    soak_file = out_path / f"soak_{ts_slug}.json"
    latest_file = out_path / "latest_soak.json"
    write_json_atomic(soak_file, report, dir_mode=0o700)
    write_json_atomic(latest_file, report, dir_mode=0o700)
    report["soak_file"] = str(soak_file)
    report["latest_file"] = str(latest_file)
    return report


def run_soak_cli(
    *,
    module_name: str,
    description: str,
    banner: str,
    default_out_dir: Path,
    proc_patterns: Sequence[str] = DEFAULT_PIPELINE_PROC_PATTERNS,
    default_rss_budget_mb: float = DEFAULT_RSS_BUDGET_MB,
    argv: Optional[Sequence[str]] = None,
) -> int:
    """Standard CLI runner for recording ``latest_soak.json``."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--samples",
        type=int,
        default=21,
        help="Number of RSS samples (default: 21 = 20 min @ 60s).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=60.0,
        help="Seconds between samples (default: 60.0).",
    )
    parser.add_argument(
        "--soak-seconds",
        type=float,
        default=None,
        help="Optional target soak duration in seconds (overrides --samples).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=default_out_dir,
        help="Output directory for soak reports.",
    )
    parser.add_argument(
        "--rss-budget-mb",
        type=float,
        default=default_rss_budget_mb,
        help=f"Total pipeline RSS budget in MB (default: {default_rss_budget_mb}).",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    args = parser.parse_args(argv)

    report = run_rss_soak(
        module_name=module_name,
        out_dir=args.out_dir,
        samples_count=args.samples,
        interval_sec=args.interval,
        soak_seconds=args.soak_seconds,
        rss_budget_mb=args.rss_budget_mb,
        proc_patterns=proc_patterns,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"[{banner}] status={report['status']} "
            f"peak_total={report['peak_total_rss_mb']}MB "
            f"(budget={report['rss_budget_mb']}MB) "
            f"oom={len(report['new_oom_events'])} "
            f"report={report['latest_file']}"
        )
    return 0 if report["status"] == "PASS" else 1


__all__ = [
    "DEFAULT_MIN_SOAK_DURATION_SEC",
    "DEFAULT_PIPELINE_PROC_PATTERNS",
    "DEFAULT_RSS_BUDGET_MB",
    "assemble_gate_report",
    "check_dmesg_oom",
    "evaluate_soak_gate",
    "run_gates_cli",
    "run_rss_soak",
    "run_soak_cli",
]
