#!/usr/bin/env python3
# rf_collector.py - STAGE2 fusion collector (TB-X704V). Live sensors only; STANDBY when absent.
# Sources: wpa_supplicant ctrl (Wi-Fi BSS), lte_watch state (DIAG/LTE), /sys polls (USB RTL-SDR,
# microSD), rf_state.json sidecar if a future Android feeder appears (GNSS/BLE/cells).
import glob, json, math, os, re, shutil, socket, sqlite3, subprocess, sys, threading, time

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
import trusted_io
try:
    from rfdb_fleet import (
        RSSI_HIST_KEYS_INDEX_DDLS,
        RSSI_HIST_KEYS_TRIGGER_DDL,
        ensure_rssi_hist_keys,
        get_local_node_id,
        migrate_rfdb_node_provenance,
        table_has_column,
    )
except ImportError:  # pragma: no cover - package import path
    from deck.rfdb_fleet import (
        RSSI_HIST_KEYS_INDEX_DDLS,
        RSSI_HIST_KEYS_TRIGGER_DDL,
        ensure_rssi_hist_keys,
        get_local_node_id,
        migrate_rfdb_node_provenance,
        table_has_column,
    )
try:
    from deck.lab.wifi_sockets import (
        DEFAULT_WPA_SOCK_CANDIDATES,
        resolve_wpa_socket,
    )
except ImportError:  # pragma: no cover - direct script execution inside chroot
    from lab.wifi_sockets import (
        DEFAULT_WPA_SOCK_CANDIDATES,
        resolve_wpa_socket,
    )
try:
    from lab.runtime import MIN_SYNCED_EPOCH_S, prune_sqlite_tables
except ImportError:  # pragma: no cover - package import path
    from deck.lab.runtime import MIN_SYNCED_EPOCH_S, prune_sqlite_tables

SOCK_CANDIDATES = DEFAULT_WPA_SOCK_CANDIDATES
DB = "/root/deck/rf.db"
LTE_STATE = "/data/adb/edge-core/lte_state.json"
SIDE = "/data/adb/edge-core/rf_state.json"
OUT = "/data/adb/edge-core/deck_state.json"
OUI = "/root/deck/oui.txt"
SCAN_S, POLL_S = 15, 5
PRUNE_INTERVAL_S = 3600
RETENTION_S = 7 * 86400
PRUNE_BATCH = 10000
PRUNE_MAX_BATCHES = 10
_DEFAULT_RF_DB_MAX_BYTES = 250 * 1024 * 1024


def _parse_max_bytes_env(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return val if val > 0 else default


RF_DB_MAX_BYTES = _parse_max_bytes_env("DECK_RF_DB_MAX_BYTES", _DEFAULT_RF_DB_MAX_BYTES)
TABLE_RETENTION_S = {
    "rssi_hist": RETENTION_S,
    "events": 30 * 86400,
    "cells": RETENTION_S,
    "phy": RETENTION_S,
    "sib1": RETENTION_S,
    "mib": RETENTION_S,
    "paging": RETENTION_S,
    "gnss": RETENTION_S,
    "wifi": 30 * 86400,
    "ring_manifest": 30 * 86400,
}
TABLE_TS_COL = {
    "wifi": "last",
}
WIFI_MIN_RECENCY_S = 24 * 3600
TABLE_SIZE_CAP_TIER = {
    "rssi_hist": 0,
    "events": 0,
    "cells": 0,
    "phy": 0,
    "sib1": 0,
    "mib": 0,
    "paging": 0,
    "gnss": 0,
    "wifi": 1,
    "ring_manifest": 1,
}
TABLE_MIN_RECENCY_S = {
    "wifi": WIFI_MIN_RECENCY_S,
}
LAZY_LTE_TABLES = ("phy", "sib1", "mib", "paging", "ring_manifest")

def log(*a): print("[collector]", *a, flush=True)

def _table_has_key_pk(conn, table):
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    pk_cols = [r[1] for r in rows if r[5] > 0]
    return pk_cols == ["key"]


def _table_has_unique_key_index(conn, table):
    for row in conn.execute(f"PRAGMA index_list({table})").fetchall():
        # (seq, name, unique, origin, partial)
        if row[2] != 1 or row[4] != 0:
            continue
        idx_name = row[1].replace('"', '""')
        cols = [r[2] for r in conn.execute(f'PRAGMA index_info("{idx_name}")').fetchall()]
        if cols == ["key"]:
            return True
    return False


def _migrate_watch_and_notes_uniqueness(conn):
    need_watch = not _table_has_key_pk(conn, "watch") and not _table_has_unique_key_index(conn, "watch")
    need_notes = not _table_has_key_pk(conn, "notes") and not _table_has_unique_key_index(conn, "notes")
    if not (need_watch or need_notes):
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        if need_watch:
            conn.execute("""
            DELETE FROM watch
            WHERE EXISTS (
                SELECT 1 FROM watch AS w2
                WHERE w2.key IS watch.key
                  AND (
                      (w2.ts IS NOT NULL AND watch.ts IS NULL)
                      OR (w2.ts > watch.ts)
                      OR (w2.ts IS watch.ts AND w2.rowid > watch.rowid)
                  )
            )
            """)
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_watch_key_unique ON watch(key)")
        if need_notes:
            conn.execute("""
            DELETE FROM notes
            WHERE rowid NOT IN (
                SELECT MAX(rowid) FROM notes GROUP BY key
            )
            """)
            conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_notes_key_unique ON notes(key)")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


_NOCASE_TABLE_COLS = (
    ("wifi", "bssid"),
    ("rssi_hist", "key"),
    ("watch", "key"),
    ("notes", "key"),
    ("rssi_hist_keys", "key"),
)

_NORM_WIFI_KEY_SQL = (
    "CASE "
    "WHEN key IS NULL THEN NULL "
    "WHEN LOWER(SUBSTR(TRIM(key), 1, 2)) = 'w:' THEN 'w:' || LOWER(TRIM(SUBSTR(TRIM(key), 3))) "
    "ELSE key END"
)


def _norm_wifi_key(key):
    if not isinstance(key, str):
        return key
    k = key.strip()
    if len(k) >= 2 and k[:2].lower() == "w:":
        return "w:" + k[2:].strip().lower()
    return k


def _table_col_has_nocase(conn, table, col):
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    if not row or not row[0]:
        return True  # Table does not exist; nothing to migrate.
    ddl = row[0]
    m = re.search(r"\((.*)\)", ddl, re.DOTALL)
    body = m.group(1) if m else ddl
    col_pat = rf"(?:^|[\s,(])[\"`\[]?{re.escape(col)}[\"`\]]?\b[^,)]*\bCOLLATE\s+NOCASE\b"
    return re.search(col_pat, body, re.IGNORECASE) is not None


def _tables_needing_nocase_migration(conn):
    existing = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    needed = set()
    for table, col in _NOCASE_TABLE_COLS:
        if table not in existing:
            continue
        if not _table_col_has_nocase(conn, table, col):
            needed.add(table)
        elif table in ("watch", "notes") and not _table_has_key_pk(conn, table):
            needed.add(table)
    return needed


def _resolve_db_file_path(conn, db_path=None):
    if db_path and db_path != ":memory:":
        return db_path
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            if row[1] == "main" and row[2]:
                return row[2]
    except sqlite3.Error:
        pass
    return None


def _has_disk_space_for_rssi_hist_rebuild(conn, db_path=None):
    target_path = _resolve_db_file_path(conn, db_path=db_path)
    if not target_path:
        return True
    try:
        page_count = conn.execute("PRAGMA page_count").fetchone()[0] or 0
        page_size = conn.execute("PRAGMA page_size").fetchone()[0] or 4096
        sqlite_bytes = int(page_count) * int(page_size)
    except sqlite3.Error:
        sqlite_bytes = 0
    try:
        file_bytes = os.path.getsize(target_path) if os.path.exists(target_path) else 0
    except OSError:
        file_bytes = 0
    db_bytes = max(sqlite_bytes, file_bytes)
    required_bytes = max(int(db_bytes * 1.2) + 1024 * 1024, db_bytes)
    target_dir = os.path.dirname(os.path.abspath(target_path)) or "."
    try:
        free_bytes = shutil.disk_usage(target_dir).free
    except OSError as exc:
        log("disk space check failed before rssi_hist rebuild:", exc)
        return False
    if free_bytes < required_bytes:
        log(
            f"skipping rssi_hist NOCASE rebuild: insufficient disk space "
            f"(free={free_bytes}B < required={required_bytes}B)"
        )
        return False
    return True


def _rebuild_wifi_nocase(conn, node_id):
    has_node_id = table_has_column(conn, "wifi", "node_id")
    conn.execute("DROP TABLE IF EXISTS wifi__nocase_new")
    conn.execute(
        f"CREATE TABLE wifi__nocase_new("
        f"bssid TEXT COLLATE NOCASE,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,"
        f"cipher TEXT,vendor TEXT,first REAL,last REAL,"
        f"node_id TEXT NOT NULL DEFAULT '{node_id}',"
        f"PRIMARY KEY(node_id,bssid))"
    )
    if has_node_id:
        conn.execute(
            "INSERT INTO wifi__nocase_new("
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
            (node_id,) * 5,
        )
    else:
        conn.execute(
            "INSERT INTO wifi__nocase_new("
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
            (node_id,),
        )
    conn.execute("DROP TABLE wifi")
    conn.execute("ALTER TABLE wifi__nocase_new RENAME TO wifi")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_wifi_last ON wifi(last)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_wifi_node_last ON wifi(node_id, last)")


def _rebuild_rssi_hist_nocase(conn, node_id):
    has_node_id = table_has_column(conn, "rssi_hist", "node_id")
    conn.execute("DROP TABLE IF EXISTS rssi_hist__nocase_new")
    conn.execute(
        f"CREATE TABLE rssi_hist__nocase_new("
        f"key TEXT COLLATE NOCASE,ts REAL,v REAL,"
        f"node_id TEXT NOT NULL DEFAULT '{node_id}')"
    )
    if has_node_id:
        conn.execute(
            f"INSERT INTO rssi_hist__nocase_new(key,ts,v,node_id) "
            f"SELECT {_NORM_WIFI_KEY_SQL}, ts, v, COALESCE(NULLIF(node_id,''),?) "
            f"FROM rssi_hist",
            (node_id,),
        )
    else:
        conn.execute(
            f"INSERT INTO rssi_hist__nocase_new(key,ts,v,node_id) "
            f"SELECT {_NORM_WIFI_KEY_SQL}, ts, v, ? FROM rssi_hist",
            (node_id,),
        )
    conn.execute("DROP TABLE rssi_hist")
    conn.execute("ALTER TABLE rssi_hist__nocase_new RENAME TO rssi_hist")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rssi_hist_ts ON rssi_hist(ts)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key COLLATE NOCASE, ts)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rssi_hist_node_ts ON rssi_hist(node_id, ts)")


def _rebuild_rssi_hist_keys_nocase(conn):
    conn.execute("DROP TABLE IF EXISTS rssi_hist_keys__nocase_new")
    conn.execute(
        "CREATE TABLE rssi_hist_keys__nocase_new("
        "node_id TEXT NOT NULL,"
        "key TEXT NOT NULL COLLATE NOCASE,"
        "last_ts REAL NOT NULL,"
        "PRIMARY KEY(node_id, key))"
    )
    if table_has_column(conn, "rssi_hist", "node_id"):
        conn.execute(
            f"INSERT INTO rssi_hist_keys__nocase_new(node_id, key, last_ts) "
            f"SELECT node_id, {_NORM_WIFI_KEY_SQL} AS norm_key, MAX(ts) "
            f"FROM rssi_hist "
            f"WHERE key IS NOT NULL AND ts IS NOT NULL AND node_id IS NOT NULL "
            f"GROUP BY node_id, LOWER({_NORM_WIFI_KEY_SQL})"
        )
    conn.execute("DROP TABLE IF EXISTS rssi_hist_keys")
    conn.execute("ALTER TABLE rssi_hist_keys__nocase_new RENAME TO rssi_hist_keys")
    for idx_ddl in RSSI_HIST_KEYS_INDEX_DDLS:
        conn.execute(idx_ddl)
    conn.execute(RSSI_HIST_KEYS_TRIGGER_DDL)


def _rebuild_watch_nocase(conn):
    conn.execute("DROP TABLE IF EXISTS watch__nocase_new")
    conn.execute(
        "CREATE TABLE watch__nocase_new(key TEXT COLLATE NOCASE,ts REAL,PRIMARY KEY(key))"
    )
    conn.execute(
        f"INSERT INTO watch__nocase_new(rowid, key, ts) "
        f"SELECT rid, norm_key, ts FROM ("
        f"  SELECT rowid AS rid, norm_key, ts, "
        f"    ROW_NUMBER() OVER ("
        f"      PARTITION BY CASE WHEN norm_key IS NULL THEN NULL ELSE LOWER(norm_key) END "
        f"      ORDER BY CASE WHEN ts IS NOT NULL THEN 1 ELSE 0 END DESC, ts DESC, rowid DESC"
        f"    ) AS rn "
        f"  FROM (SELECT rowid, {_NORM_WIFI_KEY_SQL} AS norm_key, ts FROM watch)"
        f") WHERE rn = 1"
    )
    conn.execute("DROP TABLE watch")
    conn.execute("ALTER TABLE watch__nocase_new RENAME TO watch")


def _rebuild_notes_nocase(conn):
    conn.execute("DROP TABLE IF EXISTS notes__nocase_new")
    conn.execute(
        "CREATE TABLE notes__nocase_new(key TEXT COLLATE NOCASE,txt TEXT,PRIMARY KEY(key))"
    )
    conn.execute(
        f"INSERT INTO notes__nocase_new(rowid, key, txt) "
        f"SELECT rid, norm_key, txt FROM ("
        f"  SELECT rowid AS rid, norm_key, txt, "
        f"    ROW_NUMBER() OVER ("
        f"      PARTITION BY CASE WHEN norm_key IS NULL THEN NULL ELSE LOWER(norm_key) END "
        f"      ORDER BY CASE WHEN txt IS NOT NULL AND TRIM(txt) != '' THEN 1 ELSE 0 END DESC, "
        f"               rowid DESC"
        f"    ) AS rn "
        f"  FROM (SELECT rowid, {_NORM_WIFI_KEY_SQL} AS norm_key, txt FROM notes)"
        f") WHERE rn = 1"
    )
    conn.execute("DROP TABLE notes")
    conn.execute("ALTER TABLE notes__nocase_new RENAME TO notes")


def _migrate_nocase_collation(conn, default_node_id=None, db_path=None):
    """One-time startup migration rebuilding legacy tables with COLLATE NOCASE.

    Inspects sqlite_master read-only first so normal restarts never acquire a
    write lock. Checks available disk space before copying rssi_hist.
    """
    needed = _tables_needing_nocase_migration(conn)
    if not needed:
        return False
    rebuild_rssi_hist = "rssi_hist" in needed
    if rebuild_rssi_hist and not _has_disk_space_for_rssi_hist_rebuild(conn, db_path=db_path):
        rebuild_rssi_hist = False
        needed = needed - {"rssi_hist", "rssi_hist_keys"}
        if not needed:
            return False
    node_id = default_node_id or get_local_node_id()
    conn.execute("BEGIN IMMEDIATE")
    try:
        # Re-check inside write lock in case another process already migrated.
        needed_now = _tables_needing_nocase_migration(conn)
        if not rebuild_rssi_hist:
            needed_now = needed_now - {"rssi_hist", "rssi_hist_keys"}
        elif "rssi_hist" in needed_now and not _has_disk_space_for_rssi_hist_rebuild(
            conn, db_path=db_path
        ):
            needed_now = needed_now - {"rssi_hist", "rssi_hist_keys"}
        if not needed_now:
            conn.rollback()
            return False
        if "wifi" in needed_now:
            _rebuild_wifi_nocase(conn, node_id)
        if "rssi_hist" in needed_now:
            _rebuild_rssi_hist_nocase(conn, node_id)
            _rebuild_rssi_hist_keys_nocase(conn)
        elif "rssi_hist_keys" in needed_now:
            _rebuild_rssi_hist_keys_nocase(conn)
        if "watch" in needed_now:
            _rebuild_watch_nocase(conn)
        if "notes" in needed_now:
            _rebuild_notes_nocase(conn)
        conn.commit()
        return True
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def db_init():
    node_id = get_local_node_id()
    c = sqlite3.connect(DB, timeout=15)
    c.execute("PRAGMA busy_timeout=15000")
    c.execute("PRAGMA auto_vacuum=INCREMENTAL")
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(f"""
    CREATE TABLE IF NOT EXISTS wifi(bssid TEXT COLLATE NOCASE,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,
      cipher TEXT,vendor TEXT,first REAL,last REAL,node_id TEXT NOT NULL DEFAULT '{node_id}',
      PRIMARY KEY(node_id,bssid));
    CREATE TABLE IF NOT EXISTS events(ts REAL,src TEXT,kind TEXT,data TEXT,
      node_id TEXT NOT NULL DEFAULT '{node_id}');
    CREATE TABLE IF NOT EXISTS cells(ts REAL,sim TEXT,data TEXT,
      node_id TEXT NOT NULL DEFAULT '{node_id}');
    CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT COLLATE NOCASE,ts REAL,v REAL,
      node_id TEXT NOT NULL DEFAULT '{node_id}');
    CREATE TABLE IF NOT EXISTS watch(key TEXT COLLATE NOCASE,ts REAL,PRIMARY KEY(key));
    CREATE TABLE IF NOT EXISTS notes(key TEXT COLLATE NOCASE,txt TEXT,PRIMARY KEY(key));
    CREATE TABLE IF NOT EXISTS gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL,
      node_id TEXT NOT NULL DEFAULT '{node_id}');
    CREATE INDEX IF NOT EXISTS idx_rssi_hist_ts ON rssi_hist(ts);
    CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key COLLATE NOCASE, ts);
    CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
    CREATE INDEX IF NOT EXISTS idx_events_kind_data ON events(kind, data) WHERE kind='NEW_BSSID';
    CREATE INDEX IF NOT EXISTS idx_cells_ts ON cells(ts);
    CREATE INDEX IF NOT EXISTS idx_gnss_ts ON gnss(ts);
    CREATE INDEX IF NOT EXISTS idx_wifi_last ON wifi(last);
    """)
    migrate_rfdb_node_provenance(c, default_node_id=node_id)
    _migrate_nocase_collation(c, default_node_id=node_id, db_path=DB)
    ensure_rssi_hist_keys(c)
    _migrate_watch_and_notes_uniqueness(c)
    c.commit()
    return c

def load_oui():
    m = {}
    try:
        for ln in open(OUI):
            if ln.startswith("#") or not ln.strip():
                continue
            p = ln.split(None, 2)
            if len(p) >= 2:
                hexs = p[0].replace("-", "").upper()
                m[hexs[:6]] = (p[2].strip() if len(p) > 2 else p[1])
    except OSError:
        pass
    return m

def wpa(cmd):
    resolved_sock = resolve_wpa_socket(candidates=SOCK_CANDIDATES)
    if not resolved_sock:
        return "ERR no wpa socket"
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    # client socket must live where uid 1010 (supplicant) can write replies
    tmp = os.path.join(os.path.dirname(resolved_sock), "wpc_%d" % os.getpid())
    try:
        try: os.unlink(tmp)
        except OSError: pass
        s.bind(tmp)
        os.chmod(tmp, 0o666)
        s.connect(resolved_sock)
        s.sendall(cmd.encode())
        s.settimeout(4)
        out = []
        while True:
            try:
                d = s.recv(65536)
            except socket.timeout:
                break
            if not d: break
            out.append(d.decode("utf-8", "replace"))
            if len(d) < 65536: break
        return "".join(out)
    except Exception as e:
        return "ERR " + str(e)
    finally:
        s.close()
        try: os.unlink(tmp)
        except OSError: pass

_LAST_DUMPSYS_DISCONNECTED = False


def _sanitize_mwifiinfo_ssid(raw_ssid):
    ssid = raw_ssid.strip()
    if len(ssid) >= 2 and ssid[0] == '"' and ssid[-1] == '"':
        ssid = ssid[1:-1]
    return ssid.strip() or "<hidden>"


def is_valid_wifi_row(bssid, mhz, rssi, ssid=None, supplicant_state=None):
    """Validate Wi-Fi BSS attributes before inserting into rf.db (ZERO-MOCK)."""
    if not isinstance(bssid, str):
        return False
    bssid_clean = bssid.strip().lower()
    if (
        not bssid_clean
        or ":" not in bssid_clean
        or bssid_clean in ("00:00:00:00:00:00", "02:00:00:00:00:00")
    ):
        return False
    try:
        rssi_val = int(rssi)
        mhz_val = int(mhz)
    except (TypeError, ValueError):
        return False
    if rssi_val < -120 or rssi_val > -1:
        return False
    if not ((2400 <= mhz_val <= 2500) or (4900 <= mhz_val <= 7125)):
        return False
    if ssid is not None:
        ssid_clean = str(ssid).strip().strip('"').strip().lower()
        if ssid_clean == "<unknown ssid>":
            return False
    if supplicant_state is not None:
        if str(supplicant_state).strip().upper() != "COMPLETED":
            return False
    return True


def freq_to_chan(mhz):
    """Map an IEEE 802.11 center frequency in MHz to its channel number."""
    if isinstance(mhz, bool):
        return 0
    try:
        mhz = int(mhz)
    except (TypeError, ValueError):
        return 0
    if mhz == 2484:
        return 14
    if 2412 <= mhz <= 2472:
        return (mhz - 2407) // 5
    if 4900 <= mhz <= 4999:
        return (mhz - 4000) // 5
    if 5000 <= mhz <= 5925:
        return (mhz - 5000) // 5
    if mhz == 5935:
        return 2
    if 5955 <= mhz <= 7115:
        return (mhz - 5950) // 5
    return 0


def parse_dumpsys_wifi(out):
    """Parse dumpsys wifi output into (valid_rows, disconnected_observed)."""
    rows = []
    disconnected = False
    started = False
    for ln in out.splitlines():
        if ln.strip().startswith("BSSID"):
            started = True
            continue
        if not started:
            continue
        p = ln.split()
        if len(p) < 5 or ":" not in p[0]:
            if rows:
                break
            continue
        try:
            mhz = int(p[1]); rssi = int(p[2])
        except ValueError:
            continue
        ssid = " ".join(p[4:-1]) if len(p) > 5 else "<hidden>"
        if is_valid_wifi_row(p[0], mhz, rssi, ssid=ssid):
            rows.append((p[0], mhz, rssi, ssid))
    if not rows:
        for ln in out.splitlines():
            if "mWifiInfo " not in ln:
                continue
            m_ssid = re.search(r"SSID:\s*(.*?),\s*BSSID:", ln)
            m_bssid = re.search(r"BSSID:\s*([0-9a-fA-F:]{17})", ln)
            m_state = re.search(r"Supplicant state:\s*([^,]+)", ln)
            m_rssi = re.search(r"RSSI:\s*(-?\d+)", ln)
            m_freq = re.search(r"Frequency:\s*(-?\d+)MHz", ln)
            sup_state = m_state.group(1).strip().upper() if m_state else ""
            if m_ssid and m_bssid and m_rssi and m_freq:
                ssid = _sanitize_mwifiinfo_ssid(m_ssid.group(1))
                bssid = m_bssid.group(1).strip()
                rssi = int(m_rssi.group(1))
                mhz = int(m_freq.group(1))
                if is_valid_wifi_row(bssid, mhz, rssi, ssid=ssid, supplicant_state=sup_state):
                    rows.append((bssid, mhz, rssi, ssid))
                    disconnected = False
                    break
            disconnected = True
    return rows, disconnected


def _android_cmd_env(base_env=None):
    """Build subprocess environment with /system/bin on PATH for Android wrappers."""
    env = dict(os.environ if base_env is None else base_env)
    path_val = env.get("PATH", "")
    path_parts = [p for p in path_val.split(os.pathsep) if p]
    if "/system/bin" not in path_parts:
        env["PATH"] = (
            "/system/bin" + os.pathsep + path_val if path_val else "/system/bin"
        )
    return env


def dumpsys_bss():
    # fallback when wpa_ctrl is unreachable: parse the framework scan table
    global _LAST_DUMPSYS_DISCONNECTED
    _LAST_DUMPSYS_DISCONNECTED = False
    try:
        proc = subprocess.run(
            ["/system/bin/dumpsys", "wifi"],
            capture_output=True,
            timeout=15,
            env=_android_cmd_env(),
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return []
    if proc.returncode != 0:
        return []
    raw_stdout = proc.stdout or b""
    out = (
        raw_stdout.decode("utf8", "replace")
        if isinstance(raw_stdout, (bytes, bytearray))
        else str(raw_stdout)
    )
    rows, disconnected = parse_dumpsys_wifi(out)
    _LAST_DUMPSYS_DISCONNECTED = disconnected
    return rows

HIST_T = {}
def hist_add(db, key, v, now, node_id=None):
    key = _norm_wifi_key(key)
    nid = node_id or get_local_node_id()
    last = HIST_T.get(key, 0)
    if now < last or now - last >= 60:
        HIST_T[key] = now
        if table_has_column(db, "rssi_hist", "node_id"):
            db.execute(
                "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES(?,?,?,?)",
                (key, now, v, nid),
            )
        else:
            db.execute(
                "INSERT INTO rssi_hist(key,ts,v) VALUES(?,?,?)",
                (key, now, v),
            )
        return True
    return False

WIFISCAN_PATHS = (
    "/data/adb/edge-core/wifiscan/wifi_scan.json",
    "/data/adb/edge-core/wifi_scan.json",
)
WIFISCAN_LAST = {}
WIFISCAN_MAX_FUTURE_S = 120

def wifiscan_poll(db, oui, st):
    # Native helper writes scan rows to its private dir; boot hook binds it at
    # /data/adb/edge-core/wifiscan/. Rows: [ssid, bssid, level, channel, frequency, capabilities]
    for path in WIFISCAN_PATHS:
        try:
            with open(path) as fh:
                stat = os.fstat(fh.fileno())
                file_sig = (stat.st_mtime_ns, stat.st_size)
                doc = json.load(fh)
        except Exception:
            continue
        if not isinstance(doc, dict):
            continue
        ts_raw = doc.get("ts")
        if isinstance(ts_raw, bool) or not isinstance(ts_raw, (int, float)):
            continue
        ts = float(ts_raw)
        if not math.isfinite(ts):
            continue
        rows = doc.get("rows")
        if not isinstance(rows, list) or not rows:
            continue
        now = time.time()
        if ts < now - 120 or ts > now + WIFISCAN_MAX_FUTURE_S:
            continue
        sample_ts = min(ts, now)
        cached = WIFISCAN_LAST.get(path)
        if cached is not None:
            cached_raw_ts, cached_sample_ts, cached_now, cached_n, cached_sig = cached
            same_snapshot = (file_sig == cached_sig and ts == cached_raw_ts)
            clock_stepped_back = (now < cached_now) or (cached_sample_ts > now)
            if same_snapshot or (not clock_stepped_back and sample_ts <= cached_sample_ts):
                st["wifi"] = "LIVE"
                st["wifi_networks"] = cached_n
                st["wifi_src"] = "wifiscan"
                return True
        n = 0
        for r in rows:
            try:
                if not isinstance(r, (list, tuple)) or len(r) < 5:
                    continue
                ssid_raw, bssid_raw, lvl_raw, chan_raw, mhz_raw = r[0], r[1], r[2], r[3], r[4]
                caps_raw = r[5] if len(r) > 5 else "?"
                if not isinstance(bssid_raw, str):
                    continue
                bssid = bssid_raw.strip().lower()
                if not bssid or ":" not in bssid:
                    continue
                if any(isinstance(v, bool) for v in (lvl_raw, chan_raw, mhz_raw)):
                    continue
                lvl = int(lvl_raw)
                chan = int(chan_raw)
                mhz = int(mhz_raw)
                if ssid_raw is None:
                    ssid = "<hidden>"
                elif isinstance(ssid_raw, str):
                    ssid = ssid_raw.strip() or "<hidden>"
                else:
                    continue
                if caps_raw is None:
                    caps = "?"
                elif isinstance(caps_raw, str):
                    caps = caps_raw.strip() or "?"
                else:
                    continue
            except Exception:
                continue
            if not is_valid_wifi_row(bssid, mhz, lvl, ssid=ssid):
                continue
            b6 = bssid.replace(":", "")[:6].upper()
            vend = oui.get(b6, "")
            node_id = get_local_node_id()
            row = db.execute(
                "SELECT first FROM wifi WHERE node_id=? AND bssid=?",
                (node_id, bssid),
            ).fetchone()
            if row:
                db.execute(
                    "UPDATE wifi SET ssid=?,chan=?,mhz=?,rssi=?,cipher=?,vendor=?,last=? "
                    "WHERE node_id=? AND bssid=?",
                    (ssid, chan, mhz, lvl, caps, vend, sample_ts, node_id, bssid),
                )
                hist_add(db, "w:" + bssid, lvl, sample_ts, node_id=node_id)
            else:
                db.execute(
                    "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last,node_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (bssid, ssid, chan, mhz, lvl, caps, vend, sample_ts, sample_ts, node_id),
                )
                db.execute(
                    "INSERT INTO events(ts,src,kind,data,node_id) VALUES(?,?,?,?,?)",
                    (sample_ts, "wifi", "new_bss", bssid + " " + ssid, node_id),
                )
                hist_add(db, "w:" + bssid, lvl, sample_ts, node_id=node_id)
            n += 1
        if n:
            db.commit()
            WIFISCAN_LAST[path] = (ts, sample_ts, now, n, file_sig)
            st["wifi"] = "LIVE"
            st["wifi_networks"] = n
            st["wifi_src"] = "wifiscan"
            return True
    return False

def wifi_poll(db, oui, st):
    global _LAST_DUMPSYS_DISCONNECTED
    if wifiscan_poll(db, oui, st):
        return
    r = wpa("SCAN_RESULTS")
    if r.startswith("ERR") or "FAIL" in r or not r.strip():
        _LAST_DUMPSYS_DISCONNECTED = False
        raw_rows = dumpsys_bss()
        rows = [
            (bssid, mhz, lvl, ssid)
            for bssid, mhz, lvl, ssid in raw_rows
            if is_valid_wifi_row(bssid, mhz, lvl, ssid=ssid)
        ]
        if not rows:
            if _LAST_DUMPSYS_DISCONNECTED or raw_rows:
                st["wifi"] = "STANDBY_DISCONNECTED"
            else:
                st["wifi"] = "STANDBY_CTRL_" + r[:20]
            return
        now = time.time()
        n = 0
        for bssid, mhz, lvl, ssid in rows:
            bssid = bssid.strip().lower()
            chan = freq_to_chan(mhz)
            b6 = bssid.replace(":", "")[:6].upper()
            vend = oui.get(b6, "")
            node_id = get_local_node_id()
            row = db.execute(
                "SELECT first FROM wifi WHERE node_id=? AND bssid=?",
                (node_id, bssid),
            ).fetchone()
            if row:
                db.execute(
                    "UPDATE wifi SET ssid=?,chan=?,mhz=?,rssi=?,vendor=?,last=? "
                    "WHERE node_id=? AND bssid=?",
                    (ssid, chan, mhz, lvl, vend, now, node_id, bssid),
                )
                hist_add(db, "w:" + bssid, lvl, now, node_id=node_id)
            else:
                db.execute(
                    "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last,node_id) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (bssid, ssid, chan, mhz, lvl, "?", vend, now, now, node_id),
                )
                db.execute(
                    "INSERT INTO events(ts,src,kind,data,node_id) VALUES(?,?,?,?,?)",
                    (now, "wifi", "new_bss", bssid + " " + ssid, node_id),
                )
                hist_add(db, "w:" + bssid, lvl, now, node_id=node_id)
            n += 1
        db.commit()
        st["wifi"] = "LIVE"
        st["wifi_networks"] = n
        st["wifi_src"] = "dumpsys"
        return
    lines = r.splitlines()
    if lines and lines[0].lower().startswith("bssid"):
        lines = lines[1:]
    now = time.time()
    n = 0
    for ln in lines:
        if not ln.strip():
            continue
        p = ln.split("\t", 4)
        if len(p) < 4:
            continue
        bssid = p[0].strip().lower()
        if not bssid or ":" not in bssid:
            continue
        freq, signal_level, flags = p[1].strip(), p[2].strip(), p[3].strip()
        ssid_raw = p[4].strip() if len(p) >= 5 else ""
        try:
            mhz = int(freq)
            rssi = int(signal_level)
        except ValueError:
            continue
        enc = flags or "?"
        ssid = ssid_raw or "<hidden>"
        if not is_valid_wifi_row(bssid, mhz, rssi, ssid=ssid):
            continue
        chan = freq_to_chan(mhz)
        b6 = bssid.replace(":", "")[:6].upper()
        vend = oui.get(b6, "")
        node_id = get_local_node_id()
        row = db.execute(
            "SELECT first FROM wifi WHERE node_id=? AND bssid=?",
            (node_id, bssid),
        ).fetchone()
        if row:
            db.execute(
                "UPDATE wifi SET ssid=?,chan=?,mhz=?,rssi=?,cipher=?,vendor=?,last=? "
                "WHERE node_id=? AND bssid=?",
                (ssid, chan, mhz, rssi, enc, vend, now, node_id, bssid),
            )
            hist_add(db, "w:" + bssid, rssi, now, node_id=node_id)
        else:
            db.execute(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last,node_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (bssid, ssid, chan, mhz, rssi, enc, vend, now, now, node_id),
            )
            db.execute(
                "INSERT INTO events(ts,src,kind,data,node_id) VALUES(?,?,?,?,?)",
                (now, "wifi", "new_bss", bssid + " " + ssid, node_id),
            )
            hist_add(db, "w:" + bssid, rssi, now, node_id=node_id)
        n += 1
    db.commit()
    band5 = any(x for x in db.execute("SELECT 1 FROM wifi WHERE mhz>2500 LIMIT 1"))
    st["wifi"] = "LIVE"
    st["wifi_networks"] = n
    st["wifi_5ghz_seen"] = band5

SEEN_SDR = set()

def usb_poll(db, st, seen_sdr=None):
    if seen_sdr is None:
        seen_sdr = SEEN_SDR
    found = set()
    for d in glob.glob("/sys/bus/usb/devices/*/idVendor"):
        try:
            with open(d) as vf, open(d.replace("idVendor", "idProduct")) as pf:
                v = vf.read().strip()
                pid = pf.read().strip()
            if v == "0bda" and pid in ("2832", "2838", "b838", "b832"):
                found.add(v + ":" + pid)
        except OSError:
            pass
    seen_sdr.intersection_update(found)
    if found:
        st["rtl_sdr"] = "PRESENT_NO_KERNEL_DRIVER"  # no dvb/rtl .ko in stock kernel (audit-verified)
        new_devices = sorted(found - seen_sdr)
        if new_devices:
            now = time.time()
            node_id = get_local_node_id()
            for f in new_devices:
                db.execute(
                    "INSERT INTO events(ts,src,kind,data,node_id) VALUES(?,?,?,?,?)",
                    (now, "usb", "rtl_sdr_present", f, node_id),
                )
            db.commit()
            seen_sdr.update(new_devices)
    else:
        st["rtl_sdr"] = "STANDBY_NOT_PRESENT"
    st["sdcard"] = "STANDBY" if not glob.glob("/sys/block/mmcblk1") else "MOUNTED"

def _is_cell_dict(item):
    return isinstance(item, dict) and (
        item.get("pci") is not None or item.get("earfcn") is not None
    )

def _normalize_sidecar_cells(payload):
    if isinstance(payload, list):
        return [item for item in payload if _is_cell_dict(item)]
    if isinstance(payload, dict):
        cells = payload.get("cells")
        if isinstance(cells, list):
            return [item for item in cells if _is_cell_dict(item)]
        if _is_cell_dict(payload):
            return [payload]
    return []

def _valid_lte_pci(raw):
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 <= raw <= 503 else None
    if isinstance(raw, str) and raw.isascii() and raw.isdigit():
        val = int(raw)
        return val if 0 <= val <= 503 else None
    return None

def _measured_lte_signal(cell):
    if not isinstance(cell, dict):
        return None
    for field in ("rsrp", "rssi"):
        val = cell.get(field)
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            continue
        if math.isfinite(val) and -140 <= val <= -20:
            return val
    return None

def lte_poll(db, st):
    try:
        d = json.load(open(LTE_STATE))
        st["lte"] = d.get("status")
        st["lte_diag_bytes"] = d.get("bytes")
        st["lte_sim"] = d.get("sim")
        st["lte_ring_bytes"] = d.get("ring_bytes")
        cells = d.get("cells") or []
        if cells and time.time() - d.get("diag_decode_ts", 0) < 900:
            st["lte"] = d.get("state", "DIAG_SIB_LIVE")
            st["lte_cells"] = cells[:20]
        else:
            st["lte_cells"] = []
    except Exception:
        st["lte"] = "UNAVAILABLE"
        st["lte_cells"] = []
    side_cells = []
    try:
        sim, side_cells = trusted_io.read_rf_state(SIDE)
        side_cells = _normalize_sidecar_cells(side_cells)
        if side_cells:
            if table_has_column(db, "cells", "node_id"):
                db.execute(
                    "INSERT INTO cells(ts,sim,data,node_id) VALUES(?,?,?,?)",
                    (time.time(), sim, json.dumps(side_cells), get_local_node_id()),
                )
            else:
                db.execute(
                    "INSERT INTO cells(ts,sim,data) VALUES(?,?,?)",
                    (time.time(), sim, json.dumps(side_cells)),
                )
            db.commit()
    except Exception:
        pass
    try:
        all_lte_cells = list(st.get("lte_cells") or []) + list(side_cells)
        if db is not None and all_lte_cells:
            now = time.time()
            wrote_hist = False
            for cell in all_lte_cells:
                if not isinstance(cell, dict):
                    continue
                pci = _valid_lte_pci(cell.get("pci"))
                sig = _measured_lte_signal(cell)
                if pci is not None and sig is not None:
                    if hist_add(db, "c:" + str(pci), sig, now):
                        wrote_hist = True
            if wrote_hist:
                db.commit()
    except Exception:
        pass

def prune_db(
    db,
    now=None,
    *,
    batch_size=PRUNE_BATCH,
    max_batches=PRUNE_MAX_BATCHES,
    max_db_bytes=None,
    db_path=None,
):
    if now is None:
        now = time.time()
    try:
        existing = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for table in TABLE_RETENTION_S:
            if table in existing:
                col = TABLE_TS_COL.get(table, "ts")
                db.execute(f"CREATE INDEX IF NOT EXISTS idx_{table}_{col} ON {table}({col})")
        specs = [
            (table, TABLE_TS_COL.get(table, "ts"), window_s)
            for table, window_s in TABLE_RETENTION_S.items()
        ]
        table_tiers = TABLE_SIZE_CAP_TIER
        if "rssi_hist_keys" in existing:
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_rssi_hist_keys_last_ts "
                "ON rssi_hist_keys(last_ts DESC)"
            )
            specs.append(("rssi_hist_keys", "last_ts", RETENTION_S))
            table_tiers = dict(TABLE_SIZE_CAP_TIER)
            table_tiers["rssi_hist_keys"] = 0
        result = prune_sqlite_tables(
            db,
            specs,
            now=now,
            max_db_bytes=RF_DB_MAX_BYTES if max_db_bytes is None else max_db_bytes,
            db_path=db_path,
            batch_size=batch_size,
            max_batches=max_batches,
            min_valid_epoch=MIN_SYNCED_EPOCH_S,
            skip_missing_tables=True,
            always_checkpoint=True,
            table_tiers=table_tiers,
            table_min_recency_s=TABLE_MIN_RECENCY_S,
        )
        return not result.get("skipped", False)
    except sqlite3.OperationalError as e:
        try:
            db.rollback()
        except sqlite3.Error:
            pass
        log("prune_db error:", e)
        return False

def main():
    db = db_init()
    oui = load_oui()
    st = {"ts": None, "sources": {}}
    threading.Thread(target=lambda: wpa("SCAN"), daemon=True).start()
    last_prune = None
    while True:
        t0 = time.monotonic()
        try:
            st = {"ts": time.strftime("%FT%T%z")}
            wifi_poll(db, oui, st)
            usb_poll(db, st)
            lte_poll(db, st)
            now_mono = time.monotonic()
            if last_prune is None or now_mono - last_prune >= PRUNE_INTERVAL_S:
                if prune_db(db, time.time()):
                    last_prune = time.monotonic()
            st["ble"] = "STANDBY_STACK_LOCKED"   # A7 adapter not root-enableable; enable-vault route in report
            st["gnss"] = "STANDBY_NO_CLIENT_PATH" # feed path: kiosk WebView geolocation (phase 5)
            tmp = OUT + ".tmp"
            with open(tmp, "w") as f:
                json.dump(st, f)
            os.replace(tmp, OUT)
            wpa("SCAN")
        except Exception as e:
            try:
                db.rollback()
            except Exception:
                pass
            log("loop error:", e)
        finally:
            elapsed = time.monotonic() - t0
            time.sleep(min(SCAN_S, max(1, SCAN_S - elapsed)))

if __name__ == "__main__":
    main()
