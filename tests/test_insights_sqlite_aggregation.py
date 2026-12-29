#!/usr/bin/env python3
"""Parity, multi-node deduplication, legacy fallback, clock-skew, and EXPLAIN QUERY PLAN tests for SQLite insights aggregation."""

import os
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
import rfdb_fleet  # noqa: E402


def _python_baseline_insights_bundle(db_path, now):
    """Reference implementation of the original Python-side insights_bundle()."""
    cur_h = int(now // 3600)
    t24 = (cur_h - 23) * 3600
    conn = sqlite3.connect(db_path)
    try:
        per = {}
        for key, ts, v in conn.execute("SELECT key,ts,v FROM rssi_hist WHERE ts>=?", (t24,)):
            per.setdefault(key, []).append((ts, v))
        names = {}
        try:
            for b, nm, _m in conn.execute("SELECT bssid,ssid,mhz FROM wifi"):
                names["w:" + b] = nm or "<hidden>"
        except Exception:
            pass
        notes = {}
        try:
            for k, t in conn.execute("SELECT key, txt FROM notes ORDER BY rowid ASC"):
                nk = deck_server._norm_contact_key(k)
                txt = (t or "").strip()
                if nk and (nk not in notes or k == nk or not notes[nk]):
                    notes[nk] = txt
        except Exception:
            pass
        out = {"now": now, "contacts": {}}
        arrival_candidates = []
        for key, pts in per.items():
            n = len(pts)
            if n < deck_server.INSIGHTS_MIN_SAMPLES:
                continue
            pts.sort()
            first24 = pts[0][0]
            last = pts[-1][0]
            last_rssi = pts[-1][1]
            sx = sy = sxx = sxy = 0.0
            m60 = 0
            first60 = None
            last60 = None
            hours = [0] * 24
            for ts, v in pts:
                idx = 23 - (cur_h - int(ts // 3600))
                if idx < 0:
                    idx = 0
                elif idx > 23:
                    idx = 23
                hours[idx] += 1
                if ts >= now - 3600:
                    if first60 is None:
                        first60 = ts
                    last60 = ts
                    x = (ts - now) / 3600.0
                    sx += x
                    sy += v
                    sxx += x * x
                    sxy += x * v
                    m60 += 1
            slope = 0.0
            denom = m60 * sxx - sx * sx
            if (
                m60 >= deck_server.INSIGHTS_MIN_SAMPLES
                and first60 is not None
                and (last60 - first60) >= deck_server.INSIGHTS_MIN_SPAN_S
                and denom != 0
            ):
                raw_slope = (m60 * sxy - sx * sy) / denom
                if abs(round(raw_slope, 2)) <= deck_server.INSIGHTS_MAX_SLOPE:
                    slope = raw_slope
            ci = max(range(n), key=lambda i: pts[i][1])
            note = notes.get(key, "")
            out["contacts"][key] = {
                "n": n,
                "last_ago": int(now - last),
                "last_rssi": last_rssi,
                "slope": round(slope, 2),
                "dwell_h": sum(1 for h in hours if h > 0),
                "hours": hours,
                "close": pts[ci][1],
                "close_ago": int(now - pts[ci][0]),
                "note": note,
                "labeled": bool(note),
                "label": note or names.get(key, key[:16]),
            }
            if first24 and now - first24 < 900:
                arrival_candidates.append((key, first24))
        arr = []
        for key, first24 in arrival_candidates:
            has_older = conn.execute(
                "SELECT 1 FROM rssi_hist WHERE key=? AND ts<? LIMIT 1",
                (key, t24),
            ).fetchone()
            cached_mn = (t24 - 1.0) if has_older is not None else first24
            if cached_mn and now - cached_mn < 900:
                arr.append(key)
                if len(arr) >= 50:
                    break
        out["arrivals"] = arr
        out["approaching"] = sorted(
            [k for k, d in out["contacts"].items() if d["slope"] >= 0.4],
            key=lambda k: -out["contacts"][k]["slope"],
        )[:50]
        out["receding"] = sorted(
            [k for k, d in out["contacts"].items() if d["slope"] <= -0.4],
            key=lambda k: out["contacts"][k]["slope"],
        )[:50]
        return out
    finally:
        conn.close()


def _init_fleet_db(db_path, with_keys_table=True):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE notes (key TEXT PRIMARY KEY, txt TEXT);
        CREATE TABLE wifi (
            bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT,
            rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL
        );
        CREATE TABLE rssi_hist (
            key TEXT, ts REAL, v REAL, node_id TEXT NOT NULL DEFAULT 'tb-x704v'
        );
        CREATE INDEX idx_rssi_hist_ts ON rssi_hist(ts);
        CREATE INDEX idx_rssi_hist_key_ts ON rssi_hist(key, ts);
        CREATE INDEX idx_rssi_hist_node_ts ON rssi_hist(node_id, ts);
        """
    )
    if with_keys_table:
        rfdb_fleet.ensure_rssi_hist_keys(conn)
    conn.commit()
    return conn


class TestInsightsSqliteAggregation(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ins_sql_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_rfdb = deck_server.RFDB
        self._orig_s2_db = deck_server.s2_db
        deck_server.RFDB = self.db_path
        with deck_server._FIRST_SEEN_LOCK:
            deck_server._FIRST_SEEN_CACHE.clear()
            deck_server._FIRST_SEEN_DB_ID = None

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb
        deck_server.s2_db = self._orig_s2_db
        with deck_server._FIRST_SEEN_LOCK:
            deck_server._FIRST_SEEN_CACHE.clear()
            deck_server._FIRST_SEEN_DB_ID = None
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_exact_11_field_parity_against_python_baseline(self):
        cur_h = 472500
        fixed_now = cur_h * 3600 + 2100.0
        conn = _init_fleet_db(self.db_path, with_keys_table=True)
        try:
            conn.execute(
                "INSERT INTO wifi VALUES ('aa:bb:cc:dd:ee:01', 'APPROACH_AP', 6, 2437, -55, 'WPA2', 'V', ?, ?)",
                (fixed_now - 86400, fixed_now - 10),
            )
            conn.execute(
                "INSERT INTO wifi VALUES ('aa:bb:cc:dd:ee:02', '', 36, 5180, -68, 'WPA2', 'V', ?, ?)",
                (fixed_now - 86400, fixed_now - 10),
            )
            conn.execute("INSERT INTO notes VALUES ('w:aa:bb:cc:dd:ee:03', 'Tagged Contact')")

            rows = []
            # 1) Approaching contact with peak tie across two hours AND within the same hour
            k1 = "w:aa:bb:cc:dd:ee:01"
            rows.append((k1, (cur_h - 10) * 3600 + 100.0, -42.0, "tb-x704v"))  # earliest peak!
            rows.append((k1, (cur_h - 10) * 3600 + 500.0, -42.0, "tb-x704v"))  # same-hour peak tie
            rows.append((k1, (cur_h - 3) * 3600 + 200.0, -42.0, "tb-x704v"))   # later-hour peak tie
            for i in range(10):
                dt = (9 - i) * 300.0
                rows.append((k1, fixed_now - dt, -76.0 - 7.5 * (dt / 3600.0), "tb-x704v"))

            # 2) Receding contact with exact timestamp tie at MAX(ts) (different v values)
            k2 = "w:aa:bb:cc:dd:ee:02"
            for i in range(8):
                dt = (8 - i) * 360.0
                rows.append((k2, fixed_now - dt, -60.0 + 5.0 * (dt / 3600.0), "tb-x704v"))
            # Add two points at the exact same latest timestamp to verify pts.sort(); pts[-1][1] tie-break
            rows.append((k2, fixed_now - 5.0, -82.0, "tb-x704v"))
            rows.append((k2, fixed_now - 5.0, -79.5, "tb-x704v"))

            # 3) New arrival with note (first seen 200s ago)
            k3 = "w:aa:bb:cc:dd:ee:03"
            for i in range(6):
                rows.append((k3, fixed_now - 200.0 + i * 30.0, -64.0 + i * 0.2, "tb-x704v"))

            # 4) Returning contact (older row before t24 + recent samples)
            k4 = "w:aa:bb:cc:dd:ee:04"
            rows.append((k4, (cur_h - 48) * 3600 + 10.0, -70.0, "tb-x704v"))
            for i in range(5):
                rows.append((k4, fixed_now - 120.0 + i * 20.0, -67.0, "tb-x704v"))

            # 5) Below INSIGHTS_MIN_SAMPLES (excluded)
            k5 = "w:aa:bb:cc:dd:ee:05"
            for i in range(4):
                rows.append((k5, fixed_now - 100.0 + i * 10.0, -71.0, "tb-x704v"))

            # 6) Future clock-skew contact
            k6 = "w:aa:bb:cc:dd:ee:06"
            for off in range(23, -1, -1):
                rows.append((k6, (cur_h - off) * 3600 + 30.0, -65.0, "tb-x704v"))
            rows.append((k6, (cur_h + 3) * 3600 + 90.0, -58.0, "tb-x704v"))

            conn.executemany("INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)", rows)
            conn.commit()
        finally:
            conn.close()

        expected = _python_baseline_insights_bundle(self.db_path, fixed_now)
        with mock.patch.object(deck_server.time, "time", return_value=fixed_now):
            actual = deck_server.insights_bundle()

        self.assertEqual(actual["now"], expected["now"])
        self.assertEqual(set(actual["contacts"].keys()), set(expected["contacts"].keys()))
        self.assertEqual(set(actual["arrivals"]), set(expected["arrivals"]))
        self.assertEqual(actual["approaching"], expected["approaching"])
        self.assertEqual(actual["receding"], expected["receding"])

        expected_fields = {
            "n", "last_ago", "last_rssi", "slope", "dwell_h",
            "hours", "close", "close_ago", "note", "labeled", "label",
        }
        for key, exp_c in expected["contacts"].items():
            act_c = actual["contacts"][key]
            self.assertEqual(set(act_c.keys()), expected_fields)
            self.assertEqual(act_c, exp_c, f"Mismatch for contact {key}")

        # Verify earliest peak tie-break and latest timestamp tie-break explicitly
        self.assertEqual(actual["contacts"][k1]["close"], -42.0)
        self.assertEqual(actual["contacts"][k1]["close_ago"], int(fixed_now - ((cur_h - 10) * 3600 + 100.0)))
        self.assertEqual(actual["contacts"][k2]["last_rssi"], -79.5)
        self.assertEqual(actual["contacts"][k6]["hours"][23], 2)
        self.assertEqual(actual["contacts"][k6]["dwell_h"], 24)

    def test_multi_node_rssi_hist_keys_deduplication(self):
        cur_h = 472600
        fixed_now = cur_h * 3600 + 1800.0
        conn = _init_fleet_db(self.db_path, with_keys_table=True)
        try:
            shared_key = "w:11:22:33:44:55:66"
            rows = []
            # Same key observed by 3 different fleet nodes
            for i in range(6):
                dt = (5 - i) * 400.0
                rows.append((shared_key, fixed_now - dt, -75.0 - 4.0 * (dt / 3600.0), "tb-x704v"))
                rows.append((shared_key, fixed_now - dt - 5.0, -78.0 - 4.0 * (dt / 3600.0), "scout-a"))
                rows.append((shared_key, fixed_now - dt - 10.0, -80.0 - 4.0 * (dt / 3600.0), "scout-b"))
            conn.executemany("INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)", rows)
            conn.commit()
            # Confirm rssi_hist_keys has 3 rows for the same key (one per node_id)
            key_rows = conn.execute(
                "SELECT COUNT(*) FROM rssi_hist_keys WHERE key=?", (shared_key,)
            ).fetchone()[0]
            self.assertEqual(key_rows, 3)
        finally:
            conn.close()

        expected = _python_baseline_insights_bundle(self.db_path, fixed_now)
        with mock.patch.object(deck_server.time, "time", return_value=fixed_now):
            actual = deck_server.insights_bundle()

        self.assertEqual(actual["contacts"][shared_key]["n"], 18)
        self.assertEqual(actual["contacts"][shared_key], expected["contacts"][shared_key])

    def test_legacy_readonly_db_without_rssi_hist_keys_falls_back_gracefully(self):
        cur_h = 472700
        fixed_now = cur_h * 3600 + 1200.0
        conn = _init_fleet_db(self.db_path, with_keys_table=False)
        try:
            key = "w:de:ad:be:ef:00:01"
            rows = [
                (key, fixed_now - (7 - i) * 300.0, -72.0 + i * 0.8, "tb-x704v")
                for i in range(8)
            ]
            conn.executemany("INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)", rows)
            conn.commit()
        finally:
            conn.close()

        expected = _python_baseline_insights_bundle(self.db_path, fixed_now)
        deck_server.s2_db = lambda: sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
        with mock.patch.object(deck_server.time, "time", return_value=fixed_now):
            actual = deck_server.insights_bundle()

        self.assertEqual(actual["contacts"], expected["contacts"])
        self.assertEqual(actual["approaching"], expected["approaching"])
        self.assertEqual(actual["receding"], expected["receding"])

    def test_explain_query_plan_uses_indexes_for_primary_and_legacy(self):
        cur_h = 472800
        fixed_now = cur_h * 3600 + 1500.0
        conn = _init_fleet_db(self.db_path, with_keys_table=True)
        try:
            # Primary query plan
            sql, params = deck_server._insights_agg_query_spec(fixed_now, cur_h, legacy=False)
            primary_plan = "\n".join(
                row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)
            )
            self.assertIn("idx_rssi_hist_keys_last_ts", primary_plan)
            self.assertIn("idx_rssi_hist_key_ts", primary_plan)
            self.assertNotIn("SCAN rssi_hist", primary_plan)

            # Legacy query plan
            leg_sql, leg_params = deck_server._insights_agg_query_spec(fixed_now, cur_h, legacy=True)
            legacy_plan = "\n".join(
                row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + leg_sql, leg_params)
            )
            self.assertIn("idx_rssi_hist_ts", legacy_plan)
            self.assertNotIn("SCAN rssi_hist", legacy_plan)
        finally:
            conn.close()

    def _run_null_and_non_numeric_rssi_case(self, with_keys_table):
        cur_h = 472900
        fixed_now = cur_h * 3600 + 2400.0
        conn = _init_fleet_db(self.db_path, with_keys_table=with_keys_table)
        try:
            rows = []

            # 1) 50 steady -75.0 dBm samples in the last 60 min + 1 recent NULL v row
            k_null = "w:aa:00:00:00:00:01"
            for i in range(50):
                rows.append((k_null, fixed_now - 3000.0 + i * 50.0, -75.0, "tb-x704v"))
            rows.append((k_null, fixed_now - 10.0, None, "tb-x704v"))

            # 2) 50 steady -75.0 dBm samples in the last 60 min + 1 recent non-numeric text v row
            k_text = "w:aa:00:00:00:00:02"
            for i in range(50):
                rows.append((k_text, fixed_now - 3000.0 + i * 50.0, -75.0, "tb-x704v"))
            rows.append((k_text, fixed_now - 10.0, "bad", "tb-x704v"))

            # 3) Single-bucket contact whose only rows are NULL v in the recent hour
            k_all_null_single = "w:aa:00:00:00:00:03"
            for i in range(8):
                rows.append((k_all_null_single, fixed_now - 600.0 + i * 60.0, None, "tb-x704v"))

            # 4) Multi-bucket contact: 50 steady -75.0 dBm rows in an earlier hour + all-NULL recent hour bucket
            k_all_null_multi = "w:aa:00:00:00:00:04"
            earlier_base = (cur_h - 3) * 3600 + 100.0
            for i in range(50):
                rows.append((k_all_null_multi, earlier_base + i * 30.0, -75.0, "tb-x704v"))
            for i in range(6):
                rows.append((k_all_null_multi, fixed_now - 500.0 + i * 60.0, None, "tb-x704v"))

            # 5) Contact with non-numeric text ts (compares > numeric t24 under SQLite type ordering)
            k_text_ts = "w:aa:00:00:00:00:05"
            for i in range(8):
                rows.append((k_text_ts, f"not-a-timestamp-{i}", -60.0, "tb-x704v"))

            # 6) Contact with non-finite +inf v sample (stored as REAL in SQLite, rejected in Python)
            k_inf = "w:aa:00:00:00:00:06"
            for i in range(6):
                rows.append((k_inf, fixed_now - 600.0 + i * 60.0, float("inf"), "tb-x704v"))

            conn.executemany("INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)", rows)
            conn.commit()
        finally:
            conn.close()

        if not with_keys_table:
            deck_server.s2_db = lambda: sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)

        with mock.patch.object(deck_server.time, "time", return_value=fixed_now):
            actual = deck_server.insights_bundle()

        self.assertEqual(actual["approaching"], [])
        self.assertEqual(actual["receding"], [])

        for k in (k_null, k_text, k_all_null_multi):
            self.assertIn(k, actual["contacts"])
            c = actual["contacts"][k]
            self.assertEqual(c["n"], 50)
            self.assertEqual(c["last_rssi"], -75.0)
            self.assertEqual(c["close"], -75.0)
            self.assertEqual(c["slope"], 0.0)

        self.assertNotIn(k_all_null_single, actual["contacts"])
        self.assertNotIn(k_text_ts, actual["contacts"])
        self.assertNotIn(k_inf, actual["contacts"])

    def test_null_and_non_numeric_rssi_filtered_indexed_path(self):
        self._run_null_and_non_numeric_rssi_case(with_keys_table=True)

    def test_null_and_non_numeric_rssi_filtered_legacy_path(self):
        self._run_null_and_non_numeric_rssi_case(with_keys_table=False)

    def test_python_accumulator_guards_against_none_and_non_finite_rows(self):
        cur_h = 473000
        fixed_now = cur_h * 3600 + 1800.0
        valid_last = f"{fixed_now - 10.0:023.9f}|{99925.0:020.9f}|-75"
        valid_peak = f"{100075.0:020.9f}|{fixed_now - 10.0:023.9f}|-75|{fixed_now - 10.0}"

        fake_rows = [
            # Multi-bucket contact where first bucket has None regression sums and second has valid sums
            ("w:bb:00:00:00:00:01", 20, 5, fixed_now - 7200.0, fixed_now - 7000.0, valid_last, valid_peak, 3, fixed_now - 500.0, fixed_now - 400.0, None, None, None, None),
            ("w:bb:00:00:00:00:01", 23, 5, fixed_now - 300.0, fixed_now - 10.0, valid_last, valid_peak, 5, fixed_now - 300.0, fixed_now - 10.0, -0.2, -375.0, 0.01, 15.0),
            # Single-bucket contact with None regression sums (must not crash on slope calculation)
            ("w:bb:00:00:00:00:02", 23, 6, fixed_now - 300.0, fixed_now - 10.0, valid_last, valid_peak, 6, fixed_now - 300.0, fixed_now - 10.0, None, None, None, None),
            # Malformed last_pack / peak_pack (must be skipped safely)
            ("w:bb:00:00:00:00:03", 23, 6, fixed_now - 300.0, fixed_now - 10.0, None, valid_peak, 0, None, None, 0.0, 0.0, 0.0, 0.0),
            ("w:bb:00:00:00:00:04", 23, 6, fixed_now - 300.0, fixed_now - 10.0, "bad_pack", "bad_peak", 0, None, None, 0.0, 0.0, 0.0, 0.0),
        ]

        class _FakeConn:
            def execute(self, sql, params=()):
                if "FROM wifi" in sql or "FROM notes" in sql or "SELECT 1 FROM rssi_hist" in sql:
                    return _FakeCursor([])
                return _FakeCursor(fake_rows)

            def close(self):
                pass

        class _FakeCursor:
            def __init__(self, rows):
                self._rows = rows

            def __iter__(self):
                return iter(self._rows)

            def fetchone(self):
                return self._rows[0] if self._rows else None

        deck_server.s2_db = lambda: _FakeConn()
        with mock.patch.object(deck_server.time, "time", return_value=fixed_now):
            actual = deck_server.insights_bundle()

        self.assertIn("w:bb:00:00:00:00:01", actual["contacts"])
        self.assertEqual(actual["contacts"]["w:bb:00:00:00:00:01"]["n"], 10)
        self.assertEqual(actual["contacts"]["w:bb:00:00:00:00:01"]["last_rssi"], -75.0)
        self.assertIn("w:bb:00:00:00:00:02", actual["contacts"])
        self.assertEqual(actual["contacts"]["w:bb:00:00:00:00:02"]["slope"], 0.0)
        self.assertNotIn("w:bb:00:00:00:00:03", actual["contacts"])
        self.assertNotIn("w:bb:00:00:00:00:04", actual["contacts"])

    def test_multi_node_wifi_labels_pick_latest_observation(self):
        cur_h = 473100
        fixed_now = cur_h * 3600 + 1800.0
        conn = sqlite3.connect(self.db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE notes (key TEXT PRIMARY KEY, txt TEXT);
                CREATE TABLE wifi (
                    bssid TEXT, ssid TEXT, chan INT, mhz INT,
                    rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL,
                    node_id TEXT NOT NULL DEFAULT 'tb-x704v',
                    PRIMARY KEY(node_id, bssid)
                );
                CREATE TABLE rssi_hist (
                    key TEXT, ts REAL, v REAL, node_id TEXT NOT NULL DEFAULT 'tb-x704v'
                );
                CREATE INDEX idx_rssi_hist_ts ON rssi_hist(ts);
                CREATE INDEX idx_rssi_hist_key_ts ON rssi_hist(key, ts);
                CREATE INDEX idx_rssi_hist_node_ts ON rssi_hist(node_id, ts);
                """
            )
            rfdb_fleet.ensure_rssi_hist_keys(conn)

            # 1) Newer non-empty SSID on 'node-a' vs older empty SSID on 'node-z'
            #    (node-z sorts after node-a in PK index scan order).
            b1 = "aa:bb:cc:dd:ee:11"
            conn.executemany(
                "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
                [
                    (b1, "FreshFleetSSID", 36, 5180, -52, "WPA2", "V", fixed_now - 300, fixed_now - 10, "node-a"),
                    (b1, "", 6, 2437, -70, "WPA2", "V", fixed_now - 900, fixed_now - 500, "node-z"),
                ],
            )

            # 2) Newer empty SSID on 'node-a' beats older non-empty SSID on 'node-z' -> '<hidden>'
            b2 = "aa:bb:cc:dd:ee:22"
            conn.executemany(
                "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
                [
                    (b2, "", 36, 5180, -58, "WPA2", "V", fixed_now - 300, fixed_now - 5, "node-a"),
                    (b2, "StaleSSID", 6, 2437, -65, "WPA2", "V", fixed_now - 900, fixed_now - 400, "node-z"),
                ],
            )

            # 3) Positive timestamp beats NULL last (COALESCE(last, 0))
            b3 = "aa:bb:cc:dd:ee:33"
            conn.executemany(
                "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
                [
                    (b3, "ValidTsSSID", 6, 2437, -60, "WPA2", "V", fixed_now - 200, fixed_now - 20, "node-a"),
                    (b3, "", 6, 2437, -75, "WPA2", "V", fixed_now - 900, None, "node-z"),
                ],
            )

            # 4) Mixed-case BSSID across nodes: newer uppercase row wins for lowercase rssi_hist key
            b4_lower = "aa:bb:cc:dd:ee:44"
            conn.executemany(
                "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?,?)",
                [
                    (b4_lower.upper(), "UpperCaseWinner", 149, 5745, -48, "WPA3", "V", fixed_now - 100, fixed_now - 5, "node-a"),
                    (b4_lower, "LowerCaseStale", 1, 2412, -72, "WPA2", "V", fixed_now - 600, fixed_now - 300, "node-z"),
                ],
            )

            hist_rows = []
            for b in (b1, b2, b3, b4_lower):
                for i in range(6):
                    hist_rows.append(("w:" + b, fixed_now - 300.0 + i * 30.0, -62.0, "node-a"))
            conn.executemany("INSERT INTO rssi_hist(key, ts, v, node_id) VALUES (?,?,?,?)", hist_rows)
            conn.commit()
        finally:
            conn.close()

        with mock.patch.object(deck_server.time, "time", return_value=fixed_now):
            actual = deck_server.insights_bundle()

        self.assertEqual(actual["contacts"]["w:" + b1]["label"], "FreshFleetSSID")
        self.assertEqual(actual["contacts"]["w:" + b2]["label"], "<hidden>")
        self.assertEqual(actual["contacts"]["w:" + b3]["label"], "ValidTsSSID")
        self.assertEqual(actual["contacts"]["w:" + b4_lower]["label"], "UpperCaseWinner")


if __name__ == "__main__":
    unittest.main()
