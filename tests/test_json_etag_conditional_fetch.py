#!/usr/bin/env python3
"""Integration, unit, and Playwright tests for JSON ETag helper and ES5 conditional fetch."""

import http.client
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_full_rf_db(db_path, base_now):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi INT)")
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (ts REAL, key TEXT, v INT)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")

    conn.execute(
        "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
        ("aa:bb:cc:dd:ee:01", "CORP_AP_01", 6, 2437, -54, "WPA2", "TestVendor", base_now - 3600, base_now - 60),
    )
    conn.execute(
        "INSERT INTO cells VALUES (?,?,?)",
        (base_now - 120 + 30, "ABSENT", json.dumps([{"pci": 101, "earfcn": 600, "rsrp": -78}])),
    )
    conn.execute(
        "INSERT INTO sib1 VALUES (?,?,?)",
        (base_now - 120 + 30, 101, json.dumps({"cell_id": 98765, "tac": 42, "mcc": 310, "mnc": 260})),
    )
    for i in range(6):
        ts = base_now - 1800 + i * 240 + 30
        conn.execute("INSERT INTO phy VALUES (?,?)", (ts, -75 + i))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (ts, "w:aa:bb:cc:dd:ee:01", -62 + i))
    conn.execute("INSERT INTO notes VALUES (?,?)", ("w:aa:bb:cc:dd:ee:01", "lobby ap"))
    conn.execute("INSERT INTO watch VALUES (?,?)", ("w:aa:bb:cc:dd:ee:01", base_now - 1000))
    conn.execute(
        "INSERT INTO events VALUES (?,?,?,?)",
        (base_now - 300, "wifi", "NEW_BSSID", "aa:bb:cc:dd:ee:01"),
    )
    conn.commit()
    conn.close()


class _MockHAStatesHandler(BaseHTTPRequestHandler):
    states_payload = [
        {
            "entity_id": "light.living_room",
            "state": "on",
            "attributes": {"friendly_name": "Living Room", "brightness": 180},
        }
    ]

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = json.dumps(self.states_payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class TestServerJsonEtagAnd304(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_etag_test_")
        self.base_now = float(int(time.time() // 60) * 60 + 10)
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_full_rf_db(self.db_path, self.base_now)

        self.sent_dir = os.path.join(self.tmpdir, "sent")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        self.assets_dir = os.path.join(self.tmpdir, "assets")
        for d in (self.sent_dir, self.ring_dir, self.usb_ring, self.assets_dir):
            os.makedirs(d, exist_ok=True)

        self.state_file = os.path.join(self.sent_dir, "deck_state.json")
        self.wd_file = os.path.join(self.sent_dir, "watchdog_state.json")
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "lte": "DIAG_LIVE_VIA_USB",
                    "wifi": "LIVE",
                    "wifi_networks": 1,
                    "lte_diag_bytes": 102400,
                    "lte_cells": [{"pci": 101, "earfcn": 600, "rsrp": -78}],
                },
                fh,
            )
        with open(self.wd_file, "w", encoding="utf-8") as fh:
            json.dump({"rules_active": ["NEW_BSSID"], "alerts": []}, fh)

        self.media_file = os.path.join(self.assets_dir, "sample.png")
        with open(self.media_file, "wb") as fh:
            fh.write(b"\x89PNG\r\n\x1a\n" + b"0123456789abcdef" * 8)

        self.ha_token_file = os.path.join(self.tmpdir, "ha_token")
        with open(self.ha_token_file, "w", encoding="utf-8") as fh:
            fh.write("mock-ha-token-12345")

        self.ha_srv = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAStatesHandler)
        self.ha_thread = threading.Thread(target=self.ha_srv.serve_forever, daemon=True)
        self.ha_thread.start()

        self.token = "etag-test-token-0123456789abcdef01234567"
        self._orig = {
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "DECK_DIR": deck_server.DECK_DIR,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "HA_URL": deck_server.HA_URL,
            "HA_TOKEN_FILE": deck_server.HA_TOKEN_FILE,
            "S2_CACHE_TTL": deck_server.S2_CACHE_TTL,
        }
        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring
        deck_server.DECK_DIR = self.tmpdir
        deck_server.AUTH_TOKEN = self.token
        deck_server.HA_URL = f"http://127.0.0.1:{self.ha_srv.server_port}"
        deck_server.HA_TOKEN_FILE = self.ha_token_file
        deck_server.S2_CACHE_TTL = 0.0
        deck_server.invalidate_s2_cache()

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.srv_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.srv_thread.start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.ha_srv.shutdown()
        self.ha_srv.server_close()
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        deck_server.invalidate_s2_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _req(self, path, headers=None, auth=True):
        hdrs = dict(headers or {})
        if auth:
            hdrs.setdefault("Authorization", f"Bearer {self.token}")
        conn = http.client.HTTPConnection("127.0.0.1", self.srv.server_port, timeout=5)
        try:
            conn.request("GET", path, headers=hdrs)
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
        finally:
            conn.close()

    def test_all_target_routes_emit_etag_private_no_cache_and_handle_304_variants(self):
        routes = [
            "/api/stage2",
            "/api/hists",
            "/api/hists?mins=1440",
            "/api/insights",
            "/api/meta",
            "/api/hist",
            "/api/field",
            "/api/contact?key=w%3Aaa%3Abb%3Acc%3Add%3Aee%3A01",
            "/ham/api/states?scope=map",
        ]
        for path in routes:
            with self.subTest(path=path):
                status, hdrs, body = self._req(path)
                self.assertEqual(status, 200)
                etag = hdrs.get("etag", "")
                self.assertTrue(
                    etag.startswith('"') and etag.endswith('"') and len(etag) >= 10,
                    f"Expected strong quoted ETag on {path}, got {etag!r}",
                )
                self.assertEqual(hdrs.get("cache-control"), "private, no-cache")
                parsed = json.loads(body.decode("utf-8"))
                self.assertIsNotNone(parsed)

                # Exact ETag, weak ETag, comma-separated tag list, and wildcard *
                for inm in (etag, f"W/{etag}", f'"other-tag", {etag}, "another"', "*"):
                    st304, h304, b304 = self._req(path, headers={"If-None-Match": inm})
                    self.assertEqual(st304, 304, f"{path} failed 304 for If-None-Match={inm!r}")
                    self.assertEqual(b304, b"", f"{path} returned non-empty body on 304")
                    self.assertEqual(h304.get("etag"), etag)
                    self.assertEqual(h304.get("cache-control"), "private, no-cache")

                # Non-matching ETag returns 200
                st_miss, h_miss, b_miss = self._req(path, headers={"If-None-Match": '"does-not-match"'})
                self.assertEqual(st_miss, 200)
                self.assertEqual(h_miss.get("etag"), etag)
                self.assertTrue(len(b_miss) > 0)

    def test_volatile_clock_fields_excluded_from_etag_but_present_in_200_payload(self):
        t_clock = [self.base_now]

        def fake_time():
            return t_clock[0]

        with mock.patch("time.time", side_effect=fake_time):
            st1, h1_ins, b1_ins = self._req("/api/insights")
            st1_f, h1_fld, b1_fld = self._req("/api/field")
            st1_s2, h1_s2, b1_s2 = self._req("/api/stage2")
            self.assertEqual((st1, st1_f, st1_s2), (200, 200, 200))

            ins_obj = json.loads(b1_ins.decode("utf-8"))
            self.assertIn("now", ins_obj)
            contact_ins = ins_obj["contacts"]["w:aa:bb:cc:dd:ee:01"]
            self.assertIn("last_ago", contact_ins)
            self.assertIn("close_ago", contact_ins)

            fld_obj = json.loads(b1_fld.decode("utf-8"))
            self.assertIn("t0", fld_obj)
            self.assertIn("t1", fld_obj)

            s2_obj = json.loads(b1_s2.decode("utf-8"))
            self.assertIn("ts", s2_obj)

            # Advance wall clock by 12 seconds (within same minute bucket) without changing DB
            t_clock[0] = self.base_now + 12.0
            deck_server.invalidate_s2_cache()

            for path, etag in (
                ("/api/insights", h1_ins["etag"]),
                ("/api/field", h1_fld["etag"]),
                ("/api/stage2", h1_s2["etag"]),
            ):
                st304, h304, b304 = self._req(path, headers={"If-None-Match": etag})
                self.assertEqual(st304, 304, f"{path} ETag drifted when clock advanced by 12s")
                self.assertEqual(b304, b"")
                self.assertEqual(h304.get("etag"), etag)

    def test_mutations_invalidate_etag_and_return_200_with_updated_json(self):
        # 1. Stage2 file mutation
        _, h_s2_1, _ = self._req("/api/stage2")
        with open(self.state_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "lte": "DIAG_LIVE_VIA_USB",
                    "wifi": "LIVE",
                    "wifi_networks": 2,
                    "lte_diag_bytes": 204800,
                    "lte_cells": [{"pci": 101, "earfcn": 600, "rsrp": -72}],
                },
                fh,
            )
        deck_server.invalidate_s2_cache()
        st_s2_2, h_s2_2, b_s2_2 = self._req("/api/stage2", headers={"If-None-Match": h_s2_1["etag"]})
        self.assertEqual(st_s2_2, 200)
        self.assertNotEqual(h_s2_2["etag"], h_s2_1["etag"])
        self.assertEqual(json.loads(b_s2_2.decode("utf-8"))["state"]["wifi_networks"], 2)

        # 2. SQLite note + watch + rssi_hist + phy mutations
        _, h_contact_1, _ = self._req("/api/contact?key=w%3Aaa%3Abb%3Acc%3Add%3Aee%3A01")
        _, h_meta_1, _ = self._req("/api/meta")
        _, h_hists_1, _ = self._req("/api/hists")
        _, h_hist_1, _ = self._req("/api/hist")
        _, h_ins_1, _ = self._req("/api/insights")

        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE notes SET txt=? WHERE key=?", ("updated note", "w:aa:bb:cc:dd:ee:01"))
        conn.execute("INSERT INTO watch VALUES (?,?)", ("w:aa:bb:cc:dd:ee:02", self.base_now))
        conn.execute("INSERT INTO rssi_hist VALUES (?,?,?)", (self.base_now - 30, "w:aa:bb:cc:dd:ee:01", -48))
        conn.execute("INSERT INTO phy VALUES (?,?)", (self.base_now - 30, -61))
        conn.commit()
        conn.close()

        for path, old_etag in (
            ("/api/contact?key=w%3Aaa%3Abb%3Acc%3Add%3Aee%3A01", h_contact_1["etag"]),
            ("/api/meta", h_meta_1["etag"]),
            ("/api/hists", h_hists_1["etag"]),
            ("/api/hist", h_hist_1["etag"]),
            ("/api/insights", h_ins_1["etag"]),
        ):
            st2, h2, b2 = self._req(path, headers={"If-None-Match": old_etag})
            self.assertEqual(st2, 200, f"{path} should return 200 after SQLite mutation")
            self.assertNotEqual(h2["etag"], old_etag)
            self.assertTrue(len(b2) > 0)

    def test_send_file_range_uses_etag_matches_for_weak_list_and_wildcard(self):
        path = "/assets/sample.png"
        st, hdrs, body = self._req(path)
        self.assertEqual(st, 200)
        etag = hdrs.get("etag", "")
        self.assertTrue(etag.startswith('"') and etag.endswith('"'))
        self.assertTrue(len(body) > 16)

        for inm in (etag, f"W/{etag}", f'"nope", W/{etag}, "other"', "*"):
            st304, h304, b304 = self._req(path, headers={"If-None-Match": inm})
            self.assertEqual(st304, 304, f"_send_file_range failed 304 for If-None-Match={inm!r}")
            self.assertEqual(b304, b"")
            self.assertEqual(h304.get("etag"), etag)

        # Range request bypasses 304 and serves 206
        st206, _, b206 = self._req(path, headers={"If-None-Match": etag, "Range": "bytes=0-7"})
        self.assertEqual(st206, 206)
        self.assertEqual(len(b206), 8)

    def test_non_etag_and_auth_error_preserve_no_store(self):
        st_unauth, h_unauth, _ = self._req("/api/meta", auth=False)
        self.assertEqual(st_unauth, 401)
        self.assertEqual(h_unauth.get("cache-control"), "no-store")

        st_logs, h_logs, _ = self._req("/api/logs")
        self.assertEqual(st_logs, 200)
        self.assertEqual(h_logs.get("cache-control"), "no-store")
        self.assertNotIn("etag", h_logs)


class TestFrontendConditionalFetchAndPlaywright(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_etag_pw_")
        cls.base_now = float(int(time.time() // 60) * 60 + 10)
        cls.db_path = os.path.join(cls.tmpdir, "rf.db")
        _init_full_rf_db(cls.db_path, cls.base_now)

        cls.sent_dir = os.path.join(cls.tmpdir, "sent")
        cls.ring_dir = os.path.join(cls.tmpdir, "ring")
        cls.usb_ring = os.path.join(cls.tmpdir, "usb_ring")
        for d in (cls.sent_dir, cls.ring_dir, cls.usb_ring):
            os.makedirs(d, exist_ok=True)
        with open(os.path.join(cls.sent_dir, "deck_state.json"), "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "lte": "DIAG_LIVE_VIA_USB",
                    "wifi": "LIVE",
                    "wifi_networks": 1,
                    "lte_diag_bytes": 102400,
                    "lte_cells": [{"pci": 101, "earfcn": 600, "rsrp": -78}],
                },
                fh,
            )
        with open(os.path.join(cls.sent_dir, "watchdog_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"rules_active": ["NEW_BSSID"], "alerts": []}, fh)

        cls.token = "pw-etag-token-0123456789abcdef0123456789"
        cls._orig = {
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "DECK_DIR": deck_server.DECK_DIR,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
        }
        deck_server.RFDB = cls.db_path
        deck_server.SENT = cls.sent_dir
        deck_server.RING_DIR = cls.ring_dir
        deck_server.USB_RING = cls.usb_ring
        deck_server.DECK_DIR = DECK_DIR
        deck_server.AUTH_TOKEN = cls.token
        deck_server.invalidate_s2_cache()

        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.srv_thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.srv_thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"],
        )

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.close()
        finally:
            cls.pw.stop()
            cls.srv.shutdown()
            cls.srv.server_close()
            for k, v in cls._orig.items():
                setattr(deck_server, k, v)
            deck_server.invalidate_s2_cache()
            shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def test_fetch_json_etag_is_strict_es5(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        start = html.index("var _JSON_ETAGS={};")
        end = html.index("var M=null,", start)
        snippet = html[start:end]
        for pat, label in (
            (r"\blet\b", "let"),
            (r"\bconst\b", "const"),
            (r"=>", "arrow function"),
            (r"\basync\b", "async"),
            (r"\bawait\b", "await"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\bclass\b", "class"),
        ):
            self.assertIsNone(re.search(pat, snippet), f"Non-ES5 {label} in fetchJsonEtag: {snippet}")

    def test_browser_fetch_json_etag_200_304_and_skip_redraw(self):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        # Stub WebSocket so HTTP polling is exercised deterministically
        page.add_init_script(
            """
            window.WebSocket = function() {
                this.readyState = 1;
                this.close = function() {};
                this.send = function() {};
            };
            """
        )

        statuses = {}

        def on_response(resp):
            for ep in ("/api/stage2", "/api/meta", "/api/hists", "/api/insights", "/api/hist", "/api/field", "/api/contact"):
                if ep in resp.url:
                    statuses.setdefault(ep, []).append(resp.status)

        page.on("response", on_response)
        page.goto(
            f"http://127.0.0.1:{self.srv.server_port}/?token={self.token}",
            wait_until="domcontentloaded",
        )
        page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")

        # Exercise fetchJsonEtag directly against live server across all target endpoints
        result = page.evaluate(
            """
            async function() {
                var endpoints = [
                    "/api/stage2",
                    "/api/meta",
                    "/api/hists",
                    "/api/insights",
                    "/api/hist",
                    "/api/field",
                    "/api/contact?key=w%3Aaa%3Abb%3Acc%3Add%3Aee%3A01"
                ];
                // Clear client cache to test fresh 200 -> 304 sequence cleanly
                for (var k in _JSON_ETAGS) delete _JSON_ETAGS[k];
                var out = {};
                for (var i = 0; i < endpoints.length; i++) {
                    var u = endpoints[i];
                    var r1 = await fetchJsonEtag(u);
                    var r2 = await fetchJsonEtag(u);
                    out[u] = {
                        firstNotMod: r1.notModified,
                        firstHasData: r1.data !== null && typeof r1.data === "object",
                        secondNotMod: r2.notModified,
                        secondDataIsNull: r2.data === null,
                        cachedEtag: _JSON_ETAGS[u] || ""
                    };
                }
                return out;
            }
            """
        )
        for ep, info in result.items():
            self.assertFalse(info["firstNotMod"], f"{ep} first call should be 200")
            self.assertTrue(info["firstHasData"], f"{ep} first call should parse JSON")
            self.assertTrue(info["secondNotMod"], f"{ep} second call should be 304")
            self.assertTrue(info["secondDataIsNull"], f"{ep} second call should not parse JSON")
            self.assertTrue(info["cachedEtag"].startswith('"'), f"{ep} should cache ETag")

        # Verify callers skip redraws on 304
        redraw_check = page.evaluate(
            """
            async function() {
                // Seed state with a 200 first
                for (var k in _JSON_ETAGS) delete _JSON_ETAGS[k];
                var s2 = await fetchJsonEtag("/api/stage2");
                M = s2.data;
                render();

                var renderCalls = 0;
                var origRender = render;
                render = function() { renderCalls++; origRender(); };

                // Prime /api/insights, /api/hist, /api/hists, /api/meta
                fetchINS();
                fetchHist();
                fm();
                await new Promise(function(r){ setTimeout(r, 250); });
                var afterFirst = renderCalls;

                // Second wave hits 304 and must NOT trigger additional render() calls
                fetchINS();
                fetchHist();
                fm();
                await new Promise(function(r){ setTimeout(r, 250); });
                var afterSecond = renderCalls;

                render = origRender;
                return { afterFirst: afterFirst, afterSecond: afterSecond };
            }
            """
        )
        self.assertGreaterEqual(redraw_check["afterFirst"], 1)
        self.assertEqual(
            redraw_check["afterSecond"],
            redraw_check["afterFirst"],
            "304 responses should skip render() redraws",
        )

        # Capture screenshot for visual verification
        page.screenshot(path="/tmp/etag_dashboard.png")
        self.assertEqual(page_errors, [], f"Unexpected browser page errors: {page_errors}")
        context.close()


if __name__ == "__main__":
    unittest.main()
