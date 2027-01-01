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

        m_connect = re.search(
            r"function connect\(\)\{.*?function fetchHist\(\)",
            html,
            re.DOTALL,
        )
        m_vis = re.search(
            r'document\.addEventListener\("visibilitychange",[^\n]+\);\nwindow\.addEventListener\("pagehide",[^\n]+\);\n.*?\n.*?\n.*?\n',
            html,
        )
        self.assertIsNotNone(m_connect, "Could not locate connect/poll/pause/resume block")
        self.assertIsNotNone(m_vis, "Could not locate visibilitychange/startup block")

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
        for label, snippet in (("connect_block", m_connect.group(0)), ("vis_block", m_vis.group(0))):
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

    def test_separated_ws_disconnects_reset_wcl_and_avoid_poll(self):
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
                stage2_hits.append(time.time())
                body = {"ts": 1000.0, "state": {"lte": "DIAG_LIVE_VIA_USB"}, "watchdog": {"alerts": []}, "wifi": [], "ring": []}
            else:
                body = {}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        page.route("**/api/**", handle_api)

        try:
            page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded")
            page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")
            page.wait_for_function("() => window._wsConstructs.length >= 1")

            res = page.evaluate(
                """
                () => {
                    // 1. First socket opens, then drops -> WCL becomes 1, no poll
                    var s0 = window._wsConstructs[0];
                    s0.readyState = 1;
                    if (s0.onopen) s0.onopen();
                    s0.readyState = 3;
                    if (s0.onclose) s0.onclose();
                    var afterDrop1 = { wcl: window.WCL || 0, pollOn: window.pollOn || 0 };

                    // 2. Retry opens via onopen -> WCL resets to 0; drop again -> WCL becomes 1 (not 2), still no poll
                    connect();
                    var s1 = window._wsConstructs[window._wsConstructs.length - 1];
                    s1.readyState = 1;
                    if (s1.onopen) s1.onopen();
                    var afterOpen2 = { wcl: window.WCL || 0, pollOn: window.pollOn || 0 };
                    s1.readyState = 3;
                    if (s1.onclose) s1.onclose();
                    var afterDrop2 = { wcl: window.WCL || 0, pollOn: window.pollOn || 0 };

                    // 3. Mock socket without onopen receives heartbeat onmessage -> WCL resets to 0; drop -> WCL becomes 1
                    connect();
                    var s2 = window._wsConstructs[window._wsConstructs.length - 1];
                    s2.readyState = 1;
                    if (s2.onmessage) s2.onmessage({ data: JSON.stringify({ hb: true }) });
                    var afterHb3 = { wcl: window.WCL || 0, pollOn: window.pollOn || 0 };
                    s2.readyState = 3;
                    if (s2.onclose) s2.onclose();
                    var afterDrop3 = { wcl: window.WCL || 0, pollOn: window.pollOn || 0 };

                    if (_wsRetryT) { clearTimeout(_wsRetryT); _wsRetryT = 0; }
                    return {
                        afterDrop1: afterDrop1,
                        afterOpen2: afterOpen2,
                        afterDrop2: afterDrop2,
                        afterHb3: afterHb3,
                        afterDrop3: afterDrop3,
                    };
                }
                """
            )
            self.assertEqual(res["afterDrop1"], {"wcl": 1, "pollOn": 0})
            self.assertEqual(res["afterOpen2"], {"wcl": 0, "pollOn": 0})
            self.assertEqual(res["afterDrop2"], {"wcl": 1, "pollOn": 0})
            self.assertEqual(res["afterHb3"], {"wcl": 0, "pollOn": 0})
            self.assertEqual(res["afterDrop3"], {"wcl": 1, "pollOn": 0})
            self.assertEqual(len(stage2_hits), 0)
            self.assertEqual(page_errors, [])
        finally:
            context.close()
            httpd.shutdown()
            httpd.server_close()

    def test_consecutive_drops_poll_dedup_field_parity_ribbon_and_ws_upgrade(self):
        httpd = _ReusableTCPServer(("127.0.0.1", 0), _QuietStaticHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        stage2_state = {"ts": 1700000001.0, "diag_bytes": 204800, "hits": 0}
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.add_init_script(
            """
            window._wsConstructs = [];
            window._capturedPollTimers = [];
            var _nativeSetTimeout = window.setTimeout;
            var _nativeClearTimeout = window.clearTimeout;
            window.setTimeout = function(fn, ms) {
                if (ms === 3000) {
                    var id = _nativeSetTimeout(function() {}, 600000);
                    window._capturedPollTimers.push({ id: id, fn: fn, ms: ms, cleared: false });
                    return id;
                }
                return _nativeSetTimeout.apply(window, arguments);
            };
            window.clearTimeout = function(id) {
                for (var i = 0; i < window._capturedPollTimers.length; i++) {
                    if (window._capturedPollTimers[i].id === id) {
                        window._capturedPollTimers[i].cleared = true;
                    }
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
                stage2_state["hits"] += 1
                body = {
                    "ts": stage2_state["ts"],
                    "state": {
                        "lte": "DIAG_LIVE_VIA_USB",
                        "wifi": "SCANNING",
                        "ble": "STANDBY",
                        "gnss": "STANDBY",
                        "rtl_sdr": "STANDBY",
                        "wifi_networks": 1,
                        "lte_diag_bytes": stage2_state["diag_bytes"],
                        "lte_cells": [{"pci": 101, "earfcn": 2100, "rsrp": -76}],
                    },
                    "watchdog": {"alerts": []},
                    "wifi": [{"bssid": "aa:bb:cc:dd:ee:01", "ssid": "TEST_AP", "rssi": -55, "chan": 6, "first": 100, "last": 200}],
                    "ring": [],
                    "fleet": {"local": {"diag_state": "DIAG_LIVE_VIA_USB", "diag_bytes": stage2_state["diag_bytes"]}},
                    "cells_n": 1,
                    "gnss_n": 0,
                }
            else:
                body = {}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        page.route("**/api/**", handle_api)

        try:
            page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded")
            page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")
            page.wait_for_function("() => window._wsConstructs.length >= 1")

            # Initial WS open + message -> ribbon shows WS LIVE
            ws_live_label = page.evaluate(
                """
                () => {
                    window._renderCount = 0;
                    window._saveCacheCount = 0;
                    window._opScheduleCount = 0;
                    var origRender = render;
                    render = function() { window._renderCount++; return origRender.apply(this, arguments); };
                    var origSave = saveCache;
                    saveCache = function() { window._saveCacheCount++; return origSave.apply(this, arguments); };
                    var origOp = window._opSchedule;
                    window._opSchedule = function() { window._opScheduleCount++; if (typeof origOp === "function") return origOp.apply(this, arguments); };

                    var s0 = window._wsConstructs[0];
                    s0.readyState = 1;
                    if (s0.onopen) s0.onopen();
                    if (s0.onmessage) s0.onmessage({
                        data: JSON.stringify({
                            ts: 1700000000.0,
                            state: { lte: "DIAG_LIVE_VIA_USB", wifi: "SCANNING", wifi_networks: 1, lte_diag_bytes: 102400 },
                            watchdog: { alerts: [] },
                            wifi: [],
                            ring: [],
                            fleet: { local: { diag_state: "DIAG_LIVE_VIA_USB" } }
                        })
                    });
                    var items = document.querySelectorAll("#ribbon .rb-item");
                    return items.length ? items[items.length - 1].querySelector(".rb-v").textContent : "";
                }
                """
            )
            self.assertEqual(ws_live_label, "WS LIVE")

            # Two consecutive WS drops -> enters poll()
            page.evaluate(
                """
                () => {
                    window._renderCount = 0;
                    window._saveCacheCount = 0;
                    var s0 = window._wsConstructs[0];
                    s0.readyState = 3;
                    if (s0.onclose) s0.onclose();
                    connect();
                    var s1 = window._wsConstructs[window._wsConstructs.length - 1];
                    s1.readyState = 3;
                    if (s1.onclose) s1.onclose();
                }
                """
            )
            page.wait_for_function("() => window._renderCount === 1 && window.pollOn === 1")

            poll1 = page.evaluate(
                """
                () => {
                    var items = document.querySelectorAll("#ribbon .rb-item");
                    return {
                        linkText: items.length ? items[items.length - 1].querySelector(".rb-v").textContent : "",
                        renderCount: window._renderCount,
                        saveCacheCount: window._saveCacheCount,
                        fleetDiag: M && M.fleet && M.fleet.local ? M.fleet.local.diag_state : null,
                        ts: M ? M.ts : null,
                        pollTicks: _pollTicks,
                        wsIsNull: ws === null,
                    };
                }
                """
            )
            self.assertEqual(poll1["linkText"], "POLL LIVE")
            self.assertEqual(poll1["renderCount"], 1)
            self.assertEqual(poll1["saveCacheCount"], 1)
            self.assertEqual(poll1["fleetDiag"], "DIAG_LIVE_VIA_USB")
            self.assertEqual(poll1["ts"], 1700000001.0)
            self.assertEqual(poll1["pollTicks"], 1)
            self.assertTrue(poll1["wsIsNull"])

            # Capture screenshot verifying HUD LINK ribbon in HTTP POLL mode
            page.screenshot(path="/tmp/ghost_deck_http_poll_ribbon.png")

            # Tick 2: unchanged payload except ts -> skips render() & saveCache(), refreshes lastMsg & M.ts, calls _opSchedule
            stage2_state["ts"] = 1700000004.0
            hits_before_t2 = stage2_state["hits"]
            page.evaluate(
                """
                () => {
                    window._opScheduleCount = 0;
                    window._prevLastMsg = lastMsg;
                    lastMsg = Date.now() - 2500;
                    var t = window._capturedPollTimers[window._capturedPollTimers.length - 1];
                    t.fn();
                }
                """
            )
            page.wait_for_function("() => _pollTicks === 2")
            self.assertEqual(stage2_state["hits"], hits_before_t2 + 1)

            poll2 = page.evaluate(
                """
                () => ({
                    renderCount: window._renderCount,
                    saveCacheCount: window._saveCacheCount,
                    opScheduleCount: window._opScheduleCount,
                    ts: M ? M.ts : null,
                    fleetDiag: M && M.fleet && M.fleet.local ? M.fleet.local.diag_state : null,
                    lastMsgRefreshed: lastMsg > (Date.now() - 2000),
                })
                """
            )
            self.assertEqual(poll2["renderCount"], 1)
            self.assertEqual(poll2["saveCacheCount"], 1)
            self.assertGreaterEqual(poll2["opScheduleCount"], 1)
            self.assertEqual(poll2["ts"], 1700000004.0)
            self.assertEqual(poll2["fleetDiag"], "DIAG_LIVE_VIA_USB")
            self.assertTrue(poll2["lastMsgRefreshed"])

            # Tick 3: payload changes -> runs render() & saveCache()
            stage2_state["ts"] = 1700000007.0
            stage2_state["diag_bytes"] = 409600
            page.evaluate("window._capturedPollTimers[window._capturedPollTimers.length - 1].fn();")
            page.wait_for_function("() => _pollTicks === 3 && window._renderCount === 2")

            # Advance ticks 4..10 -> tick 10 resets _pollTicks=0 and schedules connect() upgrade
            for expected_tick in range(4, 10):
                stage2_state["ts"] += 3.0
                page.evaluate("window._capturedPollTimers[window._capturedPollTimers.length - 1].fn();")
                page.wait_for_function(f"() => _pollTicks === {expected_tick}")

            stage2_state["ts"] += 3.0
            ws_count_before_upgrade = page.evaluate("window._wsConstructs.length")
            page.evaluate("window._capturedPollTimers[window._capturedPollTimers.length - 1].fn();")
            page.wait_for_function("() => _pollTicks === 0")

            # Fire the scheduled upgrade timer -> calls connect()
            page.evaluate("window._capturedPollTimers[window._capturedPollTimers.length - 1].fn();")
            self.assertEqual(page.evaluate("window._wsConstructs.length"), ws_count_before_upgrade + 1)

            # Simulate failed upgrade attempt -> sock.onclose returns cleanly to poll() without duplicate timers
            hits_before_failed_upgrade = stage2_state["hits"]
            page.evaluate(
                """
                () => {
                    var s = window._wsConstructs[window._wsConstructs.length - 1];
                    s.readyState = 3;
                    if (s.onclose) s.onclose();
                }
                """
            )
            page.wait_for_function("() => _pollTicks === 1 && window.pollOn === 1")
            self.assertEqual(stage2_state["hits"], hits_before_failed_upgrade + 1)
            active_timers = page.evaluate(
                "window._capturedPollTimers.filter(function(t){ return !t.cleared && t.id === _pollT; }).length"
            )
            self.assertEqual(active_timers, 1)

            # Advance ticks 2..10 again, then succeed on the next WS upgrade -> back to WS LIVE
            for expected_tick in range(2, 10):
                stage2_state["ts"] += 3.0
                page.evaluate("window._capturedPollTimers[window._capturedPollTimers.length - 1].fn();")
                page.wait_for_function(f"() => _pollTicks === {expected_tick}")
            stage2_state["ts"] += 3.0
            page.evaluate("window._capturedPollTimers[window._capturedPollTimers.length - 1].fn();")
            page.wait_for_function("() => _pollTicks === 0")

            ws_count_before_ok = page.evaluate("window._wsConstructs.length")
            page.evaluate("window._capturedPollTimers[window._capturedPollTimers.length - 1].fn();")
            self.assertEqual(page.evaluate("window._wsConstructs.length"), ws_count_before_ok + 1)

            recovered = page.evaluate(
                """
                () => {
                    var s = window._wsConstructs[window._wsConstructs.length - 1];
                    s.readyState = 1;
                    if (s.onopen) s.onopen();
                    var items = document.querySelectorAll("#ribbon .rb-item");
                    return {
                        linkText: items.length ? items[items.length - 1].querySelector(".rb-v").textContent : "",
                        pollOn: window.pollOn,
                        pollT: _pollT,
                        wcl: window.WCL,
                    };
                }
                """
            )
            self.assertEqual(recovered["linkText"], "WS LIVE")
            self.assertEqual(recovered["pollOn"], 0)
            self.assertEqual(recovered["pollT"], 0)
            self.assertEqual(recovered["wcl"], 0)

            # Capture screenshot verifying HUD LINK ribbon recovered to WS LIVE
            page.screenshot(path="/tmp/ghost_deck_ws_live_recovery.png")

            # Verify WS DOWN when neither transport is active or lastMsg is stale
            down_states = page.evaluate(
                """
                () => {
                    var s = window._wsConstructs[window._wsConstructs.length - 1];
                    ws = null;
                    window.pollOn = 0;
                    lastMsg = Date.now();
                    render();
                    var items = document.querySelectorAll("#ribbon .rb-item");
                    var noTransport = items[items.length - 1].querySelector(".rb-v").textContent;

                    ws = s;
                    ws.readyState = 1;
                    lastMsg = Date.now() - 25000;
                    render();
                    var staleWs = items[items.length - 1].querySelector(".rb-v").textContent;
                    return { noTransport: noTransport, staleWs: staleWs };
                }
                """
            )
            self.assertEqual(down_states["noTransport"], "WS DOWN")
            self.assertEqual(down_states["staleWs"], "WS DOWN")
            self.assertEqual(page_errors, [])
        finally:
            context.close()
            httpd.shutdown()
            httpd.server_close()

    def test_ws_handshake_timeout_boot_resume_probe_and_pause(self):
        httpd = _ReusableTCPServer(("127.0.0.1", 0), _QuietStaticHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        stage2_state = {"ts": 1700000100.0, "hits": 0}
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        page.add_init_script(
            """
            window._wsConstructs = [];
            window._nextWsReadyState = 0;
            window._capturedTimers = [];
            var _nativeSetTimeout = window.setTimeout;
            var _nativeClearTimeout = window.clearTimeout;
            window.setTimeout = function(fn, ms) {
                if (ms === 5000 || ms === 3000 || ms === 2000) {
                    var id = _nativeSetTimeout(function() {}, 600000);
                    window._capturedTimers.push({ id: id, fn: fn, ms: ms, cleared: false, fired: false });
                    return id;
                }
                return _nativeSetTimeout.apply(window, arguments);
            };
            window.clearTimeout = function(id) {
                for (var i = 0; i < window._capturedTimers.length; i++) {
                    if (window._capturedTimers[i].id === id) {
                        window._capturedTimers[i].cleared = true;
                    }
                }
                return _nativeClearTimeout.apply(window, arguments);
            };
            window._fireLastTimer = function(ms) {
                for (var i = window._capturedTimers.length - 1; i >= 0; i--) {
                    var rec = window._capturedTimers[i];
                    if (rec.ms === ms && !rec.cleared && !rec.fired) {
                        rec.fired = true;
                        rec.fn();
                        return true;
                    }
                }
                return false;
            };
            window.WebSocket = function(url) {
                var inst = {
                    url: url,
                    readyState: window._nextWsReadyState,
                    closed: 0,
                    close: function() {
                        this.closed++;
                        this.readyState = 3;
                        if (typeof this.onclose === "function") this.onclose();
                    },
                    send: function() {}
                };
                window._wsConstructs.push(inst);
                return inst;
            };
            """
        )

        def handle_api(route):
            if "/api/stage2" in route.request.url:
                stage2_state["hits"] += 1
                body = {
                    "ts": stage2_state["ts"],
                    "state": {
                        "lte": "DIAG_LIVE_VIA_USB",
                        "wifi": "SCANNING",
                        "ble": "STANDBY",
                        "gnss": "STANDBY",
                        "rtl_sdr": "STANDBY",
                        "wifi_networks": 1,
                        "lte_diag_bytes": 204800,
                        "lte_cells": [{"pci": 101, "earfcn": 2100, "rsrp": -76}],
                    },
                    "watchdog": {"alerts": []},
                    "wifi": [{"bssid": "aa:bb:cc:dd:ee:01", "ssid": "TEST_AP", "rssi": -55, "chan": 6, "first": 100, "last": 200}],
                    "ring": [],
                    "fleet": {"local": {"diag_state": "DIAG_LIVE_VIA_USB", "diag_bytes": 204800}},
                    "cells_n": 1,
                    "gnss_n": 0,
                }
            else:
                body = {}
            route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

        page.route("**/api/**", handle_api)

        try:
            page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded")
            page.evaluate("var b=document.getElementById('bootz'); if(b) b.style.display='none';")
            page.wait_for_function("() => window._wsConstructs.length >= 1")

            # 1. Stalled boot handshake: attempt 1 times out at 5000ms -> WCL=1 (no double-increment despite sync onclose)
            boot1 = page.evaluate(
                """
                () => {
                    var fired = window._fireLastTimer(5000);
                    return {
                        fired: fired,
                        s0Closed: window._wsConstructs[0].closed,
                        wsIsNull: ws === null,
                        wcl: window.WCL || 0,
                        pollOn: window.pollOn || 0,
                        wsConnectT: _wsConnectT,
                        wsRetryT: _wsRetryT,
                    };
                }
                """
            )
            self.assertTrue(boot1["fired"])
            self.assertEqual(boot1["s0Closed"], 1)
            self.assertTrue(boot1["wsIsNull"])
            self.assertEqual(boot1["wcl"], 1)
            self.assertEqual(boot1["pollOn"], 0)
            self.assertEqual(boot1["wsConnectT"], 0)
            self.assertNotEqual(boot1["wsRetryT"], 0)

            # Retry after 2000ms opens s1; stalling s1 for 5000ms transitions to HTTP poll
            boot2 = page.evaluate(
                """
                () => {
                    var retryFired = window._fireLastTimer(2000);
                    var countAfterRetry = window._wsConstructs.length;
                    var hasConnectT = _wsConnectT !== 0;
                    var timeoutFired = window._fireLastTimer(5000);
                    return {
                        retryFired: retryFired,
                        countAfterRetry: countAfterRetry,
                        hasConnectT: hasConnectT,
                        timeoutFired: timeoutFired,
                        s1Closed: window._wsConstructs[countAfterRetry - 1].closed,
                        wsIsNull: ws === null,
                        wcl: window.WCL || 0,
                        pollOn: window.pollOn || 0,
                    };
                }
                """
            )
            self.assertTrue(boot2["retryFired"])
            self.assertEqual(boot2["countAfterRetry"], 2)
            self.assertTrue(boot2["hasConnectT"])
            self.assertTrue(boot2["timeoutFired"])
            self.assertEqual(boot2["s1Closed"], 1)
            self.assertTrue(boot2["wsIsNull"])
            self.assertEqual(boot2["wcl"], 0)
            self.assertEqual(boot2["pollOn"], 1)

            page.wait_for_function("() => _pollTicks === 1 && window.pollOn === 1 && !!M")
            ribbon_after_boot = page.evaluate(
                """
                () => {
                    var items = document.querySelectorAll("#ribbon .rb-item");
                    return items.length ? items[items.length - 1].querySelector(".rb-v").textContent : "";
                }
                """
            )
            self.assertEqual(ribbon_after_boot, "POLL LIVE")
            page.screenshot(path="/tmp/ghost_deck_ws_timeout_fallback.png")

            # 2. Stalled 10th-tick /ws upgrade probe during active polling -> recovers directly to poll()
            for expected_tick in range(2, 10):
                stage2_state["ts"] += 3.0
                self.assertTrue(page.evaluate("window._fireLastTimer(3000)"))
                page.wait_for_function(f"() => _pollTicks === {expected_tick}")

            stage2_state["ts"] += 3.0
            self.assertTrue(page.evaluate("window._fireLastTimer(3000)"))
            page.wait_for_function("() => _pollTicks === 0")

            ws_before_probe = page.evaluate("window._wsConstructs.length")
            hits_before_probe = stage2_state["hits"]
            probe_res = page.evaluate(
                """
                () => {
                    var upgradeFired = window._fireLastTimer(3000);
                    var probeSock = window._wsConstructs[window._wsConstructs.length - 1];
                    var connectTSet = _wsConnectT !== 0;
                    var timeoutFired = window._fireLastTimer(5000);
                    return {
                        upgradeFired: upgradeFired,
                        wsCount: window._wsConstructs.length,
                        connectTSet: connectTSet,
                        timeoutFired: timeoutFired,
                        probeClosed: probeSock.closed,
                        wsIsNull: ws === null,
                        pollOn: window.pollOn,
                        wsRetryT: _wsRetryT,
                    };
                }
                """
            )
            self.assertTrue(probe_res["upgradeFired"])
            self.assertEqual(probe_res["wsCount"], ws_before_probe + 1)
            self.assertTrue(probe_res["connectTSet"])
            self.assertTrue(probe_res["timeoutFired"])
            self.assertEqual(probe_res["probeClosed"], 1)
            self.assertTrue(probe_res["wsIsNull"])
            self.assertEqual(probe_res["pollOn"], 1)
            self.assertEqual(probe_res["wsRetryT"], 0)

            page.wait_for_function("() => _pollTicks === 1 && window.pollOn === 1")
            self.assertEqual(stage2_state["hits"], hits_before_probe + 1)
            active_poll_timers = page.evaluate(
                "window._capturedTimers.filter(function(t){ return t.ms === 3000 && !t.cleared && !t.fired && t.id === _pollT; }).length"
            )
            self.assertEqual(active_poll_timers, 1)

            # 3. Clean pauseLiveLink() timer cancellation during pending handshake
            pause_res = page.evaluate(
                """
                () => {
                    pauseLiveLink();
                    resumeLiveLink();
                    var sPending = window._wsConstructs[window._wsConstructs.length - 1];
                    var timerId = _wsConnectT;
                    var timerRec = null;
                    for (var i = window._capturedTimers.length - 1; i >= 0; i--) {
                        if (window._capturedTimers[i].id === timerId) {
                            timerRec = window._capturedTimers[i];
                            break;
                        }
                    }
                    pauseLiveLink();
                    var countAfterPause = window._wsConstructs.length;
                    // Invoking the cleared callback manually must remain a no-op
                    if (timerRec) timerRec.fn();
                    return {
                        hadTimer: timerId !== 0,
                        clearedFlag: timerRec ? timerRec.cleared : false,
                        wsConnectTAfterPause: _wsConnectT,
                        sPendingClosed: sPending.closed,
                        wsIsNull: ws === null,
                        wsCountUnchanged: window._wsConstructs.length === countAfterPause,
                        pollOn: window.pollOn,
                    };
                }
                """
            )
            self.assertTrue(pause_res["hadTimer"])
            self.assertTrue(pause_res["clearedFlag"])
            self.assertEqual(pause_res["wsConnectTAfterPause"], 0)
            self.assertEqual(pause_res["sPendingClosed"], 1)
            self.assertTrue(pause_res["wsIsNull"])
            self.assertTrue(pause_res["wsCountUnchanged"])
            self.assertEqual(pause_res["pollOn"], 0)

            # 4. Stalled resumeLiveLink() handshake recovers to HTTP poll after two timeouts
            hits_before_resume = stage2_state["hits"]
            resume_res = page.evaluate(
                """
                () => {
                    resumeLiveLink();
                    var t1 = window._fireLastTimer(5000);
                    var r1 = window._fireLastTimer(2000);
                    var t2 = window._fireLastTimer(5000);
                    return { t1: t1, r1: r1, t2: t2, pollOn: window.pollOn, wcl: window.WCL || 0 };
                }
                """
            )
            self.assertTrue(resume_res["t1"])
            self.assertTrue(resume_res["r1"])
            self.assertTrue(resume_res["t2"])
            self.assertEqual(resume_res["pollOn"], 1)
            self.assertEqual(resume_res["wcl"], 0)
            page.wait_for_function("() => _pollTicks === 1 && window.pollOn === 1")
            self.assertEqual(stage2_state["hits"], hits_before_resume + 1)

            # 5. Guard for readyState === 1 stubs without onopen (never aborted by timeout)
            open_stub_res = page.evaluate(
                """
                () => {
                    pauseLiveLink();
                    window._nextWsReadyState = 1;
                    resumeLiveLink();
                    var sOpen = window._wsConstructs[window._wsConstructs.length - 1];
                    var fired = window._fireLastTimer(5000);
                    return {
                        fired: fired,
                        closed: sOpen.closed,
                        stillActive: ws === sOpen,
                        wcl: window.WCL || 0,
                        pollOn: window.pollOn || 0,
                    };
                }
                """
            )
            self.assertTrue(open_stub_res["fired"])
            self.assertEqual(open_stub_res["closed"], 0)
            self.assertTrue(open_stub_res["stillActive"])
            self.assertEqual(open_stub_res["wcl"], 0)
            self.assertEqual(open_stub_res["pollOn"], 0)
            self.assertEqual(page_errors, [])
        finally:
            context.close()
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
