#!/system/bin/sh
# Stage2 boot hook: wait for chroot deck, evict factory diag holder, start lte_watch

_STAGE2_SCRIPT_DIR=$(dirname "$0")
_BOOT_LIB="${DECK_BOOT_LIB:-}"
if [ -z "$_BOOT_LIB" ]; then
  if [ -f "$_STAGE2_SCRIPT_DIR/99-deck.sh" ]; then
    _BOOT_LIB="$_STAGE2_SCRIPT_DIR/99-deck.sh"
  elif [ -f "/data/adb/service.d/99-deck.sh" ]; then
    _BOOT_LIB="/data/adb/service.d/99-deck.sh"
  fi
fi

if [ -z "$_BOOT_LIB" ] || [ ! -f "$_BOOT_LIB" ]; then
  printf '[STAGE2] REFUSED: 99-deck.sh trust library not found\n' >&2
  exit 1
fi

DECK_BOOT_LIB_ONLY=1
# shellcheck source=./99-deck.sh
. "$_BOOT_LIB"

LAUNCHED_PID=""

stage2_prepare_log() {
  _ch="${1:-$CH}"
  _expected_uid="${2:-0}"
  _log_dir="$_ch/root/deck/logs"
  _host_log="$_log_dir/deck.log"

  verify_chroot_paths "$_ch" "$_expected_uid" || return 1
  if [ ! -e "$_log_dir" ] && [ ! -L "$_log_dir" ]; then
    mkdir -p "$_log_dir" 2>/dev/null && chmod 700 "$_log_dir" 2>/dev/null
  fi
  verify_trusted_dir "$_log_dir" "$_expected_uid" || return 1
  verify_trusted_log "$_host_log" "$_expected_uid"
}

stage2_launch_daemon() {
  _script="$1"
  _ch="${2:-$CH}"
  _expected_uid="${3:-0}"
  _host_log="$_ch/root/deck/logs/deck.log"
  LAUNCHED_PID=""

  if ! verify_chroot_paths "$_ch" "$_expected_uid"; then
    printf '[STAGE2] REFUSED chroot for %s: %s\n' "$_script" "$TRUST_ERR" >&2
    return 1
  fi

  if stage2_prepare_log "$_ch" "$_expected_uid"; then
    setsid sh -c 'chroot "$1" /usr/bin/python3 -u "$2" >> "$3" 2>&1' _ "$_ch" "$_script" "$_host_log" </dev/null >/dev/null 2>&1 &
  else
    printf '[STAGE2] WARNING: log %s untrusted (%s); redirecting %s to /dev/null\n' "$_host_log" "$TRUST_ERR" "$_script" >&2
    setsid sh -c 'chroot "$1" /usr/bin/python3 -u "$2" >/dev/null 2>&1' _ "$_ch" "$_script" </dev/null >/dev/null 2>&1 &
  fi
  LAUNCHED_PID=$!
  return 0
}

main() {
  exec >>/data/adb/edge-core/stage2-boot.log 2>&1
  echo "==== stage2 service $(date -u '+%F %T') ===="

  if ! verify_chroot_paths "$CH" 0; then
    printf '[STAGE2] REFUSED chroot %s: %s\n' "$CH" "$TRUST_ERR" >&2
    exit 1
  fi

  mkdir -p "$CH/data/misc/wifi/sockets"
  grep -q 'linux/data/misc/wifi/sockets' /proc/mounts || mount -o bind /data/misc/wifi/sockets "$CH/data/misc/wifi/sockets"
  i=0; while [ $i -lt 90 ] && ! netstat -tln 2>/dev/null | grep -q ':8400 '; do sleep 2; i=$((i+1)); done
  pkill -f hq_ftm 2>/dev/null

  if ! netstat -tln 2>/dev/null | grep -q ':9999 '; then
    if stage2_launch_daemon /root/deck/lte/lte_watch.py "$CH" 0; then
      echo "lte_watch launched pid=$LAUNCHED_PID"
    fi
  else
    echo "lte_watch already up (9999 listening)"
  fi

  pgrep -f rf_collector >/dev/null || {
    if stage2_launch_daemon /root/deck/rf_collector.py "$CH" 0; then
      echo "rf_collector launched pid=$LAUNCHED_PID"
    fi
  }
  pgrep -f rf_watchdog >/dev/null || {
    if stage2_launch_daemon /root/deck/rf_watchdog.py "$CH" 0; then
      echo "rf_watchdog launched pid=$LAUNCHED_PID"
    fi
  }
  pgrep -f usb_pull >/dev/null || {
    if stage2_launch_daemon /root/deck/usb_pull.py "$CH" 0; then
      echo "usb_pull launched pid=$LAUNCHED_PID"
    fi
  }
  pgrep -f lte_decode >/dev/null || {
    if stage2_launch_daemon /root/deck/lte_decode.py "$CH" 0; then
      echo "lte_decode launched pid=$LAUNCHED_PID"
    fi
  }

  stage2_launch_daemon /root/deck/deck_supervisor.py "$CH" 0

  if verify_chroot_paths "$CH" 0; then
    chroot "$CH" sh /root/deck/launch_keep.sh
  else
    printf '[STAGE2] REFUSED launch_keep.sh: %s\n' "$TRUST_ERR" >&2
  fi
  pgrep -f com.local.deckkiosk >/dev/null 2>&1 || am start -n com.local.deckkiosk/.MainActivity
}

if [ "${DECK_STAGE2_LIB_ONLY:-0}" != "1" ]; then
  main
fi
