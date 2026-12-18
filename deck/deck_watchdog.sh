#!/bin/sh
# Deck supervisor v3: relaunch any dead daemon within 20s. Own log line, low cost.
# v3: also supervises talk_ptt (push-to-talk) and ble_poll (BLE presence).
DECK=/root/deck
LOG_DIR="$DECK/logs"
LOG="$LOG_DIR/deck.log"
LOG_MAX_BYTES="${DECK_LOG_MAX_BYTES:-5242880}"
BACKOFF_INITIAL=20
BACKOFF_MAX=300
BACKOFF_STABILITY=120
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

get_size() {
  _path="$1"
  _out=$(stat -c '%s' "$_path" 2>/dev/null) || _out=$(stat -f '%z' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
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

prepare_log_dir() {
  if ! verify_trusted_dir "$DECK" 0; then
    return 1
  fi
  if [ ! -e "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
    mkdir -p "$LOG_DIR" 2>/dev/null && chmod 700 "$LOG_DIR" 2>/dev/null
  fi
  verify_trusted_dir "$LOG_DIR" 0
}

# Copy-truncate rotate a trusted log file when size >= max_bytes.
# Preserves open O_APPEND file descriptors and keeps at most .1 and .2 archives.
rotate_log() {
  _rlog="$1"
  _ruid="${2:-0}"
  _rmax="${3:-$LOG_MAX_BYTES}"

  verify_trusted_log "$_rlog" "$_ruid" || return 1
  if [ ! -e "$_rlog" ]; then
    return 0
  fi

  _rsize=$(get_size "$_rlog") || {
    TRUST_ERR="failed to stat size for log $_rlog"
    return 1
  }
  if [ "$_rsize" -lt "$_rmax" ]; then
    return 0
  fi

  verify_trusted_log "${_rlog}.1" "$_ruid" || return 1
  verify_trusted_log "${_rlog}.2" "$_ruid" || return 1

  if [ -e "${_rlog}.1" ]; then
    mv -f "${_rlog}.1" "${_rlog}.2" || return 1
  fi
  cp "$_rlog" "${_rlog}.1" || return 1
  chmod 600 "${_rlog}.1" 2>/dev/null || true
  : > "$_rlog" || return 1
  return 0
}

log_msg() {
  _msg="$1"
  if prepare_log_dir && verify_trusted_log "$LOG" 0; then
    rotate_log "$LOG" 0 "$LOG_MAX_BYTES" || true
    printf '%s\n' "$_msg" >> "$LOG"
  else
    printf '%s\n' "$_msg" >&2
  fi
}

# Per-service exponential backoff helpers (pure POSIX sh).
_backoff_key() {
  case "$1" in
    *[!A-Za-z0-9_]*|'')
      printf '%s' "$1" | tr -c 'A-Za-z0-9_' '_'
      ;;
    *)
      printf '%s' "$1"
      ;;
  esac
}

backoff_reset() {
  _k=$(_backoff_key "$1")
  eval "_BK_RUN_${_k}=''; _BK_FAIL_${_k}=0; _BK_NEXT_${_k}=0"
}

backoff_mark_alive() {
  _k=$(_backoff_key "$1")
  _now="${2:-$(date +%s)}"
  eval "_run=\${_BK_RUN_${_k}:-}"
  if [ -z "$_run" ]; then
    eval "_BK_RUN_${_k}=$_now"
  elif [ $((_now - _run)) -ge "$BACKOFF_STABILITY" ]; then
    eval "_BK_FAIL_${_k}=0; _BK_NEXT_${_k}=0"
  fi
}

backoff_can_launch() {
  _k=$(_backoff_key "$1")
  _now="${2:-$(date +%s)}"
  eval "_run=\${_BK_RUN_${_k}:-}; _fail=\${_BK_FAIL_${_k}:-0}; _next=\${_BK_NEXT_${_k}:-0}"
  if [ -n "$_run" ]; then
    _uptime=$((_now - _run))
    eval "_BK_RUN_${_k}=''"
    if [ "$_uptime" -ge "$BACKOFF_STABILITY" ]; then
      _fail=0
      _next=0
    else
      _fail=$((_fail + 1))
      _delay="$BACKOFF_INITIAL"
      _i=1
      while [ "$_i" -lt "$_fail" ] && [ "$_delay" -lt "$BACKOFF_MAX" ]; do
        _delay=$((_delay * 2))
        _i=$((_i + 1))
      done
      if [ "$_delay" -gt "$BACKOFF_MAX" ]; then
        _delay="$BACKOFF_MAX"
      fi
      _next=$((_now + _delay))
    fi
    eval "_BK_FAIL_${_k}=$_fail; _BK_NEXT_${_k}=$_next"
  fi
  [ "$_now" -ge "$_next" ]
}

backoff_record_launch() {
  _k=$(_backoff_key "$1")
  _now="${2:-$(date +%s)}"
  eval "_BK_RUN_${_k}=$_now"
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

watchdog_tick() {
  _now="${1:-$(date +%s)}"
  if prepare_log_dir && verify_trusted_log "$LOG" 0; then
    rotate_log "$LOG" 0 "$LOG_MAX_BYTES" || true
  fi

  for f in $FILES; do
    if pgrep -f "$f.py" >/dev/null 2>&1; then
      backoff_mark_alive "$f" "$_now"
    elif backoff_can_launch "$f" "$_now"; then
      _script="$DECK/$f.py"
      if verify_trusted_script "$_script" 0; then
        if prepare_log_dir && verify_trusted_log "$LOG" 0; then
          rotate_log "$LOG" 0 "$LOG_MAX_BYTES" || true
          setsid /usr/bin/python3 -u "$_script" >> "$LOG" 2>&1 </dev/null &
        else
          setsid /usr/bin/python3 -u "$_script" >/dev/null 2>&1 </dev/null &
        fi
        backoff_record_launch "$f" "$_now"
        log_msg "[SUP] relaunched $f pid=$!"
      else
        log_msg "[SUP] REFUSED $_script: $TRUST_ERR"
      fi
    fi
  done

  if pgrep -f ble_poll.sh >/dev/null 2>&1; then
    backoff_mark_alive "ble_poll" "$_now"
  elif backoff_can_launch "ble_poll" "$_now"; then
    _ble_script="$DECK/ble_poll.sh"
    if check_ble_poll_target "$_ble_script" "/data/local/ble_poll.sh" 0; then
      if prepare_log_dir && verify_trusted_log "$LOG" 0; then
        rotate_log "$LOG" 0 "$LOG_MAX_BYTES" || true
        setsid /system/bin/sh "$_ble_script" >> "$LOG" 2>&1 </dev/null &
      else
        setsid /system/bin/sh "$_ble_script" >/dev/null 2>&1 </dev/null &
      fi
      backoff_record_launch "ble_poll" "$_now"
      log_msg "[SUP] relaunched ble_poll pid=$!"
    else
      log_msg "[SUP] REFUSED $_ble_script: $TRUST_ERR"
    fi
  fi

  if pgrep -f com.local.deckkiosk >/dev/null 2>&1; then
    backoff_mark_alive "deckkiosk" "$_now"
  elif backoff_can_launch "deckkiosk" "$_now"; then
    /system/bin/am start -n com.local.deckkiosk/.MainActivity >/dev/null 2>&1
    backoff_record_launch "deckkiosk" "$_now"
    sleep 2
    log_msg "[SUP] kiosk check relaunch pid=$(pgrep -f com.local.deckkiosk | head -1)"
  fi
}

main_loop() {
  prepare_log_dir || printf '[SUP] WARNING: log dir %s untrusted: %s\n' "$LOG_DIR" "$TRUST_ERR" >&2

  while true; do
    watchdog_tick
    sleep 20
  done
}

if [ "${DECK_WATCHDOG_LIB_ONLY:-0}" != "1" ]; then
  main_loop
fi