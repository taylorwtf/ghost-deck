"""ES5 and Playwright regression tests for modal overlay dialog semantics, focus management, and keyboard handling."""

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

from tests.test_responsive_boot_and_field import (
    DECK_DIR,
    _QuietHandler,
    _install_api_stubs,
)

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_HTML = os.path.join(REPO_ROOT, "deck", "index.html")

OVERLAY_SPECS = (
    ("rep", "repX", "Shift report", "repT"),
    ("drawer", "dwX", "Contact details", "dwT"),
    ("pal", "palX", "Contact search", "palT"),
    ("opDrawer", "opDrwX", "Operator studio", "opDrwT"),
)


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


class TestDeckOverlayStaticAndEs5(unittest.TestCase):
    def test_overlay_markup_and_button_close_controls(self):
        html = _read_index_html()
        for ovl_id, close_id, label, title_id in OVERLAY_SPECS:
            ovl_match = re.search(
                rf'<div\s+id="{ovl_id}"[^>]*>',
                html,
            )
            self.assertIsNotNone(ovl_match, f"Missing overlay #{ovl_id}")
            tag = ovl_match.group(0)
            self.assertIn('role="dialog"', tag, f"#{ovl_id} must declare role=\"dialog\"")
            self.assertIn('aria-modal="true"', tag, f"#{ovl_id} must declare aria-modal=\"true\"")
            self.assertIn(f'aria-labelledby="{title_id}"', tag, f"#{ovl_id} must declare aria-labelledby=\"{title_id}\"")
            self.assertIn(f'aria-label="{label}"', tag, f"#{ovl_id} missing expected aria-label")
            self.assertNotIn('role="region"', tag, f"#{ovl_id} must not use role=\"region\"")

            title_match = re.search(
                rf'<div\s+class="ovh"><span\s+id="{title_id}">[^<]+</span>',
                html,
            )
            self.assertIsNotNone(
                title_match,
                f"#{ovl_id} .ovh title span must declare id=\"{title_id}\"",
            )

            btn_match = re.search(
                rf'<button\s+type="button"\s+class="x"\s+id="{close_id}">CLOSE</button>',
                html,
            )
            self.assertIsNotNone(
                btn_match,
                f"#{close_id} must be a <button type=\"button\" class=\"x\">CLOSE</button>",
            )

        # Native button controls for #repCopy, #dwNB, and #dwS
        for btn_id, label in (
            ("repCopy", "COPY"),
            ("dwNB", "SAVE NOTE"),
            ("dwS", "WATCH"),
        ):
            action_btn_match = re.search(
                rf'<button\s+type="button"\s+class="btn sm"\s+id="{btn_id}"[^>]*>{label}</button>',
                html,
            )
            self.assertIsNotNone(
                action_btn_match,
                f"#{btn_id} must be a <button type=\"button\" class=\"btn sm\">{label}</button>",
            )

        # .btn CSS includes font-family:inherit and line-height:inherit for Chrome 56 native button parity
        btn_css_match = re.search(r"^\.btn\{[^}]+\}", html, re.MULTILINE)
        self.assertIsNotNone(btn_css_match, "Missing .btn CSS rule")
        btn_css = btn_css_match.group(0)
        self.assertIn("font-family:inherit", btn_css)
        self.assertIn("line-height:inherit", btn_css)

        # #deckAuthOverlay dialog attributes, title id, and button type
        auth_match = re.search(
            r"window\.showDeckAuthPrompt=function\(reasonMsg\)\{[\s\S]*?document\.body\.appendChild\(ov\);",
            html,
        )
        self.assertIsNotNone(auth_match, "Missing showDeckAuthPrompt()")
        auth_src = auth_match.group(0)
        self.assertIn('ov.setAttribute("role","dialog")', auth_src)
        self.assertIn('ov.setAttribute("aria-modal","true")', auth_src)
        self.assertIn('ov.setAttribute("aria-labelledby","deckAuthTitle")', auth_src)
        self.assertIn('ov.setAttribute("tabindex","-1")', auth_src)
        self.assertIn('id="deckAuthTitle"', auth_src)
        self.assertRegex(
            auth_src,
            r'<button\s+(?:id="deckAuthBtn"\s+type="button"|type="button"\s+id="deckAuthBtn")',
        )

        # .x CSS resets native button chrome without :focus-visible
        css_match = re.search(r"^\.x\{[^}]+\}", html, re.MULTILINE)
        self.assertIsNotNone(css_match, "Missing .x CSS rule")
        x_css = css_match.group(0)
        self.assertIn("background:transparent", x_css)
        self.assertIn("border:0", x_css)
        self.assertIn("padding:0", x_css)
        self.assertNotIn(":focus-visible", html)

        # isOverlayOpen includes all four modal overlays and checks isAuthOverlayOpen
        iso_match = re.search(r"function isOverlayOpen\(\)\{[\s\S]*?\n \}", html)
        self.assertIsNotNone(iso_match, "Missing isOverlayOpen()")
        for ovl_id, _, _, _ in OVERLAY_SPECS:
            self.assertIn(f'"{ovl_id}"', iso_match.group(0))
        self.assertIn("isAuthOverlayOpen()", iso_match.group(0))

    def test_modal_helpers_and_index_scripts_are_strict_es5(self):
        html = _read_index_html()
        start = html.index("var MODAL_OVERLAY_IDS=")
        end = html.index("// ===== Stage3 pro layer =====", start)
        snippet = html[start:end]

        for pattern, label in (
            (r"\b(?:let|const)\b", "let/const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\binert\b", "inert attribute/property"),
            (r"Number\.isFinite", "Number.isFinite"),
        ):
            self.assertIsNone(
                re.search(pattern, snippet),
                f"Forbidden Chrome 56 syntax in modal helpers ({label})",
            )

        acorn_bin = _find_acorn()
        if acorn_bin:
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
class TestDeckOverlayA11yPlaywright(unittest.TestCase):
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

    def _open_deck(self):
        context = self.browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()
        _install_api_stubs(page)

        contact_payload = {
            "key": "w:aa:bb:cc:dd:ee:01",
            "facts": {
                "ssid": "TEST-AP-01",
                "bssid": "aa:bb:cc:dd:ee:01",
                "mhz": 2412,
                "chan": 1,
                "rssi": -54,
                "cipher": "WPA2",
            },
            "note": "known node",
            "watch": False,
            "active_days_7d": 3,
            "hist": [],
        }

        page.route(
            "**/api/contact*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=__import__("json").dumps(contact_payload),
            ),
        )
        page.route(
            "**/api/operator/list*",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body=__import__("json").dumps(
                    {
                        "active": {"name": "RECON01", "portrait": "", "video": "", "source": "local"},
                        "items": [{"name": "RECON01", "portrait": "", "video": "", "source": "local"}],
                        "grok_ready": False,
                    }
                ),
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
                M = {
                    state: {},
                    wifi: [{ bssid: 'aa:bb:cc:dd:ee:01', ssid: 'TEST-AP-01', mhz: 2412, chan: 1, rssi: -54, first: 1700000000, last: 1700000100 }],
                    watchdog: { alerts: [] }
                };
                INS = { contacts: {}, arrivals: [], approaching: [], receding: [] };
                KEYS_ENABLED = true;
            }"""
        )
        page.wait_for_timeout(120)
        return context, page

    def test_dialog_semantics_and_button_close_controls(self):
        context, page = self._open_deck()
        try:
            info = page.evaluate(
                """() => {
                    var specs = [
                        ['rep', 'repX', 'repT'],
                        ['drawer', 'dwX', 'dwT'],
                        ['pal', 'palX', 'palT'],
                        ['opDrawer', 'opDrwX', 'opDrwT']
                    ];
                    return specs.map(function(spec) {
                        var ovl = document.getElementById(spec[0]);
                        var btn = document.getElementById(spec[1]);
                        var lblId = ovl.getAttribute('aria-labelledby');
                        var titleEl = lblId ? document.getElementById(lblId) : null;
                        return {
                            id: spec[0],
                            expectedTitleId: spec[2],
                            role: ovl.getAttribute('role'),
                            ariaModal: ovl.getAttribute('aria-modal'),
                            ariaLabelledby: lblId,
                            titleInsideOverlay: !!(titleEl && ovl.contains(titleEl)),
                            titleText: titleEl ? titleEl.textContent.trim() : '',
                            closeTag: btn.tagName,
                            closeType: btn.getAttribute('type')
                        };
                    });
                }"""
            )
            for item in info:
                self.assertEqual(item["role"], "dialog", item)
                self.assertEqual(item["ariaModal"], "true", item)
                self.assertEqual(item["ariaLabelledby"], item["expectedTitleId"], item)
                self.assertTrue(item["titleInsideOverlay"], item)
                self.assertTrue(item["titleText"], item)
                self.assertEqual(item["closeTag"], "BUTTON", item)
                self.assertEqual(item["closeType"], "button", item)
        finally:
            context.close()

    def test_focus_entry_and_restoration_for_all_four_overlays(self):
        context, page = self._open_deck()
        try:
            # 1. #pal via '/' shortcut -> focus enters #palI -> Escape restores to #tmBtn
            page.evaluate("() => document.getElementById('tmBtn').focus()")
            page.keyboard.press("/")
            page.wait_for_selector("#pal", state="visible", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "palI")
            page.keyboard.press("Escape")
            page.wait_for_selector("#pal", state="hidden", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "tmBtn")

            # #pal via #findBtn click moves focus into #palI and #palX closes cleanly
            page.locator("#findBtn").click()
            page.wait_for_selector("#pal", state="visible", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "palI")
            page.locator("#palX").click()
            page.wait_for_selector("#pal", state="hidden", timeout=5000)

            # #pal via '/' while #keysBtn is focused -> #palX click restores to #keysBtn
            page.evaluate("() => document.getElementById('keysBtn').focus()")
            page.keyboard.press("/")
            page.wait_for_selector("#pal", state="visible", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "palI")
            page.locator("#palX").click()
            page.wait_for_selector("#pal", state="hidden", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "keysBtn")

            # 2. #rep via openReport() -> focus enters #repX -> #repX click & Escape restore to #keysBtn
            page.evaluate("() => { document.getElementById('keysBtn').focus(); openReport(); }")
            page.wait_for_selector("#rep", state="visible", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "repX")
            page.locator("#repX").click()
            page.wait_for_selector("#rep", state="hidden", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "keysBtn")

            page.evaluate("() => { document.getElementById('tmBtn').focus(); openReport(); }")
            page.wait_for_selector("#rep", state="visible", timeout=5000)
            page.keyboard.press("Escape")
            page.wait_for_selector("#rep", state="hidden", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "tmBtn")

            # 3. #opDrawer via openOpDrawer() -> focus enters #opDrwX -> #opDrwX & Escape restore
            page.evaluate("() => { document.getElementById('keysBtn').focus(); openOpDrawer(); }")
            page.wait_for_selector("#opDrawer", state="visible", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "opDrwX")
            page.locator("#opDrwX").click()
            page.wait_for_selector("#opDrawer", state="hidden", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "keysBtn")

            page.evaluate("() => { document.getElementById('tmBtn').focus(); openOpDrawer(); }")
            page.wait_for_selector("#opDrawer", state="visible", timeout=5000)
            page.keyboard.press("Escape")
            page.wait_for_selector("#opDrawer", state="hidden", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "tmBtn")

            # 4. #drawer via openDrawer() -> focus enters #drawer -> #dwX & Escape restore
            page.evaluate("() => { document.getElementById('tmBtn').focus(); openDrawer('w:aa:bb:cc:dd:ee:01'); }")
            page.wait_for_selector("#drawer", state="visible", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "drawer")
            page.locator("#dwX").click()
            page.wait_for_selector("#drawer", state="hidden", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "tmBtn")
        finally:
            context.close()

    def test_focus_restoration_safely_skips_removed_or_hidden_trigger(self):
        context, page = self._open_deck()
        try:
            # Removed trigger
            res_removed = page.evaluate(
                """() => {
                    var btn = document.createElement('button');
                    btn.id = 'tempTrigRemoved';
                    btn.type = 'button';
                    btn.textContent = 'TEMP';
                    document.body.appendChild(btn);
                    btn.focus();
                    openReport();
                    btn.parentNode.removeChild(btn);
                    closeReport();
                    return {
                        repDisplay: document.getElementById('rep').style.display,
                        activeId: document.activeElement ? document.activeElement.id : null
                    };
                }"""
            )
            self.assertEqual(res_removed["repDisplay"], "none")
            self.assertNotEqual(res_removed["activeId"], "tempTrigRemoved")

            # Hidden trigger
            res_hidden = page.evaluate(
                """() => {
                    var btn = document.createElement('button');
                    btn.id = 'tempTrigHidden';
                    btn.type = 'button';
                    btn.textContent = 'TEMP2';
                    document.body.appendChild(btn);
                    btn.focus();
                    openOpDrawer();
                    btn.style.display = 'none';
                    closeOpDrawer();
                    var activeId = document.activeElement ? document.activeElement.id : null;
                    btn.parentNode.removeChild(btn);
                    return {
                        opDisplay: document.getElementById('opDrawer').style.display,
                        activeId: activeId
                    };
                }"""
            )
            self.assertEqual(res_hidden["opDisplay"], "none")
            self.assertNotEqual(res_hidden["activeId"], "tempTrigHidden")
        finally:
            context.close()

    def test_pal_handoff_to_drawer_and_report_without_bouncing_focus(self):
        context, page = self._open_deck()
        try:
            # Handoff #pal -> #drawer
            page.evaluate(
                """() => {
                    window._trigFocusCount = 0;
                    var tb = document.getElementById('tmBtn');
                    tb.addEventListener('focus', function() { window._trigFocusCount++; });
                    tb.focus();
                    window._trigFocusCount = 0;
                }"""
            )
            page.keyboard.press("/")
            page.wait_for_selector("#pal", state="visible", timeout=5000)
            page.locator("#palL .pr[data-k]").first.click()
            page.wait_for_selector("#drawer", state="visible", timeout=5000)
            bounced = page.evaluate("() => window._trigFocusCount")
            self.assertEqual(bounced, 0, "Focus should hand off from #pal to #drawer without bouncing to trigger")
            page.keyboard.press("Escape")
            page.wait_for_selector("#drawer", state="hidden", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "tmBtn")
            self.assertEqual(page.evaluate("() => window._trigFocusCount"), 1)

            # Handoff #pal -> #rep
            page.evaluate(
                """() => {
                    window._repTrigFocusCount = 0;
                    var kb = document.getElementById('keysBtn');
                    kb.addEventListener('focus', function() { window._repTrigFocusCount++; });
                    kb.focus();
                    window._repTrigFocusCount = 0;
                }"""
            )
            page.keyboard.press("/")
            page.wait_for_selector("#pal", state="visible", timeout=5000)
            page.locator('#palL .pr[data-c="rep"]').click()
            page.wait_for_selector("#rep", state="visible", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "repX")
            self.assertEqual(
                page.evaluate("() => window._repTrigFocusCount"),
                0,
                "Focus should hand off from #pal to #rep without bouncing to trigger",
            )
            page.keyboard.press("Escape")
            page.wait_for_selector("#rep", state="hidden", timeout=5000)
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "keysBtn")
            self.assertEqual(page.evaluate("() => window._repTrigFocusCount"), 1)
        finally:
            context.close()

    def test_tab_and_shift_tab_trapping_and_single_focusable_fallback(self):
        context, page = self._open_deck()
        try:
            openers = (
                ("rep", "openReport()"),
                ("drawer", "openDrawer('w:aa:bb:cc:dd:ee:01')"),
                ("pal", "openPal()"),
                ("opDrawer", "openOpDrawer()"),
            )
            for ovl_id, opener_js in openers:
                with self.subTest(overlay=ovl_id):
                    page.evaluate(f"() => {{ {opener_js}; }}")
                    page.wait_for_selector(f"#{ovl_id}", state="visible", timeout=5000)

                    # Tab forward 8 times: focus must never escape the overlay
                    seen_fwd = []
                    for _ in range(8):
                        page.keyboard.press("Tab")
                        info = page.evaluate(
                            """(id) => {
                                var ovl = document.getElementById(id);
                                var ae = document.activeElement;
                                return {
                                    inside: !!(ovl && ae && (ae === ovl || ovl.contains(ae))),
                                    id: ae ? ae.id : ''
                                };
                            }""",
                            ovl_id,
                        )
                        self.assertTrue(info["inside"], f"Tab escaped #{ovl_id}: {info}")
                        seen_fwd.append(info["id"])

                    # Shift+Tab backward 8 times: focus must never escape the overlay
                    for _ in range(8):
                        page.keyboard.press("Shift+Tab")
                        info = page.evaluate(
                            """(id) => {
                                var ovl = document.getElementById(id);
                                var ae = document.activeElement;
                                return {
                                    inside: !!(ovl && ae && (ae === ovl || ovl.contains(ae))),
                                    id: ae ? ae.id : ''
                                };
                            }""",
                            ovl_id,
                        )
                        self.assertTrue(info["inside"], f"Shift+Tab escaped #{ovl_id}: {info}")

                    # Should wrap across multiple focusable elements
                    self.assertGreaterEqual(len(set(seen_fwd)), 2, f"Tab did not cycle in #{ovl_id}: {seen_fwd}")
                    if ovl_id == "rep":
                        self.assertIn("repCopy", seen_fwd, f"Tab did not reach #repCopy in #rep: {seen_fwd}")
                    elif ovl_id == "drawer":
                        self.assertIn("dwNB", seen_fwd, f"Tab did not reach #dwNB in #drawer: {seen_fwd}")
                        self.assertIn("dwS", seen_fwd, f"Tab did not reach #dwS in #drawer: {seen_fwd}")

                    page.keyboard.press("Escape")
                    page.wait_for_selector(f"#{ovl_id}", state="hidden", timeout=5000)

            # Fallback when overlay has no other focusable children
            page.evaluate(
                """() => {
                    openReport();
                    document.getElementById('repX').disabled = true;
                    document.getElementById('repCopy').disabled = true;
                    document.getElementById('repB').style.display = 'none';
                }"""
            )
            page.keyboard.press("Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "rep")
            page.keyboard.press("Shift+Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "rep")
            page.evaluate(
                """() => {
                    document.getElementById('repX').disabled = false;
                    document.getElementById('repCopy').disabled = false;
                    document.getElementById('repB').style.display = '';
                    closeReport();
                }"""
            )
        finally:
            context.close()

    def test_escape_dismissal_and_background_shortcut_suppression(self):
        context, page = self._open_deck()
        try:
            openers = (
                ("rep", "openReport()"),
                ("drawer", "openDrawer('w:aa:bb:cc:dd:ee:01')"),
                ("pal", "openPal()"),
                ("opDrawer", "openOpDrawer()"),
            )
            for ovl_id, opener_js in openers:
                with self.subTest(overlay=ovl_id):
                    page.evaluate(
                        """() => {
                            setView('hud');
                            if (NIGHT) document.getElementById('nightBtn').click();
                            if (EYE) document.getElementById('eyeBtn').click();
                            if (!SND) document.getElementById('sndBtn').click();
                            if (TM.on) tmLive();
                        }"""
                    )
                    page.evaluate(f"() => {{ {opener_js}; }}")
                    page.wait_for_selector(f"#{ovl_id}", state="visible", timeout=5000)

                    # Focus the close button (non-editable) to test background shortcut suppression
                    page.evaluate(
                        """(id) => {
                            var ovl = document.getElementById(id);
                            var btn = ovl.querySelector('button.x');
                            if (btn) btn.focus();
                        }""",
                        ovl_id,
                    )

                    for key in ("2", "3", "/", "n", "e", "s", "[", "]", "l"):
                        page.keyboard.press(key)

                    state = page.evaluate(
                        """(id) => ({
                            view: VIEW,
                            night: NIGHT,
                            eye: EYE,
                            snd: SND,
                            tmOn: !!(TM && TM.on),
                            palOpen: document.getElementById('pal').style.display === 'block',
                            ovlOpen: document.getElementById(id).style.display === 'block'
                        })""",
                        ovl_id,
                    )
                    self.assertEqual(state["view"], "hud", f"Shortcut changed view behind #{ovl_id}: {state}")
                    self.assertFalse(state["night"], f"'n' toggled NIGHT behind #{ovl_id}: {state}")
                    self.assertFalse(state["eye"], f"'e' toggled EYE behind #{ovl_id}: {state}")
                    self.assertTrue(state["snd"], f"'s' toggled SND behind #{ovl_id}: {state}")
                    self.assertFalse(state["tmOn"], f"TM shortcut fired behind #{ovl_id}: {state}")
                    if ovl_id != "pal":
                        self.assertFalse(state["palOpen"], f"'/' opened #pal behind #{ovl_id}: {state}")
                    self.assertTrue(state["ovlOpen"], f"#{ovl_id} unexpectedly closed")

                    # Escape dismisses the overlay
                    page.keyboard.press("Escape")
                    page.wait_for_selector(f"#{ovl_id}", state="hidden", timeout=5000)
        finally:
            context.close()

    def test_auth_overlay_dialog_semantics_focus_trap_escape_and_shortcuts_over_drawer(self):
        context, page = self._open_deck()
        try:
            page.evaluate(
                """() => {
                    setView('hud');
                    if (NIGHT) document.getElementById('nightBtn').click();
                    if (EYE) document.getElementById('eyeBtn').click();
                    if (!SND) document.getElementById('sndBtn').click();
                    if (TM.on) tmLive();
                    openDrawer('w:aa:bb:cc:dd:ee:01');
                }"""
            )
            page.wait_for_selector("#drawer", state="visible", timeout=5000)

            # Mount #deckAuthOverlay while #drawer holds MODAL_ACTIVE_ID
            page.evaluate("() => { window.showDeckAuthPrompt('Session expired'); }")
            page.wait_for_selector("#deckAuthOverlay", state="visible", timeout=5000)
            page.wait_for_timeout(80)

            sem = page.evaluate(
                """() => {
                    var ov = document.getElementById('deckAuthOverlay');
                    var title = document.getElementById('deckAuthTitle');
                    var btn = document.getElementById('deckAuthBtn');
                    return {
                        role: ov.getAttribute('role'),
                        ariaModal: ov.getAttribute('aria-modal'),
                        ariaLabelledby: ov.getAttribute('aria-labelledby'),
                        tabindex: ov.getAttribute('tabindex'),
                        titleText: title ? title.textContent : '',
                        btnTag: btn ? btn.tagName : '',
                        btnType: btn ? btn.getAttribute('type') : '',
                        activeId: document.activeElement ? document.activeElement.id : ''
                    };
                }"""
            )
            self.assertEqual(sem["role"], "dialog")
            self.assertEqual(sem["ariaModal"], "true")
            self.assertEqual(sem["ariaLabelledby"], "deckAuthTitle")
            self.assertEqual(sem["tabindex"], "-1")
            self.assertIn("AUTH REQUIRED", sem["titleText"])
            self.assertEqual(sem["btnTag"], "BUTTON")
            self.assertEqual(sem["btnType"], "button")
            self.assertEqual(sem["activeId"], "deckAuthInput")

            # Tab and Shift+Tab stay trapped inside #deckAuthOverlay and never leak to #drawer
            seen_fwd = []
            for _ in range(6):
                page.keyboard.press("Tab")
                info = page.evaluate(
                    """() => {
                        var ov = document.getElementById('deckAuthOverlay');
                        var ae = document.activeElement;
                        return {
                            inside: !!(ov && ae && (ae === ov || ov.contains(ae))),
                            id: ae ? ae.id : ''
                        };
                    }"""
                )
                self.assertTrue(info["inside"], f"Tab escaped #deckAuthOverlay: {info}")
                seen_fwd.append(info["id"])
            self.assertEqual(set(seen_fwd), {"deckAuthInput", "deckAuthBtn"})

            seen_bwd = []
            for _ in range(6):
                page.keyboard.press("Shift+Tab")
                info = page.evaluate(
                    """() => {
                        var ov = document.getElementById('deckAuthOverlay');
                        var ae = document.activeElement;
                        return {
                            inside: !!(ov && ae && (ae === ov || ov.contains(ae))),
                            id: ae ? ae.id : ''
                        };
                    }"""
                )
                self.assertTrue(info["inside"], f"Shift+Tab escaped #deckAuthOverlay: {info}")
                seen_bwd.append(info["id"])
            self.assertEqual(set(seen_bwd), {"deckAuthInput", "deckAuthBtn"})

            # When #deckAuthBtn is disabled (VERIFYING... state), focus stays on #deckAuthInput
            page.evaluate("() => { document.getElementById('deckAuthBtn').disabled = true; }")
            page.keyboard.press("Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "deckAuthInput")
            page.keyboard.press("Shift+Tab")
            self.assertEqual(page.evaluate("() => document.activeElement.id"), "deckAuthInput")
            page.evaluate("() => { document.getElementById('deckAuthBtn').disabled = false; }")

            # Escape does NOT dismiss #deckAuthOverlay or underlying #drawer
            page.keyboard.press("Escape")
            esc_state = page.evaluate(
                """() => ({
                    authOpen: !!document.getElementById('deckAuthOverlay'),
                    drawerDisplay: document.getElementById('drawer').style.display
                })"""
            )
            self.assertTrue(esc_state["authOpen"], "Escape must not remove #deckAuthOverlay")
            self.assertEqual(esc_state["drawerDisplay"], "block", "Escape behind #deckAuthOverlay must not close #drawer")

            # Background shortcuts are suppressed when focus is on non-editable #deckAuthBtn
            page.evaluate("() => { document.getElementById('deckAuthBtn').focus(); }")
            for key in ("2", "3", "/", "n", "e", "s", "[", "]", "l"):
                page.keyboard.press(key)

            sc_state = page.evaluate(
                """() => ({
                    view: VIEW,
                    night: NIGHT,
                    eye: EYE,
                    snd: SND,
                    tmOn: !!(TM && TM.on),
                    palOpen: document.getElementById('pal').style.display === 'block',
                    drawerDisplay: document.getElementById('drawer').style.display,
                    authOpen: !!document.getElementById('deckAuthOverlay')
                })"""
            )
            self.assertEqual(sc_state["view"], "hud", f"Shortcut changed view behind #deckAuthOverlay: {sc_state}")
            self.assertFalse(sc_state["night"], f"'n' toggled NIGHT behind #deckAuthOverlay: {sc_state}")
            self.assertFalse(sc_state["eye"], f"'e' toggled EYE behind #deckAuthOverlay: {sc_state}")
            self.assertTrue(sc_state["snd"], f"'s' toggled SND behind #deckAuthOverlay: {sc_state}")
            self.assertFalse(sc_state["tmOn"], f"TM shortcut fired behind #deckAuthOverlay: {sc_state}")
            self.assertFalse(sc_state["palOpen"], f"'/' opened #pal behind #deckAuthOverlay: {sc_state}")
            self.assertEqual(sc_state["drawerDisplay"], "block")
            self.assertTrue(sc_state["authOpen"])
        finally:
            context.close()


if __name__ == "__main__":
    unittest.main()
