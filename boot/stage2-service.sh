#!/system/bin/sh
# Stage2 boot hook: host-only preparation (Wi-Fi socket bind mount and factory diag holder eviction).
# All chroot daemons are supervised solely by deck/deck_supervisor.py via boot/99-deck.sh.
exec >>/data/adb/edge-core/stage2-boot.log 2>&1
echo "==== stage2 service $(date -u '+%F %T') ===="
mkdir -p /data/local/linux/data/misc/wifi/sockets
grep -q 'linux/data/misc/wifi/sockets' /proc/mounts || mount -o bind /data/misc/wifi/sockets /data/local/linux/data/misc/wifi/sockets
pkill -f hq_ftm 2>/dev/null

