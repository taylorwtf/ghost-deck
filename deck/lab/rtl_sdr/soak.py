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
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Union

try:
    from . import DEFAULT_OUT_DIR, RSS_BUDGET_MB
    from .usb_env import sample_pipeline_rss
    from ..gates import DEFAULT_PRODUCTION_RESTART_PROCESSES
    from ..runtime import write_json_atomic as _runtime_write_json_atomic
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _repo_root = Path(__file__).resolve().parent.parent.parent.parent
    if str(_repo_root) not in sys.path:
        sys.path.insert(0, str(_repo_root))
    from deck.lab.gates import DEFAULT_PRODUCTION_RESTART_PROCESSES  # type: ignore
    from deck.lab.rtl_sdr import DEFAULT_OUT_DIR, RSS_BUDGET_MB  # type: ignore
    from deck.lab.rtl_sdr.usb_env import sample_pipeline_rss  # type: ignore
    from deck.lab.runtime import write_json_atomic as _runtime_write_json_atomic  # type: ignore


_OOM_RE = re.compile(r"(out of memory|oom-killer|killed process)", re.IGNORECASE)


def _check_dmesg_oom() -> Dict[str, Any]:
    try:
        proc = subprocess.run(["dmesg"], capture_output=True, text=True, timeout=3, check=False)
        if proc.returncode != 0:
            return {"accessible": False, "oom_events": []}
        hits = [line.strip() for line in proc.stdout.splitlines() if _OOM_RE.search(line)]
        return {"accessible": True, "oom_events": hits[-20:]}
    except (OSError, subprocess.SubprocessError):
        return {"accessible": False, "oom_events": []}


def _read_vmstat_oom_kill(proc_root: Union[str, Path] = "/proc") -> Optional[int]:
    """Read the ``oom_kill`` counter from ``<proc_root>/vmstat``, or ``None``."""
    vmstat_path = Path(proc_root) / "vmstat"
    try:
        text = vmstat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "oom_kill":
            try:
                return int(parts[1])
            except ValueError:
                return None
    return None


def _extract_sample_tracked_pids(
    sample: Mapping[str, Any],
    tracked_processes: Sequence[str],
) -> Dict[str, Set[int]]:
    """Extract per-process PID sets from ``tracked_pids`` or ``processes``."""
    result: Dict[str, Set[int]] = {proc: set() for proc in tracked_processes}
    raw_tracked = sample.get("tracked_pids")
    if isinstance(raw_tracked, Mapping):
        for proc in tracked_processes:
            raw_val = raw_tracked.get(proc)
            if isinstance(raw_val, bool) or raw_val is None:
                continue
            if isinstance(raw_val, int):
                result[proc].add(raw_val)
            elif isinstance(raw_val, (list, tuple, set)):
                for item in raw_val:
                    if isinstance(item, int) and not isinstance(item, bool):
                        result[proc].add(item)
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
            for proc in tracked_processes:
                if cmdline and proc in cmdline:
                    result[proc].add(pid)
    return result


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    _runtime_write_json_atomic(path, payload, dir_mode=0o700)


def run_soak(
    samples_count: int = 21,
    interval_sec: float = 60.0,
    out_dir: Path = DEFAULT_OUT_DIR,
    rss_budget_mb: float = RSS_BUDGET_MB,
    sample_fn: Callable[[], Dict[str, Any]] = sample_pipeline_rss,
    oom_fn: Callable[[], Dict[str, Any]] = _check_dmesg_oom,
    sleep_fn: Callable[[float], None] = time.sleep,
    tracked_processes: Sequence[str] = DEFAULT_PRODUCTION_RESTART_PROCESSES,
    proc_root: Union[str, Path] = "/proc",
) -> Dict[str, Any]:
    """Run an RSS soak test (default: 21 samples @ 60s = 20 minutes elapsed)."""
    ts_start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    t0 = time.monotonic()

    oom_pre = oom_fn()
    pre_oom_events = list(oom_pre.get("oom_events") or [])
    vmstat_oom_pre = _read_vmstat_oom_kill(proc_root)

    samples: List[Dict[str, Any]] = []
    peak_total_mb = 0.0
    peak_lab_mb = 0.0
    peak_production_mb = 0.0
    min_avail_mb: Optional[float] = None

    last_seen_pids: Dict[str, Set[int]] = {proc: set() for proc in tracked_processes}
    production_restarts: Dict[str, int] = {proc: 0 for proc in tracked_processes}
    absent_in_any_sample: Set[str] = set()
    died_during_soak: Set[str] = set()

    count = max(1, int(samples_count))
    for idx in range(count):
        s = sample_fn()
        cur_tracked = _extract_sample_tracked_pids(s, tracked_processes)
        for proc in tracked_processes:
            current_pids = cur_tracked[proc]
            prev_pids = last_seen_pids[proc]
            if not current_pids:
                absent_in_any_sample.add(proc)
                if prev_pids:
                    died_during_soak.add(proc)
                continue
            if prev_pids and (current_pids - prev_pids) and (prev_pids - current_pids):
                production_restarts[proc] += 1
            last_seen_pids[proc] = set(current_pids)

        prod_rss = float(s["production_rss_mb"])
        lab_rss = float(s["lab_rss_mb"])
        total_rss = float(s["total_rss_mb"])
        samples.append({
            "ts": s["ts"],
            "production_rss_mb": prod_rss,
            "lab_rss_mb": lab_rss,
            "total_rss_mb": total_rss,
            "mem_available_mb": s["mem_available_mb"],
            "process_count": s["process_count"],
            "tracked_pids": {
                proc: sorted(cur_tracked[proc]) for proc in tracked_processes
            },
        })
        peak_production_mb = max(peak_production_mb, prod_rss)
        peak_total_mb = max(peak_total_mb, total_rss)
        peak_lab_mb = max(peak_lab_mb, lab_rss)
        if s["mem_available_mb"] is not None:
            avail = float(s["mem_available_mb"])
            min_avail_mb = avail if min_avail_mb is None else min(min_avail_mb, avail)
        if idx + 1 < count:
            sleep_fn(interval_sec)

    oom_post = oom_fn()
    vmstat_oom_post = _read_vmstat_oom_kill(proc_root)
    dmesg_accessible = bool(oom_pre.get("accessible", False)) and bool(
        oom_post.get("accessible", False)
    )
    post_oom_events = list(oom_post.get("oom_events") or [])
    if dmesg_accessible:
        oom_source = "dmesg"
        oom_verified = True
        new_oom = [e for e in post_oom_events if e not in pre_oom_events]
    elif vmstat_oom_pre is not None and vmstat_oom_post is not None:
        oom_source = "vmstat"
        oom_verified = True
        new_oom = []
    else:
        oom_source = "none"
        oom_verified = False
        new_oom = []

    if (
        vmstat_oom_pre is not None
        and vmstat_oom_post is not None
        and vmstat_oom_post > vmstat_oom_pre
    ):
        delta = vmstat_oom_post - vmstat_oom_pre
        new_oom.append(
            f"vmstat oom_kill increased by {delta} ({vmstat_oom_pre} -> {vmstat_oom_post})"
        )

    elapsed_sec = round(time.monotonic() - t0, 2)
    duration_nominal_sec = round(max(0, count - 1) * interval_sec, 2)
    restarted_processes = [
        proc for proc in tracked_processes if production_restarts[proc] > 0
    ]
    missing_processes = [
        proc for proc in tracked_processes if proc in absent_in_any_sample
    ]
    dead_processes = [
        proc for proc in tracked_processes if proc in died_during_soak
    ]
    total_restarts = sum(production_restarts.values())

    passed = (
        0.0 < peak_total_mb < rss_budget_mb
        and peak_lab_mb > 0.0
        and peak_production_mb > 0.0
        and oom_verified
        and len(new_oom) == 0
        and total_restarts == 0
        and len(missing_processes) == 0
        and len(dead_processes) == 0
    )
    report: Dict[str, Any] = {
        "schema_version": 1,
        "ts_start": ts_start,
        "ts_end": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "status": "PASS" if passed else "FAIL",
        "rss_budget_mb": rss_budget_mb,
        "peak_total_rss_mb": round(peak_total_mb, 2),
        "peak_lab_rss_mb": round(peak_lab_mb, 2),
        "peak_production_rss_mb": round(peak_production_mb, 2),
        "min_mem_available_mb": round(min_avail_mb, 2) if min_avail_mb is not None else None,
        "samples_count": len(samples),
        "interval_sec": interval_sec,
        "duration_nominal_sec": duration_nominal_sec,
        "elapsed_sec": elapsed_sec,
        "dmesg_accessible": dmesg_accessible,
        "oom_source": oom_source,
        "oom_verified": oom_verified,
        "new_oom_events": new_oom,
        "production_restarts": production_restarts,
        "restarted_processes": restarted_processes,
        "missing_processes": missing_processes,
        "dead_processes": dead_processes,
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
    p.add_argument("--samples", type=int, default=21, help="Number of RSS samples (default: 21 = 20 min @ 60s).")
    p.add_argument("--interval", type=float, default=60.0, help="Seconds between samples (default: 60.0).")
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR, help="Output directory for soak reports.")
    p.add_argument("--rss-budget-mb", type=float, default=RSS_BUDGET_MB, help="Total RSS budget in MB (default: 350).")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_soak(
        samples_count=args.samples,
        interval_sec=args.interval,
        out_dir=args.out_dir,
        rss_budget_mb=args.rss_budget_mb,
    )
    print(
        f"[RTL-LAB SOAK] status={report['status']} peak_total={report['peak_total_rss_mb']}MB "
        f"(budget={report['rss_budget_mb']}MB) oom={len(report['new_oom_events'])} "
        f"report={report['soak_file']}"
    )
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
