#!/usr/bin/env python3
"""Unit tests for PRES ledger duration formatting and operator note tracking."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_pres_db(db_path, include_notes_table=True):
    conn = sqlite3.connect(db_path)
    if include_notes_table:
        conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.commit()
    conn.close()


def _seed_contact(conn, key, now, last_ago_s, samples=6, bssid=None, ssid=None):
    for idx in range(samples):
        ts = now - last_ago_s - (samples - 1 - idx) * 60
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", (key, ts, -58.0 - idx))
    if bssid is not None:
        conn.execute(
            "INSERT OR REPLACE INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, 6, 2437, -60, 'WPA2', 'TestVendor', ?, ?)",
            (bssid, ssid or "", now - 3600, now - last_ago_s),
        )


def _extract_js_functions():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        html = fh.read()
    fmtdur_defs = re.findall(r"function fmtDur\(", html)
    if len(fmtdur_defs) != 1:
        raise AssertionError(f"Expected exactly 1 function fmtDur declaration in deck/index.html, found {len(fmtdur_defs)}")
    esc_m = re.search(r"function esc\(s\)\{[^\n]+\}", html)
    fmtdur_m = re.search(r"function fmtDur\(sec\)\{[\s\S]*?\nfunction ago\(ts\)\{[^\n]+\}", html)
    ledger_m = re.search(r"function drawPresLedger\(\)\{[\s\S]*?\n\}", html)
    if not (esc_m and fmtdur_m and ledger_m):
        raise AssertionError("Failed to extract esc/fmtDur/ago/drawPresLedger from deck/index.html")
    return "\n".join([esc_m.group(0), fmtdur_m.group(0), ledger_m.group(0)])


class TestPresLedgerBackend(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_pres_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_rfdb = deck_server.RFDB
        deck_server.RFDB = self.db_path

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_zero_notes_reports_unlabeled_and_preserves_fallback_labels(self):
        _init_pres_db(self.db_path, include_notes_table=True)
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        _seed_contact(conn, "w:aa:bb:cc:dd:ee:01", now, 45, bssid="aa:bb:cc:dd:ee:01", ssid="HomeNet")
        _seed_contact(conn, "w:aa:bb:cc:dd:ee:02", now, 0, bssid="aa:bb:cc:dd:ee:02", ssid="")
        _seed_contact(conn, "b:11:22:33:44:55:66", now, 120)
        conn.commit()
        conn.close()

        bundle = deck_server.insights_bundle()
        contacts = bundle["contacts"]
        self.assertEqual(len(contacts), 3)

        c1 = contacts["w:aa:bb:cc:dd:ee:01"]
        self.assertEqual(c1["note"], "")
        self.assertIs(c1["labeled"], False)
        self.assertEqual(c1["label"], "HomeNet")
        self.assertGreaterEqual(c1["last_ago"], 44)
        self.assertLessEqual(c1["last_ago"], 50)

        c2 = contacts["w:aa:bb:cc:dd:ee:02"]
        self.assertEqual(c2["note"], "")
        self.assertIs(c2["labeled"], False)
        self.assertEqual(c2["label"], "<hidden>")

        c3 = contacts["b:11:22:33:44:55:66"]
        self.assertEqual(c3["note"], "")
        self.assertIs(c3["labeled"], False)
        self.assertEqual(c3["label"], "b:11:22:33:44:55")

    def test_operator_notes_trimmed_and_whitespace_ignored(self):
        _init_pres_db(self.db_path, include_notes_table=True)
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        _seed_contact(conn, "w:aa:bb:cc:dd:ee:01", now, 30, bssid="aa:bb:cc:dd:ee:01", ssid="HomeNet")
        _seed_contact(conn, "w:aa:bb:cc:dd:ee:02", now, 90, bssid="aa:bb:cc:dd:ee:02", ssid="OfficeWiFi")
        _seed_contact(conn, "w:aa:bb:cc:dd:ee:03", now, 180, bssid="aa:bb:cc:dd:ee:03", ssid="GuestAP")
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:01", "  Front Gate  \n"))
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:02", "   \t  "))
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:03", None))
        conn.commit()
        conn.close()

        bundle = deck_server.insights_bundle()
        contacts = bundle["contacts"]

        c1 = contacts["w:aa:bb:cc:dd:ee:01"]
        self.assertEqual(c1["note"], "Front Gate")
        self.assertIs(c1["labeled"], True)
        self.assertEqual(c1["label"], "Front Gate")

        c2 = contacts["w:aa:bb:cc:dd:ee:02"]
        self.assertEqual(c2["note"], "")
        self.assertIs(c2["labeled"], False)
        self.assertEqual(c2["label"], "OfficeWiFi")

        c3 = contacts["w:aa:bb:cc:dd:ee:03"]
        self.assertEqual(c3["note"], "")
        self.assertIs(c3["labeled"], False)
        self.assertEqual(c3["label"], "GuestAP")

    def test_missing_notes_table_falls_back_gracefully(self):
        _init_pres_db(self.db_path, include_notes_table=False)
        now = time.time()
        conn = sqlite3.connect(self.db_path)
        _seed_contact(conn, "w:aa:bb:cc:dd:ee:01", now, 15, bssid="aa:bb:cc:dd:ee:01", ssid="LegacyAP")
        conn.commit()
        conn.close()

        bundle = deck_server.insights_bundle()
        c1 = bundle["contacts"]["w:aa:bb:cc:dd:ee:01"]
        self.assertEqual(c1["note"], "")
        self.assertIs(c1["labeled"], False)
        self.assertEqual(c1["label"], "LegacyAP")


class TestPresLedgerFrontend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.js_code = _extract_js_functions()

    def _run_node(self, script):
        proc = subprocess.run(
            ["node", "-e", script],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    def test_fmt_dur_and_ago_formatting(self):
        script = (
            "var NOW = 1770000000000;\n"
            + self.js_code
            + "\nconsole.log(JSON.stringify({"
            "d0: fmtDur(0),"
            "d45: fmtDur(45),"
            "d120: fmtDur(120),"
            "d7200: fmtDur(7200),"
            "d200000: fmtDur(200000),"
            "dneg: fmtDur(-12),"
            "dnull: fmtDur(null),"
            "dundef: fmtDur(undefined),"
            "dnan: fmtDur(NaN),"
            "dempty: fmtDur(''),"
            "agoMissing: ago(0),"
            "agoNull: ago(null),"
            "ago45: ago(NOW/1000 - 45)"
            "}));"
        )
        res = self._run_node(script)
        self.assertEqual(res["d0"], "0s")
        self.assertEqual(res["d45"], "45s")
        self.assertEqual(res["d120"], "2m")
        self.assertEqual(res["d7200"], "2.0h")
        self.assertEqual(res["d200000"], "2d")
        self.assertEqual(res["dneg"], "0s")
        self.assertEqual(res["dnull"], "-")
        self.assertEqual(res["dundef"], "-")
        self.assertEqual(res["dnan"], "-")
        self.assertEqual(res["dempty"], "-")
        self.assertEqual(res["agoMissing"], "-")
        self.assertEqual(res["agoNull"], "-")
        self.assertEqual(res["ago45"], "45s")

    def test_draw_pres_ledger_counts_only_labeled_and_formats_last_ago(self):
        script = (
            "var NOW = 1770000000000;\n"
            "var _LAST_FETCH = {};\n"
            "var els = { presLedger: { innerHTML: '' }, presLedgerMeta: { textContent: '' } };\n"
            "function $(id) { return els[id] || null; }\n"
            "var window = { INS: { contacts: {\n"
            "  'w:aa:bb:cc:dd:ee:01': { n: 20, dwell_h: 2, last_ago: 0, label: 'Front Gate', note: 'Front Gate', labeled: true },\n"
            "  'w:aa:bb:cc:dd:ee:02': { n: 15, dwell_h: 1, last_ago: 45, label: 'HomeNet', note: '', labeled: false },\n"
            "  'w:aa:bb:cc:dd:ee:03': { n: 10, dwell_h: 3, last_ago: 120, label: 'StaleCacheAP' }\n"
            "} } };\n"
            + self.js_code
            + "\ndrawPresLedger();\n"
            "console.log(JSON.stringify({ html: els.presLedger.innerHTML, meta: els.presLedgerMeta.textContent }));"
        )
        res = self._run_node(script)
        html = res["html"]
        self.assertEqual(res["meta"], "3 tracked · 1 labeled")
        self.assertIn("TRACKED <b>3</b> · LABELED <b>1</b>", html)
        self.assertIn("last 0s", html)
        self.assertIn("last 45s", html)
        self.assertIn("last 2m", html)
        self.assertNotIn("20440d", html)
        self.assertEqual(html.count(">LABELED<"), 1)
        self.assertEqual(html.count(">--<"), 2)
        self.assertIn("Front Gate", html)
        self.assertIn("HomeNet", html)
        self.assertIn("StaleCacheAP", html)


if __name__ == "__main__":
    unittest.main()
