"""Read-only multi-backend BLE hardware capability discovery.

Probes all four candidate BLE backends on TB-X704V (LineageOS 18.1, kernel 3.18.140)
without altering Bluetooth power state or disturbing ``wlan0``:
1. ``android_cli`` — ``cmd bluetooth_manager`` and ``dumpsys bluetooth_manager``
2. ``linux_hci`` — ``AF_BLUETOOTH`` / raw HCI socket, ``hci*`` sysfs, and ``btmon``
3. ``wcnss_smd`` — ``/dev/smd2`` and ``/dev/smd3`` metadata, R/W permissions, and FD holders
4. ``usb_otg`` — ``/sys/bus/usb/devices`` Bluetooth class ``e0`` and USB ``hci*`` enumeration
"""

from __future__ import annotations

import errno
import os
import shutil
import socket
import stat
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import (
    BACKEND_ANDROID_CLI,
    BACKEND_LINUX_HCI,
    BACKEND_PERMISSION_DENIED,
    BACKEND_UNAVAILABLE,
    BACKEND_USB_OTG,
    BACKEND_VERIFIED,
    BACKEND_WCNSS_SMD,
    DEFAULT_DISCOVERY_CMD_TIMEOUT_SEC,
    DEFAULT_SMD_NODES,
    DEFAULT_SYS_BT_DIR,
    DEFAULT_SYS_USB_DIR,
    PROBE_FAIL,
    PROBE_PASS,
    PROBE_PERMISSION_DENIED,
    SCAN_PRIORITY_ORDER,
    UNVERIFIED_HARDWARE_ASSUMPTIONS,
)
from .ad_parser import parse_dumpsys_bluetooth_state
from .io_utils import find_device_holders, utc_iso

AF_BLUETOOTH_NUM = getattr(socket, "AF_BLUETOOTH", 31)
BTPROTO_HCI_NUM = getattr(socket, "BTPROTO_HCI", 1)

_PERM_DENIED_MARKERS = (
    "permission denied",
    "securityexception",
    "selinux",
    "avc: denied",
    "not allowed",
    "requires android.permission",
)

CommandRunner = Callable[[Sequence[str], float], Tuple[Optional[int], str, str, Optional[str]]]


def _default_run_cmd(
    argv: Sequence[str],
    timeout: float = DEFAULT_DISCOVERY_CMD_TIMEOUT_SEC,
) -> Tuple[Optional[int], str, str, Optional[str]]:
    """Run a read-only command with a strict timeout; never raises on missing binary."""
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or "", None
    except FileNotFoundError:
        return None, "", "", "not_found"
    except PermissionError:
        return None, "", "", "permission_denied"
    except subprocess.TimeoutExpired:
        return None, "", "", "timeout"
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            return None, "", "", "permission_denied"
        return None, "", "", f"os_error:{exc.errno}"


def _status_to_probe_result(status: str) -> str:
    if status == BACKEND_VERIFIED:
        return PROBE_PASS
    if status == BACKEND_PERMISSION_DENIED:
        return PROBE_PERMISSION_DENIED
    return PROBE_FAIL


def _resolve_android_binary(name: str, which_fn: Callable[[str], Optional[str]] = shutil.which) -> Optional[str]:
    for candidate in (f"/system/bin/{name}", f"/vendor/bin/{name}"):
        if os.path.exists(candidate):
            return candidate
    return which_fn(name)


def _has_perm_denied_output(stdout: str, stderr: str) -> bool:
    combined = f"{stdout}\n{stderr}".lower()
    return any(marker in combined for marker in _PERM_DENIED_MARKERS)


def probe_android_cli(
    *,
    run_cmd: CommandRunner = _default_run_cmd,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    timeout: float = DEFAULT_DISCOVERY_CMD_TIMEOUT_SEC,
) -> Dict[str, Any]:
    """Read-only probe of Android 11 ``cmd bluetooth_manager`` and ``dumpsys bluetooth_manager``."""
    cmd_bin = _resolve_android_binary("cmd", which_fn=which_fn)
    dumpsys_bin = _resolve_android_binary("dumpsys", which_fn=which_fn)

    checks: Dict[str, Any] = {
        "cmd_binary": cmd_bin,
        "dumpsys_binary": dumpsys_bin,
        "cmd_bluetooth_manager": {"available": False, "reason": "binary_missing"},
        "dumpsys_bluetooth_manager": {"available": False, "reason": "binary_missing"},
        "prior_bt_state": {"enabled": None, "state": None, "address": None},
    }

    any_perm_denied = False
    cmd_ok = False
    dumpsys_ok = False

    if cmd_bin:
        # Read-only help query: never toggles BT power state in discovery mode.
        rc, out, err, run_err = run_cmd([cmd_bin, "bluetooth_manager", "help"], timeout)
        if run_err == "permission_denied" or _has_perm_denied_output(out, err):
            any_perm_denied = True
            checks["cmd_bluetooth_manager"] = {"available": False, "reason": "permission_denied", "rc": rc}
        elif run_err:
            checks["cmd_bluetooth_manager"] = {"available": False, "reason": run_err, "rc": rc}
        elif rc == 0 and ("bluetooth" in out.lower() or "enable" in out.lower() or out.strip()):
            cmd_ok = True
            checks["cmd_bluetooth_manager"] = {"available": True, "reason": "ok", "rc": rc}
        else:
            detail = (err or out).strip()[:160] or f"exit_{rc}"
            checks["cmd_bluetooth_manager"] = {"available": False, "reason": detail, "rc": rc}

    if dumpsys_bin:
        rc, out, err, run_err = run_cmd([dumpsys_bin, "bluetooth_manager"], timeout)
        if run_err == "permission_denied" or _has_perm_denied_output(out, err):
            any_perm_denied = True
            checks["dumpsys_bluetooth_manager"] = {"available": False, "reason": "permission_denied", "rc": rc}
        elif run_err:
            checks["dumpsys_bluetooth_manager"] = {"available": False, "reason": run_err, "rc": rc}
        elif rc == 0 and out.strip() and "can't find service" not in out.lower():
            dumpsys_ok = True
            parsed = parse_dumpsys_bluetooth_state(out)
            checks["prior_bt_state"] = parsed
            checks["dumpsys_bluetooth_manager"] = {"available": True, "reason": "ok", "rc": rc}
        else:
            detail = (err or out).strip()[:160] or f"exit_{rc}"
            checks["dumpsys_bluetooth_manager"] = {"available": False, "reason": detail, "rc": rc}

    if dumpsys_ok or cmd_ok:
        status = BACKEND_VERIFIED
        reason = "android_bluetooth_manager_accessible"
    elif any_perm_denied:
        status = BACKEND_PERMISSION_DENIED
        reason = "android_bluetooth_manager_permission_denied"
    else:
        status = BACKEND_UNAVAILABLE
        reason = "android_bluetooth_manager_unavailable"

    return {
        "backend": BACKEND_ANDROID_CLI,
        "status": status,
        "probe_result": _status_to_probe_result(status),
        "reason": reason,
        "can_passive_scan": bool(dumpsys_ok),
        "details": checks,
    }


def _list_hci_interfaces(sys_bt_dir: str = DEFAULT_SYS_BT_DIR) -> List[str]:
    if not os.path.isdir(sys_bt_dir):
        return []
    try:
        return sorted(name for name in os.listdir(sys_bt_dir) if name.startswith("hci"))
    except OSError:
        return []


def probe_linux_hci(
    *,
    sys_bt_dir: str = DEFAULT_SYS_BT_DIR,
    socket_factory: Callable[..., Any] = socket.socket,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
) -> Dict[str, Any]:
    """Read-only probe of Linux ``AF_BLUETOOTH``, raw HCI socket, ``hci*``, and ``btmon``."""
    hci_devs = _list_hci_interfaces(sys_bt_dir)
    btmon_bin = which_fn("btmon")

    af_bt_supported = False
    raw_hci_ok = False
    raw_hci_perm_denied = False
    sock_reason = "untested"

    try:
        sock = socket_factory(AF_BLUETOOTH_NUM, socket.SOCK_RAW, BTPROTO_HCI_NUM)
        try:
            af_bt_supported = True
            raw_hci_ok = True
            sock_reason = "ok"
        finally:
            try:
                sock.close()
            except OSError:
                pass
    except PermissionError:
        af_bt_supported = True
        raw_hci_perm_denied = True
        sock_reason = "permission_denied"
    except OSError as exc:
        if exc.errno in (errno.EPERM, errno.EACCES):
            af_bt_supported = True
            raw_hci_perm_denied = True
            sock_reason = "permission_denied"
        elif exc.errno in (errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT, errno.EPFNOSUPPORT):
            af_bt_supported = False
            sock_reason = f"unsupported_errno_{exc.errno}"
        else:
            sock_reason = f"os_error_{exc.errno}"

    python_af_bt_attr = hasattr(socket, "AF_BLUETOOTH")

    if raw_hci_ok and hci_devs:
        status = BACKEND_VERIFIED
        reason = f"hci_ready:{','.join(hci_devs)}"
    elif raw_hci_perm_denied:
        status = BACKEND_PERMISSION_DENIED
        reason = "raw_hci_socket_permission_denied"
    elif af_bt_supported and not hci_devs:
        status = BACKEND_UNAVAILABLE
        reason = "af_bluetooth_ok_no_hci_adapter"
    else:
        status = BACKEND_UNAVAILABLE
        reason = f"af_bluetooth_unavailable:{sock_reason}"

    return {
        "backend": BACKEND_LINUX_HCI,
        "status": status,
        "probe_result": _status_to_probe_result(status),
        "reason": reason,
        "can_passive_scan": bool(status == BACKEND_VERIFIED and (python_af_bt_attr or btmon_bin)),
        "details": {
            "af_bluetooth_supported": af_bt_supported,
            "python_af_bluetooth_compiled": python_af_bt_attr,
            "raw_hci_socket": sock_reason,
            "hci_interfaces": hci_devs,
            "hci0_present": "hci0" in hci_devs,
            "btmon_binary": btmon_bin,
        },
    }


def probe_wcnss_smd(
    *,
    smd_nodes: Sequence[str] = DEFAULT_SMD_NODES,
    proc_root: str = "/proc",
    access_fn: Callable[[str, int], bool] = os.access,
) -> Dict[str, Any]:
    """Read-only metadata, permission, and holder probe of ``/dev/smd2`` and ``/dev/smd3``."""
    holders_map = find_device_holders(smd_nodes, proc_root=proc_root)
    node_reports: Dict[str, Any] = {}
    any_verified = False
    any_perm_denied = False
    any_present = False

    for path in smd_nodes:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            node_reports[path] = {"exists": False, "status": BACKEND_UNAVAILABLE, "reason": "absent"}
            continue
        except PermissionError:
            any_perm_denied = True
            node_reports[path] = {"exists": True, "status": BACKEND_PERMISSION_DENIED, "reason": "lstat_permission_denied"}
            continue
        except OSError as exc:
            node_reports[path] = {"exists": False, "status": BACKEND_UNAVAILABLE, "reason": f"lstat_errno_{exc.errno}"}
            continue

        any_present = True
        is_char = stat.S_ISCHR(st.st_mode)
        readable = bool(access_fn(path, os.R_OK))
        writable = bool(access_fn(path, os.W_OK))
        holders = holders_map.get(path, [])

        if readable and writable and is_char:
            node_status = BACKEND_VERIFIED
            node_reason = "rw_accessible_busy" if holders else "rw_accessible"
            any_verified = True
        elif not readable or not writable:
            node_status = BACKEND_PERMISSION_DENIED
            node_reason = "missing_rw_permission"
            any_perm_denied = True
        else:
            node_status = BACKEND_UNAVAILABLE
            node_reason = "not_char_device"

        node_reports[path] = {
            "exists": True,
            "is_char_device": is_char,
            "mode": oct(stat.S_IMODE(st.st_mode)),
            "uid": st.st_uid,
            "gid": st.st_gid,
            "readable": readable,
            "writable": writable,
            "holders": holders,
            "status": node_status,
            "reason": node_reason,
        }

    if any_verified:
        status = BACKEND_VERIFIED
        uncontested = [
            p for p, info in node_reports.items()
            if info.get("status") == BACKEND_VERIFIED and not info.get("holders")
        ]
        reason = "smd_nodes_accessible" if uncontested else "smd_nodes_accessible_but_held"
    elif any_perm_denied:
        status = BACKEND_PERMISSION_DENIED
        reason = "smd_nodes_permission_denied"
    elif any_present:
        status = BACKEND_UNAVAILABLE
        reason = "smd_nodes_not_usable"
    else:
        status = BACKEND_UNAVAILABLE
        reason = "smd_nodes_absent"

    uncontested_verified = any(
        info.get("status") == BACKEND_VERIFIED and not info.get("holders")
        for info in node_reports.values()
    )

    return {
        "backend": BACKEND_WCNSS_SMD,
        "status": status,
        "probe_result": _status_to_probe_result(status),
        "reason": reason,
        "can_passive_scan": uncontested_verified,
        "details": {"nodes": node_reports},
    }


def _read_sysfs_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def probe_usb_otg(
    *,
    sys_usb_dir: str = DEFAULT_SYS_USB_DIR,
    sys_bt_dir: str = DEFAULT_SYS_BT_DIR,
    socket_factory: Callable[..., Any] = socket.socket,
) -> Dict[str, Any]:
    """Read-only probe of USB-C OTG Bluetooth adapters (class ``e0``) and USB ``hci*``."""
    usb_bt_devices: List[Dict[str, Any]] = []
    if os.path.isdir(sys_usb_dir):
        try:
            entries = sorted(os.listdir(sys_usb_dir))
        except OSError:
            entries = []
        seen_ids = set()
        for entry in entries:
            dev_dir = os.path.join(sys_usb_dir, entry)
            if not os.path.isdir(dev_dir):
                continue
            dev_class = _read_sysfs_text(os.path.join(dev_dir, "bDeviceClass")).lower()
            iface_class = _read_sysfs_text(os.path.join(dev_dir, "bInterfaceClass")).lower()
            iface_sub = _read_sysfs_text(os.path.join(dev_dir, "bInterfaceSubClass")).lower()
            iface_proto = _read_sysfs_text(os.path.join(dev_dir, "bInterfaceProtocol")).lower()

            is_bt_class = (dev_class == "e0") or (
                iface_class == "e0" and iface_sub in ("01", "") and iface_proto in ("01", "")
            )
            if not is_bt_class:
                continue

            # For interface nodes like "1-1:1.0", idVendor/idProduct live on parent "1-1".
            base_id = entry.split(":", 1)[0]
            if base_id in seen_ids:
                continue
            seen_ids.add(base_id)
            parent_dir = os.path.join(sys_usb_dir, base_id)
            vendor = _read_sysfs_text(os.path.join(parent_dir, "idVendor"))
            product = _read_sysfs_text(os.path.join(parent_dir, "idProduct"))
            prod_name = _read_sysfs_text(os.path.join(parent_dir, "product"))
            mfg = _read_sysfs_text(os.path.join(parent_dir, "manufacturer"))
            usb_bt_devices.append(
                {
                    "sysfs_id": base_id,
                    "idVendor": vendor,
                    "idProduct": product,
                    "product": prod_name,
                    "manufacturer": mfg,
                    "device_class": dev_class or iface_class,
                }
            )

    usb_hci_devs: List[str] = []
    for hci in _list_hci_interfaces(sys_bt_dir):
        hci_path = os.path.join(sys_bt_dir, hci)
        real = os.path.realpath(hci_path)
        dev_link = os.path.realpath(os.path.join(hci_path, "device")) if os.path.exists(os.path.join(hci_path, "device")) else ""
        if "/usb" in real.lower() or "/usb" in dev_link.lower():
            usb_hci_devs.append(hci)

    sock_perm_denied = False
    sock_ok = False
    if usb_hci_devs:
        try:
            sock = socket_factory(AF_BLUETOOTH_NUM, socket.SOCK_RAW, BTPROTO_HCI_NUM)
            try:
                sock_ok = True
            finally:
                try:
                    sock.close()
                except OSError:
                    pass
        except PermissionError:
            sock_perm_denied = True
        except OSError as exc:
            if exc.errno in (errno.EPERM, errno.EACCES):
                sock_perm_denied = True

    if usb_bt_devices and usb_hci_devs and sock_ok:
        status = BACKEND_VERIFIED
        reason = f"usb_bt_hci_ready:{','.join(usb_hci_devs)}"
    elif usb_bt_devices and usb_hci_devs and sock_perm_denied:
        status = BACKEND_PERMISSION_DENIED
        reason = "usb_bt_hci_permission_denied"
    elif usb_bt_devices and not usb_hci_devs:
        status = BACKEND_UNAVAILABLE
        reason = "usb_bt_present_no_hci_driver"
    else:
        status = BACKEND_UNAVAILABLE
        reason = "no_usb_bt_adapter"

    return {
        "backend": BACKEND_USB_OTG,
        "status": status,
        "probe_result": _status_to_probe_result(status),
        "reason": reason,
        "can_passive_scan": bool(status == BACKEND_VERIFIED),
        "details": {
            "usb_bt_devices": usb_bt_devices,
            "usb_hci_interfaces": usb_hci_devs,
        },
    }


def run_capability_discovery(
    *,
    run_cmd: CommandRunner = _default_run_cmd,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    socket_factory: Callable[..., Any] = socket.socket,
    sys_bt_dir: str = DEFAULT_SYS_BT_DIR,
    sys_usb_dir: str = DEFAULT_SYS_USB_DIR,
    smd_nodes: Sequence[str] = DEFAULT_SMD_NODES,
    proc_root: str = "/proc",
    access_fn: Callable[[str, int], bool] = os.access,
    cmd_timeout: float = DEFAULT_DISCOVERY_CMD_TIMEOUT_SEC,
) -> Dict[str, Any]:
    """Run read-only discovery across all four candidate BLE backends."""
    t0 = time.monotonic()
    backends = {
        BACKEND_ANDROID_CLI: probe_android_cli(run_cmd=run_cmd, which_fn=which_fn, timeout=cmd_timeout),
        BACKEND_LINUX_HCI: probe_linux_hci(
            sys_bt_dir=sys_bt_dir,
            socket_factory=socket_factory,
            which_fn=which_fn,
        ),
        BACKEND_WCNSS_SMD: probe_wcnss_smd(
            smd_nodes=smd_nodes,
            proc_root=proc_root,
            access_fn=access_fn,
        ),
        BACKEND_USB_OTG: probe_usb_otg(
            sys_usb_dir=sys_usb_dir,
            sys_bt_dir=sys_bt_dir,
            socket_factory=socket_factory,
        ),
    }

    verified = [b for b in SCAN_PRIORITY_ORDER if backends[b]["status"] == BACKEND_VERIFIED]
    scannable = [b for b in SCAN_PRIORITY_ORDER if backends[b]["status"] == BACKEND_VERIFIED and backends[b]["can_passive_scan"]]
    elapsed = round(time.monotonic() - t0, 4)

    return {
        "schema_version": 1,
        "mode": "read_only_discovery",
        "ts": round(time.time(), 6),
        "ts_iso": utc_iso(),
        "elapsed_sec": elapsed,
        "radio_state_modified": False,
        "wlan0_disturbed": False,
        "backends": backends,
        "verified_backends": verified,
        "scannable_backends": scannable,
        "recommended_backend": scannable[0] if scannable else None,
        "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
    }
