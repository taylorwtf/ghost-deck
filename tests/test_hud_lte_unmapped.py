#!/usr/bin/env python3
"""Regression tests for omitting unmapped LTE cells from the HUD scope."""

import functools
import json
import re
import shutil
import subprocess
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

from tests.test_boot_lte_peaks import _extract_function_full
from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
    _make_field_payload,
)


class TestHudLteUnmappedStaticAndNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.is_valid_sig_src = _extract_function_full(cls.html, "function isValidSig(sig)")
        cls.band_of_src = _extract_function_full(cls.html, "function bandOf(e)")
        cls.band_freq_src = _extract_function_full(cls.html, "function bandFreq(band,e)")
        cls.norm_contacts_src = _extract_function_full(cls.html, "function normContacts()")
        cls.spec_proj_src = _extract_function_full(cls.html, "var SPEC_PROJ=(function()") + ")();"
        cls.hud_map_src = _extract_function_full(cls.html, "function hudMapBin(mhz,radio)")
        cls.update_hud_scope_src = _extract_function_full(cls.html, "function updateHudScope(cons)")
        cls.hud_loop_src = _extract_function_full(cls.html, "function hudScopeLoop()")

    def test_strict_es5_syntax_and_no_1950_fallback(self):
        self.assertNotIn(":1950", self.norm_contacts_src)
        self.assertNotIn("1950", self.norm_contacts_src)
        self.assertIn("hudMapBin(c0.mhz||2437,c0.type)", self.hud_loop_src)

        forbidden = [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"Number\.isFinite", "Number.isFinite"),
            (r"\.\.\.", "spread/rest operator"),
        ]
        for name, src in [
            ("normContacts", self.norm_contacts_src),
            ("updateHudScope", self.update_hud_scope_src),
            ("hudScopeLoop", self.hud_loop_src),
        ]:
            for pattern, label in forbidden:
                self.assertIsNone(
                    re.search(pattern, src),
                    f"ES5 violation ({label}) found in {name}",
                )

    def _run_node(self, script_tail):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        driver = "\n".join([
            self.is_valid_sig_src,
            self.band_of_src,
            self.band_freq_src,
            self.norm_contacts_src,
            self.spec_proj_src,
            self.hud_map_src,
            self.update_hud_scope_src,
            self.hud_loop_src,
            script_tail,
        ])
        proc = subprocess.run(
            [node_bin, "-e", driver],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return json.loads(proc.stdout.strip())

    def test_norm_contacts_returns_null_mhz_for_missing_or_unmapped_earfcn(self):
        script = """
        var NOW = 1770000000000;
        var M = {
            state: {
                lte_cells: [
                    {pci: 101, earfcn: 700, rsrp: -72, t: 1770000000},
                    {pci: 102, earfcn: 0, rsrp: -68, t: 1770000000},
                    {pci: 103, earfcn: 2700, rsrp: -75, t: 1770000000},
                    {pci: 104, earfcn: 99999, rsrp: -78, t: 1770000000},
                    {pci: 105, rsrp: -80, t: 1770000000},
                    {pci: 106, earfcn: null, rsrp: -81, t: 1770000000},
                    {pci: 107, earfcn: "", rsrp: -82, t: 1770000000},
                    {pci: 108, earfcn: false, rsrp: -83, t: 1770000000},
                    {pci: 109, earfcn: NaN, rsrp: -84, t: 1770000000},
                    {pci: 110, earfcn: Infinity, rsrp: -85, t: 1770000000},
                    {pci: 111, earfcn: "700", rsrp: -86, t: 1770000000},
                    null
                ]
            },
            wifi: [
                {bssid: "aa:bb:cc:dd:ee:01", ssid: "CORP-AP", rssi: -52, mhz: 2437, chan: 6, first: 1, last: 2},
                {bssid: "aa:bb:cc:dd:ee:02", ssid: "NO-MHZ-AP", rssi: -60, chan: 6, first: 1, last: 2}
            ]
        };
        var cons = normContacts();
        console.log(JSON.stringify(cons.map(function(c) {
            return {id: c.id, type: c.type, mhz: c.mhz, freq: c.freq, sig: c.sig};
        })));
        """
        cons = self._run_node(script)
        by_id = {c["id"]: c for c in cons}

        # Valid numeric EARFCNs map to real downlink MHz
        self.assertEqual(by_id["PCI 101"]["mhz"], 1940)
        self.assertEqual(by_id["PCI 102"]["mhz"], 2110)

        # Unmapped, missing, and non-numeric EARFCNs remain in contacts with mhz: null
        for pci in (103, 104, 105, 106, 107, 108, 109, 110, 111):
            key = f"PCI {pci}"
            self.assertIn(key, by_id, f"{key} should remain visible in normContacts()")
            self.assertIsNone(by_id[key]["mhz"], f"{key} should have mhz=null")

        # Empty string / false must not coerce to B1 (EARFCN 0)
        self.assertFalse(by_id["PCI 107"]["freq"].startswith("B1"))
        self.assertFalse(by_id["PCI 108"]["freq"].startswith("B1"))
        self.assertEqual(by_id["PCI 103"]["freq"], "? / 2700")
        self.assertEqual(by_id["PCI 105"]["freq"], "-")

        # Wi-Fi contacts keep measured or 2437 MHz fallback
        self.assertEqual(by_id["CORP-AP"]["mhz"], 2437)
        self.assertEqual(by_id["NO-MHZ-AP"]["mhz"], 2437)

    def test_hud_scope_loop_omits_unmapped_lte_peaks_and_plots_valid_emitters(self):
        script = """
        var VIEW = "hud";
        var NOW = 1770000000000;
        var HUD_LAST_TS = 0, HUD_RIDGE_ACC = 0, HUD_RAF = 0, HUD_FRM = 0;
        var HUD_BINS = 120;
        var HUD_CUR = new Array(HUD_BINS);
        var HUD_PK = new Array(HUD_BINS);
        for (var k = 0; k < HUD_BINS; k++) { HUD_CUR[k] = 0; HUD_PK[k] = 0; }
        var HUD_R = [], HUD_SLICES = 8, HUD_RIDGE_STEP_MS = 120;
        var HUD_TIER_STROKE = ["#fff"];
        var HUD_WF = null, HUD_WF_TS = 0, HUD_PEAKS = [];
        var HUD_HAS_PATH2D = false, HUD_RX = new Array(HUD_BINS), HUD_RY = new Array(HUD_BINS);
        var HUD_HOVER = null, HUD_X = null, HUD_Y = null;
        var WATCH = {};
        var A11Y = {DASH_WATCH: [6, 3], DASH_SOLID: []};
        var TM = {on: false, play: false};
        var IS_CACHED = false, lastMsg = Date.now();
        var HUD_SCOPE_PLOT = {W: 1818, H: 404, SH: 332, pL: 56, pR: 1800, baseNear: 304, baseFar: 74, peakH: 236, pIn: 84};

        function makeCtx() {
            return {
                fillStyle: "", strokeStyle: "", lineWidth: 1, font: "", textAlign: "left", globalAlpha: 1,
                fillRect: function(){}, strokeRect: function(){}, clearRect: function(){},
                beginPath: function(){}, closePath: function(){}, moveTo: function(){}, lineTo: function(){},
                arc: function(){}, rect: function(){}, clip: function(){}, save: function(){}, restore: function(){},
                fill: function(){}, stroke: function(){}, fillText: function(){}, drawImage: function(){},
                setLineDash: function(){},
                measureText: function(t){ return {width: String(t).length * 7}; },
                createLinearGradient: function(){ return {addColorStop: function(){}}; }
            };
        }
        var mainCanvas = {width: 1818, height: 404, getContext: function(){ return makeCtx(); }};
        function $(id) { return id === "hudScopeC" ? mainCanvas : null; }
        var document = {
            createElement: function() { return {width: 0, height: 0, getContext: function(){ return makeCtx(); }}; }
        };
        function requestAnimationFrame() { return 1; }

        var M = {
            state: {
                lte_cells: [
                    {pci: 201, earfcn: 700, rsrp: -65, t: 1770000000},
                    {pci: 202, earfcn: 2700, rsrp: -50, t: 1770000000},
                    {pci: 203, rsrp: -48, t: 1770000000},
                    {pci: 204, earfcn: "", rsrp: -47, t: 1770000000},
                    {pci: 205, earfcn: false, rsrp: -46, t: 1770000000}
                ]
            },
            wifi: [
                {bssid: "aa:bb:cc:dd:ee:10", ssid: "VALID-WIFI", rssi: -55, mhz: 2437, chan: 6, first: 1, last: 2}
            ]
        };
        var HUD_CONS = normContacts();
        // Also inject a synthetic LTE contact with NaN/Infinity/null mhz and a Wi-Fi contact with null mhz
        HUD_CONS.push({key: "L:206:?", type: "LTE CELL", skey: "c:206", id: "PCI 206", id2: "", freq: "-", mhz: NaN, sig: -45});
        HUD_CONS.push({key: "L:207:?", type: "LTE CELL", skey: "c:207", id: "PCI 207", id2: "", freq: "-", mhz: Infinity, sig: -44});
        HUD_CONS.push({key: "W:ff:ff", type: "WIFI BSS", skey: "w:ff:ff", id: "FALLBACK-WIFI", id2: "ff:ff", freq: "2437 MHz ch6", mhz: null, sig: -60});

        hudScopeLoop();
        console.log(JSON.stringify({
            peaks: HUD_PEAKS.map(function(p) { return {id: p.c.id, type: p.c.type, mhz: p.c.mhz, bn: p.bn}; }),
            expectedLteBin: hudMapBin(1940, "LTE CELL"),
            expectedWifiBin: hudMapBin(2437, "WIFI BSS")
        }));
        """
        res = self._run_node(script)
        peak_ids = [p["id"] for p in res["peaks"]]
        self.assertEqual(set(peak_ids), {"PCI 201", "VALID-WIFI", "FALLBACK-WIFI"})
        for p in res["peaks"]:
            if p["id"] == "PCI 201":
                self.assertEqual(p["bn"], res["expectedLteBin"])
            else:
                self.assertEqual(p["bn"], res["expectedWifiBin"])

    def test_update_hud_scope_excludes_unmapped_lte_from_scope_meta(self):
        script = """
        var HUD_CONS = [];
        var HUD_WF_DIRTY = false;
        var HUD_SLEEP_DIRTY = false;
        var _hudScopeMeta = null;
        function scheduleHudScope() {}
        function makeNode(tag) {
            return {
                tagName: tag,
                children: [],
                parentNode: null,
                get firstChild() { return this.children.length ? this.children[0] : null; },
                appendChild: function(ch) { ch.parentNode = this; this.children.push(ch); return ch; },
                removeChild: function(ch) {
                    var idx = this.children.indexOf(ch);
                    if (idx >= 0) this.children.splice(idx, 1);
                    ch.parentNode = null;
                    return ch;
                },
                get textContent() {
                    var out = "";
                    for (var i = 0; i < this.children.length; i++) {
                        var ch = this.children[i];
                        out += (ch.nodeValue !== undefined) ? ch.nodeValue : ch.textContent;
                    }
                    return out;
                }
            };
        }
        var scopeMetaEl = makeNode("span");
        function $(id) { return id === "scopeMeta" ? scopeMetaEl : null; }
        var document = {
            createElement: function(tag) { return makeNode(tag); },
            createTextNode: function(val) { return { nodeValue: String(val), parentNode: null }; }
        };

        updateHudScope([
            null,
            {key: "L:201:700", type: "LTE CELL", skey: "c:201", id: "PCI 201", mhz: 1940, sig: -65},
            {key: "L:202:?", type: "LTE CELL", skey: "c:202", id: "PCI 202", mhz: null, sig: -45},
            {key: "L:203:?", type: "LTE CELL", skey: "c:203", id: "PCI 203", sig: -44},
            {key: "L:204:?", type: "LTE CELL", skey: "c:204", id: "PCI 204", mhz: NaN, sig: -43},
            {key: "L:205:?", type: "LTE CELL", skey: "c:205", id: "PCI 205", mhz: Infinity, sig: -42},
            {key: "L:206:?", type: "LTE CELL", skey: "c:206", id: "PCI 206", mhz: "1940", sig: -41},
            {key: "W:10", type: "WIFI BSS", skey: "w:10", id: "VALID-WIFI", mhz: 2437, sig: -55},
            {key: "W:11", type: "WIFI BSS", skey: "w:11", id: "FALLBACK-WIFI", mhz: null, sig: -60},
            {key: "W:12", type: "WIFI BSS", skey: "w:12", id: "NOREAD-WIFI", mhz: 2437, sig: 0}
        ]);
        var mixedMeta = scopeMetaEl.textContent;

        updateHudScope([
            null,
            {key: "L:301:?", type: "LTE CELL", skey: "c:301", id: "PCI 301", mhz: null, sig: -45},
            {key: "L:302:?", type: "LTE CELL", skey: "c:302", id: "PCI 302", mhz: NaN, sig: -55},
            {key: "L:303:?", type: "LTE CELL", skey: "c:303", id: "PCI 303", mhz: Infinity, sig: -50},
            {key: "L:304:?", type: "LTE CELL", skey: "c:304", id: "PCI 304", mhz: "1940", sig: -48}
        ]);
        var onlyUnmappedMeta = scopeMetaEl.textContent;

        console.log(JSON.stringify({
            mixedMeta: mixedMeta,
            onlyUnmappedMeta: onlyUnmappedMeta
        }));
        """
        res = self._run_node(script)
        self.assertIn("3 ACTIVE CARRIERS", res["mixedMeta"])
        self.assertIn("PEAK -55 dBm", res["mixedMeta"])
        self.assertIn("0 ACTIVE CARRIERS", res["onlyUnmappedMeta"])
        self.assertIn("PEAK FLOOR", res["onlyUnmappedMeta"])


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudLteUnmappedBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def test_hud_omits_unmapped_lte_peaks_but_keeps_contacts(self):
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        now_ts = int(time.time())
        field_data = _make_field_payload()
        stage2_data = {
            "state": {
                "wifi": "LIVE",
                "lte": "LIVE",
                "ble": "STANDBY",
                "gnss": "LIVE",
                "rtl_sdr": "STANDBY",
                "sdcard": "LIVE",
                "wifi_networks": 1,
                "lte_cells": [
                    {"pci": 401, "earfcn": 700, "rsrp": -66, "t": now_ts},
                    {"pci": 402, "earfcn": 2700, "rsrp": -52, "t": now_ts},
                    {"pci": 403, "rsrp": -50, "t": now_ts},
                ],
            },
            "watchdog": {},
            "wifi": [
                {
                    "bssid": "aa:bb:cc:dd:ee:01",
                    "ssid": "CORP-AP",
                    "rssi": -48,
                    "mhz": 2437,
                    "chan": 6,
                    "first": now_ts - 60,
                    "last": now_ts,
                }
            ],
            "ring": ["ring_001.bin"],
            "mib": None,
            "paging": None,
            "phy": None,
            "ha_ts": None,
            "cells_n": 3,
            "gnss_n": 1,
        }

        def handle_route(route):
            url = route.request.url
            if "/api/stage2" in url:
                route.fulfill(status=200, content_type="application/json", body=json.dumps(stage2_data))
            elif "/api/field" in url:
                route.fulfill(status=200, content_type="application/json", body=json.dumps(field_data))
            elif "/api/" in url:
                route.fulfill(status=200, content_type="application/json", body="{}")
            else:
                route.continue_()

        page.route("**/*", handle_route)
        page.add_init_script(
            """
            (function() {
                window.__hudCanvasTexts = [];
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(text) {
                    if (this.canvas && this.canvas.id === 'hudScopeC') {
                        window.__hudCanvasTexts.push(String(text));
                    }
                    return origFillText.apply(this, arguments);
                };
            })();
            """
        )

        try:
            page.goto(self.base_url, wait_until="load")
            page.wait_for_timeout(1200)
            page.click("#enterB")
            page.wait_for_timeout(900)
            info = page.evaluate(
                """
                (function() {
                    if (typeof hudScopeLoop === 'function') hudScopeLoop();
                    var cons = (typeof normContacts === 'function') ? normContacts() : [];
                    return {
                        contacts: cons.map(function(c) { return {id: c.id, type: c.type, mhz: c.mhz, freq: c.freq}; }),
                        peaks: (window.HUD_PEAKS || []).map(function(p) { return {id: p.c.id, type: p.c.type, mhz: p.c.mhz, bn: p.bn, sig: p.sig}; }),
                        scopeMeta: (document.getElementById('scopeMeta') || {}).textContent || '',
                        texts: Array.from(new Set(window.__hudCanvasTexts || []))
                    };
                })()
                """
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")

            contact_map = {c["id"]: c for c in info["contacts"]}
            self.assertIn("PCI 401", contact_map)
            self.assertIn("PCI 402", contact_map)
            self.assertIn("PCI 403", contact_map)
            self.assertEqual(contact_map["PCI 401"]["mhz"], 1940)
            self.assertIsNone(contact_map["PCI 402"]["mhz"])
            self.assertIsNone(contact_map["PCI 403"]["mhz"])

            peak_ids = [p["id"] for p in info["peaks"]]
            self.assertIn("PCI 401", peak_ids)
            self.assertIn("CORP-AP", peak_ids)
            self.assertNotIn("PCI 402", peak_ids)
            self.assertNotIn("PCI 403", peak_ids)
            self.assertEqual(len(info["peaks"]), 2)
            self.assertIn("2 ACTIVE CARRIERS", info["scopeMeta"])
            self.assertIn("PEAK -48 dBm", info["scopeMeta"])

            self.assertFalse(any("PCI 402" in t for t in info["texts"]))
            self.assertFalse(any("PCI 403" in t for t in info["texts"]))
        finally:
            ctx.close()

    def test_scope_meta_excludes_stronger_unmapped_lte_and_reports_floor_when_only_unmapped(self):
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        now_ts = int(time.time())
        field_data = _make_field_payload()
        stage2_data = {
            "state": {
                "wifi": "LIVE",
                "lte": "LIVE",
                "ble": "STANDBY",
                "gnss": "LIVE",
                "rtl_sdr": "STANDBY",
                "sdcard": "LIVE",
                "wifi_networks": 1,
                "lte_cells": [
                    {"pci": 501, "earfcn": 700, "rsrp": -66, "t": now_ts},
                    {"pci": 502, "earfcn": 2700, "rsrp": -45, "t": now_ts},
                    {"pci": 503, "rsrp": -46, "t": now_ts},
                ],
            },
            "watchdog": {},
            "wifi": [
                {
                    "bssid": "aa:bb:cc:dd:ee:02",
                    "ssid": "PLOTTED-AP",
                    "rssi": -51,
                    "mhz": 2437,
                    "chan": 6,
                    "first": now_ts - 60,
                    "last": now_ts,
                }
            ],
            "ring": ["ring_001.bin"],
            "mib": None,
            "paging": None,
            "phy": None,
            "ha_ts": None,
            "cells_n": 3,
            "gnss_n": 1,
        }

        def handle_route(route):
            url = route.request.url
            if "/api/stage2" in url:
                route.fulfill(status=200, content_type="application/json", body=json.dumps(stage2_data))
            elif "/api/field" in url:
                route.fulfill(status=200, content_type="application/json", body=json.dumps(field_data))
            elif "/api/" in url:
                route.fulfill(status=200, content_type="application/json", body="{}")
            else:
                route.continue_()

        page.route("**/*", handle_route)

        try:
            page.goto(self.base_url, wait_until="load")
            page.wait_for_timeout(1200)
            page.click("#enterB")
            page.wait_for_timeout(900)

            mixed = page.evaluate(
                """
                (function() {
                    if (typeof hudScopeLoop === 'function') hudScopeLoop();
                    return {
                        peaks: (window.HUD_PEAKS || []).map(function(p) { return {id: p.c.id, sig: p.sig}; }),
                        scopeMeta: (document.getElementById('scopeMeta') || {}).textContent || '',
                        rowCount: document.querySelectorAll('#cb .row').length
                    };
                })()
                """
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(mixed["rowCount"], 4)
            self.assertEqual(len(mixed["peaks"]), 2)
            self.assertEqual(mixed["peaks"][0], {"id": "PLOTTED-AP", "sig": -51})
            self.assertEqual(mixed["peaks"][1], {"id": "PCI 501", "sig": -66})
            self.assertIn("2 ACTIVE CARRIERS", mixed["scopeMeta"])
            self.assertIn("PEAK -51 dBm", mixed["scopeMeta"])

            unmapped_only_payload = {
                "state": {
                    "wifi": "STANDBY",
                    "lte": "LIVE",
                    "ble": "STANDBY",
                    "gnss": "STANDBY",
                    "rtl_sdr": "STANDBY",
                    "sdcard": "LIVE",
                    "wifi_networks": 0,
                    "lte_cells": [
                        {"pci": 502, "earfcn": 2700, "rsrp": -45, "t": now_ts},
                        {"pci": 503, "rsrp": -55, "t": now_ts},
                    ],
                },
                "watchdog": {},
                "wifi": [],
                "ring": [],
                "mib": None,
                "paging": None,
                "phy": None,
                "ha_ts": None,
                "cells_n": 2,
                "gnss_n": 0,
            }
            only_unmapped = page.evaluate(
                """(m) => {
                    window.M = m;
                    window.lastMsg = Date.now();
                    window.IS_CACHED = false;
                    if (typeof resetHudScopeHistory === 'function') resetHudScopeHistory();
                    if (typeof hudWfClear === 'function') hudWfClear();
                    window.render();
                    if (typeof hudScopeLoop === 'function') hudScopeLoop();
                    return {
                        peaksLen: (window.HUD_PEAKS || []).length,
                        scopeMeta: (document.getElementById('scopeMeta') || {}).textContent || '',
                        rowCount: document.querySelectorAll('#cb .row').length
                    };
                }""",
                unmapped_only_payload,
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertEqual(only_unmapped["rowCount"], 2)
            self.assertEqual(only_unmapped["peaksLen"], 0)
            self.assertIn("0 ACTIVE CARRIERS", only_unmapped["scopeMeta"])
            self.assertIn("PEAK FLOOR", only_unmapped["scopeMeta"])
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
