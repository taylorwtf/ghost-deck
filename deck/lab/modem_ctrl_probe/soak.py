#!/usr/bin/env python3
"""30-minute periodic polling soak runner for modem_ctrl_probe.

Loops ``ModemCtrlProbe`` polling over 30 minutes (1800s), recording:
- ``rild`` and ``qmuxd`` PID stability (zero restarts allowed)
- ``/dev/diag`` open-FD holder checks on each tick (zero interference events)
- Combined production + lab RSS via ``measure_pipeline_rss_mb`` (< 350 MB)
- Production daemon PID stability and kernel ``dmesg`` OOM events
- Atomic ``soak_<ts>.json`` and ``latest_soak.json`` persistence

Operating rules:
- Explicit opt-in guard: ``DECK_LAB_MODEM_PROBE=1``
- Single-instance exclusive soak lockfile via ``deck/lab/runtime.py``
- ZERO-MOCK: never fabricates live DMS/NAS verification when hardware is absent
- OFFLINE-FIRST: Python 3 standard library only
"""

from __future__ import annotations

import argparse
import json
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
from deck.lab.modem_ctrl_probe import (
    DEFAULT_AT_TIMEOUT,
    DEFAULT_LOCKFILE,
    DEFAULT_OUT_DIR,
    DEFAULT_QMI_TIMEOUT,
    DEFAULT_QMUX_SOCKET_GLOBS,
    DEFAULT_REPORT_PATH,
    DEFAULT_SMD_AT_PORTS,
    DEFAULT_SMD_GLOBS,
    DEFAULT_SOAK_LOCKFILE,
    DEFAULT_SOAK_REPORT_PATH,
    ENV_OPT_IN,
    GRADUATION_CRITERIA,
    READONLY_AT_COMMANDS,
    RSS_BUDGET_MB,
    SOAK_DURATION_S,
    STANDBY_LOCK_CONTENDED,
    STANDBY_OPT_IN_REQUIRED,
)
from deck.lab.modem_ctrl_probe.inventory import find_node_holders
from deck.lab.modem_ctrl_probe.probe import (
    ModemCtrlProbe,
    ProbeConfig,
    is_opt_in_enabled,
)
from deck.lab.runtime import (
    acquire_exclusive_lock,
    measure_pipeline_rss_mb,
    release_exclusive_lock,
    utc_iso,
    write_json_atomic,
)

DEFAULT_SAMPLE_INTERVAL_SEC = 60.0
DEFAULT_DIAG_PATH = "/dev/diag"
MODEM_DAEMONS: Tuple[str, ...] = ("rild", "qmuxd")

_OOM_RE = re.compile(r"(out of memory|oom-killer|killed process)", re.IGNORECASE)
_MAX_REPORTED_OOM_EVENTS = 20
_MAX_INTERFERENCE_EVENTS = 25

_PRODUCTION_PATTERNS: Tuple[str, ...] = (
    "deck_server",
    "rf_collector",
    "rf_watchdog",
    "lte_watch",
    "lte_decode",
    "qcsuper",
    "usb_pull",
    "talk_ptt",
)
_LAB_PATTERNS: Tuple[str, ...] = (
    "modem_ctrl_probe/soak.py",
    "modem_ctrl_probe/probe.py",
    "modem_ctrl_probe.soak",
    "modem_ctrl_probe.probe",
)


def _check_dmesg_oom() -> Dict[str, Any]:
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


def _compute_new_oom(
    oom_pre: Mapping[str, Any],
    oom_post: Mapping[str, Any],
) -> Tuple[bool, int, List[str]]:
    accessible = bool(oom_pre.get("accessible")) and bool(oom_post.get("accessible"))
    if not accessible:
        return False, 0, []
    pre_events = list(oom_pre.get("oom_events") or [])
    post_events = list(oom_post.get("oom_events") or [])
    pre_count = (
        int(oom_pre["oom_count"]) if oom_pre.get("oom_count") is not None else len(pre_events)
    )
    post_count = (
        int(oom_post["oom_count"]) if oom_post.get("oom_count") is not None else len(post_events)
    )
    remaining = Counter(pre_events)
    new_all: List[str] = []
    for ev in post_events:
        if remaining[ev] > 0:
            remaining[ev] -= 1
        else:
            new_all.append(ev)
    new_count = max(len(new_all), max(0, post_count - pre_count))
    return True, new_count, new_all[-_MAX_REPORTED_OOM_EVENTS:]


def scan_named_pids(
    proc_root: str = "/proc",
    names: Sequence[str] = MODEM_DAEMONS + DEFAULT_PRODUCTION_RESTART_PROCESSES,
) -> Dict[str, Set[int]]:
    """Scan ``proc_root`` for PIDs matching each process name in ``comm`` or ``cmdline``."""
    result: Dict[str, Set[int]] = {name: set() for name in names}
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
        comm = ""
        try:
            comm = (root / entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            pass
        cmdline = ""
        try:
            raw_cmd = (root / entry / "cmdline").read_bytes()
            cmdline = " ".join(
                tok.decode("utf-8", "replace") for tok in raw_cmd.split(b"\0") if tok
            )
        except OSError:
            pass
        for name in names:
            if comm == name or (cmdline and name in cmdline):
                result[name].add(pid)
    return result


def sample_modem_rss(
    proc_root: str = "/proc",
    tracked_processes: Sequence[str] = DEFAULT_PRODUCTION_RESTART_PROCESSES,
) -> Dict[str, Any]:
    total_mb, per_proc = measure_pipeline_rss_mb(
        proc_root=proc_root,
        patterns=_PRODUCTION_PATTERNS + _LAB_PATTERNS,
    )
    pids = scan_named_pids(
        proc_root=proc_root,
        names=tuple(MODEM_DAEMONS) + tuple(tracked_processes),
    )
    return {
        "ts": utc_iso(),
        "total_rss_mb": total_mb,
        "process_count": len(per_proc),
        "modem_pids": {d: sorted(pids[d]) for d in MODEM_DAEMONS},
        "tracked_pids": {p: sorted(pids[p]) for p in tracked_processes},
    }


def _extract_pid_map(
    raw: Any,
    names: Sequence[str],
) -> Dict[str, Set[int]]:
    out: Dict[str, Set[int]] = {n: set() for n in names}
    if not isinstance(raw, Mapping):
        return out
    for n in names:
        val = raw.get(n)
        if isinstance(val, int) and not isinstance(val, bool):
            out[n].add(val)
        elif isinstance(val, (list, tuple, set)):
            for item in val:
                if isinstance(item, int) and not isinstance(item, bool):
                    out[n].add(item)
    return out


class _DaemonPidMonitor:
    """Track daemon restarts and deaths across soak ticks."""

    def __init__(self, names: Sequence[str]) -> None:
        self.names = tuple(names)
        self.prev: Dict[str, Set[int]] = {n: set() for n in self.names}
        self.ever_seen: Dict[str, bool] = {n: False for n in self.names}
        self.restarts: Dict[str, int] = {n: 0 for n in self.names}
        self.pending_disappearances: Dict[str, int] = {n: 0 for n in self.names}

    def record(self, current: Mapping[str, Set[int]]) -> None:
        for name in self.names:
            cur = set(current.get(name, set()))
            if not self.ever_seen[name]:
                if cur:
                    self.ever_seen[name] = True
                self.prev[name] = cur
                continue
            added = cur - self.prev[name]
            removed = self.prev[name] - cur
            self.prev[name] = cur

            direct = min(len(added), len(removed))
            if direct:
                self.restarts[name] += direct
            rem_added = len(added) - direct
            rem_removed = len(removed) - direct
            if rem_added and self.pending_disappearances[name] > 0:
                closed = min(rem_added, self.pending_disappearances[name])
                self.restarts[name] += closed
                self.pending_disappearances[name] -= closed
            if rem_removed:
                self.pending_disappearances[name] += rem_removed

    def dead(self) -> List[str]:
        return [
            n
            for n in self.names
            if self.ever_seen[n] and (not self.prev[n] or self.pending_disappearances[n] > 0)
        ]


def _check_diag_holders(
    diag_path: str = DEFAULT_DIAG_PATH,
    proc_root: str = "/proc",
) -> List[Dict[str, object]]:
    return find_node_holders([diag_path], proc_root=proc_root, self_pid=-1).get(
        diag_path, []
    )


def _is_verified_dms_or_nas(probe_report: Mapping[str, Any]) -> bool:
    if probe_report.get("status") == "PASS":
        return True
    verified_channels = probe_report.get("verified_channels")
    if isinstance(verified_channels, list) and len(verified_channels) > 0:
        return True
    stage2 = probe_report.get("stage2_results")
    if isinstance(stage2, list):
        for entry in stage2:
            if isinstance(entry, Mapping) and entry.get("status") == "VERIFIED":
                return True
    return False


def run_soak(
    config: Optional[ProbeConfig] = None,
    *,
    duration_sec: float = float(SOAK_DURATION_S),
    interval_sec: float = DEFAULT_SAMPLE_INTERVAL_SEC,
    out_dir: Optional[Path] = None,
    soak_lockfile: Optional[str] = None,
    diag_path: str = DEFAULT_DIAG_PATH,
    rss_budget_mb: float = RSS_BUDGET_MB,
    cold_reboot_soak_verified: bool = False,
    env: Optional[Dict[str, str]] = None,
    probe_runner: Optional[Callable[[ProbeConfig], Tuple[int, Dict[str, object]]]] = None,
    rss_fn: Optional[Callable[[], Dict[str, Any]]] = None,
    diag_holder_fn: Optional[Callable[[], List[Dict[str, object]]]] = None,
    oom_fn: Callable[[], Dict[str, Any]] = _check_dmesg_oom,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    tracked_processes: Sequence[str] = DEFAULT_PRODUCTION_RESTART_PROCESSES,
    install_signals: bool = True,
) -> Dict[str, Any]:
    """Run a 30-minute periodic ModemCtrlProbe soak and write ``latest_soak.json``."""
    if duration_sec <= 0:
        raise ValueError(f"duration_sec must be > 0, got {duration_sec}")
    if interval_sec < 0:
        raise ValueError(f"interval_sec must be >= 0, got {interval_sec}")
    if rss_budget_mb <= 0:
        raise ValueError(f"rss_budget_mb must be > 0, got {rss_budget_mb}")

    cfg = config or ProbeConfig()
    out_path = Path(out_dir) if out_dir is not None else Path(DEFAULT_OUT_DIR)
    effective_soak_lock = soak_lockfile or str(out_path / Path(DEFAULT_SOAK_LOCKFILE).name)

    def _standby_report(status: str, reason: str) -> Dict[str, Any]:
        return {
            "schema_version": 1,
            "ts_start": utc_iso(),
            "ts_end": utc_iso(),
            "status": status,
            "reason": reason,
            "synthetic_values": 0,
            "rss_budget_mb": rss_budget_mb,
            "peak_total_rss_mb": 0.0,
            "duration_nominal_sec": round(duration_sec, 2),
            "elapsed_sec": 0.0,
            "dmesg_accessible": False,
            "new_oom_count": 0,
            "new_oom_events": [],
            "production_restarts": {p: 0 for p in tracked_processes},
            "rild_qmuxd_restarts": 0,
            "modem_daemon_restarts": {d: 0 for d in MODEM_DAEMONS},
            "diag_interference_events": 0,
            "diag_interference_log": [],
            "live_dms_or_nas_verified": False,
            "cold_reboot_soak_verified": bool(cold_reboot_soak_verified),
        }

    if not is_opt_in_enabled(env):
        return _standby_report(
            STANDBY_OPT_IN_REQUIRED,
            f"{ENV_OPT_IN}=1 is required to run modem_ctrl_probe soak",
        )

    lock_fd = acquire_exclusive_lock(effective_soak_lock)
    if lock_fd is None:
        return _standby_report(
            STANDBY_LOCK_CONTENDED,
            f"another modem_ctrl_probe soak holds {effective_soak_lock}",
        )

    stop_event = threading.Event()
    prev_sigterm = None
    prev_sigint = None
    signals_installed = False

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    if install_signals and threading.current_thread() is threading.main_thread():
        prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
        prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
        signals_installed = True

    effective_probe_runner = probe_runner or (lambda c: ModemCtrlProbe(c, env=env).run())
    effective_rss_fn = rss_fn or (
        lambda: sample_modem_rss(
            proc_root=cfg.proc_root,
            tracked_processes=tracked_processes,
        )
    )
    effective_diag_fn = diag_holder_fn or (
        lambda: _check_diag_holders(diag_path=diag_path, proc_root=cfg.proc_root)
    )

    try:
        ts_start = utc_iso()
        ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        t0 = clock_fn()
        oom_pre = oom_fn()

        modem_mon = _DaemonPidMonitor(MODEM_DAEMONS)
        prod_mon = _DaemonPidMonitor(tracked_processes)
        my_pid = os.getpid()

        baseline_diag_holders: Optional[Set[int]] = None
        diag_interference_events = 0
        diag_interference_log: List[Dict[str, Any]] = []
        peak_total_mb = 0.0
        verified_ticks = 0
        live_dms_or_nas_verified = False
        samples: List[Dict[str, Any]] = []

        num_ticks = max(
            1,
            int(duration_sec // interval_sec) + 1 if interval_sec > 0 else 1,
        )

        for tick in range(num_ticks):
            if stop_event.is_set():
                break

            _, tick_report = effective_probe_runner(cfg)
            tick_verified = _is_verified_dms_or_nas(tick_report)
            if tick_verified:
                verified_ticks += 1
                live_dms_or_nas_verified = True

            rss_snap = effective_rss_fn()
            total_mb = float(rss_snap.get("total_rss_mb", 0.0))
            peak_total_mb = max(peak_total_mb, total_mb)

            modem_pids = _extract_pid_map(rss_snap.get("modem_pids"), MODEM_DAEMONS)
            prod_pids = _extract_pid_map(rss_snap.get("tracked_pids"), tracked_processes)
            modem_mon.record(modem_pids)
            prod_mon.record(prod_pids)

            holders = effective_diag_fn()
            holder_pids = {
                int(h["pid"])
                for h in holders
                if isinstance(h, Mapping) and isinstance(h.get("pid"), int)
            }
            if my_pid in holder_pids:
                diag_interference_events += 1
                if len(diag_interference_log) < _MAX_INTERFERENCE_EVENTS:
                    diag_interference_log.append(
                        {
                            "tick": tick,
                            "ts": utc_iso(),
                            "reason": "probe_process_opened_dev_diag",
                            "pid": my_pid,
                        }
                    )
            if baseline_diag_holders is None:
                baseline_diag_holders = set(holder_pids) - {my_pid}
            else:
                cur_other = set(holder_pids) - {my_pid}
                lost_holders = baseline_diag_holders - cur_other
                if lost_holders:
                    diag_interference_events += len(lost_holders)
                    if len(diag_interference_log) < _MAX_INTERFERENCE_EVENTS:
                        diag_interference_log.append(
                            {
                                "tick": tick,
                                "ts": utc_iso(),
                                "reason": "existing_diag_holder_disturbed",
                                "lost_pids": sorted(lost_holders),
                                "current_pids": sorted(cur_other),
                            }
                        )
                    baseline_diag_holders = cur_other

            samples.append(
                {
                    "tick": tick,
                    "ts": rss_snap.get("ts", utc_iso()),
                    "probe_status": tick_report.get("status"),
                    "verified": tick_verified,
                    "total_rss_mb": total_mb,
                    "modem_pids": {d: sorted(modem_pids[d]) for d in MODEM_DAEMONS},
                    "diag_holder_pids": sorted(holder_pids),
                }
            )

            if tick + 1 < num_ticks and interval_sec > 0 and not stop_event.is_set():
                sleep_fn(interval_sec)

        oom_post = oom_fn()
        dmesg_accessible, new_oom_count, new_oom = _compute_new_oom(oom_pre, oom_post)
        elapsed_sec = round(max(0.0, clock_fn() - t0), 2)
        duration_nominal_sec = round(
            max(0, len(samples) - 1) * interval_sec if len(samples) > 1 else duration_sec,
            2,
        )

        rild_qmuxd_restarts = sum(modem_mon.restarts.values())
        dead_modem_daemons = modem_mon.dead()
        total_prod_restarts = sum(prod_mon.restarts.values())
        restarted_processes = [p for p, c in prod_mon.restarts.items() if c > 0]

        max_modem_restarts = int(GRADUATION_CRITERIA["max_rild_qmuxd_restarts"])
        max_diag_events = int(GRADUATION_CRITERIA["max_diag_interference_events"])

        fail_reasons: List[str] = []
        inconclusive_reasons: List[str] = []

        if peak_total_mb >= rss_budget_mb:
            fail_reasons.append(
                f"peak total RSS {round(peak_total_mb, 2)} MB >= {rss_budget_mb} MB budget"
            )
        if new_oom_count > 0:
            fail_reasons.append(f"{new_oom_count} new OOM event(s) detected")
        if rild_qmuxd_restarts > max_modem_restarts:
            fail_reasons.append(
                f"rild/qmuxd restarts {rild_qmuxd_restarts} > allowed {max_modem_restarts} "
                f"({modem_mon.restarts})"
            )
        if dead_modem_daemons:
            fail_reasons.append(
                f"modem daemon(s) died during soak ({', '.join(dead_modem_daemons)})"
            )
        if diag_interference_events > max_diag_events:
            fail_reasons.append(
                f"/dev/diag interference events {diag_interference_events} > allowed {max_diag_events}"
            )
        if total_prod_restarts > 0:
            fail_reasons.append(
                f"{total_prod_restarts} production daemon restart(s) detected "
                f"({', '.join(restarted_processes)})"
            )

        if not live_dms_or_nas_verified:
            inconclusive_reasons.append(
                "no verified live DMS or NAS channel observed during soak"
            )
        if not dmesg_accessible:
            inconclusive_reasons.append("dmesg not accessible; cannot verify zero OOM events")

        if stop_event.is_set():
            status = "STOPPED"
            reason = "; ".join(["soak interrupted by signal"] + fail_reasons)
        elif fail_reasons:
            status = "FAIL"
            reason = "; ".join(fail_reasons + inconclusive_reasons)
        elif inconclusive_reasons:
            status = "STANDBY" if not live_dms_or_nas_verified else "INCONCLUSIVE"
            reason = "; ".join(inconclusive_reasons)
        else:
            status = "PASS"
            reason = (
                f"modem_ctrl soak passed ({duration_nominal_sec}s, peak RSS {round(peak_total_mb, 2)} MB "
                f"< {rss_budget_mb} MB, 0 rild/qmuxd restarts, 0 /dev/diag interference, 0 OOM)"
            )

        report: Dict[str, Any] = {
            "schema_version": 1,
            "ts_start": ts_start,
            "ts_end": utc_iso(),
            "status": status,
            "reason": reason,
            "synthetic_values": 0,
            "rss_budget_mb": rss_budget_mb,
            "peak_total_rss_mb": round(peak_total_mb, 2),
            "samples_count": len(samples),
            "verified_ticks": verified_ticks,
            "live_dms_or_nas_verified": live_dms_or_nas_verified,
            "interval_sec": interval_sec,
            "duration_nominal_sec": duration_nominal_sec,
            "elapsed_sec": elapsed_sec,
            "dmesg_accessible": dmesg_accessible,
            "new_oom_count": new_oom_count,
            "new_oom_events": new_oom,
            "production_restarts": dict(prod_mon.restarts),
            "restarted_processes": restarted_processes,
            "rild_qmuxd_restarts": rild_qmuxd_restarts,
            "modem_daemon_restarts": dict(modem_mon.restarts),
            "dead_modem_daemons": dead_modem_daemons,
            "diag_interference_events": diag_interference_events,
            "diag_interference_log": diag_interference_log,
            "cold_reboot_soak_verified": bool(cold_reboot_soak_verified),
            "samples": samples,
        }

        soak_file = out_path / f"soak_{ts_slug}.json"
        latest_file = out_path / Path(DEFAULT_SOAK_REPORT_PATH).name
        write_json_atomic(soak_file, report, mode=0o644)
        write_json_atomic(latest_file, report, mode=0o644)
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
        description=(
            "30-minute periodic ModemCtrlProbe soak runner "
            f"(requires {ENV_OPT_IN}=1)."
        )
    )
    p.add_argument(
        "--duration",
        type=float,
        default=float(SOAK_DURATION_S),
        help=f"Soak duration in seconds (default: {SOAK_DURATION_S} = 30 min).",
    )
    p.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_SAMPLE_INTERVAL_SEC,
        help="Seconds between polling ticks (default: 60.0).",
    )
    p.add_argument(
        "--out-dir",
        type=Path,
        default=Path(DEFAULT_OUT_DIR),
        help="Output directory for latest_soak.json.",
    )
    p.add_argument(
        "--rss-budget-mb",
        type=float,
        default=RSS_BUDGET_MB,
        help=f"Combined RSS budget in MB (default: {RSS_BUDGET_MB}).",
    )
    p.add_argument("--lockfile", default=DEFAULT_LOCKFILE)
    p.add_argument("--soak-lockfile", default=None)
    p.add_argument("--report-path", default=DEFAULT_REPORT_PATH)
    p.add_argument("--proc-root", default="/proc")
    p.add_argument("--diag-path", default=DEFAULT_DIAG_PATH)
    p.add_argument("--at-timeout", type=float, default=DEFAULT_AT_TIMEOUT)
    p.add_argument("--qmi-timeout", type=float, default=DEFAULT_QMI_TIMEOUT)
    p.add_argument(
        "--cold-reboot-soak-verified",
        action="store_true",
        help="Record that cold reboot soak verification succeeded.",
    )
    p.add_argument("--json", action="store_true", help="Emit JSON report to stdout.")
    return p


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    env: Optional[Dict[str, str]] = None,
) -> int:
    args = build_arg_parser().parse_args(argv)
    cfg = ProbeConfig(
        lockfile=args.lockfile,
        report_path=args.report_path,
        smd_globs=DEFAULT_SMD_GLOBS,
        smd_at_ports=DEFAULT_SMD_AT_PORTS,
        qmux_socket_globs=DEFAULT_QMUX_SOCKET_GLOBS,
        proc_root=args.proc_root,
        at_commands=READONLY_AT_COMMANDS,
        at_timeout=args.at_timeout,
        qmi_timeout=args.qmi_timeout,
    )
    report = run_soak(
        cfg,
        duration_sec=args.duration,
        interval_sec=args.interval,
        out_dir=args.out_dir,
        soak_lockfile=args.soak_lockfile,
        diag_path=args.diag_path,
        rss_budget_mb=args.rss_budget_mb,
        cold_reboot_soak_verified=bool(args.cold_reboot_soak_verified),
        env=env,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"[MODEM-CTRL SOAK] status={report['status']} "
            f"peak_rss={report['peak_total_rss_mb']}MB "
            f"rild_qmuxd_restarts={report['rild_qmuxd_restarts']} "
            f"diag_interference={report['diag_interference_events']} "
            f"oom={report['new_oom_count']} reason={report['reason']!r}"
        )
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
