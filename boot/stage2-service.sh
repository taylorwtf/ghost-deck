#!/system/bin/sh
# Stage2 boot hook: wait for chroot deck and verified mounts, evict factory diag holder, start lte_watch

CH="${CH:-/data/local/linux}"
PROC_MOUNTS="${PROC_MOUNTS:-/proc/mounts}"
STAGE2_LOG="${STAGE2_LOG:-/data/adb/edge-core/stage2-boot.log}"
STAGE2_MAX_WAIT_ITERS="${STAGE2_MAX_WAIT_ITERS:-90}"
STAGE2_WAIT_SLEEP="${STAGE2_WAIT_SLEEP:-2}"
STAGE2_MOUNT_ERR=""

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

verify_chroot_mounts() {
  _vcm_ch="${1:-$CH}"
  _vcm_mounts_file="${2:-${PROC_MOUNTS:-/proc/mounts}}"
  STAGE2_MOUNT_ERR=""
  for _vcm_rel in proc sys dev dev/pts tmp data/misc/wifi/sockets; do
    _vcm_target="$_vcm_ch/$_vcm_rel"
    if ! is_mounted "$_vcm_target" "$_vcm_mounts_file"; then
      STAGE2_MOUNT_ERR="$_vcm_target"
      return 1
    fi
  done
  return 0
}

is_deck_port_ready() {
  netstat -tln 2>/dev/null | grep -q ':8400 '
}

wait_for_chroot_ready() {
  _w_ch="${1:-$CH}"
  _w_mounts_file="${2:-${PROC_MOUNTS:-/proc/mounts}}"
  _w_i=0
  while [ "$_w_i" -lt "$STAGE2_MAX_WAIT_ITERS" ]; do
    if verify_chroot_mounts "$_w_ch" "$_w_mounts_file" && is_deck_port_ready; then
      return 0
    fi
    sleep "$STAGE2_WAIT_SLEEP"
    _w_i=$((_w_i + 1))
  done

  if verify_chroot_mounts "$_w_ch" "$_w_mounts_file" && is_deck_port_ready; then
    return 0
  fi

  _w_total=$((STAGE2_MAX_WAIT_ITERS * STAGE2_WAIT_SLEEP))
  if ! verify_chroot_mounts "$_w_ch" "$_w_mounts_file"; then
    echo "ERROR: stage2 timed out after ${_w_total}s: required chroot mount missing: $STAGE2_MOUNT_ERR"
  fi
  if ! is_deck_port_ready; then
    echo "ERROR: stage2 timed out after ${_w_total}s: deck port 8400 unreachable"
  fi
  return 1
}

stage2_main() {
  if [ -n "$STAGE2_LOG" ]; then
    exec >>"$STAGE2_LOG" 2>&1
  fi
  echo "==== stage2 service $(date -u '+%F %T') ===="

  if ! wait_for_chroot_ready "$CH" "$PROC_MOUNTS"; then
    echo "ERROR: aborting stage2 daemon launch due to unready chroot"
    return 1
  fi

  pkill -f hq_ftm 2>/dev/null
  if ! netstat -tln 2>/dev/null | grep -q ':9999 '; then
    setsid sh -c "chroot \"$CH\" /usr/bin/python3 -u /root/deck/lte/lte_watch.py >> /data/local/deck.log 2>&1" </dev/null >/dev/null 2>&1 &
    echo "lte_watch launched pid=$!"
  else
    echo "lte_watch already up (9999 listening)"
  fi
  pgrep -f rf_collector >/dev/null || {
    setsid sh -c "chroot \"$CH\" /usr/bin/python3 -u /root/deck/rf_collector.py >> /data/local/deck.log 2>&1" </dev/null >/dev/null 2>&1 &
    echo "rf_collector launched pid=$!"
  }
  pgrep -f rf_watchdog >/dev/null || {
    setsid sh -c "chroot \"$CH\" /usr/bin/python3 -u /root/deck/rf_watchdog.py >> /data/local/deck.log 2>&1" </dev/null >/dev/null 2>&1 &
    echo "rf_watchdog launched pid=$!"
  }
  pgrep -f usb_pull >/dev/null || {
    setsid sh -c "chroot \"$CH\" /usr/bin/python3 -u /root/deck/usb_pull.py >> /data/local/deck.log 2>&1" </dev/null >/dev/null 2>&1 &
    echo "usb_pull launched pid=$!"
  }

  pgrep -f lte_decode >/dev/null || {
    setsid sh -c "chroot \"$CH\" /usr/bin/python3 -u /root/deck/lte_decode.py >> /data/local/deck.log 2>&1" </dev/null >/dev/null 2>&1 &
    echo "lte_decode launched pid=$!"
  }

  setsid sh -c "chroot \"$CH\" /usr/bin/python3 -u /root/deck/deck_supervisor.py >> /data/local/deck.log 2>&1" </dev/null >/dev/null 2>&1 &

  chroot "$CH" sh /root/deck/launch_keep.sh
  pgrep -f com.local.deckkiosk >/dev/null 2>&1 || am start -n com.local.deckkiosk/.MainActivity
}

if [ "${DECK_STAGE2_LIB_ONLY:-0}" != "1" ]; then
  stage2_main || exit 1
fi
