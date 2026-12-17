#!/usr/bin/env python3
"""Tests for composite SQLite indexes, batched dashboard queries, EXPLAIN QUERY PLAN, and connection hygiene."""

import json
import os
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rf_collector  # noqa: E402

EXPECTED_RF_INDEXES = {
    "idx_rssi_hist_key_ts_v",
    "idx_rssi_hist_ts_key_v",
    "idx_events_kind_data",
    "idx_events_ts",
    "idx_wifi_last",
    "idx_cells_ts",
    "idx_gnss_ts",
    "idx_watch_key",
    "idx_notes_key",
}

EXPECTED_LTE_INDEXES = {
    "idx_sib1_ts",
    "idx_ring_manifest_ts",
    "idx_phy_ts",
    "idx_mib_ts",
    "idx_paging_ts",
}


def _extract_lte_ddl_statements():
    """Extract CREATE TABLE / CREATE INDEX SQL statements from deck/lte_decode.py."""
    lte_path = os.path.join(DECK_DIR, "lte_decode.py")
    with open(lte_path, "r", encoding="utf-8") as fh:
        src = fh.read()
    # Join adjacent string literals inside c.execute(...) / c2.execute(...)
    stmts = []
    for m in re.finditer(r'c2?\.execute\(\s*((?:"[^"]*"\s*)+)\)', src):
        raw = m.group(1)
        sql = "".join(re.findall(r'"([^"]*)"', raw))
        if sql.startswith(("CREATE TABLE", "CREATE INDEX")):
            stmts.append(sql)
    return stmts


def _apply_lte_ddl(db_path):
    conn = sqlite3.connect(db_path)
    try:
        for sql in _extract_lte_ddl_statements():
            conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _seed_7day_db(db_path, now, seed=42, hist_rows=12000, create_indexes=False):
    """Create a realistic 7-day rf.db fixture."""
    rng = random.Random(seed)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript("""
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
    """)

    # 120 Wi-Fi BSSIDs (some recent, some stale)
    bssids = [f"aa:bb:cc:dd:{i // 256:02x}:{i % 256:02x}" for i in range(120)]
    chans = [1, 6, 11, 36, 44, 149]
    wifi_rows = []
    for i, b in enumerate(bssids):
        ch = chans[i % len(chans)]
        mhz = 2412 + (ch - 1) * 5 if ch <= 14 else 5000 + ch * 5
        first = now - rng.uniform(3600, 7 * 86400)
        last = now - (rng.uniform(0, 1800) if i < 50 else rng.uniform(7200, 5 * 86400))
        if first > last:
            first = last - 600
        ssid = "" if i % 15 == 0 else f"NET_{i:03d}"
        wifi_rows.append((b, ssid, ch, mhz, rng.randint(-90, -35), "WPA2", "Vendor", first, last))
    conn.executemany("INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)", wifi_rows)

    # Notes & watch
    conn.executemany(
        "INSERT INTO notes VALUES(?,?)",
        [(f"w:{bssids[i]}", f"note-{i}") for i in range(0, 60, 2)],
    )
    conn.executemany(
        "INSERT INTO watch VALUES(?,?)",
        [(f"w:{bssids[i]}", now - i * 100) for i in range(10)],
    )

    # rssi_hist: mix of 7-day history, recent 40-min history, fresh arrivals (<900s), and stale keys
    hist_batch = []
    # 5 fresh arrivals (only seen in last 600s, >= 5 samples each)
    for i in range(5):
        key = f"w:{bssids[i]}"
        for j in range(10):
            ts = now - 500 + j * 40 + rng.uniform(0, 5)
            hist_batch.append((key, ts, float(-80 + j * 2)))
    # 5 stale keys (last seen 3 hours ago, so in top-60 if few recent keys or outside 40-min window)
    for i in range(50, 55):
        key = f"w:{bssids[i]}"
        for j in range(6):
            hist_batch.append((key, now - 10800 + j * 60, float(-70 - j)))
    # Remaining rows spread across 7 days
    remaining = max(0, hist_rows - len(hist_batch))
    for _ in range(remaining):
        idx = rng.randint(5, len(bssids) - 1)
        if idx in range(50, 55):
            continue
        key = f"w:{bssids[idx]}"
        # 25% in last 24h, 75% across 7 days
        if rng.random() < 0.25:
            ts = now - rng.uniform(0, 86400)
        else:
            ts = now - rng.uniform(86400, 7 * 86400)
        hist_batch.append((key, ts, float(rng.randint(-92, -35))))
    conn.executemany("INSERT INTO rssi_hist VALUES(?,?,?)", hist_batch)

    # Events: NEW_BSSID (both known and probe-only MACs) + other kinds
    probe_macs = [f"de:ad:be:ef:00:{i:02x}" for i in range(25)]
    ev_batch = []
    # Give probe MACs distinct counts to make top-12 ordering deterministic
    for i, pm in enumerate(probe_macs):
        for _ in range(i + 2):
            ev_batch.append((now - rng.uniform(0, 7 * 86400), "wd", "NEW_BSSID", pm))
    for i in range(40):
        for _ in range((i % 5) + 1):
            ev_batch.append((now - rng.uniform(0, 7 * 86400), "wd", "NEW_BSSID", bssids[i]))
    for _ in range(500):
        ev_batch.append((now - rng.uniform(0, 7 * 86400), "wd", "EVIL_TWIN", "info"))
    conn.executemany("INSERT INTO events VALUES(?,?,?,?)", ev_batch)

    # Cells, GNSS, SIB1, ring_manifest, phy, mib, paging
    conn.executemany(
        "INSERT INTO cells VALUES(?,?,?)",
        [(now - i * 300, "NO_SIM", json.dumps([{"pci": 101 + (i % 4), "earfcn": 2100}])) for i in range(200)],
    )
    conn.executemany(
        "INSERT INTO gnss VALUES(?,?,?,?,?,?)",
        [(now - i * 600, 37.77, -122.42, 10.0, 8, 35.0) for i in range(100)],
    )
    conn.executemany(
        "INSERT INTO sib1 VALUES(?,?,?,?)",
        [
            (now - i * 120, 101 + (i % 4), 2100, json.dumps({"cell_id": 1000 + i, "tac": 500 + (i % 4), "mcc": "310", "mnc": "410"}))
            for i in range(120)
        ],
    )
    conn.executemany(
        "INSERT INTO ring_manifest VALUES(?,?,?,?)",
        [(f"ring_{i:03d}.dlf", 4096 + i, f"sha{i:03d}", now - i * 60) for i in range(50)],
    )
    conn.executemany(
        "INSERT INTO phy VALUES(?,?)",
        [(now - i * 60, -85 + (i % 10)) for i in range(200)],
    )
    conn.executemany(
        "INSERT INTO mib VALUES(?,?)",
        [(now - i * 120, json.dumps({"dl_bw": 50})) for i in range(50)],
    )
    conn.executemany(
        "INSERT INTO paging VALUES(?,?,?)",
        [(now - i * 120, 2, 4) for i in range(50)],
    )
    conn.commit()
    conn.close()

    if create_indexes:
        orig_db = rf_collector.DB
        try:
            rf_collector.DB = db_path
            c = rf_collector.db_init()
            c.close()
        finally:
            rf_collector.DB = orig_db
        _apply_lte_ddl(db_path)


def _call_hists_api(path="/api/hists?mins=40"):
    """Invoke H.hists_api directly without starting an HTTP server."""
    captured = {}

    class DummyHandler:
        def __init__(self, p):
            self.path = p

        def _send(self, code, body, ctype="application/json"):
            captured["code"] = code
            captured["body"] = body

    h = DummyHandler(path)
    deck_server.H.hists_api(h)
    return captured["code"], json.loads(captured["body"])


def _baseline_hists_api(db_path, now, mins=40):
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        t0 = now - mins * 60
        keys = [
            r[0]
            for r in c.execute(
                "SELECT key FROM (SELECT key,MAX(ts) m FROM rssi_hist GROUP BY key ORDER BY m DESC LIMIT 60)"
            )
        ]
        out = {}
        for k in keys:
            out[k] = [
                [round(ts), v]
                for ts, v in c.execute(
                    "SELECT ts,v FROM rssi_hist WHERE key=? AND ts>=? ORDER BY ts", (k, t0)
                )
            ]
        return out
    finally:
        c.close()


def _baseline_atlas(db_path, n=24):
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        out = []
        rows = c.execute(
            "select bssid,ssid,chan,mhz,rssi,first,last from wifi order by last desc limit ?", (n,)
        ).fetchall()
        labels = dict((k, t) for k, t in c.execute("select key,txt from notes"))
        hist = dict((k, cnt) for k, cnt in c.execute("select key,count(*) from rssi_hist group by key"))
        sight = {}
        for (mac,) in c.execute("select data from events where kind='NEW_BSSID'"):
            sight[mac] = sight.get(mac, 0) + 1
        for r in rows:
            b = r[0]
            out.append({
                "bssid": b, "oui": b[:8].upper(), "ssid": r[1], "chan": r[2],
                "mhz": r[3], "rssi": r[4], "first": r[5], "last": r[6],
                "dwell_s": int(r[6] - r[5]), "hist_n": hist.get("w:" + b, 0),
                "sight_n": sight.get(b, 0), "label": labels.get("w:" + b, ""),
            })
        wset = set(r[0] for r in rows)
        for mac, cnt in sorted(sight.items(), key=lambda kv: -kv[1])[:12]:
            if mac in wset:
                continue
            out.append({
                "bssid": mac, "oui": mac[:8].upper(), "ssid": "", "chan": None,
                "mhz": None, "rssi": None, "first": None, "last": None,
                "dwell_s": 0, "hist_n": 0, "sight_n": cnt, "label": "",
                "probe_only": 1,
            })
        return out
    finally:
        c.close()


def _baseline_insights(db_path, now):
    c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        t24 = now - 86400
        per = {}
        for key, ts, v in c.execute("SELECT key,ts,v FROM rssi_hist WHERE ts>=?", (t24,)):
            per.setdefault(key, []).append((ts, v))
        names = {}
        for b, nm, m in c.execute("SELECT bssid,ssid,mhz FROM wifi"):
            names["w:" + b] = nm or "<hidden>"
        out = {"now": now, "contacts": {}}
        for key, pts in per.items():
            n = len(pts)
            if n < 5:
                continue
            pts.sort()
            last = pts[-1][0]
            sx = sy = sxx = sxy = 0.0
            m60 = 0
            for ts, v in pts:
                if ts >= now - 3600:
                    x = (ts - now) / 3600.0
                    sx += x; sy += v; sxx += x * x; sxy += x * v; m60 += 1
            slope = 0.0
            if m60 >= 5 and (m60 * sxx - sx * sx) != 0:
                slope = (m60 * sxy - sx * sy) / (m60 * sxx - sx * sx)
            ci = max(range(n), key=lambda i: pts[i][1])
            out["contacts"][key] = {
                "n": n, "last_ago": int(now - last),
                "slope": round(slope, 2),
                "dwell_h": len(set(int(t // 3600) for t, _ in pts)),
                "close": pts[ci][1], "close_ago": int(now - pts[ci][0]),
                "label": names.get(key, key[:16]),
            }
        arr = []
        for key, mn in c.execute("SELECT key,MIN(ts) FROM rssi_hist GROUP BY key"):
            if mn and now - mn < 900 and key in out["contacts"]:
                arr.append(key)
        out["arrivals"] = arr[:50]
        out["approaching"] = sorted(
            [k for k, d in out["contacts"].items() if d["slope"] >= 0.4],
            key=lambda k: -out["contacts"][k]["slope"])[:50]
        out["receding"] = sorted(
            [k for k, d in out["contacts"].items() if d["slope"] <= -0.4],
            key=lambda k: out["contacts"][k]["slope"])[:50]
        return out
    finally:
        c.close()


class TestSQLiteIndexesAndQueries(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_idx_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.fixed_now = 1760000000.0
        self._orig_rfdb = deck_server.RFDB
        self._orig_collector_db = rf_collector.DB
        self._orig_sent = deck_server.SENT
        self._orig_ring = deck_server.RING_DIR
        self._orig_usb_ring = deck_server.USB_RING
        deck_server.RFDB = self.db_path
        rf_collector.DB = self.db_path
        deck_server.SENT = os.path.join(self.tmpdir, "sent")
        deck_server.RING_DIR = os.path.join(self.tmpdir, "ring")
        deck_server.USB_RING = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(deck_server.SENT, exist_ok=True)
        os.makedirs(deck_server.RING_DIR, exist_ok=True)
        os.makedirs(deck_server.USB_RING, exist_ok=True)

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb
        rf_collector.DB = self._orig_collector_db
        deck_server.SENT = self._orig_sent
        deck_server.RING_DIR = self._orig_ring
        deck_server.USB_RING = self._orig_usb_ring
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_index_creation_idempotent_new_and_prepopulated(self):
        # 1. Fresh database
        c = rf_collector.db_init()
        c.close()
        _apply_lte_ddl(self.db_path)

        # Call a second time to confirm idempotency
        c = rf_collector.db_init()
        c.close()
        _apply_lte_ddl(self.db_path)

        conn = sqlite3.connect(self.db_path)
        try:
            indexes = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
            }
        finally:
            conn.close()

        expected = EXPECTED_RF_INDEXES | EXPECTED_LTE_INDEXES
        self.assertTrue(expected.issubset(indexes), f"Missing indexes: {expected - indexes}")

        # 2. Pre-populated unindexed database preserves all rows
        pre_db = os.path.join(self.tmpdir, "prepopulated.db")
        _seed_7day_db(pre_db, self.fixed_now, hist_rows=1000, create_indexes=False)
        conn = sqlite3.connect(pre_db)
        before_counts = {
            t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("wifi", "rssi_hist", "events", "cells", "gnss", "sib1", "ring_manifest", "phy", "mib", "paging")
        }
        conn.close()

        rf_collector.DB = pre_db
        c = rf_collector.db_init()
        c.close()
        _apply_lte_ddl(pre_db)

        conn = sqlite3.connect(pre_db)
        try:
            after_counts = {
                t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in before_counts
            }
            pre_indexes = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
            }
        finally:
            conn.close()

        self.assertEqual(before_counts, after_counts)
        self.assertTrue(expected.issubset(pre_indexes), f"Missing indexes: {expected - pre_indexes}")

    def test_functional_equivalence_all_five_endpoints(self):
        # Seed unindexed baseline DB and indexed copy with identical rows
        base_db = os.path.join(self.tmpdir, "base.db")
        opt_db = os.path.join(self.tmpdir, "opt.db")
        _seed_7day_db(base_db, self.fixed_now, seed=42, hist_rows=8000, create_indexes=False)
        shutil.copy2(base_db, opt_db)
        rf_collector.DB = opt_db
        c = rf_collector.db_init()
        c.close()
        _apply_lte_ddl(opt_db)

        # Write a deck_state.json with lte_cells so s2_bundle exercises SIB1 merging
        state_path = os.path.join(deck_server.SENT, "deck_state.json")
        with open(state_path, "w", encoding="utf-8") as fh:
            json.dump({"lte_cells": [{"pci": 101, "earfcn": 2100}, {"pci": 102, "earfcn": 2100}]}, fh)

        with mock.patch.object(time, "time", return_value=self.fixed_now):
            # 1. hists_api
            deck_server.RFDB = opt_db
            code, opt_hists = _call_hists_api("/api/hists?mins=40")
            self.assertEqual(code, 200)
            base_hists = _baseline_hists_api(base_db, self.fixed_now, mins=40)
            self.assertEqual(opt_hists, base_hists)
            self.assertEqual(list(opt_hists.keys()), list(base_hists.keys()))

            # 2. atlas
            opt_atlas = deck_server.atlas(24)
            base_atlas = _baseline_atlas(base_db, 24)
            self.assertEqual(opt_atlas, base_atlas)

            # 3. insights_bundle
            opt_insights = deck_server.insights_bundle()
            base_insights = _baseline_insights(base_db, self.fixed_now)
            self.assertEqual(opt_insights, base_insights)

            # 4. heat (indexed vs unindexed)
            deck_server.RFDB = base_db
            base_heat = deck_server.heat(hours=6, bucket=300)
            deck_server.RFDB = opt_db
            opt_heat = deck_server.heat(hours=6, bucket=300)
            self.assertEqual(opt_heat, base_heat)

            # 5. s2_bundle (indexed vs unindexed)
            deck_server.RFDB = base_db
            base_s2 = deck_server.s2_bundle()
            deck_server.RFDB = opt_db
            opt_s2 = deck_server.s2_bundle()
            self.assertEqual(opt_s2, base_s2)
            self.assertGreater(len(opt_s2["wifi"]), 0)
            self.assertEqual(opt_s2["cells_n"], 200)
            self.assertEqual(opt_s2["gnss_n"], 100)
            # Confirm SIB1 fields merged onto lte_cells
            self.assertIsNotNone(opt_s2["state"]["lte_cells"][0].get("cell_id"))

    def test_explain_query_plan_uses_indexes(self):
        _seed_7day_db(self.db_path, self.fixed_now, seed=42, hist_rows=2000, create_indexes=True)
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        try:
            def plan_lines(sql, params=()):
                return [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]

            # hists_api key selection & batched fetch
            p_hists_keys = plan_lines(
                "SELECT key FROM (SELECT key,MAX(ts) m FROM rssi_hist GROUP BY key ORDER BY m DESC LIMIT 60)"
            )
            self.assertTrue(any("COVERING INDEX idx_rssi_hist_key_ts_v" in l for l in p_hists_keys), p_hists_keys)

            p_hists_batch = plan_lines(
                "SELECT key,ts,v FROM rssi_hist WHERE key IN (?,?,?) AND ts>=? ORDER BY key,ts",
                ("w:aa:bb:cc:dd:00:00", "w:aa:bb:cc:dd:00:01", "w:aa:bb:cc:dd:00:02", self.fixed_now - 2400),
            )
            self.assertTrue(any("SEARCH rssi_hist USING COVERING INDEX idx_rssi_hist_key_ts_v" in l for l in p_hists_batch), p_hists_batch)
            self.assertFalse(any("TEMP B-TREE" in l for l in p_hists_batch), p_hists_batch)

            # heat
            p_heat = plan_lines(
                "SELECT r.ts, w.chan, r.key FROM rssi_hist r JOIN wifi w ON w.bssid = substr(r.key,3) WHERE r.ts > ?",
                (self.fixed_now - 6 * 3600,),
            )
            self.assertTrue(any("SEARCH r USING COVERING INDEX idx_rssi_hist_ts_key_v" in l for l in p_heat), p_heat)
            self.assertFalse(any("TEMP B-TREE" in l for l in p_heat), p_heat)

            # atlas
            p_atlas_wifi = plan_lines(
                "SELECT bssid,ssid,chan,mhz,rssi,first,last FROM wifi ORDER BY last DESC LIMIT ?", (24,)
            )
            self.assertTrue(any("USING INDEX idx_wifi_last" in l for l in p_atlas_wifi), p_atlas_wifi)
            self.assertFalse(any("TEMP B-TREE" in l for l in p_atlas_wifi), p_atlas_wifi)

            p_atlas_notes = plan_lines(
                "SELECT key,txt FROM notes WHERE key IN (?,?)", ("w:aa:bb:cc:dd:00:00", "w:aa:bb:cc:dd:00:01")
            )
            self.assertTrue(any("SEARCH notes USING INDEX idx_notes_key" in l for l in p_atlas_notes), p_atlas_notes)

            p_atlas_hist = plan_lines(
                "SELECT key,count(*) FROM rssi_hist WHERE key IN (?,?) GROUP BY key",
                ("w:aa:bb:cc:dd:00:00", "w:aa:bb:cc:dd:00:01"),
            )
            self.assertTrue(any("SEARCH rssi_hist USING COVERING INDEX idx_rssi_hist_key_ts_v" in l for l in p_atlas_hist), p_atlas_hist)
            self.assertFalse(any("TEMP B-TREE" in l for l in p_atlas_hist), p_atlas_hist)

            p_atlas_ev = plan_lines(
                "SELECT data,count(*) FROM events WHERE kind='NEW_BSSID' GROUP BY data"
            )
            self.assertTrue(any("SEARCH events USING COVERING INDEX idx_events_kind_data" in l for l in p_atlas_ev), p_atlas_ev)
            self.assertFalse(any("TEMP B-TREE" in l for l in p_atlas_ev), p_atlas_ev)

            # insights_bundle
            p_ins_hist = plan_lines(
                "SELECT key,ts,v FROM rssi_hist WHERE ts>=?", (self.fixed_now - 86400,)
            )
            self.assertTrue(any("SEARCH rssi_hist USING COVERING INDEX idx_rssi_hist_ts_key_v" in l for l in p_ins_hist), p_ins_hist)

            p_ins_arr = plan_lines(
                "SELECT key,MIN(ts) FROM rssi_hist WHERE key IN (?,?) GROUP BY key",
                ("w:aa:bb:cc:dd:00:00", "w:aa:bb:cc:dd:00:01"),
            )
            self.assertTrue(any("SEARCH rssi_hist USING COVERING INDEX idx_rssi_hist_key_ts_v" in l for l in p_ins_arr), p_ins_arr)
            self.assertFalse(any("TEMP B-TREE" in l for l in p_ins_arr), p_ins_arr)

            # s2_bundle
            p_s2_sib1 = plan_lines(
                "SELECT pci, data FROM (SELECT pci,data FROM sib1 ORDER BY ts DESC LIMIT 40)"
            )
            self.assertTrue(any("USING INDEX idx_sib1_ts" in l for l in p_s2_sib1), p_s2_sib1)
            self.assertFalse(any("TEMP B-TREE" in l for l in p_s2_sib1), p_s2_sib1)

            # Ensure no full table scans on rssi_hist, events, or sib1
            for plan in (p_hists_keys, p_hists_batch, p_heat, p_atlas_hist, p_atlas_ev, p_ins_hist, p_ins_arr, p_s2_sib1):
                for line in plan:
                    self.assertNotIn("SCAN rssi_hist\n", line + "\n")
                    self.assertNotEqual(line.strip(), "SCAN rssi_hist")
                    self.assertNotEqual(line.strip(), "SCAN events")
                    self.assertNotEqual(line.strip(), "SCAN sib1")
        finally:
            conn.close()

    def test_hists_api_executes_at_most_two_sql_statements(self):
        _seed_7day_db(self.db_path, self.fixed_now, seed=42, hist_rows=2000, create_indexes=True)
        executed_sql = []
        orig_s2_db = deck_server.s2_db

        def traced_s2_db():
            conn = orig_s2_db()
            conn.set_trace_callback(executed_sql.append)
            return conn

        with mock.patch.object(deck_server, "s2_db", side_effect=traced_s2_db):
            with mock.patch.object(time, "time", return_value=self.fixed_now):
                code, data = _call_hists_api("/api/hists?mins=40")

        self.assertEqual(code, 200)
        self.assertEqual(len(data), 60)
        self.assertLessEqual(len(executed_sql), 2, f"Expected <=2 SQL statements, got {len(executed_sql)}: {executed_sql}")

    def test_s2_bundle_reuses_single_ro_connection_and_closes(self):
        _seed_7day_db(self.db_path, self.fixed_now, seed=42, hist_rows=500, create_indexes=True)
        opened = []
        closed = []
        orig_s2_db = deck_server.s2_db

        class TrackingConn:
            def __init__(self, inner):
                self._inner = inner

            def execute(self, *args, **kwargs):
                return self._inner.execute(*args, **kwargs)

            def close(self):
                closed.append(self)
                return self._inner.close()

        def tracked_s2_db():
            conn = TrackingConn(orig_s2_db())
            opened.append(conn)
            return conn

        with mock.patch.object(deck_server, "s2_db", side_effect=tracked_s2_db):
            res = deck_server.s2_bundle()

        self.assertEqual(len(opened), 1, f"Expected 1 connection in s2_bundle, got {len(opened)}")
        self.assertEqual(len(closed), 1, f"Expected connection to be closed in s2_bundle")
        self.assertEqual(res["cells_n"], 200)
        self.assertEqual(res["gnss_n"], 100)

    def test_empty_database_and_missing_sib1_edge_cases(self):
        c = rf_collector.db_init()
        c.close()

        with mock.patch.object(time, "time", return_value=self.fixed_now):
            code, hists = _call_hists_api("/api/hists?mins=40")
            self.assertEqual(code, 200)
            self.assertEqual(hists, {})
            self.assertEqual(deck_server.atlas(), [])
            ins = deck_server.insights_bundle()
            self.assertEqual(ins["contacts"], {})
            self.assertEqual(ins["arrivals"], [])
            # s2_bundle works even when sib1 table has not been created yet
            s2 = deck_server.s2_bundle()
            self.assertEqual(s2["wifi"], [])
            self.assertEqual(s2["cells_n"], 0)
            self.assertEqual(s2["gnss_n"], 0)

    def test_s2_db_remains_read_only(self):
        c = rf_collector.db_init()
        c.close()
        ro = deck_server.s2_db()
        try:
            with self.assertRaises(sqlite3.OperationalError):
                ro.execute("INSERT INTO watch VALUES('k', 1.0)")
        finally:
            ro.close()


if __name__ == "__main__":
    unittest.main()
