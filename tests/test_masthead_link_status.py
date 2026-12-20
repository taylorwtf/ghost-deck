"""Playwright and static ES5 regression tests for decoupled masthead link-status updater."""

import http.server
import json
import os
import re
import socketserver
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


def _sample_stage2():
    now = time.time()
    return {
        "state": {
            "lte": "DIAG_LIVE_VIA_USB",
            "wifi": "SCANNING",
            "ble": "STANDBY",
            "gnss": "STANDBY",
            "rtl_sdr": "STANDBY",
            "lte_diag_bytes": 524288,
            "wifi_networks": 2,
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
            },
            {
                "bssid": "aa:bb:cc:dd:ee:02",
                "ssid": "GUEST_5G",
                "mhz": 5180,
                "chan": 36,
                "rssi": -66,
                "cipher": "WPA2",
                "first": now - 900,
                "last": now - 4,
            },
        ],
        "watchdog": {"alerts": [], "rules_active": ["NEW_BSSID"]},
        "phy": {"last_rssi": -72, "vals": [-74, -73, -72, -71]},
        "ring": [{"name": "ring_0.dlf", "size": 1048576}],
        "ha_ts": now - 10,
        "cells_n": 1,
        "gnss_n": 0,
    }


def _strip_js_strings_and_comments(src):
    pattern = re.compile(
        r"//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\""
    )
    return pattern.sub(" ", src)


class TestMastheadLinkStatus(unittest.TestCase):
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

    def _new_page(self, stage2_handler=None, ws_script=None):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        default_ws_script = """
        window.__wsInstances = [];
        window.WebSocket = function(url) {
            this.url = url;
            this.readyState = 1;
            this.close = function() {
                this.readyState = 3;
                if (typeof this.onclose === "function") this.onclose();
            };
            this.send = function() {};
            window.__wsInstances.push(this);
        };
        """
        page.add_init_script(ws_script if ws_script is not None else default_ws_script)

        def handle_api(route):
            url = route.request.url
            if "/api/stage2" in url:
                if stage2_handler is not None:
                    stage2_handler(route)
                    return
                body = _sample_stage2()
            elif "/api/wifi" in url:
                body = _sample_stage2()["wifi"]
            elif "/api/insights" in url:
                body = {"contacts": {}, "arrivals": [], "approaching": [], "receding": []}
            elif "/api/meta" in url:
                body = {"watch": [], "occ": {"2.4G": 1, "SUB5": 0, "5G": 1}, "presence_1h": 2}
            elif "/api/estate" in url:
                body = {
                    "battery_pct": 85,
                    "usb_online": "1",
                    "daemons_up": 4,
                    "daemons_total": 4,
                    "rfdb_bytes": 10485760,
                    "alerts_n": 0,
                }
            else:
                body = {}
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(body),
            )

        page.route("**/api/**", handle_api)
        page.goto(
            f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded"
        )
        page.evaluate(
            "var b=document.getElementById('bootz'); if(b) b.style.display='none';"
        )
        return context, page, page_errors

    def _read_link_dom(self, page):
        return page.evaluate(
            """
            () => {
                var subEl = document.getElementById("sub");
                var lightEl = document.getElementById("light");
                var items = document.querySelectorAll("#ribbon .rb-item");
                var linkVal = null, linkCls = null;
                for (var i = 0; i < items.length; i++) {
                    var k = items[i].querySelector(".rb-k");
                    if (k && k.textContent === "LINK") {
                        var v = items[i].querySelector(".rb-v");
                        linkVal = v ? v.textContent : null;
                        linkCls = items[i].className;
                        break;
                    }
                }
                return {
                    sub: subEl ? subEl.textContent : null,
                    lightCls: lightEl ? lightEl.className : null,
                    linkVal: linkVal,
                    linkCls: linkCls,
                    histLen: hist.length
                };
            }
            """
        )

    def test_strict_es5_syntax_in_link_status_and_hooks(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        m_ribbon = re.search(
            r"var _hudRibbonLinkSlot=null;.*?function updateHudRibbon\(items\)\{.*?\n\}\n",
            html,
            re.DOTALL,
        )
        m_link = re.search(
            r"function updateLinkStatus\(nowS\)\{.*?\n\}\n", html, re.DOTALL
        )
        m_conn = re.search(
            r"var _pollT=null;\nfunction connect\(\)\{.*?function poll\(\)\{.*?\}\n",
            html,
            re.DOTALL,
        )
        m_hooks = re.search(
            r"function tickClock\(\)\{.*?window\.addEventListener\(\"online\".*?\n",
            html,
            re.DOTALL,
        )

        self.assertIsNotNone(m_ribbon, "Could not locate ribbon link helpers")
        self.assertIsNotNone(m_link, "Could not locate updateLinkStatus()")
        self.assertIsNotNone(m_conn, "Could not locate connect()/poll()")
        self.assertIsNotNone(m_hooks, "Could not locate tickClock/lifecycle hooks")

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
        ]
        snippets = {
            "ribbon": m_ribbon.group(0),
            "updateLinkStatus": m_link.group(0),
            "connect_poll": m_conn.group(0),
            "hooks": m_hooks.group(0),
        }
        for name, code in snippets.items():
            cleaned = _strip_js_strings_and_comments(code)
            for pat, label in es6_patterns:
                self.assertIsNone(
                    re.search(pat, cleaned),
                    f"Found non-ES5 {label} in {name}: {code}",
                )

    def test_ws_onclose_updates_masthead_and_ribbon_without_hist_growth(self):
        context, page, page_errors = self._new_page()
        try:
            payload = _sample_stage2()
            page.evaluate(
                """
                (d) => {
                    window._alertSoundCalls = 0;
                    var origAlertSound = alertSound;
                    alertSound = function() { window._alertSoundCalls++; return origAlertSound.apply(this, arguments); };
                    ws.onmessage({ data: JSON.stringify(d) });
                }
                """,
                payload,
            )
            live = self._read_link_dom(page)
            self.assertIn("CONTACTS LIVE", live["sub"])
            self.assertEqual(live["lightCls"], "")
            self.assertEqual(live["linkVal"], "WS LIVE")
            self.assertIn("st-live", live["linkCls"])
            hist_before = live["histLen"]
            self.assertGreaterEqual(hist_before, 1)

            if os.environ.get("CAPTURE_LINK_SCREENSHOTS"):
                page.wait_for_timeout(120)
                page.screenshot(path="/tmp/hud_link_live.png")

            # Close WebSocket and verify immediate LINK DOWN / alert / WS DOWN within 500ms
            t0 = time.monotonic()
            page.evaluate(
                """
                () => {
                    window._alertSoundCallsBeforeClose = window._alertSoundCalls;
                    ws.onclose();
                }
                """
            )
            page.wait_for_function(
                """() => {
                    var s = document.getElementById("sub");
                    return s && s.textContent.indexOf("LINK DOWN") !== -1;
                }""",
                timeout=500,
            )
            elapsed_ms = (time.monotonic() - t0) * 1000
            self.assertLess(elapsed_ms, 500)

            down = self._read_link_dom(page)
            self.assertIn("LINK DOWN", down["sub"])
            self.assertEqual(down["lightCls"], "alert")
            self.assertEqual(down["linkVal"], "WS DOWN")
            self.assertIn("st-sb", down["linkCls"])
            self.assertEqual(down["histLen"], hist_before)

            sound_delta = page.evaluate(
                "() => window._alertSoundCalls - window._alertSoundCallsBeforeClose"
            )
            self.assertEqual(sound_delta, 0)

            if os.environ.get("CAPTURE_LINK_SCREENSHOTS"):
                page.wait_for_timeout(120)
                page.screenshot(path="/tmp/hud_link_down.png")

            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_poll_failure_shows_link_down_until_live_response_restores(self):
        fail_stage2 = {"fail": True}

        def stage2_handler(route):
            if fail_stage2["fail"]:
                route.fulfill(status=503, content_type="application/json", body='{"err":"down"}')
            else:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(_sample_stage2()),
                )

        context, page, page_errors = self._new_page(stage2_handler=stage2_handler)
        try:
            # Start in live state
            page.evaluate(
                "(d) => { ws.onmessage({ data: JSON.stringify(d) }); }",
                _sample_stage2(),
            )
            self.assertEqual(self._read_link_dom(page)["linkVal"], "WS LIVE")

            # Trigger poll while /api/stage2 fails with 503
            page.evaluate("() => { poll(); }")
            page.wait_for_function(
                """() => {
                    var s = document.getElementById("sub");
                    return s && s.textContent.indexOf("LINK DOWN") !== -1;
                }""",
                timeout=1000,
            )
            down = self._read_link_dom(page)
            self.assertIn("LINK DOWN", down["sub"])
            self.assertEqual(down["lightCls"], "alert")
            self.assertEqual(down["linkVal"], "WS DOWN")

            # Restore /api/stage2 and trigger poll -> live status returns
            fail_stage2["fail"] = False
            page.evaluate("() => { poll(); }")
            page.wait_for_function(
                """() => {
                    var s = document.getElementById("sub");
                    return s && s.textContent.indexOf("CONTACTS LIVE") !== -1;
                }""",
                timeout=1000,
            )
            restored = self._read_link_dom(page)
            self.assertIn("CONTACTS LIVE", restored["sub"])
            self.assertEqual(restored["lightCls"], "")
            self.assertEqual(restored["linkVal"], "WS LIVE")
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_silent_stall_tick_clock_and_unified_20s_threshold(self):
        context, page, page_errors = self._new_page()
        try:
            res = page.evaluate(
                """
                (d) => {
                    var fakeNow = 1700000000000;
                    var origNow = Date.now;
                    Date.now = function() { return fakeNow; };
                    try {
                        ws.onmessage({ data: JSON.stringify(d) });
                        var hist0 = hist.length;

                        function snap() {
                            var sub = document.getElementById("sub").textContent;
                            var light = document.getElementById("light").className;
                            var linkEl = null;
                            var items = document.querySelectorAll("#ribbon .rb-item");
                            for (var i = 0; i < items.length; i++) {
                                if (items[i].querySelector(".rb-k").textContent === "LINK") {
                                    linkEl = items[i].querySelector(".rb-v").textContent;
                                }
                            }
                            return { sub: sub, light: light, link: linkEl, histLen: hist.length };
                        }

                        // Exactly 20.0s elapsed: staleSec === 20 is NOT > 20 -> both #sub and LINK stay live
                        fakeNow += 20000;
                        tickClock();
                        var at20 = snap();

                        // 20.5s elapsed: staleSec > 20 -> both #sub and LINK flip to down, hist unchanged
                        fakeNow += 500;
                        tickClock();
                        var at20_5 = snap();

                        // Additional 1s ticks do not grow hist and cause zero DOM mutations
                        var muts = 0;
                        var mo = new MutationObserver(function(ms) { muts += ms.length; });
                        mo.observe(document.getElementById("sub"), { childList: true, characterData: true, subtree: true });
                        mo.observe(document.getElementById("light"), { attributes: true });
                        mo.observe(document.getElementById("ribbon"), { childList: true, characterData: true, attributes: true, subtree: true });
                        fakeNow += 1000;
                        tickClock();
                        fakeNow += 1000;
                        tickClock();
                        muts += mo.takeRecords().length;
                        mo.disconnect();
                        var afterIdleTicks = snap();

                        return {
                            hist0: hist0,
                            at20: at20,
                            at20_5: at20_5,
                            afterIdleTicks: afterIdleTicks,
                            idleMuts: muts
                        };
                    } finally {
                        Date.now = origNow;
                    }
                }
                """,
                _sample_stage2(),
            )
            self.assertIn("CONTACTS LIVE", res["at20"]["sub"])
            self.assertEqual(res["at20"]["light"], "")
            self.assertEqual(res["at20"]["link"], "WS LIVE")
            self.assertEqual(res["at20"]["histLen"], res["hist0"])

            self.assertIn("LINK DOWN", res["at20_5"]["sub"])
            self.assertEqual(res["at20_5"]["light"], "alert")
            self.assertEqual(res["at20_5"]["link"], "WS DOWN")
            self.assertEqual(res["at20_5"]["histLen"], res["hist0"])

            self.assertEqual(res["afterIdleTicks"]["histLen"], res["hist0"])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_swr_cached_outage_surfaces_link_down_instead_of_cached_label(self):
        context, page, page_errors = self._new_page()
        try:
            res = page.evaluate(
                """
                (d) => {
                    var now = Date.now();
                    M = d;
                    IS_CACHED = true;
                    CACHE_TS = now - 5000;
                    lastMsg = CACHE_TS;
                    render();
                    var before = {
                        sub: document.getElementById("sub").textContent,
                        light: document.getElementById("light").className
                    };

                    // Simulate transport close while IS_CACHED is still true
                    ws.onclose();
                    var linkVal = null;
                    var items = document.querySelectorAll("#ribbon .rb-item");
                    for (var i = 0; i < items.length; i++) {
                        if (items[i].querySelector(".rb-k").textContent === "LINK") {
                            linkVal = items[i].querySelector(".rb-v").textContent;
                        }
                    }
                    var after = {
                        sub: document.getElementById("sub").textContent,
                        light: document.getElementById("light").className,
                        linkVal: linkVal,
                        isCached: IS_CACHED
                    };
                    return { before: before, after: after };
                }
                """,
                _sample_stage2(),
            )
            self.assertIn("CACHED", res["before"]["sub"])
            self.assertEqual(res["before"]["light"], "")
            self.assertTrue(res["after"]["isCached"])
            self.assertIn("LINK DOWN", res["after"]["sub"])
            self.assertEqual(res["after"]["light"], "alert")
            self.assertEqual(res["after"]["linkVal"], "WS DOWN")
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_offline_online_visibilitychange_and_connect_catch_with_null_M(self):
        context, page, page_errors = self._new_page()
        try:
            res = page.evaluate(
                """
                () => {
                    M = null;
                    lastMsg = Date.now();
                    IS_CACHED = false;
                    updateLinkStatus();
                    var subBefore = document.getElementById("sub").textContent;

                    // Dispatch offline with M === null
                    window.dispatchEvent(new Event("offline"));
                    var afterOffline = {
                        sub: document.getElementById("sub").textContent,
                        light: document.getElementById("light").className
                    };

                    // Dispatch visibilitychange (resume) with M === null
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return false; }
                    });
                    document.dispatchEvent(new Event("visibilitychange"));
                    var afterVis = {
                        sub: document.getElementById("sub").textContent,
                        light: document.getElementById("light").className
                    };

                    // Dispatch online -> should trigger connect() when ws is stale/closed
                    var wsBeforeOnline = window.__wsInstances.length;
                    window.pollOn = 0;
                    window.dispatchEvent(new Event("online"));
                    var wsAfterOnline = window.__wsInstances.length;

                    // connect() catch fallback when WebSocket constructor throws
                    var origWS = window.WebSocket;
                    var origPoll = window.poll;
                    var pollCalled = 0;
                    window.poll = function() { pollCalled++; };
                    window.WebSocket = function() { throw new Error("WS blocked"); };
                    lastMsg = Date.now();
                    updateLinkStatus();
                    connect();
                    var afterCatch = {
                        sub: document.getElementById("sub").textContent,
                        light: document.getElementById("light").className,
                        pollCalled: pollCalled
                    };
                    window.WebSocket = origWS;
                    window.poll = origPoll;

                    return {
                        subBefore: subBefore,
                        afterOffline: afterOffline,
                        afterVis: afterVis,
                        wsBeforeOnline: wsBeforeOnline,
                        wsAfterOnline: wsAfterOnline,
                        afterCatch: afterCatch
                    };
                }
                """
            )
            self.assertIn("MONITORING", res["subBefore"])
            self.assertIn("LINK DOWN", res["afterOffline"]["sub"])
            self.assertEqual(res["afterOffline"]["light"], "alert")
            self.assertIn("LINK DOWN", res["afterVis"]["sub"])
            self.assertEqual(res["afterVis"]["light"], "alert")
            self.assertGreater(res["wsAfterOnline"], res["wsBeforeOnline"])
            self.assertIn("LINK DOWN", res["afterCatch"]["sub"])
            self.assertEqual(res["afterCatch"]["light"], "alert")
            self.assertEqual(res["afterCatch"]["pollCalled"], 1)
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
