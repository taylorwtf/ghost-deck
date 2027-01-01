"""ES5 and Playwright keyboard audit tests for HUD controls, tablist/tabs, and delegated Enter/Space activation."""

import functools
import json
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

from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    _QuietHandler,
    _install_api_stubs,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")


def _read_index_html():
    with open(INDEX_HTML, encoding="utf-8") as fh:
        return fh.read()


def _find_acorn():
    for candidate in (
        shutil.which("acorn"),
        "/opt/npm-tools/node_modules/.bin/acorn",
    ):
        if candidate and os.path.exists(candidate):
            return candidate
    return None


class TestHudKeyboardStaticAndEs5(unittest.TestCase):
    def test_static_hud_controls_and_tablist_attributes(self):
        html = _read_index_html()

        # Top bar non-button controls
        for ctrl_id in ("findBtn", "opBtn", "sndBtn", "eyeBtn", "nightBtn"):
            m = re.search(rf'<span\b[^>]*\bid="{ctrl_id}"[^>]*>', html)
            self.assertIsNotNone(m, f"Missing #{ctrl_id}")
            tag = m.group(0)
            self.assertIn('tabindex="0"', tag, f"#{ctrl_id} missing tabindex=0")
            self.assertIn('role="button"', tag, f"#{ctrl_id} missing role=button")

        for toggle_id in ("sndBtn", "eyeBtn", "nightBtn"):
            m = re.search(rf'<span\b[^>]*\bid="{toggle_id}"[^>]*>', html)
            self.assertIn('aria-pressed="', m.group(0), f"#{toggle_id} missing aria-pressed")

        # Tablist & 9 tabs
        tablist_m = re.search(r'<div\b[^>]*\bid="tabs"[^>]*>', html)
        self.assertIsNotNone(tablist_m, "Missing #tabs")
        self.assertIn('role="tablist"', tablist_m.group(0))

        tab_tags = re.findall(r'<div\b[^>]*\bclass="tab(?:\s+on)?"[^>]*>', html)
        self.assertEqual(len(tab_tags), 9, f"Expected 9 .tab elements, got {len(tab_tags)}")
        for tag in tab_tags:
            self.assertIn('role="tab"', tag)
            self.assertIn('tabindex="0"', tag)
            self.assertIn('aria-selected="', tag)

        # Other static non-semantic controls
        for ctrl_id in ("opCycleBtn", "opGenBtn", "alrExport", "btnExport", "enterB"):
            m = re.search(rf'<(?:span|div)\b[^>]*\bid="{ctrl_id}"[^>]*>', html)
            self.assertIsNotNone(m, f"Missing #{ctrl_id}")
            tag = m.group(0)
            self.assertIn('tabindex="0"', tag, f"#{ctrl_id} missing tabindex=0")
            self.assertIn('role="button"', tag, f"#{ctrl_id} missing role=button")

    def test_inline_scripts_pass_strict_es5_acorn(self):
        acorn_bin = _find_acorn()
        if not acorn_bin:
            self.skipTest("acorn is not installed")
        html = _read_index_html()
        scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
        self.assertTrue(scripts, "Expected inline <script> in deck/index.html")
        for idx, sc in enumerate(scripts):
            proc = subprocess.run(
                [acorn_bin, "--ecma5", "--silent"],
                input=sc,
                text=True,
                capture_output=True,
                timeout=30,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"acorn --ecma5 failed on script #{idx}: {proc.stderr}",
            )


@unittest.skipIf(sync_playwright is None, "playwright is not installed")
class TestHudKeyboardA11yPlaywright(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        handler = functools.partial(_QuietHandler, directory=DECK_DIR)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.base_url = f"http://127.0.0.1:{cls.port}/index.html"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

        cls.pw = sync_playwright().start()
        launch_kwargs = {
            "headless": True,
            "args": ["--no-sandbox", "--disable-dev-shm-usage"],
        }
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

    def _open_deck(self, width=1280, height=800):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda err: errors.append(str(err)))
        _install_api_stubs(page)

        page.route(
            "**/api/operator/list*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "active": {"name": "RECON01", "portrait": "", "video": "", "source": "local"},
                        "items": [
                            {"name": "RECON01", "portrait": "", "video": "", "source": "local"},
                            {"name": "RECON02", "portrait": "/assets/op2.png", "video": "", "source": "local"},
                        ],
                        "grok_ready": False,
                    }
                ),
            ),
        )
        page.route(
            "**/api/operator/select*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "ok": True,
                        "active": {"name": "RECON02", "portrait": "/assets/op2.png", "video": "", "source": "local"},
                    }
                ),
            ),
        )
        page.route(
            "**/api/alerts_export*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"alerts": []}),
            ),
        )
        page.route(
            "**/api/vault*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    [
                        {"name": "ring_001.dlf", "size": 4096, "sha": "abcdef0123456789", "present": True}
                    ]
                ),
            ),
        )
        page.route(
            "**/api/verify*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"ok": True}),
            ),
        )
        page.route(
            "**/api/act*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"ok": True, "msg": "done"}),
            ),
        )

        page.goto(self.base_url + "?boot=0", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector("#tabs .tab", timeout=10000)
        page.evaluate(
            """() => {
                var eb = document.getElementById('enterB');
                if (eb) eb.click();
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
                INS = {
                    contacts: {
                        'w:aa:bb:cc:dd:ee:01': {
                            label: 'TEST-AP-01',
                            close: -52,
                            last_ago: 15,
                            n: 12,
                            dwell_h: 1.5,
                            labeled: true
                        }
                    },
                    arrivals: [],
                    approaching: [],
                    receding: []
                };
            }"""
        )
        page.wait_for_timeout(120)
        return context, page, errors

    def test_all_hud_controls_and_tabs_have_tabindex_and_aria_roles(self):
        context, page, errors = self._open_deck()
        try:
            audit = page.evaluate(
                """() => {
                    var controls = [
                        '#findBtn', '#opBtn', '#sndBtn', '#eyeBtn', '#nightBtn', '#keysBtn', '#tmBtn',
                        '#tmpb', '#tmlv', '#tmClose',
                        '#opCycleBtn', '#opGenBtn', '#alrExport',
                        '#btnExport',
                        '#fbar .tb[data-l="wifi"]', '#fbar .tb[data-l="lte"]', '#fbar .tb[data-l="evt"]', '#fbar .tb[data-l="watch"]',
                        '#sceneRow .btn[data-s="patrol"]', '#sceneRow .btn[data-s="hunt"]', '#sceneRow .btn[data-s="sleep"]',
                        '#opPresets .op-chip',
                        '#actGrid .btn'
                    ];
                    var results = [];
                    for (var i = 0; i < controls.length; i++) {
                        var nodes = document.querySelectorAll(controls[i]);
                        for (var j = 0; j < nodes.length; j++) {
                            var el = nodes[j];
                            results.push({
                                sel: controls[i],
                                id: el.id || '',
                                tag: el.tagName,
                                tabIndex: el.tabIndex,
                                role: el.getAttribute('role') || (el.tagName === 'BUTTON' ? 'button' : '')
                            });
                        }
                    }
                    var tablist = document.getElementById('tabs');
                    var tabs = document.querySelectorAll('#tabs .tab');
                    var tabInfo = [];
                    for (var k = 0; k < tabs.length; k++) {
                        tabInfo.push({
                            v: tabs[k].getAttribute('data-v'),
                            tabIndex: tabs[k].tabIndex,
                            role: tabs[k].getAttribute('role'),
                            ariaSelected: tabs[k].getAttribute('aria-selected')
                        });
                    }
                    return {
                        controls: results,
                        tablistRole: tablist ? tablist.getAttribute('role') : null,
                        tabs: tabInfo
                    };
                }"""
            )
            self.assertEqual(audit["tablistRole"], "tablist")
            self.assertEqual(len(audit["tabs"]), 9)
            for tab in audit["tabs"]:
                self.assertEqual(tab["tabIndex"], 0, tab)
                self.assertEqual(tab["role"], "tab", tab)
                expected_sel = "true" if tab["v"] == "hud" else "false"
                self.assertEqual(tab["ariaSelected"], expected_sel, tab)

            self.assertGreaterEqual(len(audit["controls"]), 25)
            for item in audit["controls"]:
                self.assertEqual(item["tabIndex"], 0, f"Control not focusable: {item}")
                self.assertEqual(item["role"], "button", f"Control missing button role: {item}")
            self.assertEqual(errors, [])
        finally:
            context.close()

    def test_enter_and_space_activate_hud_controls_without_scrolling(self):
        context, page, errors = self._open_deck(960, 600)
        try:
            # Make document scrollable so Space would scroll if preventDefault() were missing
            page.evaluate(
                """() => {
                    document.body.style.minHeight = '2000px';
                    window.scrollTo(0, 0);
                }"""
            )

            # 1. Top bar toggles: #sndBtn, #eyeBtn, #nightBtn with Space & Enter
            for btn_id, var_name in (("sndBtn", "SND"), ("eyeBtn", "EYE"), ("nightBtn", "NIGHT")):
                before_val = page.evaluate(f"() => Boolean({var_name})")
                page.locator(f"#{btn_id}").focus()
                # Check visible focus ring
                outline = page.evaluate(
                    """(id) => {
                        var cs = getComputedStyle(document.getElementById(id));
                        return { w: cs.outlineWidth, s: cs.outlineStyle };
                    }""",
                    btn_id,
                )
                self.assertEqual(outline["w"], "2px", f"Missing focus ring on #{btn_id}: {outline}")
                self.assertNotEqual(outline["s"], "none")

                page.keyboard.press("Space")
                after_space = page.evaluate(
                    f"""() => ({{
                        val: Boolean({var_name}),
                        pressed: document.getElementById('{btn_id}').getAttribute('aria-pressed'),
                        scrollY: window.scrollY
                    }})"""
                )
                self.assertEqual(after_space["val"], not before_val, f"Space failed on #{btn_id}")
                self.assertEqual(after_space["pressed"], "true" if (not before_val) else "false")
                self.assertEqual(after_space["scrollY"], 0, f"Space scrolled page on #{btn_id}")

                page.keyboard.press("Enter")
                after_enter = page.evaluate(
                    f"""() => ({{
                        val: Boolean({var_name}),
                        pressed: document.getElementById('{btn_id}').getAttribute('aria-pressed')
                    }})"""
                )
                self.assertEqual(after_enter["val"], before_val, f"Enter failed on #{btn_id}")
                self.assertEqual(after_enter["pressed"], "true" if before_val else "false")

            # 2. #findBtn opens #pal via Space and Escape restores focus to #findBtn
            page.locator("#findBtn").focus()
            page.keyboard.press("Space")
            page.wait_for_selector("#pal", state="visible", timeout=5000)
            self.assertEqual(page.evaluate("() => window.scrollY"), 0)
            page.keyboard.press("Escape")
            page.wait_for_selector("#pal", state="hidden", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "findBtn")

            # 3. #opBtn opens #opDrawer via Enter, .op-chip activates via Space, .op-card has role=button
            page.locator("#opBtn").focus()
            page.keyboard.press("Enter")
            page.wait_for_selector("#opDrawer", state="visible", timeout=5000)
            page.locator("#opPresets .op-chip").first.focus()
            page.keyboard.press("Space")
            prompt_val = page.evaluate("() => document.getElementById('opPrompt').value")
            self.assertIn("netrunner", prompt_val.lower())
            self.assertEqual(page.evaluate("() => window.scrollY"), 0)

            card_info = page.evaluate(
                """() => {
                    var c = document.querySelector('#opRoster .op-card');
                    return c ? { tabIndex: c.tabIndex, role: c.getAttribute('role') } : null;
                }"""
            )
            self.assertEqual(card_info, {"tabIndex": 0, "role": "button"})
            page.keyboard.press("Escape")
            page.wait_for_selector("#opDrawer", state="hidden", timeout=5000)

            # 4. Navigation tabs: Space and Enter switch view & update aria-selected without scrolling
            for view_name, key in (("field", "Space"), ("act", "Enter"), ("pres", "Space"), ("fx", "Enter")):
                tab_loc = page.locator(f'#tabs .tab[data-v="{view_name}"]')
                tab_loc.focus()
                scroll_before = page.evaluate("() => window.scrollY")
                page.keyboard.press(key)
                tab_state = page.evaluate(
                    """(v) => ({
                        view: VIEW,
                        selected: document.querySelector('#tabs .tab[data-v="' + v + '"]').getAttribute('aria-selected'),
                        hudSelected: document.querySelector('#tabs .tab[data-v="hud"]').getAttribute('aria-selected'),
                        scrollY: window.scrollY
                    })""",
                    view_name,
                )
                self.assertEqual(tab_state["view"], view_name)
                self.assertEqual(tab_state["selected"], "true")
                self.assertEqual(tab_state["hudSelected"], "false")
                self.assertEqual(tab_state["scrollY"], scroll_before)

            # 5. Field filter bar #fbar .tb toggles with Space and updates aria-pressed
            page.locator('#tabs .tab[data-v="field"]').focus()
            page.keyboard.press("Enter")
            wifi_flt = page.locator('#fbar .tb[data-l="wifi"]')
            wifi_flt.focus()
            scroll_before = page.evaluate("() => window.scrollY")
            page.keyboard.press("Space")
            flt_state = page.evaluate(
                """() => ({
                    flWifi: FL.wifi,
                    pressed: document.querySelector('#fbar .tb[data-l="wifi"]').getAttribute('aria-pressed'),
                    scrollY: window.scrollY
                })"""
            )
            self.assertEqual(flt_state["flWifi"], 0)
            self.assertEqual(flt_state["pressed"], "false")
            self.assertEqual(flt_state["scrollY"], scroll_before)

            # 6. Deck controls #sceneRow .btn and dynamic #actGrid .btn
            page.locator('#tabs .tab[data-v="act"]').focus()
            page.keyboard.press("Enter")
            hunt_btn = page.locator('#sceneRow .btn[data-s="hunt"]')
            hunt_btn.focus()
            scroll_before = page.evaluate("() => window.scrollY")
            page.keyboard.press("Space")
            scene_state = page.evaluate(
                """() => ({
                    scene: SCENE,
                    pressed: document.querySelector('#sceneRow .btn[data-s="hunt"]').getAttribute('aria-pressed'),
                    scrollY: window.scrollY
                })"""
            )
            self.assertEqual(scene_state["scene"], "hunt")
            self.assertEqual(scene_state["pressed"], "true")
            self.assertEqual(scene_state["scrollY"], scroll_before)

            # 7. Dynamic #presNow .chip has tabindex=0 and role=button
            page.locator('#tabs .tab[data-v="pres"]').focus()
            page.keyboard.press("Enter")
            chip_info = page.evaluate(
                """() => {
                    var c = document.querySelector('#presNow .chip');
                    return c ? { tabIndex: c.tabIndex, role: c.getAttribute('role') } : null;
                }"""
            )
            self.assertEqual(chip_info, {"tabIndex": 0, "role": "button"})

            # 8. Dynamic #vaultRows .alr-act (VERIFY) has tabindex=0 and role=button
            page.locator('#tabs .tab[data-v="fx"]').focus()
            page.keyboard.press("Enter")
            page.wait_for_selector("#vaultRows .alr-act", timeout=5000)
            vault_btn = page.evaluate(
                """() => {
                    var v = document.querySelector('#vaultRows .alr-act');
                    return v ? { tabIndex: v.tabIndex, role: v.getAttribute('role') } : null;
                }"""
            )
            self.assertEqual(vault_btn, {"tabIndex": 0, "role": "button"})

            self.assertEqual(errors, [])
        finally:
            context.close()

    def test_delegated_keydown_ignores_inputs_textareas_and_selects(self):
        context, page, errors = self._open_deck()
        try:
            # Open #opDrawer and type spaces/newlines in textarea and input
            page.locator("#opBtn").click()
            page.wait_for_selector("#opDrawer", state="visible", timeout=5000)
            page.locator("#opPrompt").focus()
            page.keyboard.type("hello world")
            page.keyboard.press("Enter")
            page.keyboard.type("line two")
            page.locator("#opName").focus()
            page.keyboard.type("OP 01")
            vals = page.evaluate(
                """() => ({
                    prompt: document.getElementById('opPrompt').value,
                    name: document.getElementById('opName').value
                })"""
            )
            self.assertEqual(vals["prompt"], "hello world\nline two")
            self.assertEqual(vals["name"], "OP 01")
            page.keyboard.press("Escape")
            page.wait_for_selector("#opDrawer", state="hidden", timeout=5000)

            # Verify <select id="sigSel"> is not hijacked by delegated listener
            page.locator('#tabs .tab[data-v="graph"]').focus()
            page.keyboard.press("Enter")
            sel_ok = page.evaluate(
                """() => {
                    var sel = document.getElementById('sigSel');
                    var clicked = false;
                    sel.addEventListener('click', function() { clicked = true; });
                    var ev = new KeyboardEvent('keydown', { key: ' ', keyCode: 32, bubbles: true, cancelable: true });
                    sel.dispatchEvent(ev);
                    return { defaultPrevented: ev.defaultPrevented, clicked: clicked };
                }"""
            )
            self.assertFalse(sel_ok["defaultPrevented"])
            self.assertFalse(sel_ok["clicked"])
            self.assertEqual(errors, [])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
