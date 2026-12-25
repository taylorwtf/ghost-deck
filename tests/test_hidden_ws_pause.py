"""Tests for closing WebSocket, pausing renders/cache/polling when hidden, and kiosk wake grace."""

import http.server
import json
import os
import re
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")

if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS watch (key TEXT PRIMARY KEY, label TEXT, ts REAL)")
    now = time.time()
    conn.execute(
        "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
        ("aa:bb:cc:dd:ee:01", "KIOSK_TEST_AP", 6, 2437, -54, "WPA2", "TestVendor", now - 600, now - 2),
    )
    conn.execute("INSERT INTO cells VALUES (?,?,?)", (now, "ABSENT", json.dumps([{"pci": 101, "earfcn": 2100}])))
    conn.execute(
        "INSERT INTO sib1 VALUES (?,?,?)",
        (now, 101, json.dumps({"cell_id": 98765, "tac": 42, "mcc": 310, "mnc": 260})),
    )
    conn.commit()
    conn.close()


class _QuietStaticHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DECK_DIR, **kwargs)

    def log_message(self, format, *args):
        pass


class _ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


class TestHiddenWsPauseStatic(unittest.TestCase):
    def test_strict_es5_syntax_in_hidden_ws_helpers(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        m_state = re.search(
            r"var M=null,ws=null,[^\n]+;\n",
            html,
        )
        m_ribbon = re.search(
            r"function updateHudRibbon\(items\)\{.*?function updateHudPTiles\(",
            html,
            re.DOTALL,
        )
        m_render = re.search(
            r"function render\(\)\{.*?function shortSt\(",
            html,
            re.DOTALL,
        )
        m_connect = re.search(
            r"function connect\(\)\{.*?function fetchHist\(\)",
            html,
            re.DOTALL,
        )
        m_hud_scope = re.search(
            r"function hudScopeLoop\(\)\{.*?HUD_RAF=requestAnimationFrame\(hudScopeLoop\);\}",
            html,
            re.DOTALL,
        )
        m_vis = re.search(
            r'document\.addEventListener\("visibilitychange",[^\n]+\);\nwindow\.addEventListener\("pagehide",[^\n]+\);\n.*?\n.*?\n.*?\n',
            html,
        )
        self.assertIsNotNone(m_state, "Could not locate live-link state declaration")
        self.assertIsNotNone(m_ribbon, "Could not locate updateHudRibbon block")
        self.assertIsNotNone(m_render, "Could not locate render block")
        self.assertIsNotNone(m_connect, "Could not locate connect/poll/pause/resume block")
        self.assertIsNotNone(m_hud_scope, "Could not locate hudScopeLoop block")
        self.assertIsNotNone(m_vis, "Could not locate visibilitychange/startup block")
        self.assertIn("_wsResumingUntil=0", m_state.group(0))
        self.assertIn("_wsResumeT=0", m_state.group(0))

        es6_patterns = [
            (r"\blet\b", "let"),
            (r"\bconst\b", "const"),
            (r"=>", "arrow function"),
            (r"\basync\b", "async"),
            (r"\bawait\b", "await"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\bclass\b", "class"),
            (r"Number\.isFinite", "Number.isFinite"),
        ]
        for label, snippet in (
            ("state_decl", m_state.group(0)),
            ("ribbon_block", m_ribbon.group(0)),
            ("render_block", m_render.group(0)),
            ("connect_block", m_connect.group(0)),
            ("hud_scope_block", m_hud_scope.group(0)),
            ("vis_block", m_vis.group(0)),
        ):
            for pat, desc in es6_patterns:
                self.assertIsNone(
                    re.search(pat, snippet),
                    f"Found non-ES5 {desc} in {label}: {snippet}",
                )

        # Also syntax-check the main inline script block with Node.js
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


class TestKioskWatchWakeGrace(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_wake_grace_")
        self.idx_path = os.path.join(self.tmpdir, "index.html")
        with open(self.idx_path, "w", encoding="utf-8") as fh:
            fh.write("<html></html>")
        self.mtime = os.path.getmtime(self.idx_path)
        self.orig_ts = deck_server.LAST_KIOSK_TS[0]

    def tearDown(self):
        deck_server.LAST_KIOSK_TS[0] = self.orig_ts

    def _dumpsys_result(self, awake):
        if awake:
            out = "  mWakefulness=Awake\n  Display Power: state=ON\n"
        else:
            out = "  mWakefulness=Asleep\n  Display Power: state=OFF\n"
        return subprocess.CompletedProcess(
            args=["/system/bin/dumpsys", "power"],
            returncode=0,
            stdout=out,
            stderr="",
        )

    def test_wake_from_long_sleep_defers_restart_until_reconnect_or_grace_expiry(self):
        state = {"asleep": False, "asleep_kiosk_ts": 0.0, "wake_grace_until": 0.0}
        deck_server.LAST_KIOSK_TS[0] = 1000.0
        calls = []

        def make_fake_run(awake_flag):
            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                if cmd == ["/system/bin/dumpsys", "power"]:
                    return self._dumpsys_result(awake_flag)
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
            return fake_run

        # 1. At t=1400 (silent 400s > 300s), display is asleep -> no restart, records sleep
        with mock.patch.object(deck_server.subprocess, "run", side_effect=make_fake_run(False)):
            deck_server.kiosk_watch_step(
                self.mtime, env={}, idx_path=self.idx_path, now=1400.0,
                sleep_fn=lambda _: None, watch_state=state, wake_grace=60,
            )
        self.assertEqual(calls, [["/system/bin/dumpsys", "power"]])
        self.assertTrue(state["asleep"])

        # 2. At t=1500 (still silent 500s), display wakes -> enters 60s grace window, NO restart
        calls.clear()
        with mock.patch.object(deck_server.subprocess, "run", side_effect=make_fake_run(True)), \
             mock.patch.object(deck_server, "evt") as mock_evt:
            deck_server.kiosk_watch_step(
                self.mtime, env={}, idx_path=self.idx_path, now=1500.0,
                sleep_fn=lambda _: None, watch_state=state, wake_grace=60,
            )
        self.assertEqual(calls, [["/system/bin/dumpsys", "power"]])
        self.assertFalse(state["asleep"])
        self.assertEqual(state["wake_grace_until"], 1560.0)
        self.assertFalse(any("auto-restart" in str(c) for c in mock_evt.call_args_list))

        # 3. At t=1540 (still inside grace), still NO restart
        calls.clear()
        with mock.patch.object(deck_server.subprocess, "run", side_effect=make_fake_run(True)):
            deck_server.kiosk_watch_step(
                self.mtime, env={}, idx_path=self.idx_path, now=1540.0,
                sleep_fn=lambda _: None, watch_state=state, wake_grace=60,
            )
        self.assertEqual(calls, [["/system/bin/dumpsys", "power"]])

        # 4. Kiosk reconnects /ws at t=1545 -> LAST_KIOSK_TS advances -> t=1565 is not silent, zero restarts
        deck_server.LAST_KIOSK_TS[0] = 1545.0
        calls.clear()
        with mock.patch.object(deck_server.subprocess, "run", side_effect=make_fake_run(True)):
            deck_server.kiosk_watch_step(
                self.mtime, env={}, idx_path=self.idx_path, now=1565.0,
                sleep_fn=lambda _: None, watch_state=state, wake_grace=60,
            )
        self.assertEqual(calls, [])
        self.assertEqual(state["wake_grace_until"], 0.0)

    def test_wake_from_sleep_restarts_if_kiosk_never_reconnects_after_grace(self):
        state = {"asleep": False, "asleep_kiosk_ts": 0.0, "wake_grace_until": 0.0}
        deck_server.LAST_KIOSK_TS[0] = 2000.0
        calls = []

        def make_fake_run(awake_flag):
            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                if cmd == ["/system/bin/dumpsys", "power"]:
                    return self._dumpsys_result(awake_flag)
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
            return fake_run

        # Asleep at t=2400
        with mock.patch.object(deck_server.subprocess, "run", side_effect=make_fake_run(False)):
            deck_server.kiosk_watch_step(
                self.mtime, env={}, idx_path=self.idx_path, now=2400.0,
                sleep_fn=lambda _: None, watch_state=state, wake_grace=60,
            )
        # Wakes at t=2500 -> grace until 2560
        calls.clear()
        with mock.patch.object(deck_server.subprocess, "run", side_effect=make_fake_run(True)):
            deck_server.kiosk_watch_step(
                self.mtime, env={}, idx_path=self.idx_path, now=2500.0,
                sleep_fn=lambda _: None, watch_state=state, wake_grace=60,
            )
        self.assertEqual(calls, [["/system/bin/dumpsys", "power"]])

        # Still frozen at t=2560 -> grace expired -> triggers auto-restart (silent 5m)
        calls.clear()
        with mock.patch.object(deck_server.subprocess, "run", side_effect=make_fake_run(True)), \
             mock.patch.object(deck_server, "evt") as mock_evt:
            deck_server.kiosk_watch_step(
                self.mtime, env={}, idx_path=self.idx_path, now=2560.0,
                sleep_fn=lambda _: None, watch_state=state, wake_grace=60,
            )
        self.assertIn(["/system/bin/am", "force-stop", "com.local.deckkiosk"], calls)
        self.assertIn(["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"], calls)
        self.assertTrue(any("auto-restart (silent 5m)" in str(c) for c in mock_evt.call_args_list))
        self.assertEqual(deck_server.LAST_KIOSK_TS[0], 2560.0)

    def test_continuously_awake_silent_kiosk_still_restarts_immediately(self):
        state = {"asleep": False, "asleep_kiosk_ts": 0.0, "wake_grace_until": 0.0}
        deck_server.LAST_KIOSK_TS[0] = 3000.0
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            if cmd == ["/system/bin/dumpsys", "power"]:
                return self._dumpsys_result(True)
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        with mock.patch.object(deck_server.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(deck_server, "evt") as mock_evt:
            deck_server.kiosk_watch_step(
                self.mtime, env={}, idx_path=self.idx_path, now=3360.0,
                sleep_fn=lambda _: None, watch_state=state, wake_grace=60,
            )
        self.assertIn(["/system/bin/am", "force-stop", "com.local.deckkiosk"], calls)
        self.assertTrue(any("auto-restart (silent 5m)" in str(c) for c in mock_evt.call_args_list))


class TestHiddenWsPauseE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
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

    def test_hidden_closes_real_ws_stops_server_polling_and_resumes_on_visible(self):
        tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ws_hidden_e2e_")
        db_path = os.path.join(tmpdir, "rf.db")
        _init_test_db(db_path)
        sent_dir = os.path.join(tmpdir, "sent")
        os.makedirs(sent_dir, exist_ok=True)
        ring_dir = os.path.join(tmpdir, "ring")
        usb_ring = os.path.join(tmpdir, "usb_ring")
        os.makedirs(ring_dir, exist_ok=True)
        os.makedirs(usb_ring, exist_ok=True)

        state_file = os.path.join(sent_dir, "deck_state.json")
        wd_file = os.path.join(sent_dir, "watchdog_state.json")

        def write_state(diag_bytes):
            with open(state_file, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "lte": "DIAG_LIVE_VIA_USB",
                        "wifi": "SCANNING",
                        "ble": "STANDBY",
                        "gnss": "STANDBY",
                        "rtl_sdr": "STANDBY",
                        "wifi_networks": 1,
                        "lte_diag_bytes": diag_bytes,
                        "lte_cells": [{"pci": 101, "earfcn": 2100, "rsrp": -76}],
                        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    },
                    fh,
                )

        write_state(204800)
        with open(wd_file, "w", encoding="utf-8") as fh:
            json.dump({"rules_active": ["NEW_BSSID"], "alerts": []}, fh)

        token = "hidden-ws-e2e-token-0123456789abcdef0123"
        orig = {
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "WS_POLL_INTERVAL": deck_server.WS_POLL_INTERVAL,
            "WS_HEARTBEAT_INTERVAL": deck_server.WS_HEARTBEAT_INTERVAL,
            "S2_CACHE_TTL": deck_server.S2_CACHE_TTL,
            "LAST_KIOSK_TS": deck_server.LAST_KIOSK_TS[0],
            "_s2_source_fingerprint": deck_server._s2_source_fingerprint,
        }

        fp_lock = threading.Lock()
        fp_calls = [0]
        orig_fp = deck_server._s2_source_fingerprint

        def counted_fp(*args, **kwargs):
            with fp_lock:
                fp_calls[0] += 1
            return orig_fp(*args, **kwargs)

        deck_server.RFDB = db_path
        deck_server.SENT = sent_dir
        deck_server.RING_DIR = ring_dir
        deck_server.USB_RING = usb_ring
        deck_server.AUTH_TOKEN = token
        deck_server.WS_POLL_INTERVAL = 0.15
        deck_server.WS_HEARTBEAT_INTERVAL = 1.0
        deck_server.S2_CACHE_TTL = 0.05
        deck_server.LAST_KIOSK_TS[0] = 0.0
        deck_server._s2_source_fingerprint = counted_fp
        deck_server.invalidate_s2_cache()

        httpd = deck_server.BoundedThreadingHTTPServer(
            ("127.0.0.1", 0), deck_server.H, max_workers=8, max_ws_clients=2
        )
        port = httpd.server_address[1]
        server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        server_thread.start()

        stage2_requests = []
        context = self.browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent="Mozilla/5.0 (Linux; Android 7.1.1; Lenovo TB-X704V; wv) AppleWebKit/537.36",
        )
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on(
            "request",
            lambda req: stage2_requests.append(req.url) if "/api/stage2" in req.url else None,
        )

        try:
            page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            page.evaluate(
                "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
            )
            try:
                page.wait_for_function(
                    "() => ws && ws.readyState === 1 && M && M.state && M.state.lte_diag_bytes === 204800",
                    timeout=5000,
                )
            except Exception as exc:
                diag = page.evaluate(
                    "() => ({wsState: ws ? ws.readyState : null, M: M, wcl: window.WCL, pollOn: window.pollOn, wsPaused: _wsPaused, hidden: document.hidden})"
                )
                raise AssertionError(f"WS did not deliver initial snapshot: {diag}; page_errors={page_errors}") from exc

            # Server should hold 1 of 2 WS semaphore slots and have touched kiosk liveness
            self.assertEqual(httpd._ws_sem._value, 1)
            self.assertGreater(deck_server.LAST_KIOSK_TS[0], 0.0)

            # Transition to hidden
            hide_res = page.evaluate(
                """
                () => {
                    localStorage.clear();
                    _lastSave = Date.now();
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return true; }
                    });
                    document.dispatchEvent(new Event("visibilitychange"));
                    return {
                        wsIsNull: ws === null,
                        wsPaused: _wsPaused,
                        wcl: window.WCL || 0,
                        pollOn: window.pollOn || 0,
                        cached: JSON.parse(localStorage.getItem("deck_swr_v1") || "null"),
                    };
                }
                """
            )
            self.assertTrue(hide_res["wsIsNull"])
            self.assertTrue(hide_res["wsPaused"])
            self.assertEqual(hide_res["wcl"], 0)
            self.assertEqual(hide_res["pollOn"], 0)
            self.assertIsNotNone(hide_res["cached"])
            self.assertEqual(hide_res["cached"]["M"]["state"]["lte_diag_bytes"], 204800)

            # Wait for server H._ws() to receive close frame and release _ws_sem
            deadline = time.time() + 3.0
            while httpd._ws_sem._value != 2 and time.time() < deadline:
                time.sleep(0.05)
            self.assertEqual(httpd._ws_sem._value, 2, "Server did not release _ws_sem after hidden close")

            # Confirm zero _s2_source_fingerprint() calls and zero /api/stage2 fallback polls while hidden
            with fp_lock:
                fp_calls[0] = 0
            stage2_before = len(stage2_requests)
            time.sleep(0.6)
            with fp_lock:
                fp_while_hidden = fp_calls[0]
            self.assertEqual(fp_while_hidden, 0, "Server kept polling _s2_source_fingerprint while hidden")
            self.assertEqual(len(stage2_requests), stage2_before, "Client fell back to /api/stage2 while hidden")

            # Confirm render() and non-forced saveCache() do nothing while hidden
            noop_res = page.evaluate(
                """
                () => {
                    var setCalls = 0;
                    var origSet = Storage.prototype.setItem;
                    Storage.prototype.setItem = function(k, v) {
                        if (k === "deck_swr_v1") setCalls++;
                        return origSet.call(this, k, v);
                    };
                    var subBefore = document.getElementById("sub").textContent;
                    _lastSave = 0;
                    _savePend = false;
                    M.state.lte = "MUTATED_WHILE_HIDDEN";
                    M.state.lte_diag_bytes = 999999;
                    render();
                    saveCache();
                    connect();
                    poll();
                    var subAfter = document.getElementById("sub").textContent;
                    Storage.prototype.setItem = origSet;
                    return {
                        setCalls: setCalls,
                        subUnchanged: subBefore === subAfter,
                        wsStillNull: ws === null,
                        wcl: window.WCL || 0,
                        pollOn: window.pollOn || 0,
                    };
                }
                """
            )
            self.assertEqual(noop_res["setCalls"], 0)
            self.assertTrue(noop_res["subUnchanged"])
            self.assertTrue(noop_res["wsStillNull"])
            self.assertEqual(noop_res["wcl"], 0)
            self.assertEqual(noop_res["pollOn"], 0)

            # Mutate backend state before waking so fresh snapshot is distinguishable
            write_state(512000)
            deck_server.invalidate_s2_cache()
            liveness_before_wake = deck_server.LAST_KIOSK_TS[0]
            time.sleep(0.05)

            # Transition back to visible
            page.evaluate(
                """
                () => {
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return false; }
                    });
                    document.dispatchEvent(new Event("visibilitychange"));
                }
                """
            )
            page.wait_for_function("() => ws && ws.readyState === 1 && M && M.state && M.state.lte_diag_bytes === 512000")
            self.assertEqual(httpd._ws_sem._value, 1)
            self.assertGreater(deck_server.LAST_KIOSK_TS[0], liveness_before_wake)

            # Capture screenshot verifying healthy HUD layout after wake recovery
            page.screenshot(path="/tmp/ghost_deck_wake_recovery.png")
            self.assertEqual(page_errors, [])
        finally:
            context.close()
            httpd.shutdown()
            httpd.server_close()
            for k, v in orig.items():
                if k == "LAST_KIOSK_TS":
                    deck_server.LAST_KIOSK_TS[0] = v
                else:
                    setattr(deck_server, k, v)
            deck_server.invalidate_s2_cache()

    def test_initial_load_hidden_defers_connect_and_fallback_poll_pauses(self):
        httpd = _ReusableTCPServer(("127.0.0.1", 0), _QuietStaticHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        stage2_hits = []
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
                    readyState: 1,
                    closedWith: null,
                    close: function(code, reason) {
                        this.readyState = 3;
                        this.closedWith = [code, reason];
                        if (typeof this.onclose === "function") this.onclose();
                    },
                    send: function() {}
                };
                window._wsConstructs.push(inst);
                return inst;
            };
            Object.defineProperty(document, "hidden", {
                configurable: true,
                get: function() { return true; }
            });
            """
        )

        def handle_api(route):
            url = route.request.url
            if "/api/stage2" in url:
                stage2_hits.append(time.time())
                body = {
                    "state": {"lte": "DIAG_LIVE_VIA_USB", "wifi": "SCANNING", "lte_diag_bytes": 12345},
                    "watchdog": {"alerts": []},
                    "wifi": [],
                    "ring": [],
                }
            else:
                body = {}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        page.route("**/api/**", handle_api)

        try:
            page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded")
            page.wait_for_timeout(150)
            # Loaded while hidden -> zero WebSocket constructions
            self.assertEqual(page.evaluate("window._wsConstructs.length"), 0)

            # Become visible -> connects immediately
            page.evaluate(
                """
                () => {
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return false; }
                    });
                    document.dispatchEvent(new Event("visibilitychange"));
                }
                """
            )
            self.assertEqual(page.evaluate("window._wsConstructs.length"), 1)

            # Enter HTTP fallback poll() mode, verify poll runs, then hide -> cancels poll timer
            hits_before_poll = len(stage2_hits)
            page.evaluate("poll();")
            page.wait_for_function("() => M && M.state && M.state.lte_diag_bytes === 12345")
            self.assertGreaterEqual(len(stage2_hits), hits_before_poll + 1)

            res_hidden = page.evaluate(
                """
                () => {
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return true; }
                    });
                    document.dispatchEvent(new Event("visibilitychange"));
                    return {
                        pollOn: window.pollOn,
                        pollT: _pollT,
                        wcl: window.WCL || 0,
                        closedWith: window._wsConstructs[0].closedWith,
                    };
                }
                """
            )
            self.assertEqual(res_hidden["pollOn"], 0)
            self.assertEqual(res_hidden["pollT"], 0)
            self.assertEqual(res_hidden["wcl"], 0)
            self.assertEqual(res_hidden["closedWith"], [1000, "hidden"])
            hits_after_hide = len(stage2_hits)
            page.wait_for_timeout(400)
            self.assertEqual(len(stage2_hits), hits_after_hide)

            # Wake again -> connects new WebSocket immediately
            page.evaluate(
                """
                () => {
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return false; }
                    });
                    document.dispatchEvent(new Event("visibilitychange"));
                }
                """
            )
            self.assertEqual(page.evaluate("window._wsConstructs.length"), 2)
            self.assertEqual(page_errors, [])
        finally:
            context.close()
            httpd.shutdown()
            httpd.server_close()

    def test_long_sleep_wake_shows_neutral_resuming_clears_on_live_frame_and_alerts_after_grace_expiry(self):
        httpd = _ReusableTCPServer(("127.0.0.1", 0), _QuietStaticHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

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
                    closedWith: null,
                    close: function(code, reason) {
                        this.readyState = 3;
                        this.closedWith = [code, reason];
                        if (typeof this.onclose === "function") this.onclose();
                    },
                    send: function() {},
                    deliver: function(obj) {
                        this.readyState = 1;
                        if (typeof this.onmessage === "function") {
                            this.onmessage({ data: JSON.stringify(obj) });
                        }
                    }
                };
                window._wsConstructs.push(inst);
                return inst;
            };
            """
        )

        def handle_api(route):
            url = route.request.url
            if "/api/stage2" in url:
                route.fulfill(status=503, content_type="application/json", body="{}")
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", handle_api)

        sample_snapshot = {
            "state": {
                "lte": "DIAG_LIVE_VIA_USB",
                "wifi": "SCANNING",
                "ble": "STANDBY",
                "gnss": "STANDBY",
                "rtl_sdr": "STANDBY",
                "wifi_networks": 2,
                "lte_diag_bytes": 262144,
                "lte_cells": [{"pci": 101, "earfcn": 2100, "rsrp": -74}],
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            },
            "watchdog": {"alerts": []},
            "wifi": [
                {
                    "bssid": "aa:bb:cc:dd:ee:11",
                    "ssid": "WAKE_TEST_AP",
                    "chan": 6,
                    "mhz": 2437,
                    "rssi": -58,
                    "cipher": "WPA2",
                    "first": time.time() - 300,
                    "last": time.time() - 1,
                }
            ],
            "ring": [],
        }

        try:
            page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded")
            page.evaluate(
                """
                (snap) => {
                    var b = document.getElementById('bootz');
                    if (b) b.style.display = 'none';
                    window._wsConstructs[0].deliver(snap);
                }
                """,
                sample_snapshot,
            )

            # Confirm healthy live baseline
            baseline = page.evaluate(
                """
                () => {
                    var items = document.querySelectorAll('#ribbon .rb-item');
                    var link = items[items.length - 1];
                    return {
                        sub: document.getElementById('sub').textContent,
                        lightCls: document.getElementById('light').className,
                        linkVal: link ? link.querySelector('.rb-v').textContent : '',
                        linkCls: link ? link.className : '',
                        isCached: IS_CACHED,
                    };
                }
                """
            )
            self.assertIn("CONTACTS LIVE", baseline["sub"])
            self.assertEqual(baseline["lightCls"], "")
            self.assertEqual(baseline["linkVal"], "WS LIVE")
            self.assertEqual(baseline["linkCls"], "rb-item st-live")
            self.assertFalse(baseline["isCached"])

            # 1. Simulate 35-second sleep while hidden, then wake synchronously before WS connects
            wake_res = page.evaluate(
                """
                () => {
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return true; }
                    });
                    document.dispatchEvent(new Event("visibilitychange"));

                    // Simulate 35 seconds elapsed while asleep
                    lastMsg = Date.now() - 35000;

                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return false; }
                    });
                    document.dispatchEvent(new Event("visibilitychange"));

                    // Spy on one hudScopeLoop() frame to capture waterfall label and color
                    var wfDraws = [];
                    var origFillText = CanvasRenderingContext2D.prototype.fillText;
                    CanvasRenderingContext2D.prototype.fillText = function(txt, x, y) {
                        if (txt === "SYNC" || txt === "STALE" || txt === "10s" || txt === "PAUSED" || txt === "REPLAY") {
                            wfDraws.push({ txt: String(txt), color: String(this.fillStyle) });
                        }
                        return origFillText.apply(this, arguments);
                    };
                    hudScopeLoop();
                    CanvasRenderingContext2D.prototype.fillText = origFillText;

                    var items = document.querySelectorAll('#ribbon .rb-item');
                    var link = items[items.length - 1];
                    return {
                        sub: document.getElementById('sub').textContent,
                        lightCls: document.getElementById('light').className,
                        linkVal: link ? link.querySelector('.rb-v').textContent : '',
                        linkCls: link ? link.className : '',
                        resumingUntil: _wsResumingUntil,
                        resumeT: _wsResumeT,
                        now: Date.now(),
                        wfDraws: wfDraws,
                        wsCount: window._wsConstructs.length,
                    };
                }
                """
            )
            self.assertTrue(wake_res["sub"].startswith("RESUMING · TB-X704V"), wake_res["sub"])
            self.assertNotIn("LINK DOWN", wake_res["sub"])
            self.assertEqual(wake_res["lightCls"], "")
            self.assertEqual(wake_res["linkVal"], "WS SYNC")
            self.assertEqual(wake_res["linkCls"], "rb-item st-sb")
            self.assertGreater(wake_res["resumingUntil"], wake_res["now"])
            self.assertNotEqual(wake_res["resumeT"], 0)
            self.assertEqual(wake_res["wsCount"], 2)
            self.assertTrue(
                any(d["txt"] == "SYNC" and d["color"].lower() == "#7e8aa3" for d in wake_res["wfDraws"]),
                f"Expected neutral SYNC waterfall label, got: {wake_res['wfDraws']}",
            )
            page.screenshot(path="/tmp/ghost_deck_wake_resuming.png")

            # 2. First live frame (heartbeat) clears resuming state immediately
            hb_res = page.evaluate(
                """
                () => {
                    window._wsConstructs[1].deliver({ hb: 1 });
                    var items = document.querySelectorAll('#ribbon .rb-item');
                    var link = items[items.length - 1];
                    return {
                        sub: document.getElementById('sub').textContent,
                        lightCls: document.getElementById('light').className,
                        linkVal: link ? link.querySelector('.rb-v').textContent : '',
                        linkCls: link ? link.className : '',
                        resumingUntil: _wsResumingUntil,
                        resumeT: _wsResumeT,
                    };
                }
                """
            )
            self.assertIn("CONTACTS LIVE", hb_res["sub"])
            self.assertEqual(hb_res["lightCls"], "")
            self.assertEqual(hb_res["linkVal"], "WS LIVE")
            self.assertEqual(hb_res["linkCls"], "rb-item st-live")
            self.assertEqual(hb_res["resumingUntil"], 0)
            self.assertEqual(hb_res["resumeT"], 0)

            # 3. Re-hide before grace expiry cancels timer and clears _wsResumingUntil
            rehide_res = page.evaluate(
                """
                () => {
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return true; }
                    });
                    document.dispatchEvent(new Event("visibilitychange"));
                    lastMsg = Date.now() - 35000;

                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return false; }
                    });
                    document.dispatchEvent(new Event("visibilitychange"));
                    var activeWhileVisible = { until: _wsResumingUntil, timer: _wsResumeT };

                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return true; }
                    });
                    document.dispatchEvent(new Event("visibilitychange"));
                    return {
                        activeWhileVisible: activeWhileVisible,
                        afterRehideUntil: _wsResumingUntil,
                        afterRehideTimer: _wsResumeT,
                    };
                }
                """
            )
            self.assertGreater(rehide_res["activeWhileVisible"]["until"], 0)
            self.assertNotEqual(rehide_res["activeWhileVisible"]["timer"], 0)
            self.assertEqual(rehide_res["afterRehideUntil"], 0)
            self.assertEqual(rehide_res["afterRehideTimer"], 0)

            # 4. Wake again after 35s sleep with unreachable server -> grace expires -> real LINK DOWN / WS DOWN / STALE
            page.evaluate(
                """
                () => {
                    lastMsg = Date.now() - 35000;
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return false; }
                    });
                    document.dispatchEvent(new Event("visibilitychange"));
                }
                """
            )
            self.assertTrue(
                page.evaluate("() => document.getElementById('sub').textContent.indexOf('RESUMING') === 0")
            )
            page.wait_for_function(
                "() => _wsResumingUntil === 0 && document.getElementById('sub').textContent.indexOf('LINK DOWN') === 0",
                timeout=7000,
            )
            down_res = page.evaluate(
                """
                () => {
                    var wfDraws = [];
                    var origFillText = CanvasRenderingContext2D.prototype.fillText;
                    CanvasRenderingContext2D.prototype.fillText = function(txt, x, y) {
                        if (txt === "SYNC" || txt === "STALE" || txt === "10s") {
                            wfDraws.push({ txt: String(txt), color: String(this.fillStyle) });
                        }
                        return origFillText.apply(this, arguments);
                    };
                    hudScopeLoop();
                    CanvasRenderingContext2D.prototype.fillText = origFillText;

                    var items = document.querySelectorAll('#ribbon .rb-item');
                    var link = items[items.length - 1];
                    return {
                        sub: document.getElementById('sub').textContent,
                        lightCls: document.getElementById('light').className,
                        linkVal: link ? link.querySelector('.rb-v').textContent : '',
                        linkCls: link ? link.className : '',
                        resumingUntil: _wsResumingUntil,
                        resumeT: _wsResumeT,
                        wfDraws: wfDraws,
                    };
                }
                """
            )
            self.assertTrue(down_res["sub"].startswith("LINK DOWN · TB-X704V"), down_res["sub"])
            self.assertEqual(down_res["lightCls"], "alert")
            self.assertEqual(down_res["linkVal"], "WS DOWN")
            self.assertEqual(down_res["linkCls"], "rb-item st-sb")
            self.assertEqual(down_res["resumingUntil"], 0)
            self.assertEqual(down_res["resumeT"], 0)
            self.assertTrue(
                any(d["txt"] == "STALE" and d["color"].lower() == "#f5b041" for d in down_res["wfDraws"]),
                f"Expected amber STALE waterfall label after grace expiry, got: {down_res['wfDraws']}",
            )
            page.screenshot(path="/tmp/ghost_deck_wake_grace_expired_down.png")
            self.assertEqual(page_errors, [])
        finally:
            context.close()
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
