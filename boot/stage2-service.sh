#!/system/bin/sh
# Stage2 boot hook: wait for chroot deck, evict factory diag holder, start lte_watch
if [ "${STAGE2_NO_EXEC_LOG:-0}" != "1" ]; then
  exec >>/data/adb/edge-core/stage2-boot.log 2>&1
fi
echo "==== stage2 service $(date -u '+%F %T') ===="
DECK_BOOT_LIB="${DECK_BOOT_LIB:-/data/adb/service.d/99-deck.sh}"
WIFI_SOCKETS_SRC="${WIFI_SOCKETS_SRC:-/data/misc/wifi/sockets}"
WIFI_SOCKETS_DST="${WIFI_SOCKETS_DST:-/data/local/linux/data/misc/wifi/sockets}"
_s2_mkdir_err=$(mkdir -p "$WIFI_SOCKETS_DST" 2>&1)
_s2_mkdir_rc=$?
if [ "$_s2_mkdir_rc" -ne 0 ]; then
  _s2_mkdir_err=$(printf '%s' "$_s2_mkdir_err" | tr '\r\n' '  ')
  echo "[STAGE2] WARN: failed to create $WIFI_SOCKETS_DST (rc=$_s2_mkdir_rc: ${_s2_mkdir_err:-no stderr})"
elif [ -r "$DECK_BOOT_LIB" ]; then
  DECK_BOOT_LIB_ONLY=1
  # shellcheck source=./99-deck.sh
  . "$DECK_BOOT_LIB"
  if ! mount_with_retry "$WIFI_SOCKETS_DST" optional -o bind "$WIFI_SOCKETS_SRC" "$WIFI_SOCKETS_DST"; then
    echo "[STAGE2] WARN: wifi sockets bind mount degraded: ${MOUNT_ERR:-unknown error}"
  fi
else
  _s2_mounts="${PROC_MOUNTS:-/proc/mounts}"
  _s2_mounted=0
  if [ -r "$_s2_mounts" ]; then
    _s2_mnt=""
    while IFS=' 	' read -r _s2_src _s2_mnt _s2_rest || [ -n "${_s2_mnt:-}" ]; do
      if [ "${_s2_mnt:-}" = "$WIFI_SOCKETS_DST" ]; then
        _s2_mounted=1
        break
      fi
      _s2_mnt=""
    done < "$_s2_mounts"
  fi
  if [ "$_s2_mounted" -eq 0 ]; then
    _s2_err=$(mount -o bind "$WIFI_SOCKETS_SRC" "$WIFI_SOCKETS_DST" 2>&1)
    _s2_rc=$?
    if [ "$_s2_rc" -ne 0 ]; then
      _s2_err=$(printf '%s' "$_s2_err" | tr '\r\n' '  ')
      echo "[STAGE2] WARN: wifi sockets bind mount failed (rc=$_s2_rc: ${_s2_err:-no stderr})"
    else
      _s2_mounted=0
      if [ -r "$_s2_mounts" ]; then
        _s2_mnt=""
        while IFS=' 	' read -r _s2_src _s2_mnt _s2_rest || [ -n "${_s2_mnt:-}" ]; do
          if [ "${_s2_mnt:-}" = "$WIFI_SOCKETS_DST" ]; then
            _s2_mounted=1
            break
          fi
          _s2_mnt=""
        done < "$_s2_mounts"
      fi
      if [ "$_s2_mounted" -eq 0 ]; then
        echo "[STAGE2] WARN: wifi sockets bind mount exited 0 but $WIFI_SOCKETS_DST not found in $_s2_mounts"
      fi
    fi
  fi
fi
if [ "${STAGE2_MOUNT_ONLY:-0}" = "1" ]; then
  exit 0
fi
i=0; while [ $i -lt 90 ] && ! netstat -tln 2>/dev/null | grep -q ':8400 '; do sleep 2; i=$((i+1)); done
pkill -f hq_ftm 2>/dev/null
if ! netstat -tln 2>/dev/null | grep -q ':9999 '; then
  setsid sh -c 'chroot /data/local/linux /usr/bin/python3 -u /root/deck/lte/lte_watch.py >> /data/local/deck.log 2>&1' </dev/null >/dev/null 2>&1 &
  echo "lte_watch launched pid=$!"
else
  echo "lte_watch already up (9999 listening)"
fi
pgrep -f rf_collector >/dev/null || {
  setsid sh -c 'chroot /data/local/linux /usr/bin/python3 -u /root/deck/rf_collector.py >> /data/local/deck.log 2>&1' </dev/null >/dev/null 2>&1 &
  echo "rf_collector launched pid=$!"
}
pgrep -f rf_watchdog >/dev/null || {
  setsid sh -c 'chroot /data/local/linux /usr/bin/python3 -u /root/deck/rf_watchdog.py >> /data/local/deck.log 2>&1' </dev/null >/dev/null 2>&1 &
  echo "rf_watchdog launched pid=$!"
}
pgrep -f usb_pull >/dev/null || {
  setsid sh -c 'chroot /data/local/linux /usr/bin/python3 -u /root/deck/usb_pull.py >> /data/local/deck.log 2>&1' </dev/null >/dev/null 2>&1 &
  echo "usb_pull launched pid=$!"
}

pgrep -f lte_decode >/dev/null || {
  setsid sh -c 'chroot /data/local/linux /usr/bin/python3 -u /root/deck/lte_decode.py >> /data/local/deck.log 2>&1' </dev/null >/dev/null 2>&1 &
  echo "lte_decode launched pid=$!"
}

setsid sh -c 'chroot /data/local/linux /usr/bin/python3 -u /root/deck/deck_supervisor.py >> /data/local/deck.log 2>&1' </dev/null >/dev/null 2>&1 &



chroot /data/local/linux sh /root/deck/launch_keep.sh
pgrep -f com.local.deckkiosk >/dev/null 2>&1 || am start -n com.local.deckkiosk/.MainActivity
