import io
import json
import os
import random
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import lte_decode  # noqa: E402
import modem_log  # noqa: E402
import rf_collector  # noqa: E402


EXPECTED_INDEXES = {
    "idx_rssi_hist_key_ts_v",
    "idx_rssi_hist_ts_key_v",
    "idx_events_ts_kind",
    "idx_events_kind_data",
    "idx_cells_ts",
    "idx_wifi_last",
    "idx_notes_key_txt",
    "idx_watch_key_ts",
    "idx_sib1_ts",
    "idx_ring_manifest_ts",
    "idx_phy_ts_rssi",
    "idx_mib_ts",
}


def _create_unindexed_schema(conn):
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,
          cipher TEXT,vendor TEXT,first REAL,last REAL,PRIMARY KEY(bssid));
        CREATE TABLE IF NOT EXISTS events(ts REAL,src TEXT,kind TEXT,data TEXT);
        CREATE TABLE IF NOT EXISTS cells(ts REAL,sim TEXT,data TEXT);
        CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT,ts REAL,v REAL);
        CREATE TABLE IF NOT EXISTS watch(key TEXT,ts REAL);
        CREATE TABLE IF NOT EXISTS notes(key TEXT,txt TEXT);
        CREATE TABLE IF NOT EXISTS gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL);
        CREATE TABLE IF NOT EXISTS sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT);
        CREATE TABLE IF NOT EXISTS ring_manifest(path TEXT PRIMARY KEY,size INTEGER,sha TEXT,ts REAL);
        CREATE TABLE IF NOT EXISTS phy(ts REAL,rssi INTEGER);
        CREATE TABLE IF NOT EXISTS mib(ts REAL,json TEXT);
        CREATE TABLE IF NOT EXISTS paging(ts REAL,n INTEGER,recs INTEGER);
        """
    )
    conn.commit()


def _invoke_handler_method(method_name, path):
    """Invoke a deck_server.H method directly and return (status, parsed_json)."""
    captured = {}

    class _FakeHandler(deck_server.H):
        def __init__(self, req_path):
            self.path = req_path

        def _send(self, code, body, ctype="application/json", extra_headers=None):
            captured["code"] = code
            captured["body"] = body

    h = _FakeHandler(path)
    getattr(h, method_name)()
    return captured["code"], json.loads(captured["body"])


class TestSqliteIndexesAndHotpaths(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "rf.db")

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_db_init_upgrades_existing_unindexed_db_without_data_loss(self):
        # Create pre-change unindexed rf.db with existing rows
        c = sqlite3.connect(self.db_path)
        _create_unindexed_schema(c)
        now = time.time()
        c.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:dd:ee:01", "NET1", 6, 2437, -55, "WPA2", "Acme", now - 3600, now),
        )
        c.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:aa:bb:cc:dd:ee:01", now - 60, -56.0))
        c.execute("INSERT INTO events VALUES(?,?,?,?)", (now - 30, "wifi", "NEW_BSSID", "aa:bb:cc:dd:ee:01"))
        c.execute("INSERT INTO cells VALUES(?,?,?)", (now - 30, "ABSENT", "[]"))
        c.execute("INSERT INTO phy VALUES(?,?)", (now - 20, -82))
        c.execute("INSERT INTO sib1 VALUES(?,?,?,?)", (now - 20, 101, 2100, '{"cell_id":1}'))
        c.execute("INSERT INTO mib VALUES(?,?)", (now - 20, '{"dl_bw":50}'))
        c.execute("INSERT INTO ring_manifest VALUES(?,?,?,?)", ("a.dlf", 123, "abc", now - 10))
        c.execute("INSERT INTO notes VALUES(?,?)", ("w:aa:bb:cc:dd:ee:01", "office"))
        c.execute("INSERT INTO watch VALUES(?,?)", ("w:aa:bb:cc:dd:ee:01", now - 10))
        c.commit()

        existing_indexes = {
            r[0]
            for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_autoindex_%'"
            )
        }
        self.assertEqual(existing_indexes, set())
        c.close()

        # Run startup db_init from both rf_collector and lte_decode
        c_col = rf_collector.db_init(self.db_path)
        c_col.close()
        lte_decode.db_init(self.db_path)

        # Idempotent second run must succeed cleanly
        c_col2 = rf_collector.db_init(self.db_path)
        c_col2.close()
        lte_decode.db_init(self.db_path)

        c = sqlite3.connect(self.db_path)
        created_indexes = {
            r[0]
            for r in c.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_autoindex_%'"
            )
        }
        self.assertTrue(EXPECTED_INDEXES.issubset(created_indexes))

        # Verify zero data loss across all tables
        for tbl in ("wifi", "rssi_hist", "events", "cells", "phy", "sib1", "mib", "ring_manifest", "notes", "watch"):
            self.assertEqual(c.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0], 1, f"row lost in {tbl}")
        c.close()

    def test_explain_query_plan_all_audited_queries_use_indexes(self):
        c = rf_collector.db_init(self.db_path)
        c.close()
        lte_decode.db_init(self.db_path)

        c = sqlite3.connect(self.db_path)
        now = time.time()
        t24 = now - 86400
        t6 = now - 6 * 3600
        t40 = now - 40 * 60
        t7d = now - 7 * 86400

        audited_queries = [
            ("vault", "SELECT path,size,sha,ts FROM ring_manifest ORDER BY ts DESC LIMIT ?", (40,)),
            (
                "heat",
                "SELECT r.ts, w.chan, r.key FROM rssi_hist r JOIN wifi w ON w.bssid = substr(r.key,3) WHERE r.ts > ?",
                (t6,),
            ),
            ("atlas_wifi", "SELECT bssid,ssid,chan,mhz,rssi,first,last FROM wifi ORDER BY last DESC LIMIT ?", (24,)),
            (
                "atlas_hist",
                "SELECT key,count(*) FROM rssi_hist WHERE key IN (?,?) GROUP BY key",
                ("w:aa:bb:cc:dd:ee:01", "w:aa:bb:cc:dd:ee:02"),
            ),
            ("atlas_events", "SELECT data,count(*) FROM events WHERE kind='NEW_BSSID' GROUP BY data", ()),
            ("lte_truth_cells", "SELECT ts,sim,data FROM cells WHERE ts>? ORDER BY ts", (t24,)),
            ("lte_truth_mib", "SELECT ts,json FROM mib ORDER BY ts DESC LIMIT 1", ()),
            ("hist_phy", "SELECT ts,rssi FROM phy WHERE ts>? ORDER BY ts", (t24,)),
            ("hist_cells", "SELECT ts,sim,data FROM cells WHERE ts>?", (t24,)),
            ("hist_events", "SELECT ts,src,kind,data FROM events WHERE ts>? ORDER BY ts DESC LIMIT 80", (t24,)),
            ("s2_sib1", "SELECT pci, data FROM (SELECT pci,data FROM sib1 ORDER BY ts DESC LIMIT 40)", ()),
            ("insights_hist", "SELECT key,ts,v FROM rssi_hist WHERE ts>=?", (t24,)),
            (
                "insights_arrivals",
                "SELECT key,MIN(ts) FROM rssi_hist WHERE key IN (?,?) GROUP BY key",
                ("w:aa:bb:cc:dd:ee:01", "w:aa:bb:cc:dd:ee:02"),
            ),
            (
                "field_events",
                "SELECT ts,kind,data FROM events WHERE ts>=? AND +kind IN "
                "('NEW_BSSID','NEW_CELL','CELL_RECONFIG','WATCHLIST_SEEN') ORDER BY ts",
                (t24,),
            ),
            ("contact_hist_7d", "SELECT ts,v FROM rssi_hist WHERE key=? AND ts>? ORDER BY ts DESC", ("w:a", t7d)),
            ("contact_notes", "SELECT txt FROM notes WHERE key=?", ("w:a",)),
            ("contact_watch", "SELECT ts FROM watch WHERE key=?", ("w:a",)),
            (
                "hists_batched",
                "WITH top_keys AS ("
                "  SELECT DISTINCT key FROM (SELECT key FROM rssi_hist ORDER BY ts DESC) LIMIT 60"
                ") "
                "SELECT t.key, r.ts, r.v FROM top_keys t "
                "LEFT JOIN rssi_hist r ON r.key = t.key AND r.ts >= ?",
                (t40,),
            ),
            ("modem_phy", "SELECT ts,rssi FROM phy ORDER BY ts DESC LIMIT 1", ()),
            ("modem_sib1", "SELECT ts,pci,earfcn,data FROM sib1 ORDER BY ts DESC LIMIT 1", ()),
            ("modem_mib", "SELECT ts,json FROM mib ORDER BY ts DESC LIMIT 1", ()),
        ]

        for name, sql, params in audited_queries:
            plan_lines = [r[3] for r in c.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()]
            joined = " ; ".join(plan_lines)
            for line in plan_lines:
                self.assertNotIn(
                    "USE TEMP B-TREE FOR ORDER BY",
                    line,
                    f"{name} unexpectedly used temp B-tree for ORDER BY: {joined}",
                )
                # Ensure no full table SCAN (allow CTE scan 'SCAN t' or indexed 'USING INDEX'/'USING COVERING INDEX')
                if line.startswith("SCAN ") and line != "SCAN t":
                    self.assertTrue(
                        "USING INDEX" in line or "USING COVERING INDEX" in line,
                        f"{name} performed full table scan: {joined}",
                    )
        c.close()

    def test_parity_hists_contact_insights_atlas_and_single_query_hists(self):
        c = rf_collector.db_init(self.db_path)
        lte_decode.db_init(self.db_path)

        fixed_now = 1765000000.0
        random.seed(7)

        # Populate 75 Wi-Fi BSSIDs
        bssids = [f"aa:bb:cc:dd:{i // 256:02x}:{i % 256:02x}" for i in range(75)]
        c.executemany(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            [
                (
                    b,
                    f"Net_{i}" if i % 5 else "",
                    1 + (i % 11),
                    2412 + 5 * (i % 11),
                    -50 - (i % 35),
                    "WPA2",
                    "Vendor",
                    fixed_now - 5 * 86400 + i * 10,
                    fixed_now - i * 15,
                )
                for i, b in enumerate(bssids)
            ],
        )

        # Populate rssi_hist with varied patterns:
        # - bssids[0]: > 720 points in last 7 days (800 pts)
        # - bssids[1]: 10 points in last 7 days + 50 points older than 7 days (tests fallback)
        # - bssids[2..39]: recent points within 40 mins + older points
        # - bssids[40..59]: max_ts 2 hours ago (in top 60, but 0 points >= t0 for 40m window!)
        # - bssids[60..69]: older than 2 days (outside top 60)
        # - bssids[70..72]: true new arrivals (< 900s ago, 8 samples each)
        # - bssids[73]: returning device (samples 3 days ago + 8 samples in last 5 min -> NOT arrival!)
        hist_rows = []
        # bssids[0]: 800 pts over last 3 days
        for j in range(800):
            hist_rows.append((f"w:{bssids[0]}", fixed_now - 2000 - j * 300, -60.0 - (j % 10)))
        hist_rows.append((f"w:{bssids[0]}", fixed_now - 10, -55.0))

        # bssids[1]: 10 pts in last 7d + 50 pts 10 days ago
        for j in range(10):
            hist_rows.append((f"w:{bssids[1]}", fixed_now - 30 - j * 60, -62.0))
        for j in range(50):
            hist_rows.append((f"w:{bssids[1]}", fixed_now - 10 * 86400 - j * 60, -72.0))

        # bssids[2..39]: recent + 24h points (including approaching/receding slopes)
        for i in range(2, 40):
            k = f"w:{bssids[i]}"
            for j in range(12):
                slope_dir = 1 if i % 3 == 0 else (-1 if i % 3 == 1 else 0)
                hist_rows.append((k, fixed_now - 3500 + j * 250 - i, -70.0 + slope_dir * j * 1.5))

        # bssids[40..59]: max_ts 2h ago (top 60, empty in 40m window)
        for i in range(40, 60):
            k = f"w:{bssids[i]}"
            for j in range(6):
                hist_rows.append((k, fixed_now - 7200 - i * 10 - j * 120, -68.0))

        # bssids[60..69]: old (> 2 days ago)
        for i in range(60, 70):
            k = f"w:{bssids[i]}"
            for j in range(6):
                hist_rows.append((k, fixed_now - 3 * 86400 - i * 10 - j * 120, -75.0))

        # bssids[70..72]: true arrivals (< 900s)
        for i in range(70, 73):
            k = f"w:{bssids[i]}"
            for j in range(8):
                hist_rows.append((k, fixed_now - 500 + j * 50 - i, -58.0))

        # bssids[73]: returning device (3 days ago + last 5 min)
        k_ret = f"w:{bssids[73]}"
        hist_rows.append((k_ret, fixed_now - 3 * 86400, -80.0))
        for j in range(8):
            hist_rows.append((k_ret, fixed_now - 300 + j * 30, -59.0))

        random.shuffle(hist_rows)
        c.executemany("INSERT INTO rssi_hist VALUES(?,?,?)", hist_rows)

        # Notes & watch
        c.executemany("INSERT INTO notes VALUES(?,?)", [(f"w:{bssids[i]}", f"label_{i}") for i in range(30)])
        c.executemany("INSERT INTO watch VALUES(?,?)", [(f"w:{bssids[i]}", fixed_now - i * 60) for i in range(5)])

        # NEW_BSSID events including probe-only MACs not in wifi
        probe_macs = [f"11:22:33:44:55:{i:02x}" for i in range(15)]
        ev_rows = []
        for idx, m in enumerate(bssids[:10]):
            for r in range(idx + 1):
                ev_rows.append((fixed_now - r * 100, "wifi", "NEW_BSSID", m))
        for idx, pm in enumerate(probe_macs):
            for r in range(idx + 2):
                ev_rows.append((fixed_now - r * 100, "wifi", "NEW_BSSID", pm))
        ev_rows.append((fixed_now - 50, "wifi", "OTHER_EVT", "ignored"))
        c.executemany("INSERT INTO events VALUES(?,?,?,?)", ev_rows)
        c.commit()

        # Baseline reference computations
        t0_40 = fixed_now - 40 * 60
        base_hist_keys = [
            r[0]
            for r in c.execute(
                "SELECT key FROM (SELECT key,MAX(ts) m FROM rssi_hist GROUP BY key ORDER BY m DESC LIMIT 60)"
            )
        ]
        base_hists = {
            k: [
                [round(ts), v]
                for ts, v in c.execute("SELECT ts,v FROM rssi_hist WHERE key=? AND ts>=? ORDER BY ts", (k, t0_40))
            ]
            for k in base_hist_keys
        }

        def _baseline_contact(key):
            out = {"key": key, "hist": [], "facts": None, "note": "", "watch": False}
            if key.startswith("w:"):
                r = c.execute(
                    "SELECT bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last FROM wifi WHERE bssid=?",
                    (key[2:],),
                ).fetchone()
                if r:
                    out["facts"] = dict(
                        zip(("bssid", "ssid", "chan", "mhz", "rssi", "cipher", "vendor", "first", "last"), r)
                    )
            for ts, v in c.execute("SELECT ts,v FROM rssi_hist WHERE key=? ORDER BY ts DESC LIMIT 720", (key,)):
                out["hist"].append([round(ts), v])
            n = c.execute("SELECT txt FROM notes WHERE key=?", (key,)).fetchone()
            if n:
                out["note"] = n[0]
            if c.execute("SELECT ts FROM watch WHERE key=?", (key,)).fetchone():
                out["watch"] = True
            days = {
                time.strftime("%Y%m%d", time.localtime(ts))
                for ts, _ in c.execute(
                    "SELECT ts,v FROM rssi_hist WHERE key=? AND ts>?", (key, fixed_now - 7 * 86400)
                )
            }
            out["active_days_7d"] = len(days)
            return out

        def _baseline_atlas(n=24):
            out = []
            rows = c.execute(
                "select bssid,ssid,chan,mhz,rssi,first,last from wifi order by last desc limit ?", (n,)
            ).fetchall()
            labels = dict(c.execute("select key,txt from notes"))
            hist = dict(c.execute("select key,count(*) from rssi_hist group by key"))
            sight = {}
            for (mac,) in c.execute("select data from events where kind='NEW_BSSID'"):
                sight[mac] = sight.get(mac, 0) + 1
            for r in rows:
                b = r[0]
                out.append(
                    {
                        "bssid": b,
                        "oui": b[:8].upper(),
                        "ssid": r[1],
                        "chan": r[2],
                        "mhz": r[3],
                        "rssi": r[4],
                        "first": r[5],
                        "last": r[6],
                        "dwell_s": int(r[6] - r[5]),
                        "hist_n": hist.get("w:" + b, 0),
                        "sight_n": sight.get(b, 0),
                        "label": labels.get("w:" + b, ""),
                    }
                )
            wset = set(r[0] for r in rows)
            for mac, cnt in sorted(sight.items(), key=lambda kv: -kv[1])[:12]:
                if mac in wset:
                    continue
                out.append(
                    {
                        "bssid": mac,
                        "oui": mac[:8].upper(),
                        "ssid": "",
                        "chan": None,
                        "mhz": None,
                        "rssi": None,
                        "first": None,
                        "last": None,
                        "dwell_s": 0,
                        "hist_n": 0,
                        "sight_n": cnt,
                        "label": "",
                        "probe_only": 1,
                    }
                )
            return out

        base_c0 = _baseline_contact(f"w:{bssids[0]}")
        base_c1 = _baseline_contact(f"w:{bssids[1]}")
        base_atlas = _baseline_atlas(24)
        c.close()

        with mock.patch.object(deck_server, "RFDB", self.db_path), mock.patch.object(
            deck_server.time, "time", return_value=fixed_now
        ):
            # 1. hists_api parity + query count <= 1
            executed_sql = []
            orig_s2_db = deck_server.s2_db

            def _tracing_s2_db():
                conn = orig_s2_db()
                conn.set_trace_callback(executed_sql.append)
                return conn

            with mock.patch.object(deck_server, "s2_db", side_effect=_tracing_s2_db):
                code, got_hists = _invoke_handler_method("hists_api", "/api/hists?mins=40")
            self.assertEqual(code, 200)
            self.assertEqual(len(executed_sql), 1, f"Expected 1 SQL query in hists_api, got {len(executed_sql)}")
            self.assertEqual(list(got_hists.keys()), list(base_hists.keys()))
            self.assertEqual(got_hists, base_hists)

            # 2. contact_api parity for >720 samples in 7d (must execute 1 rssi_hist query)
            executed_sql.clear()
            with mock.patch.object(deck_server, "s2_db", side_effect=_tracing_s2_db):
                code, got_c0 = _invoke_handler_method("contact_api", f"/api/contact?key=w:{bssids[0]}")
            self.assertEqual(code, 200)
            rssi_queries = [q for q in executed_sql if "rssi_hist" in q]
            self.assertEqual(len(rssi_queries), 1, f"Expected 1 rssi_hist query, got {len(rssi_queries)}")
            self.assertEqual(got_c0, base_c0)

            # 3. contact_api parity for <720 samples in 7d + older historical rows
            code, got_c1 = _invoke_handler_method("contact_api", f"/api/contact?key=w:{bssids[1]}")
            self.assertEqual(code, 200)
            self.assertEqual(got_c1, base_c1)
            self.assertEqual(len(got_c1["hist"]), 60)

            # 4. insights_bundle parity (including arrivals vs returning device)
            got_ins = deck_server.insights_bundle()
            expected_arrivals = sorted(f"w:{bssids[i]}" for i in range(70, 73))
            self.assertEqual(got_ins["arrivals"], expected_arrivals)
            self.assertNotIn(k_ret, got_ins["arrivals"])
            self.assertIn(k_ret, got_ins["contacts"])

            # 5. atlas parity
            got_atlas = deck_server.atlas(24)
            self.assertEqual(got_atlas, base_atlas)

    def test_concurrent_wal_readers_and_writers_no_lock_errors(self):
        c = rf_collector.db_init(self.db_path)
        c.close()
        lte_decode.db_init(self.db_path)

        errors = []
        stop_ev = threading.Event()

        def writer_collector():
            try:
                conn = rf_collector.db_init(self.db_path)
                for i in range(40):
                    now = time.time()
                    b = f"aa:00:00:00:00:{i:02x}"
                    conn.execute(
                        "INSERT OR REPLACE INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                        (b, f"S{i}", 6, 2437, -60, "WPA2", "V", now, now),
                    )
                    conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:" + b, now, -60.0))
                    conn.execute("INSERT INTO events VALUES(?,?,?,?)", (now, "wifi", "NEW_BSSID", b))
                    conn.commit()
                conn.close()
            except Exception as e:
                errors.append(("collector", e))

        def writer_lte():
            try:
                lte_decode.db_init(self.db_path)
                for i in range(30):
                    now = time.time()
                    conn = sqlite3.connect(self.db_path, timeout=15)
                    conn.execute("INSERT INTO phy VALUES(?,?)", (now, -80))
                    conn.execute("INSERT INTO cells VALUES(?,?,?)", (now, "ABSENT", "[]"))
                    conn.execute("INSERT INTO mib VALUES(?,?)", (now, '{"dl_bw":50}'))
                    conn.execute("INSERT INTO sib1 VALUES(?,?,?,?)", (now, 101, 2100, '{"cell_id":1}'))
                    conn.commit()
                    conn.close()
            except Exception as e:
                errors.append(("lte", e))

        def reader_dashboard():
            with mock.patch.object(deck_server, "RFDB", self.db_path), mock.patch.object(
                modem_log, "RFDB", self.db_path
            ):
                try:
                    while not stop_ev.is_set():
                        deck_server.atlas()
                        deck_server.hist_bundle()
                        deck_server.insights_bundle()
                        deck_server.field_bundle()
                        modem_log.db_latest()
                except Exception as e:
                    errors.append(("reader", e))

        t_col = threading.Thread(target=writer_collector)
        t_lte = threading.Thread(target=writer_lte)
        t_rd = threading.Thread(target=reader_dashboard)
        t_rd.start()
        t_col.start()
        t_lte.start()
        t_col.join()
        t_lte.join()
        stop_ev.set()
        t_rd.join()
        self.assertEqual(errors, [], f"Concurrent WAL errors: {errors}")

    def test_7day_fixture_8bundle_median_latency_under_50ms(self):
        c = rf_collector.db_init(self.db_path)
        lte_decode.db_init(self.db_path)

        now = time.time()
        t_start = now - 7 * 86400

        # Realistic 7-day tablet fixture (~100k rssi_hist rows across 80 keys:
        # 12 stationary keys active over all 7d including last 24h, 68 transient keys earlier in the week)
        bssids = [f"aa:bb:cc:dd:{i // 256:02x}:{i % 256:02x}" for i in range(80)]
        c.executemany(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            [
                (
                    b,
                    f"SSID_{i}",
                    1 + (i % 11),
                    2412 + 5 * (i % 11),
                    -55 - (i % 30),
                    "WPA2",
                    "Vendor",
                    t_start + i * 60,
                    now - i * 10 if i < 12 else now - 86400 - i * 300,
                )
                for i, b in enumerate(bssids)
            ],
        )
        hist_rows = []
        for i, b in enumerate(bssids):
            k = "w:" + b
            if i < 12:
                # 12 stationary keys: ~1400 pts over 7d (~200/day, ~2400 total in last 24h)
                n_pts = 1400
                step = (7 * 86400) / n_pts
                for j in range(n_pts):
                    hist_rows.append((k, t_start + j * step, -60.0 - (j % 25)))
            else:
                # 68 transient/historical keys earlier in the 7-day window (~1250 pts each -> ~85k rows)
                n_pts = 1250
                step = (6 * 86400) / n_pts
                for j in range(n_pts):
                    hist_rows.append((k, t_start + j * step, -65.0 - (j % 25)))
        c.executemany("INSERT INTO rssi_hist VALUES(?,?,?)", hist_rows)

        kinds = ["NEW_BSSID", "new_bss", "NEW_CELL", "CELL_RECONFIG", "WATCHLIST_SEEN"]
        c.executemany(
            "INSERT INTO events VALUES(?,?,?,?)",
            [(t_start + i * 60, "wifi", kinds[i % len(kinds)], bssids[i % len(bssids)]) for i in range(10000)],
        )
        cell_payload = json.dumps([{"pci": 101, "earfcn": 2100, "mib": {"dl_bw": 50}}])
        c.executemany(
            "INSERT INTO cells VALUES(?,?,?)",
            [(t_start + i * 120, "ABSENT", cell_payload) for i in range(5000)],
        )
        c.executemany(
            "INSERT INTO phy VALUES(?,?)",
            [(t_start + i * 30, -80 - (i % 20)) for i in range(20000)],
        )
        c.executemany(
            "INSERT INTO sib1 VALUES(?,?,?,?)",
            [(t_start + i * 300, 101 + (i % 4), 2100, '{"cell_id":123,"tac":5}') for i in range(2000)],
        )
        c.executemany(
            "INSERT INTO mib VALUES(?,?)",
            [(t_start + i * 120, '{"dl_bw":50,"phich":1}') for i in range(5000)],
        )
        c.executemany(
            "INSERT INTO ring_manifest VALUES(?,?,?,?)",
            [(f"ring_{i:04d}.dlf", 1048576, f"sha{i:032d}", t_start + i * 3000) for i in range(200)],
        )
        c.executemany("INSERT INTO notes VALUES(?,?)", [(f"w:{bssids[i]}", f"n{i}") for i in range(15)])
        c.executemany("INSERT INTO watch VALUES(?,?)", [(f"w:{bssids[i]}", now - i * 100) for i in range(8)])
        c.commit()
        c.close()

        with mock.patch.object(deck_server, "RFDB", self.db_path):
            def run_8_bundles():
                t0 = time.perf_counter()
                _invoke_handler_method("hists_api", "/api/hists?mins=40")
                _invoke_handler_method("contact_api", f"/api/contact?key=w:{bssids[0]}")
                deck_server.insights_bundle()
                deck_server.atlas()
                deck_server.field_bundle()
                deck_server.hist_bundle()
                deck_server.s2_bundle()
                deck_server.heat()
                return (time.perf_counter() - t0) * 1000.0

            # Warmup + 7 measured iterations
            run_8_bundles()
            samples = [run_8_bundles() for _ in range(7)]
            med_ms = statistics.median(samples)
            self.assertLessEqual(med_ms, 50.0, f"Median 8-bundle latency {med_ms:.2f} ms exceeded 50 ms target")


if __name__ == "__main__":
    unittest.main()
