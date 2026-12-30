"""Static Chrome 56 CSS guards and Playwright reflow/target-size tests for /map/ header."""

import json
import math
import os
import re
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server


class _MockHAHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/api/states":
            payload = [
                {
                    "entity_id": "light.living_room_lr1",
                    "state": "on",
                    "attributes": {
                        "friendly_name": "Living 1",
                        "brightness": 180,
                        "supported_color_modes": ["hs"],
                        "hs_color": [35, 45],
                    },
                },
                {
                    "entity_id": "light.kitchen_ki1",
                    "state": "off",
                    "attributes": {
                        "friendly_name": "Kitchen 1",
                        "supported_color_modes": ["brightness"],
                    },
                },
            ]
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_response(404)
        self.end_headers()


class TestMapHeaderReflowStaticGuards(unittest.TestCase):
    def _read_amap_style(self):
        with open(os.path.join(DECK_DIR, "amap_es56.js"), "r", encoding="utf-8") as f:
            js = f.read()
        m = re.search(r"const STYLE = `(.*?)`;", js, re.DOTALL)
        self.assertIsNotNone(m, "Expected STYLE template literal in deck/amap_es56.js")
        # Normalize JS template interpolations like ${P.dim} so rule bodies can be matched cleanly.
        css = re.sub(r"\$\{[^}]+\}", "VAR", m.group(1))
        return js, css

    def test_chrome56_no_display_contents_and_no_header_gap(self):
        js, css = self._read_amap_style()

        self.assertNotIn("display:contents", js)
        self.assertIn('<span id="sceneBtns"></span>', js)
        self.assertIn(".amap #sceneBtns{display:inline-flex;flex-wrap:wrap;", css)

        header_selectors = (
            r"\.amap header\{[^}]*\}",
            r"\.amap \.brand\{[^}]*\}",
            r"\.amap \.chips\{[^}]*\}",
            r"\.amap button\{[^}]*\}",
            r"\.amap button\.scene\{[^}]*\}",
            r"\.amap \.hermes\{[^}]*\}",
            r"\.amap #sceneBtns\{[^}]*\}",
        )
        for pat in header_selectors:
            match = re.search(pat, css, re.DOTALL)
            self.assertIsNotNone(match, f"Expected CSS rule matching {pat}")
            rule = match.group(0)
            self.assertIsNone(
                re.search(r"(?<![a-zA-Z-])gap\s*:", rule),
                f"Header rule must not rely on flex gap in Chrome 56: {rule}",
            )

        self.assertIn("flex-wrap:wrap", re.search(r"\.amap header\{[^}]*\}", css, re.DOTALL).group(0))
        self.assertIn("min-height:56px", re.search(r"\.amap header\{[^}]*\}", css, re.DOTALL).group(0))
        self.assertIn("height:auto", re.search(r"\.amap header\{[^}]*\}", css, re.DOTALL).group(0))

        chips_rule = re.search(r"\.amap \.chips\{[^}]*\}", css, re.DOTALL).group(0)
        self.assertIn("flex-wrap:wrap", chips_rule)
        self.assertIn("white-space:normal", chips_rule)
        self.assertIn("overflow:visible", chips_rule)
        self.assertIn("min-width:0", chips_rule)

        icon_rule = re.search(r"\.amap button\.icon\{[^}]*\}", css, re.DOTALL).group(0)
        self.assertIn("min-width:44px", icon_rule)
        self.assertIn("min-height:44px", icon_rule)
        self.assertIn("flex-shrink:0", icon_rule)

        btn_rule = re.search(r"\.amap button\{[^}]*\}", css, re.DOTALL).group(0)
        self.assertIn("flex-shrink:0", btn_rule)

        self.assertIn("@media (max-width:720px)", css)
        self.assertIn("overflow-y:auto", css)
        self.assertIn("min-height:260px", css)

    def test_map_shell_contains_chrome56_header_margin_shims(self):
        with open(os.path.join(DECK_DIR, "map_es56.html"), "r", encoding="utf-8") as f:
            html = f.read()

        for snippet in (
            ".amap header>*{margin:3px 10px 3px 0}",
            ".amap #sceneBtns>button{margin:3px 10px 3px 0}",
            ".amap .chips>span{margin:2px 18px 2px 0}",
            ".amap button>*+*{margin-left:7px}",
            ".amap .hermes>*+*{margin-left:8px}",
            "--ui-border-default:#627394",
            "--ui-border-hover:#8aa0c8",
            "--ui-border-active:#2dccd3",
        ):
            self.assertIn(snippet, html)

    def test_chrome56_responsive_edit_panel_static_guards(self):
        js, css = self._read_amap_style()

        # Media query blocks for <=1100px and <=720px
        m1100 = re.search(r"@media\s*\(max-width:1100px\)\{(.*?)\n\}", css, re.DOTALL)
        m720 = re.search(r"@media\s*\(max-width:720px\)\{(.*?)\n\}", css, re.DOTALL)
        self.assertIsNotNone(m1100, "Expected @media (max-width:1100px) block")
        self.assertIsNotNone(m720, "Expected @media (max-width:720px) block")

        block_1100 = m1100.group(1)
        block_720 = m720.group(1)

        # Live mode stays hidden up to 1100px; edit mode restores 17.5rem (280px @ 100%) docked sidebar capped at 42%
        self.assertRegex(block_1100, r"\.amap aside\{[^}]*display:none")
        edit_aside_1100 = re.search(r"\.amap\.edit aside\{[^}]*\}", block_1100)
        self.assertIsNotNone(edit_aside_1100, "Expected .amap.edit aside rule in @media (max-width:1100px)")
        self.assertIn("display:flex", edit_aside_1100.group(0))
        self.assertIn("width:17.5rem", edit_aside_1100.group(0))
        self.assertIn("flex:0 0 17.5rem", edit_aside_1100.group(0))
        self.assertIn("max-width:42%", edit_aside_1100.group(0))

        # Stacked layout at <=720px
        edit_main_720 = re.search(r"\.amap\.edit main\{[^}]*\}", block_720)
        edit_aside_720 = re.search(r"\.amap\.edit aside\{[^}]*\}", block_720)
        self.assertIsNotNone(edit_main_720, "Expected .amap.edit main rule in @media (max-width:720px)")
        self.assertIsNotNone(edit_aside_720, "Expected .amap.edit aside rule in @media (max-width:720px)")
        self.assertIn("flex-direction:column", edit_main_720.group(0))
        self.assertIn("display:flex", edit_aside_720.group(0))
        self.assertIn("width:100%", edit_aside_720.group(0))
        self.assertIn("max-width:100%", edit_aside_720.group(0))
        self.assertIn("max-height:80vh", edit_aside_720.group(0))
        self.assertIn("border-top:", edit_aside_720.group(0))

        # Chrome 56: no inset or flex gap in new/updated media-query or tray-tools rules
        tray_tools = re.search(r"\.amap \.tray-tools\{[^}]*\}", css)
        tray_tools_btn = re.search(r"\.amap \.tray-tools>button\{[^}]*\}", css)
        self.assertIsNotNone(tray_tools, "Expected .amap .tray-tools CSS rule")
        self.assertIsNotNone(tray_tools_btn, "Expected .amap .tray-tools>button CSS rule")
        self.assertIn("padding:6px 14px", tray_tools.group(0))
        self.assertIn("margin:3px 6px 3px 0", tray_tools_btn.group(0))

        for snippet in (block_1100, block_720, tray_tools.group(0), tray_tools_btn.group(0)):
            self.assertIsNone(re.search(r"\binset\s*:", snippet), f"Chrome 56 guard: found inset in {snippet}")
            self.assertIsNone(re.search(r"(?<![a-zA-Z-])gap\s*:", snippet), f"Chrome 56 guard: found gap in {snippet}")

        # buildTrayEdit() must not set row.style.gap and must give delete buttons the .icon class
        self.assertNotIn("row.style.gap", js)
        self.assertIn('row.className = "tray-tools"', js)
        self.assertIn('del.className = "icon"', js)
        self.assertIn('rm.className = "icon"', js)

        # Room rename inputs must meet 44px height and shrink cleanly
        item_input = re.search(r"\.amap \.item input\{[^}]*\}", css)
        self.assertIsNotNone(item_input, "Expected .amap .item input rule")
        self.assertIn("min-height:44px", item_input.group(0))
        self.assertIn("min-width:0", item_input.group(0))

        # #aside rem scaling, overflow clipping, #tray 120px base / 270px edit floor, and #hint bounded scroll + keyboard focusability
        aside_rule = re.search(r"\.amap aside\{[^}]*\}", css, re.DOTALL)
        tray_rule = re.search(r"\.amap #tray\{[^}]*\}", css, re.DOTALL)
        edit_tray_rule = re.search(r"\.amap\.edit #tray\{[^}]*\}", css, re.DOTALL)
        hint_rule = re.search(r"\.amap #hint\{[^}]*\}", css, re.DOTALL)
        item_nm_rule = re.search(r"\.amap \.item \.nm\{[^}]*\}", css, re.DOTALL)
        item_sub_rule = re.search(r"\.amap \.item \.sub\{[^}]*\}", css, re.DOTALL)
        self.assertIsNotNone(aside_rule, "Expected .amap aside rule")
        self.assertIsNotNone(tray_rule, "Expected .amap #tray rule")
        self.assertIsNotNone(edit_tray_rule, "Expected .amap.edit #tray rule")
        self.assertIsNotNone(hint_rule, "Expected .amap #hint rule")
        self.assertIsNotNone(item_nm_rule, "Expected .amap .item .nm rule")
        self.assertIsNotNone(item_sub_rule, "Expected .amap .item .sub rule")
        self.assertIsNone(
            re.search(r"\.amap\.edit \.item \.nm\{[^}]*\}", css, re.DOTALL),
            "Duplicate .amap.edit .item .nm rule should be removed now that .amap .item .nm wraps in both modes",
        )
        self.assertIn("width:20rem", aside_rule.group(0))
        self.assertIn("flex:0 0 20rem", aside_rule.group(0))
        self.assertIn("max-width:40%", aside_rule.group(0))
        self.assertIn("overflow:hidden", aside_rule.group(0))
        self.assertIn("min-width:0", item_nm_rule.group(0))
        self.assertIn("white-space:normal", item_nm_rule.group(0))
        self.assertIn("word-wrap:break-word", item_nm_rule.group(0))
        self.assertIn("overflow-wrap:break-word", item_nm_rule.group(0))
        self.assertIn("text-overflow:clip", item_nm_rule.group(0))
        self.assertIn("line-height:1.25", item_nm_rule.group(0))
        self.assertIn("flex:0 0 auto", item_sub_rule.group(0))
        self.assertIn("white-space:nowrap", item_sub_rule.group(0))
        self.assertIn("min-height:120px", tray_rule.group(0))
        self.assertIn("min-height:270px", edit_tray_rule.group(0))

        # Short-viewport media query relaxes edit #tray floor to 120px and caps edit #hint at 72px
        m480h = re.search(r"@media\s*\(max-height:480px\)\{(.*?)\n\}", css, re.DOTALL)
        self.assertIsNotNone(m480h, "Expected @media (max-height:480px) block")
        block_480h = m480h.group(1)
        edit_tray_480h = re.search(r"\.amap\.edit #tray\{[^}]*\}", block_480h)
        edit_hint_480h = re.search(r"\.amap\.edit #hint\{[^}]*\}", block_480h)
        self.assertIsNotNone(edit_tray_480h, "Expected .amap.edit #tray rule in @media (max-height:480px)")
        self.assertIsNotNone(edit_hint_480h, "Expected .amap.edit #hint rule in @media (max-height:480px)")
        self.assertIn("min-height:120px", edit_tray_480h.group(0))
        self.assertIn("max-height:72px", edit_hint_480h.group(0))

        self.assertIn("flex:0 1 auto", hint_rule.group(0))
        self.assertIn("min-height:0", hint_rule.group(0))
        self.assertIn("max-height:120px", hint_rule.group(0))
        self.assertIn("overflow-y:auto", hint_rule.group(0))
        self.assertIn("touch-action:pan-y", hint_rule.group(0))
        self.assertIn('<div id="hint" tabindex="0"></div>', js)
        self.assertIn(".amap #tray:focus,.amap #hint:focus{outline-offset:-2px}", css)

        with open(os.path.join(DECK_DIR, "map_es56.html"), "r", encoding="utf-8") as f:
            map_html = f.read()
        self.assertIn(".amap #hint:focus", map_html)
        self.assertIn("#tray:focus,.amap #hint:focus{outline-offset:-2px}", map_html)

        for snippet in (
            aside_rule.group(0),
            edit_aside_1100.group(0),
            edit_aside_720.group(0),
            block_480h,
            item_nm_rule.group(0),
            item_sub_rule.group(0),
            tray_rule.group(0),
            edit_tray_rule.group(0),
            hint_rule.group(0),
        ):
            self.assertIsNone(re.search(r"\binset\s*:", snippet), f"Chrome 56 guard: found inset in {snippet}")
            self.assertIsNone(re.search(r"(?<![a-zA-Z-])gap\s*:", snippet), f"Chrome 56 guard: found gap in {snippet}")
            self.assertIsNone(re.search(r"display\s*:\s*(?:inline-)?grid", snippet), f"Chrome 56 guard: found grid in {snippet}")
            self.assertIsNone(re.search(r"\b(?:min|max|clamp)\(", snippet), f"Chrome 56 guard: found min/max/clamp in {snippet}")
            self.assertNotIn(":focus-visible", snippet, f"Chrome 56 guard: found :focus-visible in {snippet}")

    def test_chrome56_sheet_slider_chips_and_mobile_bounds_static_guards(self):
        js, css = self._read_amap_style()

        m720 = re.search(r"@media\s*\(max-width:720px\)\{(.*?)\n\}", css, re.DOTALL)
        self.assertIsNotNone(m720, "Expected @media (max-width:720px) block")
        block_720 = m720.group(1)

        m_tablet_sheet = re.search(
            r"@media\s*\(max-width:1100px\)\s*,\s*\(max-height:700px\)\{(.*?)\n\}",
            css,
            re.DOTALL,
        )
        self.assertIsNotNone(
            m_tablet_sheet,
            "Expected @media (max-width:1100px), (max-height:700px) block",
        )
        block_tablet_sheet = m_tablet_sheet.group(1)

        patterns = {
            "bar": r"\.amap \.bar\{[^}]*\}",
            "bar_fill": r"\.amap \.bar \.fill\{[^}]*\}",
            "bar_bg": r"\.amap \.bar \.bg\{[^}]*\}",
            "bar_thumb": r"\.amap \.bar \.thumb\{[^}]*\}",
            "bar_cap": r"\.amap \.bar \.cap\{[^}]*\}",
            "bar_pct": r"\.amap \.bar \.pct\{[^}]*\}",
            "swatches": r"\.amap \.swatches\{[^}]*\}",
            "swatch": r"\.amap \.swatch\{[^}]*\}",
            "achips": r"\.amap \.achips\{[^}]*\}",
            "achip": r"\.amap \.achip\{[^}]*\}",
            "achip_stop": r"\.amap \.achip\.stop\{[^}]*\}",
            "sheet_base": r"\.amap #sheet\{[^}]*\}",
        }
        rules = {}
        for name, pat in patterns.items():
            match = re.search(pat, css, re.DOTALL)
            self.assertIsNotNone(match, f"Expected CSS rule for {name}: {pat}")
            rules[name] = match.group(0)

        sheet_tablet = re.search(r"\.amap #sheet\{[^}]*\}", block_tablet_sheet, re.DOTALL)
        self.assertIsNotNone(
            sheet_tablet,
            "Expected .amap #sheet rule in @media (max-width:1100px), (max-height:700px)",
        )
        rules["sheet_tablet"] = sheet_tablet.group(0)
        self.assertIsNone(
            re.search(r"\.amap #sheet\{[^}]*\}", block_720, re.DOTALL),
            "Duplicate .amap #sheet rule should be removed from @media (max-width:720px)",
        )

        # Chrome 56: no gap, grid, inset, min(), max(), or clamp() in sheet/bar/chip rules
        for name, rule in rules.items():
            self.assertIsNone(re.search(r"(?<![a-zA-Z-])gap\s*:", rule), f"Found gap in {name}: {rule}")
            self.assertIsNone(re.search(r"display\s*:\s*(?:inline-)?grid\b", rule), f"Found grid in {name}: {rule}")
            self.assertIsNone(re.search(r"\binset\s*:", rule), f"Found inset in {name}: {rule}")
            self.assertIsNone(re.search(r"\b(?:min|max|clamp)\s*\(", rule), f"Found min/max/clamp in {name}: {rule}")

        # Slider stacking, flex wrapping, and opaque label pills
        for prop in (
            "position:relative",
            "display:flex",
            "flex-wrap:wrap",
            "align-items:center",
            "justify-content:space-between",
            "box-sizing:border-box",
            "padding:8px 14px",
            "min-height:62px",
            "height:auto",
            "overflow:hidden",
            "touch-action:none",
        ):
            self.assertIn(prop, rules["bar"], f"Missing {prop} in .amap .bar: {rules['bar']}")
        self.assertIn("z-index:0", rules["bar_fill"])
        self.assertIn("z-index:0", rules["bar_bg"])
        self.assertIn("z-index:1", rules["bar_thumb"])
        for pill in (rules["bar_cap"], rules["bar_pct"]):
            self.assertIn("position:relative", pill)
            self.assertNotIn("position:absolute", pill)
            self.assertIn("z-index:2", pill)
            self.assertIn("pointer-events:none", pill)
            self.assertIn("background:#05070B", pill)
            self.assertIn("border-radius:3px", pill)
            self.assertIn("padding:2px 6px", pill)
        for prop in (
            "flex:0 1 auto",
            "min-width:0",
            "max-width:100%",
            "margin:2px 8px 2px 0",
            "white-space:normal",
            "word-wrap:break-word",
            "overflow-wrap:break-word",
        ):
            self.assertIn(prop, rules["bar_cap"], f"Missing {prop} in .amap .bar .cap: {rules['bar_cap']}")
        for prop in ("flex:0 0 auto", "margin:2px 0 2px auto", "white-space:nowrap"):
            self.assertIn(prop, rules["bar_pct"], f"Missing {prop} in .amap .bar .pct: {rules['bar_pct']}")

        # Swatch and animation chip wrapping rules
        for prop in ("flex:1 0 auto", "width:auto", "min-width:3.5rem", "max-width:100%", "padding:5px 8px 6px"):
            self.assertIn(prop, rules["swatch"])
        for prop in ("flex:1 0 auto", "width:auto", "min-width:4.5rem", "min-height:44px", "max-width:100%", "padding:6px 10px"):
            self.assertIn(prop, rules["achip"])
        self.assertIn("flex:0 0 auto", rules["achip_stop"])
        self.assertIn("min-width:4rem", rules["achip_stop"])

        # Tablet & short-height #sheet viewport anchoring while keeping desktop absolute
        self.assertIn("position:absolute", rules["sheet_base"])
        for prop in ("position:fixed", "left:0", "right:0", "bottom:0", "max-height:calc(100vh - 16px)", "z-index:15", "touch-action:pan-y"):
            self.assertIn(prop, rules["sheet_tablet"])

        # openLightSheet slider bars use rem min-heights >= 44px at 16px root and rem .pct font-size
        self.assertIn('id="barK" style="min-height:2.875rem', js)
        self.assertIn('id="barH" style="min-height:3.375rem', js)
        self.assertIn('id="barS" style="min-height:2.875rem', js)
        self.assertIsNone(
            re.search(r'id="bar[KHS]"[^>]*style="[^"]*(?<![a-zA-Z-])height\s*:\s*\d+px', js),
            "Slider bars in openLightSheet must use min-height instead of fixed px height",
        )

    def test_chrome56_toast_bounding_and_mobile_viewport_pin_static_guards(self):
        _, css = self._read_amap_style()

        base_toast = re.search(r"\.amap #toast\{[^}]*\}", css, re.DOTALL)
        show_toast = re.search(r"\.amap #toast\.show\{[^}]*\}", css, re.DOTALL)
        bad_toast = re.search(r"\.amap #toast\.bad\{[^}]*\}", css, re.DOTALL)
        m720 = re.search(r"@media\s*\(max-width:720px\)\{(.*?)\n\}", css, re.DOTALL)

        self.assertIsNotNone(base_toast, "Expected base .amap #toast CSS rule")
        self.assertIsNotNone(show_toast, "Expected .amap #toast.show CSS rule")
        self.assertIsNotNone(bad_toast, "Expected .amap #toast.bad CSS rule")
        self.assertIsNotNone(m720, "Expected @media (max-width:720px) block")

        base_rule = base_toast.group(0)
        for prop in (
            "position:absolute",
            "top:16px",
            "left:50%",
            "margin-right:-50%",
            "max-width:calc(100% - 24px)",
            "max-height:calc(100% - 32px)",
            "overflow-y:auto",
            "box-sizing:border-box",
            "word-wrap:break-word",
            "overflow-wrap:break-word",
            "text-align:center",
        ):
            self.assertIn(prop, base_rule, f"Missing {prop} in base .amap #toast rule: {base_rule}")

        self.assertIn("transform:translateX(-50%) translateY(0)", show_toast.group(0))
        self.assertIn("border-color:", bad_toast.group(0))

        mobile_toast = re.search(r"\.amap #toast\{[^}]*\}", m720.group(1), re.DOTALL)
        self.assertIsNotNone(mobile_toast, "Expected .amap #toast override inside @media (max-width:720px)")
        mobile_rule = mobile_toast.group(0)
        for prop in (
            "position:fixed",
            "top:auto",
            "bottom:16px",
            "max-width:calc(100% - 24px)",
            "max-height:calc(100vh - 32px)",
            "transform:translateX(-50%) translateY(6px)",
        ):
            self.assertIn(prop, mobile_rule, f"Missing {prop} in mobile .amap #toast rule: {mobile_rule}")

        for snippet in (base_rule, show_toast.group(0), mobile_rule):
            self.assertIsNone(re.search(r"\b(?:min|max|clamp)\s*\(", snippet), f"Chrome 56 guard: found modern math fn in {snippet}")
            self.assertIsNone(re.search(r"\binset\s*:", snippet), f"Chrome 56 guard: found inset in {snippet}")
            self.assertIsNone(re.search(r"(?<![a-zA-Z-])gap\s*:", snippet), f"Chrome 56 guard: found gap in {snippet}")

    def test_chrome56_auth_overlay_reflow_and_scaling_static_guards(self):
        with open(os.path.join(DECK_DIR, "map_es56.html"), "r", encoding="utf-8") as f:
            html = f.read()

        fn_match = re.search(
            r"function showDeckAuthPrompt\(\)\s*\{(.*?)document\.body\.appendChild\(ov\);",
            html,
            re.DOTALL,
        )
        self.assertIsNotNone(fn_match, "Expected showDeckAuthPrompt() in deck/map_es56.html")
        fn_body = fn_match.group(1)

        ov_match = re.search(r'ov\.style\.cssText\s*=\s*"([^"]+)"', fn_body)
        card_match = re.search(r'<div class="deck-auth-card" style="([^"]+)"', fn_body)
        btn_match = re.search(r'<button id="deckAuthBtn"[^>]*style="([^"]+)"', fn_body)

        self.assertIsNotNone(ov_match, "Expected ov.style.cssText in showDeckAuthPrompt()")
        self.assertIsNotNone(card_match, "Expected .deck-auth-card inline style in showDeckAuthPrompt()")
        self.assertIsNotNone(btn_match, "Expected #deckAuthBtn inline style in showDeckAuthPrompt()")

        ov_style = ov_match.group(1)
        card_style = card_match.group(1)
        btn_style = btn_match.group(1)

        # #deckAuthOverlay: safe vertical scrolling without top clipping
        self.assertNotIn("align-items:center", ov_style)
        for prop in (
            "align-items:flex-start",
            "overflow-y:auto",
            "box-sizing:border-box",
            "padding:16px",
            "touch-action:pan-y",
        ):
            self.assertIn(prop, ov_style, f"Missing {prop} in #deckAuthOverlay style: {ov_style}")

        # .deck-auth-card: bounded width and word wrapping for unbroken token paths/errors
        self.assertNotIn("max-width:92vw", card_style)
        for prop in (
            "max-width:100%",
            "flex-shrink:0",
            "margin:auto 0",
            "min-width:0",
            "word-wrap:break-word",
            "overflow-wrap:break-word",
        ):
            self.assertIn(prop, card_style, f"Missing {prop} in .deck-auth-card style: {card_style}")

        # #deckAuthBtn: rem font-size matching #deckAuthInput and wrapping on narrow viewports
        for prop in (
            "font-size:0.8125rem",
            "white-space:normal",
            "word-wrap:break-word",
            "overflow-wrap:break-word",
        ):
            self.assertIn(prop, btn_style, f"Missing {prop} in #deckAuthBtn style: {btn_style}")

        # Chrome 56 compatibility guard across all showDeckAuthPrompt inline styles
        for snippet in (ov_style, card_style, btn_style):
            self.assertNotIn("overflow-wrap:anywhere", snippet, f"Chrome 56 guard: found anywhere in {snippet}")
            self.assertIsNone(re.search(r"(?<![a-zA-Z-])gap\s*:", snippet), f"Chrome 56 guard: found gap in {snippet}")
            self.assertIsNone(re.search(r"display\s*:\s*(?:inline-)?grid\b", snippet), f"Chrome 56 guard: found grid in {snippet}")
            self.assertIsNone(re.search(r"\binset\s*:", snippet), f"Chrome 56 guard: found inset in {snippet}")
            self.assertIsNone(re.search(r"\b(?:min|max|clamp)\s*\(", snippet), f"Chrome 56 guard: found modern math fn in {snippet}")
            self.assertNotIn(":focus-visible", snippet, f"Chrome 56 guard: found :focus-visible in {snippet}")


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed in this python environment")
class TestMapHeaderReflowBrowser(unittest.TestCase):
    VIEWPORTS = (
        (320, 568),
        (320, 800),
        (640, 480),
        (1280, 800),
    )

    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_map_reflow_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as f:
            f.write("TEST_HA_TOKEN\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-header-reflow"
        deck_server.AUTH_TOKEN = cls.deck_token

        cls.mock_ha = ThreadingHTTPServer(("127.0.0.1", 0), _MockHAHandler)
        cls.mock_ha_thread = threading.Thread(target=cls.mock_ha.serve_forever, daemon=True)
        cls.mock_ha_thread.start()

        deck_server.HA_TOKEN_FILE = cls.token_file
        deck_server.HA_URL = f"http://127.0.0.1:{cls.mock_ha.server_port}"

        cls.deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        cls.deck_thread = threading.Thread(target=cls.deck_srv.serve_forever, daemon=True)
        cls.deck_thread.start()

        cls.base_url = f"http://127.0.0.1:{cls.deck_srv.server_port}"

        cls.pw = sync_playwright().start()
        chrome_path = "/usr/bin/google-chrome"
        launch_kwargs = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
        if os.path.exists(chrome_path):
            launch_kwargs["executable_path"] = chrome_path
        cls.browser = cls.pw.chromium.launch(**launch_kwargs)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.deck_srv.shutdown()
        cls.deck_srv.server_close()
        cls.mock_ha.shutdown()
        cls.mock_ha.server_close()
        deck_server.HA_TOKEN_FILE = cls.orig_token_file
        deck_server.HA_URL = cls.orig_ha_url
        deck_server.AUTH_TOKEN = cls.orig_auth_token
        if cls.orig_kiosk_token is not None:
            os.environ["DECK_KIOSK_TOKEN"] = cls.orig_kiosk_token
        shutil.rmtree(cls.tmpdir, ignore_errors=True)

    def _open_map(self, width, height):
        context = self.browser.new_context(viewport={"width": width, "height": height})
        page = context.new_page()
        console_errors = []
        page_errors = []
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.goto(
            f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset",
            wait_until="domcontentloaded",
        )
        page.wait_for_function("() => Boolean(window.amap && window.amap.core)")
        page.wait_for_selector(".amap header #bHome")
        # Reveal #bGear (shown when bridge.canSettings is true) so both icon buttons are verified
        page.evaluate("() => { const g = document.getElementById('bGear'); if (g) g.classList.remove('hide'); }")
        return context, page, console_errors, page_errors

    def _measure_header(self, page):
        return page.evaluate(
            """() => {
                const vw = window.innerWidth;
                const vh = window.innerHeight;
                const amap = document.querySelector('.amap');
                const hdr = document.querySelector('.amap header');
                const chips = document.getElementById('chips');
                const stage = document.getElementById('stage');
                const aside = document.getElementById('aside');
                const spacer = document.querySelector('.amap .spacer');
                const clk = document.querySelector('.amap .chips .clk');
                const buttons = Array.from(hdr.querySelectorAll('button'));
                const visibleControls = [];
                for (const b of buttons) {
                    const cs = getComputedStyle(b);
                    if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                    const r = b.getBoundingClientRect();
                    visibleControls.push({
                        id: b.id || '',
                        cls: b.className || '',
                        text: (b.textContent || '').trim(),
                        left: r.left,
                        right: r.right,
                        top: r.top,
                        bottom: r.bottom,
                        width: r.width,
                        height: r.height,
                        cx: r.left + r.width / 2,
                        cy: r.top + r.height / 2,
                    });
                }
                const chipsRect = chips.getBoundingClientRect();
                const hdrRect = hdr.getBoundingClientRect();
                const stageRect = stage.getBoundingClientRect();
                return {
                    vw,
                    vh,
                    docScrollW: document.documentElement.scrollWidth,
                    amapScrollW: amap.scrollWidth,
                    amapOverflowY: getComputedStyle(amap).overflowY,
                    hdrScrollW: hdr.scrollWidth,
                    hdrClientW: hdr.clientWidth,
                    hdrHeight: hdrRect.height,
                    chipsWidth: chipsRect.width,
                    chipsHeight: chipsRect.height,
                    chipsRight: chipsRect.right,
                    chipsScrollW: chips.scrollWidth,
                    clkFontSize: clk ? parseFloat(getComputedStyle(clk).fontSize) : null,
                    spacerDisplay: spacer ? getComputedStyle(spacer).display : null,
                    asideDisplay: aside ? getComputedStyle(aside).display : null,
                    stageHeight: stageRect.height,
                    visibleControls,
                };
            }"""
        )

    def test_header_reflow_and_icon_targets_across_viewports(self):
        tol = 0.5
        for width, height in self.VIEWPORTS:
            with self.subTest(viewport=f"{width}x{height}"):
                context, page, console_errors, page_errors = self._open_map(width, height)
                try:
                    m = self._measure_header(page)

                    self.assertLessEqual(
                        m["docScrollW"],
                        width + tol,
                        f"Document overflowed horizontally at {width}x{height}: {m}",
                    )
                    self.assertLessEqual(
                        m["hdrScrollW"],
                        width + tol,
                        f"Header overflowed horizontally at {width}x{height}: {m}",
                    )
                    self.assertGreater(m["chipsWidth"], 0, f"#chips collapsed at {width}x{height}: {m}")
                    self.assertGreater(m["chipsHeight"], 0, f"#chips has zero height at {width}x{height}: {m}")
                    self.assertLessEqual(
                        m["chipsRight"],
                        width + tol,
                        f"#chips clipped right edge at {width}x{height}: {m}",
                    )

                    controls_by_id = {}
                    for ctrl in m["visibleControls"]:
                        self.assertGreaterEqual(
                            ctrl["left"],
                            -tol,
                            f"Control clipped left at {width}x{height}: {ctrl}",
                        )
                        self.assertLessEqual(
                            ctrl["right"],
                            width + tol,
                            f"Control clipped right at {width}x{height}: {ctrl}",
                        )
                        self.assertGreaterEqual(
                            ctrl["height"],
                            44.0 - tol,
                            f"Control shorter than 44px at {width}x{height}: {ctrl}",
                        )
                        if ctrl["id"]:
                            controls_by_id[ctrl["id"]] = ctrl

                    for icon_id in ("bGear", "bHome"):
                        self.assertIn(icon_id, controls_by_id, f"Missing {icon_id} at {width}x{height}")
                        icon = controls_by_id[icon_id]
                        self.assertGreaterEqual(
                            icon["width"],
                            44.0 - tol,
                            f"#{icon_id} width < 44px at {width}x{height}: {icon}",
                        )
                        self.assertGreaterEqual(
                            icon["height"],
                            44.0 - tol,
                            f"#{icon_id} height < 44px at {width}x{height}: {icon}",
                        )

                    gear = controls_by_id["bGear"]
                    home = controls_by_id["bHome"]
                    center_dist = math.hypot(home["cx"] - gear["cx"], home["cy"] - gear["cy"])
                    self.assertGreaterEqual(
                        center_dist,
                        44.0 - tol,
                        f"#bGear and #bHome too close ({center_dist:.1f}px) at {width}x{height}",
                    )

                    self.assertGreaterEqual(
                        m["stageHeight"],
                        260.0 - tol,
                        f"#stage crushed below 260px at {width}x{height}: {m}",
                    )

                    if width == 1280:
                        self.assertAlmostEqual(m["hdrHeight"], 56.0, delta=2.0)
                        self.assertEqual(m["asideDisplay"], "flex")
                        self.assertNotEqual(m["spacerDisplay"], "none")
                    else:
                        self.assertEqual(m["spacerDisplay"], "none")
                        self.assertEqual(m["amapOverflowY"], "auto")
                        self.assertAlmostEqual(m["clkFontSize"], 20.0, delta=0.5)

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()

    def test_long_warning_chip_edit_mode_and_extra_scenes_at_320px(self):
        tol = 0.5
        context, page, console_errors, page_errors = self._open_map(320, 568)
        try:
            # 1. Inject long status error chip and verify it wraps inside 320px without horizontal overflow
            page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.connWarn = true;
                    core.connLabel = 'AUTH FAILED (STATES?SCOPE=MAP HTTP 503)';
                    core.paintChips();
                }"""
            )
            m_warn = self._measure_header(page)
            self.assertLessEqual(m_warn["hdrScrollW"], 320 + tol)
            self.assertLessEqual(m_warn["docScrollW"], 320 + tol)
            self.assertLessEqual(m_warn["chipsRight"], 320 + tol)
            self.assertGreater(m_warn["chipsWidth"], 200)

            # 2. Enter edit mode with #bUndo and #bDone visible + extra scene buttons
            page.evaluate(
                """() => {
                    const core = window.amap.core;
                    core.L.scenes = core.L.scenes.concat([
                        { name: 'Focus', rooms: { living_room: 80 } },
                        { name: 'Dinner', rooms: { dining_room: 70 } },
                    ]);
                    core.paintScenes();
                    core.setEdit(true);
                    document.getElementById('bUndo').classList.remove('hide');
                }"""
            )
            m_edit = self._measure_header(page)
            self.assertLessEqual(m_edit["hdrScrollW"], 320 + tol)
            self.assertLessEqual(m_edit["docScrollW"], 320 + tol)
            self.assertGreaterEqual(m_edit["stageHeight"], 260.0 - tol)

            by_id = {c["id"]: c for c in m_edit["visibleControls"] if c["id"]}
            self.assertNotIn("bEdit", by_id)
            self.assertIn("bDone", by_id)
            self.assertIn("bUndo", by_id)
            for icon_id in ("bUndo", "bGear", "bHome"):
                self.assertGreaterEqual(by_id[icon_id]["width"], 44.0 - tol)
                self.assertGreaterEqual(by_id[icon_id]["height"], 44.0 - tol)
            for ctrl in m_edit["visibleControls"]:
                self.assertGreaterEqual(ctrl["left"], -tol)
                self.assertLessEqual(ctrl["right"], 320 + tol)

            self.assertEqual(console_errors, [])
            self.assertEqual(page_errors, [])
        finally:
            context.close()

    def test_responsive_edit_panel_below_1100px(self):
        tol = 0.5
        viewports = (
            (960, 600),
            (600, 960),
            (390, 844),
            (320, 568),
        )
        for width, height in viewports:
            with self.subTest(viewport=f"{width}x{height}"):
                context, page, console_errors, page_errors = self._open_map(width, height)
                try:
                    # 1. Live mode keeps #aside hidden up to 1100px
                    live_aside = page.evaluate(
                        "() => getComputedStyle(document.getElementById('aside')).display"
                    )
                    self.assertEqual(live_aside, "none", f"#aside should stay hidden in live mode at {width}x{height}")

                    # 2. Enter edit mode via #bEdit
                    page.click("#bEdit")
                    page.wait_for_selector(".amap.edit #addRoom", state="visible")

                    m = page.evaluate(
                        """() => {
                            const amap = document.querySelector('.amap');
                            const main = document.querySelector('.amap main');
                            const stage = document.getElementById('stage');
                            const aside = document.getElementById('aside');
                            const tray = document.getElementById('tray');
                            const addRoom = document.getElementById('addRoom');
                            const stageRect = stage.getBoundingClientRect();
                            const asideRect = aside.getBoundingClientRect();
                            const addRect = addRoom.getBoundingClientRect();
                            const controls = [];
                            for (const el of aside.querySelectorAll('#tray button, #tray input')) {
                                const cs = getComputedStyle(el);
                                if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                                const r = el.getBoundingClientRect();
                                controls.push({
                                    tag: el.tagName,
                                    id: el.id || '',
                                    cls: el.className || '',
                                    width: r.width,
                                    height: r.height,
                                    left: r.left,
                                    right: r.right,
                                });
                            }
                            return {
                                docScrollW: document.documentElement.scrollWidth,
                                amapScrollW: amap.scrollWidth,
                                mainFlexDir: getComputedStyle(main).flexDirection,
                                asideDisplay: getComputedStyle(aside).display,
                                asideBorderTop: getComputedStyle(aside).borderTopWidth,
                                asideScrollW: aside.scrollWidth,
                                asideClientW: aside.clientWidth,
                                asideRect: {
                                    left: asideRect.left,
                                    right: asideRect.right,
                                    top: asideRect.top,
                                    bottom: asideRect.bottom,
                                    width: asideRect.width,
                                    height: asideRect.height,
                                },
                                stageRect: {
                                    left: stageRect.left,
                                    right: stageRect.right,
                                    top: stageRect.top,
                                    bottom: stageRect.bottom,
                                    width: stageRect.width,
                                    height: stageRect.height,
                                },
                                trayOverflowY: getComputedStyle(tray).overflowY,
                                trayScrollH: tray.scrollHeight,
                                trayClientH: tray.clientHeight,
                                addRoomRect: {
                                    width: addRect.width,
                                    height: addRect.height,
                                },
                                controls,
                            };
                        }"""
                    )

                    self.assertEqual(m["asideDisplay"], "flex")
                    self.assertGreater(m["addRoomRect"]["width"], 0)
                    self.assertGreaterEqual(m["addRoomRect"]["height"], 44.0 - tol)
                    self.assertGreaterEqual(
                        m["stageRect"]["height"],
                        260.0 - tol,
                        f"#stage crushed below 260px in edit mode at {width}x{height}: {m}",
                    )
                    self.assertLessEqual(
                        m["docScrollW"],
                        width + tol,
                        f"Document overflowed horizontally in edit mode at {width}x{height}: {m}",
                    )
                    self.assertLessEqual(
                        m["amapScrollW"],
                        width + tol,
                        f".amap overflowed horizontally in edit mode at {width}x{height}: {m}",
                    )
                    self.assertLessEqual(
                        m["asideScrollW"],
                        m["asideClientW"] + tol,
                        f"#aside overflowed horizontally in edit mode at {width}x{height}: {m}",
                    )

                    if width > 720:
                        # Landscape tablet (721..1100px): 280px docked right sidebar
                        self.assertAlmostEqual(m["asideRect"]["width"], 280.0, delta=2.0)
                        self.assertGreaterEqual(m["asideRect"]["left"], m["stageRect"]["right"] - tol)
                    else:
                        # <=720px: stacked below #stage, full width, top border, scrollable #tray
                        self.assertEqual(m["mainFlexDir"], "column")
                        self.assertAlmostEqual(m["asideRect"]["width"], float(width), delta=2.0)
                        self.assertGreaterEqual(m["asideRect"]["top"], m["stageRect"]["bottom"] - tol)
                        self.assertNotEqual(m["asideBorderTop"], "0px")
                        self.assertEqual(m["trayOverflowY"], "auto")
                        self.assertGreater(m["trayScrollH"], m["trayClientH"])

                    # Every edit control in #tray meets 44px touch target minimum without clipping
                    self.assertGreater(len(m["controls"]), 10)
                    for ctrl in m["controls"]:
                        self.assertGreaterEqual(
                            ctrl["height"],
                            44.0 - tol,
                            f"Edit control shorter than 44px at {width}x{height}: {ctrl}",
                        )
                        if ctrl["tag"] == "BUTTON":
                            self.assertGreaterEqual(
                                ctrl["width"],
                                44.0 - tol,
                                f"Edit button narrower than 44px at {width}x{height}: {ctrl}",
                            )
                        self.assertLessEqual(
                            ctrl["right"],
                            width + tol,
                            f"Edit control clipped right at {width}x{height}: {ctrl}",
                        )

                    # 3. Exit edit mode via #bDone hides #aside again
                    page.click("#bDone")
                    done_aside = page.evaluate(
                        "() => getComputedStyle(document.getElementById('aside')).display"
                    )
                    self.assertEqual(done_aside, "none", f"#aside should hide after #bDone at {width}x{height}")

                    # 4. Also verify Escape exits edit mode and hides #aside
                    page.click("#bEdit")
                    page.wait_for_selector(".amap.edit #addRoom", state="visible")
                    page.keyboard.press("Escape")
                    esc_aside = page.evaluate(
                        "() => getComputedStyle(document.getElementById('aside')).display"
                    )
                    self.assertEqual(esc_aside, "none", f"#aside should hide after Escape at {width}x{height}")

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()

    def test_edit_panel_200pct_text_scale(self):
        tol = 0.5
        viewports = (
            (960, 600),
            (360, 640),
            (1280, 800),
        )
        for width, height in viewports:
            with self.subTest(viewport=f"{width}x{height}"):
                context, page, console_errors, page_errors = self._open_map(width, height)
                try:
                    page.click("#bEdit")
                    page.wait_for_selector(".amap.edit #addRoom", state="visible")

                    # 100% scale baseline: #hint stays unclipped within its 120px cap
                    base = page.evaluate(
                        """() => {
                            const tray = document.getElementById('tray');
                            const hint = document.getElementById('hint');
                            const trayRect = tray.getBoundingClientRect();
                            const hintRect = hint.getBoundingClientRect();
                            return {
                                trayH: trayRect.height,
                                hintH: hintRect.height,
                                hintClientH: hint.clientHeight,
                                hintScrollH: hint.scrollHeight,
                                hintTabIndex: hint.getAttribute('tabindex'),
                            };
                        }"""
                    )
                    self.assertEqual(base["hintTabIndex"], "0")
                    self.assertGreaterEqual(base["trayH"], 120.0 - tol, f"#tray < 120px at 100% on {width}x{height}: {base}")
                    self.assertLessEqual(base["hintH"], 120.0 + tol, f"#hint > 120px at 100% on {width}x{height}: {base}")
                    self.assertLessEqual(
                        base["hintScrollH"],
                        base["hintClientH"] + tol,
                        f"#hint clipped at 100% on {width}x{height}: {base}",
                    )

                    # 200% text scale (32px root): #tray stays >= 120px and scrollable with visible edit controls
                    page.evaluate("() => { document.documentElement.style.fontSize = '32px'; }")
                    page.wait_for_timeout(80)

                    m = page.evaluate(
                        """() => {
                            const amap = document.querySelector('.amap');
                            const aside = document.getElementById('aside');
                            const tray = document.getElementById('tray');
                            const tools = tray.querySelector('.tray-tools');
                            const hint = document.getElementById('hint');
                            const trayRect = tray.getBoundingClientRect();
                            const toolsRect = tools ? tools.getBoundingClientRect() : null;
                            const hintRect = hint.getBoundingClientRect();
                            const roomListVisibleH = toolsRect ? (trayRect.bottom - toolsRect.bottom) : 0;
                            const controls = Array.from(tray.querySelectorAll('button, input'));
                            let visibleInTray = 0;
                            for (const el of controls) {
                                const cs = getComputedStyle(el);
                                if (cs.display === 'none' || cs.visibility === 'hidden') continue;
                                const r = el.getBoundingClientRect();
                                if (r.width > 0 && r.height > 0 && r.bottom > trayRect.top && r.top < trayRect.bottom) {
                                    visibleInTray++;
                                }
                            }
                            hint.focus();
                            const hintFocusOutlineOffset = getComputedStyle(hint).outlineOffset;
                            const hintFocusOutlineWidth = getComputedStyle(hint).outlineWidth;
                            const hintFontSize = parseFloat(getComputedStyle(hint).fontSize);
                            return {
                                docScrollW: document.documentElement.scrollWidth,
                                amapScrollW: amap.scrollWidth,
                                asideScrollW: aside.scrollWidth,
                                asideClientW: aside.clientWidth,
                                trayH: trayRect.height,
                                trayClientH: tray.clientHeight,
                                trayScrollH: tray.scrollHeight,
                                trayOverflowY: getComputedStyle(tray).overflowY,
                                toolsH: toolsRect ? toolsRect.height : 0,
                                roomListVisibleH,
                                hintH: hintRect.height,
                                hintClientH: hint.clientHeight,
                                hintScrollH: hint.scrollHeight,
                                hintOverflowY: getComputedStyle(hint).overflowY,
                                hintFontSize,
                                hintFocusOutlineOffset,
                                hintFocusOutlineWidth,
                                totalControls: controls.length,
                                visibleInTray,
                            };
                        }"""
                    )

                    self.assertGreaterEqual(
                        m["trayH"],
                        120.0 - tol,
                        f"#tray collapsed below 120px at 200% on {width}x{height}: {m}",
                    )
                    self.assertGreaterEqual(
                        m["trayH"],
                        270.0 - tol,
                        f"#tray collapsed below 270px edit floor at 200% on {width}x{height}: {m}",
                    )
                    self.assertGreaterEqual(
                        m["roomListVisibleH"],
                        140.0 - tol,
                        f"Visible room list height below .tray-tools < 140px at 200% on {width}x{height}: {m}",
                    )
                    self.assertEqual(m["trayOverflowY"], "auto")
                    self.assertGreater(
                        m["trayScrollH"],
                        m["trayClientH"],
                        f"#tray should be scrollable at 200% on {width}x{height}: {m}",
                    )
                    self.assertGreater(
                        m["visibleInTray"],
                        0,
                        f"No edit controls visible inside #tray at 200% on {width}x{height}: {m}",
                    )
                    self.assertLessEqual(
                        m["hintH"],
                        120.0 + tol,
                        f"#hint exceeded 120px cap at 200% on {width}x{height}: {m}",
                    )
                    self.assertEqual(m["hintOverflowY"], "auto")
                    self.assertAlmostEqual(m["hintFontSize"], 21.0, delta=0.2)
                    self.assertEqual(m["hintFocusOutlineOffset"], "-2px")
                    self.assertEqual(m["hintFocusOutlineWidth"], "2px")
                    self.assertLessEqual(
                        m["docScrollW"],
                        width + tol,
                        f"Document overflowed horizontally at 200% on {width}x{height}: {m}",
                    )
                    self.assertLessEqual(
                        m["amapScrollW"],
                        width + tol,
                        f".amap overflowed horizontally at 200% on {width}x{height}: {m}",
                    )
                    self.assertLessEqual(
                        m["asideScrollW"],
                        m["asideClientW"] + tol,
                        f"#aside overflowed horizontally at 200% on {width}x{height}: {m}",
                    )
                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()

    def test_edit_panel_short_viewports_no_clipping(self):
        tol = 0.5
        viewports = (
            (568, 320),
            (640, 360),
            (720, 380),
        )
        scales = (
            ("100%", "16px"),
            ("200%", "32px"),
        )
        for width, height in viewports:
            for scale_label, root_px in scales:
                with self.subTest(viewport=f"{width}x{height}", scale=scale_label):
                    context, page, console_errors, page_errors = self._open_map(width, height)
                    try:
                        page.click("#bEdit")
                        page.wait_for_selector(".amap.edit #addRoom", state="visible")
                        if root_px != "16px":
                            page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                            page.wait_for_timeout(80)

                        m = page.evaluate(
                            """() => {
                                const amap = document.querySelector('.amap');
                                const aside = document.getElementById('aside');
                                const tray = document.getElementById('tray');
                                const hint = document.getElementById('hint');
                                const asideRect = aside.getBoundingClientRect();
                                const trayRect = tray.getBoundingClientRect();
                                const hintRect = hint.getBoundingClientRect();
                                const trayOverflowBottom = trayRect.bottom - asideRect.bottom;
                                const hintOverflowBottom = hintRect.bottom - asideRect.bottom;

                                tray.scrollTop = tray.scrollHeight;
                                const lampItems = Array.from(tray.querySelectorAll('.item[data-light]'));
                                const lastLamp = lampItems.length ? lampItems[lampItems.length - 1] : null;
                                const lastLampRect = lastLamp ? lastLamp.getBoundingClientRect() : null;
                                const trayRectAfterScroll = tray.getBoundingClientRect();
                                const asideRectAfterScroll = aside.getBoundingClientRect();

                                return {
                                    docScrollW: document.documentElement.scrollWidth,
                                    amapScrollW: amap.scrollWidth,
                                    asideScrollW: aside.scrollWidth,
                                    asideClientW: aside.clientWidth,
                                    asideH: asideRect.height,
                                    asideTop: asideRect.top,
                                    asideBottom: asideRect.bottom,
                                    trayTop: trayRect.top,
                                    trayBottom: trayRect.bottom,
                                    trayH: trayRect.height,
                                    trayClientH: tray.clientHeight,
                                    trayScrollH: tray.scrollHeight,
                                    trayScrollTop: tray.scrollTop,
                                    trayOverflowY: getComputedStyle(tray).overflowY,
                                    trayOverflowBottom,
                                    hintTop: hintRect.top,
                                    hintBottom: hintRect.bottom,
                                    hintH: hintRect.height,
                                    hintClientH: hint.clientHeight,
                                    hintScrollH: hint.scrollHeight,
                                    hintOverflowY: getComputedStyle(hint).overflowY,
                                    hintTabIndex: hint.getAttribute('tabindex'),
                                    hintOverflowBottom,
                                    lampCount: lampItems.length,
                                    lastLampTop: lastLampRect ? lastLampRect.top : null,
                                    lastLampBottom: lastLampRect ? lastLampRect.bottom : null,
                                    lastLampH: lastLampRect ? lastLampRect.height : 0,
                                    trayTopAfterScroll: trayRectAfterScroll.top,
                                    trayBottomAfterScroll: trayRectAfterScroll.bottom,
                                    asideBottomAfterScroll: asideRectAfterScroll.bottom,
                                };
                            }"""
                        )

                        self.assertGreaterEqual(
                            m["trayH"],
                            120.0 - tol,
                            f"#tray collapsed below 120px at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertGreaterEqual(
                            m["trayTop"],
                            m["asideTop"] - tol,
                            f"#tray clipped at top of #aside at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertLessEqual(
                            m["trayOverflowBottom"],
                            tol,
                            f"#tray overflowed bottom of #aside at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertEqual(m["trayOverflowY"], "auto")
                        self.assertGreater(
                            m["trayScrollH"],
                            m["trayClientH"],
                            f"#tray should be scrollable at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertGreater(
                            m["hintH"],
                            0.0,
                            f"#hint clipped to 0px at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertLessEqual(
                            m["hintH"],
                            72.0 + tol,
                            f"#hint exceeded 72px short-viewport cap at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertLessEqual(
                            m["hintOverflowBottom"],
                            tol,
                            f"#hint overflowed bottom of #aside at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertEqual(m["hintOverflowY"], "auto")
                        self.assertEqual(m["hintTabIndex"], "0")
                        self.assertGreater(
                            m["lampCount"],
                            0,
                            f"Expected lamp items in edit #tray at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertGreater(
                            m["trayScrollTop"],
                            0.0,
                            f"#tray did not scroll to bottom at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertGreater(m["lastLampH"], 0.0)
                        self.assertGreaterEqual(
                            m["lastLampTop"],
                            m["trayTopAfterScroll"] - tol,
                            f"Last lamp item clipped at top of #tray after scroll at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertLessEqual(
                            m["lastLampBottom"],
                            m["trayBottomAfterScroll"] + tol,
                            f"Last lamp item clipped at bottom of #tray after scroll at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertLessEqual(
                            m["lastLampBottom"],
                            m["asideBottomAfterScroll"] + tol,
                            f"Last lamp item clipped by #aside after scroll at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertLessEqual(
                            m["docScrollW"],
                            width + tol,
                            f"Document overflowed horizontally at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertLessEqual(
                            m["amapScrollW"],
                            width + tol,
                            f".amap overflowed horizontally at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertLessEqual(
                            m["asideScrollW"],
                            m["asideClientW"] + tol,
                            f"#aside overflowed horizontally at {scale_label} on {width}x{height}: {m}",
                        )
                        self.assertEqual(console_errors, [])
                        self.assertEqual(page_errors, [])
                    finally:
                        context.close()

    def test_edit_sidebar_rem_scaling_and_lamp_label_wrapping(self):
        tol = 1.0
        cases = (
            (960, 600, "16px", 280.0),
            (960, 600, "32px", 960.0 * 0.42),
            (1280, 800, "16px", 320.0),
            (1280, 800, "32px", 1280.0 * 0.40),
        )
        for width, height, root_px, expected_aside_w in cases:
            with self.subTest(viewport=f"{width}x{height}", root_font=root_px):
                context, page, console_errors, page_errors = self._open_map(width, height)
                try:
                    page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                    page.wait_for_timeout(60)

                    # Live Mode on desktop wraps long descriptive lamp names with synchronized native tooltips
                    if width > 1100:
                        live_m = page.evaluate(
                            """() => {
                                const core = window.amap && window.amap.core;
                                if (!core) return null;
                                const longNames = {
                                    "light.living_room_lr1": "Living Room North Window Floor Lamp Left",
                                    "light.kitchen_ki1": "Kitchen Countertop Undercabinet Accent Strip East",
                                };
                                const firstUnbroken = core.L && core.L.lights && core.L.lights[2]
                                    ? core.L.lights[2].e
                                    : null;
                                const states = Object.assign({}, core.states || {});
                                states["light.living_room_lr1"] = Object.assign({}, states["light.living_room_lr1"] || {}, {
                                    entity_id: "light.living_room_lr1",
                                    state: "on",
                                    attributes: Object.assign(
                                        {},
                                        (states["light.living_room_lr1"] && states["light.living_room_lr1"].attributes) || {},
                                        { friendly_name: longNames["light.living_room_lr1"], brightness: 180 }
                                    ),
                                });
                                states["light.kitchen_ki1"] = Object.assign({}, states["light.kitchen_ki1"] || {}, {
                                    entity_id: "light.kitchen_ki1",
                                    state: "unavailable",
                                    attributes: Object.assign(
                                        {},
                                        (states["light.kitchen_ki1"] && states["light.kitchen_ki1"].attributes) || {},
                                        { friendly_name: longNames["light.kitchen_ki1"] }
                                    ),
                                });
                                if (firstUnbroken && !longNames[firstUnbroken]) {
                                    states[firstUnbroken] = {
                                        entity_id: firstUnbroken,
                                        state: "off",
                                        attributes: {
                                            friendly_name: "unbroken_very_long_descriptive_ceiling_fixture_identifier_01",
                                        },
                                    };
                                }
                                core.states = states;
                                core.paintTray();

                                const aside = document.getElementById('aside');
                                const tray = document.getElementById('tray');
                                const asideRect = aside.getBoundingClientRect();
                                const items = Array.from(tray.querySelectorAll('.item')).map((row) => {
                                    const nm = row.querySelector('.nm');
                                    const sub = row.querySelector('.sub');
                                    const nmRect = nm.getBoundingClientRect();
                                    const subRect = sub.getBoundingClientRect();
                                    const nmCs = getComputedStyle(nm);
                                    const subCs = getComputedStyle(sub);
                                    return {
                                        entity: row.dataset.light || '',
                                        text: nm.textContent,
                                        title: nm.title,
                                        whiteSpace: nmCs.whiteSpace,
                                        textOverflow: nmCs.textOverflow,
                                        clientW: nm.clientWidth,
                                        scrollW: nm.scrollWidth,
                                        clientH: nm.clientHeight,
                                        scrollH: nm.scrollHeight,
                                        nmRight: nmRect.right,
                                        subText: sub.textContent,
                                        subWhiteSpace: subCs.whiteSpace,
                                        subLeft: subRect.left,
                                        subRight: subRect.right,
                                    };
                                });

                                // Verify cached-item update branch refreshes nm.title when friendly_name changes
                                const updatedName = "Living Room North Window Floor Lamp Updated Suffix";
                                core.states["light.living_room_lr1"] = Object.assign({}, core.states["light.living_room_lr1"], {
                                    attributes: Object.assign({}, core.states["light.living_room_lr1"].attributes, {
                                        friendly_name: updatedName,
                                    }),
                                });
                                core.paintTray();
                                const updatedNm = tray.querySelector('.item[data-light="light.living_room_lr1"] .nm');
                                const updatedCheck = updatedNm
                                    ? { text: updatedNm.textContent, title: updatedNm.title, expected: updatedName }
                                    : null;

                                return {
                                    asideScrollW: aside.scrollWidth,
                                    asideClientW: aside.clientWidth,
                                    asideRight: asideRect.right,
                                    items,
                                    updatedCheck,
                                };
                            }"""
                        )
                        self.assertIsNotNone(live_m, f"Expected live tray metrics at {width}x{height} {root_px}")
                        self.assertLessEqual(
                            live_m["asideScrollW"],
                            live_m["asideClientW"] + tol,
                            f"Live #aside horizontal overflow at {width}x{height} {root_px}: {live_m}",
                        )
                        self.assertGreaterEqual(len(live_m["items"]), 2)
                        seen_entities = {it["entity"]: it for it in live_m["items"]}
                        self.assertIn("light.living_room_lr1", seen_entities)
                        self.assertIn("light.kitchen_ki1", seen_entities)
                        self.assertEqual(seen_entities["light.kitchen_ki1"]["subText"], "no link")
                        for it in live_m["items"]:
                            self.assertEqual(it["whiteSpace"], "normal", f"Live lamp label not wrapping: {it}")
                            self.assertEqual(it["textOverflow"], "clip", f"Live lamp label text-overflow not clip: {it}")
                            self.assertEqual(it["title"], it["text"], f"Live lamp tooltip not synced: {it}")
                            self.assertLessEqual(
                                it["scrollW"],
                                it["clientW"] + tol,
                                f"Live lamp label horizontally clipped at {width}x{height} {root_px}: {it}",
                            )
                            self.assertLessEqual(
                                it["scrollH"],
                                it["clientH"] + tol,
                                f"Live lamp label vertically clipped at {width}x{height} {root_px}: {it}",
                            )
                            self.assertEqual(it["subWhiteSpace"], "nowrap", f"Live .sub status wrapped: {it}")
                            self.assertLessEqual(
                                it["nmRight"],
                                it["subLeft"] + tol,
                                f"Live .nm overlapped .sub at {width}x{height} {root_px}: {it}",
                            )
                            self.assertLessEqual(
                                it["subRight"],
                                live_m["asideRight"] + tol,
                                f"Live .sub clipped right at {width}x{height} {root_px}: {it}",
                            )
                        self.assertIsNotNone(live_m["updatedCheck"])
                        self.assertEqual(live_m["updatedCheck"]["text"], live_m["updatedCheck"]["expected"])
                        self.assertEqual(live_m["updatedCheck"]["title"], live_m["updatedCheck"]["expected"])

                    page.click("#bEdit")
                    page.wait_for_selector(".amap.edit #addRoom", state="visible")
                    page.wait_for_timeout(60)

                    m = page.evaluate(
                        """() => {
                            const amap = document.querySelector('.amap');
                            const aside = document.getElementById('aside');
                            const tray = document.getElementById('tray');
                            const asideRect = aside.getBoundingClientRect();

                            const roomInputs = Array.from(tray.querySelectorAll('.item input')).map((inp) => {
                                const r = inp.getBoundingClientRect();
                                return {
                                    value: inp.value,
                                    clientW: inp.clientWidth,
                                    scrollW: inp.scrollWidth,
                                    width: r.width,
                                    height: r.height,
                                    right: r.right,
                                };
                            });

                            const lampLabels = Array.from(tray.querySelectorAll('.item .nm')).map((nm) => {
                                const r = nm.getBoundingClientRect();
                                const cs = getComputedStyle(nm);
                                return {
                                    text: nm.textContent,
                                    clientW: nm.clientWidth,
                                    scrollW: nm.scrollWidth,
                                    clientH: nm.clientHeight,
                                    scrollH: nm.scrollHeight,
                                    whiteSpace: cs.whiteSpace,
                                    textOverflow: cs.textOverflow,
                                    right: r.right,
                                };
                            });

                            const grips = Array.from(tray.querySelectorAll('.item .drag-grip')).map((el) => {
                                const r = el.getBoundingClientRect();
                                return {
                                    label: el.getAttribute('aria-label') || '',
                                    width: r.width,
                                    height: r.height,
                                    right: r.right,
                                };
                            });

                            const iconBtns = Array.from(tray.querySelectorAll('.item button.icon')).map((el) => {
                                const r = el.getBoundingClientRect();
                                return {
                                    title: el.title || '',
                                    width: r.width,
                                    height: r.height,
                                    right: r.right,
                                };
                            });

                            return {
                                docScrollW: document.documentElement.scrollWidth,
                                amapScrollW: amap.scrollWidth,
                                asideScrollW: aside.scrollWidth,
                                asideClientW: aside.clientWidth,
                                asideWidth: asideRect.width,
                                asideRight: asideRect.right,
                                roomInputs,
                                lampLabels,
                                grips,
                                iconBtns,
                            };
                        }"""
                    )

                    self.assertAlmostEqual(
                        m["asideWidth"],
                        expected_aside_w,
                        delta=2.0,
                        msg=f"Unexpected aside width at {width}x{height} {root_px}: {m['asideWidth']}",
                    )
                    self.assertLessEqual(m["docScrollW"], width + tol, f"Document horizontal overflow: {m}")
                    self.assertLessEqual(m["amapScrollW"], width + tol, f".amap horizontal overflow: {m}")
                    self.assertLessEqual(m["asideScrollW"], m["asideClientW"] + tol, f"#aside horizontal overflow: {m}")

                    self.assertGreaterEqual(len(m["roomInputs"]), 8)
                    for inp in m["roomInputs"]:
                        self.assertLessEqual(
                            inp["scrollW"],
                            inp["clientW"] + tol,
                            f"Room input clipped at {width}x{height} {root_px}: {inp}",
                        )
                        self.assertGreaterEqual(
                            inp["height"],
                            44.0 - tol,
                            f"Room input shorter than 44px at {width}x{height} {root_px}: {inp}",
                        )
                        self.assertLessEqual(
                            inp["right"],
                            width + tol,
                            f"Room input clipped right at {width}x{height} {root_px}: {inp}",
                        )

                    self.assertGreaterEqual(len(m["lampLabels"]), 17)
                    for lbl in m["lampLabels"]:
                        self.assertEqual(lbl["whiteSpace"], "normal", f"Lamp label not wrapping: {lbl}")
                        self.assertEqual(lbl["textOverflow"], "clip", f"Lamp label text-overflow not clip: {lbl}")
                        self.assertLessEqual(
                            lbl["scrollW"],
                            lbl["clientW"] + tol,
                            f"Lamp label horizontally clipped at {width}x{height} {root_px}: {lbl}",
                        )
                        self.assertLessEqual(
                            lbl["scrollH"],
                            lbl["clientH"] + tol,
                            f"Lamp label vertically clipped at {width}x{height} {root_px}: {lbl}",
                        )
                        self.assertLessEqual(
                            lbl["right"],
                            width + tol,
                            f"Lamp label clipped right at {width}x{height} {root_px}: {lbl}",
                        )

                    self.assertEqual(len(m["grips"]), len(m["lampLabels"]))
                    for grip in m["grips"]:
                        self.assertGreaterEqual(grip["width"], 44.0 - tol, f"Drag grip < 44px wide: {grip}")
                        self.assertGreaterEqual(grip["height"], 44.0 - tol, f"Drag grip < 44px tall: {grip}")

                    self.assertGreaterEqual(len(m["iconBtns"]), len(m["roomInputs"]) + len(m["lampLabels"]))
                    for btn in m["iconBtns"]:
                        self.assertGreaterEqual(btn["width"], 44.0 - tol, f"Icon button < 44px wide: {btn}")
                        self.assertGreaterEqual(btn["height"], 44.0 - tol, f"Icon button < 44px tall: {btn}")
                        self.assertLessEqual(btn["right"], width + tol, f"Icon button clipped right: {btn}")

                    self.assertEqual(console_errors, [])
                    self.assertEqual(page_errors, [])
                finally:
                    context.close()

    def test_toast_bounded_in_viewport_across_scales_and_messages(self):
        tol = 0.5
        viewports = (
            (1280, 800),
            (960, 600),
            (600, 960),
            (360, 640),
        )
        messages = (
            ("wrapped", "Voice relay URL not configured (set it in Connection settings)"),
            (
                "unbroken_url",
                "save failed: https://homeassistant.local:8123/api/services/light/turn_on?entity_id=light.living_room_main_overhead_strip_controller_v2",
            ),
        )
        for width, height in viewports:
            context, page, console_errors, page_errors = self._open_map(width, height)
            try:
                for scale_label, root_px in (("100%", "16px"), ("200%", "32px")):
                    page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                    page.wait_for_timeout(40)
                    for msg_kind, msg in messages:
                        with self.subTest(viewport=f"{width}x{height}", scale=scale_label, msg=msg_kind):
                            page.evaluate("(t) => { window.amap.core.toast(t, true); }", msg)
                            page.wait_for_timeout(260)
                            m = page.evaluate(
                                """() => {
                                    const toast = document.getElementById('toast');
                                    const stage = document.getElementById('stage');
                                    const amap = document.querySelector('.amap');
                                    const cs = getComputedStyle(toast);
                                    const tr = toast.getBoundingClientRect();
                                    const sr = stage.getBoundingClientRect();
                                    return {
                                        vw: window.innerWidth,
                                        vh: window.innerHeight,
                                        docScrollW: document.documentElement.scrollWidth,
                                        amapScrollW: amap.scrollWidth,
                                        hasShow: toast.classList.contains('show'),
                                        hasBad: toast.classList.contains('bad'),
                                        opacity: parseFloat(cs.opacity),
                                        position: cs.position,
                                        textAlign: cs.textAlign,
                                        overflowWrap: cs.overflowWrap,
                                        toastClientW: toast.clientWidth,
                                        toastScrollW: toast.scrollWidth,
                                        toastRect: {
                                            left: tr.left,
                                            right: tr.right,
                                            top: tr.top,
                                            bottom: tr.bottom,
                                            width: tr.width,
                                            height: tr.height,
                                        },
                                        stageRect: {
                                            left: sr.left,
                                            right: sr.right,
                                            top: sr.top,
                                            bottom: sr.bottom,
                                            width: sr.width,
                                            height: sr.height,
                                        },
                                    };
                                }"""
                            )

                            tr = m["toastRect"]
                            sr = m["stageRect"]
                            self.assertTrue(m["hasShow"], f"#toast missing .show: {m}")
                            self.assertTrue(m["hasBad"], f"#toast missing .bad: {m}")
                            self.assertAlmostEqual(m["opacity"], 1.0, delta=0.05)
                            self.assertEqual(m["textAlign"], "center")
                            self.assertEqual(m["overflowWrap"], "break-word")
                            self.assertGreater(tr["width"], 0)
                            self.assertGreater(tr["height"], 0)

                            # Bounded horizontally and vertically inside the visible viewport
                            self.assertGreaterEqual(tr["left"], -tol, f"#toast clipped left: {m}")
                            self.assertLessEqual(tr["right"], width + tol, f"#toast clipped right: {m}")
                            self.assertGreaterEqual(tr["top"], -tol, f"#toast clipped top: {m}")
                            self.assertLessEqual(tr["bottom"], height + tol, f"#toast clipped bottom: {m}")

                            # No horizontal document, .amap, or internal toast overflow
                            self.assertLessEqual(m["docScrollW"], width + tol, f"Document overflowed horizontally: {m}")
                            self.assertLessEqual(m["amapScrollW"], width + tol, f".amap overflowed horizontally: {m}")
                            self.assertLessEqual(
                                m["toastScrollW"],
                                m["toastClientW"] + 1.0,
                                f"#toast text overflowed horizontally: {m}",
                            )

                            if width > 720:
                                self.assertEqual(m["position"], "absolute")
                                self.assertGreaterEqual(tr["left"], sr["left"] - tol, f"#toast left outside #stage: {m}")
                                self.assertLessEqual(tr["right"], sr["right"] + tol, f"#toast right outside #stage: {m}")
                                self.assertGreaterEqual(tr["top"], sr["top"] - tol, f"#toast top outside #stage: {m}")
                                self.assertLessEqual(tr["bottom"], sr["bottom"] + tol, f"#toast bottom outside #stage: {m}")
                                self.assertAlmostEqual(tr["top"] - sr["top"], 16.0, delta=1.5, msg=f"Desktop #toast not 16px from top of #stage: {m}")
                                if scale_label == "200%":
                                    self.assertGreater(
                                        tr["width"],
                                        sr["width"] * 0.5 + 1.0,
                                        f"Desktop #toast unexpectedly capped at 50% of #stage width: {m}",
                                    )
                            else:
                                self.assertEqual(m["position"], "fixed")
                                self.assertAlmostEqual(height - tr["bottom"], 16.0, delta=1.5, msg=f"Mobile #toast not pinned 16px from viewport bottom: {m}")
                                self.assertGreater(
                                    tr["width"],
                                    width * 0.5 + 1.0,
                                    f"Mobile #toast unexpectedly capped at 50% of viewport width: {m}",
                                )

                self.assertEqual(console_errors, [])
                self.assertEqual(page_errors, [])
            finally:
                context.close()

    def test_sheet_viewport_anchoring_on_tablet_and_short_screens(self):
        tol = 1.0
        viewports = (
            (960, 600),
            (640, 480),
            (1280, 800),
        )
        for width, height in viewports:
            context, page, console_errors, page_errors = self._open_map(width, height)
            try:
                page.evaluate(
                    """() => {
                        const st = document.createElement('style');
                        st.textContent = '.amap, .amap * { transition: none !important; }';
                        document.head.appendChild(st);
                        const ent = window.amap.core.states['light.living_room_lr1'];
                        if (ent && ent.attributes) {
                            ent.attributes.supported_color_modes = ['color_temp', 'hs'];
                            ent.attributes.color_temp_kelvin = 3200;
                            ent.attributes.hs_color = [35, 65];
                        }
                    }"""
                )
                for scale_label, root_px in (("100%", "16px"), ("200%", "32px")):
                    with self.subTest(viewport=f"{width}x{height}", scale=scale_label):
                        page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                        page.wait_for_timeout(40)
                        page.evaluate("() => { window.amap.core.openLightSheet('light.living_room_lr1'); }")
                        page.wait_for_selector("#sheet.show #barB", timeout=5000)

                        m = page.evaluate(
                            """() => {
                                const sheet = document.getElementById('sheet');
                                const toast = document.getElementById('toast');
                                const header = document.querySelector('.amap header');
                                const stage = document.getElementById('stage');
                                const scs = getComputedStyle(sheet);
                                const tcs = getComputedStyle(toast);
                                const hcs = getComputedStyle(header);
                                const sr = sheet.getBoundingClientRect();
                                const stg = stage.getBoundingClientRect();
                                return {
                                    vw: window.innerWidth,
                                    vh: window.innerHeight,
                                    position: scs.position,
                                    zIndex: parseInt(scs.zIndex || '0', 10),
                                    touchAction: scs.touchAction,
                                    toastZ: parseInt(tcs.zIndex || '0', 10),
                                    headerZ: parseInt(hcs.zIndex || '0', 10),
                                    clientHeight: sheet.clientHeight,
                                    scrollHeight: sheet.scrollHeight,
                                    sheetTop: sr.top,
                                    sheetBottom: sr.bottom,
                                    sheetLeft: sr.left,
                                    sheetRight: sr.right,
                                    stageHeight: stg.height,
                                };
                            }"""
                        )

                        self.assertEqual(m["toastZ"], 20, f"Expected #toast z-index:20: {m}")
                        self.assertLess(m["zIndex"], m["toastZ"], f"#toast must stack above #sheet: {m}")
                        self.assertGreater(m["zIndex"], m["headerZ"], f"#sheet must stack above header: {m}")
                        self.assertLessEqual(m["sheetBottom"], height + tol, f"#sheet overflowed bottom: {m}")

                        if width <= 1100 or height <= 700:
                            self.assertEqual(m["position"], "fixed", f"Expected fixed #sheet on {width}x{height} @ {scale_label}: {m}")
                            self.assertEqual(m["zIndex"], 15, f"Expected z-index:15 on {width}x{height} @ {scale_label}: {m}")
                            self.assertEqual(m["touchAction"], "pan-y", f"Expected touch-action:pan-y on {width}x{height} @ {scale_label}: {m}")
                            self.assertGreaterEqual(m["sheetTop"], 16.0 - tol, f"#sheet violated 16px top gap on {width}x{height} @ {scale_label}: {m}")
                            if width == 960 and height == 600:
                                if scale_label == "200%":
                                    self.assertGreaterEqual(
                                        m["clientHeight"],
                                        550,
                                        f"#sheet trapped below 550px at 960x600 @ 200%: {m}",
                                    )
                                else:
                                    self.assertLessEqual(
                                        m["scrollHeight"],
                                        m["clientHeight"] + tol,
                                        f"#sheet clipped vertically at 960x600 @ 100%: {m}",
                                    )
                        else:
                            self.assertEqual(m["position"], "absolute", f"Expected desktop absolute #sheet on {width}x{height} @ {scale_label}: {m}")

                self.assertEqual(console_errors, [])
                self.assertEqual(page_errors, [])
            finally:
                context.close()

    def test_auth_overlay_reflow_and_scaling_at_200_percent(self):
        tol = 1.0
        viewports = (
            (320, 568),
            (360, 640),
            (568, 320),
        )
        for width, height in viewports:
            context = self.browser.new_context(viewport={"width": width, "height": height})
            page = context.new_page()
            page_errors = []
            page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            try:
                page.goto(f"{self.base_url}/map/", wait_until="domcontentloaded")
                page.wait_for_function("() => typeof window.showDeckAuthPrompt === 'function'")
                page.evaluate("() => window.showDeckAuthPrompt()")
                page.wait_for_selector("#deckAuthOverlay #deckAuthBtn", timeout=5000)

                # Mock 401 on token verification so #deckAuthErr renders the real HTTP 401 error text
                page.route(
                    "**/map/apartment-map.js",
                    lambda route: route.fulfill(
                        status=401,
                        headers={"WWW-Authenticate": 'Bearer realm="ghost-deck"'},
                        body="Unauthorized",
                    ),
                )
                page.fill("#deckAuthInput", "invalid-token-for-reflow-check")
                page.click("#deckAuthBtn")
                page.wait_for_function(
                    "() => { const e = document.getElementById('deckAuthErr'); return e && e.textContent.indexOf('401') !== -1; }",
                    timeout=5000,
                )

                for scale_label, root_px, expected_font_px in (
                    ("100%", "16px", 13.0),
                    ("200%", "32px", 26.0),
                ):
                    with self.subTest(viewport=f"{width}x{height}", scale=scale_label):
                        page.evaluate(
                            """(sz) => {
                                document.documentElement.style.fontSize = sz;
                                const ov = document.getElementById('deckAuthOverlay');
                                if (ov) ov.scrollTop = 0;
                            }""",
                            root_px,
                        )
                        page.wait_for_timeout(40)

                        m = page.evaluate(
                            """() => {
                                const ov = document.getElementById('deckAuthOverlay');
                                const card = ov.querySelector('.deck-auth-card');
                                const inp = document.getElementById('deckAuthInput');
                                const btn = document.getElementById('deckAuthBtn');
                                const ovCs = getComputedStyle(ov);
                                const cardCs = getComputedStyle(card);
                                const inpCs = getComputedStyle(inp);
                                const btnCs = getComputedStyle(btn);
                                const cr = card.getBoundingClientRect();
                                const br = btn.getBoundingClientRect();
                                return {
                                    vw: window.innerWidth,
                                    vh: window.innerHeight,
                                    docScrollW: document.documentElement.scrollWidth,
                                    ovClientW: ov.clientWidth,
                                    ovScrollW: ov.scrollWidth,
                                    ovClientH: ov.clientHeight,
                                    ovScrollH: ov.scrollHeight,
                                    ovAlignItems: ovCs.alignItems,
                                    ovInlineAlignItems: ov.style.alignItems,
                                    ovOverflowY: ovCs.overflowY,
                                    ovTouchAction: ovCs.touchAction,
                                    cardClientW: card.clientWidth,
                                    cardScrollW: card.scrollWidth,
                                    cardOverflowWrap: cardCs.overflowWrap,
                                    btnClientW: btn.clientWidth,
                                    btnScrollW: btn.scrollWidth,
                                    btnFontSize: parseFloat(btnCs.fontSize),
                                    inpFontSize: parseFloat(inpCs.fontSize),
                                    btnWhiteSpace: btnCs.whiteSpace,
                                    cardRect: {
                                        left: cr.left,
                                        right: cr.right,
                                        top: cr.top,
                                        bottom: cr.bottom,
                                        width: cr.width,
                                        height: cr.height,
                                    },
                                    btnRect: {
                                        left: br.left,
                                        right: br.right,
                                        top: br.top,
                                        bottom: br.bottom,
                                    },
                                };
                            }"""
                        )

                        # Computed styles
                        self.assertEqual(m["ovInlineAlignItems"], "flex-start")
                        self.assertIn(m["ovAlignItems"], ("flex-start", "flow-start"))
                        self.assertEqual(m["ovOverflowY"], "auto")
                        self.assertEqual(m["ovTouchAction"], "pan-y")
                        self.assertEqual(m["cardOverflowWrap"], "break-word")
                        self.assertEqual(m["btnWhiteSpace"], "normal")

                        # Button font scales with root rem and matches #deckAuthInput
                        self.assertAlmostEqual(
                            m["btnFontSize"],
                            expected_font_px,
                            delta=0.5,
                            msg=f"#deckAuthBtn font-size did not scale at {scale_label}: {m}",
                        )
                        self.assertAlmostEqual(
                            m["btnFontSize"],
                            m["inpFontSize"],
                            delta=0.5,
                            msg=f"#deckAuthBtn font-size mismatch with #deckAuthInput: {m}",
                        )

                        # Zero horizontal overflow anywhere
                        self.assertLessEqual(m["docScrollW"], width + tol, f"Document overflowed horizontally: {m}")
                        self.assertLessEqual(m["ovScrollW"], m["ovClientW"] + tol, f"#deckAuthOverlay overflowed horizontally: {m}")
                        self.assertLessEqual(m["cardScrollW"], m["cardClientW"] + tol, f".deck-auth-card overflowed horizontally: {m}")
                        self.assertLessEqual(m["btnScrollW"], m["btnClientW"] + tol, f"#deckAuthBtn overflowed horizontally: {m}")
                        self.assertGreaterEqual(m["cardRect"]["left"], -tol, f".deck-auth-card clipped left: {m}")
                        self.assertLessEqual(m["cardRect"]["right"], width + tol, f".deck-auth-card clipped right: {m}")

                        # Top of card must never clip into negative coordinates
                        self.assertGreaterEqual(
                            m["cardRect"]["top"],
                            16.0 - tol,
                            f".deck-auth-card top clipped above 16px overlay padding: {m}",
                        )

                        # If card overflows vertically, scrolling #deckAuthOverlay must reach #deckAuthBtn cleanly
                        if width == 568 and height == 320 and scale_label == "200%":
                            self.assertGreater(
                                m["ovScrollH"],
                                m["ovClientH"],
                                f"Expected vertical scrolling on 568x320 @ 200%: {m}",
                            )
                        if m["ovScrollH"] > m["ovClientH"] + tol:
                            scrolled = page.evaluate(
                                """() => {
                                    const ov = document.getElementById('deckAuthOverlay');
                                    ov.scrollTop = ov.scrollHeight;
                                    const card = ov.querySelector('.deck-auth-card');
                                    const btn = document.getElementById('deckAuthBtn');
                                    const cr = card.getBoundingClientRect();
                                    const br = btn.getBoundingClientRect();
                                    return {
                                        scrollTop: ov.scrollTop,
                                        cardBottom: cr.bottom,
                                        btnTop: br.top,
                                        btnBottom: br.bottom,
                                    };
                                }"""
                            )
                            self.assertGreater(scrolled["scrollTop"], 0, f"#deckAuthOverlay failed to scroll: {scrolled}")
                            self.assertGreaterEqual(scrolled["btnTop"], -tol, f"#deckAuthBtn clipped top after scroll: {scrolled}")
                            self.assertLessEqual(scrolled["btnBottom"], height + tol, f"#deckAuthBtn clipped bottom after scroll: {scrolled}")
                            self.assertLessEqual(scrolled["cardBottom"], height + tol, f".deck-auth-card clipped bottom after scroll: {scrolled}")

                self.assertEqual(page_errors, [])
            finally:
                context.close()


if __name__ == "__main__":
    unittest.main()
