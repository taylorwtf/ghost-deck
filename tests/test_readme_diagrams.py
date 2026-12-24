#!/usr/bin/env python3
"""Regression tests for README.md ASCII diagrams, widths, and comment alignment."""

from pathlib import Path
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
README_PATH = REPO_ROOT / "README.md"
MAX_COLUMNS = 80


def _extract_fenced_blocks(text: str) -> list[tuple[int, str, list[tuple[int, str]]]]:
    """Return a list of (start_line, preceding_heading, [(line_no, line), ...])."""
    lines = text.splitlines()
    blocks: list[tuple[int, str, list[tuple[int, str]]]] = []
    current_heading = ""
    in_block = False
    block_start = 0
    block_lines: list[tuple[int, str]] = []

    for line_no, line in enumerate(lines, start=1):
        if not in_block:
            if line.startswith("#"):
                current_heading = line.strip()
            elif line.startswith("```"):
                in_block = True
                block_start = line_no
                block_lines = []
        else:
            if line.startswith("```"):
                blocks.append((block_start, current_heading, block_lines))
                in_block = False
            else:
                block_lines.append((line_no, line))

    return blocks


class TestReadmeDiagrams(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.readme_text = README_PATH.read_text(encoding="utf-8")
        cls.blocks = _extract_fenced_blocks(cls.readme_text)

    def _find_block_by_heading(self, heading: str) -> list[tuple[int, str]]:
        for _, block_heading, block_lines in self.blocks:
            if block_heading == heading:
                return block_lines
        self.fail(f"Could not find fenced block under heading {heading!r}")

    def test_wordmark_width_whitespace_and_indentation(self) -> None:
        self.assertGreater(len(self.blocks), 0, "Expected at least one fenced block")
        _, _, wordmark = self.blocks[0]
        self.assertEqual(len(wordmark), 6, "Expected 6-line GHOST DECK wordmark")

        for line_no, line in wordmark:
            with self.subTest(line_no=line_no):
                self.assertLessEqual(
                    len(line),
                    MAX_COLUMNS,
                    f"README.md:{line_no} exceeds {MAX_COLUMNS} columns ({len(line)})",
                )
                self.assertEqual(
                    line,
                    line.rstrip(),
                    f"README.md:{line_no} has trailing whitespace",
                )
                self.assertTrue(
                    any(ch in line for ch in "█╔╗╚╝═║"),
                    f"README.md:{line_no} missing UTF-8 wordmark glyphs",
                )

        # First 5 rows render the block-letter glyphs; row 6 renders the bottom outline.
        for line_no, line in wordmark[:-1]:
            self.assertIn("█", line, f"README.md:{line_no} missing block glyphs")

        # First and last wordmark rows rely on one leading space for visual alignment.
        self.assertTrue(wordmark[0][1].startswith(" █"))
        self.assertTrue(wordmark[-1][1].startswith(" ╚"))

    def test_deploy_mapping_fits_80_columns_and_preserves_entries(self) -> None:
        deploy_block = self._find_block_by_heading("### 3 — Deploy")
        self.assertGreaterEqual(len(deploy_block), 5)

        for line_no, line in deploy_block:
            with self.subTest(line_no=line_no):
                self.assertLessEqual(
                    len(line),
                    MAX_COLUMNS,
                    f"README.md:{line_no} exceeds {MAX_COLUMNS} columns ({len(line)})",
                )
                self.assertEqual(
                    line,
                    line.rstrip(),
                    f"README.md:{line_no} has trailing whitespace",
                )

        joined = "\n".join(line for _, line in deploy_block)
        for expected in (
            "deck/",
            "/root/deck",
            "(inside the chroot)",
            "boot/10-a506-zap-pil.sh",
            "/data/adb/post-fs-data.d/10-a506-zap-pil.sh",
            "(chmod 755)",
            "boot/99-deck.sh",
            "/data/adb/service.d/99-deck.sh",
            "boot/bcb_hygiene.sh",
            "/data/adb/bcb_hygiene.sh",
            "(chown 0:0, chmod 700)",
            "boot/stage2-service.sh",
            "stage2 module service.sh",
        ):
            self.assertIn(expected, joined)

    def test_repository_tree_width_whitespace_and_comment_alignment(self) -> None:
        tree_block = self._find_block_by_heading("## Repository layout")
        self.assertGreater(len(tree_block), 20)

        comment_columns: dict[int, int] = {}
        box_chars_seen: set[str] = set()

        for line_no, line in tree_block:
            for ch in ("├", "│", "└", "─"):
                if ch in line:
                    box_chars_seen.add(ch)

            with self.subTest(line_no=line_no):
                self.assertLessEqual(
                    len(line),
                    MAX_COLUMNS,
                    f"README.md:{line_no} exceeds {MAX_COLUMNS} columns ({len(line)})",
                )
                self.assertEqual(
                    line,
                    line.rstrip(),
                    f"README.md:{line_no} has trailing whitespace",
                )

            if "#" in line:
                comment_columns[line_no] = line.index("#")

        self.assertEqual(box_chars_seen, {"├", "│", "└", "─"})
        self.assertGreater(len(comment_columns), 0, "Expected inline comments in tree")
        unique_columns = set(comment_columns.values())
        self.assertEqual(
            len(unique_columns),
            1,
            f"Tree inline '#' comments are misaligned across columns: {comment_columns}",
        )

    def test_all_fenced_blocks_fit_80_columns_and_have_no_trailing_whitespace(self) -> None:
        for _, _, block_lines in self.blocks:
            for line_no, line in block_lines:
                with self.subTest(line_no=line_no):
                    self.assertLessEqual(
                        len(line),
                        MAX_COLUMNS,
                        f"README.md:{line_no} exceeds {MAX_COLUMNS} columns ({len(line)})",
                    )
                    self.assertEqual(
                        line,
                        line.rstrip(),
                        f"README.md:{line_no} has trailing whitespace",
                    )


if __name__ == "__main__":
    unittest.main()
