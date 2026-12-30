#!/usr/bin/env python3
"""Playwright layout regression tests for tablet/mobile/desktop flex containment and table overflow."""

import os
import re
import shutil
import subprocess
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional in minimal Python-only environments
    sync_playwright = None

ALL_VIEWS = ("hud", "wifi", "lte", "alr", "fx", "field", "pres", "graph", "act")

VIEW_CANVASES = {
    "hud": ("hudScopeC", "tlc", "opCanvas", "spk"),
    "wifi": ("heatC",),
    "lte": ("phyBig", "lteC"),
    "fx": ("wf", "heat"),
    "field": ("field",),
    "graph": ("graphC", "sigC"),
}

TABLET_LANDSCAPE_VIEWPORTS = ((960, 600), (1024, 600))
ALL_VIEWPORTS = (
    (960, 600),
    (1024, 600),
    (768, 1024),
    (600, 960),
    (1280, 800),
)


class TestChrome56CssGuardrails(unittest.TestCase):
    def test_no_post_chrome_56_layout_primitives_in_style_block(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        style_match = re.search(r"<style>(.*?)</style>", html, re.DOTALL)
        self.assertIsNotNone(style_match, "Expected <style> block in deck/index.html")
        css = style_match.group(1)
        forbidden = (
            (r"\bdisplay\s*:\s*grid\b", "CSS Grid"),
            (r"(?<![a-zA-Z-])gap\s*:", "flexbox/grid gap"),
            (r"(?<![a-zA-Z-])inset\s*:", "CSS inset"),
            (r"\bclamp\s*\(", "CSS clamp()"),
            (r"(?<![a-zA-Z-])min\s*\(", "CSS min()"),
            (r"(?<![a-zA-Z-])max\s*\(", "CSS max()"),
            (r":focus-visible\b", "CSS :focus-visible"),
        )
        for pattern, label in forbidden:
            self.assertIsNone(
                re.search(pattern, css),
                f"Forbidden Chrome 56 CSS feature detected ({label})",
            )

    def test_no_css_inset_in_map_es56_shell_and_core(self):
        inset_prop = re.compile(r"(?<![a-zA-Z-])inset\s*:")

        with open(os.path.join(DECK_DIR, "map_es56.html"), "r", encoding="utf-8") as fh:
            map_html = fh.read()
        style_blocks = re.findall(r"<style>(.*?)</style>", map_html, re.DOTALL)
        self.assertGreaterEqual(len(style_blocks), 2, "Expected <style> blocks in deck/map_es56.html")
        combined_map_css = "\n".join(style_blocks)
        self.assertIsNone(
            inset_prop.search(combined_map_css),
            "Forbidden Chrome 56 CSS inset declaration detected in deck/map_es56.html",
        )
        self.assertIn("#amap-root{position:fixed;top:0;right:0;bottom:0;left:0}", combined_map_css)
        self.assertIn(".amap,.amap #stage::after,.amap svg.map{top:0;right:0;bottom:0;left:0}", combined_map_css)

        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as fh:
            amap_js = fh.read()
        style_match = re.search(r"const\s+STYLE\s*=\s*`(.*?)`;", amap_js, re.DOTALL)
        self.assertIsNotNone(style_match, "Expected STYLE template literal in deck/amap_es56.js")
        amap_css = style_match.group(1)
        forbidden_amap_css = (
            (r"(?<![a-zA-Z-])inset\s*:", "CSS inset"),
            (r"(?<![a-zA-Z-])transform-box\s*:", "CSS transform-box"),
            (r"(?<![a-zA-Z-])gap\s*:", "flexbox/grid gap"),
            (r"(?<![a-zA-Z-])backdrop-filter\s*:", "CSS backdrop-filter"),
        )
        for pattern, label in forbidden_amap_css:
            self.assertIsNone(
                re.search(pattern, amap_css),
                f"Forbidden Chrome 56 CSS feature detected ({label}) in deck/amap_es56.js STYLE",
            )
        self.assertIn("box-shadow:inset 0 0 0 1px", amap_css)
        self.assertIsNone(
            re.search(r"\.flatMap\s*\(", amap_js),
            "Forbidden Array.prototype.flatMap call detected in deck/amap_es56.js",
        )
        for snippet in (
            ".amap .item>*+*:not(.lvl){margin-left:10px}",
            ".amap #sheet .hd>*{margin:0 12px 4px 0}",
            ".amap .row>*{margin:0 8px 8px 0}",
            ".amap .swatches>*{margin:0 7px 7px 0}",
            ".amap .achips>*{margin:0 6px 6px 0}",
            ".amap .trow>*+*{margin-left:8px}",
        ):
            self.assertIn(snippet, amap_css, f"Missing Chrome 56 margin rule {snippet} in deck/amap_es56.js STYLE")
        for removed in (
            ".amap .item>*+*{margin-left:10px}",
            ".amap #sheet .hd>*+*{margin-left:12px}",
            ".amap .row>*+*{margin-left:8px}",
            ".amap .swatches>*+*{margin-left:7px}",
            ".amap .trow>*+*{margin-left:8px}",
        ):
            self.assertNotIn(
                removed,
                combined_map_css,
                f"Redundant margin override {removed} in deck/map_es56.html would double spacing",
            )

    def test_hass_bridge_save_layout_works_without_flatmap(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        amap_path = os.path.join(DECK_DIR, "amap_es56.js")
        js_harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const src = fs.readFileSync(process.argv[1], "utf8");
const start = src.indexOf("class HassBridge {");
const end = src.indexOf("class ApartmentMapCard ");
assert(start >= 0 && end > start, "Could not locate HassBridge class in amap_es56.js");
const classSrc = src.slice(start, end);

// Simulate Chrome 56 where Array.prototype.flatMap does not exist.
const ctx = vm.createContext({ Promise, Array, Error });
vm.runInContext("delete Array.prototype.flatMap;\n" + classSrc + "\nthis.HassBridge = HassBridge;", ctx);
const HassBridge = ctx.HassBridge;

(async () => {
  // 1. views[0].cards takes precedence over views[0].sections
  let saved = null;
  const conf1 = {
    views: [{
      cards: [{ type: "custom:apartment-map-card", id: "from-cards" }],
      sections: [{ cards: [{ type: "custom:apartment-map-card", id: "from-sections" }] }]
    }]
  };
  const card1 = {
    urlPath: "lovelace",
    _layoutWritten: false,
    hass: {
      async callWS(msg) {
        if (msg.type === "lovelace/config") return conf1;
        if (msg.type === "lovelace/config/save") { saved = msg; return {}; }
        throw new Error("unexpected WS: " + msg.type);
      }
    }
  };
  const b1 = new HassBridge(null, card1);
  await b1.saveLayout({ rooms: ["r1"] });
  assert.strictEqual(card1._layoutWritten, true);
  assert.deepStrictEqual(conf1.views[0].cards[0].layout, { rooms: ["r1"] });
  assert.strictEqual(conf1.views[0].sections[0].cards[0].layout, undefined);
  assert.strictEqual(saved.url_path, "lovelace");

  // 2. views[0].sections fallback handles null/missing sections and undefined cards
  const conf2 = {
    views: [{
      sections: [
        null,
        {},
        { cards: [{ type: "markdown" }] },
        { cards: [{ type: "custom:apartment-map-card", id: "sec-card" }] }
      ]
    }]
  };
  const card2 = {
    urlPath: "home",
    _layoutWritten: false,
    hass: {
      async callWS(msg) {
        if (msg.type === "lovelace/config") return conf2;
        if (msg.type === "lovelace/config/save") return {};
        throw new Error("unexpected WS: " + msg.type);
      }
    }
  };
  const b2 = new HassBridge(null, card2);
  await b2.saveLayout({ rooms: ["r2"] });
  assert.strictEqual(card2._layoutWritten, true);
  assert.deepStrictEqual(conf2.views[0].sections[3].cards[0].layout, { rooms: ["r2"] });

  // 3. Missing views/sections throws card-not-found rather than TypeError
  const card3 = {
    urlPath: "empty",
    _layoutWritten: false,
    hass: {
      async callWS() { return { views: [{}] }; }
    }
  };
  const b3 = new HassBridge(null, card3);
  let threw = "";
  try {
    await b3.saveLayout({});
  } catch (e) {
    threw = e.message;
  }
  assert(threw.indexOf("card not found") >= 0, "Expected card not found error, got: " + threw);
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
        proc = subprocess.run(
            [node, "-e", js_harness, amap_path],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"HassBridge.saveLayout Chrome 56 test failed:\n{proc.stdout}\n{proc.stderr}",
        )

    def test_scrollable_region_focus_rules_and_field_exclusion(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html = fh.read()
        style_match = re.search(r"<style>(.*?)</style>", html, re.DOTALL)
        self.assertIsNotNone(style_match)
        css = style_match.group(1)
        for selector in (".scroll-region:focus", ".view:focus", ".tbl-scroll:focus", ".ovl:focus"):
            self.assertIn(selector, css, f"Missing focus selector {selector}")
        self.assertRegex(css, r"outline-offset\s*:\s*-2px")
        field_tag = re.search(r'<div[^>]*id="v-field"[^>]*>', html)
        self.assertIsNotNone(field_tag, "Expected #v-field markup")
        self.assertNotIn("tabindex=", field_tag.group(0), "#v-field must not set tabindex")


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestTabletLayoutOverflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_token = deck_server.AUTH_TOKEN
        cls.token = "tablet-layout-test-token-0123456789"
        deck_server.AUTH_TOKEN = cls.token

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        launch_kwargs = {"headless": True, "args": ["--no-sandbox"]}
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "browser", None) is not None:
            cls.browser.close()
        if getattr(cls, "pw", None) is not None:
            cls.pw.stop()
        if getattr(cls, "httpd", None) is not None:
            cls.httpd.shutdown()
            cls.httpd.server_close()
        deck_server.AUTH_TOKEN = cls._orig_token

    def _open_deck(self, width, height):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        page = context.new_page()
        page.goto(
            f"{self.base_url}/?deck_token={self.token}",
            wait_until="domcontentloaded",
            timeout=15000,
        )
        page.wait_for_selector("#main", timeout=10000)
        # Dismiss cold-boot splash so the deck workspace is immediately interactive.
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                if (typeof renderActs === 'function') renderActs();
            }"""
        )
        page.wait_for_timeout(120)
        return context, page

    def _switch_view(self, page, view_name):
        page.evaluate(
            """(v) => {
                var tab = document.querySelector('#tabs .tab[data-v="' + v + '"]');
                if (tab) {
                    try {
                        tab.click();
                    } catch (e) {
                        var vs = document.querySelectorAll('.view');
                        for (var i = 0; i < vs.length; i++) vs[i].classList.remove('on');
                        var el = document.getElementById('v-' + v);
                        if (el) el.classList.add('on');
                    }
                }
            }""",
            view_name,
        )
        page.wait_for_timeout(80)

    def _measure_view(self, page, view_name):
        canvases = list(VIEW_CANVASES.get(view_name, ()))
        return page.evaluate(
            """(args) => {
                var vw = window.innerWidth;
                var vh = window.innerHeight;
                var main = document.getElementById('main');
                var ws = document.getElementById('workspace');
                var mainStyle = getComputedStyle(main);
                var wsStyle = getComputedStyle(ws);
                var mainRect = main.getBoundingClientRect();
                var wsRect = ws.getBoundingClientRect();
                var docScrollW = document.documentElement.scrollWidth;
                var docScrollH = document.documentElement.scrollHeight;

                var canvasMetrics = {};
                for (var i = 0; i < args.canvases.length; i++) {
                    var id = args.canvases[i];
                    var el = document.getElementById(id);
                    if (!el) continue;
                    var r = el.getBoundingClientRect();
                    var cs = getComputedStyle(el);
                    var contentW = r.width - parseFloat(cs.borderLeftWidth) - parseFloat(cs.borderRightWidth);
                    var contentH = r.height - parseFloat(cs.borderTopWidth) - parseFloat(cs.borderBottomWidth);
                    canvasMetrics[id] = {
                        width: r.width,
                        height: r.height,
                        contentW: contentW,
                        contentH: contentH,
                        right: r.right,
                        attrW: el.width,
                        attrH: el.height,
                        clipPx: Math.max(0, r.right - vw),
                        mainOverflowPx: Math.max(0, r.right - mainRect.right)
                    };
                }

                var tblMetrics = [];
                var activeView = document.querySelector('.view.on');
                if (activeView) {
                    var tbls = activeView.querySelectorAll('.tbl-scroll');
                    for (var j = 0; j < tbls.length; j++) {
                        var t = tbls[j];
                        var tr = t.getBoundingClientRect();
                        tblMetrics.push({
                            clientWidth: t.clientWidth,
                            scrollWidth: t.scrollWidth,
                            canScrollX: t.scrollWidth > t.clientWidth,
                            right: tr.right,
                            clipPx: Math.max(0, tr.right - vw),
                            mainOverflowPx: Math.max(0, tr.right - mainRect.right)
                        });
                    }
                }

                var actMetrics = null;
                if (args.view === 'act') {
                    var grid = document.getElementById('actGrid');
                    var gr = grid.getBoundingClientRect();
                    var cells = grid.querySelectorAll('.actcell');
                    var maxCellRight = 0;
                    for (var k = 0; k < cells.length; k++) {
                        var cr = cells[k].getBoundingClientRect();
                        if (cr.right > maxCellRight) maxCellRight = cr.right;
                    }
                    actMetrics = {
                        count: cells.length,
                        gridRight: gr.right,
                        gridClipPx: Math.max(0, gr.right - vw),
                        maxCellRight: maxCellRight,
                        cellClipPx: Math.max(0, maxCellRight - vw),
                        cellMainOverflowPx: Math.max(0, maxCellRight - mainRect.right)
                    };
                }

                return {
                    vw: vw,
                    vh: vh,
                    docScrollW: docScrollW,
                    docScrollH: docScrollH,
                    wsRight: wsRect.right,
                    wsFlexDir: wsStyle.flexDirection,
                    mainRight: mainRect.right,
                    mainWidth: mainRect.width,
                    mainHeight: mainRect.height,
                    mainClipPx: Math.max(0, mainRect.right - vw),
                    mainFlexShrink: mainStyle.flexShrink,
                    mainFlexBasis: mainStyle.flexBasis,
                    mainOverflowX: mainStyle.overflowX,
                    mainOverflowY: mainStyle.overflowY,
                    canvases: canvasMetrics,
                    tables: tblMetrics,
                    act: actMetrics
                };
            }""",
            {"view": view_name, "canvases": canvases},
        )

    def test_zero_horizontal_clipping_across_all_viewports_and_views(self):
        tol = 0.5
        for width, height in ALL_VIEWPORTS:
            context, page = self._open_deck(width, height)
            try:
                for view_name in ALL_VIEWS:
                    with self.subTest(viewport=f"{width}x{height}", view=view_name):
                        self._switch_view(page, view_name)
                        m = self._measure_view(page, view_name)

                        self.assertLessEqual(
                            m["docScrollW"],
                            width + tol,
                            f"Document horizontal overflow at {width}x{height} on {view_name}: {m}",
                        )
                        self.assertLessEqual(
                            m["mainClipPx"],
                            tol,
                            f"#main clipped on right at {width}x{height} on {view_name}: {m}",
                        )
                        self.assertGreater(
                            m["mainHeight"],
                            100,
                            f"#main collapsed vertically at {width}x{height} on {view_name}: {m}",
                        )

                        if (width, height) in TABLET_LANDSCAPE_VIEWPORTS:
                            self.assertEqual(m["wsFlexDir"], "row")
                            self.assertEqual(m["mainFlexShrink"], "1")
                            self.assertEqual(m["mainFlexBasis"], "0px")
                            self.assertAlmostEqual(m["mainRight"], width, delta=1.0)
                        elif width == 600:
                            self.assertEqual(m["wsFlexDir"], "column")
                            self.assertEqual(m["mainFlexShrink"], "0")
                            self.assertEqual(m["mainFlexBasis"], "auto")
                            self.assertGreaterEqual(m["docScrollH"], height)

                        for cid, cm in m["canvases"].items():
                            self.assertGreater(cm["width"], 0, f"Canvas #{cid} has zero width")
                            self.assertGreater(cm["height"], 0, f"Canvas #{cid} has zero height")
                            self.assertLessEqual(
                                cm["clipPx"],
                                tol,
                                f"Canvas #{cid} clipped at {width}x{height} on {view_name}: {cm}",
                            )
                            self.assertLessEqual(
                                cm["mainOverflowPx"],
                                tol,
                                f"Canvas #{cid} overflowed #main at {width}x{height} on {view_name}: {cm}",
                            )
                            expected_ratio = cm["attrW"] / cm["attrH"]
                            actual_ratio = cm["contentW"] / cm["contentH"]
                            rel_err = abs(actual_ratio - expected_ratio) / expected_ratio
                            self.assertLess(
                                rel_err,
                                0.02,
                                f"Canvas #{cid} aspect ratio distorted at {width}x{height}: {cm}",
                            )

                        for tm in m["tables"]:
                            self.assertLessEqual(
                                tm["clipPx"],
                                tol,
                                f".tbl-scroll clipped at {width}x{height} on {view_name}: {tm}",
                            )
                            self.assertLessEqual(
                                tm["mainOverflowPx"],
                                tol,
                                f".tbl-scroll overflowed #main at {width}x{height} on {view_name}: {tm}",
                            )

                        if view_name == "act":
                            self.assertEqual(m["act"]["count"], 9)
                            self.assertLessEqual(m["act"]["gridClipPx"], tol)
                            self.assertLessEqual(m["act"]["cellClipPx"], tol)
                            self.assertLessEqual(m["act"]["cellMainOverflowPx"], tol)
            finally:
                context.close()

    def test_768x1024_table_scroll_containers_enable_horizontal_scroll(self):
        context, page = self._open_deck(768, 1024)
        try:
            for view_name in ("hud", "wifi"):
                with self.subTest(view=view_name):
                    self._switch_view(page, view_name)
                    m = self._measure_view(page, view_name)
                    self.assertEqual(len(m["tables"]), 1, f"Expected 1 .tbl-scroll in {view_name}")
                    tm = m["tables"][0]
                    self.assertTrue(
                        tm["canScrollX"],
                        f"Expected scrollWidth > clientWidth at 768x1024 on {view_name}: {tm}",
                    )
                    self.assertLessEqual(tm["clipPx"], 0.5)
                    self.assertLessEqual(tm["mainOverflowPx"], 0.5)
        finally:
            context.close()

    def _find_overflowing_containers(self, page):
        return page.evaluate(
            """() => {
                var results = [];
                var els = document.querySelectorAll('#stage *');
                for (var i = 0; i < els.length; i++) {
                    var el = els[i];
                    var cs = getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                    var r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0) continue;
                    var canY = (cs.overflowY === 'auto' || cs.overflowY === 'scroll') && (el.scrollHeight > el.clientHeight + 1);
                    var canX = (cs.overflowX === 'auto' || cs.overflowX === 'scroll') && (el.scrollWidth > el.clientWidth + 1);
                    if (!canY && !canX) continue;
                    results.push({
                        tag: el.tagName.toLowerCase(),
                        id: el.id || '',
                        cls: el.className || '',
                        tabindex: el.getAttribute('tabindex'),
                        ariaLabel: el.getAttribute('aria-label') || '',
                        canY: canY,
                        canX: canX,
                        scrollHeight: el.scrollHeight,
                        clientHeight: el.clientHeight,
                        scrollWidth: el.scrollWidth,
                        clientWidth: el.clientWidth
                    });
                }
                return results;
            }"""
        )

    def _tab_until_focused(self, page, selector, max_tabs=80):
        page.evaluate("() => { if (document.activeElement) document.activeElement.blur(); document.body.focus(); }")
        for _ in range(max_tabs):
            page.keyboard.press("Tab")
            matched = page.evaluate(
                """(sel) => {
                    var target = document.querySelector(sel);
                    return !!target && document.activeElement === target;
                }""",
                selector,
            )
            if matched:
                return True
        return False

    def _get_focus_outline(self, page, selector):
        return page.evaluate(
            """(sel) => {
                var el = document.querySelector(sel);
                if (!el) return null;
                var cs = getComputedStyle(el);
                return {
                    isFocused: document.activeElement === el,
                    outlineStyle: cs.outlineStyle,
                    outlineWidth: parseFloat(cs.outlineWidth) || 0,
                    outlineOffset: cs.outlineOffset,
                    outlineColor: cs.outlineColor,
                    hasScrollRegionClass: el.classList.contains('scroll-region'),
                    tabindex: el.getAttribute('tabindex'),
                    ariaLabel: el.getAttribute('aria-label') || ''
                };
            }""",
            selector,
        )

    def test_scrollable_regions_focusable_with_visible_outline_and_arrow_scroll(self):
        for width, height in ((1280, 800), (1024, 768)):
            context, page = self._open_deck(width, height)
            try:
                # 1. Verify every overflowing container across all views has tabindex="0" (axe scrollable-region-focusable).
                for view_name in ALL_VIEWS:
                    with self.subTest(viewport=f"{width}x{height}", view=view_name, check="overflow_tabindex"):
                        self._switch_view(page, view_name)
                        overflowing = self._find_overflowing_containers(page)
                        for item in overflowing:
                            self.assertEqual(
                                item["tabindex"],
                                "0",
                                f"Overflowing container missing tabindex='0' at {width}x{height} on {view_name}: {item}",
                            )
                            self.assertIn(
                                "scroll-region",
                                item["cls"].split(),
                                f"Overflowing container missing .scroll-region at {width}x{height} on {view_name}: {item}",
                            )
                            self.assertTrue(
                                item["ariaLabel"],
                                f"Overflowing container missing aria-label at {width}x{height} on {view_name}: {item}",
                            )

                # Confirm #v-field stays excluded from tabindex="0".
                field_tabindex = page.evaluate("() => document.getElementById('v-field').getAttribute('tabindex')")
                self.assertIsNone(field_tabindex)

                # 2. Verify Tab focus, visible outline, and Arrow-key scrolling on key views.
                for view_name, selector in (
                    ("hud", "#v-hud"),
                    ("hud", "#conWrap > .tbl-scroll"),
                    ("fx", "#v-fx"),
                    ("graph", "#v-graph"),
                ):
                    with self.subTest(viewport=f"{width}x{height}", view=view_name, selector=selector):
                        self._switch_view(page, view_name)
                        reached = self._tab_until_focused(page, selector)
                        self.assertTrue(
                            reached,
                            f"Could not reach {selector} via Tab at {width}x{height} on {view_name}",
                        )
                        style = self._get_focus_outline(page, selector)
                        self.assertIsNotNone(style)
                        self.assertTrue(style["isFocused"])
                        self.assertTrue(style["hasScrollRegionClass"])
                        self.assertEqual(style["tabindex"], "0")
                        self.assertEqual(style["outlineStyle"], "solid")
                        self.assertGreaterEqual(style["outlineWidth"], 2.0)
                        self.assertEqual(style["outlineOffset"], "-2px")
                        self.assertEqual(style["outlineColor"], "rgb(45, 204, 211)")

                        dims = page.evaluate(
                            """(sel) => {
                                var el = document.querySelector(sel);
                                el.scrollTop = 0;
                                el.scrollLeft = 0;
                                var cs = getComputedStyle(el);
                                return {
                                    canY: (cs.overflowY === 'auto' || cs.overflowY === 'scroll') && (el.scrollHeight > el.clientHeight + 1),
                                    canX: (cs.overflowX === 'auto' || cs.overflowX === 'scroll') && (el.scrollWidth > el.clientWidth + 1)
                                };
                            }""",
                            selector,
                        )
                        if dims["canY"]:
                            page.keyboard.press("ArrowDown")
                            page.wait_for_timeout(60)
                            top = page.evaluate("(sel) => document.querySelector(sel).scrollTop", selector)
                            self.assertGreater(
                                top,
                                0,
                                f"ArrowDown did not scroll {selector} at {width}x{height} on {view_name}",
                            )
                        if dims["canX"]:
                            page.keyboard.press("ArrowRight")
                            page.wait_for_timeout(60)
                            left = page.evaluate("(sel) => document.querySelector(sel).scrollLeft", selector)
                            self.assertGreater(
                                left,
                                0,
                                f"ArrowRight did not scroll {selector} at {width}x{height} on {view_name}",
                            )

                # 3. Verify #pal overlay is keyboard-focusable, shows focus ring, and scrolls with ArrowDown when overflowing.
                with self.subTest(viewport=f"{width}x{height}", overlay="#pal"):
                    self._switch_view(page, "hud")
                    page.evaluate(
                        """() => {
                            var pal = document.getElementById('pal');
                            var palL = document.getElementById('palL');
                            pal.style.display = 'block';
                            pal.style.maxHeight = '220px';
                            var rows = '';
                            for (var i = 0; i < 30; i++) rows += '<div class="pr">CONTACT-' + i + '</div>';
                            palL.innerHTML = rows;
                        }"""
                    )
                    overflowing = self._find_overflowing_containers(page)
                    pal_matches = [item for item in overflowing if item["id"] == "pal"]
                    self.assertEqual(len(pal_matches), 1, f"Expected #pal to overflow at {width}x{height}")
                    self.assertEqual(pal_matches[0]["tabindex"], "0")
                    reached = self._tab_until_focused(page, "#pal")
                    self.assertTrue(reached, f"Could not reach #pal via Tab at {width}x{height}")
                    style = self._get_focus_outline(page, "#pal")
                    self.assertEqual(style["outlineStyle"], "solid")
                    self.assertGreaterEqual(style["outlineWidth"], 2.0)
                    self.assertEqual(style["outlineOffset"], "-2px")
                    page.keyboard.press("ArrowDown")
                    try:
                        page.wait_for_function(
                            "() => document.getElementById('pal').scrollTop > 0",
                            timeout=2000,
                        )
                    except Exception:
                        pass
                    pal_top = page.evaluate("() => document.getElementById('pal').scrollTop")
                    self.assertGreater(pal_top, 0, f"ArrowDown did not scroll #pal at {width}x{height}")
            finally:
                context.close()

    def test_scope_head_single_line_labels_and_wrapping_across_viewports(self):
        tol = 0.5
        for width, height in ((1280, 800), (1440, 900), (1920, 1200)):
            with self.subTest(viewport=f"{width}x{height}"):
                context, page = self._open_deck(width, height)
                try:
                    self._switch_view(page, "hud")
                    metrics = page.evaluate(
                        """() => {
                            if (typeof OCC !== 'undefined') {
                                OCC['2.4G'] = 18;
                                OCC['SUB5'] = 7;
                                OCC['5G'] = 11;
                            }
                            if (typeof PRES !== 'undefined') PRES = 24;
                            if (typeof occStrip === 'function') occStrip();
                            if (typeof updateHudScope === 'function') {
                                var cons = [];
                                for (var i = 0; i < 12; i++) {
                                    cons.push({ sig: -42 - i, freq: 2412 + i * 5 });
                                }
                                updateHudScope(cons);
                            }

                            var head = document.getElementById('scopeHead');
                            var main = document.getElementById('main');
                            var headRect = head.getBoundingClientRect();
                            var mainRect = main.getBoundingClientRect();
                            var headStyle = getComputedStyle(head);

                            var title = head.querySelector('.sc-title');
                            var meta = head.querySelector('.sc-meta');
                            var key = head.querySelector('.sc-key');
                            var occ = document.getElementById('occ');

                            function box(el) {
                                var r = el.getBoundingClientRect();
                                return {
                                    top: r.top,
                                    bottom: r.bottom,
                                    left: r.left,
                                    right: r.right,
                                    width: r.width,
                                    height: r.height,
                                    text: (el.textContent || '').trim()
                                };
                            }

                            var obs = [];
                            var obEls = occ.querySelectorAll('.ob');
                            for (var j = 0; j < obEls.length; j++) {
                                var ob = obEls[j];
                                var kEl = ob.querySelector('.k');
                                obs.push({
                                    ob: box(ob),
                                    label: kEl ? box(kEl) : null
                                });
                            }

                            var childOverflows = [];
                            var children = head.children;
                            for (var c = 0; c < children.length; c++) {
                                if (children[c].hidden || window.getComputedStyle(children[c]).display === 'none') continue;
                                var cr = children[c].getBoundingClientRect();
                                if (
                                    cr.left < headRect.left - 0.5 ||
                                    cr.right > headRect.right + 0.5 ||
                                    cr.top < headRect.top - 0.5 ||
                                    cr.bottom > headRect.bottom + 0.5
                                ) {
                                    childOverflows.push({
                                        tag: children[c].tagName,
                                        cls: children[c].className,
                                        id: children[c].id,
                                        rect: { top: cr.top, bottom: cr.bottom, left: cr.left, right: cr.right }
                                    });
                                }
                            }

                            return {
                                head: {
                                    top: headRect.top,
                                    bottom: headRect.bottom,
                                    left: headRect.left,
                                    right: headRect.right,
                                    width: headRect.width,
                                    height: headRect.height,
                                    clientWidth: head.clientWidth,
                                    scrollWidth: head.scrollWidth,
                                    clientHeight: head.clientHeight,
                                    scrollHeight: head.scrollHeight,
                                    flexWrap: headStyle.flexWrap,
                                    mainOverflowPx: Math.max(0, headRect.right - mainRect.right)
                                },
                                title: box(title),
                                meta: box(meta),
                                key: box(key),
                                occ: box(occ),
                                obs: obs,
                                childOverflows: childOverflows
                            };
                        }"""
                    )

                    head = metrics["head"]
                    self.assertIn("ACTIVE CARRIERS", metrics["meta"]["text"])
                    self.assertIn("PEAK", metrics["meta"]["text"])
                    self.assertGreaterEqual(len(metrics["obs"]), 4, f"Expected populated #occ bars: {metrics}")

                    # Zero horizontal or vertical overflow on #scopeHead and its children.
                    self.assertLessEqual(
                        head["scrollWidth"],
                        head["clientWidth"] + tol,
                        f"#scopeHead horizontal overflow at {width}x{height}: {head}",
                    )
                    self.assertLessEqual(
                        head["scrollHeight"],
                        head["clientHeight"] + tol,
                        f"#scopeHead vertical overflow at {width}x{height}: {head}",
                    )
                    self.assertLessEqual(
                        head["mainOverflowPx"],
                        tol,
                        f"#scopeHead overflowed #main at {width}x{height}: {head}",
                    )
                    self.assertEqual(
                        metrics["childOverflows"],
                        [],
                        f"#scopeHead children overflowed container at {width}x{height}: {metrics}",
                    )

                    # Every header text/occupancy item must stay on a single line (height <= 16px).
                    for name in ("title", "meta", "key"):
                        item = metrics[name]
                        self.assertGreater(item["height"], 0, f".{name} collapsed at {width}x{height}")
                        self.assertLessEqual(
                            item["height"],
                            16.0,
                            f".{name} wrapped onto multiple lines at {width}x{height}: {item}",
                        )
                    for idx, entry in enumerate(metrics["obs"]):
                        ob = entry["ob"]
                        self.assertGreater(ob["height"], 0, f".ob[{idx}] collapsed at {width}x{height}")
                        self.assertLessEqual(
                            ob["height"],
                            16.0,
                            f".ob[{idx}] wrapped onto multiple lines at {width}x{height}: {entry}",
                        )
                        if entry["label"] is not None:
                            self.assertLessEqual(
                                entry["label"]["height"],
                                16.0,
                                f".ob[{idx}] .k wrapped onto multiple lines at {width}x{height}: {entry}",
                            )

                    if width <= 1600:
                        self.assertEqual(head["flexWrap"], "wrap")
                        self.assertGreater(head["height"], 34.0)
                        self.assertGreaterEqual(
                            metrics["occ"]["top"],
                            metrics["title"]["bottom"] - 1.0,
                            f"Expected #occ on second row at {width}x{height}: {metrics}",
                        )
                    else:
                        self.assertAlmostEqual(head["height"], 34.0, delta=0.5)
                        self.assertLess(
                            abs(metrics["occ"]["top"] - metrics["title"]["top"]),
                            8.0,
                            f"Expected single-row #scopeHead at {width}x{height}: {metrics}",
                        )
                finally:
                    context.close()

    def test_scope_head_wraps_without_overflow_at_200_percent_on_tablet(self):
        tol = 0.5
        viewports = ((600, 960), (960, 600))
        carrier_cases = (
            ("5_carriers_neg54", 5, -54, "5 ACTIVE CARRIERS", "PEAK -54 dBm"),
            ("24_carriers_neg108", 24, -108, "24 ACTIVE CARRIERS", "PEAK -108 dBm"),
            ("0_carriers_floor", 0, None, "0 ACTIVE CARRIERS", "PEAK FLOOR"),
        )
        for width, height in viewports:
            context, page = self._open_deck(width, height)
            try:
                self._switch_view(page, "hud")
                for root_px in ("16px", "32px"):
                    page.evaluate(
                        "(sz) => { document.documentElement.style.fontSize = sz; }",
                        root_px,
                    )
                    page.wait_for_timeout(80)
                    for case_name, count, peak_sig, expect_cnt, expect_peak in carrier_cases:
                        with self.subTest(
                            viewport=f"{width}x{height}",
                            root_font_size=root_px,
                            case=case_name,
                        ):
                            metrics = page.evaluate(
                                """(arg) => {
                                    if (typeof OCC !== 'undefined') {
                                        OCC['2.4G'] = 18;
                                        OCC['SUB5'] = 7;
                                        OCC['5G'] = 11;
                                    }
                                    if (typeof PRES !== 'undefined') PRES = 24;
                                    if (typeof occStrip === 'function') occStrip();
                                    var cons = [];
                                    for (var i = 0; i < arg.count; i++) {
                                        cons.push({ sig: arg.peakSig - i, freq: 2412 + (i % 12) * 5 });
                                    }
                                    if (typeof updateHudScope === 'function') updateHudScope(cons);

                                    var main = document.getElementById('main');
                                    var head = document.getElementById('scopeHead');
                                    var title = head.querySelector('.sc-title');
                                    var meta = document.getElementById('scopeMeta');
                                    var canvas = document.getElementById('hudScopeC');

                                    var mainRect = main.getBoundingClientRect();
                                    var headRect = head.getBoundingClientRect();
                                    var titleRect = title.getBoundingClientRect();
                                    var metaRect = meta.getBoundingClientRect();
                                    var canvasRect = canvas.getBoundingClientRect();

                                    return {
                                        vw: window.innerWidth,
                                        docScrollW: document.documentElement.scrollWidth,
                                        mainClientW: main.clientWidth,
                                        mainScrollW: main.scrollWidth,
                                        mainRight: mainRect.right,
                                        headClientW: head.clientWidth,
                                        headScrollW: head.scrollWidth,
                                        headClientH: head.clientHeight,
                                        headScrollH: head.scrollHeight,
                                        headLeft: headRect.left,
                                        headRight: headRect.right,
                                        headBottom: headRect.bottom,
                                        titleLeft: titleRect.left,
                                        titleRight: titleRect.right,
                                        titleWidth: titleRect.width,
                                        titleHeight: titleRect.height,
                                        metaClientW: meta.clientWidth,
                                        metaScrollW: meta.scrollWidth,
                                        metaLeft: metaRect.left,
                                        metaRight: metaRect.right,
                                        metaWidth: metaRect.width,
                                        metaHeight: metaRect.height,
                                        metaText: (meta.textContent || '').trim(),
                                        canvasTop: canvasRect.top,
                                        canvasHeight: canvasRect.height,
                                    };
                                }""",
                                {"count": count, "peakSig": peak_sig},
                            )

                            self.assertIn(expect_cnt, metrics["metaText"])
                            self.assertIn(expect_peak, metrics["metaText"])
                            self.assertLessEqual(
                                metrics["docScrollW"],
                                width + tol,
                                f"Document horizontal overflow at {width}x{height} ({root_px}, {case_name}): {metrics}",
                            )
                            self.assertLessEqual(
                                metrics["mainScrollW"],
                                metrics["mainClientW"] + tol,
                                f"#main horizontal overflow at {width}x{height} ({root_px}, {case_name}): {metrics}",
                            )
                            self.assertLessEqual(
                                metrics["headScrollW"],
                                metrics["headClientW"] + tol,
                                f"#scopeHead horizontal overflow at {width}x{height} ({root_px}, {case_name}): {metrics}",
                            )
                            self.assertLessEqual(
                                metrics["headScrollH"],
                                metrics["headClientH"] + tol,
                                f"#scopeHead vertical clipping at {width}x{height} ({root_px}, {case_name}): {metrics}",
                            )
                            self.assertLessEqual(
                                metrics["headRight"],
                                metrics["mainRight"] + tol,
                                f"#scopeHead extended past #main at {width}x{height} ({root_px}, {case_name}): {metrics}",
                            )
                            self.assertLessEqual(
                                metrics["metaScrollW"],
                                metrics["metaClientW"] + tol,
                                f"#scopeMeta horizontal overflow at {width}x{height} ({root_px}, {case_name}): {metrics}",
                            )
                            self.assertGreaterEqual(
                                metrics["titleLeft"],
                                metrics["headLeft"] - tol,
                                f".sc-title overflowed left at {width}x{height} ({root_px}, {case_name}): {metrics}",
                            )
                            self.assertLessEqual(
                                metrics["titleRight"],
                                metrics["headRight"] + tol,
                                f".sc-title overflowed right at {width}x{height} ({root_px}, {case_name}): {metrics}",
                            )
                            self.assertGreaterEqual(
                                metrics["metaLeft"],
                                metrics["headLeft"] - tol,
                                f"#scopeMeta overflowed left at {width}x{height} ({root_px}, {case_name}): {metrics}",
                            )
                            self.assertLessEqual(
                                metrics["metaRight"],
                                metrics["headRight"] + tol,
                                f"#scopeMeta overflowed right at {width}x{height} ({root_px}, {case_name}): {metrics}",
                            )
                            self.assertGreaterEqual(
                                metrics["canvasTop"],
                                metrics["headBottom"] - tol,
                                f"#scopeHead overlapped #hudScopeC at {width}x{height} ({root_px}, {case_name}): {metrics}",
                            )
                            self.assertGreater(
                                metrics["canvasHeight"],
                                0,
                                f"#hudScopeC collapsed at {width}x{height} ({root_px}, {case_name}): {metrics}",
                            )
            finally:
                context.close()

    def _populate_presence_grid(self, page):
        page.evaluate(
            """() => {
                INS = {
                    contacts: {
                        "w:aa:bb:cc:dd:ee:01": {
                            label: "CORP-ENTERPRISE-5G-EXTENDED",
                            last_ago: 10,
                            dwell_h: 14.2,
                            slope: -0.4,
                            close: -54,
                            hours: [12, 8, 0, 0, 0, 0, 5, 19, 24, 22, 18, 15, 11, 9, 7, 4, 2, 0, 3, 6, 10, 14, 16, 20]
                        },
                        "b:11:22:33:44:55:66": {
                            label: "Apple AirTag 55:66",
                            last_ago: 30,
                            dwell_h: 6.5,
                            slope: 0.2,
                            close: -62,
                            hours: [0, 0, 0, 0, 0, 0, 0, 2, 5, 8, 12, 0, 0, 1, 3, 4, 0, 0, 0, 2, 6, 9, 11, 7]
                        },
                        "w:ff:ee:dd:cc:bb:02": {
                            label: "HOME-MESH-BACKHAUL",
                            last_ago: 45,
                            dwell_h: 18.0,
                            slope: 0.0,
                            close: -72,
                            hours: [4, 4, 3, 2, 2, 3, 5, 7, 9, 11, 10, 8, 6, 5, 4, 4, 3, 3, 5, 6, 8, 9, 7, 6]
                        }
                    }
                };
                if (typeof loadPres === 'function') loadPres();
            }"""
        )
        page.wait_for_function("() => document.querySelectorAll('#presGrid .prow').length === 3")

    def test_presence_grid_preserves_column_widths_across_viewports_and_text_scales(self):
        scenarios = (
            ("1280x800", 1280, 800, None, False),
            ("960x600", 960, 600, None, True),
            ("600x960", 600, 960, None, True),
            ("640x360", 640, 360, None, True),
            ("360x640", 360, 640, None, True),
            (
                "960x600_200pct_text_scale",
                960,
                600,
                "html { font-size: 32px !important; }",
                True,
            ),
            (
                "960x600_wcag_1412_text_spacing",
                960,
                600,
                "* { line-height: 1.5 !important; letter-spacing: 0.12em !important; word-spacing: 0.16em !important; } p { margin-bottom: 2em !important; }",
                True,
            ),
        )
        tol = 0.5
        for label, width, height, extra_css, expect_grid_scroll in scenarios:
            with self.subTest(scenario=label):
                context, page = self._open_deck(width, height)
                try:
                    self._switch_view(page, "pres")
                    self._populate_presence_grid(page)
                    if extra_css:
                        page.add_style_tag(content=extra_css)
                        page.wait_for_timeout(60)

                    metrics = page.evaluate(
                        """() => {
                            var vw = window.innerWidth;
                            var docScrollW = document.documentElement.scrollWidth;
                            var grid = document.getElementById('presGrid');
                            var rows = grid.querySelectorAll('.prow');
                            var rowMetrics = [];
                            for (var i = 0; i < rows.length; i++) {
                                var r = rows[i];
                                var pl = r.querySelector('.pl');
                                var ph = r.querySelector('.ph');
                                var pt = r.querySelector('.pt');
                                var pw = r.querySelector('.pw');
                                var cells = ph.querySelectorAll('i');
                                var cellWidths = [];
                                for (var j = 0; j < cells.length; j++) {
                                    cellWidths.push(cells[j].getBoundingClientRect().width);
                                }
                                var plRect = pl.getBoundingClientRect();
                                var phRect = ph.getBoundingClientRect();
                                var ptRect = pt.getBoundingClientRect();
                                var pwRect = pw.getBoundingClientRect();
                                var ptStyle = getComputedStyle(pt);
                                var pwStyle = getComputedStyle(pw);
                                rowMetrics.push({
                                    plWidth: plRect.width,
                                    plRight: plRect.right,
                                    phLeft: phRect.left,
                                    phWidth: phRect.width,
                                    phRight: phRect.right,
                                    cellCount: cells.length,
                                    minCellW: Math.min.apply(null, cellWidths),
                                    maxCellW: Math.max.apply(null, cellWidths),
                                    ptLeft: ptRect.left,
                                    ptWidth: ptRect.width,
                                    ptRight: ptRect.right,
                                    ptWhiteSpace: ptStyle.whiteSpace,
                                    pwLeft: pwRect.left,
                                    pwWidth: pwRect.width,
                                    pwWhiteSpace: pwStyle.whiteSpace
                                });
                            }
                            return {
                                vw: vw,
                                docScrollW: docScrollW,
                                gridClientW: grid.clientWidth,
                                gridScrollW: grid.scrollWidth,
                                rows: rowMetrics
                            };
                        }"""
                    )

                    self.assertLessEqual(
                        metrics["docScrollW"],
                        width + tol,
                        f"Document horizontal overflow in {label}: {metrics}",
                    )
                    if expect_grid_scroll:
                        self.assertGreater(
                            metrics["gridScrollW"],
                            metrics["gridClientW"],
                            f"Expected #presGrid horizontal scroll in {label}: {metrics}",
                        )
                    else:
                        self.assertLessEqual(
                            metrics["gridScrollW"],
                            metrics["gridClientW"] + 1,
                            f"Unexpected #presGrid horizontal scroll on desktop {label}: {metrics}",
                        )

                    expected_cell_w = 52.0 if label == "960x600_200pct_text_scale" else 26.0
                    self.assertEqual(len(metrics["rows"]), 3)
                    for idx, rm in enumerate(metrics["rows"]):
                        self.assertGreaterEqual(
                            rm["plWidth"],
                            180.0 - tol,
                            f"Row {idx} .pl collapsed in {label}: {rm}",
                        )
                        self.assertEqual(rm["cellCount"], 24, f"Row {idx} expected 24 cells in {label}")
                        self.assertAlmostEqual(
                            rm["minCellW"],
                            expected_cell_w,
                            delta=0.5,
                            msg=f"Row {idx} .ph i shrank in {label}: {rm}",
                        )
                        self.assertAlmostEqual(
                            rm["maxCellW"],
                            expected_cell_w,
                            delta=0.5,
                            msg=f"Row {idx} .ph i stretched in {label}: {rm}",
                        )
                        self.assertEqual(
                            rm["minCellW"],
                            rm["maxCellW"],
                            f"Row {idx} .ph i widths diverged in {label}: {rm}",
                        )
                        self.assertEqual(rm["ptWhiteSpace"], "nowrap")
                        self.assertEqual(rm["pwWhiteSpace"], "nowrap")
                        self.assertLessEqual(
                            rm["plRight"],
                            rm["phLeft"] + tol,
                            f"Row {idx} .pl overlapped .ph in {label}: {rm}",
                        )
                        self.assertLessEqual(
                            rm["phRight"],
                            rm["ptLeft"] + tol,
                            f"Row {idx} .ph overlapped .pt in {label}: {rm}",
                        )
                        self.assertLessEqual(
                            rm["ptRight"],
                            rm["pwLeft"] + tol,
                            f"Row {idx} .pt overlapped .pw in {label}: {rm}",
                        )
                finally:
                    context.close()

    def test_op_canvas_aspect_ratio_and_op_bio_not_clipped_across_viewports(self):
        tol = 0.5
        viewports = (
            (1920, 1200),
            (1440, 900),
            (1280, 800),
            (800, 1280),
            (390, 844),
        )
        for width, height in viewports:
            context, page = self._open_deck(width, height)
            try:
                with self.subTest(viewport=f"{width}x{height}"):
                    self._switch_view(page, "hud")
                    metrics = page.evaluate(
                        """() => {
                            var dock = document.getElementById('opDock');
                            var stage = document.getElementById('opStage');
                            var canvas = document.getElementById('opCanvas');
                            var bio = document.getElementById('opBio');
                            var dockRect = dock.getBoundingClientRect();
                            var dockCs = getComputedStyle(dock);
                            var dockInnerBottom = dockRect.bottom - parseFloat(dockCs.borderBottomWidth);
                            var stageRect = stage.getBoundingClientRect();
                            var stageCs = getComputedStyle(stage);
                            var stageInnerBottom = stageRect.bottom - parseFloat(stageCs.borderBottomWidth);
                            var canvasRect = canvas.getBoundingClientRect();
                            var canvasCs = getComputedStyle(canvas);
                            var contentW = canvasRect.width - parseFloat(canvasCs.borderLeftWidth) - parseFloat(canvasCs.borderRightWidth);
                            var contentH = canvasRect.height - parseFloat(canvasCs.borderTopWidth) - parseFloat(canvasCs.borderBottomWidth);
                            var bioRect = bio.getBoundingClientRect();
                            var rows = bio.querySelectorAll('.op-row, .op-foot');
                            var rowMetrics = [];
                            for (var i = 0; i < rows.length; i++) {
                                var rr = rows[i].getBoundingClientRect();
                                rowMetrics.push({
                                    text: (rows[i].textContent || '').trim(),
                                    top: rr.top,
                                    bottom: rr.bottom,
                                    height: rr.height,
                                    clipBottomPx: Math.max(0, rr.bottom - dockInnerBottom)
                                });
                            }
                            return {
                                dockHeight: dockRect.height,
                                dockInnerBottom: dockInnerBottom,
                                stageWidth: stageRect.width,
                                stageHeight: stageRect.height,
                                stageInnerBottom: stageInnerBottom,
                                canvasWidth: canvasRect.width,
                                canvasHeight: canvasRect.height,
                                canvasContentW: contentW,
                                canvasContentH: contentH,
                                canvasAttrW: canvas.width,
                                canvasAttrH: canvas.height,
                                canvasOverflowRightPx: Math.max(0, canvasRect.right - stageRect.right),
                                canvasOverflowBottomPx: Math.max(0, canvasRect.bottom - stageInnerBottom),
                                bioBottom: bioRect.bottom,
                                bioClipBottomPx: Math.max(0, bioRect.bottom - dockInnerBottom),
                                bioScrollH: bio.scrollHeight,
                                bioClientH: bio.clientHeight,
                                rows: rowMetrics
                            };
                        }"""
                    )

                    self.assertGreater(metrics["canvasContentW"], 0, f"#opCanvas zero width at {width}x{height}: {metrics}")
                    self.assertGreater(metrics["canvasContentH"], 0, f"#opCanvas zero height at {width}x{height}: {metrics}")
                    expected_ratio = metrics["canvasAttrW"] / metrics["canvasAttrH"]
                    actual_ratio = metrics["canvasContentW"] / metrics["canvasContentH"]
                    rel_err = abs(actual_ratio - expected_ratio) / expected_ratio
                    self.assertLess(
                        rel_err,
                        0.02,
                        f"#opCanvas aspect ratio distorted at {width}x{height} ({rel_err:.4%}): {metrics}",
                    )
                    self.assertLessEqual(
                        metrics["canvasOverflowRightPx"],
                        tol,
                        f"#opCanvas overflowed #opStage right edge at {width}x{height}: {metrics}",
                    )
                    self.assertLessEqual(
                        metrics["canvasOverflowBottomPx"],
                        tol,
                        f"#opCanvas overflowed #opStage bottom edge at {width}x{height}: {metrics}",
                    )

                    self.assertEqual(len(metrics["rows"]), 5, f"Expected 5 #opBio telemetry rows at {width}x{height}: {metrics}")
                    self.assertLessEqual(
                        metrics["bioClipBottomPx"],
                        tol,
                        f"#opBio clipped by #opDock at {width}x{height}: {metrics}",
                    )
                    self.assertLessEqual(
                        metrics["bioScrollH"],
                        metrics["bioClientH"] + 1,
                        f"#opBio overflows vertically at {width}x{height}: {metrics}",
                    )
                    for row in metrics["rows"]:
                        self.assertGreater(row["height"], 0, f"#opBio row collapsed at {width}x{height}: {row}")
                        self.assertLessEqual(
                            row["clipBottomPx"],
                            tol,
                            f"#opBio row clipped by #opDock at {width}x{height}: {row}",
                        )
            finally:
                context.close()

    def _trigger_and_measure_toast(self, page, message):
        return page.evaluate(
            """(msg) => {
                var preScrollW = document.documentElement.scrollWidth;
                toast(msg);
                var el = document.getElementById('toast');
                var cs = getComputedStyle(el);
                var r = el.getBoundingClientRect();
                return {
                    vw: window.innerWidth,
                    vh: window.innerHeight,
                    scrollY: window.scrollY,
                    preScrollW: preScrollW,
                    docScrollW: document.documentElement.scrollWidth,
                    docScrollH: document.documentElement.scrollHeight,
                    nightMode: document.body.classList.contains('night'),
                    display: cs.display,
                    position: cs.position,
                    zIndex: cs.zIndex,
                    overflowWrap: cs.overflowWrap || cs.wordWrap,
                    text: el.textContent,
                    top: r.top,
                    bottom: r.bottom,
                    left: r.left,
                    right: r.right,
                    width: r.width,
                    height: r.height
                };
            }""",
            message,
        )

    def test_toast_stays_in_viewport_across_viewports_scroll_text_scale_and_night_mode(self):
        tol = 1.0
        cases = (
            (960, 600, False, False),
            (600, 960, False, False),
            (360, 640, False, False),
            (360, 640, True, False),
            (960, 600, True, False),
            (360, 640, False, True),
            (960, 600, False, True),
            (1280, 800, False, False),
        )
        long_msg = "DECODE NOW: network error " + ("X" * 96)

        for width, height, text_scale_200, night_mode in cases:
            context, page = self._open_deck(width, height)
            try:
                if text_scale_200:
                    page.evaluate("() => { document.documentElement.style.fontSize = '32px'; }")
                    page.wait_for_timeout(60)
                if night_mode:
                    page.click("#nightBtn")
                    page.wait_for_timeout(60)

                for view_name in ("hud", "act"):
                    self._switch_view(page, view_name)
                    max_scroll = page.evaluate(
                        "() => Math.max(0, document.documentElement.scrollHeight - window.innerHeight)"
                    )
                    scroll_targets = [0]
                    if max_scroll > 20:
                        scroll_targets.append(min(max_scroll, max(200, int(max_scroll // 2))))

                    messages = ["DECODE NOW: decode pass complete"]
                    if width < 1280:
                        messages.append(long_msg)

                    for scroll_y in scroll_targets:
                        page.evaluate("(y) => window.scrollTo(0, y)", scroll_y)
                        page.wait_for_timeout(40)
                        for msg in messages:
                            with self.subTest(
                                viewport=f"{width}x{height}",
                                view=view_name,
                                scale="200%" if text_scale_200 else "100%",
                                night=night_mode,
                                scroll_y=scroll_y,
                                long_msg=(msg == long_msg),
                            ):
                                m = self._trigger_and_measure_toast(page, msg)
                                self.assertEqual(m["display"], "block")
                                self.assertEqual(m["zIndex"], "50")
                                self.assertEqual(m["nightMode"], night_mode)
                                self.assertGreater(m["width"], 0)
                                self.assertGreater(m["height"], 0)
                                self.assertGreaterEqual(
                                    m["top"],
                                    -tol,
                                    f"#toast clipped above viewport: {m}",
                                )
                                self.assertLessEqual(
                                    m["bottom"],
                                    m["vh"] + tol,
                                    f"#toast rendered below viewport: {m}",
                                )
                                self.assertGreaterEqual(
                                    m["left"],
                                    -tol,
                                    f"#toast clipped on left: {m}",
                                )
                                self.assertLessEqual(
                                    m["right"],
                                    m["vw"] + tol,
                                    f"#toast clipped on right: {m}",
                                )
                                self.assertLessEqual(
                                    m["docScrollW"],
                                    max(m["preScrollW"], m["vw"]) + tol,
                                    f"#toast caused horizontal document overflow: {m}",
                                )

                                if width < 1280:
                                    self.assertEqual(m["position"], "fixed")
                                    self.assertAlmostEqual(
                                        m["vh"] - m["bottom"],
                                        16.0,
                                        delta=1.5,
                                        msg=f"Expected #toast pinned 16px from bottom: {m}",
                                    )
                                    self.assertEqual(m["overflowWrap"], "break-word")
                                    if scroll_y > 0:
                                        self.assertGreater(m["scrollY"], 0)
                                else:
                                    self.assertEqual(m["position"], "absolute")
                                    self.assertAlmostEqual(
                                        m["vh"] - m["bottom"],
                                        54.0,
                                        delta=1.5,
                                        msg=f"Expected desktop #toast at bottom:54px: {m}",
                                    )
            finally:
                context.close()

    def test_toast_resets_hide_timer_on_consecutive_calls(self):
        context, page = self._open_deck(360, 640)
        try:
            result = page.evaluate(
                """() => {
                    var origSet = window.setTimeout;
                    var origClear = window.clearTimeout;
                    var nextId = 1000;
                    var scheduled = [];
                    var cleared = [];
                    window.setTimeout = function(fn, ms) {
                        var id = ++nextId;
                        scheduled.push({ id: id, fn: fn, ms: ms, cleared: false });
                        return id;
                    };
                    window.clearTimeout = function(id) {
                        cleared.push(id);
                        for (var i = 0; i < scheduled.length; i++) {
                            if (scheduled[i].id === id) scheduled[i].cleared = true;
                        }
                    };
                    try {
                        toast('FIRST ACTION');
                        var firstId = scheduled[scheduled.length - 1].id;
                        var firstMs = scheduled[scheduled.length - 1].ms;

                        toast('SECOND ACTION');
                        var secondEntry = scheduled[scheduled.length - 1];
                        var el = document.getElementById('toast');
                        var textAfterSecond = el.textContent;
                        var displayAfterSecond = el.style.display;
                        var firstWasCleared = cleared.indexOf(firstId) !== -1;

                        // Firing the active second timer should hide the toast.
                        secondEntry.fn();
                        var displayAfterSecondTimer = el.style.display;

                        return {
                            firstMs: firstMs,
                            secondMs: secondEntry.ms,
                            firstWasCleared: firstWasCleared,
                            textAfterSecond: textAfterSecond,
                            displayAfterSecond: displayAfterSecond,
                            displayAfterSecondTimer: displayAfterSecondTimer
                        };
                    } finally {
                        window.setTimeout = origSet;
                        window.clearTimeout = origClear;
                    }
                }"""
            )
            self.assertEqual(result["firstMs"], 4200)
            self.assertEqual(result["secondMs"], 4200)
            self.assertTrue(result["firstWasCleared"], f"Expected first toast timer to be cleared: {result}")
            self.assertEqual(result["textAfterSecond"], "SECOND ACTION")
            self.assertEqual(result["displayAfterSecond"], "block")
            self.assertEqual(result["displayAfterSecondTimer"], "none")
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
