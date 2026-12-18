#!/system/bin/sh
# Stage2 boot hook: one-time Android host setup (Wi-Fi socket bind mount and hq_ftm eviction).
# All chroot daemon supervision is handled by deck_supervisor.py via boot/99-deck.sh.
exec >>/data/adb/edge-core/stage2-boot.log 2>&1
echo "==== stage2 service $(date -u '+%F %T') ===="
mkdir -p /data/local/linux/data/misc/wifi/sockets
grep -q 'linux/data/misc/wifi/sockets' /proc/mounts || mount -o bind /data/misc/wifi/sockets /data/local/linux/data/misc/wifi/sockets
i=0; while [ $i -lt 90 ] && ! netstat -tln 2>/dev/null | grep -q ':8400 '; do sleep 2; i=$((i+1)); done
pkill -f hq_ftm 2>/dev/null
