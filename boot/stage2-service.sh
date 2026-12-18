#!/system/bin/sh
# Stage2 boot hook: wait for chroot deck, evict factory diag holder, start lte_watch
EDGE_CORE_DIR="${EDGE_CORE_DIR:-/data/adb/edge-core}"
STAGE2_LOG="${STAGE2_LOG:-$EDGE_CORE_DIR/stage2-boot.log}"
STAGE2_LOG_MAX_BYTES="${STAGE2_LOG_MAX_BYTES:-1048576}"
STAGE2_LOG_MAX_BACKUPS="${STAGE2_LOG_MAX_BACKUPS:-3}"
CH="${CH:-/data/local/linux}"
DECK_LOG_DIR="${DECK_LOG_DIR:-$CH/root/deck/logs}"
HOST_DECK_LOG="${HOST_DECK_LOG:-$DECK_LOG_DIR/deck.log}"
LOG_MAX_BYTES="${LOG_MAX_BYTES:-2097152}"
LOG_MAX_BACKUPS="${LOG_MAX_BACKUPS:-3}"
KMSG="${KMSG:-/dev/kmsg}"
PROC_MOUNTS="${PROC_MOUNTS:-/proc/mounts}"

kmsg_log() {
  _msg="$1"
  if [ -n "$KMSG" ] && [ -w "$KMSG" ]; then
    printf '[ghost-deck] %s\n' "$_msg" >> "$KMSG" 2>/dev/null || true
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

stage2_log() {
  _msg="$1"
  kmsg_log "[STAGE2] $_msg"
  printf '%s\n' "$_msg"
}

stage2_main() {
  if [ ! -e "$EDGE_CORE_DIR" ] && [ ! -L "$EDGE_CORE_DIR" ]; then
    mkdir -p "$EDGE_CORE_DIR" 2>/dev/null && chmod 700 "$EDGE_CORE_DIR" 2>/dev/null || true
  fi

  if [ -d "$EDGE_CORE_DIR" ] && [ ! -L "$EDGE_CORE_DIR" ] && [ ! -L "$STAGE2_LOG" ]; then
    rotate_log "$STAGE2_LOG" "$STAGE2_LOG_MAX_BYTES" "$STAGE2_LOG_MAX_BACKUPS"
    exec >>"$STAGE2_LOG" 2>&1
  else
    kmsg_log "[STAGE2] WARNING: unable to prepare $STAGE2_LOG; logging to kmsg/stderr only"
  fi

  stage2_log "==== stage2 service $(date -u '+%F %T') ===="
  sync 2>/dev/null || true

  if [ ! -e "$DECK_LOG_DIR" ] && [ ! -L "$DECK_LOG_DIR" ]; then
    mkdir -p "$DECK_LOG_DIR" 2>/dev/null && chmod 700 "$DECK_LOG_DIR" 2>/dev/null || true
  fi
  rotate_log "$HOST_DECK_LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS"

  mkdir -p "$CH/data/misc/wifi/sockets"
  grep -q 'linux/data/misc/wifi/sockets' "$PROC_MOUNTS" 2>/dev/null || mount -o bind /data/misc/wifi/sockets "$CH/data/misc/wifi/sockets"
  i=0; while [ $i -lt 90 ] && ! netstat -tln 2>/dev/null | grep -q ':8400 '; do sleep 2; i=$((i+1)); done
  pkill -f hq_ftm 2>/dev/null
  if ! netstat -tln 2>/dev/null | grep -q ':9999 '; then
    setsid sh -c "chroot \"$CH\" /usr/bin/python3 -u /root/deck/lte/lte_watch.py >> \"$HOST_DECK_LOG\" 2>&1" </dev/null >/dev/null 2>&1 &
    stage2_log "lte_watch launched pid=$!"
  else
    stage2_log "lte_watch already up (9999 listening)"
  fi
  pgrep -f rf_collector >/dev/null || {
    setsid sh -c "chroot \"$CH\" /usr/bin/python3 -u /root/deck/rf_collector.py >> \"$HOST_DECK_LOG\" 2>&1" </dev/null >/dev/null 2>&1 &
    stage2_log "rf_collector launched pid=$!"
  }
  pgrep -f rf_watchdog >/dev/null || {
    setsid sh -c "chroot \"$CH\" /usr/bin/python3 -u /root/deck/rf_watchdog.py >> \"$HOST_DECK_LOG\" 2>&1" </dev/null >/dev/null 2>&1 &
    stage2_log "rf_watchdog launched pid=$!"
  }
  pgrep -f usb_pull >/dev/null || {
    setsid sh -c "chroot \"$CH\" /usr/bin/python3 -u /root/deck/usb_pull.py >> \"$HOST_DECK_LOG\" 2>&1" </dev/null >/dev/null 2>&1 &
    stage2_log "usb_pull launched pid=$!"
  }

  pgrep -f lte_decode >/dev/null || {
    setsid sh -c "chroot \"$CH\" /usr/bin/python3 -u /root/deck/lte_decode.py >> \"$HOST_DECK_LOG\" 2>&1" </dev/null >/dev/null 2>&1 &
    stage2_log "lte_decode launched pid=$!"
  }

  setsid sh -c "chroot \"$CH\" /usr/bin/python3 -u /root/deck/deck_supervisor.py >> \"$HOST_DECK_LOG\" 2>&1" </dev/null >/dev/null 2>&1 &
  stage2_log "deck_supervisor launched pid=$!"

  chroot "$CH" sh /root/deck/launch_keep.sh
  pgrep -f com.local.deckkiosk >/dev/null 2>&1 || am start -n com.local.deckkiosk/.MainActivity
  stage2_log "stage2 service complete"
  sync 2>/dev/null || true
}

if [ "${DECK_STAGE2_LIB_ONLY:-0}" != "1" ]; then
  stage2_main
fi
