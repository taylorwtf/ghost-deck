#!/bin/sh
mkdir /tmp/rndis_keep.lock 2>/dev/null || exit 0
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
if [ "$_LOG_OK" -eq 1 ]; then
  setsid /usr/bin/python3 -u /root/deck/rndis_keep.py >> "$LOG" 2>&1 < /dev/null &
else
  setsid /usr/bin/python3 -u /root/deck/rndis_keep.py >/dev/null 2>&1 < /dev/null &
fi
echo LAUNCH-KEEP-DONE