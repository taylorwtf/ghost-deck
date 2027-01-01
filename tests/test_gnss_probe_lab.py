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
import time
import unittest
from unittest import mock
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.gnss_probe import (
    DEFAULT_OUT_DIR,
    DIAG_GNSS_LOG_CODES,
    DIAG_SUBSYS_GNSS_SOC,
    ENV_OPT_IN,
    LAB_PROC_PATTERNS,
    STATE_LIVE_USB_NMEA,
    STATE_LIVE_USB_UBX,
    STATE_STANDBY_DIAG_BUSY,
    STATE_STANDBY_LOCK_CONTENTION,
    STATE_STANDBY_NO_FIX,
    STATE_STANDBY_NO_USB_SERIAL,
    STATE_STANDBY_OPT_IN_DISABLED,
    STATE_STANDBY_USB_PERM_DENIED,
)
from deck.lab.gnss_probe.gates import evaluate_all_gates, evaluate_gate_2
from deck.lab.gnss_probe.soak import (
    build_arg_parser as build_soak_arg_parser,
    main as soak_main,
    run_soak,
    sample_pipeline_rss,
)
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
    UBX_ID_NAV_SAT,
    UBX_ID_NAV_SVINFO,
    UBX_NAV_PVT_LEN,
    build_ubx_frame,
    compute_nmea_checksum,
    demux_gnss_stream,
    extract_ubx_nav_pvt_frames,
    parse_gga,
    parse_gsv,
    parse_rmc,
    parse_ubx_nav_pvt,
    parse_ubx_nav_sat,
    parse_ubx_nav_svinfo,
    verify_nmea_checksum,
)
from deck.lab.gnss_probe.probe import run_hardware_preflight, run_probe
from deck.lab.gnss_probe.verify import (
    verify_consecutive_fixes,
    verify_geojson_projection,
    verify_run,
)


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


def make_ubx_nav_sat_bytes(cn0_list: List[int], itow: int = 123456) -> bytes:
    num_svs = len(cn0_list)
    payload = bytearray(8 + 12 * num_svs)
    struct.pack_into("<IBB", payload, 0, itow, 1, num_svs)
    for idx, cno in enumerate(cn0_list):
        base = 8 + 12 * idx
        payload[base + 0] = 0  # gnssId (GPS)
        payload[base + 1] = idx + 1  # svId
        payload[base + 2] = cno & 0xFF  # cno (dB-Hz)
    return build_ubx_frame(UBX_CLASS_NAV, UBX_ID_NAV_SAT, bytes(payload))


def make_ubx_nav_svinfo_bytes(cn0_list: List[int], itow: int = 123456) -> bytes:
    num_ch = len(cn0_list)
    payload = bytearray(8 + 12 * num_ch)
    struct.pack_into("<IBB", payload, 0, itow, num_ch, 0x02)
    for idx, cno in enumerate(cn0_list):
        base = 8 + 12 * idx
        payload[base + 0] = idx  # chn
        payload[base + 1] = idx + 1  # svid
        payload[base + 2] = 0x01  # flags
        payload[base + 3] = 0x07  # quality
        payload[base + 4] = cno & 0xFF  # cno (dB-Hz)
    return build_ubx_frame(UBX_CLASS_NAV, UBX_ID_NAV_SVINFO, bytes(payload))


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

    def test_ubx_nav_pvt_fix_type_validation_rejects_time_only(self) -> None:
        # fix_type == 5 (time-only) with gnss_fix_ok == True must be rejected
        time_only = make_ubx_nav_pvt_bytes(fix_type=5, gnss_fix_ok=True, num_sv=6, hmsl_m=25.0)
        parsed_t = parse_ubx_nav_pvt(time_only)
        self.assertIsNotNone(parsed_t)
        self.assertEqual(parsed_t["fix_type"], 5)
        self.assertFalse(parsed_t["fix_valid"])
        self.assertIsNone(parsed_t["lat"])
        self.assertIsNone(parsed_t["lon"])
        self.assertIsNone(parsed_t["alt"])

        # fix_type == 2 (2D fix) -> fix_valid True, alt None
        fix_2d = make_ubx_nav_pvt_bytes(fix_type=2, gnss_fix_ok=True, num_sv=4, hmsl_m=25.0)
        parsed_2d = parse_ubx_nav_pvt(fix_2d)
        self.assertIsNotNone(parsed_2d)
        self.assertTrue(parsed_2d["fix_valid"])
        self.assertIsNotNone(parsed_2d["lat"])
        self.assertIsNotNone(parsed_2d["lon"])
        self.assertIsNone(parsed_2d["alt"])

        # fix_type == 4 (GNSS + DR combined) -> fix_valid True, alt populated
        fix_4d = make_ubx_nav_pvt_bytes(fix_type=4, gnss_fix_ok=True, num_sv=8, hmsl_m=33.5)
        parsed_4d = parse_ubx_nav_pvt(fix_4d)
        self.assertIsNotNone(parsed_4d)
        self.assertTrue(parsed_4d["fix_valid"])
        self.assertAlmostEqual(parsed_4d["alt"], 33.5, places=2)

        # In capture loop, fix_type == 5 transitions to STANDBY_NO_FIX with 0 jsonl rows
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            cap = SelfHealingGnssCapture(out_dir=out_dir, sleep_fn=lambda _s: None)
            agg = GnssFixAggregator(device="/dev/ttyACM0")
            buf = bytearray(time_only)
            emitted = cap._process_buffer(buf, agg, "/dev/ttyACM0")
            self.assertEqual(len(emitted), 1)
            self.assertEqual(emitted[0]["state"], STATE_STANDBY_NO_FIX)
            self.assertFalse(emitted[0]["fix_valid"])
            self.assertIsNone(emitted[0]["lat"])
            self.assertIsNone(emitted[0]["lon"])
            self.assertIsNone(emitted[0]["alt"])
            self.assertEqual(cap.fix_count, 0)
            self.assertFalse((out_dir / "gnss_lab.jsonl").exists())
            status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["state"], STATE_STANDBY_NO_FIX)
            self.assertIsNone(status["lat"])
            self.assertIsNone(status["lon"])
            self.assertIsNone(status["alt"])

    def test_ubx_nav_sat_and_nav_svinfo_cn0_and_zero_mock(self) -> None:
        # Pure UBX NAV-PVT without NAV-SAT/NAV-SVINFO/GSV keeps cn0=None (ZERO-MOCK)
        agg = GnssFixAggregator(device="/dev/ttyACM0")
        pvt = parse_ubx_nav_pvt(make_ubx_nav_pvt_bytes(num_sv=8))
        self.assertIsNotNone(pvt)
        rec0 = agg.feed_ubx_nav_pvt(pvt)
        self.assertIsNone(rec0["cn0"])
        self.assertEqual(rec0["cn0_sv_count"], 0)

        # NAV-SAT with zero and positive C/N0 values filters > 0
        sat_frame = make_ubx_nav_sat_bytes([0, 42, 38, 0, 40])
        sat_parsed = parse_ubx_nav_sat(sat_frame)
        self.assertIsNotNone(sat_parsed)
        self.assertEqual(sat_parsed["num_svs"], 5)
        self.assertEqual(sat_parsed["cn0_values"], [42, 38, 40])
        agg.feed_ubx_nav_sat(sat_parsed)
        rec1 = agg.feed_ubx_nav_pvt(pvt)
        self.assertAlmostEqual(rec1["cn0"], 40.0, places=2)
        self.assertEqual(rec1["cn0_sv_count"], 3)

        # Corrupt NAV-SAT checksum rejected
        bad_sat = bytearray(sat_frame)
        bad_sat[-1] ^= 0xFF
        self.assertIsNone(parse_ubx_nav_sat(bytes(bad_sat)))

        # NAV-SVINFO updates C/N0 mean
        svinfo_frame = make_ubx_nav_svinfo_bytes([35, 0, 39, 43])
        svinfo_parsed = parse_ubx_nav_svinfo(svinfo_frame)
        self.assertIsNotNone(svinfo_parsed)
        self.assertEqual(svinfo_parsed["num_ch"], 4)
        self.assertEqual(svinfo_parsed["cn0_values"], [35, 39, 43])
        agg.feed_ubx_nav_svinfo(svinfo_parsed)
        rec2 = agg.feed_ubx_nav_pvt(pvt)
        self.assertAlmostEqual(rec2["cn0"], 39.0, places=2)
        self.assertEqual(rec2["cn0_sv_count"], 3)

        # All-zero C/N0 resets cn0 to None (ZERO-MOCK)
        zero_sat = parse_ubx_nav_sat(make_ubx_nav_sat_bytes([0, 0]))
        self.assertIsNotNone(zero_sat)
        agg.feed_ubx_nav_sat(zero_sat)
        rec3 = agg.feed_ubx_nav_pvt(pvt)
        self.assertIsNone(rec3["cn0"])
        self.assertEqual(rec3["cn0_sv_count"], 0)

    def test_split_ubx_nav_pvt_with_0x0a_byte_across_reads(self) -> None:
        # num_sv=10 puts 0x0A at byte 29 of the 100-byte UBX NAV-PVT frame
        frame = make_ubx_nav_pvt_bytes(num_sv=10, lat_deg=37.7749, lon_deg=-122.4194, hmsl_m=18.5)
        self.assertEqual(len(frame), 100)
        self.assertEqual(frame[29], 0x0A)

        # Split across 2 reads (cut right after byte 29 containing 0x0A)
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            cap = SelfHealingGnssCapture(out_dir=out_dir, sleep_fn=lambda _s: None)
            agg = GnssFixAggregator(device="/dev/ttyACM0")
            raw_buf = bytearray()

            raw_buf.extend(frame[:35])
            emitted1 = cap._process_buffer(raw_buf, agg, "/dev/ttyACM0")
            self.assertEqual(emitted1, [])
            self.assertEqual(len(raw_buf), 35)

            raw_buf.extend(frame[35:])
            emitted2 = cap._process_buffer(raw_buf, agg, "/dev/ttyACM0")
            self.assertEqual(len(emitted2), 1)
            self.assertTrue(emitted2[0]["fix_valid"])
            self.assertEqual(emitted2[0]["sats"], 10)
            self.assertEqual(len(raw_buf), 0)

        # Split byte-by-byte across 100 reads
        buf_1b = bytearray()
        collected = []
        for idx in range(len(frame)):
            buf_1b.append(frame[idx])
            collected.extend(demux_gnss_stream(buf_1b))
        self.assertEqual(len(collected), 1)
        self.assertEqual(collected[0][0], "ubx_nav_pvt")
        self.assertEqual(collected[0][1]["sats"], 10)
        self.assertEqual(len(buf_1b), 0)

    def test_interleaved_ubx_and_nmea_stream_with_noise_and_false_sync(self) -> None:
        # Unknown valid UBX frame (class 0x01, id 0x04 NAV-DOP, 18 bytes) containing 0x0A
        unknown_ubx = build_ubx_frame(UBX_CLASS_NAV, 0x04, b"\x0A" * 18)
        nav_sat = make_ubx_nav_sat_bytes([40, 44, 36])
        nav_svinfo = make_ubx_nav_svinfo_bytes([37, 41])
        nav_pvt = make_ubx_nav_pvt_bytes(num_sv=10, hmsl_m=22.0)
        nmea_gsv = (make_nmea("GPGSV,1,1,02,02,55,070,33,04,44,180,35") + "\r\n").encode("ascii")
        nmea_rmc = (
            make_nmea("GNRMC,123519,A,3746.4940,N,12225.1640,W,0.1,90.0,181226,,,A") + "\r\n"
        ).encode("ascii")
        nmea_gga = (
            make_nmea("GNGGA,123519,3746.4940,N,12225.1640,W,1,08,0.9,15.4,M,-30.0,M,,") + "\r\n"
        ).encode("ascii")
        # False UBX sync with invalid length (> 4096) and false UBX sync with bad checksum
        false_sync_len = b"\xB5\x62\x01\x07\xFF\xFF"
        false_sync_ck = b"\xB5\x62\x01\x04\x02\x00\x11\x22\x00\x00"
        # Truncated NMEA prefix immediately followed by UBX frame
        truncated_nmea = b"$GPGGA,1235"

        stream = (
            b"\x00\xFFnoise"
            + false_sync_len
            + false_sync_ck
            + unknown_ubx
            + nav_sat
            + truncated_nmea
            + nav_pvt
            + nmea_gsv
            + nmea_rmc
            + nmea_gga
            + nav_svinfo
            + nav_pvt
        )

        # Feed in small 13-byte chunks to stress arbitrary split boundaries
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            cap = SelfHealingGnssCapture(out_dir=out_dir, sleep_fn=lambda _s: None)
            agg = GnssFixAggregator(device="/dev/ttyACM0")
            raw_buf = bytearray()
            emitted: List[Dict[str, Any]] = []
            for start in range(0, len(stream), 13):
                raw_buf.extend(stream[start : start + 13])
                emitted.extend(cap._process_buffer(raw_buf, agg, "/dev/ttyACM0"))

            self.assertEqual(len(raw_buf), 0)
            self.assertEqual(len(emitted), 3)
            # 1st fix: UBX NAV-PVT with NAV-SAT mean (40+44+36)/3 = 40.0
            self.assertEqual(emitted[0]["state"], STATE_LIVE_USB_UBX)
            self.assertAlmostEqual(emitted[0]["cn0"], 40.0, places=2)
            # 2nd fix: NMEA GGA with GSV mean (33+35)/2 = 34.0
            self.assertEqual(emitted[1]["state"], STATE_LIVE_USB_NMEA)
            self.assertAlmostEqual(emitted[1]["cn0"], 34.0, places=2)
            # 3rd fix: UBX NAV-PVT with NAV-SVINFO mean (37+41)/2 = 39.0
            self.assertEqual(emitted[2]["state"], STATE_LIVE_USB_UBX)
            self.assertAlmostEqual(emitted[2]["cn0"], 39.0, places=2)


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
            status_path = out_dir / "status.json"
            report_path = out_dir / "latest_probe.json"
            fd = acquire_exclusive_lock(lock_path)
            self.assertIsNotNone(fd)
            try:
                # 1. When lock holder has not written sidecars yet, contending run
                #    must not create placeholder status.json or latest_probe.json.
                code, report = run_probe(
                    out_dir=out_dir,
                    env={ENV_OPT_IN: "1"},
                    lock_path=lock_path,
                )
                self.assertEqual(code, 0)
                self.assertEqual(report["state"], STATE_STANDBY_LOCK_CONTENTION)
                self.assertEqual(report["synthetic_rows"], 0)
                self.assertFalse(status_path.exists())
                self.assertFalse(report_path.exists())

                # 2. When lock holder owns live status.json and latest_probe.json,
                #    contending run must leave both files completely intact.
                live_status = {
                    "state": STATE_LIVE_USB_NMEA,
                    "lat": 37.7749,
                    "lon": -122.4194,
                    "alt": 12.5,
                    "fix_count": 7,
                }
                live_report = {
                    "state": STATE_LIVE_USB_NMEA,
                    "preflight": {"rss": {"within_budget": True}},
                    "modem_audit": {"diag_gnss": {"diag_busy": False}},
                }
                write_json_atomic(status_path, live_status)
                write_json_atomic(report_path, live_report)

                code2, report2 = run_probe(
                    out_dir=out_dir,
                    env={ENV_OPT_IN: "1"},
                    lock_path=lock_path,
                )
                self.assertEqual(code2, 0)
                self.assertEqual(report2["state"], STATE_STANDBY_LOCK_CONTENTION)
                self.assertEqual(report2["synthetic_rows"], 0)
                self.assertEqual(
                    json.loads(status_path.read_text(encoding="utf-8")),
                    live_status,
                )
                self.assertEqual(
                    json.loads(report_path.read_text(encoding="utf-8")),
                    live_report,
                )
            finally:
                release_exclusive_lock(fd)

    def test_opt_in_disabled_under_held_lock_preserves_existing_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            lock_path = out_dir / "gnss_probe.lock"
            status_path = out_dir / "status.json"
            report_path = out_dir / "latest_probe.json"
            fd = acquire_exclusive_lock(lock_path)
            self.assertIsNotNone(fd)
            try:
                # 1. No placeholder files created when active holder has not written them yet.
                code, report = run_probe(
                    out_dir=out_dir,
                    env={},
                    lock_path=lock_path,
                )
                self.assertEqual(code, 0)
                self.assertEqual(report["state"], STATE_STANDBY_OPT_IN_DISABLED)
                self.assertEqual(report["synthetic_rows"], 0)
                self.assertFalse(status_path.exists())
                self.assertFalse(report_path.exists())

                # 2. Existing live sidecar files owned by the lock holder stay untouched.
                live_status = {
                    "state": STATE_LIVE_USB_NMEA,
                    "lat": 37.7749,
                    "lon": -122.4194,
                    "alt": 12.5,
                    "fix_count": 11,
                }
                live_report = {
                    "state": STATE_LIVE_USB_NMEA,
                    "preflight": {"rss": {"within_budget": True}},
                    "modem_audit": {"diag_gnss": {"diag_busy": False}},
                }
                write_json_atomic(status_path, live_status)
                write_json_atomic(report_path, live_report)

                code2, report2 = run_probe(
                    out_dir=out_dir,
                    env={},
                    lock_path=lock_path,
                )
                self.assertEqual(code2, 0)
                self.assertEqual(report2["state"], STATE_STANDBY_OPT_IN_DISABLED)
                self.assertEqual(report2["synthetic_rows"], 0)
                self.assertEqual(
                    json.loads(status_path.read_text(encoding="utf-8")),
                    live_status,
                )
                self.assertEqual(
                    json.loads(report_path.read_text(encoding="utf-8")),
                    live_report,
                )
            finally:
                release_exclusive_lock(fd)

    def test_opt_in_disabled_releases_lock_on_write_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            lock_path = out_dir / "gnss_probe.lock"
            with mock.patch(
                "deck.lab.gnss_probe.probe.write_json_atomic",
                side_effect=OSError("simulated write failure"),
            ):
                with self.assertRaises(OSError):
                    run_probe(
                        out_dir=out_dir,
                        env={},
                        lock_path=lock_path,
                    )

            # Lock must have been released by the finally block despite the OSError.
            fd = acquire_exclusive_lock(lock_path)
            self.assertIsNotNone(fd)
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

    def test_missing_device_timed_capture_waits_for_deadline_emits_standby_and_releases_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dev_root = root / "dev"
            proc_root = root / "proc"
            sys_root = root / "sys"
            out_dir = root / "out"
            lock_path = out_dir / "gnss_probe.lock"
            for d in (dev_root, proc_root, sys_root):
                d.mkdir(parents=True, exist_ok=True)

            t0 = time.monotonic()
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
                capture_seconds=0.15,
            )
            elapsed = time.monotonic() - t0

            self.assertEqual(code, 0)
            self.assertGreaterEqual(elapsed, 0.12)
            self.assertLess(elapsed, 0.8)
            self.assertEqual(report["state"], STATE_STANDBY_NO_USB_SERIAL)
            self.assertEqual(report["synthetic_rows"], 0)
            self.assertEqual(report["fix_count"], 0)
            status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["state"], STATE_STANDBY_NO_USB_SERIAL)

            # Lock must be released cleanly after timed standby exit
            fd = acquire_exclusive_lock(lock_path)
            self.assertIsNotNone(fd)
            release_exclusive_lock(fd)

    def test_missing_device_unbounded_capture_waits_until_signal_and_releases_lock(self) -> None:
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

                    timer = threading.Timer(0.15, os.kill, args=(os.getpid(), signal.SIGTERM))
                    timer.start()
                    t0 = time.monotonic()
                    try:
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
                        )
                    finally:
                        timer.cancel()
                        timer.join(timeout=1.0)
                    elapsed = time.monotonic() - t0

                    self.assertEqual(code, 0)
                    self.assertGreaterEqual(elapsed, 0.12)
                    self.assertLess(elapsed, 0.9)
                    self.assertEqual(report["state"], STATE_STANDBY_NO_USB_SERIAL)
                    self.assertEqual(report["synthetic_rows"], 0)
                    status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
                    self.assertEqual(status["state"], STATE_STANDBY_NO_USB_SERIAL)

                    fd = acquire_exclusive_lock(lock_path)
                    self.assertIsNotNone(fd)
                    release_exclusive_lock(fd)

    def test_missing_device_hotplug_attachment_during_timed_capture(self) -> None:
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
            nmea_burst = (
                "\r\n".join(
                    [
                        make_nmea("GPGSV,1,1,05,02,55,070,41,04,44,180,39,07,32,110,37,09,22,290,35"),
                        make_nmea("GNRMC,123510,A,3746.4940,N,12225.1640,W,0.1,90.0,181226,,,A"),
                        make_nmea("GNGGA,123510,3746.4940,N,12225.1640,W,1,08,0.9,15.4,M,-30.0,M,,"),
                    ]
                )
                + "\r\n"
            ).encode("ascii")

            opened_devices: List[str] = []

            class _HotplugReader:
                def __init__(self, dev: str) -> None:
                    self._dev = dev
                    self._sent = False
                    self.closed = False

                def open(self) -> None:
                    opened_devices.append(self._dev)

                def read_chunk(self, timeout: float = 0.1, max_bytes: int = 4096) -> bytes:
                    if not self._sent:
                        self._sent = True
                        return nmea_burst
                    os.kill(os.getpid(), signal.SIGTERM)
                    return b""

                def close(self) -> None:
                    self.closed = True

            hotplug_timer = threading.Timer(0.05, lambda: tty_dev.write_bytes(b""))
            hotplug_timer.start()
            try:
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
                    capture_seconds=3.0,
                    reader_factory=lambda dev, _baud: _HotplugReader(dev),
                )
            finally:
                hotplug_timer.cancel()
                hotplug_timer.join(timeout=1.0)

            self.assertEqual(code, 0)
            self.assertEqual(opened_devices, [str(tty_dev)])
            self.assertEqual(report["state"], STATE_LIVE_USB_NMEA)
            self.assertEqual(report["fix_count"], 1)
            self.assertEqual(report["synthetic_rows"], 0)
            status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
            self.assertEqual(status["state"], STATE_LIVE_USB_NMEA)
            self.assertEqual(status["device"], str(tty_dev))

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
                    "elapsed_sec": 1200.0,
                    "peak_total_rss_mb": 355.2,
                    "new_oom_events": [],
                    "production_restarts": 0,
                },
            )
            gates_oom = evaluate_all_gates(out_dir)
            self.assertFalse(gates_oom["graduation_ready"])
            self.assertEqual(gates_oom["gates"][1]["status"], "FAIL")

            # Add passing 20-minute soak (< 350 MB RSS, 0 OOM, 0 restarts) -> Gate 4 READY
            write_json_atomic(
                out_dir / "latest_soak.json",
                {
                    "status": "PASS",
                    "duration_nominal_sec": 1200,
                    "elapsed_sec": 1200.0,
                    "peak_total_rss_mb": 212.4,
                    "new_oom_events": [],
                    "production_restarts": 0,
                },
            )
            gates_after = evaluate_all_gates(out_dir)
            self.assertTrue(gates_after["graduation_ready"])
            self.assertEqual(gates_after["gates"][0]["status"], "PASS")
            self.assertTrue(gates_after["gates"][0]["zero_mock_passed"])
            self.assertTrue(gates_after["gates"][0]["modem_audit_passed"])
            self.assertEqual(gates_after["gates"][3]["status"], "READY")

    def _write_passing_gate_artifacts(self, tmp: str, out_dir: Path) -> None:
        out_dir.mkdir(parents=True, exist_ok=True)
        fixes = [
            {
                "ts": 1700000000.0 + i,
                "state": STATE_LIVE_USB_NMEA,
                "fix_valid": True,
                "lat": 37.7749,
                "lon": -122.4194,
                "alt": 15.4,
                "sats": 8,
                "cn0": 38.5,
            }
            for i in range(10)
        ]
        (out_dir / "gnss_lab.jsonl").write_text(
            "\n".join(json.dumps(r) for r in fixes) + "\n",
            encoding="utf-8",
        )
        events = [
            {"ts": 1700000000.0, "state": STATE_LIVE_USB_NMEA},
            {"ts": 1700000005.0, "state": STATE_STANDBY_NO_USB_SERIAL},
            {"ts": 1700000010.0, "state": STATE_LIVE_USB_NMEA},
        ]
        (out_dir / "events.jsonl").write_text(
            "\n".join(json.dumps(e) for e in events) + "\n",
            encoding="utf-8",
        )
        write_json_atomic(
            out_dir / "status.json",
            {
                "state": STATE_LIVE_USB_NMEA,
                "synthetic_rows": 0,
                "lat": 37.7749,
                "lon": -122.4194,
                "alt": 15.4,
            },
        )
        audit = run_modem_audit(
            diag_path=str(Path(tmp) / "missing_diag"),
            dev_root=tmp,
            proc_root=tmp,
            qmux_paths=(),
        )
        write_json_atomic(out_dir / "modem_audit.json", audit)
        write_json_atomic(
            out_dir / "latest_soak.json",
            {
                "status": "PASS",
                "duration_nominal_sec": 1200,
                "elapsed_sec": 1200.0,
                "peak_total_rss_mb": 212.4,
                "new_oom_events": [],
                "production_restarts": 0,
            },
        )

    def test_gate_2_rejects_truncated_soak_zero_rss_and_production_restarts(self) -> None:
        cases = [
            (
                "truncated_elapsed_sec",
                {
                    "status": "PASS",
                    "duration_nominal_sec": 1200,
                    "elapsed_sec": 1.0,
                    "peak_total_rss_mb": 212.4,
                    "new_oom_events": [],
                    "production_restarts": 0,
                },
                "soak duration",
            ),
            (
                "missing_elapsed_sec",
                {
                    "status": "PASS",
                    "duration_nominal_sec": 1200,
                    "peak_total_rss_mb": 212.4,
                    "new_oom_events": [],
                    "production_restarts": 0,
                },
                "elapsed_sec",
            ),
            (
                "zero_peak_rss",
                {
                    "status": "PASS",
                    "duration_nominal_sec": 1200,
                    "elapsed_sec": 1200.0,
                    "peak_total_rss_mb": 0.0,
                    "new_oom_events": [],
                    "production_restarts": 0,
                },
                "must be > 0.0 MB",
            ),
            (
                "nonzero_production_restarts",
                {
                    "status": "PASS",
                    "duration_nominal_sec": 1200,
                    "elapsed_sec": 1200.0,
                    "peak_total_rss_mb": 212.4,
                    "new_oom_events": [],
                    "production_restarts": 5,
                },
                "production restarts 5 > allowed 0",
            ),
            (
                "missing_production_restarts",
                {
                    "status": "PASS",
                    "duration_nominal_sec": 1200,
                    "elapsed_sec": 1200.0,
                    "peak_total_rss_mb": 212.4,
                    "new_oom_events": [],
                },
                "production restart telemetry is missing",
            ),
        ]
        for label, soak_payload, expected_reason in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    out_dir = Path(tmp) / "out"
                    self._write_passing_gate_artifacts(tmp, out_dir)
                    self.assertTrue(evaluate_all_gates(out_dir)["graduation_ready"])

                    write_json_atomic(out_dir / "latest_soak.json", soak_payload)
                    report = evaluate_all_gates(out_dir)
                    by_gate = {g["gate"]: g for g in report["gates"]}
                    self.assertFalse(report["graduation_ready"])
                    self.assertEqual(by_gate[1]["status"], "PASS")
                    self.assertEqual(by_gate[2]["status"], "FAIL")
                    self.assertIn(expected_reason, by_gate[2]["reason"])
                    self.assertEqual(by_gate[4]["status"], "BLOCKED")

    def test_gate_1_enforces_zero_mock_status_and_modem_audit_and_pending_without_log(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_out = Path(tmp) / "empty_out"
            empty_out.mkdir()
            pending_report = evaluate_all_gates(empty_out)
            by_gate = {g["gate"]: g for g in pending_report["gates"]}
            self.assertFalse(pending_report["graduation_ready"])
            self.assertEqual(by_gate[1]["status"], "PENDING")

        cases = [
            (
                "nonzero_synthetic_rows",
                lambda out_dir: write_json_atomic(
                    out_dir / "status.json",
                    {
                        "state": STATE_LIVE_USB_NMEA,
                        "synthetic_rows": 42,
                        "lat": 37.7749,
                        "lon": -122.4194,
                        "alt": 15.4,
                    },
                ),
                False,
                True,
                "synthetic_rows is non-zero",
            ),
            (
                "missing_status_json",
                lambda out_dir: (out_dir / "status.json").unlink(),
                False,
                True,
                "status.json missing or unreadable",
            ),
            (
                "malformed_status_json",
                lambda out_dir: (out_dir / "status.json").write_text("{bad json", encoding="utf-8"),
                False,
                True,
                "status.json missing or unreadable",
            ),
            (
                "diag_opened_true",
                lambda out_dir: write_json_atomic(
                    out_dir / "modem_audit.json",
                    {
                        **json.loads((out_dir / "modem_audit.json").read_text(encoding="utf-8")),
                        "diag_opened": True,
                    },
                ),
                True,
                False,
                "modem audit was not strictly read-only",
            ),
            (
                "missing_modem_audit_json",
                lambda out_dir: (out_dir / "modem_audit.json").unlink(),
                True,
                False,
                "modem_audit.json missing or unreadable",
            ),
            (
                "malformed_modem_audit_json",
                lambda out_dir: (out_dir / "modem_audit.json").write_text("not-json", encoding="utf-8"),
                True,
                False,
                "modem_audit.json missing or unreadable",
            ),
        ]
        for label, mutate_fn, expect_zero_mock, expect_modem_audit, expected_reason in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    out_dir = Path(tmp) / "out"
                    self._write_passing_gate_artifacts(tmp, out_dir)
                    self.assertTrue(evaluate_all_gates(out_dir)["graduation_ready"])

                    mutate_fn(out_dir)
                    report = evaluate_all_gates(out_dir)
                    by_gate = {g["gate"]: g for g in report["gates"]}
                    self.assertFalse(report["graduation_ready"])
                    self.assertEqual(by_gate[1]["status"], "FAIL")
                    self.assertEqual(by_gate[1]["zero_mock_passed"], expect_zero_mock)
                    self.assertEqual(by_gate[1]["modem_audit_passed"], expect_modem_audit)
                    self.assertIn(expected_reason, by_gate[1]["reason"])
                    self.assertEqual(by_gate[4]["status"], "BLOCKED")

    def test_pure_ubx_capture_passes_verify_and_gates_1_and_3(self) -> None:
        for cn0_mode in ("nav_sat", "nav_svinfo"):
            with self.subTest(cn0_mode=cn0_mode):
                with tempfile.TemporaryDirectory() as tmp:
                    out_dir = Path(tmp) / "out"
                    cn0_frame = (
                        make_ubx_nav_sat_bytes([42, 39, 37, 44, 0])
                        if cn0_mode == "nav_sat"
                        else make_ubx_nav_svinfo_bytes([41, 38, 36, 45, 0])
                    )

                    def _ubx_burst(count: int, start_sec: int) -> List[bytes]:
                        # Split frames across arbitrary chunk boundaries (including 0x0A byte 29)
                        blob = bytearray(cn0_frame)
                        for i in range(count):
                            blob.extend(
                                make_ubx_nav_pvt_bytes(
                                    sec=start_sec + i,
                                    fix_type=3,
                                    gnss_fix_ok=True,
                                    num_sv=10,
                                    lat_deg=37.7749,
                                    lon_deg=-122.4194,
                                    hmsl_m=15.4,
                                )
                            )
                        return [bytes(blob[i : i + 31]) for i in range(0, len(blob), 31)]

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
                                _ubx_burst(5, start_sec=10)
                                + [SerialDisconnectError(errno.EIO, "USB receiver unplugged")]
                            )
                        else:
                            r = _ScriptedSerialReader(_ubx_burst(5, start_sec=20))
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

                    self.assertEqual(cap.fix_count, 10)
                    audit = run_modem_audit(
                        diag_path=str(Path(tmp) / "missing_diag"),
                        dev_root=tmp,
                        proc_root=tmp,
                        qmux_paths=(),
                    )
                    write_json_atomic(out_dir / "modem_audit.json", audit)

                    records = [
                        json.loads(line)
                        for line in (out_dir / "gnss_lab.jsonl").read_text(encoding="utf-8").splitlines()
                        if line.strip()
                    ]
                    self.assertEqual(len(records), 10)
                    self.assertTrue(all(r["state"] == STATE_LIVE_USB_UBX for r in records))
                    self.assertTrue(all(r["cn0"] is not None and r["cn0"] > 0 for r in records))

                    self.assertTrue(verify_consecutive_fixes(records)["passed"])
                    self.assertTrue(verify_geojson_projection(records)["passed"])

                    ver = verify_run(out_dir=out_dir, min_consecutive_fixes=10, require_recovery=True)
                    self.assertTrue(ver["passed"], msg=json.dumps(ver, indent=2))

                    gates = evaluate_all_gates(out_dir)
                    by_gate = {g["gate"]: g for g in gates["gates"]}
                    self.assertEqual(by_gate[1]["status"], "PASS")
                    self.assertEqual(by_gate[3]["status"], "PASS")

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

    def test_bounded_capture_clamps_backoff_sleeps_to_deadline(self) -> None:
        cases = [
            (
                "missing_device",
                None,
                None,
                None,
                STATE_STANDBY_NO_USB_SERIAL,
                35.0,
                [1.0, 2.0, 4.0, 8.0, 16.0, 4.0],
            ),
            (
                "open_permission_error",
                "/dev/ttyACM0",
                PermissionError("denied"),
                None,
                STATE_STANDBY_USB_PERM_DENIED,
                35.0,
                [1.0, 2.0, 4.0, 8.0, 16.0, 4.0],
            ),
            (
                "open_os_error",
                "/dev/ttyACM0",
                OSError(errno.EBUSY, "busy"),
                None,
                STATE_STANDBY_NO_USB_SERIAL,
                35.0,
                [1.0, 2.0, 4.0, 8.0, 16.0, 4.0],
            ),
            (
                "read_disconnect_error",
                "/dev/ttyACM0",
                None,
                SerialDisconnectError(errno.EIO, "unplugged"),
                STATE_STANDBY_NO_USB_SERIAL,
                35.0,
                [1.0, 2.0, 4.0, 8.0, 16.0, 4.0],
            ),
        ]
        for label, dev_path, open_err, read_err, expected_state, duration_s, expected_history in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    out_dir = Path(tmp) / "out"
                    now = [100.0]

                    def _fake_monotonic() -> float:
                        return now[0]

                    def _fake_sleep(seconds: float) -> None:
                        now[0] += seconds

                    class _ErrorReader:
                        def open(self) -> None:
                            if open_err is not None:
                                raise open_err

                        def read_chunk(self, timeout: float = 0.1, max_bytes: int = 4096) -> bytes:
                            if read_err is not None:
                                raise read_err
                            return b""

                        def close(self) -> None:
                            pass

                    finder = (
                        (lambda: (None, STATE_STANDBY_NO_USB_SERIAL))
                        if dev_path is None
                        else (lambda dp=dev_path: (dp, "USB_SERIAL_READY"))
                    )
                    cap = SelfHealingGnssCapture(
                        out_dir=out_dir,
                        device_finder=finder,
                        reader_factory=lambda _d, _b: _ErrorReader(),
                        initial_backoff_s=1.0,
                        max_backoff_s=30.0,
                        sleep_fn=_fake_sleep,
                    )

                    with mock.patch(
                        "deck.lab.gnss_probe.nmea_capture.time.monotonic",
                        side_effect=_fake_monotonic,
                    ):
                        snap = cap.run(duration_seconds=duration_s)
                        # Also verify _sleep_interruptible returns immediately when remaining <= 0
                        prev_len = len(cap.backoff_history)
                        cap._sleep_interruptible(10.0, deadline=now[0])
                        cap._sleep_interruptible(10.0, deadline=now[0] - 5.0)

                    self.assertEqual(snap["state"], expected_state)
                    self.assertEqual(len(cap.backoff_history), len(expected_history))
                    for actual, expected in zip(cap.backoff_history, expected_history):
                        self.assertAlmostEqual(actual, expected, places=6)
                    self.assertAlmostEqual(sum(cap.backoff_history), duration_s, places=6)
                    self.assertAlmostEqual(now[0], 100.0 + duration_s, places=6)
                    self.assertEqual(len(cap.backoff_history), prev_len)
                    status = json.loads((out_dir / "status.json").read_text(encoding="utf-8"))
                    self.assertEqual(status["state"], expected_state)

    def test_bounded_capture_clamps_read_chunk_timeout_near_deadline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            now = [200.0]
            recorded_timeouts: List[float] = []

            def _fake_monotonic() -> float:
                return now[0]

            class _SilentReader:
                def __init__(self) -> None:
                    self.closed = False

                def open(self) -> None:
                    self.closed = False

                def read_chunk(self, timeout: float = 0.5, max_bytes: int = 4096) -> bytes:
                    recorded_timeouts.append(timeout)
                    now[0] += timeout
                    return b""

                def close(self) -> None:
                    self.closed = True

            reader = _SilentReader()
            cap = SelfHealingGnssCapture(
                out_dir=out_dir,
                device_finder=lambda: ("/dev/ttyACM0", "USB_SERIAL_READY"),
                reader_factory=lambda _d, _b: reader,
                read_timeout_s=0.5,
                sleep_fn=lambda _s: (_ for _ in ()).throw(AssertionError("unexpected backoff sleep")),
            )

            with mock.patch(
                "deck.lab.gnss_probe.nmea_capture.time.monotonic",
                side_effect=_fake_monotonic,
            ):
                snap = cap.run(duration_seconds=1.2)

            self.assertEqual(len(recorded_timeouts), 3)
            self.assertAlmostEqual(recorded_timeouts[0], 0.5, places=6)
            self.assertAlmostEqual(recorded_timeouts[1], 0.5, places=6)
            self.assertAlmostEqual(recorded_timeouts[2], 0.2, places=6)
            self.assertAlmostEqual(now[0], 201.2, places=6)
            self.assertTrue(reader.closed)
            self.assertEqual(snap["state"], STATE_STANDBY_NO_FIX)

    def test_unbounded_capture_preserves_exponential_backoff_up_to_max(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            cap = SelfHealingGnssCapture(
                out_dir=out_dir,
                device_finder=lambda: (None, STATE_STANDBY_NO_USB_SERIAL),
                initial_backoff_s=1.0,
                max_backoff_s=30.0,
                sleep_fn=lambda _s: None,
            )
            snap = cap.run(duration_seconds=None, max_cycles=7)
            self.assertEqual(snap["state"], STATE_STANDBY_NO_USB_SERIAL)
            self.assertEqual(cap.backoff_history, [1.0, 2.0, 4.0, 8.0, 16.0, 30.0])

    def test_flapping_read_disconnects_grow_backoff_until_decoded_frame_resets_it(self) -> None:
        gga_live = (
            make_nmea("GNGGA,123519,3746.4940,N,12225.1640,W,1,08,0.9,15.4,M,-30.0,M,,") + "\r\n"
        ).encode("ascii")
        gga_nofix = (make_nmea("GNGGA,123520,,,,,0,00,,,M,,M,,") + "\r\n").encode("ascii")
        ubx_live = make_ubx_nav_pvt_bytes(fix_type=3, gnss_fix_ok=True)
        ubx_nofix = make_ubx_nav_pvt_bytes(fix_type=0, gnss_fix_ok=False)

        cases = [
            ("nmea_gga_live", gga_live),
            ("nmea_gga_standby_no_fix", gga_nofix),
            ("ubx_nav_pvt_live", ubx_live),
            ("ubx_nav_pvt_standby_no_fix", ubx_nofix),
        ]
        for label, valid_frame in cases:
            with self.subTest(frame=label):
                with tempfile.TemporaryDirectory() as tmp:
                    out_dir = Path(tmp) / "out"
                    # Sessions 1-6 flap without emitting any decoded GNSS record (immediate EIO,
                    # stray noise bytes, corrupt checksum, non-record GSV sentence), so backoff
                    # grows exponentially to max_backoff_s (30.0).
                    # Session 7 decodes a valid GNSS record before disconnecting, resetting
                    # backoff back to initial_backoff_s (1.0) for the disconnect sleep.
                    # Session 8 flaps again and sleeps 2.0 before max_cycles ends on session 9.
                    session_chunks: List[List[bytes]] = [
                        [],  # immediate disconnect -> sleep 1.0
                        [b"\x00\xffgarbage without framing"],  # noise only -> sleep 2.0
                        [b"$GNGGA,123519,3746.4940,N,12225.1640,W,1,08*00\r\n"],  # bad checksum -> sleep 4.0
                        [(make_nmea("GPGSV,1,1,04,01,40,083,46") + "\r\n").encode("ascii")],  # GSV only -> sleep 8.0
                        [],  # immediate disconnect -> sleep 16.0
                        [],  # immediate disconnect -> sleep 30.0 (capped)
                        [valid_frame],  # decoded record resets backoff -> disconnect sleeps 1.0
                        [],  # subsequent flap doubles again -> sleep 2.0
                        [],  # final cycle (max_cycles=9, no sleep after)
                    ]
                    session_idx = [0]

                    class _FlappingReader:
                        def __init__(self, chunks: List[bytes]) -> None:
                            self._chunks = list(chunks)

                        def open(self) -> None:
                            pass

                        def read_chunk(self, timeout: float = 0.1, max_bytes: int = 4096) -> bytes:
                            if self._chunks:
                                return self._chunks.pop(0)
                            raise SerialDisconnectError(errno.EIO, "flapping serial disconnect")

                        def close(self) -> None:
                            pass

                    def _factory(_dev: str, _baud: int) -> _FlappingReader:
                        idx = session_idx[0]
                        session_idx[0] += 1
                        return _FlappingReader(session_chunks[idx])

                    cap = SelfHealingGnssCapture(
                        out_dir=out_dir,
                        device_finder=lambda: ("/dev/ttyACM0", "USB_SERIAL_READY"),
                        reader_factory=_factory,
                        initial_backoff_s=1.0,
                        max_backoff_s=30.0,
                        sleep_fn=lambda _s: None,
                    )
                    snap = cap.run(duration_seconds=None, max_cycles=len(session_chunks))

                    self.assertEqual(snap["state"], STATE_STANDBY_NO_USB_SERIAL)
                    self.assertEqual(
                        cap.backoff_history,
                        [1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 1.0, 2.0],
                    )


class TestGnssSoakRunner(unittest.TestCase):
    @staticmethod
    def _make_sample(
        *,
        prod_mb: float = 120.0,
        lab_mb: float = 15.0,
        avail_mb: float = 900.0,
        tracked_pids: Optional[Dict[str, List[int]]] = None,
    ) -> Dict[str, Any]:
        pids = (
            tracked_pids
            if tracked_pids is not None
            else {
                "deck_server.py": [101],
                "rf_collector.py": [102],
                "lte_watch.py": [103],
            }
        )
        return {
            "ts": "2027-01-01T00:00:00Z",
            "production_rss_mb": prod_mb,
            "lab_rss_mb": lab_mb,
            "total_rss_mb": round(prod_mb + lab_mb, 2),
            "mem_available_mb": avail_mb,
            "process_count": sum(len(v) for v in pids.values()) + (1 if lab_mb > 0 else 0),
            "processes": [],
            "tracked_pids": pids,
        }

    def test_lab_proc_patterns_include_soak_runner(self) -> None:
        self.assertIn("gnss_probe/soak.py", LAB_PROC_PATTERNS)
        self.assertIn("gnss_probe.soak", LAB_PROC_PATTERNS)

    def test_sample_pipeline_rss_reads_proc_rss_tracked_pids_and_meminfo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_root = Path(tmp) / "proc"
            proc_root.mkdir()
            (proc_root / "meminfo").write_text(
                "MemTotal:        2048000 kB\nMemAvailable:    1048576 kB\n",
                encoding="utf-8",
            )
            fake_procs = [
                (101, "python3 /root/deck/deck_server.py", 40960),
                (102, "python3 /root/deck/rf_collector.py", 30720),
                (103, "python3 /root/deck/lte_watch.py", 20480),
                (201, "python3 /root/deck/lab/gnss_probe/probe.py --capture-seconds 1200", 10240),
                (202, "python3 /root/deck/lab/gnss_probe/soak.py --samples 21", 5120),
                (999, "/usr/bin/unrelated_daemon", 999999),
            ]
            for pid, cmdline, rss_kb in fake_procs:
                pdir = proc_root / str(pid)
                pdir.mkdir()
                (pdir / "cmdline").write_bytes(cmdline.encode("utf-8").replace(b" ", b"\x00") + b"\x00")
                (pdir / "status").write_text(
                    f"Name:\tpython3\nPid:\t{pid}\nVmRSS:\t{rss_kb} kB\n",
                    encoding="utf-8",
                )

            sample = sample_pipeline_rss(proc_root=proc_root)
            self.assertAlmostEqual(sample["production_rss_mb"], 90.0, places=2)
            self.assertAlmostEqual(sample["lab_rss_mb"], 15.0, places=2)
            self.assertAlmostEqual(sample["total_rss_mb"], 105.0, places=2)
            self.assertAlmostEqual(sample["mem_available_mb"], 1024.0, places=2)
            self.assertEqual(sample["process_count"], 5)
            self.assertEqual(
                sample["tracked_pids"],
                {
                    "deck_server.py": [101],
                    "rf_collector.py": [102],
                    "lte_watch.py": [103],
                },
            )

    def test_run_soak_pass_writes_artifacts_and_passes_gate_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "gnss_probe"
            clock = [1000.0]

            def _fake_sleep(sec: float) -> None:
                clock[0] += sec

            report = run_soak(
                samples_count=21,
                interval_sec=60.0,
                out_dir=out_dir,
                sample_fn=lambda: self._make_sample(prod_mb=140.5, lab_mb=18.25, avail_mb=812.5),
                oom_fn=lambda: {"accessible": True, "oom_events": [], "oom_count": 0},
                sleep_fn=_fake_sleep,
                monotonic_fn=lambda: clock[0],
            )

            self.assertEqual(report["status"], "PASS")
            self.assertEqual(report["samples_count"], 21)
            self.assertEqual(report["duration_nominal_sec"], 1200.0)
            self.assertEqual(report["elapsed_sec"], 1200.0)
            self.assertAlmostEqual(report["peak_total_rss_mb"], 158.75, places=2)
            self.assertAlmostEqual(report["peak_lab_rss_mb"], 18.25, places=2)
            self.assertTrue(report["dmesg_accessible"])
            self.assertEqual(report["new_oom_events"], [])
            self.assertEqual(report["new_oom_count"], 0)
            self.assertEqual(
                report["production_restarts"],
                {"deck_server.py": 0, "rf_collector.py": 0, "lte_watch.py": 0},
            )
            self.assertEqual(report["restarted_processes"], [])
            self.assertEqual(report["dead_processes"], [])
            self.assertEqual(report["absent_processes"], [])
            self.assertEqual(report["late_started_processes"], [])

            latest_path = Path(report["latest_file"])
            soak_path = Path(report["soak_file"])
            self.assertTrue(latest_path.is_file())
            self.assertTrue(soak_path.is_file())
            self.assertEqual(latest_path.name, "latest_soak.json")
            self.assertTrue(soak_path.name.startswith("soak_"))
            self.assertTrue(soak_path.name.endswith(".json"))

            gate2 = evaluate_gate_2(out_dir)
            self.assertEqual(gate2["status"], "PASS")
            self.assertEqual(gate2["production_restarts"], 0)
            self.assertAlmostEqual(gate2["peak_total_rss_mb"], 158.75, places=2)
            self.assertEqual(gate2["duration_sec"], 1200.0)

    def test_run_soak_fail_cases_and_gate_2_rejection(self) -> None:
        base_pids = {"deck_server.py": [101], "rf_collector.py": [102], "lte_watch.py": [103]}
        cases = [
            (
                "rss_at_budget",
                [self._make_sample(prod_mb=330.0, lab_mb=20.0, tracked_pids=base_pids)] * 3,
                [
                    {"accessible": True, "oom_events": [], "oom_count": 0},
                    {"accessible": True, "oom_events": [], "oom_count": 0},
                ],
                "budget",
            ),
            (
                "non_positive_total_rss",
                [self._make_sample(prod_mb=0.0, lab_mb=0.0, tracked_pids=base_pids)] * 3,
                [
                    {"accessible": True, "oom_events": [], "oom_count": 0},
                    {"accessible": True, "oom_events": [], "oom_count": 0},
                ],
                "must be > 0.0 MB",
            ),
            (
                "new_oom_event",
                [self._make_sample(tracked_pids=base_pids)] * 3,
                [
                    {"accessible": True, "oom_events": ["Out of memory: Killed process 1"], "oom_count": 1},
                    {
                        "accessible": True,
                        "oom_events": [
                            "Out of memory: Killed process 1",
                            "Out of memory: Killed process 1",
                        ],
                        "oom_count": 2,
                    },
                ],
                "new OOM event",
            ),
            (
                "direct_daemon_restart",
                [
                    self._make_sample(tracked_pids={"deck_server.py": [101], "rf_collector.py": [102], "lte_watch.py": [103]}),
                    self._make_sample(tracked_pids={"deck_server.py": [201], "rf_collector.py": [102], "lte_watch.py": [103]}),
                    self._make_sample(tracked_pids={"deck_server.py": [201], "rf_collector.py": [102], "lte_watch.py": [103]}),
                ],
                [
                    {"accessible": True, "oom_events": [], "oom_count": 0},
                    {"accessible": True, "oom_events": [], "oom_count": 0},
                ],
                "production daemon restart",
            ),
            (
                "disappear_reappear_restart",
                [
                    self._make_sample(tracked_pids={"deck_server.py": [101], "rf_collector.py": [102], "lte_watch.py": [103]}),
                    self._make_sample(tracked_pids={"deck_server.py": [101], "rf_collector.py": [], "lte_watch.py": [103]}),
                    self._make_sample(tracked_pids={"deck_server.py": [101], "rf_collector.py": [202], "lte_watch.py": [103]}),
                ],
                [
                    {"accessible": True, "oom_events": [], "oom_count": 0},
                    {"accessible": True, "oom_events": [], "oom_count": 0},
                ],
                "production daemon restart",
            ),
            (
                "dead_daemon",
                [
                    self._make_sample(tracked_pids={"deck_server.py": [101], "rf_collector.py": [102], "lte_watch.py": [103]}),
                    self._make_sample(tracked_pids={"deck_server.py": [101], "rf_collector.py": [102], "lte_watch.py": []}),
                    self._make_sample(tracked_pids={"deck_server.py": [101], "rf_collector.py": [102], "lte_watch.py": []}),
                ],
                [
                    {"accessible": True, "oom_events": [], "oom_count": 0},
                    {"accessible": True, "oom_events": [], "oom_count": 0},
                ],
                "died during soak",
            ),
            (
                "late_started_daemon",
                [
                    self._make_sample(tracked_pids={"deck_server.py": [101], "rf_collector.py": [102], "lte_watch.py": []}),
                    self._make_sample(tracked_pids={"deck_server.py": [101], "rf_collector.py": [102], "lte_watch.py": [303]}),
                    self._make_sample(tracked_pids={"deck_server.py": [101], "rf_collector.py": [102], "lte_watch.py": [303]}),
                ],
                [
                    {"accessible": True, "oom_events": [], "oom_count": 0},
                    {"accessible": True, "oom_events": [], "oom_count": 0},
                ],
                "started late",
            ),
        ]

        for label, sample_seq, oom_seq, expected_reason in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    out_dir = Path(tmp) / "out"
                    sample_iter = iter(sample_seq)
                    oom_iter = iter(oom_seq)
                    clock = [0.0]

                    def _fake_sleep(sec: float) -> None:
                        clock[0] += sec

                    report = run_soak(
                        samples_count=len(sample_seq),
                        interval_sec=600.0,
                        out_dir=out_dir,
                        sample_fn=lambda: next(sample_iter),
                        oom_fn=lambda: next(oom_iter),
                        sleep_fn=_fake_sleep,
                        monotonic_fn=lambda: clock[0],
                    )
                    self.assertEqual(report["status"], "FAIL")
                    self.assertIn(expected_reason, report["reason"])
                    gate2 = evaluate_gate_2(out_dir)
                    self.assertEqual(gate2["status"], "FAIL")

    def test_run_soak_short_elapsed_fails_gate_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            clock = [500.0]

            def _fake_sleep(sec: float) -> None:
                clock[0] += 1.0  # Real elapsed time only 2s despite interval=600s

            report = run_soak(
                samples_count=3,
                interval_sec=600.0,
                out_dir=out_dir,
                sample_fn=lambda: self._make_sample(),
                oom_fn=lambda: {"accessible": True, "oom_events": [], "oom_count": 0},
                sleep_fn=_fake_sleep,
                monotonic_fn=lambda: clock[0],
            )
            self.assertEqual(report["status"], "PASS")
            self.assertEqual(report["elapsed_sec"], 2.0)
            gate2 = evaluate_gate_2(out_dir)
            self.assertEqual(gate2["status"], "FAIL")
            self.assertIn("soak duration", gate2["reason"])

    def test_run_soak_inconclusive_cases(self) -> None:
        cases = [
            (
                "dmesg_inaccessible",
                self._make_sample(),
                {"accessible": False, "oom_events": [], "oom_count": 0},
                "dmesg not accessible",
            ),
            (
                "no_active_lab_process",
                self._make_sample(prod_mb=120.0, lab_mb=0.0),
                {"accessible": True, "oom_events": [], "oom_count": 0},
                "no active GNSS lab process",
            ),
            (
                "absent_production_daemon",
                self._make_sample(
                    tracked_pids={
                        "deck_server.py": [101],
                        "rf_collector.py": [],
                        "lte_watch.py": [103],
                    }
                ),
                {"accessible": True, "oom_events": [], "oom_count": 0},
                "never observed during soak",
            ),
        ]
        for label, sample, oom_payload, expected_reason in cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as tmp:
                    out_dir = Path(tmp) / "out"
                    clock = [0.0]

                    def _fake_sleep(sec: float) -> None:
                        clock[0] += sec

                    report = run_soak(
                        samples_count=2,
                        interval_sec=1200.0,
                        out_dir=out_dir,
                        sample_fn=lambda s=sample: s,
                        oom_fn=lambda o=oom_payload: o,
                        sleep_fn=_fake_sleep,
                        monotonic_fn=lambda: clock[0],
                    )
                    self.assertEqual(report["status"], "INCONCLUSIVE")
                    self.assertIn(expected_reason, report["reason"])
                    gate2 = evaluate_gate_2(out_dir)
                    self.assertEqual(gate2["status"], "FAIL")
                    self.assertIn("INCONCLUSIVE", gate2["reason"])

    def test_soak_cli_validation_json_and_passive_lock_compatibility(self) -> None:
        parser = build_soak_arg_parser()
        defaults = parser.parse_args([])
        self.assertEqual(defaults.samples, 21)
        self.assertEqual(defaults.interval, 60.0)
        self.assertEqual(defaults.out_dir, DEFAULT_OUT_DIR)
        self.assertEqual(defaults.rss_budget_mb, 350.0)
        self.assertFalse(defaults.json)

        import contextlib
        import io

        for bad_argv in (
            ["--samples", "0"],
            ["--samples", "-2"],
            ["--interval", "0"],
            ["--interval", "-5"],
            ["--interval", "nan"],
            ["--rss-budget-mb", "0"],
            ["--rss-budget-mb", "inf"],
        ):
            with self.subTest(argv=bad_argv):
                with contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as ctx:
                        parser.parse_args(bad_argv)
                self.assertEqual(ctx.exception.code, 2)

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            stdout_buf = io.StringIO()
            with mock.patch(
                "deck.lab.gnss_probe.soak.sample_pipeline_rss",
                return_value=self._make_sample(),
            ), mock.patch(
                "deck.lab.gnss_probe.soak._check_dmesg_oom",
                return_value={"accessible": True, "oom_events": [], "oom_count": 0},
            ), mock.patch(
                "deck.lab.gnss_probe.soak.time.sleep",
                return_value=None,
            ), contextlib.redirect_stdout(stdout_buf):
                rc = soak_main(["--samples", "2", "--interval", "1", "--out-dir", str(out_dir), "--json"])
            self.assertEqual(rc, 0)
            cli_payload = json.loads(stdout_buf.getvalue())
            self.assertEqual(cli_payload["status"], "PASS")
            self.assertTrue((out_dir / "latest_soak.json").is_file())

            # INCONCLUSIVE (e.g. dmesg inaccessible) exits with code 1
            inc_buf = io.StringIO()
            with mock.patch(
                "deck.lab.gnss_probe.soak.sample_pipeline_rss",
                return_value=self._make_sample(),
            ), mock.patch(
                "deck.lab.gnss_probe.soak._check_dmesg_oom",
                return_value={"accessible": False, "oom_events": [], "oom_count": 0},
            ), mock.patch(
                "deck.lab.gnss_probe.soak.time.sleep",
                return_value=None,
            ), contextlib.redirect_stdout(inc_buf):
                rc_inc = soak_main(["--samples", "1", "--interval", "1", "--out-dir", str(out_dir), "--json"])
            self.assertEqual(rc_inc, 1)
            self.assertEqual(json.loads(inc_buf.getvalue())["status"], "INCONCLUSIVE")

        # Direct script invocation stays passive even while gnss_probe.lock is held
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            out_dir.mkdir()
            lock_fd = acquire_exclusive_lock(out_dir / "gnss_probe.lock")
            self.assertIsNotNone(lock_fd)
            try:
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(REPO_ROOT / "deck" / "lab" / "gnss_probe" / "soak.py"),
                        "--samples",
                        "1",
                        "--interval",
                        "1",
                        "--out-dir",
                        str(out_dir),
                        "--json",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
            finally:
                release_exclusive_lock(lock_fd)

            payload = json.loads(proc.stdout)
            self.assertIn(payload["status"], {"PASS", "FAIL", "INCONCLUSIVE"})
            self.assertEqual(proc.returncode, 0 if payload["status"] == "PASS" else 1)
            self.assertTrue((out_dir / "latest_soak.json").is_file())

    def test_docs_and_gates_docstring_reference_default_out_dir(self) -> None:
        gnss_dir = REPO_ROOT / "deck" / "lab" / "gnss_probe"
        for filename in ("README.md", "GRADUATION.md", "gates.py"):
            text = (gnss_dir / filename).read_text(encoding="utf-8")
            self.assertNotIn("deck/lab/gnss_probe/out/", text, msg=f"stale path in {filename}")
            self.assertIn("/data/local/lab/gnss_probe", text, msg=f"missing DEFAULT_OUT_DIR in {filename}")
        for filename in ("README.md", "GRADUATION.md"):
            text = (gnss_dir / filename).read_text(encoding="utf-8")
            self.assertIn("soak.py", text, msg=f"missing soak.py command in {filename}")


if __name__ == "__main__":
    unittest.main()
