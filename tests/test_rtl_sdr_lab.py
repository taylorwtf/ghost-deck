"""Tests for isolated userspace libusb RTL-SDR lab spike (deck/lab/rtl_sdr)."""

from __future__ import annotations

import collections
import errno
import functools
import inspect
import io
import json
import os
import select
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.runtime import LabInstanceLock
from deck.lab.rtl_sdr import (
    DEFAULT_MAX_LOSS_PCT,
    DEFAULT_MAX_LOST_BYTES,
    STATE_STANDBY,
)
from deck.lab.rtl_sdr import capture as capture_mod
from deck.lab.rtl_sdr import gates as gates_mod
from deck.lab.rtl_sdr import probe as probe_mod
from deck.lab.rtl_sdr import soak as soak_mod
from deck.lab.rtl_sdr import usb_env as usb_env_mod
from deck.lab.rtl_sdr.capture import (
    RtlCaptureRunner,
    build_capture_command,
    compute_backoff_delay,
    parse_adsb1090_avr_line,
    parse_ism433_line,
)
from deck.lab.rtl_sdr.gates import (
    evaluate_all_gates,
    evaluate_gate_1,
    evaluate_gate_2,
    evaluate_gate_3,
)
from deck.lab.rtl_sdr.probe import parse_rtl_test_output, run_probe, run_rtl_test_probe
from deck.lab.rtl_sdr.soak import run_soak
from deck.lab.rtl_sdr.usb_env import (
    USB_DESC_STRUCT_FMT,
    discover_rtl_devices,
    inspect_dev_bus_usb,
    inspect_otg_vbus_power,
    inspect_sysfs_usb,
    parse_usb_device_descriptor,
)

LAB_DIR = REPO_ROOT / "deck" / "lab" / "rtl_sdr"

_CaptureResult = collections.namedtuple("_CaptureResult", ["out", "err"])


class _StdlibMonkeyPatch:
    """Minimal stdlib-only replacement for _StdlibMonkeyPatch."""

    def __init__(self) -> None:
        self._undo: list[tuple[Any, str, Any, bool]] = []

    def setattr(self, target: Any, name: str, value: Any) -> None:
        existed = hasattr(target, name)
        old = getattr(target, name, None)
        self._undo.append((target, name, old, existed))
        setattr(target, name, value)

    def undo(self) -> None:
        while self._undo:
            target, name, old, existed = self._undo.pop()
            if existed:
                setattr(target, name, old)
            elif hasattr(target, name):
                delattr(target, name)


class _StdlibCapsys:
    """Minimal stdlib-only replacement for pytest.CaptureFixture."""

    def __init__(self) -> None:
        self._orig_out = sys.stdout
        self._orig_err = sys.stderr
        self._out = io.StringIO()
        self._err = io.StringIO()
        sys.stdout = self._out
        sys.stderr = self._err

    def readouterr(self) -> _CaptureResult:
        out_val = self._out.getvalue()
        err_val = self._err.getvalue()
        self._out.seek(0)
        self._out.truncate(0)
        self._err.seek(0)
        self._err.truncate(0)
        return _CaptureResult(out=out_val, err=err_val)

    def close(self) -> None:
        sys.stdout = self._orig_out
        sys.stderr = self._orig_err


class _StdlibFixtureTestCase(unittest.TestCase):
    """unittest.TestCase injecting stdlib tmp_path/monkeypatch/capsys fixtures."""

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        for attr_name, attr_val in list(cls.__dict__.items()):
            if not attr_name.startswith("test_") or not callable(attr_val):
                continue
            params = list(inspect.signature(attr_val).parameters.keys())[1:]
            if not params:
                continue

            @functools.wraps(attr_val)
            def _wrapped(
                self: _StdlibFixtureTestCase,
                _fn: Any = attr_val,
                _params: tuple[str, ...] = tuple(params),
            ) -> Any:
                injected: dict[str, Any] = {}
                for pname in _params:
                    if pname == "tmp_path":
                        td = Path(tempfile.mkdtemp(prefix="rtl_sdr_test_"))
                        self.addCleanup(shutil.rmtree, td, True)
                        injected[pname] = td
                    elif pname == "monkeypatch":
                        mp = _StdlibMonkeyPatch()
                        self.addCleanup(mp.undo)
                        injected[pname] = mp
                    elif pname == "capsys":
                        cs = _StdlibCapsys()
                        self.addCleanup(cs.close)
                        injected[pname] = cs
                    else:
                        raise TypeError(f"Unsupported stdlib fixture: {pname!r}")
                return _fn(self, **injected)

            setattr(cls, attr_name, _wrapped)


def _make_usb_descriptor(vid: int, pid: int) -> bytes:
    return struct.pack(
        USB_DESC_STRUCT_FMT,
        18,      # bLength
        0x01,    # bDescriptorType (DEVICE)
        0x0200,  # bcdUSB (2.00)
        0x00,    # bDeviceClass
        0x00,    # bDeviceSubClass
        0x00,    # bDeviceProtocol
        64,      # bMaxPacketSize0
        vid,     # idVendor
        pid,     # idProduct
        0x0100,  # bcdDevice
        1,       # iManufacturer
        2,       # iProduct
        3,       # iSerialNumber
        1,       # bNumConfigurations
    )


def _create_fake_usbfs_rtl(tmp_path: Path, bus: int = 1, dev: int = 2, mode: int = 0o600) -> Path:
    usbfs = tmp_path / "dev_bus_usb"
    node = usbfs / f"{bus:03d}" / f"{dev:03d}"
    node.parent.mkdir(parents=True, exist_ok=True)
    node.write_bytes(_make_usb_descriptor(0x0BDA, 0x2838))
    os.chmod(node, mode)
    return usbfs


def _create_fake_sysfs_rtl(tmp_path: Path, bus: int = 1, dev: int = 2) -> Path:
    sysfs = tmp_path / "sys_usb"
    d = sysfs / f"{bus}-1"
    d.mkdir(parents=True, exist_ok=True)
    (d / "idVendor").write_text("0bda\n")
    (d / "idProduct").write_text("2838\n")
    (d / "busnum").write_text(f"{bus}\n")
    (d / "devnum").write_text(f"{dev}\n")
    (d / "bMaxPower").write_text("500mA\n")
    (d / "product").write_text("RTL2838UHIDIR\n")
    (d / "manufacturer").write_text("Realtek\n")
    (d / "speed").write_text("480\n")
    return sysfs


def _write_exec_script(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    os.chmod(path, 0o700)
    return path


class TestUsbEnv(_StdlibFixtureTestCase):
    def test_parse_usb_descriptor_and_chroot_without_sysfs(self, tmp_path: Path) -> None:
        raw = _make_usb_descriptor(0x0BDA, 0x2838)
        desc = parse_usb_device_descriptor(raw)
        assert desc is not None
        assert desc["vid"] == "0bda"
        assert desc["pid"] == "2838"

        # Simulate chroot where /dev/bus/usb is bind-mounted (boot/99-deck.sh:L194)
        # while /sys/bus/usb/devices is absent.
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=4, mode=0o600)
        missing_sysfs = tmp_path / "no_sysfs"

        devices, checks = discover_rtl_devices(
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(missing_sysfs),
            use_libusb=False,
        )
        assert checks["sysfs_usb"]["visible"] is False
        assert checks["dev_bus_usb"]["rw_nodes"] == 1
        assert len(devices) == 1
        assert devices[0]["vid_pid"] == "0bda:2838"
        assert devices[0]["devnode_readable"] is True
        assert devices[0]["devnode_writable"] is True

    def test_sysfs_scan_and_vbus_ignores_input_current_max(self, tmp_path: Path) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=3)
        sysfs = _create_fake_sysfs_rtl(tmp_path, bus=1, dev=3)
        sys_res = inspect_sysfs_usb(sys_usb_root=str(sysfs), dev_bus_usb_root=str(usbfs))
        assert sys_res["visible"] is True
        assert len(sys_res["rtl_devices"]) == 1
        assert sys_res["rtl_devices"][0]["bmax_power"] == "500mA"

        ps_root = tmp_path / "power_supply"
        usb_ps = ps_root / "usb"
        usb_ps.mkdir(parents=True)
        (usb_ps / "input_current_max").write_text("1000000\n")
        (usb_ps / "voltage_now").write_text("5000000\n")
        (usb_ps / "usb_otg").write_text("1\n")

        vbus = inspect_otg_vbus_power(
            power_mode="powered-y-cable",
            power_supply_root=str(ps_root),
            rtl_devices=sys_res["rtl_devices"],
            check_dmesg=False,
        )
        assert vbus["power_mode"] == "powered-y-cable"
        assert vbus["otg_sysfs_active"] is True
        assert "input_current_max" not in vbus["supplies"]["usb"]
        assert "input_current_max" in vbus["caution"]


class TestProbe(_StdlibFixtureTestCase):
    def test_parse_rtl_test_healthy_and_faulty(self) -> None:
        healthy = (
            "Found 1 device(s):\n"
            "  0:  Realtek, RTL2838UHIDIR, SN: 00000001\n"
            "Using device 0: Generic RTL2832U OEM\n"
            "Found Rafael Micro R820T tuner\n"
            "Supported gain values (29): 0.0 0.9 1.4 2.7 3.7\n"
            "Sampling at 2048000 S/s.\n"
            "real sample rate: 2048012 current PPM: 6 cumulative PPM: 5\n"
        )
        m = parse_rtl_test_output(healthy, requested_sample_rate=2048000, elapsed_sec=60.0)
        assert m["tuner"] == "Rafael Micro R820T"
        assert m["ppm_offset"] == 5.0
        assert m["total_lost_bytes"] == 0
        assert m["fatal_usb_errors"] == []

        faulty = (
            "Found 1 device(s):\n"
            "Using device 0: Generic RTL2832U OEM\n"
            "Found Rafael Micro R820T tuner\n"
            "lost at least 131072 bytes\n"
            "cb transfer status: 5, canceling...\n"
            "LIBUSB_ERROR_NO_DEVICE\n"
        )
        m2 = parse_rtl_test_output(faulty, requested_sample_rate=2048000, elapsed_sec=5.0)
        assert m2["total_lost_bytes"] == 131072
        assert len(m2["fatal_usb_errors"]) >= 2

    def test_probe_no_dongle_reports_standby(self, tmp_path: Path) -> None:
        empty_usbfs = tmp_path / "empty_usbfs"
        empty_usbfs.mkdir()
        out_dir = tmp_path / "out"
        report = run_probe(
            power_mode="direct-otg",
            duration_sec=1.0,
            out_dir=out_dir,
            dev_bus_usb_root=str(empty_usbfs),
            sys_usb_root=str(tmp_path / "empty_sysfs"),
            power_supply_root=str(tmp_path / "empty_ps"),
            use_libusb=False,
            check_dmesg=False,
        )
        assert report["overall_status"] == STATE_STANDBY
        assert report["rtl_devices"] == []
        assert (out_dir / "latest_probe.json").is_file()

    def test_probe_with_stub_rtl_test_passes(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch
    ) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        sysfs = _create_fake_sysfs_rtl(tmp_path, bus=1, dev=2)
        stub = _write_exec_script(
            tmp_path / "fake_rtl_test.py",
            """
import signal, sys, time
running = True
def stop(*_):
    global running
    running = False
signal.signal(signal.SIGINT, stop)
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Supported gain values (29): 0.0 0.9 1.4", flush=True)
print("Sampling at 2048000 S/s.", flush=True)
while running:
    time.sleep(0.05)
print("real sample rate: 2048008 current PPM: 4 cumulative PPM: 4", flush=True)
""",
        )
        monkeypatch.setattr(
            usb_env_mod.subprocess,
            "run",
            lambda *_a, **_kw: subprocess.CompletedProcess(args=["dmesg"], returncode=0, stdout="", stderr=""),
        )
        out_dir = tmp_path / "out"
        report = run_probe(
            power_mode="powered-y-cable",
            duration_sec=0.5,
            out_dir=out_dir,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(sysfs),
            power_supply_root=str(tmp_path / "no_ps"),
            rtl_test_bin=str(stub),
            use_libusb=False,
            check_dmesg=True,
        )
        assert report["overall_status"] == "PASS"
        assert report["checks"]["rtl_test"]["status"] == "PASS"
        assert report["checks"]["rtl_test"]["metrics"]["tuner"] == "Rafael Micro R820T"
        assert report["checks"]["rtl_test"]["metrics"]["ppm_offset"] == 4.0
        assert report["checks"]["otg_vbus"]["status"] == "PASS"
        assert report["checks"]["otg_vbus"]["dmesg_accessible"] is True
        assert report["checks"]["otg_vbus"]["new_dmesg_usb_warning_count"] == 0
        assert report["checks"]["otg_vbus"]["new_dmesg_usb_warnings"] == []

    def test_probe_unreadable_dmesg_returns_inconclusive_and_blocks_gate1(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch
    ) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        sysfs = _create_fake_sysfs_rtl(tmp_path, bus=1, dev=2)
        ok_stub = _write_exec_script(
            tmp_path / "ok_rtl_test.py",
            """
import signal, time
running = True
def stop(*_):
    global running
    running = False
signal.signal(signal.SIGINT, stop)
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 2048000 S/s.", flush=True)
while running:
    time.sleep(0.02)
print("real sample rate: 2048000 current PPM: 1 cumulative PPM: 1", flush=True)
""",
        )

        # Case 1: dmesg command fails (e.g. EPERM in chroot)
        monkeypatch.setattr(
            usb_env_mod.subprocess,
            "run",
            lambda *_a, **_kw: subprocess.CompletedProcess(
                args=["dmesg"], returncode=1, stdout="", stderr="dmesg: read kernel buffer failed: Operation not permitted"
            ),
        )
        out_unreadable = tmp_path / "out_unreadable"
        report1 = run_probe(
            power_mode="direct-otg",
            duration_sec=0.5,
            out_dir=out_unreadable,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(sysfs),
            power_supply_root=str(tmp_path / "no_ps"),
            rtl_test_bin=str(ok_stub),
            use_libusb=False,
            check_dmesg=True,
        )
        assert report1["checks"]["rtl_test"]["status"] == "PASS"
        assert report1["checks"]["otg_vbus"]["status"] == "UNVERIFIED"
        assert report1["checks"]["otg_vbus"]["dmesg_accessible"] is False
        assert report1["overall_status"] == "INCONCLUSIVE"
        assert "dmesg" in report1["overall_reason"]
        g1 = evaluate_gate_1(out_unreadable)
        assert g1["status"] == "FAIL"
        assert "dmesg_accessible" in g1["reason"]

        # Case 2: check_dmesg=False also fails closed as INCONCLUSIVE
        out_disabled = tmp_path / "out_disabled"
        report2 = run_probe(
            power_mode="direct-otg",
            duration_sec=0.5,
            out_dir=out_disabled,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(sysfs),
            power_supply_root=str(tmp_path / "no_ps"),
            rtl_test_bin=str(ok_stub),
            use_libusb=False,
            check_dmesg=False,
        )
        assert report2["checks"]["otg_vbus"]["status"] == "UNVERIFIED"
        assert report2["checks"]["otg_vbus"]["dmesg_accessible"] is False
        assert report2["overall_status"] == "INCONCLUSIVE"
        assert evaluate_gate_1(out_disabled)["status"] == "FAIL"

        # Case 3: pre dmesg accessible, post dmesg unreadable -> INCONCLUSIVE
        pre_post_calls = iter([
            subprocess.CompletedProcess(args=["dmesg"], returncode=0, stdout="", stderr=""),
            subprocess.CompletedProcess(args=["dmesg"], returncode=1, stdout="", stderr="EPERM"),
        ])
        monkeypatch.setattr(usb_env_mod.subprocess, "run", lambda *_a, **_kw: next(pre_post_calls))
        out_half = tmp_path / "out_half"
        report3 = run_probe(
            power_mode="direct-otg",
            duration_sec=0.5,
            out_dir=out_half,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(sysfs),
            power_supply_root=str(tmp_path / "no_ps"),
            rtl_test_bin=str(ok_stub),
            use_libusb=False,
            check_dmesg=True,
        )
        assert report3["checks"]["otg_vbus"]["status"] == "UNVERIFIED"
        assert report3["checks"]["otg_vbus"]["dmesg_accessible"] is False
        assert report3["overall_status"] == "INCONCLUSIVE"
        assert evaluate_gate_1(out_half)["status"] == "FAIL"

        # Case 4: hard rtl_test failure + unreadable dmesg remains FAIL (not INCONCLUSIVE)
        fail_stub = _write_exec_script(
            tmp_path / "fail_rtl_test.py",
            """
import sys
print("LIBUSB_ERROR_NO_DEVICE", flush=True)
sys.exit(1)
""",
        )
        out_both = tmp_path / "out_both"
        report4 = run_probe(
            power_mode="direct-otg",
            duration_sec=0.5,
            out_dir=out_both,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(sysfs),
            power_supply_root=str(tmp_path / "no_ps"),
            rtl_test_bin=str(fail_stub),
            use_libusb=False,
            check_dmesg=False,
        )
        assert report4["checks"]["rtl_test"]["status"] == "FAIL"
        assert report4["checks"]["otg_vbus"]["status"] == "UNVERIFIED"
        assert report4["overall_status"] == "FAIL"
        assert "dmesg" in report4["overall_reason"]

    def test_probe_dmesg_over_200_lines_repeated_warnings_and_burst_cap(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch
    ) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        sysfs = _create_fake_sysfs_rtl(tmp_path, bus=1, dev=2)
        ok_stub = _write_exec_script(
            tmp_path / "ok_rtl_test.py",
            """
import signal, time
running = True
def stop(*_):
    global running
    running = False
signal.signal(signal.SIGINT, stop)
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 2048000 S/s.", flush=True)
while running:
    time.sleep(0.02)
print("real sample rate: 2048000 current PPM: 1 cumulative PPM: 1", flush=True)
""",
        )

        # Case 1: >200 intervening wlan0 lines push VBUS warning past old [-200:] slice
        busy_post = "\n".join(
            ["[  12.000] usb 1-1: over-current condition on port 1"]
            + [f"[  {13 + i}.000] wlan0: beacon rx noise {i}" for i in range(210)]
        )
        busy_calls = iter([
            subprocess.CompletedProcess(args=["dmesg"], returncode=0, stdout="", stderr=""),
            subprocess.CompletedProcess(args=["dmesg"], returncode=0, stdout=busy_post, stderr=""),
        ])
        monkeypatch.setattr(usb_env_mod.subprocess, "run", lambda *_a, **_kw: next(busy_calls))
        out_busy = tmp_path / "out_busy"
        rep_busy = run_probe(
            power_mode="direct-otg",
            duration_sec=0.5,
            out_dir=out_busy,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(sysfs),
            power_supply_root=str(tmp_path / "no_ps"),
            rtl_test_bin=str(ok_stub),
            use_libusb=False,
            check_dmesg=True,
        )
        assert rep_busy["checks"]["rtl_test"]["status"] == "PASS"
        assert rep_busy["checks"]["otg_vbus"]["status"] == "FAIL"
        assert rep_busy["checks"]["otg_vbus"]["new_dmesg_usb_warning_count"] == 1
        assert rep_busy["overall_status"] == "FAIL"
        # dmesg-only failure must report new dmesg warnings, not rtl_test's PASS reason
        assert "1 new dmesg USB/VBUS warning(s)" in rep_busy["overall_reason"]
        assert "sustained libusb bulk transfer verified" not in rep_busy["overall_reason"]
        assert evaluate_gate_1(out_busy)["status"] == "FAIL"

        # Case 2: Repeated identical warnings detected via multiset Counter diff
        dup_line = "usb 1-1: over-current change on port 1"
        dup_calls = iter([
            subprocess.CompletedProcess(args=["dmesg"], returncode=0, stdout=dup_line + "\n", stderr=""),
            subprocess.CompletedProcess(
                args=["dmesg"],
                returncode=0,
                stdout="\n".join([dup_line, dup_line, dup_line]) + "\n",
                stderr="",
            ),
        ])
        monkeypatch.setattr(usb_env_mod.subprocess, "run", lambda *_a, **_kw: next(dup_calls))
        out_dup = tmp_path / "out_dup"
        rep_dup = run_probe(
            power_mode="direct-otg",
            duration_sec=0.5,
            out_dir=out_dup,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(sysfs),
            power_supply_root=str(tmp_path / "no_ps"),
            rtl_test_bin=str(ok_stub),
            use_libusb=False,
            check_dmesg=True,
        )
        assert rep_dup["checks"]["otg_vbus"]["status"] == "FAIL"
        assert rep_dup["checks"]["otg_vbus"]["new_dmesg_usb_warning_count"] == 2
        assert rep_dup["checks"]["otg_vbus"]["new_dmesg_usb_warnings"] == [dup_line, dup_line]
        assert rep_dup["overall_status"] == "FAIL"
        assert "2 new dmesg USB/VBUS warning(s)" in rep_dup["overall_reason"]
        assert evaluate_gate_1(out_dup)["status"] == "FAIL"

        # Case 3: >20 warning burst preserves exact count and caps serialized lists to 20
        burst_lines = [f"[ {i}.000] usb 1-1: VBUS brownout event #{i}" for i in range(25)]
        monkeypatch.setattr(
            usb_env_mod.subprocess,
            "run",
            lambda *_a, **_kw: subprocess.CompletedProcess(
                args=["dmesg"], returncode=0, stdout="\n".join(burst_lines) + "\n", stderr=""
            ),
        )
        vbus_direct = inspect_otg_vbus_power(
            power_mode="direct-otg",
            power_supply_root=str(tmp_path / "no_ps"),
            check_dmesg=True,
        )
        assert vbus_direct["dmesg_accessible"] is True
        assert vbus_direct["dmesg_usb_warning_count"] == 25
        assert len(vbus_direct["dmesg_usb_warnings"]) == 25

        burst_calls = iter([
            subprocess.CompletedProcess(args=["dmesg"], returncode=0, stdout="", stderr=""),
            subprocess.CompletedProcess(
                args=["dmesg"], returncode=0, stdout="\n".join(burst_lines) + "\n", stderr=""
            ),
        ])
        monkeypatch.setattr(usb_env_mod.subprocess, "run", lambda *_a, **_kw: next(burst_calls))
        out_burst = tmp_path / "out_burst"
        rep_burst = run_probe(
            power_mode="direct-otg",
            duration_sec=0.5,
            out_dir=out_burst,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(sysfs),
            power_supply_root=str(tmp_path / "no_ps"),
            rtl_test_bin=str(ok_stub),
            use_libusb=False,
            check_dmesg=True,
        )
        assert rep_burst["overall_status"] == "FAIL"
        assert rep_burst["checks"]["otg_vbus"]["new_dmesg_usb_warning_count"] == 25
        assert len(rep_burst["checks"]["otg_vbus"]["new_dmesg_usb_warnings"]) == 20
        assert rep_burst["checks"]["otg_vbus"]["new_dmesg_usb_warnings"][-1].endswith("#24")
        assert len(rep_burst["checks"]["otg_vbus"]["post"]["dmesg_usb_warnings"]) == 20
        assert rep_burst["checks"]["otg_vbus"]["post"]["dmesg_usb_warning_count"] == 25
        assert evaluate_gate_1(out_burst)["status"] == "FAIL"

    def test_run_rtl_test_probe_fails_on_early_exit_with_zero_returncode(
        self, tmp_path: Path
    ) -> None:
        early_stub = _write_exec_script(
            tmp_path / "early_zero_rtl_test.py",
            """
import sys
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 2048000 S/s.", flush=True)
print("real sample rate: 2048000 current PPM: 0 cumulative PPM: 0", flush=True)
sys.exit(0)
""",
        )
        res = run_rtl_test_probe(
            duration_sec=2.0,
            sample_rate=2048000,
            rtl_test_bin=str(early_stub),
        )
        assert res["early_exit"] is True
        assert res["returncode"] == 0
        assert res["status"] == "FAIL"
        assert "exited early with code 0" in res["reason"]

    def test_probe_permission_denied_fails_closed(self, tmp_path: Path) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o400)  # read-only, not writable
        out_dir = tmp_path / "out"
        report = run_probe(
            power_mode="direct-otg",
            duration_sec=0.5,
            out_dir=out_dir,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(tmp_path / "no_sys"),
            power_supply_root=str(tmp_path / "no_ps"),
            use_libusb=False,
            check_dmesg=False,
        )
        assert report["overall_status"] == "FAIL"
        assert report["checks"]["dev_bus_usb_permissions"]["status"] == "FAIL"

    def test_probe_rtl_test_drains_over_128kib_without_deadlock(self, tmp_path: Path) -> None:
        stub = _write_exec_script(
            tmp_path / "chatty_rtl_test.py",
            """
import signal, sys, time
running = True
def stop(*_):
    global running
    running = False
signal.signal(signal.SIGINT, stop)
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 2048000 S/s.", flush=True)
# Emit > 128 KiB immediately, exceeding the 64 KiB Linux pipe buffer
chunk = "real sample rate: 2048005 current PPM: 2 cumulative PPM: 2 " + ("x" * 100)
for _ in range(1200):
    print(chunk, flush=True)
while running:
    time.sleep(0.02)
print("real sample rate: 2048010 current PPM: 3 cumulative PPM: 3", flush=True)
""",
        )
        t0 = time.monotonic()
        res = run_rtl_test_probe(
            duration_sec=0.6,
            sample_rate=2048000,
            rtl_test_bin=str(stub),
        )
        elapsed_wall = time.monotonic() - t0
        assert elapsed_wall < 5.0
        assert res["status"] == "PASS"
        assert res["metrics"]["tuner"] == "Rafael Micro R820T"
        assert res["metrics"]["ppm_offset"] == 3.0
        assert res["metrics"]["ppm_samples_count"] == 1201
        assert len(res["raw_tail"]) == 25

    def test_probe_rss_breach_downgrades_status_and_exit_code(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch
    ) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        sysfs = _create_fake_sysfs_rtl(tmp_path, bus=1, dev=2)
        stub = _write_exec_script(
            tmp_path / "ok_rtl_test.py",
            """
import signal, time
running = True
def stop(*_):
    global running
    running = False
signal.signal(signal.SIGINT, stop)
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 2048000 S/s.", flush=True)
while running:
    time.sleep(0.02)
print("real sample rate: 2048000 current PPM: 1 cumulative PPM: 1", flush=True)
""",
        )
        monkeypatch.setattr(
            probe_mod,
            "sample_pipeline_rss",
            lambda **_kw: {
                "ts": "2026-12-20T00:00:00Z",
                "production_rss_mb": 300.0,
                "lab_rss_mb": 120.0,
                "total_rss_mb": 420.0,
                "mem_available_mb": 1000.0,
                "process_count": 2,
                "processes": [],
            },
        )
        out_dir = tmp_path / "out"
        report = run_probe(
            power_mode="powered-y-cable",
            duration_sec=0.5,
            out_dir=out_dir,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(sysfs),
            power_supply_root=str(tmp_path / "no_ps"),
            rtl_test_bin=str(stub),
            use_libusb=False,
            check_dmesg=False,
        )
        assert report["checks"]["rtl_test"]["status"] == "PASS"
        assert report["checks"]["rss_budget"]["status"] == "FAIL"
        assert report["overall_status"] == "FAIL"
        assert "RSS budget" in report["overall_reason"]

        # PARTIAL (--skip-rtl-test) should also downgrade to FAIL on RSS breach
        report_partial = run_probe(
            power_mode="powered-y-cable",
            duration_sec=0.5,
            out_dir=tmp_path / "out_partial",
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(sysfs),
            power_supply_root=str(tmp_path / "no_ps"),
            skip_rtl_test=True,
            use_libusb=False,
            check_dmesg=False,
        )
        assert report_partial["overall_status"] == "FAIL"

        # main() must return exit code 1 when RSS budget is breached
        monkeypatch.setattr(probe_mod, "run_probe", lambda **_kw: report)
        rc = probe_mod.main(["--out-dir", str(out_dir)])
        assert rc == 1

    def test_probe_unreadable_usb_node_without_sysfs_fails_closed(self, tmp_path: Path) -> None:
        if os.geteuid() == 0:
            self.skipTest("root can read 0o000 nodes")
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o000)
        try:
            report = run_probe(
                power_mode="direct-otg",
                duration_sec=0.5,
                out_dir=tmp_path / "out_no_sys",
                dev_bus_usb_root=str(usbfs),
                sys_usb_root=str(tmp_path / "no_sys"),
                power_supply_root=str(tmp_path / "no_ps"),
                use_libusb=False,
                check_dmesg=False,
            )
            assert report["checks"]["dev_bus_usb_permissions"]["status"] == "FAIL"
            assert report["overall_status"] == "FAIL"
            assert report["checks"]["rtl_test"]["status"] == "FAIL"

            # When /sys/bus/usb/devices IS visible and no RTL dongle is present, stay STANDBY
            sysfs_other = tmp_path / "sys_other"
            hub = sysfs_other / "1-0"
            hub.mkdir(parents=True)
            (hub / "idVendor").write_text("1d6b\n")
            (hub / "idProduct").write_text("0002\n")
            report_sys = run_probe(
                power_mode="direct-otg",
                duration_sec=0.5,
                out_dir=tmp_path / "out_with_sys",
                dev_bus_usb_root=str(usbfs),
                sys_usb_root=str(sysfs_other),
                power_supply_root=str(tmp_path / "no_ps"),
                use_libusb=False,
                check_dmesg=False,
            )
            assert report_sys["overall_status"] == STATE_STANDBY
        finally:
            os.chmod(usbfs / "001" / "002", 0o600)

    def test_probe_direct_sample_loss_fails_and_prints_full_metrics(
        self, tmp_path: Path, capsys: _StdlibCapsys
    ) -> None:
        stub = _write_exec_script(
            tmp_path / "sample_loss_rtl_test.py",
            """
import signal, time
running = True
def stop(*_):
    global running
    running = False
signal.signal(signal.SIGINT, stop)
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 2048000 S/s.", flush=True)
print("10000000 samples lost", flush=True)
while running:
    time.sleep(0.02)
print("real sample rate: 2048000 current PPM: 1 cumulative PPM: 1", flush=True)
""",
        )
        res = run_rtl_test_probe(
            duration_sec=0.5,
            sample_rate=2048000,
            rtl_test_bin=str(stub),
        )
        assert res["status"] == "FAIL"
        assert res["metrics"]["total_lost_bytes"] == 0
        assert res["metrics"]["total_lost_samples"] == 10000000
        assert res["metrics"]["sample_loss_pct"] is not None
        assert res["metrics"]["sample_loss_pct"] > 0.5
        assert "10000000 samples" in res["reason"]
        assert "0 bytes" in res["reason"]
        assert f"{res['metrics']['sample_loss_pct']}%" in res["reason"]

        probe_mod._print_summary(
            {
                "overall_status": "FAIL",
                "overall_reason": res["reason"],
                "power_mode": "powered-y-cable",
                "rtl_devices": [{"vid_pid": "0bda:2838"}],
                "checks": {
                    "otg_vbus": {"status": "FAIL"},
                    "dev_bus_usb_permissions": {"status": "PASS", "reason": "ok"},
                    "sysfs_usb_visibility": {"status": "PASS"},
                    "libusb_enumeration": {"status": "PASS"},
                    "rtl_test": res,
                    "rss_budget": {"status": "PASS", "peak_total_rss_mb": 120.0, "budget_mb": 350.0},
                },
                "report_file": str(tmp_path / "probe.json"),
            }
        )
        out = capsys.readouterr().out
        assert "lost_bytes=0" in out
        assert "lost_samples=10000000" in out
        assert f"sample_loss_pct={res['metrics']['sample_loss_pct']}" in out

    def test_probe_direct_sample_loss_with_none_pct_fails_closed(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch
    ) -> None:
        stub = _write_exec_script(
            tmp_path / "instant_loss_rtl_test.py",
            """
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 2048000 S/s.", flush=True)
print("50 samples lost", flush=True)
""",
        )
        # Freeze monotonic clock so elapsed_sec == 0.0 and sample_loss_pct is None.
        monkeypatch.setattr(probe_mod.time, "monotonic", lambda: 100.0)
        res = run_rtl_test_probe(
            duration_sec=0.5,
            sample_rate=2048000,
            rtl_test_bin=str(stub),
        )
        assert res["status"] == "FAIL"
        assert res["metrics"]["total_lost_samples"] == 50
        assert res["metrics"]["sample_loss_pct"] is None
        assert "50 samples" in res["reason"]
        assert "0 bytes" in res["reason"]
        assert "None%" in res["reason"]

    def test_probe_exceeded_max_lost_bytes_fails_even_below_loss_pct(
        self, tmp_path: Path
    ) -> None:
        stub = _write_exec_script(
            tmp_path / "byte_loss_cap_rtl_test.py",
            """
import signal, time
running = True
def stop(*_):
    global running
    running = False
signal.signal(signal.SIGINT, stop)
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 20000000 S/s.", flush=True)
print("lost at least 75000 bytes", flush=True)
while running:
    time.sleep(0.02)
print("real sample rate: 20000000 current PPM: 1 cumulative PPM: 1", flush=True)
""",
        )
        res = run_rtl_test_probe(
            duration_sec=0.5,
            sample_rate=20000000,
            rtl_test_bin=str(stub),
        )
        assert res["early_exit"] is False
        assert res["metrics"]["total_lost_bytes"] == 75000
        assert res["metrics"]["total_lost_bytes"] > DEFAULT_MAX_LOST_BYTES
        assert res["metrics"]["sample_loss_pct"] is not None
        assert res["metrics"]["sample_loss_pct"] <= DEFAULT_MAX_LOSS_PCT
        assert res["status"] == "FAIL"
        assert "75000 bytes" in res["reason"]

    def test_probe_max_lost_bytes_zero_fails_on_any_byte_loss(
        self, tmp_path: Path
    ) -> None:
        stub = _write_exec_script(
            tmp_path / "zero_byte_cap_rtl_test.py",
            """
import signal, time
running = True
def stop(*_):
    global running
    running = False
signal.signal(signal.SIGINT, stop)
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 20000000 S/s.", flush=True)
print("lost at least 16384 bytes", flush=True)
while running:
    time.sleep(0.02)
print("real sample rate: 20000000 current PPM: 1 cumulative PPM: 1", flush=True)
""",
        )
        res = run_rtl_test_probe(
            duration_sec=0.5,
            sample_rate=20000000,
            rtl_test_bin=str(stub),
            max_lost_bytes=0,
        )
        assert res["early_exit"] is False
        assert res["metrics"]["total_lost_bytes"] == 16384
        assert res["metrics"]["sample_loss_pct"] is not None
        assert res["metrics"]["sample_loss_pct"] <= DEFAULT_MAX_LOSS_PCT
        assert res["status"] == "FAIL"
        assert "16384 bytes" in res["reason"]

    def test_probe_byte_loss_within_caps_passes(self, tmp_path: Path) -> None:
        stub = _write_exec_script(
            tmp_path / "small_byte_loss_rtl_test.py",
            """
import signal, time
running = True
def stop(*_):
    global running
    running = False
signal.signal(signal.SIGINT, stop)
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 2048000 S/s.", flush=True)
print("lost at least 4096 bytes", flush=True)
while running:
    time.sleep(0.02)
print("real sample rate: 2048000 current PPM: 1 cumulative PPM: 1", flush=True)
""",
        )
        res = run_rtl_test_probe(
            duration_sec=0.5,
            sample_rate=2048000,
            rtl_test_bin=str(stub),
        )
        assert res["early_exit"] is False
        assert res["metrics"]["total_lost_bytes"] == 4096
        assert res["metrics"]["total_lost_bytes"] <= DEFAULT_MAX_LOST_BYTES
        assert res["metrics"]["sample_loss_pct"] is not None
        assert res["metrics"]["sample_loss_pct"] <= DEFAULT_MAX_LOSS_PCT
        assert res["status"] == "PASS"

    def test_probe_early_exit_zero_returncode_fails(self, tmp_path: Path) -> None:
        stub = _write_exec_script(
            tmp_path / "early_exit_zero_rtl_test.py",
            """
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 2048000 S/s.", flush=True)
print("real sample rate: 2048000 current PPM: 1 cumulative PPM: 1", flush=True)
""",
        )
        res = run_rtl_test_probe(
            duration_sec=0.5,
            sample_rate=2048000,
            rtl_test_bin=str(stub),
        )
        assert res["early_exit"] is True
        assert res["returncode"] == 0
        assert res["status"] == "FAIL"
        assert "exited early with code 0" in res["reason"]

    def test_parse_rtl_test_stalled_output_leaves_sample_loss_pct_none(self) -> None:
        stalled = (
            "Found 1 device(s):\n"
            "Using device 0: Generic RTL2832U OEM\n"
            "Found Rafael Micro R820T tuner\n"
            "Sampling at 2048000 S/s.\n"
        )
        m = parse_rtl_test_output(stalled, requested_sample_rate=2048000, elapsed_sec=60.0)
        assert m["tuner"] == "Rafael Micro R820T"
        assert m["sampling_rate_hz"] == 2048000
        assert m["real_sample_rate_last_hz"] is None
        assert m["ppm_samples_count"] == 0
        assert m["ppm_offset"] is None
        assert m["sample_loss_pct"] is None

        zero_rate = stalled + "real sample rate: 0\n"
        m_zero = parse_rtl_test_output(zero_rate, requested_sample_rate=2048000, elapsed_sec=60.0)
        assert m_zero["real_sample_rate_last_hz"] == 0
        assert m_zero["sample_loss_pct"] is None

    def test_probe_stalled_sigint_ignoring_stub_fails_and_blocks_gate1(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch
    ) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        sysfs = _create_fake_sysfs_rtl(tmp_path, bus=1, dev=2)
        stalled_stub = _write_exec_script(
            tmp_path / "stalled_rtl_test.py",
            """
import signal, time
signal.signal(signal.SIGINT, signal.SIG_IGN)
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 2048000 S/s.", flush=True)
while True:
    time.sleep(0.1)
""",
        )
        monkeypatch.setattr(
            usb_env_mod.subprocess,
            "run",
            lambda *_a, **_kw: subprocess.CompletedProcess(args=["dmesg"], returncode=0, stdout="", stderr=""),
        )
        out_dir = tmp_path / "out_stalled"
        report = run_probe(
            power_mode="powered-y-cable",
            duration_sec=0.5,
            out_dir=out_dir,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(sysfs),
            power_supply_root=str(tmp_path / "no_ps"),
            rtl_test_bin=str(stalled_stub),
            use_libusb=False,
            check_dmesg=True,
        )
        rtl = report["checks"]["rtl_test"]
        assert rtl["status"] == "FAIL"
        assert rtl["early_exit"] is False
        assert rtl["teardown_escalated"] is True
        assert rtl["returncode"] == -int(signal.SIGTERM)
        assert rtl["metrics"]["sample_loss_pct"] is None
        assert "SIGTERM" in rtl["reason"]
        assert "no bulk-transfer telemetry observed" in rtl["reason"]
        assert report["overall_status"] == "FAIL"

        g1 = evaluate_gate_1(out_dir)
        assert g1["status"] == "FAIL"
        assert "rtl_test status=FAIL" in g1["reason"]
        assert "sample_loss_pct is invalid (None)" in g1["reason"]

    def test_probe_sample_rate_mismatch_and_missing_rate_fail(self, tmp_path: Path) -> None:
        mismatch_stub = _write_exec_script(
            tmp_path / "mismatch_rate_rtl_test.py",
            """
import signal, time
running = True
def stop(*_):
    global running
    running = False
signal.signal(signal.SIGINT, stop)
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 1024000 S/s.", flush=True)
while running:
    time.sleep(0.02)
print("real sample rate: 1024000 current PPM: 1 cumulative PPM: 1", flush=True)
""",
        )
        res_mismatch = run_rtl_test_probe(
            duration_sec=0.5,
            sample_rate=2048000,
            rtl_test_bin=str(mismatch_stub),
        )
        assert res_mismatch["status"] == "FAIL"
        assert "sampling rate mismatch: observed 1024000 S/s (requested 2048000 S/s)" in res_mismatch["reason"]

        no_rate_stub = _write_exec_script(
            tmp_path / "no_rate_rtl_test.py",
            """
import signal, time
running = True
def stop(*_):
    global running
    running = False
signal.signal(signal.SIGINT, stop)
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
while running:
    time.sleep(0.02)
print("real sample rate: 2048000 current PPM: 1 cumulative PPM: 1", flush=True)
""",
        )
        res_no_rate = run_rtl_test_probe(
            duration_sec=0.5,
            sample_rate=2048000,
            rtl_test_bin=str(no_rate_stub),
        )
        assert res_no_rate["status"] == "FAIL"
        assert "sampling rate not confirmed" in res_no_rate["reason"]

    def test_probe_unexpected_returncode_fails_and_sigint_exit_passes(self, tmp_path: Path) -> None:
        sigint_default_stub = _write_exec_script(
            tmp_path / "sigint_default_rtl_test.py",
            """
import signal, time
signal.signal(signal.SIGINT, signal.SIG_DFL)
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 2048000 S/s.", flush=True)
print("real sample rate: 2048004 current PPM: 2 cumulative PPM: 2", flush=True)
while True:
    time.sleep(0.05)
""",
        )
        res_sigint = run_rtl_test_probe(
            duration_sec=0.5,
            sample_rate=2048000,
            rtl_test_bin=str(sigint_default_stub),
        )
        assert res_sigint["status"] == "PASS"
        assert res_sigint["teardown_escalated"] is False
        assert res_sigint["returncode"] == -int(signal.SIGINT)

        bad_rc_stub = _write_exec_script(
            tmp_path / "bad_rc_rtl_test.py",
            """
import signal, sys, time
running = True
def stop(*_):
    global running
    running = False
signal.signal(signal.SIGINT, stop)
print("Found 1 device(s):", flush=True)
print("Using device 0: Generic RTL2832U OEM", flush=True)
print("Found Rafael Micro R820T tuner", flush=True)
print("Sampling at 2048000 S/s.", flush=True)
while running:
    time.sleep(0.02)
print("real sample rate: 2048000 current PPM: 1 cumulative PPM: 1", flush=True)
sys.exit(1)
""",
        )
        res_bad_rc = run_rtl_test_probe(
            duration_sec=0.5,
            sample_rate=2048000,
            rtl_test_bin=str(bad_rc_stub),
        )
        assert res_bad_rc["status"] == "FAIL"
        assert res_bad_rc["teardown_escalated"] is False
        assert res_bad_rc["returncode"] == 1
        assert "unexpected code 1" in res_bad_rc["reason"]


class TestCapture(_StdlibFixtureTestCase):
    def test_parsers_and_offline_commands(self) -> None:
        ism_line = '{"time":"2026-12-17 12:00:00","model":"Acurite-Tower","id":1234,"channel":"A","temperature_C":21.5,"rssi":-12.3}'
        ism = parse_ism433_line(ism_line)
        assert ism is not None
        assert ism["mode"] == "ism433"
        assert ism["source"] == "rtl_433"
        assert ism["model"] == "Acurite-Tower"
        assert parse_ism433_line("not json") is None

        # Valid 112-bit DF17 ADS-B Extended Squitter AVR line
        avr_line = "*8D4840D6202CC371C32CE0576098;"
        adsb = parse_adsb1090_avr_line(avr_line)
        assert adsb is not None
        assert adsb["mode"] == "adsb1090"
        assert adsb["df"] == 17
        assert adsb["icao"] == "4840D6"
        assert adsb["bits"] == 112
        assert parse_adsb1090_avr_line("garbage") is None

        cmd_adsb = build_capture_command("adsb1090", "/usr/bin/dump1090")
        assert "--net" not in cmd_adsb
        assert "--raw" in cmd_adsb

    def test_backoff_capped_exponential(self) -> None:
        seq = [compute_backoff_delay(i, base_sec=2.0, cap_sec=10.0) for i in range(1, 6)]
        assert seq == [2.0, 4.0, 8.0, 10.0, 10.0]

    def test_capture_no_dongle_reports_standby_zero_frames(self, tmp_path: Path) -> None:
        empty_usbfs = tmp_path / "empty_usbfs"
        empty_usbfs.mkdir()
        out_dir = tmp_path / "out"
        runner = RtlCaptureRunner(
            mode="ism433",
            out_dir=out_dir,
            dev_bus_usb_root=str(empty_usbfs),
            sys_usb_root=str(tmp_path / "no_sys"),
            use_libusb=False,
        )
        res = runner.run(once=True)
        assert res["state"] == STATE_STANDBY
        assert res["reason"] == "NO_DONGLE_ATTACHED"
        assert res["frames_captured"] == 0
        assert list(out_dir.glob("capture_*.jsonl")) == []
        status = json.loads((out_dir / "status.json").read_text())
        assert status["state"] == STATE_STANDBY
        assert status["frames_captured"] == 0

    def test_capture_ism433_and_self_healing_disconnect_backoff(self, tmp_path: Path) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        # Stub emits one authentic JSON line then simulates USB disconnect via stderr + non-zero exit
        stub = _write_exec_script(
            tmp_path / "fake_rtl_433.py",
            """
import sys
print('{"time":"2026-12-17 12:00:01","model":"Oregon-THGR122N","id":42,"rssi":-9.5}', flush=True)
print("LIBUSB_ERROR_NO_DEVICE: USB device disconnected", file=sys.stderr, flush=True)
sys.exit(1)
""",
        )
        out_dir = tmp_path / "out"
        sleeps = []
        runner = RtlCaptureRunner(
            mode="ism433",
            out_dir=out_dir,
            binary=str(stub),
            backoff_base_sec=1.0,
            backoff_cap_sec=3.0,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(tmp_path / "no_sys"),
            use_libusb=False,
            sleep_fn=lambda s: sleeps.append(s),
        )
        res = runner.run(max_cycles=3)
        assert res["state"] == STATE_STANDBY
        assert res["disconnect_count"] == 3
        assert res["frames_captured"] == 3
        assert res["backoff_history"] == [1.0, 2.0, 3.0]
        assert sleeps == [1.0, 2.0]

        # Disconnect events logged separately from RF frame JSONL
        events = [json.loads(l) for l in (out_dir / "events.jsonl").read_text().splitlines()]
        assert len(events) == 3
        assert all(e["event"] == "usb_disconnect" for e in events)

        capture_files = list(out_dir.glob("capture_ism433_*.jsonl"))
        assert len(capture_files) >= 1

    def test_capture_rss_ceiling_blocks_launch(self, tmp_path: Path) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        stub = _write_exec_script(tmp_path / "fake_dump1090.py", "print('*8D4840D6202CC371C32CE0576098;')\n")
        out_dir = tmp_path / "out"
        runner = RtlCaptureRunner(
            mode="adsb1090",
            out_dir=out_dir,
            binary=str(stub),
            rss_ceiling_mb=340.0,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(tmp_path / "no_sys"),
            use_libusb=False,
            rss_fn=lambda _pids: {"total_rss_mb": 345.0},
        )
        res = runner.run(once=True)
        assert res["state"] == STATE_STANDBY
        assert res["reason"].startswith("RSS_BUDGET_EXCEEDED")
        assert res["frames_captured"] == 0

    def test_capture_mid_session_rss_breach_halts_without_retry(self, tmp_path: Path) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        spawn_log = tmp_path / "spawns.log"
        stub = _write_exec_script(
            tmp_path / "slow_rtl_433.py",
            f"""
import time
with open({str(spawn_log)!r}, "a", encoding="utf-8") as fh:
    fh.write("spawn\\n")
time.sleep(5.0)
""",
        )
        out_dir = tmp_path / "out"
        sleeps: list[float] = []

        def rss_fn(extra_pids):
            # Preflight (no child PIDs) stays below ceiling; in-session breaches ceiling
            return {"total_rss_mb": 345.0 if extra_pids else 120.0}

        runner = RtlCaptureRunner(
            mode="ism433",
            out_dir=out_dir,
            binary=str(stub),
            rss_ceiling_mb=340.0,
            rss_check_interval_sec=0.05,
            backoff_base_sec=1.0,
            backoff_cap_sec=3.0,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(tmp_path / "no_sys"),
            use_libusb=False,
            rss_fn=rss_fn,
            sleep_fn=lambda s: sleeps.append(s),
        )
        res = runner.run(max_cycles=3, max_session_sec=2.0)
        assert res["state"] == STATE_STANDBY
        assert res["reason"] == "RSS_BUDGET_EXCEEDED:345.0MB"
        assert res["backoff_history"] == []
        assert res["disconnect_count"] == 0
        assert sleeps == []
        assert spawn_log.read_text(encoding="utf-8").splitlines() == ["spawn"]

        events = [json.loads(l) for l in (out_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        assert len(events) == 1
        assert events[0]["event"] == "rss_budget_exceeded"
        assert events[0]["total_rss_mb"] == 345.0

        status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
        assert status["state"] == STATE_STANDBY
        assert status["reason"] == "RSS_BUDGET_EXCEEDED:345.0MB"
        assert status["total_rss_mb"] == 345.0

    def test_capture_rss_breach_with_unknown_rss_omits_none_mb(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch
    ) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        stub = _write_exec_script(tmp_path / "noop_rtl_433.py", "pass\n")
        out_dir = tmp_path / "out"
        runner = RtlCaptureRunner(
            mode="ism433",
            out_dir=out_dir,
            binary=str(stub),
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(tmp_path / "no_sys"),
            use_libusb=False,
            rss_fn=lambda _pids: {"total_rss_mb": 100.0},
        )

        def fake_session(**_kwargs):
            runner.last_rss_mb = None
            return "RSS_BUDGET_EXCEEDED", "rss ceiling exceeded"

        monkeypatch.setattr(runner, "_run_capture_session", fake_session)
        res = runner.run(max_cycles=3)
        assert res["state"] == STATE_STANDBY
        assert res["reason"] == "RSS_BUDGET_EXCEEDED"
        assert res["backoff_history"] == []

    def test_capture_negative_device_index_rejected_in_preflight(self, tmp_path: Path) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        spawn_marker = tmp_path / "should_not_spawn"
        stub = _write_exec_script(
            tmp_path / "fail_if_spawned.py",
            f"open({str(spawn_marker)!r}, 'w').write('spawned')\n",
        )
        out_dir = tmp_path / "out"
        with self.assertRaisesRegex(ValueError, "device_index"):
            RtlCaptureRunner(
                mode="ism433",
                device_index=-1,
                out_dir=out_dir,
                binary=str(stub),
                dev_bus_usb_root=str(usbfs),
                sys_usb_root=str(tmp_path / "no_sys"),
                use_libusb=False,
                rss_fn=lambda _pids: {"total_rss_mb": 100.0},
            )
        assert not spawn_marker.exists()

        runner = RtlCaptureRunner(
            mode="ism433",
            device_index=0,
            out_dir=out_dir,
            binary=str(stub),
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(tmp_path / "no_sys"),
            use_libusb=False,
            rss_fn=lambda _pids: {"total_rss_mb": 100.0},
        )
        runner.device_index = -1
        res = runner.run(once=True)
        assert res["state"] == STATE_STANDBY
        assert res["reason"] == "DEVICE_INDEX_-1_UNAVAILABLE"
        assert res["frames_captured"] == 0
        assert not spawn_marker.exists()
        status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
        assert status["state"] == STATE_STANDBY
        assert status["reason"] == "DEVICE_INDEX_-1_UNAVAILABLE"

    def test_capture_half_closed_pipe_bounds_select_calls(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch
    ) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        stub = _write_exec_script(
            tmp_path / "half_closed.py",
            """
import os, sys, time
# Close stderr immediately while keeping stdout open and idle
os.close(2)
time.sleep(0.5)
""",
        )
        real_select = select.select
        select_calls = 0

        def counting_select(*args, **kwargs):
            nonlocal select_calls
            select_calls += 1
            return real_select(*args, **kwargs)

        monkeypatch.setattr(capture_mod.select, "select", counting_select)
        runner = RtlCaptureRunner(
            mode="ism433",
            out_dir=tmp_path / "out",
            binary=str(stub),
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(tmp_path / "no_sys"),
            use_libusb=False,
        )
        res = runner.run(once=True, max_session_sec=0.6)
        assert res["state"] == STATE_STANDBY
        assert select_calls < 25

    def test_capture_partial_line_without_newline_nonblocking_and_flushed(self, tmp_path: Path) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        stub = _write_exec_script(
            tmp_path / "partial_line.py",
            """
import sys, time
# Write a partial frame without newline, pause, then finish without trailing newline
sys.stdout.write('{"time":"2026-12-20 00:00:00","model":"Acurite-Tower",')
sys.stdout.flush()
time.sleep(0.15)
sys.stdout.write('"id":99,"rssi":-11.0}')
sys.stdout.flush()
""",
        )
        out_dir = tmp_path / "out"
        runner = RtlCaptureRunner(
            mode="ism433",
            out_dir=out_dir,
            binary=str(stub),
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(tmp_path / "no_sys"),
            use_libusb=False,
        )
        res = runner.run(once=True, max_session_sec=2.0)
        assert res["frames_captured"] == 1
        capture_files = list(out_dir.glob("capture_ism433_*.jsonl"))
        assert len(capture_files) == 1
        rec = json.loads(capture_files[0].read_text().strip())
        assert rec["model"] == "Acurite-Tower"
        assert rec["id"] == 99

    def test_capture_unreadable_usb_node_without_sysfs_fails_closed(self, tmp_path: Path) -> None:
        if os.geteuid() == 0:
            self.skipTest("root can read 0o000 nodes")
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o000)
        try:
            runner = RtlCaptureRunner(
                mode="ism433",
                out_dir=tmp_path / "out_no_sys",
                dev_bus_usb_root=str(usbfs),
                sys_usb_root=str(tmp_path / "no_sys"),
                use_libusb=False,
            )
            res = runner.run(once=True)
            assert res["state"] == STATE_STANDBY
            assert res["reason"] == "USB_PERMISSION_DENIED:/dev/bus/usb"

            # With visible /sys showing only a non-RTL device, keep reporting NO_DONGLE_ATTACHED
            sysfs_other = tmp_path / "sys_other"
            hub = sysfs_other / "1-0"
            hub.mkdir(parents=True)
            (hub / "idVendor").write_text("1d6b\n")
            (hub / "idProduct").write_text("0002\n")
            runner_sys = RtlCaptureRunner(
                mode="ism433",
                out_dir=tmp_path / "out_with_sys",
                dev_bus_usb_root=str(usbfs),
                sys_usb_root=str(sysfs_other),
                use_libusb=False,
            )
            res_sys = runner_sys.run(once=True)
            assert res_sys["state"] == STATE_STANDBY
            assert res_sys["reason"] == "NO_DONGLE_ATTACHED"
        finally:
            os.chmod(usbfs / "001" / "002", 0o600)

    def test_capture_live_rotation_within_budget(self, tmp_path: Path) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        # Emit frames steadily while the child stays alive so the live select loop writes them.
        stub = _write_exec_script(
            tmp_path / "fake_rtl_433_live_rotate.py",
            """
import json, time
for seq in range(1, 21):
    frame = {
        "time": "2026-12-17 12:00:00",
        "model": "Acurite-Tower",
        "id": seq,
        "channel": "A",
        "rssi": -10.0,
        "pad": "x" * 60,
    }
    print(json.dumps(frame), flush=True)
    time.sleep(0.015)
time.sleep(0.1)
""",
        )
        out_dir = tmp_path / "out"
        budget = 1500
        runner = RtlCaptureRunner(
            mode="ism433",
            out_dir=out_dir,
            binary=str(stub),
            max_output_bytes=budget,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(tmp_path / "no_sys"),
            use_libusb=False,
        )
        res = runner.run(once=True)
        assert res["frames_captured"] == 20
        assert res["output_file"] is not None

        output_path = Path(res["output_file"])
        backup_1 = Path(f"{output_path}.1")
        backup_2 = Path(f"{output_path}.2")
        backup_3 = Path(f"{output_path}.3")
        assert output_path.is_file()
        assert backup_1.is_file()
        assert not backup_3.exists()

        retained_files = [p for p in (output_path, backup_1, backup_2) if p.is_file()]
        total_bytes = sum(p.stat().st_size for p in retained_files)
        assert total_bytes <= budget

        active_records = [json.loads(l) for l in output_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        all_retained_ids = [
            json.loads(l)["id"]
            for p in retained_files
            for l in p.read_text(encoding="utf-8").splitlines()
            if l.strip()
        ]
        # Newest frame must be preserved in active file; oldest frame must have been rotated out.
        assert active_records[-1]["id"] == 20
        assert 1 not in all_retained_ids

        status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
        assert status["frames_captured"] == 20
        events = [json.loads(l) for l in (out_dir / "events.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        assert len(events) == 1
        assert events[0]["event"] == "process_exited"

    def test_capture_post_exit_drain_rotation_within_budget(self, tmp_path: Path) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        # Write a full burst exceeding budget and exit immediately so post-exit drain processes the backlog.
        stub = _write_exec_script(
            tmp_path / "fake_rtl_433_drain_rotate.py",
            """
import json, sys
lines = []
for seq in range(1, 26):
    frame = {
        "time": "2026-12-17 12:00:00",
        "model": "Oregon-THGR122N",
        "id": seq,
        "channel": "B",
        "rssi": -11.5,
        "pad": "y" * 60,
    }
    lines.append(json.dumps(frame) + "\\n")
sys.stdout.write("".join(lines))
sys.stdout.flush()
sys.exit(0)
""",
        )
        out_dir = tmp_path / "out"
        budget = 1500
        runner = RtlCaptureRunner(
            mode="ism433",
            out_dir=out_dir,
            binary=str(stub),
            max_output_bytes=budget,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(tmp_path / "no_sys"),
            use_libusb=False,
        )
        res = runner.run(once=True)
        assert res["frames_captured"] == 25
        assert res["output_file"] is not None

        output_path = Path(res["output_file"])
        backup_1 = Path(f"{output_path}.1")
        backup_2 = Path(f"{output_path}.2")
        backup_3 = Path(f"{output_path}.3")
        assert output_path.is_file()
        assert backup_1.is_file()
        assert not backup_3.exists()

        retained_files = [p for p in (output_path, backup_1, backup_2) if p.is_file()]
        total_bytes = sum(p.stat().st_size for p in retained_files)
        assert total_bytes <= budget

        active_records = [json.loads(l) for l in output_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        all_retained_ids = [
            json.loads(l)["id"]
            for p in retained_files
            for l in p.read_text(encoding="utf-8").splitlines()
            if l.strip()
        ]
        # Newest drained frame must be preserved; oldest frames must have been rotated out.
        assert active_records[-1]["id"] == 25
        assert 1 not in all_retained_ids

        status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
        assert status["frames_captured"] == 25
        events = [json.loads(l) for l in (out_dir / "events.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        assert len(events) == 1
        assert events[0]["event"] == "process_exited"

    def test_capture_multi_session_disconnect_churn_stays_within_budget(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch
    ) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        seq_file = tmp_path / "session_seq.txt"
        seq_file.write_text("0", encoding="utf-8")
        # Each session writes 8 frames (~1.6 KiB raw, > budget) then simulates a USB disconnect.
        stub = _write_exec_script(
            tmp_path / "fake_rtl_433_churn.py",
            f"""
import json, sys
from pathlib import Path

seq_path = Path({str(seq_file)!r})
session_num = int(seq_path.read_text(encoding="utf-8").strip()) + 1
seq_path.write_text(str(session_num), encoding="utf-8")

for idx in range(1, 9):
    frame = {{
        "time": "2026-12-21 12:00:00",
        "model": "Acurite-Tower",
        "id": session_num * 100 + idx,
        "channel": "A",
        "rssi": -10.5,
        "pad": "z" * 50,
    }}
    print(json.dumps(frame), flush=True)
print("LIBUSB_ERROR_NO_DEVICE: USB device disconnected", file=sys.stderr, flush=True)
sys.exit(1)
""",
        )

        out_dir = tmp_path / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        # Unrelated mode file must never be pruned by ism433 runner.
        other_mode_file = out_dir / "capture_adsb1090_20261221T000000Z.jsonl"
        other_mode_file.write_text('{"mode":"adsb1090"}\n', encoding="utf-8")

        # Advance UTC slug across sessions: sessions 1, 2, 3 get distinct timestamps,
        # while session 4 intentionally reuses session 3's timestamp (same-second reconnect).
        slugs = iter(
            [
                "20261221T120001Z",
                "20261221T120002Z",
                "20261221T120003Z",
                "20261221T120003Z",
            ]
        )
        real_strftime = capture_mod.time.strftime

        def fake_strftime(fmt: str, t=None) -> str:
            if fmt == "%Y%m%dT%H%M%SZ":
                return next(slugs)
            return real_strftime(fmt, t) if t is not None else real_strftime(fmt)

        monkeypatch.setattr(capture_mod.time, "strftime", fake_strftime)

        budget = 1500
        runner = RtlCaptureRunner(
            mode="ism433",
            out_dir=out_dir,
            binary=str(stub),
            max_output_bytes=budget,
            backoff_base_sec=0.5,
            backoff_cap_sec=1.0,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(tmp_path / "no_sys"),
            use_libusb=False,
            sleep_fn=lambda _s: None,
        )
        res = runner.run(max_cycles=4)
        assert res["disconnect_count"] == 4
        assert res["frames_captured"] == 32

        ism_files = sorted(out_dir.glob("capture_ism433_*.jsonl*"))
        assert ism_files
        total_ism_bytes = sum(p.stat().st_size for p in ism_files)
        assert total_ism_bytes <= budget

        # Oldest session must have been pruned; newest session's last frame must be present.
        assert list(out_dir.glob("capture_ism433_20261221T120001Z.jsonl*")) == []
        active_path = Path(res["output_file"])
        assert active_path.is_file()
        active_records = [
            json.loads(line)
            for line in active_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert active_records[-1]["id"] == 408

        # Unrelated mode file and events.jsonl must remain intact.
        assert other_mode_file.is_file()
        events = [
            json.loads(line)
            for line in (out_dir / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(events) == 4

    def test_capture_sigterm_wakes_standby_and_backoff_promptly_and_releases_lock(
        self, tmp_path: Path
    ) -> None:
        # 1. Standby sleep: run real capture.py CLI with long poll interval, send SIGTERM.
        standby_out = tmp_path / "standby_out"
        standby_lock = standby_out / "rtl_sdr_capture.lock"
        standby_proc = subprocess.Popen(
            [
                sys.executable,
                str(LAB_DIR / "capture.py"),
                "--out-dir",
                str(standby_out),
                "--poll-interval",
                "15.0",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            # Wait until status.json is written (runner is now in standby sleep).
            deadline = time.monotonic() + 5.0
            while not (standby_out / "status.json").is_file() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert (standby_out / "status.json").is_file()

            t0 = time.monotonic()
            standby_proc.send_signal(signal.SIGTERM)
            rc = standby_proc.wait(timeout=3.0)
            elapsed = time.monotonic() - t0
            assert rc == 0
            assert elapsed < 2.0
        finally:
            if standby_proc.poll() is None:
                standby_proc.kill()
                standby_proc.wait(timeout=2.0)

        # Lockfile must be released immediately after clean exit.
        lock_check = LabInstanceLock(standby_lock)
        lock_res = lock_check.try_acquire()
        assert lock_res.acquired is True
        lock_check.release()

        # 2. Backoff sleep: simulate USB disconnect into a 15s backoff, then send SIGTERM.
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        disconnect_stub = _write_exec_script(
            tmp_path / "fake_disconnect.py",
            """
import sys
print("LIBUSB_ERROR_NO_DEVICE: USB device disconnected", file=sys.stderr, flush=True)
sys.exit(1)
""",
        )
        backoff_out = tmp_path / "backoff_out"
        backoff_lock = backoff_out / "rtl_sdr_capture.lock"
        driver_script = _write_exec_script(
            tmp_path / "run_backoff_driver.py",
            f"""
import signal, sys
from pathlib import Path
sys.path.insert(0, {str(REPO_ROOT)!r})
from deck.lab.rtl_sdr.capture import RtlCaptureRunner

runner = RtlCaptureRunner(
    mode="ism433",
    out_dir=Path({str(backoff_out)!r}),
    binary={str(disconnect_stub)!r},
    backoff_base_sec=15.0,
    backoff_cap_sec=60.0,
    dev_bus_usb_root={str(usbfs)!r},
    sys_usb_root={str(tmp_path / "no_sys")!r},
    use_libusb=False,
)
signal.signal(signal.SIGTERM, lambda _s, _f: runner.request_stop())
runner.run()
""",
        )
        backoff_proc = subprocess.Popen(
            [sys.executable, str(driver_script)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            # Wait until events.jsonl records the disconnect (runner is now in 15s backoff sleep).
            deadline = time.monotonic() + 5.0
            while not (backoff_out / "events.jsonl").is_file() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert (backoff_out / "events.jsonl").is_file()
            time.sleep(0.05)

            t0 = time.monotonic()
            backoff_proc.send_signal(signal.SIGTERM)
            rc = backoff_proc.wait(timeout=3.0)
            elapsed = time.monotonic() - t0
            assert rc == 0
            assert elapsed < 2.0
        finally:
            if backoff_proc.poll() is None:
                backoff_proc.kill()
                backoff_proc.wait(timeout=2.0)

        lock_check2 = LabInstanceLock(backoff_lock)
        lock_res2 = lock_check2.try_acquire()
        assert lock_res2.acquired is True
        lock_check2.release()

    def test_capture_sigterm_during_active_capture_reaps_child_once_nonblocking(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch
    ) -> None:
        usbfs = _create_fake_usbfs_rtl(tmp_path, bus=1, dev=2, mode=0o600)
        # Child prints one frame then stays alive until SIGTERM, pausing 0.15s before exiting
        # to prove request_stop() does NOT block waiting for the child.
        stub = _write_exec_script(
            tmp_path / "slow_exit_rtl.py",
            """
import signal, sys, time

stopping = False
def _on_term(_s, _f):
    global stopping
    stopping = True

signal.signal(signal.SIGTERM, _on_term)
print('{"time":"2026-12-21 12:00:00","model":"Acurite-Tower","id":7,"rssi":-8.0}', flush=True)
while not stopping:
    time.sleep(0.02)
time.sleep(0.15)
sys.exit(0)
""",
        )

        reap_threads = []
        real_reap = capture_mod._reap_subprocess_cleanly

        def spy_reap(proc, grace_sec: float = 3.0) -> int:
            reap_threads.append(threading.current_thread().ident)
            return real_reap(proc, grace_sec=grace_sec)

        monkeypatch.setattr(capture_mod, "_reap_subprocess_cleanly", spy_reap)

        out_dir = tmp_path / "out"
        runner = RtlCaptureRunner(
            mode="ism433",
            out_dir=out_dir,
            binary=str(stub),
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(tmp_path / "no_sys"),
            use_libusb=False,
        )

        # Edge case: calling request_stop before run() is safe and guarded.
        runner.request_stop()
        assert runner.stop_requested is True
        runner.stop_requested = False

        main_tid = threading.current_thread().ident
        stop_call_durations: list[float] = []

        def _send_sigterm() -> None:
            deadline = time.monotonic() + 5.0
            while runner.frames_captured < 1 and time.monotonic() < deadline:
                time.sleep(0.02)
            t0 = time.monotonic()
            os.kill(os.getpid(), signal.SIGTERM)
            stop_call_durations.append(time.monotonic() - t0)

        prev_handler = signal.getsignal(signal.SIGTERM)
        handler_durations: list[float] = []

        def _sig_handler(_signum: int, _frame) -> None:
            t0 = time.monotonic()
            # Repeated calls must also remain non-blocking.
            runner.request_stop()
            runner.request_stop()
            handler_durations.append(time.monotonic() - t0)

        signal.signal(signal.SIGTERM, _sig_handler)
        stopper = threading.Thread(target=_send_sigterm, daemon=True)
        try:
            stopper.start()
            res = runner.run(max_session_sec=10.0)
            stopper.join(timeout=2.0)
        finally:
            signal.signal(signal.SIGTERM, prev_handler)

        assert res["state"] == STATE_STANDBY
        assert res["reason"] == "STOPPED"
        assert res["frames_captured"] == 1
        assert handler_durations and handler_durations[0] < 0.05
        # Child must be reaped exactly once, on the main thread (inside finally).
        assert reap_threads == [main_tid]
        assert runner.active_proc is None

        # Edge case: calling request_stop after run() closes the wakeup pipe must not raise.
        runner.request_stop()


class TestSoakAndGates(_StdlibFixtureTestCase):
    def test_gates_block_production_until_all_three_pass(self, tmp_path: Path) -> None:
        out_dir = tmp_path / "out"
        out_dir.mkdir()

        # Initially all pending -> Gate 4 blocked
        res0 = evaluate_all_gates(out_dir)
        assert res0["graduation_ready"] is False
        assert res0["gates"][3]["status"] == "BLOCKED"

        # Write passing Gate 1 (>= 60s), Gate 2 (>= 1 real frame), Gate 3 (20m soak < 350 MB, 0 OOM)
        (out_dir / "latest_probe.json").write_text(
            json.dumps({
                "overall_status": "PASS",
                "power_mode": "powered-y-cable",
                "checks": {
                    "dev_bus_usb_permissions": {"status": "PASS"},
                    "otg_vbus": {
                        "status": "PASS",
                        "usb_reset_detected": False,
                        "dmesg_accessible": True,
                        "new_dmesg_usb_warning_count": 0,
                        "new_dmesg_usb_warnings": [],
                    },
                    "rtl_test": {
                        "status": "PASS",
                        "elapsed_sec": 62.5,
                        "metrics": {"tuner": "Rafael Micro R820T", "ppm_offset": 2.0},
                    },
                    "rss_budget": {
                        "status": "PASS",
                        "budget_mb": 350.0,
                        "peak_total_rss_mb": 140.0,
                    },
                },
            })
        )
        (out_dir / "capture_adsb1090_20261217T000000Z.jsonl").write_text(
            json.dumps({
                "ts": "2026-12-17T00:00:05Z",
                "mode": "adsb1090",
                "source": "dump1090",
                "df": 17,
                "icao": "4840D6",
                "raw_hex": "8D4840D6202CC371C32CE0576098",
            }) + "\n"
        )
        sim_clock = [0.0]
        soak_report = run_soak(
            samples_count=21,
            interval_sec=60.0,
            out_dir=out_dir,
            sample_fn=lambda: {
                "ts": "2026-12-17T00:00:00Z",
                "production_rss_mb": 110.0,
                "lab_rss_mb": 22.0,
                "total_rss_mb": 132.0,
                "mem_available_mb": 2200.0,
                "process_count": 6,
                "tracked_pids": {
                    "deck_server.py": [101],
                    "rf_collector.py": [102],
                    "lte_watch.py": [103],
                },
            },
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            sleep_fn=lambda s: sim_clock.__setitem__(0, sim_clock[0] + s),
            monotonic_fn=lambda: sim_clock[0],
        )
        assert soak_report["status"] == "PASS"

        res1 = evaluate_all_gates(out_dir)
        assert res1["graduation_ready"] is True
        assert [g["status"] for g in res1["gates"]] == ["PASS", "PASS", "PASS", "READY"]

    def test_gate1_rejects_short_probe_and_gate3_rejects_rss_breach(self, tmp_path: Path) -> None:
        out_dir = tmp_path / "out"
        out_dir.mkdir()
        (out_dir / "latest_probe.json").write_text(
            json.dumps({
                "overall_status": "PASS",
                "power_mode": "direct-otg",
                "checks": {
                    "dev_bus_usb_permissions": {"status": "PASS"},
                    "otg_vbus": {"status": "PASS", "usb_reset_detected": False},
                    "rtl_test": {"status": "PASS", "elapsed_sec": 15.0, "metrics": {}},
                },
            })
        )
        (out_dir / "latest_soak.json").write_text(
            json.dumps({
                "status": "FAIL",
                "peak_total_rss_mb": 362.0,
                "duration_nominal_sec": 1200.0,
                "new_oom_events": [],
            })
        )
        res = evaluate_all_gates(out_dir)
        assert res["graduation_ready"] is False
        assert res["gates"][0]["status"] == "FAIL"
        assert res["gates"][2]["status"] == "FAIL"
        assert res["gates"][3]["status"] == "BLOCKED"

    def test_gate1_fails_on_probe_rss_budget_breach(self, tmp_path: Path) -> None:
        out_dir = tmp_path / "out"
        out_dir.mkdir()
        (out_dir / "latest_probe.json").write_text(
            json.dumps({
                "overall_status": "FAIL",
                "power_mode": "powered-y-cable",
                "checks": {
                    "dev_bus_usb_permissions": {"status": "PASS"},
                    "otg_vbus": {
                        "status": "PASS",
                        "usb_reset_detected": False,
                        "dmesg_accessible": True,
                    },
                    "rtl_test": {"status": "PASS", "elapsed_sec": 62.0, "metrics": {}},
                    "rss_budget": {
                        "status": "FAIL",
                        "budget_mb": 350.0,
                        "peak_total_rss_mb": 420.0,
                    },
                },
            })
        )
        g1 = evaluate_gate_1(out_dir)
        assert g1["status"] == "FAIL"
        assert "RSS budget" in g1["reason"]

    def test_soak_unreadable_dmesg_returns_inconclusive_and_blocks_gate3(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch, capsys: _StdlibCapsys
    ) -> None:
        healthy_sample = lambda: {
            "ts": "2026-12-21T00:00:00Z",
            "production_rss_mb": 100.0,
            "lab_rss_mb": 20.0,
            "total_rss_mb": 120.0,
            "mem_available_mb": 2000.0,
            "process_count": 4,
        }

        # Case 1: both pre and post dmesg inaccessible
        out1 = tmp_path / "out_unreadable"
        report1 = run_soak(
            samples_count=21,
            interval_sec=60.0,
            out_dir=out1,
            sample_fn=healthy_sample,
            oom_fn=lambda: {"accessible": False, "oom_events": []},
            sleep_fn=lambda _s: None,
        )
        assert report1["status"] == "INCONCLUSIVE"
        assert report1["dmesg_accessible"] is False
        assert "dmesg" in report1["reason"]
        g3 = evaluate_gate_3(out1)
        assert g3["status"] == "FAIL"
        assert "INCONCLUSIVE" in g3["reason"]

        # Case 2: pre accessible, post inaccessible
        oom_calls = iter([
            {"accessible": True, "oom_events": [], "oom_count": 0},
            {"accessible": False, "oom_events": [], "oom_count": 0},
        ])
        out2 = tmp_path / "out_post_unreadable"
        report2 = run_soak(
            samples_count=2,
            interval_sec=1.0,
            out_dir=out2,
            sample_fn=healthy_sample,
            oom_fn=lambda: next(oom_calls),
            sleep_fn=lambda _s: None,
        )
        assert report2["status"] == "INCONCLUSIVE"
        assert report2["dmesg_accessible"] is False

        # CLI main prints peak_lab, dmesg_accessible, reason and exits non-zero
        monkeypatch.setattr(soak_mod, "run_soak", lambda **_kw: report1)
        rc = soak_mod.main(["--out-dir", str(out1)])
        assert rc == 1
        cli_out = capsys.readouterr().out
        assert "status=INCONCLUSIVE" in cli_out
        assert "peak_lab=20.0MB" in cli_out
        assert "dmesg_accessible=False" in cli_out
        assert "dmesg" in cli_out

    def test_soak_idle_run_zero_lab_rss_returns_inconclusive_and_rss_breach_stays_fail(
        self, tmp_path: Path
    ) -> None:
        out_idle = tmp_path / "out_idle"
        report_idle = run_soak(
            samples_count=21,
            interval_sec=60.0,
            out_dir=out_idle,
            sample_fn=lambda: {
                "ts": "2026-12-21T00:00:00Z",
                "production_rss_mb": 100.0,
                "lab_rss_mb": 0.0,
                "total_rss_mb": 100.0,
                "mem_available_mb": 2000.0,
                "process_count": 0,
            },
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            sleep_fn=lambda _s: None,
        )
        assert report_idle["status"] == "INCONCLUSIVE"
        assert report_idle["peak_lab_rss_mb"] == 0.0
        assert "peak_lab_rss_mb=0.0" in report_idle["reason"]
        assert evaluate_gate_3(out_idle)["status"] == "FAIL"

        # RSS budget breach must still report FAIL even when dmesg is unreadable and lab RSS is 0.0
        out_breach = tmp_path / "out_breach"
        report_breach = run_soak(
            samples_count=2,
            interval_sec=1.0,
            out_dir=out_breach,
            rss_budget_mb=350.0,
            sample_fn=lambda: {
                "ts": "2026-12-21T00:00:00Z",
                "production_rss_mb": 360.0,
                "lab_rss_mb": 0.0,
                "total_rss_mb": 360.0,
                "mem_available_mb": 500.0,
                "process_count": 1,
            },
            oom_fn=lambda: {"accessible": False, "oom_events": []},
            sleep_fn=lambda _s: None,
        )
        assert report_breach["status"] == "FAIL"
        assert "360.0 MB" in report_breach["reason"]

    def test_soak_oom_multiset_repeated_lines_and_over_20_burst(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch
    ) -> None:
        # _check_dmesg_oom must return all matches and oom_count without slicing to 20
        dmesg_lines = [f"[100.{i}] Out of memory: Killed process {i} (rtl_433)" for i in range(25)]
        monkeypatch.setattr(
            soak_mod.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(
                args=["dmesg"], returncode=0, stdout="\n".join(dmesg_lines) + "\n", stderr=""
            ),
        )
        oom_res = soak_mod._check_dmesg_oom()
        assert oom_res["accessible"] is True
        assert oom_res["oom_count"] == 25
        assert len(oom_res["oom_events"]) == 25

        healthy_sample = lambda: {
            "ts": "2026-12-21T00:00:00Z",
            "production_rss_mb": 100.0,
            "lab_rss_mb": 25.0,
            "total_rss_mb": 125.0,
            "mem_available_mb": 2000.0,
            "process_count": 3,
        }

        # Repeated identical OOM lines must be detected via Counter multiset delta
        dup_line = "Out of memory: Killed process 42 (rtl_433)"
        oom_dup_calls = iter([
            {"accessible": True, "oom_events": [dup_line]},
            {"accessible": True, "oom_events": [dup_line, dup_line, dup_line]},
        ])
        report_dup = run_soak(
            samples_count=2,
            interval_sec=1.0,
            out_dir=tmp_path / "out_dup",
            sample_fn=healthy_sample,
            oom_fn=lambda: next(oom_dup_calls),
            sleep_fn=lambda _s: None,
        )
        assert report_dup["status"] == "FAIL"
        assert report_dup["new_oom_count"] == 2
        assert report_dup["new_oom_events"] == [dup_line, dup_line]

        # Burst of >20 new OOM lines: exact new_oom_count, bounded new_oom_events in JSON
        burst_events = [f"oom-killer invoked #{i}" for i in range(25)]
        oom_burst_calls = iter([
            {"accessible": True, "oom_events": [], "oom_count": 0},
            {"accessible": True, "oom_events": burst_events, "oom_count": 25},
        ])
        out_burst = tmp_path / "out_burst"
        report_burst = run_soak(
            samples_count=21,
            interval_sec=60.0,
            out_dir=out_burst,
            sample_fn=healthy_sample,
            oom_fn=lambda: next(oom_burst_calls),
            sleep_fn=lambda _s: None,
        )
        assert report_burst["status"] == "FAIL"
        assert report_burst["new_oom_count"] == 25
        assert len(report_burst["new_oom_events"]) == 20
        assert report_burst["new_oom_events"][-1] == "oom-killer invoked #24"
        assert evaluate_gate_3(out_burst)["status"] == "FAIL"

    def test_soak_stable_daemon_pids_pass_soak_and_gate3(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch, capsys: _StdlibCapsys
    ) -> None:
        out_dir = tmp_path / "out_stable_pids"
        sample_payload = {
            "ts": "2026-12-21T00:00:00Z",
            "production_rss_mb": 115.0,
            "lab_rss_mb": 22.0,
            "total_rss_mb": 137.0,
            "mem_available_mb": 2100.0,
            "process_count": 4,
            "processes": [
                {"pid": 101, "role": "production", "rss_kb": 40960, "cmdline": "python3 /root/deck/deck_server.py"},
                {"pid": 102, "role": "production", "rss_kb": 35840, "cmdline": "python3 /root/deck/rf_collector.py"},
                {"pid": 103, "role": "production", "rss_kb": 40960, "cmdline": "python3 /root/deck/lte_watch.py"},
                {"pid": 201, "role": "lab", "rss_kb": 22528, "cmdline": "rtl_433 -F json"},
            ],
        }
        sim_clock = [0.0]
        report = run_soak(
            samples_count=21,
            interval_sec=60.0,
            out_dir=out_dir,
            sample_fn=lambda: sample_payload,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            sleep_fn=lambda s: sim_clock.__setitem__(0, sim_clock[0] + s),
            monotonic_fn=lambda: sim_clock[0],
        )
        assert report["status"] == "PASS"
        assert report["production_restarts"] == {
            "deck_server.py": 0,
            "rf_collector.py": 0,
            "lte_watch.py": 0,
        }
        assert report["restarted_processes"] == []
        assert report["samples"][0]["tracked_pids"] == {
            "deck_server.py": [101],
            "rf_collector.py": [102],
            "lte_watch.py": [103],
        }

        g3 = evaluate_gate_3(out_dir)
        assert g3["status"] == "PASS"
        assert g3["production_restarts"] == 0
        assert "0 production restarts" in g3["reason"]

        monkeypatch.setattr(soak_mod, "run_soak", lambda **_kw: report)
        rc = soak_mod.main(["--out-dir", str(out_dir)])
        assert rc == 0
        cli_out = capsys.readouterr().out
        assert "status=PASS" in cli_out
        assert "restarts=0" in cli_out

    def test_soak_mid_run_daemon_restarts_fail_soak_and_gate3(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch, capsys: _StdlibCapsys
    ) -> None:
        out_dir = tmp_path / "out_restarts"
        call_idx = 0

        def sample_with_mid_soak_restarts() -> dict:
            nonlocal call_idx
            call_idx += 1
            if call_idx <= 10:
                procs = [
                    {"pid": 101, "role": "production", "rss_kb": 40960, "cmdline": "python3 /root/deck/deck_server.py"},
                    {"pid": 102, "role": "production", "rss_kb": 35840, "cmdline": "python3 /root/deck/rf_collector.py"},
                    {"pid": 103, "role": "production", "rss_kb": 40960, "cmdline": "python3 /root/deck/lte_watch.py"},
                    {"pid": 201, "role": "lab", "rss_kb": 22528, "cmdline": "rtl_433 -F json"},
                ]
            else:
                procs = [
                    {"pid": 1101, "role": "production", "rss_kb": 40960, "cmdline": "python3 /root/deck/deck_server.py"},
                    {"pid": 1102, "role": "production", "rss_kb": 35840, "cmdline": "python3 /root/deck/rf_collector.py"},
                    {"pid": 1103, "role": "production", "rss_kb": 40960, "cmdline": "python3 /root/deck/lte_watch.py"},
                    {"pid": 201, "role": "lab", "rss_kb": 22528, "cmdline": "rtl_433 -F json"},
                ]
            return {
                "ts": f"2026-12-21T00:{call_idx:02d}:00Z",
                "production_rss_mb": 115.0,
                "lab_rss_mb": 22.0,
                "total_rss_mb": 137.0,
                "mem_available_mb": 2100.0,
                "process_count": len(procs),
                "processes": procs,
            }

        report = run_soak(
            samples_count=21,
            interval_sec=60.0,
            out_dir=out_dir,
            sample_fn=sample_with_mid_soak_restarts,
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            sleep_fn=lambda _s: None,
        )
        assert report["status"] == "FAIL"
        assert report["production_restarts"] == {
            "deck_server.py": 1,
            "rf_collector.py": 1,
            "lte_watch.py": 1,
        }
        assert report["restarted_processes"] == [
            "deck_server.py",
            "rf_collector.py",
            "lte_watch.py",
        ]
        assert "3 production daemon restart(s)" in report["reason"]

        g3 = evaluate_gate_3(out_dir)
        assert g3["status"] == "FAIL"
        assert g3["production_restarts"] == 3
        assert "production restarts 3 > allowed 0" in g3["reason"]

        monkeypatch.setattr(soak_mod, "run_soak", lambda **_kw: report)
        rc = soak_mod.main(["--out-dir", str(out_dir)])
        assert rc == 1
        cli_out = capsys.readouterr().out
        assert "status=FAIL" in cli_out
        assert "restarts=3" in cli_out

    def test_soak_transient_disappearance_followed_by_new_pid_counts_as_restart(
        self, tmp_path: Path
    ) -> None:
        out_dir = tmp_path / "out_transient"
        seq = iter([
            {
                "ts": "2026-12-21T00:00:00Z",
                "production_rss_mb": 100.0,
                "lab_rss_mb": 20.0,
                "total_rss_mb": 120.0,
                "mem_available_mb": 2000.0,
                "process_count": 3,
                "processes": [
                    {"pid": 500, "role": "production", "rss_kb": 40960, "cmdline": "python3 /root/deck/deck_server.py"},
                    {"pid": 501, "role": "production", "rss_kb": 30720, "cmdline": "python3 /root/deck/rf_collector.py"},
                    {"pid": 502, "role": "production", "rss_kb": 30720, "cmdline": "python3 /root/deck/lte_watch.py"},
                ],
            },
            # Intermediate sample where deck_server.py is transiently absent
            {
                "ts": "2026-12-21T00:01:00Z",
                "production_rss_mb": 60.0,
                "lab_rss_mb": 20.0,
                "total_rss_mb": 80.0,
                "mem_available_mb": 2040.0,
                "process_count": 2,
                "processes": [
                    {"pid": 501, "role": "production", "rss_kb": 30720, "cmdline": "python3 /root/deck/rf_collector.py"},
                    {"pid": 502, "role": "production", "rss_kb": 30720, "cmdline": "python3 /root/deck/lte_watch.py"},
                ],
            },
            # deck_server.py returns with a new PID (600) -> must count as a restart
            {
                "ts": "2026-12-21T00:02:00Z",
                "production_rss_mb": 100.0,
                "lab_rss_mb": 20.0,
                "total_rss_mb": 120.0,
                "mem_available_mb": 2000.0,
                "process_count": 3,
                "processes": [
                    {"pid": 600, "role": "production", "rss_kb": 40960, "cmdline": "python3 /root/deck/deck_server.py"},
                    {"pid": 501, "role": "production", "rss_kb": 30720, "cmdline": "python3 /root/deck/rf_collector.py"},
                    {"pid": 502, "role": "production", "rss_kb": 30720, "cmdline": "python3 /root/deck/lte_watch.py"},
                ],
            },
        ])
        report = run_soak(
            samples_count=3,
            interval_sec=600.0,
            out_dir=out_dir,
            sample_fn=lambda: next(seq),
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            sleep_fn=lambda _s: None,
        )
        assert report["status"] == "FAIL"
        assert report["production_restarts"] == {
            "deck_server.py": 1,
            "rf_collector.py": 0,
            "lte_watch.py": 0,
        }
        assert report["restarted_processes"] == ["deck_server.py"]
        assert report["samples"][1]["tracked_pids"]["deck_server.py"] == []
        assert report["samples"][2]["tracked_pids"]["deck_server.py"] == [600]
        assert evaluate_gate_3(out_dir)["status"] == "FAIL"

    def test_gate3_fails_closed_on_legacy_soak_report_without_restart_telemetry(
        self, tmp_path: Path
    ) -> None:
        out_dir = tmp_path / "out_legacy"
        out_dir.mkdir()
        (out_dir / "latest_soak.json").write_text(
            json.dumps({
                "status": "PASS",
                "peak_total_rss_mb": 132.0,
                "duration_nominal_sec": 1200.0,
                "elapsed_sec": 1200.5,
                "new_oom_events": [],
            })
        )
        g3 = evaluate_gate_3(out_dir)
        assert g3["status"] == "FAIL"
        assert g3["production_restarts"] is None
        assert "production restart telemetry is missing" in g3["reason"]

    def test_gate3_rejects_short_elapsed_soak_even_with_nominal_1200(
        self, tmp_path: Path
    ) -> None:
        out_dir = tmp_path / "out_short_elapsed"
        out_dir.mkdir()
        (out_dir / "latest_soak.json").write_text(
            json.dumps({
                "status": "PASS",
                "peak_total_rss_mb": 132.0,
                "duration_nominal_sec": 1200.0,
                "elapsed_sec": 0.5,
                "new_oom_events": [],
                "production_restarts": 0,
            })
        )
        g3 = evaluate_gate_3(out_dir)
        assert g3["status"] == "FAIL"
        assert "0.5s < required 1200.0s" in g3["reason"]

    def test_soak_restart_failure_takes_precedence_over_inconclusive(
        self, tmp_path: Path
    ) -> None:
        out_dir = tmp_path / "out_restart_vs_inconclusive"
        seq = iter([
            {
                "ts": "2026-12-21T00:00:00Z",
                "production_rss_mb": 100.0,
                "lab_rss_mb": 0.0,
                "total_rss_mb": 100.0,
                "mem_available_mb": 2000.0,
                "process_count": 1,
                "tracked_pids": {"deck_server.py": [100], "rf_collector.py": [101], "lte_watch.py": [102]},
            },
            {
                "ts": "2026-12-21T00:01:00Z",
                "production_rss_mb": 100.0,
                "lab_rss_mb": 0.0,
                "total_rss_mb": 100.0,
                "mem_available_mb": 2000.0,
                "process_count": 1,
                "tracked_pids": {"deck_server.py": [100], "rf_collector.py": [101], "lte_watch.py": [999]},
            },
        ])
        report = run_soak(
            samples_count=2,
            interval_sec=60.0,
            out_dir=out_dir,
            sample_fn=lambda: next(seq),
            oom_fn=lambda: {"accessible": False, "oom_events": []},
            sleep_fn=lambda _s: None,
        )
        assert report["status"] == "FAIL"
        assert report["restarted_processes"] == ["lte_watch.py"]
        assert "production daemon restart(s)" in report["reason"]
        assert "dmesg not accessible" in report["reason"]
        assert "peak_lab_rss_mb=0.0" in report["reason"]

    def _valid_probe_payload(self) -> dict:
        return {
            "overall_status": "PASS",
            "power_mode": "powered-y-cable",
            "checks": {
                "dev_bus_usb_permissions": {"status": "PASS"},
                "otg_vbus": {
                    "status": "PASS",
                    "usb_reset_detected": False,
                    "dmesg_accessible": True,
                    "new_dmesg_usb_warning_count": 0,
                    "new_dmesg_usb_warnings": [],
                    "pre": {"dmesg_accessible": True, "dmesg_usb_warning_count": 0, "dmesg_usb_warnings": []},
                    "post": {
                        "dmesg_accessible": True,
                        "dmesg_usb_warning_count": 0,
                        "dmesg_usb_warnings": [],
                        "new_dmesg_usb_warning_count": 0,
                        "new_dmesg_usb_warnings": [],
                    },
                },
                "rtl_test": {
                    "status": "PASS",
                    "elapsed_sec": 62.5,
                    "metrics": {"tuner": "Rafael Micro R820T", "ppm_offset": 2.0},
                },
                "rss_budget": {
                    "status": "PASS",
                    "budget_mb": 350.0,
                    "peak_total_rss_mb": 140.0,
                },
            },
        }

    def test_gate1_rejects_missing_or_false_dmesg_accessible_and_new_warnings(
        self, tmp_path: Path
    ) -> None:
        out_dir = tmp_path / "out"
        out_dir.mkdir()

        # Baseline valid payload passes Gate 1
        (out_dir / "latest_probe.json").write_text(json.dumps(self._valid_probe_payload()))
        assert evaluate_gate_1(out_dir)["status"] == "PASS"

        # Missing or false dmesg_accessible on otg_vbus, pre, or post fails closed
        dmesg_cases = [
            lambda p: p["checks"]["otg_vbus"].pop("dmesg_accessible"),
            lambda p: p["checks"]["otg_vbus"].__setitem__("dmesg_accessible", False),
            lambda p: p["checks"]["otg_vbus"].__setitem__("dmesg_accessible", "yes"),
            lambda p: p["checks"]["otg_vbus"]["pre"].__setitem__("dmesg_accessible", False),
            lambda p: p["checks"]["otg_vbus"]["pre"].pop("dmesg_accessible"),
            lambda p: p["checks"]["otg_vbus"]["post"].__setitem__("dmesg_accessible", False),
            lambda p: p["checks"]["otg_vbus"]["post"].pop("dmesg_accessible"),
            lambda p: p["checks"]["otg_vbus"].__setitem__("post", "malformed"),
        ]
        for mutate in dmesg_cases:
            payload = self._valid_probe_payload()
            mutate(payload)
            (out_dir / "latest_probe.json").write_text(json.dumps(payload))
            g1 = evaluate_gate_1(out_dir)
            assert g1["status"] == "FAIL"

        # Non-zero warning counts or non-empty warning lists on otg_vbus or post fail closed
        warning_cases = [
            lambda p: p["checks"]["otg_vbus"].__setitem__("new_dmesg_usb_warning_count", 1),
            lambda p: p["checks"]["otg_vbus"].__setitem__("new_dmesg_usb_warning_count", True),
            lambda p: p["checks"]["otg_vbus"].__setitem__("new_dmesg_usb_warning_count", -1),
            lambda p: p["checks"]["otg_vbus"].__setitem__("new_dmesg_usb_warnings", ["over-current"]),
            lambda p: p["checks"]["otg_vbus"].__setitem__("new_dmesg_usb_warnings", "bad"),
            lambda p: p["checks"]["otg_vbus"]["post"].__setitem__("new_dmesg_usb_warning_count", 2),
            lambda p: p["checks"]["otg_vbus"]["post"].__setitem__("new_dmesg_usb_warnings", ["vbus drop"]),
        ]
        for mutate in warning_cases:
            payload = self._valid_probe_payload()
            mutate(payload)
            (out_dir / "latest_probe.json").write_text(json.dumps(payload))
            g1 = evaluate_gate_1(out_dir)
            assert g1["status"] == "FAIL"

    def test_gate1_requires_pass_overall_status_and_preserves_standby(self, tmp_path: Path) -> None:
        out_dir = tmp_path / "out"
        out_dir.mkdir()

        for bad_status in ("FAIL", "PARTIAL", None):
            payload = self._valid_probe_payload()
            payload["overall_status"] = bad_status
            (out_dir / "latest_probe.json").write_text(json.dumps(payload))
            g1 = evaluate_gate_1(out_dir)
            assert g1["status"] == "FAIL", f"expected FAIL for overall_status={bad_status!r}"
            assert "overall_status" in g1["reason"]

        standby_payload = self._valid_probe_payload()
        standby_payload["overall_status"] = "STANDBY"
        standby_payload["checks"]["rtl_test"]["elapsed_sec"] = "not-a-number"
        (out_dir / "latest_probe.json").write_text(json.dumps(standby_payload))
        g1_standby = evaluate_gate_1(out_dir)
        assert g1_standby["status"] == "PENDING"

    def test_gate1_rejects_missing_warn_or_invalid_rss_budget(self, tmp_path: Path) -> None:
        out_dir = tmp_path / "out"
        out_dir.mkdir()

        # Missing rss_budget block fails closed
        missing = self._valid_probe_payload()
        del missing["checks"]["rss_budget"]
        (out_dir / "latest_probe.json").write_text(json.dumps(missing))
        g1 = evaluate_gate_1(out_dir)
        assert g1["status"] == "FAIL"
        assert "RSS budget" in g1["reason"]

        bad_rss_cases = [
            {"status": "WARN", "budget_mb": 350.0, "peak_total_rss_mb": 140.0},
            {"status": "PASS", "budget_mb": 350.0, "peak_total_rss_mb": 350.0},
            {"status": "PASS", "budget_mb": 350.0, "peak_total_rss_mb": 400.0},
            {"status": "PASS", "budget_mb": 350.0, "peak_total_rss_mb": -1.0},
            {"status": "PASS", "budget_mb": 350.0, "peak_total_rss_mb": False},
            {"status": "PASS", "budget_mb": True, "peak_total_rss_mb": 0.5},
            {"status": "PASS", "budget_mb": 350.0, "peak_total_rss_mb": float("nan")},
            {"status": "PASS", "budget_mb": float("inf"), "peak_total_rss_mb": 140.0},
            {"status": "PASS", "peak_total_rss_mb": 140.0},
            "not-a-dict",
        ]
        for rss_case in bad_rss_cases:
            payload = self._valid_probe_payload()
            payload["checks"]["rss_budget"] = rss_case
            (out_dir / "latest_probe.json").write_text(json.dumps(payload))
            g1 = evaluate_gate_1(out_dir)
            assert g1["status"] == "FAIL", f"expected FAIL for rss_budget={rss_case!r}"
            assert "RSS budget" in g1["reason"] or "invalid JSON" in g1["reason"]

    def test_gate1_rejects_malformed_elapsed_sec_without_raising(self, tmp_path: Path) -> None:
        out_dir = tmp_path / "out"
        out_dir.mkdir()

        for bad_elapsed in (True, False, None, "65.0", float("nan"), float("inf"), float("-inf")):
            payload = self._valid_probe_payload()
            payload["checks"]["rtl_test"]["elapsed_sec"] = bad_elapsed
            (out_dir / "latest_probe.json").write_text(json.dumps(payload))
            g1 = evaluate_gate_1(out_dir)
            assert g1["status"] == "FAIL", f"expected FAIL for elapsed_sec={bad_elapsed!r}"
            assert "elapsed_sec" in g1["reason"] or "invalid JSON" in g1["reason"]

    def test_gate1_rejects_excessive_lost_bytes_loss_pct_and_early_exit(
        self, tmp_path: Path
    ) -> None:
        out_dir = tmp_path / "out"
        out_dir.mkdir()

        # Pre-fix artifact with 1 MiB lost bytes over 60s (< 0.5% sample loss) must fail Gate 1.
        mib_loss = self._valid_probe_payload()
        mib_loss["checks"]["rtl_test"]["metrics"]["total_lost_bytes"] = 1048576
        mib_loss["checks"]["rtl_test"]["metrics"]["sample_loss_pct"] = 0.426667
        (out_dir / "latest_probe.json").write_text(json.dumps(mib_loss))
        g1 = evaluate_gate_1(out_dir)
        assert g1["status"] == "FAIL"
        assert "total_lost_bytes" in g1["reason"]

        # Early exit must fail Gate 1 even if probe status claimed PASS.
        early = self._valid_probe_payload()
        early["checks"]["rtl_test"]["early_exit"] = True
        (out_dir / "latest_probe.json").write_text(json.dumps(early))
        g1_early = evaluate_gate_1(out_dir)
        assert g1_early["status"] == "FAIL"
        assert "early" in g1_early["reason"]

        # sample_loss_pct above DEFAULT_MAX_LOSS_PCT must fail Gate 1.
        high_pct = self._valid_probe_payload()
        high_pct["checks"]["rtl_test"]["metrics"]["total_lost_bytes"] = 0
        high_pct["checks"]["rtl_test"]["metrics"]["sample_loss_pct"] = 0.75
        (out_dir / "latest_probe.json").write_text(json.dumps(high_pct))
        g1_pct = evaluate_gate_1(out_dir)
        assert g1_pct["status"] == "FAIL"
        assert "sample_loss_pct" in g1_pct["reason"]

        # Malformed or non-finite loss metrics must fail closed without raising.
        for bad_val in (None, "100", True, False, -1, float("nan"), float("inf"), float("-inf")):
            bad_bytes = self._valid_probe_payload()
            bad_bytes["checks"]["rtl_test"]["metrics"]["total_lost_bytes"] = bad_val
            (out_dir / "latest_probe.json").write_text(json.dumps(bad_bytes))
            g1_bad_b = evaluate_gate_1(out_dir)
            assert g1_bad_b["status"] == "FAIL", f"expected FAIL for total_lost_bytes={bad_val!r}"
            assert "total_lost_bytes" in g1_bad_b["reason"] or "invalid JSON" in g1_bad_b["reason"]

            bad_pct = self._valid_probe_payload()
            bad_pct["checks"]["rtl_test"]["metrics"]["sample_loss_pct"] = bad_val
            (out_dir / "latest_probe.json").write_text(json.dumps(bad_pct))
            g1_bad_p = evaluate_gate_1(out_dir)
            assert g1_bad_p["status"] == "FAIL", f"expected FAIL for sample_loss_pct={bad_val!r}"
            assert "sample_loss_pct" in g1_bad_p["reason"] or "invalid JSON" in g1_bad_p["reason"]

        # Boundary values within caps with early_exit=False must PASS.
        ok = self._valid_probe_payload()
        ok["checks"]["rtl_test"]["early_exit"] = False
        ok["checks"]["rtl_test"]["metrics"]["total_lost_bytes"] = DEFAULT_MAX_LOST_BYTES
        ok["checks"]["rtl_test"]["metrics"]["sample_loss_pct"] = DEFAULT_MAX_LOSS_PCT
        (out_dir / "latest_probe.json").write_text(json.dumps(ok))
        g1_ok = evaluate_gate_1(out_dir)
        assert g1_ok["status"] == "PASS"

    def test_gate2_scans_rotated_jsonl_backups_and_skips_non_numeric_suffixes(
        self, tmp_path: Path
    ) -> None:
        out_dir = tmp_path / "out"
        out_dir.mkdir()

        # Active .jsonl has no valid frames; rotated .jsonl.1 and .jsonl.2 carry valid frames.
        (out_dir / "capture_adsb1090_20261217T000000Z.jsonl").write_text("\n")
        (out_dir / "capture_adsb1090_20261217T000000Z.jsonl.1").write_text(
            json.dumps({
                "mode": "adsb1090",
                "source": "dump1090",
                "raw_hex": "8D4840D6202CC371C32CE0576098",  # 28-char hex
            })
            + "\n"
            + json.dumps({
                "mode": "adsb1090",
                "source": "dump1090",
                "raw_hex": "5d4840d6a1b2c3",  # 14-char hex (lowercase valid)
            })
            + "\n"
        )
        (out_dir / "capture_ism433_20261217T000000Z.jsonl.2").write_text(
            json.dumps({
                "mode": "ism433",
                "source": "rtl_433",
                "frame": {"model": "Acurite-Tower", "id": 1234},
            })
            + "\n"
        )
        # Non-numeric backup suffix and directory matching capture_*.jsonl* must be ignored.
        (out_dir / "capture_ism433_20261217T000000Z.jsonl.tmp").write_text(
            json.dumps({
                "mode": "ism433",
                "source": "rtl_433",
                "frame": {"model": "IgnoredTmp", "id": 9999},
            })
            + "\n"
        )
        (out_dir / "capture_dir.jsonl").mkdir()

        g2 = evaluate_gate_2(out_dir)
        assert g2["status"] == "PASS"
        assert g2["valid_frames"] == 3
        assert g2["adsb1090_frames"] == 2
        assert g2["ism433_frames"] == 1
        assert "capture_ism433_20261217T000000Z.jsonl.tmp" not in g2["files_checked"]
        assert "capture_dir.jsonl" not in g2["files_checked"]
        assert "capture_adsb1090_20261217T000000Z.jsonl.1" in g2["files_checked"]
        assert "capture_ism433_20261217T000000Z.jsonl.2" in g2["files_checked"]

    def test_gate2_rejects_empty_ism433_frames_and_malformed_adsb_raw_hex(
        self, tmp_path: Path
    ) -> None:
        out_dir = tmp_path / "out"
        out_dir.mkdir()

        bad_records = [
            {"mode": "ism433", "source": "rtl_433", "frame": {}},
            {"mode": "ism433", "source": "rtl_433", "frame": None},
            {"mode": "adsb1090", "source": "dump1090", "raw_hex": "not-hex"},
            {"mode": "adsb1090", "source": "dump1090", "raw_hex": "8D4840D6"},
            {"mode": "adsb1090", "source": "dump1090", "raw_hex": "8D4840D6202CC371C32CE0576098\n"},
            {"mode": "adsb1090", "source": "dump1090", "raw_hex": "G" * 28},
            {"mode": "adsb1090", "source": "dump1090", "raw_hex": True},
            {"mode": "adsb1090", "source": "dump1090", "raw_hex": 12345678901234},
        ]
        (out_dir / "capture_mixed_20261217T000000Z.jsonl").write_text(
            "\n".join(json.dumps(rec) for rec in bad_records) + "\n"
        )

        g2 = evaluate_gate_2(out_dir)
        assert g2["status"] == "FAIL"
        assert g2["valid_frames"] == 0

    def test_gate2_rejects_symlinked_capture_files_and_rotated_backups(
        self, tmp_path: Path
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        out_dir = tmp_path / "out"
        out_dir.mkdir()

        ext_ism = outside / "external_ism.jsonl"
        ext_ism.write_text(
            json.dumps({
                "mode": "ism433",
                "source": "rtl_433",
                "frame": {"model": "Acurite-Tower", "id": 4321},
            })
            + "\n",
            encoding="utf-8",
        )
        ext_adsb = outside / "external_adsb.jsonl.1"
        ext_adsb.write_text(
            json.dumps({
                "mode": "adsb1090",
                "source": "dump1090",
                "raw_hex": "8D4840D6202CC371C32CE0576098",
            })
            + "\n",
            encoding="utf-8",
        )

        os.symlink(ext_ism, out_dir / "capture_ism433_20261217T000000Z.jsonl")
        os.symlink(ext_adsb, out_dir / "capture_adsb1090_20261217T000000Z.jsonl.1")

        # Directory containing only symlinked captures must stay PENDING with 0 valid frames.
        g2_only_links = evaluate_gate_2(out_dir)
        assert g2_only_links["status"] == "PENDING"
        assert g2_only_links["valid_frames"] == 0
        assert "files_checked" not in g2_only_links

        # Adding a regular file counts only the regular file and excludes symlinks from files_checked.
        regular_file = out_dir / "capture_ism433_20261217T000100Z.jsonl"
        regular_file.write_text(
            json.dumps({
                "mode": "ism433",
                "source": "rtl_433",
                "frame": {"model": "Oregon-THGR122N", "id": 77},
            })
            + "\n",
            encoding="utf-8",
        )
        g2_mixed = evaluate_gate_2(out_dir)
        assert g2_mixed["status"] == "PASS"
        assert g2_mixed["valid_frames"] == 1
        assert g2_mixed["ism433_frames"] == 1
        assert g2_mixed["adsb1090_frames"] == 0
        assert g2_mixed["files_checked"] == [regular_file.name]

    def test_gate2_skips_fifo_and_handles_open_fstat_toctou_errors(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch
    ) -> None:
        out_dir = tmp_path / "out"
        out_dir.mkdir()

        fifo_path = out_dir / "capture_ism433_fifo.jsonl"
        os.mkfifo(fifo_path)

        t0 = time.monotonic()
        g2_fifo = evaluate_gate_2(out_dir)
        assert time.monotonic() - t0 < 1.0
        assert g2_fifo["status"] == "PENDING"
        assert g2_fifo["valid_frames"] == 0

        # Simulate TOCTOU ELOOP and ENOENT on os.open after lstat discovery succeeds.
        reg = out_dir / "capture_adsb1090_toctou.jsonl"
        reg.write_text(
            json.dumps({
                "mode": "adsb1090",
                "source": "dump1090",
                "raw_hex": "8D4840D6202CC371C32CE0576098",
            })
            + "\n",
            encoding="utf-8",
        )
        for err_code in (errno.ELOOP, errno.ENOENT):
            with unittest.mock.patch.object(
                gates_mod.os,
                "open",
                side_effect=OSError(err_code, os.strerror(err_code)),
            ):
                g2_err = evaluate_gate_2(out_dir)
                assert g2_err["status"] == "PENDING"
                assert g2_err["valid_frames"] == 0

        # Simulate non-regular fstat after os.open: descriptor must be closed and entry skipped.
        closed_fds: list[int] = []
        real_close = os.close

        def _tracking_close(fd: int) -> None:
            closed_fds.append(fd)
            real_close(fd)

        fake_fifo_stat = unittest.mock.Mock(st_mode=stat.S_IFIFO | 0o600)
        monkeypatch.setattr(gates_mod.os, "fstat", lambda _fd: fake_fifo_stat)
        monkeypatch.setattr(gates_mod.os, "close", _tracking_close)
        g2_non_reg = evaluate_gate_2(out_dir)
        assert g2_non_reg["status"] == "PENDING"
        assert g2_non_reg["valid_frames"] == 0
        assert len(closed_fds) == 1

    def test_gate2_enforces_per_file_and_per_line_byte_caps(
        self, tmp_path: Path, monkeypatch: _StdlibMonkeyPatch
    ) -> None:
        out_dir = tmp_path / "out"
        out_dir.mkdir()

        valid_ism = (
            json.dumps({
                "mode": "ism433",
                "source": "rtl_433",
                "frame": {"model": "Acurite-Tower", "id": 1},
            })
            + "\n"
        )
        valid_adsb = (
            json.dumps({
                "mode": "adsb1090",
                "source": "dump1090",
                "raw_hex": "8D4840D6202CC371C32CE0576098",
            })
            + "\n"
        )

        # 1. Per-line byte cap: oversized line (with newline) is discarded; next valid line is parsed.
        oversized_line = (
            json.dumps({
                "mode": "ism433",
                "source": "rtl_433",
                "frame": {"model": "Oversized", "pad": "X" * 600},
            })
            + "\n"
        )
        capture_line_cap = out_dir / "capture_ism433_linecap.jsonl"
        capture_line_cap.write_text(oversized_line + valid_adsb, encoding="utf-8")

        monkeypatch.setattr(gates_mod, "MAX_CAPTURE_LINE_BYTES", 256)
        monkeypatch.setattr(gates_mod, "MAX_CAPTURE_FILE_BYTES", 4096)

        g2_line = evaluate_gate_2(out_dir)
        assert g2_line["status"] == "PASS"
        assert g2_line["valid_frames"] == 1
        assert g2_line["ism433_frames"] == 0
        assert g2_line["adsb1090_frames"] == 1

        # 2. Single oversized line without newline is discarded without passing.
        capture_line_cap.write_text("{" + ("A" * 1024), encoding="utf-8")
        g2_no_nl = evaluate_gate_2(out_dir)
        assert g2_no_nl["status"] == "FAIL"
        assert g2_no_nl["valid_frames"] == 0

        # 3. Per-file byte cap: frame past MAX_CAPTURE_FILE_BYTES is not read.
        padding_lines = ("{}\n" * 100)  # 300 bytes
        capture_line_cap.write_text(valid_ism + padding_lines + valid_adsb, encoding="utf-8")
        monkeypatch.setattr(gates_mod, "MAX_CAPTURE_FILE_BYTES", len(valid_ism.encode("utf-8")) + 128)

        g2_file_cap = evaluate_gate_2(out_dir)
        assert g2_file_cap["status"] == "PASS"
        assert g2_file_cap["valid_frames"] == 1
        assert g2_file_cap["ism433_frames"] == 1
        assert g2_file_cap["adsb1090_frames"] == 0


class TestIsolationAndDirectCli(_StdlibFixtureTestCase):
    def test_production_supervisors_untouched(self) -> None:
        watchdog = (REPO_ROOT / "deck" / "deck_watchdog.sh").read_text(encoding="utf-8")
        boot_sh = (REPO_ROOT / "boot" / "99-deck.sh").read_text(encoding="utf-8")
        assert "rtl_sdr" not in watchdog
        assert "deck/lab" not in watchdog
        assert "rtl_sdr" not in boot_sh

    def test_direct_script_execution_chroot_style(self, tmp_path: Path) -> None:
        out_dir = tmp_path / "cli_out"
        probe_expected_rc = 0 if inspect_dev_bus_usb("/dev/bus/usb")["accessible"] else 1
        for script_args, expected_rc in (
            ([str(LAB_DIR / "probe.py"), "--out-dir", str(out_dir)], probe_expected_rc),
            ([str(LAB_DIR / "capture.py"), "--mode", "ism433", "--once", "--out-dir", str(out_dir)], 0),
            ([str(LAB_DIR / "capture.py"), "--mode", "adsb1090", "--once", "--out-dir", str(out_dir)], 0),
        ):
            proc = subprocess.run(
                [sys.executable, *script_args],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            assert proc.returncode == expected_rc, (
                f"{script_args} returned {proc.returncode} (expected {expected_rc}): "
                f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
            )
            if script_args[0].endswith("probe.py") and expected_rc == 1:
                assert "overall=FAIL" in proc.stdout

        # gates.py returns exit code 1 while graduation gates are not yet passed
        proc_gates = subprocess.run(
            [sys.executable, str(LAB_DIR / "gates.py"), "--out-dir", str(out_dir)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc_gates.returncode == 1
        assert "BLOCKED" in proc_gates.stdout


class TestSoakPidTransitionAndDaemonPresenceRegression(unittest.TestCase):
    """Stdlib unittest-compatible regression tests for soak PID transitions, deaths, and absent daemons."""

    @staticmethod
    def _make_sample(tracked_pids: dict[str, list[int]], idx: int = 0) -> dict[str, object]:
        return {
            "ts": f"2026-12-21T00:{idx:02d}:00Z",
            "production_rss_mb": 110.0,
            "lab_rss_mb": 22.0,
            "total_rss_mb": 132.0,
            "mem_available_mb": 2100.0,
            "process_count": sum(len(pids) for pids in tracked_pids.values()) + 1,
            "tracked_pids": tracked_pids,
        }

    def test_overlapping_pid_restart_fails_soak_and_gate3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out_overlap"
            seq = iter([
                self._make_sample({"deck_server.py": [100], "rf_collector.py": [101], "lte_watch.py": [102]}, 0),
                self._make_sample({"deck_server.py": [100, 200], "rf_collector.py": [101], "lte_watch.py": [102]}, 1),
                self._make_sample({"deck_server.py": [200], "rf_collector.py": [101], "lte_watch.py": [102]}, 2),
            ])
            report = run_soak(
                samples_count=3,
                interval_sec=600.0,
                out_dir=out_dir,
                sample_fn=lambda: next(seq),
                oom_fn=lambda: {"accessible": True, "oom_events": []},
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(report["status"], "FAIL")
            self.assertEqual(
                report["production_restarts"],
                {"deck_server.py": 1, "rf_collector.py": 0, "lte_watch.py": 0},
            )
            self.assertEqual(report["restarted_processes"], ["deck_server.py"])
            self.assertEqual(report["dead_processes"], [])
            self.assertEqual(report["absent_processes"], [])

            g3 = evaluate_gate_3(out_dir)
            self.assertEqual(g3["status"], "FAIL")
            self.assertEqual(g3["production_restarts"], 1)

    def test_split_worker_respawn_fails_soak_and_gate3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out_split"
            seq = iter([
                self._make_sample({"deck_server.py": [100, 101], "rf_collector.py": [200], "lte_watch.py": [300]}, 0),
                self._make_sample({"deck_server.py": [100], "rf_collector.py": [200], "lte_watch.py": [300]}, 1),
                self._make_sample({"deck_server.py": [100, 102], "rf_collector.py": [200], "lte_watch.py": [300]}, 2),
            ])
            report = run_soak(
                samples_count=3,
                interval_sec=600.0,
                out_dir=out_dir,
                sample_fn=lambda: next(seq),
                oom_fn=lambda: {"accessible": True, "oom_events": []},
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(report["status"], "FAIL")
            self.assertEqual(
                report["production_restarts"],
                {"deck_server.py": 1, "rf_collector.py": 0, "lte_watch.py": 0},
            )
            self.assertEqual(report["restarted_processes"], ["deck_server.py"])
            self.assertEqual(report["dead_processes"], [])
            self.assertEqual(report["absent_processes"], [])

            g3 = evaluate_gate_3(out_dir)
            self.assertEqual(g3["status"], "FAIL")
            self.assertEqual(g3["production_restarts"], 1)

    def test_transient_disappearance_and_new_pid_has_no_dead_processes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out_transient_clean"
            seq = iter([
                self._make_sample({"deck_server.py": [500], "rf_collector.py": [501], "lte_watch.py": [502]}, 0),
                self._make_sample({"deck_server.py": [], "rf_collector.py": [501], "lte_watch.py": [502]}, 1),
                self._make_sample({"deck_server.py": [600], "rf_collector.py": [501], "lte_watch.py": [502]}, 2),
            ])
            report = run_soak(
                samples_count=3,
                interval_sec=600.0,
                out_dir=out_dir,
                sample_fn=lambda: next(seq),
                oom_fn=lambda: {"accessible": True, "oom_events": []},
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(report["status"], "FAIL")
            self.assertEqual(report["production_restarts"]["deck_server.py"], 1)
            self.assertEqual(report["dead_processes"], [])
            self.assertEqual(report["absent_processes"], [])
            self.assertEqual(evaluate_gate_3(out_dir)["status"], "FAIL")

    def test_permanent_mid_soak_daemon_death_fails_soak_and_gate3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out_death"
            seq = iter([
                self._make_sample({"deck_server.py": [100], "rf_collector.py": [101], "lte_watch.py": [102, 103]}, 0),
                self._make_sample({"deck_server.py": [100], "rf_collector.py": [], "lte_watch.py": [102]}, 1),
                self._make_sample({"deck_server.py": [100], "rf_collector.py": [], "lte_watch.py": [102]}, 2),
            ])
            report = run_soak(
                samples_count=3,
                interval_sec=600.0,
                out_dir=out_dir,
                sample_fn=lambda: next(seq),
                oom_fn=lambda: {"accessible": True, "oom_events": []},
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(report["status"], "FAIL")
            self.assertEqual(report["dead_processes"], ["rf_collector.py", "lte_watch.py"])
            self.assertEqual(report["absent_processes"], [])
            self.assertIn("rf_collector.py", report["reason"])
            self.assertIn("lte_watch.py", report["reason"])

            persisted = json.loads((out_dir / "latest_soak.json").read_text(encoding="utf-8"))
            self.assertEqual(persisted["dead_processes"], ["rf_collector.py", "lte_watch.py"])
            self.assertEqual(persisted["absent_processes"], [])

            g3 = evaluate_gate_3(out_dir)
            self.assertEqual(g3["status"], "FAIL")

    def test_zero_running_production_daemons_marks_inconclusive_and_fails_gate3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out_absent"
            empty = {"deck_server.py": [], "rf_collector.py": [], "lte_watch.py": []}
            report = run_soak(
                samples_count=3,
                interval_sec=600.0,
                out_dir=out_dir,
                sample_fn=lambda: self._make_sample(empty),
                oom_fn=lambda: {"accessible": True, "oom_events": []},
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(report["status"], "INCONCLUSIVE")
            self.assertEqual(report["dead_processes"], [])
            self.assertEqual(
                report["absent_processes"],
                ["deck_server.py", "rf_collector.py", "lte_watch.py"],
            )
            self.assertIn("never observed", report["reason"])

            persisted = json.loads((out_dir / "latest_soak.json").read_text(encoding="utf-8"))
            self.assertEqual(
                persisted["absent_processes"],
                ["deck_server.py", "rf_collector.py", "lte_watch.py"],
            )

            g3 = evaluate_gate_3(out_dir)
            self.assertEqual(g3["status"], "FAIL")

    def test_single_sample_soak_passes_with_all_daemons_and_inconclusive_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_pass = Path(tmp) / "out_single_pass"
            present = {"deck_server.py": [100], "rf_collector.py": [101], "lte_watch.py": [102]}
            report_pass = run_soak(
                samples_count=1,
                interval_sec=60.0,
                out_dir=out_pass,
                sample_fn=lambda: self._make_sample(present),
                oom_fn=lambda: {"accessible": True, "oom_events": []},
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(report_pass["status"], "PASS")
            self.assertEqual(
                report_pass["production_restarts"],
                {"deck_server.py": 0, "rf_collector.py": 0, "lte_watch.py": 0},
            )
            self.assertEqual(report_pass["dead_processes"], [])
            self.assertEqual(report_pass["absent_processes"], [])

            out_missing = Path(tmp) / "out_single_missing"
            partial = {"deck_server.py": [100], "rf_collector.py": [101], "lte_watch.py": []}
            report_missing = run_soak(
                samples_count=1,
                interval_sec=60.0,
                out_dir=out_missing,
                sample_fn=lambda: self._make_sample(partial),
                oom_fn=lambda: {"accessible": True, "oom_events": []},
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(report_missing["status"], "INCONCLUSIVE")
            self.assertEqual(report_missing["dead_processes"], [])
            self.assertEqual(report_missing["absent_processes"], ["lte_watch.py"])
            self.assertEqual(evaluate_gate_3(out_missing)["status"], "FAIL")

    def test_late_starting_daemon_fails_soak_and_gate3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out_late_start"
            seq = iter([
                self._make_sample({"deck_server.py": [], "rf_collector.py": [101], "lte_watch.py": [102]}, 0),
                self._make_sample({"deck_server.py": [], "rf_collector.py": [101], "lte_watch.py": [102]}, 1),
                self._make_sample({"deck_server.py": [300], "rf_collector.py": [101], "lte_watch.py": [102]}, 2),
            ])
            report = run_soak(
                samples_count=3,
                interval_sec=600.0,
                out_dir=out_dir,
                sample_fn=lambda: next(seq),
                oom_fn=lambda: {"accessible": True, "oom_events": []},
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(report["status"], "FAIL")
            self.assertEqual(report["late_started_processes"], ["deck_server.py"])
            self.assertEqual(report["dead_processes"], [])
            self.assertEqual(report["absent_processes"], [])
            self.assertIn("deck_server.py", report["reason"])

            persisted = json.loads((out_dir / "latest_soak.json").read_text(encoding="utf-8"))
            self.assertEqual(persisted["late_started_processes"], ["deck_server.py"])
            self.assertEqual(persisted["absent_processes"], [])

            g3 = evaluate_gate_3(out_dir)
            self.assertEqual(g3["status"], "FAIL")

    def test_transient_forked_child_passes_and_simultaneous_parent_replacement_counts_one_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_child = Path(tmp) / "out_transient_child"
            seq_child = iter([
                self._make_sample({"deck_server.py": [10], "rf_collector.py": [20], "lte_watch.py": [30]}, 0),
                self._make_sample({"deck_server.py": [10], "rf_collector.py": [20, 21], "lte_watch.py": [30]}, 1),
                self._make_sample({"deck_server.py": [10], "rf_collector.py": [20], "lte_watch.py": [30]}, 2),
            ])
            sim_clock = [0.0]
            report_child = run_soak(
                samples_count=3,
                interval_sec=600.0,
                out_dir=out_child,
                sample_fn=lambda: next(seq_child),
                oom_fn=lambda: {"accessible": True, "oom_events": []},
                sleep_fn=lambda s: sim_clock.__setitem__(0, sim_clock[0] + s),
                monotonic_fn=lambda: sim_clock[0],
            )
            self.assertEqual(report_child["status"], "PASS")
            self.assertEqual(
                report_child["production_restarts"],
                {"deck_server.py": 0, "rf_collector.py": 0, "lte_watch.py": 0},
            )
            self.assertEqual(report_child["restarted_processes"], [])
            self.assertEqual(report_child["dead_processes"], [])
            self.assertEqual(report_child["absent_processes"], [])
            self.assertEqual(report_child["late_started_processes"], [])
            self.assertEqual(evaluate_gate_3(out_child)["status"], "PASS")

            out_both = Path(tmp) / "out_child_and_parent_replace"
            seq_both = iter([
                self._make_sample({"deck_server.py": [10], "rf_collector.py": [20], "lte_watch.py": [30]}, 0),
                self._make_sample({"deck_server.py": [10], "rf_collector.py": [20, 21], "lte_watch.py": [30]}, 1),
                self._make_sample({"deck_server.py": [10], "rf_collector.py": [25], "lte_watch.py": [30]}, 2),
            ])
            report_both = run_soak(
                samples_count=3,
                interval_sec=600.0,
                out_dir=out_both,
                sample_fn=lambda: next(seq_both),
                oom_fn=lambda: {"accessible": True, "oom_events": []},
                sleep_fn=lambda _s: None,
            )
            self.assertEqual(report_both["status"], "FAIL")
            self.assertEqual(
                report_both["production_restarts"],
                {"deck_server.py": 0, "rf_collector.py": 1, "lte_watch.py": 0},
            )
            self.assertEqual(report_both["restarted_processes"], ["rf_collector.py"])
            self.assertEqual(report_both["dead_processes"], [])
            self.assertEqual(evaluate_gate_3(out_both)["status"], "FAIL")

    def test_sample_pipeline_rss_matches_183_char_wrapper_cmdline_and_partial_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_proc = Path(tmp) / "proc"
            fake_proc.mkdir()
            (fake_proc / "meminfo").write_text("MemAvailable: 2048000 kB\n", encoding="utf-8")

            # Construct an exact 183-character wrapper command line where deck_server.py starts after index 120.
            wrapper_args = [
                "/usr/bin/env",
                "PYTHONPATH=/data/local/ubuntu/opt/ghost-deck:/data/local/ubuntu/usr/local/lib/python3/dist-packages",
                "/usr/bin/python3",
                "-u",
                "/data/local/ghost-deck/deck/deck_server.py",
            ]
            wrapper_cmdline = " ".join(wrapper_args)
            wrapper_cmdline = wrapper_cmdline.replace(
                "/data/local/ghost-deck/",
                "/data/local/ghost-deck/" + "x" * (183 - len(wrapper_cmdline)),
            )
            self.assertEqual(len(wrapper_cmdline), 183)
            self.assertNotIn("deck_server.py", wrapper_cmdline[:120])

            proc_specs = [
                (4010, wrapper_cmdline.replace(" ", "\0") + "\0", 40960),
                (4011, "python3\0/opt/ghost-deck/deck/rf_collector.py\0", 20480),
                (4012, "python3\0/opt/ghost-deck/deck/lte_watch.py\0", 10240),
                (4013, "python3\0/opt/ghost-deck/deck/lab/rtl_sdr/capture.py\0", 15360),
            ]
            for pid, raw_cl, rss_kb in proc_specs:
                pdir = fake_proc / str(pid)
                pdir.mkdir()
                (pdir / "cmdline").write_text(raw_cl, encoding="utf-8")
                (pdir / "status").write_text(f"Name:\tpython3\nVmRSS:\t{rss_kb} kB\n", encoding="utf-8")

            sample = usb_env_mod.sample_pipeline_rss(proc_root=fake_proc)
            self.assertEqual(
                sample["tracked_pids"],
                {
                    "deck_server.py": [4010],
                    "rf_collector.py": [4011],
                    "lte_watch.py": [4012],
                },
            )
            proc_by_pid = {entry["pid"]: entry for entry in sample["processes"]}
            self.assertEqual(len(proc_by_pid[4010]["cmdline"]), 120)
            self.assertNotIn("deck_server.py", proc_by_pid[4010]["cmdline"])

            extracted = soak_mod._extract_sample_tracked_pids(
                sample,
                ("deck_server.py", "rf_collector.py", "lte_watch.py"),
            )
            self.assertEqual(
                extracted,
                {
                    "deck_server.py": {4010},
                    "rf_collector.py": {4011},
                    "lte_watch.py": {4012},
                },
            )

            partial_sample = {
                "tracked_pids": {"deck_server.py": [4010], "rf_collector.py": []},
                "processes": [
                    {"pid": 4011, "cmdline": "python3 /opt/ghost-deck/deck/rf_collector.py"},
                    {"pid": 4012, "cmdline": "python3 /opt/ghost-deck/deck/lte_watch.py"},
                ],
            }
            extracted_partial = soak_mod._extract_sample_tracked_pids(
                partial_sample,
                ("deck_server.py", "rf_collector.py", "lte_watch.py"),
            )
            self.assertEqual(
                extracted_partial,
                {
                    "deck_server.py": {4010},
                    "rf_collector.py": set(),
                    "lte_watch.py": {4012},
                },
            )


class TestDevBusUsbFailClosed(unittest.TestCase):
    """Fail-closed regressions for missing, non-directory, or unreadable /dev/bus/usb."""

    def test_inspect_dev_bus_usb_marks_inaccessible_on_iterdir_oserror(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            usbfs = Path(td) / "dev_bus_usb"
            usbfs.mkdir()
            with unittest.mock.patch.object(
                Path, "iterdir", side_effect=PermissionError("permission denied")
            ):
                res = inspect_dev_bus_usb(str(usbfs))
            self.assertTrue(res["exists"])
            self.assertTrue(res["is_dir"])
            self.assertFalse(res["accessible"])
            self.assertTrue(any("failed to list" in err for err in res["errors"]))

    def test_missing_dev_bus_usb_fails_closed_across_probe_main_gate1_and_capture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            missing_usbfs = root / "missing_dev_bus_usb"
            no_sys = root / "no_sys"
            no_ps = root / "no_ps"

            # Also test with visible /sys/bus/usb/devices containing a non-RTL hub:
            # missing /dev/bus/usb must still fail closed.
            sys_other = root / "sys_other"
            hub = sys_other / "1-0"
            hub.mkdir(parents=True)
            (hub / "idVendor").write_text("1d6b\n", encoding="utf-8")
            (hub / "idProduct").write_text("0002\n", encoding="utf-8")

            for label, sys_root in (("no_sys", no_sys), ("with_sys", sys_other)):
                out_dir = root / f"out_{label}"
                report = run_probe(
                    power_mode="direct-otg",
                    duration_sec=0.5,
                    out_dir=out_dir,
                    dev_bus_usb_root=str(missing_usbfs),
                    sys_usb_root=str(sys_root),
                    power_supply_root=str(no_ps),
                    use_libusb=False,
                    check_dmesg=False,
                )
                self.assertEqual(report["overall_status"], "FAIL", label)
                self.assertEqual(report["overall_reason"], "/dev/bus/usb missing in chroot", label)
                self.assertEqual(report["checks"]["dev_bus_usb_permissions"]["status"], "FAIL", label)
                self.assertEqual(report["checks"]["otg_vbus"]["status"], "UNVERIFIED", label)
                self.assertEqual(report["checks"]["rtl_test"]["status"], "FAIL", label)

                with unittest.mock.patch.object(probe_mod, "run_probe", return_value=report):
                    rc = probe_mod.main(["--out-dir", str(out_dir)])
                self.assertEqual(rc, 1, label)

                g1 = evaluate_gate_1(out_dir)
                self.assertEqual(g1["status"], "FAIL", label)

                runner = RtlCaptureRunner(
                    mode="ism433",
                    out_dir=root / f"cap_{label}",
                    dev_bus_usb_root=str(missing_usbfs),
                    sys_usb_root=str(sys_root),
                    use_libusb=False,
                )
                ok, reason, devices, binary = runner._preflight()
                self.assertFalse(ok, label)
                self.assertEqual(reason, "USB_FS_MISSING:/dev/bus/usb", label)
                self.assertEqual(devices, [], label)
                self.assertIsNone(binary, label)

                res = runner.run(once=True)
                self.assertEqual(res["state"], STATE_STANDBY, label)
                self.assertEqual(res["reason"], "USB_FS_MISSING:/dev/bus/usb", label)

    def test_non_directory_dev_bus_usb_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            not_a_dir = root / "dev_bus_usb_file"
            not_a_dir.write_text("not a dir\n", encoding="utf-8")
            out_dir = root / "out"

            report = run_probe(
                power_mode="direct-otg",
                duration_sec=0.5,
                out_dir=out_dir,
                dev_bus_usb_root=str(not_a_dir),
                sys_usb_root=str(root / "no_sys"),
                power_supply_root=str(root / "no_ps"),
                use_libusb=False,
                check_dmesg=False,
            )
            self.assertEqual(report["overall_status"], "FAIL")
            self.assertEqual(report["checks"]["dev_bus_usb_permissions"]["status"], "FAIL")
            self.assertEqual(report["checks"]["otg_vbus"]["status"], "UNVERIFIED")
            self.assertEqual(report["checks"]["rtl_test"]["status"], "FAIL")

            g1 = evaluate_gate_1(out_dir)
            self.assertEqual(g1["status"], "FAIL")

            runner = RtlCaptureRunner(
                mode="ism433",
                out_dir=root / "cap",
                dev_bus_usb_root=str(not_a_dir),
                sys_usb_root=str(root / "no_sys"),
                use_libusb=False,
            )
            ok, reason, devices, binary = runner._preflight()
            self.assertFalse(ok)
            self.assertEqual(reason, "USB_FS_MISSING:/dev/bus/usb")
            self.assertEqual(devices, [])
            self.assertIsNone(binary)

    def test_chmod_000_dev_bus_usb_fails_closed_across_probe_main_gate1_and_capture(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root can read chmod 000 directories")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            unreadable_usbfs = root / "dev_bus_usb"
            unreadable_usbfs.mkdir()
            os.chmod(unreadable_usbfs, 0o000)
            try:
                out_dir = root / "out"
                report = run_probe(
                    power_mode="direct-otg",
                    duration_sec=0.5,
                    out_dir=out_dir,
                    dev_bus_usb_root=str(unreadable_usbfs),
                    sys_usb_root=str(root / "no_sys"),
                    power_supply_root=str(root / "no_ps"),
                    use_libusb=False,
                    check_dmesg=False,
                )
                self.assertEqual(report["overall_status"], "FAIL")
                self.assertEqual(report["overall_reason"], "/dev/bus/usb directory not accessible")
                self.assertEqual(report["checks"]["dev_bus_usb_permissions"]["status"], "FAIL")
                self.assertEqual(report["checks"]["otg_vbus"]["status"], "UNVERIFIED")
                self.assertEqual(report["checks"]["rtl_test"]["status"], "FAIL")

                with unittest.mock.patch.object(probe_mod, "run_probe", return_value=report):
                    rc = probe_mod.main(["--out-dir", str(out_dir)])
                self.assertEqual(rc, 1)

                g1 = evaluate_gate_1(out_dir)
                self.assertEqual(g1["status"], "FAIL")

                runner = RtlCaptureRunner(
                    mode="ism433",
                    out_dir=root / "cap",
                    dev_bus_usb_root=str(unreadable_usbfs),
                    sys_usb_root=str(root / "no_sys"),
                    use_libusb=False,
                )
                ok, reason, devices, binary = runner._preflight()
                self.assertFalse(ok)
                self.assertEqual(reason, "USB_PERMISSION_DENIED:/dev/bus/usb")
                self.assertEqual(devices, [])
                self.assertIsNone(binary)
            finally:
                os.chmod(unreadable_usbfs, 0o700)

    def test_gate1_standby_checks_dev_bus_usb_permissions_and_preserves_minimal_fixture(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)

            # STANDBY report with failed dev_bus_usb_permissions must fail closed
            (out_dir / "latest_probe.json").write_text(
                json.dumps(
                    {
                        "overall_status": "STANDBY",
                        "checks": {
                            "dev_bus_usb_permissions": {
                                "status": "FAIL",
                                "reason": "/dev/bus/usb missing in chroot",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            g1_fail = evaluate_gate_1(out_dir)
            self.assertEqual(g1_fail["status"], "FAIL")
            self.assertIn("/dev/bus/usb permissions: FAIL", g1_fail["reason"])

            # Minimal STANDBY fixture omitting checks must remain PENDING
            (out_dir / "latest_probe.json").write_text(
                json.dumps({"overall_status": "STANDBY"}),
                encoding="utf-8",
            )
            g1_minimal = evaluate_gate_1(out_dir)
            self.assertEqual(g1_minimal["status"], "PENDING")

    def test_accessible_empty_dev_bus_usb_preserves_standby_pending_and_no_dongle(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_usbfs = root / "empty_usbfs"
            empty_usbfs.mkdir()
            out_dir = root / "out"

            report = run_probe(
                power_mode="direct-otg",
                duration_sec=0.5,
                out_dir=out_dir,
                dev_bus_usb_root=str(empty_usbfs),
                sys_usb_root=str(root / "no_sys"),
                power_supply_root=str(root / "no_ps"),
                use_libusb=False,
                check_dmesg=False,
            )
            self.assertEqual(report["overall_status"], STATE_STANDBY)
            self.assertEqual(report["checks"]["dev_bus_usb_permissions"]["status"], "PASS")

            with unittest.mock.patch.object(probe_mod, "run_probe", return_value=report):
                rc = probe_mod.main(["--out-dir", str(out_dir)])
            self.assertEqual(rc, 0)

            g1 = evaluate_gate_1(out_dir)
            self.assertEqual(g1["status"], "PENDING")

            runner = RtlCaptureRunner(
                mode="ism433",
                out_dir=root / "cap",
                dev_bus_usb_root=str(empty_usbfs),
                sys_usb_root=str(root / "no_sys"),
                use_libusb=False,
            )
            ok, reason, devices, binary = runner._preflight()
            self.assertFalse(ok)
            self.assertEqual(reason, "NO_DONGLE_ATTACHED")
            self.assertEqual(devices, [])
            self.assertIsNone(binary)

            # Injected discover_fn returning empty env_checks must also remain NO_DONGLE_ATTACHED
            injected_runner = RtlCaptureRunner(
                mode="ism433",
                out_dir=root / "cap_injected",
                discover_fn=lambda: ([], {}),
            )
            ok_inj, reason_inj, devices_inj, binary_inj = injected_runner._preflight()
            self.assertFalse(ok_inj)
            self.assertEqual(reason_inj, "NO_DONGLE_ATTACHED")
            self.assertEqual(devices_inj, [])
            self.assertIsNone(binary_inj)

    def test_chmod_000_bus_subdir_fails_closed_and_continues_scanning_other_buses(self) -> None:
        if os.geteuid() == 0:
            self.skipTest("root can read chmod 000 directories")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            usbfs = root / "dev_bus_usb"
            bus1 = usbfs / "001"
            bus1.mkdir(parents=True)
            (bus1 / "001").write_bytes(_make_usb_descriptor(0x1D6B, 0x0002))
            os.chmod(bus1, 0o000)
            try:
                res = inspect_dev_bus_usb(str(usbfs))
                self.assertTrue(res["exists"])
                self.assertTrue(res["is_dir"])
                self.assertFalse(res["accessible"])
                self.assertEqual(res["total_nodes"], 0)
                self.assertEqual(res["rw_nodes"], 0)
                self.assertEqual(res["ro_nodes"], 0)
                self.assertEqual(res["inaccessible_nodes"], 0)
                self.assertTrue(any("failed to list" in err for err in res["errors"]))

                out_dir = root / "out"
                report = run_probe(
                    power_mode="direct-otg",
                    duration_sec=0.5,
                    out_dir=out_dir,
                    dev_bus_usb_root=str(usbfs),
                    sys_usb_root=str(root / "no_sys"),
                    power_supply_root=str(root / "no_ps"),
                    use_libusb=False,
                    check_dmesg=False,
                )
                self.assertEqual(report["overall_status"], "FAIL")
                self.assertEqual(report["overall_reason"], "/dev/bus/usb directory not accessible")
                self.assertEqual(report["checks"]["dev_bus_usb_permissions"]["status"], "FAIL")
                self.assertEqual(report["checks"]["otg_vbus"]["status"], "UNVERIFIED")
                self.assertEqual(report["checks"]["rtl_test"]["status"], "FAIL")

                g1 = evaluate_gate_1(out_dir)
                self.assertEqual(g1["status"], "FAIL")

                runner = RtlCaptureRunner(
                    mode="ism433",
                    out_dir=root / "cap",
                    dev_bus_usb_root=str(usbfs),
                    sys_usb_root=str(root / "no_sys"),
                    use_libusb=False,
                )
                ok, reason, devices, binary = runner._preflight()
                self.assertFalse(ok)
                self.assertEqual(reason, "USB_PERMISSION_DENIED:/dev/bus/usb")
                self.assertEqual(devices, [])
                self.assertIsNone(binary)

                # Adding a readable RTL2832U dongle on bus 002 must still be detected
                # even though bus 001 failed listing.
                bus2 = usbfs / "002"
                bus2.mkdir()
                rtl_node = bus2 / "003"
                rtl_node.write_bytes(_make_usb_descriptor(0x0BDA, 0x2838))
                os.chmod(rtl_node, 0o600)
                res_multi = inspect_dev_bus_usb(str(usbfs))
                self.assertFalse(res_multi["accessible"])
                self.assertEqual(len(res_multi["rtl_devices"]), 1)
                self.assertEqual(res_multi["rtl_devices"][0]["bus"], 2)
                self.assertEqual(res_multi["rtl_devices"][0]["dev"], 3)
                self.assertEqual(res_multi["rw_nodes"], 1)
            finally:
                os.chmod(bus1, 0o700)

    def test_open_permission_error_after_os_access_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            usbfs = root / "dev_bus_usb"
            bus1 = usbfs / "001"
            bus1.mkdir(parents=True)
            node = bus1 / "002"
            node.write_bytes(_make_usb_descriptor(0x0BDA, 0x2838))
            os.chmod(node, 0o600)

            real_open = open

            def _deny_node_open(file, *args, **kwargs):
                if isinstance(file, (str, os.PathLike)) and Path(file) == node:
                    raise PermissionError(13, "Permission denied", str(file))
                return real_open(file, *args, **kwargs)

            with unittest.mock.patch("builtins.open", side_effect=_deny_node_open):
                res = inspect_dev_bus_usb(str(usbfs))
                self.assertTrue(res["accessible"])
                self.assertEqual(res["total_nodes"], 1)
                self.assertEqual(res["rw_nodes"], 0)
                self.assertEqual(res["ro_nodes"], 0)
                self.assertEqual(res["inaccessible_nodes"], 1)
                self.assertEqual(res["rtl_devices"], [])
                self.assertTrue(any(f"read {node}:" in err for err in res["errors"]))

                out_dir = root / "out"
                report = run_probe(
                    power_mode="direct-otg",
                    duration_sec=0.5,
                    out_dir=out_dir,
                    dev_bus_usb_root=str(usbfs),
                    sys_usb_root=str(root / "no_sys"),
                    power_supply_root=str(root / "no_ps"),
                    use_libusb=False,
                    check_dmesg=False,
                )
                self.assertEqual(report["overall_status"], "FAIL")
                self.assertEqual(report["checks"]["dev_bus_usb_permissions"]["status"], "FAIL")
                self.assertIn("1 unreadable /dev/bus/usb node(s)", report["overall_reason"])
                self.assertEqual(report["checks"]["otg_vbus"]["status"], "UNVERIFIED")
                self.assertEqual(report["checks"]["rtl_test"]["status"], "FAIL")

                g1 = evaluate_gate_1(out_dir)
                self.assertEqual(g1["status"], "FAIL")

                runner = RtlCaptureRunner(
                    mode="ism433",
                    out_dir=root / "cap",
                    dev_bus_usb_root=str(usbfs),
                    sys_usb_root=str(root / "no_sys"),
                    use_libusb=False,
                )
                ok, reason, devices, binary = runner._preflight()
                self.assertFalse(ok)
                self.assertEqual(reason, "USB_PERMISSION_DENIED:/dev/bus/usb")
                self.assertEqual(devices, [])
                self.assertIsNone(binary)

    def test_hot_unplug_file_not_found_does_not_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            usbfs = root / "dev_bus_usb"
            bus1 = usbfs / "001"
            bus2 = usbfs / "002"
            bus1.mkdir(parents=True)
            bus2.mkdir(parents=True)
            vanished_node = bus2 / "003"
            vanished_node.write_bytes(_make_usb_descriptor(0x1D6B, 0x0002))
            os.chmod(vanished_node, 0o600)

            real_iterdir = Path.iterdir
            real_open = open

            def _hot_unplug_iterdir(path_self: Path):
                if path_self == bus1:
                    raise FileNotFoundError(2, "No such file or directory", str(path_self))
                return real_iterdir(path_self)

            def _hot_unplug_open(file, *args, **kwargs):
                if isinstance(file, (str, os.PathLike)) and Path(file) == vanished_node:
                    raise FileNotFoundError(2, "No such file or directory", str(file))
                return real_open(file, *args, **kwargs)

            with (
                unittest.mock.patch.object(Path, "iterdir", autospec=True, side_effect=_hot_unplug_iterdir),
                unittest.mock.patch("builtins.open", side_effect=_hot_unplug_open),
            ):
                res = inspect_dev_bus_usb(str(usbfs))
                self.assertTrue(res["accessible"])
                self.assertEqual(res["total_nodes"], 0)
                self.assertEqual(res["rw_nodes"], 0)
                self.assertEqual(res["ro_nodes"], 0)
                self.assertEqual(res["inaccessible_nodes"], 0)
                self.assertEqual(res["errors"], [])

                out_dir = root / "out"
                report = run_probe(
                    power_mode="direct-otg",
                    duration_sec=0.5,
                    out_dir=out_dir,
                    dev_bus_usb_root=str(usbfs),
                    sys_usb_root=str(root / "no_sys"),
                    power_supply_root=str(root / "no_ps"),
                    use_libusb=False,
                    check_dmesg=False,
                )
                self.assertEqual(report["overall_status"], STATE_STANDBY)
                self.assertEqual(report["checks"]["dev_bus_usb_permissions"]["status"], "PASS")

                g1 = evaluate_gate_1(out_dir)
                self.assertEqual(g1["status"], "PENDING")

                runner = RtlCaptureRunner(
                    mode="ism433",
                    out_dir=root / "cap",
                    dev_bus_usb_root=str(usbfs),
                    sys_usb_root=str(root / "no_sys"),
                    use_libusb=False,
                )
                ok, reason, devices, binary = runner._preflight()
                self.assertFalse(ok)
                self.assertEqual(reason, "NO_DONGLE_ATTACHED")
                self.assertEqual(devices, [])
                self.assertIsNone(binary)


class TestRtlSdrNumericValidation(unittest.TestCase):
    """Regression tests for shared deck.lab.validation adoption in RTL-SDR modules."""

    def test_argparse_int_factory_bounds_and_rejections(self) -> None:
        import argparse
        from deck.lab.validation import argparse_int

        non_neg = argparse_int(min_value=0, name="device_index")
        pos = argparse_int(min_value=1, max_value=10, name="samples")

        self.assertEqual(non_neg("0"), 0)
        self.assertEqual(non_neg("3"), 3)
        self.assertEqual(pos("1"), 1)
        self.assertEqual(pos("10"), 10)

        for bad in ("-1", "1.5", "nan", "inf", "-inf", "true", "abc", ""):
            with self.assertRaises(argparse.ArgumentTypeError):
                non_neg(bad)

        for bad in ("0", "-5", "11", "2.5", "nan", "inf", "false"):
            with self.assertRaises(argparse.ArgumentTypeError):
                pos(bad)

    def test_compute_backoff_delay_validation(self) -> None:
        self.assertEqual(compute_backoff_delay(1, base_sec=0.0, factor=2.0, cap_sec=10.0), 0.0)
        self.assertEqual(compute_backoff_delay(1, base_sec=2.0, factor=2.0, cap_sec=0.0), 0.0)
        self.assertEqual(compute_backoff_delay(0, base_sec=2.0, factor=2.0, cap_sec=10.0), 2.0)
        self.assertEqual(compute_backoff_delay(10000, base_sec=2.0, factor=2.0, cap_sec=60.0), 60.0)

        for bad_attempt in (True, False, 1.5, float("nan"), float("inf"), "abc"):
            with self.assertRaises(ValueError):
                compute_backoff_delay(bad_attempt)  # type: ignore[arg-type]

        for bad_non_neg in (-0.1, float("nan"), float("inf"), float("-inf"), True, False):
            with self.assertRaises(ValueError):
                compute_backoff_delay(1, base_sec=bad_non_neg)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                compute_backoff_delay(1, cap_sec=bad_non_neg)  # type: ignore[arg-type]

        for bad_pos in (0.0, -1.0, float("nan"), float("inf"), float("-inf"), True, False):
            with self.assertRaises(ValueError):
                compute_backoff_delay(1, factor=bad_pos)  # type: ignore[arg-type]

    def test_capture_runner_init_and_run_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            lock_file = Path(td) / "cap.lock"

            # Valid boundary defaults (including stability_reset_sec=0.0 and device_index=0)
            runner = RtlCaptureRunner(
                out_dir=out_dir,
                lock_file=lock_file,
                device_index=0,
                freq_hz=433_920_000,
                stability_reset_sec=0.0,
            )
            self.assertEqual(runner.device_index, 0)
            self.assertEqual(runner.freq_hz, 433_920_000)
            self.assertEqual(runner.stability_reset_sec, 0.0)

            bad_positive_floats = (0.0, -0.5, float("nan"), float("inf"), float("-inf"), True, False)
            for field in (
                "rss_ceiling_mb",
                "poll_interval_sec",
                "backoff_base_sec",
                "backoff_cap_sec",
                "rss_check_interval_sec",
            ):
                for bad in bad_positive_floats:
                    with self.assertRaises(ValueError, msg=f"{field}={bad!r}"):
                        RtlCaptureRunner(out_dir=out_dir, **{field: bad})  # type: ignore[arg-type]

            for bad in (-0.1, float("nan"), float("inf"), float("-inf"), True, False):
                with self.assertRaises(ValueError, msg=f"stability_reset_sec={bad!r}"):
                    RtlCaptureRunner(out_dir=out_dir, stability_reset_sec=bad)  # type: ignore[arg-type]

            for bad in (-1, True, False, 1.5, float("nan")):
                with self.assertRaises(ValueError, msg=f"device_index={bad!r}"):
                    RtlCaptureRunner(out_dir=out_dir, device_index=bad)  # type: ignore[arg-type]

            for field in ("max_output_bytes", "freq_hz"):
                for bad in (0, -1, True, False, 1.5, float("nan")):
                    with self.assertRaises(ValueError, msg=f"{field}={bad!r}"):
                        RtlCaptureRunner(out_dir=out_dir, **{field: bad})  # type: ignore[arg-type]

            # RtlCaptureRunner.run must validate before opening lockfile
            for bad_cycles in (0, -1, True, False, 1.5, float("nan")):
                with self.assertRaises(ValueError, msg=f"max_cycles={bad_cycles!r}"):
                    runner.run(max_cycles=bad_cycles)  # type: ignore[arg-type]
                self.assertFalse(lock_file.exists())

            for bad_session in bad_positive_floats:
                with self.assertRaises(ValueError, msg=f"max_session_sec={bad_session!r}"):
                    runner.run(max_session_sec=bad_session)  # type: ignore[arg-type]
                self.assertFalse(lock_file.exists())

    def test_run_soak_validation_before_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "soak_out"
            called = {"sample": 0, "oom": 0, "sleep": 0}

            def _sample():
                called["sample"] += 1
                return {
                    "ts": "2026-01-01T00:00:00Z",
                    "production_rss_mb": 50.0,
                    "lab_rss_mb": 10.0,
                    "total_rss_mb": 60.0,
                    "mem_available_mb": 500.0,
                    "process_count": 2,
                    "tracked_pids": {},
                }

            def _oom():
                called["oom"] += 1
                return {"accessible": True, "oom_events": [], "oom_count": 0}

            def _sleep(_sec: float) -> None:
                called["sleep"] += 1

            for bad_samples in (0, -1, True, False, 1.5, float("nan")):
                with self.assertRaises(ValueError, msg=f"samples_count={bad_samples!r}"):
                    run_soak(
                        samples_count=bad_samples,  # type: ignore[arg-type]
                        interval_sec=0.0,
                        out_dir=out_dir,
                        sample_fn=_sample,
                        oom_fn=_oom,
                        sleep_fn=_sleep,
                    )

            for bad_interval in (-5.0, float("nan"), float("inf"), float("-inf"), True, False):
                with self.assertRaises(ValueError, msg=f"interval_sec={bad_interval!r}"):
                    run_soak(
                        samples_count=2,
                        interval_sec=bad_interval,  # type: ignore[arg-type]
                        out_dir=out_dir,
                        sample_fn=_sample,
                        oom_fn=_oom,
                        sleep_fn=_sleep,
                    )

            for bad_budget in (0.0, -10.0, float("nan"), float("inf"), float("-inf"), True, False):
                with self.assertRaises(ValueError, msg=f"rss_budget_mb={bad_budget!r}"):
                    run_soak(
                        samples_count=1,
                        interval_sec=0.0,
                        out_dir=out_dir,
                        rss_budget_mb=bad_budget,  # type: ignore[arg-type]
                        sample_fn=_sample,
                        oom_fn=_oom,
                        sleep_fn=_sleep,
                    )

            self.assertEqual(called, {"sample": 0, "oom": 0, "sleep": 0})
            self.assertFalse(out_dir.exists())

            # Valid boundary: samples_count=1, interval_sec=0.0
            rep = run_soak(
                samples_count=1,
                interval_sec=0.0,
                out_dir=out_dir,
                rss_budget_mb=350.0,
                sample_fn=_sample,
                oom_fn=_oom,
                sleep_fn=_sleep,
                tracked_processes=(),
            )
            self.assertEqual(rep["status"], "PASS")
            self.assertEqual(called["sample"], 1)

    def test_probe_validation_before_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "probe_out"
            bad_duration = (0.0, -1.0, float("nan"), float("inf"), float("-inf"), True, False)
            bad_loss_pct = (-0.01, 100.01, float("nan"), float("inf"), float("-inf"), True, False)
            bad_sample_rate = (0, -1, True, False, 1.5, float("nan"))
            bad_non_neg_int = (-1, True, False, 1.5, float("nan"))

            with unittest.mock.patch.object(
                probe_mod, "discover_rtl_devices", side_effect=AssertionError("must not run")
            ):
                for bad in bad_duration:
                    with self.assertRaises(ValueError):
                        run_rtl_test_probe(duration_sec=bad, rtl_test_bin="/nonexistent")  # type: ignore[arg-type]
                    with self.assertRaises(ValueError):
                        run_probe(duration_sec=bad, out_dir=out_dir)  # type: ignore[arg-type]

                for bad in bad_loss_pct:
                    with self.assertRaises(ValueError):
                        run_rtl_test_probe(max_loss_pct=bad, rtl_test_bin="/nonexistent")  # type: ignore[arg-type]
                    with self.assertRaises(ValueError):
                        run_probe(max_loss_pct=bad, out_dir=out_dir)  # type: ignore[arg-type]

                for bad in bad_sample_rate:
                    with self.assertRaises(ValueError):
                        run_rtl_test_probe(sample_rate=bad, rtl_test_bin="/nonexistent")  # type: ignore[arg-type]
                    with self.assertRaises(ValueError):
                        run_probe(sample_rate=bad, out_dir=out_dir)  # type: ignore[arg-type]

                for bad in bad_non_neg_int:
                    with self.assertRaises(ValueError):
                        run_rtl_test_probe(device_index=bad, rtl_test_bin="/nonexistent")  # type: ignore[arg-type]
                    with self.assertRaises(ValueError):
                        run_probe(device_index=bad, out_dir=out_dir)  # type: ignore[arg-type]
                    with self.assertRaises(ValueError):
                        run_rtl_test_probe(max_lost_bytes=bad, rtl_test_bin="/nonexistent")  # type: ignore[arg-type]
                    with self.assertRaises(ValueError):
                        run_probe(max_lost_bytes=bad, out_dir=out_dir)  # type: ignore[arg-type]

            self.assertFalse(out_dir.exists())

            # Valid boundary values: max_lost_bytes=0, max_loss_pct=0.0 and 100.0, device_index=0
            res0 = run_rtl_test_probe(
                duration_sec=0.5,
                sample_rate=2048000,
                device_index=0,
                rtl_test_bin=None,
                max_loss_pct=0.0,
                max_lost_bytes=0,
            )
            self.assertIn(res0["status"], ("PASS", "FAIL"))

    def test_cli_parsers_reject_invalid_numeric_flags_with_exit_2(self) -> None:
        cases = [
            (capture_mod.build_arg_parser(), ["--rss-limit-mb", "nan"], "--rss-limit-mb"),
            (capture_mod.build_arg_parser(), ["--rss-limit-mb", "inf"], "--rss-limit-mb"),
            (capture_mod.build_arg_parser(), ["--rss-limit-mb", "0"], "--rss-limit-mb"),
            (capture_mod.build_arg_parser(), ["--duration", "nan"], "--duration"),
            (capture_mod.build_arg_parser(), ["--duration", "-1"], "--duration"),
            (capture_mod.build_arg_parser(), ["--poll-interval", "0"], "--poll-interval"),
            (capture_mod.build_arg_parser(), ["--backoff-base", "-2"], "--backoff-base"),
            (capture_mod.build_arg_parser(), ["--backoff-cap", "inf"], "--backoff-cap"),
            (capture_mod.build_arg_parser(), ["--freq", "0"], "--freq"),
            (capture_mod.build_arg_parser(), ["--device-index", "-1"], "--device-index"),
            (soak_mod.build_arg_parser(), ["--rss-budget-mb", "inf"], "--rss-budget-mb"),
            (soak_mod.build_arg_parser(), ["--rss-budget-mb", "nan"], "--rss-budget-mb"),
            (soak_mod.build_arg_parser(), ["--interval", "-5"], "--interval"),
            (soak_mod.build_arg_parser(), ["--interval", "nan"], "--interval"),
            (soak_mod.build_arg_parser(), ["--samples", "0"], "--samples"),
            (soak_mod.build_arg_parser(), ["--samples", "-2"], "--samples"),
            (probe_mod.build_arg_parser(), ["--duration", "nan"], "--duration"),
            (probe_mod.build_arg_parser(), ["--duration", "0"], "--duration"),
            (probe_mod.build_arg_parser(), ["--sample-rate", "0"], "--sample-rate"),
            (probe_mod.build_arg_parser(), ["--device-index", "-1"], "--device-index"),
        ]
        for parser, argv, expected_flag in cases:
            stderr_buf = io.StringIO()
            with unittest.mock.patch("sys.stderr", stderr_buf):
                with self.assertRaises(SystemExit) as ctx:
                    parser.parse_args(argv)
            self.assertEqual(ctx.exception.code, 2, f"argv={argv!r} stderr={stderr_buf.getvalue()!r}")
            self.assertIn(expected_flag, stderr_buf.getvalue())

        # Valid boundary CLI invocations still parse cleanly
        soak_args = soak_mod.build_arg_parser().parse_args(["--samples", "1", "--interval", "0"])
        self.assertEqual(soak_args.samples, 1)
        self.assertEqual(soak_args.interval, 0.0)
        probe_args = probe_mod.build_arg_parser().parse_args(["--device-index", "0", "--sample-rate", "2048000"])
        self.assertEqual(probe_args.device_index, 0)
        self.assertEqual(probe_args.sample_rate, 2048000)

    def test_direct_chroot_script_execution_with_validation_imports(self) -> None:
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)

        with tempfile.TemporaryDirectory() as td:
            scripts = [
                (LAB_DIR / "capture.py", ["--rss-limit-mb", "nan"], "--rss-limit-mb"),
                (LAB_DIR / "capture.py", ["--device-index", "-1"], "--device-index"),
                (LAB_DIR / "soak.py", ["--rss-budget-mb", "inf"], "--rss-budget-mb"),
                (LAB_DIR / "soak.py", ["--interval", "-5"], "--interval"),
                (LAB_DIR / "soak.py", ["--samples", "0"], "--samples"),
                (LAB_DIR / "probe.py", ["--duration", "nan"], "--duration"),
                (LAB_DIR / "probe.py", ["--device-index", "-1"], "--device-index"),
            ]

            for script_path in (LAB_DIR / "capture.py", LAB_DIR / "soak.py", LAB_DIR / "probe.py"):
                help_res = subprocess.run(
                    [sys.executable, str(script_path), "--help"],
                    cwd=td,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                self.assertEqual(help_res.returncode, 0, help_res.stderr)

            for script_path, argv, expected_flag in scripts:
                res = subprocess.run(
                    [sys.executable, str(script_path), *argv],
                    cwd=td,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                self.assertEqual(res.returncode, 2, f"{script_path.name} {argv}: {res.stderr}")
                self.assertIn(expected_flag, res.stderr)


