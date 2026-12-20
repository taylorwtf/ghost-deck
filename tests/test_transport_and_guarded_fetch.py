#!/usr/bin/env python3
"""Tests for unified ES5 transport controller, WS error heartbeats, and fetchJsonGuarded."""

import base64
import http.server
import json
import os
import re
import socket
import socketserver
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DECK_DIR, **kwargs)

    def log_message(self, format, *args):
        pass


class _ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


def _ws_connect(port, token):
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    req = (
        f"GET /ws?token={token} HTTP/1.1\r\n"
        f"Host: 127.0.0.1:{port}\r\n"
        f"Origin: http://127.0.0.1:{port}\r\n"
        f"Upgrade: websocket\r\n"
        f"Connection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\n"
        f"Sec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(req.encode("utf-8"))
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise RuntimeError("WS handshake closed prematurely")
        buf += chunk
    head, rest = buf.split(b"\r\n\r\n", 1)
    if b"101 " not in head.split(b"\r\n", 1)[0]:
        raise RuntimeError(f"WS upgrade failed: {head!r}")
    return sock, bytearray(rest)


def _ws_recv_frame(sock, buf, timeout=3.0):
    sock.settimeout(timeout)

    def _read_exact(n):
        while len(buf) < n:
            chunk = sock.recv(4096)
            if not chunk:
                raise EOFError("WS connection closed")
            buf.extend(chunk)
        out = bytes(buf[:n])
        del buf[:n]
        return out

    b0, b1 = _read_exact(2)
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _read_exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _read_exact(8))[0]
    payload = _read_exact(length)
    return b0 & 0x0F, payload


def _sample_stage2():
    now = time.time()
    return {
        "state": {
            "lte": "DIAG_LIVE_VIA_USB",
            "wifi": "SCANNING",
            "ble": "STANDBY",
            "gnss": "STANDBY",
            "rtl_sdr": "STANDBY",
            "lte_diag_bytes": 512000,
            "wifi_networks": 1,
            "lte_cells": [
                {
                    "pci": 101,
                    "earfcn": 600,
                    "rsrp": -78,
                    "t": now - 2,
                    "src": "diag",
                    "mib": {"dl_bw": "10MHz", "phich": "1/6"},
                }
            ],
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        },
        "watchdog": {"alerts": [], "rules_active": ["NEW_BSSID"]},
        "wifi": [
            {
                "bssid": "aa:bb:cc:dd:ee:01",
                "ssid": "CORP_AP_01",
                "mhz": 2437,
                "chan": 6,
                "rssi": -54,
                "cipher": "WPA2",
                "first": now - 1200,
                "last": now - 2,
            }
        ],
        "phy": {"last_rssi": -72, "vals": [-74, -73, -72, -71]},
        "ring": [{"name": "ring_0.dlf", "size": 1048576}],
        "ha_ts": now - 10,
        "cells_n": 1,
        "gnss_n": 0,
    }


class TestWsErrorHeartbeatBackend(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ws_err_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS wifi "
            "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
        )
        conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
        conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
        conn.commit()
        conn.close()

        self.sent_dir = os.path.join(self.tmpdir, "sent")
        os.makedirs(self.sent_dir, exist_ok=True)
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"lte": "STANDBY", "wifi": "LIVE", "lte_cells": []}, fh)
        with open(os.path.join(self.sent_dir, "watchdog_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"rules_active": [], "alerts": []}, fh)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring, exist_ok=True)

        self.token = "ws-err-heartbeat-token-0123456789abcdef"
        self._orig = {
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "WS_POLL_INTERVAL": deck_server.WS_POLL_INTERVAL,
            "WS_HEARTBEAT_INTERVAL": deck_server.WS_HEARTBEAT_INTERVAL,
            "get_s2_snapshot": deck_server.get_s2_snapshot,
        }
        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring
        deck_server.AUTH_TOKEN = self.token
        deck_server.WS_POLL_INTERVAL = 0.05
        deck_server.WS_HEARTBEAT_INTERVAL = 5.0
        deck_server.invalidate_s2_cache()

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        deck_server.invalidate_s2_cache()

    def test_ws_emits_structured_error_heartbeat_when_get_s2_snapshot_raises(self):
        orig_snapshot = self._orig["get_s2_snapshot"]
        should_fail = {"flag": True}

        def flaky_snapshot():
            if should_fail["flag"]:
                raise RuntimeError("simulated snapshot error")
            return orig_snapshot()

        deck_server.get_s2_snapshot = flaky_snapshot

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        sock = None
        try:
            sock, buf = _ws_connect(port, self.token)
            _, raw1 = _ws_recv_frame(sock, buf, timeout=2.0)
            msg1 = json.loads(raw1.decode("utf-8"))
            self.assertNotEqual(msg1, {}, "Must not emit empty {} on snapshot exception")
            self.assertIs(msg1.get("hb"), True)
            self.assertIs(msg1.get("err"), True)
            self.assertIsInstance(msg1.get("ts"), (int, float))

            # Recover snapshot and confirm normal state frame arrives
            should_fail["flag"] = False
            got_state = False
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                _, raw_next = _ws_recv_frame(sock, buf, timeout=1.0)
                msg_next = json.loads(raw_next.decode("utf-8"))
                if not msg_next.get("hb") and isinstance(msg_next.get("state"), dict):
                    got_state = True
                    break
            self.assertTrue(got_state, "Expected valid state snapshot after recovery")
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            httpd.shutdown()
            httpd.server_close()


class TestEs5SyntaxAndBrowserTransport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = _ReusableTCPServer(("127.0.0.1", 0), _QuietHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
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
            cls.httpd.shutdown()
            cls.httpd.server_close()

    def test_transport_and_guarded_fetch_strict_es5_syntax(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        def extract(start, end):
            i = html.find(start)
            self.assertNotEqual(i, -1, f"Missing start marker: {start}")
            j = html.find(end, i)
            self.assertNotEqual(j, -1, f"Missing end marker: {end}")
            return html[i:j]

        snippets = {
            "fetchJsonGuarded": extract("var _IN_FLIGHT={};", "var _HUD_SVG_NS="),
            "loadExports": extract("function loadExports(){", "var ACTS=["),
            "transport": extract("var TRANSPORT=(function(){", "setTimeout(function(){if(!document.hidden"),
            "fetchINS": extract("function fetchINS(){", "var TREND_SLOPE_MIN="),
            "secondaryFetchers": extract("function fm(){", "window.ACKS={};"),
            "drawFPProv": extract("function drawFPProv(){", "var HUD_CONS="),
            "lifecycle": extract('document.addEventListener("visibilitychange"', "if(loadCache())"),
        }

        es6_patterns = [
            (r"\blet\b", "let"),
            (r"\bconst\b", "const"),
            (r"=>", "arrow function"),
            (r"\basync\b", "async"),
            (r"\bawait\b", "await"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\bclass\s+[A-Za-z_$]", "class"),
        ]
        for name, code in snippets.items():
            for pat, label in es6_patterns:
                self.assertIsNone(
                    re.search(pat, code),
                    f"Found non-ES5 {label} in {name}",
                )

    def _open_page_with_ws_mock(self, api_handler):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.add_init_script(
            """
            window.__wsInstances = [];
            window.__wsOpenCount = 0;
            window.__wsMaxConcurrent = 0;
            window.__wsAutoMode = "manual"; // "manual" | "fail" | "open"
            window.WebSocket = function(url) {
                var self = this;
                this.url = url;
                this.readyState = 0; // CONNECTING
                this.close = function() { this.readyState = 3; };
                this.send = function() {};
                this._triggerOpen = function() {
                    if (self.readyState === 3) return;
                    self.readyState = 1;
                    window.__wsOpenCount++;
                    if (self.onopen) self.onopen({});
                };
                this._triggerMessage = function(obj) {
                    if (self.onmessage) self.onmessage({ data: typeof obj === "string" ? obj : JSON.stringify(obj) });
                };
                this._triggerClose = function() {
                    self.readyState = 3;
                    if (self.onclose) self.onclose({});
                };
                window.__wsInstances.push(this);
                var active = 0;
                for (var i = 0; i < window.__wsInstances.length; i++) {
                    var s = window.__wsInstances[i];
                    if (s.readyState === 0 || s.readyState === 1) active++;
                }
                if (active > window.__wsMaxConcurrent) window.__wsMaxConcurrent = active;
                if (window.__wsAutoMode === "fail") {
                    setTimeout(function() { self._triggerClose(); }, 5);
                } else if (window.__wsAutoMode === "open") {
                    setTimeout(function() { self._triggerOpen(); }, 5);
                }
            };
            """
        )

        page.route("**/api/**", api_handler)
        page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded")
        page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")
        return context, page, page_errors

    def test_three_ws_closes_enter_polling_then_upgrade_back_to_ws_and_reset_counter(self):
        stage2_hits = []

        def api_handler(route):
            url = route.request.url
            if "/api/stage2" in url:
                stage2_hits.append(time.monotonic())
                body = _sample_stage2()
            elif "/api/meta" in url:
                body = {"watch": ["w:aa:bb:cc:dd:ee:01"], "occ": {"2.4G": 2}, "presence_1h": 1}
            elif "/api/estate" in url:
                body = {"battery_pct": 90, "usb_online": "1", "daemons_up": 4, "daemons_total": 4, "rfdb_bytes": 2097152, "alerts_n": 0, "uptime_s": 7200}
            else:
                body = {}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        context, page, page_errors = self._open_page_with_ws_mock(api_handler)
        try:
            # Speed up transport timers for deterministic test execution
            page.evaluate(
                """
                () => {
                    TRANSPORT.WS_RETRY_BASE_MS = 40;
                    TRANSPORT.WS_RETRY_MAX_MS = 120;
                    TRANSPORT.POLL_BASE_MS = 50;
                    TRANSPORT.POLL_MAX_MS = 200;
                    TRANSPORT.WS_UPGRADE_INTERVAL_MS = 110;
                    // Close socket 1
                    window.__wsInstances[0]._triggerClose();
                }
                """
            )
            # Wait for retry socket #2, then close it -> enters polling mode
            page.wait_for_function("() => window.__wsInstances.length >= 2")
            page.evaluate("() => window.__wsInstances[1]._triggerClose()")

            # Confirm polling mode started and /api/stage2 fired
            page.wait_for_function("() => TRANSPORT.mode === 'poll' && window.pollOn === 1")
            page.wait_for_timeout(80)
            self.assertGreaterEqual(len(stage2_hits), 1)

            # Wait for periodic WS upgrade probe #3 and fail it too (3rd consecutive close)
            page.wait_for_function("() => window.__wsInstances.length >= 3")
            page.evaluate("() => window.__wsInstances[2]._triggerClose()")
            wcl_after_3 = page.evaluate("() => ({ wcl: window.WCL, fails: TRANSPORT.wsFails, mode: TRANSPORT.mode })")
            self.assertEqual(wcl_after_3["wcl"], 3)
            self.assertEqual(wcl_after_3["fails"], 3)
            self.assertEqual(wcl_after_3["mode"], "poll")

            # Now allow the next upgrade probe (#4) to succeed
            page.evaluate("() => { window.__wsAutoMode = 'open'; }")
            page.wait_for_function("() => window.__wsInstances.length >= 4 && window.__wsOpenCount >= 1 && TRANSPORT.mode === 'ws'")

            state_after_open = page.evaluate(
                """
                () => ({
                    mode: TRANSPORT.mode,
                    wsFails: TRANSPORT.wsFails,
                    wcl: window.WCL,
                    pollFails: TRANSPORT.pollFails,
                    pollOn: window.pollOn,
                    maxConcurrent: window.__wsMaxConcurrent,
                })
                """
            )
            self.assertEqual(state_after_open["mode"], "ws")
            self.assertEqual(state_after_open["wsFails"], 0)
            self.assertEqual(state_after_open["wcl"], 0)
            self.assertEqual(state_after_open["pollFails"], 0)
            self.assertEqual(state_after_open["pollOn"], 0)
            self.assertEqual(state_after_open["maxConcurrent"], 1)

            # Verify HTTP polling stopped after returning to WebSocket
            hits_at_upgrade = len(stage2_hits)
            page.wait_for_timeout(200)
            self.assertEqual(len(stage2_hits), hits_at_upgrade)
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_hidden_document_pauses_polling_and_visibility_or_online_resumes_ws(self):
        stage2_hits = []

        def api_handler(route):
            if "/api/stage2" in route.request.url:
                stage2_hits.append(time.monotonic())
                body = _sample_stage2()
            else:
                body = {}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        context, page, page_errors = self._open_page_with_ws_mock(api_handler)
        try:
            page.evaluate(
                """
                () => {
                    TRANSPORT.WS_RETRY_BASE_MS = 30;
                    TRANSPORT.POLL_BASE_MS = 40;
                    TRANSPORT.WS_UPGRADE_INTERVAL_MS = 10000;
                    window.__wsInstances[0]._triggerClose();
                }
                """
            )
            page.wait_for_function("() => window.__wsInstances.length >= 2")
            page.evaluate("() => window.__wsInstances[1]._triggerClose()")
            page.wait_for_function("() => TRANSPORT.mode === 'poll'")
            page.wait_for_timeout(100)
            self.assertGreaterEqual(len(stage2_hits), 1)

            # Hide document -> polling must pause completely
            page.evaluate(
                """
                () => {
                    window.__isHidden = true;
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return window.__isHidden; }
                    });
                    document.dispatchEvent(new Event("visibilitychange"));
                }
                """
            )
            page.wait_for_timeout(60)
            hits_while_hidden_start = len(stage2_hits)
            page.wait_for_timeout(220)
            self.assertEqual(
                len(stage2_hits),
                hits_while_hidden_start,
                "Expected zero /api/stage2 polls while document.hidden is true",
            )

            # Become visible -> must immediately probe WebSocket
            ws_count_before = page.evaluate("() => window.__wsInstances.length")
            page.evaluate(
                """
                () => {
                    window.__isHidden = false;
                    document.dispatchEvent(new Event("visibilitychange"));
                }
                """
            )
            page.wait_for_function(f"() => window.__wsInstances.length === {ws_count_before + 1}")

            # Close that WS probe so we return to poll, then fire window 'online' -> must immediately probe WS
            page.evaluate("() => window.__wsInstances[window.__wsInstances.length - 1]._triggerClose()")
            ws_count_before_online = page.evaluate("() => window.__wsInstances.length")
            page.evaluate("() => window.dispatchEvent(new Event('online'))")
            page.wait_for_function(f"() => window.__wsInstances.length === {ws_count_before_online + 1}")
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_failed_http_polls_use_bounded_exponential_backoff(self):
        def api_handler(route):
            if "/api/stage2" in route.request.url:
                route.fulfill(status=500, content_type="application/json", body=json.dumps({"ok": False, "err": "down"}))
                return
            route.fulfill(status=200, content_type="application/json", body=json.dumps({}))

        context, page, page_errors = self._open_page_with_ws_mock(api_handler)
        try:
            delays = page.evaluate(
                """
                () => new Promise(function(resolve) {
                    var recorded = [];
                    var origSchedule = TRANSPORT.schedule;
                    // Intercept setTimeout delays scheduled by TRANSPORT
                    var origSetTimeout = window.setTimeout;
                    window.setTimeout = function(fn, ms) {
                        if (TRANSPORT.mode === "poll") recorded.push(ms);
                        return origSetTimeout.call(window, fn, Math.min(ms, 20));
                    };
                    TRANSPORT.POLL_BASE_MS = 1000;
                    TRANSPORT.POLL_MAX_MS = 5000;
                    TRANSPORT.WS_UPGRADE_INTERVAL_MS = 999999;
                    TRANSPORT.pollFails = 0;
                    TRANSPORT.mode = "poll";
                    poll();
                    var check = origSetTimeout.call(window, function waitLoop() {
                        if (recorded.length >= 4) {
                            TRANSPORT.pause();
                            window.setTimeout = origSetTimeout;
                            resolve(recorded.slice(0, 4));
                        } else {
                            origSetTimeout.call(window, waitLoop, 25);
                        }
                    }, 30);
                })
                """
            )
            # 1st fail -> 2000, 2nd fail -> 4000, 3rd fail -> capped 5000, 4th fail -> capped 5000
            self.assertEqual(delays, [2000, 4000, 5000, 5000])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_ws_error_heartbeat_and_empty_frame_preserve_state_and_cache(self):
        def api_handler(route):
            route.fulfill(status=200, content_type="application/json", body=json.dumps({}))

        context, page, page_errors = self._open_page_with_ws_mock(api_handler)
        try:
            snap = _sample_stage2()
            res = page.evaluate(
                """
                (snap) => {
                    localStorage.clear();
                    var sock = window.__wsInstances[0];
                    sock._triggerOpen();
                    sock._triggerMessage(snap);
                    saveCache(true);
                    var beforeM = JSON.stringify(M);
                    var beforeCache = localStorage.getItem("deck_swr_v1");

                    // Send server error heartbeat, empty object, invalid state, and array
                    sock._triggerMessage({ hb: true, err: true, ts: 1700000000 });
                    sock._triggerMessage({});
                    sock._triggerMessage({ state: null });
                    sock._triggerMessage([]);
                    saveCache(true);

                    return {
                        beforeM: beforeM,
                        afterM: JSON.stringify(M),
                        beforeCache: beforeCache,
                        afterCache: localStorage.getItem("deck_swr_v1"),
                    };
                }
                """,
                snap,
            )
            self.assertEqual(res["afterM"], res["beforeM"])
            self.assertEqual(
                json.loads(res["afterCache"])["M"],
                json.loads(res["beforeCache"])["M"],
            )
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_http_500_secondary_fetchers_do_not_corrupt_state_and_retry_immediately(self):
        fail_mode = {"on": False}
        hit_counts = {"exports": 0, "meta": 0, "estate": 0, "field_prov": 0}

        def api_handler(route):
            url = route.request.url
            err_body = json.dumps({"ok": False, "err": "simulated_500"})
            if "/api/exports" in url:
                hit_counts["exports"] += 1
                if fail_mode["on"]:
                    route.fulfill(status=500, content_type="application/json", body=err_body)
                    return
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"exports": [{"dir": "2026-12-20_0000", "tables": {"wifi": [10]}}], "returned": 1, "total": 1}),
                )
                return
            if "/api/meta" in url:
                hit_counts["meta"] += 1
                if fail_mode["on"]:
                    route.fulfill(status=500, content_type="application/json", body=err_body)
                    return
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"watch": ["w:aa:bb:cc:dd:ee:01"], "occ": {"2.4G": 7, "5G": 4}, "presence_1h": 5}),
                )
                return
            if "/api/estate" in url:
                hit_counts["estate"] += 1
                if fail_mode["on"]:
                    route.fulfill(status=500, content_type="application/json", body=err_body)
                    return
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "battery_pct": 88,
                        "usb_online": "1",
                        "daemons_up": 4,
                        "daemons_total": 4,
                        "rfdb_bytes": 10485760,
                        "alerts_n": 0,
                        "uptime_s": 3660,
                        "ts": time.time(),
                    }),
                )
                return
            if "/api/field_prov" in url:
                hit_counts["field_prov"] += 1
                if fail_mode["on"]:
                    route.fulfill(status=500, content_type="application/json", body=err_body)
                    return
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "fix_n": 2,
                        "streak": 0,
                        "nofix_n": 1,
                        "last_fix_ts": 1700000000,
                        "ring_n": 3,
                        "talk_n": 1,
                        "alerts_n": 0,
                    }),
                )
                return
            route.fulfill(status=200, content_type="application/json", body=json.dumps({}))

        context, page, page_errors = self._open_page_with_ws_mock(api_handler)
        try:
            # Seed valid live snapshot + initial valid secondary data
            page.evaluate(
                """
                (snap) => {
                    window.__wsInstances[0]._triggerOpen();
                    window.__wsInstances[0]._triggerMessage(snap);
                    fm();
                    fetchEST();
                    drawFPProv();
                }
                """,
                _sample_stage2(),
            )
            page.wait_for_function("() => Object.keys(WATCH).length === 1 && OCC['2.4G'] === 7")
            page.wait_for_function("() => document.getElementById('ebBatt').textContent.indexOf('88%') >= 0")
            page.wait_for_function("() => document.getElementById('fpProv').textContent.indexOf('FIXES 2') >= 0")

            # Capture visual verification screenshot of the healthy HUD
            page.screenshot(path="/tmp/deck_transport_verified.png", full_page=False)

            # Now return HTTP 500 JSON from all four endpoints
            fail_mode["on"] = True
            page.evaluate(
                """
                () => {
                    FXLOADED = false;
                    loadExports();
                    fm();
                    fetchEST();
                    drawFPProv();
                }
                """
            )
            page.wait_for_timeout(200)

            after_500 = page.evaluate(
                """
                () => ({
                    fxLoaded: FXLOADED,
                    watchKeys: Object.keys(WATCH),
                    occ: OCC,
                    lastExports: _LAST_FETCH.exports,
                    lastFm: _LAST_FETCH.fm,
                    lastEst: _LAST_FETCH.est,
                    lastFpProv: _LAST_FETCH.fpProv,
                    ebText: ["ebBatt", "ebUsb", "ebDaemon", "ebDb", "ebAlr", "ebUp", "ebMac"]
                        .map(function(id) { var el = document.getElementById(id); return el ? el.textContent : ""; })
                        .join(" | "),
                    fpProvText: document.getElementById("fpProv").textContent,
                })
                """
            )
            self.assertFalse(after_500["fxLoaded"], "FXLOADED must remain false after HTTP 500")
            self.assertEqual(after_500["watchKeys"], ["w:aa:bb:cc:dd:ee:01"], "WATCH must stay populated")
            self.assertEqual(after_500["occ"], {"2.4G": 7, "5G": 4}, "OCC must stay populated")
            self.assertIsNone(after_500["lastExports"])
            self.assertIsNone(after_500["lastFm"])
            self.assertIsNone(after_500["lastEst"])
            self.assertIsNone(after_500["lastFpProv"])
            self.assertNotIn("undefined", after_500["ebText"])
            self.assertNotIn("undefined", after_500["fpProvText"])

            # Recover endpoints to HTTP 200 -> tab switches / refreshStaleEndpoints() must retry immediately
            fail_mode["on"] = False
            before_retry = dict(hit_counts)
            page.evaluate(
                """
                () => {
                    setView("fx");
                    setView("field");
                    setView("hud");
                }
                """
            )
            page.wait_for_function("() => FXLOADED === true && _LAST_FETCH.exports > 0 && _LAST_FETCH.fm > 0 && _LAST_FETCH.est > 0 && _LAST_FETCH.fpProv > 0")
            self.assertGreater(hit_counts["exports"], before_retry["exports"])
            self.assertGreater(hit_counts["meta"], before_retry["meta"])
            self.assertGreater(hit_counts["estate"], before_retry["estate"])
            self.assertGreater(hit_counts["field_prov"], before_retry["field_prov"])

            # Verify in-flight deduplication: two simultaneous calls for the same key issue only 1 fetch
            dedup_count = page.evaluate(
                """
                () => new Promise(function(resolve) {
                    var origFetch = window.fetch;
                    var calls = 0;
                    var pendingResolve = null;
                    window.fetch = function(url) {
                        calls++;
                        return new Promise(function(res) { pendingResolve = res; });
                    };
                    delete _IN_FLIGHT.dedupTest;
                    fetchJsonGuarded("dedupTest", "/api/estate", function() {});
                    fetchJsonGuarded("dedupTest", "/api/estate", function() {});
                    var callsWhileInFlight = calls;
                    pendingResolve({ ok: true, json: function() { return Promise.resolve({ ok: true }); } });
                    setTimeout(function() {
                        window.fetch = origFetch;
                        resolve({ callsWhileInFlight: callsWhileInFlight, inFlightCleared: !_IN_FLIGHT.dedupTest });
                    }, 30);
                })
                """
            )
            self.assertEqual(dedup_count["callsWhileInFlight"], 1)
            self.assertTrue(dedup_count["inFlightCleared"])
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
