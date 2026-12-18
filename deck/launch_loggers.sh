#!/bin/sh
# launch_loggers.sh — idempotent launch of modem_log + gnss_log inside the chroot.
# Daemons also self-guard via /root/deck lockfiles, so double-launch is safe.
# Watchdog FILES line to add (deck_watchdog.sh, NOT edited by this deploy):
#   FILES="deck_server rf_collector lte_watch lte_decode usb_pull modem_log gnss_log"
export PATH=/usr/bin:/bin:/sbin
pgrep -f "[m]odem_log.py" >/dev/null 2>&1 || \
  setsid /usr/bin/python3 -u /root/deck/modem_log.py >> /data/local/deck.log 2>&1 </dev/null &
pgrep -f "[g]nss_log.py" >/dev/null 2>&1 || \
  setsid /usr/bin/python3 -u /root/deck/gnss_log.py >> /data/local/deck.log 2>&1 </dev/null &
sleep 1
echo "[launch_loggers] modem_log pid=$(pgrep -f '[m]odem_log.py' | head -1) gnss_log pid=$(pgrep -f '[g]nss_log.py' | head -1)" >> /data/local/deck.log
