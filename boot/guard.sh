#!/bin/sh
# guard.sh - Versioned battery guard shim deployed to /data/adb/modules/tb-x704v-edge/guard.sh
#
# Exports DECK_LAB_POWER_PROFILE=1, starts deck/lab/power_profile/battery_guard.py
# in the background with detached stdio so callers (including subprocess.run) do
# not block, and atomically records its PID in guard-daemon.pid.

set -eu

export DECK_LAB_POWER_PROFILE=1

GUARD_STATE_DIR="${GUARD_STATE_DIR:-/data/adb/edge-core}"
GUARD_PID_FILE="${GUARD_PID_FILE:-$GUARD_STATE_DIR/guard-daemon.pid}"
GUARD_STATE_FILE="${GUARD_STATE_FILE:-$GUARD_STATE_DIR/guard.state}"
GUARD_SCRIPT="${GUARD_SCRIPT:-/root/deck/lab/power_profile/battery_guard.py}"

if [ -n "${GUARD_PYTHON:-}" ]; then
  _py="$GUARD_PYTHON"
elif command -v python3 >/dev/null 2>&1; then
  _py=$(command -v python3)
elif [ -x /usr/bin/python3 ]; then
  _py=/usr/bin/python3
else
  printf 'guard.sh: python3 interpreter not found\n' >&2
  exit 1
fi

if [ ! -f "$GUARD_SCRIPT" ]; then
  printf 'guard.sh: battery_guard script not found: %s\n' "$GUARD_SCRIPT" >&2
  exit 1
fi

if [ -L "$GUARD_PID_FILE" ]; then
  printf 'guard.sh: refusing symlink pid file: %s\n' "$GUARD_PID_FILE" >&2
  exit 1
fi

_is_guard_pid_running() {
  _chk_pid="$1"
  case "$_chk_pid" in
    ''|*[!0-9]*|0) return 1 ;;
  esac
  kill -0 "$_chk_pid" 2>/dev/null || return 1
  if [ -r "/proc/$_chk_pid/stat" ]; then
    _stat_line=$(cat "/proc/$_chk_pid/stat" 2>/dev/null || true)
    _stat_rest=${_stat_line##*') '}
    _stat_state=${_stat_rest%% *}
    case "$_stat_state" in
      Z|X) return 1 ;;
    esac
  fi
  if [ -r "/proc/$_chk_pid/cmdline" ]; then
    _cmdline=$(tr '\0' ' ' < "/proc/$_chk_pid/cmdline" 2>/dev/null || true)
    case "$_cmdline" in
      *battery_guard.py*) return 0 ;;
      *) return 1 ;;
    esac
  fi
  return 0
}

# If a single battery_guard.py instance is already running, exit cleanly without spawning another.
if [ -f "$GUARD_PID_FILE" ]; then
  _existing_pid=$(tr -d ' \t\r\n' < "$GUARD_PID_FILE" 2>/dev/null || true)
  if _is_guard_pid_running "$_existing_pid"; then
    exit 0
  fi
fi

_pid_dir=$(dirname "$GUARD_PID_FILE")
mkdir -p "$_pid_dir"

# Spawn battery_guard.py detached from stdio/SIGHUP so subprocess.run returns immediately.
(
  trap '' HUP
  exec "$_py" "$GUARD_SCRIPT" --guard-state-path "$GUARD_STATE_FILE" "$@"
) </dev/null >/dev/null 2>&1 &
_guard_pid=$!

# Record PID atomically via sibling temp file + mv.
_tmp_pid="${GUARD_PID_FILE}.tmp.$$"
if ! printf '%s\n' "$_guard_pid" > "$_tmp_pid"; then
  rm -f "$_tmp_pid" 2>/dev/null || true
  exit 1
fi
if ! mv -f "$_tmp_pid" "$GUARD_PID_FILE"; then
  rm -f "$_tmp_pid" 2>/dev/null || true
  exit 1
fi

exit 0
