#!/bin/sh
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
LOG_DIR="${LOG_DIR:-/root/deck/logs}"
LOG="${LOG:-$LOG_DIR/deck.log}"
RNDIS_KEEP_SCRIPT="${RNDIS_KEEP_SCRIPT:-/root/deck/rndis_keep.py}"
PYTHON_BIN="${PYTHON_BIN:-/usr/bin/python3}"
EXPECTED_UID="${EXPECTED_UID:-0}"

_lk_get_uid() {
  _out=$(stat -c '%u' "$1" 2>/dev/null) || _out=$(stat -f '%u' "$1" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

_lk_get_mode() {
  _out=$(stat -c '%a' "$1" 2>/dev/null) || _out=$(stat -f '%Lp' "$1" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

_lk_verify_trusted_dir() {
  _dir="$1"
  [ -n "$_dir" ] && [ ! -L "$_dir" ] && [ -d "$_dir" ] || return 1
  _uid=$(_lk_get_uid "$_dir") || return 1
  [ "$_uid" = "$EXPECTED_UID" ] || return 1
  _mode=$(_lk_get_mode "$_dir") || return 1
  [ $(( (0$_mode) & 0022 )) -eq 0 ] || return 1
  return 0
}

_lk_verify_trusted_log() {
  _log="$1"
  [ -n "$_log" ] || return 1
  _parent=$(dirname "$_log")
  _lk_verify_trusted_dir "$_parent" || return 1
  [ ! -L "$_log" ] || return 1
  if [ -e "$_log" ]; then
    [ -f "$_log" ] || return 1
    _uid=$(_lk_get_uid "$_log") || return 1
    [ "$_uid" = "$EXPECTED_UID" ] || return 1
    _mode=$(_lk_get_mode "$_log") || return 1
    [ $(( (0$_mode) & 0022 )) -eq 0 ] || return 1
  fi
  return 0
}

if [ ! -e "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
  _lk_parent=$(dirname "$LOG_DIR")
  if _lk_verify_trusted_dir "$_lk_parent"; then
    mkdir -p "$LOG_DIR" 2>/dev/null && chmod 700 "$LOG_DIR" 2>/dev/null || true
  fi
fi

if _lk_verify_trusted_dir "$LOG_DIR" && _lk_verify_trusted_log "$LOG"; then
  TARGET_LOG="$LOG"
else
  TARGET_LOG="/dev/null"
fi

setsid "$PYTHON_BIN" -u "$RNDIS_KEEP_SCRIPT" >> "$TARGET_LOG" 2>&1 < /dev/null &
echo LAUNCH-KEEP-DONE
