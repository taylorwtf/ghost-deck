"""Tests for isolated userspace libusb RTL-SDR lab spike (deck/lab/rtl_sdr)."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.rtl_sdr import STATE_STANDBY
from deck.lab.rtl_sdr.capture import (
    RtlCaptureRunner,
    build_capture_command,
    compute_backoff_delay,
    parse_adsb1090_avr_line,
    parse_ism433_line,
)
from deck.lab.rtl_sdr.gates import evaluate_all_gates
from deck.lab.rtl_sdr.probe import parse_rtl_test_output, run_probe
from deck.lab.rtl_sdr.soak import run_soak
from deck.lab.rtl_sdr.usb_env import (
    USB_DESC_STRUCT_FMT,
    discover_rtl_devices,
    inspect_otg_vbus_power,
    inspect_sysfs_usb,
    parse_usb_device_descriptor,
)

LAB_DIR = REPO_ROOT / "deck" / "lab" / "rtl_sdr"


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


class _TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="rtl_sdr_lab_test_")
        self.tmp_path = Path(self._tmpdir.name)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()


class TestUsbEnv(_TempDirTestCase):
    def test_parse_usb_descriptor_and_chroot_without_sysfs(self) -> None:
        raw = _make_usb_descriptor(0x0BDA, 0x2838)
        desc = parse_usb_device_descriptor(raw)
        self.assertIsNotNone(desc)
        assert desc is not None
        self.assertEqual(desc["vid"], "0bda")
        self.assertEqual(desc["pid"], "2838")

        # Simulate chroot where /dev/bus/usb is bind-mounted (boot/99-deck.sh:L194)
        # while /sys/bus/usb/devices is absent.
        usbfs = _create_fake_usbfs_rtl(self.tmp_path, bus=1, dev=4, mode=0o600)
        missing_sysfs = self.tmp_path / "no_sysfs"

        devices, checks = discover_rtl_devices(
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(missing_sysfs),
            use_libusb=False,
        )
        self.assertIs(checks["sysfs_usb"]["visible"], False)
        self.assertEqual(checks["dev_bus_usb"]["rw_nodes"], 1)
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0]["vid_pid"], "0bda:2838")
        self.assertIs(devices[0]["devnode_readable"], True)
        self.assertIs(devices[0]["devnode_writable"], True)

    def test_sysfs_scan_and_vbus_ignores_input_current_max(self) -> None:
        usbfs = _create_fake_usbfs_rtl(self.tmp_path, bus=1, dev=3)
        sysfs = _create_fake_sysfs_rtl(self.tmp_path, bus=1, dev=3)
        sys_res = inspect_sysfs_usb(sys_usb_root=str(sysfs), dev_bus_usb_root=str(usbfs))
        self.assertIs(sys_res["visible"], True)
        self.assertEqual(len(sys_res["rtl_devices"]), 1)
        self.assertEqual(sys_res["rtl_devices"][0]["bmax_power"], "500mA")

        ps_root = self.tmp_path / "power_supply"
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
        self.assertEqual(vbus["power_mode"], "powered-y-cable")
        self.assertIs(vbus["otg_sysfs_active"], True)
        self.assertNotIn("input_current_max", vbus["supplies"]["usb"])
        self.assertIn("input_current_max", vbus["caution"])


class TestProbe(_TempDirTestCase):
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
        self.assertEqual(m["tuner"], "Rafael Micro R820T")
        self.assertEqual(m["ppm_offset"], 5.0)
        self.assertEqual(m["total_lost_bytes"], 0)
        self.assertEqual(m["fatal_usb_errors"], [])

        faulty = (
            "Found 1 device(s):\n"
            "Using device 0: Generic RTL2832U OEM\n"
            "Found Rafael Micro R820T tuner\n"
            "lost at least 131072 bytes\n"
            "cb transfer status: 5, canceling...\n"
            "LIBUSB_ERROR_NO_DEVICE\n"
        )
        m2 = parse_rtl_test_output(faulty, requested_sample_rate=2048000, elapsed_sec=5.0)
        self.assertEqual(m2["total_lost_bytes"], 131072)
        self.assertGreaterEqual(len(m2["fatal_usb_errors"]), 2)

    def test_probe_no_dongle_reports_standby(self) -> None:
        empty_usbfs = self.tmp_path / "empty_usbfs"
        empty_usbfs.mkdir()
        out_dir = self.tmp_path / "out"
        report = run_probe(
            power_mode="direct-otg",
            duration_sec=1.0,
            out_dir=out_dir,
            dev_bus_usb_root=str(empty_usbfs),
            sys_usb_root=str(self.tmp_path / "empty_sysfs"),
            power_supply_root=str(self.tmp_path / "empty_ps"),
            use_libusb=False,
            check_dmesg=False,
        )
        self.assertEqual(report["overall_status"], STATE_STANDBY)
        self.assertEqual(report["rtl_devices"], [])
        self.assertTrue((out_dir / "latest_probe.json").is_file())

    def test_probe_with_stub_rtl_test_passes(self) -> None:
        usbfs = _create_fake_usbfs_rtl(self.tmp_path, bus=1, dev=2, mode=0o600)
        sysfs = _create_fake_sysfs_rtl(self.tmp_path, bus=1, dev=2)
        stub = _write_exec_script(
            self.tmp_path / "fake_rtl_test.py",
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
        out_dir = self.tmp_path / "out"
        report = run_probe(
            power_mode="powered-y-cable",
            duration_sec=0.5,
            out_dir=out_dir,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(sysfs),
            power_supply_root=str(self.tmp_path / "no_ps"),
            rtl_test_bin=str(stub),
            use_libusb=False,
            check_dmesg=False,
        )
        self.assertEqual(report["overall_status"], "PASS")
        self.assertEqual(report["checks"]["rtl_test"]["status"], "PASS")
        self.assertEqual(report["checks"]["rtl_test"]["metrics"]["tuner"], "Rafael Micro R820T")
        self.assertEqual(report["checks"]["rtl_test"]["metrics"]["ppm_offset"], 4.0)
        self.assertEqual(report["checks"]["otg_vbus"]["status"], "PASS")

    def test_probe_permission_denied_fails_closed(self) -> None:
        usbfs = _create_fake_usbfs_rtl(self.tmp_path, bus=1, dev=2, mode=0o400)  # read-only, not writable
        out_dir = self.tmp_path / "out"
        report = run_probe(
            power_mode="direct-otg",
            duration_sec=0.5,
            out_dir=out_dir,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(self.tmp_path / "no_sys"),
            power_supply_root=str(self.tmp_path / "no_ps"),
            use_libusb=False,
            check_dmesg=False,
        )
        self.assertEqual(report["overall_status"], "FAIL")
        self.assertEqual(report["checks"]["dev_bus_usb_permissions"]["status"], "FAIL")


class TestCapture(_TempDirTestCase):
    def test_parsers_and_offline_commands(self) -> None:
        ism_line = '{"time":"2026-12-17 12:00:00","model":"Acurite-Tower","id":1234,"channel":"A","temperature_C":21.5,"rssi":-12.3}'
        ism = parse_ism433_line(ism_line)
        self.assertIsNotNone(ism)
        assert ism is not None
        self.assertEqual(ism["mode"], "ism433")
        self.assertEqual(ism["source"], "rtl_433")
        self.assertEqual(ism["model"], "Acurite-Tower")
        self.assertIsNone(parse_ism433_line("not json"))

        # Valid 112-bit DF17 ADS-B Extended Squitter AVR line
        avr_line = "*8D4840D6202CC371C32CE0576098;"
        adsb = parse_adsb1090_avr_line(avr_line)
        self.assertIsNotNone(adsb)
        assert adsb is not None
        self.assertEqual(adsb["mode"], "adsb1090")
        self.assertEqual(adsb["df"], 17)
        self.assertEqual(adsb["icao"], "4840D6")
        self.assertEqual(adsb["bits"], 112)
        self.assertIsNone(parse_adsb1090_avr_line("garbage"))

        cmd_adsb = build_capture_command("adsb1090", "/usr/bin/dump1090")
        self.assertNotIn("--net", cmd_adsb)
        self.assertIn("--raw", cmd_adsb)

    def test_backoff_capped_exponential(self) -> None:
        seq = [compute_backoff_delay(i, base_sec=2.0, cap_sec=10.0) for i in range(1, 6)]
        self.assertEqual(seq, [2.0, 4.0, 8.0, 10.0, 10.0])

    def test_capture_no_dongle_reports_standby_zero_frames(self) -> None:
        empty_usbfs = self.tmp_path / "empty_usbfs"
        empty_usbfs.mkdir()
        out_dir = self.tmp_path / "out"
        runner = RtlCaptureRunner(
            mode="ism433",
            out_dir=out_dir,
            dev_bus_usb_root=str(empty_usbfs),
            sys_usb_root=str(self.tmp_path / "no_sys"),
            use_libusb=False,
        )
        res = runner.run(once=True)
        self.assertEqual(res["state"], STATE_STANDBY)
        self.assertEqual(res["reason"], "NO_DONGLE_ATTACHED")
        self.assertEqual(res["frames_captured"], 0)
        self.assertEqual(list(out_dir.glob("capture_*.jsonl")), [])
        status = json.loads((out_dir / "status.json").read_text())
        self.assertEqual(status["state"], STATE_STANDBY)
        self.assertEqual(status["frames_captured"], 0)

    def test_capture_ism433_and_self_healing_disconnect_backoff(self) -> None:
        usbfs = _create_fake_usbfs_rtl(self.tmp_path, bus=1, dev=2, mode=0o600)
        # Stub emits one authentic JSON line then simulates USB disconnect via stderr + non-zero exit
        stub = _write_exec_script(
            self.tmp_path / "fake_rtl_433.py",
            """
import sys
print('{"time":"2026-12-17 12:00:01","model":"Oregon-THGR122N","id":42,"rssi":-9.5}', flush=True)
print("LIBUSB_ERROR_NO_DEVICE: USB device disconnected", file=sys.stderr, flush=True)
sys.exit(1)
""",
        )
        out_dir = self.tmp_path / "out"
        sleeps = []
        runner = RtlCaptureRunner(
            mode="ism433",
            out_dir=out_dir,
            binary=str(stub),
            backoff_base_sec=1.0,
            backoff_cap_sec=3.0,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(self.tmp_path / "no_sys"),
            use_libusb=False,
            sleep_fn=lambda s: sleeps.append(s),
        )
        res = runner.run(max_cycles=3)
        self.assertEqual(res["state"], STATE_STANDBY)
        self.assertEqual(res["disconnect_count"], 3)
        self.assertEqual(res["frames_captured"], 3)
        self.assertEqual(res["backoff_history"], [1.0, 2.0, 3.0])
        self.assertEqual(sleeps, [1.0, 2.0])

        # Disconnect events logged separately from RF frame JSONL
        events = [json.loads(line) for line in (out_dir / "events.jsonl").read_text().splitlines()]
        self.assertEqual(len(events), 3)
        self.assertTrue(all(e["event"] == "usb_disconnect" for e in events))

        capture_files = list(out_dir.glob("capture_ism433_*.jsonl"))
        self.assertGreaterEqual(len(capture_files), 1)

    def test_capture_rss_ceiling_blocks_launch(self) -> None:
        usbfs = _create_fake_usbfs_rtl(self.tmp_path, bus=1, dev=2, mode=0o600)
        stub = _write_exec_script(
            self.tmp_path / "fake_dump1090.py",
            "print('*8D4840D6202CC371C32CE0576098;')\n",
        )
        out_dir = self.tmp_path / "out"
        runner = RtlCaptureRunner(
            mode="adsb1090",
            out_dir=out_dir,
            binary=str(stub),
            rss_ceiling_mb=340.0,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(self.tmp_path / "no_sys"),
            use_libusb=False,
            rss_fn=lambda _pids: {"total_rss_mb": 345.0},
        )
        res = runner.run(once=True)
        self.assertEqual(res["state"], STATE_STANDBY)
        self.assertTrue(res["reason"].startswith("RSS_BUDGET_EXCEEDED"))
        self.assertEqual(res["frames_captured"], 0)

    def test_capture_live_rotation_within_budget(self) -> None:
        usbfs = _create_fake_usbfs_rtl(self.tmp_path, bus=1, dev=2, mode=0o600)
        # Emit frames steadily while the child stays alive so the live select loop writes them.
        stub = _write_exec_script(
            self.tmp_path / "fake_rtl_433_live_rotate.py",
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
        out_dir = self.tmp_path / "out"
        budget = 1500
        runner = RtlCaptureRunner(
            mode="ism433",
            out_dir=out_dir,
            binary=str(stub),
            max_output_bytes=budget,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(self.tmp_path / "no_sys"),
            use_libusb=False,
        )
        res = runner.run(once=True)
        self.assertEqual(res["frames_captured"], 20)
        self.assertIsNotNone(res["output_file"])

        output_path = Path(res["output_file"])
        backup_1 = Path(f"{output_path}.1")
        backup_2 = Path(f"{output_path}.2")
        backup_3 = Path(f"{output_path}.3")
        self.assertTrue(output_path.is_file())
        self.assertTrue(backup_1.is_file())
        self.assertFalse(backup_3.exists())

        retained_files = [p for p in (output_path, backup_1, backup_2) if p.is_file()]
        total_bytes = sum(p.stat().st_size for p in retained_files)
        self.assertLessEqual(total_bytes, budget)

        active_records = [json.loads(l) for l in output_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        all_retained_ids = [
            json.loads(l)["id"]
            for p in retained_files
            for l in p.read_text(encoding="utf-8").splitlines()
            if l.strip()
        ]
        # Newest frame must be preserved in active file; oldest frame must have been rotated out.
        self.assertEqual(active_records[-1]["id"], 20)
        self.assertNotIn(1, all_retained_ids)

        status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["frames_captured"], 20)
        events = [json.loads(l) for l in (out_dir / "events.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "process_exited")

    def test_capture_post_exit_drain_rotation_within_budget(self) -> None:
        usbfs = _create_fake_usbfs_rtl(self.tmp_path, bus=1, dev=2, mode=0o600)
        # Write a full burst exceeding budget and exit immediately so post-exit drain processes the backlog.
        stub = _write_exec_script(
            self.tmp_path / "fake_rtl_433_drain_rotate.py",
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
        out_dir = self.tmp_path / "out"
        budget = 1500
        runner = RtlCaptureRunner(
            mode="ism433",
            out_dir=out_dir,
            binary=str(stub),
            max_output_bytes=budget,
            dev_bus_usb_root=str(usbfs),
            sys_usb_root=str(self.tmp_path / "no_sys"),
            use_libusb=False,
        )
        res = runner.run(once=True)
        self.assertEqual(res["frames_captured"], 25)
        self.assertIsNotNone(res["output_file"])

        output_path = Path(res["output_file"])
        backup_1 = Path(f"{output_path}.1")
        backup_2 = Path(f"{output_path}.2")
        backup_3 = Path(f"{output_path}.3")
        self.assertTrue(output_path.is_file())
        self.assertTrue(backup_1.is_file())
        self.assertFalse(backup_3.exists())

        retained_files = [p for p in (output_path, backup_1, backup_2) if p.is_file()]
        total_bytes = sum(p.stat().st_size for p in retained_files)
        self.assertLessEqual(total_bytes, budget)

        active_records = [json.loads(l) for l in output_path.read_text(encoding="utf-8").splitlines() if l.strip()]
        all_retained_ids = [
            json.loads(l)["id"]
            for p in retained_files
            for l in p.read_text(encoding="utf-8").splitlines()
            if l.strip()
        ]
        # Newest drained frame must be preserved; oldest frames must have been rotated out.
        self.assertEqual(active_records[-1]["id"], 25)
        self.assertNotIn(1, all_retained_ids)

        status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
        self.assertEqual(status["frames_captured"], 25)
        events = [json.loads(l) for l in (out_dir / "events.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "process_exited")


class TestSoakAndGates(_TempDirTestCase):
    def test_gates_block_production_until_all_three_pass(self) -> None:
        out_dir = self.tmp_path / "out"
        out_dir.mkdir()

        # Initially all pending -> Gate 4 blocked
        res0 = evaluate_all_gates(out_dir)
        self.assertIs(res0["graduation_ready"], False)
        self.assertEqual(res0["gates"][3]["status"], "BLOCKED")

        # Write passing Gate 1 (>= 60s), Gate 2 (>= 1 real frame), Gate 3 (20m soak < 350 MB, 0 OOM)
        (out_dir / "latest_probe.json").write_text(
            json.dumps({
                "overall_status": "PASS",
                "power_mode": "powered-y-cable",
                "checks": {
                    "dev_bus_usb_permissions": {"status": "PASS"},
                    "otg_vbus": {"status": "PASS", "usb_reset_detected": False},
                    "rtl_test": {
                        "status": "PASS",
                        "elapsed_sec": 62.5,
                        "metrics": {"tuner": "Rafael Micro R820T", "ppm_offset": 2.0},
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
        sim_clock = [1000.0]

        def _fake_sleep(dt: float) -> None:
            sim_clock[0] += dt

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
            },
            oom_fn=lambda: {"accessible": True, "oom_events": []},
            sleep_fn=_fake_sleep,
            monotonic_fn=lambda: sim_clock[0],
        )
        self.assertEqual(soak_report["status"], "PASS")
        self.assertEqual(soak_report["elapsed_sec"], 1200.0)

        res1 = evaluate_all_gates(out_dir)
        self.assertIs(res1["graduation_ready"], True)
        self.assertEqual([g["status"] for g in res1["gates"]], ["PASS", "PASS", "PASS", "READY"])

    def test_gate1_rejects_short_probe_and_gate3_rejects_rss_breach(self) -> None:
        out_dir = self.tmp_path / "out"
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
                "elapsed_sec": 1200.0,
                "peak_total_rss_mb": 362.0,
                "duration_nominal_sec": 1200.0,
                "new_oom_events": [],
            })
        )
        res = evaluate_all_gates(out_dir)
        self.assertIs(res["graduation_ready"], False)
        self.assertEqual(res["gates"][0]["status"], "FAIL")
        self.assertEqual(res["gates"][2]["status"], "FAIL")
        self.assertEqual(res["gates"][3]["status"], "BLOCKED")


class TestIsolationAndDirectCli(_TempDirTestCase):
    def test_production_supervisors_untouched(self) -> None:
        watchdog = (REPO_ROOT / "deck" / "deck_watchdog.sh").read_text(encoding="utf-8")
        boot_sh = (REPO_ROOT / "boot" / "99-deck.sh").read_text(encoding="utf-8")
        self.assertNotIn("rtl_sdr", watchdog)
        self.assertNotIn("deck/lab", watchdog)
        self.assertNotIn("rtl_sdr", boot_sh)

    def test_direct_script_execution_chroot_style(self) -> None:
        out_dir = self.tmp_path / "cli_out"
        for script_args in (
            [str(LAB_DIR / "probe.py"), "--out-dir", str(out_dir)],
            [str(LAB_DIR / "capture.py"), "--mode", "ism433", "--once", "--out-dir", str(out_dir)],
            [str(LAB_DIR / "capture.py"), "--mode", "adsb1090", "--once", "--out-dir", str(out_dir)],
        ):
            proc = subprocess.run(
                [sys.executable, *script_args],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"{script_args} failed: {proc.stderr}")

        # gates.py returns exit code 1 while graduation gates are not yet passed
        proc_gates = subprocess.run(
            [sys.executable, str(LAB_DIR / "gates.py"), "--out-dir", str(out_dir)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc_gates.returncode, 1)
        self.assertIn("BLOCKED", proc_gates.stdout)


if __name__ == "__main__":
    unittest.main()
