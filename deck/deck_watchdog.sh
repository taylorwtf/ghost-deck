#!/bin/sh
# Deck supervisor v3: relaunch any dead daemon within 20s. Own log line, low cost.
# v3: also supervises talk_ptt (push-to-talk) and ble_poll (BLE presence).
DECK="${DECK:-/root/deck}"
LOG_DIR="${LOG_DIR:-$DECK/logs}"
LOG="${LOG:-$LOG_DIR/deck.log}"
STATE_DIR="${STATE_DIR:-}"
SHED_UI_FLAG="${SHED_UI_FLAG:-}"
SHED_DAEMONS_FLAG="${SHED_DAEMONS_FLAG:-}"
WATCHDOG_EXPECTED_UID="${WATCHDOG_EXPECTED_UID:-0}"
WATCHDOG_LOOP_INTERVAL="${WATCHDOG_LOOP_INTERVAL:-20}"
WATCHDOG_MAX_LOOPS="${WATCHDOG_MAX_LOOPS:-0}"
PYTHON_BIN="${PYTHON_BIN:-/usr/bin/python3}"
AM_BIN="${AM_BIN:-/system/bin/am}"
KIOSK_WAIT="${KIOSK_WAIT:-2}"
KMSG="${KMSG:-/dev/kmsg}"
LOG_MAX_BYTES="${LOG_MAX_BYTES:-2097152}"
LOG_MAX_BACKUPS="${LOG_MAX_BACKUPS:-3}"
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

kmsg_log() {
  _msg="$1"
  if [ -n "$KMSG" ] && [ -w "$KMSG" ]; then
    printf '[ghost-deck] %s\n' "$_msg" >> "$KMSG" 2>/dev/null || true
  fi
  return 0
}

rotate_log() {
  _log="$1"
  _max_bytes="${2:-$LOG_MAX_BYTES}"
  _max_backups="${3:-$LOG_MAX_BACKUPS}"

  [ -n "$_log" ] || return 0
  [ ! -L "$_log" ] && [ -f "$_log" ] || return 0
  case "$_max_bytes" in
    ''|*[!0-9]*) return 0 ;;
  esac
  [ "$_max_bytes" -gt 0 ] || return 0
  case "$_max_backups" in
    ''|*[!0-9]*) _max_backups=3 ;;
  esac

  _size=$(get_size "$_log") || return 0
  if [ "$_size" -lt "$_max_bytes" ]; then
    return 0
  fi

  if [ "$_max_backups" -gt 0 ]; then
    rm -f "${_log}.${_max_backups}" 2>/dev/null
    _i=$((_max_backups - 1))
    while [ "$_i" -ge 1 ]; do
      _next=$((_i + 1))
      if [ -f "${_log}.${_i}" ] && [ ! -L "${_log}.${_i}" ]; then
        mv -f "${_log}.${_i}" "${_log}.${_next}" 2>/dev/null || true
      fi
      _i=$((_i - 1))
    done
    rm -f "${_log}.1" 2>/dev/null
    cp "${_log}" "${_log}.1" 2>/dev/null && chmod 600 "${_log}.1" 2>/dev/null || true
  fi
  : > "${_log}" 2>/dev/null || true
  return 0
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
    printf '%s\n' "$_msg" >> "$LOG"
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

is_sheddable_daemon() {
  case "$1" in
    lte_decode|modem_log|gnss_log|talk_ptt) return 0 ;;
    *) return 1 ;;
  esac
}

resolve_shed_state_dir() {
  if [ -n "${STATE_DIR:-}" ]; then
    printf '%s\n' "$STATE_DIR"
  else
    printf '%s/state\n' "$DECK"
  fi
}

is_trusted_shed_flag() {
  _sf_path="$1"
  _sf_uid="${2:-${WATCHDOG_EXPECTED_UID:-0}}"
  TRUST_ERR=""

  if [ -z "$_sf_path" ]; then
    return 1
  fi
  if [ ! -e "$_sf_path" ] && [ ! -L "$_sf_path" ]; then
    return 1
  fi
  if ! verify_trusted_dir "$DECK" "$_sf_uid"; then
    TRUST_ERR="deck $TRUST_ERR"
    return 1
  fi
  verify_trusted_script "$_sf_path" "$_sf_uid"
}

main_loop() {
  _wd_uid="${WATCHDOG_EXPECTED_UID:-0}"
  if ! prepare_log_dir "$_wd_uid"; then
    kmsg_log "[SUP] WARNING: log dir $LOG_DIR untrusted: $TRUST_ERR"
    printf '[SUP] WARNING: log dir %s untrusted: %s\n' "$LOG_DIR" "$TRUST_ERR" >&2
  fi

  _wd_loops=0
  while true; do
    if [ "${WATCHDOG_MAX_LOOPS:-0}" -gt 0 ] && [ "$_wd_loops" -ge "$WATCHDOG_MAX_LOOPS" ]; then
      break
    fi
    _wd_loops=$((_wd_loops + 1))

    if prepare_log_dir "$_wd_uid" && verify_trusted_log "$LOG" "$_wd_uid"; then
      rotate_log "$LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS"
    fi

    _wd_state_dir=$(resolve_shed_state_dir)
    _wd_daemons_flag="${SHED_DAEMONS_FLAG:-$_wd_state_dir/shed_daemons}"
    _wd_ui_flag="${SHED_UI_FLAG:-$_wd_state_dir/shed_ui}"

    _shed_daemons=0
    if is_trusted_shed_flag "$_wd_daemons_flag" "$_wd_uid"; then
      _shed_daemons=1
    elif [ -n "$TRUST_ERR" ]; then
      log_msg "[SUP] WARNING: ignoring untrusted shed_daemons flag ($TRUST_ERR)" "$_wd_uid"
    fi

    _shed_ui=0
    if is_trusted_shed_flag "$_wd_ui_flag" "$_wd_uid"; then
      _shed_ui=1
    elif [ -n "$TRUST_ERR" ]; then
      log_msg "[SUP] WARNING: ignoring untrusted shed_ui flag ($TRUST_ERR)" "$_wd_uid"
    fi

    for f in $FILES; do
      if [ "$_shed_daemons" -eq 1 ] && is_sheddable_daemon "$f"; then
        continue
      fi
      _script=$(resolve_daemon_script "$f" "$DECK")
      if ! pgrep -f "$_script" >/dev/null 2>&1; then
        if verify_trusted_script "$_script" "$_wd_uid"; then
          if prepare_log_dir "$_wd_uid" && verify_trusted_log "$LOG" "$_wd_uid"; then
            setsid "$PYTHON_BIN" -u "$_script" >> "$LOG" 2>&1 </dev/null &
          else
            setsid "$PYTHON_BIN" -u "$_script" >/dev/null 2>&1 </dev/null &
          fi
          log_msg "[SUP] relaunched $f pid=$!" "$_wd_uid"
        else
          log_msg "[SUP] REFUSED $_script: $TRUST_ERR" "$_wd_uid"
        fi
      fi
    done

    if ! pgrep -f ble_poll.sh >/dev/null 2>&1; then
      _ble_script="$DECK/ble_poll.sh"
      if check_ble_poll_target "$_ble_script" "/data/local/ble_poll.sh" "$_wd_uid"; then
        if prepare_log_dir "$_wd_uid" && verify_trusted_log "$LOG" "$_wd_uid"; then
          setsid /system/bin/sh "$_ble_script" >> "$LOG" 2>&1 </dev/null &
        else
          setsid /system/bin/sh "$_ble_script" >/dev/null 2>&1 </dev/null &
        fi
        log_msg "[SUP] relaunched ble_poll pid=$!" "$_wd_uid"
      else
        log_msg "[SUP] REFUSED $_ble_script: $TRUST_ERR" "$_wd_uid"
      fi
    fi

    if [ "$_shed_ui" -eq 0 ] && ! pgrep -f com.local.deckkiosk >/dev/null 2>&1; then
      "$AM_BIN" start -n com.local.deckkiosk/.MainActivity >/dev/null 2>&1
      if [ "${KIOSK_WAIT:-2}" -gt 0 ]; then
        sleep "$KIOSK_WAIT"
      fi
      log_msg "[SUP] kiosk check relaunch pid=$(pgrep -f com.local.deckkiosk | head -1)" "$_wd_uid"
    fi

    if [ "${WATCHDOG_MAX_LOOPS:-0}" -gt 0 ] && [ "$_wd_loops" -ge "$WATCHDOG_MAX_LOOPS" ]; then
      break
    fi
    sleep "$WATCHDOG_LOOP_INTERVAL"
  done
}

if [ "${DECK_WATCHDOG_LIB_ONLY:-0}" != "1" ]; then
  main_loop
fi