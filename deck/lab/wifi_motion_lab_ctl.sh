#!/bin/sh
# Isolated opt-in trust verifier and launcher for deck/lab/wifi_motion_lab.py.
# Kept strictly under deck/lab/ so production deck/deck_watchdog.sh remains
# completely free of experimental lab hooks.
command set -o posix 2>/dev/null || true

DECK="${DECK:-/root/deck}"
LAB_RUNTIME_ROOT="${DECK_LAB_RUNTIME_ROOT:-/data/local/lab}"
LAB_LOG_DIR="$LAB_RUNTIME_ROOT/wifi_motion_lab"
LAB_LOG="$LAB_LOG_DIR/wifi_motion_lab.log"
TRUST_ERR=""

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
  while [ "$_dir" != "/" ]; do
    case "$_dir" in
      */) _dir="${_dir%/}" ;;
      *) break ;;
    esac
  done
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
  case "$_mode" in
    *[2367]?|*[2367])
      TRUST_ERR="directory $_dir has unsafe mode $_mode (group/world-writable)"
      return 1
      ;;
  esac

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
  case "$_mode" in
    *[2367]?|*[2367])
      TRUST_ERR="script $_script has unsafe mode $_mode (group/world-writable)"
      return 1
      ;;
  esac

  return 0
}

verify_trusted_pycache() {
  _cache_base="$1"
  _cache_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_cache_base" ]; then
    TRUST_ERR="empty directory path"
    return 1
  fi
  while [ "$_cache_base" != "/" ]; do
    case "$_cache_base" in
      */) _cache_base="${_cache_base%/}" ;;
      *) break ;;
    esac
  done
  if [ "$_cache_base" = "/" ]; then
    _cache_prefix=""
  else
    _cache_prefix="$_cache_base"
  fi

  _cache_dir="$_cache_prefix/__pycache__"
  if [ -e "$_cache_dir" ] || [ -L "$_cache_dir" ]; then
    if ! verify_trusted_dir "$_cache_dir" "$_cache_uid"; then
      TRUST_ERR="pycache $TRUST_ERR"
      return 1
    fi
    for _cache_entry in "$_cache_dir"/* "$_cache_dir"/.*; do
      case "$_cache_entry" in
        "$_cache_dir/."|"$_cache_dir/..") continue ;;
      esac
      if [ ! -e "$_cache_entry" ] && [ ! -L "$_cache_entry" ]; then
        continue
      fi
      if ! verify_trusted_script "$_cache_entry" "$_cache_uid"; then
        TRUST_ERR="pycache $TRUST_ERR"
        return 1
      fi
    done
  fi

  for _pyc_file in "$_cache_prefix"/*.pyc "$_cache_prefix"/.*.pyc; do
    if [ ! -e "$_pyc_file" ] && [ ! -L "$_pyc_file" ]; then
      continue
    fi
    if ! verify_trusted_script "$_pyc_file" "$_cache_uid"; then
      TRUST_ERR="bytecode $TRUST_ERR"
      return 1
    fi
  done

  return 0
}

# Validate optional deck/lab/wifi_motion_lab.py target behind full trust checks.
check_wifi_motion_lab_target() {
  _lab_script="$1"
  _target_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_lab_script" ]; then
    TRUST_ERR="empty lab script path"
    return 1
  fi

  _lab_dir=$(dirname "$_lab_script")
  _deck_dir=$(dirname "$_lab_dir")
  _repo_root=$(dirname "$_deck_dir")
  if ! verify_trusted_dir "$_repo_root" "$_target_uid"; then
    TRUST_ERR="repo root $TRUST_ERR"
    return 1
  fi
  if ! verify_trusted_dir "$_deck_dir" "$_target_uid"; then
    TRUST_ERR="deck $TRUST_ERR"
    return 1
  fi

  if ! verify_trusted_script "$_lab_script" "$_target_uid"; then
    return 1
  fi

  for _lab_mod in \
    "$_lab_dir/runtime.py" \
    "$_lab_dir/validation.py" \
    "$_lab_dir/terminal_layout.py" \
    "$_lab_dir/wifi_sockets.py" \
    "$_deck_dir/terminal_layout.py" \
    "$_deck_dir/wifi_sockets.py"
  do
    if ! verify_trusted_script "$_lab_mod" "$_target_uid"; then
      return 1
    fi
  done

  for _init_mod in "$_lab_dir/__init__.py" "$_deck_dir/__init__.py"; do
    if [ -e "$_init_mod" ] || [ -L "$_init_mod" ]; then
      if ! verify_trusted_script "$_init_mod" "$_target_uid"; then
        return 1
      fi
    fi
  done

  for _cache_target in "$_lab_dir" "$_deck_dir"; do
    if ! verify_trusted_pycache "$_cache_target" "$_target_uid"; then
      return 1
    fi
  done

  return 0
}

launch_wifi_motion_lab() {
  _expected_uid="${1:-0}"
  shift 2>/dev/null || true
  _lab_script="$DECK/lab/wifi_motion_lab.py"
  _lab_enable_flag="$DECK/lab/.enable_wifi_motion_lab"

  if [ "${DECK_ENABLE_WIFI_MOTION_LAB:-0}" != "1" ] && ! verify_trusted_script "$_lab_enable_flag" "$_expected_uid"; then
    printf '[LAB] STANDBY: opt-in required (set DECK_ENABLE_WIFI_MOTION_LAB=1)\n' >&2
    return 0
  fi

  if ! check_wifi_motion_lab_target "$_lab_script" "$_expected_uid"; then
    printf '[LAB] REFUSED %s: %s\n' "$_lab_script" "$TRUST_ERR" >&2
    return 1
  fi

  mkdir -p "$LAB_LOG_DIR" 2>/dev/null || true
  if [ "${DECK_WIFI_MOTION_LAB_LOG_SAMPLES:-0}" != "1" ]; then
    set -- --sample-log-interval-s 5.0 "$@"
  fi
  exec /usr/bin/python3 -I -B -u "$_lab_script" "$@"
}

if [ "${DECK_LAB_CTL_LIB_ONLY:-0}" != "1" ]; then
  launch_wifi_motion_lab 0 "$@"
fi
