#!/usr/bin/env python3
"""Isolated stationary multi-BSSID spatial perturbation & room-zone occupancy engine.

Consumes per-BSSID perturbation vectors emitted by ``deck/lab/wifi_motion_lab.py``
and per-BSS PHY metadata from ``deck/lab/wifi_phy_probe.py`` under
``/data/local/lab/``, with optional read-only multi-radio fusion adapters for
``lte_phy_tap``, ``rtl_sdr``, and ``sensor_probe`` stationary orientation.

Operating guarantees:
- ZERO-MOCK: Every baseline, perturbation score, correlation coefficient, sector,
  and occupancy zone is derived strictly from live observed lab inputs. Missing,
  empty, or stale inputs report explicit ``STANDBY`` with null/empty metrics.
- OFFLINE-FIRST: Python 3 standard library only; zero external network calls.
- SELF-HEALING: Bounded JSONL rotation, atomic JSON state snapshots, read-only
  SQLite inspection, and clean recovery from missing or rotated input logs.
- LAB-ISOLATED: Persists baselines, state, events, and lockfiles exclusively
  under ``/data/local/lab/rf_room_map/`` via ``deck/lab/runtime.py``. Never
  touches production ``rf.db``, ``deck_watchdog.sh``, or port 8400.
"""

from __future__ import annotations

import argparse
import collections
import datetime
import json
import math
import os
import re
import signal
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Mapping, Optional, Sequence, Set, Tuple

try:
    from deck.brand import (
        add_banner_args,
        print_banner as print_brand_banner,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _deck_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _deck_dir not in sys.path:
        sys.path.insert(0, _deck_dir)
    from brand import (  # type: ignore
        add_banner_args,
        print_banner as print_brand_banner,
    )

try:
    from deck.lab.runtime import (
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        EVENT_LOG_DEGRADED,
        EVENT_LOG_OK,
        JsonlAppendResult,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_dir,
        lab_runtime_path,
        load_json_opt,
        utc_iso,
        write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from runtime import (  # type: ignore
        DEFAULT_JSONL_BACKUPS,
        DEFAULT_MAX_JSONL_BYTES,
        EVENT_LOG_DEGRADED,
        EVENT_LOG_OK,
        JsonlAppendResult,
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_dir,
        lab_runtime_path,
        load_json_opt,
        utc_iso,
        write_json_atomic,
    )

try:
    from deck.lab.validation import (
        argparse_bounded_float,
        argparse_positive_float,
        parse_non_negative_float,
        require_bounded_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from validation import (  # type: ignore
        argparse_bounded_float,
        argparse_positive_float,
        parse_non_negative_float,
        require_bounded_float,
        require_int,
        require_non_negative_float,
        require_positive_float,
    )

# Isolated lab output paths (all under /data/local/lab/rf_room_map/)
DEFAULT_LAB_DIR = str(lab_runtime_dir("rf_room_map"))
DEFAULT_BASELINE_FILE = str(lab_runtime_path("rf_room_map", "room_baseline.json"))
DEFAULT_STATE_FILE = str(lab_runtime_path("rf_room_map", "room_map_state.json"))
DEFAULT_EVENTS_FILE = str(lab_runtime_path("rf_room_map", "room_map_events.jsonl"))
DEFAULT_LOCKFILE = str(lab_runtime_path("rf_room_map", "rf_room_map.lock"))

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

# Occupancy zone classifications
ZONE_STANDBY = "STANDBY"
ZONE_EMPTY = "EMPTY"
ZONE_LOCALIZED_SECTOR = "LOCALIZED_SECTOR"
ZONE_MULTI_SECTOR_TRANSIT = "MULTI_SECTOR_TRANSIT"
ZONE_WHOLE_ROOM_HIGH_ACTIVITY = "WHOLE_ROOM_HIGH_ACTIVITY"

# Algorithm defaults
DEFAULT_WINDOW_S = 30.0
DEFAULT_CALIBRATION_WINDOW_S = 30.0
DEFAULT_CALIBRATION_MIN_SAMPLES = 3
DEFAULT_CALIBRATION_POLL_INTERVAL_S = 1.0
DEFAULT_INTERVAL_S = 2.0
DEFAULT_BSSID_MAX_AGE_S = 6.0
DEFAULT_MAX_AGE_S = 60.0
DEFAULT_MIN_VAR_FLOOR = 0.25
DEFAULT_MIN_STD_FLOOR = 0.5
DEFAULT_LINK_THRESHOLD = 1.5
DEFAULT_CORR_THRESHOLD = 0.55
DEFAULT_MIN_CORR_OVERLAP = 3
DEFAULT_MAX_TILT_DELTA_DEG = 8.0
DEFAULT_LTE_VAR_THRESHOLD = 1.5
DEFAULT_RTL_VAR_THRESHOLD = 1.5
DEFAULT_MAX_EVENTS_BYTES = DEFAULT_MAX_JSONL_BYTES
DEFAULT_BACKUP_COUNT = DEFAULT_JSONL_BACKUPS

_WIDTH_NUM_RE = re.compile(r"(\d+)")


# ---------------------------------------------------------------------------
# Pure helper utilities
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


DEFAULT_JSONL_WINDOW_CHUNK_BYTES = 8192
DEFAULT_JSONL_WINDOW_MAX_BYTES = 4 * 1024 * 1024  # 4 MiB safety cap
DEFAULT_JSONL_WINDOW_MAX_RECORDS = 20_000


def _read_single_jsonl_window_rev(
    path: str,
    cutoff: float,
    *,
    ts_keys: Sequence[str],
    chunk_size: int,
    max_bytes: int,
    max_records: int,
    out_rev: List[Dict[str, Any]],
) -> Tuple[bool, int, int]:
    """Scan one JSONL file backward from EOF until timestamps fall below ``cutoff``.

    Appends matching records in reverse chronological order to ``out_rev`` and
    returns ``(hit_older, bytes_read, records_added)``.
    """
    if max_bytes <= 0 or max_records <= 0 or not path or not os.path.isfile(path):
        return False, 0, 0

    bytes_read = 0
    records_added = 0
    hit_older = False
    carry = b""
    step = max(256, int(chunk_size))

    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            while pos > 0 and bytes_read < max_bytes and records_added < max_records:
                read_len = min(step, pos, max_bytes - bytes_read)
                pos -= read_len
                fh.seek(pos)
                chunk = fh.read(read_len)
                if not chunk:
                    break
                bytes_read += len(chunk)
                data = chunk + carry
                lines = data.split(b"\n")
                if pos > 0:
                    carry = lines[0]
                    complete_lines = lines[1:]
                else:
                    carry = b""
                    complete_lines = lines

                for raw_line in reversed(complete_lines):
                    text = raw_line.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        obj = json.loads(text)
                    except ValueError:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    ts_val = parse_ts_epoch(obj, keys=ts_keys)
                    if ts_val is None:
                        continue
                    if ts_val < cutoff:
                        hit_older = True
                        break
                    out_rev.append(obj)
                    records_added += 1
                    if records_added >= max_records:
                        break
                if hit_older:
                    break
    except OSError:
        return hit_older, bytes_read, records_added

    return hit_older, bytes_read, records_added


def _read_jsonl_window(
    path: str,
    cutoff: float,
    *,
    ts_keys: Sequence[str] = ("ts", "ts_epoch"),
    chunk_size: int = DEFAULT_JSONL_WINDOW_CHUNK_BYTES,
    max_bytes: int = DEFAULT_JSONL_WINDOW_MAX_BYTES,
    max_records: int = DEFAULT_JSONL_WINDOW_MAX_RECORDS,
    include_rotated_backup: bool = True,
    stats: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """Read all JSONL records with timestamp ``>= cutoff`` by scanning backward from EOF.

    If ``RotatingJsonlWriter`` rotated ``path`` mid-window and the active file
    does not yet contain a timestamp below ``cutoff``, also inspects ``path.1``
    within the remaining byte/record budget. Returns records in chronological order.
    """
    if not path or max_bytes <= 0 or max_records <= 0:
        if stats is not None:
            stats["hit_older"] = False
            stats["bytes_read"] = 0
            stats["records_added"] = 0
        return []

    collected_rev: List[Dict[str, Any]] = []
    hit_older = False
    bytes_read = 0
    records_added = 0
    if os.path.isfile(path):
        hit_older, bytes_read, records_added = _read_single_jsonl_window_rev(
            path,
            cutoff,
            ts_keys=ts_keys,
            chunk_size=chunk_size,
            max_bytes=max_bytes,
            max_records=max_records,
            out_rev=collected_rev,
        )

    if (
        include_rotated_backup
        and not hit_older
        and bytes_read < max_bytes
        and records_added < max_records
    ):
        backup_path = f"{path}.1"
        if os.path.isfile(backup_path):
            b_hit_older, b_bytes_read, b_records_added = _read_single_jsonl_window_rev(
                backup_path,
                cutoff,
                ts_keys=ts_keys,
                chunk_size=chunk_size,
                max_bytes=max_bytes - bytes_read,
                max_records=max_records - records_added,
                out_rev=collected_rev,
            )
            hit_older = hit_older or b_hit_older
            bytes_read += b_bytes_read
            records_added += b_records_added

    if stats is not None:
        stats["hit_older"] = hit_older
        stats["bytes_read"] = bytes_read
        stats["records_added"] = records_added

    collected_rev.reverse()
    return collected_rev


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

_WARMUP_REASONS = frozenset({"WARMUP", "AP_ROAM_WARMUP"})


def is_live_wifi_motion_observation(rec: Mapping[str, Any]) -> bool:
    """Return True if a wifi_motion_lab observation is eligible for live sensing.

    Rejects records where ``state`` is ``"STANDBY"``, ``reason`` is ``"WARMUP"``
    or ``"AP_ROAM_WARMUP"``, or ``warmup_complete`` is explicitly ``False``.
    Missing ``state``, ``reason``, or ``warmup_complete`` fields are allowed to
    preserve compatibility with minimal callers and legacy logs. Normal live
    records with ``roam_guard_active=True`` are accepted.
    """
    if not isinstance(rec, Mapping):
        return False
    state = rec.get("state")
    if isinstance(state, str) and state.strip().upper() == "STANDBY":
        return False
    reason = rec.get("reason")
    if isinstance(reason, str) and reason.strip().upper() in _WARMUP_REASONS:
        return False
    if rec.get("warmup_complete") is False:
        return False
    return True


def _slice_post_reset_live_observations(
    observations: Sequence[Mapping[str, Any]],
) -> List[Mapping[str, Any]]:
    """Return only live observations occurring strictly after the latest non-live reset boundary."""
    last_reset_idx = -1
    for idx, obs in enumerate(observations):
        if not is_live_wifi_motion_observation(obs):
            last_reset_idx = idx
    return list(observations[last_reset_idx + 1 :])


def _wifi_motion_standby_reason(rec: Mapping[str, Any]) -> str:
    """Return an explicit STANDBY reason code for a filtered wifi_motion_lab record."""
    if isinstance(rec, Mapping):
        reason = rec.get("reason")
        if isinstance(reason, str):
            norm = reason.strip().upper()
            if norm == "AP_ROAM_WARMUP":
                return "WIFI_MOTION_AP_ROAM_WARMUP"
            if norm == "WARMUP":
                return "WIFI_MOTION_WARMUP"
        if rec.get("warmup_complete") is False:
            return "WIFI_MOTION_WARMUP"
    return "WIFI_MOTION_STANDBY"


def read_wifi_motion_observations(
    events_path: Optional[str] = DEFAULT_MOTION_EVENTS_FILE,
    state_path: Optional[str] = DEFAULT_MOTION_STATE_FILE,
    *,
    window_s: float = DEFAULT_WINDOW_S,
    now: Optional[float] = None,
    max_records: int = DEFAULT_JSONL_WINDOW_MAX_RECORDS,
) -> Tuple[List[Dict[str, Any]], str]:
    """Read recent multi-BSSID observations from wifi_motion_lab JSONL/JSON files.

    Returns ``(observations, reason)`` where each observation has ``ts`` and
    ``bssid_vectors``. Returns ``([], reason)`` when absent, stale, or in
    upstream ``STANDBY`` / warmup (ZERO-MOCK).
    """
    valid_window_s = require_positive_float(window_s, "window_s")
    has_events = bool(
        events_path and (os.path.isfile(events_path) or os.path.isfile(f"{events_path}.1"))
    )
    has_state = bool(state_path and os.path.isfile(state_path))
    if not has_events and not has_state:
        return [], "WIFI_MOTION_INPUT_ABSENT"

    ref_now = time.time() if now is None else float(now)
    cutoff = ref_now - max(1.0, valid_window_s)

    event_records: List[Dict[str, Any]] = []
    events_hit_older = False
    if has_events and events_path:
        window_stats: Dict[str, Any] = {}
        event_records.extend(
            _read_jsonl_window(
                events_path,
                cutoff=cutoff,
                ts_keys=("ts_epoch", "ts"),
                max_records=max_records,
                stats=window_stats,
            )
        )
        events_hit_older = bool(window_stats.get("hit_older"))
    state_obj: Optional[Dict[str, Any]] = None
    if has_state and state_path:
        state_obj = load_json_opt(state_path)

    if not event_records and state_obj is None:
        if events_hit_older:
            return [], "WIFI_MOTION_STALE"
        return [], "WIFI_MOTION_EMPTY"

    # Process state_obj before embedded recent_observations and event_records so
    # richer fields (e.g. warmup_complete, reason) win timestamp deduplication
    # when multiple sources carry the same frame with equal BSSID vector counts.
    ordered_raw: List[Dict[str, Any]] = []
    if state_obj is not None:
        ordered_raw.append(state_obj)
        recent_obs = state_obj.get("recent_observations")
        if isinstance(recent_obs, list):
            for item in recent_obs:
                if isinstance(item, dict):
                    ordered_raw.append(item)
    ordered_raw.extend(event_records)

    parsed_by_ts: Dict[float, Dict[str, Any]] = {}
    has_fresh_raw_record = False
    newest_fresh_record: Optional[Tuple[float, Mapping[str, Any]]] = None
    latest_non_live_ts: Optional[float] = None
    latest_non_live_rec: Optional[Mapping[str, Any]] = None
    for rec in ordered_raw:
        ts = parse_ts_epoch(rec, keys=("ts_epoch", "ts"))
        if ts is not None and ts >= cutoff:
            has_fresh_raw_record = True
            is_live_rec = is_live_wifi_motion_observation(rec)
            if (
                newest_fresh_record is None
                or ts > newest_fresh_record[0]
                or (
                    ts == newest_fresh_record[0]
                    and is_live_wifi_motion_observation(newest_fresh_record[1])
                    and not is_live_rec
                )
            ):
                newest_fresh_record = (ts, rec)
            if not is_live_rec and (latest_non_live_ts is None or ts > latest_non_live_ts):
                latest_non_live_ts = ts
                latest_non_live_rec = rec
        vecs = _extract_vectors_from_motion_record(rec)
        if ts is None or not vecs:
            continue
        ts_key = round(ts, 3)
        existing = parsed_by_ts.get(ts_key)
        if existing is not None and len(existing["bssid_vectors"]) >= len(vecs):
            continue
        obs: Dict[str, Any] = {
            "ts": ts,
            "state": rec.get("state"),
            "reason": rec.get("reason"),
            "sensing_mode": rec.get("sensing_mode"),
            "bssid_vectors": vecs,
        }
        if "warmup_complete" in rec:
            obs["warmup_complete"] = rec.get("warmup_complete")
        parsed_by_ts[ts_key] = obs

    parsed = list(parsed_by_ts.values())

    if not parsed:
        if newest_fresh_record is not None and not is_live_wifi_motion_observation(newest_fresh_record[1]):
            return [], _wifi_motion_standby_reason(newest_fresh_record[1])
        if events_hit_older and not has_fresh_raw_record:
            return [], "WIFI_MOTION_STALE"
        return [], "NO_LIVE_WIFI_VECTORS"

    parsed.sort(key=lambda item: item["ts"])
    recent = [obs for obs in parsed if obs["ts"] >= cutoff]
    if not recent:
        if newest_fresh_record is not None and not is_live_wifi_motion_observation(newest_fresh_record[1]):
            return [], _wifi_motion_standby_reason(newest_fresh_record[1])
        return [], "WIFI_MOTION_STALE"

    if (
        newest_fresh_record is not None
        and newest_fresh_record[0] >= recent[-1]["ts"]
        and not is_live_wifi_motion_observation(newest_fresh_record[1])
    ):
        return [], _wifi_motion_standby_reason(newest_fresh_record[1])

    if not is_live_wifi_motion_observation(recent[-1]):
        return [], _wifi_motion_standby_reason(recent[-1])

    if latest_non_live_ts is not None:
        live_recent = [obs for obs in recent if obs["ts"] > latest_non_live_ts]
        if not live_recent:
            return [], _wifi_motion_standby_reason(
                latest_non_live_rec if latest_non_live_rec is not None else recent[-1]
            )
        return live_recent, "OK"

    return recent, "OK"


_PHY_DB_RECENT_QUERY = (
    "SELECT MAX(ts) AS ts, bssid, ssid, freq, rssi, noise, snr, width, "
    "ftm_responder, ftm_initiator "
    "FROM bss_phy "
    "WHERE ts >= ? "
    "GROUP BY bssid"
)


def read_wifi_phy_metadata(
    db_path: Optional[str] = DEFAULT_PHY_DB_FILE,
    jsonl_path: Optional[str] = DEFAULT_PHY_JSONL_FILE,
    *,
    now: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_AGE_S,
) -> Tuple[Dict[str, Dict[str, Any]], str]:
    """Read latest per-BSSID PHY metadata from wifi_phy_probe SQLite/JSONL (read-only).

    Never creates a missing SQLite database. Returns ``(meta_by_bssid, status)``.
    """
    valid_max_age_s = require_positive_float(max_age_s, "max_age_s")
    meta: Dict[str, Dict[str, Any]] = {}
    sources_read = 0
    ref_now = time.time() if now is None else float(now)
    cutoff = ref_now - max(1.0, valid_max_age_s)

    if db_path and os.path.isfile(db_path):
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            sources_read += 1
            cur = conn.execute(_PHY_DB_RECENT_QUERY, (cutoff,))
            for row in cur:
                ts_val, bssid, ssid, freq, rssi, noise, snr, width, ftm_r, ftm_i = row
                if not isinstance(bssid, str) or not bssid.strip():
                    continue
                ts_float = _coerce_float(ts_val)
                if ts_float is None or ts_float < cutoff:
                    continue
                key = bssid.strip().lower()
                prev = meta.get(key)
                if prev is not None and ts_float < float(prev["ts"]):
                    continue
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
                    "ts": ts_float,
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

    if jsonl_path and (os.path.isfile(jsonl_path) or os.path.isfile(f"{jsonl_path}.1")):
        phy_stats: Dict[str, Any] = {}
        cycles = _read_jsonl_window(
            jsonl_path,
            cutoff=cutoff,
            ts_keys=("ts", "ts_epoch"),
            stats=phy_stats,
        )
        if cycles or phy_stats.get("hit_older") or phy_stats.get("bytes_read", 0) > 0:
            sources_read += 1
        for cycle in cycles:
            ts_val = parse_ts_epoch(cycle, keys=("ts", "ts_epoch"))
            if ts_val is None or ts_val < cutoff:
                continue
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
                if prev is not None and float(ts_val) < float(prev["ts"]):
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
    lte_dir: Optional[str] = DEFAULT_LTE_DIR,
    state_file: Optional[str] = DEFAULT_LTE_STATE_FILE,
    *,
    now: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_AGE_S,
    var_threshold: float = DEFAULT_LTE_VAR_THRESHOLD,
) -> Dict[str, Any]:
    """Read-only adapter for ``deck/lab/lte_phy_tap.py`` 0xB112 RSSI logs.

    Cleanly reports ``STANDBY`` with zero confidence boost when absent or stale.
    """
    valid_max_age_s = require_positive_float(max_age_s, "max_age_s")
    ref_now = time.time() if now is None else float(now)
    cutoff = ref_now - max(1.0, valid_max_age_s)

    state_obj = load_json_opt(state_file) if state_file else None
    if state_obj is not None:
        state_status = str(state_obj.get("status") or "").strip().upper()
        if state_status != "LIVE":
            raw_reason = state_obj.get("reason")
            reason = str(raw_reason).strip() if raw_reason is not None else ""
            if not reason:
                reason = state_status if state_status and state_status != "STANDBY" else "LTE_PHY_TAP_STANDBY"
            return {
                "adapter": "lte_phy_tap",
                "status": "STANDBY",
                "reason": reason,
                "sample_count": 0,
                "rssi_mean_dbm": None,
                "rssi_var": None,
                "perturbed": False,
                "confidence_boost": 0.0,
            }
        state_ts = parse_ts_epoch(state_obj, keys=("ts", "ts_epoch"))
        if state_ts is not None and state_ts < cutoff:
            return {
                "adapter": "lte_phy_tap",
                "status": "STANDBY",
                "reason": "LTE_PHY_TAP_STATE_STALE",
                "sample_count": 0,
                "rssi_mean_dbm": None,
                "rssi_var": None,
                "perturbed": False,
                "confidence_boost": 0.0,
            }

    if not lte_dir or not os.path.isdir(lte_dir):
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
            os.path.join(lte_dir, f)
            for f in os.listdir(lte_dir)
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
        for rec in _read_jsonl_window(
            path,
            cutoff=cutoff,
            ts_keys=("rx_ts", "ts_epoch", "ts"),
        ):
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


def _normalize_rtl_id_part(value: Any) -> Optional[str]:
    """Normalize a single RTL-SDR transmitter identity field (model, id, or channel)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned.lower() if cleaned else None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return str(int(value)) if value.is_integer() else str(value)
    return None


def _rtl_transmitter_key(rec: Mapping[str, Any]) -> Optional[Tuple[str, str, str]]:
    """Derive a normalized (model, id, channel) transmitter key for an ism433 record.

    Returns ``None`` when all identity fields are absent or blank so unidentifiable
    frames are excluded from variance pooling.
    """
    model = _normalize_rtl_id_part(rec.get("model"))
    tx_id = _normalize_rtl_id_part(rec.get("id"))
    channel = _normalize_rtl_id_part(rec.get("channel"))
    if model is None and tx_id is None and channel is None:
        return None
    return (model or "", tx_id or "", channel or "")


_RTL_CAPTURE_TS_SLUG_RE = re.compile(r"_(\d{8}(?:[T_]\d{6}Z?)?)\.jsonl$")


def _rtl_capture_sort_key(path: str) -> Tuple[int, str, str]:
    """Rank RTL-SDR capture logs oldest-first by mtime_ns, timestamp slug, then filename."""
    try:
        mtime_ns = int(os.stat(path).st_mtime_ns)
    except OSError:
        mtime_ns = 0
    name = os.path.basename(path)
    match = _RTL_CAPTURE_TS_SLUG_RE.search(name)
    ts_slug = match.group(1).replace("_", "T") if match else ""
    return (mtime_ns, ts_slug, name)


def _resolve_rtl_output_file(rtl_dir: str, status_obj: Optional[Mapping[str, Any]]) -> Optional[str]:
    """Return an existing ``capture_*.jsonl`` inside ``rtl_dir`` referenced by ``status.json``."""
    if not isinstance(status_obj, Mapping):
        return None
    raw_output = status_obj.get("output_file")
    if not isinstance(raw_output, str) or not raw_output.strip():
        return None
    base = os.path.basename(raw_output.strip())
    if not (base.startswith("capture_") and base.endswith(".jsonl")):
        return None
    candidate = os.path.join(rtl_dir, base)
    try:
        real_dir = os.path.realpath(rtl_dir)
        real_cand = os.path.realpath(candidate)
        if os.path.commonpath([real_dir, real_cand]) != real_dir:
            return None
    except (OSError, ValueError):
        return None
    if not os.path.isfile(candidate):
        return None
    return candidate


def read_rtl_sdr_adapter(
    rtl_dir: Optional[str] = DEFAULT_RTL_DIR,
    *,
    now: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_AGE_S,
    var_threshold: float = DEFAULT_RTL_VAR_THRESHOLD,
) -> Dict[str, Any]:
    """Read-only adapter for ``deck/lab/rtl_sdr`` capture JSONL logs.

    Groups recent RSSI samples by normalized transmitter identity ``(model, id,
    channel)`` so static signal-level differences between distinct stationary
    transmitters do not fabricate variance. Cleanly reports ``STANDBY`` with
    zero confidence boost when absent, in standby, or stale.
    """
    valid_max_age_s = require_positive_float(max_age_s, "max_age_s")
    ref_now = time.time() if now is None else float(now)
    cutoff = ref_now - max(1.0, valid_max_age_s)

    if not rtl_dir or not os.path.isdir(rtl_dir):
        return {
            "adapter": "rtl_sdr",
            "status": "STANDBY",
            "reason": "RTL_SDR_ABSENT",
            "sample_count": 0,
            "rssi_var": None,
            "perturbed": False,
            "confidence_boost": 0.0,
            "transmitter_count": 0,
            "eligible_transmitter_count": 0,
        }

    status_obj = load_json_opt(os.path.join(rtl_dir, "status.json"))
    if status_obj is not None:
        rtl_state = str(status_obj.get("state") or "").strip().upper()
        if rtl_state != "CAPTURING":
            raw_reason = status_obj.get("reason")
            reason = str(raw_reason).strip() if raw_reason is not None else ""
            if not reason:
                reason = rtl_state if rtl_state and rtl_state != "STANDBY" else "RTL_SDR_STANDBY"
            return {
                "adapter": "rtl_sdr",
                "status": "STANDBY",
                "reason": reason,
                "sample_count": 0,
                "rssi_var": None,
                "perturbed": False,
                "confidence_boost": 0.0,
                "transmitter_count": 0,
                "eligible_transmitter_count": 0,
            }
        status_ts = parse_ts_epoch(status_obj, keys=("ts", "ts_epoch"))
        if status_ts is not None and status_ts < cutoff:
            return {
                "adapter": "rtl_sdr",
                "status": "STANDBY",
                "reason": "RTL_SDR_STATUS_STALE",
                "sample_count": 0,
                "rssi_var": None,
                "perturbed": False,
                "confidence_boost": 0.0,
                "transmitter_count": 0,
                "eligible_transmitter_count": 0,
            }

    try:
        capture_files = [
            os.path.join(rtl_dir, f)
            for f in os.listdir(rtl_dir)
            if f.startswith("capture_") and f.endswith(".jsonl")
        ]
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
            "transmitter_count": 0,
            "eligible_transmitter_count": 0,
        }

    active_mode: Optional[str] = None
    if isinstance(status_obj, Mapping):
        raw_mode = status_obj.get("mode")
        if isinstance(raw_mode, str) and raw_mode.strip():
            active_mode = raw_mode.strip()

    if active_mode:
        mode_prefix = f"capture_{active_mode}_"
        selected_pool = [
            path for path in capture_files
            if os.path.basename(path).startswith(mode_prefix)
        ]
    else:
        selected_pool = capture_files

    selected_pool = sorted(selected_pool, key=_rtl_capture_sort_key)
    active_output_path = _resolve_rtl_output_file(rtl_dir, status_obj)
    if active_output_path is not None:
        other_files = [path for path in selected_pool if path != active_output_path]
        target_files = other_files[-1:] + [active_output_path]
    else:
        target_files = selected_pool[-2:]

    if not target_files:
        return {
            "adapter": "rtl_sdr",
            "status": "STANDBY",
            "reason": "RTL_SDR_NO_CAPTURES",
            "sample_count": 0,
            "rssi_var": None,
            "perturbed": False,
            "confidence_boost": 0.0,
            "transmitter_count": 0,
            "eligible_transmitter_count": 0,
        }

    tx_rssis: Dict[Tuple[str, str, str], List[float]] = {}
    frame_count = 0
    for path in target_files:
        for rec in _read_jsonl_window(
            path,
            cutoff=cutoff,
            ts_keys=("ts_epoch", "ts"),
        ):
            ts = parse_ts_epoch(rec, keys=("ts_epoch", "ts"))
            if ts is None or ts < cutoff:
                continue
            frame_count += 1
            tx_key = _rtl_transmitter_key(rec)
            if tx_key is None:
                continue
            bucket = tx_rssis.setdefault(tx_key, [])
            rssi = _coerce_float(rec.get("rssi"))
            if rssi is not None:
                bucket.append(rssi)

    if frame_count == 0:
        return {
            "adapter": "rtl_sdr",
            "status": "STANDBY",
            "reason": "RTL_SDR_STALE",
            "sample_count": 0,
            "rssi_var": None,
            "perturbed": False,
            "confidence_boost": 0.0,
            "transmitter_count": 0,
            "eligible_transmitter_count": 0,
        }

    eligible_vars = [
        _sample_mean_var(rssis)[1]
        for rssis in tx_rssis.values()
        if len(rssis) >= 2
    ]
    if eligible_vars:
        var_rssi = max(eligible_vars)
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
            "transmitter_count": len(tx_rssis),
            "eligible_transmitter_count": len(eligible_vars),
        }

    return {
        "adapter": "rtl_sdr",
        "status": "LIVE",
        "reason": "OK_NO_RSSI_METRIC",
        "sample_count": frame_count,
        "rssi_var": None,
        "perturbed": False,
        "confidence_boost": 0.0,
        "transmitter_count": len(tx_rssis),
        "eligible_transmitter_count": 0,
    }


def _signed_angular_diff_deg(a: float, b: float) -> float:
    """Return signed shortest circular difference ``a - b`` in degrees in ``[-180.0, 180.0)``."""
    return ((a % 360.0) - (b % 360.0) + 180.0) % 360.0 - 180.0


def _angular_diff_deg(a: float, b: float) -> float:
    diff = (a - b + 180.0) % 360.0 - 180.0
    return abs(diff)


def _compute_heading_delta_deg(
    heading_deg: Any,
    baseline: Optional[Mapping[str, Any]],
) -> float:
    """Return signed circular heading delta from ``baseline['reference_orientation']['heading_deg']``.

    Returns ``0.0`` whenever either live or baseline heading is absent, boolean,
    non-numeric, or non-finite.
    """
    live_heading = _coerce_float(heading_deg)
    if live_heading is None or not isinstance(baseline, Mapping):
        return 0.0
    ref_orient = baseline.get("reference_orientation")
    if not isinstance(ref_orient, Mapping):
        return 0.0
    base_heading = _coerce_float(ref_orient.get("heading_deg"))
    if base_heading is None:
        return 0.0
    delta = _signed_angular_diff_deg(live_heading, base_heading)
    return delta if math.isfinite(delta) else 0.0


def _max_angular_drift_deg(values: Sequence[float]) -> float:
    """Compute maximum pairwise wrapped angular difference (degrees) across samples."""
    n = len(values)
    if n < 2:
        return 0.0
    angles: List[float] = []
    for v in values:
        norm = float(v) % 360.0
        if norm >= 360.0:
            norm = 0.0
        angles.append(norm)
    angles.sort()
    extended = angles + [a + 360.0 for a in angles]
    max_diff = 0.0
    j = 0
    limit = 2 * n
    for i in range(n):
        ai = angles[i]
        if j < i:
            j = i
        while j + 1 < limit and extended[j + 1] - ai <= 180.0:
            j += 1
        diff1 = extended[j] - ai
        if diff1 > max_diff:
            max_diff = diff1
        if j + 1 < i + n:
            diff2 = 360.0 - (extended[j + 1] - ai)
            if diff2 > max_diff:
                max_diff = diff2
    return max_diff


def _sensor_orientation_standby(reason: str) -> Dict[str, Any]:
    """Build a canonical STANDBY payload for ``read_sensor_orientation_adapter``."""
    return {
        "adapter": "sensor_probe",
        "status": "STANDBY",
        "reason": reason,
        "stationary": None,
        "tilt_delta_deg": None,
        "orientation": None,
        "confidence_boost": 0.0,
    }


def _sensor_state_standby_reason(
    state_obj: Mapping[str, Any],
    status_token: str,
    *,
    prefer_token: bool = False,
) -> str:
    """Resolve an upstream standby reason from ``sensor_state.json``."""
    raw_reason = state_obj.get("reason")
    explicit_reason = str(raw_reason).strip() if raw_reason is not None else ""
    if prefer_token:
        if status_token and status_token != "STANDBY":
            return status_token
        if explicit_reason:
            return explicit_reason
        return "SENSOR_PROBE_STANDBY"
    if explicit_reason:
        return explicit_reason
    if status_token and status_token != "STANDBY":
        return status_token
    return "SENSOR_PROBE_STANDBY"


def read_sensor_orientation_adapter(
    state_file: Optional[str] = DEFAULT_SENSOR_STATE_FILE,
    jsonl_file: Optional[str] = DEFAULT_SENSOR_JSONL_FILE,
    *,
    baseline_orientation: Optional[Mapping[str, Any]] = None,
    now: Optional[float] = None,
    max_age_s: float = DEFAULT_MAX_AGE_S,
    max_tilt_delta_deg: float = DEFAULT_MAX_TILT_DELTA_DEG,
) -> Dict[str, Any]:
    """Read-only adapter for ``deck/lab/sensor_probe`` stationary orientation.

    Confirms whether the tablet remained stationary relative to the baseline
    orientation (boosting confidence when still, dampening when moved/tilted).
    Cleanly reports ``STANDBY`` when absent, stale, or sensors lack live data.
    """
    valid_max_age_s = require_positive_float(max_age_s, "max_age_s")
    ref_now = time.time() if now is None else float(now)
    cutoff = ref_now - max(1.0, valid_max_age_s)

    pitch: Optional[float] = None
    roll: Optional[float] = None
    heading: Optional[float] = None
    gravity: Optional[float] = None
    sample_ts: Optional[float] = None

    recent_pitches: List[float] = []
    recent_rolls: List[float] = []
    recent_headings: List[float] = []

    state_mag_heading_allowed = True
    state_ts: Optional[float] = None
    state_obj = load_json_opt(state_file) if state_file else None
    if state_obj is not None:
        state_ts = parse_ts_epoch(state_obj, keys=("ts", "ts_epoch"))
        state_is_fresh_or_untimestamped = state_ts is None or state_ts >= cutoff
        mag_heading_allowed = True

        if state_is_fresh_or_untimestamped:
            raw_status = state_obj.get("status")
            if raw_status is not None:
                norm_status = str(raw_status).strip().upper()
                if norm_status not in ("LIVE", "RUNNING"):
                    return _sensor_orientation_standby(
                        _sensor_state_standby_reason(state_obj, norm_status)
                    )

            raw_state = state_obj.get("state")
            if raw_state is not None:
                norm_state = str(raw_state).strip().upper()
                if norm_state not in ("LIVE", "RUNNING"):
                    return _sensor_orientation_standby(
                        _sensor_state_standby_reason(state_obj, norm_state)
                    )

            raw_daemon = state_obj.get("daemon_status")
            if raw_daemon is not None:
                norm_daemon = str(raw_daemon).strip().upper()
                if norm_daemon != "RUNNING":
                    return _sensor_orientation_standby(
                        _sensor_state_standby_reason(state_obj, norm_daemon)
                    )

            sensors = state_obj.get("sensors")
            if isinstance(sensors, Mapping):
                accel_obj = sensors.get("accel")
                if isinstance(accel_obj, Mapping) and accel_obj.get("status") is not None:
                    accel_status = str(accel_obj.get("status")).strip().upper()
                    if accel_status != "LIVE":
                        return _sensor_orientation_standby(
                            _sensor_state_standby_reason(
                                state_obj, accel_status, prefer_token=True
                            )
                        )
                mag_obj = sensors.get("mag")
                if isinstance(mag_obj, Mapping) and mag_obj.get("status") is not None:
                    mag_status = str(mag_obj.get("status")).strip().upper()
                    if mag_status != "LIVE":
                        mag_heading_allowed = False
        state_mag_heading_allowed = mag_heading_allowed

        orient = state_obj.get("orientation")
        if state_ts is not None and state_ts >= cutoff and isinstance(orient, Mapping):
            pitch = _coerce_float(orient.get("pitch_deg"))
            roll = _coerce_float(orient.get("roll_deg"))
            heading = _coerce_float(orient.get("heading_deg")) if mag_heading_allowed else None
            gravity = _coerce_float(orient.get("gravity_mps2"))
            sample_ts = state_ts
            if pitch is not None:
                recent_pitches.append(pitch)
            if roll is not None:
                recent_rolls.append(roll)
            if heading is not None:
                recent_headings.append(heading)

    has_jsonl = bool(
        jsonl_file and (os.path.isfile(jsonl_file) or os.path.isfile(f"{jsonl_file}.1"))
    )
    if has_jsonl and jsonl_file:
        for rec in _read_jsonl_window(jsonl_file, cutoff=cutoff, ts_keys=("ts", "ts_epoch")):
            ts_val = parse_ts_epoch(rec, keys=("ts", "ts_epoch"))
            if ts_val is None or ts_val < cutoff:
                continue

            rec_type = rec.get("type")
            if rec_type is not None and str(rec_type).strip().lower() != "fusion_tick":
                continue

            rec_state = rec.get("state")
            if rec_state is not None and str(rec_state).strip().upper() != "LIVE":
                continue

            rec_mag_heading_allowed = (
                state_mag_heading_allowed
                or (state_ts is not None and ts_val > state_ts)
            )
            rec_status = rec.get("status")
            if isinstance(rec_status, Mapping):
                if "accel" in rec_status:
                    accel_st = str(rec_status.get("accel") or "").strip().upper()
                    if accel_st != "LIVE":
                        continue
                if "mag" in rec_status:
                    mag_st = str(rec_status.get("mag") or "").strip().upper()
                    if mag_st != "LIVE":
                        rec_mag_heading_allowed = False
            elif rec_status is not None:
                if str(rec_status).strip().upper() != "LIVE":
                    continue

            p_val = _coerce_float(rec.get("pitch_deg"))
            r_val = _coerce_float(rec.get("roll_deg"))
            h_val = _coerce_float(rec.get("heading_deg")) if rec_mag_heading_allowed else None
            g_val = _coerce_float(rec.get("gravity_mps2"))
            if p_val is not None:
                recent_pitches.append(p_val)
            if r_val is not None:
                recent_rolls.append(r_val)
            if h_val is not None:
                recent_headings.append(h_val)
            if sample_ts is None or ts_val >= sample_ts:
                if p_val is not None:
                    pitch = p_val
                if r_val is not None:
                    roll = r_val
                if not rec_mag_heading_allowed:
                    heading = None
                elif h_val is not None:
                    heading = h_val
                if g_val is not None:
                    gravity = g_val
                sample_ts = ts_val

    if pitch is None or roll is None:
        reason = "SENSOR_PROBE_ABSENT"
        if (state_file and os.path.isfile(state_file)) or has_jsonl:
            reason = "SENSOR_PROBE_STANDBY_OR_STALE"
        return _sensor_orientation_standby(reason)

    deltas: List[float] = []
    if len(recent_pitches) >= 2:
        deltas.append(_max_angular_drift_deg(recent_pitches))
    if len(recent_rolls) >= 2:
        deltas.append(_max_angular_drift_deg(recent_rolls))
    if heading is not None and len(recent_headings) >= 2:
        deltas.append(_max_angular_drift_deg(recent_headings))

    if isinstance(baseline_orientation, Mapping):
        base_p = _coerce_float(baseline_orientation.get("pitch_deg"))
        base_r = _coerce_float(baseline_orientation.get("roll_deg"))
        base_h = _coerce_float(baseline_orientation.get("heading_deg"))
        if base_p is not None:
            deltas.append(_angular_diff_deg(pitch, base_p))
            for p_val in recent_pitches:
                deltas.append(_angular_diff_deg(p_val, base_p))
        if base_r is not None:
            deltas.append(_angular_diff_deg(roll, base_r))
            for r_val in recent_rolls:
                deltas.append(_angular_diff_deg(r_val, base_r))
        if base_h is not None and heading is not None:
            deltas.append(_angular_diff_deg(heading, base_h))
            for h_val in recent_headings:
                deltas.append(_angular_diff_deg(h_val, base_h))

    tilt_delta: float = max(deltas) if deltas else 0.0

    stationary = tilt_delta <= float(max_tilt_delta_deg)
    # Stationary confirmation boosts confidence slightly; device tilt dampens it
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
# Stationary empty-room baseline calibration
# ---------------------------------------------------------------------------


def calibrate_room_baseline(
    observations: Sequence[Mapping[str, Any]],
    *,
    phy_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None,
    sensor_adapter: Optional[Mapping[str, Any]] = None,
    min_samples: int = DEFAULT_CALIBRATION_MIN_SAMPLES,
    window_s: float = DEFAULT_CALIBRATION_WINDOW_S,
    bssid_sector_map: Optional[Mapping[str, str]] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Build a stationary empty-room baseline from observed multi-BSSID vectors.

    Records per-BSSID ``mean_rssi_dbm``, ``baseline_var``, ``band`` (``2.4 GHz``
    or ``5 GHz``), and ``channel_width``. Returns ``status="STANDBY"`` with zero
    fabricated links when insufficient observations exist.
    """
    valid_window_s = require_positive_float(window_s, "window_s")
    min_n = require_int(min_samples, "min_samples", min_value=2, clamp=False)
    ts_now = time.time() if now is None else float(now)
    if (
        isinstance(sensor_adapter, Mapping)
        and sensor_adapter.get("status") == "LIVE"
        and sensor_adapter.get("stationary") is False
    ):
        return {
            "schema_version": 1,
            "status": "STANDBY",
            "reason": "DEVICE_ORIENTATION_SHIFTED",
            "calibrated_at": utc_iso(ts_now),
            "calibrated_at_epoch": round(ts_now, 3),
            "window_s": valid_window_s,
            "min_samples": min_n,
            "bssid_count": 0,
            "links": {},
            "reference_orientation": None,
        }

    phy = phy_metadata or {}
    sector_map = {k.strip().lower(): str(v) for k, v in (bssid_sector_map or {}).items()}

    samples_by_bssid: Dict[str, List[float]] = collections.defaultdict(list)
    freq_by_bssid: Dict[str, int] = {}

    live_observations = _slice_post_reset_live_observations(observations)

    for obs in live_observations:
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
            samples_by_bssid[key].append(rssi)
            freq_val = _coerce_int(item.get("freq_mhz"))
            if freq_val is not None and freq_val > 0:
                freq_by_bssid[key] = freq_val

    links: Dict[str, Dict[str, Any]] = {}
    for bssid in sorted(samples_by_bssid.keys()):
        vals = samples_by_bssid[bssid]
        if len(vals) < min_n:
            continue
        mean_rssi, var_rssi = _sample_mean_var(vals)
        phy_rec = phy.get(bssid, {})
        freq_mhz = freq_by_bssid.get(bssid) or _coerce_int(phy_rec.get("freq_mhz"))
        band = classify_band(freq_mhz) or (
            phy_rec.get("band") if phy_rec.get("band") in (BAND_24GHZ, BAND_5GHZ) else None
        )
        ch_width = phy_rec.get("channel_width")
        width_mhz = parse_channel_width_mhz(ch_width)
        links[bssid] = {
            "bssid": bssid,
            "mean_rssi_dbm": round(mean_rssi, 3),
            "baseline_var": round(var_rssi, 4),
            "baseline_std_dbm": round(math.sqrt(var_rssi), 4),
            "freq_mhz": freq_mhz,
            "band": band,
            "channel_width": ch_width,
            "width_mhz": width_mhz,
            "weight": compute_link_weight(band, ch_width),
            "ftm_responder": phy_rec.get("ftm_responder"),
            "sample_count": len(vals),
            "sector": sector_map.get(bssid),
        }

    # Assign deterministic angular slots on unit circle for coarse 2D projection
    sorted_bssids = sorted(links.keys())
    total_links = len(sorted_bssids)
    for idx, bssid in enumerate(sorted_bssids):
        angle_deg = round((360.0 * idx) / max(1, total_links), 2)
        links[bssid]["slot_angle_deg"] = angle_deg
        if not links[bssid]["sector"]:
            links[bssid]["sector"] = f"SECTOR_{chr(65 + (idx % 26))}"

    orientation = None
    if isinstance(sensor_adapter, Mapping) and sensor_adapter.get("status") == "LIVE":
        orient = sensor_adapter.get("orientation")
        if isinstance(orient, Mapping):
            orientation = dict(orient)

    if not links:
        standby_reason = (
            _wifi_motion_standby_reason(observations[-1])
            if observations and not live_observations
            else "INSUFFICIENT_CALIBRATION_SAMPLES"
        )
        return {
            "schema_version": 1,
            "status": "STANDBY",
            "reason": standby_reason,
            "calibrated_at": utc_iso(ts_now),
            "calibrated_at_epoch": round(ts_now, 3),
            "window_s": valid_window_s,
            "min_samples": min_n,
            "bssid_count": 0,
            "links": {},
            "reference_orientation": orientation,
        }

    return {
        "schema_version": 1,
        "status": "CALIBRATED",
        "reason": "OK",
        "calibrated_at": utc_iso(ts_now),
        "calibrated_at_epoch": round(ts_now, 3),
        "window_s": valid_window_s,
        "min_samples": min_n,
        "bssid_count": len(links),
        "links": links,
        "reference_orientation": orientation,
    }


def save_room_baseline(
    baseline: Mapping[str, Any],
    path: str = DEFAULT_BASELINE_FILE,
) -> None:
    """Atomically persist the calibrated room baseline under /data/local/lab/rf_room_map/."""
    write_json_atomic(path, dict(baseline))


def load_room_baseline(path: str = DEFAULT_BASELINE_FILE) -> Optional[Dict[str, Any]]:
    """Load an existing calibrated room baseline if present and valid."""
    obj = load_json_opt(path)
    if obj is None:
        return None
    if obj.get("status") != "CALIBRATED" or not isinstance(obj.get("links"), dict):
        return None
    return obj


# ---------------------------------------------------------------------------
# Multi-link perturbation vector, correlation matrix & zone clustering
# ---------------------------------------------------------------------------


def compute_perturbation_vectors(
    observations: Sequence[Mapping[str, Any]],
    *,
    baseline: Optional[Mapping[str, Any]] = None,
    phy_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None,
    min_var_floor: float = DEFAULT_MIN_VAR_FLOOR,
    min_std_floor: float = DEFAULT_MIN_STD_FLOOR,
    link_threshold: float = DEFAULT_LINK_THRESHOLD,
    max_bssid_age_s: float = DEFAULT_BSSID_MAX_AGE_S,
) -> List[Dict[str, Any]]:
    """Compute normalized band- and width-weighted perturbation vectors per BSSID."""
    valid_min_var_floor = require_positive_float(min_var_floor, "min_var_floor")
    valid_min_std_floor = require_positive_float(min_std_floor, "min_std_floor")
    valid_link_threshold = require_positive_float(link_threshold, "link_threshold")
    valid_max_bssid_age_s = require_non_negative_float(max_bssid_age_s, "max_bssid_age_s")
    if not observations:
        return []

    base_links = baseline.get("links", {}) if isinstance(baseline, Mapping) else {}
    phy = phy_metadata or {}

    series_by_bssid: Dict[str, List[float]] = collections.defaultdict(list)
    latest_by_bssid: Dict[str, Dict[str, Any]] = {}
    last_seen_ts_by_bssid: Dict[str, Optional[float]] = {}
    last_seen_idx_by_bssid: Dict[str, int] = {}
    latest_live_ts: Optional[float] = None
    latest_live_idx = -1
    live_frame_idx = 0

    for obs in _slice_post_reset_live_observations(observations):
        vecs = obs.get("bssid_vectors")
        if not isinstance(vecs, list):
            continue
        obs_ts = parse_ts_epoch(obs)
        obs_had_valid = False
        for item in vecs:
            if not isinstance(item, Mapping):
                continue
            bssid = item.get("bssid")
            rssi = _coerce_float(item.get("rssi_dbm"))
            if not isinstance(bssid, str) or not bssid.strip() or rssi is None:
                continue
            obs_had_valid = True
            key = bssid.strip().lower()
            series_by_bssid[key].append(rssi)
            prev_ts = last_seen_ts_by_bssid.get(key)
            if obs_ts is not None:
                if prev_ts is None or obs_ts >= prev_ts:
                    latest_by_bssid[key] = dict(item)
                    last_seen_idx_by_bssid[key] = live_frame_idx
                    last_seen_ts_by_bssid[key] = obs_ts
            elif prev_ts is None:
                latest_by_bssid[key] = dict(item)
                last_seen_idx_by_bssid[key] = live_frame_idx
        if obs_had_valid:
            latest_live_idx = live_frame_idx
            if obs_ts is not None and (latest_live_ts is None or obs_ts >= latest_live_ts):
                latest_live_ts = obs_ts
            live_frame_idx += 1

    if not latest_by_bssid:
        return []

    max_age = valid_max_bssid_age_s
    results: List[Dict[str, Any]] = []
    for bssid in sorted(latest_by_bssid.keys()):
        bssid_ts = last_seen_ts_by_bssid.get(bssid)
        bssid_idx = last_seen_idx_by_bssid[bssid]
        if max_age <= 0.0:
            if bssid_idx != latest_live_idx:
                continue
        elif latest_live_ts is not None and bssid_ts is not None:
            if (latest_live_ts - bssid_ts) > max_age:
                continue
        else:
            if (latest_live_idx - bssid_idx) > 2:
                continue

        latest = latest_by_bssid[bssid]
        vals = series_by_bssid[bssid]
        rssi = float(latest["rssi_dbm"])
        _, win_var = _sample_mean_var(vals)
        short_var = parse_non_negative_float(latest.get("short_var"))
        effective_var = short_var if short_var is not None else win_var

        base_rec = base_links.get(bssid) if isinstance(base_links, Mapping) else None
        phy_rec = phy.get(bssid, {})

        freq_mhz = (
            _coerce_int(latest.get("freq_mhz"))
            or (_coerce_int(base_rec.get("freq_mhz")) if isinstance(base_rec, Mapping) else None)
            or _coerce_int(phy_rec.get("freq_mhz"))
        )
        band = (
            classify_band(freq_mhz)
            or (base_rec.get("band") if isinstance(base_rec, Mapping) else None)
            or phy_rec.get("band")
        )
        ch_width = (
            (base_rec.get("channel_width") if isinstance(base_rec, Mapping) else None)
            or phy_rec.get("channel_width")
        )
        weight = compute_link_weight(band, ch_width)

        base_mean = _coerce_float(base_rec.get("mean_rssi_dbm")) if isinstance(base_rec, Mapping) else None
        if base_mean is not None:
            raw_base_var = parse_non_negative_float(base_rec.get("baseline_var"))
            if raw_base_var is not None:
                base_var = max(raw_base_var, valid_min_var_floor)
            else:
                base_var = valid_min_var_floor
            base_std = max(math.sqrt(base_var), valid_min_std_floor)
            delta_rssi = rssi - base_mean
            excess_var_ratio = max(0.0, effective_var - base_var) / base_var
            z_from_base = abs(delta_rssi) / base_std
            obs_z = abs(_coerce_float(latest.get("z_score")) or 0.0)
            norm_z = max(z_from_base, obs_z)
            calibrated = True
        else:
            ewma = _coerce_float(latest.get("ewma_dbm"))
            delta_rssi = (rssi - ewma) if ewma is not None else 0.0
            var_floor = max(valid_min_var_floor, 0.25)
            excess_var_ratio = max(0.0, effective_var - var_floor) / var_floor
            obs_z = abs(_coerce_float(latest.get("z_score")) or 0.0)
            norm_z = max(abs(delta_rssi) / max(valid_min_std_floor, 0.5), obs_z)
            calibrated = False

        # Normalized perturbation magnitude: combines excess variance ratio and deviation z-score
        norm_perturbation = math.sqrt(max(0.0, excess_var_ratio)) + 0.5 * norm_z
        weighted_score = norm_perturbation * weight
        active = weighted_score >= valid_link_threshold

        results.append(
            {
                "bssid": bssid,
                "freq_mhz": freq_mhz,
                "band": band,
                "channel_width": ch_width,
                "rssi_dbm": round(rssi, 3),
                "delta_rssi_dbm": round(delta_rssi, 3),
                "short_var": round(effective_var, 4),
                "z_score": round(norm_z, 4),
                "norm_perturbation": round(norm_perturbation, 4),
                "weight": weight,
                "weighted_score": round(weighted_score, 4),
                "active": active,
                "calibrated": calibrated,
                "sample_count": len(vals),
            }
        )

    return results


def _pearson_corr(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Compute Pearson correlation clamped to [-1.0, 1.0] with zero-variance guard."""
    n = len(xs)
    if n < 2:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx > 1e-9 and dy > 1e-9:
        return max(-1.0, min(1.0, num / (dx * dy)))
    return 0.0


def compute_link_correlation_matrix(
    observations: Sequence[Mapping[str, Any]],
    *,
    baseline: Optional[Mapping[str, Any]] = None,
    bssids: Optional[Sequence[str]] = None,
    min_overlap: int = DEFAULT_MIN_CORR_OVERLAP,
) -> Dict[str, Any]:
    """Compute pairwise Pearson correlation matrix across tracked BSSID RSSI deviations."""
    base_links = baseline.get("links", {}) if isinstance(baseline, Mapping) else {}

    # Build per-observation maps: bssid -> signed delta_rssi and perturbation magnitude
    obs_maps: List[Dict[str, float]] = []
    mag_obs_maps: List[Dict[str, float]] = []
    discovered: Set[str] = set()
    for obs in _slice_post_reset_live_observations(observations):
        vecs = obs.get("bssid_vectors")
        if not isinstance(vecs, list):
            continue
        frame: Dict[str, float] = {}
        mag_frame: Dict[str, float] = {}
        for item in vecs:
            if not isinstance(item, Mapping):
                continue
            bssid = item.get("bssid")
            rssi = _coerce_float(item.get("rssi_dbm"))
            if not isinstance(bssid, str) or not bssid.strip() or rssi is None:
                continue
            key = bssid.strip().lower()
            discovered.add(key)
            base_rec = base_links.get(key) if isinstance(base_links, Mapping) else None
            base_mean = _coerce_float(base_rec.get("mean_rssi_dbm")) if isinstance(base_rec, Mapping) else None
            if base_mean is not None:
                delta = rssi - base_mean
                mag_frame[key] = abs(delta)
            else:
                delta = rssi
                ewma = _coerce_float(item.get("ewma_dbm"))
                if ewma is not None:
                    mag_frame[key] = abs(rssi - ewma)
            frame[key] = delta
        if frame:
            obs_maps.append(frame)
            mag_obs_maps.append(mag_frame)

    ordered = sorted(set(b.strip().lower() for b in bssids)) if bssids is not None else sorted(discovered)
    n = len(ordered)
    matrix: List[List[float]] = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    pairs: List[Dict[str, Any]] = []

    req_overlap = max(2, int(min_overlap))
    for i in range(n):
        for j in range(i + 1, n):
            bi, bj = ordered[i], ordered[j]
            xs: List[float] = []
            ys: List[float] = []
            for frame in obs_maps:
                if bi in frame and bj in frame:
                    xs.append(frame[bi])
                    ys.append(frame[bj])
            corr = _pearson_corr(xs, ys) if len(xs) >= req_overlap else 0.0
            corr_r = round(corr, 4)

            mxs: List[float] = []
            mys: List[float] = []
            for mag_frame in mag_obs_maps:
                if bi in mag_frame and bj in mag_frame:
                    mxs.append(mag_frame[bi])
                    mys.append(mag_frame[bj])
            mag_corr_r: Optional[float] = (
                round(_pearson_corr(mxs, mys), 4) if len(mxs) >= req_overlap else None
            )

            matrix[i][j] = corr_r
            matrix[j][i] = corr_r
            pairs.append(
                {
                    "bssid_a": bi,
                    "bssid_b": bj,
                    "corr": corr_r,
                    "magnitude_corr": mag_corr_r,
                    "overlap": len(xs),
                }
            )

    return {
        "bssids": ordered,
        "matrix": matrix,
        "pairs": pairs,
    }


def cluster_perturbed_links(
    perturbation_vectors: Sequence[Mapping[str, Any]],
    corr_matrix: Mapping[str, Any],
    *,
    baseline: Optional[Mapping[str, Any]] = None,
    corr_threshold: float = DEFAULT_CORR_THRESHOLD,
    heading_deg: Optional[float] = None,
) -> Dict[str, Any]:
    """Cluster simultaneously perturbed & correlated AP subsets into sectors and zones."""
    valid_corr_threshold = require_bounded_float(
        corr_threshold,
        "corr_threshold",
        min_value=-1.0,
        max_value=1.0,
        clamp=False,
    )
    if not perturbation_vectors:
        return {
            "occupancy_zone": ZONE_STANDBY,
            "clusters": [],
            "active_sectors": [],
            "position_2d": None,
            "position_3d": None,
            "wifi_confidence": 0.0,
        }

    base_links = baseline.get("links", {}) if isinstance(baseline, Mapping) else {}
    all_bssids = [str(v["bssid"]) for v in perturbation_vectors]
    by_bssid = {str(v["bssid"]): v for v in perturbation_vectors}
    active_bssids = [b for b in all_bssids if bool(by_bssid[b].get("active"))]

    # Assign deterministic angular slots & sector labels
    heading_offset_deg = _compute_heading_delta_deg(heading_deg, baseline)
    slot_angles: Dict[str, float] = {}
    sector_labels: Dict[str, str] = {}
    total_n = len(all_bssids)
    for idx, bssid in enumerate(all_bssids):
        base_rec = base_links.get(bssid) if isinstance(base_links, Mapping) else None
        base_slot_angle = (
            _coerce_float(base_rec.get("slot_angle_deg"))
            if isinstance(base_rec, Mapping)
            else None
        )
        if base_slot_angle is not None:
            angle = base_slot_angle
        else:
            angle = round((360.0 * idx) / max(1, total_n), 2)
        if heading_offset_deg != 0.0:
            angle = (angle + heading_offset_deg) % 360.0
            if angle >= 360.0:
                angle = 0.0
        slot_angles[bssid] = angle

        if isinstance(base_rec, Mapping) and base_rec.get("sector"):
            sector_labels[bssid] = str(base_rec["sector"])
        else:
            sector_labels[bssid] = f"SECTOR_{chr(65 + (idx % 26))}"

    if not active_bssids:
        return {
            "occupancy_zone": ZONE_EMPTY,
            "clusters": [],
            "active_sectors": [],
            "position_2d": None,
            "position_3d": None,
            "wifi_confidence": 0.0,
        }

    # Build adjacency graph among active BSSIDs where pairwise correlation >= corr_threshold
    # Prefer perturbation magnitude correlation so opposite-sign multipath merges into one cluster;
    # fall back to signed corr when magnitude_corr is absent or None.
    pair_corr: Dict[Tuple[str, str], float] = {}
    for p in corr_matrix.get("pairs", []):
        if isinstance(p, Mapping):
            a = str(p.get("bssid_a", ""))
            b = str(p.get("bssid_b", ""))
            mag_c = _coerce_float(p.get("magnitude_corr"))
            c = mag_c if mag_c is not None else (_coerce_float(p.get("corr")) or 0.0)
            pair_corr[(a, b)] = c
            pair_corr[(b, a)] = c

    visited: Set[str] = set()
    clusters: List[Dict[str, Any]] = []
    for start in active_bssids:
        if start in visited:
            continue
        comp: List[str] = []
        queue: Deque[str] = collections.deque([start])
        visited.add(start)
        while queue:
            cur = queue.popleft()
            comp.append(cur)
            for nxt in active_bssids:
                if nxt in visited:
                    continue
                if pair_corr.get((cur, nxt), 0.0) >= valid_corr_threshold:
                    visited.add(nxt)
                    queue.append(nxt)
        comp.sort()
        scores = [float(by_bssid[b]["weighted_score"]) for b in comp]
        mean_score = sum(scores) / len(scores)
        comp_sectors = sorted({sector_labels[b] for b in comp})
        # Circular mean azimuth for the cluster
        sin_sum = sum(math.sin(math.radians(slot_angles[b])) * float(by_bssid[b]["weighted_score"]) for b in comp)
        cos_sum = sum(math.cos(math.radians(slot_angles[b])) * float(by_bssid[b]["weighted_score"]) for b in comp)
        azimuth = round((math.degrees(math.atan2(sin_sum, cos_sum)) + 360.0) % 360.0, 1)
        clusters.append(
            {
                "cluster_id": f"C{len(clusters) + 1}",
                "bssids": comp,
                "sectors": comp_sectors,
                "mean_weighted_score": round(mean_score, 4),
                "max_weighted_score": round(max(scores), 4),
                "azimuth_deg": azimuth,
            }
        )

    # Sort strongest cluster first
    clusters.sort(key=lambda c: c["max_weighted_score"], reverse=True)
    active_sectors = sorted({s for c in clusters for s in c["sectors"]})

    # Coarse 2D centroid in [-1.0, 1.0] weighted by active link perturbation
    total_w = sum(float(by_bssid[b]["weighted_score"]) for b in active_bssids)
    x_2d = sum(
        math.cos(math.radians(slot_angles[b])) * float(by_bssid[b]["weighted_score"])
        for b in active_bssids
    ) / max(1e-9, total_w)
    y_2d = sum(
        math.sin(math.radians(slot_angles[b])) * float(by_bssid[b]["weighted_score"])
        for b in active_bssids
    ) / max(1e-9, total_w)
    pos_2d = {"x": round(x_2d, 4), "y": round(y_2d, 4)}

    # Coarse 3D elevation layer cue from dual-band attenuation ratio (only if both bands active)
    def _unweighted_score(vec: Mapping[str, Any]) -> float:
        raw = _coerce_float(vec.get("norm_perturbation"))
        if raw is not None:
            return raw
        fallback = _coerce_float(vec.get("weighted_score"))
        return fallback if fallback is not None else 0.0

    scores_5g = [_unweighted_score(by_bssid[b]) for b in active_bssids if by_bssid[b].get("band") == BAND_5GHZ]
    scores_24g = [_unweighted_score(by_bssid[b]) for b in active_bssids if by_bssid[b].get("band") == BAND_24GHZ]
    z_layer: Optional[str] = None
    if scores_5g and scores_24g:
        ratio = (sum(scores_5g) / len(scores_5g)) / max(1e-6, (sum(scores_24g) / len(scores_24g)))
        if ratio >= 1.5:
            z_layer = "MID_TORSO_LINE_OF_SIGHT"
        elif ratio >= 0.9:
            z_layer = "MID_DIFFUSE"
        else:
            z_layer = "LOW_OR_OBSTRUCTED"
    pos_3d = {"x": pos_2d["x"], "y": pos_2d["y"], "z_layer": z_layer}

    # Map cluster topology to coarse occupancy zone
    active_ratio = len(active_bssids) / max(1, total_n)
    if total_n >= 3 and active_ratio >= 0.75:
        zone = ZONE_WHOLE_ROOM_HIGH_ACTIVITY
    elif len(clusters) >= 2:
        zone = ZONE_MULTI_SECTOR_TRANSIT
    else:
        zone = ZONE_LOCALIZED_SECTOR

    # Bounded Wi-Fi confidence in [0.0, 0.85] (leaving headroom for multi-radio fusion)
    max_score = max(float(by_bssid[b]["weighted_score"]) for b in active_bssids)
    coherence_bonus = 0.1 if any(len(c["bssids"]) >= 2 for c in clusters) else 0.0
    wifi_conf = min(0.85, round(0.30 + 0.12 * min(4.0, max_score) + coherence_bonus, 4))

    return {
        "occupancy_zone": zone,
        "clusters": clusters,
        "active_sectors": active_sectors,
        "position_2d": pos_2d,
        "position_3d": pos_3d,
        "wifi_confidence": wifi_conf,
    }


def infer_room_occupancy(
    observations: Sequence[Mapping[str, Any]],
    *,
    baseline: Optional[Mapping[str, Any]] = None,
    phy_metadata: Optional[Mapping[str, Mapping[str, Any]]] = None,
    lte_adapter: Optional[Mapping[str, Any]] = None,
    rtl_adapter: Optional[Mapping[str, Any]] = None,
    sensor_adapter: Optional[Mapping[str, Any]] = None,
    min_var_floor: float = DEFAULT_MIN_VAR_FLOOR,
    min_std_floor: float = DEFAULT_MIN_STD_FLOOR,
    link_threshold: float = DEFAULT_LINK_THRESHOLD,
    corr_threshold: float = DEFAULT_CORR_THRESHOLD,
    min_corr_overlap: int = DEFAULT_MIN_CORR_OVERLAP,
    max_bssid_age_s: float = DEFAULT_BSSID_MAX_AGE_S,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Run full multi-BSSID perturbation, correlation, zone clustering, and radio fusion."""
    valid_min_var_floor = require_positive_float(min_var_floor, "min_var_floor")
    valid_min_std_floor = require_positive_float(min_std_floor, "min_std_floor")
    valid_link_threshold = require_positive_float(link_threshold, "link_threshold")
    valid_corr_threshold = require_bounded_float(
        corr_threshold,
        "corr_threshold",
        min_value=-1.0,
        max_value=1.0,
        clamp=False,
    )
    valid_max_bssid_age_s = require_non_negative_float(max_bssid_age_s, "max_bssid_age_s")
    ts_now = time.time() if now is None else float(now)

    adapters: Dict[str, Dict[str, Any]] = {
        "lte_phy_tap": dict(lte_adapter)
        if isinstance(lte_adapter, Mapping)
        else {
            "adapter": "lte_phy_tap",
            "status": "STANDBY",
            "reason": "NOT_CONFIGURED",
            "confidence_boost": 0.0,
        },
        "rtl_sdr": dict(rtl_adapter)
        if isinstance(rtl_adapter, Mapping)
        else {
            "adapter": "rtl_sdr",
            "status": "STANDBY",
            "reason": "NOT_CONFIGURED",
            "confidence_boost": 0.0,
        },
        "sensor_probe": dict(sensor_adapter)
        if isinstance(sensor_adapter, Mapping)
        else {
            "adapter": "sensor_probe",
            "status": "STANDBY",
            "reason": "NOT_CONFIGURED",
            "stationary": None,
            "confidence_boost": 0.0,
        },
    }

    if not observations:
        return {
            "ts": utc_iso(ts_now),
            "ts_epoch": round(ts_now, 3),
            "status": "STANDBY",
            "reason": "NO_WIFI_OBSERVATIONS",
            "calibrated": bool(baseline and baseline.get("status") == "CALIBRATED"),
            "occupancy_zone": ZONE_STANDBY,
            "confidence": None,
            "wifi_confidence": None,
            "active_sectors": [],
            "clusters": [],
            "position_2d": None,
            "position_3d": None,
            "bssid_count": 0,
            "perturbation_vectors": [],
            "correlation_matrix": {"bssids": [], "matrix": [], "pairs": []},
            "adapters": adapters,
        }

    live_observations = _slice_post_reset_live_observations(observations)
    if not live_observations or not is_live_wifi_motion_observation(observations[-1]):
        return {
            "ts": utc_iso(ts_now),
            "ts_epoch": round(ts_now, 3),
            "status": "STANDBY",
            "reason": _wifi_motion_standby_reason(observations[-1]),
            "calibrated": bool(baseline and baseline.get("status") == "CALIBRATED"),
            "occupancy_zone": ZONE_STANDBY,
            "confidence": None,
            "wifi_confidence": None,
            "active_sectors": [],
            "clusters": [],
            "position_2d": None,
            "position_3d": None,
            "bssid_count": 0,
            "perturbation_vectors": [],
            "correlation_matrix": {"bssids": [], "matrix": [], "pairs": []},
            "adapters": adapters,
        }

    pert_vecs = compute_perturbation_vectors(
        live_observations,
        baseline=baseline,
        phy_metadata=phy_metadata,
        min_var_floor=valid_min_var_floor,
        min_std_floor=valid_min_std_floor,
        link_threshold=valid_link_threshold,
        max_bssid_age_s=valid_max_bssid_age_s,
    )
    if not pert_vecs:
        return {
            "ts": utc_iso(ts_now),
            "ts_epoch": round(ts_now, 3),
            "status": "STANDBY",
            "reason": "NO_VALID_BSSID_VECTORS",
            "calibrated": bool(baseline and baseline.get("status") == "CALIBRATED"),
            "occupancy_zone": ZONE_STANDBY,
            "confidence": None,
            "wifi_confidence": None,
            "active_sectors": [],
            "clusters": [],
            "position_2d": None,
            "position_3d": None,
            "bssid_count": 0,
            "perturbation_vectors": [],
            "correlation_matrix": {"bssids": [], "matrix": [], "pairs": []},
            "adapters": adapters,
        }

    tracked_bssids = [v["bssid"] for v in pert_vecs]
    corr_matrix = compute_link_correlation_matrix(
        live_observations,
        baseline=baseline,
        bssids=tracked_bssids,
        min_overlap=min_corr_overlap,
    )

    heading_deg: Optional[float] = None
    if adapters["sensor_probe"].get("status") == "LIVE":
        orient = adapters["sensor_probe"].get("orientation")
        if isinstance(orient, Mapping):
            heading_deg = _coerce_float(orient.get("heading_deg"))

    clustered = cluster_perturbed_links(
        pert_vecs,
        corr_matrix,
        baseline=baseline,
        corr_threshold=valid_corr_threshold,
        heading_deg=heading_deg,
    )

    wifi_conf = float(clustered["wifi_confidence"])
    zone = str(clustered["occupancy_zone"])

    if (
        adapters["sensor_probe"].get("status") == "LIVE"
        and adapters["sensor_probe"].get("stationary") is False
    ):
        return {
            "ts": utc_iso(ts_now),
            "ts_epoch": round(ts_now, 3),
            "status": "STANDBY",
            "reason": "DEVICE_ORIENTATION_SHIFTED",
            "calibrated": bool(baseline and baseline.get("status") == "CALIBRATED"),
            "occupancy_zone": ZONE_STANDBY,
            "confidence": None,
            "wifi_confidence": None,
            "active_sectors": [],
            "clusters": [],
            "position_2d": None,
            "position_3d": None,
            "bssid_count": len(pert_vecs),
            "perturbation_vectors": pert_vecs,
            "correlation_matrix": corr_matrix,
            "adapters": adapters,
        }

    # Fuse multi-radio evidence only when Wi-Fi sees occupancy
    fused_conf = wifi_conf
    if zone not in (ZONE_EMPTY, ZONE_STANDBY):
        for name in ("lte_phy_tap", "rtl_sdr", "sensor_probe"):
            ad = adapters[name]
            if ad.get("status") == "LIVE":
                fused_conf += float(ad.get("confidence_boost") or 0.0)
    fused_conf = round(max(0.0, min(1.0, fused_conf)), 4)

    return {
        "ts": utc_iso(ts_now),
        "ts_epoch": round(ts_now, 3),
        "status": "LIVE",
        "reason": "OK",
        "calibrated": bool(baseline and baseline.get("status") == "CALIBRATED"),
        "occupancy_zone": zone,
        "confidence": fused_conf,
        "wifi_confidence": round(wifi_conf, 4),
        "active_sectors": clustered["active_sectors"],
        "clusters": clustered["clusters"],
        "position_2d": clustered["position_2d"],
        "position_3d": clustered["position_3d"],
        "bssid_count": len(pert_vecs),
        "perturbation_vectors": pert_vecs,
        "correlation_matrix": corr_matrix,
        "adapters": adapters,
    }


# ---------------------------------------------------------------------------
# Daemon & read-only summary helpers
# ---------------------------------------------------------------------------


_NON_LIVE_RESET_REASONS = frozenset(
    {
        "WIFI_MOTION_STANDBY",
        "WIFI_MOTION_WARMUP",
        "WIFI_MOTION_AP_ROAM_WARMUP",
    }
)


def _merge_observation_buffer(
    buffer: Dict[float, Dict[str, Any]],
    observations: Sequence[Mapping[str, Any]],
    *,
    now: float,
    window_s: float,
) -> List[Dict[str, Any]]:
    """Merge observations into a timestamp-keyed buffer and prune entries older than ``window_s``."""
    cutoff = float(now) - max(1.0, float(window_s))
    for obs in observations:
        if not isinstance(obs, Mapping):
            continue
        ts = parse_ts_epoch(obs, keys=("ts", "ts_epoch"))
        if ts is None or ts < cutoff:
            continue
        vecs = obs.get("bssid_vectors")
        if not isinstance(vecs, list) or not vecs:
            continue
        ts_key = round(ts, 3)
        existing = buffer.get(ts_key)
        if existing is not None and len(existing.get("bssid_vectors") or []) >= len(vecs):
            continue
        copied = dict(obs)
        copied["ts"] = ts
        buffer[ts_key] = copied

    stale_keys = [
        k
        for k, v in buffer.items()
        if (parse_ts_epoch(v, keys=("ts", "ts_epoch")) or k) < cutoff
    ]
    for k in stale_keys:
        del buffer[k]

    merged = list(buffer.values())
    merged.sort(key=lambda item: float(item["ts"]))
    return merged


def _has_sufficient_calibration_samples(
    observations: Sequence[Mapping[str, Any]],
    min_samples: int,
) -> bool:
    """Return True once at least one BSSID has ``>= min_samples`` distinct live observations."""
    counts: Dict[str, int] = collections.defaultdict(int)
    for obs in _slice_post_reset_live_observations(observations):
        vecs = obs.get("bssid_vectors")
        if not isinstance(vecs, list):
            continue
        seen_bssids: Set[str] = set()
        for item in vecs:
            if not isinstance(item, Mapping):
                continue
            bssid = item.get("bssid")
            rssi = _coerce_float(item.get("rssi_dbm"))
            if not isinstance(bssid, str) or not bssid.strip() or rssi is None:
                continue
            key = bssid.strip().lower()
            if key in seen_bssids:
                continue
            seen_bssids.add(key)
            counts[key] += 1
            if counts[key] >= min_samples:
                return True
    return False


class RfRoomMapDaemon:
    """Isolated lab daemon for stationary multi-BSSID room-zone occupancy."""

    def __init__(
        self,
        *,
        motion_events_path: str = DEFAULT_MOTION_EVENTS_FILE,
        motion_state_path: str = DEFAULT_MOTION_STATE_FILE,
        phy_db_path: str = DEFAULT_PHY_DB_FILE,
        phy_jsonl_path: str = DEFAULT_PHY_JSONL_FILE,
        lte_dir: str = DEFAULT_LTE_DIR,
        lte_state_path: str = DEFAULT_LTE_STATE_FILE,
        rtl_dir: str = DEFAULT_RTL_DIR,
        sensor_state_path: str = DEFAULT_SENSOR_STATE_FILE,
        sensor_jsonl_path: str = DEFAULT_SENSOR_JSONL_FILE,
        baseline_path: str = DEFAULT_BASELINE_FILE,
        state_path: str = DEFAULT_STATE_FILE,
        events_writer: Optional[RotatingJsonlWriter] = None,
        window_s: float = DEFAULT_WINDOW_S,
        max_age_s: float = DEFAULT_MAX_AGE_S,
        link_threshold: float = DEFAULT_LINK_THRESHOLD,
        corr_threshold: float = DEFAULT_CORR_THRESHOLD,
        wall_time_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.motion_events_path = motion_events_path
        self.motion_state_path = motion_state_path
        self.phy_db_path = phy_db_path
        self.phy_jsonl_path = phy_jsonl_path
        self.lte_dir = lte_dir
        self.lte_state_path = lte_state_path
        self.rtl_dir = rtl_dir
        self.sensor_state_path = sensor_state_path
        self.sensor_jsonl_path = sensor_jsonl_path
        self.baseline_path = baseline_path
        self.state_path = state_path
        self.events_writer = events_writer or RotatingJsonlWriter(
            DEFAULT_EVENTS_FILE,
            max_total_bytes=DEFAULT_MAX_EVENTS_BYTES,
            backup_count=DEFAULT_BACKUP_COUNT,
        )
        self.window_s = require_positive_float(window_s, "window_s")
        self.max_age_s = require_positive_float(max_age_s, "max_age_s")
        self.link_threshold = require_positive_float(link_threshold, "link_threshold")
        self.corr_threshold = require_bounded_float(
            corr_threshold,
            "corr_threshold",
            min_value=-1.0,
            max_value=1.0,
            clamp=False,
        )
        self._wall_time = wall_time_fn
        self._sleep = sleep_fn
        self._stop = False
        self._obs_buffer: Dict[float, Dict[str, Any]] = {}
        self._event_log_status: str = EVENT_LOG_OK
        self._event_log_error: Optional[str] = None
        self._event_log_errno: Optional[int] = None
        self._event_log_dropped: int = 0

    def _record_event_log_result(self, append_res: JsonlAppendResult) -> None:
        if append_res.ok:
            self._event_log_status = EVENT_LOG_OK
            self._event_log_error = None
            self._event_log_errno = None
        else:
            self._event_log_status = EVENT_LOG_DEGRADED
            self._event_log_error = append_res.reason
            self._event_log_errno = append_res.errno
            self._event_log_dropped += 1

    def _event_log_health(self) -> Dict[str, Any]:
        return {
            "status": self._event_log_status,
            "reason": self._event_log_error or EVENT_LOG_OK,
            "errno": self._event_log_errno,
            "dropped_count": self._event_log_dropped,
            "path": self.events_writer.path,
        }

    def request_stop(self) -> None:
        self._stop = True

    def run_calibration(
        self,
        *,
        calibration_window_s: float = DEFAULT_CALIBRATION_WINDOW_S,
        min_samples: int = DEFAULT_CALIBRATION_MIN_SAMPLES,
        bssid_sector_map: Optional[Mapping[str, str]] = None,
        poll_interval_s: float = DEFAULT_CALIBRATION_POLL_INTERVAL_S,
    ) -> Dict[str, Any]:
        """Execute stationary empty-room calibration and persist room_baseline.json.

        Polls ``read_wifi_motion_observations`` repeatedly up to ``calibration_window_s``
        when the initial read contains fewer than ``min_samples`` distinct live
        observations per BSSID, stopping early once at least one BSSID reaches
        ``min_samples`` or when ``request_stop()`` is signaled.
        """
        valid_cal_window_s = require_positive_float(calibration_window_s, "calibration_window_s")
        valid_min_samples = require_int(min_samples, "min_samples", min_value=2, clamp=False)
        valid_poll_interval_s = require_positive_float(poll_interval_s, "poll_interval_s")

        start_now = float(self._wall_time())
        now = start_now
        slept_s = 0.0
        collected: Dict[float, Dict[str, Any]] = {}
        observations: List[Dict[str, Any]] = []

        while True:
            obs_batch, motion_reason = read_wifi_motion_observations(
                events_path=self.motion_events_path,
                state_path=self.motion_state_path,
                window_s=valid_cal_window_s,
                now=now,
            )
            if motion_reason == "OK" and obs_batch:
                observations = _merge_observation_buffer(
                    collected,
                    obs_batch,
                    now=now,
                    window_s=valid_cal_window_s,
                )
            else:
                if motion_reason in _NON_LIVE_RESET_REASONS:
                    collected.clear()
                observations = _merge_observation_buffer(
                    collected,
                    (),
                    now=now,
                    window_s=valid_cal_window_s,
                )

            if _has_sufficient_calibration_samples(observations, valid_min_samples):
                break
            if self._stop:
                break

            elapsed = max(max(0.0, now - start_now), slept_s)
            remaining = valid_cal_window_s - elapsed
            if remaining <= 0.0:
                break

            sleep_step = min(valid_poll_interval_s, remaining)
            self._sleep(sleep_step)
            slept_s += sleep_step
            now = float(self._wall_time())

        phy_meta, _phy_status = read_wifi_phy_metadata(
            db_path=self.phy_db_path,
            jsonl_path=self.phy_jsonl_path,
            now=now,
            max_age_s=self.max_age_s,
        )
        sensor_ad = read_sensor_orientation_adapter(
            state_file=self.sensor_state_path,
            jsonl_file=self.sensor_jsonl_path,
            now=now,
            max_age_s=valid_cal_window_s,
        )
        baseline = calibrate_room_baseline(
            observations,
            phy_metadata=phy_meta,
            sensor_adapter=sensor_ad,
            min_samples=valid_min_samples,
            window_s=valid_cal_window_s,
            bssid_sector_map=bssid_sector_map,
            now=now,
        )
        if baseline.get("status") == "CALIBRATED" or load_room_baseline(self.baseline_path) is None:
            save_room_baseline(baseline, self.baseline_path)
        return baseline

    def step(self) -> Dict[str, Any]:
        """Run one occupancy inference cycle, persist atomic state, and append JSONL event."""
        now = self._wall_time()
        baseline = load_room_baseline(self.baseline_path)
        raw_observations, motion_reason = read_wifi_motion_observations(
            events_path=self.motion_events_path,
            state_path=self.motion_state_path,
            window_s=self.window_s,
            now=now,
        )
        if motion_reason == "OK" and raw_observations:
            observations = _merge_observation_buffer(
                self._obs_buffer,
                raw_observations,
                now=now,
                window_s=self.window_s,
            )
        else:
            self._obs_buffer.clear()
            observations = []
        phy_meta, phy_status = read_wifi_phy_metadata(
            db_path=self.phy_db_path,
            jsonl_path=self.phy_jsonl_path,
            now=now,
            max_age_s=self.max_age_s,
        )
        lte_ad = read_lte_phy_adapter(
            lte_dir=self.lte_dir,
            state_file=self.lte_state_path,
            now=now,
            max_age_s=self.max_age_s,
        )
        rtl_ad = read_rtl_sdr_adapter(
            rtl_dir=self.rtl_dir,
            now=now,
            max_age_s=self.max_age_s,
        )
        base_orient = baseline.get("reference_orientation") if isinstance(baseline, Mapping) else None
        sensor_ad = read_sensor_orientation_adapter(
            state_file=self.sensor_state_path,
            jsonl_file=self.sensor_jsonl_path,
            baseline_orientation=base_orient,
            now=now,
            max_age_s=self.window_s,
        )

        snapshot = infer_room_occupancy(
            observations,
            baseline=baseline,
            phy_metadata=phy_meta,
            lte_adapter=lte_ad,
            rtl_adapter=rtl_ad,
            sensor_adapter=sensor_ad,
            link_threshold=self.link_threshold,
            corr_threshold=self.corr_threshold,
            now=now,
        )
        if snapshot["status"] == "STANDBY" and motion_reason != "OK":
            snapshot["reason"] = motion_reason
        snapshot["phy_status"] = phy_status

        append_res = self.events_writer.try_append(
            {
                "event": "room_map_snapshot",
                "ts": snapshot["ts"],
                "ts_epoch": snapshot["ts_epoch"],
                "status": snapshot["status"],
                "reason": snapshot["reason"],
                "calibrated": snapshot["calibrated"],
                "occupancy_zone": snapshot["occupancy_zone"],
                "confidence": snapshot["confidence"],
                "active_sectors": snapshot["active_sectors"],
                "position_2d": snapshot["position_2d"],
                "position_3d": snapshot["position_3d"],
                "bssid_count": snapshot["bssid_count"],
            }
        )
        self._record_event_log_result(append_res)
        snapshot["event_log"] = self._event_log_health()
        write_json_atomic(self.state_path, snapshot)
        return snapshot

    def run(
        self,
        *,
        interval_s: float = DEFAULT_INTERVAL_S,
        max_cycles: Optional[int] = None,
        duration_s: Optional[float] = None,
    ) -> int:
        valid_interval_s = require_positive_float(interval_s, "interval_s")
        valid_max_cycles = (
            require_int(max_cycles, "max_cycles", min_value=1, clamp=False)
            if max_cycles is not None
            else None
        )
        valid_duration_s = (
            require_positive_float(duration_s, "duration_s")
            if duration_s is not None
            else None
        )
        start = time.monotonic()
        cycles = 0
        while not self._stop:
            if valid_max_cycles is not None and cycles >= valid_max_cycles:
                break
            if valid_duration_s is not None and (time.monotonic() - start) >= valid_duration_s:
                break
            self.step()
            cycles += 1
            if valid_max_cycles is not None and cycles >= valid_max_cycles:
                break
            if valid_duration_s is not None and (time.monotonic() - start) >= valid_duration_s:
                break
            self._sleep(max(0.1, valid_interval_s))
        return cycles


def build_summary(
    state_path: str = DEFAULT_STATE_FILE,
    baseline_path: str = DEFAULT_BASELINE_FILE,
) -> Dict[str, Any]:
    """Read-only summary of latest room occupancy state and baseline."""
    state = load_json_opt(state_path)
    baseline = load_json_opt(baseline_path)
    if state is None:
        return {
            "status": "STANDBY",
            "reason": "STATE_FILE_MISSING",
            "occupancy_zone": ZONE_STANDBY,
            "confidence": None,
            "active_sectors": [],
            "bssid_count": 0,
            "calibrated": bool(baseline and baseline.get("status") == "CALIBRATED"),
            "baseline_bssid_count": int(baseline.get("bssid_count", 0)) if baseline else 0,
            "state_path": state_path,
        }
    out = dict(state)
    out["baseline_bssid_count"] = int(baseline.get("bssid_count", 0)) if baseline else 0
    return out


def format_summary(summary: Mapping[str, Any]) -> str:
    """Format a read-only room-map summary for terminal output."""
    return "\n".join(
        [
            "=== RF Room Map Summary (read-only) ===",
            f"Status      : {summary.get('status')} (reason={summary.get('reason')})",
            f"Zone        : {summary.get('occupancy_zone')} | Confidence: {summary.get('confidence')}",
            f"Sectors     : {summary.get('active_sectors') or []}",
            f"Calibrated  : {summary.get('calibrated')} (baseline_bssids={summary.get('baseline_bssid_count', 0)}, live_bssids={summary.get('bssid_count', 0)})",
            f"Position 2D : {summary.get('position_2d')} | 3D: {summary.get('position_3d')}",
        ]
    )


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def _argparse_bounded_int(*, min_value: int, name: str) -> Callable[[str], int]:
    """Return an argparse ``type=`` converter enforcing integer >= ``min_value``."""

    def _convert(raw: str) -> int:
        try:
            return require_int(raw, name, min_value=min_value, clamp=False)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    return _convert


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Isolated stationary multi-BSSID spatial perturbation & room-zone occupancy engine."
    )
    p.add_argument("--motion-events", default=DEFAULT_MOTION_EVENTS_FILE, help="wifi_motion_lab JSONL path")
    p.add_argument("--motion-state", default=DEFAULT_MOTION_STATE_FILE, help="wifi_motion_lab state JSON path")
    p.add_argument("--phy-db", default=DEFAULT_PHY_DB_FILE, help="wifi_phy_probe SQLite DB path (read-only)")
    p.add_argument("--phy-jsonl", default=DEFAULT_PHY_JSONL_FILE, help="wifi_phy_probe optional JSONL path")
    p.add_argument("--lte-dir", default=DEFAULT_LTE_DIR, help="Optional lte_phy_tap JSONL directory")
    p.add_argument("--lte-state", default=DEFAULT_LTE_STATE_FILE, help="Optional lte_phy_tap state JSON path")
    p.add_argument("--rtl-dir", default=DEFAULT_RTL_DIR, help="Optional rtl_sdr lab directory")
    p.add_argument("--sensor-state", default=DEFAULT_SENSOR_STATE_FILE, help="Optional sensor_probe state JSON path")
    p.add_argument("--sensor-jsonl", default=DEFAULT_SENSOR_JSONL_FILE, help="Optional sensor_probe JSONL path")
    p.add_argument("--baseline-file", default=DEFAULT_BASELINE_FILE, help="Output room baseline JSON path")
    p.add_argument("--state-file", default=DEFAULT_STATE_FILE, help="Output atomic room-map state JSON path")
    p.add_argument("--events-file", default=DEFAULT_EVENTS_FILE, help="Output rotating JSONL events path")
    p.add_argument("--lockfile", default=DEFAULT_LOCKFILE, help="Non-blocking flock single-instance lockfile")
    p.add_argument("--window-s", type=argparse_positive_float, default=DEFAULT_WINDOW_S, help="Observation sliding window seconds")
    p.add_argument("--max-age-s", type=argparse_positive_float, default=DEFAULT_MAX_AGE_S, help="Max age for optional adapter logs")
    p.add_argument("--link-threshold", type=argparse_positive_float, default=DEFAULT_LINK_THRESHOLD, help="Weighted per-link perturbation threshold")
    p.add_argument(
        "--corr-threshold",
        type=argparse_bounded_float(min_value=-1.0, max_value=1.0, name="corr-threshold"),
        default=DEFAULT_CORR_THRESHOLD,
        help="Pairwise correlation clustering threshold",
    )
    p.add_argument(
        "--max-events-bytes",
        type=_argparse_bounded_int(min_value=256, name="max-events-bytes"),
        default=DEFAULT_MAX_EVENTS_BYTES,
        help="Rotating JSONL byte cap",
    )
    p.add_argument(
        "--backup-count",
        type=_argparse_bounded_int(min_value=0, name="backup-count"),
        default=DEFAULT_BACKUP_COUNT,
        help="Rotating JSONL backup count",
    )
    p.add_argument("--calibrate", action="store_true", help="Run stationary empty-room baseline calibration and exit")
    p.add_argument(
        "--calibration-window-s",
        type=argparse_positive_float,
        default=DEFAULT_CALIBRATION_WINDOW_S,
        help="Calibration window seconds",
    )
    p.add_argument(
        "--min-calibration-samples",
        type=_argparse_bounded_int(min_value=2, name="min-calibration-samples"),
        default=DEFAULT_CALIBRATION_MIN_SAMPLES,
        help="Min samples per BSSID for calibration",
    )
    p.add_argument("--once", action="store_true", help="Run a single inference cycle and exit")
    p.add_argument("--interval", type=argparse_positive_float, default=DEFAULT_INTERVAL_S, help="Loop interval seconds")
    p.add_argument("--duration", type=argparse_positive_float, default=None, help="Optional max runtime seconds")
    p.add_argument(
        "--max-cycles",
        type=_argparse_bounded_int(min_value=1, name="max-cycles"),
        default=None,
        help="Optional max inference cycles",
    )
    p.add_argument("--summary", action="store_true", help="Read-only summary mode (no lock required)")
    p.add_argument("--json", action="store_true", help="Emit JSON output (with --summary, --once, or --calibrate)")
    add_banner_args(p)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.summary:
        summary = build_summary(
            state_path=args.state_file,
            baseline_path=args.baseline_file,
        )
        if args.json:
            print(json.dumps(summary, indent=2, sort_keys=True), flush=True)
        else:
            print_brand_banner(
                "rf-room-map",
                "RF Room Map Summary (read-only)",
                json_mode=args.json,
                quiet=args.quiet,
                no_banner=args.no_banner,
            )
            print(format_summary(summary), flush=True)
        return 0

    if args.backup_count > 0 and args.max_events_bytes < 512:
        parser.error(
            f"Invalid --max-events-bytes: must be >= 512 when --backup-count > 0 "
            f"(got max_events_bytes={args.max_events_bytes}, backup_count={args.backup_count})"
        )

    lock = LabInstanceLock(args.lockfile)
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        print(
            f"[rf_room_map] status={lock_res.status} reason={lock_res.reason} "
            f"lock={args.lockfile} owner_pid={lock_res.owner_pid}",
            flush=True,
        )
        return 0

    if args.backup_count == 0:
        writer = RotatingJsonlWriter(
            path=args.events_file,
            max_file_bytes=args.max_events_bytes,
            max_total_bytes=args.max_events_bytes,
            backup_count=0,
        )
    else:
        writer = RotatingJsonlWriter(
            path=args.events_file,
            max_total_bytes=args.max_events_bytes,
            backup_count=args.backup_count,
        )
    daemon = RfRoomMapDaemon(
        motion_events_path=args.motion_events,
        motion_state_path=args.motion_state,
        phy_db_path=args.phy_db,
        phy_jsonl_path=args.phy_jsonl,
        lte_dir=args.lte_dir,
        lte_state_path=args.lte_state,
        rtl_dir=args.rtl_dir,
        sensor_state_path=args.sensor_state,
        sensor_jsonl_path=args.sensor_jsonl,
        baseline_path=args.baseline_file,
        state_path=args.state_file,
        events_writer=writer,
        window_s=args.window_s,
        max_age_s=args.max_age_s,
        link_threshold=args.link_threshold,
        corr_threshold=args.corr_threshold,
    )

    def _handle_sig(_signum: int, _frame: Any) -> None:
        daemon.request_stop()

    old_sigint = signal.getsignal(signal.SIGINT)
    old_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    try:
        if args.calibrate:
            baseline = daemon.run_calibration(
                calibration_window_s=args.calibration_window_s,
                min_samples=args.min_calibration_samples,
            )
            if args.json:
                print(json.dumps(baseline, indent=2, sort_keys=True), flush=True)
            else:
                print_brand_banner(
                    "rf-room-map",
                    "RF Room Map Calibration",
                    json_mode=args.json,
                    quiet=args.quiet,
                    no_banner=args.no_banner,
                )
                print(
                    f"[rf_room_map] calibration status={baseline['status']} "
                    f"reason={baseline['reason']} bssids={baseline['bssid_count']}",
                    flush=True,
                )
            return 0

        if args.once:
            snap = daemon.step()
            if args.json:
                print(json.dumps(snap, indent=2, sort_keys=True), flush=True)
            else:
                print_brand_banner(
                    "rf-room-map",
                    "RF Room Map",
                    json_mode=args.json,
                    quiet=args.quiet,
                    no_banner=args.no_banner,
                )
                print(
                    f"[rf_room_map] status={snap['status']} zone={snap['occupancy_zone']} "
                    f"confidence={snap['confidence']} sectors={snap['active_sectors']}",
                    flush=True,
                )
            return 0

        print_brand_banner(
            "rf-room-map",
            "RF Room Map",
            json_mode=args.json,
            quiet=args.quiet,
            no_banner=args.no_banner,
        )
        daemon.run(
            interval_s=args.interval,
            max_cycles=args.max_cycles,
            duration_s=args.duration,
        )
    finally:
        signal.signal(signal.SIGINT, old_sigint)
        signal.signal(signal.SIGTERM, old_sigterm)
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
