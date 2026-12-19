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
LOG_MAX_BYTES="${LOG_MAX_BYTES:-2097152}"
LOG_MAX_BACKUPS="${LOG_MAX_BACKUPS:-3}"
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
  if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
    TRUST_ERR="directory $_dir has unsafe mode $_mode (group/world-writable)"
    return 1
  fi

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
  if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
    TRUST_ERR="script $_script has unsafe mode $_mode (group/world-writable)"
    return 1
  fi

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
    if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
      TRUST_ERR="log $_log has unsafe mode $_mode (group/world-writable)"
      return 1
    fi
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

rotate_log() {
  _log="$1"
  _max_bytes="${2:-$LOG_MAX_BYTES}"
  _max_backups="${3:-$LOG_MAX_BACKUPS}"

  [ -n "$_log" ] || return 0
  [ ! -L "$_log" ] && [ -f "$_log" ] || return 0
  case "$_max_bytes" in
    ''|*[!0-9]*) return 0 ;;
  esac
  [ "$_max_bytes" -gt 0 ] || return 0
  case "$_max_backups" in
    ''|*[!0-9]*) _max_backups=3 ;;
  esac

  _size=$(get_size "$_log") || return 0
  if [ "$_size" -lt "$_max_bytes" ]; then
    return 0
  fi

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

# Copy panic/ramoops artifacts from /sys/fs/pstore into a bounded UTC-timestamped archive.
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

  _ts=$(date -u '+%Y%m%dT%H%M%SZ' 2>/dev/null || echo "00000000T000000Z")
  _copied=0
  for _src in "$PSTORE_DIR"/console-ramoops* "$PSTORE_DIR"/dmesg-ramoops*; do
    if [ -f "$_src" ] && [ ! -L "$_src" ]; then
      _base=$(basename "$_src")
      _dst="$PSTORE_ARCHIVE_DIR/${_ts}_${_base}"
      if [ -e "$_dst" ]; then
        _n=1
        while [ -e "${_dst}.${_n}" ]; do
          _n=$((_n + 1))
        done
        _dst="${_dst}.${_n}"
      fi
      if cp "$_src" "$_dst" 2>/dev/null; then
        chmod 600 "$_dst" 2>/dev/null || true
        _copied=$((_copied + 1))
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
      if [ -f "$_f" ] && [ ! -L "$_f" ]; then
        _count=$((_count + 1))
      fi
    done
    if [ "$_count" -gt "$_max" ]; then
      _excess=$((_count - _max))
      _removed=0
      for _f in "$PSTORE_ARCHIVE_DIR"/*; do
        if [ "$_removed" -ge "$_excess" ]; then
          break
        fi
        if [ -f "$_f" ] && [ ! -L "$_f" ]; then
          rm -f "$_f" 2>/dev/null || true
          _removed=$((_removed + 1))
        fi
      done
    fi
  fi

  if [ "$_copied" -gt 0 ]; then
    boot_log "[BOOT] harvested $_copied pstore file(s) into $PSTORE_ARCHIVE_DIR" "$_expected_uid"
    sync 2>/dev/null || true
  fi
  return 0
}

# Normalize a path by collapsing repeated slashes and stripping trailing slashes
# while preserving exact "/" and rejecting empty paths.
normalize_path() {
  _np_path="${1:-}"
  [ -n "$_np_path" ] || return 1
  while :; do
    case "$_np_path" in
      *//*) _np_path="${_np_path%%//*}/${_np_path#*//}" ;;
      *) break ;;
    esac
  done
  while [ "$_np_path" != "/" ]; do
    case "$_np_path" in
      */) _np_path="${_np_path%/}" ;;
      *) break ;;
    esac
  done
  printf '%s\n' "$_np_path"
}

# Walk each relative directory component under a verified base directory from
# parent to leaf, rejecting symlinks and non-directory files before creating
# missing directories one level at a time with single-level mkdir.
# Returns: 0 on success, 1 on untrusted/invalid path, 2 on mkdir failure.
ensure_safe_mountpoint() {
  _esm_base="${1:-}"
  _esm_rel="${2:-}"
  TRUST_ERR=""
  MOUNT_ERR=""

  _esm_base=$(normalize_path "$_esm_base") || {
    TRUST_ERR="empty mountpoint base directory"
    MOUNT_ERR="$TRUST_ERR"
    return 1
  }

  if [ -L "$_esm_base" ]; then
    TRUST_ERR="mountpoint base $_esm_base is a symlink"
    MOUNT_ERR="$TRUST_ERR"
    return 1
  fi
  if [ ! -d "$_esm_base" ]; then
    TRUST_ERR="mountpoint base $_esm_base is not a directory"
    MOUNT_ERR="$TRUST_ERR"
    return 1
  fi

  if [ -z "$_esm_rel" ]; then
    TRUST_ERR="empty relative mountpoint under $_esm_base"
    MOUNT_ERR="$TRUST_ERR"
    return 1
  fi

  while :; do
    case "$_esm_rel" in
      /*) _esm_rel="${_esm_rel#/}" ;;
      *) break ;;
    esac
  done
  if [ -z "$_esm_rel" ]; then
    TRUST_ERR="empty relative mountpoint under $_esm_base"
    MOUNT_ERR="$TRUST_ERR"
    return 1
  fi
  _esm_rel=$(normalize_path "$_esm_rel") || {
    TRUST_ERR="invalid relative mountpoint under $_esm_base"
    MOUNT_ERR="$TRUST_ERR"
    return 1
  }

  _esm_cur="$_esm_base"
  _esm_rem="$_esm_rel"
  while [ -n "$_esm_rem" ]; do
    case "$_esm_rem" in
      */*)
        _esm_part="${_esm_rem%%/*}"
        _esm_rem="${_esm_rem#*/}"
        ;;
      *)
        _esm_part="$_esm_rem"
        _esm_rem=""
        ;;
    esac

    if [ -z "$_esm_part" ] || [ "$_esm_part" = "." ] || [ "$_esm_part" = ".." ]; then
      TRUST_ERR="invalid mountpoint component '$_esm_part' under $_esm_base"
      MOUNT_ERR="$TRUST_ERR"
      return 1
    fi

    if [ "$_esm_cur" = "/" ]; then
      _esm_cur="/$_esm_part"
    else
      _esm_cur="$_esm_cur/$_esm_part"
    fi

    if [ -L "$_esm_cur" ]; then
      TRUST_ERR="mountpoint path $_esm_cur is a symlink"
      MOUNT_ERR="$TRUST_ERR"
      return 1
    fi

    if [ -e "$_esm_cur" ]; then
      if [ ! -d "$_esm_cur" ]; then
        TRUST_ERR="mountpoint path $_esm_cur is not a directory"
        MOUNT_ERR="$TRUST_ERR"
        return 1
      fi
    else
      _esm_mkdir_err=$(mkdir "$_esm_cur" 2>&1)
      _esm_mkdir_rc=$?
      if [ "$_esm_mkdir_rc" -ne 0 ]; then
        _esm_mkdir_err=$(printf '%s' "$_esm_mkdir_err" | tr '\r\n' '  ')
        MOUNT_ERR="failed to create $_esm_cur (rc=$_esm_mkdir_rc: ${_esm_mkdir_err:-no stderr})"
        return 2
      fi
      if [ -L "$_esm_cur" ] || [ ! -d "$_esm_cur" ]; then
        TRUST_ERR="mountpoint path $_esm_cur is not a real directory after creation"
        MOUNT_ERR="$TRUST_ERR"
        return 1
      fi
    fi
  done

  return 0
}

# Exact field-2 match against /proc/mounts (or configurable test path).
is_mounted() {
  _im_target="${1:-}"
  _im_mounts="${2:-${PROC_MOUNTS:-/proc/mounts}}"
  _im_target=$(normalize_path "$_im_target") || return 1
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
  _prep_ch=$(normalize_path "${CH:-}") || {
    TRUST_ERR="empty directory path"
    return 1
  }
  CH="$_prep_ch"
  verify_trusted_dir "$CH" 0 || return 1

  _prep_base="$CH"
  if [ "$_prep_base" = "/" ]; then
    _prep_base=""
  fi

  # 1. /proc (required)
  if ! is_mounted "$_prep_base/proc"; then
    if ! ensure_safe_mountpoint "$CH" "proc"; then
      boot_log "[BOOT] ERROR required mount prep failed: $MOUNT_ERR"
      return 1
    fi
    mount_with_retry "$_prep_base/proc" required -t proc proc "$_prep_base/proc" || return 1
  fi

  # 2. /dev bind mount (required)
  if ! is_mounted "$_prep_base/dev"; then
    if ! ensure_safe_mountpoint "$CH" "dev"; then
      boot_log "[BOOT] ERROR required mount prep failed: $MOUNT_ERR"
      return 1
    fi
    mount_with_retry "$_prep_base/dev" required -o bind /dev "$_prep_base/dev" || return 1
  fi

  # 3. /dev/pts (required; create mount point ONLY after /dev bind mount succeeds)
  if ! is_mounted "$_prep_base/dev/pts"; then
    if ! ensure_safe_mountpoint "$CH" "dev/pts"; then
      boot_log "[BOOT] ERROR required mount prep failed: $MOUNT_ERR"
      return 1
    fi
    mount_with_retry "$_prep_base/dev/pts" required -t devpts devpts "$_prep_base/dev/pts" || return 1
  fi

  # 4. Android Wi-Fi control sockets bind mount (optional)
  if ! is_mounted "$_prep_base/data/misc/wifi/sockets"; then
    if ! ensure_safe_mountpoint "$CH" "data/misc/wifi/sockets"; then
      boot_log "[BOOT] WARN optional mount degraded: $MOUNT_ERR"
    else
      mount_with_retry "$_prep_base/data/misc/wifi/sockets" optional -o bind /data/vendor/wifi/wpa/sockets "$_prep_base/data/misc/wifi/sockets" || true
    fi
  fi

  # 5. /system bind (optional; rf_collector dumpsys fallback needs it)
  if ! is_mounted "$_prep_base/system"; then
    if ! ensure_safe_mountpoint "$CH" "system"; then
      boot_log "[BOOT] WARN optional mount degraded: $MOUNT_ERR"
    else
      mount_with_retry "$_prep_base/system" optional -o bind /system "$_prep_base/system" || true
    fi
  fi

  # 6. /apex runtime bind (optional; /system/bin/linker64 resolves via /apex)
  if ! is_mounted "$_prep_base/apex/com.android.runtime"; then
    if ! ensure_safe_mountpoint "$CH" "apex/com.android.runtime"; then
      boot_log "[BOOT] WARN optional mount degraded: $MOUNT_ERR"
    else
      mount_with_retry "$_prep_base/apex/com.android.runtime" optional -o bind /apex/com.android.runtime "$_prep_base/apex/com.android.runtime" || true
    fi
  fi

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