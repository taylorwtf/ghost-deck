#!/system/bin/sh
# Stage2 boot hook: wait for chroot deck, evict factory diag holder, start lte_watch
exec >>/data/adb/edge-core/stage2-boot.log 2>&1
echo "==== stage2 service $(date -u '+%F %T') ===="
mkdir -p /data/local/linux/data/misc/wifi/sockets
grep -q 'linux/data/misc/wifi/sockets' /proc/mounts || mount -o bind /data/misc/wifi/sockets /data/local/linux/data/misc/wifi/sockets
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
