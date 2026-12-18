#!/system/bin/sh
# Stage2 boot hook: wait for chroot deck, evict factory diag holder, start lte_watch
_stage2_env="${DECK_ENV_SH:-${DECK_CHROOT_DIR:-/data/local/linux}${DECK_DIR:-/root/deck}/deck_env.sh}"
if [ ! -f "$_stage2_env" ] && [ -f "$(dirname "$0")/../deck/deck_env.sh" ]; then
  _stage2_env="$(dirname "$0")/../deck/deck_env.sh"
fi
if [ -f "$_stage2_env" ]; then
  # shellcheck source=../deck/deck_env.sh
  . "$_stage2_env"
fi
: "${DECK_DIR:=/root/deck}"
: "${DECK_DATA_DIR:=/data/local}"
: "${DECK_STATE_DIR:=/data/adb/edge-core}"
: "${DECK_CHROOT_DIR:=/data/local/linux}"

exec >>"$DECK_STATE_DIR/stage2-boot.log" 2>&1
echo "==== stage2 service $(date -u '+%F %T') ===="
mkdir -p "$DECK_CHROOT_DIR/data/misc/wifi/sockets"
grep -q 'linux/data/misc/wifi/sockets' /proc/mounts || mount -o bind /data/misc/wifi/sockets "$DECK_CHROOT_DIR/data/misc/wifi/sockets"
i=0; while [ $i -lt 90 ] && ! netstat -tln 2>/dev/null | grep -q ':8400 '; do sleep 2; i=$((i+1)); done
pkill -f hq_ftm 2>/dev/null
if ! netstat -tln 2>/dev/null | grep -q ':9999 '; then
  setsid sh -c "chroot \"$DECK_CHROOT_DIR\" /usr/bin/python3 -u \"$DECK_DIR/lte/lte_watch.py\" >> \"$DECK_DATA_DIR/deck.log\" 2>&1" </dev/null >/dev/null 2>&1 &
  echo "lte_watch launched pid=$!"
else
  echo "lte_watch already up (9999 listening)"
fi
pgrep -f rf_collector >/dev/null || {
  setsid sh -c "chroot \"$DECK_CHROOT_DIR\" /usr/bin/python3 -u \"$DECK_DIR/rf_collector.py\" >> \"$DECK_DATA_DIR/deck.log\" 2>&1" </dev/null >/dev/null 2>&1 &
  echo "rf_collector launched pid=$!"
}
pgrep -f rf_watchdog >/dev/null || {
  setsid sh -c "chroot \"$DECK_CHROOT_DIR\" /usr/bin/python3 -u \"$DECK_DIR/rf_watchdog.py\" >> \"$DECK_DATA_DIR/deck.log\" 2>&1" </dev/null >/dev/null 2>&1 &
  echo "rf_watchdog launched pid=$!"
}
pgrep -f usb_pull >/dev/null || {
  setsid sh -c "chroot \"$DECK_CHROOT_DIR\" /usr/bin/python3 -u \"$DECK_DIR/usb_pull.py\" >> \"$DECK_DATA_DIR/deck.log\" 2>&1" </dev/null >/dev/null 2>&1 &
  echo "usb_pull launched pid=$!"
}

pgrep -f lte_decode >/dev/null || {
  setsid sh -c "chroot \"$DECK_CHROOT_DIR\" /usr/bin/python3 -u \"$DECK_DIR/lte_decode.py\" >> \"$DECK_DATA_DIR/deck.log\" 2>&1" </dev/null >/dev/null 2>&1 &
  echo "lte_decode launched pid=$!"
}

setsid sh -c "chroot \"$DECK_CHROOT_DIR\" /usr/bin/python3 -u \"$DECK_DIR/deck_supervisor.py\" >> \"$DECK_DATA_DIR/deck.log\" 2>&1" </dev/null >/dev/null 2>&1 &



chroot "$DECK_CHROOT_DIR" sh "$DECK_DIR/launch_keep.sh"
pgrep -f com.local.deckkiosk >/dev/null 2>&1 || am start -n com.local.deckkiosk/.MainActivity
