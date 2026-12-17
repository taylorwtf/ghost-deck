#!/usr/bin/env python3
"""
hw_probe.py - Zero-mock runtime hardware capability probe for Ghost Deck.

Probes live kernel/sysfs/devfs hardware capabilities on the TB-X704V
(MSM8953, Android 7.1.1, Ubuntu 22.04 chroot) using Python standard library
only and zero external network calls.

Guardrails:
- ZERO-MOCK: Every reported value comes from a real read or reports
  STANDBY / UNAVAILABLE with an explicit reason string.
- NEVER opens /dev/diag, /dev/kgsl-3d0, /dev/adsprpc-smd, USB device nodes,
  or ALSA device nodes; device nodes are inspected via os.lstat() only.
- NEVER writes to sysfs control nodes (checks os.access W_OK only).
"""

import argparse
import glob
import json
import os
import stat
import subprocess
import sys
import time


PRODUCTION_SYSFS_PATHS = (
    ("battery_dir", "/sys/class/power_supply/battery", False),
    ("battery_capacity", "/sys/class/power_supply/battery/capacity", False),
    ("usb_online", "/sys/class/power_supply/usb/online", False),
    ("zram0_dir", "/sys/block/zram0", False),
    ("thermal_dir", "/sys/class/thermal", False),
    ("cpu0_cur_freq", "/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq", False),
    ("cpu0_governor", "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor", True),
    ("lmk_minfree", "/sys/module/lowmemorykiller/parameters/minfree", False),
    ("backlight_brightness", "/sys/class/leds/lcd-backlight/brightness", True),
    ("backlight_max_brightness", "/sys/class/leds/lcd-backlight/max_brightness", False),
    ("usb_devices_dir", "/sys/bus/usb/devices", False),
    ("sdcard_mmcblk1", "/sys/block/mmcblk1", False),
)


def _join(fs_root, rel_path):
    """Map an absolute Linux path onto fs_root (default '/')."""
    clean = rel_path.lstrip("/")
    if fs_root == "/":
        return "/" + clean
    return os.path.join(fs_root, clean)


def _read_text(path, max_bytes=65536):
    """Read a text file if present and readable; return (text, error_reason)."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read(max_bytes).strip(), None
    except FileNotFoundError:
        return None, f"{path} not found"
    except PermissionError:
        return None, f"{path} permission denied"
    except OSError as exc:
        return None, f"{path} read error: {exc.strerror or exc}"


def _stat_node(path, expect_char=False):
    """Inspect a path using lstat() ONLY (never opens device nodes)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {"exists": False, "status": "UNAVAILABLE", "reason": f"{path} not present"}
    except PermissionError:
        return {"exists": False, "status": "UNAVAILABLE", "reason": f"{path} stat permission denied"}
    except OSError as exc:
        return {"exists": False, "status": "UNAVAILABLE", "reason": f"{path} stat error: {exc.strerror or exc}"}

    is_chr = stat.S_ISCHR(st.st_mode)
    is_dir = stat.S_ISDIR(st.st_mode)
    is_lnk = stat.S_ISLNK(st.st_mode)
    info = {
        "exists": True,
        "is_char_device": is_chr,
        "is_dir": is_dir,
        "is_symlink": is_lnk,
        "mode": oct(stat.S_IMODE(st.st_mode)),
        "uid": st.st_uid,
        "gid": st.st_gid,
    }
    if expect_char and not is_chr:
        info["status"] = "DEGRADED"
        info["reason"] = f"{path} exists but is not a character device"
    else:
        info["status"] = "LIVE"
        info["reason"] = None
    return info


def probe_soc(fs_root="/"):
    """Probe SoC identity from /proc/cpuinfo, /sys/devices/soc0, and device-tree."""
    cpuinfo_path = _join(fs_root, "/proc/cpuinfo")
    cpuinfo_txt, cpuinfo_err = _read_text(cpuinfo_path)

    hardware = None
    model_name = None
    processors = 0
    if cpuinfo_txt:
        for line in cpuinfo_txt.splitlines():
            if ":" not in line:
                continue
            key, val = [part.strip() for part in line.split(":", 1)]
            low = key.lower()
            if low == "processor":
                processors += 1
            elif low == "hardware" and not hardware:
                hardware = val
            elif low == "model name" and not model_name:
                model_name = val

    soc_id, _ = _read_text(_join(fs_root, "/sys/devices/soc0/soc_id"))
    soc_machine, _ = _read_text(_join(fs_root, "/sys/devices/soc0/machine"))
    soc_family, _ = _read_text(_join(fs_root, "/sys/devices/soc0/family"))
    dt_model, _ = _read_text(_join(fs_root, "/proc/device-tree/model"))
    if dt_model:
        dt_model = dt_model.replace("\x00", "").strip()

    fields = {
        "hardware": hardware,
        "model_name": model_name,
        "processors": processors if processors > 0 else None,
        "soc_id": soc_id,
        "soc_machine": soc_machine,
        "soc_family": soc_family,
        "device_tree_model": dt_model,
    }
    has_data = any(v is not None for v in fields.values())
    if not has_data:
        return {
            "status": "UNAVAILABLE",
            "reason": cpuinfo_err or "no SoC metadata readable from /proc/cpuinfo or /sys/devices/soc0",
            **fields,
        }
    return {
        "status": "LIVE",
        "reason": None,
        **fields,
    }


def probe_kernel(fs_root="/"):
    """Probe kernel version, ABI, and /proc/config.gz availability."""
    version_path = _join(fs_root, "/proc/version")
    proc_version, proc_err = _read_text(version_path)
    config_gz = _stat_node(_join(fs_root, "/proc/config.gz"))

    uname_info = None
    if fs_root == "/":
        u = os.uname()
        uname_info = {
            "sysname": u.sysname,
            "release": u.release,
            "version": u.version,
            "machine": u.machine,
        }

    if not proc_version and not uname_info:
        return {
            "status": "UNAVAILABLE",
            "reason": proc_err or "/proc/version not readable",
            "proc_version": None,
            "uname": None,
            "config_gz_present": config_gz["exists"],
        }

    return {
        "status": "LIVE",
        "reason": None,
        "proc_version": proc_version,
        "uname": uname_info,
        "config_gz_present": config_gz["exists"],
    }


def _parse_build_prop(text):
    props = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        props[k.strip()] = v.strip()
    return props


def probe_android(fs_root="/"):
    """Probe Android version and device identity from build.prop or read-only getprop."""
    wanted = (
        "ro.build.version.release",
        "ro.build.version.sdk",
        "ro.product.model",
        "ro.product.device",
        "ro.board.platform",
        "ro.hardware",
    )
    props = {}
    sources = []

    for rel in ("/system/build.prop", "/vendor/build.prop"):
        txt, _ = _read_text(_join(fs_root, rel), max_bytes=262144)
        if txt:
            parsed = _parse_build_prop(txt)
            sources.append(rel)
            for key in wanted:
                if key in parsed and key not in props:
                    props[key] = parsed[key]

    if fs_root == "/" and not props:
        for key in wanted:
            try:
                res = subprocess.run(
                    ["getprop", key],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                )
                val = res.stdout.strip()
                if res.returncode == 0 and val:
                    props[key] = val
            except (FileNotFoundError, OSError, subprocess.SubprocessError):
                break
        if props:
            sources.append("getprop")

    if not props:
        return {
            "status": "UNAVAILABLE",
            "reason": "/system/build.prop not found and getprop unavailable",
            "release": None,
            "sdk": None,
            "model": None,
            "device": None,
            "board_platform": None,
            "sources": [],
        }

    return {
        "status": "LIVE",
        "reason": None,
        "release": props.get("ro.build.version.release"),
        "sdk": props.get("ro.build.version.sdk"),
        "model": props.get("ro.product.model"),
        "device": props.get("ro.product.device"),
        "board_platform": props.get("ro.board.platform") or props.get("ro.hardware"),
        "sources": sources,
    }


def probe_sysfs(fs_root="/"):
    """Check /sys mount health and the 13 production sysfs paths."""
    sys_dir = _join(fs_root, "/sys")
    sys_stat = _stat_node(sys_dir)
    mounts_txt, mounts_err = _read_text(_join(fs_root, "/proc/mounts"), max_bytes=262144)

    mounted = False
    mount_fstype = None
    mount_options = []
    mount_rw = None

    if mounts_txt:
        for line in mounts_txt.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            mnt_point = parts[1]
            fstype = parts[2]
            opts = parts[3].split(",")
            if mnt_point == "/sys":
                mounted = True
                mount_fstype = fstype
                mount_options = opts
                if "ro" in opts:
                    mount_rw = False
                elif "rw" in opts:
                    mount_rw = True
                break

    paths_report = {}
    live_count = 0
    for name, rel_path, needs_write in PRODUCTION_SYSFS_PATHS:
        full_path = _join(fs_root, rel_path)
        st_info = _stat_node(full_path)
        if not st_info["exists"]:
            paths_report[name] = {
                "path": rel_path,
                "status": "STANDBY" if name == "sdcard_mmcblk1" else "UNAVAILABLE",
                "reason": "SD card not inserted" if name == "sdcard_mmcblk1" else st_info["reason"],
                "writable": None if not needs_write else False,
            }
            continue

        writable = os.access(full_path, os.W_OK) if needs_write else None
        entry = {
            "path": rel_path,
            "status": "LIVE",
            "reason": None,
            "writable": writable,
        }
        if not st_info["is_dir"]:
            val, err = _read_text(full_path, max_bytes=256)
            if err:
                entry["status"] = "UNAVAILABLE"
                entry["reason"] = err
            else:
                entry["sample"] = val
                live_count += 1
        else:
            live_count += 1
        paths_report[name] = entry

    if not sys_stat["exists"] or sys_stat.get("is_symlink") or not sys_stat.get("is_dir"):
        status = "UNAVAILABLE"
        reason = sys_stat.get("reason") or "/sys is not a valid directory"
    elif not mounted:
        status = "UNAVAILABLE"
        reason = mounts_err or "/sys is not mounted in /proc/mounts"
    elif mount_rw is False:
        status = "DEGRADED"
        reason = "/sys is mounted read-only (scaling_governor and backlight writes will fail)"
    elif live_count == 0:
        status = "DEGRADED"
        reason = "/sys is mounted but zero production telemetry paths resolved"
    else:
        status = "LIVE"
        reason = None

    return {
        "status": status,
        "reason": reason,
        "mounted": mounted,
        "fstype": mount_fstype,
        "rw": mount_rw,
        "mount_options": mount_options,
        "is_symlink": bool(sys_stat.get("is_symlink")),
        "paths_live": live_count,
        "paths_total": len(PRODUCTION_SYSFS_PATHS),
        "paths": paths_report,
    }


def probe_diag(fs_root="/"):
    """Inspect /dev/diag via read-only lstat() ONLY (never opens the device)."""
    diag_path = _join(fs_root, "/dev/diag")
    info = _stat_node(diag_path, expect_char=False)
    info["path"] = "/dev/diag"
    info["opened"] = False
    if info["status"] == "LIVE":
        info["note"] = "stat-only; not opened to preserve sole lte_watch.py ownership"
    return info


def probe_usb(fs_root="/"):
    """Inspect /dev/bus/usb and /sys/bus/usb/devices (read-only stat/sysfs)."""
    dev_usb_path = _join(fs_root, "/dev/bus/usb")
    dev_usb_stat = _stat_node(dev_usb_path)
    bus_nodes = []
    if dev_usb_stat["exists"] and dev_usb_stat["is_dir"]:
        for bus_entry in sorted(glob.glob(os.path.join(dev_usb_path, "*", "*"))):
            rel = os.path.relpath(bus_entry, dev_usb_path)
            bus_nodes.append(rel)

    sys_usb_devices = []
    sys_usb_glob = os.path.join(_join(fs_root, "/sys/bus/usb/devices"), "*", "idVendor")
    for vendor_file in sorted(glob.glob(sys_usb_glob)):
        dev_dir = os.path.dirname(vendor_file)
        vid, _ = _read_text(vendor_file, max_bytes=32)
        pid, _ = _read_text(os.path.join(dev_dir, "idProduct"), max_bytes=32)
        prod, _ = _read_text(os.path.join(dev_dir, "product"), max_bytes=128)
        if vid:
            sys_usb_devices.append({
                "node": os.path.basename(dev_dir),
                "vid": vid,
                "pid": pid,
                "product": prod,
            })

    if not dev_usb_stat["exists"] and not sys_usb_devices:
        return {
            "status": "UNAVAILABLE",
            "reason": "/dev/bus/usb not present and no /sys/bus/usb/devices entries readable",
            "dev_bus_usb_present": False,
            "bus_nodes": [],
            "sysfs_devices": [],
        }

    if not bus_nodes and not sys_usb_devices:
        return {
            "status": "STANDBY",
            "reason": "/dev/bus/usb present but zero USB devices enumerated",
            "dev_bus_usb_present": True,
            "bus_nodes": [],
            "sysfs_devices": [],
        }

    return {
        "status": "LIVE",
        "reason": None,
        "dev_bus_usb_present": dev_usb_stat["exists"],
        "bus_nodes": bus_nodes,
        "sysfs_devices": sys_usb_devices,
    }


def probe_alsa(fs_root="/"):
    """Inspect ALSA PCM devices from /proc/asound and /dev/snd (read-only)."""
    cards_txt, _ = _read_text(_join(fs_root, "/proc/asound/cards"))
    pcm_txt, _ = _read_text(_join(fs_root, "/proc/asound/pcm"))
    snd_dir = _join(fs_root, "/dev/snd")
    snd_nodes = []
    if os.path.isdir(snd_dir) and not os.path.islink(snd_dir):
        try:
            snd_nodes = sorted(os.listdir(snd_dir))
        except OSError:
            snd_nodes = []

    pcm_lines = [line.strip() for line in (pcm_txt or "").splitlines() if line.strip()]
    card_lines = [line.strip() for line in (cards_txt or "").splitlines() if line.strip()]

    if not pcm_lines and not card_lines and not snd_nodes:
        return {
            "status": "UNAVAILABLE",
            "reason": "/proc/asound and /dev/snd not present or empty",
            "cards": [],
            "pcm": [],
            "dev_snd": [],
        }

    if not pcm_lines:
        return {
            "status": "STANDBY",
            "reason": "ALSA subsystem present but zero PCM devices reported in /proc/asound/pcm",
            "cards": card_lines,
            "pcm": [],
            "dev_snd": snd_nodes,
        }

    return {
        "status": "LIVE",
        "reason": None,
        "cards": card_lines,
        "pcm": pcm_lines,
        "dev_snd": snd_nodes,
    }


def probe_sensors(fs_root="/"):
    """Inspect Linux input event nodes and IIO sensor devices (read-only)."""
    input_devices = []
    for event_dir in sorted(glob.glob(os.path.join(_join(fs_root, "/sys/class/input"), "event*"))):
        ev_name = os.path.basename(event_dir)
        dev_name, _ = _read_text(os.path.join(event_dir, "device", "name"), max_bytes=128)
        input_devices.append({"event": ev_name, "name": dev_name})

    dev_input_events = sorted(
        os.path.basename(p)
        for p in glob.glob(os.path.join(_join(fs_root, "/dev/input"), "event*"))
    )

    iio_devices = []
    for iio_dir in sorted(glob.glob(os.path.join(_join(fs_root, "/sys/bus/iio/devices"), "iio:device*"))):
        iio_name, _ = _read_text(os.path.join(iio_dir, "name"), max_bytes=128)
        iio_devices.append({"device": os.path.basename(iio_dir), "name": iio_name})

    if not input_devices and not dev_input_events and not iio_devices:
        return {
            "status": "UNAVAILABLE",
            "reason": "no /dev/input/event*, /sys/class/input/event*, or /sys/bus/iio/devices found",
            "input_devices": [],
            "dev_input_events": [],
            "iio_devices": [],
        }

    return {
        "status": "LIVE",
        "reason": None,
        "input_devices": input_devices,
        "dev_input_events": dev_input_events,
        "iio_devices": iio_devices,
    }


def probe_gpu_dsp(fs_root="/"):
    """Inspect Qualcomm Adreno KGSL GPU and Hexagon ADSP nodes via lstat() only."""
    kgsl = _stat_node(_join(fs_root, "/dev/kgsl-3d0"), expect_char=False)
    kgsl["path"] = "/dev/kgsl-3d0"
    kgsl["opened"] = False

    adsp = _stat_node(_join(fs_root, "/dev/adsprpc-smd"), expect_char=False)
    adsp["path"] = "/dev/adsprpc-smd"
    adsp["opened"] = False

    if kgsl["exists"] and adsp["exists"]:
        status = "LIVE"
        reason = None
    elif kgsl["exists"] or adsp["exists"]:
        missing = "/dev/adsprpc-smd" if not adsp["exists"] else "/dev/kgsl-3d0"
        status = "STANDBY"
        reason = f"partial accelerator availability ({missing} not present)"
    else:
        status = "UNAVAILABLE"
        reason = "neither /dev/kgsl-3d0 nor /dev/adsprpc-smd present"

    return {
        "status": status,
        "reason": reason,
        "gpu_kgsl": kgsl,
        "dsp_adsprpc": adsp,
    }


def probe_hardware(fs_root="/"):
    """Run all hardware probes and return a zero-mock capability report dict."""
    fs_root = os.path.abspath(fs_root) if fs_root != "/" else "/"
    return {
        "schema": "ghost-deck.lab.hw_probe.v1",
        "ts": round(time.time(), 3),
        "utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "fs_root": fs_root,
        "zero_mock": True,
        "soc": probe_soc(fs_root),
        "kernel": probe_kernel(fs_root),
        "android": probe_android(fs_root),
        "sysfs": probe_sysfs(fs_root),
        "diag": probe_diag(fs_root),
        "usb": probe_usb(fs_root),
        "alsa": probe_alsa(fs_root),
        "sensors": probe_sensors(fs_root),
        "gpu_dsp": probe_gpu_dsp(fs_root),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Zero-mock runtime hardware capability probe for Ghost Deck lab spikes."
    )
    parser.add_argument(
        "--root",
        default="/",
        help="Filesystem root to probe (default: '/'; override for offline testing).",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Optional output path for JSON report (recommended: deck/lab/state/hw_probe.json).",
    )
    args = parser.parse_args(argv)

    report = probe_hardware(fs_root=args.root)
    payload = json.dumps(report, indent=2, sort_keys=True) + "\n"

    if args.out:
        out_dir = os.path.dirname(os.path.abspath(args.out))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload)

    sys.stdout.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
