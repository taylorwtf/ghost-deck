#!/usr/bin/env python3
"""Regression tests for contact notes and epoch timestamp rendering in the Presence Ledger."""

import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _seed_rssi(conn, key, last_ts, count=6, step=10, rssi=-60):
    for i in range(count):
        ts = last_ts - (count - 1 - i) * step
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, ts, rssi))


def _extract_js_function(html_text, func_name):
    pattern = r"function\s+" + re.escape(func_name) + r"\s*\([^)]*\)\s*\{"
    match = re.search(pattern, html_text)
    if not match:
        raise AssertionError(f"Could not find function {func_name} in index.html")
    start = match.start()
    brace_start = html_text.index("{", start)
    depth = 0
    for idx in range(brace_start, len(html_text)):
        ch = html_text[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return html_text[start : idx + 1]
    raise AssertionError(f"Unclosed function body for {func_name}")


class TestInsightsBundleNotesAndTimestamps(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_pres_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_rfdb = deck_server.RFDB
        deck_server.RFDB = self.db_path

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb

    def _create_base_tables(self, include_notes=True):
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE rssi_hist (key TEXT, ts REAL, v REAL)")
        conn.execute(
            "CREATE TABLE wifi "
            "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, "
            "cipher TEXT, vendor TEXT, first REAL, last REAL)"
        )
        if include_notes:
            conn.execute("CREATE TABLE notes (key TEXT PRIMARY KEY, txt TEXT)")
        return conn

    def test_empty_notes_whitespace_notes_saved_notes_and_zero_age(self):
        fixed_now = 1750000000.0
        conn = self._create_base_tables(include_notes=True)
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, 6, 2437, -55, 'WPA2', 'Vendor', ?, ?)",
            ("aa:bb:cc:dd:ee:01", "CafeWifi", fixed_now - 300, fixed_now),
        )
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, 1, 2412, -62, 'WPA2', 'Vendor', ?, ?)",
            ("aa:bb:cc:dd:ee:02", "OfficeAP", fixed_now - 600, fixed_now - 45),
        )
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, 11, 2462, -70, 'WPA2', 'Vendor', ?, ?)",
            ("aa:bb:cc:dd:ee:03", "LobbyAP", fixed_now - 1800, fixed_now - 1200),
        )

        # Contact 1: no note, seen at fixed_now (0s age)
        _seed_rssi(conn, "w:aa:bb:cc:dd:ee:01", fixed_now)
        # Contact 2: whitespace-only note, seen 45s ago
        _seed_rssi(conn, "w:aa:bb:cc:dd:ee:02", fixed_now - 45)
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:02", "   \t\n  "))
        # Contact 3: saved note with surrounding spaces, seen 1200s ago
        _seed_rssi(conn, "w:aa:bb:cc:dd:ee:03", fixed_now - 1200)
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:03", "  Front Desk  "))
        # Contact 4: non-wifi key with no note
        _seed_rssi(conn, "b:11:22:33:44:55:66", fixed_now - 10)
        conn.commit()
        conn.close()

        with mock.patch.object(deck_server.time, "time", return_value=fixed_now):
            bundle = deck_server.insights_bundle()

        self.assertEqual(bundle["now"], fixed_now)
        contacts = bundle["contacts"]

        c1 = contacts["w:aa:bb:cc:dd:ee:01"]
        self.assertEqual(c1["note"], "")
        self.assertEqual(c1["label"], "CafeWifi")
        self.assertEqual(c1["last_ago"], 0)
        self.assertEqual(c1["last_ts"], int(fixed_now))

        c2 = contacts["w:aa:bb:cc:dd:ee:02"]
        self.assertEqual(c2["note"], "")
        self.assertEqual(c2["label"], "OfficeAP")
        self.assertEqual(c2["last_ago"], 45)
        self.assertEqual(c2["last_ts"], int(fixed_now - 45))

        c3 = contacts["w:aa:bb:cc:dd:ee:03"]
        self.assertEqual(c3["note"], "Front Desk")
        self.assertEqual(c3["label"], "Front Desk")
        self.assertEqual(c3["last_ago"], 1200)
        self.assertEqual(c3["last_ts"], int(fixed_now - 1200))

        c4 = contacts["b:11:22:33:44:55:66"]
        self.assertEqual(c4["note"], "")
        self.assertEqual(c4["label"], "b:11:22:33:44:55")
        self.assertEqual(c4["last_ago"], 10)
        self.assertEqual(c4["last_ts"], int(fixed_now - 10))

    def test_missing_notes_table_does_not_fail(self):
        fixed_now = 1750000000.0
        conn = self._create_base_tables(include_notes=False)
        _seed_rssi(conn, "w:aa:bb:cc:dd:ee:99", fixed_now)
        conn.commit()
        conn.close()

        with mock.patch.object(deck_server.time, "time", return_value=fixed_now):
            bundle = deck_server.insights_bundle()

        c = bundle["contacts"]["w:aa:bb:cc:dd:ee:99"]
        self.assertEqual(c["note"], "")
        self.assertEqual(c["last_ago"], 0)
        self.assertEqual(c["last_ts"], int(fixed_now))


class TestDrawPresLedgerES5(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            cls.html_text = fh.read()
        cls.esc_src = _extract_js_function(cls.html_text, "esc")
        cls.fmtdur_src = _extract_js_function(cls.html_text, "fmtDur")
        cls.ago_src = _extract_js_function(cls.html_text, "ago")
        cls.draw_src = _extract_js_function(cls.html_text, "drawPresLedger")

    def _run_draw_pres_ledger(self, ins_payload, now_ms):
        script = "\n".join(
            [
                "var _LAST_FETCH = {};",
                "var elems = { presLedger: { innerHTML: '' }, presLedgerMeta: { textContent: '' } };",
                "function $(id) { return elems[id] || null; }",
                f"var NOW = {json.dumps(now_ms)};",
                f"var window = {{ INS: {json.dumps(ins_payload)} }};",
                self.esc_src,
                self.fmtdur_src,
                self.ago_src,
                self.draw_src,
                "drawPresLedger();",
                "console.log(JSON.stringify({ html: elems.presLedger.innerHTML, meta: elems.presLedgerMeta.textContent }));",
            ]
        )
        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    def test_draw_pres_ledger_uses_es5_syntax(self):
        self.assertNotRegex(self.draw_src, r"\b(let|const)\b")
        self.assertNotIn("=>", self.draw_src)
        self.assertNotIn("`", self.draw_src)

    def test_live_payload_formats_ages_and_badges_only_noted_contacts(self):
        now_s = 1750000000
        ins = {
            "now": now_s,
            "contacts": {
                "w:aa:bb:cc:dd:ee:01": {
                    "n": 30,
                    "dwell_h": 2,
                    "last_ago": 0,
                    "last_ts": now_s,
                    "label": "CafeWifi",
                    "note": "",
                },
                "w:aa:bb:cc:dd:ee:02": {
                    "n": 20,
                    "dwell_h": 3,
                    "last_ago": 45,
                    "last_ts": now_s - 45,
                    "label": "OfficeAP",
                    "note": "   ",
                },
                "w:aa:bb:cc:dd:ee:03": {
                    "n": 10,
                    "dwell_h": 4,
                    "last_ago": 1200,
                    "last_ts": now_s - 1200,
                    "label": "Front Desk",
                    "note": "Front Desk",
                },
            },
        }
        res = self._run_draw_pres_ledger(ins, now_s * 1000)
        html = res["html"]
        self.assertEqual(res["meta"], "3 tracked · 1 labeled")
        self.assertIn("TRACKED <b>3</b> · LABELED <b>1</b>", html)
        self.assertIn("last 0s", html)
        self.assertIn("last 45s", html)
        self.assertIn("last 20m", html)
        self.assertNotIn("last -<", html)
        self.assertNotIn("20805d", html)
        self.assertEqual(html.count(">LABELED<"), 1)
        self.assertEqual(html.count(">--<"), 2)

    def test_cached_payload_without_last_ts_or_note_falls_back_cleanly(self):
        now_s = 1750000000
        ins = {
            "contacts": {
                "w:aa:bb:cc:dd:ee:01": {
                    "n": 15,
                    "dwell_h": 1,
                    "last_ago": 0,
                    "label": "CafeWifi",
                },
                "w:aa:bb:cc:dd:ee:02": {
                    "n": 12,
                    "dwell_h": 2,
                    "last_ago": 45,
                    "label": "OfficeAP",
                },
                "w:aa:bb:cc:dd:ee:03": {
                    "n": 8,
                    "dwell_h": 5,
                    "last_ago": 1200,
                    "label": "LobbyAP",
                },
            },
        }
        res = self._run_draw_pres_ledger(ins, now_s * 1000)
        html = res["html"]
        self.assertEqual(res["meta"], "3 tracked · 0 labeled")
        self.assertIn("last 0s", html)
        self.assertIn("last 45s", html)
        self.assertIn("last 20m", html)
        self.assertEqual(html.count(">LABELED<"), 0)
        self.assertEqual(html.count(">--<"), 3)


if __name__ == "__main__":
    unittest.main()
