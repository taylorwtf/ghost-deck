#!/bin/sh
mkdir /tmp/rndis_keep.lock 2>/dev/null || exit 0
LOG_DIR=/root/deck/logs
LOG_FILE="$LOG_DIR/deck.log"
if [ -d "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ] && [ ! -L "$LOG_FILE" ]; then
  setsid /usr/bin/python3 -u /root/deck/rndis_keep.py >> "$LOG_FILE" 2>&1 < /dev/null &
else
  setsid /usr/bin/python3 -u /root/deck/rndis_keep.py >/dev/null 2>&1 < /dev/null &
fi
echo LAUNCH-KEEP-DONE