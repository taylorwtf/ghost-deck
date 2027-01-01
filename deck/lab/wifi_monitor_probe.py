#!/usr/bin/env python3
"""Isolated opt-in prima con_mode=4 radiotap capture probe for TB-X704V.

Captures raw IEEE 802.11 radiotap frames while ``prima`` (``qcacld-1.0`` on
kernel ``3.18.140``) is temporarily placed in monitor mode via
``/sys/module/wlan/parameters/con_mode = 4`` and persists per-frame summaries
or 100 ms binned per-BSSID RSSI vectors into
``/data/local/lab/wifi_monitor_probe/`` via ``RotatingJsonlWriter``.

Guardrails:
- STRICTLY OPT-IN: Requires ``--allow-monitor-mode`` and a bounded
  ``--duration-s``. Never auto-started by ``deck_supervisor.py`` or
  ``deck_watchdog.sh``, and never touches ``rf.db`` or ``:8400``.
- ZERO-MOCK: Pure stdlib parsing of real radiotap + 802.11 MAC headers. Never
  fabricates frames, BSSIDs, RSSI, noise, or modulation fields. Missing sysfs,
  insufficient privileges, or lock contention degrade cleanly to ``STANDBY``.
- OFFLINE-FIRST: Python 3 standard library only; zero external dependencies
  and zero network calls.
- SELF-HEALING: Restores ``con_mode`` to its prior value (typically ``0`` STA
  mode) via ``try/finally``, ``SIGINT``/``SIGTERM`` handlers, an ``atexit``
  safety net, and a persisted ``con_mode_state.json`` crash-recovery watchdog.
"""

from __future__ import annotations

import argparse
import atexit
import dataclasses
import errno
import fcntl
import json
import math
import numbers
import os
import select
import signal
import socket
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

try:
    from deck.lab.prima_con_mode import (
        CON_MODE_MONITOR,
        CON_MODE_STA,
        CommandResult,
        CommandRunner,
        DEFAULT_CON_MODE_LOCKFILE,
        DEFAULT_CON_MODE_PATH,
        DEFAULT_USB_FUNCTIONS_PATH,
        DEFAULT_USB_STATE_PATH,
        DEFAULT_WIFI_INTERFACE,
        ENV_RUNTIME_ROOT,
        REASON_UNSAFE_SYMLINK,
        REASON_USB_ADB_UNVERIFIED,
        REASON_WIFI_TRANSPORT_REFUSED,
        argparse_interface_name,
        bring_interface_up,
        check_transport_safety,
        default_command_runner,
        default_con_mode_lockfile,
        read_con_mode,
        read_text_no_symlink,
        sysfs_iface_type_path,
        validate_interface_name,
        write_con_mode,
    )
    from deck.lab.runtime import (
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_path,
        utc_iso,
        write_json_atomic,
    )
    from deck.lab.validation import (
        argparse_int,
        require_bounded_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from prima_con_mode import (  # type: ignore
        CON_MODE_MONITOR,
        CON_MODE_STA,
        CommandResult,
        CommandRunner,
        DEFAULT_CON_MODE_LOCKFILE,
        DEFAULT_CON_MODE_PATH,
        DEFAULT_USB_FUNCTIONS_PATH,
        DEFAULT_USB_STATE_PATH,
        DEFAULT_WIFI_INTERFACE,
        ENV_RUNTIME_ROOT,
        REASON_UNSAFE_SYMLINK,
        REASON_USB_ADB_UNVERIFIED,
        REASON_WIFI_TRANSPORT_REFUSED,
        argparse_interface_name,
        bring_interface_up,
        check_transport_safety,
        default_command_runner,
        default_con_mode_lockfile,
        read_con_mode,
        read_text_no_symlink,
        sysfs_iface_type_path,
        validate_interface_name,
        write_con_mode,
    )
    from runtime import (  # type: ignore
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_path,
        utc_iso,
        write_json_atomic,
    )
    from validation import (  # type: ignore
        argparse_int,
        require_bounded_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )

MODULE_NAME = "wifi_monitor_probe"
DEFAULT_IFACE = DEFAULT_WIFI_INTERFACE

DEFAULT_DURATION_S = 60.0
MAX_DURATION_S = 600.0
DEFAULT_BIN_MS = 100
DEFAULT_POLL_TIMEOUT_S = 0.1
DEFAULT_JSONL_MAX_BYTES = DEFAULT_MAX_JSONL_BYTES
DEFAULT_JSONL_BACKUPS_COUNT = DEFAULT_JSONL_BACKUPS

# Linux netdev / radiotap constants for monitor bring-up and STA restore
ARPHRD_ETHER = 1
ARPHRD_IEEE80211_RADIOTAP = 803
SIOCGIFFLAGS = 0x8913
SIOCSIFFLAGS = 0x8914
IFF_UP = 0x0001
DEFAULT_MONITOR_SETTLE_TIMEOUT_S = 2.0
DEFAULT_MONITOR_SETTLE_POLL_S = 0.05
DEFAULT_STA_SETTLE_TIMEOUT_S = 2.0
DEFAULT_STA_SETTLE_POLL_S = 0.05
DEFAULT_SYS_NET_DIR = "/sys/class/net"

# Valid Qualcomm prima/qcacld VOS con_mode integer bounds (0=STA .. 8=OCB).
MIN_VALID_CON_MODE = 0
MAX_VALID_CON_MODE = 8

DEFAULT_LOCKFILE = DEFAULT_CON_MODE_LOCKFILE
DEFAULT_STATE_FILE = str(lab_runtime_path(MODULE_NAME, "con_mode_state.json"))
DEFAULT_JSONL_FILE = str(lab_runtime_path(MODULE_NAME, "radiotap_capture.jsonl"))

# Status / reason constants
STATUS_LIVE = "LIVE"
STATUS_STANDBY = "STANDBY"
REASON_OK = "OK"
REASON_OPT_IN_REQUIRED = "MONITOR_MODE_OPT_IN_REQUIRED"
REASON_CON_MODE_UNAVAILABLE = "CON_MODE_UNAVAILABLE"
REASON_RAW_SOCKET_UNAVAILABLE = "RAW_SOCKET_UNAVAILABLE"
REASON_STORAGE_WRITE_FAILED = "STORAGE_WRITE_FAILED"
REASON_WATCHDOG_RESTORED = "WATCHDOG_RESTORED"
REASON_WATCHDOG_CLEAN = "WATCHDOG_CLEAN"
REASON_RESTORE_FAILED = "RESTORE_FAILED"
REASON_NO_FRAMES_CAPTURED = "NO_RADIOTAP_FRAMES_OBSERVED"

# On-device hardware assumptions tracked explicitly for TB-X704V prima 3.18.140
UNVERIFIED_ON_DEVICE_ASSUMPTIONS: Tuple[str, ...] = (
    "Live prima (qcacld-1.0) con_mode=4 transition latency and wlan0 interface "
    "re-up behavior after returning to con_mode=0 require on-device verification.",
    "Exact radiotap present-field bitmask emitted by TB-X704V prima 3.18.140 "
    "(e.g., presence of dBm noise, MCS, and VHT fields) requires on-device capture.",
)

# Radiotap Flags (bit 1) masks: https://www.radiotap.org/fields/Flags.html
RADIOTAP_FLAG_BADFCS = 0x40  # IEEE80211_RADIOTAP_F_BADFCS (failed FCS checksum)

# Radiotap it_present control bits (bits 29..31)
_RADIOTAP_PRESENT_RADIOTAP_NS = 1 << 29
_RADIOTAP_PRESENT_VENDOR_NS = 1 << 30
_RADIOTAP_PRESENT_EXT = 1 << 31

# Physical Wi-Fi RSSI / noise bounds in dBm (reject 0, -128, +127 driver sentinels)
MIN_VALID_RSSI_DBM = -120
MAX_VALID_RSSI_DBM = -1
MIN_VALID_NOISE_DBM = -127
MAX_VALID_NOISE_DBM = -1

# Radiotap standard field table: bit -> (align, size)
# Reference: https://www.radiotap.org/fields/defined and Linux net/wireless/radiotap.c
_RADIOTAP_FIELD_SPECS: Dict[int, Tuple[int, int]] = {
    0: (8, 8),    # TSFT (u64 microseconds)
    1: (1, 1),    # Flags (u8)
    2: (1, 1),    # Rate (u8, units of 500 kbps)
    3: (2, 4),    # Channel (u16 freq MHz, u16 flags)
    4: (2, 2),    # FHSS (u8 hop set, u8 hop pattern)
    5: (1, 1),    # dBm Antenna Signal (s8)
    6: (1, 1),    # dBm Antenna Noise (s8)
    7: (2, 2),    # Lock Quality (u16)
    8: (2, 2),    # TX Attenuation (u16)
    9: (2, 2),    # dB TX Attenuation (u16)
    10: (1, 1),   # dBm TX Power (s8)
    11: (1, 1),   # Antenna (u8)
    12: (1, 1),   # dB Antenna Signal (u8)
    13: (1, 1),   # dB Antenna Noise (u8)
    14: (2, 2),   # RX Flags (u16)
    15: (2, 2),   # TX Flags (u16)
    16: (1, 1),   # RTS Retries (u8)
    17: (1, 1),   # Data Retries (u8)
    # Bit 18 is unassigned/deprecated XChannel; intentionally omitted so parser stops safely.
    19: (1, 3),   # MCS (u8 known, u8 flags, u8 mcs)
    20: (4, 8),   # A-MPDU status (u32 ref, u16 flags, u8 delim_crc, u8 reserved)
    21: (2, 12),  # VHT (u16 known, u8 flags, u8 bw, u8[4] mcs_nss, u8 coding, u8 gid, u16 paid)
    22: (8, 12),  # Timestamp (u64 ts, u16 accuracy, u8 unit_pos, u8 flags)
    23: (2, 12),  # HE (6 x u16)
    24: (2, 12),  # HE-MU (u16 flags1, u16 flags2, 4 x u8, 2 x u16)
}

_FRAME_TYPE_NAMES: Dict[int, str] = {
    0: "mgmt",
    1: "ctrl",
    2: "data",
    3: "ext",
}

_MCS_BW_MAP: Dict[int, str] = {
    0: "20",
    1: "40",
    2: "20L",
    3: "20U",
}

_VHT_BW_MAP: Dict[int, str] = {
    0: "20",
    1: "40",
    4: "80",
    11: "160",
}


def _align_offset(offset: int, align: int) -> int:
    if align <= 1:
        return offset
    rem = offset % align
    return offset if rem == 0 else offset + (align - rem)


def _format_mac(raw: bytes) -> str:
    return ":".join(f"{b:02x}" for b in raw)


def _is_valid_rssi_dbm(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and MIN_VALID_RSSI_DBM <= value <= MAX_VALID_RSSI_DBM
    )


def _is_valid_noise_dbm(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and MIN_VALID_NOISE_DBM <= value <= MAX_VALID_NOISE_DBM
    )


@dataclasses.dataclass(frozen=True)
class RadiotapHeader:
    """Parsed IEEE 802.11 radiotap header fields (None when absent)."""

    header_len: int
    present_mask: int
    tsft_us: Optional[int] = None
    flags: Optional[int] = None
    rate_mbps: Optional[float] = None
    freq_mhz: Optional[int] = None
    channel_flags: Optional[int] = None
    signal_dbm: Optional[int] = None
    noise_dbm: Optional[int] = None
    antenna: Optional[int] = None
    rx_flags: Optional[int] = None
    mcs: Optional[Dict[str, Any]] = None
    vht: Optional[Dict[str, Any]] = None


@dataclasses.dataclass(frozen=True)
class Dot11Header:
    """Parsed IEEE 802.11 MAC header fields."""

    frame_type: int
    frame_type_name: str
    frame_subtype: int
    to_ds: bool
    from_ds: bool
    ra: Optional[str] = None
    ta: Optional[str] = None
    bssid: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class RadiotapFrame:
    """Combined radiotap + 802.11 MAC frame summary."""

    ts: float
    tsft_us: Optional[int]
    freq_mhz: Optional[int]
    channel_flags: Optional[int]
    signal_dbm: Optional[int]
    noise_dbm: Optional[int]
    snr_db: Optional[int]
    rate_mbps: Optional[float]
    mcs: Optional[Dict[str, Any]]
    vht: Optional[Dict[str, Any]]
    antenna: Optional[int]
    flags: Optional[int]
    frame_type: Optional[int]
    frame_type_name: Optional[str]
    frame_subtype: Optional[int]
    ta: Optional[str]
    bssid: Optional[str]
    ra: Optional[str]
    frame_len: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": "frame",
            "ts": self.ts,
            "tsft_us": self.tsft_us,
            "freq_mhz": self.freq_mhz,
            "channel_flags": self.channel_flags,
            "signal_dbm": self.signal_dbm,
            "noise_dbm": self.noise_dbm,
            "snr_db": self.snr_db,
            "rate_mbps": self.rate_mbps,
            "mcs": self.mcs,
            "vht": self.vht,
            "antenna": self.antenna,
            "flags": self.flags,
            "frame_type": self.frame_type,
            "frame_type_name": self.frame_type_name,
            "frame_subtype": self.frame_subtype,
            "ta": self.ta,
            "bssid": self.bssid,
            "ra": self.ra,
            "frame_len": self.frame_len,
        }


def parse_radiotap_header(packet: bytes) -> Optional[RadiotapHeader]:
    """Parse an IEEE 802.11 radiotap header using stdlib struct only.

    Returns ``None`` on malformed or truncated headers without raising.
    """
    if not isinstance(packet, (bytes, bytearray, memoryview)):
        return None
    pkt_len = len(packet)
    if pkt_len < 8:
        return None

    it_version, _it_pad, it_len, first_present = struct.unpack_from("<BBHI", packet, 0)
    if it_version != 0:
        return None
    if it_len < 8 or it_len > pkt_len:
        return None

    # Consume any extended it_present bitmasks (bit 31 set).
    present_words = [first_present]
    offset = 8
    cur_present = first_present
    while cur_present & _RADIOTAP_PRESENT_EXT:
        if offset + 4 > it_len:
            return None
        (cur_present,) = struct.unpack_from("<I", packet, offset)
        present_words.append(cur_present)
        offset += 4

    for present_word in present_words:
        if (
            (present_word & _RADIOTAP_PRESENT_RADIOTAP_NS)
            and (present_word & _RADIOTAP_PRESENT_VENDOR_NS)
        ):
            return None

    tsft_us: Optional[int] = None
    flags: Optional[int] = None
    rate_mbps: Optional[float] = None
    freq_mhz: Optional[int] = None
    channel_flags: Optional[int] = None
    signal_dbm: Optional[int] = None
    noise_dbm: Optional[int] = None
    antenna: Optional[int] = None
    rx_flags: Optional[int] = None
    mcs: Optional[Dict[str, Any]] = None
    vht: Optional[Dict[str, Any]] = None

    # Walk every it_present word, tracking Radiotap vs. Vendor Namespace state
    # and the current Radiotap namespace word index (32 bits per word).
    in_vendor_ns = False
    ns_word_index = 0
    stop_parsing = False
    for present_word in present_words:
        if not in_vendor_ns:
            for bit in range(29):
                if not (present_word & (1 << bit)):
                    continue
                field_bit = (ns_word_index * 32) + bit
                spec = _RADIOTAP_FIELD_SPECS.get(field_bit)
                if spec is None:
                    # Unknown field layout: stop parsing subsequent fields and words safely,
                    # preserving parsed fields and header_len for 802.11 MAC parsing.
                    stop_parsing = True
                    break
                align, size = spec
                offset = _align_offset(offset, align)
                if offset + size > it_len:
                    return None

                if field_bit == 0:
                    (raw_tsft,) = struct.unpack_from("<Q", packet, offset)
                    if tsft_us is None:
                        tsft_us = raw_tsft
                elif field_bit == 1:
                    (raw_flags,) = struct.unpack_from("<B", packet, offset)
                    flags = raw_flags if flags is None else (flags | raw_flags)
                elif field_bit == 2:
                    (raw_rate,) = struct.unpack_from("<B", packet, offset)
                    if rate_mbps is None:
                        rate_mbps = raw_rate * 0.5
                elif field_bit == 3:
                    raw_freq, raw_ch_flags = struct.unpack_from("<HH", packet, offset)
                    if freq_mhz is None:
                        freq_mhz = raw_freq
                        channel_flags = raw_ch_flags
                elif field_bit == 5:
                    (raw_signal,) = struct.unpack_from("<b", packet, offset)
                    if signal_dbm is None and _is_valid_rssi_dbm(raw_signal):
                        signal_dbm = raw_signal
                elif field_bit == 6:
                    (raw_noise,) = struct.unpack_from("<b", packet, offset)
                    if noise_dbm is None and _is_valid_noise_dbm(raw_noise):
                        noise_dbm = raw_noise
                elif field_bit == 11:
                    (raw_antenna,) = struct.unpack_from("<B", packet, offset)
                    if antenna is None:
                        antenna = raw_antenna
                elif field_bit == 14:
                    (raw_rx_flags,) = struct.unpack_from("<H", packet, offset)
                    if rx_flags is None:
                        rx_flags = raw_rx_flags
                elif field_bit == 19:
                    if mcs is None:
                        known, mcs_flags, mcs_idx = struct.unpack_from("<BBB", packet, offset)
                        mcs_info: Dict[str, Any] = {"known": known}
                        if known & 0x02:
                            mcs_info["index"] = mcs_idx
                        if known & 0x01:
                            mcs_info["bandwidth"] = _MCS_BW_MAP.get(mcs_flags & 0x03)
                        if known & 0x04:
                            mcs_info["short_gi"] = bool(mcs_flags & 0x04)
                        mcs = mcs_info
                elif field_bit == 21:
                    if vht is None:
                        vht_known, vht_flags, vht_bw = struct.unpack_from("<HBB", packet, offset)
                        mcs_nss_bytes = packet[offset + 4 : offset + 8]
                        vht_info: Dict[str, Any] = {"known": vht_known}
                        if vht_known & 0x0040:
                            vht_info["bandwidth"] = _VHT_BW_MAP.get(vht_bw, str(vht_bw))
                        if vht_known & 0x0004:
                            vht_info["short_gi"] = bool(vht_flags & 0x04)
                        user0 = mcs_nss_bytes[0]
                        nss = user0 & 0x0F
                        vht_mcs = (user0 >> 4) & 0x0F
                        if nss > 0:
                            vht_info["nss"] = nss
                            vht_info["mcs"] = vht_mcs
                        vht = vht_info

                offset += size

        if stop_parsing:
            break

        if present_word & _RADIOTAP_PRESENT_VENDOR_NS:
            offset = _align_offset(offset, 2)
            if offset + 6 > it_len:
                return None
            (skip_length,) = struct.unpack_from("<H", packet, offset + 4)
            offset += 6
            if offset + skip_length > it_len:
                return None
            offset += skip_length
            in_vendor_ns = True
            ns_word_index = 0
        elif present_word & _RADIOTAP_PRESENT_RADIOTAP_NS:
            in_vendor_ns = False
            ns_word_index = 0
        elif not in_vendor_ns:
            ns_word_index += 1

    return RadiotapHeader(
        header_len=it_len,
        present_mask=present_words[0],
        tsft_us=tsft_us,
        flags=flags,
        rate_mbps=rate_mbps,
        freq_mhz=freq_mhz,
        channel_flags=channel_flags,
        signal_dbm=signal_dbm,
        noise_dbm=noise_dbm,
        antenna=antenna,
        rx_flags=rx_flags,
        mcs=mcs,
        vht=vht,
    )


def parse_dot11_header(payload: bytes) -> Optional[Dot11Header]:
    """Parse an IEEE 802.11 MAC header to extract frame type, TA, and BSSID."""
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        return None
    plen = len(payload)
    if plen < 2:
        return None

    (fc,) = struct.unpack_from("<H", payload, 0)
    proto_ver = fc & 0x03
    if proto_ver != 0:
        return None

    frame_type = (fc >> 2) & 0x03
    if frame_type == 3:  # Reserved extension type
        return None
    frame_subtype = (fc >> 4) & 0x0F
    if frame_type == 1:
        min_len = 10 if frame_subtype in (12, 13) else 16
    else:
        min_len = 22
    if plen < min_len:
        return None
    to_ds = bool((fc >> 8) & 0x01)
    from_ds = bool((fc >> 9) & 0x01)

    addr1 = _format_mac(bytes(payload[4:10])) if plen >= 10 else None
    addr2 = _format_mac(bytes(payload[10:16])) if plen >= 16 else None
    addr3 = _format_mac(bytes(payload[16:22])) if plen >= 22 else None

    ra = addr1
    ta: Optional[str] = None
    bssid: Optional[str] = None

    if frame_type == 0:  # Management: Addr1=DA, Addr2=SA/TA, Addr3=BSSID
        ta = addr2
        bssid = addr3
    elif frame_type == 2:  # Data
        ta = addr2
        if not to_ds and not from_ds:
            bssid = addr3  # IBSS
        elif not to_ds and from_ds:
            bssid = addr2  # From AP
        elif to_ds and not from_ds:
            bssid = addr1  # To AP
        else:
            bssid = None   # WDS (4-address frame has no single BSSID)
    elif frame_type == 1:  # Control
        if frame_subtype in (12, 13):  # CTS (12), ACK (13): only RA (Addr1)
            ta = None
            bssid = None
        else:
            ta = addr2
            if frame_subtype == 10:  # PS-Poll: Addr1 is BSSID
                bssid = addr1

    return Dot11Header(
        frame_type=frame_type,
        frame_type_name=_FRAME_TYPE_NAMES.get(frame_type, "unknown"),
        frame_subtype=frame_subtype,
        to_ds=to_ds,
        from_ds=from_ds,
        ra=ra,
        ta=ta,
        bssid=bssid,
    )


def _coerce_finite_ts(ts: Any) -> Optional[float]:
    """Return ``float(ts)`` if ``ts`` is a finite real number (excluding ``bool``)."""
    if isinstance(ts, bool) or not isinstance(ts, numbers.Real):
        return None
    try:
        ts_f = float(ts)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(ts_f):
        return None
    return ts_f


def parse_radiotap_frame(
    packet: bytes,
    *,
    ts: Optional[float] = None,
) -> Optional[RadiotapFrame]:
    """Parse a raw radiotap + 802.11 packet into a ``RadiotapFrame`` summary."""
    rt = parse_radiotap_header(packet)
    if rt is None:
        return None
    if rt.flags is not None and (rt.flags & RADIOTAP_FLAG_BADFCS):
        return None

    mac_payload = packet[rt.header_len :]
    dot11 = parse_dot11_header(mac_payload)
    if dot11 is None:
        return None

    snr_db: Optional[int] = None
    if rt.signal_dbm is not None and rt.noise_dbm is not None:
        snr_db = rt.signal_dbm - rt.noise_dbm

    if ts is None:
        frame_ts = time.time()
    else:
        coerced_ts = _coerce_finite_ts(ts)
        if coerced_ts is None:
            return None
        frame_ts = coerced_ts

    return RadiotapFrame(
        ts=frame_ts,
        tsft_us=rt.tsft_us,
        freq_mhz=rt.freq_mhz,
        channel_flags=rt.channel_flags,
        signal_dbm=rt.signal_dbm,
        noise_dbm=rt.noise_dbm,
        snr_db=snr_db,
        rate_mbps=rt.rate_mbps,
        mcs=rt.mcs,
        vht=rt.vht,
        antenna=rt.antenna,
        flags=rt.flags,
        frame_type=dot11.frame_type,
        frame_type_name=dot11.frame_type_name,
        frame_subtype=dot11.frame_subtype,
        ta=dot11.ta,
        bssid=dot11.bssid,
        ra=dot11.ra,
        frame_len=len(packet),
    )


class RssiBinAggregator:
    """Aggregates parsed radiotap frames into fixed-width per-BSSID RSSI bins."""

    def __init__(self, bin_ms: int = DEFAULT_BIN_MS) -> None:
        self.bin_ms = require_int(bin_ms, "bin_ms", min_value=1)
        self._bin_us = self.bin_ms * 1000
        self._current_bin_idx: Optional[int] = None
        self._last_flushed_bin_idx: Optional[int] = None
        self._frame_count = 0
        self._unattributed_frames = 0
        self.out_of_order_frames = 0
        self._per_bssid: Dict[str, Dict[str, Any]] = {}

    def _new_bucket(self) -> Dict[str, Any]:
        return {
            "count": 0,
            "rssi_vals": [],
            "noise_vals": [],
            "freqs": set(),
            "rates": set(),
            "tas": set(),
        }

    def add_frame(self, frame: RadiotapFrame) -> Optional[Dict[str, Any]]:
        """Add one frame; returns a completed bin dict when the window rolls over."""
        if frame.flags is not None and (frame.flags & RADIOTAP_FLAG_BADFCS):
            return None
        frame_ts = _coerce_finite_ts(frame.ts)
        if frame_ts is None:
            return None
        ts_us_f = frame_ts * 1_000_000
        if not math.isfinite(ts_us_f):
            return None

        bin_idx = round(ts_us_f) // self._bin_us
        emitted: Optional[Dict[str, Any]] = None
        if self._current_bin_idx is not None:
            if bin_idx < self._current_bin_idx:
                self.out_of_order_frames += 1
                return None
            if bin_idx > self._current_bin_idx:
                emitted = self.flush()
        if self._current_bin_idx is None:
            if self._last_flushed_bin_idx is not None and bin_idx <= self._last_flushed_bin_idx:
                self.out_of_order_frames += 1
                return None
            self._current_bin_idx = bin_idx

        self._frame_count += 1
        if not frame.bssid:
            self._unattributed_frames += 1
            return emitted

        bucket = self._per_bssid.get(frame.bssid)
        if bucket is None:
            bucket = self._new_bucket()
            self._per_bssid[frame.bssid] = bucket

        bucket["count"] += 1
        if _is_valid_rssi_dbm(frame.signal_dbm):
            bucket["rssi_vals"].append(frame.signal_dbm)
        if _is_valid_noise_dbm(frame.noise_dbm):
            bucket["noise_vals"].append(frame.noise_dbm)
        if frame.freq_mhz is not None:
            bucket["freqs"].add(frame.freq_mhz)
        if frame.rate_mbps is not None:
            bucket["rates"].add(frame.rate_mbps)
        if frame.ta is not None:
            bucket["tas"].add(frame.ta)

        return emitted

    def flush(self) -> Optional[Dict[str, Any]]:
        """Flush and return the current bin dict, or None if empty."""
        if self._current_bin_idx is None or self._frame_count == 0:
            self._current_bin_idx = None
            return None

        bin_start_ms = self._current_bin_idx * self.bin_ms
        bin_end_ms = (self._current_bin_idx + 1) * self.bin_ms
        bin_start_ts = bin_start_ms / 1000.0
        bin_end_ts = bin_end_ms / 1000.0
        bssids_out: Dict[str, Dict[str, Any]] = {}
        for bssid, bucket in sorted(self._per_bssid.items()):
            rssi_vals = bucket["rssi_vals"]
            noise_vals = bucket["noise_vals"]
            freqs = sorted(bucket["freqs"])
            bssids_out[bssid] = {
                "count": bucket["count"],
                "rssi_mean_dbm": (
                    round(sum(rssi_vals) / len(rssi_vals), 2) if rssi_vals else None
                ),
                "rssi_min_dbm": min(rssi_vals) if rssi_vals else None,
                "rssi_max_dbm": max(rssi_vals) if rssi_vals else None,
                "noise_mean_dbm": (
                    round(sum(noise_vals) / len(noise_vals), 2) if noise_vals else None
                ),
                "freq_mhz": freqs[0] if len(freqs) == 1 else (freqs if freqs else None),
                "rates_mbps": sorted(bucket["rates"]),
                "ta_count": len(bucket["tas"]),
            }

        record = {
            "kind": "rssi_bin",
            "bin_start_ts": bin_start_ts,
            "bin_end_ts": bin_end_ts,
            "bin_ms": self.bin_ms,
            "frame_count": self._frame_count,
            "unattributed_frames": self._unattributed_frames,
            "bssid_count": len(bssids_out),
            "bssids": bssids_out,
        }
        self._last_flushed_bin_idx = self._current_bin_idx
        self._current_bin_idx = None
        self._frame_count = 0
        self._unattributed_frames = 0
        self._per_bssid = {}
        return record


def _translate_sysfs_error(err: str) -> str:
    """Map shared prima_con_mode sysfs error codes to wifi_monitor_probe detail tokens."""
    if err.startswith("UNSAFE_SYMLINK:"):
        return "unsafe_symlink"
    if err.startswith("MISSING_FILE:"):
        return "missing"
    if err.startswith("NOT_REGULAR_FILE:"):
        return "not_regular_file"
    if err.startswith("INVALID_CON_MODE_VALUE:"):
        raw = err.split(":", 1)[1]
        if raw in ("''", '""', ""):
            return "empty"
        return f"invalid_value:{raw}"
    for prefix in ("OPEN_ERROR:", "READ_ERROR:", "WRITE_ERROR:"):
        if err.startswith(prefix):
            rest = err[len(prefix) :]
            errno_part = rest.split(":", 1)[0]
            try:
                err_no = int(errno_part)
            except ValueError:
                return f"os_error:{errno_part}"
            if err_no in (errno.EACCES, errno.EPERM):
                return "permission_denied"
            if err_no == errno.ELOOP:
                return "unsafe_symlink"
            if err_no == errno.ENOENT:
                return "missing"
            return f"os_error:{err_no}"
    return err


def _read_con_mode_value(path: str) -> Tuple[Optional[int], Optional[str]]:
    """Read integer value from sysfs con_mode file without following symlinks."""
    val, err = read_con_mode(path)
    if err is not None:
        return None, _translate_sysfs_error(err)
    return val, None


def _write_con_mode_value(path: str, value: int) -> Optional[str]:
    """Write integer value to sysfs con_mode file without following symlinks."""
    err = write_con_mode(path, value)
    if err is not None:
        return _translate_sysfs_error(err)
    return None


def _read_state_json_no_symlink(
    path: Union[str, os.PathLike[str]],
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """Read JSON state file without following symlinks.

    Fails closed with ``(None, "unsafe_symlink")`` if ``path`` is a symlink or
    triggers ``ELOOP``. Treats missing or malformed non-symlink files as absent
    state ``(None, None)`` so crash recovery can still restore a stuck
    ``con_mode=4`` interface to ``CON_MODE_STA``.
    """
    raw_text, read_err = read_text_no_symlink(path)
    if read_err is not None:
        if _translate_sysfs_error(read_err) == "unsafe_symlink":
            return None, "unsafe_symlink"
        return None, None
    if raw_text is None:
        return None, None
    try:
        data = json.loads(raw_text)
    except ValueError:
        return None, None
    return (data, None) if isinstance(data, dict) else (None, None)


def _validate_restore_con_mode(candidate: Any) -> int:
    """Validate a candidate restore ``con_mode`` value, falling back to ``CON_MODE_STA``.

    Rejects Python ``bool``, non-integers, negative values, ``CON_MODE_MONITOR``
    (``4``), and out-of-range integers while preserving valid non-monitor modes
    such as ``0`` and ``2``.
    """
    if isinstance(candidate, bool) or not isinstance(candidate, int):
        return CON_MODE_STA
    if (
        candidate < MIN_VALID_CON_MODE
        or candidate > MAX_VALID_CON_MODE
        or candidate == CON_MODE_MONITOR
    ):
        return CON_MODE_STA
    return candidate


def _map_enter_monitor_refusal_reason(detail: str) -> str:
    """Map an ``enter_monitor_mode()`` failure detail to a standby summary reason."""
    if detail in (
        REASON_UNSAFE_SYMLINK,
        REASON_WIFI_TRANSPORT_REFUSED,
        REASON_USB_ADB_UNVERIFIED,
    ):
        return detail
    if detail == "unsafe_symlink" or detail == "readback_failed:unsafe_symlink":
        return REASON_UNSAFE_SYMLINK
    return REASON_CON_MODE_UNAVAILABLE


class ConModeController:
    """Guarded sysfs ``con_mode`` manager with crash-recovery watchdog."""

    def __init__(
        self,
        con_mode_path: str = DEFAULT_CON_MODE_PATH,
        state_path: str = DEFAULT_STATE_FILE,
        *,
        iface: str = DEFAULT_IFACE,
        command_runner: CommandRunner = default_command_runner,
        env: Optional[Mapping[str, str]] = None,
        usb_state_path: Union[str, os.PathLike[str]] = DEFAULT_USB_STATE_PATH,
        usb_functions_path: Union[str, os.PathLike[str]] = DEFAULT_USB_FUNCTIONS_PATH,
        sys_net_dir: Union[str, os.PathLike[str]] = DEFAULT_SYS_NET_DIR,
        sta_settle_timeout_s: float = DEFAULT_STA_SETTLE_TIMEOUT_S,
        sta_settle_poll_s: float = DEFAULT_STA_SETTLE_POLL_S,
    ) -> None:
        self.con_mode_path = os.fspath(con_mode_path)
        self.state_path = os.fspath(state_path)
        self.iface = validate_interface_name(iface, name="iface")
        self.command_runner = command_runner
        self.env = env
        self.usb_state_path = os.fspath(usb_state_path)
        self.usb_functions_path = os.fspath(usb_functions_path)
        self.sys_net_dir = os.fspath(sys_net_dir)
        self.sta_settle_timeout_s = require_non_negative_float(
            sta_settle_timeout_s, "sta_settle_timeout_s"
        )
        self.sta_settle_poll_s = require_positive_float(
            sta_settle_poll_s, "sta_settle_poll_s"
        )
        self._original_mode: Optional[int] = None
        self._in_monitor: bool = False
        self._atexit_registered: bool = False

    @property
    def original_mode(self) -> Optional[int]:
        return self._original_mode

    @property
    def in_monitor_mode(self) -> bool:
        return self._in_monitor

    def check_available(self) -> Tuple[bool, Optional[int], str]:
        """Verify con_mode sysfs file is not a symlink, exists, and is readable/writable."""
        if os.path.islink(self.con_mode_path):
            return False, None, "unsafe_symlink"
        val, err = _read_con_mode_value(self.con_mode_path)
        if err is not None:
            return False, None, err
        if not os.access(self.con_mode_path, os.W_OK):
            return False, val, "permission_denied"
        try:
            type_path = sysfs_iface_type_path(self.sys_net_dir, self.iface)
        except ValueError:
            return False, val, f"invalid_interface:{self.iface!r}"
        _, type_err = read_text_no_symlink(type_path)
        if type_err is not None and _translate_sysfs_error(type_err) == "unsafe_symlink":
            return False, val, "unsafe_symlink"
        return True, val, "ok"

    def _clear_state_file(self) -> None:
        if os.path.islink(self.state_path):
            return
        try:
            os.unlink(self.state_path)
        except OSError:
            pass

    def _wait_for_sta_iface(
        self,
        *,
        deadline: float,
        poll_s: float,
    ) -> Tuple[bool, Optional[str]]:
        """Poll ``<sys_net_dir>/<iface>/type`` until it reports ``ARPHRD_ETHER`` (1).

        Fails closed immediately on symlinked paths. If the interface type file
        is absent throughout the settle window (e.g. offline environments without
        ``/sys/class/net/<iface>``), returns ``(True, None)`` once the deadline
        elapses so the caller still attempts ``bring_interface_up()``.
        """
        try:
            type_path = sysfs_iface_type_path(self.sys_net_dir, self.iface)
        except ValueError:
            return False, f"invalid_interface:{self.iface!r}"
        last_state = "unobserved"
        saw_iface_type = False

        while True:
            raw_text, read_err = read_text_no_symlink(type_path)
            if read_err is not None:
                if read_err.startswith("UNSAFE_SYMLINK:"):
                    return False, "unsafe_symlink"
                if read_err.startswith("MISSING_FILE:"):
                    last_state = "missing"
                else:
                    err_no: Optional[int] = None
                    for prefix in ("OPEN_ERROR:", "READ_ERROR:"):
                        if read_err.startswith(prefix):
                            try:
                                err_no = int(read_err[len(prefix) :].split(":", 1)[0])
                            except ValueError:
                                err_no = None
                            break
                    if err_no == errno.ELOOP:
                        return False, "unsafe_symlink"
                    if err_no in (errno.ENOENT, errno.ENODEV, errno.EAGAIN):
                        last_state = f"os_error:{err_no}"
                    else:
                        return False, _translate_sysfs_error(read_err)
            else:
                saw_iface_type = True
                try:
                    iface_type = int((raw_text or "").strip(), 0)
                    if iface_type == ARPHRD_ETHER:
                        return True, None
                    last_state = f"type={iface_type}"
                except ValueError:
                    last_state = "invalid_type"

            rem = deadline - time.monotonic()
            if rem <= 0.0:
                if not saw_iface_type and (
                    last_state == "missing" or last_state.startswith("os_error:")
                ):
                    return True, None
                return False, f"sta_settle_timeout:{self.iface}:last={last_state}"
            time.sleep(min(poll_s, rem))

    def _settle_and_bring_interface_up(
        self,
        *,
        target_con_mode: int,
    ) -> Tuple[bool, Optional[str]]:
        """Wait for STA netdev settle (when restoring STA) and retry link-up."""
        timeout_s = max(0.0, self.sta_settle_timeout_s)
        poll_s = max(0.001, self.sta_settle_poll_s)

        if target_con_mode == CON_MODE_STA:
            settle_deadline = time.monotonic() + timeout_s
            settled, settle_err = self._wait_for_sta_iface(
                deadline=settle_deadline,
                poll_s=poll_s,
            )
            if not settled:
                return False, settle_err

        link_up_ok, link_up_err = bring_interface_up(
            self.iface,
            command_runner=self.command_runner,
            retry_timeout_s=timeout_s,
            retry_poll_s=poll_s,
        )
        if link_up_ok:
            return True, None
        return False, link_up_err or "iface_up_failed"

    def watchdog_restore(self) -> Dict[str, Any]:
        """Recover from a prior crashed run that left ``con_mode == 4``.

        Must be called while holding ``LabInstanceLock`` so no active probe
        instance is disturbed.
        """
        state, state_err = _read_state_json_no_symlink(self.state_path)
        if state_err is not None:
            return {
                "status": STATUS_STANDBY,
                "reason": (
                    REASON_UNSAFE_SYMLINK
                    if state_err == "unsafe_symlink"
                    else REASON_CON_MODE_UNAVAILABLE
                ),
                "detail": state_err,
                "restored": False,
                "con_mode_path": self.con_mode_path,
                "state_path": self.state_path,
            }

        cur_val, read_err = _read_con_mode_value(self.con_mode_path)
        if read_err is not None:
            return {
                "status": STATUS_STANDBY,
                "reason": (
                    REASON_UNSAFE_SYMLINK
                    if read_err == "unsafe_symlink"
                    else REASON_CON_MODE_UNAVAILABLE
                ),
                "detail": read_err,
                "restored": False,
                "recovery_attempted": False,
                "con_mode_path": self.con_mode_path,
            }

        stuck_monitor = cur_val == CON_MODE_MONITOR

        if not stuck_monitor:
            if state is not None or (
                not os.path.islink(self.state_path) and os.path.exists(self.state_path)
            ):
                self._clear_state_file()
            return {
                "status": STATUS_LIVE,
                "reason": REASON_WATCHDOG_CLEAN,
                "restored": False,
                "recovery_attempted": False,
                "current_con_mode": cur_val,
                "con_mode_path": self.con_mode_path,
            }

        target_restore = _validate_restore_con_mode(
            state.get("original_con_mode") if state else None
        )

        write_err = _write_con_mode_value(self.con_mode_path, target_restore)
        if write_err is not None:
            return {
                "status": STATUS_STANDBY,
                "reason": (
                    REASON_UNSAFE_SYMLINK
                    if write_err == "unsafe_symlink"
                    else REASON_CON_MODE_UNAVAILABLE
                ),
                "detail": write_err,
                "restored": False,
                "recovery_attempted": True,
                "con_mode_path": self.con_mode_path,
            }

        link_up_ok, link_up_err = self._settle_and_bring_interface_up(
            target_con_mode=target_restore,
        )

        after_val, read_err = _read_con_mode_value(self.con_mode_path)
        if read_err is not None or after_val != target_restore or not link_up_ok:
            if read_err is not None:
                detail = f"readback_failed:{read_err}"
            elif after_val != target_restore:
                detail = f"readback_mismatch:expected={target_restore},actual={after_val}"
            else:
                detail = link_up_err or "iface_up_failed"
            return {
                "status": STATUS_STANDBY,
                "reason": (
                    REASON_UNSAFE_SYMLINK
                    if read_err == "unsafe_symlink" or detail == "unsafe_symlink"
                    else REASON_CON_MODE_UNAVAILABLE
                ),
                "detail": detail,
                "restored": False,
                "recovery_attempted": True,
                "previous_con_mode": cur_val,
                "target_con_mode": target_restore,
                "restored_con_mode": after_val,
                "iface": self.iface,
                "iface_up": link_up_ok,
                "iface_up_error": link_up_err,
                "stale_pid": state.get("pid") if state else None,
                "con_mode_path": self.con_mode_path,
            }

        self._clear_state_file()
        return {
            "status": STATUS_LIVE,
            "reason": REASON_WATCHDOG_RESTORED,
            "restored": True,
            "recovery_attempted": True,
            "previous_con_mode": cur_val,
            "restored_con_mode": after_val,
            "iface": self.iface,
            "iface_up": True,
            "iface_up_error": None,
            "stale_pid": state.get("pid") if state else None,
            "con_mode_path": self.con_mode_path,
        }

    def enter_monitor_mode(self) -> Tuple[bool, str]:
        """Verify transport safety, record prior con_mode, set con_mode=4, and verify readback."""
        source_env = os.environ if self.env is None else self.env
        transport = check_transport_safety(
            env=source_env,
            usb_state_path=self.usb_state_path,
            usb_functions_path=self.usb_functions_path,
            command_runner=self.command_runner,
        )
        if not transport["safe"]:
            return False, str(transport["reason"])

        available, cur_val, detail = self.check_available()
        if not available or cur_val is None:
            return False, detail

        # Never record monitor mode (4) as the restore target; fall back to STA (0)
        # or a prior breadcrumb's original value.
        if cur_val == CON_MODE_MONITOR:
            prior_state, state_err = _read_state_json_no_symlink(self.state_path)
            if state_err is not None:
                return False, state_err
            restore_target = _validate_restore_con_mode(
                prior_state.get("original_con_mode") if prior_state else None
            )
        else:
            restore_target = _validate_restore_con_mode(cur_val)

        if os.path.islink(self.state_path):
            return False, "unsafe_symlink"

        try:
            write_json_atomic(
                self.state_path,
                {
                    "active": True,
                    "pid": os.getpid(),
                    "con_mode_path": self.con_mode_path,
                    "original_con_mode": restore_target,
                    "target_con_mode": CON_MODE_MONITOR,
                    "ts": time.time(),
                    "utc": utc_iso(),
                },
            )
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return False, "unsafe_symlink"
            err_no = exc.errno if exc.errno is not None else type(exc).__name__
            return False, f"state_write_failed:{err_no}"

        self._original_mode = restore_target

        write_err = _write_con_mode_value(self.con_mode_path, CON_MODE_MONITOR)
        if write_err is not None:
            self._clear_state_file()
            self._original_mode = None
            return False, write_err

        actual_val, read_err = _read_con_mode_value(self.con_mode_path)
        if read_err is not None or actual_val != CON_MODE_MONITOR:
            fail_detail = (
                f"readback_failed:{read_err}"
                if read_err is not None
                else f"readback_mismatch:expected={CON_MODE_MONITOR},actual={actual_val}"
            )
            self._in_monitor = False
            rb_res = self.restore()
            if not rb_res["restored"] and not self._atexit_registered:
                atexit.register(self._atexit_restore)
                self._atexit_registered = True
            return False, fail_detail

        self._in_monitor = True
        if not self._atexit_registered:
            atexit.register(self._atexit_restore)
            self._atexit_registered = True
        return True, "ok"

    def restore(self) -> Dict[str, Any]:
        """Restore ``con_mode`` to its recorded prior value and bring ``iface`` up (idempotent)."""
        if not self._in_monitor and self._original_mode is None:
            return {"restored": False, "target": None, "error": None}

        target = CON_MODE_STA if self._original_mode is None else self._original_mode
        err = _write_con_mode_value(self.con_mode_path, target)
        link_up_ok, link_up_err = self._settle_and_bring_interface_up(
            target_con_mode=target,
        )
        after_val, read_err = _read_con_mode_value(self.con_mode_path)
        if err is None:
            if read_err is not None:
                err = f"readback_failed:{read_err}"
            elif after_val != target:
                err = f"readback_mismatch:expected={target},actual={after_val}"
            elif not link_up_ok:
                err = link_up_err or "iface_up_failed"

        verified = err is None and after_val == target and link_up_ok
        if verified:
            self._in_monitor = False
            self._original_mode = None
            self._clear_state_file()

        return {
            "restored": verified,
            "target": target,
            "verified_con_mode": after_val,
            "iface": self.iface,
            "iface_up": link_up_ok,
            "iface_up_error": link_up_err,
            "error": err,
        }

    def _atexit_restore(self) -> None:  # pragma: no cover - interpreter shutdown safety net
        if self._in_monitor or self._original_mode is not None:
            try:
                self.restore()
            except Exception:
                pass


class RawPacketSource:
    """Linux AF_PACKET SOCK_RAW reader for radiotap frames on monitor interfaces."""

    def __init__(
        self,
        iface: str = DEFAULT_IFACE,
        bufsize: int = 65535,
        *,
        settle_timeout_s: float = DEFAULT_MONITOR_SETTLE_TIMEOUT_S,
        settle_poll_s: float = DEFAULT_MONITOR_SETTLE_POLL_S,
        sys_net_dir: Union[str, os.PathLike[str]] = DEFAULT_SYS_NET_DIR,
    ) -> None:
        self.iface = validate_interface_name(iface, name="iface")
        self.bufsize = require_int(bufsize, "bufsize", min_value=1)
        self.settle_timeout_s = require_non_negative_float(
            settle_timeout_s, "settle_timeout_s"
        )
        self.settle_poll_s = require_positive_float(
            settle_poll_s, "settle_poll_s"
        )
        self.sys_net_dir = os.fspath(sys_net_dir)
        self._sock: Optional[socket.socket] = None
        self._epoch_offset: Optional[float] = None

    def _wait_for_radiotap_iface(self) -> None:
        """Poll ``/sys/class/net/<iface>/type`` until it reports radiotap (803)."""
        try:
            type_path = sysfs_iface_type_path(self.sys_net_dir, self.iface)
        except ValueError as exc:
            raise OSError(errno.EINVAL, str(exc)) from exc
        deadline = time.monotonic() + max(0.0, self.settle_timeout_s)
        poll_s = max(0.001, self.settle_poll_s)
        last_state: str = "unobserved"

        while True:
            raw_text, read_err = read_text_no_symlink(type_path)
            if read_err is not None:
                if read_err.startswith("UNSAFE_SYMLINK:"):
                    raise OSError(
                        errno.ELOOP,
                        f"Refusing symlinked interface type path: {type_path}",
                    )
                if read_err.startswith("MISSING_FILE:"):
                    last_state = "missing"
                else:
                    err_no: Optional[int] = None
                    for prefix in ("OPEN_ERROR:", "READ_ERROR:"):
                        if read_err.startswith(prefix):
                            try:
                                err_no = int(read_err[len(prefix) :].split(":", 1)[0])
                            except ValueError:
                                err_no = None
                            break
                    if err_no in (errno.ENOENT, errno.ENODEV, errno.EAGAIN):
                        last_state = f"os_error:{err_no}"
                    elif err_no == errno.ELOOP:
                        raise OSError(errno.ELOOP, f"Refusing symlinked interface type path: {type_path}")
                    else:
                        raise OSError(err_no if err_no is not None else errno.EIO, read_err)
            else:
                try:
                    iface_type = int((raw_text or "").strip(), 0)
                    if iface_type == ARPHRD_IEEE80211_RADIOTAP:
                        return
                    last_state = f"type={iface_type}"
                except ValueError:
                    last_state = "invalid_type"

            rem = deadline - time.monotonic()
            if rem <= 0.0:
                raise OSError(
                    errno.ETIMEDOUT,
                    f"Interface {self.iface} did not reach radiotap type "
                    f"{ARPHRD_IEEE80211_RADIOTAP} within {self.settle_timeout_s:.2f}s "
                    f"(last={last_state})",
                )
            time.sleep(min(poll_s, rem))

    def _ensure_iface_up(self, sock: socket.socket) -> None:
        """Ensure ``IFF_UP`` is set on ``self.iface`` via ``SIOCGIFFLAGS``/``SIOCSIFFLAGS``."""
        try:
            validated_iface = validate_interface_name(self.iface, name="iface")
        except ValueError as exc:
            raise OSError(errno.EINVAL, f"Invalid interface name: {self.iface!r}") from exc
        iface_bytes = validated_iface.encode("utf-8")
        ifreq = struct.pack("16sH22x", iface_bytes, 0)
        res = fcntl.ioctl(sock.fileno(), SIOCGIFFLAGS, ifreq)
        (flags,) = struct.unpack_from("H", res, 16)
        if not (flags & IFF_UP):
            up_ifreq = struct.pack("16sH22x", iface_bytes, flags | IFF_UP)
            fcntl.ioctl(sock.fileno(), SIOCSIFFLAGS, up_ifreq)

    def open(self) -> None:
        if not hasattr(socket, "AF_PACKET"):
            raise OSError(errno.EAFNOSUPPORT, "AF_PACKET unsupported on this platform")
        self._wait_for_radiotap_iface()
        sock = socket.socket(
            socket.AF_PACKET,
            socket.SOCK_RAW,
            socket.htons(0x0003),  # ETH_P_ALL
        )
        try:
            self._ensure_iface_up(sock)
            sock.bind((self.iface, 0))
            sock.setblocking(False)
        except Exception:
            sock.close()
            raise
        self._sock = sock
        self._epoch_offset = time.time() - time.monotonic()

    def recv(self, timeout_s: float = DEFAULT_POLL_TIMEOUT_S) -> Optional[Tuple[float, bytes]]:
        timeout_s = require_non_negative_float(timeout_s, "timeout_s")
        if self._sock is None:
            return None
        try:
            readable, _, _ = select.select([self._sock], [], [], timeout_s)
        except InterruptedError:
            return None
        if not readable:
            return None
        try:
            data, addr = self._sock.recvfrom(self.bufsize)
        except (BlockingIOError, InterruptedError):
            return None
        if not data:
            return None
        if (
            not isinstance(addr, (tuple, list))
            or len(addr) < 4
            or addr[3] != ARPHRD_IEEE80211_RADIOTAP
        ):
            return None
        now_mono = time.monotonic()
        if self._epoch_offset is None:
            self._epoch_offset = time.time() - now_mono
        return self._epoch_offset + now_mono, data

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._epoch_offset = None


def _append_summary_nonfatal(
    writer: Optional[RotatingJsonlWriter],
    summary: Dict[str, Any],
) -> None:
    if writer is None:
        return
    try:
        writer.append(summary)
    except OSError as exc:
        summary["jsonl_write_error"] = f"{type(exc).__name__}:{exc.errno}"


def run_capture(
    *,
    allow_monitor_mode: bool = False,
    duration_s: float = DEFAULT_DURATION_S,
    mode: str = "binned",
    bin_ms: int = DEFAULT_BIN_MS,
    iface: str = DEFAULT_IFACE,
    con_mode_path: str = DEFAULT_CON_MODE_PATH,
    lockfile: Optional[str] = DEFAULT_LOCKFILE,
    state_file: Optional[str] = DEFAULT_STATE_FILE,
    jsonl_path: Optional[str] = DEFAULT_JSONL_FILE,
    jsonl_max_bytes: int = DEFAULT_JSONL_MAX_BYTES,
    jsonl_backups: int = DEFAULT_JSONL_BACKUPS_COUNT,
    watchdog_only: bool = False,
    packet_source: Optional[Any] = None,
    poll_timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
    install_signal_handlers: bool = True,
    env: Optional[Mapping[str, str]] = None,
    usb_state_path: Union[str, os.PathLike[str]] = DEFAULT_USB_STATE_PATH,
    usb_functions_path: Union[str, os.PathLike[str]] = DEFAULT_USB_FUNCTIONS_PATH,
    command_runner: CommandRunner = default_command_runner,
    sys_net_dir: Union[str, os.PathLike[str]] = DEFAULT_SYS_NET_DIR,
    sta_settle_timeout_s: float = DEFAULT_STA_SETTLE_TIMEOUT_S,
    sta_settle_poll_s: float = DEFAULT_STA_SETTLE_POLL_S,
) -> Dict[str, Any]:
    """Run a bounded radiotap capture (or watchdog restore) with full safety guards."""
    iface = validate_interface_name(iface, name="iface")
    if mode not in ("binned", "frames"):
        raise ValueError(f"Unsupported capture mode: {mode!r}")
    sta_settle_timeout_s = require_non_negative_float(
        sta_settle_timeout_s, "sta_settle_timeout_s"
    )
    sta_settle_poll_s = require_positive_float(
        sta_settle_poll_s, "sta_settle_poll_s"
    )
    jsonl_max_bytes = require_int(jsonl_max_bytes, "jsonl_max_bytes", min_value=1)
    jsonl_backups = require_int(jsonl_backups, "jsonl_backups", min_value=0)
    if not watchdog_only:
        duration_s = require_positive_float(duration_s, "duration_s")
        duration_s = require_bounded_float(
            duration_s, "duration_s", max_value=MAX_DURATION_S
        )
        poll_timeout_s = require_positive_float(poll_timeout_s, "poll_timeout_s")
        if mode == "binned":
            bin_ms = require_int(bin_ms, "bin_ms", min_value=1)

    source_env = os.environ if env is None else env
    if lockfile is None or os.fspath(lockfile) == DEFAULT_LOCKFILE:
        resolved_lockfile = str(default_con_mode_lockfile(env=source_env))
    else:
        resolved_lockfile = os.fspath(lockfile)

    if state_file is None or os.fspath(state_file) == DEFAULT_STATE_FILE:
        resolved_state_file = str(
            lab_runtime_path(MODULE_NAME, "con_mode_state.json", env=source_env)
        )
    else:
        resolved_state_file = os.fspath(state_file)

    if not jsonl_path:
        resolved_jsonl_path: Optional[str] = None
    elif os.fspath(jsonl_path) == DEFAULT_JSONL_FILE:
        resolved_jsonl_path = str(
            lab_runtime_path(MODULE_NAME, "radiotap_capture.jsonl", env=source_env)
        )
    else:
        resolved_jsonl_path = os.fspath(jsonl_path)

    writer = (
        RotatingJsonlWriter(
            resolved_jsonl_path,
            max_total_bytes=jsonl_max_bytes,
            backup_count=jsonl_backups,
        )
        if resolved_jsonl_path
        else None
    )

    lock = LabInstanceLock(resolved_lockfile)
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        summary = {
            "kind": "summary",
            "ts": time.time(),
            "utc": utc_iso(),
            "status": STATUS_STANDBY,
            "reason": lock_res.reason,
            "lockfile": resolved_lockfile,
            "owner_pid": lock_res.owner_pid,
            "frames_parsed": 0,
            "frames_malformed": 0,
            "records_written": 0,
        }
        return summary

    controller = ConModeController(
        con_mode_path=con_mode_path,
        state_path=resolved_state_file,
        iface=iface,
        command_runner=command_runner,
        env=source_env,
        usb_state_path=usb_state_path,
        usb_functions_path=usb_functions_path,
        sys_net_dir=sys_net_dir,
        sta_settle_timeout_s=sta_settle_timeout_s,
        sta_settle_poll_s=sta_settle_poll_s,
    )
    try:
        if watchdog_only:
            watchdog_res = controller.watchdog_restore()
            summary = {
                "kind": "watchdog",
                "ts": time.time(),
                "utc": utc_iso(),
                **watchdog_res,
            }
            _append_summary_nonfatal(writer, summary)
            return summary

        if not allow_monitor_mode:
            summary = {
                "kind": "summary",
                "ts": time.time(),
                "utc": utc_iso(),
                "status": STATUS_STANDBY,
                "reason": REASON_OPT_IN_REQUIRED,
                "detail": "Pass --allow-monitor-mode to enable bounded con_mode=4 capture",
                "watchdog": None,
                "frames_parsed": 0,
                "frames_malformed": 0,
                "records_written": 0,
            }
            _append_summary_nonfatal(writer, summary)
            return summary

        transport = check_transport_safety(
            env=source_env,
            usb_state_path=usb_state_path,
            usb_functions_path=usb_functions_path,
            command_runner=command_runner,
        )
        if not transport["safe"]:
            refusal_reason = str(transport["reason"])
            summary = {
                "kind": "summary",
                "ts": time.time(),
                "utc": utc_iso(),
                "status": STATUS_STANDBY,
                "reason": refusal_reason,
                "detail": refusal_reason,
                "con_mode_path": con_mode_path,
                "transport": transport,
                "watchdog": None,
                "frames_parsed": 0,
                "frames_malformed": 0,
                "records_written": 0,
            }
            _append_summary_nonfatal(writer, summary)
            return summary

        # Run crash-recovery check only after opt-in and transport guards pass.
        watchdog_res = controller.watchdog_restore()
        if watchdog_res.get("status") != STATUS_LIVE:
            summary = {
                "kind": "summary",
                "ts": time.time(),
                "utc": utc_iso(),
                "status": STATUS_STANDBY,
                "reason": str(watchdog_res.get("reason") or REASON_CON_MODE_UNAVAILABLE),
                "detail": str(watchdog_res.get("detail") or "watchdog_restore_failed"),
                "con_mode_path": con_mode_path,
                "transport": transport,
                "watchdog": watchdog_res,
                "frames_parsed": 0,
                "frames_malformed": 0,
                "records_written": 0,
            }
            _append_summary_nonfatal(writer, summary)
            return summary

        available, _, avail_detail = controller.check_available()
        if not available:
            summary = {
                "kind": "summary",
                "ts": time.time(),
                "utc": utc_iso(),
                "status": STATUS_STANDBY,
                "reason": (
                    REASON_UNSAFE_SYMLINK
                    if avail_detail == "unsafe_symlink"
                    else REASON_CON_MODE_UNAVAILABLE
                ),
                "detail": avail_detail,
                "con_mode_path": con_mode_path,
                "transport": transport,
                "watchdog": watchdog_res,
                "frames_parsed": 0,
                "frames_malformed": 0,
                "records_written": 0,
            }
            _append_summary_nonfatal(writer, summary)
            return summary

        stop_flag = False
        received_signal: Optional[int] = None

        def _handle_signal(signum: int, _frame: Any) -> None:
            nonlocal stop_flag, received_signal
            stop_flag = True
            received_signal = signum

        install_signals = (
            install_signal_handlers
            and threading.current_thread() is threading.main_thread()
        )
        old_sigint = None
        old_sigterm = None
        if install_signals:
            old_sigint = signal.getsignal(signal.SIGINT)
            old_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, _handle_signal)
            signal.signal(signal.SIGTERM, _handle_signal)

        source = (
            packet_source
            if packet_source is not None
            else RawPacketSource(iface=iface, sys_net_dir=sys_net_dir)
        )
        frames_parsed = 0
        frames_malformed = 0
        records_written = 0
        bssids_seen: set[str] = set()
        status = STATUS_LIVE
        reason = REASON_OK
        detail = "ok"
        restore_info: Dict[str, Any] = {"restored": False, "target": None, "error": None}
        t_start = time.monotonic()

        try:
            entered, enter_detail = controller.enter_monitor_mode()
            if not entered:
                status = STATUS_STANDBY
                reason = _map_enter_monitor_refusal_reason(enter_detail)
                detail = enter_detail
            else:
                try:
                    source.open()
                except OSError as exc:
                    status = STATUS_STANDBY
                    reason = REASON_RAW_SOCKET_UNAVAILABLE
                    detail = f"{type(exc).__name__}:{exc.errno}"
                else:
                    aggregator: Optional[RssiBinAggregator] = None
                    try:
                        if mode == "binned":
                            aggregator = RssiBinAggregator(bin_ms=bin_ms)
                        deadline = time.monotonic() + float(duration_s)
                        while not stop_flag:
                            rem = deadline - time.monotonic()
                            if rem <= 0.0:
                                break
                            item = source.recv(min(poll_timeout_s, rem))
                            if item is None:
                                continue
                            pkt_ts, raw_pkt = item
                            parsed = parse_radiotap_frame(raw_pkt, ts=pkt_ts)
                            if parsed is None:
                                frames_malformed += 1
                                continue
                            frames_parsed += 1
                            if parsed.bssid:
                                bssids_seen.add(parsed.bssid)
                            if mode == "frames":
                                if writer is not None:
                                    try:
                                        writer.append(parsed.to_dict())
                                    except OSError as exc:
                                        status = STATUS_STANDBY
                                        reason = REASON_STORAGE_WRITE_FAILED
                                        detail = f"{type(exc).__name__}:{exc.errno}"
                                        break
                                    records_written += 1
                            elif aggregator is not None:
                                completed_bin = aggregator.add_frame(parsed)
                                if completed_bin is not None and writer is not None:
                                    try:
                                        writer.append(completed_bin)
                                    except OSError as exc:
                                        status = STATUS_STANDBY
                                        reason = REASON_STORAGE_WRITE_FAILED
                                        detail = f"{type(exc).__name__}:{exc.errno}"
                                        break
                                    records_written += 1
                    except OSError as exc:
                        status = STATUS_STANDBY
                        reason = REASON_RAW_SOCKET_UNAVAILABLE
                        detail = f"{type(exc).__name__}:{exc.errno}"
                    finally:
                        source.close()
                        if aggregator is not None:
                            final_bin = aggregator.flush()
                            if final_bin is not None and writer is not None:
                                try:
                                    writer.append(final_bin)
                                    records_written += 1
                                except OSError as exc:
                                    if status == STATUS_LIVE:
                                        status = STATUS_STANDBY
                                        reason = REASON_STORAGE_WRITE_FAILED
                                        detail = f"{type(exc).__name__}:{exc.errno}"
        finally:
            restore_info = controller.restore()
            if install_signals:
                if old_sigint is not None:
                    signal.signal(signal.SIGINT, old_sigint)
                if old_sigterm is not None:
                    signal.signal(signal.SIGTERM, old_sigterm)

        restore_error = restore_info.get("error")
        if restore_error:
            if status == STATUS_LIVE:
                reason = REASON_RESTORE_FAILED
                detail = str(restore_error)
            status = STATUS_STANDBY
        elif status == STATUS_LIVE and frames_parsed == 0:
            status = STATUS_STANDBY
            reason = REASON_NO_FRAMES_CAPTURED
            detail = "no_radiotap_frames_observed"

        elapsed_s = round(time.monotonic() - t_start, 3)
        summary = {
            "kind": "summary",
            "ts": time.time(),
            "utc": utc_iso(),
            "status": status,
            "reason": reason,
            "detail": detail,
            "mode": mode,
            "bin_ms": bin_ms if mode == "binned" else None,
            "iface": iface,
            "con_mode_path": con_mode_path,
            "duration_s": duration_s,
            "elapsed_s": elapsed_s,
            "received_signal": received_signal,
            "frames_parsed": frames_parsed,
            "frames_malformed": frames_malformed,
            "bssid_count": len(bssids_seen),
            "records_written": records_written,
            "watchdog": watchdog_res,
            "restore": restore_info,
        }
        if writer is not None:
            try:
                writer.append(summary)
            except OSError as exc:
                if status == STATUS_LIVE:
                    status = STATUS_STANDBY
                    reason = REASON_STORAGE_WRITE_FAILED
                    detail = f"{type(exc).__name__}:{exc.errno}"
                    summary["status"] = status
                    summary["reason"] = reason
                    summary["detail"] = detail
        return summary
    finally:
        lock.release()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Isolated opt-in prima con_mode=4 radiotap capture probe for TB-X704V "
            "(pure Python stdlib, bounded duration, guaranteed con_mode restoration)."
        )
    )
    parser.add_argument(
        "--allow-monitor-mode",
        action="store_true",
        help="explicit opt-in required to toggle prima con_mode=4",
    )
    parser.add_argument(
        "--duration-s",
        type=float,
        default=DEFAULT_DURATION_S,
        help=f"bounded capture duration in seconds (0 < duration <= {MAX_DURATION_S})",
    )
    parser.add_argument(
        "--mode",
        choices=("binned", "frames"),
        default="binned",
        help="persist 100 ms binned per-BSSID RSSI vectors ('binned') or per-frame summaries ('frames')",
    )
    parser.add_argument(
        "--bin-ms",
        type=int,
        default=DEFAULT_BIN_MS,
        help="aggregation window width in milliseconds for --mode binned",
    )
    parser.add_argument(
        "--iface",
        type=argparse_interface_name,
        default=DEFAULT_IFACE,
        help="wireless interface name for raw radiotap capture (default: wlan0)",
    )
    parser.add_argument(
        "--con-mode-path",
        default=DEFAULT_CON_MODE_PATH,
        help="sysfs path to prima con_mode parameter",
    )
    parser.add_argument(
        "--usb-state-path",
        default=DEFAULT_USB_STATE_PATH,
        help="sysfs path to Android USB gadget state node",
    )
    parser.add_argument(
        "--usb-functions-path",
        default=DEFAULT_USB_FUNCTIONS_PATH,
        help="sysfs path to Android USB gadget functions node",
    )
    parser.add_argument(
        "--jsonl",
        default=None,
        help="rotating JSONL output path under /data/local/lab/wifi_monitor_probe/",
    )
    parser.add_argument(
        "--jsonl-max-bytes",
        type=argparse_int(min_value=1, name="jsonl_max_bytes"),
        default=DEFAULT_JSONL_MAX_BYTES,
        help="maximum aggregate byte cap for rotating JSONL output",
    )
    parser.add_argument(
        "--jsonl-backups",
        type=argparse_int(min_value=0, name="jsonl_backups"),
        default=DEFAULT_JSONL_BACKUPS_COUNT,
        help="number of rotated JSONL backup segments",
    )
    parser.add_argument(
        "--lockfile",
        default=None,
        help="non-blocking flock single-instance lockfile path",
    )
    parser.add_argument(
        "--state-file",
        default=None,
        help="crash-recovery con_mode breadcrumb state file path",
    )
    parser.add_argument(
        "--watchdog-restore",
        action="store_true",
        help="run crash-recovery check to restore stale con_mode=4 and exit",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="emit_json",
        help="emit structured JSON summary to stdout",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    run_kwargs: Dict[str, Any] = {
        "allow_monitor_mode": args.allow_monitor_mode,
        "duration_s": args.duration_s,
        "mode": args.mode,
        "bin_ms": args.bin_ms,
        "iface": args.iface,
        "con_mode_path": args.con_mode_path,
        "usb_state_path": args.usb_state_path,
        "usb_functions_path": args.usb_functions_path,
        "lockfile": args.lockfile,
        "state_file": args.state_file,
        "jsonl_max_bytes": args.jsonl_max_bytes,
        "jsonl_backups": args.jsonl_backups,
        "watchdog_only": args.watchdog_restore,
    }
    if args.jsonl is not None:
        run_kwargs["jsonl_path"] = args.jsonl
    try:
        summary = run_capture(**run_kwargs)
    except ValueError as exc:
        print(f"[wifi_monitor_probe] error={exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"[wifi_monitor_probe] error={exc}", file=sys.stderr)
        return 1

    if args.emit_json:
        print(json.dumps(summary, sort_keys=True), flush=True)
    else:
        print(
            f"[wifi_monitor_probe] status={summary.get('status')} "
            f"reason={summary.get('reason')} frames={summary.get('frames_parsed', 0)} "
            f"bssids={summary.get('bssid_count', 0)} records={summary.get('records_written', 0)}",
            flush=True,
        )
    if args.watchdog_restore and summary.get("status") != STATUS_LIVE:
        return 1
    restore_info = summary.get("restore")
    if isinstance(restore_info, dict) and restore_info.get("error"):
        return 1
    if summary.get("status") != STATUS_LIVE:
        watchdog_info = summary.get("watchdog")
        if (
            isinstance(watchdog_info, dict)
            and watchdog_info.get("status") != STATUS_LIVE
            and bool(watchdog_info.get("recovery_attempted"))
        ):
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
