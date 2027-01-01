"""Playwright and static ES5 tests for the centralized LINK connection state machine and HUD offline degradation."""

import http.server
import json
import os
import re
import shutil
import socketserver
import subprocess
import threading
import time
import unittest

from playwright.sync_api import sync_playwright

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=DECK_DIR, **kwargs)

    def log_message(self, format, *args):
        pass


class _ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


def _sample_payload(diag_bytes=204800, rssi=-54):
    now = time.time()
    return {
        "ts": now,
        "state": {
            "lte": "DIAG_LIVE_VIA_USB",
            "wifi": "SCANNING",
            "ble": "STANDBY",
            "gnss": "STANDBY",
            "rtl_sdr": "STANDBY",
            "wifi_networks": 2,
            "lte_diag_bytes": diag_bytes,
            "lte_cells": [
                {
                    "pci": 101,
                    "earfcn": 600,
                    "rsrp": -76,
                    "t": now - 2,
                    "src": "diag",
                }
            ],
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        },
        "wifi": [
            {
                "bssid": "aa:bb:cc:dd:ee:01",
                "ssid": "CORP_AP_01",
                "mhz": 2437,
                "chan": 6,
                "rssi": rssi,
                "cipher": "WPA2",
                "first": now - 1200,
                "last": now - 2,
            },
            {
                "bssid": "aa:bb:cc:dd:ee:02",
                "ssid": "GUEST_5G",
                "mhz": 5180,
                "chan": 36,
                "rssi": rssi - 12,
                "cipher": "WPA2",
                "first": now - 900,
                "last": now - 4,
            },
        ],
        "watchdog": {"alerts": [], "rules_active": ["NEW_BSSID"]},
        "phy": {"last_rssi": -70, "vals": [-73, -72, -71, -70]},
        "ring": [{"name": "ring_0.dlf", "size": 1048576}],
        "ha_ts": now - 12,
        "cells_n": 1,
        "gnss_n": 0,
    }


def _find_acorn():
    path = shutil.which("acorn")
    if path:
        return path
    fallback = "/opt/npm-tools/node_modules/.bin/acorn"
    if os.path.isfile(fallback):
        return fallback
    return None


class TestConnectionStateMachineStatic(unittest.TestCase):
    def test_strict_es5_compliance_and_css_guardrails(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        # Verify centralized state machine symbols exist
        for sym in (
            "var LINK_STATES=",
            "var LINK=",
            "function deriveLinkState(",
            "function updateLinkState(",
            "function _probeWsRecovery(",
            'window.addEventListener("offline"',
            'window.addEventListener("online"',
            "body.link-down",
        ):
            self.assertIn(sym, html, f"Expected {sym!r} in deck/index.html")

        # Verify body.link-down CSS rules do not introduce px font-size
        css_rules = re.findall(r"body\.link-down[^\n]*", html)
        self.assertTrue(css_rules, "Expected body.link-down CSS rules")
        for rule in css_rules:
            self.assertIsNone(
                re.search(r"font-size\s*:\s*[\d.]+px", rule),
                f"Found forbidden px font-size in body.link-down rule: {rule}",
            )

        # Full inline script ES5 verification with acorn (if installed) and node --check
        scripts = re.findall(r"<script(?:\s[^>]*)?>(.*?)</script>", html, re.DOTALL)
        self.assertTrue(scripts, "Expected inline script in deck/index.html")
        main_script = max(scripts, key=len)

        node_proc = subprocess.run(
            ["node", "--check"],
            input=main_script,
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(
            node_proc.returncode, 0, f"node --check failed: {node_proc.stderr}"
        )

        acorn_bin = _find_acorn()
        if acorn_bin:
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


class TestConnectionStateMachineE2E(unittest.TestCase):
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

    def _new_page(self, stage2_mode=None, offline_at_boot=False):
        """Launch index.html with deterministic WebSocket and timer instrumentation."""
        mode = stage2_mode if stage2_mode is not None else {"ok": True, "hits": 0, "diag_bytes": 204800}
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        offline_js = (
            'Object.defineProperty(navigator, "onLine", { configurable: true, get: function() { return false; } });'
            if offline_at_boot
            else ""
        )
        page.add_init_script(
            f"""
            {offline_js}
            window._wsConstructs = [];
            window._capturedTimers = [];
            var _nativeSetTimeout = window.setTimeout;
            var _nativeClearTimeout = window.clearTimeout;
            window.setTimeout = function(fn, ms) {{
                if (ms === 3000 || ms === 2000 || ms === 5000) {{
                    var id = _nativeSetTimeout(function() {{}}, 600000);
                    window._capturedTimers.push({{ id: id, fn: fn, ms: ms, cleared: false, fired: false }});
                    return id;
                }}
                return _nativeSetTimeout.apply(window, arguments);
            }};
            window.clearTimeout = function(id) {{
                for (var i = 0; i < window._capturedTimers.length; i++) {{
                    if (window._capturedTimers[i].id === id) {{
                        window._capturedTimers[i].cleared = true;
                    }}
                }}
                return _nativeClearTimeout.apply(window, arguments);
            }};
            window.WebSocket = function(url) {{
                var inst = {{
                    url: url,
                    readyState: 0,
                    closed: 0,
                    close: function() {{ this.closed++; this.readyState = 3; }},
                    send: function() {{}}
                }};
                window._wsConstructs.push(inst);
                return inst;
            }};
            """
        )

        def handle_api(route):
            url = route.request.url
            if "/api/stage2" in url:
                mode["hits"] += 1
                if not mode["ok"]:
                    route.abort("failed")
                    return
                body = _sample_payload(diag_bytes=mode["diag_bytes"])
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(body),
                )
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({}),
            )

        page.route("**/api/**", handle_api)
        page.goto(
            f"http://127.0.0.1:{self.port}/index.html",
            wait_until="domcontentloaded",
        )
        page.evaluate(
            "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
        )
        return context, page, page_errors, mode

    def _read_ui_state(self, page):
        return page.evaluate(
            """
            () => {
                var items = document.querySelectorAll("#ribbon .rb-item");
                var linkVal = items.length ? items[items.length - 1].querySelector(".rb-v").textContent : "";
                var linkCls = items.length ? items[items.length - 1].className : "";
                return {
                    linkState: LINK.state,
                    downSince: LINK.downSince,
                    wsFails: LINK.wsFails,
                    pollFails: LINK.pollFails,
                    offline: LINK.offline,
                    sub: (document.getElementById("sub") || {}).textContent || "",
                    light: (document.getElementById("light") || {}).className || "",
                    linkVal: linkVal,
                    linkCls: linkCls,
                    bodyLinkDown: document.body.classList.contains("link-down"),
                    histLen: hist.length,
                    pollOn: window.pollOn || 0,
                    pollT: _pollT,
                    wsCount: window._wsConstructs.length,
                    isCached: IS_CACHED,
                };
            }
            """
        )

    def test_all_transport_and_lifecycle_transitions(self):
        mode = {"ok": True, "hits": 0, "diag_bytes": 204800}
        context, page, page_errors, mode = self._new_page(stage2_mode=mode)
        try:
            page.wait_for_function("() => window._wsConstructs.length >= 1")

            # 1. Deliver live WS telemetry -> LIVE_WS, WS LIVE, no body.link-down
            payload = _sample_payload(diag_bytes=204800)
            page.evaluate(
                """(p) => {
                    var s = window._wsConstructs[0];
                    s.readyState = 1;
                    if (s.onopen) s.onopen();
                    if (s.onmessage) s.onmessage({ data: JSON.stringify(p) });
                }""",
                payload,
            )
            st_live = self._read_ui_state(page)
            self.assertEqual(st_live["linkState"], "LIVE_WS")
            self.assertEqual(st_live["downSince"], 0)
            self.assertTrue(st_live["sub"].startswith("CONTACTS LIVE"))
            self.assertEqual(st_live["light"], "")
            self.assertEqual(st_live["linkVal"], "WS LIVE")
            self.assertFalse(st_live["bodyLinkDown"])
            hist_after_live = st_live["histLen"]
            self.assertGreaterEqual(hist_after_live, 1)

            if os.environ.get("CAPTURE_LINK_SCREENSHOTS"):
                page.wait_for_timeout(120)
                page.screenshot(path="/tmp/hud_live_ws.png")

            # 2. Simulated WebSocket close -> LINK_DOWN, LINK DOWN, alert, WS DOWN, body.link-down, no duplicate hist
            page.evaluate(
                """() => {
                    var s = window._wsConstructs[0];
                    s.readyState = 3;
                    if (s.onclose) s.onclose();
                }"""
            )
            st_close = self._read_ui_state(page)
            self.assertEqual(st_close["linkState"], "LINK_DOWN")
            self.assertGreater(st_close["downSince"], 0)
            self.assertEqual(st_close["wsFails"], 1)
            self.assertTrue(st_close["sub"].startswith("LINK DOWN"))
            self.assertEqual(st_close["light"], "alert")
            self.assertEqual(st_close["linkVal"], "WS DOWN")
            self.assertTrue(st_close["bodyLinkDown"])
            self.assertEqual(st_close["histLen"], hist_after_live)

            if os.environ.get("CAPTURE_LINK_SCREENSHOTS"):
                page.wait_for_timeout(120)
                page.screenshot(path="/tmp/hud_link_down.png")

            # 3. Successful /api/stage2 fallback poll -> LIVE_POLL, clears body.link-down, displays POLL LIVE
            mode["ok"] = True
            mode["diag_bytes"] = 256000
            page.evaluate("() => { poll(); }")
            page.wait_for_function("() => LINK.state === 'LIVE_POLL'")
            st_poll = self._read_ui_state(page)
            self.assertEqual(st_poll["linkState"], "LIVE_POLL")
            self.assertEqual(st_poll["downSince"], 0)
            self.assertEqual(st_poll["pollFails"], 0)
            self.assertTrue(st_poll["sub"].startswith("CONTACTS LIVE"))
            self.assertEqual(st_poll["light"], "")
            self.assertEqual(st_poll["linkVal"], "POLL LIVE")
            self.assertFalse(st_poll["bodyLinkDown"])
            hist_after_poll = st_poll["histLen"]

            if os.environ.get("CAPTURE_LINK_SCREENSHOTS"):
                page.wait_for_timeout(120)
                page.screenshot(path="/tmp/hud_live_poll.png")

            # 4. Failed /api/stage2 poll (.catch) -> LINK_DOWN, LINK DOWN, alert, WS DOWN, body.link-down, no hist push
            mode["ok"] = False
            page.evaluate("() => { poll(); }")
            page.wait_for_function("() => LINK.state === 'LINK_DOWN' && LINK.pollFails >= 1")
            st_poll_err = self._read_ui_state(page)
            self.assertEqual(st_poll_err["linkState"], "LINK_DOWN")
            self.assertGreaterEqual(st_poll_err["pollFails"], 1)
            self.assertTrue(st_poll_err["sub"].startswith("LINK DOWN"))
            self.assertEqual(st_poll_err["light"], "alert")
            self.assertEqual(st_poll_err["linkVal"], "WS DOWN")
            self.assertTrue(st_poll_err["bodyLinkDown"])
            self.assertEqual(st_poll_err["histLen"], hist_after_poll)

            # Recover back to LIVE_POLL, then test online event recovery to WS LIVE
            mode["ok"] = True
            mode["diag_bytes"] = 300000
            page.evaluate("() => { poll(); }")
            page.wait_for_function("() => LINK.state === 'LIVE_POLL'")
            ws_before_online = page.evaluate("window._wsConstructs.length")
            hist_before_online = page.evaluate("hist.length")

            # Rapid duplicate online events must only construct ONE WS and cancel poll timer cleanly
            page.evaluate(
                """() => {
                    window.dispatchEvent(new Event("online"));
                    window.dispatchEvent(new Event("online"));
                    window.dispatchEvent(new Event("online"));
                }"""
            )
            self.assertEqual(page.evaluate("window._wsConstructs.length"), ws_before_online + 1)
            self.assertEqual(page.evaluate("_pollT"), 0)

            # Probed WS opens -> upgrades to LIVE_WS, WS LIVE, no duplicate hist
            page.evaluate(
                """() => {
                    var s = window._wsConstructs[window._wsConstructs.length - 1];
                    s.readyState = 1;
                    if (s.onopen) s.onopen();
                }"""
            )
            st_ws_up = self._read_ui_state(page)
            self.assertEqual(st_ws_up["linkState"], "LIVE_WS")
            self.assertEqual(st_ws_up["linkVal"], "WS LIVE")
            self.assertFalse(st_ws_up["bodyLinkDown"])
            self.assertEqual(st_ws_up["pollOn"], 0)
            self.assertEqual(st_ws_up["pollT"], 0)
            self.assertEqual(st_ws_up["histLen"], hist_before_online)

            # 5. Silent 21-second stall -> tickClock() transitions to LINK_DOWN without hist push
            hist_before_stall = st_ws_up["histLen"]
            page.evaluate(
                """() => {
                    lastMsg = Date.now() - 21500;
                    tickClock();
                }"""
            )
            st_stall = self._read_ui_state(page)
            self.assertEqual(st_stall["linkState"], "LINK_DOWN")
            self.assertTrue(st_stall["sub"].startswith("LINK DOWN"))
            self.assertEqual(st_stall["light"], "alert")
            self.assertEqual(st_stall["linkVal"], "WS DOWN")
            self.assertTrue(st_stall["bodyLinkDown"])
            self.assertEqual(st_stall["histLen"], hist_before_stall)

            # Recover via heartbeat
            page.evaluate(
                """() => {
                    var s = window._wsConstructs[window._wsConstructs.length - 1];
                    if (s.onmessage) s.onmessage({ data: '{"hb":true}' });
                }"""
            )
            st_hb = self._read_ui_state(page)
            self.assertEqual(st_hb["linkState"], "LIVE_WS")
            self.assertFalse(st_hb["bodyLinkDown"])
            self.assertEqual(st_hb["linkVal"], "WS LIVE")
            self.assertEqual(st_hb["histLen"], hist_before_stall)

            # 6. Browser offline event -> LINK_DOWN, LINK DOWN, alert, WS DOWN, body.link-down
            page.evaluate('() => { window.dispatchEvent(new Event("offline")); }')
            st_off = self._read_ui_state(page)
            self.assertEqual(st_off["linkState"], "LINK_DOWN")
            self.assertTrue(st_off["offline"])
            self.assertTrue(st_off["sub"].startswith("LINK DOWN"))
            self.assertEqual(st_off["light"], "alert")
            self.assertEqual(st_off["linkVal"], "WS DOWN")
            self.assertTrue(st_off["bodyLinkDown"])
            self.assertEqual(st_off["histLen"], hist_before_stall)

            # Cached + offline -> CACHED_OFFLINE, #sub shows CACHED + LINK DOWN, alert, WS DOWN, body.link-down
            page.evaluate(
                """() => {
                    IS_CACHED = true;
                    CACHE_TS = Date.now() - 15000;
                    window.dispatchEvent(new Event("offline"));
                }"""
            )
            st_cached_off = self._read_ui_state(page)
            self.assertEqual(st_cached_off["linkState"], "CACHED_OFFLINE")
            self.assertIn("CACHED", st_cached_off["sub"])
            self.assertIn("LINK DOWN", st_cached_off["sub"])
            self.assertEqual(st_cached_off["light"], "alert")
            self.assertEqual(st_cached_off["linkVal"], "WS DOWN")
            self.assertTrue(st_cached_off["bodyLinkDown"])
            page.evaluate("() => { IS_CACHED = false; LINK.offline = false; }")

            # 7. visibilitychange hide + resume -> single clean reconnect, no duplicate poll timers, no duplicate hist
            ws_before_vis = page.evaluate("window._wsConstructs.length")
            hist_before_vis = page.evaluate("hist.length")
            page.evaluate(
                """() => {
                    Object.defineProperty(document, "hidden", { configurable: true, get: function() { return true; } });
                    document.dispatchEvent(new Event("visibilitychange"));
                    Object.defineProperty(document, "hidden", { configurable: true, get: function() { return false; } });
                    document.dispatchEvent(new Event("visibilitychange"));
                }"""
            )
            st_vis = self._read_ui_state(page)
            self.assertEqual(st_vis["wsCount"], ws_before_vis + 1)
            self.assertEqual(st_vis["pollT"], 0)
            self.assertEqual(st_vis["histLen"], hist_before_vis)

            # 8. render({linkOnly: true}) and render({noTelemetry: true}) never push to hist
            page.evaluate(
                """() => {
                    render({ linkOnly: true });
                    render({ noTelemetry: true });
                }"""
            )
            self.assertEqual(page.evaluate("hist.length"), hist_before_vis)
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_cold_start_null_m_while_offline_shows_link_down(self):
        mode = {"ok": False, "hits": 0, "diag_bytes": 0}
        context, page, page_errors, _ = self._new_page(
            stage2_mode=mode, offline_at_boot=True
        )
        try:
            page.wait_for_timeout(120)
            st = page.evaluate(
                """
                () => ({
                    mIsNull: M === null,
                    linkState: LINK.state,
                    sub: (document.getElementById("sub") || {}).textContent || "",
                    light: (document.getElementById("light") || {}).className || "",
                    bodyLinkDown: document.body.classList.contains("link-down"),
                })
                """
            )
            self.assertTrue(st["mIsNull"])
            self.assertEqual(st["linkState"], "LINK_DOWN")
            self.assertTrue(st["sub"].startswith("LINK DOWN"))
            self.assertEqual(st["light"], "alert")
            self.assertTrue(st["bodyLinkDown"])
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
