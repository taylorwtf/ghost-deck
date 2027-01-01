#!/usr/bin/env python3
"""Static and Playwright layout regression tests for shared wrapping ledger rows."""

import json
import os
import re
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
INDEX_HTML = os.path.join(DECK_DIR, "index.html")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None


VIEWPORTS = (
    (360, 640),
    (960, 600),
    (1280, 800),
)
TEXT_SCALES = ("16px", "32px")


class TestLedgerSharedClassesStatic(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        style_m = re.search(r"<style>(.*?)</style>", cls.html, re.DOTALL)
        assert style_m is not None
        cls.css = style_m.group(1)

    def test_shared_ledger_css_classes_defined(self):
        for cls_name in (
            ".ledger-row",
            ".ledger-main",
            ".ledger-meta",
            ".ledger-cell",
            ".ledger-act",
            ".ledger-json",
        ):
            self.assertIn(cls_name, self.css, f"Missing shared CSS class {cls_name} in deck/index.html")

    def test_renderers_use_shared_classes_without_inline_flex_or_fixed_px_widths(self):
        patterns = {
            "drawVault": r"function drawVault\(\)\{[\s\S]*?\n\}",
            "drawPresLedger": r"function drawPresLedger\(\)\{[\s\S]*?\n\}",
            "drawACTLog": r"function drawACTLog\(\)\{[\s\S]*?\n\}",
        }
        for name, pat in patterns.items():
            m = re.search(pat, self.html)
            self.assertIsNotNone(m, f"Could not find {name}() in deck/index.html")
            body = m.group(0)
            self.assertIn("ledger-row", body, f"{name}() must use .ledger-row")
            self.assertNotIn("display:flex", body, f"{name}() must not use inline display:flex")
            self.assertIsNone(
                re.search(r'style="[^"]*width:\s*\d+px', body),
                f"{name}() must not use inline fixed-px widths",
            )

    def test_mobile_actlog_wrapping_css_and_title_attribute(self):
        mobile_m = re.search(r"@media\s*\(max-width:767px\)\{([\s\S]*?)\n\}", self.css)
        self.assertIsNotNone(mobile_m, "Missing @media (max-width:767px) block in deck/index.html")
        mobile_css = mobile_m.group(1)
        self.assertRegex(mobile_css, r"\.ledger-head\{[^}]*flex-wrap:wrap")
        self.assertRegex(mobile_css, r"\.ledger-head \.ledger-action\{[^}]*white-space:normal")
        self.assertRegex(mobile_css, r"\.ledger-head \.ledger-action\{[^}]*overflow:visible")
        self.assertRegex(mobile_css, r"\.ledger-head \.ledger-action\{[^}]*text-overflow:clip")
        self.assertRegex(mobile_css, r"\.ledger-head \.ledger-action\{[^}]*overflow-wrap:break-word")
        self.assertRegex(mobile_css, r"\.ledger-head \.ledger-action\{[^}]*word-break:break-word")
        draw_m = re.search(r"function drawACTLog\(\)\{[\s\S]*?\n\}", self.html)
        self.assertIsNotNone(draw_m)
        self.assertIn('class="ledger-main ledger-action" title="', draw_m.group(0))


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestLedgerWrappingLayoutBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_token = deck_server.AUTH_TOKEN
        cls.token = "ledger-wrapping-test-token-0123456789"
        deck_server.AUTH_TOKEN = cls.token

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        launch_kwargs = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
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

    def _open_seeded_deck(self, width, height):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))

        vault_rows = [
            {
                "name": "wifi_ring_20261224_180000.jsonl.gz",
                "size": 412672,
                "sha": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            },
            {
                "name": "ble_ring_20261224_180000_extended_capture_segment_0042.jsonl.gz",
                "size": 189440,
                "sha": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08",
            },
            {
                "name": "lte_ring_20261224_173000.jsonl.gz",
                "size": 626688,
                "sha": "4a7d1ed414474e4033ac29ccb8653d9b4a7d1ed414474e4033ac29ccb8653d9b",
            },
        ]

        def _handle_vault(route):
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(vault_rows),
            )

        def _handle_verify(route):
            req_body = json.loads(route.request.post_data or "{}")
            ok = req_body.get("name") == vault_rows[0]["name"]
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"ok": ok, "name": req_body.get("name", ""), "sha": req_body.get("sha", "")}),
            )

        def _handle_actlog(route):
            now_s = 1798146374
            rows = [
                {
                    "ts": now_s - 120,
                    "action": "wifi_channel_hop_reset",
                    "result": {"ok": True, "restarted": ["wifi_sniffer", "ble_scanner"]},
                },
                {
                    "ts": now_s - 17,
                    "action": "rf_watchdog_baseline_refresh_extended_diag",
                    "result": {"ok": False, "err": "timeout_waiting_for_wlan1mon_baseline_cal"},
                },
            ]
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(rows),
            )

        page.route("**/api/vault", _handle_vault)
        page.route("**/api/verify", _handle_verify)
        page.route("**/api/actlog", _handle_actlog)
        # Prevent unmocked FIELD SQLite endpoints (which return HTTP 200 empty
        # payloads when rf.db is absent) from overwriting test-seeded window.INS.
        page.route("**/api/insights*", lambda route: route.abort())
        page.route("**/api/hists*", lambda route: route.abort())
        page.route("**/api/meta*", lambda route: route.abort())

        page.goto(f"{self.base_url}/?deck_token={self.token}", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector("#main", timeout=10000)
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                window.NOW = 1798146374 * 1000;
                window.INS = {
                    contacts: {
                        'w:aa:bb:cc:dd:ee:01': { n: 248, dwell_h: 12.5, last_ago: 18, label: 'Perimeter_North_Sensor_Gateway_01', labeled: true },
                        'w:aa:bb:cc:dd:ee:02': { n: 104, dwell_h: 4.2, last_ago: 640, label: 'HomeNet_5G_Backhaul_Mesh', labeled: false },
                        'b:11:22:33:44:55:66': { n: 37, dwell_h: 0.8, last_ago: 2100, label: 'BLE-Beacon-Lobby-East-Wing', labeled: true }
                    }
                };
            }"""
        )
        page.wait_for_timeout(120)
        return ctx, page

    def _switch_and_draw(self, page, view_name):
        page.evaluate(
            """(v) => {
                var tab = document.querySelector('#tabs .tab[data-v="' + v + '"]');
                if (tab) tab.click();
                if (v === 'fx' && typeof drawVault === 'function') drawVault();
                if (v === 'pres' && typeof drawPresLedger === 'function') drawPresLedger();
                if (v === 'act' && typeof drawACTLog === 'function') drawACTLog();
            }""",
            view_name,
        )
        page.wait_for_timeout(150)

    def _measure_ledger(self, page, container_id, cell_selector):
        return page.evaluate(
            """(args) => {
                var el = document.getElementById(args.id);
                var r = el.getBoundingClientRect();
                var rows = Array.prototype.slice.call(el.querySelectorAll('.ledger-row'));
                var overlaps = [];
                var rowHeights = [];
                var singleLineRows = 0;

                rows.forEach(function(row, idx) {
                    var rr = row.getBoundingClientRect();
                    rowHeights.push(rr.height);
                    var cells = Array.prototype.slice.call(row.querySelectorAll(args.sel)).filter(function(c) {
                        var cr = c.getBoundingClientRect();
                        return cr.width > 0 && cr.height > 0;
                    });
                    var tops = cells.map(function(c) { return Math.round(c.getBoundingClientRect().top); });
                    if (tops.length > 0 && (Math.max.apply(null, tops) - Math.min.apply(null, tops)) <= 6) {
                        singleLineRows++;
                    }
                    for (var i = 0; i < cells.length; i++) {
                        for (var j = i + 1; j < cells.length; j++) {
                            var a = cells[i].getBoundingClientRect();
                            var b = cells[j].getBoundingClientRect();
                            var yOverlap = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
                            var xOverlap = Math.min(a.right, b.right) - Math.max(a.left, b.left);
                            if (yOverlap > 2 && xOverlap > 1) {
                                overlaps.push({
                                    row: idx,
                                    aText: cells[i].textContent.trim(),
                                    bText: cells[j].textContent.trim(),
                                    xOverlap: xOverlap,
                                    yOverlap: yOverlap
                                });
                            }
                        }
                    }
                });

                return {
                    vw: window.innerWidth,
                    docScrollW: document.documentElement.scrollWidth,
                    clientWidth: el.clientWidth,
                    scrollWidth: el.scrollWidth,
                    right: r.right,
                    rowCount: rows.length,
                    singleLineRows: singleLineRows,
                    overlaps: overlaps
                };
            }""",
            {"id": container_id, "sel": cell_selector},
        )

    def test_zero_overflow_and_no_cell_overlap_across_viewports_and_scales(self):
        ledgers = (
            ("fx", "vaultRows", ".ledger-main, .ledger-cell, .ledger-act"),
            ("pres", "presLedger", ".ledger-main, .ledger-cell"),
            ("act", "actLog", ".ledger-age, .ledger-action, .ledger-status, .ledger-json"),
        )
        for width, height in VIEWPORTS:
            ctx, page = self._open_seeded_deck(width, height)
            try:
                for root_px in TEXT_SCALES:
                    page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                    page.wait_for_timeout(80)
                    for view_name, container_id, cell_sel in ledgers:
                        with self.subTest(viewport=f"{width}x{height}", scale=root_px, ledger=container_id):
                            self._switch_and_draw(page, view_name)
                            m = self._measure_ledger(page, container_id, cell_sel)
                            self.assertGreater(m["rowCount"], 0, f"Expected rows in #{container_id}")
                            self.assertLessEqual(
                                m["scrollWidth"],
                                m["clientWidth"],
                                f"#{container_id} overflowed horizontally at {width}x{height} @ {root_px}: {m}",
                            )
                            self.assertLessEqual(
                                m["docScrollW"],
                                width + 0.5,
                                f"Document overflowed horizontally on #{container_id} at {width}x{height} @ {root_px}: {m}",
                            )
                            self.assertEqual(
                                m["overlaps"],
                                [],
                                f"Adjacent cells overlapped in #{container_id} at {width}x{height} @ {root_px}: {m}",
                            )

                            if width == 1280 and root_px == "16px":
                                self.assertEqual(
                                    m["singleLineRows"],
                                    m["rowCount"],
                                    f"Expected single-line rows on 1280x800 @ 100% in #{container_id}: {m}",
                                )
                            if width == 360 and root_px == "16px":
                                self.assertEqual(
                                    m["singleLineRows"],
                                    0,
                                    f"Expected wrapped multi-line rows on 360x640 @ 100% in #{container_id}: {m}",
                                )

                            if container_id == "presLedger":
                                pres_metrics = page.evaluate(
                                    """() => {
                                        var rows = Array.prototype.slice.call(document.querySelectorAll('#presLedger .ledger-pres'));
                                        return rows.map(function(row) {
                                            var main = row.querySelector('.ledger-main');
                                            return {
                                                key: row.getAttribute('data-k') || '',
                                                role: row.getAttribute('role') || '',
                                                tabindex: row.getAttribute('tabindex') || '',
                                                text: main ? main.textContent.trim() : '',
                                                title: main ? (main.getAttribute('title') || '') : '',
                                                clientWidth: main ? main.clientWidth : 0,
                                                scrollWidth: main ? main.scrollWidth : 0
                                            };
                                        });
                                    }"""
                                )
                                self.assertEqual(len(pres_metrics), 3)
                                for pm in pres_metrics:
                                    self.assertTrue(pm["key"], f"Missing data-k on .ledger-pres at {width}x{height} @ {root_px}: {pm}")
                                    self.assertEqual(pm["role"], "button")
                                    self.assertEqual(pm["tabindex"], "0")
                                    self.assertTrue(pm["title"], f"Missing title on .ledger-main at {width}x{height} @ {root_px}: {pm}")
                                    self.assertEqual(pm["title"], pm["text"])
                                    self.assertLessEqual(
                                        pm["scrollWidth"],
                                        pm["clientWidth"] + 0.5,
                                        f".ledger-pres .ledger-main clipped at {width}x{height} @ {root_px}: {pm}",
                                    )

                            if container_id == "vaultRows":
                                verify_metrics = page.evaluate(
                                    """() => {
                                        var c = document.getElementById('vaultRows');
                                        var cr = c.getBoundingClientRect();
                                        var btns = Array.prototype.slice.call(c.querySelectorAll('.alr-act'));
                                        return btns.map(function(b) {
                                            var br = b.getBoundingClientRect();
                                            var sib = b.parentNode ? b.parentNode.querySelector('.alr-state') : null;
                                            return {
                                                right: br.right,
                                                containerRight: cr.right,
                                                vw: window.innerWidth,
                                                hasDirectSiblingState: !!sib && sib.parentNode === b.parentNode
                                            };
                                        });
                                    }"""
                                )
                                self.assertEqual(len(verify_metrics), 3)
                                for vm in verify_metrics:
                                    self.assertTrue(vm["hasDirectSiblingState"])
                                    self.assertLessEqual(
                                        vm["right"],
                                        vm["containerRight"] + 0.5,
                                        f"VERIFY clipped past #vaultRows at {width}x{height} @ {root_px}: {vm}",
                                    )
                                    self.assertLessEqual(
                                        vm["right"],
                                        vm["vw"] + 0.5,
                                        f"VERIFY clipped past viewport at {width}x{height} @ {root_px}: {vm}",
                                    )
            finally:
                ctx.close()

    def test_vault_verify_click_updates_sibling_status_ok_and_mismatch(self):
        ctx, page = self._open_seeded_deck(360, 640)
        try:
            self._switch_and_draw(page, "fx")
            btns = page.locator("#vaultRows .alr-act")
            self.assertEqual(btns.count(), 3)

            btns.nth(0).click()
            page.wait_for_function("() => document.getElementById('vv_0').textContent === 'OK'", timeout=5000)

            btns.nth(1).click()
            page.wait_for_function("() => document.getElementById('vv_1').textContent === 'MISMATCH'", timeout=5000)

            # Confirm still zero overflow after status badges appear
            m = self._measure_ledger(page, "vaultRows", ".ledger-main, .ledger-cell, .ledger-act")
            self.assertLessEqual(m["scrollWidth"], m["clientWidth"], f"#vaultRows overflowed after VERIFY: {m}")
            self.assertEqual(m["overlaps"], [], f"#vaultRows cells overlapped after VERIFY: {m}")
        finally:
            ctx.close()

    def test_actlog_narrow_viewport_wraps_all_builtin_and_custom_actions(self):
        builtin_actions = [
            "baseline",
            "decode",
            "selfpull",
            "export",
            "reload_kiosk",
            "brightness",
            "governor",
            "guard_toggle",
            "webhook",
        ]
        now_s = 1798146374

        # Batch 1: all 9 built-in ACTS keys in OK and FAIL states (18 rows) + 1 long custom key (19 rows max rendered)
        batch_builtin = []
        offset = 600
        for act in builtin_actions:
            batch_builtin.append({
                "ts": now_s - offset,
                "action": act,
                "result": {"ok": True, "action": act},
            })
            offset -= 20
            batch_builtin.append({
                "ts": now_s - offset,
                "action": act,
                "result": {"ok": False, "err": f"{act}_failed"},
            })
            offset -= 20
        batch_builtin.append({
            "ts": now_s - 15,
            "action": "rf_watchdog_baseline_refresh_extended_diag",
            "result": {"ok": False, "err": "timeout_waiting_for_wlan1mon_baseline_cal"},
        })

        # Batch 2: additional long custom keys and edge-case action values
        batch_custom = [
            {
                "ts": now_s - 90,
                "action": "wifi_channel_hop_reset",
                "result": {"ok": True, "restarted": ["wifi_sniffer", "ble_scanner"]},
            },
            {
                "ts": now_s - 60,
                "action": "rf_watchdog_baseline_refresh_extended_diag",
                "result": {"ok": False, "err": "timeout_waiting_for_wlan1mon_baseline_cal"},
            },
            {
                "ts": now_s - 30,
                "action": "custom_super_long_identifier_without_spaces_0123456789abcdef",
                "result": {"ok": True, "code": 0},
            },
            {
                "ts": now_s - 10,
                "action": "",
                "result": {"ok": True},
            },
        ]

        ctx, page = self._open_seeded_deck(320, 568)
        try:
            active_rows = {"rows": batch_builtin}
            page.unroute("**/api/actlog")
            page.route(
                "**/api/actlog",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(active_rows["rows"]),
                ),
            )

            for batch_name, rows in (("builtin_ok_fail_and_long", batch_builtin), ("custom_and_edge", batch_custom)):
                active_rows["rows"] = rows
                for root_px in TEXT_SCALES:
                    with self.subTest(batch=batch_name, viewport="320x568", scale=root_px):
                        page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                        page.wait_for_timeout(80)
                        self._switch_and_draw(page, "act")

                        m = self._measure_ledger(page, "actLog", ".ledger-age, .ledger-action, .ledger-status, .ledger-json")
                        self.assertEqual(m["rowCount"], len(rows), f"Expected {len(rows)} rendered rows: {m}")
                        self.assertLessEqual(
                            m["scrollWidth"],
                            m["clientWidth"],
                            f"#actLog overflowed horizontally at 320x568 @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["docScrollW"],
                            320 + 0.5,
                            f"Document overflowed horizontally at 320x568 @ {root_px}: {m}",
                        )
                        self.assertEqual(
                            m["overlaps"],
                            [],
                            f"Cells overlapped in #actLog at 320x568 @ {root_px}: {m}",
                        )

                        action_metrics = page.evaluate(
                            """() => {
                                var c = document.getElementById('actLog');
                                var cr = c.getBoundingClientRect();
                                var els = Array.prototype.slice.call(c.querySelectorAll('.ledger-head .ledger-action'));
                                return els.map(function(el) {
                                    var r = el.getBoundingClientRect();
                                    return {
                                        text: el.textContent,
                                        title: el.getAttribute('title'),
                                        hasTitleAttr: el.hasAttribute('title'),
                                        scrollWidth: el.scrollWidth,
                                        clientWidth: el.clientWidth,
                                        right: r.right,
                                        containerRight: cr.right
                                    };
                                });
                            }"""
                        )
                        self.assertEqual(len(action_metrics), len(rows))
                        expected_newest_first = [r["action"] for r in reversed(rows)]
                        self.assertEqual([am["text"] for am in action_metrics], expected_newest_first)
                        for am in action_metrics:
                            self.assertTrue(am["hasTitleAttr"], f"Missing title attribute on .ledger-action: {am}")
                            self.assertEqual(am["title"], am["text"], f"title attribute mismatch: {am}")
                            self.assertLessEqual(
                                am["scrollWidth"],
                                am["clientWidth"],
                                f"Action truncated at 320x568 @ {root_px}: {am}",
                            )
                            self.assertLessEqual(
                                am["right"],
                                am["containerRight"] + 0.5,
                                f"Action exceeded #actLog right edge at 320x568 @ {root_px}: {am}",
                            )
        finally:
            ctx.close()

    def test_pres_ledger_tooltips_fallback_and_drawer_access(self):
        from urllib.parse import parse_qs, urlparse

        for width, height in ((360, 640), (1280, 800)):
            ctx, page = self._open_seeded_deck(width, height)
            try:
                def _handle_contact(route):
                    qs = parse_qs(urlparse(route.request.url).query)
                    k = (qs.get("key") or [""])[0]
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({
                            "key": k,
                            "facts": {"ssid": k, "rssi": -54},
                            "note": "",
                            "watched": False,
                            "hist": [],
                        }),
                    )

                page.route("**/api/contact*", _handle_contact)
                page.evaluate(
                    """() => {
                        window.INS = {
                            contacts: {
                                'w:aa:bb:cc:dd:ee:01': { n: 248, dwell_h: 12.5, last_ago: 18, label: 'CORP_GUEST_WIFI_NORTH_TOWER_5GHZ', labeled: true },
                                'w:aa:bb:cc:dd:ee:02': { n: 104, dwell_h: 4.2, last_ago: 640, label: 'XFINITY_MESH_SECTOR_7_5G', labeled: false },
                                'w:de:ad:be:ef:00:99': { n: 55, dwell_h: 1.5, last_ago: 90, label: '', labeled: false },
                                'b:ca:fe:ba:be:11:22': { n: 37, dwell_h: 0.8, last_ago: 2100, labeled: true }
                            }
                        };
                    }"""
                )
                for root_px in TEXT_SCALES:
                    with self.subTest(viewport=f"{width}x{height}", scale=root_px):
                        page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                        page.wait_for_timeout(80)
                        self._switch_and_draw(page, "pres")

                        rows_info = page.evaluate(
                            """() => {
                                var rows = Array.prototype.slice.call(document.querySelectorAll('#presLedger .ledger-pres'));
                                return rows.map(function(row) {
                                    var main = row.querySelector('.ledger-main');
                                    return {
                                        key: row.getAttribute('data-k') || '',
                                        text: main ? main.textContent.trim() : '',
                                        title: main ? (main.getAttribute('title') || '') : '',
                                        clientWidth: main ? main.clientWidth : 0,
                                        scrollWidth: main ? main.scrollWidth : 0
                                    };
                                });
                            }"""
                        )
                        self.assertEqual(len(rows_info), 4)
                        expected = [
                            ("w:aa:bb:cc:dd:ee:01", "CORP_GUEST_WIFI_NORTH_TOWER_5GHZ"),
                            ("w:aa:bb:cc:dd:ee:02", "XFINITY_MESH_SECTOR_7_5G"),
                            ("w:de:ad:be:ef:00:99", "de:ad:be:ef:00"),
                            ("b:ca:fe:ba:be:11:22", "ca:fe:ba:be:11"),
                        ]
                        for info, (exp_k, exp_lbl) in zip(rows_info, expected):
                            self.assertEqual(info["key"], exp_k)
                            self.assertEqual(info["text"], exp_lbl)
                            self.assertEqual(info["title"], exp_lbl)
                            self.assertLessEqual(
                                info["scrollWidth"],
                                info["clientWidth"] + 0.5,
                                f"Clipped .ledger-main at {width}x{height} @ {root_px}: {info}",
                            )

                # Reset to 100% scale to verify click, Enter, and Space drawer activation
                page.evaluate("() => { document.documentElement.style.fontSize = '16px'; }")
                page.wait_for_timeout(60)
                self._switch_and_draw(page, "pres")

                # 1. Click opens drawer
                page.locator("#presLedger .ledger-pres").nth(0).click()
                page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'", timeout=5000)
                self.assertEqual(page.evaluate("() => window.DRAWK"), "w:aa:bb:cc:dd:ee:01")
                page.evaluate("() => { if (typeof closeDrawer === 'function') closeDrawer(); else document.getElementById('drawer').style.display = 'none'; }")
                page.wait_for_timeout(40)

                # 2. Enter opens drawer
                row1 = page.locator("#presLedger .ledger-pres").nth(1)
                row1.focus()
                page.keyboard.press("Enter")
                page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'", timeout=5000)
                self.assertEqual(page.evaluate("() => window.DRAWK"), "w:aa:bb:cc:dd:ee:02")
                page.evaluate("() => { if (typeof closeDrawer === 'function') closeDrawer(); else document.getElementById('drawer').style.display = 'none'; }")
                page.wait_for_timeout(40)

                # 3. Space opens drawer without scrolling #presLedger
                row2 = page.locator("#presLedger .ledger-pres").nth(2)
                row2.focus()
                scroll_before = page.evaluate("() => document.getElementById('presLedger').scrollTop")
                page.keyboard.press("Space")
                page.wait_for_function("() => document.getElementById('drawer').style.display === 'block'", timeout=5000)
                self.assertEqual(page.evaluate("() => window.DRAWK"), "w:de:ad:be:ef:00:99")
                scroll_after = page.evaluate("() => document.getElementById('presLedger').scrollTop")
                self.assertEqual(scroll_after, scroll_before)
                page.evaluate("() => { if (typeof closeDrawer === 'function') closeDrawer(); else document.getElementById('drawer').style.display = 'none'; }")
            finally:
                ctx.close()


if __name__ == "__main__":
    unittest.main()
