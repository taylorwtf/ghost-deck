#!/usr/bin/env python3
"""Canonical SQLite schema definitions for rf.db shared by collector and LTE decoder."""

try:
    from rfdb_fleet import DEFAULT_NODE_ID, validate_node_id
except ImportError:  # pragma: no cover - package import path
    from deck.rfdb_fleet import DEFAULT_NODE_ID, validate_node_id

CORE_TABLES = (
    "wifi",
    "events",
    "cells",
    "rssi_hist",
    "watch",
    "notes",
    "gnss",
)

LTE_TABLES = (
    "phy",
    "sib1",
    "mib",
    "paging",
    "ring_manifest",
)

ALL_TABLES = CORE_TABLES + LTE_TABLES


def _resolve_node_id(default_node_id=None):
    return validate_node_id(default_node_id) or DEFAULT_NODE_ID


def _cells_table_ddl(nid):
    return f"CREATE TABLE IF NOT EXISTS cells(ts REAL,sim TEXT,data TEXT,node_id TEXT NOT NULL DEFAULT '{nid}')"


_CELLS_INDEX_DDL = "CREATE INDEX IF NOT EXISTS idx_cells_ts ON cells(ts)"


def core_schema_ddl(default_node_id=DEFAULT_NODE_ID):
    nid = _resolve_node_id(default_node_id)
    return (
        f"CREATE TABLE IF NOT EXISTS wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,"
        f"cipher TEXT,vendor TEXT,first REAL,last REAL,node_id TEXT NOT NULL DEFAULT '{nid}',"
        f"PRIMARY KEY(node_id,bssid))",
        f"CREATE TABLE IF NOT EXISTS events(ts REAL,src TEXT,kind TEXT,data TEXT,"
        f"node_id TEXT NOT NULL DEFAULT '{nid}')",
        _cells_table_ddl(nid),
        f"CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT,ts REAL,v REAL,"
        f"node_id TEXT NOT NULL DEFAULT '{nid}')",
        "CREATE TABLE IF NOT EXISTS watch(key TEXT,ts REAL,PRIMARY KEY(key))",
        "CREATE TABLE IF NOT EXISTS notes(key TEXT,txt TEXT,PRIMARY KEY(key))",
        f"CREATE TABLE IF NOT EXISTS gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL,"
        f"node_id TEXT NOT NULL DEFAULT '{nid}')",
        "CREATE INDEX IF NOT EXISTS idx_rssi_hist_ts ON rssi_hist(ts)",
        "CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key, ts)",
        "CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)",
        _CELLS_INDEX_DDL,
        "CREATE INDEX IF NOT EXISTS idx_gnss_ts ON gnss(ts)",
        "CREATE INDEX IF NOT EXISTS idx_wifi_last ON wifi(last)",
    )


def lte_schema_ddl(default_node_id=DEFAULT_NODE_ID):
    nid = _resolve_node_id(default_node_id)
    return (
        f"CREATE TABLE IF NOT EXISTS phy(ts REAL,rssi INTEGER,node_id TEXT NOT NULL DEFAULT '{nid}')",
        f"CREATE TABLE IF NOT EXISTS sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT,"
        f"node_id TEXT NOT NULL DEFAULT '{nid}')",
        f"CREATE TABLE IF NOT EXISTS mib(ts REAL,json TEXT,node_id TEXT NOT NULL DEFAULT '{nid}')",
        f"CREATE TABLE IF NOT EXISTS paging(ts REAL,n INTEGER,recs INTEGER,"
        f"node_id TEXT NOT NULL DEFAULT '{nid}')",
        f"CREATE TABLE IF NOT EXISTS ring_manifest(path TEXT,size INTEGER,sha TEXT,ts REAL,"
        f"node_id TEXT NOT NULL DEFAULT '{nid}',PRIMARY KEY(node_id,path))",
        "CREATE INDEX IF NOT EXISTS idx_phy_ts ON phy(ts)",
        "CREATE INDEX IF NOT EXISTS idx_sib1_ts ON sib1(ts)",
        "CREATE INDEX IF NOT EXISTS idx_mib_ts ON mib(ts)",
        "CREATE INDEX IF NOT EXISTS idx_paging_ts ON paging(ts)",
        "CREATE INDEX IF NOT EXISTS idx_ring_manifest_ts ON ring_manifest(ts)",
    )


def lte_flush_ddl(default_node_id=DEFAULT_NODE_ID):
    nid = _resolve_node_id(default_node_id)
    return lte_schema_ddl(nid) + (
        _cells_table_ddl(nid),
        _CELLS_INDEX_DDL,
    )


def full_schema_ddl(default_node_id=DEFAULT_NODE_ID):
    nid = _resolve_node_id(default_node_id)
    return core_schema_ddl(nid) + lte_schema_ddl(nid)


CORE_SCHEMA_DDL = core_schema_ddl()
LTE_SCHEMA_DDL = lte_schema_ddl()

# Standalone lte_decode._flush_rfdb() writes to all 5 LTE tables plus cells.
LTE_FLUSH_DDL = lte_flush_ddl()

FULL_SCHEMA_DDL = full_schema_ddl()


def ensure_full_schema(conn, default_node_id=None):
    """Idempotently create all 12 canonical rf.db tables and their timestamp indexes."""
    for ddl in full_schema_ddl(default_node_id):
        conn.execute(ddl)


def ensure_lte_schema(conn, default_node_id=None):
    """Idempotently create the LTE tables, cells table, and their timestamp indexes."""
    for ddl in lte_flush_ddl(default_node_id):
        conn.execute(ddl)
