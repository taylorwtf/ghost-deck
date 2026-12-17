#!/bin/sh
# Deck supervisor v3: relaunch any dead daemon within 20s. Own log line, low cost.
# v3: also supervises talk_ptt (push-to-talk) and ble_poll (BLE presence).
DECK=/root/deck
LOG_DIR="$DECK/logs"
LOG="$LOG_DIR/deck.log"
FILES="deck_server rf_collector lte_watch lte_decode usb_pull talk_ptt"
TRUST_ERR=""

if [ -n "${DECK_TRUST_LIB:-}" ]; then
  _trust_lib="$DECK_TRUST_LIB"
else
  _trust_lib="$DECK/trust_lib.sh"
  if [ "${DECK_WATCHDOG_LIB_ONLY:-0}" = "1" ] && [ ! -e "$_trust_lib" ] && [ ! -L "$_trust_lib" ]; then
    _script_dir=$(dirname -- "$0" 2>/dev/null)
    if [ -f "$_script_dir/../shared/trust_lib.sh" ] && [ ! -L "$_script_dir/../shared/trust_lib.sh" ]; then
      _trust_lib="$_script_dir/../shared/trust_lib.sh"
    elif [ -f "./shared/trust_lib.sh" ] && [ ! -L "./shared/trust_lib.sh" ]; then
      _trust_lib="./shared/trust_lib.sh"
    fi
  fi
fi

# Minimal inline fail-closed guard before sourcing trust_lib.sh.
if [ -z "$_trust_lib" ] || [ -L "$_trust_lib" ] || [ ! -f "$_trust_lib" ] || [ ! -r "$_trust_lib" ]; then
  printf '[SUP] REFUSED trust_lib.sh: %s is missing, a symlink, or not a regular file\n' "${_trust_lib:-<empty>}" >&2
  if [ "${DECK_WATCHDOG_LIB_ONLY:-0}" = "1" ]; then
    return 1 2>/dev/null || exit 1
  fi
  exit 1
fi
# shellcheck source=../shared/trust_lib.sh
. "$_trust_lib"

prepare_log_dir() {
  if ! verify_trusted_dir "$DECK" 0; then
    return 1
  fi
  if [ ! -e "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
    mkdir -p "$LOG_DIR" 2>/dev/null && chmod 700 "$LOG_DIR" 2>/dev/null
  fi
  verify_trusted_dir "$LOG_DIR" 0
}

log_msg() {
  _msg="$1"
  if prepare_log_dir && verify_trusted_log "$LOG" 0; then
    printf '%s\n' "$_msg" >> "$LOG"
  else
    printf '%s\n' "$_msg" >&2
  fi
}

# Validate ble_poll.sh target; refuse legacy /data/local/ble_poll.sh with a migration warning.
check_ble_poll_target() {
  _ble_script="$1"
  _legacy_ble="${2:-/data/local/ble_poll.sh}"
  _expected_uid="${3:-0}"
  TRUST_ERR=""

  if [ ! -e "$_ble_script" ] && [ ! -L "$_ble_script" ]; then
    if [ -e "$_legacy_ble" ] || [ -L "$_legacy_ble" ]; then
      TRUST_ERR="legacy $_legacy_ble detected; migrate to $_ble_script (root:root 0700) — refusing to execute from /data/local"
    else
      TRUST_ERR="script $_ble_script does not exist"
    fi
    return 1
  fi

  verify_trusted_script "$_ble_script" "$_expected_uid"
}

main_loop() {
  prepare_log_dir || printf '[SUP] WARNING: log dir %s untrusted: %s\n' "$LOG_DIR" "$TRUST_ERR" >&2

  while true; do
    for f in $FILES; do
      if ! pgrep -f "$f.py" >/dev/null 2>&1; then
        _script="$DECK/$f.py"
        if verify_trusted_script "$_script" 0; then
          if prepare_log_dir && verify_trusted_log "$LOG" 0; then
            setsid /usr/bin/python3 -u "$_script" >> "$LOG" 2>&1 </dev/null &
          else
            setsid /usr/bin/python3 -u "$_script" >/dev/null 2>&1 </dev/null &
          fi
          log_msg "[SUP] relaunched $f pid=$!"
        else
          log_msg "[SUP] REFUSED $_script: $TRUST_ERR"
        fi
      fi
    done

    if ! pgrep -f ble_poll.sh >/dev/null 2>&1; then
      _ble_script="$DECK/ble_poll.sh"
      if check_ble_poll_target "$_ble_script" "/data/local/ble_poll.sh" 0; then
        if prepare_log_dir && verify_trusted_log "$LOG" 0; then
          setsid /system/bin/sh "$_ble_script" >> "$LOG" 2>&1 </dev/null &
        else
          setsid /system/bin/sh "$_ble_script" >/dev/null 2>&1 </dev/null &
        fi
        log_msg "[SUP] relaunched ble_poll pid=$!"
      else
        log_msg "[SUP] REFUSED $_ble_script: $TRUST_ERR"
      fi
    fi

    if ! pgrep -f com.local.deckkiosk >/dev/null 2>&1; then
      /system/bin/am start -n com.local.deckkiosk/.MainActivity >/dev/null 2>&1
      sleep 2
      log_msg "[SUP] kiosk check relaunch pid=$(pgrep -f com.local.deckkiosk | head -1)"
    fi
    sleep 20
  done
}

if [ "${DECK_WATCHDOG_LIB_ONLY:-0}" != "1" ]; then
  main_loop
fi