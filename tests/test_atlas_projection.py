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

    def test_index_html_removes_probe_only_from_device_fingerprints(self):
        html = INDEX_HTML.read_text(encoding="utf-8")

        # Subtitle and unused CSS rules.
        self.assertIn('<span class="r" id="fpMeta">recent bss ledger</span>', html)
        self.assertNotIn("bss ledger + probe-only macs", html)
        self.assertNotIn(".fp-badge", html)
        self.assertNotIn(".fp-card.probe", html)
        self.assertNotIn("PROBE-ONLY", html)

        # Extract deckFetchJson(), fmtDwell(), and drawFP() and execute drawFP() in Node.js (strict ES5).
        m_helper = re.search(r"var _INFLIGHT_FETCH=\{\};[\s\S]*?\nvar _HUD_SVG_NS=", html)
        m_dwell = re.search(r"function fmtDwell\(s\)\{[^\n]+\}", html)
        m_draw = re.search(r"function _fpErr\(err\)\{[\s\S]*?function drawFP\(\)\{[\s\S]*?\n\}\nsetInterval\(", html)
        self.assertIsNotNone(m_helper, "deckFetchJson() not found in deck/index.html")
        self.assertIsNotNone(m_dwell, "fmtDwell() not found in deck/index.html")
        self.assertIsNotNone(m_draw, "drawFP() not found in deck/index.html")

        helper_src = m_helper.group(0)[: -len("\nvar _HUD_SVG_NS=")]
        draw_src = m_draw.group(0)[: -len("\nsetInterval(")]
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
                "vm.runInNewContext(" + json.dumps(helper_src + "\n" + m_dwell.group(0) + "\n" + draw_src + "\ndrawFP();") + ", ctx);",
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
