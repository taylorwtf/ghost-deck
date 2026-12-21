#!/usr/bin/env python3
"""Offline unit tests for deck/lab/wifi_monitor_probe.py."""

from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab import runtime, wifi_monitor_probe as wmp


def _mac_bytes(mac: str) -> bytes:
    return bytes(int(part, 16) for part in mac.split(":"))


def _build_radiotap(
    *,
    present_words: list[int],
    fields: bytes,
    version: int = 0,
    pad: int = 0,
    override_len: int | None = None,
) -> bytes:
    header_len = 4 + 4 * len(present_words) + len(fields)
    it_len = header_len if override_len is None else override_len
    out = bytearray(struct.pack("<BBH", version, pad, it_len))
    for word in present_words:
        out.extend(struct.pack("<I", word))
    out.extend(fields)
    return bytes(out)


def _build_beacon_frame(
    *,
    ta: str | None = None,
    bssid: str = "aa:bb:cc:dd:ee:01",
    tsft_us: int = 123456789,
    rate_mbps: float = 1.0,
    freq_mhz: int = 2437,
    signal_dbm: int = -54,
    noise_dbm: int | None = -92,
    antenna: int = 0,
) -> bytes:
    if ta is None:
        ta = bssid
    # Bits: 0=TSFT(8), 1=Flags(1), 2=Rate(1), 3=Channel(4), 5=dBmSig(1), [6=dBmNoise(1)], 11=Ant(1)
    present = (1 << 0) | (1 << 1) | (1 << 2) | (1 << 3) | (1 << 5) | (1 << 11)
    if noise_dbm is not None:
        present |= 1 << 6
    # Header before fields is 8 bytes (already 8-byte aligned for TSFT).
    fields = bytearray()
    fields.extend(struct.pack("<Q", tsft_us))             # offset 8..16
    fields.extend(struct.pack("<B", 0x00))                # offset 16 (Flags)
    fields.extend(struct.pack("<B", int(rate_mbps * 2)))  # offset 17 (Rate)
    # Channel requires 2-byte align; offset 18 is already 2-byte aligned.
    fields.extend(struct.pack("<HH", freq_mhz, 0x00A0))   # offset 18..22
    fields.extend(struct.pack("<b", signal_dbm))          # offset 22
    if noise_dbm is not None:
        fields.extend(struct.pack("<b", noise_dbm))       # offset 23
    fields.extend(struct.pack("<B", antenna))             # offset 23 or 24
    rt = _build_radiotap(present_words=[present], fields=bytes(fields))

    # 802.11 Management Beacon: version=0, type=0 (mgmt), subtype=8 (beacon) -> fc=0x0080
    fc = (0 << 0) | (0 << 2) | (8 << 4)
    dot11 = (
        struct.pack("<HH", fc, 0)
        + _mac_bytes("ff:ff:ff:ff:ff:ff")  # Addr1 (DA)
        + _mac_bytes(ta)                   # Addr2 (SA/TA)
        + _mac_bytes(bssid)                # Addr3 (BSSID)
        + struct.pack("<H", 0x0010)        # Seq Ctrl
    )
    return rt + dot11


def _build_data_frame(
    *,
    to_ds: bool,
    from_ds: bool,
    addr1: str,
    addr2: str,
    addr3: str,
    signal_dbm: int = -61,
    freq_mhz: int = 5180,
) -> bytes:
    present = (1 << 3) | (1 << 5)  # Channel + dBm signal
    fields = struct.pack("<HHb", freq_mhz, 0x0140, signal_dbm)
    rt = _build_radiotap(present_words=[present], fields=fields)
    fc = (2 << 2) | (0 << 4) | ((1 if to_ds else 0) << 8) | ((1 if from_ds else 0) << 9)
    dot11 = (
        struct.pack("<HH", fc, 0)
        + _mac_bytes(addr1)
        + _mac_bytes(addr2)
        + _mac_bytes(addr3)
        + struct.pack("<H", 0)
    )
    if to_ds and from_ds:
        dot11 += _mac_bytes("44:44:44:44:44:44")
    return rt + dot11


def _build_mgmt_frame(
    *,
    subtype: int,
    addr1: str,
    addr2: str,
    addr3: str,
    signal_dbm: int = -45,
    freq_mhz: int = 2437,
) -> bytes:
    present = (1 << 3) | (1 << 5)  # Channel + dBm signal
    fields = struct.pack("<HHb", freq_mhz, 0x00A0, signal_dbm)
    rt = _build_radiotap(present_words=[present], fields=fields)
    fc = (0 << 2) | (subtype << 4)
    dot11 = (
        struct.pack("<HH", fc, 0)
        + _mac_bytes(addr1)
        + _mac_bytes(addr2)
        + _mac_bytes(addr3)
        + struct.pack("<H", 0)
    )
    return rt + dot11


def _build_pspoll_frame(
    *,
    bssid: str,
    ta: str,
    signal_dbm: int = -35,
    freq_mhz: int = 2437,
) -> bytes:
    present = (1 << 3) | (1 << 5)  # Channel + dBm signal
    fields = struct.pack("<HHb", freq_mhz, 0x00A0, signal_dbm)
    rt = _build_radiotap(present_words=[present], fields=fields)
    fc = (1 << 2) | (10 << 4)
    dot11 = (
        struct.pack("<HH", fc, 0)
        + _mac_bytes(bssid)
        + _mac_bytes(ta)
    )
    return rt + dot11


class _FakePacketSource:
    """Deterministic in-memory packet source for offline tests."""

    def __init__(
        self,
        packets: list[tuple[float, bytes]],
        *,
        on_open: callable | None = None,
        on_recv: callable | None = None,
        raise_on_open: Exception | None = None,
    ) -> None:
        self._packets = list(packets)
        self._idx = 0
        self._on_open = on_open
        self._on_recv = on_recv
        self._raise_on_open = raise_on_open
        self.opened = False
        self.closed = False

    def open(self) -> None:
        if self._raise_on_open is not None:
            raise self._raise_on_open
        self.opened = True
        if self._on_open is not None:
            self._on_open()

    def recv(self, timeout_s: float = 0.05):
        if self._on_recv is not None:
            self._on_recv(self._idx)
        if self._idx < len(self._packets):
            item = self._packets[self._idx]
            self._idx += 1
            return item
        time.sleep(min(timeout_s, 0.02))
        return None

    def close(self) -> None:
        self.closed = True


class TestRadiotapAndDot11Parser(unittest.TestCase):
    def test_parse_beacon_radiotap_fields(self) -> None:
        pkt = _build_beacon_frame(
            ta="10:20:30:40:50:60",
            bssid="aa:bb:cc:dd:ee:ff",
            tsft_us=9876543210,
            rate_mbps=6.0,
            freq_mhz=2437,
            signal_dbm=-54,
            noise_dbm=-92,
            antenna=1,
        )
        frame = wmp.parse_radiotap_frame(pkt, ts=1750000000.25)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.ts, 1750000000.25)
        self.assertEqual(frame.tsft_us, 9876543210)
        self.assertEqual(frame.freq_mhz, 2437)
        self.assertEqual(frame.signal_dbm, -54)
        self.assertEqual(frame.noise_dbm, -92)
        self.assertEqual(frame.snr_db, 38)
        self.assertEqual(frame.rate_mbps, 6.0)
        self.assertEqual(frame.antenna, 1)
        self.assertEqual(frame.frame_type, 0)
        self.assertEqual(frame.frame_type_name, "mgmt")
        self.assertEqual(frame.frame_subtype, 8)
        self.assertEqual(frame.ta, "10:20:30:40:50:60")
        self.assertEqual(frame.bssid, "aa:bb:cc:dd:ee:ff")
        self.assertEqual(frame.frame_len, len(pkt))

    def test_parse_beacon_without_noise_leaves_noise_and_snr_none(self) -> None:
        pkt = _build_beacon_frame(noise_dbm=None, signal_dbm=-67)
        frame = wmp.parse_radiotap_frame(pkt, ts=100.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.signal_dbm, -67)
        self.assertIsNone(frame.noise_dbm)
        self.assertIsNone(frame.snr_db)

    def test_parse_data_frame_all_ds_combinations(self) -> None:
        a1 = "11:11:11:11:11:11"
        a2 = "22:22:22:22:22:22"
        a3 = "33:33:33:33:33:33"

        # IBSS: to_ds=0, from_ds=0 -> ta=a2, bssid=a3
        f_ibss = wmp.parse_radiotap_frame(
            _build_data_frame(to_ds=False, from_ds=False, addr1=a1, addr2=a2, addr3=a3),
            ts=1.0,
        )
        self.assertEqual(f_ibss.ta, a2)
        self.assertEqual(f_ibss.bssid, a3)

        # From-AP: to_ds=0, from_ds=1 -> ta=a2, bssid=a2
        f_from = wmp.parse_radiotap_frame(
            _build_data_frame(to_ds=False, from_ds=True, addr1=a1, addr2=a2, addr3=a3),
            ts=1.0,
        )
        self.assertEqual(f_from.ta, a2)
        self.assertEqual(f_from.bssid, a2)

        # To-AP: to_ds=1, from_ds=0 -> ta=a2, bssid=a1
        f_to = wmp.parse_radiotap_frame(
            _build_data_frame(to_ds=True, from_ds=False, addr1=a1, addr2=a2, addr3=a3),
            ts=1.0,
        )
        self.assertEqual(f_to.ta, a2)
        self.assertEqual(f_to.bssid, a1)

        # WDS: to_ds=1, from_ds=1 -> ta=a2, bssid=None
        f_wds = wmp.parse_radiotap_frame(
            _build_data_frame(to_ds=True, from_ds=True, addr1=a1, addr2=a2, addr3=a3),
            ts=1.0,
        )
        self.assertEqual(f_wds.ta, a2)
        self.assertIsNone(f_wds.bssid)

    def test_parse_control_frames_ack_rts_pspoll(self) -> None:
        rt = _build_radiotap(present_words=[1 << 5], fields=struct.pack("<b", -70))

        # ACK: type=1, subtype=13 -> 10 bytes (FC + Dur + RA)
        ack_fc = (1 << 2) | (13 << 4)
        ack = rt + struct.pack("<HH", ack_fc, 0) + _mac_bytes("aa:aa:aa:aa:aa:aa")
        f_ack = wmp.parse_radiotap_frame(ack, ts=1.0)
        self.assertEqual(f_ack.frame_type_name, "ctrl")
        self.assertEqual(f_ack.frame_subtype, 13)
        self.assertEqual(f_ack.ra, "aa:aa:aa:aa:aa:aa")
        self.assertIsNone(f_ack.ta)
        self.assertIsNone(f_ack.bssid)

        # RTS: type=1, subtype=11 -> 16 bytes (FC + Dur + RA + TA)
        rts_fc = (1 << 2) | (11 << 4)
        rts = (
            rt
            + struct.pack("<HH", rts_fc, 0)
            + _mac_bytes("aa:aa:aa:aa:aa:aa")
            + _mac_bytes("bb:bb:bb:bb:bb:bb")
        )
        f_rts = wmp.parse_radiotap_frame(rts, ts=1.0)
        self.assertEqual(f_rts.ta, "bb:bb:bb:bb:bb:bb")
        self.assertIsNone(f_rts.bssid)

        # PS-Poll: type=1, subtype=10 -> Addr1 is BSSID, Addr2 is TA
        psp_fc = (1 << 2) | (10 << 4)
        psp = (
            rt
            + struct.pack("<HH", psp_fc, 0)
            + _mac_bytes("cc:cc:cc:cc:cc:cc")
            + _mac_bytes("dd:dd:dd:dd:dd:dd")
        )
        f_psp = wmp.parse_radiotap_frame(psp, ts=1.0)
        self.assertEqual(f_psp.bssid, "cc:cc:cc:cc:cc:cc")
        self.assertEqual(f_psp.ta, "dd:dd:dd:dd:dd:dd")

    def test_extended_present_chain_mcs_and_vht_alignment(self) -> None:
        # Two it_present words (12 bytes total before fields):
        # word0: bit31 (ext), bit3 (Channel), bit5 (dBmSig), bit19 (MCS), bit21 (VHT)
        word0 = (1 << 31) | (1 << 3) | (1 << 5) | (1 << 19) | (1 << 21)
        word1 = 0x00000000
        # Offset after header+2 present words is 12:
        # Channel (align 2, size 4): 12..16
        # dBmSig (align 1, size 1): 16..17
        # MCS (align 1, size 3): 17..20 (known=0x07, flags=0x05 -> 40MHz + short GI, mcs=7)
        # VHT (align 2, size 12): 20..32 (known=0x0044 -> bw + short GI, flags=0x04, bw=4 -> 80MHz, user0=0x92 -> mcs=9, nss=2)
        fields = bytearray()
        fields.extend(struct.pack("<HH", 5220, 0x0140))
        fields.extend(struct.pack("<b", -48))
        fields.extend(struct.pack("<BBB", 0x07, 0x05, 7))
        fields.extend(struct.pack("<HBB4B", 0x0044, 0x04, 4, 0x92, 0, 0, 0))
        fields.extend(struct.pack("<BBH", 0, 0, 0))
        rt = _build_radiotap(present_words=[word0, word1], fields=bytes(fields))

        fc = (0 << 2) | (8 << 4)
        dot11 = (
            struct.pack("<HH", fc, 0)
            + _mac_bytes("ff:ff:ff:ff:ff:ff")
            + _mac_bytes("12:34:56:78:9a:bc")
            + _mac_bytes("12:34:56:78:9a:bc")
        )
        frame = wmp.parse_radiotap_frame(rt + dot11, ts=42.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.freq_mhz, 5220)
        self.assertEqual(frame.signal_dbm, -48)
        self.assertEqual(frame.mcs, {"known": 0x07, "index": 7, "bandwidth": "40", "short_gi": True})
        self.assertEqual(
            frame.vht,
            {"known": 0x0044, "bandwidth": "80", "short_gi": True, "nss": 2, "mcs": 9},
        )
        self.assertEqual(frame.bssid, "12:34:56:78:9a:bc")

    def test_unknown_radiotap_bit_stops_safely_and_keeps_dot11(self) -> None:
        # Bit 5 (dBm signal) + unknown bit 18 -> preserves signal_dbm and still parses dot11
        present = (1 << 5) | (1 << 18)
        rt = _build_radiotap(present_words=[present], fields=struct.pack("<b", -55) + b"\x00" * 7)
        fc = (0 << 2) | (8 << 4)
        dot11 = (
            struct.pack("<HH", fc, 0)
            + _mac_bytes("ff:ff:ff:ff:ff:ff")
            + _mac_bytes("aa:bb:cc:11:22:33")
            + _mac_bytes("aa:bb:cc:11:22:33")
        )
        frame = wmp.parse_radiotap_frame(rt + dot11, ts=5.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.signal_dbm, -55)
        self.assertEqual(frame.bssid, "aa:bb:cc:11:22:33")

    def test_malformed_and_truncated_packets_return_none(self) -> None:
        cases = [
            b"",
            b"\x00\x00\x08",  # shorter than 8 bytes
            struct.pack("<BBHI", 1, 0, 8, 0),  # unsupported radiotap version=1
            struct.pack("<BBHI", 0, 0, 4, 0),  # it_len < 8
            struct.pack("<BBHI", 0, 0, 64, 0),  # it_len > packet length
            struct.pack("<BBHI", 0, 0, 8, 0x80000000),  # truncated extended it_present
            struct.pack("<BBHI", 0, 0, 10, 1 << 0) + b"\x00\x00",  # TSFT needs 8 bytes, only 2 left
        ]
        for bad in cases:
            self.assertIsNone(wmp.parse_radiotap_frame(bad, ts=1.0))

        # Valid radiotap header with invalid 802.11 protocol version (ver=3)
        rt_only = struct.pack("<BBHI", 0, 0, 8, 0)
        bad_dot11 = struct.pack("<H", 0x0003)
        frame = wmp.parse_radiotap_frame(rt_only + bad_dot11, ts=1.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertIsNone(frame.bssid)
        self.assertIsNone(frame.frame_type)


class TestConModeLifecycleAndStandby(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="wifi_monitor_probe_test_")
        self.con_mode = os.path.join(self.tmpdir, "con_mode")
        self.lockfile = os.path.join(self.tmpdir, "probe.lock")
        self.state_file = os.path.join(self.tmpdir, "con_mode_state.json")
        self.jsonl_file = os.path.join(self.tmpdir, "capture.jsonl")

    def tearDown(self) -> None:
        try:
            if os.path.exists(self.con_mode):
                os.chmod(self.con_mode, 0o600)
        except OSError:
            pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_sysfs(self, val: str) -> None:
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write(val)

    def _read_sysfs(self) -> str:
        with open(self.con_mode, "r", encoding="utf-8") as fh:
            return fh.read().strip()

    def test_opt_in_required_without_flag(self) -> None:
        self._write_sysfs("0\n")
        res = wmp.run_capture(
            allow_monitor_mode=False,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
        )
        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], wmp.REASON_OPT_IN_REQUIRED)
        self.assertEqual(self._read_sysfs(), "0")

    def test_missing_sysfs_emits_standby_without_crashing(self) -> None:
        missing = os.path.join(self.tmpdir, "nonexistent_con_mode")
        res = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=1.0,
            con_mode_path=missing,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
        )
        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
        self.assertEqual(res["detail"], "missing")
        self.assertEqual(res["frames_parsed"], 0)

    def test_permission_denied_sysfs_emits_standby_without_crashing(self) -> None:
        self._write_sysfs("0\n")
        if os.geteuid() != 0:
            os.chmod(self.con_mode, 0o444)
            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=1.0,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
            )
            self.assertEqual(res["status"], wmp.STATUS_STANDBY)
            self.assertEqual(res["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
            self.assertEqual(res["detail"], "permission_denied")
            os.chmod(self.con_mode, 0o600)

        # Also test via patched os.access so the check works even if run as root.
        with mock.patch("os.access", return_value=False):
            res2 = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=1.0,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
            )
        self.assertEqual(res2["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res2["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
        self.assertEqual(res2["detail"], "permission_denied")

    def test_normal_exit_toggles_to_4_and_restores_prior_value(self) -> None:
        for prior in ("0", "2"):
            self._write_sysfs(f"{prior}\n")
            observed_during_capture: list[str] = []
            pkt1 = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-50, noise_dbm=-90)
            pkt2 = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-54, noise_dbm=-92)
            pkt3 = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:02", signal_dbm=-68, noise_dbm=None)

            source = _FakePacketSource(
                [
                    (1750000000.01, pkt1),
                    (1750000000.05, pkt2),
                    (1750000000.15, pkt3),
                ],
                on_open=lambda: observed_during_capture.append(self._read_sysfs()),
            )

            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.15,
                mode="binned",
                bin_ms=100,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
                packet_source=source,
                poll_timeout_s=0.02,
            )
            self.assertEqual(observed_during_capture, ["4"])
            self.assertEqual(self._read_sysfs(), prior)
            self.assertFalse(os.path.exists(self.state_file))
            self.assertEqual(res["status"], wmp.STATUS_LIVE)
            self.assertEqual(res["frames_parsed"], 3)
            self.assertEqual(res["bssid_count"], 2)
            self.assertTrue(res["restore"]["restored"])
            self.assertEqual(res["restore"]["verified_con_mode"], int(prior))
            self.assertTrue(source.closed)

    def test_con_mode_restored_on_raw_socket_open_error(self) -> None:
        self._write_sysfs("0\n")
        source = _FakePacketSource([], raise_on_open=PermissionError(1, "EPERM"))
        res = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=0.5,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            packet_source=source,
        )
        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], wmp.REASON_RAW_SOCKET_UNAVAILABLE)
        self.assertEqual(self._read_sysfs(), "0")
        self.assertTrue(res["restore"]["restored"])

    def test_con_mode_restored_on_in_process_sigterm(self) -> None:
        self._write_sysfs("0\n")
        observed_in_monitor: list[str] = []
        sent_sig = {"done": False}

        def _on_recv(idx: int) -> None:
            if not sent_sig["done"]:
                observed_in_monitor.append(self._read_sysfs())
                sent_sig["done"] = True
                os.kill(os.getpid(), signal.SIGTERM)

        source = _FakePacketSource(
            [(1750000000.01, _build_beacon_frame())],
            on_recv=_on_recv,
        )
        res = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=5.0,
            mode="frames",
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            packet_source=source,
            poll_timeout_s=0.02,
        )
        self.assertEqual(observed_in_monitor, ["4"])
        self.assertEqual(res["received_signal"], signal.SIGTERM)
        self.assertEqual(self._read_sysfs(), "0")
        self.assertFalse(os.path.exists(self.state_file))
        self.assertTrue(res["restore"]["restored"])

    def test_con_mode_restored_on_subprocess_sigterm(self) -> None:
        self._write_sysfs("0\n")
        harness = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "from deck.lab import wifi_monitor_probe as wmp\n"
            "class SlowSrc:\n"
            "    def open(self): pass\n"
            "    def recv(self, timeout_s=0.05):\n"
            "        time.sleep(min(timeout_s, 0.02))\n"
            "        return None\n"
            "    def close(self): pass\n"
            "wmp.run_capture(\n"
            "    allow_monitor_mode=True,\n"
            "    duration_s=30.0,\n"
            f"    con_mode_path={self.con_mode!r},\n"
            f"    lockfile={self.lockfile!r},\n"
            f"    state_file={self.state_file!r},\n"
            f"    jsonl_path={self.jsonl_file!r},\n"
            "    packet_source=SlowSrc(),\n"
            "    poll_timeout_s=0.02,\n"
            ")\n"
        )
        with subprocess.Popen(
            [sys.executable, "-c", harness],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as proc:
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    if self._read_sysfs() == "4":
                        break
                    time.sleep(0.02)
                self.assertEqual(self._read_sysfs(), "4")
                proc.send_signal(signal.SIGTERM)
                proc.wait(timeout=5.0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2.0)

            self.assertEqual(proc.returncode, 0)
        self.assertEqual(self._read_sysfs(), "0")
        self.assertFalse(os.path.exists(self.state_file))

    def test_crash_recovery_watchdog_restores_stale_monitor_mode(self) -> None:
        # Simulate a prior process that crashed while con_mode was 4
        self._write_sysfs("4\n")
        runtime.write_json_atomic(
            self.state_file,
            {
                "active": True,
                "pid": 999999,
                "con_mode_path": self.con_mode,
                "original_con_mode": 0,
                "target_con_mode": 4,
                "ts": time.time() - 120.0,
            },
        )
        res = wmp.run_capture(
            watchdog_only=True,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
        )
        self.assertEqual(res["status"], wmp.STATUS_LIVE)
        self.assertEqual(res["reason"], wmp.REASON_WATCHDOG_RESTORED)
        self.assertTrue(res["restored"])
        self.assertEqual(res["restored_con_mode"], 0)
        self.assertEqual(self._read_sysfs(), "0")
        self.assertFalse(os.path.exists(self.state_file))

    def test_lock_contention_emits_standby_without_touching_sysfs(self) -> None:
        self._write_sysfs("0\n")
        holder = runtime.LabInstanceLock(self.lockfile)
        holder.acquire()
        try:
            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=1.0,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
            )
            self.assertEqual(res["status"], wmp.STATUS_STANDBY)
            self.assertEqual(res["reason"], runtime.STANDBY_LOCK_CONTENDED)
            self.assertEqual(self._read_sysfs(), "0")
        finally:
            holder.release()

    def test_binned_and_frames_persistence_and_rotation_cap(self) -> None:
        self._write_sysfs("0\n")
        ack_rt = _build_radiotap(present_words=[1 << 5], fields=struct.pack("<b", -72))
        ack_pkt = ack_rt + struct.pack("<HH", (1 << 2) | (13 << 4), 0) + _mac_bytes("aa:aa:aa:aa:aa:aa")

        packets = [
            (1750000000.01, _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-50, noise_dbm=-90)),
            (1750000000.04, _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-56, noise_dbm=-92)),
            (1750000000.06, ack_pkt),  # no BSSID -> unattributed_frames
            (1750000000.12, _build_beacon_frame(bssid="aa:bb:cc:dd:ee:02", signal_dbm=-64, noise_dbm=None)),
            (1750000000.13, b"\x00\x00"),  # malformed -> counted, not crashed
        ]
        res = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=0.12,
            mode="binned",
            bin_ms=100,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            packet_source=_FakePacketSource(packets),
            poll_timeout_s=0.01,
        )
        self.assertEqual(res["frames_parsed"], 4)
        self.assertEqual(res["frames_malformed"], 1)
        self.assertEqual(res["records_written"], 2)  # 2 x 100ms bins

        records = runtime.load_jsonl(self.jsonl_file)
        bins = [r for r in records if r.get("kind") == "rssi_bin"]
        self.assertEqual(len(bins), 2)
        b0 = bins[0]
        self.assertEqual(b0["frame_count"], 3)
        self.assertEqual(b0["unattributed_frames"], 1)
        self.assertEqual(b0["bssids"]["aa:bb:cc:dd:ee:01"]["count"], 2)
        self.assertEqual(b0["bssids"]["aa:bb:cc:dd:ee:01"]["rssi_mean_dbm"], -53.0)
        self.assertEqual(b0["bssids"]["aa:bb:cc:dd:ee:01"]["rssi_min_dbm"], -56)
        self.assertEqual(b0["bssids"]["aa:bb:cc:dd:ee:01"]["rssi_max_dbm"], -50)
        self.assertEqual(b0["bssids"]["aa:bb:cc:dd:ee:01"]["noise_mean_dbm"], -91.0)

        # Verify frames mode enforces RotatingJsonlWriter byte cap
        frames_jsonl = os.path.join(self.tmpdir, "frames_capped.jsonl")
        many_pkts = [
            (1750000001.0 + i * 0.001, _build_beacon_frame(signal_dbm=-50 - (i % 10)))
            for i in range(40)
        ]
        res_frames = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=0.15,
            mode="frames",
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=frames_jsonl,
            jsonl_max_bytes=2048,
            jsonl_backups=1,
            packet_source=_FakePacketSource(many_pkts),
            poll_timeout_s=0.005,
        )
        self.assertEqual(res_frames["frames_parsed"], 40)
        writer_check = runtime.RotatingJsonlWriter(frames_jsonl, max_total_bytes=2048, backup_count=1)
        self.assertLessEqual(writer_check.total_bytes(), 2048)

    def test_invalid_duration_rejected(self) -> None:
        with self.assertRaises(ValueError):
            wmp.run_capture(allow_monitor_mode=True, duration_s=0.0)
        with self.assertRaises(ValueError):
            wmp.run_capture(allow_monitor_mode=True, duration_s=wmp.MAX_DURATION_S + 1.0)

    def test_run_capture_binned_filters_non_ap_and_wildcard_bssids(self) -> None:
        self._write_sysfs("0\n")
        ap_bssid = "aa:bb:cc:dd:ee:01"
        client_mac = "02:11:22:33:44:55"
        wildcard = "ff:ff:ff:ff:ff:ff"

        packets = [
            (
                1750000000.01,
                _build_beacon_frame(bssid=ap_bssid, signal_dbm=-70, noise_dbm=-95),
            ),
            (
                1750000000.02,
                _build_data_frame(
                    to_ds=False,
                    from_ds=True,
                    addr1=client_mac,
                    addr2=ap_bssid,
                    addr3="02:aa:bb:cc:dd:ee",
                    signal_dbm=-74,
                    freq_mhz=2437,
                ),
            ),
            (
                1750000000.03,
                _build_data_frame(
                    to_ds=True,
                    from_ds=False,
                    addr1=ap_bssid,
                    addr2=client_mac,
                    addr3="02:aa:bb:cc:dd:ee",
                    signal_dbm=-25,
                    freq_mhz=2437,
                ),
            ),
            (
                1750000000.04,
                _build_pspoll_frame(bssid=ap_bssid, ta=client_mac, signal_dbm=-20),
            ),
            (
                1750000000.05,
                _build_mgmt_frame(
                    subtype=11,  # Authentication from client to AP
                    addr1=ap_bssid,
                    addr2=client_mac,
                    addr3=ap_bssid,
                    signal_dbm=-22,
                ),
            ),
            (
                1750000000.06,
                _build_mgmt_frame(
                    subtype=4,  # Wildcard Probe Request
                    addr1=wildcard,
                    addr2=client_mac,
                    addr3=wildcard,
                    signal_dbm=-30,
                ),
            ),
            # Client uplink for a different AP that never transmits itself
            (
                1750000000.07,
                _build_data_frame(
                    to_ds=True,
                    from_ds=False,
                    addr1="aa:bb:cc:dd:ee:99",
                    addr2=client_mac,
                    addr3="02:aa:bb:cc:dd:ee",
                    signal_dbm=-28,
                    freq_mhz=2437,
                ),
            ),
        ]

        res = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=0.12,
            mode="binned",
            bin_ms=100,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            packet_source=_FakePacketSource(packets),
            poll_timeout_s=0.01,
        )
        self.assertEqual(res["frames_parsed"], 7)
        self.assertEqual(res["bssid_count"], 1)

        records = runtime.load_jsonl(self.jsonl_file)
        bins = [r for r in records if r.get("kind") == "rssi_bin"]
        self.assertEqual(len(bins), 1)
        b0 = bins[0]
        self.assertEqual(b0["frame_count"], 7)
        self.assertEqual(b0["unattributed_frames"], 5)
        self.assertEqual(b0["bssid_count"], 1)
        self.assertEqual(list(b0["bssids"].keys()), [ap_bssid])
        self.assertNotIn(wildcard, b0["bssids"])
        ap_bucket = b0["bssids"][ap_bssid]
        self.assertEqual(ap_bucket["count"], 2)
        self.assertEqual(ap_bucket["rssi_mean_dbm"], -72.0)
        self.assertEqual(ap_bucket["rssi_min_dbm"], -74)
        self.assertEqual(ap_bucket["rssi_max_dbm"], -70)
        self.assertEqual(ap_bucket["ta_count"], 1)

    def test_run_capture_frames_mode_preserves_raw_headers_and_filters_summary_bssids(self) -> None:
        self._write_sysfs("0\n")
        ap_bssid = "aa:bb:cc:dd:ee:01"
        other_ap = "aa:bb:cc:dd:ee:02"
        client_mac = "02:11:22:33:44:55"
        wildcard = "ff:ff:ff:ff:ff:ff"

        packets = [
            (
                1750000000.01,
                _build_beacon_frame(bssid=ap_bssid, signal_dbm=-60),
            ),
            (
                1750000000.02,
                _build_data_frame(
                    to_ds=True,
                    from_ds=False,
                    addr1=other_ap,
                    addr2=client_mac,
                    addr3="02:aa:bb:cc:dd:ee",
                    signal_dbm=-30,
                ),
            ),
            (
                1750000000.03,
                _build_mgmt_frame(
                    subtype=4,
                    addr1=wildcard,
                    addr2=client_mac,
                    addr3=wildcard,
                    signal_dbm=-40,
                ),
            ),
        ]

        res = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=0.12,
            mode="frames",
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            packet_source=_FakePacketSource(packets),
            poll_timeout_s=0.01,
        )
        self.assertEqual(res["frames_parsed"], 3)
        # Wildcard BSSID excluded from summary bssid_count, while both unicast BSSIDs are counted
        self.assertEqual(res["bssid_count"], 2)

        records = runtime.load_jsonl(self.jsonl_file)
        frames = [r for r in records if r.get("kind") == "frame"]
        self.assertEqual(len(frames), 3)
        self.assertEqual([f["bssid"] for f in frames], [ap_bssid, other_ap, wildcard])
        self.assertEqual(frames[1]["ta"], client_mac)
        self.assertEqual(frames[2]["ta"], client_mac)


class TestUnicastBssidAndRssiBinFiltering(unittest.TestCase):
    def test_is_valid_unicast_bssid(self) -> None:
        valid = [
            "aa:bb:cc:dd:ee:01",
            "00:11:22:33:44:55",
            "02:00:00:00:00:00",
            "FE:DC:BA:98:76:54",
        ]
        for mac in valid:
            with self.subTest(valid=mac):
                self.assertTrue(wmp._is_valid_unicast_bssid(mac))

        invalid = [
            None,
            "",
            "00:00:00:00:00:00",
            "ff:ff:ff:ff:ff:ff",
            "FF:FF:FF:FF:FF:FF",
            "01:00:5e:00:00:01",  # IPv4 multicast (bit 0 set)
            "33:33:00:00:00:01",  # IPv6 multicast (bit 0 set)
            "03:11:22:33:44:55",  # locally administered multicast (bit 0 set)
            "not-a-mac",
            "aa:bb:cc:dd:ee",
            "aa:bb:cc:dd:ee:01:02",
            "gg:bb:cc:dd:ee:01",
            "a:bb:cc:dd:ee:01",
            "+0:11:22:33:44:55",
            " 0:11:22:33:44:55",
            "aa-bb-cc-dd-ee-01",
            12345,
        ]
        for mac in invalid:
            with self.subTest(invalid=mac):
                self.assertFalse(wmp._is_valid_unicast_bssid(mac))

    def test_aggregator_admits_ap_frames_and_excludes_client_and_wildcard_frames(self) -> None:
        ap_bssid = "aa:bb:cc:dd:ee:01"
        client_mac = "02:11:22:33:44:55"
        wildcard = "ff:ff:ff:ff:ff:ff"
        agg = wmp.RssiBinAggregator(bin_ms=100)

        # AP Beacon (-70 dBm) + AP From-AP Data (-76 dBm) -> mean -73.0 dBm
        f_beacon = wmp.parse_radiotap_frame(
            _build_beacon_frame(bssid=ap_bssid, signal_dbm=-70, noise_dbm=-94),
            ts=1000.01,
        )
        f_from_ap = wmp.parse_radiotap_frame(
            _build_data_frame(
                to_ds=False,
                from_ds=True,
                addr1=client_mac,
                addr2=ap_bssid,
                addr3="02:aa:bb:cc:dd:ee",
                signal_dbm=-76,
                freq_mhz=2437,
            ),
            ts=1000.02,
        )
        # Excluded frames with loud RSSI that must not shift AP stats or create wildcard buckets
        f_to_ap = wmp.parse_radiotap_frame(
            _build_data_frame(
                to_ds=True,
                from_ds=False,
                addr1=ap_bssid,
                addr2=client_mac,
                addr3="02:aa:bb:cc:dd:ee",
                signal_dbm=-20,
                freq_mhz=2437,
            ),
            ts=1000.03,
        )
        f_pspoll = wmp.parse_radiotap_frame(
            _build_pspoll_frame(bssid=ap_bssid, ta=client_mac, signal_dbm=-18),
            ts=1000.04,
        )
        f_client_mgmt = wmp.parse_radiotap_frame(
            _build_mgmt_frame(
                subtype=0,  # Association Request from client to AP
                addr1=ap_bssid,
                addr2=client_mac,
                addr3=ap_bssid,
                signal_dbm=-22,
            ),
            ts=1000.05,
        )
        f_wildcard_probe = wmp.parse_radiotap_frame(
            _build_mgmt_frame(
                subtype=4,  # Wildcard Probe Request
                addr1=wildcard,
                addr2=client_mac,
                addr3=wildcard,
                signal_dbm=-25,
            ),
            ts=1000.06,
        )

        for frame in (f_beacon, f_from_ap, f_to_ap, f_pspoll, f_client_mgmt, f_wildcard_probe):
            self.assertIsNotNone(frame)
            assert frame is not None
            self.assertIsNone(agg.add_frame(frame))

        rec = agg.flush()
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec["frame_count"], 6)
        self.assertEqual(rec["unattributed_frames"], 4)
        self.assertEqual(rec["bssid_count"], 1)
        self.assertEqual(list(rec["bssids"].keys()), [ap_bssid])
        bucket = rec["bssids"][ap_bssid]
        self.assertEqual(bucket["count"], 2)
        self.assertEqual(bucket["rssi_mean_dbm"], -73.0)
        self.assertEqual(bucket["rssi_min_dbm"], -76)
        self.assertEqual(bucket["rssi_max_dbm"], -70)
        self.assertEqual(bucket["ta_count"], 1)

    def test_aggregator_window_with_only_excluded_frames_flushes_empty_bssids(self) -> None:
        ap_bssid = "aa:bb:cc:dd:ee:01"
        client_mac = "02:11:22:33:44:55"
        wildcard = "ff:ff:ff:ff:ff:ff"
        agg = wmp.RssiBinAggregator(bin_ms=100)

        f_to_ap = wmp.parse_radiotap_frame(
            _build_data_frame(
                to_ds=True,
                from_ds=False,
                addr1=ap_bssid,
                addr2=client_mac,
                addr3="02:aa:bb:cc:dd:ee",
                signal_dbm=-30,
            ),
            ts=2000.01,
        )
        f_wildcard = wmp.parse_radiotap_frame(
            _build_mgmt_frame(
                subtype=4,
                addr1=wildcard,
                addr2=client_mac,
                addr3=wildcard,
                signal_dbm=-35,
            ),
            ts=2000.02,
        )
        assert f_to_ap is not None and f_wildcard is not None
        self.assertIsNone(agg.add_frame(f_to_ap))
        self.assertIsNone(agg.add_frame(f_wildcard))

        rec = agg.flush()
        self.assertIsNotNone(rec)
        assert rec is not None
        self.assertEqual(rec["frame_count"], 2)
        self.assertEqual(rec["unattributed_frames"], 2)
        self.assertEqual(rec["bssid_count"], 0)
        self.assertEqual(rec["bssids"], {})


if __name__ == "__main__":
    unittest.main()
