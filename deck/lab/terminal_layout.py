"""Backward-compatibility re-export shim for ``deck.terminal_layout``.

The canonical stdlib-only terminal layout utility now lives at
``deck/terminal_layout.py``. Existing ``deck/lab/`` consumers may continue
importing ``deck.lab.terminal_layout`` (or ``terminal_layout`` when executed
directly from ``deck/lab/``) transparently.
"""

from __future__ import annotations

import os
import shutil
import sys

try:
    from deck import terminal_layout as _canonical
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _repo_root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from deck import terminal_layout as _canonical

from deck.terminal_layout import (
    ASCII,
    BoxStyle,
    COMPACT_MIN_WIDTH,
    DEFAULT_TERMINAL_WIDTH,
    TIER_COMPACT,
    TIER_NARROW,
    TIER_WIDE,
    TableColumn,
    UNICODE_DOUBLE,
    UNICODE_LIGHT,
    WIDE_MIN_WIDTH,
    _allocate_column_widths,
    _slice_by_display_width,
    _split_line_to_width,
    char_width,
    display_width,
    pad_text,
    render_banner,
    render_box,
    render_kv_cards,
    render_kv_section,
    render_panel,
    render_rule,
    render_table,
    resolve_terminal_width,
    select_layout_tier,
    strip_ansi,
    truncate_text,
    wrap_text,
)

__all__ = list(_canonical.__all__)
