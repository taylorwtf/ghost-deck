#!/usr/bin/env python3
"""Fail-safe con_mode=0 rollback supervisor and out-of-band control-plane verifier.

Protects wlan0 uplink during prima monitor-mode (con_mode=4) probes:
1. Verifies an active out-of-band control plane (ADB daemon or USB RNDIS interface)
   before permitting any write to /sys/module/wlan/parameters/con_mode.
2. Forks an independent detached watchdog process BEFORE writing con_mode=4.
3. Detects parent crash / SIGKILL immediately via heartbeat pipe EOF, or hard timeout
   via select() deadline, and restores con_mode=0 + wlan0 STA uplink automatically.
4. Logs every rollback cycle atomically to out/rollback_history.jsonl and out/rollback_status.json.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

try:
    from . import (
        DEFAULT_CON_MODE_PATH,
        DEFAULT_DURATION_SEC,
        DEFAULT_INTERFACE,
        DEFAULT_OUT_DIR,
        DEFAULT_ROLLBACK_HISTORY_PATH,
        MAX_DURATION_SEC,
        ROLLBACK_RECOVERY_DEADLINE_SEC,
        append_jsonl,
        utc_iso,
        write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct script execution on device
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from __init__ import (  # type: ignore
        DEFAULT_CON_MODE_PATH,
        DEFAULT_DURATION_SEC,
        DEFAULT_INTERFACE,
        DEFAULT_OUT_DIR,
        DEFAULT_ROLLBACK_HISTORY_PATH,
        MAX_DURATION_SEC,
        ROLLBACK_RECOVERY_DEADLINE_SEC,
        append_jsonl,
        utc_iso,
        write_json_atomic,
    )


class SysfsAbsentError(FileNotFoundError):
    """Raised when /sys/module/wlan/parameters/con_mode is not mounted or absent."""


class FirmwareRejectedError(RuntimeError):
    """Raised when the prima driver or WCN firmware rejects a con_mode transition."""


_IPV4_RE = re.compile(r"\binet\s+(\d+\.\d+\.\d+\.\d+)")
_RNDIS_IFACE_PREFIXES = ("rndis", "usb")


def _read_text_opt(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _default_getprop(prop: str) -> str:
    binary = shutil.which("getprop") or (
        "/system/bin/getprop" if os.path.exists("/system/bin/getprop") else None
    )
    if not binary:
        return ""
    try:
        proc = subprocess.run(
            [binary, prop],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _default_iface_ipv4s(interface: str) -> List[str]:
    ip_bin = shutil.which("ip") or ("/system/bin/ip" if os.path.exists("/system/bin/ip") else None)
    if not ip_bin:
        return []
    try:
        proc = subprocess.run(
            [ip_bin, "-4", "addr", "show", interface],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
        if proc.returncode != 0:
            return []
        return _IPV4_RE.findall(proc.stdout)
    except (OSError, subprocess.SubprocessError):
        return []


def _find_adbd_pids(proc_root: Path) -> List[int]:
    pids: List[int] = []
    if not proc_root.is_dir():
        return pids
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return pids
    for entry in entries:
        if not entry.isdigit():
            continue
        pdir = proc_root / entry
        comm = _read_text_opt(pdir / "comm") or ""
        cmdline = ""
        try:
            raw = (pdir / "cmdline").read_bytes()
            cmdline = " ".join(tok.decode("utf-8", "replace") for tok in raw.split(b"\0") if tok)
        except OSError:
            pass
        if comm == "adbd" or re.search(r"(^|/|\s)adbd(\s|$)", cmdline):
            pids.append(int(entry))
    return sorted(pids)


def _pid_ancestry_includes(target_pids: Sequence[int], proc_root: Path, start_pid: Optional[int] = None) -> bool:
    if not target_pids:
        return False
    targets = set(target_pids)
    cur = os.getpid() if start_pid is None else start_pid
    visited = set()
    while cur > 1 and cur not in visited:
        visited.add(cur)
        if cur in targets:
            return True
        status_txt = _read_text_opt(proc_root / str(cur) / "status")
        if not status_txt:
            break
        ppid: Optional[int] = None
        for line in status_txt.splitlines():
            if line.startswith("PPid:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    ppid = int(parts[1])
                break
        if ppid is None or ppid == cur:
            break
        cur = ppid
    return False


def _detect_rndis_interfaces(
    net_sys_root: Path,
    proc_net_dev: Path,
    ipv4_fn: Callable[[str], List[str]],
) -> List[Dict[str, Any]]:
    candidates: List[str] = []
    if net_sys_root.is_dir():
        try:
            for entry in sorted(net_sys_root.iterdir()):
                if entry.name.startswith(_RNDIS_IFACE_PREFIXES):
                    candidates.append(entry.name)
        except OSError:
            pass
    if not candidates and proc_net_dev.is_file():
        txt = _read_text_opt(proc_net_dev) or ""
        for line in txt.splitlines()[2:]:
            if ":" not in line:
                continue
            iface = line.split(":", 1)[0].strip()
            if iface.startswith(_RNDIS_IFACE_PREFIXES):
                candidates.append(iface)

    active: List[Dict[str, Any]] = []
    for iface in sorted(set(candidates)):
        operstate = _read_text_opt(net_sys_root / iface / "operstate")
        carrier = _read_text_opt(net_sys_root / iface / "carrier")
        ips = [ip for ip in ipv4_fn(iface) if not ip.startswith("127.")]
        is_up = (
            (operstate is not None and operstate.lower() in ("up", "unknown") and (carrier == "1" or bool(ips)))
            or (operstate is not None and operstate.lower() == "up")
            or bool(ips)
        )
        if is_up:
            active.append(
                {
                    "interface": iface,
                    "operstate": operstate,
                    "carrier": carrier,
                    "ipv4": ips,
                }
            )
    return active


def check_oob_control_plane(
    proc_root: str = "/proc",
    net_sys_root: str = "/sys/class/net",
    proc_net_dev: str = "/proc/net/dev",
    usb_state_paths: Sequence[str] = (
        "/sys/class/android_usb/android0/state",
        "/sys/class/android_usb/android0/functions",
    ),
    env: Optional[Mapping[str, str]] = None,
    getprop_fn: Optional[Callable[[str], str]] = None,
    ipv4_fn: Optional[Callable[[str], List[str]]] = None,
) -> Dict[str, Any]:
    """Verify an active out-of-band control plane (ADB or USB RNDIS).

    Refuses to allow monitor-mode switching when only Wi-Fi LAN SSH is present.
    """
    env_map = os.environ if env is None else env
    proc_path = Path(proc_root)
    getprop = _default_getprop if getprop_fn is None else getprop_fn
    get_ipv4s = _default_iface_ipv4s if ipv4_fn is None else ipv4_fn

    ssh_session = bool(env_map.get("SSH_CONNECTION") or env_map.get("SSH_CLIENT") or env_map.get("SSH_TTY"))

    # 1. Check active ADB daemon + USB/ancestry proof
    adbd_pids = _find_adbd_pids(proc_path)
    usb_state_values: Dict[str, str] = {}
    for p_str in usb_state_paths:
        val = _read_text_opt(Path(p_str))
        if val is not None:
            usb_state_values[p_str] = val

    sys_usb_state = getprop("sys.usb.state") or ""
    usb_configured = any(v.upper() == "CONFIGURED" for v in usb_state_values.values())
    adb_in_functions = any("adb" in v.lower() for v in usb_state_values.values()) or (
        "adb" in sys_usb_state.lower()
    )
    under_adbd = _pid_ancestry_includes(adbd_pids, proc_path)

    # ADB is considered an active OOB transport if adbd is running AND either:
    # - this shell is a descendant of adbd, OR
    # - USB gadget reports CONFIGURED / adb in sys.usb.state / android0/functions.
    adb_active = bool(adbd_pids) and (under_adbd or usb_configured or adb_in_functions)

    # 2. Check active USB RNDIS interface (rndis0 / usb0)
    rndis_ifaces = _detect_rndis_interfaces(Path(net_sys_root), Path(proc_net_dev), get_ipv4s)
    rndis_active = len(rndis_ifaces) > 0

    transports: List[str] = []
    if adb_active:
        transports.append("adb")
    if rndis_active:
        transports.append("usb_rndis")

    oob_active = bool(transports)
    ssh_only_detected = ssh_session and not oob_active

    return {
        "oob_active": oob_active,
        "adb_active": adb_active,
        "rndis_active": rndis_active,
        "ssh_session": ssh_session,
        "ssh_only_detected": ssh_only_detected,
        "transports": transports,
        "details": {
            "adbd_pids": adbd_pids,
            "under_adbd": under_adbd,
            "sys_usb_state": sys_usb_state or None,
            "usb_state_files": usb_state_values,
            "rndis_interfaces": rndis_ifaces,
        },
    }


def read_con_mode(con_mode_path: Path = DEFAULT_CON_MODE_PATH) -> Optional[int]:
    """Read current integer value from ``/sys/module/wlan/parameters/con_mode``."""
    raw = _read_text_opt(Path(con_mode_path))
    if raw is None:
        return None
    try:
        return int(raw.strip())
    except ValueError:
        return None


def write_con_mode(
    mode: int,
    con_mode_path: Path = DEFAULT_CON_MODE_PATH,
    verify_readback: bool = True,
) -> int:
    """Write ``mode`` to ``con_mode_path`` and verify kernel/firmware acceptance."""
    path = Path(con_mode_path)
    if not path.exists():
        raise SysfsAbsentError(f"{path} does not exist (is /sys mounted?)")
    try:
        with open(path, "w", encoding="ascii") as fh:
            fh.write(f"{int(mode)}\n")
            fh.flush()
    except OSError as exc:
        raise FirmwareRejectedError(f"failed writing con_mode={mode} to {path}: {exc}") from exc

    if verify_readback:
        actual = read_con_mode(path)
        if actual != int(mode):
            raise FirmwareRejectedError(
                f"WCN firmware/driver rejected con_mode={mode}: readback={actual}"
            )
        return actual
    return int(mode)


def _run_best_effort(cmd: Sequence[str], timeout: float = 4.0) -> Dict[str, Any]:
    binary = cmd[0]
    resolved = binary if os.path.isabs(binary) else shutil.which(binary)
    if not resolved or not os.path.exists(resolved):
        return {"cmd": list(cmd), "ran": False, "returncode": None, "reason": "binary_not_found"}
    try:
        proc = subprocess.run(
            [resolved, *cmd[1:]],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return {
            "cmd": [resolved, *cmd[1:]],
            "ran": True,
            "returncode": proc.returncode,
            "stderr": proc.stderr.strip()[:200],
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {"cmd": [resolved, *cmd[1:]], "ran": False, "returncode": None, "reason": str(exc)}


def restore_wlan0_sta(
    con_mode_path: Path = DEFAULT_CON_MODE_PATH,
    interface: str = DEFAULT_INTERFACE,
    recovery_timeout_sec: float = ROLLBACK_RECOVERY_DEADLINE_SEC,
    run_interface_bounce: bool = True,
    ipv4_fn: Optional[Callable[[str], List[str]]] = None,
    poll_interval_sec: float = 0.5,
) -> Dict[str, Any]:
    """Restore ``con_mode=0`` and bounce/reconnect ``wlan0`` STA uplink.

    Safe to invoke from either the main process or the forked watchdog process.
    """
    t0 = time.monotonic()
    path = Path(con_mode_path)
    get_ipv4s = _default_iface_ipv4s if ipv4_fn is None else ipv4_fn
    errors: List[str] = []
    actions: List[Dict[str, Any]] = []

    con_mode_written = False
    con_mode_after: Optional[int] = None
    if path.exists():
        try:
            with open(path, "w", encoding="ascii") as fh:
                fh.write("0\n")
                fh.flush()
            con_mode_written = True
            con_mode_after = read_con_mode(path)
            if con_mode_after != 0:
                errors.append(f"con_mode readback after restore is {con_mode_after}, expected 0")
        except OSError as exc:
            errors.append(f"failed restoring con_mode=0: {exc}")
    else:
        errors.append(f"con_mode path missing during rollback: {path}")

    if run_interface_bounce:
        actions.append(_run_best_effort(["ip", "link", "set", interface, "down"]))
        actions.append(_run_best_effort(["ip", "link", "set", interface, "up"]))
        actions.append(_run_best_effort(["/system/bin/svc", "wifi", "enable"]))
        actions.append(_run_best_effort(["wpa_cli", "-i", interface, "reconnect"]))

    ipv4_addresses: List[str] = []
    deadline = t0 + max(0.0, recovery_timeout_sec)
    while True:
        ipv4_addresses = [ip for ip in get_ipv4s(interface) if not ip.startswith("127.")]
        if ipv4_addresses or time.monotonic() >= deadline:
            break
        time.sleep(min(poll_interval_sec, max(0.05, deadline - time.monotonic())))

    elapsed = round(time.monotonic() - t0, 3)
    con_mode_ok = con_mode_written and con_mode_after == 0
    clean = con_mode_ok and not errors

    return {
        "ts": utc_iso(),
        "interface": interface,
        "con_mode_path": str(path),
        "con_mode_written": con_mode_written,
        "con_mode_after": con_mode_after,
        "ipv4_addresses": ipv4_addresses,
        "ipv4_restored": bool(ipv4_addresses),
        "recovery_elapsed_sec": elapsed,
        "within_deadline": elapsed <= ROLLBACK_RECOVERY_DEADLINE_SEC,
        "clean": clean,
        "errors": errors,
        "actions": actions,
    }


class RollbackSupervisor:
    """Forked independent watchdog ensuring ``con_mode=0`` restoration.

    Lifecycle:
    1. ``arm()`` creates a heartbeat pipe and forks a detached (``setsid``) watchdog child.
    2. Caller writes ``con_mode=4`` and runs bounded capture.
    3. On normal completion or ``SIGINT``/``SIGTERM``, caller restores ``con_mode=0`` via
       ``rollback_and_disarm()``, which sends ``DISARM`` over the pipe so the watchdog exits
       quietly without double-bouncing ``wlan0``.
    4. If the parent is killed with ``SIGKILL`` or crashes, the kernel closes the pipe write
       end immediately -> watchdog sees EOF -> immediately restores ``con_mode=0`` and logs
       the rollback event.
    5. If the hard timeout expires while parent is hung, watchdog sends ``SIGTERM``/``SIGKILL``
       to the parent, restores ``con_mode=0``, and logs the timeout rollback event.
    """

    def __init__(
        self,
        con_mode_path: Path = DEFAULT_CON_MODE_PATH,
        interface: str = DEFAULT_INTERFACE,
        timeout_sec: float = DEFAULT_DURATION_SEC,
        grace_sec: float = 5.0,
        out_dir: Path = DEFAULT_OUT_DIR,
        run_interface_bounce: bool = True,
        recovery_timeout_sec: float = ROLLBACK_RECOVERY_DEADLINE_SEC,
        ipv4_fn: Optional[Callable[[str], List[str]]] = None,
    ) -> None:
        self.con_mode_path = Path(con_mode_path)
        self.interface = interface
        clamped = min(max(0.2, float(timeout_sec)), MAX_DURATION_SEC)
        self.timeout_sec = clamped
        self.grace_sec = max(0.1, float(grace_sec))
        self.out_dir = Path(out_dir)
        self.run_interface_bounce = run_interface_bounce
        self.recovery_timeout_sec = recovery_timeout_sec
        self.ipv4_fn = ipv4_fn

        self._watchdog_pid: Optional[int] = None
        self._pipe_w: Optional[int] = None
        self._armed: bool = False
        self._disarmed: bool = False

    @property
    def watchdog_pid(self) -> Optional[int]:
        return self._watchdog_pid

    @property
    def armed(self) -> bool:
        return self._armed and not self._disarmed

    def arm(self) -> int:
        """Fork the independent watchdog process. Must be called BEFORE writing con_mode=4."""
        if self._armed:
            raise RuntimeError("RollbackSupervisor is already armed")

        self.out_dir.mkdir(parents=True, exist_ok=True)
        parent_pid = os.getpid()
        r_fd, w_fd = os.pipe()

        pid = os.fork()
        if pid == 0:  # pragma: no cover - exercised in subprocess SIGKILL/timeout tests
            # Detached watchdog child: never return into parent code!
            try:
                os.close(w_fd)
                try:
                    os.setsid()
                except OSError:
                    pass
                signal.signal(signal.SIGINT, signal.SIG_IGN)
                signal.signal(signal.SIGHUP, signal.SIG_IGN)
                self._watchdog_loop(r_fd=r_fd, parent_pid=parent_pid)
            except BaseException:
                # Last-resort direct con_mode=0 write if anything unexpected failed
                try:
                    with open(self.con_mode_path, "w", encoding="ascii") as fh:
                        fh.write("0\n")
                        fh.flush()
                except OSError:
                    pass
            finally:
                try:
                    os.close(r_fd)
                except OSError:
                    pass
                os._exit(0)

        # Parent process
        os.close(r_fd)
        self._pipe_w = w_fd
        self._watchdog_pid = pid
        self._armed = True
        self._disarmed = False
        return pid

    def _watchdog_loop(self, r_fd: int, parent_pid: int) -> None:  # pragma: no cover
        deadline = time.monotonic() + self.timeout_sec + self.grace_sec
        buf = b""
        trigger_reason: Optional[str] = None

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                trigger_reason = "hard_timeout"
                break
            try:
                readable, _, _ = select.select([r_fd], [], [], min(0.5, remaining))
            except InterruptedError:
                continue
            if not readable:
                continue
            try:
                chunk = os.read(r_fd, 64)
            except OSError:
                trigger_reason = "pipe_read_error"
                break
            if not chunk:
                # EOF without DISARM -> parent died (e.g. SIGKILL or unhandled crash)
                trigger_reason = "parent_death_eof"
                break
            buf += chunk
            if b"DISARM" in buf:
                return
            if b"ROLLBACK" in buf:
                trigger_reason = "parent_requested_rollback"
                break

        if trigger_reason == "hard_timeout":
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.kill(parent_pid, sig)
                except OSError:
                    break
                time.sleep(0.3)

        result = restore_wlan0_sta(
            con_mode_path=self.con_mode_path,
            interface=self.interface,
            recovery_timeout_sec=self.recovery_timeout_sec,
            run_interface_bounce=self.run_interface_bounce,
            ipv4_fn=self.ipv4_fn,
        )
        result["trigger"] = f"watchdog:{trigger_reason}"
        result["watchdog_pid"] = os.getpid()
        result["parent_pid"] = parent_pid

        try:
            append_jsonl(self.out_dir / "rollback_history.jsonl", result)
            write_json_atomic(self.out_dir / "rollback_status.json", result)
        except OSError:
            pass

    def disarm(self, wait_timeout_sec: float = 2.0) -> None:
        """Notify the watchdog that rollback is complete and reap it cleanly."""
        if not self._armed or self._disarmed:
            return
        self._disarmed = True
        if self._pipe_w is not None:
            try:
                os.write(self._pipe_w, b"DISARM\n")
            except OSError:
                pass
            try:
                os.close(self._pipe_w)
            except OSError:
                pass
            self._pipe_w = None

        if self._watchdog_pid is not None:
            deadline = time.monotonic() + max(0.1, wait_timeout_sec)
            while time.monotonic() < deadline:
                try:
                    wpid, _ = os.waitpid(self._watchdog_pid, os.WNOHANG)
                    if wpid == self._watchdog_pid:
                        self._watchdog_pid = None
                        return
                except ChildProcessError:
                    self._watchdog_pid = None
                    return
                time.sleep(0.05)

    def rollback_and_disarm(self, trigger: str = "normal_exit") -> Dict[str, Any]:
        """Restore ``con_mode=0`` in parent, record history, and disarm watchdog."""
        result = restore_wlan0_sta(
            con_mode_path=self.con_mode_path,
            interface=self.interface,
            recovery_timeout_sec=self.recovery_timeout_sec,
            run_interface_bounce=self.run_interface_bounce,
            ipv4_fn=self.ipv4_fn,
        )
        result["trigger"] = trigger
        result["parent_pid"] = os.getpid()
        result["watchdog_pid"] = self._watchdog_pid

        try:
            append_jsonl(self.out_dir / "rollback_history.jsonl", result)
            write_json_atomic(self.out_dir / "rollback_status.json", result)
        except OSError:
            pass

        self.disarm()
        return result


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Wi-Fi monitor rollback helper & out-of-band control-plane checker."
    )
    p.add_argument(
        "--check-oob",
        action="store_true",
        help="Check whether ADB or USB RNDIS out-of-band control plane is active.",
    )
    p.add_argument(
        "--restore",
        action="store_true",
        help="Immediately restore con_mode=0 and bounce wlan0 STA uplink.",
    )
    p.add_argument(
        "--con-mode-path",
        type=Path,
        default=DEFAULT_CON_MODE_PATH,
        help=f"Path to prima con_mode sysfs parameter (default: {DEFAULT_CON_MODE_PATH}).",
    )
    p.add_argument(
        "--interface",
        default=DEFAULT_INTERFACE,
        help=f"Wi-Fi interface name (default: {DEFAULT_INTERFACE}).",
    )
    p.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Directory for rollback audit artifacts.",
    )
    p.add_argument(
        "--no-bounce",
        action="store_true",
        help="Skip ip link / svc wifi / wpa_cli bounce commands during --restore.",
    )
    p.add_argument("--json", action="store_true", help="Emit JSON output.")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.restore:
        res = restore_wlan0_sta(
            con_mode_path=args.con_mode_path,
            interface=args.interface,
            run_interface_bounce=not args.no_bounce,
        )
        res["trigger"] = "manual_cli_restore"
        try:
            append_jsonl(args.out_dir / DEFAULT_ROLLBACK_HISTORY_PATH.name, res)
            write_json_atomic(args.out_dir / "rollback_status.json", res)
        except OSError:
            pass
        if args.json:
            print(json.dumps(res, indent=2, sort_keys=True))
        else:
            print(
                f"[WIFI-MON ROLLBACK] clean={res['clean']} con_mode_after={res['con_mode_after']} "
                f"ipv4={res['ipv4_addresses']} elapsed={res['recovery_elapsed_sec']}s"
            )
        return 0 if res["clean"] else 1

    oob = check_oob_control_plane()
    if args.json:
        print(json.dumps(oob, indent=2, sort_keys=True))
    else:
        print(
            f"[WIFI-MON OOB] oob_active={oob['oob_active']} "
            f"transports={oob['transports'] or ['none']} ssh_only={oob['ssh_only_detected']}"
        )
    return 0 if oob["oob_active"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
