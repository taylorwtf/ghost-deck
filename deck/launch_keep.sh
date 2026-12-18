#!/bin/sh
mkdir /tmp/rndis_keep.lock 2>/dev/null || exit 0
LOG_DIR="/root/deck/logs"
LOG="$LOG_DIR/deck.log"
if [ ! -e "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
  mkdir -p "$LOG_DIR" 2>/dev/null && chmod 700 "$LOG_DIR" 2>/dev/null
fi
setsid /usr/bin/python3 -u /root/deck/rndis_keep.py >> "$LOG" 2>&1 < /dev/null &
echo LAUNCH-KEEP-DONE