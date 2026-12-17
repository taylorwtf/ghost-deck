#!/usr/bin/env python3
"""Shared SQLite helper for Ghost Deck daemons.

Provides:
- read_conn(): read-only (mode=ro) context manager with busy_timeout and finally-close.
- write_tx(): immediate read-write transaction (BEGIN IMMEDIATE) context manager
  configuring WAL mode, synchronous=NORMAL, busy_timeout>=15000, and
  journal_size_limit=16777216, with automatic commit/rollback and finally-close.
- ensure_schema() / migrate_conn(): idempotent PRAGMA user_version schema migration
  that deduplicates watch/notes (keeping highest rowid per key), rebuilds them with
  PRIMARY KEY(key), and creates timestamp indexes.
- wal_checkpoint(): runs PRAGMA wal_checkpoint(TRUNCATE) on a short-lived connection.
"""

import contextlib
import os
import sqlite3
import urllib.parse

DEFAULT_DB = "/root/deck/rf.db"
DEFAULT_TIMEOUT = 15.0
BUSY_TIMEOUT_MS = 15000
JOURNAL_SIZE_LIMIT = 16777216  # 16 MiB
SCHEMA_VERSION = 1

_VALID_CHECKPOINT_MODES = ("PASSIVE", "FULL", "RESTART", "TRUNCATE")

_BASE_TABLES_DDL = (
    "CREATE TABLE IF NOT EXISTS wifi("
    "bssid TEXT, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER, "
    "cipher TEXT, vendor TEXT, first REAL, last REAL, PRIMARY KEY(bssid))",
    "CREATE TABLE IF NOT EXISTS events(ts REAL, src TEXT, kind TEXT, data TEXT)",
    "CREATE TABLE IF NOT EXISTS cells(ts REAL, sim TEXT, data TEXT)",
    "CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT, ts REAL, v REAL)",
    "CREATE TABLE IF NOT EXISTS watch(key TEXT PRIMARY KEY, ts REAL)",
    "CREATE TABLE IF NOT EXISTS notes(key TEXT PRIMARY KEY, txt TEXT)",
    "CREATE TABLE IF NOT EXISTS gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL)",
    "CREATE TABLE IF NOT EXISTS sib1(ts REAL, pci INTEGER, earfcn INTEGER, data TEXT)",
    "CREATE TABLE IF NOT EXISTS ring_manifest(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)",
    "CREATE TABLE IF NOT EXISTS phy(ts REAL, rssi INTEGER)",
    "CREATE TABLE IF NOT EXISTS mib(ts REAL, json TEXT)",
    "CREATE TABLE IF NOT EXISTS paging(ts REAL, n INTEGER, recs INTEGER)",
)

_INDEXES_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key, ts)",
    "CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)",
    "CREATE INDEX IF NOT EXISTS idx_cells_ts ON cells(ts)",
    "CREATE INDEX IF NOT EXISTS idx_phy_ts ON phy(ts)",
    "CREATE INDEX IF NOT EXISTS idx_sib1_ts ON sib1(ts)",
    "CREATE INDEX IF NOT EXISTS idx_mib_ts ON mib(ts)",
    "CREATE INDEX IF NOT EXISTS idx_gnss_ts ON gnss(ts)",
)


def _ro_uri(db_path):
    abs_path = os.path.abspath(db_path)
    return "file:%s?mode=ro" % urllib.parse.quote(abs_path, safe="/")


def _busy_ms(timeout):
    return max(0, int(float(timeout) * 1000))


def _configure_rw(conn, timeout):
    conn.execute("PRAGMA busy_timeout=%d" % _busy_ms(timeout))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA journal_size_limit=%d" % JOURNAL_SIZE_LIMIT)


@contextlib.contextmanager
def read_conn(db_path=DEFAULT_DB, timeout=None):
    """Open a read-only SQLite connection and always close it in finally."""
    eff_timeout = float(DEFAULT_TIMEOUT if timeout is None else timeout)
    conn = sqlite3.connect(_ro_uri(db_path), uri=True, timeout=eff_timeout)
    try:
        conn.execute("PRAGMA busy_timeout=%d" % _busy_ms(eff_timeout))
        conn.execute("PRAGMA query_only=ON")
        yield conn
    finally:
        conn.close()


@contextlib.contextmanager
def write_tx(db_path=DEFAULT_DB, timeout=None, migrate=False):
    """Open a WAL-mode read-write connection in a BEGIN IMMEDIATE transaction.

    Commits on normal exit, rolls back on exception, and always closes in finally.
    """
    eff_timeout = float(DEFAULT_TIMEOUT if timeout is None else timeout)
    conn = sqlite3.connect(db_path, timeout=eff_timeout, isolation_level=None)
    try:
        _configure_rw(conn, eff_timeout)
        conn.execute("BEGIN IMMEDIATE")
        try:
            if migrate:
                migrate_conn(conn)
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
    finally:
        conn.close()


def _has_key_primary_key(conn, table):
    info = conn.execute("PRAGMA table_info(%s)" % table).fetchall()
    for row in info:
        # row: (cid, name, type, notnull, dflt_value, pk)
        if row[1] == "key" and row[5] == 1:
            return True
    return False


def _rebuild_kv_table(conn, table, val_col, val_type):
    tmp_table = "%s_new" % table
    conn.execute("DROP TABLE IF EXISTS %s" % tmp_table)
    conn.execute(
        "CREATE TABLE %s(key TEXT PRIMARY KEY, %s %s)" % (tmp_table, val_col, val_type)
    )
    conn.execute(
        "INSERT INTO %s(key, %s) "
        "SELECT t.key, t.%s "
        "FROM %s t "
        "INNER JOIN ("
        "  SELECT key, MAX(rowid) AS max_rowid "
        "  FROM %s "
        "  WHERE key IS NOT NULL "
        "  GROUP BY key"
        ") latest ON t.rowid = latest.max_rowid"
        % (tmp_table, val_col, val_col, table, table)
    )
    conn.execute("DROP TABLE %s" % table)
    conn.execute("ALTER TABLE %s RENAME TO %s" % (tmp_table, table))


def migrate_conn(conn):
    """Run idempotent schema migration inside an active BEGIN IMMEDIATE transaction."""
    ver = conn.execute("PRAGMA user_version").fetchone()[0]
    if ver >= SCHEMA_VERSION:
        return ver

    for ddl in _BASE_TABLES_DDL:
        conn.execute(ddl)

    if not _has_key_primary_key(conn, "watch"):
        _rebuild_kv_table(conn, "watch", "ts", "REAL")

    if not _has_key_primary_key(conn, "notes"):
        _rebuild_kv_table(conn, "notes", "txt", "TEXT")

    for idx_ddl in _INDEXES_DDL:
        conn.execute(idx_ddl)

    conn.execute("PRAGMA user_version=%d" % SCHEMA_VERSION)
    return SCHEMA_VERSION


def ensure_schema(db_path=DEFAULT_DB, timeout=None):
    """Idempotently initialize tables, primary keys, and indexes under BEGIN IMMEDIATE."""
    with write_tx(db_path, timeout=timeout, migrate=True):
        pass


def wal_checkpoint(db_path=DEFAULT_DB, mode="TRUNCATE", timeout=None):
    """Run PRAGMA wal_checkpoint(mode) and return (busy, log, checkpointed)."""
    mode_u = str(mode).upper()
    if mode_u not in _VALID_CHECKPOINT_MODES:
        raise ValueError("invalid checkpoint mode: %r" % (mode,))
    if not os.path.exists(db_path):
        return (0, 0, 0)
    eff_timeout = float(DEFAULT_TIMEOUT if timeout is None else timeout)
    conn = sqlite3.connect(db_path, timeout=eff_timeout, isolation_level=None)
    try:
        _configure_rw(conn, eff_timeout)
        row = conn.execute("PRAGMA wal_checkpoint(%s)" % mode_u).fetchone()
        if not row:
            return (0, 0, 0)
        return (int(row[0]), int(row[1]), int(row[2]))
    finally:
        conn.close()
