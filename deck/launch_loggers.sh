#!/bin/sh
# launch_loggers.sh — idempotent launch of modem_log + gnss_log inside the chroot.
# Daemons also self-guard via /root/deck lockfiles, so double-launch is safe.
# Watchdog FILES line to add (deck_watchdog.sh, NOT edited by this deploy):
#   FILES="deck_server rf_collector lte_watch lte_decode usb_pull modem_log gnss_log"
export PATH=/usr/bin:/bin:/sbin
LOG_DIR="/root/deck/logs"
LOG="$LOG_DIR/deck.log"
if [ ! -e "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
  mkdir -p "$LOG_DIR" 2>/dev/null && chmod 700 "$LOG_DIR" 2>/dev/null
fi
pgrep -f "[m]odem_log.py" >/dev/null 2>&1 || \
  setsid /usr/bin/python3 -u /root/deck/modem_log.py >> "$LOG" 2>&1 </dev/null &
pgrep -f "[g]nss_log.py" >/dev/null 2>&1 || \
  setsid /usr/bin/python3 -u /root/deck/gnss_log.py >> "$LOG" 2>&1 </dev/null &
sleep 1
BRAND_HELPER="${BRAND_HELPER:-/root/deck/brand.sh}"
if [ -f "$BRAND_HELPER" ] && [ ! -L "$BRAND_HELPER" ] && [ -r "$BRAND_HELPER" ]; then
  # shellcheck source=./brand.sh
  . "$BRAND_HELPER"
else
  ghost_deck_tag() {
    _gd_tool="${1:-launch-loggers}"
    shift 2>/dev/null || true
    printf '[ghost-deck:%s] %s\n' "$_gd_tool" "$*"
  }
fi
ghost_deck_tag "launch-loggers" "modem_log pid=$(pgrep -f '[m]odem_log.py' | head -1) gnss_log pid=$(pgrep -f '[g]nss_log.py' | head -1)" >> "$LOG"
