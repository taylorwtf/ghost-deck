#!/usr/bin/env python3
"""Deterministic self-healing teardown and detached deadman watchdog.

Guarantees that all ephemeral lab network state (``wg-lab0`` / ``wg-lab1``
interfaces, temporary HTB ``qdisc`` rules, and ``0600`` ephemeral key files)
is cleaned up on:
- normal completion (``try ... finally``),
- ``atexit`` interpreter shutdown,
- ``SIGINT`` / ``SIGTERM`` signal receipt, or
- parent process crash / ``SIGKILL`` / deadman duration expiry via a detached
  watchdog subprocess (``start_new_session=True``).

Never uses ``veth``, ``vxlan``, ``nftables``, or loadable kernel modules.
"""

from __future__ import annotations

import argparse
import atexit
import dataclasses
import json
import os
import select
import signal
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

if __package__ in (None, ""):  # pragma: no cover - direct watchdog invocation
    _pkg_parent = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    if _pkg_parent not in sys.path:
        sys.path.insert(0, _pkg_parent)

CommandRunner = Callable[[Sequence[str], float], Tuple[int, str, str]]


def _default_run(cmd: Sequence[str], timeout: float = 5.0) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired:
        return 124, "", f"timed out after {timeout}s"
    except OSError as exc:
        return 126, "", str(exc)


@dataclasses.dataclass
class TeardownPlan:
    """Ordered cleanup plan serialized for both in-process and watchdog teardown."""

    wg_interfaces: List[str] = dataclasses.field(default_factory=list)
    wg_netns: List[str] = dataclasses.field(default_factory=list)
    htb_interface: Optional[str] = None
    htb_restore_kind: Optional[str] = None
    ephemeral_pids: List[int] = dataclasses.field(default_factory=list)
    ephemeral_files: List[str] = dataclasses.field(default_factory=list)
    ip_path: str = "ip"
    tc_path: str = "tc"
    disarm_sentinel: Optional[str] = None
    trigger_log_path: Optional[str] = None
    run_token: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "wg_interfaces": list(self.wg_interfaces),
            "wg_netns": list(self.wg_netns),
            "htb_interface": self.htb_interface,
            "htb_restore_kind": self.htb_restore_kind,
            "ephemeral_pids": [int(p) for p in self.ephemeral_pids if int(p) > 0],
            "ephemeral_files": list(self.ephemeral_files),
            "ip_path": self.ip_path,
            "tc_path": self.tc_path,
            "disarm_sentinel": self.disarm_sentinel,
            "trigger_log_path": self.trigger_log_path,
            "run_token": self.run_token,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TeardownPlan":
        return cls(
            wg_interfaces=list(data.get("wg_interfaces") or []),
            wg_netns=list(data.get("wg_netns") or []),
            htb_interface=data.get("htb_interface"),
            htb_restore_kind=data.get("htb_restore_kind"),
            ephemeral_pids=[int(p) for p in (data.get("ephemeral_pids") or []) if int(p) > 0],
            ephemeral_files=list(data.get("ephemeral_files") or []),
            ip_path=str(data.get("ip_path") or "ip"),
            tc_path=str(data.get("tc_path") or "tc"),
            disarm_sentinel=data.get("disarm_sentinel"),
            trigger_log_path=data.get("trigger_log_path"),
            run_token=data.get("run_token"),
        )


# Simple stateless root qdisc kinds that can be safely restored after deleting HTB.
_RESTORABLE_QDISC_KINDS = frozenset({"pfifo_fast", "fq_codel", "noqueue", "mq"})


def build_teardown_commands(plan: TeardownPlan) -> List[List[str]]:
    """Build deterministic teardown command list: HTB qdisc, then WG netns, then WG links."""
    commands: List[List[str]] = []

    if plan.htb_interface:
        commands.append([plan.tc_path, "qdisc", "del", "dev", plan.htb_interface, "root"])
        # Only attempt explicit restore on persistent non-ephemeral interfaces
        # (ephemeral wg-lab* interfaces are deleted immediately below).
        if (
            plan.htb_interface not in plan.wg_interfaces
            and plan.htb_restore_kind in _RESTORABLE_QDISC_KINDS
        ):
            commands.append(
                [
                    plan.tc_path,
                    "qdisc",
                    "replace",
                    "dev",
                    plan.htb_interface,
                    "root",
                    plan.htb_restore_kind,
                ]
            )

    for ns in plan.wg_netns:
        if ns:
            commands.append([plan.ip_path, "netns", "del", ns])

    for iface in plan.wg_interfaces:
        if iface:
            commands.append([plan.ip_path, "link", "del", "dev", iface])

    return commands


def _is_zombie(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("State:"):
                    return "Z" in line.split(":", 1)[1]
    except OSError:
        pass
    return False


def _reap_if_child(pid: int) -> None:
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    _reap_if_child(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return not _is_zombie(pid)
    return not _is_zombie(pid)


def _pid_matches_run_token(pid: int, run_token: Optional[str]) -> bool:
    """Return True if ``/proc/<pid>/cmdline`` contains ``run_token`` (or no token is required)."""
    if not run_token:
        return True
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            raw = fh.read()
    except OSError:
        return False
    if not raw:
        return False
    args = [part.decode("utf-8", errors="ignore") for part in raw.split(b"\x00") if part]
    return run_token in args or f"--run-token={run_token}" in args


def _signal_pid_or_pg(pid: int, sig: int) -> None:
    """Signal the target's process group if distinct from our own; otherwise signal ``pid``."""
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        raise
    except OSError:
        os.kill(pid, sig)
        return
    if pgid > 0 and pgid != os.getpgrp():
        os.killpg(pgid, sig)
    else:
        os.kill(pid, sig)


def _terminate_pid(
    pid: int,
    *,
    grace_s: float = 1.0,
    run_token: Optional[str] = None,
) -> Tuple[bool, Optional[str]]:
    """Terminate an ephemeral process group (SIGTERM then SIGKILL fallback) after token check."""
    if pid <= 0 or pid == os.getpid():
        return False, None
    if not _pid_alive(pid):
        return False, None
    if not _pid_matches_run_token(pid, run_token):
        return False, None
    try:
        _signal_pid_or_pg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False, None
    except OSError as exc:
        return False, f"pid {pid}: {exc}"

    deadline = time.monotonic() + max(0.05, float(grace_s))
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True, None
        time.sleep(0.02)

    if not _pid_matches_run_token(pid, run_token):
        return True, None

    try:
        _signal_pid_or_pg(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True, None
    except OSError as exc:
        return False, f"pid {pid}: {exc}"

    kill_deadline = time.monotonic() + 0.5
    while time.monotonic() < kill_deadline:
        if not _pid_alive(pid):
            return True, None
        time.sleep(0.02)

    still_alive = _pid_alive(pid) and _pid_matches_run_token(pid, run_token)
    return (not still_alive), (None if not still_alive else f"pid {pid}: still alive after SIGKILL")


def execute_teardown(
    plan: TeardownPlan,
    *,
    run_cmd: CommandRunner = _default_run,
) -> Dict[str, Any]:
    """Terminate ephemeral processes, execute teardown commands, and remove ephemeral files."""
    terminated_pids: List[int] = []
    pid_errors: List[str] = []
    seen_pids: set[int] = set()
    for raw_pid in plan.ephemeral_pids:
        pid = int(raw_pid)
        if pid <= 0 or pid in seen_pids:
            continue
        seen_pids.add(pid)
        terminated, err = _terminate_pid(pid, run_token=plan.run_token)
        if terminated:
            terminated_pids.append(pid)
        if err:
            pid_errors.append(err)

    commands = build_teardown_commands(plan)
    command_results: List[Dict[str, Any]] = []

    for cmd in commands:
        rc, out, err = run_cmd(cmd, 5.0)
        command_results.append(
            {
                "cmd": cmd,
                "returncode": rc,
                "stdout": out.strip()[:256],
                "stderr": err.strip()[:256],
            }
        )

    removed_files: List[str] = []
    file_errors: List[str] = []
    for path in plan.ephemeral_files:
        if not path:
            continue
        try:
            if os.path.lexists(path):
                os.unlink(path)
                removed_files.append(path)
        except OSError as exc:
            file_errors.append(f"{path}: {exc}")

    return {
        "terminated_pids": terminated_pids,
        "pid_errors": pid_errors,
        "commands_executed": command_results,
        "removed_files": removed_files,
        "file_errors": file_errors,
    }


def verify_clean_teardown(
    plan: TeardownPlan,
    *,
    run_cmd: CommandRunner = _default_run,
) -> Dict[str, Any]:
    """Verify zero stale ephemeral processes, interfaces, namespaces, or leftover HTB qdiscs remain."""
    stale_pids: List[int] = []
    seen_pids: set[int] = set()
    for raw_pid in plan.ephemeral_pids:
        pid = int(raw_pid)
        if pid <= 0 or pid in seen_pids:
            continue
        seen_pids.add(pid)
        if _pid_alive(pid) and _pid_matches_run_token(pid, plan.run_token):
            stale_pids.append(pid)

    stale_interfaces: List[str] = []
    for iface in plan.wg_interfaces:
        if not iface:
            continue
        rc, _, _ = run_cmd([plan.ip_path, "link", "show", "dev", iface], 5.0)
        if rc == 0:
            stale_interfaces.append(iface)

    stale_netns: List[str] = []
    planned_netns = [ns for ns in plan.wg_netns if ns]
    if planned_netns:
        rc, out, _ = run_cmd([plan.ip_path, "netns", "list"], 5.0)
        if rc == 0:
            existing_netns = {
                ln.strip().split()[0] for ln in out.splitlines() if ln.strip()
            }
            for ns in planned_netns:
                if ns in existing_netns:
                    stale_netns.append(ns)

    stale_htb = False
    if plan.htb_interface and plan.htb_interface not in plan.wg_interfaces:
        rc, out, _ = run_cmd([plan.tc_path, "qdisc", "show", "dev", plan.htb_interface], 5.0)
        if rc == 0 and "qdisc htb 1:" in out:
            stale_htb = True

    remaining_files = [p for p in plan.ephemeral_files if p and os.path.lexists(p)]
    clean = (
        (not stale_pids)
        and (not stale_interfaces)
        and (not stale_netns)
        and (not stale_htb)
        and (not remaining_files)
    )
    return {
        "clean": clean,
        "stale_pids": stale_pids,
        "stale_interfaces": stale_interfaces,
        "stale_netns": stale_netns,
        "stale_htb_qdisc": stale_htb,
        "remaining_ephemeral_files": remaining_files,
    }


def run_deadman_watchdog_loop(
    *,
    parent_pid: int,
    duration_s: float,
    plan_path: str,
    poll_interval_s: float = 0.25,
    parent_pipe_fd: Optional[int] = None,
    run_cmd: CommandRunner = _default_run,
) -> Dict[str, Any]:
    """Watchdog loop: triggers teardown if parent dies or deadline expires before disarm."""
    with open(plan_path, "r", encoding="utf-8") as fh:
        plan = TeardownPlan.from_dict(json.load(fh))

    deadline = time.monotonic() + max(0.05, float(duration_s))
    trigger_reason: Optional[str] = None
    use_pipe = parent_pipe_fd is not None and int(parent_pipe_fd) >= 0

    try:
        while True:
            if plan.disarm_sentinel and os.path.exists(plan.disarm_sentinel):
                return {"triggered": False, "reason": "disarmed"}
            if not use_pipe and not _pid_alive(parent_pid):
                trigger_reason = "parent_exited"
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                trigger_reason = "deadman_timeout"
                break
            wait_s = min(poll_interval_s, max(0.01, remaining))
            if use_pipe:
                assert parent_pipe_fd is not None
                pipe_fd = int(parent_pipe_fd)
                try:
                    readable, _, _ = select.select([pipe_fd], [], [], wait_s)
                except (OSError, ValueError):
                    if plan.disarm_sentinel and os.path.exists(plan.disarm_sentinel):
                        return {"triggered": False, "reason": "disarmed"}
                    trigger_reason = "parent_exited"
                    break
                if readable:
                    if plan.disarm_sentinel and os.path.exists(plan.disarm_sentinel):
                        return {"triggered": False, "reason": "disarmed"}
                    try:
                        chunk = os.read(pipe_fd, 64)
                    except OSError:
                        chunk = b""
                    if chunk == b"":
                        if plan.disarm_sentinel and os.path.exists(plan.disarm_sentinel):
                            return {"triggered": False, "reason": "disarmed"}
                        trigger_reason = "parent_exited"
                        break
            else:
                time.sleep(wait_s)
    finally:
        if use_pipe and parent_pipe_fd is not None:
            try:
                os.close(int(parent_pipe_fd))
            except OSError:
                pass

    # Re-read plan_path to pick up any atomic sync_plan() updates made after arm().
    try:
        with open(plan_path, "r", encoding="utf-8") as fh:
            plan = TeardownPlan.from_dict(json.load(fh))
    except (OSError, ValueError, TypeError):
        pass

    result = execute_teardown(plan, run_cmd=run_cmd)
    payload = {
        "triggered": True,
        "reason": trigger_reason,
        "ts": time.time(),
        "parent_pid": parent_pid,
        "teardown": result,
    }
    if plan.trigger_log_path:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(plan.trigger_log_path)), exist_ok=True)
            with open(plan.trigger_log_path, "w", encoding="utf-8") as out_fh:
                json.dump(payload, out_fh, indent=2, sort_keys=True)
        except OSError:
            pass
    return payload


class DeadmanWatchdog:
    """Manages a detached deadman watchdog subprocess for crash-safe teardown."""

    def __init__(
        self,
        plan: TeardownPlan,
        duration_s: float,
        *,
        runtime_dir: str,
        poll_interval_s: float = 0.25,
    ) -> None:
        self.plan = plan
        self.duration_s = float(duration_s)
        self.runtime_dir = runtime_dir
        self.poll_interval_s = float(poll_interval_s)
        self._proc: Optional[subprocess.Popen[str]] = None
        self._plan_path: Optional[str] = None
        self._pipe_write_fd: Optional[int] = None

    @property
    def pid(self) -> Optional[int]:
        return self._proc.pid if self._proc is not None else None

    def _write_plan_atomic(self) -> Optional[str]:
        """Write ``self.plan.to_dict()`` to a 0600 temp file and atomically replace ``self._plan_path``."""
        if not self._plan_path:
            return None
        parent = os.path.dirname(os.path.abspath(self._plan_path))
        if parent:
            os.makedirs(parent, mode=0o700, exist_ok=True)
        tmp_path = f"{self._plan_path}.tmp.{os.getpid()}"
        fd = os.open(tmp_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        fd_owned = True
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fd_owned = False
                json.dump(self.plan.to_dict(), fh, sort_keys=True)
                fh.flush()
            os.replace(tmp_path, self._plan_path)
        except BaseException:
            if fd_owned:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                if os.path.lexists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass
            raise
        return self._plan_path

    def sync_plan(self) -> Optional[str]:
        """Atomically persist the latest in-memory teardown plan for the armed watchdog."""
        return self._write_plan_atomic()

    def arm(self) -> Optional[int]:
        """Write plan JSON and spawn the detached watchdog subprocess."""
        os.makedirs(self.runtime_dir, mode=0o700, exist_ok=True)
        tag = f"{os.getpid()}_{int(time.time() * 1000)}"
        if not self.plan.disarm_sentinel:
            self.plan.disarm_sentinel = os.path.join(self.runtime_dir, f".disarm_{tag}")
        if not self.plan.trigger_log_path:
            self.plan.trigger_log_path = os.path.join(
                self.runtime_dir, f"deadman_trigger_{tag}.json"
            )
        self._plan_path = os.path.join(self.runtime_dir, f".teardown_plan_{tag}.json")
        self._write_plan_atomic()

        read_fd, write_fd = os.pipe()
        script_path = os.path.abspath(__file__)
        cmd = [
            sys.executable,
            script_path,
            "--watchdog",
            "--parent-pid",
            str(os.getpid()),
            "--parent-pipe-fd",
            str(read_fd),
            "--duration",
            str(self.duration_s),
            "--poll-interval",
            str(self.poll_interval_s),
            "--plan-file",
            self._plan_path,
        ]
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                text=True,
                start_new_session=True,
                pass_fds=(read_fd,),
            )
        except BaseException:
            for fd in (read_fd, write_fd):
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise
        try:
            os.close(read_fd)
        except OSError:
            pass
        self._pipe_write_fd = write_fd
        return self._proc.pid

    def disarm(self) -> None:
        """Write disarm sentinel and cleanly reap the watchdog subprocess."""
        if self.plan.disarm_sentinel:
            try:
                os.makedirs(
                    os.path.dirname(os.path.abspath(self.plan.disarm_sentinel)),
                    exist_ok=True,
                )
                with open(self.plan.disarm_sentinel, "w", encoding="utf-8") as fh:
                    fh.write("disarmed\n")
            except OSError:
                pass

        if self._pipe_write_fd is not None:
            try:
                os.close(self._pipe_write_fd)
            except OSError:
                pass
            self._pipe_write_fd = None

        if self._proc is not None:
            try:
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=1.0)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        self._proc.kill()
                    except OSError:
                        pass
            self._proc = None

        for tmp_path in (self._plan_path, self.plan.disarm_sentinel):
            if tmp_path:
                try:
                    if os.path.lexists(tmp_path):
                        os.unlink(tmp_path)
                except OSError:
                    pass
        self._plan_path = None


class TeardownManager:
    """Coordinates atexit, SIGINT/SIGTERM, and DeadmanWatchdog teardown."""

    def __init__(
        self,
        plan: TeardownPlan,
        *,
        duration_s: float,
        runtime_dir: str,
        run_cmd: CommandRunner = _default_run,
        install_signals: bool = True,
        enable_watchdog: bool = True,
    ) -> None:
        self.plan = plan
        self.duration_s = float(duration_s)
        self.runtime_dir = runtime_dir
        self.run_cmd = run_cmd
        self.install_signals = install_signals
        self.enable_watchdog = enable_watchdog
        self._watchdog: Optional[DeadmanWatchdog] = None
        self._torn_down = False
        self._tearing_down = False
        self._prev_handlers: Dict[int, Any] = {}
        self.last_teardown_result: Optional[Dict[str, Any]] = None
        self.signal_received: Optional[int] = None

    def arm(self) -> Optional[int]:
        """Register atexit + signal handlers and spawn the deadman watchdog."""
        atexit.register(self.teardown)
        if self.install_signals:
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    self._prev_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, self._handle_signal)
                except ValueError:
                    # Non-main thread cannot install signal handlers.
                    pass

        if self.enable_watchdog:
            self._watchdog = DeadmanWatchdog(
                self.plan,
                self.duration_s,
                runtime_dir=self.runtime_dir,
            )
            return self._watchdog.arm()
        return None

    def sync_plan(self) -> Optional[str]:
        """Atomically sync updated teardown metadata to the armed watchdog, if active."""
        if self._watchdog is not None:
            return self._watchdog.sync_plan()
        return None

    def _handle_signal(self, signum: int, _frame: Any) -> None:
        self.signal_received = signum
        if self._tearing_down:
            return
        self.teardown()
        raise SystemExit(128 + signum)

    def teardown(self) -> Dict[str, Any]:
        """Idempotently execute teardown, disarm watchdog, and restore signals."""
        if self._torn_down or self._tearing_down:
            return self.last_teardown_result or {}
        self._tearing_down = True
        try:
            result = execute_teardown(self.plan, run_cmd=self.run_cmd)
            verify = verify_clean_teardown(self.plan, run_cmd=self.run_cmd)
            result["verification"] = verify
            self.last_teardown_result = result
            self._torn_down = True

            if self._watchdog is not None:
                self._watchdog.disarm()
                self._watchdog = None

            for sig, prev in list(self._prev_handlers.items()):
                try:
                    signal.signal(sig, prev)
                except (ValueError, OSError):
                    pass
            self._prev_handlers.clear()

            try:
                atexit.unregister(self.teardown)
            except Exception:
                pass

            return result
        finally:
            self._tearing_down = False


def _watchdog_cli(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="net_mesh_probe deadman teardown watchdog")
    parser.add_argument("--watchdog", action="store_true", required=True)
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--parent-pipe-fd", type=int, default=None)
    parser.add_argument("--duration", type=float, required=True)
    parser.add_argument("--poll-interval", type=float, default=0.25)
    parser.add_argument("--plan-file", required=True)
    args = parser.parse_args(argv)

    run_deadman_watchdog_loop(
        parent_pid=args.parent_pid,
        duration_s=args.duration,
        plan_path=args.plan_file,
        poll_interval_s=args.poll_interval,
        parent_pipe_fd=args.parent_pipe_fd,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - spawned by DeadmanWatchdog
    sys.exit(_watchdog_cli())
