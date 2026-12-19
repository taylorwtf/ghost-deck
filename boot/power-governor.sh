#!/system/bin/sh
# power-governor.sh - graceful battery degradation for the deck.
# The i9 USB port caps at ~1A and the always-on stack draws more, so the
# battery net-drains even plugged in. Shed load by tier instead of brownout.
# Tiers (capacity %): <15 shed UI, <8 shed non-critical daemons. Restore >=22.
# Coordinated with deck_supervisor.py and deck_watchdog.sh via root-owned flags
# under $CH/root/deck/state (shed_ui, shed_daemons).

CH="${CH:-/data/local/linux}"
B="${B:-/sys/class/power_supply/battery}"
PKG="${PKG:-com.local.deckkiosk}"
LOG="${LOG:-/data/adb/sentinel-core/power-governor.log}"
KMSG="${KMSG:-/dev/kmsg}"
LOG_MAX_BYTES="${LOG_MAX_BYTES:-2097152}"
LOG_MAX_BACKUPS="${LOG_MAX_BACKUPS:-3}"
GOVERNOR_EXPECTED_UID="${GOVERNOR_EXPECTED_UID:-0}"
SHED_STATE_DIR="${SHED_STATE_DIR:-}"
POLL_INTERVAL="${POLL_INTERVAL:-60}"
MAX_LOOPS="${MAX_LOOPS:-0}"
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

verify_chroot_paths() {
  _ch="${1:-$CH}"
  _expected_uid="${2:-0}"
  verify_trusted_dir "$_ch" "$_expected_uid" || return 1
  verify_trusted_dir "$_ch/root" "$_expected_uid" || return 1
  verify_trusted_dir "$_ch/root/deck" "$_expected_uid" || return 1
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

kmsg_log() {
  _km_msg="$1"
  if [ -n "${KMSG:-}" ] && [ ! -L "$KMSG" ] && [ -w "$KMSG" ]; then
    if [ -c "$KMSG" ] || [ -f "$KMSG" ]; then
      printf '[ghost-deck] %s\n' "$_km_msg" >> "$KMSG" 2>/dev/null || true
      return 0
    fi
  fi
  return 1
}

log() {
  _msg="$*"
  _ts=$(date '+%F %T' 2>/dev/null || echo '1970-01-01 00:00:00')
  _line="$_ts $_msg"
  if verify_trusted_log "$LOG" "$GOVERNOR_EXPECTED_UID"; then
    rotate_log "$LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS"
    if ! (
      umask 077
      printf '%s\n' "$_line" >> "$LOG"
    ) 2>/dev/null; then
      kmsg_log "[POWER-GOV] WARN failed to append $LOG: $_msg" || printf '[POWER-GOV] WARN failed to append %s: %s\n' "$LOG" "$_msg" >&2
      return 1
    fi
    return 0
  else
    _warn="[POWER-GOV] WARN untrusted log $LOG ($TRUST_ERR): $_msg"
    kmsg_log "$_warn" || printf '%s\n' "$_warn" >&2
    return 1
  fi
}

log_critical() {
  _cm_msg="$*"
  kmsg_log "[POWER-GOV] $_cm_msg" || true
  log "$_cm_msg" || true
}

resolve_shed_state_dir() {
  if [ -n "${SHED_STATE_DIR:-}" ]; then
    printf '%s\n' "$SHED_STATE_DIR"
  else
    printf '%s/root/deck/state\n' "$CH"
  fi
}

verify_shed_state_parent() {
  _vsp_dir="$1"
  _vsp_uid="${2:-$GOVERNOR_EXPECTED_UID}"
  case "$_vsp_dir" in
    "$CH/root/deck"/*)
      verify_chroot_paths "$CH" "$_vsp_uid" || return 1
      ;;
  esac
  _vsp_parent=$(dirname "$_vsp_dir")
  verify_trusted_dir "$_vsp_parent" "$_vsp_uid"
}

prepare_shed_state_dir() {
  _psd_dir=$(resolve_shed_state_dir)
  _psd_uid="${1:-$GOVERNOR_EXPECTED_UID}"
  verify_shed_state_parent "$_psd_dir" "$_psd_uid" || return 1
  if [ ! -e "$_psd_dir" ] && [ ! -L "$_psd_dir" ]; then
    mkdir -p "$_psd_dir" 2>/dev/null && chmod 700 "$_psd_dir" 2>/dev/null
  fi
  verify_trusted_dir "$_psd_dir" "$_psd_uid"
}

verify_trusted_flag() {
  _vtf_flag="$1"
  _vtf_uid="${2:-$GOVERNOR_EXPECTED_UID}"
  _vtf_dir=$(dirname "$_vtf_flag")
  verify_shed_state_parent "$_vtf_dir" "$_vtf_uid" || return 1
  verify_trusted_script "$_vtf_flag" "$_vtf_uid"
}

set_shed_flag() {
  _ssf_name="$1"
  _ssf_uid="${2:-$GOVERNOR_EXPECTED_UID}"
  if ! prepare_shed_state_dir "$_ssf_uid"; then
    log_critical "WARN cannot write shed flag $_ssf_name: $TRUST_ERR"
    return 1
  fi
  _ssf_dir=$(resolve_shed_state_dir)
  _ssf_path="$_ssf_dir/$_ssf_name"
  if ! verify_trusted_log "$_ssf_path" "$_ssf_uid"; then
    log_critical "WARN refusing to write untrusted shed flag $_ssf_path: $TRUST_ERR"
    return 1
  fi
  if ! (
    umask 077
    printf '1\n' > "$_ssf_path"
  ) 2>/dev/null; then
    log_critical "WARN failed to write shed flag $_ssf_path"
    return 1
  fi
  chmod 600 "$_ssf_path" 2>/dev/null || true
  return 0
}

clear_shed_flag() {
  _csf_name="$1"
  _csf_uid="${2:-$GOVERNOR_EXPECTED_UID}"
  _csf_dir=$(resolve_shed_state_dir)
  _csf_path="$_csf_dir/$_csf_name"
  if [ ! -e "$_csf_path" ] && [ ! -L "$_csf_path" ]; then
    return 0
  fi
  if ! verify_shed_state_parent "$_csf_dir" "$_csf_uid" || ! verify_trusted_dir "$_csf_dir" "$_csf_uid"; then
    log_critical "WARN refusing to remove shed flag $_csf_path: $TRUST_ERR"
    return 1
  fi
  rm -f "$_csf_path" 2>/dev/null || return 1
  return 0
}

stop_shed_daemons() {
  _ssd_uid="${1:-$GOVERNOR_EXPECTED_UID}"
  if ! verify_chroot_paths "$CH" "$_ssd_uid"; then
    log_critical "REFUSED chroot deck_cycle.py: $TRUST_ERR"
    return 1
  fi
  _ssd_cycle="$CH/root/deck/deck_cycle.py"
  if ! verify_trusted_script "$_ssd_cycle" "$_ssd_uid"; then
    log_critical "REFUSED chroot deck_cycle.py: $TRUST_ERR"
    return 1
  fi
  for _d in lte_decode.py modem_log.py gnss_log.py talk_ptt.py; do
    chroot "$CH" /usr/bin/python3 -u /root/deck/deck_cycle.py "/root/deck/$_d" >/dev/null 2>&1 || true
  done
  return 0
}

reconcile_startup_flags() {
  _rsf_dir=$(resolve_shed_state_dir)
  shed_ui=0
  shed_daemons=0
  if verify_trusted_flag "$_rsf_dir/shed_ui" "$GOVERNOR_EXPECTED_UID"; then
    shed_ui=1
  fi
  if verify_trusted_flag "$_rsf_dir/shed_daemons" "$GOVERNOR_EXPECTED_UID"; then
    shed_daemons=1
  fi
}

governor_step() {
  _gs_dir=$(resolve_shed_state_dir)
  _gs_ui_flag="$_gs_dir/shed_ui"
  _gs_daemons_flag="$_gs_dir/shed_daemons"

  cap=$(cat "$B/capacity" 2>/dev/null)
  [ -z "$cap" ] && return 0
  case "$cap" in
    ''|*[!0-9]*) return 0 ;;
  esac

  if [ "$cap" -lt 15 ] && [ "$shed_ui" -eq 0 ]; then
    log_critical "cap=$cap shed_ui: sleep screen + force-stop $PKG"
    set_shed_flag "shed_ui" "$GOVERNOR_EXPECTED_UID" || true
    input keyevent 26 >/dev/null 2>&1 || true
    am force-stop "$PKG" >/dev/null 2>&1 || true
    shed_ui=1
  fi

  if [ "$cap" -lt 8 ] && [ "$shed_daemons" -eq 0 ]; then
    log_critical "cap=$cap shed_daemons: lte_decode modem_log gnss_log talk_ptt"
    set_shed_flag "shed_daemons" "$GOVERNOR_EXPECTED_UID" || true
    stop_shed_daemons "$GOVERNOR_EXPECTED_UID" || true
    shed_daemons=1
  fi

  if [ "$cap" -ge 22 ] && { [ "$shed_ui" -eq 1 ] || [ "$shed_daemons" -eq 1 ] || [ -e "$_gs_ui_flag" ] || [ -L "$_gs_ui_flag" ] || [ -e "$_gs_daemons_flag" ] || [ -L "$_gs_daemons_flag" ]; }; then
    log_critical "cap=$cap restore: relaunch kiosk (daemons relaunched by supervisor)"
    clear_shed_flag "shed_ui" "$GOVERNOR_EXPECTED_UID" || true
    clear_shed_flag "shed_daemons" "$GOVERNOR_EXPECTED_UID" || true
    am start -n "$PKG/.MainActivity" --activity-task-on-home >/dev/null 2>&1 || true
    shed_ui=0
    shed_daemons=0
  fi
  return 0
}

main_loop() {
  reconcile_startup_flags
  _pg_loops=0
  while true; do
    if [ "${MAX_LOOPS:-0}" -gt 0 ] && [ "$_pg_loops" -ge "$MAX_LOOPS" ]; then
      break
    fi
    _pg_loops=$((_pg_loops + 1))
    governor_step
    if [ "${MAX_LOOPS:-0}" -gt 0 ] && [ "$_pg_loops" -ge "$MAX_LOOPS" ]; then
      break
    fi
    sleep "$POLL_INTERVAL"
  done
}

if [ "${POWER_GOVERNOR_LIB_ONLY:-0}" != "1" ]; then
  main_loop
fi
