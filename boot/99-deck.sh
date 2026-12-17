#!/system/bin/sh
# 99-deck.sh - Magisk service.d boot hook: prepare chroot mounts, then supervise deck watchdog.

CH=/data/local/linux
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
CHROOT_LOG="/root/deck/logs/deck.log"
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

# Verify $CH/sys is a trusted non-symlink directory and mount sysfs idempotently
# (read-write, with bind-mount fallback from /sys for Android 7.1.1 kernels).
ensure_chroot_sysfs() {
  _ch="${1:-$CH}"
  _expected_uid="${2:-0}"
  _mounts_file="${3:-${PROC_MOUNTS:-/proc/mounts}}"
  _sys_dir="$_ch/sys"
  TRUST_ERR=""

  verify_trusted_dir "$_ch" "$_expected_uid" || return 1

  if [ -L "$_sys_dir" ]; then
    TRUST_ERR="sysfs mount point $_sys_dir is a symlink"
    return 1
  fi
  if [ -e "$_sys_dir" ] && [ ! -d "$_sys_dir" ]; then
    TRUST_ERR="sysfs mount point $_sys_dir is not a directory"
    return 1
  fi
  if [ ! -e "$_sys_dir" ]; then
    mkdir -p "$_sys_dir" 2>/dev/null && chmod 755 "$_sys_dir" 2>/dev/null || {
      TRUST_ERR="failed to create sysfs mount point $_sys_dir"
      return 1
    }
  fi

  verify_trusted_dir "$_sys_dir" "$_expected_uid" || return 1

  if grep -Fq " $_sys_dir " "$_mounts_file" 2>/dev/null; then
    return 0
  fi

  mount -t sysfs sysfs "$_sys_dir" 2>/dev/null || mount -o bind /sys "$_sys_dir" 2>/dev/null || {
    TRUST_ERR="failed to mount sysfs at $_sys_dir"
    return 1
  }
  return 0
}

# --- prepare chroot kernel interfaces (idempotent) ---
prep() {
  verify_trusted_dir "$CH" 0 || return 1
  grep -q " $CH/proc " /proc/mounts 2>/dev/null || { mkdir -p "$CH/proc"; mount -t proc proc "$CH/proc" 2>/dev/null; }
  ensure_chroot_sysfs "$CH" 0 || boot_log "[BOOT] REFUSED sysfs mount: $TRUST_ERR"
  grep -q " $CH/dev " /proc/mounts 2>/dev/null || { mkdir -p "$CH/dev/pts"; mount -o bind /dev "$CH/dev" 2>/dev/null; }
  grep -q " $CH/dev/pts " /proc/mounts 2>/dev/null || mount -t devpts devpts "$CH/dev/pts" 2>/dev/null
  mkdir -p "$CH/data/misc/wifi/sockets"
  grep -q "linux/data/misc/wifi/sockets" /proc/mounts 2>/dev/null || mount -o bind /data/misc/wifi/sockets "$CH/data/misc/wifi/sockets" 2>/dev/null
}

main_loop() {
  echo 1000000 > /sys/class/power_supply/usb/input_current_max 2>/dev/null
  export PATH=/system/bin:$PATH

  prep || printf '[BOOT] REFUSED prep: %s\n' "$TRUST_ERR" >&2

  # --- supervise the deck watchdog ---
  while true; do
    if ! verify_chroot_paths "$CH" 0; then
      printf '[BOOT] REFUSED chroot: %s\n' "$TRUST_ERR" >&2
      sleep 20
      continue
    fi

    prep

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

    sleep 20
  done
}

if [ "${DECK_BOOT_LIB_ONLY:-0}" != "1" ]; then
  main_loop
fi