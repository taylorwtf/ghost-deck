#!/bin/sh
# Deck supervisor v3: relaunch any dead daemon within 20s. Own log line, low cost.
# v3: also supervises talk_ptt (push-to-talk) and ble_poll (BLE presence).
DECK="${DECK:-/root/deck}"
LOG_DIR="${LOG_DIR:-$DECK/logs}"
LOG="${LOG:-$LOG_DIR/deck.log}"
KMSG="${KMSG:-/dev/kmsg}"
LOG_MAX_BYTES="${LOG_MAX_BYTES:-2097152}"
LOG_MAX_BACKUPS="${LOG_MAX_BACKUPS:-3}"
LOG_ROTATE_LOCK_STALE_SECS="${LOG_ROTATE_LOCK_STALE_SECS:-30}"
LOG_ROTATE_LOCK_WAIT_SECS="${LOG_ROTATE_LOCK_WAIT_SECS:-5}"
INPUT_DEVICES="${INPUT_DEVICES:-/proc/bus/input/devices}"
INPUT_DEV_DIR="${INPUT_DEV_DIR:-/dev/input}"
FILES="deck_server rf_collector rf_watchdog lte/lte_watch lte_decode usb_pull modem_log gnss_log talk_ptt"
TRUST_ERR=""

# Fail-closed loader for canonical shared POSIX trust library (lib-trust.sh).
_wd_load_trust_lib() {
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
    if [ "${DECK_WATCHDOG_LIB_ONLY:-0}" = "1" ] || [ "${LIB_ONLY:-0}" = "1" ]; then
      _tl_lib_pwd="${PWD:-}"
    fi
    for _tl_try in \
      "${_tl_sdir:+$_tl_sdir/lib-trust.sh}" \
      "${DECK:+$DECK/lib-trust.sh}" \
      "/root/deck/lib-trust.sh" \
      "${REPO_ROOT:+$REPO_ROOT/boot/lib-trust.sh}" \
      "${_tl_sdir:+$(dirname -- "$_tl_sdir")/boot/lib-trust.sh}" \
      "${_tl_pdir:+$(dirname -- "$_tl_pdir")/boot/lib-trust.sh}" \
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

  # shellcheck source=../boot/lib-trust.sh
  . "$_tl_cand"
}

if [ -n "${TRUST_LIB:-}" ] || ! command -v mode_has_group_or_world_write >/dev/null 2>&1 || ! command -v verify_trusted_dir >/dev/null 2>&1 || ! command -v verify_trusted_file >/dev/null 2>&1 || ! command -v verify_trusted_log >/dev/null 2>&1 || ! command -v get_uid >/dev/null 2>&1 || ! command -v get_mode >/dev/null 2>&1; then
  if ! _wd_load_trust_lib "${1:-}"; then
    printf '[SUP] REFUSED: %s\n' "${TRUST_ERR:-trust library unavailable}" >&2
    if [ -n "${KMSG:-}" ] && [ ! -L "$KMSG" ] && [ -w "$KMSG" ] && { [ -c "$KMSG" ] || [ -f "$KMSG" ]; }; then
      printf '[ghost-deck] [SUP] REFUSED: %s\n' "${TRUST_ERR:-trust library unavailable}" >> "$KMSG" 2>/dev/null || true
    fi
    return 1 2>/dev/null || exit 1
  fi
fi

verify_trusted_script() {
  verify_trusted_file "$1" "${2:-0}" "script"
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

prepare_log_dir() {
  _expected_uid="${1:-0}"
  if ! verify_trusted_dir "$DECK" "$_expected_uid"; then
    return 1
  fi
  if [ ! -e "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
    mkdir -p "$LOG_DIR" 2>/dev/null && chmod 700 "$LOG_DIR" 2>/dev/null
  fi
  verify_trusted_dir "$LOG_DIR" "$_expected_uid"
}

log_msg() {
  _msg="$1"
  _expected_uid="${2:-0}"
  if prepare_log_dir "$_expected_uid" && verify_trusted_log "$LOG" "$_expected_uid"; then
    rotate_log "$LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS"
    ( umask 077 && printf '%s\n' "$_msg" >> "$LOG" )
  else
    kmsg_log "$_msg"
    printf '%s\n' "$_msg" >&2
  fi
}

# Validate ble_poll.sh target; refuse legacy /data/local/ble_poll.sh with a migration warning.
check_ble_poll_target() {
  _ble_script="$1"
  _legacy_ble="${2:-/data/local/ble_poll.sh}"
  _expected_uid="${3:-0}"
  TRUST_ERR=""

  if [ ! -e "$_ble_script" ] && [ ! -L "$_ble_script" ]; then
    if [ -e "$_legacy_ble" ] || [ -L "$_legacy_ble" ]; then
      TRUST_ERR="legacy $_legacy_ble detected; migrate to $_ble_script (root:root 0700) — refusing to execute from /data/local"
    else
      TRUST_ERR="script $_ble_script does not exist"
    fi
    return 1
  fi

  verify_trusted_script "$_ble_script" "$_expected_uid"
}

resolve_daemon_script() {
  _entry="$1"
  _base="${2:-$DECK}"
  printf '%s/%s.py\n' "$_base" "$_entry"
}

has_evdev_sensors() {
  _devfile="${1:-$INPUT_DEVICES}"
  _devdir="${2:-$INPUT_DEV_DIR}"
  [ -r "$_devfile" ] || return 1
  [ -n "$_devdir" ] && [ -d "$_devdir" ] || return 1
  _cur=""
  while IFS= read -r _line || [ -n "$_line" ]; do
    case "$_line" in
      "")
        _cur=""
        ;;
      "N: Name="*)
        _cur=$(printf '%s' "${_line#N: Name=}" | tr -d '"' | tr '[:upper:]' '[:lower:]')
        ;;
      "H: Handlers="*)
        if [ -n "$_cur" ]; then
          case "$_cur" in
            *accel*|*gyro*|*light*|*als*|*magn*|*compass*|*prox*|*prs*)
              for _tok in ${_line#H: Handlers=}; do
                case "$_tok" in
                  event*/*)
                    ;;
                  event*)
                    if [ -r "$_devdir/$_tok" ] && [ ! -d "$_devdir/$_tok" ]; then
                      return 0
                    fi
                    ;;
                esac
              done
              ;;
          esac
          _cur=""
        fi
        ;;
    esac
  done < "$_devfile"
  return 1
}

sensor_daemon_enabled() {
  _base="${1:-$DECK}"
  _devfile="${2:-$INPUT_DEVICES}"
  _expected_uid="${3:-0}"
  _devdir="${4:-$INPUT_DEV_DIR}"
  if [ "${DECK_ENABLE_SENSOR_DAEMON:-}" = "1" ]; then
    return 0
  fi
  if [ "${DECK_ENABLE_SENSOR_DAEMON:-}" = "0" ]; then
    return 1
  fi
  if verify_trusted_script "$_base/.enable_sensor_daemon" "$_expected_uid"; then
    return 0
  fi
  has_evdev_sensors "$_devfile" "$_devdir"
}

main_loop() {
  if ! prepare_log_dir; then
    kmsg_log "[SUP] WARNING: log dir $LOG_DIR untrusted: $TRUST_ERR"
    printf '[SUP] WARNING: log dir %s untrusted: %s\n' "$LOG_DIR" "$TRUST_ERR" >&2
  fi

  while true; do
    if prepare_log_dir && verify_trusted_log "$LOG" 0; then
      rotate_log "$LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS"
    fi
    for f in $FILES; do
      _script=$(resolve_daemon_script "$f" "$DECK")
      if ! pgrep -f "$_script" >/dev/null 2>&1; then
        if verify_trusted_script "$_script" 0; then
          if prepare_log_dir && verify_trusted_log "$LOG" 0; then
            ( umask 077 && exec setsid /usr/bin/python3 -u "$_script" >> "$LOG" 2>&1 </dev/null ) &
          else
            setsid /usr/bin/python3 -u "$_script" >/dev/null 2>&1 </dev/null &
          fi
          log_msg "[SUP] relaunched $f pid=$!"
        else
          log_msg "[SUP] REFUSED $_script: $TRUST_ERR"
        fi
      fi
    done

    _sensor_script=$(resolve_daemon_script "sensor_daemon" "$DECK")
    if sensor_daemon_enabled "$DECK" "$INPUT_DEVICES" 0 "$INPUT_DEV_DIR"; then
      if ! pgrep -f "$_sensor_script" >/dev/null 2>&1; then
        if verify_trusted_script "$_sensor_script" 0; then
          if prepare_log_dir && verify_trusted_log "$LOG" 0; then
            ( umask 077 && exec setsid /usr/bin/python3 -u "$_sensor_script" >> "$LOG" 2>&1 </dev/null ) &
          else
            setsid /usr/bin/python3 -u "$_sensor_script" >/dev/null 2>&1 </dev/null &
          fi
          log_msg "[SUP] relaunched sensor_daemon pid=$!"
        else
          log_msg "[SUP] REFUSED $_sensor_script: $TRUST_ERR"
        fi
      fi
    fi

    if ! pgrep -f ble_poll.sh >/dev/null 2>&1; then
      _ble_script="$DECK/ble_poll.sh"
      if check_ble_poll_target "$_ble_script" "/data/local/ble_poll.sh" 0; then
        if prepare_log_dir && verify_trusted_log "$LOG" 0; then
          ( umask 077 && exec setsid /system/bin/sh "$_ble_script" >> "$LOG" 2>&1 </dev/null ) &
        else
          setsid /system/bin/sh "$_ble_script" >/dev/null 2>&1 </dev/null &
        fi
        log_msg "[SUP] relaunched ble_poll pid=$!"
      else
        log_msg "[SUP] REFUSED $_ble_script: $TRUST_ERR"
      fi
    fi

    if ! pgrep -f com.local.deckkiosk >/dev/null 2>&1; then
      /system/bin/am start -n com.local.deckkiosk/.MainActivity >/dev/null 2>&1
      sleep 2
      log_msg "[SUP] kiosk check relaunch pid=$(pgrep -f com.local.deckkiosk | head -1)"
    fi
    sleep 20
  done
}

if [ "${DECK_WATCHDOG_LIB_ONLY:-0}" != "1" ]; then
  main_loop
fi