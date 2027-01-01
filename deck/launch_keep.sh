#!/bin/sh
export PATH=/usr/bin:/bin:/usr/sbin:/sbin:/system/bin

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

_lk_is_trusted_dir() {
  _dir="$1"
  [ -n "$_dir" ] || return 1
  [ ! -L "$_dir" ] || return 1
  [ -d "$_dir" ] || return 1
  _uid=$(_lk_get_uid "$_dir") || return 1
  [ "$_uid" = "0" ] || return 1
  _mode=$(_lk_get_mode "$_dir") || return 1
  case "$_mode" in
    *[2367]?|*[2367]) return 1 ;;
  esac
  return 0
}

_lk_is_trusted_file() {
  _file="$1"
  [ -n "$_file" ] || return 1
  _lk_is_trusted_dir "$(dirname "$_file")" || return 1
  [ ! -L "$_file" ] || return 1
  [ -f "$_file" ] || return 1
  _uid=$(_lk_get_uid "$_file") || return 1
  [ "$_uid" = "0" ] || return 1
  _mode=$(_lk_get_mode "$_file") || return 1
  case "$_mode" in
    *[2367]?|*[2367]) return 1 ;;
  esac
  return 0
}

if ! _lk_is_trusted_file "/root/deck/rndis_keep.py"; then
  exit 1
fi

LOG_DIR="/root/deck/logs"
LOG="$LOG_DIR/deck.log"
if [ "${DECK_KEEP_LOG:-}" = "/dev/null" ]; then
  LOG="/dev/null"
else
  if [ ! -e "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
    if _lk_is_trusted_dir "$(dirname "$LOG_DIR")"; then
      ( umask 077 && mkdir -p "$LOG_DIR" 2>/dev/null && chmod 700 "$LOG_DIR" 2>/dev/null )
    fi
  fi
  if ! _lk_is_trusted_dir "$LOG_DIR"; then
    LOG="/dev/null"
  elif [ -L "$LOG" ]; then
    LOG="/dev/null"
  elif [ -e "$LOG" ]; then
    if ! _lk_is_trusted_file "$LOG"; then
      LOG="/dev/null"
    fi
  else
    if ! ( umask 077 && : >> "$LOG" 2>/dev/null ) || ! _lk_is_trusted_file "$LOG"; then
      LOG="/dev/null"
    fi
  fi
fi

setsid /usr/bin/python3 -u /root/deck/rndis_keep.py >> "$LOG" 2>&1 < /dev/null &
echo LAUNCH-KEEP-DONE
