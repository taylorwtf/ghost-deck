#!/usr/bin/env python3
"""Lightweight offline RF anomaly scorer for Ghost Deck lab (pure Python stdlib).

Reads ``/root/deck/rf.db`` strictly in read-only mode (``?mode=ro``) plus
optional read-only snapshots of ``deck_state.json`` and ``lte_state.json``.
Scores three telemetry dimensions:
  1. Wi-Fi RSSI anomalies (robust median/MAD z-score & sudden dB jumps)
  2. BSSID churn (new BSSID burst ratio, ephemeral BSSIDs, evil-twin channel collisions)
  3. LTE cell changes (PCI:TAC diversity/transitions, NEW_CELL & CELL_RECONFIG events)

Reports explicit STANDBY when databases or telemetry rows are missing and
UNAVAILABLE when files are corrupt or checksums fail. Never emits synthetic scores.
"""

import argparse
import json
import math
import os
import sqlite3
import statistics
import sys
import time
from urllib.parse import quote

LAB_DIR = os.path.dirname(os.path.abspath(__file__))
if LAB_DIR not in sys.path:
    sys.path.insert(0, LAB_DIR)

from runtime import (  # noqa: E402
    DEFAULT_NICE,
    apply_nice,
    read_mem_available_mb,
    read_proc_rss_kb,
    verify_file_sha256,
)

DEFAULT_RF_DB = "/root/deck/rf.db"
DEFAULT_DECK_STATE = "/data/adb/edge-core/deck_state.json"
DEFAULT_LTE_STATE = "/data/adb/edge-core/lte_state.json"
DEFAULT_CHECKSUMS_PATH = os.path.join(LAB_DIR, "models", "checksums.sha256")
DEFAULT_WINDOW_S = 900.0
DEFAULT_WEIGHTS = {
    "wifi_rssi": 0.40,
    "bssid_churn": 0.35,
    "lte_cell_changes": 0.25,
}


def _clamp01(val):
    return round(max(0.0, min(1.0, float(val))), 4)


def _open_readonly_sqlite(db_path):
    """Open SQLite strictly in read-only URI mode (?mode=ro) without creating files."""
    abs_path = os.path.abspath(db_path)
    uri = f"file:{quote(abs_path)}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=5.0)


def _read_json_snapshot(path):
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _score_wifi_rssi(conn, tables):
    """Score Wi-Fi RSSI anomalies using rssi_hist baseline median/MAD and dB deltas."""
    has_wifi = "wifi" in tables
    has_hist = "rssi_hist" in tables
    if not has_wifi and not has_hist:
        return {"status": "STANDBY", "reason": "wifi and rssi_hist tables absent", "score": None}

    hist_by_bssid = {}
    if has_hist:
        for key, ts, val in conn.execute("SELECT key, ts, v FROM rssi_hist ORDER BY ts ASC").fetchall():
            if val is None:
                continue
            bssid = key[2:] if isinstance(key, str) and key.startswith("w:") else str(key)
            hist_by_bssid.setdefault(bssid, []).append((float(ts or 0.0), float(val)))

    wifi_rows = []
    if has_wifi:
        wifi_rows = conn.execute("SELECT bssid, ssid, rssi, last FROM wifi").fetchall()

    if not hist_by_bssid and not wifi_rows:
        return {"status": "STANDBY", "reason": "no Wi-Fi RSSI telemetry rows", "score": None}

    anomalies = []
    max_z = 0.0
    max_jump_db = 0.0
    evaluated = 0

    for bssid, series in hist_by_bssid.items():
        if len(series) < 2:
            continue
        evaluated += 1
        vals = [v for _, v in series]
        latest = vals[-1]
        prev = vals[-2]
        baseline = vals[:-1]
        med = statistics.median(baseline)
        abs_devs = [abs(x - med) for x in baseline]
        mad = statistics.median(abs_devs) if abs_devs else 0.0
        # Consistent robust scale (1.4826 * MAD) with fallback to stdev / 1.0 dB floor
        scale = 1.4826 * mad
        if scale < 1.0:
            scale = statistics.pstdev(baseline) if len(baseline) >= 2 else 0.0
        scale = max(scale, 1.5)
        z = abs(latest - med) / scale
        jump_db = abs(latest - prev)
        if z > max_z:
            max_z = z
        if jump_db > max_jump_db:
            max_jump_db = jump_db
        if z >= 2.5 or jump_db >= 15.0:
            anomalies.append(
                {
                    "bssid": bssid,
                    "latest_rssi": round(latest, 1),
                    "baseline_median": round(med, 1),
                    "z_score": round(z, 2),
                    "jump_db": round(jump_db, 1),
                }
            )

    # Fallback when rssi_hist has <2 samples per BSSID: inspect current wifi RSSI spread
    if evaluated == 0 and wifi_rows:
        rssi_vals = [float(r[2]) for r in wifi_rows if r[2] is not None]
        if not rssi_vals:
            return {"status": "STANDBY", "reason": "no numeric Wi-Fi RSSI values", "score": None}
        med = statistics.median(rssi_vals)
        for bssid, ssid, rssi, _ in wifi_rows:
            if rssi is None:
                continue
            r_f = float(rssi)
            # Flag unusually hot near-field APs (> -30 dBm) or extreme outlier deltas
            if r_f >= -30.0 or abs(r_f - med) >= 35.0:
                anomalies.append(
                    {
                        "bssid": bssid,
                        "ssid": ssid,
                        "latest_rssi": round(r_f, 1),
                        "baseline_median": round(med, 1),
                        "jump_db": round(abs(r_f - med), 1),
                    }
                )
        frac = len(anomalies) / float(len(rssi_vals))
        score = _clamp01(min(1.0, frac * 1.5))
        return {
            "status": "OK",
            "score": score,
            "bssids_evaluated": len(rssi_vals),
            "anomalous_bssids": len(anomalies),
            "max_z_score": 0.0,
            "max_jump_db": round(max((a["jump_db"] for a in anomalies), default=0.0), 1),
            "anomalies": anomalies[:20],
        }

    # Combine z-score severity, sudden dB jump severity, and fraction of anomalous BSSIDs
    z_component = min(1.0, max(0.0, (max_z - 1.5) / 4.5))
    jump_component = min(1.0, max_jump_db / 25.0)
    ratio_component = len(anomalies) / float(max(1, evaluated))
    score = _clamp01(0.45 * z_component + 0.35 * jump_component + 0.20 * ratio_component)

    return {
        "status": "OK",
        "score": score,
        "bssids_evaluated": evaluated,
        "anomalous_bssids": len(anomalies),
        "max_z_score": round(max_z, 2),
        "max_jump_db": round(max_jump_db, 1),
        "anomalies": anomalies[:20],
    }


def _score_bssid_churn(conn, tables, window_s=DEFAULT_WINDOW_S):
    """Score BSSID churn, ephemeral BSSIDs, and same/adjacent-channel SSID collisions."""
    if "wifi" not in tables:
        return {"status": "STANDBY", "reason": "wifi table absent", "score": None}

    rows = conn.execute("SELECT bssid, ssid, mhz, first, last FROM wifi").fetchall()
    if not rows:
        return {"status": "STANDBY", "reason": "no Wi-Fi BSSID rows", "score": None}

    timestamps = [float(r[4]) for r in rows if r[4] is not None] + [float(r[3]) for r in rows if r[3] is not None]
    now_ref = max(timestamps) if timestamps else time.time()
    cutoff = now_ref - float(window_s)

    total = len(rows)
    recent_new = 0
    ephemeral = 0
    by_ssid = {}

    for bssid, ssid, mhz, first, last in rows:
        f_ts = float(first) if first is not None else 0.0
        l_ts = float(last) if last is not None else f_ts
        if f_ts >= cutoff:
            recent_new += 1
        if (l_ts - f_ts) <= 60.0:
            ephemeral += 1
        if ssid and ssid != "<hidden>":
            by_ssid.setdefault(ssid, []).append((bssid, int(mhz or 0)))

    # Same/adjacent-channel multi-BSSID collisions (evil-twin indicator, rf_watchdog.py:L100)
    collisions = []
    for ssid, peers in by_ssid.items():
        if len(peers) < 2:
            continue
        for i in range(len(peers)):
            b1, m1 = peers[i]
            for j in range(i + 1, len(peers)):
                b2, m2 = peers[j]
                if b1 != b2 and abs(m1 - m2) <= 25:
                    collisions.append({"ssid": ssid, "bssid_a": b1, "bssid_b": b2, "mhz_a": m1, "mhz_b": m2})

    recent_events = 0
    if "events" in tables:
        row = conn.execute(
            "SELECT COUNT(*) FROM events WHERE src='wifi' AND kind IN ('new_bss', 'NEW_BSSID') AND ts >= ?",
            (cutoff,),
        ).fetchone()
        recent_events = int(row[0]) if row else 0

    new_ratio = recent_new / float(total)
    ephemeral_ratio = ephemeral / float(total)
    collision_component = min(1.0, len(collisions) / 2.0)
    event_burst = min(1.0, recent_events / 10.0)

    # Weight collision and recent churn highest; calm steady-state APs score near 0
    score = _clamp01(0.35 * new_ratio + 0.20 * ephemeral_ratio + 0.30 * collision_component + 0.15 * event_burst)

    return {
        "status": "OK",
        "score": score,
        "total_bssids": total,
        "recent_new_bssids": recent_new,
        "ephemeral_bssids": ephemeral,
        "recent_wifi_new_events": recent_events,
        "evil_twin_collisions": len(collisions),
        "collisions": collisions[:10],
        "window_s": float(window_s),
    }


def _extract_cell_id(obj):
    if not isinstance(obj, dict):
        return None
    pci = obj.get("pci")
    if pci is None:
        return None
    tac = obj.get("tac")
    earfcn = obj.get("earfcn")
    return f"{pci}:{tac if tac is not None else '?'}:{earfcn if earfcn is not None else '?'}"


def _score_lte_cell_changes(conn, tables, deck_state=None, lte_state=None, window_s=DEFAULT_WINDOW_S):
    """Score LTE cell changes from rf.db cells/events + optional read-only state snapshots."""
    cell_sequence = []
    timestamps = []

    if "cells" in tables:
        for ts, _sim, raw_data in conn.execute("SELECT ts, sim, data FROM cells ORDER BY ts ASC").fetchall():
            if ts is not None:
                timestamps.append(float(ts))
            if not raw_data:
                continue
            try:
                parsed = json.loads(raw_data)
            except (ValueError, TypeError):
                continue
            if isinstance(parsed, dict):
                cid = _extract_cell_id(parsed)
                if cid:
                    cell_sequence.append((float(ts or 0.0), cid))
                for nested in parsed.get("cells") or parsed.get("lte_cells") or []:
                    ncid = _extract_cell_id(nested)
                    if ncid:
                        cell_sequence.append((float(ts or 0.0), ncid))

    state_cells = []
    for snap in (deck_state, lte_state):
        if not isinstance(snap, dict):
            continue
        for c in snap.get("lte_cells") or snap.get("cells") or []:
            cid = _extract_cell_id(c)
            if cid:
                state_cells.append(cid)

    new_cell_events = 0
    reconfig_events = 0
    if "events" in tables:
        ev_rows = conn.execute(
            "SELECT ts, kind FROM events WHERE kind IN ('NEW_CELL', 'CELL_RECONFIG') ORDER BY ts ASC"
        ).fetchall()
        for ts, _ in ev_rows:
            if ts is not None:
                timestamps.append(float(ts))
        now_ref = max(timestamps) if timestamps else time.time()
        cutoff = now_ref - float(window_s)
        for ts, kind in ev_rows:
            if ts is None or float(ts) >= cutoff:
                if kind == "NEW_CELL":
                    new_cell_events += 1
                elif kind == "CELL_RECONFIG":
                    reconfig_events += 1

    distinct_cells = set(cid for _, cid in cell_sequence) | set(state_cells)
    if not distinct_cells and new_cell_events == 0 and reconfig_events == 0:
        return {"status": "STANDBY", "reason": "no LTE cell telemetry observed", "score": None}

    transitions = 0
    prev_cid = None
    for _, cid in cell_sequence:
        if prev_cid is not None and cid != prev_cid:
            transitions += 1
        prev_cid = cid

    transition_rate = transitions / float(max(1, len(cell_sequence) - 1)) if len(cell_sequence) >= 2 else 0.0
    diversity_component = min(1.0, max(0, len(distinct_cells) - 1) / 4.0)
    new_cell_component = min(1.0, new_cell_events / 4.0)
    reconfig_component = min(1.0, reconfig_events / 2.0)

    score = _clamp01(
        0.35 * reconfig_component
        + 0.30 * transition_rate
        + 0.20 * new_cell_component
        + 0.15 * diversity_component
    )

    return {
        "status": "OK",
        "score": score,
        "distinct_cells": len(distinct_cells),
        "cell_samples": len(cell_sequence),
        "cell_transitions": transitions,
        "recent_new_cell_events": new_cell_events,
        "recent_cell_reconfig_events": reconfig_events,
    }


def _load_weights(weights_path=None, weights_sha256=None, checksums_path=DEFAULT_CHECKSUMS_PATH):
    """Load optional SHA-256-verified scoring weights JSON, or return default pure-Python weights."""
    if not weights_path:
        return {"status": "OK", "weights": dict(DEFAULT_WEIGHTS), "path": None, "checksum_verified": None}
    if not os.path.isfile(weights_path):
        return {
            "status": "STANDBY",
            "reason": f"scoring weights file not found: {weights_path}",
            "weights": None,
            "path": weights_path,
            "checksum_verified": False,
        }
    chk = verify_file_sha256(weights_path, expected_sha256=weights_sha256, manifest_path=checksums_path)
    if not chk["verified"]:
        return {
            "status": "UNAVAILABLE",
            "reason": f"weights verification failed: {chk['reason']}",
            "weights": None,
            "path": weights_path,
            "sha256": chk["actual_sha256"],
            "checksum_verified": False,
        }
    try:
        with open(weights_path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        weights = {}
        for k, default_v in DEFAULT_WEIGHTS.items():
            v = float(loaded.get(k, default_v))
            if not math.isfinite(v) or v < 0.0:
                raise ValueError(f"invalid weight for {k}: {v}")
            weights[k] = v
        if sum(weights.values()) <= 0.0:
            raise ValueError("weights sum must be positive")
    except (OSError, ValueError, TypeError) as exc:
        return {
            "status": "UNAVAILABLE",
            "reason": f"invalid weights JSON: {exc}",
            "weights": None,
            "path": weights_path,
            "sha256": chk["actual_sha256"],
            "checksum_verified": False,
        }
    return {
        "status": "OK",
        "weights": weights,
        "path": weights_path,
        "sha256": chk["actual_sha256"],
        "checksum_verified": True,
    }


def score_rf_anomalies(
    db_path=DEFAULT_RF_DB,
    *,
    deck_state_path=DEFAULT_DECK_STATE,
    lte_state_path=DEFAULT_LTE_STATE,
    window_s=DEFAULT_WINDOW_S,
    weights_path=None,
    weights_sha256=None,
    checksums_path=DEFAULT_CHECKSUMS_PATH,
    nice_value=DEFAULT_NICE,
):
    """Score Wi-Fi RSSI, BSSID churn, and LTE cell changes strictly read-only."""
    t0 = time.monotonic()
    applied_nice = apply_nice(nice_value)

    base = {
        "ts": time.strftime("%FT%T%z"),
        "engine": "pure-python-rf-anomaly",
        "offline": True,
        "readonly_db": True,
        "network_calls": 0,
        "db_path": db_path,
        "composite_score": None,
        "dimensions": {
            "wifi_rssi": {"status": "STANDBY", "score": None},
            "bssid_churn": {"status": "STANDBY", "score": None},
            "lte_cell_changes": {"status": "STANDBY", "score": None},
        },
        "weights": None,
    }

    w_info = _load_weights(weights_path, weights_sha256, checksums_path)
    base["weights"] = {k: v for k, v in w_info.items() if k not in ("status", "reason")}
    if w_info["status"] != "OK":
        base["status"] = w_info["status"]
        base["reason"] = w_info["reason"]
        base["metrics"] = _finish_metrics(t0, applied_nice)
        return base

    if not db_path or not os.path.isfile(db_path):
        base["status"] = "STANDBY"
        base["reason"] = f"rf.db not found: {db_path}"
        base["metrics"] = _finish_metrics(t0, applied_nice)
        return base

    try:
        conn = _open_readonly_sqlite(db_path)
    except sqlite3.Error as exc:
        base["status"] = "UNAVAILABLE"
        base["reason"] = f"failed to open rf.db read-only: {exc}"
        base["metrics"] = _finish_metrics(t0, applied_nice)
        return base

    try:
        tables = set(
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        )
        deck_state = _read_json_snapshot(deck_state_path)
        lte_state = _read_json_snapshot(lte_state_path)

        dim_rssi = _score_wifi_rssi(conn, tables)
        dim_churn = _score_bssid_churn(conn, tables, window_s=window_s)
        dim_lte = _score_lte_cell_changes(
            conn, tables, deck_state=deck_state, lte_state=lte_state, window_s=window_s
        )
    except sqlite3.Error as exc:
        base["status"] = "UNAVAILABLE"
        base["reason"] = f"rf.db query error: {exc}"
        base["metrics"] = _finish_metrics(t0, applied_nice)
        return base
    finally:
        conn.close()

    dims = {
        "wifi_rssi": dim_rssi,
        "bssid_churn": dim_churn,
        "lte_cell_changes": dim_lte,
    }
    base["dimensions"] = dims

    weights = w_info["weights"]
    weighted_sum = 0.0
    active_weight = 0.0
    for name, dim in dims.items():
        if dim["status"] == "OK" and dim["score"] is not None:
            w = weights.get(name, 0.0)
            weighted_sum += w * float(dim["score"])
            active_weight += w

    if active_weight <= 0.0:
        base["status"] = "STANDBY"
        base["reason"] = "no active RF telemetry rows in rf.db or state snapshots"
        base["composite_score"] = None
    else:
        base["status"] = "OK"
        base["reason"] = "ok"
        base["composite_score"] = _clamp01(weighted_sum / active_weight)

    base["metrics"] = _finish_metrics(t0, applied_nice)
    return base


def _finish_metrics(t0, applied_nice):
    rss_kb = read_proc_rss_kb(os.getpid(), include_children=False)
    return {
        "wall_clock_ms": round((time.monotonic() - t0) * 1000.0, 2),
        "rss_kb": rss_kb,
        "rss_mb": round(rss_kb / 1024.0, 2),
        "mem_available_mb": read_mem_available_mb(),
        "nice": applied_nice,
        "network_calls": 0,
    }


def build_arg_parser():
    p = argparse.ArgumentParser(description="Offline read-only RF anomaly scorer (Ghost Deck lab)")
    p.add_argument("--db", default=DEFAULT_RF_DB, help="Path to rf.db (opened read-only ?mode=ro)")
    p.add_argument("--state", default=DEFAULT_DECK_STATE, help="Optional deck_state.json snapshot")
    p.add_argument("--lte-state", default=DEFAULT_LTE_STATE, help="Optional lte_state.json snapshot")
    p.add_argument("--window-s", type=float, default=DEFAULT_WINDOW_S, help="Recent anomaly window in seconds")
    p.add_argument("--weights", default=None, help="Optional local scoring weights JSON")
    p.add_argument("--weights-sha256", default=None, help="Expected hex SHA-256 of --weights")
    p.add_argument("--checksums", default=DEFAULT_CHECKSUMS_PATH, help="Path to checksums.sha256 manifest")
    p.add_argument("--nice", type=int, default=DEFAULT_NICE, help="Process nice priority (0-19)")
    p.add_argument("--out", default=None, help="Optional output JSON file path")
    return p


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    result = score_rf_anomalies(
        db_path=args.db,
        deck_state_path=args.state,
        lte_state_path=args.lte_state,
        window_s=args.window_s,
        weights_path=args.weights,
        weights_sha256=args.weights_sha256,
        checksums_path=args.checksums,
        nice_value=args.nice,
    )
    payload = json.dumps(result, indent=2)
    if args.out:
        out_dir = os.path.dirname(os.path.abspath(args.out))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(payload + "\n")
    print(payload)
    return 0 if result["status"] in ("OK", "STANDBY") else 1


if __name__ == "__main__":
    sys.exit(main())
