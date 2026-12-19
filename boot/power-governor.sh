#!/system/bin/sh
# power-governor.sh - graceful battery degradation for the deck.
# The i9 USB port caps at ~1A and the always-on stack draws more, so the
# battery net-drains even plugged in. Shed load by tier instead of brownout.
# Tiers (capacity %): <15 shed UI, <8 shed non-critical daemons. Restore >=22.
# Coordinated with kiosk-watch.sh via /data/adb/sentinel-core/shed_ui flag.
CH=/data/local/linux
B=/sys/class/power_supply/battery
PKG=com.local.deckkiosk
LOG=/data/adb/sentinel-core/power-governor.log
log(){ printf '%s %s\n' "$(date '+%F %T')" "$*" >> "$LOG" 2>/dev/null; }
shed_ui=0; shed_daemons=0
while true; do
  cap=$(cat $B/capacity 2>/dev/null); [ -z "$cap" ] && { sleep 60; continue; }
  case "$cap" in ''|*[!0-9]*) sleep 60; continue;; esac
  if [ "$cap" -lt 15 ] && [ "$shed_ui" -eq 0 ]; then
    log "cap=$cap shed_ui: sleep screen + force-stop $PKG"
    input keyevent 26 >/dev/null 2>&1
    am force-stop "$PKG" >/dev/null 2>&1
    touch /data/adb/sentinel-core/shed_ui
    shed_ui=1
  fi
  if [ "$cap" -lt 8 ] && [ "$shed_daemons" -eq 0 ]; then
    log "cap=$cap shed_daemons: lte_decode modem_log gnss_log talk_ptt"
    for d in lte_decode.py modem_log.py gnss_log.py talk_ptt.py; do
      chroot $CH /usr/bin/python3 -u /root/deck/deck_cycle.py /root/deck/$d >/dev/null 2>&1
    done
    shed_daemons=1
  fi
  if [ "$cap" -ge 22 ] && { [ "$shed_ui" -eq 1 ] || [ "$shed_daemons" -eq 1 ]; }; then
    log "cap=$cap restore: relaunch kiosk (daemons relaunched by supervisor)"
    rm -f /data/adb/sentinel-core/shed_ui
    am start -n $PKG/.MainActivity --activity-task-on-home >/dev/null 2>&1
    shed_ui=0; shed_daemons=0
  fi
  sleep 60
done
