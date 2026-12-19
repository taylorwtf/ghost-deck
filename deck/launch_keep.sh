#!/bin/sh
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
_env_sh="${DECK_ENV_SH:-$(dirname "$0")/deck_env.sh}"
if [ -f "$_env_sh" ]; then
  # shellcheck source=./deck_env.sh
  . "$_env_sh"
fi
: "${DECK_DIR:=/root/deck}"
LOG_DIR="${LOG_DIR:-$DECK_DIR/logs}"
LOG="${LOG:-$LOG_DIR/deck.log}"
if [ ! -e "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
  mkdir -p "$LOG_DIR" 2>/dev/null && chmod 700 "$LOG_DIR" 2>/dev/null
fi
setsid /usr/bin/python3 -u "$DECK_DIR/rndis_keep.py" >> "$LOG" 2>&1 < /dev/null &
echo LAUNCH-KEEP-DONE
