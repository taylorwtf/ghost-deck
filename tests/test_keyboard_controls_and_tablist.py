"""Playwright E2E tests for native button conversion, WAI-ARIA tablist, dynamic control keyboard activation, and focus outlines."""

import functools
import json
import threading
import time
import unittest
from http.server import ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    _QuietHandler,
    _install_api_stubs,
)

EXPECTED_VIEWS = ("hud", "wifi", "lte", "alr", "fx", "field", "pres", "graph", "act")


def _install_rich_api_stubs(page):
    """Install base API stubs plus rich dynamic fixtures for contacts, alerts, vault, presence, and operators."""
    _install_api_stubs(page)
    now = int(time.time())
    state = {"acks": [], "actions": [], "selected_ops": [], "verifies": [], "watched": False}

    def handle_stage2(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "state": {
                        "wifi": {"status": "live", "age": 1, "n": 2},
                        "lte": {"status": "live", "age": 1, "n": 1},
                    },
                    "wifi": [
                        {
                            "bssid": "aa:bb:cc:dd:ee:01",
                            "ssid": "GHOST-NET",
                            "mhz": 2437,
                            "chan": 6,
                            "rssi": -54,
                            "cipher": "WPA2",
                            "first": now - 3600,
                            "last": now - 5,
                            "src": "wlan1",
                        },
                        {
                            "bssid": "aa:bb:cc:dd:ee:02",
                            "ssid": "BEACON-5G",
                            "mhz": 5180,
                            "chan": 36,
                            "rssi": -68,
                            "cipher": "WPA3",
                            "first": now - 7200,
                            "last": now - 15,
                            "src": "wlan1",
                        },
                    ],
                    "watchdog": {
                        "rules": [{"name": "NEW_BSSID", "armed": True}],
                        "alerts": [
                            {
                                "id": "alr-101",
                                "ts": "2026-12-30T16:00:00Z",
                                "sev": "HIGH",
                                "rule": "NEW_BSSID",
                                "data": "aa:bb:cc:dd:ee:01 GHOST-NET",
                            }
                        ],
                    },
                    "ring": [],
                    "ts": now,
                }
            ),
        )

    def handle_insights(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "contacts": {
                        "w:aa:bb:cc:dd:ee:01": {
                            "label": "GHOST-NET",
                            "last_ago": 10,
                            "close": -54,
                            "close_ago": 10,
                            "dwell_h": 1.5,
                            "slope": 1.2,
                            "last_rssi": -54,
                            "hours": [0] * 22 + [3, 5],
                        },
                        "w:aa:bb:cc:dd:ee:02": {
                            "label": "BEACON-5G",
                            "last_ago": 45,
                            "close": -68,
                            "close_ago": 45,
                            "dwell_h": 2.0,
                            "slope": -0.5,
                            "last_rssi": -68,
                            "hours": [0] * 22 + [2, 4],
                        },
                    },
                    "arrivals": ["w:aa:bb:cc:dd:ee:01"],
                    "approaching": ["w:aa:bb:cc:dd:ee:01"],
                    "receding": [],
                }
            ),
        )

    def handle_vault(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                [
                    {
                        "name": "ring_20261230_1600.pcap",
                        "size": 65536,
                        "sha": "abcdef0123456789abcdef0123456789",
                        "present": True,
                    }
                ]
            ),
        )

    def handle_verify(route):
        try:
            body = json.loads(route.request.post_data or "{}")
        except Exception:
            body = {}
        state["verifies"].append(body)
        route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True}))

    def handle_ack(route):
        try:
            body = json.loads(route.request.post_data or "{}")
        except Exception:
            body = {}
        state["acks"].append(body)
        route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True}))

    def handle_contact(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "key": "w:aa:bb:cc:dd:ee:01",
                    "watch": state["watched"],
                    "note": "",
                    "active_days_7d": 3,
                    "facts": {
                        "ssid": "GHOST-NET",
                        "bssid": "aa:bb:cc:dd:ee:01",
                        "mhz": 2437,
                        "chan": 6,
                        "rssi": -54,
                        "cipher": "WPA2",
                        "first": now - 3600,
                        "last": now - 5,
                    },
                    "hist": [[now - 120, -60], [now - 60, -56], [now - 5, -54]],
                }
            ),
        )

    def handle_action(route):
        try:
            body = json.loads(route.request.post_data or "{}")
        except Exception:
            body = {}
        state["actions"].append(body)
        if body.get("action") == "watch_add":
            state["watched"] = True
        elif body.get("action") == "watch_del":
            state["watched"] = False
        route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "msg": "done"}))

    def handle_op_list(route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(
                {
                    "grok_ready": False,
                    "active": {
                        "name": "RECON01",
                        "portrait": "/assets/operator_rig.webp",
                        "source": "local",
                    },
                    "items": [
                        {
                            "name": "RECON01",
                            "portrait": "/assets/operator_rig.webp",
                            "source": "local",
                        },
                        {
                            "name": "SPECTRE02",
                            "portrait": "/assets/operator_rig.webp?v=2",
                            "source": "local",
                        },
                    ],
                }
            ),
        )

    def handle_op_select(route):
        try:
            body = json.loads(route.request.post_data or "{}")
        except Exception:
            body = {}
        state["selected_ops"].append(body)
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"ok": True, "active": body}),
        )

    page.route("**/api/stage2", handle_stage2)
    page.route("**/api/insights", handle_insights)
    page.route("**/api/vault", handle_vault)
    page.route("**/api/verify", handle_verify)
    page.route("**/api/ack", handle_ack)
    page.route("**/api/contact*", handle_contact)
    page.route("**/api/action", handle_action)
    page.route("**/api/operator/list", handle_op_list)
    page.route("**/api/operator/select", handle_op_select)
    return state


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestKeyboardControlsAndTablist(unittest.TestCase):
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

    def _open_deck(self, width, height):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        state = _install_rich_api_stubs(page)
        page.goto(self.base_url, wait_until="load")
        page.evaluate("document.fonts ? document.fonts.ready : Promise.resolve()")
        page.wait_for_timeout(300)

        # Verify #enterB is a native button before dismissing splash
        enter_tag = page.evaluate(
            "() => { var b = document.getElementById('enterB'); return { tag: b.tagName, type: b.getAttribute('type') }; }"
        )
        self.assertEqual(enter_tag, {"tag": "BUTTON", "type": "button"})

        page.locator("#enterB").focus()
        page.keyboard.press("Enter")
        page.wait_for_timeout(350)
        page.evaluate("() => { if (typeof poll === 'function') poll(); }")
        page.wait_for_selector("#cb .row[data-k]", timeout=5000)
        return ctx, page, errors, state

    def test_static_controls_are_native_buttons_and_tablist_works_with_keys_disabled(self):
        ctx, page, errors, _ = self._open_deck(1280, 800)
        try:
            audit = page.evaluate(
                """() => {
                    var ids = [
                        'findBtn', 'opBtn', 'sndBtn', 'eyeBtn', 'nightBtn', 'keysBtn', 'tmBtn',
                        'opCycleBtn', 'opGenBtn', 'alrExport', 'btnExport',
                        'repX', 'repCopy', 'dwX', 'dwNB', 'dwS', 'palX', 'opDrwX'
                    ];
                    var bad = [];
                    for (var i = 0; i < ids.length; i++) {
                        var el = document.getElementById(ids[i]);
                        if (!el || el.tagName !== 'BUTTON' || el.getAttribute('type') !== 'button') {
                            bad.push({ id: ids[i], tag: el ? el.tagName : null, type: el ? el.getAttribute('type') : null });
                        }
                    }
                    var groupSelectors = ['#fbar .tb', '#sceneRow [data-s]', '#opPresets .op-chip', '#tabs .tab'];
                    for (var g = 0; g < groupSelectors.length; g++) {
                        var nodes = document.querySelectorAll(groupSelectors[g]);
                        if (!nodes.length) bad.push({ selector: groupSelectors[g], count: 0 });
                        for (var j = 0; j < nodes.length; j++) {
                            if (nodes[j].tagName !== 'BUTTON' || nodes[j].getAttribute('type') !== 'button') {
                                bad.push({ selector: groupSelectors[g], idx: j, tag: nodes[j].tagName });
                            }
                        }
                    }
                    var tabsEl = document.getElementById('tabs');
                    var tabInfo = [];
                    var tabs = document.querySelectorAll('#tabs .tab');
                    for (var t = 0; t < tabs.length; t++) {
                        var ctrl = tabs[t].getAttribute('aria-controls');
                        var panel = ctrl ? document.getElementById(ctrl) : null;
                        tabInfo.push({
                            id: tabs[t].id,
                            view: tabs[t].getAttribute('data-v'),
                            role: tabs[t].getAttribute('role'),
                            selected: tabs[t].getAttribute('aria-selected'),
                            tabindex: tabs[t].getAttribute('tabindex'),
                            controls: ctrl,
                            panelRole: panel ? panel.getAttribute('role') : null,
                            panelLabelledBy: panel ? panel.getAttribute('aria-labelledby') : null
                        });
                    }
                    return {
                        bad: bad,
                        tablistRole: tabsEl.getAttribute('role'),
                        tablistLabel: tabsEl.getAttribute('aria-label'),
                        tabInfo: tabInfo
                    };
                }"""
            )
            self.assertEqual(audit["bad"], [], f"Non-button static controls found: {audit['bad']}")
            self.assertEqual(audit["tablistRole"], "tablist")
            self.assertTrue(audit["tablistLabel"])
            self.assertEqual(len(audit["tabInfo"]), 9)
            for idx, info in enumerate(audit["tabInfo"]):
                self.assertEqual(info["role"], "tab")
                self.assertEqual(info["selected"], "true" if idx == 0 else "false")
                self.assertEqual(info["tabindex"], "0" if idx == 0 else "-1")
                self.assertEqual(info["controls"], f"v-{info['view']}")
                self.assertEqual(info["panelRole"], "tabpanel")
                self.assertEqual(info["panelLabelledBy"], info["id"])

            # Disable single-key shortcuts via keyboard on #keysBtn
            page.locator("#keysBtn").focus()
            page.keyboard.press("Space")
            keys_state = page.evaluate(
                "() => ({ enabled: KEYS_ENABLED, pressed: document.getElementById('keysBtn').getAttribute('aria-pressed') })"
            )
            self.assertFalse(keys_state["enabled"])
            self.assertEqual(keys_state["pressed"], "false")

            # Toggle topbar buttons via keyboard while KEYS_ENABLED is false
            for btn_id, initial_pressed in (("sndBtn", "true"), ("eyeBtn", "false"), ("nightBtn", "false")):
                before = page.evaluate(f"() => document.getElementById('{btn_id}').getAttribute('aria-pressed')")
                self.assertEqual(before, initial_pressed)
                page.locator(f"#{btn_id}").focus()
                page.keyboard.press("Enter")
                after = page.evaluate(f"() => document.getElementById('{btn_id}').getAttribute('aria-pressed')")
                self.assertEqual(after, "false" if initial_pressed == "true" else "true")
                # Restore
                page.keyboard.press("Space")
                restored = page.evaluate(f"() => document.getElementById('{btn_id}').getAttribute('aria-pressed')")
                self.assertEqual(restored, initial_pressed)

            # Tab from #tmBtn directly into active tab #tab-hud, then navigate all 9 views with arrow keys + Home/End
            page.locator("#tmBtn").focus()
            page.keyboard.press("Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "tab-hud")

            for expected_view in EXPECTED_VIEWS[1:]:
                page.keyboard.press("ArrowDown")
                st = page.evaluate(
                    """() => ({
                        view: VIEW,
                        activeId: document.activeElement.id,
                        selected: document.activeElement.getAttribute('aria-selected'),
                        tabindex: document.activeElement.getAttribute('tabindex'),
                        zeroTabs: document.querySelectorAll('#tabs .tab[tabindex="0"]').length
                    })"""
                )
                self.assertEqual(st["view"], expected_view)
                self.assertEqual(st["activeId"], f"tab-{expected_view}")
                self.assertEqual(st["selected"], "true")
                self.assertEqual(st["tabindex"], "0")
                self.assertEqual(st["zeroTabs"], 1)

            # Home -> hud, End -> act, ArrowUp -> graph
            page.keyboard.press("Home")
            self.assertEqual(page.evaluate("() => VIEW"), "hud")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "tab-hud")
            page.keyboard.press("End")
            self.assertEqual(page.evaluate("() => VIEW"), "act")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "tab-act")
            page.keyboard.press("ArrowUp")
            self.assertEqual(page.evaluate("() => VIEW"), "graph")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "tab-graph")
            page.keyboard.press("Home")
            self.assertEqual(page.evaluate("() => VIEW"), "hud")
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_overlay_aria_expanded_focus_restoration_and_dynamic_controls(self):
        ctx, page, errors, state = self._open_deck(1280, 800)
        try:
            # 1. #findBtn -> #pal aria-expanded + Escape focus restoration + #palL native button activation
            page.locator("#findBtn").focus()
            page.keyboard.press("Enter")
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('pal')).display"), "block")
            self.assertEqual(page.evaluate("() => document.getElementById('findBtn').getAttribute('aria-expanded')"), "true")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "palI")

            pal_btns = page.evaluate(
                """() => {
                    var items = document.querySelectorAll('#palL .pr');
                    var tags = [];
                    for (var i = 0; i < items.length; i++) tags.push(items[i].tagName + ':' + items[i].getAttribute('type'));
                    return tags;
                }"""
            )
            self.assertGreater(len(pal_btns), 0)
            self.assertTrue(all(t == "BUTTON:button" for t in pal_btns), f"Non-button #palL items: {pal_btns}")

            page.keyboard.press("Escape")
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('pal')).display"), "none")
            self.assertEqual(page.evaluate("() => document.getElementById('findBtn').getAttribute('aria-expanded')"), "false")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "findBtn")

            # Open #pal again, tab to first contact item and activate with Enter -> opens #drawer
            page.keyboard.press("Enter")
            page.locator("#palL .pr[data-k]").first.focus()
            page.keyboard.press("Enter")
            page.wait_for_timeout(150)
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('drawer')).display"), "block")
            self.assertEqual(page.evaluate("() => document.getElementById('dwS').getAttribute('aria-pressed')"), "false")
            page.locator("#dwS").focus()
            page.keyboard.press("Space")
            page.wait_for_timeout(150)
            self.assertEqual(page.evaluate("() => document.getElementById('dwS').getAttribute('aria-pressed')"), "true")
            page.locator("#dwX").focus()
            page.keyboard.press("Enter")
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('drawer')).display"), "none")

            # 2. #cb contact rows keyboard activation via Enter and Space
            cb_row = page.locator("#cb .row[data-k]").first
            cb_attrs = cb_row.evaluate("el => ({ tabIndex: el.getAttribute('tabindex'), role: el.getAttribute('role') })")
            self.assertEqual(cb_attrs, {"tabIndex": "0", "role": "button"})
            cb_row.focus()
            page.keyboard.press("Space")
            page.wait_for_timeout(150)
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('drawer')).display"), "block")
            page.keyboard.press("Escape")
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('drawer')).display"), "none")

            # 3. #alrBox ACK/DIS native buttons
            ack_btn = page.locator("#alrBox .alr-act[data-st='ACK']").first
            self.assertEqual(ack_btn.evaluate("el => el.tagName + ':' + el.getAttribute('type')"), "BUTTON:button")
            ack_btn.focus()
            page.keyboard.press("Enter")
            page.wait_for_timeout(150)
            self.assertTrue(any(a.get("state") == "ACK" for a in state["acks"]), f"ACK not sent: {state['acks']}")

            # 4. #opBtn -> #opDrawer aria-expanded, #opRoster .op-card buttons, and focus restoration
            page.locator("#opBtn").focus()
            page.keyboard.press("Space")
            page.wait_for_timeout(150)
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('opDrawer')).display"), "block")
            self.assertEqual(page.evaluate("() => document.getElementById('opBtn').getAttribute('aria-expanded')"), "true")
            roster_info = page.evaluate(
                """() => {
                    var cards = document.querySelectorAll('#opRoster .op-card');
                    var out = [];
                    for (var i = 0; i < cards.length; i++) {
                        out.push({ tag: cards[i].tagName, type: cards[i].getAttribute('type'), pressed: cards[i].getAttribute('aria-pressed') });
                    }
                    return out;
                }"""
            )
            self.assertGreaterEqual(len(roster_info), 2)
            self.assertEqual(roster_info[0], {"tag": "BUTTON", "type": "button", "pressed": "true"})
            self.assertEqual(roster_info[1], {"tag": "BUTTON", "type": "button", "pressed": "false"})
            page.locator("#opRoster .op-card").nth(1).focus()
            page.keyboard.press("Enter")
            page.wait_for_timeout(150)
            self.assertTrue(any(op.get("name") == "SPECTRE02" for op in state["selected_ops"]))
            page.locator("#opDrwX").focus()
            page.keyboard.press("Enter")
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('opDrawer')).display"), "none")
            self.assertEqual(page.evaluate("() => document.getElementById('opBtn').getAttribute('aria-expanded')"), "false")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "opBtn")

            # 5. Forensics #vaultRows VERIFY button
            page.evaluate("() => setView('fx')")
            page.wait_for_timeout(200)
            verify_btn = page.locator("#vaultRows .alr-act").first
            self.assertEqual(verify_btn.evaluate("el => el.tagName + ':' + el.getAttribute('type')"), "BUTTON:button")
            verify_btn.focus()
            page.keyboard.press("Enter")
            page.wait_for_timeout(150)
            self.assertEqual(len(state["verifies"]), 1)

            # 6. Field #fbar aria-pressed toggle
            page.evaluate("() => setView('field')")
            page.wait_for_timeout(150)
            wifi_toggle = page.locator("#fbar .tb[data-l='wifi']")
            self.assertEqual(wifi_toggle.get_attribute("aria-pressed"), "true")
            wifi_toggle.focus()
            page.keyboard.press("Space")
            self.assertEqual(wifi_toggle.get_attribute("aria-pressed"), "false")

            # 7. Presence #presNow chips and #presGrid rows
            page.evaluate("() => setView('pres')")
            page.wait_for_timeout(200)
            chip = page.locator("#presNow .chip").first
            self.assertEqual(chip.evaluate("el => el.tagName + ':' + el.getAttribute('type')"), "BUTTON:button")
            chip.focus()
            page.keyboard.press("Enter")
            page.wait_for_timeout(150)
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('drawer')).display"), "block")
            page.keyboard.press("Escape")

            prow = page.locator("#presGrid .prow[data-k]").first
            self.assertEqual(prow.evaluate("el => ({ tabIndex: el.getAttribute('tabindex'), role: el.getAttribute('role') })"), {"tabIndex": "0", "role": "button"})
            prow.focus()
            page.keyboard.press("Enter")
            page.wait_for_timeout(150)
            self.assertEqual(page.evaluate("() => getComputedStyle(document.getElementById('drawer')).display"), "block")
            page.keyboard.press("Escape")

            # 8. Deck Controls #sceneRow aria-pressed & #actGrid buttons
            page.evaluate("() => setView('act')")
            page.wait_for_timeout(150)
            act_btn = page.locator("#actGrid button[data-a]").first
            self.assertEqual(act_btn.evaluate("el => el.tagName + ':' + el.getAttribute('type')"), "BUTTON:button")
            hunt_btn = page.locator("#sceneRow button[data-s='hunt']")
            self.assertEqual(hunt_btn.get_attribute("aria-pressed"), "false")
            hunt_btn.focus()
            page.keyboard.press("Enter")
            self.assertEqual(hunt_btn.get_attribute("aria-pressed"), "true")
            self.assertEqual(page.locator("#sceneRow button[data-s='patrol']").get_attribute("aria-pressed"), "false")
            self.assertEqual(errors, [])
        finally:
            ctx.close()

    def test_focus_outlines_and_zero_overflow_across_viewports(self):
        for vw, vh in ((1280, 800), (960, 600), (360, 640)):
            with self.subTest(viewport=f"{vw}x{vh}"):
                ctx, page, errors, _ = self._open_deck(vw, vh)
                try:
                    for selector in ("#findBtn", "#opBtn", "#sndBtn", "#tab-hud", "#opCycleBtn", "#alrExport", "#cb .row[data-k]"):
                        el = page.locator(selector).first
                        el.focus()
                        info = el.evaluate(
                            """el => {
                                var cs = getComputedStyle(el);
                                return {
                                    focused: document.activeElement === el,
                                    outlineWidth: cs.outlineWidth,
                                    outlineStyle: cs.outlineStyle,
                                    overflow: document.documentElement.scrollWidth > window.innerWidth + 1
                                };
                            }"""
                        )
                        self.assertTrue(info["focused"], f"{selector} did not receive focus at {vw}x{vh}")
                        self.assertEqual(info["outlineWidth"], "2px", f"{selector} missing 2px outline at {vw}x{vh}: {info}")
                        self.assertNotEqual(info["outlineStyle"], "none")
                        self.assertFalse(info["overflow"], f"Horizontal overflow at {vw}x{vh} when focusing {selector}")
                    self.assertEqual(errors, [])
                finally:
                    ctx.close()


if __name__ == "__main__":
    unittest.main()
