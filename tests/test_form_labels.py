import os
import re
import unittest
from html.parser import HTMLParser


INDEX_HTML = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "deck", "index.html")
)


class _FormLabelParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.controls = {}
        self.labels = {}
        self._current_label_for = None
        self._current_label_text = []

    def handle_starttag(self, tag, attrs):
        attr_map = dict(attrs)
        if tag in ("input", "select", "textarea"):
            ctrl_id = attr_map.get("id")
            if ctrl_id:
                self.controls[ctrl_id] = (tag, attr_map)
        elif tag == "label":
            target = attr_map.get("for")
            if target:
                self._current_label_for = target
                self._current_label_text = []

    def handle_data(self, data):
        if self._current_label_for is not None:
            self._current_label_text.append(data)

    def handle_endtag(self, tag):
        if tag == "label" and self._current_label_for is not None:
            text = "".join(self._current_label_text).strip()
            self.labels[self._current_label_for] = text
            self._current_label_for = None
            self._current_label_text = []


class TestFormControlLabels(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(INDEX_HTML, "r", encoding="utf-8") as fh:
            cls.html = fh.read()
        cls.parser = _FormLabelParser()
        cls.parser.feed(cls.html)

    def test_all_seven_static_controls_have_explicit_visible_labels(self):
        expected_static = [
            "tmsl",
            "sigSel",
            "dwN",
            "palI",
            "opPrompt",
            "opName",
            "opKey",
        ]
        for ctrl_id in expected_static:
            self.assertIn(ctrl_id, self.parser.controls, f"Missing control #{ctrl_id}")
            self.assertIn(
                ctrl_id,
                self.parser.labels,
                f"Control #{ctrl_id} is missing an explicit <label for='{ctrl_id}'>",
            )
            self.assertTrue(
                len(self.parser.labels[ctrl_id]) > 0,
                f"Label for #{ctrl_id} must have non-empty visible text",
            )

    def test_tmlbl_is_label_for_tmsl(self):
        self.assertRegex(
            self.html,
            r'<label[^>]*\bid="tmlbl"[^>]*\bfor="tmsl"[^>]*>TIME MACHINE</label>',
        )

    def test_dynamic_auth_input_has_explicit_label(self):
        self.assertRegex(
            self.html,
            r'<label\s+for="deckAuthInput"[^>]*>Enter bearer token from /root/deck/deck_token</label>',
        )
        self.assertIn('id="deckAuthInput"', self.html)

    def test_time_machine_slider_exposes_aria_valuetext(self):
        _, attrs = self.parser.controls["tmsl"]
        self.assertEqual(attrs.get("aria-valuetext"), "LIVE")
        self.assertIn('setAttribute("aria-valuetext"', self.html)
        self.assertRegex(self.html, r'function\s+tmSet\b[\s\S]*?aria-valuetext')
        self.assertRegex(self.html, r'function\s+tmLive\b[\s\S]*?aria-valuetext')


if __name__ == "__main__":
    unittest.main()
