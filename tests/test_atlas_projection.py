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

    def test_atlas_normalizes_mixed_case_bssid_sums_hist_and_clamps_negative_dwell(self):
        now = time.time()
        conn = _init_rf_db(self.db_path)
        try:
            conn.executemany(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, first, last) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    ("AA:BB:CC:DD:EE:10", "OfficeAP", 6, 2437, -48, now - 600, now - 60),
                    ("11:22:33:44:55:AA", "ClockSkewAP", 11, 2462, -62, now, now - 300),
                ],
            )
            conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:10", "HQ Access Point"))
            conn.executemany(
                "INSERT INTO rssi_hist (ts, key, rssi) VALUES (?, ?, ?)",
                [
                    (now - 50, "w:aa:bb:cc:dd:ee:10", -49),
                    (now - 40, "w:aa:bb:cc:dd:ee:10", -48),
                    (now - 30, "w:AA:BB:CC:DD:EE:10", -47),
                    (now - 20, "w:AA:BB:CC:DD:EE:10", -48),
                    (now - 10, "W:Aa:Bb:Cc:Dd:Ee:10", -46),
                ],
            )
            conn.executemany(
                "INSERT INTO events (ts, src, kind, data) VALUES (?, ?, ?, ?)",
                [
                    (now - 500, "wifi", "NEW_BSSID", "aa:bb:cc:dd:ee:10"),
                    (now - 100, "watchdog", "NEW_BSSID", "AA:BB:CC:DD:EE:10 OfficeAP"),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        with mock.patch.object(deck_server, "RFDB", self.db_path):
            rows = deck_server.atlas(n=24)

        by_bssid = {r["bssid"]: r for r in rows}
        self.assertIn("aa:bb:cc:dd:ee:10", by_bssid)
        self.assertIn("11:22:33:44:55:aa", by_bssid)

        office = by_bssid["aa:bb:cc:dd:ee:10"]
        self.assertEqual(office["oui"], "AA:BB:CC")
        self.assertEqual(office["hist_n"], 5)
        self.assertEqual(office["sight_n"], 2)
        self.assertEqual(office["label"], "HQ Access Point")
        self.assertEqual(office["dwell_s"], 540)

        skew = by_bssid["11:22:33:44:55:aa"]
        self.assertEqual(skew["dwell_s"], 0)

    def test_do_action_and_fleet_ingest_canonicalize_wifi_keys_and_preserve_non_wifi(self):
        self.assertEqual(deck_server.normalize_wifi_bssid("  AA:BB:CC:DD:EE:FF  "), "aa:bb:cc:dd:ee:ff")
        self.assertEqual(deck_server.normalize_wifi_key("  w: AA:BB:CC:DD:EE:FF "), "w:aa:bb:cc:dd:ee:ff")
        self.assertEqual(deck_server.normalize_wifi_key("W:AA:BB:CC:DD:EE:FF"), "w:aa:bb:cc:dd:ee:ff")
        self.assertEqual(deck_server.normalize_wifi_key("L:42:5110"), "L:42:5110")
        self.assertEqual(deck_server.normalize_wifi_key("c:42"), "c:42")

        now = time.time()
        conn = sqlite3.connect(self.db_path)
        conn.executescript(
            """
            CREATE TABLE wifi (bssid TEXT PRIMARY KEY, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER,
                               cipher TEXT, vendor TEXT, first REAL, last REAL);
            CREATE TABLE notes (key TEXT PRIMARY KEY, txt TEXT);
            CREATE TABLE watch (key TEXT PRIMARY KEY, ts REAL);
            CREATE TABLE rssi_hist (key TEXT, ts REAL, v REAL);
            CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT);
            CREATE TABLE cells (ts REAL, sim TEXT, data TEXT);
            CREATE TABLE gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL);
            CREATE TABLE ring_manifest (path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL);
            """
        )
        # Seed legacy uppercase duplicates in notes and watch.
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("w:AA:BB:CC:DD:EE:99", "legacy note"))
        conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", ("w:AA:BB:CC:DD:EE:99", now - 100))
        conn.commit()
        conn.close()

        tok = "test-canon-token-0123456789"
        with mock.patch.object(deck_server, "RFDB", self.db_path), \
             mock.patch.object(deck_server, "AUTH_TOKEN", tok):
            # note_set on uppercase w: key replaces legacy uppercase row with canonical lowercase key.
            self.assertEqual(
                deck_server.do_action(
                    {"action": "note_set", "key": "w:AA:BB:CC:DD:EE:99", "txt": "canonical note"},
                    auth_token=tok,
                ),
                {"ok": True},
            )
            # watch_add on uppercase w: key replaces legacy uppercase row with canonical lowercase key.
            self.assertEqual(
                deck_server.do_action(
                    {"action": "watch_add", "key": "w:AA:BB:CC:DD:EE:99"},
                    auth_token=tok,
                ),
                {"ok": True},
            )
            # Non-Wi-Fi keys keep their exact case.
            self.assertEqual(
                deck_server.do_action(
                    {"action": "note_set", "key": "L:42:5110", "txt": "LTE sector"},
                    auth_token=tok,
                ),
                {"ok": True},
            )
            self.assertEqual(
                deck_server.do_action(
                    {"action": "watch_add", "key": "L:42:5110"},
                    auth_token=tok,
                ),
                {"ok": True},
            )

            with sqlite3.connect(self.db_path) as chk:
                self.assertEqual(
                    chk.execute("SELECT key, txt FROM notes ORDER BY key").fetchall(),
                    [("L:42:5110", "LTE sector"), ("w:aa:bb:cc:dd:ee:99", "canonical note")],
                )
                self.assertEqual(
                    chk.execute("SELECT key FROM watch ORDER BY key").fetchall(),
                    [("L:42:5110",), ("w:aa:bb:cc:dd:ee:99",)],
                )

            # Deleting via uppercase w: key clears canonical row and any case variants.
            self.assertEqual(
                deck_server.do_action(
                    {"action": "note_set", "key": "w:AA:BB:CC:DD:EE:99", "txt": ""},
                    auth_token=tok,
                ),
                {"ok": True},
            )
            self.assertEqual(
                deck_server.do_action(
                    {"action": "watch_del", "key": "w:AA:BB:CC:DD:EE:99"},
                    auth_token=tok,
                ),
                {"ok": True},
            )
            with sqlite3.connect(self.db_path) as chk:
                self.assertEqual(
                    chk.execute("SELECT key FROM notes ORDER BY key").fetchall(),
                    [("L:42:5110",)],
                )
                self.assertEqual(
                    chk.execute("SELECT key FROM watch ORDER BY key").fetchall(),
                    [("L:42:5110",)],
                )

            # Fleet ingestion canonicalizes uppercase w: rssi_hist keys while preserving non-Wi-Fi keys.
            res = deck_server.fleet_ingest(
                {
                    "node_id": "sensor-alpha",
                    "ts": now,
                    "rssi_hist": [
                        {"key": "w:AA:BB:CC:DD:EE:77", "ts": now - 5, "v": -58.0},
                        {"key": "L:42:5110", "ts": now - 5, "v": -92.0},
                    ],
                },
                now=now,
            )
            self.assertTrue(res["ok"])
            with sqlite3.connect(self.db_path) as chk:
                keys = [r[0] for r in chk.execute("SELECT key FROM rssi_hist ORDER BY key").fetchall()]
                self.assertEqual(keys, ["L:42:5110", "w:aa:bb:cc:dd:ee:77"])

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
        m_draw = re.search(r"function drawFP\(\)\{.*?\n\}\)\.catch\(function\(\)\{\}\)\}", html, re.S)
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
                "  fetch: function() { return Promise.resolve({ json: function() { return Promise.resolve(rows); } }); }",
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
