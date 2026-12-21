"""Read-only upstream radio/sensor adapters and physical link weighting helpers.

Consolidated from ``deck/lab/rf_room_map.py`` into ``deck/lab/rfmap/`` so one
canonical 3D room-mapping engine consumes:
- ``wifi_motion_lab`` per-BSSID perturbation vectors (``bssid_vectors``)
- ``wifi_phy_probe`` SQLite (read-only ``mode=ro``) and JSONL PHY metadata
- Optional ``lte_phy_tap`` 0xB112 RSSI logs
- Optional ``rtl_sdr`` capture JSONL logs
- Optional ``sensor_probe`` stationary orientation & tilt guard

Guardrails:
- Strict ZERO-MOCK: Missing, empty, or stale upstream feeds cleanly return
  ``STANDBY`` with zero confidence boost; never fabricates observations or
  creates missing SQLite databases.
- OFFLINE-FIRST: Python 3 standard library only; zero outbound network calls.
"""

from __future__ import annotations

import collections
import datetime
import json
import math
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Deque, Dict, List, Mapping, Optional, Sequence, Set, Tuple, Union

try:
    from deck.lab.runtime import lab_runtime_path, load_json_opt
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = Path(__file__).resolve().parent.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    from runtime import lab_runtime_path, load_json_opt  # type: ignore

# Read-only upstream lab input paths (under /data/local/lab/)
DEFAULT_MOTION_STATE_FILE = str(lab_runtime_path("wifi_motion_lab", "wifi_motion_state.json"))
DEFAULT_MOTION_EVENTS_FILE = str(lab_runtime_path("wifi_motion_lab", "wifi_motion_events.jsonl"))
DEFAULT_PHY_DB_FILE = str(lab_runtime_path("wifi_phy_probe", "wifi_phy.db"))
DEFAULT_PHY_JSONL_FILE = str(lab_runtime_path("wifi_phy_probe", "wifi_phy.jsonl"))
DEFAULT_LTE_DIR = str(lab_runtime_path("lte_phy_tap", "phy_tap"))
DEFAULT_LTE_STATE_FILE = str(lab_runtime_path("lte_phy_tap", "lte_phy_tap_state.json"))
DEFAULT_RTL_DIR = str(lab_runtime_path("rtl_sdr"))
DEFAULT_SENSOR_STATE_FILE = str(lab_runtime_path("sensor_probe", "sensor_state.json"))
DEFAULT_SENSOR_JSONL_FILE = str(lab_runtime_path("sensor_probe", "sensor_fusion.jsonl"))

# Band & channel-width physical sensitivity weights
BAND_24GHZ = "2.4 GHz"
BAND_5GHZ = "5 GHz"

BAND_WEIGHT_5GHZ = 1.35
BAND_WEIGHT_24GHZ = 1.00
BAND_WEIGHT_UNKNOWN = 0.85

WIDTH_WEIGHTS_MHZ: Dict[int, float] = {
    20: 1.00,
    40: 1.10,
    80: 1.20,
    160: 1.25,
}

# Adapter defaults
DEFAULT_WINDOW_S = 30.0
DEFAULT_MAX_AGE_S = 60.0
DEFAULT_MAX_TILT_DELTA_DEG = 8.0
DEFAULT_LTE_VAR_THRESHOLD = 1.5
DEFAULT_RTL_VAR_THRESHOLD = 1.5

_WIDTH_NUM_RE = re.compile(r"(\d+)")


# ---------------------------------------------------------------------------
# Pure helper utilities & physical weighting
# ---------------------------------------------------------------------------


def _coerce_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _coerce_int(value: Any) -> Optional[int]:
    num = _coerce_float(value)
    if num is None:
        return None
    return int(round(num))


def classify_band(freq_mhz: Optional[int]) -> Optional[str]:
    """Classify Wi-Fi center frequency into ``2.4 GHz`` or ``5 GHz`` (or None)."""
    freq = _coerce_int(freq_mhz)
    if freq is None:
        return None
    if 2400 <= freq <= 2500:
        return BAND_24GHZ
    if 4900 <= freq <= 5900:
        return BAND_5GHZ
    return None


def parse_channel_width_mhz(width: Any) -> Optional[int]:
    """Parse channel width label (e.g. ``'80 MHz'``, ``'80+80 MHz'``, ``40``) into MHz."""
    if width is None or isinstance(width, bool):
        return None
    if isinstance(width, (int, float)):
        val = int(round(float(width)))
        return val if val in (20, 40, 80, 160) else None
    text = str(width).strip().lower()
    if not text:
        return None
    if "80+80" in text or "160" in text:
        return 160
    match = _WIDTH_NUM_RE.search(text)
    if not match:
        return None
    val = int(match.group(1))
    return val if val in (20, 40, 80, 160) else None


def compute_link_weight(band: Optional[str], channel_width: Any = None) -> float:
    """Compute physical band- and channel-width-weighted perturbation multiplier."""
    if band == BAND_5GHZ:
        band_w = BAND_WEIGHT_5GHZ
    elif band == BAND_24GHZ:
        band_w = BAND_WEIGHT_24GHZ
    else:
        band_w = BAND_WEIGHT_UNKNOWN

    width_mhz = parse_channel_width_mhz(channel_width)
    width_w = WIDTH_WEIGHTS_MHZ.get(width_mhz, 1.00) if width_mhz is not None else 1.00
    return round(band_w * width_w, 4)


def parse_ts_epoch(
    record: Mapping[str, Any],
    keys: Sequence[str] = ("ts_epoch", "rx_ts", "ts"),
) -> Optional[float]:
    """Extract a POSIX epoch timestamp from numeric or ISO-8601 fields."""
    for key in keys:
        if key not in record:
            continue
        raw = record.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)):
            val = float(raw)
            if math.isfinite(val):
                return val
            continue
        if isinstance(raw, str):
            text = raw.strip()
            if not text:
                continue
            try:
                return float(text)
            except ValueError:
                pass
            iso = text[:-1] + "+00:00" if text.endswith("Z") else text
            try:
                dt = datetime.datetime.fromisoformat(iso)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=datetime.timezone.utc)
                return dt.timestamp()
            except ValueError:
                continue
    return None


def _read_jsonl_tail(path: Union[str, Path], limit: int = 200) -> List[Dict[str, Any]]:
    """Read up to ``limit`` trailing valid JSON objects from a JSONL file."""
    path_str = str(path) if path else ""
    if limit <= 0 or not path_str or not os.path.isfile(path_str):
        return []
    buf: Deque[Dict[str, Any]] = collections.deque(maxlen=limit)
    try:
        with open(path_str, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                text = line.strip()
                if not text:
                    continue
                try:
                    obj = json.loads(text)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    buf.append(obj)
    except OSError:
        return []
    return list(buf)


def _sample_mean_var(values: Sequence[float]) -> Tuple[float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    mean = sum(values) / n
    if n < 2:
        return mean, 0.0
    var = sum((x - mean) ** 2 for x in values) / (n - 1)
    return mean, var


def _extract_vectors_from_motion_record(rec: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """Normalize per-BSSID vector rows from a wifi_motion_lab state or event record."""
    raw_vecs = rec.get("bssid_vectors")
    out: List[Dict[str, Any]] = []
    if isinstance(raw_vecs, list) and raw_vecs:
        for item in raw_vecs:
            if not isinstance(item, Mapping):
                continue
            bssid = item.get("bssid")
            rssi = _coerce_float(item.get("rssi_dbm"))
            if not isinstance(bssid, str) or not bssid.strip() or rssi is None:
                continue
            freq_mhz = _coerce_int(
                item.get("freq_mhz")
                if "freq_mhz" in item
                else (item.get("frequency_mhz") if "frequency_mhz" in item else item.get("freq"))
            )
            out.append(
                {
                    "bssid": bssid.strip().lower(),
                    "freq_mhz": freq_mhz if (freq_mhz is not None and freq_mhz > 0) else None,
                    "rssi_dbm": rssi,
                    "ewma_dbm": _coerce_float(item.get("ewma_dbm")),
                    "short_var": _coerce_float(item.get("short_var")),
                    "z_score": _coerce_float(item.get("z_score")),
                }
            )
        return out

    # Backward-compatible single-BSSID fallback for older wifi_motion_lab logs
    bssid = rec.get("bssid")
    rssi = _coerce_float(rec.get("rssi_dbm"))
    if isinstance(bssid, str) and bssid.strip() and rssi is not None:
        freq_mhz = _coerce_int(
            rec.get("frequency_mhz")
            if "frequency_mhz" in rec
            else (rec.get("freq_mhz") if "freq_mhz" in rec else rec.get("freq"))
        )
        out.append(
            {
                "bssid": bssid.strip().lower(),
                "freq_mhz": freq_mhz if (freq_mhz is not None and freq_mhz > 0) else None,
                "rssi_dbm": rssi,
                "ewma_dbm": _coerce_float(rec.get("ewma_dbm")),
                "short_var": _coerce_float(rec.get("variance")),
                "z_score": _coerce_float(rec.get("z_score")),
            }
        )
    return out


# ---------------------------------------------------------------------------
# Read-only Wi-Fi lab input readers
# ---------------------------------------------------------------------------


def read_wifi_motion_observations(
    events_path: Optional[Union[str, Path]] = DEFAULT_MOTION_EVENTS_FILE,
    state_path: Optional[Union[str, Path]] = DEFAULT_MOTION_STATE_FILE,
    *,
    window_s: float = DEFAULT_WINDOW_S,
    now: Optional[float] = None,
    max_records: int = 200,
) -> Tuple[List[Dict[str, Any]], str]:
    """Read recent multi-BSSID observations from wifi_motion_lab JSONL/JSON files.

    Returns ``(observations, reason)`` where each observation has ``ts`` and
    ``bssid_vectors``. Returns ``([], reason)`` when absent or stale (ZERO-MOCK).
    """
    events_str = str(events_path) if events_path else ""
    state_str = str(state_path) if state_path else ""
    has_events = bool(events_str and os.path.isfile(events_str))
    has_state = bool(state_str and os.path.isfile(state_str))
    if not has_events and not has_state:
        return [], "WIFI_MOTION_INPUT_ABSENT"

    raw_records: List[Dict[str, Any]] = []
    if has_events:
        raw_records.extend(_read_jsonl_tail(events_str, limit=max_records))
    if has_state:
        state_obj = load_json_opt(state_str)
        if state_obj is not None:
            raw_records.append(state_obj)

    if not raw_records:
        return [], "WIFI_MOTION_EMPTY"

    parsed: List[Dict[str, Any]] = []
    seen_ts: Set[Tuple[float, int]] = set()
    for rec in raw_records:
        ts = parse_ts_epoch(rec, keys=("ts_epoch", "ts"))
        vecs = _extract_vectors_from_motion_record(rec)
        if ts is None or not vecs:
            continue
        key = (round(ts, 3), len(vecs))
        if key in seen_ts:
            continue
        seen_ts.add(key)
        parsed.append(
            {
                "ts": ts,
                "state": rec.get("state"),
                "sensing_mode": rec.get("sensing_mode"),
                "bssid_vectors": vecs,
            }
        )

    if not parsed:
        return [], "NO_LIVE_WIFI_VECTORS"

    parsed.sort(key=lambda item: item["ts"])
    ref_now = time.time() if now is None else float(now)
    cutoff = ref_now - max(1.0, float(window_s))
    recent = [obs for obs in parsed if obs["ts"] >= cutoff]
    if not recent:
        return [], "WIFI_MOTION_STALE"
    return recent, "OK"


def read_wifi_phy_metadata(
    db_path: Optional[Union[str, Path]] = DEFAULT_PHY_DB_FILE,
    jsonl_path: Optional[Union[str, Path]] = DEFAULT_PHY_JSONL_FILE,
) -> Tuple[Dict[str, Dict[str, Any]], str]:
    """Read latest per-BSSID PHY metadata from wifi_phy_probe SQLite/JSONL (read-only).

    Never creates a missing SQLite database. Returns ``(meta_by_bssid, status)``.
    """
    meta: Dict[str, Dict[str, Any]] = {}
    sources_read = 0
    db_str = str(db_path) if db_path else ""
    jsonl_str = str(jsonl_path) if jsonl_path else ""

    if db_str and os.path.isfile(db_str):
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(f"file:{db_str}?mode=ro", uri=True, timeout=2.0)
            cur = conn.execute(
                "SELECT ts, bssid, ssid, freq, rssi, noise, snr, width, "
                "ftm_responder, ftm_initiator FROM bss_phy ORDER BY ts ASC"
            )
            sources_read += 1
            for row in cur.fetchall():
                ts_val, bssid, ssid, freq, rssi, noise, snr, width, ftm_r, ftm_i = row
                if not isinstance(bssid, str) or not bssid.strip():
                    continue
                key = bssid.strip().lower()
                freq_int = _coerce_int(freq)
                width_str = str(width).strip() if width is not None and str(width).strip() else None
                meta[key] = {
                    "bssid": key,
                    "ssid": ssid,
                    "freq_mhz": freq_int if (freq_int is not None and freq_int > 0) else None,
                    "band": classify_band(freq_int),
                    "channel_width": width_str,
                    "width_mhz": parse_channel_width_mhz(width_str),
                    "rssi_dbm": _coerce_float(rssi),
                    "noise_dbm": _coerce_float(noise),
                    "snr_db": _coerce_float(snr),
                    "ftm_responder": None if ftm_r is None else bool(ftm_r),
                    "ftm_initiator": None if ftm_i is None else bool(ftm_i),
                    "ts": _coerce_float(ts_val),
                    "source": "wifi_phy_db",
                }
        except sqlite3.Error:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    if jsonl_str and os.path.isfile(jsonl_str):
        cycles = _read_jsonl_tail(jsonl_str, limit=100)
        if cycles:
            sources_read += 1
        for cycle in cycles:
            ts_val = parse_ts_epoch(cycle, keys=("ts", "ts_epoch"))
            bss_list = cycle.get("bss")
            if not isinstance(bss_list, list):
                continue
            for rec in bss_list:
                if not isinstance(rec, Mapping):
                    continue
                bssid = rec.get("bssid")
                if not isinstance(bssid, str) or not bssid.strip():
                    continue
                key = bssid.strip().lower()
                prev = meta.get(key)
                if prev is not None and prev.get("ts") is not None and ts_val is not None:
                    if float(ts_val) < float(prev["ts"]):
                        continue
                freq_int = _coerce_int(rec.get("freq"))
                raw_w = rec.get("width")
                width_str = str(raw_w).strip() if raw_w is not None and str(raw_w).strip() else None
                ftm_r = rec.get("ftm_responder")
                ftm_i = rec.get("ftm_initiator")
                meta[key] = {
                    "bssid": key,
                    "ssid": rec.get("ssid"),
                    "freq_mhz": freq_int if (freq_int is not None and freq_int > 0) else None,
                    "band": classify_band(freq_int),
                    "channel_width": width_str,
                    "width_mhz": parse_channel_width_mhz(width_str),
                    "rssi_dbm": _coerce_float(rec.get("rssi")),
                    "noise_dbm": _coerce_float(rec.get("noise")),
                    "snr_db": _coerce_float(rec.get("snr")),
                    "ftm_responder": None if ftm_r is None else bool(ftm_r),
                    "ftm_initiator": None if ftm_i is None else bool(ftm_i),
                    "ts": ts_val,
                    "source": "wifi_phy_jsonl",
                }

    if not meta:
        return {}, ("STANDBY_PHY_EMPTY" if sources_read > 0 else "STANDBY_PHY_ABSENT")
    return meta, "LIVE"


# ---------------------------------------------------------------------------
# Optional read-only multi-radio & orientation adapters
# ---------------------------------------------------------------------------


def read_lte_phy_adapter(
    lte_dir: Optional[Union[str, Path]] = DEFAULT_LTE_DIR,
    state_file: Optional[Union[str, Path]] = DEFAULT_LTE_STATE_FILE,
    *,
    now: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_AGE_S,
    var_threshold: float = DEFAULT_LTE_VAR_THRESHOLD,
) -> Dict[str, Any]:
    """Read-only adapter for ``deck/lab/lte_phy_tap.py`` 0xB112 RSSI logs.

    Cleanly reports ``STANDBY`` with zero confidence boost when absent or stale.
    """
    ref_now = time.time() if now is None else float(now)
    cutoff = ref_now - max(1.0, float(max_age_s))
    lte_dir_str = str(lte_dir) if lte_dir else ""
    state_str = str(state_file) if state_file else ""

    state_obj = load_json_opt(state_str) if state_str else None
    if state_obj is not None and str(state_obj.get("status", "")).upper() == "STANDBY":
        if not lte_dir_str or not os.path.isdir(lte_dir_str):
            return {
                "adapter": "lte_phy_tap",
                "status": "STANDBY",
                "reason": "LTE_PHY_TAP_STANDBY",
                "sample_count": 0,
                "rssi_mean_dbm": None,
                "rssi_var": None,
                "perturbed": False,
                "confidence_boost": 0.0,
            }

    if not lte_dir_str or not os.path.isdir(lte_dir_str):
        return {
            "adapter": "lte_phy_tap",
            "status": "STANDBY",
            "reason": "LTE_PHY_TAP_ABSENT",
            "sample_count": 0,
            "rssi_mean_dbm": None,
            "rssi_var": None,
            "perturbed": False,
            "confidence_boost": 0.0,
        }

    try:
        jsonl_files = sorted(
            os.path.join(lte_dir_str, f)
            for f in os.listdir(lte_dir_str)
            if f.endswith(".jsonl")
        )
    except OSError:
        jsonl_files = []

    if not jsonl_files:
        return {
            "adapter": "lte_phy_tap",
            "status": "STANDBY",
            "reason": "LTE_PHY_TAP_NO_LOGS",
            "sample_count": 0,
            "rssi_mean_dbm": None,
            "rssi_var": None,
            "perturbed": False,
            "confidence_boost": 0.0,
        }

    recent_rssis: List[float] = []
    for path in jsonl_files[-2:]:
        for rec in _read_jsonl_tail(path, limit=200):
            if rec.get("type") != "phy_0xb112" and rec.get("log_code") != "0xB112":
                continue
            ts = parse_ts_epoch(rec, keys=("rx_ts", "ts_epoch", "ts"))
            if ts is None or ts < cutoff:
                continue
            rssi = _coerce_float(rec.get("rssi_ant0_dbm"))
            if rssi is not None and -140.0 <= rssi <= -20.0:
                recent_rssis.append(rssi)

    if len(recent_rssis) < 2:
        return {
            "adapter": "lte_phy_tap",
            "status": "STANDBY",
            "reason": "LTE_PHY_TAP_STALE_OR_INSUFFICIENT",
            "sample_count": len(recent_rssis),
            "rssi_mean_dbm": round(recent_rssis[0], 3) if recent_rssis else None,
            "rssi_var": None,
            "perturbed": False,
            "confidence_boost": 0.0,
        }

    mean_rssi, var_rssi = _sample_mean_var(recent_rssis)
    perturbed = var_rssi >= float(var_threshold)
    boost = min(0.15, round(0.05 + 0.04 * (var_rssi / max(0.5, float(var_threshold))), 4)) if perturbed else 0.0
    return {
        "adapter": "lte_phy_tap",
        "status": "LIVE",
        "reason": "OK",
        "sample_count": len(recent_rssis),
        "rssi_mean_dbm": round(mean_rssi, 3),
        "rssi_var": round(var_rssi, 4),
        "perturbed": perturbed,
        "confidence_boost": boost,
    }


def read_rtl_sdr_adapter(
    rtl_dir: Optional[Union[str, Path]] = DEFAULT_RTL_DIR,
    *,
    now: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_AGE_S,
    var_threshold: float = DEFAULT_RTL_VAR_THRESHOLD,
) -> Dict[str, Any]:
    """Read-only adapter for ``deck/lab/rtl_sdr`` capture JSONL logs.

    Cleanly reports ``STANDBY`` with zero confidence boost when absent, in
    standby, or stale.
    """
    ref_now = time.time() if now is None else float(now)
    cutoff = ref_now - max(1.0, float(max_age_s))
    rtl_dir_str = str(rtl_dir) if rtl_dir else ""

    if not rtl_dir_str or not os.path.isdir(rtl_dir_str):
        return {
            "adapter": "rtl_sdr",
            "status": "STANDBY",
            "reason": "RTL_SDR_ABSENT",
            "sample_count": 0,
            "rssi_var": None,
            "perturbed": False,
            "confidence_boost": 0.0,
        }

    status_obj = load_json_opt(os.path.join(rtl_dir_str, "status.json"))
    if status_obj is not None and str(status_obj.get("state", "")).upper() == "STANDBY":
        return {
            "adapter": "rtl_sdr",
            "status": "STANDBY",
            "reason": str(status_obj.get("reason") or "RTL_SDR_STANDBY"),
            "sample_count": 0,
            "rssi_var": None,
            "perturbed": False,
            "confidence_boost": 0.0,
        }

    try:
        capture_files = sorted(
            os.path.join(rtl_dir_str, f)
            for f in os.listdir(rtl_dir_str)
            if f.startswith("capture_") and f.endswith(".jsonl")
        )
    except OSError:
        capture_files = []

    if not capture_files:
        return {
            "adapter": "rtl_sdr",
            "status": "STANDBY",
            "reason": "RTL_SDR_NO_CAPTURES",
            "sample_count": 0,
            "rssi_var": None,
            "perturbed": False,
            "confidence_boost": 0.0,
        }

    recent_rssis: List[float] = []
    frame_count = 0
    for path in capture_files[-2:]:
        for rec in _read_jsonl_tail(path, limit=200):
            ts = parse_ts_epoch(rec, keys=("ts_epoch", "ts"))
            if ts is None or ts < cutoff:
                continue
            frame_count += 1
            rssi = _coerce_float(rec.get("rssi"))
            if rssi is not None:
                recent_rssis.append(rssi)

    if frame_count == 0:
        return {
            "adapter": "rtl_sdr",
            "status": "STANDBY",
            "reason": "RTL_SDR_STALE",
            "sample_count": 0,
            "rssi_var": None,
            "perturbed": False,
            "confidence_boost": 0.0,
        }

    if len(recent_rssis) >= 2:
        _, var_rssi = _sample_mean_var(recent_rssis)
        perturbed = var_rssi >= float(var_threshold)
        boost = min(0.12, round(0.04 + 0.03 * (var_rssi / max(0.5, float(var_threshold))), 4)) if perturbed else 0.0
        return {
            "adapter": "rtl_sdr",
            "status": "LIVE",
            "reason": "OK",
            "sample_count": frame_count,
            "rssi_var": round(var_rssi, 4),
            "perturbed": perturbed,
            "confidence_boost": boost,
        }

    return {
        "adapter": "rtl_sdr",
        "status": "LIVE",
        "reason": "OK_NO_RSSI_METRIC",
        "sample_count": frame_count,
        "rssi_var": None,
        "perturbed": False,
        "confidence_boost": 0.0,
    }


def _angular_diff_deg(a: float, b: float) -> float:
    diff = (a - b + 180.0) % 360.0 - 180.0
    return abs(diff)


def read_sensor_orientation_adapter(
    state_file: Optional[Union[str, Path]] = DEFAULT_SENSOR_STATE_FILE,
    jsonl_file: Optional[Union[str, Path]] = DEFAULT_SENSOR_JSONL_FILE,
    *,
    baseline_orientation: Optional[Mapping[str, Any]] = None,
    now: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_AGE_S,
    max_tilt_delta_deg: float = DEFAULT_MAX_TILT_DELTA_DEG,
) -> Dict[str, Any]:
    """Read-only adapter for ``deck/lab/sensor_probe`` stationary orientation.

    Confirms whether the tablet remained stationary relative to the baseline
    orientation (boosting confidence when still, dampening/guarding when tilted).
    Cleanly reports ``STANDBY`` when absent, stale, or sensors lack live data.
    """
    ref_now = time.time() if now is None else float(now)
    cutoff = ref_now - max(1.0, float(max_age_s))
    state_str = str(state_file) if state_file else ""
    jsonl_str = str(jsonl_file) if jsonl_file else ""

    pitch: Optional[float] = None
    roll: Optional[float] = None
    heading: Optional[float] = None
    gravity: Optional[float] = None
    sample_ts: Optional[float] = None

    state_obj = load_json_opt(state_str) if state_str else None
    if state_obj is not None:
        ts_val = parse_ts_epoch(state_obj, keys=("ts", "ts_epoch"))
        orient = state_obj.get("orientation")
        if ts_val is not None and ts_val >= cutoff and isinstance(orient, Mapping):
            pitch = _coerce_float(orient.get("pitch_deg"))
            roll = _coerce_float(orient.get("roll_deg"))
            heading = _coerce_float(orient.get("heading_deg"))
            gravity = _coerce_float(orient.get("gravity_mps2"))
            sample_ts = ts_val

    recent_pitches: List[float] = []
    recent_rolls: List[float] = []
    if jsonl_str and os.path.isfile(jsonl_str):
        for rec in _read_jsonl_tail(jsonl_str, limit=50):
            ts_val = parse_ts_epoch(rec, keys=("ts", "ts_epoch"))
            if ts_val is None or ts_val < cutoff:
                continue
            p_val = _coerce_float(rec.get("pitch_deg"))
            r_val = _coerce_float(rec.get("roll_deg"))
            h_val = _coerce_float(rec.get("heading_deg"))
            g_val = _coerce_float(rec.get("gravity_mps2"))
            if p_val is not None:
                recent_pitches.append(p_val)
            if r_val is not None:
                recent_rolls.append(r_val)
            if sample_ts is None or ts_val >= sample_ts:
                if p_val is not None:
                    pitch = p_val
                if r_val is not None:
                    roll = r_val
                if h_val is not None:
                    heading = h_val
                if g_val is not None:
                    gravity = g_val
                sample_ts = ts_val

    if pitch is None or roll is None:
        reason = "SENSOR_PROBE_ABSENT"
        if (state_str and os.path.isfile(state_str)) or (jsonl_str and os.path.isfile(jsonl_str)):
            reason = "SENSOR_PROBE_STANDBY_OR_STALE"
        return {
            "adapter": "sensor_probe",
            "status": "STANDBY",
            "reason": reason,
            "stationary": None,
            "tilt_delta_deg": None,
            "orientation": None,
            "confidence_boost": 0.0,
        }

    tilt_delta: float = 0.0
    if isinstance(baseline_orientation, Mapping):
        base_p = _coerce_float(baseline_orientation.get("pitch_deg"))
        base_r = _coerce_float(baseline_orientation.get("roll_deg"))
        deltas: List[float] = []
        if base_p is not None:
            deltas.append(abs(pitch - base_p))
        if base_r is not None:
            deltas.append(abs(roll - base_r))
        base_h = _coerce_float(baseline_orientation.get("heading_deg"))
        if base_h is not None and heading is not None:
            deltas.append(_angular_diff_deg(heading, base_h))
        if deltas:
            tilt_delta = max(deltas)
    elif len(recent_pitches) >= 2 and len(recent_rolls) >= 2:
        tilt_delta = max(
            max(recent_pitches) - min(recent_pitches),
            max(recent_rolls) - min(recent_rolls),
        )

    stationary = tilt_delta <= float(max_tilt_delta_deg)
    boost = 0.08 if stationary else -0.25
    return {
        "adapter": "sensor_probe",
        "status": "LIVE",
        "reason": "STATIONARY_CONFIRMED" if stationary else "DEVICE_ORIENTATION_SHIFTED",
        "stationary": stationary,
        "tilt_delta_deg": round(tilt_delta, 3),
        "orientation": {
            "pitch_deg": round(pitch, 3),
            "roll_deg": round(roll, 3),
            "heading_deg": round(heading, 3) if heading is not None else None,
            "gravity_mps2": round(gravity, 4) if gravity is not None else None,
        },
        "confidence_boost": boost,
    }


# ---------------------------------------------------------------------------
# Bridges from wifi_motion_lab observations to rfmap scorer/calibration inputs
# ---------------------------------------------------------------------------


def motion_observations_to_live_snapshot(
    observations: Sequence[Mapping[str, Any]],
    *,
    phy_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None,
) -> Tuple[Optional[Dict[str, Dict[str, Any]]], Optional[float]]:
    """Convert recent ``wifi_motion_lab`` observations into an rfmap live snapshot.

    Aggregates per-BSSID latest RSSI, variance (preferring ``short_var`` when
    present or sample variance across the observation window), and PHY band /
    channel-width metadata.
    """
    if not observations:
        return None, None

    phy = phy_metadata or {}
    rssis_by_bssid: Dict[str, List[float]] = collections.defaultdict(list)
    latest_by_bssid: Dict[str, Dict[str, Any]] = {}
    latest_ts: Optional[float] = None

    for obs in observations:
        if not isinstance(obs, Mapping):
            continue
        ts_val = _coerce_float(obs.get("ts"))
        if ts_val is not None and (latest_ts is None or ts_val > latest_ts):
            latest_ts = ts_val
        vecs = obs.get("bssid_vectors")
        if not isinstance(vecs, list):
            continue
        for item in vecs:
            if not isinstance(item, Mapping):
                continue
            bssid = item.get("bssid")
            rssi = _coerce_float(item.get("rssi_dbm"))
            if not isinstance(bssid, str) or not bssid.strip() or rssi is None:
                continue
            key = bssid.strip().lower()
            rssis_by_bssid[key].append(rssi)
            latest_by_bssid[key] = dict(item)

    if not latest_by_bssid:
        return None, latest_ts

    snapshot: Dict[str, Dict[str, Any]] = {}
    for bssid, latest in sorted(latest_by_bssid.items()):
        vals = rssis_by_bssid[bssid]
        short_var = _coerce_float(latest.get("short_var"))
        if short_var is not None and short_var >= 0.0:
            var_val = short_var
        elif len(vals) >= 2:
            _, var_val = _sample_mean_var(vals)
        else:
            var_val = 0.0

        phy_rec = phy.get(bssid, {})
        freq_mhz = _coerce_int(latest.get("freq_mhz")) or _coerce_int(phy_rec.get("freq_mhz"))
        band = phy_rec.get("band") or classify_band(freq_mhz)
        channel_width = phy_rec.get("channel_width")
        width_mhz = phy_rec.get("width_mhz") or parse_channel_width_mhz(channel_width)

        entry: Dict[str, Any] = {
            "rssi_dbm": float(latest["rssi_dbm"]),
            "variance_dbm2": round(max(0.0, float(var_val)), 6),
        }
        if freq_mhz is not None and freq_mhz > 0:
            entry["freq_mhz"] = freq_mhz
        if band is not None:
            entry["band"] = band
        if channel_width is not None:
            entry["channel_width"] = channel_width
        if width_mhz is not None:
            entry["width_mhz"] = width_mhz
        snapshot[bssid] = entry

    return snapshot, latest_ts


def motion_observations_to_calibration_frames(
    observations: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """Convert ``wifi_motion_lab`` observations into rfmap calibration frames."""
    frames: List[Dict[str, Any]] = []
    for obs in observations:
        if not isinstance(obs, Mapping):
            continue
        vecs = obs.get("bssid_vectors")
        if not isinstance(vecs, list) or not vecs:
            continue
        bssids: Dict[str, Dict[str, Any]] = {}
        for item in vecs:
            if not isinstance(item, Mapping):
                continue
            bssid = item.get("bssid")
            rssi = _coerce_float(item.get("rssi_dbm"))
            if not isinstance(bssid, str) or not bssid.strip() or rssi is None:
                continue
            key = bssid.strip().lower()
            entry: Dict[str, Any] = {"rssi_dbm": rssi}
            freq_mhz = _coerce_int(item.get("freq_mhz"))
            if freq_mhz is not None and freq_mhz > 0:
                entry["freq_mhz"] = freq_mhz
            bssids[key] = entry
        if bssids:
            frame: Dict[str, Any] = {"bssids": bssids}
            ts_val = _coerce_float(obs.get("ts"))
            if ts_val is not None:
                frame["ts"] = ts_val
            frames.append(frame)
    return frames
