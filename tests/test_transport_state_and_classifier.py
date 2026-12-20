#!/usr/bin/env python3
"""Playwright and static ES5 tests for the client transport state machine, staleness checks, strict sensor classifier, and operator rig liveness."""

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


def _make_stage2(ts_offset_sec=0, lte="DIAG_LIVE_VIA_USB", wifi="LIVE", rtl_sdr="STANDBY_NOT_PRESENT"):
    now = time.time()
    ts_str = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - ts_offset_sec))
    return {
        "state": {
            "lte": lte,
            "wifi": wifi,
            "ble": "STANDBY",
            "gnss": "STANDBY",
            "rtl_sdr": rtl_sdr,
            "lte_diag_bytes": 512000,
            "wifi_networks": 2,
            "lte_cells": [
                {
                    "pci": 101,
                    "earfcn": 600,
                    "rsrp": -78,
                    "t": now - 3,
                    "src": "diag",
                    "mib": {"dl_bw": "10MHz", "phich": "1/6"},
                }
            ],
            "ts": ts_str,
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


MOCK_WS_INIT_SCRIPT = """
(() => {
    window.__MOCK_SOCKETS = [];
    window.__ORIG_WS = window.WebSocket;
    function MockWebSocket(url) {
        this.url = url;
        this.readyState = 0;
        this.onopen = null;
        this.onmessage = null;
        this.onerror = null;
        this.onclose = null;
        window.__MOCK_SOCKETS.push(this);
    }
    MockWebSocket.CONNECTING = 0;
    MockWebSocket.OPEN = 1;
    MockWebSocket.CLOSING = 2;
    MockWebSocket.CLOSED = 3;
    MockWebSocket.prototype.close = function() {
        this.readyState = 3;
        if (this.onclose) this.onclose({});
    };
    MockWebSocket.prototype.send = function() {};
    MockWebSocket.prototype.__open = function() {
        this.readyState = 1;
        if (this.onopen) this.onopen({});
    };
    MockWebSocket.prototype.__message = function(data) {
        if (this.onmessage) this.onmessage({data: typeof data === "string" ? data : JSON.stringify(data)});
    };
    MockWebSocket.prototype.__error = function() {
        if (this.onerror) this.onerror({});
    };
    MockWebSocket.prototype.__close = function() {
        this.readyState = 3;
        if (this.onclose) this.onclose({});
    };
    window.WebSocket = MockWebSocket;
})();
"""


class TestTransportStateAndClassifier(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = _ReusableTCPServer(("127.0.0.1", 0), _QuietHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-gpu", "--disable-dev-shm-usage"],
        )

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.close()
        finally:
            cls.pw.stop()
            cls.httpd.shutdown()
            cls.httpd.server_close()

    def _new_page(self, stage2_payload=None):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.add_init_script(MOCK_WS_INIT_SCRIPT)

        payload_box = {"data": stage2_payload if stage2_payload is not None else _make_stage2()}

        def handle_api(route):
            url = route.request.url
            if "/api/stage2" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(payload_box["data"]),
                )
            elif "/api/hist" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"phy": [], "cellcounts": []}),
                )
            elif "/api/insights" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"contacts": {}, "arrivals": [], "approaching": [], "receding": []}),
                )
            else:
                route.fulfill(status=200, content_type="application/json", body="{}")

        page.route("**/api/**", handle_api)
        page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded")
        page.wait_for_function("() => typeof connect === 'function' && window.__MOCK_SOCKETS.length >= 1")
        return context, page, page_errors, payload_box

    def test_strict_es5_syntax_in_transport_and_classifier_helpers(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()
        m_helpers = re.search(
            r"var TRANSPORT=.*?function updateOpState\(.*?\n\}\n",
            html,
            re.DOTALL,
        )
        m_connect = re.search(
            r"function connect\(\)\{.*?setInterval\(checkStaleness,2000\);\n",
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(m_helpers, "Could not locate transport/classifier helpers")
        self.assertIsNotNone(m_connect, "Could not locate connect/poll/checkStaleness")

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
        for name, code in (("helpers", m_helpers.group(0)), ("connect", m_connect.group(0))):
            for pat, label in es6_patterns:
                self.assertIsNone(
                    re.search(pat, code),
                    f"Found non-ES5 {label} in {name}",
                )

    def test_ws_close_and_error_immediately_update_header_ribbon_and_op_rig(self):
        context, page, page_errors, _ = self._new_page()
        try:
            snap = _make_stage2()
            res = page.evaluate(
                """
                (snap) => {
                    var s0 = window.__MOCK_SOCKETS[window.__MOCK_SOCKETS.length - 1];
                    var stateBeforeOpen = TRANSPORT;
                    s0.__open();
                    s0.__message(snap);

                    var liveHeader = document.getElementById("sub").textContent;
                    var liveLight = document.getElementById("light").className;
                    var liveOp = document.getElementById("opState").textContent;
                    var linkSlotLive = document.querySelectorAll("#ribbon .rb-item")[5];
                    var liveLinkText = linkSlotLive.querySelector(".rb-v").textContent;
                    var liveLinkCls = linkSlotLive.className;

                    // Close socket -> MUST immediately transition without waiting for another message
                    s0.__close();

                    var closedHeader = document.getElementById("sub").textContent;
                    var closedLight = document.getElementById("light").className;
                    var closedOp = document.getElementById("opState").textContent;
                    var linkSlotClosed = document.querySelectorAll("#ribbon .rb-item")[5];
                    var closedLinkText = linkSlotClosed.querySelector(".rb-v").textContent;
                    var closedLinkCls = linkSlotClosed.className;
                    var closedTransport = TRANSPORT;

                    return {
                        stateBeforeOpen,
                        liveHeader,
                        liveLight,
                        liveOp,
                        liveLinkText,
                        liveLinkCls,
                        closedHeader,
                        closedLight,
                        closedOp,
                        closedLinkText,
                        closedLinkCls,
                        closedTransport,
                    };
                }
                """,
                snap,
            )
            self.assertEqual(res["stateBeforeOpen"], "WS_CONNECTING")
            self.assertIn("CONTACTS LIVE", res["liveHeader"])
            self.assertEqual(res["liveLight"], "")
            self.assertIn("TRACKING", res["liveOp"])
            self.assertEqual(res["liveLinkText"], "WS LIVE")
            self.assertIn("st-live", res["liveLinkCls"])

            self.assertIn("LINK DOWN", res["closedHeader"])
            self.assertEqual(res["closedLight"], "alert")
            self.assertEqual(res["closedOp"], "LINK DOWN")
            self.assertEqual(res["closedLinkText"], "WS DOWN")
            self.assertIn("st-sb", res["closedLinkCls"])
            self.assertNotIn("st-live", res["closedLinkCls"])
            self.assertEqual(res["closedTransport"], "DISCONNECTED")

            # Also verify ws.onerror immediately marks disconnected and renders LINK DOWN
            err_res = page.evaluate(
                """
                (snap) => {
                    connect();
                    var s1 = window.__MOCK_SOCKETS[window.__MOCK_SOCKETS.length - 1];
                    s1.__open();
                    s1.__message(snap);
                    s1.__error();
                    return {
                        transport: TRANSPORT,
                        lastMsg: lastMsg,
                        header: document.getElementById("sub").textContent,
                        linkText: document.querySelectorAll("#ribbon .rb-item")[5].querySelector(".rb-v").textContent,
                        opState: document.getElementById("opState").textContent,
                    };
                }
                """,
                snap,
            )
            self.assertEqual(err_res["transport"], "DISCONNECTED")
            self.assertEqual(err_res["lastMsg"], 0)
            self.assertIn("LINK DOWN", err_res["header"])
            self.assertEqual(err_res["linkText"], "WS DOWN")
            self.assertEqual(err_res["opState"], "LINK DOWN")
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_wcl_resets_on_open_and_http_poll_labels_http_poll(self):
        context, page, page_errors, _ = self._new_page()
        try:
            snap = _make_stage2()
            res = page.evaluate(
                """
                (snap) => {
                    window.pollOn = 0;
                    window.WCL = 0;
                    // Drop 1 after open
                    var s0 = window.__MOCK_SOCKETS[window.__MOCK_SOCKETS.length - 1];
                    s0.__open();
                    s0.__message(snap);
                    s0.__close();
                    var wclAfterDrop1 = window.WCL;
                    var pollAfterDrop1 = !!window.pollOn;

                    // Reconnect opens -> must reset WCL to 0
                    connect();
                    var s1 = window.__MOCK_SOCKETS[window.__MOCK_SOCKETS.length - 1];
                    s1.__open();
                    var wclAfterReopen = window.WCL;

                    // Second non-consecutive drop -> WCL becomes 1, NOT 2, so still no HTTP poll lock-in
                    s1.__close();
                    var wclAfterDrop2 = window.WCL;
                    var pollAfterDrop2 = !!window.pollOn;

                    // Now consecutive drop (without open) -> triggers HTTP poll fallback
                    connect();
                    var s2 = window.__MOCK_SOCKETS[window.__MOCK_SOCKETS.length - 1];
                    s2.__close();
                    var pollAfterConsec = !!window.pollOn;

                    return {
                        wclAfterDrop1,
                        pollAfterDrop1,
                        wclAfterReopen,
                        wclAfterDrop2,
                        pollAfterDrop2,
                        pollAfterConsec,
                    };
                }
                """,
                snap,
            )
            self.assertEqual(res["wclAfterDrop1"], 1)
            self.assertFalse(res["pollAfterDrop1"])
            self.assertEqual(res["wclAfterReopen"], 0)
            self.assertEqual(res["wclAfterDrop2"], 1)
            self.assertFalse(res["pollAfterDrop2"])
            self.assertTrue(res["pollAfterConsec"])

            # Wait for HTTP poll fetch to complete and verify ribbon shows HTTP POLL (live)
            page.wait_for_function("() => TRANSPORT === 'HTTP_POLL'")
            poll_ui = page.evaluate(
                """
                () => {
                    var linkSlot = document.querySelectorAll("#ribbon .rb-item")[5];
                    return {
                        transport: TRANSPORT,
                        linkText: linkSlot.querySelector(".rb-v").textContent,
                        linkCls: linkSlot.className,
                        header: document.getElementById("sub").textContent,
                    };
                }
                """
            )
            self.assertEqual(poll_ui["transport"], "HTTP_POLL")
            self.assertEqual(poll_ui["linkText"], "HTTP POLL")
            self.assertIn("st-live", poll_ui["linkCls"])
            self.assertIn("CONTACTS LIVE", poll_ui["header"])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_empty_or_invalid_ws_messages_do_not_wipe_state_or_localstorage(self):
        context, page, page_errors, _ = self._new_page()
        try:
            snap = _make_stage2()
            res = page.evaluate(
                """
                (snap) => {
                    localStorage.clear();
                    var s0 = window.__MOCK_SOCKETS[window.__MOCK_SOCKETS.length - 1];
                    s0.__open();
                    s0.__message(snap);
                    saveCache(true);

                    var beforeBytes = M.state.lte_diag_bytes;
                    var beforeCache = JSON.parse(localStorage.getItem("deck_swr_v1"));

                    // Send empty JSON object, array, null, and malformed JSON
                    s0.__message("{}");
                    s0.__message("[]");
                    s0.__message("null");
                    s0.__message("{not-valid-json");

                    var afterBytes = M && M.state ? M.state.lte_diag_bytes : null;
                    var afterWifiLen = M && M.wifi ? M.wifi.length : -1;
                    var afterCache = JSON.parse(localStorage.getItem("deck_swr_v1"));

                    return {
                        beforeBytes,
                        afterBytes,
                        afterWifiLen,
                        cacheBytes: afterCache && afterCache.M && afterCache.M.state ? afterCache.M.state.lte_diag_bytes : null,
                        beforeCacheBytes: beforeCache && beforeCache.M && beforeCache.M.state ? beforeCache.M.state.lte_diag_bytes : null,
                    };
                }
                """,
                snap,
            )
            self.assertEqual(res["beforeBytes"], 512000)
            self.assertEqual(res["afterBytes"], 512000)
            self.assertEqual(res["afterWifiLen"], 2)
            self.assertEqual(res["cacheBytes"], res["beforeCacheBytes"])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_staleness_timer_detects_silent_ws_stall_and_stale_collector_ts(self):
        context, page, page_errors, _ = self._new_page()
        try:
            fresh_snap = _make_stage2(ts_offset_sec=0)
            stale_collector_snap = _make_stage2(ts_offset_sec=180)
            res = page.evaluate(
                """
                ([freshSnap, staleCollectorSnap]) => {
                    var s0 = window.__MOCK_SOCKETS[window.__MOCK_SOCKETS.length - 1];
                    s0.__open();
                    s0.__message(freshSnap);

                    // 1. Simulate silent WS stall (lastMsg > 20s ago, no onclose fired)
                    lastMsg = Date.now() - 25000;
                    checkStaleness();
                    var stalledHeader = document.getElementById("sub").textContent;
                    var stalledLight = document.getElementById("light").className;
                    var stalledLink = document.querySelectorAll("#ribbon .rb-item")[5];
                    var stalledLinkText = stalledLink.querySelector(".rb-v").textContent;
                    var stalledLinkCls = stalledLink.className;
                    var stalledOp = document.getElementById("opState").textContent;

                    // 2. Simulate active WS with expired collector state.ts (> 60s old)
                    s0.__message(staleCollectorSnap);
                    checkStaleness();
                    var colHeader = document.getElementById("sub").textContent;
                    var colLight = document.getElementById("light").className;
                    var colLink = document.querySelectorAll("#ribbon .rb-item")[5];
                    var colLinkText = colLink.querySelector(".rb-v").textContent;
                    var colLinkCls = colLink.className;
                    var colOp = document.getElementById("opState").textContent;
                    var contactsPreserved = M && M.wifi ? M.wifi.length : 0;

                    return {
                        stalledHeader,
                        stalledLight,
                        stalledLinkText,
                        stalledLinkCls,
                        stalledOp,
                        colHeader,
                        colLight,
                        colLinkText,
                        colLinkCls,
                        colOp,
                        contactsPreserved,
                    };
                }
                """,
                [fresh_snap, stale_collector_snap],
            )
            self.assertIn("LINK DOWN", res["stalledHeader"])
            self.assertEqual(res["stalledLight"], "alert")
            self.assertEqual(res["stalledLinkText"], "WS DOWN")
            self.assertIn("st-sb", res["stalledLinkCls"])
            self.assertNotIn("st-live", res["stalledLinkCls"])
            self.assertEqual(res["stalledOp"], "LINK DOWN")

            self.assertIn("FEED STALE", res["colHeader"])
            self.assertEqual(res["colLight"], "alert")
            self.assertEqual(res["colLinkText"], "STALE")
            self.assertIn("st-sb", res["colLinkCls"])
            self.assertNotIn("st-live", res["colLinkCls"])
            self.assertEqual(res["colOp"], "LINK DOWN")
            self.assertEqual(res["contactsPreserved"], 2)
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_strict_sensor_allowlist_in_ribbon_and_tiles_and_cached_op_rig(self):
        context, page, page_errors, _ = self._new_page()
        try:
            snap = _make_stage2(
                lte="UNAVAILABLE",
                wifi="",
                rtl_sdr="PRESENT_NO_KERNEL_DRIVER",
            )
            res = page.evaluate(
                """
                (snap) => {
                    var allowlist = ["LIVE", "DIAG_LIVE_VIA_USB", "DIAG_SIB_LIVE", "MOUNTED", "WS LIVE", "HTTP POLL"];
                    var nonLive = ["", null, undefined, "UNAVAILABLE", "PRESENT_NO_KERNEL_DRIVER", "STANDBY", "STANDBY_NOT_PRESENT", "WS DOWN", "CACHED", "STALE"];

                    var allowResults = allowlist.map(function(s) {
                        var tile = stTile("TEST", s, null, "");
                        return {state: s, fn: isSensorLive(s), tileLive: tile.indexOf("st-live") >= 0};
                    });
                    var nonLiveResults = nonLive.map(function(s) {
                        var tile = stTile("TEST", s, null, "");
                        return {state: String(s), fn: isSensorLive(s), tileStandby: tile.indexOf("st-standby") >= 0 && tile.indexOf("st-live") < 0};
                    });

                    // Verify ribbon classification with UNAVAILABLE, empty string, PRESENT_NO_KERNEL_DRIVER
                    var s0 = window.__MOCK_SOCKETS[window.__MOCK_SOCKETS.length - 1];
                    s0.__open();
                    s0.__message(snap);
                    var rbItems = Array.prototype.slice.call(document.querySelectorAll("#ribbon .rb-item")).map(function(el) {
                        return {k: el.querySelector(".rb-k").textContent, v: el.querySelector(".rb-v").textContent, cls: el.className};
                    });

                    // Verify cached mode in drawOpRig / updateOpState
                    IS_CACHED = true;
                    CACHE_TS = Date.now() - 5000;
                    render();
                    var cachedOp = document.getElementById("opState").textContent;
                    var cachedHeader = document.getElementById("sub").textContent;
                    var cachedLink = document.querySelectorAll("#ribbon .rb-item")[5];
                    var cachedLinkText = cachedLink.querySelector(".rb-v").textContent;
                    var cachedLinkCls = cachedLink.className;

                    return {
                        allowResults,
                        nonLiveResults,
                        rbItems,
                        cachedOp,
                        cachedHeader,
                        cachedLinkText,
                        cachedLinkCls,
                    };
                }
                """,
                snap,
            )
            for item in res["allowResults"]:
                self.assertTrue(item["fn"], f"Expected {item['state']} to be live")
                self.assertTrue(item["tileLive"], f"Expected stTile({item['state']}) to have st-live")

            for item in res["nonLiveResults"]:
                self.assertFalse(item["fn"], f"Expected {item['state']} to be non-live")
                self.assertTrue(item["tileStandby"], f"Expected stTile({item['state']}) to have st-standby")

            rb_by_key = {it["k"]: it for it in res["rbItems"]}
            self.assertIn("st-sb", rb_by_key["LTE"]["cls"])
            self.assertIn("st-sb", rb_by_key["WI-FI"]["cls"])
            self.assertIn("st-sb", rb_by_key["SDR"]["cls"])
            self.assertIn("st-live", rb_by_key["LINK"]["cls"])

            self.assertEqual(res["cachedOp"], "CACHED")
            self.assertIn("CACHED", res["cachedHeader"])
            self.assertEqual(res["cachedLinkText"], "CACHED")
            self.assertIn("st-sb", res["cachedLinkCls"])
            self.assertNotIn("st-live", res["cachedLinkCls"])
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
