#!/system/bin/sh
# 99-deck.sh - Magisk service.d boot hook: prepare chroot mounts, then supervise deck watchdog.

CH="${CH:-/data/local/linux}"
DECK_DIR="${DECK_DIR:-$CH/root/deck}"
LOG_DIR="${LOG_DIR:-$DECK_DIR/logs}"
HOST_LOG="${HOST_LOG:-$LOG_DIR/deck.log}"
CHROOT_LOG="${CHROOT_LOG:-/root/deck/logs/deck.log}"
KMSG="${KMSG:-/dev/kmsg}"
PIL_STATUS_FILE="${PIL_STATUS_FILE:-/data/adb/a506_zap/pil_status}"
PIL_FIRMWARE_IMAGE_DIR="${PIL_FIRMWARE_IMAGE_DIR:-/firmware/image}"
PSTORE_DIR="${PSTORE_DIR:-/sys/fs/pstore}"
PSTORE_ARCHIVE_DIR="${PSTORE_ARCHIVE_DIR:-$LOG_DIR/pstore}"
PSTORE_MAX_FILES="${PSTORE_MAX_FILES:-20}"
PSTORE_CONSUME_SOURCE="${PSTORE_CONSUME_SOURCE:-0}"
LOG_MAX_BYTES="${LOG_MAX_BYTES:-2097152}"
LOG_MAX_BACKUPS="${LOG_MAX_BACKUPS:-3}"
LOG_ROTATE_LOCK_STALE_SECS="${LOG_ROTATE_LOCK_STALE_SECS:-30}"
LOG_ROTATE_LOCK_WAIT_SECS="${LOG_ROTATE_LOCK_WAIT_SECS:-5}"
PROC_MOUNTS="${PROC_MOUNTS:-/proc/mounts}"
MOUNT_MAX_ATTEMPTS="${MOUNT_MAX_ATTEMPTS:-4}"
MOUNT_INITIAL_DELAY="${MOUNT_INITIAL_DELAY:-1}"
LOOP_INTERVAL="${LOOP_INTERVAL:-20}"
BOOT_MAX_LOOPS="${BOOT_MAX_LOOPS:-0}"
BOOT_BACKOFF_BASE="${BOOT_BACKOFF_BASE:-}"
BOOT_BACKOFF_MAX="${BOOT_BACKOFF_MAX:-300}"
BOOT_DEGRADED_THRESHOLD="${BOOT_DEGRADED_THRESHOLD:-3}"
BOOT_HUNG_THRESHOLD="${BOOT_HUNG_THRESHOLD:-6}"
BOOT_DAEMON_VERIFY_DELAY="${BOOT_DAEMON_VERIFY_DELAY:-1}"
BOOT_HEALTH_FILE="${BOOT_HEALTH_FILE:-/data/adb/edge-core/boot-health.state}"
BOOT_HEALTH_EXPECTED_UID="${BOOT_HEALTH_EXPECTED_UID:-0}"
BCB_HELPER="${BCB_HELPER:-/data/adb/bcb_hygiene.sh}"
BCB_EXPECTED_UID="${BCB_EXPECTED_UID:-0}"
WIFI_SOCKETS_VENDOR_SRC="${WIFI_SOCKETS_VENDOR_SRC:-/data/vendor/wifi/wpa/sockets}"
WIFI_SOCKETS_LEGACY_SRC="${WIFI_SOCKETS_LEGACY_SRC:-/data/misc/wifi/sockets}"
WIFI_SOCKETS_SRC="${WIFI_SOCKETS_SRC:-}"
WIFI_SOCKETS_DST="${WIFI_SOCKETS_DST:-}"
WIFI_SOCKETS_VENDOR_DST="${WIFI_SOCKETS_VENDOR_DST:-}"
WIFISCAN_APP_DIR="${WIFISCAN_APP_DIR:-/data/data/com.local.wifiscan}"
WIFISCAN_ALLOW_ROOT_UID="${WIFISCAN_ALLOW_ROOT_UID:-0}"
TRUST_ERR=""
MOUNT_ERR=""

# Portable stat helpers supporting Toybox, BusyBox, GNU coreutils (-c) and BSD (-f).
# Uses lstat semantics (does not follow symlinks). Fails closed on unexpected output.
get_uid() {
  _path="$1"
  _out=$(stat -c '%u' "$_path" 2>/dev/null) || _out=$(stat -f '%u' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

get_gid() {
  _path="$1"
  _out=$(stat -c '%g' "$_path" 2>/dev/null) || _out=$(stat -f '%g' "$_path" 2>/dev/null) || return 1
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
  _expected_uid="${2:-0}"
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
    TRUST_ERR="failed to stat uid for directory $_dir"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    TRUST_ERR="directory $_dir owned by uid $_uid (expected $_expected_uid)"
    return 1
  fi

  _mode=$(get_mode "$_dir") || {
    TRUST_ERR="failed to stat mode for directory $_dir"
    return 1
  }
  case "$_mode" in
    *[2367]?|*[2367])
      TRUST_ERR="directory $_dir has unsafe mode $_mode (group/world-writable)"
      return 1
      ;;
  esac

  return 0
}

verify_trusted_script() {
  _script="$1"
  _expected_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_script" ]; then
    TRUST_ERR="empty script path"
    return 1
  fi

  _parent=$(dirname "$_script")
  if ! verify_trusted_dir "$_parent" "$_expected_uid"; then
    TRUST_ERR="parent $TRUST_ERR"
    return 1
  fi

  if [ -L "$_script" ]; then
    TRUST_ERR="script $_script is a symlink"
    return 1
  fi
  if [ ! -f "$_script" ]; then
    TRUST_ERR="script $_script is not a regular file"
    return 1
  fi

  _uid=$(get_uid "$_script") || {
    TRUST_ERR="failed to stat uid for script $_script"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    TRUST_ERR="script $_script owned by uid $_uid (expected $_expected_uid)"
    return 1
  fi

  _mode=$(get_mode "$_script") || {
    TRUST_ERR="failed to stat mode for script $_script"
    return 1
  }
  case "$_mode" in
    *[2367]?|*[2367])
      TRUST_ERR="script $_script has unsafe mode $_mode (group/world-writable)"
      return 1
      ;;
  esac

  return 0
}

verify_trusted_log() {
  _log="$1"
  _expected_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_log" ]; then
    TRUST_ERR="empty log path"
    return 1
  fi

  _parent=$(dirname "$_log")
  if ! verify_trusted_dir "$_parent" "$_expected_uid"; then
    TRUST_ERR="log parent $TRUST_ERR"
    return 1
  fi

  if [ -L "$_log" ]; then
    TRUST_ERR="log $_log is a symlink"
    return 1
  fi

  if [ -e "$_log" ]; then
    if [ ! -f "$_log" ]; then
      TRUST_ERR="log $_log is not a regular file"
      return 1
    fi
    _uid=$(get_uid "$_log") || {
      TRUST_ERR="failed to stat uid for log $_log"
      return 1
    }
    if [ "$_uid" != "$_expected_uid" ]; then
      TRUST_ERR="log $_log owned by uid $_uid (expected $_expected_uid)"
      return 1
    fi
    _mode=$(get_mode "$_log") || {
      TRUST_ERR="failed to stat mode for log $_log"
      return 1
    }
    case "$_mode" in
      *[2367]?|*[2367])
        TRUST_ERR="log $_log has unsafe mode $_mode (group/world-writable)"
        return 1
        ;;
    esac
  fi

  return 0
}

# Verify $CH and $CH/root/deck are real root-owned directories before calling chroot.
verify_chroot_paths() {
  _ch="${1:-$CH}"
  _expected_uid="${2:-0}"
  verify_trusted_dir "$_ch" "$_expected_uid" || return 1
  verify_trusted_dir "$_ch/root/deck" "$_expected_uid" || return 1
  return 0
}

# Verify that an optional bind-mount target and every existing parent directory
# under the chroot root ($CH) are not symlinks or non-directories.
verify_chroot_mount_target() {
  _vmt_target="$1"
  _vmt_root="${2:-$CH}"
  TRUST_ERR=""

  if [ -z "$_vmt_root" ] || [ -z "$_vmt_target" ]; then
    TRUST_ERR="empty mount target or chroot root"
    return 1
  fi

  while [ "$_vmt_root" != "/" ] && [ "${_vmt_root%/}" != "$_vmt_root" ]; do
    _vmt_root="${_vmt_root%/}"
  done
  while [ "$_vmt_target" != "/" ] && [ "${_vmt_target%/}" != "$_vmt_target" ]; do
    _vmt_target="${_vmt_target%/}"
  done

  if [ -L "$_vmt_root" ]; then
    TRUST_ERR="chroot root $_vmt_root is a symlink"
    return 1
  fi

  case "$_vmt_target" in
    "$_vmt_root"/*) _vmt_rel="${_vmt_target#$_vmt_root/}" ;;
    *)
      TRUST_ERR="mount target $_vmt_target is outside chroot $_vmt_root"
      return 1
      ;;
  esac

  _vmt_cur="$_vmt_root"
  while [ -n "$_vmt_rel" ]; do
    case "$_vmt_rel" in
      */*)
        _vmt_seg="${_vmt_rel%%/*}"
        _vmt_rel="${_vmt_rel#*/}"
        ;;
      *)
        _vmt_seg="$_vmt_rel"
        _vmt_rel=""
        ;;
    esac
    [ -n "$_vmt_seg" ] || continue
    _vmt_cur="$_vmt_cur/$_vmt_seg"
    if [ -L "$_vmt_cur" ]; then
      TRUST_ERR="mount path $_vmt_cur is a symlink"
      return 1
    fi
    if [ -e "$_vmt_cur" ] && [ ! -d "$_vmt_cur" ]; then
      TRUST_ERR="mount path $_vmt_cur exists and is not a directory"
      return 1
    fi
  done

  return 0
}

get_size() {
  _path="$1"
  if [ ! -f "$_path" ] || [ -L "$_path" ]; then
    return 1
  fi
  _out=$(stat -c '%s' "$_path" 2>/dev/null) || _out=$(stat -f '%z' "$_path" 2>/dev/null) || _out=$(wc -c < "$_path" 2>/dev/null | tr -d '[:space:]') || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

get_mtime() {
  _path="$1"
  _out=$(stat -c '%Y' "$_path" 2>/dev/null) || _out=$(stat -f '%m' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

_rotate_lock_is_stale() {
  _rl_dir="$1"
  _rl_stale_secs="$2"
  _rl_now="$3"

  _rl_ts=""
  if [ -f "$_rl_dir/owner" ] && [ ! -L "$_rl_dir/owner" ]; then
    # owner format: "<pid> <epoch_sec>"
    if read -r _rl_pid _rl_owner_ts < "$_rl_dir/owner" 2>/dev/null; then
      case "$_rl_owner_ts" in
        ''|*[!0-9]*) ;;
        *) _rl_ts="$_rl_owner_ts" ;;
      esac
    fi
  fi

  _rl_mtime=$(get_mtime "$_rl_dir") || _rl_mtime=""

  if [ -n "$_rl_ts" ] && [ $((_rl_now - _rl_ts)) -ge "$_rl_stale_secs" ]; then
    return 0
  fi
  if [ -n "$_rl_mtime" ] && [ $((_rl_now - _rl_mtime)) -ge "$_rl_stale_secs" ]; then
    return 0
  fi
  return 1
}

rotate_log() {
  _log="$1"
  _max_bytes="${2:-$LOG_MAX_BYTES}"
  _max_backups="${3:-$LOG_MAX_BACKUPS}"
  _stale_secs="${4:-${LOG_ROTATE_LOCK_STALE_SECS:-30}}"
  _wait_secs="${5:-${LOG_ROTATE_LOCK_WAIT_SECS:-5}}"

  [ -n "$_log" ] || return 0
  [ ! -L "$_log" ] && [ -f "$_log" ] || return 0
  case "$_max_bytes" in
    ''|*[!0-9]*) return 0 ;;
  esac
  [ "$_max_bytes" -gt 0 ] || return 0
  case "$_max_backups" in
    ''|*[!0-9]*) _max_backups=3 ;;
  esac
  case "$_stale_secs" in
    ''|*[!0-9]*|0) _stale_secs=30 ;;
  esac
  case "$_wait_secs" in
    ''|*[!0-9]*) _wait_secs=5 ;;
  esac

  _size=$(get_size "$_log") || return 0
  if [ "$_size" -lt "$_max_bytes" ]; then
    return 0
  fi

  _lock_dir="${_log}.rotate.lock"
  if [ -L "$_lock_dir" ]; then
    return 0
  fi

  _acquired=0
  _start_ts=$(date +%s 2>/dev/null) || _start_ts=0
  _deadline=$((_start_ts + _wait_secs))
  _attempt=0
  while true; do
    if [ -L "$_lock_dir" ]; then
      return 0
    fi
    if mkdir "$_lock_dir" 2>/dev/null; then
      chmod 700 "$_lock_dir" 2>/dev/null || true
      _now_ts=$(date +%s 2>/dev/null) || _now_ts=0
      printf '%s %s\n' "$$" "$_now_ts" > "$_lock_dir/owner" 2>/dev/null || true
      _acquired=1
      break
    fi

    if [ -L "$_lock_dir" ] || [ ! -d "$_lock_dir" ]; then
      return 0
    fi

    _now_ts=$(date +%s 2>/dev/null) || _now_ts=0
    if _rotate_lock_is_stale "$_lock_dir" "$_stale_secs" "$_now_ts"; then
      _attempt=$((_attempt + 1))
      _reclaim="${_lock_dir}.reclaim.$$.${_attempt}"
      if mv "$_lock_dir" "$_reclaim" 2>/dev/null; then
        rm -rf "$_reclaim" 2>/dev/null || true
        continue
      fi
    fi

    if [ "$_now_ts" -gt "$_deadline" ] || [ "$_wait_secs" -eq 0 ]; then
      return 0
    fi
    sleep 0.05 2>/dev/null || sleep 1
  done

  if [ "$_acquired" -ne 1 ]; then
    return 0
  fi

  # Re-verify target and re-check size under the lock so a second waiter exits cleanly
  if [ ! -L "$_log" ] && [ -f "$_log" ]; then
    _size=$(get_size "$_log") || _size=0
    if [ "$_size" -ge "$_max_bytes" ]; then
      if [ "$_max_backups" -gt 0 ]; then
        rm -f "${_log}.${_max_backups}" 2>/dev/null
        _i=$((_max_backups - 1))
        while [ "$_i" -ge 1 ]; do
          _next=$((_i + 1))
          if [ -f "${_log}.${_i}" ] && [ ! -L "${_log}.${_i}" ]; then
            mv -f "${_log}.${_i}" "${_log}.${_next}" 2>/dev/null || true
          fi
          _i=$((_i - 1))
        done
        rm -f "${_log}.1" 2>/dev/null
        cp "${_log}" "${_log}.1" 2>/dev/null && chmod 600 "${_log}.1" 2>/dev/null || true
      fi
      : > "${_log}" 2>/dev/null || true
    fi
  fi

  rm -f "$_lock_dir/owner" 2>/dev/null || true
  rmdir "$_lock_dir" 2>/dev/null || rm -rf "$_lock_dir" 2>/dev/null || true
  return 0
}

prepare_host_log() {
  _phl_uid="${1:-${DECK_EXPECTED_UID:-0}}"
  verify_chroot_paths "$CH" "$_phl_uid" || return 1
  if [ ! -e "$LOG_DIR" ] && [ ! -L "$LOG_DIR" ]; then
    mkdir -p "$LOG_DIR" 2>/dev/null && chmod 700 "$LOG_DIR" 2>/dev/null
  fi
  verify_trusted_dir "$LOG_DIR" "$_phl_uid" || return 1
  verify_trusted_log "$HOST_LOG" "$_phl_uid"
}

kmsg_log() {
  _km_msg="$1"
  if [ -n "${KMSG:-}" ] && [ ! -L "$KMSG" ] && [ -w "$KMSG" ]; then
    if [ -c "$KMSG" ] || [ -f "$KMSG" ]; then
      printf '[ghost-deck] %s\n' "$_km_msg" >> "$KMSG" 2>/dev/null || true
    fi
  fi
  return 0
}


boot_log() {
  _msg="$1"
  _expected_uid="${2:-${DECK_EXPECTED_UID:-0}}"
  kmsg_log "$_msg"
  if prepare_host_log "$_expected_uid"; then
    rotate_log "$HOST_LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS"
    printf '%s\n' "$_msg" >> "$HOST_LOG"
  else
    kmsg_log "[BOOT] REFUSED host_log: $TRUST_ERR"
    printf '%s\n' "$_msg" >&2
  fi
}

# Atomically persist a structured boot-health state file after verifying parent
# directory and target/temp file trust (ownership, permissions, no symlinks).
# Usage: write_boot_health <phase> <status> <consecutive_failures> <last_error> [expected_uid] [target_file]
write_boot_health() {
  _bh_phase="${1:-unknown}"
  _bh_status="${2:-UNKNOWN}"
  _bh_failures="${3:-0}"
  _bh_reason="${4:-none}"
  _bh_uid="${5:-${BOOT_HEALTH_EXPECTED_UID:-0}}"
  if [ "$#" -ge 6 ]; then
    _bh_file="$6"
  else
    _bh_file="${BOOT_HEALTH_FILE:-/data/adb/edge-core/boot-health.state}"
  fi

  case "$_bh_failures" in
    ''|*[!0-9]*) _bh_failures=0 ;;
  esac

  if [ -z "$_bh_file" ]; then
    TRUST_ERR="empty boot health path"
    kmsg_log "[BOOT] REFUSED boot_health: $TRUST_ERR"
    return 1
  fi

  _bh_dir=$(dirname "$_bh_file")
  if [ ! -e "$_bh_dir" ] && [ ! -L "$_bh_dir" ]; then
    mkdir -p "$_bh_dir" 2>/dev/null && chmod 700 "$_bh_dir" 2>/dev/null || true
  fi

  if ! verify_trusted_dir "$_bh_dir" "$_bh_uid"; then
    kmsg_log "[BOOT] REFUSED boot_health ($_bh_file): $TRUST_ERR"
    return 1
  fi
  if ! verify_trusted_log "$_bh_file" "$_bh_uid"; then
    kmsg_log "[BOOT] REFUSED boot_health ($_bh_file): $TRUST_ERR"
    return 1
  fi

  _bh_tmp="${_bh_file}.tmp.$$"
  if ! verify_trusted_log "$_bh_tmp" "$_bh_uid"; then
    kmsg_log "[BOOT] REFUSED boot_health temp ($_bh_tmp): $TRUST_ERR"
    return 1
  fi

  _bh_reason=$(printf '%s' "$_bh_reason" | tr '\r\n' '  ')
  [ -n "$_bh_reason" ] || _bh_reason="none"
  _bh_ts=$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "1970-01-01T00:00:00Z")

  if ! (
    umask 077
    printf 'phase=%s\nstatus=%s\nconsecutive_failures=%s\nlast_error=%s\nupdated_utc=%s\n' \
      "$_bh_phase" "$_bh_status" "$_bh_failures" "$_bh_reason" "$_bh_ts" > "$_bh_tmp"
  ) 2>/dev/null; then
    rm -f "$_bh_tmp" 2>/dev/null || true
    kmsg_log "[BOOT] ERROR failed to write boot_health temp $_bh_tmp"
    return 1
  fi

  chmod 600 "$_bh_tmp" 2>/dev/null || true
  if ! mv -f "$_bh_tmp" "$_bh_file" 2>/dev/null; then
    rm -f "$_bh_tmp" 2>/dev/null || true
    kmsg_log "[BOOT] ERROR failed to rename boot_health temp $_bh_tmp -> $_bh_file"
    return 1
  fi

  sync 2>/dev/null || true
  return 0
}

# Secondary post-boot diagnostic check for the early-boot a506_zap PIL guard.
# Records the persisted post-fs-data.d guard status and live /firmware/image segment
# presence into both the host deck log and /dev/kmsg without modifying /firmware.
check_pil_guard_status() {
  _pil_uid="${1:-${DECK_EXPECTED_UID:-0}}"
  _pil_state="MISSING_STATUS_FILE"

  if [ -n "${PIL_STATUS_FILE:-}" ] && [ ! -L "$PIL_STATUS_FILE" ] && [ -f "$PIL_STATUS_FILE" ]; then
    _pil_parent=$(dirname "$PIL_STATUS_FILE")
    if verify_trusted_dir "$_pil_parent" "$_pil_uid" && verify_trusted_log "$PIL_STATUS_FILE" "$_pil_uid"; then
      _pil_state=$(head -n 1 "$PIL_STATUS_FILE" 2>/dev/null | tr -d '\r')
      [ -n "$_pil_state" ] || _pil_state="EMPTY_STATUS_FILE"
    else
      _pil_state="UNTRUSTED_STATUS_FILE($TRUST_ERR)"
    fi
  elif [ -L "${PIL_STATUS_FILE:-}" ]; then
    _pil_state="SYMLINK_STATUS_FILE"
  fi

  _pil_missing=""
  if [ -L "$PIL_FIRMWARE_IMAGE_DIR" ]; then
    _pil_missing="SYMLINK_DIR"
  elif [ ! -d "$PIL_FIRMWARE_IMAGE_DIR" ]; then
    _pil_missing="MISSING_DIR"
  else
    for _pil_seg in a506_zap.mdt a506_zap.b00 a506_zap.b01 a506_zap.b02; do
      if [ -L "$PIL_FIRMWARE_IMAGE_DIR/$_pil_seg" ] || [ ! -f "$PIL_FIRMWARE_IMAGE_DIR/$_pil_seg" ]; then
        _pil_missing="${_pil_missing:+$_pil_missing,}$_pil_seg"
      fi
    done
  fi

  if [ -z "$_pil_missing" ]; then
    _pil_line="[BOOT][PIL] a506_zap guard: $_pil_state | firmware_image=PRESENT"
  else
    _pil_line="[BOOT][PIL] a506_zap guard: $_pil_state | firmware_image=MISSING($_pil_missing)"
  fi

  boot_log "$_pil_line" "$_pil_uid"
}

# Compute a portable content digest for pstore deduplication (sha256sum with POSIX cksum fallback).
pstore_file_digest() {
  _pfd_path="$1"
  [ -f "$_pfd_path" ] && [ ! -L "$_pfd_path" ] || return 1

  if command -v sha256sum >/dev/null 2>&1; then
    if _pfd_out=$(sha256sum "$_pfd_path" 2>/dev/null); then
      _pfd_hex="${_pfd_out%%[ 	]*}"
      case "$_pfd_hex" in
        ''|*[!0-9a-fA-F]*) ;;
        *)
          if [ "${#_pfd_hex}" -eq 64 ]; then
            printf 'sha256:%s\n' "$_pfd_hex"
            return 0
          fi
          ;;
      esac
    fi
  fi

  if command -v cksum >/dev/null 2>&1; then
    if _pfd_out=$(cksum "$_pfd_path" 2>/dev/null); then
      _pfd_crc="${_pfd_out%%[ 	]*}"
      _pfd_rest="${_pfd_out#*[ 	]}"
      while [ "${_pfd_rest# }" != "$_pfd_rest" ]; do
        _pfd_rest="${_pfd_rest# }"
      done
      while [ "${_pfd_rest#	}" != "$_pfd_rest" ]; do
        _pfd_rest="${_pfd_rest#	}"
      done
      _pfd_len="${_pfd_rest%%[ 	]*}"
      case "$_pfd_crc" in
        ''|*[!0-9]*) return 1 ;;
      esac
      case "$_pfd_len" in
        ''|*[!0-9]*) return 1 ;;
      esac
      printf 'cksum:%s:%s\n' "$_pfd_crc" "$_pfd_len"
      return 0
    fi
  fi

  return 1
}

# Validate a single line in the trusted pstore hash index.
pstore_validate_hash_line() {
  _pvh_line="$1"
  case "$_pvh_line" in
    sha256:*)
      _pvh_val="${_pvh_line#sha256:}"
      case "$_pvh_val" in
        ''|*[!0-9a-fA-F]*) return 1 ;;
      esac
      [ "${#_pvh_val}" -eq 64 ] || return 1
      return 0
      ;;
    cksum:*)
      _pvh_rest="${_pvh_line#cksum:}"
      case "$_pvh_rest" in
        *:*)
          _pvh_crc="${_pvh_rest%%:*}"
          _pvh_len="${_pvh_rest#*:}"
          case "$_pvh_crc" in
            ''|*[!0-9]*) return 1 ;;
          esac
          case "$_pvh_len" in
            ''|*[!0-9]*) return 1 ;;
          esac
          return 0
          ;;
        *) return 1 ;;
      esac
      ;;
    *)
      return 1
      ;;
  esac
}

# Check whether a digest already exists in the trusted pstore hash index.
pstore_hash_exists() {
  _phe_file="$1"
  _phe_digest="$2"
  [ -f "$_phe_file" ] && [ ! -L "$_phe_file" ] || return 1
  while IFS= read -r _phe_line || [ -n "$_phe_line" ]; do
    if [ "$_phe_line" = "$_phe_digest" ]; then
      return 0
    fi
  done < "$_phe_file"
  return 1
}

# Atomically write a trusted state file inside PSTORE_ARCHIVE_DIR with mode 0600 and sync.
pstore_write_trusted_file() {
  _pwt_file="$1"
  _pwt_content="$2"
  _pwt_uid="${3:-0}"

  if ! verify_trusted_log "$_pwt_file" "$_pwt_uid"; then
    boot_log "[BOOT] REFUSED pstore state ($_pwt_file): $TRUST_ERR" "$_pwt_uid"
    return 1
  fi

  _pwt_tmp="${_pwt_file}.tmp.$$"
  if ! verify_trusted_log "$_pwt_tmp" "$_pwt_uid"; then
    boot_log "[BOOT] REFUSED pstore state temp ($_pwt_tmp): $TRUST_ERR" "$_pwt_uid"
    return 1
  fi

  if ! (
    umask 077
    printf '%s\n' "$_pwt_content" > "$_pwt_tmp"
  ) 2>/dev/null; then
    rm -f "$_pwt_tmp" 2>/dev/null || true
    boot_log "[BOOT] ERROR failed to write pstore state temp $_pwt_tmp" "$_pwt_uid"
    return 1
  fi

  chmod 600 "$_pwt_tmp" 2>/dev/null || true
  if ! mv -f "$_pwt_tmp" "$_pwt_file" 2>/dev/null; then
    rm -f "$_pwt_tmp" 2>/dev/null || true
    boot_log "[BOOT] ERROR failed to rename pstore state temp $_pwt_tmp -> $_pwt_file" "$_pwt_uid"
    return 1
  fi

  sync 2>/dev/null || true
  return 0
}

# Atomically append a validated digest entry to the trusted pstore hash index.
pstore_append_hash_index() {
  _pah_file="$1"
  _pah_digest="$2"
  _pah_uid="${3:-0}"

  if ! verify_trusted_log "$_pah_file" "$_pah_uid"; then
    boot_log "[BOOT] REFUSED pstore hash index ($_pah_file): $TRUST_ERR" "$_pah_uid"
    return 1
  fi

  _pah_tmp="${_pah_file}.tmp.$$"
  if ! verify_trusted_log "$_pah_tmp" "$_pah_uid"; then
    boot_log "[BOOT] REFUSED pstore hash index temp ($_pah_tmp): $TRUST_ERR" "$_pah_uid"
    return 1
  fi

  if ! (
    umask 077
    : > "$_pah_tmp" || exit 1
    if [ -f "$_pah_file" ]; then
      while IFS= read -r _pah_line || [ -n "$_pah_line" ]; do
        printf '%s\n' "$_pah_line" >> "$_pah_tmp" || exit 1
      done < "$_pah_file"
    fi
    printf '%s\n' "$_pah_digest" >> "$_pah_tmp" || exit 1
  ) 2>/dev/null; then
    rm -f "$_pah_tmp" 2>/dev/null || true
    boot_log "[BOOT] ERROR failed to write pstore hash index temp $_pah_tmp" "$_pah_uid"
    return 1
  fi

  chmod 600 "$_pah_tmp" 2>/dev/null || true
  if ! mv -f "$_pah_tmp" "$_pah_file" 2>/dev/null; then
    rm -f "$_pah_tmp" 2>/dev/null || true
    boot_log "[BOOT] ERROR failed to rename pstore hash index temp $_pah_tmp -> $_pah_file" "$_pah_uid"
    return 1
  fi

  sync 2>/dev/null || true
  return 0
}

# Copy panic/ramoops artifacts from /sys/fs/pstore into a bounded, sequence-numbered archive
# with content-digest deduplication and legacy-first pruning.
harvest_pstore() {
  _expected_uid="${1:-0}"
  if [ ! -d "$PSTORE_DIR" ] || [ -L "$PSTORE_DIR" ]; then
    return 0
  fi

  _found=0
  for _src in "$PSTORE_DIR"/console-ramoops* "$PSTORE_DIR"/dmesg-ramoops*; do
    if [ -f "$_src" ] && [ ! -L "$_src" ]; then
      _found=1
      break
    fi
  done
  if [ "$_found" -eq 0 ]; then
    return 0
  fi

  if ! prepare_host_log "$_expected_uid"; then
    kmsg_log "[BOOT] REFUSED pstore harvest: $TRUST_ERR"
    printf '[BOOT] REFUSED pstore harvest: %s\n' "$TRUST_ERR" >&2
    return 1
  fi

  if [ ! -e "$PSTORE_ARCHIVE_DIR" ] && [ ! -L "$PSTORE_ARCHIVE_DIR" ]; then
    mkdir -p "$PSTORE_ARCHIVE_DIR" 2>/dev/null && chmod 700 "$PSTORE_ARCHIVE_DIR" 2>/dev/null
  fi
  if ! verify_trusted_dir "$PSTORE_ARCHIVE_DIR" "$_expected_uid"; then
    boot_log "[BOOT] REFUSED pstore archive dir: $TRUST_ERR" "$_expected_uid"
    return 1
  fi

  _seq_file="$PSTORE_ARCHIVE_DIR/.pstore_seq"
  _hash_file="$PSTORE_ARCHIVE_DIR/.pstore_hashes"

  if ! verify_trusted_log "$_seq_file" "$_expected_uid"; then
    boot_log "[BOOT] REFUSED pstore sequence state ($_seq_file): $TRUST_ERR" "$_expected_uid"
    return 1
  fi
  if ! verify_trusted_log "$_hash_file" "$_expected_uid"; then
    boot_log "[BOOT] REFUSED pstore hash index ($_hash_file): $TRUST_ERR" "$_expected_uid"
    return 1
  fi

  _seq=0
  if [ -e "$_seq_file" ]; then
    _seq_raw=$(cat "$_seq_file" 2>/dev/null) || {
      boot_log "[BOOT] REFUSED pstore sequence state: failed to read $_seq_file" "$_expected_uid"
      return 1
    }
    case "$_seq_raw" in
      ''|*[!0-9]*)
        boot_log "[BOOT] REFUSED pstore sequence state: corrupt sequence counter in $_seq_file" "$_expected_uid"
        return 1
        ;;
    esac
    _seq="$_seq_raw"
    while [ "${#_seq}" -gt 1 ] && [ "${_seq#0}" != "$_seq" ]; do
      _seq="${_seq#0}"
    done
  else
    for _f in "$PSTORE_ARCHIVE_DIR"/seq[0-9]*_*; do
      [ -f "$_f" ] && [ ! -L "$_f" ] || continue
      _bn=$(basename "$_f")
      _s="${_bn#seq}"
      _s="${_s%%_*}"
      case "$_s" in
        ''|*[!0-9]*) continue ;;
      esac
      while [ "${#_s}" -gt 1 ] && [ "${_s#0}" != "$_s" ]; do
        _s="${_s#0}"
      done
      if [ "$_s" -gt "$_seq" ]; then
        _seq="$_s"
      fi
    done
  fi

  if [ -e "$_hash_file" ]; then
    while IFS= read -r _hline || [ -n "$_hline" ]; do
      if ! pstore_validate_hash_line "$_hline"; then
        boot_log "[BOOT] REFUSED pstore hash index: corrupt entry in $_hash_file" "$_expected_uid"
        return 1
      fi
    done < "$_hash_file"
  fi

  _ts=$(date -u '+%Y%m%dT%H%M%SZ' 2>/dev/null || echo "00000000T000000Z")
  _copied=0
  for _src in "$PSTORE_DIR"/console-ramoops* "$PSTORE_DIR"/dmesg-ramoops*; do
    if [ -f "$_src" ] && [ ! -L "$_src" ]; then
      _digest=$(pstore_file_digest "$_src") || {
        boot_log "[BOOT] WARN pstore digest failed for $_src; skipping" "$_expected_uid"
        continue
      }
      if pstore_hash_exists "$_hash_file" "$_digest"; then
        continue
      fi

      _next_seq=$((_seq + 1))
      _seq_tag=$(printf 'seq%06d' "$_next_seq")
      _base=$(basename "$_src")
      _dst="$PSTORE_ARCHIVE_DIR/${_seq_tag}_${_ts}_${_base}"
      if [ -e "$_dst" ] || [ -L "$_dst" ]; then
        _n=1
        while [ -e "${_dst}.${_n}" ] || [ -L "${_dst}.${_n}" ]; do
          _n=$((_n + 1))
        done
        _dst="${_dst}.${_n}"
      fi

      if ( umask 077; cp "$_src" "$_dst" ) 2>/dev/null; then
        chmod 600 "$_dst" 2>/dev/null || true
        if ! pstore_write_trusted_file "$_seq_file" "$_next_seq" "$_expected_uid"; then
          rm -f "$_dst" 2>/dev/null || true
          return 1
        fi
        if ! pstore_append_hash_index "$_hash_file" "$_digest" "$_expected_uid"; then
          rm -f "$_dst" 2>/dev/null || true
          return 1
        fi
        _seq="$_next_seq"
        _copied=$((_copied + 1))
        sync 2>/dev/null || true
        if [ "${PSTORE_CONSUME_SOURCE:-0}" = "1" ]; then
          rm -f "$_src" 2>/dev/null || true
        fi
      fi
    fi
  done

  _max="${PSTORE_MAX_FILES:-20}"
  case "$_max" in
    ''|*[!0-9]*) _max=20 ;;
  esac
  if [ "$_max" -gt 0 ]; then
    _count=0
    for _f in "$PSTORE_ARCHIVE_DIR"/*; do
      [ -f "$_f" ] && [ ! -L "$_f" ] || continue
      _bn=$(basename "$_f")
      case "$_bn" in
        .*) continue ;;
      esac
      _count=$((_count + 1))
    done
    if [ "$_count" -gt "$_max" ]; then
      _excess=$((_count - _max))
      _removed=0
      for _f in "$PSTORE_ARCHIVE_DIR"/*; do
        if [ "$_removed" -ge "$_excess" ]; then
          break
        fi
        [ -f "$_f" ] && [ ! -L "$_f" ] || continue
        _bn=$(basename "$_f")
        case "$_bn" in
          .*|seq[0-9]*_*) continue ;;
        esac
        rm -f "$_f" 2>/dev/null || true
        _removed=$((_removed + 1))
      done
      if [ "$_removed" -lt "$_excess" ]; then
        for _f in "$PSTORE_ARCHIVE_DIR"/seq[0-9]*_*; do
          if [ "$_removed" -ge "$_excess" ]; then
            break
          fi
          [ -f "$_f" ] && [ ! -L "$_f" ] || continue
          rm -f "$_f" 2>/dev/null || true
          _removed=$((_removed + 1))
        done
      fi
    fi
  fi

  if [ "$_copied" -gt 0 ]; then
    boot_log "[BOOT] harvested $_copied pstore file(s) into $PSTORE_ARCHIVE_DIR" "$_expected_uid"
    sync 2>/dev/null || true
  fi
  return 0
}

# Exact field-2 match against /proc/mounts (or configurable test path).
is_mounted() {
  _im_target="${1:-}"
  _im_mounts="${2:-${PROC_MOUNTS:-/proc/mounts}}"
  [ -n "$_im_target" ] || return 1
  [ -r "$_im_mounts" ] || return 1

  _im_mnt=""
  while IFS=' 	' read -r _im_src _im_mnt _im_rest || [ -n "${_im_mnt:-}" ]; do
    if [ "${_im_mnt:-}" = "$_im_target" ]; then
      return 0
    fi
    _im_mnt=""
  done < "$_im_mounts"
  return 1
}

# Mount with bounded exponential backoff, stderr capture, boot_log diagnostics,
# and post-mount /proc/mounts verification.
# Usage: mount_with_retry <target> <required|optional> <mount-args...>
mount_with_retry() {
  if [ $# -lt 3 ]; then
    MOUNT_ERR="mount_with_retry requires target, mode, and mount arguments"
    boot_log "[BOOT] ERROR $MOUNT_ERR"
    return 1
  fi

  _mwr_target="$1"
  _mwr_mode="$2"
  shift 2

  if is_mounted "$_mwr_target"; then
    return 0
  fi

  _mwr_max="${MOUNT_MAX_ATTEMPTS:-4}"
  case "$_mwr_max" in
    ''|*[!0-9]*|0) _mwr_max=4 ;;
  esac

  _mwr_delay="${MOUNT_INITIAL_DELAY:-1}"
  case "$_mwr_delay" in
    ''|*[!0-9]*) _mwr_delay=1 ;;
  esac

  _mwr_attempt=1
  _mwr_rc=1
  _mwr_err=""

  while [ "$_mwr_attempt" -le "$_mwr_max" ]; do
    _mwr_err=$(mount "$@" 2>&1)
    _mwr_rc=$?

    if [ "$_mwr_rc" -eq 0 ]; then
      if is_mounted "$_mwr_target"; then
        return 0
      fi
      _mwr_rc=1
      if [ -n "$_mwr_err" ]; then
        _mwr_err="mount exited 0 but $_mwr_target not found in ${PROC_MOUNTS:-/proc/mounts} ($_mwr_err)"
      else
        _mwr_err="mount exited 0 but $_mwr_target not found in ${PROC_MOUNTS:-/proc/mounts}"
      fi
    fi

    _mwr_err=$(printf '%s' "$_mwr_err" | tr '\r\n' '  ')
    boot_log "[BOOT] mount failed target=$_mwr_target mode=$_mwr_mode attempt=$_mwr_attempt/$_mwr_max rc=$_mwr_rc err=${_mwr_err:-<no stderr>}"

    if [ "$_mwr_attempt" -lt "$_mwr_max" ]; then
      sleep "$_mwr_delay"
      _mwr_delay=$((_mwr_delay * 2))
    fi
    _mwr_attempt=$((_mwr_attempt + 1))
  done

  MOUNT_ERR="failed to mount $_mwr_target after $_mwr_max attempts (rc=$_mwr_rc: ${_mwr_err:-no stderr})"
  if [ "$_mwr_mode" = "optional" ]; then
    boot_log "[BOOT] WARN optional mount degraded: $MOUNT_ERR"
  else
    boot_log "[BOOT] ERROR required mount failed: $MOUNT_ERR"
  fi
  return 1
}

# --- prepare chroot kernel interfaces (idempotent) ---
prep() {
  TRUST_ERR=""
  MOUNT_ERR=""
  verify_trusted_dir "$CH" 0 || return 1

  # 1. /proc (required)
  if ! is_mounted "$CH/proc"; then
    _prep_mkdir_err=$(mkdir -p "$CH/proc" 2>&1)
    _prep_mkdir_rc=$?
    if [ "$_prep_mkdir_rc" -ne 0 ]; then
      _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
      MOUNT_ERR="failed to create $CH/proc (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
      boot_log "[BOOT] ERROR required mount prep failed: $MOUNT_ERR"
      return 1
    fi
    mount_with_retry "$CH/proc" required -t proc proc "$CH/proc" || return 1
  fi

  # 2. /dev bind mount (required)
  if ! is_mounted "$CH/dev"; then
    _prep_mkdir_err=$(mkdir -p "$CH/dev" 2>&1)
    _prep_mkdir_rc=$?
    if [ "$_prep_mkdir_rc" -ne 0 ]; then
      _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
      MOUNT_ERR="failed to create $CH/dev (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
      boot_log "[BOOT] ERROR required mount prep failed: $MOUNT_ERR"
      return 1
    fi
    mount_with_retry "$CH/dev" required -o bind /dev "$CH/dev" || return 1
  fi

  # 3. /dev/pts (required; create mount point ONLY after /dev bind mount succeeds)
  if ! is_mounted "$CH/dev/pts"; then
    _prep_mkdir_err=$(mkdir -p "$CH/dev/pts" 2>&1)
    _prep_mkdir_rc=$?
    if [ "$_prep_mkdir_rc" -ne 0 ]; then
      _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
      MOUNT_ERR="failed to create $CH/dev/pts (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
      boot_log "[BOOT] ERROR required mount prep failed: $MOUNT_ERR"
      return 1
    fi
    mount_with_retry "$CH/dev/pts" required -t devpts devpts "$CH/dev/pts" || return 1
  fi

  # 4. Android Wi-Fi control sockets bind mount (optional)
  _wifi_dst="${WIFI_SOCKETS_DST:-$CH/data/misc/wifi/sockets}"
  _wifi_vendor_dst="${WIFI_SOCKETS_VENDOR_DST:-$CH/data/vendor/wifi/wpa/sockets}"
  _wifi_src=""
  if [ -n "${WIFI_SOCKETS_SRC:-}" ]; then
    _wifi_src="$WIFI_SOCKETS_SRC"
  elif [ -L "$WIFI_SOCKETS_VENDOR_SRC" ]; then
    boot_log "[BOOT] WARN optional mount refused: vendor wifi sockets source $WIFI_SOCKETS_VENDOR_SRC is a symlink"
    _wifi_src="$WIFI_SOCKETS_LEGACY_SRC"
  elif [ -d "$WIFI_SOCKETS_VENDOR_SRC" ]; then
    _wifi_src="$WIFI_SOCKETS_VENDOR_SRC"
  else
    _wifi_src="$WIFI_SOCKETS_LEGACY_SRC"
  fi

  if [ -L "$_wifi_src" ]; then
    boot_log "[BOOT] WARN optional mount refused: wifi sockets source $_wifi_src is a symlink"
  elif [ -L "$_wifi_dst" ]; then
    boot_log "[BOOT] WARN optional mount refused: wifi sockets target $_wifi_dst is a symlink"
  elif ! is_mounted "$_wifi_dst"; then
    _prep_mkdir_err=$(mkdir -p "$_wifi_dst" 2>&1)
    _prep_mkdir_rc=$?
    if [ "$_prep_mkdir_rc" -ne 0 ]; then
      _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
      boot_log "[BOOT] WARN optional mount degraded: failed to create $_wifi_dst (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
    else
      mount_with_retry "$_wifi_dst" optional -o bind "$_wifi_src" "$_wifi_dst" || true
    fi
  fi

  # 4b. Mirror vendor Wi-Fi sockets into chroot vendor path when host vendor dir exists (optional)
  if [ -d "$WIFI_SOCKETS_VENDOR_SRC" ] && [ ! -L "$WIFI_SOCKETS_VENDOR_SRC" ] && [ "$_wifi_vendor_dst" != "$_wifi_dst" ]; then
    if [ -L "$_wifi_vendor_dst" ]; then
      boot_log "[BOOT] WARN optional mount refused: vendor wifi sockets target $_wifi_vendor_dst is a symlink"
    elif ! is_mounted "$_wifi_vendor_dst"; then
      _prep_mkdir_err=$(mkdir -p "$_wifi_vendor_dst" 2>&1)
      _prep_mkdir_rc=$?
      if [ "$_prep_mkdir_rc" -ne 0 ]; then
        _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
        boot_log "[BOOT] WARN optional mount degraded: failed to create $_wifi_vendor_dst (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
      else
        mount_with_retry "$_wifi_vendor_dst" optional -o bind "$WIFI_SOCKETS_VENDOR_SRC" "$_wifi_vendor_dst" || true
      fi
    fi
  fi

  # 5. /system bind (optional; rf_collector dumpsys fallback needs it)
  if ! is_mounted "$CH/system"; then
    if ! verify_chroot_mount_target "$CH/system" "$CH"; then
      boot_log "[BOOT] WARN optional mount refused: $TRUST_ERR"
    else
      _prep_mkdir_err=$(mkdir -p "$CH/system" 2>&1)
      _prep_mkdir_rc=$?
      if [ "$_prep_mkdir_rc" -ne 0 ]; then
        _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
        boot_log "[BOOT] WARN optional mount degraded: failed to create $CH/system (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
      else
        mount_with_retry "$CH/system" optional -o bind /system "$CH/system" || true
      fi
    fi
  fi

  # 6. /apex runtime bind (optional; /system/bin/linker64 resolves via /apex)
  if ! is_mounted "$CH/apex/com.android.runtime"; then
    if ! verify_chroot_mount_target "$CH/apex/com.android.runtime" "$CH"; then
      boot_log "[BOOT] WARN optional mount refused: $TRUST_ERR"
    else
      _prep_mkdir_err=$(mkdir -p "$CH/apex/com.android.runtime" 2>&1)
      _prep_mkdir_rc=$?
      if [ "$_prep_mkdir_rc" -ne 0 ]; then
        _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
        boot_log "[BOOT] WARN optional mount degraded: failed to create $CH/apex/com.android.runtime (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
      else
        mount_with_retry "$CH/apex/com.android.runtime" optional -o bind /apex/com.android.runtime "$CH/apex/com.android.runtime" || true
      fi
    fi
  fi

  # 7. Wi-Fi scan helper output (optional; app writes its private dir, chroot reads via bind)
  _ws_dst="$CH/data/adb/edge-core/wifiscan"
  if ! is_mounted "$_ws_dst"; then
    if ! verify_chroot_mount_target "$_ws_dst" "$CH"; then
      boot_log "[BOOT] WARN optional mount refused: $TRUST_ERR"
    elif [ -z "${WIFISCAN_APP_DIR:-}" ]; then
      boot_log "[BOOT] WARN optional mount degraded: WIFISCAN_APP_DIR is empty; skipping wifiscan mount"
    elif [ -L "$WIFISCAN_APP_DIR" ]; then
      boot_log "[BOOT] WARN optional mount refused: wifiscan app dir $WIFISCAN_APP_DIR is a symlink"
    elif [ ! -d "$WIFISCAN_APP_DIR" ]; then
      boot_log "[BOOT] WARN optional mount degraded: wifiscan app dir $WIFISCAN_APP_DIR does not exist; skipping wifiscan mount"
    else
      _ws_uid=$(get_uid "$WIFISCAN_APP_DIR") || _ws_uid=""
      _ws_gid=$(get_gid "$WIFISCAN_APP_DIR") || _ws_gid=""
      if [ -z "$_ws_uid" ] || [ -z "$_ws_gid" ]; then
        boot_log "[BOOT] WARN optional mount degraded: failed to stat uid/gid for $WIFISCAN_APP_DIR"
      elif [ "$_ws_uid" = "0" ] && [ "${WIFISCAN_ALLOW_ROOT_UID:-0}" != "1" ]; then
        boot_log "[BOOT] WARN optional mount refused: wifiscan app dir $WIFISCAN_APP_DIR owned by root uid 0"
      else
        _ws_files="$WIFISCAN_APP_DIR/files"
        if [ -L "$_ws_files" ]; then
          boot_log "[BOOT] WARN optional mount refused: wifiscan files dir $_ws_files is a symlink"
        else
          _ws_files_ok=1
          if [ ! -e "$_ws_files" ]; then
            _prep_mkdir_err=$(mkdir "$_ws_files" 2>&1)
            _prep_mkdir_rc=$?
            if [ "$_prep_mkdir_rc" -ne 0 ]; then
              _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
              boot_log "[BOOT] WARN optional mount degraded: failed to create $_ws_files (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
              _ws_files_ok=0
            fi
          fi
          if [ "$_ws_files_ok" -eq 1 ]; then
            if [ -L "$_ws_files" ] || [ ! -d "$_ws_files" ]; then
              boot_log "[BOOT] WARN optional mount refused: wifiscan files path $_ws_files is not a non-symlink directory"
            else
              _ws_chown_err=$(chown "${_ws_uid}:${_ws_gid}" "$_ws_files" 2>&1)
              _ws_chown_rc=$?
              if [ "$_ws_chown_rc" -ne 0 ]; then
                _ws_chown_err=$(printf '%s' "$_ws_chown_err" | tr '\r\n' '  ')
                boot_log "[BOOT] WARN optional mount degraded: failed to chown $_ws_files to ${_ws_uid}:${_ws_gid} (rc=$_ws_chown_rc: ${_ws_chown_err:-no stderr})"
              else
                _ws_chmod_err=$(chmod 755 "$_ws_files" 2>&1)
                _ws_chmod_rc=$?
                if [ "$_ws_chmod_rc" -ne 0 ]; then
                  _ws_chmod_err=$(printf '%s' "$_ws_chmod_err" | tr '\r\n' '  ')
                  boot_log "[BOOT] WARN optional mount degraded: failed to chmod $_ws_files (rc=$_ws_chmod_rc: ${_ws_chmod_err:-no stderr})"
                else
                  _prep_mkdir_err=$(mkdir -p "$_ws_dst" 2>&1)
                  _prep_mkdir_rc=$?
                  if [ "$_prep_mkdir_rc" -ne 0 ]; then
                    _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
                    boot_log "[BOOT] WARN optional mount degraded: failed to create $_ws_dst (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
                  else
                    mount_with_retry "$_ws_dst" optional -o bind "$_ws_files" "$_ws_dst" || true
                  fi
                fi
              fi
            fi
          fi
        fi
      fi
    fi
  fi

  TRUST_ERR=""
  MOUNT_ERR=""
  return 0
}

# --- one-shot boot-time BCB hygiene (runs asynchronously after sys.boot_completed=1) ---
run_bcb_hygiene_once() {
  if ! verify_trusted_script "$BCB_HELPER" "$BCB_EXPECTED_UID"; then
    boot_log "[BOOT] REFUSED bcb_hygiene.sh: $TRUST_ERR"
    return 1
  fi
  _sh="${BCB_SHELL:-/system/bin/sh}"
  if [ ! -x "$_sh" ]; then
    _sh="sh"
  fi
  "$_sh" "$BCB_HELPER"
  _rc=$?
  if [ "$_rc" -ne 0 ]; then
    boot_log "[BOOT] bcb_hygiene.sh exited with rc=$_rc"
  fi
  return "$_rc"
}

main_loop() {
  echo 1000000 > /sys/class/power_supply/usb/input_current_max 2>/dev/null
  export PATH=/system/bin:$PATH

  boot_log "[BOOT] 99-deck.sh starting"
  harvest_pstore || true
  if ! prep; then
    _ml_prep_err="${MOUNT_ERR:-${TRUST_ERR:-unknown prep error}}"
    boot_log "[BOOT] REFUSED prep: $_ml_prep_err"
  fi
  check_pil_guard_status 0

  # Run BCB inspection/clearing once per boot in the background so waiting for
  # sys.boot_completed=1 never delays chroot mounts, deck_supervisor.py, or sshd.
  run_bcb_hygiene_once >/dev/null 2>&1 </dev/null &

  # --- battery governor (graceful load shedding instead of brownout) ---
  if [ -f /data/adb/sentinel-core/power-governor.sh ]; then
    pgrep -f power-governor.sh >/dev/null 2>&1 || setsid sh /data/adb/sentinel-core/power-governor.sh >> /data/adb/sentinel-core/power-governor.log 2>&1 </dev/null &
  fi

  sync 2>/dev/null || true

  # --- supervise the deck supervisor ---
  _ml_loop_int="${LOOP_INTERVAL:-20}"
  case "$_ml_loop_int" in
    ''|*[!0-9]*|0) _ml_loop_int=20 ;;
  esac

  _ml_base="${BOOT_BACKOFF_BASE:-$_ml_loop_int}"
  case "$_ml_base" in
    ''|*[!0-9]*|0) _ml_base="$_ml_loop_int" ;;
  esac

  _ml_max="${BOOT_BACKOFF_MAX:-300}"
  case "$_ml_max" in
    ''|*[!0-9]*|0) _ml_max=300 ;;
  esac
  if [ "$_ml_base" -gt "$_ml_max" ]; then
    _ml_base="$_ml_max"
  fi

  _ml_degraded="${BOOT_DEGRADED_THRESHOLD:-3}"
  case "$_ml_degraded" in
    ''|*[!0-9]*|0) _ml_degraded=3 ;;
  esac

  _ml_hung="${BOOT_HUNG_THRESHOLD:-6}"
  case "$_ml_hung" in
    ''|*[!0-9]*|0) _ml_hung=6 ;;
  esac

  _ml_verify_delay="${BOOT_DAEMON_VERIFY_DELAY:-1}"
  case "$_ml_verify_delay" in
    ''|*[!0-9]*) _ml_verify_delay=1 ;;
  esac

  _ml_fail_chroot=0
  _ml_fail_prep=0
  _ml_fail_watchdog=0
  _ml_fail_sshd=0
  _ml_fail_total=0
  _ml_delay="$_ml_base"
  _ml_status="STARTING"
  _ml_last_phase=""

  _ml_loops=0
  while true; do
    if [ "${BOOT_MAX_LOOPS:-0}" -gt 0 ] && [ "$_ml_loops" -ge "$BOOT_MAX_LOOPS" ]; then
      break
    fi
    _ml_loops=$((_ml_loops + 1))

    _ml_cycle_failed=0
    _ml_cycle_phase=""
    _ml_cycle_err=""

    if ! verify_chroot_paths "$CH" 0; then
      _ml_fail_chroot=$((_ml_fail_chroot + 1))
      _ml_cycle_failed=1
      _ml_cycle_phase="stage1_chroot"
      _ml_cycle_err="${TRUST_ERR:-untrusted chroot paths}"
      if [ "$_ml_fail_chroot" -eq 1 ]; then
        boot_log "[BOOT] REFUSED chroot: $_ml_cycle_err"
      fi
    else
      _ml_fail_chroot=0

      if prepare_host_log; then
        rotate_log "$HOST_LOG" "$LOG_MAX_BYTES" "$LOG_MAX_BACKUPS"
      fi

      if ! prep; then
        _ml_fail_prep=$((_ml_fail_prep + 1))
        _ml_cycle_failed=1
        _ml_cycle_phase="stage1_prep"
        _ml_cycle_err="${MOUNT_ERR:-${TRUST_ERR:-unknown prep error}}"
        if [ "$_ml_fail_prep" -eq 1 ]; then
          boot_log "[BOOT] REFUSED chroot launch (prep failed): $_ml_cycle_err"
        fi
      else
        _ml_fail_prep=0

        _ml_wd_err=""
        if ! pgrep -f "/usr/bin/python3 -u /root/deck/deck_supervisor.py" >/dev/null 2>&1; then
          if verify_trusted_script "$DECK_DIR/deck_supervisor.py" 0; then
            if prepare_host_log; then
              chroot "$CH" /bin/sh -c "export PATH=/usr/bin:/bin:/usr/sbin:/sbin DECK_BIND_HOST=0.0.0.0; setsid /bin/sh /root/deck/deck_watchdog.sh >> $CHROOT_LOG 2>&1 </dev/null &"
            else
              boot_log "[BOOT] WARNING: host log untrusted ($TRUST_ERR); launching deck_supervisor.py without log file"
              chroot "$CH" /bin/sh -c 'export PATH=/usr/bin:/bin:/usr/sbin:/sbin DECK_BIND_HOST=0.0.0.0; setsid /bin/sh /root/deck/deck_watchdog.sh >/dev/null 2>&1 </dev/null &'
            fi
            _ml_wd_rc=$?
            if [ "$_ml_wd_rc" -ne 0 ]; then
              _ml_wd_err="deck_supervisor.py launch failed (rc=$_ml_wd_rc)"
            else
              if [ "$_ml_verify_delay" -gt 0 ]; then
                sleep "$_ml_verify_delay"
              fi
              if ! pgrep -f "/usr/bin/python3 -u /root/deck/deck_supervisor.py" >/dev/null 2>&1; then
                _ml_wd_err="deck_supervisor.py exited immediately after launch"
              else
                boot_log "[BOOT] deck supervisor (re)launched"
                sync 2>/dev/null || true
              fi
            fi
          else
            _ml_wd_err="REFUSED deck_supervisor.py: ${TRUST_ERR:-untrusted script}"
            if [ "$_ml_fail_watchdog" -eq 0 ]; then
              boot_log "[BOOT] $_ml_wd_err"
            fi
          fi
        fi

        if [ -n "$_ml_wd_err" ]; then
          _ml_fail_watchdog=$((_ml_fail_watchdog + 1))
          _ml_cycle_failed=1
          _ml_cycle_phase="stage1_watchdog"
          _ml_cycle_err="$_ml_wd_err"
          if [ "$_ml_fail_watchdog" -eq 1 ]; then
            boot_log "[BOOT] ERROR $_ml_wd_err"
          fi
        else
          _ml_fail_watchdog=0
        fi

        # chroot sshd keepalive
        _ml_sshd_err=""
        if ! pgrep -f "sshd -p 2222" >/dev/null 2>&1; then
          if prepare_host_log; then
            chroot "$CH" /usr/sbin/sshd -p 2222 2>>"$HOST_LOG"
          else
            boot_log "[BOOT] WARNING: host log untrusted ($TRUST_ERR); launching sshd without log file"
            chroot "$CH" /usr/sbin/sshd -p 2222 2>/dev/null
          fi
          _ml_sshd_rc=$?
          if [ "$_ml_sshd_rc" -ne 0 ]; then
            _ml_sshd_err="sshd launch failed (rc=$_ml_sshd_rc)"
          else
            if [ "$_ml_verify_delay" -gt 0 ]; then
              sleep "$_ml_verify_delay"
            fi
            if ! pgrep -f "sshd -p 2222" >/dev/null 2>&1; then
              _ml_sshd_err="sshd exited immediately after launch"
            else
              boot_log "[BOOT] sshd (re)launched"
              sync 2>/dev/null || true
            fi
          fi
        fi

        if [ -n "$_ml_sshd_err" ]; then
          _ml_fail_sshd=$((_ml_fail_sshd + 1))
          _ml_cycle_failed=1
          if [ -n "$_ml_cycle_phase" ]; then
            _ml_cycle_phase="stage1_daemons"
            _ml_cycle_err="$_ml_cycle_err; $_ml_sshd_err"
          else
            _ml_cycle_phase="stage1_sshd"
            _ml_cycle_err="$_ml_sshd_err"
          fi
          if [ "$_ml_fail_sshd" -eq 1 ]; then
            boot_log "[BOOT] ERROR $_ml_sshd_err"
          fi
        else
          _ml_fail_sshd=0
        fi
      fi
    fi

    if [ "$_ml_cycle_failed" -ne 0 ]; then
      _ml_fail_total=$((_ml_fail_total + 1))
      if [ "$_ml_fail_total" -ge "$_ml_hung" ]; then
        _ml_next_status="HUNG"
      elif [ "$_ml_fail_total" -ge "$_ml_degraded" ]; then
        _ml_next_status="DEGRADED"
      else
        _ml_next_status="RETRYING"
      fi

      if [ "$_ml_next_status" != "$_ml_status" ] || [ "$_ml_cycle_phase" != "$_ml_last_phase" ]; then
        boot_log "[BOOT] health ${_ml_status}->${_ml_next_status} phase=${_ml_cycle_phase} failures=${_ml_fail_total} backoff=${_ml_delay}s reason=${_ml_cycle_err}"
        _ml_status="$_ml_next_status"
        _ml_last_phase="$_ml_cycle_phase"
      fi

      write_boot_health "$_ml_cycle_phase" "$_ml_next_status" "$_ml_fail_total" "$_ml_cycle_err" || true
      sync 2>/dev/null || true
      sleep "$_ml_delay"
      _ml_delay=$((_ml_delay * 2))
      if [ "$_ml_delay" -gt "$_ml_max" ]; then
        _ml_delay="$_ml_max"
      fi
      continue
    fi

    _ml_fail_chroot=0
    _ml_fail_prep=0
    _ml_fail_watchdog=0
    _ml_fail_sshd=0
    _ml_fail_total=0
    _ml_delay="$_ml_base"

    if [ "$_ml_status" != "HEALTHY" ]; then
      boot_log "[BOOT] health ${_ml_status}->HEALTHY phase=stage1_supervise failures=0"
      write_boot_health "stage1_supervise" "HEALTHY" 0 "none" || true
      _ml_status="HEALTHY"
      _ml_last_phase="stage1_supervise"
    fi

    sleep "$_ml_loop_int"
  done
}

if [ "${DECK_BOOT_LIB_ONLY:-0}" != "1" ]; then
  main_loop
fi