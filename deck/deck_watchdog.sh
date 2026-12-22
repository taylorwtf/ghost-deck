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
PYTHON_BIN="${PYTHON_BIN:-/usr/bin/python3}"
SH_BIN="${SH_BIN:-/system/bin/sh}"
AM_BIN="${AM_BIN:-/system/bin/am}"
PROC_ROOT="${PROC_ROOT:-/proc}"
LEGACY_BLE_POLL="${LEGACY_BLE_POLL:-/data/local/ble_poll.sh}"
EXPECTED_UID="${EXPECTED_UID:-0}"
WATCHDOG_INTERVAL="${WATCHDOG_INTERVAL:-20}"
WATCHDOG_KIOSK_DELAY="${WATCHDOG_KIOSK_DELAY:-2}"
WATCHDOG_MAX_LOOPS="${WATCHDOG_MAX_LOOPS:-0}"
FILES="deck_server rf_collector rf_watchdog lte/lte_watch lte_decode usb_pull modem_log gnss_log talk_ptt"
TRUST_ERR=""
_NL='
'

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
  case "$_mode" in
    *[2367]?|*[2367])
      TRUST_ERR="directory $_dir has unsafe mode $_mode (group/world-writable)"
      return 1
      ;;
  esac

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
  case "$_mode" in
    *[2367]?|*[2367])
      TRUST_ERR="script $_script has unsafe mode $_mode (group/world-writable)"
      return 1
      ;;
  esac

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
    case "$_mode" in
      *[2367]?|*[2367])
        TRUST_ERR="log $_log has unsafe mode $_mode (group/world-writable)"
        return 1
        ;;
    esac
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
    rotate_log "$LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS" || true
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

# Read first 3 NUL-delimited argv entries from /proc/<pid>/cmdline.
# Sets _ARG0, _ARG1, _ARG2. Returns 1 if unreadable or empty.
_read_proc_cmdline() {
  _rpc_file="$1"
  _ARG0=""
  _ARG1=""
  _ARG2=""
  [ -r "$_rpc_file" ] || return 1
  _rpc_data=$(tr '\0' '\n' < "$_rpc_file" 2>/dev/null) || return 1
  [ -n "$_rpc_data" ] || return 1
  _ARG0="${_rpc_data%%$_NL*}"
  case "$_rpc_data" in
    *"$_NL"*)
      _rpc_rest="${_rpc_data#*$_NL}"
      _ARG1="${_rpc_rest%%$_NL*}"
      case "$_rpc_rest" in
        *"$_NL"*)
          _rpc_rest2="${_rpc_rest#*$_NL}"
          _ARG2="${_rpc_rest2%%$_NL*}"
          ;;
      esac
      ;;
  esac
  return 0
}

# Verify a real Python interpreter process is executing target_script (ignores sh -c wrappers).
is_python_daemon_alive() {
  _target_script="$1"
  _proc_root="${2:-$PROC_ROOT}"
  [ -n "$_target_script" ] || return 1
  for _proc_entry in "$_proc_root"/[0-9]*; do
    _pid="${_proc_entry##*/}"
    case "$_pid" in
      ''|*[!0-9]*) continue ;;
    esac
    _read_proc_cmdline "$_proc_entry/cmdline" || continue
    if [ "$_ARG0" = "$PYTHON_BIN" ]; then
      if [ "$_ARG1" = "-u" ] && [ "$_ARG2" = "$_target_script" ]; then
        return 0
      fi
      if [ "$_ARG1" = "$_target_script" ]; then
        return 0
      fi
    fi
  done
  return 1
}

# Verify a real shell interpreter is directly executing target_script (ignores sh -c wrappers).
is_shell_daemon_alive() {
  _target_script="$1"
  _proc_root="${2:-$PROC_ROOT}"
  [ -n "$_target_script" ] || return 1
  for _proc_entry in "$_proc_root"/[0-9]*; do
    _pid="${_proc_entry##*/}"
    case "$_pid" in
      ''|*[!0-9]*) continue ;;
    esac
    _read_proc_cmdline "$_proc_entry/cmdline" || continue
    _interp="${_ARG0##*/}"
    case "$_interp" in
      sh|bash|dash|ash|mksh)
        if [ "$_ARG1" = "$_target_script" ]; then
          return 0
        fi
        ;;
    esac
  done
  return 1
}

# Return the first PID whose argv[0] matches the Android kiosk package name.
find_kiosk_pid() {
  _pkg="${1:-com.local.deckkiosk}"
  _proc_root="${2:-$PROC_ROOT}"
  [ -n "$_pkg" ] || return 1
  for _proc_entry in "$_proc_root"/[0-9]*; do
    _pid="${_proc_entry##*/}"
    case "$_pid" in
      ''|*[!0-9]*) continue ;;
    esac
    _read_proc_cmdline "$_proc_entry/cmdline" || continue
    case "$_ARG0" in
      "$_pkg"|"$_pkg":*)
        printf '%s\n' "$_pid"
        return 0
        ;;
    esac
  done
  return 1
}

is_kiosk_alive() {
  find_kiosk_pid "${1:-com.local.deckkiosk}" "${2:-$PROC_ROOT}" >/dev/null 2>&1
}

# Per-target refusal state tracking so [SUP] REFUSED logs only on transitions or reason changes.
_refusal_var_name() {
  _rvn_safe=$(printf '%s\n' "$1" | sed 's/[^A-Za-z0-9]/_/g')
  printf '_REFUSAL_STATE_%s\n' "$_rvn_safe"
}

record_refusal() {
  _rr_key="$1"
  _rr_target="$2"
  _rr_reason="$3"
  _rr_uid="${4:-$EXPECTED_UID}"
  _rr_var=$(_refusal_var_name "$_rr_key")
  eval "_rr_prev=\${${_rr_var}:-}"
  if [ "$_rr_prev" != "$_rr_reason" ]; then
    eval "${_rr_var}=\"\$_rr_reason\""
    log_msg "[SUP] REFUSED $_rr_target: $_rr_reason" "$_rr_uid"
    return 0
  fi
  return 1
}

clear_refusal() {
  _cr_key="$1"
  _cr_var=$(_refusal_var_name "$_cr_key")
  eval "${_cr_var}=''"
}

supervise_once() {
  _expected_uid="${1:-$EXPECTED_UID}"

  if prepare_log_dir "$_expected_uid" && verify_trusted_log "$LOG" "$_expected_uid"; then
    rotate_log "$LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS" || true
  fi

  for f in $FILES; do
    _script=$(resolve_daemon_script "$f" "$DECK")
    if is_python_daemon_alive "$_script" "$PROC_ROOT"; then
      clear_refusal "$_script"
    else
      if verify_trusted_script "$_script" "$_expected_uid"; then
        clear_refusal "$_script"
        if prepare_log_dir "$_expected_uid" && verify_trusted_log "$LOG" "$_expected_uid"; then
          setsid "$PYTHON_BIN" -u "$_script" >> "$LOG" 2>&1 </dev/null &
        else
          setsid "$PYTHON_BIN" -u "$_script" >/dev/null 2>&1 </dev/null &
        fi
        log_msg "[SUP] relaunched $f pid=$!" "$_expected_uid"
      else
        record_refusal "$_script" "$_script" "$TRUST_ERR" "$_expected_uid" || true
      fi
    fi
  done

  _ble_script="$DECK/ble_poll.sh"
  if is_shell_daemon_alive "$_ble_script" "$PROC_ROOT"; then
    clear_refusal "$_ble_script"
  else
    if check_ble_poll_target "$_ble_script" "$LEGACY_BLE_POLL" "$_expected_uid"; then
      clear_refusal "$_ble_script"
      if prepare_log_dir "$_expected_uid" && verify_trusted_log "$LOG" "$_expected_uid"; then
        setsid "$SH_BIN" "$_ble_script" >> "$LOG" 2>&1 </dev/null &
      else
        setsid "$SH_BIN" "$_ble_script" >/dev/null 2>&1 </dev/null &
      fi
      log_msg "[SUP] relaunched ble_poll pid=$!" "$_expected_uid"
    else
      record_refusal "$_ble_script" "$_ble_script" "$TRUST_ERR" "$_expected_uid" || true
    fi
  fi

  if ! is_kiosk_alive "com.local.deckkiosk" "$PROC_ROOT"; then
    "$AM_BIN" start -n com.local.deckkiosk/.MainActivity >/dev/null 2>&1
    if [ "$WATCHDOG_KIOSK_DELAY" -gt 0 ]; then
      sleep "$WATCHDOG_KIOSK_DELAY"
    fi
    _kiosk_pid=$(find_kiosk_pid "com.local.deckkiosk" "$PROC_ROOT" || true)
    log_msg "[SUP] kiosk check relaunch pid=$_kiosk_pid" "$_expected_uid"
  fi
}

main_loop() {
  if ! prepare_log_dir "$EXPECTED_UID"; then
    kmsg_log "[SUP] WARNING: log dir $LOG_DIR untrusted: $TRUST_ERR"
    printf '[SUP] WARNING: log dir %s untrusted: %s\n' "$LOG_DIR" "$TRUST_ERR" >&2
  fi

  _loops=0
  while true; do
    supervise_once "$EXPECTED_UID"
    _loops=$((_loops + 1))
    if [ "$WATCHDOG_MAX_LOOPS" -gt 0 ] && [ "$_loops" -ge "$WATCHDOG_MAX_LOOPS" ]; then
      break
    fi
    sleep "$WATCHDOG_INTERVAL"
  done
}

if [ "${DECK_WATCHDOG_LIB_ONLY:-0}" != "1" ]; then
  main_loop
fi