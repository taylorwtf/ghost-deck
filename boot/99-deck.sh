#!/system/bin/sh
# 99-deck.sh - Magisk service.d boot hook: prepare chroot mounts, then supervise deck watchdog.

CH=/data/local/linux
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
CHROOT_LOG="/root/deck/logs/deck.log"
LOG_MAX_BYTES="${DECK_LOG_MAX_BYTES:-5242880}"
BACKOFF_INITIAL=20
BACKOFF_MAX=300
BACKOFF_STABILITY=120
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
  _out=$(stat -c '%s' "$_path" 2>/dev/null) || _out=$(stat -f '%z' "$_path" 2>/dev/null) || return 1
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

boot_log() {
  _msg="$1"
  if prepare_host_log; then
    rotate_log "$HOST_LOG" 0 "$LOG_MAX_BYTES" || true
    printf '%s\n' "$_msg" >> "$HOST_LOG"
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

# --- prepare chroot kernel interfaces (idempotent) ---
prep() {
  verify_trusted_dir "$CH" 0 || return 1
  grep -q " $CH/proc " /proc/mounts 2>/dev/null || { mkdir -p "$CH/proc"; mount -t proc proc "$CH/proc" 2>/dev/null; }
  grep -q " $CH/dev " /proc/mounts 2>/dev/null || { mkdir -p "$CH/dev/pts"; mount -o bind /dev "$CH/dev" 2>/dev/null; }
  grep -q " $CH/dev/pts " /proc/mounts 2>/dev/null || mount -t devpts devpts "$CH/dev/pts" 2>/dev/null
  mkdir -p "$CH/data/misc/wifi/sockets"
  grep -q "linux/data/misc/wifi/sockets" /proc/mounts 2>/dev/null || mount -o bind /data/misc/wifi/sockets "$CH/data/misc/wifi/sockets" 2>/dev/null
}

boot_tick() {
  _now="${1:-$(date +%s)}"
  if ! verify_chroot_paths "$CH" 0; then
    printf '[BOOT] REFUSED chroot: %s\n' "$TRUST_ERR" >&2
    return 1
  fi

  prep
  if prepare_host_log; then
    rotate_log "$HOST_LOG" 0 "$LOG_MAX_BYTES" || true
  fi

  if pgrep -f deck_watchdog.sh >/dev/null 2>&1; then
    backoff_mark_alive "deck_watchdog" "$_now"
  elif backoff_can_launch "deck_watchdog" "$_now"; then
    if verify_trusted_script "$DECK_DIR/deck_watchdog.sh" 0; then
      if prepare_host_log; then
        rotate_log "$HOST_LOG" 0 "$LOG_MAX_BYTES" || true
        chroot "$CH" /bin/sh -c "export PATH=/usr/bin:/bin:/usr/sbin:/sbin; setsid /bin/sh /root/deck/deck_watchdog.sh >> $CHROOT_LOG 2>&1 </dev/null &"
      else
        chroot "$CH" /bin/sh -c 'export PATH=/usr/bin:/bin:/usr/sbin:/sbin; setsid /bin/sh /root/deck/deck_watchdog.sh >/dev/null 2>&1 </dev/null &'
      fi
      backoff_record_launch "deck_watchdog" "$_now"
      boot_log "[BOOT] deck watchdog (re)launched"
    else
      boot_log "[BOOT] REFUSED deck_watchdog.sh: $TRUST_ERR"
    fi
  fi

  # chroot sshd keepalive
  if pgrep -f "sshd -p 2222" >/dev/null 2>&1; then
    backoff_mark_alive "sshd" "$_now"
  elif backoff_can_launch "sshd" "$_now"; then
    if prepare_host_log; then
      rotate_log "$HOST_LOG" 0 "$LOG_MAX_BYTES" || true
      chroot "$CH" /usr/sbin/sshd -p 2222 2>>"$HOST_LOG"
    else
      chroot "$CH" /usr/sbin/sshd -p 2222 2>/dev/null
    fi
    backoff_record_launch "sshd" "$_now"
  fi
  return 0
}

main_loop() {
  echo 1000000 > /sys/class/power_supply/usb/input_current_max 2>/dev/null
  export PATH=/system/bin:$PATH

  prep || printf '[BOOT] REFUSED prep: %s\n' "$TRUST_ERR" >&2

  # --- supervise the deck watchdog ---
  while true; do
    boot_tick || true
    sleep 20
  done
}

if [ "${DECK_BOOT_LIB_ONLY:-0}" != "1" ]; then
  main_loop
fi