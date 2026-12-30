#!/usr/bin/env python3
"""Static Chrome 56 ES5/CSS guardrails and Playwright audit for responsive telemetry canvases and CSS-pixel hit tests."""

import functools
import json
import os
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
)

TARGET_VIEWPORTS = (
    (960, 600),
    (600, 960),
    (360, 640),
)

VIEW_CANVAS_MIN_HEIGHTS = {
    "hud": {"hudScopeC": 220, "tlc": 48, "spk": 112},
    "wifi": {"heatC": 140},
    "lte": {"lteC": 120, "phyBig": 160},
    "fx": {"wf": 160, "heat": 112},
    "graph": {"graphC": 360, "sigC": 140},
}

DRAWER_CANVAS_MIN_HEIGHTS = {
    "dwC": 140,
}


def _install_full_telemetry_stubs(page):
    now_s = int(time.time())
    hists = {}
    wifi_list = []
    ins_contacts = {}
    for idx in range(6):
        bssid = f"aa:bb:cc:dd:ee:0{idx + 1}"
        skey = f"w:{bssid}"
        mhz = (2412, 2437, 2462, 5180, 5240, 5745)[idx]
        rssi = -46 - idx * 6
        ssid = f"CORP-AP-0{idx + 1}"
        wifi_list.append(
            {
                "bssid": bssid,
                "ssid": ssid,
                "rssi": rssi,
                "mhz": mhz,
                "chan": (1, 6, 11, 36, 48, 149)[idx],
                "cipher": "WPA2",
                "first": now_s - 7200,
                "last": now_s - 10,
            }
        )
        ins_contacts[skey] = {
            "label": ssid,
            "kind": "wifi",
            "close": rssi,
            "last_ago": 10,
            "dwell_h": 2.0,
            "slope": 0.0,
            "mhz": mhz,
            "bssid": bssid,
            "n": 24,
            "labeled": True,
        }
        pts = []
        for b in range(20):
            pts.append([now_s - (20 - b) * 300, rssi - (b % 4)])
        hists[skey] = pts

    stage2_data = {
        "state": {
            "wifi": "LIVE",
            "lte": "LIVE",
            "ble": "STANDBY",
            "gnss": "LIVE",
            "rtl_sdr": "STANDBY",
            "sdcard": "LIVE",
            "wifi_networks": len(wifi_list),
            "lte_cells": [{"pci": 101, "earfcn": 5180, "rsrp": -84}],
        },
        "watchdog": {
            "alerts": [
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_s - 600)),
                    "sev": "HIGH",
                    "rule": "NEW_BSSID",
                    "data": "aa:bb:cc:dd:ee:01",
                }
            ]
        },
        "wifi": wifi_list,
        "ring": ["ring_001.bin"],
        "mib": {"dl_bw": "20MHz", "phich": "normal"},
        "paging": None,
        "phy": {"vals": [-86, -84, -82, -85]},
        "ha_ts": now_s - 30,
        "cells_n": 1,
        "gnss_n": 1,
    }

    heat_data = {
        "t0": now_s - 6 * 3600,
        "ts": now_s,
        "bucket": 300,
        "chans": [1, 6, 11, 36, 48, 149],
        "grid": {
            "1": [1, 2, 0, 3, 2, 1] * 12,
            "6": [2, 4, 3, 2, 1, 2] * 12,
            "11": [1, 1, 2, 0, 1, 1] * 12,
            "36": [0, 2, 2, 3, 1, 0] * 12,
            "48": [1, 0, 1, 2, 0, 1] * 12,
            "149": [0, 1, 0, 1, 2, 1] * 12,
        },
    }

    lte_truth_data = {
        "sim": "READY",
        "hours": 24,
        "bucket_count": 144,
        "window_start": now_s - 86400,
        "window_end": now_s,
        "mib": {"dl_bw": "20MHz", "phich": "normal"},
        "mib_ts": now_s - 60,
        "cells": [
            {
                "pci": 101,
                "earfcn": 5180,
                "n": 120,
                "active_buckets": 120,
                "bucket_runs": [[10, 129]],
                "first": now_s - 80000,
                "last": now_s - 300,
            },
            {
                "pci": 202,
                "earfcn": 1950,
                "n": 12,
                "active_buckets": 12,
                "bucket_runs": [[20, 25], [100, 105]],
                "first": now_s - 70000,
                "last": now_s - 10000,
            },
        ],
    }

    meta_data = {
        "watch": ["w:aa:bb:cc:dd:ee:01"],
        "occ": {"2.4G": 3, "SUB5": 0, "5G": 3},
        "presence_1h": 6,
    }

    def handle_route(route):
        url = route.request.url
        if "/api/stage2" in url:
            body = json.dumps(stage2_data)
        elif "/api/wifi" in url:
            body = json.dumps(wifi_list)
        elif "/api/heat" in url:
            body = json.dumps(heat_data)
        elif "/api/lte_truth" in url:
            body = json.dumps(lte_truth_data)
        elif "/api/hists" in url:
            body = json.dumps(hists)
        elif "/api/insights" in url:
            body = json.dumps({"contacts": ins_contacts})
        elif "/api/meta" in url:
            body = json.dumps(meta_data)
        elif "/api/hist" in url:
            body = json.dumps({"phy": [[now_s - 3600, -86], [now_s, -82]], "cellcounts": [[now_s - 3600, 2]]})
        elif "/api/contact" in url:
            body = json.dumps(
                {
                    "key": "w:aa:bb:cc:dd:ee:01",
                    "facts": {"ssid": "CORP-AP-01", "bssid": "aa:bb:cc:dd:ee:01", "mhz": 2412, "rssi": -46},
                    "hist": [[now_s - 600, -48], [now_s, -46]],
                    "watch": True,
                    "note": "",
                    "active_days_7d": 2,
                }
            )
        elif "/api/exports" in url:
            body = json.dumps({"exports": [], "total": 0, "returned": 0})
        elif "/api/vault" in url or "/api/atlas" in url or "/api/actlog" in url:
            body = json.dumps([])
        else:
            body = json.dumps({})
        route.fulfill(status=200, content_type="application/json", body=body)

    page.route("**/api/**", handle_route)


class TestResponsiveCanvasStaticGuardrails(unittest.TestCase):
    def test_shared_helper_strict_chrome56_es5_and_css(self):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        style = html.split("<style>", 1)[1].split("</style>", 1)[0]
        self.assertNotRegex(style, r"(?:^|[;{]\s*)gap\s*:")
        self.assertNotRegex(style, r"display\s*:\s*grid\b")
        self.assertNotRegex(style, r"aspect-ratio\s*:")
        self.assertNotRegex(style, r"(?<![a-zA-Z-])inset\s*:")
        self.assertNotIn("ResizeObserver", html)

        start = html.index("var CANVAS_CFG={")
        end = html.index("function renderWifi(){")
        helper_js = html[start:end]
        for pat, label in (
            (r"\blet\b", "let"),
            (r"\bconst\b", "const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ):
            self.assertIsNone(re.search(pat, helper_js), f"ES5 violation ({label}) in responsive canvas helper")

        self.assertIn("addEventListener(\"resize\",onCanvasResize)", helper_js)
        self.assertIn("addEventListener(\"orientationchange\",onCanvasResize)", helper_js)
        self.assertIn("Math.min(2,", helper_js)
        for cid in ("spk:", "phyBig:", "dwC:"):
            self.assertIn(cid, helper_js, f"{cid} must be registered in CANVAS_CFG")

        node = shutil.which("node")
        if node:
            scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)
            for idx, body in enumerate(scripts):
                if not body.strip():
                    continue
                proc = subprocess.run(
                    [node, "--check"],
                    input=body,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 0, f"Script #{idx} syntax error: {proc.stderr}")

    def test_hud_scope_clip_cursor_and_compact_band_labels_node(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")

        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            html = fh.read()

        canvas_cfg_src = _extract_function_full(html, "var CANVAS_CFG=") + ";"
        update_plot_src = _extract_function_full(html, "function updateHudScopePlot(W,H)")
        spec_proj_src = _extract_function_full(html, "var SPEC_PROJ=(function()") + ")();"
        hud_map_src = _extract_function_full(html, "function hudMapBin(mhz,radio)")
        hud_loop_src = _extract_function_full(html, "function hudScopeLoop()")

        driver = "\n".join(
            [
                canvas_cfg_src,
                "var HUD_SCOPE_PLOT={W:1818,H:404,SH:332,pL:56,pR:1800,baseNear:304,baseFar:74,peakH:236,pIn:84};",
                update_plot_src,
                spec_proj_src,
                hud_map_src,
                "var VIEW='hud',HUD_FRM=0,HUD_LAST_TS=0,HUD_RIDGE_ACC=0,HUD_RIDGE_STEP_MS=1000/15,HUD_RAF=0;",
                "var HUD_BINS=120,HUD_SLICES=8,HUD_R=[],HUD_PK=[],HUD_HAS_PATH2D=false;",
                "var HUD_TIER_STROKE=['rgba(45,204,211,0.98)'];",
                "var HUD_CUR=new Array(HUD_BINS),HUD_RX=new Array(HUD_BINS),HUD_RY=new Array(HUD_BINS);",
                "for(var _i=0;_i<HUD_BINS;_i++)HUD_PK.push(0);",
                "var HUD_WF=null,HUD_WF_TS=0,HUD_PEAKS=[],HUD_HOVER=null,WATCH={},TM={on:false,play:false};",
                "var IS_CACHED=false,lastMsg=Date.now(),A11Y={DASH_WATCH:[4,2],DASH_SOLID:[]};",
                "var HUD_CONS=[{skey:'w:weak',id:'WEAK-AP',type:'WIFI BSS',mhz:2437,sig:-106},{skey:'l:lte1',id:'LTE-1',type:'LTE CELL',mhz:1950,sig:-84}];",
                "function requestAnimationFrame(){return 1;}",
                "var _log=null;",
                "function makeCtx(){",
                "  var curMoves=[],curLines=[];",
                "  return {",
                "    font:'',fillStyle:'',strokeStyle:'',lineWidth:1,",
                "    setTransform:function(){},save:function(){},restore:function(){},",
                "    beginPath:function(){curMoves=[];curLines=[];},closePath:function(){},",
                "    fill:function(){},fillRect:function(){},strokeRect:function(){},drawImage:function(){},setLineDash:function(){},",
                "    rect:function(rx,ry,rw,rh){_log.rects.push({x:rx,y:ry,w:rw,h:rh});},",
                "    clip:function(){_log.clips.push(_log.rects[_log.rects.length-1]);},",
                "    moveTo:function(mx,my){curMoves.push({x:mx,y:my});},",
                "    lineTo:function(lx,ly){curLines.push({x:lx,y:ly});},",
                "    stroke:function(){",
                "      if(curMoves.length===1&&curLines.length===1&&curMoves[0].y===25){",
                "        _log.cursor={x0:curMoves[0].x,y0:curMoves[0].y,x1:curLines[0].x,y1:curLines[0].y};",
                "      }",
                "    },",
                "    fillText:function(txt,tx,ty,mw){",
                "      _log.texts.push({txt:String(txt),x:tx,y:ty,maxWidth:(typeof mw==='number'?mw:null),font:this.font});",
                "    }",
                "  };",
                "}",
                "var _mainCv={_dpr:1,getContext:function(){return makeCtx();}};",
                "var document={hidden:false,createElement:function(){return {width:0,height:0,getContext:function(){return makeCtx();}};}};",
                "function $(id){return id==='hudScopeC'?_mainCv:null;}",
                hud_loop_src,
                "var widths=[1818,1180,760,360];",
                "var out=[];",
                "for(var wi=0;wi<widths.length;wi++){",
                "  var W=widths[wi],cfg=CANVAS_CFG.hudScopeC;",
                "  var H=Math.max(cfg.minH,Math.min(cfg.maxH,Math.round(W*cfg.aspect)));",
                "  updateHudScopePlot(W,H);",
                "  HUD_R=[];HUD_RIDGE_ACC=HUD_RIDGE_STEP_MS;HUD_LAST_TS=0;",
                "  _log={rects:[],clips:[],cursor:null,texts:[]};",
                "  hudScopeLoop();",
                "  var pL=HUD_SCOPE_PLOT.pL,pR=HUD_SCOPE_PLOT.pR,pW=pR-pL;",
                "  var bd1=pL+(30/(HUD_BINS-1))*pW,bd2=pL+(70/(HUD_BINS-1))*pW;",
                "  var weakPeak=null;",
                "  for(var pi=0;pi<HUD_PEAKS.length;pi++){if(HUD_PEAKS[pi].c.skey==='w:weak')weakPeak=HUD_PEAKS[pi];}",
                "  var bandTexts=[];",
                "  for(var ti=0;ti<_log.texts.length;ti++){",
                "    var t=_log.texts[ti];",
                "    for(var bi=0;bi<SPEC_PROJ.BANDS.length;bi++){",
                "      if(t.txt===SPEC_PROJ.BANDS[bi].label||t.txt===SPEC_PROJ.BANDS[bi].compactLabel){bandTexts.push(t);break;}",
                "    }",
                "  }",
                "  out.push({",
                "    W:W,H:H,SH:HUD_SCOPE_PLOT.SH,pL:pL,pR:pR,pW:pW,bd1:bd1,bd2:bd2,",
                "    baseNear:HUD_SCOPE_PLOT.baseNear,peakH:HUD_SCOPE_PLOT.peakH,",
                "    clip:_log.clips[0]||null,cursor:_log.cursor,",
                "    weakPeakY:weakPeak?weakPeak.y:null,",
                "    noiseFloorMaxY:HUD_SCOPE_PLOT.baseNear-(1.4*HUD_SCOPE_PLOT.peakH/100),",
                "    bandTexts:bandTexts",
                "  });",
                "}",
                "console.log(JSON.stringify(out));",
            ]
        )

        proc = subprocess.run(
            [node, "-e", driver],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        results = json.loads(proc.stdout.strip())
        self.assertEqual(len(results), 4)

        for r in results:
            W = r["W"]
            SH = r["SH"]
            base_near = r["baseNear"]
            clip = r["clip"]
            self.assertIsNotNone(clip, f"No clip rect recorded at W={W}")
            clip_bot = clip["y"] + clip["h"]
            expected_clip_bot = min(SH - 12, base_near + 2)
            self.assertEqual(clip_bot, expected_clip_bot, f"Unexpected clipBot at W={W}: {r}")
            self.assertGreaterEqual(clip_bot, base_near + 2, f"clipBot clips baseNear at W={W}: {r}")

            cursor = r["cursor"]
            self.assertIsNotNone(cursor, f"No sweep cursor recorded at W={W}")
            self.assertEqual(cursor["y1"], clip_bot, f"Sweep cursor did not reach clipBot at W={W}: {r}")

            # Weak -106 dBm emitter and thermal noise floor must stay above clipBot
            self.assertIsNotNone(r["weakPeakY"], f"Missing -106 dBm peak at W={W}")
            self.assertLess(r["weakPeakY"], clip_bot, f"-106 dBm emitter clipped at W={W}: {r}")
            self.assertLess(r["noiseFloorMaxY"], clip_bot, f"Noise floor clipped at W={W}: {r}")

            # Band labels: compactLabel when pW < 760, full label when pW >= 760
            band_texts = r["bandTexts"]
            self.assertEqual(len(band_texts), 3, f"Expected 3 band labels at W={W}: {band_texts}")
            expect_compact = r["pW"] < 760
            expected_lbl_y = (SH - 5) if SH < 200 else (SH - 7)
            slots = [
                (r["pL"], r["bd1"], "LTE 700-2690" if expect_compact else "BAND A · LTE 700-2690 MHz"),
                (r["bd1"], r["bd2"], "ISM 2.4G" if expect_compact else "BAND B · ISM 2.40-2.48 GHz"),
                (r["bd2"], r["pR"], "U-NII 5G" if expect_compact else "BAND C · U-NII 5.15-5.88 GHz"),
            ]
            font_px = 9.0 if W < 440 else 10.0
            glyph_cap_h = font_px * 0.75
            char_w = font_px * 0.6
            prev_right = None
            for idx, (bt, (slot_l, slot_r, expected_txt)) in enumerate(zip(band_texts, slots)):
                self.assertEqual(bt["txt"], expected_txt, f"Band {idx} text mismatch at W={W}")
                self.assertEqual(bt["y"], expected_lbl_y, f"Band {idx} y mismatch at W={W}")
                self.assertGreater(bt["y"] - glyph_cap_h, clip_bot, f"Band {idx} glyph top collides with clipBot at W={W}")
                self.assertLess(bt["y"], SH, f"Band {idx} baseline crosses waterfall divider at W={W}")
                self.assertIsNotNone(bt["maxWidth"], f"Band {idx} missing fillText maxWidth at W={W}")
                self.assertGreater(bt["maxWidth"], 0)
                est_w = min(len(bt["txt"]) * char_w, bt["maxWidth"])
                self.assertGreaterEqual(bt["x"], slot_l, f"Band {idx} starts left of slot at W={W}")
                self.assertLessEqual(bt["x"] + est_w, slot_r, f"Band {idx} overflows slot right edge at W={W}")
                self.assertLessEqual(bt["x"] + bt["maxWidth"], slot_r, f"Band {idx} maxWidth overflows slot at W={W}")
                if prev_right is not None:
                    self.assertGreater(bt["x"], prev_right, f"Band {idx} overlaps previous band at W={W}")
                prev_right = bt["x"] + est_w


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestResponsiveCanvasSizingAndHitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        launch_kwargs = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def _open_deck(self, width, height, dpr=1):
        ctx = self.browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=dpr,
        )
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on(
            "console",
            lambda msg: errors.append(msg.text)
            if msg.type == "error" and "/ws" not in msg.text and "favicon" not in msg.text
            else None,
        )
        # Instrument fillText before page scripts run so we can measure every canvas font size and text bounds in CSS px
        page.add_init_script(
            """(function() {
                window.__canvasFontLog = {};
                window.__canvasTextLog = {};
                var origFillText = CanvasRenderingContext2D.prototype.fillText;
                CanvasRenderingContext2D.prototype.fillText = function(txt, x, y) {
                    var cv = this.canvas;
                    if (cv && cv.id) {
                        var m = String(this.font || '').match(/(\\d+(?:\\.\\d+)?)px/);
                        if (m) {
                            var sz = parseFloat(m[1]);
                            if (!window.__canvasFontLog[cv.id]) window.__canvasFontLog[cv.id] = [];
                            window.__canvasFontLog[cv.id].push(sz);
                        }
                        var w = this.measureText ? this.measureText(String(txt)).width : String(txt).length * 6;
                        if (!window.__canvasTextLog[cv.id]) window.__canvasTextLog[cv.id] = [];
                        window.__canvasTextLog[cv.id].push({
                            txt: String(txt),
                            x: x,
                            y: y,
                            w: w,
                            logW: cv._logW || cv.width,
                            logH: cv._logH || cv.height
                        });
                    }
                    return origFillText.apply(this, arguments);
                };
            })();"""
        )
        _install_full_telemetry_stubs(page)
        page.goto(f"{self.base_url}?boot=0", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector("#main", timeout=10000)
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                if (typeof poll === 'function') poll();
                if (typeof fm === 'function') fm('graph');
                if (typeof fetchINS === 'function') fetchINS();
            }"""
        )
        page.wait_for_function("() => window.M && window.HUD_CONS && window.HUD_CONS.length > 0 && window.HISTS && Object.keys(window.HISTS).length > 0", timeout=5000)
        page.wait_for_timeout(150)
        return ctx, page, errors

    def test_all_eleven_canvases_1x_scale_min_heights_and_9px_labels(self):
        for vw, vh in TARGET_VIEWPORTS:
            with self.subTest(viewport=f"{vw}x{vh}"):
                ctx, page, errors = self._open_deck(vw, vh, dpr=1)
                try:
                    for view_name, canvas_mins in VIEW_CANVAS_MIN_HEIGHTS.items():
                        page.evaluate(
                            """(v) => {
                                window.__canvasFontLog = {};
                                window.__canvasTextLog = {};
                                setView(v);
                                if (v === 'wifi' && typeof drawHeat === 'function') drawHeat();
                                if (v === 'lte') {
                                    if (typeof drawLTETruth === 'function') drawLTETruth();
                                    if (typeof renderLte === 'function') renderLte();
                                }
                                if (v === 'fx' && typeof drawFx2 === 'function') drawFx2();
                                if (v === 'graph') {
                                    if (typeof loadGraph === 'function') loadGraph();
                                    if (typeof drawSigLab === 'function') drawSigLab(true);
                                }
                                if (v === 'hud') {
                                    if (typeof hudScopeLoop === 'function') hudScopeLoop();
                                    if (typeof spark === 'function') spark();
                                    if (typeof timeline === 'function') timeline(window._renderCons || [], (window.M && window.M.watchdog && window.M.watchdog.alerts) || []);
                                }
                            }""",
                            view_name,
                        )
                        page.wait_for_timeout(220)
                        metrics = page.evaluate(
                            """(cids) => {
                                var out = {};
                                for (var i = 0; i < cids.length; i++) {
                                    var id = cids[i];
                                    var cv = document.getElementById(id);
                                    var r = cv.getBoundingClientRect();
                                    var cs = getComputedStyle(cv);
                                    var contentW = r.width - parseFloat(cs.borderLeftWidth) - parseFloat(cs.borderRightWidth);
                                    var contentH = r.height - parseFloat(cs.borderTopWidth) - parseFloat(cs.borderBottomWidth);
                                    var fonts = window.__canvasFontLog[id] || [];
                                    var minFont = fonts.length ? Math.min.apply(null, fonts) : null;
                                    var logW = cv._logW || cv.width;
                                    var logH = cv._logH || cv.height;
                                    var scaleX = contentW > 0 ? (logW / contentW) : 0;
                                    var scaleY = contentH > 0 ? (logH / contentH) : 0;
                                    out[id] = {
                                        attrW: cv.width,
                                        attrH: cv.height,
                                        logW: logW,
                                        logH: logH,
                                        contentW: contentW,
                                        contentH: contentH,
                                        scaleX: scaleX,
                                        scaleY: scaleY,
                                        minFontPx: minFont,
                                        effMinFontCssPx: (minFont != null && scaleX > 0) ? (minFont / scaleX) : null,
                                        texts: window.__canvasTextLog[id] || []
                                    };
                                }
                                return out;
                            }""",
                            list(canvas_mins.keys()),
                        )
                        for cid, min_h in canvas_mins.items():
                            m = metrics[cid]
                            self.assertAlmostEqual(
                                m["scaleX"],
                                1.0,
                                delta=0.02,
                                msg=f"#{cid} scaleX != 1.00 at {vw}x{vh}: {m}",
                            )
                            self.assertAlmostEqual(
                                m["scaleY"],
                                1.0,
                                delta=0.02,
                                msg=f"#{cid} scaleY != 1.00 at {vw}x{vh}: {m}",
                            )
                            self.assertGreaterEqual(
                                m["contentH"],
                                min_h,
                                msg=f"#{cid} collapsed below {min_h}px at {vw}x{vh}: {m}",
                            )
                            self.assertIsNotNone(
                                m["effMinFontCssPx"],
                                msg=f"#{cid} drew no text labels at {vw}x{vh}: {m}",
                            )
                            self.assertGreaterEqual(
                                m["effMinFontCssPx"],
                                9.0,
                                msg=f"#{cid} label font < 9 CSS px at {vw}x{vh}: {m}",
                            )
                            if cid in ("spk", "phyBig"):
                                for t in m["texts"]:
                                    self.assertGreaterEqual(t["x"], -1, f"#{cid} text clipped left at {vw}x{vh}: {t}")
                                    self.assertLessEqual(t["x"] + t["w"], t["logW"] + 2, f"#{cid} text clipped right at {vw}x{vh}: {t}")
                                    self.assertGreaterEqual(t["y"], 0, f"#{cid} text clipped top at {vw}x{vh}: {t}")
                                    self.assertLessEqual(t["y"], t["logH"] + 1, f"#{cid} text clipped bottom at {vw}x{vh}: {t}")

                    # Verify #dwC inside contact drawer
                    page.evaluate(
                        """() => {
                            window.__canvasFontLog = {};
                            window.__canvasTextLog = {};
                            if (typeof openDrawer === 'function') openDrawer('w:aa:bb:cc:dd:ee:01');
                        }"""
                    )
                    page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'", timeout=5000)
                    page.wait_for_timeout(150)
                    dw_m = page.evaluate(
                        """() => {
                            var cv = document.getElementById('dwC');
                            var r = cv.getBoundingClientRect();
                            var cs = getComputedStyle(cv);
                            var contentW = r.width - parseFloat(cs.borderLeftWidth) - parseFloat(cs.borderRightWidth);
                            var contentH = r.height - parseFloat(cs.borderTopWidth) - parseFloat(cs.borderBottomWidth);
                            var fonts = window.__canvasFontLog['dwC'] || [];
                            var minFont = fonts.length ? Math.min.apply(null, fonts) : null;
                            var logW = cv._logW || cv.width;
                            var logH = cv._logH || cv.height;
                            var scaleX = contentW > 0 ? (logW / contentW) : 0;
                            var scaleY = contentH > 0 ? (logH / contentH) : 0;
                            return {
                                attrW: cv.width,
                                attrH: cv.height,
                                logW: logW,
                                logH: logH,
                                contentW: contentW,
                                contentH: contentH,
                                scaleX: scaleX,
                                scaleY: scaleY,
                                minFontPx: minFont,
                                effMinFontCssPx: (minFont != null && scaleX > 0) ? (minFont / scaleX) : null,
                                texts: window.__canvasTextLog['dwC'] || []
                            };
                        }"""
                    )
                    self.assertAlmostEqual(dw_m["scaleX"], 1.0, delta=0.02, msg=f"#dwC scaleX != 1.00 at {vw}x{vh}: {dw_m}")
                    self.assertAlmostEqual(dw_m["scaleY"], 1.0, delta=0.02, msg=f"#dwC scaleY != 1.00 at {vw}x{vh}: {dw_m}")
                    self.assertGreaterEqual(dw_m["contentH"], DRAWER_CANVAS_MIN_HEIGHTS["dwC"], msg=f"#dwC collapsed at {vw}x{vh}: {dw_m}")
                    self.assertIsNotNone(dw_m["effMinFontCssPx"], msg=f"#dwC drew no text labels at {vw}x{vh}: {dw_m}")
                    self.assertGreaterEqual(dw_m["effMinFontCssPx"], 9.0, msg=f"#dwC label font < 9 CSS px at {vw}x{vh}: {dw_m}")
                    for t in dw_m["texts"]:
                        self.assertGreaterEqual(t["x"], -1, f"#dwC text clipped left at {vw}x{vh}: {t}")
                        self.assertLessEqual(t["x"] + t["w"], t["logW"] + 2, f"#dwC text clipped right at {vw}x{vh}: {t}")
                        self.assertGreaterEqual(t["y"], 0, f"#dwC text clipped top at {vw}x{vh}: {t}")
                        self.assertLessEqual(t["y"], t["logH"] + 1, f"#dwC text clipped bottom at {vw}x{vh}: {t}")
                    self.assertEqual(errors, [], f"Console/page errors at {vw}x{vh}: {errors}")
                finally:
                    ctx.close()

    def test_hud_scope_and_graph_hit_diameters_at_least_24_css_px(self):
        for vw, vh in TARGET_VIEWPORTS:
            with self.subTest(viewport=f"{vw}x{vh}"):
                ctx, page, errors = self._open_deck(vw, vh, dpr=1)
                try:
                    # 1. Measure #hudScopeC hit diameter in CSS px around peak 0
                    hud_hit = page.evaluate(
                        """() => {
                            setView('hud');
                            if (typeof hudScopeLoop === 'function') hudScopeLoop();
                            var sc = document.getElementById('hudScopeC');
                            var r = sc.getBoundingClientRect();
                            var pk = window.HUD_PEAKS[0];
                            var sx = r.width / window.HUD_SCOPE_PLOT.W;
                            var cx = r.left + pk.x * sx;
                            var cy = r.top + (window.HUD_SCOPE_PLOT.SH * 0.5) * (r.height / window.HUD_SCOPE_PLOT.H);
                            var leftMax = 0, rightMax = 0;
                            for (var dx = 0; dx <= 40; dx++) {
                                sc.onmousemove({ clientX: cx - dx, clientY: cy });
                                if (window.HUD_HOVER === pk.c.skey) leftMax = dx;
                                sc.onmousemove({ clientX: cx + dx, clientY: cy });
                                if (window.HUD_HOVER === pk.c.skey) rightMax = dx;
                            }
                            sc.onmouseleave();
                            return { leftMax: leftMax, rightMax: rightMax, diameterCssPx: leftMax + rightMax };
                        }"""
                    )
                    self.assertGreaterEqual(
                        hud_hit["diameterCssPx"],
                        24,
                        f"#hudScopeC hit diameter < 24 CSS px at {vw}x{vh}: {hud_hit}",
                    )

                    # 2. Measure #graphC hit diameter in CSS px around node 0
                    graph_hit = page.evaluate(
                        """() => {
                            setView('graph');
                            if (typeof loadGraph === 'function') loadGraph();
                            var gc = document.getElementById('graphC');
                            var r = gc.getBoundingClientRect();
                            var nd = window.GN.nodes[0];
                            var sx = r.width / (gc._logW || gc.width);
                            var sy = r.height / (gc._logH || gc.height);
                            var cx = r.left + nd.x * sx;
                            var cy = r.top + nd.y * sy;
                            var opened = null;
                            var origOpen = window.openDrawer;
                            window.openDrawer = function(k) { opened = k; };
                            var leftMax = 0, rightMax = 0;
                            try {
                                for (var dx = 0; dx <= 40; dx++) {
                                    opened = null;
                                    gc.onclick({ clientX: cx - dx, clientY: cy });
                                    if (opened === nd.k) leftMax = dx;
                                    opened = null;
                                    gc.onclick({ clientX: cx + dx, clientY: cy });
                                    if (opened === nd.k) rightMax = dx;
                                }
                            } finally {
                                window.openDrawer = origOpen;
                            }
                            return { leftMax: leftMax, rightMax: rightMax, diameterCssPx: leftMax + rightMax };
                        }"""
                    )
                    self.assertGreaterEqual(
                        graph_hit["diameterCssPx"],
                        24,
                        f"#graphC hit diameter < 24 CSS px at {vw}x{vh}: {graph_hit}",
                    )
                    self.assertEqual(errors, [], f"Console/page errors at {vw}x{vh}: {errors}")
                finally:
                    ctx.close()

    def test_resize_and_orientation_updates_hud_wf_and_graph_layout(self):
        ctx, page, errors = self._open_deck(960, 600, dpr=1)
        try:
            before = page.evaluate(
                """() => {
                    window.TM.on = false;
                    window.TM.play = false;
                    window.IS_CACHED = false;
                    window.lastMsg = Date.now();
                    if (typeof hudScopeLoop === 'function') hudScopeLoop();
                    // Seed several lit rows into HUD_WF before orientationchange
                    window.HUD_WF_TS -= 600;
                    if (typeof hudScopeLoop === 'function') hudScopeLoop();
                    var sc = document.getElementById('hudScopeC');
                    var spk = document.getElementById('spk');
                    var wf = window.HUD_WF;
                    var wctx = wf.getContext('2d');
                    var dpr = (typeof wf._dpr === 'number' && wf._dpr > 0) ? wf._dpr : 1;
                    var pL = Math.round(window.HUD_SCOPE_PLOT.pL * dpr);
                    var pR = Math.round(window.HUD_SCOPE_PLOT.pR * dpr);
                    var d = wctx.getImageData(pL, 0, Math.max(1, pR - pL), wf.height).data;
                    var litPlot = 0;
                    for (var i = 0; i < d.length; i += 4) {
                        if (d[i] > 10 || d[i + 1] > 10 || d[i + 2] > 10) litPlot++;
                    }
                    return {
                        w: sc.width,
                        wfW: wf.width,
                        wfH: wf.height,
                        pL: wf._pL,
                        pR: wf._pR,
                        litPlot: litPlot,
                        spkW: spk.width
                    };
                }"""
            )
            self.assertEqual(before["pL"], 56)
            self.assertGreater(before["litPlot"], 0)
            page.set_viewport_size({"width": 360, "height": 640})
            page.evaluate("window.dispatchEvent(new Event('orientationchange'));")
            page.wait_for_timeout(300)
            after = page.evaluate(
                """() => {
                    if (typeof hudScopeLoop === 'function') hudScopeLoop();
                    var sc = document.getElementById('hudScopeC');
                    var spk = document.getElementById('spk');
                    var wf = window.HUD_WF;
                    var wctx = wf.getContext('2d');
                    var dpr = (typeof wf._dpr === 'number' && wf._dpr > 0) ? wf._dpr : 1;
                    var pL = Math.round(window.HUD_SCOPE_PLOT.pL * dpr);
                    var pR = Math.round(window.HUD_SCOPE_PLOT.pR * dpr);
                    function countLit(x0, x1) {
                        if (x1 <= x0) return 0;
                        var d = wctx.getImageData(x0, 0, x1 - x0, wf.height).data;
                        var n = 0;
                        for (var i = 0; i < d.length; i += 4) {
                            if (d[i] > 10 || d[i + 1] > 10 || d[i + 2] > 10) n++;
                        }
                        return n;
                    }
                    return {
                        w: sc.width,
                        wfW: wf.width,
                        wfH: wf.height,
                        pL: wf._pL,
                        pR: wf._pR,
                        litPlot: countLit(pL, pR),
                        litLeftGutter: countLit(0, pL),
                        litRightMargin: countLit(pR, wf.width),
                        spkW: spk.width
                    };
                }"""
            )
            self.assertLess(after["w"], before["w"])
            self.assertEqual(after["wfW"], after["w"])
            self.assertEqual(after["pL"], 44)
            self.assertGreater(after["litPlot"], 0)
            self.assertEqual(after["litLeftGutter"], 0)
            self.assertEqual(after["litRightMargin"], 0)
            self.assertLess(after["spkW"], before["spkW"])

            # Verify #phyBig resizes on viewport change
            page.evaluate("setView('lte');")
            page.wait_for_timeout(150)
            pb_narrow = page.evaluate("() => document.getElementById('phyBig').width")
            page.set_viewport_size({"width": 960, "height": 600})
            page.wait_for_timeout(300)
            pb_wide = page.evaluate("() => document.getElementById('phyBig').width")
            self.assertGreater(pb_wide, pb_narrow)

            # Verify #dwC resizes when #drawer is open and viewport changes
            page.evaluate("openDrawer('w:aa:bb:cc:dd:ee:01');")
            page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'", timeout=5000)
            page.wait_for_timeout(150)
            dw_wide = page.evaluate("() => document.getElementById('dwC').width")
            page.set_viewport_size({"width": 360, "height": 640})
            page.evaluate("window.dispatchEvent(new Event('resize'));")
            page.wait_for_timeout(300)
            dw_narrow = page.evaluate("() => document.getElementById('dwC').width")
            self.assertLess(dw_narrow, dw_wide)
            page.evaluate("if (typeof closeDrawer === 'function') closeDrawer();")

            # Verify graph re-layouts cleanly on width change
            page.evaluate("setView('graph'); if (typeof loadGraph === 'function') loadGraph();")
            page.wait_for_timeout(150)
            g_narrow = page.evaluate("() => ({ w: document.getElementById('graphC').width, lw: window.GN.layoutW })")
            self.assertEqual(g_narrow["w"], g_narrow["lw"])

            page.set_viewport_size({"width": 960, "height": 600})
            page.wait_for_timeout(300)
            g_wide = page.evaluate("() => ({ w: document.getElementById('graphC').width, lw: window.GN.layoutW })")
            self.assertGreater(g_wide["w"], g_narrow["w"])
            self.assertEqual(g_wide["w"], g_wide["lw"])
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_dpr_scaling_capped_at_2x(self):
        for dpr, expected_ratio in ((2, 2.0), (3, 2.0)):
            for vw, vh in TARGET_VIEWPORTS:
                with self.subTest(dpr=dpr, viewport=f"{vw}x{vh}"):
                    ctx, page, errors = self._open_deck(vw, vh, dpr=dpr)
                    try:
                        # HUD: #hudScopeC, #spk, and HUD_WF
                        hud_m = page.evaluate(
                            """() => {
                                if (typeof hudScopeLoop === 'function') hudScopeLoop();
                                var ids = ['hudScopeC', 'spk'];
                                var out = {};
                                for (var i = 0; i < ids.length; i++) {
                                    var cv = document.getElementById(ids[i]);
                                    var r = cv.getBoundingClientRect();
                                    out[ids[i]] = {
                                        attrW: cv.width,
                                        attrH: cv.height,
                                        logW: cv._logW,
                                        logH: cv._logH,
                                        cssW: r.width,
                                        cssH: r.height,
                                        dprUsed: cv._dpr
                                    };
                                }
                                var sc = document.getElementById('hudScopeC');
                                var wh = window.HUD_SCOPE_PLOT.H - window.HUD_SCOPE_PLOT.SH - 2;
                                out.hudWf = {
                                    wfW: window.HUD_WF.width,
                                    wfH: window.HUD_WF.height,
                                    wfDpr: window.HUD_WF._dpr,
                                    expectedWfH: Math.round(wh * sc._dpr)
                                };
                                return out;
                            }"""
                        )
                        for cid in ("hudScopeC", "spk"):
                            m = hud_m[cid]
                            self.assertEqual(m["dprUsed"], expected_ratio, f"#{cid} dprUsed at {vw}x{vh}@dpr{dpr}: {m}")
                            self.assertAlmostEqual(m["logW"] / m["cssW"], 1.0, delta=0.02, msg=f"#{cid} logW/cssW: {m}")
                            self.assertAlmostEqual(m["attrW"] / m["cssW"], expected_ratio, delta=0.03, msg=f"#{cid} attrW/cssW: {m}")
                        wf_m = hud_m["hudWf"]
                        self.assertEqual(wf_m["wfDpr"], expected_ratio)
                        self.assertEqual(wf_m["wfW"], hud_m["hudScopeC"]["attrW"])
                        self.assertEqual(wf_m["wfH"], wf_m["expectedWfH"])

                        # LTE: #phyBig
                        page.evaluate("setView('lte');")
                        page.wait_for_timeout(150)
                        pb_m = page.evaluate(
                            """() => {
                                var cv = document.getElementById('phyBig');
                                var r = cv.getBoundingClientRect();
                                return { attrW: cv.width, logW: cv._logW, cssW: r.width, dprUsed: cv._dpr };
                            }"""
                        )
                        self.assertEqual(pb_m["dprUsed"], expected_ratio, f"#phyBig dprUsed at {vw}x{vh}@dpr{dpr}: {pb_m}")
                        self.assertAlmostEqual(pb_m["logW"] / pb_m["cssW"], 1.0, delta=0.02, msg=f"#phyBig logW/cssW: {pb_m}")
                        self.assertAlmostEqual(pb_m["attrW"] / pb_m["cssW"], expected_ratio, delta=0.03, msg=f"#phyBig attrW/cssW: {pb_m}")

                        # Drawer: #dwC
                        page.evaluate("openDrawer('w:aa:bb:cc:dd:ee:01');")
                        page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'", timeout=5000)
                        page.wait_for_timeout(150)
                        dw_m = page.evaluate(
                            """() => {
                                var cv = document.getElementById('dwC');
                                var r = cv.getBoundingClientRect();
                                return { attrW: cv.width, logW: cv._logW, cssW: r.width, dprUsed: cv._dpr };
                            }"""
                        )
                        self.assertEqual(dw_m["dprUsed"], expected_ratio, f"#dwC dprUsed at {vw}x{vh}@dpr{dpr}: {dw_m}")
                        self.assertAlmostEqual(dw_m["logW"] / dw_m["cssW"], 1.0, delta=0.02, msg=f"#dwC logW/cssW: {dw_m}")
                        self.assertAlmostEqual(dw_m["attrW"] / dw_m["cssW"], expected_ratio, delta=0.03, msg=f"#dwC attrW/cssW: {dw_m}")
                        self.assertEqual(errors, [])
                    finally:
                        ctx.close()

    def test_hud_wf_backing_matches_2x_dpr_across_mobile_and_tablet_viewports(self):
        for vw, vh in ((390, 844), (430, 932), (1280, 800)):
            with self.subTest(viewport=f"{vw}x{vh}@2x"):
                ctx, page, errors = self._open_deck(vw, vh, dpr=2)
                try:
                    m = page.evaluate(
                        """() => {
                            if (typeof hudScopeLoop === 'function') hudScopeLoop();
                            var sc = document.getElementById('hudScopeC');
                            var wh = window.HUD_SCOPE_PLOT.H - window.HUD_SCOPE_PLOT.SH - 2;
                            return {
                                scW: sc.width,
                                scDpr: sc._dpr,
                                wfW: window.HUD_WF.width,
                                wfH: window.HUD_WF.height,
                                wfLogW: window.HUD_WF._logW,
                                wfLogH: window.HUD_WF._logH,
                                wfDpr: window.HUD_WF._dpr,
                                expectedWfW: Math.round(window.HUD_SCOPE_PLOT.W * 2),
                                expectedWfH: Math.round(wh * 2),
                                logW: window.HUD_SCOPE_PLOT.W,
                                logWH: wh
                            };
                        }"""
                    )
                    self.assertEqual(m["scDpr"], 2)
                    self.assertEqual(m["wfDpr"], 2)
                    self.assertEqual(m["wfW"], m["scW"])
                    self.assertEqual(m["wfW"], m["expectedWfW"])
                    self.assertEqual(m["wfH"], m["expectedWfH"])
                    self.assertEqual(m["wfLogW"], m["logW"])
                    self.assertEqual(m["wfLogH"], m["logWH"])
                    self.assertEqual(errors, [])
                finally:
                    ctx.close()

    def test_wifi_heatmap_no_height_thrash_on_tab_switch_and_resize(self):
        chans_36 = [
            1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11,
            36, 40, 44, 48, 52, 56, 60, 64,
            100, 104, 108, 112, 116, 120, 124, 128, 132, 136, 140, 144,
            149, 153, 157, 161, 165,
        ]
        expected_css_h = 30 + len(chans_36) * 12  # 462px

        for dpr in (1, 2):
            with self.subTest(dpr=dpr):
                ctx, page, errors = self._open_deck(960, 600, dpr=dpr)
                try:
                    now_s = int(time.time())
                    heat_36 = {
                        "t0": now_s - 6 * 3600,
                        "ts": now_s,
                        "bucket": 300,
                        "chans": chans_36,
                        "grid": {str(ch): [1, 2, 0, 3, 2, 1] * 12 for ch in chans_36},
                    }
                    heat_36_body = json.dumps(heat_36)

                    def _fulfill_heat(route):
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=heat_36_body,
                        )

                    page.route("**/api/heat*", _fulfill_heat)
                    page.evaluate(
                        """() => {
                            var cv = document.getElementById('heatC');
                            var desc = Object.getOwnPropertyDescriptor(HTMLCanvasElement.prototype, 'height');
                            window.__heatHeightWrites = [];
                            Object.defineProperty(cv, 'height', {
                                configurable: true,
                                get: function() { return desc.get.call(this); },
                                set: function(v) {
                                    window.__heatHeightWrites.push(v);
                                    return desc.set.call(this, v);
                                }
                            });
                        }"""
                    )

                    # Initial switch to wifi: pre-data height must stay >= 240*dpr, then settle at 462*dpr
                    page.evaluate("() => { setView('wifi'); if (typeof drawHeat === 'function') drawHeat(); }")
                    page.wait_for_function(
                        "(expected) => document.getElementById('heatC').height === expected",
                        arg=expected_css_h * dpr,
                        timeout=5000,
                    )
                    page.wait_for_timeout(100)
                    init_state = page.evaluate(
                        "() => ({ h: document.getElementById('heatC').height, logH: document.getElementById('heatC')._logH, writes: window.__heatHeightWrites.slice() })"
                    )
                    self.assertEqual(init_state["h"], expected_css_h * dpr)
                    self.assertEqual(init_state["logH"], expected_css_h)
                    self.assertTrue(
                        all(w >= 240 * dpr for w in init_state["writes"]),
                        f"#heatC dropped below 240px default on initial load (dpr={dpr}): {init_state}",
                    )

                    # Tab switch away and back to wifi: zero height writes
                    page.evaluate(
                        """() => {
                            window.__heatHeightWrites = [];
                            setView('hud');
                            setView('wifi');
                        }"""
                    )
                    page.wait_for_timeout(150)
                    tab_state = page.evaluate(
                        "() => ({ h: document.getElementById('heatC').height, writes: window.__heatHeightWrites.slice() })"
                    )
                    self.assertEqual(tab_state["h"], expected_css_h * dpr)
                    self.assertEqual(
                        tab_state["writes"],
                        [],
                        f"#heatC thrashed height on tab switch (dpr={dpr}): {tab_state}",
                    )

                    # Viewport width change + orientationchange: at most 1 write, always at expected target height
                    page.evaluate("() => { window.__heatHeightWrites = []; }")
                    page.set_viewport_size({"width": 600, "height": 960})
                    page.evaluate("() => { window.dispatchEvent(new Event('orientationchange')); }")
                    page.wait_for_timeout(300)
                    resize_state = page.evaluate(
                        "() => ({ h: document.getElementById('heatC').height, logH: document.getElementById('heatC')._logH, writes: window.__heatHeightWrites.slice() })"
                    )
                    self.assertEqual(resize_state["h"], expected_css_h * dpr)
                    self.assertEqual(resize_state["logH"], expected_css_h)
                    self.assertLessEqual(
                        len(resize_state["writes"]),
                        1,
                        f"#heatC wrote height more than once on resize (dpr={dpr}): {resize_state}",
                    )
                    self.assertTrue(
                        all(w == expected_css_h * dpr for w in resize_state["writes"]),
                        f"#heatC wrote mismatched height on resize (dpr={dpr}): {resize_state}",
                    )

                    # Same-width resize event: zero height writes
                    page.evaluate(
                        """() => {
                            window.__heatHeightWrites = [];
                            window.dispatchEvent(new Event('resize'));
                        }"""
                    )
                    page.wait_for_timeout(300)
                    same_w_state = page.evaluate(
                        "() => ({ h: document.getElementById('heatC').height, writes: window.__heatHeightWrites.slice() })"
                    )
                    self.assertEqual(same_w_state["h"], expected_css_h * dpr)
                    self.assertEqual(
                        same_w_state["writes"],
                        [],
                        f"#heatC wrote height on same-width resize (dpr={dpr}): {same_w_state}",
                    )
                    self.assertEqual(errors, [])
                finally:
                    ctx.close()


if __name__ == "__main__":
    unittest.main()
