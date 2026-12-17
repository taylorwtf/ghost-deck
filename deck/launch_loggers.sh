#!/bin/sh
# launch_loggers.sh — idempotent launch of modem_log + gnss_log inside the chroot.
# Daemons also self-guard via /tmp lockfiles, so double-launch is safe.
# Watchdog FILES line to add (deck_watchdog.sh, NOT edited by this deploy):
#   FILES="deck_server rf_collector lte_watch lte_decode usb_pull modem_log gnss_log"
export PATH=/usr/bin:/bin:/sbin
_WD_LIB="${DECK_WATCHDOG_LIB:-$(dirname "$0")/deck_watchdog.sh}"
[ -f "$_WD_LIB" ] || _WD_LIB="/root/deck/deck_watchdog.sh"
_LOG_OK=0
if [ -f "$_WD_LIB" ]; then
  DECK_WATCHDOG_LIB_ONLY=1
  # shellcheck source=./deck_watchdog.sh
  . "$_WD_LIB"
  if prepare_log_dir && verify_trusted_log "$LOG" 0; then
    _LOG_OK=1
  fi
fi
if ! pgrep -f "[m]odem_log.py" >/dev/null 2>&1; then
  if [ "$_LOG_OK" -eq 1 ]; then
    setsid /usr/bin/python3 -u /root/deck/modem_log.py >> "$LOG" 2>&1 </dev/null &
  else
    setsid /usr/bin/python3 -u /root/deck/modem_log.py >/dev/null 2>&1 </dev/null &
  fi
fi
if ! pgrep -f "[g]nss_log.py" >/dev/null 2>&1; then
  if [ "$_LOG_OK" -eq 1 ]; then
    setsid /usr/bin/python3 -u /root/deck/gnss_log.py >> "$LOG" 2>&1 </dev/null &
  else
    setsid /usr/bin/python3 -u /root/deck/gnss_log.py >/dev/null 2>&1 </dev/null &
  fi
fi
sleep 1
_msg="[launch_loggers] modem_log pid=$(pgrep -f '[m]odem_log.py' | head -1) gnss_log pid=$(pgrep -f '[g]nss_log.py' | head -1)"
if [ "$_LOG_OK" -eq 1 ] && prepare_log_dir && verify_trusted_log "$LOG" 0; then
  printf '%s\n' "$_msg" >> "$LOG"
else
  printf '%s\n' "$_msg" >&2
fi
