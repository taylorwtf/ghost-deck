#!/bin/sh
# ble_poll.sh - Root-owned BLE scan feeder supervised by deck/deck_watchdog.sh.
# Invokes the host-side Android BLE scanner bridge in the unprivileged shell
# domain (uid 2000) to avoid Magisk root binder denial on Android 7.1.1, then
# writes atomic root-verified JSON snapshots into the chroot sidecar path.
#
# Zero-mock policy: never fabricates BLE advertisements; writes explicit
# STANDBY_STACK_LOCKED when Bluetooth is disabled or the bridge is unavailable.
# POSIX /bin/sh compatible (Toybox/BusyBox/dash/bash; no awk).

SIDECAR="${BLE_SIDECAR:-/data/adb/edge-core/ble_state.json}"
BRIDGE_DEX="${BLE_BRIDGE_DEX:-/data/adb/edge-core/ble_bridge.dex}"
SCAN_MS="${BLE_SCAN_MS:-4000}"
POLL_S="${BLE_POLL_INTERVAL:-15}"
TRUST_UID="${BLE_TRUST_UID:-0}"
BRIDGE_USER="${BLE_BRIDGE_USER:-2000}"
TRUST_ERR=""

get_uid() {
  _path="$1"
  _out=$(stat -c '%u' "$_path" 2>/dev/null) || _out=$(stat -f '%u' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

get_mode() {
  _path="$1"
  _out=$(stat -c '%a' "$_path" 2>/dev/null) || _out=$(stat -f '%Lp' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

verify_trusted_dir() {
  _dir="$1"
  _expected_uid="${2:-$TRUST_UID}"
  TRUST_ERR=""

  if [ -z "$_dir" ]; then
    TRUST_ERR="empty directory path"
    return 1
  fi
  if [ -L "$_dir" ]; then
    TRUST_ERR="directory $_dir is a symlink"
    return 1
  fi
  if [ ! -d "$_dir" ]; then
    TRUST_ERR="directory $_dir does not exist"
    return 1
  fi
  _uid=$(get_uid "$_dir") || {
    TRUST_ERR="failed to stat uid for $_dir"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    TRUST_ERR="directory $_dir owned by uid $_uid (expected $_expected_uid)"
    return 1
  fi
  _mode=$(get_mode "$_dir") || {
    TRUST_ERR="failed to stat mode for $_dir"
    return 1
  }
  if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
    TRUST_ERR="directory $_dir has unsafe mode $_mode (group/world-writable)"
    return 1
  fi
  return 0
}

verify_trusted_file() {
  _file="$1"
  _expected_uid="${2:-$TRUST_UID}"
  TRUST_ERR=""

  if [ -z "$_file" ]; then
    TRUST_ERR="empty file path"
    return 1
  fi
  _parent=$(dirname "$_file")
  if ! verify_trusted_dir "$_parent" "$_expected_uid"; then
    TRUST_ERR="parent $TRUST_ERR"
    return 1
  fi
  if [ -L "$_file" ]; then
    TRUST_ERR="file $_file is a symlink"
    return 1
  fi
  if [ ! -f "$_file" ]; then
    TRUST_ERR="file $_file is not a regular file"
    return 1
  fi
  _uid=$(get_uid "$_file") || {
    TRUST_ERR="failed to stat uid for $_file"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    TRUST_ERR="file $_file owned by uid $_uid (expected $_expected_uid)"
    return 1
  fi
  _mode=$(get_mode "$_file") || {
    TRUST_ERR="failed to stat mode for $_file"
    return 1
  }
  if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
    TRUST_ERR="file $_file has unsafe mode $_mode (group/world-writable)"
    return 1
  fi
  return 0
}

prepare_sidecar_dir() {
  _dir=$(dirname "$SIDECAR")
  if [ ! -e "$_dir" ] && [ ! -L "$_dir" ]; then
    mkdir -p "$_dir" 2>/dev/null || {
      TRUST_ERR="failed to create $_dir"
      return 1
    }
    chmod 700 "$_dir" 2>/dev/null || true
  fi
  verify_trusted_dir "$_dir" "$TRUST_UID"
}

validate_json_payload() {
  _raw="$1"
  if [ -z "$_raw" ]; then
    return 1
  fi
  if command -v python3 >/dev/null 2>&1; then
    printf '%s\n' "$_raw" | python3 -c '
import json, sys
obj = json.load(sys.stdin)
if not isinstance(obj, dict):
    sys.exit(1)
if "status" not in obj or "ts" not in obj or not isinstance(obj.get("devices", []), list):
    sys.exit(1)
' >/dev/null 2>&1
    return $?
  fi
  # Minimal POSIX fallback when python3 is absent (e.g. Android host shell)
  case "$_raw" in
    '{'*'"status"'*'"ts"'*'}') return 0 ;;
    *) return 1 ;;
  esac
}

write_atomic_sidecar() {
  _payload="$1"
  if ! prepare_sidecar_dir; then
    printf '[ble_poll] REFUSED sidecar write: %s\n' "$TRUST_ERR" >&2
    return 1
  fi
  if [ -L "$SIDECAR" ]; then
    printf '[ble_poll] REFUSED sidecar %s is a symlink\n' "$SIDECAR" >&2
    return 1
  fi
  _tmp="${SIDECAR}.tmp.$$"
  rm -f "$_tmp" 2>/dev/null || true
  (
    umask 077
    printf '%s\n' "$_payload" > "$_tmp"
  ) || {
    rm -f "$_tmp" 2>/dev/null || true
    return 1
  }
  chmod 600 "$_tmp" 2>/dev/null || true
  mv -f "$_tmp" "$SIDECAR" || {
    rm -f "$_tmp" 2>/dev/null || true
    return 1
  }
  return 0
}

make_standby_json() {
  _reason="$1"
  _now=$(date +%s 2>/dev/null || printf '0')
  printf '{"ts":%s,"status":"STANDBY_STACK_LOCKED","adapter_enabled":false,"scan_ms":%s,"source":"ble_poll","reason":"%s","devices":[]}' \
    "$_now" "$SCAN_MS" "$_reason"
}

run_bridge_once() {
  # Optional explicit bridge command (e.g. for local testing or custom wrapper).
  # Executed directly without eval; must point to a trusted executable path.
  if [ -n "${BLE_BRIDGE_BIN:-}" ]; then
    if ! verify_trusted_file "$BLE_BRIDGE_BIN" "$TRUST_UID"; then
      printf '[ble_poll] REFUSED BLE_BRIDGE_BIN: %s\n' "$TRUST_ERR" >&2
      make_standby_json "untrusted_bridge_bin"
      return 0
    fi
    _out=$("$BLE_BRIDGE_BIN" "$SCAN_MS" 2>/dev/null || true)
    if validate_json_payload "$_out"; then
      printf '%s\n' "$_out"
      return 0
    fi
    make_standby_json "invalid_bridge_output"
    return 0
  fi

  # Default Android 7.1.1 path: verify root-owned DEX and run in shell domain (uid 2000).
  if ! verify_trusted_file "$BRIDGE_DEX" "$TRUST_UID"; then
    make_standby_json "bridge_dex_unavailable"
    return 0
  fi
  if [ ! -x /system/bin/app_process ]; then
    make_standby_json "app_process_unavailable"
    return 0
  fi

  # Check Bluetooth adapter setting cheaply before spawning app_process if available.
  if [ -x /system/bin/settings ]; then
    _bt_on=$(/system/bin/settings get global bluetooth_on 2>/dev/null || true)
    if [ "$_bt_on" = "0" ]; then
      make_standby_json "adapter_disabled"
      return 0
    fi
  fi

  # Run BleScannerBridge in Android shell domain (uid 2000) to avoid Magisk root binder denial.
  if command -v su >/dev/null 2>&1; then
    _out=$(su "$BRIDGE_USER" -c "CLASSPATH='$BRIDGE_DEX' /system/bin/app_process /system/bin com.local.blebridge.BleScannerBridge '$SCAN_MS'" 2>/dev/null || true)
  else
    _out=$(CLASSPATH="$BRIDGE_DEX" /system/bin/app_process /system/bin com.local.blebridge.BleScannerBridge "$SCAN_MS" 2>/dev/null || true)
  fi

  if validate_json_payload "$_out"; then
    printf '%s\n' "$_out"
    return 0
  fi
  make_standby_json "bridge_exec_failed"
  return 0
}

poll_once() {
  _json=$(run_bridge_once)
  if ! validate_json_payload "$_json"; then
    _json=$(make_standby_json "invalid_payload")
  fi
  write_atomic_sidecar "$_json"
}

main_loop() {
  while true; do
    poll_once || true
    sleep "$POLL_S"
  done
}

if [ "${BLE_POLL_LIB_ONLY:-0}" != "1" ]; then
  if [ "${1:-}" = "--once" ]; then
    poll_once
  else
    main_loop
  fi
fi
