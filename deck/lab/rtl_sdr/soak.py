#!/usr/bin/env python3
"""20-minute combined production + lab RSS soak sampler for Gate 3.

Isolated from deck/soak_sample.py. Samples /proc VmRSS across production deck
daemons and lab RTL-SDR workers, checks dmesg for OOM kills if accessible,
and writes structured JSON to deck/lab/rtl_sdr/out/latest_soak.json.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set

try:
    from . import DEFAULT_OUT_DIR, RSS_BUDGET_MB
    from .usb_env import sample_pipeline_rss
    from ..gates import DEFAULT_PRODUCTION_RESTART_PROCESSES
    from ..runtime import write_json_atomic as _runtime_write_json_atomic
    from ..validation import (
        argparse_int,
        argparse_non_negative_float,
        argparse_positive_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _pkg_dir = Path(__file__).resolve().parent
    _lab_dir = _pkg_dir.parent
    _repo_root = _lab_dir.parent.parent
    if str(_repo_root) not in sys.path:
        sys.path.append(str(_repo_root))
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    if str(_pkg_dir) not in sys.path:
        sys.path.insert(0, str(_pkg_dir))
    from __init__ import DEFAULT_OUT_DIR, RSS_BUDGET_MB  # type: ignore
    from usb_env import sample_pipeline_rss  # type: ignore
    from deck.lab.gates import DEFAULT_PRODUCTION_RESTART_PROCESSES  # type: ignore
    from runtime import write_json_atomic as _runtime_write_json_atomic  # type: ignore
    from validation import (  # type: ignore
        argparse_int,
        argparse_non_negative_float,
        argparse_positive_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )


_OOM_RE = re.compile(r"(out of memory|oom-killer|killed process)", re.IGNORECASE)
_MAX_REPORTED_OOM_EVENTS = 20


def _check_dmesg_oom() -> Dict[str, Any]:
    try:
        proc = subprocess.run(["dmesg"], capture_output=True, text=True, timeout=3, check=False)
        if proc.returncode != 0:
            return {"accessible": False, "oom_events": [], "oom_count": 0}
        hits = [line.strip() for line in proc.stdout.splitlines() if _OOM_RE.search(line)]
        return {"accessible": True, "oom_events": hits, "oom_count": len(hits)}
    except (OSError, subprocess.SubprocessError):
        return {"accessible": False, "oom_events": [], "oom_count": 0}


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    _runtime_write_json_atomic(path, payload, dir_mode=0o700)


def _match_tracked_process(cmdline: str, proc_name: str) -> bool:
    """Return True if ``cmdline`` corresponds to tracked daemon ``proc_name``."""
    return bool(cmdline) and proc_name in cmdline


def _extract_sample_tracked_pids(
    sample: Mapping[str, Any],
    tracked_processes: Sequence[str],
) -> Dict[str, Set[int]]:
    """Extract per-process PID sets from ``tracked_pids`` or ``processes``."""
    result: Dict[str, Set[int]] = {proc: set() for proc in tracked_processes}
    missing_from_tracked: List[str] = list(tracked_processes)
    raw_tracked = sample.get("tracked_pids")
    if isinstance(raw_tracked, Mapping):
        missing_from_tracked = []
        for proc in tracked_processes:
            if proc not in raw_tracked:
                missing_from_tracked.append(proc)
                continue
            raw_val = raw_tracked.get(proc)
            if isinstance(raw_val, bool) or raw_val is None:
                continue
            if isinstance(raw_val, int):
                result[proc].add(raw_val)
            elif isinstance(raw_val, (list, tuple, set)):
                for item in raw_val:
                    if isinstance(item, int) and not isinstance(item, bool):
                        result[proc].add(item)
        if not missing_from_tracked:
            return result

    raw_procs = sample.get("processes")
    if isinstance(raw_procs, list):
        for entry in raw_procs:
            if not isinstance(entry, Mapping):
                continue
            pid = entry.get("pid")
            cmdline = str(entry.get("cmdline") or "")
            if not isinstance(pid, int) or isinstance(pid, bool):
                continue
            for proc in missing_from_tracked:
                if _match_tracked_process(cmdline, proc):
                    result[proc].add(pid)
    return result


def run_soak(
    samples_count: int = 21,
    interval_sec: float = 60.0,
    out_dir: Path = DEFAULT_OUT_DIR,
    rss_budget_mb: float = RSS_BUDGET_MB,
    sample_fn: Callable[[], Dict[str, Any]] = sample_pipeline_rss,
    oom_fn: Callable[[], Dict[str, Any]] = _check_dmesg_oom,
    sleep_fn: Callable[[float], None] = time.sleep,
    tracked_processes: Sequence[str] = DEFAULT_PRODUCTION_RESTART_PROCESSES,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> Dict[str, Any]:
    """Run an RSS soak test (default: 21 samples @ 60s = 20 minutes elapsed)."""
    samples_count = require_int(samples_count, "samples_count", min_value=1)
    interval_sec = require_non_negative_float(interval_sec, "interval_sec")
    rss_budget_mb = require_positive_float(rss_budget_mb, "rss_budget_mb")

    ts_start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    t0 = monotonic_fn()

    oom_pre = oom_fn()
    samples: List[Dict[str, Any]] = []
    peak_total_mb = 0.0
    peak_lab_mb = 0.0
    min_avail_mb: Optional[float] = None
    prev_pids: Dict[str, Set[int]] = {proc: set() for proc in tracked_processes}
    ever_seen: Dict[str, bool] = {proc: False for proc in tracked_processes}
    absent_at_start: Dict[str, bool] = {proc: False for proc in tracked_processes}
    pending_disappearances: Dict[str, int] = {proc: 0 for proc in tracked_processes}
    pending_spawn_pids: Dict[str, Set[int]] = {proc: set() for proc in tracked_processes}
    production_restarts: Dict[str, int] = {proc: 0 for proc in tracked_processes}

    for idx in range(max(1, samples_count)):
        if sample_fn is sample_pipeline_rss:
            s = sample_pipeline_rss(tracked_processes=tracked_processes)
        else:
            s = sample_fn()
        cur_tracked = _extract_sample_tracked_pids(s, tracked_processes)
        for proc in tracked_processes:
            current_pids = cur_tracked[proc]
            if idx == 0 and not current_pids:
                absent_at_start[proc] = True
            if not ever_seen[proc]:
                if current_pids:
                    ever_seen[proc] = True
                prev_pids[proc] = set(current_pids)
                continue

            added = current_pids - prev_pids[proc]
            removed = prev_pids[proc] - current_pids
            prev_pids[proc] = set(current_pids)

            transient_exits = removed & pending_spawn_pids[proc]
            if transient_exits:
                pending_spawn_pids[proc] -= transient_exits
                removed = removed - transient_exits

            direct = min(len(added), len(removed))
            if direct:
                production_restarts[proc] += direct
            unmatched_added = sorted(added)[direct:]
            rem_removed = len(removed) - direct

            if unmatched_added:
                closed = min(len(unmatched_added), pending_disappearances[proc])
                if closed:
                    production_restarts[proc] += closed
                    pending_disappearances[proc] -= closed
                    unmatched_added = unmatched_added[closed:]
                if unmatched_added:
                    pending_spawn_pids[proc].update(unmatched_added)

            if rem_removed:
                closed = min(rem_removed, len(pending_spawn_pids[proc]))
                if closed:
                    production_restarts[proc] += closed
                    for pid in sorted(pending_spawn_pids[proc])[:closed]:
                        pending_spawn_pids[proc].remove(pid)
                    rem_removed -= closed
                if rem_removed:
                    pending_disappearances[proc] += rem_removed

        samples.append({
            "ts": s["ts"],
            "production_rss_mb": s["production_rss_mb"],
            "lab_rss_mb": s["lab_rss_mb"],
            "total_rss_mb": s["total_rss_mb"],
            "mem_available_mb": s["mem_available_mb"],
            "process_count": s["process_count"],
            "tracked_pids": {
                proc: sorted(cur_tracked[proc]) for proc in tracked_processes
            },
        })
        peak_total_mb = max(peak_total_mb, float(s["total_rss_mb"]))
        peak_lab_mb = max(peak_lab_mb, float(s["lab_rss_mb"]))
        if s["mem_available_mb"] is not None:
            avail = float(s["mem_available_mb"])
            min_avail_mb = avail if min_avail_mb is None else min(min_avail_mb, avail)
        if idx + 1 < samples_count:
            sleep_fn(interval_sec)

    oom_post = oom_fn()
    dmesg_accessible = bool(oom_pre.get("accessible")) and bool(oom_post.get("accessible"))
    pre_events = list(oom_pre.get("oom_events") or [])
    post_events = list(oom_post.get("oom_events") or [])
    pre_count = int(oom_pre["oom_count"]) if oom_pre.get("oom_count") is not None else len(pre_events)
    post_count = int(oom_post["oom_count"]) if oom_post.get("oom_count") is not None else len(post_events)

    if dmesg_accessible:
        remaining = Counter(pre_events)
        new_oom_all: List[str] = []
        for event in post_events:
            if remaining[event] > 0:
                remaining[event] -= 1
            else:
                new_oom_all.append(event)
        count_delta = max(0, post_count - pre_count)
        new_oom_count = max(len(new_oom_all), count_delta)
        new_oom = new_oom_all[-_MAX_REPORTED_OOM_EVENTS:] if new_oom_all else []
    else:
        new_oom_count = 0
        new_oom = []

    elapsed_sec = round(monotonic_fn() - t0, 2)
    duration_nominal_sec = round(max(0, samples_count - 1) * interval_sec, 2)
    restarted_processes = [
        proc for proc in tracked_processes if production_restarts[proc] > 0
    ]
    dead_processes = [
        proc
        for proc in tracked_processes
        if ever_seen[proc] and (not prev_pids[proc] or pending_disappearances[proc] > 0)
    ]
    absent_processes = [
        proc for proc in tracked_processes if not ever_seen[proc]
    ]
    late_started_processes = [
        proc for proc in tracked_processes if ever_seen[proc] and absent_at_start[proc]
    ]
    total_restarts = sum(production_restarts.values())

    fail_reasons: List[str] = []
    if peak_total_mb >= rss_budget_mb:
        fail_reasons.append(
            f"peak total RSS {round(peak_total_mb, 2)} MB >= {rss_budget_mb} MB budget"
        )
    if new_oom_count > 0:
        fail_reasons.append(f"{new_oom_count} new OOM event(s) detected")
    if total_restarts > 0:
        fail_reasons.append(
            f"{total_restarts} production daemon restart(s) detected ({', '.join(restarted_processes)})"
        )
    if dead_processes:
        fail_reasons.append(
            f"{len(dead_processes)} production daemon(s) died during soak ({', '.join(dead_processes)})"
        )
    if late_started_processes:
        fail_reasons.append(
            f"{len(late_started_processes)} production daemon(s) absent at soak start and started late ({', '.join(late_started_processes)})"
        )

    inconclusive_reasons: List[str] = []
    if not dmesg_accessible:
        inconclusive_reasons.append("dmesg not accessible; cannot verify zero OOM events")
    if peak_lab_mb <= 0.0:
        inconclusive_reasons.append("no active RTL-SDR lab process observed (peak_lab_rss_mb=0.0)")
    if absent_processes:
        inconclusive_reasons.append(
            f"production daemon(s) never observed during soak ({', '.join(absent_processes)})"
        )

    if fail_reasons:
        status = "FAIL"
        reason = "; ".join(fail_reasons + inconclusive_reasons)
    elif inconclusive_reasons:
        status = "INCONCLUSIVE"
        reason = "; ".join(inconclusive_reasons)
    else:
        status = "PASS"
        reason = (
            "soak completed within RSS budget with active lab process, "
            "zero OOM events, and zero production daemon restarts"
        )

    report: Dict[str, Any] = {
        "schema_version": 1,
        "ts_start": ts_start,
        "ts_end": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "status": status,
        "reason": reason,
        "rss_budget_mb": rss_budget_mb,
        "peak_total_rss_mb": round(peak_total_mb, 2),
        "peak_lab_rss_mb": round(peak_lab_mb, 2),
        "min_mem_available_mb": round(min_avail_mb, 2) if min_avail_mb is not None else None,
        "samples_count": len(samples),
        "interval_sec": interval_sec,
        "duration_nominal_sec": duration_nominal_sec,
        "elapsed_sec": elapsed_sec,
        "dmesg_accessible": dmesg_accessible,
        "new_oom_count": new_oom_count,
        "new_oom_events": new_oom,
        "production_restarts": production_restarts,
        "restarted_processes": restarted_processes,
        "dead_processes": dead_processes,
        "absent_processes": absent_processes,
        "late_started_processes": late_started_processes,
        "samples": samples,
    }

    out_path = Path(out_dir)
    soak_file = out_path / f"soak_{ts_slug}.json"
    latest_file = out_path / "latest_soak.json"
    _atomic_write_json(soak_file, report)
    _atomic_write_json(latest_file, report)
    report["soak_file"] = str(soak_file)
    report["latest_file"] = str(latest_file)
    return report


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="20-minute RSS & OOM soak monitor for RTL-SDR lab Gate 3.")
    p.add_argument(
        "--samples",
        type=argparse_int(min_value=1, name="samples"),
        default=21,
        help="Number of RSS samples (default: 21 = 20 min @ 60s).",
    )
    p.add_argument(
        "--interval",
        type=argparse_non_negative_float,
        default=60.0,
        help="Seconds between samples (default: 60.0).",
    )
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Output directory for soak reports.")
    p.add_argument(
        "--rss-budget-mb",
        type=argparse_positive_float,
        default=RSS_BUDGET_MB,
        help="Total RSS budget in MB (default: 350).",
    )
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_soak(
        samples_count=args.samples,
        interval_sec=args.interval,
        out_dir=args.out_dir,
        rss_budget_mb=args.rss_budget_mb,
    )
    total_restarts = sum((report.get("production_restarts") or {}).values())
    print(
        f"[RTL-LAB SOAK] status={report['status']} peak_total={report['peak_total_rss_mb']}MB "
        f"(budget={report['rss_budget_mb']}MB) peak_lab={report['peak_lab_rss_mb']}MB "
        f"dmesg_accessible={report['dmesg_accessible']} oom={report['new_oom_count']} "
        f"restarts={total_restarts} "
        f"reason={report['reason']!r} report={report['soak_file']}"
    )
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
