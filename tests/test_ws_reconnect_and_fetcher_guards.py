#!/usr/bin/env python3
"""Regression tests for WS reconnect/backoff, snapshot error heartbeats, and secondary fetcher guards."""

import base64
import http.server
import json
import os
import re
import shutil
import socket
import socketserver
import sqlite3
import struct
import subprocess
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

if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class _QuietStaticHandler(http.server.SimpleHTTPRequestHandler):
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


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    now = time.time()
    conn.execute(
        "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
        ("aa:bb:cc:dd:ee:01", "GuardAP", 6, 2437, -56, "WPA2", "TestVendor", now - 600, now - 2),
    )
    conn.commit()
    conn.close()


class TestWsSnapshotExceptionHeartbeat(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ws_err_hb_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)
        self.sent_dir = os.path.join(self.tmpdir, "sent")
        os.makedirs(self.sent_dir, exist_ok=True)
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"lte": "DIAG_LIVE_VIA_USB", "wifi": "LIVE", "lte_diag_bytes": 65536}, fh)
        with open(os.path.join(self.sent_dir, "watchdog_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"rules_active": [], "alerts": []}, fh)
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring, exist_ok=True)
        self.token = "ws-hb-err-token-0123456789abcdef01234567"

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
        deck_server.WS_POLL_INTERVAL = 0.08
        deck_server.WS_HEARTBEAT_INTERVAL = 10.0
        deck_server.invalidate_s2_cache()

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        deck_server.invalidate_s2_cache()

    def test_ws_sends_heartbeat_instead_of_empty_json_when_snapshot_raises(self):
        fail_flag = {"raise": False}
        orig_get_s2 = self._orig["get_s2_snapshot"]

        def flaky_snapshot():
            if fail_flag["raise"]:
                raise RuntimeError("simulated sqlite lock error")
            return orig_get_s2()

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
            self.assertIn("state", msg1)
            self.assertEqual(msg1["state"]["lte_diag_bytes"], 65536)

            fail_flag["raise"] = True
            _, raw2 = _ws_recv_frame(sock, buf, timeout=2.0)
            self.assertNotEqual(raw2, b"{}")
            msg2 = json.loads(raw2.decode("utf-8"))
            self.assertTrue(msg2.get("hb"))
            self.assertIsInstance(msg2.get("ts"), (int, float))
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            httpd.shutdown()
            httpd.server_close()


class TestEs5ComplianceStatic(unittest.TestCase):
    def test_index_html_inline_script_is_valid_es5(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, re.DOTALL)
        main_script = max(scripts, key=len)

        proc = subprocess.run(
            ["node", "--check"],
            input=main_script,
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")

        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            acorn_proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=main_script,
                text=True,
                capture_output=True,
                timeout=15,
            )
            self.assertEqual(
                acorn_proc.returncode,
                0,
                f"acorn --ecma5 failed: {acorn_proc.stderr}",
            )


class TestWsReconnectAndFetcherGuardsE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = _ReusableTCPServer(("127.0.0.1", 0), _QuietStaticHandler)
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

    def test_ws_onmessage_ignores_missing_state_and_preserves_cache(self):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.add_init_script(
            """
            window._wsConstructs = [];
            window.WebSocket = function(url) {
                var inst = {
                    url: url,
                    readyState: 0,
                    close: function() { this.readyState = 3; },
                    send: function() {}
                };
                window._wsConstructs.push(inst);
                return inst;
            };
            """
        )
        page.route(
            "**/api/**",
            lambda route: route.fulfill(status=200, content_type="application/json", body="{}"),
        )

        try:
            page.goto(f"http://127.0.0.1:{self.port}/index.html?boot=0", wait_until="domcontentloaded")
            page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")
            page.wait_for_function("() => window._wsConstructs.length >= 1")

            res = page.evaluate(
                """
                () => {
                    localStorage.clear();
                    var s = window._wsConstructs[0];
                    s.readyState = 1;
                    if (s.onopen) s.onopen();
                    s.onmessage({
                        data: JSON.stringify({
                            ts: 1700000100,
                            state: { lte: "DIAG_LIVE_VIA_USB", wifi: "SCANNING", lte_diag_bytes: 77777 },
                            watchdog: { alerts: [] },
                            wifi: [],
                            ring: []
                        })
                    });
                    saveCache(true);

                    // Deliver bad payloads: {}, {state: null}, and standard heartbeat
                    s.onmessage({ data: "{}" });
                    s.onmessage({ data: JSON.stringify({ state: null }) });
                    s.onmessage({ data: JSON.stringify({ hb: true, ts: 1700000105 }) });
                    saveCache(true);

                    var cached = JSON.parse(localStorage.getItem("deck_swr_v1") || "null");
                    return {
                        diagBytes: M && M.state ? M.state.lte_diag_bytes : null,
                        cachedDiagBytes: cached && cached.M && cached.M.state ? cached.M.state.lte_diag_bytes : null,
                    };
                }
                """
            )
            self.assertEqual(res["diagBytes"], 77777)
            self.assertEqual(res["cachedDiagBytes"], 77777)
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_poll_error_backoff_caps_at_30s_and_recovers_ws_within_60s(self):
        stage2_mode = {"status": 500, "hits": 0}
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.add_init_script(
            """
            window._wsConstructs = [];
            window._pollTimers = [];
            var _nativeSetTimeout = window.setTimeout;
            var _nativeClearTimeout = window.clearTimeout;
            window.setTimeout = function(fn, ms) {
                if (ms === 3000 || ms === 6000 || ms === 12000 || ms === 24000 || ms === 30000) {
                    var id = _nativeSetTimeout(function() {}, 600000);
                    window._pollTimers.push({ id: id, fn: fn, ms: ms, cleared: false, fired: false });
                    return id;
                }
                return _nativeSetTimeout.apply(window, arguments);
            };
            window.clearTimeout = function(id) {
                for (var i = 0; i < window._pollTimers.length; i++) {
                    if (window._pollTimers[i].id === id) window._pollTimers[i].cleared = true;
                }
                return _nativeClearTimeout.apply(window, arguments);
            };
            window.WebSocket = function(url) {
                var inst = {
                    url: url,
                    readyState: 0,
                    close: function() { this.readyState = 3; },
                    send: function() {}
                };
                window._wsConstructs.push(inst);
                return inst;
            };
            """
        )

        def handle_api(route):
            if "/api/stage2" in route.request.url:
                stage2_mode["hits"] += 1
                if stage2_mode["status"] != 200:
                    route.fulfill(
                        status=stage2_mode["status"],
                        content_type="application/json",
                        body=json.dumps({"ok": False, "err": "stage2_fail"}),
                    )
                    return
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "ts": 1700000200,
                            "state": {"lte": "DIAG_LIVE_VIA_USB", "wifi": "SCANNING", "lte_diag_bytes": 42424},
                            "watchdog": {"alerts": []},
                            "wifi": [],
                            "ring": [],
                        }
                    ),
                )
                return
            route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", handle_api)

        try:
            page.goto(f"http://127.0.0.1:{self.port}/index.html?boot=0", wait_until="domcontentloaded")
            page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")
            page.wait_for_function("() => window._wsConstructs.length >= 1")

            # Seed initial good M via WS, then trigger 2 consecutive disconnects -> enters poll()
            page.evaluate(
                """
                () => {
                    var s0 = window._wsConstructs[0];
                    s0.readyState = 1;
                    s0.onopen();
                    s0.onmessage({
                        data: JSON.stringify({
                            ts: 1700000199,
                            state: { lte: "DIAG_LIVE_VIA_USB", wifi: "SCANNING", lte_diag_bytes: 99999 },
                            watchdog: { alerts: [] },
                            wifi: [],
                            ring: []
                        })
                    });
                    window._pollTimers.length = 0;
                    s0.readyState = 3;
                    s0.onclose();
                    connect();
                    var s1 = window._wsConstructs[window._wsConstructs.length - 1];
                    s1.readyState = 3;
                    s1.onclose();
                }
                """
            )
            # 1st error -> 6000ms
            page.wait_for_function("() => window._pollTimers.length === 1")
            # Fire 2nd, 3rd, 4th errors -> 12000ms, 24000ms, 30000ms (capped at 30s, schedules connect())
            for expected_len in (2, 3, 4):
                page.evaluate(
                    """
                    () => {
                        var t = window._pollTimers[window._pollTimers.length - 1];
                        t.fired = true;
                        t.fn();
                    }
                    """
                )
                page.wait_for_function(f"() => window._pollTimers.length === {expected_len}")

            delays = page.evaluate("window._pollTimers.map(function(t){ return t.ms; })")
            self.assertEqual(delays, [6000, 12000, 24000, 30000])

            # 4th timer elapsed >= 60s so firing it must attempt connect() (WS recovery)
            ws_before = page.evaluate("window._wsConstructs.length")
            hits_before = stage2_mode["hits"]
            page.evaluate(
                """
                () => {
                    var t = window._pollTimers[window._pollTimers.length - 1];
                    t.fired = true;
                    t.fn();
                }
                """
            )
            self.assertEqual(page.evaluate("window._wsConstructs.length"), ws_before + 1)

            # Simulate WS endpoint restored -> onopen + heartbeat clears poll state and restores WS LIVE
            recovered = page.evaluate(
                """
                () => {
                    var s = window._wsConstructs[window._wsConstructs.length - 1];
                    s.readyState = 1;
                    s.onopen();
                    s.onmessage({ data: JSON.stringify({ hb: true, ts: 1700000200 }) });
                    var items = document.querySelectorAll("#ribbon .rb-item");
                    return {
                        wcl: window.WCL,
                        pollOn: window.pollOn,
                        pollT: _pollT,
                        pollErrN: _pollErrN,
                        pollElapsed: _pollElapsed,
                        diagBytes: M && M.state ? M.state.lte_diag_bytes : null,
                        linkText: items.length ? items[items.length - 1].querySelector(".rb-v").textContent : "",
                    };
                }
                """
            )
            self.assertEqual(recovered["wcl"], 0)
            self.assertEqual(recovered["pollOn"], 0)
            self.assertEqual(recovered["pollT"], 0)
            self.assertEqual(recovered["pollErrN"], 0)
            self.assertEqual(recovered["pollElapsed"], 0)
            self.assertEqual(recovered["diagBytes"], 99999)
            self.assertEqual(recovered["linkText"], "WS LIVE")
            self.assertEqual(stage2_mode["hits"], hits_before)

            page.screenshot(path="/tmp/ws_reconnect_recovery.png")
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_secondary_fetchers_reject_http_500_without_stamping_last_fetch(self):
        fail_mode = {"fail": True}
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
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

        now = time.time()

        def handle_api(route):
            url = route.request.url
            if fail_mode["fail"]:
                route.fulfill(
                    status=500,
                    content_type="application/json",
                    body=json.dumps({"ok": False, "err": "simulated_500"}),
                )
                return
            if "/api/exports" in url:
                body = {"exports": [{"dir": "2027-01-01", "tables": {"wifi": [5, "abc"]}}], "total": 1, "returned": 1}
            elif "/api/insights" in url:
                body = {"contacts": {"w:aa": {"label": "OK_AP", "slope": 0, "n": 2, "dwell_h": 1, "last_ago": 5}}, "arrivals": [], "approaching": [], "receding": []}
            elif "/api/meta" in url:
                body = {"watch": ["w:aa"], "occ": {"2.4G": 1}, "presence_1h": 1}
            elif "/api/hists" in url:
                body = {"w:aa": [[now - 60, -55], [now, -54]]}
            elif "/api/hist" in url:
                body = {"phy": [[now - 60, -70]], "cellcounts": [[now - 60, 1]]}
            elif "/api/presence_heat" in url:
                body = {"days": [[0] * 24 for _ in range(7)]}
            elif "/api/estate" in url:
                body = {"battery_pct": 88, "usb_online": "1", "daemons_up": 5, "daemons_total": 5, "rfdb_bytes": 1048576, "alerts_n": 0, "uptime_s": 3600}
            elif "/api/heat" in url:
                body = {"ts": now, "t0": now - 21600, "bucket": 300, "chans": [6], "grid": {"6": [1]}}
            elif "/api/atlas" in url:
                body = [{"bssid": "aa:bb:cc:dd:ee:01", "oui": "AA:BB:CC", "ssid": "OK_AP", "chan": 6, "rssi": -55, "dwell_s": 120, "hist_n": 3, "sight_n": 1, "label": "OK_AP"}]
            elif "/api/lte_truth" in url:
                body = {"hours": 24, "bucket_count": 144, "sim": "READY", "cells": []}
            elif "/api/field_prov" in url:
                body = {"fix_n": 1, "streak": 0, "nofix_n": 0, "last_fix_ts": now, "ring_n": 1, "talk_n": 0, "alerts_n": 0}
            else:
                body = {}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        page.route("**/api/**", handle_api)

        try:
            page.goto(f"http://127.0.0.1:{self.port}/index.html?boot=0", wait_until="domcontentloaded")
            page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")
            page.wait_for_timeout(150)

            # Seed prior state and clear _LAST_FETCH, then invoke all secondary fetchers under HTTP 500
            page.evaluate(
                """
                () => {
                    _LAST_FETCH = {};
                    FXEXPORTS = [{ dir: "PRIOR_EXP", tables: {} }];
                    FXLOADED = true;
                    INS = { contacts: { "w:prior": { label: "PRIOR_INS" } }, arrivals: [], approaching: [], receding: [] };
                    WATCH = { "w:prior": 1 };
                    OCC = { "2.4G": 9 };
                    HISTS = { "w:prior": [[1, -50]] };
                    HIST = { phy: [[1, -70]] };
                    PRES_HEAT = { days: [[1],[2],[3],[4],[5],[6],[7]] };
                    _HEAT_DATA = { chans: [1], grid: { "1": [1] } };
                    _LTE_TRUTH_DATA = { cells: [{ pci: 99 }] };
                    document.getElementById("ebBatt").textContent = "BATT 91%";
                    document.getElementById("fpGrid").innerHTML = "<div class='fp-card'>PRIOR_FP</div>";
                    document.getElementById("fpProv").innerHTML = "<div>PRIOR_PROV</div>";

                    loadExports();
                    fetchINS();
                    fm();
                    fetchEST();
                    drawHeat();
                    drawFP();
                    drawLTETruth();
                    drawFPProv();
                    fetchHist();
                    fetchPresenceHeat();
                }
                """
            )
            page.wait_for_timeout(250)

            after_500 = page.evaluate(
                """
                () => ({
                    lastFetch: Object.assign({}, _LAST_FETCH),
                    exportsDir: FXEXPORTS && FXEXPORTS[0] ? FXEXPORTS[0].dir : null,
                    insLabel: INS && INS.contacts && INS.contacts["w:prior"] ? INS.contacts["w:prior"].label : null,
                    watchHasPrior: !!WATCH["w:prior"],
                    histsHasPrior: !!HISTS["w:prior"],
                    histHasPrior: !!(HIST && HIST.phy),
                    presHeatOk: !!(PRES_HEAT && PRES_HEAT.days && PRES_HEAT.days.length === 7),
                    heatChans: _HEAT_DATA ? _HEAT_DATA.chans : null,
                    ltePci: _LTE_TRUTH_DATA && _LTE_TRUTH_DATA.cells[0] ? _LTE_TRUTH_DATA.cells[0].pci : null,
                    ebBatt: document.getElementById("ebBatt").textContent,
                    fpGrid: document.getElementById("fpGrid").textContent,
                    fpProv: document.getElementById("fpProv").textContent,
                })
                """
            )

            for key in ("exports", "ins", "fm", "est", "heat", "fp", "lteTruth", "fpProv", "hist", "presHeat"):
                val = after_500["lastFetch"].get(key)
                self.assertFalse(val and val > 0, f"_LAST_FETCH.{key} must not be stamped on HTTP 500 (got {val})")

            self.assertEqual(after_500["exportsDir"], "PRIOR_EXP")
            self.assertEqual(after_500["insLabel"], "PRIOR_INS")
            self.assertTrue(after_500["watchHasPrior"])
            self.assertTrue(after_500["histsHasPrior"])
            self.assertTrue(after_500["histHasPrior"])
            self.assertTrue(after_500["presHeatOk"])
            self.assertEqual(after_500["heatChans"], [1])
            self.assertEqual(after_500["ltePci"], 99)
            self.assertEqual(after_500["ebBatt"], "BATT 91%")
            self.assertIn("PRIOR_FP", after_500["fpGrid"])
            self.assertIn("PRIOR_PROV", after_500["fpProv"])

            # Now return HTTP 200 and verify all _LAST_FETCH keys ARE stamped
            fail_mode["fail"] = False
            page.evaluate(
                """
                () => {
                    loadExports();
                    fetchINS();
                    fm();
                    fetchEST();
                    drawHeat();
                    drawFP();
                    drawLTETruth();
                    drawFPProv();
                    fetchHist();
                    fetchPresenceHeat();
                }
                """
            )
            page.wait_for_timeout(250)

            after_200 = page.evaluate("() => Object.assign({}, _LAST_FETCH)")
            for key in ("exports", "ins", "fm", "est", "heat", "fp", "lteTruth", "fpProv", "hist", "presHeat"):
                val = after_200.get(key)
                self.assertTrue(val and val > 0, f"_LAST_FETCH.{key} must be stamped on HTTP 200 (got {val})")

            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
