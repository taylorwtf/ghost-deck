"""Offline unit and protocol tests for deck/lab/chronometer/."""

from __future__ import annotations

import ctypes
import errno
import json
import math
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.chronometer import (
    CAP_NET_BIND_SERVICE,
    CAP_SYS_TIME,
    ENV_OPT_IN,
    MODEM_QC_STRATUM,
    STATE_LIVE_GNSS,
    STATE_LIVE_MODEM_QC,
    STATE_STANDBY,
    STATE_STANDBY_LOCK_CONTENTION,
    STATE_STANDBY_OPT_IN_DISABLED,
)
from deck.lab.chronometer.capabilities import (
    ADJ_MICRO,
    ADJ_OFFSET,
    ADJ_OFFSET_SINGLESHOT,
    ADJ_OFFSET_SS_READ,
    ADJ_STATUS,
    ADJ_TIMECONST,
    MAX_PROC_STATUS_BYTES,
    RTC_TIME_STRUCT_FMT,
    STA_PLL,
    STA_UNSYNC,
    decode_rtc_time_bytes,
    parse_proc_status_capabilities,
    probe_adjtimex,
    probe_clock_adjtime,
    probe_proc_capabilities,
    probe_rtc,
    read_rtc_time,
    run_capability_probe,
)
from deck.lab.chronometer.discipline import (
    ClockDiscipliner,
    DEFAULT_PLL_TIME_CONST_GNSS,
    DEFAULT_PLL_TIME_CONST_SECONDARY,
    PLL_MODES,
)
from deck.lab.chronometer.io_utils import (
    DEFAULT_MAX_JSON_READ_BYTES,
    acquire_exclusive_lock,
    append_jsonl_bounded,
    copy_truncate_rotate,
    parse_utc_iso,
    read_regular_file_bytes,
    read_regular_file_tail_bytes,
    release_exclusive_lock,
    utc_iso,
    write_json_atomic,
)
from deck.lab.chronometer.ntp_server import (
    LanNtpServer,
    MAX_CLOCK_STEP_S,
    MODEM_QC_ROOT_DISPERSION_S,
    NTP_HOLDOVER_DRIFT_RATE,
    NTP_LI_NONE,
    NTP_LI_UNSYNC,
    NTP_MODE_SERVER,
    NTP_PACKET_LEN,
    NTP_STRATUM_UNSYNC,
    NtpReferenceState,
    build_client_query,
    build_ntp_reply,
    decode_ntp_packet,
    encode_ntp_packet,
    ntp_ts_to_unix,
    seconds_to_ntp_short,
    unix_to_ntp_ts,
    validate_lan_bind_address,
)
from deck.lab.chronometer.probe import run_chronometer
from deck.lab.chronometer.sources import (
    ChronometerFusion,
    MAX_GNSS_STREAM_BUF_BYTES,
    RtcDriftMonitor,
    TimeSample,
    _monotonic_now,
    ingest_gnss_stream_bytes,
    ingest_nmea_rmc,
    ingest_ubx_nav_pvt,
    monotonic_raw_now,
    read_gnss_jsonl_tail,
    read_gnss_status_file,
    read_modem_qc_offset,
)
from deck.lab.gnss_probe import STATE_LIVE_USB_NMEA, STATE_STANDBY_NO_FIX
from deck.lab.gnss_probe.nmea_capture import (
    UBX_CLASS_NAV,
    UBX_ID_NAV_PVT,
    UBX_ID_NAV_SAT,
    UBX_ID_NAV_SVINFO,
    UBX_NAV_PVT_LEN,
    build_ubx_frame,
    compute_nmea_checksum,
)


def make_nmea(body: str) -> str:
    return f"${body}*{compute_nmea_checksum(body):02X}"


def make_ubx_nav_pvt(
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
) -> bytes:
    payload = bytearray(UBX_NAV_PVT_LEN)
    struct.pack_into("<HBBBBB", payload, 4, year, month, day, hour, minute, sec)
    payload[20] = fix_type
    payload[21] = 0x01 if gnss_fix_ok else 0x00
    payload[23] = num_sv
    struct.pack_into("<iiii", payload, 24, -1224194000, 377749000, 15000, 15000)
    return build_ubx_frame(UBX_CLASS_NAV, UBX_ID_NAV_PVT, bytes(payload))


def make_ubx_nav_sat(cn0_values: tuple[int, ...] = (35, 40), itow: int = 123456) -> bytes:
    payload = bytearray(8 + 12 * len(cn0_values))
    struct.pack_into("<IBB", payload, 0, itow, 1, len(cn0_values))
    for idx, cno in enumerate(cn0_values):
        base = 8 + 12 * idx
        payload[base + 0] = 0
        payload[base + 1] = idx + 1
        payload[base + 2] = cno & 0xFF
    return build_ubx_frame(UBX_CLASS_NAV, UBX_ID_NAV_SAT, bytes(payload))


def make_ubx_nav_svinfo(cn0_values: tuple[int, ...] = (32, 38), itow: int = 123456) -> bytes:
    payload = bytearray(8 + 12 * len(cn0_values))
    struct.pack_into("<IBB", payload, 0, itow, len(cn0_values), 0x02)
    for idx, cno in enumerate(cn0_values):
        base = 8 + 12 * idx
        payload[base + 0] = idx
        payload[base + 1] = idx + 1
        payload[base + 2] = 0x01
        payload[base + 3] = 0x07
        payload[base + 4] = cno & 0xFF
    return build_ubx_frame(UBX_CLASS_NAV, UBX_ID_NAV_SVINFO, bytes(payload))


class _FakeLibc:
    """Deterministic libc stub for testing adjtimex/clock_adjtime and EPERM."""

    def __init__(
        self,
        rc: int = 0,
        err: int = 0,
        ss_read_rc: int | None = None,
        ss_read_err: int = 0,
        freq: int = 0,
        status: int = 0,
    ) -> None:
        self.rc = rc
        self.err = err
        self.ss_read_rc = ss_read_rc
        self.ss_read_err = ss_read_err
        self.freq = int(freq)
        self.status = int(status)
        self.remaining_offset_us: int = 0
        self.calls: list[tuple[str, int, int]] = []
        self.call_details: list[dict[str, Any]] = []

    def advance_slew(self, elapsed_s: float, rate_ppm: float = 500.0) -> int:
        """Advance simulated kernel singleshot slew by ``elapsed_s`` at ``rate_ppm``.

        Returns the signed microseconds absorbed during this interval.
        """
        if self.remaining_offset_us == 0 or elapsed_s <= 0:
            return 0
        step_us = int(round(elapsed_s * rate_ppm))
        if self.remaining_offset_us > 0:
            absorbed = min(self.remaining_offset_us, step_us)
            self.remaining_offset_us -= absorbed
            return absorbed
        absorbed = max(self.remaining_offset_us, -step_us)
        self.remaining_offset_us -= absorbed
        return absorbed

    def _handle_call(self, fn_name: str, tx: Any) -> int:
        modes = int(tx.modes)
        self.calls.append((fn_name, modes, int(tx.offset)))
        self.call_details.append(
            {
                "fn": fn_name,
                "modes": modes,
                "offset": int(tx.offset),
                "status": int(tx.status),
                "constant": int(tx.constant),
            }
        )
        if modes == ADJ_OFFSET_SS_READ:
            rc = self.rc if self.ss_read_rc is None else self.ss_read_rc
            err = self.err if self.ss_read_rc is None else self.ss_read_err
            if rc < 0:
                ctypes.set_errno(err)
            else:
                tx.offset = int(self.remaining_offset_us)
                tx.tick = 10000
                tx.freq = int(self.freq)
                tx.status = int(self.status)
            return rc

        if self.rc < 0:
            ctypes.set_errno(self.err)
        else:
            if modes == ADJ_OFFSET_SINGLESHOT:
                self.remaining_offset_us = int(tx.offset)
            elif (modes & ADJ_OFFSET) and (modes & ADJ_STATUS) and (int(tx.status) & STA_PLL):
                self.remaining_offset_us = int(tx.offset)
                self.status = int(tx.status)
            elif modes == ADJ_STATUS:
                self.status = int(tx.status)
            tx.tick = 10000
            tx.freq = int(self.freq)
            tx.status = int(self.status)
        return self.rc

    def adjtimex(self, tx_ptr: Any) -> int:
        return self._handle_call("adjtimex", tx_ptr._obj)

    def clock_adjtime(self, clock_id: Any, tx_ptr: Any) -> int:
        return self._handle_call("clock_adjtime", tx_ptr._obj)


class TestChronometerLab(unittest.TestCase):
    def test_opt_in_disabled_exits_standby(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            res = run_chronometer(out_dir=out_dir, env={}, max_iterations=1)
            self.assertEqual(res["state"], STATE_STANDBY_OPT_IN_DISABLED)
            self.assertEqual(res["stratum"], 16)
            self.assertIsNone(res["offset_s"])
            self.assertEqual(res["synthetic_rows"], 0)
            self.assertTrue((out_dir / "status.json").is_file())

    def test_lock_contention_exits_standby(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            lock_path = out_dir / "chronometer.lock"
            fd = acquire_exclusive_lock(lock_path)
            self.assertIsNotNone(fd)
            try:
                res = run_chronometer(
                    out_dir=out_dir,
                    env={ENV_OPT_IN: "1"},
                    max_iterations=1,
                )
                self.assertEqual(res["state"], STATE_STANDBY_LOCK_CONTENTION)
                self.assertEqual(res["stratum"], 16)
            finally:
                release_exclusive_lock(fd)

    def test_capability_probe_bitmasks_and_eperm(self) -> None:
        mask_both = (1 << CAP_SYS_TIME) | (1 << CAP_NET_BIND_SERVICE)
        status_text = (
            f"Name:\tpython3\n"
            f"CapEff:\t{mask_both:016x}\n"
            f"CapPrm:\t{mask_both:016x}\n"
            f"CapBnd:\t{mask_both:016x}\n"
            f"Seccomp:\t2\n"
        )
        parsed = parse_proc_status_capabilities(status_text)
        self.assertTrue(parsed["ok"])
        self.assertTrue(parsed["cap_sys_time"])
        self.assertTrue(parsed["cap_net_bind_service"])
        self.assertEqual(parsed["seccomp_mode"], 2)

        parsed_none = parse_proc_status_capabilities("CapEff:\t0000000000000000\nSeccomp:\t2\n")
        self.assertFalse(parsed_none["cap_sys_time"])
        self.assertFalse(parsed_none["cap_net_bind_service"])

        eperm_libc = _FakeLibc(rc=-1, err=errno.EPERM)
        adj = probe_adjtimex(libc=eperm_libc)
        self.assertFalse(adj["supported"])
        self.assertEqual(adj["errno"], errno.EPERM)
        self.assertEqual(adj["errno_name"], "EPERM")

        cadj = probe_clock_adjtime(libc=eperm_libc)
        self.assertFalse(cadj["supported"])
        self.assertEqual(cadj["errno"], errno.EPERM)
        self.assertEqual(cadj["errno_name"], "EPERM")

        with tempfile.TemporaryDirectory() as tmp:
            missing_rtc = Path(tmp) / "rtc0"
            rtc = probe_rtc(rtc_path=missing_rtc)
            self.assertFalse(rtc["exists"])
            self.assertFalse(rtc["read_ok"])
            self.assertEqual(rtc["read_errno"], errno.ENOENT)
            self.assertEqual(rtc["read_errno_name"], "ENOENT")
            self.assertFalse(rtc["write_ok"])
            self.assertEqual(rtc["write_errno"], errno.ENOENT)

            # Full probe with real/missing files never crashes
            status_file = Path(tmp) / "status"
            status_file.write_text(status_text, encoding="utf-8")
            report = run_capability_probe(
                proc_status_path=status_file,
                rtc_path=missing_rtc,
                libc=eperm_libc,
            )
            self.assertFalse(report["can_discipline"])
            self.assertTrue(report["can_bind_privileged_ntp"])
            self.assertGreaterEqual(len(report["unverified_hardware_assumptions"]), 3)

    def test_rtc_struct_decode_and_drift_monitor(self) -> None:
        # 2026-12-18T12:00:00Z -> tm_year=126, tm_mon=11 (0-indexed)
        raw = struct.pack(RTC_TIME_STRUCT_FMT, 0, 0, 12, 18, 11, 126, 5, 351, 0)
        decoded = decode_rtc_time_bytes(raw)
        self.assertIsNotNone(decoded)
        epoch, iso = decoded  # type: ignore[misc]
        self.assertEqual(iso, "2026-12-18T12:00:00Z")
        self.assertAlmostEqual(epoch, parse_utc_iso("2026-12-18T12:00:00Z"), places=3)  # type: ignore[arg-type]

        def pack_rtc_epoch(epoch_s: float) -> bytes:
            tm = time.gmtime(int(math.floor(epoch_s)))
            return struct.pack(
                RTC_TIME_STRUCT_FMT,
                tm.tm_sec,
                tm.tm_min,
                tm.tm_hour,
                tm.tm_mday,
                tm.tm_mon - 1,
                tm.tm_year - 1900,
                (tm.tm_wday + 1) % 7,
                tm.tm_yday - 1,
                0,
            )

        # Simulate RTC drifting +1 second per 100 seconds (+10000 ppm) over 300s
        readings = [
            pack_rtc_epoch(epoch),
            pack_rtc_epoch(epoch + 101.0),
            pack_rtc_epoch(epoch + 202.0),
            pack_rtc_epoch(epoch + 303.0),
        ]
        idx = {"i": 0}

        def fake_ioctl(_fd: int, _req: int, buf: bytearray, _mutate: bool) -> int:
            buf[:] = readings[idx["i"]]
            idx["i"] += 1
            return 0

        mon = RtcDriftMonitor(rtc_path=Path("/dev/null"), ioctl_fn=fake_ioctl)

        s1 = mon.sample(local_ts=epoch, mono_ts=1000.0)
        self.assertTrue(s1["available"])
        self.assertAlmostEqual(s1["rtc_offset_s"], 0.0, places=3)
        self.assertIsNone(s1["rtc_drift_ppm"])

        # Below default min_window_s=300.0 -> drift suppressed during warmup
        s2 = mon.sample(local_ts=epoch + 100.0, mono_ts=1100.0)
        self.assertTrue(s2["available"])
        self.assertAlmostEqual(s2["rtc_offset_s"], 1.0, places=3)
        self.assertIsNone(s2["rtc_drift_ppm"])

        s3 = mon.sample(local_ts=epoch + 200.0, mono_ts=1200.0)
        self.assertTrue(s3["available"])
        self.assertAlmostEqual(s3["rtc_offset_s"], 2.0, places=3)
        self.assertIsNone(s3["rtc_drift_ppm"])

        s4 = mon.sample(local_ts=epoch + 300.0, mono_ts=1300.0)
        self.assertTrue(s4["available"])
        self.assertAlmostEqual(s4["rtc_offset_s"], 3.0, places=3)
        self.assertAlmostEqual(s4["rtc_drift_ppm"], 10000.0, places=1)

    def test_rtc_drift_quantization_jitter_and_warmup(self) -> None:
        base_epoch = parse_utc_iso("2026-12-18T12:00:00Z")
        assert base_epoch is not None
        current_rtc = {"epoch": base_epoch}

        def fake_ioctl(_fd: int, _req: int, buf: bytearray, _mutate: bool) -> int:
            tm = time.gmtime(int(math.floor(current_rtc["epoch"])))
            buf[:] = struct.pack(
                RTC_TIME_STRUCT_FMT,
                tm.tm_sec,
                tm.tm_min,
                tm.tm_hour,
                tm.tm_mday,
                tm.tm_mon - 1,
                tm.tm_year - 1900,
                (tm.tm_wday + 1) % 7,
                tm.tm_yday - 1,
                0,
            )
            return 0

        mon = RtcDriftMonitor(rtc_path=Path("/dev/null"), ioctl_fn=fake_ioctl)

        # Poll a 0 ppm RTC at 2.015s intervals (1-second integer quantization)
        dt = 2.015
        max_abs_ppm = 0.0
        last_res: dict[str, Any] = {}
        for step in range(300):
            elapsed = step * dt
            now = base_epoch + 0.37 + elapsed
            current_rtc["epoch"] = now
            res = mon.sample(local_ts=now, mono_ts=5000.0 + elapsed)
            last_res = res
            if elapsed < 300.0:
                self.assertIsNone(res["rtc_drift_ppm"])
            else:
                self.assertIsNotNone(res["rtc_drift_ppm"])
                max_abs_ppm = max(max_abs_ppm, abs(res["rtc_drift_ppm"]))

        # Quantization noise over >=300s stays bounded well below legacy +488,833 ppm spikes
        self.assertLess(max_abs_ppm, 1000.0)
        self.assertLess(abs(last_res["rtc_drift_ppm"]), 150.0)

    def test_rtc_drift_immune_to_wall_clock_slew_and_step(self) -> None:
        base_epoch = parse_utc_iso("2026-12-18T12:00:00Z")
        assert base_epoch is not None
        current_rtc = {"epoch": base_epoch}

        def fake_ioctl(_fd: int, _req: int, buf: bytearray, _mutate: bool) -> int:
            tm = time.gmtime(int(math.floor(current_rtc["epoch"])))
            buf[:] = struct.pack(
                RTC_TIME_STRUCT_FMT,
                tm.tm_sec,
                tm.tm_min,
                tm.tm_hour,
                tm.tm_mday,
                tm.tm_mon - 1,
                tm.tm_year - 1900,
                (tm.tm_wday + 1) % 7,
                tm.tm_yday - 1,
                0,
            )
            return 0

        mon = RtcDriftMonitor(rtc_path=Path("/dev/null"), ioctl_fn=fake_ioctl)

        # Warm up 0 ppm RTC for 300s at exact 2s intervals
        for elapsed in range(0, 302, 2):
            current_rtc["epoch"] = base_epoch + elapsed
            res = mon.sample(
                local_ts=base_epoch + elapsed,
                mono_ts=1000.0 + elapsed,
            )
        self.assertAlmostEqual(res["rtc_drift_ppm"], 0.0, places=3)

        # +500 ms CLOCK_REALTIME slew changes rtc_offset_s but leaves rtc_drift_ppm at 0
        current_rtc["epoch"] = base_epoch + 302
        slew_res = mon.sample(
            local_ts=base_epoch + 302.5,
            mono_ts=1302.0,
        )
        self.assertAlmostEqual(slew_res["rtc_offset_s"], -0.5, places=3)
        self.assertAlmostEqual(slew_res["rtc_drift_ppm"], 0.0, places=3)

        # -10 s CLOCK_REALTIME backward step changes rtc_offset_s but leaves rtc_drift_ppm at 0
        current_rtc["epoch"] = base_epoch + 304
        step_res = mon.sample(
            local_ts=base_epoch + 294.0,
            mono_ts=1304.0,
        )
        self.assertAlmostEqual(step_res["rtc_offset_s"], 10.0, places=3)
        self.assertAlmostEqual(step_res["rtc_drift_ppm"], 0.0, places=3)

    def test_rtc_drift_step_reset_non_monotonic_and_read_failure(self) -> None:
        base_epoch = parse_utc_iso("2026-12-18T12:00:00Z")
        assert base_epoch is not None
        state: dict[str, Any] = {"epoch": base_epoch, "fail": False}

        def fake_ioctl(_fd: int, _req: int, buf: bytearray, _mutate: bool) -> int:
            if state["fail"]:
                raise OSError(errno.EIO, "simulated rtc read failure")
            tm = time.gmtime(int(math.floor(state["epoch"])))
            buf[:] = struct.pack(
                RTC_TIME_STRUCT_FMT,
                tm.tm_sec,
                tm.tm_min,
                tm.tm_hour,
                tm.tm_mday,
                tm.tm_mon - 1,
                tm.tm_year - 1900,
                (tm.tm_wday + 1) % 7,
                tm.tm_yday - 1,
                0,
            )
            return 0

        mon = RtcDriftMonitor(rtc_path=Path("/dev/null"), ioctl_fn=fake_ioctl)

        # Warm up to 300s
        for elapsed in range(0, 302, 2):
            state["epoch"] = base_epoch + elapsed
            res = mon.sample(local_ts=base_epoch + elapsed, mono_ts=100.0 + elapsed)
        self.assertAlmostEqual(res["rtc_drift_ppm"], 0.0, places=3)
        window_len_before_fail = len(mon._samples)

        # Failed read must return unavailable payload without altering sample window
        state["fail"] = True
        fail_res = mon.sample(local_ts=base_epoch + 302, mono_ts=402.0)
        self.assertFalse(fail_res["available"])
        self.assertEqual(fail_res["errno"], errno.EIO)
        self.assertIsNone(fail_res["rtc_offset_s"])
        self.assertAlmostEqual(fail_res["rtc_drift_ppm"], 0.0, places=3)
        self.assertEqual(len(mon._samples), window_len_before_fail)

        # Recovery read continues using existing window
        state["fail"] = False
        state["epoch"] = base_epoch + 304
        ok_res = mon.sample(local_ts=base_epoch + 304, mono_ts=404.0)
        self.assertTrue(ok_res["available"])
        self.assertAlmostEqual(ok_res["rtc_drift_ppm"], 0.0, places=3)

        # RTC step (+10s > step_threshold_s=2.0) resets window and clears drift
        state["epoch"] = base_epoch + 316
        step_res = mon.sample(local_ts=base_epoch + 306, mono_ts=406.0)
        self.assertTrue(step_res["available"])
        self.assertIsNone(step_res["rtc_drift_ppm"])
        self.assertEqual(len(mon._samples), 1)

        # Re-warming for < 300s stays None, then recovers at 300s
        for extra in range(2, 300, 2):
            state["epoch"] = base_epoch + 316 + extra
            mid_res = mon.sample(
                local_ts=base_epoch + 306 + extra,
                mono_ts=406.0 + extra,
            )
            self.assertIsNone(mid_res["rtc_drift_ppm"])
        state["epoch"] = base_epoch + 316 + 300
        recovered = mon.sample(local_ts=base_epoch + 606, mono_ts=706.0)
        self.assertAlmostEqual(recovered["rtc_drift_ppm"], 0.0, places=3)

        # Non-advancing mono_ts resets window and clears drift
        non_mono = mon.sample(local_ts=base_epoch + 608, mono_ts=706.0)
        self.assertIsNone(non_mono["rtc_drift_ppm"])
        self.assertEqual(len(mon._samples), 1)

    def test_rtc_drift_max_window_eviction_fusion_forward_and_mono_fallback(self) -> None:
        base_epoch = parse_utc_iso("2026-12-18T12:00:00Z")
        assert base_epoch is not None
        current_rtc = {"epoch": base_epoch}

        def fake_ioctl(_fd: int, _req: int, buf: bytearray, _mutate: bool) -> int:
            tm = time.gmtime(int(math.floor(current_rtc["epoch"])))
            buf[:] = struct.pack(
                RTC_TIME_STRUCT_FMT,
                tm.tm_sec,
                tm.tm_min,
                tm.tm_hour,
                tm.tm_mday,
                tm.tm_mon - 1,
                tm.tm_year - 1900,
                (tm.tm_wday + 1) % 7,
                tm.tm_yday - 1,
                0,
            )
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_rtc = Path("/dev/null")

            # Verify max_window_s eviction keeps only recent samples
            mon = RtcDriftMonitor(
                rtc_path=fake_rtc,
                ioctl_fn=fake_ioctl,
                min_window_s=100.0,
                max_window_s=200.0,
            )
            for elapsed in range(0, 501, 100):
                current_rtc["epoch"] = base_epoch + elapsed
                mon.sample(local_ts=base_epoch + elapsed, mono_ts=float(elapsed))
            self.assertLessEqual(mon._samples[-1][0] - mon._samples[0][0], 200.0)

            # Verify ChronometerFusion.poll forwards mono_ts to RtcDriftMonitor
            fusion = ChronometerFusion(
                gnss_status_path=root / "gnss_status.json",
                gnss_jsonl_path=root / "gnss_lab.jsonl",
                decode_state_path=root / "decode_state.json",
                rtc_path=fake_rtc,
                ioctl_fn=fake_ioctl,
            )
            for elapsed in range(0, 301, 100):
                current_rtc["epoch"] = base_epoch + elapsed
                # Introduce wall-clock jitter on the last poll; mono_ts remains steady
                wall_ts = base_epoch + elapsed + (5.0 if elapsed == 300 else 0.0)
                polled = fusion.poll(now_ts=wall_ts, mono_ts=2000.0 + elapsed)
            self.assertTrue(polled["rtc"]["available"])
            self.assertAlmostEqual(polled["rtc"]["rtc_offset_s"], -5.0, places=3)
            self.assertAlmostEqual(polled["rtc"]["rtc_drift_ppm"], 0.0, places=3)

        # Verify _monotonic_now falls back to time.monotonic() when CLOCK_MONOTONIC_RAW is absent
        with mock.patch.object(time, "CLOCK_MONOTONIC_RAW", None, create=True):
            with mock.patch.object(time, "monotonic", return_value=12345.678):
                self.assertAlmostEqual(_monotonic_now(), 12345.678, places=6)

    def test_gnss_nmea_and_ubx_utc_ingestion(self) -> None:
        # Valid NMEA RMC
        rmc = make_nmea("GPRMC,123456.00,A,3746.4940,N,12225.1640,W,0.10,90.0,181226,,,A")
        ref_epoch = parse_utc_iso("2026-12-18T12:34:56Z")
        assert ref_epoch is not None
        sample = ingest_nmea_rmc(rmc, local_ts=ref_epoch - 0.75)
        self.assertIsNotNone(sample)
        assert sample is not None
        self.assertEqual(sample.source, "gnss_nmea")
        self.assertEqual(sample.stratum, 1)
        self.assertAlmostEqual(sample.offset_s, 0.75, places=4)

        # Void NMEA RMC must be rejected (ZERO-MOCK)
        rmc_void = make_nmea("GPRMC,123456.00,V,,,,,,,181226,,,N")
        self.assertIsNone(ingest_nmea_rmc(rmc_void, local_ts=ref_epoch))

        # Corrupt checksum must be rejected
        self.assertIsNone(ingest_nmea_rmc(rmc[:-2] + "00", local_ts=ref_epoch))

        # Valid UBX NAV-PVT
        pvt = make_ubx_nav_pvt(year=2026, month=12, day=18, hour=12, minute=34, sec=56)
        ubx_sample = ingest_ubx_nav_pvt(pvt, local_ts=ref_epoch + 0.4)
        self.assertIsNotNone(ubx_sample)
        assert ubx_sample is not None
        self.assertEqual(ubx_sample.source, "gnss_ubx")
        self.assertEqual(ubx_sample.stratum, 1)
        self.assertAlmostEqual(ubx_sample.offset_s, -0.4, places=4)

        # Invalid UBX fix must be rejected
        pvt_bad = make_ubx_nav_pvt(gnss_fix_ok=False, fix_type=0)
        self.assertIsNone(ingest_ubx_nav_pvt(pvt_bad, local_ts=ref_epoch))

        # Mixed byte stream ingestion
        buf = bytearray(pvt + (rmc + "\r\n").encode("ascii"))
        stream_sample = ingest_gnss_stream_bytes(buf, local_ts=ref_epoch - 0.25)
        self.assertIsNotNone(stream_sample)
        assert stream_sample is not None
        self.assertAlmostEqual(stream_sample.offset_s, 0.25, places=4)

    def test_fusion_priority_gnss_to_modem_qc_to_standby(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gnss_status = root / "gnss_status.json"
            gnss_jsonl = root / "gnss_lab.jsonl"
            decode_state = root / "decode_state.json"
            missing_rtc = root / "no_rtc0"

            now = parse_utc_iso("2026-12-18T12:35:00Z")
            assert now is not None

            fusion = ChronometerFusion(
                gnss_status_path=gnss_status,
                gnss_jsonl_path=gnss_jsonl,
                decode_state_path=decode_state,
                rtc_path=missing_rtc,
                max_gnss_age_s=30.0,
                max_decode_state_age_s=120.0,
            )

            # 1. Neither source present -> STANDBY (ZERO-MOCK)
            res0 = fusion.poll(now_ts=now)
            self.assertEqual(res0["state"], STATE_STANDBY)
            self.assertEqual(res0["stratum"], 16)
            self.assertIsNone(res0["active_source"])
            self.assertIsNone(res0["offset_s"])

            # 2a. Legacy untagged decode_state.json (no qc_timescale) -> rejected (STANDBY)
            write_json_atomic(decode_state, {"qc_offset": -1.3, "offsets": {}})
            os.utime(decode_state, (now - 5.0, now - 5.0))
            res_legacy = fusion.poll(now_ts=now)
            self.assertEqual(res_legacy["state"], STATE_STANDBY)
            self.assertEqual(res_legacy["stratum"], 16)

            # 2b. Modem decode_state.json present, UTC-tagged & fresh -> LIVE_MODEM_QC (stratum 12)
            write_json_atomic(
                decode_state,
                {
                    "qc_offset": -1.3,
                    "qc_timescale": "utc",
                    "qc_leap_seconds": 18,
                    "offsets": {},
                },
            )
            os.utime(decode_state, (now - 5.0, now - 5.0))
            res1 = fusion.poll(now_ts=now)
            self.assertEqual(res1["state"], STATE_LIVE_MODEM_QC)
            self.assertEqual(res1["active_source"], "modem_qc")
            self.assertEqual(res1["stratum"], MODEM_QC_STRATUM)
            self.assertAlmostEqual(res1["offset_s"], -1.3, places=3)

            # 3. GNSS status.json live & fresh overrides modem_qc -> LIVE_GNSS (stratum 1)
            write_json_atomic(
                gnss_status,
                {
                    "ts": now - 2.0,
                    "utc_time": "2026-12-18T12:34:58.500000Z",
                    "state": STATE_LIVE_USB_NMEA,
                    "sats": 8,
                },
            )
            res2 = fusion.poll(now_ts=now)
            self.assertEqual(res2["state"], STATE_LIVE_GNSS)
            self.assertEqual(res2["active_source"], "gnss_status")
            self.assertEqual(res2["stratum"], 1)
            self.assertAlmostEqual(res2["offset_s"], 0.5, places=3)

            # 4. GNSS transitions to STANDBY_NO_FIX -> falls back to modem_qc
            write_json_atomic(
                gnss_status,
                {
                    "ts": now - 1.0,
                    "utc_time": "2026-12-18T12:34:59Z",
                    "state": STATE_STANDBY_NO_FIX,
                    "sats": 0,
                },
            )
            res3 = fusion.poll(now_ts=now)
            self.assertEqual(res3["state"], STATE_LIVE_MODEM_QC)
            self.assertEqual(res3["stratum"], MODEM_QC_STRATUM)

            # 5. Stale decode_state.json -> STANDBY
            os.utime(decode_state, (now - 300.0, now - 300.0))
            res4 = fusion.poll(now_ts=now)
            self.assertEqual(res4["state"], STATE_STANDBY)
            self.assertEqual(res4["stratum"], 16)
            self.assertIsNone(res4["offset_s"])

            # 6. GNSS JSONL tail fallback works
            gnss_jsonl.write_text(
                json.dumps(
                    {
                        "ts": now - 3.0,
                        "utc_time": "2026-12-18T12:34:57.200000Z",
                        "state": STATE_LIVE_USB_NMEA,
                        "fix_valid": True,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            j_sample = read_gnss_jsonl_tail(gnss_jsonl, now_ts=now, max_age_s=30.0)
            self.assertIsNotNone(j_sample)
            assert j_sample is not None
            self.assertAlmostEqual(j_sample.offset_s, 0.2, places=3)

    def test_clock_discipline_readonly_slew_and_eperm_latch(self) -> None:
        sample = TimeSample(
            source="gnss_nmea",
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            ref_epoch=1766061297.2,
            local_ts=1766061296.0,
            offset_s=1.2,
            utc_time="2026-12-18T12:34:57Z",
        )
        caps_ok = {
            "can_discipline": True,
            "clock_adjtime": {"supported": True},
            "adjtimex": {"supported": True},
        }

        # Read-only by default (apply_enabled=False)
        libc_ro = _FakeLibc(rc=0)
        d_ro = ClockDiscipliner(apply_enabled=False, capabilities=caps_ok, libc=libc_ro)
        st_ro = d_ro.apply(sample)
        self.assertEqual(st_ro["mode"], "readonly")
        self.assertEqual(len(libc_ro.calls), 0)

        # Apply enabled + capability granted -> bounded slew (clamped to 0.5s = 500000 us)
        libc_ok = _FakeLibc(rc=0)
        d_ok = ClockDiscipliner(apply_enabled=True, capabilities=caps_ok, libc=libc_ok)
        st_ok = d_ok.apply(sample)
        self.assertEqual(st_ok["mode"], "slew")
        self.assertEqual(st_ok["applied_count"], 1)
        self.assertEqual(st_ok["last_slew_us"], 500_000)
        self.assertEqual(len(libc_ok.calls), 1)

        # EPERM latches read-only immediately and never retries blocked syscall
        libc_eperm = _FakeLibc(rc=-1, err=errno.EPERM)
        d_eperm = ClockDiscipliner(apply_enabled=True, capabilities=caps_ok, libc=libc_eperm)
        st1 = d_eperm.apply(sample)
        self.assertTrue(st1["eperm_latched"])
        self.assertEqual(st1["mode"], "readonly")
        self.assertEqual(st1["last_errno"], errno.EPERM)
        self.assertEqual(st1["last_errno_name"], "EPERM")
        self.assertEqual(len(libc_eperm.calls), 1)

        st2 = d_eperm.apply(sample)
        self.assertEqual(st2["last_action"], "readonly_eperm_latched")
        self.assertEqual(len(libc_eperm.calls), 1)  # Never retried!

    def test_ntp_rfc5905_codec_and_bind_guard(self) -> None:
        now = 1766061296.125
        sec, frac = unix_to_ntp_ts(now)
        self.assertAlmostEqual(ntp_ts_to_unix(sec, frac), now, places=5)

        pkt = encode_ntp_packet(
            li=NTP_LI_NONE,
            vn=4,
            mode=NTP_MODE_SERVER,
            stratum=1,
            ref_id="GNSS",
            ref_ts=(sec, frac),
            orig_ts=(sec, frac),
            recv_ts=(sec, frac),
            tx_ts=(sec, frac),
        )
        self.assertEqual(len(pkt), NTP_PACKET_LEN)
        dec = decode_ntp_packet(pkt)
        self.assertIsNotNone(dec)
        assert dec is not None
        self.assertEqual(dec["li"], 0)
        self.assertEqual(dec["vn"], 4)
        self.assertEqual(dec["mode"], 4)
        self.assertEqual(dec["stratum"], 1)
        self.assertEqual(dec["ref_id_ascii"], "GNSS")
        self.assertAlmostEqual(dec["tx_unix"], now, places=5)
        self.assertIsNone(decode_ntp_packet(b"short"))

        # Bind address validation (OFFLINE-FIRST)
        for allowed in ("127.0.0.1", "::1", "192.168.1.50", "10.0.0.2", "172.16.5.4", "169.254.1.2"):
            ip, _fam = validate_lan_bind_address(allowed)
            self.assertEqual(ip, allowed)
        for forbidden in ("0.0.0.0", "::", "129.6.1.1", "8.8.8.8", "pool.ntp.org"):
            with self.assertRaises(ValueError):
                validate_lan_bind_address(forbidden)

    def test_lan_ntp_udp_server_live_and_standby(self) -> None:
        fixed_now = 1766061296.5
        server = LanNtpServer(bind_addr="127.0.0.1", port=0, clock_fn=lambda: fixed_now)
        self.assertTrue(server.start())
        assert server.bound_port is not None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(2.0)
            try:
                # 1. Default STANDBY -> LI=3, stratum=16, ref_id=INIT
                req = build_client_query(tx_unix=fixed_now - 0.1)
                sock.sendto(req, ("127.0.0.1", server.bound_port))
                raw, _ = sock.recvfrom(512)
                self.assertEqual(len(raw), NTP_PACKET_LEN)
                rep = decode_ntp_packet(raw)
                assert rep is not None
                self.assertEqual(rep["li"], NTP_LI_UNSYNC)
                self.assertEqual(rep["stratum"], NTP_STRATUM_UNSYNC)
                self.assertEqual(rep["ref_id_ascii"], "INIT")
                self.assertEqual(rep["orig_ts"], decode_ntp_packet(req)["tx_ts"])  # type: ignore[index]

                # 2. Switch to LIVE_GNSS (+1.25s offset) -> LI=0, stratum=1, ref_id=GNSS
                sample = TimeSample(
                    source="gnss_nmea",
                    state=STATE_LIVE_GNSS,
                    stratum=1,
                    ref_id="GNSS",
                    ref_epoch=fixed_now + 1.25,
                    local_ts=fixed_now,
                    offset_s=1.25,
                    utc_time="2026-12-18T12:34:57Z",
                )
                server.update_reference(
                    {
                        "state": STATE_LIVE_GNSS,
                        "stratum": 1,
                        "ref_id": "GNSS",
                        "offset_s": 1.25,
                        "sample": sample,
                    }
                )
                sock.sendto(req, ("127.0.0.1", server.bound_port))
                raw2, _ = sock.recvfrom(512)
                self.assertEqual(len(raw2), NTP_PACKET_LEN)
                rep2 = decode_ntp_packet(raw2)
                assert rep2 is not None
                self.assertEqual(rep2["li"], NTP_LI_NONE)
                self.assertEqual(rep2["stratum"], 1)
                self.assertEqual(rep2["ref_id_ascii"], "GNSS")
                self.assertAlmostEqual(rep2["tx_unix"], fixed_now + 1.25, places=4)

                # 3. Malformed short packet increments malformed counter without crash
                sock.sendto(b"\x1bshort", ("127.0.0.1", server.bound_port))
                time.sleep(0.1)
                st = server.status()
                self.assertEqual(st["responses_sent"], 2)
                self.assertEqual(st["responses_standby"], 1)
                self.assertEqual(st["queries_malformed"], 1)
            finally:
                sock.close()
        finally:
            server.stop()
            self.assertFalse(server.running)

    def test_copy_truncate_jsonl_rotation_preserves_inode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            jsonl = Path(tmp) / "chronometer_lab.jsonl"
            append_jsonl_bounded(jsonl, {"seq": 1, "pad": "x" * 200}, max_bytes=250, max_backups=2)
            inode_before = os.stat(jsonl).st_ino
            rotated = append_jsonl_bounded(
                jsonl, {"seq": 2, "pad": "y" * 200}, max_bytes=250, max_backups=2
            )
            self.assertFalse(rotated)
            rotated2 = append_jsonl_bounded(
                jsonl, {"seq": 3, "pad": "z" * 50}, max_bytes=250, max_backups=2
            )
            self.assertTrue(rotated2)
            self.assertEqual(os.stat(jsonl).st_ino, inode_before)
            self.assertTrue(Path(f"{jsonl}.1").is_file())
            lines = jsonl.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["seq"], 3)

    def test_append_jsonl_bounded_rejects_symlinks_and_non_regular_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            victim = root / "victim.log"
            victim.write_text("ORIGINAL\n", encoding="utf-8")
            sym = root / "chronometer_lab.jsonl"
            os.symlink(victim, sym)

            # copy_truncate_rotate refuses symlink and preserves boolean False return
            self.assertFalse(copy_truncate_rotate(sym, max_bytes=1, max_backups=2))
            self.assertEqual(victim.read_text(encoding="utf-8"), "ORIGINAL\n")

            # Repeated append_jsonl_bounded calls fail closed with ELOOP and 0 bytes appended
            for seq in range(5):
                with self.assertRaises(OSError) as ctx:
                    append_jsonl_bounded(
                        sym,
                        {"seq": seq, "pad": "x" * 60},
                        max_bytes=80,
                        max_backups=2,
                    )
                self.assertEqual(ctx.exception.errno, errno.ELOOP)
            self.assertEqual(victim.read_text(encoding="utf-8"), "ORIGINAL\n")
            self.assertFalse(Path(f"{sym}.1").exists())

            # Non-regular targets (directory and FIFO) fail closed with EINVAL
            dir_target = root / "as_dir.jsonl"
            dir_target.mkdir()
            self.assertFalse(copy_truncate_rotate(dir_target, max_bytes=1, max_backups=2))
            with self.assertRaises(OSError) as ctx_dir:
                append_jsonl_bounded(dir_target, {"seq": 1}, max_bytes=80, max_backups=2)
            self.assertEqual(ctx_dir.exception.errno, errno.EINVAL)

            fifo_target = root / "as_fifo.jsonl"
            os.mkfifo(fifo_target)
            self.assertFalse(copy_truncate_rotate(fifo_target, max_bytes=1, max_backups=2))
            with self.assertRaises(OSError) as ctx_fifo:
                append_jsonl_bounded(fifo_target, {"seq": 1}, max_bytes=80, max_backups=2)
            self.assertEqual(ctx_fifo.exception.errno, errno.EINVAL)

    def test_copy_truncate_rotate_rejects_concurrent_fifo_backup_without_blocking(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / "chronometer_lab.jsonl"
            payload = '{"seq":1,"pad":"' + ("x" * 200) + '"}\n'
            log.write_text(payload, encoding="utf-8")
            backup1 = Path(f"{log}.1")
            backup1.write_text("stale\n", encoding="utf-8")

            real_unlink = os.unlink

            def _inject_fifo_no_reader(p: os.PathLike[str] | str) -> None:
                real_unlink(p)
                if os.fspath(p) == str(backup1):
                    os.mkfifo(backup1)

            # 1. No reader on FIFO -> O_NONBLOCK raises ENXIO, normalized to EINVAL without hang
            t0 = time.monotonic()
            with mock.patch(
                "deck.lab.chronometer.io_utils.os.unlink",
                side_effect=_inject_fifo_no_reader,
            ):
                with self.assertRaises(OSError) as ctx_no_reader:
                    copy_truncate_rotate(log, max_bytes=50, max_backups=1)
            self.assertEqual(ctx_no_reader.exception.errno, errno.EINVAL)
            self.assertLess(time.monotonic() - t0, 1.0)
            self.assertEqual(log.read_text(encoding="utf-8"), payload)

            # 2. Reader holding FIFO open -> fstat S_ISREG check rejects with EINVAL without hang
            reader_fds: list[int] = []

            def _inject_fifo_with_reader(p: os.PathLike[str] | str) -> None:
                real_unlink(p)
                if os.fspath(p) == str(backup1):
                    os.mkfifo(backup1)
                    reader_fds.append(
                        os.open(str(backup1), os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
                    )

            try:
                t1 = time.monotonic()
                with mock.patch(
                    "deck.lab.chronometer.io_utils.os.unlink",
                    side_effect=_inject_fifo_with_reader,
                ):
                    with self.assertRaises(OSError) as ctx_with_reader:
                        copy_truncate_rotate(log, max_bytes=50, max_backups=1)
                self.assertEqual(ctx_with_reader.exception.errno, errno.EINVAL)
                self.assertLess(time.monotonic() - t1, 1.0)
                self.assertEqual(log.read_text(encoding="utf-8"), payload)
            finally:
                for rfd in reader_fds:
                    try:
                        os.close(rfd)
                    except OSError:
                        pass

    def test_cli_end_to_end_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            env = dict(os.environ)
            env[ENV_OPT_IN] = "1"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "deck" / "lab" / "chronometer" / "probe.py"),
                    "--out-dir",
                    str(out_dir),
                    "--gnss-status",
                    str(Path(tmp) / "missing_gnss.json"),
                    "--gnss-jsonl",
                    str(Path(tmp) / "missing_gnss.jsonl"),
                    "--decode-state",
                    str(Path(tmp) / "missing_decode.json"),
                    "--rtc",
                    str(Path(tmp) / "missing_rtc0"),
                    "--once",
                    "--json",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["state"], STATE_STANDBY)
            self.assertEqual(payload["stratum"], 16)
            self.assertEqual(payload["synthetic_rows"], 0)
            self.assertIsNotNone(payload["capabilities"])
            self.assertTrue((out_dir / "status.json").is_file())
            self.assertTrue((out_dir / "capabilities.json").is_file())
            self.assertTrue((out_dir / "chronometer_lab.jsonl").is_file())

    def test_clock_discipline_singleshot_mode_and_deduplication(self) -> None:
        gnss_sample = TimeSample(
            source="gnss_status",
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            ref_epoch=1766061297.2,
            local_ts=1766061296.0,
            offset_s=1.2,
            utc_time="2026-12-18T12:34:57Z",
        )
        caps_ok = {
            "can_discipline": True,
            "clock_adjtime": {"supported": True},
            "adjtimex": {"supported": True},
        }
        mono_now = [1000.0]
        libc_ok = _FakeLibc(rc=0, freq=65536)
        d = ClockDiscipliner(
            apply_enabled=True,
            capabilities=caps_ok,
            libc=libc_ok,
            monotonic_fn=lambda: mono_now[0],
        )

        # First poll applies persistent kernel PLL mode with STA_PLL and clamped offset
        st1 = d.apply(gnss_sample)
        self.assertEqual(st1["mode"], "slew")
        self.assertEqual(st1["applied_count"], 1)
        self.assertEqual(st1["last_action"], "slew_clock_adjtime")
        self.assertEqual(st1["last_slew_us"], 500_000)
        self.assertTrue(st1["pll_armed"])
        self.assertEqual(st1["freq"], 65536)
        self.assertEqual(st1["status"], STA_PLL)
        self.assertEqual(
            libc_ok.calls,
            [("clock_adjtime", PLL_MODES, 500_000)],
        )
        self.assertEqual(
            PLL_MODES,
            ADJ_OFFSET | ADJ_MICRO | ADJ_STATUS | ADJ_TIMECONST,
        )
        self.assertEqual(libc_ok.call_details[0]["status"], STA_PLL)
        self.assertEqual(libc_ok.call_details[0]["constant"], DEFAULT_PLL_TIME_CONST_GNSS)

        # Repeated polls with identical GNSS sample do not re-invoke slew syscall
        # (only read-only ADJ_OFFSET_SS_READ progress queries are issued)
        st2 = d.apply(gnss_sample)
        st3 = d.apply(gnss_sample)
        self.assertEqual(st2["last_action"], "duplicate_sample_noop")
        self.assertEqual(st2["last_slew_us"], 0)
        self.assertEqual(st2["absorbed_slew_us"], 0)
        self.assertEqual(st2["remaining_slew_us"], 500_000)
        self.assertEqual(st3["last_action"], "duplicate_sample_noop")
        self.assertEqual(st3["applied_count"], 1)
        slew_calls = [c for c in libc_ok.calls if c[1] == PLL_MODES]
        read_calls = [c for c in libc_ok.calls if c[1] == ADJ_OFFSET_SS_READ]
        self.assertEqual(len(slew_calls), 1)
        self.assertEqual(len(read_calls), 2)
        self.assertEqual(ADJ_OFFSET_SS_READ, 0xA001)

        # New GNSS sample after min_update_interval_s invokes syscall once with negative clamped slew
        mono_now[0] += 20.0
        gnss_sample_2 = TimeSample(
            source="gnss_status",
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            ref_epoch=1766061298.8,
            local_ts=1766061299.0,
            offset_s=-0.2,
            utc_time="2026-12-18T12:34:58.800000Z",
        )
        st4 = d.apply(gnss_sample_2)
        self.assertEqual(st4["applied_count"], 2)
        self.assertEqual(st4["last_slew_us"], -200_000)
        self.assertEqual(st4["absorbed_slew_us"], 0)
        self.assertEqual(st4["remaining_slew_us"], -200_000)
        slew_calls = [c for c in libc_ok.calls if c[1] == PLL_MODES]
        self.assertEqual(len(slew_calls), 2)
        self.assertEqual(
            slew_calls[1],
            ("clock_adjtime", PLL_MODES, -200_000),
        )

        # Modem qc_offset NEVER triggers kernel slews by default even with apply_enabled=True & can_discipline=True
        modem_1 = TimeSample(
            source="modem_qc",
            state=STATE_LIVE_MODEM_QC,
            stratum=MODEM_QC_STRATUM,
            ref_id="LTE",
            ref_epoch=1766061300.25,
            local_ts=1766061300.0,
            offset_s=0.25,
            utc_time="2026-12-18T12:35:00.250000Z",
            metadata={
                "decode_state_path": "/tmp/decode_state.json",
                "mtime": 1766061295.0,
                "qc_timescale": "utc",
            },
        )
        modem_2 = TimeSample(
            source="modem_qc",
            state=STATE_LIVE_MODEM_QC,
            stratum=MODEM_QC_STRATUM,
            ref_id="LTE",
            ref_epoch=1766061304.15,
            local_ts=1766061304.0,
            offset_s=0.15,
            utc_time="2026-12-18T12:35:04.150000Z",
            metadata={
                "decode_state_path": "/tmp/decode_state.json",
                "mtime": 1766061303.0,
                "qc_timescale": "utc",
            },
        )
        slew_calls_before_modem = len(
            [c for c in libc_ok.calls if c[1] == PLL_MODES]
        )
        st5 = d.apply(modem_1)
        self.assertEqual(st5["last_action"], "readonly_untrusted_source")
        self.assertEqual(st5["applied_count"], 2)
        self.assertEqual(st5["last_slew_us"], 0)
        self.assertEqual(st5["sample_slew_us"], 0)
        self.assertEqual(st5["absorbed_slew_us"], 0)
        self.assertEqual(st5["remaining_slew_us"], -200_000)
        self.assertEqual(
            len([c for c in libc_ok.calls if c[1] == PLL_MODES]),
            slew_calls_before_modem,
        )

        st6 = d.apply(modem_2)
        self.assertEqual(st6["last_action"], "readonly_untrusted_source")
        self.assertEqual(st6["applied_count"], 2)
        self.assertEqual(st6["last_slew_us"], 0)
        self.assertEqual(st6["sample_slew_us"], 0)
        self.assertEqual(st6["absorbed_slew_us"], 0)
        self.assertEqual(st6["remaining_slew_us"], -200_000)
        self.assertEqual(
            len([c for c in libc_ok.calls if c[1] == PLL_MODES]),
            slew_calls_before_modem,
        )

    def test_gnss_fix_loss_does_not_revive_older_jsonl_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gnss_status = root / "gnss_status.json"
            gnss_jsonl = root / "gnss_lab.jsonl"
            decode_state = root / "decode_state.json"
            missing_rtc = root / "no_rtc0"

            now = parse_utc_iso("2026-12-18T12:35:00Z")
            assert now is not None

            # Write a 10-second-old LIVE_USB_NMEA row into gnss_lab.jsonl
            gnss_jsonl.write_text(
                json.dumps(
                    {
                        "ts": now - 10.0,
                        "utc_time": "2026-12-18T12:34:50.250000Z",
                        "state": STATE_LIVE_USB_NMEA,
                        "fix_valid": True,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            # Write fresh STANDBY_NO_FIX into gnss_status.json
            write_json_atomic(
                gnss_status,
                {
                    "ts": now - 1.0,
                    "utc_time": "2026-12-18T12:34:59Z",
                    "state": STATE_STANDBY_NO_FIX,
                    "fix_valid": False,
                    "sats": 0,
                },
            )
            # Fresh UTC-tagged modem_qc available as conservative Stratum 12 fallback
            write_json_atomic(
                decode_state,
                {
                    "qc_offset": -0.42,
                    "qc_timescale": "utc",
                    "qc_leap_seconds": 18,
                    "offsets": {},
                },
            )
            os.utime(decode_state, (now - 3.0, now - 3.0))

            fusion = ChronometerFusion(
                gnss_status_path=gnss_status,
                gnss_jsonl_path=gnss_jsonl,
                decode_state_path=decode_state,
                rtc_path=missing_rtc,
                max_gnss_age_s=30.0,
                max_decode_state_age_s=120.0,
            )

            # Must fall back to LIVE_MODEM_QC immediately instead of reviving 10s-old JSONL row
            res_modem = fusion.poll(now_ts=now)
            self.assertEqual(res_modem["state"], STATE_LIVE_MODEM_QC)
            self.assertEqual(res_modem["stratum"], MODEM_QC_STRATUM)
            self.assertEqual(res_modem["active_source"], "modem_qc")

            # Without fresh modem_qc, must drop to STANDBY (Stratum 16)
            decode_state.unlink()
            res_standby = fusion.poll(now_ts=now)
            self.assertEqual(res_standby["state"], STATE_STANDBY)
            self.assertEqual(res_standby["stratum"], 16)
            self.assertIsNone(res_standby["active_source"])

            # Direct read_gnss_jsonl_tail must stop backward scan on fresh non-live latest row
            with open(gnss_jsonl, "a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "ts": now - 1.0,
                            "utc_time": "2026-12-18T12:34:59Z",
                            "state": STATE_STANDBY_NO_FIX,
                            "fix_valid": False,
                        }
                    )
                    + "\n"
                )
            self.assertIsNone(read_gnss_jsonl_tail(gnss_jsonl, now_ts=now, max_age_s=30.0))

    def test_standby_exits_preserve_locked_daemon_status_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            status_path = out_dir / "status.json"
            lock_path = out_dir / "chronometer.lock"
            live_status = {
                "state": STATE_LIVE_GNSS,
                "stratum": 1,
                "active_source": "gnss_status",
                "offset_s": 0.012,
            }

            fd = acquire_exclusive_lock(lock_path)
            self.assertIsNotNone(fd)
            try:
                write_json_atomic(status_path, live_status)

                # Opt-in disabled probe while daemon holds lock must NOT clobber status.json
                res_opt = run_chronometer(out_dir=out_dir, env={}, max_iterations=1)
                self.assertEqual(res_opt["state"], STATE_STANDBY_OPT_IN_DISABLED)
                self.assertEqual(json.loads(status_path.read_text(encoding="utf-8")), live_status)

                # Lock-contended probe while daemon holds lock must NOT clobber status.json
                res_lock = run_chronometer(
                    out_dir=out_dir, env={ENV_OPT_IN: "1"}, max_iterations=1
                )
                self.assertEqual(res_lock["state"], STATE_STANDBY_LOCK_CONTENTION)
                self.assertEqual(json.loads(status_path.read_text(encoding="utf-8")), live_status)
            finally:
                release_exclusive_lock(fd)

            # Once lock is released, opt-in disabled probe acquires lock, writes status.json, and releases
            res_unlocked = run_chronometer(out_dir=out_dir, env={}, max_iterations=1)
            self.assertEqual(res_unlocked["state"], STATE_STANDBY_OPT_IN_DISABLED)
            persisted = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["state"], STATE_STANDBY_OPT_IN_DISABLED)
            self.assertEqual(persisted["stratum"], 16)

            # Verify lock was released immediately
            fd_after = acquire_exclusive_lock(lock_path)
            self.assertIsNotNone(fd_after)
            release_exclusive_lock(fd_after)

    def test_ingest_gnss_stream_bytes_chunked_ubx_with_0x0a_and_buffer_cap(self) -> None:
        # October (month=10 == 0x0A) embeds 0x0A inside the UBX NAV-PVT payload
        pvt = make_ubx_nav_pvt(year=2026, month=10, day=18, hour=12, minute=34, sec=56)
        self.assertEqual(len(pvt), 100)
        self.assertIn(0x0A, pvt)
        ref_epoch = parse_utc_iso("2026-10-18T12:34:56Z")
        assert ref_epoch is not None

        # Verify arbitrary 2-chunk split across every byte boundary (including 0xB5|0x62 and after 0x0A)
        for split in range(1, len(pvt)):
            buf = bytearray()
            buf.extend(pvt[:split])
            res1 = ingest_gnss_stream_bytes(buf, local_ts=ref_epoch - 0.1)
            self.assertIsNone(res1, msg=f"unexpected early decode at split={split}")
            self.assertEqual(len(buf), split, msg=f"partial UBX truncated at split={split}")

            buf.extend(pvt[split:])
            res2 = ingest_gnss_stream_bytes(buf, local_ts=ref_epoch - 0.1)
            self.assertIsNotNone(res2, msg=f"failed to decode UBX at split={split}")
            assert res2 is not None
            self.assertEqual(res2.source, "gnss_ubx")
            self.assertEqual(res2.utc_time, "2026-10-18T12:34:56Z")
            self.assertAlmostEqual(res2.offset_s, 0.1, places=4)
            self.assertEqual(len(buf), 0)

        # Mixed NMEA line followed by partial UBX frame containing 0x0A
        rmc = make_nmea("GPRMC,123455.00,A,3746.4940,N,12225.1640,W,0.10,90.0,181026,,,A")
        buf_mixed = bytearray((rmc + "\r\n").encode("ascii") + pvt[:30])
        sample_nmea = ingest_gnss_stream_bytes(buf_mixed, local_ts=ref_epoch - 1.0)
        self.assertIsNotNone(sample_nmea)
        assert sample_nmea is not None
        self.assertEqual(sample_nmea.source, "gnss_nmea")
        self.assertEqual(bytes(buf_mixed), pvt[:30])

        buf_mixed.extend(pvt[30:])
        sample_ubx = ingest_gnss_stream_bytes(buf_mixed, local_ts=ref_epoch)
        self.assertIsNotNone(sample_ubx)
        assert sample_ubx is not None
        self.assertEqual(sample_ubx.source, "gnss_ubx")
        self.assertEqual(sample_ubx.utc_time, "2026-10-18T12:34:56Z")

        # Malformed stream with stray UBX sync header is capped to MAX_GNSS_STREAM_BUF_BYTES
        malformed = bytearray(b"\xb5\x62" + b"Z" * (MAX_GNSS_STREAM_BUF_BYTES + 1024))
        self.assertIsNone(ingest_gnss_stream_bytes(malformed, local_ts=ref_epoch))
        self.assertLessEqual(len(malformed), MAX_GNSS_STREAM_BUF_BYTES)

    def test_ingest_gnss_stream_bytes_non_pvt_ubx_stray_sync_and_arrival_order(self) -> None:
        rmc_55 = make_nmea("GPRMC,123455.00,A,3746.4940,N,12225.1640,W,0.10,90.0,181026,,,A")
        rmc_57 = make_nmea("GPRMC,123457.00,A,3746.4940,N,12225.1640,W,0.10,90.0,181026,,,A")
        pvt_56 = make_ubx_nav_pvt(year=2026, month=10, day=18, hour=12, minute=34, sec=56)
        nav_sat = make_ubx_nav_sat()
        nav_svinfo = make_ubx_nav_svinfo()
        ref_epoch = parse_utc_iso("2026-10-18T12:34:56Z")
        assert ref_epoch is not None

        # Valid UBX NAV-SAT frame ahead of $GPRMC must not stall NMEA parsing
        buf_sat = bytearray(nav_sat + (rmc_55 + "\r\n").encode("ascii"))
        sample_after_sat = ingest_gnss_stream_bytes(buf_sat, local_ts=ref_epoch - 1.0)
        self.assertIsNotNone(sample_after_sat)
        assert sample_after_sat is not None
        self.assertEqual(sample_after_sat.source, "gnss_nmea")
        self.assertEqual(sample_after_sat.utc_time, "2026-10-18T12:34:55Z")
        self.assertEqual(len(buf_sat), 0)

        # Valid UBX NAV-SVINFO frame ahead of $GPRMC must not stall NMEA parsing
        buf_svinfo = bytearray(nav_svinfo + (rmc_57 + "\r\n").encode("ascii"))
        sample_after_svinfo = ingest_gnss_stream_bytes(buf_svinfo, local_ts=ref_epoch + 1.0)
        self.assertIsNotNone(sample_after_svinfo)
        assert sample_after_svinfo is not None
        self.assertEqual(sample_after_svinfo.source, "gnss_nmea")
        self.assertEqual(sample_after_svinfo.utc_time, "2026-10-18T12:34:57Z")
        self.assertEqual(len(buf_svinfo), 0)

        # Stray 0xB5 0x62 prefix (oversized length bound) before $GPRMC resyncs immediately
        stray_oversized = b"\xb5\x62\x01\x02\xff\x7f" + (rmc_55 + "\r\n").encode("ascii")
        buf_stray_oversized = bytearray(stray_oversized)
        sample_stray_1 = ingest_gnss_stream_bytes(buf_stray_oversized, local_ts=ref_epoch - 1.0)
        self.assertIsNotNone(sample_stray_1)
        assert sample_stray_1 is not None
        self.assertEqual(sample_stray_1.source, "gnss_nmea")
        self.assertEqual(sample_stray_1.utc_time, "2026-10-18T12:34:55Z")
        self.assertEqual(len(buf_stray_oversized), 0)

        # Stray 0xB5 0x62 prefix (valid length bound, bad Fletcher-8 checksum) before $GPRMC
        # resyncs once enough bytes arrive to fail the checksum check
        stray_bad_ck = b"\xb5\x62\x01\x07\x04\x00\x00\x00" + (rmc_57 + "\r\n").encode("ascii")
        buf_stray_bad_ck = bytearray(stray_bad_ck)
        sample_stray_2 = ingest_gnss_stream_bytes(buf_stray_bad_ck, local_ts=ref_epoch + 1.0)
        self.assertIsNotNone(sample_stray_2)
        assert sample_stray_2 is not None
        self.assertEqual(sample_stray_2.source, "gnss_nmea")
        self.assertEqual(sample_stray_2.utc_time, "2026-10-18T12:34:57Z")
        self.assertEqual(len(buf_stray_bad_ck), 0)

        # Interleaved arrival order in a single call: $GPRMC then NAV-PVT -> returns NAV-PVT
        buf_rmc_then_pvt = bytearray((rmc_55 + "\r\n").encode("ascii") + pvt_56)
        sample_rmc_then_pvt = ingest_gnss_stream_bytes(buf_rmc_then_pvt, local_ts=ref_epoch)
        self.assertIsNotNone(sample_rmc_then_pvt)
        assert sample_rmc_then_pvt is not None
        self.assertEqual(sample_rmc_then_pvt.source, "gnss_ubx")
        self.assertEqual(sample_rmc_then_pvt.utc_time, "2026-10-18T12:34:56Z")
        self.assertEqual(len(buf_rmc_then_pvt), 0)

        # Interleaved arrival order in a single call: NAV-PVT then $GPRMC -> returns $GPRMC
        buf_pvt_then_rmc = bytearray(pvt_56 + (rmc_57 + "\r\n").encode("ascii"))
        sample_pvt_then_rmc = ingest_gnss_stream_bytes(buf_pvt_then_rmc, local_ts=ref_epoch)
        self.assertIsNotNone(sample_pvt_then_rmc)
        assert sample_pvt_then_rmc is not None
        self.assertEqual(sample_pvt_then_rmc.source, "gnss_nmea")
        self.assertEqual(sample_pvt_then_rmc.utc_time, "2026-10-18T12:34:57Z")
        self.assertEqual(len(buf_pvt_then_rmc), 0)

    def test_modem_qc_requires_utc_timescale_and_supports_qc_offset_ts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            decode_state = Path(tmp) / "decode_state.json"
            now = parse_utc_iso("2026-12-18T12:35:00Z")
            assert now is not None

            # 1. Untagged legacy decode_state.json -> rejected
            write_json_atomic(decode_state, {"qc_offset": 18.0, "offsets": {}})
            os.utime(decode_state, (now - 2.0, now - 2.0))
            self.assertIsNone(read_modem_qc_offset(decode_state, now_ts=now, max_age_s=120.0))

            # 2. Explicit non-UTC timescale (e.g. "gps") -> rejected
            write_json_atomic(
                decode_state,
                {"qc_offset": 18.0, "qc_timescale": "gps", "offsets": {}},
            )
            os.utime(decode_state, (now - 2.0, now - 2.0))
            self.assertIsNone(read_modem_qc_offset(decode_state, now_ts=now, max_age_s=120.0))

            # 3. UTC-tagged with stale qc_offset_ts (even with fresh file mtime) -> rejected
            write_json_atomic(
                decode_state,
                {
                    "qc_offset": 0.1,
                    "qc_timescale": "utc",
                    "qc_leap_seconds": 18,
                    "qc_offset_ts": now - 300.0,
                    "qc_offset_source": "local",
                    "offsets": {},
                },
            )
            os.utime(decode_state, (now - 1.0, now - 1.0))
            self.assertIsNone(read_modem_qc_offset(decode_state, now_ts=now, max_age_s=120.0))

            # 4. UTC-tagged with fresh qc_offset_ts -> accepted with stratum 12 and metadata
            write_json_atomic(
                decode_state,
                {
                    "qc_offset": -0.2,
                    "qc_timescale": "utc",
                    "qc_leap_seconds": 18,
                    "qc_offset_ts": now - 10.0,
                    "qc_offset_source": "local",
                    "offsets": {},
                },
            )
            os.utime(decode_state, (now - 1.0, now - 1.0))
            sample = read_modem_qc_offset(decode_state, now_ts=now, max_age_s=120.0)
            self.assertIsNotNone(sample)
            assert sample is not None
            self.assertEqual(sample.state, STATE_LIVE_MODEM_QC)
            self.assertEqual(sample.stratum, MODEM_QC_STRATUM)
            self.assertAlmostEqual(sample.offset_s, -0.2, places=6)
            self.assertAlmostEqual(sample.age_s, 10.0, places=3)
            self.assertEqual(sample.metadata.get("qc_timescale"), "utc")
            self.assertEqual(sample.metadata.get("qc_leap_seconds"), 18)
            self.assertEqual(sample.metadata.get("freshness_source"), "qc_offset_ts")
            self.assertEqual(sample.metadata.get("qc_offset_source"), "local")

    def test_ntp_reply_modem_qc_demoted_stratum_and_dispersion_zero_bias(self) -> None:
        now = 1766061300.0
        req = build_client_query(tx_unix=now - 0.05)
        ref = NtpReferenceState(
            state=STATE_LIVE_MODEM_QC,
            stratum=MODEM_QC_STRATUM,
            ref_id="LTE",
            offset_s=0.0,
            ref_epoch=now,
        )
        built = build_ntp_reply(req, ref, recv_unix=now, tx_unix=now + 0.001)
        self.assertIsNotNone(built)
        assert built is not None
        reply_bytes, is_standby = built
        self.assertFalse(is_standby)
        dec = decode_ntp_packet(reply_bytes)
        assert dec is not None
        self.assertEqual(dec["li"], NTP_LI_NONE)
        self.assertEqual(dec["stratum"], MODEM_QC_STRATUM)
        self.assertGreaterEqual(dec["stratum"], 10)
        self.assertEqual(dec["ref_id_ascii"], "LTE")
        dispersion_s = dec["root_dispersion"] / 65536.0
        self.assertGreaterEqual(dispersion_s, MODEM_QC_ROOT_DISPERSION_S)
        self.assertGreaterEqual(dispersion_s, 2.0)
        # Zero 18-second bias
        self.assertAlmostEqual(dec["recv_unix"], now, places=4)
        self.assertAlmostEqual(dec["tx_unix"], now + 0.001, places=4)

    def test_slew_mode_ntp_server_does_not_double_apply_slewed_offset(self) -> None:
        # Simulate CLOCK_REALTIME initially 500 ms behind UTC, slewing gradually at 500 ppm
        clock_now = [1766061300.0]
        true_utc = [1766061300.5]
        mono_now = [1000.0]
        caps_ok = {
            "can_discipline": True,
            "clock_adjtime": {"supported": True},
            "adjtimex": {"supported": True},
        }
        libc_ok = _FakeLibc(rc=0)
        discipliner = ClockDiscipliner(
            apply_enabled=True,
            capabilities=caps_ok,
            libc=libc_ok,
            monotonic_fn=lambda: mono_now[0],
        )
        server = LanNtpServer(
            bind_addr="127.0.0.1",
            port=0,
            clock_fn=lambda: clock_now[0],
            monotonic_fn=lambda: mono_now[0],
            max_gnss_age_s=2000.0,
        )
        self.assertTrue(server.start())
        assert server.bound_port is not None

        def _query_tx_unix(sock: socket.socket) -> float:
            req = build_client_query(tx_unix=true_utc[0] - 0.05)
            sock.sendto(req, ("127.0.0.1", server.bound_port))
            raw, _ = sock.recvfrom(512)
            rep = decode_ntp_packet(raw)
            assert rep is not None
            return float(rep["tx_unix"])

        def _advance_time(elapsed_s: float) -> None:
            mono_now[0] += elapsed_s
            true_utc[0] += elapsed_s
            absorbed_us = libc_ok.advance_slew(elapsed_s)
            clock_now[0] += elapsed_s + (absorbed_us / 1_000_000.0)

        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(2.0)
            try:
                # 1. Immediate post-slew reply (t+0s): 0 us absorbed so full +0.5s still served
                gnss_sample = TimeSample(
                    source="gnss_status",
                    state=STATE_LIVE_GNSS,
                    stratum=1,
                    ref_id="GNSS",
                    ref_epoch=true_utc[0],
                    local_ts=clock_now[0],
                    offset_s=0.5,
                    utc_time="2026-12-18T12:35:00.500000Z",
                )
                fusion_res = {
                    "state": STATE_LIVE_GNSS,
                    "stratum": 1,
                    "ref_id": "GNSS",
                    "offset_s": 0.5,
                    "sample": gnss_sample,
                }
                disc_st = discipliner.apply(gnss_sample)
                self.assertEqual(disc_st["mode"], "slew")
                self.assertEqual(disc_st["last_slew_us"], 500_000)
                self.assertEqual(disc_st["sample_slew_us"], 500_000)
                self.assertEqual(disc_st["absorbed_slew_us"], 0)
                self.assertEqual(disc_st["remaining_slew_us"], 500_000)
                server.update_reference(fusion_res, discipline_status=disc_st)
                self.assertAlmostEqual(_query_tx_unix(sock), true_utc[0], places=4)

                # 2. Midpoint reply (t+500s, duplicate_sample_noop): +250 ms absorbed, +250 ms left
                _advance_time(500.0)
                disc_mid = discipliner.apply(gnss_sample)
                self.assertEqual(disc_mid["last_action"], "duplicate_sample_noop")
                self.assertEqual(disc_mid["last_slew_us"], 0)
                self.assertEqual(disc_mid["sample_slew_us"], 500_000)
                self.assertEqual(disc_mid["absorbed_slew_us"], 250_000)
                self.assertEqual(disc_mid["remaining_slew_us"], 250_000)
                server.update_reference(fusion_res, discipline_status=disc_mid)
                self.assertAlmostEqual(_query_tx_unix(sock), true_utc[0], places=4)

                # 3. Post-convergence reply (t+1000s, duplicate_sample_noop): +500 ms absorbed
                # Must serve true_utc without double-applying the +500 ms offset
                _advance_time(500.0)
                disc_done = discipliner.apply(gnss_sample)
                self.assertEqual(disc_done["last_action"], "duplicate_sample_noop")
                self.assertEqual(disc_done["absorbed_slew_us"], 500_000)
                self.assertEqual(disc_done["remaining_slew_us"], 0)
                server.update_reference(fusion_res, discipline_status=disc_done)
                self.assertAlmostEqual(_query_tx_unix(sock), true_utc[0], places=4)

                # 4. Fresh mid-slew GNSS fix: start a new +0.5s slew, advance 200s (+100 ms absorbed),
                # then receive a fresh GNSS fix measuring +0.4s remaining offset
                clock_now[0] = 1766063000.0
                true_utc[0] = 1766063000.5
                gnss_s1 = TimeSample(
                    source="gnss_status",
                    state=STATE_LIVE_GNSS,
                    stratum=1,
                    ref_id="GNSS",
                    ref_epoch=true_utc[0],
                    local_ts=clock_now[0],
                    offset_s=0.5,
                    utc_time="2026-12-18T13:03:20.500000Z",
                )
                disc_s1 = discipliner.apply(gnss_s1)
                server.update_reference(
                    {
                        "state": STATE_LIVE_GNSS,
                        "stratum": 1,
                        "ref_id": "GNSS",
                        "offset_s": 0.5,
                        "sample": gnss_s1,
                    },
                    discipline_status=disc_s1,
                )
                _advance_time(200.0)  # CLOCK_REALTIME absorbed +0.1s; now 0.4s behind UTC
                gnss_s2 = TimeSample(
                    source="gnss_status",
                    state=STATE_LIVE_GNSS,
                    stratum=1,
                    ref_id="GNSS",
                    ref_epoch=true_utc[0],
                    local_ts=clock_now[0],
                    offset_s=0.4,
                    utc_time="2026-12-18T13:06:40.500000Z",
                )
                fusion_s2 = {
                    "state": STATE_LIVE_GNSS,
                    "stratum": 1,
                    "ref_id": "GNSS",
                    "offset_s": 0.4,
                    "sample": gnss_s2,
                }
                disc_s2 = discipliner.apply(gnss_s2)
                self.assertEqual(disc_s2["last_slew_us"], 400_000)
                self.assertEqual(disc_s2["absorbed_slew_us"], 0)
                self.assertEqual(disc_s2["remaining_slew_us"], 400_000)
                server.update_reference(fusion_s2, discipline_status=disc_s2)
                self.assertAlmostEqual(_query_tx_unix(sock), true_utc[0], places=4)

                _advance_time(800.0)  # +0.4s slew completes
                disc_s2_done = discipliner.apply(gnss_s2)
                self.assertEqual(disc_s2_done["absorbed_slew_us"], 400_000)
                self.assertEqual(disc_s2_done["remaining_slew_us"], 0)
                server.update_reference(fusion_s2, discipline_status=disc_s2_done)
                self.assertAlmostEqual(_query_tx_unix(sock), true_utc[0], places=4)

                # 5. Clamped +1.2s GNSS offset -> +500 ms slew, +0.7s residual after convergence
                clock_now[0] = 1766065000.0
                true_utc[0] = 1766065001.2
                gnss_large = TimeSample(
                    source="gnss_status",
                    state=STATE_LIVE_GNSS,
                    stratum=1,
                    ref_id="GNSS",
                    ref_epoch=true_utc[0],
                    local_ts=clock_now[0],
                    offset_s=1.2,
                    utc_time="2026-12-18T13:36:41.200000Z",
                )
                fusion_large = {
                    "state": STATE_LIVE_GNSS,
                    "stratum": 1,
                    "ref_id": "GNSS",
                    "offset_s": 1.2,
                    "sample": gnss_large,
                }
                disc_l0 = discipliner.apply(gnss_large)
                self.assertEqual(disc_l0["last_slew_us"], 500_000)
                self.assertEqual(disc_l0["absorbed_slew_us"], 0)
                server.update_reference(fusion_large, discipline_status=disc_l0)
                self.assertAlmostEqual(_query_tx_unix(sock), true_utc[0], places=4)

                _advance_time(500.0)  # +0.25s absorbed, +0.95s residual
                disc_lmid = discipliner.apply(gnss_large)
                self.assertEqual(disc_lmid["absorbed_slew_us"], 250_000)
                self.assertEqual(disc_lmid["remaining_slew_us"], 250_000)
                server.update_reference(fusion_large, discipline_status=disc_lmid)
                self.assertAlmostEqual(_query_tx_unix(sock), true_utc[0], places=4)

                _advance_time(500.0)  # +0.50s absorbed, +0.70s residual
                disc_ldone = discipliner.apply(gnss_large)
                self.assertEqual(disc_ldone["absorbed_slew_us"], 500_000)
                self.assertEqual(disc_ldone["remaining_slew_us"], 0)
                server.update_reference(fusion_large, discipline_status=disc_ldone)
                self.assertAlmostEqual(_query_tx_unix(sock), true_utc[0], places=4)

                # 6. External clock step clamping: remaining offset exceeding commanded or
                # flipping sign must never invert or over-subtract absorbed_slew_us
                libc_ok.remaining_offset_us = 800_000
                disc_over = discipliner.apply(gnss_large)
                self.assertEqual(disc_over["remaining_slew_us"], 500_000)
                self.assertEqual(disc_over["absorbed_slew_us"], 0)

                libc_ok.remaining_offset_us = -150_000
                disc_flip = discipliner.apply(gnss_large)
                self.assertEqual(disc_flip["remaining_slew_us"], 0)
                self.assertEqual(disc_flip["absorbed_slew_us"], 500_000)

                # 7. Missing absorbed_slew_us in discipline_status leaves effective_offset unchanged
                server.update_reference(
                    fusion_large,
                    discipline_status={"mode": "slew", "sample_slew_us": 500_000},
                )
                self.assertAlmostEqual(
                    _query_tx_unix(sock),
                    clock_now[0] + 1.2,
                    places=4,
                )

                # 8. ADJ_OFFSET_SS_READ fallback (EINVAL / ENOSYS): does not latch eperm_latched
                # and estimates absorbed slew via monotonic elapsed time at 500 ppm
                for idx, read_err in enumerate((errno.EINVAL, errno.ENOSYS)):
                    fb_mono = [mono_now[0] + 100.0]
                    fb_clock = [1766070000.0 + idx * 2000.0]
                    fb_utc = [fb_clock[0] + 0.5]
                    libc_fb = _FakeLibc(rc=0, ss_read_rc=-1, ss_read_err=read_err)
                    disc_fb = ClockDiscipliner(
                        apply_enabled=True,
                        capabilities=caps_ok,
                        libc=libc_fb,
                        monotonic_fn=lambda: fb_mono[0],
                    )
                    fb_sample = TimeSample(
                        source="gnss_status",
                        state=STATE_LIVE_GNSS,
                        stratum=1,
                        ref_id="GNSS",
                        ref_epoch=fb_utc[0],
                        local_ts=fb_clock[0],
                        offset_s=0.5,
                        utc_time="2026-12-18T15:00:00.500000Z",
                    )
                    fb_fusion = {
                        "state": STATE_LIVE_GNSS,
                        "stratum": 1,
                        "ref_id": "GNSS",
                        "offset_s": 0.5,
                        "sample": fb_sample,
                    }
                    st_fb0 = disc_fb.apply(fb_sample)
                    self.assertFalse(st_fb0["eperm_latched"])
                    self.assertEqual(st_fb0["mode"], "slew")
                    self.assertEqual(st_fb0["absorbed_slew_us"], 0)
                    self.assertEqual(st_fb0["remaining_slew_us"], 500_000)

                    # Advance 500s -> 250,000 us absorbed via 500 ppm monotonic fallback
                    fb_mono[0] += 500.0
                    mono_now[0] = fb_mono[0]
                    clock_now[0] = fb_clock[0] + 500.25
                    true_utc[0] = fb_utc[0] + 500.0
                    st_fb_mid = disc_fb.apply(fb_sample)
                    self.assertFalse(st_fb_mid["eperm_latched"])
                    self.assertEqual(st_fb_mid["mode"], "slew")
                    self.assertEqual(st_fb_mid["absorbed_slew_us"], 250_000)
                    self.assertEqual(st_fb_mid["remaining_slew_us"], 250_000)
                    server.update_reference(fb_fusion, discipline_status=st_fb_mid)
                    self.assertAlmostEqual(_query_tx_unix(sock), true_utc[0], places=4)

                    # Advance past convergence (1200s total) -> clamped to 500,000 us absorbed
                    fb_mono[0] += 700.0
                    mono_now[0] = fb_mono[0]
                    clock_now[0] = fb_clock[0] + 1200.5
                    true_utc[0] = fb_utc[0] + 1200.0
                    st_fb_done = disc_fb.apply(fb_sample)
                    self.assertFalse(st_fb_done["eperm_latched"])
                    self.assertEqual(st_fb_done["absorbed_slew_us"], 500_000)
                    self.assertEqual(st_fb_done["remaining_slew_us"], 0)
                    server.update_reference(fb_fusion, discipline_status=st_fb_done)
                    self.assertAlmostEqual(_query_tx_unix(sock), true_utc[0], places=4)
            finally:
                sock.close()
        finally:
            server.stop()

    def test_ntp_holdover_ttl_gnss_and_lte_expiry_and_dispersion(self) -> None:
        clock_now = [1766061300.0]
        mono_now = [5000.0]
        server = LanNtpServer(
            bind_addr="127.0.0.1",
            port=0,
            clock_fn=lambda: clock_now[0],
            monotonic_fn=lambda: mono_now[0],
            max_gnss_age_s=30.0,
            max_decode_state_age_s=120.0,
        )
        self.assertTrue(server.start())
        assert server.bound_port is not None

        def _query(sock: socket.socket) -> dict[str, Any]:
            req = build_client_query(tx_unix=clock_now[0] - 0.05)
            sock.sendto(req, ("127.0.0.1", server.bound_port))
            raw, _ = sock.recvfrom(512)
            dec = decode_ntp_packet(raw)
            assert dec is not None
            return dec

        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(2.0)
            try:
                # 1. Live GNSS with sample.age_s=10.0 -> 20s remaining before 30s TTL
                gnss_sample = TimeSample(
                    source="gnss_status",
                    state=STATE_LIVE_GNSS,
                    stratum=1,
                    ref_id="GNSS",
                    ref_epoch=clock_now[0] + 0.25,
                    local_ts=clock_now[0],
                    offset_s=0.25,
                    utc_time="2026-12-18T12:35:00.250000Z",
                    age_s=10.0,
                )
                server.update_reference(
                    {
                        "state": STATE_LIVE_GNSS,
                        "stratum": 1,
                        "ref_id": "GNSS",
                        "offset_s": 0.25,
                        "sample": gnss_sample,
                    }
                )
                rep_fresh = _query(sock)
                self.assertEqual(rep_fresh["li"], NTP_LI_NONE)
                self.assertEqual(rep_fresh["stratum"], 1)
                self.assertEqual(rep_fresh["ref_id_ascii"], "GNSS")

                # Still live at total age 25s (10s initial + 15s elapsed), with larger dispersion
                clock_now[0] += 15.0
                mono_now[0] += 15.0
                rep_holdover = _query(sock)
                self.assertEqual(rep_holdover["li"], NTP_LI_NONE)
                self.assertEqual(rep_holdover["stratum"], 1)
                self.assertGreater(rep_holdover["root_dispersion"], rep_fresh["root_dispersion"])

                # Past 30s TTL (total age 31s) -> STANDBY (LI=3, stratum=16, ref_id=INIT)
                clock_now[0] += 6.0
                mono_now[0] += 6.0
                rep_expired = _query(sock)
                self.assertEqual(rep_expired["li"], NTP_LI_UNSYNC)
                self.assertEqual(rep_expired["stratum"], NTP_STRATUM_UNSYNC)
                self.assertEqual(rep_expired["ref_id_ascii"], "INIT")

                # 2. Live LTE modem qc_offset with 120s TTL
                clock_now[0] = 1766065000.0
                mono_now[0] = 8700.0
                lte_sample = TimeSample(
                    source="modem_qc_offset",
                    state=STATE_LIVE_MODEM_QC,
                    stratum=MODEM_QC_STRATUM,
                    ref_id="LTE",
                    ref_epoch=clock_now[0] - 0.1,
                    local_ts=clock_now[0],
                    offset_s=-0.1,
                    utc_time="2026-12-18T13:36:39.900000Z",
                    age_s=0.0,
                )
                server.update_reference(
                    {
                        "state": STATE_LIVE_MODEM_QC,
                        "stratum": MODEM_QC_STRATUM,
                        "ref_id": "LTE",
                        "offset_s": -0.1,
                        "sample": lte_sample,
                    }
                )
                rep_lte_fresh = _query(sock)
                self.assertEqual(rep_lte_fresh["li"], NTP_LI_NONE)
                self.assertEqual(rep_lte_fresh["stratum"], MODEM_QC_STRATUM)
                self.assertEqual(rep_lte_fresh["ref_id_ascii"], "LTE")

                # At age 60s -> still live with higher dispersion
                clock_now[0] += 60.0
                mono_now[0] += 60.0
                rep_lte_mid = _query(sock)
                self.assertEqual(rep_lte_mid["li"], NTP_LI_NONE)
                self.assertEqual(rep_lte_mid["stratum"], MODEM_QC_STRATUM)
                self.assertGreater(
                    rep_lte_mid["root_dispersion"], rep_lte_fresh["root_dispersion"]
                )

                # At age 121s -> expired to STANDBY
                clock_now[0] += 61.0
                mono_now[0] += 61.0
                rep_lte_expired = _query(sock)
                self.assertEqual(rep_lte_expired["li"], NTP_LI_UNSYNC)
                self.assertEqual(rep_lte_expired["stratum"], NTP_STRATUM_UNSYNC)
                self.assertEqual(rep_lte_expired["ref_id_ascii"], "INIT")
            finally:
                sock.close()
        finally:
            server.stop()

        # 3. Direct build_ntp_reply edge cases: backward clock step & backward-compatible defaults
        now = 1766069000.0
        req = build_client_query(tx_unix=now - 0.05)

        # Backward wall-clock step: recv_unix < updated_unix must demote to STANDBY
        ref_backstep = NtpReferenceState(
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            offset_s=0.1,
            ref_epoch=now,
            updated_unix=now + 0.5,
            max_age_s=30.0,
        )
        built_back = build_ntp_reply(req, ref_backstep, recv_unix=now, tx_unix=now + 0.001)
        assert built_back is not None
        reply_back, is_standby_back = built_back
        self.assertTrue(is_standby_back)
        dec_back = decode_ntp_packet(reply_back)
        assert dec_back is not None
        self.assertEqual(dec_back["li"], NTP_LI_UNSYNC)
        self.assertEqual(dec_back["stratum"], NTP_STRATUM_UNSYNC)
        self.assertEqual(dec_back["ref_id_ascii"], "INIT")

        # Direct caller setting max_age_s without updated_unix cannot prove freshness -> STANDBY
        ref_no_ts_with_ttl = NtpReferenceState(
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            offset_s=0.1,
            ref_epoch=now,
            updated_unix=None,
            max_age_s=30.0,
        )
        built_missing_ts = build_ntp_reply(req, ref_no_ts_with_ttl, recv_unix=now)
        assert built_missing_ts is not None
        reply_missing, is_standby_missing = built_missing_ts
        self.assertTrue(is_standby_missing)
        dec_missing = decode_ntp_packet(reply_missing)
        assert dec_missing is not None
        self.assertEqual(dec_missing["li"], NTP_LI_UNSYNC)
        self.assertEqual(dec_missing["stratum"], NTP_STRATUM_UNSYNC)

    def test_ntp_monotonic_age_and_clock_step_rejection(self) -> None:
        base_unix = 1766069500.0
        base_mono = 1000.0
        req = build_client_query(tx_unix=base_unix - 0.05)

        def _assert_standby(reply_bytes: bytes, is_standby: bool) -> None:
            self.assertTrue(is_standby)
            dec = decode_ntp_packet(reply_bytes)
            assert dec is not None
            self.assertEqual(dec["li"], NTP_LI_UNSYNC)
            self.assertEqual(dec["stratum"], NTP_STRATUM_UNSYNC)
            self.assertEqual(dec["ref_id_ascii"], "INIT")

        ref_live = NtpReferenceState(
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            offset_s=0.25,
            ref_epoch=base_unix + 0.25,
            updated_unix=base_unix,
            updated_mono=base_mono,
            max_age_s=30.0,
        )

        # 1. Unit checks on build_ntp_reply: backward -3600s step with +120s elapsed -> STANDBY
        built_step_back = build_ntp_reply(
            req,
            ref_live,
            recv_unix=base_unix - 3600.0 + 120.0,
            tx_unix=base_unix - 3600.0 + 120.001,
            recv_mono=base_mono + 120.0,
        )
        assert built_step_back is not None
        _assert_standby(*built_step_back)

        # Forward wall-clock step within TTL (+5s wall vs +1s mono, delta=4s > MAX_CLOCK_STEP_S)
        built_step_fwd = build_ntp_reply(
            req,
            ref_live,
            recv_unix=base_unix + 5.0,
            tx_unix=base_unix + 5.001,
            recv_mono=base_mono + 1.0,
        )
        assert built_step_fwd is not None
        _assert_standby(*built_step_fwd)

        # Inverted tx_unix < recv_unix (mid-reply clock step) -> STANDBY
        built_inverted = build_ntp_reply(
            req,
            ref_live,
            recv_unix=base_unix + 2.0,
            tx_unix=base_unix + 1.9,
            recv_mono=base_mono + 2.0,
        )
        assert built_inverted is not None
        _assert_standby(*built_inverted)

        # Monotonic TTL expiration (mono_age_s=31s > 30s) even if wall clock stayed within TTL
        built_mono_ttl = build_ntp_reply(
            req,
            ref_live,
            recv_unix=base_unix + 10.0,
            tx_unix=base_unix + 10.001,
            recv_mono=base_mono + 31.0,
        )
        assert built_mono_ttl is not None
        _assert_standby(*built_mono_ttl)

        # Negative mono_age_s -> STANDBY
        built_neg_mono = build_ntp_reply(
            req,
            ref_live,
            recv_unix=base_unix + 1.0,
            tx_unix=base_unix + 1.001,
            recv_mono=base_mono - 0.1,
        )
        assert built_neg_mono is not None
        _assert_standby(*built_neg_mono)

        # Non-finite recv_mono or updated_mono -> STANDBY
        for bad_mono in (float("nan"), float("inf"), float("-inf")):
            built_bad_recv = build_ntp_reply(
                req,
                ref_live,
                recv_unix=base_unix + 1.0,
                tx_unix=base_unix + 1.001,
                recv_mono=bad_mono,
            )
            assert built_bad_recv is not None
            _assert_standby(*built_bad_recv)

            ref_bad_mono = NtpReferenceState(
                state=STATE_LIVE_GNSS,
                stratum=1,
                ref_id="GNSS",
                offset_s=0.25,
                ref_epoch=base_unix + 0.25,
                updated_unix=base_unix,
                updated_mono=bad_mono,
                max_age_s=30.0,
            )
            built_bad_updated = build_ntp_reply(
                req,
                ref_bad_mono,
                recv_unix=base_unix + 1.0,
                tx_unix=base_unix + 1.001,
                recv_mono=base_mono + 1.0,
            )
            assert built_bad_updated is not None
            _assert_standby(*built_bad_updated)

        # Small kernel slew within MAX_CLOCK_STEP_S stays live and uses mono_age_s for dispersion
        slew_mono_age = 20.0
        slew_raw_age = slew_mono_age + (MAX_CLOCK_STEP_S * 0.2)
        built_slew = build_ntp_reply(
            req,
            ref_live,
            recv_unix=base_unix + slew_raw_age,
            tx_unix=base_unix + slew_raw_age + 0.001,
            recv_mono=base_mono + slew_mono_age,
        )
        assert built_slew is not None
        reply_slew, is_standby_slew = built_slew
        self.assertFalse(is_standby_slew)
        dec_slew = decode_ntp_packet(reply_slew)
        assert dec_slew is not None
        self.assertEqual(dec_slew["stratum"], 1)
        self.assertEqual(
            dec_slew["root_dispersion"],
            seconds_to_ntp_short(0.015 + slew_mono_age * NTP_HOLDOVER_DRIFT_RATE),
        )

        # Early-boot negative updated_mono (mono_ts < sample_age_s) stays live while mono_age_s >= 0
        ref_early_boot = NtpReferenceState(
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            offset_s=0.1,
            ref_epoch=base_unix + 0.1,
            updated_unix=base_unix - 10.0,
            updated_mono=-8.0,
            max_age_s=30.0,
        )
        built_boot = build_ntp_reply(
            req,
            ref_early_boot,
            recv_unix=base_unix + 2.0,
            tx_unix=base_unix + 2.001,
            recv_mono=4.0,
        )
        assert built_boot is not None
        reply_boot, is_standby_boot = built_boot
        self.assertFalse(is_standby_boot)
        dec_boot = decode_ntp_packet(reply_boot)
        assert dec_boot is not None
        self.assertEqual(dec_boot["stratum"], 1)
        self.assertEqual(
            dec_boot["root_dispersion"],
            seconds_to_ntp_short(0.015 + 12.0 * NTP_HOLDOVER_DRIFT_RATE),
        )

        # 2. Live UDP LanNtpServer tests for clock steps, non-finite monotonic, and recovery
        clock_now = [base_unix]
        mono_now: list[float] = [2.0]  # Early-boot monotonic clock
        server = LanNtpServer(
            bind_addr="127.0.0.1",
            port=0,
            clock_fn=lambda: clock_now[0],
            monotonic_fn=lambda: mono_now[0],
            max_gnss_age_s=30.0,
            max_decode_state_age_s=120.0,
        )
        self.assertTrue(server.start())
        assert server.bound_port is not None

        def _query(sock: socket.socket) -> dict[str, Any]:
            pkt = build_client_query(tx_unix=clock_now[0] - 0.05)
            sock.sendto(pkt, ("127.0.0.1", server.bound_port))
            raw, _ = sock.recvfrom(512)
            dec = decode_ntp_packet(raw)
            assert dec is not None
            return dec

        def _push_gnss(offset_s: float = 0.25, age_s: float = 0.0) -> None:
            sample_ts = clock_now[0] - age_s
            sample = TimeSample(
                source="gnss_status",
                state=STATE_LIVE_GNSS,
                stratum=1,
                ref_id="GNSS",
                ref_epoch=sample_ts + offset_s,
                local_ts=sample_ts,
                offset_s=offset_s,
                utc_time="2026-12-18T14:51:40.250000Z",
                age_s=age_s,
            )
            server.update_reference(
                {
                    "state": STATE_LIVE_GNSS,
                    "stratum": 1,
                    "ref_id": "GNSS",
                    "offset_s": offset_s,
                    "sample": sample,
                }
            )

        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(2.0)
            try:
                # Early-boot sample (mono_ts=2.0, age_s=10.0 -> updated_mono=-8.0) is live
                _push_gnss(offset_s=0.25, age_s=10.0)
                rep_boot = _query(sock)
                self.assertEqual(rep_boot["li"], NTP_LI_NONE)
                self.assertEqual(rep_boot["stratum"], 1)
                self.assertEqual(rep_boot["ref_id_ascii"], "GNSS")

                # Backward -3600s wall-clock step with +120s monotonic elapsed -> STANDBY
                mono_now[0] = 5000.0
                _push_gnss(offset_s=0.25, age_s=0.0)
                rep_ok = _query(sock)
                self.assertEqual(rep_ok["stratum"], 1)

                clock_now[0] = base_unix - 3600.0 + 120.0
                mono_now[0] += 120.0
                rep_back_3600 = _query(sock)
                self.assertEqual(rep_back_3600["li"], NTP_LI_UNSYNC)
                self.assertEqual(rep_back_3600["stratum"], NTP_STRATUM_UNSYNC)
                self.assertEqual(rep_back_3600["ref_id_ascii"], "INIT")

                # Recovery on fresh GNSS update after -3600s step -> live again with new anchor
                _push_gnss(offset_s=3600.25, age_s=0.0)
                rep_recovered = _query(sock)
                self.assertEqual(rep_recovered["li"], NTP_LI_NONE)
                self.assertEqual(rep_recovered["stratum"], 1)
                self.assertEqual(rep_recovered["ref_id_ascii"], "GNSS")
                self.assertAlmostEqual(
                    rep_recovered["tx_unix"], clock_now[0] + 3600.25, places=4
                )

                # Backward -600s wall-clock step within TTL (+5s mono) -> STANDBY
                clock_now[0] -= 600.0
                mono_now[0] += 5.0
                rep_back_600 = _query(sock)
                self.assertEqual(rep_back_600["li"], NTP_LI_UNSYNC)
                self.assertEqual(rep_back_600["stratum"], NTP_STRATUM_UNSYNC)
                self.assertEqual(rep_back_600["ref_id_ascii"], "INIT")

                # Recovery then forward +5s wall-clock step within TTL (+1s mono) -> STANDBY
                _push_gnss(offset_s=0.1, age_s=0.0)
                self.assertEqual(_query(sock)["stratum"], 1)
                clock_now[0] += 5.0
                mono_now[0] += 1.0
                rep_fwd_step = _query(sock)
                self.assertEqual(rep_fwd_step["li"], NTP_LI_UNSYNC)
                self.assertEqual(rep_fwd_step["stratum"], NTP_STRATUM_UNSYNC)
                self.assertEqual(rep_fwd_step["ref_id_ascii"], "INIT")

                # Monotonic TTL expiration (mono +31s) -> STANDBY
                _push_gnss(offset_s=0.1, age_s=0.0)
                self.assertEqual(_query(sock)["stratum"], 1)
                clock_now[0] += 31.0
                mono_now[0] += 31.0
                rep_ttl = _query(sock)
                self.assertEqual(rep_ttl["li"], NTP_LI_UNSYNC)
                self.assertEqual(rep_ttl["stratum"], NTP_STRATUM_UNSYNC)

                # Non-finite monotonic in update_reference() demotes to STANDBY
                saved_mono = mono_now[0]
                for bad_mono in (float("nan"), float("inf"), float("-inf")):
                    mono_now[0] = bad_mono
                    _push_gnss(offset_s=0.1, age_s=0.0)
                    mono_now[0] = saved_mono
                    rep_bad_upd = _query(sock)
                    self.assertEqual(rep_bad_upd["li"], NTP_LI_UNSYNC)
                    self.assertEqual(rep_bad_upd["stratum"], NTP_STRATUM_UNSYNC)
                    self.assertTrue(server.status()["running"])

                # Non-finite monotonic during _serve_loop() demotes to STANDBY without crashing
                _push_gnss(offset_s=0.1, age_s=0.0)
                self.assertEqual(_query(sock)["stratum"], 1)
                mono_now[0] = float("nan")
                rep_bad_serve = _query(sock)
                self.assertEqual(rep_bad_serve["li"], NTP_LI_UNSYNC)
                self.assertEqual(rep_bad_serve["stratum"], NTP_STRATUM_UNSYNC)
                self.assertTrue(server.status()["running"])

                # Recovers cleanly once monotonic clock is finite again
                mono_now[0] = saved_mono + 1.0
                clock_now[0] += 1.0
                rep_back_ok = _query(sock)
                self.assertEqual(rep_back_ok["li"], NTP_LI_NONE)
                self.assertEqual(rep_back_ok["stratum"], 1)
            finally:
                sock.close()
        finally:
            server.stop()

    def test_ntp_non_finite_guards_and_udp_thread_resilience(self) -> None:
        # Codec finite guards
        for bad in (float("nan"), float("inf"), float("-inf"), 0.0, -10.0):
            self.assertEqual(unix_to_ntp_ts(bad), (0, 0))
        for bad in (float("nan"), float("inf"), float("-inf"), -1.0):
            self.assertEqual(seconds_to_ntp_short(bad), 0)

        now = 1766070000.0
        req = build_client_query(tx_unix=now - 0.05)

        # build_ntp_reply rejects non-finite offsets and non-positive adjusted timestamps
        for bad_offset in (float("nan"), float("inf"), float("-inf"), -1e12):
            ref = NtpReferenceState(
                state=STATE_LIVE_GNSS,
                stratum=1,
                ref_id="GNSS",
                offset_s=bad_offset,
                ref_epoch=now,
            )
            built = build_ntp_reply(req, ref, recv_unix=now, tx_unix=now + 0.001)
            assert built is not None
            reply_bytes, is_standby = built
            self.assertTrue(is_standby)
            dec = decode_ntp_packet(reply_bytes)
            assert dec is not None
            self.assertEqual(dec["li"], NTP_LI_UNSYNC)
            self.assertEqual(dec["stratum"], NTP_STRATUM_UNSYNC)
            self.assertEqual(dec["ref_id_ascii"], "INIT")

        # Live UDP responder survives non-finite updates, direct non-finite states, and exceptions
        clock_state: dict[str, Any] = {"now": now, "fail_once": False}

        def _clock_fn() -> float:
            if clock_state["fail_once"]:
                clock_state["fail_once"] = False
                raise RuntimeError("injected clock failure")
            return float(clock_state["now"])

        server = LanNtpServer(bind_addr="127.0.0.1", port=0, clock_fn=_clock_fn)
        self.assertTrue(server.start())
        assert server.bound_port is not None

        def _query(sock: socket.socket) -> dict[str, Any]:
            sock.sendto(req, ("127.0.0.1", server.bound_port))
            raw, _ = sock.recvfrom(512)
            dec = decode_ntp_packet(raw)
            assert dec is not None
            return dec

        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(2.0)
            try:
                # Non-finite offset_s, absorbed_slew_us, and ref_epoch via update_reference
                for bad_val in (float("nan"), float("inf"), float("-inf")):
                    server.update_reference(
                        {
                            "state": STATE_LIVE_GNSS,
                            "stratum": 1,
                            "ref_id": "GNSS",
                            "offset_s": bad_val,
                            "sample": TimeSample(
                                source="gnss_nmea",
                                state=STATE_LIVE_GNSS,
                                stratum=1,
                                ref_id="GNSS",
                                ref_epoch=now,
                                local_ts=now,
                                offset_s=0.0,
                                utc_time="2026-12-18T15:00:00Z",
                            ),
                        }
                    )
                    rep = _query(sock)
                    self.assertEqual(rep["li"], NTP_LI_UNSYNC)
                    self.assertEqual(rep["stratum"], NTP_STRATUM_UNSYNC)
                    self.assertEqual(rep["ref_id_ascii"], "INIT")
                    self.assertTrue(server.status()["running"])

                # Non-finite absorbed_slew_us and ref_epoch also demote to STANDBY
                server.update_reference(
                    {
                        "state": STATE_LIVE_GNSS,
                        "stratum": 1,
                        "ref_id": "GNSS",
                        "offset_s": 0.2,
                        "sample": TimeSample(
                            source="gnss_nmea",
                            state=STATE_LIVE_GNSS,
                            stratum=1,
                            ref_id="GNSS",
                            ref_epoch=now,
                            local_ts=now,
                            offset_s=0.2,
                            utc_time="2026-12-18T15:00:00Z",
                        ),
                    },
                    discipline_status={"mode": "slew", "absorbed_slew_us": float("nan")},
                )
                rep_slew_nan = _query(sock)
                self.assertEqual(rep_slew_nan["li"], NTP_LI_UNSYNC)
                self.assertEqual(rep_slew_nan["stratum"], NTP_STRATUM_UNSYNC)

                server.update_reference(
                    {
                        "state": STATE_LIVE_GNSS,
                        "stratum": 1,
                        "ref_id": "GNSS",
                        "offset_s": 0.2,
                        "sample": TimeSample(
                            source="gnss_nmea",
                            state=STATE_LIVE_GNSS,
                            stratum=1,
                            ref_id="GNSS",
                            ref_epoch=float("inf"),
                            local_ts=now,
                            offset_s=0.2,
                            utc_time="2026-12-18T15:00:00Z",
                        ),
                    }
                )
                rep_epoch_inf = _query(sock)
                self.assertEqual(rep_epoch_inf["li"], NTP_LI_UNSYNC)
                self.assertEqual(rep_epoch_inf["stratum"], NTP_STRATUM_UNSYNC)

                # Direct injection of non-finite state into _ref_state still returns STANDBY
                for bad_val in (float("nan"), float("inf"), float("-inf")):
                    with server._lock:
                        server._ref_state = NtpReferenceState(
                            state=STATE_LIVE_GNSS,
                            stratum=1,
                            ref_id="GNSS",
                            offset_s=bad_val,
                            ref_epoch=now,
                        )
                    rep_direct = _query(sock)
                    self.assertEqual(rep_direct["li"], NTP_LI_UNSYNC)
                    self.assertEqual(rep_direct["stratum"], NTP_STRATUM_UNSYNC)
                    self.assertTrue(server.status()["running"])

                # Unexpected exception in _serve_loop records last_error and keeps serving
                clock_state["fail_once"] = True
                sock.sendto(req, ("127.0.0.1", server.bound_port))
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if server.status().get("last_error") == "injected clock failure":
                        break
                    time.sleep(0.02)
                self.assertEqual(server.status()["last_error"], "injected clock failure")
                self.assertTrue(server.status()["running"])

                # Server still handles a subsequent valid live reference cleanly
                server.update_reference(
                    {
                        "state": STATE_LIVE_GNSS,
                        "stratum": 1,
                        "ref_id": "GNSS",
                        "offset_s": 0.5,
                        "sample": TimeSample(
                            source="gnss_nmea",
                            state=STATE_LIVE_GNSS,
                            stratum=1,
                            ref_id="GNSS",
                            ref_epoch=now + 0.5,
                            local_ts=now,
                            offset_s=0.5,
                            utc_time="2026-12-18T15:00:00.500000Z",
                        ),
                    }
                )
                rep_ok = _query(sock)
                self.assertEqual(rep_ok["li"], NTP_LI_NONE)
                self.assertEqual(rep_ok["stratum"], 1)
                self.assertAlmostEqual(rep_ok["tx_unix"], now + 0.5, places=4)
            finally:
                sock.close()
        finally:
            server.stop()

    def test_ntp_server_status_reports_not_running_when_thread_exits(self) -> None:
        server = LanNtpServer(bind_addr="127.0.0.1", port=0)
        self.assertTrue(server.start())
        try:
            self.assertTrue(server.status()["running"])
            # Force the background thread to exit unexpectedly by closing its socket
            assert server._sock is not None
            server._sock.close()
            assert server._thread is not None
            server._thread.join(timeout=2.0)
            self.assertFalse(server._thread.is_alive())
            self.assertFalse(server.running)
            self.assertFalse(server.status()["running"])

            # Even if self.running were stale True, status() checks thread.is_alive()
            with server._lock:
                server.running = True
            self.assertFalse(server.status()["running"])
        finally:
            server.stop()

    def test_run_chronometer_forwards_holdover_ttls_to_lan_ntp_server(self) -> None:
        captured: dict[str, Any] = {}

        class _RecordingNtpServer(LanNtpServer):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                captured.update(kwargs)
                super().__init__(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            with mock.patch("deck.lab.chronometer.probe.LanNtpServer", _RecordingNtpServer):
                snap = run_chronometer(
                    out_dir=out_dir,
                    gnss_status_path=Path(tmp) / "missing_gnss.json",
                    gnss_jsonl_path=Path(tmp) / "missing_gnss.jsonl",
                    decode_state_path=Path(tmp) / "missing_decode.json",
                    rtc_path=Path(tmp) / "missing_rtc",
                    max_gnss_age_s=12.5,
                    max_decode_state_age_s=45.0,
                    max_iterations=1,
                    ntp_enabled=True,
                    ntp_bind="127.0.0.1",
                    ntp_port=0,
                    env={ENV_OPT_IN: "1"},
                )
            self.assertEqual(captured.get("max_gnss_age_s"), 12.5)
            self.assertEqual(captured.get("max_decode_state_age_s"), 45.0)
            self.assertTrue(snap["ntp"]["enabled"])

    def test_ntp_clock_step_repoll_stays_standby_for_gnss_and_modem_until_fresh_sample(self) -> None:
        """Repeated 2s polls after +10s/-15s GNSS or +60s modem steps stay STANDBY until fresh post-step data."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            gnss_status_path = tmp_path / "gnss_status.json"
            gnss_jsonl_path = tmp_path / "gnss_lab.jsonl"
            decode_state_path = tmp_path / "decode_state.json"
            missing_rtc = tmp_path / "missing_rtc"

            def _write_gnss(ts: float, utc_epoch: float) -> None:
                whole_s = int(utc_epoch)
                frac_us = int(round((utc_epoch - whole_s) * 1_000_000))
                utc_str = f"{utc_iso(whole_s).rstrip('Z')}.{frac_us:06d}Z"
                gnss_status_path.write_text(
                    json.dumps(
                        {
                            "state": STATE_LIVE_USB_NMEA,
                            "fix_valid": True,
                            "ts": ts,
                            "utc_time": utc_str,
                            "sats": 9,
                            "device": "/dev/ttyACM0",
                        }
                    ),
                    encoding="utf-8",
                )

            def _write_modem(qc_ts: float, offset_s: float) -> None:
                decode_state_path.write_text(
                    json.dumps(
                        {
                            "qc_offset": offset_s,
                            "qc_offset_ts": qc_ts,
                            "qc_timescale": "utc",
                            "qc_offset_source": "sib16",
                        }
                    ),
                    encoding="utf-8",
                )

            def _query(sock: socket.socket, port: int, now_s: float) -> dict[str, Any]:
                pkt = build_client_query(tx_unix=now_s - 0.05)
                sock.sendto(pkt, ("127.0.0.1", port))
                raw, _ = sock.recvfrom(512)
                dec = decode_ntp_packet(raw)
                assert dec is not None
                return dec

            # 1. Forward GNSS (+10s) step + 2s repolls + fallback to pre-step modem file + recovery
            clock_now = [1766080000.0]
            mono_now = [1000.0]
            true_utc = [1766080000.2]
            _write_gnss(ts=clock_now[0], utc_epoch=true_utc[0])
            # Also have a pre-step modem_qc file on disk to test fallback rejection
            _write_modem(qc_ts=clock_now[0] - 5.0, offset_s=0.2)

            fusion = ChronometerFusion(
                gnss_status_path=gnss_status_path,
                gnss_jsonl_path=gnss_jsonl_path,
                decode_state_path=decode_state_path,
                rtc_path=missing_rtc,
                max_gnss_age_s=30.0,
                max_decode_state_age_s=120.0,
            )
            server = LanNtpServer(
                bind_addr="127.0.0.1",
                port=0,
                clock_fn=lambda: clock_now[0],
                monotonic_fn=lambda: mono_now[0],
                max_gnss_age_s=30.0,
                max_decode_state_age_s=120.0,
            )
            self.assertTrue(server.start())
            assert server.bound_port is not None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.settimeout(2.0)
                try:
                    # Initial live GNSS lock
                    res0 = fusion.poll(now_ts=clock_now[0], mono_ts=mono_now[0])
                    server.update_reference(res0)
                    rep0 = _query(sock, server.bound_port, clock_now[0])
                    self.assertEqual(rep0["li"], NTP_LI_NONE)
                    self.assertEqual(rep0["stratum"], 1)
                    self.assertAlmostEqual(rep0["tx_unix"], true_utc[0], places=4)

                    # Step CLOCK_REALTIME forward by +10.0s; repoll unchanged file every 2.0s
                    clock_now[0] += 10.0
                    for _ in range(5):
                        clock_now[0] += 2.0
                        mono_now[0] += 2.0
                        true_utc[0] += 2.0
                        res = fusion.poll(now_ts=clock_now[0], mono_ts=mono_now[0])
                        self.assertEqual(res["state"], STATE_LIVE_GNSS)
                        server.update_reference(res)
                        rep = _query(sock, server.bound_port, clock_now[0])
                        self.assertEqual(rep["li"], NTP_LI_UNSYNC)
                        self.assertEqual(rep["stratum"], NTP_STRATUM_UNSYNC)
                        self.assertEqual(rep["ref_id_ascii"], "INIT")

                    # Even when GNSS file disappears and fusion falls back to pre-step modem_qc -> STANDBY
                    gnss_status_path.unlink()
                    clock_now[0] += 2.0
                    mono_now[0] += 2.0
                    true_utc[0] += 2.0
                    res_fb = fusion.poll(now_ts=clock_now[0], mono_ts=mono_now[0])
                    self.assertEqual(res_fb["state"], STATE_LIVE_MODEM_QC)
                    server.update_reference(res_fb)
                    rep_fb = _query(sock, server.bound_port, clock_now[0])
                    self.assertEqual(rep_fb["li"], NTP_LI_UNSYNC)
                    self.assertEqual(rep_fb["stratum"], NTP_STRATUM_UNSYNC)

                    # Fresh post-step GNSS sample arrives -> immediate recovery to Stratum 1
                    _write_gnss(ts=clock_now[0], utc_epoch=true_utc[0])
                    res_rec = fusion.poll(now_ts=clock_now[0], mono_ts=mono_now[0])
                    server.update_reference(res_rec)
                    rep_rec = _query(sock, server.bound_port, clock_now[0])
                    self.assertEqual(rep_rec["li"], NTP_LI_NONE)
                    self.assertEqual(rep_rec["stratum"], 1)
                    self.assertEqual(rep_rec["ref_id_ascii"], "GNSS")
                    self.assertAlmostEqual(rep_rec["tx_unix"], true_utc[0], places=4)

                    # 2. Backward GNSS (-15s) step across 2s repolls (including re-entry into -5s window)
                    # Also place a pre-step modem_qc file 10s before step so it hits future-skew clamp
                    _write_modem(qc_ts=clock_now[0] - 10.0, offset_s=true_utc[0] - clock_now[0])
                    clock_now[0] -= 15.0
                    for _ in range(10):
                        clock_now[0] += 2.0
                        mono_now[0] += 2.0
                        true_utc[0] += 2.0
                        res_back = fusion.poll(now_ts=clock_now[0], mono_ts=mono_now[0])
                        server.update_reference(res_back)
                        rep_back = _query(sock, server.bound_port, clock_now[0])
                        self.assertEqual(rep_back["li"], NTP_LI_UNSYNC)
                        self.assertEqual(rep_back["stratum"], NTP_STRATUM_UNSYNC)
                        self.assertEqual(rep_back["ref_id_ascii"], "INIT")

                    # Recovery on fresh post-step GNSS sample after backward step
                    _write_gnss(ts=clock_now[0], utc_epoch=true_utc[0])
                    res_back_rec = fusion.poll(now_ts=clock_now[0], mono_ts=mono_now[0])
                    server.update_reference(res_back_rec)
                    rep_back_rec = _query(sock, server.bound_port, clock_now[0])
                    self.assertEqual(rep_back_rec["li"], NTP_LI_NONE)
                    self.assertEqual(rep_back_rec["stratum"], 1)
                    self.assertAlmostEqual(rep_back_rec["tx_unix"], true_utc[0], places=4)

                    # 3. Modem qc_offset (+60s) step across 2s repolls + recovery on fresh decode_state
                    gnss_status_path.unlink()
                    clock_now[0] += 2.0
                    mono_now[0] += 2.0
                    true_utc[0] += 2.0
                    _write_modem(qc_ts=clock_now[0], offset_s=true_utc[0] - clock_now[0])
                    res_lte0 = fusion.poll(now_ts=clock_now[0], mono_ts=mono_now[0])
                    self.assertEqual(res_lte0["state"], STATE_LIVE_MODEM_QC)
                    server.update_reference(res_lte0)
                    rep_lte0 = _query(sock, server.bound_port, clock_now[0])
                    self.assertEqual(rep_lte0["li"], NTP_LI_NONE)
                    self.assertEqual(rep_lte0["stratum"], MODEM_QC_STRATUM)
                    self.assertEqual(rep_lte0["ref_id_ascii"], "LTE")

                    # Step CLOCK_REALTIME forward by +60.0s; unchanged decode_state.json stays within 120s TTL
                    clock_now[0] += 60.0
                    for _ in range(5):
                        clock_now[0] += 2.0
                        mono_now[0] += 2.0
                        true_utc[0] += 2.0
                        res_lte = fusion.poll(now_ts=clock_now[0], mono_ts=mono_now[0])
                        self.assertEqual(res_lte["state"], STATE_LIVE_MODEM_QC)
                        server.update_reference(res_lte)
                        rep_lte = _query(sock, server.bound_port, clock_now[0])
                        self.assertEqual(rep_lte["li"], NTP_LI_UNSYNC)
                        self.assertEqual(rep_lte["stratum"], NTP_STRATUM_UNSYNC)
                        self.assertEqual(rep_lte["ref_id_ascii"], "INIT")

                    # Fresh post-step decode_state.json -> recovers to Stratum 12 LTE
                    _write_modem(qc_ts=clock_now[0], offset_s=true_utc[0] - clock_now[0])
                    res_lte_rec = fusion.poll(now_ts=clock_now[0], mono_ts=mono_now[0])
                    server.update_reference(res_lte_rec)
                    rep_lte_rec = _query(sock, server.bound_port, clock_now[0])
                    self.assertEqual(rep_lte_rec["li"], NTP_LI_NONE)
                    self.assertEqual(rep_lte_rec["stratum"], MODEM_QC_STRATUM)
                    self.assertEqual(rep_lte_rec["ref_id_ascii"], "LTE")
                    self.assertAlmostEqual(rep_lte_rec["tx_unix"], true_utc[0], places=3)
                finally:
                    sock.close()
            finally:
                server.stop()

    def test_ntp_active_kernel_slew_500ms_and_non_finite_baseline_preservation(self) -> None:
        """Active 500ms kernel slew stays live; non-finite updates preserve wall-to-mono baseline."""
        caps_ok = {
            "can_discipline": True,
            "clock_adjtime": {"supported": True},
            "adjtimex": {"supported": True},
        }
        for initial_offset_s in (0.5, -0.5):
            clock_now = [1766090000.0]
            true_utc = [1766090000.0 + initial_offset_s]
            mono_now = [2000.0]
            libc_ok = _FakeLibc(rc=0)
            discipliner = ClockDiscipliner(
                apply_enabled=True,
                capabilities=caps_ok,
                libc=libc_ok,
                monotonic_fn=lambda: mono_now[0],
            )
            server = LanNtpServer(
                bind_addr="127.0.0.1",
                port=0,
                clock_fn=lambda: clock_now[0],
                monotonic_fn=lambda: mono_now[0],
                max_gnss_age_s=1500.0,
            )
            self.assertTrue(server.start())
            assert server.bound_port is not None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.settimeout(2.0)
                try:
                    sample = TimeSample(
                        source="gnss_status",
                        state=STATE_LIVE_GNSS,
                        stratum=1,
                        ref_id="GNSS",
                        ref_epoch=true_utc[0],
                        local_ts=clock_now[0],
                        offset_s=initial_offset_s,
                        utc_time=utc_iso(true_utc[0]),
                    )
                    fusion_res = {
                        "state": STATE_LIVE_GNSS,
                        "stratum": 1,
                        "ref_id": "GNSS",
                        "offset_s": initial_offset_s,
                        "sample": sample,
                    }
                    # Poll across full 1000s slew window (500ms > MAX_CLOCK_STEP_S=250ms)
                    for step_idx in range(11):
                        if step_idx > 0:
                            mono_now[0] += 100.0
                            true_utc[0] += 100.0
                            absorbed_us = libc_ok.advance_slew(100.0)
                            clock_now[0] += 100.0 + (absorbed_us / 1_000_000.0)
                        disc_st = discipliner.apply(sample)
                        server.update_reference(fusion_res, discipline_status=disc_st)
                        pkt = build_client_query(tx_unix=clock_now[0] - 0.05)
                        sock.sendto(pkt, ("127.0.0.1", server.bound_port))
                        raw, _ = sock.recvfrom(512)
                        rep = decode_ntp_packet(raw)
                        assert rep is not None
                        self.assertEqual(rep["li"], NTP_LI_NONE)
                        self.assertEqual(rep["stratum"], 1)
                        self.assertAlmostEqual(rep["tx_unix"], true_utc[0], places=4)

                    # Non-finite now_ts / mono_ts / offset_s / absorbed_slew_us / ref_epoch
                    # demote to STANDBY without overwriting stored wall-to-monotonic baseline
                    saved_clock = clock_now[0]
                    saved_mono = mono_now[0]

                    clock_now[0] = float("nan")
                    server.update_reference(fusion_res, discipline_status=disc_st)
                    clock_now[0] = saved_clock

                    mono_now[0] = float("inf")
                    server.update_reference(fusion_res, discipline_status=disc_st)
                    mono_now[0] = saved_mono

                    server.update_reference(
                        {**fusion_res, "offset_s": float("nan")},
                        discipline_status=disc_st,
                    )
                    server.update_reference(
                        fusion_res,
                        discipline_status={"mode": "slew", "absorbed_slew_us": float("nan")},
                    )
                    bad_epoch_sample = TimeSample(
                        source="gnss_status",
                        state=STATE_LIVE_GNSS,
                        stratum=1,
                        ref_id="GNSS",
                        ref_epoch=float("nan"),
                        local_ts=sample.local_ts,
                        offset_s=initial_offset_s,
                        utc_time=sample.utc_time,
                    )
                    server.update_reference({**fusion_res, "sample": bad_epoch_sample})

                    # Now step wall clock by +10s and repoll same sample -> MUST still be rejected!
                    clock_now[0] += 12.0
                    mono_now[0] += 2.0
                    server.update_reference(fusion_res, discipline_status=disc_st)
                    pkt = build_client_query(tx_unix=clock_now[0] - 0.05)
                    sock.sendto(pkt, ("127.0.0.1", server.bound_port))
                    raw, _ = sock.recvfrom(512)
                    rep_step = decode_ntp_packet(raw)
                    assert rep_step is not None
                    self.assertEqual(rep_step["li"], NTP_LI_UNSYNC)
                    self.assertEqual(rep_step["stratum"], NTP_STRATUM_UNSYNC)
                    self.assertEqual(rep_step["ref_id_ascii"], "INIT")
                finally:
                    sock.close()
            finally:
                server.stop()

    def test_cumulative_slew_across_sample_and_non_live_transitions(self) -> None:
        """Cumulative slew tracking prevents false STANDBY across sample and non-live transitions."""
        caps_ok = {
            "can_discipline": True,
            "clock_adjtime": {"supported": True},
            "adjtimex": {"supported": True},
        }
        req = build_client_query(tx_unix=1766091000.0)

        # 1. Scenario A: +0.40s and -0.40s GNSS slew absorbs 0.30s before a fresh GNSS sample (age_s=0.5)
        for sign in (1.0, -1.0):
            clock_now = [1766091000.0]
            true_utc = [1766091000.0 + (sign * 0.40)]
            mono_now = [1000.0]
            libc_ok = _FakeLibc(rc=0)
            discipliner = ClockDiscipliner(
                apply_enabled=True,
                capabilities=caps_ok,
                libc=libc_ok,
                monotonic_fn=lambda: mono_now[0],
            )
            server = LanNtpServer(
                bind_addr="127.0.0.1",
                port=0,
                clock_fn=lambda: clock_now[0],
                monotonic_fn=lambda: mono_now[0],
                max_gnss_age_s=1500.0,
            )

            s1 = TimeSample(
                source="gnss_status",
                state=STATE_LIVE_GNSS,
                stratum=1,
                ref_id="GNSS",
                ref_epoch=true_utc[0],
                local_ts=clock_now[0],
                offset_s=sign * 0.40,
                age_s=0.0,
                utc_time=utc_iso(true_utc[0]),
            )
            disc1 = discipliner.apply(s1)
            self.assertEqual(disc1["cumulative_absorbed_slew_us"], 0)
            self.assertEqual(disc1["remaining_slew_us"], int(sign * 400_000))
            server.update_reference(
                {
                    "state": STATE_LIVE_GNSS,
                    "stratum": 1,
                    "ref_id": "GNSS",
                    "offset_s": s1.offset_s,
                    "sample": s1,
                },
                discipline_status=disc1,
            )

            # Advance 600s -> 0.30s (> MAX_CLOCK_STEP_S=0.25s) absorbed by kernel
            mono_now[0] += 600.0
            true_utc[0] += 600.0
            absorbed_us = libc_ok.advance_slew(600.0)
            self.assertEqual(absorbed_us, int(sign * 300_000))
            clock_now[0] += 600.0 + (absorbed_us / 1_000_000.0)

            s2 = TimeSample(
                source="gnss_status",
                state=STATE_LIVE_GNSS,
                stratum=1,
                ref_id="GNSS",
                ref_epoch=true_utc[0] - 0.5,
                local_ts=clock_now[0] - 0.5,
                offset_s=sign * 0.10,
                age_s=0.5,
                utc_time=utc_iso(true_utc[0] - 0.5),
            )
            disc2 = discipliner.apply(s2)
            self.assertEqual(disc2["cumulative_absorbed_slew_us"], int(sign * 300_000))
            self.assertEqual(disc2["remaining_slew_us"], int(sign * 100_000))
            server.update_reference(
                {
                    "state": STATE_LIVE_GNSS,
                    "stratum": 1,
                    "ref_id": "GNSS",
                    "offset_s": s2.offset_s,
                    "sample": s2,
                },
                discipline_status=disc2,
            )
            self.assertIsNone(server._step_mono)
            self.assertEqual(server._ref_state.state, STATE_LIVE_GNSS)
            self.assertEqual(server._ref_state.stratum, 1)
            self.assertEqual(server._ref_state.ref_id, "GNSS")
            built = build_ntp_reply(
                req,
                server._ref_state,
                recv_unix=clock_now[0],
                tx_unix=clock_now[0] + 0.001,
                recv_mono=mono_now[0],
            )
            assert built is not None
            rep_bytes, is_standby = built
            self.assertFalse(is_standby)
            dec = decode_ntp_packet(rep_bytes)
            assert dec is not None
            self.assertEqual(dec["li"], NTP_LI_NONE)
            self.assertEqual(dec["stratum"], 1)
            self.assertEqual(dec["ref_id"], b"GNSS")
            self.assertAlmostEqual(dec["tx_unix"], true_utc[0] + 0.001, places=4)

        # 2. +0.50s and -0.50s GNSS slew transitioning to STANDBY or LIVE_MODEM_QC after 0.30s absorbed
        for sign in (1.0, -1.0):
            for transition_mode in ("standby", "modem_qc"):
                clock_now = [1766092000.0]
                true_utc = [1766092000.0 + (sign * 0.50)]
                mono_now = [2000.0]
                libc_ok = _FakeLibc(rc=0)
                discipliner = ClockDiscipliner(
                    apply_enabled=True,
                    capabilities=caps_ok,
                    libc=libc_ok,
                    monotonic_fn=lambda: mono_now[0],
                )
                server = LanNtpServer(
                    bind_addr="127.0.0.1",
                    port=0,
                    clock_fn=lambda: clock_now[0],
                    monotonic_fn=lambda: mono_now[0],
                    max_gnss_age_s=1500.0,
                )

                s1 = TimeSample(
                    source="gnss_status",
                    state=STATE_LIVE_GNSS,
                    stratum=1,
                    ref_id="GNSS",
                    ref_epoch=true_utc[0],
                    local_ts=clock_now[0],
                    offset_s=sign * 0.50,
                    age_s=0.0,
                    utc_time=utc_iso(true_utc[0]),
                )
                disc1 = discipliner.apply(s1)
                server.update_reference(
                    {
                        "state": STATE_LIVE_GNSS,
                        "stratum": 1,
                        "ref_id": "GNSS",
                        "offset_s": s1.offset_s,
                        "sample": s1,
                    },
                    discipline_status=disc1,
                )

                # Advance 600s -> 0.30s absorbed, 0.20s remaining
                mono_now[0] += 600.0
                true_utc[0] += 600.0
                absorbed_us = libc_ok.advance_slew(600.0)
                clock_now[0] += 600.0 + (absorbed_us / 1_000_000.0)

                if transition_mode == "standby":
                    disc_mid = discipliner.apply(None)
                    self.assertEqual(disc_mid["last_action"], "standby_noop")
                    self.assertEqual(
                        disc_mid["cumulative_absorbed_slew_us"], int(sign * 300_000)
                    )
                    self.assertEqual(
                        disc_mid["remaining_slew_us"], int(sign * 200_000)
                    )
                    server.update_reference(
                        {
                            "state": STATE_STANDBY,
                            "stratum": NTP_STRATUM_UNSYNC,
                            "ref_id": "INIT",
                            "offset_s": None,
                            "sample": None,
                        },
                        discipline_status=disc_mid,
                    )
                else:
                    modem_sample = TimeSample(
                        source="modem_qc",
                        state=STATE_LIVE_MODEM_QC,
                        stratum=MODEM_QC_STRATUM,
                        ref_id="LTE",
                        ref_epoch=true_utc[0],
                        local_ts=clock_now[0],
                        offset_s=sign * 0.20,
                        age_s=1.0,
                        utc_time=utc_iso(true_utc[0]),
                        metadata={"qc_offset_ts": clock_now[0] - 1.0},
                    )
                    disc_mid = discipliner.apply(modem_sample)
                    self.assertEqual(
                        disc_mid["last_action"], "readonly_untrusted_source"
                    )
                    self.assertEqual(
                        disc_mid["cumulative_absorbed_slew_us"], int(sign * 300_000)
                    )
                    self.assertEqual(
                        disc_mid["remaining_slew_us"], int(sign * 200_000)
                    )
                    server.update_reference(
                        {
                            "state": STATE_LIVE_MODEM_QC,
                            "stratum": MODEM_QC_STRATUM,
                            "ref_id": "LTE",
                            "offset_s": modem_sample.offset_s,
                            "sample": modem_sample,
                        },
                        discipline_status=disc_mid,
                    )

                self.assertIsNone(server._step_mono)
                self.assertEqual(len(server._tainted_sample_keys), 0)

                # Remaining 0.20s drains over 400s, then fresh GNSS recovery sample arrives
                mono_now[0] += 400.0
                true_utc[0] += 400.0
                absorbed_us2 = libc_ok.advance_slew(400.0)
                clock_now[0] += 400.0 + (absorbed_us2 / 1_000_000.0)

                s_rec = TimeSample(
                    source="gnss_status",
                    state=STATE_LIVE_GNSS,
                    stratum=1,
                    ref_id="GNSS",
                    ref_epoch=true_utc[0] - 0.5,
                    local_ts=clock_now[0] - 0.5,
                    offset_s=0.0,
                    age_s=0.5,
                    utc_time=utc_iso(true_utc[0] - 0.5),
                )
                disc_rec = discipliner.apply(s_rec)
                self.assertEqual(disc_rec["last_action"], "within_deadband")
                self.assertEqual(
                    disc_rec["cumulative_absorbed_slew_us"], int(sign * 500_000)
                )
                self.assertEqual(disc_rec["remaining_slew_us"], 0)
                server.update_reference(
                    {
                        "state": STATE_LIVE_GNSS,
                        "stratum": 1,
                        "ref_id": "GNSS",
                        "offset_s": 0.0,
                        "sample": s_rec,
                    },
                    discipline_status=disc_rec,
                )
                self.assertIsNone(server._step_mono)
                self.assertEqual(server._ref_state.state, STATE_LIVE_GNSS)
                self.assertEqual(server._ref_state.stratum, 1)
                self.assertEqual(server._ref_state.ref_id, "GNSS")

    def test_inter_poll_directional_slew_bounds_and_external_step_guards(self) -> None:
        """build_ntp_reply and update_reference allow directional active slew and reject external steps."""
        caps_ok = {
            "can_discipline": True,
            "clock_adjtime": {"supported": True},
            "adjtimex": {"supported": True},
        }
        req = build_client_query(tx_unix=1766093000.0)

        # 1. Scenario B: 520s after update_reference with +0.26s or -0.26s active slew stays LIVE_GNSS
        for sign in (1.0, -1.0):
            clock_now = [1766093000.0]
            true_utc = [1766093000.0 + (sign * 0.26)]
            mono_now = [3000.0]
            libc_ok = _FakeLibc(rc=0)
            discipliner = ClockDiscipliner(
                apply_enabled=True,
                capabilities=caps_ok,
                libc=libc_ok,
                monotonic_fn=lambda: mono_now[0],
            )
            server = LanNtpServer(
                bind_addr="127.0.0.1",
                port=0,
                clock_fn=lambda: clock_now[0],
                monotonic_fn=lambda: mono_now[0],
                max_gnss_age_s=1000.0,
            )
            sample = TimeSample(
                source="gnss_status",
                state=STATE_LIVE_GNSS,
                stratum=1,
                ref_id="GNSS",
                ref_epoch=true_utc[0],
                local_ts=clock_now[0],
                offset_s=sign * 0.26,
                age_s=0.0,
                utc_time=utc_iso(true_utc[0]),
            )
            disc = discipliner.apply(sample)
            server.update_reference(
                {
                    "state": STATE_LIVE_GNSS,
                    "stratum": 1,
                    "ref_id": "GNSS",
                    "offset_s": sample.offset_s,
                    "sample": sample,
                },
                discipline_status=disc,
            )
            # Advance 520s without calling update_reference(); kernel absorbs full +-0.26s
            mono_now[0] += 520.0
            absorbed_us = libc_ok.advance_slew(520.0)
            self.assertEqual(absorbed_us, int(sign * 260_000))
            clock_now[0] += 520.0 + (absorbed_us / 1_000_000.0)

            built = build_ntp_reply(
                req,
                server._ref_state,
                recv_unix=clock_now[0],
                tx_unix=clock_now[0] + 0.001,
                recv_mono=mono_now[0],
            )
            assert built is not None
            rep_bytes, is_standby = built
            self.assertFalse(is_standby)
            dec = decode_ntp_packet(rep_bytes)
            assert dec is not None
            self.assertEqual(dec["li"], NTP_LI_NONE)
            self.assertEqual(dec["stratum"], 1)
            self.assertEqual(dec["ref_id"], b"GNSS")

        # 2. External +0.30s step with no active slew demotes both build_ntp_reply and update_reference
        clock_now = [1766094000.0]
        mono_now = [4000.0]
        server = LanNtpServer(
            bind_addr="127.0.0.1",
            port=0,
            clock_fn=lambda: clock_now[0],
            monotonic_fn=lambda: mono_now[0],
            max_gnss_age_s=1000.0,
        )
        sample0 = TimeSample(
            source="gnss_status",
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            ref_epoch=clock_now[0],
            local_ts=clock_now[0],
            offset_s=0.0,
            age_s=0.0,
            utc_time=utc_iso(clock_now[0]),
        )
        fusion0 = {
            "state": STATE_LIVE_GNSS,
            "stratum": 1,
            "ref_id": "GNSS",
            "offset_s": 0.0,
            "sample": sample0,
        }
        server.update_reference(fusion0)
        clock_now[0] += 10.30
        mono_now[0] += 10.0
        built_step = build_ntp_reply(
            req,
            server._ref_state,
            recv_unix=clock_now[0],
            tx_unix=clock_now[0] + 0.001,
            recv_mono=mono_now[0],
        )
        assert built_step is not None
        rep_bytes, is_standby = built_step
        self.assertTrue(is_standby)
        dec = decode_ntp_packet(rep_bytes)
        assert dec is not None
        self.assertEqual(dec["li"], NTP_LI_UNSYNC)
        self.assertEqual(dec["stratum"], NTP_STRATUM_UNSYNC)
        self.assertEqual(dec["ref_id"], b"INIT")

        server.update_reference(fusion0)
        self.assertIsNotNone(server._step_mono)
        self.assertEqual(server._ref_state.state, STATE_STANDBY)
        self.assertEqual(server._ref_state.stratum, NTP_STRATUM_UNSYNC)
        self.assertEqual(server._ref_state.ref_id, "INIT")

        # 3. Opposite-sign external step (-0.30s during +0.50s slew, and +0.30s during -0.50s slew)
        for slew_sign in (1.0, -1.0):
            clock_now = [1766095000.0]
            mono_now = [5000.0]
            libc_ok = _FakeLibc(rc=0)
            discipliner = ClockDiscipliner(
                apply_enabled=True,
                capabilities=caps_ok,
                libc=libc_ok,
                monotonic_fn=lambda: mono_now[0],
            )
            server = LanNtpServer(
                bind_addr="127.0.0.1",
                port=0,
                clock_fn=lambda: clock_now[0],
                monotonic_fn=lambda: mono_now[0],
                max_gnss_age_s=1000.0,
            )
            s_active = TimeSample(
                source="gnss_status",
                state=STATE_LIVE_GNSS,
                stratum=1,
                ref_id="GNSS",
                ref_epoch=clock_now[0] + (slew_sign * 0.50),
                local_ts=clock_now[0],
                offset_s=slew_sign * 0.50,
                age_s=0.0,
                utc_time=utc_iso(clock_now[0] + (slew_sign * 0.50)),
            )
            disc_active = discipliner.apply(s_active)
            fusion_active = {
                "state": STATE_LIVE_GNSS,
                "stratum": 1,
                "ref_id": "GNSS",
                "offset_s": s_active.offset_s,
                "sample": s_active,
            }
            server.update_reference(fusion_active, discipline_status=disc_active)

            # Advance 10s (0.005s slew) AND inject opposite-sign 0.30s external clock step
            mono_now[0] += 10.0
            absorbed_us = libc_ok.advance_slew(10.0)
            clock_now[0] += 10.0 + (absorbed_us / 1_000_000.0) - (slew_sign * 0.30)

            # build_ntp_reply must demote to STANDBY
            built_opp = build_ntp_reply(
                req,
                server._ref_state,
                recv_unix=clock_now[0],
                tx_unix=clock_now[0] + 0.001,
                recv_mono=mono_now[0],
            )
            assert built_opp is not None
            rep_opp, is_standby_opp = built_opp
            self.assertTrue(is_standby_opp)
            dec_opp = decode_ntp_packet(rep_opp)
            assert dec_opp is not None
            self.assertEqual(dec_opp["li"], NTP_LI_UNSYNC)
            self.assertEqual(dec_opp["stratum"], NTP_STRATUM_UNSYNC)
            self.assertEqual(dec_opp["ref_id"], b"INIT")

            # update_reference must also detect the step and demote to STANDBY
            disc_after = discipliner.apply(s_active)
            server.update_reference(fusion_active, discipline_status=disc_after)
            self.assertIsNotNone(server._step_mono)
            self.assertEqual(server._ref_state.state, STATE_STANDBY)
            self.assertEqual(server._ref_state.stratum, NTP_STRATUM_UNSYNC)
            self.assertEqual(server._ref_state.ref_id, "INIT")

        # 4. Same-sign external +0.30s step too fast for 500 ppm (only 10s elapsed -> 0.005s max)
        ref_fast = NtpReferenceState(
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            offset_s=0.50,
            ref_epoch=1766096000.50,
            updated_unix=1766096000.0,
            updated_mono=6000.0,
            max_age_s=1000.0,
            remaining_slew_s=0.50,
            slew_snapshot_mono=6000.0,
        )
        built_too_fast = build_ntp_reply(
            req,
            ref_fast,
            recv_unix=1766096010.30,
            tx_unix=1766096010.301,
            recv_mono=6010.0,
        )
        assert built_too_fast is not None
        self.assertTrue(built_too_fast[1])

    def test_legacy_caller_without_cumulative_slew_and_monotonic_fallback(self) -> None:
        """Legacy callers omitting cumulative_absorbed_slew_us fall back safely to directional bounds."""
        clock_now = [1766097000.0]
        mono_now = [7000.0]
        server = LanNtpServer(
            bind_addr="127.0.0.1",
            port=0,
            clock_fn=lambda: clock_now[0],
            monotonic_fn=lambda: mono_now[0],
            max_gnss_age_s=1500.0,
        )
        s1 = TimeSample(
            source="gnss_status",
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            ref_epoch=clock_now[0] + 0.40,
            local_ts=clock_now[0],
            offset_s=0.40,
            age_s=0.0,
            utc_time=utc_iso(clock_now[0] + 0.40),
        )
        # Legacy discipline_status without cumulative_absorbed_slew_us
        server.update_reference(
            {
                "state": STATE_LIVE_GNSS,
                "stratum": 1,
                "ref_id": "GNSS",
                "offset_s": 0.40,
                "sample": s1,
            },
            discipline_status={
                "mode": "slew",
                "absorbed_slew_us": 0,
                "remaining_slew_us": 400_000,
            },
        )

        # 600s later, +0.30s absorbed, new sample arrives without cumulative_absorbed_slew_us
        mono_now[0] += 600.0
        clock_now[0] += 600.30
        s2 = TimeSample(
            source="gnss_status",
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            ref_epoch=clock_now[0] + 0.10,
            local_ts=clock_now[0] - 0.5,
            offset_s=0.10,
            age_s=0.5,
            utc_time=utc_iso(clock_now[0] + 0.10),
        )
        server.update_reference(
            {
                "state": STATE_LIVE_GNSS,
                "stratum": 1,
                "ref_id": "GNSS",
                "offset_s": 0.10,
                "sample": s2,
            },
            discipline_status={
                "mode": "slew",
                "absorbed_slew_us": 0,
                "remaining_slew_us": 100_000,
            },
        )
        self.assertIsNone(server._step_mono)
        self.assertEqual(server._ref_state.state, STATE_LIVE_GNSS)

        # Opposite-sign -0.30s external step during remaining +0.10s slew MUST still demote
        mono_now[0] += 100.0
        clock_now[0] += 99.70
        server.update_reference(
            {
                "state": STATE_LIVE_GNSS,
                "stratum": 1,
                "ref_id": "GNSS",
                "offset_s": 0.10,
                "sample": s2,
            },
            discipline_status={
                "mode": "slew",
                "absorbed_slew_us": 0,
                "remaining_slew_us": 100_000,
            },
        )
        self.assertIsNotNone(server._step_mono)
        self.assertEqual(server._ref_state.state, STATE_STANDBY)

        # Monotonic 500 ppm fallback in ClockDiscipliner when ADJ_OFFSET_SS_READ returns EINVAL
        mono_fb = [8000.0]
        libc_fb = _FakeLibc(rc=0, ss_read_rc=-1, ss_read_err=errno.EINVAL)
        disc_fb = ClockDiscipliner(
            apply_enabled=True,
            capabilities={
                "can_discipline": True,
                "clock_adjtime": {"supported": True},
                "adjtimex": {"supported": True},
            },
            libc=libc_fb,
            monotonic_fn=lambda: mono_fb[0],
        )
        st_a = disc_fb.apply(s1)
        self.assertEqual(st_a["cumulative_absorbed_slew_us"], 0)
        mono_fb[0] += 600.0
        st_b = disc_fb.apply(None)
        self.assertEqual(st_b["last_action"], "standby_noop")
        self.assertEqual(st_b["cumulative_absorbed_slew_us"], 300_000)
        self.assertEqual(st_b["remaining_slew_us"], 100_000)
        mono_fb[0] += 200.0
        st_c = disc_fb.apply(s2)
        self.assertEqual(st_c["cumulative_absorbed_slew_us"], 400_000)
        self.assertEqual(st_c["remaining_slew_us"], 100_000)
        self.assertFalse(disc_fb.eperm_latched)

    def test_default_monotonic_raw_clock_and_fallbacks(self) -> None:
        """LanNtpServer and ClockDiscipliner default to monotonic_raw_now with safe fallbacks."""
        self.assertIs(_monotonic_now, monotonic_raw_now)

        discipliner = ClockDiscipliner(apply_enabled=False, capabilities={})
        server = LanNtpServer(bind_addr="127.0.0.1", port=0)
        self.assertIs(discipliner._monotonic_fn, monotonic_raw_now)
        self.assertIs(server.monotonic_fn, monotonic_raw_now)

        raw_clock_id = getattr(time, "CLOCK_MONOTONIC_RAW", 4)
        with mock.patch.object(time, "CLOCK_MONOTONIC_RAW", raw_clock_id, create=True):
            with mock.patch.object(
                time, "clock_gettime", return_value=4321.5, create=True
            ) as mock_gettime:
                with mock.patch.object(time, "monotonic", return_value=9999.0):
                    self.assertAlmostEqual(monotonic_raw_now(), 4321.5, places=6)
                    mock_gettime.assert_called_once_with(raw_clock_id)

        # Fallback when CLOCK_MONOTONIC_RAW is unavailable
        with mock.patch.object(time, "CLOCK_MONOTONIC_RAW", None, create=True):
            with mock.patch.object(time, "monotonic", return_value=5432.125):
                self.assertAlmostEqual(monotonic_raw_now(), 5432.125, places=6)

        # Fallback when clock_gettime raises OSError
        with mock.patch.object(time, "CLOCK_MONOTONIC_RAW", raw_clock_id, create=True):
            with mock.patch.object(
                time,
                "clock_gettime",
                side_effect=OSError(errno.EINVAL, "CLOCK_MONOTONIC_RAW unsupported"),
                create=True,
            ):
                with mock.patch.object(time, "monotonic", return_value=6543.25):
                    self.assertAlmostEqual(monotonic_raw_now(), 6543.25, places=6)

    def test_default_monotonic_raw_prevents_false_standby_during_slew(self) -> None:
        """Default CLOCK_MONOTONIC_RAW keeps LIVE_GNSS across +0.40s slews (60s polls and 540s gap)."""
        caps_ok = {
            "can_discipline": True,
            "clock_adjtime": {"supported": True},
            "adjtimex": {"supported": True},
        }
        raw_clock_id = getattr(time, "CLOCK_MONOTONIC_RAW", 4)
        req = build_client_query(tx_unix=1766091000.0)

        def _run_slew_scenario(poll_dts: list[float]) -> None:
            wall_now = [1766091000.0]
            true_utc = [1766091000.40]
            raw_mono = [1000.0]
            slewed_mono = [1000.0]
            libc_ok = _FakeLibc(rc=0)

            def _fake_clock_gettime(clk_id: int) -> float:
                if clk_id == raw_clock_id:
                    return raw_mono[0]
                return slewed_mono[0]

            with (
                mock.patch.object(time, "CLOCK_MONOTONIC_RAW", raw_clock_id, create=True),
                mock.patch.object(
                    time, "clock_gettime", side_effect=_fake_clock_gettime, create=True
                ),
                mock.patch.object(
                    time, "monotonic", side_effect=lambda: slewed_mono[0]
                ),
            ):
                # Instantiate with default monotonic_fn (monotonic_raw_now)
                discipliner = ClockDiscipliner(
                    apply_enabled=True,
                    capabilities=caps_ok,
                    libc=libc_ok,
                )
                server = LanNtpServer(
                    bind_addr="127.0.0.1",
                    port=0,
                    clock_fn=lambda: wall_now[0],
                    max_gnss_age_s=1500.0,
                )

                sample = TimeSample(
                    source="gnss_status",
                    state=STATE_LIVE_GNSS,
                    stratum=1,
                    ref_id="GNSS",
                    ref_epoch=true_utc[0],
                    local_ts=wall_now[0],
                    offset_s=0.40,
                    age_s=0.0,
                    utc_time=utc_iso(true_utc[0]),
                )
                disc = discipliner.apply(sample)
                self.assertEqual(disc["remaining_slew_us"], 400_000)
                server.update_reference(
                    {
                        "state": STATE_LIVE_GNSS,
                        "stratum": 1,
                        "ref_id": "GNSS",
                        "offset_s": sample.offset_s,
                        "sample": sample,
                    },
                    discipline_status=disc,
                )

                for dt in poll_dts:
                    raw_mono[0] += dt
                    true_utc[0] += dt
                    absorbed_us = libc_ok.advance_slew(dt)
                    absorbed_s = absorbed_us / 1_000_000.0
                    # On Linux, both CLOCK_REALTIME and CLOCK_MONOTONIC slew together,
                    # whereas CLOCK_MONOTONIC_RAW advances unadjusted by dt only.
                    wall_now[0] += dt + absorbed_s
                    slewed_mono[0] += dt + absorbed_s

                    disc = discipliner.apply(sample)
                    server.update_reference(
                        {
                            "state": STATE_LIVE_GNSS,
                            "stratum": 1,
                            "ref_id": "GNSS",
                            "offset_s": sample.offset_s,
                            "sample": sample,
                        },
                        discipline_status=disc,
                    )
                    self.assertIsNone(server._step_mono)
                    self.assertEqual(server._ref_state.state, STATE_LIVE_GNSS)
                    self.assertEqual(server._ref_state.stratum, 1)
                    self.assertEqual(server._ref_state.ref_id, "GNSS")

                    built = build_ntp_reply(
                        req,
                        server._ref_state,
                        recv_unix=wall_now[0],
                        tx_unix=wall_now[0] + 0.001,
                        recv_mono=monotonic_raw_now(),
                    )
                    assert built is not None
                    pkt, is_standby = built
                    self.assertFalse(is_standby)
                    rep = decode_ntp_packet(pkt)
                    assert rep is not None
                    self.assertEqual(rep["li"], NTP_LI_NONE)
                    self.assertEqual(rep["stratum"], 1)
                    self.assertEqual(rep["ref_id_ascii"], "GNSS")

                # A genuine external wall-clock step (> MAX_CLOCK_STEP_S) must still demote
                raw_mono[0] += 10.0
                slewed_mono[0] += 10.0
                wall_now[0] += 10.0 + 0.40
                disc = discipliner.apply(sample)
                server.update_reference(
                    {
                        "state": STATE_LIVE_GNSS,
                        "stratum": 1,
                        "ref_id": "GNSS",
                        "offset_s": sample.offset_s,
                        "sample": sample,
                    },
                    discipline_status=disc,
                )
                self.assertIsNotNone(server._step_mono)
                self.assertEqual(server._ref_state.state, STATE_STANDBY)
                self.assertEqual(server._ref_state.stratum, NTP_STRATUM_UNSYNC)

        # 1. Periodic 60s polls across 840s (crosses 270ms at 540s and completes +0.40s at 800s)
        _run_slew_scenario([60.0] * 14)

        # 2. Single 540s gap absorbing +0.270s (> MAX_CLOCK_STEP_S=0.25s) in one jump, then finishing slew
        _run_slew_scenario([540.0, 260.0])

    def test_bounded_regular_file_helpers_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg = root / "sample.bin"
            reg.write_bytes(b"0123456789abcdef")
            empty = root / "empty.bin"
            empty.write_bytes(b"")

            # Valid regular file read returns (bytes, fd_stat)
            loaded = read_regular_file_bytes(reg, max_bytes=32)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            raw, st = loaded
            self.assertEqual(raw, b"0123456789abcdef")
            self.assertEqual(st.st_size, 16)

            # Empty file and max_bytes boundaries
            loaded_empty = read_regular_file_bytes(empty, max_bytes=0)
            self.assertIsNotNone(loaded_empty)
            assert loaded_empty is not None
            self.assertEqual(loaded_empty[0], b"")
            self.assertIsNone(read_regular_file_bytes(reg, max_bytes=0))
            self.assertIsNone(read_regular_file_bytes(reg, max_bytes=-1))
            self.assertIsNone(read_regular_file_bytes(reg, max_bytes=15))

            # Directory and missing path refused
            self.assertIsNone(read_regular_file_bytes(root))
            self.assertIsNone(read_regular_file_bytes(root / "missing.json"))

            # Tail reader valid, empty, clamped, and non-positive bounds
            self.assertEqual(read_regular_file_tail_bytes(reg, tail_bytes=6), b"abcdef")
            self.assertEqual(read_regular_file_tail_bytes(reg, tail_bytes=64), b"0123456789abcdef")
            self.assertEqual(
                read_regular_file_tail_bytes(reg, tail_bytes=64, max_tail_bytes=4),
                b"cdef",
            )
            self.assertEqual(read_regular_file_tail_bytes(empty, tail_bytes=16), b"")
            self.assertIsNone(read_regular_file_tail_bytes(reg, tail_bytes=0))
            self.assertIsNone(read_regular_file_tail_bytes(reg, tail_bytes=-8))
            self.assertIsNone(read_regular_file_tail_bytes(reg, tail_bytes=8, max_tail_bytes=0))
            self.assertIsNone(read_regular_file_tail_bytes(root, tail_bytes=8))
            self.assertIsNone(read_regular_file_tail_bytes(root / "missing.jsonl", tail_bytes=8))

            # Post-stat growth beyond max_bytes must fail closed in read_regular_file_bytes
            grow_file = root / "growing.json"
            grow_file.write_bytes(b"{" + b" " * 10)
            real_fstat = os.fstat
            grew = {"done": False}

            def _grow_after_fstat(fd: int) -> os.stat_result:
                res = real_fstat(fd)
                if not grew["done"]:
                    grew["done"] = True
                    with open(grow_file, "ab") as fh:
                        fh.write(b"x" * 128)
                return res

            with mock.patch("deck.lab.chronometer.io_utils.os.fstat", side_effect=_grow_after_fstat):
                self.assertIsNone(read_regular_file_bytes(grow_file, max_bytes=32))

    def test_telemetry_readers_reject_symlinks_and_preserve_valid_reads(self) -> None:
        now = parse_utc_iso("2026-12-18T12:35:00Z")
        assert now is not None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_real = root / "status_real.json"
            jsonl_real = root / "gnss_real.jsonl"
            decode_real = root / "decode_real.json"

            write_json_atomic(
                status_real,
                {
                    "ts": now - 2.0,
                    "utc_time": "2026-12-18T12:34:58.500000Z",
                    "state": STATE_LIVE_USB_NMEA,
                    "sats": 9,
                },
            )
            jsonl_real.write_text(
                json.dumps(
                    {
                        "ts": now - 3.0,
                        "utc_time": "2026-12-18T12:34:57.200000Z",
                        "state": STATE_LIVE_USB_NMEA,
                        "fix_valid": True,
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            write_json_atomic(
                decode_real,
                {
                    "qc_offset": -1.25,
                    "qc_timescale": "utc",
                    "qc_leap_seconds": 18,
                },
            )
            target_mtime = now - 5.0
            os.utime(decode_real, (target_mtime, target_mtime))

            # Valid regular files succeed; read_modem_qc_offset uses fd_stat.st_mtime without Path.stat()
            s_status = read_gnss_status_file(status_real, now_ts=now, max_age_s=30.0)
            self.assertIsNotNone(s_status)
            assert s_status is not None
            self.assertAlmostEqual(s_status.offset_s, 0.5, places=3)

            s_jsonl = read_gnss_jsonl_tail(jsonl_real, now_ts=now, max_age_s=30.0)
            self.assertIsNotNone(s_jsonl)
            assert s_jsonl is not None
            self.assertAlmostEqual(s_jsonl.offset_s, 0.2, places=3)

            with mock.patch.object(Path, "stat", side_effect=AssertionError("unexpected Path.stat()")):
                s_modem = read_modem_qc_offset(decode_real, now_ts=now, max_age_s=120.0)
            self.assertIsNotNone(s_modem)
            assert s_modem is not None
            self.assertAlmostEqual(s_modem.offset_s, -1.25, places=3)
            self.assertAlmostEqual(s_modem.metadata["mtime"], round(target_mtime, 3), places=2)

            # Symlinks to the exact same valid files must be refused by all three readers
            status_link = root / "status_link.json"
            jsonl_link = root / "gnss_link.jsonl"
            decode_link = root / "decode_link.json"
            status_link.symlink_to(status_real)
            jsonl_link.symlink_to(jsonl_real)
            decode_link.symlink_to(decode_real)

            self.assertIsNone(read_gnss_status_file(status_link, now_ts=now, max_age_s=30.0))
            self.assertIsNone(read_gnss_jsonl_tail(jsonl_link, now_ts=now, max_age_s=30.0))
            self.assertIsNone(read_modem_qc_offset(decode_link, now_ts=now, max_age_s=120.0))

            fusion = ChronometerFusion(
                gnss_status_path=status_link,
                gnss_jsonl_path=jsonl_link,
                decode_state_path=decode_link,
                rtc_path=root / "no_rtc0",
            )
            polled = fusion.poll(now_ts=now)
            self.assertEqual(polled["state"], STATE_STANDBY)
            self.assertEqual(polled["stratum"], 16)

    def test_telemetry_readers_reject_static_and_toctou_fifos_and_symlinks(self) -> None:
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo not available on this platform")

        now = parse_utc_iso("2026-12-18T12:35:00Z")
        assert now is not None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fifo_path = root / "trap.fifo"
            os.mkfifo(fifo_path)

            # Static FIFO must fail closed immediately without blocking
            t0 = time.monotonic()
            self.assertIsNone(read_gnss_status_file(fifo_path, now_ts=now))
            self.assertIsNone(read_gnss_jsonl_tail(fifo_path, now_ts=now))
            self.assertIsNone(read_modem_qc_offset(fifo_path, now_ts=now))
            self.assertLess(time.monotonic() - t0, 0.5)

            # TOCTOU swap: regular file replaced by FIFO or symlink between os.lstat and os.open
            real_open = os.open

            for swap_kind in ("fifo", "symlink"):
                for reader_name, reader_fn in (
                    ("gnss_status", lambda p: read_gnss_status_file(p, now_ts=now)),
                    ("gnss_jsonl", lambda p: read_gnss_jsonl_tail(p, now_ts=now)),
                    ("modem_qc", lambda p: read_modem_qc_offset(p, now_ts=now)),
                ):
                    target = root / f"toctou_{swap_kind}_{reader_name}"
                    target.write_text("{}", encoding="utf-8")
                    replacement = root / f"replacement_{swap_kind}_{reader_name}"
                    if swap_kind == "fifo":
                        os.mkfifo(replacement)
                    else:
                        real_doc = root / f"real_{swap_kind}_{reader_name}.json"
                        real_doc.write_text(
                            json.dumps(
                                {
                                    "ts": now - 1.0,
                                    "utc_time": "2026-12-18T12:34:59Z",
                                    "state": STATE_LIVE_USB_NMEA,
                                    "qc_offset": 0.5,
                                    "qc_timescale": "utc",
                                }
                            ),
                            encoding="utf-8",
                        )
                        replacement.symlink_to(real_doc)

                    swapped = {"done": False}

                    def _swap_before_open(
                        path_arg: Any,
                        flags: int,
                        mode: int = 0o777,
                        *,
                        _target: Path = target,
                        _replacement: Path = replacement,
                        _swapped: dict[str, bool] = swapped,
                    ) -> int:
                        if not _swapped["done"] and os.fspath(path_arg) == os.fspath(_target):
                            _swapped["done"] = True
                            os.replace(_replacement, _target)
                        return real_open(path_arg, flags, mode)

                    start = time.monotonic()
                    with mock.patch(
                        "deck.lab.chronometer.io_utils.os.open",
                        side_effect=_swap_before_open,
                    ):
                        result = reader_fn(target)
                    elapsed = time.monotonic() - start
                    self.assertIsNone(result, f"{reader_name} failed to reject TOCTOU {swap_kind}")
                    self.assertTrue(swapped["done"])
                    self.assertLess(elapsed, 0.5)

    def test_telemetry_readers_enforce_size_caps_concurrent_growth_and_utf8_errors(self) -> None:
        now = parse_utc_iso("2026-12-18T12:35:00Z")
        assert now is not None

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Oversized JSON files (> DEFAULT_MAX_JSON_READ_BYTES) are rejected
            oversized_status = root / "oversized_status.json"
            oversized_decode = root / "oversized_decode.json"
            pad = " " * (DEFAULT_MAX_JSON_READ_BYTES + 1024)
            oversized_status.write_text(
                json.dumps(
                    {
                        "ts": now - 1.0,
                        "utc_time": "2026-12-18T12:34:59Z",
                        "state": STATE_LIVE_USB_NMEA,
                        "pad": pad,
                    }
                ),
                encoding="utf-8",
            )
            oversized_decode.write_text(
                json.dumps(
                    {
                        "qc_offset": 0.25,
                        "qc_timescale": "utc",
                        "pad": pad,
                    }
                ),
                encoding="utf-8",
            )
            os.utime(oversized_decode, (now - 2.0, now - 2.0))
            self.assertIsNone(read_gnss_status_file(oversized_status, now_ts=now))
            self.assertIsNone(read_modem_qc_offset(oversized_decode, now_ts=now))

            # 2. Malformed UTF-8 payloads return None without raising
            bad_utf8_status = root / "bad_utf8_status.json"
            bad_utf8_decode = root / "bad_utf8_decode.json"
            bad_utf8_status.write_bytes(b"\xff\xfe\xfd")
            bad_utf8_decode.write_bytes(b"\xff\xfe\xfd")
            self.assertIsNone(read_gnss_status_file(bad_utf8_status, now_ts=now))
            self.assertIsNone(read_modem_qc_offset(bad_utf8_decode, now_ts=now))

            # 3. Non-positive tail_bytes returns None
            jsonl_path = root / "gnss_lab.jsonl"
            valid_line = (
                json.dumps(
                    {
                        "ts": now - 2.0,
                        "utc_time": "2026-12-18T12:34:58.250000Z",
                        "state": STATE_LIVE_USB_NMEA,
                        "fix_valid": True,
                    }
                )
                + "\n"
            )
            jsonl_path.write_text(valid_line, encoding="utf-8")
            self.assertIsNone(read_gnss_jsonl_tail(jsonl_path, now_ts=now, tail_bytes=0))
            self.assertIsNone(read_gnss_jsonl_tail(jsonl_path, now_ts=now, tail_bytes=-1024))

            # 4. Post-stat concurrent JSONL growth is strictly bounded to tail_bytes
            growing_jsonl = root / "growing_gnss.jsonl"
            growing_jsonl.write_text(valid_line, encoding="utf-8")
            real_fstat = os.fstat
            grew = {"done": False}
            filler_chunk = (b'{"noise":"' + b"A" * 4080 + b'"}\n') * 128  # ~512 KiB appended after fstat

            def _append_after_fstat(fd: int) -> os.stat_result:
                res = real_fstat(fd)
                if not grew["done"]:
                    grew["done"] = True
                    with open(growing_jsonl, "ab") as fh:
                        fh.write(filler_chunk)
                return res

            with mock.patch(
                "deck.lab.chronometer.io_utils.os.fstat",
                side_effect=_append_after_fstat,
            ):
                tail_raw = read_regular_file_tail_bytes(growing_jsonl, tail_bytes=4096)
            self.assertIsNotNone(tail_raw)
            assert tail_raw is not None
            self.assertTrue(grew["done"])
            self.assertLessEqual(len(tail_raw), 4096)

            # Oversized tail_bytes argument is clamped to DEFAULT_MAX_JSON_READ_BYTES
            sample_clamped = read_gnss_jsonl_tail(
                jsonl_path,
                now_ts=now,
                max_age_s=30.0,
                tail_bytes=DEFAULT_MAX_JSON_READ_BYTES * 8,
            )
            self.assertIsNotNone(sample_clamped)
            assert sample_clamped is not None
            self.assertAlmostEqual(sample_clamped.offset_s, 0.25, places=3)

    def test_rtc_probes_reject_fifo_and_regular_files_and_allow_chr_symlink(self) -> None:
        ioctl_called = {"count": 0}
        valid_rtc_raw = struct.pack(RTC_TIME_STRUCT_FMT, 0, 0, 12, 18, 11, 126, 5, 351, 0)

        def fake_ioctl(_fd: int, _req: int, buf: bytearray, _mutate: bool) -> int:
            ioctl_called["count"] += 1
            buf[:] = valid_rtc_raw
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Writable regular file must not be reported as readable/writable RTC hardware
            regular_file = root / "regular_rtc"
            regular_file.write_bytes(b"not-a-device")
            read_reg = read_rtc_time(regular_file, ioctl_fn=fake_ioctl)
            self.assertFalse(read_reg["ok"])
            self.assertEqual(read_reg["errno"], errno.ENOTTY)
            self.assertEqual(read_reg["errno_name"], "ENOTTY")
            self.assertEqual(ioctl_called["count"], 0)

            probe_reg = probe_rtc(regular_file, ioctl_fn=fake_ioctl)
            self.assertTrue(probe_reg["exists"])
            self.assertFalse(probe_reg["read_ok"])
            self.assertEqual(probe_reg["read_errno"], errno.ENOTTY)
            self.assertEqual(probe_reg["read_errno_name"], "ENOTTY")
            self.assertFalse(probe_reg["write_ok"])
            self.assertEqual(probe_reg["write_errno"], errno.ENOTTY)
            self.assertEqual(probe_reg["write_errno_name"], "ENOTTY")
            self.assertEqual(ioctl_called["count"], 0)

            # 2. FIFO must not block read_rtc_time(), probe_rtc(), or run_chronometer()
            fifo_rtc = root / "rtc_fifo"
            os.mkfifo(fifo_rtc)

            start = time.monotonic()
            read_fifo = read_rtc_time(fifo_rtc, ioctl_fn=fake_ioctl)
            self.assertLess(time.monotonic() - start, 0.5)
            self.assertFalse(read_fifo["ok"])
            self.assertEqual(read_fifo["errno"], errno.ENOTTY)
            self.assertEqual(read_fifo["errno_name"], "ENOTTY")
            self.assertEqual(ioctl_called["count"], 0)

            start = time.monotonic()
            probe_fifo = probe_rtc(fifo_rtc, ioctl_fn=fake_ioctl)
            self.assertLess(time.monotonic() - start, 0.5)
            self.assertTrue(probe_fifo["exists"])
            self.assertFalse(probe_fifo["read_ok"])
            self.assertEqual(probe_fifo["read_errno"], errno.ENOTTY)
            self.assertFalse(probe_fifo["write_ok"])
            self.assertIn(probe_fifo["write_errno"], (errno.ENOTTY, errno.ENXIO))
            self.assertEqual(ioctl_called["count"], 0)

            out_dir = root / "chronometer_out"
            start = time.monotonic()
            run_chronometer(
                out_dir=out_dir,
                env={ENV_OPT_IN: "1"},
                rtc_path=fifo_rtc,
                gnss_status_path=root / "missing_gnss.json",
                gnss_jsonl_path=root / "missing_gnss.jsonl",
                decode_state_path=root / "missing_decode.json",
                interval_s=0.01,
                max_iterations=1,
            )
            self.assertLess(time.monotonic() - start, 1.5)
            caps_doc = json.loads((out_dir / "capabilities.json").read_text(encoding="utf-8"))
            self.assertFalse(caps_doc["rtc"]["read_ok"])
            self.assertEqual(caps_doc["rtc"]["read_errno"], errno.ENOTTY)
            self.assertFalse(caps_doc["rtc"]["write_ok"])
            self.assertIn(caps_doc["rtc"]["write_errno"], (errno.ENOTTY, errno.ENXIO))

            # 3. Symlink pointing to a character device (/dev/null) remains valid
            rtc_symlink = root / "rtc"
            rtc_symlink.symlink_to("/dev/null")

            probe_link = probe_rtc(rtc_symlink, ioctl_fn=fake_ioctl)
            self.assertTrue(probe_link["exists"])
            self.assertTrue(probe_link["read_ok"])
            self.assertEqual(probe_link["read_errno"], 0)
            self.assertEqual(probe_link["rtc_utc"], "2026-12-18T12:00:00Z")
            self.assertTrue(probe_link["write_ok"])
            self.assertEqual(probe_link["write_errno"], 0)
            self.assertIsNone(probe_link["write_errno_name"])
            self.assertEqual(ioctl_called["count"], 1)

            probe_link_real = probe_rtc(rtc_symlink)
            self.assertTrue(probe_link_real["exists"])
            self.assertFalse(probe_link_real["read_ok"])
            self.assertIn(probe_link_real["read_errno"], (errno.ENOTTY, errno.EINVAL))
            self.assertTrue(probe_link_real["write_ok"])
            self.assertEqual(probe_link_real["write_errno"], 0)

    def test_proc_capabilities_probe_nonblocking_type_symlink_and_size_cap(self) -> None:
        # 1. Real /proc/self/status (symlink parent /proc/self, st_size == 0 procfs file) works
        if Path("/proc/self/status").exists():
            real_proc = probe_proc_capabilities("/proc/self/status")
            self.assertTrue(real_proc["ok"])
            self.assertEqual(real_proc["errno"], 0)
            self.assertIsNotNone(real_proc["cap_eff_hex"])

        mask_both = (1 << CAP_SYS_TIME) | (1 << CAP_NET_BIND_SERVICE)
        valid_status = (
            f"Name:\tpython3\n"
            f"CapEff:\t{mask_both:016x}\n"
            f"CapPrm:\t{mask_both:016x}\n"
            f"CapBnd:\t{mask_both:016x}\n"
            f"Seccomp:\t2\n"
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 2. FIFO must not block and returns EINVAL
            fifo_status = root / "status_fifo"
            os.mkfifo(fifo_status)
            start = time.monotonic()
            res_fifo = probe_proc_capabilities(fifo_status)
            self.assertLess(time.monotonic() - start, 0.5)
            self.assertFalse(res_fifo["ok"])
            self.assertEqual(res_fifo["errno"], errno.EINVAL)
            self.assertEqual(res_fifo["errno_name"], "EINVAL")

            # 3. Symlink leaf is rejected with ELOOP
            real_file = root / "real_status"
            real_file.write_text(valid_status, encoding="utf-8")
            link_status = root / "link_status"
            link_status.symlink_to(real_file)
            res_link = probe_proc_capabilities(link_status)
            self.assertFalse(res_link["ok"])
            self.assertEqual(res_link["errno"], errno.ELOOP)
            self.assertEqual(res_link["errno_name"], "ELOOP")

            # 4. Oversized file (> MAX_PROC_STATUS_BYTES) returns EFBIG
            oversized = root / "oversized_status"
            pad_len = MAX_PROC_STATUS_BYTES - len(valid_status.encode("utf-8")) + 1
            oversized.write_text(valid_status + ("#" * pad_len), encoding="utf-8")
            res_big = probe_proc_capabilities(oversized)
            self.assertFalse(res_big["ok"])
            self.assertEqual(res_big["errno"], errno.EFBIG)
            self.assertEqual(res_big["errno_name"], "EFBIG")

            # 5. Exact MAX_PROC_STATUS_BYTES file succeeds
            exact_cap = root / "exact_cap_status"
            exact_pad = MAX_PROC_STATUS_BYTES - len(valid_status.encode("utf-8"))
            exact_cap.write_text(valid_status + ("#" * exact_pad), encoding="utf-8")
            res_exact = probe_proc_capabilities(exact_cap)
            self.assertTrue(res_exact["ok"])
            self.assertEqual(res_exact["errno"], 0)
            self.assertTrue(res_exact["cap_sys_time"])
            self.assertTrue(res_exact["cap_net_bind_service"])

            # 6. Missing file preserves ENOENT
            res_missing = probe_proc_capabilities(root / "does_not_exist")
            self.assertFalse(res_missing["ok"])
            self.assertEqual(res_missing["errno"], errno.ENOENT)
            self.assertEqual(res_missing["errno_name"], "ENOENT")

    def test_clock_discipline_pll_constants_rate_limit_and_source_timeconst(self) -> None:
        self.assertEqual(STA_PLL, 0x0001)
        self.assertEqual(STA_UNSYNC, 0x0040)
        self.assertEqual(ADJ_TIMECONST, 0x0020)
        self.assertEqual(PLL_MODES, ADJ_OFFSET | ADJ_MICRO | ADJ_STATUS | ADJ_TIMECONST)
        self.assertLess(DEFAULT_PLL_TIME_CONST_GNSS, DEFAULT_PLL_TIME_CONST_SECONDARY)

        caps_ok = {
            "can_discipline": True,
            "clock_adjtime": {"supported": True},
            "adjtimex": {"supported": True},
        }
        mono_now = [1000.0]
        libc_ok = _FakeLibc(rc=0, freq=131072)
        d = ClockDiscipliner(
            apply_enabled=True,
            capabilities=caps_ok,
            libc=libc_ok,
            monotonic_fn=lambda: mono_now[0],
            min_update_interval_s=16.0,
            secondary_min_update_interval_s=32.0,
            allow_secondary_discipline=True,
        )

        # 1. Fresh Stratum 1 GNSS sample arms STA_PLL with GNSS time constant
        gnss_1 = TimeSample(
            source="gnss_status",
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            ref_epoch=1766061300.12,
            local_ts=1766061300.0,
            offset_s=0.12,
            utc_time="2026-12-18T12:35:00.120000Z",
        )
        st1 = d.apply(gnss_1)
        self.assertEqual(st1["mode"], "slew")
        self.assertEqual(st1["applied_count"], 1)
        self.assertTrue(st1["pll_armed"])
        self.assertEqual(st1["time_constant"], DEFAULT_PLL_TIME_CONST_GNSS)
        self.assertEqual(st1["freq"], 131072)
        self.assertEqual(st1["status"], STA_PLL)
        self.assertEqual(len(libc_ok.call_details), 1)
        self.assertEqual(libc_ok.call_details[0]["modes"], PLL_MODES)
        self.assertEqual(libc_ok.call_details[0]["status"], STA_PLL)
        self.assertEqual(libc_ok.call_details[0]["offset"], 120_000)
        self.assertEqual(libc_ok.call_details[0]["constant"], DEFAULT_PLL_TIME_CONST_GNSS)

        # 2. Distinct GNSS sample arriving before min_update_interval_s is rate-limited
        mono_now[0] += 5.0
        gnss_2 = TimeSample(
            source="gnss_status",
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            ref_epoch=1766061305.08,
            local_ts=1766061305.0,
            offset_s=0.08,
            utc_time="2026-12-18T12:35:05.080000Z",
        )
        st2 = d.apply(gnss_2)
        self.assertEqual(st2["last_action"], "rate_limited_noop")
        self.assertEqual(st2["applied_count"], 1)
        self.assertEqual(st2["last_slew_us"], 0)
        pll_calls = [c for c in libc_ok.call_details if c["modes"] == PLL_MODES]
        self.assertEqual(len(pll_calls), 1)

        # 3. Secondary modem_qc sample (when enabled) requires longer spacing and uses higher tx.constant
        mono_now[0] += 15.0  # 20s since gnss_1 -> < secondary_min_update_interval_s=32s
        modem_1 = TimeSample(
            source="modem_qc",
            state=STATE_LIVE_MODEM_QC,
            stratum=MODEM_QC_STRATUM,
            ref_id="LTE",
            ref_epoch=1766061320.2,
            local_ts=1766061320.0,
            offset_s=0.2,
            utc_time="2026-12-18T12:35:20.200000Z",
            metadata={"qc_offset_ts": 1766061319.0, "qc_timescale": "utc"},
        )
        st3 = d.apply(modem_1)
        self.assertEqual(st3["last_action"], "rate_limited_noop")
        self.assertEqual(st3["applied_count"], 1)

        mono_now[0] += 15.0  # 35s since gnss_1 -> >= 32s
        libc_ok.freq = 98304
        st4 = d.apply(modem_1)
        self.assertEqual(st4["applied_count"], 2)
        self.assertEqual(st4["time_constant"], DEFAULT_PLL_TIME_CONST_SECONDARY)
        self.assertEqual(st4["freq"], 98304)
        self.assertEqual(st4["status"], STA_PLL)
        pll_calls = [c for c in libc_ok.call_details if c["modes"] == PLL_MODES]
        self.assertEqual(len(pll_calls), 2)
        self.assertEqual(pll_calls[1]["status"], STA_PLL)
        self.assertEqual(pll_calls[1]["constant"], DEFAULT_PLL_TIME_CONST_SECONDARY)
        self.assertEqual(pll_calls[1]["offset"], 200_000)

    def test_clock_discipline_disarm_on_standby_shutdown_and_readonly_skip(self) -> None:
        caps_ok = {
            "can_discipline": True,
            "clock_adjtime": {"supported": True},
            "adjtimex": {"supported": True},
        }
        gnss_sample = TimeSample(
            source="gnss_status",
            state=STATE_LIVE_GNSS,
            stratum=1,
            ref_id="GNSS",
            ref_epoch=1766061300.1,
            local_ts=1766061300.0,
            offset_s=0.1,
            utc_time="2026-12-18T12:35:00.100000Z",
        )

        # 1. STANDBY transition disarms STA_PLL and sets STA_UNSYNC once (no spam on repeat)
        libc_ok = _FakeLibc(rc=0, freq=32768)
        d = ClockDiscipliner(apply_enabled=True, capabilities=caps_ok, libc=libc_ok)
        st_live = d.apply(gnss_sample)
        self.assertTrue(st_live["pll_armed"])
        self.assertEqual(st_live["disarm_count"], 0)

        st_standby_1 = d.apply(None)
        self.assertFalse(st_standby_1["pll_armed"])
        self.assertEqual(st_standby_1["disarm_count"], 1)
        self.assertEqual(st_standby_1["status"], STA_UNSYNC)
        self.assertEqual(st_standby_1["status"] & STA_PLL, 0)
        disarm_calls = [c for c in libc_ok.call_details if c["modes"] == ADJ_STATUS]
        self.assertEqual(len(disarm_calls), 1)
        self.assertEqual(disarm_calls[0]["status"], STA_UNSYNC)

        st_standby_2 = d.apply(None)
        self.assertEqual(st_standby_2["disarm_count"], 1)
        disarm_calls = [c for c in libc_ok.call_details if c["modes"] == ADJ_STATUS]
        self.assertEqual(len(disarm_calls), 1)

        # 2. disarm() skips syscalls when read-only or eperm_latched
        libc_ro = _FakeLibc(rc=0)
        d_ro = ClockDiscipliner(apply_enabled=False, capabilities=caps_ok, libc=libc_ro)
        d_ro.disarm(force=True)
        self.assertEqual(len(libc_ro.call_details), 0)

        libc_eperm = _FakeLibc(rc=-1, err=errno.EPERM)
        d_eperm = ClockDiscipliner(apply_enabled=True, capabilities=caps_ok, libc=libc_eperm)
        d_eperm.apply(gnss_sample)
        self.assertTrue(d_eperm.eperm_latched)
        calls_after_eperm = len(libc_eperm.call_details)
        d_eperm.disarm(force=True)
        self.assertEqual(len(libc_eperm.call_details), calls_after_eperm)

        # 3. run_chronometer calls discipliner.disarm() inside its finally block on shutdown
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out_dir = root / "out"
            disarm_spy = mock.Mock(wraps=ClockDiscipliner.disarm)
            with mock.patch.object(ClockDiscipliner, "disarm", autospec=True, side_effect=disarm_spy) as patched_disarm:
                run_chronometer(
                    out_dir=out_dir,
                    gnss_status_path=root / "missing_gnss.json",
                    gnss_jsonl_path=root / "missing_gnss.jsonl",
                    decode_state_path=root / "missing_decode.json",
                    rtc_path=root / "missing_rtc0",
                    env={ENV_OPT_IN: "1"},
                    max_iterations=1,
                )
                self.assertGreaterEqual(patched_disarm.call_count, 1)


if __name__ == "__main__":
    unittest.main()
