#!/usr/bin/env python3
"""Regression tests for the shared ES5 spectrum projection module (SPEC_PROJ)."""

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
from tests.test_terrain_and_boot_perf import _extract_function_body


def _extract_spec_proj(html):
    return _extract_function_full(html, "var SPEC_PROJ=(function()") + ")();"


class TestSpectrumProjectionStaticAndNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.spec_proj_src = _extract_spec_proj(cls.html)
        cls.hud_map_src = _extract_function_full(cls.html, "function hudMapBin(mhz,radio)")
        cls.boot_map_src = _extract_function_full(cls.html, "function mapBin(mhz)")
        cls.hud_loop_src = _extract_function_full(cls.html, "function hudScopeLoop()")
        cls.hud_loop_body = _extract_function_body(cls.html, "function hudScopeLoop()")
        cls.boot_tick_src = _extract_function_full(cls.html, "function tick()")
        cls.boot_tick_body = _extract_function_body(cls.html, "function tick()")
        cls.draw_boot_band_label_src = _extract_function_full(cls.html, "function drawBootBandLabel(")
        cls.load_boot_body = _extract_function_body(cls.html, "function loadBootData(d)")
        cls.load_boot_src = _extract_function_full(cls.html, "function loadBootData(d)")
        cls.norm_contacts_src = _extract_function_full(cls.html, "function normContacts()")
        cls.hud_plottable_src = _extract_function_full(cls.html, "function hudIsPlottableContact(c)")
        cls.occ_strip_src = _extract_function_full(cls.html, "function occStrip(cons)")
        cls.update_hud_scope_src = _extract_function_full(cls.html, "function updateHudScope(cons)")

    def _run_node(self, script_tail):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        driver = (
            self.spec_proj_src
            + "\n"
            + self.hud_map_src
            + "\n"
            + self.boot_map_src
            + "\n"
            + script_tail
        )
        proc = subprocess.run(
            [node_bin, "-e", driver],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        return json.loads(proc.stdout.strip())

    def test_strict_es5_syntax_across_projection_module_and_callers(self):
        targets = [
            ("SPEC_PROJ", self.spec_proj_src),
            ("hudMapBin", self.hud_map_src),
            ("mapBin", self.boot_map_src),
            ("hudScopeLoop", self.hud_loop_body),
            ("tick", self.boot_tick_body),
            ("loadBootData", self.load_boot_body),
            ("normContacts", self.norm_contacts_src),
            ("hudIsPlottableContact", self.hud_plottable_src),
            ("occStrip", self.occ_strip_src),
            ("updateHudScope", self.update_hud_scope_src),
        ]
        forbidden = [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ]
        for name, src in targets:
            for pattern, label in forbidden:
                self.assertIsNone(
                    re.search(pattern, src),
                    f"ES5 violation ({label}) found in {name}",
                )

    def test_shared_module_wired_into_hud_and_boot_views(self):
        self.assertIn("SPEC_PROJ.binToMhz(sBin)", self.hud_loop_body)
        self.assertIn("SPEC_PROJ.bandForBin(bn)", self.hud_loop_body)
        self.assertIn("SPEC_PROJ.calloutTag(", self.hud_loop_body)
        self.assertIn("hudMapBin(c0.mhz,c0.type)", self.hud_loop_body)
        self.assertNotIn("||2437", self.hud_loop_body)
        self.assertIn("SPEC_PROJ.BANDS[0].label", self.hud_loop_body)

        self.assertIn("SPEC_PROJ.binToMhz(sBin)", self.boot_tick_body)
        self.assertIn("SPEC_PROJ.bandForBin(em.bin)", self.boot_tick_body)
        self.assertIn("SPEC_PROJ.calloutTag(", self.boot_tick_body)
        self.assertIn("SPEC_PROJ.BANDS[0].label", self.boot_tick_body)
        self.assertIn("SPEC_PROJ.BANDS[0].compactLabel", self.boot_tick_body)
        self.assertIn('mapBin(wmhz,"wifi")', self.load_boot_body)
        self.assertNotIn("||2437", self.load_boot_body)
        self.assertNotIn("||2437", self.norm_contacts_src)
        self.assertNotIn("2437", self.occ_strip_src)
        self.assertIn('mapBin(lmhz,"lte")', self.load_boot_body)
        self.assertNotIn("700-2600", self.html)

    def test_zero_mock_wifi_frequency_gating_and_2485mhz_alignment(self):
        # 1) normContacts() preserves contacts with mhz: null and clean freq labels
        norm_script = (
            self.norm_contacts_src
            + "\n"
            + """
            var NOW = 1770000000000;
            var M = {
                state: { lte_cells: [] },
                wifi: [
                    { bssid: "aa:00:00:00:00:01", ssid: "NULL-AP", rssi: -50, mhz: null, chan: null, first: 1, last: 2 },
                    { bssid: "aa:00:00:00:00:02", ssid: "ZERO-AP", rssi: -52, mhz: 0, chan: 0, first: 1, last: 2 },
                    { bssid: "aa:00:00:00:00:03", ssid: "NEG-AP", rssi: -54, mhz: -2412, chan: null, first: 1, last: 2 },
                    { bssid: "aa:00:00:00:00:04", ssid: "UNDEF-AP", rssi: -56, chan: 6, first: 1, last: 2 },
                    { bssid: "aa:00:00:00:00:05", ssid: "CH14-AP", rssi: -48, mhz: 2484, chan: 14, first: 1, last: 2 },
                    { bssid: "aa:00:00:00:00:06", ssid: "FIVE-AP", rssi: -49, mhz: 5180, chan: 36, first: 1, last: 2 }
                ]
            };
            console.log(JSON.stringify(normContacts()));
            """
        )
        cons = self._run_node(norm_script)
        by_id = {c["id"]: c for c in cons}
        for name in ("NULL-AP", "ZERO-AP", "NEG-AP", "UNDEF-AP"):
            self.assertIn(name, by_id, f"{name} must stay visible in contacts table")
            self.assertIsNone(by_id[name]["mhz"], f"{name} must preserve mhz: null")
            freq_lbl = by_id[name]["freq"]
            self.assertNotIn("null", freq_lbl.lower())
            self.assertNotIn("undefined", freq_lbl.lower())
            self.assertNotIn("MHz", freq_lbl)
        self.assertEqual(by_id["NULL-AP"]["freq"], "-")
        self.assertEqual(by_id["ZERO-AP"]["freq"], "-")
        self.assertEqual(by_id["NEG-AP"]["freq"], "-")
        self.assertEqual(by_id["UNDEF-AP"]["freq"], "- ch6")
        self.assertEqual(by_id["CH14-AP"]["mhz"], 2484)
        self.assertEqual(by_id["CH14-AP"]["freq"], "2484 MHz ch14")
        self.assertEqual(by_id["FIVE-AP"]["mhz"], 5180)
        self.assertEqual(by_id["FIVE-AP"]["freq"], "5.18 GHz ch36")

        # 2) hudIsPlottableContact() rejects null/0/negative/undefined mhz for all types
        plottable_script = (
            self.hud_plottable_src
            + "\n"
            + """
            console.log(JSON.stringify({
                wifiNull: hudIsPlottableContact({ type: "WIFI BSS", sig: -50, mhz: null }),
                wifiZero: hudIsPlottableContact({ type: "WIFI BSS", sig: -50, mhz: 0 }),
                wifiNeg: hudIsPlottableContact({ type: "WIFI BSS", sig: -50, mhz: -2437 }),
                wifiUndef: hudIsPlottableContact({ type: "WIFI BSS", sig: -50 }),
                wifiCh14: hudIsPlottableContact({ type: "WIFI BSS", sig: -50, mhz: 2484 }),
                lteZero: hudIsPlottableContact({ type: "LTE CELL", sig: -70, mhz: 0 }),
                lteNeg: hudIsPlottableContact({ type: "LTE CELL", sig: -70, mhz: -1960 }),
                lteOk: hudIsPlottableContact({ type: "LTE CELL", sig: -70, mhz: 1960 })
            }));
            """
        )
        pl = self._run_node(plottable_script)
        self.assertFalse(pl["wifiNull"])
        self.assertFalse(pl["wifiZero"])
        self.assertFalse(pl["wifiNeg"])
        self.assertFalse(pl["wifiUndef"])
        self.assertTrue(pl["wifiCh14"])
        self.assertFalse(pl["lteZero"])
        self.assertFalse(pl["lteNeg"])
        self.assertTrue(pl["lteOk"])

        # 3) hudScopeLoop() omits unmapped Wi-Fi (no bin-48 / 2437 MHz peak)
        unmapped_emitters = [
            {"skey": "w:null", "id": "NULL-AP", "type": "WIFI BSS", "mhz": None, "sig": -40},
            {"skey": "w:zero", "id": "ZERO-AP", "type": "WIFI BSS", "mhz": 0, "sig": -40},
            {"skey": "w:neg", "id": "NEG-AP", "type": "WIFI BSS", "mhz": -2437, "sig": -40},
            {"skey": "w:undef", "id": "UNDEF-AP", "type": "WIFI BSS", "sig": -40},
        ]
        res_hud = self._run_hud_scope_node(unmapped_emitters)
        self.assertEqual(res_hud["peakOrder"], [])
        self.assertLessEqual(res_hud["hudCur"][48], 3.31)
        self.assertLessEqual(res_hud["hudPk"][48], 3.31)

        # 4) loadBootData() excludes unmapped Wi-Fi and maps 2484 MHz to bin 68
        boot_script = (
            self.load_boot_src
            + "\n"
            + """
            function isValidSig(s) { return typeof s === "number" && isFinite(s) && s !== 0 && s > -200; }
            function bandOf() { return "?"; }
            function bandFreq() { return null; }
            var EMIT = [], bootLoaded = true;
            loadBootData({
                state: { lte_cells: [] },
                wifi: [
                    { bssid: "aa:01", ssid: "NULL-AP", rssi: -45, mhz: null },
                    { bssid: "aa:02", ssid: "ZERO-AP", rssi: -45, mhz: 0 },
                    { bssid: "aa:03", ssid: "NEG-AP", rssi: -45, mhz: -2412 },
                    { bssid: "aa:04", ssid: "UNDEF-AP", rssi: -45 },
                    { bssid: "aa:05", ssid: "CH14-AP", rssi: -45, mhz: 2484 }
                ]
            });
            console.log(JSON.stringify(EMIT));
            """
        )
        boot_emit = self._run_node(boot_script)
        self.assertEqual(len(boot_emit), 1)
        self.assertEqual(boot_emit[0]["lbl"], "CH14-AP")
        self.assertEqual(boot_emit[0]["bin"], 68)

        # 5) occStrip() in Time Machine replay skips unmapped Wi-Fi and invalid RSSI,
        #    aligns 2485/4900 MHz cutoffs, applies .obv styling, and toggles REPLAY / ALL-TIME
        occ_script = (
            self.hud_plottable_src
            + "\n"
            + self.occ_strip_src
            + "\n"
            + """
            var TM = { on: true };
            var OCC = { "2.4G": 99, "SUB5": 88, "5G": 77 };
            var PRES = 24;
            var _hudOccSlots = null;
            var _renderCons = [];
            function makeNode(tag) {
                var n = { tagName: tag, className: "", style: {}, children: [], parentNode: null, nodeValue: "" };
                n.appendChild = function(ch) { ch.parentNode = n; n.children.push(ch); return ch; };
                n.removeChild = function(ch) { var idx = n.children.indexOf(ch); if (idx >= 0) { n.children.splice(idx, 1); ch.parentNode = null; } return ch; };
                Object.defineProperty(n, "firstChild", { get: function() { return n.children[0] || null; } });
                return n;
            }
            var occEl = makeNode("div");
            function $(id) { return id === "occ" ? occEl : null; }
            var document = {
                createElement: function(t) { return makeNode(t); },
                createTextNode: function(s) { var t = makeNode("#text"); t.nodeValue = String(s); return t; }
            };
            occStrip([
                { type: "WIFI BSS", mhz: null, sig: -55 },
                { type: "WIFI BSS", mhz: 0, sig: -55 },
                { type: "WIFI BSS", mhz: -2412, sig: -55 },
                { type: "WIFI BSS", sig: -55 },
                { type: "WIFI BSS", mhz: 2412, sig: 0 },
                { type: "WIFI BSS", mhz: 2437, sig: NaN },
                { type: "WIFI BSS", mhz: 2462, sig: null },
                { type: "WIFI BSS", mhz: 3600, sig: -200 },
                { type: "WIFI BSS", mhz: 5180, sig: -250 },
                { type: "WIFI BSS", mhz: 5220 },
                { type: "WIFI BSS", mhz: 2484, sig: -55 },
                { type: "WIFI BSS", mhz: 2485, sig: -55 },
                { type: "WIFI BSS", mhz: 2486, sig: -55 },
                { type: "WIFI BSS", mhz: 4900, sig: -55 },
                { type: "WIFI BSS", mhz: 5180, sig: -55 },
                { type: "LTE CELL", mhz: 1960, sig: -70 }
            ]);
            var replayModeOb = _hudOccSlots.modeOb;
            var replayModeTxt = _hudOccSlots.modeNode.nodeValue;
            var obvClasses = [
                _hudOccSlots.bars[0].ob.children[2].className,
                _hudOccSlots.bars[1].ob.children[2].className,
                _hudOccSlots.bars[2].ob.children[2].className
            ];
            var replayVals = {
                b24: _hudOccSlots.bars[0].val,
                bSub5: _hudOccSlots.bars[1].val,
                b5: _hudOccSlots.bars[2].val,
                pres: _hudOccSlots.presVal
            };
            TM.on = false;
            occStrip([]);
            var liveModeSameNode = (_hudOccSlots.modeOb === replayModeOb);
            var liveModeTxt = _hudOccSlots.modeNode.nodeValue;
            var liveVals = {
                b24: _hudOccSlots.bars[0].val,
                bSub5: _hudOccSlots.bars[1].val,
                b5: _hudOccSlots.bars[2].val,
                pres: _hudOccSlots.presVal
            };
            console.log(JSON.stringify({
                replayVals: replayVals,
                liveVals: liveVals,
                obvClasses: obvClasses,
                replayModeTxt: replayModeTxt,
                liveModeTxt: liveModeTxt,
                liveModeSameNode: liveModeSameNode,
                modeObClass: replayModeOb.className,
                modeKClass: replayModeOb.children[0].className
            }));
            """
        )
        occ_res = self._run_node(occ_script)
        self.assertEqual(occ_res["replayVals"], {"b24": "2", "bSub5": "2", "b5": "1", "pres": "-"})
        self.assertEqual(occ_res["liveVals"], {"b24": "99", "bSub5": "88", "b5": "77", "pres": "24"})
        self.assertEqual(occ_res["obvClasses"], ["obv", "obv", "obv"])
        self.assertEqual(occ_res["replayModeTxt"], "REPLAY")
        self.assertEqual(occ_res["liveModeTxt"], "ALL-TIME")
        self.assertTrue(occ_res["liveModeSameNode"])
        self.assertEqual(occ_res["modeObClass"], "ob")
        self.assertEqual(occ_res["modeKClass"], "k")

    def test_wifi_band_cutoffs_2485_and_4900_parity_and_occ_fallback(self):
        script = (
            self.occ_strip_src
            + "\n"
            + """
            var bandChecks = {
                c24: SPEC_PROJ.WIFI_24_MAX_MHZ,
                c5: SPEC_PROJ.WIFI_5G_MIN_MHZ,
                occ2484: SPEC_PROJ.wifiOccBand(2484),
                occ2485: SPEC_PROJ.wifiOccBand(2485),
                occ2486: SPEC_PROJ.wifiOccBand(2486),
                occ3000: SPEC_PROJ.wifiOccBand(3000),
                occ4900: SPEC_PROJ.wifiOccBand(4900),
                occ4901: SPEC_PROJ.wifiOccBand(4901),
                occ5180: SPEC_PROJ.wifiOccBand(5180),
                wf2400: SPEC_PROJ.bandFor(2400, "wifi") ? SPEC_PROJ.bandFor(2400, "wifi").id : null,
                wf2485: SPEC_PROJ.bandFor(2485, "wifi") ? SPEC_PROJ.bandFor(2485, "wifi").id : null,
                wf2486: SPEC_PROJ.bandFor(2486, "wifi"),
                wf3000: SPEC_PROJ.bandFor(3000, "wifi"),
                wf3650: SPEC_PROJ.bandFor(3650, "wifi"),
                wf4900: SPEC_PROJ.bandFor(4900, "wifi"),
                wf4901: SPEC_PROJ.bandFor(4901, "wifi"),
                wf4920: SPEC_PROJ.bandFor(4920, "wifi"),
                wf5149: SPEC_PROJ.bandFor(5149, "wifi"),
                wf5150: SPEC_PROJ.bandFor(5150, "wifi") ? SPEC_PROJ.bandFor(5150, "wifi").id : null,
                wf5180: SPEC_PROJ.bandFor(5180, "wifi") ? SPEC_PROJ.bandFor(5180, "wifi").id : null,
                wf5885: SPEC_PROJ.bandFor(5885, "wifi") ? SPEC_PROJ.bandFor(5885, "wifi").id : null,
                wf5886: SPEC_PROJ.bandFor(5886, "wifi"),
                wf6115: SPEC_PROJ.bandFor(6115, "wifi"),
                wf7115: SPEC_PROJ.bandFor(7115, "wifi"),
                fb1960: SPEC_PROJ.bandFor(1960) ? SPEC_PROJ.bandFor(1960).id : null,
                fb2485: SPEC_PROJ.bandFor(2485) ? SPEC_PROJ.bandFor(2485).id : null,
                fb2486: SPEC_PROJ.bandFor(2486),
                fb3000: SPEC_PROJ.bandFor(3000),
                fb4900: SPEC_PROJ.bandFor(4900),
                fb4901: SPEC_PROJ.bandFor(4901),
                fb5180: SPEC_PROJ.bandFor(5180) ? SPEC_PROJ.bandFor(5180).id : null,
                fb6115: SPEC_PROJ.bandFor(6115)
            };
            // Verify standalone occStrip fallback without hudIsPlottableContact / isValidSig
            var TM = { on: true };
            var OCC = { "2.4G": 5, "SUB5": 5, "5G": 5 };
            var PRES = 10;
            var _hudOccSlots = null;
            var _renderCons = [];
            function makeNode(tag) {
                var n = { tagName: tag, className: "", style: {}, children: [], parentNode: null, nodeValue: "" };
                n.appendChild = function(ch) { ch.parentNode = n; n.children.push(ch); return ch; };
                n.removeChild = function(ch) { var idx = n.children.indexOf(ch); if (idx >= 0) { n.children.splice(idx, 1); ch.parentNode = null; } return ch; };
                Object.defineProperty(n, "firstChild", { get: function() { return n.children[0] || null; } });
                return n;
            }
            var occEl = makeNode("div");
            function $(id) { return id === "occ" ? occEl : null; }
            var document = {
                createElement: function(t) { return makeNode(t); },
                createTextNode: function(s) { var t = makeNode("#text"); t.nodeValue = String(s); return t; }
            };
            occStrip([
                { type: "WIFI BSS", mhz: 2437, sig: 0 },
                { type: "WIFI BSS", mhz: 2437, sig: -200 },
                { type: "WIFI BSS", mhz: 2437, sig: NaN },
                { type: "WIFI BSS", mhz: 2437, sig: null },
                { type: "WIFI BSS", mhz: 2485, sig: -199 },
                { type: "WIFI BSS", mhz: 4900, sig: -72 },
                { type: "WIFI BSS", mhz: 4901, sig: -65 }
            ]);
            console.log(JSON.stringify({
                bandChecks: bandChecks,
                fallbackOcc: {
                    mode: _hudOccSlots.modeVal,
                    b24: _hudOccSlots.bars[0].val,
                    bSub5: _hudOccSlots.bars[1].val,
                    b5: _hudOccSlots.bars[2].val
                }
            }));
            """
        )
        res = self._run_node(script)
        bc = res["bandChecks"]
        self.assertEqual(bc["c24"], 2485)
        self.assertEqual(bc["c5"], 4900)
        self.assertEqual(bc["occ2484"], "2.4G")
        self.assertEqual(bc["occ2485"], "2.4G")
        self.assertEqual(bc["occ2486"], "SUB5")
        self.assertEqual(bc["occ3000"], "SUB5")
        self.assertEqual(bc["occ4900"], "SUB5")
        self.assertEqual(bc["occ4901"], "5G")
        self.assertEqual(bc["occ5180"], "5G")
        self.assertEqual(bc["wf2400"], "B")
        self.assertEqual(bc["wf2485"], "B")
        self.assertIsNone(bc["wf2486"])
        self.assertIsNone(bc["wf3000"])
        self.assertIsNone(bc["wf3650"])
        self.assertIsNone(bc["wf4900"])
        self.assertIsNone(bc["wf4901"])
        self.assertIsNone(bc["wf4920"])
        self.assertIsNone(bc["wf5149"])
        self.assertEqual(bc["wf5150"], "C")
        self.assertEqual(bc["wf5180"], "C")
        self.assertEqual(bc["wf5885"], "C")
        self.assertIsNone(bc["wf5886"])
        self.assertIsNone(bc["wf6115"])
        self.assertIsNone(bc["wf7115"])
        self.assertEqual(bc["fb1960"], "A")
        self.assertEqual(bc["fb2485"], "B")
        self.assertIsNone(bc["fb2486"])
        self.assertIsNone(bc["fb3000"])
        self.assertIsNone(bc["fb4900"])
        self.assertIsNone(bc["fb4901"])
        self.assertEqual(bc["fb5180"], "C")
        self.assertIsNone(bc["fb6115"])
        self.assertEqual(res["fallbackOcc"], {"mode": "REPLAY", "b24": "1", "bSub5": "1", "b5": "1"})

    def test_out_of_span_wifi_gating_callout_tags_scope_meta_and_boot_exclusion(self):
        # 1) mapBin, bandForBin(-1), binToMhz(-1), and frequency-based calloutTag
        proj_script = """
        console.log(JSON.stringify({
            bins: {
                w2399: SPEC_PROJ.mapBin(2399, "wifi"),
                w2400: SPEC_PROJ.mapBin(2400, "wifi"),
                w2485: SPEC_PROJ.mapBin(2485, "wifi"),
                w2486: SPEC_PROJ.mapBin(2486, "wifi"),
                w3650: SPEC_PROJ.mapBin(3650, "wifi"),
                w4900: SPEC_PROJ.mapBin(4900, "wifi"),
                w4920: SPEC_PROJ.mapBin(4920, "wifi"),
                w5149: SPEC_PROJ.mapBin(5149, "wifi"),
                w5150: SPEC_PROJ.mapBin(5150, "wifi"),
                w5885: SPEC_PROJ.mapBin(5885, "wifi"),
                w5886: SPEC_PROJ.mapBin(5886, "wifi"),
                w6115: SPEC_PROJ.mapBin(6115, "wifi"),
                w7115: SPEC_PROJ.mapBin(7115, "wifi"),
                hud3650: hudMapBin(3650, "WIFI BSS"),
                hud4900: hudMapBin(4900, "WIFI BSS"),
                hud4920: hudMapBin(4920, "WIFI BSS"),
                hud6115: hudMapBin(6115, "WIFI BSS"),
                hud7115: hudMapBin(7115, "WIFI BSS"),
                boot3650: mapBin(3650, "wifi"),
                boot6115: mapBin(6115, "wifi")
            },
            negBinBand: SPEC_PROJ.bandForBin(-1),
            negBinMhz: SPEC_PROJ.binToMhz(-1),
            tags: {
                t2437: SPEC_PROJ.calloutTag("CORP", true, {radio: "WIFI BSS", mhz: 2437, bin: 48}),
                t2485: SPEC_PROJ.calloutTag("CORP", true, {radio: "WIFI BSS", mhz: 2485, bin: 68}),
                t3650: SPEC_PROJ.calloutTag("CORP", true, {radio: "WIFI BSS", mhz: 3650, bin: 68}),
                t4900: SPEC_PROJ.calloutTag("CORP", true, {radio: "WIFI BSS", mhz: 4900, bin: 68}),
                t4920: SPEC_PROJ.calloutTag("CORP", true, {radio: "WIFI BSS", mhz: 4920, bin: 72}),
                t5180: SPEC_PROJ.calloutTag("CORP", true, {radio: "WIFI BSS", mhz: 5180, bin: 74}),
                t5885: SPEC_PROJ.calloutTag("CORP", true, {radio: "WIFI BSS", mhz: 5885, bin: 116}),
                t6115: SPEC_PROJ.calloutTag("CORP", true, {radio: "WIFI BSS", mhz: 6115, bin: 116}),
                t7115: SPEC_PROJ.calloutTag("CORP", true, {radio: "WIFI BSS", mhz: 7115, bin: -1}),
                tNoRadio3650: SPEC_PROJ.calloutTag("CORP", true, {mhz: 3650, bin: -1}),
                tNoRadio6115: SPEC_PROJ.calloutTag("CORP", true, {mhz: 6115, bin: -1}),
                tNegBinNoMhz: SPEC_PROJ.calloutTag("CORP", true, {radio: "WIFI BSS", bin: -1}),
                tBoot2g: SPEC_PROJ.calloutTag("CORP", true, {bin: 48}),
                tBoot5g: SPEC_PROJ.calloutTag("CORP", true, {bin: 74}),
                tBootMhz6g: SPEC_PROJ.calloutTag("CORP", true, {bin: 116, mhz: 6115})
            }
        }));
        """
        res = self._run_node(proj_script)
        b = res["bins"]
        self.assertEqual(b["w2399"], -1)
        self.assertEqual(b["w2400"], 32)
        self.assertEqual(b["w2485"], 68)
        for key in ("w2486", "w3650", "w4900", "w4920", "w5149", "w5886", "w6115", "w7115",
                    "hud3650", "hud4900", "hud4920", "hud6115", "hud7115", "boot3650", "boot6115"):
            self.assertEqual(b[key], -1, f"Expected -1 for {key}, got {b[key]}")
        self.assertEqual(b["w5150"], 72)
        self.assertEqual(b["w5885"], 116)
        self.assertIsNone(res["negBinBand"])
        self.assertEqual(res["negBinMhz"], 700)

        t = res["tags"]
        self.assertEqual(t["t2437"], "CORP 2G")
        self.assertEqual(t["t2485"], "CORP 2G")
        self.assertEqual(t["t3650"], "CORP SUB5")
        self.assertEqual(t["t4900"], "CORP SUB5")
        self.assertEqual(t["t4920"], "CORP 5G")
        self.assertEqual(t["t5180"], "CORP 5G")
        self.assertEqual(t["t5885"], "CORP 5G")
        self.assertEqual(t["t6115"], "CORP 6G")
        self.assertEqual(t["t7115"], "CORP 6G")
        self.assertEqual(t["tNoRadio3650"], "CORP SUB5")
        self.assertEqual(t["tNoRadio6115"], "CORP 6G")
        self.assertEqual(t["tNegBinNoMhz"], "CORP 2G")
        self.assertEqual(t["tBoot2g"], "CORP 2G")
        self.assertEqual(t["tBoot5g"], "CORP 5G")
        self.assertEqual(t["tBootMhz6g"], "CORP 6G")

        # 2) hudScopeLoop skips out-of-span Wi-Fi (no false peaks/skirts/caps at bins 68, 72, 116)
        oos_emitters = [
            {"skey": "w:3650", "id": "SUB5-3650", "type": "WIFI BSS", "mhz": 3650, "sig": -38},
            {"skey": "w:4900", "id": "SUB5-4900", "type": "WIFI BSS", "mhz": 4900, "sig": -40},
            {"skey": "w:4920", "id": "PS-4920", "type": "WIFI BSS", "mhz": 4920, "sig": -42},
            {"skey": "w:6115", "id": "WIFI6E-6115", "type": "WIFI BSS", "mhz": 6115, "sig": -36},
            {"skey": "w:7115", "id": "WIFI6E-7115", "type": "WIFI BSS", "mhz": 7115, "sig": -39},
        ]
        res_hud = self._run_hud_scope_node(oos_emitters)
        self.assertEqual(res_hud["peakOrder"], [])
        self.assertEqual(res_hud["peakCaps"], [])
        for bin_idx in (68, 72, 116):
            self.assertLessEqual(res_hud["hudCur"][bin_idx], 3.31)
            self.assertLessEqual(res_hud["hudPk"][bin_idx], 3.31)

        # 3) updateHudScope surfaces OUT-OF-SPAN count in #scopeMeta and clears it when 0
        meta_script = (
            self.hud_plottable_src
            + "\n"
            + self.update_hud_scope_src
            + "\n"
            + """
            var HUD_CONS = [], HUD_WF_DIRTY = false, HUD_SLEEP_DIRTY = false, _hudScopeMeta = null;
            function isValidSig(s) { return typeof s === "number" && isFinite(s) && s !== 0 && s > -200; }
            function scheduleHudScope() {}
            function makeNode(tag) {
                var n = { tagName: tag, children: [], parentNode: null, nodeValue: "" };
                n.appendChild = function(ch) { ch.parentNode = n; n.children.push(ch); return ch; };
                n.removeChild = function(ch) { var idx = n.children.indexOf(ch); if (idx >= 0) { n.children.splice(idx, 1); ch.parentNode = null; } return ch; };
                Object.defineProperty(n, "firstChild", { get: function() { return n.children[0] || null; } });
                return n;
            }
            function textOf(n) {
                if (n.tagName === "#text") return n.nodeValue;
                var s = "";
                for (var i = 0; i < n.children.length; i++) s += textOf(n.children[i]);
                return s;
            }
            var smEl = makeNode("span");
            function $(id) { return id === "scopeMeta" ? smEl : null; }
            var document = {
                createElement: function(t) { return makeNode(t); },
                createTextNode: function(s) { var t = makeNode("#text"); t.nodeValue = String(s); return t; }
            };
            updateHudScope([
                { type: "WIFI BSS", mhz: 2437, sig: -50 },
                { type: "WIFI BSS", mhz: 3650, sig: -45 },
                { type: "WIFI BSS", mhz: 4900, sig: -48 },
                { type: "WIFI BSS", mhz: 4920, sig: -52 },
                { type: "WIFI BSS", mhz: 6115, sig: -42 },
                { type: "WIFI BSS", mhz: 7115, sig: -46 },
                { type: "WIFI BSS", mhz: null, sig: -55 }
            ]);
            var withOos = textOf(smEl);
            updateHudScope([
                { type: "WIFI BSS", mhz: 2437, sig: -50 },
                { type: "WIFI BSS", mhz: 5180, sig: -48 }
            ]);
            var withoutOos = textOf(smEl);
            console.log(JSON.stringify({ withOos: withOos, withoutOos: withoutOos }));
            """
        )
        meta_res = self._run_node(meta_script)
        self.assertIn("7 ACTIVE CARRIERS", meta_res["withOos"])
        self.assertIn("PEAK -42 dBm", meta_res["withOos"])
        self.assertIn("5 OUT-OF-SPAN", meta_res["withOos"])
        self.assertIn("2 ACTIVE CARRIERS", meta_res["withoutOos"])
        self.assertNotIn("OUT-OF-SPAN", meta_res["withoutOos"])

        # 4) loadBootData skips out-of-span Wi-Fi and stores mhz on in-span Wi-Fi entries
        boot_script = (
            self.load_boot_src
            + "\n"
            + """
            function isValidSig(s) { return typeof s === "number" && isFinite(s) && s !== 0 && s > -200; }
            function bandOf() { return "?"; }
            function bandFreq() { return null; }
            var EMIT = [], bootLoaded = true;
            loadBootData({
                state: { lte_cells: [] },
                wifi: [
                    { bssid: "aa:01", ssid: "SUB5-3650", rssi: -40, mhz: 3650 },
                    { bssid: "aa:02", ssid: "SUB5-4900", rssi: -41, mhz: 4900 },
                    { bssid: "aa:03", ssid: "PS-4920", rssi: -42, mhz: 4920 },
                    { bssid: "aa:04", ssid: "WIFI6E-6115", rssi: -38, mhz: 6115 },
                    { bssid: "aa:05", ssid: "WIFI6E-7115", rssi: -39, mhz: 7115 },
                    { bssid: "aa:06", ssid: "IN-2G", rssi: -45, mhz: 2437 },
                    { bssid: "aa:07", ssid: "IN-5G", rssi: -46, mhz: 5180 }
                ]
            });
            console.log(JSON.stringify(EMIT));
            """
        )
        boot_emit = self._run_node(boot_script)
        self.assertEqual(len(boot_emit), 2)
        self.assertEqual([e["lbl"] for e in boot_emit], ["IN-2G", "IN-5G"])
        self.assertEqual([e["mhz"] for e in boot_emit], [2437, 5180])
        self.assertEqual(boot_emit[0]["bin"], 48)
        self.assertEqual(boot_emit[1]["bin"], 74)

    def test_band_table_metadata_and_axis_labels(self):
        res = self._run_node("console.log(JSON.stringify({bins: SPEC_PROJ.BINS, bands: SPEC_PROJ.BANDS}));")
        self.assertEqual(res["bins"], 120)
        bands = res["bands"]
        self.assertEqual(len(bands), 3)

        self.assertEqual(bands[0]["radio"], "lte")
        self.assertEqual((bands[0]["divStart"], bands[0]["divEnd"]), (0, 30))
        self.assertEqual((bands[0]["padMin"], bands[0]["padMax"]), (2, 28))
        self.assertEqual((bands[0]["minMhz"], bands[0]["maxMhz"]), (700, 2690))
        self.assertEqual(bands[0]["label"], "BAND A · LTE 700-2690 MHz")
        self.assertEqual(bands[0]["compactLabel"], "LTE 700-2690")

        self.assertEqual(bands[1]["radio"], "wifi")
        self.assertEqual((bands[1]["divStart"], bands[1]["divEnd"]), (30, 70))
        self.assertEqual((bands[1]["padMin"], bands[1]["padMax"]), (32, 68))
        self.assertEqual((bands[1]["minMhz"], bands[1]["maxMhz"]), (2400, 2485))

        self.assertEqual(bands[2]["radio"], "wifi")
        self.assertEqual((bands[2]["divStart"], bands[2]["divEnd"]), (70, 120))
        self.assertEqual((bands[2]["padMin"], bands[2]["padMax"]), (72, 116))
        self.assertEqual((bands[2]["minMhz"], bands[2]["maxMhz"]), (5150, 5885))

    def test_lte_carriers_project_into_band_a_and_reach_bins_25_to_28(self):
        script = """
        var cases = [
            {name: "B12", mhz: 734},
            {name: "B2", mhz: 1960},
            {name: "B40_low", mhz: 2350},
            {name: "B40_high", mhz: 2390},
            {name: "B41_low", mhz: 2498},
            {name: "B41_mid", mhz: 2540},
            {name: "B41_high", mhz: 2595},
            {name: "B7", mhz: 2655}
        ];
        var out = {};
        for (var i = 0; i < cases.length; i++) {
            var c = cases[i];
            out[c.name] = {
                hud: hudMapBin(c.mhz, "LTE CELL"),
                boot: mapBin(c.mhz, "lte")
            };
        }
        var highBins = {};
        for (var f = 2380; f <= 2690; f += 5) {
            highBins[SPEC_PROJ.mapBin(f, "lte")] = true;
        }
        console.log(JSON.stringify({out: out, highBins: Object.keys(highBins).map(Number).sort(function(a,b){return a-b;})}));
        """
        res = self._run_node(script)
        for name, bins in res["out"].items():
            self.assertEqual(bins["hud"], bins["boot"], f"HUD/Boot mismatch for {name}")
            self.assertGreaterEqual(bins["hud"], 2, f"{name} below Band A padMin")
            self.assertLessEqual(bins["hud"], 28, f"{name} outside Band A padMax")
        for expected_bin in (25, 26, 27, 28):
            self.assertIn(expected_bin, res["highBins"], f"Band A bin {expected_bin} unreachable")

    def test_wifi_routing_and_frequency_fallback(self):
        script = """
        console.log(JSON.stringify({
            w24_hud: hudMapBin(2437, "WIFI BSS"),
            w24_boot: mapBin(2437, "wifi"),
            w5_hud: hudMapBin(5180, "WIFI BSS"),
            w5_boot: mapBin(5180, "wifi"),
            fb_lte: mapBin(1960),
            fb_24: mapBin(2437),
            fb_5: mapBin(5500)
        }));
        """
        res = self._run_node(script)
        self.assertEqual(res["w24_hud"], res["w24_boot"])
        self.assertTrue(32 <= res["w24_hud"] <= 68)
        self.assertEqual(res["w5_hud"], res["w5_boot"])
        self.assertTrue(72 <= res["w5_hud"] <= 116)
        self.assertTrue(2 <= res["fb_lte"] <= 28)
        self.assertTrue(32 <= res["fb_24"] <= 68)
        self.assertTrue(72 <= res["fb_5"] <= 116)

    def test_inverse_cursor_round_trip_within_half_bin_and_margin_clamping(self):
        script = """
        var maxErr = {A: 0, B: 0, C: 0};
        var f, b, inv, err;
        for (f = 700; f <= 2690; f += 5) {
            b = SPEC_PROJ.mapBin(f, "lte");
            inv = SPEC_PROJ.binToMhz(b);
            err = Math.abs(inv - f);
            if (err > maxErr.A) maxErr.A = err;
        }
        for (f = 2400; f <= 2485; f += 1) {
            b = SPEC_PROJ.mapBin(f, "wifi");
            inv = SPEC_PROJ.binToMhz(b);
            err = Math.abs(inv - f);
            if (err > maxErr.B) maxErr.B = err;
        }
        for (f = 5150; f <= 5885; f += 5) {
            b = SPEC_PROJ.mapBin(f, "wifi");
            inv = SPEC_PROJ.binToMhz(b);
            err = Math.abs(inv - f);
            if (err > maxErr.C) maxErr.C = err;
        }
        var margins = {
            b0: SPEC_PROJ.binToMhz(0),
            b1: SPEC_PROJ.binToMhz(1),
            b2: SPEC_PROJ.binToMhz(2),
            b28: SPEC_PROJ.binToMhz(28),
            b29: SPEC_PROJ.binToMhz(29),
            b30: SPEC_PROJ.binToMhz(30),
            b31: SPEC_PROJ.binToMhz(31),
            b32: SPEC_PROJ.binToMhz(32),
            b68: SPEC_PROJ.binToMhz(68),
            b69: SPEC_PROJ.binToMhz(69),
            b70: SPEC_PROJ.binToMhz(70),
            b71: SPEC_PROJ.binToMhz(71),
            b72: SPEC_PROJ.binToMhz(72),
            b116: SPEC_PROJ.binToMhz(116),
            b117: SPEC_PROJ.binToMhz(117),
            b119: SPEC_PROJ.binToMhz(119)
        };
        console.log(JSON.stringify({maxErr: maxErr, margins: margins}));
        """
        res = self._run_node(script)
        self.assertLessEqual(res["maxErr"]["A"], 0.5 * (1990.0 / 26.0) + 1e-9)
        self.assertLessEqual(res["maxErr"]["B"], 0.5 * (85.0 / 36.0) + 1e-9)
        self.assertLessEqual(res["maxErr"]["C"], 0.5 * (735.0 / 44.0) + 1e-9)

        m = res["margins"]
        self.assertEqual(m["b0"], 700)
        self.assertEqual(m["b1"], 700)
        self.assertEqual(m["b2"], 700)
        self.assertEqual(m["b28"], 2690)
        self.assertEqual(m["b29"], 2690)
        self.assertEqual(m["b30"], 2400)
        self.assertEqual(m["b31"], 2400)
        self.assertEqual(m["b32"], 2400)
        self.assertEqual(m["b68"], 2485)
        self.assertEqual(m["b69"], 2485)
        self.assertEqual(m["b70"], 5150)
        self.assertEqual(m["b71"], 5150)
        self.assertEqual(m["b72"], 5150)
        self.assertEqual(m["b116"], 5885)
        self.assertEqual(m["b117"], 5885)
        self.assertEqual(m["b119"], 5885)

    def test_callout_tag_deduplication_is_radio_aware(self):
        script = """
        console.log(JSON.stringify({
            nonDup: SPEC_PROJ.calloutTag("PCI 401", false, {radio: "LTE CELL", mhz: 2655, freq: "B7 2655.0/2590.0 MHz"}),
            lteHudWithFreq: SPEC_PROJ.calloutTag("PCI 401", true, {radio: "LTE CELL", mhz: 2655, bin: 28, freq: "B7 2655.0/2590.0 MHz"}),
            lteHudNoBand: SPEC_PROJ.calloutTag("PCI 401", true, {radio: "LTE CELL", mhz: 2498, bin: 25, freq: "? / 39650"}),
            lteBootByBin: SPEC_PROJ.calloutTag("LTE PCI 401", true, {bin: 27}),
            wifi24Hud: SPEC_PROJ.calloutTag("CORP-AP", true, {radio: "WIFI BSS", mhz: 2437, bin: 48}),
            wifi5Hud: SPEC_PROJ.calloutTag("CORP-AP", true, {radio: "WIFI BSS", mhz: 5180, bin: 74}),
            wifi24Boot: SPEC_PROJ.calloutTag("CORP-AP", true, {bin: 48}),
            wifi5Boot: SPEC_PROJ.calloutTag("CORP-AP", true, {bin: 74})
        }));
        """
        res = self._run_node(script)
        self.assertEqual(res["nonDup"], "PCI 401")
        self.assertEqual(res["lteHudWithFreq"], "PCI 401 B7")
        self.assertEqual(res["lteHudNoBand"], "PCI 401 LTE")
        self.assertEqual(res["lteBootByBin"], "LTE PCI 401 LTE")
        self.assertNotIn("2G", res["lteHudWithFreq"])
        self.assertNotIn("5G", res["lteHudWithFreq"])
        self.assertNotIn("2G", res["lteHudNoBand"])
        self.assertNotIn("5G", res["lteHudNoBand"])
        self.assertNotIn("2G", res["lteBootByBin"])
        self.assertNotIn("5G", res["lteBootByBin"])
        self.assertEqual(res["wifi24Hud"], "CORP-AP 2G")
        self.assertEqual(res["wifi5Hud"], "CORP-AP 5G")
        self.assertEqual(res["wifi24Boot"], "CORP-AP 2G")
        self.assertEqual(res["wifi5Boot"], "CORP-AP 5G")

    def _run_hud_scope_node(self, emitters, watch_keys=None, hover_key=None):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        watch_map = {k: True for k in (watch_keys or [])}
        harness = f"""
        var VIEW = "hud";
        var HUD_FRM = 0, HUD_LAST_TS = 0, HUD_RIDGE_ACC = 0, HUD_RAF = 0;
        var HUD_BINS = 120, HUD_WF = null, HUD_WF_TS = 0;
        var HUD_CUR = new Array(120), HUD_PK = new Array(120);
        var HUD_RX = new Array(120), HUD_RY = new Array(120);
        for (var _i = 0; _i < 120; _i++) {{ HUD_CUR[_i] = 0; HUD_PK[_i] = 0; }}
        var HUD_R = [], HUD_SLICES = 8, HUD_RIDGE_STEP_MS = 120;
        var HUD_TIER_STROKE = ["#2dccd3", "#2dccd3"];
        var HUD_HAS_PATH2D = false;
        var HUD_SCOPE_PLOT = {{ W: 1818, H: 404, SH: 332, pL: 56, pR: 1800, baseNear: 304, baseFar: 74, peakH: 236, pIn: 84 }};
        var TM = {{ on: false, play: false }};
        var IS_CACHED = false;
        var lastMsg = Date.now();
        var A11Y = {{ DASH_WATCH: [4, 2], DASH_SOLID: [] }};
        var HUD_CONS = {json.dumps(emitters)};
        var WATCH = {json.dumps(watch_map)};
        var HUD_HOVER = {json.dumps(hover_key)};
        var HUD_PEAKS = [];
        var recordedBoxes = [];
        var recordedTexts = [];
        var recordedPeakCaps = [];
        function makeCtx(capture) {{
            return {{
                fillStyle: "",
                strokeStyle: "",
                lineWidth: 1,
                font: "",
                save: function() {{}},
                restore: function() {{}},
                beginPath: function() {{}},
                closePath: function() {{}},
                moveTo: function() {{}},
                lineTo: function() {{}},
                rect: function() {{}},
                clip: function() {{}},
                stroke: function() {{}},
                fill: function() {{}},
                strokeRect: function() {{}},
                drawImage: function() {{}},
                setLineDash: function() {{}},
                fillRect: function(x, y, w, h) {{
                    var fl = String(this.fillStyle).toLowerCase();
                    if (capture && h === 28 && w >= 48 && w <= 160 && (fl === "#e21b79" || fl === "#0a101d")) {{
                        recordedBoxes.push({{
                            x: x, y: y, w: w, h: h,
                            hot: (fl === "#e21b79")
                        }});
                    }}
                    if (capture && w === 4 && h === 2 && this.fillStyle === "rgba(255,255,255,0.88)") {{
                        var pL = HUD_SCOPE_PLOT.pL, pW = HUD_SCOPE_PLOT.pR - HUD_SCOPE_PLOT.pL;
                        recordedPeakCaps.push(Math.round(((x + 2 - pL) / pW) * (HUD_BINS - 1)));
                    }}
                }},
                fillText: function(txt, x, y) {{
                    if (capture) {{
                        recordedTexts.push({{ text: String(txt), x: x, y: y }});
                    }}
                }}
            }};
        }}
        var scopeCanvas = {{ width: 1818, height: 404, getContext: function() {{ return makeCtx(true); }} }};
        function $(id) {{ return id === "hudScopeC" ? scopeCanvas : null; }}
        var document = {{
            createElement: function() {{
                return {{ width: 0, height: 0, getContext: function() {{ return makeCtx(false); }} }};
            }}
        }};
        function requestAnimationFrame() {{ return 1; }}
        {self.hud_loop_src}
        hudScopeLoop();
        var lockTexts = [];
        for (var _t = 0; _t < recordedTexts.length; _t++) {{
            if (recordedTexts[_t].text.indexOf("[LOCK] ") === 0) {{
                lockTexts.push(recordedTexts[_t]);
            }}
        }}
        var peakOrder = [];
        for (var _p = 0; _p < HUD_PEAKS.length; _p++) {{
            peakOrder.push({{ skey: HUD_PEAKS[_p].c.skey, sig: HUD_PEAKS[_p].sig, hot: HUD_PEAKS[_p].hot }});
        }}
        console.log(JSON.stringify({{
            boxes: recordedBoxes,
            lockTexts: lockTexts,
            texts: recordedTexts,
            peakOrder: peakOrder,
            hudCur: HUD_CUR,
            hudPk: HUD_PK,
            peakCaps: recordedPeakCaps
        }}));
        """
        return self._run_node(harness)

    @staticmethod
    def _boxes_overlap_2d(a, b):
        return (
            a["x"] < b["x"] + b["w"]
            and a["x"] + a["w"] > b["x"]
            and a["y"] < b["y"] + b["h"]
            and a["y"] + a["h"] > b["y"]
        )

    def test_hud_rank8_watch_and_hover_render_lock_callouts_and_keep_peak_order(self):
        emitters = [
            {"skey": f"wifi:0{i}", "id": f"AP-{i:02d}", "type": "WIFI BSS", "mhz": 2412 + (i % 5) * 15 if i < 5 else 5180 + (i - 5) * 120, "sig": -40 - i * 5}
            for i in range(10)
        ]

        # Rank 8 (index 7, sig -75) watched
        res_watch = self._run_hud_scope_node(emitters, watch_keys=["wifi:07"], hover_key=None)
        lock_labels = [t["text"] for t in res_watch["lockTexts"]]
        self.assertIn("[LOCK] AP-07", lock_labels)
        self.assertLessEqual(len(res_watch["boxes"]), 6)
        sigs = [p["sig"] for p in res_watch["peakOrder"]]
        self.assertEqual(sigs, sorted(sigs, reverse=True))
        self.assertEqual(res_watch["peakOrder"][7]["skey"], "wifi:07")

        # Rank 8 (index 7, sig -75) hovered
        res_hover = self._run_hud_scope_node(emitters, watch_keys=[], hover_key="wifi:07")
        hover_labels = [t["text"] for t in res_hover["lockTexts"]]
        self.assertIn("[LOCK] AP-07", hover_labels)
        self.assertLessEqual(len(res_hover["boxes"]), 6)
        sigs_h = [p["sig"] for p in res_hover["peakOrder"]]
        self.assertEqual(sigs_h, sorted(sigs_h, reverse=True))
        self.assertEqual(res_hover["peakOrder"][7]["skey"], "wifi:07")

    def test_hud_hover_prioritized_over_six_watched_peaks(self):
        emitters = [
            {"skey": f"wifi:0{i}", "id": f"AP-{i:02d}", "type": "WIFI BSS", "mhz": 2412 + (i % 5) * 15 if i < 5 else 5180 + (i - 5) * 120, "sig": -38 - i * 4}
            for i in range(10)
        ]
        watched = [f"wifi:0{i}" for i in range(6)]
        res = self._run_hud_scope_node(emitters, watch_keys=watched, hover_key="wifi:08")
        lock_labels = [t["text"] for t in res["lockTexts"]]
        self.assertEqual(len(lock_labels), 6)
        self.assertEqual(lock_labels[0], "[LOCK] AP-08")
        for idx in range(5):
            self.assertIn(f"[LOCK] AP-0{idx}", lock_labels)
        self.assertNotIn("[LOCK] AP-05", lock_labels)
        sigs = [p["sig"] for p in res["peakOrder"]]
        self.assertEqual(sigs, sorted(sigs, reverse=True))

    def test_hud_hot_callouts_use_altflip_and_lane_stepping_without_overlap(self):
        # Two adjacent hot peaks where altFlip clears -> separates horizontally at ty=34
        pair = [
            {"skey": "wifi:a", "id": "HOT-A", "type": "WIFI BSS", "mhz": 2437, "sig": -42},
            {"skey": "wifi:b", "id": "HOT-B", "type": "WIFI BSS", "mhz": 2435, "sig": -45},
        ]
        res_pair = self._run_hud_scope_node(pair, watch_keys=["wifi:a", "wifi:b"])
        hot_boxes = [b for b in res_pair["boxes"] if b["hot"]]
        self.assertEqual(len(hot_boxes), 2)
        self.assertEqual(hot_boxes[0]["y"], 34)
        self.assertEqual(hot_boxes[1]["y"], 34)
        self.assertLess(hot_boxes[1]["x"], hot_boxes[0]["x"])
        self.assertFalse(
            self._boxes_overlap_2d(hot_boxes[0], hot_boxes[1]),
            f"Adjacent [LOCK] boxes overlapped after altFlip: {hot_boxes}",
        )

        # Right-adjacent hot peak whose altFlip still clips the 6px margin -> steps to ty=70
        right_pair = [
            {"skey": "wifi:ra", "id": "HOT-RA", "type": "WIFI BSS", "mhz": 2437, "sig": -42},
            {"skey": "wifi:rb", "id": "HOT-RB", "type": "WIFI BSS", "mhz": 2440, "sig": -45},
        ]
        res_rpair = self._run_hud_scope_node(right_pair, watch_keys=["wifi:ra", "wifi:rb"])
        r_boxes = [b for b in res_rpair["boxes"] if b["hot"]]
        self.assertEqual(len(r_boxes), 2)
        self.assertEqual([b["y"] for b in r_boxes], [34, 70])
        self.assertFalse(self._boxes_overlap_2d(r_boxes[0], r_boxes[1]))

        # Four clustered hot peaks at the same frequency -> altFlip + 36px vertical lanes
        cluster = [
            {"skey": f"wifi:c{i}", "id": f"CLUST-{i}", "type": "WIFI BSS", "mhz": 2437, "sig": -40 - i * 2}
            for i in range(4)
        ]
        res_cluster = self._run_hud_scope_node(
            cluster, watch_keys=[f"wifi:c{i}" for i in range(4)]
        )
        c_boxes = [b for b in res_cluster["boxes"] if b["hot"]]
        self.assertEqual(len(c_boxes), 4)
        for i in range(len(c_boxes)):
            self.assertLess(c_boxes[i]["y"] + c_boxes[i]["h"], 332)
            for j in range(i + 1, len(c_boxes)):
                self.assertFalse(
                    self._boxes_overlap_2d(c_boxes[i], c_boxes[j]),
                    f"Clustered [LOCK] boxes {i} and {j} overlapped: {c_boxes[i]} vs {c_boxes[j]}",
                )
        ys = sorted(set(b["y"] for b in c_boxes))
        self.assertIn(34, ys)
        self.assertIn(70, ys)

        # Three adjacent hot peaks pinned at far-left edge (700 MHz LTE) where altFlip clamps to same x
        edge_cluster = [
            {"skey": f"lte:e{i}", "id": f"PCI-{100 + i}", "type": "LTE CELL", "mhz": 700, "sig": -50 - i * 3}
            for i in range(3)
        ]
        res_edge = self._run_hud_scope_node(
            edge_cluster, watch_keys=[f"lte:e{i}" for i in range(3)]
        )
        e_boxes = [b for b in res_edge["boxes"] if b["hot"]]
        self.assertEqual(len(e_boxes), 3)
        self.assertEqual([b["y"] for b in e_boxes], [34, 70, 106])
        for i in range(len(e_boxes)):
            self.assertLess(e_boxes[i]["y"] + e_boxes[i]["h"], 332)
            for j in range(i + 1, len(e_boxes)):
                self.assertFalse(self._boxes_overlap_2d(e_boxes[i], e_boxes[j]))

    def _run_boot_tick_node(self, emitters, elapsed_sec=2.0, ticks=40):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")
        harness = f"""
        var BINS = 120;
        var EMIT = {json.dumps(emitters)};
        var binArmed = new Array(BINS), binVal = new Array(BINS), binVel = new Array(BINS), binPeak = new Array(BINS);
        for (var _b = 0; _b < BINS; _b++) {{ binArmed[_b] = 0; binVal[_b] = 0; binVel[_b] = 0; binPeak[_b] = 0; }}
        var HIST_R = [], HIST_SLICES = 8;
        var bTier = [0.9, 0.7, 0.5, 0.3];
        var bTierStroke = ["#2dccd3", "#2dccd3", "#2dccd3", "#2dccd3"];
        var hasPath2D = false;
        var bootRX = new Array(BINS), bootRY = new Array(BINS);
        var W = 1440, H = 900, pL = 64, pR = 1376, pTop = 200, pBot = 780;
        var baseFar0 = 260, baseNear0 = 740, peakH0 = 320;
        var hudL = pL, hudR = pR, hudBaseFar = baseFar0, hudBaseNear = baseNear0, hudPeakH = peakH0, hudPIn = 84;
        var scaleX = 1, scaleY = 1, morphing = false, morphStart = 0, BOOT_RAF = 0;
        var clk = null, frame = 0;
        var origNow = Date.now;
        var t0 = 1000000;
        var fakeNow = t0 + Math.round({elapsed_sec} * 1000);
        Date.now = function() {{ return fakeNow; }};
        function easeOut4(u) {{ u = Math.max(0, Math.min(1, u)); return 1 - Math.pow(1 - u, 4); }}
        function easeOut3(u) {{ u = Math.max(0, Math.min(1, u)); return 1 - Math.pow(1 - u, 3); }}
        function drawBootBandLabel() {{}}
        var recordedPeakCaps = [];
        var cv = {{ width: W, height: H }};
        var x = {{
            fillStyle: "", strokeStyle: "", lineWidth: 1, font: "",
            setTransform: function() {{}}, clearRect: function() {{}},
            save: function() {{}}, restore: function() {{}},
            beginPath: function() {{}}, closePath: function() {{}},
            moveTo: function() {{}}, lineTo: function() {{}},
            rect: function() {{}}, clip: function() {{}},
            stroke: function() {{}}, fill: function() {{}},
            strokeRect: function() {{}}, fillText: function() {{}},
            measureText: function(s) {{ return {{ width: String(s || "").length * 6 }}; }},
            fillRect: function(rx, ry, rw, rh) {{
                if (rw === 4 && rh === 2 && this.fillStyle === "rgba(255,255,255,0.88)") {{
                    var pW = pR - pL;
                    recordedPeakCaps.push(Math.round(((rx + 2 - pL) / pW) * (BINS - 1)));
                }}
            }}
        }};
        function requestAnimationFrame() {{ return 1; }}
        {self.draw_boot_band_label_src}
        {self.boot_tick_src}
        for (var _tk = 0; _tk < {int(ticks)}; _tk++) {{
            recordedPeakCaps = [];
            tick();
            fakeNow += 16;
        }}
        Date.now = origNow;
        console.log(JSON.stringify({{
            binArmed: binArmed,
            binVal: binVal,
            binPeak: binPeak,
            peakCaps: recordedPeakCaps
        }}));
        """
        return self._run_node(harness)

    def test_hud_skirts_clamped_to_band_dividers_and_interior_intact(self):
        noise_ceiling = 3.31
        edge_cases = [
            ("2680 MHz LTE", {"skey": "lte:2680", "id": "PCI-7", "type": "LTE CELL", "mhz": 2680, "sig": -40}, 0, 30, 28),
            ("2484 MHz Wi-Fi", {"skey": "wifi:2484", "id": "CH14-AP", "type": "WIFI BSS", "mhz": 2484, "sig": -40}, 30, 70, 68),
            ("5160 MHz Wi-Fi", {"skey": "wifi:5160", "id": "UNII-5160", "type": "WIFI BSS", "mhz": 5160, "sig": -40}, 70, 120, 73),
            ("5180 MHz Wi-Fi", {"skey": "wifi:5180", "id": "UNII-5180", "type": "WIFI BSS", "mhz": 5180, "sig": -40}, 70, 120, 74),
        ]
        for label, emitter, div_start, div_end, expected_bin in edge_cases:
            res = self._run_hud_scope_node([emitter])
            cur = res["hudCur"]
            pk = res["hudPk"]
            self.assertAlmostEqual(cur[expected_bin], 70.0, places=3, msg=f"{label} peak bin mismatch")
            for b in range(120):
                if b < div_start or b >= div_end:
                    self.assertLessEqual(
                        cur[b], noise_ceiling,
                        f"{label} leaked HUD_CUR={cur[b]} into adjacent band bin {b}",
                    )
                    self.assertLessEqual(
                        pk[b], 14.0,
                        f"{label} triggered phantom HUD_PK={pk[b]} > 14 at bin {b}",
                    )
            for cap_bin in res["peakCaps"]:
                self.assertTrue(
                    div_start <= cap_bin < div_end,
                    f"{label} drew phantom peak-hold cap outside [{div_start}, {div_end}) at bin {cap_bin}",
                )

        # Interior emitters keep full symmetric dk=-5..5 Gaussian skirts
        interior_cases = [
            ("1960 MHz LTE", {"skey": "lte:1960", "id": "PCI-2", "type": "LTE CELL", "mhz": 1960, "sig": -40}),
            ("2437 MHz Wi-Fi", {"skey": "wifi:2437", "id": "CH6-AP", "type": "WIFI BSS", "mhz": 2437, "sig": -40}),
            ("5500 MHz Wi-Fi", {"skey": "wifi:5500", "id": "CH100-AP", "type": "WIFI BSS", "mhz": 5500, "sig": -40}),
        ]
        import math
        for label, emitter in interior_cases:
            res = self._run_hud_scope_node([emitter])
            bn = self._run_node(
                f"console.log(JSON.stringify(hudMapBin({emitter['mhz']}, {json.dumps(emitter['type'])})));"
            )
            cur = res["hudCur"]
            for dk in range(-5, 6):
                expected = 70.0 * math.exp(-(dk * dk) / 5.2)
                if expected > noise_ceiling:
                    self.assertAlmostEqual(
                        cur[bn + dk], expected, places=3,
                        msg=f"{label} interior skirt altered at dk={dk}",
                    )
            self.assertAlmostEqual(cur[bn - 2], cur[bn + 2], places=3, msg=f"{label} skirt asymmetric")

    def test_boot_tick_skirts_clamped_to_band_dividers_and_preserves_arming(self):
        noise_ceiling = 4.5  # thermal noise <= 3.3 with minor spring overshoot
        edge_cases = [
            ("2680 MHz LTE", {"bin": 28, "amp": 70, "sig": -40, "lbl": "LTE PCI 7"}, 0, 30),
            ("2484 MHz Wi-Fi", {"bin": 68, "amp": 70, "sig": -40, "lbl": "CH14-AP"}, 30, 70),
            ("5160 MHz Wi-Fi", {"bin": 73, "amp": 70, "sig": -40, "lbl": "UNII-5160"}, 70, 120),
            ("5180 MHz Wi-Fi", {"bin": 74, "amp": 70, "sig": -40, "lbl": "UNII-5180"}, 70, 120),
        ]
        for label, em, div_start, div_end in edge_cases:
            res = self._run_boot_tick_node([em], elapsed_sec=2.0, ticks=40)
            self.assertGreater(res["binPeak"][em["bin"]], 50.0, f"{label} peak bin did not rise")
            for b in range(120):
                if b < div_start or b >= div_end:
                    self.assertLessEqual(
                        res["binVal"][b], noise_ceiling,
                        f"{label} leaked boot binVal={res['binVal'][b]} into adjacent band bin {b}",
                    )
                    self.assertLessEqual(
                        res["binPeak"][b], 14.0,
                        f"{label} triggered phantom boot binPeak={res['binPeak'][b]} > 14 at bin {b}",
                    )
            for cap_bin in res["peakCaps"]:
                self.assertTrue(
                    div_start <= cap_bin < div_end,
                    f"{label} drew phantom boot peak-hold cap outside [{div_start}, {div_end}) at bin {cap_bin}",
                )

        # Interior emitter preserves full symmetric skirt in boot tick
        import math
        res_int = self._run_boot_tick_node(
            [{"bin": 48, "amp": 70, "sig": -40, "lbl": "CH6-AP"}], elapsed_sec=2.0, ticks=60
        )
        for dk in range(-3, 4):
            expected = 70.0 * math.exp(-(dk * dk) / 5.2)
            self.assertAlmostEqual(
                res_int["binVal"][48 + dk], expected, delta=1.5,
                msg=f"Interior boot skirt altered at dk={dk}",
            )
        self.assertAlmostEqual(res_int["binVal"][46], res_int["binVal"][50], delta=1.0)

        # Progressive sweep gating: at t=0.60s (mid initial sweep), high bins stay unarmed and zero
        res_sweep = self._run_boot_tick_node(
            [{"bin": 93, "amp": 70, "sig": -40, "lbl": "UNII-MID"}], elapsed_sec=0.60, ticks=5
        )
        self.assertEqual(res_sweep["binArmed"][93], 0)
        self.assertEqual(res_sweep["binVal"][93], 0)
        self.assertEqual(res_sweep["binPeak"][93], 0)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestSpectrumProjectionBrowser(unittest.TestCase):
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

    def test_boot_and_hud_plot_high_band_lte_in_band_a_with_accurate_labels(self):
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
                "wifi_networks": 2,
                "lte_cells": [
                    {"pci": 401, "earfcn": 2250, "rsrp": -62, "t": now_ts},  # B12 ~724 MHz
                    {"pci": 401, "earfcn": 2100, "rsrp": -64, "t": now_ts},  # B7 2630 MHz (duplicate PCI)
                ],
            },
            "watchdog": {},
            "wifi": [
                {"bssid": "aa:bb:cc:dd:ee:01", "ssid": "CORP-AP", "rssi": -46, "mhz": 2437, "chan": 6, "first": now_ts - 60, "last": now_ts},
                {"bssid": "aa:bb:cc:dd:ee:02", "ssid": "CORP-AP", "rssi": -50, "mhz": 5180, "chan": 36, "first": now_ts - 60, "last": now_ts},
            ],
            "ring": ["ring_001.bin"],
            "mib": None,
            "paging": None,
            "phy": None,
            "ha_ts": None,
            "cells_n": 2,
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
                window.__bootCanvasTexts = [];
                window.__hudCanvasTexts = [];
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(text) {
                    if (this.canvas && this.canvas.id === 'bootCanvas') {
                        window.__bootCanvasTexts.push(String(text));
                    } else if (this.canvas && (this.canvas.id === 'hudScopeC' || (window.HUD_BG && this.canvas === window.HUD_BG))) {
                        window.__hudCanvasTexts.push(String(text));
                    }
                    return origFillText.apply(this, arguments);
                };
            })();
            """
        )

        try:
            page.goto(self.base_url, wait_until="load")
            page.wait_for_timeout(1800)
            boot_texts = page.evaluate("Array.from(new Set(window.__bootCanvasTexts))")
            self.assertIn("BAND A · LTE 700-2690 MHz", boot_texts)
            for txt in boot_texts:
                if "LTE PCI" in txt:
                    self.assertNotIn(" 2G", txt)
                    self.assertNotIn(" 5G", txt)

            # Enter HUD view and verify HUD_PEAKS + HUD canvas texts
            page.click("#enterB")
            page.wait_for_timeout(900)
            hud_info = page.evaluate(
                """
                (function() {
                    if (typeof hudScopeLoop === 'function') hudScopeLoop();
                    var ltePeaks = (window.HUD_PEAKS || []).filter(function(p) {
                        return p.c && p.c.type === 'LTE CELL';
                    }).map(function(p) {
                        return {id: p.c.id, mhz: p.c.mhz, bn: p.bn};
                    });
                    return {
                        texts: Array.from(new Set(window.__hudCanvasTexts || [])),
                        ltePeaks: ltePeaks
                    };
                })()
                """
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertIn("BAND A · LTE 700-2690 MHz", hud_info["texts"])
            self.assertEqual(len(hud_info["ltePeaks"]), 2)
            for pk in hud_info["ltePeaks"]:
                self.assertGreaterEqual(pk["bn"], 2)
                self.assertLessEqual(pk["bn"], 28)
            for txt in hud_info["texts"]:
                if txt.startswith("PCI "):
                    self.assertNotIn(" 2G", txt)
                    self.assertNotIn(" 5G", txt)

            # Verify rank 8 hot callout priority, adjacent [LOCK] collision avoidance,
            # and HUD_PEAKS signal-descending order in live browser canvas
            hot_info = page.evaluate(
                """
                (function() {
                    var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                    var origFillText = CanvasRenderingContext2D.prototype.fillText;
                    var boxes = [];
                    var locks = [];
                    CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                        var fl = String(this.fillStyle).toLowerCase();
                        if (this.canvas && this.canvas.id === 'hudScopeC' && h === 28 && w >= 48 && w <= 160 && (fl === '#e21b79' || fl === '#0a101d')) {
                            boxes.push({x: x, y: y, w: w, h: h, hot: (fl === '#e21b79')});
                        }
                        return origFillRect.apply(this, arguments);
                    };
                    CanvasRenderingContext2D.prototype.fillText = function(txt, x, y) {
                        if (this.canvas && this.canvas.id === 'hudScopeC' && String(txt).indexOf('[LOCK] ') === 0) {
                            locks.push(String(txt));
                        }
                        return origFillText.apply(this, arguments);
                    };
                    try {
                        var savedCons = window.HUD_CONS;
                        var savedWatch = window.WATCH;
                        var savedHover = window.HUD_HOVER;
                        window.HUD_CONS = [
                            {skey: 'wifi:1', id: 'SIG-01', type: 'WIFI BSS', mhz: 2412, sig: -40},
                            {skey: 'wifi:2', id: 'SIG-02', type: 'WIFI BSS', mhz: 2437, sig: -44},
                            {skey: 'wifi:3', id: 'SIG-03', type: 'WIFI BSS', mhz: 2440, sig: -48},
                            {skey: 'wifi:4', id: 'SIG-04', type: 'WIFI BSS', mhz: 2462, sig: -52},
                            {skey: 'wifi:5', id: 'SIG-05', type: 'WIFI BSS', mhz: 5180, sig: -56},
                            {skey: 'wifi:6', id: 'SIG-06', type: 'WIFI BSS', mhz: 5320, sig: -60},
                            {skey: 'wifi:7', id: 'SIG-07', type: 'WIFI BSS', mhz: 5500, sig: -64},
                            {skey: 'wifi:8', id: 'WEAK-8', type: 'WIFI BSS', mhz: 5745, sig: -72}
                        ];
                        window.WATCH = {'wifi:2': 1, 'wifi:3': 1};
                        window.HUD_HOVER = 'wifi:8';
                        window.hudScopeLoop();
                        var peakSigs = (window.HUD_PEAKS || []).map(function(p) { return p.sig; });
                        window.HUD_CONS = savedCons;
                        window.WATCH = savedWatch;
                        window.HUD_HOVER = savedHover;
                        return {boxes: boxes, locks: locks, peakSigs: peakSigs};
                    } finally {
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                        CanvasRenderingContext2D.prototype.fillText = origFillText;
                    }
                })()
                """
            )
            self.assertIn("[LOCK] WEAK-8", hot_info["locks"])
            self.assertIn("[LOCK] SIG-02", hot_info["locks"])
            self.assertIn("[LOCK] SIG-03", hot_info["locks"])
            self.assertEqual(hot_info["peakSigs"], sorted(hot_info["peakSigs"], reverse=True))
            hot_boxes = [b for b in hot_info["boxes"] if b["hot"]]
            self.assertEqual(len(hot_boxes), 3)
            for i in range(len(hot_boxes)):
                self.assertLess(hot_boxes[i]["y"] + hot_boxes[i]["h"], 332)
                for j in range(i + 1, len(hot_boxes)):
                    a, b = hot_boxes[i], hot_boxes[j]
                    overlaps = (
                        a["x"] < b["x"] + b["w"]
                        and a["x"] + a["w"] > b["x"]
                        and a["y"] < b["y"] + b["h"]
                        and a["y"] + a["h"] > b["y"]
                    )
                    self.assertFalse(overlaps, f"Browser [LOCK] boxes overlapped: {a} vs {b}")
        finally:
            ctx.close()

    def test_browser_boot_and_hud_clamp_edge_skirts_without_phantom_caps(self):
        ctx = self.browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))

        now_ts = int(time.time())
        field_data = _make_field_payload()
        # Boot splash with a single strong Band B edge emitter (2484 MHz -> bin 68)
        stage2_data = {
            "state": {
                "wifi": "LIVE",
                "lte": "LIVE",
                "ble": "STANDBY",
                "gnss": "LIVE",
                "rtl_sdr": "STANDBY",
                "sdcard": "LIVE",
                "wifi_networks": 1,
                "lte_cells": [],
            },
            "watchdog": {},
            "wifi": [
                {"bssid": "aa:bb:cc:dd:ee:14", "ssid": "EDGE-2484", "rssi": -40, "mhz": 2484, "chan": 14, "first": now_ts - 60, "last": now_ts},
            ],
            "ring": ["ring_001.bin"],
            "mib": None,
            "paging": None,
            "phy": None,
            "ha_ts": None,
            "cells_n": 0,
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
                window.__bootPeakCapBins = [];
                var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                    if (this.canvas && this.canvas.id === 'bootCanvas' && w === 4 && h === 2 && window.__bootGeom) {
                        var g = window.__bootGeom;
                        var pW = g.pR - g.pL;
                        if (pW > 0) {
                            window.__bootPeakCapBins.push(Math.round(((x + 2 - g.pL) / pW) * 119));
                        }
                    }
                    return origFillRect.apply(this, arguments);
                };
            })();
            """
        )

        try:
            page.goto(self.base_url, wait_until="load")
            page.wait_for_timeout(1900)
            boot_caps = page.evaluate("Array.from(new Set(window.__bootPeakCapBins || []))")
            self.assertTrue(len(boot_caps) > 0, "Expected boot peak-hold caps for 2484 MHz Wi-Fi")
            for cap_bin in boot_caps:
                self.assertTrue(
                    30 <= cap_bin < 70,
                    f"Boot splash drew phantom peak-hold cap outside Band B [30, 70) at bin {cap_bin}",
                )

            # Enter HUD view and verify edge + interior emitters in live browser hudScopeLoop
            page.click("#enterB")
            page.wait_for_timeout(800)
            hud_results = page.evaluate(
                """
                (function() {
                    var origFillRect = CanvasRenderingContext2D.prototype.fillRect;
                    var capBins = [];
                    CanvasRenderingContext2D.prototype.fillRect = function(x, y, w, h) {
                        if (this.canvas && this.canvas.id === 'hudScopeC' && w === 4 && h === 2) {
                            var pL = window.HUD_SCOPE_PLOT.pL;
                            var pW = window.HUD_SCOPE_PLOT.pR - pL;
                            capBins.push(Math.round(((x + 2 - pL) / pW) * (window.HUD_BINS - 1)));
                        }
                        return origFillRect.apply(this, arguments);
                    };
                    var savedCons = window.HUD_CONS;
                    try {
                        var scenarios = [
                            {name: 'lte2680', em: {skey: 'l:2680', id: 'PCI-7', type: 'LTE CELL', mhz: 2680, sig: -40}, divStart: 0, divEnd: 30},
                            {name: 'wifi2484', em: {skey: 'w:2484', id: 'CH14', type: 'WIFI BSS', mhz: 2484, sig: -40}, divStart: 30, divEnd: 70},
                            {name: 'wifi5160', em: {skey: 'w:5160', id: 'U5160', type: 'WIFI BSS', mhz: 5160, sig: -40}, divStart: 70, divEnd: 120},
                            {name: 'wifi5180', em: {skey: 'w:5180', id: 'U5180', type: 'WIFI BSS', mhz: 5180, sig: -40}, divStart: 70, divEnd: 120},
                            {name: 'interior2437', em: {skey: 'w:2437', id: 'CH6', type: 'WIFI BSS', mhz: 2437, sig: -40}, divStart: 30, divEnd: 70}
                        ];
                        var out = {};
                        for (var i = 0; i < scenarios.length; i++) {
                            var sc = scenarios[i];
                            capBins = [];
                            window.resetHudScopeHistory();
                            window.HUD_CONS = [sc.em];
                            window.hudScopeLoop();
                            var maxOutsideCur = 0, maxOutsidePk = 0;
                            for (var b = 0; b < window.HUD_BINS; b++) {
                                if (b < sc.divStart || b >= sc.divEnd) {
                                    if (window.HUD_CUR[b] > maxOutsideCur) maxOutsideCur = window.HUD_CUR[b];
                                    if (window.HUD_PK[b] > maxOutsidePk) maxOutsidePk = window.HUD_PK[b];
                                }
                            }
                            out[sc.name] = {
                                maxOutsideCur: maxOutsideCur,
                                maxOutsidePk: maxOutsidePk,
                                capBins: capBins.slice(),
                                cur: Array.prototype.slice.call(window.HUD_CUR)
                            };
                        }
                        return out;
                    } finally {
                        window.HUD_CONS = savedCons;
                        CanvasRenderingContext2D.prototype.fillRect = origFillRect;
                    }
                })()
                """
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            for name, div_start, div_end in (
                ("lte2680", 0, 30),
                ("wifi2484", 30, 70),
                ("wifi5160", 70, 120),
                ("wifi5180", 70, 120),
            ):
                r = hud_results[name]
                self.assertLessEqual(r["maxOutsideCur"], 3.31, f"{name} leaked HUD_CUR outside [{div_start}, {div_end})")
                self.assertLessEqual(r["maxOutsidePk"], 14.0, f"{name} leaked HUD_PK > 14 outside [{div_start}, {div_end})")
                self.assertTrue(len(r["capBins"]) > 0, f"{name} expected peak-hold caps inside its band")
                for cb in r["capBins"]:
                    self.assertTrue(
                        div_start <= cb < div_end,
                        f"{name} drew phantom HUD peak-hold cap outside [{div_start}, {div_end}) at bin {cb}",
                    )
            # Interior 2437 MHz Wi-Fi keeps symmetric skirt around bin 48
            int_cur = hud_results["interior2437"]["cur"]
            self.assertAlmostEqual(int_cur[48], 70.0, places=2)
            self.assertAlmostEqual(int_cur[46], int_cur[50], places=2)
        finally:
            ctx.close()

    def test_browser_hud_gates_out_of_span_wifi_and_surfaces_scope_meta_count(self):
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
                "wifi_networks": 7,
                "lte_cells": [
                    {"pci": 401, "earfcn": 2100, "rsrp": -64, "t": now_ts},
                ],
            },
            "watchdog": {},
            "wifi": [
                {"bssid": "aa:00:00:00:00:01", "ssid": "IN-2G", "rssi": -46, "mhz": 2437, "chan": 6, "first": now_ts - 60, "last": now_ts},
                {"bssid": "aa:00:00:00:00:02", "ssid": "IN-5G", "rssi": -48, "mhz": 5500, "chan": 100, "first": now_ts - 60, "last": now_ts},
                {"bssid": "aa:00:00:00:00:03", "ssid": "SUB5-3650", "rssi": -40, "mhz": 3650, "chan": 0, "first": now_ts - 60, "last": now_ts},
                {"bssid": "aa:00:00:00:00:04", "ssid": "SUB5-4900", "rssi": -42, "mhz": 4900, "chan": 180, "first": now_ts - 60, "last": now_ts},
                {"bssid": "aa:00:00:00:00:05", "ssid": "PS-4920", "rssi": -44, "mhz": 4920, "chan": 184, "first": now_ts - 60, "last": now_ts},
                {"bssid": "aa:00:00:00:00:06", "ssid": "WIFI6E-6115", "rssi": -38, "mhz": 6115, "chan": 33, "first": now_ts - 60, "last": now_ts},
                {"bssid": "aa:00:00:00:00:07", "ssid": "WIFI6E-7115", "rssi": -39, "mhz": 7115, "chan": 233, "first": now_ts - 60, "last": now_ts},
            ],
            "ring": ["ring_001.bin"],
            "mib": None,
            "paging": None,
            "phy": None,
            "ha_ts": None,
            "cells_n": 1,
            "gnss_n": 1,
        }

        def handle_route(route):
            url = route.request.url
            if "/api/stage2" in url:
                route.fulfill(status=200, content_type="application/json", body=json.dumps(stage2_data))
            elif "/api/field" in url:
                route.fulfill(status=200, content_type="application/json", body=json.dumps(field_data))
            elif "/api/meta" in url:
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({"occ": {"2.4G": 1, "SUB5": 2, "5G": 4}, "pres": 1}),
                )
            elif "/api/" in url:
                route.fulfill(status=200, content_type="application/json", body="{}")
            else:
                route.continue_()

        page.route("**/*", handle_route)
        try:
            page.goto(self.base_url, wait_until="load")
            page.wait_for_timeout(1200)
            page.click("#enterB")
            page.wait_for_timeout(800)
            info = page.evaluate(
                """
                (function() {
                    window.resetHudScopeHistory();
                    if (typeof window.hudScopeLoop === 'function') window.hudScopeLoop();
                    var peaks = (window.HUD_PEAKS || []).map(function(p) {
                        return { id: p.c.id, mhz: p.c.mhz, bn: p.bn };
                    });
                    return {
                        scopeMeta: (document.getElementById('scopeMeta') || {}).textContent || '',
                        occText: (document.getElementById('occ') || {}).textContent || '',
                        peaks: peaks,
                        bin68: window.HUD_CUR[68],
                        bin72: window.HUD_CUR[72],
                        bin116: window.HUD_CUR[116]
                    };
                })()
                """
            )
            self.assertEqual(errors, [], f"Unexpected page errors: {errors}")
            self.assertIn("5 OUT-OF-SPAN", info["scopeMeta"])
            self.assertIn("SUB-5", info["occText"])
            peak_ids = [p["id"] for p in info["peaks"]]
            self.assertIn("IN-2G", peak_ids)
            self.assertIn("IN-5G", peak_ids)
            for oos_id in ("SUB5-3650", "SUB5-4900", "PS-4920", "WIFI6E-6115", "WIFI6E-7115"):
                self.assertNotIn(oos_id, peak_ids)
            self.assertLessEqual(info["bin68"], 3.31)
            self.assertLessEqual(info["bin72"], 3.31)
            self.assertLessEqual(info["bin116"], 3.31)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
