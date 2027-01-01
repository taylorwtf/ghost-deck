#!/usr/bin/env python3
"""Shared SQLite connection helpers and canonical schema DDL for rf.db."""

import contextlib
import os
import sqlite3
from urllib.parse import quote

try:
    from rfdb_fleet import DEFAULT_NODE_ID, get_local_node_id, validate_node_id
except ImportError:  # pragma: no cover - package import path
    from deck.rfdb_fleet import DEFAULT_NODE_ID, get_local_node_id, validate_node_id

DEFAULT_RFDB_PATH = "/root/deck/rf.db"
DEFAULT_TIMEOUT = 15
DEFAULT_BUSY_TIMEOUT_MS = 15000

COLLECTOR_TABLES = (
    "wifi",
    "events",
    "cells",
    "rssi_hist",
    "watch",
    "notes",
    "gnss",
)

LTE_TABLES = (
    "sib1",
    "ring_manifest",
    "phy",
    "mib",
    "paging",
    "cells",
)

ALL_TABLES = (
    "wifi",
    "events",
    "cells",
    "rssi_hist",
    "watch",
    "notes",
    "gnss",
    "sib1",
    "ring_manifest",
    "phy",
    "mib",
    "paging",
)

_AUTO_VACUUM_MODES = frozenset({"NONE", "FULL", "INCREMENTAL", "0", "1", "2"})

_TABLE_DDL_TEMPLATES = {
    "wifi": (
        "CREATE TABLE IF NOT EXISTS wifi("
        "bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,"
        "cipher TEXT,vendor TEXT,first REAL,last REAL,"
        "node_id TEXT NOT NULL DEFAULT '{node_id}',"
        "PRIMARY KEY(node_id,bssid))"
    ),
    "events": (
        "CREATE TABLE IF NOT EXISTS events("
        "ts REAL,src TEXT,kind TEXT,data TEXT,"
        "node_id TEXT NOT NULL DEFAULT '{node_id}')"
    ),
    "cells": (
        "CREATE TABLE IF NOT EXISTS cells("
        "ts REAL,sim TEXT,data TEXT,"
        "node_id TEXT NOT NULL DEFAULT '{node_id}')"
    ),
    "rssi_hist": (
        "CREATE TABLE IF NOT EXISTS rssi_hist("
        "key TEXT,ts REAL,v REAL,"
        "node_id TEXT NOT NULL DEFAULT '{node_id}')"
    ),
    "watch": "CREATE TABLE IF NOT EXISTS watch(key TEXT,ts REAL,PRIMARY KEY(key))",
    "notes": "CREATE TABLE IF NOT EXISTS notes(key TEXT,txt TEXT,PRIMARY KEY(key))",
    "gnss": (
        "CREATE TABLE IF NOT EXISTS gnss("
        "ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL,"
        "node_id TEXT NOT NULL DEFAULT '{node_id}')"
    ),
    "sib1": (
        "CREATE TABLE IF NOT EXISTS sib1("
        "ts REAL,pci INTEGER,earfcn INTEGER,data TEXT,"
        "node_id TEXT NOT NULL DEFAULT '{node_id}')"
    ),
    "ring_manifest": (
        "CREATE TABLE IF NOT EXISTS ring_manifest("
        "path TEXT,size INTEGER,sha TEXT,ts REAL,"
        "node_id TEXT NOT NULL DEFAULT '{node_id}',"
        "PRIMARY KEY(node_id,path))"
    ),
    "phy": (
        "CREATE TABLE IF NOT EXISTS phy("
        "ts REAL,rssi INTEGER,"
        "node_id TEXT NOT NULL DEFAULT '{node_id}')"
    ),
    "mib": (
        "CREATE TABLE IF NOT EXISTS mib("
        "ts REAL,json TEXT,"
        "node_id TEXT NOT NULL DEFAULT '{node_id}')"
    ),
    "paging": (
        "CREATE TABLE IF NOT EXISTS paging("
        "ts REAL,n INTEGER,recs INTEGER,"
        "node_id TEXT NOT NULL DEFAULT '{node_id}')"
    ),
}

_TABLE_INDEX_DDLS = {
    "wifi": (
        "CREATE INDEX IF NOT EXISTS idx_wifi_last ON wifi(last)",
    ),
    "events": (
        "CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)",
        "CREATE INDEX IF NOT EXISTS idx_events_kind_data ON events(kind, data) WHERE kind='NEW_BSSID'",
    ),
    "cells": (
        "CREATE INDEX IF NOT EXISTS idx_cells_ts ON cells(ts)",
    ),
    "rssi_hist": (
        "CREATE INDEX IF NOT EXISTS idx_rssi_hist_ts ON rssi_hist(ts)",
        "CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key, ts)",
    ),
    "gnss": (
        "CREATE INDEX IF NOT EXISTS idx_gnss_ts ON gnss(ts)",
    ),
    "sib1": (
        "CREATE INDEX IF NOT EXISTS idx_sib1_pci_ts ON sib1(pci, ts)",
    ),
    "ring_manifest": (
        "CREATE INDEX IF NOT EXISTS idx_ring_manifest_ts ON ring_manifest(ts)",
    ),
}


def build_ro_uri(path=DEFAULT_RFDB_PATH):
    """Build a URL-encoded SQLite read-only file: URI for ``path``."""
    raw = os.fspath(path)
    encoded = quote(raw, safe="/")
    return f"file:{encoded}?mode=ro"


def open_ro(
    path=DEFAULT_RFDB_PATH,
    *,
    timeout=DEFAULT_TIMEOUT,
    busy_timeout_ms=DEFAULT_BUSY_TIMEOUT_MS,
):
    """Open ``rf.db`` in read-only URI mode with busy_timeout configured."""
    conn = sqlite3.connect(build_ro_uri(path), uri=True, timeout=timeout)
    try:
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
    except Exception:
        conn.close()
        raise
    return conn


@contextlib.contextmanager
def connect_ro(
    path=DEFAULT_RFDB_PATH,
    *,
    timeout=DEFAULT_TIMEOUT,
    busy_timeout_ms=DEFAULT_BUSY_TIMEOUT_MS,
):
    """Context-managed read-only SQLite connection for ``rf.db``."""
    conn = open_ro(path, timeout=timeout, busy_timeout_ms=busy_timeout_ms)
    try:
        yield conn
    finally:
        conn.close()


def open_rw(
    path=DEFAULT_RFDB_PATH,
    *,
    timeout=DEFAULT_TIMEOUT,
    busy_timeout_ms=DEFAULT_BUSY_TIMEOUT_MS,
    isolation_level="",
    auto_vacuum=None,
):
    """Open ``rf.db`` read-write with WAL, synchronous=NORMAL, and busy_timeout."""
    if auto_vacuum is not None:
        av_str = str(auto_vacuum).upper()
        if av_str not in _AUTO_VACUUM_MODES:
            raise ValueError(f"invalid auto_vacuum mode: {auto_vacuum!r}")
    else:
        av_str = None

    conn = sqlite3.connect(os.fspath(path), timeout=timeout, isolation_level=isolation_level)
    try:
        conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        if av_str is not None:
            conn.execute(f"PRAGMA auto_vacuum={av_str}")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    except Exception:
        conn.close()
        raise
    return conn


@contextlib.contextmanager
def connect_rw(
    path=DEFAULT_RFDB_PATH,
    *,
    timeout=DEFAULT_TIMEOUT,
    busy_timeout_ms=DEFAULT_BUSY_TIMEOUT_MS,
    isolation_level="",
    auto_vacuum=None,
):
    """Context-managed read-write SQLite connection with rollback-on-error and close."""
    conn = open_rw(
        path,
        timeout=timeout,
        busy_timeout_ms=busy_timeout_ms,
        isolation_level=isolation_level,
        auto_vacuum=auto_vacuum,
    )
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


def ensure_schema(conn, tables=None, default_node_id=None):
    """Idempotently create canonical ``rf.db`` tables and startup indexes.

    When ``tables`` is ``None`` (the default), creates all 12 ``rf.db`` tables
    and all canonical startup indexes. When ``tables`` is provided, creates
    only the requested subset of tables and their associated indexes.

    Uses individual ``conn.execute`` calls (never ``executescript``) so it is
    safe to invoke inside an active ``BEGIN IMMEDIATE`` transaction.
    """
    node_id = validate_node_id(default_node_id) or get_local_node_id()
    target_tables = ALL_TABLES if tables is None else tuple(tables)
    seen = set()
    for tbl in target_tables:
        if tbl in seen:
            continue
        seen.add(tbl)
        tmpl = _TABLE_DDL_TEMPLATES.get(tbl)
        if tmpl is None:
            raise ValueError(f"unknown rf.db table: {tbl!r}")
        conn.execute(tmpl.format(node_id=node_id))
        for idx_ddl in _TABLE_INDEX_DDLS.get(tbl, ()):
            conn.execute(idx_ddl)
