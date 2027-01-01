#!/usr/bin/env python3
"""Offline unit tests for deck/lab/wifi_monitor_probe.py."""

from __future__ import annotations

import errno
import io
import json
import os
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
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from deck.lab import prima_con_mode, runtime, wifi_monitor_probe as wmp
from deck.lab.kernel_tier1 import prima_monitor_probe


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
    ta: str = "aa:bb:cc:dd:ee:01",
    bssid: str = "aa:bb:cc:dd:ee:01",
    tsft_us: int = 123456789,
    flags: int | None = 0x00,
    rate_mbps: float = 1.0,
    freq_mhz: int = 2437,
    signal_dbm: int = -54,
    noise_dbm: int | None = -92,
    antenna: int = 0,
) -> bytes:
    # Bits: 0=TSFT(8), [1=Flags(1)], 2=Rate(1), 3=Channel(4), 5=dBmSig(1), [6=dBmNoise(1)], 11=Ant(1)
    present = (1 << 0) | (1 << 2) | (1 << 3) | (1 << 5) | (1 << 11)
    if flags is not None:
        present |= 1 << 1
    if noise_dbm is not None:
        present |= 1 << 6
    # Header before fields is 8 bytes (already 8-byte aligned for TSFT).
    fields = bytearray()
    fields.extend(struct.pack("<Q", tsft_us))             # offset 8..16
    if flags is not None:
        fields.extend(struct.pack("<B", flags))           # offset 16 (Flags)
    fields.extend(struct.pack("<B", int(rate_mbps * 2)))  # Rate
    # Channel requires 2-byte alignment.
    if len(fields) % 2 != 0:
        fields.append(0)
    fields.extend(struct.pack("<HH", freq_mhz, 0x00A0))   # Channel
    fields.extend(struct.pack("<b", signal_dbm))          # dBmSig
    if noise_dbm is not None:
        fields.extend(struct.pack("<b", noise_dbm))       # dBmNoise
    fields.extend(struct.pack("<B", antenna))             # Antenna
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


class _FakePacketSource:
    """Deterministic in-memory packet source for offline tests."""

    def __init__(
        self,
        packets: list[tuple[float, bytes]],
        *,
        on_open: callable | None = None,
        on_recv: callable | None = None,
        on_close: callable | None = None,
        raise_on_open: Exception | None = None,
    ) -> None:
        self._packets = list(packets)
        self._idx = 0
        self._on_open = on_open
        self._on_recv = on_recv
        self._on_close = on_close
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
        if self._on_close is not None:
            self._on_close()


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

    def test_extended_present_words_parse_signal_and_noise_from_word1(self) -> None:
        # word0 carries Channel and bit 29 (Radiotap NS reset);
        # word1 carries dBm signal (-52), dBm noise (-95), antenna (1)
        word0 = (1 << 31) | (1 << 29) | (1 << 3)
        word1 = (1 << 5) | (1 << 6) | (1 << 11)
        fields = struct.pack("<HHbbB", 5180, 0x0140, -52, -95, 1)
        rt = _build_radiotap(present_words=[word0, word1], fields=fields)
        fc = (0 << 2) | (8 << 4)
        dot11 = (
            struct.pack("<HH", fc, 0)
            + _mac_bytes("ff:ff:ff:ff:ff:ff")
            + _mac_bytes("10:20:30:40:50:60")
            + _mac_bytes("aa:bb:cc:dd:ee:11")
        )
        pkt = rt + dot11

        hdr = wmp.parse_radiotap_header(pkt)
        self.assertIsNotNone(hdr)
        assert hdr is not None
        self.assertEqual(hdr.present_mask, word0)
        self.assertEqual(hdr.freq_mhz, 5180)
        self.assertEqual(hdr.signal_dbm, -52)
        self.assertEqual(hdr.noise_dbm, -95)
        self.assertEqual(hdr.antenna, 1)

        frame = wmp.parse_radiotap_frame(pkt, ts=10.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.signal_dbm, -52)
        self.assertEqual(frame.noise_dbm, -95)
        self.assertEqual(frame.snr_db, 43)
        self.assertEqual(frame.bssid, "aa:bb:cc:dd:ee:11")

        agg = wmp.RssiBinAggregator(bin_ms=100)
        self.assertIsNone(agg.add_frame(frame))
        flushed = agg.flush()
        assert flushed is not None
        self.assertEqual(flushed["bssids"]["aa:bb:cc:dd:ee:11"]["rssi_mean_dbm"], -52.0)
        self.assertEqual(flushed["bssids"]["aa:bb:cc:dd:ee:11"]["noise_mean_dbm"], -95.0)

    def test_extended_present_repeated_antenna_fields_preserve_first_valid_and_or_flags(self) -> None:
        fc = (0 << 2) | (8 << 4)
        dot11 = (
            struct.pack("<HH", fc, 0)
            + _mac_bytes("ff:ff:ff:ff:ff:ff")
            + _mac_bytes("aa:bb:cc:dd:ee:22")
            + _mac_bytes("aa:bb:cc:dd:ee:22")
        )

        # Both words have valid signal/noise/antenna and flags (bit 29 resets to standard NS):
        # keep first scalar, bitwise-OR flags.
        word0 = (1 << 31) | (1 << 29) | (1 << 1) | (1 << 5) | (1 << 6) | (1 << 11)
        word1 = (1 << 1) | (1 << 5) | (1 << 6) | (1 << 11)
        fields = struct.pack("<BbbBBbbB", 0x10, -48, -91, 0, 0x02, -62, -96, 1)
        pkt = _build_radiotap(present_words=[word0, word1], fields=fields) + dot11
        frame = wmp.parse_radiotap_frame(pkt, ts=20.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.flags, 0x12)
        self.assertEqual(frame.signal_dbm, -48)
        self.assertEqual(frame.noise_dbm, -91)
        self.assertEqual(frame.antenna, 0)

        # Sentinel signal (0) in word0 falls back to first valid signal (-53) in word1,
        # and BADFCS in word0 is never cleared by flags=0x00 in word1.
        fields_sentinel = struct.pack(
            "<BbbBBbbB",
            wmp.RADIOTAP_FLAG_BADFCS,
            0,
            -128,
            0,
            0x00,
            -53,
            -94,
            1,
        )
        pkt_sentinel = _build_radiotap(present_words=[word0, word1], fields=fields_sentinel) + dot11
        hdr = wmp.parse_radiotap_header(pkt_sentinel)
        self.assertIsNotNone(hdr)
        assert hdr is not None
        self.assertEqual(hdr.flags, wmp.RADIOTAP_FLAG_BADFCS)
        self.assertEqual(hdr.signal_dbm, -53)
        self.assertEqual(hdr.noise_dbm, -94)
        self.assertEqual(hdr.antenna, 0)
        self.assertIsNone(wmp.parse_radiotap_frame(pkt_sentinel, ts=20.0))

    def test_extended_present_bit_33_does_not_alias_badfcs_flags(self) -> None:
        # word0 sets bit 31 (ext) WITHOUT bit 29 (Radiotap NS), plus Channel (bit 3) and signal (bit 5).
        # word1 sets bit 1 -> extended field bit 33 (not standard bit 1 Flags).
        # Payload byte 0x40 (RADIOTAP_FLAG_BADFCS) must NOT be interpreted as Flags or drop the frame.
        word0 = (1 << 31) | (1 << 3) | (1 << 5)
        word1 = 1 << 1
        fields = struct.pack("<HHbB", 5180, 0x0140, -54, wmp.RADIOTAP_FLAG_BADFCS)
        rt = _build_radiotap(present_words=[word0, word1], fields=fields)
        fc = (0 << 2) | (8 << 4)
        dot11 = (
            struct.pack("<HH", fc, 0)
            + _mac_bytes("ff:ff:ff:ff:ff:ff")
            + _mac_bytes("aa:bb:cc:dd:ee:55")
            + _mac_bytes("aa:bb:cc:dd:ee:55")
        )
        pkt = rt + dot11

        hdr = wmp.parse_radiotap_header(pkt)
        self.assertIsNotNone(hdr)
        assert hdr is not None
        self.assertEqual(hdr.header_len, len(rt))
        self.assertEqual(hdr.freq_mhz, 5180)
        self.assertEqual(hdr.signal_dbm, -54)
        self.assertIsNone(hdr.flags)

        frame = wmp.parse_radiotap_frame(pkt, ts=50.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertIsNone(frame.flags)
        self.assertEqual(frame.freq_mhz, 5180)
        self.assertEqual(frame.signal_dbm, -54)
        self.assertEqual(frame.bssid, "aa:bb:cc:dd:ee:55")

    def test_extended_present_bit_37_does_not_fabricate_signal_dbm(self) -> None:
        # word0 sets bit 31 (ext) WITHOUT bit 29 (Radiotap NS), plus Channel (bit 3) only.
        # word1 sets bit 5 -> extended field bit 37 (not standard bit 5 dBm Antenna Signal).
        # Payload byte -42 must NOT fabricate signal_dbm or enter RssiBinAggregator.
        word0 = (1 << 31) | (1 << 3)
        word1 = 1 << 5
        fields = struct.pack("<HHb", 2437, 0x00A0, -42)
        rt = _build_radiotap(present_words=[word0, word1], fields=fields)
        fc = (0 << 2) | (8 << 4)
        dot11 = (
            struct.pack("<HH", fc, 0)
            + _mac_bytes("ff:ff:ff:ff:ff:ff")
            + _mac_bytes("aa:bb:cc:dd:ee:66")
            + _mac_bytes("aa:bb:cc:dd:ee:66")
        )
        pkt = rt + dot11

        hdr = wmp.parse_radiotap_header(pkt)
        self.assertIsNotNone(hdr)
        assert hdr is not None
        self.assertEqual(hdr.header_len, len(rt))
        self.assertEqual(hdr.freq_mhz, 2437)
        self.assertIsNone(hdr.signal_dbm)

        frame = wmp.parse_radiotap_frame(pkt, ts=60.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertIsNone(frame.signal_dbm)
        self.assertEqual(frame.bssid, "aa:bb:cc:dd:ee:66")

        agg = wmp.RssiBinAggregator(bin_ms=100)
        self.assertIsNone(agg.add_frame(frame))
        flushed = agg.flush()
        assert flushed is not None
        self.assertEqual(flushed["bssids"]["aa:bb:cc:dd:ee:66"]["count"], 1)
        self.assertIsNone(flushed["bssids"]["aa:bb:cc:dd:ee:66"]["rssi_mean_dbm"])

    def test_extended_present_bit_32_does_not_overrun_as_tsft(self) -> None:
        # word0 sets bit 31 (ext) WITHOUT bit 29 (Radiotap NS), plus Channel (bit 3) and signal (bit 5).
        # word1 sets bit 0 -> extended field bit 32 (not standard bit 0 8-byte TSFT).
        # Only 2 bytes follow word0 fields; aliasing onto TSFT would fail with an 8-byte overrun (None).
        word0 = (1 << 31) | (1 << 3) | (1 << 5)
        word1 = 1 << 0
        fields = struct.pack("<HHbH", 5200, 0x0140, -61, 0x1234)
        rt = _build_radiotap(present_words=[word0, word1], fields=fields)
        fc = (0 << 2) | (8 << 4)
        dot11 = (
            struct.pack("<HH", fc, 0)
            + _mac_bytes("ff:ff:ff:ff:ff:ff")
            + _mac_bytes("aa:bb:cc:dd:ee:77")
            + _mac_bytes("aa:bb:cc:dd:ee:77")
        )
        pkt = rt + dot11

        hdr = wmp.parse_radiotap_header(pkt)
        self.assertIsNotNone(hdr)
        assert hdr is not None
        self.assertEqual(hdr.header_len, len(rt))
        self.assertIsNone(hdr.tsft_us)
        self.assertEqual(hdr.freq_mhz, 5200)
        self.assertEqual(hdr.signal_dbm, -61)

        frame = wmp.parse_radiotap_frame(pkt, ts=70.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertIsNone(frame.tsft_us)
        self.assertEqual(frame.freq_mhz, 5200)
        self.assertEqual(frame.signal_dbm, -61)
        self.assertEqual(frame.bssid, "aa:bb:cc:dd:ee:77")

    def test_empty_extended_continuation_word_then_radiotap_ns_reset(self) -> None:
        # word0: Channel (bit 3) + ext (bit 31), no bit 29 -> ns_word_index advances to 1.
        # word1: empty continuation word (bits 0..28 all 0) + bit 29 (Radiotap NS reset) + bit 31 (ext).
        #   Must NOT trigger stop_parsing; bit 29 resets ns_word_index back to 0 for word2.
        # word2: standard dBm signal (bit 5 = -49) + dBm noise (bit 6 = -92).
        word0 = (1 << 31) | (1 << 3)
        word1 = (1 << 31) | (1 << 29)
        word2 = (1 << 5) | (1 << 6)
        fields = struct.pack("<HHbb", 5240, 0x0140, -49, -92)
        rt = _build_radiotap(present_words=[word0, word1, word2], fields=fields)
        fc = (0 << 2) | (8 << 4)
        dot11 = (
            struct.pack("<HH", fc, 0)
            + _mac_bytes("ff:ff:ff:ff:ff:ff")
            + _mac_bytes("aa:bb:cc:dd:ee:88")
            + _mac_bytes("aa:bb:cc:dd:ee:88")
        )
        pkt = rt + dot11

        hdr = wmp.parse_radiotap_header(pkt)
        self.assertIsNotNone(hdr)
        assert hdr is not None
        self.assertEqual(hdr.header_len, len(rt))
        self.assertEqual(hdr.freq_mhz, 5240)
        self.assertEqual(hdr.signal_dbm, -49)
        self.assertEqual(hdr.noise_dbm, -92)

        frame = wmp.parse_radiotap_frame(pkt, ts=80.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.freq_mhz, 5240)
        self.assertEqual(frame.signal_dbm, -49)
        self.assertEqual(frame.noise_dbm, -92)
        self.assertEqual(frame.snr_db, 43)
        self.assertEqual(frame.bssid, "aa:bb:cc:dd:ee:88")

    def test_vendor_to_radiotap_namespace_transition_and_badfcs_rejection(self) -> None:
        fc = (0 << 2) | (8 << 4)
        dot11 = (
            struct.pack("<HH", fc, 0)
            + _mac_bytes("ff:ff:ff:ff:ff:ff")
            + _mac_bytes("aa:bb:cc:dd:ee:33")
            + _mac_bytes("aa:bb:cc:dd:ee:33")
        )
        # 3 present words -> header + present_words = 16 bytes.
        # word0: bit 5 (dBm signal = -51 at offset 16 -> offset 17) + bit 30 (Vendor NS) + bit 31
        #   Vendor header aligns to 2 bytes (1 pad byte at offset 17 -> offset 18),
        #   6-byte vendor header (OUI 00:11:22, subns 1, skip_length 3), 3-byte vendor payload.
        # word1 (Vendor NS): vendor bits 5 and 18 (must be ignored, not parsed or stop-triggered)
        #   + bit 29 (Radiotap NS) + bit 31
        # word2 (Radiotap NS): bit 1 (Flags) + bit 6 (dBm noise = -94)
        word0 = (1 << 31) | (1 << 30) | (1 << 5)
        word1 = (1 << 31) | (1 << 29) | (1 << 5) | (1 << 18)
        word2 = (1 << 1) | (1 << 6)

        def _make_pkt(post_vendor_flags: int) -> bytes:
            fields = bytearray()
            fields.extend(struct.pack("<b", -51))          # offset 16: dBm signal
            fields.append(0x00)                            # offset 17: pad to 2-byte align
            fields.extend(struct.pack("<BBBBH", 0x00, 0x11, 0x22, 1, 3))  # vendor hdr (6B)
            fields.extend(b"\xde\xad\xbe")                 # vendor payload (3B)
            fields.extend(struct.pack("<Bb", post_vendor_flags, -94))     # word2 flags + noise
            return _build_radiotap(present_words=[word0, word1, word2], fields=bytes(fields)) + dot11

        bad_pkt = _make_pkt(wmp.RADIOTAP_FLAG_BADFCS)
        hdr = wmp.parse_radiotap_header(bad_pkt)
        self.assertIsNotNone(hdr)
        assert hdr is not None
        self.assertEqual(hdr.signal_dbm, -51)
        self.assertEqual(hdr.noise_dbm, -94)
        self.assertEqual(hdr.flags, wmp.RADIOTAP_FLAG_BADFCS)
        self.assertIsNone(wmp.parse_radiotap_frame(bad_pkt, ts=30.0))

        good_pkt = _make_pkt(0x10)
        frame = wmp.parse_radiotap_frame(good_pkt, ts=30.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.signal_dbm, -51)
        self.assertEqual(frame.noise_dbm, -94)
        self.assertEqual(frame.snr_db, 43)
        self.assertEqual(frame.flags, 0x10)

    def test_chained_vendor_namespaces_skip_both_blocks_and_parse_following_radiotap(self) -> None:
        # 4 present words -> 20 bytes before fields.
        # word0: Channel (4B -> offset 24) + Vendor NS 1 (6B + 1B payload -> offset 31)
        # word1 (Vendor NS 1): vendor bit 0 ignored + Vendor NS 2 (1B pad -> offset 32, 6B + 2B -> offset 40)
        # word2 (Vendor NS 2): vendor bit 1 ignored + Radiotap NS
        # word3 (Radiotap NS): dBm signal (-57) + dBm noise (-93)
        word0 = (1 << 31) | (1 << 30) | (1 << 3)
        word1 = (1 << 31) | (1 << 30) | (1 << 0)
        word2 = (1 << 31) | (1 << 29) | (1 << 1)
        word3 = (1 << 5) | (1 << 6)
        fields = bytearray()
        fields.extend(struct.pack("<HH", 2462, 0x00A0))
        fields.extend(struct.pack("<BBBBH", 0x00, 0x03, 0x7F, 0, 1))
        fields.extend(b"\xaa")
        fields.append(0x00)  # pad to 2-byte align for second vendor header
        fields.extend(struct.pack("<BBBBH", 0x00, 0x10, 0x18, 2, 2))
        fields.extend(b"\xbb\xcc")
        fields.extend(struct.pack("<bb", -57, -93))
        rt = _build_radiotap(present_words=[word0, word1, word2, word3], fields=bytes(fields))
        fc = (0 << 2) | (8 << 4)
        dot11 = (
            struct.pack("<HH", fc, 0)
            + _mac_bytes("ff:ff:ff:ff:ff:ff")
            + _mac_bytes("aa:bb:cc:dd:ee:44")
            + _mac_bytes("aa:bb:cc:dd:ee:44")
        )
        frame = wmp.parse_radiotap_frame(rt + dot11, ts=40.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.freq_mhz, 2462)
        self.assertEqual(frame.signal_dbm, -57)
        self.assertEqual(frame.noise_dbm, -93)
        self.assertEqual(frame.snr_db, 36)

    def test_vendor_namespace_truncated_and_overflow_return_none(self) -> None:
        # Truncated vendor header: only 5 bytes available after alignment
        rt_trunc_hdr = _build_radiotap(
            present_words=[1 << 30],
            fields=b"\x00\x11\x22\x01\x02",
        )
        self.assertIsNone(wmp.parse_radiotap_header(rt_trunc_hdr))

        # Vendor skip_length exceeds it_len (claims 10 bytes, only 2 present)
        rt_oob_skip = _build_radiotap(
            present_words=[1 << 30],
            fields=struct.pack("<BBBBH", 0x00, 0x11, 0x22, 1, 10) + b"\x00\x00",
        )
        self.assertIsNone(wmp.parse_radiotap_header(rt_oob_skip))

        # Chained vendor namespaces where the second vendor block overflows it_len
        rt_chained_oob = _build_radiotap(
            present_words=[(1 << 31) | (1 << 30), 1 << 30],
            fields=(
                struct.pack("<BBBBH", 0x00, 0x11, 0x22, 1, 2)
                + b"\x01\x02"
                + struct.pack("<BBBBH", 0x00, 0x33, 0x44, 2, 8)
                + b"\x03\x04"
            ),
        )
        self.assertIsNone(wmp.parse_radiotap_header(rt_chained_oob))

    def test_invalid_dual_namespace_present_word_returns_none(self) -> None:
        # Both bit 29 (Radiotap NS) and bit 30 (Vendor NS) set in word0
        rt_word0 = _build_radiotap(
            present_words=[(1 << 29) | (1 << 30)],
            fields=b"\x00" * 8,
        )
        self.assertIsNone(wmp.parse_radiotap_header(rt_word0))

        # Valid word0 followed by dual-namespace word1
        rt_word1 = _build_radiotap(
            present_words=[(1 << 31) | (1 << 5), (1 << 29) | (1 << 30)],
            fields=struct.pack("<b", -55) + b"\x00" * 9,
        )
        self.assertIsNone(wmp.parse_radiotap_header(rt_word1))

    def test_unknown_standard_bit_in_word0_stops_subsequent_words_safely(self) -> None:
        word0 = (1 << 31) | (1 << 5) | (1 << 18)
        word1 = 1 << 6
        rt = _build_radiotap(
            present_words=[word0, word1],
            fields=struct.pack("<b", -55) + b"\x00" * 7,
        )
        fc = (0 << 2) | (8 << 4)
        dot11 = (
            struct.pack("<HH", fc, 0)
            + _mac_bytes("ff:ff:ff:ff:ff:ff")
            + _mac_bytes("aa:bb:cc:11:22:44")
            + _mac_bytes("aa:bb:cc:11:22:44")
        )
        frame = wmp.parse_radiotap_frame(rt + dot11, ts=5.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.signal_dbm, -55)
        self.assertIsNone(frame.noise_dbm)
        self.assertEqual(frame.bssid, "aa:bb:cc:11:22:44")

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

        # Valid radiotap header with empty, truncated, or invalid-version 802.11 payload
        rt_only = struct.pack("<BBHI", 0, 0, 8, 0)
        self.assertIsNone(wmp.parse_radiotap_frame(rt_only, ts=1.0))
        self.assertIsNone(wmp.parse_radiotap_frame(rt_only + b"\x80", ts=1.0))
        bad_dot11 = struct.pack("<H", 0x0003)  # protocol version = 3
        self.assertIsNone(wmp.parse_radiotap_frame(rt_only + bad_dot11, ts=1.0))

    def test_badfcs_flag_rejected_by_frame_parser_and_kept_by_header_parser(self) -> None:
        for bad_flags in (wmp.RADIOTAP_FLAG_BADFCS, wmp.RADIOTAP_FLAG_BADFCS | 0x10):
            pkt = _build_beacon_frame(
                bssid="ba:ad:f0:0d:56:78",
                signal_dbm=-95,
                flags=bad_flags,
            )
            rt = wmp.parse_radiotap_header(pkt)
            self.assertIsNotNone(rt)
            assert rt is not None
            self.assertEqual(rt.flags, bad_flags)
            self.assertIsNone(wmp.parse_radiotap_frame(pkt, ts=1.0))

    def test_non_badfcs_flags_and_absent_flags_accepted(self) -> None:
        # 0x10 = IEEE80211_RADIOTAP_F_FCS (FCS at end), not BADFCS
        pkt_fcs = _build_beacon_frame(
            bssid="aa:bb:cc:dd:ee:01",
            signal_dbm=-50,
            flags=0x10,
        )
        frame_fcs = wmp.parse_radiotap_frame(pkt_fcs, ts=1.0)
        self.assertIsNotNone(frame_fcs)
        assert frame_fcs is not None
        self.assertEqual(frame_fcs.flags, 0x10)
        self.assertEqual(frame_fcs.bssid, "aa:bb:cc:dd:ee:01")
        self.assertEqual(frame_fcs.signal_dbm, -50)

        # Bit 1 (Flags) absent from radiotap present mask -> flags=None
        pkt_no_flags = _build_beacon_frame(
            bssid="aa:bb:cc:dd:ee:02",
            signal_dbm=-58,
            flags=None,
        )
        frame_no_flags = wmp.parse_radiotap_frame(pkt_no_flags, ts=2.0)
        self.assertIsNotNone(frame_no_flags)
        assert frame_no_flags is not None
        self.assertIsNone(frame_no_flags.flags)
        self.assertEqual(frame_no_flags.bssid, "aa:bb:cc:dd:ee:02")
        self.assertEqual(frame_no_flags.freq_mhz, 2437)
        self.assertEqual(frame_no_flags.signal_dbm, -58)

    def test_rssi_bin_aggregator_ignores_badfcs_frames_directly(self) -> None:
        agg = wmp.RssiBinAggregator(bin_ms=100)
        valid_frame = wmp.parse_radiotap_frame(
            _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-50, flags=0x10),
            ts=10.01,
        )
        assert valid_frame is not None
        self.assertIsNone(agg.add_frame(valid_frame))

        bad_same_bssid = wmp.RadiotapFrame(
            **{
                **valid_frame.__dict__,
                "ts": 10.05,
                "signal_dbm": -95,
                "flags": wmp.RADIOTAP_FLAG_BADFCS,
            }
        )
        bad_ghost_later_bin = wmp.RadiotapFrame(
            **{
                **valid_frame.__dict__,
                "ts": 10.25,
                "bssid": "ba:ad:f0:0d:56:78",
                "signal_dbm": -99,
                "flags": wmp.RADIOTAP_FLAG_BADFCS | 0x10,
            }
        )
        self.assertIsNone(agg.add_frame(bad_same_bssid))
        # Later-bin BADFCS frame must not flush or corrupt the open bin
        self.assertIsNone(agg.add_frame(bad_ghost_later_bin))

        flushed = agg.flush()
        self.assertIsNotNone(flushed)
        assert flushed is not None
        self.assertEqual(flushed["frame_count"], 1)
        self.assertEqual(flushed["unattributed_frames"], 0)
        self.assertEqual(list(flushed["bssids"].keys()), ["aa:bb:cc:dd:ee:01"])
        self.assertEqual(flushed["bssids"]["aa:bb:cc:dd:ee:01"]["count"], 1)
        self.assertEqual(flushed["bssids"]["aa:bb:cc:dd:ee:01"]["rssi_mean_dbm"], -50.0)

    def test_radiotap_sentinel_rssi_and_noise_discarded_and_boundaries_accepted(self) -> None:
        # Driver sentinels (0, -128, +127) and out-of-range RSSI (-121) become None;
        # valid frames remain parseable with snr_db=None so frame counts stay accurate.
        for bad_sig in (0, -128, 127, -121):
            pkt = _build_beacon_frame(signal_dbm=bad_sig, noise_dbm=-95)
            rt = wmp.parse_radiotap_header(pkt)
            self.assertIsNotNone(rt)
            assert rt is not None
            self.assertIsNone(rt.signal_dbm)
            self.assertEqual(rt.noise_dbm, -95)
            frame = wmp.parse_radiotap_frame(pkt, ts=1.0)
            self.assertIsNotNone(frame)
            assert frame is not None
            self.assertIsNone(frame.signal_dbm)
            self.assertEqual(frame.noise_dbm, -95)
            self.assertIsNone(frame.snr_db)

        for bad_noise in (0, -128, 127):
            pkt = _build_beacon_frame(signal_dbm=-55, noise_dbm=bad_noise)
            rt = wmp.parse_radiotap_header(pkt)
            self.assertIsNotNone(rt)
            assert rt is not None
            self.assertEqual(rt.signal_dbm, -55)
            self.assertIsNone(rt.noise_dbm)
            frame = wmp.parse_radiotap_frame(pkt, ts=1.0)
            self.assertIsNotNone(frame)
            assert frame is not None
            self.assertEqual(frame.signal_dbm, -55)
            self.assertIsNone(frame.noise_dbm)
            self.assertIsNone(frame.snr_db)

        # Valid boundary values: RSSI in [-120, -1], noise in [-127, -1]
        for valid_sig, valid_noise in ((-120, -127), (-1, -1), (-120, -1), (-1, -127)):
            pkt = _build_beacon_frame(signal_dbm=valid_sig, noise_dbm=valid_noise)
            frame = wmp.parse_radiotap_frame(pkt, ts=1.0)
            self.assertIsNotNone(frame)
            assert frame is not None
            self.assertEqual(frame.signal_dbm, valid_sig)
            self.assertEqual(frame.noise_dbm, valid_noise)
            self.assertEqual(frame.snr_db, valid_sig - valid_noise)

    def test_rssi_bin_aggregator_rejects_out_of_range_signal_and_noise_directly(self) -> None:
        agg = wmp.RssiBinAggregator(bin_ms=100)
        base = wmp.parse_radiotap_frame(
            _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-60, noise_dbm=-95),
            ts=20.01,
        )
        assert base is not None
        self.assertIsNone(agg.add_frame(base))

        # Direct callers passing sentinel signal/noise values must not poison bin stats
        for idx, (sig, noise) in enumerate(((0, 0), (-128, -128), (127, 127), (-121, -90))):
            bad_frame = wmp.RadiotapFrame(
                **{
                    **base.__dict__,
                    "ts": 20.02 + idx * 0.01,
                    "signal_dbm": sig,
                    "noise_dbm": noise,
                    "snr_db": None,
                }
            )
            self.assertIsNone(agg.add_frame(bad_frame))

        # Valid boundary values are accepted
        boundary_frame = wmp.RadiotapFrame(
            **{
                **base.__dict__,
                "ts": 20.07,
                "signal_dbm": -120,
                "noise_dbm": -127,
                "snr_db": 7,
            }
        )
        self.assertIsNone(agg.add_frame(boundary_frame))

        flushed = agg.flush()
        self.assertIsNotNone(flushed)
        assert flushed is not None
        bssid_stats = flushed["bssids"]["aa:bb:cc:dd:ee:01"]
        self.assertEqual(bssid_stats["count"], 6)
        # Valid RSSI samples: -60 and -120 -> mean -90.0
        self.assertEqual(bssid_stats["rssi_mean_dbm"], -90.0)
        self.assertEqual(bssid_stats["rssi_min_dbm"], -120)
        self.assertEqual(bssid_stats["rssi_max_dbm"], -60)
        # Valid noise samples: -95, -90, -127 -> mean -104.0
        self.assertEqual(bssid_stats["noise_mean_dbm"], -104.0)

        # Bin with only sentinel signal/noise leaves stats as None
        agg_only_bad = wmp.RssiBinAggregator(bin_ms=100)
        for idx, bad_val in enumerate((0, -128, 127)):
            pkt = _build_beacon_frame(
                bssid="aa:bb:cc:dd:ee:02",
                signal_dbm=bad_val,
                noise_dbm=bad_val,
            )
            parsed = wmp.parse_radiotap_frame(pkt, ts=30.01 + idx * 0.01)
            self.assertIsNotNone(parsed)
            assert parsed is not None
            agg_only_bad.add_frame(parsed)
        only_bad_bin = agg_only_bad.flush()
        self.assertIsNotNone(only_bad_bin)
        assert only_bad_bin is not None
        stats = only_bad_bin["bssids"]["aa:bb:cc:dd:ee:02"]
        self.assertEqual(stats["count"], 3)
        self.assertIsNone(stats["rssi_mean_dbm"])
        self.assertIsNone(stats["rssi_min_dbm"])
        self.assertIsNone(stats["rssi_max_dbm"])
        self.assertIsNone(stats["noise_mean_dbm"])

    def test_rssi_bin_aggregator_exact_unix_epoch_100ms_boundaries(self) -> None:
        pkt = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-55, noise_dbm=-92)
        base_ms = 1750000000000  # 1750000000.0 s
        for i in range(100):
            start_ms = base_ms + i * 100
            end_ms = start_ms + 100
            ts = start_ms / 1000.0
            frame = wmp.parse_radiotap_frame(pkt, ts=ts)
            self.assertIsNotNone(frame)
            assert frame is not None
            agg = wmp.RssiBinAggregator(bin_ms=100)
            self.assertIsNone(agg.add_frame(frame))
            rec = agg.flush()
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertEqual(rec["bin_start_ts"], start_ms / 1000.0)
            self.assertEqual(rec["bin_end_ts"], end_ms / 1000.0)
            self.assertLessEqual(rec["bin_start_ts"], ts)
            self.assertLess(ts, rec["bin_end_ts"])

    def test_rssi_bin_aggregator_small_decimal_and_subms_boundaries(self) -> None:
        pkt = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-55, noise_dbm=-92)

        # Small decimal boundaries: 0.0 to 1.9 in 0.1 s steps
        for i in range(20):
            ts = i / 10.0
            frame = wmp.parse_radiotap_frame(pkt, ts=ts)
            self.assertIsNotNone(frame)
            assert frame is not None
            agg = wmp.RssiBinAggregator(bin_ms=100)
            self.assertIsNone(agg.add_frame(frame))
            rec = agg.flush()
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertEqual(rec["bin_start_ts"], (i * 100) / 1000.0)
            self.assertEqual(rec["bin_end_ts"], ((i + 1) * 100) / 1000.0)
            self.assertLessEqual(rec["bin_start_ts"], ts)
            self.assertLess(ts, rec["bin_end_ts"])

        # Sub-millisecond timestamps just before a 100 ms boundary stay in the preceding bin
        for ts, expected_start, expected_end in (
            (0.099999, 0.0, 0.1),
            (0.299999, 0.2, 0.3),
            (1750000000.099999, 1750000000.0, 1750000000.1),
        ):
            frame = wmp.parse_radiotap_frame(pkt, ts=ts)
            self.assertIsNotNone(frame)
            assert frame is not None
            agg = wmp.RssiBinAggregator(bin_ms=100)
            self.assertIsNone(agg.add_frame(frame))
            rec = agg.flush()
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertEqual(rec["bin_start_ts"], expected_start)
            self.assertEqual(rec["bin_end_ts"], expected_end)
            self.assertLessEqual(rec["bin_start_ts"], ts)
            self.assertLess(ts, rec["bin_end_ts"])

    def test_rssi_bin_aggregator_non_100ms_widths_and_negative_timestamps(self) -> None:
        pkt = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-55, noise_dbm=-92)

        # Non-100 ms bin widths
        for bin_ms, ts, expected_start, expected_end in (
            (50, 0.15, 0.15, 0.2),
            (250, 0.75, 0.75, 1.0),
            (300, 0.3, 0.3, 0.6),
            (300, 0.6, 0.6, 0.9),
            (300, 0.9, 0.9, 1.2),
            (1000, 1750000001.0, 1750000001.0, 1750000002.0),
        ):
            frame = wmp.parse_radiotap_frame(pkt, ts=ts)
            self.assertIsNotNone(frame)
            assert frame is not None
            agg = wmp.RssiBinAggregator(bin_ms=bin_ms)
            self.assertIsNone(agg.add_frame(frame))
            rec = agg.flush()
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertEqual(rec["bin_ms"], bin_ms)
            self.assertEqual(rec["bin_start_ts"], expected_start)
            self.assertEqual(rec["bin_end_ts"], expected_end)
            self.assertLessEqual(rec["bin_start_ts"], ts)
            self.assertLess(ts, rec["bin_end_ts"])

        # Negative timestamps
        for ts, expected_start, expected_end in (
            (-0.05, -0.1, 0.0),
            (-0.1, -0.1, 0.0),
            (-0.100001, -0.2, -0.1),
            (-0.3, -0.3, -0.2),
        ):
            frame = wmp.parse_radiotap_frame(pkt, ts=ts)
            self.assertIsNotNone(frame)
            assert frame is not None
            agg = wmp.RssiBinAggregator(bin_ms=100)
            self.assertIsNone(agg.add_frame(frame))
            rec = agg.flush()
            self.assertIsNotNone(rec)
            assert rec is not None
            self.assertEqual(rec["bin_start_ts"], expected_start)
            self.assertEqual(rec["bin_end_ts"], expected_end)
            self.assertLessEqual(rec["bin_start_ts"], ts)
            self.assertLess(ts, rec["bin_end_ts"])

    def test_non_finite_and_invalid_timestamps_rejected_by_parser_and_aggregator(self) -> None:
        pkt = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-52, noise_dbm=-94)

        invalid_ts_values: list[object] = [
            float("nan"),
            float("inf"),
            float("-inf"),
            True,
            False,
            "1750000000.1",
            "not-a-number",
            1 + 2j,
            object(),
        ]
        for bad_ts in invalid_ts_values:
            self.assertIsNone(wmp.parse_radiotap_frame(pkt, ts=bad_ts))  # type: ignore[arg-type]

        # Valid open bin must remain intact when direct RadiotapFrame has invalid/non-finite ts
        agg = wmp.RssiBinAggregator(bin_ms=100)
        valid_frame = wmp.parse_radiotap_frame(pkt, ts=10.1)
        self.assertIsNotNone(valid_frame)
        assert valid_frame is not None
        self.assertIsNone(agg.add_frame(valid_frame))

        for bad_ts in (*invalid_ts_values, None, 1e308):
            bad_frame = wmp.RadiotapFrame(
                **{
                    **valid_frame.__dict__,
                    "ts": bad_ts,  # type: ignore[arg-type]
                    "bssid": "ba:ad:00:00:00:01",
                    "signal_dbm": -99,
                }
            )
            self.assertIsNone(agg.add_frame(bad_frame))

        flushed = agg.flush()
        self.assertIsNotNone(flushed)
        assert flushed is not None
        self.assertEqual(flushed["bin_start_ts"], 10.1)
        self.assertEqual(flushed["bin_end_ts"], 10.2)
        self.assertEqual(flushed["frame_count"], 1)
        self.assertEqual(list(flushed["bssids"].keys()), ["aa:bb:cc:dd:ee:01"])
        self.assertEqual(flushed["bssids"]["aa:bb:cc:dd:ee:01"]["rssi_mean_dbm"], -52.0)

    def test_rssi_bin_aggregator_drops_backward_timestamps_without_rewinding(self) -> None:
        agg = wmp.RssiBinAggregator(bin_ms=100)
        pkt_a = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-50, noise_dbm=-92)
        pkt_old = _build_beacon_frame(bssid="ba:ad:00:00:00:01", signal_dbm=-95, noise_dbm=-92)

        f1 = wmp.parse_radiotap_frame(pkt_a, ts=1000.51)
        f2 = wmp.parse_radiotap_frame(pkt_a, ts=1000.55)
        f_back = wmp.parse_radiotap_frame(pkt_old, ts=1000.12)
        f3 = wmp.parse_radiotap_frame(pkt_a, ts=1000.58)
        assert f1 is not None and f2 is not None and f_back is not None and f3 is not None

        self.assertIsNone(agg.add_frame(f1))
        self.assertIsNone(agg.add_frame(f2))
        # Mid-bin step-back must not flush or rewind the active bin
        self.assertIsNone(agg.add_frame(f_back))
        self.assertEqual(agg.out_of_order_frames, 1)
        self.assertIsNone(agg.add_frame(f3))

        # Advancing to a newer bin flushes the intact 1000.5 bin once
        f_next = wmp.parse_radiotap_frame(pkt_a, ts=1000.61)
        assert f_next is not None
        emitted = agg.add_frame(f_next)
        self.assertIsNotNone(emitted)
        assert emitted is not None
        self.assertEqual(emitted["bin_start_ts"], 1000.5)
        self.assertEqual(emitted["bin_end_ts"], 1000.6)
        self.assertEqual(emitted["frame_count"], 3)
        self.assertEqual(list(emitted["bssids"].keys()), ["aa:bb:cc:dd:ee:01"])
        self.assertEqual(emitted["bssids"]["aa:bb:cc:dd:ee:01"]["rssi_mean_dbm"], -50.0)

        # A backward frame after rollover is also dropped without corrupting 1000.6
        f_late_prev = wmp.parse_radiotap_frame(pkt_old, ts=1000.59)
        assert f_late_prev is not None
        self.assertIsNone(agg.add_frame(f_late_prev))
        self.assertEqual(agg.out_of_order_frames, 2)

        final = agg.flush()
        self.assertIsNotNone(final)
        assert final is not None
        self.assertEqual(final["bin_start_ts"], 1000.6)
        self.assertEqual(final["frame_count"], 1)
        self.assertEqual(list(final["bssids"].keys()), ["aa:bb:cc:dd:ee:01"])

    def test_rssi_bin_aggregator_drops_post_flush_replay_and_handles_zero_bin(self) -> None:
        agg = wmp.RssiBinAggregator(bin_ms=100)
        pkt = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-55, noise_dbm=-92)

        f1 = wmp.parse_radiotap_frame(pkt, ts=1000.51)
        assert f1 is not None
        self.assertIsNone(agg.add_frame(f1))
        first = agg.flush()
        self.assertIsNotNone(first)
        assert first is not None
        self.assertEqual(first["bin_start_ts"], 1000.5)
        self.assertEqual(first["frame_count"], 1)

        # Repeated empty flush must preserve _last_flushed_bin_idx
        self.assertIsNone(agg.flush())

        # Replaying same-bin or earlier-bin timestamps after flush must be dropped
        for replay_ts in (1000.59, 1000.50, 1000.12):
            replay = wmp.parse_radiotap_frame(pkt, ts=replay_ts)
            assert replay is not None
            self.assertIsNone(agg.add_frame(replay))
        self.assertEqual(agg.out_of_order_frames, 3)
        self.assertIsNone(agg.flush())

        # Strictly newer bin opens and flushes normally
        f_newer = wmp.parse_radiotap_frame(pkt, ts=1000.62)
        assert f_newer is not None
        self.assertIsNone(agg.add_frame(f_newer))
        second = agg.flush()
        self.assertIsNotNone(second)
        assert second is not None
        self.assertEqual(second["bin_start_ts"], 1000.6)
        self.assertEqual(second["frame_count"], 1)

        # Verify bin_idx == 0 is guarded properly after flush (not treated as falsy)
        agg_zero = wmp.RssiBinAggregator(bin_ms=100)
        f_zero = wmp.parse_radiotap_frame(pkt, ts=0.05)
        f_zero_replay = wmp.parse_radiotap_frame(pkt, ts=0.08)
        f_neg_replay = wmp.parse_radiotap_frame(pkt, ts=-0.05)
        assert f_zero is not None and f_zero_replay is not None and f_neg_replay is not None
        self.assertIsNone(agg_zero.add_frame(f_zero))
        zero_rec = agg_zero.flush()
        self.assertIsNotNone(zero_rec)
        assert zero_rec is not None
        self.assertEqual(zero_rec["bin_start_ts"], 0.0)
        self.assertIsNone(agg_zero.add_frame(f_zero_replay))
        self.assertIsNone(agg_zero.add_frame(f_neg_replay))
        self.assertEqual(agg_zero.out_of_order_frames, 2)
        self.assertIsNone(agg_zero.flush())

    def test_dot11_rejects_reserved_ext_type_and_truncated_mac_headers(self) -> None:
        rt = _build_radiotap(present_words=[1 << 5], fields=struct.pack("<b", -65))

        # Reserved frame_type == 3 (ext) must be rejected regardless of length
        ext_fc = (3 << 2) | (0 << 4)
        self.assertIsNone(wmp.parse_dot11_header(struct.pack("<H", ext_fc)))
        self.assertIsNone(wmp.parse_dot11_header(struct.pack("<H", ext_fc) + b"\x00" * 22))
        self.assertIsNone(wmp.parse_radiotap_frame(rt + struct.pack("<H", ext_fc) + b"\x00" * 22, ts=1.0))

        # Control CTS (12) and ACK (13) require >= 10 bytes
        for subtype in (12, 13):
            ctrl_fc = (1 << 2) | (subtype << 4)
            self.assertIsNone(wmp.parse_dot11_header(struct.pack("<H", ctrl_fc)))
            self.assertIsNone(wmp.parse_dot11_header(struct.pack("<H", ctrl_fc) + b"\x00" * 7))  # 9 bytes
            valid = wmp.parse_dot11_header(
                struct.pack("<HH", ctrl_fc, 0) + _mac_bytes("aa:aa:aa:aa:aa:aa")
            )
            self.assertIsNotNone(valid)

        # Other Control frames (e.g. RTS=11, PS-Poll=10) require >= 16 bytes
        for subtype in (10, 11):
            ctrl_fc = (1 << 2) | (subtype << 4)
            self.assertIsNone(wmp.parse_dot11_header(struct.pack("<H", ctrl_fc) + b"\x00" * 8))   # 10 bytes
            self.assertIsNone(wmp.parse_dot11_header(struct.pack("<H", ctrl_fc) + b"\x00" * 13))  # 15 bytes
            valid = wmp.parse_dot11_header(
                struct.pack("<HH", ctrl_fc, 0)
                + _mac_bytes("aa:aa:aa:aa:aa:aa")
                + _mac_bytes("bb:bb:bb:bb:bb:bb")
            )
            self.assertIsNotNone(valid)

        # Management (type=0) and Data (type=2) require >= 22 bytes
        for ftype, subtype in ((0, 8), (2, 0)):
            fc = (ftype << 2) | (subtype << 4)
            self.assertIsNone(wmp.parse_dot11_header(struct.pack("<H", fc)))
            self.assertIsNone(wmp.parse_dot11_header(struct.pack("<H", fc) + b"\x00" * 19))  # 21 bytes
            valid_22 = wmp.parse_dot11_header(
                struct.pack("<HH", fc, 0)
                + _mac_bytes("ff:ff:ff:ff:ff:ff")
                + _mac_bytes("11:22:33:44:55:66")
                + _mac_bytes("aa:bb:cc:dd:ee:ff")
            )
            self.assertIsNotNone(valid_22)


class TestConModeLifecycleAndStandby(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="wifi_monitor_probe_test_")
        self.con_mode = os.path.join(self.tmpdir, "con_mode")
        self.lockfile = os.path.join(self.tmpdir, "probe.lock")
        self.state_file = os.path.join(self.tmpdir, "con_mode_state.json")
        self.jsonl_file = os.path.join(self.tmpdir, "capture.jsonl")
        self.sys_net_dir = os.path.join(self.tmpdir, "sys_class_net")
        os.makedirs(os.path.join(self.sys_net_dir, "wlan0"), exist_ok=True)
        with open(os.path.join(self.sys_net_dir, "wlan0", "type"), "w", encoding="utf-8") as fh:
            fh.write("1\n")
        self.usb_state = os.path.join(self.tmpdir, "usb_state")
        self.usb_functions = os.path.join(self.tmpdir, "usb_functions")
        with open(self.usb_state, "w", encoding="utf-8") as fh:
            fh.write("CONFIGURED\n")
        with open(self.usb_functions, "w", encoding="utf-8") as fh:
            fh.write("adb\n")
        self.commands_seen: list[list[str]] = []

    def _ok_runner(self, cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
        self.commands_seen.append(list(cmd))
        if list(cmd)[:3] == ["ip", "link", "set"]:
            return wmp.CommandResult(returncode=0)
        return wmp.CommandResult(returncode=1, stderr="unavailable")

    def _safe_kwargs(self) -> dict:
        return {
            "env": {},
            "usb_state_path": self.usb_state,
            "usb_functions_path": self.usb_functions,
            "command_runner": self._ok_runner,
            "sys_net_dir": self.sys_net_dir,
            "sta_settle_timeout_s": 0.1,
            "sta_settle_poll_s": 0.005,
        }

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
            **self._safe_kwargs(),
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
                **self._safe_kwargs(),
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
                **self._safe_kwargs(),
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
                **self._safe_kwargs(),
            )
            self.assertEqual(observed_during_capture, ["4"])
            self.assertEqual(self._read_sysfs(), prior)
            self.assertFalse(os.path.exists(self.state_file))
            self.assertEqual(res["status"], wmp.STATUS_LIVE)
            self.assertEqual(res["frames_parsed"], 3)
            self.assertEqual(res["bssid_count"], 2)
            self.assertTrue(res["restore"]["restored"])
            self.assertTrue(res["restore"]["iface_up"])
            self.assertEqual(res["restore"]["verified_con_mode"], int(prior))
            self.assertTrue(source.closed)
        self.assertIn(["ip", "link", "set", "dev", "wlan0", "up"], self.commands_seen)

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
            **self._safe_kwargs(),
        )
        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], wmp.REASON_RAW_SOCKET_UNAVAILABLE)
        self.assertEqual(self._read_sysfs(), "0")
        self.assertTrue(res["restore"]["restored"])
        self.assertTrue(res["restore"]["iface_up"])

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
            **self._safe_kwargs(),
        )
        self.assertEqual(observed_in_monitor, ["4"])
        self.assertEqual(res["received_signal"], signal.SIGTERM)
        self.assertEqual(self._read_sysfs(), "0")
        self.assertFalse(os.path.exists(self.state_file))
        self.assertTrue(res["restore"]["restored"])
        self.assertTrue(res["restore"]["iface_up"])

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
            "def ok_runner(cmd, timeout_s=5.0):\n"
            "    if list(cmd)[:3] == ['ip', 'link', 'set']:\n"
            "        return wmp.CommandResult(returncode=0)\n"
            "    return wmp.CommandResult(returncode=1)\n"
            "wmp.run_capture(\n"
            "    allow_monitor_mode=True,\n"
            "    duration_s=30.0,\n"
            f"    con_mode_path={self.con_mode!r},\n"
            f"    lockfile={self.lockfile!r},\n"
            f"    state_file={self.state_file!r},\n"
            f"    jsonl_path={self.jsonl_file!r},\n"
            f"    usb_state_path={self.usb_state!r},\n"
            f"    usb_functions_path={self.usb_functions!r},\n"
            f"    sys_net_dir={self.sys_net_dir!r},\n"
            "    sta_settle_timeout_s=0.1,\n"
            "    sta_settle_poll_s=0.005,\n"
            "    env={},\n"
            "    command_runner=ok_runner,\n"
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
            **self._safe_kwargs(),
        )
        self.assertEqual(res["status"], wmp.STATUS_LIVE)
        self.assertEqual(res["reason"], wmp.REASON_WATCHDOG_RESTORED)
        self.assertTrue(res["restored"])
        self.assertTrue(res["iface_up"])
        self.assertEqual(res["restored_con_mode"], 0)
        self.assertEqual(self._read_sysfs(), "0")
        self.assertFalse(os.path.exists(self.state_file))
        self.assertIn(["ip", "link", "set", "dev", "wlan0", "up"], self.commands_seen)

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
                **self._safe_kwargs(),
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
            **self._safe_kwargs(),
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
            **self._safe_kwargs(),
        )
        self.assertEqual(res_frames["frames_parsed"], 40)
        writer_check = runtime.RotatingJsonlWriter(frames_jsonl, max_total_bytes=2048, backup_count=1)
        self.assertLessEqual(writer_check.total_bytes(), 2048)

    def test_run_capture_excludes_badfcs_and_invalid_dot11_from_bins_and_bssids(self) -> None:
        self._write_sysfs("0\n")
        real_bssid = "aa:bb:cc:dd:ee:01"
        ghost_bssid = "ba:ad:f0:0d:56:78"

        valid_beacon = _build_beacon_frame(
            bssid=real_bssid,
            signal_dbm=-50,
            noise_dbm=-90,
            flags=0x10,
        )
        badfcs_real_ap = _build_beacon_frame(
            bssid=real_bssid,
            signal_dbm=-95,
            noise_dbm=-90,
            flags=wmp.RADIOTAP_FLAG_BADFCS,
        )
        badfcs_ghost = _build_beacon_frame(
            bssid=ghost_bssid,
            signal_dbm=-99,
            noise_dbm=-90,
            flags=wmp.RADIOTAP_FLAG_BADFCS | 0x10,
        )
        rt_only = struct.pack("<BBHI", 0, 0, 8, 0)
        invalid_ver_pkt = rt_only + struct.pack("<H", 0x0003)
        ack_rt = _build_radiotap(present_words=[1 << 5], fields=struct.pack("<b", -70))
        valid_ack = ack_rt + struct.pack("<HH", (1 << 2) | (13 << 4), 0) + _mac_bytes("aa:aa:aa:aa:aa:aa")

        packets = [
            (1750000000.01, valid_beacon),
            (1750000000.02, badfcs_real_ap),
            (1750000000.03, badfcs_ghost),
            (1750000000.04, rt_only),
            (1750000000.05, invalid_ver_pkt),
            (1750000000.06, valid_ack),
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
            **self._safe_kwargs(),
        )
        self.assertEqual(res["status"], wmp.STATUS_LIVE)
        self.assertEqual(res["frames_parsed"], 2)
        self.assertEqual(res["frames_malformed"], 4)
        self.assertEqual(res["bssid_count"], 1)
        self.assertEqual(res["records_written"], 1)

        records = runtime.load_jsonl(self.jsonl_file)
        bins = [r for r in records if r.get("kind") == "rssi_bin"]
        self.assertEqual(len(bins), 1)
        b0 = bins[0]
        self.assertEqual(b0["frame_count"], 2)
        self.assertEqual(b0["unattributed_frames"], 1)
        self.assertEqual(list(b0["bssids"].keys()), [real_bssid])
        self.assertNotIn(ghost_bssid, b0["bssids"])
        self.assertEqual(b0["bssids"][real_bssid]["count"], 1)
        self.assertEqual(b0["bssids"][real_bssid]["rssi_mean_dbm"], -50.0)

        # Also verify frames mode does not persist rejected frames
        frames_jsonl = os.path.join(self.tmpdir, "frames_filtered.jsonl")
        res_frames = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=0.12,
            mode="frames",
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=frames_jsonl,
            packet_source=_FakePacketSource(packets),
            poll_timeout_s=0.01,
            **self._safe_kwargs(),
        )
        self.assertEqual(res_frames["frames_parsed"], 2)
        self.assertEqual(res_frames["frames_malformed"], 4)
        self.assertEqual(res_frames["bssid_count"], 1)
        self.assertEqual(res_frames["records_written"], 2)
        frame_records = [r for r in runtime.load_jsonl(frames_jsonl) if r.get("kind") == "frame"]
        self.assertEqual(len(frame_records), 2)
        self.assertTrue(all(r.get("bssid") != ghost_bssid for r in frame_records))
        self.assertTrue(
            all(
                r.get("flags") is None or not (r["flags"] & wmp.RADIOTAP_FLAG_BADFCS)
                for r in frame_records
            )
        )

    def test_invalid_duration_rejected(self) -> None:
        self._write_sysfs("0\n")
        for bad_duration in (
            0.0,
            -1.0,
            wmp.MAX_DURATION_S + 1.0,
            float("nan"),
            float("inf"),
            float("-inf"),
        ):
            with self.subTest(duration_s=bad_duration):
                source = _FakePacketSource([])
                with self.assertRaises(ValueError):
                    wmp.run_capture(
                        allow_monitor_mode=True,
                        duration_s=bad_duration,
                        con_mode_path=self.con_mode,
                        lockfile=self.lockfile,
                        state_file=self.state_file,
                        jsonl_path=self.jsonl_file,
                        packet_source=source,
                        **self._safe_kwargs(),
                    )
                self.assertEqual(self._read_sysfs(), "0")
                self.assertFalse(os.path.exists(self.lockfile))
                self.assertFalse(source.opened)
                self.assertFalse(source.closed)

        for cli_val in ("nan", "inf", "-inf"):
            with self.subTest(cli_duration_s=cli_val):
                stderr_buf = io.StringIO()
                with mock.patch("sys.stderr", stderr_buf):
                    rc = wmp.main(
                        [
                            "--allow-monitor-mode",
                            f"--duration-s={cli_val}",
                            "--con-mode-path",
                            self.con_mode,
                            "--usb-state-path",
                            self.usb_state,
                            "--usb-functions-path",
                            self.usb_functions,
                            "--lockfile",
                            self.lockfile,
                            "--state-file",
                            self.state_file,
                            "--jsonl",
                            self.jsonl_file,
                        ]
                    )
                self.assertEqual(rc, 2)
                self.assertIn("duration_s", stderr_buf.getvalue())
                self.assertEqual(self._read_sysfs(), "0")

    def test_invalid_bin_ms_rejected_upfront_in_binned_mode(self) -> None:
        self._write_sysfs("0\n")
        for bad_bin_ms in (0, -10):
            source = _FakePacketSource([])
            with self.assertRaisesRegex(ValueError, "Invalid bin_ms"):
                wmp.run_capture(
                    allow_monitor_mode=True,
                    duration_s=0.1,
                    mode="binned",
                    bin_ms=bad_bin_ms,
                    con_mode_path=self.con_mode,
                    lockfile=self.lockfile,
                    state_file=self.state_file,
                    jsonl_path=self.jsonl_file,
                    packet_source=source,
                    **self._safe_kwargs(),
                )
            self.assertEqual(self._read_sysfs(), "0")
            self.assertFalse(os.path.exists(self.lockfile))
            self.assertFalse(source.opened)
            self.assertFalse(source.closed)

    def test_watchdog_only_bypasses_duration_and_bin_ms_validation(self) -> None:
        self._write_sysfs("0\n")
        res = wmp.run_capture(
            watchdog_only=True,
            duration_s=float("nan"),
            mode="binned",
            bin_ms=0,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            **self._safe_kwargs(),
        )
        self.assertEqual(res["kind"], "watchdog")
        self.assertEqual(res["status"], wmp.STATUS_LIVE)

    def test_frames_mode_allows_non_positive_bin_ms(self) -> None:
        self._write_sysfs("0\n")
        pkt = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-55)
        source = _FakePacketSource([(1750000000.01, pkt)])
        res = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=0.05,
            mode="frames",
            bin_ms=0,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            packet_source=source,
            poll_timeout_s=0.01,
            **self._safe_kwargs(),
        )
        self.assertEqual(res["status"], wmp.STATUS_LIVE)
        self.assertEqual(res["frames_parsed"], 1)
        self.assertIsNone(res["bin_ms"])
        self.assertTrue(source.opened)
        self.assertTrue(source.closed)

    def test_cli_main_returns_exit_code_2_on_invalid_duration_or_bin_ms(self) -> None:
        cases = [
            ["--allow-monitor-mode", "--duration-s", "nan"],
            ["--allow-monitor-mode", "--duration-s", "inf"],
            ["--allow-monitor-mode", "--duration-s=-inf"],
            ["--allow-monitor-mode", "--mode", "binned", "--bin-ms", "0"],
            ["--allow-monitor-mode", "--mode", "binned", "--bin-ms=-5"],
        ]
        for argv in cases:
            stderr_buf = io.StringIO()
            with mock.patch.object(sys, "stderr", stderr_buf):
                rc = wmp.main(
                    argv
                    + [
                        "--con-mode-path",
                        self.con_mode,
                        "--lockfile",
                        self.lockfile,
                        "--state-file",
                        self.state_file,
                        "--jsonl",
                        self.jsonl_file,
                    ]
                )
            self.assertEqual(rc, 2, f"Expected exit code 2 for {argv}, got {rc}")
            self.assertIn("error=", stderr_buf.getvalue())

    def test_source_closed_and_con_mode_restored_when_post_open_setup_raises(self) -> None:
        self._write_sysfs("0\n")
        source = _FakePacketSource([])
        with (
            mock.patch.object(
                wmp,
                "RssiBinAggregator",
                side_effect=RuntimeError("post-open setup failure"),
            ),
            self.assertRaisesRegex(RuntimeError, "post-open setup failure"),
        ):
            wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.1,
                mode="binned",
                bin_ms=100,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
                packet_source=source,
                **self._safe_kwargs(),
            )
        self.assertTrue(source.opened)
        self.assertTrue(source.closed)
        self.assertEqual(self._read_sysfs(), "0")
        self.assertFalse(os.path.exists(self.state_file))

    def test_source_closed_before_restore_on_final_bin_write_oserror(self) -> None:
        self._write_sysfs("0\n")
        events: list[str] = []
        pkt = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-52, noise_dbm=-90)
        source = _FakePacketSource(
            [(1750000000.01, pkt)],
            on_close=lambda: events.append("source_close"),
        )
        orig_restore = wmp.ConModeController.restore

        def _tracked_restore(ctrl_self):
            events.append("restore")
            self.assertTrue(source.closed)
            return orig_restore(ctrl_self)

        with (
            mock.patch.object(
                wmp.RotatingJsonlWriter,
                "append",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ),
            mock.patch.object(wmp.ConModeController, "restore", autospec=True, side_effect=_tracked_restore),
        ):
            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.05,
                mode="binned",
                bin_ms=100,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
                packet_source=source,
                poll_timeout_s=0.01,
                **self._safe_kwargs(),
            )

        self.assertEqual(events, ["source_close", "restore"])
        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], wmp.REASON_STORAGE_WRITE_FAILED)
        self.assertEqual(res["detail"], f"OSError:{errno.ENOSPC}")
        self.assertEqual(res["frames_parsed"], 1)
        self.assertEqual(res["records_written"], 0)
        self.assertTrue(res["restore"]["restored"])
        self.assertEqual(self._read_sysfs(), "0")

    def test_in_loop_writer_oserror_reports_storage_error_in_frames_and_binned_modes(self) -> None:
        pkt1 = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-50, noise_dbm=-90)
        pkt2 = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:02", signal_dbm=-60, noise_dbm=-90)

        for mode, packets in (
            ("frames", [(1750000000.01, pkt1)]),
            ("binned", [(1750000000.01, pkt1), (1750000000.25, pkt2)]),
        ):
            with self.subTest(mode=mode):
                self._write_sysfs("0\n")
                events: list[str] = []
                source = _FakePacketSource(
                    packets,
                    on_close=lambda: events.append("source_close"),
                )
                orig_restore = wmp.ConModeController.restore

                def _tracked_restore(ctrl_self):
                    events.append("restore")
                    self.assertTrue(source.closed)
                    return orig_restore(ctrl_self)

                with (
                    mock.patch.object(
                        wmp.RotatingJsonlWriter,
                        "append",
                        side_effect=OSError(errno.ENOSPC, "No space left on device"),
                    ),
                    mock.patch.object(
                        wmp.ConModeController,
                        "restore",
                        autospec=True,
                        side_effect=_tracked_restore,
                    ),
                ):
                    res = wmp.run_capture(
                        allow_monitor_mode=True,
                        duration_s=0.1,
                        mode=mode,
                        bin_ms=100,
                        con_mode_path=self.con_mode,
                        lockfile=self.lockfile,
                        state_file=self.state_file,
                        jsonl_path=self.jsonl_file,
                        packet_source=source,
                        poll_timeout_s=0.01,
                        **self._safe_kwargs(),
                    )

                self.assertEqual(events, ["source_close", "restore"])
                self.assertEqual(res["status"], wmp.STATUS_STANDBY)
                self.assertEqual(res["reason"], wmp.REASON_STORAGE_WRITE_FAILED)
                self.assertNotEqual(res["reason"], wmp.REASON_RAW_SOCKET_UNAVAILABLE)
                self.assertEqual(res["detail"], f"OSError:{errno.ENOSPC}")
                self.assertTrue(res["restore"]["restored"])
                self.assertEqual(self._read_sysfs(), "0")

    def test_summary_writer_oserror_records_storage_error_and_returns_summary(self) -> None:
        self._write_sysfs("0\n")
        pkt = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-55, noise_dbm=-90)
        source = _FakePacketSource([(1750000000.01, pkt)])
        orig_append = wmp.RotatingJsonlWriter.append

        def _fail_only_summary(writer_self, record):
            if record.get("kind") == "summary":
                raise OSError(errno.ENOSPC, "No space left on device")
            return orig_append(writer_self, record)

        with mock.patch.object(
            wmp.RotatingJsonlWriter,
            "append",
            autospec=True,
            side_effect=_fail_only_summary,
        ):
            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.05,
                mode="frames",
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
                packet_source=source,
                poll_timeout_s=0.01,
                **self._safe_kwargs(),
            )

        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], wmp.REASON_STORAGE_WRITE_FAILED)
        self.assertEqual(res["detail"], f"OSError:{errno.ENOSPC}")
        self.assertEqual(res["frames_parsed"], 1)
        self.assertEqual(res["records_written"], 1)
        self.assertTrue(res["restore"]["restored"])
        self.assertEqual(self._read_sysfs(), "0")

    def test_socket_oserror_preserved_when_flush_and_summary_writes_also_fail(self) -> None:
        self._write_sysfs("0\n")
        events: list[str] = []
        pkt = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-52, noise_dbm=-90)

        def _on_recv(idx: int) -> None:
            if idx >= 1:
                raise OSError(errno.ENETDOWN, "Network is down")

        source = _FakePacketSource(
            [(1750000000.01, pkt)],
            on_recv=_on_recv,
            on_close=lambda: events.append("source_close"),
        )
        orig_restore = wmp.ConModeController.restore

        def _tracked_restore(ctrl_self):
            events.append("restore")
            self.assertTrue(source.closed)
            return orig_restore(ctrl_self)

        with (
            mock.patch.object(
                wmp.RotatingJsonlWriter,
                "append",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ),
            mock.patch.object(
                wmp.ConModeController,
                "restore",
                autospec=True,
                side_effect=_tracked_restore,
            ),
        ):
            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.2,
                mode="binned",
                bin_ms=100,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
                packet_source=source,
                poll_timeout_s=0.01,
                **self._safe_kwargs(),
            )

        self.assertEqual(events, ["source_close", "restore"])
        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], wmp.REASON_RAW_SOCKET_UNAVAILABLE)
        self.assertEqual(res["detail"], f"OSError:{errno.ENETDOWN}")
        self.assertTrue(res["restore"]["restored"])
        self.assertEqual(self._read_sysfs(), "0")

    def test_restore_failure_after_storage_write_error_keeps_standby_and_exits_1(self) -> None:
        self._write_sysfs("0\n")
        pkt = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-52, noise_dbm=-90)
        source = _FakePacketSource([(1750000000.01, pkt)])
        stdout_buf = io.StringIO()

        with (
            mock.patch.object(wmp, "RawPacketSource", return_value=source),
            mock.patch.object(
                wmp,
                "check_transport_safety",
                return_value={"safe": True, "reason": "OK"},
            ),
            mock.patch.object(
                wmp.RotatingJsonlWriter,
                "append",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ),
            mock.patch.object(
                wmp.ConModeController,
                "restore",
                return_value={"restored": False, "target": 0, "error": "con_mode_restore_failed"},
            ),
            mock.patch("sys.stdout", stdout_buf),
        ):
            rc = wmp.main(
                [
                    "--allow-monitor-mode",
                    "--duration-s",
                    "0.05",
                    "--mode",
                    "frames",
                    "--con-mode-path",
                    self.con_mode,
                    "--usb-state-path",
                    self.usb_state,
                    "--usb-functions-path",
                    self.usb_functions,
                    "--lockfile",
                    self.lockfile,
                    "--state-file",
                    self.state_file,
                    "--jsonl",
                    self.jsonl_file,
                    "--json",
                ]
            )

        self.assertEqual(rc, 1)
        summary = json.loads(stdout_buf.getvalue().strip())
        self.assertEqual(summary["status"], wmp.STATUS_STANDBY)
        self.assertEqual(summary["reason"], wmp.REASON_STORAGE_WRITE_FAILED)
        self.assertEqual(summary["restore"]["error"], "con_mode_restore_failed")
        self.assertTrue(source.closed)


class TestRawPacketSourceAndHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="wifi_monitor_probe_harden_")
        self.con_mode = os.path.join(self.tmpdir, "con_mode")
        self.lockfile = os.path.join(self.tmpdir, "probe.lock")
        self.state_file = os.path.join(self.tmpdir, "con_mode_state.json")
        self.jsonl_file = os.path.join(self.tmpdir, "capture.jsonl")
        self.sys_net_dir = os.path.join(self.tmpdir, "sys_class_net")
        os.makedirs(self.sys_net_dir, exist_ok=True)
        self.sta_sys_net_dir = os.path.join(self.tmpdir, "sta_sys_class_net")
        os.makedirs(os.path.join(self.sta_sys_net_dir, "wlan0"), exist_ok=True)
        with open(os.path.join(self.sta_sys_net_dir, "wlan0", "type"), "w", encoding="utf-8") as fh:
            fh.write("1\n")
        self.usb_state = os.path.join(self.tmpdir, "usb_state")
        self.usb_functions = os.path.join(self.tmpdir, "usb_functions")
        with open(self.usb_state, "w", encoding="utf-8") as fh:
            fh.write("CONFIGURED\n")
        with open(self.usb_functions, "w", encoding="utf-8") as fh:
            fh.write("adb\n")
        self.commands_seen: list[list[str]] = []

    def _ok_runner(self, cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
        self.commands_seen.append(list(cmd))
        if list(cmd)[:3] == ["ip", "link", "set"]:
            return wmp.CommandResult(returncode=0)
        return wmp.CommandResult(returncode=1, stderr="unavailable")

    def _safe_kwargs(self) -> dict:
        return {
            "env": {},
            "usb_state_path": self.usb_state,
            "usb_functions_path": self.usb_functions,
            "command_runner": self._ok_runner,
            "sys_net_dir": self.sta_sys_net_dir,
            "sta_settle_timeout_s": 0.1,
            "sta_settle_poll_s": 0.005,
        }

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_sysfs(self, val: str) -> None:
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write(val)

    def _read_sysfs(self) -> str:
        with open(self.con_mode, "r", encoding="utf-8") as fh:
            return fh.read().strip()

    def _set_iface_type(self, iface: str, type_str: str) -> None:
        iface_dir = os.path.join(self.sys_net_dir, iface)
        os.makedirs(iface_dir, exist_ok=True)
        with open(os.path.join(iface_dir, "type"), "w", encoding="utf-8") as fh:
            fh.write(type_str)

    def test_open_polls_missing_and_non_radiotap_then_sets_iff_up_before_bind(self) -> None:
        call_order: list[str] = []
        poll_count = {"n": 0}

        def _fake_sleep(_s: float) -> None:
            poll_count["n"] += 1
            if poll_count["n"] == 1:
                self._set_iface_type("wlan0", "1\n")
            elif poll_count["n"] == 2:
                self._set_iface_type("wlan0", "803\n")

        fake_sock = mock.MagicMock()
        fake_sock.fileno.return_value = 42
        fake_sock.bind.side_effect = lambda addr: call_order.append(f"bind:{addr}")
        fake_sock.setblocking.side_effect = lambda flag: call_order.append(f"setblocking:{flag}")

        seen_ioctls: list[tuple[int, int]] = []

        def _fake_ioctl(fd: int, req: int, arg: bytes) -> bytes:
            self.assertEqual(fd, 42)
            if req == wmp.SIOCGIFFLAGS:
                call_order.append("SIOCGIFFLAGS")
                seen_ioctls.append((req, 0))
                return struct.pack("16sH22x", b"wlan0", 0x1002)  # IFF_UP not set
            if req == wmp.SIOCSIFFLAGS:
                (flags,) = struct.unpack_from("H", arg, 16)
                call_order.append(f"SIOCSIFFLAGS:{flags:#x}")
                seen_ioctls.append((req, flags))
                return arg
            raise AssertionError(f"Unexpected ioctl request: {req:#x}")

        src = wmp.RawPacketSource(
            iface="wlan0",
            settle_timeout_s=1.0,
            settle_poll_s=0.01,
            sys_net_dir=self.sys_net_dir,
        )
        with (
            mock.patch.object(wmp.time, "sleep", side_effect=_fake_sleep),
            mock.patch.object(wmp.socket, "socket", return_value=fake_sock),
            mock.patch.object(wmp.fcntl, "ioctl", side_effect=_fake_ioctl),
        ):
            src.open()

        self.assertEqual(poll_count["n"], 2)
        self.assertEqual(seen_ioctls, [(wmp.SIOCGIFFLAGS, 0), (wmp.SIOCSIFFLAGS, 0x1003)])
        self.assertEqual(
            call_order,
            ["SIOCGIFFLAGS", "SIOCSIFFLAGS:0x1003", "bind:('wlan0', 0)", "setblocking:False"],
        )
        src.close()
        fake_sock.close.assert_called_once()

    def test_open_skips_siocsifflags_when_already_up(self) -> None:
        self._set_iface_type("wlan0", "803\n")
        fake_sock = mock.MagicMock()
        fake_sock.fileno.return_value = 7

        def _fake_ioctl(fd: int, req: int, arg: bytes) -> bytes:
            self.assertEqual(req, wmp.SIOCGIFFLAGS)
            return struct.pack("16sH22x", b"wlan0", 0x1003)  # IFF_UP already set

        src = wmp.RawPacketSource(
            iface="wlan0",
            settle_timeout_s=0.2,
            settle_poll_s=0.01,
            sys_net_dir=self.sys_net_dir,
        )
        with (
            mock.patch.object(wmp.socket, "socket", return_value=fake_sock),
            mock.patch.object(wmp.fcntl, "ioctl", side_effect=_fake_ioctl) as ioctl_mock,
        ):
            src.open()

        ioctl_mock.assert_called_once()
        fake_sock.bind.assert_called_once_with(("wlan0", 0))
        fake_sock.setblocking.assert_called_once_with(False)

    def test_open_times_out_when_non_radiotap_or_missing(self) -> None:
        # Missing interface retries until timeout
        src_missing = wmp.RawPacketSource(
            iface="wlan0",
            settle_timeout_s=0.03,
            settle_poll_s=0.01,
            sys_net_dir=self.sys_net_dir,
        )
        with self.assertRaises(OSError) as ctx_missing:
            src_missing.open()
        self.assertEqual(ctx_missing.exception.errno, errno.ETIMEDOUT)

        # Interface stuck in Ethernet/STA type 1 times out
        self._set_iface_type("wlan0", "1\n")
        src_sta = wmp.RawPacketSource(
            iface="wlan0",
            settle_timeout_s=0.03,
            settle_poll_s=0.01,
            sys_net_dir=self.sys_net_dir,
        )
        with self.assertRaises(OSError) as ctx_sta:
            src_sta.open()
        self.assertEqual(ctx_sta.exception.errno, errno.ETIMEDOUT)

    def test_open_ioctl_failure_closes_socket_and_degrades_run_capture_to_standby(self) -> None:
        self._write_sysfs("0\n")
        self._set_iface_type("wlan0", "803\n")
        fake_sock = mock.MagicMock()
        fake_sock.fileno.return_value = 9

        src = wmp.RawPacketSource(
            iface="wlan0",
            settle_timeout_s=0.2,
            settle_poll_s=0.01,
            sys_net_dir=self.sys_net_dir,
        )
        with (
            mock.patch.object(wmp.socket, "socket", return_value=fake_sock),
            mock.patch.object(
                wmp.fcntl,
                "ioctl",
                side_effect=OSError(errno.EPERM, "Operation not permitted"),
            ),
        ):
            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.2,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
                packet_source=src,
                **self._safe_kwargs(),
            )

        fake_sock.close.assert_called_once()
        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], wmp.REASON_RAW_SOCKET_UNAVAILABLE)
        self.assertEqual(self._read_sysfs(), "0")
        self.assertTrue(res["restore"]["restored"])

    def test_raw_packet_source_recv_propagates_enetdown_and_enxio(self) -> None:
        src = wmp.RawPacketSource(iface="wlan0")
        fake_sock = mock.MagicMock()
        src._sock = fake_sock

        # InterruptedError on select and BlockingIOError/InterruptedError on recvfrom return None
        with mock.patch.object(wmp.select, "select", side_effect=InterruptedError):
            self.assertIsNone(src.recv(0.01))

        with mock.patch.object(wmp.select, "select", return_value=([fake_sock], [], [])):
            fake_sock.recvfrom.side_effect = BlockingIOError
            self.assertIsNone(src.recv(0.01))
            fake_sock.recvfrom.side_effect = InterruptedError
            self.assertIsNone(src.recv(0.01))

            for err_no in (errno.ENETDOWN, errno.ENXIO):
                fake_sock.recvfrom.side_effect = OSError(err_no, os.strerror(err_no))
                with self.assertRaises(OSError) as ctx:
                    src.recv(0.01)
                self.assertEqual(ctx.exception.errno, err_no)

    def test_raw_packet_source_recv_verifies_radiotap_hatype(self) -> None:
        src = wmp.RawPacketSource(iface="wlan0")
        fake_sock = mock.MagicMock()
        src._sock = fake_sock
        pkt = _build_beacon_frame()

        with mock.patch.object(wmp.select, "select", return_value=([fake_sock], [], [])):
            # Accepts ARPHRD_IEEE80211_RADIOTAP (803)
            fake_sock.recvfrom.return_value = (
                pkt,
                ("wlan0", 0x0003, 0, wmp.ARPHRD_IEEE80211_RADIOTAP, b""),
            )
            res = src.recv(0.01)
            self.assertIsNotNone(res)
            assert res is not None
            ts, data = res
            self.assertIsInstance(ts, float)
            self.assertEqual(data, pkt)

            # Rejects non-radiotap hardware types (e.g., ARPHRD_ETHER=1, ARPHRD_IEEE80211=801)
            for bad_hatype in (1, 801, 0):
                fake_sock.recvfrom.return_value = (
                    pkt,
                    ("wlan0", 0x0003, 0, bad_hatype, b""),
                )
                self.assertIsNone(src.recv(0.01))

            # Rejects truncated addr tuple and empty payloads
            fake_sock.recvfrom.return_value = (pkt, ("wlan0", 0x0003, 0))
            self.assertIsNone(src.recv(0.01))
            fake_sock.recvfrom.return_value = (
                b"",
                ("wlan0", 0x0003, 0, wmp.ARPHRD_IEEE80211_RADIOTAP, b""),
            )
            self.assertIsNone(src.recv(0.01))

    def test_raw_packet_source_recv_timestamps_stay_monotonic_when_wall_clock_steps_back(self) -> None:
        pkt = _build_beacon_frame()
        radiotap_addr = ("wlan0", 0x0003, 0, wmp.ARPHRD_IEEE80211_RADIOTAP, b"")

        # 1. Anchored via open(): wall-clock step-back must not affect recv() timestamps
        src = wmp.RawPacketSource(iface="wlan0")
        fake_sock = mock.MagicMock()
        fake_sock.recvfrom.return_value = (pkt, radiotap_addr)

        wall_times = iter([1750000000.0, 1749999990.0, 1749999980.0])
        mono_times = iter([100.0, 100.05, 100.15])

        with (
            mock.patch.object(wmp.socket, "AF_PACKET", 17, create=True),
            mock.patch.object(wmp.socket, "socket", return_value=fake_sock),
            mock.patch.object(src, "_wait_for_radiotap_iface"),
            mock.patch.object(src, "_ensure_iface_up"),
            mock.patch.object(wmp.select, "select", return_value=([fake_sock], [], [])),
            mock.patch.object(wmp.time, "time", side_effect=lambda: next(wall_times)),
            mock.patch.object(wmp.time, "monotonic", side_effect=lambda: next(mono_times)),
        ):
            src.open()
            self.assertIsNotNone(src._epoch_offset)
            r1 = src.recv(0.01)
            r2 = src.recv(0.01)
            self.assertIsNotNone(r1)
            self.assertIsNotNone(r2)
            assert r1 is not None and r2 is not None
            ts1, data1 = r1
            ts2, data2 = r2
            self.assertEqual(data1, pkt)
            self.assertEqual(data2, pkt)
            self.assertAlmostEqual(ts1, 1750000000.05, places=6)
            self.assertAlmostEqual(ts2, 1750000000.15, places=6)
            self.assertGreater(ts2, ts1)

        src.close()
        self.assertIsNone(src._epoch_offset)

        # 2. Direct _sock injection (without open()): lazy anchor on first recv()
        src_direct = wmp.RawPacketSource(iface="wlan0")
        fake_sock_direct = mock.MagicMock()
        fake_sock_direct.recvfrom.return_value = (pkt, radiotap_addr)
        src_direct._sock = fake_sock_direct

        wall_times_direct = iter([1750000500.0, 1750000400.0])
        mono_times_direct = iter([200.0, 200.25])

        with (
            mock.patch.object(wmp.select, "select", return_value=([fake_sock_direct], [], [])),
            mock.patch.object(wmp.time, "time", side_effect=lambda: next(wall_times_direct)),
            mock.patch.object(wmp.time, "monotonic", side_effect=lambda: next(mono_times_direct)),
        ):
            self.assertIsNone(src_direct._epoch_offset)
            d1 = src_direct.recv(0.01)
            d2 = src_direct.recv(0.01)
            self.assertIsNotNone(d1)
            self.assertIsNotNone(d2)
            assert d1 is not None and d2 is not None
            self.assertAlmostEqual(d1[0], 1750000500.0, places=6)
            self.assertAlmostEqual(d2[0], 1750000500.25, places=6)
            self.assertGreater(d2[0], d1[0])

        src_direct.close()
        self.assertIsNone(src_direct._epoch_offset)

    def test_run_capture_handles_enetdown_and_enxio_during_recv(self) -> None:
        for err_no in (errno.ENETDOWN, errno.ENXIO):
            self._write_sysfs("0\n")
            jsonl = os.path.join(self.tmpdir, f"capture_{err_no}.jsonl")
            pkt = _build_beacon_frame(bssid="aa:bb:cc:dd:ee:01", signal_dbm=-55)

            def _raise_on_second(idx: int, _err_no: int = err_no) -> None:
                if idx >= 1:
                    raise OSError(_err_no, os.strerror(_err_no))

            source = _FakePacketSource(
                [(1750000000.01, pkt)],
                on_recv=_raise_on_second,
            )
            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=1.0,
                mode="binned",
                bin_ms=100,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=jsonl,
                packet_source=source,
                poll_timeout_s=0.01,
                **self._safe_kwargs(),
            )
            self.assertEqual(res["status"], wmp.STATUS_STANDBY)
            self.assertEqual(res["reason"], wmp.REASON_RAW_SOCKET_UNAVAILABLE)
            self.assertIn(str(err_no), res["detail"])
            self.assertEqual(res["frames_parsed"], 1)
            self.assertEqual(res["records_written"], 1)  # flushed partial bin
            self.assertTrue(source.closed)
            self.assertEqual(self._read_sysfs(), "0")
            self.assertTrue(res["restore"]["restored"])
            self.assertFalse(os.path.exists(self.state_file))

            records = runtime.load_jsonl(jsonl)
            self.assertTrue(any(r.get("kind") == "rssi_bin" for r in records))
            self.assertTrue(any(r.get("kind") == "summary" for r in records))

    def test_restore_write_failure_preserves_state_and_allows_retry(self) -> None:
        self._write_sysfs("0\n")
        ctrl = wmp.ConModeController(
            con_mode_path=self.con_mode,
            state_path=self.state_file,
            **self._safe_kwargs(),
        )
        entered, detail = ctrl.enter_monitor_mode()
        self.assertTrue(entered, detail)
        self.assertEqual(self._read_sysfs(), "4")
        self.assertTrue(os.path.exists(self.state_file))

        with mock.patch.object(wmp, "_write_con_mode_value", return_value="os_error:5"):
            failed = ctrl.restore()

        self.assertFalse(failed["restored"])
        self.assertEqual(failed["error"], "os_error:5")
        self.assertEqual(failed["verified_con_mode"], 4)
        self.assertTrue(ctrl.in_monitor_mode)
        self.assertEqual(ctrl.original_mode, 0)
        self.assertTrue(os.path.exists(self.state_file))

        # Retry succeeds (e.g., via _atexit_restore)
        retried = ctrl.restore()
        self.assertTrue(retried["restored"])
        self.assertTrue(retried["iface_up"])
        self.assertIsNone(retried["error"])
        self.assertEqual(retried["verified_con_mode"], 0)
        self.assertFalse(ctrl.in_monitor_mode)
        self.assertIsNone(ctrl.original_mode)
        self.assertFalse(os.path.exists(self.state_file))
        self.assertEqual(self._read_sysfs(), "0")

    def test_restore_readback_mismatch_preserves_state(self) -> None:
        self._write_sysfs("0\n")
        ctrl = wmp.ConModeController(
            con_mode_path=self.con_mode,
            state_path=self.state_file,
            **self._safe_kwargs(),
        )
        entered, _ = ctrl.enter_monitor_mode()
        self.assertTrue(entered)

        # Simulate driver ignoring write: write returns None but sysfs still reads 4
        with mock.patch.object(wmp, "_write_con_mode_value", return_value=None):
            res = ctrl.restore()

        self.assertFalse(res["restored"])
        self.assertEqual(res["verified_con_mode"], 4)
        self.assertIsNotNone(res["error"])
        self.assertIn("readback_mismatch", res["error"])
        self.assertTrue(ctrl.in_monitor_mode)
        self.assertEqual(ctrl.original_mode, 0)
        self.assertTrue(os.path.exists(self.state_file))

    def test_watchdog_restore_fails_closed_on_write_error_and_readback_mismatch(self) -> None:
        self._write_sysfs("4\n")
        runtime.write_json_atomic(
            self.state_file,
            {
                "active": True,
                "pid": 123456,
                "con_mode_path": self.con_mode,
                "original_con_mode": 0,
                "target_con_mode": 4,
            },
        )
        ctrl = wmp.ConModeController(
            con_mode_path=self.con_mode,
            state_path=self.state_file,
            **self._safe_kwargs(),
        )

        with mock.patch.object(wmp, "_write_con_mode_value", return_value="permission_denied"):
            res_err = ctrl.watchdog_restore()
        self.assertEqual(res_err["status"], wmp.STATUS_STANDBY)
        self.assertFalse(res_err["restored"])
        self.assertEqual(res_err["detail"], "permission_denied")
        self.assertTrue(os.path.exists(self.state_file))

        # Write returns None but sysfs still reads 4
        with mock.patch.object(wmp, "_write_con_mode_value", return_value=None):
            res_mismatch = ctrl.watchdog_restore()
        self.assertEqual(res_mismatch["status"], wmp.STATUS_STANDBY)
        self.assertFalse(res_mismatch["restored"])
        self.assertIn("readback_mismatch", res_mismatch["detail"])
        self.assertEqual(res_mismatch["restored_con_mode"], 4)
        self.assertTrue(os.path.exists(self.state_file))

    def test_main_exit_codes_for_restore_watchdog_and_oserror(self) -> None:
        self._write_sysfs("0\n")
        base_args = [
            "--con-mode-path",
            self.con_mode,
            "--lockfile",
            self.lockfile,
            "--state-file",
            self.state_file,
            "--jsonl",
            self.jsonl_file,
            "--json",
        ]

        # Opt-in standby keeps exit code 0
        with mock.patch("sys.stdout", new_callable=io.StringIO):
            rc_optin = wmp.main(base_args)
        self.assertEqual(rc_optin, 0)

        # Lock contention keeps exit code 0
        holder = runtime.LabInstanceLock(self.lockfile)
        holder.acquire()
        try:
            with mock.patch("sys.stdout", new_callable=io.StringIO):
                rc_lock = wmp.main(["--allow-monitor-mode", "--duration-s", "0.1", *base_args])
            self.assertEqual(rc_lock, 0)
        finally:
            holder.release()

        # Unexpected OSError in main prints clean error to stderr and exits 1
        stderr_buf = io.StringIO()
        with (
            mock.patch.object(wmp, "run_capture", side_effect=OSError(errno.ENETDOWN, "Network is down")),
            mock.patch("sys.stderr", stderr_buf),
        ):
            rc_oserr = wmp.main(base_args)
        self.assertEqual(rc_oserr, 1)
        self.assertIn("[wifi_monitor_probe] error=", stderr_buf.getvalue())

        # Capture with real failed restore exits 1 and emits STANDBY + REASON_RESTORE_FAILED
        restore_fail_jsonl = os.path.join(self.tmpdir, "restore_fail_main.jsonl")
        restore_fail_args = [
            "--allow-monitor-mode",
            "--duration-s",
            "0.05",
            "--con-mode-path",
            self.con_mode,
            "--usb-state-path",
            self.usb_state,
            "--usb-functions-path",
            self.usb_functions,
            "--lockfile",
            self.lockfile,
            "--state-file",
            self.state_file,
            "--jsonl",
            restore_fail_jsonl,
            "--json",
        ]
        stdout_restore_fail = io.StringIO()
        fake_src = _FakePacketSource([(1750000000.01, _build_beacon_frame())])
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(wmp, "default_command_runner", self._ok_runner),
            mock.patch.object(wmp, "RawPacketSource", return_value=fake_src),
            mock.patch.object(
                wmp,
                "bring_interface_up",
                return_value=(False, "iface_up_failed:rc=2"),
            ),
            mock.patch("sys.stdout", stdout_restore_fail),
        ):
            rc_restore_fail = wmp.main(restore_fail_args)
        self.assertEqual(rc_restore_fail, 1)
        emitted_restore_fail = json.loads(stdout_restore_fail.getvalue())
        self.assertEqual(emitted_restore_fail["status"], wmp.STATUS_STANDBY)
        self.assertEqual(emitted_restore_fail["reason"], wmp.REASON_RESTORE_FAILED)
        self.assertEqual(emitted_restore_fail["frames_parsed"], 1)
        self.assertFalse(emitted_restore_fail["restore"]["restored"])
        self.assertEqual(emitted_restore_fail["restore"]["error"], "iface_up_failed:rc=2")
        persisted_summaries = [
            r for r in runtime.load_jsonl(restore_fail_jsonl) if r.get("kind") == "summary"
        ]
        self.assertEqual(len(persisted_summaries), 1)
        self.assertEqual(persisted_summaries[0]["status"], wmp.STATUS_STANDBY)
        self.assertEqual(persisted_summaries[0]["reason"], wmp.REASON_RESTORE_FAILED)

        # --watchdog-restore returning STATUS_STANDBY (readback mismatch) exits 1
        self._write_sysfs("4\n")
        runtime.write_json_atomic(
            self.state_file,
            {"active": True, "pid": 42, "original_con_mode": 0, "target_con_mode": 4},
        )
        with (
            mock.patch.object(wmp, "_write_con_mode_value", return_value=None),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            rc_wd_fail = wmp.main(["--watchdog-restore", *base_args])
        self.assertEqual(rc_wd_fail, 1)
        self.assertTrue(os.path.exists(self.state_file))

        # --watchdog-restore succeeding (STATUS_LIVE) exits 0
        with (
            mock.patch.object(wmp, "bring_interface_up", return_value=(True, None)),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            rc_wd_ok = wmp.main(["--watchdog-restore", *base_args])
        self.assertEqual(rc_wd_ok, 0)
        self.assertEqual(self._read_sysfs(), "0")
        self.assertFalse(os.path.exists(self.state_file))

    def test_run_capture_downgrades_to_standby_on_restore_failure_and_preserves_capture_error(
        self,
    ) -> None:
        self._write_sysfs("0\n")
        real_write = wmp._write_con_mode_value

        def fail_on_restore_write(path: str, value: int) -> str | None:
            if value != wmp.CON_MODE_MONITOR:
                return "os_error:5"
            return real_write(path, value)

        jsonl_restore_only = os.path.join(self.tmpdir, "restore_only_fail.jsonl")
        with mock.patch.object(wmp, "_write_con_mode_value", side_effect=fail_on_restore_write):
            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.05,
                mode="frames",
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=jsonl_restore_only,
                packet_source=_FakePacketSource([(1750000000.01, _build_beacon_frame())]),
                poll_timeout_s=0.01,
                **self._safe_kwargs(),
            )
        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], wmp.REASON_RESTORE_FAILED)
        self.assertEqual(res["detail"], "os_error:5")
        self.assertEqual(res["frames_parsed"], 1)
        self.assertEqual(res["restore"]["error"], "os_error:5")
        self.assertTrue(os.path.exists(self.state_file))
        summaries = [
            r for r in runtime.load_jsonl(jsonl_restore_only) if r.get("kind") == "summary"
        ]
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0]["status"], wmp.STATUS_STANDBY)
        self.assertEqual(summaries[0]["reason"], wmp.REASON_RESTORE_FAILED)

        # When BOTH capture and restore fail, keep STATUS_STANDBY, preserve capture failure
        # reason, and keep restore.error populated so main() still exits 1.
        self._write_sysfs("0\n")
        if os.path.exists(self.state_file):
            os.unlink(self.state_file)
        jsonl_both_fail = os.path.join(self.tmpdir, "both_fail.jsonl")
        with mock.patch.object(
            wmp,
            "bring_interface_up",
            return_value=(False, "iface_up_failed:rc=2"),
        ):
            res_both = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.05,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=jsonl_both_fail,
                packet_source=_FakePacketSource([], raise_on_open=PermissionError(1, "EPERM")),
                poll_timeout_s=0.01,
                **self._safe_kwargs(),
            )
        self.assertEqual(res_both["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res_both["reason"], wmp.REASON_RAW_SOCKET_UNAVAILABLE)
        self.assertEqual(res_both["restore"]["error"], "iface_up_failed:rc=2")

    def test_run_capture_and_main_entry_rollback_failure_and_success(self) -> None:
        # 1. Persistent entry rollback failure: readback mismatch + rollback write/link failure
        #    must keep STATUS_STANDBY, REASON_CON_MODE_UNAVAILABLE, breadcrumb on disk,
        #    populated restore.error, and exit code 1 from main().
        self._write_sysfs("2\n")
        if os.path.exists(self.state_file):
            os.unlink(self.state_file)
        jsonl_fail = os.path.join(self.tmpdir, "entry_rollback_fail.jsonl")

        def fail_rollback_write(path: str, val: int) -> str | None:
            if val == wmp.CON_MODE_MONITOR:
                # Simulate driver ignoring write of 4 so readback sees 2
                return None
            return "os_error:5"

        with (
            mock.patch.object(wmp, "_write_con_mode_value", side_effect=fail_rollback_write),
            mock.patch.object(
                wmp,
                "bring_interface_up",
                return_value=(False, "iface_up_failed:rc=1"),
            ),
        ):
            res_fail = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.05,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=jsonl_fail,
                packet_source=_FakePacketSource([]),
                poll_timeout_s=0.01,
                **self._safe_kwargs(),
            )
        self.assertEqual(res_fail["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res_fail["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
        self.assertIn("readback_mismatch", res_fail["detail"])
        self.assertFalse(res_fail["restore"]["restored"])
        self.assertEqual(res_fail["restore"]["target"], 2)
        self.assertEqual(res_fail["restore"]["error"], "os_error:5")
        self.assertEqual(self._read_sysfs(), "2")
        self.assertTrue(os.path.exists(self.state_file))

        # Verify main() surfaces restore.error and exits 1
        self._write_sysfs("2\n")
        if os.path.exists(self.state_file):
            os.unlink(self.state_file)
        main_fail_jsonl = os.path.join(self.tmpdir, "main_entry_rollback_fail.jsonl")
        stdout_fail = io.StringIO()
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(wmp, "default_command_runner", self._ok_runner),
            mock.patch.object(wmp, "_write_con_mode_value", side_effect=fail_rollback_write),
            mock.patch.object(
                wmp,
                "bring_interface_up",
                return_value=(False, "iface_up_failed:rc=1"),
            ),
            mock.patch.object(wmp, "DEFAULT_STA_SETTLE_TIMEOUT_S", 0.02),
            mock.patch.object(wmp, "DEFAULT_STA_SETTLE_POLL_S", 0.005),
            mock.patch("sys.stdout", stdout_fail),
        ):
            rc_fail = wmp.main(
                [
                    "--allow-monitor-mode",
                    "--duration-s",
                    "0.05",
                    "--con-mode-path",
                    self.con_mode,
                    "--usb-state-path",
                    self.usb_state,
                    "--usb-functions-path",
                    self.usb_functions,
                    "--lockfile",
                    self.lockfile,
                    "--state-file",
                    self.state_file,
                    "--jsonl",
                    main_fail_jsonl,
                    "--json",
                ]
            )
        self.assertEqual(rc_fail, 1)
        emitted_fail = json.loads(stdout_fail.getvalue())
        self.assertEqual(emitted_fail["status"], wmp.STATUS_STANDBY)
        self.assertEqual(emitted_fail["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
        self.assertEqual(emitted_fail["restore"]["error"], "os_error:5")
        self.assertTrue(os.path.exists(self.state_file))

        # 2. Transient entry rollback failure that succeeds on finally retry:
        #    run_capture() retries restore, clears breadcrumb, and main() exits 0.
        self._write_sysfs("2\n")
        if os.path.exists(self.state_file):
            os.unlink(self.state_file)
        rollback_attempts = {"n": 0}

        def transient_rollback_write(path: str, val: int) -> str | None:
            if val == wmp.CON_MODE_MONITOR:
                return None
            rollback_attempts["n"] += 1
            if rollback_attempts["n"] == 1:
                return "os_error:5"
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(f"{val}\n")
            return None

        jsonl_transient = os.path.join(self.tmpdir, "entry_rollback_transient.jsonl")
        with (
            mock.patch.object(wmp, "_write_con_mode_value", side_effect=transient_rollback_write),
            mock.patch.object(wmp, "bring_interface_up", return_value=(True, None)),
        ):
            res_transient = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.05,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=jsonl_transient,
                packet_source=_FakePacketSource([]),
                poll_timeout_s=0.01,
                **self._safe_kwargs(),
            )
        self.assertEqual(rollback_attempts["n"], 2)
        self.assertEqual(res_transient["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res_transient["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
        self.assertTrue(res_transient["restore"]["restored"])
        self.assertIsNone(res_transient["restore"]["error"])
        self.assertFalse(os.path.exists(self.state_file))

        # 3. Successful inline entry rollback: run_capture() reports STATUS_STANDBY +
        #    restore.error=None, clears breadcrumb, and main() exits 0.
        self._write_sysfs("0\n")
        if os.path.exists(self.state_file):
            os.unlink(self.state_file)

        def ok_rollback_write(path: str, val: int) -> str | None:
            if val != wmp.CON_MODE_MONITOR:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(f"{val}\n")
            return None

        main_ok_jsonl = os.path.join(self.tmpdir, "main_entry_rollback_ok.jsonl")
        stdout_ok = io.StringIO()
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(wmp, "default_command_runner", self._ok_runner),
            mock.patch.object(wmp, "_write_con_mode_value", side_effect=ok_rollback_write),
            mock.patch.object(wmp, "bring_interface_up", return_value=(True, None)),
            mock.patch.object(wmp, "DEFAULT_STA_SETTLE_TIMEOUT_S", 0.02),
            mock.patch.object(wmp, "DEFAULT_STA_SETTLE_POLL_S", 0.005),
            mock.patch("sys.stdout", stdout_ok),
        ):
            rc_ok = wmp.main(
                [
                    "--allow-monitor-mode",
                    "--duration-s",
                    "0.05",
                    "--con-mode-path",
                    self.con_mode,
                    "--usb-state-path",
                    self.usb_state,
                    "--usb-functions-path",
                    self.usb_functions,
                    "--lockfile",
                    self.lockfile,
                    "--state-file",
                    self.state_file,
                    "--jsonl",
                    main_ok_jsonl,
                    "--json",
                ]
            )
        self.assertEqual(rc_ok, 0)
        emitted_ok = json.loads(stdout_ok.getvalue())
        self.assertEqual(emitted_ok["status"], wmp.STATUS_STANDBY)
        self.assertEqual(emitted_ok["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
        self.assertIn("readback_mismatch", emitted_ok["detail"])
        self.assertIsNone(emitted_ok["restore"]["error"])
        self.assertFalse(os.path.exists(self.state_file))

    def test_run_capture_and_main_surface_failed_inline_rollback_and_exit_one(self) -> None:
        self._write_sysfs("0\n")
        if os.path.exists(self.state_file):
            os.unlink(self.state_file)
        jsonl_path = os.path.join(self.tmpdir, "rollback_fail.jsonl")

        def _ignore_monitor_write(path: str, val: int) -> str | None:
            if val != wmp.CON_MODE_MONITOR:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(f"{val}\n")
            return None

        with (
            mock.patch.object(wmp, "_write_con_mode_value", side_effect=_ignore_monitor_write),
            mock.patch.object(
                wmp,
                "bring_interface_up",
                return_value=(False, "iface_up_failed:rc=2"),
            ),
        ):
            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.05,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=jsonl_path,
                packet_source=_FakePacketSource([]),
                poll_timeout_s=0.01,
                **self._safe_kwargs(),
            )

        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
        self.assertIn("readback_mismatch", res["detail"])
        self.assertFalse(res["restore"]["restored"])
        self.assertEqual(res["restore"]["target"], 0)
        self.assertEqual(res["restore"]["error"], "iface_up_failed:rc=2")
        self.assertTrue(os.path.exists(self.state_file))

        # Verify main() surfaces the same failure and exits 1
        self._write_sysfs("0\n")
        if os.path.exists(self.state_file):
            os.unlink(self.state_file)
        main_jsonl = os.path.join(self.tmpdir, "rollback_fail_main.jsonl")
        stdout_buf = io.StringIO()
        args = [
            "--allow-monitor-mode",
            "--duration-s",
            "0.05",
            "--con-mode-path",
            self.con_mode,
            "--usb-state-path",
            self.usb_state,
            "--usb-functions-path",
            self.usb_functions,
            "--lockfile",
            self.lockfile,
            "--state-file",
            self.state_file,
            "--jsonl",
            main_jsonl,
            "--json",
        ]
        orig_ctrl_init = wmp.ConModeController.__init__

        def _fast_ctrl_init(ctrl_self, *a, **kw):
            kw["command_runner"] = self._ok_runner
            kw["sys_net_dir"] = self.sta_sys_net_dir
            kw["sta_settle_timeout_s"] = 0.02
            kw["sta_settle_poll_s"] = 0.005
            return orig_ctrl_init(ctrl_self, *a, **kw)

        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(wmp, "default_command_runner", self._ok_runner),
            mock.patch.object(wmp.ConModeController, "__init__", _fast_ctrl_init),
            mock.patch.object(wmp, "_write_con_mode_value", side_effect=_ignore_monitor_write),
            mock.patch.object(
                wmp,
                "bring_interface_up",
                return_value=(False, "iface_up_failed:rc=2"),
            ),
            mock.patch("sys.stdout", stdout_buf),
        ):
            rc = wmp.main(args)

        self.assertEqual(rc, 1)
        emitted = json.loads(stdout_buf.getvalue())
        self.assertEqual(emitted["status"], wmp.STATUS_STANDBY)
        self.assertEqual(emitted["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
        self.assertIn("readback_mismatch", emitted["detail"])
        self.assertFalse(emitted["restore"]["restored"])
        self.assertEqual(emitted["restore"]["error"], "iface_up_failed:rc=2")
        self.assertTrue(os.path.exists(self.state_file))

    def test_run_capture_and_main_recover_transient_inline_rollback_failure_and_exit_zero(
        self,
    ) -> None:
        self._write_sysfs("0\n")
        if os.path.exists(self.state_file):
            os.unlink(self.state_file)
        jsonl_path = os.path.join(self.tmpdir, "rollback_transient.jsonl")
        writes: list[int] = []

        def _transient_rollback_write(path: str, val: int) -> str | None:
            writes.append(val)
            # 1st write: monitor mode (4) is ignored by driver -> readback mismatch
            if val == wmp.CON_MODE_MONITOR:
                return None
            # 2nd write: inline rollback fails transiently
            if len(writes) == 2:
                return "os_error:5"
            # 3rd write: finally restore retry succeeds
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(f"{val}\n")
            return None

        with mock.patch.object(wmp, "_write_con_mode_value", side_effect=_transient_rollback_write):
            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.05,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=jsonl_path,
                packet_source=_FakePacketSource([]),
                poll_timeout_s=0.01,
                **self._safe_kwargs(),
            )

        self.assertEqual(writes, [4, 0, 0])
        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
        self.assertIn("readback_mismatch", res["detail"])
        self.assertTrue(res["restore"]["restored"])
        self.assertIsNone(res["restore"]["error"])
        self.assertFalse(os.path.exists(self.state_file))
        self.assertEqual(self._read_sysfs(), "0")

        # Verify main() exits 0 when finally retry recovers the transient inline rollback failure
        self._write_sysfs("0\n")
        writes.clear()
        main_jsonl = os.path.join(self.tmpdir, "rollback_transient_main.jsonl")
        stdout_buf = io.StringIO()
        args = [
            "--allow-monitor-mode",
            "--duration-s",
            "0.05",
            "--con-mode-path",
            self.con_mode,
            "--usb-state-path",
            self.usb_state,
            "--usb-functions-path",
            self.usb_functions,
            "--lockfile",
            self.lockfile,
            "--state-file",
            self.state_file,
            "--jsonl",
            main_jsonl,
            "--json",
        ]
        orig_ctrl_init = wmp.ConModeController.__init__

        def _fast_ctrl_init(ctrl_self, *a, **kw):
            kw["command_runner"] = self._ok_runner
            kw["sys_net_dir"] = self.sta_sys_net_dir
            kw["sta_settle_timeout_s"] = 0.02
            kw["sta_settle_poll_s"] = 0.005
            return orig_ctrl_init(ctrl_self, *a, **kw)

        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(wmp, "default_command_runner", self._ok_runner),
            mock.patch.object(wmp.ConModeController, "__init__", _fast_ctrl_init),
            mock.patch.object(wmp, "_write_con_mode_value", side_effect=_transient_rollback_write),
            mock.patch("sys.stdout", stdout_buf),
        ):
            rc = wmp.main(args)

        self.assertEqual(rc, 0)
        self.assertEqual(writes, [4, 0, 0])
        emitted = json.loads(stdout_buf.getvalue())
        self.assertEqual(emitted["status"], wmp.STATUS_STANDBY)
        self.assertEqual(emitted["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
        self.assertTrue(emitted["restore"]["restored"])
        self.assertIsNone(emitted["restore"]["error"])
        self.assertFalse(os.path.exists(self.state_file))

    def test_atexit_restore_retries_pending_original_mode_after_failed_inline_rollback(
        self,
    ) -> None:
        self._write_sysfs("0\n")
        if os.path.exists(self.state_file):
            os.unlink(self.state_file)
        ctrl = wmp.ConModeController(
            con_mode_path=self.con_mode,
            state_path=self.state_file,
            **self._safe_kwargs(),
        )
        writes: list[int] = []

        def _fail_first_rollback(path: str, val: int) -> str | None:
            writes.append(val)
            if val == wmp.CON_MODE_MONITOR:
                return None
            if len(writes) == 2:
                return "os_error:5"
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(f"{val}\n")
            return None

        with (
            mock.patch.object(wmp, "_write_con_mode_value", side_effect=_fail_first_rollback),
            mock.patch.object(wmp.atexit, "register") as register_mock,
        ):
            entered, detail = ctrl.enter_monitor_mode()
            self.assertFalse(entered)
            self.assertIn("readback_mismatch", detail)
            self.assertFalse(ctrl.in_monitor_mode)
            self.assertEqual(ctrl.original_mode, 0)
            self.assertTrue(os.path.exists(self.state_file))
            register_mock.assert_called_once_with(ctrl._atexit_restore)

            # Shutdown hook retries recovery because _original_mode is still set
            ctrl._atexit_restore()

        self.assertEqual(writes, [4, 0, 0])
        self.assertFalse(ctrl.in_monitor_mode)
        self.assertIsNone(ctrl.original_mode)
        self.assertFalse(os.path.exists(self.state_file))

    def test_run_capture_zero_frames_reports_standby_and_main_exits_zero(self) -> None:
        # 1. Clean empty capture -> STATUS_STANDBY + NO_RADIOTAP_FRAMES_OBSERVED
        self._write_sysfs("0\n")
        empty_jsonl = os.path.join(self.tmpdir, "zero_empty.jsonl")
        res_empty = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=0.04,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=empty_jsonl,
            packet_source=_FakePacketSource([]),
            poll_timeout_s=0.01,
            **self._safe_kwargs(),
        )
        self.assertEqual(res_empty["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res_empty["reason"], wmp.REASON_NO_FRAMES_CAPTURED)
        self.assertEqual(res_empty["reason"], "NO_RADIOTAP_FRAMES_OBSERVED")
        self.assertEqual(res_empty["frames_parsed"], 0)
        self.assertTrue(res_empty["restore"]["restored"])
        self.assertIsNone(res_empty["restore"]["error"])
        empty_summaries = [
            r for r in runtime.load_jsonl(empty_jsonl) if r.get("kind") == "summary"
        ]
        self.assertEqual(len(empty_summaries), 1)
        self.assertEqual(empty_summaries[0]["status"], wmp.STATUS_STANDBY)
        self.assertEqual(empty_summaries[0]["reason"], wmp.REASON_NO_FRAMES_CAPTURED)

        # 2. 100% malformed packets -> STATUS_STANDBY + NO_RADIOTAP_FRAMES_OBSERVED
        self._write_sysfs("0\n")
        malformed_jsonl = os.path.join(self.tmpdir, "zero_malformed.jsonl")
        res_malformed = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=0.05,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=malformed_jsonl,
            packet_source=_FakePacketSource([(1750000000.01, b"\x00\x00"), (1750000000.02, b"\x01")]),
            poll_timeout_s=0.01,
            **self._safe_kwargs(),
        )
        self.assertEqual(res_malformed["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res_malformed["reason"], wmp.REASON_NO_FRAMES_CAPTURED)
        self.assertEqual(res_malformed["frames_parsed"], 0)
        self.assertEqual(res_malformed["frames_malformed"], 2)

        # 3. Clean SIGTERM before any frame -> STATUS_STANDBY + NO_RADIOTAP_FRAMES_OBSERVED
        self._write_sysfs("0\n")
        sigterm_jsonl = os.path.join(self.tmpdir, "zero_sigterm.jsonl")
        sent_sig = {"done": False}

        def _send_sigterm(_idx: int) -> None:
            if not sent_sig["done"]:
                sent_sig["done"] = True
                os.kill(os.getpid(), signal.SIGTERM)

        res_sig = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=2.0,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=sigterm_jsonl,
            packet_source=_FakePacketSource([], on_recv=_send_sigterm),
            poll_timeout_s=0.01,
            **self._safe_kwargs(),
        )
        self.assertEqual(res_sig["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res_sig["reason"], wmp.REASON_NO_FRAMES_CAPTURED)
        self.assertEqual(res_sig["received_signal"], signal.SIGTERM)
        self.assertEqual(res_sig["frames_parsed"], 0)
        self.assertTrue(res_sig["restore"]["restored"])

        # 4. main() exits 0 on clean zero-frame standby
        self._write_sysfs("0\n")
        main_zero_jsonl = os.path.join(self.tmpdir, "zero_main.jsonl")
        stdout_zero = io.StringIO()
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(wmp, "default_command_runner", self._ok_runner),
            mock.patch.object(wmp, "bring_interface_up", return_value=(True, None)),
            mock.patch.object(wmp, "RawPacketSource", return_value=_FakePacketSource([])),
            mock.patch("sys.stdout", stdout_zero),
        ):
            rc_zero = wmp.main(
                [
                    "--allow-monitor-mode",
                    "--duration-s",
                    "0.04",
                    "--con-mode-path",
                    self.con_mode,
                    "--usb-state-path",
                    self.usb_state,
                    "--usb-functions-path",
                    self.usb_functions,
                    "--lockfile",
                    self.lockfile,
                    "--state-file",
                    self.state_file,
                    "--jsonl",
                    main_zero_jsonl,
                    "--json",
                ]
            )
        self.assertEqual(rc_zero, 0)
        emitted_zero = json.loads(stdout_zero.getvalue())
        self.assertEqual(emitted_zero["status"], wmp.STATUS_STANDBY)
        self.assertEqual(emitted_zero["reason"], wmp.REASON_NO_FRAMES_CAPTURED)

    def test_run_capture_in_worker_thread_skips_signal_registration(self) -> None:
        self._write_sysfs("0\n")
        result_box: dict[str, object] = {}

        def _worker() -> None:
            try:
                result_box["summary"] = wmp.run_capture(
                    allow_monitor_mode=True,
                    duration_s=0.05,
                    mode="frames",
                    con_mode_path=self.con_mode,
                    lockfile=self.lockfile,
                    state_file=self.state_file,
                    jsonl_path=self.jsonl_file,
                    packet_source=_FakePacketSource([(1750000000.01, _build_beacon_frame())]),
                    poll_timeout_s=0.01,
                    install_signal_handlers=True,
                    **self._safe_kwargs(),
                )
            except BaseException as exc:  # pragma: no cover - asserted absent
                result_box["exc"] = exc

        worker = threading.Thread(target=_worker, name="wifi-monitor-probe-worker")
        worker.start()
        worker.join(timeout=5.0)
        self.assertFalse(worker.is_alive())
        self.assertNotIn("exc", result_box)
        summary = result_box["summary"]
        assert isinstance(summary, dict)
        self.assertEqual(summary["status"], wmp.STATUS_LIVE)
        self.assertEqual(summary["reason"], wmp.REASON_OK)
        self.assertEqual(summary["frames_parsed"], 1)
        self.assertTrue(summary["restore"]["restored"])
        self.assertEqual(self._read_sysfs(), "0")
        self.assertFalse(os.path.exists(self.state_file))


class TestSharedPrimaConModeSafetyAndLocking(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="wifi_mon_shared_safety_")
        self.runtime_root = os.path.join(self.tmpdir, "lab_runtime")
        self.con_mode = os.path.join(self.tmpdir, "con_mode")
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        self.usb_state = os.path.join(self.tmpdir, "usb_state")
        self.usb_functions = os.path.join(self.tmpdir, "usb_functions")
        with open(self.usb_state, "w", encoding="utf-8") as fh:
            fh.write("CONFIGURED\n")
        with open(self.usb_functions, "w", encoding="utf-8") as fh:
            fh.write("adb\n")
        self.lockfile = os.path.join(self.tmpdir, "shared.lock")
        self.state_file = os.path.join(self.tmpdir, "con_mode_state.json")
        self.jsonl_file = os.path.join(self.tmpdir, "capture.jsonl")
        self.sys_net_dir = os.path.join(self.tmpdir, "sys_class_net")
        os.makedirs(os.path.join(self.sys_net_dir, "wlan0"), exist_ok=True)
        with open(os.path.join(self.sys_net_dir, "wlan0", "type"), "w", encoding="utf-8") as fh:
            fh.write("1\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _read_sysfs(self) -> str:
        with open(self.con_mode, "r", encoding="utf-8") as fh:
            return fh.read().strip()

    @staticmethod
    def _ok_ip_runner(cmd, timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
        if list(cmd)[:3] == ["ip", "link", "set"]:
            return prima_con_mode.CommandResult(returncode=0)
        return prima_con_mode.CommandResult(returncode=1, stderr="unavailable")

    def test_ssh_env_vars_refuse_con_mode_4(self) -> None:
        for var, val in (
            ("SSH_CONNECTION", "192.168.1.10 51234 192.168.1.50 22"),
            ("SSH_CLIENT", "192.168.1.10 51234 22"),
            ("SSH_TTY", "/dev/pts/1"),
        ):
            with self.subTest(var=var):
                res = wmp.run_capture(
                    allow_monitor_mode=True,
                    duration_s=1.0,
                    con_mode_path=self.con_mode,
                    lockfile=self.lockfile,
                    state_file=self.state_file,
                    jsonl_path=self.jsonl_file,
                    env={var: val},
                    usb_state_path=self.usb_state,
                    usb_functions_path=self.usb_functions,
                    command_runner=self._ok_ip_runner,
                )
                self.assertEqual(res["status"], wmp.STATUS_STANDBY)
                self.assertEqual(res["reason"], prima_con_mode.REASON_WIFI_TRANSPORT_REFUSED)
                self.assertTrue(res["transport"]["ssh_detected"])
                self.assertEqual(self._read_sysfs(), "0")

                ctrl = wmp.ConModeController(
                    con_mode_path=self.con_mode,
                    state_path=self.state_file,
                    env={var: val},
                    usb_state_path=self.usb_state,
                    usb_functions_path=self.usb_functions,
                    command_runner=self._ok_ip_runner,
                )
                entered, detail = ctrl.enter_monitor_mode()
                self.assertFalse(entered)
                self.assertEqual(detail, prima_con_mode.REASON_WIFI_TRANSPORT_REFUSED)
                self.assertEqual(self._read_sysfs(), "0")

    def test_wireless_tcp_adb_and_unverified_usb_adb_refuse_con_mode_4(self) -> None:
        # Wireless TCP ADB via ANDROID_SERIAL
        res_serial = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            env={"ANDROID_SERIAL": "192.168.1.50:5555"},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=self._ok_ip_runner,
        )
        self.assertEqual(res_serial["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res_serial["reason"], prima_con_mode.REASON_WIFI_TRANSPORT_REFUSED)
        self.assertEqual(self._read_sysfs(), "0")

        # Wireless TCP ADB via getprop service.adb.tcp.port
        def tcp_port_runner(cmd, timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
            if list(cmd) == ["getprop", "service.adb.tcp.port"]:
                return prima_con_mode.CommandResult(returncode=0, stdout="5555\n")
            return prima_con_mode.CommandResult(returncode=1)

        res_port = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=tcp_port_runner,
        )
        self.assertEqual(res_port["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res_port["reason"], prima_con_mode.REASON_WIFI_TRANSPORT_REFUSED)
        self.assertEqual(self._read_sysfs(), "0")

        # Unverified USB ADB: usb_functions without "adb" (mtp only)
        mtp_functions = os.path.join(self.tmpdir, "usb_functions_mtp")
        with open(mtp_functions, "w", encoding="utf-8") as fh:
            fh.write("mtp\n")
        res_unverified = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=mtp_functions,
            command_runner=self._ok_ip_runner,
        )
        self.assertEqual(res_unverified["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res_unverified["reason"], prima_con_mode.REASON_USB_ADB_UNVERIFIED)
        self.assertEqual(self._read_sysfs(), "0")

    def test_disconnected_or_non_adb_usb_sysfs_fails_closed_despite_getprop_sys_usb_state(self) -> None:
        called_cmds = []

        def spoofed_getprop_runner(cmd, timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
            cmd_list = list(cmd)
            called_cmds.append(cmd_list)
            if cmd_list == ["getprop", "sys.usb.state"]:
                return prima_con_mode.CommandResult(returncode=0, stdout="mtp,adb\n")
            if cmd_list == ["adb", "devices", "-l"]:
                return prima_con_mode.CommandResult(
                    returncode=0,
                    stdout="List of devices attached\nFAKE1234\tdevice usb:1-1\n",
                )
            if cmd_list[:3] == ["ip", "link", "set"]:
                return prima_con_mode.CommandResult(returncode=0)
            return prima_con_mode.CommandResult(returncode=1)

        # Case 1: USB sysfs reports DISCONNECTED while getprop sys.usb.state still reports mtp,adb
        disconnected_state = os.path.join(self.tmpdir, "usb_state_disconnected")
        with open(disconnected_state, "w", encoding="utf-8") as fh:
            fh.write("DISCONNECTED\n")
        res_disc = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            env={},
            usb_state_path=disconnected_state,
            usb_functions_path=self.usb_functions,
            command_runner=spoofed_getprop_runner,
        )
        self.assertEqual(res_disc["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res_disc["reason"], prima_con_mode.REASON_USB_ADB_UNVERIFIED)
        self.assertFalse(res_disc["transport"]["safe"])
        self.assertEqual(res_disc["transport"]["usb_state"], "DISCONNECTED")
        self.assertEqual(res_disc["transport"]["usb_functions"], ["adb"])
        self.assertEqual(self._read_sysfs(), "0")
        self.assertNotIn(["adb", "devices", "-l"], called_cmds)
        self.assertNotIn(["getprop", "sys.usb.state"], called_cmds)

        # Case 2: USB sysfs reports CONFIGURED with mtp only while getprop sys.usb.state reports mtp,adb
        called_cmds.clear()
        mtp_functions = os.path.join(self.tmpdir, "usb_functions_mtp_only")
        with open(mtp_functions, "w", encoding="utf-8") as fh:
            fh.write("mtp\n")
        res_mtp = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=mtp_functions,
            command_runner=spoofed_getprop_runner,
        )
        self.assertEqual(res_mtp["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res_mtp["reason"], prima_con_mode.REASON_USB_ADB_UNVERIFIED)
        self.assertFalse(res_mtp["transport"]["safe"])
        self.assertEqual(res_mtp["transport"]["usb_state"], "CONFIGURED")
        self.assertEqual(res_mtp["transport"]["usb_functions"], ["mtp"])
        self.assertEqual(self._read_sysfs(), "0")
        self.assertNotIn(["adb", "devices", "-l"], called_cmds)
        self.assertNotIn(["getprop", "sys.usb.state"], called_cmds)

        # Case 3: Missing sysfs paths with failing adb devices -l does not trust getprop sys.usb.state
        def getprop_only_runner(cmd, timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
            if list(cmd) == ["getprop", "sys.usb.state"]:
                return prima_con_mode.CommandResult(returncode=0, stdout="mtp,adb\n")
            return prima_con_mode.CommandResult(returncode=1)

        safety_missing = prima_con_mode.check_transport_safety(
            env={},
            usb_state_path=os.path.join(self.tmpdir, "missing_state"),
            usb_functions_path=os.path.join(self.tmpdir, "missing_functions"),
            command_runner=getprop_only_runner,
        )
        self.assertFalse(safety_missing["safe"])
        self.assertEqual(safety_missing["reason"], prima_con_mode.REASON_USB_ADB_UNVERIFIED)

    def test_persist_adb_tcp_port_refuses_con_mode_4(self) -> None:
        def persist_tcp_port_runner(cmd, timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
            if list(cmd) == ["getprop", "service.adb.tcp.port"]:
                return prima_con_mode.CommandResult(returncode=0, stdout="-1\n")
            if list(cmd) == ["getprop", "persist.adb.tcp.port"]:
                return prima_con_mode.CommandResult(returncode=0, stdout="5555\n")
            return prima_con_mode.CommandResult(returncode=1)

        res = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=persist_tcp_port_runner,
        )
        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], prima_con_mode.REASON_WIFI_TRANSPORT_REFUSED)
        self.assertTrue(res["transport"]["tcp_adb_detected"])
        self.assertEqual(res["transport"]["tcp_adb_source"], "persist.adb.tcp.port")
        self.assertEqual(res["transport"]["adb_tcp_port"], 5555)
        self.assertEqual(self._read_sysfs(), "0")

    def test_symlink_con_mode_and_usb_sysfs_fail_closed(self) -> None:
        sym_con_mode = os.path.join(self.tmpdir, "sym_con_mode")
        os.symlink(self.con_mode, sym_con_mode)

        ctrl = wmp.ConModeController(
            con_mode_path=sym_con_mode,
            state_path=self.state_file,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=self._ok_ip_runner,
        )
        avail, val, detail = ctrl.check_available()
        self.assertFalse(avail)
        self.assertIsNone(val)
        self.assertEqual(detail, "unsafe_symlink")

        entered, enter_detail = ctrl.enter_monitor_mode()
        self.assertFalse(entered)
        self.assertEqual(enter_detail, "unsafe_symlink")
        self.assertEqual(self._read_sysfs(), "0")

        res = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=1.0,
            con_mode_path=sym_con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=self._ok_ip_runner,
        )
        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], prima_con_mode.REASON_UNSAFE_SYMLINK)
        self.assertEqual(self._read_sysfs(), "0")

        # Symlinked USB sysfs fails closed
        sym_usb = os.path.join(self.tmpdir, "sym_usb_state")
        os.symlink(self.usb_state, sym_usb)
        res_usb = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=1.0,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            env={},
            usb_state_path=sym_usb,
            usb_functions_path=self.usb_functions,
            command_runner=self._ok_ip_runner,
        )
        self.assertEqual(res_usb["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res_usb["reason"], prima_con_mode.REASON_UNSAFE_SYMLINK)
        self.assertEqual(self._read_sysfs(), "0")

    def test_enter_monitor_mode_readback_failure_rolls_back_to_zero(self) -> None:
        writes: list[int] = []
        commands: list[list[str]] = []

        def tracking_runner(cmd, timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
            commands.append(list(cmd))
            if list(cmd)[:3] == ["ip", "link", "set"]:
                return prima_con_mode.CommandResult(returncode=0)
            return prima_con_mode.CommandResult(returncode=1)

        def fake_write(path: str, val: int) -> str | None:
            writes.append(val)
            # Driver ignores write of 4 (leaves file at 0), honors rollback write of 0
            if val == 0:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("0\n")
            return None

        ctrl = wmp.ConModeController(
            con_mode_path=self.con_mode,
            state_path=self.state_file,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=tracking_runner,
            sys_net_dir=self.sys_net_dir,
            sta_settle_timeout_s=0.05,
            sta_settle_poll_s=0.005,
        )
        with mock.patch.object(wmp, "_write_con_mode_value", side_effect=fake_write):
            entered, detail = ctrl.enter_monitor_mode()

        self.assertFalse(entered)
        self.assertIn("readback_mismatch", detail)
        self.assertEqual(writes, [4, 0])
        self.assertFalse(ctrl.in_monitor_mode)
        self.assertIsNone(ctrl.original_mode)
        self.assertFalse(os.path.exists(self.state_file))
        self.assertEqual(self._read_sysfs(), "0")
        self.assertIn(["ip", "link", "set", "dev", "wlan0", "up"], commands)

    def test_enter_monitor_mode_readback_failure_restores_non_sta_and_keeps_state_on_link_up_failure(
        self,
    ) -> None:
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("2\n")
        writes: list[int] = []

        def failing_ip_runner(cmd, timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                return prima_con_mode.CommandResult(returncode=2, stderr="RTNETLINK error")
            return prima_con_mode.CommandResult(returncode=1)

        def fake_write(path: str, val: int) -> str | None:
            writes.append(val)
            # Driver ignores write of 4 (leaves file at 2), honors rollback write
            if val != wmp.CON_MODE_MONITOR:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(f"{val}\n")
            return None

        ctrl = wmp.ConModeController(
            con_mode_path=self.con_mode,
            state_path=self.state_file,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=failing_ip_runner,
        )
        with mock.patch.object(wmp, "_write_con_mode_value", side_effect=fake_write):
            entered, detail = ctrl.enter_monitor_mode()

        self.assertFalse(entered)
        self.assertIn("readback_mismatch", detail)
        self.assertEqual(writes, [4, 2])
        self.assertEqual(self._read_sysfs(), "2")
        self.assertFalse(ctrl.in_monitor_mode)
        self.assertEqual(ctrl.original_mode, 2)
        self.assertTrue(ctrl._atexit_registered)
        # Breadcrumb must be preserved when bring_interface_up() fails
        self.assertTrue(os.path.exists(self.state_file))
        saved = runtime.load_json_opt(self.state_file)
        assert isinstance(saved, dict)
        self.assertEqual(saved["original_con_mode"], 2)

        # _atexit_restore must retry recovery while original_mode remains armed
        ctrl.command_runner = self._ok_ip_runner
        with mock.patch.object(wmp, "_write_con_mode_value", side_effect=fake_write):
            ctrl._atexit_restore()
        self.assertIsNone(ctrl.original_mode)
        self.assertFalse(os.path.exists(self.state_file))

        # When bring_interface_up() succeeds, non-STA rollback writes 2 and clears breadcrumb
        writes.clear()
        ctrl_ok = wmp.ConModeController(
            con_mode_path=self.con_mode,
            state_path=self.state_file,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=self._ok_ip_runner,
        )
        with mock.patch.object(wmp, "_write_con_mode_value", side_effect=fake_write):
            entered_ok, detail_ok = ctrl_ok.enter_monitor_mode()

        self.assertFalse(entered_ok)
        self.assertIn("readback_mismatch", detail_ok)
        self.assertEqual(writes, [4, 2])
        self.assertEqual(self._read_sysfs(), "2")
        self.assertIsNone(ctrl_ok.original_mode)
        self.assertFalse(ctrl_ok._atexit_registered)
        self.assertFalse(os.path.exists(self.state_file))

    def test_restore_and_watchdog_restore_fail_when_iface_link_up_fails(self) -> None:
        commands: list[list[str]] = []

        def failing_ip_runner(cmd, timeout_s: float = 5.0) -> prima_con_mode.CommandResult:
            commands.append(list(cmd))
            if list(cmd)[:3] == ["ip", "link", "set"]:
                return prima_con_mode.CommandResult(returncode=2, stderr="RTNETLINK error")
            return prima_con_mode.CommandResult(returncode=1)

        ctrl = wmp.ConModeController(
            con_mode_path=self.con_mode,
            state_path=self.state_file,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=failing_ip_runner,
            sys_net_dir=self.sys_net_dir,
            sta_settle_timeout_s=0.03,
            sta_settle_poll_s=0.005,
        )
        entered, detail = ctrl.enter_monitor_mode()
        self.assertTrue(entered, detail)
        self.assertEqual(self._read_sysfs(), "4")

        restore_res = ctrl.restore()
        self.assertFalse(restore_res["restored"])
        self.assertFalse(restore_res["iface_up"])
        self.assertIn("iface_up_failed:rc=2", restore_res["error"])
        self.assertEqual(restore_res["verified_con_mode"], 0)
        self.assertTrue(os.path.exists(self.state_file))
        self.assertIn(["ip", "link", "set", "dev", "wlan0", "up"], commands)

        # Watchdog restore also fails closed when link-up fails
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        wd_res = ctrl.watchdog_restore()
        self.assertEqual(wd_res["status"], wmp.STATUS_STANDBY)
        self.assertFalse(wd_res["restored"])
        self.assertFalse(wd_res["iface_up"])
        self.assertIn("iface_up_failed:rc=2", wd_res["detail"])
        self.assertTrue(os.path.exists(self.state_file))

    def test_default_shared_lockfile_blocks_cross_probe_execution(self) -> None:
        self.assertEqual(wmp.DEFAULT_LOCKFILE, prima_con_mode.DEFAULT_CON_MODE_LOCKFILE)
        self.assertTrue(wmp.DEFAULT_LOCKFILE.startswith("/data/local/lab/"))

        env_shared = {
            "DECK_LAB_KERNEL_TIER1": "1",
            runtime.ENV_RUNTIME_ROOT: self.runtime_root,
        }
        shared_lock_path = prima_con_mode.default_con_mode_lockfile(env=env_shared)

        # 1. wifi_monitor_probe holding the default lock blocks prima_monitor_probe
        with runtime.LabInstanceLock(shared_lock_path):
            report = prima_monitor_probe.run_probe(
                env=env_shared,
                execute=True,
                con_mode_path=Path(self.con_mode),
                usb_state_path=Path(self.usb_state),
                usb_functions_path=Path(self.usb_functions),
                command_runner=self._ok_ip_runner,
            )
            self.assertEqual(report["status"], "STANDBY")
            self.assertEqual(report["reason"], runtime.STANDBY_LOCK_CONTENDED)
            self.assertEqual(self._read_sysfs(), "0")

            # 2. prima_monitor_probe holding the default lock blocks wifi_monitor_probe
            wmp_res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=1.0,
                con_mode_path=self.con_mode,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
                env=env_shared,
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                command_runner=self._ok_ip_runner,
            )
            self.assertEqual(wmp_res["status"], wmp.STATUS_STANDBY)
            self.assertEqual(wmp_res["reason"], runtime.STANDBY_LOCK_CONTENDED)
            self.assertEqual(wmp_res["lockfile"], str(shared_lock_path))
            self.assertEqual(self._read_sysfs(), "0")


class TestStaSettleAndLinkUpRetries(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="wifi_mon_sta_settle_")
        self.con_mode = os.path.join(self.tmpdir, "con_mode")
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        self.usb_state = os.path.join(self.tmpdir, "usb_state")
        self.usb_functions = os.path.join(self.tmpdir, "usb_functions")
        with open(self.usb_state, "w", encoding="utf-8") as fh:
            fh.write("CONFIGURED\n")
        with open(self.usb_functions, "w", encoding="utf-8") as fh:
            fh.write("adb\n")
        self.lockfile = os.path.join(self.tmpdir, "probe.lock")
        self.state_file = os.path.join(self.tmpdir, "con_mode_state.json")
        self.jsonl_file = os.path.join(self.tmpdir, "capture.jsonl")
        self.sys_net_dir = os.path.join(self.tmpdir, "sys_class_net")
        os.makedirs(self.sys_net_dir, exist_ok=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _set_iface_type(self, iface: str, type_str: str) -> str:
        iface_dir = os.path.join(self.sys_net_dir, iface)
        os.makedirs(iface_dir, exist_ok=True)
        path = os.path.join(iface_dir, "type")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(type_str)
        return path

    def _remove_iface_type(self, iface: str) -> None:
        path = os.path.join(self.sys_net_dir, iface, "type")
        if os.path.lexists(path):
            os.unlink(path)

    def _make_controller(
        self,
        *,
        command_runner,
        sta_settle_timeout_s: float = 1.0,
        sta_settle_poll_s: float = 0.01,
    ) -> wmp.ConModeController:
        return wmp.ConModeController(
            con_mode_path=self.con_mode,
            state_path=self.state_file,
            iface="wlan0",
            command_runner=command_runner,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            sys_net_dir=self.sys_net_dir,
            sta_settle_timeout_s=sta_settle_timeout_s,
            sta_settle_poll_s=sta_settle_poll_s,
        )

    @staticmethod
    def _ok_runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
        if list(cmd)[:3] == ["ip", "link", "set"]:
            return wmp.CommandResult(returncode=0)
        return wmp.CommandResult(returncode=1, stderr="unavailable")

    def test_restore_polls_803_to_missing_to_ether_then_brings_iface_up(self) -> None:
        self._set_iface_type("wlan0", "803\n")
        events: list[str] = []
        sleeps = {"n": 0}

        def _fake_sleep(_s: float) -> None:
            sleeps["n"] += 1
            if sleeps["n"] == 1:
                events.append("sysfs:missing")
                self._remove_iface_type("wlan0")
            elif sleeps["n"] == 2:
                events.append("sysfs:1")
                self._set_iface_type("wlan0", "1\n")

        def _runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                events.append("ip_up")
                return wmp.CommandResult(returncode=0)
            return wmp.CommandResult(returncode=1)

        ctrl = self._make_controller(command_runner=_runner)
        entered, detail = ctrl.enter_monitor_mode()
        self.assertTrue(entered, detail)

        with mock.patch.object(wmp.time, "sleep", side_effect=_fake_sleep):
            res = ctrl.restore()

        self.assertTrue(res["restored"])
        self.assertTrue(res["iface_up"])
        self.assertIsNone(res["iface_up_error"])
        self.assertIsNone(res["error"])
        self.assertEqual(res["verified_con_mode"], 0)
        self.assertEqual(sleeps["n"], 2)
        self.assertEqual(events, ["sysfs:missing", "sysfs:1", "ip_up"])
        self.assertFalse(os.path.exists(self.state_file))

    def test_restore_retries_transient_ip_link_up_failures_until_success(self) -> None:
        self._set_iface_type("wlan0", "1\n")
        ip_calls = {"n": 0}

        def _transient_runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                ip_calls["n"] += 1
                if ip_calls["n"] < 3:
                    return wmp.CommandResult(
                        returncode=1,
                        stderr='Cannot find device "wlan0"\n',
                    )
                return wmp.CommandResult(returncode=0)
            return wmp.CommandResult(returncode=1)

        ctrl = self._make_controller(command_runner=_transient_runner)
        entered, detail = ctrl.enter_monitor_mode()
        self.assertTrue(entered, detail)

        with mock.patch.object(wmp.time, "sleep", return_value=None):
            res = ctrl.restore()

        self.assertTrue(res["restored"])
        self.assertTrue(res["iface_up"])
        self.assertIsNone(res["iface_up_error"])
        self.assertIsNone(res["error"])
        self.assertEqual(ip_calls["n"], 3)
        self.assertFalse(os.path.exists(self.state_file))

    def test_watchdog_restore_polls_803_to_missing_to_ether_and_retries_link_up(self) -> None:
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        runtime.write_json_atomic(
            self.state_file,
            {"active": True, "pid": 54321, "original_con_mode": 0, "target_con_mode": 4},
        )
        self._set_iface_type("wlan0", "803\n")
        sleeps = {"n": 0}
        ip_calls = {"n": 0}

        def _fake_sleep(_s: float) -> None:
            sleeps["n"] += 1
            if sleeps["n"] == 1:
                self._remove_iface_type("wlan0")
            elif sleeps["n"] == 2:
                self._set_iface_type("wlan0", "1\n")

        def _runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                ip_calls["n"] += 1
                if ip_calls["n"] == 1:
                    return wmp.CommandResult(returncode=1, stderr='Cannot find device "wlan0"\n')
                return wmp.CommandResult(returncode=0)
            return wmp.CommandResult(returncode=1)

        ctrl = self._make_controller(command_runner=_runner)
        with mock.patch.object(wmp.time, "sleep", side_effect=_fake_sleep):
            res = ctrl.watchdog_restore()

        self.assertEqual(res["status"], wmp.STATUS_LIVE)
        self.assertEqual(res["reason"], wmp.REASON_WATCHDOG_RESTORED)
        self.assertTrue(res["restored"])
        self.assertTrue(res["iface_up"])
        self.assertIsNone(res["iface_up_error"])
        self.assertEqual(ip_calls["n"], 2)
        self.assertFalse(os.path.exists(self.state_file))

    def test_enter_monitor_mode_rollback_retries_and_preserves_state_on_link_up_failure(self) -> None:
        self._set_iface_type("wlan0", "803\n")
        sleeps = {"n": 0}
        ip_calls = {"n": 0}

        def _fake_sleep(_s: float) -> None:
            sleeps["n"] += 1
            if sleeps["n"] == 1:
                self._set_iface_type("wlan0", "1\n")

        def _retry_ok_runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                ip_calls["n"] += 1
                if ip_calls["n"] == 1:
                    return wmp.CommandResult(returncode=1, stderr='Cannot find device "wlan0"\n')
                return wmp.CommandResult(returncode=0)
            return wmp.CommandResult(returncode=1)

        def _ignore_4_write(path: str, val: int) -> str | None:
            if val == 0:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write("0\n")
            return None

        ctrl = self._make_controller(command_runner=_retry_ok_runner)
        with (
            mock.patch.object(wmp, "_write_con_mode_value", side_effect=_ignore_4_write),
            mock.patch.object(wmp.time, "sleep", side_effect=_fake_sleep),
        ):
            entered, detail = ctrl.enter_monitor_mode()

        self.assertFalse(entered)
        self.assertIn("readback_mismatch", detail)
        self.assertEqual(ip_calls["n"], 2)
        self.assertFalse(os.path.exists(self.state_file))

        # When rollback link-up persistently fails, state breadcrumb must be preserved
        def _always_fail_ip(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                return wmp.CommandResult(returncode=1, stderr='Cannot find device "wlan0"\n')
            return wmp.CommandResult(returncode=1)

        ctrl_fail = self._make_controller(
            command_runner=_always_fail_ip,
            sta_settle_timeout_s=0.02,
            sta_settle_poll_s=0.005,
        )
        with mock.patch.object(wmp, "_write_con_mode_value", side_effect=_ignore_4_write):
            entered2, detail2 = ctrl_fail.enter_monitor_mode()

        self.assertFalse(entered2)
        self.assertIn("readback_mismatch", detail2)
        self.assertTrue(os.path.exists(self.state_file))

    def test_persistent_settle_timeout_preserves_state_and_skips_ip_up(self) -> None:
        self._set_iface_type("wlan0", "803\n")
        ip_calls = {"n": 0}

        def _ok_runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                ip_calls["n"] += 1
                return wmp.CommandResult(returncode=0)
            return wmp.CommandResult(returncode=1)

        ctrl = self._make_controller(
            command_runner=_ok_runner,
            sta_settle_timeout_s=0.02,
            sta_settle_poll_s=0.005,
        )
        entered, detail = ctrl.enter_monitor_mode()
        self.assertTrue(entered, detail)

        res = ctrl.restore()
        self.assertFalse(res["restored"])
        self.assertFalse(res["iface_up"])
        self.assertIn("sta_settle_timeout", res["iface_up_error"])
        self.assertIn("sta_settle_timeout", res["error"])
        self.assertEqual(ip_calls["n"], 0)
        self.assertTrue(os.path.exists(self.state_file))

        # Watchdog restore also fails closed and preserves state file
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        wd_res = ctrl.watchdog_restore()
        self.assertEqual(wd_res["status"], wmp.STATUS_STANDBY)
        self.assertFalse(wd_res["restored"])
        self.assertFalse(wd_res["iface_up"])
        self.assertIn("sta_settle_timeout", wd_res["detail"])
        self.assertEqual(ip_calls["n"], 0)
        self.assertTrue(os.path.exists(self.state_file))

    def test_symlink_iface_type_fails_closed_immediately(self) -> None:
        real_type = os.path.join(self.tmpdir, "real_type")
        with open(real_type, "w", encoding="utf-8") as fh:
            fh.write("1\n")
        iface_dir = os.path.join(self.sys_net_dir, "wlan0")
        os.makedirs(iface_dir, exist_ok=True)
        os.symlink(real_type, os.path.join(iface_dir, "type"))

        ip_calls = {"n": 0}

        def _ok_runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                ip_calls["n"] += 1
                return wmp.CommandResult(returncode=0)
            return wmp.CommandResult(returncode=1)

        ctrl = self._make_controller(command_runner=_ok_runner, sta_settle_timeout_s=5.0)
        avail, val, avail_detail = ctrl.check_available()
        self.assertFalse(avail)
        self.assertEqual(val, 0)
        self.assertEqual(avail_detail, "unsafe_symlink")
        entered, detail = ctrl.enter_monitor_mode()
        self.assertFalse(entered)
        self.assertEqual(detail, "unsafe_symlink")

        # Enter monitor mode with a regular type file, then swap in a symlink to verify
        # restore() and watchdog_restore() fail closed immediately without sleeping.
        type_path = os.path.join(iface_dir, "type")
        os.unlink(type_path)
        self._set_iface_type("wlan0", "1\n")
        entered, detail = ctrl.enter_monitor_mode()
        self.assertTrue(entered, detail)
        os.unlink(type_path)
        os.symlink(real_type, type_path)

        with mock.patch.object(wmp.time, "sleep") as sleep_mock:
            res = ctrl.restore()
        sleep_mock.assert_not_called()
        self.assertFalse(res["restored"])
        self.assertFalse(res["iface_up"])
        self.assertEqual(res["iface_up_error"], "unsafe_symlink")
        self.assertEqual(res["error"], "unsafe_symlink")
        self.assertEqual(ip_calls["n"], 0)
        self.assertTrue(os.path.exists(self.state_file))

        # Watchdog restore also refuses symlinked type path with REASON_UNSAFE_SYMLINK
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        with mock.patch.object(wmp.time, "sleep") as sleep_mock:
            wd_res = ctrl.watchdog_restore()
        sleep_mock.assert_not_called()
        self.assertEqual(wd_res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(wd_res["reason"], prima_con_mode.REASON_UNSAFE_SYMLINK)
        self.assertFalse(wd_res["restored"])
        self.assertFalse(wd_res["iface_up"])
        self.assertEqual(wd_res["detail"], "unsafe_symlink")
        self.assertEqual(ip_calls["n"], 0)
        self.assertTrue(os.path.exists(self.state_file))

        # ELOOP from read_text_no_symlink also fails closed immediately
        with (
            mock.patch.object(
                wmp,
                "read_text_no_symlink",
                return_value=(None, f"OPEN_ERROR:{errno.ELOOP}:/sys/class/net/wlan0/type"),
            ),
            mock.patch.object(wmp.time, "sleep") as sleep_mock,
        ):
            eloop_res = ctrl.restore()
        sleep_mock.assert_not_called()
        self.assertFalse(eloop_res["restored"])
        self.assertFalse(eloop_res["iface_up"])
        self.assertEqual(eloop_res["error"], "unsafe_symlink")
        self.assertEqual(ip_calls["n"], 0)

    def test_non_sta_original_con_mode_skips_arphrd_ether_wait(self) -> None:
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("2\n")
        # Leave sysfs type at 803; restoring con_mode=2 must NOT wait for ARPHRD_ETHER (1)
        self._set_iface_type("wlan0", "803\n")
        ip_calls = {"n": 0}

        def _ok_runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                ip_calls["n"] += 1
                return wmp.CommandResult(returncode=0)
            return wmp.CommandResult(returncode=1)

        ctrl = self._make_controller(command_runner=_ok_runner, sta_settle_timeout_s=5.0)
        entered, detail = ctrl.enter_monitor_mode()
        self.assertTrue(entered, detail)
        self.assertEqual(ctrl.original_mode, 2)

        with mock.patch.object(wmp.time, "sleep") as sleep_mock:
            res = ctrl.restore()
        sleep_mock.assert_not_called()
        self.assertTrue(res["restored"])
        self.assertTrue(res["iface_up"])
        self.assertEqual(res["target"], 2)
        self.assertEqual(res["verified_con_mode"], 2)
        self.assertEqual(ip_calls["n"], 1)
        self.assertFalse(os.path.exists(self.state_file))

    def test_run_capture_forwards_sta_settle_params(self) -> None:
        self._set_iface_type("wlan0", "803\n")
        ip_calls = {"n": 0}

        def _ok_runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                ip_calls["n"] += 1
                return wmp.CommandResult(returncode=0)
            return wmp.CommandResult(returncode=1)

        res = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=0.05,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            packet_source=_FakePacketSource([]),
            poll_timeout_s=0.01,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=_ok_runner,
            sys_net_dir=self.sys_net_dir,
            sta_settle_timeout_s=0.02,
            sta_settle_poll_s=0.005,
        )
        self.assertFalse(res["restore"]["restored"])
        self.assertFalse(res["restore"]["iface_up"])
        self.assertIn("sta_settle_timeout", res["restore"]["error"])
        self.assertEqual(ip_calls["n"], 0)
        self.assertTrue(os.path.exists(self.state_file))

    def test_missing_sysfs_type_leaves_independent_retry_budget_for_link_up(self) -> None:
        # Ensure /sys/class/net/wlan0/type does not exist so _wait_for_sta_iface
        # consumes the full settle budget before returning (True, None).
        self._remove_iface_type("wlan0")
        now = [100.0]
        ip_calls = {"n": 0}

        def _fake_monotonic() -> float:
            return now[0]

        def _fake_sleep(secs: float) -> None:
            now[0] += max(0.0, secs)

        def _runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                ip_calls["n"] += 1
                if ip_calls["n"] == 1:
                    return wmp.CommandResult(
                        returncode=1,
                        stderr='Cannot find device "wlan0"\n',
                    )
                return wmp.CommandResult(returncode=0)
            return wmp.CommandResult(returncode=1)

        ctrl = self._make_controller(
            command_runner=_runner,
            sta_settle_timeout_s=0.05,
            sta_settle_poll_s=0.01,
        )
        entered, detail = ctrl.enter_monitor_mode()
        self.assertTrue(entered, detail)

        with (
            mock.patch.object(wmp.time, "monotonic", side_effect=_fake_monotonic),
            mock.patch.object(wmp.time, "sleep", side_effect=_fake_sleep),
        ):
            res = ctrl.restore()

        self.assertTrue(res["restored"])
        self.assertTrue(res["iface_up"])
        self.assertIsNone(res["iface_up_error"])
        self.assertIsNone(res["error"])
        self.assertEqual(ip_calls["n"], 2)
        self.assertGreater(now[0], 100.05)
        self.assertFalse(os.path.exists(self.state_file))

    def test_slow_803_to_ether_near_settle_deadline_still_retries_link_up(self) -> None:
        self._set_iface_type("wlan0", "803\n")
        now = [200.0]
        ip_calls = {"n": 0}

        def _fake_monotonic() -> float:
            return now[0]

        def _fake_sleep(secs: float) -> None:
            now[0] += max(0.0, secs)
            # Transition from 803 to 1 right at the end of the settle window.
            if now[0] >= 200.049:
                self._set_iface_type("wlan0", "1\n")

        def _runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                ip_calls["n"] += 1
                if ip_calls["n"] == 1:
                    # Simulate attempt 1 taking long enough to cross the original settle deadline.
                    now[0] += 0.005
                    return wmp.CommandResult(
                        returncode=1,
                        stderr='Cannot find device "wlan0"\n',
                    )
                return wmp.CommandResult(returncode=0)
            return wmp.CommandResult(returncode=1)

        ctrl = self._make_controller(
            command_runner=_runner,
            sta_settle_timeout_s=0.05,
            sta_settle_poll_s=0.01,
        )
        entered, detail = ctrl.enter_monitor_mode()
        self.assertTrue(entered, detail)

        with (
            mock.patch.object(wmp.time, "monotonic", side_effect=_fake_monotonic),
            mock.patch.object(wmp.time, "sleep", side_effect=_fake_sleep),
        ):
            res = ctrl.restore()

        self.assertTrue(res["restored"])
        self.assertTrue(res["iface_up"])
        self.assertIsNone(res["iface_up_error"])
        self.assertIsNone(res["error"])
        self.assertEqual(ip_calls["n"], 2)
        self.assertFalse(os.path.exists(self.state_file))

    def test_link_up_fails_fast_on_rc_127_and_command_timeout(self) -> None:
        self._set_iface_type("wlan0", "1\n")

        # 1. returncode == 127 (ip binary not found) must fail immediately without sleeping
        rc127_calls = {"n": 0}

        def _rc127_runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                rc127_calls["n"] += 1
                return wmp.CommandResult(returncode=127, stderr="not found")
            return wmp.CommandResult(returncode=1)

        ctrl_127 = self._make_controller(
            command_runner=_rc127_runner,
            sta_settle_timeout_s=2.0,
            sta_settle_poll_s=0.05,
        )
        entered, detail = ctrl_127.enter_monitor_mode()
        self.assertTrue(entered, detail)

        with mock.patch.object(wmp.time, "sleep") as sleep_mock:
            res_127 = ctrl_127.restore()
        sleep_mock.assert_not_called()
        self.assertFalse(res_127["restored"])
        self.assertFalse(res_127["iface_up"])
        self.assertEqual(res_127["iface_up_error"], "iface_up_failed:rc=127")
        self.assertEqual(res_127["error"], "iface_up_failed:rc=127")
        self.assertEqual(rc127_calls["n"], 1)
        self.assertTrue(os.path.exists(self.state_file))

        # 2. command timeout must fail immediately without sleeping
        timeout_calls = {"n": 0}

        def _timeout_runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                timeout_calls["n"] += 1
                return wmp.CommandResult(returncode=-1, timed_out=True)
            return wmp.CommandResult(returncode=1)

        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        if os.path.exists(self.state_file):
            os.unlink(self.state_file)

        ctrl_to = self._make_controller(
            command_runner=_timeout_runner,
            sta_settle_timeout_s=2.0,
            sta_settle_poll_s=0.05,
        )
        entered_to, detail_to = ctrl_to.enter_monitor_mode()
        self.assertTrue(entered_to, detail_to)

        with mock.patch.object(wmp.time, "sleep") as sleep_mock:
            res_to = ctrl_to.restore()
        sleep_mock.assert_not_called()
        self.assertFalse(res_to["restored"])
        self.assertFalse(res_to["iface_up"])
        self.assertEqual(res_to["iface_up_error"], "iface_up_timeout:wlan0")
        self.assertEqual(res_to["error"], "iface_up_timeout:wlan0")
        self.assertEqual(timeout_calls["n"], 1)
        self.assertTrue(os.path.exists(self.state_file))

    def test_zero_settle_timeout_runs_single_shot_without_sleeping(self) -> None:
        self._remove_iface_type("wlan0")
        ip_calls = {"n": 0}

        def _fail_runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                ip_calls["n"] += 1
                return wmp.CommandResult(returncode=1)
            return wmp.CommandResult(returncode=1)

        ctrl = self._make_controller(
            command_runner=_fail_runner,
            sta_settle_timeout_s=0.0,
            sta_settle_poll_s=0.05,
        )
        entered, detail = ctrl.enter_monitor_mode()
        self.assertTrue(entered, detail)

        with mock.patch.object(wmp.time, "sleep") as sleep_mock:
            res = ctrl.restore()
        sleep_mock.assert_not_called()
        self.assertFalse(res["restored"])
        self.assertFalse(res["iface_up"])
        self.assertEqual(res["iface_up_error"], "iface_up_failed:rc=1")
        self.assertEqual(res["error"], "iface_up_failed:rc=1")
        self.assertEqual(ip_calls["n"], 1)
        self.assertTrue(os.path.exists(self.state_file))

    def test_run_capture_and_main_abort_on_failed_watchdog_recovery_symlink_type(self) -> None:
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        real_type = os.path.join(self.tmpdir, "real_type")
        with open(real_type, "w", encoding="utf-8") as fh:
            fh.write("1\n")
        iface_dir = os.path.join(self.sys_net_dir, "wlan0")
        os.makedirs(iface_dir, exist_ok=True)
        type_path = os.path.join(iface_dir, "type")
        if os.path.lexists(type_path):
            os.unlink(type_path)
        os.symlink(real_type, type_path)

        writes: list[int] = []
        real_write = wmp._write_con_mode_value

        def _track_write(path: str, value: int) -> str | None:
            writes.append(value)
            return real_write(path, value)

        source = _FakePacketSource([(1750000000.01, _build_beacon_frame())])
        with mock.patch.object(wmp, "_write_con_mode_value", side_effect=_track_write):
            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.1,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
                packet_source=source,
                env={},
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                command_runner=self._ok_runner,
                sys_net_dir=self.sys_net_dir,
                sta_settle_timeout_s=0.05,
                sta_settle_poll_s=0.005,
            )

        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], prima_con_mode.REASON_UNSAFE_SYMLINK)
        self.assertEqual(res["detail"], "unsafe_symlink")
        self.assertTrue(res["watchdog"]["recovery_attempted"])
        self.assertEqual(res["watchdog"]["status"], wmp.STATUS_STANDBY)
        self.assertIn("transport", res)
        self.assertEqual(writes, [wmp.CON_MODE_STA])
        self.assertFalse(source.opened)
        persisted = [r for r in runtime.load_jsonl(self.jsonl_file) if r.get("kind") == "summary"]
        self.assertEqual(len(persisted), 1)
        self.assertEqual(persisted[0]["reason"], prima_con_mode.REASON_UNSAFE_SYMLINK)

        # Verify main() returns exit code 1 on failed pre-capture watchdog recovery
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        real_run_capture = wmp.run_capture
        main_source = _FakePacketSource([(1750000000.01, _build_beacon_frame())])
        main_writes: list[int] = []

        def _track_main_write(path: str, value: int) -> str | None:
            main_writes.append(value)
            return real_write(path, value)

        def _wrapped_run_capture(**kwargs):
            kwargs["sys_net_dir"] = self.sys_net_dir
            kwargs["sta_settle_timeout_s"] = 0.05
            kwargs["sta_settle_poll_s"] = 0.005
            kwargs["command_runner"] = self._ok_runner
            kwargs["packet_source"] = main_source
            kwargs["env"] = {}
            return real_run_capture(**kwargs)

        stdout_buf = io.StringIO()
        with (
            mock.patch.object(wmp, "_write_con_mode_value", side_effect=_track_main_write),
            mock.patch.object(wmp, "run_capture", side_effect=_wrapped_run_capture),
            mock.patch("sys.stdout", stdout_buf),
        ):
            rc = wmp.main(
                [
                    "--allow-monitor-mode",
                    "--duration-s",
                    "0.1",
                    "--con-mode-path",
                    self.con_mode,
                    "--usb-state-path",
                    self.usb_state,
                    "--usb-functions-path",
                    self.usb_functions,
                    "--lockfile",
                    self.lockfile,
                    "--state-file",
                    self.state_file,
                    "--jsonl",
                    os.path.join(self.tmpdir, "main_symlink_wd.jsonl"),
                    "--json",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(main_writes, [wmp.CON_MODE_STA])
        self.assertFalse(main_source.opened)
        emitted = json.loads(stdout_buf.getvalue())
        self.assertEqual(emitted["status"], wmp.STATUS_STANDBY)
        self.assertEqual(emitted["reason"], prima_con_mode.REASON_UNSAFE_SYMLINK)
        self.assertTrue(emitted["watchdog"]["recovery_attempted"])

    def test_run_capture_and_main_abort_on_failed_watchdog_recovery_settle_timeout(self) -> None:
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        self._set_iface_type("wlan0", "803\n")

        writes: list[int] = []
        real_write = wmp._write_con_mode_value

        def _track_write(path: str, value: int) -> str | None:
            writes.append(value)
            return real_write(path, value)

        source = _FakePacketSource([(1750000000.01, _build_beacon_frame())])
        with mock.patch.object(wmp, "_write_con_mode_value", side_effect=_track_write):
            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.1,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
                packet_source=source,
                env={},
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                command_runner=self._ok_runner,
                sys_net_dir=self.sys_net_dir,
                sta_settle_timeout_s=0.02,
                sta_settle_poll_s=0.005,
            )

        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
        self.assertIn("sta_settle_timeout", res["detail"])
        self.assertTrue(res["watchdog"]["recovery_attempted"])
        self.assertEqual(writes, [wmp.CON_MODE_STA])
        self.assertFalse(source.opened)
        persisted = [r for r in runtime.load_jsonl(self.jsonl_file) if r.get("kind") == "summary"]
        self.assertEqual(len(persisted), 1)
        self.assertIn("sta_settle_timeout", persisted[0]["detail"])

        # Verify main() exits 1 on settle timeout during pre-capture watchdog recovery
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        real_run_capture = wmp.run_capture
        main_source = _FakePacketSource([(1750000000.01, _build_beacon_frame())])
        main_writes: list[int] = []

        def _track_main_write(path: str, value: int) -> str | None:
            main_writes.append(value)
            return real_write(path, value)

        def _wrapped_run_capture(**kwargs):
            kwargs["sys_net_dir"] = self.sys_net_dir
            kwargs["sta_settle_timeout_s"] = 0.02
            kwargs["sta_settle_poll_s"] = 0.005
            kwargs["command_runner"] = self._ok_runner
            kwargs["packet_source"] = main_source
            kwargs["env"] = {}
            return real_run_capture(**kwargs)

        stdout_buf = io.StringIO()
        with (
            mock.patch.object(wmp, "_write_con_mode_value", side_effect=_track_main_write),
            mock.patch.object(wmp, "run_capture", side_effect=_wrapped_run_capture),
            mock.patch("sys.stdout", stdout_buf),
        ):
            rc = wmp.main(
                [
                    "--allow-monitor-mode",
                    "--duration-s",
                    "0.1",
                    "--con-mode-path",
                    self.con_mode,
                    "--usb-state-path",
                    self.usb_state,
                    "--usb-functions-path",
                    self.usb_functions,
                    "--lockfile",
                    self.lockfile,
                    "--state-file",
                    self.state_file,
                    "--jsonl",
                    os.path.join(self.tmpdir, "main_settle_wd.jsonl"),
                    "--json",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(main_writes, [wmp.CON_MODE_STA])
        self.assertFalse(main_source.opened)
        emitted = json.loads(stdout_buf.getvalue())
        self.assertEqual(emitted["status"], wmp.STATUS_STANDBY)
        self.assertIn("sta_settle_timeout", emitted["detail"])
        self.assertTrue(emitted["watchdog"]["recovery_attempted"])

    def test_run_capture_and_main_abort_on_watchdog_write_failure(self) -> None:
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        self._set_iface_type("wlan0", "1\n")

        writes: list[int] = []

        def _fail_write(path: str, value: int) -> str:
            writes.append(value)
            return "permission_denied"

        source = _FakePacketSource([(1750000000.01, _build_beacon_frame())])
        with mock.patch.object(wmp, "_write_con_mode_value", side_effect=_fail_write):
            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.1,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
                packet_source=source,
                env={},
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                command_runner=self._ok_runner,
                sys_net_dir=self.sys_net_dir,
                sta_settle_timeout_s=0.05,
                sta_settle_poll_s=0.005,
            )

        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
        self.assertEqual(res["detail"], "permission_denied")
        self.assertTrue(res["watchdog"]["recovery_attempted"])
        self.assertEqual(writes, [wmp.CON_MODE_STA])
        self.assertFalse(source.opened)

        # Verify main() returns exit code 1 on watchdog write failure
        main_source = _FakePacketSource([(1750000000.01, _build_beacon_frame())])
        main_writes: list[int] = []

        def _fail_main_write(path: str, value: int) -> str:
            main_writes.append(value)
            return "permission_denied"

        stdout_buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(wmp, "default_command_runner", self._ok_runner),
            mock.patch.object(wmp, "RawPacketSource", return_value=main_source),
            mock.patch.object(wmp, "_write_con_mode_value", side_effect=_fail_main_write),
            mock.patch("sys.stdout", stdout_buf),
        ):
            rc = wmp.main(
                [
                    "--allow-monitor-mode",
                    "--duration-s",
                    "0.1",
                    "--con-mode-path",
                    self.con_mode,
                    "--usb-state-path",
                    self.usb_state,
                    "--usb-functions-path",
                    self.usb_functions,
                    "--lockfile",
                    self.lockfile,
                    "--state-file",
                    self.state_file,
                    "--jsonl",
                    os.path.join(self.tmpdir, "main_write_fail_wd.jsonl"),
                    "--json",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertEqual(main_writes, [wmp.CON_MODE_STA])
        self.assertFalse(main_source.opened)
        emitted = json.loads(stdout_buf.getvalue())
        self.assertEqual(emitted["status"], wmp.STATUS_STANDBY)
        self.assertEqual(emitted["detail"], "permission_denied")
        self.assertTrue(emitted["watchdog"]["recovery_attempted"])

    def test_clean_run_refuses_symlinked_iface_type_and_eloop_without_entering_monitor_mode(self) -> None:
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        real_type = os.path.join(self.tmpdir, "real_type")
        with open(real_type, "w", encoding="utf-8") as fh:
            fh.write("1\n")
        iface_dir = os.path.join(self.sys_net_dir, "wlan0")
        os.makedirs(iface_dir, exist_ok=True)
        type_path = os.path.join(iface_dir, "type")
        if os.path.lexists(type_path):
            os.unlink(type_path)
        os.symlink(real_type, type_path)

        writes: list[int] = []
        real_write = wmp._write_con_mode_value

        def _track_write(path: str, value: int) -> str | None:
            writes.append(value)
            return real_write(path, value)

        source = _FakePacketSource([(1750000000.01, _build_beacon_frame())])
        with mock.patch.object(wmp, "_write_con_mode_value", side_effect=_track_write):
            res = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.1,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
                packet_source=source,
                env={},
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                command_runner=self._ok_runner,
                sys_net_dir=self.sys_net_dir,
                sta_settle_timeout_s=0.05,
                sta_settle_poll_s=0.005,
            )

        self.assertEqual(res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(res["reason"], prima_con_mode.REASON_UNSAFE_SYMLINK)
        self.assertEqual(res["detail"], "unsafe_symlink")
        self.assertEqual(res["watchdog"]["status"], wmp.STATUS_LIVE)
        self.assertFalse(res["watchdog"]["recovery_attempted"])
        self.assertEqual(writes, [])
        self.assertFalse(source.opened)

        # ELOOP from read_text_no_symlink in check_available() also fails closed
        ctrl = self._make_controller(command_runner=self._ok_runner)
        with mock.patch.object(
            wmp,
            "read_text_no_symlink",
            return_value=(None, f"OPEN_ERROR:{errno.ELOOP}:/sys/class/net/wlan0/type"),
        ):
            avail, val, detail = ctrl.check_available()
        self.assertFalse(avail)
        self.assertEqual(val, 0)
        self.assertEqual(detail, "unsafe_symlink")

    def test_main_missing_con_mode_returns_zero_standby(self) -> None:
        missing = os.path.join(self.tmpdir, "missing_con_mode")
        stdout_buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            mock.patch.object(wmp, "default_command_runner", self._ok_runner),
            mock.patch("sys.stdout", stdout_buf),
        ):
            rc = wmp.main(
                [
                    "--allow-monitor-mode",
                    "--duration-s",
                    "0.1",
                    "--con-mode-path",
                    missing,
                    "--usb-state-path",
                    self.usb_state,
                    "--usb-functions-path",
                    self.usb_functions,
                    "--lockfile",
                    self.lockfile,
                    "--state-file",
                    self.state_file,
                    "--jsonl",
                    os.path.join(self.tmpdir, "main_missing.jsonl"),
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        emitted = json.loads(stdout_buf.getvalue())
        self.assertEqual(emitted["status"], wmp.STATUS_STANDBY)
        self.assertEqual(emitted["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
        self.assertEqual(emitted["detail"], "missing")
        self.assertFalse(emitted["watchdog"]["recovery_attempted"])


class TestStateFileRestoreAndRefusalGuards(unittest.TestCase):
    """Regression tests for state-file symlink/write guards, restore validation, and refusal mapping."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="wmp_state_guards_")
        self.con_mode = os.path.join(self.tmpdir, "con_mode")
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        self.lockfile = os.path.join(self.tmpdir, "prima_con_mode.lock")
        self.state_file = os.path.join(self.tmpdir, "con_mode_state.json")
        self.jsonl_file = os.path.join(self.tmpdir, "capture.jsonl")
        self.usb_state = os.path.join(self.tmpdir, "usb_state")
        self.usb_functions = os.path.join(self.tmpdir, "usb_functions")
        with open(self.usb_state, "w", encoding="utf-8") as fh:
            fh.write("CONFIGURED\n")
        with open(self.usb_functions, "w", encoding="utf-8") as fh:
            fh.write("adb\n")
        self.sys_net_dir = os.path.join(self.tmpdir, "sys_class_net")
        os.makedirs(os.path.join(self.sys_net_dir, "wlan0"), exist_ok=True)
        with open(os.path.join(self.sys_net_dir, "wlan0", "type"), "w", encoding="utf-8") as fh:
            fh.write("1\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _read_con_mode(self) -> str:
        with open(self.con_mode, "r", encoding="utf-8") as fh:
            return fh.read().strip()

    def _ok_runner(self, cmd: list[str], timeout_s: float = 5.0) -> wmp.CommandResult:
        if list(cmd)[:3] == ["ip", "link", "set"]:
            return wmp.CommandResult(returncode=0)
        return wmp.CommandResult(returncode=1)

    def test_failed_state_write_leaves_con_mode_untouched_and_skips_spurious_restore(self) -> None:
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("2\n")
        blocked_parent = os.path.join(self.tmpdir, "blocked_parent_file")
        with open(blocked_parent, "w", encoding="utf-8") as fh:
            fh.write("not a directory\n")
        blocked_state = os.path.join(blocked_parent, "con_mode_state.json")

        ip_calls = {"n": 0}

        def _counting_runner(cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
            if list(cmd)[:3] == ["ip", "link", "set"]:
                ip_calls["n"] += 1
                return wmp.CommandResult(returncode=0)
            return wmp.CommandResult(returncode=1)

        ctrl = wmp.ConModeController(
            con_mode_path=self.con_mode,
            state_path=blocked_state,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=_counting_runner,
            sys_net_dir=self.sys_net_dir,
        )
        entered, detail = ctrl.enter_monitor_mode()
        self.assertFalse(entered)
        self.assertTrue(detail.startswith("state_write_failed:"), detail)
        self.assertIsNone(ctrl.original_mode)
        self.assertFalse(ctrl.in_monitor_mode)
        self.assertEqual(self._read_con_mode(), "2")
        self.assertEqual(ip_calls["n"], 0)

        summary = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=0.05,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=blocked_state,
            jsonl_path=self.jsonl_file,
            packet_source=_FakePacketSource([]),
            poll_timeout_s=0.01,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=_counting_runner,
            sys_net_dir=self.sys_net_dir,
        )
        self.assertEqual(summary["status"], wmp.STATUS_STANDBY)
        self.assertEqual(summary["reason"], wmp.REASON_CON_MODE_UNAVAILABLE)
        self.assertTrue(summary["detail"].startswith("state_write_failed:"), summary["detail"])
        self.assertEqual(
            summary["restore"],
            {"restored": False, "target": None, "error": None},
        )
        self.assertEqual(self._read_con_mode(), "2")
        self.assertEqual(ip_calls["n"], 0)

    def test_symlinked_state_file_fails_closed_without_unlinking_or_writing_con_mode(self) -> None:
        target_json = os.path.join(self.tmpdir, "real_state.json")
        runtime.write_json_atomic(
            target_json,
            {"active": True, "pid": 99999, "original_con_mode": 1, "target_con_mode": 4},
        )
        os.symlink(target_json, self.state_file)

        # 1. watchdog_restore with con_mode=4 must fail closed and leave symlink & con_mode intact
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        ctrl = wmp.ConModeController(
            con_mode_path=self.con_mode,
            state_path=self.state_file,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=self._ok_runner,
            sys_net_dir=self.sys_net_dir,
        )
        wd_res = ctrl.watchdog_restore()
        self.assertEqual(wd_res["status"], wmp.STATUS_STANDBY)
        self.assertEqual(wd_res["reason"], wmp.REASON_UNSAFE_SYMLINK)
        self.assertEqual(wd_res["detail"], "unsafe_symlink")
        self.assertFalse(wd_res["restored"])
        self.assertTrue(os.path.islink(self.state_file))
        self.assertEqual(self._read_con_mode(), "4")

        # 2. enter_monitor_mode with con_mode=4 and con_mode=0 must reject symlinked state_path
        for initial_mode in ("4", "0"):
            with self.subTest(initial_mode=initial_mode):
                with open(self.con_mode, "w", encoding="utf-8") as fh:
                    fh.write(f"{initial_mode}\n")
                entered, detail = ctrl.enter_monitor_mode()
                self.assertFalse(entered)
                self.assertEqual(detail, "unsafe_symlink")
                self.assertIsNone(ctrl.original_mode)
                self.assertTrue(os.path.islink(self.state_file))
                self.assertEqual(self._read_con_mode(), initial_mode)

        # 3. run_capture returns STATUS_STANDBY + REASON_UNSAFE_SYMLINK without unlinking or writing
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        summary = wmp.run_capture(
            allow_monitor_mode=True,
            duration_s=0.05,
            con_mode_path=self.con_mode,
            lockfile=self.lockfile,
            state_file=self.state_file,
            jsonl_path=self.jsonl_file,
            packet_source=_FakePacketSource([]),
            poll_timeout_s=0.01,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=self._ok_runner,
            sys_net_dir=self.sys_net_dir,
        )
        self.assertEqual(summary["status"], wmp.STATUS_STANDBY)
        self.assertEqual(summary["reason"], wmp.REASON_UNSAFE_SYMLINK)
        self.assertEqual(summary["detail"], "unsafe_symlink")
        self.assertTrue(os.path.islink(self.state_file))
        self.assertEqual(self._read_con_mode(), "0")

    def test_missing_and_malformed_state_file_still_recovers_stuck_monitor_mode(self) -> None:
        for case_name, content in (
            ("missing", None),
            ("malformed_json", "{not-valid-json"),
            ("non_dict_json", "[1, 2, 3]\n"),
        ):
            with self.subTest(case=case_name):
                with open(self.con_mode, "w", encoding="utf-8") as fh:
                    fh.write("4\n")
                if content is None:
                    if os.path.exists(self.state_file):
                        os.unlink(self.state_file)
                else:
                    with open(self.state_file, "w", encoding="utf-8") as fh:
                        fh.write(content)
                ctrl = wmp.ConModeController(
                    con_mode_path=self.con_mode,
                    state_path=self.state_file,
                    env={},
                    usb_state_path=self.usb_state,
                    usb_functions_path=self.usb_functions,
                    command_runner=self._ok_runner,
                    sys_net_dir=self.sys_net_dir,
                )
                res = ctrl.watchdog_restore()
                self.assertEqual(res["status"], wmp.STATUS_LIVE)
                self.assertEqual(res["reason"], wmp.REASON_WATCHDOG_RESTORED)
                self.assertTrue(res["restored"])
                self.assertEqual(res["restored_con_mode"], wmp.CON_MODE_STA)
                self.assertEqual(self._read_con_mode(), "0")

    def test_invalid_original_con_mode_values_fall_back_to_sta_and_valid_preserved(self) -> None:
        invalid_candidates = [True, False, -7, wmp.CON_MODE_MONITOR, 99, "2"]
        for bad_val in invalid_candidates:
            with self.subTest(path="watchdog_restore", bad_val=bad_val):
                with open(self.con_mode, "w", encoding="utf-8") as fh:
                    fh.write("4\n")
                runtime.write_json_atomic(
                    self.state_file,
                    {"active": True, "pid": 12345, "original_con_mode": bad_val},
                )
                ctrl = wmp.ConModeController(
                    con_mode_path=self.con_mode,
                    state_path=self.state_file,
                    env={},
                    usb_state_path=self.usb_state,
                    usb_functions_path=self.usb_functions,
                    command_runner=self._ok_runner,
                    sys_net_dir=self.sys_net_dir,
                )
                res = ctrl.watchdog_restore()
                self.assertTrue(res["restored"])
                self.assertEqual(res["restored_con_mode"], wmp.CON_MODE_STA)
                self.assertEqual(self._read_con_mode(), "0")

            with self.subTest(path="enter_monitor_mode", bad_val=bad_val):
                with open(self.con_mode, "w", encoding="utf-8") as fh:
                    fh.write("4\n")
                runtime.write_json_atomic(
                    self.state_file,
                    {"active": True, "pid": 12345, "original_con_mode": bad_val},
                )
                ctrl = wmp.ConModeController(
                    con_mode_path=self.con_mode,
                    state_path=self.state_file,
                    env={},
                    usb_state_path=self.usb_state,
                    usb_functions_path=self.usb_functions,
                    command_runner=self._ok_runner,
                    sys_net_dir=self.sys_net_dir,
                )
                entered, detail = ctrl.enter_monitor_mode()
                self.assertTrue(entered, detail)
                self.assertEqual(ctrl.original_mode, wmp.CON_MODE_STA)
                restored = ctrl.restore()
                self.assertTrue(restored["restored"])
                self.assertEqual(restored["target"], wmp.CON_MODE_STA)
                self.assertEqual(self._read_con_mode(), "0")

        # Valid non-STA mode (2) must remain preserved in both paths
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        runtime.write_json_atomic(
            self.state_file,
            {"active": True, "pid": 12345, "original_con_mode": 2},
        )
        ctrl_valid = wmp.ConModeController(
            con_mode_path=self.con_mode,
            state_path=self.state_file,
            env={},
            usb_state_path=self.usb_state,
            usb_functions_path=self.usb_functions,
            command_runner=self._ok_runner,
            sys_net_dir=self.sys_net_dir,
        )
        entered_v, detail_v = ctrl_valid.enter_monitor_mode()
        self.assertTrue(entered_v, detail_v)
        self.assertEqual(ctrl_valid.original_mode, 2)
        restored_v = ctrl_valid.restore()
        self.assertTrue(restored_v["restored"])
        self.assertEqual(restored_v["target"], 2)
        self.assertEqual(self._read_con_mode(), "2")

    def test_run_capture_forwards_sys_net_dir_to_raw_packet_source(self) -> None:
        captured_kwargs: dict[str, object] = {}
        custom_sys_net = Path(self.sys_net_dir)

        # Verify RawPacketSource accepts PathLike directly
        direct_src = wmp.RawPacketSource(iface="wlan0", sys_net_dir=custom_sys_net)
        self.assertEqual(direct_src.sys_net_dir, os.fspath(custom_sys_net))

        class _SpyPacketSource(_FakePacketSource):
            def __init__(self, *, iface: str = wmp.DEFAULT_IFACE, sys_net_dir=wmp.DEFAULT_SYS_NET_DIR) -> None:
                super().__init__([])
                captured_kwargs["iface"] = iface
                captured_kwargs["sys_net_dir"] = sys_net_dir

        with mock.patch.object(wmp, "RawPacketSource", side_effect=_SpyPacketSource):
            summary = wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.05,
                iface="wlan0",
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=self.jsonl_file,
                packet_source=None,
                poll_timeout_s=0.01,
                env={},
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                command_runner=self._ok_runner,
                sys_net_dir=custom_sys_net,
            )

        self.assertEqual(captured_kwargs.get("iface"), "wlan0")
        self.assertEqual(captured_kwargs.get("sys_net_dir"), custom_sys_net)
        self.assertEqual(summary["status"], wmp.STATUS_STANDBY)
        self.assertEqual(summary["reason"], wmp.REASON_NO_FRAMES_CAPTURED)

    def test_run_capture_preserves_specific_enter_monitor_mode_refusal_reasons(self) -> None:
        cases = [
            ("unsafe_symlink", wmp.REASON_UNSAFE_SYMLINK),
            ("readback_failed:unsafe_symlink", wmp.REASON_UNSAFE_SYMLINK),
            (wmp.REASON_WIFI_TRANSPORT_REFUSED, wmp.REASON_WIFI_TRANSPORT_REFUSED),
            (wmp.REASON_USB_ADB_UNVERIFIED, wmp.REASON_USB_ADB_UNVERIFIED),
            ("permission_denied", wmp.REASON_CON_MODE_UNAVAILABLE),
        ]
        for enter_detail, expected_reason in cases:
            with self.subTest(enter_detail=enter_detail):
                with mock.patch.object(
                    wmp.ConModeController,
                    "enter_monitor_mode",
                    return_value=(False, enter_detail),
                ):
                    summary = wmp.run_capture(
                        allow_monitor_mode=True,
                        duration_s=0.05,
                        con_mode_path=self.con_mode,
                        lockfile=self.lockfile,
                        state_file=self.state_file,
                        jsonl_path=self.jsonl_file,
                        packet_source=_FakePacketSource([]),
                        poll_timeout_s=0.01,
                        env={},
                        usb_state_path=self.usb_state,
                        usb_functions_path=self.usb_functions,
                        command_runner=self._ok_runner,
                        sys_net_dir=self.sys_net_dir,
                    )
                self.assertEqual(summary["status"], wmp.STATUS_STANDBY)
                self.assertEqual(summary["reason"], expected_reason)
                self.assertEqual(summary["detail"], enter_detail)

    def test_run_capture_refusals_do_not_invoke_watchdog_or_mutate_sysfs_with_stale_state(self) -> None:
        cases = [
            (
                "opt_in_refused",
                False,
                {},
                wmp.REASON_OPT_IN_REQUIRED,
            ),
            (
                "wifi_ssh_refused",
                True,
                {"SSH_CONNECTION": "192.168.1.50 51234 192.168.1.2 22"},
                wmp.REASON_WIFI_TRANSPORT_REFUSED,
            ),
        ]
        for case_name, allow_flag, run_env, expected_reason in cases:
            with self.subTest(case=case_name):
                with open(self.con_mode, "w", encoding="utf-8") as fh:
                    fh.write("0\n")
                runtime.write_json_atomic(
                    self.state_file,
                    {
                        "active": True,
                        "pid": 999999,
                        "con_mode_path": self.con_mode,
                        "original_con_mode": 1,
                        "target_con_mode": 4,
                        "ts": time.time() - 60.0,
                    },
                )
                writes: list[int] = []
                ip_calls: list[list[str]] = []
                real_write = wmp._write_con_mode_value

                def _track_write(path: str, value: int) -> str | None:
                    writes.append(value)
                    return real_write(path, value)

                def _track_runner(cmd, timeout_s=5.0):
                    argv = list(cmd)
                    if argv[:3] == ["ip", "link", "set"]:
                        ip_calls.append(argv)
                    return self._ok_runner(cmd, timeout_s=timeout_s)

                with mock.patch.object(wmp, "_write_con_mode_value", side_effect=_track_write):
                    summary = wmp.run_capture(
                        allow_monitor_mode=allow_flag,
                        duration_s=0.05,
                        con_mode_path=self.con_mode,
                        lockfile=self.lockfile,
                        state_file=self.state_file,
                        jsonl_path=self.jsonl_file,
                        packet_source=_FakePacketSource([]),
                        poll_timeout_s=0.01,
                        env=run_env,
                        usb_state_path=self.usb_state,
                        usb_functions_path=self.usb_functions,
                        command_runner=_track_runner,
                        sys_net_dir=self.sys_net_dir,
                    )

                self.assertEqual(summary["status"], wmp.STATUS_STANDBY)
                self.assertEqual(summary["reason"], expected_reason)
                self.assertIsNone(summary["watchdog"])
                self.assertEqual(self._read_con_mode(), "0")
                self.assertTrue(os.path.exists(self.state_file))
                self.assertEqual(writes, [])
                self.assertEqual(ip_calls, [])

    def test_watchdog_restore_and_watchdog_only_clean_stale_state_without_mutating_non_monitor_con_mode(
        self,
    ) -> None:
        for mode in ("controller", "watchdog_only"):
            with self.subTest(mode=mode):
                with open(self.con_mode, "w", encoding="utf-8") as fh:
                    fh.write("0\n")
                runtime.write_json_atomic(
                    self.state_file,
                    {
                        "active": True,
                        "pid": 999999,
                        "con_mode_path": self.con_mode,
                        "original_con_mode": 1,
                        "target_con_mode": 4,
                        "ts": time.time() - 60.0,
                    },
                )
                writes: list[int] = []
                ip_calls: list[list[str]] = []
                real_write = wmp._write_con_mode_value

                def _track_write(path: str, value: int) -> str | None:
                    writes.append(value)
                    return real_write(path, value)

                def _track_runner(cmd, timeout_s=5.0):
                    argv = list(cmd)
                    if argv[:3] == ["ip", "link", "set"]:
                        ip_calls.append(argv)
                    return self._ok_runner(cmd, timeout_s=timeout_s)

                with mock.patch.object(wmp, "_write_con_mode_value", side_effect=_track_write):
                    if mode == "controller":
                        ctrl = wmp.ConModeController(
                            con_mode_path=self.con_mode,
                            state_path=self.state_file,
                            env={},
                            usb_state_path=self.usb_state,
                            usb_functions_path=self.usb_functions,
                            command_runner=_track_runner,
                            sys_net_dir=self.sys_net_dir,
                        )
                        res = ctrl.watchdog_restore()
                    else:
                        res = wmp.run_capture(
                            watchdog_only=True,
                            con_mode_path=self.con_mode,
                            lockfile=self.lockfile,
                            state_file=self.state_file,
                            jsonl_path=self.jsonl_file,
                            env={},
                            usb_state_path=self.usb_state,
                            usb_functions_path=self.usb_functions,
                            command_runner=_track_runner,
                            sys_net_dir=self.sys_net_dir,
                        )
                        self.assertEqual(res["kind"], "watchdog")

                self.assertEqual(res["status"], wmp.STATUS_LIVE)
                self.assertEqual(res["reason"], wmp.REASON_WATCHDOG_CLEAN)
                self.assertFalse(res["restored"])
                self.assertFalse(res["recovery_attempted"])
                self.assertEqual(res["current_con_mode"], 0)
                self.assertEqual(self._read_con_mode(), "0")
                self.assertFalse(os.path.exists(self.state_file))
                self.assertEqual(writes, [])
                self.assertEqual(ip_calls, [])


class TestRuntimeRootPathResolution(unittest.TestCase):
    """Verify dynamic DECK_LAB_RUNTIME_ROOT resolution in run_capture() and main()."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="wifi_mon_runtime_root_")
        self.runtime_root = os.path.join(self.tmpdir, "runtime_root")
        self.explicit_dir = os.path.join(self.tmpdir, "explicit")
        os.makedirs(self.explicit_dir, exist_ok=True)
        self.con_mode = os.path.join(self.tmpdir, "con_mode")
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        self.usb_state = os.path.join(self.tmpdir, "usb_state")
        self.usb_functions = os.path.join(self.tmpdir, "usb_functions")
        with open(self.usb_state, "w", encoding="utf-8") as fh:
            fh.write("CONFIGURED\n")
        with open(self.usb_functions, "w", encoding="utf-8") as fh:
            fh.write("adb\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_run_capture_resolves_default_paths_from_runtime_root(self) -> None:
        env = {runtime.ENV_RUNTIME_ROOT: self.runtime_root}
        expected_lock = str(prima_con_mode.default_con_mode_lockfile(env=env))
        expected_state = str(
            runtime.lab_runtime_path(wmp.MODULE_NAME, "con_mode_state.json", env=env)
        )
        expected_jsonl = str(
            runtime.lab_runtime_path(wmp.MODULE_NAME, "radiotap_capture.jsonl", env=env)
        )

        captured_state_paths: list[str] = []
        real_controller = wmp.ConModeController

        class _SpyController(real_controller):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                captured_state_paths.append(self.state_path)

        with mock.patch.object(wmp, "ConModeController", _SpyController):
            summary = wmp.run_capture(allow_monitor_mode=False, env=env)

        self.assertEqual(summary["status"], wmp.STATUS_STANDBY)
        self.assertEqual(summary["reason"], wmp.REASON_OPT_IN_REQUIRED)
        self.assertTrue(os.path.exists(expected_lock))
        self.assertEqual(captured_state_paths, [expected_state])
        self.assertTrue(os.path.exists(expected_jsonl))
        with open(expected_jsonl, "r", encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["reason"], wmp.REASON_OPT_IN_REQUIRED)

    def test_run_capture_watchdog_uses_runtime_root_state_and_disables_jsonl(self) -> None:
        env = {runtime.ENV_RUNTIME_ROOT: self.runtime_root}
        expected_state = str(
            runtime.lab_runtime_path(wmp.MODULE_NAME, "con_mode_state.json", env=env)
        )
        expected_jsonl = str(
            runtime.lab_runtime_path(wmp.MODULE_NAME, "radiotap_capture.jsonl", env=env)
        )

        for disabled_jsonl in (None, ""):
            with self.subTest(jsonl_path=disabled_jsonl):
                runtime.write_json_atomic(
                    expected_state,
                    {
                        "active": True,
                        "pid": 999999,
                        "con_mode_path": self.con_mode,
                        "original_con_mode": 0,
                        "target_con_mode": 4,
                        "ts": time.time() - 60.0,
                    },
                )
                self.assertTrue(os.path.exists(expected_state))

                summary = wmp.run_capture(
                    watchdog_only=True,
                    con_mode_path=self.con_mode,
                    jsonl_path=disabled_jsonl,
                    env=env,
                    usb_state_path=self.usb_state,
                    usb_functions_path=self.usb_functions,
                )

                self.assertEqual(summary["kind"], "watchdog")
                self.assertEqual(summary["status"], wmp.STATUS_LIVE)
                self.assertEqual(summary["reason"], wmp.REASON_WATCHDOG_CLEAN)
                self.assertFalse(os.path.exists(expected_state))
                self.assertFalse(os.path.exists(expected_jsonl))

    def test_run_capture_preserves_explicit_path_overrides_with_runtime_root(self) -> None:
        env = {runtime.ENV_RUNTIME_ROOT: self.runtime_root}
        explicit_lock = os.path.join(self.explicit_dir, "custom.lock")
        explicit_state = os.path.join(self.explicit_dir, "custom_state.json")
        explicit_jsonl = os.path.join(self.explicit_dir, "custom.jsonl")

        captured_state_paths: list[str] = []
        real_controller = wmp.ConModeController

        class _SpyController(real_controller):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                captured_state_paths.append(self.state_path)

        with mock.patch.object(wmp, "ConModeController", _SpyController):
            summary = wmp.run_capture(
                allow_monitor_mode=False,
                lockfile=explicit_lock,
                state_file=explicit_state,
                jsonl_path=explicit_jsonl,
                env=env,
            )

        self.assertEqual(summary["status"], wmp.STATUS_STANDBY)
        self.assertTrue(os.path.exists(explicit_lock))
        self.assertTrue(os.path.exists(explicit_jsonl))
        self.assertEqual(captured_state_paths, [explicit_state])
        self.assertFalse(os.path.exists(self.runtime_root))

    def test_run_capture_unset_or_whitespace_runtime_root_falls_back_to_defaults(self) -> None:
        expected_lock = "/data/local/lab/prima_con_mode.lock"
        expected_state = "/data/local/lab/wifi_monitor_probe/con_mode_state.json"
        expected_jsonl = "/data/local/lab/wifi_monitor_probe/radiotap_capture.jsonl"

        for env_case in ({}, {runtime.ENV_RUNTIME_ROOT: "   \t  "}):
            with self.subTest(env=env_case):
                seen_lock: list[str] = []
                seen_jsonl: list[str] = []
                seen_state: list[str] = []

                class _FakeLock:
                    def __init__(self, path: str) -> None:
                        seen_lock.append(path)

                    def try_acquire(self) -> runtime.LockResult:
                        return runtime.LockResult(
                            acquired=True,
                            status=wmp.STATUS_LIVE,
                            reason="LOCK_ACQUIRED",
                            lock_path=seen_lock[-1],
                            owner_pid=os.getpid(),
                        )

                    def release(self) -> None:
                        pass

                class _FakeWriter:
                    def __init__(self, path: str, **_kwargs) -> None:
                        seen_jsonl.append(path)

                    def append(self, _record) -> None:
                        pass

                class _FakeController:
                    def __init__(self, *args, state_path: str, **kwargs) -> None:
                        seen_state.append(state_path)

                with (
                    mock.patch.object(wmp, "LabInstanceLock", _FakeLock),
                    mock.patch.object(wmp, "RotatingJsonlWriter", _FakeWriter),
                    mock.patch.object(wmp, "ConModeController", _FakeController),
                ):
                    summary = wmp.run_capture(allow_monitor_mode=False, env=env_case)

                self.assertEqual(summary["status"], wmp.STATUS_STANDBY)
                self.assertEqual(seen_lock, [expected_lock])
                self.assertEqual(seen_state, [expected_state])
                self.assertEqual(seen_jsonl, [expected_jsonl])

    def test_build_arg_parser_defers_runtime_path_defaults_to_none(self) -> None:
        args = wmp.build_arg_parser().parse_args([])
        self.assertIsNone(args.jsonl)
        self.assertIsNone(args.lockfile)
        self.assertIsNone(args.state_file)

    def test_main_resolves_omitted_flags_from_os_environ_runtime_root(self) -> None:
        env = {runtime.ENV_RUNTIME_ROOT: self.runtime_root}
        expected_lock = str(prima_con_mode.default_con_mode_lockfile(env=env))
        expected_state = str(
            runtime.lab_runtime_path(wmp.MODULE_NAME, "con_mode_state.json", env=env)
        )
        expected_jsonl = str(
            runtime.lab_runtime_path(wmp.MODULE_NAME, "radiotap_capture.jsonl", env=env)
        )

        # 1. Default opt-in-standby run writes JSONL and lockfile under runtime_root
        stdout_buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("sys.stdout", stdout_buf),
        ):
            rc = wmp.main(["--json"])

        self.assertEqual(rc, 0)
        out = json.loads(stdout_buf.getvalue())
        self.assertEqual(out["status"], wmp.STATUS_STANDBY)
        self.assertEqual(out["reason"], wmp.REASON_OPT_IN_REQUIRED)
        self.assertTrue(os.path.exists(expected_lock))
        self.assertTrue(os.path.exists(expected_jsonl))

        # 2. Watchdog run reads/clears state file under runtime_root and appends JSONL
        runtime.write_json_atomic(
            expected_state,
            {
                "active": True,
                "pid": 999999,
                "con_mode_path": self.con_mode,
                "original_con_mode": 0,
                "target_con_mode": 4,
                "ts": time.time() - 60.0,
            },
        )
        stdout_wd = io.StringIO()
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("sys.stdout", stdout_wd),
        ):
            rc_wd = wmp.main(
                [
                    "--watchdog-restore",
                    "--con-mode-path",
                    self.con_mode,
                    "--usb-state-path",
                    self.usb_state,
                    "--usb-functions-path",
                    self.usb_functions,
                    "--json",
                ]
            )

        self.assertEqual(rc_wd, 0)
        wd_out = json.loads(stdout_wd.getvalue())
        self.assertEqual(wd_out["kind"], "watchdog")
        self.assertEqual(wd_out["status"], wmp.STATUS_LIVE)
        self.assertEqual(wd_out["reason"], wmp.REASON_WATCHDOG_CLEAN)
        self.assertFalse(os.path.exists(expected_state))
        with open(expected_jsonl, "r", encoding="utf-8") as fh:
            records = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[-1]["kind"], "watchdog")

    def test_main_explicit_empty_jsonl_and_explicit_overrides(self) -> None:
        env = {runtime.ENV_RUNTIME_ROOT: self.runtime_root}
        default_jsonl = str(
            runtime.lab_runtime_path(wmp.MODULE_NAME, "radiotap_capture.jsonl", env=env)
        )

        # Explicit --jsonl "" disables JSONL writing even when DECK_LAB_RUNTIME_ROOT is set
        stdout_empty = io.StringIO()
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("sys.stdout", stdout_empty),
        ):
            rc_empty = wmp.main(["--jsonl", "", "--json"])
        self.assertEqual(rc_empty, 0)
        self.assertFalse(os.path.exists(default_jsonl))

        # Explicit CLI path overrides take precedence over DECK_LAB_RUNTIME_ROOT
        explicit_lock = os.path.join(self.explicit_dir, "cli.lock")
        explicit_state = os.path.join(self.explicit_dir, "cli_state.json")
        explicit_jsonl = os.path.join(self.explicit_dir, "cli.jsonl")
        runtime.write_json_atomic(
            explicit_state,
            {
                "active": True,
                "pid": 999999,
                "con_mode_path": self.con_mode,
                "original_con_mode": 0,
                "target_con_mode": 4,
                "ts": time.time() - 60.0,
            },
        )
        stdout_override = io.StringIO()
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("sys.stdout", stdout_override),
        ):
            rc_override = wmp.main(
                [
                    "--watchdog-restore",
                    "--con-mode-path",
                    self.con_mode,
                    "--usb-state-path",
                    self.usb_state,
                    "--usb-functions-path",
                    self.usb_functions,
                    "--lockfile",
                    explicit_lock,
                    "--state-file",
                    explicit_state,
                    "--jsonl",
                    explicit_jsonl,
                    "--json",
                ]
            )
        self.assertEqual(rc_override, 0)
        self.assertTrue(os.path.exists(explicit_lock))
        self.assertTrue(os.path.exists(explicit_jsonl))
        self.assertFalse(os.path.exists(explicit_state))
        self.assertFalse(os.path.exists(default_jsonl))


class TestEarlyReturnJsonlWriteErrors(unittest.TestCase):
    """Regression tests for non-fatal JSONL write handling on run_capture() early returns."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="wmp_early_jsonl_")
        self.con_mode = os.path.join(self.tmpdir, "con_mode")
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        self.lockfile = os.path.join(self.tmpdir, "prima_con_mode.lock")
        self.state_file = os.path.join(self.tmpdir, "con_mode_state.json")
        self.jsonl_file = os.path.join(self.tmpdir, "capture.jsonl")
        self.jsonl_target = os.path.join(self.tmpdir, "real_target.jsonl")
        with open(self.jsonl_target, "w", encoding="utf-8") as fh:
            fh.write("")
        self.jsonl_symlink = os.path.join(self.tmpdir, "symlink_capture.jsonl")
        os.symlink(self.jsonl_target, self.jsonl_symlink)
        self.usb_state = os.path.join(self.tmpdir, "usb_state")
        self.usb_functions = os.path.join(self.tmpdir, "usb_functions")
        with open(self.usb_state, "w", encoding="utf-8") as fh:
            fh.write("CONFIGURED\n")
        with open(self.usb_functions, "w", encoding="utf-8") as fh:
            fh.write("adb\n")
        self.sys_net_dir = os.path.join(self.tmpdir, "sys_class_net")
        os.makedirs(os.path.join(self.sys_net_dir, "wlan0"), exist_ok=True)
        with open(os.path.join(self.sys_net_dir, "wlan0", "type"), "w", encoding="utf-8") as fh:
            fh.write("1\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _read_con_mode(self) -> str:
        with open(self.con_mode, "r", encoding="utf-8") as fh:
            return fh.read().strip()

    def _ok_runner(self, cmd: list[str], timeout_s: float = 5.0) -> wmp.CommandResult:
        if list(cmd)[:3] == ["ip", "link", "set"]:
            return wmp.CommandResult(returncode=0)
        return wmp.CommandResult(returncode=1)

    def _run_early_return_branch(
        self,
        branch: str,
        jsonl_path: str | None,
    ) -> dict:
        # Reset con_mode and state_file before each subtest invocation
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        if os.path.exists(self.state_file):
            os.unlink(self.state_file)

        if branch == "watchdog_only":
            return wmp.run_capture(
                watchdog_only=True,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=jsonl_path,
                env={},
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                command_runner=self._ok_runner,
                sys_net_dir=self.sys_net_dir,
            )

        if branch == "not_allow_monitor_mode":
            return wmp.run_capture(
                allow_monitor_mode=False,
                duration_s=0.05,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=jsonl_path,
                env={},
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                command_runner=self._ok_runner,
                sys_net_dir=self.sys_net_dir,
            )

        if branch == "unsafe_transport":
            return wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.05,
                con_mode_path=self.con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=jsonl_path,
                env={"SSH_CONNECTION": "192.168.1.50 51234 192.168.1.2 22"},
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                command_runner=self._ok_runner,
                sys_net_dir=self.sys_net_dir,
            )

        if branch == "watchdog_restore_failed":
            with open(self.con_mode, "w", encoding="utf-8") as fh:
                fh.write("4\n")
            runtime.write_json_atomic(
                self.state_file,
                {
                    "active": True,
                    "pid": 999999,
                    "con_mode_path": self.con_mode,
                    "original_con_mode": 0,
                    "target_con_mode": 4,
                    "ts": time.time() - 60.0,
                },
            )
            with mock.patch.object(wmp, "_write_con_mode_value", return_value="write_denied"):
                return wmp.run_capture(
                    allow_monitor_mode=True,
                    duration_s=0.05,
                    con_mode_path=self.con_mode,
                    lockfile=self.lockfile,
                    state_file=self.state_file,
                    jsonl_path=jsonl_path,
                    env={},
                    usb_state_path=self.usb_state,
                    usb_functions_path=self.usb_functions,
                    command_runner=self._ok_runner,
                    sys_net_dir=self.sys_net_dir,
                )

        if branch == "con_mode_unavailable":
            missing_con_mode = os.path.join(self.tmpdir, "missing_con_mode")
            return wmp.run_capture(
                allow_monitor_mode=True,
                duration_s=0.05,
                con_mode_path=missing_con_mode,
                lockfile=self.lockfile,
                state_file=self.state_file,
                jsonl_path=jsonl_path,
                env={},
                usb_state_path=self.usb_state,
                usb_functions_path=self.usb_functions,
                command_runner=self._ok_runner,
                sys_net_dir=self.sys_net_dir,
            )

        raise AssertionError(f"Unknown branch: {branch}")

    def test_all_five_early_returns_record_jsonl_write_error_without_raising(self) -> None:
        branch_expectations = [
            ("watchdog_only", wmp.STATUS_LIVE, wmp.REASON_WATCHDOG_CLEAN),
            ("not_allow_monitor_mode", wmp.STATUS_STANDBY, wmp.REASON_OPT_IN_REQUIRED),
            ("unsafe_transport", wmp.STATUS_STANDBY, wmp.REASON_WIFI_TRANSPORT_REFUSED),
            ("watchdog_restore_failed", wmp.STATUS_STANDBY, wmp.REASON_CON_MODE_UNAVAILABLE),
            ("con_mode_unavailable", wmp.STATUS_STANDBY, wmp.REASON_CON_MODE_UNAVAILABLE),
        ]
        fault_cases = [
            ("symlink", self.jsonl_symlink, None, f"OSError:{errno.ELOOP}"),
            ("dev_null", "/dev/null", None, f"OSError:{errno.EINVAL}"),
            (
                "enospc",
                self.jsonl_file,
                OSError(errno.ENOSPC, "No space left on device"),
                f"OSError:{errno.ENOSPC}",
            ),
            (
                "erofs",
                self.jsonl_file,
                OSError(errno.EROFS, "Read-only file system"),
                f"OSError:{errno.EROFS}",
            ),
        ]

        for branch, expected_status, expected_reason in branch_expectations:
            for fault_name, jsonl_path, mock_exc, expected_err in fault_cases:
                with self.subTest(branch=branch, fault=fault_name):
                    if mock_exc is not None:
                        with mock.patch.object(
                            wmp.RotatingJsonlWriter,
                            "append",
                            side_effect=mock_exc,
                        ):
                            summary = self._run_early_return_branch(branch, jsonl_path)
                    else:
                        summary = self._run_early_return_branch(branch, jsonl_path)

                    self.assertEqual(summary["status"], expected_status)
                    self.assertEqual(summary["reason"], expected_reason)
                    self.assertEqual(summary.get("jsonl_write_error"), expected_err)

    def test_early_returns_without_jsonl_path_omit_jsonl_write_error(self) -> None:
        for empty_path in (None, ""):
            for branch in (
                "watchdog_only",
                "not_allow_monitor_mode",
                "unsafe_transport",
                "watchdog_restore_failed",
                "con_mode_unavailable",
            ):
                with self.subTest(branch=branch, jsonl_path=empty_path):
                    summary = self._run_early_return_branch(branch, empty_path)
                    self.assertNotIn("jsonl_write_error", summary)

    def test_main_watchdog_restore_json_with_symlink_jsonl_restores_and_exits_zero(self) -> None:
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        runtime.write_json_atomic(
            self.state_file,
            {
                "active": True,
                "pid": 999999,
                "con_mode_path": self.con_mode,
                "original_con_mode": 0,
                "target_con_mode": 4,
                "ts": time.time() - 60.0,
            },
        )
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        argv = [
            "--watchdog-restore",
            "--json",
            "--con-mode-path",
            self.con_mode,
            "--lockfile",
            self.lockfile,
            "--state-file",
            self.state_file,
            "--jsonl",
            self.jsonl_symlink,
        ]
        with (
            mock.patch.object(wmp, "DEFAULT_SYS_NET_DIR", self.sys_net_dir),
            mock.patch.object(wmp, "default_command_runner", self._ok_runner),
            mock.patch.object(wmp, "bring_interface_up", return_value=(True, None)),
            mock.patch("sys.stdout", stdout_buf),
            mock.patch("sys.stderr", stderr_buf),
        ):
            rc = wmp.main(argv)

        self.assertEqual(rc, 0)
        self.assertEqual(stderr_buf.getvalue(), "")
        self.assertEqual(self._read_con_mode(), "0")
        self.assertFalse(os.path.exists(self.state_file))
        emitted = json.loads(stdout_buf.getvalue())
        self.assertEqual(emitted["kind"], "watchdog")
        self.assertEqual(emitted["status"], wmp.STATUS_LIVE)
        self.assertTrue(emitted["restored"])
        self.assertEqual(emitted["jsonl_write_error"], f"OSError:{errno.ELOOP}")

    def test_main_watchdog_restore_failure_with_symlink_jsonl_still_exits_one(self) -> None:
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("4\n")
        runtime.write_json_atomic(
            self.state_file,
            {
                "active": True,
                "pid": 999999,
                "con_mode_path": self.con_mode,
                "original_con_mode": 0,
                "target_con_mode": 4,
                "ts": time.time() - 60.0,
            },
        )
        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        argv = [
            "--watchdog-restore",
            "--json",
            "--con-mode-path",
            self.con_mode,
            "--lockfile",
            self.lockfile,
            "--state-file",
            self.state_file,
            "--jsonl",
            self.jsonl_symlink,
        ]
        with (
            mock.patch.object(wmp, "_write_con_mode_value", return_value="write_denied"),
            mock.patch("sys.stdout", stdout_buf),
            mock.patch("sys.stderr", stderr_buf),
        ):
            rc = wmp.main(argv)

        self.assertEqual(rc, 1)
        self.assertEqual(stderr_buf.getvalue(), "")
        emitted = json.loads(stdout_buf.getvalue())
        self.assertEqual(emitted["kind"], "watchdog")
        self.assertEqual(emitted["status"], wmp.STATUS_STANDBY)
        self.assertEqual(emitted["jsonl_write_error"], f"OSError:{errno.ELOOP}")


class TestInterfaceValidation(unittest.TestCase):
    VALID_INTERFACES = ("wlan0", "wlan0.1", "p2p-dev-wlan0", "mon_0", "a" * 15)
    INVALID_INTERFACES: tuple[object, ...] = (
        "",
        " ",
        "bad iface",
        ".",
        "..",
        "../evil",
        "/tmp/evil",
        "a/b",
        "a\\b",
        "wlan0\x00x",
        "wlan0\n",
        "wlan0\x1b",
        "-V",
        "a" * 16,
        "é" * 8,
        None,
    )

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="wmp_iface_val_")
        self.con_mode = os.path.join(self.tmpdir, "con_mode")
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        self.usb_state = os.path.join(self.tmpdir, "usb_state")
        with open(self.usb_state, "w", encoding="utf-8") as fh:
            fh.write("CONFIGURED\n")
        self.usb_functions = os.path.join(self.tmpdir, "usb_functions")
        with open(self.usb_functions, "w", encoding="utf-8") as fh:
            fh.write("mtp,adb\n")
        self.lockfile = os.path.join(self.tmpdir, "prima_con_mode.lock")
        self.state_file = os.path.join(self.tmpdir, "con_mode_state.json")
        self.jsonl_file = os.path.join(self.tmpdir, "capture.jsonl")
        self.sys_net_dir = os.path.join(self.tmpdir, "sys_net")
        os.makedirs(self.sys_net_dir, exist_ok=True)
        # External type file that ../evil would reach if path traversal were allowed
        self.evil_dir = os.path.join(self.tmpdir, "evil")
        os.makedirs(self.evil_dir, exist_ok=True)
        with open(os.path.join(self.evil_dir, "type"), "w", encoding="utf-8") as fh:
            fh.write("803\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_run_capture_controller_and_raw_source_reject_invalid_interfaces(self) -> None:
        for bad_iface in self.INVALID_INTERFACES:
            with self.subTest(entry="run_capture", iface=bad_iface):
                with (
                    mock.patch.object(wmp, "_write_con_mode_value") as mock_write,
                    mock.patch.object(wmp, "read_text_no_symlink") as mock_read,
                ):
                    with self.assertRaises(ValueError):
                        wmp.run_capture(
                            allow_monitor_mode=True,
                            duration_s=1.0,
                            iface=bad_iface,  # type: ignore[arg-type]
                            con_mode_path=self.con_mode,
                            lockfile=self.lockfile,
                            state_file=self.state_file,
                            jsonl_path=self.jsonl_file,
                            env={},
                            usb_state_path=self.usb_state,
                            usb_functions_path=self.usb_functions,
                            sys_net_dir=self.sys_net_dir,
                        )
                mock_write.assert_not_called()
                mock_read.assert_not_called()
                with open(self.con_mode, "r", encoding="utf-8") as fh:
                    self.assertEqual(fh.read().strip(), "0")
                self.assertFalse(os.path.exists(self.state_file))
                self.assertFalse(os.path.exists(self.lockfile))

            with self.subTest(entry="ConModeController", iface=bad_iface):
                with self.assertRaises(ValueError):
                    wmp.ConModeController(
                        con_mode_path=self.con_mode,
                        state_path=self.state_file,
                        iface=bad_iface,  # type: ignore[arg-type]
                        sys_net_dir=self.sys_net_dir,
                    )

            with self.subTest(entry="RawPacketSource", iface=bad_iface):
                with self.assertRaises(ValueError):
                    wmp.RawPacketSource(
                        iface=bad_iface,  # type: ignore[arg-type]
                        sys_net_dir=self.sys_net_dir,
                    )

    def test_post_init_mutated_iface_never_escapes_sys_net_dir(self) -> None:
        ctrl = wmp.ConModeController(
            con_mode_path=self.con_mode,
            state_path=self.state_file,
            iface="wlan0",
            sys_net_dir=self.sys_net_dir,
        )
        ctrl.iface = "../evil"
        with mock.patch.object(wmp, "read_text_no_symlink") as mock_read:
            ok, _, detail = ctrl.check_available()
            self.assertFalse(ok)
            self.assertTrue(detail.startswith("invalid_interface:"), detail)
            settled, settle_err = ctrl._wait_for_sta_iface(
                deadline=time.monotonic() + 0.1,
                poll_s=0.01,
            )
            self.assertFalse(settled)
            self.assertTrue((settle_err or "").startswith("invalid_interface:"), settle_err)
        mock_read.assert_not_called()

        src = wmp.RawPacketSource(iface="wlan0", sys_net_dir=self.sys_net_dir)
        src.iface = "../evil"
        with mock.patch.object(wmp, "read_text_no_symlink") as mock_read:
            with self.assertRaises(OSError) as ctx:
                src._wait_for_radiotap_iface()
            self.assertEqual(ctx.exception.errno, errno.EINVAL)
        mock_read.assert_not_called()

    def test_build_arg_parser_and_main_validate_iface(self) -> None:
        parser = wmp.build_arg_parser()

        for bad_iface in (
            "",
            "bad iface",
            ".",
            "..",
            "../evil",
            "/tmp/evil",
            "a/b",
            "a\\b",
            "wlan0\x00x",
            "wlan0\n",
            "-V",
            "a" * 16,
        ):
            with self.subTest(bad_iface=bad_iface):
                stderr_buf = io.StringIO()
                with mock.patch("sys.stderr", stderr_buf):
                    with self.assertRaises(SystemExit) as ctx:
                        parser.parse_args([f"--iface={bad_iface}"])
                self.assertEqual(ctx.exception.code, 2)

        for valid_iface in self.VALID_INTERFACES:
            with self.subTest(valid_iface=valid_iface):
                parsed = parser.parse_args(["--iface", valid_iface])
                self.assertEqual(parsed.iface, valid_iface)


class TestWifiMonitorProbeNumericValidation(unittest.TestCase):
    """Strict numeric validation via shared deck.lab.validation helpers."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.mkdtemp(prefix="wmp_numval_")
        self.con_mode = os.path.join(self.tmpdir, "con_mode")
        with open(self.con_mode, "w", encoding="utf-8") as fh:
            fh.write("0\n")
        self.lockfile = os.path.join(self.tmpdir, "probe.lock")
        self.state_file = os.path.join(self.tmpdir, "con_mode_state.json")
        self.jsonl_file = os.path.join(self.tmpdir, "capture.jsonl")
        self.sys_net_dir = os.path.join(self.tmpdir, "sys_class_net")
        os.makedirs(os.path.join(self.sys_net_dir, "wlan0"), exist_ok=True)
        with open(os.path.join(self.sys_net_dir, "wlan0", "type"), "w", encoding="utf-8") as fh:
            fh.write("1\n")
        self.usb_state = os.path.join(self.tmpdir, "usb_state")
        with open(self.usb_state, "w", encoding="utf-8") as fh:
            fh.write("CONFIGURED\n")
        self.usb_functions = os.path.join(self.tmpdir, "usb_functions")
        with open(self.usb_functions, "w", encoding="utf-8") as fh:
            fh.write("adb\n")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _ok_runner(self, cmd, timeout_s: float = 5.0) -> wmp.CommandResult:
        if list(cmd)[:3] == ["ip", "link", "set"]:
            return wmp.CommandResult(returncode=0)
        return wmp.CommandResult(returncode=1, stderr="unavailable")

    def _base_capture_kwargs(self, source: _FakePacketSource) -> dict:
        return {
            "allow_monitor_mode": True,
            "duration_s": 0.05,
            "mode": "binned",
            "bin_ms": 100,
            "con_mode_path": self.con_mode,
            "lockfile": self.lockfile,
            "state_file": self.state_file,
            "jsonl_path": self.jsonl_file,
            "packet_source": source,
            "poll_timeout_s": 0.01,
            "env": {},
            "usb_state_path": self.usb_state,
            "usb_functions_path": self.usb_functions,
            "command_runner": self._ok_runner,
            "sys_net_dir": self.sys_net_dir,
            "sta_settle_timeout_s": 0.1,
            "sta_settle_poll_s": 0.005,
        }

    def _assert_untouched(self, source: _FakePacketSource) -> None:
        with open(self.con_mode, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read().strip(), "0")
        self.assertFalse(os.path.exists(self.lockfile))
        self.assertFalse(source.opened)
        self.assertFalse(source.closed)

    def test_rssi_bin_aggregator_rejects_fractional_bool_and_non_positive(self) -> None:
        for bad_bin_ms in (0.5, 1.5, 100.0, True, False, 0, -1, -100, "abc", None):
            with self.subTest(bin_ms=bad_bin_ms):
                with self.assertRaisesRegex(ValueError, "bin_ms"):
                    wmp.RssiBinAggregator(bin_ms=bad_bin_ms)  # type: ignore[arg-type]

        agg = wmp.RssiBinAggregator(bin_ms=1)
        self.assertEqual(agg.bin_ms, 1)
        self.assertEqual(agg._bin_us, 1000)

    def test_run_capture_rejects_fractional_and_bool_bin_ms_upfront(self) -> None:
        for bad_bin_ms in (0.5, 0.01, 1.5, True, False):
            with self.subTest(bin_ms=bad_bin_ms):
                source = _FakePacketSource([])
                kwargs = self._base_capture_kwargs(source)
                kwargs["bin_ms"] = bad_bin_ms
                with self.assertRaisesRegex(ValueError, "bin_ms"):
                    wmp.run_capture(**kwargs)
                self._assert_untouched(source)

    def test_run_capture_rejects_bool_duration_s_upfront(self) -> None:
        for bad_duration in (True, False):
            with self.subTest(duration_s=bad_duration):
                source = _FakePacketSource([])
                kwargs = self._base_capture_kwargs(source)
                kwargs["duration_s"] = bad_duration
                with self.assertRaisesRegex(ValueError, "duration_s"):
                    wmp.run_capture(**kwargs)
                self._assert_untouched(source)

    def test_run_capture_rejects_invalid_poll_timeout_s_upfront(self) -> None:
        for bad_poll in (0.0, -0.01, -1.0, float("nan"), float("inf"), float("-inf"), True, False):
            with self.subTest(poll_timeout_s=bad_poll):
                source = _FakePacketSource([])
                kwargs = self._base_capture_kwargs(source)
                kwargs["poll_timeout_s"] = bad_poll
                with self.assertRaisesRegex(ValueError, "poll_timeout_s"):
                    wmp.run_capture(**kwargs)
                self._assert_untouched(source)

    def test_run_capture_validates_settle_timings_and_jsonl_limits_upfront(self) -> None:
        for bad_timeout in (-0.1, float("nan"), float("inf"), float("-inf"), True, False):
            with self.subTest(sta_settle_timeout_s=bad_timeout):
                source = _FakePacketSource([])
                kwargs = self._base_capture_kwargs(source)
                kwargs["sta_settle_timeout_s"] = bad_timeout
                with self.assertRaisesRegex(ValueError, "sta_settle_timeout_s"):
                    wmp.run_capture(**kwargs)
                self._assert_untouched(source)

        for bad_poll in (0.0, -0.01, float("nan"), float("inf"), float("-inf"), True, False):
            with self.subTest(sta_settle_poll_s=bad_poll):
                source = _FakePacketSource([])
                kwargs = self._base_capture_kwargs(source)
                kwargs["sta_settle_poll_s"] = bad_poll
                with self.assertRaisesRegex(ValueError, "sta_settle_poll_s"):
                    wmp.run_capture(**kwargs)
                self._assert_untouched(source)

        for bad_max_bytes in (0, -1, 1.5, True, False):
            with self.subTest(jsonl_max_bytes=bad_max_bytes):
                source = _FakePacketSource([])
                kwargs = self._base_capture_kwargs(source)
                kwargs["jsonl_max_bytes"] = bad_max_bytes
                with self.assertRaisesRegex(ValueError, "jsonl_max_bytes"):
                    wmp.run_capture(**kwargs)
                self._assert_untouched(source)

        for bad_backups in (-1, 1.5, True, False):
            with self.subTest(jsonl_backups=bad_backups):
                source = _FakePacketSource([])
                kwargs = self._base_capture_kwargs(source)
                kwargs["jsonl_backups"] = bad_backups
                with self.assertRaisesRegex(ValueError, "jsonl_backups"):
                    wmp.run_capture(**kwargs)
                self._assert_untouched(source)

        # Boundary: sta_settle_timeout_s=0.0 and jsonl_backups=0 are allowed.
        source = _FakePacketSource([])
        kwargs = self._base_capture_kwargs(source)
        kwargs["watchdog_only"] = True
        kwargs["sta_settle_timeout_s"] = 0.0
        kwargs["jsonl_backups"] = 0
        res = wmp.run_capture(**kwargs)
        self.assertEqual(res["kind"], "watchdog")
        self.assertEqual(res["status"], wmp.STATUS_LIVE)

    def test_con_mode_controller_validates_settle_timings(self) -> None:
        for bad_timeout in (-0.1, float("nan"), float("inf"), float("-inf"), True, False):
            with self.subTest(sta_settle_timeout_s=bad_timeout):
                with self.assertRaisesRegex(ValueError, "sta_settle_timeout_s"):
                    wmp.ConModeController(
                        con_mode_path=self.con_mode,
                        state_path=self.state_file,
                        sys_net_dir=self.sys_net_dir,
                        sta_settle_timeout_s=bad_timeout,  # type: ignore[arg-type]
                    )

        for bad_poll in (0.0, -0.01, float("nan"), float("inf"), float("-inf"), True, False):
            with self.subTest(sta_settle_poll_s=bad_poll):
                with self.assertRaisesRegex(ValueError, "sta_settle_poll_s"):
                    wmp.ConModeController(
                        con_mode_path=self.con_mode,
                        state_path=self.state_file,
                        sys_net_dir=self.sys_net_dir,
                        sta_settle_poll_s=bad_poll,  # type: ignore[arg-type]
                    )

        ctrl = wmp.ConModeController(
            con_mode_path=self.con_mode,
            state_path=self.state_file,
            sys_net_dir=self.sys_net_dir,
            sta_settle_timeout_s=0.0,
            sta_settle_poll_s=0.01,
        )
        self.assertEqual(ctrl.sta_settle_timeout_s, 0.0)
        self.assertEqual(ctrl.sta_settle_poll_s, 0.01)

    def test_raw_packet_source_validates_init_params_and_recv_timeout(self) -> None:
        for bad_bufsize in (0, -1, 1.5, True, False):
            with self.subTest(bufsize=bad_bufsize):
                with self.assertRaisesRegex(ValueError, "bufsize"):
                    wmp.RawPacketSource(
                        iface="wlan0",
                        bufsize=bad_bufsize,  # type: ignore[arg-type]
                        sys_net_dir=self.sys_net_dir,
                    )

        for bad_timeout in (-0.1, float("nan"), float("inf"), float("-inf"), True, False):
            with self.subTest(settle_timeout_s=bad_timeout):
                with self.assertRaisesRegex(ValueError, "settle_timeout_s"):
                    wmp.RawPacketSource(
                        iface="wlan0",
                        settle_timeout_s=bad_timeout,  # type: ignore[arg-type]
                        sys_net_dir=self.sys_net_dir,
                    )

        for bad_poll in (0.0, -0.01, float("nan"), float("inf"), float("-inf"), True, False):
            with self.subTest(settle_poll_s=bad_poll):
                with self.assertRaisesRegex(ValueError, "settle_poll_s"):
                    wmp.RawPacketSource(
                        iface="wlan0",
                        settle_poll_s=bad_poll,  # type: ignore[arg-type]
                        sys_net_dir=self.sys_net_dir,
                    )

        src = wmp.RawPacketSource(
            iface="wlan0",
            bufsize=4096,
            settle_timeout_s=0.0,
            settle_poll_s=0.01,
            sys_net_dir=self.sys_net_dir,
        )
        self.assertEqual(src.bufsize, 4096)
        self.assertEqual(src.settle_timeout_s, 0.0)
        self.assertEqual(src.settle_poll_s, 0.01)

        # recv() rejects negative, non-finite, and boolean timeouts before select.select.
        src._sock = mock.MagicMock()
        with mock.patch.object(wmp.select, "select", return_value=([], [], [])) as mock_select:
            for bad_recv_timeout in (-0.1, float("nan"), float("inf"), float("-inf"), True, False):
                with self.subTest(recv_timeout_s=bad_recv_timeout):
                    with self.assertRaisesRegex(ValueError, "timeout_s"):
                        src.recv(timeout_s=bad_recv_timeout)  # type: ignore[arg-type]
            mock_select.assert_not_called()

            # Zero timeout is valid for non-blocking poll.
            self.assertIsNone(src.recv(timeout_s=0.0))
            mock_select.assert_called_once_with([src._sock], [], [], 0.0)

    def test_build_arg_parser_validates_jsonl_limits(self) -> None:
        parser = wmp.build_arg_parser()
        for bad_argv in (
            ["--jsonl-max-bytes", "0"],
            ["--jsonl-max-bytes", "-10"],
            ["--jsonl-max-bytes", "1.5"],
            ["--jsonl-backups", "-1"],
            ["--jsonl-backups", "1.5"],
        ):
            with self.subTest(argv=bad_argv):
                stderr_buf = io.StringIO()
                with mock.patch("sys.stderr", stderr_buf):
                    with self.assertRaises(SystemExit) as ctx:
                        parser.parse_args(bad_argv)
                self.assertEqual(ctx.exception.code, 2)

        parsed = parser.parse_args(["--jsonl-max-bytes", "1024", "--jsonl-backups", "0"])
        self.assertEqual(parsed.jsonl_max_bytes, 1024)
        self.assertEqual(parsed.jsonl_backups, 0)


if __name__ == "__main__":
    unittest.main()
