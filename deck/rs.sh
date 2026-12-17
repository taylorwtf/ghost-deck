#!/bin/sh
pkill -f 'deck_server[.]py'
sleep 1
mkdir -p /root/deck/logs && chmod 700 /root/deck/logs
setsid /usr/bin/python3 -u /root/deck/deck_server.py >> /root/deck/logs/deck.log 2>&1 </dev/null &
sleep 3
echo RESTART-DONE
netstat -ltn 2>/dev/null | grep -c ':8400'
tail -2 /root/deck/logs/deck.log
