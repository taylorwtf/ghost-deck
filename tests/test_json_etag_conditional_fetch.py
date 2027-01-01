#!/usr/bin/env python3
"""Tests for shared _send_json_etag helper, volatile-field ETag exclusion, _send_file_range, and ES5 fetchJsonEtag."""

import hashlib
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright

    HAS_PLAYWRIGHT = True
except ImportError:  # pragma: no cover
    HAS_PLAYWRIGHT = False

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rfdb_fleet  # noqa: E402


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS wifi (
            bssid TEXT PRIMARY KEY,
            ssid TEXT,
            chan INT,
            mhz INT,
            rssi INT,
            cipher TEXT,
            vendor TEXT,
            first REAL,
            last REAL
        );
        CREATE TABLE IF NOT EXISTS rssi_hist (ts REAL, key TEXT, v INT, node_id TEXT NOT NULL DEFAULT 'tb-x704v');
        CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL);
        CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT);
        CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL);
        CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT);
        CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi INT);
        CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT);
        CREATE TABLE IF NOT EXISTS paging (ts REAL, data TEXT);
        CREATE INDEX IF NOT EXISTS idx_rssi_hist_ts ON rssi_hist(ts);
        CREATE INDEX IF NOT EXISTS idx_rssi_hist_key_ts ON rssi_hist(key, ts);
        CREATE INDEX IF NOT EXISTS idx_wifi_last ON wifi(last);
        """
    )
    conn.execute(rfdb_fleet.RSSI_HIST_KEYS_DDL)
    for ddl in rfdb_fleet.RSSI_HIST_KEYS_INDEX_DDLS:
        conn.execute(ddl)
    conn.execute(rfdb_fleet.RSSI_HIST_KEYS_TRIGGER_DDL)

    now = time.time()
    conn.execute(
        "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
        ("aa:bb:cc:dd:ee:11", "ALPHA_AP", 6, 2437, -52, "WPA2", "VendorA", now - 7200, now - 10),
    )
    for i in range(10):
        ts = now - (10 - i) * 60.0
        conn.execute("INSERT INTO rssi_hist (ts, key, v) VALUES (?,?,?)", (ts, "w:aa:bb:cc:dd:ee:11", -60 + (i % 4)))
        conn.execute("INSERT INTO phy (ts, rssi) VALUES (?,?)", (ts, -70 + (i % 3)))
    conn.execute(
        "INSERT INTO cells (ts, sim, data) VALUES (?,?,?)",
        (now - 90, "ABSENT", json.dumps([{"pci": 202, "earfcn": 600, "rsrp": -80}])),
    )
    conn.execute("INSERT INTO watch (key, ts) VALUES (?,?)", ("w:aa:bb:cc:dd:ee:11", now - 60))
    conn.execute("INSERT INTO notes (key, txt) VALUES (?,?)", ("w:aa:bb:cc:dd:ee:11", "alpha note"))
    conn.commit()
    conn.close()


class _MockHAStatesHandler(BaseHTTPRequestHandler):
    states_payload = [
        {"entity_id": "light.studio", "state": "on", "attributes": {"brightness": 210}},
    ]

    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/api/states":
            body = json.dumps(self.states_payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


class TestJsonEtagServerRoutes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_json_etag_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.sent_path = os.path.join(self.tmpdir, "rf_state.json")
        with open(self.sent_path, "w", encoding="utf-8") as fh:
            json.dump({"lte": "STANDBY", "wifi": "SCANNING", "ts": time.time()}, fh)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.usb_ring, exist_ok=True)

        self.ha_token_file = os.path.join(self.tmpdir, "ha.token")
        with open(self.ha_token_file, "w", encoding="utf-8") as fh:
            fh.write("test-ha-token")

        self.ha_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAStatesHandler)
        self.ha_thread = threading.Thread(target=self.ha_srv.serve_forever, daemon=True)
        self.ha_thread.start()

        self.token = "test-json-etag-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_sent = deck_server.SENT
        self._orig_ring = deck_server.RING_DIR
        self._orig_usb_ring = deck_server.USB_RING
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_ha_url = deck_server.HA_URL
        self._orig_ha_tok = deck_server.HA_TOKEN_FILE

        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring
        deck_server.AUTH_TOKEN = self.token
        deck_server.HA_URL = f"http://127.0.0.1:{self.ha_srv.server_address[1]}"
        deck_server.HA_TOKEN_FILE = self.ha_token_file

        deck_server.invalidate_s2_cache()
        deck_server.invalidate_field_cache()
        deck_server.invalidate_graph_snapshot_cache()

        self.httpd = deck_server.BoundedThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.ha_srv.shutdown()
        self.ha_srv.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.SENT = self._orig_sent
        deck_server.RING_DIR = self._orig_ring
        deck_server.USB_RING = self._orig_usb_ring
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.HA_URL = self._orig_ha_url
        deck_server.HA_TOKEN_FILE = self._orig_ha_tok
        deck_server.invalidate_s2_cache()
        deck_server.invalidate_field_cache()
        deck_server.invalidate_graph_snapshot_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path, headers=None, auth=True):
        req_headers = {}
        if auth:
            req_headers["Authorization"] = f"Bearer {self.token}"
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(self.base_url + path, headers=req_headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read(), {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), {k.lower(): v for k, v in exc.headers.items()}

    def test_all_eight_routes_emit_etag_private_no_cache_and_304_variants(self):
        routes = [
            "/api/stage2",
            "/api/hists?mins=1440",
            "/api/insights",
            "/api/meta",
            "/api/hist",
            "/api/field",
            "/api/contact?key=w:aa:bb:cc:dd:ee:11",
            "/ham/api/states?scope=map",
        ]
        for path in routes:
            with self.subTest(path=path):
                st1, body1, hdrs1 = self._get(path)
                self.assertEqual(st1, 200)
                self.assertGreater(len(body1), 0)
                etag = hdrs1.get("etag", "")
                self.assertRegex(etag, r'^"[0-9a-f]{64}"$')
                self.assertEqual(hdrs1.get("cache-control"), "private, no-cache")

                for label, inm in [
                    ("exact", etag),
                    ("weak", f"W/{etag}"),
                    ("list", f'"other-tag", W/{etag}, "another"'),
                    ("wildcard", "*"),
                ]:
                    with self.subTest(path=path, variant=label):
                        st304, body304, hdrs304 = self._get(path, headers={"If-None-Match": inm})
                        self.assertEqual(st304, 304)
                        self.assertEqual(body304, b"")
                        self.assertEqual(hdrs304.get("etag"), etag)
                        self.assertEqual(hdrs304.get("cache-control"), "private, no-cache")

    def test_non_etag_and_auth_error_routes_keep_no_store(self):
        st_unauth, _, hdrs_unauth = self._get("/api/stage2", auth=False)
        self.assertEqual(st_unauth, 401)
        self.assertEqual(hdrs_unauth.get("cache-control"), "no-store")
        self.assertNotIn("etag", hdrs_unauth)

    def test_volatile_clock_fields_excluded_from_insights_field_and_stage2_etags(self):
        # /api/insights: invalidate cache and sleep > 1s -> now/last_ago/close_ago advance, ETag stays identical
        st_i1, body_i1, hdrs_i1 = self._get("/api/insights")
        self.assertEqual(st_i1, 200)
        d_i1 = json.loads(body_i1)
        self.assertIn("now", d_i1)
        self.assertIn("last_ago", d_i1["contacts"]["w:aa:bb:cc:dd:ee:11"])
        self.assertIn("close_ago", d_i1["contacts"]["w:aa:bb:cc:dd:ee:11"])
        etag_i1 = hdrs_i1["etag"]

        time.sleep(1.1)
        deck_server.invalidate_graph_snapshot_cache(("insights",))
        st_i2, body_i2, hdrs_i2 = self._get("/api/insights", headers={"If-None-Match": etag_i1})
        self.assertEqual(st_i2, 304)
        self.assertEqual(body_i2, b"")
        self.assertEqual(hdrs_i2["etag"], etag_i1)

        # /api/field: invalidate cache and sleep briefly -> t0/t1 advance, ETag stays identical
        st_f1, body_f1, hdrs_f1 = self._get("/api/field")
        self.assertEqual(st_f1, 200)
        d_f1 = json.loads(body_f1)
        self.assertIn("t0", d_f1)
        self.assertIn("t1", d_f1)
        etag_f1 = hdrs_f1["etag"]

        time.sleep(0.05)
        deck_server.invalidate_field_cache()
        st_f2, body_f2, hdrs_f2 = self._get("/api/field", headers={"If-None-Match": etag_f1})
        self.assertEqual(st_f2, 304)
        self.assertEqual(body_f2, b"")
        self.assertEqual(hdrs_f2["etag"], etag_f1)

        # /api/stage2: invalidate cache -> ts advances, ETag stays identical
        st_s1, body_s1, hdrs_s1 = self._get("/api/stage2")
        self.assertEqual(st_s1, 200)
        self.assertIn("ts", json.loads(body_s1))
        etag_s1 = hdrs_s1["etag"]

        time.sleep(0.05)
        deck_server.invalidate_s2_cache()
        st_s2, body_s2, hdrs_s2 = self._get("/api/stage2", headers={"If-None-Match": etag_s1})
        self.assertEqual(st_s2, 304)
        self.assertEqual(body_s2, b"")
        self.assertEqual(hdrs_s2["etag"], etag_s1)

    def test_mutating_sqlite_and_stage2_files_changes_etag_and_returns_200(self):
        # Stage2 mutation via ring capture file
        st_s1, _, hdrs_s1 = self._get("/api/stage2")
        self.assertEqual(st_s1, 200)
        etag_s1 = hdrs_s1["etag"]

        with open(os.path.join(self.ring_dir, "capture_001.dlf"), "wb") as fh:
            fh.write(b"\x00" * 128)
        deck_server.invalidate_s2_cache()

        st_s2, body_s2, hdrs_s2 = self._get("/api/stage2", headers={"If-None-Match": etag_s1})
        self.assertEqual(st_s2, 200)
        self.assertNotEqual(hdrs_s2["etag"], etag_s1)
        self.assertEqual(hdrs_s2["cache-control"], "private, no-cache")
        self.assertIn("state", json.loads(body_s2))

        # SQLite mutation -> /api/meta and /api/contact change ETag
        st_m1, _, hdrs_m1 = self._get("/api/meta")
        self.assertEqual(st_m1, 200)
        res = deck_server.do_action(
            {"action": "watch_add", "key": "w:aa:bb:cc:dd:ee:22"},
            auth_token=self.token,
        )
        self.assertTrue(res.get("ok"))
        st_m2, body_m2, hdrs_m2 = self._get("/api/meta", headers={"If-None-Match": hdrs_m1["etag"]})
        self.assertEqual(st_m2, 200)
        self.assertNotEqual(hdrs_m2["etag"], hdrs_m1["etag"])
        self.assertIn("w:aa:bb:cc:dd:ee:22", json.loads(body_m2)["watch"])

    def test_send_json_etag_helper_canonical_and_precomputed(self):
        # Verify canonical JSON sorting produces identical ETag regardless of dict key order
        captured = []

        class _DummyH(deck_server.H):
            def __init__(self, inm=None):
                self.headers = {"If-None-Match": inm} if inm else {}

            def _send(self, code, body, ctype="application/json", extra_headers=None):
                captured.append((code, body, ctype, extra_headers))

        h1 = _DummyH()
        h1._send_json_etag({"b": 2, "a": 1})
        h2 = _DummyH()
        h2._send_json_etag({"a": 1, "b": 2})

        self.assertEqual(captured[0][0], 200)
        self.assertEqual(captured[0][1], b'{"a":1,"b":2}')
        self.assertEqual(captured[0][3]["ETag"], captured[1][3]["ETag"])
        self.assertEqual(captured[0][3]["Cache-Control"], "private, no-cache")

        canonical = b'{"a":1,"b":2}'
        expected_tag = f'"{hashlib.sha256(canonical).hexdigest()}"'
        self.assertEqual(captured[0][3]["ETag"], expected_tag)

        # Precomputed hash + matching weak If-None-Match -> 304
        pre_hash = "a" * 64
        h3 = _DummyH(inm=f'W/"{pre_hash}"')
        h3._send_json_etag(b'{"x":1}', content_hash=pre_hash)
        self.assertEqual(captured[2][0], 304)
        self.assertEqual(captured[2][1], b"")
        self.assertEqual(captured[2][3]["ETag"], f'"{pre_hash}"')
        self.assertEqual(captured[2][3]["Cache-Control"], "private, no-cache")

    def test_send_file_range_uses_etag_matches_for_weak_list_and_wildcard(self):
        # Pick any existing asset under deck/assets/
        assets_dir = os.path.join(DECK_DIR, "assets")
        asset_name = next(
            (f for f in sorted(os.listdir(assets_dir)) if os.path.isfile(os.path.join(assets_dir, f))),
            None,
        )
        self.assertIsNotNone(asset_name, "Expected at least one asset file in deck/assets")
        path = f"/assets/{asset_name}"

        st1, body1, hdrs1 = self._get(path, auth=False)
        self.assertEqual(st1, 200)
        self.assertGreater(len(body1), 0)
        etag = hdrs1.get("etag")
        self.assertTrue(etag)

        for label, inm in [
            ("weak", f"W/{etag}"),
            ("list", f'"deadbeef", W/{etag}'),
            ("wildcard", "*"),
        ]:
            with self.subTest(variant=label):
                st304, body304, hdrs304 = self._get(path, headers={"If-None-Match": inm}, auth=False)
                self.assertEqual(st304, 304)
                self.assertEqual(body304, b"")
                self.assertEqual(hdrs304.get("etag"), etag)

        # When Range header is present, do not return 304
        st206, body206, _ = self._get(
            path,
            headers={"If-None-Match": f"W/{etag}", "Range": "bytes=0-15"},
            auth=False,
        )
        self.assertEqual(st206, 206)
        self.assertEqual(len(body206), 16)


class TestFetchJsonEtagES5Client(unittest.TestCase):
    def test_fetch_json_etag_strict_es5_and_handles_200_and_304_in_node(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
        self.assertGreater(len(scripts), 0)

        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            for idx, sc in enumerate(scripts):
                proc = subprocess.run(
                    [acorn_bin, "--ecma5", "--silent"],
                    input=sc,
                    text=True,
                    capture_output=True,
                    timeout=15,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"Script block {idx} failed ES5 parse:\n{proc.stderr}",
                )

        m = re.search(
            r"var _API_ETAGS=\{\},_API_ETAG_N=0;[\s\S]*?function fetchJsonEtag\(url,opts\)\{[\s\S]*?\n\}\n",
            html,
        )
        self.assertIsNotNone(m, "fetchJsonEtag(url, opts) not found in deck/index.html")
        helper_src = m.group(0)

        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        harness = (
            helper_src
            + """
var calls = [];
var jsonCalls = 0;
var step = 0;
function fetch(url, init) {
    step++;
    calls.push({ url: url, inm: (init && init.headers && init.headers["If-None-Match"]) || null });
    if (step === 1) {
        return Promise.resolve({
            ok: true,
            status: 200,
            headers: { get: function(k) { return k.toLowerCase() === "etag" ? '"etag-v1"' : null; } },
            json: function() { jsonCalls++; return Promise.resolve({ hello: "world" }); }
        });
    }
    return Promise.resolve({
        ok: false,
        status: 304,
        headers: { get: function(k) { return k.toLowerCase() === "etag" ? '"etag-v1"' : null; } },
        json: function() { jsonCalls++; throw new Error("r.json() must not be called on 304"); }
    });
}
fetchJsonEtag("/api/meta").then(function(r1) {
    return fetchJsonEtag("/api/meta").then(function(r2) {
        console.log(JSON.stringify({ r1: r1, r2: r2, calls: calls, jsonCalls: jsonCalls, etags: _API_ETAGS }));
    });
}).catch(function(err) {
    console.error(err && err.stack ? err.stack : String(err));
    process.exit(1);
});
"""
        )
        proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout.strip())
        self.assertFalse(out["r1"]["notModified"])
        self.assertEqual(out["r1"]["data"], {"hello": "world"})
        self.assertEqual(out["r1"]["etag"], '"etag-v1"')
        self.assertTrue(out["r2"]["notModified"])
        self.assertEqual(out["r2"]["status"], 304)
        self.assertEqual(out["calls"][0]["inm"], None)
        self.assertEqual(out["calls"][1]["inm"], '"etag-v1"')
        self.assertEqual(out["jsonCalls"], 1)
        self.assertEqual(out["etags"]["/api/meta"], '"etag-v1"')

    @unittest.skipUnless(HAS_PLAYWRIGHT, "playwright not installed")
    def test_poll_and_tmset_send_if_none_match_and_skip_redraw_on_304(self):
        tmpdir = tempfile.mkdtemp(prefix="ghost_deck_pw_s2_tm_")
        db_path = os.path.join(tmpdir, "rf.db")
        _init_test_db(db_path)
        sent_path = os.path.join(tmpdir, "rf_state.json")
        with open(sent_path, "w", encoding="utf-8") as fh:
            json.dump({"lte": "STANDBY", "wifi": "SCANNING", "ts": time.time()}, fh)

        orig_rfdb = deck_server.RFDB
        orig_sent = deck_server.SENT
        orig_tok = deck_server.AUTH_TOKEN
        deck_server.RFDB = db_path
        deck_server.SENT = sent_path
        deck_server.AUTH_TOKEN = "pw-s2-etag-token"
        deck_server.invalidate_s2_cache()
        deck_server.invalidate_graph_snapshot_cache()

        httpd = deck_server.BoundedThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        srv_thread.start()

        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                page = context.new_page()
                page_errors = []
                page.on("pageerror", lambda err: page_errors.append(str(err)))
                page.add_init_script(
                    """
                    window.WebSocket = function() {
                        this.readyState = 1;
                        this.close = function() {};
                        this.send = function() {};
                    };
                    """
                )

                req_log = []

                def on_response(resp):
                    if "/api/stage2" in resp.url or "/api/hists" in resp.url:
                        req_log.append({
                            "path": resp.url.split(f":{port}", 1)[-1],
                            "status": resp.status,
                            "inm": resp.request.headers.get("if-none-match"),
                            "cc": resp.headers.get("cache-control"),
                        })

                page.route("**/api/acks*", lambda route: route.abort())
                page.on("response", on_response)

                page.goto(f"http://127.0.0.1:{port}/?boot=0&deck_token=pw-s2-etag-token", wait_until="domcontentloaded")
                page.evaluate(
                    """
                    var b = document.getElementById('bootz');
                    if (b) b.style.display = 'none';
                    var auth = document.getElementById('deckAuthOverlay');
                    if (auth) auth.style.display = 'none';
                    if (typeof fetchACKS === 'function') fetchACKS = function() {};
                    if (typeof fetchINS === 'function') fetchINS = function() {};
                    if (typeof fetchHist === 'function') fetchHist = function() {};
                    if (typeof fm === 'function') fm = function() {};
                    window._renderCount = 0;
                    var _origRender = render;
                    render = function() { window._renderCount++; return _origRender.apply(this, arguments); };
                    """
                )

                # First poll() -> 200 with ETag & Cache-Control: private, no-cache
                req_log.clear()
                page.evaluate("_wsPaused = false; M = null; IS_CACHED = false; poll();")
                page.wait_for_timeout(500)
                s2_1 = [r for r in req_log if r["path"] == "/api/stage2"]
                self.assertTrue(s2_1, f"Expected initial /api/stage2 poll, got {req_log}")
                self.assertEqual(s2_1[-1]["status"], 200)
                self.assertEqual(s2_1[-1]["cc"], "private, no-cache")

                renders_after_200 = page.evaluate("window._renderCount")

                # Second poll() -> sends If-None-Match, gets 304, skips render()
                req_log.clear()
                page.evaluate("poll();")
                page.wait_for_timeout(500)
                s2_2 = [r for r in req_log if r["path"] == "/api/stage2"]
                self.assertTrue(s2_2, f"Expected conditional /api/stage2 poll, got {req_log}")
                self.assertEqual(s2_2[-1]["status"], 304)
                self.assertTrue(s2_2[-1]["inm"])
                self.assertEqual(s2_2[-1]["cc"], "private, no-cache")
                self.assertEqual(page.evaluate("window._renderCount"), renders_after_200)

                # tmSet() cold -> 200; re-triggered with TM_HISTS present -> 304 without extra HISTS_REV bump
                req_log.clear()
                page.evaluate("tmSet(30);")
                page.wait_for_timeout(500)
                tm_1 = [r for r in req_log if r["path"] == "/api/hists?mins=1440"]
                self.assertTrue(tm_1, f"Expected initial tmSet /api/hists?mins=1440, got {req_log}")
                self.assertEqual(tm_1[-1]["status"], 200)

                rev_after_tm1 = page.evaluate("HISTS_REV")
                req_log.clear()
                page.evaluate("TM.deep = false; tmSet(60);")
                page.wait_for_timeout(500)
                tm_2 = [r for r in req_log if r["path"] == "/api/hists?mins=1440"]
                self.assertTrue(tm_2, f"Expected conditional tmSet /api/hists?mins=1440, got {req_log}")
                self.assertEqual(tm_2[-1]["status"], 304)
                self.assertTrue(tm_2[-1]["inm"])
                self.assertEqual(page.evaluate("HISTS_REV"), rev_after_tm1)

                self.assertEqual(page_errors, [])
                browser.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            deck_server.RFDB = orig_rfdb
            deck_server.SENT = orig_sent
            deck_server.AUTH_TOKEN = orig_tok
            deck_server.invalidate_s2_cache()
            deck_server.invalidate_graph_snapshot_cache()
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
