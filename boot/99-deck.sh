#!/system/bin/sh
# 99-deck.sh - Magisk service.d boot hook: prepare chroot mounts, then supervise deck watchdog.

CH=/data/local/linux
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
CHROOT_LOG="/root/deck/logs/deck.log"
TRUST_ERR=""

if [ -n "${DECK_TRUST_LIB:-}" ]; then
  _trust_lib="$DECK_TRUST_LIB"
else
  _trust_lib="/data/adb/service.d/trust_lib.sh"
  if [ "${DECK_BOOT_LIB_ONLY:-0}" = "1" ] && [ ! -e "$_trust_lib" ] && [ ! -L "$_trust_lib" ]; then
    _script_dir=$(dirname -- "$0" 2>/dev/null)
    if [ -f "$_script_dir/../shared/trust_lib.sh" ] && [ ! -L "$_script_dir/../shared/trust_lib.sh" ]; then
      _trust_lib="$_script_dir/../shared/trust_lib.sh"
    elif [ -f "./shared/trust_lib.sh" ] && [ ! -L "./shared/trust_lib.sh" ]; then
      _trust_lib="./shared/trust_lib.sh"
    fi
  fi
fi

# Minimal inline fail-closed guard before sourcing trust_lib.sh.
if [ -z "$_trust_lib" ] || [ -L "$_trust_lib" ] || [ ! -f "$_trust_lib" ] || [ ! -r "$_trust_lib" ]; then
  printf '[BOOT] REFUSED trust_lib.sh: %s is missing, a symlink, or not a regular file\n' "${_trust_lib:-<empty>}" >&2
  if [ "${DECK_BOOT_LIB_ONLY:-0}" = "1" ]; then
    return 1 2>/dev/null || exit 1
  fi
  exit 1
fi
# shellcheck source=../shared/trust_lib.sh
. "$_trust_lib"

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

# --- prepare chroot kernel interfaces (idempotent) ---
prep() {
  verify_trusted_dir "$CH" 0 || return 1
  grep -q " $CH/proc " /proc/mounts 2>/dev/null || { mkdir -p "$CH/proc"; mount -t proc proc "$CH/proc" 2>/dev/null; }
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