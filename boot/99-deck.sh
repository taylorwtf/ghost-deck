#!/system/bin/sh
# 99-deck.sh - Magisk service.d boot hook: prepare chroot mounts, then supervise deck watchdog.
command set -o posix 2>/dev/null || true

CH="${CH:-/data/local/linux}"
DECK_DIR="${DECK_DIR:-$CH/root/deck}"
LOG_DIR="${LOG_DIR:-$DECK_DIR/logs}"
HOST_LOG="${HOST_LOG:-$LOG_DIR/deck.log}"
CHROOT_LOG="${CHROOT_LOG:-/root/deck/logs/deck.log}"
KMSG="${KMSG:-/dev/kmsg}"
PIL_STATUS_FILE="${PIL_STATUS_FILE:-/data/adb/a506_zap/pil_status}"
PIL_FIRMWARE_IMAGE_DIR="${PIL_FIRMWARE_IMAGE_DIR:-/firmware/image}"
PSTORE_DIR="${PSTORE_DIR:-/sys/fs/pstore}"
PSTORE_ARCHIVE_DIR="${PSTORE_ARCHIVE_DIR:-$LOG_DIR/pstore}"
PSTORE_MAX_FILES="${PSTORE_MAX_FILES:-20}"
PSTORE_CONSUME_SOURCE="${PSTORE_CONSUME_SOURCE:-0}"
LOG_MAX_BYTES="${LOG_MAX_BYTES:-2097152}"
LOG_MAX_BACKUPS="${LOG_MAX_BACKUPS:-3}"
LOG_ROTATE_LOCK_STALE_SECS="${LOG_ROTATE_LOCK_STALE_SECS:-30}"
LOG_ROTATE_LOCK_WAIT_SECS="${LOG_ROTATE_LOCK_WAIT_SECS:-5}"
PROC_MOUNTS="${PROC_MOUNTS:-/proc/mounts}"
MOUNT_MAX_ATTEMPTS="${MOUNT_MAX_ATTEMPTS:-4}"
MOUNT_INITIAL_DELAY="${MOUNT_INITIAL_DELAY:-1}"
LOOP_INTERVAL="${LOOP_INTERVAL:-20}"
BOOT_MAX_LOOPS="${BOOT_MAX_LOOPS:-0}"
BOOT_BACKOFF_BASE="${BOOT_BACKOFF_BASE:-}"
BOOT_BACKOFF_MAX="${BOOT_BACKOFF_MAX:-300}"
BOOT_DEGRADED_THRESHOLD="${BOOT_DEGRADED_THRESHOLD:-3}"
BOOT_HUNG_THRESHOLD="${BOOT_HUNG_THRESHOLD:-6}"
BOOT_DAEMON_VERIFY_DELAY="${BOOT_DAEMON_VERIFY_DELAY:-1}"
BOOT_HEALTH_FILE="${BOOT_HEALTH_FILE:-/data/adb/edge-core/boot-health.state}"
BOOT_HEALTH_EXPECTED_UID="${BOOT_HEALTH_EXPECTED_UID:-0}"
EDGE_CORE_DIR="${EDGE_CORE_DIR:-/data/adb/edge-core}"
USB_PULL_AUTH_DIR="${USB_PULL_AUTH_DIR:-}"
USB_PULL_TOKEN_FILE="${USB_PULL_TOKEN_FILE:-}"
USB_PULL_LEGACY_TOKEN_FILE="${USB_PULL_LEGACY_TOKEN_FILE:-}"
USB_PULL_AUTH_DST="${USB_PULL_AUTH_DST:-}"
POWER_GOVERNOR_SCRIPT="${POWER_GOVERNOR_SCRIPT:-}"
POWER_GOVERNOR_LOG="${POWER_GOVERNOR_LOG:-}"
POWER_GOVERNOR_EXPECTED_UID="${POWER_GOVERNOR_EXPECTED_UID:-0}"
POWER_STATE_DIR="${POWER_STATE_DIR:-}"
POWER_STATE_DST="${POWER_STATE_DST:-}"
BCB_HELPER="${BCB_HELPER:-/data/adb/bcb_hygiene.sh}"
BCB_EXPECTED_UID="${BCB_EXPECTED_UID:-0}"
WIFI_SOCKETS_VENDOR_SRC="${WIFI_SOCKETS_VENDOR_SRC:-/data/vendor/wifi/wpa/sockets}"
WIFI_SOCKETS_LEGACY_SRC="${WIFI_SOCKETS_LEGACY_SRC:-/data/misc/wifi/sockets}"
WIFI_SOCKETS_SRC="${WIFI_SOCKETS_SRC:-}"
WIFI_SOCKETS_DST="${WIFI_SOCKETS_DST:-}"
WIFI_SOCKETS_VENDOR_DST="${WIFI_SOCKETS_VENDOR_DST:-}"
SYSFS_SRC_ROOT="${SYSFS_SRC_ROOT:-/sys}"
BATTERY_SYSFS_SRC="${BATTERY_SYSFS_SRC:-/sys/class/power_supply/battery}"
BATTERY_SYSFS_DST="${BATTERY_SYSFS_DST:-}"
USB_SYSFS_SRC="${USB_SYSFS_SRC:-/sys/class/power_supply/usb}"
USB_SYSFS_DST="${USB_SYSFS_DST:-}"
USB_INPUT_CURRENT_MAX_UA="${USB_INPUT_CURRENT_MAX_UA:-}"
WIFISCAN_PKG_DIR="${WIFISCAN_PKG_DIR:-/data/data/com.local.wifiscan}"
WIFISCAN_SRC="${WIFISCAN_SRC:-}"
WIFISCAN_DST="${WIFISCAN_DST:-}"
TRUST_ERR=""
MOUNT_ERR=""

# Portable stat helpers supporting Toybox, BusyBox, GNU coreutils (-c) and BSD (-f).
# Uses lstat semantics (does not follow symlinks). Fails closed on unexpected output.
get_uid() {
  _path="$1"
  _out=$(stat -c '%u' "$_path" 2>/dev/null) || _out=$(stat -f '%u' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

get_gid() {
  _path="$1"
  _out=$(stat -c '%g' "$_path" 2>/dev/null) || _out=$(stat -f '%g' "$_path" 2>/dev/null) || return 1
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

verify_trusted_log() {
  _log="$1"
  _expected_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_log" ]; then
    TRUST_ERR="empty log path"
    return 1
  fi

  _parent=$(dirname "$_log")
  if ! verify_trusted_dir "$_parent" "$_expected_uid"; then
    TRUST_ERR="log parent $TRUST_ERR"
    return 1
  fi

  if [ -L "$_log" ]; then
    TRUST_ERR="log $_log is a symlink"
    return 1
  fi

  if [ -e "$_log" ]; then
    if [ ! -f "$_log" ]; then
      TRUST_ERR="log $_log is not a regular file"
      return 1
    fi
    _uid=$(get_uid "$_log") || {
      TRUST_ERR="failed to stat uid for log $_log"
      return 1
    }
    if [ "$_uid" != "$_expected_uid" ]; then
      TRUST_ERR="log $_log owned by uid $_uid (expected $_expected_uid)"
      return 1
    fi
    _mode=$(get_mode "$_log") || {
      TRUST_ERR="failed to stat mode for log $_log"
      return 1
    }
    case "$_mode" in
      *[2367]?|*[2367])
        TRUST_ERR="log $_log has unsafe mode $_mode (group/world-writable)"
        return 1
        ;;
    esac
  fi

  return 0
}

# Verify $CH, $CH/root, and $CH/root/deck are real root-owned directories before calling chroot.
verify_chroot_paths() {
  _ch="${1:-$CH}"
  _expected_uid="${2:-0}"
  verify_trusted_dir "$_ch" "$_expected_uid" || return 1
  verify_trusted_dir "$_ch/root" "$_expected_uid" || return 1
  verify_trusted_dir "$_ch/root/deck" "$_expected_uid" || return 1
  return 0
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

_rotate_now_mono() {
  _rnm_path="${LOG_ROTATE_PROC_UPTIME:-/proc/uptime}"
  _rnm_up=""
  _rnm_rest=""
  if [ -r "$_rnm_path" ]; then
    if read -r _rnm_up _rnm_rest < "$_rnm_path" 2>/dev/null || [ -n "$_rnm_up" ]; then
      _rnm_sec="${_rnm_up%%.*}"
      case "$_rnm_sec" in
        0) printf '0\n'; return 0 ;;
        ''|*[!0-9]*|0?*) ;;
        *) printf '%s\n' "$_rnm_sec"; return 0 ;;
      esac
    fi
  fi
  return 1
}

_rotate_boot_id() {
  _rbi_path="${LOG_ROTATE_PROC_BOOT_ID:-/proc/sys/kernel/random/boot_id}"
  _rbi_val=""
  if [ -r "$_rbi_path" ]; then
    if IFS= read -r _rbi_val < "$_rbi_path" 2>/dev/null || [ -n "$_rbi_val" ]; then
      case "$_rbi_val" in
        ''|'-'|*[!A-Za-z0-9._-]*) ;;
        *) printf '%s\n' "$_rbi_val"; return 0 ;;
      esac
    fi
  fi
  return 1
}

_rotate_pid_is_alive() {
  _rpa_pid="$1"
  _rpa_proc="${LOG_ROTATE_PROC_ROOT:-/proc}"
  case "$_rpa_pid" in
    ''|*[!0-9]*|0|0?*) return 2 ;;
  esac
  if ! kill -0 "$_rpa_pid" 2>/dev/null; then
    if [ ! -d "${_rpa_proc}/${_rpa_pid}" ]; then
      return 1
    fi
  fi
  if [ -r "${_rpa_proc}/${_rpa_pid}/stat" ]; then
    _rpa_line=""
    if IFS= read -r _rpa_line < "${_rpa_proc}/${_rpa_pid}/stat" 2>/dev/null || [ -n "$_rpa_line" ]; then
      _rpa_after="${_rpa_line##*) }"
      case "$_rpa_after" in
        Z*|X*) return 1 ;;
      esac
    fi
  elif [ -r "${_rpa_proc}/${_rpa_pid}/status" ]; then
    while IFS= read -r _rpa_line || [ -n "$_rpa_line" ]; do
      case "$_rpa_line" in
        State:*)
          case "$_rpa_line" in
            *Z*zombie*|*"	Z "*|*" Z "*|*"	Z"|*" Z") return 1 ;;
          esac
          break
          ;;
      esac
    done < "${_rpa_proc}/${_rpa_pid}/status" 2>/dev/null
  fi
  return 0
}

_rotate_lock_is_stale() {
  _rl_dir="$1"
  _rl_stale_secs="$2"
  _rl_now_mono="$3"

  _rl_mono_ok=0
  case "$_rl_now_mono" in
    0) _rl_mono_ok=1 ;;
    ''|*[!0-9]*|0?*) _rl_mono_ok=0 ;;
    *) _rl_mono_ok=1 ;;
  esac

  _rl_pid_state="unknown"
  _rl_has_tok=0
  _rl_owner_ts=""
  if [ -f "$_rl_dir/owner" ] && [ ! -L "$_rl_dir/owner" ]; then
    # owner format: "<pid> <monotonic_sec> <token> <boot_id>" (or 3-field "<pid> <monotonic_sec> <token>" or legacy "<pid> <epoch_sec>")
    _rl_pid=""
    _rl_ts_raw=""
    _rl_tok=""
    _rl_boot_raw=""
    _rl_extra=""
    if read -r _rl_pid _rl_ts_raw _rl_tok _rl_boot_raw _rl_extra < "$_rl_dir/owner" 2>/dev/null || [ -n "$_rl_pid" ]; then
      case "$_rl_boot_raw" in
        ''|'-'|*[!A-Za-z0-9._-]*) ;;
        *)
          _rl_cur_boot=$(_rotate_boot_id) || _rl_cur_boot=""
          if [ -n "$_rl_cur_boot" ] && [ "$_rl_boot_raw" != "$_rl_cur_boot" ]; then
            return 0
          fi
          ;;
      esac

      _rotate_pid_is_alive "$_rl_pid"
      _rl_p_rc=$?
      if [ "$_rl_p_rc" -eq 1 ]; then
        return 0
      elif [ "$_rl_p_rc" -eq 0 ]; then
        _rl_pid_state="alive"
      fi

      if [ -n "$_rl_tok" ]; then
        _rl_has_tok=1
        case "$_rl_ts_raw" in
          0) _rl_owner_ts="0" ;;
          ''|*[!0-9]*|0?*) ;;
          *) _rl_owner_ts="$_rl_ts_raw" ;;
        esac
      elif [ -n "$_rl_ts_raw" ] && [ "$_rl_pid_state" = "alive" ]; then
        # Legacy 2-field "<pid> <epoch_sec>": live PID is respected; only fall back
        # to directory age when PID liveness cannot be determined.
        return 1
      fi
    fi
  fi

  if [ "$_rl_has_tok" -eq 1 ]; then
    if [ "$_rl_mono_ok" -eq 1 ] && [ -n "$_rl_owner_ts" ]; then
      if [ "$_rl_owner_ts" -gt $((_rl_now_mono + 1)) ] || [ $((_rl_now_mono - _rl_owner_ts)) -ge "$_rl_stale_secs" ]; then
        return 0
      fi
      return 1
    fi
    if [ "$_rl_pid_state" = "alive" ]; then
      return 1
    fi
  fi

  _rl_now_epoch=$(_rotate_now_epoch)
  case "$_rl_now_epoch" in
    ''|*[!0-9]*|0|0?*) return 1 ;;
  esac
  _rl_mtime=$(get_mtime "$_rl_dir") || _rl_mtime=""
  if [ -n "$_rl_mtime" ] && [ $((_rl_now_epoch - _rl_mtime)) -ge "$_rl_stale_secs" ]; then
    return 0
  fi
  return 1
}

_release_rotate_lock() {
  _rrl_dir="$1"
  _rrl_pid="$2"
  _rrl_tok="$3"

  [ -n "$_rrl_dir" ] && [ -n "$_rrl_pid" ] && [ -n "$_rrl_tok" ] || return 0
  [ ! -L "$_rrl_dir" ] && [ -d "$_rrl_dir" ] || return 0
  [ ! -L "$_rrl_dir/owner" ] && [ -f "$_rrl_dir/owner" ] || return 0

  _rrl_fpid=""
  _rrl_fts=""
  _rrl_ftok=""
  _rrl_fextra=""
  if ! read -r _rrl_fpid _rrl_fts _rrl_ftok _rrl_fextra < "$_rrl_dir/owner" 2>/dev/null; then
    [ -n "$_rrl_fpid" ] || return 0
  fi
  if [ "$_rrl_fpid" != "$_rrl_pid" ] || [ "$_rrl_ftok" != "$_rrl_tok" ]; then
    return 0
  fi

  _rrl_priv="${_rrl_dir}.release.${_rrl_pid}.${_rrl_tok}"
  if [ ! -L "$_rrl_priv" ] && mv "$_rrl_dir" "$_rrl_priv" 2>/dev/null; then
    rm -rf "$_rrl_priv" 2>/dev/null || true
  fi
  return 0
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
  _start_mono=$(_rotate_now_mono) || _start_mono=""
  _deadline=""
  if [ -n "$_start_mono" ]; then
    _deadline=$((_start_mono + _wait_secs))
  fi
  _max_steps=$((_wait_secs * 20))
  _wait_steps=0
  _attempt=0
  _lock_token=""
  while true; do
    if [ -L "$_lock_dir" ]; then
      return 0
    fi
    if mkdir "$_lock_dir" 2>/dev/null; then
      chmod 700 "$_lock_dir" 2>/dev/null || true
      _now_mono=$(_rotate_now_mono) || _now_mono=""
      _rotate_lock_seq=$((${_rotate_lock_seq:-0} + 1))
      _lock_token=""
      if [ -r /proc/sys/kernel/random/uuid ]; then
        IFS= read -r _lock_token < /proc/sys/kernel/random/uuid 2>/dev/null || true
      fi
      case "$_lock_token" in
        ''|*[!A-Za-z0-9._-]*) _lock_token="$$.${_now_mono:-0}.${_rotate_lock_seq}" ;;
      esac
      _boot_id=$(_rotate_boot_id) || _boot_id="-"
      ( umask 077 && [ ! -L "$_lock_dir/owner" ] && printf '%s %s %s %s\n' "$$" "${_now_mono:--}" "$_lock_token" "${_boot_id:--}" > "$_lock_dir/owner" ) 2>/dev/null || true
      _acquired=1
      break
    fi

    if [ -L "$_lock_dir" ] || [ ! -d "$_lock_dir" ]; then
      return 0
    fi

    _now_mono=$(_rotate_now_mono) || _now_mono=""
    if _rotate_lock_is_stale "$_lock_dir" "$_stale_secs" "$_now_mono"; then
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
    if [ -n "$_deadline" ] && [ -n "$_now_mono" ] && [ "$_now_mono" -gt "$_deadline" ]; then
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
  # Re-verify target and re-check size under the lock so a second waiter exits cleanly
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

  _release_rotate_lock "$_lock_dir" "$$" "$_lock_token"
  return "$_rot_rc"
}

prepare_host_log() {
  _phl_uid="${1:-${DECK_EXPECTED_UID:-0}}"
  verify_chroot_paths "$CH" "$_phl_uid" || return 1
  if [ ! -e "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
    mkdir -p "$LOG_DIR" 2>/dev/null && chmod 700 "$LOG_DIR" 2>/dev/null
  fi
  verify_trusted_dir "$LOG_DIR" "$_phl_uid" || return 1
  verify_trusted_log "$HOST_LOG" "$_phl_uid"
}

kmsg_log() {
  _km_msg="$1"
  _km_target="${KMSG:-}"
  if [ "$_km_target" = "/dev/kmsg" ] && [ -n "${KMSG_PATH:-}" ]; then
    _km_target="$KMSG_PATH"
  fi
  if [ -n "$_km_target" ] && [ ! -L "$_km_target" ] && [ -w "$_km_target" ]; then
    if [ -c "$_km_target" ] || [ -f "$_km_target" ]; then
      printf '[ghost-deck] %s\n' "$_km_msg" 2>/dev/null >> "$_km_target" || true
    fi
  fi
  return 0
}


boot_log() {
  _bl_saved_trust_err="${TRUST_ERR:-}"
  _msg="$1"
  _expected_uid="${2:-${DECK_EXPECTED_UID:-0}}"
  kmsg_log "$_msg"
  if prepare_host_log "$_expected_uid"; then
    rotate_log "$HOST_LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS"
    ( umask 077 && printf '%s\n' "$_msg" >> "$HOST_LOG" )
  else
    kmsg_log "[BOOT] REFUSED host_log: $TRUST_ERR"
    printf '%s\n' "$_msg" >&2
  fi
  TRUST_ERR="$_bl_saved_trust_err"
}

# Atomically persist a structured boot-health state file after verifying parent
# directory and target/temp file trust (ownership, permissions, no symlinks).
# Usage: write_boot_health <phase> <status> <consecutive_failures> <last_error> [expected_uid] [target_file]
write_boot_health() {
  _bh_phase="${1:-unknown}"
  _bh_status="${2:-UNKNOWN}"
  _bh_failures="${3:-0}"
  _bh_reason="${4:-none}"
  _bh_uid="${5:-${BOOT_HEALTH_EXPECTED_UID:-0}}"
  if [ "$#" -ge 6 ]; then
    _bh_file="$6"
  else
    _bh_file="${BOOT_HEALTH_FILE:-/data/adb/edge-core/boot-health.state}"
  fi

  case "$_bh_failures" in
    ''|*[!0-9]*) _bh_failures=0 ;;
  esac

  if [ -z "$_bh_file" ]; then
    TRUST_ERR="empty boot health path"
    kmsg_log "[BOOT] REFUSED boot_health: $TRUST_ERR"
    return 1
  fi

  _bh_dir=$(dirname "$_bh_file")
  if [ ! -e "$_bh_dir" ] && [ ! -L "$_bh_dir" ]; then
    mkdir -p "$_bh_dir" 2>/dev/null && chmod 700 "$_bh_dir" 2>/dev/null || true
  fi

  if ! verify_trusted_dir "$_bh_dir" "$_bh_uid"; then
    kmsg_log "[BOOT] REFUSED boot_health ($_bh_file): $TRUST_ERR"
    return 1
  fi
  if ! verify_trusted_log "$_bh_file" "$_bh_uid"; then
    kmsg_log "[BOOT] REFUSED boot_health ($_bh_file): $TRUST_ERR"
    return 1
  fi

  _bh_tmp="${_bh_file}.tmp.$$"
  if ! verify_trusted_log "$_bh_tmp" "$_bh_uid"; then
    kmsg_log "[BOOT] REFUSED boot_health temp ($_bh_tmp): $TRUST_ERR"
    return 1
  fi

  _bh_reason=$(printf '%s' "$_bh_reason" | tr '\r\n' '  ')
  [ -n "$_bh_reason" ] || _bh_reason="none"
  _bh_ts=$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "1970-01-01T00:00:00Z")

  if ! (
    umask 077
    printf 'phase=%s\nstatus=%s\nconsecutive_failures=%s\nlast_error=%s\nupdated_utc=%s\n' \
      "$_bh_phase" "$_bh_status" "$_bh_failures" "$_bh_reason" "$_bh_ts" > "$_bh_tmp"
  ) 2>/dev/null; then
    rm -f "$_bh_tmp" 2>/dev/null || true
    kmsg_log "[BOOT] ERROR failed to write boot_health temp $_bh_tmp"
    return 1
  fi

  chmod 600 "$_bh_tmp" 2>/dev/null || true
  if ! mv -f "$_bh_tmp" "$_bh_file" 2>/dev/null; then
    rm -f "$_bh_tmp" 2>/dev/null || true
    kmsg_log "[BOOT] ERROR failed to rename boot_health temp $_bh_tmp -> $_bh_file"
    return 1
  fi

  sync 2>/dev/null || true
  return 0
}

# Secondary post-boot diagnostic check for the early-boot a506_zap PIL guard.
# Records the persisted post-fs-data.d guard status and live /firmware/image segment
# presence into both the host deck log and /dev/kmsg without modifying /firmware.
check_pil_guard_status() {
  _pil_uid="${1:-${DECK_EXPECTED_UID:-0}}"
  _pil_state="MISSING_STATUS_FILE"

  if [ -n "${PIL_STATUS_FILE:-}" ] && [ ! -L "$PIL_STATUS_FILE" ] && [ -f "$PIL_STATUS_FILE" ]; then
    _pil_parent=$(dirname "$PIL_STATUS_FILE")
    if verify_trusted_dir "$_pil_parent" "$_pil_uid" && verify_trusted_log "$PIL_STATUS_FILE" "$_pil_uid"; then
      _pil_state=$(head -n 1 "$PIL_STATUS_FILE" 2>/dev/null | tr -d '\r')
      [ -n "$_pil_state" ] || _pil_state="EMPTY_STATUS_FILE"
    else
      _pil_state="UNTRUSTED_STATUS_FILE($TRUST_ERR)"
    fi
  elif [ -L "${PIL_STATUS_FILE:-}" ]; then
    _pil_state="SYMLINK_STATUS_FILE"
  fi

  _pil_missing=""
  if [ -L "$PIL_FIRMWARE_IMAGE_DIR" ]; then
    _pil_missing="SYMLINK_DIR"
  elif [ ! -d "$PIL_FIRMWARE_IMAGE_DIR" ]; then
    _pil_missing="MISSING_DIR"
  else
    for _pil_seg in a506_zap.mdt a506_zap.b00 a506_zap.b01 a506_zap.b02; do
      if [ -L "$PIL_FIRMWARE_IMAGE_DIR/$_pil_seg" ] || [ ! -f "$PIL_FIRMWARE_IMAGE_DIR/$_pil_seg" ]; then
        _pil_missing="${_pil_missing:+$_pil_missing,}$_pil_seg"
      fi
    done
  fi

  if [ -z "$_pil_missing" ]; then
    _pil_line="[BOOT][PIL] a506_zap guard: $_pil_state | firmware_image=PRESENT"
  else
    _pil_line="[BOOT][PIL] a506_zap guard: $_pil_state | firmware_image=MISSING($_pil_missing)"
  fi

  boot_log "$_pil_line" "$_pil_uid"
}

# Compute a portable content digest for pstore deduplication (sha256sum with POSIX cksum fallback).
pstore_file_digest() {
  _pfd_path="$1"
  [ -f "$_pfd_path" ] && [ ! -L "$_pfd_path" ] || return 1

  if command -v sha256sum >/dev/null 2>&1; then
    if _pfd_out=$(sha256sum "$_pfd_path" 2>/dev/null); then
      _pfd_hex="${_pfd_out%%[ 	]*}"
      case "$_pfd_hex" in
        ''|*[!0-9a-fA-F]*) ;;
        *)
          if [ "${#_pfd_hex}" -eq 64 ]; then
            printf 'sha256:%s\n' "$_pfd_hex"
            return 0
          fi
          ;;
      esac
    fi
  fi

  if command -v cksum >/dev/null 2>&1; then
    if _pfd_out=$(cksum "$_pfd_path" 2>/dev/null); then
      _pfd_crc="${_pfd_out%%[ 	]*}"
      _pfd_rest="${_pfd_out#*[ 	]}"
      while [ "${_pfd_rest# }" != "$_pfd_rest" ]; do
        _pfd_rest="${_pfd_rest# }"
      done
      while [ "${_pfd_rest#	}" != "$_pfd_rest" ]; do
        _pfd_rest="${_pfd_rest#	}"
      done
      _pfd_len="${_pfd_rest%%[ 	]*}"
      case "$_pfd_crc" in
        ''|*[!0-9]*) return 1 ;;
      esac
      case "$_pfd_len" in
        ''|*[!0-9]*) return 1 ;;
      esac
      printf 'cksum:%s:%s\n' "$_pfd_crc" "$_pfd_len"
      return 0
    fi
  fi

  return 1
}

# Validate a single line in the trusted pstore hash index.
pstore_validate_hash_line() {
  _pvh_line="$1"
  case "$_pvh_line" in
    sha256:*)
      _pvh_val="${_pvh_line#sha256:}"
      case "$_pvh_val" in
        ''|*[!0-9a-fA-F]*) return 1 ;;
      esac
      [ "${#_pvh_val}" -eq 64 ] || return 1
      return 0
      ;;
    cksum:*)
      _pvh_rest="${_pvh_line#cksum:}"
      case "$_pvh_rest" in
        *:*)
          _pvh_crc="${_pvh_rest%%:*}"
          _pvh_len="${_pvh_rest#*:}"
          case "$_pvh_crc" in
            ''|*[!0-9]*) return 1 ;;
          esac
          case "$_pvh_len" in
            ''|*[!0-9]*) return 1 ;;
          esac
          return 0
          ;;
        *) return 1 ;;
      esac
      ;;
    *)
      return 1
      ;;
  esac
}

# Check whether a digest already exists in the trusted pstore hash index.
pstore_hash_exists() {
  _phe_file="$1"
  _phe_digest="$2"
  [ -f "$_phe_file" ] && [ ! -L "$_phe_file" ] || return 1
  while IFS= read -r _phe_line || [ -n "$_phe_line" ]; do
    if [ "$_phe_line" = "$_phe_digest" ]; then
      return 0
    fi
  done < "$_phe_file"
  return 1
}

# Atomically write a trusted state file inside PSTORE_ARCHIVE_DIR with mode 0600 and sync.
pstore_write_trusted_file() {
  _pwt_file="$1"
  _pwt_content="$2"
  _pwt_uid="${3:-0}"

  if ! verify_trusted_log "$_pwt_file" "$_pwt_uid"; then
    boot_log "[BOOT] REFUSED pstore state ($_pwt_file): $TRUST_ERR" "$_pwt_uid"
    return 1
  fi

  _pwt_tmp="${_pwt_file}.tmp.$$"
  if ! verify_trusted_log "$_pwt_tmp" "$_pwt_uid"; then
    boot_log "[BOOT] REFUSED pstore state temp ($_pwt_tmp): $TRUST_ERR" "$_pwt_uid"
    return 1
  fi

  if ! (
    umask 077
    printf '%s\n' "$_pwt_content" > "$_pwt_tmp"
  ) 2>/dev/null; then
    rm -f "$_pwt_tmp" 2>/dev/null || true
    boot_log "[BOOT] ERROR failed to write pstore state temp $_pwt_tmp" "$_pwt_uid"
    return 1
  fi

  chmod 600 "$_pwt_tmp" 2>/dev/null || true
  if ! mv -f "$_pwt_tmp" "$_pwt_file" 2>/dev/null; then
    rm -f "$_pwt_tmp" 2>/dev/null || true
    boot_log "[BOOT] ERROR failed to rename pstore state temp $_pwt_tmp -> $_pwt_file" "$_pwt_uid"
    return 1
  fi

  sync 2>/dev/null || true
  return 0
}

# Atomically append a validated digest entry to the trusted pstore hash index.
pstore_append_hash_index() {
  _pah_file="$1"
  _pah_digest="$2"
  _pah_uid="${3:-0}"

  if ! verify_trusted_log "$_pah_file" "$_pah_uid"; then
    boot_log "[BOOT] REFUSED pstore hash index ($_pah_file): $TRUST_ERR" "$_pah_uid"
    return 1
  fi

  _pah_tmp="${_pah_file}.tmp.$$"
  if ! verify_trusted_log "$_pah_tmp" "$_pah_uid"; then
    boot_log "[BOOT] REFUSED pstore hash index temp ($_pah_tmp): $TRUST_ERR" "$_pah_uid"
    return 1
  fi

  if ! (
    umask 077
    : > "$_pah_tmp" || exit 1
    if [ -f "$_pah_file" ]; then
      while IFS= read -r _pah_line || [ -n "$_pah_line" ]; do
        printf '%s\n' "$_pah_line" >> "$_pah_tmp" || exit 1
      done < "$_pah_file"
    fi
    printf '%s\n' "$_pah_digest" >> "$_pah_tmp" || exit 1
  ) 2>/dev/null; then
    rm -f "$_pah_tmp" 2>/dev/null || true
    boot_log "[BOOT] ERROR failed to write pstore hash index temp $_pah_tmp" "$_pah_uid"
    return 1
  fi

  chmod 600 "$_pah_tmp" 2>/dev/null || true
  if ! mv -f "$_pah_tmp" "$_pah_file" 2>/dev/null; then
    rm -f "$_pah_tmp" 2>/dev/null || true
    boot_log "[BOOT] ERROR failed to rename pstore hash index temp $_pah_tmp -> $_pah_file" "$_pah_uid"
    return 1
  fi

  sync 2>/dev/null || true
  return 0
}

# Copy panic/ramoops artifacts from /sys/fs/pstore into a bounded, sequence-numbered archive
# with content-digest deduplication and legacy-first pruning.
harvest_pstore() {
  _expected_uid="${1:-0}"
  if [ ! -d "$PSTORE_DIR" ] || [ -L "$PSTORE_DIR" ]; then
    return 0
  fi

  _found=0
  for _src in "$PSTORE_DIR"/console-ramoops* "$PSTORE_DIR"/dmesg-ramoops*; do
    if [ -f "$_src" ] && [ ! -L "$_src" ]; then
      _found=1
      break
    fi
  done
  if [ "$_found" -eq 0 ]; then
    return 0
  fi

  if ! prepare_host_log "$_expected_uid"; then
    kmsg_log "[BOOT] REFUSED pstore harvest: $TRUST_ERR"
    printf '[BOOT] REFUSED pstore harvest: %s\n' "$TRUST_ERR" >&2
    return 1
  fi

  if [ ! -e "$PSTORE_ARCHIVE_DIR" ] && [ ! -L "$PSTORE_ARCHIVE_DIR" ]; then
    mkdir -p "$PSTORE_ARCHIVE_DIR" 2>/dev/null && chmod 700 "$PSTORE_ARCHIVE_DIR" 2>/dev/null
  fi
  if ! verify_trusted_dir "$PSTORE_ARCHIVE_DIR" "$_expected_uid"; then
    boot_log "[BOOT] REFUSED pstore archive dir: $TRUST_ERR" "$_expected_uid"
    return 1
  fi

  _seq_file="$PSTORE_ARCHIVE_DIR/.pstore_seq"
  _hash_file="$PSTORE_ARCHIVE_DIR/.pstore_hashes"

  if ! verify_trusted_log "$_seq_file" "$_expected_uid"; then
    boot_log "[BOOT] REFUSED pstore sequence state ($_seq_file): $TRUST_ERR" "$_expected_uid"
    return 1
  fi
  if ! verify_trusted_log "$_hash_file" "$_expected_uid"; then
    boot_log "[BOOT] REFUSED pstore hash index ($_hash_file): $TRUST_ERR" "$_expected_uid"
    return 1
  fi

  _seq=0
  if [ -e "$_seq_file" ]; then
    _seq_raw=$(cat "$_seq_file" 2>/dev/null) || {
      boot_log "[BOOT] REFUSED pstore sequence state: failed to read $_seq_file" "$_expected_uid"
      return 1
    }
    case "$_seq_raw" in
      ''|*[!0-9]*)
        boot_log "[BOOT] REFUSED pstore sequence state: corrupt sequence counter in $_seq_file" "$_expected_uid"
        return 1
        ;;
    esac
    _seq="$_seq_raw"
    while [ "${#_seq}" -gt 1 ] && [ "${_seq#0}" != "$_seq" ]; do
      _seq="${_seq#0}"
    done
  else
    for _f in "$PSTORE_ARCHIVE_DIR"/seq[0-9]*_*; do
      [ -f "$_f" ] && [ ! -L "$_f" ] || continue
      _bn=$(basename "$_f")
      _s="${_bn#seq}"
      _s="${_s%%_*}"
      case "$_s" in
        ''|*[!0-9]*) continue ;;
      esac
      while [ "${#_s}" -gt 1 ] && [ "${_s#0}" != "$_s" ]; do
        _s="${_s#0}"
      done
      if [ "$_s" -gt "$_seq" ]; then
        _seq="$_s"
      fi
    done
  fi

  if [ -e "$_hash_file" ]; then
    while IFS= read -r _hline || [ -n "$_hline" ]; do
      if ! pstore_validate_hash_line "$_hline"; then
        boot_log "[BOOT] REFUSED pstore hash index: corrupt entry in $_hash_file" "$_expected_uid"
        return 1
      fi
    done < "$_hash_file"
  fi

  _ts=$(date -u '+%Y%m%dT%H%M%SZ' 2>/dev/null || echo "00000000T000000Z")
  _copied=0
  for _src in "$PSTORE_DIR"/console-ramoops* "$PSTORE_DIR"/dmesg-ramoops*; do
    if [ -f "$_src" ] && [ ! -L "$_src" ]; then
      _digest=$(pstore_file_digest "$_src") || {
        boot_log "[BOOT] WARN pstore digest failed for $_src; skipping" "$_expected_uid"
        continue
      }
      if pstore_hash_exists "$_hash_file" "$_digest"; then
        continue
      fi

      _next_seq=$((_seq + 1))
      _seq_tag=$(printf 'seq%06d' "$_next_seq")
      _base=$(basename "$_src")
      _dst="$PSTORE_ARCHIVE_DIR/${_seq_tag}_${_ts}_${_base}"
      if [ -e "$_dst" ] || [ -L "$_dst" ]; then
        _n=1
        while [ -e "${_dst}.${_n}" ] || [ -L "${_dst}.${_n}" ]; do
          _n=$((_n + 1))
        done
        _dst="${_dst}.${_n}"
      fi

      if ( umask 077; cp "$_src" "$_dst" ) 2>/dev/null; then
        chmod 600 "$_dst" 2>/dev/null || true
        if ! pstore_write_trusted_file "$_seq_file" "$_next_seq" "$_expected_uid"; then
          rm -f "$_dst" 2>/dev/null || true
          return 1
        fi
        if ! pstore_append_hash_index "$_hash_file" "$_digest" "$_expected_uid"; then
          rm -f "$_dst" 2>/dev/null || true
          return 1
        fi
        _seq="$_next_seq"
        _copied=$((_copied + 1))
        sync 2>/dev/null || true
        if [ "${PSTORE_CONSUME_SOURCE:-0}" = "1" ]; then
          rm -f "$_src" 2>/dev/null || true
        fi
      fi
    fi
  done

  _max="${PSTORE_MAX_FILES:-20}"
  case "$_max" in
    ''|*[!0-9]*) _max=20 ;;
  esac
  if [ "$_max" -gt 0 ]; then
    _count=0
    for _f in "$PSTORE_ARCHIVE_DIR"/*; do
      [ -f "$_f" ] && [ ! -L "$_f" ] || continue
      _bn=$(basename "$_f")
      case "$_bn" in
        .*) continue ;;
      esac
      _count=$((_count + 1))
    done
    if [ "$_count" -gt "$_max" ]; then
      _excess=$((_count - _max))
      _removed=0
      for _f in "$PSTORE_ARCHIVE_DIR"/*; do
        if [ "$_removed" -ge "$_excess" ]; then
          break
        fi
        [ -f "$_f" ] && [ ! -L "$_f" ] || continue
        _bn=$(basename "$_f")
        case "$_bn" in
          .*|seq[0-9]*_*) continue ;;
        esac
        rm -f "$_f" 2>/dev/null || true
        _removed=$((_removed + 1))
      done
      if [ "$_removed" -lt "$_excess" ]; then
        for _f in "$PSTORE_ARCHIVE_DIR"/seq[0-9]*_*; do
          if [ "$_removed" -ge "$_excess" ]; then
            break
          fi
          [ -f "$_f" ] && [ ! -L "$_f" ] || continue
          rm -f "$_f" 2>/dev/null || true
          _removed=$((_removed + 1))
        done
      fi
    fi
  fi

  if [ "$_copied" -gt 0 ]; then
    boot_log "[BOOT] harvested $_copied pstore file(s) into $PSTORE_ARCHIVE_DIR" "$_expected_uid"
    sync 2>/dev/null || true
  fi
  return 0
}

# Exact field-2 match against /proc/mounts (or configurable test path).
is_mounted() {
  _im_target="${1:-}"
  _im_mounts="${2:-${PROC_MOUNTS:-/proc/mounts}}"
  [ -n "$_im_target" ] || return 1
  [ -r "$_im_mounts" ] || return 1

  _im_mnt=""
  while IFS=' 	' read -r _im_src _im_mnt _im_rest || [ -n "${_im_mnt:-}" ]; do
    if [ "${_im_mnt:-}" = "$_im_target" ]; then
      return 0
    fi
    _im_mnt=""
  done < "$_im_mounts"
  return 1
}

# Exact field-2 match against /proc/mounts verifying the topmost (last) entry's field 4 includes 'ro'.
_is_mounted_ro() {
  _imr_target="${1:-}"
  _imr_mounts="${2:-${PROC_MOUNTS:-/proc/mounts}}"
  [ -n "$_imr_target" ] || return 1
  [ -r "$_imr_mounts" ] || return 1

  _imr_mnt=""
  _imr_opts=""
  _imr_last_opts=""
  _imr_found=0
  while IFS=' 	' read -r _imr_src _imr_mnt _imr_fstype _imr_opts _imr_rest || [ -n "${_imr_mnt:-}" ]; do
    if [ "${_imr_mnt:-}" = "$_imr_target" ]; then
      _imr_found=1
      _imr_last_opts="${_imr_opts:-}"
    fi
    _imr_mnt=""
    _imr_opts=""
  done < "$_imr_mounts"

  [ "$_imr_found" -eq 1 ] || return 1
  case ",$_imr_last_opts," in
    *,ro,*) return 0 ;;
  esac
  return 1
}

generate_hex_secret_32() {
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

_verify_trusted_token_metadata() {
  _vtf_file="$1"
  _vtf_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_vtf_file" ]; then
    TRUST_ERR="empty token path"
    return 1
  fi
  if [ -L "$_vtf_file" ]; then
    TRUST_ERR="token file $_vtf_file is a symlink"
    return 1
  fi
  if [ ! -f "$_vtf_file" ]; then
    TRUST_ERR="token file $_vtf_file is not a regular file"
    return 1
  fi

  _vtf_parent=$(dirname "$_vtf_file")
  if ! verify_trusted_dir "$_vtf_parent" "$_vtf_uid"; then
    TRUST_ERR="token parent $TRUST_ERR"
    return 1
  fi

  _vtf_fuid=$(get_uid "$_vtf_file") || {
    TRUST_ERR="failed to stat uid for token file $_vtf_file"
    return 1
  }
  if [ "$_vtf_fuid" != "$_vtf_uid" ]; then
    TRUST_ERR="token file $_vtf_file owned by uid $_vtf_fuid (expected $_vtf_uid)"
    return 1
  fi

  _vtf_mode=$(get_mode "$_vtf_file") || {
    TRUST_ERR="failed to stat mode for token file $_vtf_file"
    return 1
  }
  case "$_vtf_mode" in
    *[1-7]?|*[1-7])
      TRUST_ERR="token file $_vtf_file has unsafe mode $_vtf_mode (group/world-accessible)"
      return 1
      ;;
  esac

  return 0
}

_verify_token_content() {
  _vtc_file="$1"
  TRUST_ERR=""

  _vtc_size=$(get_size "$_vtc_file" 2>/dev/null) || {
    TRUST_ERR="failed to stat size for token file $_vtc_file"
    return 1
  }
  if [ "$_vtc_size" -le 0 ]; then
    TRUST_ERR="token file $_vtc_file is empty (0 bytes)"
    return 1
  fi
  if [ "$_vtc_size" -gt 4096 ]; then
    TRUST_ERR="token file $_vtc_file is oversized ($_vtc_size bytes > 4096)"
    return 1
  fi

  _vtc_bad=$(LC_ALL=C tr -d '\011\012\015\040-\176' < "$_vtc_file" 2>/dev/null | wc -c 2>/dev/null | LC_ALL=C tr -d '[:space:]') || {
    TRUST_ERR="failed to read token file $_vtc_file"
    return 1
  }
  if [ -z "$_vtc_bad" ] || [ "$_vtc_bad" != "0" ]; then
    TRUST_ERR="token file $_vtc_file contains invalid non-ASCII or control bytes"
    return 1
  fi

  _vtc_stripped=$(LC_ALL=C tr -d '[:space:]' < "$_vtc_file" 2>/dev/null) || {
    TRUST_ERR="failed to read token file $_vtc_file"
    return 1
  }
  if [ -z "$_vtc_stripped" ]; then
    TRUST_ERR="token file $_vtc_file is whitespace-only"
    return 1
  fi

  return 0
}

_verify_trusted_token_file() {
  _verify_trusted_token_metadata "$1" "${2:-0}" || return 1
  _verify_token_content "$1" || return 1
  return 0
}

provision_usb_pull_token() {
  _pt_edge="${EDGE_CORE_DIR:-/data/adb/edge-core}"
  _pt_default_dir="${USB_PULL_AUTH_DIR:-$_pt_edge/usb-pull-auth}"
  _tok_file="${1:-${USB_PULL_TOKEN_FILE:-$_pt_default_dir/usb_pull_token}}"
  _tok_uid="${2:-${BOOT_HEALTH_EXPECTED_UID:-0}}"
  if [ $# -ge 3 ]; then
    _legacy_file="$3"
  else
    _legacy_file="${USB_PULL_LEGACY_TOKEN_FILE:-$_pt_edge/usb_pull_token}"
  fi
  TRUST_ERR=""

  if [ -z "$_tok_file" ]; then
    TRUST_ERR="empty token path"
    boot_log "[BOOT] WARN: REFUSED usb_pull_token provisioning: $TRUST_ERR"
    return 1
  fi

  if [ -L "$_tok_file" ]; then
    TRUST_ERR="token file $_tok_file is a symlink"
    boot_log "[BOOT] WARN: REFUSED usb_pull_token provisioning ($_tok_file): symlink"
    return 1
  fi

  _tok_dir=$(dirname "$_tok_file")

  if [ -e "$_tok_file" ]; then
    if ! _verify_trusted_token_metadata "$_tok_file" "$_tok_uid"; then
      boot_log "[BOOT] WARN: REFUSED usb_pull_token provisioning ($_tok_file): TRUST_ERR=${TRUST_ERR:-untrusted token file}"
      return 1
    fi
    if _verify_token_content "$_tok_file"; then
      return 0
    fi
    boot_log "[BOOT] WARN: existing usb_pull_token ($_tok_file) is malformed (${TRUST_ERR:-invalid content}); re-provisioning"
  fi

  if [ -L "$_tok_dir" ]; then
    TRUST_ERR="directory $_tok_dir is a symlink"
    boot_log "[BOOT] WARN: REFUSED usb_pull_token provisioning ($_tok_file): TRUST_ERR=$TRUST_ERR"
    return 1
  fi

  if [ ! -e "$_tok_dir" ]; then
    _tok_parent=$(dirname "$_tok_dir")
    if [ -L "$_tok_parent" ]; then
      TRUST_ERR="parent directory $_tok_parent is a symlink"
      boot_log "[BOOT] WARN: REFUSED usb_pull_token provisioning ($_tok_file): TRUST_ERR=$TRUST_ERR"
      return 1
    fi
    if [ -e "$_tok_parent" ]; then
      if ! verify_trusted_dir "$_tok_parent" "$_tok_uid"; then
        boot_log "[BOOT] WARN: REFUSED usb_pull_token provisioning ($_tok_file): TRUST_ERR=${TRUST_ERR:-untrusted parent dir}"
        return 1
      fi
    fi
    (
      umask 077
      mkdir -p "$_tok_dir" && chmod 700 "$_tok_dir"
    ) 2>/dev/null || true
    if [ "$(id -u 2>/dev/null || echo 1)" = "0" ] && [ -d "$_tok_dir" ] && [ ! -L "$_tok_dir" ]; then
      chown 0:0 "$_tok_dir" 2>/dev/null || true
    fi
  fi

  if ! verify_trusted_dir "$_tok_dir" "$_tok_uid"; then
    boot_log "[BOOT] WARN: REFUSED usb_pull_token provisioning ($_tok_file): TRUST_ERR=${TRUST_ERR:-untrusted parent dir}"
    return 1
  fi

  _tok_val=""
  _tok_migrated=0
  if [ -n "$_legacy_file" ] && [ "$_legacy_file" != "$_tok_file" ]; then
    if [ -L "$_legacy_file" ] || [ -e "$_legacy_file" ]; then
      if _verify_trusted_token_metadata "$_legacy_file" "$_tok_uid"; then
        if _verify_token_content "$_legacy_file"; then
          _legacy_val=$(tr -d '\r\n' < "$_legacy_file" 2>/dev/null) || _legacy_val=""
          _legacy_stripped=$(printf '%s' "$_legacy_val" | tr -d '[:space:]')
          if [ -n "$_legacy_stripped" ]; then
            _tok_val="$_legacy_val"
            _tok_migrated=1
          fi
        else
          boot_log "[BOOT] WARN: ignoring legacy usb_pull_token ($_legacy_file): ${TRUST_ERR:-empty, whitespace-only, or oversized}"
        fi
      else
        boot_log "[BOOT] WARN: ignoring untrusted legacy usb_pull_token ($_legacy_file): TRUST_ERR=${TRUST_ERR:-untrusted legacy token}"
      fi
    fi
  fi

  if [ "$_tok_migrated" -eq 0 ]; then
    _tok_val=$(generate_hex_secret_32) || {
      TRUST_ERR="failed to generate random 32-byte hex secret for usb_pull_token"
      boot_log "[BOOT] WARN: $TRUST_ERR"
      return 1
    }
  fi

  _tok_tmp="${_tok_file}.tmp.$$"
  if [ -L "$_tok_tmp" ] || [ -e "$_tok_tmp" ]; then
    TRUST_ERR="temp path $_tok_tmp already exists"
    boot_log "[BOOT] WARN: REFUSED usb_pull_token provisioning: $TRUST_ERR"
    return 1
  fi

  if ! (
    umask 077
    printf '%s\n' "$_tok_val" > "$_tok_tmp"
  ) 2>/dev/null; then
    rm -f "$_tok_tmp" 2>/dev/null || true
    TRUST_ERR="failed to write temp usb_pull_token $_tok_tmp"
    boot_log "[BOOT] WARN: $TRUST_ERR"
    return 1
  fi

  chmod 600 "$_tok_tmp" 2>/dev/null || {
    rm -f "$_tok_tmp" 2>/dev/null || true
    TRUST_ERR="failed to chmod 0600 on $_tok_tmp"
    boot_log "[BOOT] WARN: $TRUST_ERR"
    return 1
  }

  if [ "$(id -u 2>/dev/null || echo 1)" = "0" ]; then
    chown 0:0 "$_tok_tmp" 2>/dev/null || true
  fi

  sync "$_tok_tmp" 2>/dev/null || sync 2>/dev/null || true

  if [ -L "$_tok_file" ]; then
    rm -f "$_tok_tmp" 2>/dev/null || true
    TRUST_ERR="token file $_tok_file became a symlink"
    boot_log "[BOOT] WARN: REFUSED usb_pull_token provisioning ($_tok_file): symlink"
    return 1
  fi
  if [ -e "$_tok_file" ]; then
    if ! _verify_trusted_token_metadata "$_tok_file" "$_tok_uid"; then
      rm -f "$_tok_tmp" 2>/dev/null || true
      boot_log "[BOOT] WARN: REFUSED usb_pull_token provisioning ($_tok_file): TRUST_ERR=${TRUST_ERR:-untrusted token file}"
      return 1
    fi
    if _verify_token_content "$_tok_file"; then
      rm -f "$_tok_tmp" 2>/dev/null || true
      TRUST_ERR=""
      return 0
    fi
  fi

  if ! mv -f "$_tok_tmp" "$_tok_file" 2>/dev/null; then
    rm -f "$_tok_tmp" 2>/dev/null || true
    TRUST_ERR="failed to install usb_pull_token $_tok_file"
    boot_log "[BOOT] WARN: $TRUST_ERR"
    return 1
  fi

  sync 2>/dev/null || true
  TRUST_ERR=""
  if [ "$_tok_migrated" -eq 1 ]; then
    rm -f "$_legacy_file" 2>/dev/null || true
    boot_log "[BOOT] migrated legacy usb_pull_token to $_tok_file (0600)"
  else
    boot_log "[BOOT] provisioned usb_pull_token (0600)"
  fi
  return 0
}

mount_usb_pull_auth_ro() {
  _mua_uid="${1:-${BOOT_HEALTH_EXPECTED_UID:-0}}"
  _mua_edge="${EDGE_CORE_DIR:-/data/adb/edge-core}"
  _mua_src="${USB_PULL_AUTH_DIR:-$_mua_edge/usb-pull-auth}"
  _mua_tok="${USB_PULL_TOKEN_FILE:-$_mua_src/usb_pull_token}"
  _mua_legacy="${USB_PULL_LEGACY_TOKEN_FILE:-$_mua_edge/usb_pull_token}"
  _mua_dst="${USB_PULL_AUTH_DST:-$CH/data/adb/edge-core/usb-pull-auth}"
  MOUNT_ERR=""

  if ! provision_usb_pull_token "$_mua_tok" "$_mua_uid" "$_mua_legacy"; then
    boot_log "[BOOT] WARN optional mount refused: usb-pull-auth provisioning failed (${TRUST_ERR:-unknown error})"
    return 1
  fi

  _mua_src_parent=$(dirname "$_mua_src")
  if [ -L "$_mua_src_parent" ]; then
    TRUST_ERR="usb-pull-auth source parent $_mua_src_parent is a symlink"
    boot_log "[BOOT] WARN optional mount refused: $TRUST_ERR"
    return 1
  fi

  if ! verify_trusted_dir "$_mua_src" "$_mua_uid"; then
    boot_log "[BOOT] WARN optional mount refused: usb-pull-auth source $_mua_src ($TRUST_ERR)"
    return 1
  fi

  if ! _verify_trusted_token_file "$_mua_tok" "$_mua_uid"; then
    boot_log "[BOOT] WARN optional mount refused: usb-pull-auth token $_mua_tok ($TRUST_ERR)"
    return 1
  fi

  if ! _check_mount_target_not_symlink "$CH" "$_mua_dst"; then
    boot_log "[BOOT] WARN optional mount refused: usb-pull-auth target $_mua_dst ($TRUST_ERR)"
    return 1
  fi

  if [ -e "$_mua_dst" ]; then
    if ! verify_trusted_dir "$_mua_dst" "$_mua_uid"; then
      boot_log "[BOOT] WARN optional mount refused: usb-pull-auth target $_mua_dst ($TRUST_ERR)"
      return 1
    fi
  else
    _prep_mkdir_err=$(
      umask 077
      mkdir -p "$_mua_dst" 2>&1
    )
    _prep_mkdir_rc=$?
    if [ "$_prep_mkdir_rc" -ne 0 ]; then
      _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
      MOUNT_ERR="failed to create $_mua_dst (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
      boot_log "[BOOT] WARN optional mount degraded: $MOUNT_ERR"
      return 1
    fi
    chmod 700 "$_mua_dst" 2>/dev/null || true
    if [ "$(id -u 2>/dev/null || echo 1)" = "0" ]; then
      chown 0:0 "$_mua_dst" 2>/dev/null || true
    fi
    if ! verify_trusted_dir "$_mua_dst" "$_mua_uid"; then
      boot_log "[BOOT] WARN optional mount refused: usb-pull-auth target $_mua_dst ($TRUST_ERR)"
      return 1
    fi
  fi

  if is_mounted "$_mua_dst" && _is_mounted_ro "$_mua_dst"; then
    return 0
  fi

  if ! is_mounted "$_mua_dst"; then
    mount_with_retry "$_mua_dst" optional -o bind "$_mua_src" "$_mua_dst" || return 1
  fi

  _mua_ro_err=$(mount -o remount,ro,bind "$_mua_dst" 2>&1)
  _mua_ro_rc=$?
  if [ "$_mua_ro_rc" -ne 0 ] || { [ -r "${PROC_MOUNTS:-/proc/mounts}" ] && ! _is_mounted_ro "$_mua_dst"; }; then
    _mua_ro_err=$(printf '%s' "$_mua_ro_err" | tr '\r\n' '  ')
    MOUNT_ERR="failed to remount $_mua_dst read-only (rc=$_mua_ro_rc: ${_mua_ro_err:-mount not read-only in ${PROC_MOUNTS:-/proc/mounts}})"
    boot_log "[BOOT] WARN optional mount refused: $MOUNT_ERR; unmounting fail-closed"
    umount "$_mua_dst" 2>/dev/null || true
    return 1
  fi

  return 0
}

mount_power_state_ro() {
  _mps_uid="${1:-${POWER_GOVERNOR_EXPECTED_UID:-0}}"
  _mps_edge="${EDGE_CORE_DIR:-/data/adb/edge-core}"
  _mps_src="${POWER_STATE_DIR:-$_mps_edge/power-state}"
  _mps_dst="${POWER_STATE_DST:-$CH/data/adb/edge-core/power-state}"
  MOUNT_ERR=""

  if [ -L "$_mps_src" ]; then
    TRUST_ERR="power-state source $_mps_src is a symlink"
    boot_log "[BOOT] WARN optional mount refused: $TRUST_ERR"
    return 1
  fi

  _mps_src_parent=$(dirname "$_mps_src")
  if [ -L "$_mps_src_parent" ]; then
    TRUST_ERR="power-state source parent $_mps_src_parent is a symlink"
    boot_log "[BOOT] WARN optional mount refused: $TRUST_ERR"
    return 1
  fi

  if [ ! -e "$_mps_src" ]; then
    if [ -e "$_mps_src_parent" ]; then
      if ! verify_trusted_dir "$_mps_src_parent" "$_mps_uid"; then
        boot_log "[BOOT] WARN optional mount refused: power-state source parent $_mps_src_parent ($TRUST_ERR)"
        return 1
      fi
    fi
    (
      umask 077
      mkdir -p "$_mps_src" && chmod 700 "$_mps_src"
    ) 2>/dev/null || true
    if [ "$(id -u 2>/dev/null || echo 1)" = "0" ] && [ -d "$_mps_src" ] && [ ! -L "$_mps_src" ]; then
      chown 0:0 "$_mps_src" 2>/dev/null || true
    fi
  fi

  if ! verify_trusted_dir "$_mps_src" "$_mps_uid"; then
    boot_log "[BOOT] WARN optional mount refused: power-state source $_mps_src ($TRUST_ERR)"
    return 1
  fi

  if ! _check_mount_target_not_symlink "$CH" "$_mps_dst"; then
    boot_log "[BOOT] WARN optional mount refused: power-state target $_mps_dst ($TRUST_ERR)"
    return 1
  fi

  if [ -e "$_mps_dst" ]; then
    if ! verify_trusted_dir "$_mps_dst" "$_mps_uid"; then
      boot_log "[BOOT] WARN optional mount refused: power-state target $_mps_dst ($TRUST_ERR)"
      return 1
    fi
  else
    _prep_mkdir_err=$(
      umask 077
      mkdir -p "$_mps_dst" 2>&1
    )
    _prep_mkdir_rc=$?
    if [ "$_prep_mkdir_rc" -ne 0 ]; then
      _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
      MOUNT_ERR="failed to create $_mps_dst (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
      boot_log "[BOOT] WARN optional mount degraded: $MOUNT_ERR"
      return 1
    fi
    chmod 700 "$_mps_dst" 2>/dev/null || true
    if [ "$(id -u 2>/dev/null || echo 1)" = "0" ]; then
      chown 0:0 "$_mps_dst" 2>/dev/null || true
    fi
    if ! verify_trusted_dir "$_mps_dst" "$_mps_uid"; then
      boot_log "[BOOT] WARN optional mount refused: power-state target $_mps_dst ($TRUST_ERR)"
      return 1
    fi
  fi

  if is_mounted "$_mps_dst" && _is_mounted_ro "$_mps_dst"; then
    return 0
  fi

  if ! is_mounted "$_mps_dst"; then
    mount_with_retry "$_mps_dst" optional -o bind "$_mps_src" "$_mps_dst" || return 1
  fi

  _mps_ro_err=$(mount -o remount,ro,bind "$_mps_dst" 2>&1)
  _mps_ro_rc=$?
  if [ "$_mps_ro_rc" -ne 0 ] || { [ -r "${PROC_MOUNTS:-/proc/mounts}" ] && ! _is_mounted_ro "$_mps_dst"; }; then
    _mps_ro_err=$(printf '%s' "$_mps_ro_err" | tr '\r\n' '  ')
    MOUNT_ERR="failed to remount $_mps_dst read-only (rc=$_mps_ro_rc: ${_mps_ro_err:-mount not read-only in ${PROC_MOUNTS:-/proc/mounts}})"
    boot_log "[BOOT] WARN optional mount refused: $MOUNT_ERR; unmounting fail-closed"
    umount "$_mps_dst" 2>/dev/null || true
    return 1
  fi

  return 0
}

# Mount with bounded exponential backoff, stderr capture, boot_log diagnostics,
# and post-mount /proc/mounts verification.
# Usage: mount_with_retry <target> <required|optional> <mount-args...>
mount_with_retry() {
  if [ $# -lt 3 ]; then
    MOUNT_ERR="mount_with_retry requires target, mode, and mount arguments"
    boot_log "[BOOT] ERROR $MOUNT_ERR"
    return 1
  fi

  _mwr_target="$1"
  _mwr_mode="$2"
  shift 2

  if is_mounted "$_mwr_target"; then
    return 0
  fi

  _mwr_max="${MOUNT_MAX_ATTEMPTS:-4}"
  case "$_mwr_max" in
    ''|*[!0-9]*|0) _mwr_max=4 ;;
  esac

  _mwr_delay="${MOUNT_INITIAL_DELAY:-1}"
  case "$_mwr_delay" in
    ''|*[!0-9]*) _mwr_delay=1 ;;
  esac

  _mwr_attempt=1
  _mwr_rc=1
  _mwr_err=""

  while [ "$_mwr_attempt" -le "$_mwr_max" ]; do
    _mwr_err=$(mount "$@" 2>&1)
    _mwr_rc=$?

    if [ "$_mwr_rc" -eq 0 ]; then
      if is_mounted "$_mwr_target"; then
        return 0
      fi
      _mwr_rc=1
      if [ -n "$_mwr_err" ]; then
        _mwr_err="mount exited 0 but $_mwr_target not found in ${PROC_MOUNTS:-/proc/mounts} ($_mwr_err)"
      else
        _mwr_err="mount exited 0 but $_mwr_target not found in ${PROC_MOUNTS:-/proc/mounts}"
      fi
    fi

    _mwr_err=$(printf '%s' "$_mwr_err" | tr '\r\n' '  ')
    boot_log "[BOOT] mount failed target=$_mwr_target mode=$_mwr_mode attempt=$_mwr_attempt/$_mwr_max rc=$_mwr_rc err=${_mwr_err:-<no stderr>}"

    if [ "$_mwr_attempt" -lt "$_mwr_max" ]; then
      sleep "$_mwr_delay"
      _mwr_delay=$((_mwr_delay * 2))
    fi
    _mwr_attempt=$((_mwr_attempt + 1))
  done

  MOUNT_ERR="failed to mount $_mwr_target after $_mwr_max attempts (rc=$_mwr_rc: ${_mwr_err:-no stderr})"
  if [ "$_mwr_mode" = "optional" ]; then
    boot_log "[BOOT] WARN optional mount degraded: $MOUNT_ERR"
  else
    boot_log "[BOOT] ERROR required mount failed: $MOUNT_ERR"
  fi
  return 1
}

# Reject symlinks on a mount target (and any intermediate components under $CH).
_check_mount_target_not_symlink() {
  _cm_base="$1"
  _cm_target="$2"
  if [ -L "$_cm_target" ]; then
    TRUST_ERR="mount target $_cm_target is a symlink"
    return 1
  fi
  case "$_cm_target" in
    "$_cm_base"/*)
      _cm_cur=$(dirname "$_cm_target")
      while [ "$_cm_cur" != "$_cm_base" ] && [ "$_cm_cur" != "/" ] && [ "$_cm_cur" != "." ]; do
        if [ -L "$_cm_cur" ]; then
          TRUST_ERR="mount target parent $_cm_cur is a symlink"
          return 1
        fi
        _cm_next=$(dirname "$_cm_cur")
        [ "$_cm_next" != "$_cm_cur" ] || break
        _cm_cur="$_cm_next"
      done
      ;;
  esac
  return 0
}

# Bind-mount an optional sysfs subpath into the chroot, resolving real sysfs
# directories so symlinks under /sys/class/* do not become dangling inside $CH.
# Usage: _bind_mount_sysfs_subpath <label> <src> <dst>
_bind_mount_sysfs_subpath() {
  _bms_label="$1"
  _bms_src="$2"
  _bms_dst="$3"

  if ! _check_mount_target_not_symlink "$CH" "$_bms_dst"; then
    boot_log "[BOOT] WARN optional mount refused: ${_bms_label} sysfs target $_bms_dst ($TRUST_ERR)"
    return 0
  fi

  if is_mounted "$_bms_dst"; then
    return 0
  fi

  if [ ! -e "$_bms_src" ]; then
    if [ -L "$_bms_src" ]; then
      boot_log "[BOOT] WARN optional mount skipped: ${_bms_label} sysfs source $_bms_src is a dangling symlink"
    fi
    return 0
  fi

  _bms_real_src=$(CDPATH= cd -P -- "$_bms_src" 2>/dev/null && pwd)
  if [ -z "$_bms_real_src" ] || [ ! -d "$_bms_real_src" ]; then
    boot_log "[BOOT] WARN optional mount skipped: ${_bms_label} sysfs source $_bms_src is not a directory"
    return 0
  fi

  _prep_mkdir_err=$(mkdir -p "$_bms_dst" 2>&1)
  _prep_mkdir_rc=$?
  if [ "$_prep_mkdir_rc" -ne 0 ]; then
    _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
    boot_log "[BOOT] WARN optional mount degraded: failed to create $_bms_dst (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
    return 0
  fi

  mount_with_retry "$_bms_dst" optional -o bind "$_bms_real_src" "$_bms_dst" || true
  return 0
}

# --- prepare chroot kernel interfaces (idempotent) ---
prep() {
  TRUST_ERR=""
  MOUNT_ERR=""
  verify_trusted_dir "$CH" 0 || return 1

  # 1. /proc (required)
  if ! _check_mount_target_not_symlink "$CH" "$CH/proc"; then
    MOUNT_ERR="refused required mount $CH/proc: $TRUST_ERR"
    boot_log "[BOOT] ERROR required mount refused: $MOUNT_ERR"
    return 1
  fi
  if ! is_mounted "$CH/proc"; then
    _prep_mkdir_err=$(mkdir -p "$CH/proc" 2>&1)
    _prep_mkdir_rc=$?
    if [ "$_prep_mkdir_rc" -ne 0 ]; then
      _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
      MOUNT_ERR="failed to create $CH/proc (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
      boot_log "[BOOT] ERROR required mount prep failed: $MOUNT_ERR"
      return 1
    fi
    mount_with_retry "$CH/proc" required -t proc proc "$CH/proc" || return 1
  fi

  # 2. /dev bind mount (required)
  if ! _check_mount_target_not_symlink "$CH" "$CH/dev"; then
    MOUNT_ERR="refused required mount $CH/dev: $TRUST_ERR"
    boot_log "[BOOT] ERROR required mount refused: $MOUNT_ERR"
    return 1
  fi
  if ! is_mounted "$CH/dev"; then
    _prep_mkdir_err=$(mkdir -p "$CH/dev" 2>&1)
    _prep_mkdir_rc=$?
    if [ "$_prep_mkdir_rc" -ne 0 ]; then
      _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
      MOUNT_ERR="failed to create $CH/dev (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
      boot_log "[BOOT] ERROR required mount prep failed: $MOUNT_ERR"
      return 1
    fi
    mount_with_retry "$CH/dev" required -o bind /dev "$CH/dev" || return 1
  fi

  # 3. /dev/pts (required; create mount point ONLY after /dev bind mount succeeds)
  if ! _check_mount_target_not_symlink "$CH" "$CH/dev/pts"; then
    MOUNT_ERR="refused required mount $CH/dev/pts: $TRUST_ERR"
    boot_log "[BOOT] ERROR required mount refused: $MOUNT_ERR"
    return 1
  fi
  if ! is_mounted "$CH/dev/pts"; then
    _prep_mkdir_err=$(mkdir -p "$CH/dev/pts" 2>&1)
    _prep_mkdir_rc=$?
    if [ "$_prep_mkdir_rc" -ne 0 ]; then
      _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
      MOUNT_ERR="failed to create $CH/dev/pts (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
      boot_log "[BOOT] ERROR required mount prep failed: $MOUNT_ERR"
      return 1
    fi
    mount_with_retry "$CH/dev/pts" required -t devpts devpts "$CH/dev/pts" || return 1
  fi

  # 4. Android Wi-Fi control sockets bind mount (optional)
  _wifi_dst="${WIFI_SOCKETS_DST:-$CH/data/misc/wifi/sockets}"
  _wifi_vendor_dst="${WIFI_SOCKETS_VENDOR_DST:-$CH/data/vendor/wifi/wpa/sockets}"
  _wifi_src=""
  if [ -n "${WIFI_SOCKETS_SRC:-}" ]; then
    _wifi_src="$WIFI_SOCKETS_SRC"
  elif [ -L "$WIFI_SOCKETS_VENDOR_SRC" ]; then
    boot_log "[BOOT] WARN optional mount refused: vendor wifi sockets source $WIFI_SOCKETS_VENDOR_SRC is a symlink"
    _wifi_src="$WIFI_SOCKETS_LEGACY_SRC"
  elif [ -d "$WIFI_SOCKETS_VENDOR_SRC" ]; then
    _wifi_src="$WIFI_SOCKETS_VENDOR_SRC"
  else
    _wifi_src="$WIFI_SOCKETS_LEGACY_SRC"
  fi

  if [ -L "$_wifi_src" ]; then
    boot_log "[BOOT] WARN optional mount refused: wifi sockets source $_wifi_src is a symlink"
  elif ! _check_mount_target_not_symlink "$CH" "$_wifi_dst"; then
    boot_log "[BOOT] WARN optional mount refused: wifi sockets target $_wifi_dst ($TRUST_ERR)"
  elif ! is_mounted "$_wifi_dst"; then
    _prep_mkdir_err=$(mkdir -p "$_wifi_dst" 2>&1)
    _prep_mkdir_rc=$?
    if [ "$_prep_mkdir_rc" -ne 0 ]; then
      _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
      boot_log "[BOOT] WARN optional mount degraded: failed to create $_wifi_dst (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
    else
      mount_with_retry "$_wifi_dst" optional -o bind "$_wifi_src" "$_wifi_dst" || true
    fi
  fi

  # 4b. Mirror vendor Wi-Fi sockets into chroot vendor path when host vendor dir exists (optional)
  if [ -d "$WIFI_SOCKETS_VENDOR_SRC" ] && [ ! -L "$WIFI_SOCKETS_VENDOR_SRC" ] && [ "$_wifi_vendor_dst" != "$_wifi_dst" ]; then
    if ! _check_mount_target_not_symlink "$CH" "$_wifi_vendor_dst"; then
      boot_log "[BOOT] WARN optional mount refused: vendor wifi sockets target $_wifi_vendor_dst ($TRUST_ERR)"
    elif ! is_mounted "$_wifi_vendor_dst"; then
      _prep_mkdir_err=$(mkdir -p "$_wifi_vendor_dst" 2>&1)
      _prep_mkdir_rc=$?
      if [ "$_prep_mkdir_rc" -ne 0 ]; then
        _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
        boot_log "[BOOT] WARN optional mount degraded: failed to create $_wifi_vendor_dst (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
      else
        mount_with_retry "$_wifi_vendor_dst" optional -o bind "$WIFI_SOCKETS_VENDOR_SRC" "$_wifi_vendor_dst" || true
      fi
    fi
  fi

  # 4c. Read-only post-mount verification of chroot Wi-Fi socket availability
  _wifi_any_mounted=0
  _wifi_mounted_list=""
  if is_mounted "$_wifi_vendor_dst"; then
    _wifi_any_mounted=1
    _wifi_mounted_list="$_wifi_vendor_dst"
  fi
  if is_mounted "$_wifi_dst"; then
    _wifi_any_mounted=1
    if [ -n "$_wifi_mounted_list" ]; then
      if [ "$_wifi_dst" != "$_wifi_vendor_dst" ]; then
        _wifi_mounted_list="$_wifi_mounted_list,$_wifi_dst"
      fi
    else
      _wifi_mounted_list="$_wifi_dst"
    fi
  fi
  if [ "$_wifi_any_mounted" -eq 1 ]; then
    boot_log "[BOOT] INFO wifi_sockets_mount status=OK mounted=$_wifi_mounted_list"
  else
    boot_log "[BOOT] WARN wifi_sockets_mount status=MISSING vendor_dst=$_wifi_vendor_dst canonical_dst=$_wifi_dst (continuing boot; rf_collector will use fallback sources until sockets appear)"
  fi

  # 5. /system bind (optional; rf_collector dumpsys fallback needs it)
  if ! is_mounted "$CH/system"; then
    mkdir -p "$CH/system" 2>/dev/null
    mount_with_retry "$CH/system" optional -o bind /system "$CH/system" || true
  fi

  # 6. /apex runtime bind (optional; /system/bin/linker64 resolves via /apex)
  if ! is_mounted "$CH/apex/com.android.runtime"; then
    mkdir -p "$CH/apex/com.android.runtime" 2>/dev/null
    mount_with_retry "$CH/apex/com.android.runtime" optional -o bind /apex/com.android.runtime "$CH/apex/com.android.runtime" || true
  fi

  # 7. Wi-Fi scan helper output (optional; app writes its private dir, chroot reads via bind)
  _wifiscan_pkg="${WIFISCAN_PKG_DIR:-/data/data/com.local.wifiscan}"
  _wifiscan_src="${WIFISCAN_SRC:-$_wifiscan_pkg/files}"
  _wifiscan_dst="${WIFISCAN_DST:-$CH/data/adb/edge-core/wifiscan}"
  if [ -L "$_wifiscan_pkg" ]; then
    boot_log "[BOOT] WARN optional mount refused: wifiscan package dir $_wifiscan_pkg is a symlink"
  elif [ ! -d "$_wifiscan_pkg" ]; then
    : # com.local.wifiscan not installed; skip optional mount cleanly
  elif [ -L "$_wifiscan_src" ]; then
    boot_log "[BOOT] WARN optional mount refused: wifiscan source $_wifiscan_src is a symlink"
  elif [ -L "$_wifiscan_dst" ]; then
    boot_log "[BOOT] WARN optional mount refused: wifiscan target $_wifiscan_dst is a symlink"
  elif ! is_mounted "$_wifiscan_dst"; then
    _wifiscan_uid=$(get_uid "$_wifiscan_pkg") || _wifiscan_uid=""
    _wifiscan_gid=$(get_gid "$_wifiscan_pkg") || _wifiscan_gid=""
    if [ -z "$_wifiscan_uid" ] || [ -z "$_wifiscan_gid" ]; then
      boot_log "[BOOT] WARN optional mount refused: failed to stat uid/gid for wifiscan package dir $_wifiscan_pkg"
    elif [ "$_wifiscan_uid" -eq 0 ]; then
      boot_log "[BOOT] WARN optional mount refused: wifiscan package dir $_wifiscan_pkg is owned by uid 0"
    else
      _wifiscan_src_ok=1
      if [ ! -e "$_wifiscan_src" ]; then
        _prep_mkdir_err=$(mkdir "$_wifiscan_src" 2>&1)
        _prep_mkdir_rc=$?
        if [ "$_prep_mkdir_rc" -ne 0 ]; then
          _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
          boot_log "[BOOT] WARN optional mount degraded: failed to create $_wifiscan_src (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
          _wifiscan_src_ok=0
        else
          _wifiscan_err=$(chown -h "$_wifiscan_uid:$_wifiscan_gid" "$_wifiscan_src" 2>&1)
          _wifiscan_rc=$?
          if [ "$_wifiscan_rc" -ne 0 ]; then
            _wifiscan_err=$(printf '%s' "$_wifiscan_err" | tr '\r\n' '  ')
            boot_log "[BOOT] WARN optional mount degraded: failed to chown $_wifiscan_src (rc=$_wifiscan_rc: ${_wifiscan_err:-no stderr})"
            _wifiscan_src_ok=0
          else
            _wifiscan_err=$(chmod 755 "$_wifiscan_src" 2>&1)
            _wifiscan_rc=$?
            if [ "$_wifiscan_rc" -ne 0 ]; then
              _wifiscan_err=$(printf '%s' "$_wifiscan_err" | tr '\r\n' '  ')
              boot_log "[BOOT] WARN optional mount degraded: failed to chmod $_wifiscan_src (rc=$_wifiscan_rc: ${_wifiscan_err:-no stderr})"
              _wifiscan_src_ok=0
            fi
          fi
        fi
      elif [ -d "$_wifiscan_src" ]; then
        _wifiscan_src_uid=$(get_uid "$_wifiscan_src") || _wifiscan_src_uid=""
        if [ -z "$_wifiscan_src_uid" ]; then
          boot_log "[BOOT] WARN optional mount refused: failed to stat uid for wifiscan source $_wifiscan_src"
          _wifiscan_src_ok=0
        elif [ "$_wifiscan_src_uid" != "$_wifiscan_uid" ]; then
          _wifiscan_err=$(chown -h "$_wifiscan_uid:$_wifiscan_gid" "$_wifiscan_src" 2>&1)
          _wifiscan_rc=$?
          if [ "$_wifiscan_rc" -ne 0 ]; then
            _wifiscan_err=$(printf '%s' "$_wifiscan_err" | tr '\r\n' '  ')
            boot_log "[BOOT] WARN optional mount degraded: failed to repair ownership on $_wifiscan_src (rc=$_wifiscan_rc: ${_wifiscan_err:-no stderr})"
            _wifiscan_src_ok=0
          fi
        fi
      else
        boot_log "[BOOT] WARN optional mount refused: wifiscan source $_wifiscan_src is not a directory"
        _wifiscan_src_ok=0
      fi

      if [ "$_wifiscan_src_ok" -eq 1 ]; then
        _prep_mkdir_err=$(mkdir -p "$_wifiscan_dst" 2>&1)
        _prep_mkdir_rc=$?
        if [ "$_prep_mkdir_rc" -ne 0 ]; then
          _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
          boot_log "[BOOT] WARN optional mount degraded: failed to create $_wifiscan_dst (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
        else
          mount_with_retry "$_wifiscan_dst" optional -o bind "$_wifiscan_src" "$_wifiscan_dst" || true
        fi
      fi
    fi
  fi

  # 8. Restricted sysfs subpath bind-mounts (optional; exposes only required
  # power_supply, cpufreq, devfreq, thermal, zram0, and lcd-backlight nodes
  # while keeping unrelated kernel sysfs nodes hidden from chroot processes).
  if [ -L "$CH/sys" ]; then
    boot_log "[BOOT] WARN optional mount refused: sysfs target $CH/sys is a symlink"
  else
    _sys_root="${SYSFS_SRC_ROOT:-/sys}"
    _bat_src="${BATTERY_SYSFS_SRC:-$_sys_root/class/power_supply/battery}"
    _bat_dst="${BATTERY_SYSFS_DST:-$CH/sys/class/power_supply/battery}"
    _usb_src="${USB_SYSFS_SRC:-$_sys_root/class/power_supply/usb}"
    _usb_dst="${USB_SYSFS_DST:-$CH/sys/class/power_supply/usb}"

    # 8a. Power supply: battery and usb
    _bind_mount_sysfs_subpath "battery" "$_bat_src" "$_bat_dst"
    _bind_mount_sysfs_subpath "usb" "$_usb_src" "$_usb_dst"

    # 8b. CPU frequency scaling (per-CPU cpufreq directories)
    for _cpu_cf in "$_sys_root"/devices/system/cpu/cpu*/cpufreq; do
      [ -e "$_cpu_cf" ] || [ -L "$_cpu_cf" ] || continue
      _cpu_name=$(basename "$(dirname "$_cpu_cf")")
      _bind_mount_sysfs_subpath "cpufreq($_cpu_name)" "$_cpu_cf" "$CH/sys/devices/system/cpu/$_cpu_name/cpufreq"
    done

    # 8c. GPU / bus devfreq devices (resolve each /sys/class/devfreq/* entry)
    for _df_entry in "$_sys_root"/class/devfreq/*; do
      [ -e "$_df_entry" ] || [ -L "$_df_entry" ] || continue
      _df_name=$(basename "$_df_entry")
      _bind_mount_sysfs_subpath "devfreq($_df_name)" "$_df_entry" "$CH/sys/class/devfreq/$_df_name"
    done

    # 8d. Thermal zones (resolve each /sys/class/thermal/thermal_zone* entry)
    for _tz_entry in "$_sys_root"/class/thermal/thermal_zone*; do
      [ -e "$_tz_entry" ] || [ -L "$_tz_entry" ] || continue
      _tz_name=$(basename "$_tz_entry")
      _bind_mount_sysfs_subpath "thermal($_tz_name)" "$_tz_entry" "$CH/sys/class/thermal/$_tz_name"
    done

    # 8e. zRAM block stats
    _bind_mount_sysfs_subpath "zram0" "$_sys_root/block/zram0" "$CH/sys/block/zram0"

    # 8f. Display backlight control
    _bind_mount_sysfs_subpath "lcd-backlight" "$_sys_root/class/leds/lcd-backlight" "$CH/sys/class/leds/lcd-backlight"
  fi

  # 9. Dedicated USB pull auth token directory bind mount (optional, read-only in chroot)
  mount_usb_pull_auth_ro "${BOOT_HEALTH_EXPECTED_UID:-0}" || true

  # 10. Host power-governor shared shed-state directory bind mount (optional, read-only in chroot)
  mount_power_state_ro "${POWER_GOVERNOR_EXPECTED_UID:-0}" || true

  MOUNT_ERR=""
  return 0
}

# --- one-shot boot-time BCB hygiene (runs asynchronously after sys.boot_completed=1) ---
run_bcb_hygiene_once() {
  if ! verify_trusted_script "$BCB_HELPER" "$BCB_EXPECTED_UID"; then
    boot_log "[BOOT] REFUSED bcb_hygiene.sh: $TRUST_ERR"
    return 1
  fi
  _sh="${BCB_SHELL:-/system/bin/sh}"
  if [ ! -x "$_sh" ]; then
    _sh="sh"
  fi
  "$_sh" "$BCB_HELPER"
  _rc=$?
  if [ "$_rc" -ne 0 ]; then
    boot_log "[BOOT] bcb_hygiene.sh exited with rc=$_rc"
  fi
  return "$_rc"
}

# --- host-side battery power governor (trust-gated, rotated log, /dev/kmsg refusal) ---
launch_power_governor() {
  _lpg_uid="${1:-${POWER_GOVERNOR_EXPECTED_UID:-0}}"
  _lpg_edge="${EDGE_CORE_DIR:-/data/adb/edge-core}"
  _lpg_script="${POWER_GOVERNOR_SCRIPT:-$_lpg_edge/power-governor.sh}"
  _lpg_log="${POWER_GOVERNOR_LOG:-$_lpg_edge/power-governor.log}"
  _lpg_state="${POWER_STATE_DIR:-$_lpg_edge/power-state}"

  if ! verify_trusted_script "$_lpg_script" "$_lpg_uid"; then
    boot_log "[BOOT] REFUSED power-governor.sh: $TRUST_ERR"
    return 1
  fi

  if ! verify_trusted_log "$_lpg_log" "$_lpg_uid"; then
    boot_log "[BOOT] REFUSED power-governor.sh log: $TRUST_ERR"
    return 1
  fi

  rotate_log "$_lpg_log" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS"

  if pgrep -f "$_lpg_script" >/dev/null 2>&1; then
    return 0
  fi

  _lpg_sh="${POWER_GOVERNOR_SHELL:-/system/bin/sh}"
  if [ ! -x "$_lpg_sh" ]; then
    _lpg_sh="sh"
  fi

  if [ ! -e "$_lpg_log" ]; then
    ( umask 077 && : >> "$_lpg_log" ) 2>/dev/null || {
      boot_log "[BOOT] REFUSED power-governor.sh: failed to create log $_lpg_log"
      return 1
    }
  fi

  EDGE_CORE_DIR="$_lpg_edge" \
    POWER_STATE_DIR="$_lpg_state" \
    LOG="$_lpg_log" \
    CH="$CH" \
    KMSG="$KMSG" \
    EXPECTED_UID="$_lpg_uid" \
    LOG_MAX_BYTES="$LOG_MAX_BYTES" \
    LOG_MAX_BACKUPS="$LOG_MAX_BACKUPS" \
    setsid "$_lpg_sh" "$_lpg_script" >> "$_lpg_log" 2>&1 </dev/null &
  boot_log "[BOOT] power-governor.sh launched ($_lpg_script)"
  return 0
}

stop_chroot_daemons() {
  # Stop deck_supervisor.py first so it cannot respawn deck_server.py mid-teardown.
  pkill -f "/usr/bin/python3 -u /root/deck/deck_supervisor.py" >/dev/null 2>&1 || true
  pkill -f "/usr/bin/python3 -u /root/deck/deck_server.py" >/dev/null 2>&1 || true
  pkill -f "sshd -p 2222" >/dev/null 2>&1 || true
}

# Read a single-line sysfs attribute without following symlinks on the leaf file.
_read_sysfs_attr() {
  _rsa_path="$1"
  if [ -L "$_rsa_path" ] || [ ! -f "$_rsa_path" ] || [ ! -r "$_rsa_path" ]; then
    printf 'unknown\n'
    return 1
  fi
  _rsa_val=""
  if ! IFS= read -r _rsa_val < "$_rsa_path" 2>/dev/null; then
    if [ -z "$_rsa_val" ]; then
      printf 'unknown\n'
      return 1
    fi
  fi
  _rsa_val=$(printf '%s' "$_rsa_val" | tr -d '\r\n' | sed 's/^[ 	]*//;s/[ 	]*$//')
  if [ -z "$_rsa_val" ]; then
    printf 'unknown\n'
    return 1
  fi
  printf '%s\n' "$_rsa_val"
  return 0
}

# Respect PMIC USB input current auto-negotiation by default; only write
# input_current_max when USB_INPUT_CURRENT_MAX_UA is explicitly set and passes
# input validation, symlink, online-state, and charger-type safety checks.
configure_usb_input_current() {
  _cui_src="${USB_SYSFS_SRC:-/sys/class/power_supply/usb}"
  _cui_req="${USB_INPUT_CURRENT_MAX_UA:-}"
  _cui_type_file="${_cui_src}/type"
  _cui_online_file="${_cui_src}/online"
  _cui_limit_file="${_cui_src}/input_current_max"

  if [ -z "$_cui_req" ]; then
    if [ ! -d "$_cui_src" ]; then
      boot_log "[BOOT] WARN usb input_current_max: sysfs dir $_cui_src missing; respecting PMIC auto-negotiation"
      return 0
    fi
    _cui_type=$(_read_sysfs_attr "$_cui_type_file") || _cui_type="unknown"
    _cui_online=$(_read_sysfs_attr "$_cui_online_file") || _cui_online="unknown"
    _cui_cur=$(_read_sysfs_attr "$_cui_limit_file") || _cui_cur="unknown"
    boot_log "[BOOT] usb input_current_max: PMIC auto-negotiation active (no override; type=${_cui_type} online=${_cui_online} input_current_max=${_cui_cur})"
    return 0
  fi

  case "$_cui_req" in
    ''|*[!0-9]*|0*)
      boot_log "[BOOT] REFUSED usb input_current_max override: invalid value '${_cui_req}' (expected positive integer uA)"
      return 1
      ;;
    ????????*)
      boot_log "[BOOT] REFUSED usb input_current_max override: value '${_cui_req}' exceeds maximum 3000000uA"
      return 1
      ;;
  esac

  if [ "$_cui_req" -gt 3000000 ]; then
    boot_log "[BOOT] REFUSED usb input_current_max override: value '${_cui_req}' exceeds maximum 3000000uA"
    return 1
  fi

  if [ -L "$_cui_limit_file" ]; then
    boot_log "[BOOT] REFUSED usb input_current_max override: target $_cui_limit_file is a symlink"
    return 1
  fi

  if [ ! -d "$_cui_src" ] || [ ! -f "$_cui_limit_file" ]; then
    boot_log "[BOOT] WARN usb input_current_max override=${_cui_req}uA skipped: $_cui_limit_file missing"
    return 1
  fi

  _cui_online=$(_read_sysfs_attr "$_cui_online_file") || _cui_online="unknown"
  _cui_type=$(_read_sysfs_attr "$_cui_type_file") || _cui_type="unknown"

  if [ "$_cui_online" != "1" ]; then
    if [ "$_cui_online" = "0" ]; then
      boot_log "[BOOT] SKIPPED usb input_current_max override=${_cui_req}uA: usb offline (online=0 type=${_cui_type})"
      return 0
    fi
    boot_log "[BOOT] WARN usb input_current_max override=${_cui_req}uA skipped: usb online state unreadable or inactive (online=${_cui_online} type=${_cui_type})"
    return 1
  fi

  if [ "$_cui_req" -gt 500000 ]; then
    case "$_cui_type" in
      USB_DCP|USB_CDP|USB_HVDCP|USB_HVDCP_3|USB_PD)
        ;;
      *)
        boot_log "[BOOT] REFUSED usb input_current_max override=${_cui_req}uA: unsafe for usb type=${_cui_type} (max 500000uA unless USB_DCP/USB_CDP/USB_HVDCP/USB_HVDCP_3/USB_PD)"
        return 1
        ;;
    esac
  fi

  _cui_write_err=$( (printf '%s\n' "$_cui_req" > "$_cui_limit_file") 2>&1 )
  _cui_write_rc=$?
  if [ "$_cui_write_rc" -ne 0 ]; then
    _cui_write_err=$(printf '%s' "$_cui_write_err" | tr '\r\n' '  ')
    boot_log "[BOOT] WARN usb input_current_max override=${_cui_req}uA failed (rc=${_cui_write_rc}: ${_cui_write_err:-no stderr})"
    return 1
  fi

  boot_log "[BOOT] usb input_current_max override applied: ${_cui_req}uA (type=${_cui_type} online=${_cui_online})"
  return 0
}

main_loop() {
  export PATH=/system/bin:$PATH

  boot_log "[BOOT] 99-deck.sh starting"
  configure_usb_input_current || true
  harvest_pstore || true
  if ! prep; then
    _ml_prep_err="${MOUNT_ERR:-${TRUST_ERR:-unknown prep error}}"
    boot_log "[BOOT] REFUSED prep: $_ml_prep_err"
  fi
  check_pil_guard_status 0

  # Run BCB inspection/clearing once per boot in the background so waiting for
  # sys.boot_completed=1 never delays chroot mounts, deck_supervisor.py, or sshd.
  run_bcb_hygiene_once >/dev/null </dev/null &

  # Start host-side battery power governor (trust-gated; continues working even if chroot fails).
  launch_power_governor "${POWER_GOVERNOR_EXPECTED_UID:-0}" || true

  sync 2>/dev/null || true

  # --- supervise the deck supervisor ---
  _ml_loop_int="${LOOP_INTERVAL:-20}"
  case "$_ml_loop_int" in
    ''|*[!0-9]*|0) _ml_loop_int=20 ;;
  esac

  _ml_base="${BOOT_BACKOFF_BASE:-$_ml_loop_int}"
  case "$_ml_base" in
    ''|*[!0-9]*|0) _ml_base="$_ml_loop_int" ;;
  esac

  _ml_max="${BOOT_BACKOFF_MAX:-300}"
  case "$_ml_max" in
    ''|*[!0-9]*|0) _ml_max=300 ;;
  esac
  if [ "$_ml_base" -gt "$_ml_max" ]; then
    _ml_base="$_ml_max"
  fi

  _ml_degraded="${BOOT_DEGRADED_THRESHOLD:-3}"
  case "$_ml_degraded" in
    ''|*[!0-9]*|0) _ml_degraded=3 ;;
  esac

  _ml_hung="${BOOT_HUNG_THRESHOLD:-6}"
  case "$_ml_hung" in
    ''|*[!0-9]*|0) _ml_hung=6 ;;
  esac

  _ml_verify_delay="${BOOT_DAEMON_VERIFY_DELAY:-1}"
  case "$_ml_verify_delay" in
    ''|*[!0-9]*) _ml_verify_delay=1 ;;
  esac

  _ml_fail_chroot=0
  _ml_fail_prep=0
  _ml_fail_watchdog=0
  _ml_fail_sshd=0
  _ml_fail_total=0
  _ml_wd_was_up=0
  _ml_sshd_was_up=0
  _ml_req_refused=0
  _ml_delay="$_ml_base"
  _ml_status="STARTING"
  _ml_last_phase=""

  _ml_loops=0
  while true; do
    if [ "${BOOT_MAX_LOOPS:-0}" -gt 0 ] && [ "$_ml_loops" -ge "$BOOT_MAX_LOOPS" ]; then
      break
    fi
    _ml_loops=$((_ml_loops + 1))

    _ml_cycle_failed=0
    _ml_cycle_phase=""
    _ml_cycle_err=""

    if ! verify_chroot_paths "$CH" 0; then
      _ml_fail_chroot=$((_ml_fail_chroot + 1))
      _ml_cycle_failed=1
      _ml_cycle_phase="stage1_chroot"
      _ml_cycle_err="${TRUST_ERR:-untrusted chroot paths}"
      if [ "$_ml_fail_chroot" -eq 1 ]; then
        boot_log "[BOOT] REFUSED chroot: $_ml_cycle_err"
      fi
    else
      _ml_fail_chroot=0

      if prepare_host_log; then
        rotate_log "$HOST_LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS"
      fi

      if ! prep; then
        _ml_fail_prep=$((_ml_fail_prep + 1))
        _ml_cycle_failed=1
        _ml_cycle_phase="stage1_prep"
        _ml_cycle_err="${MOUNT_ERR:-${TRUST_ERR:-unknown prep error}}"
        if [ "$_ml_fail_prep" -eq 1 ]; then
          boot_log "[BOOT] REFUSED chroot launch (prep failed): $_ml_cycle_err"
        fi
      else
        _ml_fail_prep=0

        _ml_restart_req="$DECK_DIR/restart_chroot.req"
        if [ -e "$_ml_restart_req" ] || [ -L "$_ml_restart_req" ]; then
          if verify_trusted_script "$_ml_restart_req" 0; then
            _ml_req_refused=0
            if rm -f "$_ml_restart_req" 2>/dev/null && [ ! -e "$_ml_restart_req" ] && [ ! -L "$_ml_restart_req" ]; then
              boot_log "[BOOT] restart_chroot requested; restarting chroot daemons and sshd"
              stop_chroot_daemons
              if [ "$_ml_verify_delay" -gt 0 ]; then
                sleep "$_ml_verify_delay"
              fi
              _ml_wd_was_up=0
              _ml_sshd_was_up=0
            else
              boot_log "[BOOT] ERROR failed to remove $_ml_restart_req; skipping restart_chroot"
            fi
          else
            if [ "$_ml_req_refused" -eq 0 ]; then
              boot_log "[BOOT] REFUSED restart_chroot request: ${TRUST_ERR:-untrusted request file}"
              _ml_req_refused=1
            fi
          fi
        else
          _ml_req_refused=0
        fi

        _ml_wd_err=""
        if ! pgrep -f "/usr/bin/python3 -u /root/deck/deck_supervisor.py" >/dev/null 2>&1; then
          if verify_trusted_script "$DECK_DIR/deck_supervisor.py" 0; then
            if prepare_host_log; then
              if [ ! -e "$HOST_LOG" ]; then
                ( umask 077 && : >> "$HOST_LOG" )
              fi
              chroot "$CH" /bin/sh -c "export PATH=/usr/bin:/bin:/usr/sbin:/sbin DECK_BIND_HOST=127.0.0.1; setsid /usr/bin/python3 -u /root/deck/deck_supervisor.py >> $CHROOT_LOG 2>&1 </dev/null &"
            else
              boot_log "[BOOT] WARNING: host log untrusted ($TRUST_ERR); launching deck_supervisor.py without log file"
              chroot "$CH" /bin/sh -c 'export PATH=/usr/bin:/bin:/usr/sbin:/sbin DECK_BIND_HOST=127.0.0.1; setsid /usr/bin/python3 -u /root/deck/deck_supervisor.py >/dev/null 2>&1 </dev/null &'
            fi
            _ml_wd_rc=$?
            if [ "$_ml_wd_rc" -ne 0 ]; then
              _ml_wd_err="deck_supervisor.py launch failed (rc=$_ml_wd_rc)"
            else
              if [ "$_ml_verify_delay" -gt 0 ]; then
                sleep "$_ml_verify_delay"
              fi
              if ! pgrep -f "/usr/bin/python3 -u /root/deck/deck_supervisor.py" >/dev/null 2>&1; then
                _ml_wd_err="deck_supervisor.py exited immediately after launch"
              else
                boot_log "[BOOT] deck supervisor (re)launched"
                sync 2>/dev/null || true
                if [ "$_ml_wd_was_up" -ne 0 ]; then
                  _ml_wd_err="deck_supervisor.py crashed between ticks and was relaunched"
                else
                  _ml_wd_was_up=1
                fi
              fi
            fi
          else
            _ml_wd_err="REFUSED deck_supervisor.py: ${TRUST_ERR:-untrusted script}"
            if [ "$_ml_fail_watchdog" -eq 0 ]; then
              boot_log "[BOOT] $_ml_wd_err"
            fi
          fi
        else
          _ml_wd_was_up=1
        fi

        if [ -n "$_ml_wd_err" ]; then
          _ml_fail_watchdog=$((_ml_fail_watchdog + 1))
          _ml_cycle_failed=1
          _ml_cycle_phase="stage1_watchdog"
          _ml_cycle_err="$_ml_wd_err"
          if [ "$_ml_fail_watchdog" -eq 1 ]; then
            boot_log "[BOOT] ERROR $_ml_wd_err"
          fi
        else
          _ml_fail_watchdog=0
        fi

        # chroot sshd keepalive
        _ml_sshd_err=""
        if ! pgrep -f "sshd -p 2222" >/dev/null 2>&1; then
          if prepare_host_log; then
            if [ ! -e "$HOST_LOG" ]; then
              ( umask 077 && : >> "$HOST_LOG" )
            fi
            chroot "$CH" /usr/sbin/sshd -p 2222 2>>"$HOST_LOG"
          else
            boot_log "[BOOT] WARNING: host log untrusted ($TRUST_ERR); launching sshd without log file"
            chroot "$CH" /usr/sbin/sshd -p 2222 2>/dev/null
          fi
          _ml_sshd_rc=$?
          if [ "$_ml_sshd_rc" -ne 0 ]; then
            _ml_sshd_err="sshd launch failed (rc=$_ml_sshd_rc)"
          else
            if [ "$_ml_verify_delay" -gt 0 ]; then
              sleep "$_ml_verify_delay"
            fi
            if ! pgrep -f "sshd -p 2222" >/dev/null 2>&1; then
              _ml_sshd_err="sshd exited immediately after launch"
            else
              boot_log "[BOOT] sshd (re)launched"
              sync 2>/dev/null || true
              if [ "$_ml_sshd_was_up" -ne 0 ]; then
                _ml_sshd_err="sshd crashed between ticks and was relaunched"
              else
                _ml_sshd_was_up=1
              fi
            fi
          fi
        else
          _ml_sshd_was_up=1
        fi

        if [ -n "$_ml_sshd_err" ]; then
          _ml_fail_sshd=$((_ml_fail_sshd + 1))
          _ml_cycle_failed=1
          if [ -n "$_ml_cycle_phase" ]; then
            _ml_cycle_phase="stage1_daemons"
            _ml_cycle_err="$_ml_cycle_err; $_ml_sshd_err"
          else
            _ml_cycle_phase="stage1_sshd"
            _ml_cycle_err="$_ml_sshd_err"
          fi
          if [ "$_ml_fail_sshd" -eq 1 ]; then
            boot_log "[BOOT] ERROR $_ml_sshd_err"
          fi
        else
          _ml_fail_sshd=0
        fi
      fi
    fi

    if [ "$_ml_cycle_failed" -ne 0 ]; then
      _ml_fail_total=$((_ml_fail_total + 1))
      if [ "$_ml_fail_total" -ge "$_ml_hung" ]; then
        _ml_next_status="HUNG"
      elif [ "$_ml_fail_total" -ge "$_ml_degraded" ]; then
        _ml_next_status="DEGRADED"
      else
        _ml_next_status="RETRYING"
      fi

      if [ "$_ml_next_status" != "$_ml_status" ] || [ "$_ml_cycle_phase" != "$_ml_last_phase" ]; then
        boot_log "[BOOT] health ${_ml_status}->${_ml_next_status} phase=${_ml_cycle_phase} failures=${_ml_fail_total} backoff=${_ml_delay}s reason=${_ml_cycle_err}"
        _ml_status="$_ml_next_status"
        _ml_last_phase="$_ml_cycle_phase"
      fi

      write_boot_health "$_ml_cycle_phase" "$_ml_next_status" "$_ml_fail_total" "$_ml_cycle_err" || true
      sync 2>/dev/null || true
      sleep "$_ml_delay"
      _ml_delay=$((_ml_delay * 2))
      if [ "$_ml_delay" -gt "$_ml_max" ]; then
        _ml_delay="$_ml_max"
      fi
      continue
    fi

    _ml_fail_chroot=0
    _ml_fail_prep=0
    _ml_fail_watchdog=0
    _ml_fail_sshd=0
    _ml_fail_total=0
    _ml_delay="$_ml_base"

    if [ "$_ml_status" != "HEALTHY" ]; then
      boot_log "[BOOT] health ${_ml_status}->HEALTHY phase=stage1_supervise failures=0"
      write_boot_health "stage1_supervise" "HEALTHY" 0 "none" || true
      _ml_status="HEALTHY"
      _ml_last_phase="stage1_supervise"
    fi

    sleep "$_ml_loop_int"
  done
}

if [ "${DECK_BOOT_LIB_ONLY:-0}" != "1" ]; then
  main_loop
fi