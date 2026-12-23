#!/usr/bin/env python3
"""Unit tests for PRES ledger duration formatting and operator note tracking."""

from html.parser import HTMLParser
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


def _extract_fm_function():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        html = fh.read()
    m = re.search(r"function fm\(\)\{[\s\S]*?\nsetTimeout\(", html)
    if not m:
        raise AssertionError("Failed to extract fm() from deck/index.html")
    return m.group(0)[: -len("\nsetTimeout(")]


def _extract_open_report_function():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        html = fh.read()
    m = re.search(r"function openReport\(\)\{[\s\S]*?\$\(\"rep\"\)\.style\.display=\"block\";\}", html)
    if not m:
        raise AssertionError("Failed to extract openReport() from deck/index.html")
    return m.group(0)


def _extract_pres_and_pal_functions():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        html = fh.read()
    esc_m = re.search(r"function esc\(s\)\{[^\n]+\}", html)
    pal_m = re.search(
        r"var PCMD=\[[^\n]+\];\nfunction palList\(q\)\{[\s\S]*?\$\(\"palL\"\)\.onclick=function\(ev\)\{[\s\S]*?\};",
        html,
    )
    pres_m = re.search(r"function loadPres\(\)\{[\s\S]*?\n// ================= W4", html)
    if not (esc_m and pal_m and pres_m):
        raise AssertionError("Failed to extract esc/palList/loadPres from deck/index.html")
    pres_code = pres_m.group(0)[: -len("\n// ================= W4")]
    return "\n".join([esc_m.group(0), pal_m.group(0), pres_code])


class _TagAndDataKParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags = []
        self.data_k = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag.lower())
        for k, v in attrs:
            if k == "data-k":
                self.data_k.append(v)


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

    def test_no_duplicate_pres_null_clobber(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertIsNone(
            re.search(r"\bvar\s+PRES\s*=\s*null\b", html),
            "deck/index.html must not redeclare `var PRES=null` after loadCache()",
        )
        self.assertIsNotNone(re.search(r"\bPRES=0\b", html))
        self.assertIsNotNone(re.search(r"PRES=c\.PRES\|\|0", html))

    def test_fm_guards_http_errors_and_renders_on_meta_200(self):
        fm_code = _extract_fm_function()
        script = (
            "var _LAST_FETCH = {};\n"
            "var WATCH = { 'w:existing': 1 };\n"
            "var OCC = { wifi: 3 };\n"
            "var PRES = 7;\n"
            "var HISTS = { 'w:existing': [[1, -50]] };\n"
            "var HISTS_REV = 2;\n"
            "var DRAWK = null;\n"
            "var VIEW = 'hud';\n"
            "var M = { state: {} };\n"
            "var renderCalls = 0;\n"
            "function render() { renderCalls++; }\n"
            "function drawFx2() {}\n"
            "function drawSigLab() {}\n"
            "function openDrawer() {}\n"
            "function $(id) { return null; }\n"
            "var responses = {};\n"
            "function fetch(url) { return Promise.resolve(responses[url]); }\n"
            + fm_code
            + "\n"
            "function snap() {\n"
            "  return { WATCH: Object.assign({}, WATCH), OCC: Object.assign({}, OCC), PRES: PRES, HISTS: JSON.parse(JSON.stringify(HISTS)), HISTS_REV: HISTS_REV, renderCalls: renderCalls };\n"
            "}\n"
            "function flush() { return new Promise(function(r) { setTimeout(r, 10); }); }\n"
            "(async function() {\n"
            "  var out = {};\n"
            "  responses = {\n"
            "    '/api/meta': { ok: false, status: 401, json: function() { return Promise.resolve({ error: 'unauthorized' }); } },\n"
            "    '/api/hists': { ok: false, status: 401, json: function() { return Promise.resolve({ error: 'unauthorized' }); } }\n"
            "  };\n"
            "  fm(); await flush(); out.after401 = snap();\n"
            "  responses = {\n"
            "    '/api/meta': { ok: false, status: 500, json: function() { return Promise.resolve({ error: 'server error' }); } },\n"
            "    '/api/hists': { ok: false, status: 500, json: function() { return Promise.resolve({ error: 'server error' }); } }\n"
            "  };\n"
            "  fm(); await flush(); out.after500 = snap();\n"
            "  responses = {\n"
            "    '/api/meta': { ok: true, status: 200, json: function() { return Promise.resolve(null); } },\n"
            "    '/api/hists': { ok: true, status: 200, json: function() { return Promise.resolve(null); } }\n"
            "  };\n"
            "  fm(); await flush(); out.afterNull = snap();\n"
            "  responses = {\n"
            "    '/api/meta': { ok: true, status: 200, json: function() { return Promise.resolve({ watch: ['w:aa:bb', 'b:11:22'], occ: { wifi: 5 }, presence_1h: 12 }); } },\n"
            "    '/api/hists': { ok: false, status: 500, json: function() { return Promise.resolve({ error: 'hists down' }); } }\n"
            "  };\n"
            "  fm(); await flush(); out.afterMeta200 = snap();\n"
            "  responses = {\n"
            "    '/api/meta': { ok: true, status: 200, json: function() { return Promise.resolve({ watch: [], occ: {}, presence_1h: 0 }); } },\n"
            "    '/api/hists': { ok: true, status: 200, json: function() { return Promise.resolve({ 'w:aa:bb': [[10, -60]] }); } }\n"
            "  };\n"
            "  fm(); await flush(); out.afterBoth200 = snap();\n"
            "  console.log(JSON.stringify(out));\n"
            "})();\n"
        )
        res = self._run_node(script)

        expected_initial = {
            "WATCH": {"w:existing": 1},
            "OCC": {"wifi": 3},
            "PRES": 7,
            "HISTS": {"w:existing": [[1, -50]]},
            "HISTS_REV": 2,
            "renderCalls": 0,
        }
        self.assertEqual(res["after401"], expected_initial)
        self.assertEqual(res["after500"], expected_initial)
        self.assertEqual(res["afterNull"], expected_initial)

        self.assertEqual(res["afterMeta200"]["WATCH"], {"w:aa:bb": 1, "b:11:22": 1})
        self.assertEqual(res["afterMeta200"]["OCC"], {"wifi": 5})
        self.assertEqual(res["afterMeta200"]["PRES"], 12)
        self.assertEqual(res["afterMeta200"]["HISTS"], {"w:existing": [[1, -50]]})
        self.assertEqual(res["afterMeta200"]["HISTS_REV"], 2)
        self.assertEqual(res["afterMeta200"]["renderCalls"], 1)

        self.assertEqual(res["afterBoth200"]["WATCH"], {})
        self.assertEqual(res["afterBoth200"]["OCC"], {})
        self.assertEqual(res["afterBoth200"]["PRES"], 0)
        self.assertEqual(res["afterBoth200"]["HISTS"], {"w:aa:bb": [[10, -60]]})
        self.assertEqual(res["afterBoth200"]["HISTS_REV"], 3)
        self.assertEqual(res["afterBoth200"]["renderCalls"], 3)

    def test_open_report_formats_watched_keys_and_none_fallback(self):
        report_code = _extract_open_report_function()
        script = (
            "var els = { repB: { textContent: '' }, rep: { style: { display: 'none' } } };\n"
            "function $(id) { return els[id] || null; }\n"
            "var INS = { contacts: {}, arrivals: [], approaching: [], receding: [] };\n"
            "var M = { state: { wifi: {} }, watchdog: { alerts: [] } };\n"
            "var OCC = { wifi: 2 };\n"
            "var F = null;\n"
            "var PRES = 4;\n"
            "var WATCH = { 'w:aa:bb': 1, 'b:11:22': 1 };\n"
            + report_code
            + "\n"
            "openReport();\n"
            "var populated = els.repB.textContent;\n"
            "var shown = els.rep.style.display;\n"
            "WATCH = {};\n"
            "PRES = 0;\n"
            "openReport();\n"
            "var empty = els.repB.textContent;\n"
            "console.log(JSON.stringify({ populated: populated, shown: shown, empty: empty }));\n"
        )
        res = self._run_node(script)
        self.assertEqual(res["shown"], "block")
        self.assertIn("presence_1h 4", res["populated"])
        self.assertIn("WATCHED: w:aa:bb, b:11:22", res["populated"])
        self.assertIn("presence_1h 0", res["empty"])
        self.assertIn("WATCHED: none", res["empty"])
        self.assertNotIn("presence_1h null", res["empty"])

    def test_load_pres_and_pal_list_escape_contact_keys_and_preserve_click_lookup(self):
        xss_key = 'w:"><img src=x onerror=alert(1)>'
        pres_pal_code = _extract_pres_and_pal_functions()
        script = (
            "var xssKey = " + json.dumps(xss_key) + ";\n"
            "var opened = [];\n"
            "function openDrawer(k) { opened.push(k); }\n"
            "function runCmd() {}\n"
            "function fetchINS() {}\n"
            "function trMark() { return ''; }\n"
            "var A11Y = { renderPresLegend: function() {}, densityStep: function() { return 1; } };\n"
            "var HISTS = {};\n"
            "var INS = { contacts: {} };\n"
            "INS.contacts[xssKey] = { label: 'EvilAP', close: -42, last_ago: 10, dwell_h: 1.5, slope: 0.2, hours: [1,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2] };\n"
            "function normContacts() { return [{ skey: xssKey, id: 'EvilAP', id2: 'aa:bb', freq: '2412 MHz' }]; }\n"
            "var els = {\n"
            "  presNow: { innerHTML: '', onclick: null },\n"
            "  presGrid: { innerHTML: '', onclick: null },\n"
            "  presCount: { textContent: '' },\n"
            "  palL: { innerHTML: '', onclick: null },\n"
            "  pal: { style: { display: 'block' } }\n"
            "};\n"
            "function $(id) { return els[id] || null; }\n"
            + pres_pal_code
            + "\n"
            "loadPres();\n"
            "palList('');\n"
            "function clickEl(container, decodedKey) {\n"
            "  var node = { parentNode: container, getAttribute: function(a) { return a === 'data-k' ? decodedKey : null; } };\n"
            "  container.onclick({ target: node });\n"
            "}\n"
            "clickEl(els.presNow, xssKey);\n"
            "clickEl(els.presGrid, xssKey);\n"
            "clickEl(els.palL, xssKey);\n"
            "console.log(JSON.stringify({\n"
            "  presNow: els.presNow.innerHTML,\n"
            "  presGrid: els.presGrid.innerHTML,\n"
            "  palL: els.palL.innerHTML,\n"
            "  opened: opened\n"
            "}));\n"
        )
        res = self._run_node(script)

        expected_escaped = "w:&quot;&gt;&lt;img src=x onerror=alert(1)&gt;"
        for name in ("presNow", "presGrid", "palL"):
            markup = res[name]
            self.assertIn('data-k="' + expected_escaped + '"', markup, f"{name} did not escape data-k")
            self.assertNotIn("<img", markup.lower(), f"{name} contains raw <img> markup")

            parser = _TagAndDataKParser()
            parser.feed(markup)
            self.assertNotIn("img", parser.tags, f"{name} parsed an injected <img> tag")
            self.assertEqual(parser.data_k, [xss_key], f"{name} decoded data-k mismatch")

        self.assertEqual(res["opened"], [xss_key, xss_key, xss_key])

    def test_all_data_k_attribute_writes_in_index_html_are_escaped(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        matches = re.findall(r'data-k="[^"]*"', html)
        self.assertGreaterEqual(len(matches), 3)
        for m in matches:
            self.assertIn(
                "esc(",
                m,
                f"Found unescaped data-k attribute interpolation in deck/index.html: {m}",
            )


if __name__ == "__main__":
    unittest.main()
