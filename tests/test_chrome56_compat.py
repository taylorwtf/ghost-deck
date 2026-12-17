"""Static compatibility gate for Chrome 56 WebView (Lenovo Tab 4 10 Plus).

Scans deck/index.html, deck/map_es56.html, and deck/amap_es56.js for CSS
properties and JavaScript APIs introduced after Chrome 56.
"""

from pathlib import Path
import re
import unittest


REPO_ROOT = Path(__file__).resolve().parent.parent
TARGET_FILES = (
    REPO_ROOT / "deck" / "index.html",
    REPO_ROOT / "deck" / "map_es56.html",
    REPO_ROOT / "deck" / "amap_es56.js",
)


def _strip_comments(text: str, suffix: str) -> str:
    """Strip HTML and CSS/JS block comments while preserving line count."""
    def _preserve_newlines(match: re.Match) -> str:
        return "\n" * match.group(0).count("\n")

    cleaned = text
    if suffix == ".html":
        cleaned = re.sub(r"<!--[\s\S]*?-->", _preserve_newlines, cleaned)
    cleaned = re.sub(r"/\*[\s\S]*?\*/", _preserve_newlines, cleaned)
    return cleaned


def _extract_css_segments(text: str, suffix: str) -> list[tuple[int, str]]:
    """Return (1-based line_number, line_text) pairs for CSS lines."""
    cleaned = _strip_comments(text, suffix)
    lines = cleaned.splitlines()
    result: list[tuple[int, str]] = []

    if suffix == ".html":
        in_style = False
        for idx, line in enumerate(lines, 1):
            if re.search(r"<style\b[^>]*>", line, re.IGNORECASE):
                in_style = True
            if in_style or "style=" in line or "style.cssText" in line or ".style." in line:
                result.append((idx, line))
            if re.search(r"</style>", line, re.IGNORECASE):
                in_style = False
    else:
        in_style_tpl = False
        for idx, line in enumerate(lines, 1):
            if re.match(r"\s*const\s+STYLE\s*=\s*`", line):
                in_style_tpl = True
                result.append((idx, line))
                continue
            if in_style_tpl:
                result.append((idx, line))
                if "`;" in line:
                    in_style_tpl = False
            elif "style=" in line or "style.cssText" in line or ".style." in line:
                result.append((idx, line))

    return result


# Banned CSS patterns introduced after Chrome 56.
BANNED_CSS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("CSS inset shorthand (Chrome 87+)", re.compile(r"\binset\s*:")),
    ("CSS flex/grid gap (Chrome 84+ for flex)", re.compile(r"(?<![-\w])(?:row-|column-)?gap\s*:")),
    ("JS style.gap property (Chrome 84+ for flex)", re.compile(r"\.style\.(?:rowGap|columnGap|gap)\b")),
    ("CSS Grid display (Chrome 57+)", re.compile(r"display\s*:\s*(?:inline-)?grid\b")),
    ("CSS place-items/content/self (Chrome 59+)", re.compile(r"\bplace-(?:items|content|self)\s*:")),
    ("CSS transform-box (Chrome 64+)", re.compile(r"\btransform-box\s*:")),
    ("CSS min()/max()/clamp() (Chrome 79+)", re.compile(r":[^;{}\n]*(?<![.\w])(?:min|max|clamp)\s*\(")),
    ("CSS display:contents (Chrome 65+)", re.compile(r"display\s*:\s*contents\b")),
    ("CSS aspect-ratio (Chrome 88+)", re.compile(r"\baspect-ratio\s*:")),
    ("CSS overscroll-behavior (Chrome 63+)", re.compile(r"\boverscroll-behavior(?:-[xy])?\s*:")),
    ("CSS scroll-behavior (Chrome 61+)", re.compile(r"\bscroll-behavior\s*:")),
)

# Banned post-Chrome-56 JS patterns across all target files.
BANNED_JS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("File.prototype.text() (Chrome 76+)", re.compile(r"\b(?:f|file)\.text\s*\(\s*\)")),
    ("Optional chaining ?. (Chrome 80+)", re.compile(r"\?\.[A-Za-z_$]")),
    ("Nullish coalescing ?? (Chrome 80+)", re.compile(r"\?\?(?!=)")),
    ("String.prototype.replaceAll (Chrome 85+)", re.compile(r"\.replaceAll\s*\(")),
    ("Object.fromEntries (Chrome 73+)", re.compile(r"\bObject\.fromEntries\s*\(")),
    ("String.prototype.matchAll (Chrome 73+)", re.compile(r"\.matchAll\s*\(")),
    ("structuredClone (Chrome 98+)", re.compile(r"\bstructuredClone\s*\(")),
)


class TestChrome56Compatibility(unittest.TestCase):
    def test_no_banned_css_patterns(self):
        violations: list[str] = []
        for path in TARGET_FILES:
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(REPO_ROOT)
            for lineno, line in _extract_css_segments(text, path.suffix):
                for label, pattern in BANNED_CSS_PATTERNS:
                    if pattern.search(line):
                        violations.append(f"{rel}:{lineno}: {label}: {line.strip()}")
        self.assertEqual(violations, [], "Chrome 56 CSS incompatibilities found:\n" + "\n".join(violations))

    def test_no_banned_js_patterns(self):
        violations: list[str] = []
        for path in TARGET_FILES:
            text = _strip_comments(path.read_text(encoding="utf-8"), path.suffix)
            rel = path.relative_to(REPO_ROOT)
            for lineno, line in enumerate(text.splitlines(), 1):
                for label, pattern in BANNED_JS_PATTERNS:
                    if pattern.search(line):
                        violations.append(f"{rel}:{lineno}: {label}: {line.strip()}")
        self.assertEqual(violations, [], "Chrome 56 JS incompatibilities found:\n" + "\n".join(violations))

    def test_required_chrome56_fallbacks_present(self):
        index_html = (REPO_ROOT / "deck" / "index.html").read_text(encoding="utf-8")
        map_html = (REPO_ROOT / "deck" / "map_es56.html").read_text(encoding="utf-8")
        amap_js = (REPO_ROOT / "deck" / "amap_es56.js").read_text(encoding="utf-8")

        self.assertIn("top:0;right:0;bottom:0;left:0", index_html)
        self.assertIn("top:0;right:0;bottom:0;left:0", map_html)
        self.assertIn("Blob.prototype.text", map_html)
        self.assertIn("new FileReader()", map_html)

        self.assertIn("new FileReader()", amap_js)
        self.assertIn("width:520px;max-width:92vw", amap_js)
        self.assertIn("transform: `translate(${l.x} ${l.y})`", amap_js)
        self.assertIn("transform-origin:0 0", amap_js)


if __name__ == "__main__":
    unittest.main()
