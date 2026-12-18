#!/bin/sh
# Deck supervisor v3: relaunch any dead daemon within 20s. Own log line, low cost.
# v3: also supervises talk_ptt (push-to-talk) and ble_poll (BLE presence).
DECK="${DECK:-${DECK_DIR:-/root/deck}}"
DATA_DIR="${DATA_DIR:-${DECK_DATA_DIR:-/data/local}}"
LOG_DIR="${LOG_DIR:-$DECK/logs}"
LOG="${LOG:-$LOG_DIR/deck.log}"
KMSG="${KMSG:-/dev/kmsg}"
LOG_MAX_BYTES="${LOG_MAX_BYTES:-2097152}"
LOG_MAX_BACKUPS="${LOG_MAX_BACKUPS:-3}"
FILES="deck_server rf_collector lte_watch lte_decode usb_pull talk_ptt"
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
  _legacy_ble="${2:-$DATA_DIR/ble_poll.sh}"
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

load_deck_env() {
  _env_sh="${1:-${DECK_ENV_SH:-$DECK/deck_env.sh}}"
  _expected_uid="${2:-0}"
  _cfg_file="${3:-${DECK_CONFIG:-/etc/ghost-deck.env}}"
  if [ ! -e "$_env_sh" ] && [ ! -L "$_env_sh" ]; then
    _alt_env="$(dirname "$0")/deck_env.sh"
    if [ -e "$_alt_env" ] || [ -L "$_alt_env" ]; then
      _env_sh="$_alt_env"
    fi
  fi
  if [ -e "$_env_sh" ] || [ -L "$_env_sh" ]; then
    if ! verify_trusted_script "$_env_sh" "$_expected_uid"; then
      printf '[SUP] REFUSED deck_env.sh (%s): %s\n' "$_env_sh" "$TRUST_ERR" >&2
      return 1
    fi
    DECK_ENV_LIB_ONLY=1
    # shellcheck source=./deck_env.sh
    . "$_env_sh"
    DECK_ENV_LIB_ONLY=0
    if ! deck_env_load "$_cfg_file" "$_expected_uid"; then
      TRUST_ERR="$DECK_ENV_ERR"
      return 1
    fi
  fi
  DECK="${DECK_DIR:-$DECK}"
  DATA_DIR="${DECK_DATA_DIR:-$DATA_DIR}"
  LOG_DIR="$DECK/logs"
  LOG="$LOG_DIR/deck.log"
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

main_loop() {
  load_deck_env || {
    kmsg_log "[SUP] WARNING: deck_env load failed: $TRUST_ERR"
    printf '[SUP] WARNING: deck_env load failed: %s\n' "$TRUST_ERR" >&2
  }
  if ! prepare_log_dir; then
    kmsg_log "[SUP] WARNING: log dir $LOG_DIR untrusted: $TRUST_ERR"
    printf '[SUP] WARNING: log dir %s untrusted: %s\n' "$LOG_DIR" "$TRUST_ERR" >&2
  fi

  while true; do
    if prepare_log_dir && verify_trusted_log "$LOG" 0; then
      rotate_log "$LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS"
    fi
    for f in $FILES; do
      if ! pgrep -f "$f.py" >/dev/null 2>&1; then
        _script="$DECK/$f.py"
        if verify_trusted_script "$_script" 0; then
          if prepare_log_dir && verify_trusted_log "$LOG" 0; then
            setsid /usr/bin/python3 -u "$_script" >> "$LOG" 2>&1 </dev/null &
          else
            setsid /usr/bin/python3 -u "$_script" >/dev/null 2>&1 </dev/null &
          fi
          log_msg "[SUP] relaunched $f pid=$!"
        else
          log_msg "[SUP] REFUSED $_script: $TRUST_ERR"
        fi
      fi
    done

    # Optional lab daemon supervision: enabled only when explicitly opted in
    # via DECK_ENABLE_WIFI_MOTION_LAB=1 or a trusted root-owned flag file.
    _lab_enable_flag="$DECK/lab/.enable_wifi_motion_lab"
    if [ "${DECK_ENABLE_WIFI_MOTION_LAB:-0}" = "1" ] || verify_trusted_script "$_lab_enable_flag" 0; then
      if ! pgrep -f "wifi_motion_lab.py" >/dev/null 2>&1; then
        _lab_script="$DECK/lab/wifi_motion_lab.py"
        if check_wifi_motion_lab_target "$_lab_script" 0; then
          if prepare_log_dir && verify_trusted_log "$LOG" 0; then
            setsid /usr/bin/python3 -u "$_lab_script" >> "$LOG" 2>&1 </dev/null &
          else
            setsid /usr/bin/python3 -u "$_lab_script" >/dev/null 2>&1 </dev/null &
          fi
          log_msg "[SUP] relaunched wifi_motion_lab pid=$!"
        else
          log_msg "[SUP] REFUSED $_lab_script: $TRUST_ERR"
        fi
      fi
    fi

    if ! pgrep -f ble_poll.sh >/dev/null 2>&1; then
      _ble_script="$DECK/ble_poll.sh"
      if check_ble_poll_target "$_ble_script" "$DATA_DIR/ble_poll.sh" 0; then
        if prepare_log_dir && verify_trusted_log "$LOG" 0; then
          setsid /system/bin/sh "$_ble_script" >> "$LOG" 2>&1 </dev/null &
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