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
OPT_MOUNT_MAX_ATTEMPTS="${OPT_MOUNT_MAX_ATTEMPTS:-1}"
OPT_MOUNT_COOLDOWN="${OPT_MOUNT_COOLDOWN:-300}"
OPT_MOUNT_SYSTEM_SRC="${OPT_MOUNT_SYSTEM_SRC:-/system}"
OPT_MOUNT_APEX_RUNTIME_SRC="${OPT_MOUNT_APEX_RUNTIME_SRC:-/apex/com.android.runtime}"
WIFISCAN_PKG="${WIFISCAN_PKG:-com.local.wifiscan}"
WIFISCAN_APP_DIR="${WIFISCAN_APP_DIR:-/data/data/com.local.wifiscan}"
WIFISCAN_SRC="${WIFISCAN_SRC:-}"
ANDROID_PACKAGES_LIST="${ANDROID_PACKAGES_LIST:-/data/system/packages.list}"
OPT_MOUNT_COOLDOWN_KEYS=""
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

# Validate that no path component (from base_dir if provided, or from /) is a symlink
# or traversal component (. / ..). Fails closed and populates TRUST_ERR on refusal.
verify_no_symlink_components() {
  _vnsc_path="${1:-}"
  _vnsc_base="${2:-}"
  TRUST_ERR=""

  if [ -z "$_vnsc_path" ]; then
    TRUST_ERR="empty path"
    return 1
  fi

  case "$_vnsc_path" in
    /*) ;;
    *)
      TRUST_ERR="path $_vnsc_path is not absolute"
      return 1
      ;;
  esac

  while [ "$_vnsc_path" != "/" ]; do
    case "$_vnsc_path" in
      */) _vnsc_path="${_vnsc_path%/}" ;;
      *) break ;;
    esac
  done

  if [ -n "$_vnsc_base" ]; then
    while [ "$_vnsc_base" != "/" ]; do
      case "$_vnsc_base" in
        */) _vnsc_base="${_vnsc_base%/}" ;;
        *) break ;;
      esac
    done
    if [ -L "$_vnsc_base" ]; then
      TRUST_ERR="path component $_vnsc_base is a symlink"
      return 1
    fi
    if [ "$_vnsc_base" != "/" ]; then
      if [ "$_vnsc_path" = "$_vnsc_base" ]; then
        return 0
      fi
      case "$_vnsc_path" in
        "$_vnsc_base"/*)
          _vnsc_cur="$_vnsc_base"
          _vnsc_rem="${_vnsc_path#"$_vnsc_base/"}"
          ;;
        *)
          TRUST_ERR="path $_vnsc_path escapes base $_vnsc_base"
          return 1
          ;;
      esac
    else
      _vnsc_cur=""
      _vnsc_rem="${_vnsc_path#/}"
    fi
  else
    _vnsc_cur=""
    _vnsc_rem="${_vnsc_path#/}"
  fi

  while [ -n "$_vnsc_rem" ]; do
    case "$_vnsc_rem" in
      */*)
        _vnsc_part="${_vnsc_rem%%/*}"
        _vnsc_rem="${_vnsc_rem#*/}"
        ;;
      *)
        _vnsc_part="$_vnsc_rem"
        _vnsc_rem=""
        ;;
    esac
    [ -n "$_vnsc_part" ] || continue
    if [ "$_vnsc_part" = "." ] || [ "$_vnsc_part" = ".." ]; then
      TRUST_ERR="path $_vnsc_path contains traversal component $_vnsc_part"
      return 1
    fi
    _vnsc_cur="${_vnsc_cur}/${_vnsc_part}"
    if [ -L "$_vnsc_cur" ]; then
      TRUST_ERR="path component $_vnsc_cur is a symlink"
      return 1
    fi
  done

  return 0
}

opt_mount_now() {
  if [ -n "${OPT_MOUNT_NOW_OVERRIDE:-}" ]; then
    printf '%s\n' "$OPT_MOUNT_NOW_OVERRIDE"
    return 0
  fi
  date +%s 2>/dev/null || printf '0\n'
}

_opt_mount_key() {
  printf '%s' "${1:-}" | sed 's/[^A-Za-z0-9]/_/g'
}

opt_mount_in_cooldown() {
  _omc_target="${1:-}"
  _omc_cd="${OPT_MOUNT_COOLDOWN:-300}"
  case "$_omc_cd" in
    ''|*[!0-9]*) _omc_cd=300 ;;
  esac
  if [ "$_omc_cd" -le 0 ] || [ -z "$_omc_target" ]; then
    return 1
  fi
  _omc_key=$(_opt_mount_key "$_omc_target")
  eval "_omc_last=\${_OPT_MOUNT_COOLDOWN_${_omc_key}:-0}"
  case "$_omc_last" in
    ''|*[!0-9]*|0) return 1 ;;
  esac
  _omc_now=$(opt_mount_now)
  case "$_omc_now" in
    ''|*[!0-9]*) return 1 ;;
  esac
  if [ "$_omc_now" -ge "$_omc_last" ] && [ $((_omc_now - _omc_last)) -lt "$_omc_cd" ]; then
    return 0
  fi
  return 1
}

opt_mount_mark_cooldown() {
  _omm_target="${1:-}"
  [ -n "$_omm_target" ] || return 0
  _omm_key=$(_opt_mount_key "$_omm_target")
  _omm_now=$(opt_mount_now)
  case "$_omm_now" in
    ''|*[!0-9]*) _omm_now=0 ;;
  esac
  eval "_OPT_MOUNT_COOLDOWN_${_omm_key}=\$_omm_now"
  case " ${OPT_MOUNT_COOLDOWN_KEYS:-} " in
    *" $_omm_key "*) ;;
    *) OPT_MOUNT_COOLDOWN_KEYS="${OPT_MOUNT_COOLDOWN_KEYS:+$OPT_MOUNT_COOLDOWN_KEYS }$_omm_key" ;;
  esac
}

opt_mount_clear_cooldown() {
  _omr_target="${1:-}"
  [ -n "$_omr_target" ] || return 0
  _omr_key=$(_opt_mount_key "$_omr_target")
  eval "_OPT_MOUNT_COOLDOWN_${_omr_key}=0"
}

reset_optional_mount_cooldowns() {
  for _omx_key in ${OPT_MOUNT_COOLDOWN_KEYS:-}; do
    eval "_OPT_MOUNT_COOLDOWN_${_omx_key}=0"
  done
  OPT_MOUNT_COOLDOWN_KEYS=""
}

# Resolve Android package UID dynamically via existing app dir (get_uid) or
# /data/system/packages.list. Rejects symlinks and non-positive UIDs.
# Usage: resolve_pkg_uid <package_name> [app_dir] [packages_list]
resolve_pkg_uid() {
  _rpu_pkg="${1:-}"
  _rpu_app_dir="${2:-}"
  _rpu_pkg_list="${3:-${ANDROID_PACKAGES_LIST:-/data/system/packages.list}}"

  [ -n "$_rpu_pkg" ] || return 1

  if [ -n "$_rpu_app_dir" ] && [ -d "$_rpu_app_dir" ] && [ ! -L "$_rpu_app_dir" ]; then
    if verify_no_symlink_components "$_rpu_app_dir"; then
      _rpu_uid=$(get_uid "$_rpu_app_dir" 2>/dev/null) || _rpu_uid=""
      case "$_rpu_uid" in
        ''|*[!0-9]*) ;;
        *)
          if [ "$_rpu_uid" -gt 0 ]; then
            printf '%s\n' "$_rpu_uid"
            return 0
          fi
          ;;
      esac
    fi
  fi

  if [ -n "$_rpu_pkg_list" ] && [ ! -L "$_rpu_pkg_list" ] && [ -f "$_rpu_pkg_list" ] && [ -r "$_rpu_pkg_list" ]; then
    _rpu_name=""
    _rpu_uid=""
    while IFS=' 	' read -r _rpu_name _rpu_uid _rpu_rest || [ -n "${_rpu_name:-}" ]; do
      if [ "${_rpu_name:-}" = "$_rpu_pkg" ]; then
        case "${_rpu_uid:-}" in
          ''|*[!0-9]*) ;;
          *)
            if [ "$_rpu_uid" -gt 0 ]; then
              printf '%s\n' "$_rpu_uid"
              return 0
            fi
            ;;
        esac
      fi
      _rpu_name=""
      _rpu_uid=""
    done < "$_rpu_pkg_list"
  fi

  return 1
}

# Shared optional bind mount helper:
# 1. Skips immediately if already mounted.
# 2. Respects per-target cooldown after a missing/refused/failed attempt.
# 3. Verifies host source is a real non-symlink directory (with no symlink parents).
# 4. Verifies every path component of target under $CH is non-symlink.
# 5. Logs mkdir stderr instead of silencing it.
# 6. Calls mount_with_retry with bounded OPT_MOUNT_MAX_ATTEMPTS.
# Usage: optional_bind_mount <host_source> <chroot_target> [label]
optional_bind_mount() {
  _obm_src="${1:-}"
  _obm_dst="${2:-}"
  _obm_label="${3:-$_obm_dst}"

  if [ -z "$_obm_src" ] || [ -z "$_obm_dst" ]; then
    return 1
  fi

  if is_mounted "$_obm_dst"; then
    opt_mount_clear_cooldown "$_obm_dst"
    return 0
  fi

  if opt_mount_in_cooldown "$_obm_dst"; then
    return 1
  fi

  if ! verify_no_symlink_components "$_obm_src"; then
    boot_log "[BOOT] WARN optional mount refused ($_obm_label): source $_obm_src untrusted ($TRUST_ERR)"
    opt_mount_mark_cooldown "$_obm_dst"
    return 1
  fi

  if [ -L "$_obm_src" ] || [ ! -d "$_obm_src" ]; then
    boot_log "[BOOT] WARN optional mount skipped ($_obm_label): source $_obm_src missing or not a directory"
    opt_mount_mark_cooldown "$_obm_dst"
    return 1
  fi

  if ! verify_no_symlink_components "$_obm_dst" "$CH"; then
    boot_log "[BOOT] WARN optional mount refused ($_obm_label): target $_obm_dst untrusted ($TRUST_ERR)"
    opt_mount_mark_cooldown "$_obm_dst"
    return 1
  fi

  if [ ! -d "$_obm_dst" ]; then
    _obm_mkdir_err=$(mkdir -p "$_obm_dst" 2>&1)
    _obm_mkdir_rc=$?
    if [ "$_obm_mkdir_rc" -ne 0 ]; then
      _obm_mkdir_err=$(printf '%s' "$_obm_mkdir_err" | tr '\r\n' '  ')
      boot_log "[BOOT] WARN optional mount degraded ($_obm_label): failed to create $_obm_dst (rc=$_obm_mkdir_rc: ${_obm_mkdir_err:-no stderr})"
      opt_mount_mark_cooldown "$_obm_dst"
      return 1
    fi
  fi

  if [ -L "$_obm_dst" ]; then
    boot_log "[BOOT] WARN optional mount refused ($_obm_label): target $_obm_dst is a symlink"
    opt_mount_mark_cooldown "$_obm_dst"
    return 1
  fi

  _obm_max="${OPT_MOUNT_MAX_ATTEMPTS:-1}"
  case "$_obm_max" in
    ''|*[!0-9]*|0) _obm_max=1 ;;
  esac

  _obm_saved_max="${MOUNT_MAX_ATTEMPTS:-4}"
  MOUNT_MAX_ATTEMPTS="$_obm_max"
  mount_with_retry "$_obm_dst" optional -o bind "$_obm_src" "$_obm_dst"
  _obm_rc=$?
  MOUNT_MAX_ATTEMPTS="$_obm_saved_max"

  if [ "$_obm_rc" -eq 0 ]; then
    opt_mount_clear_cooldown "$_obm_dst"
    return 0
  fi

  opt_mount_mark_cooldown "$_obm_dst"
  return 1
}

# Prepare the com.local.wifiscan files directory safely before optional bind mounting.
# Refuses mkdir, chown, and chmod if any source/target path component is a symlink
# or if the package UID cannot be dynamically resolved.
# Usage: prepare_wifiscan_mount <pkg> <app_dir> <src_dir> <dst_dir>
prepare_wifiscan_mount() {
  _pwm_pkg="${1:-com.local.wifiscan}"
  _pwm_app_dir="${2:-}"
  _pwm_src="${3:-}"
  _pwm_dst="${4:-}"

  if [ -z "$_pwm_src" ] || [ -z "$_pwm_dst" ]; then
    return 1
  fi

  if is_mounted "$_pwm_dst"; then
    opt_mount_clear_cooldown "$_pwm_dst"
    return 0
  fi

  if opt_mount_in_cooldown "$_pwm_dst"; then
    return 1
  fi

  if ! verify_no_symlink_components "$_pwm_dst" "$CH"; then
    boot_log "[BOOT] WARN optional mount refused (wifiscan): target $_pwm_dst untrusted ($TRUST_ERR)"
    opt_mount_mark_cooldown "$_pwm_dst"
    return 1
  fi

  if [ -n "$_pwm_app_dir" ] && ! verify_no_symlink_components "$_pwm_app_dir"; then
    boot_log "[BOOT] WARN optional mount refused (wifiscan): app dir $_pwm_app_dir untrusted ($TRUST_ERR)"
    opt_mount_mark_cooldown "$_pwm_dst"
    return 1
  fi

  if ! verify_no_symlink_components "$_pwm_src"; then
    boot_log "[BOOT] WARN optional mount refused (wifiscan): source $_pwm_src untrusted ($TRUST_ERR)"
    opt_mount_mark_cooldown "$_pwm_dst"
    return 1
  fi

  _pwm_uid=$(resolve_pkg_uid "$_pwm_pkg" "$_pwm_app_dir" "${ANDROID_PACKAGES_LIST:-/data/system/packages.list}") || _pwm_uid=""
  if [ -z "$_pwm_uid" ]; then
    boot_log "[BOOT] WARN optional mount skipped (wifiscan): unable to resolve uid for $_pwm_pkg"
    opt_mount_mark_cooldown "$_pwm_dst"
    return 1
  fi

  if [ ! -d "$_pwm_src" ]; then
    if [ -n "$_pwm_app_dir" ] && [ ! -d "$_pwm_app_dir" ]; then
      boot_log "[BOOT] WARN optional mount skipped (wifiscan): app dir $_pwm_app_dir missing"
      opt_mount_mark_cooldown "$_pwm_dst"
      return 1
    fi
    _pwm_mkdir_err=$(mkdir -p "$_pwm_src" 2>&1)
    _pwm_mkdir_rc=$?
    if [ "$_pwm_mkdir_rc" -ne 0 ]; then
      _pwm_mkdir_err=$(printf '%s' "$_pwm_mkdir_err" | tr '\r\n' '  ')
      boot_log "[BOOT] WARN optional mount degraded (wifiscan): failed to create $_pwm_src (rc=$_pwm_mkdir_rc: ${_pwm_mkdir_err:-no stderr})"
      opt_mount_mark_cooldown "$_pwm_dst"
      return 1
    fi
  fi

  if [ -L "$_pwm_src" ] || [ ! -d "$_pwm_src" ]; then
    boot_log "[BOOT] WARN optional mount refused (wifiscan): source $_pwm_src is not a real directory"
    opt_mount_mark_cooldown "$_pwm_dst"
    return 1
  fi

  _pwm_chown_err=$(chown "${_pwm_uid}:${_pwm_uid}" "$_pwm_src" 2>&1)
  _pwm_chown_rc=$?
  if [ "$_pwm_chown_rc" -ne 0 ]; then
    _pwm_chown_err=$(printf '%s' "$_pwm_chown_err" | tr '\r\n' '  ')
    boot_log "[BOOT] WARN optional mount degraded (wifiscan): chown ${_pwm_uid}:${_pwm_uid} $_pwm_src failed (rc=$_pwm_chown_rc: ${_pwm_chown_err:-no stderr})"
    opt_mount_mark_cooldown "$_pwm_dst"
    return 1
  fi

  _pwm_chmod_err=$(chmod 755 "$_pwm_src" 2>&1)
  _pwm_chmod_rc=$?
  if [ "$_pwm_chmod_rc" -ne 0 ]; then
    _pwm_chmod_err=$(printf '%s' "$_pwm_chmod_err" | tr '\r\n' '  ')
    boot_log "[BOOT] WARN optional mount degraded (wifiscan): chmod 755 $_pwm_src failed (rc=$_pwm_chmod_rc: ${_pwm_chmod_err:-no stderr})"
    opt_mount_mark_cooldown "$_pwm_dst"
    return 1
  fi

  return 0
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
  if ! is_mounted "$CH/data/misc/wifi/sockets"; then
    _prep_mkdir_err=$(mkdir -p "$CH/data/misc/wifi/sockets" 2>&1)
    _prep_mkdir_rc=$?
    if [ "$_prep_mkdir_rc" -ne 0 ]; then
      _prep_mkdir_err=$(printf '%s' "$_prep_mkdir_err" | tr '\r\n' '  ')
      boot_log "[BOOT] WARN optional mount degraded: failed to create $CH/data/misc/wifi/sockets (rc=$_prep_mkdir_rc: ${_prep_mkdir_err:-no stderr})"
    else
      mount_with_retry "$CH/data/misc/wifi/sockets" optional -o bind /data/vendor/wifi/wpa/sockets "$CH/data/misc/wifi/sockets" || true
    fi
  fi

  # 5. /system bind (optional; rf_collector dumpsys fallback needs it)
  optional_bind_mount "${OPT_MOUNT_SYSTEM_SRC:-/system}" "$CH/system" "system" || true

  # 6. /apex runtime bind (optional; /system/bin/linker64 resolves via /apex)
  optional_bind_mount "${OPT_MOUNT_APEX_RUNTIME_SRC:-/apex/com.android.runtime}" "$CH/apex/com.android.runtime" "apex_runtime" || true

  # 7. Wi-Fi scan helper output (optional; app writes its private dir, chroot reads via bind)
  _ws_pkg="${WIFISCAN_PKG:-com.local.wifiscan}"
  _ws_app_dir="${WIFISCAN_APP_DIR:-/data/data/$_ws_pkg}"
  _ws_src="${WIFISCAN_SRC:-$_ws_app_dir/files}"
  _ws_dst="$CH/data/adb/edge-core/wifiscan"
  if prepare_wifiscan_mount "$_ws_pkg" "$_ws_app_dir" "$_ws_src" "$_ws_dst"; then
    optional_bind_mount "$_ws_src" "$_ws_dst" "wifiscan" || true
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