#!/usr/bin/env python3
"""Read-only external USB Wi-Fi monitor adapter & kernel module readiness audit.

Never modifies wlan0, con_mode, or kernel modules. Enumerates USB devices directly
from /dev/bus/usb/BBB/DDD 18-byte device descriptors (works even inside Ubuntu
chroots where /sys is omitted by boot/99-deck.sh) and inspects /proc/modules and
/proc/config.gz for CONFIG_MODULES=y and ath9k_htc readiness.
"""

from __future__ import annotations

import argparse
import glob
import gzip
import json
import os
import stat
import struct
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from . import (
        DEFAULT_OUT_DIR,
        STATE_LIVE_READY,
        STATE_STANDBY_NO_KERNEL_DRIVER,
        STATE_STANDBY_NO_USB_ADAPTER,
        utc_iso,
        write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct script execution on device
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from __init__ import (  # type: ignore
        DEFAULT_OUT_DIR,
        STATE_LIVE_READY,
        STATE_STANDBY_NO_KERNEL_DRIVER,
        STATE_STANDBY_NO_USB_ADAPTER,
        utc_iso,
        write_json_atomic,
    )


USB_DESC_STRUCT_FMT = "<BBHBBBBHHHBBBB"
USB_DESC_SIZE = struct.calcsize(USB_DESC_STRUCT_FMT)  # 18 bytes

# Known monitor-capable USB Wi-Fi adapters: (vid, pid) -> (chipset, kernel_driver, is_ar9271)
KNOWN_USB_WIFI_ADAPTERS: Dict[Tuple[str, str], Tuple[str, str, bool]] = {
    ("0cf3", "9271"): ("Atheros AR9271", "ath9k_htc", True),
    ("0cf3", "1006"): ("Atheros AR9271 (TP-Link/OEM)", "ath9k_htc", True),
    ("0cf3", "7015"): ("Atheros AR7010+AR9287", "ath9k_htc", False),
    ("040d", "3801"): ("Atheros AR9271 (VIA/OEM)", "ath9k_htc", True),
    ("0846", "9030"): ("Atheros AR9271 (Netgear WNA1100)", "ath9k_htc", True),
    ("13d3", "3327"): ("Atheros AR9271 (IMC Networks)", "ath9k_htc", True),
    ("148f", "7601"): ("MediaTek MT7601U", "mt7601u", False),
    ("0e8d", "7612"): ("MediaTek MT7612U", "mt76x2u", False),
    ("0bda", "8812"): ("Realtek RTL8812AU", "88XXau", False),
}


def parse_usb_device_descriptor(raw: bytes) -> Optional[Dict[str, Any]]:
    """Parse an 18-byte USB device descriptor read from ``/dev/bus/usb/BBB/DDD``."""
    if len(raw) < USB_DESC_SIZE:
        return None
    fields = struct.unpack(USB_DESC_STRUCT_FMT, raw[:USB_DESC_SIZE])
    b_length, b_desc_type = fields[0], fields[1]
    if b_length < USB_DESC_SIZE or b_desc_type != 0x01:
        return None
    return {
        "bLength": b_length,
        "bDescriptorType": b_desc_type,
        "vid": f"{fields[7]:04x}",
        "pid": f"{fields[8]:04x}",
        "bcdDevice": f"{fields[9]:04x}",
        "bDeviceClass": fields[3],
        "bNumConfigurations": fields[13],
    }


def _read_text_opt(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def enumerate_usb_wifi_adapters(
    dev_bus_usb_root: str = "/dev/bus/usb",
    sys_usb_root: str = "/sys/bus/usb/devices",
) -> Dict[str, Any]:
    """Read-only enumeration of USB Wi-Fi monitor adapters via ``/dev/bus/usb`` and optional ``/sys``."""
    dev_root = Path(dev_bus_usb_root)
    sys_root = Path(sys_usb_root)
    devices_by_key: Dict[Tuple[Optional[int], Optional[int], str], Dict[str, Any]] = {}
    total_usb_nodes = 0
    errors: List[str] = []

    # 1. Direct /dev/bus/usb descriptor scan (works even when /sys is omitted in chroot)
    if dev_root.is_dir():
        try:
            bus_dirs = sorted(p for p in dev_root.iterdir() if p.is_dir() and p.name.isdigit())
        except OSError as exc:
            errors.append(f"list {dev_root}: {exc}")
            bus_dirs = []
        for bus_dir in bus_dirs:
            bus_num = int(bus_dir.name)
            try:
                entries = sorted(p for p in bus_dir.iterdir() if p.name.isdigit())
            except OSError as exc:
                errors.append(f"list {bus_dir}: {exc}")
                continue
            for dev_path in entries:
                dev_num = int(dev_path.name)
                total_usb_nodes += 1
                try:
                    st = os.stat(dev_path)
                    readable = os.access(dev_path, os.R_OK)
                    writable = os.access(dev_path, os.W_OK)
                    mode_str = oct(stat.S_IMODE(st.st_mode))
                except OSError as exc:
                    errors.append(f"stat {dev_path}: {exc}")
                    continue
                if not readable:
                    continue
                try:
                    with open(dev_path, "rb") as fh:
                        raw = fh.read(USB_DESC_SIZE)
                except OSError as exc:
                    errors.append(f"read {dev_path}: {exc}")
                    continue
                desc = parse_usb_device_descriptor(raw)
                if not desc:
                    continue
                pair = (desc["vid"], desc["pid"])
                if pair not in KNOWN_USB_WIFI_ADAPTERS:
                    continue
                chipset, driver, is_ar9271 = KNOWN_USB_WIFI_ADAPTERS[pair]
                vid_pid = f"{pair[0]}:{pair[1]}"
                key = (bus_num, dev_num, vid_pid)
                devices_by_key[key] = {
                    "vid": pair[0],
                    "pid": pair[1],
                    "vid_pid": vid_pid,
                    "bus": bus_num,
                    "dev": dev_num,
                    "devnode": str(dev_path),
                    "readable": readable,
                    "writable": writable,
                    "mode": mode_str,
                    "chipset": chipset,
                    "expected_driver": driver,
                    "is_ar9271": is_ar9271,
                    "source": "dev_bus_usb",
                }
    else:
        errors.append(f"{dev_root} does not exist")

    # 2. Optional /sys/bus/usb/devices enrichment (skipped cleanly if /sys is absent)
    sysfs_visible = False
    if sys_root.is_dir():
        id_files = sorted(glob.glob(str(sys_root / "*" / "idVendor")))
        sysfs_visible = len(id_files) > 0
        for vpath in id_files:
            ddir = Path(vpath).parent
            vid = (_read_text_opt(ddir / "idVendor") or "").lower().zfill(4)
            pid = (_read_text_opt(ddir / "idProduct") or "").lower().zfill(4)
            pair = (vid, pid)
            if pair not in KNOWN_USB_WIFI_ADAPTERS:
                continue
            bus_raw = _read_text_opt(ddir / "busnum")
            dev_raw = _read_text_opt(ddir / "devnum")
            bus_num = int(bus_raw) if bus_raw and bus_raw.isdigit() else None
            dev_num = int(dev_raw) if dev_raw and dev_raw.isdigit() else None
            chipset, driver, is_ar9271 = KNOWN_USB_WIFI_ADAPTERS[pair]
            vid_pid = f"{vid}:{pid}"
            key = (bus_num, dev_num, vid_pid)
            existing = devices_by_key.get(key)
            if existing is None:
                existing = {
                    "vid": vid,
                    "pid": pid,
                    "vid_pid": vid_pid,
                    "bus": bus_num,
                    "dev": dev_num,
                    "devnode": (
                        str(dev_root / f"{bus_num:03d}" / f"{dev_num:03d}")
                        if bus_num is not None and dev_num is not None
                        else None
                    ),
                    "chipset": chipset,
                    "expected_driver": driver,
                    "is_ar9271": is_ar9271,
                    "source": "sysfs",
                }
                devices_by_key[key] = existing
            existing["product"] = _read_text_opt(ddir / "product")
            existing["manufacturer"] = _read_text_opt(ddir / "manufacturer")
            existing["bMaxPower"] = _read_text_opt(ddir / "bMaxPower")

    adapters = sorted(
        devices_by_key.values(),
        key=lambda d: (
            0 if d.get("is_ar9271") else 1,
            d.get("bus") if d.get("bus") is not None else 999,
            d.get("dev") if d.get("dev") is not None else 999,
            d["vid_pid"],
        ),
    )

    return {
        "dev_bus_usb_exists": dev_root.is_dir(),
        "sysfs_usb_visible": sysfs_visible,
        "total_usb_nodes_scanned": total_usb_nodes,
        "adapters": adapters,
        "ar9271_present": any(a.get("is_ar9271") for a in adapters),
        "errors": errors,
    }


def inspect_kernel_module_support(
    proc_modules_path: str = "/proc/modules",
    proc_config_gz_path: str = "/proc/config.gz",
    modules_dirs: Sequence[str] = ("/lib/modules", "/vendor/lib/modules"),
) -> Dict[str, Any]:
    """Read-only audit of ``/proc/modules`` and ``/proc/config.gz`` for ``CONFIG_MODULES=y`` and ``ath9k_htc``."""
    loaded_modules: List[str] = []
    proc_modules_readable = False
    mod_path = Path(proc_modules_path)
    if mod_path.is_file():
        try:
            for line in mod_path.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if parts:
                    loaded_modules.append(parts[0])
            proc_modules_readable = True
        except OSError:
            pass

    config_keys = (
        "CONFIG_MODULES",
        "CONFIG_ATH9K_HTC",
        "CONFIG_MAC80211",
        "CONFIG_CFG80211",
    )
    kernel_config: Dict[str, Optional[str]] = {k: None for k in config_keys}
    config_gz_readable = False
    cfg_path = Path(proc_config_gz_path)
    if cfg_path.is_file():
        try:
            with gzip.open(cfg_path, "rt", encoding="utf-8", errors="replace") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line:
                        continue
                    for key in config_keys:
                        if line.startswith(f"{key}="):
                            kernel_config[key] = line.split("=", 1)[1].strip()
                        elif line == f"# {key} is not set":
                            kernel_config[key] = "n"
            config_gz_readable = True
        except (OSError, EOFError, gzip.BadGzipFile):
            pass

    ko_files: List[str] = []
    for base in modules_dirs:
        base_p = Path(base)
        if base_p.is_dir():
            for match in glob.glob(str(base_p / "**" / "ath9k_htc.ko*"), recursive=True):
                ko_files.append(match)

    ath9k_loaded = "ath9k_htc" in loaded_modules
    ath9k_builtin = kernel_config["CONFIG_ATH9K_HTC"] == "y"
    ath9k_modular = kernel_config["CONFIG_ATH9K_HTC"] == "m"
    config_modules_enabled = kernel_config["CONFIG_MODULES"] == "y"

    return {
        "proc_modules_readable": proc_modules_readable,
        "config_gz_readable": config_gz_readable,
        "config_modules": kernel_config["CONFIG_MODULES"],
        "config_modules_enabled": config_modules_enabled,
        "config_ath9k_htc": kernel_config["CONFIG_ATH9K_HTC"],
        "config_mac80211": kernel_config["CONFIG_MAC80211"],
        "config_cfg80211": kernel_config["CONFIG_CFG80211"],
        "ath9k_htc_loaded": ath9k_loaded,
        "ath9k_htc_builtin": ath9k_builtin,
        "ath9k_htc_modular": ath9k_modular,
        "ath9k_htc_ko_files": sorted(ko_files),
        "ath9k_htc_ready": ath9k_loaded or ath9k_builtin,
        "loaded_wifi_modules": sorted(
            m for m in loaded_modules if any(tok in m for tok in ("ath", "mac80211", "cfg80211", "mt76", "rtl", "wlan"))
        ),
    }


def run_usb_audit(
    dev_bus_usb_root: str = "/dev/bus/usb",
    sys_usb_root: str = "/sys/bus/usb/devices",
    proc_modules_path: str = "/proc/modules",
    proc_config_gz_path: str = "/proc/config.gz",
    modules_dirs: Sequence[str] = ("/lib/modules", "/vendor/lib/modules"),
    out_dir: Optional[Path] = DEFAULT_OUT_DIR,
) -> Dict[str, Any]:
    """Execute a strictly read-only USB monitor adapter + kernel readiness audit."""
    usb_info = enumerate_usb_wifi_adapters(
        dev_bus_usb_root=dev_bus_usb_root,
        sys_usb_root=sys_usb_root,
    )
    kernel_info = inspect_kernel_module_support(
        proc_modules_path=proc_modules_path,
        proc_config_gz_path=proc_config_gz_path,
        modules_dirs=modules_dirs,
    )

    adapters = usb_info["adapters"]
    ar9271_present = usb_info["ar9271_present"]
    ath9k_ready = kernel_info["ath9k_htc_ready"]
    modules_enabled = kernel_info["config_modules_enabled"]

    if ar9271_present and ath9k_ready:
        status = STATE_LIVE_READY
        reason = "AR9271 USB monitor adapter present and ath9k_htc kernel driver is active"
    elif adapters and any(
        a["expected_driver"] in kernel_info["loaded_wifi_modules"] for a in adapters
    ):
        status = STATE_LIVE_READY
        reason = "Monitor-capable USB Wi-Fi adapter present with loaded kernel driver"
    elif adapters and not ath9k_ready:
        status = STATE_STANDBY_NO_KERNEL_DRIVER
        if not modules_enabled and kernel_info["config_gz_readable"]:
            reason = (
                "USB Wi-Fi adapter detected but kernel lacks CONFIG_MODULES=y and built-in ath9k_htc"
            )
        else:
            reason = (
                "USB Wi-Fi adapter detected but ath9k_htc driver is not loaded or built into kernel"
            )
    elif not ath9k_ready and not modules_enabled:
        status = STATE_STANDBY_NO_KERNEL_DRIVER
        reason = (
            "No USB monitor adapter detected and kernel lacks CONFIG_MODULES=y / ath9k_htc support"
        )
    else:
        status = STATE_STANDBY_NO_USB_ADAPTER
        reason = "Kernel driver/module support present, but no USB Wi-Fi monitor adapter is plugged in"

    report: Dict[str, Any] = {
        "schema_version": 1,
        "ts": utc_iso(),
        "read_only": True,
        "wlan0_touched": False,
        "status": status,
        "reason": reason,
        "usb": usb_info,
        "kernel": kernel_info,
    }

    if out_dir is not None:
        out_path = Path(out_dir)
        write_json_atomic(out_path / "latest_usb_audit.json", report)
        write_json_atomic(out_path / "usb_audit.json", report)

    return report


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Read-only USB Wi-Fi monitor adapter (AR9271) & kernel module readiness audit."
    )
    p.add_argument("--dev-bus-usb", default="/dev/bus/usb", help="Path to /dev/bus/usb root.")
    p.add_argument("--sys-usb", default="/sys/bus/usb/devices", help="Path to /sys/bus/usb/devices.")
    p.add_argument("--proc-modules", default="/proc/modules", help="Path to /proc/modules.")
    p.add_argument("--proc-config-gz", default="/proc/config.gz", help="Path to /proc/config.gz.")
    p.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Directory for atomic JSON audit output (default: deck/lab/wifi_monitor_probe/out).",
    )
    p.add_argument("--no-write", action="store_true", help="Do not write JSON output files.")
    p.add_argument("--json", action="store_true", help="Emit structured JSON to stdout.")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_usb_audit(
        dev_bus_usb_root=args.dev_bus_usb,
        sys_usb_root=args.sys_usb,
        proc_modules_path=args.proc_modules,
        proc_config_gz_path=args.proc_config_gz,
        out_dir=None if args.no_write else args.out_dir,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        adapters = report["usb"]["adapters"]
        k = report["kernel"]
        print(f"[WIFI-MON USB AUDIT] status={report['status']} ({report['reason']})")
        print(
            f"  adapters         : {len(adapters)} "
            f"({', '.join(a['vid_pid'] + ' ' + a['chipset'] for a in adapters) or 'none'})"
        )
        print(
            f"  kernel           : CONFIG_MODULES={k['config_modules']} "
            f"CONFIG_ATH9K_HTC={k['config_ath9k_htc']} ath9k_htc_loaded={k['ath9k_htc_loaded']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
