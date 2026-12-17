#!/system/bin/sh
# 99-deck.sh - Magisk service.d boot hook: prepare chroot mounts, then supervise deck watchdog.

CH=/data/local/linux
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
CHROOT_LOG="/root/deck/logs/deck.log"
PROC_MOUNTS="${PROC_MOUNTS:-/proc/mounts}"
ANDROID_SH="${ANDROID_SH:-/system/bin/sh}"
ANDROID_AM="${ANDROID_AM:-/system/bin/am}"
LEGACY_BLE_SCRIPT="${LEGACY_BLE_SCRIPT:-/data/local/ble_poll.sh}"
KIOSK_RELAUNCH_SLEEP="${KIOSK_RELAUNCH_SLEEP:-2}"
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

# Verify $CH and $CH/root/deck are real root-owned directories before calling chroot.
verify_chroot_paths() {
  _ch="${1:-$CH}"
  _expected_uid="${2:-0}"
  verify_trusted_dir "$_ch" "$_expected_uid" || return 1
  verify_trusted_dir "$_ch/root/deck" "$_expected_uid" || return 1
  return 0
}

prepare_host_log() {
  verify_chroot_paths "$CH" 0 || return 1
  if [ ! -e "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
    mkdir -p "$LOG_DIR" 2>/dev/null && chmod 700 "$LOG_DIR" 2>/dev/null
  fi
  verify_trusted_dir "$LOG_DIR" 0 || return 1
  verify_trusted_log "$HOST_LOG" 0
}

boot_log() {
  _msg="$1"
  if prepare_host_log; then
    printf '%s\n' "$_msg" >> "$HOST_LOG"
  else
    printf '%s\n' "$_msg" >&2
  fi
}

# Validate ble_poll.sh target; refuse legacy /data/local/ble_poll.sh with a migration warning.
check_ble_poll_target() {
  _cbt_script="$1"
  _cbt_legacy="${2:-$LEGACY_BLE_SCRIPT}"
  _cbt_expected_uid="${3:-0}"
  TRUST_ERR=""

  if [ ! -e "$_cbt_script" ] && [ ! -L "$_cbt_script" ]; then
    if [ -e "$_cbt_legacy" ] || [ -L "$_cbt_legacy" ]; then
      TRUST_ERR="legacy $_cbt_legacy detected; migrate to $_cbt_script (root:root 0700) — refusing to execute from /data/local"
    else
      TRUST_ERR="script $_cbt_script does not exist"
    fi
    return 1
  fi

  verify_trusted_script "$_cbt_script" "$_cbt_expected_uid"
}

# Exact column-2 mountpoint match against /proc/mounts (POSIX sh, no substring matching).
is_mounted() {
  _im_target="$1"
  _im_mounts_file="${2:-${PROC_MOUNTS:-/proc/mounts}}"
  [ -n "$_im_target" ] && [ -r "$_im_mounts_file" ] || return 1
  while IFS=' 	' read -r _im_src _im_mnt _im_rest || [ -n "$_im_mnt" ]; do
    if [ "$_im_mnt" = "$_im_target" ]; then
      return 0
    fi
  done < "$_im_mounts_file"
  return 1
}

ensure_mount() {
  _em_target="$1"
  shift
  if is_mounted "$_em_target"; then
    return 0
  fi
  _em_err=$(mkdir -p "$_em_target" 2>&1) || {
    boot_log "[BOOT] ERROR: mkdir -p $_em_target failed: $_em_err"
    return 1
  }
  _em_err=$(mount "$@" "$_em_target" 2>&1) || {
    boot_log "[BOOT] ERROR: mount $_em_target failed: $_em_err"
    return 1
  }
  return 0
}

verify_chroot_mounts() {
  _vcm_ch="${1:-$CH}"
  _vcm_mounts_file="${2:-${PROC_MOUNTS:-/proc/mounts}}"
  for _vcm_rel in proc sys dev dev/pts tmp data/misc/wifi/sockets; do
    _vcm_target="$_vcm_ch/$_vcm_rel"
    if ! is_mounted "$_vcm_target" "$_vcm_mounts_file"; then
      boot_log "[BOOT] ERROR: required chroot mount missing: $_vcm_target"
      return 1
    fi
  done
  return 0
}

# --- prepare chroot kernel interfaces (ordered, verified, fail-closed) ---
prep() {
  if ! verify_trusted_dir "$CH" 0; then
    boot_log "[BOOT] REFUSED prep: $TRUST_ERR"
    return 1
  fi

  ensure_mount "$CH/proc" -t proc proc || return 1
  ensure_mount "$CH/sys" -t sysfs sysfs || return 1
  ensure_mount "$CH/dev" -o bind /dev || return 1
  # Create and mount $CH/dev/pts only after /dev is bind-mounted onto $CH/dev.
  ensure_mount "$CH/dev/pts" -t devpts devpts || return 1
  ensure_mount "$CH/tmp" -t tmpfs tmpfs || return 1
  ensure_mount "$CH/data/misc/wifi/sockets" -o bind /data/misc/wifi/sockets || return 1

  verify_chroot_mounts "$CH" || return 1
  return 0
}

# --- supervise Android host-side services (ble_poll.sh and deckkiosk) ---
supervise_host_services() {
  if ! pgrep -f ble_poll.sh >/dev/null 2>&1; then
    _shs_ble="$DECK_DIR/ble_poll.sh"
    if check_ble_poll_target "$_shs_ble" "$LEGACY_BLE_SCRIPT" 0; then
      if prepare_host_log; then
        setsid "$ANDROID_SH" "$_shs_ble" >> "$HOST_LOG" 2>&1 </dev/null &
      else
        setsid "$ANDROID_SH" "$_shs_ble" >/dev/null 2>&1 </dev/null &
      fi
      boot_log "[BOOT] relaunched ble_poll pid=$!"
    else
      boot_log "[BOOT] REFUSED $_shs_ble: $TRUST_ERR"
    fi
  fi

  if ! pgrep -f com.local.deckkiosk >/dev/null 2>&1; then
    _shs_am_err=$("$ANDROID_AM" start -n com.local.deckkiosk/.MainActivity 2>&1) || {
      boot_log "[BOOT] ERROR: kiosk relaunch failed: $_shs_am_err"
    }
    sleep "$KIOSK_RELAUNCH_SLEEP"
    boot_log "[BOOT] kiosk check relaunch pid=$(pgrep -f com.local.deckkiosk 2>/dev/null | head -n 1)"
  fi
}

supervise_once() {
  if ! verify_chroot_paths "$CH" 0; then
    printf '[BOOT] REFUSED chroot: %s\n' "$TRUST_ERR" >&2
  elif ! prep; then
    boot_log "[BOOT] ERROR: chroot mounts unavailable; skipping chroot daemon launches"
  else
    if ! pgrep -f deck_watchdog.sh >/dev/null 2>&1; then
      if verify_trusted_script "$DECK_DIR/deck_watchdog.sh" 0; then
        if prepare_host_log; then
          chroot "$CH" /bin/sh -c "export PATH=/usr/bin:/bin:/usr/sbin:/sbin; setsid /bin/sh /root/deck/deck_watchdog.sh >> $CHROOT_LOG 2>&1 </dev/null &"
        else
          chroot "$CH" /bin/sh -c 'export PATH=/usr/bin:/bin:/usr/sbin:/sbin; setsid /bin/sh /root/deck/deck_watchdog.sh >/dev/null 2>&1 </dev/null &'
        fi
        boot_log "[BOOT] deck watchdog (re)launched"
      else
        boot_log "[BOOT] REFUSED deck_watchdog.sh: $TRUST_ERR"
      fi
    fi

    # chroot sshd keepalive
    if ! pgrep -f "sshd -p 2222" >/dev/null 2>&1; then
      if prepare_host_log; then
        chroot "$CH" /usr/sbin/sshd -p 2222 2>>"$HOST_LOG"
      else
        chroot "$CH" /usr/sbin/sshd -p 2222 2>/dev/null
      fi
    fi
  fi

  supervise_host_services
}

main_loop() {
  echo 1000000 > /sys/class/power_supply/usb/input_current_max 2>/dev/null
  export PATH=/system/bin:$PATH

  # --- supervise chroot watchdog, sshd, and Android host services ---
  while true; do
    supervise_once
    sleep 20
  done
}

if [ "${DECK_BOOT_LIB_ONLY:-0}" != "1" ]; then
  main_loop
fi