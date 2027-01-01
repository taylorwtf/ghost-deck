#!/usr/bin/env python3
"""Regression tests for EARFCN-scoped 24h LTE contact fact lookups in /api/contact."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_db(db_path, with_sib1_earfcn=True):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz REAL, rssi INT, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    if with_sib1_earfcn:
        conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, earfcn INT, data TEXT)")
    else:
        conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS ring_manifest (path TEXT, size INT, sha TEXT, ts REAL)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cells_ts ON cells(ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sib1_pci_ts ON sib1(pci, ts)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key, ts)")
    conn.commit()
    return conn


class TestContactApiLteFacts(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_lte_facts_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_db(self.db_path, with_sib1_earfcn=True).close()

        self.token = "test-lte-facts-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_json(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_parse_lte_contact_key_helper(self):
        self.assertEqual(deck_server._parse_lte_contact_key("L:101:2850"), (101, 2850))
        self.assertEqual(deck_server._parse_lte_contact_key(" L:0:0 "), (0, 0))
        self.assertEqual(deck_server._parse_lte_contact_key("c:101"), (101, None))
        self.assertEqual(deck_server._parse_lte_contact_key(" c:248 "), (248, None))
        # Invalid/non-numeric EARFCN falls back to (pci, None) safely
        self.assertEqual(deck_server._parse_lte_contact_key("L:101:abc"), (101, None))
        self.assertEqual(deck_server._parse_lte_contact_key("L:101:-5"), (101, None))
        # Invalid PCI or non-LTE keys return (None, None)
        self.assertEqual(deck_server._parse_lte_contact_key("L:999:2850"), (None, None))
        self.assertEqual(deck_server._parse_lte_contact_key("w:aa:bb:cc:dd:ee:ff"), (None, None))
        self.assertEqual(deck_server._parse_lte_contact_key(None), (None, None))
        # Canonical normalization stays c:<pci>
        self.assertEqual(deck_server._norm_contact_key("L:101:2850"), "c:101")
        self.assertEqual(deck_server._norm_contact_key("L:101:abc"), "c:101")

    def test_multiband_pci_reuse_returns_band_specific_facts_and_no_sib1_splicing(self):
        now = float(int(time.time()))
        conn = sqlite3.connect(self.db_path)
        # Band 7 (EARFCN 2850, 2630.0 MHz) observed earlier for PCI 101
        t_b7_first = now - 1800.0
        t_b7_last = now - 1200.0
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (t_b7_first, "READY", json.dumps([{"pci": 101, "earfcn": 2850, "rsrp": -102, "rssi": -76}])),
        )
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (t_b7_last, "READY", json.dumps([{"pci": 101, "earfcn": 2850, "rsrp": -96, "rssi": -70}])),
        )
        # Band 3 (EARFCN 1300, 1815.0 MHz) observed more recently for the same PCI 101
        t_b3_cell = now - 300.0
        t_b3_sib = now - 200.0
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (t_b3_cell, "READY", json.dumps([{"pci": 101, "earfcn": 1300, "rsrp": -84, "rssi": -58}])),
        )
        # Only Band 3 has a sib1 row (Band 7 has NO sib1 row — must NOT splice Band 3 ECI/TAC/PLMN onto Band 7)
        conn.execute(
            "INSERT INTO sib1 (ts, pci, earfcn, data) VALUES (?, ?, ?, ?)",
            (
                t_b3_sib,
                101,
                1300,
                json.dumps({"cell_id": 333001, "tac": 3001, "mcc": "310", "mnc": "410"}),
            ),
        )
        # Shared canonical rssi_hist spans a wider window across bands
        t_hist_old = now - 7200.0
        t_hist_new = now - 10.0
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:101", t_hist_old, -104.0))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:101", t_hist_new, -82.0))
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("c:101", "Dual-band PCI 101"))
        conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", ("c:101", now - 50.0))
        conn.commit()
        conn.close()

        # Requesting Band 7 explicitly returns Band 7 facts without Band 3 sib1 or rssi_hist timestamp widening
        b7 = self._get_json("/api/contact?key=L:101:2850")
        self.assertEqual(b7["key"], "c:101")
        self.assertEqual(b7["note"], "Dual-band PCI 101")
        self.assertTrue(b7["watch"])
        self.assertEqual(len(b7["hist"]), 2)
        f7 = b7["facts"]
        self.assertIsNotNone(f7)
        self.assertEqual(f7["pci"], 101)
        self.assertEqual(f7["earfcn"], 2850)
        self.assertAlmostEqual(f7["mhz"], 2630.0, places=1)
        self.assertEqual(f7["rsrp"], -96)
        self.assertEqual(f7["rssi"], -70)
        self.assertIsNone(f7["cell_id"])
        self.assertIsNone(f7["tac"])
        self.assertIsNone(f7["mcc"])
        self.assertIsNone(f7["mnc"])
        self.assertEqual(f7["first"], t_b7_first)
        self.assertEqual(f7["last"], t_b7_last)

        # Requesting Band 3 explicitly returns Band 3 facts + Band 3 sib1 without rssi_hist widening
        b3 = self._get_json("/api/contact?key=L:101:1300")
        self.assertEqual(b3["key"], "c:101")
        f3 = b3["facts"]
        self.assertIsNotNone(f3)
        self.assertEqual(f3["earfcn"], 1300)
        self.assertAlmostEqual(f3["mhz"], 1815.0, places=1)
        self.assertEqual(f3["rsrp"], -84)
        self.assertEqual(f3["cell_id"], 333001)
        self.assertEqual(f3["tac"], 3001)
        self.assertEqual(f3["mcc"], "310")
        self.assertEqual(f3["mnc"], "410")
        self.assertEqual(f3["first"], t_b3_cell)
        self.assertEqual(f3["last"], t_b3_sib)

        # Requesting canonical c:101 locks to newest band (Band 3), keeps Band 3 sib1, and preserves rssi_hist widening
        canon = self._get_json("/api/contact?key=c:101")
        self.assertEqual(canon["key"], "c:101")
        fc = canon["facts"]
        self.assertIsNotNone(fc)
        self.assertEqual(fc["earfcn"], 1300)
        self.assertEqual(fc["cell_id"], 333001)
        self.assertEqual(fc["first"], t_hist_old)
        self.assertEqual(fc["last"], t_hist_new)

        # Requesting an unobserved band returns facts=None (no Band 3 fallback)
        unseen = self._get_json("/api/contact?key=L:101:66786")
        self.assertEqual(unseen["key"], "c:101")
        self.assertIsNone(unseen["facts"])

        # Requesting with an invalid EARFCN segment falls back safely to c:101 behavior
        invalid_e = self._get_json("/api/contact?key=L:101:notanumber")
        self.assertEqual(invalid_e["key"], "c:101")
        self.assertIsNotNone(invalid_e["facts"])
        self.assertEqual(invalid_e["facts"]["earfcn"], 1300)

    def test_canonical_key_locks_to_newest_band_and_does_not_splice_older_band_sib1(self):
        now = float(int(time.time()))
        conn = sqlite3.connect(self.db_path)
        # Older Band 7 cell + Band 7 sib1
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (now - 900.0, "READY", json.dumps([{"pci": 202, "earfcn": 2850, "rsrp": -95, "cell_id": 70001}])),
        )
        conn.execute(
            "INSERT INTO sib1 (ts, pci, earfcn, data) VALUES (?, ?, ?, ?)",
            (now - 850.0, 202, 2850, json.dumps({"cell_id": 70001, "tac": 7001, "mcc": "310", "mnc": "260"})),
        )
        # Newer Band 3 cell with no sib1
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (now - 100.0, "READY", json.dumps([{"pci": 202, "earfcn": 1300, "rsrp": -88}])),
        )
        conn.commit()
        conn.close()

        canon = self._get_json("/api/contact?key=c:202")["facts"]
        self.assertIsNotNone(canon)
        self.assertEqual(canon["earfcn"], 1300)
        self.assertEqual(canon["rsrp"], -88)
        self.assertIsNone(canon["cell_id"])
        self.assertIsNone(canon["tac"])
        self.assertIsNone(canon["mcc"])
        self.assertIsNone(canon["mnc"])
        self.assertEqual(canon["first"], now - 100.0)
        self.assertEqual(canon["last"], now - 100.0)

    def test_24h_cells_lookup_exceeds_500_row_cap_and_excludes_older_than_24h(self):
        now = float(int(time.time()))
        conn = sqlite3.connect(self.db_path)
        # Cell older than 24h before MAX(ts) — must be excluded
        t_too_old = now - 90000.0
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (t_too_old, "READY", json.dumps([{"pci": 305, "earfcn": 2850, "rsrp": -108, "cell_id": 99000}])),
        )
        # Target cell 20 hours ago (within 24h) — buried behind 505 newer rows
        t_target = now - 20 * 3600.0
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (t_target, "READY", json.dumps([{"pci": 304, "earfcn": 2850, "rsrp": -97, "cell_id": 88001}])),
        )
        # 505 newer filler rows for another PCI within the last hour
        filler = [
            (now - 3600.0 + i * 5.0, "READY", json.dumps([{"pci": 99, "earfcn": 1300, "rsrp": -85}]))
            for i in range(505)
        ]
        conn.executemany("INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)", filler)
        conn.commit()
        conn.close()

        # PCI 304 on Band 7 is >500 rows back but within 24h -> must be found
        found_b7 = self._get_json("/api/contact?key=L:304:2850")["facts"]
        self.assertIsNotNone(found_b7)
        self.assertEqual(found_b7["pci"], 304)
        self.assertEqual(found_b7["earfcn"], 2850)
        self.assertEqual(found_b7["rsrp"], -97)
        self.assertEqual(found_b7["cell_id"], 88001)
        self.assertEqual(found_b7["first"], t_target)
        self.assertEqual(found_b7["last"], t_target)

        # Canonical c:304 also finds it within 24h
        found_c = self._get_json("/api/contact?key=c:304")["facts"]
        self.assertIsNotNone(found_c)
        self.assertEqual(found_c["earfcn"], 2850)
        self.assertEqual(found_c["cell_id"], 88001)

        # PCI 305 is older than 24h -> excluded
        too_old = self._get_json("/api/contact?key=L:305:2850")["facts"]
        self.assertIsNone(too_old)

    def test_empty_cells_table_returns_none_cleanly(self):
        res = self._get_json("/api/contact?key=L:101:2850")
        self.assertEqual(res["key"], "c:101")
        self.assertIsNone(res["facts"])

        res_c = self._get_json("/api/contact?key=c:101")
        self.assertEqual(res_c["key"], "c:101")
        self.assertIsNone(res_c["facts"])

    def test_legacy_sib1_without_earfcn_column_populates_identity_and_blocks_json_mismatch(self):
        legacy_db = os.path.join(self.tmpdir, "legacy_rf.db")
        now = float(int(time.time()))
        conn = _init_db(legacy_db, with_sib1_earfcn=False)
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (now - 300.0, "READY", json.dumps([{"pci": 401, "earfcn": 2850, "rsrp": -91}])),
        )
        # Legacy sib1 row without earfcn column or JSON earfcn -> must populate identity
        conn.execute(
            "INSERT INTO sib1 (ts, pci, data) VALUES (?, ?, ?)",
            (now - 100.0, 401, json.dumps({"cell_id": 401001, "tac": 4010, "mcc": "310", "mnc": "410"})),
        )
        # Legacy sib1 row WITH mismatched JSON earfcn -> must NOT splice onto Band 7
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (now - 300.0, "READY", json.dumps([{"pci": 402, "earfcn": 2850, "rsrp": -93}])),
        )
        conn.execute(
            "INSERT INTO sib1 (ts, pci, data) VALUES (?, ?, ?)",
            (
                now - 100.0,
                402,
                json.dumps({"earfcn": 1300, "cell_id": 402999, "tac": 9999, "mcc": "311", "mnc": "480"}),
            ),
        )
        conn.commit()
        try:
            f401 = deck_server._lookup_lte_contact_facts(conn, 401, earfcn=2850)
            self.assertIsNotNone(f401)
            self.assertEqual(f401["earfcn"], 2850)
            self.assertEqual(f401["cell_id"], 401001)
            self.assertEqual(f401["tac"], 4010)
            self.assertEqual(f401["mcc"], "310")
            self.assertEqual(f401["mnc"], "410")

            f402 = deck_server._lookup_lte_contact_facts(conn, 402, earfcn=2850)
            self.assertIsNotNone(f402)
            self.assertEqual(f402["earfcn"], 2850)
            self.assertIsNone(f402["cell_id"])
            self.assertIsNone(f402["tac"])
            self.assertIsNone(f402["mcc"])
            self.assertIsNone(f402["mnc"])
            self.assertEqual(f402["first"], now - 300.0)
            self.assertEqual(f402["last"], now - 300.0)
        finally:
            conn.close()

    def test_cells_query_uses_idx_cells_ts_index(self):
        conn = sqlite3.connect(self.db_path)
        try:
            plan = " ".join(
                str(r[3])
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT ts, data FROM cells "
                    "WHERE ts >= ? AND data LIKE ? AND data LIKE ? "
                    "ORDER BY ts DESC LIMIT ?",
                    (0.0, "%101%", "%2850%", deck_server._LTE_CONTACT_CELLS_SCAN_LIMIT),
                )
            )
            self.assertIn("idx_cells_ts", plan)

            asc_plan = " ".join(
                str(r[3])
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT ts, data FROM cells "
                    "WHERE ts >= ? AND ts < ? AND data LIKE ? AND data LIKE ? "
                    "ORDER BY ts ASC LIMIT ?",
                    (0.0, 1000.0, "%101%", "%2850%", deck_server._LTE_CONTACT_CELLS_SCAN_LIMIT),
                )
            )
            self.assertIn("idx_cells_ts", asc_plan)
            self.assertNotIn("TEMP B-TREE", asc_plan.upper())
        finally:
            conn.close()

    def test_early_exit_on_large_24h_cells_table_limits_json_parsing_and_preserves_first_ts(self):
        from unittest import mock

        now = float(int(time.time()))
        conn = sqlite3.connect(self.db_path)
        try:
            # Older than 24h window -> must be excluded
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (
                    now - 90000.0,
                    "READY",
                    json.dumps([{
                        "pci": 101, "earfcn": 2850, "rsrp": -110, "rssi": -85,
                        "cell_id": 100001, "tac": 1001, "mcc": "310", "mnc": "410",
                    }]),
                ),
            )
            total_rows = 2000
            t_first = now - 80000.0
            step = 80000.0 / total_rows
            rows = [
                (
                    t_first + i * step,
                    "READY",
                    json.dumps([{
                        "pci": 101,
                        "earfcn": 2850,
                        "rsrp": -105 + (i % 20),
                        "rssi": -78 + (i % 15),
                        "cell_id": 200000 + i,
                        "tac": 2000 + (i % 10),
                        "mcc": "310",
                        "mnc": "410",
                    }]),
                )
                for i in range(total_rows)
            ]
            t_last = rows[-1][0]
            conn.executemany("INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)", rows)
            conn.commit()

            orig_parse = deck_server._parse_cells_payload
            parse_calls = 0

            def counting_parse(data):
                nonlocal parse_calls
                parse_calls += 1
                return orig_parse(data)

            with mock.patch.object(deck_server, "_parse_cells_payload", side_effect=counting_parse):
                facts = deck_server._lookup_lte_contact_facts(conn, 101, earfcn=2850)

            self.assertIsNotNone(facts)
            self.assertEqual(facts["pci"], 101)
            self.assertEqual(facts["earfcn"], 2850)
            self.assertEqual(facts["cell_id"], 200000 + total_rows - 1)
            self.assertEqual(facts["tac"], 2000 + ((total_rows - 1) % 10))
            self.assertEqual(facts["mcc"], "310")
            self.assertEqual(facts["mnc"], "410")
            self.assertEqual(facts["rsrp"], -105 + ((total_rows - 1) % 20))
            self.assertEqual(facts["rssi"], -78 + ((total_rows - 1) % 15))
            self.assertEqual(facts["first"], t_first)
            self.assertEqual(facts["last"], t_last)
            # 1 descending row (all 7 fields populated) + 1 ascending probe row
            self.assertEqual(parse_calls, 2)
        finally:
            conn.close()

    def test_sparse_rows_cap_backfill_and_preserve_sib1_overlay_and_first_ts(self):
        from unittest import mock

        now = float(int(time.time()))
        conn = sqlite3.connect(self.db_path)
        try:
            total_rows = 500
            t_first = now - 40000.0
            rows = [
                (
                    t_first + i * 60.0,
                    "READY",
                    json.dumps([{"pci": 112, "earfcn": 1300, "rsrp": -99 + (i % 10), "rssi": -72}]),
                )
                for i in range(total_rows)
            ]
            t_last = rows[-1][0]
            conn.executemany("INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)", rows)
            conn.execute(
                "INSERT INTO sib1 (ts, pci, earfcn, data) VALUES (?, ?, ?, ?)",
                (
                    t_last - 30.0,
                    112,
                    1300,
                    json.dumps({"cell_id": 551122, "tac": 4412, "mcc": "310", "mnc": "260"}),
                ),
            )
            conn.commit()

            orig_parse = deck_server._parse_cells_payload
            parse_calls = 0

            def counting_parse(data):
                nonlocal parse_calls
                parse_calls += 1
                return orig_parse(data)

            with mock.patch.object(deck_server, "_parse_cells_payload", side_effect=counting_parse):
                facts = deck_server._lookup_lte_contact_facts(conn, 112, earfcn=1300)

            self.assertIsNotNone(facts)
            self.assertEqual(facts["earfcn"], 1300)
            self.assertEqual(facts["rsrp"], -99 + ((total_rows - 1) % 10))
            self.assertEqual(facts["rssi"], -72)
            self.assertEqual(facts["cell_id"], 551122)
            self.assertEqual(facts["tac"], 4412)
            self.assertEqual(facts["mcc"], "310")
            self.assertEqual(facts["mnc"], "260")
            self.assertEqual(facts["first"], t_first)
            self.assertEqual(facts["last"], t_last)
            self.assertLessEqual(parse_calls, deck_server._LTE_CONTACT_CELLS_BACKFILL_MATCH_LIMIT + 1)
        finally:
            conn.close()

    def test_backfill_row_limit_caps_scan_after_first_match_on_false_positives(self):
        from unittest import mock

        now = float(int(time.time()))
        conn = sqlite3.connect(self.db_path)
        try:
            t_first = now - 50000.0
            t_last = now - 10.0
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (t_first, "READY", json.dumps([{"pci": 101, "earfcn": 2850, "rsrp": -104, "rssi": -76}])),
            )
            # 350 LIKE false positives matching '%101%' and '%2850%' between t_first and t_last
            fp_rows = [
                (
                    t_first + 100.0 + i * 10.0,
                    "READY",
                    json.dumps([{"pci": 99, "earfcn": 2850, "cell_id": 101000 + i, "rsrp": -90}]),
                )
                for i in range(350)
            ]
            conn.executemany("INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)", fp_rows)
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (t_last, "READY", json.dumps([{"pci": 101, "earfcn": 2850, "rsrp": -88, "rssi": -62}])),
            )
            conn.commit()

            orig_parse = deck_server._parse_cells_payload
            parse_calls = 0

            def counting_parse(data):
                nonlocal parse_calls
                parse_calls += 1
                return orig_parse(data)

            with mock.patch.object(deck_server, "_parse_cells_payload", side_effect=counting_parse):
                facts = deck_server._lookup_lte_contact_facts(conn, 101, earfcn=2850)

            self.assertIsNotNone(facts)
            self.assertEqual(facts["rsrp"], -88)
            self.assertEqual(facts["rssi"], -62)
            self.assertEqual(facts["first"], t_first)
            self.assertEqual(facts["last"], t_last)
            # 1 first match + BACKFILL_ROW_LIMIT scanned false positives + 1 ascending probe match
            self.assertLessEqual(parse_calls, deck_server._LTE_CONTACT_CELLS_BACKFILL_ROW_LIMIT + 2)
        finally:
            conn.close()

    def test_ascending_probe_rejects_like_false_positives(self):
        now = float(int(time.time()))
        conn = sqlite3.connect(self.db_path)
        try:
            t_malformed = now - 60000.0
            t_wrong_earfcn = now - 55000.0
            t_wrong_pci = now - 50000.0
            t_true_first = now - 45000.0
            t_last = now - 10.0

            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (t_malformed, "READY", "not-json 101 2850"),
            )
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (
                    t_wrong_earfcn,
                    "READY",
                    json.dumps([{"pci": 101, "earfcn": 1300, "cell_id": 285099, "rsrp": -95}]),
                ),
            )
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (
                    t_wrong_pci,
                    "READY",
                    json.dumps([{"pci": 202, "earfcn": 2850, "rsrp": -101, "rssi": -75}]),
                ),
            )
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (t_true_first, "READY", json.dumps([{"pci": 101, "earfcn": 2850, "rsrp": -105, "rssi": -79}])),
            )
            # Newest row has all 7 fields populated -> triggers immediate early exit + ascending probe
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (
                    t_last,
                    "READY",
                    json.dumps([{
                        "pci": 101, "earfcn": 2850, "rsrp": -86, "rssi": -60,
                        "cell_id": 310101, "tac": 3101, "mcc": "310", "mnc": "410",
                    }]),
                ),
            )
            conn.commit()

            facts = deck_server._lookup_lte_contact_facts(conn, 101, earfcn=2850)
            self.assertIsNotNone(facts)
            self.assertEqual(facts["first"], t_true_first)
            self.assertEqual(facts["last"], t_last)
            self.assertEqual(facts["cell_id"], 310101)
        finally:
            conn.close()

    def test_req_earfcn_none_band_locking_and_pci_only_ascending_probe(self):
        now = float(int(time.time()))
        conn = sqlite3.connect(self.db_path)
        try:
            # 1. Band locking when req_earfcn is None: older Band 7 must NOT pollute Band 3 first_ts
            t_b7_old = now - 50000.0
            t_b3_first = now - 30000.0
            t_b3_last = now - 10.0
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (t_b7_old, "READY", json.dumps([{"pci": 150, "earfcn": 2850, "rsrp": -101, "rssi": -74}])),
            )
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (t_b3_first, "READY", json.dumps([{"pci": 150, "earfcn": 1300, "rsrp": -95, "rssi": -68}])),
            )
            for i in range(40):
                conn.execute(
                    "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                    (t_b3_first + 100.0 + i * 60.0, "READY", json.dumps([{"pci": 150, "earfcn": 2850, "rsrp": -99}])),
                )
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (
                    t_b3_last,
                    "READY",
                    json.dumps([{
                        "pci": 150, "earfcn": 1300, "rsrp": -84, "rssi": -58,
                        "cell_id": 150001, "tac": 1501, "mcc": "310", "mnc": "410",
                    }]),
                ),
            )

            # 2. PCI-only rows where target_earfcn remains None -> ascending probe omits EARFCN LIKE
            t_pci_fp = now - 45000.0
            t_pci_first = now - 40000.0
            conn.execute(
                "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
                (t_pci_fp, "READY", json.dumps([{"pci": 152, "cell_id": 15100, "rsrp": -96}])),
            )
            pci_rows = [
                (t_pci_first + i * 100.0, "READY", json.dumps([{"pci": 151, "rsrp": -95, "rssi": -70}]))
                for i in range(40)
            ]
            t_pci_last = pci_rows[-1][0]
            conn.executemany("INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)", pci_rows)
            conn.commit()

            f150 = deck_server._lookup_lte_contact_facts(conn, 150, earfcn=None)
            self.assertIsNotNone(f150)
            self.assertEqual(f150["earfcn"], 1300)
            self.assertEqual(f150["first"], t_b3_first)
            self.assertEqual(f150["last"], t_b3_last)

            f151 = deck_server._lookup_lte_contact_facts(conn, 151, earfcn=None)
            self.assertIsNotNone(f151)
            self.assertIsNone(f151["earfcn"])
            self.assertEqual(f151["rsrp"], -95)
            self.assertEqual(f151["rssi"], -70)
            self.assertEqual(f151["first"], t_pci_first)
            self.assertEqual(f151["last"], t_pci_last)
        finally:
            conn.close()


    def test_indexed_lte_cells_and_obs_serve_facts_active_days_and_wideband_phy_hist(self):
        now = float(int(time.time()))
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS lte_cells(
                pci INTEGER NOT NULL, earfcn INTEGER NOT NULL,
                cell_id INTEGER, tac INTEGER, mcc TEXT, mnc TEXT, mib TEXT,
                rsrp REAL, rssi REAL, first REAL, last REAL,
                PRIMARY KEY(pci, earfcn)
            );
            CREATE INDEX IF NOT EXISTS idx_lte_cells_pci_last ON lte_cells(pci, last DESC);
            CREATE TABLE IF NOT EXISTS lte_obs(key TEXT NOT NULL, ts REAL NOT NULL, rsrp REAL);
            CREATE INDEX IF NOT EXISTS idx_lte_obs_ts ON lte_obs(ts);
            CREATE INDEX IF NOT EXISTS idx_lte_obs_key_ts ON lte_obs(key, ts);
            """
        )
        # Put decoy/stale data in legacy cells to verify indexed tables are preferred without scanning cells
        conn.execute(
            "INSERT INTO cells (ts, sim, data) VALUES (?, ?, ?)",
            (now - 60.0, "ABSENT", json.dumps([{"pci": 248, "earfcn": 66786, "cell_id": 999999}])),
        )
        # SIM-less cell observed across 3 distinct days with NULL rsrp
        t_d2 = now - 2 * 86400.0
        t_d1 = now - 1 * 86400.0
        t_d0 = now - 120.0
        conn.execute(
            "INSERT INTO lte_cells (pci, earfcn, cell_id, tac, mcc, mnc, mib, rsrp, rssi, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                248,
                66786,
                44123456,
                15432,
                "310",
                "410",
                json.dumps({"dl_bw": "n100", "phich": "half"}),
                None,
                None,
                t_d2,
                t_d0,
            ),
        )
        conn.executemany(
            "INSERT INTO lte_obs (key, ts, rsrp) VALUES (?, ?, ?)",
            [
                ("L:248:66786", t_d2, None),
                ("L:248:66786", t_d1, None),
                ("L:248:66786", t_d0, None),
            ],
        )
        # Modem wideband PHY RSSI readings (must appear in phy_hist, NEVER in per-cell hist or rsrp)
        conn.executemany(
            "INSERT INTO phy (ts, rssi) VALUES (?, ?)",
            [
                (now - 300.0, -86),
                (now - 180.0, -84),
                (now - 60.0, -82),
            ],
        )
        conn.commit()
        conn.close()

        res = self._get_json("/api/contact?key=L:248:66786")
        self.assertEqual(res["key"], "c:248")
        self.assertEqual(res["hist"], [])
        self.assertEqual(res["active_days_7d"], 3)
        self.assertEqual(res["phy_hist_scope"], "modem_wideband")
        self.assertIn("WIDEBAND PHY RSSI", res["phy_hist_label"])
        self.assertEqual([pt[1] for pt in res["phy_hist"]], [-86, -84, -82])

        f = res["facts"]
        self.assertIsNotNone(f)
        self.assertEqual(f["pci"], 248)
        self.assertEqual(f["earfcn"], 66786)
        self.assertAlmostEqual(f["mhz"], 2145.0, places=1)
        self.assertEqual(f["cell_id"], 44123456)
        self.assertEqual(f["tac"], 15432)
        self.assertEqual(f["mcc"], "310")
        self.assertEqual(f["mnc"], "410")
        self.assertEqual(f["mib"], {"dl_bw": "n100", "phich": "half"})
        self.assertIsNone(f["rsrp"])
        self.assertIsNone(f["rssi"])


if __name__ == "__main__":
    unittest.main()
