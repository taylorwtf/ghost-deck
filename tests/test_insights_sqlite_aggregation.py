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


if __name__ == "__main__":
    unittest.main()
