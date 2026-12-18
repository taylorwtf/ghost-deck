#!/bin/sh
# rs.sh — safely restart deck_server.py without racing deck_supervisor.py or deck_watchdog.sh.

DECK_DIR="${DECK_DIR:-/root/deck}"
PYTHON="${PYTHON:-/usr/bin/python3}"
SERVER_SCRIPT="${SERVER_SCRIPT:-$DECK_DIR/deck_server.py}"
CYCLE_SCRIPT="${CYCLE_SCRIPT:-$DECK_DIR/deck_cycle.py}"
LOG_DIR="${LOG_DIR:-$DECK_DIR/logs}"
LOG_FILE="${LOG_FILE:-$LOG_DIR/deck.log}"
DECK_PORT="${DECK_PORT:-8400}"
CLOSE_TIMEOUT="${CLOSE_TIMEOUT:-10}"
START_TIMEOUT="${START_TIMEOUT:-10}"

is_server_running() {
  "$PYTHON" - "$DECK_DIR" "$SERVER_SCRIPT" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import deck_cycle
sys.exit(0 if deck_cycle.find_matching_pids(sys.argv[2]) else 1)
PY
}

port_listening() {
  if command -v netstat >/dev/null 2>&1; then
    netstat -ltn 2>/dev/null | grep -Eq "[:.]${DECK_PORT}[[:space:]]" && return 0
  elif command -v ss >/dev/null 2>&1; then
    ss -ltn 2>/dev/null | grep -Eq "[:.]${DECK_PORT}[[:space:]]" && return 0
  fi
  "$PYTHON" - "$DECK_PORT" <<'PY'
import socket, sys
port = int(sys.argv[1])
try:
    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
        sys.exit(0)
except OSError:
    sys.exit(1)
PY
}

if is_server_running; then
  "$PYTHON" "$CYCLE_SCRIPT" "$SERVER_SCRIPT" || {
    echo "ERROR: failed to stop $SERVER_SCRIPT via $CYCLE_SCRIPT" >&2
    exit 1
  }
fi

# Wait until port closes, breaking early if supervisor/watchdog already relaunched deck_server.py.
i=0
while [ "$i" -lt "$((CLOSE_TIMEOUT * 5))" ]; do
  if is_server_running; then
    break
  fi
  if ! port_listening; then
    break
  fi
  sleep 0.2 2>/dev/null || sleep 1
  i=$((i + 1))
done

mkdir -p "$LOG_DIR" && chmod 700 "$LOG_DIR"

# Re-check whether deck_supervisor.py or deck_watchdog.sh already relaunched deck_server.py.
if ! is_server_running; then
  setsid "$PYTHON" -u "$SERVER_SCRIPT" >> "$LOG_FILE" 2>&1 </dev/null &
fi

# Wait until port is listening again (bounded).
i=0
while [ "$i" -lt "$((START_TIMEOUT * 5))" ]; do
  if port_listening; then
    break
  fi
  sleep 0.2 2>/dev/null || sleep 1
  i=$((i + 1))
done

echo RESTART-DONE
if command -v netstat >/dev/null 2>&1; then
  netstat -ltn 2>/dev/null | grep -c ":${DECK_PORT}"
elif port_listening; then
  echo 1
else
  echo 0
fi
[ -f "$LOG_FILE" ] && tail -2 "$LOG_FILE"
