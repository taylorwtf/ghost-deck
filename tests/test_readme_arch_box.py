#!/usr/bin/env python3
"""Unit tests verifying Unicode box alignment in README.md."""

import os
import unicodedata
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXPECTED_ARCH_BOX_WIDTH = 68


def _read_text(rel_path):
    with open(os.path.join(REPO_ROOT, rel_path), "r", encoding="utf-8") as fh:
        return fh.read()


def cell_width(text):
    """Return monospace display cell width for a UTF-8 string using unicodedata."""
    width = 0
    for ch in text:
        if unicodedata.combining(ch) or unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def parse_closed_unicode_boxes(markdown_text):
    """Extract closed Unicode box blocks (┌...┐ through └...┘) with 1-based line numbers."""
    boxes = []
    current_box = None

    for lineno, line in enumerate(markdown_text.splitlines(), start=1):
        stripped = line.strip()
        if current_box is None:
            if stripped.startswith("┌") and stripped.endswith("┐"):
                current_box = [(lineno, line)]
        else:
            current_box.append((lineno, line))
            if stripped.startswith("└") and stripped.endswith("┘"):
                boxes.append(current_box)
                current_box = None

    if current_box is not None:
        start_line = current_box[0][0]
        raise AssertionError(f"Unclosed Unicode box starting at line {start_line}")

    return boxes


class TestReadmeArchBox(unittest.TestCase):
    def test_cell_width_counts_box_drawing_and_middle_dot_as_single_cell(self):
        self.assertEqual(cell_width("·"), 1)
        self.assertEqual(cell_width("┌─│├┤└┘┐"), 8)
        self.assertEqual(
            cell_width("│     1. prepare chroot mounts   (proc · /dev · devpts · sockets)  │"),
            EXPECTED_ARCH_BOX_WIDTH,
        )

    def test_readme_closed_unicode_boxes_align_to_68_columns(self):
        readme = _read_text("README.md")
        boxes = parse_closed_unicode_boxes(readme)
        self.assertGreaterEqual(len(boxes), 1, "Expected at least one closed Unicode box in README.md")

        for box_idx, box in enumerate(boxes, start=1):
            top_lineno, top_line = box[0]
            frame_width = cell_width(top_line)
            self.assertEqual(
                frame_width,
                EXPECTED_ARCH_BOX_WIDTH,
                f"Box #{box_idx} top border at README.md:L{top_lineno} has width {frame_width}, "
                f"expected {EXPECTED_ARCH_BOX_WIDTH}",
            )

            for row_idx, (lineno, line) in enumerate(box):
                with self.subTest(box=box_idx, line=lineno):
                    self.assertEqual(
                        cell_width(line),
                        EXPECTED_ARCH_BOX_WIDTH,
                        f"README.md:L{lineno} has width {cell_width(line)}, "
                        f"expected {EXPECTED_ARCH_BOX_WIDTH}: {line!r}",
                    )
                    if row_idx == 0:
                        self.assertTrue(line.startswith("┌") and line.endswith("┐"))
                    elif row_idx == len(box) - 1:
                        self.assertTrue(line.startswith("└") and line.endswith("┘"))
                    elif line.startswith("├"):
                        self.assertTrue(line.endswith("┤"))
                    else:
                        self.assertTrue(line.startswith("│") and line.endswith("│"))

    def test_parser_detects_misaligned_row(self):
        sample = "\n".join(
            [
                "┌────┐",
                "│ ok │",
                "│ bad │",
                "└────┘",
            ]
        )
        boxes = parse_closed_unicode_boxes(sample)
        self.assertEqual(len(boxes), 1)
        widths = [cell_width(line) for _, line in boxes[0]]
        self.assertEqual(widths, [6, 6, 7, 6])


if __name__ == "__main__":
    unittest.main()
