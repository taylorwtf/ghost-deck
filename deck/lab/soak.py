#!/usr/bin/env python3
"""Shared stdlib-only soak runner for Ghost Deck lab modules.

Generalizes ``deck/lab/rtl_sdr/soak.py`` and reuses ``deck/lab/runtime.py``
(``measure_pipeline_rss_mb`` and ``write_json_atomic``) to provide a consistent
soak execution primitive across ``deck/lab/``:

- Samples combined production + lab ``/proc`` VmRSS and ``MemAvailable``
- Scans ``dmesg`` pre/post for new kernel OOM events
- Invokes optional per-tick module callbacks to collect domain telemetry
- Evaluates RSS budget, duration, OOM-free execution, and optional counter limits
- Atomically writes timestamped ``soak_<UTC>.json`` and ``latest_soak.json``

Guardrails:
- OFFLINE-FIRST: Python 3 standard library only; zero external dependencies and
  zero outbound network calls.
- ZERO-MOCK: Never fabricates RSS, OOM, or domain telemetry values.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

try:
    from deck.lab.runtime import (
        measure_pipeline_rss_mb,
        utc_iso,
        write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import (  # type: ignore
        measure_pipeline_rss_mb,
        utc_iso,
        write_json_atomic,
    )


DEFAULT_RSS_BUDGET_MB = 350.0
DEFAULT_SOAK_INTERVAL_SEC = 60.0

DEFAULT_PRODUCTION_PROC_PATTERNS: Tuple[str, ...] = (
    "deck_server",
    "rf_collector",
    "rf_watchdog",
    "lte_watch",
    "lte_decode",
    "qcsuper",
    "usb_pull",
    "talk_ptt",
    "modem_log",
    "gnss_log",
)

_OOM_RE = re.compile(r"(out of memory|oom-killer|killed process)", re.IGNORECASE)

CommandRunner = Callable[[Sequence[str], float], Tuple[int, str, str]]


def read_mem_available_mb(proc_root: Union[str, os.PathLike[str]] = "/proc") -> Optional[float]:
    """Read ``MemAvailable`` in MiB from ``<proc_root>/meminfo``, or None if unreadable."""
    meminfo_path = Path(proc_root) / "meminfo"
    try:
        text = meminfo_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                return round(int(parts[1]) / 1024.0, 2)
    return None


def sample_combined_rss(
    *,
    proc_root: Union[str, os.PathLike[str]] = "/proc",
    production_patterns: Sequence[str] = DEFAULT_PRODUCTION_PROC_PATTERNS,
    lab_patterns: Sequence[str] = (),
) -> Dict[str, Any]:
    """Sample combined production + lab RSS (MiB) and system ``MemAvailable``."""
    prod_mb, prod_procs = measure_pipeline_rss_mb(
        proc_root=proc_root,
        patterns=production_patterns,
    )
    lab_mb, lab_procs = measure_pipeline_rss_mb(
        proc_root=proc_root,
        patterns=lab_patterns,
    )
    # Deduplicate processes matched by both production and lab patterns (including self).
    all_patterns = tuple(dict.fromkeys((*production_patterns, *lab_patterns)))
    total_mb, total_procs = measure_pipeline_rss_mb(
        proc_root=proc_root,
        patterns=all_patterns,
    )
    return {
        "ts": utc_iso(),
        "production_rss_mb": prod_mb,
        "lab_rss_mb": lab_mb,
        "total_rss_mb": total_mb,
        "mem_available_mb": read_mem_available_mb(proc_root=proc_root),
        "process_count": len(total_procs),
        "processes": total_procs,
        "production_process_count": len(prod_procs),
        "lab_process_count": len(lab_procs),
    }


def _default_dmesg_cmd(cmd: Sequence[str], timeout: float) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def check_dmesg_oom(
    *,
    run_cmd: Optional[CommandRunner] = None,
    timeout: float = 3.0,
) -> Dict[str, Any]:
    """Scan ``dmesg`` for kernel OOM killer events if accessible."""
    runner = _default_dmesg_cmd if run_cmd is None else run_cmd
    try:
        rc, stdout, _ = runner(["dmesg"], timeout)
    except Exception:
        return {"accessible": False, "oom_events": []}
    if rc != 0:
        return {"accessible": False, "oom_events": []}
    hits = [line.strip() for line in stdout.splitlines() if _OOM_RE.search(line)]
    return {"accessible": True, "oom_events": hits[-20:]}


def _sleep_with_stop(
    seconds: float,
    stop_event: Optional[threading.Event],
    sleep_fn: Callable[[float], None],
) -> None:
    if seconds <= 0:
        return
    if stop_event is not None and sleep_fn is time.sleep:
        stop_event.wait(seconds)
    else:
        sleep_fn(seconds)


def run_soak(
    *,
    out_dir: Union[str, Path],
    duration_sec: Optional[float] = None,
    samples_count: Optional[int] = None,
    interval_sec: float = DEFAULT_SOAK_INTERVAL_SEC,
    min_duration_sec: Optional[float] = None,
    rss_budget_mb: float = DEFAULT_RSS_BUDGET_MB,
    proc_root: Union[str, os.PathLike[str]] = "/proc",
    production_patterns: Sequence[str] = DEFAULT_PRODUCTION_PROC_PATTERNS,
    lab_patterns: Sequence[str] = (),
    sample_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    oom_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    on_tick: Optional[Callable[[int, float], Optional[Dict[str, Any]]]] = None,
    clock_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
    stop_event: Optional[threading.Event] = None,
    counter_limits: Optional[Mapping[str, Union[int, float]]] = None,
    extra_fields: Optional[Mapping[str, Any]] = None,
    use_nominal_duration: bool = True,
    write_files: bool = True,
) -> Dict[str, Any]:
    """Run a bounded soak loop, sampling RSS, OOM events, and optional module ticks.

    Writes timestamped ``soak_<UTC>.json`` and ``latest_soak.json`` atomically to
    ``out_dir`` via ``deck.lab.runtime.write_json_atomic``.
    """
    if interval_sec < 0:
        raise ValueError("interval_sec must be >= 0")

    if samples_count is None:
        if duration_sec is None:
            planned_samples = 21
        elif duration_sec <= 0 or interval_sec <= 0:
            planned_samples = 1
        else:
            planned_samples = max(1, int(duration_sec // interval_sec) + 1)
    else:
        planned_samples = max(1, int(samples_count))

    effective_sample_fn: Callable[[], Dict[str, Any]] = (
        sample_fn
        if sample_fn is not None
        else lambda: sample_combined_rss(
            proc_root=proc_root,
            production_patterns=production_patterns,
            lab_patterns=lab_patterns,
        )
    )
    effective_oom_fn: Callable[[], Dict[str, Any]] = (
        oom_fn if oom_fn is not None else check_dmesg_oom
    )

    ts_start = utc_iso()
    ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    t0 = clock_fn()

    oom_pre = effective_oom_fn()
    samples: List[Dict[str, Any]] = []
    peak_total_mb = 0.0
    peak_lab_mb = 0.0
    min_avail_mb: Optional[float] = None
    stopped_early = False

    for idx in range(planned_samples):
        if stop_event is not None and stop_event.is_set():
            stopped_early = True
            break

        s = effective_sample_fn()
        tick_elapsed = round(max(0.0, clock_fn() - t0), 2)
        sample_entry: Dict[str, Any] = {
            "tick": idx,
            "elapsed_sec": tick_elapsed,
            "ts": s.get("ts") or utc_iso(),
            "production_rss_mb": float(s.get("production_rss_mb") or 0.0),
            "lab_rss_mb": float(s.get("lab_rss_mb") or 0.0),
            "total_rss_mb": float(s.get("total_rss_mb") or 0.0),
            "mem_available_mb": s.get("mem_available_mb"),
            "process_count": int(s.get("process_count") or 0),
        }

        if on_tick is not None:
            tick_data = on_tick(idx, tick_elapsed)
            if isinstance(tick_data, dict):
                sample_entry["module"] = tick_data

        samples.append(sample_entry)
        peak_total_mb = max(peak_total_mb, sample_entry["total_rss_mb"])
        peak_lab_mb = max(peak_lab_mb, sample_entry["lab_rss_mb"])
        if sample_entry["mem_available_mb"] is not None:
            avail = float(sample_entry["mem_available_mb"])
            min_avail_mb = avail if min_avail_mb is None else min(min_avail_mb, avail)

        if idx + 1 < planned_samples:
            if stop_event is not None and stop_event.is_set():
                stopped_early = True
                break
            _sleep_with_stop(interval_sec, stop_event, sleep_fn)
            if stop_event is not None and stop_event.is_set():
                stopped_early = True
                break

    oom_post = effective_oom_fn()
    pre_events = list(oom_pre.get("oom_events") or [])
    post_events = list(oom_post.get("oom_events") or [])
    new_oom = [e for e in post_events if e not in pre_events]

    elapsed_sec = round(max(0.0, clock_fn() - t0), 2)
    completed_intervals = max(0, len(samples) - 1)
    duration_nominal_sec = round(completed_intervals * interval_sec, 2)
    effective_duration = (
        max(duration_nominal_sec, elapsed_sec) if use_nominal_duration else elapsed_sec
    )

    failure_reasons: List[str] = []
    if stopped_early:
        failure_reasons.append("stopped_early")
    if peak_total_mb >= rss_budget_mb:
        failure_reasons.append(
            f"peak total RSS {round(peak_total_mb, 2)} MB >= {rss_budget_mb} MB budget"
        )
    if new_oom:
        failure_reasons.append(f"{len(new_oom)} new OOM event(s) detected")
    if min_duration_sec is not None and effective_duration < float(min_duration_sec):
        failure_reasons.append(
            f"soak duration {effective_duration}s < required {float(min_duration_sec)}s"
        )

    report: Dict[str, Any] = {
        "schema_version": 1,
        "ts_start": ts_start,
        "ts_end": utc_iso(),
        "status": "PASS",
        "rss_budget_mb": float(rss_budget_mb),
        "peak_total_rss_mb": round(peak_total_mb, 2),
        "peak_lab_rss_mb": round(peak_lab_mb, 2),
        "min_mem_available_mb": round(min_avail_mb, 2) if min_avail_mb is not None else None,
        "samples_count": len(samples),
        "interval_sec": float(interval_sec),
        "duration_nominal_sec": duration_nominal_sec,
        "elapsed_sec": elapsed_sec,
        "stopped_early": stopped_early,
        "dmesg_accessible": bool(oom_post.get("accessible", False)),
        "new_oom_events": new_oom,
        "samples": samples,
    }

    if extra_fields:
        for key, value in extra_fields.items():
            report[key] = value

    if counter_limits:
        counters_map = report.get("counters") if isinstance(report.get("counters"), Mapping) else {}
        for key, max_val in counter_limits.items():
            raw = counters_map.get(key) if key in counters_map else report.get(key)
            if raw is None:
                failure_reasons.append(f"missing required counter {key}")
                continue
            val = float(raw)
            if val > float(max_val):
                failure_reasons.append(f"{key}={raw} > max {max_val}")

    report["failure_reasons"] = failure_reasons
    report["status"] = "PASS" if not failure_reasons else "FAIL"

    if write_files:
        out_path = Path(out_dir)
        soak_file = out_path / f"soak_{ts_slug}.json"
        latest_file = out_path / "latest_soak.json"
        write_json_atomic(soak_file, report, dir_mode=0o700)
        write_json_atomic(latest_file, report, dir_mode=0o700)
        report["soak_file"] = str(soak_file)
        report["latest_file"] = str(latest_file)

    return report


__all__ = [
    "DEFAULT_PRODUCTION_PROC_PATTERNS",
    "DEFAULT_RSS_BUDGET_MB",
    "DEFAULT_SOAK_INTERVAL_SEC",
    "check_dmesg_oom",
    "read_mem_available_mb",
    "run_soak",
    "sample_combined_rss",
]
