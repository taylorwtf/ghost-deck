#!/bin/sh
rmdir /tmp/rndis_keep.lock 2>/dev/null || true
setsid /usr/bin/python3 -u /root/deck/rndis_keep.py >> /data/local/deck.log 2>&1 < /dev/null &
echo LAUNCH-KEEP-DONE