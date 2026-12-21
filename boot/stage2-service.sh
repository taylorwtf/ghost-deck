#!/system/bin/sh
# Stage2 boot hook: wait for chroot deck, evict factory diag holder, start lte_watch

EDGE_CORE_DIR="${EDGE_CORE_DIR:-/data/adb/edge-core}"
STAGE2_LOG="${STAGE2_LOG:-$EDGE_CORE_DIR/stage2-boot.log}"
STAGE2_HEALTH_FILE="${STAGE2_HEALTH_FILE:-$EDGE_CORE_DIR/stage2-health.state}"
USB_PULL_AUTH_SRC="${USB_PULL_AUTH_SRC:-$EDGE_CORE_DIR/usb_pull_auth}"
USB_PULL_TOKEN_FILE="${USB_PULL_TOKEN_FILE:-$USB_PULL_AUTH_SRC/usb_pull_token}"
USB_PULL_LEGACY_TOKEN_FILE="${USB_PULL_LEGACY_TOKEN_FILE:-$EDGE_CORE_DIR/usb_pull_token}"
BOOT_HEALTH_EXPECTED_UID="${BOOT_HEALTH_EXPECTED_UID:-0}"
STAGE2_LOG_MAX_BYTES="${STAGE2_LOG_MAX_BYTES:-1048576}"
STAGE2_LOG_MAX_BACKUPS="${STAGE2_LOG_MAX_BACKUPS:-3}"
CH="${CH:-/data/local/linux}"
USB_PULL_AUTH_DST="${USB_PULL_AUTH_DST:-$CH/data/adb/edge-core/usb_pull_auth}"
DECK_LOG_DIR="${DECK_LOG_DIR:-$CH/root/deck/logs}"
HOST_DECK_LOG="${HOST_DECK_LOG:-$DECK_LOG_DIR/deck.log}"
STAGE2_DECK_LOG="${STAGE2_DECK_LOG:-$HOST_DECK_LOG}"
LOG_MAX_BYTES="${LOG_MAX_BYTES:-2097152}"
LOG_MAX_BACKUPS="${LOG_MAX_BACKUPS:-3}"
LOG_ROTATE_LOCK_STALE_SECS="${LOG_ROTATE_LOCK_STALE_SECS:-30}"
LOG_ROTATE_LOCK_WAIT_SECS="${LOG_ROTATE_LOCK_WAIT_SECS:-5}"
KMSG="${KMSG:-/dev/kmsg}"
PROC_MOUNTS="${PROC_MOUNTS:-/proc/mounts}"
PROC_NET_TCP="${PROC_NET_TCP:-/proc/net/tcp}"
PROC_NET_TCP6="${PROC_NET_TCP6:-/proc/net/tcp6}"
DECK_BOOT_LIB="${DECK_BOOT_LIB:-/data/adb/service.d/99-deck.sh}"
WIFI_SOCKETS_VENDOR_SRC="${WIFI_SOCKETS_VENDOR_SRC:-/data/vendor/wifi/wpa/sockets}"
WIFI_SOCKETS_LEGACY_SRC="${WIFI_SOCKETS_LEGACY_SRC:-/data/misc/wifi/sockets}"
if [ -z "${WIFI_SOCKETS_SRC:-}" ]; then
  if [ -d "$WIFI_SOCKETS_VENDOR_SRC" ] && [ ! -L "$WIFI_SOCKETS_VENDOR_SRC" ]; then
    WIFI_SOCKETS_SRC="$WIFI_SOCKETS_VENDOR_SRC"
  else
    WIFI_SOCKETS_SRC="$WIFI_SOCKETS_LEGACY_SRC"
  fi
fi
WIFI_SOCKETS_DST="${WIFI_SOCKETS_DST:-$CH/data/misc/wifi/sockets}"
WIFI_SOCKETS_VENDOR_DST="${WIFI_SOCKETS_VENDOR_DST:-$CH/data/vendor/wifi/wpa/sockets}"
STAGE2_WAIT_MAX_ATTEMPTS="${STAGE2_WAIT_MAX_ATTEMPTS:-90}"
case "$STAGE2_WAIT_MAX_ATTEMPTS" in
  ''|*[!0-9]*) STAGE2_WAIT_MAX_ATTEMPTS=90 ;;
esac
STAGE2_WAIT_INTERVAL="${STAGE2_WAIT_INTERVAL:-2}"
case "$STAGE2_WAIT_INTERVAL" in
  ''|*[!0-9]*) STAGE2_WAIT_INTERVAL=2 ;;
esac
STAGE2_WAIT_MAX_CYCLES="${STAGE2_WAIT_MAX_CYCLES:-3}"
case "$STAGE2_WAIT_MAX_CYCLES" in
  ''|*[!0-9]*|0) STAGE2_WAIT_MAX_CYCLES=3 ;;
esac
STAGE2_RETRY_BACKOFF_INITIAL="${STAGE2_RETRY_BACKOFF_INITIAL:-15}"
case "$STAGE2_RETRY_BACKOFF_INITIAL" in
  ''|*[!0-9]*|0) STAGE2_RETRY_BACKOFF_INITIAL=15 ;;
esac
STAGE2_RETRY_BACKOFF_MAX="${STAGE2_RETRY_BACKOFF_MAX:-60}"
case "$STAGE2_RETRY_BACKOFF_MAX" in
  ''|*[!0-9]*|0) STAGE2_RETRY_BACKOFF_MAX=60 ;;
esac

stage2_kmsg_log() {
  _msg="$1"
  if [ -n "$KMSG" ] && [ -w "$KMSG" ]; then
    printf '[ghost-deck] %s\n' "$_msg" >> "$KMSG" 2>/dev/null || true
  fi
  return 0
}

kmsg_log() {
  stage2_kmsg_log "$1"
}

get_size() {
  _path="$1"
  if [ ! -f "$_path" ] || [ -L "$_path" ]; then
    return 1
  fi
  _out=$(stat -c '%s' "$_path" 2>/dev/null) || _out=$(stat -f '%z' "$_path" 2>/dev/null) || _out=$(wc -c < "$_path" 2>/dev/null | tr -d '[:space:]') || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

get_mtime() {
  _path="$1"
  _out=$(stat -c '%Y' "$_path" 2>/dev/null) || _out=$(stat -f '%m' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

_rotate_now_epoch() {
  _rne_out=$(date +%s 2>/dev/null) || _rne_out=""
  case "$_rne_out" in
    ''|*[!0-9]*|0?*) printf '0\n' ;;
    *) printf '%s\n' "$_rne_out" ;;
  esac
}

_rotate_lock_is_stale() {
  _rl_dir="$1"
  _rl_stale_secs="$2"
  _rl_now="$3"

  case "$_rl_now" in
    ''|*[!0-9]*|0|0?*) return 1 ;;
  esac

  _rl_ts=""
  if [ -f "$_rl_dir/owner" ] && [ ! -L "$_rl_dir/owner" ]; then
    if read -r _rl_pid _rl_owner_ts < "$_rl_dir/owner" 2>/dev/null; then
      case "$_rl_owner_ts" in
        ''|*[!0-9]*) ;;
        *) _rl_ts="$_rl_owner_ts" ;;
      esac
    fi
  fi

  _rl_mtime=$(get_mtime "$_rl_dir") || _rl_mtime=""

  if [ -n "$_rl_ts" ] && [ $((_rl_now - _rl_ts)) -ge "$_rl_stale_secs" ]; then
    return 0
  fi
  if [ -n "$_rl_mtime" ] && [ $((_rl_now - _rl_mtime)) -ge "$_rl_stale_secs" ]; then
    return 0
  fi
  return 1
}

rotate_log() {
  _log="$1"
  _max_bytes="${2:-$LOG_MAX_BYTES}"
  _max_backups="${3:-$LOG_MAX_BACKUPS}"
  _stale_secs="${4:-${LOG_ROTATE_LOCK_STALE_SECS:-30}}"
  _wait_secs="${5:-${LOG_ROTATE_LOCK_WAIT_SECS:-5}}"

  [ -n "$_log" ] || return 0
  [ ! -L "$_log" ] && [ -f "$_log" ] || return 0
  case "$_max_bytes" in
    ''|*[!0-9]*) return 0 ;;
  esac
  [ "$_max_bytes" -gt 0 ] || return 0
  case "$_max_backups" in
    ''|*[!0-9]*) _max_backups=3 ;;
  esac
  case "$_stale_secs" in
    ''|*[!0-9]*|0) _stale_secs=30 ;;
  esac
  case "$_wait_secs" in
    ''|*[!0-9]*) _wait_secs=5 ;;
  esac

  _size=$(get_size "$_log") || return 0
  if [ "$_size" -lt "$_max_bytes" ]; then
    return 0
  fi

  _lock_dir="${_log}.rotate.lock"
  if [ -L "$_lock_dir" ]; then
    return 0
  fi

  _acquired=0
  _start_ts=$(_rotate_now_epoch)
  _deadline=$((_start_ts + _wait_secs))
  _max_steps=$((_wait_secs * 20))
  _wait_steps=0
  _attempt=0
  while true; do
    if [ -L "$_lock_dir" ]; then
      return 0
    fi
    if mkdir "$_lock_dir" 2>/dev/null; then
      chmod 700 "$_lock_dir" 2>/dev/null || true
      _now_ts=$(_rotate_now_epoch)
      ( umask 077 && [ ! -L "$_lock_dir/owner" ] && printf '%s %s\n' "$$" "$_now_ts" > "$_lock_dir/owner" ) 2>/dev/null || true
      _acquired=1
      break
    fi

    if [ -L "$_lock_dir" ] || [ ! -d "$_lock_dir" ]; then
      return 0
    fi

    _now_ts=$(_rotate_now_epoch)
    if [ "$_now_ts" -gt 0 ] && _rotate_lock_is_stale "$_lock_dir" "$_stale_secs" "$_now_ts"; then
      _attempt=$((_attempt + 1))
      _reclaim="${_lock_dir}.reclaim.$$.${_attempt}"
      if mv "$_lock_dir" "$_reclaim" 2>/dev/null; then
        rm -rf "$_reclaim" 2>/dev/null || true
        continue
      fi
    fi

    if [ "$_wait_secs" -eq 0 ] || [ "$_wait_steps" -ge "$_max_steps" ]; then
      return 0
    fi
    if [ "$_start_ts" -gt 0 ] && [ "$_now_ts" -gt "$_deadline" ]; then
      return 0
    fi
    if sleep 0.05 2>/dev/null; then
      _wait_steps=$((_wait_steps + 1))
    else
      sleep 1 2>/dev/null || true
      _wait_steps=$((_wait_steps + 20))
    fi
  done

  if [ "$_acquired" -ne 1 ]; then
    return 0
  fi

  _rot_rc=0
  if [ ! -L "$_log" ] && [ -f "$_log" ]; then
    _size=$(get_size "$_log") || _size=0
    if [ "$_size" -ge "$_max_bytes" ]; then
      _rot_ok=1
      if [ "$_max_backups" -gt 0 ]; then
        if [ -L "${_log}.1" ]; then
          _rot_ok=0
        else
          _tmp="${_log}.1.tmp.$$"
          if [ -L "$_tmp" ]; then
            _rot_ok=0
          else
            rm -f "$_tmp" 2>/dev/null || true
            if ( umask 077 && cp "$_log" "$_tmp" ) 2>/dev/null && [ ! -L "$_tmp" ] && chmod 600 "$_tmp" 2>/dev/null; then
              rm -f "${_log}.${_max_backups}" 2>/dev/null || true
              _i=$((_max_backups - 1))
              while [ "$_i" -ge 1 ]; do
                _next=$((_i + 1))
                if [ -f "${_log}.${_i}" ] && [ ! -L "${_log}.${_i}" ]; then
                  mv -f "${_log}.${_i}" "${_log}.${_next}" 2>/dev/null || true
                fi
                _i=$((_i - 1))
              done
              if [ -L "${_log}.1" ] || ! mv -f "$_tmp" "${_log}.1" 2>/dev/null; then
                rm -f "$_tmp" 2>/dev/null || true
                _rot_ok=0
              fi
            else
              rm -f "$_tmp" 2>/dev/null || true
              _rot_ok=0
            fi
          fi
        fi
      fi
      if [ "$_rot_ok" -eq 1 ]; then
        : > "${_log}" 2>/dev/null || true
      else
        _rot_rc=1
      fi
    fi
  fi

  rm -f "$_lock_dir/owner" 2>/dev/null || true
  rmdir "$_lock_dir" 2>/dev/null || rm -rf "$_lock_dir" 2>/dev/null || true
  return "$_rot_rc"
}

stage2_log() {
  _msg="$1"
  stage2_kmsg_log "[STAGE2] $_msg"
  printf '%s\n' "$_msg"
}

_s2_log() {
  stage2_log "$1"
  if [ "${_s2_lib_loaded:-0}" -eq 1 ] && prepare_host_log; then
    printf '%s\n' "$1" >> "$HOST_LOG"
  fi
}

TRUST_ERR="${TRUST_ERR:-}"

_s2_get_uid() {
  _path="$1"
  _out=$(stat -c '%u' "$_path" 2>/dev/null) || _out=$(stat -f '%u' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

_s2_get_mode() {
  _path="$1"
  _out=$(stat -c '%a' "$_path" 2>/dev/null) || _out=$(stat -f '%Lp' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

_s2_verify_trusted_dir() {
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

  _uid=$(_s2_get_uid "$_dir") || {
    TRUST_ERR="failed to stat uid for directory $_dir"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    TRUST_ERR="directory $_dir owned by uid $_uid (expected $_expected_uid)"
    return 1
  fi

  _mode=$(_s2_get_mode "$_dir") || {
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

_s2_verify_trusted_file() {
  _file="$1"
  _expected_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_file" ]; then
    TRUST_ERR="empty file path"
    return 1
  fi

  _parent=$(dirname "$_file")
  if ! _s2_verify_trusted_dir "$_parent" "$_expected_uid"; then
    TRUST_ERR="parent $TRUST_ERR"
    return 1
  fi

  if [ -L "$_file" ]; then
    TRUST_ERR="file $_file is a symlink"
    return 1
  fi
  if [ ! -f "$_file" ]; then
    TRUST_ERR="file $_file is not a regular file"
    return 1
  fi

  _uid=$(_s2_get_uid "$_file") || {
    TRUST_ERR="failed to stat uid for file $_file"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    TRUST_ERR="file $_file owned by uid $_uid (expected $_expected_uid)"
    return 1
  fi

  _mode=$(_s2_get_mode "$_file") || {
    TRUST_ERR="failed to stat mode for file $_file"
    return 1
  }
  case "$_mode" in
    *[2367]?|*[2367])
      TRUST_ERR="file $_file has unsafe mode $_mode (group/world-writable)"
      return 1
      ;;
  esac

  return 0
}

_s2_prepare_stage2_log() {
  TRUST_ERR=""
  if [ -z "$STAGE2_LOG" ]; then
    TRUST_ERR="empty stage2 log path"
    return 1
  fi
  _s2_log_dir=$(dirname "$STAGE2_LOG")
  if [ ! -e "$_s2_log_dir" ] && [ ! -L "$_s2_log_dir" ]; then
    _s2_log_parent=$(dirname "$_s2_log_dir")
    if ! _s2_verify_trusted_dir "$_s2_log_parent" 0; then
      TRUST_ERR="stage2 log dir parent $TRUST_ERR"
      return 1
    fi
    mkdir -p "$_s2_log_dir" 2>/dev/null && chmod 700 "$_s2_log_dir" 2>/dev/null || true
  fi
  _s2_verify_trusted_dir "$_s2_log_dir" 0 || return 1
  if [ -L "$STAGE2_LOG" ]; then
    TRUST_ERR="file $STAGE2_LOG is a symlink"
    return 1
  fi
  if [ -e "$STAGE2_LOG" ]; then
    _s2_verify_trusted_file "$STAGE2_LOG" 0 || return 1
  fi
  return 0
}

_s2_prepare_deck_log() {
  TRUST_ERR=""
  if [ -z "$DECK_LOG_DIR" ]; then
    TRUST_ERR="empty log directory path"
    return 1
  fi
  if [ ! -e "$DECK_LOG_DIR" ] && [ ! -L "$DECK_LOG_DIR" ]; then
    _s2_log_parent=$(dirname "$DECK_LOG_DIR")
    if ! verify_trusted_dir "$_s2_log_parent" 0; then
      TRUST_ERR="log dir parent $TRUST_ERR"
      return 1
    fi
    mkdir -p "$DECK_LOG_DIR" 2>/dev/null && chmod 700 "$DECK_LOG_DIR" 2>/dev/null || true
  fi
  verify_trusted_dir "$DECK_LOG_DIR" 0 || return 1
  verify_trusted_log "$STAGE2_DECK_LOG" 0 || return 1
  return 0
}

_s2_write_health() {
  _s2h_phase="${1:-unknown}"
  _s2h_status="${2:-UNKNOWN}"
  _s2h_failures="${3:-0}"
  _s2h_reason="${4:-none}"
  _s2h_uid="${5:-${BOOT_HEALTH_EXPECTED_UID:-0}}"
  _s2h_file="${STAGE2_HEALTH_FILE:-}"

  if [ "${_s2_lib_loaded:-0}" -eq 1 ]; then
    write_boot_health "$_s2h_phase" "$_s2h_status" "$_s2h_failures" "$_s2h_reason" "$_s2h_uid" "$_s2h_file"
    return $?
  fi

  case "$_s2h_failures" in
    ''|*[!0-9]*) _s2h_failures=0 ;;
  esac

  if [ -z "$_s2h_file" ]; then
    stage2_kmsg_log "[STAGE2] REFUSED stage2_health: empty stage2 health path"
    return 1
  fi

  _s2h_dir=$(dirname "$_s2h_file")
  if [ ! -e "$_s2h_dir" ] && [ ! -L "$_s2h_dir" ]; then
    mkdir -p "$_s2h_dir" 2>/dev/null && chmod 700 "$_s2h_dir" 2>/dev/null || true
  fi

  if [ -L "$_s2h_dir" ] || [ ! -d "$_s2h_dir" ]; then
    stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_file): untrusted parent directory $_s2h_dir"
    return 1
  fi

  _s2h_duid=$(stat -c '%u' "$_s2h_dir" 2>/dev/null) || _s2h_duid=$(stat -f '%u' "$_s2h_dir" 2>/dev/null) || {
    stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_file): failed to stat parent uid"
    return 1
  }
  case "$_s2h_duid" in
    ''|*[!0-9]*) stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_file): invalid parent uid"; return 1 ;;
  esac
  if [ "$_s2h_duid" != "$_s2h_uid" ]; then
    stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_file): parent uid $_s2h_duid != $_s2h_uid"
    return 1
  fi

  _s2h_dmode=$(stat -c '%a' "$_s2h_dir" 2>/dev/null) || _s2h_dmode=$(stat -f '%Lp' "$_s2h_dir" 2>/dev/null) || {
    stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_file): failed to stat parent mode"
    return 1
  }
  case "$_s2h_dmode" in
    ''|*[!0-7]*) stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_file): invalid parent mode"; return 1 ;;
  esac
  case "$_s2h_dmode" in
    *[2367]?|*[2367])
      stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_file): unsafe parent mode $_s2h_dmode"
      return 1
      ;;
  esac

  _s2h_tmp="${_s2h_file}.tmp.$$"
  for _s2h_f in "$_s2h_file" "$_s2h_tmp"; do
    if [ -L "$_s2h_f" ]; then
      stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): symlink"
      return 1
    fi
    if [ -e "$_s2h_f" ]; then
      if [ ! -f "$_s2h_f" ]; then
        stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): not a regular file"
        return 1
      fi
      _s2h_fuid=$(stat -c '%u' "$_s2h_f" 2>/dev/null) || _s2h_fuid=$(stat -f '%u' "$_s2h_f" 2>/dev/null) || {
        stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): failed to stat uid"
        return 1
      }
      case "$_s2h_fuid" in
        ''|*[!0-9]*) stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): invalid uid"; return 1 ;;
      esac
      if [ "$_s2h_fuid" != "$_s2h_uid" ]; then
        stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): uid $_s2h_fuid != $_s2h_uid"
        return 1
      fi
      _s2h_fmode=$(stat -c '%a' "$_s2h_f" 2>/dev/null) || _s2h_fmode=$(stat -f '%Lp' "$_s2h_f" 2>/dev/null) || {
        stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): failed to stat mode"
        return 1
      }
      case "$_s2h_fmode" in
        ''|*[!0-7]*) stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): invalid mode"; return 1 ;;
      esac
      case "$_s2h_fmode" in
        *[2367]?|*[2367])
          stage2_kmsg_log "[STAGE2] REFUSED stage2_health ($_s2h_f): unsafe mode $_s2h_fmode"
          return 1
          ;;
      esac
    fi
  done

  _s2h_reason=$(printf '%s' "$_s2h_reason" | tr '\r\n' '  ')
  [ -n "$_s2h_reason" ] || _s2h_reason="none"
  _s2h_ts=$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "1970-01-01T00:00:00Z")

  if ! (
    umask 077
    printf 'phase=%s\nstatus=%s\nconsecutive_failures=%s\nlast_error=%s\nupdated_utc=%s\n' \
      "$_s2h_phase" "$_s2h_status" "$_s2h_failures" "$_s2h_reason" "$_s2h_ts" > "$_s2h_tmp"
  ) 2>/dev/null; then
    rm -f "$_s2h_tmp" 2>/dev/null || true
    stage2_kmsg_log "[STAGE2] ERROR failed to write stage2_health temp $_s2h_tmp"
    return 1
  fi

  chmod 600 "$_s2h_tmp" 2>/dev/null || true
  if ! mv -f "$_s2h_tmp" "$_s2h_file" 2>/dev/null; then
    rm -f "$_s2h_tmp" 2>/dev/null || true
    stage2_kmsg_log "[STAGE2] ERROR failed to rename stage2_health temp $_s2h_tmp -> $_s2h_file"
    return 1
  fi

  sync 2>/dev/null || true
  return 0
}

_s2_port_8400_listening() {
  S2_PORT_PROBE_BACKEND_RAN=0
  for _p8400_file in "${PROC_NET_TCP:-/proc/net/tcp}" "${PROC_NET_TCP6:-/proc/net/tcp6}"; do
    if [ -n "$_p8400_file" ] && [ -r "$_p8400_file" ] && [ ! -d "$_p8400_file" ]; then
      S2_PORT_PROBE_BACKEND_RAN=1
      _p8400_local=""
      _p8400_st=""
      while IFS=' 	' read -r _p8400_sl _p8400_local _p8400_rem _p8400_st _p8400_rest || [ -n "${_p8400_local:-}" ]; do
        case "${_p8400_local:-}" in
          *:20[Dd]0)
            case "${_p8400_st:-}" in
              0[Aa]) return 0 ;;
            esac
            ;;
        esac
        _p8400_local=""
        _p8400_st=""
      done < "$_p8400_file"
    fi
  done

  if command -v ss >/dev/null 2>&1; then
    if _p8400_out=$(ss -tln 2>/dev/null); then
      S2_PORT_PROBE_BACKEND_RAN=1
      if printf '%s\n' "$_p8400_out" | grep -Eq ':8400([[:space:]]|$)'; then
        return 0
      fi
    fi
  fi

  if command -v netstat >/dev/null 2>&1; then
    if _p8400_out=$(netstat -tln 2>/dev/null); then
      S2_PORT_PROBE_BACKEND_RAN=1
      if printf '%s\n' "$_p8400_out" | grep -Eq ':8400([[:space:]]|$)'; then
        return 0
      fi
    fi
  fi

  return 1
}

_s2_generate_hex_secret_32() {
  _ghs_val=""
  if [ -r /dev/urandom ] && command -v od >/dev/null 2>&1; then
    _ghs_val=$(od -An -tx1 -N32 /dev/urandom 2>/dev/null | tr -d ' \t\r\n')
  fi
  if [ "${#_ghs_val}" -ne 64 ] && [ -r /dev/urandom ] && command -v hexdump >/dev/null 2>&1; then
    _ghs_val=$(hexdump -vn32 -e '1/1 "%02x"' /dev/urandom 2>/dev/null | tr -d ' \t\r\n')
  fi
  if [ "${#_ghs_val}" -ne 64 ] && command -v openssl >/dev/null 2>&1; then
    _ghs_val=$(openssl rand -hex 32 2>/dev/null | tr -d ' \t\r\n')
  fi
  if [ "${#_ghs_val}" -ne 64 ] && command -v python3 >/dev/null 2>&1; then
    _ghs_val=$(python3 -c 'import secrets; print(secrets.token_hex(32))' 2>/dev/null | tr -d ' \t\r\n')
  fi
  case "$_ghs_val" in
    ''|*[!0-9a-fA-F]*) return 1 ;;
  esac
  if [ "${#_ghs_val}" -ne 64 ]; then
    return 1
  fi
  printf '%s\n' "$_ghs_val"
  return 0
}

_s2_ensure_usb_pull_auth_mount() {
  _ua_src="${1:-${USB_PULL_AUTH_SRC:-$EDGE_CORE_DIR/usb_pull_auth}}"
  _ua_dst="${2:-${USB_PULL_AUTH_DST:-$CH/data/adb/edge-core/usb_pull_auth}}"
  _ua_uid="${3:-${BOOT_HEALTH_EXPECTED_UID:-0}}"

  if [ -z "$_ua_src" ] || [ -z "$_ua_dst" ]; then
    _s2_log "[STAGE2] WARN: REFUSED usb_pull_auth mount: empty source or target path"
    return 1
  fi

  _ua_src_parent=$(dirname "$_ua_src")
  if [ -L "$_ua_src" ] || [ -L "$_ua_src_parent" ]; then
    _s2_log "[STAGE2] WARN: REFUSED usb_pull_auth mount: source $_ua_src or parent is a symlink"
    return 1
  fi

  if [ -e "$_ua_src_parent" ]; then
    if command -v verify_trusted_dir >/dev/null 2>&1; then
      verify_trusted_dir "$_ua_src_parent" "$_ua_uid"
    else
      _s2_verify_trusted_dir "$_ua_src_parent" "$_ua_uid"
    fi
    if [ $? -ne 0 ]; then
      _s2_log "[STAGE2] WARN: REFUSED usb_pull_auth mount: source parent $_ua_src_parent (TRUST_ERR=${TRUST_ERR:-untrusted parent dir})"
      return 1
    fi
  fi

  if [ ! -e "$_ua_src" ]; then
    if ! ( umask 077 && mkdir -p "$_ua_src" ) 2>/dev/null; then
      _s2_log "[STAGE2] WARN: failed to create usb_pull_auth source dir $_ua_src"
      return 1
    fi
    chmod 700 "$_ua_src" 2>/dev/null || {
      _s2_log "[STAGE2] WARN: failed to chmod 0700 on $_ua_src"
      return 1
    }
    if [ "$(id -u 2>/dev/null || echo 1)" = "0" ]; then
      chown 0:0 "$_ua_src" 2>/dev/null || true
    fi
  fi

  if command -v verify_trusted_dir >/dev/null 2>&1; then
    verify_trusted_dir "$_ua_src" "$_ua_uid"
  else
    _s2_verify_trusted_dir "$_ua_src" "$_ua_uid"
  fi
  if [ $? -ne 0 ]; then
    _s2_log "[STAGE2] WARN: REFUSED usb_pull_auth mount: source $_ua_src (TRUST_ERR=${TRUST_ERR:-untrusted dir})"
    return 1
  fi

  _ua_src_mode=$(_s2_get_mode "$_ua_src") || {
    _s2_log "[STAGE2] WARN: REFUSED usb_pull_auth mount: failed to stat mode for $_ua_src"
    return 1
  }
  case "$_ua_src_mode" in
    *00) ;;
    *)
      _s2_log "[STAGE2] WARN: REFUSED usb_pull_auth mount: source $_ua_src has unsafe mode $_ua_src_mode (must be root-only 0700)"
      return 1
      ;;
  esac

  if command -v _check_mount_target_not_symlink >/dev/null 2>&1; then
    if ! _check_mount_target_not_symlink "$CH" "$_ua_dst"; then
      _s2_log "[STAGE2] WARN: REFUSED usb_pull_auth mount: target $_ua_dst (TRUST_ERR=${TRUST_ERR:-symlink target})"
      return 1
    fi
  else
    if [ -L "$_ua_dst" ]; then
      _s2_log "[STAGE2] WARN: REFUSED usb_pull_auth mount: target $_ua_dst is a symlink"
      return 1
    fi
    case "$_ua_dst" in
      "$CH"/*)
        _ua_cur=$(dirname "$_ua_dst")
        while [ "$_ua_cur" != "$CH" ] && [ "$_ua_cur" != "/" ] && [ "$_ua_cur" != "." ]; do
          if [ -L "$_ua_cur" ]; then
            _s2_log "[STAGE2] WARN: REFUSED usb_pull_auth mount: target parent $_ua_cur is a symlink"
            return 1
          fi
          _ua_next=$(dirname "$_ua_cur")
          [ "$_ua_next" != "$_ua_cur" ] || break
          _ua_cur="$_ua_next"
        done
        ;;
    esac
  fi

  if is_mounted "$_ua_dst"; then
    return 0
  fi

  if [ -e "$_ua_dst" ] && [ ! -d "$_ua_dst" ]; then
    _s2_log "[STAGE2] WARN: REFUSED usb_pull_auth mount: target $_ua_dst is not a directory"
    return 1
  fi

  if [ ! -e "$_ua_dst" ]; then
    _ua_mkdir_err=$(mkdir -p "$_ua_dst" 2>&1)
    _ua_mkdir_rc=$?
    if [ "$_ua_mkdir_rc" -ne 0 ]; then
      _ua_mkdir_err=$(printf '%s' "$_ua_mkdir_err" | tr '\r\n' '  ')
      _s2_log "[STAGE2] WARN: failed to create $_ua_dst (rc=$_ua_mkdir_rc: ${_ua_mkdir_err:-no stderr})"
      return 1
    fi
    chmod 700 "$_ua_dst" 2>/dev/null || true
    if [ "$(id -u 2>/dev/null || echo 1)" = "0" ]; then
      chown 0:0 "$_ua_dst" 2>/dev/null || true
    fi
  fi

  if command -v verify_trusted_dir >/dev/null 2>&1; then
    verify_trusted_dir "$_ua_dst" "$_ua_uid"
  else
    _s2_verify_trusted_dir "$_ua_dst" "$_ua_uid"
  fi
  if [ $? -ne 0 ]; then
    _s2_log "[STAGE2] WARN: REFUSED usb_pull_auth mount: target $_ua_dst (TRUST_ERR=${TRUST_ERR:-untrusted target})"
    return 1
  fi

  if ! mount_with_retry "$_ua_dst" optional -o bind "$_ua_src" "$_ua_dst"; then
    _s2_log "[STAGE2] WARN: usb_pull_auth bind mount failed: ${MOUNT_ERR:-unknown error}"
    return 1
  fi

  return 0
}

_s2_provision_usb_pull_token() {
  _tok_file="${1:-${USB_PULL_TOKEN_FILE:-}}"
  _tok_uid="${2:-${BOOT_HEALTH_EXPECTED_UID:-0}}"
  if [ $# -ge 3 ]; then
    _legacy_tok="$3"
  elif [ -z "${1:-}" ]; then
    _legacy_tok="${USB_PULL_LEGACY_TOKEN_FILE:-}"
  else
    _legacy_tok=""
  fi

  if [ -z "$_tok_file" ]; then
    _s2_log "[STAGE2] WARN: REFUSED usb_pull_token provisioning: empty token path"
    return 1
  fi

  if [ -L "$_tok_file" ]; then
    _s2_log "[STAGE2] WARN: REFUSED usb_pull_token provisioning ($_tok_file): symlink"
    return 1
  fi

  _tok_dir=$(dirname "$_tok_file")
  if [ -L "$_tok_dir" ]; then
    _s2_log "[STAGE2] WARN: REFUSED usb_pull_token provisioning ($_tok_file): parent dir $_tok_dir is a symlink"
    return 1
  fi

  if [ -e "$_tok_file" ]; then
    if [ ! -f "$_tok_file" ]; then
      _s2_log "[STAGE2] WARN: REFUSED usb_pull_token provisioning ($_tok_file): not a regular file"
      return 1
    fi
    if ! _s2_verify_trusted_dir "$_tok_dir" "$_tok_uid"; then
      _s2_log "[STAGE2] WARN: REFUSED usb_pull_token provisioning ($_tok_file): TRUST_ERR=${TRUST_ERR:-untrusted parent dir}"
      return 1
    fi
    return 0
  fi

  if [ ! -e "$_tok_dir" ]; then
    ( umask 077 && mkdir -p "$_tok_dir" ) 2>/dev/null && chmod 700 "$_tok_dir" 2>/dev/null || true
    if [ "$(id -u 2>/dev/null || echo 1)" = "0" ]; then
      chown 0:0 "$_tok_dir" 2>/dev/null || true
    fi
  fi

  if ! _s2_verify_trusted_dir "$_tok_dir" "$_tok_uid"; then
    _s2_log "[STAGE2] WARN: REFUSED usb_pull_token provisioning ($_tok_file): TRUST_ERR=${TRUST_ERR:-untrusted parent dir}"
    return 1
  fi

  _tok_dir_mode=$(_s2_get_mode "$_tok_dir") || {
    _s2_log "[STAGE2] WARN: REFUSED usb_pull_token provisioning ($_tok_file): failed to stat parent mode"
    return 1
  }
  case "$_tok_dir_mode" in
    *00) ;;
    *)
      _s2_log "[STAGE2] WARN: REFUSED usb_pull_token provisioning ($_tok_file): parent dir $_tok_dir has unsafe mode $_tok_dir_mode (must be root-only 0700)"
      return 1
      ;;
  esac

  _tok_val=""
  _tok_migrated=0
  if [ -n "$_legacy_tok" ] && [ "$_legacy_tok" != "$_tok_file" ] && [ -f "$_legacy_tok" ] && [ ! -L "$_legacy_tok" ]; then
    if _s2_verify_trusted_file "$_legacy_tok" "$_tok_uid"; then
      _legacy_mode=$(_s2_get_mode "$_legacy_tok") || _legacy_mode=""
      case "$_legacy_mode" in
        *00)
          _legacy_val=$(tr -d '\r\n' < "$_legacy_tok" 2>/dev/null)
          if [ -n "$_legacy_val" ] && [ "${#_legacy_val}" -le 4096 ]; then
            _tok_val="$_legacy_val"
            _tok_migrated=1
          fi
          ;;
        *)
          _s2_log "[STAGE2] WARN: ignoring legacy usb_pull_token ($_legacy_tok): unsafe mode ${_legacy_mode:-unknown}"
          ;;
      esac
    else
      _s2_log "[STAGE2] WARN: ignoring legacy usb_pull_token ($_legacy_tok): TRUST_ERR=${TRUST_ERR:-untrusted file}"
    fi
  fi

  if [ -z "$_tok_val" ]; then
    _tok_val=$(_s2_generate_hex_secret_32) || {
      _s2_log "[STAGE2] WARN: failed to generate random 32-byte hex secret for usb_pull_token"
      return 1
    }
  fi

  _tok_tmp="${_tok_file}.tmp.$$"
  if [ -L "$_tok_tmp" ] || [ -e "$_tok_tmp" ]; then
    _s2_log "[STAGE2] WARN: REFUSED usb_pull_token provisioning: temp path $_tok_tmp already exists"
    return 1
  fi

  if ! (
    umask 077
    printf '%s\n' "$_tok_val" > "$_tok_tmp"
  ) 2>/dev/null; then
    rm -f "$_tok_tmp" 2>/dev/null || true
    _s2_log "[STAGE2] WARN: failed to write temp usb_pull_token $_tok_tmp"
    return 1
  fi

  chmod 600 "$_tok_tmp" 2>/dev/null || {
    rm -f "$_tok_tmp" 2>/dev/null || true
    _s2_log "[STAGE2] WARN: failed to chmod 0600 on $_tok_tmp"
    return 1
  }

  if [ "$(id -u 2>/dev/null || echo 1)" = "0" ]; then
    chown 0:0 "$_tok_tmp" 2>/dev/null || true
  fi

  if [ -e "$_tok_file" ] || [ -L "$_tok_file" ]; then
    rm -f "$_tok_tmp" 2>/dev/null || true
    return 0
  fi

  if ! mv -f "$_tok_tmp" "$_tok_file" 2>/dev/null; then
    rm -f "$_tok_tmp" 2>/dev/null || true
    _s2_log "[STAGE2] WARN: failed to install usb_pull_token $_tok_file"
    return 1
  fi

  sync 2>/dev/null || true
  if [ "$_tok_migrated" -eq 1 ]; then
    stage2_log "migrated legacy usb_pull_token to $_tok_file (0600)"
  else
    stage2_log "provisioned usb_pull_token (0600)"
  fi
  return 0
}

_s2_launch_py() {
  _lp_name="$1"
  _lp_rel="$2"
  _lp_echo_pid="${3:-1}"
  if ! verify_trusted_script "$CH$_lp_rel" 0; then
    _s2_log "[STAGE2] REFUSED $_lp_name: TRUST_ERR=${TRUST_ERR:-untrusted script}"
    return 1
  fi
  if _s2_prepare_deck_log; then
    _lp_log="$STAGE2_DECK_LOG"
  else
    _s2_log "[STAGE2] WARNING: deck log untrusted (${TRUST_ERR:-untrusted log}); launching $_lp_name without log file"
    _lp_log="/dev/null"
  fi
  setsid sh -c 'chroot "$1" /bin/sh -c "export PATH=/usr/bin:/bin:/usr/sbin:/sbin; exec /usr/bin/python3 -u $2" >> "$3" 2>&1' _ "$CH" "$_lp_rel" "$_lp_log" </dev/null >/dev/null 2>&1 &
  if [ "$_lp_echo_pid" = "1" ]; then
    stage2_log "$_lp_name launched pid=$!"
  fi
  return 0
}

stage2_main() {
  if [ "${STAGE2_NO_EXEC_LOG:-0}" != "1" ]; then
    if _s2_prepare_stage2_log; then
      _s2_old_umask=$(umask)
      umask 077
      rotate_log "$STAGE2_LOG" "$STAGE2_LOG_MAX_BYTES" "$STAGE2_LOG_MAX_BACKUPS"
      exec >>"$STAGE2_LOG" 2>&1
      umask "$_s2_old_umask"
    else
      stage2_kmsg_log "[STAGE2] WARNING: unable to prepare $STAGE2_LOG (TRUST_ERR=${TRUST_ERR:-untrusted log}); logging to kmsg/stderr only"
    fi
  fi

  stage2_log "==== stage2 service $(date -u '+%F %T') ===="
  sync 2>/dev/null || true

  _s2_lib_loaded=0
  if [ -e "$DECK_BOOT_LIB" ] || [ -L "$DECK_BOOT_LIB" ]; then
    if _s2_verify_trusted_file "$DECK_BOOT_LIB" 0 && [ -r "$DECK_BOOT_LIB" ]; then
      DECK_BOOT_LIB_ONLY=1
      # shellcheck source=./99-deck.sh
      . "$DECK_BOOT_LIB"
      _s2_lib_loaded=1
    else
      if [ -z "$TRUST_ERR" ]; then
        TRUST_ERR="file $DECK_BOOT_LIB is not readable"
      fi
      stage2_log "[STAGE2] ERROR: REFUSED boot library ($DECK_BOOT_LIB): TRUST_ERR=${TRUST_ERR}"
    fi
  fi

  _s2_ch_trusted=0
  if [ "$_s2_lib_loaded" -eq 1 ]; then
    if verify_chroot_paths "$CH" 0; then
      _s2_ch_trusted=1
    fi
  else
    if _s2_verify_trusted_dir "$CH" 0; then
      _s2_ch_trusted=1
    fi
  fi

  if [ "$_s2_ch_trusted" -eq 1 ] && [ -L "$WIFI_SOCKETS_SRC" ]; then
    _s2_ch_trusted=0
    TRUST_ERR="wifi sockets source $WIFI_SOCKETS_SRC is a symlink"
  fi

  if [ "$_s2_ch_trusted" -eq 1 ]; then
    if [ -L "$WIFI_SOCKETS_DST" ]; then
      _s2_ch_trusted=0
      TRUST_ERR="wifi sockets target $WIFI_SOCKETS_DST is a symlink"
    else
      case "$WIFI_SOCKETS_DST" in
        "$CH"/*)
          _s2_cur=$(dirname "$WIFI_SOCKETS_DST")
          while [ "$_s2_cur" != "$CH" ] && [ "$_s2_cur" != "/" ] && [ "$_s2_cur" != "." ]; do
            if [ -L "$_s2_cur" ]; then
              _s2_ch_trusted=0
              TRUST_ERR="wifi sockets target parent $_s2_cur is a symlink"
              break
            fi
            _s2_next=$(dirname "$_s2_cur")
            [ "$_s2_next" != "$_s2_cur" ] || break
            _s2_cur="$_s2_next"
          done
          ;;
      esac
    fi
  fi

  if [ "$_s2_ch_trusted" -ne 1 ]; then
    stage2_log "[STAGE2] ERROR: REFUSED wifi sockets mount: TRUST_ERR=${TRUST_ERR:-untrusted chroot}"
  else
    _s2_mkdir_err=$(mkdir -p "$WIFI_SOCKETS_DST" 2>&1)
    _s2_mkdir_rc=$?
    if [ "$_s2_mkdir_rc" -ne 0 ]; then
      _s2_mkdir_err=$(printf '%s' "$_s2_mkdir_err" | tr '\r\n' '  ')
      stage2_log "[STAGE2] WARN: failed to create $WIFI_SOCKETS_DST (rc=$_s2_mkdir_rc: ${_s2_mkdir_err:-no stderr})"
    elif [ "$_s2_lib_loaded" -eq 1 ]; then
      if ! mount_with_retry "$WIFI_SOCKETS_DST" optional -o bind "$WIFI_SOCKETS_SRC" "$WIFI_SOCKETS_DST"; then
        stage2_log "[STAGE2] WARN: wifi sockets bind mount degraded: ${MOUNT_ERR:-unknown error}"
      fi
    else
      _s2_mounts="${PROC_MOUNTS:-/proc/mounts}"
      _s2_mounted=0
      if [ -r "$_s2_mounts" ]; then
        _s2_mnt=""
        while IFS=' 	' read -r _s2_src _s2_mnt _s2_rest || [ -n "${_s2_mnt:-}" ]; do
          if [ "${_s2_mnt:-}" = "$WIFI_SOCKETS_DST" ]; then
            _s2_mounted=1
            break
          fi
          _s2_mnt=""
        done < "$_s2_mounts"
      fi
      if [ "$_s2_mounted" -eq 0 ]; then
        _s2_err=$(mount -o bind "$WIFI_SOCKETS_SRC" "$WIFI_SOCKETS_DST" 2>&1)
        _s2_rc=$?
        if [ "$_s2_rc" -ne 0 ]; then
          _s2_err=$(printf '%s' "$_s2_err" | tr '\r\n' '  ')
          stage2_log "[STAGE2] WARN: wifi sockets bind mount failed (rc=$_s2_rc: ${_s2_err:-no stderr})"
        else
          _s2_mounted=0
          if [ -r "$_s2_mounts" ]; then
            _s2_mnt=""
            while IFS=' 	' read -r _s2_src _s2_mnt _s2_rest || [ -n "${_s2_mnt:-}" ]; do
              if [ "${_s2_mnt:-}" = "$WIFI_SOCKETS_DST" ]; then
                _s2_mounted=1
                break
              fi
              _s2_mnt=""
            done < "$_s2_mounts"
          fi
          if [ "$_s2_mounted" -eq 0 ]; then
            stage2_log "[STAGE2] WARN: wifi sockets bind mount exited 0 but $WIFI_SOCKETS_DST not found in $_s2_mounts"
          fi
        fi
      fi
    fi

    # Optionally mirror vendor Wi-Fi sockets into chroot vendor path when host vendor dir exists
    if [ -L "$WIFI_SOCKETS_VENDOR_SRC" ]; then
      stage2_log "[STAGE2] WARN: REFUSED vendor wifi sockets mirror: source $WIFI_SOCKETS_VENDOR_SRC is a symlink"
    elif [ -d "$WIFI_SOCKETS_VENDOR_SRC" ] && [ "$WIFI_SOCKETS_VENDOR_DST" != "$WIFI_SOCKETS_DST" ]; then
      if [ -L "$WIFI_SOCKETS_VENDOR_DST" ]; then
        stage2_log "[STAGE2] WARN: REFUSED vendor wifi sockets mirror: target $WIFI_SOCKETS_VENDOR_DST is a symlink"
      else
        _s2_vmkdir_err=$(mkdir -p "$WIFI_SOCKETS_VENDOR_DST" 2>&1)
        _s2_vmkdir_rc=$?
        if [ "$_s2_vmkdir_rc" -ne 0 ]; then
          _s2_vmkdir_err=$(printf '%s' "$_s2_vmkdir_err" | tr '\r\n' '  ')
          stage2_log "[STAGE2] WARN: failed to create $WIFI_SOCKETS_VENDOR_DST (rc=$_s2_vmkdir_rc: ${_s2_vmkdir_err:-no stderr})"
        elif [ "$_s2_lib_loaded" -eq 1 ]; then
          if ! mount_with_retry "$WIFI_SOCKETS_VENDOR_DST" optional -o bind "$WIFI_SOCKETS_VENDOR_SRC" "$WIFI_SOCKETS_VENDOR_DST"; then
            stage2_log "[STAGE2] WARN: vendor wifi sockets mirror mount degraded: ${MOUNT_ERR:-unknown error}"
          fi
        else
          _s2_mounts="${PROC_MOUNTS:-/proc/mounts}"
          _s2_vmounted=0
          if [ -r "$_s2_mounts" ]; then
            _s2_mnt=""
            while IFS=' 	' read -r _s2_src _s2_mnt _s2_rest || [ -n "${_s2_mnt:-}" ]; do
              if [ "${_s2_mnt:-}" = "$WIFI_SOCKETS_VENDOR_DST" ]; then
                _s2_vmounted=1
                break
              fi
              _s2_mnt=""
            done < "$_s2_mounts"
          fi
          if [ "$_s2_vmounted" -eq 0 ]; then
            _s2_verr=$(mount -o bind "$WIFI_SOCKETS_VENDOR_SRC" "$WIFI_SOCKETS_VENDOR_DST" 2>&1)
            _s2_vrc=$?
            if [ "$_s2_vrc" -ne 0 ]; then
              _s2_verr=$(printf '%s' "$_s2_verr" | tr '\r\n' '  ')
              stage2_log "[STAGE2] WARN: vendor wifi sockets mirror mount failed (rc=$_s2_vrc: ${_s2_verr:-no stderr})"
            fi
          fi
        fi
      fi
    fi
  fi

  if [ "${STAGE2_MOUNT_ONLY:-0}" = "1" ]; then
    if [ "$_s2_ch_trusted" -ne 1 ]; then
      return 1
    fi
    return 0
  fi

  _s2_ready=0
  _s2_probe_warned=0
  _s2_cycle=1
  _s2_backoff="$STAGE2_RETRY_BACKOFF_INITIAL"
  if [ "$_s2_backoff" -gt "$STAGE2_RETRY_BACKOFF_MAX" ]; then
    _s2_backoff="$STAGE2_RETRY_BACKOFF_MAX"
  fi

  while [ "$_s2_cycle" -le "$STAGE2_WAIT_MAX_CYCLES" ]; do
    _s2_i=0
    while [ "$_s2_i" -lt "$STAGE2_WAIT_MAX_ATTEMPTS" ]; do
      if _s2_port_8400_listening; then
        _s2_ready=1
        break
      fi
      if [ "${S2_PORT_PROBE_BACKEND_RAN:-0}" -eq 0 ] && [ "$_s2_probe_warned" -eq 0 ]; then
        _s2_log "[STAGE2] WARN: no port 8400 probe backend available or all probe commands failed ($PROC_NET_TCP, $PROC_NET_TCP6, ss, netstat)"
        _s2_probe_warned=1
      fi
      sleep "$STAGE2_WAIT_INTERVAL"
      _s2_i=$((_s2_i + 1))
    done
    if [ "$_s2_ready" -ne 1 ]; then
      if _s2_port_8400_listening; then
        _s2_ready=1
      elif [ "${S2_PORT_PROBE_BACKEND_RAN:-0}" -eq 0 ] && [ "$_s2_probe_warned" -eq 0 ]; then
        _s2_log "[STAGE2] WARN: no port 8400 probe backend available or all probe commands failed ($PROC_NET_TCP, $PROC_NET_TCP6, ss, netstat)"
        _s2_probe_warned=1
      fi
    fi
    if [ "$_s2_ready" -eq 1 ]; then
      break
    fi

    if [ "$_s2_cycle" -lt "$STAGE2_WAIT_MAX_CYCLES" ]; then
      _s2_log "[STAGE2] WARN: timed out waiting for :8400 (cycle $_s2_cycle/$STAGE2_WAIT_MAX_CYCLES, $STAGE2_WAIT_MAX_ATTEMPTS attempts); retrying in ${_s2_backoff}s"
      _s2_write_health "stage2_wait_8400" "RETRYING" "$_s2_cycle" "timed out waiting for :8400 (cycle $_s2_cycle/$STAGE2_WAIT_MAX_CYCLES)" || true
      sleep "$_s2_backoff"
      _s2_backoff=$((_s2_backoff * 2))
      if [ "$_s2_backoff" -gt "$STAGE2_RETRY_BACKOFF_MAX" ]; then
        _s2_backoff="$STAGE2_RETRY_BACKOFF_MAX"
      fi
    fi
    _s2_cycle=$((_s2_cycle + 1))
  done

  if [ "$_s2_ready" -ne 1 ]; then
    _s2_timeout_err="timed out waiting for :8400 after $STAGE2_WAIT_MAX_CYCLES cycle(s) x $STAGE2_WAIT_MAX_ATTEMPTS attempts (${STAGE2_WAIT_INTERVAL}s interval)"
    _s2_log "[STAGE2] ERROR: $_s2_timeout_err; refusing chroot launches"
    _s2_write_health "stage2_wait_8400" "DEGRADED" "$STAGE2_WAIT_MAX_CYCLES" "$_s2_timeout_err" || true
    return 1
  fi

  if [ "$_s2_lib_loaded" -ne 1 ]; then
    _s2_log "[STAGE2] ERROR: boot library unavailable ($DECK_BOOT_LIB); refusing chroot launches"
    _s2_write_health "stage2_lib" "DEGRADED" 1 "boot library unavailable ($DECK_BOOT_LIB)" || true
    return 1
  fi

  if ! verify_chroot_paths "$CH" 0; then
    _s2_log "[STAGE2] ERROR: REFUSED chroot launch: TRUST_ERR=${TRUST_ERR:-untrusted chroot}"
    _s2_write_health "stage2_trust" "DEGRADED" 1 "REFUSED chroot launch: ${TRUST_ERR:-untrusted chroot}" || true
    return 1
  fi

  for _s2_req_mnt in "$CH/proc" "$CH/dev" "$CH/dev/pts"; do
    if ! is_mounted "$_s2_req_mnt"; then
      _s2_log "[STAGE2] ERROR: REFUSED chroot launch: required mount missing: $_s2_req_mnt"
      _s2_write_health "stage2_mounts" "DEGRADED" 1 "required mount missing: $_s2_req_mnt" || true
      return 1
    fi
  done

  if _s2_prepare_deck_log; then
    rotate_log "$STAGE2_DECK_LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS"
  else
    _s2_log "[STAGE2] WARNING: deck log untrusted (${TRUST_ERR:-untrusted log}); skipping rotation"
  fi

  _s2_refused_count=0
  _s2_refused_targets=""

  pkill -f hq_ftm 2>/dev/null
  if ! pgrep -f lte_watch.py >/dev/null; then
    if ! _s2_launch_py "lte_watch" "/root/deck/lte/lte_watch.py" 1; then
      _s2_refused_count=$((_s2_refused_count + 1))
      _s2_refused_targets="${_s2_refused_targets:+$_s2_refused_targets,}lte_watch"
    fi
  else
    stage2_log "lte_watch already up"
  fi
  if ! pgrep -f rf_collector >/dev/null; then
    if ! _s2_launch_py "rf_collector" "/root/deck/rf_collector.py" 1; then
      _s2_refused_count=$((_s2_refused_count + 1))
      _s2_refused_targets="${_s2_refused_targets:+$_s2_refused_targets,}rf_collector"
    fi
  fi
  if ! pgrep -f rf_watchdog >/dev/null; then
    if ! _s2_launch_py "rf_watchdog" "/root/deck/rf_watchdog.py" 1; then
      _s2_refused_count=$((_s2_refused_count + 1))
      _s2_refused_targets="${_s2_refused_targets:+$_s2_refused_targets,}rf_watchdog"
    fi
  fi
  if ! _s2_ensure_usb_pull_auth_mount; then
    _s2_refused_count=$((_s2_refused_count + 1))
    _s2_refused_targets="${_s2_refused_targets:+$_s2_refused_targets,}usb_pull_auth_mount"
  fi
  if ! _s2_provision_usb_pull_token; then
    _s2_refused_count=$((_s2_refused_count + 1))
    _s2_refused_targets="${_s2_refused_targets:+$_s2_refused_targets,}usb_pull_token"
  fi
  if ! pgrep -f usb_pull >/dev/null; then
    if ! _s2_launch_py "usb_pull" "/root/deck/usb_pull.py" 1; then
      _s2_refused_count=$((_s2_refused_count + 1))
      _s2_refused_targets="${_s2_refused_targets:+$_s2_refused_targets,}usb_pull"
    fi
  fi
  if ! pgrep -f lte_decode >/dev/null; then
    if ! _s2_launch_py "lte_decode" "/root/deck/lte_decode.py" 1; then
      _s2_refused_count=$((_s2_refused_count + 1))
      _s2_refused_targets="${_s2_refused_targets:+$_s2_refused_targets,}lte_decode"
    fi
  fi

  # deck_supervisor.py is launched and supervised solely by boot/99-deck.sh.

  if verify_trusted_script "$CH/root/deck/launch_keep.sh" 0; then
    chroot "$CH" /bin/sh -c 'export PATH=/usr/bin:/bin:/usr/sbin:/sbin; exec /bin/sh /root/deck/launch_keep.sh'
  else
    _s2_log "[STAGE2] REFUSED launch_keep.sh: TRUST_ERR=${TRUST_ERR:-untrusted script}"
    _s2_refused_count=$((_s2_refused_count + 1))
    _s2_refused_targets="${_s2_refused_targets:+$_s2_refused_targets,}launch_keep.sh"
  fi
  pgrep -f com.local.deckkiosk >/dev/null 2>&1 || am start -n com.local.deckkiosk/.MainActivity
  if [ "$_s2_refused_count" -gt 0 ]; then
    _s2_write_health "stage2_daemons" "DEGRADED" "$_s2_refused_count" "REFUSED stage2 daemons: $_s2_refused_targets" || true
    stage2_log "stage2 service complete (degraded: refused=$_s2_refused_count targets=$_s2_refused_targets)"
  else
    _s2_write_health "stage2_complete" "HEALTHY" 0 "none" || true
    stage2_log "stage2 service complete"
  fi
  sync 2>/dev/null || true
}

if [ "${DECK_STAGE2_LIB_ONLY:-0}" != "1" ]; then
  stage2_main
fi
