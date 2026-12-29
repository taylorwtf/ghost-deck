#!/usr/bin/env python3
"""USB, /dev/bus/usb, /sys, libusb, OTG VBUS, and /proc RSS inspection utilities.

Pure Python stdlib (compatible with Ubuntu 22.04 Python 3.10+ and 3.12).
Zero outbound network calls. Zero synthetic hardware data.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import glob
import os
import re
import stat
import struct
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

try:
    from . import (
        EXTENDED_RTL_VID_PIDS,
        LAB_PROC_PATTERNS,
        PRIMARY_RTL_VID_PIDS,
        PRODUCTION_PROC_PATTERNS,
    )
    from ..gates import DEFAULT_PRODUCTION_RESTART_PROCESSES
except ImportError:  # pragma: no cover - direct script execution inside chroot
    import sys

    _pkg_dir = Path(__file__).resolve().parent
    _lab_dir = _pkg_dir.parent
    _repo_root = _lab_dir.parent.parent
    if str(_repo_root) not in sys.path:
        sys.path.append(str(_repo_root))
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    if str(_pkg_dir) not in sys.path:
        sys.path.insert(0, str(_pkg_dir))
    from __init__ import (  # type: ignore
        EXTENDED_RTL_VID_PIDS,
        LAB_PROC_PATTERNS,
        PRIMARY_RTL_VID_PIDS,
        PRODUCTION_PROC_PATTERNS,
    )
    from deck.lab.gates import DEFAULT_PRODUCTION_RESTART_PROCESSES  # type: ignore


USB_DESC_STRUCT_FMT = "<BBHBBBBHHHBBBB"
USB_DESC_SIZE = struct.calcsize(USB_DESC_STRUCT_FMT)  # 18 bytes


@dataclass
class UsbDeviceInfo:
    vid: str
    pid: str
    bus: Optional[int] = None
    dev: Optional[int] = None
    devnode: Optional[str] = None
    devnode_readable: Optional[bool] = None
    devnode_writable: Optional[bool] = None
    devnode_mode: Optional[str] = None
    devnode_uid: Optional[int] = None
    devnode_gid: Optional[int] = None
    sysfs_path: Optional[str] = None
    product: Optional[str] = None
    manufacturer: Optional[str] = None
    bmax_power: Optional[str] = None
    speed: Optional[str] = None
    source: str = "unknown"
    is_primary_rtl: bool = False

    @property
    def vid_pid(self) -> str:
        return f"{self.vid}:{self.pid}"

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["vid_pid"] = self.vid_pid
        return d


def is_rtl_vid_pid(vid: str, pid: str, include_extended: bool = True) -> bool:
    pair = (vid.strip().lower().zfill(4), pid.strip().lower().zfill(4))
    table = EXTENDED_RTL_VID_PIDS if include_extended else PRIMARY_RTL_VID_PIDS
    return pair in table


def parse_usb_device_descriptor(raw: bytes) -> Optional[Dict[str, Any]]:
    """Parse the 18-byte USB device descriptor read from /dev/bus/usb/BBB/DDD."""
    if len(raw) < USB_DESC_SIZE:
        return None
    fields = struct.unpack(USB_DESC_STRUCT_FMT, raw[:USB_DESC_SIZE])
    b_length, b_desc_type = fields[0], fields[1]
    if b_length < USB_DESC_SIZE or b_desc_type != 0x01:
        return None
    vid = f"{fields[7]:04x}"
    pid = f"{fields[8]:04x}"
    bcd_usb = f"{fields[2] >> 8}.{(fields[2] >> 4) & 0xF}{fields[2] & 0xF}"
    return {
        "bLength": b_length,
        "bDescriptorType": b_desc_type,
        "bcdUSB": bcd_usb,
        "bDeviceClass": fields[3],
        "bDeviceSubClass": fields[4],
        "bDeviceProtocol": fields[5],
        "bMaxPacketSize0": fields[6],
        "vid": vid,
        "pid": pid,
        "bcdDevice": f"{fields[9]:04x}",
        "bNumConfigurations": fields[13],
    }


def inspect_devnode(path: Path) -> Dict[str, Any]:
    """Return permission and ownership metadata for a /dev/bus/usb node."""
    info: Dict[str, Any] = {
        "path": str(path),
        "exists": path.exists(),
        "readable": False,
        "writable": False,
        "mode": None,
        "uid": None,
        "gid": None,
        "is_char_device": False,
    }
    try:
        st = os.stat(path)
        info["mode"] = oct(stat.S_IMODE(st.st_mode))
        info["uid"] = st.st_uid
        info["gid"] = st.st_gid
        info["is_char_device"] = stat.S_ISCHR(st.st_mode)
        info["readable"] = os.access(path, os.R_OK)
        info["writable"] = os.access(path, os.W_OK)
    except OSError as exc:
        info["error"] = str(exc)
    return info


def inspect_dev_bus_usb(
    dev_bus_usb_root: str = "/dev/bus/usb",
    include_extended: bool = True,
) -> Dict[str, Any]:
    """Check /dev/bus/usb existence, permissions, and enumerate USB device nodes.

    Reading the 18-byte device descriptor directly from /dev/bus/usb/BBB/DDD
    allows RTL2832U detection even inside chroots where /sys is not mounted
    (see boot/99-deck.sh:L194).
    """
    root = Path(dev_bus_usb_root)
    result: Dict[str, Any] = {
        "root": str(root),
        "exists": root.exists(),
        "is_dir": root.is_dir(),
        "accessible": False,
        "euid": os.geteuid(),
        "total_nodes": 0,
        "rw_nodes": 0,
        "ro_nodes": 0,
        "inaccessible_nodes": 0,
        "rtl_devices": [],
        "all_devices_count": 0,
        "errors": [],
    }
    if not root.is_dir():
        result["errors"].append(f"{root} does not exist or is not a directory")
        return result

    result["accessible"] = os.access(root, os.R_OK | os.X_OK)
    try:
        bus_dirs = sorted(p for p in root.iterdir() if p.is_dir() and p.name.isdigit())
    except OSError as exc:
        result["accessible"] = False
        result["errors"].append(f"failed to list {root}: {exc}")
        return result

    for bus_dir in bus_dirs:
        bus_num = int(bus_dir.name)
        try:
            dev_entries = sorted(p for p in bus_dir.iterdir() if p.name.isdigit())
        except FileNotFoundError:
            continue
        except OSError as exc:
            result["accessible"] = False
            result["errors"].append(f"failed to list {bus_dir}: {exc}")
            continue
        for dev_path in dev_entries:
            dev_num = int(dev_path.name)
            meta = inspect_devnode(dev_path)
            if not meta["readable"]:
                result["total_nodes"] += 1
                result["inaccessible_nodes"] += 1
                continue

            try:
                with open(dev_path, "rb") as fh:
                    raw = fh.read(USB_DESC_SIZE)
            except FileNotFoundError:
                continue
            except OSError as exc:
                result["total_nodes"] += 1
                result["inaccessible_nodes"] += 1
                result["errors"].append(f"read {dev_path}: {exc}")
                continue

            result["total_nodes"] += 1
            if meta["writable"]:
                result["rw_nodes"] += 1
            else:
                result["ro_nodes"] += 1

            desc = parse_usb_device_descriptor(raw)
            if desc:
                result["all_devices_count"] += 1
                if is_rtl_vid_pid(desc["vid"], desc["pid"], include_extended=include_extended):
                    dev_info = UsbDeviceInfo(
                        vid=desc["vid"],
                        pid=desc["pid"],
                        bus=bus_num,
                        dev=dev_num,
                        devnode=str(dev_path),
                        devnode_readable=meta["readable"],
                        devnode_writable=meta["writable"],
                        devnode_mode=meta["mode"],
                        devnode_uid=meta["uid"],
                        devnode_gid=meta["gid"],
                        source="dev_bus_usb",
                        is_primary_rtl=(desc["vid"], desc["pid"]) in PRIMARY_RTL_VID_PIDS,
                    )
                    result["rtl_devices"].append(dev_info.to_dict())

    return result


def _read_text_opt(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def inspect_sysfs_usb(
    sys_usb_root: str = "/sys/bus/usb/devices",
    dev_bus_usb_root: str = "/dev/bus/usb",
    include_extended: bool = True,
) -> Dict[str, Any]:
    """Check /sys/bus/usb/devices visibility and scan for RTL2832U dongles."""
    root = Path(sys_usb_root)
    result: Dict[str, Any] = {
        "root": str(root),
        "exists": root.exists(),
        "is_dir": root.is_dir(),
        "visible": False,
        "total_usb_devices": 0,
        "rtl_devices": [],
        "note": None,
    }
    if not root.is_dir():
        result["note"] = (
            "sysfs USB tree not visible (boot/99-deck.sh bind-mounts /dev but omits /sys); "
            "libusb and /dev/bus/usb remain usable without /sys"
        )
        return result

    id_vendor_files = sorted(glob.glob(str(root / "*" / "idVendor")))
    result["total_usb_devices"] = len(id_vendor_files)
    result["visible"] = len(id_vendor_files) > 0
    if not id_vendor_files:
        result["note"] = "sysfs USB directory exists but contains no idVendor entries"

    for vpath_str in id_vendor_files:
        dev_dir = Path(vpath_str).parent
        vid = _read_text_opt(dev_dir / "idVendor")
        pid = _read_text_opt(dev_dir / "idProduct")
        if not vid or not pid:
            continue
        vid_norm = vid.lower().zfill(4)
        pid_norm = pid.lower().zfill(4)
        if not is_rtl_vid_pid(vid_norm, pid_norm, include_extended=include_extended):
            continue

        bus_raw = _read_text_opt(dev_dir / "busnum")
        dev_raw = _read_text_opt(dev_dir / "devnum")
        bus_num = int(bus_raw) if bus_raw and bus_raw.isdigit() else None
        dev_num = int(dev_raw) if dev_raw and dev_raw.isdigit() else None
        devnode: Optional[str] = None
        dev_meta: Dict[str, Any] = {}
        if bus_num is not None and dev_num is not None:
            candidate = Path(dev_bus_usb_root) / f"{bus_num:03d}" / f"{dev_num:03d}"
            devnode = str(candidate)
            dev_meta = inspect_devnode(candidate)

        info = UsbDeviceInfo(
            vid=vid_norm,
            pid=pid_norm,
            bus=bus_num,
            dev=dev_num,
            devnode=devnode,
            devnode_readable=dev_meta.get("readable"),
            devnode_writable=dev_meta.get("writable"),
            devnode_mode=dev_meta.get("mode"),
            devnode_uid=dev_meta.get("uid"),
            devnode_gid=dev_meta.get("gid"),
            sysfs_path=str(dev_dir),
            product=_read_text_opt(dev_dir / "product"),
            manufacturer=_read_text_opt(dev_dir / "manufacturer"),
            bmax_power=_read_text_opt(dev_dir / "bMaxPower"),
            speed=_read_text_opt(dev_dir / "speed"),
            source="sysfs",
            is_primary_rtl=(vid_norm, pid_norm) in PRIMARY_RTL_VID_PIDS,
        )
        result["rtl_devices"].append(info.to_dict())

    return result


class _LibusbDeviceDescriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bcdUSB", ctypes.c_uint16),
        ("bDeviceClass", ctypes.c_uint8),
        ("bDeviceSubClass", ctypes.c_uint8),
        ("bDeviceProtocol", ctypes.c_uint8),
        ("bMaxPacketSize0", ctypes.c_uint8),
        ("idVendor", ctypes.c_uint16),
        ("idProduct", ctypes.c_uint16),
        ("bcdDevice", ctypes.c_uint16),
        ("iManufacturer", ctypes.c_uint8),
        ("iProduct", ctypes.c_uint8),
        ("iSerialNumber", ctypes.c_uint8),
        ("bNumConfigurations", ctypes.c_uint8),
    ]


def _find_libusb_library() -> Optional[str]:
    found = ctypes.util.find_library("usb-1.0")
    if found:
        return found
    candidates = (
        "/usr/lib/aarch64-linux-gnu/libusb-1.0.so.0",
        "/lib/aarch64-linux-gnu/libusb-1.0.so.0",
        "/usr/lib/x86_64-linux-gnu/libusb-1.0.so.0",
        "/lib/x86_64-linux-gnu/libusb-1.0.so.0",
        "libusb-1.0.so.0",
    )
    for cand in candidates:
        if os.path.exists(cand):
            return cand
    return None


def enumerate_libusb_devices(
    dev_bus_usb_root: str = "/dev/bus/usb",
    include_extended: bool = True,
) -> Dict[str, Any]:
    """Enumerate USB devices using libusb-1.0 via ctypes (with clean teardown)."""
    lib_path = _find_libusb_library()
    result: Dict[str, Any] = {
        "library_found": bool(lib_path),
        "library_path": lib_path,
        "init_ok": False,
        "total_devices": 0,
        "rtl_devices": [],
        "error": None,
    }
    if not lib_path:
        result["error"] = "libusb-1.0 shared library not found"
        return result

    ctx = ctypes.c_void_p()
    dev_list = ctypes.POINTER(ctypes.c_void_p)()
    lib = None
    try:
        lib = ctypes.CDLL(lib_path)
        lib.libusb_init.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        lib.libusb_init.restype = ctypes.c_int
        lib.libusb_exit.argtypes = [ctypes.c_void_p]
        lib.libusb_exit.restype = None
        lib.libusb_get_device_list.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)),
        ]
        lib.libusb_get_device_list.restype = ctypes.c_ssize_t
        lib.libusb_free_device_list.argtypes = [
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_int,
        ]
        lib.libusb_free_device_list.restype = None
        lib.libusb_get_device_descriptor.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_LibusbDeviceDescriptor),
        ]
        lib.libusb_get_device_descriptor.restype = ctypes.c_int
        lib.libusb_get_bus_number.argtypes = [ctypes.c_void_p]
        lib.libusb_get_bus_number.restype = ctypes.c_uint8
        lib.libusb_get_device_address.argtypes = [ctypes.c_void_p]
        lib.libusb_get_device_address.restype = ctypes.c_uint8

        rc = lib.libusb_init(ctypes.byref(ctx))
        if rc != 0:
            result["error"] = f"libusb_init failed with code {rc}"
            return result
        result["init_ok"] = True

        count = lib.libusb_get_device_list(ctx, ctypes.byref(dev_list))
        if count < 0:
            result["error"] = f"libusb_get_device_list failed with code {count}"
            return result
        result["total_devices"] = int(count)

        for i in range(int(count)):
            dev_ptr = dev_list[i]
            if not dev_ptr:
                continue
            desc = _LibusbDeviceDescriptor()
            if lib.libusb_get_device_descriptor(dev_ptr, ctypes.byref(desc)) != 0:
                continue
            vid = f"{desc.idVendor:04x}"
            pid = f"{desc.idProduct:04x}"
            if not is_rtl_vid_pid(vid, pid, include_extended=include_extended):
                continue
            bus_num = int(lib.libusb_get_bus_number(dev_ptr))
            dev_num = int(lib.libusb_get_device_address(dev_ptr))
            node_path = Path(dev_bus_usb_root) / f"{bus_num:03d}" / f"{dev_num:03d}"
            meta = inspect_devnode(node_path)
            info = UsbDeviceInfo(
                vid=vid,
                pid=pid,
                bus=bus_num,
                dev=dev_num,
                devnode=str(node_path),
                devnode_readable=meta.get("readable"),
                devnode_writable=meta.get("writable"),
                devnode_mode=meta.get("mode"),
                devnode_uid=meta.get("uid"),
                devnode_gid=meta.get("gid"),
                source="libusb",
                is_primary_rtl=(vid, pid) in PRIMARY_RTL_VID_PIDS,
            )
            result["rtl_devices"].append(info.to_dict())
    except OSError as exc:
        result["error"] = f"failed loading libusb: {exc}"
    finally:
        if lib is not None:
            if dev_list:
                try:
                    lib.libusb_free_device_list(dev_list, 1)
                except Exception:
                    pass
            if ctx:
                try:
                    lib.libusb_exit(ctx)
                except Exception:
                    pass

    return result


def discover_rtl_devices(
    dev_bus_usb_root: str = "/dev/bus/usb",
    sys_usb_root: str = "/sys/bus/usb/devices",
    use_libusb: bool = True,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Combine libusb, /dev/bus/usb, and /sys/bus/usb/devices discovery.

    Returns (merged_rtl_devices, raw_checks_dict).
    """
    dev_check = inspect_dev_bus_usb(dev_bus_usb_root=dev_bus_usb_root)
    sys_check = inspect_sysfs_usb(sys_usb_root=sys_usb_root, dev_bus_usb_root=dev_bus_usb_root)
    libusb_check = (
        enumerate_libusb_devices(dev_bus_usb_root=dev_bus_usb_root)
        if use_libusb
        else {
            "library_found": False,
            "library_path": None,
            "init_ok": False,
            "total_devices": 0,
            "rtl_devices": [],
            "error": "libusb enumeration disabled",
        }
    )

    merged: Dict[Tuple[Optional[int], Optional[int], str], Dict[str, Any]] = {}
    # Merge in priority order: sysfs (richest strings) -> dev_bus_usb -> libusb
    for src_list in (
        sys_check["rtl_devices"],
        dev_check["rtl_devices"],
        libusb_check["rtl_devices"],
    ):
        for item in src_list:
            key = (item.get("bus"), item.get("dev"), item["vid_pid"])
            if key not in merged:
                merged[key] = dict(item)
                merged[key]["sources"] = [item["source"]]
            else:
                existing = merged[key]
                for k, v in item.items():
                    if k == "source":
                        continue
                    if existing.get(k) is None and v is not None:
                        existing[k] = v
                if item["source"] not in existing["sources"]:
                    existing["sources"].append(item["source"])

    devices = sorted(
        merged.values(),
        key=lambda d: (
            d.get("bus") if d.get("bus") is not None else 999,
            d.get("dev") if d.get("dev") is not None else 999,
            d["vid_pid"],
        ),
    )
    checks = {
        "dev_bus_usb": dev_check,
        "sysfs_usb": sys_check,
        "libusb": libusb_check,
    }
    return devices, checks


# Power supply attributes relevant to host OTG / battery health.
# Explicitly excludes input_current_max as an OTG host sourcing indicator
# (boot/99-deck.sh:L201 sets input_current_max for charging input, not VBUS output).
_VBUS_ATTRS = (
    "type",
    "online",
    "present",
    "status",
    "usb_otg",
    "voltage_now",
    "current_now",
    "capacity",
    "temp",
)

_USB_BROWNOUT_RE = re.compile(
    r"(over-?current|vbus|brownout|usb\s+\d+-\d+:.*(?:disconnect|reset|cannot enable|device not accepting|error -)|xhci|dwc3|ehci|ohci|msm_otg|phy.*vbus)",
    re.IGNORECASE,
)


def inspect_otg_vbus_power(
    power_mode: str = "unknown",
    power_supply_root: str = "/sys/class/power_supply",
    rtl_devices: Optional[Sequence[Dict[str, Any]]] = None,
    check_dmesg: bool = True,
) -> Dict[str, Any]:
    """Inspect USB-C OTG host VBUS and power telemetry without relying on input_current_max."""
    root = Path(power_supply_root)
    supplies: Dict[str, Dict[str, Any]] = {}
    if root.is_dir():
        for entry in sorted(root.iterdir()):
            if not entry.is_dir():
                continue
            attrs: Dict[str, Any] = {}
            for attr in _VBUS_ATTRS:
                val = _read_text_opt(entry / attr)
                if val is not None:
                    attrs[attr] = val
            if attrs:
                supplies[entry.name] = attrs

    dongle_max_power = [
        {
            "vid_pid": d.get("vid_pid"),
            "bus": d.get("bus"),
            "dev": d.get("dev"),
            "bMaxPower": d.get("bmax_power"),
        }
        for d in (rtl_devices or [])
    ]

    dmesg_usb_warnings: List[str] = []
    dmesg_accessible = False
    if check_dmesg:
        try:
            proc = subprocess.run(
                ["dmesg"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if proc.returncode == 0:
                dmesg_accessible = True
                dmesg_usb_warnings = [
                    line.strip()
                    for line in proc.stdout.splitlines()
                    if _USB_BROWNOUT_RE.search(line)
                ]
        except (OSError, subprocess.SubprocessError):
            pass

    otg_detected = any(
        str(s.get("usb_otg", "")).strip() == "1"
        or "otg" in name.lower()
        for name, s in supplies.items()
    )

    return {
        "power_mode": power_mode,
        "power_supply_visible": root.is_dir(),
        "supplies": supplies,
        "otg_sysfs_active": otg_detected,
        "dongle_bmax_power": dongle_max_power,
        "dmesg_accessible": dmesg_accessible,
        "dmesg_usb_warning_count": len(dmesg_usb_warnings),
        "dmesg_usb_warnings": dmesg_usb_warnings,
        "caution": (
            "boot/99-deck.sh:L201 input_current_max controls charging input current, "
            "not OTG VBUS host sourcing; RTL2832U dongles draw ~250-300 mA and may "
            "require a powered OTG Y-cable if direct OTG browns out."
        ),
    }


def sample_pipeline_rss(
    proc_root: Union[str, Path] = "/proc",
    extra_pids: Optional[Iterable[int]] = None,
    tracked_processes: Sequence[str] = DEFAULT_PRODUCTION_RESTART_PROCESSES,
) -> Dict[str, Any]:
    """Measure RSS (VmRSS) of production deck daemons and lab RTL-SDR processes."""
    proc_path = Path(proc_root)
    extra_pid_set = {int(p) for p in (extra_pids or []) if p}
    prod_kb = 0
    lab_kb = 0
    processes: List[Dict[str, Any]] = []
    tracked_pids: Dict[str, List[int]] = {proc: [] for proc in tracked_processes}

    for cmdline_file in glob.glob(str(proc_path / "[0-9]*" / "cmdline")):
        pid_str = Path(cmdline_file).parent.name
        if not pid_str.isdigit():
            continue
        pid = int(pid_str)
        try:
            cl = Path(cmdline_file).read_text(encoding="utf-8", errors="replace").replace("\0", " ").strip()
        except OSError:
            continue
        matched_tracked = [proc for proc in tracked_processes if cl and proc in cl]
        is_prod = bool(matched_tracked) or any(pat in cl for pat in PRODUCTION_PROC_PATTERNS)
        is_lab = (pid in extra_pid_set) or any(pat in cl for pat in LAB_PROC_PATTERNS)
        if not (is_prod or is_lab):
            continue
        for proc in matched_tracked:
            tracked_pids[proc].append(pid)
        try:
            status_txt = (proc_path / pid_str / "status").read_text(encoding="utf-8", errors="replace")
            rss_kb = 0
            for line in status_txt.splitlines():
                if line.startswith("VmRSS:"):
                    rss_kb = int(line.split()[1])
                    break
        except (OSError, ValueError, IndexError):
            continue

        role = "lab" if is_lab and not is_prod else "production"
        if role == "lab":
            lab_kb += rss_kb
        else:
            prod_kb += rss_kb
        processes.append({
            "pid": pid,
            "role": role,
            "rss_kb": rss_kb,
            "cmdline": cl[:120],
        })

    for proc in tracked_pids:
        tracked_pids[proc] = sorted(set(tracked_pids[proc]))

    mem_avail_mb: Optional[float] = None
    try:
        meminfo = (proc_path / "meminfo").read_text(encoding="utf-8", errors="replace")
        for line in meminfo.splitlines():
            if line.startswith("MemAvailable:"):
                mem_avail_mb = round(int(line.split()[1]) / 1024.0, 2)
                break
    except (OSError, ValueError, IndexError):
        pass

    total_kb = prod_kb + lab_kb
    return {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "production_rss_mb": round(prod_kb / 1024.0, 2),
        "lab_rss_mb": round(lab_kb / 1024.0, 2),
        "total_rss_mb": round(total_kb / 1024.0, 2),
        "mem_available_mb": mem_avail_mb,
        "process_count": len(processes),
        "processes": processes,
        "tracked_pids": tracked_pids,
    }
