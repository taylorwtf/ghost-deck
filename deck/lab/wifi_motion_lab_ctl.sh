#!/bin/sh
# Isolated opt-in trust verifier and launcher for deck/lab/wifi_motion_lab.py.
# Kept strictly under deck/lab/ so production deck/deck_watchdog.sh remains
# completely free of experimental lab hooks.

DECK="${DECK:-/root/deck}"
LAB_RUNTIME_ROOT="${DECK_LAB_RUNTIME_ROOT:-/data/local/lab}"
LAB_LOG_DIR="$LAB_RUNTIME_ROOT/wifi_motion_lab"
LAB_LOG="$LAB_LOG_DIR/wifi_motion_lab.log"
TRUST_ERR=""
BRAND_HELPER="${BRAND_HELPER:-$DECK/brand.sh}"
if [ -f "$BRAND_HELPER" ] && [ ! -L "$BRAND_HELPER" ] && [ -r "$BRAND_HELPER" ]; then
  # shellcheck source=../brand.sh
  . "$BRAND_HELPER"
else
  ghost_deck_tag() {
    _gd_tool="${1:-wifi-motion-lab}"
    shift 2>/dev/null || true
    if [ "$#" -gt 0 ]; then
      printf '[ghost-deck:%s] %s\n' "$_gd_tool" "$*"
    else
      printf '[ghost-deck:%s]\n' "$_gd_tool"
    fi
  }
fi

get_uid() {
  _path="$1"
  _out=$(stat -c '%u' "$_path" 2>/dev/null) || _out=$(stat -f '%u' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

get_mode() {
  _path="$1"
  _out=$(stat -c '%a' "$_path" 2>/dev/null) || _out=$(stat -f '%Lp' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

verify_trusted_dir() {
  _dir="$1"
  _expected_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_dir" ]; then
    TRUST_ERR="empty directory path"
    return 1
  fi
  if [ -L "$_dir" ]; then
    TRUST_ERR="directory $_dir is a symlink"
    return 1
  fi
  if [ ! -d "$_dir" ]; then
    TRUST_ERR="directory $_dir does not exist"
    return 1
  fi

  _uid=$(get_uid "$_dir") || {
    TRUST_ERR="failed to stat uid for directory $_dir"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    TRUST_ERR="directory $_dir owned by uid $_uid (expected $_expected_uid)"
    return 1
  fi

  _mode=$(get_mode "$_dir") || {
    TRUST_ERR="failed to stat mode for directory $_dir"
    return 1
  }
  if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
    TRUST_ERR="directory $_dir has unsafe mode $_mode (group/world-writable)"
    return 1
  fi

  return 0
}

verify_trusted_script() {
  _script="$1"
  _expected_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_script" ]; then
    TRUST_ERR="empty script path"
    return 1
  fi

  _parent=$(dirname "$_script")
  if ! verify_trusted_dir "$_parent" "$_expected_uid"; then
    TRUST_ERR="parent $TRUST_ERR"
    return 1
  fi

  if [ -L "$_script" ]; then
    TRUST_ERR="script $_script is a symlink"
    return 1
  fi
  if [ ! -f "$_script" ]; then
    TRUST_ERR="script $_script is not a regular file"
    return 1
  fi

  _uid=$(get_uid "$_script") || {
    TRUST_ERR="failed to stat uid for script $_script"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    TRUST_ERR="script $_script owned by uid $_uid (expected $_expected_uid)"
    return 1
  fi

  _mode=$(get_mode "$_script") || {
    TRUST_ERR="failed to stat mode for script $_script"
    return 1
  }
  if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
    TRUST_ERR="script $_script has unsafe mode $_mode (group/world-writable)"
    return 1
  fi

  return 0
}

# Validate optional deck/lab/wifi_motion_lab.py target behind full trust checks.
check_wifi_motion_lab_target() {
  _lab_script="$1"
  _expected_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_lab_script" ]; then
    TRUST_ERR="empty lab script path"
    return 1
  fi

  _lab_dir=$(dirname "$_lab_script")
  _deck_dir=$(dirname "$_lab_dir")
  if ! verify_trusted_dir "$_deck_dir" "$_expected_uid"; then
    TRUST_ERR="deck $TRUST_ERR"
    return 1
  fi

  verify_trusted_script "$_lab_script" "$_expected_uid"
}

launch_wifi_motion_lab() {
  _expected_uid="${1:-0}"
  shift 2>/dev/null || true
  _lab_script="$DECK/lab/wifi_motion_lab.py"
  _lab_enable_flag="$DECK/lab/.enable_wifi_motion_lab"

  if [ "${DECK_ENABLE_WIFI_MOTION_LAB:-0}" != "1" ] && ! verify_trusted_script "$_lab_enable_flag" "$_expected_uid"; then
    ghost_deck_tag "wifi-motion-lab" "STANDBY: opt-in required (set DECK_ENABLE_WIFI_MOTION_LAB=1)" >&2
    return 0
  fi

  if ! check_wifi_motion_lab_target "$_lab_script" "$_expected_uid"; then
    ghost_deck_tag "wifi-motion-lab" "REFUSED $_lab_script: $TRUST_ERR" >&2
    return 1
  fi

  mkdir -p "$LAB_LOG_DIR" 2>/dev/null || true
  exec /usr/bin/python3 -u "$_lab_script" "$@"
}

if [ "${DECK_LAB_CTL_LIB_ONLY:-0}" != "1" ]; then
  launch_wifi_motion_lab 0 "$@"
fi
