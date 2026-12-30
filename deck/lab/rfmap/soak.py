#!/usr/bin/env python3
"""20-minute combined production + RFMap lab RSS, OOM, and restart soak runner for Gate 3.

Isolated inside ``deck/lab/rfmap/``. Samples ``/proc`` VmRSS across production
Ghost Deck daemons (``PRODUCTION_PROC_PATTERNS``) and RFMap lab workers
(``LAB_PROC_PATTERNS``), tracks PIDs for ``DEFAULT_PRODUCTION_RESTART_PROCESSES``
(``deck_server.py``, ``rf_collector.py``, ``lte_watch.py``) across soak
intervals, checks ``dmesg`` before and after the soak loop for new OOM events,
and atomically writes timestamped ``soak_<timestamp>.json`` and
``latest_soak.json`` under ``--out-dir`` (defaulting to ``DEFAULT_OUT_DIR``).

Guardrails:
- OFFLINE-FIRST: Python 3 standard library only; zero external dependencies and
  zero network calls.
- ISOLATED: Writes only under ``/data/local/lab/rfmap/`` (or ``--out-dir``) and
  never modifies production files.
"""

from __future__ import annotations

import argparse
import glob
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Union

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.gates import DEFAULT_PRODUCTION_RESTART_PROCESSES
from deck.lab.rfmap import (
    DEFAULT_OUT_DIR,
    DEFAULT_SOAK_REPORT_PATH,
    LAB_PROC_PATTERNS,
    PRODUCTION_PROC_PATTERNS,
    RSS_BUDGET_MB,
)
from deck.lab.runtime import utc_iso, write_json_atomic

try:
    from deck.lab.validation import (
        argparse_positive_float,
        require_int,
        require_positive_float,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = Path(__file__).resolve().parent.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    from validation import (  # type: ignore
        argparse_positive_float,
        require_int,
        require_positive_float,
    )

_OOM_RE = re.compile(r"(out of memory|oom-killer|killed process)", re.IGNORECASE)


def _check_dmesg_oom() -> Dict[str, Any]:
    """Inspect kernel dmesg output for OOM killer activity if accessible."""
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
        hits = [line.strip() for line in proc.stdout.splitlines() if _OOM_RE.search(line)]
        return {"accessible": True, "oom_events": hits[-20:]}
    except (OSError, subprocess.SubprocessError):
        return {"accessible": False, "oom_events": []}


def _match_tracked_process(cmdline: str, proc_name: str) -> bool:
    """Return True if ``cmdline`` corresponds to tracked daemon ``proc_name``."""
    return bool(cmdline) and proc_name in cmdline


def sample_pipeline_rss(
    proc_root: Union[str, Path] = "/proc",
    extra_pids: Optional[Iterable[int]] = None,
    tracked_processes: Sequence[str] = DEFAULT_PRODUCTION_RESTART_PROCESSES,
) -> Dict[str, Any]:
    """Measure VmRSS (MiB) of production daemons and RFMap lab processes in ``/proc``."""
    proc_path = Path(proc_root)
    extra_pid_set = {int(p) for p in (extra_pids or []) if p}
    prod_kb = 0
    lab_kb = 0
    processes: List[Dict[str, Any]] = []
    tracked_pids: Dict[str, List[int]] = {proc: [] for proc in tracked_processes}

    for cmdline_file in glob.glob(str(proc_path / "[0-9]*" / "cmdline")):
        pid_str = Path(cmdline_file).parent.name
        if not pid_str.isdigit():
            continue
        pid = int(pid_str)
        try:
            cl = (
                Path(cmdline_file)
                .read_text(encoding="utf-8", errors="replace")
                .replace("\0", " ")
                .strip()
            )
        except OSError:
            continue

        matched_tracked = [
            proc for proc in tracked_processes if _match_tracked_process(cl, proc)
        ]
        is_prod = bool(matched_tracked) or any(
            pat in cl for pat in PRODUCTION_PROC_PATTERNS
        )
        is_lab = (pid in extra_pid_set) or any(pat in cl for pat in LAB_PROC_PATTERNS)
        if not (is_prod or is_lab):
            continue

        for proc in matched_tracked:
            tracked_pids[proc].append(pid)

        try:
            status_txt = (proc_path / pid_str / "status").read_text(
                encoding="utf-8", errors="replace"
            )
            rss_kb = 0
            for line in status_txt.splitlines():
                if line.startswith("VmRSS:"):
                    rss_kb = int(line.split()[1])
                    break
        except (OSError, ValueError, IndexError):
            continue

        role = "lab" if is_lab and not is_prod else "production"
        if role == "lab":
            lab_kb += rss_kb
        else:
            prod_kb += rss_kb
        processes.append(
            {
                "pid": pid,
                "role": role,
                "rss_kb": rss_kb,
                "cmdline": cl[:120],
            }
        )

    for proc in tracked_pids:
        tracked_pids[proc] = sorted(set(tracked_pids[proc]))

    mem_avail_mb: Optional[float] = None
    try:
        meminfo = (proc_path / "meminfo").read_text(encoding="utf-8", errors="replace")
        for line in meminfo.splitlines():
            if line.startswith("MemAvailable:"):
                mem_avail_mb = round(int(line.split()[1]) / 1024.0, 2)
                break
    except (OSError, ValueError, IndexError):
        pass

    total_kb = prod_kb + lab_kb
    return {
        "ts": utc_iso(),
        "production_rss_mb": round(prod_kb / 1024.0, 2),
        "lab_rss_mb": round(lab_kb / 1024.0, 2),
        "total_rss_mb": round(total_kb / 1024.0, 2),
        "mem_available_mb": mem_avail_mb,
        "process_count": len(processes),
        "processes": processes,
        "tracked_pids": tracked_pids,
    }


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
                if _match_tracked_process(cmdline, proc):
                    result[proc].add(pid)
    return result


def run_soak(
    samples_count: int = 21,
    interval_sec: float = 60.0,
    out_dir: Union[str, Path] = DEFAULT_OUT_DIR,
    rss_budget_mb: float = RSS_BUDGET_MB,
    sample_fn: Callable[[], Dict[str, Any]] = sample_pipeline_rss,
    oom_fn: Callable[[], Dict[str, Any]] = _check_dmesg_oom,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    tracked_processes: Sequence[str] = DEFAULT_PRODUCTION_RESTART_PROCESSES,
) -> Dict[str, Any]:
    """Run an RFMap RSS, OOM, and daemon-restart soak (default: 21 samples @ 60s = 20m)."""
    count = require_int(samples_count, "samples_count", min_value=1)
    interval_sec = require_positive_float(interval_sec, "interval_sec")
    rss_budget_mb = require_positive_float(rss_budget_mb, "rss_budget_mb")

    ts_start = utc_iso()
    ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    t0 = monotonic_fn()

    oom_pre = oom_fn()
    pre_oom_events = list(oom_pre.get("oom_events") or [])

    samples: List[Dict[str, Any]] = []
    peak_total_mb = 0.0
    peak_lab_mb = 0.0
    min_avail_mb: Optional[float] = None

    prev_pids: Dict[str, Set[int]] = {proc: set() for proc in tracked_processes}
    ever_seen: Dict[str, bool] = {proc: False for proc in tracked_processes}
    pending_disappearances: Dict[str, int] = {proc: 0 for proc in tracked_processes}
    pending_spawn_pids: Dict[str, Set[int]] = {proc: set() for proc in tracked_processes}
    production_restarts: Dict[str, int] = {proc: 0 for proc in tracked_processes}

    for idx in range(count):
        s = sample_fn()
        cur_tracked = _extract_sample_tracked_pids(s, tracked_processes)
        for proc in tracked_processes:
            current_pids = cur_tracked[proc]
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

        total_rss = float(s["total_rss_mb"])
        lab_rss = float(s["lab_rss_mb"])
        mem_avail = s.get("mem_available_mb")
        samples.append(
            {
                "ts": s.get("ts") or utc_iso(),
                "production_rss_mb": float(s["production_rss_mb"]),
                "lab_rss_mb": lab_rss,
                "total_rss_mb": total_rss,
                "mem_available_mb": mem_avail,
                "process_count": int(s.get("process_count", len(s.get("processes", [])))),
                "tracked_pids": {
                    proc: sorted(cur_tracked[proc]) for proc in tracked_processes
                },
            }
        )
        peak_total_mb = max(peak_total_mb, total_rss)
        peak_lab_mb = max(peak_lab_mb, lab_rss)
        if mem_avail is not None:
            avail = float(mem_avail)
            min_avail_mb = avail if min_avail_mb is None else min(min_avail_mb, avail)
        if idx + 1 < count:
            sleep_fn(interval_sec)

    oom_post = oom_fn()
    post_oom_events = list(oom_post.get("oom_events") or [])
    new_oom = [e for e in post_oom_events if e not in pre_oom_events]

    elapsed_sec = round(max(0.0, monotonic_fn() - t0), 2)
    duration_nominal_sec = round(max(0, count - 1) * float(interval_sec), 2)
    restarted_processes = [
        proc for proc in tracked_processes if production_restarts[proc] > 0
    ]
    total_restarts = sum(production_restarts.values())

    passed = (
        0.0 < peak_total_mb < rss_budget_mb
        and len(new_oom) == 0
        and total_restarts == 0
    )

    report: Dict[str, Any] = {
        "schema_version": 1,
        "ts_start": ts_start,
        "ts_end": utc_iso(),
        "status": "PASS" if passed else "FAIL",
        "rss_budget_mb": rss_budget_mb,
        "peak_total_rss_mb": round(peak_total_mb, 2),
        "peak_lab_rss_mb": round(peak_lab_mb, 2),
        "min_mem_available_mb": (
            round(min_avail_mb, 2) if min_avail_mb is not None else None
        ),
        "samples_count": len(samples),
        "interval_sec": float(interval_sec),
        "duration_nominal_sec": duration_nominal_sec,
        "elapsed_sec": elapsed_sec,
        "dmesg_accessible": bool(oom_post.get("accessible", False)),
        "new_oom_events": new_oom,
        "production_restarts": production_restarts,
        "restarted_processes": restarted_processes,
        "samples": samples,
    }

    out_path = Path(out_dir)
    soak_file = out_path / f"soak_{ts_slug}.json"
    latest_file = out_path / DEFAULT_SOAK_REPORT_PATH.name
    write_json_atomic(soak_file, report, dir_mode=0o700)
    write_json_atomic(latest_file, report, dir_mode=0o700)
    report["soak_file"] = str(soak_file)
    report["latest_file"] = str(latest_file)
    return report


def _argparse_bounded_int(*, min_value: int, name: str) -> Callable[[str], int]:
    """Return an argparse ``type=`` converter enforcing integer >= ``min_value``."""

    def _convert(raw: str) -> int:
        try:
            return require_int(raw, name, min_value=min_value, clamp=False)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    return _convert


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="20-minute RSS, OOM, and daemon-restart soak monitor for RFMap lab Gate 3."
    )
    p.add_argument(
        "--samples",
        type=_argparse_bounded_int(min_value=1, name="samples"),
        default=21,
        help="Number of RSS samples (default: 21 = 20 min @ 60s).",
    )
    p.add_argument(
        "--interval",
        type=argparse_positive_float,
        default=60.0,
        help="Seconds between samples (default: 60.0).",
    )
    p.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Output directory for soak reports.",
    )
    p.add_argument(
        "--rss-budget-mb",
        type=argparse_positive_float,
        default=RSS_BUDGET_MB,
        help="Combined production + lab RSS budget in MB (default: 350).",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit full JSON soak report to stdout.",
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
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        total_restarts = sum(report["production_restarts"].values())
        print(
            f"[RFMAP-LAB SOAK] status={report['status']} "
            f"peak_total={report['peak_total_rss_mb']}MB "
            f"(budget={report['rss_budget_mb']}MB) "
            f"oom={len(report['new_oom_events'])} "
            f"restarts={total_restarts} "
            f"report={report['soak_file']}"
        )
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
