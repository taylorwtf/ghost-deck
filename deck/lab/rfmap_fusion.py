#!/usr/bin/env python3
"""Isolated 1 Hz multi-radio stationary fusion worker for Ghost Deck lab.

Correlates independent stationary radio telemetry streams over a shared sliding
window (default 10 seconds) without modifying any production or upstream lab
store:
- Wi-Fi multipath motion state (`wifi_motion_state.json`, including
  `per_bssid_metrics`)
- Wi-Fi PHY probe store (`wifi_phy.db`, strictly read-only SQLite URI mode)
- LTE `0xB112` antenna RSSI tap (`lte_phy_tap_state.json` + `phy_tap/*.jsonl`)
- Optional BLE RSSI telemetry (JSON state or JSONL stream)

Operating guarantees:
- ZERO-MOCK: Every metric is computed strictly from live measured upstream
  telemetry. Missing, stale, or offline radio modalities report explicit
  `STANDBY` with null perturbation scores and zero synthetic samples.
- OFFLINE-FIRST: Python 3 standard library only; zero network calls.
- SELF-HEALING: Tolerates missing/corrupt upstream files, SQLite contention,
  and upstream restarts without crashing.
- ISOLATED: Read-only access to all upstream lab stores; never touches `rf.db`
  or `:8400`. Protected by `LabInstanceLock` and bounded disk rotation via
  `deck/lab/runtime.py`.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import signal
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

try:
    from deck.lab.runtime import (
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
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
        LabInstanceLock,
        RotatingJsonlWriter,
        STANDBY_LOCK_CONTENDED,
        lab_runtime_path,
        load_json_opt,
        utc_iso,
        write_json_atomic,
    )

DEFAULT_STATE_FILE = str(lab_runtime_path("rfmap_fusion", "rfmap_fusion_state.json"))
DEFAULT_EVENTS_FILE = str(lab_runtime_path("rfmap_fusion", "rfmap_fusion_events.jsonl"))
DEFAULT_LOCKFILE = str(lab_runtime_path("rfmap_fusion", "rfmap_fusion.lock"))

DEFAULT_WIFI_MOTION_STATE = str(
    lab_runtime_path("wifi_motion_lab", "wifi_motion_state.json")
)
DEFAULT_WIFI_PHY_DB = str(lab_runtime_path("wifi_phy_probe", "wifi_phy.db"))
DEFAULT_LTE_STATE_FILE = str(
    lab_runtime_path("lte_phy_tap", "lte_phy_tap_state.json")
)
DEFAULT_LTE_JSONL_DIR = str(lab_runtime_path("lte_phy_tap", "phy_tap"))

DEFAULT_POLL_HZ = 1.0
DEFAULT_WINDOW_S = 10.0
DEFAULT_STALE_AFTER_S = 15.0
DEFAULT_OCCUPANCY_THRESHOLD = 0.55

DEFAULT_WIFI_VAR_THRESHOLD = 1.5
DEFAULT_WIFI_Z_THRESHOLD = 2.5
DEFAULT_WIFI_MIN_STD_DBM = 0.5

DEFAULT_LTE_VAR_THRESHOLD = 1.5
DEFAULT_LTE_Z_THRESHOLD = 2.5
DEFAULT_LTE_MIN_STD_DBM = 0.5
DEFAULT_LTE_MIN_SAMPLES = 3

DEFAULT_BLE_VAR_THRESHOLD = 2.0
DEFAULT_BLE_Z_THRESHOLD = 2.5
DEFAULT_BLE_MIN_STD_DBM = 0.75
DEFAULT_BLE_MIN_SAMPLES = 2

DEFAULT_MAX_ACTIVE_LINKS = 32
DEFAULT_MAX_EVENTS_BYTES = 5 * 1024 * 1024  # 5 MiB total cap
DEFAULT_BACKUP_COUNT = 1

_MAX_TAIL_BYTES = 256 * 1024
_MAX_LTE_TAIL_FILES = 2
_FUTURE_SKEW_TOLERANCE_S = 5.0

MIN_WIFI_RSSI_DBM = -120.0
MAX_WIFI_RSSI_DBM = -1.0
MIN_LTE_RSSI_DBM = -140.0
MAX_LTE_RSSI_DBM = -20.0
MIN_BLE_RSSI_DBM = -120.0
MAX_BLE_RSSI_DBM = -1.0


def _is_finite_in_range(value: Any, lo: float, hi: float) -> bool:
    if value is None or isinstance(value, bool):
        return False
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return math.isfinite(v) and lo <= v <= hi


def _sample_stats(
    values: Sequence[float],
    min_std: float,
) -> Tuple[float, float, float, float]:
    """Return (mean, variance, std, latest_z_score) for a sequence of >= 2 floats."""
    n = len(values)
    mean = sum(values) / n
    var = sum((x - mean) ** 2 for x in values) / max(1, n - 1)
    std = math.sqrt(var)
    # Compare latest sample against prior window mean when n >= 3 so a sudden
    # jump isn't diluted by itself in small windows.
    if n >= 3:
        prior = values[:-1]
        p_mean = sum(prior) / len(prior)
        p_var = sum((x - p_mean) ** 2 for x in prior) / max(1, len(prior) - 1)
        denom = max(math.sqrt(p_var), min_std)
        z_score = (values[-1] - p_mean) / denom
    else:
        denom = max(std, min_std)
        z_score = (values[-1] - mean) / denom
    return mean, var, std, z_score


def compute_perturbation_score(
    variance: Optional[float],
    z_score: Optional[float],
    *,
    var_threshold: float,
    z_threshold: float,
) -> Tuple[Optional[float], bool]:
    """Map (variance, z_score) into a bounded perturbation score in [0.0, 1.0].

    Returns ``(score, perturbed)`` where ``score`` is ``None`` if both inputs
    are ``None``.
    """
    ratios: List[float] = []
    perturbed = False
    if variance is not None and math.isfinite(variance):
        v = max(0.0, float(variance))
        ratios.append(v / max(1e-6, var_threshold))
        if v >= var_threshold:
            perturbed = True
    if z_score is not None and math.isfinite(z_score):
        az = abs(float(z_score))
        ratios.append(az / max(1e-6, z_threshold))
        if az >= z_threshold:
            perturbed = True

    if not ratios:
        return None, False

    raw_strength = max(ratios)
    score = 1.0 - math.exp(-1.05 * raw_strength)
    return round(max(0.0, min(1.0, score)), 4), perturbed


def _read_jsonl_tail(path: str, max_bytes: int = _MAX_TAIL_BYTES) -> List[Dict[str, Any]]:
    """Read up to the last ``max_bytes`` of a JSONL file without loading full archives."""
    if not os.path.isfile(path):
        return []
    out: List[Dict[str, Any]] = []
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            truncated = False
            if size > max_bytes:
                fh.seek(size - max_bytes)
                truncated = True
            raw = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []

    lines = raw.splitlines()
    if truncated and lines:
        lines = lines[1:]

    for line in lines:
        text = line.strip()
        if not text:
            continue
        try:
            obj = json.loads(text)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


# ---------------------------------------------------------------------------
# Read-only upstream radio source readers
# ---------------------------------------------------------------------------


def read_wifi_motion_source(
    state_path: str,
    *,
    now: float,
    stale_after_s: float = DEFAULT_STALE_AFTER_S,
) -> Dict[str, Any]:
    """Read-only loader for ``wifi_motion_state.json``."""
    if not state_path or not os.path.isfile(state_path):
        return {
            "status": "STANDBY",
            "reason": "WIFI_MOTION_MISSING",
            "motion_state": "STANDBY",
            "sensing_mode": "standby",
            "age_s": None,
            "per_bssid_metrics": [],
            "scalar": None,
        }

    data = load_json_opt(state_path)
    if data is None:
        return {
            "status": "STANDBY",
            "reason": "WIFI_MOTION_UNREADABLE",
            "motion_state": "STANDBY",
            "sensing_mode": "standby",
            "age_s": None,
            "per_bssid_metrics": [],
            "scalar": None,
        }

    ts_epoch = data.get("ts_epoch")
    age_s: Optional[float] = None
    if isinstance(ts_epoch, (int, float)) and math.isfinite(ts_epoch):
        age_s = round(max(0.0, now - float(ts_epoch)), 3)
        if age_s > stale_after_s:
            return {
                "status": "STANDBY",
                "reason": "WIFI_MOTION_STALE",
                "motion_state": str(data.get("state", "STANDBY")),
                "sensing_mode": str(data.get("sensing_mode", "standby")),
                "age_s": age_s,
                "per_bssid_metrics": [],
                "scalar": None,
            }

    link_status = str(data.get("link_status", "STANDBY")).upper()
    motion_state = str(data.get("state", "STANDBY")).upper()
    reason = str(data.get("reason", "OK"))

    if link_status != "LIVE" or motion_state == "STANDBY":
        return {
            "status": "STANDBY",
            "reason": reason or "WIFI_MOTION_STANDBY",
            "motion_state": motion_state,
            "sensing_mode": str(data.get("sensing_mode", "standby")),
            "age_s": age_s,
            "per_bssid_metrics": [],
            "scalar": None,
        }

    per_bssid: List[Dict[str, Any]] = []
    raw_list = data.get("per_bssid_metrics")
    if isinstance(raw_list, list):
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            bssid = entry.get("bssid")
            rssi = entry.get("rssi_dbm")
            if not isinstance(bssid, str) or not bssid.strip():
                continue
            if not _is_finite_in_range(rssi, MIN_WIFI_RSSI_DBM, MAX_WIFI_RSSI_DBM):
                continue
            var_val = entry.get("variance")
            z_val = entry.get("z_score")
            per_bssid.append(
                {
                    "bssid": bssid.strip().lower(),
                    "rssi_dbm": round(float(rssi), 3),
                    "variance": (
                        round(float(var_val), 4)
                        if isinstance(var_val, (int, float)) and not isinstance(var_val, bool) and math.isfinite(var_val)
                        else None
                    ),
                    "z_score": (
                        round(float(z_val), 4)
                        if isinstance(z_val, (int, float)) and not isinstance(z_val, bool) and math.isfinite(z_val)
                        else None
                    ),
                }
            )

    scalar: Optional[Dict[str, Any]] = None
    scalar_rssi = data.get("rssi_dbm")
    scalar_var = data.get("variance")
    scalar_z = data.get("z_score")
    if _is_finite_in_range(scalar_rssi, MIN_WIFI_RSSI_DBM, MAX_WIFI_RSSI_DBM) and (
        isinstance(scalar_var, (int, float)) or isinstance(scalar_z, (int, float))
    ):
        raw_bssid = data.get("bssid")
        bssid_norm = (
            raw_bssid.strip().lower()
            if isinstance(raw_bssid, str) and raw_bssid.strip()
            else None
        )
        scalar = {
            "bssid": bssid_norm,
            "interface": str(data.get("interface") or "wlan0"),
            "rssi_dbm": round(float(scalar_rssi), 3),
            "variance": (
                round(float(scalar_var), 4)
                if isinstance(scalar_var, (int, float)) and not isinstance(scalar_var, bool) and math.isfinite(scalar_var)
                else None
            ),
            "z_score": (
                round(float(scalar_z), 4)
                if isinstance(scalar_z, (int, float)) and not isinstance(scalar_z, bool) and math.isfinite(scalar_z)
                else None
            ),
            "window_samples": data.get("short_window_samples") or data.get("window_samples"),
        }

    return {
        "status": "LIVE",
        "reason": reason,
        "motion_state": motion_state,
        "sensing_mode": str(data.get("sensing_mode", "associated")),
        "age_s": age_s,
        "per_bssid_metrics": per_bssid,
        "scalar": scalar,
    }


def read_wifi_phy_db(
    db_path: str,
    *,
    now: float,
    window_s: float = DEFAULT_WINDOW_S,
    min_std_dbm: float = DEFAULT_WIFI_MIN_STD_DBM,
) -> Dict[str, Any]:
    """Strictly read-only query against ``wifi_phy.db`` ``bss_phy`` table.

    Never creates or writes to ``db_path``. Returns ``STANDBY`` when the DB is
    absent, unreadable, or has no fresh samples inside ``[now - window_s, now]``.
    """
    if not db_path or not os.path.isfile(db_path):
        return {
            "status": "STANDBY",
            "reason": "WIFI_PHY_DB_MISSING",
            "bssid_metrics": {},
            "bssid_metadata": {},
            "sample_count": 0,
        }

    cutoff = now - max(1.0, float(window_s))
    upper = now + _FUTURE_SKEW_TOLERANCE_S
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=0.5)
        cur = conn.execute(
            "SELECT ts, bssid, ssid, freq, rssi, noise, snr, width, "
            "ftm_responder, ftm_initiator "
            "FROM bss_phy WHERE ts >= ? AND ts <= ? ORDER BY ts ASC",
            (cutoff, upper),
        )
        rows = cur.fetchall()
    except sqlite3.Error as exc:
        return {
            "status": "STANDBY",
            "reason": f"WIFI_PHY_DB_ERROR:{type(exc).__name__}",
            "bssid_metrics": {},
            "bssid_metadata": {},
            "sample_count": 0,
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    if not rows:
        return {
            "status": "STANDBY",
            "reason": "WIFI_PHY_DB_NO_FRESH_SAMPLES",
            "bssid_metrics": {},
            "bssid_metadata": {},
            "sample_count": 0,
        }

    series: Dict[str, List[float]] = {}
    metadata: Dict[str, Dict[str, Any]] = {}
    valid_samples = 0

    for row in rows:
        _ts, bssid_raw, ssid, freq, rssi, noise, snr, width, ftm_r, ftm_i = row
        if not isinstance(bssid_raw, str) or not bssid_raw.strip():
            continue
        if not _is_finite_in_range(rssi, MIN_WIFI_RSSI_DBM, MAX_WIFI_RSSI_DBM):
            continue
        bssid = bssid_raw.strip().lower()
        series.setdefault(bssid, []).append(float(rssi))
        valid_samples += 1
        meta: Dict[str, Any] = {}
        if ssid:
            meta["ssid"] = str(ssid)
        if freq is not None:
            meta["freq_mhz"] = int(freq)
        if noise is not None:
            meta["noise_dbm"] = int(noise)
        if snr is not None:
            meta["snr_db"] = int(snr)
        if width is not None:
            meta["width"] = str(width)
        if ftm_r is not None:
            meta["ftm_responder"] = bool(ftm_r)
        if ftm_i is not None:
            meta["ftm_initiator"] = bool(ftm_i)
        metadata[bssid] = meta

    bssid_metrics: Dict[str, Dict[str, Any]] = {}
    for bssid, vals in series.items():
        if len(vals) >= 2:
            _mean, var, _std, z_val = _sample_stats(vals, min_std=min_std_dbm)
            bssid_metrics[bssid] = {
                "bssid": bssid,
                "rssi_dbm": round(vals[-1], 3),
                "variance": round(var, 4),
                "z_score": round(z_val, 4),
                "sample_count": len(vals),
            }

    if not bssid_metrics and not metadata:
        return {
            "status": "STANDBY",
            "reason": "WIFI_PHY_DB_NO_VALID_RSSI",
            "bssid_metrics": {},
            "bssid_metadata": {},
            "sample_count": 0,
        }

    return {
        "status": "LIVE",
        "reason": "OK",
        "bssid_metrics": bssid_metrics,
        "bssid_metadata": metadata,
        "sample_count": valid_samples,
    }


def read_lte_phy_tap_source(
    state_path: str,
    jsonl_dir: str,
    *,
    now: float,
    window_s: float = DEFAULT_WINDOW_S,
    stale_after_s: float = DEFAULT_STALE_AFTER_S,
    min_samples: int = DEFAULT_LTE_MIN_SAMPLES,
    min_std_dbm: float = DEFAULT_LTE_MIN_STD_DBM,
    var_threshold: float = DEFAULT_LTE_VAR_THRESHOLD,
    z_threshold: float = DEFAULT_LTE_Z_THRESHOLD,
) -> Dict[str, Any]:
    """Read-only LTE ``0xB112`` antenna RSSI perturbation evaluator."""
    state_data = load_json_opt(state_path) if state_path else None
    sim_state: Optional[str] = None
    state_age_s: Optional[float] = None

    if state_data is not None:
        sim_state = state_data.get("sim")
        tap_status = str(state_data.get("status", "STANDBY")).upper()
        tap_reason = str(state_data.get("reason", "LTE_TAP_STANDBY"))
        ts_ref = state_data.get("last_frame_ts") or state_data.get("ts")
        if isinstance(ts_ref, (int, float)) and math.isfinite(ts_ref):
            state_age_s = round(max(0.0, now - float(ts_ref)), 3)

        if tap_status != "LIVE":
            return {
                "status": "STANDBY",
                "reason": tap_reason or "LTE_TAP_STANDBY",
                "perturbation_score": None,
                "perturbed": False,
                "sample_count": 0,
                "rssi_ant0_dbm": None,
                "variance": None,
                "z_score": None,
                "sim": sim_state,
                "age_s": state_age_s,
                "links": [],
            }
        if state_age_s is not None and state_age_s > stale_after_s:
            return {
                "status": "STANDBY",
                "reason": "LTE_TAP_STALE",
                "perturbation_score": None,
                "perturbed": False,
                "sample_count": 0,
                "rssi_ant0_dbm": None,
                "variance": None,
                "z_score": None,
                "sim": sim_state,
                "age_s": state_age_s,
                "links": [],
            }

    if not jsonl_dir or not os.path.isdir(jsonl_dir):
        return {
            "status": "STANDBY",
            "reason": "LTE_JSONL_DIR_MISSING" if state_data is not None else "LTE_TAP_OFFLINE",
            "perturbation_score": None,
            "perturbed": False,
            "sample_count": 0,
            "rssi_ant0_dbm": None,
            "variance": None,
            "z_score": None,
            "sim": sim_state,
            "age_s": state_age_s,
            "links": [],
        }

    try:
        jsonl_files = sorted(
            os.path.join(jsonl_dir, name)
            for name in os.listdir(jsonl_dir)
            if name.endswith(".jsonl") and os.path.isfile(os.path.join(jsonl_dir, name))
        )
    except OSError:
        jsonl_files = []

    if not jsonl_files:
        return {
            "status": "STANDBY",
            "reason": "LTE_NO_CAPTURE_FILES" if state_data is not None else "LTE_TAP_OFFLINE",
            "perturbation_score": None,
            "perturbed": False,
            "sample_count": 0,
            "rssi_ant0_dbm": None,
            "variance": None,
            "z_score": None,
            "sim": sim_state,
            "age_s": state_age_s,
            "links": [],
        }

    cutoff = now - max(1.0, float(window_s))
    upper = now + _FUTURE_SKEW_TOLERANCE_S

    ant0_samples: List[Tuple[float, float]] = []
    ant1_samples: List[Tuple[float, float]] = []
    latest_sim = sim_state

    for path in jsonl_files[-_MAX_LTE_TAIL_FILES:]:
        for rec in _read_jsonl_tail(path):
            if rec.get("type") != "phy_0xb112":
                continue
            rx_ts = rec.get("rx_ts")
            if not isinstance(rx_ts, (int, float)) or not math.isfinite(rx_ts):
                continue
            ts_f = float(rx_ts)
            if ts_f < cutoff or ts_f > upper:
                continue
            if rec.get("sim") is not None:
                latest_sim = str(rec.get("sim"))
            r0 = rec.get("rssi_ant0_dbm")
            if _is_finite_in_range(r0, MIN_LTE_RSSI_DBM, MAX_LTE_RSSI_DBM):
                ant0_samples.append((ts_f, float(r0)))
            r1 = rec.get("rssi_ant1_uncertified_dbm")
            if _is_finite_in_range(r1, MIN_LTE_RSSI_DBM, MAX_LTE_RSSI_DBM):
                ant1_samples.append((ts_f, float(r1)))

    ant0_samples.sort(key=lambda item: item[0])
    ant1_samples.sort(key=lambda item: item[0])

    if len(ant0_samples) < max(2, int(min_samples)):
        reason = (
            "LTE_INSUFFICIENT_SAMPLES"
            if ant0_samples or state_data is not None
            else "LTE_TAP_OFFLINE"
        )
        return {
            "status": "STANDBY",
            "reason": reason,
            "perturbation_score": None,
            "perturbed": False,
            "sample_count": len(ant0_samples),
            "rssi_ant0_dbm": round(ant0_samples[-1][1], 3) if ant0_samples else None,
            "variance": None,
            "z_score": None,
            "sim": latest_sim,
            "age_s": round(max(0.0, now - ant0_samples[-1][0]), 3) if ant0_samples else state_age_s,
            "links": [],
        }

    vals0 = [v for _, v in ant0_samples]
    _mean0, var0, _std0, z0 = _sample_stats(vals0, min_std=min_std_dbm)
    score0, perturbed0 = compute_perturbation_score(
        var0,
        z0,
        var_threshold=var_threshold,
        z_threshold=z_threshold,
    )

    links: List[Dict[str, Any]] = [
        {
            "radio": "lte",
            "link_id": "lte:0xb112:ant0",
            "rssi_dbm": round(vals0[-1], 3),
            "variance": round(var0, 4),
            "z_score": round(z0, 4),
            "perturbation_score": score0,
            "perturbed": perturbed0,
            "sample_count": len(vals0),
            "metadata": {
                "log_code": "0xB112",
                "cert": "field_verified_off17",
                "sim": latest_sim,
            },
        }
    ]

    # Include uncertified 2nd antenna as auxiliary link metadata when enough samples exist
    if len(ant1_samples) >= max(2, int(min_samples)):
        vals1 = [v for _, v in ant1_samples]
        _mean1, var1, _std1, z1 = _sample_stats(vals1, min_std=min_std_dbm)
        score1, perturbed1 = compute_perturbation_score(
            var1,
            z1,
            var_threshold=var_threshold,
            z_threshold=z_threshold,
        )
        links.append(
            {
                "radio": "lte",
                "link_id": "lte:0xb112:ant1_uncertified",
                "rssi_dbm": round(vals1[-1], 3),
                "variance": round(var1, 4),
                "z_score": round(z1, 4),
                "perturbation_score": score1,
                "perturbed": perturbed1,
                "sample_count": len(vals1),
                "metadata": {
                    "log_code": "0xB112",
                    "cert": "uncertified_off22_plausible_second_antenna",
                    "sim": latest_sim,
                },
            }
        )

    return {
        "status": "LIVE",
        "reason": "OK",
        "perturbation_score": score0,
        "perturbed": perturbed0,
        "sample_count": len(vals0),
        "rssi_ant0_dbm": round(vals0[-1], 3),
        "variance": round(var0, 4),
        "z_score": round(z0, 4),
        "sim": latest_sim,
        "age_s": round(max(0.0, now - ant0_samples[-1][0]), 3),
        "links": links,
    }


def read_ble_telemetry_source(
    ble_path: Optional[str],
    *,
    now: float,
    window_s: float = DEFAULT_WINDOW_S,
    stale_after_s: float = DEFAULT_STALE_AFTER_S,
    min_samples: int = DEFAULT_BLE_MIN_SAMPLES,
    min_std_dbm: float = DEFAULT_BLE_MIN_STD_DBM,
    var_threshold: float = DEFAULT_BLE_VAR_THRESHOLD,
    z_threshold: float = DEFAULT_BLE_Z_THRESHOLD,
) -> Dict[str, Any]:
    """Optional read-only BLE RSSI telemetry evaluator.

    Supports either:
    - A JSONL stream of ``{"ts": <epoch>, "addr": "<mac>", "rssi_dbm": -65}``
      (also accepting ``ts_epoch``/``rx_ts``, ``mac``/``id``/``device_id``, and ``rssi``).
    - A JSON state object with ``ts``/``ts_epoch`` and ``samples`` or ``devices`` list.

    When unconfigured or absent, reports explicit ``STANDBY`` with zero synthetic data.
    """
    if not ble_path:
        return {
            "status": "STANDBY",
            "reason": "BLE_SOURCE_UNCONFIGURED",
            "perturbation_score": None,
            "perturbed": False,
            "link_count": 0,
            "perturbed_link_count": 0,
            "links": [],
        }

    if not os.path.isfile(ble_path):
        return {
            "status": "STANDBY",
            "reason": "BLE_FILE_MISSING",
            "perturbation_score": None,
            "perturbed": False,
            "link_count": 0,
            "perturbed_link_count": 0,
            "links": [],
        }

    cutoff = now - max(1.0, float(window_s))
    upper = now + _FUTURE_SKEW_TOLERANCE_S
    records: List[Dict[str, Any]] = []

    if ble_path.endswith(".jsonl"):
        records = _read_jsonl_tail(ble_path)
    else:
        obj = load_json_opt(ble_path)
        if obj is None:
            return {
                "status": "STANDBY",
                "reason": "BLE_UNREADABLE",
                "perturbation_score": None,
                "perturbed": False,
                "link_count": 0,
                "perturbed_link_count": 0,
                "links": [],
            }
        if str(obj.get("status", "LIVE")).upper() == "STANDBY":
            return {
                "status": "STANDBY",
                "reason": str(obj.get("reason", "BLE_STANDBY")),
                "perturbation_score": None,
                "perturbed": False,
                "link_count": 0,
                "perturbed_link_count": 0,
                "links": [],
            }
        ts_obj = obj.get("ts_epoch") if obj.get("ts_epoch") is not None else obj.get("ts")
        if isinstance(ts_obj, (int, float)) and math.isfinite(ts_obj):
            if now - float(ts_obj) > stale_after_s:
                return {
                    "status": "STANDBY",
                    "reason": "BLE_STALE",
                    "perturbation_score": None,
                    "perturbed": False,
                    "link_count": 0,
                    "perturbed_link_count": 0,
                    "links": [],
                }
        raw_items = obj.get("samples") or obj.get("devices") or []
        if isinstance(raw_items, list):
            for item in raw_items:
                if isinstance(item, dict):
                    records.append(item)

    series: Dict[str, List[Tuple[float, float]]] = {}
    precomputed: Dict[str, Dict[str, Any]] = {}

    for rec in records:
        addr = rec.get("addr") or rec.get("mac") or rec.get("device_id") or rec.get("id")
        if not isinstance(addr, str) or not addr.strip():
            continue
        dev_id = addr.strip().lower()
        rssi = rec.get("rssi_dbm") if rec.get("rssi_dbm") is not None else rec.get("rssi")
        if not _is_finite_in_range(rssi, MIN_BLE_RSSI_DBM, MAX_BLE_RSSI_DBM):
            continue

        ts_val = (
            rec.get("ts_epoch")
            if rec.get("ts_epoch") is not None
            else (rec.get("ts") if rec.get("ts") is not None else rec.get("rx_ts"))
        )
        if isinstance(ts_val, (int, float)) and math.isfinite(ts_val):
            ts_f = float(ts_val)
            if ts_f < cutoff or ts_f > upper:
                continue
            series.setdefault(dev_id, []).append((ts_f, float(rssi)))
        elif rec.get("variance") is not None or rec.get("z_score") is not None:
            precomputed[dev_id] = {
                "rssi_dbm": float(rssi),
                "variance": rec.get("variance"),
                "z_score": rec.get("z_score"),
                "sample_count": rec.get("sample_count", 1),
            }

    links: List[Dict[str, Any]] = []
    for dev_id, pts in series.items():
        pts.sort(key=lambda item: item[0])
        if len(pts) < max(2, int(min_samples)):
            continue
        vals = [v for _, v in pts]
        _mean, var, _std, z_val = _sample_stats(vals, min_std=min_std_dbm)
        score, perturbed = compute_perturbation_score(
            var, z_val, var_threshold=var_threshold, z_threshold=z_threshold
        )
        links.append(
            {
                "radio": "ble",
                "link_id": f"ble:{dev_id}",
                "rssi_dbm": round(vals[-1], 3),
                "variance": round(var, 4),
                "z_score": round(z_val, 4),
                "perturbation_score": score,
                "perturbed": perturbed,
                "sample_count": len(vals),
            }
        )

    for dev_id, item in precomputed.items():
        if any(l["link_id"] == f"ble:{dev_id}" for l in links):
            continue
        var = item.get("variance")
        z_val = item.get("z_score")
        score, perturbed = compute_perturbation_score(
            float(var) if isinstance(var, (int, float)) else None,
            float(z_val) if isinstance(z_val, (int, float)) else None,
            var_threshold=var_threshold,
            z_threshold=z_threshold,
        )
        if score is None:
            continue
        links.append(
            {
                "radio": "ble",
                "link_id": f"ble:{dev_id}",
                "rssi_dbm": round(float(item["rssi_dbm"]), 3),
                "variance": round(float(var), 4) if isinstance(var, (int, float)) else None,
                "z_score": round(float(z_val), 4) if isinstance(z_val, (int, float)) else None,
                "perturbation_score": score,
                "perturbed": perturbed,
                "sample_count": int(item.get("sample_count", 1)),
            }
        )

    if not links:
        return {
            "status": "STANDBY",
            "reason": "BLE_INSUFFICIENT_SAMPLES",
            "perturbation_score": None,
            "perturbed": False,
            "link_count": 0,
            "perturbed_link_count": 0,
            "links": [],
        }

    links.sort(key=lambda item: item["perturbation_score"] or 0.0, reverse=True)
    scores = [float(l["perturbation_score"]) for l in links if l["perturbation_score"] is not None]
    if len(scores) == 1:
        agg_score = scores[0]
    else:
        agg_score = round(0.6 * (sum(scores) / len(scores)) + 0.4 * max(scores), 4)
    perturbed_links = [l for l in links if l["perturbed"]]

    return {
        "status": "LIVE",
        "reason": "OK",
        "perturbation_score": round(min(1.0, max(0.0, agg_score)), 4),
        "perturbed": len(perturbed_links) > 0,
        "link_count": len(links),
        "perturbed_link_count": len(perturbed_links),
        "links": links,
    }


# ---------------------------------------------------------------------------
# Multi-radio fusion engine
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class FusionConfig:
    window_s: float = DEFAULT_WINDOW_S
    stale_after_s: float = DEFAULT_STALE_AFTER_S
    occupancy_threshold: float = DEFAULT_OCCUPANCY_THRESHOLD
    wifi_var_threshold: float = DEFAULT_WIFI_VAR_THRESHOLD
    wifi_z_threshold: float = DEFAULT_WIFI_Z_THRESHOLD
    wifi_min_std_dbm: float = DEFAULT_WIFI_MIN_STD_DBM
    lte_var_threshold: float = DEFAULT_LTE_VAR_THRESHOLD
    lte_z_threshold: float = DEFAULT_LTE_Z_THRESHOLD
    lte_min_std_dbm: float = DEFAULT_LTE_MIN_STD_DBM
    lte_min_samples: int = DEFAULT_LTE_MIN_SAMPLES
    ble_var_threshold: float = DEFAULT_BLE_VAR_THRESHOLD
    ble_z_threshold: float = DEFAULT_BLE_Z_THRESHOLD
    ble_min_std_dbm: float = DEFAULT_BLE_MIN_STD_DBM
    ble_min_samples: int = DEFAULT_BLE_MIN_SAMPLES
    max_active_links: int = DEFAULT_MAX_ACTIVE_LINKS
    wifi_weight: float = 1.0
    lte_weight: float = 1.0
    ble_weight: float = 0.7


class MultiRadioFusionEngine:
    """Time-aligned multi-radio perturbation fusion and consensus engine."""

    def __init__(self, config: Optional[FusionConfig] = None) -> None:
        self.cfg = config or FusionConfig()

    def _build_wifi_source(
        self,
        wifi_motion: Dict[str, Any],
        wifi_phy: Dict[str, Any],
    ) -> Dict[str, Any]:
        phy_meta = wifi_phy.get("bssid_metadata") or {}
        phy_metrics = wifi_phy.get("bssid_metrics") or {}
        motion_live = wifi_motion.get("status") == "LIVE"
        phy_live = wifi_phy.get("status") == "LIVE"

        links_by_id: Dict[str, Dict[str, Any]] = {}

        if motion_live:
            for entry in wifi_motion.get("per_bssid_metrics") or []:
                bssid = entry["bssid"]
                var = entry.get("variance")
                z_val = entry.get("z_score")
                # If motion_lab entry is still warming up but wifi_phy.db has variance, enrich
                if var is None and z_val is None and bssid in phy_metrics:
                    var = phy_metrics[bssid].get("variance")
                    z_val = phy_metrics[bssid].get("z_score")
                score, perturbed = compute_perturbation_score(
                    var,
                    z_val,
                    var_threshold=self.cfg.wifi_var_threshold,
                    z_threshold=self.cfg.wifi_z_threshold,
                )
                if score is None:
                    continue
                link: Dict[str, Any] = {
                    "radio": "wifi",
                    "link_id": bssid,
                    "rssi_dbm": entry["rssi_dbm"],
                    "variance": var,
                    "z_score": z_val,
                    "perturbation_score": score,
                    "perturbed": perturbed,
                    "source": "wifi_motion_lab",
                }
                if bssid in phy_meta and phy_meta[bssid]:
                    link["metadata"] = dict(phy_meta[bssid])
                links_by_id[bssid] = link

            # Fallback for associated /proc/net/wireless mode where bssid is None
            if not links_by_id and wifi_motion.get("scalar") is not None:
                sc = wifi_motion["scalar"]
                score, perturbed = compute_perturbation_score(
                    sc.get("variance"),
                    sc.get("z_score"),
                    var_threshold=self.cfg.wifi_var_threshold,
                    z_threshold=self.cfg.wifi_z_threshold,
                )
                if score is not None:
                    link_id = sc["bssid"] or f"wifi:{sc.get('interface', 'wlan0')}"
                    link = {
                        "radio": "wifi",
                        "link_id": link_id,
                        "rssi_dbm": sc["rssi_dbm"],
                        "variance": sc.get("variance"),
                        "z_score": sc.get("z_score"),
                        "perturbation_score": score,
                        "perturbed": perturbed,
                        "source": "wifi_motion_lab",
                    }
                    if sc["bssid"] and sc["bssid"] in phy_meta and phy_meta[sc["bssid"]]:
                        link["metadata"] = dict(phy_meta[sc["bssid"]])
                    links_by_id[link_id] = link

        # Merge additional BSSIDs observed in wifi_phy.db during the same window
        if phy_live:
            for bssid, pm in phy_metrics.items():
                if bssid in links_by_id:
                    continue
                score, perturbed = compute_perturbation_score(
                    pm.get("variance"),
                    pm.get("z_score"),
                    var_threshold=self.cfg.wifi_var_threshold,
                    z_threshold=self.cfg.wifi_z_threshold,
                )
                if score is None:
                    continue
                link = {
                    "radio": "wifi",
                    "link_id": bssid,
                    "rssi_dbm": pm["rssi_dbm"],
                    "variance": pm.get("variance"),
                    "z_score": pm.get("z_score"),
                    "perturbation_score": score,
                    "perturbed": perturbed,
                    "sample_count": pm.get("sample_count"),
                    "source": "wifi_phy_db",
                }
                if bssid in phy_meta and phy_meta[bssid]:
                    link["metadata"] = dict(phy_meta[bssid])
                links_by_id[bssid] = link

        if not links_by_id:
            reason = (
                wifi_motion.get("reason", "WIFI_STANDBY")
                if not motion_live
                else "WIFI_NO_VALID_LINKS"
            )
            return {
                "status": "STANDBY",
                "reason": reason,
                "perturbation_score": None,
                "perturbed": False,
                "link_count": 0,
                "perturbed_link_count": 0,
                "links": [],
                "motion_state": wifi_motion.get("motion_state", "STANDBY"),
                "phy_db_status": wifi_phy.get("status", "STANDBY"),
                "age_s": wifi_motion.get("age_s"),
            }

        links = sorted(
            links_by_id.values(),
            key=lambda item: item["perturbation_score"] or 0.0,
            reverse=True,
        )
        scores = [float(l["perturbation_score"]) for l in links]
        if len(scores) == 1:
            agg_score = scores[0]
        else:
            agg_score = round(0.6 * (sum(scores) / len(scores)) + 0.4 * max(scores), 4)
        perturbed_links = [l for l in links if l["perturbed"]]

        return {
            "status": "LIVE",
            "reason": "OK",
            "perturbation_score": round(min(1.0, max(0.0, agg_score)), 4),
            "perturbed": len(perturbed_links) > 0,
            "link_count": len(links),
            "perturbed_link_count": len(perturbed_links),
            "links": links,
            "motion_state": wifi_motion.get("motion_state", "STANDBY"),
            "phy_db_status": wifi_phy.get("status", "STANDBY"),
            "age_s": wifi_motion.get("age_s"),
        }

    def fuse(
        self,
        *,
        wifi_motion: Dict[str, Any],
        wifi_phy: Dict[str, Any],
        lte_source: Dict[str, Any],
        ble_source: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Fuse per-radio source snapshots into a consensus occupancy result."""
        wifi_source = self._build_wifi_source(wifi_motion, wifi_phy)
        sources: Dict[str, Dict[str, Any]] = {
            "wifi": wifi_source,
            "lte": lte_source,
            "ble": ble_source,
        }
        weights = {
            "wifi": self.cfg.wifi_weight,
            "lte": self.cfg.lte_weight,
            "ble": self.cfg.ble_weight,
        }

        live_radios: List[str] = []
        standby_radios: List[str] = []
        perturbed_radios: List[str] = []
        active_perturbed_links: List[Dict[str, Any]] = []

        for radio in ("wifi", "lte", "ble"):
            src = sources[radio]
            if src.get("status") == "LIVE" and src.get("perturbation_score") is not None:
                live_radios.append(radio)
                if src.get("perturbed"):
                    perturbed_radios.append(radio)
                for link in src.get("links") or []:
                    if link.get("perturbed"):
                        active_perturbed_links.append(link)
            else:
                standby_radios.append(radio)

        active_perturbed_links.sort(
            key=lambda item: float(item.get("perturbation_score") or 0.0),
            reverse=True,
        )
        active_perturbed_links = active_perturbed_links[: max(1, int(self.cfg.max_active_links))]

        occ_thresh = self.cfg.occupancy_threshold

        if not live_radios:
            state = "STANDBY"
            reason = "NO_LIVE_RADIOS"
            consensus_mode = "standby"
            occupancy_confidence = 0.0
        elif len(live_radios) == 1:
            # Graceful single-radio fallback (e.g., Wi-Fi-only when LTE/BLE are STANDBY).
            # Capped at 0.85 so multi-radio corroboration strictly boosts peak confidence.
            only_radio = live_radios[0]
            only_score = float(sources[only_radio]["perturbation_score"])
            occupancy_confidence = round(min(0.85, max(0.0, only_score * 0.85)), 4)
            consensus_mode = "single_radio_fallback"
            if sources[only_radio]["perturbed"] and occupancy_confidence >= occ_thresh:
                state = "OCCUPIED"
                reason = f"SINGLE_RADIO_{only_radio.upper()}_PERTURBATION"
            else:
                state = "STILL"
                reason = "OK"
        else:
            # Multi-radio consensus (>= 2 live independent radios)
            total_w = sum(weights[r] for r in live_radios)
            weighted_avg = (
                sum(weights[r] * float(sources[r]["perturbation_score"]) for r in live_radios)
                / max(1e-6, total_w)
            )
            if len(perturbed_radios) >= 2:
                # Cross-radio corroboration boosts occupancy confidence
                corroborated_mean = sum(
                    float(sources[r]["perturbation_score"]) for r in perturbed_radios
                ) / len(perturbed_radios)
                boost = 0.15 * (len(perturbed_radios) - 1)
                occupancy_confidence = round(
                    min(1.0, max(weighted_avg, corroborated_mean) + boost), 4
                )
                consensus_mode = "multi_radio_corroborated"
                state = "OCCUPIED" if occupancy_confidence >= occ_thresh else "STILL"
                reason = "MULTI_RADIO_CORROBORATED" if state == "OCCUPIED" else "OK"
            elif len(perturbed_radios) == 1:
                # Single-radio spike while secondary radio(s) are live and quiet:
                # attenuate and cap below occupancy_threshold to reject single-AP jumps.
                cap = max(0.0, occ_thresh - 0.10)
                occupancy_confidence = round(min(cap, weighted_avg * 0.55), 4)
                consensus_mode = "single_radio_uncorroborated"
                state = "STILL"
                reason = f"SINGLE_RADIO_UNCORROBORATED:{perturbed_radios[0].upper()}"
            else:
                occupancy_confidence = round(min(1.0, max(0.0, weighted_avg)), 4)
                consensus_mode = "multi_radio_quiet"
                state = "STILL"
                reason = "OK"

        return {
            "state": state,
            "reason": reason,
            "consensus_mode": consensus_mode,
            "occupancy_confidence": occupancy_confidence,
            "live_radios": live_radios,
            "standby_radios": standby_radios,
            "perturbed_radios": perturbed_radios,
            "sources": sources,
            "active_perturbed_links": active_perturbed_links,
        }


# ---------------------------------------------------------------------------
# 1 Hz isolated fusion daemon & read-only summary helpers
# ---------------------------------------------------------------------------


class RfmapFusionDaemon:
    """Isolated 1 Hz multi-radio stationary fusion worker."""

    def __init__(
        self,
        *,
        state_path: str = DEFAULT_STATE_FILE,
        events_writer: Optional[RotatingJsonlWriter] = None,
        wifi_motion_state_path: str = DEFAULT_WIFI_MOTION_STATE,
        wifi_phy_db_path: str = DEFAULT_WIFI_PHY_DB,
        lte_state_path: str = DEFAULT_LTE_STATE_FILE,
        lte_jsonl_dir: str = DEFAULT_LTE_JSONL_DIR,
        ble_telemetry_path: Optional[str] = None,
        config: Optional[FusionConfig] = None,
        poll_hz: float = DEFAULT_POLL_HZ,
        log_samples: bool = False,
        monotonic_fn: Callable[[], float] = time.monotonic,
        wall_time_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if poll_hz <= 0:
            raise ValueError("poll_hz must be > 0")
        self.state_path = state_path
        self.events_writer = events_writer or RotatingJsonlWriter(
            DEFAULT_EVENTS_FILE,
            max_total_bytes=DEFAULT_MAX_EVENTS_BYTES,
            backup_count=DEFAULT_BACKUP_COUNT,
        )
        self.wifi_motion_state_path = wifi_motion_state_path
        self.wifi_phy_db_path = wifi_phy_db_path
        self.lte_state_path = lte_state_path
        self.lte_jsonl_dir = lte_jsonl_dir
        self.ble_telemetry_path = ble_telemetry_path
        self.engine = MultiRadioFusionEngine(config=config)
        self.poll_hz = float(poll_hz)
        self.interval_s = 1.0 / self.poll_hz
        self.log_samples = bool(log_samples)
        self._monotonic = monotonic_fn
        self._wall_time = wall_time_fn
        self._sleep = sleep_fn

        self._stop = False
        self.samples_total = 0
        self._prev_state: Optional[str] = None
        self._started_mono = self._monotonic()

    def request_stop(self) -> None:
        self._stop = True

    def step(self) -> Dict[str, Any]:
        mono_now = self._monotonic()
        wall_now = self._wall_time()
        cfg = self.engine.cfg

        wifi_motion = read_wifi_motion_source(
            self.wifi_motion_state_path,
            now=wall_now,
            stale_after_s=cfg.stale_after_s,
        )
        wifi_phy = read_wifi_phy_db(
            self.wifi_phy_db_path,
            now=wall_now,
            window_s=cfg.window_s,
            min_std_dbm=cfg.wifi_min_std_dbm,
        )
        lte_source = read_lte_phy_tap_source(
            self.lte_state_path,
            self.lte_jsonl_dir,
            now=wall_now,
            window_s=cfg.window_s,
            stale_after_s=cfg.stale_after_s,
            min_samples=cfg.lte_min_samples,
            min_std_dbm=cfg.lte_min_std_dbm,
            var_threshold=cfg.lte_var_threshold,
            z_threshold=cfg.lte_z_threshold,
        )
        ble_source = read_ble_telemetry_source(
            self.ble_telemetry_path,
            now=wall_now,
            window_s=cfg.window_s,
            stale_after_s=cfg.stale_after_s,
            min_samples=cfg.ble_min_samples,
            min_std_dbm=cfg.ble_min_std_dbm,
            var_threshold=cfg.ble_var_threshold,
            z_threshold=cfg.ble_z_threshold,
        )

        fused = self.engine.fuse(
            wifi_motion=wifi_motion,
            wifi_phy=wifi_phy,
            lte_source=lte_source,
            ble_source=ble_source,
        )

        self.samples_total += 1
        ts_str = utc_iso(wall_now)
        state_doc: Dict[str, Any] = {
            "ts": ts_str,
            "ts_epoch": round(wall_now, 3),
            "uptime_s": round(max(0.0, mono_now - self._started_mono), 2),
            "poll_hz": self.poll_hz,
            "window_s": cfg.window_s,
            "state": fused["state"],
            "reason": fused["reason"],
            "consensus_mode": fused["consensus_mode"],
            "occupancy_confidence": fused["occupancy_confidence"],
            "live_radios": fused["live_radios"],
            "standby_radios": fused["standby_radios"],
            "perturbed_radios": fused["perturbed_radios"],
            "sources": fused["sources"],
            "active_perturbed_links": fused["active_perturbed_links"],
            "samples_total": self.samples_total,
            "thresholds": {
                "window_s": cfg.window_s,
                "stale_after_s": cfg.stale_after_s,
                "occupancy_threshold": cfg.occupancy_threshold,
                "wifi_var_threshold": cfg.wifi_var_threshold,
                "wifi_z_threshold": cfg.wifi_z_threshold,
                "lte_var_threshold": cfg.lte_var_threshold,
                "lte_z_threshold": cfg.lte_z_threshold,
                "ble_var_threshold": cfg.ble_var_threshold,
                "ble_z_threshold": cfg.ble_z_threshold,
            },
        }

        write_json_atomic(
            self.state_path,
            state_doc,
            indent=None,
            sort_keys=True,
            separators=(",", ":"),
        )

        state_changed = self._prev_state is not None and fused["state"] != self._prev_state
        if state_changed:
            self.events_writer.append(
                {
                    "event": "state_transition",
                    "ts": ts_str,
                    "ts_epoch": state_doc["ts_epoch"],
                    "prev_state": self._prev_state,
                    "state": fused["state"],
                    "reason": fused["reason"],
                    "consensus_mode": fused["consensus_mode"],
                    "occupancy_confidence": fused["occupancy_confidence"],
                    "live_radios": fused["live_radios"],
                    "perturbed_radios": fused["perturbed_radios"],
                    "active_perturbed_link_count": len(fused["active_perturbed_links"]),
                }
            )
        elif self.log_samples:
            self.events_writer.append(
                {
                    "event": "sample",
                    "ts": ts_str,
                    "ts_epoch": state_doc["ts_epoch"],
                    "state": fused["state"],
                    "reason": fused["reason"],
                    "consensus_mode": fused["consensus_mode"],
                    "occupancy_confidence": fused["occupancy_confidence"],
                    "live_radios": fused["live_radios"],
                    "perturbed_radios": fused["perturbed_radios"],
                    "active_perturbed_link_count": len(fused["active_perturbed_links"]),
                }
            )

        self._prev_state = fused["state"]
        return state_doc

    def run(
        self,
        *,
        max_samples: Optional[int] = None,
        duration_s: Optional[float] = None,
    ) -> None:
        start_mono = self._monotonic()
        next_tick = start_mono
        while not self._stop:
            if max_samples is not None and self.samples_total >= max_samples:
                break
            if duration_s is not None and (self._monotonic() - start_mono) >= duration_s:
                break

            self.step()

            if max_samples is not None and self.samples_total >= max_samples:
                break
            if duration_s is not None and (self._monotonic() - start_mono) >= duration_s:
                break

            next_tick += self.interval_s
            now = self._monotonic()
            if next_tick < now:
                next_tick = now
            else:
                self._sleep(next_tick - now)


def read_fusion_state(state_path: str = DEFAULT_STATE_FILE) -> Dict[str, Any]:
    """Read-only loader for ``rfmap_fusion_state.json``."""
    data = load_json_opt(state_path)
    if data is not None:
        return data
    return {
        "state": "STANDBY",
        "reason": "STATE_FILE_MISSING" if not os.path.exists(state_path) else "STATE_READ_ERROR",
        "consensus_mode": "standby",
        "occupancy_confidence": 0.0,
        "live_radios": [],
        "standby_radios": ["wifi", "lte", "ble"],
        "perturbed_radios": [],
        "active_perturbed_links": [],
        "state_path": state_path,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Isolated 1 Hz multi-radio stationary fusion worker (Wi-Fi + LTE 0xB112 + optional BLE)."
    )
    p.add_argument("--state-file", default=DEFAULT_STATE_FILE, help="Atomic JSON fused state output path")
    p.add_argument("--events-file", default=DEFAULT_EVENTS_FILE, help="Rotating JSONL events output path")
    p.add_argument("--lockfile", default=DEFAULT_LOCKFILE, help="Non-blocking flock single-instance lockfile")
    p.add_argument("--wifi-motion-state", default=DEFAULT_WIFI_MOTION_STATE, help="Read-only wifi_motion_state.json path")
    p.add_argument("--wifi-phy-db", default=DEFAULT_WIFI_PHY_DB, help="Read-only wifi_phy.db SQLite path")
    p.add_argument("--lte-state-file", default=DEFAULT_LTE_STATE_FILE, help="Read-only lte_phy_tap_state.json path")
    p.add_argument("--lte-jsonl-dir", default=DEFAULT_LTE_JSONL_DIR, help="Read-only lte_phy_tap JSONL directory")
    p.add_argument("--ble-path", default=None, help="Optional read-only BLE JSON/JSONL telemetry path")
    p.add_argument("--poll-hz", type=float, default=DEFAULT_POLL_HZ, help="Fusion loop rate in Hz (default: 1.0)")
    p.add_argument("--window-s", type=float, default=DEFAULT_WINDOW_S, help="Shared sliding window in seconds (default: 10.0)")
    p.add_argument("--stale-after-s", type=float, default=DEFAULT_STALE_AFTER_S, help="Upstream staleness timeout in seconds")
    p.add_argument("--occupancy-threshold", type=float, default=DEFAULT_OCCUPANCY_THRESHOLD, help="Confidence threshold for OCCUPIED")
    p.add_argument("--max-events-bytes", type=int, default=DEFAULT_MAX_EVENTS_BYTES, help="Total byte cap for rotating events JSONL")
    p.add_argument("--backup-count", type=int, default=DEFAULT_BACKUP_COUNT, help="Number of rotated JSONL backups")
    p.add_argument("--log-samples", action="store_true", help="Log every 1 Hz sample to rotating JSONL (default: transitions only)")
    p.add_argument("--once", action="store_true", help="Execute a single fusion step and exit")
    p.add_argument("--max-samples", type=int, default=None, help="Optional max loop iterations")
    p.add_argument("--duration-s", type=float, default=None, help="Optional max runtime in seconds")
    p.add_argument("--summary", action="store_true", help="Read-only summary of current fused state")
    p.add_argument("--json", action="store_true", help="Emit JSON output (with --summary or --once)")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)

    if args.summary:
        state = read_fusion_state(args.state_file)
        if args.json:
            print(json.dumps(state, indent=2, sort_keys=True), flush=True)
        else:
            print(
                f"[rfmap_fusion] state={state.get('state')} mode={state.get('consensus_mode')} "
                f"confidence={state.get('occupancy_confidence')} live={state.get('live_radios')} "
                f"standby={state.get('standby_radios')} perturbed_links={len(state.get('active_perturbed_links') or [])}",
                flush=True,
            )
        return 0

    lock = LabInstanceLock(args.lockfile)
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        print(
            f"[rfmap_fusion] status={lock_res.status} reason={lock_res.reason} "
            f"lock={args.lockfile} owner_pid={lock_res.owner_pid}",
            flush=True,
        )
        return 0

    cfg = FusionConfig(
        window_s=args.window_s,
        stale_after_s=args.stale_after_s,
        occupancy_threshold=args.occupancy_threshold,
    )
    writer = RotatingJsonlWriter(
        args.events_file,
        max_total_bytes=args.max_events_bytes,
        backup_count=args.backup_count,
    )
    daemon = RfmapFusionDaemon(
        state_path=args.state_file,
        events_writer=writer,
        wifi_motion_state_path=args.wifi_motion_state,
        wifi_phy_db_path=args.wifi_phy_db,
        lte_state_path=args.lte_state_file,
        lte_jsonl_dir=args.lte_jsonl_dir,
        ble_telemetry_path=args.ble_path,
        config=cfg,
        poll_hz=args.poll_hz,
        log_samples=args.log_samples,
    )

    def _handle_sig(_signum: int, _frame: Any) -> None:
        daemon.request_stop()

    old_sigint = signal.getsignal(signal.SIGINT)
    old_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    try:
        if args.once:
            doc = daemon.step()
            if args.json:
                print(json.dumps(doc, indent=2, sort_keys=True), flush=True)
        else:
            daemon.run(max_samples=args.max_samples, duration_s=args.duration_s)
    finally:
        signal.signal(signal.SIGINT, old_sigint)
        signal.signal(signal.SIGTERM, old_sigterm)
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
