#!/system/bin/sh
# rndis keepalive: keep rndis0 up + addressed after re-enumeration storms
_env_sh="${DECK_ENV_SH:-$(dirname "$0")/deck_env.sh}"
if [ -f "$_env_sh" ]; then
  # shellcheck source=./deck_env.sh
  . "$_env_sh"
fi
: "${DECK_RNDIS_CIDR:=10.77.77.2/24}"
_rndis_ip=${DECK_RNDIS_CIDR%%/*}
while :; do
  ip link show rndis0 >/dev/null 2>&1 && {
    ip link set rndis0 up 2>/dev/null
    ip addr show dev rndis0 2>/dev/null | grep -q "$_rndis_ip" || ip addr add "$DECK_RNDIS_CIDR" dev rndis0 2>/dev/null
  }
  sleep 20
done