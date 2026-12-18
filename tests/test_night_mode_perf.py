import os
import re
import unittest

INDEX_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "deck",
    "index.html",
)


class NightModeAndPerfTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_PATH, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        style_match = re.search(r"<style>(.*?)</style>", cls.html, re.S)
        assert style_match is not None, "<style> block not found"
        cls.css = style_match.group(1)
        script_match = re.search(r"<script>(.*?)</script>", cls.html, re.S)
        assert script_match is not None, "<script> block not found"
        cls.js = script_match.group(1)

    def test_no_filter_on_body_night(self):
        night_blocks = re.findall(r"body\.night\s*\{([^}]*)\}", self.css, re.S)
        self.assertTrue(night_blocks, "Expected body.night CSS variable override block")
        for block in night_blocks:
            self.assertNotIn("filter:", block)

    def test_no_mix_blend_mode(self):
        self.assertNotIn("mix-blend-mode", self.css)

    def test_track_lock_compositor_only(self):
        m = re.search(r"@keyframes\s+trackLock\s*\{([^}]*\}[^}]*\})\s*\}", self.css, re.S)
        if not m:
            m = re.search(r"@keyframes\s+trackLock\s*\{(.*)\}", self.css)
        self.assertIsNotNone(m, "@keyframes trackLock not found")
        body = m.group(1)
        self.assertNotIn("letter-spacing", body)
        self.assertIn("transform", body)
        self.assertIn("opacity", body)
        # Fixed final letter-spacing on .brand-title
        bt = re.search(r"#bootHero\s+\.brand-title\s*\{([^}]*)\}", self.css, re.S)
        self.assertIsNotNone(bt)
        self.assertIn("letter-spacing:.08em", bt.group(1))

    def test_css_custom_properties_defined_for_patrol_and_night(self):
        root_m = re.search(r":root\s*\{([^}]*)\}", self.css, re.S)
        night_m = re.search(r"body\.night\s*\{([^}]*)\}", self.css, re.S)
        self.assertIsNotNone(root_m)
        self.assertIsNotNone(night_m)
        for token in ("--bg-void", "--bg-chassis", "--bd-panel", "--ink-primary", "--cold", "--hot"):
            self.assertIn(token + ":", root_m.group(1))
            self.assertIn(token + ":", night_m.group(1))
        self.assertIn("--bg-void:#000000", night_m.group(1))

    def test_chrome_56_css_guardrails(self):
        self.assertNotIn("color-mix(", self.css)
        self.assertNotIn("backdrop-filter", self.css)
        self.assertIsNone(re.search(r"(?<![a-zA-Z0-9_-])gap\s*:", self.css))

    def test_body_classlist_used_instead_of_classname(self):
        self.assertNotIn("document.body.className", self.js)
        self.assertIn('document.body.classList.toggle("night"', self.js)
        self.assertIn('document.body.classList.add("sleep")', self.js)
        self.assertIn('document.body.classList.remove("sleep")', self.js)

    def test_es5_palette_helper_and_offscreen_reset(self):
        self.assertIn("function deckPal()", self.js)
        self.assertIn("function onNightToggle()", self.js)
        self.assertIn("HUD_WF", self.js)
        # Ensure our added palette helper is pure ES5 (no const/let/arrow functions)
        helper_m = re.search(r"var DECK_PAL=\{.*?function onNightToggle\(\)\{.*?\n\}", self.js, re.S)
        self.assertIsNotNone(helper_m)
        helper_src = helper_m.group(0)
        self.assertIsNone(re.search(r"\b(const|let)\b", helper_src))
        self.assertNotIn("=>", helper_src)


if __name__ == "__main__":
    unittest.main()
