#!/usr/bin/env python3
"""Playwright WCAG 2.2 SC 2.5.8 minimum 24x24px hit-target regression tests for deck/index.html."""

import functools
import json
import os
import threading
import unittest
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional in minimal Python-only environments
    sync_playwright = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")

ALL_VIEWS = ("hud", "wifi", "lte", "alr", "fx", "field", "pres", "graph", "act")
ALL_OVERLAYS = ("rep", "drawer", "pal", "opDrawer")

INTERACTIVE_SELECTOR = (
    "button, a[href], input, select, textarea, "
    ".tb, .tmbtn, .tab, .btn, .op-mini, .op-chip, .op-card, .alr-act, .x, #presNow .chip, .pr"
)


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestDeckTouchTargets(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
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

    def _open_deck(self, width, height):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        page.route(
            "**/api/**",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({}),
            ),
        )
        page.goto(self.base_url, wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector("#main", timeout=10000)
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                if (typeof renderActs === 'function') renderActs();
                var tm = document.getElementById('tmrail');
                if (tm) tm.style.display = 'flex';
                var ab = document.getElementById('alrBox');
                if (ab) {
                    ab.innerHTML = '<div class="alr sev-HIGH"><div class="at">1s</div>'
                        + '<div class="ar">NEW_BSSID</div>'
                        + '<div>test alert<span class="alr-act">ACK</span><span class="alr-act">DIS</span></div></div>';
                }
                var pn = document.getElementById('presNow');
                if (pn) pn.innerHTML = '<span class="chip">CORP-AP-01</span>';
                var vr = document.getElementById('vaultRows');
                if (vr) vr.innerHTML = '<div><span>ring_001.dlf</span><span class="alr-act">VERIFY</span></div>';
            }"""
        )
        page.wait_for_timeout(80)
        return ctx, page

    def _collect_visible_interactive_boxes(self, page):
        return page.evaluate(
            """(sel) => {
                var out = [];
                var els = document.querySelectorAll(sel);
                for (var i = 0; i < els.length; i++) {
                    var el = els[i];
                    var cs = getComputedStyle(el);
                    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                    var r = el.getBoundingClientRect();
                    if (r.width === 0 && r.height === 0) continue;
                    out.push({
                        id: el.id || '',
                        cls: el.className || '',
                        tag: el.tagName.toLowerCase(),
                        text: (el.textContent || '').trim().slice(0, 24),
                        width: r.width,
                        height: r.height
                    });
                }
                return out;
            }""",
            INTERACTIVE_SELECTOR,
        )

    def test_all_visible_interactive_controls_meet_24px_minimum(self):
        for width, height in ((1024, 600), (960, 600), (360, 640), (1280, 800)):
            ctx, page = self._open_deck(width, height)
            try:
                for view_name in ALL_VIEWS:
                    with self.subTest(viewport=f"{width}x{height}", view=view_name):
                        page.evaluate(
                            """(v) => {
                                var tab = document.querySelector('#tabs .tab[data-v="' + v + '"]');
                                if (tab) tab.click();
                            }""",
                            view_name,
                        )
                        page.wait_for_timeout(40)
                        scroll_w = page.evaluate("() => document.documentElement.scrollWidth")
                        self.assertLessEqual(
                            scroll_w,
                            width + 0.5,
                            f"Horizontal overflow on view={view_name} at {width}x{height}: scrollWidth={scroll_w}",
                        )
                        boxes = self._collect_visible_interactive_boxes(page)
                        self.assertGreater(len(boxes), 0)
                        undersized = [
                            b for b in boxes if b["width"] < 24.0 or b["height"] < 24.0
                        ]
                        self.assertEqual(
                            undersized,
                            [],
                            f"Undersized controls (<24px) on view={view_name} at {width}x{height}: {undersized}",
                        )

                for overlay_id in ALL_OVERLAYS:
                    with self.subTest(viewport=f"{width}x{height}", overlay=overlay_id):
                        page.evaluate(
                            """(oid) => {
                                var ovls = document.querySelectorAll('.ovl');
                                for (var i = 0; i < ovls.length; i++) ovls[i].style.display = 'none';
                                var el = document.getElementById(oid);
                                if (el) el.style.display = 'block';
                            }""",
                            overlay_id,
                        )
                        page.wait_for_timeout(40)
                        boxes = self._collect_visible_interactive_boxes(page)
                        undersized = [
                            b for b in boxes if b["width"] < 24.0 or b["height"] < 24.0
                        ]
                        self.assertEqual(
                            undersized,
                            [],
                            f"Undersized controls (<24px) in overlay={overlay_id} at {width}x{height}: {undersized}",
                        )
            finally:
                ctx.close()

    def test_targeted_controls_meet_touch_and_desktop_floors(self):
        # Touch viewports (<=1024px) enforce >=32px height; desktop enforces >=28px (>=30px for #fbar .tb)
        for width, height, min_h, fbar_min_h in (
            (1024, 600, 32.0, 32.0),
            (360, 640, 32.0, 32.0),
            (1280, 800, 28.0, 30.0),
        ):
            ctx, page = self._open_deck(width, height)
            try:
                # HUD controls
                for sel in ("#alrExport", "#opCycleBtn", "#opGenBtn", "#tmpb", "#tmlv"):
                    with self.subTest(viewport=f"{width}x{height}", selector=sel):
                        r = page.locator(sel).bounding_box()
                        self.assertIsNotNone(r, f"Missing bounding box for {sel}")
                        self.assertGreaterEqual(r["width"], 24.0)
                        self.assertGreaterEqual(r["height"], min_h)

                # Field filter pills
                page.evaluate("() => document.querySelector('#tabs .tab[data-v=\"field\"]').click()")
                page.wait_for_timeout(40)
                fbar_count = page.locator("#fbar .tb").count()
                self.assertEqual(fbar_count, 4)
                for idx in range(fbar_count):
                    r = page.locator("#fbar .tb").nth(idx).bounding_box()
                    self.assertIsNotNone(r)
                    self.assertGreaterEqual(r["width"], 24.0)
                    self.assertGreaterEqual(r["height"], fbar_min_h)

                # Overlay close controls & operator preset chips
                for overlay_id, close_sel in (
                    ("rep", "#repX"),
                    ("drawer", "#dwX"),
                    ("pal", "#palX"),
                    ("opDrawer", "#opDrwX"),
                ):
                    page.evaluate(
                        """(oid) => {
                            var ovls = document.querySelectorAll('.ovl');
                            for (var i = 0; i < ovls.length; i++) ovls[i].style.display = 'none';
                            document.getElementById(oid).style.display = 'block';
                        }""",
                        overlay_id,
                    )
                    page.wait_for_timeout(30)
                    r = page.locator(close_sel).bounding_box()
                    self.assertIsNotNone(r)
                    self.assertGreaterEqual(r["width"], 24.0)
                    self.assertGreaterEqual(r["height"], min_h)

                chip_count = page.locator("#opPresets .op-chip").count()
                self.assertGreaterEqual(chip_count, 4)
                for idx in range(chip_count):
                    r = page.locator("#opPresets .op-chip").nth(idx).bounding_box()
                    self.assertIsNotNone(r)
                    self.assertGreaterEqual(r["width"], 24.0)
                    self.assertGreaterEqual(r["height"], min_h)
            finally:
                ctx.close()

    def test_tmrail_stays_single_row_on_tablet_landscape(self):
        for width, height in ((960, 600), (1024, 600)):
            with self.subTest(viewport=f"{width}x{height}"):
                ctx, page = self._open_deck(width, height)
                try:
                    metrics = page.evaluate(
                        """() => {
                            var rail = document.getElementById('tmrail');
                            var kids = Array.prototype.filter.call(rail.children, function(el) {
                                return getComputedStyle(el).display !== 'none' && !el.classList.contains('sr-only');
                            });
                            var centers = kids.map(function(el) {
                                var r = el.getBoundingClientRect();
                                return {id: el.id, top: r.top, bottom: r.bottom, cy: (r.top + r.bottom) / 2};
                            });
                            return {
                                scrollW: document.documentElement.scrollWidth,
                                railH: rail.getBoundingClientRect().height,
                                centers: centers
                            };
                        }"""
                    )
                    self.assertLessEqual(metrics["scrollW"], width + 0.5)
                    cys = [c["cy"] for c in metrics["centers"]]
                    self.assertLessEqual(
                        max(cys) - min(cys),
                        6.0,
                        f"#tmrail wrapped onto multiple rows at {width}x{height}: {metrics}",
                    )
                finally:
                    ctx.close()

    def test_overlay_headers_single_line_and_centered_on_narrow_phone(self):
        ctx, page = self._open_deck(360, 640)
        try:
            for overlay_id in ALL_OVERLAYS:
                with self.subTest(overlay=overlay_id):
                    page.evaluate(
                        """(oid) => {
                            var ovls = document.querySelectorAll('.ovl');
                            for (var i = 0; i < ovls.length; i++) ovls[i].style.display = 'none';
                            document.getElementById(oid).style.display = 'block';
                        }""",
                        overlay_id,
                    )
                    page.wait_for_timeout(30)
                    hdr = page.evaluate(
                        """(oid) => {
                            var ovh = document.querySelector('#' + oid + ' .ovh');
                            var title = ovh.children[0];
                            var closeBtn = ovh.querySelector('.x');
                            var tr = title.getBoundingClientRect();
                            var cr = closeBtn.getBoundingClientRect();
                            var tcs = getComputedStyle(title);
                            var lineH = parseFloat(tcs.lineHeight) || (parseFloat(tcs.fontSize) * 1.4);
                            return {
                                titleH: tr.height,
                                lineH: lineH,
                                titleCy: (tr.top + tr.bottom) / 2,
                                closeCy: (cr.top + cr.bottom) / 2,
                                closeW: cr.width,
                                closeH: cr.height
                            };
                        }""",
                        overlay_id,
                    )
                    self.assertLessEqual(
                        hdr["titleH"],
                        hdr["lineH"] * 1.6,
                        f"Overlay #{overlay_id} title wrapped onto two lines at 360x640: {hdr}",
                    )
                    self.assertLessEqual(
                        abs(hdr["titleCy"] - hdr["closeCy"]),
                        3.0,
                        f"Overlay #{overlay_id} .x not vertically centered with title: {hdr}",
                    )
                    self.assertGreaterEqual(hdr["closeW"], 24.0)
                    self.assertGreaterEqual(hdr["closeH"], 32.0)
        finally:
            ctx.close()


if __name__ == "__main__":
    unittest.main()
