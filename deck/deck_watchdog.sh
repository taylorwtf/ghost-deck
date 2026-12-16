#!/bin/sh
# Deck supervisor v3: relaunch any dead daemon within 20s. Own log line, low cost.
# v3: also supervises talk_ptt (push-to-talk) and ble_poll (BLE presence).
DECK=/root/deck
LOG=/data/local/deck.log
FILES="deck_server rf_collector lte_watch lte_decode usb_pull talk_ptt"
while true; do
  for f in $FILES; do
    if ! pgrep -f "$f.py" >/dev/null 2>&1; then
      setsid /usr/bin/python3 -u $DECK/$f.py >> $LOG 2>&1 </dev/null &
      echo "[SUP] relaunched $f pid=$!" >> $LOG
    fi
  done
  if ! pgrep -f ble_poll.sh >/dev/null 2>&1; then
    setsid /system/bin/sh /data/local/ble_poll.sh >> $LOG 2>&1 </dev/null &
    echo "[SUP] relaunched ble_poll pid=$!" >> $LOG
  fi
  if ! pgrep -f com.local.deckkiosk >/dev/null 2>&1; then
    /system/bin/am start -n com.local.deckkiosk/.MainActivity >/dev/null 2>&1
    sleep 2
    echo "[SUP] kiosk check relaunch pid=$(pgrep -f com.local.deckkiosk | head -1)" >> $LOG
  fi
  sleep 20
done