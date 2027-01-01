"""Canonical Ghost Deck CLI branding helper (stdlib-only, zero subprocesses).

Renders the 6-line UTF-8 block-letter ``GHOST DECK`` wordmark from
``README.md:L4-L9`` on interactive TTYs of at least 80 columns, falls back to
a compact single-line header on narrow TTYs, and suppresses banner output on
non-TTY streams or when ``--json``, ``--quiet``, ``--no-banner``, or
``GHOST_DECK_NO_BANNER=1`` is active.

Operating guarantees:
- OFFLINE-FIRST: Python 3 standard library only; zero external dependencies.
- ZERO SUBPROCESSES: Static UTF-8 strings + ``os``/``sys``/``shutil`` checks.
- MONOSPACE BOUNDS: Every rendered banner line fits within 79 columns (and
  within ``width`` when ``width < 80``).
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import unicodedata
from typing import Any, Mapping, Optional, Tuple

WORDMARK_LINES: Tuple[str, ...] = (
    " ██████╗ ██╗  ██╗ ██████╗ ███████╗████████╗    ██████╗ ███████╗ ██████╗██╗  ██╗",
    "██╔════╝ ██║  ██║██╔═══██╗██╔════╝╚══██╔══╝    ██╔══██╗██╔════╝██╔════╝██║ ██╔╝",
    "██║  ███╗███████║██║   ██║███████╗   ██║       ██║  ██║█████╗  ██║     █████╔╝",
    "██║   ██║██╔══██║██║   ██║╚════██║   ██║       ██║  ██║██╔══╝  ██║     ██╔═██╗",
    "╚██████╔╝██║  ██║╚██████╔╝███████║   ██║       ██████╔╝███████╗╚██████╗██║  ██╗",
    " ╚═════╝ ╚═╝  ╚═╝ ╚═════╝ ╚══════╝   ╚═╝       ╚═════╝ ╚══════╝ ╚═════╝╚═╝  ╚═╝",
)
WORDMARK: str = "\n".join(WORDMARK_LINES)

WORDMARK_MIN_COLUMNS: int = 80
MAX_BANNER_COLUMNS: int = 79
NO_BANNER_ENV: str = "GHOST_DECK_NO_BANNER"

_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_TAG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def display_width(text: str) -> int:
    """Return monospace column width of a single-line UTF-8 string."""
    width = 0
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in ("Mn", "Me", "Cf"):
            continue
        if unicodedata.east_asian_width(ch) in ("W", "F"):
            width += 2
        else:
            width += 1
    return width


def _truncate_columns(text: str, max_columns: int) -> str:
    """Truncate ``text`` so its monospace column width is at most ``max_columns``."""
    if max_columns <= 0:
        return ""
    if display_width(text) <= max_columns:
        return text
    if max_columns <= 3:
        out = []
        used = 0
        for ch in text:
            w = display_width(ch)
            if used + w > max_columns:
                break
            out.append(ch)
            used += w
        return "".join(out)

    budget = max_columns - 3
    out = []
    used = 0
    for ch in text:
        w = display_width(ch)
        if used + w > budget:
            break
        out.append(ch)
        used += w
    return "".join(out).rstrip() + "..."


def _flatten(text: str) -> str:
    return " ".join(str(text).split())


def format_tag(tool: str) -> str:
    """Format a normalized ``[ghost-deck:<tool>]`` tag."""
    slug = _TAG_NON_ALNUM_RE.sub("-", str(tool).strip().lower()).strip("-")
    if not slug:
        slug = "cli"
    return f"[ghost-deck:{slug}]"


def format_header(
    tool: str,
    subtitle: Optional[str] = None,
    *,
    max_width: int = MAX_BANNER_COLUMNS,
) -> str:
    """Format a single-line ``[ghost-deck:<tool>]`` header within ``max_width``."""
    limit = min(MAX_BANNER_COLUMNS, max(1, int(max_width)))
    tag = format_tag(tool)
    clean_sub = _flatten(subtitle) if subtitle else ""
    line = f"{tag} {clean_sub}" if clean_sub else tag
    return _truncate_columns(line, limit)


def _is_env_suppressed(environ: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    raw = env.get(NO_BANNER_ENV, "")
    return str(raw).strip().lower() in _TRUTHY_ENV_VALUES


def _is_stream_tty(stream: Any) -> bool:
    isatty = getattr(stream, "isatty", None)
    if not callable(isatty):
        return False
    try:
        return bool(isatty())
    except Exception:
        return False


def get_terminal_width(
    stream: Any = None,
    *,
    environ: Optional[Mapping[str, str]] = None,
    default: int = WORDMARK_MIN_COLUMNS,
) -> int:
    """Detect terminal width in columns using env and stdlib calls only."""
    env = os.environ if environ is None else environ
    raw_cols = env.get("COLUMNS")
    if raw_cols is not None:
        try:
            cols = int(str(raw_cols).strip())
            if cols > 0:
                return cols
        except (TypeError, ValueError):
            pass

    target = sys.stdout if stream is None else stream
    fileno = getattr(target, "fileno", None)
    if callable(fileno):
        try:
            cols = os.get_terminal_size(fileno()).columns
            if cols > 0:
                return cols
        except (OSError, ValueError, AttributeError):
            pass

    try:
        cols = shutil.get_terminal_size(fallback=(default, 24)).columns
        if cols > 0:
            return cols
    except Exception:
        pass
    return default


def is_banner_suppressed(
    *,
    stream: Any = None,
    json_mode: bool = False,
    quiet: bool = False,
    no_banner: bool = False,
    environ: Optional[Mapping[str, str]] = None,
    force_tty: Optional[bool] = None,
) -> bool:
    """Return True when CLI banner output must be suppressed."""
    if json_mode or quiet or no_banner:
        return True
    if _is_env_suppressed(environ):
        return True
    if force_tty is not None:
        return not bool(force_tty)
    target = sys.stdout if stream is None else stream
    return not _is_stream_tty(target)


def render_compact_banner(
    tool: str,
    subtitle: Optional[str] = None,
    *,
    width: Optional[int] = None,
) -> str:
    """Render a compact single-line header for narrow TTYs (< 80 columns)."""
    limit = MAX_BANNER_COLUMNS if width is None else min(MAX_BANNER_COLUMNS, max(1, int(width)))
    tag = format_tag(tool)
    clean_sub = _flatten(subtitle) if subtitle else ""

    base = f"GHOST DECK :: {tag}"
    if clean_sub:
        with_sub = f"{base} {clean_sub}"
        if display_width(with_sub) <= limit:
            return with_sub
    if display_width(base) <= limit:
        return base
    if display_width(tag) <= limit:
        return tag
    return _truncate_columns(tag, limit)


def render_banner(
    tool: str,
    subtitle: Optional[str] = None,
    *,
    stream: Any = None,
    width: Optional[int] = None,
    json_mode: bool = False,
    quiet: bool = False,
    no_banner: bool = False,
    environ: Optional[Mapping[str, str]] = None,
    force_tty: Optional[bool] = None,
) -> str:
    """Render the canonical Ghost Deck CLI banner, or ``""`` when suppressed."""
    if is_banner_suppressed(
        stream=stream,
        json_mode=json_mode,
        quiet=quiet,
        no_banner=no_banner,
        environ=environ,
        force_tty=force_tty,
    ):
        return ""

    cols = (
        int(width)
        if width is not None
        else get_terminal_width(stream=stream, environ=environ)
    )
    if cols >= WORDMARK_MIN_COLUMNS:
        header = format_header(tool, subtitle, max_width=MAX_BANNER_COLUMNS)
        return f"{WORDMARK}\n{header}"
    return render_compact_banner(tool, subtitle, width=cols)


def print_banner(
    tool: str,
    subtitle: Optional[str] = None,
    *,
    stream: Any = None,
    width: Optional[int] = None,
    json_mode: bool = False,
    quiet: bool = False,
    no_banner: bool = False,
    environ: Optional[Mapping[str, str]] = None,
    force_tty: Optional[bool] = None,
) -> bool:
    """Print the canonical Ghost Deck CLI banner if not suppressed.

    Returns True if a banner was written, False if suppressed.
    """
    rendered = render_banner(
        tool,
        subtitle,
        stream=stream,
        width=width,
        json_mode=json_mode,
        quiet=quiet,
        no_banner=no_banner,
        environ=environ,
        force_tty=force_tty,
    )
    if not rendered:
        return False
    target = sys.stdout if stream is None else stream
    target.write(rendered + "\n")
    flush = getattr(target, "flush", None)
    if callable(flush):
        flush()
    return True


def add_banner_args(
    parser: argparse.ArgumentParser,
    *,
    include_quiet: bool = True,
    include_no_banner: bool = True,
) -> None:
    """Register standard ``--quiet`` and ``--no-banner`` flags without conflicts."""
    existing = getattr(parser, "_option_string_actions", {})
    if include_quiet and "--quiet" not in existing:
        if "-q" not in existing:
            parser.add_argument(
                "-q",
                "--quiet",
                action="store_true",
                help="Suppress interactive banner output.",
            )
        else:
            parser.add_argument(
                "--quiet",
                action="store_true",
                help="Suppress interactive banner output.",
            )
    if include_no_banner and "--no-banner" not in existing:
        parser.add_argument(
            "--no-banner",
            action="store_true",
            help="Suppress the Ghost Deck CLI banner.",
        )


__all__ = [
    "MAX_BANNER_COLUMNS",
    "NO_BANNER_ENV",
    "WORDMARK",
    "WORDMARK_LINES",
    "WORDMARK_MIN_COLUMNS",
    "add_banner_args",
    "display_width",
    "format_header",
    "format_tag",
    "get_terminal_width",
    "is_banner_suppressed",
    "print_banner",
    "render_banner",
    "render_compact_banner",
]
