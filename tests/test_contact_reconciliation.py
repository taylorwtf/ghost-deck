import os
import re
import unittest

INDEX_PATH = os.path.join(os.path.dirname(__file__), "..", "deck", "index.html")


class TestContactReconciliation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_PATH, "r", encoding="utf-8") as f:
            cls.html = f.read()

    def test_no_cb_innerhtml_or_string_sparksvg(self):
        self.assertNotIn('$("cb").innerHTML', self.html)
        self.assertNotIn("function sparkSvg(", self.html)

    def test_persistent_svg_createelementns_and_points_diffing(self):
        self.assertIn('var _HUD_SVG_NS="http://www.w3.org/2000/svg";', self.html)
        self.assertIn('document.createElementNS(_HUD_SVG_NS,"svg")', self.html)
        self.assertIn('document.createElementNS(_HUD_SVG_NS,"polyline")', self.html)
        self.assertIn('document.createElementNS(_HUD_SVG_NS,"line")', self.html)
        self.assertIn('setAttribute("points",ptsStr)', self.html)
        self.assertIn('setAttribute("stroke",col)', self.html)

    def test_hists_rev_incremented_on_fm_and_time_machine(self):
        self.assertIn("HISTS_REV=0", self.html)
        self.assertGreaterEqual(self.html.count("HISTS_REV++"), 2)

    def test_reconciliation_helpers_are_strictly_es5(self):
        start = self.html.index('var _HUD_SVG_NS="http://www.w3.org/2000/svg";')
        end = self.html.index("function shortSt(")
        block = self.html[start:end]
        for pattern, label in [
            (r"\bconst\b", "const"),
            (r"\blet\b", "let"),
            (r"=>", "arrow function"),
            (r"`", "template literal"),
            (r"\?\.", "optional chaining"),
            (r"\?\?", "nullish coalescing"),
        ]:
            self.assertIsNone(
                re.search(pattern, block),
                f"ES5 violation ({label}) found in reconciliation block",
            )


if __name__ == "__main__":
    unittest.main()
