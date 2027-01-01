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


def _terminate_pid(pid: int, *, grace_s: float = 1.0) -> Tuple[bool, Optional[str]]:
    """Terminate an ephemeral process (SIGTERM then SIGKILL fallback)."""
    if pid <= 0 or pid == os.getpid():
        return False, None
    if not _pid_alive(pid):
        return False, None
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return False, None
    except OSError as exc:
        return False, f"pid {pid}: {exc}"

    deadline = time.monotonic() + max(0.05, float(grace_s))
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True, None
        time.sleep(0.02)

    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True, None
    except OSError as exc:
        return False, f"pid {pid}: {exc}"

    kill_deadline = time.monotonic() + 0.5
    while time.monotonic() < kill_deadline:
        if not _pid_alive(pid):
            return True, None
        time.sleep(0.02)

    return (not _pid_alive(pid)), (None if not _pid_alive(pid) else f"pid {pid}: still alive after SIGKILL")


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
        terminated, err = _terminate_pid(pid)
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
        if _pid_alive(pid):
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
    run_cmd: CommandRunner = _default_run,
) -> Dict[str, Any]:
    """Watchdog loop: triggers teardown if parent dies or deadline expires before disarm."""
    with open(plan_path, "r", encoding="utf-8") as fh:
        plan = TeardownPlan.from_dict(json.load(fh))

    deadline = time.monotonic() + max(0.05, float(duration_s))
    trigger_reason: Optional[str] = None

    while True:
        if plan.disarm_sentinel and os.path.exists(plan.disarm_sentinel):
            return {"triggered": False, "reason": "disarmed"}
        if not _pid_alive(parent_pid):
            trigger_reason = "parent_exited"
            break
        if time.monotonic() >= deadline:
            trigger_reason = "deadman_timeout"
            break
        remaining = deadline - time.monotonic()
        time.sleep(min(poll_interval_s, max(0.01, remaining)))

    # Re-read plan_path to pick up any atomic sync_plan() updates made after arm().
    try:
        with open(plan_path, "r", encoding="utf-8") as fh:
            plan = TeardownPlan.from_dict(json.load(fh))
    except (OSError, ValueError, TypeError):
        pass

    # Re-check disarm_sentinel after re-reading plan_path so a disarm written
    # right as the deadline expired aborts watchdog teardown cleanly.
    if plan.disarm_sentinel and os.path.exists(plan.disarm_sentinel):
        return {"triggered": False, "reason": "disarmed"}

    # Narrow TOCTOU window: if disarm() writes disarm_sentinel at the exact
    # instant after this check and the watchdog enters execute_teardown(),
    # shielding SIGTERM here ensures the watchdog finishes its tc/ip restore
    # cleanly while DeadmanWatchdog.disarm() waits for it to exit before parent
    # teardown starts.
    prev_sigterm: Any = None
    sigterm_shielded = False
    try:
        prev_sigterm = signal.signal(signal.SIGTERM, signal.SIG_IGN)
        sigterm_shielded = True
    except (ValueError, OSError):
        pass

    try:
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
                os.makedirs(
                    os.path.dirname(os.path.abspath(plan.trigger_log_path)),
                    exist_ok=True,
                )
                with open(plan.trigger_log_path, "w", encoding="utf-8") as out_fh:
                    json.dump(payload, out_fh, indent=2, sort_keys=True)
            except OSError:
                pass
        return payload
    finally:
        if sigterm_shielded:
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (ValueError, OSError):
                pass


_DISARM_GRACEFUL_TIMEOUT_S = 10.0
_DISARM_TERMINATE_TIMEOUT_S = 2.0
_DISARM_KILL_REAP_TIMEOUT_S = 5.0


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

        script_path = os.path.abspath(__file__)
        cmd = [
            sys.executable,
            script_path,
            "--watchdog",
            "--parent-pid",
            str(os.getpid()),
            "--duration",
            str(self.duration_s),
            "--poll-interval",
            str(self.poll_interval_s),
            "--plan-file",
            self._plan_path,
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        return self._proc.pid

    def disarm(
        self,
        *,
        graceful_timeout_s: float = _DISARM_GRACEFUL_TIMEOUT_S,
        terminate_timeout_s: float = _DISARM_TERMINATE_TIMEOUT_S,
    ) -> None:
        """Write disarm sentinel and cleanly reap the watchdog subprocess.

        Waits up to ``graceful_timeout_s`` so an already-triggered watchdog
        (which shields ``SIGTERM`` while running ``execute_teardown()``) can
        complete its ``tc``/``ip`` restore cleanly before escalation. If forced
        termination via ``SIGKILL`` is required, always reaps the child with
        ``wait()`` to avoid leaving zombie processes.
        """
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

        if self._proc is not None:
            try:
                self._proc.wait(timeout=graceful_timeout_s)
            except subprocess.TimeoutExpired:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=terminate_timeout_s)
                except (OSError, subprocess.TimeoutExpired):
                    try:
                        self._proc.kill()
                    except OSError:
                        pass
                    try:
                        self._proc.wait(timeout=_DISARM_KILL_REAP_TIMEOUT_S)
                    except (OSError, subprocess.TimeoutExpired):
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
        """Idempotently disarm watchdog, execute teardown, and restore signals.

        Disarms and reaps the deadman watchdog before running parent
        ``execute_teardown()`` and ``verify_clean_teardown()`` so parent and
        watchdog never interleave ``tc``/``ip`` commands on ``rndis0`` or
        ephemeral WireGuard interfaces.

        Known tradeoff: disarming first removes watchdog backup if the parent
        process receives ``SIGKILL`` during ``execute_teardown()`` itself.
        Narrow TOCTOU window: if the watchdog passes its post-deadline
        ``disarm_sentinel`` check and enters ``execute_teardown()`` at the
        exact instant ``disarm()`` writes the sentinel, the watchdog shields
        ``SIGTERM`` and finishes first while ``disarm()`` waits for it before
        parent teardown begins.
        """
        if self._torn_down or self._tearing_down:
            return self.last_teardown_result or {}
        self._tearing_down = True
        try:
            if self._watchdog is not None:
                self._watchdog.disarm()
                self._watchdog = None

            result = execute_teardown(self.plan, run_cmd=self.run_cmd)
            verify = verify_clean_teardown(self.plan, run_cmd=self.run_cmd)
            result["verification"] = verify
            self.last_teardown_result = result
            self._torn_down = True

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
    parser.add_argument("--duration", type=float, required=True)
    parser.add_argument("--poll-interval", type=float, default=0.25)
    parser.add_argument("--plan-file", required=True)
    args = parser.parse_args(argv)

    run_deadman_watchdog_loop(
        parent_pid=args.parent_pid,
        duration_s=args.duration,
        plan_path=args.plan_file,
        poll_interval_s=args.poll_interval,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - spawned by DeadmanWatchdog
    sys.exit(_watchdog_cli())
