#!/usr/bin/env python3
"""Raw AF_PACKET (ETH_P_ALL) 802.11 radiotap capture and 50 MB capped PCAP + JSONL ring.

Pure Python 3 standard library only. Never synthesizes or fabricates frames.
"""

from __future__ import annotations

import json
import select
import socket
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

try:
    from . import (
        DEFAULT_DURATION_SEC,
        DEFAULT_INTERFACE,
        DEFAULT_OUT_DIR,
        DEFAULT_SEGMENT_BYTES,
        MAX_DURATION_SEC,
        MAX_VALID_RSSI_DBM,
        MIN_VALID_RSSI_DBM,
        RING_CAP_BYTES,
        RSS_BUDGET_MB,
        measure_pipeline_rss_mb,
        utc_iso,
    )
except ImportError:  # pragma: no cover - direct script execution on device
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from __init__ import (  # type: ignore
        DEFAULT_DURATION_SEC,
        DEFAULT_INTERFACE,
        DEFAULT_OUT_DIR,
        DEFAULT_SEGMENT_BYTES,
        MAX_DURATION_SEC,
        MAX_VALID_RSSI_DBM,
        MIN_VALID_RSSI_DBM,
        RING_CAP_BYTES,
        RSS_BUDGET_MB,
        measure_pipeline_rss_mb,
        utc_iso,
    )


ETH_P_ALL = 0x0003
PCAP_MAGIC = 0xA1B2C3D4
PCAP_VERSION_MAJOR = 2
PCAP_VERSION_MINOR = 4
PCAP_SNAPLEN = 65535
DLT_IEEE802_11_RADIO = 127  # Radiotap + 802.11

_PCAP_GLOBAL_HEADER = struct.pack(
    "<IHHiIII",
    PCAP_MAGIC,
    PCAP_VERSION_MAJOR,
    PCAP_VERSION_MINOR,
    0,  # thiszone
    0,  # sigfigs
    PCAP_SNAPLEN,
    DLT_IEEE802_11_RADIO,
)

# Radiotap standard field table: bit -> (size_bytes, natural_alignment, struct_fmt, field_name)
_RADIOTAP_FIELDS: Dict[int, Tuple[int, int, str, str]] = {
    0: (8, 8, "<Q", "tsft"),
    1: (1, 1, "<B", "flags"),
    2: (1, 1, "<B", "rate_500kbps"),
    3: (4, 2, "<HH", "channel"),
    4: (2, 2, "<BB", "fhss"),
    5: (1, 1, "<b", "rssi_dbm"),
    6: (1, 1, "<b", "noise_dbm"),
    7: (2, 2, "<H", "lock_quality"),
    8: (2, 2, "<H", "tx_attenuation"),
    9: (2, 2, "<H", "db_tx_attenuation"),
    10: (1, 1, "<b", "dbm_tx_power"),
    11: (1, 1, "<B", "antenna"),
    12: (1, 1, "<B", "db_antsignal"),
    13: (1, 1, "<B", "db_antnoise"),
    14: (2, 2, "<H", "rx_flags"),
}

_MGMT_SUBTYPES: Dict[int, str] = {
    0: "assoc_req",
    1: "assoc_resp",
    2: "reassoc_req",
    3: "reassoc_resp",
    4: "probe_req",
    5: "probe_resp",
    8: "beacon",
    9: "atim",
    10: "disassoc",
    11: "auth",
    12: "deauth",
    13: "action",
}


def freq_mhz_to_channel(freq_mhz: Optional[int]) -> Optional[int]:
    """Convert 2.4 GHz or 5 GHz center frequency in MHz to IEEE 802.11 channel number."""
    if freq_mhz is None:
        return None
    if freq_mhz == 2484:
        return 14
    if 2412 <= freq_mhz <= 2472 and (freq_mhz - 2407) % 5 == 0:
        return (freq_mhz - 2407) // 5
    if 5000 <= freq_mhz <= 5900 and (freq_mhz - 5000) % 5 == 0:
        return (freq_mhz - 5000) // 5
    return None


def _format_mac(raw: bytes) -> str:
    return ":".join(f"{b:02x}" for b in raw)


def parse_radiotap_header(packet: bytes) -> Optional[Dict[str, Any]]:
    """Parse an IEEE 802.11 radiotap header from ``packet``.

    Returns ``None`` if ``packet`` does not start with a valid radiotap header.
    """
    if len(packet) < 8:
        return None
    version, _pad, it_len, first_present = struct.unpack_from("<BBHI", packet, 0)
    if version != 0 or it_len < 8 or it_len > len(packet):
        return None

    present_words: List[int] = [first_present]
    offset = 8
    cur = first_present
    while cur & (1 << 31):
        if offset + 4 > it_len:
            return None
        (cur,) = struct.unpack_from("<I", packet, offset)
        present_words.append(cur)
        offset += 4

    flags: Optional[int] = None
    rate_mbps: Optional[float] = None
    channel_mhz: Optional[int] = None
    channel_flags: Optional[int] = None
    rssi_dbm: Optional[int] = None
    noise_dbm: Optional[int] = None
    antenna: Optional[int] = None

    present0 = present_words[0]
    for bit in range(15):
        if not (present0 & (1 << bit)):
            continue
        size, align, fmt, name = _RADIOTAP_FIELDS[bit]
        rem = offset % align
        if rem:
            offset += align - rem
        if offset + size > it_len:
            break
        vals = struct.unpack_from(fmt, packet, offset)
        offset += size

        if name == "flags":
            flags = vals[0]
        elif name == "rate_500kbps":
            rate_mbps = round(vals[0] * 0.5, 1)
        elif name == "channel":
            channel_mhz = vals[0]
            channel_flags = vals[1]
        elif name == "rssi_dbm":
            rssi_dbm = vals[0]
        elif name == "noise_dbm":
            noise_dbm = vals[0]
        elif name == "antenna":
            antenna = vals[0]

    return {
        "valid": True,
        "header_len": it_len,
        "present_words": len(present_words),
        "flags": flags,
        "rate_mbps": rate_mbps,
        "channel_mhz": channel_mhz,
        "channel": freq_mhz_to_channel(channel_mhz),
        "channel_flags": channel_flags,
        "rssi_dbm": rssi_dbm,
        "noise_dbm": noise_dbm,
        "antenna": antenna,
        "payload_offset": it_len,
    }


def _extract_ssid_ie(ie_bytes: bytes) -> Optional[str]:
    """Extract SSID (Element ID 0) from 802.11 tagged parameters."""
    idx = 0
    total = len(ie_bytes)
    while idx + 2 <= total:
        elem_id = ie_bytes[idx]
        elem_len = ie_bytes[idx + 1]
        idx += 2
        if idx + elem_len > total:
            break
        if elem_id == 0:
            raw_ssid = ie_bytes[idx : idx + elem_len]
            if not raw_ssid:
                return ""
            return raw_ssid.decode("utf-8", errors="replace")
        idx += elem_len
    return None


def parse_dot11_frame(frame: bytes) -> Optional[Dict[str, Any]]:
    """Parse an IEEE 802.11 MAC frame (management, control, or data)."""
    if len(frame) < 10:
        return None

    (fc,) = struct.unpack_from("<H", frame, 0)
    proto_ver = fc & 0x03
    if proto_ver != 0:
        return None
    ftype = (fc >> 2) & 0x03
    subtype = (fc >> 4) & 0x0F

    dst_mac = _format_mac(frame[4:10]) if len(frame) >= 10 else None
    src_mac = _format_mac(frame[10:16]) if len(frame) >= 16 else None
    bssid = _format_mac(frame[16:22]) if len(frame) >= 22 else None

    ssid: Optional[str] = None
    reason_code: Optional[int] = None

    if ftype == 0:
        frame_type = _MGMT_SUBTYPES.get(subtype, f"mgmt_{subtype}")
        # Management frames require full 24-byte MAC header
        if len(frame) < 24:
            return None
        if frame_type in ("beacon", "probe_resp") and len(frame) >= 36:
            # 24-byte MAC header + 12-byte fixed parameters (timestamp/interval/cap)
            ssid = _extract_ssid_ie(frame[36:])
        elif frame_type == "probe_req" and len(frame) >= 24:
            ssid = _extract_ssid_ie(frame[24:])
        elif frame_type in ("deauth", "disassoc") and len(frame) >= 26:
            (reason_code,) = struct.unpack_from("<H", frame, 24)
    elif ftype == 1:
        frame_type = f"ctrl_{subtype}"
    elif ftype == 2:
        frame_type = f"data_{subtype}"
    else:
        return None

    return {
        "frame_class": {0: "mgmt", 1: "ctrl", 2: "data"}.get(ftype, "unknown"),
        "frame_type": frame_type,
        "subtype": subtype,
        "dst_mac": dst_mac,
        "src_mac": src_mac,
        "bssid": bssid,
        "ssid": ssid,
        "reason_code": reason_code,
        "dot11_len": len(frame),
    }


def parse_radiotap_dot11_packet(
    raw_packet: bytes,
    ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Parse a raw AF_PACKET radiotap + IEEE 802.11 packet into a structured record."""
    rt = parse_radiotap_header(raw_packet)
    if rt is None:
        return None
    dot11 = parse_dot11_frame(raw_packet[rt["payload_offset"] :])
    if dot11 is None:
        return None

    now = time.time() if ts is None else ts
    return {
        "ts": utc_iso(now),
        "epoch": round(now, 6),
        "radiotap_valid": True,
        "radiotap_len": rt["header_len"],
        "channel_mhz": rt["channel_mhz"],
        "channel": rt["channel"],
        "rssi_dbm": rt["rssi_dbm"],
        "noise_dbm": rt["noise_dbm"],
        "rate_mbps": rt["rate_mbps"],
        "antenna": rt["antenna"],
        "frame_class": dot11["frame_class"],
        "frame_type": dot11["frame_type"],
        "subtype": dot11["subtype"],
        "src_mac": dot11["src_mac"],
        "dst_mac": dot11["dst_mac"],
        "bssid": dot11["bssid"],
        "ssid": dot11["ssid"],
        "reason_code": dot11["reason_code"],
        "frame_len": len(raw_packet),
    }


def inspect_pcap_file(path: Path) -> Dict[str, Any]:
    """Validate libpcap global header (DLT_IEEE802_11_RADIO) and count radiotap packets."""
    result: Dict[str, Any] = {
        "path": str(path),
        "valid_header": False,
        "dlt": None,
        "packet_count": 0,
        "radiotap_valid_count": 0,
        "size_bytes": 0,
    }
    try:
        data = path.read_bytes()
    except OSError:
        return result

    result["size_bytes"] = len(data)
    if len(data) < 24:
        return result

    magic, _maj, _min, _tz, _sig, _snap, network = struct.unpack_from("<IHHiIII", data, 0)
    if magic != PCAP_MAGIC or network != DLT_IEEE802_11_RADIO:
        result["dlt"] = network
        return result

    result["valid_header"] = True
    result["dlt"] = network

    offset = 24
    while offset + 16 <= len(data):
        _sec, _usec, incl_len, _orig_len = struct.unpack_from("<IIII", data, offset)
        offset += 16
        if offset + incl_len > len(data):
            break
        pkt = data[offset : offset + incl_len]
        offset += incl_len
        result["packet_count"] += 1
        if parse_radiotap_header(pkt) is not None:
            result["radiotap_valid_count"] += 1

    return result


class PcapJsonlRing:
    """Size-capped PCAP + JSONL ring writer with oldest-first eviction."""

    def __init__(
        self,
        out_dir: Path = DEFAULT_OUT_DIR,
        max_bytes: int = RING_CAP_BYTES,
        segment_bytes: int = DEFAULT_SEGMENT_BYTES,
        prefix: str = "wifi_mon",
    ) -> None:
        self.out_dir = Path(out_dir)
        self.max_bytes = max(4096, int(max_bytes))
        self.segment_bytes = max(1024, min(int(segment_bytes), max(1024, self.max_bytes // 4)))
        self.prefix = prefix

        self._seg_index = 0
        self._pcap_path: Optional[Path] = None
        self._jsonl_path: Optional[Path] = None
        self._pcap_fh: Optional[Any] = None
        self._jsonl_fh: Optional[Any] = None
        self._cur_seg_bytes = 0
        self._evicted_files: List[str] = []

    def _open_new_segment(self) -> None:
        self.close()
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._seg_index += 1
        ts_slug = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        stem = f"{self.prefix}_{ts_slug}_{self._seg_index:04d}"
        self._pcap_path = self.out_dir / f"{stem}.pcap"
        self._jsonl_path = self.out_dir / f"{stem}.jsonl"

        self._pcap_fh = open(self._pcap_path, "wb")
        self._pcap_fh.write(_PCAP_GLOBAL_HEADER)
        self._pcap_fh.flush()

        self._jsonl_fh = open(self._jsonl_path, "w", encoding="utf-8")
        self._cur_seg_bytes = len(_PCAP_GLOBAL_HEADER)
        self.trim_to_budget()

    def write_packet(self, raw_packet: bytes, parsed_record: Dict[str, Any], ts: Optional[float] = None) -> None:
        """Append raw packet to PCAP and parsed record to JSONL, rotating & trimming as needed."""
        now = time.time() if ts is None else ts
        sec = int(now)
        usec = int((now - sec) * 1_000_000)
        capped = raw_packet[:PCAP_SNAPLEN]
        pkt_hdr = struct.pack("<IIII", sec, usec, len(capped), len(raw_packet))
        jsonl_line = (json.dumps(parsed_record, sort_keys=True) + "\n").encode("utf-8")
        entry_size = len(pkt_hdr) + len(capped) + len(jsonl_line)

        if self._pcap_fh is None or (self._cur_seg_bytes + entry_size > self.segment_bytes and self._cur_seg_bytes > len(_PCAP_GLOBAL_HEADER)):
            self._open_new_segment()

        assert self._pcap_fh is not None and self._jsonl_fh is not None
        self._pcap_fh.write(pkt_hdr)
        self._pcap_fh.write(capped)
        self._pcap_fh.flush()

        self._jsonl_fh.write(jsonl_line.decode("utf-8"))
        self._jsonl_fh.flush()

        self._cur_seg_bytes += entry_size
        self.trim_to_budget()

    def _ring_files(self) -> List[Path]:
        if not self.out_dir.is_dir():
            return []
        files = [
            p
            for p in self.out_dir.iterdir()
            if p.is_file()
            and p.name.startswith(f"{self.prefix}_")
            and p.suffix in (".pcap", ".jsonl")
        ]
        # Sort oldest-first by (mtime, name)
        files.sort(key=lambda p: (p.stat().st_mtime, p.name))
        return files

    def total_ring_bytes(self) -> int:
        total = 0
        for p in self._ring_files():
            try:
                total += p.stat().st_size
            except OSError:
                pass
        return total

    def trim_to_budget(self) -> int:
        """Delete oldest closed ring artifacts until total ring bytes <= ``self.max_bytes``."""
        active = {p for p in (self._pcap_path, self._jsonl_path) if p is not None}
        files = self._ring_files()
        total = 0
        sizes: List[Tuple[Path, int]] = []
        for p in files:
            try:
                sz = p.stat().st_size
            except OSError:
                continue
            sizes.append((p, sz))
            total += sz

        for p, sz in sizes:
            if total <= self.max_bytes:
                break
            if p in active:
                continue
            try:
                p.unlink()
                total -= sz
                self._evicted_files.append(p.name)
            except OSError:
                pass
        return total

    def close(self) -> None:
        if self._pcap_fh is not None:
            try:
                self._pcap_fh.flush()
                self._pcap_fh.close()
            except OSError:
                pass
            self._pcap_fh = None
        if self._jsonl_fh is not None:
            try:
                self._jsonl_fh.flush()
                self._jsonl_fh.close()
            except OSError:
                pass
            self._jsonl_fh = None

    @property
    def evicted_files(self) -> List[str]:
        return list(self._evicted_files)


def _iter_af_packet_socket(
    interface: str,
    duration_sec: float,
    stop_event: Optional[threading.Event] = None,
) -> Iterable[Tuple[float, bytes]]:  # pragma: no cover - requires CAP_NET_RAW on Linux device
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(ETH_P_ALL))
    try:
        sock.bind((interface, 0))
        sock.setblocking(False)
        deadline = time.monotonic() + duration_sec
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                break
            remaining = max(0.0, deadline - time.monotonic())
            readable, _, _ = select.select([sock], [], [], min(0.5, remaining))
            if not readable:
                continue
            try:
                raw = sock.recv(65535)
            except BlockingIOError:
                continue
            if raw:
                yield (time.time(), raw)
    finally:
        try:
            sock.close()
        except OSError:
            pass


def capture_monitor_frames(
    interface: str = DEFAULT_INTERFACE,
    duration_sec: float = DEFAULT_DURATION_SEC,
    out_dir: Path = DEFAULT_OUT_DIR,
    max_ring_bytes: int = RING_CAP_BYTES,
    segment_bytes: int = DEFAULT_SEGMENT_BYTES,
    rss_budget_mb: float = RSS_BUDGET_MB,
    stop_event: Optional[threading.Event] = None,
    packet_source: Optional[Iterable[Tuple[float, bytes]]] = None,
    proc_root: str = "/proc",
) -> Dict[str, Any]:
    """Capture raw radiotap + 802.11 frames into a capped PCAP + JSONL ring.

    Enforces hard duration cap (<= 300s), 50 MB ring budget, and 350 MB combined RSS ceiling.
    """
    clamped_duration = min(max(0.1, float(duration_sec)), MAX_DURATION_SEC)
    t0 = time.monotonic()
    ring = PcapJsonlRing(
        out_dir=out_dir,
        max_bytes=max_ring_bytes,
        segment_bytes=segment_bytes,
    )

    packets_raw = 0
    radiotap_valid_packets = 0
    malformed_packets = 0
    beacons = 0
    probe_requests = 0
    probe_responses = 0
    deauths = 0
    disassocs = 0
    unique_bssids: set[str] = set()
    unique_probe_clients: set[str] = set()
    rssi_values: List[int] = []
    valid_rssi_probe_requests = 0
    peak_rss_mb, _ = measure_pipeline_rss_mb(proc_root=proc_root)
    rss_aborted = False
    error: Optional[str] = None
    last_rss_check = t0

    source = (
        packet_source
        if packet_source is not None
        else _iter_af_packet_socket(interface, clamped_duration, stop_event=stop_event)
    )

    try:
        for pkt_ts, raw_packet in source:
            if stop_event is not None and stop_event.is_set():
                break
            if time.monotonic() - t0 >= clamped_duration:
                break

            packets_raw += 1
            parsed = parse_radiotap_dot11_packet(raw_packet, ts=pkt_ts)
            if parsed is None:
                malformed_packets += 1
                continue

            radiotap_valid_packets += 1
            ring.write_packet(raw_packet, parsed, ts=pkt_ts)

            ftype = parsed["frame_type"]
            rssi = parsed.get("rssi_dbm")
            if isinstance(rssi, int):
                rssi_values.append(rssi)
            if parsed.get("bssid") and parsed["bssid"] != "ff:ff:ff:ff:ff:ff":
                unique_bssids.add(parsed["bssid"])

            if ftype == "beacon":
                beacons += 1
            elif ftype == "probe_req":
                probe_requests += 1
                if parsed.get("src_mac"):
                    unique_probe_clients.add(parsed["src_mac"])
                if isinstance(rssi, int) and MIN_VALID_RSSI_DBM <= rssi <= MAX_VALID_RSSI_DBM:
                    valid_rssi_probe_requests += 1
            elif ftype == "probe_resp":
                probe_responses += 1
            elif ftype == "deauth":
                deauths += 1
            elif ftype == "disassoc":
                disassocs += 1

            now_mono = time.monotonic()
            if now_mono - last_rss_check >= 2.0:
                last_rss_check = now_mono
                rss_now, _ = measure_pipeline_rss_mb(proc_root=proc_root)
                if rss_now > peak_rss_mb:
                    peak_rss_mb = rss_now
                if rss_now >= rss_budget_mb:
                    rss_aborted = True
                    error = f"aborted capture: combined RSS {rss_now} MB >= {rss_budget_mb} MB budget"
                    break
    except PermissionError as exc:
        error = f"AF_PACKET permission denied (root/CAP_NET_RAW required): {exc}"
    except OSError as exc:
        error = f"AF_PACKET capture error on {interface}: {exc}"
    finally:
        ring.close()

    rss_end, _ = measure_pipeline_rss_mb(proc_root=proc_root)
    if rss_end > peak_rss_mb:
        peak_rss_mb = rss_end

    elapsed = round(time.monotonic() - t0, 3)
    out_path = Path(out_dir)
    pcap_files = sorted(p.name for p in out_path.glob("wifi_mon_*.pcap")) if out_path.is_dir() else []
    jsonl_files = sorted(p.name for p in out_path.glob("wifi_mon_*.jsonl")) if out_path.is_dir() else []

    return {
        "ts": utc_iso(),
        "interface": interface,
        "duration_requested_sec": clamped_duration,
        "elapsed_sec": elapsed,
        "packets_raw": packets_raw,
        "radiotap_valid_packets": radiotap_valid_packets,
        "malformed_packets": malformed_packets,
        "frame_counts": {
            "beacon": beacons,
            "probe_req": probe_requests,
            "probe_resp": probe_responses,
            "deauth": deauths,
            "disassoc": disassocs,
        },
        "valid_rssi_probe_requests": valid_rssi_probe_requests,
        "unique_bssids": len(unique_bssids),
        "unique_probe_clients": len(unique_probe_clients),
        "rssi_min_dbm": min(rssi_values) if rssi_values else None,
        "rssi_max_dbm": max(rssi_values) if rssi_values else None,
        "pcap_files": pcap_files,
        "jsonl_files": jsonl_files,
        "ring_bytes": ring.total_ring_bytes(),
        "ring_cap_bytes": ring.max_bytes,
        "evicted_files": ring.evicted_files,
        "peak_rss_mb": round(peak_rss_mb, 2),
        "rss_budget_mb": rss_budget_mb,
        "rss_aborted": rss_aborted,
        "error": error,
    }
