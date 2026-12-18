#!/bin/sh
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
setsid /usr/bin/python3 -u /root/deck/rndis_keep.py >> /data/local/deck.log 2>&1 < /dev/null &
echo LAUNCH-KEEP-DONE