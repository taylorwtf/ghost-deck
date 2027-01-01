#!/usr/bin/env python3
"""Stage A read-only hardware capability probe for TB-X704V optical sensing.

Runs without ``DECK_LAB_OPTICAL_PROBE=1`` and never touches production daemons.
Inspects:
- ``/dev/video*`` (existence, permissions, read-only open test, ``VIDIOC_QUERYCAP``)
- ``/dev/media*`` (existence, permissions, read-only open test)
- ``/sys/class/video4linux/*`` (name, index, dev, driver)
- ``dumpsys media.camera`` (Android camera service presence, camera count, active clients)
- ``/sys/class/leds/*`` (LED names, brightness, max_brightness, trigger, flash/torch detection)
- ``/proc`` (read-only detection of ``mm-qcamera-daemon`` / ``cameraserver``)

Classifies camera ownership and explicitly marks TB-X704V direct chroot V4L2
and Qualcomm ``msm_camera`` / ``mm-qcamera-daemon`` lock assumptions as
unverified until executed on the live tablet.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import glob
import json
import os
import re
import stat
import struct
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

if __package__ in (None, ""):
    sys.path.insert(
        0,
        os.path.dirname(
            os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            )
        ),
    )

try:
    from deck.brand import (
        add_banner_args,
        print_banner as print_brand_banner,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _deck_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    if _deck_dir not in sys.path:
        sys.path.insert(0, _deck_dir)
    from brand import (  # type: ignore
        add_banner_args,
        print_banner as print_brand_banner,
    )

from deck.lab.optical_probe import (
    DEFAULT_CAPABILITY_REPORT,
    OWNERSHIP_ANDROID_DAEMON_LOCKED,
    OWNERSHIP_DIRECT_V4L2,
    OWNERSHIP_NO_CAMERA_NODES,
    OWNERSHIP_PERMISSION_DENIED,
    OWNERSHIP_UNVERIFIED_OFF_DEVICE,
    REASON_DAEMON_LOCKED,
    REASON_NO_BACKEND,
    REASON_NO_CAMERA_NODES,
    REASON_PERMISSION_DENIED,
    STATUS_READY,
    STATUS_STANDBY,
    UNVERIFIED_ON_DEVICE_ASSUMPTIONS,
    atomic_write_json,
)
from deck.lab.terminal_layout import (
    TIER_NARROW,
    render_banner,
    render_kv_section,
    resolve_terminal_width,
    select_layout_tier,
    wrap_text,
)

# Linux V4L2 VIDIOC_QUERYCAP (_IOR('V', 0, struct v4l2_capability))
# struct v4l2_capability is 104 bytes on both 32-bit and 64-bit Linux.
VIDIOC_QUERYCAP = 0x80685600
V4L2_CAP_VIDEO_CAPTURE = 0x00000001
V4L2_CAP_VIDEO_CAPTURE_MPLANE = 0x00001000
V4L2_CAP_READWRITE = 0x01000000
V4L2_CAP_STREAMING = 0x04000000
V4L2_CAP_DEVICE_CAPS = 0x80000000

_CAMERA_DAEMON_NAMES = ("mm-qcamera-daemon", "cameraserver", "android.hardware.camera.provider")
_FLASH_LED_KEYWORDS = ("flash", "torch", "camera", "led_flash", "led_torch")


def _read_text_file(path: str, max_bytes: int = 1024) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read(max_bytes).strip()
    except OSError:
        return None


def _parse_v4l2_capability(buf: bytes) -> Optional[Dict[str, Any]]:
    if len(buf) < 104:
        return None
    driver_b, card_b, bus_b, version, caps, dev_caps = struct.unpack(
        "<16s32s32sIII", buf[:92]
    )
    effective_caps = dev_caps if (caps & V4L2_CAP_DEVICE_CAPS) else caps
    supports_single_plane_capture = bool(effective_caps & V4L2_CAP_VIDEO_CAPTURE)
    supports_mplane_capture = bool(effective_caps & V4L2_CAP_VIDEO_CAPTURE_MPLANE)
    return {
        "driver": driver_b.split(b"\x00", 1)[0].decode("utf-8", "replace"),
        "card": card_b.split(b"\x00", 1)[0].decode("utf-8", "replace"),
        "bus_info": bus_b.split(b"\x00", 1)[0].decode("utf-8", "replace"),
        "version": (
            f"{(version >> 16) & 0xFF}.{(version >> 8) & 0xFF}.{version & 0xFF}"
        ),
        "capabilities_hex": hex(caps),
        "device_caps_hex": hex(effective_caps),
        "supports_single_plane_capture": supports_single_plane_capture,
        "supports_mplane_capture": supports_mplane_capture,
        "supports_video_capture": (
            supports_single_plane_capture or supports_mplane_capture
        ),
        "supports_readwrite": bool(effective_caps & V4L2_CAP_READWRITE),
        "supports_streaming": bool(effective_caps & V4L2_CAP_STREAMING),
    }


def _query_v4l2_caps(fd: int) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    buf = bytearray(104)
    try:
        fcntl.ioctl(fd, VIDIOC_QUERYCAP, buf, True)
    except OSError as exc:
        err_name = errno.errorcode.get(exc.errno or 0, str(exc.errno))
        return None, f"ioctl_error:{err_name}"
    parsed = _parse_v4l2_capability(bytes(buf))
    if parsed is None:
        return None, "ioctl_parse_failed"
    return parsed, None


def inspect_dev_nodes(
    dev_root: str,
    pattern: str,
    *,
    query_v4l2: bool = False,
) -> List[Dict[str, Any]]:
    """Inspect ``/dev/video*`` or ``/dev/media*`` character nodes read-only."""
    paths = sorted(glob.glob(os.path.join(dev_root, pattern)))
    results: List[Dict[str, Any]] = []
    for path in paths:
        entry: Dict[str, Any] = {
            "path": path,
            "name": os.path.basename(path),
            "exists": True,
            "is_char_device": False,
            "mode_octal": None,
            "uid": None,
            "gid": None,
            "open_ok": False,
            "open_error": None,
            "v4l2_caps": None,
            "v4l2_error": None,
        }
        try:
            st = os.stat(path)
            entry["is_char_device"] = stat.S_ISCHR(st.st_mode)
            entry["mode_octal"] = oct(stat.S_IMODE(st.st_mode))
            entry["uid"] = st.st_uid
            entry["gid"] = st.st_gid
        except OSError as exc:
            err_name = errno.errorcode.get(exc.errno or 0, str(exc.errno))
            entry["open_error"] = f"stat_error:{err_name}"
            results.append(entry)
            continue

        fd = None
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            entry["open_ok"] = True
            if query_v4l2:
                caps, cap_err = _query_v4l2_caps(fd)
                entry["v4l2_caps"] = caps
                entry["v4l2_error"] = cap_err
        except OSError as exc:
            err_name = errno.errorcode.get(exc.errno or 0, str(exc.errno))
            entry["open_error"] = err_name
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        results.append(entry)
    return results


def inspect_sysfs_video4linux(sys_root: str) -> List[Dict[str, Any]]:
    """Inspect ``/sys/class/video4linux/*`` metadata."""
    base = os.path.join(sys_root, "class", "video4linux")
    if not os.path.isdir(base):
        return []
    entries: List[Dict[str, Any]] = []
    for name in sorted(os.listdir(base)):
        node_dir = os.path.join(base, name)
        if not os.path.isdir(node_dir):
            continue
        driver = None
        driver_link = os.path.join(node_dir, "device", "driver")
        if os.path.islink(driver_link):
            try:
                driver = os.path.basename(os.readlink(driver_link))
            except OSError:
                driver = None
        entries.append(
            {
                "node": name,
                "path": node_dir,
                "name": _read_text_file(os.path.join(node_dir, "name")),
                "index": _read_text_file(os.path.join(node_dir, "index")),
                "dev": _read_text_file(os.path.join(node_dir, "dev")),
                "driver": driver,
            }
        )
    return entries


def inspect_sysfs_leds(sys_root: str) -> List[Dict[str, Any]]:
    """Inspect ``/sys/class/leds/*`` for flash/torch and indicator LEDs."""
    base = os.path.join(sys_root, "class", "leds")
    if not os.path.isdir(base):
        return []
    entries: List[Dict[str, Any]] = []
    for name in sorted(os.listdir(base)):
        led_dir = os.path.join(base, name)
        if not os.path.isdir(led_dir):
            continue
        lower = name.lower()
        is_flash = any(kw in lower for kw in _FLASH_LED_KEYWORDS)
        entries.append(
            {
                "name": name,
                "path": led_dir,
                "brightness": _read_text_file(os.path.join(led_dir, "brightness")),
                "max_brightness": _read_text_file(
                    os.path.join(led_dir, "max_brightness")
                ),
                "trigger": _read_text_file(os.path.join(led_dir, "trigger")),
                "is_camera_flash_candidate": is_flash,
            }
        )
    return entries


def inspect_camera_daemons(proc_root: str) -> List[Dict[str, Any]]:
    """Read-only scan of ``/proc`` for Android/Qualcomm camera daemons."""
    found: List[Dict[str, Any]] = []
    if not os.path.isdir(proc_root):
        return found
    for entry in sorted(os.listdir(proc_root)):
        if not entry.isdigit():
            continue
        pid = int(entry)
        comm = _read_text_file(os.path.join(proc_root, entry, "comm"), 256) or ""
        cmdline_raw = (
            _read_text_file(os.path.join(proc_root, entry, "cmdline"), 512) or ""
        )
        cmdline = cmdline_raw.replace("\x00", " ").strip()
        haystack = f"{comm} {cmdline}".lower()
        for target in _CAMERA_DAEMON_NAMES:
            if target in haystack:
                found.append(
                    {
                        "pid": pid,
                        "comm": comm,
                        "cmdline": cmdline[:200],
                        "matched": target,
                    }
                )
                break
    return found


def parse_dumpsys_media_camera(output: str) -> Dict[str, Any]:
    """Parse key capability and lock indicators from ``dumpsys media.camera``."""
    text = output or ""
    num_match = re.search(
        r"Number of camera devices:\s*(\d+)", text, flags=re.IGNORECASE
    )
    camera_count = int(num_match.group(1)) if num_match else None

    active_clients: List[str] = []
    for line in text.splitlines():
        s = line.strip()
        if re.search(r"Client\s+for\s+camera|Device\s+\d+\s+is\s+open", s, re.IGNORECASE):
            active_clients.append(s[:160])

    has_msm_camera = bool(
        re.search(r"msm_camera|mm-qcamera|qcamera|camx", text, re.IGNORECASE)
    )
    has_camera_service = bool(
        camera_count is not None
        or re.search(r"Camera\s+service|Camera\s+module|Number of camera", text, re.IGNORECASE)
    )
    return {
        "camera_device_count": camera_count,
        "active_clients": active_clients,
        "has_active_clients": bool(active_clients),
        "mentions_qualcomm_camera": has_msm_camera,
        "service_detected": has_camera_service,
        "raw_excerpt": text[:600],
    }


def run_dumpsys_media_camera(
    runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
    timeout_s: float = 5.0,
) -> Dict[str, Any]:
    """Run ``dumpsys media.camera`` safely with timeout and missing-binary handling."""
    cmd = ["dumpsys", "media.camera"]
    if runner is not None:
        try:
            rc, stdout, stderr = runner(cmd)
        except Exception as exc:
            return {
                "available": False,
                "returncode": None,
                "error": f"runner_error:{exc}",
                "parsed": parse_dumpsys_media_camera(""),
            }
    else:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
            rc, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
        except FileNotFoundError:
            return {
                "available": False,
                "returncode": None,
                "error": "dumpsys_not_found",
                "parsed": parse_dumpsys_media_camera(""),
            }
        except subprocess.TimeoutExpired:
            return {
                "available": False,
                "returncode": None,
                "error": "dumpsys_timeout",
                "parsed": parse_dumpsys_media_camera(""),
            }
        except OSError as exc:
            return {
                "available": False,
                "returncode": None,
                "error": f"dumpsys_os_error:{exc}",
                "parsed": parse_dumpsys_media_camera(""),
            }

    if rc != 0:
        return {
            "available": False,
            "returncode": rc,
            "error": (stderr or f"exit_code_{rc}").strip()[:200],
            "parsed": parse_dumpsys_media_camera(stdout),
        }

    return {
        "available": True,
        "returncode": 0,
        "error": None,
        "parsed": parse_dumpsys_media_camera(stdout),
    }


def classify_camera_ownership(
    video_nodes: List[Dict[str, Any]],
    sysfs_v4l2: List[Dict[str, Any]],
    dumpsys_info: Dict[str, Any],
    daemons: List[Dict[str, Any]],
    *,
    is_tb_x704v_host: bool = False,
) -> Dict[str, Any]:
    """Classify camera ownership and recommend a Stage B capture backend."""
    readable_capture_nodes = [
        n
        for n in video_nodes
        if n.get("open_ok")
        and isinstance(n.get("v4l2_caps"), dict)
        and n["v4l2_caps"].get("supports_single_plane_capture")
        and n["v4l2_caps"].get("supports_readwrite")
    ]
    busy_nodes = [n for n in video_nodes if n.get("open_error") == "EBUSY"]
    denied_nodes = [
        n for n in video_nodes if n.get("open_error") in ("EACCES", "EPERM")
    ]
    msm_v4l2_nodes = [
        s
        for s in sysfs_v4l2
        if "msm" in ((s.get("name") or "") + " " + (s.get("driver") or "")).lower()
    ]
    parsed_dumpsys = dumpsys_info.get("parsed") or {}
    android_camera_active = bool(
        daemons
        or parsed_dumpsys.get("service_detected")
        or parsed_dumpsys.get("has_active_clients")
        or parsed_dumpsys.get("mentions_qualcomm_camera")
    )

    if readable_capture_nodes and not (busy_nodes and android_camera_active):
        return {
            "status": STATUS_READY,
            "reason": "OK_DIRECT_V4L2",
            "ownership_class": OWNERSHIP_DIRECT_V4L2,
            "recommended_backend": "v4l2",
            "readable_capture_nodes": [n["path"] for n in readable_capture_nodes],
            "msm_camera_detected": bool(msm_v4l2_nodes or parsed_dumpsys.get("mentions_qualcomm_camera")),
            "qcamera_daemon_detected": bool(daemons),
            "on_device_verified": bool(is_tb_x704v_host),
        }

    if android_camera_active and (busy_nodes or denied_nodes or msm_v4l2_nodes or parsed_dumpsys.get("camera_device_count")):
        return {
            "status": STATUS_STANDBY,
            "reason": REASON_DAEMON_LOCKED,
            "ownership_class": OWNERSHIP_ANDROID_DAEMON_LOCKED,
            "recommended_backend": "camera2_bridge",
            "readable_capture_nodes": [n["path"] for n in readable_capture_nodes],
            "msm_camera_detected": bool(msm_v4l2_nodes or parsed_dumpsys.get("mentions_qualcomm_camera")),
            "qcamera_daemon_detected": bool(daemons),
            "on_device_verified": bool(is_tb_x704v_host),
        }

    if denied_nodes:
        return {
            "status": STATUS_STANDBY,
            "reason": REASON_PERMISSION_DENIED,
            "ownership_class": OWNERSHIP_PERMISSION_DENIED,
            "recommended_backend": "camera2_bridge" if android_camera_active else "none",
            "readable_capture_nodes": [],
            "msm_camera_detected": bool(msm_v4l2_nodes),
            "qcamera_daemon_detected": bool(daemons),
            "on_device_verified": bool(is_tb_x704v_host),
        }

    if not video_nodes and not sysfs_v4l2:
        return {
            "status": STATUS_STANDBY,
            "reason": REASON_NO_CAMERA_NODES,
            "ownership_class": OWNERSHIP_NO_CAMERA_NODES,
            "recommended_backend": "camera2_bridge" if android_camera_active else "none",
            "readable_capture_nodes": [],
            "msm_camera_detected": False,
            "qcamera_daemon_detected": bool(daemons),
            "on_device_verified": bool(is_tb_x704v_host),
        }

    return {
        "status": STATUS_STANDBY,
        "reason": REASON_NO_BACKEND,
        "ownership_class": (
            OWNERSHIP_ANDROID_DAEMON_LOCKED
            if android_camera_active
            else OWNERSHIP_UNVERIFIED_OFF_DEVICE
        ),
        "recommended_backend": "camera2_bridge" if android_camera_active else "none",
        "readable_capture_nodes": [n["path"] for n in readable_capture_nodes],
        "msm_camera_detected": bool(msm_v4l2_nodes or parsed_dumpsys.get("mentions_qualcomm_camera")),
        "qcamera_daemon_detected": bool(daemons),
        "on_device_verified": bool(is_tb_x704v_host),
    }


def _detect_tb_x704v_host(proc_root: str) -> bool:
    """Best-effort read-only check for live TB-X704V MSM8953 hardware."""
    cpuinfo = _read_text_file(os.path.join(proc_root, "cpuinfo"), 4096) or ""
    version = _read_text_file(os.path.join(proc_root, "version"), 512) or ""
    combined = (cpuinfo + "\n" + version).lower()
    return "msm8953" in combined or "tb-x704" in combined or "x704v" in combined


def run_stage_a_probe(
    *,
    dev_root: str = "/dev",
    sys_root: str = "/sys",
    proc_root: str = "/proc",
    dumpsys_runner: Optional[Callable[[List[str]], Tuple[int, str, str]]] = None,
) -> Dict[str, Any]:
    """Execute the read-only Stage A hardware capability probe."""
    video_nodes = inspect_dev_nodes(dev_root, "video*", query_v4l2=True)
    media_nodes = inspect_dev_nodes(dev_root, "media*", query_v4l2=False)
    sysfs_v4l2 = inspect_sysfs_video4linux(sys_root)
    sysfs_leds = inspect_sysfs_leds(sys_root)
    daemons = inspect_camera_daemons(proc_root)
    dumpsys_info = run_dumpsys_media_camera(runner=dumpsys_runner)
    is_tb_x704v = _detect_tb_x704v_host(proc_root)

    classification = classify_camera_ownership(
        video_nodes=video_nodes,
        sysfs_v4l2=sysfs_v4l2,
        dumpsys_info=dumpsys_info,
        daemons=daemons,
        is_tb_x704v_host=is_tb_x704v,
    )

    return {
        "stage": "A",
        "ts": round(time.time(), 3),
        "status": classification["status"],
        "reason": classification["reason"],
        "ownership": classification,
        "dev_video": video_nodes,
        "dev_media": media_nodes,
        "sysfs_video4linux": sysfs_v4l2,
        "dumpsys_media_camera": dumpsys_info,
        "sysfs_leds": sysfs_leds,
        "camera_daemons": daemons,
        "unverified_on_device_assumptions": (
            [] if is_tb_x704v else list(UNVERIFIED_ON_DEVICE_ASSUMPTIONS)
        ),
    }


def format_report_table(report: Dict[str, Any], width: Optional[int] = None) -> str:
    w = resolve_terminal_width(width)
    tier = select_layout_tier(w)
    own = report["ownership"]
    flash_candidates = sum(
        1 for led in report["sysfs_leds"] if led["is_camera_flash_candidate"]
    )
    dumpsys_val = (
        "OK"
        if report["dumpsys_media_camera"]["available"]
        else report["dumpsys_media_camera"]["error"]
    )

    lines: List[str] = []
    lines.extend(
        render_banner(
            "Ghost Deck Lab Stage A Optical Capability Probe (Read-Only)",
            width=w,
            compact_title="Stage A Optical Probe",
        )
    )
    kv_items = [
        ("Status", f"{report['status']} ({report['reason']})"),
        ("Ownership Class", own["ownership_class"]),
        ("Recommended Backend", own["recommended_backend"]),
        ("On-Device Verified", own["on_device_verified"]),
        ("/dev/video* nodes", len(report["dev_video"])),
        ("/dev/media* nodes", len(report["dev_media"])),
        ("/sys/class/video4linux", len(report["sysfs_video4linux"])),
        ("dumpsys media.camera", dumpsys_val),
        (
            "/sys/class/leds/*",
            f"{len(report['sysfs_leds'])} (flash candidates: {flash_candidates})",
        ),
        ("Camera daemons", len(report["camera_daemons"])),
    ]
    lines.extend(render_kv_section(kv_items, width=w, label_width=22))

    if report["unverified_on_device_assumptions"]:
        lines.append("")
        lines.extend(
            wrap_text(
                "Unverified TB-X704V Assumptions (run Stage A on live tablet):",
                w,
            )
        )
        bullet_init = "- " if tier == TIER_NARROW else "  - "
        bullet_sub = "  " if tier == TIER_NARROW else "    "
        for item in report["unverified_on_device_assumptions"]:
            lines.extend(
                wrap_text(
                    item,
                    w,
                    initial_indent=bullet_init,
                    subsequent_indent=bullet_sub,
                )
            )
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Stage A read-only optical capability probe for TB-X704V."
    )
    parser.add_argument("--dev-root", default="/dev", help="Path to devfs root (default: /dev)")
    parser.add_argument("--sys-root", default="/sys", help="Path to sysfs root (default: /sys)")
    parser.add_argument("--proc-root", default="/proc", help="Path to procfs root (default: /proc)")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON capability report to stdout.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help=(
            "Optional path to atomically write JSON capability report "
            f"(e.g. {DEFAULT_CAPABILITY_REPORT})."
        ),
    )
    add_banner_args(parser)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_stage_a_probe(
        dev_root=args.dev_root,
        sys_root=args.sys_root,
        proc_root=args.proc_root,
    )
    if args.output:
        atomic_write_json(args.output, report)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print_brand_banner(
            "optical-probe",
            "Stage A Optical Capability Probe (Read-Only)",
            json_mode=args.json,
            quiet=args.quiet,
            no_banner=args.no_banner,
        )
        print(format_report_table(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
