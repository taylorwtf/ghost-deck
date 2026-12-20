#!/system/bin/sh
# power-governor.sh - graceful battery degradation for the deck.
# The i9 USB port caps at ~1A and the always-on stack draws more, so the
# battery net-drains even plugged in. Shed load by tier instead of brownout.
# Tiers (capacity %): <15 shed UI, <8 shed non-critical daemons. Restore >=22.
# Coordinated with deck_supervisor.py via root-owned flags in $CH/root/deck/run.

CH="${CH:-/data/local/linux}"
DECK_DIR="${DECK_DIR:-$CH/root/deck}"
RUN_DIR="${RUN_DIR:-$DECK_DIR/run}"
SHED_UI_FLAG="${SHED_UI_FLAG:-$RUN_DIR/shed_ui}"
SHED_DAEMONS_FLAG="${SHED_DAEMONS_FLAG:-$RUN_DIR/shed_daemons}"
LOCK_FILE="${LOCK_FILE:-$RUN_DIR/power-governor.lock}"
B="${B:-/sys/class/power_supply/battery}"
PKG="${PKG:-com.local.deckkiosk}"
LOG="${LOG:-/data/adb/sentinel-core/power-governor.log}"
EXPECTED_UID="${EXPECTED_UID:-0}"
SHED_DAEMONS="lte_decode.py modem_log.py gnss_log.py talk_ptt.py"
POLL_INTERVAL="${POLL_INTERVAL:-60}"
POWER_GOV_MAX_LOOPS="${POWER_GOV_MAX_LOOPS:-0}"
TRUST_ERR=""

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

verify_trusted_file_or_absent() {
  _file="$1"
  _expected_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_file" ]; then
    TRUST_ERR="empty file path"
    return 1
  fi

  _parent=$(dirname "$_file")
  if ! verify_trusted_dir "$_parent" "$_expected_uid"; then
    TRUST_ERR="parent $TRUST_ERR"
    return 1
  fi

  if [ -L "$_file" ]; then
    TRUST_ERR="file $_file is a symlink"
    return 1
  fi

  if [ -e "$_file" ]; then
    if [ ! -f "$_file" ]; then
      TRUST_ERR="file $_file is not a regular file"
      return 1
    fi
    _uid=$(get_uid "$_file") || {
      TRUST_ERR="failed to stat uid for file $_file"
      return 1
    }
    if [ "$_uid" != "$_expected_uid" ]; then
      TRUST_ERR="file $_file owned by uid $_uid (expected $_expected_uid)"
      return 1
    fi
    _mode=$(get_mode "$_file") || {
      TRUST_ERR="failed to stat mode for file $_file"
      return 1
    }
    if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
      TRUST_ERR="file $_file has unsafe mode $_mode (group/world-writable)"
      return 1
    fi
  fi

  return 0
}

log() {
  _ts=$(date '+%F %T' 2>/dev/null || echo "1970-01-01 00:00:00")
  if verify_trusted_file_or_absent "$LOG" "$EXPECTED_UID"; then
    (
      umask 077
      printf '%s %s\n' "$_ts" "$*" >> "$LOG"
    ) 2>/dev/null || true
  else
    printf '%s %s\n' "$_ts" "$*" >&2
  fi
}

ensure_trusted_run_dir() {
  _uid="${1:-$EXPECTED_UID}"
  _run_parent=$(dirname "$RUN_DIR")
  if ! verify_trusted_dir "$_run_parent" "$_uid"; then
    TRUST_ERR="run parent $TRUST_ERR"
    return 1
  fi
  if [ ! -e "$RUN_DIR" ] && [ ! -L "$RUN_DIR" ]; then
    (
      umask 077
      mkdir -p "$RUN_DIR"
    ) 2>/dev/null && chmod 700 "$RUN_DIR" 2>/dev/null
  fi
  verify_trusted_dir "$RUN_DIR" "$_uid"
}

write_shed_flag() {
  _flag="$1"
  _uid="${2:-$EXPECTED_UID}"
  ensure_trusted_run_dir "$_uid" || return 1
  verify_trusted_file_or_absent "$_flag" "$_uid" || return 1
  if ! (
    umask 077
    : > "$_flag"
  ) 2>/dev/null; then
    TRUST_ERR="failed to write flag $_flag"
    return 1
  fi
  chmod 600 "$_flag" 2>/dev/null || true
  return 0
}

clear_shed_flags() {
  _uid="${1:-$EXPECTED_UID}"
  ensure_trusted_run_dir "$_uid" || return 1
  rm -f "$SHED_UI_FLAG" "$SHED_DAEMONS_FLAG" 2>/dev/null
  return 0
}

acquire_lock() {
  _uid="${1:-$EXPECTED_UID}"
  _lock_dir=$(dirname "$LOCK_FILE")
  if [ "$_lock_dir" = "$RUN_DIR" ]; then
    ensure_trusted_run_dir "$_uid" || return 1
  else
    verify_trusted_dir "$_lock_dir" "$_uid" || return 1
  fi
  verify_trusted_file_or_absent "$LOCK_FILE" "$_uid" || return 1

  _old_umask=$(umask)
  umask 077
  exec 9>>"$LOCK_FILE"
  _rc=$?
  umask "$_old_umask"
  if [ "$_rc" -ne 0 ]; then
    TRUST_ERR="failed to open lockfile $LOCK_FILE"
    return 1
  fi
  chmod 600 "$LOCK_FILE" 2>/dev/null || true

  if ! flock -n 9; then
    return 2
  fi
  return 0
}

main_loop() {
  acquire_lock "$EXPECTED_UID"
  _lock_rc=$?
  if [ "$_lock_rc" -eq 2 ]; then
    log "already running (lock busy: $LOCK_FILE); exiting"
    return 1
  elif [ "$_lock_rc" -ne 0 ]; then
    log "ERROR refused lockfile ($LOCK_FILE): $TRUST_ERR"
    return 1
  fi

  if ! clear_shed_flags "$EXPECTED_UID"; then
    log "ERROR refused clearing stale shed flags: $TRUST_ERR"
    return 1
  fi

  shed_ui=0
  shed_daemons=0
  _loops=0

  while true; do
    if [ "${POWER_GOV_MAX_LOOPS:-0}" -gt 0 ] && [ "$_loops" -ge "$POWER_GOV_MAX_LOOPS" ]; then
      break
    fi
    _loops=$((_loops + 1))

    cap=$(cat "$B/capacity" 2>/dev/null)
    case "$cap" in
      ''|*[!0-9]*)
        if [ "${POWER_GOV_MAX_LOOPS:-0}" -gt 0 ] && [ "$_loops" -ge "$POWER_GOV_MAX_LOOPS" ]; then
          break
        fi
        sleep "$POLL_INTERVAL"
        continue
        ;;
    esac

    if [ "$cap" -lt 15 ] && [ "$shed_ui" -eq 0 ]; then
      log "cap=$cap shed_ui: sleep screen + force-stop $PKG"
      if write_shed_flag "$SHED_UI_FLAG" "$EXPECTED_UID"; then
        input keyevent 26 >/dev/null 2>&1 9>&-
        am force-stop "$PKG" >/dev/null 2>&1 9>&-
        shed_ui=1
      else
        log "ERROR refused shed_ui flag: $TRUST_ERR"
      fi
    fi

    if [ "$cap" -lt 8 ] && [ "$shed_daemons" -eq 0 ]; then
      log "cap=$cap shed_daemons: lte_decode modem_log gnss_log talk_ptt"
      if write_shed_flag "$SHED_DAEMONS_FLAG" "$EXPECTED_UID"; then
        for d in $SHED_DAEMONS; do
          chroot "$CH" /usr/bin/python3 -u /root/deck/deck_cycle.py "/root/deck/$d" >/dev/null 2>&1 9>&-
        done
        shed_daemons=1
      else
        log "ERROR refused shed_daemons flag: $TRUST_ERR"
      fi
    fi

    if [ "$cap" -ge 22 ] && { [ "$shed_ui" -eq 1 ] || [ "$shed_daemons" -eq 1 ]; }; then
      log "cap=$cap restore: relaunch kiosk (daemons relaunched by supervisor)"
      if clear_shed_flags "$EXPECTED_UID"; then
        am start -n "$PKG/.MainActivity" --activity-task-on-home >/dev/null 2>&1 9>&-
        shed_ui=0
        shed_daemons=0
      else
        log "ERROR refused clearing shed flags: $TRUST_ERR"
      fi
    fi

    if [ "${POWER_GOV_MAX_LOOPS:-0}" -gt 0 ] && [ "$_loops" -ge "$POWER_GOV_MAX_LOOPS" ]; then
      break
    fi
    sleep "$POLL_INTERVAL"
  done
  return 0
}

if [ "${POWER_GOV_LIB_ONLY:-0}" != "1" ]; then
  main_loop
  exit $?
fi
