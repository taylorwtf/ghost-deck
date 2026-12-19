#!/usr/bin/env python3
"""Tests for HTTP 500 JSON error responses and the client link state machine."""

import json
import os
import sqlite3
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
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes (key TEXT PRIMARY KEY, txt TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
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


class _ServerTestBase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_link_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "test-link-state-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_ring = deck_server.RING_DIR
        self._orig_acks = deck_server.ACKS_FILE
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.ACKS_FILE = self.acks_file
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token
        deck_server.invalidate_s2_cache()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.RING_DIR = self._orig_ring
        deck_server.ACKS_FILE = self._orig_acks
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file

    def _get(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)


class TestServerJsonErrors(_ServerTestBase):
    def test_five_endpoints_return_http_500_with_valid_json_on_exception(self):
        err_msg = 'db "locked" failure\\path\nline2'

        cases = [
            ("/api/stage2", "s2_bundle"),
            ("/api/field", "field_bundle"),
            ("/api/insights", "insights_bundle"),
            ("/api/hist", "hist_bundle"),
        ]
        for path, fn_name in cases:
            with self.subTest(endpoint=path):
                deck_server.invalidate_s2_cache()
                with mock.patch.object(deck_server, fn_name, side_effect=RuntimeError(err_msg)):
                    with self.assertLogs("deck_server", level="ERROR"):
                        status, body, headers = self._get(path)
                self.assertEqual(status, 500)
                self.assertIn("application/json", headers.get("Content-Type", ""))
                parsed = json.loads(body.decode("utf-8"))
                self.assertEqual(parsed, {"error": "internal server error"})

        with self.subTest(endpoint="/api/exports"):
            with mock.patch.object(deck_server.os, "listdir", side_effect=RuntimeError(err_msg)):
                with self.assertLogs("deck_server", level="ERROR"):
                    status, body, headers = self._get("/api/exports")
            self.assertEqual(status, 500)
            self.assertIn("application/json", headers.get("Content-Type", ""))
            parsed = json.loads(body.decode("utf-8"))
            self.assertEqual(parsed, {"error": "internal server error"})

    def test_stage2_healthy_response_preserves_schema(self):
        status, body, _ = self._get("/api/stage2")
        self.assertEqual(status, 200)
        parsed = json.loads(body.decode("utf-8"))
        self.assertNotIn("error", parsed)
        for key in ("state", "watchdog", "wifi", "ring"):
            self.assertIn(key, parsed)


class TestClientLinkStateMachine(_ServerTestBase):
    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
        except ImportError as exc:
            raise unittest.SkipTest(f"playwright not installed: {exc}")

    def _sample_payload(self, ssid="GHOST-TEST-AP"):
        now = time.time()
        return {
            "state": {
                "lte": "DIAG_LIVE_VIA_USB",
                "wifi": "LIVE",
                "ble": "STANDBY",
                "gnss": "STANDBY",
                "rtl_sdr": "STANDBY",
                "lte_diag_bytes": 40960,
                "wifi_networks": 1,
                "lte_cells": [
                    {"pci": 101, "earfcn": 66486, "rsrp": -72, "t": now, "src": "diag"}
                ],
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            },
            "watchdog": {"alerts": [], "rules_active": ["NEW_BSSID"]},
            "wifi": [
                {
                    "bssid": "aa:bb:cc:dd:ee:01",
                    "ssid": ssid,
                    "chan": 6,
                    "mhz": 2437,
                    "rssi": -58,
                    "cipher": "WPA2",
                    "first": now - 60,
                    "last": now,
                }
            ],
            "ring": [],
            "mib": None,
            "paging": None,
            "phy": {"last_rssi": -68, "vals": [-70, -69, -68]},
            "ha_ts": now - 15,
            "cells_n": 1,
            "gnss_n": 0,
        }

    def test_cached_boot_failover_staleness_and_http_error(self):
        from playwright.sync_api import sync_playwright

        cached_payload = self._sample_payload(ssid="CACHED-AP")
        live_payload = self._sample_payload(ssid="LIVE-POLL-AP")
        stage2_mode = {"fail": False}

        def fake_s2():
            if stage2_mode["fail"]:
                raise RuntimeError('db "locked" failure')
            return live_payload

        with mock.patch.object(deck_server, "s2_bundle", side_effect=fake_s2), \
             mock.patch.object(deck_server, "wifi_rows", return_value=live_payload["wifi"]):
            with sync_playwright() as p:
                browser = p.chromium.launch(args=["--no-sandbox", "--disable-dev-shm-usage"])
                context = browser.new_context(viewport={"width": 1280, "height": 800})
                page = context.new_page()

                # Seed localStorage cache and stub WebSocket so we can deterministically test
                # cached boot -> HTTP poll failover -> HTTP 500 error -> WS LIVE -> WS stall.
                cached_json = json.dumps({
                    "ts": int((time.time() - 120) * 1000),
                    "M": cached_payload,
                    "OCC": {"2.4G": 1, "SUB5": 0, "5G": 0},
                    "PRES": 1,
                    "WATCH": {},
                    "INS": None,
                })
                page.add_init_script(f"""
                    localStorage.setItem("deck_swr_v1", {json.dumps(cached_json)});
                    window.__wsInstances = [];
                    window.WebSocket = function(url) {{
                        var self = {{
                            url: url,
                            readyState: 1,
                            close: function() {{ if (self.onclose) self.onclose(); }},
                            send: function() {{}}
                        }};
                        window.__wsInstances.push(self);
                        return self;
                    }};
                """)

                page.goto(self.base_url + "/", wait_until="domcontentloaded")
                page.wait_for_selector("#rbLink", timeout=5000)

                # 1. Cached boot shows CACHED banner and does NOT show WS LIVE.
                boot_state = page.evaluate("""() => ({
                    isCached: IS_CACHED,
                    linkMode: LINK.mode,
                    sub: document.getElementById("sub").textContent,
                    rbLink: document.querySelector("#rbLink .rb-v").textContent
                })""")
                self.assertTrue(boot_state["isCached"])
                self.assertEqual(boot_state["linkMode"], "cached")
                self.assertIn("CACHED", boot_state["sub"])
                self.assertIn("SYNC", boot_state["sub"])
                self.assertNotEqual(boot_state["rbLink"], "WS LIVE")

                # 2. Fail WebSocket twice -> poll() runs and receives HTTP 200 valid /api/stage2.
                page.evaluate("""() => {
                    window.WCL = 1;
                    window.__wsInstances[0].onclose();
                }""")
                page.wait_for_function(
                    '() => !IS_CACHED && LINK.mode === "http_poll" && document.querySelector("#rbLink .rb-v").textContent === "HTTP POLL"',
                    timeout=5000,
                )
                page.wait_for_function(
                    '() => { var c = JSON.parse(localStorage.getItem("deck_swr_v1") || "{}"); return c.M && c.M.wifi && c.M.wifi[0] && c.M.wifi[0].ssid === "LIVE-POLL-AP"; }',
                    timeout=5000,
                )
                poll_state = page.evaluate("""() => ({
                    isCached: IS_CACHED,
                    linkMode: LINK.mode,
                    lastMsg: lastMsg,
                    sub: document.getElementById("sub").textContent,
                    lightCls: document.getElementById("light").className,
                    rbLink: document.querySelector("#rbLink .rb-v").textContent,
                    rbLinkCls: document.getElementById("rbLink").className,
                    ssid: M && M.wifi && M.wifi[0] ? M.wifi[0].ssid : null,
                    savedCache: JSON.parse(localStorage.getItem("deck_swr_v1") || "{}")
                })""")
                self.assertFalse(poll_state["isCached"])
                self.assertEqual(poll_state["linkMode"], "http_poll")
                self.assertNotIn("CACHED", poll_state["sub"])
                self.assertEqual(poll_state["rbLink"], "HTTP POLL")
                self.assertIn("st-live", poll_state["rbLinkCls"])
                self.assertEqual(poll_state["ssid"], "LIVE-POLL-AP")
                self.assertEqual(poll_state["savedCache"]["M"]["wifi"][0]["ssid"], "LIVE-POLL-AP")

                # 3. Backend raises RuntimeError('db "locked" failure') -> HTTP 500 JSON error.
                # poll() must reject payload, preserve M and lastMsg, and show FEED ERROR + HTTP ERR.
                prior_last_msg = poll_state["lastMsg"]
                stage2_mode["fail"] = True
                deck_server.invalidate_s2_cache()
                with self.assertLogs("deck_server", level="ERROR"):
                    page.evaluate("() => poll()")
                    page.wait_for_function(
                        '() => LINK.mode === "error" && document.querySelector("#rbLink .rb-v").textContent === "HTTP ERR"',
                        timeout=5000,
                    )
                err_state = page.evaluate("""() => ({
                    linkMode: LINK.mode,
                    linkErr: LINK.err,
                    lastMsg: lastMsg,
                    sub: document.getElementById("sub").textContent,
                    lightCls: document.getElementById("light").className,
                    rbLink: document.querySelector("#rbLink .rb-v").textContent,
                    rbLinkCls: document.getElementById("rbLink").className,
                    ssid: M && M.wifi && M.wifi[0] ? M.wifi[0].ssid : null
                })""")
                self.assertEqual(err_state["linkMode"], "error")
                self.assertEqual(err_state["linkErr"], "internal server error")
                self.assertEqual(err_state["lastMsg"], prior_last_msg)
                self.assertEqual(err_state["ssid"], "LIVE-POLL-AP")
                self.assertIn("FEED ERROR", err_state["sub"])
                self.assertEqual(err_state["lightCls"], "alert")
                self.assertEqual(err_state["rbLink"], "HTTP ERR")
                self.assertIn("st-err", err_state["rbLinkCls"])

                # 4. Active WS LIVE -> >20s silence -> tickClock() transitions to LINK DOWN / WS DOWN
                # without re-rendering #cb contact rows.
                stage2_mode["fail"] = False
                ws_payload_json = json.dumps(live_payload)
                page.evaluate(f"""(payloadStr) => {{
                    window.__wsInstances[0].onmessage({{ data: payloadStr }});
                }}""", ws_payload_json)
                ws_live_state = page.evaluate("""() => {
                    var row = document.querySelector("#cb .row");
                    if (row) row.__sentinel = "keep-me";
                    return {
                        linkMode: LINK.mode,
                        rbLink: document.querySelector("#rbLink .rb-v").textContent,
                        hasRow: !!row
                    };
                }""")
                self.assertEqual(ws_live_state["linkMode"], "ws_live")
                self.assertEqual(ws_live_state["rbLink"], "WS LIVE")
                self.assertTrue(ws_live_state["hasRow"])

                # Age lastMsg past 20s and invoke tickClock()
                stall_state = page.evaluate("""() => {
                    lastMsg = Date.now() - 25000;
                    tickClock();
                    var row = document.querySelector("#cb .row");
                    return {
                        linkMode: LINK.mode,
                        linkStale: LINK.stale,
                        sub: document.getElementById("sub").textContent,
                        lightCls: document.getElementById("light").className,
                        rbLink: document.querySelector("#rbLink .rb-v").textContent,
                        rbLinkCls: document.getElementById("rbLink").className,
                        sentinelPreserved: row ? row.__sentinel === "keep-me" : false
                    };
                }""")
                self.assertEqual(stall_state["linkMode"], "down")
                self.assertTrue(stall_state["linkStale"])
                self.assertIn("LINK DOWN", stall_state["sub"])
                self.assertEqual(stall_state["lightCls"], "alert")
                self.assertEqual(stall_state["rbLink"], "WS DOWN")
                self.assertIn("st-err", stall_state["rbLinkCls"])
                self.assertTrue(stall_state["sentinelPreserved"])

                browser.close()


if __name__ == "__main__":
    unittest.main()
