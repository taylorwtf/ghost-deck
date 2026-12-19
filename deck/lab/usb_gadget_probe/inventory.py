"""Stage 1 strictly read-only USB gadget inventory and contention checks.

Performs ZERO writes to ``/sys/class/android_usb/android0/`` or any other
system path. Degrades cleanly when ``/sys``, ``getprop``, or ``ip`` are absent.
"""

from __future__ import annotations

import errno
import os
import subprocess
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from . import (
    DEFAULT_DIAG_PATH,
    DEFAULT_NET_SYSFS_ROOT,
    DEFAULT_RNDIS_IFACE,
    DEFAULT_RNDIS_IP,
    DEFAULT_SYSFS_ROOT,
    PROTECTED_DIAG_HOLDERS,
    SYSFS_ATTRIBUTES,
)

CommandRunner = Callable[[Sequence[str], float], Tuple[int, str, str]]


def default_command_runner(cmd: Sequence[str], timeout: float = 2.0) -> Tuple[int, str, str]:
    """Run a read-only system command safely with a bounded timeout."""
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", "command not found"
    except subprocess.TimeoutExpired:
        return 124, "", "command timed out"
    except OSError as exc:
        return 126, "", str(exc)


def read_sysfs_attr(path: str) -> Tuple[Optional[str], Optional[str]]:
    """Read a single sysfs attribute file strictly read-only.

    Returns ``(value, error_code)`` where ``error_code`` is ``None`` on success,
    ``"PERMISSION_DENIED"`` on ``EACCES``/``EPERM``, ``"ABSENT"`` on ``ENOENT``,
    or an OS error string otherwise.
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip(), None
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            return None, "PERMISSION_DENIED"
        if exc.errno == errno.ENOENT:
            return None, "ABSENT"
        return None, exc.strerror or str(exc)


def inspect_android_usb_sysfs(
    sysfs_root: str = DEFAULT_SYSFS_ROOT,
) -> Dict[str, object]:
    """Read-only inventory of ``/sys/class/android_usb/android0/``."""
    result: Dict[str, object] = {
        "sysfs_root": sysfs_root,
        "sysfs_present": False,
        "permission_denied": False,
        "attributes": {},
        "attribute_errors": {},
        "function_dirs": [],
        "function_details": {},
        "exposed_functions": [],
        "current_functions": [],
    }

    if not os.path.isdir(sysfs_root):
        return result

    result["sysfs_present"] = True

    attributes: Dict[str, Optional[str]] = {}
    attr_errors: Dict[str, str] = {}
    for attr in SYSFS_ATTRIBUTES:
        val, err = read_sysfs_attr(os.path.join(sysfs_root, attr))
        attributes[attr] = val
        if err is not None:
            attr_errors[attr] = err
            if err == "PERMISSION_DENIED":
                result["permission_denied"] = True

    result["attributes"] = attributes
    result["attribute_errors"] = attr_errors

    raw_funcs = attributes.get("functions") or ""
    result["current_functions"] = [f.strip() for f in raw_funcs.split(",") if f.strip()]

    try:
        entries = sorted(os.listdir(sysfs_root))
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            result["permission_denied"] = True
        attr_errors["<listdir>"] = exc.strerror or str(exc)
        return result

    func_dirs: List[str] = []
    func_details: Dict[str, Dict[str, object]] = {}
    exposed: List[str] = []

    for name in entries:
        if not name.startswith("f_"):
            continue
        full_path = os.path.join(sysfs_root, name)
        if not os.path.isdir(full_path):
            continue
        func_dirs.append(name)
        fn_name = name[2:]
        if fn_name:
            exposed.append(fn_name)
        try:
            children = sorted(os.listdir(full_path))
        except OSError as exc:
            children = []
            func_details[name] = {
                "path": full_path,
                "function_name": fn_name,
                "entries": children,
                "error": exc.strerror or str(exc),
            }
            continue
        func_details[name] = {
            "path": full_path,
            "function_name": fn_name,
            "entries": children,
        }

    result["function_dirs"] = func_dirs
    result["function_details"] = func_details
    result["exposed_functions"] = exposed
    return result


def read_android_usb_props(
    runner: Optional[CommandRunner] = None,
    timeout: float = 2.0,
) -> Dict[str, object]:
    """Read ``sys.usb.config`` and ``sys.usb.state`` via ``getprop`` if available."""
    run = default_command_runner if runner is None else runner
    props: Dict[str, Optional[str]] = {
        "sys.usb.config": None,
        "sys.usb.state": None,
    }
    available = False
    for key in ("sys.usb.config", "sys.usb.state"):
        rc, stdout, _stderr = run(["getprop", key], timeout)
        if rc == 0:
            available = True
            val = stdout.strip()
            props[key] = val if val else ""
        elif rc != 127:
            # Binary exists even if property lookup returned non-zero.
            available = True

    cfg_raw = props["sys.usb.config"] or ""
    cfg_tokens = [tok.strip() for tok in cfg_raw.split(",") if tok.strip()]
    return {
        "getprop_available": available,
        "sys.usb.config": props["sys.usb.config"],
        "sys.usb.state": props["sys.usb.state"],
        "config_functions": cfg_tokens,
    }


def inspect_rndis_status(
    iface: str = DEFAULT_RNDIS_IFACE,
    expected_ip: str = DEFAULT_RNDIS_IP,
    runner: Optional[CommandRunner] = None,
    net_sysfs_root: str = DEFAULT_NET_SYSFS_ROOT,
    timeout: float = 2.0,
) -> Dict[str, object]:
    """Inspect ``rndis0`` presence, link state, and ``10.77.77.2`` assignment (read-only)."""
    run = default_command_runner if runner is None else runner
    status: Dict[str, object] = {
        "interface": iface,
        "expected_ip": expected_ip,
        "present": False,
        "up": False,
        "has_expected_ip": False,
        "operstate": None,
        "source": "none",
    }

    rc_link, out_link, _ = run(["ip", "link", "show", iface], timeout)
    if rc_link == 0:
        status["present"] = True
        status["source"] = "ip"
        upper = out_link.upper()
        status["up"] = ("STATE UP" in upper) or ("<BROADCAST,MULTICAST,UP" in upper) or (",UP" in upper)
        rc_addr, out_addr, _ = run(["ip", "addr", "show", "dev", iface], timeout)
        if rc_addr == 0 and expected_ip in out_addr:
            status["has_expected_ip"] = True
    elif rc_link == 127:
        # ``ip`` binary unavailable; fall back to read-only /sys/class/net/<iface>.
        iface_dir = os.path.join(net_sysfs_root, iface)
        if os.path.isdir(iface_dir):
            status["present"] = True
            status["source"] = "sysfs"

    operstate_path = os.path.join(net_sysfs_root, iface, "operstate")
    operstate, err = read_sysfs_attr(operstate_path)
    if err is None and operstate is not None:
        status["operstate"] = operstate
        if status["source"] == "sysfs":
            status["up"] = operstate.lower() in ("up", "unknown")

    return status


def _read_proc_identity(proc_root: str, pid_entry: str) -> Tuple[str, List[str]]:
    comm = ""
    argv: List[str] = []

    try:
        with open(os.path.join(proc_root, pid_entry, "comm"), "r", encoding="utf-8", errors="replace") as fh:
            comm = fh.read().strip()
    except OSError:
        pass

    try:
        with open(os.path.join(proc_root, pid_entry, "cmdline"), "rb") as fh:
            raw = fh.read()
        argv = [arg.decode("utf-8", "replace") for arg in raw.split(b"\0") if arg]
    except OSError:
        pass

    if not comm and argv:
        comm = os.path.basename(argv[0])
    return comm, argv


def _matches_protected_diag_holder(comm: str, argv: Sequence[str]) -> bool:
    if comm in PROTECTED_DIAG_HOLDERS:
        return True
    for arg in argv:
        if os.path.basename(arg) in PROTECTED_DIAG_HOLDERS:
            return True
    return False


def find_diag_holders(
    proc_root: str = "/proc",
    diag_path: str = DEFAULT_DIAG_PATH,
    self_pid: Optional[int] = None,
) -> List[Dict[str, object]]:
    """Scan ``proc_root/<pid>/fd`` for processes holding ``/dev/diag``."""
    my_pid = os.getpid() if self_pid is None else self_pid
    holders: List[Dict[str, object]] = []

    if not os.path.isdir(proc_root):
        return holders

    targets: Set[str] = {diag_path}
    try:
        targets.add(os.path.realpath(diag_path))
    except OSError:
        pass

    try:
        entries = os.listdir(proc_root)
    except OSError:
        return holders

    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue

        fd_dir = os.path.join(proc_root, entry, "fd")
        try:
            fd_names = os.listdir(fd_dir)
        except OSError:
            continue

        holds_diag = False
        for fd_name in fd_names:
            try:
                link = os.readlink(os.path.join(fd_dir, fd_name))
            except OSError:
                continue
            normalized = link[:-10] if link.endswith(" (deleted)") else link
            if link in targets or normalized in targets:
                holds_diag = True
                break

        if not holds_diag:
            continue

        comm, argv = _read_proc_identity(proc_root, entry)
        holders.append(
            {
                "pid": pid,
                "comm": comm,
                "cmdline": argv,
                "is_lte_watch": _matches_protected_diag_holder(comm, argv),
            }
        )

    holders.sort(key=lambda h: int(h["pid"]))
    return holders


def run_stage1_inventory(
    sysfs_root: str = DEFAULT_SYSFS_ROOT,
    proc_root: str = "/proc",
    diag_path: str = DEFAULT_DIAG_PATH,
    net_sysfs_root: str = DEFAULT_NET_SYSFS_ROOT,
    runner: Optional[CommandRunner] = None,
    self_pid: Optional[int] = None,
) -> Dict[str, object]:
    """Execute full Stage 1 passive read-only inventory (zero sysfs writes)."""
    sysfs = inspect_android_usb_sysfs(sysfs_root=sysfs_root)
    props = read_android_usb_props(runner=runner)
    rndis = inspect_rndis_status(
        runner=runner,
        net_sysfs_root=net_sysfs_root,
    )
    diag_holders = find_diag_holders(
        proc_root=proc_root,
        diag_path=diag_path,
        self_pid=self_pid,
    )

    diag_in_props = "diag" in props["config_functions"]
    diag_in_sysfs = "diag" in sysfs["current_functions"]
    lte_watch_holding_diag = any(bool(h.get("is_lte_watch")) for h in diag_holders)

    return {
        "sysfs": sysfs,
        "props": props,
        "rndis0": rndis,
        "diag_holders": diag_holders,
        "diag_active": bool(diag_in_props or diag_in_sysfs or diag_holders),
        "diag_active_reasons": [
            reason
            for cond, reason in (
                (diag_in_props, "diag present in sys.usb.config"),
                (diag_in_sysfs, "diag present in android0/functions"),
                (lte_watch_holding_diag, "/dev/diag held by lte_watch.py"),
                (bool(diag_holders) and not lte_watch_holding_diag, "/dev/diag held by active process"),
            )
            if cond
        ],
    }
