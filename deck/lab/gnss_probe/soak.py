#!/usr/bin/env python3
"""20-minute combined production + GNSS lab RSS soak runner for Gate 2.

Modeled directly on ``deck/lab/rtl_sdr/soak.py``. Runs
``SelfHealingGnssCapture`` for 1200s (20 minutes) while sampling combined
production + lab RSS via ``measure_pipeline_rss_mb``, tracking production
daemon PID stability, checking ``dmesg`` for OOM kills, and atomically writing
``latest_soak.json`` for ``deck/lab/gnss_probe/gates.py``.

Operating rules:
- Explicit opt-in guard: ``DECK_LAB_GNSS_PROBE=1``
- Single-instance exclusive lockfile via ``deck/lab/runtime.py``
- ZERO-MOCK: never fabricates fixes or passes when hardware is absent
- OFFLINE-FIRST: Python 3 standard library only
"""

from __future__ import annotations

import argparse
import os
import re
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

if __package__ in (None, ""):  # pragma: no cover - direct script execution inside chroot
    _repo_root = Path(__file__).resolve().parent.parent.parent.parent
    if str(_repo_root) not in sys.path:
        sys.path.insert(0, str(_repo_root))

from deck.lab.gates import DEFAULT_PRODUCTION_RESTART_PROCESSES
from deck.lab.gnss_probe import (
    DEFAULT_LOCK_PATH,
    DEFAULT_OUT_DIR,
    DEFAULT_SOAK_REPORT_PATH,
    ENV_OPT_IN,
    LAB_PROC_PATTERNS,
    LIVE_STATES,
    PRODUCTION_PROC_PATTERNS,
    RSS_BUDGET_MB,
    STATE_STANDBY_LOCK_CONTENTION,
    STATE_STANDBY_NO_USB_SERIAL,
    STATE_STANDBY_OPT_IN_DISABLED,
    STATE_STANDBY_USB_PERM_DENIED,
)
from deck.lab.gnss_probe.io_utils import (
    acquire_exclusive_lock,
    is_opt_in_enabled,
    release_exclusive_lock,
    utc_iso,
    write_json_atomic,
)
from deck.lab.gnss_probe.nmea_capture import SelfHealingGnssCapture
from deck.lab.gnss_probe.probe import scan_serial_devices
from deck.lab.runtime import measure_pipeline_rss_mb

DEFAULT_SOAK_DURATION_SEC = 20 * 60.0  # 1200 seconds
DEFAULT_SAMPLE_INTERVAL_SEC = 60.0

_OOM_RE = re.compile(r"(out of memory|oom-killer|killed process)", re.IGNORECASE)
_MAX_REPORTED_OOM_EVENTS = 20


def _check_dmesg_oom() -> Dict[str, Any]:
    """Inspect kernel dmesg for OOM-killer events if accessible."""
    try:
        proc = subprocess.run(
            ["dmesg"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode != 0:
            return {"accessible": False, "oom_events": [], "oom_count": 0}
        hits = [line.strip() for line in proc.stdout.splitlines() if _OOM_RE.search(line)]
        return {"accessible": True, "oom_events": hits, "oom_count": len(hits)}
    except (OSError, subprocess.SubprocessError):
        return {"accessible": False, "oom_events": [], "oom_count": 0}


def _scan_tracked_pids(
    proc_root: str = "/proc",
    tracked_processes: Sequence[str] = DEFAULT_PRODUCTION_RESTART_PROCESSES,
) -> Dict[str, Set[int]]:
    """Scan ``proc_root`` for PIDs matching each tracked production daemon."""
    result: Dict[str, Set[int]] = {proc: set() for proc in tracked_processes}
    root = Path(proc_root)
    if not root.is_dir():
        return result
    try:
        entries = os.listdir(root)
    except OSError:
        return result
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            raw_cmd = (root / entry / "cmdline").read_bytes()
        except OSError:
            continue
        cmdline = " ".join(
            tok.decode("utf-8", "replace") for tok in raw_cmd.split(b"\0") if tok
        )
        if not cmdline:
            continue
        for proc in tracked_processes:
            if proc in cmdline:
                result[proc].add(pid)
    return result


def sample_gnss_pipeline_rss(
    proc_root: str = "/proc",
    tracked_processes: Sequence[str] = DEFAULT_PRODUCTION_RESTART_PROCESSES,
) -> Dict[str, Any]:
    """Sample combined production + GNSS lab RSS and tracked daemon PIDs."""
    patterns = PRODUCTION_PROC_PATTERNS + LAB_PROC_PATTERNS
    total_rss_mb, per_proc = measure_pipeline_rss_mb(
        proc_root=proc_root,
        patterns=patterns,
    )
    lab_rss_mb = round(
        sum(
            rss
            for label, rss in per_proc.items()
            if any(pat in label for pat in LAB_PROC_PATTERNS) or label.endswith(":self")
        ),
        2,
    )
    tracked_pids = _scan_tracked_pids(
        proc_root=proc_root,
        tracked_processes=tracked_processes,
    )
    return {
        "ts": utc_iso(),
        "total_rss_mb": total_rss_mb,
        "lab_rss_mb": lab_rss_mb,
        "process_count": len(per_proc),
        "tracked_pids": {proc: sorted(pids) for proc, pids in tracked_pids.items()},
    }


def _extract_tracked_pids(
    sample: Mapping[str, Any],
    tracked_processes: Sequence[str],
) -> Dict[str, Set[int]]:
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


class _PidStabilityTracker:
    """Track daemon restarts, deaths, absences, and late starts across soak ticks."""

    def __init__(self, tracked_processes: Sequence[str]) -> None:
        self.tracked_processes = tuple(tracked_processes)
        self.prev_pids: Dict[str, Set[int]] = {p: set() for p in self.tracked_processes}
        self.ever_seen: Dict[str, bool] = {p: False for p in self.tracked_processes}
        self.absent_at_start: Dict[str, bool] = {p: False for p in self.tracked_processes}
        self.pending_disappearances: Dict[str, int] = {p: 0 for p in self.tracked_processes}
        self.pending_spawn_pids: Dict[str, Set[int]] = {p: set() for p in self.tracked_processes}
        self.restarts: Dict[str, int] = {p: 0 for p in self.tracked_processes}
        self.tick_count = 0

    def record(self, cur_tracked: Mapping[str, Set[int]]) -> None:
        idx = self.tick_count
        self.tick_count += 1
        for proc in self.tracked_processes:
            current_pids = set(cur_tracked.get(proc, set()))
            if idx == 0 and not current_pids:
                self.absent_at_start[proc] = True
            if not self.ever_seen[proc]:
                if current_pids:
                    self.ever_seen[proc] = True
                self.prev_pids[proc] = set(current_pids)
                continue

            added = current_pids - self.prev_pids[proc]
            removed = self.prev_pids[proc] - current_pids
            self.prev_pids[proc] = set(current_pids)

            transient_exits = removed & self.pending_spawn_pids[proc]
            if transient_exits:
                self.pending_spawn_pids[proc] -= transient_exits
                removed = removed - transient_exits

            direct = min(len(added), len(removed))
            if direct:
                self.restarts[proc] += direct
            unmatched_added = sorted(added)[direct:]
            rem_removed = len(removed) - direct

            if unmatched_added:
                closed = min(len(unmatched_added), self.pending_disappearances[proc])
                if closed:
                    self.restarts[proc] += closed
                    self.pending_disappearances[proc] -= closed
                    unmatched_added = unmatched_added[closed:]
                if unmatched_added:
                    self.pending_spawn_pids[proc].update(unmatched_added)

            if rem_removed:
                closed = min(rem_removed, len(self.pending_spawn_pids[proc]))
                if closed:
                    self.restarts[proc] += closed
                    for pid in sorted(self.pending_spawn_pids[proc])[:closed]:
                        self.pending_spawn_pids[proc].remove(pid)
                    rem_removed -= closed
                if rem_removed:
                    self.pending_disappearances[proc] += rem_removed

    def summary(self) -> Dict[str, Any]:
        restarted = [p for p in self.tracked_processes if self.restarts[p] > 0]
        dead = [
            p
            for p in self.tracked_processes
            if self.ever_seen[p]
            and (not self.prev_pids[p] or self.pending_disappearances[p] > 0)
        ]
        absent = [p for p in self.tracked_processes if not self.ever_seen[p]]
        late_started = [
            p for p in self.tracked_processes if self.ever_seen[p] and self.absent_at_start[p]
        ]
        return {
            "production_restarts": dict(self.restarts),
            "restarted_processes": restarted,
            "dead_processes": dead,
            "absent_processes": absent,
            "late_started_processes": late_started,
            "total_restarts": sum(self.restarts.values()),
        }


def _compute_new_oom(
    oom_pre: Mapping[str, Any],
    oom_post: Mapping[str, Any],
) -> Tuple[bool, int, List[str]]:
    dmesg_accessible = bool(oom_pre.get("accessible")) and bool(oom_post.get("accessible"))
    if not dmesg_accessible:
        return False, 0, []
    pre_events = list(oom_pre.get("oom_events") or [])
    post_events = list(oom_post.get("oom_events") or [])
    pre_count = (
        int(oom_pre["oom_count"])
        if oom_pre.get("oom_count") is not None
        else len(pre_events)
    )
    post_count = (
        int(oom_post["oom_count"])
        if oom_post.get("oom_count") is not None
        else len(post_events)
    )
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
    return True, new_oom_count, new_oom


def run_soak(
    duration_sec: float = DEFAULT_SOAK_DURATION_SEC,
    interval_sec: float = DEFAULT_SAMPLE_INTERVAL_SEC,
    out_dir: Path = DEFAULT_OUT_DIR,
    rss_budget_mb: float = RSS_BUDGET_MB,
    env: Optional[Mapping[str, str]] = None,
    dev_root: str = "/dev",
    proc_root: str = "/proc",
    lock_path: Optional[Path] = None,
    device_override: Optional[str] = None,
    baud: int = 9600,
    access_fn: Callable[[str, int], bool] = os.access,
    reader_factory: Optional[Callable[[str, int], Any]] = None,
    capture_factory: Optional[Callable[..., Any]] = None,
    sample_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    oom_fn: Callable[[], Dict[str, Any]] = _check_dmesg_oom,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    tracked_processes: Sequence[str] = DEFAULT_PRODUCTION_RESTART_PROCESSES,
    install_signals: bool = True,
) -> Dict[str, Any]:
    """Run the 20-minute GNSS soak test and write ``latest_soak.json``."""
    if duration_sec <= 0:
        raise ValueError(f"duration_sec must be > 0, got {duration_sec}")
    if interval_sec < 0:
        raise ValueError(f"interval_sec must be >= 0, got {interval_sec}")
    if rss_budget_mb <= 0:
        raise ValueError(f"rss_budget_mb must be > 0, got {rss_budget_mb}")

    out_path = Path(out_dir)
    effective_lock = (
        Path(lock_path) if lock_path is not None else (out_path / DEFAULT_LOCK_PATH.name)
    )

    if not is_opt_in_enabled(env):
        return {
            "schema_version": 1,
            "ts_start": utc_iso(),
            "ts_end": utc_iso(),
            "status": STATE_STANDBY_OPT_IN_DISABLED,
            "reason": f"{ENV_OPT_IN}=1 is required to run the GNSS lab soak",
            "synthetic_rows": 0,
            "rss_budget_mb": rss_budget_mb,
            "peak_total_rss_mb": 0.0,
            "peak_lab_rss_mb": 0.0,
            "duration_nominal_sec": round(duration_sec, 2),
            "elapsed_sec": 0.0,
            "dmesg_accessible": False,
            "new_oom_count": 0,
            "new_oom_events": [],
            "production_restarts": {p: 0 for p in tracked_processes},
        }

    lock_fd = acquire_exclusive_lock(effective_lock)
    if lock_fd is None:
        return {
            "schema_version": 1,
            "ts_start": utc_iso(),
            "ts_end": utc_iso(),
            "status": STATE_STANDBY_LOCK_CONTENTION,
            "reason": f"another gnss_probe instance holds {effective_lock}",
            "synthetic_rows": 0,
            "rss_budget_mb": rss_budget_mb,
            "peak_total_rss_mb": 0.0,
            "peak_lab_rss_mb": 0.0,
            "duration_nominal_sec": round(duration_sec, 2),
            "elapsed_sec": 0.0,
            "dmesg_accessible": False,
            "new_oom_count": 0,
            "new_oom_events": [],
            "production_restarts": {p: 0 for p in tracked_processes},
        }

    stop_event = threading.Event()

    def _find_device() -> Tuple[Optional[str], str]:
        if device_override:
            if not os.path.exists(device_override):
                return None, STATE_STANDBY_NO_USB_SERIAL
            if not (
                access_fn(device_override, os.R_OK)
                and access_fn(device_override, os.W_OK)
            ):
                return None, STATE_STANDBY_USB_PERM_DENIED
            return device_override, "USB_SERIAL_READY"
        scan = scan_serial_devices(dev_root=dev_root, access_fn=access_fn)
        if scan["usable_devices"]:
            return scan["usable_devices"][0], "USB_SERIAL_READY"
        return None, scan["state"]

    effective_sample_fn = sample_fn or (
        lambda: sample_gnss_pipeline_rss(
            proc_root=proc_root,
            tracked_processes=tracked_processes,
        )
    )

    prev_sigterm = None
    prev_sigint = None
    signals_installed = False

    try:
        ts_start = utc_iso()
        ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        t0 = clock_fn()
        oom_pre = oom_fn()

        if capture_factory is not None:
            capture = capture_factory(
                out_dir=out_path,
                baud=baud,
                device_finder=_find_device,
                reader_factory=reader_factory,
            )
        else:
            capture = SelfHealingGnssCapture(
                out_dir=out_path,
                baud=baud,
                device_finder=_find_device,
                reader_factory=reader_factory,
            )

        def _handle_signal(_signum: int, _frame: Any) -> None:
            stop_event.set()
            if hasattr(capture, "request_stop"):
                capture.request_stop()

        if install_signals and threading.current_thread() is threading.main_thread():
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
            prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
            signals_installed = True

        capture_result: Dict[str, Any] = {}
        capture_error: List[str] = []

        def _run_capture() -> None:
            try:
                snap = capture.run(duration_seconds=duration_sec, install_signals=False)
                if isinstance(snap, dict):
                    capture_result.update(snap)
            except Exception as exc:  # pragma: no cover - defensive guard
                capture_error.append(str(exc))

        worker = threading.Thread(target=_run_capture, daemon=True)
        worker.start()

        tracker = _PidStabilityTracker(tracked_processes)
        samples: List[Dict[str, Any]] = []
        peak_total_mb = 0.0
        peak_lab_mb = 0.0

        def _take_sample() -> None:
            nonlocal peak_total_mb, peak_lab_mb
            s = effective_sample_fn()
            cur_tracked = _extract_tracked_pids(s, tracked_processes)
            tracker.record(cur_tracked)
            total_mb = float(s.get("total_rss_mb", 0.0))
            lab_mb = float(s.get("lab_rss_mb", 0.0))
            peak_total_mb = max(peak_total_mb, total_mb)
            peak_lab_mb = max(peak_lab_mb, lab_mb)
            samples.append(
                {
                    "ts": s.get("ts", utc_iso()),
                    "total_rss_mb": total_mb,
                    "lab_rss_mb": lab_mb,
                    "process_count": int(s.get("process_count", 0)),
                    "tracked_pids": {
                        p: sorted(cur_tracked[p]) for p in tracked_processes
                    },
                }
            )

        _take_sample()
        while worker.is_alive() and not stop_event.is_set():
            if interval_sec > 0:
                if sleep_fn is time.sleep:
                    worker.join(timeout=interval_sec)
                else:
                    sleep_fn(interval_sec)
                    worker.join(timeout=0.05)
            else:
                worker.join(timeout=0.05)
            if worker.is_alive() or not samples:
                _take_sample()

        worker.join(timeout=5.0)
        _take_sample()

        oom_post = oom_fn()
        dmesg_accessible, new_oom_count, new_oom = _compute_new_oom(oom_pre, oom_post)
        elapsed_sec = round(max(0.0, clock_fn() - t0), 2)
        duration_nominal_sec = round(duration_sec, 2)
        pid_summary = tracker.summary()

        capture_state = str(
            capture_result.get("state")
            or getattr(capture, "last_state", STATE_STANDBY_NO_USB_SERIAL)
        )
        fix_count = int(getattr(capture, "fix_count", capture_result.get("fix_count", 0)) or 0)

        fail_reasons: List[str] = []
        if capture_error:
            fail_reasons.append(f"capture raised error: {'; '.join(capture_error)}")
        if elapsed_sec < duration_sec:
            fail_reasons.append(
                f"soak elapsed {elapsed_sec}s < target {duration_nominal_sec}s"
            )
        if peak_total_mb <= 0.0:
            fail_reasons.append(f"peak total RSS {round(peak_total_mb, 2)} MB must be > 0.0 MB")
        if peak_total_mb >= rss_budget_mb:
            fail_reasons.append(
                f"peak total RSS {round(peak_total_mb, 2)} MB >= {rss_budget_mb} MB budget"
            )
        if new_oom_count > 0:
            fail_reasons.append(f"{new_oom_count} new OOM event(s) detected")
        if pid_summary["total_restarts"] > 0:
            fail_reasons.append(
                f"{pid_summary['total_restarts']} production daemon restart(s) detected "
                f"({', '.join(pid_summary['restarted_processes'])})"
            )
        if pid_summary["dead_processes"]:
            fail_reasons.append(
                f"{len(pid_summary['dead_processes'])} production daemon(s) died during soak "
                f"({', '.join(pid_summary['dead_processes'])})"
            )
        if pid_summary["late_started_processes"]:
            fail_reasons.append(
                f"{len(pid_summary['late_started_processes'])} production daemon(s) started late "
                f"({', '.join(pid_summary['late_started_processes'])})"
            )

        inconclusive_reasons: List[str] = []
        if not dmesg_accessible:
            inconclusive_reasons.append("dmesg not accessible; cannot verify zero OOM events")
        if capture_state not in LIVE_STATES and fix_count == 0:
            inconclusive_reasons.append(
                f"no live GNSS receiver fixes observed (capture_state={capture_state}, fix_count=0)"
            )
        if pid_summary["absent_processes"]:
            inconclusive_reasons.append(
                f"production daemon(s) never observed during soak "
                f"({', '.join(pid_summary['absent_processes'])})"
            )

        if stop_event.is_set():
            status = "STOPPED"
            reason = "; ".join(["soak interrupted by signal"] + fail_reasons)
        elif fail_reasons:
            status = "FAIL"
            reason = "; ".join(fail_reasons + inconclusive_reasons)
        elif inconclusive_reasons:
            status = "INCONCLUSIVE"
            reason = "; ".join(inconclusive_reasons)
        else:
            status = "PASS"
            reason = (
                f"GNSS soak passed ({elapsed_sec}s, peak RSS {round(peak_total_mb, 2)} MB "
                f"< {rss_budget_mb} MB, 0 OOM, 0 production restarts, fixes={fix_count})"
            )

        report: Dict[str, Any] = {
            "schema_version": 1,
            "ts_start": ts_start,
            "ts_end": utc_iso(),
            "status": status,
            "reason": reason,
            "synthetic_rows": 0,
            "capture_state": capture_state,
            "fix_count": fix_count,
            "rss_budget_mb": rss_budget_mb,
            "peak_total_rss_mb": round(peak_total_mb, 2),
            "peak_lab_rss_mb": round(peak_lab_mb, 2),
            "samples_count": len(samples),
            "interval_sec": interval_sec,
            "duration_nominal_sec": duration_nominal_sec,
            "elapsed_sec": elapsed_sec,
            "dmesg_accessible": dmesg_accessible,
            "new_oom_count": new_oom_count,
            "new_oom_events": new_oom,
            "production_restarts": pid_summary["production_restarts"],
            "restarted_processes": pid_summary["restarted_processes"],
            "dead_processes": pid_summary["dead_processes"],
            "absent_processes": pid_summary["absent_processes"],
            "late_started_processes": pid_summary["late_started_processes"],
            "samples": samples,
        }

        soak_file = out_path / f"soak_{ts_slug}.json"
        latest_file = out_path / DEFAULT_SOAK_REPORT_PATH.name
        write_json_atomic(soak_file, report)
        write_json_atomic(latest_file, report)
        report["soak_file"] = str(soak_file)
        report["latest_file"] = str(latest_file)
        return report
    finally:
        if signals_installed:
            if prev_sigterm is not None:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if prev_sigint is not None:
                signal.signal(signal.SIGINT, prev_sigint)
        release_exclusive_lock(lock_fd)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="20-minute RSS & OOM soak runner for GNSS lab Gate 2."
    )
    p.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_SOAK_DURATION_SEC,
        help="Soak duration in seconds (default: 1200.0 = 20 minutes).",
    )
    p.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_SAMPLE_INTERVAL_SEC,
        help="Seconds between RSS samples (default: 60.0).",
    )
    p.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Output directory for soak reports.",
    )
    p.add_argument(
        "--rss-budget-mb",
        type=float,
        default=RSS_BUDGET_MB,
        help="Total RSS budget in MB (default: 350.0).",
    )
    p.add_argument("--device", default=None, help="Explicit USB serial device path.")
    p.add_argument("--baud", type=int, default=9600, help="Serial baud rate (default: 9600).")
    p.add_argument("--dev-root", default="/dev")
    p.add_argument("--proc-root", default="/proc")
    p.add_argument("--json", action="store_true", help="Emit JSON report to stdout.")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    import json

    args = build_arg_parser().parse_args(argv)
    report = run_soak(
        duration_sec=args.duration,
        interval_sec=args.interval,
        out_dir=args.out_dir,
        rss_budget_mb=args.rss_budget_mb,
        dev_root=args.dev_root,
        proc_root=args.proc_root,
        device_override=args.device,
        baud=args.baud,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        total_restarts = sum((report.get("production_restarts") or {}).values())
        print(
            f"[GNSS-LAB SOAK] status={report['status']} "
            f"elapsed={report['elapsed_sec']}s peak_total={report['peak_total_rss_mb']}MB "
            f"(budget={report['rss_budget_mb']}MB) oom={report['new_oom_count']} "
            f"restarts={total_restarts} reason={report['reason']!r}"
        )
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
