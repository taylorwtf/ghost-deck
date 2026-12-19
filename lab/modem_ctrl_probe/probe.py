#!/usr/bin/env python3
"""Two-stage isolated SMD AT and QMI capability probe orchestrator and CLI.

Stage 1 (always passive, zero device writes):
- Scans ``/dev/smd*``, ``/dev/smdcntl*``, ``/dev/at_usb*``, and ``qmuxd`` Unix
  sockets via ``lstat`` / ``stat`` only.
- Maps all ``/proc/<pid>/fd`` open-FD holders (``rild``, ``qmuxd``,
  ``lte_watch.py``, or other processes).

Stage 2 (opt-in only, gated by ``DECK_LAB_MODEM_PROBE=1`` and exclusive ``flock``):
- Skips any node held by ``rild``, ``qmuxd``, ``lte_watch.py``, or any other
  process with ``STANDBY_NODE_BUSY``.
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
import errno
import fcntl
import json
import os
import signal
import sys
import threading
import time
from typing import Dict, List, Optional, Sequence, Tuple

from . import (
    DEFAULT_AT_TIMEOUT,
    DEFAULT_LOCKFILE,
    DEFAULT_QMI_TIMEOUT,
    DEFAULT_QMUX_SOCKET_GLOBS,
    DEFAULT_REPORT_PATH,
    DEFAULT_SMD_GLOBS,
    ENV_OPT_IN,
    GRADUATION_CRITERIA,
    READONLY_AT_COMMANDS,
    STANDBY_LOCK_CONTENDED,
    STANDBY_NODE_ABSENT,
    STANDBY_NODE_BUSY,
    STANDBY_OPT_IN_REQUIRED,
    STANDBY_PERMISSION_DENIED,
    STANDBY_UNSUPPORTED,
    UNVERIFIED_HARDWARE_ASSUMPTIONS,
)
from .at_probe import probe_at_serial_node, validate_at_commands
from .inventory import run_stage1_inventory
from .qmi_qmux import probe_qmi_endpoint


@dataclasses.dataclass
class ProbeConfig:
    lockfile: str = DEFAULT_LOCKFILE
    report_path: Optional[str] = DEFAULT_REPORT_PATH
    smd_globs: Tuple[str, ...] = DEFAULT_SMD_GLOBS
    qmux_socket_globs: Tuple[str, ...] = DEFAULT_QMUX_SOCKET_GLOBS
    proc_root: str = "/proc"
    at_commands: Tuple[str, ...] = READONLY_AT_COMMANDS
    at_timeout: float = DEFAULT_AT_TIMEOUT
    qmi_timeout: float = DEFAULT_QMI_TIMEOUT


def _utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def is_opt_in_enabled(env: Optional[Dict[str, str]] = None) -> bool:
    """Return True only when ``DECK_LAB_MODEM_PROBE`` is explicitly set to ``"1"``."""
    source = os.environ if env is None else env
    return source.get(ENV_OPT_IN, "").strip() == "1"


def acquire_exclusive_lock(lockfile_path: str) -> Optional[int]:
    """Acquire a non-blocking exclusive ``flock`` on ``lockfile_path``.

    Refuses symlinks via ``os.path.islink`` and ``os.O_NOFOLLOW``.
    Returns the open file descriptor on success, or ``None`` if contended or unsafe.
    """
    parent = os.path.dirname(os.path.abspath(lockfile_path))
    if parent:
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            return None
    if os.path.islink(lockfile_path):
        return None

    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(lockfile_path, flags, 0o600)
    except OSError:
        return None

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            return None
        return None

    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    except OSError:
        pass
    return fd


def release_exclusive_lock(fd: Optional[int]) -> None:
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def write_report(report: Dict[str, object], report_path: Optional[str]) -> bool:
    """Atomically persist the JSON report via temp file + ``os.replace``."""
    if not report_path:
        return False
    try:
        parent = os.path.dirname(os.path.abspath(report_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{report_path}.tmp.{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, report_path)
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
    ) -> None:
        self.config = config
        self.env = os.environ if env is None else env
        self._lock_fd: Optional[int] = None
        self._stop_event = threading.Event()

    def request_stop(self, signum: Optional[int] = None, _frame: object = None) -> None:
        self._stop_event.set()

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

        try:
            for node in inventory:
                if self._stop_event.is_set():
                    break

                path = str(node["path"])
                kind = str(node["kind"])
                holders = list(node.get("holders", []))  # type: ignore[arg-type]

                if node.get("busy") or holders:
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
        at_commands=tuple(args.at_commands) if args.at_commands else READONLY_AT_COMMANDS,
        at_timeout=args.at_timeout,
        qmi_timeout=args.qmi_timeout,
    )
    probe = ModemCtrlProbe(config)
    code, report = probe.run()
    print(json.dumps(report, indent=2, sort_keys=True), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
