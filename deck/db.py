#!/usr/bin/env python3
"""Centralized SQLite connection helpers and schema bootstrap for Ghost Deck rf.db."""

import contextlib
import sqlite3

Error = sqlite3.Error
OperationalError = sqlite3.OperationalError

RFDB = "/root/deck/rf.db"
TIMEOUT = 15
BUSY_TIMEOUT_MS = 15000
_UNSET = object()

SCHEMA = """
CREATE TABLE IF NOT EXISTS wifi(
    bssid TEXT,
    ssid TEXT,
    chan INTEGER,
    mhz INTEGER,
    rssi INTEGER,
    cipher TEXT,
    vendor TEXT,
    first REAL,
    last REAL,
    PRIMARY KEY(bssid)
);
CREATE TABLE IF NOT EXISTS events(ts REAL, src TEXT, kind TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS cells(ts REAL, sim TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT, ts REAL, v REAL);
CREATE TABLE IF NOT EXISTS watch(key TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS notes(key TEXT, txt TEXT);
CREATE TABLE IF NOT EXISTS gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL);
CREATE TABLE IF NOT EXISTS sib1(ts REAL, pci INTEGER, earfcn INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS ring_manifest(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL);
CREATE TABLE IF NOT EXISTS phy(ts REAL, rssi INTEGER);
CREATE TABLE IF NOT EXISTS mib(ts REAL, json TEXT);
CREATE TABLE IF NOT EXISTS paging(ts REAL, n INTEGER, recs INTEGER);
CREATE INDEX IF NOT EXISTS idx_rssi_hist_ts ON rssi_hist(ts);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_cells_ts ON cells(ts);
"""


@contextlib.contextmanager
def ro_db(path=RFDB):
    """Open a hardened read-only SQLite connection and close it deterministically."""
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=TIMEOUT)
    try:
        conn.execute("PRAGMA busy_timeout=%d" % BUSY_TIMEOUT_MS)
        yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def rw_db(path=RFDB, isolation_level=_UNSET):
    """Open a WAL-mode read-write SQLite connection with rollback on error and deterministic close."""
    if isolation_level is _UNSET:
        conn = sqlite3.connect(path, timeout=TIMEOUT)
    else:
        conn = sqlite3.connect(path, timeout=TIMEOUT, isolation_level=isolation_level)
    try:
        conn.execute("PRAGMA busy_timeout=%d" % BUSY_TIMEOUT_MS)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        yield conn
        if isolation_level is _UNSET:
            conn.commit()
        elif conn.in_transaction:
            conn.execute("COMMIT")
    except BaseException:
        try:
            if isolation_level is _UNSET:
                conn.rollback()
            elif conn.in_transaction:
                conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def init_schema(path=RFDB):
    """Idempotently initialize WAL mode and all 12 rf.db tables."""
    with rw_db(path) as conn:
        conn.executescript(SCHEMA)
