"""Offline unit and protocol tests for deck/lab/chronometer/."""

from __future__ import annotations

import ctypes
import errno
import json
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

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab.chronometer import (
    CAP_NET_BIND_SERVICE,
    CAP_SYS_TIME,
    DEFAULT_GNSS_OUT_DIR,
    DEFAULT_OUT_DIR,
    ENV_OPT_IN,
    STATE_LIVE_GNSS,
    STATE_LIVE_MODEM_QC,
    STATE_STANDBY,
    STATE_STANDBY_LOCK_CONTENTION,
    STATE_STANDBY_OPT_IN_DISABLED,
)
from deck.lab.runtime import ENV_RUNTIME_ROOT, LabInstanceLock
from deck.lab.chronometer.capabilities import (
    RTC_TIME_STRUCT_FMT,
    decode_rtc_time_bytes,
    parse_proc_status_capabilities,
    probe_adjtimex,
    probe_clock_adjtime,
    probe_rtc,
    run_capability_probe,
)
from deck.lab.chronometer.discipline import ClockDiscipliner
from deck.lab.chronometer.io_utils import (
    acquire_exclusive_lock,
    append_jsonl_bounded,
    parse_utc_iso,
    release_exclusive_lock,
    write_json_atomic,
)
from deck.lab.chronometer.ntp_server import (
    LanNtpServer,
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
    unix_to_ntp_ts,
    validate_lan_bind_address,
)
from deck.lab.chronometer.probe import run_chronometer
from deck.lab.chronometer.sources import (
    ChronometerFusion,
    RtcDriftMonitor,
    TimeSample,
    ingest_gnss_stream_bytes,
    ingest_nmea_rmc,
    ingest_ubx_nav_pvt,
    read_gnss_jsonl_tail,
    read_gnss_status_file,
    read_modem_qc_offset,
)
from deck.lab.gnss_probe import STATE_LIVE_USB_NMEA, STATE_STANDBY_NO_FIX
from deck.lab.gnss_probe.nmea_capture import (
    UBX_CLASS_NAV,
    UBX_ID_NAV_PVT,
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


class _FakeLibc:
    """Deterministic libc stub for testing adjtimex/clock_adjtime and EPERM."""

    def __init__(self, rc: int = 0, err: int = 0) -> None:
        self.rc = rc
        self.err = err
        self.calls: list[tuple[str, int, int]] = []

    def adjtimex(self, tx_ptr: Any) -> int:
        tx = tx_ptr._obj
        self.calls.append(("adjtimex", int(tx.modes), int(tx.offset)))
        if self.rc < 0:
            ctypes.set_errno(self.err)
        else:
            tx.tick = 10000
            tx.freq = 0
        return self.rc

    def clock_adjtime(self, clock_id: Any, tx_ptr: Any) -> int:
        tx = tx_ptr._obj
        self.calls.append(("clock_adjtime", int(tx.modes), int(tx.offset)))
        if self.rc < 0:
            ctypes.set_errno(self.err)
        else:
            tx.tick = 10000
            tx.freq = 0
        return self.rc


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

        # Simulate RTC drifting +1 second over 100 seconds (+10000 ppm)
        readings = [
            struct.pack(RTC_TIME_STRUCT_FMT, 0, 0, 12, 18, 11, 126, 5, 351, 0),
            struct.pack(RTC_TIME_STRUCT_FMT, 41, 1, 12, 18, 11, 126, 5, 351, 0),  # +101s
        ]
        idx = {"i": 0}

        def fake_ioctl(_fd: int, _req: int, buf: bytearray, _mutate: bool) -> int:
            buf[:] = readings[idx["i"]]
            idx["i"] += 1
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            fake_rtc = Path(tmp) / "rtc0"
            fake_rtc.write_bytes(b"")
            mon = RtcDriftMonitor(rtc_path=fake_rtc, ioctl_fn=fake_ioctl)
            s1 = mon.sample(local_ts=epoch)
            self.assertTrue(s1["available"])
            self.assertAlmostEqual(s1["rtc_offset_s"], 0.0, places=3)
            self.assertIsNone(s1["rtc_drift_ppm"])

            s2 = mon.sample(local_ts=epoch + 100.0)
            self.assertTrue(s2["available"])
            self.assertAlmostEqual(s2["rtc_offset_s"], 1.0, places=3)
            self.assertAlmostEqual(s2["rtc_drift_ppm"], 10000.0, places=1)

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

            # 2. Modem decode_state.json present & fresh -> LIVE_MODEM_QC (stratum 2)
            write_json_atomic(decode_state, {"qc_offset": -1.3, "offsets": {}})
            os.utime(decode_state, (now - 5.0, now - 5.0))
            res1 = fusion.poll(now_ts=now)
            self.assertEqual(res1["state"], STATE_LIVE_MODEM_QC)
            self.assertEqual(res1["active_source"], "modem_qc")
            self.assertEqual(res1["stratum"], 2)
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
            self.assertEqual(res3["stratum"], 2)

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

    def test_rotating_jsonl_writer_bounds_and_archives(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            jsonl = Path(tmp) / "chronometer_lab.jsonl"
            with self.assertRaises(ValueError):
                append_jsonl_bounded(jsonl, {"seq": 0}, max_bytes=250, max_backups=2)

            rotated1 = append_jsonl_bounded(
                jsonl, {"seq": 1, "pad": "x" * 180}, max_bytes=256, max_backups=2
            )
            self.assertFalse(rotated1)
            rotated2 = append_jsonl_bounded(
                jsonl, {"seq": 2, "pad": "y" * 180}, max_bytes=256, max_backups=2
            )
            self.assertTrue(rotated2)
            self.assertTrue(Path(f"{jsonl}.1").is_file())
            rotated3 = append_jsonl_bounded(
                jsonl, {"seq": 3, "pad": "z" * 180}, max_bytes=256, max_backups=2
            )
            self.assertTrue(rotated3)
            self.assertTrue(Path(f"{jsonl}.1").is_file())
            self.assertTrue(Path(f"{jsonl}.2").is_file())
            self.assertFalse(Path(f"{jsonl}.3").is_file())
            lines = jsonl.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["seq"], 3)

    def test_lab_instance_lock_contention_and_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            lock_path = out_dir / "chronometer.lock"
            ext_lock = LabInstanceLock(lock_path)
            res = ext_lock.try_acquire()
            self.assertTrue(res.acquired)
            try:
                contended = run_chronometer(
                    out_dir=out_dir,
                    gnss_status_path=Path(tmp) / "missing_gnss.json",
                    gnss_jsonl_path=Path(tmp) / "missing_gnss.jsonl",
                    decode_state_path=Path(tmp) / "missing_decode.json",
                    rtc_path=Path(tmp) / "missing_rtc0",
                    env={ENV_OPT_IN: "1"},
                    max_iterations=1,
                )
                self.assertEqual(contended["state"], STATE_STANDBY_LOCK_CONTENTION)
                self.assertEqual(contended["stratum"], 16)
                self.assertIsNone(contended["offset_s"])
            finally:
                ext_lock.release()

            acquired = run_chronometer(
                out_dir=out_dir,
                gnss_status_path=Path(tmp) / "missing_gnss.json",
                gnss_jsonl_path=Path(tmp) / "missing_gnss.jsonl",
                decode_state_path=Path(tmp) / "missing_decode.json",
                rtc_path=Path(tmp) / "missing_rtc0",
                env={ENV_OPT_IN: "1"},
                max_iterations=1,
            )
            self.assertEqual(acquired["state"], STATE_STANDBY)
            self.assertIsNotNone(acquired["capabilities"])

    def test_runtime_root_resolution_and_repo_isolation(self) -> None:
        # Default paths must point outside the git repository checkout
        self.assertNotIn(str(REPO_ROOT), str(DEFAULT_OUT_DIR))
        self.assertNotIn(str(REPO_ROOT), str(DEFAULT_GNSS_OUT_DIR))

        with tempfile.TemporaryDirectory() as tmp:
            runtime_root = Path(tmp) / "lab_runtime"
            gnss_dir = runtime_root / "gnss_probe"
            gnss_status = gnss_dir / "status.json"
            now = time.time()
            write_json_atomic(
                gnss_status,
                {
                    "ts": now - 1.0,
                    "utc_time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 0.5)),
                    "state": STATE_LIVE_USB_NMEA,
                    "sats": 9,
                },
            )

            env = {ENV_OPT_IN: "1", ENV_RUNTIME_ROOT: str(runtime_root)}

            # Default ChronometerFusion resolves live gnss_probe output via DECK_LAB_RUNTIME_ROOT
            fusion = ChronometerFusion(
                decode_state_path=Path(tmp) / "missing_decode.json",
                rtc_path=Path(tmp) / "missing_rtc0",
                env=env,
            )
            self.assertEqual(fusion.gnss_status_path, gnss_status)
            polled = fusion.poll()
            self.assertEqual(polled["state"], STATE_LIVE_GNSS)
            self.assertEqual(polled["active_source"], "gnss_status")
            self.assertEqual(polled["stratum"], 1)

            # Default run_chronometer ingests live GNSS and writes under runtime_root/chronometer
            snap = run_chronometer(
                decode_state_path=Path(tmp) / "missing_decode.json",
                rtc_path=Path(tmp) / "missing_rtc0",
                env=env,
                max_iterations=1,
            )
            self.assertEqual(snap["state"], STATE_LIVE_GNSS)
            self.assertEqual(snap["stratum"], 1)
            self.assertEqual(snap["active_source"], "gnss_status")
            chrono_dir = runtime_root / "chronometer"
            self.assertTrue((chrono_dir / "status.json").is_file())
            self.assertTrue((chrono_dir / "capabilities.json").is_file())
            self.assertTrue((chrono_dir / "chronometer_lab.jsonl").is_file())
            self.assertFalse((REPO_ROOT / "deck" / "lab" / "chronometer" / "out").exists())

            # CLI with no path flags honors DECK_LAB_RUNTIME_ROOT
            cli_env = dict(os.environ)
            cli_env[ENV_OPT_IN] = "1"
            cli_env[ENV_RUNTIME_ROOT] = str(runtime_root)
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "deck.lab.chronometer.probe",
                    "--once",
                    "--json",
                ],
                cwd=str(REPO_ROOT),
                env=cli_env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            cli_payload = json.loads(proc.stdout)
            self.assertEqual(cli_payload["state"], STATE_LIVE_GNSS)
            self.assertEqual(cli_payload["stratum"], 1)

    def test_rtc_drift_monitor_immune_to_wall_steps_and_reanchors_on_rtc_jump(self) -> None:
        base_epoch = parse_utc_iso("2026-12-18T12:00:00Z")
        assert base_epoch is not None

        def pack_epoch(ep: float) -> bytes:
            tm = time.gmtime(ep)
            return struct.pack(
                RTC_TIME_STRUCT_FMT,
                tm.tm_sec,
                tm.tm_min,
                tm.tm_hour,
                tm.tm_mday,
                tm.tm_mon - 1,
                tm.tm_year - 1900,
                tm.tm_wday,
                tm.tm_yday - 1,
                0,
            )

        # Ideal RTC advances strictly with monotonic time: 0, +10, +20, +30, +40s,
        # then jumps implausibly by +600s, then advances +0.5s, then +2.0s.
        rtc_epochs = [
            base_epoch,
            base_epoch + 10.0,
            base_epoch + 20.0,
            base_epoch + 30.0,
            base_epoch + 40.0,
            base_epoch + 642.0,  # implausible +600s jump over 2s mono
            base_epoch + 642.0,  # +0.5s mono (still < 1.0s since re-anchor)
            base_epoch + 644.0,  # +2.0s mono since re-anchor
        ]
        idx = {"i": 0}

        def fake_ioctl(_fd: int, _req: int, buf: bytearray, _mutate: bool) -> int:
            buf[:] = pack_epoch(rtc_epochs[idx["i"]])
            idx["i"] += 1
            return 0

        with tempfile.TemporaryDirectory() as tmp:
            fake_rtc = Path(tmp) / "rtc0"
            fake_rtc.write_bytes(b"")
            mon = RtcDriftMonitor(rtc_path=fake_rtc, ioctl_fn=fake_ioctl)

            # 0. Initial sample (1970 boot wall clock!)
            r0 = mon.sample(local_ts=10.0, monotonic_ts=100.0)
            self.assertIsNone(r0["rtc_drift_ppm"])

            # 1. 1970 -> 2026 boot step on CLOCK_REALTIME (+10s monotonic)
            r1 = mon.sample(local_ts=base_epoch + 10.0, monotonic_ts=110.0)
            self.assertAlmostEqual(r1["rtc_offset_s"], 0.0, places=3)
            self.assertAlmostEqual(r1["rtc_drift_ppm"], 0.0, places=3)

            # 2. +300s forward wall-clock step (+20s monotonic)
            r2 = mon.sample(local_ts=base_epoch + 320.0, monotonic_ts=120.0)
            self.assertAlmostEqual(r2["rtc_offset_s"], -300.0, places=3)
            self.assertAlmostEqual(r2["rtc_drift_ppm"], 0.0, places=3)

            # 3. -30s backward wall-clock step (+30s monotonic)
            r3 = mon.sample(local_ts=base_epoch + 300.0, monotonic_ts=130.0)
            self.assertAlmostEqual(r3["rtc_offset_s"], -270.0, places=3)
            self.assertAlmostEqual(r3["rtc_drift_ppm"], 0.0, places=3)

            # 4. Normal tick (+40s monotonic)
            r4 = mon.sample(local_ts=base_epoch + 310.0, monotonic_ts=140.0)
            self.assertAlmostEqual(r4["rtc_drift_ppm"], 0.0, places=3)

            # 5. Implausible RTC jump (+600s over 2s mono) -> re-anchor, drift=None
            r5 = mon.sample(local_ts=base_epoch + 312.0, monotonic_ts=142.0)
            self.assertIsNone(r5["rtc_drift_ppm"])

            # 6. Only 0.5s monotonic since re-anchor -> drift still None
            r6 = mon.sample(local_ts=base_epoch + 312.5, monotonic_ts=142.5)
            self.assertIsNone(r6["rtc_drift_ppm"])

            # 7. 2.0s monotonic since re-anchor -> valid drift resumes (0.0 ppm)
            r7 = mon.sample(local_ts=base_epoch + 314.0, monotonic_ts=144.0)
            self.assertAlmostEqual(r7["rtc_drift_ppm"], 0.0, places=3)

    def test_chronometer_fusion_survives_clock_steps(self) -> None:
        base_epoch = parse_utc_iso("2026-12-18T12:34:56Z")
        assert base_epoch is not None
        rmc = make_nmea("GPRMC,123456.00,A,3746.4940,N,12225.1640,W,0.10,90.0,181226,,,A")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            gnss_status = root / "gnss_status.json"
            gnss_jsonl = root / "gnss_lab.jsonl"
            decode_state = root / "decode_state.json"
            missing_rtc = root / "no_rtc0"

            # A. Live NMEA sample across 1970 boot step, +300s step, and -30s step
            fusion_live = ChronometerFusion(
                gnss_status_path=gnss_status,
                gnss_jsonl_path=gnss_jsonl,
                decode_state_path=decode_state,
                rtc_path=missing_rtc,
                max_gnss_age_s=30.0,
            )
            # Ingest while wall clock is at 1970 epoch (t=10.0)
            fusion_live.feed_nmea_sentence(rmc, local_ts=10.0, monotonic_ts=100.0)
            p0 = fusion_live.poll(now_ts=10.0, monotonic_ts=100.0)
            self.assertEqual(p0["state"], STATE_LIVE_GNSS)

            # 1970 -> 2026 boot step 2 monotonic seconds later
            p1 = fusion_live.poll(now_ts=base_epoch + 2.0, monotonic_ts=102.0)
            self.assertEqual(p1["state"], STATE_LIVE_GNSS)
            self.assertTrue(p1["clock_step_detected"])
            self.assertAlmostEqual(p1["offset_s"], 0.0, places=3)
            self.assertAlmostEqual(p1["sample"].age_s, 2.0, places=3)

            # +300s forward step 2 monotonic seconds later
            p2 = fusion_live.poll(now_ts=base_epoch + 304.0, monotonic_ts=104.0)
            self.assertEqual(p2["state"], STATE_LIVE_GNSS)
            self.assertTrue(p2["clock_step_detected"])
            self.assertAlmostEqual(p2["clock_step_s"], 300.0, places=3)
            self.assertAlmostEqual(p2["offset_s"], -300.0, places=3)
            self.assertAlmostEqual(p2["sample"].age_s, 4.0, places=3)

            # -30s backward step 1 monotonic second later
            p3 = fusion_live.poll(now_ts=base_epoch + 275.0, monotonic_ts=105.0)
            self.assertEqual(p3["state"], STATE_LIVE_GNSS)
            self.assertTrue(p3["clock_step_detected"])
            self.assertAlmostEqual(p3["clock_step_s"], -30.0, places=3)
            self.assertAlmostEqual(p3["offset_s"], -270.0, places=3)
            self.assertAlmostEqual(p3["sample"].age_s, 5.0, places=3)

            # B. File-backed gnss_status.json and decode_state.json across +300s and -30s steps
            fusion_files = ChronometerFusion(
                gnss_status_path=gnss_status,
                gnss_jsonl_path=gnss_jsonl,
                decode_state_path=decode_state,
                rtc_path=missing_rtc,
                max_gnss_age_s=30.0,
                max_decode_state_age_s=120.0,
            )
            t0 = base_epoch + 10.0
            write_json_atomic(
                gnss_status,
                {
                    "ts": t0 - 2.0,
                    "utc_time": "2026-12-18T12:35:04.500000Z",  # base_epoch + 8.5 -> +0.5s offset
                    "state": STATE_LIVE_USB_NMEA,
                    "sats": 8,
                },
            )
            write_json_atomic(decode_state, {"qc_offset": -1.3, "offsets": {}})
            os.utime(decode_state, (t0 - 2.0, t0 - 2.0))

            f0 = fusion_files.poll(now_ts=t0, monotonic_ts=500.0)
            self.assertEqual(f0["state"], STATE_LIVE_GNSS)
            self.assertAlmostEqual(f0["offset_s"], 0.5, places=3)

            # +300s forward step 2s later: file not yet rewritten, sample remains fresh & adjusted
            f1 = fusion_files.poll(now_ts=t0 + 302.0, monotonic_ts=502.0)
            self.assertEqual(f1["state"], STATE_LIVE_GNSS)
            self.assertTrue(f1["clock_step_detected"])
            self.assertAlmostEqual(f1["offset_s"], -299.5, places=3)
            self.assertAlmostEqual(f1["sample"].age_s, 4.0, places=3)

            # -30s backward step 2s later: file still fresh & adjusted
            f2 = fusion_files.poll(now_ts=t0 + 274.0, monotonic_ts=504.0)
            self.assertEqual(f2["state"], STATE_LIVE_GNSS)
            self.assertTrue(f2["clock_step_detected"])
            self.assertAlmostEqual(f2["offset_s"], -269.5, places=3)
            self.assertAlmostEqual(f2["sample"].age_s, 6.0, places=3)

            # After 35 monotonic seconds without file update, GNSS expires to STANDBY
            # (decode_state was not observed before the step because GNSS had priority)
            f3 = fusion_files.poll(now_ts=t0 + 305.0, monotonic_ts=535.0)
            self.assertEqual(f3["state"], STATE_STANDBY)

            # Post-step GNSS file update re-anchors cleanly
            t_post = t0 + 306.0
            write_json_atomic(
                gnss_status,
                {
                    "ts": t_post - 0.5,
                    "utc_time": "2026-12-18T12:40:11.750000Z",  # t_post - 0.25 -> +0.25s offset
                    "state": STATE_LIVE_USB_NMEA,
                    "sats": 10,
                },
            )
            f4 = fusion_files.poll(now_ts=t_post, monotonic_ts=536.0)
            self.assertEqual(f4["state"], STATE_LIVE_GNSS)
            self.assertAlmostEqual(f4["offset_s"], 0.25, places=3)

            # C. File-backed modem decode_state.json survives +300s wall step when observed pre-step
            gnss_status.unlink()
            fusion_modem = ChronometerFusion(
                gnss_status_path=gnss_status,
                gnss_jsonl_path=gnss_jsonl,
                decode_state_path=decode_state,
                rtc_path=missing_rtc,
                max_gnss_age_s=30.0,
                max_decode_state_age_s=120.0,
            )
            os.utime(decode_state, (t0 - 2.0, t0 - 2.0))
            m0 = fusion_modem.poll(now_ts=t0, monotonic_ts=800.0)
            self.assertEqual(m0["state"], STATE_LIVE_MODEM_QC)
            self.assertAlmostEqual(m0["offset_s"], -1.3, places=3)

            m1 = fusion_modem.poll(now_ts=t0 + 302.0, monotonic_ts=802.0)
            self.assertEqual(m1["state"], STATE_LIVE_MODEM_QC)
            self.assertTrue(m1["clock_step_detected"])
            self.assertAlmostEqual(m1["offset_s"], -301.3, places=3)
            self.assertAlmostEqual(m1["sample"].age_s, 4.0, places=3)

            # Expires cleanly after max_decode_state_age_s monotonic seconds
            m2 = fusion_modem.poll(now_ts=t0 + 430.0, monotonic_ts=930.0)
            self.assertEqual(m2["state"], STATE_STANDBY)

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


if __name__ == "__main__":
    unittest.main()
