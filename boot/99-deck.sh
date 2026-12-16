#!/system/bin/sh
# 99-deck.sh - Magisk service.d boot hook: prepare chroot mounts, then supervise deck watchdog.
echo 1000000 > /sys/class/power_supply/usb/input_current_max 2>/dev/null

CH=/data/local/linux
export PATH=/system/bin:$PATH

# --- prepare chroot kernel interfaces (idempotent) ---
prep() {
  grep -q " $CH/proc " /proc/mounts 2>/dev/null || { mkdir -p $CH/proc; mount -t proc proc $CH/proc 2>/dev/null; }
  grep -q " $CH/dev " /proc/mounts 2>/dev/null || { mkdir -p $CH/dev/pts; mount -o bind /dev $CH/dev 2>/dev/null; }
  grep -q " $CH/dev/pts " /proc/mounts 2>/dev/null || mount -t devpts devpts $CH/dev/pts 2>/dev/null
  mkdir -p $CH/data/misc/wifi/sockets
  grep -q "linux/data/misc/wifi/sockets" /proc/mounts 2>/dev/null || mount -o bind /data/misc/wifi/sockets $CH/data/misc/wifi/sockets 2>/dev/null
}
prep

# --- supervise the deck watchdog ---
while true; do
  prep
  if ! pgrep -f deck_watchdog.sh >/dev/null 2>&1; then
    chroot $CH /bin/sh -c 'export PATH=/usr/bin:/bin:/usr/sbin:/sbin; setsid /bin/sh /root/deck/deck_watchdog.sh >> /data/local/deck.log 2>&1 </dev/null &'
    echo "[BOOT] deck watchdog (re)launched" >> /data/local/deck.log
  fi
  # chroot sshd keepalive
  pgrep -f "sshd -p 2222" >/dev/null 2>&1 || chroot $CH /usr/sbin/sshd -p 2222 2>>/data/local/deck.log
  sleep 20
done