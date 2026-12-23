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

# Portable stat helpers supporting GNU coreutils, Toybox, BusyBox (-c) and BSD (-f).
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

# Verify a directory is not a symlink, exists as a directory, is owned by expected_uid (default 0),
# and is neither group-writable nor world-writable.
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

# Verify a script and its parent directory are not symlinks, script is a regular file,
# both are owned by expected_uid (default 0), and neither is group-writable or world-writable.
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

# Verify log file path (and parent directory) is safe to append to.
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
    if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
      TRUST_ERR="log $_log has unsafe mode $_mode (group/world-writable)"
      return 1
    fi
  fi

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

_rotate_lock_is_stale() {
  _rl_dir="$1"
  _rl_stale_secs="$2"
  _rl_now="$3"

  case "$_rl_now" in
    ''|*[!0-9]*|0|0?*) return 1 ;;
  esac

  _rl_ts=""
  if [ -f "$_rl_dir/owner" ] && [ ! -L "$_rl_dir/owner" ]; then
    # owner format: "<pid> <epoch_sec>"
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

  rm -f "$_lock_dir/owner" 2>/dev/null || true
  rmdir "$_lock_dir" 2>/dev/null || rm -rf "$_lock_dir" 2>/dev/null || true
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