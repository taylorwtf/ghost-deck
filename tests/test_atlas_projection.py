import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from deck import deck_server


INDEX_HTML = Path(__file__).resolve().parents[1] / "deck" / "index.html"


def _init_rf_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE wifi (
            bssid TEXT PRIMARY KEY,
            ssid TEXT,
            chan INTEGER,
            mhz INTEGER,
            rssi INTEGER,
            first REAL,
            last REAL
        );
        CREATE TABLE notes (
            key TEXT PRIMARY KEY,
            txt TEXT
        );
        CREATE TABLE rssi_hist (
            ts REAL,
            key TEXT,
            rssi INTEGER
        );
        CREATE TABLE events (
            ts REAL,
            src TEXT,
            kind TEXT,
            data TEXT
        );
        """
    )
    conn.commit()
    return conn


class TestAtlasProjection(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmpdir.name, "rf.db")

    def tearDown(self):
        self.tmpdir.cleanup()

    def test_atlas_returns_only_top_n_wifi_aps_without_probe_only(self):
        now = time.time()
        conn = _init_rf_db(self.db_path)
        try:
            # Insert 30 beaconed APs; APs 0..23 are most recent, 24..29 are older.
            for idx in range(30):
                bssid = f"aa:bb:cc:dd:ee:{idx:02x}"
                last_ts = now - idx * 10
                first_ts = last_ts - 600
                conn.execute(
                    "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, first, last) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (bssid, f"AP-{idx:02d}", 1 + (idx % 11), 2412 + (idx % 11) * 5, -40 - idx, first_ts, last_ts),
                )
                conn.execute(
                    "INSERT INTO events (ts, src, kind, data) VALUES (?, ?, ?, ?)",
                    (first_ts, "wifi", "NEW_BSSID", bssid),
                )

            # Extra NEW_BSSID events:
            # 1) Legacy uppercase + appended SSID for AP 00 -> should match and increment sight_n.
            # 2) Repeated sightings for AP 25 (outside top 24) -> must NOT synthesize a probe_only card.
            # 3) Orphaned pruned BSSIDs not in wifi -> must NOT synthesize probe_only cards.
            # 4) Empty / NULL data rows -> safely ignored.
            conn.executemany(
                "INSERT INTO events (ts, src, kind, data) VALUES (?, ?, ?, ?)",
                [
                    (now - 5, "watchdog", "NEW_BSSID", "AA:BB:CC:DD:EE:00 LegacySSID"),
                    (now - 4, "wifi", "NEW_BSSID", "aa:bb:cc:dd:ee:19"),
                    (now - 3, "wifi", "NEW_BSSID", "aa:bb:cc:dd:ee:19"),
                    (now - 2, "wifi", "NEW_BSSID", "ff:ee:dd:cc:bb:01"),
                    (now - 1, "wifi", "NEW_BSSID", "ff:ee:dd:cc:bb:02 OrphanSSID"),
                    (now - 1, "wifi", "NEW_BSSID", ""),
                    (now - 1, "wifi", "NEW_BSSID", "   "),
                    (now - 1, "wifi", "NEW_BSSID", None),
                ],
            )
            conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:00", "Lab Router"))
            conn.executemany(
                "INSERT INTO rssi_hist (ts, key, rssi) VALUES (?, ?, ?)",
                [
                    (now - 30, "w:aa:bb:cc:dd:ee:00", -41),
                    (now - 20, "w:aa:bb:cc:dd:ee:00", -40),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        with mock.patch.object(deck_server, "RFDB", self.db_path):
            rows = deck_server.atlas(n=24)

        self.assertEqual(len(rows), 24)
        expected_keys = {
            "bssid",
            "oui",
            "ssid",
            "chan",
            "mhz",
            "rssi",
            "first",
            "last",
            "dwell_s",
            "hist_n",
            "sight_n",
            "label",
        }
        for idx, row in enumerate(rows):
            self.assertNotIn("probe_only", row)
            self.assertEqual(set(row.keys()), expected_keys)
            self.assertEqual(row["bssid"], f"aa:bb:cc:dd:ee:{idx:02x}")
            self.assertEqual(row["oui"], "AA:BB:CC")
            self.assertEqual(row["ssid"], f"AP-{idx:02d}")
            self.assertIsNotNone(row["chan"])
            self.assertIsNotNone(row["mhz"])
            self.assertIsNotNone(row["rssi"])
            self.assertEqual(row["dwell_s"], 600)

        # AP 00 matched both its lowercase BSSID event and legacy uppercase+SSID event.
        self.assertEqual(rows[0]["sight_n"], 2)
        self.assertEqual(rows[0]["hist_n"], 2)
        self.assertEqual(rows[0]["label"], "Lab Router")
        self.assertEqual(rows[1]["sight_n"], 1)

    def test_atlas_missing_first_or_last_computes_zero_dwell(self):
        now = time.time()
        conn = _init_rf_db(self.db_path)
        try:
            conn.executemany(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, first, last) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    ("11:22:33:44:55:01", "MissingFirst", 6, 2437, -55, None, now),
                    ("11:22:33:44:55:02", "MissingLast", 11, 2462, -60, now - 120, None),
                    ("11:22:33:44:55:03", "ValidAP", 1, 2412, -50, now - 300, now - 10),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        with mock.patch.object(deck_server, "RFDB", self.db_path):
            rows = deck_server.atlas(n=24)

        by_bssid = {r["bssid"]: r for r in rows}
        self.assertEqual(len(rows), 3)
        self.assertEqual(by_bssid["11:22:33:44:55:01"]["dwell_s"], 0)
        self.assertEqual(by_bssid["11:22:33:44:55:02"]["dwell_s"], 0)
        self.assertEqual(by_bssid["11:22:33:44:55:03"]["dwell_s"], 290)

    def test_atlas_zero_or_negative_limit_short_circuits_without_opening_db(self):
        with mock.patch.object(deck_server, "s2_db") as mock_s2_db:
            self.assertEqual(deck_server.atlas(0), [])
            self.assertEqual(deck_server.atlas(-5), [])
        mock_s2_db.assert_not_called()

    def test_atlas_empty_wifi_table_short_circuits_secondary_queries(self):
        now = time.time()
        conn = _init_rf_db(self.db_path)
        try:
            conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:00", "Orphan"))
            conn.execute("INSERT INTO rssi_hist (ts, key, rssi) VALUES (?, ?, ?)", (now, "w:aa:bb:cc:dd:ee:00", -55))
            conn.execute(
                "INSERT INTO events (ts, src, kind, data) VALUES (?, ?, ?, ?)",
                (now, "wifi", "NEW_BSSID", "aa:bb:cc:dd:ee:00"),
            )
            conn.commit()
        finally:
            conn.close()

        traced_sql = []

        def _traced_db():
            c = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
            c.set_trace_callback(traced_sql.append)
            return c

        with mock.patch.object(deck_server, "s2_db", side_effect=_traced_db):
            self.assertEqual(deck_server.atlas(24), [])

        lowered = [s.lower() for s in traced_sql]
        self.assertEqual(len(lowered), 1)
        self.assertIn("from wifi", lowered[0])
        for table in ("notes", "rssi_hist", "events"):
            self.assertFalse(any(table in s for s in lowered), f"unexpected query against {table}: {traced_sql}")

    def test_atlas_chunks_in_clause_when_selected_keys_exceed_chunk_size(self):
        now = time.time()
        conn = _init_rf_db(self.db_path)
        try:
            for idx in range(12):
                bssid = f"aa:bb:cc:dd:ff:{idx:02x}"
                conn.execute(
                    "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, first, last) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (bssid, f"ChunkAP-{idx:02d}", 6, 2437, -50 - idx, now - 600, now - idx),
                )
                conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("w:" + bssid, f"Note-{idx:02d}"))
                for sample in range(idx + 1):
                    conn.execute(
                        "INSERT INTO rssi_hist (ts, key, rssi) VALUES (?, ?, ?)",
                        (now - sample, "w:" + bssid, -50 - idx),
                    )
                conn.execute(
                    "INSERT INTO events (ts, src, kind, data) VALUES (?, ?, ?, ?)",
                    (now - idx, "wifi", "NEW_BSSID", f"{bssid.upper()} ChunkAP-{idx:02d}"),
                )
            conn.commit()
        finally:
            conn.close()

        traced_sql = []

        def _traced_db():
            c = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True)
            c.set_trace_callback(traced_sql.append)
            return c

        with mock.patch.object(deck_server, "_ATLAS_IN_CHUNK", 5), \
             mock.patch.object(deck_server, "s2_db", side_effect=_traced_db):
            rows = deck_server.atlas(12)

        self.assertEqual(len(rows), 12)
        for idx, row in enumerate(rows):
            self.assertEqual(row["bssid"], f"aa:bb:cc:dd:ff:{idx:02x}")
            self.assertEqual(row["label"], f"Note-{idx:02d}")
            self.assertEqual(row["hist_n"], idx + 1)
            self.assertEqual(row["sight_n"], 1)

        notes_queries = [s for s in traced_sql if "from notes" in s.lower()]
        hist_queries = [s for s in traced_sql if "from rssi_hist" in s.lower()]
        self.assertEqual(len(notes_queries), 3)
        self.assertEqual(len(hist_queries), 3)

    def test_db_init_creates_idx_events_kind_data_and_atlas_query_plans_use_covering_indexes(self):
        from deck import rf_collector

        now = time.time()
        with mock.patch.object(rf_collector, "DB", self.db_path):
            conn = rf_collector.db_init()
        try:
            indexes = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            self.assertIn("idx_events_kind_data", indexes)
            self.assertIn("idx_rssi_hist_key_ts", indexes)

            conn.executemany(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (f"aa:bb:cc:dd:ee:{i:02x}", f"AP-{i:02d}", 6, 2437, -55, "WPA2", "V", now - 300, now - i)
                    for i in range(5)
                ],
            )
            conn.executemany(
                "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
                [(f"w:aa:bb:cc:dd:ee:{i % 5:02x}", now - i, -55.0) for i in range(50)],
            )
            conn.executemany(
                "INSERT INTO events (ts, src, kind, data) VALUES (?, ?, ?, ?)",
                [
                    (now - i, "wifi", "NEW_BSSID" if i % 5 == 0 else "SCAN", f"aa:bb:cc:dd:ee:{i % 5:02x}")
                    for i in range(50)
                ],
            )
            conn.commit()

            hist_plan = " ".join(
                str(r[-1])
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT key, COUNT(*) FROM rssi_hist WHERE key IN (?, ?) GROUP BY key",
                    ("w:aa:bb:cc:dd:ee:00", "w:aa:bb:cc:dd:ee:01"),
                ).fetchall()
            )
            self.assertIn("idx_rssi_hist_key_ts", hist_plan)
            self.assertIn("COVERING INDEX", hist_plan.upper())
            self.assertNotIn("SCAN RSSI_HIST", hist_plan.upper())

            events_plan = " ".join(
                str(r[-1])
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT data FROM events WHERE kind='NEW_BSSID'"
                ).fetchall()
            )
            self.assertIn("idx_events_kind_data", events_plan)
            self.assertIn("COVERING INDEX", events_plan.upper())
            self.assertNotIn("SCAN EVENTS", events_plan.upper())

            other_kind_plan = " ".join(
                str(r[-1])
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN SELECT ts, src, kind, data FROM events WHERE kind='NEW_CELL'"
                ).fetchall()
            )
            self.assertNotIn("idx_events_kind_data", other_kind_plan)
        finally:
            conn.close()

        with mock.patch.object(deck_server, "RFDB", self.db_path):
            rows = deck_server.atlas(24)
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0]["hist_n"], 10)
        self.assertEqual(rows[0]["sight_n"], 10)

    def test_index_html_removes_probe_only_from_device_fingerprints(self):
        html = INDEX_HTML.read_text(encoding="utf-8")

        # Subtitle and unused CSS rules.
        self.assertIn('<span class="r" id="fpMeta">recent bss ledger</span>', html)
        self.assertNotIn("bss ledger + probe-only macs", html)
        self.assertNotIn(".fp-badge", html)
        self.assertNotIn(".fp-card.probe", html)
        self.assertNotIn("PROBE-ONLY", html)

        # Extract fmtDwell() and drawFP() and execute drawFP() in Node.js (strict ES5).
        m_dwell = re.search(r"function fmtDwell\(s\)\{[^\n]+\}", html)
        m_draw = re.search(
            r"function _fpErr\(status\)\{.*?function drawFP\(\)\{.*?\.catch\(function\(\)\{if\(!failed\)_fpErr\(0\);\}\);\s*\}",
            html,
            re.S,
        )
        self.assertIsNotNone(m_dwell, "fmtDwell() not found in deck/index.html")
        self.assertIsNotNone(m_draw, "drawFP() not found in deck/index.html")

        draw_src = m_draw.group(0)
        self.assertNotIn("probe_only", draw_src)
        self.assertNotIn("PROBE", draw_src)

        sample_rows = [
            {
                "bssid": "aa:bb:cc:dd:ee:01",
                "oui": "AA:BB:CC",
                "ssid": "StudioNet",
                "chan": 36,
                "mhz": 5180,
                "rssi": -52,
                "first": 1000,
                "last": 1600,
                "dwell_s": 600,
                "hist_n": 12,
                "sight_n": 2,
                "label": "Lab AP",
            },
            {
                "bssid": "aa:bb:cc:dd:ee:02",
                "oui": "AA:BB:CC",
                "ssid": "",
                "chan": 6,
                "mhz": 2437,
                "rssi": -68,
                "first": 1000,
                "last": 1300,
                "dwell_s": 300,
                "hist_n": 4,
                "sight_n": 1,
                "label": "",
            },
        ]

        node_script = "\n".join(
            [
                "var vm = require('vm');",
                "var nodes = { fpGrid: { innerHTML: '' }, fpMeta: { textContent: '' } };",
                "var rows = " + json.dumps(sample_rows) + ";",
                "var ctx = {",
                "  _LAST_FETCH: {},",
                "  Date: Date,",
                "  Math: Math,",
                "  $: function(id) { return nodes[id] || null; },",
                "  esc: function(s) { return String(s == null ? '' : s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;'); },",
                "  fetch: function() { return Promise.resolve({ ok: true, status: 200, json: function() { return Promise.resolve(rows); } }); }",
                "};",
                "vm.runInNewContext(" + json.dumps(m_dwell.group(0) + "\n" + draw_src + "\ndrawFP();") + ", ctx);",
                "setImmediate(function() {",
                "  process.stdout.write(JSON.stringify({ html: nodes.fpGrid.innerHTML, meta: nodes.fpMeta.textContent }));",
                "});",
            ]
        )
        proc = subprocess.run(
            ["node", "-e", node_script],
            check=True,
            capture_output=True,
            text=True,
        )
        res = json.loads(proc.stdout)
        self.assertIn("Lab AP", res["html"])
        self.assertIn("(hidden ssid)", res["html"])
        self.assertNotIn("PROBE-ONLY", res["html"])
        self.assertNotIn("fp-badge", res["html"])
        self.assertNotIn("fp-card probe", res["html"])
        self.assertEqual(res["meta"], "2 fingerprints · recent bss ledger")
        self.assertNotIn("probe-only", res["meta"].lower())


if __name__ == "__main__":
    unittest.main()
