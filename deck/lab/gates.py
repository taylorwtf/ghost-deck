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
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Union

try:
    from deck.lab.runtime import load_json_opt
    from deck.lab.terminal_layout import (
        TableColumn,
        render_banner,
        render_kv_section,
        render_table,
        resolve_terminal_width,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import load_json_opt  # type: ignore
    from terminal_layout import (  # type: ignore
        TableColumn,
        render_banner,
        render_kv_section,
        render_table,
        resolve_terminal_width,
    )

DEFAULT_MIN_SOAK_DURATION_SEC = 20 * 60.0  # 1200 seconds
DEFAULT_RSS_BUDGET_MB = 350.0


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


def format_gate_report(
    result: Mapping[str, Any],
    banner: str,
    width: Optional[int] = None,
) -> str:
    """Format a graduation gate report for terminal output within resolved width."""
    w = resolve_terminal_width(width)
    lines: List[str] = []
    lines.extend(render_banner(banner, width=w))

    meta_items: List[tuple[str, Any]] = [
        ("Graduation Ready", result.get("graduation_ready", False)),
    ]
    if result.get("out_dir"):
        meta_items.append(("Out Dir", result["out_dir"]))
    lines.extend(render_kv_section(meta_items, width=w, label_width=16))

    gates = result.get("gates") or []
    columns = [
        TableColumn("gate", "GATE", min_width=4, max_width=6, weight=1, wrap=False),
        TableColumn("name", "NAME", min_width=10, max_width=24, weight=2, wrap=True),
        TableColumn("status", "STATUS", min_width=7, max_width=8, weight=1, wrap=False),
        TableColumn("reason", "REASON", min_width=16, max_width=None, weight=5, wrap=True),
    ]
    rows: List[Dict[str, Any]] = []
    for g in gates:
        rows.append(
            {
                "gate": f"Gate {g.get('gate', '?')}",
                "name": str(g.get("name", "")),
                "status": str(g.get("status", "")),
                "reason": str(g.get("reason", "")),
            }
        )

    lines.append("")
    lines.extend(
        render_table(
            columns,
            rows,
            width=w,
            card_title_key="gate",
            empty_message="No gates evaluated.",
        )
    )
    return "\n".join(lines)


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
        print(format_gate_report(result, banner))
    return 0 if result["graduation_ready"] else 1


__all__ = [
    "DEFAULT_MIN_SOAK_DURATION_SEC",
    "DEFAULT_RSS_BUDGET_MB",
    "assemble_gate_report",
    "evaluate_soak_gate",
    "format_gate_report",
    "run_gates_cli",
]
