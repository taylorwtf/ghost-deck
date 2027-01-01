"""Static and Playwright verification for rem typography scaling (WCAG 1.4.4) and reflow (WCAG 1.4.10)."""

import json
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
except ImportError:  # pragma: no cover
    sync_playwright = None

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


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


class TestRemTypographyStaticAudit(unittest.TestCase):
    def _read_deck_file(self, filename):
        with open(os.path.join(DECK_DIR, filename), "r", encoding="utf-8") as fh:
            return fh.read()

    def _assert_zero_px_fonts_in_source(self, filename):
        src = self._read_deck_file(filename)
        px_font_sizes = re.findall(r"font-size\s*:\s*\d+(?:\.\d+)?px", src)
        self.assertEqual(px_font_sizes, [], f"Found fixed px font-size in deck/{filename}: {px_font_sizes}")
        px_font_shorthand = re.findall(r"(?<![a-zA-Z-])font\s*:\s*\d+(?:\.\d+)?px", src)
        self.assertEqual(px_font_shorthand, [], f"Found fixed px font shorthand in deck/{filename}: {px_font_shorthand}")
        px_js_font_sizes = re.findall(r"\.style\.fontSize\s*=\s*['\"]\d+(?:\.\d+)?px['\"]", src)
        self.assertEqual(px_js_font_sizes, [], f"Found fixed px .style.fontSize in deck/{filename}: {px_js_font_sizes}")

    def _read_index_style(self):
        html = self._read_deck_file("index.html")
        m = re.search(r"<style>(.*?)</style>", html, re.DOTALL)
        self.assertIsNotNone(m, "Expected <style> block in deck/index.html")
        return m.group(1)

    def _read_amap_style(self):
        js = self._read_deck_file("amap_es56.js")
        m = re.search(r"const STYLE = `(.*?)`;", js, re.DOTALL)
        self.assertIsNotNone(m, "Expected const STYLE in deck/amap_es56.js")
        return re.sub(r"\$\{[^}]+\}", "VAR", m.group(1))

    def test_zero_px_font_sizes_in_deck_index(self):
        self._assert_zero_px_fonts_in_source("index.html")
        css = self._read_index_style()
        rem_font_sizes = re.findall(r"font-size\s*:\s*\d+(?:\.\d+)?rem", css)
        self.assertGreaterEqual(
            len(rem_font_sizes),
            90,
            f"Expected at least 90 rem font-size rules in deck/index.html, got {len(rem_font_sizes)}",
        )
        # html root font-size must stay unset
        html_rule = re.search(r"(?:^|\n)html(?:,body)?\{[^}]*\}", css)
        if html_rule:
            self.assertNotIn("font-size", html_rule.group(0))

    def test_zero_px_font_sizes_in_amap_style(self):
        self._assert_zero_px_fonts_in_source("amap_es56.js")
        css = self._read_amap_style()
        rem_font_sizes = re.findall(r"font-size\s*:\s*\d+(?:\.\d+)?rem", css)
        self.assertGreaterEqual(
            len(rem_font_sizes),
            29,
            f"Expected at least 29 rem font-size rules in deck/amap_es56.js, got {len(rem_font_sizes)}",
        )
        self.assertIn("font:0.8125rem/1.45 ", css)

    def test_zero_px_font_sizes_in_map_es56_html(self):
        self._assert_zero_px_fonts_in_source("map_es56.html")
        html = self._read_deck_file("map_es56.html")
        self.assertIn("font-size:0.75rem", html)
        self.assertIn("font-size:0.8125rem", html)
        self.assertIn("font:0.8125rem/1.5 monospace", html)

    def test_presence_legend_wrapping_rules(self):
        css = self._read_index_style()
        fk_item = re.search(r"\.fx-key \.fk-item\{[^}]*\}", css)
        self.assertIsNotNone(fk_item)
        self.assertIn("white-space:normal", fk_item.group(0))
        self.assertIn("min-width:0", fk_item.group(0))
        self.assertIn("max-width:100%", fk_item.group(0))

        fk_sw = re.search(r"\.fx-key \.fk-sw\{[^}]*\}", css)
        self.assertIsNotNone(fk_sw)
        self.assertIn("flex:0 0 auto", fk_sw.group(0))

    def test_presence_now_chip_wrapping_rules(self):
        css = self._read_index_style()
        chip_rule = re.search(r"#presNow \.chip\{([^}]*)\}", css)
        self.assertIsNotNone(chip_rule, "Expected #presNow .chip CSS rule in deck/index.html")
        body = chip_rule.group(1)
        for prop in (
            "display:inline-block",
            "max-width:100%",
            "box-sizing:border-box",
            "white-space:normal",
            "word-wrap:break-word",
            "overflow-wrap:break-word",
            "word-break:break-word",
            "vertical-align:top",
            "padding:5px 11px",
            "margin:0 8px 8px 0",
            "font-size:0.6875rem",
        ):
            self.assertIn(prop, body)
        # Chrome 56-safe properties only
        self.assertIsNone(re.search(r"(?:^|;)\s*(?:row-|column-)?gap\s*:", body))
        self.assertIsNone(re.search(r"display\s*:\s*(?:inline-)?grid", body))
        self.assertIsNone(re.search(r"(?:^|;)\s*(?:inset|aspect-ratio)\s*:", body))
        self.assertIsNone(re.search(r"\b(?:min|max|clamp)\(", body))
        self.assertNotIn(":focus-visible", css)

    def test_hud_narr_and_alrbox_wrapping_rules(self):
        css = self._read_index_style()

        narr_rule = re.search(r"#narr\{[^}]*\}", css)
        self.assertIsNotNone(narr_rule, "Expected #narr CSS rule in deck/index.html")
        self.assertIn("white-space:normal", narr_rule.group(0))
        self.assertIn("overflow-wrap:break-word", narr_rule.group(0))
        self.assertIn("word-wrap:break-word", narr_rule.group(0))
        self.assertIn("flex:0 0 auto", narr_rule.group(0))
        self.assertNotIn("white-space:nowrap", narr_rule.group(0))
        self.assertNotIn("text-overflow:ellipsis", narr_rule.group(0))

        alr_row = re.search(r"#alrBox \.alr\{[^}]*\}", css)
        self.assertIsNotNone(alr_row, "Expected #alrBox .alr CSS rule")
        self.assertIn("flex-wrap:wrap", alr_row.group(0))

        alr_at = re.search(r"#alrBox \.alr \.at\{[^}]*\}", css)
        self.assertIsNotNone(alr_at, "Expected #alrBox .alr .at CSS rule")
        self.assertIn("width:auto", alr_at.group(0))
        self.assertIn("min-width:3.5em", alr_at.group(0))
        self.assertIn("flex:0 0 auto", alr_at.group(0))
        self.assertIn("white-space:nowrap", alr_at.group(0))
        self.assertIsNone(re.search(r"\b\d+px\b", alr_at.group(0)), f"Fixed px width found in #alrBox .alr .at: {alr_at.group(0)}")

        alr_ar = re.search(r"#alrBox \.alr \.ar\{[^}]*\}", css)
        self.assertIsNotNone(alr_ar, "Expected #alrBox .alr .ar CSS rule")
        self.assertIn("width:auto", alr_ar.group(0))
        self.assertIn("flex:0 1 auto", alr_ar.group(0))
        self.assertIn("min-width:0", alr_ar.group(0))
        self.assertIn("max-width:100%", alr_ar.group(0))
        self.assertIn("white-space:normal", alr_ar.group(0))
        self.assertIn("overflow-wrap:break-word", alr_ar.group(0))
        self.assertIsNone(re.search(r"\b\d+px\b", alr_ar.group(0)), f"Fixed px width found in #alrBox .alr .ar: {alr_ar.group(0)}")

        alr_dim = re.search(r"#alrBox \.alr>\.dim\{[^}]*\}", css)
        self.assertIsNotNone(alr_dim, "Expected #alrBox .alr>.dim CSS rule")
        self.assertIn("flex:1 1 10rem", alr_dim.group(0))
        self.assertIn("min-width:0", alr_dim.group(0))
        self.assertIn("white-space:normal", alr_dim.group(0))
        self.assertIn("word-wrap:break-word", alr_dim.group(0))
        self.assertIn("overflow-wrap:break-word", alr_dim.group(0))
        self.assertIsNone(
            re.search(r"#alrBox \.alr>div:last-child\{", css),
            "Stale #alrBox .alr>div:last-child rule should be replaced by #alrBox .alr>.dim",
        )

        alr_act = re.search(r"#alrBox \.alr \.alr-act\{[^}]*\}", css)
        self.assertIsNotNone(alr_act, "Expected #alrBox .alr .alr-act CSS rule")
        self.assertIn("flex:0 0 auto", alr_act.group(0))
        self.assertIn("white-space:nowrap", alr_act.group(0))

    def test_desktop_ribbon_wrapping_rules(self):
        css = self._read_index_style()
        ribbon_rule = re.search(r"(?:^|\n)#ribbon\{([^}]*)\}", css)
        self.assertIsNotNone(ribbon_rule, "Expected base #ribbon CSS rule in deck/index.html")
        ribbon_body = ribbon_rule.group(1)
        self.assertIn("flex-wrap:wrap", ribbon_body)
        self.assertIn("overflow:visible", ribbon_body)
        self.assertIn("flex:1 1 auto", ribbon_body)
        self.assertIn("min-width:0", ribbon_body)
        self.assertIn("max-width:100%", ribbon_body)
        self.assertIn("margin:2px 14px 2px 0", ribbon_body)
        # Chrome 56-safe properties only: no CSS gap or grid
        self.assertIsNone(re.search(r"(?:^|;)\s*(?:row-|column-)?gap\s*:", ribbon_body))
        self.assertIsNone(re.search(r"display\s*:\s*(?:inline-)?grid", ribbon_body))

        rb_item = re.search(r"(?:^|\n)\.rb-item\{([^}]*)\}", css)
        self.assertIsNotNone(rb_item, "Expected base .rb-item CSS rule in deck/index.html")
        self.assertIn("margin:2px 6px 2px 0", rb_item.group(1))
        self.assertIsNone(re.search(r"(?:^|;)\s*(?:row-|column-)?gap\s*:", rb_item.group(1)))

        rb_last = re.search(r"(?:^|\n)\.rb-item:last-child\{([^}]*)\}", css)
        self.assertIsNotNone(rb_last)
        self.assertIn("margin-right:0", rb_last.group(1))

        tbtns_rule = re.search(r"(?:^|\n)#tbtns\{([^}]*)\}", css)
        self.assertIsNotNone(tbtns_rule)
        self.assertIn("margin:2px 16px 2px 0", tbtns_rule.group(1))

        clockbox_rule = re.search(r"(?:^|\n)#clockbox\{([^}]*)\}", css)
        self.assertIsNotNone(clockbox_rule)
        self.assertIn("margin-left:auto", clockbox_rule.group(1))

        tablet_media = re.search(r"@media \(max-width:1279px\)\{(.*?)\n\}", css, re.DOTALL)
        self.assertIsNotNone(tablet_media, "Expected @media (max-width:1279px) block")
        tablet_ribbon = re.search(r"#ribbon\{([^}]*)\}", tablet_media.group(1))
        self.assertIsNotNone(tablet_ribbon)
        self.assertIn("flex:1 1 100%", tablet_ribbon.group(1))
        self.assertNotIn("flex-wrap:wrap", tablet_ribbon.group(1))
        self.assertNotIn("overflow:visible", tablet_ribbon.group(1))

    def test_contact_table_tracks_use_rem_units(self):
        css = self._read_index_style()
        tbl_inner = re.search(r"(?:^|\n)\.tbl-inner\{([^}]*)\}", css)
        self.assertIsNotNone(tbl_inner, "Expected .tbl-inner rule in deck/index.html")
        self.assertRegex(tbl_inner.group(1), r"min-width:\d+(?:\.\d+)?rem")
        self.assertNotIn("min-width:720px", tbl_inner.group(1))

        wifi_inner = re.search(r"(?:^|\n)#v-wifi \.tbl-inner\{([^}]*)\}", css)
        self.assertIsNotNone(wifi_inner, "Expected #v-wifi .tbl-inner rule in deck/index.html")
        self.assertRegex(wifi_inner.group(1), r"min-width:\d+(?:\.\d+)?rem")
        self.assertNotIn("min-width:720px", wifi_inner.group(1))

        for cls in ("rt", "ri", "rf", "rs", "rd", "ro", "rc"):
            m = re.search(rf"(?:^|\n)\.row \.{cls}\{{([^}}]*)\}}", css)
            self.assertIsNotNone(m, f"Expected .row .{cls} rule in deck/index.html")
            body = m.group(1)
            self.assertNotRegex(body, r"width:\d+(?:\.\d+)?px", f"Fixed px width found on .row .{cls}: {body}")
            self.assertRegex(body, r"flex:\d+\s+\d+\s+\d+(?:\.\d+)?rem", f"Expected rem flex basis on .row .{cls}: {body}")
            self.assertRegex(body, r"min-width:\d+(?:\.\d+)?rem", f"Expected rem min-width on .row .{cls}: {body}")

        for cls in ("sigwrap", "sigv", "spkg"):
            m = re.search(rf"(?:^|\n)\.{cls}\{{([^}}]*)\}}", css)
            self.assertIsNotNone(m, f"Expected .{cls} rule in deck/index.html")
            body = m.group(1)
            self.assertRegex(body, r"width:\d+(?:\.\d+)?rem", f"Expected rem width on .{cls}: {body}")
            self.assertRegex(body, r"flex:0 0 \d+(?:\.\d+)?rem", f"Expected rem flex basis on .{cls}: {body}")

    def test_overlay_header_and_kv_value_wrapping_rules(self):
        css = self._read_index_style()

        ovh_rule = re.search(r"(?:^|\n)\.ovh\{([^}]*)\}", css)
        self.assertIsNotNone(ovh_rule, "Expected .ovh CSS rule in deck/index.html")
        ovh_body = ovh_rule.group(1)
        self.assertIn("flex-wrap:wrap", ovh_body)
        self.assertIn("align-items:flex-start", ovh_body)

        ovh_first = re.search(r"(?:^|\n)\.ovh\s*>\s*:first-child\{([^}]*)\}", css)
        self.assertIsNotNone(ovh_first, "Expected .ovh > :first-child CSS rule in deck/index.html")
        ovh_first_body = ovh_first.group(1)
        for prop in (
            "flex:1 1 0",
            "min-width:0",
            "max-width:100%",
            "margin-right:12px",
            "overflow-wrap:break-word",
            "word-wrap:break-word",
            "word-break:break-word",
            "line-height:1.35",
        ):
            self.assertIn(prop, ovh_first_body, f"Missing {prop} in .ovh > :first-child: {ovh_first_body}")

        x_rule = re.search(r"(?:^|\n)\.x\{([^}]*)\}", css)
        self.assertIsNotNone(x_rule, "Expected .x CSS rule in deck/index.html")
        x_body = x_rule.group(1)
        for prop in ("flex:0 0 auto", "flex-shrink:0", "white-space:nowrap", "margin-left:auto"):
            self.assertIn(prop, x_body, f"Missing {prop} in .x: {x_body}")

        kv_k_rule = re.search(r"(?:^|\n)\.kv \.k\{([^}]*)\}", css)
        self.assertIsNotNone(kv_k_rule, "Expected .kv .k CSS rule in deck/index.html")
        kv_k_body = kv_k_rule.group(1)
        for prop in (
            "min-width:0",
            "max-width:100%",
            "overflow-wrap:break-word",
            "word-wrap:break-word",
            "word-break:break-word",
        ):
            self.assertIn(prop, kv_k_body, f"Missing {prop} in .kv .k: {kv_k_body}")

        kv_v_rule = re.search(r"(?:^|\n)\.kv \.v\{([^}]*)\}", css)
        self.assertIsNotNone(kv_v_rule, "Expected .kv .v CSS rule in deck/index.html")
        kv_v_body = kv_v_rule.group(1)
        for prop in (
            "min-width:0",
            "max-width:100%",
            "overflow-wrap:break-word",
            "word-wrap:break-word",
            "word-break:break-word",
        ):
            self.assertIn(prop, kv_v_body, f"Missing {prop} in .kv .v: {kv_v_body}")

        # Chrome 56-safe properties only: no gap, grid, overflow-wrap:anywhere, inset, aspect-ratio, or min/max/clamp()
        for name, body in (
            (".ovh", ovh_body),
            (".ovh > :first-child", ovh_first_body),
            (".x", x_body),
            (".kv .k", kv_k_body),
            (".kv .v", kv_v_body),
        ):
            self.assertIsNone(re.search(r"(?:^|;)\s*(?:row-|column-)?gap\s*:", body), f"Found CSS gap in {name}: {body}")
            self.assertIsNone(re.search(r"display\s*:\s*(?:inline-)?grid\b", body), f"Found CSS grid in {name}: {body}")
            self.assertNotIn("overflow-wrap:anywhere", body, f"Found overflow-wrap:anywhere in {name}: {body}")
            self.assertIsNone(re.search(r"(?:^|;)\s*inset\s*:", body), f"Found CSS inset in {name}: {body}")
            self.assertIsNone(re.search(r"(?:^|;)\s*aspect-ratio\s*:", body), f"Found aspect-ratio in {name}: {body}")
            self.assertIsNone(re.search(r"\b(?:min|max|clamp)\s*\(", body), f"Found min/max/clamp() in {name}: {body}")

    def test_command_palette_row_wrapping_rules(self):
        css = self._read_index_style()

        pr_rule = re.search(r"(?:^|\n)\.pr\{([^}]*)\}", css)
        self.assertIsNotNone(pr_rule, "Expected .pr CSS rule in deck/index.html")
        pr_body = pr_rule.group(1)
        self.assertIn("font-size:0.8125rem", pr_body)
        self.assertIn("white-space:normal", pr_body)
        self.assertIn("overflow-wrap:break-word", pr_body)
        self.assertIn("word-wrap:break-word", pr_body)
        self.assertIn("word-break:break-word", pr_body)
        self.assertIn("min-width:0", pr_body)
        self.assertIn("max-width:100%", pr_body)
        self.assertIn("box-sizing:border-box", pr_body)
        self.assertIn("line-height:1.4", pr_body)
        # Chrome 56-safe properties only
        self.assertNotIn("overflow-wrap:anywhere", pr_body)
        self.assertIsNone(re.search(r"(?:^|;)\s*(?:row-|column-)?gap\s*:", pr_body))
        self.assertIsNone(re.search(r"display\s*:\s*(?:inline-)?grid", pr_body))
        self.assertIsNone(re.search(r"\b(?:min|max|clamp)\(", pr_body))

        pall_rule = re.search(r"(?:^|\n)#palL\{([^}]*)\}", css)
        self.assertIsNotNone(pall_rule, "Expected #palL CSS rule in deck/index.html")
        self.assertIn("min-width:0", pall_rule.group(1))
        self.assertIn("max-width:100%", pall_rule.group(1))

        pr_inline_rule = re.search(r"(?:^|\n)\.pr b,\s*\.pr span\{([^}]*)\}", css)
        self.assertIsNotNone(pr_inline_rule, "Expected .pr b,.pr span CSS rule in deck/index.html")
        self.assertIn("min-width:0", pr_inline_rule.group(1))
        self.assertIn("max-width:100%", pr_inline_rule.group(1))

    def test_operator_roster_card_wrapping_rules(self):
        css = self._read_index_style()
        html = self._read_deck_file("index.html")

        roster_rule = re.search(r"(?:^|\n)#opRoster\{([^}]*)\}", css)
        self.assertIsNotNone(roster_rule, "Expected #opRoster CSS rule in deck/index.html")
        roster_body = roster_rule.group(1)
        for prop in ("display:flex", "flex-wrap:wrap", "min-width:0", "max-width:100%"):
            self.assertIn(prop, roster_body, f"Missing {prop} in #opRoster: {roster_body}")

        card_rule = re.search(r"(?:^|\n)\.op-card\{([^}]*)\}", css)
        self.assertIsNotNone(card_rule, "Expected .op-card CSS rule in deck/index.html")
        card_body = card_rule.group(1)
        for prop in ("display:flex", "min-width:0", "max-width:100%", "box-sizing:border-box"):
            self.assertIn(prop, card_body, f"Missing {prop} in .op-card: {card_body}")

        img_rule = re.search(r"(?:^|\n)\.op-card img\{([^}]*)\}", css)
        self.assertIsNotNone(img_rule, "Expected .op-card img CSS rule in deck/index.html")
        img_body = img_rule.group(1)
        self.assertIn("flex:0 0 auto", img_body, f"Missing flex:0 0 auto in .op-card img: {img_body}")
        self.assertIn("width:34px", img_body, f"Expected width:34px in .op-card img: {img_body}")

        label_rule = re.search(r"(?:^|\n)\.op-card \.oc-n\{([^}]*)\}", css)
        self.assertIsNotNone(label_rule, "Expected .op-card .oc-n CSS rule in deck/index.html")
        label_body = label_rule.group(1)
        for prop in (
            "flex:1 1 auto",
            "min-width:0",
            "max-width:100%",
            "font-size:0.6875rem",
            "line-height:1.35",
            "white-space:normal",
            "overflow-wrap:break-word",
            "word-wrap:break-word",
            "word-break:break-word",
        ):
            self.assertIn(prop, label_body, f"Missing {prop} in .op-card .oc-n: {label_body}")

        # Chrome 56-safe properties only: no gap, grid, inset, aspect-ratio, overflow-wrap:anywhere, or min/max/clamp()
        for name, body in (
            ("#opRoster", roster_body),
            (".op-card", card_body),
            (".op-card img", img_body),
            (".op-card .oc-n", label_body),
        ):
            self.assertIsNone(re.search(r"(?:^|;)\s*(?:row-|column-)?gap\s*:", body), f"Found CSS gap in {name}: {body}")
            self.assertIsNone(re.search(r"display\s*:\s*(?:inline-)?grid\b", body), f"Found CSS grid in {name}: {body}")
            self.assertIsNone(re.search(r"(?:^|;)\s*inset\s*:", body), f"Found CSS inset in {name}: {body}")
            self.assertIsNone(re.search(r"(?:^|;)\s*aspect-ratio\s*:", body), f"Found aspect-ratio in {name}: {body}")
            self.assertNotIn("overflow-wrap:anywhere", body, f"Found overflow-wrap:anywhere in {name}: {body}")
            self.assertIsNone(re.search(r"\b(?:min|max|clamp)\s*\(", body), f"Found min/max/clamp() in {name}: {body}")

        # renderRoster() must emit .oc-n and not the unstyled .op-cn class
        render_roster_match = re.search(r"function renderRoster\(\)\{.*?\n \}", html, re.DOTALL)
        self.assertIsNotNone(render_roster_match, "Expected renderRoster() in deck/index.html")
        render_roster_src = render_roster_match.group(0)
        self.assertIn('class="oc-n"', render_roster_src)
        self.assertNotIn('class="op-cn"', render_roster_src)

    def test_forensics_export_header_wrapping_rules(self):
        css = self._read_index_style()

        base_h2 = re.search(r"(?:^|\n)\.h2\{([^}]*)\}", css)
        self.assertIsNotNone(base_h2, "Expected base .h2 CSS rule in deck/index.html")
        self.assertIn("display:flex", base_h2.group(1))

        export_h2 = re.search(r"(?:^|\n)#exportsList \.card \.h2\{([^}]*)\}", css)
        self.assertIsNotNone(export_h2, "Expected #exportsList .card .h2 CSS rule in deck/index.html")
        body = export_h2.group(1)
        for prop in (
            "display:block",
            "min-width:0",
            "max-width:100%",
            "white-space:normal",
            "line-height:1.35",
            "overflow-wrap:break-word",
            "word-wrap:break-word",
            "word-break:break-word",
        ):
            self.assertIn(prop, body, f"Missing {prop} in #exportsList .card .h2: {body}")

        # Chrome 56-safe properties only: no overflow-wrap:anywhere, gap, grid, inset, aspect-ratio, or min/max/clamp()
        self.assertNotIn("overflow-wrap:anywhere", body, f"Found overflow-wrap:anywhere in #exportsList .card .h2: {body}")
        self.assertIsNone(re.search(r"(?:^|;)\s*(?:row-|column-)?gap\s*:", body), f"Found CSS gap in #exportsList .card .h2: {body}")
        self.assertIsNone(re.search(r"display\s*:\s*(?:inline-)?grid\b", body), f"Found CSS grid in #exportsList .card .h2: {body}")
        self.assertIsNone(re.search(r"(?:^|;)\s*inset\s*:", body), f"Found CSS inset in #exportsList .card .h2: {body}")
        self.assertIsNone(re.search(r"(?:^|;)\s*aspect-ratio\s*:", body), f"Found aspect-ratio in #exportsList .card .h2: {body}")
        self.assertIsNone(re.search(r"\b(?:min|max|clamp)\s*\(", body), f"Found min/max/clamp() in #exportsList .card .h2: {body}")

    def test_section_heading_metadata_wrapping_rules(self):
        css = self._read_index_style()

        base_h2 = re.search(r"(?:^|\n)\.h2\{([^}]*)\}", css)
        self.assertIsNotNone(base_h2, "Expected base .h2 CSS rule in deck/index.html")
        base_h2_body = base_h2.group(1)
        for prop in (
            "display:flex",
            "flex-wrap:wrap",
            "align-items:center",
            "min-width:0",
            "max-width:100%",
        ):
            self.assertIn(prop, base_h2_body, f"Missing {prop} in base .h2: {base_h2_body}")

        base_h2_r = re.search(r"(?:^|\n)\.h2 \.r\{([^}]*)\}", css)
        self.assertIsNotNone(base_h2_r, "Expected base .h2 .r CSS rule in deck/index.html")
        base_h2_r_body = base_h2_r.group(1)
        for prop in (
            "flex:0 1 auto",
            "min-width:0",
            "max-width:calc(100% - 10px)",
            "white-space:normal",
            "overflow-wrap:break-word",
            "word-wrap:break-word",
            "word-break:break-word",
        ):
            self.assertIn(prop, base_h2_r_body, f"Missing {prop} in base .h2 .r: {base_h2_r_body}")

        mobile_block_match = re.search(r"@media\s*\(max-width:\s*767px\)\s*\{(.*?)\n\}", css, re.DOTALL)
        self.assertIsNotNone(mobile_block_match, "Expected @media (max-width:767px) block in deck/index.html")
        mobile_css = mobile_block_match.group(1)
        mobile_h2_r = re.search(r"\.h2 \.r\{([^}]*)\}", mobile_css)
        self.assertIsNotNone(mobile_h2_r, "Expected .h2 .r inside @media (max-width:767px)")
        mobile_h2_r_body = mobile_h2_r.group(1)
        for prop in (
            "margin-left:0",
            "margin-top:2px",
            "width:100%",
            "max-width:100%",
        ):
            self.assertIn(prop, mobile_h2_r_body, f"Missing {prop} in mobile .h2 .r: {mobile_h2_r_body}")

        # Chrome 56-safe properties only across all three rules
        for name, body in (
            (".h2", base_h2_body),
            (".h2 .r", base_h2_r_body),
            ("@media (max-width:767px) .h2 .r", mobile_h2_r_body),
        ):
            self.assertNotIn("overflow-wrap:anywhere", body, f"Found overflow-wrap:anywhere in {name}: {body}")
            self.assertIsNone(re.search(r"(?:^|;)\s*(?:row-|column-)?gap\s*:", body), f"Found CSS gap in {name}: {body}")
            self.assertIsNone(re.search(r"display\s*:\s*(?:inline-)?grid\b", body), f"Found CSS grid in {name}: {body}")
            self.assertIsNone(re.search(r"(?:^|;)\s*inset\s*:", body), f"Found CSS inset in {name}: {body}")
            self.assertIsNone(re.search(r"(?:^|;)\s*aspect-ratio\s*:", body), f"Found aspect-ratio in {name}: {body}")
            self.assertIsNone(re.search(r"\b(?:min|max|clamp)\s*\(", body), f"Found min/max/clamp() in {name}: {body}")

    def test_amap_sheet_slider_flex_wrapping_rules(self):
        css = self._read_amap_style()

        bar_rule = re.search(r"\.amap \.bar\{([^}]*)\}", css, re.DOTALL)
        cap_rule = re.search(r"\.amap \.bar \.cap\{([^}]*)\}", css, re.DOTALL)
        pct_rule = re.search(r"\.amap \.bar \.pct\{([^}]*)\}", css, re.DOTALL)
        self.assertIsNotNone(bar_rule, "Expected .amap .bar CSS rule in deck/amap_es56.js")
        self.assertIsNotNone(cap_rule, "Expected .amap .bar .cap CSS rule in deck/amap_es56.js")
        self.assertIsNotNone(pct_rule, "Expected .amap .bar .pct CSS rule in deck/amap_es56.js")

        bar_body = bar_rule.group(1)
        cap_body = cap_rule.group(1)
        pct_body = pct_rule.group(1)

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
            self.assertIn(prop, bar_body, f"Missing {prop} in .amap .bar: {bar_body}")

        for prop in (
            "position:relative",
            "flex:0 1 auto",
            "min-width:0",
            "max-width:100%",
            "margin:2px 8px 2px 0",
            "white-space:normal",
            "word-wrap:break-word",
            "overflow-wrap:break-word",
            "z-index:2",
            "pointer-events:none",
            "background:#05070B",
        ):
            self.assertIn(prop, cap_body, f"Missing {prop} in .amap .bar .cap: {cap_body}")
        self.assertNotIn("position:absolute", cap_body)

        for prop in (
            "position:relative",
            "flex:0 0 auto",
            "margin:2px 0 2px auto",
            "white-space:nowrap",
            "z-index:2",
            "pointer-events:none",
            "background:#05070B",
        ):
            self.assertIn(prop, pct_body, f"Missing {prop} in .amap .bar .pct: {pct_body}")
        self.assertNotIn("position:absolute", pct_body)

        # Chrome 56-safe properties only: no gap, grid, inset, or min/max/clamp()
        for name, body in ((".amap .bar", bar_body), (".amap .bar .cap", cap_body), (".amap .bar .pct", pct_body)):
            self.assertIsNone(re.search(r"(?<![a-zA-Z-])gap\s*:", body), f"Found CSS gap in {name}: {body}")
            self.assertIsNone(re.search(r"display\s*:\s*(?:inline-)?grid\b", body), f"Found CSS grid in {name}: {body}")
            self.assertIsNone(re.search(r"\binset\s*:", body), f"Found CSS inset in {name}: {body}")
            self.assertIsNone(re.search(r"\b(?:min|max|clamp)\s*\(", body), f"Found min/max/clamp() in {name}: {body}")

    def test_amap_lamp_label_layout_es5_and_css_compliance(self):
        src = self._read_deck_file("amap_es56.js")
        css = self._read_amap_style()

        lbl_rule = re.search(r"\.amap \.lbl\{([^}]*)\}", css, re.DOTALL)
        self.assertIsNotNone(lbl_rule, "Expected .amap .lbl CSS rule in deck/amap_es56.js")
        self.assertIn("font-size:0.6875rem", lbl_rule.group(1))
        self.assertIn(".amap g.lamp:hover .lbl,.amap g.lamp.sel .lbl,.amap.edit .lbl{opacity:1}", css)

        # Verify layoutLampLabels() is wired into paintLamps(), _onResize, and _rootFontObserver
        self.assertIn("this.layoutLampLabels();", src)
        resize_block = re.search(r"_bindResize\(\)\s*\{.*?\n  \}\n", src, re.DOTALL)
        self.assertIsNotNone(resize_block, "Expected _bindResize() in deck/amap_es56.js")
        self.assertGreaterEqual(
            resize_block.group(0).count("self.layoutLampLabels();"),
            2,
            "Expected self.layoutLampLabels() in both _onResize and _rootFontObserver",
        )

        # Verify newly added lamp label layout helpers are strictly Chrome 56 ES5 compliant
        layout_block = re.search(
            r"  _lampLabelMaxWidth\(.*?\n  paintEntity\(e\) \{",
            src,
            re.DOTALL,
        )
        self.assertIsNotNone(layout_block, "Expected _lampLabelMaxWidth..layoutLampLabels block in deck/amap_es56.js")
        body = layout_block.group(0)
        for forbidden, label in (
            (r"\blet\s+", "let"),
            (r"\bconst\s+", "const"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
            (r"\.\.\.", "spread/rest"),
            (r"Number\.isFinite", "Number.isFinite"),
        ):
            self.assertIsNone(
                re.search(forbidden, body),
                f"Found non-ES5 syntax ({label}) in lamp label layout helpers",
            )

    def test_auth_overlay_scroll_wrap_and_rem_scaling_rules(self):
        css = self._read_index_style()
        html = self._read_deck_file("index.html")

        ui_auth_input = re.search(r"(?:^|\n)\.ui-auth-input\{([^}]*)\}", css)
        self.assertIsNotNone(ui_auth_input, "Expected .ui-auth-input CSS rule in deck/index.html")
        ui_auth_body = ui_auth_input.group(1)
        for prop in ("font-size:0.8125rem", "box-sizing:border-box", "max-width:100%"):
            self.assertIn(prop, ui_auth_body, f"Missing {prop} in .ui-auth-input: {ui_auth_body}")

        field_err = re.search(r"(?:^|\n)\.field-err\{([^}]*)\}", css)
        self.assertIsNotNone(field_err, "Expected .field-err CSS rule in deck/index.html")
        field_err_body = field_err.group(1)
        for prop in (
            "max-width:100%",
            "white-space:normal",
            "overflow-wrap:break-word",
            "word-wrap:break-word",
            "word-break:break-word",
        ):
            self.assertIn(prop, field_err_body, f"Missing {prop} in .field-err: {field_err_body}")

        prompt_match = re.search(r"window\.showDeckAuthPrompt=function\(reasonMsg\)\{.*?document\.body\.appendChild\(ov\);", html, re.DOTALL)
        self.assertIsNotNone(prompt_match, "Expected window.showDeckAuthPrompt in deck/index.html")
        prompt_src = prompt_match.group(0)

        css_text_match = re.search(r'ov\.style\.cssText="([^"]+)"', prompt_src)
        self.assertIsNotNone(css_text_match, "Expected ov.style.cssText in window.showDeckAuthPrompt")
        ov_css = css_text_match.group(1)
        for prop in (
            "position:fixed",
            "top:0",
            "right:0",
            "bottom:0",
            "left:0",
            "display:flex",
            "align-items:flex-start",
            "justify-content:center",
            "overflow-x:hidden",
            "overflow-y:auto",
            "padding:16px",
            "box-sizing:border-box",
        ):
            self.assertIn(prop, ov_css, f"Missing {prop} in #deckAuthOverlay cssText: {ov_css}")
        self.assertNotIn("align-items:center", ov_css)

        card_match = re.search(r'<div style="([^"]+)">\'\+\s*\n\s*\'<div(?:\s+id="deckAuthTitle")?\s+style="([^"]+)">GHOST DECK // AUTH REQUIRED</div>', prompt_src)
        self.assertIsNotNone(card_match, "Expected auth card and heading styles in window.showDeckAuthPrompt")
        card_css, heading_css = card_match.group(1), card_match.group(2)
        for prop in ("margin:auto", "flex:0 0 auto", "min-width:0", "max-width:100%", "box-sizing:border-box"):
            self.assertIn(prop, card_css, f"Missing {prop} in auth card style: {card_css}")
        for prop in ("max-width:100%", "white-space:normal", "overflow-wrap:break-word", "word-wrap:break-word", "word-break:break-word"):
            self.assertIn(prop, heading_css, f"Missing {prop} in auth heading style: {heading_css}")

        label_match = re.search(r'<label for="deckAuthInput" style="([^"]+)">', prompt_src)
        self.assertIsNotNone(label_match, "Expected <label for=\"deckAuthInput\"> in window.showDeckAuthPrompt")
        label_css = label_match.group(1)
        for prop in ("max-width:100%", "white-space:normal", "overflow-wrap:break-word", "word-wrap:break-word", "word-break:break-word"):
            self.assertIn(prop, label_css, f"Missing {prop} in auth label style: {label_css}")

        btn_match = re.search(r'<button(?:\s+type="button")?\s+id="deckAuthBtn"(?:\s+type="button")?\s+style="([^"]+)">', prompt_src)
        self.assertIsNotNone(btn_match, "Expected #deckAuthBtn in window.showDeckAuthPrompt")
        btn_css = btn_match.group(1)
        for prop in (
            "font-size:0.8125rem",
            "line-height:1.3",
            "box-sizing:border-box",
            "max-width:100%",
            "white-space:normal",
            "overflow-wrap:break-word",
            "word-wrap:break-word",
        ):
            self.assertIn(prop, btn_css, f"Missing {prop} in #deckAuthBtn style: {btn_css}")

        # Chrome 56-safe properties only: no gap, grid, inset, aspect-ratio, overflow-wrap:anywhere, min/max/clamp(), or :focus-visible
        for name, body in (
            (".ui-auth-input", ui_auth_body),
            (".field-err", field_err_body),
            ("#deckAuthOverlay", ov_css),
            ("auth card", card_css),
            ("auth heading", heading_css),
            ("auth label", label_css),
            ("#deckAuthBtn", btn_css),
        ):
            self.assertIsNone(re.search(r"(?:^|;)\s*(?:row-|column-)?gap\s*:", body), f"Found CSS gap in {name}: {body}")
            self.assertIsNone(re.search(r"display\s*:\s*(?:inline-)?grid\b", body), f"Found CSS grid in {name}: {body}")
            self.assertIsNone(re.search(r"(?:^|;)\s*inset\s*:", body), f"Found CSS inset in {name}: {body}")
            self.assertIsNone(re.search(r"(?:^|;)\s*aspect-ratio\s*:", body), f"Found aspect-ratio in {name}: {body}")
            self.assertNotIn("overflow-wrap:anywhere", body, f"Found overflow-wrap:anywhere in {name}: {body}")
            self.assertIsNone(re.search(r"\b(?:min|max|clamp)\s*\(", body), f"Found min/max/clamp() in {name}: {body}")
            self.assertNotIn(":focus-visible", body, f"Found :focus-visible in {name}: {body}")


@unittest.skipUnless(sync_playwright is not None, "playwright is not installed")
class TestRemTextResizeAndReflowBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_rem_audit_")
        cls.token_file = os.path.join(cls.tmpdir, "ha_token")
        with open(cls.token_file, "w", encoding="utf-8") as fh:
            fh.write("TEST_HA_TOKEN\n")

        cls.orig_token_file = deck_server.HA_TOKEN_FILE
        cls.orig_ha_url = deck_server.HA_URL
        cls.orig_auth_token = deck_server.AUTH_TOKEN
        cls.orig_kiosk_token = os.environ.get("DECK_KIOSK_TOKEN")
        os.environ.pop("DECK_KIOSK_TOKEN", None)

        cls.deck_token = "test-deck-token-rem-resize"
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
        launch_kwargs = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
        if os.path.exists("/usr/bin/google-chrome"):
            launch_kwargs["executable_path"] = "/usr/bin/google-chrome"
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

    def _open_deck(self, width, height):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
        # Prevent unmocked FIELD SQLite endpoints (which return HTTP 200 empty
        # payloads when rf.db is absent) from overwriting test-seeded INS/HISTS/META.
        page.route("**/api/insights*", lambda route: route.abort())
        page.route("**/api/hists*", lambda route: route.abort())
        page.route("**/api/meta*", lambda route: route.abort())
        page.goto(f"{self.base_url}/?deck_token={self.deck_token}", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_selector("#main", timeout=10000)
        page.evaluate(
            """() => {
                var bz = document.getElementById('bootz');
                if (bz && bz.parentNode) bz.parentNode.removeChild(bz);
            }"""
        )
        page.wait_for_timeout(120)
        return ctx, page

    def _open_map(self, width, height):
        ctx = self.browser.new_context(viewport={"width": width, "height": height})
        page = ctx.new_page()
        page.route("**/favicon.ico", lambda route: route.fulfill(status=204, body=""))
        page.goto(f"{self.base_url}/map/?deck_token={self.deck_token}&layout=reset", wait_until="domcontentloaded", timeout=15000)
        page.wait_for_function("() => Boolean(window.amap && window.amap.core)")
        page.wait_for_selector(".amap header #bHome")
        return ctx, page

    def test_deck_12_elements_scale_2x_and_preserve_16px_baseline(self):
        ctx, page = self._open_deck(1280, 800)
        try:
            selectors = [
                ("body", 14.0),
                ("#word", 17.0),
                ("#sub", 10.0),
                ("#keysBtn", 10.0),
                ("#clock", 19.0),
                ("#date", 9.0),
                ("#tabs .tab .nav-num", 10.0),
                ("#tabs .tab .nav-lbl", 10.0),
                ("#scopeHead .sc-title", 10.0),
                ("#narr", 12.0),
                (".pan-hd", 10.0),
                ("#foot", 10.0),
                ("#repB", 12.0),
                ("#opGenStat", 11.0),
                ("#sceneRow span.dim", 11.0),
            ]
            # 100% (16px root)
            base_sizes = page.evaluate(
                """(sels) => sels.map(s => {
                    const el = document.querySelector(s);
                    return el ? parseFloat(getComputedStyle(el).fontSize) : null;
                })""",
                [s for s, _ in selectors],
            )
            for (sel, expected), actual in zip(selectors, base_sizes):
                self.assertIsNotNone(actual, f"Missing element {sel}")
                self.assertAlmostEqual(actual, expected, delta=0.05, msg=f"16px baseline mismatch for {sel}")

            # 200% (32px root)
            page.evaluate("() => { document.documentElement.style.fontSize = '32px'; }")
            page.wait_for_timeout(80)
            scaled_sizes = page.evaluate(
                """(sels) => sels.map(s => {
                    const el = document.querySelector(s);
                    return el ? parseFloat(getComputedStyle(el).fontSize) : null;
                })""",
                [s for s, _ in selectors],
            )
            for (sel, expected), actual in zip(selectors, scaled_sizes):
                self.assertAlmostEqual(actual, expected * 2.0, delta=0.1, msg=f"32px 2x scaling failed for {sel}")
        finally:
            ctx.close()

    def test_amap_11_elements_scale_2x_and_preserve_16px_baseline(self):
        ctx, page = self._open_map(1280, 800)
        try:
            # Open light sheet so sheet controls exist in DOM
            page.evaluate("() => window.amap.core.openLightSheet('light.living_room_lr1')")
            page.wait_for_selector("#sheet.show .bar")
            selectors = [
                (".amap header", 13.0),
                (".amap .brand", 11.0),
                (".amap .chips", 13.0),
                (".amap .chips .clk", 32.0),
                ("#bHermes", 12.5),
                (".amap button.scene", 12.5),
                ("#bAllOff", 11.5),
                (".amap aside h2", 10.0),
                (".amap #hint", 10.5),
                (".amap #sheet .hd b", 15.0),
                (".amap .bar .pct", 20.0),
                ("#connState", 11.0),
                ("#jsonIn", 11.0),
                ("#barH .pct", 15.0),
                ("#barS .pct", 15.0),
            ]
            base_sizes = page.evaluate(
                """(sels) => sels.map(s => {
                    const el = document.querySelector(s);
                    return el ? parseFloat(getComputedStyle(el).fontSize) : null;
                })""",
                [s for s, _ in selectors],
            )
            for (sel, expected), actual in zip(selectors, base_sizes):
                self.assertIsNotNone(actual, f"Missing AMap element {sel}")
                self.assertAlmostEqual(actual, expected, delta=0.05, msg=f"16px baseline mismatch for {sel}")

            page.evaluate("() => { document.documentElement.style.fontSize = '32px'; }")
            page.wait_for_timeout(80)
            scaled_sizes = page.evaluate(
                """(sels) => sels.map(s => {
                    const el = document.querySelector(s);
                    return el ? parseFloat(getComputedStyle(el).fontSize) : null;
                })""",
                [s for s, _ in selectors],
            )
            for (sel, expected), actual in zip(selectors, scaled_sizes):
                self.assertAlmostEqual(actual, expected * 2.0, delta=0.1, msg=f"32px 2x scaling failed for {sel}")

            # Verify #barH and #barS expand with rem min-height without clipping .pct at 200% scale
            bar_metrics = page.evaluate(
                """() => ['#barH', '#barS'].map(sel => {
                    const bar = document.querySelector(sel);
                    const pct = bar ? bar.querySelector('.pct') : null;
                    if (!bar || !pct) return null;
                    const br = bar.getBoundingClientRect();
                    const pr = pct.getBoundingClientRect();
                    return { sel, barH: br.height, pctH: pr.height, topOk: pr.top >= br.top - 1, botOk: pr.bottom <= br.bottom + 1 };
                })"""
            )
            for bm in bar_metrics:
                self.assertIsNotNone(bm)
                self.assertTrue(bm["topOk"] and bm["botOk"], f"Slider .pct clipped at 200% scale: {bm}")

            # Open room sheet and verify lamp footer scales 1.0x at 16px and 2.0x at 32px
            page.evaluate("() => window.amap.core.openRoomSheet(window.amap.core.L.rooms[0].id)")
            page.wait_for_selector("#sheet.show #barR")
            room_footer_32 = page.evaluate(
                "() => parseFloat(getComputedStyle(document.querySelector('#sheet > div:last-child')).fontSize)"
            )
            self.assertAlmostEqual(room_footer_32, 21.0, delta=0.1, msg="32px 2x scaling failed for openRoomSheet footer")
            page.evaluate("() => { document.documentElement.style.fontSize = '16px'; }")
            page.wait_for_timeout(80)
            room_footer_16 = page.evaluate(
                "() => parseFloat(getComputedStyle(document.querySelector('#sheet > div:last-child')).fontSize)"
            )
            self.assertAlmostEqual(room_footer_16, 10.5, delta=0.05, msg="16px baseline mismatch for openRoomSheet footer")
        finally:
            ctx.close()

    def test_presence_view_zero_horizontal_overflow_at_320px(self):
        ctx, page = self._open_deck(320, 568)
        try:
            page.evaluate(
                """() => {
                    var tab = document.querySelector('#tabs .tab[data-v="pres"]');
                    if (tab) tab.click();
                    if (typeof A11Y !== 'undefined' && A11Y.renderPresLegend) A11Y.renderPresLegend();
                }"""
            )
            page.wait_for_timeout(120)

            for root_px in ("16px", "32px"):
                with self.subTest(root_font_size=root_px):
                    page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                    page.wait_for_timeout(80)
                    m = page.evaluate(
                        """() => {
                            var vp = document.getElementById('v-pres');
                            var leg = document.getElementById('presLegend');
                            var items = Array.from(leg.querySelectorAll('.fk-item')).map(el => {
                                var r = el.getBoundingClientRect();
                                return { text: el.textContent.trim(), width: r.width, right: r.right, height: r.height };
                            });
                            return {
                                vw: window.innerWidth,
                                docScrollW: document.documentElement.scrollWidth,
                                vpClientW: vp.clientWidth,
                                vpScrollW: vp.scrollWidth,
                                legRight: leg.getBoundingClientRect().right,
                                legScrollW: leg.scrollWidth,
                                legClientW: leg.clientWidth,
                                items: items,
                            };
                        }"""
                    )
                    self.assertLessEqual(m["vpScrollW"], m["vpClientW"], f"#v-pres overflowed at {root_px}: {m}")
                    self.assertLessEqual(m["docScrollW"], 320.5, f"Document overflowed at {root_px}: {m}")
                    self.assertLessEqual(m["legRight"], 320.5, f"#presLegend clipped right at {root_px}: {m}")
                    self.assertGreater(len(m["items"]), 0, "Expected #presLegend items to be rendered")
                    for item in m["items"]:
                        self.assertLessEqual(item["right"], 320.5, f"Legend item overflowed 320px at {root_px}: {item}")
        finally:
            ctx.close()

    def test_presence_now_chips_wrap_without_overflow_and_open_drawer(self):
        long_ssid = "UltraLongUnbrokenEnterpriseWirelessSSIDName_01_5GHz_Secure"
        short_ssid = "Studio_5G"
        long_key = "w:aa:bb:cc:dd:ee:91"
        short_key = "w:aa:bb:cc:dd:ee:92"
        viewports = (
            (320, 568),
            (360, 640),
            (600, 960),
        )
        for vw, vh in viewports:
            ctx, page = self._open_deck(vw, vh)
            try:
                page.route(
                    "**/api/contact*",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(
                            {
                                "key": long_key,
                                "facts": {
                                    "ssid": long_ssid,
                                    "bssid": "aa:bb:cc:dd:ee:91",
                                    "mhz": 5180,
                                    "chan": 36,
                                    "rssi": -49,
                                    "cipher": "WPA3-SAE",
                                },
                                "watch": False,
                                "note": "",
                                "active_days_7d": 1,
                                "hist": [],
                            }
                        ),
                    ),
                )
                page.evaluate(
                    """(cfg) => {
                        if (typeof pauseLiveLink === 'function') pauseLiveLink();
                        var tab = document.querySelector('#tabs .tab[data-v="pres"]');
                        if (tab) tab.click();
                        INS = {
                            contacts: {}
                        };
                        INS.contacts[cfg.longKey] = {
                            label: cfg.longSsid,
                            last_ago: 12,
                            dwell_h: 2.5,
                            slope: 0.0,
                            close: -49,
                            hours: [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 3]
                        };
                        INS.contacts[cfg.shortKey] = {
                            label: cfg.shortSsid,
                            last_ago: 20,
                            dwell_h: 1.0,
                            slope: 0.0,
                            close: -62,
                            hours: [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2]
                        };
                        if (typeof loadPres === 'function') loadPres();
                    }""",
                    {
                        "longKey": long_key,
                        "longSsid": long_ssid,
                        "shortKey": short_key,
                        "shortSsid": short_ssid,
                    },
                )
                page.wait_for_function("() => document.querySelectorAll('#presNow .chip').length === 2")

                for root_px in ("16px", "32px"):
                    with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px):
                        page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                        page.wait_for_timeout(80)
                        m = page.evaluate(
                            """() => {
                                var main = document.getElementById('main');
                                var vp = document.getElementById('v-pres');
                                var pn = document.getElementById('presNow');
                                var mainR = main.getBoundingClientRect();
                                var pnR = pn.getBoundingClientRect();
                                var chips = Array.from(pn.querySelectorAll('.chip')).map(function(el) {
                                    var r = el.getBoundingClientRect();
                                    return {
                                        text: el.textContent.trim(),
                                        dataK: el.getAttribute('data-k') || '',
                                        left: r.left,
                                        right: r.right,
                                        width: r.width,
                                        height: r.height,
                                        scrollW: el.scrollWidth,
                                        clientW: el.clientWidth
                                    };
                                });
                                return {
                                    vw: window.innerWidth,
                                    docScrollW: document.documentElement.scrollWidth,
                                    vpClientW: vp.clientWidth,
                                    vpScrollW: vp.scrollWidth,
                                    pnClientW: pn.clientWidth,
                                    pnScrollW: pn.scrollWidth,
                                    pnRect: { left: pnR.left, right: pnR.right },
                                    mainRect: { left: mainR.left, right: mainR.right },
                                    chips: chips
                                };
                            }"""
                        )

                        self.assertLessEqual(
                            m["vpScrollW"],
                            m["vpClientW"],
                            f"#v-pres overflowed horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["pnScrollW"],
                            m["pnClientW"],
                            f"#presNow overflowed horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["docScrollW"],
                            vw + 0.5,
                            f"Document overflowed horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertEqual(len(m["chips"]), 2, f"Expected 2 #presNow chips: {m}")
                        for chip in m["chips"]:
                            self.assertGreaterEqual(
                                chip["left"],
                                m["pnRect"]["left"] - 1.0,
                                f"Chip left outside #presNow at {vw}x{vh} @ {root_px}: {chip} vs {m['pnRect']}",
                            )
                            self.assertLessEqual(
                                chip["right"],
                                m["pnRect"]["right"] + 1.0,
                                f"Chip right outside #presNow at {vw}x{vh} @ {root_px}: {chip} vs {m['pnRect']}",
                            )
                            self.assertGreaterEqual(
                                chip["left"],
                                m["mainRect"]["left"] - 1.0,
                                f"Chip left outside #main at {vw}x{vh} @ {root_px}: {chip} vs {m['mainRect']}",
                            )
                            self.assertLessEqual(
                                chip["right"],
                                m["mainRect"]["right"] + 1.0,
                                f"Chip right outside #main at {vw}x{vh} @ {root_px}: {chip} vs {m['mainRect']}",
                            )
                            self.assertLessEqual(
                                chip["scrollW"],
                                chip["clientW"] + 1,
                                f"Chip text overflowed chip box at {vw}x{vh} @ {root_px}: {chip}",
                            )

                        # Clicking a wrapped chip must open #drawer
                        target_chip = page.locator("#presNow .chip", has_text=long_ssid).first
                        target_chip.click()
                        page.wait_for_selector("#drawer", state="visible", timeout=5000)
                        drawer_state = page.evaluate(
                            """() => ({
                                display: getComputedStyle(document.getElementById('drawer')).display,
                                title: (document.getElementById('dwT') || {}).textContent || ''
                            })"""
                        )
                        self.assertNotEqual(drawer_state["display"], "none")
                        self.assertIn(long_ssid.upper(), drawer_state["title"])
                        page.evaluate(
                            "() => { if (typeof closeDrawer === 'function') closeDrawer(); else document.getElementById('drawer').style.display = 'none'; }"
                        )
                        page.wait_for_timeout(40)
            finally:
                ctx.close()

    def test_presence_grid_cells_scale_without_clipping_at_100_and_200_percent(self):
        ctx, page = self._open_deck(960, 600)
        try:
            page.evaluate(
                """() => {
                    var tab = document.querySelector('#tabs .tab[data-v="pres"]');
                    if (tab) tab.click();
                    INS = {
                        contacts: {
                            "w:aa:bb:cc:dd:ee:01": {
                                label: "CORP_GUEST_WIFI_NORTH_TOWER_5GHZ",
                                last_ago: 5,
                                dwell_h: 12.0,
                                slope: 0.1,
                                close: -52,
                                hours: [0, 1, 5, 9, 10, 42, 99, 100, 250, 0, 0, 3, 18, 75, 120, 0, 2, 7, 14, 55, 88, 101, 0, 6]
                            },
                            "b:11:22:33:44:55:66": {
                                label: "XFINITY_MESH_SECTOR_7_5G",
                                last_ago: 45,
                                dwell_h: 4.5,
                                slope: -0.2,
                                close: -68,
                                hours: [0, 0, 0, 0, 0, 1, 0, 0, 12, 0, 0, 0, 0, 150, 0, 0, 0, 0, 8, 0, 0, 0, 0, 99]
                            }
                        }
                    };
                    if (typeof loadPres === 'function') loadPres();
                }"""
            )
            page.wait_for_function("() => document.querySelectorAll('#presGrid .prow').length === 2")

            for root_px, expected_w in (("16px", 26.0), ("32px", 52.0)):
                with self.subTest(root_font_size=root_px):
                    page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                    page.wait_for_timeout(80)
                    m = page.evaluate(
                        """() => {
                            var vw = window.innerWidth;
                            var docScrollW = document.documentElement.scrollWidth;
                            var rows = Array.from(document.querySelectorAll('#presGrid .prow'));
                            var rowStats = [];
                            var clipped = [];
                            var plClipped = [];
                            var plTitles = [];
                            var labelsSeen = [];
                            for (var i = 0; i < rows.length; i++) {
                                var pl = rows[i].querySelector('.pl');
                                if (pl) {
                                    var plText = (pl.textContent || '').trim();
                                    var plTitle = pl.getAttribute('title') || '';
                                    plTitles.push({ text: plText, title: plTitle });
                                    if (pl.scrollWidth > pl.clientWidth + 0.5) {
                                        plClipped.push({
                                            row: i,
                                            text: plText,
                                            clientW: pl.clientWidth,
                                            scrollW: pl.scrollWidth,
                                        });
                                    }
                                }
                                var cells = Array.from(rows[i].querySelectorAll('.ph i'));
                                var widths = cells.map(c => c.getBoundingClientRect().width);
                                rowStats.push({
                                    count: cells.length,
                                    minW: Math.min.apply(null, widths),
                                    maxW: Math.max.apply(null, widths),
                                });
                                for (var j = 0; j < cells.length; j++) {
                                    var cell = cells[j];
                                    var span = cell.querySelector('.ph-n');
                                    if (!span) continue;
                                    var txt = span.textContent.trim();
                                    labelsSeen.push(txt);
                                    var cs = getComputedStyle(cell);
                                    var bl = parseFloat(cs.borderLeftWidth) || 0;
                                    var br = parseFloat(cs.borderRightWidth) || 0;
                                    var bt = parseFloat(cs.borderTopWidth) || 0;
                                    var bb = parseFloat(cs.borderBottomWidth) || 0;
                                    var cr = cell.getBoundingClientRect();
                                    var sr = span.getBoundingClientRect();
                                    var horizClip = (
                                        cell.scrollWidth > cell.clientWidth + 0.5 ||
                                        sr.left < cr.left + bl - 0.5 ||
                                        sr.right > cr.right - br + 0.5
                                    );
                                    var vertClip = (
                                        cell.scrollHeight > cell.clientHeight + 0.5 ||
                                        sr.top < cr.top + bt - 0.5 ||
                                        sr.bottom > cr.bottom - bb + 0.5
                                    );
                                    if (horizClip || vertClip) {
                                        clipped.push({
                                            row: i,
                                            col: j,
                                            text: txt,
                                            clientW: cell.clientWidth,
                                            scrollW: cell.scrollWidth,
                                            clientH: cell.clientHeight,
                                            scrollH: cell.scrollHeight,
                                            cellRect: { left: cr.left, right: cr.right, top: cr.top, bottom: cr.bottom },
                                            spanRect: { left: sr.left, right: sr.right, top: sr.top, bottom: sr.bottom },
                                        });
                                    }
                                }
                            }
                            return {
                                vw: vw,
                                docScrollW: docScrollW,
                                rowStats: rowStats,
                                clipped: clipped,
                                plClipped: plClipped,
                                plTitles: plTitles,
                                labelsSeen: labelsSeen,
                            };
                        }"""
                    )
                    self.assertLessEqual(m["docScrollW"], m["vw"] + 0.5, f"Document overflow at {root_px}: {m}")
                    self.assertIn("1", m["labelsSeen"])
                    self.assertIn("42", m["labelsSeen"])
                    self.assertIn("99+", m["labelsSeen"])
                    self.assertEqual(m["clipped"], [], f"Clipped .ph-n labels at {root_px}: {m['clipped']}")
                    self.assertEqual(m["plClipped"], [], f"Clipped .prow .pl labels at {root_px}: {m['plClipped']}")
                    self.assertEqual(len(m["plTitles"]), 2)
                    for item in m["plTitles"]:
                        self.assertTrue(item["title"], f"Empty .pl title at {root_px}: {item}")
                        self.assertEqual(item["title"], item["text"], f"Mismatched .pl title at {root_px}: {item}")
                    self.assertEqual(
                        [item["title"] for item in m["plTitles"]],
                        ["CORP_GUEST_WIFI_NORTH_TOWER_5GHZ", "XFINITY_MESH_SECTOR_7_5G"],
                    )
                    self.assertEqual(len(m["rowStats"]), 2)
                    for idx, rs in enumerate(m["rowStats"]):
                        self.assertEqual(rs["count"], 24, f"Row {idx} expected 24 cells at {root_px}")
                        self.assertAlmostEqual(rs["minW"], expected_w, delta=0.5, msg=f"Row {idx} minW at {root_px}: {rs}")
                        self.assertAlmostEqual(rs["maxW"], expected_w, delta=0.5, msg=f"Row {idx} maxW at {root_px}: {rs}")
                        self.assertEqual(rs["minW"], rs["maxW"], f"Row {idx} non-uniform cell widths at {root_px}: {rs}")
        finally:
            ctx.close()

    def test_containers_expand_without_clipping_at_200_percent(self):
        deck_viewports = (
            (600, 960),
            (960, 600),
            (1280, 720),
            (1280, 800),
            (1440, 900),
            (1600, 900),
            (1920, 1080),
        )
        for vw, vh in deck_viewports:
            with self.subTest(app="deck", viewport=f"{vw}x{vh}"):
                ctx, page = self._open_deck(vw, vh)
                try:
                    page.evaluate("() => { document.documentElement.style.fontSize = '32px'; }")
                    page.wait_for_timeout(120)
                    m = page.evaluate(
                        """() => {
                            const check = (sel) => {
                                const el = document.querySelector(sel);
                                if (!el) return null;
                                const r = el.getBoundingClientRect();
                                return {
                                    sel,
                                    h: r.height,
                                    w: r.width,
                                    left: r.left,
                                    right: r.right,
                                    scrollH: el.scrollHeight,
                                    clientH: el.clientHeight,
                                    scrollW: el.scrollWidth,
                                    clientW: el.clientWidth,
                                    overflowY: getComputedStyle(el).overflowY,
                                };
                            };
                            const dock = document.getElementById('opDock');
                            const stage = document.getElementById('opStage');
                            const canvas = document.getElementById('opCanvas');
                            const bio = document.getElementById('opBio');
                            const bands = document.getElementById('opBands');
                            const src = document.getElementById('opSrc');

                            const dockRect = dock.getBoundingClientRect();
                            const dockCs = getComputedStyle(dock);
                            const dockInnerBottom = dockRect.bottom - parseFloat(dockCs.borderBottomWidth);

                            const stageRect = stage.getBoundingClientRect();
                            const stageCs = getComputedStyle(stage);
                            const stageInnerBottom = stageRect.bottom - parseFloat(stageCs.borderBottomWidth);

                            const canvasRect = canvas.getBoundingClientRect();
                            const canvasCs = getComputedStyle(canvas);
                            const canvasContentW = canvasRect.width - parseFloat(canvasCs.borderLeftWidth) - parseFloat(canvasCs.borderRightWidth);
                            const canvasContentH = canvasRect.height - parseFloat(canvasCs.borderTopWidth) - parseFloat(canvasCs.borderBottomWidth);

                            const bioCs = getComputedStyle(bio);
                            const bioRect = bio.getBoundingClientRect();
                            const bandsRect = bands.getBoundingClientRect();
                            const bandsOverflowX = Math.max(0, bands.scrollWidth - bands.clientWidth);

                            // Scroll #opBio to bottom to verify #opSrc is reachable within scroll bounds
                            bio.scrollTop = bio.scrollHeight;
                            const bioRectAfter = bio.getBoundingClientRect();
                            const srcRectAfter = src.getBoundingClientRect();
                            const srcOverflowX = Math.max(0, src.scrollWidth - src.clientWidth);

                            return {
                                docScrollW: document.documentElement.scrollWidth,
                                vw: window.innerWidth,
                                main: check('#main'),
                                top: check('#top'),
                                keysBtn: check('#keysBtn'),
                                tab: check('#tabs .tab'),
                                scopeHead: check('#scopeHead'),
                                scopeMeta: check('#scopeMeta'),
                                scopeKey: check('#scopeHead .sc-key'),
                                panHd: check('.pan-hd'),
                                foot: check('#foot'),
                                opDock: {
                                    dockInnerBottom,
                                    bioClipBottomPx: Math.max(0, bioRect.bottom - dockInnerBottom),
                                    bioOverflowY: bioCs.overflowY,
                                    bioScrollH: bio.scrollHeight,
                                    bioClientH: bio.clientHeight,
                                    bioScrollTopAfter: bio.scrollTop,
                                    bioHasScrollRegion: bio.classList.contains('scroll-region'),
                                    bioTabIndex: bio.getAttribute('tabindex'),
                                    bioRole: bio.getAttribute('role'),
                                    bioAriaLabel: bio.getAttribute('aria-label'),
                                    bandsOverflowX,
                                    bandsRightOverflowBioPx: Math.max(0, bandsRect.right - bioRect.right),
                                    srcOverflowX,
                                    srcRightOverflowBioPx: Math.max(0, srcRectAfter.right - bioRectAfter.right),
                                    srcClipBottomBioPx: Math.max(0, srcRectAfter.bottom - bioRectAfter.bottom),
                                    srcClipTopBioPx: Math.max(0, bioRectAfter.top - srcRectAfter.top),
                                    srcClipBottomDockPx: Math.max(0, srcRectAfter.bottom - dockInnerBottom),
                                    canvasContentW,
                                    canvasContentH,
                                    canvasAttrW: canvas.width,
                                    canvasAttrH: canvas.height,
                                    canvasOverflowRightPx: Math.max(0, canvasRect.right - stageRect.right),
                                    canvasOverflowBottomPx: Math.max(0, canvasRect.bottom - stageInnerBottom),
                                },
                            };
                        }"""
                    )
                    self.assertLessEqual(m["docScrollW"], vw + 1.0, f"Horizontal overflow at {vw}x{vh} @ 200%: {m}")
                    self.assertLessEqual(m["main"]["scrollW"], m["main"]["clientW"] + 1.0, f"#main horizontal overflow at {vw}x{vh} @ 200%: {m['main']}")
                    self.assertGreater(m["top"]["h"], 52.0, f"#top did not expand at 200%: {m['top']}")
                    expected_keys_min_h = 22.0 if vw <= 600 else 26.0
                    self.assertGreater(m["keysBtn"]["h"], expected_keys_min_h, f"#keysBtn did not expand at 200%: {m['keysBtn']}")
                    self.assertLessEqual(m["keysBtn"]["scrollH"], m["keysBtn"]["clientH"] + 2, f"#keysBtn clipped: {m['keysBtn']}")
                    self.assertLessEqual(m["tab"]["scrollH"], m["tab"]["clientH"] + 2, f".tab clipped: {m['tab']}")
                    self.assertLessEqual(m["scopeHead"]["scrollH"], m["scopeHead"]["clientH"] + 2, f"#scopeHead clipped: {m['scopeHead']}")
                    self.assertLessEqual(m["scopeHead"]["scrollW"], m["scopeHead"]["clientW"] + 1.0, f"#scopeHead horizontal overflow at {vw}x{vh} @ 200%: {m['scopeHead']}")
                    self.assertLessEqual(m["scopeHead"]["right"], m["main"]["right"] + 1.0, f"#scopeHead extended past #main at {vw}x{vh} @ 200%: {m['scopeHead']}")
                    self.assertLessEqual(m["scopeMeta"]["scrollW"], m["scopeMeta"]["clientW"] + 1.0, f"#scopeMeta horizontal overflow at {vw}x{vh} @ 200%: {m['scopeMeta']}")
                    self.assertLessEqual(m["scopeMeta"]["right"], m["scopeHead"]["right"] + 1.0, f"#scopeMeta extended past #scopeHead at {vw}x{vh} @ 200%: {m['scopeMeta']}")
                    self.assertLessEqual(m["scopeKey"]["scrollW"], m["scopeKey"]["clientW"] + 1.0, f".sc-key horizontal overflow at {vw}x{vh} @ 200%: {m['scopeKey']}")
                    self.assertLessEqual(m["scopeKey"]["right"], m["scopeHead"]["right"] + 1.0, f".sc-key extended past #scopeHead at {vw}x{vh} @ 200%: {m['scopeKey']}")
                    self.assertLessEqual(m["foot"]["scrollH"], m["foot"]["clientH"] + 2, f"#foot clipped: {m['foot']}")

                    op = m["opDock"]
                    self.assertTrue(op["bioHasScrollRegion"], f"#opBio missing .scroll-region at {vw}x{vh}: {op}")
                    self.assertEqual(op["bioTabIndex"], "0", f"#opBio missing tabindex=0 at {vw}x{vh}: {op}")
                    self.assertEqual(op["bioRole"], "region", f"#opBio missing role=region at {vw}x{vh}: {op}")
                    self.assertEqual(op["bioAriaLabel"], "Operator telemetry", f"#opBio aria-label mismatch at {vw}x{vh}: {op}")
                    if vw >= 1280:
                        self.assertEqual(op["bioOverflowY"], "auto", f"#opBio should be scrollable on desktop {vw}x{vh}: {op}")
                    else:
                        self.assertEqual(op["bioOverflowY"], "visible", f"#opBio should stay overflow-y:visible on {vw}x{vh}: {op}")
                    self.assertLessEqual(op["bioClipBottomPx"], 1.0, f"#opBio clipped by #opDock at {vw}x{vh} @ 200%: {op}")
                    self.assertLessEqual(op["bandsOverflowX"], 1.0, f"#opBands overflowed horizontally at {vw}x{vh} @ 200%: {op}")
                    self.assertLessEqual(op["bandsRightOverflowBioPx"], 1.0, f"#opBands extended past #opBio at {vw}x{vh} @ 200%: {op}")
                    self.assertLessEqual(op["srcOverflowX"], 1.0, f"#opSrc overflowed horizontally at {vw}x{vh} @ 200%: {op}")
                    self.assertLessEqual(op["srcRightOverflowBioPx"], 1.0, f"#opSrc extended past #opBio at {vw}x{vh} @ 200%: {op}")
                    self.assertLessEqual(op["srcClipBottomBioPx"], 1.0, f"#opSrc not reachable within #opBio scroll bounds at {vw}x{vh} @ 200%: {op}")
                    self.assertLessEqual(op["srcClipTopBioPx"], 1.0, f"#opSrc clipped above #opBio after scrolling at {vw}x{vh} @ 200%: {op}")
                    self.assertLessEqual(op["srcClipBottomDockPx"], 1.0, f"#opSrc clipped by #opDock after scrolling at {vw}x{vh} @ 200%: {op}")

                    self.assertGreater(op["canvasContentW"], 0, f"#opCanvas zero width at {vw}x{vh} @ 200%: {op}")
                    self.assertGreater(op["canvasContentH"], 0, f"#opCanvas zero height at {vw}x{vh} @ 200%: {op}")
                    expected_ratio = op["canvasAttrW"] / op["canvasAttrH"]
                    actual_ratio = op["canvasContentW"] / op["canvasContentH"]
                    rel_err = abs(actual_ratio - expected_ratio) / expected_ratio
                    self.assertLess(
                        rel_err,
                        0.02,
                        f"#opCanvas aspect ratio distorted at {vw}x{vh} @ 200% ({rel_err:.4%}): {op}",
                    )
                    self.assertLessEqual(op["canvasOverflowRightPx"], 1.0, f"#opCanvas overflowed #opStage right at {vw}x{vh} @ 200%: {op}")
                    self.assertLessEqual(op["canvasOverflowBottomPx"], 1.0, f"#opCanvas overflowed #opStage bottom at {vw}x{vh} @ 200%: {op}")
                finally:
                    ctx.close()

        for vw, vh in ((320, 568), (360, 640)):
            with self.subTest(app="deck-narrow-scope-key", viewport=f"{vw}x{vh}"):
                ctx, page = self._open_deck(vw, vh)
                try:
                    page.evaluate("() => { document.documentElement.style.fontSize = '32px'; }")
                    page.wait_for_timeout(120)
                    m = page.evaluate(
                        """() => {
                            const rect = (el) => {
                                const r = el.getBoundingClientRect();
                                return {
                                    top: r.top,
                                    bottom: r.bottom,
                                    left: r.left,
                                    right: r.right,
                                    w: r.width,
                                    h: r.height,
                                    scrollW: el.scrollWidth,
                                    clientW: el.clientWidth,
                                    scrollH: el.scrollHeight,
                                    clientH: el.clientHeight,
                                };
                            };
                            const hud = document.getElementById('v-hud');
                            const head = document.getElementById('scopeHead');
                            const key = head.querySelector('.sc-key');
                            const items = Array.prototype.slice.call(key.querySelectorAll('.sc-key-item')).map(rect);
                            const headCs = getComputedStyle(head);
                            const headInnerRight = head.getBoundingClientRect().right - parseFloat(headCs.borderRightWidth);
                            return {
                                hud: rect(hud),
                                head: rect(head),
                                headInnerRight,
                                key: rect(key),
                                keyFlexWrap: getComputedStyle(key).flexWrap,
                                items,
                            };
                        }"""
                    )
                    self.assertEqual(m["keyFlexWrap"], "wrap", f".sc-key should wrap at {vw}x{vh} @ 200%: {m}")
                    self.assertEqual(len(m["items"]), 2, f"Expected 2 .sc-key-item entries at {vw}x{vh} @ 200%: {m}")
                    self.assertLessEqual(m["hud"]["scrollW"], m["hud"]["clientW"] + 1.0, f"#v-hud horizontal overflow at {vw}x{vh} @ 200%: {m['hud']}")
                    self.assertLessEqual(m["head"]["scrollW"], m["head"]["clientW"] + 1.0, f"#scopeHead horizontal overflow at {vw}x{vh} @ 200%: {m['head']}")
                    self.assertLessEqual(m["head"]["scrollH"], m["head"]["clientH"] + 2.0, f"#scopeHead clipped at {vw}x{vh} @ 200%: {m['head']}")
                    self.assertLessEqual(m["key"]["scrollW"], m["key"]["clientW"] + 1.0, f".sc-key horizontal overflow at {vw}x{vh} @ 200%: {m['key']}")
                    self.assertLessEqual(m["key"]["right"], m["headInnerRight"] + 1.0, f".sc-key extended past #scopeHead at {vw}x{vh} @ 200%: {m}")
                    first_item, second_item = m["items"]
                    self.assertLessEqual(first_item["right"], m["headInnerRight"] + 1.0, f"First .sc-key-item extended past #scopeHead at {vw}x{vh} @ 200%: {m}")
                    self.assertLessEqual(second_item["right"], m["headInnerRight"] + 1.0, f"Second .sc-key-item extended past #scopeHead at {vw}x{vh} @ 200%: {m}")
                    self.assertGreaterEqual(second_item["top"], first_item["bottom"] - 1.0, f"Second .sc-key-item did not wrap to next line at {vw}x{vh} @ 200%: {m}")
                    self.assertAlmostEqual(second_item["left"], first_item["left"], delta=1.0, msg=f"Wrapped .sc-key-item not flush left at {vw}x{vh} @ 200%: {m}")
                finally:
                    ctx.close()

        for vw, vh in ((960, 600), (1280, 800)):
            with self.subTest(app="amap", viewport=f"{vw}x{vh}"):
                ctx, page = self._open_map(vw, vh)
                try:
                    page.evaluate("() => { document.documentElement.style.fontSize = '32px'; }")
                    page.wait_for_timeout(120)
                    m = page.evaluate(
                        """() => {
                            const check = (sel) => {
                                const el = document.querySelector(sel);
                                if (!el) return null;
                                const r = el.getBoundingClientRect();
                                return {
                                    sel,
                                    h: r.height,
                                    scrollH: el.scrollHeight,
                                    clientH: el.clientHeight,
                                    right: r.right,
                                };
                            };
                            const hdr = document.querySelector('.amap header');
                            return {
                                docScrollW: document.documentElement.scrollWidth,
                                hdrScrollW: hdr.scrollWidth,
                                hdrClientW: hdr.clientWidth,
                                hdrH: hdr.getBoundingClientRect().height,
                                hermes: check('#bHermes'),
                                scene: check('.amap button.scene'),
                                item: check('.amap .item'),
                            };
                        }"""
                    )
                    self.assertLessEqual(m["docScrollW"], vw + 1.0, f"AMap overflowed horizontally at {vw}x{vh} @ 200%: {m}")
                    self.assertLessEqual(m["hdrScrollW"], m["hdrClientW"] + 1.0, f"AMap header overflowed at {vw}x{vh} @ 200%: {m}")
                    self.assertGreater(m["hdrH"], 56.0, f"AMap header did not expand at 200%: {m}")
                    self.assertLessEqual(m["hermes"]["scrollH"], m["hermes"]["clientH"] + 2, f"#bHermes clipped: {m['hermes']}")
                    self.assertLessEqual(m["scene"]["scrollH"], m["scene"]["clientH"] + 2, f"scene button clipped: {m['scene']}")
                    if m["item"] and vw >= 1100:
                        self.assertLessEqual(m["item"]["scrollH"], m["item"]["clientH"] + 2, f".item clipped: {m['item']}")
                finally:
                    ctx.close()

    def test_hud_narr_and_alrbox_wrap_without_overlap_or_clipping(self):
        for vw, vh in ((960, 600), (800, 600), (1280, 800), (767, 600)):
            ctx, page = self._open_deck(vw, vh)
            try:
                page.evaluate(
                    """() => {
                        var nowS = Math.floor(Date.now() / 1000);
                        window.INS = {
                            contacts: {
                                'w:11': { label: 'CORP-GUEST-5G', slope: 6.4, last_rssi: -52, last_ago: 12 },
                                'w:22': { label: 'LAB-IOT-MESH-ALPHA', slope: -5.2, last_rssi: -78, last_ago: 20 },
                                'w:33': { label: 'SILENT-NODE', slope: 0, last_rssi: -80, last_ago: 1800 }
                            },
                            arrivals: ['w:11', 'w:22'],
                            approaching: ['w:11'],
                            receding: ['w:22']
                        };
                        if (typeof narr === 'function') narr();

                        var alerts = [
                            {
                                id: 'alr-1',
                                ts: new Date((nowS - 45000) * 1000).toISOString(),
                                sev: 'HIGH',
                                rule: 'EVIL_TWIN_SSID_CONFLICT',
                                data: 'bssid=aa:bb:cc:dd:ee:01,ff:ee:dd:cc:bb:02 ssid=CORP-SECURE-ENTERPRISE-5GHZ'
                            },
                            {
                                id: 'alr-2',
                                ts: new Date((nowS - 3600) * 1000).toISOString(),
                                sev: 'INFO',
                                rule: 'OPEN_CIPHER_DETECTED',
                                data: 'unencrypted beacon on ch149 00:11:22:33:44:55:66:77:88:99:aa:bb:cc:dd'
                            },
                            {
                                id: 'alr-3',
                                ts: new Date((nowS - 180) * 1000).toISOString(),
                                sev: 'HIGH',
                                rule: 'NEW_BSSID_WATCHLIST_HIT',
                                data: 'seen on 5.8GHz band near north perimeter'
                            }
                        ];
                        window.ACKS = { 'alr-1': 'ACK' };
                        if (typeof reconcileAlrBox === 'function') reconcileAlrBox(alerts, nowS);
                    }"""
                )
                page.wait_for_timeout(100)

                for root_px in ("16px", "32px"):
                    with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px):
                        page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                        page.wait_for_timeout(100)
                        m = page.evaluate(
                            """() => {
                                var narr = document.getElementById('narr');
                                var alrMod = document.getElementById('alrMod');
                                var alrBox = document.getElementById('alrBox');
                                var alrFoot = document.getElementById('alrFoot');
                                var boxRect = alrBox.getBoundingClientRect();
                                var modRect = alrMod.getBoundingClientRect();
                                var footRect = alrFoot.getBoundingClientRect();
                                var rows = Array.from(alrBox.querySelectorAll('.alr')).map(function(row) {
                                    var at = row.querySelector('.at');
                                    var ar = row.querySelector('.ar');
                                    var dim = row.querySelector('.dim');
                                    var acts = Array.from(row.querySelectorAll('.alr-act')).map(function(a) {
                                        var r = a.getBoundingClientRect();
                                        return { text: a.textContent.trim(), left: r.left, right: r.right, top: r.top, bottom: r.bottom };
                                    });
                                    var atR = at.getBoundingClientRect();
                                    var arR = ar.getBoundingClientRect();
                                    var dimR = dim.getBoundingClientRect();
                                    return {
                                        atText: at.textContent.trim(),
                                        atRect: { left: atR.left, right: atR.right, top: atR.top, bottom: atR.bottom },
                                        arRect: { left: arR.left, right: arR.right, top: arR.top, bottom: arR.bottom },
                                        arScrollW: ar.scrollWidth,
                                        arClientW: ar.clientWidth,
                                        dimRect: { left: dimR.left, right: dimR.right, top: dimR.top, bottom: dimR.bottom },
                                        dimScrollW: dim.scrollWidth,
                                        dimClientW: dim.clientWidth,
                                        acts: acts
                                    };
                                });
                                return {
                                    narrScrollW: narr.scrollWidth,
                                    narrClientW: narr.clientWidth,
                                    narrWhiteSpace: getComputedStyle(narr).whiteSpace,
                                    alrBoxScrollW: alrBox.scrollWidth,
                                    alrBoxClientW: alrBox.clientWidth,
                                    boxLeft: boxRect.left,
                                    boxRight: boxRect.right,
                                    modBottom: modRect.bottom,
                                    footBottom: footRect.bottom,
                                    rows: rows
                                };
                            }"""
                        )
                        self.assertEqual(m["narrWhiteSpace"], "normal", f"#narr white-space not normal: {m}")
                        self.assertLessEqual(
                            m["narrScrollW"],
                            m["narrClientW"] + 1.0,
                            f"#narr clipped horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["alrBoxScrollW"],
                            m["alrBoxClientW"] + 1.0,
                            f"#alrBox overflowed horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["footBottom"],
                            m["modBottom"] + 1.5,
                            f"#alrFoot pushed outside #alrMod at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertEqual(len(m["rows"]), 3, f"Expected 3 alert rows: {m}")
                        for row in m["rows"]:
                            at_r = row["atRect"]
                            ar_r = row["arRect"]
                            same_line_no_overlap = at_r["right"] <= ar_r["left"] + 0.5
                            wrapped_below = ar_r["top"] >= at_r["bottom"] - 0.5
                            self.assertTrue(
                                same_line_no_overlap or wrapped_below,
                                f".at overlapped .ar at {vw}x{vh} @ {root_px}: {row}",
                            )
                            self.assertLessEqual(
                                row["arScrollW"],
                                row["arClientW"] + 1.0,
                                f".ar clipped horizontally at {vw}x{vh} @ {root_px}: {row}",
                            )
                            self.assertLessEqual(
                                row["dimScrollW"],
                                row["dimClientW"] + 1.0,
                                f".dim clipped horizontally at {vw}x{vh} @ {root_px}: {row}",
                            )
                            self.assertEqual(len(row["acts"]), 2, f"Expected ACK and DIS actions: {row}")
                            for act in row["acts"]:
                                self.assertGreaterEqual(
                                    act["left"],
                                    m["boxLeft"] - 0.5,
                                    f"Action {act['text']} overflowed left of #alrBox at {vw}x{vh} @ {root_px}: {act}",
                                )
                                self.assertLessEqual(
                                    act["right"],
                                    m["boxRight"] + 0.5,
                                    f"Action {act['text']} overflowed right of #alrBox at {vw}x{vh} @ {root_px}: {act}",
                                )
            finally:
                ctx.close()

    def test_desktop_ribbon_zero_clipping_and_overlap(self):
        states = {
            "standby": [
                ["LTE", "STANDBY", "0K"],
                ["WI-FI", "STANDBY", "0 BSS"],
                ["BLE", "STANDBY", ""],
                ["GNSS", "STANDBY", ""],
                ["SDR", "STANDBY", ""],
                ["LINK", "WS DOWN", ""],
            ],
            "active": [
                ["LTE", "ACTIVE", "1248K"],
                ["WI-FI", "SCANNING", "42 BSS"],
                ["BLE", "ACTIVE", ""],
                ["GNSS", "3D FIX", ""],
                ["SDR", "ACTIVE", ""],
                ["LINK", "WS LIVE", "HA 2s"],
            ],
        }
        viewports = (
            (1280, 800),
            (1366, 768),
            (1440, 900),
            (1920, 1080),
        )
        for vw, vh in viewports:
            ctx, page = self._open_deck(vw, vh)
            try:
                page.evaluate("() => { if (typeof pauseLiveLink === 'function') pauseLiveLink(); }")
                for root_px in ("16px", "32px"):
                    page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                    for state_name, items in states.items():
                        with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px, state=state_name):
                            m = page.evaluate(
                                """(ribbonItems) => {
                                    if (typeof updateHudRibbon === 'function') {
                                        updateHudRibbon(ribbonItems);
                                    }
                                    const top = document.getElementById('top');
                                    const ribbon = document.getElementById('ribbon');
                                    void ribbon.offsetHeight;
                                    const rectOf = (el) => {
                                        const r = el.getBoundingClientRect();
                                        return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height };
                                    };
                                    const badges = Array.from(ribbon.querySelectorAll('.rb-item')).map((el) => ({
                                        text: el.textContent.trim(),
                                        rect: rectOf(el),
                                        scrollW: el.scrollWidth,
                                        clientW: el.clientWidth,
                                    }));
                                    const siblings = ['#word', '#statpill', '#tbtns', '#clockbox'].map((sel) => {
                                        const el = document.querySelector(sel);
                                        return el ? { sel, rect: rectOf(el) } : null;
                                    }).filter(Boolean);
                                    return {
                                        vw: window.innerWidth,
                                        docScrollW: document.documentElement.scrollWidth,
                                        topRect: rectOf(top),
                                        ribbonRect: rectOf(ribbon),
                                        ribbonScrollW: ribbon.scrollWidth,
                                        ribbonClientW: ribbon.clientWidth,
                                        ribbonOverflow: getComputedStyle(ribbon).overflow,
                                        ribbonFlexWrap: getComputedStyle(ribbon).flexWrap,
                                        badges,
                                        siblings,
                                    };
                                }""",
                                items,
                            )
                            self.assertEqual(m["ribbonFlexWrap"], "wrap")
                            self.assertEqual(m["ribbonOverflow"], "visible")
                            self.assertLessEqual(
                                m["docScrollW"],
                                vw + 1.0,
                                f"Document overflowed horizontally at {vw}x{vh} {root_px} {state_name}: {m}",
                            )
                            self.assertLessEqual(
                                m["ribbonScrollW"],
                                m["ribbonClientW"] + 1.0,
                                f"#ribbon overflowed horizontally at {vw}x{vh} {root_px} {state_name}: {m}",
                            )
                            badges = m["badges"]
                            self.assertEqual(len(badges), 6, f"Expected 6 ribbon badges, got {len(badges)}")

                            r_box = m["ribbonRect"]
                            t_box = m["topRect"]
                            for b in badges:
                                br = b["rect"]
                                self.assertGreater(br["width"], 0.0, f"Zero-width badge {b}")
                                self.assertGreater(br["height"], 0.0, f"Zero-height badge {b}")
                                self.assertGreaterEqual(br["left"], r_box["left"] - 1.0, f"Badge left clipped: {b} vs {r_box}")
                                self.assertLessEqual(br["right"], r_box["right"] + 1.0, f"Badge right clipped: {b} vs {r_box}")
                                self.assertGreaterEqual(br["top"], t_box["top"] - 1.0, f"Badge top clipped by #top: {b} vs {t_box}")
                                self.assertLessEqual(br["bottom"], t_box["bottom"] + 1.0, f"Badge bottom clipped by #top: {b} vs {t_box}")
                                self.assertLessEqual(br["right"], vw + 1.0, f"Badge overflowed viewport: {b}")

                            def overlaps(a, b):
                                return (
                                    a["left"] < b["right"] - 0.5
                                    and a["right"] > b["left"] + 0.5
                                    and a["top"] < b["bottom"] - 0.5
                                    and a["bottom"] > b["top"] + 0.5
                                )

                            for i in range(len(badges)):
                                for j in range(i + 1, len(badges)):
                                    self.assertFalse(
                                        overlaps(badges[i]["rect"], badges[j]["rect"]),
                                        f"Badges overlap at {vw}x{vh} {root_px} {state_name}: {badges[i]} vs {badges[j]}",
                                    )

                            for sib in m["siblings"]:
                                for b in badges:
                                    self.assertFalse(
                                        overlaps(b["rect"], sib["rect"]),
                                        f"Badge overlaps {sib['sel']} at {vw}x{vh} {root_px} {state_name}: {b} vs {sib}",
                                    )

                            if vw == 1920 and root_px == "16px":
                                tops = [b["rect"]["top"] for b in badges]
                                self.assertLessEqual(
                                    max(tops) - min(tops),
                                    2.0,
                                    f"Expected single-row ribbon at 1920x1080 @ 100% ({state_name}): {badges}",
                                )
                                self.assertLessEqual(
                                    t_box["height"],
                                    60.0,
                                    f"Expected compact single-row masthead at 1920x1080 @ 100% ({state_name}): {t_box}",
                                )
            finally:
                ctx.close()

    def test_mobile_statpill_sub_wraps_without_clipping_or_overflow(self):
        status_texts = (
            ("monitoring", "MONITORING · TB-X704V · STANDBY"),
            ("alert_active", "ALERT ACTIVE · TB-X704V · STANDBY"),
            ("cached_sync", "CACHED 12m AGO · SYNC · TB-X704V · STANDBY"),
            ("contacts_live", "CONTACTS LIVE · TB-X704V · LIVE"),
        )
        viewports = (
            (320, 568),
            (360, 640),
            (600, 960),
        )
        for vw, vh in viewports:
            ctx, page = self._open_deck(vw, vh)
            try:
                page.evaluate("() => { if (typeof pauseLiveLink === 'function') pauseLiveLink(); }")
                for root_px in ("16px", "32px"):
                    page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                    for state_name, sub_text in status_texts:
                        with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px, state=state_name):
                            m = page.evaluate(
                                """(text) => {
                                    const sub = document.getElementById('sub');
                                    const statpill = document.getElementById('statpill');
                                    const light = document.getElementById('light');
                                    const word = document.getElementById('word');
                                    const clockbox = document.getElementById('clockbox');
                                    const ribbon = document.getElementById('ribbon');
                                    const tbtns = document.getElementById('tbtns');
                                    sub.textContent = text;
                                    void sub.offsetHeight;
                                    const rectOf = (el) => {
                                        const r = el.getBoundingClientRect();
                                        return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height };
                                    };
                                    const subCS = getComputedStyle(sub);
                                    const statpillCS = getComputedStyle(statpill);
                                    const clockCS = getComputedStyle(clockbox);
                                    return {
                                        vw: window.innerWidth,
                                        docScrollW: document.documentElement.scrollWidth,
                                        subScrollW: sub.scrollWidth,
                                        subClientW: sub.clientWidth,
                                        subWhiteSpace: subCS.whiteSpace,
                                        subOverflow: subCS.overflow,
                                        subRect: rectOf(sub),
                                        statpillRect: rectOf(statpill),
                                        statpillOrder: statpillCS.order,
                                        clockOrder: clockCS.order,
                                        lightRect: rectOf(light),
                                        wordRect: rectOf(word),
                                        clockRect: rectOf(clockbox),
                                        ribbonRect: rectOf(ribbon),
                                        tbtnsRect: rectOf(tbtns),
                                    };
                                }""",
                                sub_text,
                            )
                            self.assertEqual(m["clockOrder"], "2")
                            self.assertEqual(m["statpillOrder"], "3")
                            self.assertEqual(m["subWhiteSpace"], "normal")
                            self.assertEqual(m["subOverflow"], "visible")
                            self.assertGreater(
                                m["subClientW"],
                                0,
                                f"#sub collapsed to 0px width at {vw}x{vh} {root_px} {state_name}: {m}",
                            )
                            self.assertLessEqual(
                                m["subScrollW"],
                                m["subClientW"] + 1.0,
                                f"#sub clipped horizontally at {vw}x{vh} {root_px} {state_name}: {m}",
                            )
                            self.assertLessEqual(
                                m["docScrollW"],
                                vw + 1.0,
                                f"Document overflowed horizontally at {vw}x{vh} {root_px} {state_name}: {m}",
                            )
                            self.assertGreaterEqual(
                                m["lightRect"]["width"],
                                5.5,
                                f"#light status LED shrank when #sub wrapped at {vw}x{vh} {root_px} {state_name}: {m}",
                            )
                            self.assertGreaterEqual(
                                m["statpillRect"]["top"],
                                m["wordRect"]["bottom"] - 0.5,
                                f"#statpill should sit below #word at {vw}x{vh} {root_px} {state_name}: {m}",
                            )
                            self.assertGreaterEqual(
                                m["statpillRect"]["top"],
                                m["clockRect"]["bottom"] - 0.5,
                                f"#statpill should sit below #clockbox at {vw}x{vh} {root_px} {state_name}: {m}",
                            )
                            self.assertLessEqual(
                                m["statpillRect"]["bottom"],
                                m["ribbonRect"]["top"] + 0.5,
                                f"#statpill should sit above #ribbon at {vw}x{vh} {root_px} {state_name}: {m}",
                            )
            finally:
                ctx.close()

    def test_contact_tables_zero_clipping_at_100_and_200_percent(self):
        viewports = (
            (960, 600),
            (1280, 800),
            (360, 640),
        )
        expected_hud_16px = {
            "rt": 76.0,
            "rf": 168.0,
            "rs": 236.0,
            "rd": 58.0,
            "ro": 62.0,
            "rc": 48.0,
        }
        for vw, vh in viewports:
            ctx, page = self._open_deck(vw, vh)
            try:
                page.evaluate(
                    """() => {
                        if (typeof pauseLiveLink === 'function') pauseLiveLink();
                        var now = Date.now() / 1000;
                        M = M || {};
                        M.state = {
                            wifi_src: 'wpa_ctrl',
                            ble: 'STANDBY',
                            gnss: 'STANDBY',
                            rtl_sdr: 'STANDBY',
                            lte_cells: [
                                {pci: 312, earfcn: 5110, rsrp: -84, tac: 12045, src: 'diag', first: now - 400, last: now - 2},
                                {pci: 108, earfcn: 1000, rsrp: null, tac: 12045, src: 'diag', first: now - 900, last: now - 5}
                            ]
                        };
                        M.wifi = [
                            {bssid: 'aa:bb:cc:dd:ee:01', ssid: 'CORP-5G-OFFICE', mhz: 5180, chan: 36, rssi: -52, cipher: 'WPA2-CCMP', first: now - 300, last: now - 1},
                            {bssid: 'aa:bb:cc:dd:ee:02', ssid: 'CORP-5G-OFFICE-NORTH', mhz: 5200, chan: 40, rssi: -56, cipher: 'WPA2-CCMP', first: now - 420, last: now - 2},
                            {bssid: 'aa:bb:cc:dd:ee:03', ssid: 'ENTERPRISE-GUEST-WIFI-NORTH', mhz: 5220, chan: 44, rssi: -61, cipher: 'WPA2-CCMP', first: now - 540, last: now - 3},
                            {bssid: 'aa:bb:cc:dd:ee:04', ssid: 'CORP-ENTERPRISE-WIRELESS-5G-CORE', mhz: 5240, chan: 48, rssi: -64, cipher: 'WPA3-SAE', first: now - 660, last: now - 4},
                            {bssid: '11:22:33:44:55:66', ssid: '<hidden>', mhz: 2437, chan: 6, rssi: -78, cipher: 'WPA3-SAE', first: now - 1200, last: now - 15}
                        ];
                        if (typeof WATCH !== 'undefined') {
                            WATCH['w:aa:bb:cc:dd:ee:03'] = 1;
                        }
                        if (typeof HISTS !== 'undefined') {
                            HISTS['wifi:aa:bb:cc:dd:ee:01'] = [[now - 120, -60], [now - 60, -56], [now, -52]];
                            HISTS['lte:312:5110'] = [[now - 120, -88], [now - 60, -85], [now, -84]];
                        }
                        if (typeof INS !== 'undefined') {
                            INS = INS || {};
                            INS.contacts = INS.contacts || {};
                            INS.contacts['wifi:aa:bb:cc:dd:ee:01'] = {slope: 0.45};
                        }
                        if (typeof render === 'function') render();
                        if (typeof renderWifi === 'function') renderWifi();
                    }"""
                )
                page.wait_for_timeout(100)

                for root_px in ("16px", "32px"):
                    with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px):
                        page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                        page.wait_for_timeout(80)

                        # HUD view inspection
                        page.evaluate("() => setView('hud')")
                        page.wait_for_timeout(60)
                        hud = page.evaluate(
                            """() => {
                                const inspectRow = (row) => Array.from(row.children).map((el, idx) => ({
                                    idx,
                                    cls: el.className,
                                    text: el.textContent.trim(),
                                    clientW: el.clientWidth,
                                    scrollW: el.scrollWidth,
                                    rectW: el.getBoundingClientRect().width,
                                }));
                                const rectOf = (el) => {
                                    if (!el) return null;
                                    const st = getComputedStyle(el);
                                    if (st.display === 'none' || st.visibility === 'hidden') return null;
                                    const r = el.getBoundingClientRect();
                                    return {
                                        left: r.left,
                                        right: r.right,
                                        top: r.top,
                                        bottom: r.bottom,
                                        width: r.width,
                                        height: r.height,
                                    };
                                };
                                const inspectRi = (row) => {
                                    const ri = row.querySelector('.ri');
                                    if (!ri) return null;
                                    const nameEl = ri.querySelector('.ri-name');
                                    const dimEl = ri.querySelector('.dim');
                                    const pulseEl = ri.querySelector('.pulse');
                                    const wkEl = ri.querySelector('.wk');
                                    return {
                                        clientW: ri.clientWidth,
                                        scrollW: ri.scrollWidth,
                                        rect: rectOf(ri),
                                        nameText: nameEl ? nameEl.textContent : '',
                                        nameTitle: nameEl ? nameEl.title : '',
                                        nameRect: rectOf(nameEl),
                                        dimRect: rectOf(dimEl),
                                        pulseRect: rectOf(pulseEl),
                                        wkRect: rectOf(wkEl),
                                    };
                                };
                                const head = document.querySelector('#conHead');
                                const rows = Array.from(document.querySelectorAll('#cb .row'));
                                const sc = document.querySelector('#conWrap .tbl-scroll');
                                if (sc) sc.focus();
                                return {
                                    docScrollW: document.documentElement.scrollWidth,
                                    vw: window.innerWidth,
                                    focusReached: document.activeElement === sc,
                                    head: head ? inspectRow(head) : [],
                                    rows: rows.map(inspectRow),
                                    riCells: rows.map(inspectRi),
                                };
                            }"""
                        )
                        self.assertLessEqual(
                            hud["docScrollW"],
                            vw + 1.0,
                            f"HUD document horizontal overflow at {vw}x{vh} @ {root_px}: {hud}",
                        )
                        self.assertTrue(hud["focusReached"], f"Keyboard focus did not reach HUD .tbl-scroll at {vw}x{vh} @ {root_px}")
                        self.assertEqual(len(hud["head"]), 7, f"Expected 7 HUD header cells: {hud['head']}")
                        self.assertGreaterEqual(len(hud["rows"]), 7, f"Expected >=7 seeded HUD rows: {hud['rows']}")

                        for cell in hud["head"]:
                            self.assertLessEqual(
                                cell["scrollW"],
                                cell["clientW"] + 1,
                                f"HUD header cell clipped at {vw}x{vh} @ {root_px}: {cell}",
                            )
                        for r_idx, row in enumerate(hud["rows"]):
                            for cell in row:
                                self.assertLessEqual(
                                    cell["scrollW"],
                                    cell["clientW"] + 1,
                                    f"HUD row {r_idx} cell clipped at {vw}x{vh} @ {root_px}: {cell}",
                                )

                        def boxes_overlap(a, b):
                            return (
                                a["left"] < b["right"] - 0.5
                                and a["right"] > b["left"] + 0.5
                                and a["top"] < b["bottom"] - 0.5
                                and a["bottom"] > b["top"] + 0.5
                            )

                        wifi_new_checked = 0
                        for r_idx, ri in enumerate(hud["riCells"]):
                            self.assertIsNotNone(ri, f"Missing .ri in HUD row {r_idx} at {vw}x{vh} @ {root_px}")
                            self.assertLessEqual(
                                ri["scrollW"],
                                ri["clientW"] + 1,
                                f"HUD .ri overflowed at {vw}x{vh} @ {root_px}: {ri}",
                            )
                            self.assertEqual(
                                ri["nameTitle"],
                                ri["nameText"],
                                f"HUD .ri-name title mismatch at {vw}x{vh} @ {root_px}: {ri}",
                            )
                            if ri["pulseRect"] is not None:
                                self.assertGreater(
                                    ri["pulseRect"]["width"],
                                    0.0,
                                    f"HUD NEW badge collapsed at {vw}x{vh} @ {root_px}: {ri}",
                                )
                                self.assertLessEqual(
                                    ri["pulseRect"]["right"],
                                    ri["rect"]["right"] + 1.0,
                                    f"HUD NEW badge clipped past .ri right edge at {vw}x{vh} @ {root_px}: {ri}",
                                )
                            if ri["dimRect"] is not None:
                                self.assertGreater(
                                    ri["dimRect"]["width"],
                                    0.0,
                                    f"HUD BSSID collapsed at {vw}x{vh} @ {root_px}: {ri}",
                                )
                                self.assertLessEqual(
                                    ri["dimRect"]["right"],
                                    ri["rect"]["right"] + 1.0,
                                    f"HUD BSSID clipped past .ri right edge at {vw}x{vh} @ {root_px}: {ri}",
                                )
                            if ri["dimRect"] is not None and ri["pulseRect"] is not None:
                                wifi_new_checked += 1
                                self.assertFalse(
                                    boxes_overlap(ri["dimRect"], ri["pulseRect"]),
                                    f"HUD BSSID and NEW badge overlap at {vw}x{vh} @ {root_px}: {ri}",
                                )
                            if ri["nameRect"] is not None and ri["dimRect"] is not None:
                                self.assertFalse(
                                    boxes_overlap(ri["nameRect"], ri["dimRect"]),
                                    f"HUD SSID and BSSID overlap at {vw}x{vh} @ {root_px}: {ri}",
                                )
                            if ri["nameRect"] is not None and ri["pulseRect"] is not None:
                                self.assertFalse(
                                    boxes_overlap(ri["nameRect"], ri["pulseRect"]),
                                    f"HUD SSID and NEW badge overlap at {vw}x{vh} @ {root_px}: {ri}",
                                )
                        self.assertGreaterEqual(
                            wifi_new_checked,
                            5,
                            f"Expected >=5 Wi-Fi rows with visible BSSID and NEW badge at {vw}x{vh} @ {root_px}",
                        )

                        if root_px == "16px":
                            for cell in hud["head"]:
                                cls = cell["cls"].split()[0]
                                if cls in expected_hud_16px:
                                    self.assertAlmostEqual(
                                        cell["rectW"],
                                        expected_hud_16px[cls],
                                        delta=2.0,
                                        msg=f"HUD 16px baseline width mismatch for .{cls} at {vw}x{vh}: {cell}",
                                    )
                                elif cls == "ri":
                                    self.assertGreaterEqual(
                                        cell["rectW"],
                                        238.0,
                                        f"HUD .ri collapsed at {vw}x{vh} @ 16px: {cell}",
                                    )

                        # WI-FI view inspection
                        page.evaluate("() => setView('wifi')")
                        page.wait_for_timeout(60)
                        wifi = page.evaluate(
                            """() => {
                                const inspectRow = (row) => Array.from(row.children).map((el, idx) => ({
                                    idx,
                                    cls: el.className,
                                    text: el.textContent.trim(),
                                    clientW: el.clientWidth,
                                    scrollW: el.scrollWidth,
                                    rectW: el.getBoundingClientRect().width,
                                }));
                                const head = document.querySelector('#v-wifi .conhead');
                                const rows = Array.from(document.querySelectorAll('#wifiRows .row'));
                                const sc = document.querySelector('#v-wifi .tbl-scroll');
                                if (sc) sc.focus();
                                return {
                                    docScrollW: document.documentElement.scrollWidth,
                                    vw: window.innerWidth,
                                    focusReached: document.activeElement === sc,
                                    head: head ? inspectRow(head) : [],
                                    rows: rows.map(inspectRow),
                                };
                            }"""
                        )
                        self.assertLessEqual(
                            wifi["docScrollW"],
                            vw + 1.0,
                            f"WI-FI document horizontal overflow at {vw}x{vh} @ {root_px}: {wifi}",
                        )
                        self.assertTrue(wifi["focusReached"], f"Keyboard focus did not reach WI-FI .tbl-scroll at {vw}x{vh} @ {root_px}")
                        self.assertEqual(len(wifi["head"]), 7, f"Expected 7 WI-FI header cells: {wifi['head']}")
                        self.assertGreaterEqual(len(wifi["rows"]), 2, f"Expected >=2 seeded WI-FI rows: {wifi['rows']}")

                        for cell in wifi["head"]:
                            self.assertLessEqual(
                                cell["scrollW"],
                                cell["clientW"] + 1,
                                f"WI-FI header cell clipped at {vw}x{vh} @ {root_px}: {cell}",
                            )
                        for r_idx, row in enumerate(wifi["rows"]):
                            self.assertEqual(len(row), 7, f"Expected 7 WI-FI row cells: {row}")
                            for cell in row:
                                if cell["cls"].split()[0] == "ri" and len(cell["text"]) > 27:
                                    continue
                                self.assertLessEqual(
                                    cell["scrollW"],
                                    cell["clientW"] + 1,
                                    f"WI-FI row {r_idx} cell clipped at {vw}x{vh} @ {root_px}: {cell}",
                                )
                            if vw > 600:
                                for h_cell, r_cell in zip(wifi["head"], row):
                                    self.assertAlmostEqual(
                                        h_cell["rectW"],
                                        r_cell["rectW"],
                                        delta=1.5,
                                        msg=f"WI-FI header/row track width mismatch at {vw}x{vh} @ {root_px}: {h_cell} vs {r_cell}",
                                    )
            finally:
                ctx.close()

    def test_contacts_card_footer_unclipped_with_many_emitters_at_100_and_200_percent(self):
        viewports = (
            (360, 640),
            (390, 844),
            (600, 960),
            (960, 600),
        )
        for vw, vh in viewports:
            ctx, page = self._open_deck(vw, vh)
            try:
                page.evaluate(
                    """() => {
                        if (typeof pauseLiveLink === 'function') pauseLiveLink();
                        var now = Date.now() / 1000;
                        var wifi = [];
                        for (var i = 0; i < 16; i++) {
                            var hex = (i + 1).toString(16);
                            if (hex.length < 2) hex = '0' + hex;
                            wifi.push({
                                bssid: 'aa:bb:cc:dd:ee:' + hex,
                                ssid: 'NET-5G-EMIT-' + hex.toUpperCase(),
                                mhz: 5180 + (i % 4) * 20,
                                chan: 36 + (i % 4) * 4,
                                rssi: -50 - i,
                                cipher: 'WPA2-CCMP',
                                first: now - 600 - i * 30,
                                last: now - 1 - i
                            });
                        }
                        M = M || {};
                        M.state = {
                            wifi_src: 'wpa_ctrl',
                            ble: 'STANDBY',
                            gnss: 'STANDBY',
                            rtl_sdr: 'STANDBY',
                            lte_cells: [
                                {pci: 312, earfcn: 5110, rsrp: -84, tac: 12045, src: 'diag', first: now - 400, last: now - 2},
                                {pci: 108, earfcn: 1000, rsrp: -91, tac: 12045, src: 'diag', first: now - 900, last: now - 5}
                            ]
                        };
                        M.wifi = wifi;
                        if (typeof render === 'function') render();
                    }"""
                )
                page.wait_for_timeout(100)

                for root_px in ("16px", "32px"):
                    with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px):
                        page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                        page.wait_for_timeout(80)
                        page.evaluate("() => setView('hud')")
                        page.wait_for_timeout(60)

                        metrics = page.evaluate(
                            """() => {
                                const wrap = document.querySelector('#conWrap');
                                const scroll = document.querySelector('#conWrap .tbl-scroll');
                                const foot = document.querySelector('#conFoot');
                                const hint = document.querySelector('#conScrollHint');
                                const wrapRect = wrap.getBoundingClientRect();
                                const scrollRect = scroll.getBoundingClientRect();
                                const footRect = foot.getBoundingClientRect();
                                const hintRect = hint.getBoundingClientRect();
                                const wrapCs = getComputedStyle(wrap);
                                const scrollCs = getComputedStyle(scroll);
                                return {
                                    docScrollW: document.documentElement.scrollWidth,
                                    vw: window.innerWidth,
                                    wrapClientH: wrap.clientHeight,
                                    wrapScrollH: wrap.scrollHeight,
                                    wrapMaxH: wrapCs.maxHeight,
                                    wrapTop: wrapRect.top,
                                    wrapBottom: wrapRect.bottom,
                                    scrollClientH: scroll.clientHeight,
                                    scrollScrollH: scroll.scrollHeight,
                                    scrollRectH: scrollRect.height,
                                    scrollOverflowY: scrollCs.overflowY,
                                    footTop: footRect.top,
                                    footBottom: footRect.bottom,
                                    footHeight: footRect.height,
                                    hintTop: hintRect.top,
                                    hintBottom: hintRect.bottom,
                                    hintHeight: hintRect.height,
                                    hintText: hint.textContent.trim(),
                                    rowCount: document.querySelectorAll('#cb .row').length,
                                };
                            }"""
                        )

                        self.assertEqual(
                            metrics["rowCount"],
                            18,
                            f"Expected 18 seeded HUD rows at {vw}x{vh} @ {root_px}: {metrics}",
                        )
                        self.assertLessEqual(
                            metrics["docScrollW"],
                            vw + 1.0,
                            f"HUD document horizontal overflow at {vw}x{vh} @ {root_px}: {metrics}",
                        )
                        self.assertLessEqual(
                            metrics["wrapScrollH"],
                            metrics["wrapClientH"] + 1,
                            f"#conWrap vertically clips its content at {vw}x{vh} @ {root_px}: {metrics}",
                        )
                        self.assertGreater(
                            metrics["footHeight"],
                            0.0,
                            f"#conFoot has zero height at {vw}x{vh} @ {root_px}: {metrics}",
                        )
                        self.assertGreaterEqual(
                            metrics["footTop"],
                            metrics["wrapTop"] - 0.5,
                            f"#conFoot top clipped outside #conWrap at {vw}x{vh} @ {root_px}: {metrics}",
                        )
                        self.assertLessEqual(
                            metrics["footBottom"],
                            metrics["wrapBottom"] + 0.5,
                            f"#conFoot bottom clipped outside #conWrap at {vw}x{vh} @ {root_px}: {metrics}",
                        )
                        self.assertIn(
                            "SHOWING TOP 18 OF 18",
                            metrics["hintText"],
                            f"Unexpected #conScrollHint text at {vw}x{vh} @ {root_px}: {metrics}",
                        )
                        self.assertGreater(
                            metrics["hintHeight"],
                            0.0,
                            f"#conScrollHint has zero height at {vw}x{vh} @ {root_px}: {metrics}",
                        )
                        self.assertGreaterEqual(
                            metrics["hintTop"],
                            metrics["wrapTop"] - 0.5,
                            f"#conScrollHint top clipped outside #conWrap at {vw}x{vh} @ {root_px}: {metrics}",
                        )
                        self.assertLessEqual(
                            metrics["hintBottom"],
                            metrics["wrapBottom"] + 0.5,
                            f"#conScrollHint bottom clipped outside #conWrap at {vw}x{vh} @ {root_px}: {metrics}",
                        )
                        self.assertLessEqual(
                            metrics["scrollRectH"],
                            360.5,
                            f"#conWrap .tbl-scroll exceeded 360px cap at {vw}x{vh} @ {root_px}: {metrics}",
                        )
                        self.assertIn(
                            metrics["scrollOverflowY"],
                            ("auto", "scroll"),
                            f"#conWrap .tbl-scroll not vertically scrollable at {vw}x{vh} @ {root_px}: {metrics}",
                        )
                        self.assertGreater(
                            metrics["scrollScrollH"],
                            metrics["scrollClientH"] + 1,
                            f"#conWrap .tbl-scroll should scroll vertically with 18 emitters at {vw}x{vh} @ {root_px}: {metrics}",
                        )
            finally:
                ctx.close()

    def test_contact_drawer_header_and_kv_reflow_at_100_and_200_percent(self):
        cases = (
            ("ssid_30", "wifi:aa:bb:cc:dd:ee:30", "CORPNETWORKSUPERLONGUNSPACED30", False),
            ("ssid_32", "wifi:aa:bb:cc:dd:ee:32", "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345", True),
        )
        viewports = (
            (320, 568),
            (360, 640),
            (375, 667),
            (390, 844),
            (600, 960),
            (1280, 800),
        )
        for vw, vh in viewports:
            ctx, page = self._open_deck(vw, vh)
            try:
                page.evaluate("() => { if (typeof pauseLiveLink === 'function') pauseLiveLink(); }")
                contacts_by_key = {
                    key: {
                        "key": key,
                        "note": "",
                        "watch": watch_state,
                        "active_days_7d": 3,
                        "hist": [[1700000000, -64], [1700000060, -58]],
                        "facts": {
                            "ssid": ssid,
                            "bssid": key.replace("wifi:", ""),
                            "mhz": 5180,
                            "chan": 36,
                            "rssi": -58,
                            "cipher": "WPA2-CCMP",
                            "first": 1700000000,
                            "last": 1700000060,
                        },
                    }
                    for _, key, ssid, watch_state in cases
                }

                def _handle_contact(route):
                    req_url = route.request.url
                    matched = None
                    for k, payload in contacts_by_key.items():
                        if k in req_url or k.replace(":", "%3A") in req_url or k.replace(":", "%3a") in req_url:
                            matched = payload
                            break
                    body = json.dumps(matched or next(iter(contacts_by_key.values())))
                    route.fulfill(status=200, content_type="application/json", body=body)

                page.route("**/api/contact*", _handle_contact)

                for root_px in ("16px", "32px"):
                    page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                    page.wait_for_timeout(60)
                    for label, key, ssid, watch_state in cases:
                        expected_watch_label = "UNWATCH" if watch_state else "WATCH *"
                        with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px, case=label):
                            page.evaluate("(k) => openDrawer(k)", key)
                            page.wait_for_function(
                                """(expected) => {
                                    var dr = document.getElementById('drawer');
                                    var t = document.getElementById('dwT');
                                    return dr && getComputedStyle(dr).display === 'block' && t && t.textContent === expected;
                                }""",
                                arg=ssid.upper(),
                                timeout=5000,
                            )
                            page.wait_for_timeout(60)

                            metrics = page.evaluate(
                                """() => {
                                    var dr = document.getElementById('drawer');
                                    var t = document.getElementById('dwT');
                                    var x = document.getElementById('dwX');
                                    var row = dr.querySelector('.dwrow.fld-row');
                                    var fld = row ? row.querySelector('.fld') : null;
                                    var inp = document.getElementById('dwN');
                                    var saveBtn = document.getElementById('dwNB');
                                    var watchBtn = document.getElementById('dwS');
                                    var errEl = document.getElementById('dwNErr');
                                    if (errEl) {
                                        errEl.textContent = 'NOTE SAVE FAILED · RETRY';
                                    }
                                    var drR = dr.getBoundingClientRect();
                                    var tR = t.getBoundingClientRect();
                                    var xR = x.getBoundingClientRect();
                                    var rowR = row.getBoundingClientRect();
                                    var fldR = fld.getBoundingClientRect();
                                    var inpR = inp.getBoundingClientRect();
                                    var inpCs = getComputedStyle(inp);
                                    var inpInnerW = inp.clientWidth - (parseFloat(inpCs.paddingLeft) || 0) - (parseFloat(inpCs.paddingRight) || 0);
                                    var nbR = saveBtn.getBoundingClientRect();
                                    var sR = watchBtn.getBoundingClientRect();
                                    var errR = errEl.getBoundingClientRect();
                                    var kvs = Array.from(dr.querySelectorAll('.kv .v')).map(function(el) {
                                        var r = el.getBoundingClientRect();
                                        return {
                                            text: el.textContent,
                                            left: r.left,
                                            right: r.right,
                                            clientW: el.clientWidth,
                                            scrollW: el.scrollWidth
                                        };
                                    });
                                    var res = {
                                        vw: window.innerWidth,
                                        vh: window.innerHeight,
                                        docScrollW: document.documentElement.scrollWidth,
                                        drawer: {
                                            left: drR.left,
                                            right: drR.right,
                                            top: drR.top,
                                            bottom: drR.bottom,
                                            clientW: dr.clientWidth,
                                            scrollW: dr.scrollWidth
                                        },
                                        title: {
                                            left: tR.left,
                                            right: tR.right,
                                            top: tR.top,
                                            bottom: tR.bottom,
                                            width: tR.width,
                                            height: tR.height
                                        },
                                        closeBtn: {
                                            left: xR.left,
                                            right: xR.right,
                                            top: xR.top,
                                            bottom: xR.bottom,
                                            width: xR.width,
                                            height: xR.height,
                                            whiteSpace: getComputedStyle(x).whiteSpace
                                        },
                                        dwRow: {
                                            left: rowR.left,
                                            right: rowR.right,
                                            top: rowR.top,
                                            bottom: rowR.bottom,
                                            clientW: row.clientWidth
                                        },
                                        fld: {
                                            left: fldR.left,
                                            right: fldR.right,
                                            top: fldR.top,
                                            bottom: fldR.bottom,
                                            width: fldR.width
                                        },
                                        noteInput: {
                                            left: inpR.left,
                                            right: inpR.right,
                                            top: inpR.top,
                                            bottom: inpR.bottom,
                                            width: inpR.width,
                                            clientW: inp.clientWidth,
                                            innerW: inpInnerW
                                        },
                                        saveBtn: {
                                            left: nbR.left,
                                            right: nbR.right,
                                            top: nbR.top,
                                            bottom: nbR.bottom,
                                            width: nbR.width,
                                            height: nbR.height
                                        },
                                        watchBtn: {
                                            text: watchBtn.textContent,
                                            left: sR.left,
                                            right: sR.right,
                                            top: sR.top,
                                            bottom: sR.bottom,
                                            width: sR.width,
                                            height: sR.height
                                        },
                                        noteErr: {
                                            left: errR.left,
                                            right: errR.right,
                                            top: errR.top,
                                            bottom: errR.bottom,
                                            width: errR.width,
                                            height: errR.height
                                        },
                                        kvs: kvs
                                    };
                                    if (errEl) {
                                        errEl.textContent = '';
                                    }
                                    return res;
                                }"""
                            )

                            dr = metrics["drawer"]
                            t = metrics["title"]
                            x = metrics["closeBtn"]
                            dw_row = metrics["dwRow"]
                            note_inp = metrics["noteInput"]
                            save_btn = metrics["saveBtn"]
                            watch_btn = metrics["watchBtn"]
                            note_err = metrics["noteErr"]

                            # Zero horizontal overflow on drawer and document
                            self.assertLessEqual(
                                dr["scrollW"],
                                dr["clientW"] + 1,
                                f"#drawer horizontal overflow at {vw}x{vh} @ {root_px} ({label}): {metrics}",
                            )
                            self.assertLessEqual(
                                metrics["docScrollW"],
                                vw + 1,
                                f"Document horizontal overflow at {vw}x{vh} @ {root_px} ({label}): {metrics}",
                            )

                            # #dwX stays completely inside #drawer and the viewport
                            self.assertGreater(x["width"], 0)
                            self.assertGreater(x["height"], 0)
                            self.assertGreaterEqual(x["left"], dr["left"] - 1.0, f"#dwX left outside #drawer: {metrics}")
                            self.assertLessEqual(x["right"], dr["right"] + 1.0, f"#dwX right outside #drawer: {metrics}")
                            self.assertLessEqual(x["right"], vw + 1.0, f"#dwX right outside viewport: {metrics}")
                            self.assertGreaterEqual(x["top"], dr["top"] - 1.0, f"#dwX top outside #drawer: {metrics}")
                            self.assertLessEqual(x["bottom"], dr["bottom"] + 1.0, f"#dwX bottom outside #drawer: {metrics}")
                            self.assertEqual(x["whiteSpace"], "nowrap")

                            # #dwX must not overlap #dwT
                            horiz_overlap = t["left"] < x["right"] - 0.5 and x["left"] < t["right"] - 0.5
                            vert_overlap = t["top"] < x["bottom"] - 0.5 and x["top"] < t["bottom"] - 0.5
                            self.assertFalse(
                                horiz_overlap and vert_overlap,
                                f"#dwX overlaps #dwT at {vw}x{vh} @ {root_px} ({label}): {metrics}",
                            )

                            # #dwN keeps usable inner width and stays inside #drawer
                            self.assertEqual(watch_btn["text"], expected_watch_label)
                            self.assertGreaterEqual(
                                note_inp["innerW"],
                                120.0,
                                f"#dwN inner width collapsed at {vw}x{vh} @ {root_px} ({label}): {note_inp}",
                            )
                            self.assertGreaterEqual(note_inp["left"], dr["left"] - 1.0, f"#dwN left outside #drawer: {note_inp}")
                            self.assertLessEqual(note_inp["right"], dr["right"] + 1.0, f"#dwN right outside #drawer: {note_inp}")
                            if vw <= 767:
                                # On mobile, .fld occupies full row width above #dwNB and #dwS
                                self.assertGreaterEqual(
                                    note_inp["width"],
                                    dw_row["clientW"] * 0.9,
                                    f"#dwN not full-width on mobile at {vw}x{vh} @ {root_px} ({label}): {note_inp} vs {dw_row}",
                                )
                                self.assertGreaterEqual(
                                    save_btn["top"],
                                    note_inp["bottom"] + 4.0,
                                    f"#dwNB should sit below #dwN with vertical gap at {vw}x{vh} @ {root_px}: {save_btn} vs {note_inp}",
                                )

                            # #dwNB and #dwS stay inside #drawer and viewport without overlapping
                            for btn_name, btn in (("#dwNB", save_btn), ("#dwS", watch_btn)):
                                self.assertGreater(btn["width"], 0)
                                self.assertGreater(btn["height"], 0)
                                self.assertGreaterEqual(btn["left"], dr["left"] - 1.0, f"{btn_name} left outside #drawer: {btn}")
                                self.assertLessEqual(btn["right"], dr["right"] + 1.0, f"{btn_name} right outside #drawer: {btn}")
                                self.assertLessEqual(btn["right"], vw + 1.0, f"{btn_name} right outside viewport: {btn}")

                            btn_h_overlap = save_btn["left"] < watch_btn["right"] - 0.5 and watch_btn["left"] < save_btn["right"] - 0.5
                            btn_v_overlap = save_btn["top"] < watch_btn["bottom"] - 0.5 and watch_btn["top"] < save_btn["bottom"] - 0.5
                            self.assertFalse(
                                btn_h_overlap and btn_v_overlap,
                                f"#dwNB and #dwS overlap at {vw}x{vh} @ {root_px} ({label}): {save_btn} vs {watch_btn}",
                            )
                            # When #dwS wraps onto a new line below #dwNB, preserve positive vertical spacing
                            if watch_btn["top"] >= save_btn["bottom"] - 1.0:
                                self.assertGreaterEqual(
                                    watch_btn["top"] - save_btn["bottom"],
                                    4.0,
                                    f"Wrapped #dwS lacks vertical gap below #dwNB at {vw}x{vh} @ {root_px} ({label}): {save_btn} vs {watch_btn}",
                                )

                            # #dwNErr aligns below the wrapped row and stays inside #drawer
                            self.assertGreater(note_err["height"], 0)
                            self.assertGreaterEqual(
                                note_err["top"],
                                max(save_btn["bottom"], watch_btn["bottom"]) - 0.5,
                                f"#dwNErr does not sit below .dwrow buttons at {vw}x{vh} @ {root_px} ({label}): {note_err}",
                            )
                            self.assertLessEqual(
                                note_err["right"],
                                dr["right"] + 1.0,
                                f"#dwNErr overflows #drawer right edge at {vw}x{vh} @ {root_px} ({label}): {note_err} vs {dr}",
                            )

                            # .kv .v values must not overflow #drawer
                            self.assertGreaterEqual(len(metrics["kvs"]), 2)
                            for kv in metrics["kvs"]:
                                self.assertLessEqual(
                                    kv["right"],
                                    dr["right"] + 1.0,
                                    f".kv .v overflows #drawer right edge at {vw}x{vh} @ {root_px} ({label}): {kv} vs {dr}",
                                )
                                self.assertLessEqual(
                                    kv["scrollW"],
                                    kv["clientW"] + 1,
                                    f".kv .v has internal horizontal overflow at {vw}x{vh} @ {root_px} ({label}): {kv}",
                                )

                            # Verify #dwX is actually clickable and closes #drawer
                            page.click("#dwX")
                            page.wait_for_function(
                                "() => getComputedStyle(document.getElementById('drawer')).display === 'none'",
                                timeout=3000,
                            )
            finally:
                ctx.close()

    def test_command_palette_wraps_long_ssids_without_horizontal_overflow(self):
        ssid_32 = "CORP_UPLINK_5GHZ_ENTERPRISE_0001"
        ssid_58 = "UltraLongUnbrokenEnterpriseWirelessSSIDName_01_5GHz_Secure"
        viewports = (
            (1280, 800),
            (600, 960),
            (360, 640),
        )
        for vw, vh in viewports:
            ctx, page = self._open_deck(vw, vh)
            try:
                page.route(
                    "**/api/contact*",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(
                            {
                                "key": "w:aa:bb:cc:dd:ee:02",
                                "facts": {
                                    "ssid": ssid_58,
                                    "bssid": "aa:bb:cc:dd:ee:02",
                                    "mhz": 5240,
                                    "chan": 48,
                                    "rssi": -58,
                                    "cipher": "WPA3-SAE",
                                },
                                "watch": False,
                                "note": "",
                                "active_days_7d": 1,
                                "hist": [],
                            }
                        ),
                    ),
                )
                page.evaluate(
                    """(ssids) => {
                        if (typeof pauseLiveLink === 'function') pauseLiveLink();
                        var now = Date.now() / 1000;
                        M = M || {};
                        M.state = {
                            wifi_src: 'wpa_ctrl',
                            ble: 'STANDBY',
                            gnss: 'STANDBY',
                            rtl_sdr: 'STANDBY',
                            lte_cells: []
                        };
                        M.wifi = [
                            {bssid: 'aa:bb:cc:dd:ee:01', ssid: ssids.s32, mhz: 5180, chan: 36, rssi: -52, cipher: 'WPA2-CCMP', first: now - 300, last: now - 1},
                            {bssid: 'aa:bb:cc:dd:ee:02', ssid: ssids.s58, mhz: 5240, chan: 48, rssi: -58, cipher: 'WPA3-SAE', first: now - 250, last: now - 2},
                            {bssid: '10:22:33:44:55:66', ssid: 'Studio_Guest_5G', mhz: 5745, chan: 149, rssi: -68, cipher: 'WPA2-CCMP', first: now - 120, last: now - 5}
                        ];
                        if (typeof render === 'function') render();
                    }""",
                    {"s32": ssid_32, "s58": ssid_58},
                )
                page.wait_for_timeout(80)

                for root_px in ("16px", "32px"):
                    with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px):
                        page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                        page.wait_for_timeout(80)
                        page.locator("#findBtn").click()
                        page.wait_for_selector("#pal", state="visible", timeout=5000)
                        page.wait_for_timeout(60)

                        m = page.evaluate(
                            """() => {
                                var pal = document.getElementById('pal');
                                var palL = document.getElementById('palL');
                                var ovh = pal.querySelector('.ovh');
                                var palX = document.getElementById('palX');
                                var palR = pal.getBoundingClientRect();
                                var ovhR = ovh.getBoundingClientRect();
                                var palXR = palX.getBoundingClientRect();
                                var rows = Array.from(palL.querySelectorAll('.pr')).map(function(el) {
                                    var r = el.getBoundingClientRect();
                                    return {
                                        text: el.textContent.trim(),
                                        dataK: el.getAttribute('data-k') || '',
                                        scrollW: el.scrollWidth,
                                        clientW: el.clientWidth,
                                        left: r.left,
                                        right: r.right,
                                        height: r.height
                                    };
                                });
                                return {
                                    palScrollW: pal.scrollWidth,
                                    palClientW: pal.clientWidth,
                                    palRect: { left: palR.left, right: palR.right },
                                    ovhRect: { left: ovhR.left, right: ovhR.right },
                                    palXRect: { left: palXR.left, right: palXR.right },
                                    rows: rows
                                };
                            }"""
                        )

                        self.assertLessEqual(
                            m["palScrollW"],
                            m["palClientW"] + 1,
                            f"#pal overflowed horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertGreaterEqual(
                            m["ovhRect"]["left"],
                            m["palRect"]["left"] - 1.0,
                            f".ovh overflowed #pal left at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["ovhRect"]["right"],
                            m["palRect"]["right"] + 1.0,
                            f".ovh overflowed #pal right at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertGreaterEqual(
                            m["palXRect"]["left"],
                            m["palRect"]["left"] - 1.0,
                            f"#palX overflowed #pal left at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["palXRect"]["right"],
                            m["palRect"]["right"] + 1.0,
                            f"#palX overflowed #pal right at {vw}x{vh} @ {root_px}: {m}",
                        )

                        row_texts = [r["text"] for r in m["rows"]]
                        self.assertTrue(any(ssid_32 in t for t in row_texts), f"Missing 32-char SSID row: {row_texts}")
                        self.assertTrue(any(ssid_58 in t for t in row_texts), f"Missing 58-char SSID row: {row_texts}")
                        for r in m["rows"]:
                            self.assertLessEqual(
                                r["scrollW"],
                                r["clientW"] + 1,
                                f".pr row overflowed horizontally at {vw}x{vh} @ {root_px}: {r}",
                            )

                        # Clicking a wrapped row must close #pal and open #drawer
                        target_row = page.locator("#palL .pr", has_text=ssid_58).first
                        target_row.click()
                        page.wait_for_selector("#drawer", state="visible", timeout=5000)
                        drawer_state = page.evaluate(
                            """() => ({
                                palDisplay: getComputedStyle(document.getElementById('pal')).display,
                                drawerDisplay: getComputedStyle(document.getElementById('drawer')).display,
                                drawerTitle: (document.getElementById('dwT') || {}).textContent || ''
                            })"""
                        )
                        self.assertEqual(drawer_state["palDisplay"], "none")
                        self.assertNotEqual(drawer_state["drawerDisplay"], "none")
                        self.assertIn(ssid_58.upper(), drawer_state["drawerTitle"])
                        # Close drawer before next subtest iteration
                        page.evaluate("() => { if (typeof closeDrawer === 'function') closeDrawer(); else document.getElementById('drawer').style.display = 'none'; }")
                        page.wait_for_timeout(40)
            finally:
                ctx.close()

    def test_operator_roster_wraps_long_callsigns_without_horizontal_overflow(self):
        operators = [
            {
                "name": "OPERATOR_HUD",
                "portrait": "/assets/operator_rig.webp",
                "video": "",
                "source": "local",
            },
            {
                "name": "GROK_1735325600_A1B2C3D4",
                "portrait": "/assets/grok_1735325600_a1b2c3d4.png",
                "video": "",
                "source": "grok",
            },
            {
                "name": "GROK_1735325600_CYBER_RECON_02",
                "portrait": "/assets/grok_1735325600_cyber_recon_02.png",
                "video": "",
                "source": "grok",
            },
        ]
        # 1x1 transparent PNG so portrait <img> loads cleanly without 404s
        tiny_png = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc`\x00\x01"
            b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        viewports = (
            (1280, 800),
            (600, 960),
            (360, 640),
        )
        for vw, vh in viewports:
            ctx, page = self._open_deck(vw, vh)
            try:
                active_state = {"active": dict(operators[0])}
                selected_calls = []

                def _handle_op_list(route):
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(
                            {
                                "ok": True,
                                "items": operators,
                                "active": active_state["active"],
                                "grok_ready": False,
                            }
                        ),
                    )

                def _handle_op_select(route):
                    payload = json.loads(route.request.post_data or "{}")
                    selected_calls.append(payload.get("name"))
                    active_state["active"] = payload
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps({"ok": True, "active": payload}),
                    )

                page.route("**/api/operator/list*", _handle_op_list)
                page.route("**/api/operator/select*", _handle_op_select)
                page.route(
                    "**/assets/grok_*.png*",
                    lambda route: route.fulfill(status=200, content_type="image/png", body=tiny_png),
                )

                for root_px, expected_font_px in (("16px", 11.0), ("32px", 22.0)):
                    with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px):
                        page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                        page.wait_for_timeout(80)

                        # Open Operator Studio drawer
                        page.evaluate("() => { if (typeof openOpDrawer === 'function') openOpDrawer(); else document.getElementById('opBtn').click(); }")
                        page.wait_for_selector("#opDrawer", state="visible", timeout=5000)
                        page.wait_for_function(
                            "() => document.querySelectorAll('#opRoster .op-card').length === 3",
                            timeout=5000,
                        )
                        page.wait_for_timeout(80)

                        m = page.evaluate(
                            """() => {
                                var dr = document.getElementById('opDrawer');
                                var roster = document.getElementById('opRoster');
                                var drR = dr.getBoundingClientRect();
                                var rR = roster.getBoundingClientRect();
                                var legacyCnCount = roster.querySelectorAll('.op-cn').length;
                                var cards = Array.from(roster.querySelectorAll('.op-card')).map(function(card) {
                                    var cr = card.getBoundingClientRect();
                                    var img = card.querySelector('img');
                                    var lbl = card.querySelector('.oc-n');
                                    var ir = img ? img.getBoundingClientRect() : null;
                                    var lr = lbl ? lbl.getBoundingClientRect() : null;
                                    var lcs = lbl ? getComputedStyle(lbl) : null;
                                    return {
                                        name: lbl ? lbl.textContent.trim() : '',
                                        active: card.classList.contains('on'),
                                        left: cr.left,
                                        right: cr.right,
                                        top: cr.top,
                                        bottom: cr.bottom,
                                        width: cr.width,
                                        height: cr.height,
                                        clientW: card.clientWidth,
                                        scrollW: card.scrollWidth,
                                        imgW: ir ? ir.width : 0,
                                        hasOcN: Boolean(lbl),
                                        labelFontPx: lcs ? parseFloat(lcs.fontSize) : 0,
                                        labelLeft: lr ? lr.left : 0,
                                        labelRight: lr ? lr.right : 0,
                                        labelClientW: lbl ? lbl.clientWidth : 0,
                                        labelScrollW: lbl ? lbl.scrollWidth : 0
                                    };
                                });
                                return {
                                    vw: window.innerWidth,
                                    docScrollW: document.documentElement.scrollWidth,
                                    drawer: {
                                        left: drR.left,
                                        right: drR.right,
                                        width: drR.width,
                                        clientW: dr.clientWidth,
                                        scrollW: dr.scrollWidth
                                    },
                                    roster: {
                                        left: rR.left,
                                        right: rR.right,
                                        width: rR.width,
                                        clientW: roster.clientWidth,
                                        scrollW: roster.scrollWidth
                                    },
                                    legacyCnCount: legacyCnCount,
                                    cards: cards
                                };
                            }"""
                        )

                        self.assertEqual(m["legacyCnCount"], 0, f"Found unstyled .op-cn elements: {m}")
                        self.assertEqual(len(m["cards"]), 3)

                        # Zero horizontal overflow on document, #opDrawer, and #opRoster
                        self.assertLessEqual(
                            m["docScrollW"],
                            vw + 1.0,
                            f"Document overflowed at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["drawer"]["scrollW"],
                            m["drawer"]["clientW"] + 1.0,
                            f"#opDrawer overflowed horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["drawer"]["right"],
                            vw + 1.0,
                            f"#opDrawer extended past viewport at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["roster"]["scrollW"],
                            m["roster"]["clientW"] + 1.0,
                            f"#opRoster overflowed horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )

                        for card in m["cards"]:
                            self.assertTrue(card["hasOcN"], f"Missing .oc-n label in card: {card}")
                            self.assertAlmostEqual(
                                card["labelFontPx"],
                                expected_font_px,
                                delta=0.15,
                                msg=f"Unexpected .oc-n font-size at {vw}x{vh} @ {root_px}: {card}",
                            )
                            self.assertGreaterEqual(
                                card["imgW"],
                                33.5,
                                f"Portrait thumbnail shrank below 34px at {vw}x{vh} @ {root_px}: {card}",
                            )
                            self.assertLessEqual(
                                card["scrollW"],
                                card["clientW"] + 1.0,
                                f".op-card internal horizontal overflow at {vw}x{vh} @ {root_px}: {card}",
                            )
                            self.assertLessEqual(
                                card["right"],
                                m["drawer"]["right"] + 1.0,
                                f".op-card overflowed #opDrawer right edge at {vw}x{vh} @ {root_px}: {card} vs {m['drawer']}",
                            )
                            self.assertLessEqual(
                                card["labelRight"],
                                card["right"] + 1.0,
                                f".oc-n overflowed .op-card right edge at {vw}x{vh} @ {root_px}: {card}",
                            )
                            self.assertLessEqual(
                                card["labelScrollW"],
                                card["labelClientW"] + 1.0,
                                f".oc-n internal horizontal overflow at {vw}x{vh} @ {root_px}: {card}",
                            )

                        # On wide desktop at 100%, short card should not stretch to full drawer width
                        if vw == 1280 and root_px == "16px":
                            hud_card = next(c for c in m["cards"] if c["name"] == "OPERATOR_HUD")
                            self.assertLess(
                                hud_card["width"],
                                m["roster"]["width"] * 0.6,
                                f"Short card stretched unnecessarily on desktop: {hud_card} vs {m['roster']}",
                            )

                        # Clicking a wrapped card must select that operator and mark it .on
                        target_name = "GROK_1735325600_CYBER_RECON_02"
                        page.locator("#opRoster .op-card", has_text=target_name).first.click()
                        page.wait_for_function(
                            """(name) => {
                                var onCard = document.querySelector('#opRoster .op-card.on .oc-n');
                                return Boolean(onCard && onCard.textContent.trim() === name);
                            }""",
                            arg=target_name,
                            timeout=5000,
                        )
                        self.assertIn(target_name, selected_calls)

                        # Reset active operator & close drawer before next subtest iteration
                        active_state["active"] = dict(operators[0])
                        page.click("#opDrwX")
                        page.wait_for_function(
                            "() => getComputedStyle(document.getElementById('opDrawer')).display === 'none'",
                            timeout=3000,
                        )
            finally:
                ctx.close()

    def test_amap_room_labels_scale_without_overlap_or_clipping_at_100_and_200_percent(self):
        viewports = (
            (360, 640),
            (600, 960),
            (960, 600),
            (1280, 800),
        )
        for vw, vh in viewports:
            ctx, page = self._open_map(vw, vh)
            try:
                for root_px, scale in (("16px", 1.0), ("32px", 2.0)):
                    with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px):
                        page.evaluate(
                            """(sz) => {
                                document.documentElement.style.fontSize = sz;
                                window.dispatchEvent(new Event('resize'));
                            }""",
                            root_px,
                        )
                        page.wait_for_timeout(80)

                        metrics = page.evaluate(
                            """() => {
                                var core = window.amap && window.amap.core;
                                var svg = document.getElementById('svg');
                                var svgR = svg.getBoundingClientRect();
                                var rooms = core.L.rooms.map(function(r) {
                                    var els = core._roomEls[r.id];
                                    var c = core.centroid(r.p);
                                    var xs = [];
                                    for (var i = 0, j = r.p.length - 1; i < r.p.length; j = i++) {
                                        var xi = r.p[i][0], yi = r.p[i][1];
                                        var xj = r.p[j][0], yj = r.p[j][1];
                                        if ((yi > c.y) !== (yj > c.y)) {
                                            xs.push(xi + (c.y - yi) * (xj - xi) / (yj - yi));
                                        }
                                    }
                                    xs.sort(function(a, b) { return a - b; });
                                    var leftX = Math.min.apply(null, r.p.map(function(q) { return q[0]; }));
                                    var rightX = Math.max.apply(null, r.p.map(function(q) { return q[0]; }));
                                    for (var k = 0; k + 1 < xs.length; k += 2) {
                                        if (xs[k] <= c.x && c.x <= xs[k + 1]) {
                                            leftX = xs[k];
                                            rightX = xs[k + 1];
                                            break;
                                        }
                                    }
                                    var minY = Math.min.apply(null, r.p.map(function(q) { return q[1]; }));
                                    var maxY = Math.max.apply(null, r.p.map(function(q) { return q[1]; }));
                                    var lb = els.lab.getBBox();
                                    var sb = els.stat.getBBox();
                                    var lr = els.lab.getBoundingClientRect();
                                    var sr = els.stat.getBoundingClientRect();
                                    return {
                                        id: r.id,
                                        name: r.name,
                                        cx: c.x,
                                        cy: c.y,
                                        leftX: leftX,
                                        rightX: rightX,
                                        minY: minY,
                                        maxY: maxY,
                                        labY: parseFloat(els.lab.getAttribute('y')),
                                        statY: parseFloat(els.stat.getAttribute('y')),
                                        labTextLength: els.lab.getAttribute('textLength'),
                                        labLengthAdjust: els.lab.getAttribute('lengthAdjust'),
                                        statTextLength: els.stat.getAttribute('textLength'),
                                        statLengthAdjust: els.stat.getAttribute('lengthAdjust'),
                                        labBox: { x: lb.x, y: lb.y, w: lb.width, h: lb.height },
                                        statBox: { x: sb.x, y: sb.y, w: sb.width, h: sb.height },
                                        labRect: { left: lr.left, right: lr.right, top: lr.top, bottom: lr.bottom },
                                        statRect: { left: sr.left, right: sr.right, top: sr.top, bottom: sr.bottom }
                                    };
                                });
                                return {
                                    svgRect: { left: svgR.left, right: svgR.right, top: svgR.top, bottom: svgR.bottom },
                                    rooms: rooms
                                };
                            }"""
                        )

                        svg_rect = metrics["svgRect"]
                        rooms = metrics["rooms"]
                        self.assertEqual(len(rooms), 8, f"Expected 8 rooms, got {len(rooms)}")

                        for rm in rooms:
                            lb = rm["labBox"]
                            sb = rm["statBox"]
                            lr = rm["labRect"]
                            sr = rm["statRect"]

                            # Zero vertical overlap between .roomlab and .roomstat
                            self.assertLessEqual(
                                lb["y"] + lb["h"],
                                sb["y"] + 0.01,
                                f"Vertical SVG overlap in {rm['id']} at {vw}x{vh} @ {root_px}: {rm}",
                            )
                            self.assertLessEqual(
                                lr["bottom"],
                                sr["top"] + 0.5,
                                f"Vertical screen overlap in {rm['id']} at {vw}x{vh} @ {root_px}: {rm}",
                            )

                            # Both labels stay within their room polygon horizontal & vertical bounds
                            for label_name, box in (("roomlab", lb), ("roomstat", sb)):
                                self.assertGreaterEqual(
                                    box["x"],
                                    rm["leftX"] - 0.5,
                                    f"{label_name} overflowed polygon left in {rm['id']} at {vw}x{vh} @ {root_px}: {rm}",
                                )
                                self.assertLessEqual(
                                    box["x"] + box["w"],
                                    rm["rightX"] + 0.5,
                                    f"{label_name} overflowed polygon right in {rm['id']} at {vw}x{vh} @ {root_px}: {rm}",
                                )
                                self.assertGreaterEqual(
                                    box["y"],
                                    rm["minY"] - 0.5,
                                    f"{label_name} overflowed polygon top in {rm['id']} at {vw}x{vh} @ {root_px}: {rm}",
                                )
                                self.assertLessEqual(
                                    box["y"] + box["h"],
                                    rm["maxY"] + 0.5,
                                    f"{label_name} overflowed polygon bottom in {rm['id']} at {vw}x{vh} @ {root_px}: {rm}",
                                )

                            # Both labels stay inside #svg without clipping
                            for label_name, rect in (("roomlab", lr), ("roomstat", sr)):
                                self.assertGreaterEqual(
                                    rect["left"],
                                    svg_rect["left"] - 0.5,
                                    f"{label_name} clipped left of #svg in {rm['id']} at {vw}x{vh} @ {root_px}: {rm} vs {svg_rect}",
                                )
                                self.assertLessEqual(
                                    rect["right"],
                                    svg_rect["right"] + 0.5,
                                    f"{label_name} clipped right of #svg in {rm['id']} at {vw}x{vh} @ {root_px}: {rm} vs {svg_rect}",
                                )
                                self.assertGreaterEqual(
                                    rect["top"],
                                    svg_rect["top"] - 0.5,
                                    f"{label_name} clipped top of #svg in {rm['id']} at {vw}x{vh} @ {root_px}: {rm} vs {svg_rect}",
                                )
                                self.assertLessEqual(
                                    rect["bottom"],
                                    svg_rect["bottom"] + 0.5,
                                    f"{label_name} clipped bottom of #svg in {rm['id']} at {vw}x{vh} @ {root_px}: {rm} vs {svg_rect}",
                                )

                            if scale == 1.0:
                                self.assertAlmostEqual(
                                    rm["labY"],
                                    rm["cy"] - 6.0,
                                    delta=0.1,
                                    msg=f"100% baseline changed for {rm['id']}: {rm}",
                                )
                                self.assertAlmostEqual(
                                    rm["statY"],
                                    rm["cy"] + 18.0,
                                    delta=0.1,
                                    msg=f"100% stat baseline changed for {rm['id']}: {rm}",
                                )
                                if rm["id"] in ("living_room", "hallway", "kitchen"):
                                    self.assertIsNone(
                                        rm["labTextLength"],
                                        f"Expected natural spacing at 100% for {rm['id']}: {rm}",
                                    )
                            else:
                                if rm["id"] == "patio":
                                    self.assertIsNotNone(
                                        rm["labTextLength"],
                                        f"Expected Enclosed Patio textLength clamp at 200%: {rm}",
                                    )
                                    self.assertEqual(rm["labLengthAdjust"], "spacingAndGlyphs")

                # Verify dynamic .roomstat updates clamp when long and clear textLength when short
                if (vw, vh) == (1280, 800):
                    dyn = page.evaluate(
                        """() => {
                            var core = window.amap.core;
                            document.documentElement.style.fontSize = '32px';
                            core.layoutRoomLabels();
                            var closet = core._roomEls.closet;
                            // Add a temporary lit lamp inside Closet (x=325, y=100) with 100% brightness
                            var testEnt = 'light.closet_test_clamp';
                            core.L.lights.push({ e: testEnt, x: 325, y: 100, kind: 'spot' });
                            core.states[testEnt] = { entity_id: testEnt, state: 'on', attributes: { brightness: 255 } };
                            core.paintRoomsDynamic();
                            var longText = closet.stat.textContent;
                            var longTL = closet.stat.getAttribute('textLength');
                            var longBox = closet.stat.getBBox();

                            // Turn lamp off -> short "0/1" should fit naturally and remove textLength
                            core.states[testEnt] = { entity_id: testEnt, state: 'off', attributes: {} };
                            core.paintRoomsDynamic();
                            var shortText = closet.stat.textContent;
                            var shortTL = closet.stat.getAttribute('textLength');
                            var shortLA = closet.stat.getAttribute('lengthAdjust');
                            return {
                                longText: longText,
                                longTL: longTL,
                                longBoxLeft: longBox.x,
                                longBoxRight: longBox.x + longBox.width,
                                shortText: shortText,
                                shortTL: shortTL,
                                shortLA: shortLA
                            };
                        }"""
                    )
                    self.assertIn("100%", dyn["longText"])
                    self.assertIsNotNone(dyn["longTL"], f"Expected Closet long .roomstat to clamp at 200%: {dyn}")
                    self.assertGreaterEqual(dyn["longBoxLeft"], 250.0 - 0.5, f"Closet .roomstat overflowed left: {dyn}")
                    self.assertLessEqual(dyn["longBoxRight"], 400.0 + 0.5, f"Closet .roomstat overflowed right: {dyn}")
                    self.assertEqual(dyn["shortText"], "0/1")
                    self.assertIsNone(dyn["shortTL"], f"Expected Closet short .roomstat to clear textLength: {dyn}")
                    self.assertIsNone(dyn["shortLA"], f"Expected Closet short .roomstat to clear lengthAdjust: {dyn}")
            finally:
                ctx.close()

    def test_forensics_export_headers_wrap_without_horizontal_overflow(self):
        exports_payload = {
            "exports": [
                {
                    "dir": "2026-12-28_00-00-00_utc_nightly_rf_bundle",
                    "tables": {
                        "cells": [142, 4096],
                        "phy": [980, 16384],
                        "mib": [54, 2048],
                        "paging": [12, 512],
                        "events": [310, 8192],
                        "wifi": [425, 12288],
                        "gnss": [0, 0],
                    },
                },
                {
                    "dir": "20261228_000000",
                    "tables": {
                        "cells": [142, 4096],
                        "phy": [980, 16384],
                        "wifi": [425, 12288],
                    },
                },
            ],
            "returned": 2,
            "total": 2,
        }

        for vw, vh in ((320, 568), (360, 640)):
            ctx, page = self._open_deck(vw, vh)
            try:
                page.route(
                    "**/api/exports*",
                    lambda route: route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(exports_payload),
                    ),
                )
                page.evaluate(
                    """() => {
                        var tab = document.querySelector('#tabs .tab[data-v="fx"]');
                        if (tab) tab.click();
                    }"""
                )
                page.wait_for_function(
                    "() => document.querySelectorAll('#exportsList .card').length === 2",
                    timeout=5000,
                )

                for root_px in ("16px", "32px"):
                    with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px):
                        page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                        page.wait_for_timeout(80)

                        m = page.evaluate(
                            """() => {
                                var vfx = document.getElementById('v-fx');
                                var list = document.getElementById('exportsList');
                                var outerH2 = list && list.parentElement ? list.parentElement.querySelector(':scope > .h2') : null;
                                var cards = Array.from(list.querySelectorAll('.card')).map(function(card) {
                                    var h2 = card.querySelector('.h2');
                                    var cr = card.getBoundingClientRect();
                                    var hr = h2.getBoundingClientRect();
                                    var hcs = getComputedStyle(h2);
                                    var btns = Array.from(card.querySelectorAll('.btn.sm')).map(function(btn) {
                                        var br = btn.getBoundingClientRect();
                                        return {
                                            text: btn.textContent.trim(),
                                            left: br.left,
                                            right: br.right,
                                            clientW: btn.clientWidth,
                                            scrollW: btn.scrollWidth
                                        };
                                    });
                                    return {
                                        slug: h2.textContent.trim(),
                                        cardLeft: cr.left,
                                        cardRight: cr.right,
                                        cardClientW: card.clientWidth,
                                        cardScrollW: card.scrollWidth,
                                        h2Left: hr.left,
                                        h2Right: hr.right,
                                        h2Height: hr.height,
                                        h2ClientW: h2.clientWidth,
                                        h2ScrollW: h2.scrollWidth,
                                        h2Display: hcs.display,
                                        h2LineHeight: parseFloat(hcs.lineHeight),
                                        btns: btns
                                    };
                                });
                                return {
                                    vw: window.innerWidth,
                                    docScrollW: document.documentElement.scrollWidth,
                                    vfxClientW: vfx.clientWidth,
                                    vfxScrollW: vfx.scrollWidth,
                                    listClientW: list.clientWidth,
                                    listScrollW: list.scrollWidth,
                                    outerH2Display: outerH2 ? getComputedStyle(outerH2).display : '',
                                    cards: cards
                                };
                            }"""
                        )

                        self.assertLessEqual(
                            m["docScrollW"],
                            vw + 0.5,
                            f"Document overflowed at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["vfxScrollW"],
                            m["vfxClientW"],
                            f"#v-fx overflowed horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["listScrollW"],
                            m["listClientW"],
                            f"#exportsList overflowed horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertEqual(
                            m["outerH2Display"],
                            "flex",
                            f"Outer EXPORT BUNDLES .h2 should remain display:flex at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertEqual(len(m["cards"]), 2)

                        for card in m["cards"]:
                            self.assertEqual(
                                card["h2Display"],
                                "block",
                                f"Export card .h2 should use display:block for {card['slug']}: {card}",
                            )
                            self.assertLessEqual(
                                card["h2ScrollW"],
                                card["h2ClientW"],
                                f".h2 overflowed horizontally for {card['slug']} at {vw}x{vh} @ {root_px}: {card}",
                            )
                            self.assertLessEqual(
                                card["cardScrollW"],
                                card["cardClientW"],
                                f".card overflowed horizontally for {card['slug']} at {vw}x{vh} @ {root_px}: {card}",
                            )
                            self.assertLessEqual(
                                card["h2Right"],
                                card["cardRight"] + 0.5,
                                f".h2 right edge exceeded .card for {card['slug']} at {vw}x{vh} @ {root_px}: {card}",
                            )
                            for btn in card["btns"]:
                                self.assertLessEqual(
                                    btn["right"],
                                    card["cardRight"] + 0.5,
                                    f"CSV button overflowed .card for {card['slug']} at {vw}x{vh} @ {root_px}: {btn}",
                                )

                        long_card, short_card = m["cards"]
                        self.assertEqual(long_card["slug"], "2026-12-28_00-00-00_utc_nightly_rf_bundle")
                        self.assertEqual(short_card["slug"], "20261228_000000")
                        if root_px == "32px":
                            self.assertGreater(
                                long_card["h2Height"],
                                long_card["h2LineHeight"] * 1.5,
                                f"Expected long export slug to wrap onto multiple lines at {vw}x{vh} @ 32px: {long_card}",
                            )
                            self.assertLess(
                                short_card["h2Height"],
                                short_card["h2LineHeight"] * 1.5,
                                f"Expected short timestamp slug to remain on one line at {vw}x{vh} @ 32px: {short_card}",
                            )
            finally:
                ctx.close()

    def test_amap_sheet_sliders_zero_overlap_and_clipping_at_100_and_200pct(self):
        viewports = ((320, 568), (360, 640), (600, 960), (960, 600))
        tol = 1.0
        for vw, vh in viewports:
            ctx, page = self._open_map(vw, vh)
            try:
                page.evaluate(
                    """() => {
                        var st = document.createElement('style');
                        st.textContent = '.amap, .amap * { transition: none !important; }';
                        document.head.appendChild(st);
                        var core = window.amap.core;
                        var ent = core.states['light.living_room_lr1'];
                        if (ent && ent.attributes) {
                            ent.attributes.brightness = 255;
                            ent.attributes.supported_color_modes = ['color_temp', 'hs'];
                            ent.attributes.color_temp_kelvin = 6500;
                            ent.attributes.hs_color = [240, 100];
                        }
                    }"""
                )
                for root_px in ("16px", "32px"):
                    with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px):
                        page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                        page.wait_for_timeout(60)

                        # 1. Light sheet: #barB, #barK, #barH, #barS
                        page.evaluate("() => window.amap.core.openLightSheet('light.living_room_lr1')")
                        for sel in ("#barB", "#barK", "#barH", "#barS"):
                            page.wait_for_selector(f"#sheet.show {sel}", timeout=5000)

                        light_metrics = page.evaluate(
                            """() => ['#barB', '#barK', '#barH', '#barS'].map(sel => {
                                var bar = document.querySelector(sel);
                                var cap = bar.querySelector('.cap');
                                var pct = bar.querySelector('.pct');
                                var br = bar.getBoundingClientRect();
                                var cr = cap.getBoundingClientRect();
                                var pr = pct.getBoundingClientRect();
                                var overlapW = Math.max(0, Math.min(cr.right, pr.right) - Math.max(cr.left, pr.left));
                                var overlapH = Math.max(0, Math.min(cr.bottom, pr.bottom) - Math.max(cr.top, pr.top));
                                return {
                                    sel: sel,
                                    barW: br.width,
                                    barH: br.height,
                                    overlapW: overlapW,
                                    overlapH: overlapH,
                                    capInside: cr.left >= br.left - 1 && cr.right <= br.right + 1 && cr.top >= br.top - 1 && cr.bottom <= br.bottom + 1,
                                    pctInside: pr.left >= br.left - 1 && pr.right <= br.right + 1 && pr.top >= br.top - 1 && pr.bottom <= br.bottom + 1,
                                    capScrollOk: cap.scrollWidth <= cap.clientWidth + 1,
                                    pctScrollOk: pct.scrollWidth <= pct.clientWidth + 1,
                                    capPos: getComputedStyle(cap).position,
                                    pctPos: getComputedStyle(pct).position,
                                    capZ: parseInt(getComputedStyle(cap).zIndex || '0', 10),
                                    pctZ: parseInt(getComputedStyle(pct).zIndex || '0', 10)
                                };
                            })"""
                        )
                        for m in light_metrics:
                            self.assertTrue(
                                m["overlapW"] <= 0.5 or m["overlapH"] <= 0.5,
                                f"Label overlap on {m['sel']} at {vw}x{vh} @ {root_px}: {m}",
                            )
                            self.assertTrue(m["capInside"], f".cap clipped on {m['sel']} at {vw}x{vh} @ {root_px}: {m}")
                            self.assertTrue(m["pctInside"], f".pct clipped on {m['sel']} at {vw}x{vh} @ {root_px}: {m}")
                            self.assertTrue(m["capScrollOk"], f".cap text overflow on {m['sel']} at {vw}x{vh} @ {root_px}: {m}")
                            self.assertTrue(m["pctScrollOk"], f".pct text overflow on {m['sel']} at {vw}x{vh} @ {root_px}: {m}")
                            self.assertEqual(m["capPos"], "relative")
                            self.assertEqual(m["pctPos"], "relative")
                            self.assertEqual(m["capZ"], 2)
                            self.assertEqual(m["pctZ"], 2)
                            self.assertGreaterEqual(m["barH"], 44.0)

                        # Verify Close button remains reachable via vertical scroll inside #sheet
                        close_ok = page.evaluate(
                            """() => {
                                var sheet = document.getElementById('sheet');
                                var btn = sheet.querySelector('button[data-act="close"]');
                                btn.scrollIntoView({ block: 'nearest' });
                                var sr = sheet.getBoundingClientRect();
                                var br = btn.getBoundingClientRect();
                                return br.top >= sr.top - 1 && br.bottom <= sr.bottom + 1;
                            }"""
                        )
                        self.assertTrue(close_ok, f"Close button unreachable at {vw}x{vh} @ {root_px}")

                        # 2. Room sheet: #barR
                        page.evaluate("() => window.amap.core.openRoomSheet(window.amap.core.L.rooms[0].id)")
                        page.wait_for_selector("#sheet.show #barR", timeout=5000)

                        rm = page.evaluate(
                            """() => {
                                var bar = document.querySelector('#barR');
                                var cap = bar.querySelector('.cap');
                                var pct = bar.querySelector('.pct');
                                var br = bar.getBoundingClientRect();
                                var cr = cap.getBoundingClientRect();
                                var pr = pct.getBoundingClientRect();
                                var overlapW = Math.max(0, Math.min(cr.right, pr.right) - Math.max(cr.left, pr.left));
                                var overlapH = Math.max(0, Math.min(cr.bottom, pr.bottom) - Math.max(cr.top, pr.top));
                                return {
                                    barW: br.width,
                                    barH: br.height,
                                    overlapW: overlapW,
                                    overlapH: overlapH,
                                    capInside: cr.left >= br.left - 1 && cr.right <= br.right + 1 && cr.top >= br.top - 1 && cr.bottom <= br.bottom + 1,
                                    pctInside: pr.left >= br.left - 1 && pr.right <= br.right + 1 && pr.top >= br.top - 1 && pr.bottom <= br.bottom + 1,
                                    capScrollOk: cap.scrollWidth <= cap.clientWidth + 1,
                                    pctScrollOk: pct.scrollWidth <= pct.clientWidth + 1,
                                    sheetRight: document.getElementById('sheet').getBoundingClientRect().right,
                                    vw: window.innerWidth
                                };
                            }"""
                        )
                        self.assertTrue(
                            rm["overlapW"] <= 0.5 or rm["overlapH"] <= 0.5,
                            f"Label overlap on #barR at {vw}x{vh} @ {root_px}: {rm}",
                        )
                        self.assertTrue(rm["capInside"], f".cap clipped on #barR at {vw}x{vh} @ {root_px}: {rm}")
                        self.assertTrue(rm["pctInside"], f".pct clipped on #barR at {vw}x{vh} @ {root_px}: {rm}")
                        self.assertTrue(rm["capScrollOk"], f".cap text overflow on #barR at {vw}x{vh} @ {root_px}: {rm}")
                        self.assertTrue(rm["pctScrollOk"], f".pct text overflow on #barR at {vw}x{vh} @ {root_px}: {rm}")
                        self.assertLessEqual(rm["sheetRight"], rm["vw"] + tol)
            finally:
                ctx.close()

    def test_lte_ring_list_kv_keys_wrap_without_overflow(self):
        ring_entries = [
            {"name": "cap_20261230_040000.pcap.dlf", "size": 5242880},
            {"name": "usb__cap_20261230_040000.pcap.dlf", "size": 10485760},
        ]
        viewports = ((320, 568), (360, 640))
        for vw, vh in viewports:
            ctx, page = self._open_deck(vw, vh)
            try:
                page.evaluate(
                    """(entries) => {
                        if (typeof pauseLiveLink === 'function') pauseLiveLink();
                        if (typeof setView === 'function') {
                            setView('lte');
                        } else {
                            var tab = document.querySelector('#tabs .tab[data-v="lte"]');
                            if (tab) tab.click();
                        }
                        if (typeof M === 'object' && M) {
                            M.ring = entries;
                        }
                        if (typeof renderLte === 'function') renderLte();
                    }""",
                    ring_entries,
                )
                page.wait_for_function(
                    "() => document.querySelectorAll('#ringList .k').length === 2",
                    timeout=5000,
                )

                for root_px in ("16px", "32px"):
                    with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px):
                        page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                        page.wait_for_timeout(80)

                        m = page.evaluate(
                            """() => {
                                var vlte = document.getElementById('v-lte');
                                var ringList = document.getElementById('ringList');
                                var rlRect = ringList.getBoundingClientRect();
                                var keys = Array.from(ringList.querySelectorAll('.k')).map(function(el) {
                                    var r = el.getBoundingClientRect();
                                    return {
                                        text: el.textContent.trim(),
                                        clientW: el.clientWidth,
                                        scrollW: el.scrollWidth,
                                        left: r.left,
                                        right: r.right,
                                        height: r.height
                                    };
                                });
                                var decKeys = Array.from(document.querySelectorAll('#decStats .k')).map(function(el) {
                                    var r = el.getBoundingClientRect();
                                    var cs = getComputedStyle(el);
                                    return {
                                        text: el.textContent.trim(),
                                        clientW: el.clientWidth,
                                        scrollW: el.scrollWidth,
                                        height: r.height,
                                        lineHeight: parseFloat(cs.lineHeight) || (parseFloat(cs.fontSize) * 1.2)
                                    };
                                });
                                return {
                                    vw: window.innerWidth,
                                    docScrollW: document.documentElement.scrollWidth,
                                    vlteClientW: vlte.clientWidth,
                                    vlteScrollW: vlte.scrollWidth,
                                    ringClientW: ringList.clientWidth,
                                    ringScrollW: ringList.scrollWidth,
                                    ringRight: rlRect.right,
                                    keys: keys,
                                    decKeys: decKeys
                                };
                            }"""
                        )

                        self.assertLessEqual(
                            m["docScrollW"],
                            vw + 0.5,
                            f"Document overflowed horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertLessEqual(
                            m["ringScrollW"],
                            m["ringClientW"],
                            f"#ringList overflowed horizontally at {vw}x{vh} @ {root_px}: {m}",
                        )
                        self.assertEqual(len(m["keys"]), 2)
                        for k in m["keys"]:
                            self.assertLessEqual(
                                k["scrollW"],
                                k["clientW"],
                                f"#ringList .kv .k overflowed horizontally for {k['text']} at {vw}x{vh} @ {root_px}: {k}",
                            )
                            self.assertLessEqual(
                                k["right"],
                                m["ringRight"] + 0.5,
                                f"#ringList .kv .k exceeded container right edge for {k['text']} at {vw}x{vh} @ {root_px}: {k}",
                            )
                        # Verify short .kv .k labels in #decStats remain single-line and non-overflowing
                        sim_keys = [k for k in m["decKeys"] if k["text"] == "SIM"]
                        self.assertEqual(len(sim_keys), 1, f"Expected SIM key in #decStats: {m['decKeys']}")
                        self.assertLessEqual(sim_keys[0]["scrollW"], sim_keys[0]["clientW"])
                        self.assertLess(
                            sim_keys[0]["height"],
                            sim_keys[0]["lineHeight"] * 1.5,
                            f"Short label 'SIM' wrapped unexpectedly at {vw}x{vh} @ {root_px}: {sim_keys[0]}",
                        )
            finally:
                ctx.close()

    def test_amap_edit_mode_lamp_labels_zero_overlap_at_100_and_200pct(self):
        viewports = (
            (320, 568),
            (360, 640),
            (600, 960),
            (960, 600),
            (1280, 800),
        )
        for vw, vh in viewports:
            ctx, page = self._open_map(vw, vh)
            try:
                # Turn all 17 default lights on at 100% brightness and enter edit mode
                page.evaluate(
                    """() => {
                        var st = document.createElement('style');
                        st.textContent = '.amap, .amap * { transition: none !important; }';
                        document.head.appendChild(st);
                        var core = window.amap.core;
                        core.L.lights.forEach(function(l) {
                            core.states[l.e] = {
                                entity_id: l.e,
                                state: 'on',
                                attributes: {
                                    friendly_name: core.nameFor(l.e),
                                    brightness: 255
                                }
                            };
                        });
                        core.setEdit(true);
                    }"""
                )
                page.wait_for_selector(".amap.edit", timeout=5000)

                for root_px, expected_font_px in (("16px", 11.0), ("32px", 22.0)):
                    with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px):
                        page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                        page.wait_for_timeout(100)

                        metrics = page.evaluate(
                            """() => {
                                var core = window.amap.core;
                                var svg = document.getElementById('svg');
                                var svgR = svg.getBoundingClientRect();
                                var lamps = core.L.lights.map(function(l) {
                                    var lbl = core._lampEls[l.e].lbl;
                                    var b = lbl.getBBox();
                                    var r = lbl.getBoundingClientRect();
                                    var cs = getComputedStyle(lbl);
                                    return {
                                        e: l.e,
                                        text: lbl.textContent,
                                        opacity: parseFloat(cs.opacity),
                                        fontSize: parseFloat(cs.fontSize),
                                        textLength: lbl.getAttribute('textLength'),
                                        lengthAdjust: lbl.getAttribute('lengthAdjust'),
                                        anchor: lbl.getAttribute('text-anchor'),
                                        box: { x: b.x, y: b.y, w: b.width, h: b.height },
                                        rect: { left: r.left, right: r.right, top: r.top, bottom: r.bottom }
                                    };
                                });
                                var rooms = [];
                                core.L.rooms.forEach(function(rm) {
                                    var els = core._roomEls[rm.id];
                                    if (!els) return;
                                    ['lab', 'stat'].forEach(function(k) {
                                        var el = els[k];
                                        if (!el || !el.textContent) return;
                                        var b = el.getBBox();
                                        var r = el.getBoundingClientRect();
                                        rooms.push({
                                            id: rm.id + '.' + k,
                                            text: el.textContent,
                                            box: { x: b.x, y: b.y, w: b.width, h: b.height },
                                            rect: { left: r.left, right: r.right, top: r.top, bottom: r.bottom }
                                        });
                                    });
                                });
                                function boxOverlap(a, b) {
                                    var ix = Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x);
                                    var iy = Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y);
                                    return ix > 0.01 && iy > 0.01 ? ix * iy : 0;
                                }
                                function rectOverlap(a, b) {
                                    var ix = Math.min(a.right, b.right) - Math.max(a.left, b.left);
                                    var iy = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
                                    return ix > 0.25 && iy > 0.25 ? ix * iy : 0;
                                }
                                var lampSvgOverlaps = [];
                                var lampScreenOverlaps = [];
                                var roomSvgOverlaps = [];
                                var roomScreenOverlaps = [];
                                for (var i = 0; i < lamps.length; i++) {
                                    for (var j = i + 1; j < lamps.length; j++) {
                                        if (boxOverlap(lamps[i].box, lamps[j].box) > 0) {
                                            lampSvgOverlaps.push([lamps[i].e, lamps[j].e]);
                                        }
                                        if (rectOverlap(lamps[i].rect, lamps[j].rect) > 0) {
                                            lampScreenOverlaps.push([lamps[i].e, lamps[j].e]);
                                        }
                                    }
                                    for (var k = 0; k < rooms.length; k++) {
                                        if (boxOverlap(lamps[i].box, rooms[k].box) > 0) {
                                            roomSvgOverlaps.push([lamps[i].e, rooms[k].id]);
                                        }
                                        if (rectOverlap(lamps[i].rect, rooms[k].rect) > 0) {
                                            roomScreenOverlaps.push([lamps[i].e, rooms[k].id]);
                                        }
                                    }
                                }
                                return {
                                    svgRect: { left: svgR.left, right: svgR.right, top: svgR.top, bottom: svgR.bottom },
                                    lamps: lamps,
                                    lampSvgOverlaps: lampSvgOverlaps,
                                    lampScreenOverlaps: lampScreenOverlaps,
                                    roomSvgOverlaps: roomSvgOverlaps,
                                    roomScreenOverlaps: roomScreenOverlaps
                                };
                            }"""
                        )

                        self.assertEqual(len(metrics["lamps"]), 17)
                        self.assertEqual(
                            metrics["lampSvgOverlaps"],
                            [],
                            f"Lamp-vs-lamp SVG overlaps at {vw}x{vh} @ {root_px}: {metrics['lampSvgOverlaps']}",
                        )
                        self.assertEqual(
                            metrics["lampScreenOverlaps"],
                            [],
                            f"Lamp-vs-lamp screen overlaps at {vw}x{vh} @ {root_px}: {metrics['lampScreenOverlaps']}",
                        )
                        self.assertEqual(
                            metrics["roomSvgOverlaps"],
                            [],
                            f"Lamp-vs-room SVG overlaps at {vw}x{vh} @ {root_px}: {metrics['roomSvgOverlaps']}",
                        )
                        self.assertEqual(
                            metrics["roomScreenOverlaps"],
                            [],
                            f"Lamp-vs-room screen overlaps at {vw}x{vh} @ {root_px}: {metrics['roomScreenOverlaps']}",
                        )

                        svg_rect = metrics["svgRect"]
                        for lp in metrics["lamps"]:
                            self.assertAlmostEqual(lp["opacity"], 1.0, delta=0.01, msg=f"Hidden label in edit mode: {lp}")
                            self.assertAlmostEqual(
                                lp["fontSize"],
                                expected_font_px,
                                delta=0.1,
                                msg=f"Unexpected .lbl fontSize at {vw}x{vh} @ {root_px}: {lp}",
                            )
                            b = lp["box"]
                            self.assertGreaterEqual(b["x"], -25.0 - 0.5, f"Lamp label left of viewBox: {lp}")
                            self.assertLessEqual(b["x"] + b["w"], 1375.0 + 0.5, f"Lamp label right of viewBox: {lp}")
                            self.assertGreaterEqual(b["y"], -25.0 - 0.5, f"Lamp label above viewBox: {lp}")
                            self.assertLessEqual(b["y"] + b["h"], 825.0 + 0.5, f"Lamp label below viewBox: {lp}")

                            r = lp["rect"]
                            self.assertGreaterEqual(r["left"], svg_rect["left"] - 1.0, f"Lamp label clipped left of #svg: {lp}")
                            self.assertLessEqual(r["right"], svg_rect["right"] + 1.0, f"Lamp label clipped right of #svg: {lp}")
                            self.assertGreaterEqual(r["top"], svg_rect["top"] - 1.0, f"Lamp label clipped top of #svg: {lp}")
                            self.assertLessEqual(r["bottom"], svg_rect["bottom"] + 1.0, f"Lamp label clipped bottom of #svg: {lp}")

                if (vw, vh) == (1280, 800):
                    # Verify stale textLength is cleared when a clamped label becomes short
                    dyn = page.evaluate(
                        """() => {
                            var core = window.amap.core;
                            document.documentElement.style.fontSize = '32px';
                            core.layoutRoomLabels();
                            core.layoutLampLabels();
                            var ki1 = core._lampEls['light.kitchen_ki1'].lbl;
                            var onTL = ki1.getAttribute('textLength');
                            var onLA = ki1.getAttribute('lengthAdjust');
                            // Reset to 16px and turn off so "Kitchen 1" fits naturally
                            document.documentElement.style.fontSize = '16px';
                            core.states['light.kitchen_ki1'].state = 'off';
                            core.paintLamps();
                            return {
                                onTL: onTL,
                                onLA: onLA,
                                offText: ki1.textContent,
                                offTL: ki1.getAttribute('textLength'),
                                offLA: ki1.getAttribute('lengthAdjust')
                            };
                        }"""
                    )
                    self.assertIsNotNone(dyn["onTL"], f"Expected Kitchen 1 100% to clamp at 200%: {dyn}")
                    self.assertEqual(dyn["onLA"], "spacingAndGlyphs")
                    self.assertEqual(dyn["offText"], "Kitchen 1")
                    self.assertIsNone(dyn["offTL"], f"Expected Kitchen 1 to clear textLength at 100%: {dyn}")
                    self.assertIsNone(dyn["offLA"], f"Expected Kitchen 1 to clear lengthAdjust at 100%: {dyn}")
            finally:
                ctx.close()

    def test_auth_overlay_reflow_scroll_and_2x_scaling(self):
        viewports = (
            (320, 568),
            (360, 640),
            (568, 320),
            (640, 360),
        )
        tol = 1.0
        for vw, vh in viewports:
            for with_401 in (False, True):
                ctx, page = self._open_deck(vw, vh)
                try:
                    if with_401:
                        page.route(
                            "**/api/version*",
                            lambda route: route.fulfill(
                                status=401,
                                content_type="application/json",
                                headers={"WWW-Authenticate": 'Bearer realm="ghost-deck"'},
                                body='{"error":"unauthorized"}',
                            ),
                        )
                    page.evaluate("() => { window.showDeckAuthPrompt(); }")
                    page.wait_for_selector("#deckAuthOverlay #deckAuthBtn", timeout=5000)

                    if with_401:
                        page.fill("#deckAuthInput", "invalid-token-401")
                        page.click("#deckAuthBtn")
                        page.wait_for_function(
                            "() => (document.getElementById('deckAuthErr').textContent || '').indexOf('HTTP 401') !== -1",
                            timeout=5000,
                        )

                    font_sizes = {}
                    for root_px in ("16px", "32px"):
                        with self.subTest(viewport=f"{vw}x{vh}", with_401=with_401, root_font_size=root_px):
                            page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                            page.wait_for_timeout(60)

                            m = page.evaluate(
                                """() => {
                                    var ov = document.getElementById('deckAuthOverlay');
                                    var card = ov.firstElementChild;
                                    var heading = card.firstElementChild;
                                    var label = card.querySelector('label[for="deckAuthInput"]');
                                    var inp = document.getElementById('deckAuthInput');
                                    var err = document.getElementById('deckAuthErr');
                                    var btn = document.getElementById('deckAuthBtn');

                                    ov.scrollTop = 0;
                                    var ovr = ov.getBoundingClientRect();
                                    var cardTopR = card.getBoundingClientRect();
                                    var headTopR = heading.getBoundingClientRect();
                                    var labelR = label.getBoundingClientRect();
                                    var inpR = inp.getBoundingClientRect();
                                    var errR = err.getBoundingClientRect();

                                    var maxScroll = Math.max(0, ov.scrollHeight - ov.clientHeight);
                                    ov.scrollTop = maxScroll;
                                    var btnBotR = btn.getBoundingClientRect();
                                    var cardBotR = card.getBoundingClientRect();

                                    return {
                                        vw: window.innerWidth,
                                        vh: window.innerHeight,
                                        docScrollW: document.documentElement.scrollWidth,
                                        ovClientW: ov.clientWidth,
                                        ovScrollW: ov.scrollWidth,
                                        ovClientH: ov.clientHeight,
                                        ovScrollH: ov.scrollHeight,
                                        ovTop: ovr.top,
                                        ovBottom: ovr.bottom,
                                        ovLeft: ovr.left,
                                        ovRight: ovr.right,
                                        cardScrollW: card.scrollWidth,
                                        cardClientW: card.clientWidth,
                                        cardLeft: cardTopR.left,
                                        cardRight: cardTopR.right,
                                        cardTopAt0: cardTopR.top,
                                        cardBottomAtMax: cardBotR.bottom,
                                        headTopAt0: headTopR.top,
                                        headScrollW: heading.scrollWidth,
                                        headClientW: heading.clientWidth,
                                        headRight: headTopR.right,
                                        labelScrollW: label.scrollWidth,
                                        labelClientW: label.clientWidth,
                                        labelRight: labelR.right,
                                        inpRight: inpR.right,
                                        errScrollW: err.scrollWidth,
                                        errClientW: err.clientWidth,
                                        errRight: errR.right,
                                        errText: err.textContent,
                                        btnScrollW: btn.scrollWidth,
                                        btnClientW: btn.clientWidth,
                                        btnRight: btnBotR.right,
                                        btnTopAtMax: btnBotR.top,
                                        btnBottomAtMax: btnBotR.bottom,
                                        btnFontSize: parseFloat(getComputedStyle(btn).fontSize),
                                        inpFontSize: parseFloat(getComputedStyle(inp).fontSize)
                                    };
                                }"""
                            )
                            font_sizes[root_px] = (m["btnFontSize"], m["inpFontSize"])

                            # Zero horizontal overflow across document, overlay, card, and controls
                            self.assertLessEqual(m["docScrollW"], m["vw"] + tol, f"Document overflow: {m}")
                            self.assertLessEqual(m["ovScrollW"], m["ovClientW"] + tol, f"Overlay horizontal overflow: {m}")
                            self.assertLessEqual(m["cardScrollW"], m["cardClientW"] + tol, f"Card horizontal overflow: {m}")
                            self.assertGreaterEqual(m["cardLeft"], m["ovLeft"] - tol, f"Card clipped left: {m}")
                            self.assertLessEqual(m["cardRight"], m["ovRight"] + tol, f"Card clipped right: {m}")
                            self.assertLessEqual(m["headScrollW"], m["headClientW"] + tol, f"Heading overflow: {m}")
                            self.assertLessEqual(m["headRight"], m["cardRight"] + tol, f"Heading outside card: {m}")
                            self.assertLessEqual(m["labelScrollW"], m["labelClientW"] + tol, f"Label overflow: {m}")
                            self.assertLessEqual(m["labelRight"], m["cardRight"] + tol, f"Label outside card: {m}")
                            self.assertLessEqual(m["inpRight"], m["cardRight"] + tol, f"Input outside card: {m}")
                            self.assertLessEqual(m["errScrollW"], m["errClientW"] + tol, f"Error alert overflow: {m}")
                            self.assertLessEqual(m["errRight"], m["cardRight"] + tol, f"Error alert outside card: {m}")
                            self.assertLessEqual(m["btnScrollW"], m["btnClientW"] + tol, f"Button overflow: {m}")
                            self.assertLessEqual(m["btnRight"], m["cardRight"] + tol, f"Button outside card: {m}")

                            # Top and bottom controls reachable without top clipping
                            self.assertGreaterEqual(m["cardTopAt0"], m["ovTop"] - tol, f"Card clipped at top (scrollTop=0): {m}")
                            self.assertGreaterEqual(m["headTopAt0"], m["ovTop"] - tol, f"Heading clipped at top (scrollTop=0): {m}")
                            self.assertGreaterEqual(m["btnTopAtMax"], m["ovTop"] - tol, f"Button above viewport at max scroll: {m}")
                            self.assertLessEqual(m["btnBottomAtMax"], m["ovBottom"] + tol, f"Button clipped at bottom at max scroll: {m}")

                            if with_401:
                                self.assertIn("/root/deck/deck_token", m["errText"])

                    # Verify 16px baseline (13px) and exact 2x scaling (26px) at 32px root
                    btn_16, inp_16 = font_sizes["16px"]
                    btn_32, inp_32 = font_sizes["32px"]
                    self.assertAlmostEqual(btn_16, 13.0, delta=0.1, msg=f"#deckAuthBtn 16px baseline mismatch at {vw}x{vh}")
                    self.assertAlmostEqual(inp_16, 13.0, delta=0.1, msg=f"#deckAuthInput 16px baseline mismatch at {vw}x{vh}")
                    self.assertAlmostEqual(btn_32, btn_16 * 2.0, delta=0.2, msg=f"#deckAuthBtn 2x scaling failed at {vw}x{vh}")
                    self.assertAlmostEqual(inp_32, inp_16 * 2.0, delta=0.2, msg=f"#deckAuthInput 2x scaling failed at {vw}x{vh}")
                finally:
                    ctx.close()

    def test_signal_lab_heading_metadata_wraps_without_overflow(self):
        ssid_32 = "CORP_GUEST_WIFI_NORTH_BUILDING01"
        ble_54 = "BLE_PERIPHERAL_TRACKER_BEACON_NORTH_WING_FLOOR04_UNIT9"
        self.assertEqual(len(ssid_32), 32)
        self.assertEqual(len(ble_54), 54)

        cases = (
            ("ssid_32", "w:aa:bb:cc:dd:ee:32", ssid_32),
            ("ble_54", "b:11:22:33:44:55:54", ble_54),
            ("no_series", "w:aa:bb:cc:dd:ee:01", "w:aa:bb:cc:dd:ee:01 · no series"),
            ("empty", "", "pick a contact · full RSSI history"),
        )
        viewports = (
            (320, 568),
            (360, 640),
            (960, 600),
        )
        tol = 0.5

        for vw, vh in viewports:
            ctx, page = self._open_deck(vw, vh)
            try:
                page.evaluate(
                    """(cfg) => {
                        if (typeof pauseLiveLink === 'function') pauseLiveLink();
                        var now = Math.floor(Date.now() / 1000);
                        var mkSeries = function(vals) {
                            return vals.map(function(v, idx) {
                                return [now - (vals.length - 1 - idx) * 60, v];
                            });
                        };
                        window.HISTS = {
                            'w:aa:bb:cc:dd:ee:32': mkSeries([-68, -66, -67, -63, -61, -64, -60, -58, -62, -65, -63, -70]),
                            'b:11:22:33:44:55:54': mkSeries([-82, -79, -76, -74, -71, -68, -64, -67, -70, -72, -75, -78]),
                            'w:aa:bb:cc:dd:ee:01': [[now - 60, -71]]
                        };
                        window.INS = window.INS || {};
                        window.INS.contacts = window.INS.contacts || {};
                        window.INS.contacts['w:aa:bb:cc:dd:ee:32'] = { label: cfg.ssid32 };
                        window.INS.contacts['b:11:22:33:44:55:54'] = { label: cfg.ble54 };
                        if (typeof setView === 'function') setView('graph');
                        if (typeof drawSigLab === 'function') drawSigLab(true);
                    }""",
                    {"ssid32": ssid_32, "ble54": ble_54},
                )
                page.wait_for_timeout(80)

                for root_px in ("16px", "32px"):
                    page.evaluate("(sz) => { document.documentElement.style.fontSize = sz; }", root_px)
                    page.wait_for_timeout(60)

                    for case_name, key_val, expected_sub in cases:
                        with self.subTest(viewport=f"{vw}x{vh}", root_font_size=root_px, case=case_name):
                            m = page.evaluate(
                                """(keyVal) => {
                                    var sel = document.getElementById('sigSel');
                                    sel.value = keyVal;
                                    if (typeof drawSigLab === 'function') drawSigLab(false);
                                    var vGraph = document.getElementById('v-graph');
                                    var sigMeta = document.getElementById('sigMeta');
                                    var h2 = sigMeta.parentElement;
                                    void h2.offsetHeight;
                                    var vr = vGraph.getBoundingClientRect();
                                    var hr = h2.getBoundingClientRect();
                                    var mr = sigMeta.getBoundingClientRect();
                                    var mcs = getComputedStyle(sigMeta);
                                    var hcs = getComputedStyle(h2);
                                    return {
                                        vw: window.innerWidth,
                                        docScrollW: document.documentElement.scrollWidth,
                                        vGraphClientW: vGraph.clientWidth,
                                        vGraphScrollW: vGraph.scrollWidth,
                                        vGraphRight: vr.right,
                                        h2ClientW: h2.clientWidth,
                                        h2ScrollW: h2.scrollWidth,
                                        h2Top: hr.top,
                                        h2Right: hr.right,
                                        h2Height: hr.height,
                                        h2FlexWrap: hcs.flexWrap,
                                        metaText: sigMeta.textContent,
                                        metaClientW: sigMeta.clientWidth,
                                        metaScrollW: sigMeta.scrollWidth,
                                        metaLeft: mr.left,
                                        metaTop: mr.top,
                                        metaRight: mr.right,
                                        metaHeight: mr.height,
                                        metaMarginLeft: parseFloat(mcs.marginLeft),
                                        metaWhiteSpace: mcs.whiteSpace
                                    };
                                }""",
                                key_val,
                            )

                            self.assertIn(expected_sub, m["metaText"], f"Unexpected #sigMeta text: {m}")
                            self.assertEqual(m["h2FlexWrap"], "wrap", f".h2 should flex-wrap: {m}")
                            self.assertEqual(m["metaWhiteSpace"], "normal", f"#sigMeta should allow normal wrapping: {m}")
                            self.assertGreater(m["metaHeight"], 0, f"#sigMeta collapsed vertically: {m}")

                            self.assertLessEqual(
                                m["docScrollW"],
                                vw + tol,
                                f"Document overflowed at {vw}x{vh} @ {root_px} ({case_name}): {m}",
                            )
                            self.assertLessEqual(
                                m["vGraphScrollW"],
                                m["vGraphClientW"] + tol,
                                f"#v-graph overflowed at {vw}x{vh} @ {root_px} ({case_name}): {m}",
                            )
                            self.assertLessEqual(
                                m["h2ScrollW"],
                                m["h2ClientW"] + tol,
                                f".h2 overflowed at {vw}x{vh} @ {root_px} ({case_name}): {m}",
                            )
                            self.assertLessEqual(
                                m["h2Right"],
                                m["vGraphRight"] + tol,
                                f".h2 exceeded #v-graph right edge at {vw}x{vh} @ {root_px} ({case_name}): {m}",
                            )
                            self.assertLessEqual(
                                m["metaScrollW"],
                                m["metaClientW"] + tol,
                                f"#sigMeta overflowed internally at {vw}x{vh} @ {root_px} ({case_name}): {m}",
                            )
                            self.assertLessEqual(
                                m["metaRight"],
                                m["h2Right"] + tol,
                                f"#sigMeta exceeded .h2 right edge at {vw}x{vh} @ {root_px} ({case_name}): {m}",
                            )
                            self.assertLessEqual(
                                m["metaRight"],
                                vw + tol,
                                f"#sigMeta exceeded viewport right edge at {vw}x{vh} @ {root_px} ({case_name}): {m}",
                            )

                            if vw <= 767:
                                self.assertAlmostEqual(
                                    m["metaMarginLeft"],
                                    0.0,
                                    delta=0.5,
                                    msg=f"Mobile #sigMeta should have margin-left:0 at {vw}x{vh}: {m}",
                                )
                            elif root_px == "16px" and case_name == "empty":
                                # Short status string on tablet/desktop at 100% stays on a single row
                                self.assertLess(
                                    m["h2Height"],
                                    28.0,
                                    f"Short .h2 .r should stay single-row at {vw}x{vh} @ 16px: {m}",
                                )
            finally:
                ctx.close()


if __name__ == "__main__":
    unittest.main()
