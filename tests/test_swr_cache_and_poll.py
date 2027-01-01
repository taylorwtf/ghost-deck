"""Playwright and static regression tests for SWR cache throttling and poll Wi-Fi guard."""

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


def _sample_wifi():
    now = time.time()
    return [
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
    ]


def _sample_stage2(include_wifi=True, diag_bytes=512000):
    now = time.time()
    wifi = _sample_wifi()
    payload = {
        "state": {
            "lte": "DIAG_LIVE_VIA_USB",
            "wifi": "SCANNING",
            "ble": "STANDBY",
            "gnss": "STANDBY",
            "rtl_sdr": "STANDBY",
            "lte_diag_bytes": diag_bytes,
            "wifi_networks": len(wifi),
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
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
        },
        "watchdog": {"alerts": [], "rules_active": ["NEW_BSSID"]},
        "phy": {"last_rssi": -72, "vals": [-74, -73, -72, -71]},
        "ring": [{"name": "ring_0.dlf", "size": 1048576}],
        "ha_ts": now - 10,
        "cells_n": 1,
        "gnss_n": 0,
    }
    if include_wifi:
        payload["wifi"] = wifi
    return payload


def _sample_insights():
    return {
        "contacts": {
            "w:aa:bb:cc:dd:ee:01": {
                "slope": 1.4,
                "dwell_h": 1.2,
                "close": -54,
                "close_ago": 2,
                "last_ago": 2,
                "label": "CORP_AP_01",
            }
        },
        "arrivals": ["w:aa:bb:cc:dd:ee:01"],
        "approaching": ["w:aa:bb:cc:dd:ee:01"],
        "receding": [],
    }


class TestSwrCacheAndPoll(unittest.TestCase):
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

    def _new_page(self, stage2_fn=None, wifi_fn=None, insights_fn=None):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        # Stub WebSocket before page scripts run so live WS doesn't interfere with tests
        page.add_init_script(
            """
            window.WebSocket = function() {
                this.readyState = 1;
                this.close = function() {};
                this.send = function() {};
            };
            """
        )

        def handle_api(route):
            url = route.request.url
            if "/api/stage2" in url:
                body = stage2_fn() if stage2_fn else _sample_stage2(include_wifi=True)
            elif "/api/wifi" in url:
                body = wifi_fn() if wifi_fn else _sample_wifi()
            elif "/api/insights" in url:
                body = insights_fn() if insights_fn else _sample_insights()
            elif "/api/meta" in url:
                body = {
                    "watch": ["w:aa:bb:cc:dd:ee:01"],
                    "occ": {"2.4G": 5, "SUB5": 1, "5G": 3},
                    "presence_1h": 4,
                }
            elif "/api/hists" in url or "/api/hist" in url:
                body = {}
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

    def test_strict_es5_syntax_in_cache_and_poll_helpers(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        # Extract the modified functions/listeners
        m_cache = re.search(
            r"function _writeCache\(.*?function loadCache\(\)\{.*?\}\n",
            html,
            re.DOTALL,
        )
        m_poll = re.search(r"function poll\(\)\{.*?\}\n", html, re.DOTALL)
        m_ins = re.search(r"function fetchINS\(\)\{.*?\}\n", html, re.DOTALL)
        m_vis = re.search(
            r'document\.addEventListener\("visibilitychange".*?\nwindow\.addEventListener\("pagehide".*?\n',
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(
            m_cache, "Could not locate _writeCache/saveCache/loadCache"
        )
        self.assertIsNotNone(m_poll, "Could not locate poll()")
        self.assertIsNotNone(m_ins, "Could not locate fetchINS()")
        self.assertIsNotNone(
            m_vis, "Could not locate visibilitychange/pagehide listeners"
        )

        snippets = {
            "cache": m_cache.group(0),
            "poll": m_poll.group(0),
            "fetchINS": m_ins.group(0),
            "lifecycle": m_vis.group(0),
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
            (r"\bclass\b", "class"),
        ]
        for name, code in snippets.items():
            for pat, label in es6_patterns:
                self.assertIsNone(
                    re.search(pat, code),
                    f"Found non-ES5 {label} in {name}: {code}",
                )

        self.assertIn("60000", snippets["cache"])
        self.assertIn("requestIdleCallback", snippets["cache"])
        self.assertIn("setTimeout(run,0)", snippets["cache"])
        self.assertIn("deck_swr_ins_v1", snippets["cache"])
        self.assertNotIn("INS:", snippets["cache"].split("function loadCache")[0])
        self.assertIn("deck_swr_ins_v1", snippets["fetchINS"])
        self.assertIn("if(!d.wifi)", snippets["poll"])
        self.assertIn("IS_CACHED=false", snippets["poll"])
        self.assertIn("saveCache()", snippets["poll"])
        self.assertIn("saveCache(true)", snippets["lifecycle"])

    def test_save_cache_60s_throttle_idle_and_settimeout_fallback(self):
        context, page, page_errors = self._new_page()
        try:
            res = page.evaluate(
                """
                () => {
                    localStorage.clear();
                    var fakeNow = 1700000000000;
                    var origNow = Date.now;
                    Date.now = function() { return fakeNow; };

                    var idleQueue = [];
                    var origRIC = window.requestIdleCallback;
                    window.requestIdleCallback = function(cb, opts) {
                        idleQueue.push({cb: cb, opts: opts});
                        return idleQueue.length;
                    };

                    IS_CACHED = false;
                    _lastSave = 0;
                    _savePend = false;
                    M = {state: {lte_diag_bytes: 1000}, wifi: []};
                    INS = {contacts: {k1: {label: "AP1"}}, arrivals: [], approaching: [], receding: []};

                    // First non-forced saveCache should defer via requestIdleCallback
                    saveCache();
                    var afterFirstCallSync = localStorage.getItem("deck_swr_v1");
                    var queueLenAfterFirst = idleQueue.length;

                    // Second call while pending should not queue another callback
                    saveCache();
                    var queueLenAfterDup = idleQueue.length;

                    // Execute queued idle callback
                    idleQueue.shift().cb();
                    var afterIdleWrite = JSON.parse(localStorage.getItem("deck_swr_v1") || "null");

                    // Advance 59s (within 60s throttle) -> should be throttled
                    fakeNow += 59000;
                    M.state.lte_diag_bytes = 2000;
                    saveCache();
                    var queueLenAt59s = idleQueue.length;

                    // Advance another 2s (61s total) -> should schedule again
                    fakeNow += 2000;
                    saveCache();
                    var queueLenAt61s = idleQueue.length;
                    idleQueue.shift().cb();
                    var after61sWrite = JSON.parse(localStorage.getItem("deck_swr_v1") || "null");

                    Date.now = origNow;
                    window.requestIdleCallback = origRIC;
                    return {
                        afterFirstCallSync: afterFirstCallSync,
                        queueLenAfterFirst: queueLenAfterFirst,
                        queueLenAfterDup: queueLenAfterDup,
                        afterIdleWrite: afterIdleWrite,
                        queueLenAt59s: queueLenAt59s,
                        queueLenAt61s: queueLenAt61s,
                        after61sWrite: after61sWrite,
                    };
                }
                """
            )
            self.assertIsNone(res["afterFirstCallSync"])
            self.assertEqual(res["queueLenAfterFirst"], 1)
            self.assertEqual(res["queueLenAfterDup"], 1)
            self.assertIsNotNone(res["afterIdleWrite"])
            self.assertEqual(
                res["afterIdleWrite"]["M"]["state"]["lte_diag_bytes"], 1000
            )
            self.assertNotIn("INS", res["afterIdleWrite"])
            self.assertEqual(res["queueLenAt59s"], 0)
            self.assertEqual(res["queueLenAt61s"], 1)
            self.assertEqual(res["after61sWrite"]["M"]["state"]["lte_diag_bytes"], 2000)

            # Verify setTimeout(..., 0) fallback when requestIdleCallback is absent
            sync_val = page.evaluate(
                """
                () => {
                    localStorage.removeItem("deck_swr_v1");
                    window.requestIdleCallback = undefined;
                    IS_CACHED = false;
                    _lastSave = 0;
                    _savePend = false;
                    M = {state: {lte_diag_bytes: 3333}, wifi: []};
                    saveCache();
                    return localStorage.getItem("deck_swr_v1");
                }
                """
            )
            self.assertIsNone(sync_val)
            page.wait_for_timeout(50)
            deferred_val = page.evaluate(
                '() => JSON.parse(localStorage.getItem("deck_swr_v1") || "null")'
            )
            self.assertIsNotNone(deferred_val)
            self.assertEqual(deferred_val["M"]["state"]["lte_diag_bytes"], 3333)
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_visibilitychange_and_pagehide_flush_synchronously(self):
        context, page, page_errors = self._new_page()
        try:
            res = page.evaluate(
                """
                () => {
                    localStorage.clear();
                    IS_CACHED = false;
                    _lastSave = Date.now(); // inside 60s throttle window
                    _savePend = false;
                    M = {state: {lte_diag_bytes: 111111}, wifi: []};

                    // Simulate document.hidden becoming true + visibilitychange
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return true; }
                    });
                    document.dispatchEvent(new Event("visibilitychange"));
                    var afterHide = JSON.parse(localStorage.getItem("deck_swr_v1") || "null");

                    // Restore document.hidden to false before testing non-forced saveCache() + pagehide
                    Object.defineProperty(document, "hidden", {
                        configurable: true,
                        get: function() { return false; }
                    });

                    // Now test pagehide flushing synchronously and cancelling pending idle write
                    var idleQueue = [];
                    var setCalls = 0;
                    var origSet = Storage.prototype.setItem;
                    Storage.prototype.setItem = function(k, v) {
                        if (k === "deck_swr_v1") setCalls++;
                        return origSet.call(this, k, v);
                    };
                    var origRIC = window.requestIdleCallback;
                    window.requestIdleCallback = function(cb) { idleQueue.push(cb); };

                    _lastSave = 0;
                    M.state.lte_diag_bytes = 222222;
                    saveCache(); // queues idle callback
                    var queuedCount = idleQueue.length;
                    window.dispatchEvent(new Event("pagehide"));
                    var afterPagehide = JSON.parse(localStorage.getItem("deck_swr_v1") || "null");
                    var setCallsAfterPagehide = setCalls;

                    // Running the stale idle callback must be a no-op
                    while (idleQueue.length) idleQueue.shift()();
                    var setCallsAfterStaleIdle = setCalls;

                    Storage.prototype.setItem = origSet;
                    window.requestIdleCallback = origRIC;
                    return {
                        afterHide: afterHide,
                        queuedCount: queuedCount,
                        afterPagehide: afterPagehide,
                        setCallsAfterPagehide: setCallsAfterPagehide,
                        setCallsAfterStaleIdle: setCallsAfterStaleIdle,
                    };
                }
                """
            )
            self.assertEqual(res["afterHide"]["M"]["state"]["lte_diag_bytes"], 111111)
            self.assertEqual(res["queuedCount"], 1)
            self.assertEqual(
                res["afterPagehide"]["M"]["state"]["lte_diag_bytes"], 222222
            )
            self.assertEqual(res["setCallsAfterPagehide"], 1)
            self.assertEqual(res["setCallsAfterStaleIdle"], 1)
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_ins_separate_key_and_legacy_fallback(self):
        context, page, page_errors = self._new_page()
        try:
            page.evaluate(
                """
                () => {
                    localStorage.clear();
                    IS_CACHED = false;
                    M = {state: {lte_diag_bytes: 4242}, wifi: []};
                    INS = null;
                    fetchINS();
                }
                """
            )
            page.wait_for_function(
                '() => localStorage.getItem("deck_swr_ins_v1") !== null'
            )

            res = page.evaluate(
                """
                () => {
                    saveCache(true);
                    var swr = JSON.parse(localStorage.getItem("deck_swr_v1") || "null");
                    var insRaw = JSON.parse(localStorage.getItem("deck_swr_ins_v1") || "null");

                    // Clear memory and test cold-start restore from separate keys
                    M = null; INS = null; IS_CACHED = false;
                    var loadedNew = loadCache();
                    var restoredNewIns = INS;

                    // Test legacy fallback when deck_swr_ins_v1 is absent
                    localStorage.removeItem("deck_swr_ins_v1");
                    var legacyPayload = {
                        ts: Date.now(),
                        M: {state: {lte_diag_bytes: 9999}, wifi: []},
                        OCC: {},
                        PRES: 2,
                        WATCH: {},
                        INS: {contacts: {legacy_k: {label: "LEGACY_AP"}}, arrivals: [], approaching: [], receding: []}
                    };
                    localStorage.setItem("deck_swr_v1", JSON.stringify(legacyPayload));
                    M = null; INS = null; IS_CACHED = false;
                    var loadedLegacy = loadCache();
                    var restoredLegacyIns = INS;

                    // Test corrupt deck_swr_ins_v1 falls back cleanly without breaking loadCache
                    localStorage.setItem("deck_swr_ins_v1", "{not valid json");
                    M = null; INS = null; IS_CACHED = false;
                    var loadedCorrupt = loadCache();
                    var restoredCorruptIns = INS;

                    return {
                        swrHasIns: Object.prototype.hasOwnProperty.call(swr, "INS"),
                        insRaw: insRaw,
                        loadedNew: loadedNew,
                        restoredNewIns: restoredNewIns,
                        loadedLegacy: loadedLegacy,
                        restoredLegacyIns: restoredLegacyIns,
                        loadedCorrupt: loadedCorrupt,
                        restoredCorruptIns: restoredCorruptIns,
                    };
                }
                """
            )
            self.assertFalse(res["swrHasIns"])
            self.assertIn("w:aa:bb:cc:dd:ee:01", res["insRaw"]["contacts"])
            self.assertTrue(res["loadedNew"])
            self.assertIn("w:aa:bb:cc:dd:ee:01", res["restoredNewIns"]["contacts"])
            self.assertTrue(res["loadedLegacy"])
            self.assertIn("legacy_k", res["restoredLegacyIns"]["contacts"])
            self.assertTrue(res["loadedCorrupt"])
            self.assertIn("legacy_k", res["restoredCorruptIns"]["contacts"])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_poll_guards_wifi_refetch_and_renders_once(self):
        wifi_hits = []
        include_wifi = {"flag": True}

        def stage2_fn():
            return _sample_stage2(include_wifi=include_wifi["flag"])

        def wifi_fn():
            wifi_hits.append(time.time())
            return _sample_wifi()

        context, page, page_errors = self._new_page(
            stage2_fn=stage2_fn, wifi_fn=wifi_fn
        )
        try:
            # Case 1: /api/stage2 includes wifi -> 0 /api/wifi requests, 1 render(), IS_CACHED=false, saveCache called
            page.evaluate(
                """
                () => {
                    window._renderCount = 0;
                    window._saveCacheCount = 0;
                    var origRender = render;
                    render = function() { window._renderCount++; return origRender.apply(this, arguments); };
                    var origSave = saveCache;
                    saveCache = function() { window._saveCacheCount++; return origSave.apply(this, arguments); };
                    IS_CACHED = true;
                    poll();
                }
                """
            )
            page.wait_for_function("() => window._renderCount >= 1")
            page.wait_for_timeout(150)

            res1 = page.evaluate(
                """
                () => ({
                    renderCount: window._renderCount,
                    saveCacheCount: window._saveCacheCount,
                    isCached: IS_CACHED,
                    wifiLen: (M && M.wifi) ? M.wifi.length : -1,
                })
                """
            )
            self.assertEqual(len(wifi_hits), 0)
            self.assertEqual(res1["renderCount"], 1)
            self.assertGreaterEqual(res1["saveCacheCount"], 1)
            self.assertFalse(res1["isCached"])
            self.assertEqual(res1["wifiLen"], 2)

            # Case 2: /api/stage2 omits wifi -> falls back to /api/wifi once and populates M.wifi
            include_wifi["flag"] = False
            page.evaluate(
                """
                () => {
                    window._renderCount = 0;
                    window._saveCacheCount = 0;
                    poll();
                }
                """
            )
            page.wait_for_function("() => window._renderCount >= 2")
            res2 = page.evaluate(
                """
                () => ({
                    renderCount: window._renderCount,
                    saveCacheCount: window._saveCacheCount,
                    wifiLen: (M && M.wifi) ? M.wifi.length : -1,
                })
                """
            )
            self.assertEqual(len(wifi_hits), 1)
            self.assertEqual(res2["renderCount"], 2)
            self.assertGreaterEqual(res2["saveCacheCount"], 2)
            self.assertEqual(res2["wifiLen"], 2)
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_localstorage_quota_errors_fail_silently(self):
        context, page, page_errors = self._new_page()
        try:
            ok = page.evaluate(
                """
                () => {
                    var origSet = Storage.prototype.setItem;
                    Storage.prototype.setItem = function() { throw new Error("QuotaExceededError"); };
                    IS_CACHED = false;
                    M = {state: {lte_diag_bytes: 7777}, wifi: []};
                    saveCache(true);
                    render();
                    fetchINS();
                    Storage.prototype.setItem = origSet;
                    return true;
                }
                """
            )
            page.wait_for_timeout(100)
            self.assertTrue(ok)
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_boot_splash_gating_on_cached_startup_and_live_reconciliation(self):
        now = time.time()
        cached_payload = {
            "ts": int(now * 1000) - 120000,
            "M": {
                "state": {
                    "wifi": "LIVE",
                    "lte": "DIAG_LIVE_VIA_USB",
                    "ble": "LIVE",
                    "gnss": "LIVE",
                    "rtl_sdr": "LIVE",
                    "sdcard": "LIVE",
                    "wifi_networks": 6,
                    "lte_diag_bytes": 512000,
                    "lte_cells": [],
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 120)),
                },
                "wifi": _sample_wifi(),
                "ring": [{"name": "ring_0.dlf", "size": 1048576}],
                "watchdog": {"alerts": []},
                "phy": {"last_rssi": -70, "vals": [-70]},
            },
            "OCC": {},
            "PRES": 0,
            "WATCH": {},
        }
        live_degraded = {
            "state": {
                "wifi": "STANDBY",
                "lte": "DIAG_LIVE_VIA_USB",
                "ble": "STANDBY",
                "gnss": "STANDBY",
                "rtl_sdr": "STANDBY",
                "sdcard": "STANDBY",
                "wifi_networks": 0,
                "lte_diag_bytes": 1024,
                "lte_cells": [],
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            },
            "wifi": [],
            "ring": [],
            "watchdog": {"alerts": []},
            "phy": {"last_rssi": -88, "vals": [-88]},
        }

        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        stage2_hits = []
        page.add_init_script(
            f"""
            localStorage.setItem("deck_swr_v1", {json.dumps(json.dumps(cached_payload))});
            window.__mockWs = null;
            window.WebSocket = function() {{
                this.readyState = 1;
                this.close = function() {{}};
                this.send = function() {{}};
                window.__mockWs = this;
            }};
            """
        )

        def handle_api(route):
            url = route.request.url
            if "/api/stage2" in url:
                stage2_hits.append(time.time())
                route.abort("failed")
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({}),
            )

        page.route("**/api/**", handle_api)
        try:
            page.goto(
                f"http://127.0.0.1:{self.port}/index.html",
                wait_until="domcontentloaded",
            )
            # Wait past 250ms /api/stage2 fallback + 315ms bay cascade window
            page.wait_for_timeout(700)

            offline_state = page.evaluate(
                """
                () => {
                    var bays = Array.prototype.slice.call(document.querySelectorAll("#bootMods .bb-bay"));
                    return {
                        isCached: IS_CACHED,
                        subText: (document.getElementById("sub") || {}).textContent || "",
                        bootMsg: (document.getElementById("bootMsg") || {}).textContent || "",
                        bayCount: bays.length,
                        okCount: bays.filter(function(b) { return b.classList.contains("ok"); }).length,
                        sbCount: bays.filter(function(b) { return b.classList.contains("sb"); }).length,
                        stTexts: bays.map(function(b) {
                            var el = b.querySelector(".bb-st");
                            return el ? el.textContent.trim() : "";
                        }),
                    };
                }
                """
            )
            self.assertGreaterEqual(
                len(stage2_hits),
                1,
                "Expected 250ms /api/stage2 fallback to fire during cached startup",
            )
            self.assertTrue(offline_state["isCached"])
            self.assertIn("CACHED", offline_state["subText"])
            self.assertEqual(offline_state["bayCount"], 6)
            self.assertEqual(offline_state["okCount"], 0)
            self.assertEqual(offline_state["sbCount"], 0)
            self.assertEqual(offline_state["stTexts"], ["PROBING"] * 6)
            self.assertNotIn("SUBSYSTEMS LIVE", offline_state["bootMsg"])

            # Direct window.bootFeed(M) while IS_CACHED is still true must be ignored
            page.evaluate("() => { if (window.bootFeed) window.bootFeed(M); }")
            page.wait_for_timeout(450)
            after_cached_feed = page.evaluate(
                """
                () => {
                    var bays = Array.prototype.slice.call(document.querySelectorAll("#bootMods .bb-bay"));
                    return {
                        okCount: bays.filter(function(b) { return b.classList.contains("ok"); }).length,
                        stTexts: bays.map(function(b) {
                            var el = b.querySelector(".bb-st");
                            return el ? el.textContent.trim() : "";
                        }),
                    };
                }
                """
            )
            self.assertEqual(after_cached_feed["okCount"], 0)
            self.assertEqual(after_cached_feed["stTexts"], ["PROBING"] * 6)

            # Deliver live degraded telemetry via WebSocket (clears IS_CACHED and calls render())
            page.evaluate(
                """(payload) => {
                    window.__mockWs.onmessage({ data: JSON.stringify(payload) });
                }""",
                live_degraded,
            )
            page.wait_for_function(
                '() => ((document.getElementById("bootMsg") || {}).textContent || "").indexOf("1/6 SUBSYSTEMS LIVE") >= 0',
                timeout=3000,
            )
            live_state = page.evaluate(
                """
                () => {
                    var bays = Array.prototype.slice.call(document.querySelectorAll("#bootMods .bb-bay"));
                    return {
                        isCached: IS_CACHED,
                        bootMsg: (document.getElementById("bootMsg") || {}).textContent || "",
                        okCount: bays.filter(function(b) { return b.classList.contains("ok"); }).length,
                        sbCount: bays.filter(function(b) { return b.classList.contains("sb"); }).length,
                    };
                }
                """
            )
            self.assertFalse(live_state["isCached"])
            self.assertEqual(live_state["okCount"], 1)
            self.assertEqual(live_state["sbCount"], 5)
            self.assertIn("1/6 SUBSYSTEMS LIVE", live_state["bootMsg"])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_boot_splash_stage2_fallback_hydrates_cached_startup(self):
        now = time.time()
        cached_payload = {
            "ts": int(now * 1000) - 120000,
            "M": {
                "state": {
                    "wifi": "LIVE",
                    "lte": "LIVE",
                    "ble": "LIVE",
                    "gnss": "LIVE",
                    "rtl_sdr": "LIVE",
                    "sdcard": "LIVE",
                    "wifi_networks": 9,
                    "lte_cells": [],
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 120)),
                },
                "wifi": _sample_wifi(),
                "ring": [{"name": "ring_0.dlf", "size": 1048576}],
                "watchdog": {"alerts": []},
            },
            "OCC": {},
            "PRES": 0,
            "WATCH": {},
        }
        live_stage2 = {
            "state": {
                "wifi": "LIVE",
                "lte": "DIAG_LIVE_VIA_USB",
                "ble": "STANDBY",
                "gnss": "STANDBY",
                "rtl_sdr": "STANDBY",
                "sdcard": "STANDBY",
                "wifi_networks": 1,
                "lte_cells": [],
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
            },
            "wifi": _sample_wifi()[:1],
            "ring": [],
            "watchdog": {"alerts": []},
        }

        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        stage2_hits = []
        page.add_init_script(
            f"""
            localStorage.setItem("deck_swr_v1", {json.dumps(json.dumps(cached_payload))});
            window.WebSocket = function() {{
                this.readyState = 1;
                this.close = function() {{}};
                this.send = function() {{}};
            }};
            """
        )

        def handle_api(route):
            url = route.request.url
            if "/api/stage2" in url:
                stage2_hits.append(time.time())
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(live_stage2),
                )
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({}),
            )

        page.route("**/api/**", handle_api)
        try:
            page.goto(
                f"http://127.0.0.1:{self.port}/index.html",
                wait_until="domcontentloaded",
            )
            page.wait_for_function(
                '() => ((document.getElementById("bootMsg") || {}).textContent || "").indexOf("2/6 SUBSYSTEMS LIVE") >= 0',
                timeout=3000,
            )
            res = page.evaluate(
                """
                () => {
                    var bays = Array.prototype.slice.call(document.querySelectorAll("#bootMods .bb-bay"));
                    return {
                        isCached: IS_CACHED,
                        bootMsg: (document.getElementById("bootMsg") || {}).textContent || "",
                        okCount: bays.filter(function(b) { return b.classList.contains("ok"); }).length,
                        sbCount: bays.filter(function(b) { return b.classList.contains("sb"); }).length,
                    };
                }
                """
            )
            self.assertGreaterEqual(len(stage2_hits), 1)
            self.assertTrue(res["isCached"])
            self.assertEqual(res["okCount"], 2)
            self.assertEqual(res["sbCount"], 4)
            self.assertIn("2/6 SUBSYSTEMS LIVE", res["bootMsg"])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_graph_fetchins_scheduling_and_es5_syntax(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        m_ref = re.search(
            r"function refreshStaleEndpoints\(v\)\{[\s\S]*?\n\}",
            html,
        )
        m_ins = re.search(r"function fetchINS\(\)\{.*?\}\n", html, re.DOTALL)
        m_boot_t = re.search(
            r"setTimeout\(function\(\)\{if\(!document\.hidden[^\n]*fetchINS\(\);\},2200\);",
            html,
        )
        m_int_t = re.search(
            r"setInterval\(function\(\)\{if\(!document\.hidden[^\n]*fetchINS\(\);\},60000\);",
            html,
        )
        self.assertIsNotNone(m_ref, "Could not locate refreshStaleEndpoints(v)")
        self.assertIsNotNone(m_ins, "Could not locate fetchINS()")
        self.assertIsNotNone(m_boot_t, "Could not locate 2200ms fetchINS startup timer")
        self.assertIsNotNone(m_int_t, "Could not locate 60000ms fetchINS interval")

        ref_code = m_ref.group(0)
        ins_code = m_ins.group(0)
        boot_code = m_boot_t.group(0)
        int_code = m_int_t.group(0)

        m_graph_branch = re.search(
            r'else if\(v==="graph"\)\{[\s\S]*?\}',
            ref_code,
        )
        self.assertIsNotNone(m_graph_branch, "Could not locate graph branch in refreshStaleEndpoints")
        self.assertIn('if(_isStale("ins",60000))fetchINS();', m_graph_branch.group(0))

        self.assertIn('VIEW==="graph"', boot_code)
        self.assertIn('VIEW==="graph"', int_code)
        self.assertIn('if(VIEW==="graph")', ins_code)
        self.assertIn('if(typeof drawGraph==="function")drawGraph();', ins_code)
        self.assertIn('if(typeof drawSigLab==="function")drawSigLab(true);', ins_code)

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
        for name, code in [
            ("refreshStaleEndpoints", ref_code),
            ("fetchINS", ins_code),
            ("startupTimer", boot_code),
            ("intervalTimer", int_code),
        ]:
            for pat, label in es6_patterns:
                self.assertIsNone(
                    re.search(pat, code),
                    f"Found non-ES5 {label} in {name}: {code}",
                )

    def test_graph_fetchins_refreshes_graph_and_siglab_preserving_selection(self):
        now = int(time.time())
        base_bucket = (now // 300) * 300
        hists_payload = {
            "w:aa:bb:cc:dd:ee:01": [
                [base_bucket - (18 - i) * 300, -55 - (i % 4)] for i in range(18)
            ],
            "w:aa:bb:cc:dd:ee:02": [
                [base_bucket - (18 - i) * 300, -64 - (i % 3)] for i in range(18)
            ],
        }
        ins_phase = {"n": 0}
        ins_hits = []

        def _make_insights():
            ins_hits.append(time.time())
            if ins_phase["n"] == 0:
                return {
                    "contacts": {
                        "w:aa:bb:cc:dd:ee:01": {"label": "OLD_ALPHA", "slope": 0.0, "last_ago": 5},
                        "w:aa:bb:cc:dd:ee:02": {"label": "OLD_BETA", "slope": 0.0, "last_ago": 5},
                    },
                    "arrivals": [],
                    "approaching": [],
                    "receding": [],
                }
            return {
                "contacts": {
                    "w:aa:bb:cc:dd:ee:01": {"label": "FRESH_ALPHA", "slope": 1.1, "last_ago": 2},
                    "w:aa:bb:cc:dd:ee:02": {"label": "FRESH_BETA", "slope": -0.9, "last_ago": 3},
                },
                "arrivals": [],
                "approaching": [],
                "receding": [],
            }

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

        def handle_api(route):
            url = route.request.url
            if "/api/stage2" in url:
                body = _sample_stage2(include_wifi=True)
            elif "/api/wifi" in url:
                body = _sample_wifi()
            elif "/api/insights" in url:
                body = _make_insights()
            elif "/api/meta" in url:
                body = {
                    "watch": ["w:aa:bb:cc:dd:ee:01"],
                    "occ": {"2.4G": 2, "SUB5": 0, "5G": 1},
                    "presence_1h": 2,
                }
            elif "/api/hists" in url:
                body = hists_payload
            elif "/api/estate" in url:
                body = {
                    "battery_pct": 90,
                    "usb_online": "1",
                    "daemons_up": 4,
                    "daemons_total": 4,
                    "rfdb_bytes": 1048576,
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
        try:
            page.goto(
                f"http://127.0.0.1:{self.port}/index.html?boot=0",
                wait_until="domcontentloaded",
            )
            page.evaluate(
                """
                () => {
                    var b = document.getElementById('bootz');
                    if (b) b.style.display = 'none';
                    _LAST_FETCH.ins = 0;
                    INS = null;
                }
                """
            )
            hits_before_graph = len(ins_hits)
            page.evaluate("setView('graph');")
            page.wait_for_function(
                """
                () => {
                    var sel = document.getElementById('sigSel');
                    if (!sel || sel.options.length < 3) return false;
                    var texts = Array.prototype.map.call(sel.options, function(o) { return o.textContent; });
                    return texts.indexOf('OLD_ALPHA') >= 0 && texts.indexOf('OLD_BETA') >= 0;
                }
                """,
                timeout=5000,
            )
            self.assertGreater(
                len(ins_hits),
                hits_before_graph,
                "Switching to graph view should schedule /api/insights via refreshStaleEndpoints",
            )

            # Select the second contact in Signal Lab and hook #graphC fillText
            page.evaluate(
                """
                () => {
                    var sel = document.getElementById('sigSel');
                    sel.value = 'w:aa:bb:cc:dd:ee:02';
                    if (sel.onchange) sel.onchange();
                    window._graphTexts = [];
                    var origFillText = CanvasRenderingContext2D.prototype.fillText;
                    CanvasRenderingContext2D.prototype.fillText = function(txt) {
                        if (this && this.canvas && this.canvas.id === 'graphC') {
                            window._graphTexts.push(String(txt));
                        }
                        return origFillText.apply(this, arguments);
                    };
                }
                """
            )
            sel_before = page.evaluate(
                "({ val: document.getElementById('sigSel').value, meta: document.getElementById('sigMeta').textContent })"
            )
            self.assertEqual(sel_before["val"], "w:aa:bb:cc:dd:ee:02")
            self.assertIn("OLD_BETA", sel_before["meta"])

            # Now expire INS staleness and trigger refreshStaleEndpoints('graph') with updated labels
            ins_phase["n"] = 1
            page.evaluate(
                """
                () => {
                    window._graphTexts = [];
                    _LAST_FETCH.ins = 0;
                    refreshStaleEndpoints('graph');
                }
                """
            )
            page.wait_for_function(
                """
                () => {
                    var m = document.getElementById('sigMeta');
                    return m && m.textContent.indexOf('FRESH_BETA') >= 0;
                }
                """,
                timeout=5000,
            )

            after = page.evaluate(
                """
                () => {
                    var sel = document.getElementById('sigSel');
                    return {
                        val: sel.value,
                        options: Array.prototype.map.call(sel.options, function(o) {
                            return { value: o.value, text: o.textContent };
                        }),
                        meta: document.getElementById('sigMeta').textContent,
                        graphTexts: window._graphTexts.slice(),
                    };
                }
                """
            )
            self.assertEqual(
                after["val"],
                "w:aa:bb:cc:dd:ee:02",
                "drawSigLab(true) on fetchINS completion must preserve selected contact",
            )
            opt_map = {o["value"]: o["text"] for o in after["options"]}
            self.assertEqual(opt_map.get("w:aa:bb:cc:dd:ee:01"), "FRESH_ALPHA")
            self.assertEqual(opt_map.get("w:aa:bb:cc:dd:ee:02"), "FRESH_BETA")
            self.assertIn("FRESH_BETA", after["meta"])
            self.assertTrue(
                any("FRESH_ALPHA" in t for t in after["graphTexts"]),
                f"Expected #graphC to redraw with FRESH_ALPHA, got {after['graphTexts']}",
            )
            self.assertTrue(
                any("FRESH_BETA" in t for t in after["graphTexts"]),
                f"Expected #graphC to redraw with FRESH_BETA, got {after['graphTexts']}",
            )

            # Edge case: fetchINS completes when GN is null and HISTS is empty
            page.evaluate(
                """
                () => {
                    GN = null;
                    HISTS = {};
                    _LAST_FETCH.ins = 0;
                    fetchINS();
                }
                """
            )
            page.wait_for_function(
                """
                () => {
                    var sel = document.getElementById('sigSel');
                    return sel && sel.options.length === 1 && sel.selectedIndex === 0;
                }
                """,
                timeout=5000,
            )
            self.assertEqual(page_errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
