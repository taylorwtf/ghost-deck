"""Canonical GHOST DECK ASCII brand identity, width-tier selection, and box primitives.

Zero external dependencies (Python 3 standard library only) and zero I/O on import.
"""

from __future__ import annotations

import shutil
from types import MappingProxyType
from typing import Iterable, Mapping, NamedTuple, Optional

TIER_FULL: str = "full"
TIER_COMPACT: str = "compact"
TIER_PLAIN: str = "plain"

FULL_MIN_WIDTH: int = 79
COMPACT_MIN_WIDTH: int = 40
COMPACT_MAX_WIDTH: int = 58
PLAIN_MAX_WIDTH: int = 39
DEFAULT_TERMINAL_WIDTH: int = 80

# Canonical 6-row, 79-column UTF-8 ANSI Shadow wordmark (matches README.md).
WORDMARK_FULL: str = "\n".join(
    (
        " ██████╗ ██╗  ██╗ ██████╗ ███████╗████████╗    ██████╗ ███████╗ ██████╗██╗  ██╗",
        "██╔════╝ ██║  ██║██╔═══██╗██╔════╝╚══██╔══╝    ██╔══██╗██╔════╝██╔════╝██║ ██╔╝",
        "██║  ███╗███████║██║   ██║███████╗   ██║       ██║  ██║█████╗  ██║     █████╔╝",
        "██║   ██║██╔══██║██║   ██║╚════██║   ██║       ██║  ██║██╔══╝  ██║     ██╔═██╗",
        "╚██████╔╝██║  ██║╚██████╔╝███████║   ██║       ██████╔╝███████╗╚██████╗██║  ██╗",
        " ╚═════╝ ╚═╝  ╚═╝ ╚═════╝ ╚══════╝   ╚═╝       ╚═════╝ ╚══════╝ ╚═════╝╚═╝  ╚═╝",
    )
)

# Compact 3-row UTF-8 block wordmark (38 columns, fits 40-78 column terminals).
WORDMARK_COMPACT: str = "\n".join(
    (
        "▄▀▀▀ █ █ ▄▀▄ ▄▀▀ ▀█▀   █▀▄ █▀▀ ▄▀▀ █ ▀",
        "█ ▀█ █▀█ █ █ ▀▀▄  █    █ █ █▀  █   ██▄",
        "▀▄▄▀ █ █ ▀▄▀ ▄▄▀  █    █▄▀ █▄▄ ▀▄▄ █ █",
    )
)

# ASCII-safe plain-text banner (14 columns, fits <40 column or non-UTF-8 terminals).
WORDMARK_PLAIN: str = "\n".join(
    (
        "+------------+",
        "| GHOST DECK |",
        "+------------+",
    )
)

WORDMARK: str = WORDMARK_FULL

WORDMARK_TIERS: Mapping[str, str] = MappingProxyType(
    {
        TIER_FULL: WORDMARK_FULL,
        TIER_COMPACT: WORDMARK_COMPACT,
        TIER_PLAIN: WORDMARK_PLAIN,
    }
)

# Reusable single-line UTF-8 box-drawing primitives.
BOX_TOP_LEFT: str = "┌"
BOX_TOP_RIGHT: str = "┐"
BOX_BOTTOM_LEFT: str = "└"
BOX_BOTTOM_RIGHT: str = "┘"
BOX_HORIZONTAL: str = "─"
BOX_VERTICAL: str = "│"
BOX_TEE_LEFT: str = "├"
BOX_TEE_RIGHT: str = "┤"
BOX_TEE_TOP: str = "┬"
BOX_TEE_BOTTOM: str = "┴"
BOX_CROSS: str = "┼"


class BoxChars(NamedTuple):
    """Immutable character set for box-drawing borders."""

    top_left: str
    top_right: str
    bottom_left: str
    bottom_right: str
    horizontal: str
    vertical: str
    tee_left: str
    tee_right: str
    tee_top: str
    tee_bottom: str
    cross: str


BOX_SINGLE: BoxChars = BoxChars(
    top_left=BOX_TOP_LEFT,
    top_right=BOX_TOP_RIGHT,
    bottom_left=BOX_BOTTOM_LEFT,
    bottom_right=BOX_BOTTOM_RIGHT,
    horizontal=BOX_HORIZONTAL,
    vertical=BOX_VERTICAL,
    tee_left=BOX_TEE_LEFT,
    tee_right=BOX_TEE_RIGHT,
    tee_top=BOX_TEE_TOP,
    tee_bottom=BOX_TEE_BOTTOM,
    cross=BOX_CROSS,
)

BOX_ASCII: BoxChars = BoxChars(
    top_left="+",
    top_right="+",
    bottom_left="+",
    bottom_right="+",
    horizontal="-",
    vertical="|",
    tee_left="+",
    tee_right="+",
    tee_top="+",
    tee_bottom="+",
    cross="+",
)


def _resolve_width(width: Optional[int]) -> int:
    if width is None:
        return shutil.get_terminal_size(fallback=(DEFAULT_TERMINAL_WIDTH, 24)).columns
    return int(width)


def select_tier(width: Optional[int] = None, *, ascii_only: bool = False) -> str:
    """Return the wordmark tier ('full', 'compact', or 'plain') for the given width."""
    if ascii_only:
        return TIER_PLAIN
    cols = _resolve_width(width)
    if cols >= FULL_MIN_WIDTH:
        return TIER_FULL
    if cols >= COMPACT_MIN_WIDTH:
        return TIER_COMPACT
    return TIER_PLAIN


def get_wordmark(width: Optional[int] = None, *, ascii_only: bool = False) -> str:
    """Return the canonical GHOST DECK wordmark appropriate for the terminal width."""
    return WORDMARK_TIERS[select_tier(width=width, ascii_only=ascii_only)]


def horizontal_rule(
    inner_width: int,
    *,
    left: str = BOX_TOP_LEFT,
    fill: str = BOX_HORIZONTAL,
    right: str = BOX_TOP_RIGHT,
) -> str:
    """Build a horizontal border line of exact total width ``inner_width + 2``."""
    if inner_width < 0:
        raise ValueError(f"inner_width must be >= 0, got {inner_width}")
    return f"{left}{fill * inner_width}{right}"


def box_divider(inner_width: int, *, chars: BoxChars = BOX_SINGLE) -> str:
    """Build an internal horizontal divider row aligned with the box borders."""
    return horizontal_rule(
        inner_width,
        left=chars.tee_left,
        fill=chars.horizontal,
        right=chars.tee_right,
    )


def box_row(
    text: str,
    inner_width: int,
    *,
    padding: int = 1,
    align: str = "left",
    chars: BoxChars = BOX_SINGLE,
) -> str:
    """Render a single bordered row with exact padding and right-border alignment."""
    if inner_width < 0:
        raise ValueError(f"inner_width must be >= 0, got {inner_width}")
    if padding < 0:
        raise ValueError(f"padding must be >= 0, got {padding}")
    if "\n" in text or "\r" in text:
        raise ValueError("box_row text must be a single line")
    if align not in ("left", "center", "right"):
        raise ValueError(f"align must be 'left', 'center', or 'right', got {align!r}")

    available = inner_width - (2 * padding)
    if available < len(text):
        raise ValueError(
            f"text length {len(text)} with padding {padding} exceeds inner_width {inner_width}"
        )

    slack = available - len(text)
    if align == "left":
        left_pad = padding
        right_pad = padding + slack
    elif align == "right":
        left_pad = padding + slack
        right_pad = padding
    else:
        left_extra = slack // 2
        right_extra = slack - left_extra
        left_pad = padding + left_extra
        right_pad = padding + right_extra

    return f"{chars.vertical}{' ' * left_pad}{text}{' ' * right_pad}{chars.vertical}"


def render_box(
    lines: Iterable[Optional[str]],
    *,
    title: Optional[str] = None,
    width: Optional[int] = None,
    padding: int = 1,
    align: str = "left",
    chars: BoxChars = BOX_SINGLE,
) -> str:
    """Render a bordered frame with uniform row width and exact border alignment.

    Pass ``None`` inside ``lines`` to insert an internal horizontal divider row.
    """
    if padding < 0:
        raise ValueError(f"padding must be >= 0, got {padding}")

    expanded: list[Optional[str]] = []
    for item in lines:
        if item is None:
            expanded.append(None)
        else:
            parts = item.splitlines()
            expanded.extend(parts if parts else [""])

    title_lines: list[str] = []
    if title is not None:
        title_lines = title.splitlines() or [""]

    content_lengths = [len(line) for line in expanded if line is not None]
    content_lengths.extend(len(line) for line in title_lines)
    min_inner = (max(content_lengths) if content_lengths else 0) + (2 * padding)

    if width is None:
        inner_width = min_inner
    else:
        inner_width = int(width) - 2
        if inner_width < min_inner:
            raise ValueError(
                f"width {width} is too narrow; minimum required width is {min_inner + 2}"
            )

    rows: list[str] = [
        horizontal_rule(
            inner_width,
            left=chars.top_left,
            fill=chars.horizontal,
            right=chars.top_right,
        )
    ]

    if title_lines:
        for tline in title_lines:
            rows.append(
                box_row(tline, inner_width, padding=padding, align=align, chars=chars)
            )
        if expanded:
            rows.append(box_divider(inner_width, chars=chars))

    for item in expanded:
        if item is None:
            rows.append(box_divider(inner_width, chars=chars))
        else:
            rows.append(
                box_row(item, inner_width, padding=padding, align=align, chars=chars)
            )

    rows.append(
        horizontal_rule(
            inner_width,
            left=chars.bottom_left,
            fill=chars.horizontal,
            right=chars.bottom_right,
        )
    )
    return "\n".join(rows)


__all__ = [
    "BOX_ASCII",
    "BOX_BOTTOM_LEFT",
    "BOX_BOTTOM_RIGHT",
    "BOX_CROSS",
    "BOX_HORIZONTAL",
    "BOX_SINGLE",
    "BOX_TEE_BOTTOM",
    "BOX_TEE_LEFT",
    "BOX_TEE_RIGHT",
    "BOX_TEE_TOP",
    "BOX_TOP_LEFT",
    "BOX_TOP_RIGHT",
    "BOX_VERTICAL",
    "BoxChars",
    "COMPACT_MAX_WIDTH",
    "COMPACT_MIN_WIDTH",
    "DEFAULT_TERMINAL_WIDTH",
    "FULL_MIN_WIDTH",
    "PLAIN_MAX_WIDTH",
    "TIER_COMPACT",
    "TIER_FULL",
    "TIER_PLAIN",
    "WORDMARK",
    "WORDMARK_COMPACT",
    "WORDMARK_FULL",
    "WORDMARK_PLAIN",
    "WORDMARK_TIERS",
    "box_divider",
    "box_row",
    "get_wordmark",
    "horizontal_rule",
    "render_box",
    "select_tier",
]
