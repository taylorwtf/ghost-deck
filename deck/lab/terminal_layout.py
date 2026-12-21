"""Shared stdlib-only terminal layout utility with tiered width fallbacks.

Provides deterministic width resolution, Unicode display-width measurement,
wrapping/truncation, and tiered renderers for banners, horizontal rules,
key-value sections, stacked key-value cards, and tabular records.

Layout tiers:
- ``wide``    (>= 80 columns): full banners, aligned key-value sections, and
  multi-column tables clamped to the resolved width.
- ``compact`` (60-79 columns): compact banners, shortened rules, and compact
  tables with wrapped or truncated cells.
- ``narrow``  (< 60 columns): compact titles with stacked key-value cards so
  narrow tablet/phone SSH viewports never wrap table rows unpredictably.

Uses only Python 3 standard library modules (``dataclasses``, ``os``,
``shutil``, ``textwrap``, ``unicodedata``, ``typing``) with zero subprocess
calls and minimal import overhead.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import shutil
import textwrap
import unicodedata
from typing import Any, List, Mapping, Optional, Sequence, Tuple

DEFAULT_TERMINAL_WIDTH = 80
WIDE_MIN_WIDTH = 80
COMPACT_MIN_WIDTH = 60

TIER_WIDE = "wide"
TIER_COMPACT = "compact"
TIER_NARROW = "narrow"


@dataclass(frozen=True)
class TableColumn:
    """Column specification for ``render_table``."""

    key: str
    header: str
    min_width: int = 4
    max_width: Optional[int] = None
    weight: int = 1
    align: str = "left"
    wrap: bool = True


def resolve_terminal_width(
    width: Optional[int] = None,
    default: int = DEFAULT_TERMINAL_WIDTH,
) -> int:
    """Resolve effective terminal width in columns.

    Precedence:
    1. Explicit ``width`` argument (if provided).
    2. ``COLUMNS`` environment variable (if set to a positive integer).
    3. ``shutil.get_terminal_size(fallback=(default, 24)).columns``.
    4. ``default`` (80 columns) when detection fails or yields <= 0.
    """
    fallback = max(1, int(default))
    if width is not None:
        return max(1, int(width))

    env_cols = os.environ.get("COLUMNS")
    if env_cols:
        try:
            parsed = int(env_cols.strip())
            if parsed > 0:
                return parsed
        except ValueError:
            pass

    try:
        detected = shutil.get_terminal_size(fallback=(fallback, 24)).columns
        if detected > 0:
            return int(detected)
    except (OSError, ValueError, AttributeError):
        pass

    return fallback


def select_layout_tier(width: int) -> str:
    """Return the layout tier name for a given terminal width."""
    if width >= WIDE_MIN_WIDTH:
        return TIER_WIDE
    if width >= COMPACT_MIN_WIDTH:
        return TIER_COMPACT
    return TIER_NARROW


def char_width(ch: str) -> int:
    """Return terminal cell width (0, 1, or 2) for a single Unicode character."""
    if not ch:
        return 0
    if unicodedata.combining(ch):
        return 0
    cat = unicodedata.category(ch)
    if cat in ("Cc", "Cf"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def display_width(text: str) -> int:
    """Calculate terminal display width of ``text`` using ``unicodedata``."""
    return sum(char_width(ch) for ch in text)


def _slice_by_display_width(text: str, max_width: int) -> Tuple[str, str]:
    """Split ``text`` into ``(head, tail)`` where ``display_width(head) <= max_width``."""
    if max_width <= 0 or not text:
        return "", text
    acc: List[str] = []
    used = 0
    idx = 0
    n = len(text)
    while idx < n:
        ch = text[idx]
        cw = char_width(ch)
        if used + cw > max_width:
            # Always advance at least one character if head is empty and max_width >= 1
            if not acc and cw > max_width:
                idx += 1
            break
        acc.append(ch)
        used += cw
        idx += 1
        # Include any trailing combining marks attached to this base char
        while idx < n and unicodedata.combining(text[idx]):
            acc.append(text[idx])
            idx += 1
    return "".join(acc), text[idx:]


def truncate_text(text: str, max_width: int, ellipsis: str = "...") -> str:
    """Truncate ``text`` so ``display_width(result) <= max_width``."""
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    ell_w = display_width(ellipsis)
    if ell_w >= max_width:
        head, _ = _slice_by_display_width(ellipsis, max_width)
        return head
    head, _ = _slice_by_display_width(text, max_width - ell_w)
    return head + ellipsis


def pad_text(text: str, target_width: int, align: str = "left") -> str:
    """Pad (or truncate) ``text`` to ``target_width`` terminal columns."""
    if target_width <= 0:
        return ""
    cur = display_width(text)
    if cur > target_width:
        text = truncate_text(text, target_width)
        cur = display_width(text)
    pad = max(0, target_width - cur)
    if align == "right":
        return (" " * pad) + text
    if align == "center":
        left = pad // 2
        right = pad - left
        return (" " * left) + text + (" " * right)
    return text + (" " * pad)


def _split_line_to_width(text: str, max_width: int) -> List[str]:
    """Hard-split a single line by display width so every chunk fits ``max_width``."""
    if max_width <= 0:
        return [""]
    if display_width(text) <= max_width:
        return [text]
    out: List[str] = []
    remaining = text
    while remaining:
        head, tail = _slice_by_display_width(remaining, max_width)
        if not head:
            break
        out.append(head)
        remaining = tail
    return out or [""]


def wrap_text(
    text: str,
    width: int,
    initial_indent: str = "",
    subsequent_indent: str = "",
) -> List[str]:
    """Wrap ``text`` to ``width`` terminal columns using ``textwrap`` and ``unicodedata``.

    Every returned line is guaranteed to satisfy ``display_width(line) <= width``.
    """
    w = max(1, int(width))
    raw_lines = str(text).splitlines() or [""]
    result: List[str] = []

    for para_idx, para in enumerate(raw_lines):
        init_ind = initial_indent if para_idx == 0 else subsequent_indent
        sub_ind = subsequent_indent

        # Clamp indents if they leave no room for content
        if display_width(init_ind) >= w:
            init_ind = ""
        if display_width(sub_ind) >= w:
            sub_ind = ""

        if not para:
            result.append(init_ind.rstrip())
            continue

        init_avail = max(1, w - display_width(init_ind))
        sub_avail = max(1, w - display_width(sub_ind))

        # Use textwrap for word-boundary wrapping, then enforce display_width strictly
        wrapped = textwrap.wrap(
            para,
            width=max(1, min(init_avail, sub_avail) if init_ind == sub_ind else w),
            initial_indent=init_ind,
            subsequent_indent=sub_ind,
            break_long_words=True,
            break_on_hyphens=False,
        )
        if not wrapped:
            wrapped = [init_ind]

        # Enforce display_width <= w (handles wide CJK chars or indent edge cases)
        for line_idx, line in enumerate(wrapped):
            if display_width(line) <= w:
                result.append(line)
                continue
            prefix = init_ind if (para_idx == 0 and line_idx == 0) else sub_ind
            content = line[len(prefix) :] if prefix and line.startswith(prefix) else line
            avail = max(1, w - display_width(prefix))
            chunks = _split_line_to_width(content, avail)
            for chunk_idx, chunk in enumerate(chunks):
                p = prefix if chunk_idx == 0 else sub_ind
                if display_width(p) + display_width(chunk) > w:
                    p = ""
                result.append(p + chunk)

    return result


def render_rule(
    width: Optional[int] = None,
    *,
    char: str = "-",
    max_width: Optional[int] = None,
) -> str:
    """Render a horizontal rule clamped to the resolved terminal width."""
    w = resolve_terminal_width(width)
    target = min(w, max_width) if max_width is not None else w
    if target <= 0:
        return ""
    unit = char or "-"
    unit_w = display_width(unit)
    if unit_w <= 0:
        unit = "-"
        unit_w = 1
    count = target // unit_w
    return unit * count


def render_banner(
    title: str,
    width: Optional[int] = None,
    *,
    compact_title: Optional[str] = None,
    fill_char: str = "=",
) -> List[str]:
    """Render a tiered section banner that never exceeds the resolved width."""
    w = resolve_terminal_width(width)
    tier = select_layout_tier(w)

    if tier == TIER_WIDE:
        full = f"{fill_char * 3} {title} {fill_char * 3}"
        if display_width(full) <= w:
            return [full]
        compact = f"{fill_char * 2} {compact_title or title} {fill_char * 2}"
        if display_width(compact) <= w:
            return [compact]
        return wrap_text(title, w)

    if tier == TIER_COMPACT:
        t = compact_title or title
        framed = f"{fill_char * 2} {t} {fill_char * 2}"
        if display_width(framed) <= w:
            return [framed]
        if display_width(t) <= w:
            return [t]
        return wrap_text(t, w)

    # Narrow (< 60): compact wrapped title with a matching rule underline
    t = compact_title or title
    title_lines = wrap_text(t, w)
    rule_w = min(w, max((display_width(line) for line in title_lines), default=w))
    return title_lines + [render_rule(w, char=fill_char, max_width=rule_w)]


def render_kv_section(
    items: Sequence[Tuple[str, Any]],
    width: Optional[int] = None,
    *,
    label_width: Optional[int] = None,
    separator: str = " : ",
    indent: str = "",
) -> List[str]:
    """Render key-value pairs adapting to wide, compact, and narrow tiers."""
    w = resolve_terminal_width(width)
    tier = select_layout_tier(w)
    lines: List[str] = []

    if not items:
        return lines

    if tier == TIER_NARROW:
        sub_indent = indent + "  "
        if display_width(sub_indent) >= w:
            sub_indent = ""
        for raw_key, raw_val in items:
            key = str(raw_key)
            val = str(raw_val)
            inline = f"{indent}{key}: {val}"
            if display_width(inline) <= w:
                lines.append(inline)
                continue
            prefix = f"{indent}{key}: "
            if (
                display_width(prefix) <= max(12, w // 2)
                and not (
                    " " not in val
                    and display_width(sub_indent) + display_width(val) <= w
                )
            ):
                lines.extend(
                    wrap_text(
                        val,
                        w,
                        initial_indent=prefix,
                        subsequent_indent=sub_indent,
                    )
                )
            else:
                lines.extend(wrap_text(f"{key}:", w, initial_indent=indent, subsequent_indent=indent))
                lines.extend(
                    wrap_text(
                        val,
                        w,
                        initial_indent=sub_indent,
                        subsequent_indent=sub_indent,
                    )
                )
        return lines

    # Wide or compact: aligned label + separator + wrapped value
    max_key_w = max(display_width(str(k)) for k, _ in items)
    req_label_w = label_width if label_width is not None else max_key_w
    sep_w = display_width(separator)
    ind_w = display_width(indent)

    if tier == TIER_COMPACT:
        max_allowed_label = max(8, min(req_label_w, ((w - ind_w - sep_w) * 2) // 5))
    else:
        max_allowed_label = max(8, min(req_label_w, (w - ind_w - sep_w) // 2))

    eff_label_w = max(1, max_allowed_label)
    val_indent = " " * (ind_w + eff_label_w + sep_w)
    if display_width(val_indent) >= w - 10:
        val_indent = indent + "  "

    for raw_key, raw_val in items:
        key = str(raw_key)
        val = str(raw_val)
        padded_key = pad_text(key, eff_label_w, align="left")
        prefix = f"{indent}{padded_key}{separator}"
        lines.extend(
            wrap_text(
                val,
                w,
                initial_indent=prefix,
                subsequent_indent=val_indent,
            )
        )

    return lines


def render_kv_cards(
    cards: Sequence[Tuple[str, Sequence[Tuple[str, Any]]]],
    width: Optional[int] = None,
    *,
    rule_char: str = "-",
) -> List[str]:
    """Render stacked key-value cards suitable for narrow viewports."""
    w = resolve_terminal_width(width)
    lines: List[str] = []
    for idx, (heading, fields) in enumerate(cards):
        if idx > 0:
            lines.append(render_rule(w, char=rule_char, max_width=min(w, 24)))
        header_text = f"[{heading}]"
        lines.extend(wrap_text(header_text, w))
        for raw_key, raw_val in fields:
            key = str(raw_key)
            val = str(raw_val)
            inline = f"  {key}: {val}"
            if display_width(inline) <= w:
                lines.append(inline)
                continue
            prefix = f"  {key}: "
            if display_width(prefix) <= max(14, w // 2):
                lines.extend(
                    wrap_text(
                        val,
                        w,
                        initial_indent=prefix,
                        subsequent_indent="    ",
                    )
                )
            else:
                lines.extend(wrap_text(f"  {key}:", w, initial_indent="", subsequent_indent="  "))
                lines.extend(wrap_text(val, w, initial_indent="    ", subsequent_indent="    "))
    return lines


def _allocate_column_widths(
    columns: Sequence[TableColumn],
    rows: Sequence[Mapping[str, Any]],
    total_width: int,
    gap: int = 1,
) -> List[int]:
    """Compute column widths guaranteed to satisfy ``sum(widths) + gap*(n-1) <= total_width``."""
    n = len(columns)
    if n == 0:
        return []
    avail = max(n, total_width - gap * (n - 1))

    natural: List[int] = []
    mins: List[int] = []
    for col in columns:
        max_cell = display_width(col.header)
        for row in rows:
            val = str(row.get(col.key, ""))
            for sub in val.splitlines() or [""]:
                cw = display_width(sub)
                if cw > max_cell:
                    max_cell = cw
        if col.max_width is not None:
            max_cell = min(max_cell, col.max_width)
        min_w = max(1, col.min_width)
        nat_w = max(min_w, max_cell)
        natural.append(nat_w)
        mins.append(min_w)

    if sum(natural) <= avail:
        return natural

    # If even minimum widths exceed available width, shrink proportionally
    if sum(mins) > avail:
        widths = [max(1, (m * avail) // sum(mins)) for m in mins]
        while sum(widths) > avail:
            idx = max(range(n), key=lambda i: widths[i])
            if widths[idx] <= 1:
                break
            widths[idx] -= 1
        return widths

    # Start from minimums and distribute extra space toward natural widths
    widths = list(mins)
    remaining = avail - sum(widths)
    while remaining > 0:
        candidates = [i for i in range(n) if widths[i] < natural[i]]
        if not candidates:
            break
        total_weight = sum(max(1, columns[i].weight) for i in candidates)
        progressed = False
        for i in candidates:
            if remaining <= 0:
                break
            deficit = natural[i] - widths[i]
            share = max(1, (remaining * max(1, columns[i].weight)) // total_weight)
            add = min(deficit, share, remaining)
            if add > 0:
                widths[i] += add
                remaining -= add
                progressed = True
        if not progressed:
            break

    return widths


def render_table(
    columns: Sequence[TableColumn],
    rows: Sequence[Mapping[str, Any]],
    width: Optional[int] = None,
    *,
    card_title_key: Optional[str] = None,
    empty_message: Optional[str] = None,
    row_notes_key: Optional[str] = None,
) -> List[str]:
    """Render tabular records across wide, compact, and narrow tiers.

    - ``wide`` (>= 80) and ``compact`` (60-79): aligned multi-column table
      clamped to ``width`` with cell wrapping/truncation and a matching rule.
    - ``narrow`` (< 60): stacked key-value cards via ``render_kv_cards``.
    """
    w = resolve_terminal_width(width)
    tier = select_layout_tier(w)

    if not rows:
        if empty_message:
            return wrap_text(empty_message, w)
        return []

    if tier == TIER_NARROW:
        title_key = card_title_key or (columns[0].key if columns else "")
        cards: List[Tuple[str, List[Tuple[str, Any]]]] = []
        for row in rows:
            heading = str(row.get(title_key, ""))
            fields: List[Tuple[str, Any]] = []
            for col in columns:
                if col.key == title_key:
                    continue
                fields.append((col.header, row.get(col.key, "")))
            if row_notes_key and row.get(row_notes_key):
                note_val = row[row_notes_key]
                if isinstance(note_val, (list, tuple)):
                    for note_label, note_text in note_val:
                        fields.append((str(note_label), note_text))
                else:
                    fields.append(("note", note_val))
            cards.append((heading, fields))
        return render_kv_cards(cards, width=w)

    # Wide or compact multi-column table
    gap = 1
    sep = " " * gap
    col_widths = _allocate_column_widths(columns, rows, w, gap=gap)
    table_w = min(w, sum(col_widths) + gap * max(0, len(columns) - 1))

    lines: List[str] = []
    header_cells = [
        pad_text(col.header, col_w, align=col.align)
        for col, col_w in zip(columns, col_widths)
    ]
    lines.append(sep.join(header_cells).rstrip())
    lines.append(render_rule(w, char="-", max_width=table_w))

    for row in rows:
        wrapped_cols: List[List[str]] = []
        for col, col_w in zip(columns, col_widths):
            raw = str(row.get(col.key, ""))
            if col.wrap:
                cell_lines = wrap_text(raw, col_w)
            else:
                cell_lines = [truncate_text(raw, col_w)]
            wrapped_cols.append(cell_lines or [""])

        row_height = max(len(c) for c in wrapped_cols)
        for line_idx in range(row_height):
            parts = []
            for col, col_w, cell_lines in zip(columns, col_widths, wrapped_cols):
                piece = cell_lines[line_idx] if line_idx < len(cell_lines) else ""
                parts.append(pad_text(piece, col_w, align=col.align))
            lines.append(sep.join(parts).rstrip())

        if row_notes_key and row.get(row_notes_key):
            note_val = row[row_notes_key]
            note_pairs = (
                note_val
                if isinstance(note_val, (list, tuple))
                else [("note", note_val)]
            )
            note_indent = "  " if tier == TIER_COMPACT else "         "
            sub_indent = note_indent + "  "
            for note_label, note_text in note_pairs:
                lines.extend(
                    wrap_text(
                        f"{note_label}: {note_text}",
                        w,
                        initial_indent=note_indent,
                        subsequent_indent=sub_indent,
                    )
                )

    return lines
