#!/system/bin/sh
# rndis keepalive: keep rndis0 up + addressed after re-enumeration storms
while :; do
  ip link show rndis0 >/dev/null 2>&1 && {
    ip link set rndis0 up 2>/dev/null
    ip addr show dev rndis0 2>/dev/null | grep -q "10.77.77.2" || ip addr add 10.77.77.2/24 dev rndis0 2>/dev/null
  }
  sleep 20
done