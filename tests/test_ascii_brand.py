#!/usr/bin/env python3
"""Unit and regression tests for deck/brand.py and Markdown ASCII diagrams."""

import ast
import os
import sys
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
DOCS_DIR = os.path.join(REPO_ROOT, "docs")
sys.path.insert(0, DECK_DIR)

import brand  # noqa: E402

DIAGRAM_GLYPHS = frozenset("┌┐└┘│─├┤┬┴┼█╔╗╚╝║═▀▄▌▐")
MAX_DIAGRAM_WIDTH = 80


def _read_text(rel_path):
    with open(os.path.join(REPO_ROOT, rel_path), "r", encoding="utf-8") as fh:
        return fh.read()


def extract_fenced_blocks(markdown_text):
    """Extract fenced code blocks as dicts with start_line, lang, and lines."""
    blocks = []
    in_fence = False
    start_line = 0
    lang = ""
    buf = []
    for lineno, line in enumerate(markdown_text.splitlines(), 1):
        if line.startswith("```"):
            if not in_fence:
                in_fence = True
                start_line = lineno
                lang = line[3:].strip()
                buf = []
            else:
                in_fence = False
                blocks.append(
                    {
                        "start_line": start_line,
                        "end_line": lineno,
                        "lang": lang,
                        "lines": buf,
                    }
                )
        elif in_fence:
            buf.append((lineno, line))
    return blocks


def is_diagram_block(block):
    """Return True if a fenced block contains box-drawing or block-element art."""
    return any(
        any(ch in DIAGRAM_GLYPHS for ch in line) for _, line in block["lines"]
    )


def validate_diagram_block(source_name, block, max_width=MAX_DIAGRAM_WIDTH):
    """Return a list of diagnostic error strings for a fenced ASCII/box diagram."""
    errors = []
    lines = block["lines"]
    if not lines:
        return errors

    for lineno, line in lines:
        if line != line.rstrip(" \t"):
            trailing = len(line) - len(line.rstrip(" \t"))
            errors.append(
                f"{source_name}:L{lineno}: trailing whitespace ({trailing} char(s))"
            )
        if len(line) > max_width:
            errors.append(
                f"{source_name}:L{lineno}: line width {len(line)} exceeds {max_width} columns"
            )

    first_text = lines[0][1]
    last_text = lines[-1][1]
    if first_text.startswith(brand.BOX_TOP_LEFT) and last_text.startswith(
        brand.BOX_BOTTOM_LEFT
    ):
        expected_width = len(first_text)
        for idx, (lineno, line) in enumerate(lines):
            if len(line) != expected_width:
                errors.append(
                    f"{source_name}:L{lineno}: misaligned box row width {len(line)} "
                    f"(expected {expected_width})"
                )
            if idx == 0:
                if not (
                    line.startswith(brand.BOX_TOP_LEFT)
                    and line.endswith(brand.BOX_TOP_RIGHT)
                ):
                    errors.append(
                        f"{source_name}:L{lineno}: malformed top box border"
                    )
            elif idx == len(lines) - 1:
                if not (
                    line.startswith(brand.BOX_BOTTOM_LEFT)
                    and line.endswith(brand.BOX_BOTTOM_RIGHT)
                ):
                    errors.append(
                        f"{source_name}:L{lineno}: malformed bottom box border"
                    )
            else:
                left = line[0] if line else ""
                right = line[-1] if line else ""
                valid_pair = (
                    (left == brand.BOX_VERTICAL and right == brand.BOX_VERTICAL)
                    or (left == brand.BOX_TEE_LEFT and right == brand.BOX_TEE_RIGHT)
                )
                if not valid_pair:
                    errors.append(
                        f"{source_name}:L{lineno}: misaligned box border characters "
                        f"({left!r}..{right!r})"
                    )
    return errors


def validate_wordmark_parity(readme_lines, canonical_wordmark):
    """Compare README wordmark lines against canonical wordmark, returning diagnostics."""
    expected_lines = canonical_wordmark.splitlines()
    errors = []
    if len(readme_lines) != len(expected_lines):
        errors.append(
            f"wordmark row count mismatch: README has {len(readme_lines)}, "
            f"deck/brand.py has {len(expected_lines)}"
        )
        return errors
    for idx, (actual, expected) in enumerate(zip(readme_lines, expected_lines), 1):
        if actual != expected:
            errors.append(
                f"wordmark mismatch on row {idx}: README={actual!r} != brand={expected!r}"
            )
    return errors


class TestBrandModuleIntegrity(unittest.TestCase):
    def test_brand_uses_stdlib_only(self):
        src = _read_text("deck/brand.py")
        tree = ast.parse(src, filename="deck/brand.py")
        allowed = set(sys.stdlib_module_names) | {"__future__"}
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        non_stdlib = sorted(imported - allowed)
        self.assertEqual(
            non_stdlib,
            [],
            f"deck/brand.py must only import stdlib modules, found: {non_stdlib}",
        )

    def test_wordmark_tiers_mapping_is_immutable(self):
        with self.assertRaises(TypeError):
            brand.WORDMARK_TIERS["full"] = "modified"  # type: ignore[index]


class TestWordmarkTiers(unittest.TestCase):
    def test_full_wordmark_geometry_and_whitespace(self):
        lines = brand.WORDMARK_FULL.splitlines()
        self.assertEqual(len(lines), 6, "Full wordmark must be 6 rows tall")
        self.assertEqual(
            max(len(line) for line in lines),
            79,
            "Full wordmark max width must be 79 columns",
        )
        for idx, line in enumerate(lines, 1):
            self.assertLessEqual(len(line), 79)
            self.assertEqual(
                line,
                line.rstrip(" \t"),
                f"WORDMARK_FULL row {idx} has trailing whitespace",
            )
        self.assertEqual(brand.WORDMARK, brand.WORDMARK_FULL)

    def test_compact_wordmark_budget_and_whitespace(self):
        lines = brand.WORDMARK_COMPACT.splitlines()
        self.assertGreater(len(lines), 0)
        max_width = max(len(line) for line in lines)
        self.assertLessEqual(
            max_width,
            brand.COMPACT_MAX_WIDTH,
            f"WORDMARK_COMPACT width {max_width} exceeds {brand.COMPACT_MAX_WIDTH}",
        )
        self.assertLessEqual(
            max_width,
            brand.COMPACT_MIN_WIDTH,
            f"WORDMARK_COMPACT width {max_width} exceeds narrowest compact terminal ({brand.COMPACT_MIN_WIDTH})",
        )
        for idx, line in enumerate(lines, 1):
            self.assertEqual(
                line,
                line.rstrip(" \t"),
                f"WORDMARK_COMPACT row {idx} has trailing whitespace",
            )

    def test_plain_wordmark_budget_ascii_and_whitespace(self):
        lines = brand.WORDMARK_PLAIN.splitlines()
        self.assertGreater(len(lines), 0)
        self.assertIn("GHOST DECK", brand.WORDMARK_PLAIN)
        self.assertTrue(
            brand.WORDMARK_PLAIN.isascii(),
            "WORDMARK_PLAIN must contain only 7-bit ASCII characters",
        )
        for idx, line in enumerate(lines, 1):
            self.assertLessEqual(
                len(line),
                brand.PLAIN_MAX_WIDTH,
                f"WORDMARK_PLAIN row {idx} exceeds {brand.PLAIN_MAX_WIDTH} columns",
            )
            self.assertEqual(
                line,
                line.rstrip(" \t"),
                f"WORDMARK_PLAIN row {idx} has trailing whitespace",
            )


class TestWidthTierSelector(unittest.TestCase):
    def test_boundary_widths(self):
        cases = [
            (0, brand.TIER_PLAIN, brand.WORDMARK_PLAIN),
            (1, brand.TIER_PLAIN, brand.WORDMARK_PLAIN),
            (39, brand.TIER_PLAIN, brand.WORDMARK_PLAIN),
            (40, brand.TIER_COMPACT, brand.WORDMARK_COMPACT),
            (58, brand.TIER_COMPACT, brand.WORDMARK_COMPACT),
            (78, brand.TIER_COMPACT, brand.WORDMARK_COMPACT),
            (79, brand.TIER_FULL, brand.WORDMARK_FULL),
            (120, brand.TIER_FULL, brand.WORDMARK_FULL),
        ]
        for width, expected_tier, expected_mark in cases:
            with self.subTest(width=width):
                self.assertEqual(brand.select_tier(width), expected_tier)
                self.assertEqual(brand.get_wordmark(width), expected_mark)

    def test_ascii_only_forces_plain_tier(self):
        self.assertEqual(brand.select_tier(120, ascii_only=True), brand.TIER_PLAIN)
        self.assertEqual(
            brand.get_wordmark(120, ascii_only=True), brand.WORDMARK_PLAIN
        )

    def test_auto_detects_terminal_width(self):
        for cols, expected_tier in (
            (100, brand.TIER_FULL),
            (60, brand.TIER_COMPACT),
            (30, brand.TIER_PLAIN),
        ):
            with self.subTest(cols=cols):
                fake_size = os.terminal_size((cols, 24))
                with mock.patch("brand.shutil.get_terminal_size", return_value=fake_size):
                    self.assertEqual(brand.select_tier(), expected_tier)
                    self.assertEqual(
                        brand.get_wordmark(), brand.WORDMARK_TIERS[expected_tier]
                    )


class TestBoxPrimitives(unittest.TestCase):
    def test_render_box_uniform_width_and_aligned_borders(self):
        rendered = brand.render_box(
            [
                "ANDROID HOST",
                "LineageOS 18.1 + Magisk 27.0",
                None,
                "CHROOT /data/local/linux",
            ],
            title="GHOST DECK",
        )
        rows = rendered.splitlines()
        widths = {len(row) for row in rows}
        self.assertEqual(len(widths), 1, f"Non-uniform box row widths: {widths}")
        self.assertTrue(rows[0].startswith("┌") and rows[0].endswith("┐"))
        self.assertTrue(rows[-1].startswith("└") and rows[-1].endswith("┘"))
        self.assertTrue(rows[2].startswith("├") and rows[2].endswith("┤"))
        self.assertTrue(rows[5].startswith("├") and rows[5].endswith("┤"))
        for row in rows:
            self.assertEqual(row, row.rstrip(" \t"))

    def test_render_box_alignment_explicit_width_and_ascii_chars(self):
        for align in ("left", "center", "right"):
            with self.subTest(align=align):
                rendered = brand.render_box(
                    ["STATUS: OK", "LTE: STANDBY_NO_SIM"],
                    width=40,
                    align=align,
                )
                rows = rendered.splitlines()
                self.assertTrue(all(len(row) == 40 for row in rows))

        ascii_box = brand.render_box(["GHOST DECK"], chars=brand.BOX_ASCII)
        self.assertTrue(ascii_box.isascii())
        ascii_rows = ascii_box.splitlines()
        self.assertEqual(len({len(row) for row in ascii_rows}), 1)

    def test_box_validation_errors(self):
        with self.assertRaises(ValueError):
            brand.render_box(["too wide for box"], width=10)
        with self.assertRaises(ValueError):
            brand.box_row("line1\nline2", inner_width=20)
        with self.assertRaises(ValueError):
            brand.box_row("hello", inner_width=20, align="justify")
        with self.assertRaises(ValueError):
            brand.horizontal_rule(-1)


class TestMarkdownAsciiConformance(unittest.TestCase):
    def test_readme_wordmark_matches_canonical_full_wordmark(self):
        readme = _read_text("README.md")
        blocks = extract_fenced_blocks(readme)
        self.assertGreater(len(blocks), 0, "README.md must contain fenced blocks")
        wordmark_block = blocks[0]
        self.assertEqual(
            wordmark_block["lang"],
            "text",
            "README.md wordmark code fence must be tagged as 'text'",
        )
        readme_lines = [line for _, line in wordmark_block["lines"]]
        errors = validate_wordmark_parity(readme_lines, brand.WORDMARK_FULL)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_all_markdown_diagrams_conform(self):
        md_paths = ["README.md"]
        if os.path.isdir(DOCS_DIR):
            for name in sorted(os.listdir(DOCS_DIR)):
                if name.endswith(".md"):
                    md_paths.append(os.path.join("docs", name))

        diagram_count = 0
        all_errors = []
        for rel_path in md_paths:
            blocks = extract_fenced_blocks(_read_text(rel_path))
            for block in blocks:
                if not is_diagram_block(block):
                    continue
                diagram_count += 1
                all_errors.extend(validate_diagram_block(rel_path, block))

        self.assertGreaterEqual(
            diagram_count,
            4,
            f"Expected at least 4 ASCII/box diagrams across README.md and docs/, found {diagram_count}",
        )
        self.assertEqual(all_errors, [], "\n".join(all_errors))

    def test_validators_catch_regressions_with_diagnostics(self):
        trailing_block = {
            "start_line": 1,
            "end_line": 3,
            "lang": "text",
            "lines": [(2, "├── file.py ")],
        }
        trailing_errs = validate_diagram_block("sample.md", trailing_block)
        self.assertTrue(
            any("trailing whitespace" in err for err in trailing_errs),
            f"Expected trailing whitespace diagnostic, got: {trailing_errs}",
        )

        misaligned_box = {
            "start_line": 1,
            "end_line": 5,
            "lang": "text",
            "lines": [
                (2, "┌────────┐"),
                (3, "│  WIDE   │"),
                (4, "└────────┘"),
            ],
        }
        box_errs = validate_diagram_block("sample.md", misaligned_box)
        self.assertTrue(
            any("misaligned box row" in err for err in box_errs),
            f"Expected misaligned box diagnostic, got: {box_errs}",
        )

        wide_block = {
            "start_line": 1,
            "end_line": 3,
            "lang": "text",
            "lines": [(2, "├── " + ("x" * 77))],
        }
        self.assertEqual(len(wide_block["lines"][0][1]), 81)
        width_errs = validate_diagram_block("sample.md", wide_block)
        self.assertTrue(
            any("exceeds 80 columns" in err for err in width_errs),
            f"Expected 80-column overflow diagnostic, got: {width_errs}",
        )

        typo_lines = brand.WORDMARK_FULL.splitlines()
        typo_lines[0] = "X" + typo_lines[0][1:]
        typo_errs = validate_wordmark_parity(typo_lines, brand.WORDMARK_FULL)
        self.assertTrue(
            any("wordmark mismatch on row 1" in err for err in typo_errs),
            f"Expected wordmark mismatch diagnostic, got: {typo_errs}",
        )


if __name__ == "__main__":
    unittest.main()
