#!/usr/bin/env python3
"""Two-stage isolated SMD AT and QMI capability probe orchestrator and CLI.

Stage 1 (always passive, zero device writes):
- Scans ``/dev/smd*``, ``/dev/smdcntl*``, ``/dev/at_usb*``, and ``qmuxd`` Unix
  sockets via ``lstat`` / ``stat`` only.
- Maps all ``/proc/<pid>/fd`` open-FD holders (``rild``, ``qmuxd``,
  ``lte_watch.py``, or other processes).

Stage 2 (opt-in only, gated by ``DECK_LAB_MODEM_PROBE=1`` and exclusive ``flock``):
- Skips any exclusive character device held by ``rild``, ``qmuxd``, ``lte_watch.py``,
  or any other process with ``STANDBY_NODE_BUSY``; allows client connects to shared
  ``qmuxd``-held Unix domain sockets (``qmux_socket``).
- Probes uncontested serial nodes using the strict read-only AT allowlist
  (``AT``, ``ATI``, ``AT+CGMR``, ``AT+CSQ``, ``AT+CFUN?``) bounded to 1.5s via
  ``select``.
- Probes uncontested QMI endpoints and ``qmuxd`` sockets using stdlib QMUX
  framing for read-only DMS (``0x02``) and NAS (``0x03``) queries, releasing
  every allocated client ID on exit, timeout, ``SIGTERM``, or ``SIGINT``.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import signal
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from . import (
    DEFAULT_AT_TIMEOUT,
    DEFAULT_LOCKFILE,
    DEFAULT_POLL_INTERVAL_S,
    DEFAULT_QMI_TIMEOUT,
    DEFAULT_QMUX_SOCKET_GLOBS,
    DEFAULT_REPORT_PATH,
    DEFAULT_SMD_GLOBS,
    ENV_OPT_IN,
    GRADUATION_CRITERIA,
    READONLY_AT_COMMANDS,
    RSS_BUDGET_MB,
    STANDBY_LOCK_CONTENDED,
    STANDBY_NODE_ABSENT,
    STANDBY_NODE_BUSY,
    STANDBY_NO_LISTENER,
    STANDBY_OPT_IN_REQUIRED,
    STANDBY_PERMISSION_DENIED,
    STANDBY_UNSUPPORTED,
    UNVERIFIED_HARDWARE_ASSUMPTIONS,
)
from .at_probe import probe_at_serial_node, validate_at_commands
from .inventory import _read_proc_identity, find_node_holders, run_stage1_inventory
from .qmi_qmux import probe_qmi_endpoint

try:
    from deck.lab.runtime import (
        acquire_exclusive_lock,
        is_opt_in_enabled as _runtime_is_opt_in_enabled,
        release_exclusive_lock,
        utc_iso as _utc_iso,
        write_json_atomic as _runtime_write_json_atomic,
    )
    from deck.lab.soak import (
        DEFAULT_PRODUCTION_PROC_PATTERNS,
        check_dmesg_oom,
        run_soak,
        sample_combined_rss,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import (  # type: ignore
        acquire_exclusive_lock,
        is_opt_in_enabled as _runtime_is_opt_in_enabled,
        release_exclusive_lock,
        utc_iso as _utc_iso,
        write_json_atomic as _runtime_write_json_atomic,
    )
    from soak import (  # type: ignore
        DEFAULT_PRODUCTION_PROC_PATTERNS,
        check_dmesg_oom,
        run_soak,
        sample_combined_rss,
    )


TRACKED_MODEM_DAEMONS: Tuple[str, ...] = ("rild", "qmuxd")


def snapshot_daemon_pids(
    proc_root: str = "/proc",
    daemon_names: Sequence[str] = TRACKED_MODEM_DAEMONS,
) -> Dict[str, Set[int]]:
    """Scan ``proc_root`` and return active PID sets for each tracked daemon name."""
    tracked = set(daemon_names)
    pids_by_daemon: Dict[str, Set[int]] = {name: set() for name in daemon_names}
    if not os.path.isdir(proc_root):
        return pids_by_daemon
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return pids_by_daemon

    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        comm, argv = _read_proc_identity(proc_root, entry)
        matched: Optional[str] = None
        if comm in tracked:
            matched = comm
        else:
            for arg in argv:
                base = os.path.basename(arg)
                if base in tracked:
                    matched = base
                    break
        if matched is not None:
            pids_by_daemon[matched].add(pid)
    return pids_by_daemon


def detect_diag_interference(
    *,
    diag_path: str = "/dev/diag",
    proc_root: str = "/proc",
    baseline_holder_pids: Optional[Set[int]] = None,
    self_pid: Optional[int] = None,
) -> Dict[str, Any]:
    """Detect ``/dev/diag`` interference events (unexpected holders or lte_watch churn)."""
    my_pid = os.getpid() if self_pid is None else self_pid
    holders = find_node_holders([diag_path], proc_root=proc_root, self_pid=-1).get(diag_path, [])
    current_pids = {int(h["pid"]) for h in holders if isinstance(h.get("pid"), int)}
    self_holding = my_pid in current_pids
    reasons: List[str] = []
    if self_holding:
        reasons.append(f"self_pid_{my_pid}_opened_diag")
    if baseline_holder_pids is not None:
        new_holders = sorted(current_pids - baseline_holder_pids)
        lost_holders = sorted(baseline_holder_pids - current_pids)
        if new_holders:
            reasons.append(f"new_diag_holders:{new_holders}")
        if lost_holders:
            reasons.append(f"lost_diag_holders:{lost_holders}")
    return {
        "interference": bool(reasons),
        "reasons": reasons,
        "holder_pids": sorted(current_pids),
        "holders": holders,
    }


@dataclasses.dataclass
class ProbeConfig:
    lockfile: str = DEFAULT_LOCKFILE
    report_path: Optional[str] = DEFAULT_REPORT_PATH
    smd_globs: Tuple[str, ...] = DEFAULT_SMD_GLOBS
    qmux_socket_globs: Tuple[str, ...] = DEFAULT_QMUX_SOCKET_GLOBS
    proc_root: str = "/proc"
    diag_path: str = "/dev/diag"
    at_commands: Tuple[str, ...] = READONLY_AT_COMMANDS
    at_timeout: float = DEFAULT_AT_TIMEOUT
    qmi_timeout: float = DEFAULT_QMI_TIMEOUT
    soak_minutes: float = 0.0
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S
    cold_reboot_verified: bool = False


def is_opt_in_enabled(env: Optional[Dict[str, str]] = None) -> bool:
    """Return True only when ``DECK_LAB_MODEM_PROBE`` is explicitly set to ``"1"``."""
    return _runtime_is_opt_in_enabled(ENV_OPT_IN, env=env)


def write_report(report: Dict[str, object], report_path: Optional[str]) -> bool:
    """Atomically persist the JSON report via temp file + ``os.fsync`` + ``os.replace``."""
    if not report_path:
        return False
    try:
        _runtime_write_json_atomic(report_path, report)
        return True
    except OSError:
        return False


def _build_report(
    status: str,
    stage2_status: str,
    inventory: List[Dict[str, object]],
    proc_holders: Dict[str, List[Dict[str, object]]],
    stage2_results: List[Dict[str, object]],
    verified_channels: List[str],
    config: ProbeConfig,
) -> Dict[str, object]:
    return {
        "timestamp": _utc_iso(),
        "status": status,
        "stage1_status": "COMPLETED",
        "stage2_status": stage2_status,
        "stage1_writes": 0,
        "synthetic_values": 0,
        "opt_in_env": ENV_OPT_IN,
        "lockfile": config.lockfile,
        "inventory": inventory,
        "proc_holders": proc_holders,
        "stage2_results": stage2_results,
        "verified_channels": verified_channels,
        "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
        "graduation_criteria": GRADUATION_CRITERIA,
    }


def _aggregate_stage2_status(
    inventory: List[Dict[str, object]],
    stage2_results: List[Dict[str, object]],
    verified_channels: List[str],
    stopped: bool,
) -> Tuple[str, str]:
    """Compute ``(overall_status, stage2_status)`` without fabricating results."""
    if stopped:
        return "STOPPED", "STOPPED"
    if not inventory:
        return STANDBY_NODE_ABSENT, STANDBY_NODE_ABSENT
    if verified_channels:
        return "PASS", "VERIFIED"

    statuses = [str(r.get("status", STANDBY_UNSUPPORTED)) for r in stage2_results]
    if statuses and all(s == STANDBY_NODE_BUSY for s in statuses):
        return STANDBY_NODE_BUSY, STANDBY_NODE_BUSY
    if statuses and all(s == STANDBY_NO_LISTENER for s in statuses):
        return STANDBY_NO_LISTENER, STANDBY_NO_LISTENER
    if statuses and all(s == STANDBY_PERMISSION_DENIED for s in statuses):
        return STANDBY_PERMISSION_DENIED, STANDBY_PERMISSION_DENIED
    if statuses and all(s == STANDBY_NODE_ABSENT for s in statuses):
        return STANDBY_NODE_ABSENT, STANDBY_NODE_ABSENT
    return STANDBY_UNSUPPORTED, STANDBY_UNSUPPORTED


class ModemCtrlProbe:
    """Orchestrates Stage 1 passive inventory and Stage 2 gated AT/QMI probing."""

    def __init__(
        self,
        config: ProbeConfig,
        env: Optional[Dict[str, str]] = None,
        *,
        sample_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        oom_fn: Optional[Callable[[], Dict[str, Any]]] = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.env = os.environ if env is None else env
        self._lock_fd: Optional[int] = None
        self._stop_event = threading.Event()
        self._sample_fn = sample_fn
        self._oom_fn = oom_fn
        self._clock_fn = clock_fn
        self._sleep_fn = sleep_fn

    def request_stop(self, signum: Optional[int] = None, _frame: object = None) -> None:
        self._stop_event.set()

    def _probe_inventory_once(
        self,
        inventory: List[Dict[str, object]],
        validated_at: Tuple[str, ...],
    ) -> Tuple[List[Dict[str, object]], List[str]]:
        stage2_results: List[Dict[str, object]] = []
        verified_channels: List[str] = []

        for node in inventory:
            if self._stop_event.is_set():
                break

            path = str(node["path"])
            kind = str(node["kind"])
            holders = list(node.get("holders", []))  # type: ignore[arg-type]
            is_shared_socket = bool(
                node.get("shared_socket")
                or kind == "qmux_socket"
                or node.get("file_type") == "socket"
            )

            if node.get("busy") or (not is_shared_socket and holders):
                stage2_results.append(
                    {
                        "path": path,
                        "kind": kind,
                        "protocol": "SKIPPED",
                        "status": STANDBY_NODE_BUSY,
                        "holders": holders,
                        "raw_excerpts": {},
                        "parsed_telemetry": {"verified": False},
                        "client_ids_released": [],
                    }
                )
                continue

            if not node.get("exists"):
                stage2_results.append(
                    {
                        "path": path,
                        "kind": kind,
                        "protocol": "SKIPPED",
                        "status": STANDBY_NODE_ABSENT,
                        "holders": [],
                        "raw_excerpts": {},
                        "parsed_telemetry": {"verified": False},
                        "client_ids_released": [],
                    }
                )
                continue

            if kind in ("at_usb", "smd_at"):
                res = probe_at_serial_node(
                    path=path,
                    commands=validated_at,
                    timeout=self.config.at_timeout,
                    stop_event=self._stop_event,
                )
            elif kind in ("qmi_smdcntl", "qmux_socket"):
                is_sock = kind == "qmux_socket" or node.get("file_type") == "socket"
                res = probe_qmi_endpoint(
                    path=path,
                    is_unix_socket=is_sock,
                    timeout=self.config.qmi_timeout,
                    stop_event=self._stop_event,
                )
            else:
                res = {
                    "path": path,
                    "protocol": "UNKNOWN",
                    "status": STANDBY_UNSUPPORTED,
                    "raw_excerpts": {},
                    "parsed_telemetry": {"verified": False},
                    "client_ids_released": [],
                }

            res["kind"] = kind
            stage2_results.append(res)
            if res.get("status") == "VERIFIED":
                verified_channels.append(path)

        return stage2_results, verified_channels

    @staticmethod
    def _results_have_live_dms_or_nas(stage2_results: Sequence[Dict[str, object]]) -> bool:
        for res in stage2_results:
            if res.get("status") != "VERIFIED":
                continue
            parsed = res.get("parsed_telemetry")
            if isinstance(parsed, dict) and parsed.get("verified") is True:
                if (
                    res.get("protocol") in ("QMI_QMUX", "QMI", "DMS", "NAS")
                    or parsed.get("dms")
                    or parsed.get("nas")
                ):
                    return True
        return False

    def run(self) -> Tuple[int, Dict[str, object]]:
        """Execute Stage 1 (always) and Stage 2 (if opted in) and return ``(code, report)``."""
        # Validate AT allowlist up front before touching any files or hardware.
        validated_at = validate_at_commands(self.config.at_commands)

        # Stage 1: passive inventory + /proc holder scan (ZERO device writes).
        inventory, proc_holders = run_stage1_inventory(
            smd_globs=self.config.smd_globs,
            qmux_socket_globs=self.config.qmux_socket_globs,
            proc_root=self.config.proc_root,
        )

        # Stage 2 opt-in gate.
        if not is_opt_in_enabled(self.env):
            report = _build_report(
                status=STANDBY_OPT_IN_REQUIRED,
                stage2_status=STANDBY_OPT_IN_REQUIRED,
                inventory=inventory,
                proc_holders=proc_holders,
                stage2_results=[],
                verified_channels=[],
                config=self.config,
            )
            write_report(report, self.config.report_path)
            return 0, report

        # Stage 2 exclusive non-blocking flock guard (refuses symlinks).
        self._lock_fd = acquire_exclusive_lock(self.config.lockfile)
        if self._lock_fd is None:
            report = _build_report(
                status=STANDBY_LOCK_CONTENDED,
                stage2_status=STANDBY_LOCK_CONTENDED,
                inventory=inventory,
                proc_holders=proc_holders,
                stage2_results=[],
                verified_channels=[],
                config=self.config,
            )
            write_report(report, self.config.report_path)
            return 0, report

        prev_sigterm = None
        prev_sigint = None
        installed_signals = False
        if threading.current_thread() is threading.main_thread():
            prev_sigterm = signal.signal(signal.SIGTERM, self.request_stop)
            prev_sigint = signal.signal(signal.SIGINT, self.request_stop)
            installed_signals = True

        stage2_results: List[Dict[str, object]] = []
        verified_channels: List[str] = []
        soak_report: Optional[Dict[str, Any]] = None

        try:
            if self.config.soak_minutes > 0:
                duration_sec = float(self.config.soak_minutes) * 60.0
                interval_sec = max(0.0, float(self.config.poll_interval_s))
                prev_daemon_pids = snapshot_daemon_pids(self.config.proc_root)
                baseline_diag = detect_diag_interference(
                    diag_path=self.config.diag_path,
                    proc_root=self.config.proc_root,
                )
                baseline_diag_pids: Set[int] = set(baseline_diag["holder_pids"])
                counters = {
                    "rild_qmuxd_restarts": 0,
                    "diag_interference_events": 0,
                    "poll_cycles": 0,
                }
                restart_events: List[Dict[str, Any]] = []
                diag_events: List[Dict[str, Any]] = []
                any_live_dms_or_nas = False
                last_results: List[Dict[str, object]] = []
                last_verified: List[str] = []

                def _poll_tick(tick_idx: int, tick_elapsed: float) -> Dict[str, Any]:
                    nonlocal prev_daemon_pids, any_live_dms_or_nas, last_results, last_verified
                    counters["poll_cycles"] += 1

                    # 1. Track rild and qmuxd PIDs for restarts/crashes.
                    cur_pids = snapshot_daemon_pids(self.config.proc_root)
                    tick_restarts: List[Dict[str, Any]] = []
                    for daemon in TRACKED_MODEM_DAEMONS:
                        old_set = prev_daemon_pids.get(daemon, set())
                        new_set = cur_pids.get(daemon, set())
                        if old_set != new_set:
                            counters["rild_qmuxd_restarts"] += 1
                            ev = {
                                "tick": tick_idx,
                                "elapsed_sec": tick_elapsed,
                                "daemon": daemon,
                                "old_pids": sorted(old_set),
                                "new_pids": sorted(new_set),
                            }
                            tick_restarts.append(ev)
                            restart_events.append(ev)
                    prev_daemon_pids = cur_pids

                    # 2. Detect /dev/diag interference events.
                    diag_check = detect_diag_interference(
                        diag_path=self.config.diag_path,
                        proc_root=self.config.proc_root,
                        baseline_holder_pids=baseline_diag_pids,
                    )
                    if diag_check["interference"]:
                        counters["diag_interference_events"] += 1
                        diag_events.append(
                            {
                                "tick": tick_idx,
                                "elapsed_sec": tick_elapsed,
                                "reasons": diag_check["reasons"],
                                "holder_pids": diag_check["holder_pids"],
                            }
                        )

                    # 3. Run one Stage 2 probe pass across inventory.
                    tick_inv, _ = run_stage1_inventory(
                        smd_globs=self.config.smd_globs,
                        qmux_socket_globs=self.config.qmux_socket_globs,
                        proc_root=self.config.proc_root,
                    )
                    tick_res, tick_ver = self._probe_inventory_once(tick_inv, validated_at)
                    last_results = tick_res
                    last_verified = tick_ver
                    if self._results_have_live_dms_or_nas(tick_res):
                        any_live_dms_or_nas = True

                    return {
                        "verified_channels": tick_ver,
                        "daemon_pids": {k: sorted(v) for k, v in cur_pids.items()},
                        "restarts_this_tick": len(tick_restarts),
                        "diag_interference": diag_check["interference"],
                    }

                out_dir = (
                    os.path.dirname(os.path.abspath(self.config.report_path))
                    if self.config.report_path
                    else os.path.dirname(os.path.abspath(self.config.lockfile))
                )
                effective_sample_fn = (
                    self._sample_fn
                    if self._sample_fn is not None
                    else lambda: sample_combined_rss(
                        proc_root=self.config.proc_root,
                        production_patterns=DEFAULT_PRODUCTION_PROC_PATTERNS,
                        lab_patterns=("modem_ctrl_probe",),
                    )
                )
                effective_oom_fn = (
                    self._oom_fn if self._oom_fn is not None else check_dmesg_oom
                )
                soak_report = run_soak(
                    out_dir=out_dir,
                    duration_sec=duration_sec,
                    interval_sec=interval_sec,
                    min_duration_sec=duration_sec,
                    rss_budget_mb=RSS_BUDGET_MB,
                    proc_root=self.config.proc_root,
                    sample_fn=effective_sample_fn,
                    oom_fn=effective_oom_fn,
                    on_tick=_poll_tick,
                    clock_fn=self._clock_fn,
                    sleep_fn=self._sleep_fn,
                    stop_event=self._stop_event,
                    write_files=False,
                )
                stage2_results = last_results
                verified_channels = last_verified

                soak_report["module"] = "modem_ctrl_probe"
                soak_report["rild_qmuxd_restarts"] = counters["rild_qmuxd_restarts"]
                soak_report["diag_interference_events"] = counters["diag_interference_events"]
                soak_report["poll_cycles"] = counters["poll_cycles"]
                soak_report["counters"] = dict(counters)
                soak_report["restart_events"] = restart_events[:50]
                soak_report["diag_interference_details"] = diag_events[:50]
                soak_report["verified_live_dms_or_nas"] = any_live_dms_or_nas
                soak_report["cold_reboot_verified"] = bool(self.config.cold_reboot_verified)

                extra_failures = list(soak_report.get("failure_reasons") or [])
                if counters["rild_qmuxd_restarts"] > int(
                    GRADUATION_CRITERIA["max_rild_qmuxd_restarts"]  # type: ignore[arg-type]
                ):
                    extra_failures.append(
                        f"rild_qmuxd_restarts={counters['rild_qmuxd_restarts']} > 0"
                    )
                if counters["diag_interference_events"] > int(
                    GRADUATION_CRITERIA["max_diag_interference_events"]  # type: ignore[arg-type]
                ):
                    extra_failures.append(
                        f"diag_interference_events={counters['diag_interference_events']} > 0"
                    )
                soak_report["failure_reasons"] = extra_failures
                soak_report["status"] = "PASS" if not extra_failures else "FAIL"

                ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
                soak_file = os.path.join(out_dir, f"soak_{ts_slug}.json")
                latest_file = os.path.join(out_dir, "latest_soak.json")
                _runtime_write_json_atomic(soak_file, soak_report, dir_mode=0o700)
                _runtime_write_json_atomic(latest_file, soak_report, dir_mode=0o700)
                soak_report["soak_file"] = soak_file
                soak_report["latest_file"] = latest_file
            else:
                stage2_results, verified_channels = self._probe_inventory_once(
                    inventory, validated_at
                )

            overall_status, stage2_status = _aggregate_stage2_status(
                inventory=inventory,
                stage2_results=stage2_results,
                verified_channels=verified_channels,
                stopped=self._stop_event.is_set(),
            )
            report = _build_report(
                status=overall_status,
                stage2_status=stage2_status,
                inventory=inventory,
                proc_holders=proc_holders,
                stage2_results=stage2_results,
                verified_channels=verified_channels,
                config=self.config,
            )
            report["verified_live_dms_or_nas"] = (
                bool(soak_report["verified_live_dms_or_nas"])
                if soak_report is not None
                else self._results_have_live_dms_or_nas(stage2_results)
            )
            if soak_report is not None:
                report["soak"] = soak_report
            write_report(report, self.config.report_path)
            return 0, report
        finally:
            release_exclusive_lock(self._lock_fd)
            self._lock_fd = None
            if installed_signals:
                signal.signal(signal.SIGTERM, prev_sigterm)
                signal.signal(signal.SIGINT, prev_sigint)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Isolated two-stage SMD AT and QMI capability probe for TB-X704V "
            "(Stage 1 passive inventory; Stage 2 opt-in read-only AT/QMI queries)."
        )
    )
    parser.add_argument("--lockfile", default=DEFAULT_LOCKFILE)
    parser.add_argument("--report-path", default=DEFAULT_REPORT_PATH)
    parser.add_argument("--proc-root", default="/proc")
    parser.add_argument("--at-timeout", type=float, default=DEFAULT_AT_TIMEOUT)
    parser.add_argument("--qmi-timeout", type=float, default=DEFAULT_QMI_TIMEOUT)
    parser.add_argument(
        "--smd-glob",
        action="append",
        dest="smd_globs",
        default=None,
        help="Override/add Stage 1 SMD/AT device glob pattern (repeatable).",
    )
    parser.add_argument(
        "--qmux-glob",
        action="append",
        dest="qmux_socket_globs",
        default=None,
        help="Override/add Stage 1 qmuxd Unix socket glob pattern (repeatable).",
    )
    parser.add_argument(
        "--at-cmd",
        action="append",
        dest="at_commands",
        default=None,
        help="Read-only AT command from allowlist (repeatable).",
    )
    parser.add_argument(
        "--soak-minutes",
        type=float,
        default=0.0,
        help="Periodic polling soak duration in minutes (0 = single-shot, 30 = graduation soak).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL_S,
        help=f"Seconds between periodic soak polls (default: {DEFAULT_POLL_INTERVAL_S}).",
    )
    parser.add_argument(
        "--diag-path",
        default="/dev/diag",
        help="Path to Qualcomm DIAG device for interference monitoring (default: /dev/diag).",
    )
    parser.add_argument(
        "--cold-reboot-verified",
        action="store_true",
        help="Operator attestation that cold-reboot soak test passed on TB-X704V.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    config = ProbeConfig(
        lockfile=args.lockfile,
        report_path=args.report_path,
        smd_globs=tuple(args.smd_globs) if args.smd_globs else DEFAULT_SMD_GLOBS,
        qmux_socket_globs=(
            tuple(args.qmux_socket_globs)
            if args.qmux_socket_globs
            else DEFAULT_QMUX_SOCKET_GLOBS
        ),
        proc_root=args.proc_root,
        diag_path=args.diag_path,
        at_commands=tuple(args.at_commands) if args.at_commands else READONLY_AT_COMMANDS,
        at_timeout=args.at_timeout,
        qmi_timeout=args.qmi_timeout,
        soak_minutes=float(args.soak_minutes),
        poll_interval_s=float(args.poll_interval),
        cold_reboot_verified=bool(args.cold_reboot_verified),
    )
    probe = ModemCtrlProbe(config)
    code, report = probe.run()
    print(json.dumps(report, indent=2, sort_keys=True), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
