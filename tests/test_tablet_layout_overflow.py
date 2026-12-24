#!/usr/bin/env python3
"""Playwright layout regression tests for tablet/mobile/desktop flex containment and table overflow."""

import os
import re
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
    "hud": ("hudScopeC", "tlc", "spk"),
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
        self.assertIsNone(
            inset_prop.search(amap_css),
            "Forbidden Chrome 56 CSS inset declaration detected in deck/amap_es56.js STYLE",
        )
        self.assertIn("box-shadow:inset 0 0 0 1px", amap_css)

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

    def test_desktop_overlays_stay_in_viewport_scroll_and_expose_actions(self):
        tol = 0.5
        overlay_specs = (
            ("rep", "repCopy"),
            ("drawer", "dwNB"),
            ("pal", None),
            ("opDrawer", "opGoBtn"),
        )
        for width, height in ((1280, 720), (1280, 800)):
            for font_px in (16, 32):
                context, page = self._open_deck(width, height)
                try:
                    page.evaluate(
                        "(px) => { document.documentElement.style.fontSize = px + 'px'; }",
                        font_px,
                    )
                    page.wait_for_timeout(60)
                    # Populate each overlay with tall content so scrolling is exercised.
                    page.evaluate(
                        """() => {
                            var repLines = [];
                            for (var i = 0; i < 60; i++) repLines.push('SHIFT REPORT LINE ' + i + ' :: CARRIER LOCK -58 dBm');
                            document.getElementById('repB').textContent = repLines.join('\\n');

                            var dwHtml = '<div class="kv">';
                            for (var j = 0; j < 30; j++) {
                                dwHtml += '<div class="k">METRIC ' + j + '</div><div class="v">VALUE ' + j + '</div>';
                            }
                            dwHtml += '</div>';
                            document.getElementById('dwB').innerHTML = dwHtml;

                            var palRows = '';
                            for (var k = 0; k < 40; k++) palRows += '<div class="pr">CONTACT-' + k + '</div>';
                            document.getElementById('palL').innerHTML = palRows;

                            var opCards = '';
                            for (var m = 0; m < 60; m++) {
                                opCards += '<div class="op-card"><div><div class="oc-n">RECON' + m + '</div><div class="oc-s">LOCAL RIG</div></div></div>';
                            }
                            document.getElementById('opRoster').innerHTML = opCards;
                        }"""
                    )

                    for ovl_id, btn_id in overlay_specs:
                        with self.subTest(
                            viewport=f"{width}x{height}",
                            font_px=font_px,
                            overlay=ovl_id,
                        ):
                            metrics = page.evaluate(
                                """(args) => {
                                    var ids = ['rep', 'drawer', 'pal', 'opDrawer'];
                                    for (var i = 0; i < ids.length; i++) {
                                        var o = document.getElementById(ids[i]);
                                        if (o) o.style.display = (ids[i] === args.ovlId) ? 'block' : 'none';
                                    }
                                    var ovl = document.getElementById(args.ovlId);
                                    ovl.scrollTop = 0;
                                    var cs = getComputedStyle(ovl);
                                    var r = ovl.getBoundingClientRect();
                                    var canScroll = ovl.scrollHeight > ovl.clientHeight + 1;
                                    var scrolledTop = 0;
                                    if (canScroll) {
                                        ovl.scrollTop = ovl.scrollHeight;
                                        scrolledTop = ovl.scrollTop;
                                    }

                                    var repBMetrics = null;
                                    var btnBeforeScroll = null;
                                    if (args.ovlId === 'rep') {
                                        var repB = document.getElementById('repB');
                                        repB.scrollTop = 0;
                                        var rbCanScroll = repB.scrollHeight > repB.clientHeight + 1;
                                        var rbScrolledTop = 0;
                                        if (rbCanScroll) {
                                            repB.scrollTop = repB.scrollHeight;
                                            rbScrolledTop = repB.scrollTop;
                                        }
                                        repBMetrics = {
                                            overflowY: getComputedStyle(repB).overflowY,
                                            canScroll: rbCanScroll,
                                            scrolledTop: rbScrolledTop,
                                            scrollHeight: repB.scrollHeight,
                                            clientHeight: repB.clientHeight
                                        };
                                        ovl.scrollTop = 0;
                                        var copyBefore = document.getElementById('repCopy').getBoundingClientRect();
                                        btnBeforeScroll = {
                                            top: copyBefore.top,
                                            bottom: copyBefore.bottom,
                                            left: copyBefore.left,
                                            right: copyBefore.right
                                        };
                                    }

                                    var btnMetrics = null;
                                    if (args.btnId) {
                                        var btn = document.getElementById(args.btnId);
                                        if (canScroll) ovl.scrollTop = ovl.scrollHeight;
                                        btn.scrollIntoView({block: 'nearest'});
                                        var br = btn.getBoundingClientRect();
                                        var or2 = ovl.getBoundingClientRect();
                                        btnMetrics = {
                                            top: br.top,
                                            bottom: br.bottom,
                                            left: br.left,
                                            right: br.right,
                                            width: br.width,
                                            height: br.height,
                                            ovlTop: or2.top,
                                            ovlBottom: or2.bottom
                                        };
                                    }

                                    return {
                                        vw: window.innerWidth,
                                        vh: window.innerHeight,
                                        overflowY: cs.overflowY,
                                        top: r.top,
                                        bottom: r.bottom,
                                        left: r.left,
                                        right: r.right,
                                        scrollHeight: ovl.scrollHeight,
                                        clientHeight: ovl.clientHeight,
                                        canScroll: canScroll,
                                        scrolledTop: scrolledTop,
                                        repB: repBMetrics,
                                        btnBeforeScroll: btnBeforeScroll,
                                        btn: btnMetrics
                                    };
                                }""",
                                {"ovlId": ovl_id, "btnId": btn_id},
                            )

                            self.assertIn(metrics["overflowY"], ("auto", "scroll"))
                            self.assertGreaterEqual(metrics["top"], 0)
                            self.assertLessEqual(
                                metrics["bottom"],
                                height + tol,
                                f"#{ovl_id} extended past viewport bottom at {width}x{height} ({font_px}px): {metrics}",
                            )
                            self.assertGreaterEqual(metrics["left"], 0)
                            self.assertLessEqual(
                                metrics["right"],
                                width + tol,
                                f"#{ovl_id} extended past viewport right at {width}x{height} ({font_px}px): {metrics}",
                            )

                            if ovl_id == "rep":
                                rb = metrics["repB"]
                                self.assertIn(rb["overflowY"], ("auto", "scroll"))
                                self.assertTrue(
                                    rb["canScroll"],
                                    f"Expected #repB to scroll at {width}x{height} ({font_px}px): {rb}",
                                )
                                self.assertGreater(rb["scrolledTop"], 0)
                                if font_px == 16:
                                    # At 100% scaling, #repCopy should be immediately visible without scrolling #rep.
                                    self.assertLessEqual(
                                        metrics["btnBeforeScroll"]["bottom"],
                                        height + tol,
                                        f"#repCopy clipped before scroll at {width}x{height} (16px): {metrics}",
                                    )
                            else:
                                self.assertTrue(
                                    metrics["canScroll"],
                                    f"Expected #{ovl_id} to scroll internally when tall at {width}x{height} ({font_px}px): {metrics}",
                                )
                                self.assertGreater(metrics["scrolledTop"], 0)

                            if btn_id is not None:
                                bm = metrics["btn"]
                                self.assertGreater(bm["width"], 0)
                                self.assertGreater(bm["height"], 0)
                                self.assertGreaterEqual(bm["top"], bm["ovlTop"] - tol)
                                self.assertLessEqual(bm["bottom"], bm["ovlBottom"] + tol)
                                self.assertGreaterEqual(bm["top"], 0)
                                self.assertLessEqual(
                                    bm["bottom"],
                                    height + tol,
                                    f"#{btn_id} not reachable inside viewport at {width}x{height} ({font_px}px): {metrics}",
                                )
                finally:
                    context.close()

    def test_desktop_tabs_rail_vertical_scroll_reaches_all_nine_tabs(self):
        tol = 0.5
        for width, height in ((1280, 720), (1280, 800)):
            for font_px in (16, 32):
                context, page = self._open_deck(width, height)
                try:
                    page.evaluate(
                        "(px) => { document.documentElement.style.fontSize = px + 'px'; }",
                        font_px,
                    )
                    for tmrail_open in (False, True):
                        with self.subTest(
                            viewport=f"{width}x{height}",
                            font_px=font_px,
                            tmrail_open=tmrail_open,
                        ):
                            page.evaluate(
                                "(open) => { document.getElementById('tmrail').style.display = open ? 'flex' : 'none'; }",
                                tmrail_open,
                            )
                            page.wait_for_timeout(60)
                            m = page.evaluate(
                                """() => {
                                    var tabs = document.getElementById('tabs');
                                    var ws = document.getElementById('workspace');
                                    var cs = getComputedStyle(tabs);
                                    var tr = tabs.getBoundingClientRect();
                                    var wr = ws.getBoundingClientRect();
                                    var items = tabs.querySelectorAll('.tab');
                                    var tabResults = [];
                                    tabs.scrollTop = 0;
                                    for (var i = 0; i < items.length; i++) {
                                        var el = items[i];
                                        el.scrollIntoView({block: 'nearest'});
                                        var ir = el.getBoundingClientRect();
                                        var ics = getComputedStyle(el);
                                        tabResults.push({
                                            view: el.getAttribute('data-v'),
                                            flexShrink: ics.flexShrink,
                                            top: ir.top,
                                            bottom: ir.bottom,
                                            height: ir.height,
                                            scrollHeight: el.scrollHeight,
                                            clientHeight: el.clientHeight
                                        });
                                    }
                                    var maxScrollTop = tabs.scrollTop;
                                    var lastTab = items[items.length - 1];
                                    lastTab.click();
                                    var actActive = document.getElementById('v-act').classList.contains('on');
                                    return {
                                        vw: window.innerWidth,
                                        vh: window.innerHeight,
                                        overflowY: cs.overflowY,
                                        minHeight: cs.minHeight,
                                        tabsTop: tr.top,
                                        tabsBottom: tr.bottom,
                                        wsBottom: wr.bottom,
                                        scrollHeight: tabs.scrollHeight,
                                        clientHeight: tabs.clientHeight,
                                        maxScrollTop: maxScrollTop,
                                        actActive: actActive,
                                        tabs: tabResults
                                    };
                                }"""
                            )

                            self.assertIn(m["overflowY"], ("auto", "scroll"))
                            self.assertEqual(m["minHeight"], "0px")
                            self.assertLessEqual(m["tabsBottom"], height + tol)
                            self.assertLessEqual(m["tabsBottom"], m["wsBottom"] + tol)
                            self.assertEqual(len(m["tabs"]), len(ALL_VIEWS))
                            self.assertEqual([t["view"] for t in m["tabs"]], list(ALL_VIEWS))
                            self.assertTrue(m["actActive"], "Clicking 09 ACT tab did not activate #v-act")

                            if font_px == 32:
                                self.assertGreater(
                                    m["scrollHeight"],
                                    m["clientHeight"],
                                    f"Expected #tabs to overflow vertically at {width}x{height} (32px, tmrail={tmrail_open}): {m}",
                                )
                                self.assertGreater(
                                    m["maxScrollTop"],
                                    0,
                                    f"Expected #tabs to scroll to reveal lower tabs at {width}x{height} (32px): {m}",
                                )

                            for t in m["tabs"]:
                                self.assertEqual(t["flexShrink"], "0")
                                self.assertLessEqual(
                                    t["scrollHeight"],
                                    t["clientHeight"] + 1,
                                    f"Tab {t['view']} compressed below content height at {width}x{height} ({font_px}px): {t}",
                                )
                                self.assertGreaterEqual(t["top"], m["tabsTop"] - tol)
                                self.assertLessEqual(
                                    t["bottom"],
                                    m["tabsBottom"] + tol,
                                    f"Tab {t['view']} clipped below #tabs at {width}x{height} ({font_px}px, tmrail={tmrail_open}): {t}",
                                )
                                self.assertGreaterEqual(t["top"], 0)
                                self.assertLessEqual(t["bottom"], height + tol)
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


if __name__ == "__main__":
    unittest.main()
