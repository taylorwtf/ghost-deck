#!/usr/bin/env python3
"""Shared zero-dependency CLI banner and structured tag helpers for Ghost Deck.

Strictly uses the Python 3 standard library so offline-first device builds
require zero external packages and incur negligible startup overhead.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from typing import Mapping, Optional, TextIO, Tuple

# Canonical 6-line, 79-column UTF-8 block-letter wordmark from README.md:L4-L9
# (trailing whitespace stripped, maximum width 79 columns).
WORDMARK_LINES: Tuple[str, ...] = (
    " ██████╗ ██╗  ██╗ ██████╗ ███████╗████████╗    ██████╗ ███████╗ ██████╗██╗  ██╗",
    "██╔════╝ ██║  ██║██╔═══██╗██╔════╝╚══██╔══╝    ██╔══██╗██╔════╝██╔════╝██║ ██╔╝",
    "██║  ███╗███████║██║   ██║███████╗   ██║       ██║  ██║█████╗  ██║     █████╔╝",
    "██║   ██║██╔══██║██║   ██║╚════██║   ██║       ██║  ██║██╔══╝  ██║     ██╔═██╗",
    "╚██████╔╝██║  ██║╚██████╔╝███████║   ██║       ██████╔╝███████╗╚██████╗██║  ██╗",
    " ╚═════╝ ╚═╝  ╚═╝ ╚═════╝ ╚══════╝   ╚═╝       ╚═════╝ ╚══════╝ ╚═════╝╚═╝  ╚═╝",
)
WORDMARK: str = "\n".join(WORDMARK_LINES)

MIN_WORDMARK_WIDTH: int = 80
NO_BANNER_ENV: str = "GHOST_DECK_NO_BANNER"
_TRUTHY = frozenset(("1", "true", "yes", "on"))
_SLUG_RE = re.compile(r"[^a-z0-9-]+")


def normalize_tool_name(tool: str) -> str:
    """Normalize a tool identifier to a compact lowercase hyphenated slug."""
    slug = _SLUG_RE.sub("-", str(tool or "").strip().lower()).strip("-")
    return slug or "cli"


def format_tag(tool: str) -> str:
    """Return the canonical structured prefix ``[ghost-deck:<tool>]``."""
    return f"[ghost-deck:{normalize_tool_name(tool)}]"


def format_status(tool: str, message: str = "") -> str:
    """Format a single structured status line with ``[ghost-deck:<tool>]``."""
    tag = format_tag(tool)
    if message:
        return f"{tag} {message}"
    return tag


def format_compact_header(tool: str, subtitle: str = "") -> str:
    """Format the compact single-line splash header used on narrow terminals."""
    return format_status(tool, subtitle)


def _is_env_disabled(env: Optional[Mapping[str, str]] = None) -> bool:
    source = os.environ if env is None else env
    raw = str(source.get(NO_BANNER_ENV, "")).strip().lower()
    return raw in _TRUTHY


def _is_tty(stream: Optional[TextIO] = None) -> bool:
    target = sys.stdout if stream is None else stream
    isatty = getattr(target, "isatty", None)
    if not callable(isatty):
        return False
    try:
        return bool(isatty())
    except Exception:
        return False


def should_show_banner(
    *,
    stream: Optional[TextIO] = None,
    quiet: bool = False,
    no_banner: bool = False,
    json_mode: bool = False,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Return True only when decorative banner output is permitted.

    Banners are suppressed automatically when stdout is not a TTY, when
    ``--json``, ``--quiet``, or ``--no-banner`` is active, or when
    ``GHOST_DECK_NO_BANNER=1`` is set in the environment.
    """
    if quiet or no_banner or json_mode:
        return False
    if _is_env_disabled(env):
        return False
    return _is_tty(stream)


def get_terminal_width(default: int = MIN_WORDMARK_WIDTH) -> int:
    """Return current terminal column width via stdlib without subprocesses."""
    try:
        cols = shutil.get_terminal_size(fallback=(default, 24)).columns
        return cols if cols > 0 else default
    except Exception:
        return default


def render_banner(
    tool: str,
    subtitle: str = "",
    *,
    width: Optional[int] = None,
    stream: Optional[TextIO] = None,
    quiet: bool = False,
    no_banner: bool = False,
    json_mode: bool = False,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Render the GHOST DECK banner or compact header, or ``""`` if suppressed.

    - Wide interactive TTY (``>= 80`` cols): 6-line UTF-8 block-letter wordmark
      followed by ``[ghost-deck:<tool>] <subtitle>``.
    - Narrow interactive TTY (``< 80`` cols): compact single-line
      ``[ghost-deck:<tool>] <subtitle>``.
    - Non-TTY / ``--json`` / ``--quiet`` / ``--no-banner`` / env disabled: ``""``.
    """
    if not should_show_banner(
        stream=stream,
        quiet=quiet,
        no_banner=no_banner,
        json_mode=json_mode,
        env=env,
    ):
        return ""

    cols = get_terminal_width() if width is None else int(width)
    header = format_compact_header(tool, subtitle)
    if cols >= MIN_WORDMARK_WIDTH:
        return f"{WORDMARK}\n{header}"
    return header


def print_banner(
    tool: str,
    subtitle: str = "",
    *,
    width: Optional[int] = None,
    stream: Optional[TextIO] = None,
    quiet: bool = False,
    no_banner: bool = False,
    json_mode: bool = False,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    """Print the rendered banner to ``stream`` (default ``sys.stdout``).

    Returns ``True`` if a banner/header was written, ``False`` if suppressed.
    """
    rendered = render_banner(
        tool,
        subtitle,
        width=width,
        stream=stream,
        quiet=quiet,
        no_banner=no_banner,
        json_mode=json_mode,
        env=env,
    )
    if not rendered:
        return False
    target = sys.stdout if stream is None else stream
    print(rendered, file=target, flush=True)
    return True


def add_banner_args(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Idempotently register ``--quiet`` and ``--no-banner`` on an ArgumentParser."""
    existing = getattr(parser, "_option_string_actions", {})
    if "--quiet" not in existing:
        if "-q" not in existing:
            parser.add_argument(
                "-q",
                "--quiet",
                action="store_true",
                help="Suppress decorative banners and non-essential status output.",
            )
        else:
            parser.add_argument(
                "--quiet",
                action="store_true",
                help="Suppress decorative banners and non-essential status output.",
            )
    if "--no-banner" not in existing:
        parser.add_argument(
            "--no-banner",
            action="store_true",
            help="Suppress the GHOST DECK terminal banner.",
        )
    return parser


__all__ = [
    "MIN_WORDMARK_WIDTH",
    "NO_BANNER_ENV",
    "WORDMARK",
    "WORDMARK_LINES",
    "add_banner_args",
    "format_compact_header",
    "format_status",
    "format_tag",
    "get_terminal_width",
    "normalize_tool_name",
    "print_banner",
    "render_banner",
    "should_show_banner",
]
