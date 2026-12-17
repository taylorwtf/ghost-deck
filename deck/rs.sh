#!/bin/sh
# rs.sh — cycle deck_server.py via deck_cycle.py; deck_supervisor.py relaunches it cleanly.
/usr/bin/python3 /root/deck/deck_cycle.py /root/deck/deck_server.py
echo RESTART-REQUESTED

