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


def _extract_view_switch_functions():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        html = fh.read()
    is_stale_m = re.search(r"function _isStale\(k,ms\)\{[^\n]+\}", html)
    refresh_m = re.search(r"function refreshStaleEndpoints\(v\)\{[\s\S]*?\n\}", html)
    set_view_m = re.search(r"function setView\(v\)\{[\s\S]*?refreshStaleEndpoints\(v\);\}", html)
    fetch_ins_m = re.search(
        r"var _API_ETAGS=\{\},_API_ETAG_N=0;[\s\S]*?function fetchINS\(\)\{[\s\S]*?\}\)\.catch\(function\(\)\{\}\);\}",
        html,
    )
    load_pres_m = re.search(r"function loadPres\(\)\{[\s\S]*?\n// ================= W4", html)
    if not (is_stale_m and refresh_m and set_view_m and fetch_ins_m and load_pres_m):
        raise AssertionError(
            "Failed to extract _isStale/refreshStaleEndpoints/setView/fetchINS/loadPres from deck/index.html"
        )
    load_pres_src = load_pres_m.group(0)[: -len("\n// ================= W4")]
    return "\n".join(
        [
            _extract_js_functions(),
            is_stale_m.group(0),
            refresh_m.group(0),
            set_view_m.group(0),
            fetch_ins_m.group(0),
            load_pres_src,
        ]
    )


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

    def test_pres_view_switch_updates_ledger_after_off_tab_ins_refresh_within_60s(self):
        bundle_code = _extract_view_switch_functions()
        harness = """
const vm = require('vm');
const code = %s;
let nowMs = 1770000000000;
function FakeDate(...args) {
  if (args.length === 0) return new Date(nowMs);
  return new Date(...args);
}
FakeDate.now = () => nowMs;
FakeDate.UTC = Date.UTC;
FakeDate.parse = Date.parse;
FakeDate.prototype = Date.prototype;

const els = {
  tabs: null,
  presNow: { innerHTML: '', onclick: null },
  presGrid: { innerHTML: '', onclick: null },
  presCount: { textContent: '' },
  presLedger: { innerHTML: '', onclick: null, onkeydown: null },
  presLedgerMeta: { textContent: '' },
};
let nextInsights = null;
const fetchUrls = [];
const ctx = {
  Date: FakeDate,
  Promise,
  setTimeout,
  clearTimeout,
  console,
  Object,
  Array,
  Number,
  String,
  Boolean,
  Math,
  isFinite,
  JSON,
  Error,
  _LAST_FETCH: {},
  VIEW: 'hud',
  M: null,
  HISTS: {},
  HISTS_MINS: 0,
  PRES_HEAT: null,
  F: null,
  FNEXT: 0,
  HUD_WF_TS: 0,
  HUD_WF_DIRTY: false,
  HUD_LAST_TS: 0,
  HUD_RIDGE_ACC: 0,
  HUD_HOVER: null,
  HUD_RAF: 0,
  document: {
    hidden: false,
    querySelectorAll: () => [],
  },
  localStorage: { setItem: () => {} },
  A11Y: { renderPresLegend: () => {}, densityStep: () => 1 },
  $: (id) => els[id] || null,
  renderActiveView: () => {},
  requestAnimationFrame: () => 1,
  hudScopeLoop: () => {},
  fetchEST: () => {},
  fm: () => {},
  fetchHist: () => {},
  narr: () => {},
  render: () => {},
  trMark: () => '',
  openDrawer: () => {},
  fetch: (url) => {
    fetchUrls.push(url);
    const payload = nextInsights;
    return Promise.resolve({
      ok: true,
      status: 200,
      headers: { get: () => '' },
      json: () => Promise.resolve(payload),
    });
  },
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(code, ctx);

function flush() { return new Promise((r) => setTimeout(r, 10)); }
function chipCount(html) { return (html.match(/class="chip hot"/g) || []).length; }
function snap() {
  return {
    view: ctx.VIEW,
    presNowChips: chipCount(els.presNow.innerHTML),
    presCount: els.presCount.textContent,
    presLedgerHtml: els.presLedger.innerHTML,
    presLedgerMeta: els.presLedgerMeta.textContent,
    lastPresLedger: ctx._LAST_FETCH.presLedger || 0,
    fetchCount: fetchUrls.length,
  };
}

(async () => {
  ctx.INS = {
    contacts: {
      'w:aa:bb:cc:dd:ee:01': { n: 10, dwell_h: 1, last_ago: 15, close: -52, slope: 0, label: 'Alpha', labeled: false },
    },
  };
  ctx.setView('pres');
  const initialPres = snap();

  nowMs += 10000;
  ctx.setView('hud');

  nowMs += 35000;
  nextInsights = {
    contacts: {
      'w:aa:bb:cc:dd:ee:01': { n: 12, dwell_h: 1, last_ago: 10, close: -50, slope: 0, label: 'Alpha', labeled: true },
      'w:aa:bb:cc:dd:ee:02': { n: 8, dwell_h: 2, last_ago: 30, close: -58, slope: 0, label: 'Bravo', labeled: false },
      'w:aa:bb:cc:dd:ee:03': { n: 5, dwell_h: 1, last_ago: 60, close: -64, slope: 0, label: 'Charlie', labeled: false },
    },
  };
  ctx.fetchINS();
  await flush();
  const afterOffTabFetch = snap();

  nowMs += 5000;
  ctx.setView('pres');
  const afterReturnToPres = snap();

  console.log(JSON.stringify({ initialPres, afterOffTabFetch, afterReturnToPres }));
})();
""" % json.dumps(bundle_code)
        res = self._run_node(harness)

        init = res["initialPres"]
        self.assertEqual(init["view"], "pres")
        self.assertEqual(init["presNowChips"], 1)
        self.assertTrue(init["presCount"].startswith("1 here now"))
        self.assertIn("TRACKED <b>1</b>", init["presLedgerHtml"])
        self.assertIn("HERE NOW <b>1</b>", init["presLedgerHtml"])
        self.assertEqual(init["presLedgerMeta"], "1 tracked · 0 labeled")

        off_tab = res["afterOffTabFetch"]
        self.assertEqual(off_tab["view"], "hud")
        self.assertIn("TRACKED <b>1</b>", off_tab["presLedgerHtml"])

        ret = res["afterReturnToPres"]
        self.assertEqual(ret["view"], "pres")
        self.assertEqual(ret["presNowChips"], 3)
        self.assertTrue(ret["presCount"].startswith("3 here now"))
        self.assertIn("TRACKED <b>3</b> · LABELED <b>1</b> · HERE NOW <b>3</b>", ret["presLedgerHtml"])
        self.assertEqual(ret["presLedgerMeta"], "3 tracked · 1 labeled")
        self.assertIn("Bravo", ret["presLedgerHtml"])
        self.assertIn("Charlie", ret["presLedgerHtml"])

    def test_pres_view_switch_cold_start_with_null_ins_fetches_once_and_renders_both(self):
        bundle_code = _extract_view_switch_functions()
        harness = """
const vm = require('vm');
const code = %s;
let nowMs = 1770000000000;
function FakeDate(...args) {
  if (args.length === 0) return new Date(nowMs);
  return new Date(...args);
}
FakeDate.now = () => nowMs;
FakeDate.UTC = Date.UTC;
FakeDate.parse = Date.parse;
FakeDate.prototype = Date.prototype;

const els = {
  tabs: null,
  presNow: { innerHTML: '', onclick: null },
  presGrid: { innerHTML: '', onclick: null },
  presCount: { textContent: '' },
  presLedger: { innerHTML: '', onclick: null, onkeydown: null },
  presLedgerMeta: { textContent: '' },
};
let resolveFetch = null;
const fetchUrls = [];
const ctx = {
  Date: FakeDate,
  Promise,
  setTimeout,
  clearTimeout,
  console,
  Object,
  Array,
  Number,
  String,
  Boolean,
  Math,
  isFinite,
  JSON,
  Error,
  _LAST_FETCH: {},
  VIEW: 'hud',
  M: null,
  HISTS: {},
  HISTS_MINS: 0,
  PRES_HEAT: null,
  F: null,
  FNEXT: 0,
  HUD_WF_TS: 0,
  HUD_WF_DIRTY: false,
  HUD_LAST_TS: 0,
  HUD_RIDGE_ACC: 0,
  HUD_HOVER: null,
  HUD_RAF: 0,
  document: {
    hidden: false,
    querySelectorAll: () => [],
  },
  localStorage: { setItem: () => {} },
  A11Y: { renderPresLegend: () => {}, densityStep: () => 1 },
  $: (id) => els[id] || null,
  renderActiveView: () => {},
  requestAnimationFrame: () => 1,
  hudScopeLoop: () => {},
  fetchEST: () => {},
  fm: () => {},
  fetchHist: () => {},
  narr: () => {},
  render: () => {},
  trMark: () => '',
  openDrawer: () => {},
  fetch: (url) => {
    fetchUrls.push(url);
    return new Promise((resolve) => { resolveFetch = resolve; });
  },
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(code, ctx);

function flush() { return new Promise((r) => setTimeout(r, 10)); }
function chipCount(html) { return (html.match(/class="chip hot"/g) || []).length; }

(async () => {
  ctx.setView('pres');
  const beforeResolve = {
    fetchUrls: fetchUrls.slice(),
    presNowHtml: els.presNow.innerHTML,
    presLedgerHtml: els.presLedger.innerHTML,
    presLedgerMeta: els.presLedgerMeta.textContent,
  };
  resolveFetch({
    ok: true,
    status: 200,
    headers: { get: () => '' },
    json: () => Promise.resolve({
      contacts: {
        'w:aa:bb:cc:dd:ee:01': { n: 10, dwell_h: 1, last_ago: 15, close: -52, slope: 0, label: 'Alpha', labeled: true },
        'w:aa:bb:cc:dd:ee:02': { n: 6, dwell_h: 1, last_ago: 40, close: -61, slope: 0, label: 'Bravo', labeled: false },
      },
    }),
  });
  await flush();
  const afterResolve = {
    fetchUrls: fetchUrls.slice(),
    presNowChips: chipCount(els.presNow.innerHTML),
    presCount: els.presCount.textContent,
    presLedgerHtml: els.presLedger.innerHTML,
    presLedgerMeta: els.presLedgerMeta.textContent,
  };
  console.log(JSON.stringify({ beforeResolve, afterResolve }));
})();
""" % json.dumps(bundle_code)
        res = self._run_node(harness)

        before = res["beforeResolve"]
        self.assertEqual(before["fetchUrls"], ["/api/insights"])
        self.assertIn("NOBODY IN RANGE RIGHT NOW", before["presNowHtml"])
        self.assertIn("TRACKED <b>0</b> · LABELED <b>0</b> · HERE NOW <b>0</b>", before["presLedgerHtml"])
        self.assertEqual(before["presLedgerMeta"], "0 tracked · 0 labeled")

        after = res["afterResolve"]
        self.assertEqual(after["fetchUrls"], ["/api/insights"])
        self.assertEqual(after["presNowChips"], 2)
        self.assertTrue(after["presCount"].startswith("2 here now"))
        self.assertIn("TRACKED <b>2</b> · LABELED <b>1</b> · HERE NOW <b>2</b>", after["presLedgerHtml"])
        self.assertEqual(after["presLedgerMeta"], "2 tracked · 1 labeled")

    def test_here_threshold_fmtdur_and_cached_ins_age_advancement(self):
        bundle_code = _extract_view_switch_functions()
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        narr_m = re.search(
            r"var TREND_SLOPE_MIN=[\s\S]*?function trMark\(k\)\{[^\n]*\n[^\n]*\n[^\n]*\}",
            html,
        )
        self.assertIsNotNone(narr_m)
        full_bundle = bundle_code + "\n" + narr_m.group(0)
        harness = """
const vm = require('vm');
const code = %s;
let nowMs = 1770000000000;
function FakeDate(...args) {
  if (args.length === 0) return new Date(nowMs);
  return new Date(...args);
}
FakeDate.now = () => nowMs;
FakeDate.UTC = Date.UTC;
FakeDate.parse = Date.parse;
FakeDate.prototype = Date.prototype;

const els = {
  tabs: null,
  narr: { innerHTML: '' },
  presNow: { innerHTML: '', onclick: null },
  presGrid: { innerHTML: '', onclick: null },
  presCount: { textContent: '' },
  presLedger: { innerHTML: '', onclick: null, onkeydown: null },
  presLedgerMeta: { textContent: '' },
};
const ctx = {
  Date: FakeDate,
  Promise,
  setTimeout,
  clearTimeout,
  console,
  Object,
  Array,
  Number,
  String,
  Boolean,
  Math,
  isFinite,
  JSON,
  Error,
  _LAST_FETCH: {},
  VIEW: 'pres',
  M: null,
  HISTS: {},
  HISTS_MINS: 0,
  PRES_HEAT: null,
  F: null,
  FNEXT: 0,
  HUD_WF_TS: 0,
  HUD_WF_DIRTY: false,
  HUD_LAST_TS: 0,
  HUD_RIDGE_ACC: 0,
  HUD_HOVER: null,
  HUD_RAF: 0,
  document: {
    hidden: false,
    querySelectorAll: () => [],
  },
  localStorage: { setItem: () => {} },
  A11Y: { renderPresLegend: () => {}, densityStep: () => 1 },
  $: (id) => els[id] || null,
  renderActiveView: () => {},
  requestAnimationFrame: () => 1,
  hudScopeLoop: () => {},
  fetchEST: () => {},
  fm: () => {},
  fetchHist: () => {},
  render: () => {},
  openDrawer: () => {},
  fetch: () => Promise.resolve({
    ok: true,
    status: 200,
    headers: { get: () => '' },
    json: () => Promise.resolve({ contacts: {} }),
  }),
};
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(code, ctx);

// 1. Fresh INS: contact at 105s is HERE in presGrid and presLedger; contact at 135s is 2m via fmtDur
const baseNowS = nowMs / 1000;
ctx.INS = {
  now: baseNowS,
  contacts: {
    'w:aa:01': { n: 10, dwell_h: 1, last_ago: 105, close: -50, slope: 0, label: 'Near105', labeled: false },
    'w:aa:02': { n: 8, dwell_h: 1, last_ago: 135, close: -60, slope: 0, label: 'Stale135', labeled: false },
  },
  arrivals: [],
  approaching: [],
  receding: [],
};
ctx.loadPres();
ctx.drawPresLedger();
const t0 = {
  threshold: ctx.HERE_THRESHOLD_S,
  age105: ctx.contactAgeSec(ctx.INS.contacts['w:aa:01']),
  age135: ctx.contactAgeSec(ctx.INS.contacts['w:aa:02']),
  presCount: els.presCount.textContent,
  presGrid: els.presGrid.innerHTML,
  presLedger: els.presLedger.innerHTML,
};

// 2. Negative clock drift (server clock ahead by 10s) must clamp to 0
ctx.INS.now = baseNowS + 10;
const negDriftAge = ctx.contactAgeSec(ctx.INS.contacts['w:aa:01']);

// 3. Cached INS ages as wall clock advances by 30s (105s -> 135s)
ctx.INS.now = baseNowS;
nowMs += 30000;
ctx.loadPres();
ctx.drawPresLedger();
const t30 = {
  age105: ctx.contactAgeSec(ctx.INS.contacts['w:aa:01']),
  presCount: els.presCount.textContent,
  presGrid: els.presGrid.innerHTML,
  presLedger: els.presLedger.innerHTML,
};

// 4. Advance another 1000s so both enter silent 15-90m window (900 < age < 5400)
nowMs += 1000000;
ctx.drawPresLedger();
ctx.narr();
const tSilent = {
  presLedger: els.presLedger.innerHTML,
  narr: els.narr.innerHTML,
};

console.log(JSON.stringify({ t0, negDriftAge, t30, tSilent }));
""" % json.dumps(full_bundle)
        res = self._run_node(harness)

        t0 = res["t0"]
        self.assertEqual(t0["threshold"], 120)
        self.assertEqual(t0["age105"], 105)
        self.assertEqual(t0["age135"], 135)
        self.assertTrue(t0["presCount"].startswith("1 here now"))
        self.assertIn("HERE ", t0["presGrid"])
        self.assertIn(">2m <", t0["presGrid"])
        self.assertNotIn("135s", t0["presGrid"])
        self.assertNotIn("105s", t0["presGrid"])
        self.assertIn("HERE NOW <b>1</b>", t0["presLedger"])
        self.assertIn("last 2m", t0["presLedger"])

        self.assertEqual(res["negDriftAge"], 105)

        t30 = res["t30"]
        self.assertEqual(t30["age105"], 135)
        self.assertTrue(t30["presCount"].startswith("0 here now"))
        self.assertNotIn("HERE ", t30["presGrid"])
        self.assertIn(">2m <", t30["presGrid"])
        self.assertIn("HERE NOW <b>0</b>", t30["presLedger"])

        t_silent = res["tSilent"]
        self.assertIn("SILENT 15-90m <b>2</b>", t_silent["presLedger"])
        self.assertIn("<b>2</b> contact(s) went silent in the last hour", t_silent["narr"])


if __name__ == "__main__":
    unittest.main()
