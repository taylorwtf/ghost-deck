#!/bin/sh
# deck/brand.sh — Shared POSIX sh CLI banner and structured tag helpers for Ghost Deck.
#
# Uses only POSIX shell builtins, printf, [ -t 1 ], and environment checks so
# startup overhead is negligible and offline-first builds require zero packages.

# Normalize a tool slug and emit [ghost-deck:<tool>] or [ghost-deck:<tool>] <msg>.
ghost_deck_tag() {
  _gd_tool="${1:-cli}"
  shift 2>/dev/null || true
  if [ "$#" -gt 0 ]; then
    printf '[ghost-deck:%s] %s\n' "$_gd_tool" "$*"
  else
    printf '[ghost-deck:%s]\n' "$_gd_tool"
  fi
}

# Emit the canonical GHOST DECK banner on wide interactive TTYs (>=80 cols),
# a compact single-line header on narrow interactive TTYs (<80 cols), or nothing
# when stdout is non-TTY or suppressed via GHOST_DECK_NO_BANNER=1 / GHOST_DECK_QUIET=1.
ghost_deck_banner() {
  _gd_tool="${1:-cli}"
  shift 2>/dev/null || true
  _gd_sub="$*"

  case "${GHOST_DECK_NO_BANNER:-0}" in
    1|true|TRUE|yes|YES|on|ON) return 0 ;;
  esac
  case "${GHOST_DECK_QUIET:-0}" in
    1|true|TRUE|yes|YES|on|ON) return 0 ;;
  esac
  [ -t 1 ] || return 0

  _gd_cols="${COLUMNS:-80}"
  case "$_gd_cols" in
    ''|*[!0-9]*) _gd_cols=80 ;;
  esac

  if [ "$_gd_cols" -ge 80 ]; then
    printf '%s\n' \
      ' ██████╗ ██╗  ██╗ ██████╗ ███████╗████████╗    ██████╗ ███████╗ ██████╗██╗  ██╗' \
      '██╔════╝ ██║  ██║██╔═══██╗██╔════╝╚══██╔══╝    ██╔══██╗██╔════╝██╔════╝██║ ██╔╝' \
      '██║  ███╗███████║██║   ██║███████╗   ██║       ██║  ██║█████╗  ██║     █████╔╝' \
      '██║   ██║██╔══██║██║   ██║╚════██║   ██║       ██║  ██║██╔══╝  ██║     ██╔═██╗' \
      '╚██████╔╝██║  ██║╚██████╔╝███████║   ██║       ██████╔╝███████╗╚██████╗██║  ██╗' \
      ' ╚═════╝ ╚═╝  ╚═╝ ╚═════╝ ╚══════╝   ╚═╝       ╚═════╝ ╚══════╝ ╚═════╝╚═╝  ╚═╝'
  fi

  if [ -n "$_gd_sub" ]; then
    printf '[ghost-deck:%s] %s\n' "$_gd_tool" "$_gd_sub"
  else
    printf '[ghost-deck:%s]\n' "$_gd_tool"
  fi
}
