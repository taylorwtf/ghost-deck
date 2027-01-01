"""Regression tests for HUD scope magnetic reticle, fixed #scopeHead readout, touch scrubbing, and hover vs [LOCK] hierarchy."""

import functools
import os
import re
import shutil
import subprocess
import threading
import unittest
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

from tests.test_hud_scope_callout_stacking import _extract_function_body
from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    INDEX_HTML,
    _QuietHandler,
    _install_api_stubs,
)


def _read_index_html():
    with open(INDEX_HTML, "r", encoding="utf-8") as fh:
        return fh.read()


class TestHudScopeReticleAndTouchScrubStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = _read_index_html()
        cls.hud_body = _extract_function_body(cls.html, "function hudScopeLoop()")
        cls.swipe_body = _extract_function_body(cls.html, "function isSwipeExcludedTarget(el)")
        cls.readout_body = _extract_function_body(
            cls.html, "function updateHudScopeCursorReadout(active,mhz,dbm,id)"
        )
        hit_start = cls.html.index('(function(){var sc=$("hudScopeC");')
        hit_end = cls.html.index("function chirp(", hit_start)
        cls.interaction_block = cls.html[hit_start:hit_end]

    def test_scope_head_cursor_markup_and_tabular_nums_css(self):
        self.assertIn('id="scopeCursor"', self.html)
        self.assertIn("font-variant-numeric:tabular-nums", self.html)
        self.assertIn("touch-action:pan-y", self.html)
        self.assertIn('cur.id==="hudScopeC"', self.swipe_body)
        self.assertIn(".nodeValue=", self.readout_body)
        self.assertNotIn("innerHTML", self.readout_body)

    def test_strict_es5_compliance_with_acorn(self):
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.html, re.S)
        acorn_bin = shutil.which("acorn") or "/opt/npm-tools/node_modules/.bin/acorn"
        if os.path.exists(acorn_bin):
            for idx, src in enumerate(scripts):
                if not src.strip():
                    continue
                proc = subprocess.run(
                    [acorn_bin, "--ecma5", "--silent"],
                    input=src,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    f"Script block {idx} failed acorn --ecma5:\n{proc.stderr}",
                )

    def test_touch_handlers_registered_on_hud_scope(self):
        for ev_name in ("touchstart", "touchmove", "touchend", "touchcancel"):
            self.assertIn(f'sc.addEventListener("{ev_name}"', self.interaction_block)


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudScopeReticleAndTouchScrubBrowser(unittest.TestCase):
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

    def _open_hud_page(self, viewport=None):
        ctx = self.browser.new_context(
            viewport=viewport or {"width": 1920, "height": 1080}
        )
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on(
            "console",
            lambda msg: errors.append(msg.text)
            if msg.type == "error" and "/ws" not in msg.text
            else None,
        )
        _install_api_stubs(page)
        page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded")
        page.wait_for_timeout(350)
        return ctx, page, errors

    def _seed_emitters(self, page):
        return page.evaluate(
            """() => {
                var nowSec = Math.floor(Date.now() / 1000);
                window.VIEW = "hud";
                window.TM.on = false;
                window.TM.play = false;
                window.IS_CACHED = false;
                window.lastMsg = Date.now();
                window.WATCH = { "w:aa:bb:cc:11:22:01": 1 };
                window.HUD_HOVER = null;
                window.HUD_PINNED_LOCK = null;
                window.HISTS = {};
                window.M = {
                    ts: nowSec,
                    state: { lte_cells: [] },
                    watchdog: { alerts: [] },
                    wifi: [
                        { bssid: "aa:bb:cc:11:22:01", ssid: "CORP-CORE-5", mhz: 5240, chan: 48, rssi: -36, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:11:22:02", ssid: "OFFICE-MAIN", mhz: 2437, chan: 6, rssi: -39, first: nowSec - 60, last: nowSec },
                        { bssid: "aa:bb:cc:11:22:03", ssid: "GUEST-5G", mhz: 5745, chan: 149, rssi: -58, first: nowSec - 60, last: nowSec }
                    ],
                    cells: [
                        { pci: 120, earfcn: 500, band: "B2", mhz: 1950, rsrp: -64, first: nowSec - 60, last: nowSec }
                    ]
                };
                window.render();
                window.HUD_RIDGE_ACC = window.HUD_RIDGE_STEP_MS;
                window.hudScopeLoop();
                return window.HUD_PEAKS.map(function(p) {
                    return {
                        skey: p.c.skey,
                        id: p.c.id,
                        x: p.x,
                        y: p.y,
                        mhz: p.c.mhz,
                        sig: p.sig,
                        watched: p.watched
                    };
                });
            }"""
        )

    def test_magnetic_reticle_header_readout_bounds_and_zero_occ_jitter(self):
        ctx, page, errors = self._open_hud_page({"width": 1920, "height": 1080})
        try:
            self._seed_emitters(page)
            res = page.evaluate(
                """() => {
                    var sc = document.getElementById("hudScopeC");
                    var curEl = document.getElementById("scopeCursor");
                    var occEl = document.getElementById("occ");
                    var headEl = document.getElementById("scopeHead");
                    var r = sc.getBoundingClientRect();
                    var logW = window.HUD_SCOPE_PLOT.W, logH = window.HUD_SCOPE_PLOT.H, sh = window.HUD_SCOPE_PLOT.SH;
                    function toClient(lx, ly) {
                        return { clientX: r.left + lx * (r.width / logW), clientY: r.top + ly * (r.height / logH) };
                    }
                    var office = window.HUD_PEAKS.filter(function(p) { return p.c.id === "OFFICE-MAIN"; })[0];

                    // Prime cached text nodes and record node references + #occ rect at idle
                    window.hudScopeLoop();
                    var idleText = curEl.textContent;
                    var idleOn = curEl.classList.contains("on");
                    var idleOccLeft = occEl.getBoundingClientRect().left;
                    var freqNodeRef = window._hudScopeCursor.freqNode;
                    var dbmNodeRef = window._hudScopeCursor.dbmNode;
                    var idNodeRef = window._hudScopeCursor.idNode;

                    // 1. Move within 12 internal px of OFFICE-MAIN -> snaps to office.x
                    var sctx = sc.getContext("2d");
                    var origMoveTo = sctx.moveTo, origLineTo = sctx.lineTo, origStroke = sctx.stroke;
                    var reticleLines = [];
                    var curPath = [];
                    sctx.moveTo = function(x, y) { curPath = [[x, y]]; return origMoveTo.apply(this, arguments); };
                    sctx.lineTo = function(x, y) { curPath.push([x, y]); return origLineTo.apply(this, arguments); };
                    sctx.stroke = function() {
                        var st = String(this.strokeStyle).toLowerCase();
                        if (curPath.length === 2 && curPath[0][1] === 28 && st.indexOf("255, 255, 255") !== -1) {
                            reticleLines.push({ x0: curPath[0][0], y0: curPath[0][1], x1: curPath[1][0], y1: curPath[1][1] });
                        }
                        return origStroke.apply(this, arguments);
                    };

                    var snappedPt = toClient(office.x + 12, 140);
                    sc.onmousemove(snappedPt);
                    window.hudScopeLoop();

                    var snappedText = curEl.textContent;
                    var snappedOn = curEl.classList.contains("on");
                    var snappedOccLeft = occEl.getBoundingClientRect().left;
                    var sameNodesAfterSnap = (
                        window._hudScopeCursor.freqNode === freqNodeRef &&
                        window._hudScopeCursor.dbmNode === dbmNodeRef &&
                        window._hudScopeCursor.idNode === idNodeRef
                    );
                    var snappedReticleX = reticleLines.length ? (reticleLines[reticleLines.length - 1].x0 - 0.5) : null;

                    // 2. Move to open spectrum far from any peak -> tracks raw cursor x
                    reticleLines = [];
                    var openX = window.HUD_SCOPE_PLOT.pL + 120;
                    for (var cand = window.HUD_SCOPE_PLOT.pL + 60; cand < window.HUD_SCOPE_PLOT.pR - 60; cand += 20) {
                        var clear = true;
                        for (var i = 0; i < window.HUD_PEAKS.length; i++) {
                            if (Math.abs(window.HUD_PEAKS[i].x - cand) < 40) { clear = false; break; }
                        }
                        if (clear) { openX = cand; break; }
                    }
                    sc.onmousemove(toClient(openX, 140));
                    window.hudScopeLoop();
                    var openText = curEl.textContent;
                    var openOccLeft = occEl.getBoundingClientRect().left;
                    var openReticleX = reticleLines.length ? (reticleLines[reticleLines.length - 1].x0 - 0.5) : null;

                    // 3. Move to ruler (my < 8) -> clears reticle & resets readout
                    reticleLines = [];
                    sc.onmousemove(toClient(office.x, 4));
                    window.hudScopeLoop();
                    var rulerText = curEl.textContent;
                    var rulerOn = curEl.classList.contains("on");
                    var rulerLines = reticleLines.length;

                    // 4. Re-activate then move to waterfall (my >= sh) -> clears reticle & resets readout
                    sc.onmousemove(snappedPt);
                    window.hudScopeLoop();
                    reticleLines = [];
                    sc.onmousemove(toClient(office.x, sh + 10));
                    window.hudScopeLoop();
                    var wfText = curEl.textContent;
                    var wfOn = curEl.classList.contains("on");
                    var wfLines = reticleLines.length;

                    // 5. Re-activate then mouseleave -> clears reticle & resets readout
                    sc.onmousemove(snappedPt);
                    window.hudScopeLoop();
                    sc.onmouseleave();
                    window.hudScopeLoop();
                    var leaveText = curEl.textContent;
                    var leaveOn = curEl.classList.contains("on");

                    sctx.moveTo = origMoveTo;
                    sctx.lineTo = origLineTo;
                    sctx.stroke = origStroke;

                    return {
                        officeX: office.x,
                        openX: openX,
                        idleText: idleText,
                        idleOn: idleOn,
                        snappedText: snappedText,
                        snappedOn: snappedOn,
                        snappedReticleX: snappedReticleX,
                        sameNodesAfterSnap: sameNodesAfterSnap,
                        openText: openText,
                        openReticleX: openReticleX,
                        rulerText: rulerText,
                        rulerOn: rulerOn,
                        rulerLines: rulerLines,
                        wfText: wfText,
                        wfOn: wfOn,
                        wfLines: wfLines,
                        leaveText: leaveText,
                        leaveOn: leaveOn,
                        idleOccLeft: idleOccLeft,
                        snappedOccLeft: snappedOccLeft,
                        openOccLeft: openOccLeft,
                        headOverflow: headEl.scrollWidth - headEl.clientWidth,
                        headHeight: headEl.getBoundingClientRect().height
                    };
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertFalse(res["idleOn"])
            self.assertIn("HOVER / DRAG", res["idleText"])

            self.assertTrue(res["snappedOn"])
            self.assertTrue(res["sameNodesAfterSnap"], "Cursor readout must mutate cached text nodes in place")
            self.assertAlmostEqual(res["snappedReticleX"], res["officeX"], delta=1.0)
            self.assertIn("2.44 GHz", res["snappedText"])
            self.assertIn("-39 dBm", res["snappedText"])
            self.assertIn("OFFICE-MAIN", res["snappedText"])

            self.assertAlmostEqual(res["openReticleX"], res["openX"], delta=2.0)
            self.assertIn("TRACE", res["openText"])
            self.assertIn("dBm", res["openText"])

            self.assertFalse(res["rulerOn"])
            self.assertEqual(res["rulerLines"], 0)
            self.assertIn("HOVER / DRAG", res["rulerText"])

            self.assertFalse(res["wfOn"])
            self.assertEqual(res["wfLines"], 0)
            self.assertIn("HOVER / DRAG", res["wfText"])

            self.assertFalse(res["leaveOn"])
            self.assertIn("HOVER / DRAG", res["leaveText"])

            # Zero #occ layout jitter and single-row 34px desktop #scopeHead
            self.assertAlmostEqual(res["idleOccLeft"], res["snappedOccLeft"], delta=0.5)
            self.assertAlmostEqual(res["idleOccLeft"], res["openOccLeft"], delta=0.5)
            self.assertLessEqual(res["headOverflow"], 1)
            self.assertAlmostEqual(res["headHeight"], 34.0, delta=1.0)
        finally:
            ctx.close()

    def test_touch_scrub_blocks_view_swipe_and_distinguishes_drag_vs_tap(self):
        ctx, page, errors = self._open_hud_page({"width": 960, "height": 600})
        try:
            self._seed_emitters(page)
            res = page.evaluate(
                """() => {
                    var sc = document.getElementById("hudScopeC");
                    var curEl = document.getElementById("scopeCursor");
                    var r = sc.getBoundingClientRect();
                    var logW = window.HUD_SCOPE_PLOT.W, logH = window.HUD_SCOPE_PLOT.H;
                    var office = window.HUD_PEAKS.filter(function(p) { return p.c.id === "OFFICE-MAIN"; })[0];
                    var corp = window.HUD_PEAKS.filter(function(p) { return p.c.id === "CORP-CORE-5"; })[0];

                    function toClient(lx, ly) {
                        return { x: r.left + lx * (r.width / logW), y: r.top + ly * (r.height / logH) };
                    }
                    function makeTouch(pt) {
                        return new Touch({ identifier: 1, target: sc, clientX: pt.x, clientY: pt.y });
                    }

                    var opened = [];
                    var origOpenDrawer = window.openDrawer;
                    window.openDrawer = function(k) { opened.push(k); };
                    try {
                        // 1. Horizontal touch drag from OFFICE-MAIN to CORP-CORE-5
                        var pStart = toClient(office.x, 120);
                        var pEnd = toClient(corp.x, 120);
                        var tStart = makeTouch(pStart);
                        var tMove = makeTouch(pEnd);

                        sc.dispatchEvent(new TouchEvent("touchstart", {
                            bubbles: true, cancelable: true,
                            touches: [tStart], targetTouches: [tStart], changedTouches: [tStart]
                        }));
                        window.hudScopeLoop();
                        var startReadout = curEl.textContent;

                        sc.dispatchEvent(new TouchEvent("touchmove", {
                            bubbles: true, cancelable: true,
                            touches: [tMove], targetTouches: [tMove], changedTouches: [tMove]
                        }));
                        window.hudScopeLoop();
                        var midReadout = curEl.textContent;
                        var midActive = window.HUD_CURSOR.active;

                        sc.dispatchEvent(new TouchEvent("touchend", {
                            bubbles: true, cancelable: true,
                            touches: [], targetTouches: [], changedTouches: [tMove]
                        }));
                        window.hudScopeLoop();

                        var viewAfterDrag = window.VIEW;
                        var openedAfterDrag = opened.slice();
                        var activeAfterDrag = window.HUD_CURSOR.active;
                        var endReadout = curEl.textContent;

                        // 2. Short tap on OFFICE-MAIN opens drawer
                        opened = [];
                        var tTap = makeTouch(pStart);
                        sc.dispatchEvent(new TouchEvent("touchstart", {
                            bubbles: true, cancelable: true,
                            touches: [tTap], targetTouches: [tTap], changedTouches: [tTap]
                        }));
                        sc.dispatchEvent(new TouchEvent("touchend", {
                            bubbles: true, cancelable: true,
                            touches: [], targetTouches: [], changedTouches: [tTap]
                        }));
                        // Synthetic follow-up click should be suppressed
                        sc.onclick({ clientX: pStart.x, clientY: pStart.y });
                        var openedAfterTap = opened.slice();
                        var activeAfterTap = window.HUD_CURSOR.active;

                        // 3. touchcancel cleans up reticle
                        sc.dispatchEvent(new TouchEvent("touchstart", {
                            bubbles: true, cancelable: true,
                            touches: [tTap], targetTouches: [tTap], changedTouches: [tTap]
                        }));
                        sc.dispatchEvent(new TouchEvent("touchcancel", {
                            bubbles: true, cancelable: true,
                            touches: [], targetTouches: [], changedTouches: [tTap]
                        }));
                        window.hudScopeLoop();
                        var activeAfterCancel = window.HUD_CURSOR.active;

                        return {
                            officeKey: office.c.skey,
                            startReadout: startReadout,
                            midReadout: midReadout,
                            midActive: midActive,
                            viewAfterDrag: viewAfterDrag,
                            openedAfterDrag: openedAfterDrag,
                            activeAfterDrag: activeAfterDrag,
                            endReadout: endReadout,
                            openedAfterTap: openedAfterTap,
                            activeAfterTap: activeAfterTap,
                            activeAfterCancel: activeAfterCancel
                        };
                    } finally {
                        window.openDrawer = origOpenDrawer;
                    }
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")
            self.assertIn("OFFICE-MAIN", res["startReadout"])
            self.assertTrue(res["midActive"])
            self.assertIn("CORP-CORE-5", res["midReadout"])
            self.assertEqual(res["viewAfterDrag"], "hud", "Horizontal touch drag on #hudScopeC must not switch views")
            self.assertEqual(res["openedAfterDrag"], [], "Touch drag must not open contact drawer")
            self.assertFalse(res["activeAfterDrag"])
            self.assertIn("HOVER / DRAG", res["endReadout"])

            self.assertEqual(res["openedAfterTap"], [res["officeKey"]], "Short tap on peak must open drawer once")
            self.assertFalse(res["activeAfterTap"])
            self.assertFalse(res["activeAfterCancel"])
        finally:
            ctx.close()

    def test_hover_vs_lock_visual_hierarchy_and_background_sweep_layering(self):
        ctx, page, errors = self._open_hud_page({"width": 1920, "height": 1080})
        try:
            self._seed_emitters(page)
            res = page.evaluate(
                """() => {
                    var sc = document.getElementById("hudScopeC");
                    var sctx = sc.getContext("2d");
                    var office = window.HUD_PEAKS.filter(function(p) { return p.c.id === "OFFICE-MAIN"; })[0];
                    window.HUD_HOVER = office.c.skey;
                    window.HUD_CURSOR.active = true;
                    window.HUD_CURSOR.x = office.x;
                    window.HUD_CURSOR.snapKey = office.c.skey;

                    var orig = {
                        beginPath: sctx.beginPath, moveTo: sctx.moveTo, lineTo: sctx.lineTo,
                        closePath: sctx.closePath, stroke: sctx.stroke, fill: sctx.fill,
                        fillRect: sctx.fillRect, strokeRect: sctx.strokeRect, fillText: sctx.fillText
                    };
                    var seq = 0, curPath = [], curClosed = false;
                    var sweeps = [], boxes = [], diamonds = [], texts = [], magentaBoxCount = 0;

                    sctx.beginPath = function() { curPath = []; curClosed = false; return orig.beginPath.apply(this, arguments); };
                    sctx.moveTo = function(x, y) { curPath.push([x, y]); return orig.moveTo.apply(this, arguments); };
                    sctx.lineTo = function(x, y) { curPath.push([x, y]); return orig.lineTo.apply(this, arguments); };
                    sctx.closePath = function() { curClosed = true; return orig.closePath.apply(this, arguments); };
                    sctx.stroke = function() {
                        seq++;
                        var st = String(this.strokeStyle).toLowerCase();
                        if (curPath.length === 2 && curPath[0][1] === 60 && st.indexOf("45, 204, 211") !== -1) {
                            sweeps.push({ seq: seq, y0: curPath[0][1], y1: curPath[1][1], style: st });
                        }
                        return orig.stroke.apply(this, arguments);
                    };
                    sctx.fill = function() {
                        seq++;
                        var fl = String(this.fillStyle).toLowerCase();
                        if (fl === "#e21b79" && curClosed && curPath.length === 4) {
                            diamonds.push({ seq: seq, cx: (curPath[1][0] + curPath[3][0]) / 2 });
                        }
                        return orig.fill.apply(this, arguments);
                    };
                    sctx.fillRect = function(x, y, w, h) {
                        seq++;
                        var fl = String(this.fillStyle).toLowerCase();
                        if ((fl === "#e21b79" || fl === "#0a101d") && h === 28 && w >= 48) {
                            boxes.push({ seq: seq, fill: fl, x: x, y: y, w: w, h: h });
                            if (fl === "#e21b79") magentaBoxCount++;
                        }
                        return orig.fillRect.apply(this, arguments);
                    };
                    sctx.fillText = function(txt) {
                        seq++;
                        texts.push(String(txt));
                        return orig.fillText.apply(this, arguments);
                    };

                    try {
                        window.hudScopeLoop();
                    } finally {
                        for (var k in orig) sctx[k] = orig[k];
                    }

                    return {
                        sweeps: sweeps,
                        boxes: boxes,
                        diamonds: diamonds,
                        texts: texts,
                        magentaBoxCount: magentaBoxCount
                    };
                }"""
            )
            self.assertEqual(errors, [], f"Unexpected browser errors: {errors}")

            # Exactly 1 dimmed ambient sweep at y >= 60 drawn BEFORE all callout boxes
            self.assertEqual(len(res["sweeps"]), 1)
            self.assertGreaterEqual(res["sweeps"][0]["y0"], 60)
            self.assertGreater(len(res["boxes"]), 0)
            first_box_seq = min(b["seq"] for b in res["boxes"])
            self.assertLess(res["sweeps"][0]["seq"], first_box_seq, "Ambient sweep must draw before callout boxes")

            # Watched CORP-CORE-5 keeps magenta diamond and [LOCK] badge; hovered unwatched OFFICE-MAIN has NO [LOCK] and NO magenta
            self.assertEqual(len(res["diamonds"]), 1, "Only watched peak may render a magenta diamond")
            self.assertEqual(res["magentaBoxCount"], 1, "Only watched peak may render a magenta callout box")
            self.assertTrue(any("[LOCK] CORP-CORE-5" in t for t in res["texts"]))
            self.assertTrue(any(t == "OFFICE-MAIN" for t in res["texts"]))
            self.assertFalse(any("[LOCK] OFFICE-MAIN" in t for t in res["texts"]))
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
