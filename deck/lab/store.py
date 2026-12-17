#!/usr/bin/env python3
"""Shared SQLite WAL store, monotonic clock, boot_id, and qc_offset helpers for deck/lab/."""

import json
import math
import os
import re
import sqlite3
import time
import uuid

from . import (
    DEFAULT_BOOT_ID_PATH,
    DEFAULT_DECODE_STATE,
    DEFAULT_LAB_DB,
    TABLE_NAMES,
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    operator TEXT,
    note TEXT,
    status TEXT NOT NULL,
    start_boot_id TEXT NOT NULL,
    start_mono_ns INTEGER NOT NULL,
    start_wall_ts REAL NOT NULL,
    stop_boot_id TEXT,
    stop_mono_ns INTEGER,
    stop_wall_ts REAL
);

CREATE TABLE IF NOT EXISTS clock_anchors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    boot_id TEXT NOT NULL,
    mono_ns INTEGER NOT NULL,
    wall_ts REAL NOT NULL,
    delta_mono_s REAL,
    delta_wall_s REAL,
    drift_s REAL,
    discontinuity INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS label_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    boot_id TEXT NOT NULL,
    mono_ns INTEGER NOT NULL,
    wall_ts REAL NOT NULL,
    room TEXT,
    activity TEXT,
    boundary TEXT,
    note TEXT,
    source TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS wifi_scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    boot_id TEXT NOT NULL,
    mono_ns INTEGER NOT NULL,
    wall_ts REAL NOT NULL,
    status TEXT NOT NULL,
    scan_seq INTEGER NOT NULL,
    source TEXT,
    bssid TEXT,
    ssid TEXT,
    mhz INTEGER,
    chan INTEGER,
    rssi INTEGER,
    cipher TEXT,
    vendor TEXT
);

CREATE TABLE IF NOT EXISTS lte_phy (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    boot_id TEXT NOT NULL,
    mono_ns INTEGER NOT NULL,
    wall_ts REAL NOT NULL,
    status TEXT NOT NULL,
    source TEXT NOT NULL,
    qc_ts REAL,
    qc_aligned_ts REAL,
    qc_offset REAL,
    qc_offset_status TEXT NOT NULL,
    rssi INTEGER,
    rssi_ant2 INTEGER,
    rsrp REAL,
    rsrq REAL,
    pci INTEGER,
    earfcn INTEGER,
    raw_json TEXT
);

CREATE TABLE IF NOT EXISTS lte_mib (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    boot_id TEXT NOT NULL,
    mono_ns INTEGER NOT NULL,
    wall_ts REAL NOT NULL,
    status TEXT NOT NULL,
    source TEXT NOT NULL,
    qc_ts REAL,
    qc_aligned_ts REAL,
    qc_offset REAL,
    qc_offset_status TEXT NOT NULL,
    dl_bw TEXT,
    phich TEXT,
    facts_json TEXT
);

CREATE TABLE IF NOT EXISTS gnss_obs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    boot_id TEXT NOT NULL,
    mono_ns INTEGER NOT NULL,
    wall_ts REAL NOT NULL,
    status TEXT NOT NULL,
    source_ts REAL,
    provider TEXT,
    lat REAL,
    lon REAL,
    alt_m REAL,
    speed_mps REAL,
    accuracy_m REAL,
    sats INTEGER,
    cn0 REAL,
    raw_json TEXT
);

CREATE TABLE IF NOT EXISTS imu_ticks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    boot_id TEXT NOT NULL,
    mono_ns INTEGER NOT NULL,
    wall_ts REAL NOT NULL,
    status TEXT NOT NULL,
    source_ts REAL,
    accel_n INTEGER,
    accel_max_abs REAL,
    accel_last REAL,
    gyro_n INTEGER,
    gyro_max_abs REAL,
    gyro_last REAL,
    light_n INTEGER,
    light_max_abs REAL,
    light_last REAL,
    mag_n INTEGER,
    mag_max_abs REAL,
    mag_last REAL,
    prox_n INTEGER,
    prox_max_abs REAL,
    prox_last REAL,
    raw_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_clock_anchors_session_mono
    ON clock_anchors(session_id, boot_id, mono_ns);
CREATE INDEX IF NOT EXISTS idx_label_events_session_mono
    ON label_events(session_id, boot_id, mono_ns);
CREATE INDEX IF NOT EXISTS idx_wifi_scans_session_mono
    ON wifi_scans(session_id, boot_id, mono_ns);
CREATE INDEX IF NOT EXISTS idx_lte_phy_session_mono
    ON lte_phy(session_id, boot_id, mono_ns);
CREATE INDEX IF NOT EXISTS idx_lte_mib_session_mono
    ON lte_mib(session_id, boot_id, mono_ns);
CREATE INDEX IF NOT EXISTS idx_gnss_obs_session_mono
    ON gnss_obs(session_id, boot_id, mono_ns);
CREATE INDEX IF NOT EXISTS idx_imu_ticks_session_mono
    ON imu_ticks(session_id, boot_id, mono_ns);
"""

_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def get_boot_id(boot_id_path=DEFAULT_BOOT_ID_PATH):
    """Read kernel boot_id from /proc/sys/kernel/random/boot_id."""
    try:
        with open(boot_id_path, "r", encoding="utf-8") as fh:
            val = fh.read().strip()
            if val:
                return val
    except OSError:
        pass
    return "unknown-boot"


def now_sample(boot_id=None, boot_id_path=DEFAULT_BOOT_ID_PATH, wall_fn=time.time, mono_fn=time.monotonic_ns):
    """Capture a synchronized (boot_id, mono_ns, wall_ts) tuple."""
    bid = boot_id if boot_id is not None else get_boot_id(boot_id_path)
    mono_ns = int(mono_fn())
    wall_ts = float(wall_fn())
    return bid, mono_ns, wall_ts


def init_db(db_path=DEFAULT_LAB_DB, timeout=15.0):
    """Open (and initialize if needed) the WAL-mode lab datasets SQLite database."""
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=timeout)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.executescript(SCHEMA_SQL)
    conn.commit()
    return conn


def load_qc_offset(decode_state_path=DEFAULT_DECODE_STATE):
    """Read numeric qc_offset from decode_state.json, or return None if absent/invalid."""
    try:
        with open(decode_state_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        raw = data.get("qc_offset")
        if raw is None or isinstance(raw, bool):
            return None
        val = float(raw)
        if not math.isfinite(val):
            return None
        return val
    except Exception:
        return None


def align_qc_ts(qc_ts, qc_offset):
    """Compute (qc_aligned_ts, qc_offset, qc_offset_status) without fabricating values.

    In deck/lte_decode.py, qc_offset = qc_ts - wall_mtime, so wall-aligned time is
    qc_ts - qc_offset. If qc_offset is absent (None), qc_aligned_ts is None and
    qc_offset_status is 'UNAVAILABLE'.
    """
    if qc_offset is None or isinstance(qc_offset, bool):
        return None, None, "UNAVAILABLE"
    try:
        off = float(qc_offset)
        if not math.isfinite(off):
            return None, None, "UNAVAILABLE"
    except (TypeError, ValueError):
        return None, None, "UNAVAILABLE"
    if qc_ts is None or isinstance(qc_ts, bool):
        return None, off, "APPLIED"
    try:
        raw = float(qc_ts)
        if not math.isfinite(raw):
            return None, off, "UNAVAILABLE"
    except (TypeError, ValueError):
        return None, off, "UNAVAILABLE"
    return raw - off, off, "APPLIED"


def _row_to_dict(row):
    return dict(row) if row is not None else None


def generate_session_id(name=None, wall_ts=None):
    """Generate a filesystem-safe, sortable session ID."""
    ts = wall_ts if wall_ts is not None else time.time()
    stamp = time.strftime("%Y%m%d_%H%M%S", time.gmtime(ts))
    slug = ""
    if name:
        slug = re.sub(r"[^A-Za-z0-9]+", "_", str(name).strip()).strip("_").lower()[:24]
    suffix = uuid.uuid4().hex[:6]
    if slug:
        return f"{stamp}_{slug}_{suffix}"
    return f"{stamp}_{suffix}"


def validate_session_id(session_id):
    if not session_id or not isinstance(session_id, str):
        raise ValueError("session_id must be a non-empty string")
    if not _SAFE_SESSION_ID_RE.match(session_id) or ".." in session_id:
        raise ValueError(f"invalid session_id: {session_id!r}")
    return session_id


def insert_clock_anchor(
    conn,
    session_id,
    boot_id,
    mono_ns,
    wall_ts,
    delta_mono_s=None,
    delta_wall_s=None,
    drift_s=None,
    discontinuity=0,
    reason="periodic",
    commit=True,
):
    cur = conn.execute(
        """
        INSERT INTO clock_anchors (
            session_id, boot_id, mono_ns, wall_ts,
            delta_mono_s, delta_wall_s, drift_s, discontinuity, reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session_id,
            boot_id,
            int(mono_ns),
            float(wall_ts),
            delta_mono_s,
            delta_wall_s,
            drift_s,
            1 if discontinuity else 0,
            str(reason),
        ),
    )
    if commit:
        conn.commit()
    return cur.lastrowid


def get_active_session(conn):
    row = conn.execute(
        "SELECT * FROM sessions WHERE status = 'ACTIVE' ORDER BY start_wall_ts DESC LIMIT 1"
    ).fetchone()
    return _row_to_dict(row)


def get_session(conn, session_id):
    row = conn.execute(
        "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    return _row_to_dict(row)


def list_sessions(conn, limit=50):
    rows = conn.execute(
        "SELECT * FROM sessions ORDER BY start_wall_ts DESC LIMIT ?", (int(limit),)
    ).fetchall()
    return [dict(r) for r in rows]


def start_session(
    conn,
    name,
    operator=None,
    note=None,
    session_id=None,
    boot_id=None,
    boot_id_path=DEFAULT_BOOT_ID_PATH,
    wall_fn=time.time,
    mono_fn=time.monotonic_ns,
):
    """Create and activate a new capture session, recording an initial clock anchor."""
    if not name or not str(name).strip():
        raise ValueError("session name is required")
    active = get_active_session(conn)
    if active is not None:
        raise RuntimeError(
            f"an active session already exists: {active['session_id']!r}; stop it first"
        )
    bid, mono_ns, wall_ts = now_sample(
        boot_id=boot_id, boot_id_path=boot_id_path, wall_fn=wall_fn, mono_fn=mono_fn
    )
    sid = validate_session_id(session_id) if session_id else generate_session_id(name, wall_ts)
    conn.execute(
        """
        INSERT INTO sessions (
            session_id, name, operator, note, status,
            start_boot_id, start_mono_ns, start_wall_ts,
            stop_boot_id, stop_mono_ns, stop_wall_ts
        ) VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?, NULL, NULL, NULL)
        """,
        (
            sid,
            str(name).strip(),
            str(operator).strip() if operator else None,
            str(note).strip() if note else None,
            bid,
            mono_ns,
            wall_ts,
        ),
    )
    insert_clock_anchor(
        conn,
        session_id=sid,
        boot_id=bid,
        mono_ns=mono_ns,
        wall_ts=wall_ts,
        discontinuity=0,
        reason="session_start",
        commit=False,
    )
    conn.commit()
    return get_session(conn, sid)


def stop_session(
    conn,
    session_id=None,
    boot_id=None,
    boot_id_path=DEFAULT_BOOT_ID_PATH,
    wall_fn=time.time,
    mono_fn=time.monotonic_ns,
):
    """Stop the specified or currently active capture session."""
    target = get_session(conn, session_id) if session_id else get_active_session(conn)
    if target is None:
        raise LookupError("no matching active session found")
    if target["status"] != "ACTIVE":
        return target
    bid, mono_ns, wall_ts = now_sample(
        boot_id=boot_id, boot_id_path=boot_id_path, wall_fn=wall_fn, mono_fn=mono_fn
    )
    conn.execute(
        """
        UPDATE sessions
        SET status = 'STOPPED',
            stop_boot_id = ?,
            stop_mono_ns = ?,
            stop_wall_ts = ?
        WHERE session_id = ?
        """,
        (bid, mono_ns, wall_ts, target["session_id"]),
    )
    insert_clock_anchor(
        conn,
        session_id=target["session_id"],
        boot_id=bid,
        mono_ns=mono_ns,
        wall_ts=wall_ts,
        discontinuity=0,
        reason="session_stop",
        commit=False,
    )
    conn.commit()
    return get_session(conn, target["session_id"])


def add_label_event(
    conn,
    session_id=None,
    room=None,
    activity=None,
    boundary=None,
    note=None,
    source="cli",
    boot_id=None,
    boot_id_path=DEFAULT_BOOT_ID_PATH,
    wall_fn=time.time,
    mono_fn=time.monotonic_ns,
):
    """Append an immutable ground-truth label event to label_events."""
    if not any(v is not None and str(v).strip() != "" for v in (room, activity, boundary, note)):
        raise ValueError("at least one of room, activity, boundary, or note must be provided")
    target = get_session(conn, session_id) if session_id else get_active_session(conn)
    if target is None:
        raise LookupError("no active or matching session found for label event")
    bid, mono_ns, wall_ts = now_sample(
        boot_id=boot_id, boot_id_path=boot_id_path, wall_fn=wall_fn, mono_fn=mono_fn
    )
    cur = conn.execute(
        """
        INSERT INTO label_events (
            session_id, boot_id, mono_ns, wall_ts,
            room, activity, boundary, note, source
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            target["session_id"],
            bid,
            mono_ns,
            wall_ts,
            str(room).strip() if room is not None and str(room).strip() != "" else None,
            str(activity).strip() if activity is not None and str(activity).strip() != "" else None,
            str(boundary).strip() if boundary is not None and str(boundary).strip() != "" else None,
            str(note).strip() if note is not None and str(note).strip() != "" else None,
            str(source or "cli"),
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM label_events WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_dict(row)


def list_label_events(conn, session_id=None, limit=200):
    target = get_session(conn, session_id) if session_id else get_active_session(conn)
    if target is None:
        return []
    rows = conn.execute(
        "SELECT * FROM label_events WHERE session_id = ? ORDER BY id ASC LIMIT ?",
        (target["session_id"], int(limit)),
    ).fetchall()
    return [dict(r) for r in rows]


def session_row_counts(conn, session_id):
    counts = {}
    for table in TABLE_NAMES:
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE session_id = ?", (session_id,)
        ).fetchone()
        counts[table] = int(row["n"]) if row else 0
    return counts
