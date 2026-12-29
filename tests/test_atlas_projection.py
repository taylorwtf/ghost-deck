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
            "node_id",
            "node_count",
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
        non_pragma = [s for s in lowered if not s.startswith("pragma table_info")]
        self.assertEqual(len(non_pragma), 1)
        self.assertIn("from wifi", non_pragma[0])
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
                "node_id": "scout",
                "node_count": 3,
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
                "node_id": "tb-x704v",
                "node_count": 1,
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
        self.assertIn("NODE <b>scout</b> · FLEET <b>3 nodes</b>", res["html"])
        self.assertIn("NODE <b>tb-x704v</b></div>", res["html"])

    def _init_fleet_rf_db(self, path):
        conn = sqlite3.connect(path)
        conn.executescript(
            """
            CREATE TABLE wifi (
                bssid TEXT,
                ssid TEXT,
                chan INTEGER,
                mhz INTEGER,
                rssi INTEGER,
                cipher TEXT,
                vendor TEXT,
                first REAL,
                last REAL,
                node_id TEXT NOT NULL DEFAULT 'tb-x704v',
                PRIMARY KEY(node_id, bssid)
            );
            CREATE INDEX idx_wifi_last ON wifi(last);
            CREATE INDEX idx_wifi_node_last ON wifi(node_id, last);
            CREATE TABLE notes (
                key TEXT PRIMARY KEY,
                txt TEXT
            );
            CREATE TABLE rssi_hist (
                ts REAL,
                key TEXT,
                rssi INTEGER,
                node_id TEXT NOT NULL DEFAULT 'tb-x704v'
            );
            CREATE TABLE events (
                ts REAL,
                src TEXT,
                kind TEXT,
                data TEXT,
                node_id TEXT NOT NULL DEFAULT 'tb-x704v'
            );
            """
        )
        conn.commit()
        return conn

    def test_atlas_deduplicates_two_and_three_node_overlapping_fleets_without_eviction(self):
        now = time.time()
        for num_nodes in (2, 3):
            db_path = os.path.join(self.tmpdir.name, f"fleet_{num_nodes}.db")
            nodes = [f"node-{k}" for k in range(num_nodes)]
            conn = self._init_fleet_rf_db(db_path)
            try:
                for idx in range(24):
                    bssid = f"aa:bb:cc:dd:ee:{idx:02x}"
                    for n_i, nid in enumerate(nodes):
                        # Highest node index has the freshest observation and strongest RSSI.
                        last_ts = now - idx * 10 - (num_nodes - 1 - n_i)
                        first_ts = last_ts - 600
                        conn.execute(
                            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last, node_id) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (bssid, f"AP-{idx:02d}-{nid}", 6, 2437, -70 + n_i * 5, "WPA2", "V", first_ts, last_ts, nid),
                        )
                conn.commit()
            finally:
                conn.close()

            with mock.patch.object(deck_server, "RFDB", db_path):
                rows = deck_server.atlas(n=24)

            self.assertEqual(len(rows), 24)
            bssids = [r["bssid"].lower() for r in rows]
            self.assertEqual(len(set(bssids)), 24)
            freshest_node = nodes[-1]
            for idx, row in enumerate(rows):
                self.assertEqual(row["bssid"], f"aa:bb:cc:dd:ee:{idx:02x}")
                self.assertEqual(row["node_id"], freshest_node)
                self.assertEqual(row["node_count"], num_nodes)
                self.assertEqual(row["ssid"], f"AP-{idx:02d}-{freshest_node}")

    def test_atlas_deduplicates_mixed_case_bssids_and_scopes_node_id_queries(self):
        now = time.time()
        db_path = os.path.join(self.tmpdir.name, "fleet_mixed_case.db")
        conn = self._init_fleet_rf_db(db_path)
        try:
            # Mixed-case BSSID across two nodes: lowercase on scout is fresher than uppercase on tb-x704v.
            conn.executemany(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last, node_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("AA:BB:CC:DD:EE:00", "UpperAP", 1, 2412, -66, "WPA2", "V", now - 600, now - 20, "tb-x704v"),
                    ("aa:bb:cc:dd:ee:00", "LowerAP", 6, 2437, -51, "WPA3", "V", now - 500, now - 5, "scout"),
                    # Equal-timestamp tie-breaker: bssid DESC prefers lowercase 'aa:...' over uppercase 'AA:...'.
                    ("AA:BB:CC:DD:EE:01", "TieUpper", 11, 2462, -62, "WPA2", "V", now - 400, now - 30, "tb-x704v"),
                    ("aa:bb:cc:dd:ee:01", "TieLower", 11, 2462, -59, "WPA2", "V", now - 400, now - 30, "scout"),
                    # Node-only AP on tb-x704v.
                    ("11:22:33:44:55:66", "LocalOnly", 36, 5180, -48, "WPA3", "V", now - 300, now - 10, "tb-x704v"),
                ],
            )
            conn.executemany(
                "INSERT INTO rssi_hist (ts, key, rssi, node_id) VALUES (?, ?, ?, ?)",
                [
                    (now - 25, "w:aa:bb:cc:dd:ee:00", -65, "tb-x704v"),
                    (now - 15, "w:aa:bb:cc:dd:ee:00", -64, "tb-x704v"),
                    (now - 5, "w:aa:bb:cc:dd:ee:00", -51, "scout"),
                ],
            )
            conn.executemany(
                "INSERT INTO events (ts, src, kind, data, node_id) VALUES (?, ?, ?, ?, ?)",
                [
                    (now - 25, "wifi", "NEW_BSSID", "AA:BB:CC:DD:EE:00 UpperAP", "tb-x704v"),
                    (now - 15, "wifi", "NEW_BSSID", "aa:bb:cc:dd:ee:00", "tb-x704v"),
                    (now - 5, "wifi", "NEW_BSSID", "aa:bb:cc:dd:ee:00 LowerAP", "scout"),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        with mock.patch.object(deck_server, "RFDB", db_path):
            combined = deck_server.atlas(n=24)
            scout_only = deck_server.atlas(n=24, node_id="scout")

        self.assertEqual(len(combined), 3)
        by_bssid = {r["bssid"].lower(): r for r in combined}
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:00"]["bssid"], "aa:bb:cc:dd:ee:00")
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:00"]["node_id"], "scout")
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:00"]["node_count"], 2)
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:00"]["hist_n"], 3)
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:00"]["sight_n"], 3)
        # Equal timestamp tie-breaker orders by bssid DESC ('a' > 'A' in ASCII).
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:01"]["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(by_bssid["aa:bb:cc:dd:ee:01"]["node_count"], 2)

        # Single-node filter returns only scout's BSSIDs with node-scoped hist_n and sight_n.
        self.assertEqual(len(scout_only), 2)
        self.assertEqual({r["bssid"] for r in scout_only}, {"aa:bb:cc:dd:ee:00", "aa:bb:cc:dd:ee:01"})
        scout_by_bssid = {r["bssid"]: r for r in scout_only}
        self.assertEqual(scout_by_bssid["aa:bb:cc:dd:ee:00"]["node_id"], "scout")
        self.assertEqual(scout_by_bssid["aa:bb:cc:dd:ee:00"]["node_count"], 1)
        self.assertEqual(scout_by_bssid["aa:bb:cc:dd:ee:00"]["hist_n"], 1)
        self.assertEqual(scout_by_bssid["aa:bb:cc:dd:ee:00"]["sight_n"], 1)

    def test_atlas_legacy_schema_deduplicates_case_variants_and_handles_node_filter(self):
        now = time.time()
        conn = _init_rf_db(self.db_path)
        try:
            conn.executemany(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, first, last) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    ("AA:BB:CC:DD:EE:00", "LegacyUpper", 1, 2412, -70, now - 600, now - 20),
                    ("aa:bb:cc:dd:ee:00", "LegacyLower", 6, 2437, -50, now - 500, now - 5),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        local_nid = deck_server.get_local_node_id()
        with mock.patch.object(deck_server, "RFDB", self.db_path):
            rows_all = deck_server.atlas(n=24)
            rows_local = deck_server.atlas(n=24, node_id=local_nid)
            rows_other = deck_server.atlas(n=24, node_id="remote-scout")

        self.assertEqual(len(rows_all), 1)
        self.assertEqual(rows_all[0]["bssid"], "aa:bb:cc:dd:ee:00")
        self.assertEqual(rows_all[0]["node_id"], local_nid)
        self.assertEqual(rows_all[0]["node_count"], 1)
        self.assertEqual(len(rows_local), 1)
        self.assertEqual(rows_local[0]["node_id"], local_nid)
        self.assertEqual(rows_other, [])


if __name__ == "__main__":
    unittest.main()
