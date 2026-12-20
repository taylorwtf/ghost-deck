#!/usr/bin/env python3
"""Shared SQLite helper and canonical schema DDL for rf.db."""

import contextlib
import os
import sqlite3
from urllib.parse import quote

DEFAULT_RFDB = "/root/deck/rf.db"
DEFAULT_TIMEOUT = 15
BUSY_TIMEOUT_MS = 15000

RFDB_SCHEMA_TABLES = (
    (
        "CREATE TABLE IF NOT EXISTS wifi("
        "bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,"
        "cipher TEXT,vendor TEXT,first REAL,last REAL,PRIMARY KEY(bssid))"
    ),
    "CREATE TABLE IF NOT EXISTS events(ts REAL,src TEXT,kind TEXT,data TEXT)",
    "CREATE TABLE IF NOT EXISTS cells(ts REAL,sim TEXT,data TEXT)",
    "CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT,ts REAL,v REAL)",
    "CREATE TABLE IF NOT EXISTS watch(key TEXT,ts REAL)",
    "CREATE TABLE IF NOT EXISTS notes(key TEXT,txt TEXT)",
    "CREATE TABLE IF NOT EXISTS gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL)",
    "CREATE TABLE IF NOT EXISTS sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT)",
    "CREATE TABLE IF NOT EXISTS ring_manifest(path TEXT PRIMARY KEY,size INTEGER,sha TEXT,ts REAL)",
    "CREATE TABLE IF NOT EXISTS phy(ts REAL,rssi INTEGER)",
    "CREATE TABLE IF NOT EXISTS mib(ts REAL,json TEXT)",
    "CREATE TABLE IF NOT EXISTS paging(ts REAL,n INTEGER,recs INTEGER)",
)

RFDB_SCHEMA_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_rssi_hist_ts ON rssi_hist(ts)",
    "CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key, ts)",
    "CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)",
    "CREATE INDEX IF NOT EXISTS idx_cells_ts ON cells(ts)",
)

RFDB_SCHEMA = RFDB_SCHEMA_TABLES + RFDB_SCHEMA_INDEXES


def _ro_uri(path):
    """Build a URL-encoded SQLite read-only file: URI."""
    encoded = quote(os.fspath(path), safe="/")
    return f"file:{encoded}?mode=ro"


def _busy_timeout_ms(timeout):
    return int(round(timeout * 1000))


def open_ro(path=DEFAULT_RFDB, timeout=DEFAULT_TIMEOUT):
    """Open rf.db in read-only URI mode with busy_timeout configured."""
    conn = sqlite3.connect(_ro_uri(path), uri=True, timeout=timeout)
    try:
        conn.execute(f"PRAGMA busy_timeout={_busy_timeout_ms(timeout)}")
    except Exception:
        conn.close()
        raise
    return conn


def open_rw(path=DEFAULT_RFDB, timeout=DEFAULT_TIMEOUT, isolation_level=""):
    """Open rf.db in read-write WAL mode with busy_timeout and NORMAL sync."""
    conn = sqlite3.connect(
        os.fspath(path),
        timeout=timeout,
        isolation_level=isolation_level,
    )
    try:
        conn.execute(f"PRAGMA busy_timeout={_busy_timeout_ms(timeout)}")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        conn.close()
        raise
    return conn


@contextlib.contextmanager
def connect_ro(path=DEFAULT_RFDB, timeout=DEFAULT_TIMEOUT):
    """Context manager yielding a read-only rf.db connection and closing it on exit."""
    conn = open_ro(path=path, timeout=timeout)
    try:
        yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def connect_rw(path=DEFAULT_RFDB, timeout=DEFAULT_TIMEOUT, isolation_level=""):
    """Context manager yielding a read-write WAL rf.db connection.

    Rolls back any uncommitted transaction on error and always closes the connection.
    """
    conn = open_rw(path=path, timeout=timeout, isolation_level=isolation_level)
    try:
        yield conn
    except BaseException:
        if getattr(conn, "in_transaction", False):
            try:
                if isolation_level is None:
                    conn.execute("ROLLBACK")
                else:
                    conn.rollback()
            except Exception:
                pass
        raise
    finally:
        conn.close()


def ensure_schema(conn):
    """Create all canonical rf.db tables and startup indexes on conn."""
    for ddl in RFDB_SCHEMA:
        conn.execute(ddl)
    return conn
