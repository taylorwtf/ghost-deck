#!/system/bin/sh
# power-governor.sh - host-side graceful battery load shedding for ghost-deck.
# Runs on the Android host so UI brownout protection works even when the chroot
# is degraded or unavailable. Coordinates with chroot supervisors
# (deck_supervisor.py and deck_watchdog.sh) via trusted flags in the read-only
# bind-mounted power-state directory ($POWER_STATE_DIR).
# Tiers (capacity %): <15 shed UI, <8 shed non-critical daemons, >=22 restore.

CH="${CH:-/data/local/linux}"
BATTERY_SYSFS_DIR="${BATTERY_SYSFS_DIR:-/sys/class/power_supply/battery}"
PKG="${PKG:-com.local.deckkiosk}"
EDGE_CORE_DIR="${EDGE_CORE_DIR:-/data/adb/edge-core}"
POWER_STATE_DIR="${POWER_STATE_DIR:-$EDGE_CORE_DIR/power-state}"
LOG="${LOG:-$EDGE_CORE_DIR/power-governor.log}"
KMSG="${KMSG:-/dev/kmsg}"
LOG_MAX_BYTES="${LOG_MAX_BYTES:-2097152}"
LOG_MAX_BACKUPS="${LOG_MAX_BACKUPS:-3}"
LOG_ROTATE_LOCK_STALE_SECS="${LOG_ROTATE_LOCK_STALE_SECS:-30}"
LOG_ROTATE_LOCK_WAIT_SECS="${LOG_ROTATE_LOCK_WAIT_SECS:-5}"
EXPECTED_UID="${EXPECTED_UID:-0}"
POLL_INTERVAL="${POLL_INTERVAL:-60}"
GOVERNOR_MAX_LOOPS="${GOVERNOR_MAX_LOOPS:-0}"
SHED_UI_PCT="${SHED_UI_PCT:-15}"
SHED_DAEMONS_PCT="${SHED_DAEMONS_PCT:-8}"
RESTORE_PCT="${RESTORE_PCT:-22}"
SHED_DAEMONS="${SHED_DAEMONS:-lte_decode.py modem_log.py gnss_log.py talk_ptt.py}"
KEYCODE_SLEEP="${KEYCODE_SLEEP:-223}"
TRUST_ERR=""

shed_ui=0
shed_daemons=0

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

get_mode() {
  _path="$1"
  _out=$(stat -c '%a' "$_path" 2>/dev/null) || _out=$(stat -f '%Lp' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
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

verify_trusted_dir() {
  _dir="$1"
  _expected_uid="${2:-$EXPECTED_UID}"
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
  _expected_uid="${2:-$EXPECTED_UID}"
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
  _expected_uid="${2:-$EXPECTED_UID}"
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

verify_chroot_paths() {
  _ch="${1:-$CH}"
  _expected_uid="${2:-$EXPECTED_UID}"
  verify_trusted_dir "$_ch" "$_expected_uid" || return 1
  verify_trusted_dir "$_ch/root" "$_expected_uid" || return 1
  verify_trusted_dir "$_ch/root/deck" "$_expected_uid" || return 1
  return 0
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

# Log a message to $LOG after verifying directory & log trust and rotating above LOG_MAX_BYTES.
# Pass "1" as second arg to also mirror critical transitions to /dev/kmsg.
# Falls back to /dev/kmsg + stderr whenever $LOG or its parent dir is untrusted.
gov_log() {
  _gl_msg="$1"
  _gl_mirror="${2:-0}"
  _gl_saved_err="${TRUST_ERR:-}"

  if [ "$_gl_mirror" = "1" ]; then
    kmsg_log "[PWR] $_gl_msg"
  fi

  _gl_dir=$(dirname "$LOG")
  if [ ! -e "$_gl_dir" ] && [ ! -L "$_gl_dir" ]; then
    ( umask 077 && mkdir -p "$_gl_dir" && chmod 700 "$_gl_dir" ) 2>/dev/null || true
  fi

  if verify_trusted_dir "$_gl_dir" "$EXPECTED_UID" && verify_trusted_log "$LOG" "$EXPECTED_UID"; then
    rotate_log "$LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS"
    _gl_ts=$(date '+%F %T' 2>/dev/null || echo "1970-01-01 00:00:00")
    if ! ( umask 077 && printf '%s %s\n' "$_gl_ts" "$_gl_msg" >> "$LOG" ) 2>/dev/null; then
      if [ "$_gl_mirror" != "1" ]; then
        kmsg_log "[PWR] $_gl_msg"
      fi
      printf '[PWR] %s\n' "$_gl_msg" >&2
    fi
  else
    kmsg_log "[PWR] REFUSED log ($LOG): $TRUST_ERR"
    if [ "$_gl_mirror" != "1" ]; then
      kmsg_log "[PWR] $_gl_msg"
    fi
    printf '[PWR] %s\n' "$_gl_msg" >&2
  fi

  TRUST_ERR="$_gl_saved_err"
}

ensure_power_state_dir() {
  if [ -L "$POWER_STATE_DIR" ]; then
    TRUST_ERR="directory $POWER_STATE_DIR is a symlink"
    return 1
  fi
  if [ ! -e "$POWER_STATE_DIR" ]; then
    _eps_parent=$(dirname "$POWER_STATE_DIR")
    if [ -L "$_eps_parent" ]; then
      TRUST_ERR="parent directory $_eps_parent is a symlink"
      return 1
    fi
    ( umask 077 && mkdir -p "$POWER_STATE_DIR" && chmod 700 "$POWER_STATE_DIR" ) 2>/dev/null || true
  fi
  verify_trusted_dir "$POWER_STATE_DIR" "$EXPECTED_UID"
}

# Atomically write a trusted shed flag file with umask 077 (mode 0600).
write_shed_flag() {
  _wsf_name="$1"
  _wsf_cap="${2:-unknown}"

  if ! ensure_power_state_dir; then
    gov_log "REFUSED write_shed_flag($_wsf_name): $TRUST_ERR" 1
    return 1
  fi

  _wsf_path="$POWER_STATE_DIR/$_wsf_name"
  if [ -L "$_wsf_path" ]; then
    TRUST_ERR="flag $_wsf_path is a symlink"
    gov_log "REFUSED write_shed_flag($_wsf_name): $TRUST_ERR" 1
    return 1
  fi
  if [ -e "$_wsf_path" ] && ! verify_trusted_log "$_wsf_path" "$EXPECTED_UID"; then
    gov_log "REFUSED write_shed_flag($_wsf_name): $TRUST_ERR" 1
    return 1
  fi

  _wsf_tmp="${_wsf_path}.tmp.$$"
  if [ -L "$_wsf_tmp" ]; then
    TRUST_ERR="temp flag $_wsf_tmp is a symlink"
    gov_log "REFUSED write_shed_flag($_wsf_name): $TRUST_ERR" 1
    return 1
  fi
  rm -f "$_wsf_tmp" 2>/dev/null || true

  _wsf_ts=$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "1970-01-01T00:00:00Z")
  if ! ( umask 077 && printf 'cap=%s\nupdated_utc=%s\n' "$_wsf_cap" "$_wsf_ts" > "$_wsf_tmp" ) 2>/dev/null; then
    rm -f "$_wsf_tmp" 2>/dev/null || true
    gov_log "ERROR failed to write temp shed flag $_wsf_tmp" 1
    return 1
  fi
  chmod 600 "$_wsf_tmp" 2>/dev/null || true

  if [ -L "$_wsf_path" ]; then
    rm -f "$_wsf_tmp" 2>/dev/null || true
    TRUST_ERR="flag $_wsf_path became a symlink"
    gov_log "REFUSED write_shed_flag($_wsf_name): $TRUST_ERR" 1
    return 1
  fi

  if ! mv -f "$_wsf_tmp" "$_wsf_path" 2>/dev/null; then
    rm -f "$_wsf_tmp" 2>/dev/null || true
    gov_log "ERROR failed to install shed flag $_wsf_path" 1
    return 1
  fi

  sync 2>/dev/null || true
  return 0
}

remove_shed_flag() {
  _rsf_name="$1"
  if [ ! -e "$POWER_STATE_DIR" ] && [ ! -L "$POWER_STATE_DIR" ]; then
    return 0
  fi
  if ! verify_trusted_dir "$POWER_STATE_DIR" "$EXPECTED_UID"; then
    gov_log "REFUSED remove_shed_flag($_rsf_name): $TRUST_ERR" 1
    return 1
  fi
  _rsf_path="$POWER_STATE_DIR/$_rsf_name"
  if [ -L "$_rsf_path" ]; then
    gov_log "REFUSED remove_shed_flag($_rsf_name): flag $_rsf_path is a symlink" 1
    return 1
  fi
  if [ -e "$_rsf_path" ]; then
    if [ ! -f "$_rsf_path" ]; then
      gov_log "REFUSED remove_shed_flag($_rsf_name): flag $_rsf_path is not a regular file" 1
      return 1
    fi
    rm -f "$_rsf_path" 2>/dev/null || return 1
    sync 2>/dev/null || true
  fi
  return 0
}

has_trusted_shed_flag() {
  _htf_name="$1"
  if [ ! -e "$POWER_STATE_DIR" ] && [ ! -L "$POWER_STATE_DIR" ]; then
    return 1
  fi
  if ! verify_trusted_dir "$POWER_STATE_DIR" "$EXPECTED_UID"; then
    gov_log "REFUSED power-state dir ($POWER_STATE_DIR): $TRUST_ERR" 1
    return 1
  fi
  _htf_path="$POWER_STATE_DIR/$_htf_name"
  if [ ! -e "$_htf_path" ] && [ ! -L "$_htf_path" ]; then
    return 1
  fi
  if verify_trusted_script "$_htf_path" "$EXPECTED_UID"; then
    return 0
  fi
  gov_log "REFUSED shed flag ($_htf_path): $TRUST_ERR" 1
  return 1
}

# Reconcile on-disk shed flags from a prior boot into in-memory state so stale
# flags are properly cleared once battery capacity reaches RESTORE_PCT.
reconcile_startup_flags() {
  shed_ui=0
  shed_daemons=0
  if has_trusted_shed_flag "shed_ui"; then
    shed_ui=1
  fi
  if has_trusted_shed_flag "shed_daemons"; then
    shed_daemons=1
  fi
  if [ "$shed_ui" -eq 1 ] || [ "$shed_daemons" -eq 1 ]; then
    gov_log "startup reconcile: synced on-disk flags shed_ui=$shed_ui shed_daemons=$shed_daemons" 1
  fi
}

read_battery_capacity() {
  _rbc_file="$BATTERY_SYSFS_DIR/capacity"
  if [ -L "$_rbc_file" ] || [ ! -r "$_rbc_file" ]; then
    return 1
  fi
  _rbc_cap=""
  IFS= read -r _rbc_cap < "$_rbc_file" 2>/dev/null || [ -n "$_rbc_cap" ] || return 1
  _rbc_cap=$(printf '%s' "$_rbc_cap" | tr -d ' \t\r\n')
  case "$_rbc_cap" in
    ''|*[!0-9]*) return 1 ;;
  esac
  if [ "$_rbc_cap" -gt 100 ]; then
    return 1
  fi
  printf '%s\n' "$_rbc_cap"
  return 0
}

cycle_shed_daemons() {
  if ! verify_chroot_paths "$CH" "$EXPECTED_UID"; then
    gov_log "REFUSED chroot for shed_daemons: $TRUST_ERR" 1
    return 1
  fi
  if ! verify_trusted_script "$CH/root/deck/deck_cycle.py" "$EXPECTED_UID"; then
    gov_log "REFUSED deck_cycle.py for shed_daemons: $TRUST_ERR" 1
    return 1
  fi
  for _d in $SHED_DAEMONS; do
    chroot "$CH" /usr/bin/python3 -u /root/deck/deck_cycle.py "/root/deck/$_d" >/dev/null 2>&1 || true
  done
  return 0
}

governor_step() {
  _cap=$(read_battery_capacity) || return 0

  if [ "$_cap" -lt "$SHED_UI_PCT" ] && [ "$shed_ui" -eq 0 ]; then
    write_shed_flag "shed_ui" "$_cap" || true
    gov_log "cap=$_cap shed_ui: sleep screen + force-stop $PKG" 1
    input keyevent "$KEYCODE_SLEEP" >/dev/null 2>&1 || true
    am force-stop "$PKG" >/dev/null 2>&1 || true
    shed_ui=1
  fi

  if [ "$_cap" -lt "$SHED_DAEMONS_PCT" ] && [ "$shed_daemons" -eq 0 ]; then
    write_shed_flag "shed_daemons" "$_cap" || true
    gov_log "cap=$_cap shed_daemons: $SHED_DAEMONS" 1
    cycle_shed_daemons || true
    shed_daemons=1
  fi

  if [ "$_cap" -ge "$RESTORE_PCT" ] && { [ "$shed_ui" -eq 1 ] || [ "$shed_daemons" -eq 1 ]; }; then
    gov_log "cap=$_cap restore: clearing shed flags and relaunching $PKG" 1
    remove_shed_flag "shed_daemons" || true
    remove_shed_flag "shed_ui" || true
    am start -n "$PKG/.MainActivity" --activity-task-on-home >/dev/null 2>&1 || true
    shed_ui=0
    shed_daemons=0
  fi

  return 0
}

main_loop() {
  reconcile_startup_flags
  _loops=0
  while true; do
    if [ "${GOVERNOR_MAX_LOOPS:-0}" -gt 0 ] && [ "$_loops" -ge "$GOVERNOR_MAX_LOOPS" ]; then
      break
    fi
    _loops=$((_loops + 1))
    governor_step
    if [ "${GOVERNOR_MAX_LOOPS:-0}" -gt 0 ] && [ "$_loops" -ge "$GOVERNOR_MAX_LOOPS" ]; then
      break
    fi
    sleep "$POLL_INTERVAL"
  done
}

if [ "${DECK_POWER_GOVERNOR_LIB_ONLY:-0}" != "1" ]; then
  main_loop
fi
