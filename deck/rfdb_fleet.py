#!/usr/bin/env python3
"""Shared rf.db multi-node provenance schema migration and fleet helpers."""

import json
import os
import re
import time

DEFAULT_NODE_ID = "tb-x704v"
USB_DIAG_NODE_ID = "i9-com3"
NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_FLEET_NODES = 64
MAX_FLEET_META_BYTES = 4096

TELEMETRY_TABLES = (
    "wifi",
    "events",
    "cells",
    "rssi_hist",
    "gnss",
    "sib1",
    "ring_manifest",
    "phy",
    "mib",
    "paging",
)

_NODE_INDEX_SPECS = {
    "wifi": (
        ("idx_wifi_last", "wifi(last)"),
        ("idx_wifi_node_last", "wifi(node_id, last)"),
    ),
    "ring_manifest": (
        ("idx_ring_manifest_ts", "ring_manifest(ts)"),
        ("idx_ring_manifest_node_ts", "ring_manifest(node_id, ts)"),
    ),
    "events": (("idx_events_node_ts", "events(node_id, ts)"),),
    "cells": (("idx_cells_node_ts", "cells(node_id, ts)"),),
    "rssi_hist": (
        ("idx_rssi_hist_node_ts", "rssi_hist(node_id, ts)"),
    ),
    "gnss": (("idx_gnss_node_ts", "gnss(node_id, ts)"),),
    "sib1": (
        ("idx_sib1_pci_ts", "sib1(pci, ts)"),
        ("idx_sib1_node_ts", "sib1(node_id, ts)"),
    ),
    "phy": (("idx_phy_node_ts", "phy(node_id, ts)"),),
    "mib": (("idx_mib_node_ts", "mib(node_id, ts)"),),
    "paging": (("idx_paging_node_ts", "paging(node_id, ts)"),),
}

FLEET_NODES_DDL = """
CREATE TABLE IF NOT EXISTS fleet_nodes(
    node_id TEXT PRIMARY KEY,
    role TEXT NOT NULL DEFAULT 'sensor',
    last_seen REAL NOT NULL,
    diag_state TEXT NOT NULL DEFAULT 'UNKNOWN',
    diag_bytes INTEGER NOT NULL DEFAULT 0,
    meta TEXT NOT NULL DEFAULT '{}'
)
"""

RSSI_HIST_KEYS_DDL = """
CREATE TABLE IF NOT EXISTS rssi_hist_keys(
    node_id TEXT NOT NULL,
    key TEXT NOT NULL COLLATE NOCASE,
    last_ts REAL NOT NULL,
    PRIMARY KEY(node_id, key)
)
"""

RSSI_HIST_KEYS_INDEX_DDLS = (
    "CREATE INDEX IF NOT EXISTS idx_rssi_hist_keys_last_ts ON rssi_hist_keys(last_ts DESC)",
    "CREATE INDEX IF NOT EXISTS idx_rssi_hist_keys_node_last_ts ON rssi_hist_keys(node_id, last_ts DESC)",
)

RSSI_HIST_KEYS_TRIGGER_NAME = "trg_rssi_hist_keys_ai"

RSSI_HIST_KEYS_TRIGGER_DDL = f"""
CREATE TRIGGER IF NOT EXISTS {RSSI_HIST_KEYS_TRIGGER_NAME}
AFTER INSERT ON rssi_hist
WHEN NEW.key IS NOT NULL AND NEW.ts IS NOT NULL AND NEW.node_id IS NOT NULL
BEGIN
    INSERT INTO rssi_hist_keys(node_id, key, last_ts)
    VALUES (NEW.node_id, NEW.key, NEW.ts)
    ON CONFLICT(node_id, key) DO UPDATE SET last_ts = excluded.last_ts
    WHERE excluded.last_ts > rssi_hist_keys.last_ts;
END
"""


def ensure_rssi_hist_keys(conn):
    """Idempotently create rssi_hist_keys, its indexes, AFTER INSERT trigger, and backfill."""
    if not table_exists(conn, "rssi_hist") or not table_has_column(conn, "rssi_hist", "node_id"):
        return False
    had_table = table_exists(conn, "rssi_hist_keys")
    had_trigger = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name=?",
            (RSSI_HIST_KEYS_TRIGGER_NAME,),
        ).fetchone()
        is not None
    )
    conn.execute(RSSI_HIST_KEYS_DDL)
    for idx_ddl in RSSI_HIST_KEYS_INDEX_DDLS:
        conn.execute(idx_ddl)
    conn.execute(RSSI_HIST_KEYS_TRIGGER_DDL)
    need_backfill = not had_table or not had_trigger
    if not need_backfill:
        has_any_key = conn.execute("SELECT 1 FROM rssi_hist_keys LIMIT 1").fetchone() is not None
        if not has_any_key:
            has_any_hist = conn.execute("SELECT 1 FROM rssi_hist LIMIT 1").fetchone() is not None
            need_backfill = has_any_hist
    if need_backfill:
        conn.execute(
            "INSERT INTO rssi_hist_keys(node_id, key, last_ts) "
            "SELECT node_id, key, MAX(ts) FROM rssi_hist "
            "WHERE key IS NOT NULL AND ts IS NOT NULL AND node_id IS NOT NULL "
            "GROUP BY node_id, key "
            "ON CONFLICT(node_id, key) DO UPDATE SET last_ts = excluded.last_ts "
            "WHERE excluded.last_ts > rssi_hist_keys.last_ts"
        )
    return need_backfill


def validate_node_id(raw):
    """Return a validated node_id string or None if invalid."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or not NODE_ID_RE.match(cleaned):
        return None
    return cleaned


def get_local_node_id():
    """Return configured DECK_NODE_ID or the default local node ID."""
    return validate_node_id(os.environ.get("DECK_NODE_ID")) or DEFAULT_NODE_ID


def get_local_ring_node_ids():
    """Return deduplicated local and USB DIAG node IDs for ring_manifest queries."""
    local = get_local_node_id()
    if local == USB_DIAG_NODE_ID:
        return (local,)
    return (local, USB_DIAG_NODE_ID)


def get_reserved_node_ids():
    """Return the set of reserved local/USB node IDs that remote ingest cannot claim."""
    return frozenset((DEFAULT_NODE_ID, USB_DIAG_NODE_ID, get_local_node_id()))


def is_reserved_node_id(node_id):
    """Return True if node_id is reserved for local or USB-tethered telemetry."""
    nid = validate_node_id(node_id)
    if not nid:
        return False
    return nid in get_reserved_node_ids()


def table_exists(conn, table):
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def table_columns(conn, table):
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return [r[1] for r in rows]


def table_has_column(conn, table, col):
    return col in table_columns(conn, table)


def table_pk_columns(conn, table):
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    pk_rows = sorted((r for r in rows if r[5] > 0), key=lambda r: r[5])
    return [r[1] for r in pk_rows]


def _rebuild_wifi_composite_pk(conn, default_node_id, has_node_id):
    conn.execute("DROP TABLE IF EXISTS wifi__fleet_new")
    conn.execute(
        f"CREATE TABLE wifi__fleet_new("
        f"bssid TEXT COLLATE NOCASE,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,"
        f"cipher TEXT,vendor TEXT,first REAL,last REAL,"
        f"node_id TEXT NOT NULL DEFAULT '{default_node_id}',"
        f"PRIMARY KEY(node_id,bssid))"
    )
    if has_node_id:
        conn.execute(
            "INSERT INTO wifi__fleet_new("
            "bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last,node_id) "
            "SELECT bssid_norm,ssid,chan,mhz,rssi,cipher,vendor,"
            "COALESCE(min_pos_first,min_first),max_last,nid "
            "FROM ("
            "  SELECT "
            "    CASE WHEN bssid IS NULL THEN NULL ELSE LOWER(TRIM(bssid)) END AS bssid_norm,"
            "    ssid,chan,mhz,rssi,cipher,vendor,"
            "    COALESCE(NULLIF(node_id,''),?) AS nid,"
            "    MIN(CASE WHEN first > 0 THEN first END) OVER ("
            "      PARTITION BY COALESCE(NULLIF(node_id,''),?), "
            "                   CASE WHEN bssid IS NULL THEN NULL ELSE LOWER(TRIM(bssid)) END"
            "    ) AS min_pos_first,"
            "    MIN(first) OVER ("
            "      PARTITION BY COALESCE(NULLIF(node_id,''),?), "
            "                   CASE WHEN bssid IS NULL THEN NULL ELSE LOWER(TRIM(bssid)) END"
            "    ) AS min_first,"
            "    MAX(last) OVER ("
            "      PARTITION BY COALESCE(NULLIF(node_id,''),?), "
            "                   CASE WHEN bssid IS NULL THEN NULL ELSE LOWER(TRIM(bssid)) END"
            "    ) AS max_last,"
            "    ROW_NUMBER() OVER ("
            "      PARTITION BY COALESCE(NULLIF(node_id,''),?), "
            "                   CASE WHEN bssid IS NULL THEN NULL ELSE LOWER(TRIM(bssid)) END "
            "      ORDER BY COALESCE(last,0) DESC, "
            "               CASE WHEN bssid = LOWER(TRIM(bssid)) THEN 1 ELSE 0 END DESC, "
            "               rowid DESC"
            "    ) AS rn "
            "  FROM wifi"
            ") WHERE rn = 1",
            (default_node_id,) * 5,
        )
    else:
        conn.execute(
            "INSERT INTO wifi__fleet_new("
            "bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last,node_id) "
            "SELECT bssid_norm,ssid,chan,mhz,rssi,cipher,vendor,"
            "COALESCE(min_pos_first,min_first),max_last,? "
            "FROM ("
            "  SELECT "
            "    CASE WHEN bssid IS NULL THEN NULL ELSE LOWER(TRIM(bssid)) END AS bssid_norm,"
            "    ssid,chan,mhz,rssi,cipher,vendor,"
            "    MIN(CASE WHEN first > 0 THEN first END) OVER ("
            "      PARTITION BY CASE WHEN bssid IS NULL THEN NULL ELSE LOWER(TRIM(bssid)) END"
            "    ) AS min_pos_first,"
            "    MIN(first) OVER ("
            "      PARTITION BY CASE WHEN bssid IS NULL THEN NULL ELSE LOWER(TRIM(bssid)) END"
            "    ) AS min_first,"
            "    MAX(last) OVER ("
            "      PARTITION BY CASE WHEN bssid IS NULL THEN NULL ELSE LOWER(TRIM(bssid)) END"
            "    ) AS max_last,"
            "    ROW_NUMBER() OVER ("
            "      PARTITION BY CASE WHEN bssid IS NULL THEN NULL ELSE LOWER(TRIM(bssid)) END "
            "      ORDER BY COALESCE(last,0) DESC, "
            "               CASE WHEN bssid = LOWER(TRIM(bssid)) THEN 1 ELSE 0 END DESC, "
            "               rowid DESC"
            "    ) AS rn "
            "  FROM wifi"
            ") WHERE rn = 1",
            (default_node_id,),
        )
    conn.execute("DROP TABLE wifi")
    conn.execute("ALTER TABLE wifi__fleet_new RENAME TO wifi")


def _rebuild_ring_manifest_composite_pk(conn, default_node_id, has_node_id):
    conn.execute("DROP TABLE IF EXISTS ring_manifest__fleet_new")
    conn.execute(
        f"CREATE TABLE ring_manifest__fleet_new("
        f"path TEXT,size INTEGER,sha TEXT,ts REAL,"
        f"node_id TEXT NOT NULL DEFAULT '{default_node_id}',"
        f"PRIMARY KEY(node_id,path))"
    )
    if has_node_id:
        conn.execute(
            "INSERT INTO ring_manifest__fleet_new(path,size,sha,ts,node_id) "
            "SELECT path,size,sha,ts,"
            "COALESCE(NULLIF(node_id,''),"
            "CASE WHEN substr(path, 1, 5) = 'usb__' THEN ? ELSE ? END) "
            "FROM ring_manifest",
            (USB_DIAG_NODE_ID, default_node_id),
        )
    else:
        conn.execute(
            "INSERT INTO ring_manifest__fleet_new(path,size,sha,ts,node_id) "
            "SELECT path,size,sha,ts,"
            "CASE WHEN substr(path, 1, 5) = 'usb__' THEN ? ELSE ? END "
            "FROM ring_manifest",
            (USB_DIAG_NODE_ID, default_node_id),
        )
    conn.execute("DROP TABLE ring_manifest")
    conn.execute("ALTER TABLE ring_manifest__fleet_new RENAME TO ring_manifest")


def _repair_usb_ring_manifest_node_ids(conn, default_node_id):
    if default_node_id == USB_DIAG_NODE_ID:
        return
    conn.execute(
        "DELETE FROM ring_manifest "
        "WHERE node_id = ? AND substr(path, 1, 5) = 'usb__' "
        "AND EXISTS ("
        "  SELECT 1 FROM ring_manifest AS usb "
        "  WHERE usb.node_id = ? AND usb.path = ring_manifest.path"
        ")",
        (default_node_id, USB_DIAG_NODE_ID),
    )
    conn.execute(
        "UPDATE ring_manifest SET node_id = ? "
        "WHERE node_id = ? AND substr(path, 1, 5) = 'usb__'",
        (USB_DIAG_NODE_ID, default_node_id),
    )


def migrate_rfdb_node_provenance(conn, default_node_id=None):
    """Idempotently add node_id provenance, composite PKs, indexes, and fleet_nodes.

    Safe to call under WAL mode with busy_timeout=15000, both standalone and
    inside an active BEGIN IMMEDIATE transaction (e.g. lte_decode._flush_rfdb).
    """
    node_default = validate_node_id(default_node_id) or get_local_node_id()
    in_tx = bool(getattr(conn, "in_transaction", False))
    started_tx = False
    if not in_tx:
        conn.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        conn.execute(FLEET_NODES_DDL)
        existing_tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for table in TELEMETRY_TABLES:
            if table not in existing_tables:
                continue
            cols = table_columns(conn, table)
            has_node_id = "node_id" in cols
            pk_cols = table_pk_columns(conn, table)
            if table == "wifi" and pk_cols == ["bssid"]:
                _rebuild_wifi_composite_pk(conn, node_default, has_node_id)
            elif table == "ring_manifest" and pk_cols == ["path"]:
                _rebuild_ring_manifest_composite_pk(conn, node_default, has_node_id)
            elif table == "ring_manifest" and pk_cols == ["node_id", "path"]:
                _repair_usb_ring_manifest_node_ids(conn, node_default)
            elif not has_node_id:
                conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN node_id TEXT NOT NULL DEFAULT '{node_default}'"
                )
            for idx_name, idx_target in _NODE_INDEX_SPECS.get(table, ()):
                conn.execute(f"CREATE INDEX IF NOT EXISTS {idx_name} ON {idx_target}")
        if "rssi_hist" in existing_tables:
            ensure_rssi_hist_keys(conn)
        if started_tx:
            conn.execute("COMMIT")
    except Exception:
        if started_tx and getattr(conn, "in_transaction", False):
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
        raise


def upsert_fleet_node(
    conn,
    node_id,
    role=None,
    last_seen=None,
    diag_state=None,
    diag_bytes=None,
    meta=None,
    max_nodes=MAX_FLEET_NODES,
):
    """Insert or update a fleet node heartbeat record in fleet_nodes."""
    nid = validate_node_id(node_id)
    if not nid:
        raise ValueError("invalid_node_id")
    ts = time.time() if last_seen is None else float(last_seen)
    role_val = None
    if role is not None:
        role_val = str(role).strip()[:32] or None
    diag_val = None
    if diag_state is not None:
        diag_val = str(diag_state).strip()[:64] or None
    dbytes_val = None
    if diag_bytes is not None:
        try:
            dbytes_val = max(0, int(diag_bytes))
        except (TypeError, ValueError):
            dbytes_val = 0
    if meta is None:
        meta_val = None
    elif isinstance(meta, str):
        meta_val = meta
    else:
        meta_val = json.dumps(meta, sort_keys=True, separators=(",", ":"))
    if meta_val is not None and len(meta_val.encode("utf-8")) > MAX_FLEET_META_BYTES:
        raise ValueError("meta_too_large")
    if max_nodes is not None and max_nodes > 0:
        exists = conn.execute(
            "SELECT 1 FROM fleet_nodes WHERE node_id=?",
            (nid,),
        ).fetchone()
        if exists is None:
            cur_count = conn.execute("SELECT COUNT(*) FROM fleet_nodes").fetchone()[0]
            if cur_count >= max_nodes:
                raise ValueError("fleet_node_limit_exceeded")
    insert_role = role_val if role_val is not None else "sensor"
    insert_diag = diag_val if diag_val is not None else "UNKNOWN"
    insert_dbytes = dbytes_val if dbytes_val is not None else 0
    insert_meta = meta_val if meta_val is not None else "{}"
    conn.execute(
        "INSERT INTO fleet_nodes(node_id,role,last_seen,diag_state,diag_bytes,meta) "
        "VALUES(?,?,?,?,?,?) "
        "ON CONFLICT(node_id) DO UPDATE SET "
        "role=CASE WHEN excluded.last_seen >= fleet_nodes.last_seen "
        "THEN COALESCE(?,fleet_nodes.role) ELSE fleet_nodes.role END,"
        "diag_state=CASE WHEN excluded.last_seen >= fleet_nodes.last_seen "
        "THEN COALESCE(?,fleet_nodes.diag_state) ELSE fleet_nodes.diag_state END,"
        "diag_bytes=CASE WHEN excluded.last_seen >= fleet_nodes.last_seen "
        "THEN COALESCE(?,fleet_nodes.diag_bytes) ELSE fleet_nodes.diag_bytes END,"
        "meta=CASE WHEN excluded.last_seen >= fleet_nodes.last_seen "
        "THEN COALESCE(?,fleet_nodes.meta) ELSE fleet_nodes.meta END,"
        "last_seen=MAX(fleet_nodes.last_seen,excluded.last_seen)",
        (
            nid,
            insert_role,
            ts,
            insert_diag,
            insert_dbytes,
            insert_meta,
            role_val,
            diag_val,
            dbytes_val,
            meta_val,
        ),
    )
