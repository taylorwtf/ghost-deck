"""Regression tests for LTE contact facts and RFDB error guards on /api/contact, /api/hists, and /api/meta."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz TEXT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS ring_manifest (path TEXT, size INT, sha TEXT, ts REAL)")
    conn.commit()
    conn.close()


class TestContactMetaEndpoints(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_contact_meta_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.token = "test-contact-meta-token-0123456789abcdef"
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

    def _get(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8"), dict(resp.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8"), dict(exc.headers)

    def _assert_security_and_json_headers(self, headers):
        lower = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lower.get("content-type"), "application/json")
        self.assertEqual(lower.get("cache-control"), "no-store")
        self.assertEqual(lower.get("x-content-type-options"), "nosniff")
        self.assertEqual(lower.get("x-frame-options"), "SAMEORIGIN")

    def test_contact_api_lte_returns_sib1_and_history_facts(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO sib1 (ts, pci, data) VALUES (?, ?, ?)",
            (
                float(now - 300),
                123,
                json.dumps({"cell_id": 111111, "tac": 1001, "mcc": "310", "mnc": "260"}),
            ),
        )
        conn.execute(
            "INSERT INTO sib1 (ts, pci, data) VALUES (?, ?, ?)",
            (
                float(now - 60),
                123,
                json.dumps({"cell_id": 222222, "tac": 2002, "mcc": "310", "mnc": "410"}),
            ),
        )
        conn.execute(
            "INSERT INTO sib1 (ts, pci, data) VALUES (?, ?, ?)",
            (
                float(now - 10),
                456,
                json.dumps({"cell_id": 999999, "tac": 9999, "mcc": "311", "mnc": "480"}),
            ),
        )
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:123", float(now - 500), -98.0))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:123", float(now - 120), -89.5))
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:123", float(now - 30), -84.0))
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("c:123", "sector north"))
        conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", ("c:123", float(now - 100)))
        conn.commit()
        conn.close()

        status, body, _ = self._get("/api/contact?key=c:123")
        self.assertEqual(status, 200)
        data = json.loads(body)

        self.assertEqual(data["key"], "c:123")
        self.assertEqual(data["note"], "sector north")
        self.assertTrue(data["watch"])
        self.assertGreaterEqual(data["active_days_7d"], 1)
        self.assertEqual(
            data["hist"],
            [[now - 500, -98.0], [now - 120, -89.5], [now - 30, -84.0]],
        )
        self.assertEqual(
            data["facts"],
            {
                "cell_id": 222222,
                "tac": 2002,
                "mcc": "310",
                "mnc": "410",
                "first": float(now - 500),
                "last": float(now - 30),
                "rssi": -84.0,
            },
        )

    def test_contact_api_lte_skips_malformed_sib1_rows(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        conn.execute("INSERT INTO sib1 (ts, pci, data) VALUES (?, ?, ?)", (float(now - 10), 123, "{not-json"))
        conn.execute("INSERT INTO sib1 (ts, pci, data) VALUES (?, ?, ?)", (float(now - 20), 123, "[]"))
        conn.execute(
            "INSERT INTO sib1 (ts, pci, data) VALUES (?, ?, ?)",
            (
                float(now - 30),
                123,
                json.dumps({"cell_id": 555001, "tac": 7711, "mcc": "310", "mnc": "120"}),
            ),
        )
        conn.commit()
        conn.close()

        status, body, _ = self._get("/api/contact?key=c:123")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(
            data["facts"],
            {"cell_id": 555001, "tac": 7711, "mcc": "310", "mnc": "120"},
        )

    def test_contact_api_lte_missing_sib1_table_preserves_history_notes_watch(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        conn.execute("DROP TABLE sib1")
        conn.execute("INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)", ("c:123", float(now - 60), -91.0))
        conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("c:123", "still works"))
        conn.execute("INSERT INTO watch (key, ts) VALUES (?, ?)", ("c:123", float(now - 60)))
        conn.commit()
        conn.close()

        status, body, _ = self._get("/api/contact?key=c:123")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["note"], "still works")
        self.assertTrue(data["watch"])
        self.assertEqual(data["hist"], [[now - 60, -91.0]])
        self.assertEqual(
            data["facts"],
            {"first": float(now - 60), "last": float(now - 60), "rssi": -91.0},
        )

    def test_contact_api_lte_non_numeric_key_skips_sib1_without_error(self):
        for key in ("c:?", "c:abc", "c:"):
            with self.subTest(key=key):
                status, body, _ = self._get(f"/api/contact?key={key}")
                self.assertEqual(status, 200)
                data = json.loads(body)
                self.assertEqual(data["key"], key)
                self.assertIsNone(data["facts"])
                self.assertEqual(data["hist"], [])

    def test_contact_api_wifi_facts_preserved(self):
        now = int(time.time())
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("aa:bb:cc:dd:ee:01", "CORP-5G", 36, "5180", -58, "WPA2", "Ubiquiti", float(now - 400), float(now - 10)),
        )
        conn.commit()
        conn.close()

        status, body, _ = self._get("/api/contact?key=w:aa:bb:cc:dd:ee:01")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(
            data["facts"],
            {
                "bssid": "aa:bb:cc:dd:ee:01",
                "ssid": "CORP-5G",
                "chan": 36,
                "mhz": "5180",
                "rssi": -58,
                "cipher": "WPA2",
                "vendor": "Ubiquiti",
                "first": float(now - 400),
                "last": float(now - 10),
            },
        )

    def test_missing_rfdb_returns_empty_200_json_on_contact_hists_meta(self):
        deck_server.RFDB = os.path.join(self.tmpdir, "does_not_exist.db")

        status, body, _ = self._get("/api/contact?key=c:123")
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body),
            {
                "key": "c:123",
                "hist": [],
                "facts": None,
                "note": "",
                "watch": False,
                "active_days_7d": 0,
            },
        )

        # Missing key still returns HTTP 400 even when rf.db is absent.
        status, body, headers = self._get("/api/contact")
        self.assertEqual(status, 400)
        self._assert_security_and_json_headers(headers)
        self.assertEqual(json.loads(body), {"err": "key"})

        status, body, _ = self._get("/api/hists")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {})

        status, body, _ = self._get("/api/meta")
        self.assertEqual(status, 200)
        self.assertEqual(
            json.loads(body),
            {"watch": [], "occ": {}, "presence_1h": 0, "hist_rows": 0},
        )

    def test_unexpected_db_errors_return_500_json_with_security_headers(self):
        boom = sqlite3.DatabaseError("database disk image is malformed: /root/deck/rf.db")
        cases = [
            ("/api/contact?key=c:123", "/api/contact"),
            ("/api/hists", "/api/hists"),
            ("/api/meta", "/api/meta"),
        ]
        for req_path, log_path in cases:
            with self.subTest(path=req_path):
                with mock.patch("deck_server.s2_db", side_effect=boom):
                    with self.assertLogs("deck_server", level="ERROR") as cm:
                        status, body, headers = self._get(req_path)
                self.assertEqual(status, 500)
                self._assert_security_and_json_headers(headers)
                self.assertEqual(json.loads(body), {"error": "internal server error"})
                self.assertNotIn("/root/deck/rf.db", body)
                self.assertTrue(any(log_path in msg for msg in cm.output))


class TestFrontendResponseGuardsES5(unittest.TestCase):
    def _read_html(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            return fh.read()

    def test_fm_and_open_drawer_guard_non_ok_responses_with_es5(self):
        html = self._read_html()
        fm_m = re.search(r"function fm\(\)\{[\s\S]*?\nsetTimeout\(function\(\)\{if\(!document\.hidden", html)
        self.assertIsNotNone(fm_m, "Could not locate fm() in deck/index.html")
        fm_src = fm_m.group(0).rsplit("\nsetTimeout(", 1)[0]

        od_m = re.search(r"function openDrawer\(skey\)\{[\s\S]*?\nfunction drawDW\(\)", html)
        self.assertIsNotNone(od_m, "Could not locate openDrawer() in deck/index.html")
        od_src = od_m.group(0).rsplit("\nfunction drawDW()", 1)[0]

        for name, src in (("fm", fm_src), ("openDrawer", od_src)):
            self.assertIn("!r.ok", src, f"{name}() must check r.ok before parsing JSON")
            self.assertNotIn("=>", src, f"{name}() must remain Chrome 56 ES5 compatible")
            self.assertNotRegex(src, r"\b(let|const)\b", f"{name}() must remain Chrome 56 ES5 compatible")

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        harness = (
            r"""
var fmSrc = %s;
var odSrc = %s;
var _LAST_FETCH = {};
var WATCH = { "w:keep": 1 };
var OCC = { "5G": 2 };
var PRES = 7;
var HISTS = { "w:keep": [[1, -50]] };
var HISTS_REV = 0;
var DRAWK = null;
var DW = null;
var VIEW = "hud";
var M = {};
var INS = null;
var renderCalls = 0;
var drawDWCalls = 0;
var drawerOpened = false;
function render() { renderCalls++; }
function drawFx2() {}
function drawSigLab() {}
function drawDW() { drawDWCalls++; }
function esc(s) { return String(s); }
function ago(ts) { return String(ts); }
function clearFieldError() {}
var dom = {
  drawer: { style: { display: "none" } },
  dwT: { textContent: "" },
  dwB: { innerHTML: "" },
  dwN: { value: "" },
  dwNErr: {},
  dwS: { textContent: "" }
};
function $(id) { return dom[id]; }
var jsonCalls = 0;
function fetch(url) {
  return Promise.resolve({
    ok: false,
    status: 500,
    json: function() { jsonCalls++; return Promise.resolve({ error: "internal server error" }); }
  });
}
eval(fmSrc);
eval(odSrc);
fm();
openDrawer("c:123");
setTimeout(function() {
  console.log(JSON.stringify({
    jsonCalls: jsonCalls,
    watch: WATCH,
    occ: OCC,
    pres: PRES,
    hists: HISTS,
    histsRev: HISTS_REV,
    dw: DW,
    drawerDisplay: dom.drawer.style.display,
    drawDWCalls: drawDWCalls,
    renderCalls: renderCalls
  }));
}, 20);
"""
            % (json.dumps(fm_src), json.dumps(od_src))
        )
        proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=True, timeout=15)
        res = json.loads(proc.stdout.strip())
        self.assertEqual(res["jsonCalls"], 0)
        self.assertEqual(res["watch"], {"w:keep": 1})
        self.assertEqual(res["occ"], {"5G": 2})
        self.assertEqual(res["pres"], 7)
        self.assertEqual(res["hists"], {"w:keep": [[1, -50]]})
        self.assertEqual(res["histsRev"], 0)
        self.assertIsNone(res["dw"])
        self.assertEqual(res["drawerDisplay"], "none")
        self.assertEqual(res["drawDWCalls"], 0)
        self.assertEqual(res["renderCalls"], 0)


if __name__ == "__main__":
    unittest.main()
