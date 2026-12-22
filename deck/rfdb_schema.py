#!/usr/bin/env python3
"""Canonical SQLite schema definitions for rf.db shared by collector and LTE decoder."""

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

_CELLS_TABLE_DDL = "CREATE TABLE IF NOT EXISTS cells(ts REAL,sim TEXT,data TEXT)"
_CELLS_INDEX_DDL = "CREATE INDEX IF NOT EXISTS idx_cells_ts ON cells(ts)"

CORE_SCHEMA_DDL = (
    "CREATE TABLE IF NOT EXISTS wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,"
    "cipher TEXT,vendor TEXT,first REAL,last REAL,PRIMARY KEY(bssid))",
    "CREATE TABLE IF NOT EXISTS events(ts REAL,src TEXT,kind TEXT,data TEXT)",
    _CELLS_TABLE_DDL,
    "CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT,ts REAL,v REAL)",
    "CREATE TABLE IF NOT EXISTS watch(key TEXT,ts REAL,PRIMARY KEY(key))",
    "CREATE TABLE IF NOT EXISTS notes(key TEXT,txt TEXT,PRIMARY KEY(key))",
    "CREATE TABLE IF NOT EXISTS gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL)",
    "CREATE INDEX IF NOT EXISTS idx_rssi_hist_ts ON rssi_hist(ts)",
    "CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key, ts)",
    "CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)",
    _CELLS_INDEX_DDL,
    "CREATE INDEX IF NOT EXISTS idx_gnss_ts ON gnss(ts)",
    "CREATE INDEX IF NOT EXISTS idx_wifi_last ON wifi(last)",
)

LTE_SCHEMA_DDL = (
    "CREATE TABLE IF NOT EXISTS phy(ts REAL,rssi INTEGER)",
    "CREATE TABLE IF NOT EXISTS sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT)",
    "CREATE TABLE IF NOT EXISTS mib(ts REAL,json TEXT)",
    "CREATE TABLE IF NOT EXISTS paging(ts REAL,n INTEGER,recs INTEGER)",
    "CREATE TABLE IF NOT EXISTS ring_manifest(path TEXT PRIMARY KEY,size INTEGER,sha TEXT,ts REAL)",
    "CREATE INDEX IF NOT EXISTS idx_phy_ts ON phy(ts)",
    "CREATE INDEX IF NOT EXISTS idx_sib1_ts ON sib1(ts)",
    "CREATE INDEX IF NOT EXISTS idx_mib_ts ON mib(ts)",
    "CREATE INDEX IF NOT EXISTS idx_paging_ts ON paging(ts)",
    "CREATE INDEX IF NOT EXISTS idx_ring_manifest_ts ON ring_manifest(ts)",
)

# Standalone lte_decode._flush_rfdb() writes to all 5 LTE tables plus cells.
LTE_FLUSH_DDL = LTE_SCHEMA_DDL + (
    _CELLS_TABLE_DDL,
    _CELLS_INDEX_DDL,
)

FULL_SCHEMA_DDL = CORE_SCHEMA_DDL + LTE_SCHEMA_DDL


def ensure_full_schema(conn):
    """Idempotently create all 12 canonical rf.db tables and their timestamp indexes."""
    for ddl in FULL_SCHEMA_DDL:
        conn.execute(ddl)


def ensure_lte_schema(conn):
    """Idempotently create the LTE tables, cells table, and their timestamp indexes."""
    for ddl in LTE_FLUSH_DDL:
        conn.execute(ddl)
