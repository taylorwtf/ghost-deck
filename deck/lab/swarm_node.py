#!/usr/bin/env python3
"""Isolated LAN UDP beacon and authenticated HTTP delta-sync swarm spike.

Lives strictly under deck/lab/ with zero modifications to production daemons
(deck_server.py, deck_watchdog.sh, deck_supervisor.py, rndis_keep.py, rf_collector.py).

Operating invariants:
- ZERO-MOCK: Never fabricates peers, BSSIDs, LTE PCIs, or RSSI values. Reports
  STANDBY when zero active peers are discovered.
- OFFLINE-FIRST: Strictly local LAN / hotspot UDP broadcast and local HTTP.
- SELF-HEALING: Expires stale peers automatically, preserves watermarks across
  reconnects, backs off on transient socket/SQLite errors, writes status atomically.
"""

import argparse
import hashlib
import hmac
import ipaddress
import json
import os
import re
import signal
import socket
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LAB_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_RF_DB = "/root/deck/rf.db"
DEFAULT_DECODE_STATE = "/data/adb/edge-core/decode_state.json"
DEFAULT_SUPERVISOR_LOG = "/data/local/deck.log"
DEFAULT_STATE_DB = os.path.join(LAB_DIR, "swarm_lab.db")
DEFAULT_STATUS_FILE = os.path.join(LAB_DIR, "swarm_status.json")
DEFAULT_TOKEN_FILE = os.path.join(LAB_DIR, "swarm_token")

DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_UDP_PORT = 8410
DEFAULT_HTTP_PORT = 8411
DEFAULT_BROADCAST_ADDR = "255.255.255.255"
DEFAULT_BEACON_INTERVAL = 2.0
DEFAULT_SYNC_INTERVAL = 3.0
DEFAULT_PEER_TTL = 15.0
DEFAULT_ALIGNMENT_WINDOW = 60.0
DEFAULT_SKEW_THRESHOLD = 2.0
MAX_HTTP_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap

PROTO_VERSION = "ghost-swarm-v1"
_NTP_STEP_RE = re.compile(r"\[SUP\]\s+NTP step to\s+(\d+)")


def is_loopback_host(host):
    """Return True if host is a loopback address or localhost."""
    if not host:
        return False
    h = host.strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if h == "localhost":
        return True
    if h.startswith("::ffff:"):
        h = h[7:]
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def init_lab_token(bind_host=DEFAULT_BIND_HOST, token=None, token_file=None):
    """Load pre-provisioned shared lab bearer token. Always fails closed if missing/empty."""
    if token is not None and token.strip():
        return token.strip()
    env_tok = os.environ.get("SWARM_AUTH_TOKEN", "").strip()
    if env_tok:
        return env_tok
    tf = token_file if token_file is not None else os.environ.get("SWARM_TOKEN_FILE", DEFAULT_TOKEN_FILE)
    if tf and os.path.exists(tf):
        try:
            with open(tf, "r", encoding="utf-8") as fh:
                tok = fh.read().strip()
        except OSError as exc:
            raise RuntimeError(f"Swarm lab token file {tf} is unreadable: {exc}") from exc
        if not tok:
            raise RuntimeError(f"Swarm lab token file {tf} is empty")
        return tok
    raise RuntimeError(
        f"Refusing to start swarm lab node on {bind_host!r} without pre-provisioned "
        f"SWARM_AUTH_TOKEN, --token, or readable token file {tf}"
    )


def verify_bearer_token(auth_header, expected_token):
    """Constant-time Bearer token verification."""
    if not expected_token or not auth_header or not isinstance(auth_header, str):
        return False
    parts = auth_header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return False
    candidate = parts[1].strip()
    if not candidate:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected_token.encode("utf-8"))


def _read_first_nonempty(paths):
    for p in paths:
        try:
            with open(p, "r", encoding="utf-8", errors="replace") as fh:
                val = fh.read().strip()
            if val:
                return f"{p}:{val}"
        except OSError:
            continue
    return None


def _read_cpuinfo_serial():
    try:
        with open("/proc/cpuinfo", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.lower().startswith("serial"):
                    parts = line.split(":", 1)
                    if len(parts) == 2 and parts[1].strip():
                        return "cpuinfo:" + parts[1].strip()
    except OSError:
        pass
    return None


def derive_node_id(explicit_id=None):
    """Derive a deterministic node ID from explicit override or stable local hardware/machine ID."""
    override = explicit_id if explicit_id is not None else os.environ.get("SWARM_NODE_ID")
    if override and str(override).strip():
        return str(override).strip()

    seed = _read_first_nonempty([
        "/sys/devices/soc0/serial_number",
        "/etc/machine-id",
        "/var/lib/dbus/machine-id",
        "/sys/class/net/wlan0/address",
    ])
    if not seed:
        seed = _read_cpuinfo_serial()
    if not seed:
        seed = f"host:{socket.gethostname()}:{uuid.getnode():012x}"

    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
    return f"node-{digest}"


def read_clock_metadata(decode_state_path=DEFAULT_DECODE_STATE, supervisor_log_path=DEFAULT_SUPERVISOR_LOG):
    """Read local clock alignment metadata (qc_offset and SNTP discipline status) strictly offline."""
    qc_offset = None
    if decode_state_path and os.path.isfile(decode_state_path):
        try:
            with open(decode_state_path, "r", encoding="utf-8") as fh:
                ds = json.load(fh)
            if isinstance(ds, dict) and ds.get("qc_offset") is not None:
                qc_offset = float(ds["qc_offset"])
        except (OSError, ValueError, TypeError):
            qc_offset = None

    sntp_last_step_ts = None
    sntp_status = "UNVERIFIED_OFFLINE"
    if supervisor_log_path and os.path.isfile(supervisor_log_path):
        try:
            # Read tail of supervisor log to avoid scanning large logs
            with open(supervisor_log_path, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 65536))
                tail = fh.read().decode("utf-8", errors="replace")
            matches = _NTP_STEP_RE.findall(tail)
            if matches:
                sntp_last_step_ts = float(matches[-1])
                sntp_status = "DISCIPLINED"
        except (OSError, ValueError):
            pass

    return {
        "wall_ts": round(time.time(), 3),
        "qc_offset": qc_offset,
        "sntp_status": sntp_status,
        "sntp_last_step_ts": sntp_last_step_ts,
    }


def _open_rf_db_readonly(rf_db_path, timeout=5.0):
    """Open rf.db strictly in read-only SQLite URI mode (WAL-safe, never creates/modifies)."""
    if not rf_db_path or not os.path.isfile(rf_db_path):
        return None
    encoded = urllib.parse.quote(os.path.abspath(rf_db_path))
    uri = f"file:{encoded}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    conn.execute("PRAGMA query_only = ON")
    conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
    return conn


def _table_exists(conn, table_name):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
    ).fetchone()
    return row is not None


def _nearest_phy_rssi(phy_rows, target_ts, alignment_window):
    """Find the nearest phy RSSI sample within alignment_window seconds of target_ts."""
    best_rssi = None
    best_diff = None
    for ts, rssi in phy_rows:
        if ts is None or rssi is None:
            continue
        diff = abs(float(ts) - float(target_ts))
        if diff <= alignment_window and (best_diff is None or diff < best_diff):
            best_diff = diff
            best_rssi = float(rssi)
    return best_rssi


def read_rf_deltas(rf_db_path, since_wifi=0.0, since_lte=0.0, alignment_window=DEFAULT_ALIGNMENT_WINDOW):
    """Read real Wi-Fi (wifi, rssi_hist) and LTE (cells, phy, mib) deltas from rf.db read-only."""
    result = {
        "wifi": [],
        "rssi_hist": [],
        "lte_cells": [],
        "lte_phy": [],
        "lte_mib": [],
        "watermark": {
            "wifi_ts": float(since_wifi),
            "lte_ts": float(since_lte),
        },
        "rf_db_available": False,
    }
    conn = None
    try:
        conn = _open_rf_db_readonly(rf_db_path)
        if conn is None:
            return result
        result["rf_db_available"] = True

        max_wifi = float(since_wifi)
        max_lte = float(since_lte)

        if _table_exists(conn, "wifi"):
            for row in conn.execute(
                "SELECT bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last "
                "FROM wifi WHERE last > ? ORDER BY last ASC",
                (since_wifi,),
            ):
                bssid, ssid, chan, mhz, rssi, cipher, vendor, first_ts, last_ts = row
                if bssid is None or rssi is None or last_ts is None:
                    continue
                last_f = float(last_ts)
                if last_f > max_wifi:
                    max_wifi = last_f
                result["wifi"].append({
                    "bssid": str(bssid).lower(),
                    "ssid": ssid or "",
                    "chan": chan,
                    "mhz": mhz,
                    "rssi": float(rssi),
                    "cipher": cipher or "",
                    "vendor": vendor or "",
                    "first": float(first_ts) if first_ts is not None else last_f,
                    "ts": last_f,
                })

        if _table_exists(conn, "rssi_hist"):
            for row in conn.execute(
                "SELECT key, ts, v FROM rssi_hist WHERE key LIKE 'w:%' AND ts > ? ORDER BY ts ASC",
                (since_wifi,),
            ):
                key, ts, v = row
                if ts is None or v is None:
                    continue
                ts_f = float(ts)
                if ts_f > max_wifi:
                    max_wifi = ts_f
                result["rssi_hist"].append({
                    "key": key,
                    "ts": ts_f,
                    "v": float(v),
                })

        # Load recent phy samples for correlating cell RSSI when cell dict lacks explicit rssi
        phy_window_rows = []
        if _table_exists(conn, "phy"):
            min_phy_ts = max(0.0, float(since_lte) - float(alignment_window))
            for row in conn.execute(
                "SELECT ts, rssi FROM phy WHERE ts > ? ORDER BY ts ASC",
                (min_phy_ts,),
            ):
                ts, rssi = row
                if ts is None or rssi is None:
                    continue
                ts_f = float(ts)
                rssi_f = float(rssi)
                phy_window_rows.append((ts_f, rssi_f))
                if ts_f > since_lte:
                    if ts_f > max_lte:
                        max_lte = ts_f
                    result["lte_phy"].append({"ts": ts_f, "rssi": rssi_f})

        if _table_exists(conn, "cells"):
            latest_cells = {}
            for row in conn.execute(
                "SELECT ts, sim, data FROM cells WHERE ts > ? ORDER BY ts ASC",
                (since_lte,),
            ):
                ts, sim, data_raw = row
                if ts is None or not data_raw:
                    continue
                ts_f = float(ts)
                if ts_f > max_lte:
                    max_lte = ts_f
                try:
                    parsed = json.loads(data_raw)
                except (ValueError, TypeError):
                    continue
                items = parsed if isinstance(parsed, list) else ([parsed] if isinstance(parsed, dict) else [])
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    pci = item.get("pci")
                    if pci is None:
                        continue
                    earfcn = item.get("earfcn", 0)
                    cell_ts = float(item.get("t", ts_f))
                    rssi_val = item.get("rssi")
                    rssi_src = "cell"
                    if rssi_val is not None:
                        try:
                            rssi_val = float(rssi_val)
                        except (ValueError, TypeError):
                            rssi_val = None
                    if rssi_val is None and phy_window_rows:
                        rssi_val = _nearest_phy_rssi(phy_window_rows, cell_ts, alignment_window)
                        if rssi_val is not None:
                            rssi_src = "phy"
                    key = (int(pci), int(earfcn) if earfcn is not None else 0)
                    prev = latest_cells.get(key)
                    if prev is None or cell_ts >= prev["ts"]:
                        latest_cells[key] = {
                            "pci": key[0],
                            "earfcn": key[1],
                            "rssi": rssi_val,
                            "rssi_src": rssi_src if rssi_val is not None else None,
                            "sim": sim or "",
                            "ch": item.get("ch", ""),
                            "src": item.get("src", "diag"),
                            "ts": cell_ts,
                        }
            result["lte_cells"] = sorted(latest_cells.values(), key=lambda c: c["ts"])

        if _table_exists(conn, "mib"):
            for row in conn.execute(
                "SELECT ts, json FROM mib WHERE ts > ? ORDER BY ts ASC",
                (since_lte,),
            ):
                ts, mib_raw = row
                if ts is None or not mib_raw:
                    continue
                ts_f = float(ts)
                if ts_f > max_lte:
                    max_lte = ts_f
                try:
                    mib_obj = json.loads(mib_raw)
                except (ValueError, TypeError):
                    mib_obj = mib_raw
                result["lte_mib"].append({"ts": ts_f, "mib": mib_obj})

        result["watermark"]["wifi_ts"] = max_wifi
        result["watermark"]["lte_ts"] = max_lte
        return result
    finally:
        if conn is not None:
            conn.close()


def read_local_snapshot(rf_db_path, alignment_window=DEFAULT_ALIGNMENT_WINDOW):
    """Read current local Wi-Fi BSSID and LTE PCI sightings from rf.db for correlation."""
    return read_rf_deltas(rf_db_path, since_wifi=0.0, since_lte=0.0, alignment_window=alignment_window)


class SwarmStateStore:
    """Isolated sidecar SQLite WAL store (deck/lab/swarm_lab.db) for peer state & RSSI deltas."""

    def __init__(self, db_path):
        self.db_path = db_path
        self._lock = threading.Lock()
        parent = os.path.dirname(os.path.abspath(db_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._init_schema()

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _init_schema(self):
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS peers (
                        node_id TEXT PRIMARY KEY,
                        host TEXT NOT NULL,
                        http_port INTEGER NOT NULL,
                        last_seen REAL NOT NULL,
                        clock_json TEXT NOT NULL,
                        beacon_wifi_ts REAL NOT NULL DEFAULT 0.0,
                        beacon_lte_ts REAL NOT NULL DEFAULT 0.0,
                        sync_wifi_ts REAL NOT NULL DEFAULT 0.0,
                        sync_lte_ts REAL NOT NULL DEFAULT 0.0,
                        status TEXT NOT NULL DEFAULT 'ACTIVE',
                        last_sync_ts REAL NOT NULL DEFAULT 0.0,
                        last_skew_s REAL,
                        skew_flagged INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE IF NOT EXISTS peer_wifi (
                        node_id TEXT NOT NULL,
                        bssid TEXT NOT NULL,
                        ssid TEXT,
                        chan INTEGER,
                        mhz INTEGER,
                        rssi REAL NOT NULL,
                        ts REAL NOT NULL,
                        clock_skew_s REAL,
                        skew_flagged INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (node_id, bssid)
                    );
                    CREATE TABLE IF NOT EXISTS peer_lte (
                        node_id TEXT NOT NULL,
                        pci INTEGER NOT NULL,
                        earfcn INTEGER NOT NULL,
                        rssi REAL,
                        rssi_src TEXT,
                        ts REAL NOT NULL,
                        clock_skew_s REAL,
                        skew_flagged INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY (node_id, pci, earfcn)
                    );
                    CREATE TABLE IF NOT EXISTS rssi_deltas (
                        peer_id TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        target_key TEXT NOT NULL,
                        local_rssi REAL NOT NULL,
                        peer_rssi REAL NOT NULL,
                        rssi_delta REAL NOT NULL,
                        local_ts REAL NOT NULL,
                        peer_ts REAL NOT NULL,
                        time_diff_s REAL NOT NULL,
                        clock_skew_s REAL,
                        skew_flagged INTEGER NOT NULL DEFAULT 0,
                        computed_ts REAL NOT NULL,
                        PRIMARY KEY (peer_id, kind, target_key)
                    );
                    """
                )
                conn.commit()
            finally:
                conn.close()

    def record_beacon(self, node_id, host, http_port, clock_meta, watermark, now=None):
        ts = time.time() if now is None else float(now)
        wifi_wm = float((watermark or {}).get("wifi_ts", 0.0))
        lte_wm = float((watermark or {}).get("lte_ts", 0.0))
        clock_str = json.dumps(clock_meta or {})
        with self._lock:
            conn = self._connect()
            try:
                existing = conn.execute(
                    "SELECT sync_wifi_ts, sync_lte_ts FROM peers WHERE node_id=?", (node_id,)
                ).fetchone()
                if existing:
                    conn.execute(
                        "UPDATE peers SET host=?, http_port=?, last_seen=?, clock_json=?, "
                        "beacon_wifi_ts=?, beacon_lte_ts=?, status='ACTIVE' WHERE node_id=?",
                        (host, int(http_port), ts, clock_str, wifi_wm, lte_wm, node_id),
                    )
                else:
                    conn.execute(
                        "INSERT INTO peers(node_id, host, http_port, last_seen, clock_json, "
                        "beacon_wifi_ts, beacon_lte_ts, sync_wifi_ts, sync_lte_ts, status) "
                        "VALUES(?,?,?,?,?,?,?,0.0,0.0,'ACTIVE')",
                        (node_id, host, int(http_port), ts, clock_str, wifi_wm, lte_wm),
                    )
                conn.commit()
            finally:
                conn.close()

    def expire_stale_peers(self, ttl_seconds, now=None):
        ts = time.time() if now is None else float(now)
        cutoff = ts - float(ttl_seconds)
        with self._lock:
            conn = self._connect()
            try:
                expired = [
                    r[0]
                    for r in conn.execute(
                        "SELECT node_id FROM peers WHERE status='ACTIVE' AND last_seen < ?",
                        (cutoff,),
                    ).fetchall()
                ]
                if expired:
                    conn.execute(
                        "UPDATE peers SET status='EXPIRED' WHERE status='ACTIVE' AND last_seen < ?",
                        (cutoff,),
                    )
                    conn.commit()
                return expired
            finally:
                conn.close()

    def get_active_peers(self):
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT node_id, host, http_port, last_seen, clock_json, "
                    "beacon_wifi_ts, beacon_lte_ts, sync_wifi_ts, sync_lte_ts, "
                    "last_sync_ts, last_skew_s, skew_flagged "
                    "FROM peers WHERE status='ACTIVE' ORDER BY node_id ASC"
                ).fetchall()
            finally:
                conn.close()
        peers = []
        for r in rows:
            try:
                clock_obj = json.loads(r[4]) if r[4] else {}
            except ValueError:
                clock_obj = {}
            peers.append({
                "node_id": r[0],
                "host": r[1],
                "http_port": r[2],
                "last_seen": r[3],
                "clock": clock_obj,
                "beacon_watermark": {"wifi_ts": r[5], "lte_ts": r[6]},
                "sync_watermark": {"wifi_ts": r[7], "lte_ts": r[8]},
                "last_sync_ts": r[9],
                "last_skew_s": r[10],
                "skew_flagged": bool(r[11]),
            })
        return peers

    def get_all_peers(self):
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT node_id, host, http_port, last_seen, status, sync_wifi_ts, sync_lte_ts "
                    "FROM peers ORDER BY node_id ASC"
                ).fetchall()
            finally:
                conn.close()
        return [
            {
                "node_id": r[0],
                "host": r[1],
                "http_port": r[2],
                "last_seen": r[3],
                "status": r[4],
                "sync_watermark": {"wifi_ts": r[5], "lte_ts": r[6]},
            }
            for r in rows
        ]

    def ingest_peer_delta(self, peer_id, delta_payload, clock_skew_s, skew_flagged, now=None):
        ts = time.time() if now is None else float(now)
        wifi_rows = delta_payload.get("wifi") or []
        lte_rows = delta_payload.get("lte_cells") or []
        wm = delta_payload.get("watermark") or {}
        new_wifi_wm = float(wm.get("wifi_ts", 0.0))
        new_lte_wm = float(wm.get("lte_ts", 0.0))
        skew_int = 1 if skew_flagged else 0

        with self._lock:
            conn = self._connect()
            try:
                for w in wifi_rows:
                    bssid = w.get("bssid")
                    rssi = w.get("rssi")
                    wts = w.get("ts")
                    if not bssid or rssi is None or wts is None:
                        continue
                    conn.execute(
                        "INSERT INTO peer_wifi(node_id, bssid, ssid, chan, mhz, rssi, ts, clock_skew_s, skew_flagged) "
                        "VALUES(?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(node_id, bssid) DO UPDATE SET "
                        "ssid=excluded.ssid, chan=excluded.chan, mhz=excluded.mhz, "
                        "rssi=excluded.rssi, ts=excluded.ts, clock_skew_s=excluded.clock_skew_s, "
                        "skew_flagged=excluded.skew_flagged "
                        "WHERE excluded.ts >= peer_wifi.ts",
                        (
                            peer_id,
                            str(bssid).lower(),
                            w.get("ssid", ""),
                            w.get("chan"),
                            w.get("mhz"),
                            float(rssi),
                            float(wts),
                            clock_skew_s,
                            skew_int,
                        ),
                    )

                for c in lte_rows:
                    pci = c.get("pci")
                    earfcn = c.get("earfcn", 0)
                    cts = c.get("ts")
                    if pci is None or cts is None:
                        continue
                    rssi = float(c["rssi"]) if c.get("rssi") is not None else None
                    conn.execute(
                        "INSERT INTO peer_lte(node_id, pci, earfcn, rssi, rssi_src, ts, clock_skew_s, skew_flagged) "
                        "VALUES(?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(node_id, pci, earfcn) DO UPDATE SET "
                        "rssi=excluded.rssi, rssi_src=excluded.rssi_src, ts=excluded.ts, "
                        "clock_skew_s=excluded.clock_skew_s, skew_flagged=excluded.skew_flagged "
                        "WHERE excluded.ts >= peer_lte.ts",
                        (
                            peer_id,
                            int(pci),
                            int(earfcn) if earfcn is not None else 0,
                            rssi,
                            c.get("rssi_src"),
                            float(cts),
                            clock_skew_s,
                            skew_int,
                        ),
                    )

                conn.execute(
                    "UPDATE peers SET "
                    "sync_wifi_ts = MAX(sync_wifi_ts, ?), "
                    "sync_lte_ts = MAX(sync_lte_ts, ?), "
                    "last_sync_ts = ?, last_skew_s = ?, skew_flagged = ? "
                    "WHERE node_id = ?",
                    (new_wifi_wm, new_lte_wm, ts, clock_skew_s, skew_int, peer_id),
                )
                conn.commit()
            finally:
                conn.close()

    def compute_rssi_deltas(self, local_snapshot, alignment_window=DEFAULT_ALIGNMENT_WINDOW, now=None):
        """Compute cross-node RSSI deltas (rssi_local - rssi_peer) for active peers within alignment_window."""
        ts = time.time() if now is None else float(now)
        local_wifi = {w["bssid"].lower(): w for w in (local_snapshot.get("wifi") or [])}
        local_lte = {
            (int(c["pci"]), int(c.get("earfcn", 0))): c
            for c in (local_snapshot.get("lte_cells") or [])
            if c.get("rssi") is not None
        }

        deltas = []
        with self._lock:
            conn = self._connect()
            try:
                active_ids = [
                    r[0]
                    for r in conn.execute("SELECT node_id FROM peers WHERE status='ACTIVE'").fetchall()
                ]
                active_set = set(active_ids)

                # Clear stale deltas for expired peers or recompute fresh set
                conn.execute("DELETE FROM rssi_deltas")

                if active_set:
                    placeholders = ",".join("?" for _ in active_ids)
                    for row in conn.execute(
                        f"SELECT node_id, bssid, rssi, ts, clock_skew_s, skew_flagged "
                        f"FROM peer_wifi WHERE node_id IN ({placeholders})",
                        active_ids,
                    ):
                        peer_id, bssid, peer_rssi, peer_ts, skew_s, skew_flag = row
                        loc = local_wifi.get(bssid.lower())
                        if not loc:
                            continue
                        time_diff = abs(float(loc["ts"]) - float(peer_ts))
                        if time_diff > alignment_window:
                            continue
                        rssi_delta = round(float(loc["rssi"]) - float(peer_rssi), 2)
                        rec = {
                            "peer_id": peer_id,
                            "kind": "wifi",
                            "target_key": bssid.lower(),
                            "local_rssi": float(loc["rssi"]),
                            "peer_rssi": float(peer_rssi),
                            "rssi_delta": rssi_delta,
                            "local_ts": float(loc["ts"]),
                            "peer_ts": float(peer_ts),
                            "time_diff_s": round(time_diff, 3),
                            "clock_skew_s": skew_s,
                            "skew_flagged": bool(skew_flag),
                            "computed_ts": ts,
                        }
                        deltas.append(rec)
                        conn.execute(
                            "INSERT OR REPLACE INTO rssi_deltas VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                rec["peer_id"], rec["kind"], rec["target_key"],
                                rec["local_rssi"], rec["peer_rssi"], rec["rssi_delta"],
                                rec["local_ts"], rec["peer_ts"], rec["time_diff_s"],
                                rec["clock_skew_s"], 1 if rec["skew_flagged"] else 0,
                                rec["computed_ts"],
                            ),
                        )

                    for row in conn.execute(
                        f"SELECT node_id, pci, earfcn, rssi, ts, clock_skew_s, skew_flagged "
                        f"FROM peer_lte WHERE node_id IN ({placeholders}) AND rssi IS NOT NULL",
                        active_ids,
                    ):
                        peer_id, pci, earfcn, peer_rssi, peer_ts, skew_s, skew_flag = row
                        loc = local_lte.get((int(pci), int(earfcn)))
                        if not loc or loc.get("rssi") is None:
                            continue
                        time_diff = abs(float(loc["ts"]) - float(peer_ts))
                        if time_diff > alignment_window:
                            continue
                        rssi_delta = round(float(loc["rssi"]) - float(peer_rssi), 2)
                        target_key = f"pci:{int(pci)}:earfcn:{int(earfcn)}"
                        rec = {
                            "peer_id": peer_id,
                            "kind": "lte",
                            "target_key": target_key,
                            "local_rssi": float(loc["rssi"]),
                            "peer_rssi": float(peer_rssi),
                            "rssi_delta": rssi_delta,
                            "local_ts": float(loc["ts"]),
                            "peer_ts": float(peer_ts),
                            "time_diff_s": round(time_diff, 3),
                            "clock_skew_s": skew_s,
                            "skew_flagged": bool(skew_flag),
                            "computed_ts": ts,
                        }
                        deltas.append(rec)
                        conn.execute(
                            "INSERT OR REPLACE INTO rssi_deltas VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (
                                rec["peer_id"], rec["kind"], rec["target_key"],
                                rec["local_rssi"], rec["peer_rssi"], rec["rssi_delta"],
                                rec["local_ts"], rec["peer_ts"], rec["time_diff_s"],
                                rec["clock_skew_s"], 1 if rec["skew_flagged"] else 0,
                                rec["computed_ts"],
                            ),
                        )

                conn.commit()
            finally:
                conn.close()

        deltas.sort(key=lambda d: (d["peer_id"], d["kind"], d["target_key"]))
        return deltas


def atomic_write_json(path, data):
    """Write JSON atomically via temp file + fsync + os.replace."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}.{threading.get_ident()}"
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(payload)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _parse_targets(targets_str, default_port):
    out = []
    if not targets_str:
        return out
    for item in targets_str.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            host, port_s = item.rsplit(":", 1)
            out.append((host.strip(), int(port_s.strip())))
        else:
            out.append((item, int(default_port)))
    return out


class _LabHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class SwarmNode:
    """Isolated LAN swarm node combining UDP beacon discovery and authenticated HTTP delta-sync."""

    def __init__(
        self,
        node_id,
        auth_token,
        rf_db=DEFAULT_RF_DB,
        state_db=DEFAULT_STATE_DB,
        status_file=DEFAULT_STATUS_FILE,
        decode_state=DEFAULT_DECODE_STATE,
        supervisor_log=DEFAULT_SUPERVISOR_LOG,
        bind_host=DEFAULT_BIND_HOST,
        udp_port=DEFAULT_UDP_PORT,
        http_port=DEFAULT_HTTP_PORT,
        advertise_host="",
        broadcast_addr=DEFAULT_BROADCAST_ADDR,
        beacon_targets=None,
        beacon_interval=DEFAULT_BEACON_INTERVAL,
        sync_interval=DEFAULT_SYNC_INTERVAL,
        peer_ttl=DEFAULT_PEER_TTL,
        alignment_window=DEFAULT_ALIGNMENT_WINDOW,
        skew_threshold=DEFAULT_SKEW_THRESHOLD,
        http_timeout=3.0,
    ):
        self.node_id = node_id
        self.auth_token = auth_token
        self.rf_db = rf_db
        self.state_db = state_db
        self.status_file = status_file
        self.decode_state = decode_state
        self.supervisor_log = supervisor_log
        self.bind_host = bind_host
        self.udp_port = int(udp_port)
        self.http_port = int(http_port)
        self.advertise_host = advertise_host.strip() if advertise_host else ""
        self.broadcast_addr = broadcast_addr
        self.beacon_targets = list(beacon_targets or [])
        self.beacon_interval = float(beacon_interval)
        self.sync_interval = float(sync_interval)
        self.peer_ttl = float(peer_ttl)
        self.alignment_window = float(alignment_window)
        self.skew_threshold = float(skew_threshold)
        self.http_timeout = float(http_timeout)

        self.store = SwarmStateStore(state_db)
        self._stop_event = threading.Event()
        self._status_lock = threading.Lock()
        self._errors = {"udp_tx": 0, "udp_rx": 0, "http_sync": 0, "sqlite": 0}
        self._last_status = None
        self._httpd = None
        self._udp_sock = None
        self._threads = []

    def _inc_error(self, key):
        with self._status_lock:
            self._errors[key] = self._errors.get(key, 0) + 1

    def get_clock_meta(self):
        return read_clock_metadata(self.decode_state, self.supervisor_log)

    def build_delta_response(self, since_wifi=0.0, since_lte=0.0):
        try:
            deltas = read_rf_deltas(
                self.rf_db,
                since_wifi=since_wifi,
                since_lte=since_lte,
                alignment_window=self.alignment_window,
            )
        except sqlite3.Error:
            self._inc_error("sqlite")
            deltas = {
                "wifi": [],
                "rssi_hist": [],
                "lte_cells": [],
                "lte_phy": [],
                "lte_mib": [],
                "watermark": {"wifi_ts": float(since_wifi), "lte_ts": float(since_lte)},
                "rf_db_available": False,
            }
        return {
            "proto": PROTO_VERSION,
            "node_id": self.node_id,
            "clock": self.get_clock_meta(),
            **deltas,
        }

    def build_status_summary(self, local_snapshot=None, rssi_deltas=None):
        active_peers = self.store.get_active_peers()
        state = "SWARM_ACTIVE" if active_peers else "STANDBY"
        if local_snapshot is None:
            try:
                local_snapshot = read_local_snapshot(self.rf_db, self.alignment_window)
            except sqlite3.Error:
                self._inc_error("sqlite")
                local_snapshot = {"wifi": [], "lte_cells": [], "rf_db_available": False}
        if rssi_deltas is None:
            rssi_deltas = (
                self.store.compute_rssi_deltas(local_snapshot, self.alignment_window)
                if active_peers
                else []
            )
        with self._status_lock:
            err_copy = dict(self._errors)
        status = {
            "proto": PROTO_VERSION,
            "state": state,
            "node_id": self.node_id,
            "ts": round(time.time(), 3),
            "bind_host": self.bind_host,
            "http_port": self.http_port,
            "udp_port": self.udp_port,
            "clock": self.get_clock_meta(),
            "rf_db_available": bool(local_snapshot.get("rf_db_available", False)),
            "local_counts": {
                "wifi": len(local_snapshot.get("wifi") or []),
                "lte": len(local_snapshot.get("lte_cells") or []),
            },
            "active_peer_count": len(active_peers),
            "active_peers": active_peers,
            "rssi_deltas": rssi_deltas if active_peers else [],
            "errors": err_copy,
        }
        with self._status_lock:
            self._last_status = status
        return status

    def _make_http_handler(self):
        node = self

        class SwarmHTTPHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                # Keep lab server output clean; suppress default stderr per-request spam
                return

            def _send_json(self, code, payload):
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self):
                auth = self.headers.get("Authorization", "")
                if not verify_bearer_token(auth, node.auth_token):
                    self._send_json(401, {"error": "unauthorized"})
                    return False
                return True

            def do_GET(self):
                if not self._check_auth():
                    return
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path == "/lab/swarm/delta":
                    qs = urllib.parse.parse_qs(parsed.query)
                    try:
                        since_wifi = float(qs.get("since_wifi", ["0"])[0])
                        since_lte = float(qs.get("since_lte", ["0"])[0])
                    except ValueError:
                        self._send_json(400, {"error": "invalid watermark parameter"})
                        return
                    payload = node.build_delta_response(since_wifi=since_wifi, since_lte=since_lte)
                    self._send_json(200, payload)
                elif parsed.path == "/lab/swarm/status":
                    with node._status_lock:
                        cached = node._last_status
                    payload = cached if cached is not None else node.build_status_summary()
                    self._send_json(200, payload)
                elif parsed.path == "/lab/swarm/health":
                    self._send_json(200, {"ok": True, "node_id": node.node_id, "proto": PROTO_VERSION})
                else:
                    self._send_json(404, {"error": "not_found"})

        return SwarmHTTPHandler

    def _init_udp_socket(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        except OSError:
            pass
        udp_bind_host = "0.0.0.0" if self.bind_host in ("0.0.0.0", "") else self.bind_host
        sock.bind((udp_bind_host, self.udp_port))
        sock.settimeout(0.5)
        self.udp_port = sock.getsockname()[1]
        return sock

    def _build_beacon_bytes(self):
        try:
            snap = read_local_snapshot(self.rf_db, self.alignment_window)
            wm = snap.get("watermark", {"wifi_ts": 0.0, "lte_ts": 0.0})
        except sqlite3.Error:
            self._inc_error("sqlite")
            wm = {"wifi_ts": 0.0, "lte_ts": 0.0}
        payload = {
            "proto": PROTO_VERSION,
            "node_id": self.node_id,
            "http_host": self.advertise_host,
            "http_port": self.http_port,
            "ts": round(time.time(), 3),
            "clock": self.get_clock_meta(),
            "watermark": wm,
        }
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")

    def send_beacon_once(self):
        if self._udp_sock is None:
            return
        raw = self._build_beacon_bytes()
        targets = list(self.beacon_targets) if self.beacon_targets else [(self.broadcast_addr, self.udp_port)]
        for host, port in targets:
            try:
                self._udp_sock.sendto(raw, (host, int(port)))
            except OSError:
                self._inc_error("udp_tx")

    def _udp_rx_loop(self):
        backoff = 0.2
        while not self._stop_event.is_set():
            try:
                data, addr = self._udp_sock.recvfrom(4096)
                backoff = 0.2
            except socket.timeout:
                continue
            except OSError:
                if self._stop_event.is_set():
                    break
                self._inc_error("udp_rx")
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2, 5.0)
                continue

            try:
                msg = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(msg, dict) or msg.get("proto") != PROTO_VERSION:
                continue
            peer_id = msg.get("node_id")
            if not peer_id or peer_id == self.node_id:
                continue
            try:
                peer_http_port = int(msg.get("http_port", 0))
            except (ValueError, TypeError):
                continue
            if peer_http_port <= 0 or peer_http_port > 65535:
                continue
            peer_host = (msg.get("http_host") or "").strip() or addr[0]
            try:
                self.store.record_beacon(
                    node_id=str(peer_id),
                    host=peer_host,
                    http_port=peer_http_port,
                    clock_meta=msg.get("clock") or {},
                    watermark=msg.get("watermark") or {},
                )
            except sqlite3.Error:
                self._inc_error("sqlite")

    def _udp_tx_loop(self):
        while not self._stop_event.is_set():
            self.send_beacon_once()
            self._stop_event.wait(self.beacon_interval)

    def sync_peer_once(self, peer):
        """Pull incremental RF delta from a single active peer over authenticated HTTP."""
        since_wifi = peer["sync_watermark"]["wifi_ts"]
        since_lte = peer["sync_watermark"]["lte_ts"]
        url = (
            f"http://{peer['host']}:{peer['http_port']}/lab/swarm/delta"
            f"?since_wifi={since_wifi}&since_lte={since_lte}"
        )
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {self.auth_token}"},
            method="GET",
        )
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=self.http_timeout) as resp:
                if resp.status != 200:
                    self._inc_error("http_sync")
                    return False
                body = resp.read(MAX_HTTP_RESPONSE_BYTES + 1)
                if len(body) > MAX_HTTP_RESPONSE_BYTES:
                    self._inc_error("http_sync")
                    return False
        except (urllib.error.URLError, OSError, TimeoutError):
            self._inc_error("http_sync")
            return False
        t1 = time.time()

        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            self._inc_error("http_sync")
            return False
        if not isinstance(payload, dict) or payload.get("node_id") != peer["node_id"]:
            self._inc_error("http_sync")
            return False

        peer_clock = payload.get("clock") or {}
        peer_wall_ts = peer_clock.get("wall_ts")
        rtt = max(0.0, t1 - t0)
        clock_skew_s = None
        skew_flagged = False
        if peer_wall_ts is not None:
            try:
                est_local_mid = t0 + (rtt / 2.0)
                clock_skew_s = round(abs(est_local_mid - float(peer_wall_ts)), 3)
                skew_flagged = clock_skew_s > self.skew_threshold
            except (ValueError, TypeError):
                clock_skew_s = None

        try:
            self.store.ingest_peer_delta(
                peer_id=peer["node_id"],
                delta_payload=payload,
                clock_skew_s=clock_skew_s,
                skew_flagged=skew_flagged,
            )
            return True
        except sqlite3.Error:
            self._inc_error("sqlite")
            return False

    def run_sync_cycle(self):
        """Expire stale peers, sync active peers, compute RSSI deltas, and write status atomically."""
        try:
            self.store.expire_stale_peers(self.peer_ttl)
            active_peers = self.store.get_active_peers()
        except sqlite3.Error:
            self._inc_error("sqlite")
            active_peers = []

        for peer in active_peers:
            if self._stop_event.is_set():
                break
            self.sync_peer_once(peer)

        try:
            local_snap = read_local_snapshot(self.rf_db, self.alignment_window)
        except sqlite3.Error:
            self._inc_error("sqlite")
            local_snap = {"wifi": [], "lte_cells": [], "rf_db_available": False}

        try:
            deltas = self.store.compute_rssi_deltas(local_snap, self.alignment_window)
        except sqlite3.Error:
            self._inc_error("sqlite")
            deltas = []

        status = self.build_status_summary(local_snapshot=local_snap, rssi_deltas=deltas)
        if self.status_file:
            try:
                atomic_write_json(self.status_file, status)
            except OSError:
                pass
        return status

    def _sync_loop(self):
        while not self._stop_event.is_set():
            self.run_sync_cycle()
            self._stop_event.wait(self.sync_interval)

    def start(self):
        handler_cls = self._make_http_handler()
        self._httpd = _LabHTTPServer((self.bind_host, self.http_port), handler_cls)
        self.http_port = self._httpd.server_address[1]
        self._udp_sock = self._init_udp_socket()

        # Write initial status immediately (STANDBY until real peers appear)
        initial = self.build_status_summary()
        if self.status_file:
            try:
                atomic_write_json(self.status_file, initial)
            except OSError:
                pass

        self._threads = [
            threading.Thread(target=self._httpd.serve_forever, name="swarm-http", daemon=True),
            threading.Thread(target=self._udp_rx_loop, name="swarm-udp-rx", daemon=True),
            threading.Thread(target=self._udp_tx_loop, name="swarm-udp-tx", daemon=True),
            threading.Thread(target=self._sync_loop, name="swarm-sync", daemon=True),
        ]
        for t in self._threads:
            t.start()

    def stop(self):
        self._stop_event.set()
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None
        if self._udp_sock is not None:
            try:
                self._udp_sock.close()
            except Exception:
                pass
            self._udp_sock = None
        for t in self._threads:
            t.join(timeout=2.0)
        self._threads = []


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Ghost-Deck isolated LAN UDP beacon & authenticated HTTP delta-sync lab daemon"
    )
    p.add_argument("--node-id", default=None, help="Explicit node ID override (default: deterministic hash)")
    p.add_argument("--bind-host", default=os.environ.get("SWARM_BIND_HOST", DEFAULT_BIND_HOST),
                   help="HTTP/UDP bind host (default: 127.0.0.1; use 0.0.0.0 on LAN)")
    p.add_argument("--advertise-host", default="", help="Optional IP/host advertised in UDP beacons")
    p.add_argument("--udp-port", type=int, default=DEFAULT_UDP_PORT, help="Lab UDP beacon port (default: 8410)")
    p.add_argument("--http-port", type=int, default=DEFAULT_HTTP_PORT, help="Lab HTTP delta port (default: 8411)")
    p.add_argument("--broadcast-addr", default=DEFAULT_BROADCAST_ADDR,
                   help="UDP broadcast address (default: 255.255.255.255)")
    p.add_argument("--beacon-targets", default="",
                   help="Optional comma-separated host:port list overriding broadcast for local multi-process tests")
    p.add_argument("--token", default=None, help="Pre-provisioned shared lab bearer token")
    p.add_argument("--token-file", default=DEFAULT_TOKEN_FILE, help="Path to pre-provisioned lab token file")
    p.add_argument("--rf-db", default=DEFAULT_RF_DB, help="Path to read-only rf.db (default: /root/deck/rf.db)")
    p.add_argument("--state-db", default=DEFAULT_STATE_DB, help="Path to lab sidecar DB (default: deck/lab/swarm_lab.db)")
    p.add_argument("--status-file", default=DEFAULT_STATUS_FILE, help="Path to atomic JSON status summary")
    p.add_argument("--decode-state", default=DEFAULT_DECODE_STATE, help="Path to lte_decode decode_state.json")
    p.add_argument("--supervisor-log", default=DEFAULT_SUPERVISOR_LOG, help="Path to deck_supervisor deck.log")
    p.add_argument("--beacon-interval", type=float, default=DEFAULT_BEACON_INTERVAL)
    p.add_argument("--sync-interval", type=float, default=DEFAULT_SYNC_INTERVAL)
    p.add_argument("--peer-ttl", type=float, default=DEFAULT_PEER_TTL)
    p.add_argument("--alignment-window", type=float, default=DEFAULT_ALIGNMENT_WINDOW)
    p.add_argument("--skew-threshold", type=float, default=DEFAULT_SKEW_THRESHOLD)
    p.add_argument("--print-status", action="store_true", help="Print JSON status summary after each sync cycle")
    p.add_argument("--once", action="store_true", help="Run a single status/sync cycle and exit (for diagnostics)")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    try:
        token = init_lab_token(
            bind_host=args.bind_host,
            token=args.token,
            token_file=args.token_file,
        )
    except RuntimeError as exc:
        print(f"[swarm-lab] FATAL: {exc}", file=sys.stderr, flush=True)
        return 2

    node_id = derive_node_id(args.node_id)
    targets = _parse_targets(args.beacon_targets, args.udp_port)

    node = SwarmNode(
        node_id=node_id,
        auth_token=token,
        rf_db=args.rf_db,
        state_db=args.state_db,
        status_file=args.status_file,
        decode_state=args.decode_state,
        supervisor_log=args.supervisor_log,
        bind_host=args.bind_host,
        udp_port=args.udp_port,
        http_port=args.http_port,
        advertise_host=args.advertise_host,
        broadcast_addr=args.broadcast_addr,
        beacon_targets=targets,
        beacon_interval=args.beacon_interval,
        sync_interval=args.sync_interval,
        peer_ttl=args.peer_ttl,
        alignment_window=args.alignment_window,
        skew_threshold=args.skew_threshold,
    )

    if args.once:
        status = node.run_sync_cycle()
        print(json.dumps(status, indent=2, sort_keys=True), flush=True)
        return 0

    stop_flag = threading.Event()

    def _handle_sig(_signum, _frame):
        stop_flag.set()

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    node.start()
    print(
        f"[swarm-lab] started node_id={node.node_id} bind={node.bind_host} "
        f"udp={node.udp_port} http={node.http_port}",
        flush=True,
    )
    try:
        while not stop_flag.is_set():
            stop_flag.wait(args.sync_interval)
            if args.print_status and not stop_flag.is_set():
                with node._status_lock:
                    st = node._last_status
                if st is not None:
                    print(json.dumps(st, sort_keys=True), flush=True)
    finally:
        node.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
