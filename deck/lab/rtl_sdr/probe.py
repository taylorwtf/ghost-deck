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
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import time
from collections import Counter, deque
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Sequence, Tuple

try:
    from . import (
        DEFAULT_MAX_LOSS_PCT,
        DEFAULT_MAX_LOST_BYTES,
        DEFAULT_OUT_DIR,
        RSS_BUDGET_MB,
        STATE_STANDBY,
    )
    from .usb_env import (
        discover_rtl_devices,
        inspect_otg_vbus_power,
        sample_pipeline_rss,
    )
    from ..runtime import write_json_atomic as _runtime_write_json_atomic
    from ..validation import (
        argparse_int,
        argparse_positive_float,
        require_bounded_float,
        require_int,
        require_positive_float,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _pkg_dir = Path(__file__).resolve().parent
    _lab_dir = _pkg_dir.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    if str(_pkg_dir) not in sys.path:
        sys.path.insert(0, str(_pkg_dir))
    from __init__ import (  # type: ignore
        DEFAULT_MAX_LOSS_PCT,
        DEFAULT_MAX_LOST_BYTES,
        DEFAULT_OUT_DIR,
        RSS_BUDGET_MB,
        STATE_STANDBY,
    )
    from usb_env import (  # type: ignore
        discover_rtl_devices,
        inspect_otg_vbus_power,
        sample_pipeline_rss,
    )
    from runtime import write_json_atomic as _runtime_write_json_atomic  # type: ignore
    from validation import (  # type: ignore
        argparse_int,
        argparse_positive_float,
        require_bounded_float,
        require_int,
        require_positive_float,
    )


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


_MAX_LINE_BYTES = 65536
_MAX_FATAL_ERRORS = 100
_RAW_TAIL_LINES = 25
_MAX_REPORTED_DMESG_WARNINGS = 20


class _RtlTestMetricsAccumulator:
    """Incrementally parses rtl_test output lines with bounded memory."""

    def __init__(self, tail_lines: int = _RAW_TAIL_LINES) -> None:
        self.devices_found: Optional[int] = None
        self.using_device: Optional[str] = None
        self.tuner: Optional[str] = None
        self.gain_count: Optional[int] = None
        self.sampling_rate_hz: Optional[int] = None
        self.lost_bytes_events: int = 0
        self.total_lost_bytes: int = 0
        self.total_lost_samples_direct: int = 0
        self.ppm_samples_count: int = 0
        self.ppm_samples_sum: float = 0.0
        self.cumulative_ppm: Optional[float] = None
        self.real_sample_rate_last_hz: Optional[int] = None
        self.fatal_errors: List[str] = []
        self.raw_tail: Deque[str] = deque(maxlen=tail_lines)

    def feed_line(self, raw_line: str) -> None:
        self.raw_tail.append(raw_line)
        line = raw_line.strip()
        if not line:
            return
        m = _RE_FOUND_DEVICES.search(line)
        if m:
            self.devices_found = int(m.group(1))
        m = _RE_USING_DEVICE.search(line)
        if m:
            self.using_device = m.group(2).strip()
        m = _RE_TUNER.search(line)
        if m:
            self.tuner = m.group(1).strip()
        m = _RE_GAINS.search(line)
        if m:
            self.gain_count = int(m.group(1))
        m = _RE_SAMPLE_RATE.search(line)
        if m:
            self.sampling_rate_hz = int(m.group(1))
        m = _RE_LOST_BYTES.search(line)
        if m:
            self.lost_bytes_events += 1
            self.total_lost_bytes += int(m.group(1))
        m = _RE_LOST_SAMPLES.search(line)
        if m:
            self.total_lost_samples_direct += int(m.group(1))
        m = _RE_PPM_CURRENT.search(line)
        if m:
            self.ppm_samples_count += 1
            self.ppm_samples_sum += float(m.group(1))
        m = _RE_PPM_CUMULATIVE.search(line)
        if m:
            self.cumulative_ppm = float(m.group(1))
        m = _RE_REAL_RATE.search(line)
        if m:
            self.real_sample_rate_last_hz = int(m.group(1))
        if _RE_FATAL_USB.search(line) and len(self.fatal_errors) < _MAX_FATAL_ERRORS:
            self.fatal_errors.append(line)

    def has_observed_bulk_transfer(self) -> bool:
        return (
            (self.real_sample_rate_last_hz is not None and self.real_sample_rate_last_hz > 0)
            or self.ppm_samples_count > 0
            or self.cumulative_ppm is not None
        )

    def finalize(
        self,
        requested_sample_rate: int = 2048000,
        elapsed_sec: float = 0.0,
    ) -> Dict[str, Any]:
        # RTL2832U outputs 2 bytes per IQ sample (8-bit I + 8-bit Q).
        total_lost_samples = (self.total_lost_bytes // 2) + self.total_lost_samples_direct
        effective_rate = self.sampling_rate_hz or requested_sample_rate
        expected_samples = (
            max(1, int(effective_rate * max(elapsed_sec, 0.0))) if elapsed_sec > 0 else 0
        )
        sample_loss_pct: Optional[float] = None
        if self.has_observed_bulk_transfer() and expected_samples > 0:
            sample_loss_pct = round((total_lost_samples / expected_samples) * 100.0, 6)

        ppm_offset = self.cumulative_ppm
        if ppm_offset is None and self.ppm_samples_count > 0:
            ppm_offset = round(self.ppm_samples_sum / self.ppm_samples_count, 2)

        return {
            "devices_found": self.devices_found,
            "using_device": self.using_device,
            "tuner": self.tuner,
            "gain_count": self.gain_count,
            "sampling_rate_hz": self.sampling_rate_hz,
            "real_sample_rate_last_hz": self.real_sample_rate_last_hz,
            "ppm_offset": ppm_offset,
            "ppm_samples_count": self.ppm_samples_count,
            "lost_bytes_events": self.lost_bytes_events,
            "total_lost_bytes": self.total_lost_bytes,
            "total_lost_samples": total_lost_samples,
            "sample_loss_pct": sample_loss_pct,
            "fatal_usb_errors": list(self.fatal_errors),
        }


def parse_rtl_test_output(
    output: str,
    requested_sample_rate: int = 2048000,
    elapsed_sec: float = 0.0,
) -> Dict[str, Any]:
    """Parse stdout+stderr from rtl_test into structured feasibility metrics."""
    acc = _RtlTestMetricsAccumulator()
    for raw_line in output.splitlines():
        acc.feed_line(raw_line)
    return acc.finalize(requested_sample_rate=requested_sample_rate, elapsed_sec=elapsed_sec)


def _flush_line_buffer(buf: bytearray, on_line: Callable[[str], None]) -> None:
    if not buf:
        return
    line = bytes(buf).rstrip(b"\r").decode("utf-8", errors="replace")
    buf.clear()
    on_line(line)


def _drain_fd_nonblocking(
    fd: int,
    buf: bytearray,
    on_line: Callable[[str], None],
    max_line_bytes: int = _MAX_LINE_BYTES,
) -> bool:
    """Drain currently available bytes from a non-blocking fd.

    Returns True on EOF or closed fd, False when EAGAIN/BlockingIOError is reached.
    """
    while True:
        try:
            chunk = os.read(fd, 8192)
        except InterruptedError:
            continue
        except BlockingIOError:
            return False
        except OSError:
            _flush_line_buffer(buf, on_line)
            return True

        if chunk == b"":
            _flush_line_buffer(buf, on_line)
            return True

        buf.extend(chunk)
        while True:
            nl = buf.find(b"\n")
            if nl == -1:
                break
            line_bytes = bytes(buf[:nl]).rstrip(b"\r")
            del buf[: nl + 1]
            on_line(line_bytes.decode("utf-8", errors="replace"))

        while len(buf) > max_line_bytes:
            part = bytes(buf[:max_line_bytes]).rstrip(b"\r")
            del buf[:max_line_bytes]
            on_line(part.decode("utf-8", errors="replace"))


def _wait_while_draining(
    proc: subprocess.Popen[bytes],
    stdout_fd: Optional[int],
    buf: bytearray,
    on_line: Callable[[str], None],
    timeout_sec: float,
) -> Tuple[Optional[int], Optional[int]]:
    """Wait up to timeout_sec for proc to exit while continuously draining stdout_fd."""
    deadline = time.monotonic() + max(0.0, timeout_sec)
    while True:
        if stdout_fd is not None:
            remaining = max(0.0, deadline - time.monotonic())
            wait_t = min(0.1, remaining)
            try:
                ready, _, _ = select.select([stdout_fd], [], [], wait_t)
            except (InterruptedError, ValueError, OSError):
                ready = []
            if ready:
                if _drain_fd_nonblocking(stdout_fd, buf, on_line):
                    if proc.stdout is not None:
                        try:
                            proc.stdout.close()
                        except OSError:
                            pass
                    stdout_fd = None

        rc = proc.poll()
        if rc is not None:
            return rc, stdout_fd

        if time.monotonic() >= deadline:
            return None, stdout_fd

        if stdout_fd is None:
            time.sleep(min(0.05, max(0.005, deadline - time.monotonic())))


def _terminate_process_cleanly(
    proc: subprocess.Popen[bytes],
    on_line: Callable[[str], None],
    line_buf: bytearray,
    stdout_fd: Optional[int],
    grace_sec: float = 5.0,
) -> Tuple[int, Optional[str]]:
    """Send SIGINT (so rtl_test prints summary and closes libusb), escalate if needed,
    continuously draining stdout_fd throughout teardown.

    Returns (returncode, teardown_escalation), where teardown_escalation is None on
    clean exit/SIGINT shutdown, or "SIGTERM" / "SIGKILL" if forced teardown was needed.
    """
    teardown_escalation: Optional[str] = None
    rc = proc.poll()
    if rc is None:
        try:
            proc.send_signal(signal.SIGINT)
        except OSError:
            pass
        rc, stdout_fd = _wait_while_draining(proc, stdout_fd, line_buf, on_line, grace_sec)

    if rc is None:
        teardown_escalation = "SIGTERM"
        try:
            proc.terminate()
        except OSError:
            pass
        rc, stdout_fd = _wait_while_draining(proc, stdout_fd, line_buf, on_line, 3.0)

    if rc is None:
        teardown_escalation = "SIGKILL"
        try:
            proc.kill()
        except OSError:
            pass
        rc, stdout_fd = _wait_while_draining(proc, stdout_fd, line_buf, on_line, 2.0)

    # Final non-blocking drain after process exit
    if stdout_fd is not None:
        _drain_fd_nonblocking(stdout_fd, line_buf, on_line)
        _flush_line_buffer(line_buf, on_line)
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except OSError:
                pass
    else:
        _flush_line_buffer(line_buf, on_line)

    if rc is None:
        rc = proc.poll()
    return (rc if rc is not None else -9), teardown_escalation


def run_rtl_test_probe(
    duration_sec: float = 60.0,
    sample_rate: int = 2048000,
    device_index: int = 0,
    rtl_test_bin: Optional[str] = None,
    max_loss_pct: float = DEFAULT_MAX_LOSS_PCT,
    max_lost_bytes: int = DEFAULT_MAX_LOST_BYTES,
) -> Dict[str, Any]:
    """Execute local rtl_test binary for duration_sec and evaluate bulk stability."""
    duration_sec = require_positive_float(duration_sec, "duration_sec")
    sample_rate = require_int(sample_rate, "sample_rate", min_value=1)
    device_index = require_int(device_index, "device_index", min_value=0)
    max_loss_pct = require_bounded_float(
        max_loss_pct,
        "max_loss_pct",
        min_value=0.0,
        max_value=100.0,
        clamp=False,
    )
    max_lost_bytes = require_int(max_lost_bytes, "max_lost_bytes", min_value=0)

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

    stdout_fd: Optional[int] = None
    if proc.stdout is not None:
        stdout_fd = proc.stdout.fileno()
        os.set_blocking(stdout_fd, False)

    acc = _RtlTestMetricsAccumulator()
    line_buf = bytearray()
    early_exit = False
    deadline = t0 + max(0.5, duration_sec)
    last_rss_sample = t0 - 1.0

    try:
        while True:
            now = time.monotonic()
            if now >= deadline:
                break

            if (now - last_rss_sample) >= 1.0:
                last_rss_sample = now
                rss_now = sample_pipeline_rss(extra_pids=[proc.pid])
                if not peak_rss or rss_now["total_rss_mb"] > peak_rss.get("total_rss_mb", 0.0):
                    peak_rss = rss_now

            if stdout_fd is not None:
                wait_t = min(0.25, max(0.01, deadline - now))
                try:
                    ready, _, _ = select.select([stdout_fd], [], [], wait_t)
                except (InterruptedError, ValueError, OSError):
                    ready = []
                if ready:
                    if _drain_fd_nonblocking(stdout_fd, line_buf, acc.feed_line):
                        if proc.stdout is not None:
                            try:
                                proc.stdout.close()
                            except OSError:
                                pass
                        stdout_fd = None

            if proc.poll() is not None:
                early_exit = True
                break

            if stdout_fd is None:
                time.sleep(min(0.05, max(0.01, deadline - time.monotonic())))

        returncode, teardown_escalation = _terminate_process_cleanly(
            proc,
            on_line=acc.feed_line,
            line_buf=line_buf,
            stdout_fd=stdout_fd,
        )
    finally:
        if proc.stdout is not None and not proc.stdout.closed:
            try:
                proc.stdout.close()
            except OSError:
                pass

    elapsed = round(time.monotonic() - t0, 2)
    metrics = acc.finalize(requested_sample_rate=sample_rate, elapsed_sec=elapsed)

    reasons: List[str] = []
    if metrics["fatal_usb_errors"]:
        reasons.append(f"fatal USB/libusb errors: {metrics['fatal_usb_errors'][0]}")
    if early_exit:
        reasons.append(f"rtl_test exited early with code {returncode} after {elapsed}s")
    if teardown_escalation is not None:
        reasons.append(
            f"rtl_test did not exit cleanly on SIGINT "
            f"(escalated to {teardown_escalation}, code {returncode})"
        )
    elif not early_exit and returncode not in (0, -int(signal.SIGINT)):
        reasons.append(f"rtl_test exited with unexpected code {returncode}")
    if not metrics["tuner"]:
        reasons.append("tuner not detected in rtl_test output")
    if metrics["sampling_rate_hz"] is None:
        reasons.append("sampling rate not confirmed in rtl_test output")
    elif metrics["sampling_rate_hz"] != sample_rate:
        reasons.append(
            f"sampling rate mismatch: observed {metrics['sampling_rate_hz']} S/s "
            f"(requested {sample_rate} S/s)"
        )
    if not acc.has_observed_bulk_transfer():
        reasons.append("no bulk-transfer telemetry observed in rtl_test output")
    elif metrics["sample_loss_pct"] is None:
        reasons.append("sample_loss_pct could not be computed")
    if metrics["total_lost_bytes"] > max_lost_bytes or (
        metrics["total_lost_samples"] > 0
        and (metrics["sample_loss_pct"] is None or metrics["sample_loss_pct"] > max_loss_pct)
    ):
        reasons.append(
            f"excessive sample loss: {metrics['total_lost_samples']} samples, "
            f"{metrics['total_lost_bytes']} bytes ({metrics['sample_loss_pct']}%)"
        )

    status = "PASS" if not reasons else "FAIL"
    return {
        "status": status,
        "reason": "sustained libusb bulk transfer verified" if status == "PASS" else "; ".join(reasons),
        "binary": binary,
        "cmd": cmd,
        "returncode": returncode,
        "early_exit": early_exit,
        "teardown_escalated": teardown_escalation is not None,
        "duration_requested_sec": duration_sec,
        "elapsed_sec": elapsed,
        "metrics": metrics,
        "peak_rss": peak_rss,
        "raw_tail": list(acc.raw_tail),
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
    max_loss_pct: float = DEFAULT_MAX_LOSS_PCT,
    max_lost_bytes: int = DEFAULT_MAX_LOST_BYTES,
) -> Dict[str, Any]:
    """Run full hardware feasibility probe and write structured JSON report."""
    duration_sec = require_positive_float(duration_sec, "duration_sec")
    sample_rate = require_int(sample_rate, "sample_rate", min_value=1)
    device_index = require_int(device_index, "device_index", min_value=0)
    max_loss_pct = require_bounded_float(
        max_loss_pct,
        "max_loss_pct",
        min_value=0.0,
        max_value=100.0,
        clamp=False,
    )
    max_lost_bytes = require_int(max_lost_bytes, "max_lost_bytes", min_value=0)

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
    sysfs_usb = env_checks["sysfs_usb"]
    unreadable_usb_without_sysfs = (
        not rtl_devices_pre
        and not sysfs_usb.get("visible")
        and dev_usb.get("inaccessible_nodes", 0) > 0
    )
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
    elif unreadable_usb_without_sysfs:
        dev_perm_status = "FAIL"
        dev_perm_reason = (
            f"{dev_usb['inaccessible_nodes']} unreadable /dev/bus/usb node(s) with "
            "/sys/bus/usb/devices unavailable (cannot verify RTL2832U presence)"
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
    vbus_dmesg_accessible = bool(vbus_pre.get("dmesg_accessible"))
    new_dmesg_warning_count = 0
    new_dmesg_warnings_capped: List[str] = []

    if unreadable_usb_without_sysfs or dev_perm_status != "PASS":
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
    elif not rtl_devices_pre:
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

        vbus_dmesg_accessible = bool(vbus_pre.get("dmesg_accessible")) and bool(
            vbus_post.get("dmesg_accessible")
        )
        pre_warnings = list(vbus_pre.get("dmesg_usb_warnings") or [])
        post_warnings = list(vbus_post.get("dmesg_usb_warnings") or [])
        pre_count = (
            int(vbus_pre["dmesg_usb_warning_count"])
            if vbus_pre.get("dmesg_usb_warning_count") is not None
            else len(pre_warnings)
        )
        post_count = (
            int(vbus_post["dmesg_usb_warning_count"])
            if vbus_post.get("dmesg_usb_warning_count") is not None
            else len(post_warnings)
        )

        if vbus_dmesg_accessible:
            remaining = Counter(pre_warnings)
            new_dmesg_warnings_all: List[str] = []
            for warning in post_warnings:
                if remaining[warning] > 0:
                    remaining[warning] -= 1
                else:
                    new_dmesg_warnings_all.append(warning)
            count_delta = max(0, post_count - pre_count)
            new_dmesg_warning_count = max(len(new_dmesg_warnings_all), count_delta)
            new_dmesg_warnings_capped = (
                new_dmesg_warnings_all[-_MAX_REPORTED_DMESG_WARNINGS:]
                if new_dmesg_warnings_all
                else []
            )
        else:
            new_dmesg_warning_count = 0
            new_dmesg_warnings_capped = []

        vbus_post["dmesg_usb_warning_count"] = post_count
        vbus_post["dmesg_usb_warnings"] = post_warnings[-_MAX_REPORTED_DMESG_WARNINGS:]
        vbus_post["new_dmesg_usb_warning_count"] = new_dmesg_warning_count
        vbus_post["new_dmesg_usb_warnings"] = new_dmesg_warnings_capped
        vbus_post["usb_reset_or_disconnect_detected"] = usb_reset_detected

        if usb_reset_detected or new_dmesg_warning_count > 0:
            vbus_status = "FAIL"
        elif not vbus_dmesg_accessible:
            vbus_status = "UNVERIFIED"
        elif rtl_test_result["status"] == "PASS":
            vbus_status = "PASS"
        else:
            vbus_status = "FAIL"

        fail_reasons: List[str] = []
        inconclusive_reasons: List[str] = []
        if usb_reset_detected:
            fail_reasons.append(
                "USB reset/brownout detected during rtl_test (try powered OTG Y-cable)"
            )
        if new_dmesg_warning_count > 0:
            fail_reasons.append(
                f"{new_dmesg_warning_count} new dmesg USB/VBUS warning(s) detected during rtl_test"
            )
        if rtl_test_result["status"] != "PASS":
            fail_reasons.append(rtl_test_result.get("reason", "probe failed"))
        if not vbus_dmesg_accessible:
            inconclusive_reasons.append(
                "dmesg not accessible; cannot verify zero USB/VBUS brownout warnings"
            )

        if fail_reasons:
            overall_status = "FAIL"
            overall_reason = "; ".join(fail_reasons + inconclusive_reasons)
        elif inconclusive_reasons:
            overall_status = "INCONCLUSIVE"
            overall_reason = "; ".join(inconclusive_reasons)
        else:
            overall_status = "PASS"
            overall_reason = "OTG VBUS, /dev/bus/usb permissions, and sustained rtl_test passed"

    pre_warnings_raw = list(vbus_pre.get("dmesg_usb_warnings") or [])
    if vbus_pre.get("dmesg_usb_warning_count") is None:
        vbus_pre["dmesg_usb_warning_count"] = len(pre_warnings_raw)
    vbus_pre["dmesg_usb_warnings"] = pre_warnings_raw[-_MAX_REPORTED_DMESG_WARNINGS:]

    rss_post = sample_pipeline_rss()
    peak_rss_mb = max(
        rss_pre["total_rss_mb"],
        rss_post["total_rss_mb"],
        rtl_test_result.get("peak_rss", {}).get("total_rss_mb", 0.0),
    )
    rss_budget_check = {
        "status": "PASS" if peak_rss_mb < RSS_BUDGET_MB else "FAIL",
        "budget_mb": RSS_BUDGET_MB,
        "peak_total_rss_mb": round(peak_rss_mb, 2),
        "pre": rss_pre,
        "post": rss_post,
    }
    if peak_rss_mb >= RSS_BUDGET_MB and overall_status in ("PASS", "PARTIAL", "INCONCLUSIVE"):
        overall_status = "FAIL"
        overall_reason = (
            f"RSS budget exceeded: peak {rss_budget_check['peak_total_rss_mb']} MB >= {RSS_BUDGET_MB} MB"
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
                "dmesg_accessible": vbus_dmesg_accessible,
                "new_dmesg_usb_warning_count": new_dmesg_warning_count,
                "new_dmesg_usb_warnings": new_dmesg_warnings_capped,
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
            "rss_budget": rss_budget_check,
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


def _print_summary(report: Dict[str, Any]) -> None:
    checks = report["checks"]
    rtl = checks["rtl_test"]
    metrics = rtl.get("metrics") or {}
    print(f"[RTL-LAB PROBE] overall={report['overall_status']} ({report['overall_reason']})")
    print(f"  power_mode       : {report['power_mode']}")
    print(f"  rtl_devices      : {len(report['rtl_devices'])} ({', '.join(d['vid_pid'] for d in report['rtl_devices']) or 'none'})")
    print(f"  otg_vbus         : {checks['otg_vbus']['status']}")
    print(f"  /dev/bus/usb     : {checks['dev_bus_usb_permissions']['status']} ({checks['dev_bus_usb_permissions']['reason']})")
    print(f"  /sys/bus/usb     : {checks['sysfs_usb_visibility']['status']}")
    print(f"  libusb           : {checks['libusb_enumeration']['status']}")
    print(
        f"  rtl_test         : {rtl['status']} "
        f"(elapsed={rtl.get('elapsed_sec', 0)}s, tuner={metrics.get('tuner')}, "
        f"ppm={metrics.get('ppm_offset')}, lost_bytes={metrics.get('total_lost_bytes')}, "
        f"lost_samples={metrics.get('total_lost_samples')}, "
        f"sample_loss_pct={metrics.get('sample_loss_pct')})"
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
        type=argparse_positive_float,
        default=60.0,
        help="Duration in seconds for sustained rtl_test run (default: 60s for Gate 1).",
    )
    p.add_argument(
        "--sample-rate",
        type=argparse_int(min_value=1, name="sample_rate"),
        default=2048000,
        help="rtl_test sample rate in S/s (default: 2048000).",
    )
    p.add_argument(
        "--device-index",
        type=argparse_int(min_value=0, name="device_index"),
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
    else:
        _print_summary(report)
    return 0 if report["overall_status"] in ("PASS", STATE_STANDBY, "PARTIAL") else 1


if __name__ == "__main__":
    raise SystemExit(main())
