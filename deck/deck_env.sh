#!/bin/sh
# deck_env.sh - Strictly POSIX /bin/sh & Android /system/bin/sh config loader.
# Parses plain KEY=VALUE entries from DECK_CONFIG (default /etc/ghost-deck.env)
# without eval, enforcing root-owned, non-symlink, non-group/world-writable
# trust checks before reading. Existing environment variables take precedence
# over DECK_CONFIG entries, which take precedence over built-in defaults.

DECK_ENV_ERR=""

# Portable stat helpers supporting GNU coreutils, Toybox, BusyBox (-c) and BSD (-f).
# Uses lstat semantics (does not follow symlinks). Fails closed on unexpected output.
deck_env_get_uid() {
  _de_path="$1"
  _de_out=$(stat -c '%u' "$_de_path" 2>/dev/null) || _de_out=$(stat -f '%u' "$_de_path" 2>/dev/null) || return 1
  case "$_de_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_de_out"
}

deck_env_get_mode() {
  _de_path="$1"
  _de_out=$(stat -c '%a' "$_de_path" 2>/dev/null) || _de_out=$(stat -f '%Lp' "$_de_path" 2>/dev/null) || return 1
  case "$_de_out" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%s\n' "$_de_out"
}

deck_env_verify_dir() {
  _de_dir="$1"
  _de_expected_uid="${2:-0}"
  DECK_ENV_ERR=""

  if [ -z "$_de_dir" ]; then
    DECK_ENV_ERR="empty directory path"
    return 1
  fi
  if [ -L "$_de_dir" ]; then
    DECK_ENV_ERR="directory $_de_dir is a symlink"
    return 1
  fi
  if [ ! -d "$_de_dir" ]; then
    DECK_ENV_ERR="directory $_de_dir does not exist"
    return 1
  fi

  _de_uid=$(deck_env_get_uid "$_de_dir") || {
    DECK_ENV_ERR="failed to stat uid for directory $_de_dir"
    return 1
  }
  if [ "$_de_uid" != "$_de_expected_uid" ]; then
    DECK_ENV_ERR="directory $_de_dir owned by uid $_de_uid (expected $_de_expected_uid)"
    return 1
  fi

  _de_mode=$(deck_env_get_mode "$_de_dir") || {
    DECK_ENV_ERR="failed to stat mode for directory $_de_dir"
    return 1
  }
  if [ $(( (0$_de_mode) & 0022 )) -ne 0 ]; then
    DECK_ENV_ERR="directory $_de_dir has unsafe mode $_de_mode (group/world-writable)"
    return 1
  fi

  return 0
}

# Verify a config file and its parent directory are not symlinks, file is a
# regular file, both are owned by expected_uid (default 0), and neither is
# group-writable or world-writable.
deck_env_verify_config() {
  _de_cfg="$1"
  _de_expected_uid="${2:-0}"
  DECK_ENV_ERR=""

  if [ -z "$_de_cfg" ]; then
    DECK_ENV_ERR="empty config path"
    return 1
  fi

  _de_parent=$(dirname "$_de_cfg")
  if ! deck_env_verify_dir "$_de_parent" "$_de_expected_uid"; then
    DECK_ENV_ERR="parent $DECK_ENV_ERR"
    return 1
  fi

  if [ -L "$_de_cfg" ]; then
    DECK_ENV_ERR="config $_de_cfg is a symlink"
    return 1
  fi
  if [ ! -f "$_de_cfg" ]; then
    DECK_ENV_ERR="config $_de_cfg is not a regular file"
    return 1
  fi

  _de_uid=$(deck_env_get_uid "$_de_cfg") || {
    DECK_ENV_ERR="failed to stat uid for config $_de_cfg"
    return 1
  }
  if [ "$_de_uid" != "$_de_expected_uid" ]; then
    DECK_ENV_ERR="config $_de_cfg owned by uid $_de_uid (expected $_de_expected_uid)"
    return 1
  fi

  _de_mode=$(deck_env_get_mode "$_de_cfg") || {
    DECK_ENV_ERR="failed to stat mode for config $_de_cfg"
    return 1
  }
  if [ $(( (0$_de_mode) & 0022 )) -ne 0 ]; then
    DECK_ENV_ERR="config $_de_cfg has unsafe mode $_de_mode (group/world-writable)"
    return 1
  fi

  return 0
}

deck_env_apply_defaults() {
  : "${DECK_DIR:=/root/deck}"
  : "${DECK_DATA_DIR:=/data/local}"
  : "${DECK_STATE_DIR:=/data/adb/edge-core}"
  : "${DECK_CHROOT_DIR:=/data/local/linux}"
  : "${DECK_HA_URL:=http://192.168.137.1:8123}"
  : "${DECK_HEARTBEAT_HOST:=192.168.0.103}"
  : "${DECK_HEARTBEAT_PORT:=18080}"
  : "${DECK_HERMES_URL:=http://172.20.10.5:8321}"
  : "${DECK_NTP_HOST:=129.6.1.1}"
  : "${DECK_RNDIS_CIDR:=10.77.77.2/24}"

  export DECK_DIR DECK_DATA_DIR DECK_STATE_DIR DECK_CHROOT_DIR
  export DECK_HA_URL DECK_HEARTBEAT_HOST DECK_HEARTBEAT_PORT
  export DECK_HERMES_URL DECK_NTP_HOST DECK_RNDIS_CIDR
}

deck_env_load() {
  _de_cfg="${1:-${DECK_CONFIG:-/etc/ghost-deck.env}}"
  _de_expected_uid="${2:-0}"
  _de_rc=0
  DECK_ENV_ERR=""

  _cfg_DECK_DIR=""
  _cfg_DECK_DATA_DIR=""
  _cfg_DECK_STATE_DIR=""
  _cfg_DECK_CHROOT_DIR=""
  _cfg_DECK_HA_URL=""
  _cfg_DECK_HEARTBEAT_HOST=""
  _cfg_DECK_HEARTBEAT_PORT=""
  _cfg_DECK_HERMES_URL=""
  _cfg_DECK_NTP_HOST=""
  _cfg_DECK_RNDIS_CIDR=""
  _cfg_DECK_BIND_HOST=""
  _cfg_DECK_PORT=""
  _cfg_DECK_ALLOWED_HOSTS=""
  _cfg_DECK_WEBHOOK_URL=""
  _cfg_DECK_TOKEN_FILE=""

  if [ -e "$_de_cfg" ] || [ -L "$_de_cfg" ]; then
    if deck_env_verify_config "$_de_cfg" "$_de_expected_uid"; then
      while IFS= read -r _de_line || [ -n "$_de_line" ]; do
        # Strip trailing CR if present
        _de_cr=$(printf '\r')
        case "$_de_line" in
          *"$_de_cr") _de_line=${_de_line%"$_de_cr"} ;;
        esac
        # Strip leading spaces/tabs
        while :; do
          case "$_de_line" in
            ' '*|'	'*) _de_line=${_de_line#?} ;;
            *) break ;;
          esac
        done
        # Skip blank lines and comments
        case "$_de_line" in
          ''|'#'*) continue ;;
          *=*) ;;
          *) continue ;;
        esac

        _de_key=${_de_line%%=*}
        _de_val=${_de_line#*=}

        # Strip optional leading "export " from key
        case "$_de_key" in
          export\ *) _de_key=${_de_key#export } ;;
        esac
        # Trim spaces/tabs around key
        while :; do
          case "$_de_key" in
            ' '*|'	'*) _de_key=${_de_key#?} ;;
            *' '|*'	') _de_key=${_de_key%?} ;;
            *) break ;;
          esac
        done
        # Trim leading/trailing spaces/tabs around value
        while :; do
          case "$_de_val" in
            ' '*|'	'*) _de_val=${_de_val#?} ;;
            *' '|*'	') _de_val=${_de_val%?} ;;
            *) break ;;
          esac
        done
        # Strip matching single or double quotes without eval
        case "$_de_val" in
          \"*\") _de_val=${_de_val#\"}; _de_val=${_de_val%\"} ;;
          \'*\') _de_val=${_de_val#\'}; _de_val=${_de_val%\'} ;;
        esac

        case "$_de_key" in
          DECK_DIR) _cfg_DECK_DIR="$_de_val" ;;
          DECK_DATA_DIR) _cfg_DECK_DATA_DIR="$_de_val" ;;
          DECK_STATE_DIR) _cfg_DECK_STATE_DIR="$_de_val" ;;
          DECK_CHROOT_DIR) _cfg_DECK_CHROOT_DIR="$_de_val" ;;
          DECK_HA_URL) _cfg_DECK_HA_URL="$_de_val" ;;
          DECK_HEARTBEAT_HOST) _cfg_DECK_HEARTBEAT_HOST="$_de_val" ;;
          DECK_HEARTBEAT_PORT) _cfg_DECK_HEARTBEAT_PORT="$_de_val" ;;
          DECK_HERMES_URL) _cfg_DECK_HERMES_URL="$_de_val" ;;
          DECK_NTP_HOST) _cfg_DECK_NTP_HOST="$_de_val" ;;
          DECK_RNDIS_CIDR) _cfg_DECK_RNDIS_CIDR="$_de_val" ;;
          DECK_BIND_HOST) _cfg_DECK_BIND_HOST="$_de_val" ;;
          DECK_PORT) _cfg_DECK_PORT="$_de_val" ;;
          DECK_ALLOWED_HOSTS) _cfg_DECK_ALLOWED_HOSTS="$_de_val" ;;
          DECK_WEBHOOK_URL) _cfg_DECK_WEBHOOK_URL="$_de_val" ;;
          DECK_TOKEN_FILE) _cfg_DECK_TOKEN_FILE="$_de_val" ;;
        esac
      done < "$_de_cfg"
    else
      printf '[ENV] REFUSED %s: %s\n' "$_de_cfg" "$DECK_ENV_ERR" >&2
      _de_rc=1
    fi
  fi

  # Apply precedence: existing env > config file > built-in defaults
  : "${DECK_DIR:=${_cfg_DECK_DIR:-/root/deck}}"
  : "${DECK_DATA_DIR:=${_cfg_DECK_DATA_DIR:-/data/local}}"
  : "${DECK_STATE_DIR:=${_cfg_DECK_STATE_DIR:-/data/adb/edge-core}}"
  : "${DECK_CHROOT_DIR:=${_cfg_DECK_CHROOT_DIR:-/data/local/linux}}"
  : "${DECK_HA_URL:=${_cfg_DECK_HA_URL:-http://192.168.137.1:8123}}"
  : "${DECK_HEARTBEAT_HOST:=${_cfg_DECK_HEARTBEAT_HOST:-192.168.0.103}}"
  : "${DECK_HEARTBEAT_PORT:=${_cfg_DECK_HEARTBEAT_PORT:-18080}}"
  : "${DECK_HERMES_URL:=${_cfg_DECK_HERMES_URL:-http://172.20.10.5:8321}}"
  : "${DECK_NTP_HOST:=${_cfg_DECK_NTP_HOST:-129.6.1.1}}"
  : "${DECK_RNDIS_CIDR:=${_cfg_DECK_RNDIS_CIDR:-10.77.77.2/24}}"

  if [ -z "${DECK_BIND_HOST:-}" ] && [ -n "$_cfg_DECK_BIND_HOST" ]; then
    DECK_BIND_HOST="$_cfg_DECK_BIND_HOST"
    export DECK_BIND_HOST
  fi
  if [ -z "${DECK_PORT:-}" ] && [ -n "$_cfg_DECK_PORT" ]; then
    DECK_PORT="$_cfg_DECK_PORT"
    export DECK_PORT
  fi
  if [ -z "${DECK_ALLOWED_HOSTS:-}" ] && [ -n "$_cfg_DECK_ALLOWED_HOSTS" ]; then
    DECK_ALLOWED_HOSTS="$_cfg_DECK_ALLOWED_HOSTS"
    export DECK_ALLOWED_HOSTS
  fi
  if [ -z "${DECK_WEBHOOK_URL:-}" ] && [ -n "$_cfg_DECK_WEBHOOK_URL" ]; then
    DECK_WEBHOOK_URL="$_cfg_DECK_WEBHOOK_URL"
    export DECK_WEBHOOK_URL
  fi
  if [ -z "${DECK_TOKEN_FILE:-}" ] && [ -n "$_cfg_DECK_TOKEN_FILE" ]; then
    DECK_TOKEN_FILE="$_cfg_DECK_TOKEN_FILE"
    export DECK_TOKEN_FILE
  fi

  deck_env_apply_defaults
  return "$_de_rc"
}

if [ "${DECK_ENV_LIB_ONLY:-0}" != "1" ]; then
  deck_env_load
fi
