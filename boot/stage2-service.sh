#!/system/bin/sh
# Stage2 boot hook: wait for chroot deck, evict factory diag holder, start lte_watch

CH="${CH:-/data/local/linux}"
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
CHROOT_LOG="/root/deck/logs/deck.log"
STAGE2_BOOT_LOG="${STAGE2_BOOT_LOG:-/data/adb/edge-core/stage2-boot.log}"
STAGE2_EXPECTED_UID="${STAGE2_EXPECTED_UID:-0}"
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
  _expected_uid="${2:-$STAGE2_EXPECTED_UID}"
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

verify_trusted_log() {
  _log="$1"
  _expected_uid="${2:-$STAGE2_EXPECTED_UID}"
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
  _expected_uid="${2:-$STAGE2_EXPECTED_UID}"
  verify_trusted_dir "$_ch" "$_expected_uid" || return 1
  verify_trusted_dir "$_ch/root/deck" "$_expected_uid" || return 1
  return 0
}

prepare_host_log() {
  verify_chroot_paths "$CH" "$STAGE2_EXPECTED_UID" || return 1
  if [ ! -e "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
    mkdir -p "$LOG_DIR" 2>/dev/null && chmod 700 "$LOG_DIR" 2>/dev/null
  fi
  verify_trusted_dir "$LOG_DIR" "$STAGE2_EXPECTED_UID" || return 1
  verify_trusted_log "$HOST_LOG" "$STAGE2_EXPECTED_UID"
}

launch_chroot_daemon() {
  _script="$1"
  _name="$2"
  if ! verify_chroot_paths "$CH" "$STAGE2_EXPECTED_UID"; then
    echo "[STAGE2] REFUSED $_name: $TRUST_ERR"
    return 1
  fi
  if prepare_host_log; then
    setsid chroot "$CH" /usr/bin/python3 -u "$_script" >> "$HOST_LOG" 2>&1 </dev/null &
  else
    echo "[STAGE2] WARNING: untrusted log $HOST_LOG ($TRUST_ERR); redirecting $_name to /dev/null"
    setsid chroot "$CH" /usr/bin/python3 -u "$_script" >/dev/null 2>&1 </dev/null &
  fi
  echo "$_name launched pid=$!"
}

stage2_main() {
  if [ -n "$STAGE2_BOOT_LOG" ]; then
    exec >>"$STAGE2_BOOT_LOG" 2>&1
  fi
  echo "==== stage2 service $(date -u '+%F %T') ===="
  mkdir -p "$CH/data/misc/wifi/sockets"
  grep -q 'linux/data/misc/wifi/sockets' /proc/mounts 2>/dev/null || mount -o bind /data/misc/wifi/sockets "$CH/data/misc/wifi/sockets" 2>/dev/null

  i=0
  while [ "$i" -lt "${STAGE2_WAIT_ITERS:-90}" ] && ! netstat -tln 2>/dev/null | grep -q ':8400 '; do
    sleep 2
    i=$((i + 1))
  done

  pkill -f '[h]q_ftm' 2>/dev/null

  if ! netstat -tln 2>/dev/null | grep -q ':9999 ' && ! pgrep -f '[l]te_watch[.]py' >/dev/null 2>&1; then
    launch_chroot_daemon /root/deck/lte/lte_watch.py lte_watch
  else
    echo "lte_watch already up (9999 listening)"
  fi

  pgrep -f '[r]f_collector[.]py' >/dev/null 2>&1 || launch_chroot_daemon /root/deck/rf_collector.py rf_collector
  pgrep -f '[r]f_watchdog[.]py' >/dev/null 2>&1 || launch_chroot_daemon /root/deck/rf_watchdog.py rf_watchdog
  pgrep -f '[u]sb_pull[.]py' >/dev/null 2>&1 || launch_chroot_daemon /root/deck/usb_pull.py usb_pull
  pgrep -f '[l]te_decode[.]py' >/dev/null 2>&1 || launch_chroot_daemon /root/deck/lte_decode.py lte_decode
  pgrep -f '[d]eck_supervisor[.]py' >/dev/null 2>&1 || launch_chroot_daemon /root/deck/deck_supervisor.py deck_supervisor

  if verify_chroot_paths "$CH" "$STAGE2_EXPECTED_UID"; then
    chroot "$CH" sh /root/deck/launch_keep.sh
  else
    echo "[STAGE2] REFUSED launch_keep.sh: $TRUST_ERR"
  fi

  pgrep -f '[c]om[.]local[.]deckkiosk' >/dev/null 2>&1 || am start -n com.local.deckkiosk/.MainActivity
}

if [ "${STAGE2_LIB_ONLY:-0}" != "1" ]; then
  stage2_main
fi
