#!/system/bin/sh
# Stage2 boot hook: wait for chroot deck, evict factory diag holder, start lte_watch
STAGE2_LOG="/data/adb/edge-core/stage2-boot.log"
DECK_LOG="/data/local/deck.log"
LOG_MAX_BYTES="${DECK_LOG_MAX_BYTES:-5242880}"

get_size() {
  _path="$1"
  _out=$(stat -c '%s' "$_path" 2>/dev/null) || _out=$(stat -f '%z' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

# Copy-truncate rotate a log file when size >= max_bytes.
# Preserves open O_APPEND file descriptors and keeps at most .1 and .2 archives.
rotate_log() {
  _log="$1"
  _max_bytes="${2:-$LOG_MAX_BYTES}"

  if [ -z "$_log" ] || [ -L "$_log" ]; then
    return 1
  fi
  if [ ! -e "$_log" ]; then
    return 0
  fi
  if [ ! -f "$_log" ]; then
    return 1
  fi

  _size=$(get_size "$_log") || return 1
  if [ "$_size" -lt "$_max_bytes" ]; then
    return 0
  fi

  if [ -L "${_log}.1" ] || [ -L "${_log}.2" ]; then
    return 1
  fi
  if [ -e "${_log}.1" ] && [ ! -f "${_log}.1" ]; then
    return 1
  fi
  if [ -e "${_log}.2" ] && [ ! -f "${_log}.2" ]; then
    return 1
  fi

  if [ -e "${_log}.1" ]; then
    mv -f "${_log}.1" "${_log}.2" || return 1
  fi
  cp "$_log" "${_log}.1" || return 1
  chmod 600 "${_log}.1" 2>/dev/null || true
  : > "$_log" || return 1
  return 0
}

stage2_main() {
  rotate_log "$STAGE2_LOG" "$LOG_MAX_BYTES" || true
  exec >>"$STAGE2_LOG" 2>&1
  echo "==== stage2 service $(date -u '+%F %T') ===="
  mkdir -p /data/local/linux/data/misc/wifi/sockets
  grep -q 'linux/data/misc/wifi/sockets' /proc/mounts || mount -o bind /data/misc/wifi/sockets /data/local/linux/data/misc/wifi/sockets
  i=0; while [ $i -lt 90 ] && ! netstat -tln 2>/dev/null | grep -q ':8400 '; do sleep 2; i=$((i+1)); done
  pkill -f hq_ftm 2>/dev/null
  rotate_log "$DECK_LOG" "$LOG_MAX_BYTES" || true
  if ! netstat -tln 2>/dev/null | grep -q ':9999 '; then
    setsid sh -c 'chroot /data/local/linux /usr/bin/python3 -u /root/deck/lte/lte_watch.py >> /data/local/deck.log 2>&1' </dev/null >/dev/null 2>&1 &
    echo "lte_watch launched pid=$!"
  else
    echo "lte_watch already up (9999 listening)"
  fi
  pgrep -f rf_collector >/dev/null || {
    rotate_log "$DECK_LOG" "$LOG_MAX_BYTES" || true
    setsid sh -c 'chroot /data/local/linux /usr/bin/python3 -u /root/deck/rf_collector.py >> /data/local/deck.log 2>&1' </dev/null >/dev/null 2>&1 &
    echo "rf_collector launched pid=$!"
  }
  pgrep -f rf_watchdog >/dev/null || {
    rotate_log "$DECK_LOG" "$LOG_MAX_BYTES" || true
    setsid sh -c 'chroot /data/local/linux /usr/bin/python3 -u /root/deck/rf_watchdog.py >> /data/local/deck.log 2>&1' </dev/null >/dev/null 2>&1 &
    echo "rf_watchdog launched pid=$!"
  }
  pgrep -f usb_pull >/dev/null || {
    rotate_log "$DECK_LOG" "$LOG_MAX_BYTES" || true
    setsid sh -c 'chroot /data/local/linux /usr/bin/python3 -u /root/deck/usb_pull.py >> /data/local/deck.log 2>&1' </dev/null >/dev/null 2>&1 &
    echo "usb_pull launched pid=$!"
  }

  pgrep -f lte_decode >/dev/null || {
    rotate_log "$DECK_LOG" "$LOG_MAX_BYTES" || true
    setsid sh -c 'chroot /data/local/linux /usr/bin/python3 -u /root/deck/lte_decode.py >> /data/local/deck.log 2>&1' </dev/null >/dev/null 2>&1 &
    echo "lte_decode launched pid=$!"
  }

  rotate_log "$DECK_LOG" "$LOG_MAX_BYTES" || true
  setsid sh -c 'chroot /data/local/linux /usr/bin/python3 -u /root/deck/deck_supervisor.py >> /data/local/deck.log 2>&1' </dev/null >/dev/null 2>&1 &

  chroot /data/local/linux sh /root/deck/launch_keep.sh
  pgrep -f com.local.deckkiosk >/dev/null 2>&1 || am start -n com.local.deckkiosk/.MainActivity
}

if [ "${DECK_STAGE2_LIB_ONLY:-0}" != "1" ]; then
  stage2_main
fi
