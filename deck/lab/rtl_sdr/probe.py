#!/usr/bin/env python3
"""Hardware feasibility probe for userspace libusb RTL-SDR on TB-X704V.

Checks:
1. USB-C OTG host VBUS stability (direct OTG vs powered Y-cable; never relies on
   boot/99-deck.sh:L201 input_current_max)
2. /dev/bus/usb chroot node permissions and R/W access
3. /sys/bus/usb/devices visibility (notes boot/99-deck.sh omits /sys bind-mount)
4. libusb-1.0 device enumeration
5. Sustained rtl_test execution (tuner detection, crystal PPM offset, sample
   drop rate, zero fatal USB resets/brownouts, RSS measurement)

Zero-mock: reports STANDBY when no RTL2832U dongle is attached; never fabricates
tuner, PPM, or sample-loss metrics.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    from deck.brand import add_banner_args, format_status, print_banner
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _deck_dir = Path(__file__).resolve().parents[2]
    if str(_deck_dir) not in sys.path:
        sys.path.append(str(_deck_dir))
    from brand import add_banner_args, format_status, print_banner  # type: ignore

try:
    from . import DEFAULT_OUT_DIR, RSS_BUDGET_MB, STATE_STANDBY
    from .usb_env import (
        discover_rtl_devices,
        inspect_otg_vbus_power,
        sample_pipeline_rss,
    )
    from ..runtime import write_json_atomic as _runtime_write_json_atomic
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _pkg_dir = Path(__file__).resolve().parent
    _lab_dir = _pkg_dir.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    if str(_pkg_dir) not in sys.path:
        sys.path.insert(0, str(_pkg_dir))
    from __init__ import DEFAULT_OUT_DIR, RSS_BUDGET_MB, STATE_STANDBY  # type: ignore
    from usb_env import (  # type: ignore
        discover_rtl_devices,
        inspect_otg_vbus_power,
        sample_pipeline_rss,
    )
    from runtime import write_json_atomic as _runtime_write_json_atomic  # type: ignore


_RE_FOUND_DEVICES = re.compile(r"Found\s+(\d+)\s+device\(s\)", re.IGNORECASE)
_RE_USING_DEVICE = re.compile(r"Using device\s+(\d+):\s*(.+)")
_RE_TUNER = re.compile(r"Found\s+(.+?)\s+tuner", re.IGNORECASE)
_RE_GAINS = re.compile(r"Supported gain values\s*\((\d+)\):\s*(.+)")
_RE_SAMPLE_RATE = re.compile(r"Sampling at\s+(\d+)\s*S/s", re.IGNORECASE)
_RE_LOST_BYTES = re.compile(r"lost at least\s+(\d+)\s+bytes", re.IGNORECASE)
_RE_LOST_SAMPLES = re.compile(r"(\d+)\s+samples?\s+lost", re.IGNORECASE)
_RE_PPM_CUMULATIVE = re.compile(r"cumulative\s+PPM:\s*(-?\d+(?:\.\d+)?)", re.IGNORECASE)
_RE_PPM_CURRENT = re.compile(r"current\s+PPM:\s*(-?\d+(?:\.\d+)?)", re.IGNORECASE)
_RE_REAL_RATE = re.compile(r"real sample rate:\s*(\d+)", re.IGNORECASE)
_RE_FATAL_USB = re.compile(
    r"(LIBUSB_ERROR_[A-Z_]+|usb_claim_interface\s+error|Failed to open rtlsdr device|"
    r"No supported devices found|cb transfer status:\s*[1-9]|rtlsdr_read_async|"
    r"PLL not locked|usb_open error)",
    re.IGNORECASE,
)


def parse_rtl_test_output(
    output: str,
    requested_sample_rate: int = 2048000,
    elapsed_sec: float = 0.0,
) -> Dict[str, Any]:
    """Parse stdout+stderr from rtl_test into structured feasibility metrics."""
    devices_found: Optional[int] = None
    using_device: Optional[str] = None
    tuner: Optional[str] = None
    gain_count: Optional[int] = None
    sampling_rate_hz: Optional[int] = None
    lost_bytes_events: List[int] = []
    lost_samples_events: List[int] = []
    ppm_samples: List[float] = []
    cumulative_ppm: Optional[float] = None
    real_sample_rates: List[int] = []
    fatal_errors: List[str] = []

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m = _RE_FOUND_DEVICES.search(line)
        if m:
            devices_found = int(m.group(1))
        m = _RE_USING_DEVICE.search(line)
        if m:
            using_device = m.group(2).strip()
        m = _RE_TUNER.search(line)
        if m:
            tuner = m.group(1).strip()
        m = _RE_GAINS.search(line)
        if m:
            gain_count = int(m.group(1))
        m = _RE_SAMPLE_RATE.search(line)
        if m:
            sampling_rate_hz = int(m.group(1))
        m = _RE_LOST_BYTES.search(line)
        if m:
            lost_bytes_events.append(int(m.group(1)))
        m = _RE_LOST_SAMPLES.search(line)
        if m:
            lost_samples_events.append(int(m.group(1)))
        m = _RE_PPM_CURRENT.search(line)
        if m:
            ppm_samples.append(float(m.group(1)))
        m = _RE_PPM_CUMULATIVE.search(line)
        if m:
            cumulative_ppm = float(m.group(1))
        m = _RE_REAL_RATE.search(line)
        if m:
            real_sample_rates.append(int(m.group(1)))
        if _RE_FATAL_USB.search(line):
            fatal_errors.append(line)

    # RTL2832U outputs 2 bytes per IQ sample (8-bit I + 8-bit Q).
    total_lost_bytes = sum(lost_bytes_events)
    total_lost_samples = (total_lost_bytes // 2) + sum(lost_samples_events)
    effective_rate = sampling_rate_hz or requested_sample_rate
    expected_samples = max(1, int(effective_rate * max(elapsed_sec, 0.0))) if elapsed_sec > 0 else 0
    sample_loss_pct: Optional[float] = None
    if expected_samples > 0:
        sample_loss_pct = round((total_lost_samples / expected_samples) * 100.0, 6)

    ppm_offset = cumulative_ppm
    if ppm_offset is None and ppm_samples:
        ppm_offset = round(sum(ppm_samples) / len(ppm_samples), 2)

    return {
        "devices_found": devices_found,
        "using_device": using_device,
        "tuner": tuner,
        "gain_count": gain_count,
        "sampling_rate_hz": sampling_rate_hz,
        "real_sample_rate_last_hz": real_sample_rates[-1] if real_sample_rates else None,
        "ppm_offset": ppm_offset,
        "ppm_samples_count": len(ppm_samples),
        "lost_bytes_events": len(lost_bytes_events),
        "total_lost_bytes": total_lost_bytes,
        "total_lost_samples": total_lost_samples,
        "sample_loss_pct": sample_loss_pct,
        "fatal_usb_errors": fatal_errors,
    }


def _terminate_process_cleanly(proc: subprocess.Popen[str], grace_sec: float = 5.0) -> Tuple[str, int]:
    """Send SIGINT (so rtl_test prints summary and closes libusb), escalate if needed."""
    if proc.poll() is not None:
        out, _ = proc.communicate(timeout=2)
        return out or "", proc.returncode

    try:
        proc.send_signal(signal.SIGINT)
    except OSError:
        pass

    try:
        out, _ = proc.communicate(timeout=grace_sec)
        return out or "", proc.returncode
    except subprocess.TimeoutExpired:
        pass

    try:
        proc.terminate()
    except OSError:
        pass
    try:
        out, _ = proc.communicate(timeout=3.0)
        return out or "", proc.returncode
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        out, _ = proc.communicate(timeout=2.0)
        return out or "", proc.returncode


def run_rtl_test_probe(
    duration_sec: float = 60.0,
    sample_rate: int = 2048000,
    device_index: int = 0,
    rtl_test_bin: Optional[str] = None,
    max_loss_pct: float = 0.5,
    max_lost_bytes: int = 65536,
) -> Dict[str, Any]:
    """Execute local rtl_test binary for duration_sec and evaluate bulk stability."""
    binary = rtl_test_bin or shutil.which("rtl_test")
    if not binary:
        return {
            "status": "FAIL",
            "reason": "rtl_test binary not found locally (offline install rtl-sdr package in chroot)",
            "binary": None,
            "duration_requested_sec": duration_sec,
            "elapsed_sec": 0.0,
            "metrics": {},
        }

    cmd = [binary, "-d", str(device_index), "-s", str(sample_rate), "-p"]
    t0 = time.monotonic()
    peak_rss: Dict[str, Any] = {}
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except OSError as exc:
        return {
            "status": "FAIL",
            "reason": f"failed to launch rtl_test: {exc}",
            "binary": binary,
            "cmd": cmd,
            "duration_requested_sec": duration_sec,
            "elapsed_sec": 0.0,
            "metrics": {},
        }

    early_exit = False
    deadline = t0 + max(0.5, duration_sec)
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            early_exit = True
            break
        rss_now = sample_pipeline_rss(extra_pids=[proc.pid])
        if not peak_rss or rss_now["total_rss_mb"] > peak_rss.get("total_rss_mb", 0.0):
            peak_rss = rss_now
        time.sleep(min(1.0, max(0.05, deadline - time.monotonic())))

    output, returncode = _terminate_process_cleanly(proc)
    elapsed = round(time.monotonic() - t0, 2)
    metrics = parse_rtl_test_output(output, requested_sample_rate=sample_rate, elapsed_sec=elapsed)

    reasons: List[str] = []
    if metrics["fatal_usb_errors"]:
        reasons.append(f"fatal USB/libusb errors: {metrics['fatal_usb_errors'][0]}")
    if early_exit and returncode != 0:
        reasons.append(f"rtl_test exited early with code {returncode} after {elapsed}s")
    if not metrics["tuner"]:
        reasons.append("tuner not detected in rtl_test output")
    if metrics["total_lost_bytes"] > max_lost_bytes and (
        metrics["sample_loss_pct"] is None or metrics["sample_loss_pct"] > max_loss_pct
    ):
        reasons.append(
            f"excessive sample loss: {metrics['total_lost_bytes']} bytes ({metrics['sample_loss_pct']}%)"
        )

    status = "PASS" if not reasons else "FAIL"
    return {
        "status": status,
        "reason": "sustained libusb bulk transfer verified" if status == "PASS" else "; ".join(reasons),
        "binary": binary,
        "cmd": cmd,
        "returncode": returncode,
        "early_exit": early_exit,
        "duration_requested_sec": duration_sec,
        "elapsed_sec": elapsed,
        "metrics": metrics,
        "peak_rss": peak_rss,
        "raw_tail": output.splitlines()[-25:],
    }


def _atomic_write_json(path: Path, payload: Dict[str, Any]) -> None:
    _runtime_write_json_atomic(path, payload, dir_mode=0o700)


def run_probe(
    power_mode: str = "unknown",
    duration_sec: float = 60.0,
    sample_rate: int = 2048000,
    device_index: int = 0,
    out_dir: Path = DEFAULT_OUT_DIR,
    dev_bus_usb_root: str = "/dev/bus/usb",
    sys_usb_root: str = "/sys/bus/usb/devices",
    power_supply_root: str = "/sys/class/power_supply",
    rtl_test_bin: Optional[str] = None,
    skip_rtl_test: bool = False,
    use_libusb: bool = True,
    check_dmesg: bool = True,
    max_loss_pct: float = 0.5,
    max_lost_bytes: int = 65536,
) -> Dict[str, Any]:
    """Run full hardware feasibility probe and write structured JSON report."""
    ts_utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())

    rtl_devices_pre, env_checks = discover_rtl_devices(
        dev_bus_usb_root=dev_bus_usb_root,
        sys_usb_root=sys_usb_root,
        use_libusb=use_libusb,
    )
    vbus_pre = inspect_otg_vbus_power(
        power_mode=power_mode,
        power_supply_root=power_supply_root,
        rtl_devices=rtl_devices_pre,
        check_dmesg=check_dmesg,
    )
    rss_pre = sample_pipeline_rss()

    # Evaluate individual gate checks
    dev_usb = env_checks["dev_bus_usb"]
    if not dev_usb["exists"]:
        dev_perm_status = "FAIL"
        dev_perm_reason = "/dev/bus/usb missing in chroot"
    elif rtl_devices_pre:
        rw_ok = all(d.get("devnode_readable") and d.get("devnode_writable") for d in rtl_devices_pre)
        dev_perm_status = "PASS" if rw_ok else "FAIL"
        dev_perm_reason = (
            "RTL2832U /dev/bus/usb node(s) readable and writable"
            if rw_ok
            else "RTL2832U /dev/bus/usb node lacks R/W permission in chroot"
        )
    else:
        dev_perm_status = "PASS" if dev_usb["accessible"] else "FAIL"
        dev_perm_reason = (
            "/dev/bus/usb directory accessible (no RTL2832U attached)"
            if dev_usb["accessible"]
            else "/dev/bus/usb directory not accessible"
        )

    usb_reset_detected = False
    rtl_test_result: Dict[str, Any]
    vbus_post: Optional[Dict[str, Any]] = None

    if not rtl_devices_pre:
        overall_status = STATE_STANDBY
        overall_reason = "no RTL2832U dongle attached (zero-mock STANDBY)"
        vbus_status = STATE_STANDBY
        rtl_test_result = {
            "status": STATE_STANDBY,
            "reason": "skipped: no RTL2832U dongle attached",
            "duration_requested_sec": duration_sec,
            "elapsed_sec": 0.0,
            "metrics": {},
        }
    elif dev_perm_status != "PASS":
        overall_status = "FAIL"
        overall_reason = dev_perm_reason
        vbus_status = "UNVERIFIED"
        rtl_test_result = {
            "status": "FAIL",
            "reason": "skipped: /dev/bus/usb node permissions denied",
            "duration_requested_sec": duration_sec,
            "elapsed_sec": 0.0,
            "metrics": {},
        }
    elif skip_rtl_test:
        overall_status = "PARTIAL"
        overall_reason = "dongle enumerated and /dev/bus/usb R/W OK; rtl_test skipped"
        vbus_status = "UNVERIFIED"
        rtl_test_result = {
            "status": "SKIPPED",
            "reason": "skipped by --skip-rtl-test",
            "duration_requested_sec": duration_sec,
            "elapsed_sec": 0.0,
            "metrics": {},
        }
    else:
        rtl_test_result = run_rtl_test_probe(
            duration_sec=duration_sec,
            sample_rate=sample_rate,
            device_index=device_index,
            rtl_test_bin=rtl_test_bin,
            max_loss_pct=max_loss_pct,
            max_lost_bytes=max_lost_bytes,
        )
        rtl_devices_post, _ = discover_rtl_devices(
            dev_bus_usb_root=dev_bus_usb_root,
            sys_usb_root=sys_usb_root,
            use_libusb=use_libusb,
        )
        vbus_post = inspect_otg_vbus_power(
            power_mode=power_mode,
            power_supply_root=power_supply_root,
            rtl_devices=rtl_devices_post,
            check_dmesg=check_dmesg,
        )
        pre_addrs = {(d.get("bus"), d.get("dev"), d.get("vid_pid")) for d in rtl_devices_pre}
        post_addrs = {(d.get("bus"), d.get("dev"), d.get("vid_pid")) for d in rtl_devices_post}
        if pre_addrs != post_addrs:
            usb_reset_detected = True

        new_dmesg_warnings = [
            w for w in vbus_post["dmesg_usb_warnings"] if w not in vbus_pre["dmesg_usb_warnings"]
        ]
        vbus_post["new_dmesg_usb_warnings"] = new_dmesg_warnings
        vbus_post["usb_reset_or_disconnect_detected"] = usb_reset_detected

        if usb_reset_detected or new_dmesg_warnings:
            vbus_status = "FAIL"
        elif rtl_test_result["status"] == "PASS":
            vbus_status = "PASS"
        else:
            vbus_status = "FAIL"

        if rtl_test_result["status"] == "PASS" and vbus_status == "PASS":
            overall_status = "PASS"
            overall_reason = "OTG VBUS, /dev/bus/usb permissions, and sustained rtl_test passed"
        else:
            overall_status = "FAIL"
            overall_reason = (
                "USB reset/brownout detected during rtl_test (try powered OTG Y-cable)"
                if usb_reset_detected
                else rtl_test_result.get("reason", "probe failed")
            )

    rss_post = sample_pipeline_rss()
    peak_rss_mb = max(
        rss_pre["total_rss_mb"],
        rss_post["total_rss_mb"],
        rtl_test_result.get("peak_rss", {}).get("total_rss_mb", 0.0),
    )

    report: Dict[str, Any] = {
        "schema_version": 1,
        "ts": ts_utc,
        "overall_status": overall_status,
        "overall_reason": overall_reason,
        "power_mode": power_mode,
        "checks": {
            "otg_vbus": {
                "status": vbus_status,
                "usb_reset_detected": usb_reset_detected,
                "pre": vbus_pre,
                "post": vbus_post,
            },
            "dev_bus_usb_permissions": {
                "status": dev_perm_status,
                "reason": dev_perm_reason,
                "details": env_checks["dev_bus_usb"],
            },
            "sysfs_usb_visibility": {
                "status": "PASS" if env_checks["sysfs_usb"]["visible"] else "WARN",
                "details": env_checks["sysfs_usb"],
            },
            "libusb_enumeration": {
                "status": "PASS" if env_checks["libusb"]["init_ok"] else "WARN",
                "details": env_checks["libusb"],
            },
            "rtl_test": rtl_test_result,
            "rss_budget": {
                "status": "PASS" if peak_rss_mb < RSS_BUDGET_MB else "FAIL",
                "budget_mb": RSS_BUDGET_MB,
                "peak_total_rss_mb": round(peak_rss_mb, 2),
                "pre": rss_pre,
                "post": rss_post,
            },
        },
        "rtl_devices": rtl_devices_pre,
    }

    out_path = Path(out_dir)
    report_file = out_path / f"probe_{ts_slug}.json"
    latest_file = out_path / "latest_probe.json"
    _atomic_write_json(report_file, report)
    _atomic_write_json(latest_file, report)
    report["report_file"] = str(report_file)
    report["latest_file"] = str(latest_file)
    return report


def _print_summary(report: Dict[str, Any], *, quiet: bool = False, no_banner: bool = False, json_mode: bool = False) -> None:
    checks = report["checks"]
    rtl = checks["rtl_test"]
    metrics = rtl.get("metrics") or {}
    summary = f"overall={report['overall_status']} ({report['overall_reason']})"
    if not print_banner(
        "rtl-lab-probe",
        summary,
        quiet=quiet,
        no_banner=no_banner,
        json_mode=json_mode,
    ):
        print(format_status("rtl-lab-probe", summary))
    print(f"  power_mode       : {report['power_mode']}")
    print(f"  rtl_devices      : {len(report['rtl_devices'])} ({', '.join(d['vid_pid'] for d in report['rtl_devices']) or 'none'})")
    print(f"  otg_vbus         : {checks['otg_vbus']['status']}")
    print(f"  /dev/bus/usb     : {checks['dev_bus_usb_permissions']['status']} ({checks['dev_bus_usb_permissions']['reason']})")
    print(f"  /sys/bus/usb     : {checks['sysfs_usb_visibility']['status']}")
    print(f"  libusb           : {checks['libusb_enumeration']['status']}")
    print(
        f"  rtl_test         : {rtl['status']} "
        f"(elapsed={rtl.get('elapsed_sec', 0)}s, tuner={metrics.get('tuner')}, "
        f"ppm={metrics.get('ppm_offset')}, lost_bytes={metrics.get('total_lost_bytes')})"
    )
    print(
        f"  rss_budget       : {checks['rss_budget']['status']} "
        f"(peak={checks['rss_budget']['peak_total_rss_mb']} MB / {checks['rss_budget']['budget_mb']} MB)"
    )
    print(f"  report           : {report.get('report_file')}")


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Userspace libusb RTL-SDR hardware feasibility probe (isolated deck/lab/rtl_sdr)."
    )
    p.add_argument(
        "--power-mode",
        choices=("direct-otg", "powered-y-cable", "unknown"),
        default="unknown",
        help="Physical USB-C OTG power cabling mode under test.",
    )
    p.add_argument(
        "--duration",
        type=float,
        default=60.0,
        help="Duration in seconds for sustained rtl_test run (default: 60s for Gate 1).",
    )
    p.add_argument(
        "--sample-rate",
        type=int,
        default=2048000,
        help="rtl_test sample rate in S/s (default: 2048000).",
    )
    p.add_argument(
        "--device-index",
        type=int,
        default=0,
        help="RTL-SDR device index for rtl_test (default: 0).",
    )
    p.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Directory for structured probe reports (default: deck/lab/rtl_sdr/out).",
    )
    p.add_argument(
        "--rtl-test-bin",
        default=None,
        help="Optional explicit path to local rtl_test binary.",
    )
    p.add_argument(
        "--skip-rtl-test",
        action="store_true",
        help="Run USB/permission/VBUS/libusb inspection without launching rtl_test.",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Print full JSON report to stdout.",
    )
    add_banner_args(p)
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_probe(
        power_mode=args.power_mode,
        duration_sec=args.duration,
        sample_rate=args.sample_rate,
        device_index=args.device_index,
        out_dir=args.out_dir,
        rtl_test_bin=args.rtl_test_bin,
        skip_rtl_test=args.skip_rtl_test,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    elif not args.quiet:
        _print_summary(report, quiet=args.quiet, no_banner=args.no_banner, json_mode=args.json)
    return 0 if report["overall_status"] in ("PASS", STATE_STANDBY, "PARTIAL") else 1


if __name__ == "__main__":
    raise SystemExit(main())
