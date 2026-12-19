"""Pure-Python BLE AD-type LTV parser, HCI LE Advertising Report decoder, and validators."""

from __future__ import annotations

import re
import struct
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import RSSI_MAX_DBM, RSSI_MIN_DBM
from .io_utils import utc_iso

HCI_EVENT_PKT = 0x04
HCI_EVT_LE_META = 0x3E
HCI_LE_SUBEVT_ADV_REPORT = 0x02
HCI_LE_SUBEVT_EXT_ADV_REPORT = 0x0D

ADDR_TYPE_NAMES = {
    0x00: "public",
    0x01: "random",
    0x02: "public_identity",
    0x03: "random_identity",
    0xFF: "anonymous",
}

AD_TYPE_NAMES = {
    0x01: "Flags",
    0x02: "Incomplete 16-bit UUIDs",
    0x03: "Complete 16-bit UUIDs",
    0x04: "Incomplete 32-bit UUIDs",
    0x05: "Complete 32-bit UUIDs",
    0x06: "Incomplete 128-bit UUIDs",
    0x07: "Complete 128-bit UUIDs",
    0x08: "Shortened Local Name",
    0x09: "Complete Local Name",
    0x0A: "Tx Power Level",
    0x16: "Service Data - 16-bit UUID",
    0x19: "Appearance",
    0x20: "Service Data - 32-bit UUID",
    0x21: "Service Data - 128-bit UUID",
    0xFF: "Manufacturer Specific Data",
}

_MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")


def normalize_mac(mac: str) -> Optional[str]:
    """Normalize a BLE MAC address to uppercase colon-separated format, or return None."""
    cleaned = mac.strip().upper().replace("-", ":")
    if _MAC_RE.match(cleaned):
        return cleaned
    return None


def format_le_mac(raw_6bytes: bytes) -> str:
    """Convert 6 little-endian HCI address bytes to ``AA:BB:CC:DD:EE:FF``."""
    if len(raw_6bytes) != 6:
        raise ValueError("HCI MAC address must be exactly 6 bytes")
    return ":".join(f"{b:02X}" for b in reversed(raw_6bytes))


def parse_ad_structures(payload: bytes) -> Tuple[List[Dict[str, Any]], bool]:
    """Parse BLE Advertising Data (LTV) structures per Core Spec Vol 3 Part C Sec 11.

    Returns ``(ad_structures, valid)`` where ``valid`` is False if a structure
    length extends beyond the payload boundary.
    """
    structures: List[Dict[str, Any]] = []
    idx = 0
    total = len(payload)
    valid = True

    while idx < total:
        length = payload[idx]
        idx += 1
        if length == 0:
            # Zero-length octet terminates advertising data (padding).
            break
        if idx + length > total:
            valid = False
            break
        ad_type = payload[idx]
        ad_data = payload[idx + 1 : idx + length]
        idx += length

        entry: Dict[str, Any] = {
            "type": f"0x{ad_type:02X}",
            "type_int": ad_type,
            "name": AD_TYPE_NAMES.get(ad_type, "Unknown"),
            "data_hex": ad_data.hex(),
        }
        if ad_type in (0x08, 0x09) and ad_data:
            entry["local_name"] = ad_data.decode("utf-8", errors="replace")
        elif ad_type == 0xFF and len(ad_data) >= 2:
            company_id = struct.unpack("<H", ad_data[:2])[0]
            entry["company_id"] = f"0x{company_id:04X}"
        elif ad_type == 0x0A and len(ad_data) == 1:
            entry["tx_power_dbm"] = struct.unpack("<b", ad_data)[0]

        structures.append(entry)

    return structures, valid


def make_adv_record(
    *,
    mac: str,
    rssi: Optional[int],
    raw_ad: bytes,
    backend: str,
    addr_type: str = "unknown",
    event_type: Optional[int] = None,
    ts: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """Construct a normalized passive BLE advertisement record."""
    norm_mac = normalize_mac(mac)
    if norm_mac is None:
        return None
    now = time.time() if ts is None else float(ts)
    ad_structures, ad_valid = parse_ad_structures(raw_ad)
    record: Dict[str, Any] = {
        "ts": round(now, 6),
        "ts_iso": utc_iso(now),
        "mac": norm_mac,
        "addr_type": addr_type,
        "rssi": rssi,
        "ad_types": ad_structures,
        "ad_valid": ad_valid,
        "raw_ad_hex": raw_ad.hex(),
        "backend": backend,
    }
    if event_type is not None:
        record["event_type"] = event_type
    return record


def parse_hci_le_adv_packet(
    packet: bytes,
    *,
    backend: str = "linux_hci",
    ts: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Decode an HCI Event packet (with or without H4 ``0x04`` prefix) into adv records.

    Supports:
    - Subevent ``0x02`` (LE Advertising Report)
    - Subevent ``0x0D`` (LE Extended Advertising Report)
    """
    if not packet:
        return []

    offset = 0
    if packet[0] == HCI_EVENT_PKT:
        offset = 1
    if len(packet) < offset + 3:
        return []

    evt_code = packet[offset]
    param_len = packet[offset + 1]
    if evt_code != HCI_EVT_LE_META:
        return []

    params = packet[offset + 2 : offset + 2 + param_len]
    if len(params) < 2:
        return []

    subevent = params[0]
    num_reports = params[1]
    pos = 2
    records: List[Dict[str, Any]] = []

    if subevent == HCI_LE_SUBEVT_ADV_REPORT:
        for _ in range(num_reports):
            if pos + 9 > len(params):
                break
            event_type = params[pos]
            addr_type_id = params[pos + 1]
            addr_raw = params[pos + 2 : pos + 8]
            data_len = params[pos + 8]
            pos += 9
            if pos + data_len + 1 > len(params):
                break
            raw_ad = params[pos : pos + data_len]
            rssi_raw = struct.unpack("<b", params[pos + data_len : pos + data_len + 1])[0]
            pos += data_len + 1

            rssi = None if rssi_raw == 127 else int(rssi_raw)
            rec = make_adv_record(
                mac=format_le_mac(addr_raw),
                rssi=rssi,
                raw_ad=raw_ad,
                backend=backend,
                addr_type=ADDR_TYPE_NAMES.get(addr_type_id, f"0x{addr_type_id:02X}"),
                event_type=event_type,
                ts=ts,
            )
            if rec is not None:
                records.append(rec)

    elif subevent == HCI_LE_SUBEVT_EXT_ADV_REPORT:
        for _ in range(num_reports):
            if pos + 24 > len(params):
                break
            event_type = struct.unpack("<H", params[pos : pos + 2])[0]
            addr_type_id = params[pos + 2]
            addr_raw = params[pos + 3 : pos + 9]
            rssi_raw = struct.unpack("<b", params[pos + 13 : pos + 14])[0]
            data_len = params[pos + 23]
            pos += 24
            if pos + data_len > len(params):
                break
            raw_ad = params[pos : pos + data_len]
            pos += data_len

            rssi = None if rssi_raw == 127 else int(rssi_raw)
            rec = make_adv_record(
                mac=format_le_mac(addr_raw),
                rssi=rssi,
                raw_ad=raw_ad,
                backend=backend,
                addr_type=ADDR_TYPE_NAMES.get(addr_type_id, f"0x{addr_type_id:02X}"),
                event_type=event_type,
                ts=ts,
            )
            if rec is not None:
                records.append(rec)

    return records


class BtmonTextParser:
    """Stateful line-by-line parser for passive ``btmon`` LE Advertising Report output."""

    _HDR_RE = re.compile(r"LE (Extended )?Advertising Report", re.IGNORECASE)
    _ADDR_RE = re.compile(
        r"Address:\s*([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\s*(?:\(([^)]+)\))?"
    )
    _RSSI_RE = re.compile(r"RSSI:\s*(-?\d+)\s*dBm")
    _DATA_RE = re.compile(r"Data(?:\s+length)?:\s*([0-9A-Fa-f ]+)")

    def __init__(self, backend: str = "linux_hci") -> None:
        self.backend = backend
        self._in_report = False
        self._mac: Optional[str] = None
        self._addr_type: str = "unknown"
        self._rssi: Optional[int] = None
        self._raw_ad: bytearray = bytearray()

    def _flush(self, ts: Optional[float] = None) -> Optional[Dict[str, Any]]:
        if not self._in_report or not self._mac:
            self._reset()
            return None
        rec = make_adv_record(
            mac=self._mac,
            rssi=self._rssi,
            raw_ad=bytes(self._raw_ad),
            backend=self.backend,
            addr_type=self._addr_type,
            ts=ts,
        )
        self._reset()
        return rec

    def _reset(self) -> None:
        self._in_report = False
        self._mac = None
        self._addr_type = "unknown"
        self._rssi = None
        self._raw_ad = bytearray()

    def feed_line(self, line: str, ts: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Feed one line of ``btmon`` stdout; returns a record when a report completes."""
        stripped = line.strip()
        if self._HDR_RE.search(stripped):
            prev = self._flush(ts=ts)
            self._in_report = True
            return prev

        if not self._in_report:
            return None

        if stripped.startswith(">") or stripped.startswith("<"):
            return self._flush(ts=ts)

        m_addr = self._ADDR_RE.search(stripped)
        if m_addr:
            self._mac = m_addr.group(1).upper()
            if m_addr.group(2):
                self._addr_type = m_addr.group(2).strip().lower()
            return None

        m_rssi = self._RSSI_RE.search(stripped)
        if m_rssi:
            self._rssi = int(m_rssi.group(1))
            return self._flush(ts=ts)

        m_data = self._DATA_RE.search(stripped)
        if m_data:
            hex_str = m_data.group(1).replace(" ", "").strip()
            if len(hex_str) >= 2 and len(hex_str) % 2 == 0:
                try:
                    self._raw_ad.extend(bytes.fromhex(hex_str))
                except ValueError:
                    pass
        return None

    def flush(self, ts: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Flush any buffered report at EOF."""
        return self._flush(ts=ts)


def parse_dumpsys_bluetooth_state(text: str) -> Dict[str, Any]:
    """Extract read-only Bluetooth adapter state from ``dumpsys bluetooth_manager`` output."""
    enabled: Optional[bool] = None
    state_name: Optional[str] = None
    address: Optional[str] = None

    for line in text.splitlines():
        s = line.strip()
        if s.startswith("enabled:"):
            val = s.split(":", 1)[1].strip().lower()
            if val in ("true", "1", "yes"):
                enabled = True
            elif val in ("false", "0", "no"):
                enabled = False
        elif s.startswith("state:"):
            state_name = s.split(":", 1)[1].strip()
        elif s.startswith("address:"):
            cand = normalize_mac(s.split(":", 1)[1].strip())
            if cand:
                address = cand

    return {
        "enabled": enabled,
        "state": state_name,
        "address": address,
    }


def is_valid_real_signal_frame(record: Mapping[str, Any]) -> Tuple[bool, str]:
    """Validate a captured advertisement against real-signal acceptance criteria."""
    mac = record.get("mac")
    if not isinstance(mac, str) or normalize_mac(mac) is None:
        return False, "invalid_mac"

    rssi = record.get("rssi")
    if not isinstance(rssi, int) or not (RSSI_MIN_DBM <= rssi <= RSSI_MAX_DBM):
        return False, f"rssi_out_of_range({rssi})"

    ad_types = record.get("ad_types")
    if not isinstance(ad_types, list) or len(ad_types) == 0:
        return False, "missing_ad_types"

    if record.get("ad_valid") is False:
        return False, "malformed_ad_payload"

    for item in ad_types:
        if not isinstance(item, Mapping) or "type" not in item or "data_hex" not in item:
            return False, "invalid_ad_entry"

    return True, "ok"
