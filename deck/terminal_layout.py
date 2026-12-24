"""Shared stdlib-only terminal layout utility with ANSI safety, boxes, and tiered fallbacks.

Provides deterministic width resolution, ANSI-aware Unicode display-width
measurement, wrapping/truncation with SGR state preservation, Unicode/ASCII
box and multi-section panel renderers, and tiered renderers for banners,
horizontal rules, key-value sections, stacked key-value cards, and tabular
records.

Layout tiers:
- ``wide``    (>= 80 columns): full banners, aligned key-value sections, and
  multi-column tables clamped to the resolved width.
- ``compact`` (60-79 columns): compact banners, shortened rules, and compact
  tables with wrapped or truncated cells.
- ``narrow``  (< 60 columns): compact titles with stacked key-value cards so
  narrow tablet/phone SSH viewports never wrap table rows unpredictably.

Uses only Python 3 standard library modules (``dataclasses``, ``os``, ``re``,
``shutil``, ``sys``, ``textwrap``, ``unicodedata``, ``typing``) with zero
subprocess calls and minimal import overhead.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import re
import shutil
import sys
import textwrap
import unicodedata
from typing import Any, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

DEFAULT_TERMINAL_WIDTH = 80
WIDE_MIN_WIDTH = 80
COMPACT_MIN_WIDTH = 60

TIER_WIDE = "wide"
TIER_COMPACT = "compact"
TIER_NARROW = "narrow"

_ANSI_SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
_ANSI_RESET = "\x1b[0m"
_WHITESPACE_SPLIT_RE = re.compile(r"(\s+)")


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


@dataclass(frozen=True)
class BoxStyle:
    """Box-drawing character set for ``render_box`` and ``render_panel``."""

    top_left: str
    horizontal: str
    top_right: str
    vertical: str
    bottom_left: str
    bottom_right: str
    left_tee: str
    right_tee: str


UNICODE_LIGHT = BoxStyle(
    top_left="┌",
    horizontal="─",
    top_right="┐",
    vertical="│",
    bottom_left="└",
    bottom_right="┘",
    left_tee="├",
    right_tee="┤",
)

UNICODE_DOUBLE = BoxStyle(
    top_left="╔",
    horizontal="═",
    top_right="╗",
    vertical="║",
    bottom_left="╚",
    bottom_right="╝",
    left_tee="╠",
    right_tee="╣",
)

ASCII = BoxStyle(
    top_left="+",
    horizontal="-",
    top_right="+",
    vertical="|",
    bottom_left="+",
    bottom_right="+",
    left_tee="+",
    right_tee="+",
)

__all__ = [
    "ASCII",
    "BoxStyle",
    "COMPACT_MIN_WIDTH",
    "DEFAULT_TERMINAL_WIDTH",
    "TIER_COMPACT",
    "TIER_NARROW",
    "TIER_WIDE",
    "TableColumn",
    "UNICODE_DOUBLE",
    "UNICODE_LIGHT",
    "WIDE_MIN_WIDTH",
    "char_width",
    "display_width",
    "pad_text",
    "render_banner",
    "render_box",
    "render_kv_cards",
    "render_kv_section",
    "render_panel",
    "render_rule",
    "render_table",
    "resolve_terminal_width",
    "select_layout_tier",
    "strip_ansi",
    "truncate_text",
    "wrap_text",
]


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


def strip_ansi(text: str) -> str:
    """Remove ANSI SGR CSI escape sequences from ``text``."""
    if "\x1b" not in text:
        return text
    return _ANSI_SGR_RE.sub("", text)


def _update_sgr_state(active: List[str], seq: str) -> None:
    """Update active ANSI SGR sequence stack given a new SGR CSI sequence."""
    params = seq[2:-1]
    if not params or params == "0":
        active.clear()
        return

    parts = params.split(";")
    last_reset = -1
    i = 0
    n = len(parts)
    while i < n:
        p = parts[i]
        if p in ("38", "48") and i + 1 < n:
            if parts[i + 1] == "5":
                i += 3
                continue
            if parts[i + 1] == "2":
                i += 5
                continue
        if p in ("", "0"):
            last_reset = i
        i += 1

    if last_reset == -1:
        active.append(seq)
    else:
        active.clear()
        rem = parts[last_reset + 1 :]
        if rem:
            active.append(f"\x1b[{';'.join(rem)}m")


def _is_sgr_full_reset(seq: str) -> bool:
    """Return True if ``seq`` clears all active SGR attributes without setting new ones."""
    probe: List[str] = ["\x1b[1m"]
    _update_sgr_state(probe, seq)
    return not probe


def _is_combining_mark(ch: str) -> bool:
    """Return True if ``ch`` is a zero-width combining or enclosing mark."""
    return bool(unicodedata.combining(ch)) or unicodedata.category(ch) in ("Mn", "Me")


def _iter_plain_tokens(seg: str) -> Iterator[Tuple[bool, str, int]]:
    """Yield ``(False, token, width)`` tuples for a plain (non-ANSI) segment."""
    n = len(seg)
    idx = 0
    while idx < n:
        ch = seg[idx]
        if _is_combining_mark(ch):
            yield (False, ch, 0)
            idx += 1
            continue
        cw = char_width(ch)
        end = idx + 1
        while end < n and _is_combining_mark(seg[end]):
            end += 1
        yield (False, seg[idx:end], cw)
        idx = end


def _iter_ansi_tokens(text: str) -> Iterator[Tuple[bool, str, int]]:
    """Yield ``(is_ansi, token, width)`` tuples for ``text``.

    ANSI SGR CSI sequences are yielded as zero-width indivisible tokens.
    Visible characters are grouped with any immediately following combining marks.
    """
    if "\x1b" not in text:
        yield from _iter_plain_tokens(text)
        return

    pos = 0
    n = len(text)
    for match in _ANSI_SGR_RE.finditer(text):
        start, end = match.span()
        if start > pos:
            yield from _iter_plain_tokens(text[pos:start])
        yield (True, match.group(0), 0)
        pos = end

    if pos < n:
        yield from _iter_plain_tokens(text[pos:])


def char_width(ch: str) -> int:
    """Return terminal cell width (0, 1, or 2) for a single Unicode character."""
    if not ch:
        return 0
    if unicodedata.combining(ch):
        return 0
    cat = unicodedata.category(ch)
    if cat in ("Cc", "Cf", "Mn", "Me"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def _expand_tabs_ansi(text: str, tabsize: int = 8) -> str:
    """Expand tab characters to spaces using visible display columns while preserving ANSI SGR."""
    if "\t" not in text:
        return text
    if tabsize <= 0:
        return text.replace("\t", "")
    out: List[str] = []
    col = 0
    for is_ansi, tok, cw in _iter_ansi_tokens(text):
        if is_ansi:
            out.append(tok)
            continue
        if tok[0] == "\t":
            spaces = tabsize - (col % tabsize)
            out.append((" " * spaces) + tok[1:])
            col += spaces
        elif tok[0] in ("\n", "\r"):
            out.append(tok)
            col = 0
        else:
            out.append(tok)
            col += cw
    return "".join(out)


def _flatten_single_line(text: str) -> str:
    """Collapse embedded line breaks into single spaces for single-line fields."""
    if "\n" not in text and "\r" not in text:
        return text
    return text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


def _ensure_sgr_closed(text: str) -> str:
    """Append ``_ANSI_RESET`` if ``text`` leaves any ANSI SGR style active."""
    if "\x1b" not in text:
        return text
    active: List[str] = []
    _advance_sgr_state(active, text)
    if active:
        return text + _ANSI_RESET
    return text


def display_width(text: str) -> int:
    """Calculate terminal display width of ``text`` ignoring ANSI SGR escapes."""
    plain = strip_ansi(text)
    return sum(char_width(ch) for ch in plain)


def _slice_by_display_width_internal(
    text: str,
    max_width: int,
    *,
    force_one: bool = False,
    close_sgr: bool = True,
) -> Tuple[str, str, List[str]]:
    """Split ``text`` into ``(head, tail, active_sgr)`` respecting ANSI SGR and display width.

    When ``force_one`` is True and a single glyph exceeds ``max_width`` on an
    empty accumulator (e.g. a 2-cell CJK character at ``max_width == 1``), the
    glyph is emitted intact in ``head`` rather than dropped.
    """
    if max_width <= 0 or not text:
        return "", text, []

    tokens = list(_iter_ansi_tokens(text))
    acc: List[str] = []
    active_sgr: List[str] = []
    used = 0
    has_visible = False
    idx = 0
    total = len(tokens)

    while idx < total:
        is_ansi, tok, cw = tokens[idx]
        if is_ansi:
            if used >= max_width and has_visible:
                # Consume immediate full reset for already-active style, but do
                # not absorb new style escapes that belong to the tail.
                if active_sgr and _is_sgr_full_reset(tok):
                    acc.append(tok)
                    _update_sgr_state(active_sgr, tok)
                    idx += 1
                    continue
                break
            acc.append(tok)
            _update_sgr_state(active_sgr, tok)
            idx += 1
            continue

        if used + cw > max_width:
            if not has_visible and cw > max_width:
                if force_one:
                    acc.append(tok)
                    used += cw
                    has_visible = True
                    idx += 1
                    # Consume an immediate trailing reset if active
                    while idx < total and tokens[idx][0] and active_sgr and _is_sgr_full_reset(tokens[idx][1]):
                        acc.append(tokens[idx][1])
                        _update_sgr_state(active_sgr, tokens[idx][1])
                        idx += 1
                break
            break

        acc.append(tok)
        used += cw
        if cw > 0 or tok:
            has_visible = True
        idx += 1

    # Consume any immediate full reset right at the boundary
    while idx < total and tokens[idx][0] and active_sgr and _is_sgr_full_reset(tokens[idx][1]):
        acc.append(tokens[idx][1])
        _update_sgr_state(active_sgr, tokens[idx][1])
        idx += 1

    tail_tokens = tokens[idx:]
    tail_raw = "".join(t[1] for t in tail_tokens)

    head = "".join(acc)
    if close_sgr and active_sgr and (has_visible or tail_raw):
        head = head + _ANSI_RESET

    if tail_raw and active_sgr and strip_ansi(tail_raw):
        tail = "".join(active_sgr) + tail_raw
    else:
        tail = tail_raw

    return head, tail, active_sgr


def _slice_by_display_width(
    text: str,
    max_width: int,
    *,
    force_one: bool = False,
) -> Tuple[str, str]:
    """Split ``text`` into ``(head, tail)`` where ``display_width(head) <= max_width``."""
    head, tail, _ = _slice_by_display_width_internal(
        text,
        max_width,
        force_one=force_one,
        close_sgr=True,
    )
    return head, tail


def truncate_text(text: str, max_width: int, ellipsis: str = "...") -> str:
    """Truncate ``text`` so ``display_width(result) <= max_width``, preserving ANSI safety."""
    if max_width <= 0:
        return ""
    text = _expand_tabs_ansi(_flatten_single_line(text))
    if display_width(text) <= max_width:
        return _ensure_sgr_closed(text)
    ell_w = display_width(ellipsis)
    if ell_w >= max_width:
        head, _ = _slice_by_display_width(ellipsis, max_width, force_one=False)
        return _ensure_sgr_closed(head)
    head, _, active_sgr = _slice_by_display_width_internal(
        text,
        max_width - ell_w,
        force_one=False,
        close_sgr=False,
    )
    if active_sgr:
        return head + ellipsis + _ANSI_RESET
    return _ensure_sgr_closed(head + ellipsis)


def pad_text(text: str, target_width: int, align: str = "left") -> str:
    """Pad (or truncate) ``text`` to ``target_width`` terminal columns."""
    if target_width <= 0:
        return ""
    text = _expand_tabs_ansi(_flatten_single_line(text))
    cur = display_width(text)
    if cur > target_width:
        text = truncate_text(text, target_width)
        cur = display_width(text)
    else:
        text = _ensure_sgr_closed(text)
    pad = max(0, target_width - cur)
    if align == "right":
        return (" " * pad) + text
    if align == "center":
        left = pad // 2
        right = pad - left
        return (" " * left) + text + (" " * right)
    return text + (" " * pad)


def _split_line_to_width(text: str, max_width: int) -> List[str]:
    """Hard-split a single line by display width so every chunk fits ``max_width``.

    Single glyphs wider than ``max_width`` (such as 2-cell CJK characters at
    ``max_width == 1``) are emitted intact rather than silently dropped.
    """
    if max_width <= 0:
        return [""]
    if display_width(text) <= max_width:
        return [text]
    out: List[str] = []
    remaining = text
    while remaining:
        if not strip_ansi(remaining):
            break
        head, tail = _slice_by_display_width(remaining, max_width, force_one=True)
        if not head:
            break
        out.append(head)
        if tail == remaining:
            break
        remaining = tail
    return out or [""]


def _advance_sgr_state(active: List[str], text: str) -> None:
    """Advance ``active`` SGR state across all SGR sequences in ``text``."""
    if "\x1b" not in text:
        return
    for match in _ANSI_SGR_RE.finditer(text):
        _update_sgr_state(active, match.group(0))


def _wrap_paragraph_ansi(
    para: str,
    width: int,
    init_ind: str,
    sub_ind: str,
) -> List[str]:
    """Wrap a single paragraph containing ANSI SGR sequences by visible display width."""
    para = _expand_tabs_ansi(para)
    if not strip_ansi(para):
        return [_ensure_sgr_closed(init_ind + para)] if init_ind or para else [""]

    pieces = _WHITESPACE_SPLIT_RE.split(para)
    lines: List[str] = []
    cur_parts: List[str] = []
    cur_w = 0
    line_is_first = True
    line_has_content = False
    active_sgr: List[str] = []
    pending_ws: List[str] = []

    def cur_indent() -> str:
        return init_ind if line_is_first else sub_ind

    def cur_avail() -> int:
        return max(1, width - display_width(cur_indent()))

    def flush_line() -> None:
        nonlocal cur_parts, cur_w, line_is_first, line_has_content, pending_ws
        body = "".join(cur_parts)
        if active_sgr and line_has_content:
            body += _ANSI_RESET
        lines.append(_ensure_sgr_closed(cur_indent() + body))
        cur_parts = []
        cur_w = 0
        line_is_first = False
        line_has_content = False
        pending_ws = []

    for piece in pieces:
        if not piece:
            continue
        if piece.isspace():
            if line_has_content:
                pending_ws.append(piece)
            elif line_is_first and not lines:
                # Preserve leading indentation whitespace if it fits
                ws_w = display_width(piece)
                if cur_w + ws_w <= cur_avail():
                    cur_parts.append(piece)
                    cur_w += ws_w
                    line_has_content = True
            continue

        word_w = display_width(piece)
        avail = cur_avail()

        if line_has_content:
            ws_str = "".join(pending_ws)
            ws_w = display_width(ws_str)
            if cur_w + ws_w + word_w <= avail:
                if ws_str:
                    cur_parts.append(ws_str)
                    cur_w += ws_w
                pending_ws = []
                cur_parts.append(piece)
                cur_w += word_w
                _advance_sgr_state(active_sgr, piece)
                continue
            flush_line()
            avail = cur_avail()

        # Starting a new line with this word
        pending_ws = []
        styled_word = ("".join(active_sgr) + piece) if active_sgr else piece
        if word_w <= avail:
            cur_parts.append(styled_word)
            cur_w = word_w
            line_has_content = True
            _advance_sgr_state(active_sgr, piece)
        else:
            # Hard-split long word across lines while preserving SGR state
            remaining = styled_word
            while remaining and strip_ansi(remaining):
                chunk_avail = cur_avail()
                if display_width(remaining) <= chunk_avail:
                    cur_parts = [remaining]
                    cur_w = display_width(remaining)
                    line_has_content = True
                    break
                head, tail, _ = _slice_by_display_width_internal(
                    remaining,
                    chunk_avail,
                    force_one=True,
                    close_sgr=True,
                )
                if not head:
                    break
                lines.append(_ensure_sgr_closed(cur_indent() + head))
                line_is_first = False
                if tail == remaining:
                    break
                remaining = tail
            _advance_sgr_state(active_sgr, piece)

    if line_has_content or not lines:
        flush_line()

    return lines


def _has_non_unit_width_non_ascii(text: str) -> bool:
    """Return True if ``text`` is non-ASCII and contains any char with display width != 1."""
    return not text.isascii() and any(char_width(ch) != 1 for ch in text)


def wrap_text(
    text: str,
    width: int,
    initial_indent: str = "",
    subsequent_indent: str = "",
) -> List[str]:
    """Wrap ``text`` to ``width`` terminal columns, preserving ANSI SGR state.

    Every returned line satisfies ``display_width(line) <= width`` except when
    a single glyph (such as a 2-cell CJK character) exceeds ``width`` on an
    empty line, in which case the glyph is emitted intact to avoid data loss.
    """
    w = max(1, int(width))
    raw_lines = str(text).splitlines() or [""]
    result: List[str] = []

    for para_idx, para in enumerate(raw_lines):
        init_ind = _expand_tabs_ansi(
            initial_indent if para_idx == 0 else subsequent_indent
        )
        sub_ind = _expand_tabs_ansi(subsequent_indent)

        # Clamp indents if they leave no room for content
        if display_width(init_ind) >= w:
            init_ind = ""
        if display_width(sub_ind) >= w:
            sub_ind = ""

        if not para:
            result.append(_ensure_sgr_closed(init_ind.rstrip()))
            continue

        if (
            "\x1b" in para
            or "\x1b" in init_ind
            or "\x1b" in sub_ind
            or len(init_ind) >= w
            or len(sub_ind) >= w
            or _has_non_unit_width_non_ascii(para)
            or _has_non_unit_width_non_ascii(init_ind)
            or _has_non_unit_width_non_ascii(sub_ind)
        ):
            result.extend(_wrap_paragraph_ansi(para, w, init_ind, sub_ind))
            continue

        para = _expand_tabs_ansi(para)

        # Use textwrap for word-boundary wrapping, then enforce display_width strictly
        wrapped = textwrap.wrap(
            para,
            width=w,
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


def _supports_utf8(stream: Any = None) -> bool:
    """Return True if the target output stream or locale supports UTF-8."""
    target = stream if stream is not None else sys.stdout
    enc = getattr(target, "encoding", None)
    if enc:
        return "utf" in str(enc).lower()
    for env_key in ("LC_ALL", "LC_CTYPE", "LANG"):
        val = os.environ.get(env_key)
        if val:
            return "utf" in val.lower()
    return "utf" in sys.getdefaultencoding().lower()


def _resolve_box_style(
    style: Optional[BoxStyle] = None,
    ascii_only: Optional[bool] = None,
    stream: Any = None,
) -> BoxStyle:
    """Resolve the active ``BoxStyle`` respecting explicit overrides and UTF-8 detection."""
    if ascii_only is True:
        return ASCII
    if style is not None:
        return style
    if ascii_only is False:
        return UNICODE_LIGHT
    return UNICODE_LIGHT if _supports_utf8(stream) else ASCII


def _build_top_border(box: BoxStyle, inner_span: int, title: Optional[str]) -> str:
    """Construct top box border of exact width ``inner_span + 2``."""
    if not title:
        return f"{box.top_left}{box.horizontal * inner_span}{box.top_right}"

    title_str = str(title)
    if inner_span >= 4:
        fitted = truncate_text(title_str, inner_span - 3)
        fitted_w = display_width(fitted)
        rem = max(0, inner_span - 3 - fitted_w)
        return (
            f"{box.top_left}{box.horizontal} {fitted} "
            f"{box.horizontal * rem}{box.top_right}"
        )
    if inner_span == 3:
        fitted = truncate_text(title_str, 1)
        fitted_w = display_width(fitted)
        rem = max(0, inner_span - 2 - fitted_w)
        return f"{box.top_left} {fitted}{' ' * rem} {box.top_right}"

    fitted = truncate_text(title_str, inner_span)
    fitted_w = display_width(fitted)
    rem = max(0, inner_span - fitted_w)
    return f"{box.top_left}{fitted}{box.horizontal * rem}{box.top_right}"


def _normalize_box_lines(lines: Union[str, Sequence[str]]) -> List[str]:
    """Normalize body input into a list of individual lines."""
    if isinstance(lines, str):
        return lines.splitlines() or [""]
    out: List[str] = []
    for item in lines:
        s = str(item)
        if "\n" in s or "\r" in s:
            out.extend(s.splitlines() or [""])
        else:
            out.append(s)
    return out


def _render_box_body_lines(
    raw_lines: Sequence[str],
    box: BoxStyle,
    inner_w: int,
    pad: int,
) -> List[str]:
    """Render wrapped, padded, left/right bordered body lines."""
    pad_str = " " * pad
    out: List[str] = []
    for raw in raw_lines:
        if raw == "":
            out.append(f"{box.vertical}{pad_str}{' ' * inner_w}{pad_str}{box.vertical}")
            continue
        for wl in wrap_text(raw, inner_w):
            padded = pad_text(wl, inner_w, align="left")
            out.append(f"{box.vertical}{pad_str}{padded}{pad_str}{box.vertical}")
    return out


def render_box(
    lines: Union[str, Sequence[str]],
    width: Optional[int] = None,
    *,
    title: Optional[str] = None,
    style: Optional[BoxStyle] = None,
    ascii_only: Optional[bool] = None,
    padding: int = 1,
    stream: Any = None,
) -> List[str]:
    """Render a single framed box with an optional title, clamped to ``width``."""
    w = resolve_terminal_width(width)
    box = _resolve_box_style(style=style, ascii_only=ascii_only, stream=stream)
    body = _normalize_box_lines(lines)

    # Too narrow to frame borders cleanly (need >= 4 cols so 2-cell glyphs fit inside)
    if w < 4:
        out: List[str] = []
        if title:
            out.extend(wrap_text(str(title), w))
        out.append(render_rule(w, char=box.horizontal))
        for raw in body:
            out.extend(wrap_text(raw, w) if raw else [""])
        out.append(render_rule(w, char=box.horizontal))
        return out

    inner_span = w - 2
    pad = max(0, int(padding))
    # Degrade padding when width is tight while keeping inner_w >= 2
    if inner_span - 2 * pad < 2:
        pad = max(0, (inner_span - 2) // 2)
    inner_w = inner_span - 2 * pad

    out = [_build_top_border(box, inner_span, title)]
    out.extend(_render_box_body_lines(body, box, inner_w, pad))
    out.append(f"{box.bottom_left}{box.horizontal * inner_span}{box.bottom_right}")
    return out


def render_panel(
    sections: Sequence[Any],
    width: Optional[int] = None,
    *,
    title: Optional[str] = None,
    style: Optional[BoxStyle] = None,
    ascii_only: Optional[bool] = None,
    padding: int = 1,
    stream: Any = None,
) -> List[str]:
    """Render a multi-section framed panel with horizontal dividers between sections."""
    w = resolve_terminal_width(width)
    box = _resolve_box_style(style=style, ascii_only=ascii_only, stream=stream)

    normalized_sections: List[List[str]] = []
    for sec in sections:
        if isinstance(sec, str):
            normalized_sections.append(_normalize_box_lines(sec))
        elif (
            isinstance(sec, tuple)
            and len(sec) == 2
            and isinstance(sec[0], str)
            and not isinstance(sec[1], str)
        ):
            sec_title, sec_lines = sec
            combined = [sec_title] + _normalize_box_lines(sec_lines)
            normalized_sections.append(combined)
        else:
            normalized_sections.append(_normalize_box_lines(sec))

    if w < 4:
        out: List[str] = []
        if title:
            out.extend(wrap_text(str(title), w))
        out.append(render_rule(w, char=box.horizontal))
        for idx, sec_lines in enumerate(normalized_sections):
            if idx > 0:
                out.append(render_rule(w, char=box.horizontal))
            for raw in sec_lines:
                out.extend(wrap_text(raw, w) if raw else [""])
        out.append(render_rule(w, char=box.horizontal))
        return out

    inner_span = w - 2
    pad = max(0, int(padding))
    if inner_span - 2 * pad < 2:
        pad = max(0, (inner_span - 2) // 2)
    inner_w = inner_span - 2 * pad

    divider = f"{box.left_tee}{box.horizontal * inner_span}{box.right_tee}"
    out = [_build_top_border(box, inner_span, title)]
    for idx, sec_lines in enumerate(normalized_sections):
        if idx > 0:
            out.append(divider)
        out.extend(_render_box_body_lines(sec_lines, box, inner_w, pad))
    out.append(f"{box.bottom_left}{box.horizontal * inner_span}{box.bottom_right}")
    return out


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
    clean_title = _ensure_sgr_closed(_flatten_single_line(str(title)))
    clean_compact = (
        _ensure_sgr_closed(_flatten_single_line(str(compact_title)))
        if compact_title
        else clean_title
    )

    if tier == TIER_WIDE:
        full = _expand_tabs_ansi(f"{fill_char * 3} {clean_title} {fill_char * 3}")
        if display_width(full) <= w:
            return [full]
        compact = _expand_tabs_ansi(
            f"{fill_char * 2} {clean_compact} {fill_char * 2}"
        )
        if display_width(compact) <= w:
            return [compact]
        return wrap_text(clean_title, w)

    if tier == TIER_COMPACT:
        framed = _expand_tabs_ansi(f"{fill_char * 2} {clean_compact} {fill_char * 2}")
        if display_width(framed) <= w:
            return [framed]
        t = _expand_tabs_ansi(clean_compact)
        if display_width(t) <= w:
            return [t]
        return wrap_text(t, w)

    # Narrow (< 60): compact wrapped title with a matching rule underline
    t = clean_compact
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

    exp_indent = _expand_tabs_ansi(indent)

    if tier == TIER_NARROW:
        sub_indent = _expand_tabs_ansi(exp_indent + "  ")
        if display_width(sub_indent) >= w:
            sub_indent = ""
        for raw_key, raw_val in items:
            key = _ensure_sgr_closed(_flatten_single_line(str(raw_key)))
            val = str(raw_val)
            inline = _expand_tabs_ansi(f"{exp_indent}{key}: {val}")
            if "\n" not in val and "\r" not in val and display_width(inline) <= w:
                lines.append(_ensure_sgr_closed(inline))
                continue
            prefix = _expand_tabs_ansi(f"{exp_indent}{key}: ")
            expanded_val = _expand_tabs_ansi(val)
            if (
                display_width(prefix) <= max(12, w // 2)
                and not (
                    " " not in expanded_val
                    and "\n" not in expanded_val
                    and "\r" not in expanded_val
                    and display_width(sub_indent) + display_width(expanded_val) <= w
                )
            ):
                lines.extend(
                    wrap_text(
                        expanded_val,
                        w,
                        initial_indent=prefix,
                        subsequent_indent=sub_indent,
                    )
                )
            else:
                lines.extend(
                    wrap_text(
                        f"{key}:",
                        w,
                        initial_indent=exp_indent,
                        subsequent_indent=exp_indent,
                    )
                )
                lines.extend(
                    wrap_text(
                        expanded_val,
                        w,
                        initial_indent=sub_indent,
                        subsequent_indent=sub_indent,
                    )
                )
        return lines

    # Wide or compact: aligned label + separator + wrapped value
    exp_separator = _expand_tabs_ansi(separator)
    max_key_w = max(
        display_width(_expand_tabs_ansi(_flatten_single_line(str(k))))
        for k, _ in items
    )
    req_label_w = label_width if label_width is not None else max_key_w
    sep_w = display_width(exp_separator)
    ind_w = display_width(exp_indent)

    if tier == TIER_COMPACT:
        max_allowed_label = max(8, min(req_label_w, ((w - ind_w - sep_w) * 2) // 5))
    else:
        max_allowed_label = max(8, min(req_label_w, (w - ind_w - sep_w) // 2))

    eff_label_w = max(1, max_allowed_label)
    val_indent = " " * (ind_w + eff_label_w + sep_w)
    if display_width(val_indent) >= w - 10:
        val_indent = exp_indent + "  "
    if display_width(val_indent) >= w:
        val_indent = ""

    for raw_key, raw_val in items:
        key = _expand_tabs_ansi(_flatten_single_line(str(raw_key)))
        val = str(raw_val)
        padded_key = pad_text(key, eff_label_w, align="left")
        prefix = f"{exp_indent}{padded_key}{exp_separator}"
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
        header_text = f"[{_ensure_sgr_closed(_flatten_single_line(str(heading)))}]"
        lines.extend(wrap_text(header_text, w))
        for raw_key, raw_val in fields:
            key = _ensure_sgr_closed(_flatten_single_line(str(raw_key)))
            val = str(raw_val)
            inline = _expand_tabs_ansi(f"  {key}: {val}")
            if "\n" not in val and "\r" not in val and display_width(inline) <= w:
                lines.append(_ensure_sgr_closed(inline))
                continue
            prefix = _expand_tabs_ansi(f"  {key}: ")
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
                lines.extend(
                    wrap_text(f"  {key}:", w, initial_indent="", subsequent_indent="  ")
                )
                lines.extend(
                    wrap_text(val, w, initial_indent="    ", subsequent_indent="    ")
                )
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
    avail = total_width - gap * (n - 1)
    if avail <= 0:
        return [0] * n
    if avail < n:
        return [1 if i < avail else 0 for i in range(n)]

    natural: List[int] = []
    mins: List[int] = []
    for col in columns:
        max_cell = display_width(_expand_tabs_ansi(_flatten_single_line(col.header)))
        for row in rows:
            val = str(row.get(col.key, ""))
            if col.wrap:
                for sub in val.splitlines() or [""]:
                    cw = display_width(_expand_tabs_ansi(sub))
                    if cw > max_cell:
                        max_cell = cw
            else:
                cw = display_width(_expand_tabs_ansi(_flatten_single_line(val)))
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
    - ``narrow`` (< 60), or whenever column count plus inter-column gaps cannot
      fit within ``width``: stacked key-value cards via ``render_kv_cards``.
    """
    w = resolve_terminal_width(width)
    tier = select_layout_tier(w)

    if not rows:
        if empty_message:
            return wrap_text(empty_message, w)
        return []

    gap = 1
    min_multi_col_width = len(columns) + gap * max(0, len(columns) - 1)
    if tier == TIER_NARROW or (columns and min_multi_col_width > w):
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

    if not columns:
        return []

    # Wide or compact multi-column table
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
