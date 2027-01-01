#!/bin/sh
# Isolated opt-in trust verifier and launcher for deck/lab/wifi_motion_lab.py.
# Kept strictly under deck/lab/ so production deck/deck_watchdog.sh remains
# completely free of experimental lab hooks.

DECK="${DECK:-/root/deck}"
LAB_RUNTIME_ROOT="${DECK_LAB_RUNTIME_ROOT:-/data/local/lab}"
LAB_LOG_DIR="$LAB_RUNTIME_ROOT/wifi_motion_lab"
LAB_LOG="$LAB_LOG_DIR/wifi_motion_lab.log"
TRUST_ERR=""

# Fail-closed loader for canonical shared POSIX trust library (lib-trust.sh).
# Remains strictly isolated from production deck_watchdog.sh control flow.
_lab_load_trust_lib() {
  _tl_cand=""
  if [ -n "${TRUST_LIB:-}" ]; then
    _tl_cand="$TRUST_LIB"
  else
    _tl_sdir=""
    case "$0" in
      */*) _tl_sdir=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd) ;;
    esac
    _tl_pdir=""
    if [ -z "$_tl_sdir" ] && [ -n "${1:-}" ]; then
      case "$1" in
        /*) _tl_pdir=$(dirname -- "$1") ;;
      esac
    fi
    _tl_lib_pwd=""
    if [ "${DECK_LAB_CTL_LIB_ONLY:-0}" = "1" ] || [ "${LIB_ONLY:-0}" = "1" ]; then
      _tl_lib_pwd="${PWD:-}"
    fi
    for _tl_try in \
      "${_tl_sdir:+$_tl_sdir/lib-trust.sh}" \
      "${_tl_sdir:+$(dirname -- "$_tl_sdir")/lib-trust.sh}" \
      "${DECK:+$DECK/lib-trust.sh}" \
      "/root/deck/lib-trust.sh" \
      "${REPO_ROOT:+$REPO_ROOT/boot/lib-trust.sh}" \
      "${_tl_sdir:+$(dirname -- "$_tl_sdir")/boot/lib-trust.sh}" \
      "${_tl_sdir:+$(dirname -- "$(dirname -- "$_tl_sdir")")/boot/lib-trust.sh}" \
      "${_tl_pdir:+$(dirname -- "$(dirname -- "$_tl_pdir")")/boot/lib-trust.sh}" \
      "${_tl_lib_pwd:+$_tl_lib_pwd/boot/lib-trust.sh}"
    do
      [ -n "$_tl_try" ] || continue
      if [ -e "$_tl_try" ] || [ -L "$_tl_try" ]; then
        _tl_cand="$_tl_try"
        break
      fi
    done
  fi

  if [ -z "$_tl_cand" ]; then
    TRUST_ERR="shared trust library lib-trust.sh not found"
    return 1
  fi
  case "$_tl_cand" in
    /*) ;;
    *)
      TRUST_ERR="trust library $_tl_cand is not an absolute path"
      return 1
      ;;
  esac
  _tl_dir=$(dirname -- "$_tl_cand")
  if [ -L "$_tl_dir" ] || [ ! -d "$_tl_dir" ]; then
    TRUST_ERR="trust library parent $_tl_dir is missing or a symlink"
    return 1
  fi
  if [ -L "$_tl_cand" ] || [ ! -f "$_tl_cand" ] || [ ! -r "$_tl_cand" ]; then
    TRUST_ERR="trust library $_tl_cand is missing, unreadable, or a symlink"
    return 1
  fi

  _tl_exp_uids=""
  if [ -n "${TRUST_LIB_EXPECTED_UID:-}" ]; then
    _tl_exp_uids="$TRUST_LIB_EXPECTED_UID"
  else
    _tl_cur_uid=$(id -u 2>/dev/null || printf '0')
    case "$_tl_cur_uid" in
      ''|*[!0-9]*|0) _tl_exp_uids="0" ;;
      *) _tl_exp_uids="0 $_tl_cur_uid" ;;
    esac
  fi

  for _tl_chk in "$_tl_dir" "$_tl_cand"; do
    _tl_u=$(stat -c '%u' "$_tl_chk" 2>/dev/null) || _tl_u=$(stat -f '%u' "$_tl_chk" 2>/dev/null) || {
      TRUST_ERR="failed to stat uid for trust library path $_tl_chk"
      return 1
    }
    _tl_uid_ok=0
    for _tl_au in $_tl_exp_uids; do
      if [ "$_tl_u" = "$_tl_au" ]; then
        _tl_uid_ok=1
        break
      fi
    done
    if [ "$_tl_uid_ok" -ne 1 ]; then
      TRUST_ERR="trust library path $_tl_chk owned by uid $_tl_u (expected $_tl_exp_uids)"
      return 1
    fi
    _tl_m=$(stat -c '%a' "$_tl_chk" 2>/dev/null) || _tl_m=$(stat -f '%Lp' "$_tl_chk" 2>/dev/null) || {
      TRUST_ERR="failed to stat mode for trust library path $_tl_chk"
      return 1
    }
    case "$_tl_m" in
      ''|*[!0-7]*)
        TRUST_ERR="trust library path $_tl_chk has invalid mode $_tl_m"
        return 1
        ;;
    esac
    case "00$_tl_m" in
      *[2367]?|*[2367])
        TRUST_ERR="trust library path $_tl_chk has unsafe mode $_tl_m (group/world-writable)"
        return 1
        ;;
    esac
  done

  # shellcheck source=../../boot/lib-trust.sh
  . "$_tl_cand"
}

if [ -n "${TRUST_LIB:-}" ] || ! command -v mode_has_group_or_world_write >/dev/null 2>&1 || ! command -v verify_trusted_dir >/dev/null 2>&1 || ! command -v verify_trusted_file >/dev/null 2>&1 || ! command -v get_uid >/dev/null 2>&1 || ! command -v get_mode >/dev/null 2>&1; then
  if ! _lab_load_trust_lib "${1:-}"; then
    printf '[LAB] REFUSED: %s\n' "${TRUST_ERR:-trust library unavailable}" >&2
    return 1 2>/dev/null || exit 1
  fi
fi

verify_trusted_script() {
  verify_trusted_file "$1" "${2:-0}" "script"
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
    "$_deck_dir/terminal_layout.py"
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
    set -- --transitions-only "$@"
  fi
  exec /usr/bin/python3 -I -B -u "$_lab_script" "$@"
}

if [ "${DECK_LAB_CTL_LIB_ONLY:-0}" != "1" ]; then
  launch_wifi_motion_lab 0 "$@"
fi
