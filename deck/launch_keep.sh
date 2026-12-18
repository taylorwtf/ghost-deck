#!/bin/sh
_env_sh="${DECK_ENV_SH:-$(dirname "$0")/deck_env.sh}"
if [ -f "$_env_sh" ]; then
  # shellcheck source=./deck_env.sh
  . "$_env_sh"
fi
: "${DECK_DIR:=/root/deck}"
: "${DECK_DATA_DIR:=/data/local}"
mkdir /tmp/rndis_keep.lock 2>/dev/null || exit 0
setsid /usr/bin/python3 -u "$DECK_DIR/rndis_keep.py" >> "$DECK_DATA_DIR/deck.log" 2>&1 < /dev/null &
echo LAUNCH-KEEP-DONE