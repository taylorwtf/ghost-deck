"""Unit tests for the isolated dual-path GNSS lab probe (deck/lab/gnss_probe/)."""

from __future__ import annotations

import errno
import json
import os
import pty
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.gnss_probe import (
    DIAG_GNSS_LOG_CODES,
    DIAG_SUBSYS_GNSS_SOC,
    ENV_OPT_IN,
    STATE_LIVE_USB_NMEA,
    STATE_LIVE_USB_UBX,
    STATE_STANDBY_DIAG_BUSY,
    STATE_STANDBY_LOCK_CONTENTION,
    STATE_STANDBY_NO_FIX,
    STATE_STANDBY_NO_USB_SERIAL,
    STATE_STANDBY_OPT_IN_DISABLED,
    STATE_STANDBY_USB_PERM_DENIED,
)
from deck.lab.gnss_probe.gates import evaluate_all_gates
from deck.lab.gnss_probe.io_utils import (
    acquire_exclusive_lock,
    append_jsonl,
    release_exclusive_lock,
    write_json_atomic,
)
from deck.lab.gnss_probe.modem_audit import find_diag_conflicts, run_modem_audit
from deck.lab.gnss_probe.nmea_capture import (
    GnssFixAggregator,
    PosixSerialReader,
    SelfHealingGnssCapture,
    SerialDisconnectError,
    UBX_CLASS_NAV,
    UBX_ID_NAV_PVT,
    UBX_NAV_PVT_LEN,
    build_ubx_frame,
    compute_nmea_checksum,
    extract_ubx_nav_pvt_frames,
    parse_gga,
    parse_gsv,
    parse_rmc,
    parse_ubx_nav_pvt,
    verify_nmea_checksum,
)
from deck.lab.gnss_probe.probe import run_hardware_preflight, run_probe
from deck.lab.gnss_probe.verify import verify_run


def make_nmea(body: str) -> str:
    return f"${body}*{compute_nmea_checksum(body):02X}"


def make_ubx_nav_pvt_bytes(
    *,
    year: int = 2026,
    month: int = 12,
    day: int = 18,
    hour: int = 12,
    minute: int = 34,
    sec: int = 56,
    fix_type: int = 3,
    gnss_fix_ok: bool = True,
    num_sv: int = 9,
    lat_deg: float = 37.7749,
    lon_deg: float = -122.4194,
    hmsl_m: float = 15.25,
) -> bytes:
    payload = bytearray(UBX_NAV_PVT_LEN)
    struct.pack_into("<I", payload, 0, 123456)  # iTOW
    struct.pack_into("<HBBBBB", payload, 4, year, month, day, hour, minute, sec)
    payload[11] = 0x07  # valid date/time
    payload[20] = fix_type
    payload[21] = 0x01 if gnss_fix_ok else 0x00
    payload[23] = num_sv
    struct.pack_into(
        "<iiii",
        payload,
        24,
        int(round(lon_deg * 1e7)),
        int(round(lat_deg * 1e7)),
        int(round((hmsl_m + 30.0) * 1000)),
        int(round(hmsl_m * 1000)),
    )
    return build_ubx_frame(UBX_CLASS_NAV, UBX_ID_NAV_PVT, bytes(payload))


class TestNmeaAndUbxParsing(unittest.TestCase):
    def test_nmea_checksum_valid_and_malformed(self) -> None:
        valid = make_nmea("GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,")
        ok, body = verify_nmea_checksum(valid)
        self.assertTrue(ok)
        self.assertTrue(body and body.startswith("GPGGA,"))

        # Corrupt checksum
        bad_csum = valid[:-2] + "FF"
        self.assertEqual(verify_nmea_checksum(bad_csum), (False, None))
        # Missing '*'
        self.assertEqual(verify_nmea_checksum("$GPGGA,123519"), (False, None))
        # Truncated
        self.assertEqual(verify_nmea_checksum("$GPGGA*4"), (False, None))
        # Empty / garbage
        self.assertEqual(verify_nmea_checksum(""), (False, None))
        self.assertEqual(verify_nmea_checksum("not-nmea"), (False, None))

    def test_gga_gsv_rmc_and_aggregator_live_and_standby_no_fix(self) -> None:
        gsv1 = make_nmea("GPGSV,2,1,06,02,59,070,42,04,45,190,38,07,30,120,35,09,15,310,")
        gsv2 = make_nmea("GPGSV,2,2,06,12,25,210,41,19,10,045,34")
        rmc_valid = make_nmea("GNRMC,123519,A,3746.4940,N,12225.1640,W,0.5,180.0,181226,,,A")
        gga_valid = make_nmea("GNGGA,123519,3746.4940,N,12225.1640,W,1,08,0.9,15.4,M,-30.0,M,,")

        p_gsv1 = parse_gsv(gsv1)
        self.assertIsNotNone(p_gsv1)
        self.assertEqual(len(p_gsv1["satellites"]), 4)
        self.assertEqual(p_gsv1["satellites"][0]["cn0"], 42)
        self.assertIsNone(p_gsv1["satellites"][3]["cn0"])

        p_rmc = parse_rmc(rmc_valid)
        self.assertIsNotNone(p_rmc)
        self.assertTrue(p_rmc["fix_valid"])
        self.assertEqual(p_rmc["utc_time"], "2026-12-18T12:35:19Z")
        self.assertAlmostEqual(p_rmc["lat"], 37.7749, places=4)
        self.assertAlmostEqual(p_rmc["lon"], -122.4194, places=4)

        p_gga = parse_gga(gga_valid)
        self.assertIsNotNone(p_gga)
        self.assertTrue(p_gga["fix_valid"])
        self.assertEqual(p_gga["sats"], 8)
        self.assertAlmostEqual(p_gga["alt"], 15.4, places=1)

        agg = GnssFixAggregator(device="/dev/ttyACM0")
        self.assertIsNone(agg.feed_nmea_line(gsv1))
        self.assertIsNone(agg.feed_nmea_line(gsv2))
        self.assertIsNone(agg.feed_nmea_line(rmc_valid))
        rec = agg.feed_nmea_line(gga_valid, now_ts=1700000000.0)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["state"], STATE_LIVE_USB_NMEA)
        self.assertTrue(rec["fix_valid"])
        self.assertEqual(rec["sats"], 8)
        # Mean of [42, 38, 35, 41, 34] = 38.0
        self.assertAlmostEqual(rec["cn0"], 38.0, places=2)
        self.assertEqual(rec["cn0_sv_count"], 5)
        self.assertEqual(rec["utc_time"], "2026-12-18T12:35:19Z")

        # Indoor / no-fix GGA (fix_quality=0) and void RMC ('V') -> ZERO-MOCK null coords
        rmc_void = make_nmea("GNRMC,123520,V,,,,,,,181226,,,N")
        gga_nofix = make_nmea("GNGGA,123520,,,,,0,00,,,M,,M,,")
        agg.feed_nmea_line(rmc_void)
        nofix = agg.feed_nmea_line(gga_nofix, now_ts=1700000001.0)
        self.assertIsNotNone(nofix)
        self.assertEqual(nofix["state"], STATE_STANDBY_NO_FIX)
        self.assertFalse(nofix["fix_valid"])
        self.assertIsNone(nofix["lat"])
        self.assertIsNone(nofix["lon"])
        self.assertIsNone(nofix["alt"])

    def test_ubx_nav_pvt_valid_corrupt_and_nofix(self) -> None:
        raw = make_ubx_nav_pvt_bytes(lat_deg=-33.8688, lon_deg=151.2093, hmsl_m=42.5, num_sv=10)
        parsed = parse_ubx_nav_pvt(raw)
        self.assertIsNotNone(parsed)
        self.assertTrue(parsed["fix_valid"])
        self.assertAlmostEqual(parsed["lat"], -33.8688, places=4)
        self.assertAlmostEqual(parsed["lon"], 151.2093, places=4)
        self.assertAlmostEqual(parsed["alt"], 42.5, places=2)
        self.assertEqual(parsed["sats"], 10)
        self.assertEqual(parsed["utc_time"], "2026-12-18T12:34:56Z")

        # Corrupt checksum byte
        corrupt = bytearray(raw)
        corrupt[-1] ^= 0xFF
        self.assertIsNone(parse_ubx_nav_pvt(bytes(corrupt)))

        # Stream extraction with leading noise
        buf = bytearray(b"\x00\x01noise" + raw)
        frames = extract_ubx_nav_pvt_frames(buf)
        self.assertEqual(len(frames), 1)
        agg = GnssFixAggregator(device="/dev/ttyACM0")
        rec = agg.feed_ubx_nav_pvt(frames[0])
        self.assertEqual(rec["state"], STATE_LIVE_USB_UBX)

        # No-fix UBX frame -> STANDBY_NO_FIX with None coords
        nofix_raw = make_ubx_nav_pvt_bytes(fix_type=0, gnss_fix_ok=False, num_sv=0)
        nofix_parsed = parse_ubx_nav_pvt(nofix_raw)
        self.assertIsNotNone(nofix_parsed)
        self.assertFalse(nofix_parsed["fix_valid"])
        self.assertIsNone(nofix_parsed["lat"])
        self.assertIsNone(nofix_parsed["lon"])
        self.assertIsNone(nofix_parsed["alt"])


class TestOptInLockAndPreflight(unittest.TestCase):
    def test_opt_in_disabled_exits_cleanly_zero_synthetic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            code, report = run_probe(out_dir=out_dir, env={})
            self.assertEqual(code, 0)
            self.assertEqual(report["state"], STATE_STANDBY_OPT_IN_DISABLED)
            self.assertEqual(report["synthetic_rows"], 0)
            status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["state"], STATE_STANDBY_OPT_IN_DISABLED)
            self.assertIsNone(status["lat"])
            self.assertIsNone(status["lon"])
            self.assertFalse((out_dir / "gnss_lab.jsonl").exists())

            # Also verify CLI invocation without DECK_LAB_GNSS_PROBE=1
            clean_env = {k: v for k, v in os.environ.items() if k != ENV_OPT_IN}
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck" / "lab" / "gnss_probe" / "probe.py"),
                    "--out-dir",
                    str(out_dir),
                    "--json",
                ],
                env=clean_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            cli_report = json.loads(proc.stdout)
            self.assertEqual(cli_report["state"], STATE_STANDBY_OPT_IN_DISABLED)

    def test_no_usb_serial_and_perm_denied_and_preflight_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev_root = root / "dev"
            usb_bus = root / "dev" / "bus" / "usb" / "001"
            proc_root = root / "proc"
            sys_root = root / "sys"
            out_dir = root / "out"
            for d in (
                dev_root,
                usb_bus,
                proc_root,
                sys_root / "bus" / "usb" / "drivers" / "cdc_acm",
                sys_root / "bus" / "usb-serial" / "drivers" / "cp210x",
                sys_root / "bus" / "usb" / "devices",
                sys_root / "class" / "udc" / "7000000.dwc3",
                sys_root / "class" / "power_supply" / "usb",
            ):
                d.mkdir(parents=True, exist_ok=True)

            (usb_bus / "002").write_bytes(b"")
            (proc_root / "modules").write_text("usbserial 40960 1 ftdi_sio\n", encoding="utf-8")
            (sys_root / "class" / "power_supply" / "usb" / "online").write_text("1\n", encoding="utf-8")

            # 1. No ttyACM*/ttyUSB* -> STANDBY_NO_USB_SERIAL
            code, report = run_probe(
                out_dir=out_dir,
                env={ENV_OPT_IN: "1"},
                dev_root=str(dev_root),
                usb_bus_root=str(root / "dev" / "bus" / "usb"),
                proc_root=str(proc_root),
                sys_root=str(sys_root),
                diag_path=str(dev_root / "diag"),
                qmux_paths=(),
            )
            self.assertEqual(code, 0)
            self.assertEqual(report["state"], STATE_STANDBY_NO_USB_SERIAL)
            self.assertEqual(report["synthetic_rows"], 0)
            self.assertFalse((out_dir / "gnss_lab.jsonl").exists())

            drivers = report["preflight"]["kernel_serial_drivers"]["drivers"]
            self.assertTrue(drivers["cdc_acm"]["present"])
            self.assertTrue(drivers["usbserial"]["present"])
            self.assertTrue(drivers["cp210x"]["present"])
            self.assertFalse(drivers["pl2303"]["present"])
            self.assertEqual(report["preflight"]["dev_bus_usb"]["node_count"], 1)
            self.assertEqual(report["preflight"]["otg_vbus"]["udc_controllers"], ["7000000.dwc3"])

            # 2. Present /dev/ttyACM0 but permission denied -> STANDBY_USB_PERM_DENIED
            tty_dev = dev_root / "ttyACM0"
            tty_dev.write_bytes(b"")
            code2, report2 = run_probe(
                out_dir=out_dir,
                env={ENV_OPT_IN: "1"},
                dev_root=str(dev_root),
                usb_bus_root=str(root / "dev" / "bus" / "usb"),
                proc_root=str(proc_root),
                sys_root=str(sys_root),
                diag_path=str(dev_root / "diag"),
                qmux_paths=(),
                access_fn=lambda p, m: False if p == str(tty_dev) else os.access(p, m),
            )
            self.assertEqual(code2, 0)
            self.assertEqual(report2["state"], STATE_STANDBY_USB_PERM_DENIED)

    def test_lockfile_contention_returns_standby_lock_contention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            lock_path = out_dir / "gnss_probe.lock"
            fd = acquire_exclusive_lock(lock_path)
            self.assertIsNotNone(fd)
            try:
                code, report = run_probe(
                    out_dir=out_dir,
                    env={ENV_OPT_IN: "1"},
                    lock_path=lock_path,
                )
                self.assertEqual(code, 0)
                self.assertEqual(report["state"], STATE_STANDBY_LOCK_CONTENTION)
                self.assertEqual(report["synthetic_rows"], 0)
            finally:
                release_exclusive_lock(fd)

    def test_default_zero_capture_seconds_exits_after_preflight_with_usable_device(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev_root = root / "dev"
            proc_root = root / "proc"
            sys_root = root / "sys"
            out_dir = root / "out"
            lock_path = out_dir / "gnss_probe.lock"
            for d in (dev_root, proc_root, sys_root):
                d.mkdir(parents=True, exist_ok=True)
            tty_dev = dev_root / "ttyACM0"
            tty_dev.write_bytes(b"")

            reader_factory_calls = 0

            def _unexpected_reader_factory(dev: str, baud: int) -> Any:
                nonlocal reader_factory_calls
                reader_factory_calls += 1
                raise AssertionError("live capture must not start when capture_seconds == 0.0")

            code, report = run_probe(
                out_dir=out_dir,
                env={ENV_OPT_IN: "1"},
                dev_root=str(dev_root),
                usb_bus_root=str(root / "dev" / "bus" / "usb"),
                proc_root=str(proc_root),
                sys_root=str(sys_root),
                diag_path=str(dev_root / "diag"),
                qmux_paths=(),
                lock_path=lock_path,
                reader_factory=_unexpected_reader_factory,
            )

            self.assertEqual(code, 0)
            self.assertEqual(report["state"], "USB_SERIAL_READY")
            self.assertEqual(report["synthetic_rows"], 0)
            self.assertEqual(reader_factory_calls, 0)
            status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["state"], "USB_SERIAL_READY")
            self.assertEqual(status["device"], str(tty_dev))
            written_report = json.loads((out_dir / "latest_probe.json").read_text(encoding="utf-8"))
            self.assertEqual(written_report["state"], "USB_SERIAL_READY")

            # Verify gnss_probe.lock was released cleanly
            fd = acquire_exclusive_lock(lock_path)
            self.assertIsNotNone(fd)
            release_exclusive_lock(fd)

    def test_unbounded_capture_seconds_negative_and_none_run_until_signal(self) -> None:
        for capture_seconds in (-1.0, None):
            with self.subTest(capture_seconds=capture_seconds):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    dev_root = root / "dev"
                    proc_root = root / "proc"
                    sys_root = root / "sys"
                    out_dir = root / "out"
                    lock_path = out_dir / "gnss_probe.lock"
                    for d in (dev_root, proc_root, sys_root):
                        d.mkdir(parents=True, exist_ok=True)
                    tty_dev = dev_root / "ttyACM0"
                    tty_dev.write_bytes(b"")

                    read_calls = 0
                    created_readers: List[Any] = []

                    class _SignalStoppingReader:
                        def __init__(self) -> None:
                            self.closed = False

                        def open(self) -> None:
                            self.closed = False

                        def read_chunk(self, timeout: float = 0.1, max_bytes: int = 4096) -> bytes:
                            nonlocal read_calls
                            read_calls += 1
                            if read_calls >= 3:
                                os.kill(os.getpid(), signal.SIGTERM)
                            return b""

                        def close(self) -> None:
                            self.closed = True

                    def _factory(_dev: str, _baud: int) -> _SignalStoppingReader:
                        r = _SignalStoppingReader()
                        created_readers.append(r)
                        return r

                    code, report = run_probe(
                        out_dir=out_dir,
                        env={ENV_OPT_IN: "1"},
                        dev_root=str(dev_root),
                        usb_bus_root=str(root / "dev" / "bus" / "usb"),
                        proc_root=str(proc_root),
                        sys_root=str(sys_root),
                        diag_path=str(dev_root / "diag"),
                        qmux_paths=(),
                        lock_path=lock_path,
                        capture_seconds=capture_seconds,
                        reader_factory=_factory,
                    )

                    self.assertEqual(code, 0)
                    self.assertEqual(read_calls, 3)
                    self.assertEqual(len(created_readers), 1)
                    self.assertTrue(created_readers[0].closed)
                    self.assertEqual(report["state"], STATE_STANDBY_NO_FIX)

                    # Lock must be released after signal-driven exit
                    fd = acquire_exclusive_lock(lock_path)
                    self.assertIsNotNone(fd)
                    release_exclusive_lock(fd)


class TestReadOnlyModemAudit(unittest.TestCase):
    def test_detects_lte_watch_and_diag_fd_holder_skips_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev_root = root / "dev"
            proc_root = root / "proc"
            dev_root.mkdir()
            proc_root.mkdir()
            diag_path = dev_root / "diag"
            diag_path.write_bytes(b"")

            # Fake process 1234 running lte_watch.py
            p1 = proc_root / "1234"
            (p1 / "fd").mkdir(parents=True)
            (p1 / "cmdline").write_bytes(b"python3\0/root/deck/lte/lte_watch.py\0")

            # Fake process 5678 holding /dev/diag fd
            p2 = proc_root / "5678"
            (p2 / "fd").mkdir(parents=True)
            (p2 / "cmdline").write_bytes(b"/data/local/tmp/adb_bridge\0")
            os.symlink(str(diag_path), str(p2 / "fd" / "3"))

            lte_pids, holder_pids = find_diag_conflicts(
                diag_path=str(diag_path),
                proc_root=str(proc_root),
                self_pid=99999,
            )
            self.assertEqual(lte_pids, [1234])
            self.assertEqual(holder_pids, [5678])

            audit = run_modem_audit(
                diag_path=str(diag_path),
                dev_root=str(dev_root),
                proc_root=str(proc_root),
                qmux_paths=(),
                self_pid=99999,
            )
            self.assertEqual(audit["audit_mode"], "READ_ONLY")
            self.assertFalse(audit["diag_opened"])
            self.assertEqual(audit["diag_gnss"]["state"], STATE_STANDBY_DIAG_BUSY)
            self.assertTrue(audit["diag_gnss"]["diag_busy"])
            self.assertFalse(audit["diag_gnss"]["probe_allowed_now"])
            self.assertEqual(audit["diag_gnss"]["subsystem_id"], DIAG_SUBSYS_GNSS_SOC)
            codes = {c["code_int"] for c in audit["diag_gnss"]["log_codes"]}
            self.assertEqual(codes, set(DIAG_GNSS_LOG_CODES.keys()))

    def test_idle_diag_and_smdcntl_qmi_loc_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev_root = root / "dev"
            proc_root = root / "proc"
            qmux_dir = root / "dev" / "socket" / "qmux_gps"
            dev_root.mkdir(parents=True)
            proc_root.mkdir(parents=True)
            qmux_dir.mkdir(parents=True)
            (qmux_dir / "qmux_connect_socket").write_bytes(b"")
            (dev_root / "smdcntl0").write_bytes(b"")
            diag_path = dev_root / "diag"
            diag_path.write_bytes(b"")

            audit = run_modem_audit(
                diag_path=str(diag_path),
                dev_root=str(dev_root),
                proc_root=str(proc_root),
                qmux_paths=(str(qmux_dir),),
                self_pid=99999,
            )
            self.assertFalse(audit["diag_opened"])
            self.assertEqual(audit["qmi_loc"]["readiness"], "QMUX_GPS_SOCKET_PRESENT")
            self.assertEqual(audit["qmi_loc"]["smdcntl_count"], 1)
            self.assertEqual(audit["diag_gnss"]["state"], "DIAG_IDLE_MAINTENANCE_CANDIDATE")
            self.assertTrue(audit["diag_gnss"]["probe_allowed_now"])


class _ScriptedSerialReader:
    """Deterministic fake serial reader for testing live capture and unplug-replug recovery."""

    def __init__(self, script: List[Any]) -> None:
        self._script = list(script)
        self.opened = False
        self.closed = False

    def open(self) -> None:
        self.opened = True
        self.closed = False

    def read_chunk(self, timeout: float = 0.1, max_bytes: int = 4096) -> bytes:
        if not self._script:
            raise SerialDisconnectError(errno.ENODEV, "end of scripted stream")
        item = self._script.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


class TestSelfHealingRecoveryAndGates(unittest.TestCase):
    def _nmea_fix_burst(self, count: int, start_sec: int = 10) -> bytes:
        lines: List[str] = []
        lines.append(make_nmea("GPGSV,1,1,05,02,55,070,41,04,44,180,39,07,32,110,37,09,22,290,35"))
        for i in range(count):
            sec = start_sec + i
            hms = f"1235{sec:02d}"
            lines.append(make_nmea(f"GNRMC,{hms},A,3746.4940,N,12225.1640,W,0.1,90.0,181226,,,A"))
            lines.append(make_nmea(f"GNGGA,{hms},3746.4940,N,12225.1640,W,1,08,0.9,15.4,M,-30.0,M,,"))
        return ("\r\n".join(lines) + "\r\n").encode("ascii")

    def test_unplug_replug_recovery_and_backoff_and_verify_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            # Cycle 1: connected -> 6 fixes -> EIO unplug
            # Cycle 2: device absent -> backoff
            # Cycle 3: replugged -> 6 more fixes -> stop
            device_sequence: List[Tuple[Optional[str], str]] = [
                ("/dev/ttyACM0", "USB_SERIAL_READY"),
                (None, STATE_STANDBY_NO_USB_SERIAL),
                ("/dev/ttyACM0", "USB_SERIAL_READY"),
            ]
            readers: List[_ScriptedSerialReader] = []

            def _finder() -> Tuple[Optional[str], str]:
                if device_sequence:
                    return device_sequence.pop(0)
                return None, STATE_STANDBY_NO_USB_SERIAL

            def _factory(dev: str, baud: int) -> _ScriptedSerialReader:
                idx = len(readers)
                if idx == 0:
                    r = _ScriptedSerialReader(
                        [
                            self._nmea_fix_burst(6, start_sec=10),
                            SerialDisconnectError(errno.EIO, "USB receiver unplugged"),
                        ]
                    )
                else:
                    r = _ScriptedSerialReader(
                        [
                            self._nmea_fix_burst(6, start_sec=20),
                        ]
                    )
                readers.append(r)
                return r

            cap = SelfHealingGnssCapture(
                out_dir=out_dir,
                device_finder=_finder,
                reader_factory=_factory,
                initial_backoff_s=1.0,
                max_backoff_s=4.0,
                sleep_fn=lambda _s: None,
            )
            cap.run(max_cycles=3)

            self.assertEqual(cap.fix_count, 12)
            # All opened readers were cleanly closed
            self.assertEqual(len(readers), 2)
            self.assertTrue(all(r.closed for r in readers))
            # Backoff increased and stayed capped
            self.assertGreaterEqual(len(cap.backoff_history), 2)
            self.assertTrue(all(b <= 4.0 for b in cap.backoff_history))

            # Write a valid read-only modem audit artifact so verify_run can check all components
            audit = run_modem_audit(
                diag_path=str(Path(tmp) / "missing_diag"),
                dev_root=tmp,
                proc_root=tmp,
                qmux_paths=(),
            )
            write_json_atomic(out_dir / "modem_audit.json", audit)

            # Status should be reset to LIVE or STANDBY cleanly; verify_run should PASS
            ver = verify_run(out_dir=out_dir, min_consecutive_fixes=10, require_recovery=True)
            self.assertTrue(ver["passed"], msg=json.dumps(ver, indent=2))
            self.assertTrue(ver["checks"]["consecutive_3d_fixes"]["passed"])
            self.assertTrue(ver["checks"]["unplug_replug_recovery"]["passed"])
            self.assertTrue(ver["checks"]["geojson_projection"]["passed"])
            self.assertEqual(ver["checks"]["geojson_projection"]["feature_count"], 12)

            # Graduation gates: Gate 1 & Gate 3 PASS, Gate 2 PENDING -> Gate 4 BLOCKED
            gates_before = evaluate_all_gates(out_dir)
            self.assertFalse(gates_before["graduation_ready"])
            by_gate = {g["gate"]: g for g in gates_before["gates"]}
            self.assertEqual(by_gate[1]["status"], "PASS")
            self.assertEqual(by_gate[2]["status"], "PENDING")
            self.assertEqual(by_gate[3]["status"], "PASS")
            self.assertEqual(by_gate[4]["status"], "BLOCKED")

            # Add failing soak (>= 350 MB RSS) -> Gate 2 FAIL, Gate 4 still BLOCKED
            write_json_atomic(
                out_dir / "latest_soak.json",
                {
                    "status": "PASS",
                    "duration_nominal_sec": 1200,
                    "peak_total_rss_mb": 355.2,
                    "new_oom_events": [],
                },
            )
            gates_oom = evaluate_all_gates(out_dir)
            self.assertFalse(gates_oom["graduation_ready"])
            self.assertEqual(gates_oom["gates"][1]["status"], "FAIL")

            # Add passing 20-minute soak (< 350 MB RSS, 0 OOM) -> Gate 4 READY
            write_json_atomic(
                out_dir / "latest_soak.json",
                {
                    "status": "PASS",
                    "duration_nominal_sec": 1200,
                    "peak_total_rss_mb": 212.4,
                    "new_oom_events": [],
                },
            )
            gates_after = evaluate_all_gates(out_dir)
            self.assertTrue(gates_after["graduation_ready"])
            self.assertEqual(gates_after["gates"][3]["status"], "READY")

    def test_posix_serial_reader_over_pty_and_clean_eof_close(self) -> None:
        master_fd, slave_fd = pty.openpty()
        slave_name = os.ttyname(slave_fd)
        reader = PosixSerialReader(slave_name, baud=9600)
        try:
            reader.open()
            self.assertIsNotNone(reader.fd)
            sample = (make_nmea("GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,") + "\r\n").encode("ascii")
            os.write(master_fd, sample)
            chunk = reader.read_chunk(timeout=1.0)
            self.assertIn(b"$GPGGA", chunk)
        finally:
            reader.close()
            self.assertIsNone(reader.fd)
            for fd in (master_fd, slave_fd):
                try:
                    os.close(fd)
                except OSError:
                    pass

    def test_zero_duration_capture_bounds_connected_reader_to_one_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            read_calls = 0
            readers: List[Any] = []

            class _CountingReader:
                def __init__(self, chunk: bytes) -> None:
                    self._chunk = chunk
                    self.opened = False
                    self.closed = False

                def open(self) -> None:
                    self.opened = True
                    self.closed = False

                def read_chunk(self, timeout: float = 0.1, max_bytes: int = 4096) -> bytes:
                    nonlocal read_calls
                    read_calls += 1
                    return self._chunk

                def close(self) -> None:
                    self.closed = True

            burst = self._nmea_fix_burst(1, start_sec=10)

            def _factory(_dev: str, _baud: int) -> _CountingReader:
                r = _CountingReader(burst)
                readers.append(r)
                return r

            cap = SelfHealingGnssCapture(
                out_dir=out_dir,
                device_finder=lambda: ("/dev/ttyACM0", "USB_SERIAL_READY"),
                reader_factory=_factory,
                sleep_fn=lambda _s: (_ for _ in ()).throw(AssertionError("unexpected backoff sleep")),
            )
            snap = cap.run(duration_seconds=0.0)

            self.assertEqual(read_calls, 1)
            self.assertEqual(len(readers), 1)
            self.assertTrue(readers[0].opened)
            self.assertTrue(readers[0].closed)
            self.assertEqual(cap.fix_count, 1)
            self.assertEqual(cap.backoff_history, [])
            self.assertEqual(snap["state"], STATE_LIVE_USB_NMEA)

    def test_zero_duration_capture_error_paths_exit_without_backoff_or_fd_leak(self) -> None:
        cases = [
            ("open_permission_error", PermissionError("denied"), None, STATE_STANDBY_USB_PERM_DENIED),
            ("open_os_error", OSError(errno.EBUSY, "busy"), None, STATE_STANDBY_NO_USB_SERIAL),
            (
                "read_disconnect_error",
                None,
                SerialDisconnectError(errno.EIO, "unplugged"),
                STATE_STANDBY_NO_USB_SERIAL,
            ),
        ]
        for label, open_err, read_err, expected_state in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    out_dir = Path(tmp) / "out"
                    readers: List[Any] = []

                    class _FailingReader:
                        def __init__(self) -> None:
                            self.closed = False

                        def open(self) -> None:
                            if open_err is not None:
                                raise open_err

                        def read_chunk(self, timeout: float = 0.1, max_bytes: int = 4096) -> bytes:
                            if read_err is not None:
                                raise read_err
                            return b""

                        def close(self) -> None:
                            self.closed = True

                    def _factory(_dev: str, _baud: int) -> _FailingReader:
                        r = _FailingReader()
                        readers.append(r)
                        return r

                    cap = SelfHealingGnssCapture(
                        out_dir=out_dir,
                        device_finder=lambda: ("/dev/ttyACM0", "USB_SERIAL_READY"),
                        reader_factory=_factory,
                        sleep_fn=lambda _s: (_ for _ in ()).throw(AssertionError("unexpected backoff sleep")),
                    )
                    snap = cap.run(duration_seconds=0.0)

                    self.assertEqual(len(readers), 1)
                    self.assertTrue(readers[0].closed)
                    self.assertEqual(cap.backoff_history, [])
                    self.assertEqual(snap["state"], expected_state)

    def test_capture_unbounded_for_none_and_negative_duration_until_request_stop(self) -> None:
        for duration in (None, -1.0):
            with self.subTest(duration=duration):
                with tempfile.TemporaryDirectory() as tmp:
                    out_dir = Path(tmp) / "out"
                    read_calls = 0
                    reached_multiple_reads = threading.Event()
                    readers: List[Any] = []

                    class _LoopingReader:
                        def __init__(self) -> None:
                            self.closed = False

                        def open(self) -> None:
                            self.closed = False

                        def read_chunk(self, timeout: float = 0.1, max_bytes: int = 4096) -> bytes:
                            nonlocal read_calls
                            read_calls += 1
                            if read_calls >= 3:
                                reached_multiple_reads.set()
                            return b""

                        def close(self) -> None:
                            self.closed = True

                    def _factory(_dev: str, _baud: int) -> _LoopingReader:
                        r = _LoopingReader()
                        readers.append(r)
                        return r

                    cap = SelfHealingGnssCapture(
                        out_dir=out_dir,
                        device_finder=lambda: ("/dev/ttyACM0", "USB_SERIAL_READY"),
                        reader_factory=_factory,
                        sleep_fn=lambda _s: None,
                    )

                    result: Dict[str, Any] = {}

                    def _runner() -> None:
                        result["snap"] = cap.run(duration_seconds=duration, install_signals=False)

                    worker = threading.Thread(target=_runner, daemon=True)
                    worker.start()
                    self.assertTrue(
                        reached_multiple_reads.wait(timeout=2.0),
                        "expected unbounded capture to perform multiple read_chunk calls",
                    )
                    self.assertTrue(worker.is_alive())
                    cap.request_stop()
                    worker.join(timeout=2.0)
                    self.assertFalse(worker.is_alive())
                    self.assertGreaterEqual(read_calls, 3)
                    self.assertEqual(len(readers), 1)
                    self.assertTrue(readers[0].closed)
                    self.assertEqual(result["snap"]["state"], STATE_STANDBY_NO_FIX)


if __name__ == "__main__":
    unittest.main()
