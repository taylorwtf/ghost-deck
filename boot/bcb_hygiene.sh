#!/system/bin/sh
# bcb_hygiene.sh - Gated, fail-closed Bootloader Control Block (BCB) inspection
# and surgical clearing helper for Lenovo Tab 4 10 Plus (TB-X704V).
#
# Runs once per boot after sys.boot_completed=1. Reads the first 2048 bytes of
# the verified canonical `misc` block device, backs up the header into a
# root-owned directory, and zeros ONLY those 2048 bytes when the 32-byte
# `command` field is a stale `boot-recovery` or `bootonce-bootloader`.

BCB_HEADER_BYTES=2048
BCB_EMPTY_SHA256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
BCB_ZERO2048_SHA256="e5a00aa9991ac8a5ee3109844d84a55583bd20572ad3ffcd42792f3c36b183ad"

# Exact hex encodings for allowed stale BCB command strings (without trailing NUL).
BCB_HEX_BOOT_RECOVERY="62 6f 6f 74 2d 72 65 63 6f 76 65 72 79"
BCB_HEX_BOOTONCE_BOOTLOADER="62 6f 6f 74 6f 6e 63 65 2d 62 6f 6f 74 6c 6f 61 64 65 72"

# Configurable parameters (safe production defaults; overridable for offline tests).
BCB_MISC_LINK="${BCB_MISC_LINK:-/dev/block/bootdevice/by-name/misc}"
BCB_MISC_ALT_LINK="${BCB_MISC_ALT_LINK:-/dev/block/by-name/misc}"
BCB_BACKUP_DIR="${BCB_BACKUP_DIR:-/data/adb/bcb_backup}"
BCB_KMSG_PATH="${BCB_KMSG_PATH:-/dev/kmsg}"
BCB_LOG_FILE="${BCB_LOG_FILE:-}"
BCB_EXPECTED_UID="${BCB_EXPECTED_UID:-0}"
BCB_MIN_PART_BYTES="${BCB_MIN_PART_BYTES:-2048}"
BCB_MAX_PART_BYTES="${BCB_MAX_PART_BYTES:-8388608}"
BCB_BOOT_TIMEOUT_SECS="${BCB_BOOT_TIMEOUT_SECS:-120}"
BCB_BOOT_POLL_SECS="${BCB_BOOT_POLL_SECS:-2}"
BCB_ALLOW_REGULAR_FILE_FOR_TEST="${BCB_ALLOW_REGULAR_FILE_FOR_TEST:-0}"

BCB_ERR=""
BCB_LAST_CMD=""
BCB_LAST_BEFORE_SHA=""
BCB_LAST_AFTER_SHA=""
BCB_LAST_BACKUP_PATH=""
BCB_RESOLVED_DEV=""
BCB_READ_SHA=""
BCB_PARSED_CMD=""

# Track whether the caller already sourced boot/99-deck.sh before defining
# inline fail-closed fallbacks.
_bcb_boot_lib_loaded=0
if command -v verify_trusted_dir >/dev/null 2>&1; then
  _bcb_boot_lib_loaded=1
fi

TRUST_ERR="${TRUST_ERR:-}"

# Minimal fail-closed trust and file helpers (defined before sourcing
# BCB_BOOT_LIB so the library path itself can be verified first).
if ! command -v get_uid >/dev/null 2>&1; then
  get_uid() {
    _path="$1"
    _out=$(stat -c '%u' "$_path" 2>/dev/null) || _out=$(stat -f '%u' "$_path" 2>/dev/null) || return 1
    case "$_out" in
      ''|*[!0-9]*) return 1 ;;
    esac
    printf '%s\n' "$_out"
  }
fi

if ! command -v get_mode >/dev/null 2>&1; then
  get_mode() {
    _path="$1"
    _out=$(stat -c '%a' "$_path" 2>/dev/null) || _out=$(stat -f '%Lp' "$_path" 2>/dev/null) || return 1
    case "$_out" in
      ''|*[!0-7]*) return 1 ;;
    esac
    printf '%s\n' "$_out"
  }
fi

if ! command -v verify_trusted_dir >/dev/null 2>&1; then
  verify_trusted_dir() {
    _dir="$1"
    _expected_uid="${2:-0}"
    TRUST_ERR=""
    if [ -z "$_dir" ]; then TRUST_ERR="empty directory path"; return 1; fi
    if [ -L "$_dir" ]; then TRUST_ERR="directory $_dir is a symlink"; return 1; fi
    if [ ! -d "$_dir" ]; then TRUST_ERR="directory $_dir does not exist"; return 1; fi
    _uid=$(get_uid "$_dir") || { TRUST_ERR="failed to stat uid for directory $_dir"; return 1; }
    if [ "$_uid" != "$_expected_uid" ]; then
      TRUST_ERR="directory $_dir owned by uid $_uid (expected $_expected_uid)"
      return 1
    fi
    _mode=$(get_mode "$_dir") || { TRUST_ERR="failed to stat mode for directory $_dir"; return 1; }
    if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
      TRUST_ERR="directory $_dir has unsafe mode $_mode (group/world-writable)"
      return 1
    fi
    return 0
  }
fi

if ! command -v verify_trusted_log >/dev/null 2>&1; then
  verify_trusted_log() {
    _log="$1"
    _expected_uid="${2:-0}"
    TRUST_ERR=""
    if [ -z "$_log" ]; then TRUST_ERR="empty log path"; return 1; fi
    _parent=$(dirname "$_log")
    if ! verify_trusted_dir "$_parent" "$_expected_uid"; then
      TRUST_ERR="log parent $TRUST_ERR"
      return 1
    fi
    if [ -L "$_log" ]; then TRUST_ERR="log $_log is a symlink"; return 1; fi
    if [ -e "$_log" ]; then
      if [ ! -f "$_log" ]; then TRUST_ERR="log $_log is not a regular file"; return 1; fi
      _uid=$(get_uid "$_log") || { TRUST_ERR="failed to stat uid for log $_log"; return 1; }
      if [ "$_uid" != "$_expected_uid" ]; then
        TRUST_ERR="log $_log owned by uid $_uid (expected $_expected_uid)"
        return 1
      fi
      _mode=$(get_mode "$_log") || { TRUST_ERR="failed to stat mode for log $_log"; return 1; }
      if [ $(( (0$_mode) & 0022 )) -ne 0 ]; then
        TRUST_ERR="log $_log has unsafe mode $_mode (group/world-writable)"
        return 1
      fi
    fi
    return 0
  }
fi

# Verify a regular file (and its parent directory) is non-symlink, owned by
# expected_uid, has no group/world write bits (0022), and is readable.
_bcb_verify_trusted_file() {
  _vtf_file="$1"
  _vtf_expected_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_vtf_file" ]; then
    TRUST_ERR="empty file path"
    return 1
  fi

  _vtf_parent=$(dirname "$_vtf_file")
  if ! verify_trusted_dir "$_vtf_parent" "$_vtf_expected_uid"; then
    TRUST_ERR="parent $TRUST_ERR"
    return 1
  fi

  if [ -L "$_vtf_file" ]; then
    TRUST_ERR="file $_vtf_file is a symlink"
    return 1
  fi
  if [ ! -f "$_vtf_file" ]; then
    TRUST_ERR="file $_vtf_file is not a regular file"
    return 1
  fi

  _vtf_uid=$(get_uid "$_vtf_file") || {
    TRUST_ERR="failed to stat uid for file $_vtf_file"
    return 1
  }
  if [ "$_vtf_uid" != "$_vtf_expected_uid" ]; then
    TRUST_ERR="file $_vtf_file owned by uid $_vtf_uid (expected $_vtf_expected_uid)"
    return 1
  fi

  _vtf_mode=$(get_mode "$_vtf_file") || {
    TRUST_ERR="failed to stat mode for file $_vtf_file"
    return 1
  }
  if [ $(( (0$_vtf_mode) & 0022 )) -ne 0 ]; then
    TRUST_ERR="file $_vtf_file has unsafe mode $_vtf_mode (group/world-writable)"
    return 1
  fi

  if [ ! -r "$_vtf_file" ]; then
    TRUST_ERR="file $_vtf_file is not readable"
    return 1
  fi

  return 0
}

# Portable regular-file size in bytes.
get_file_size() {
  _path="$1"
  if [ ! -f "$_path" ] || [ -L "$_path" ]; then
    return 1
  fi
  _out=$(stat -c '%s' "$_path" 2>/dev/null) || _out=$(stat -f '%z' "$_path" 2>/dev/null) || _out=$(wc -c < "$_path" 2>/dev/null | tr -d ' \t\n') || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

if ! command -v rotate_log >/dev/null 2>&1; then
  rotate_log() {
    _rl_log="$1"
    _rl_max_bytes="${2:-${LOG_MAX_BYTES:-2097152}}"
    _rl_max_backups="${3:-${LOG_MAX_BACKUPS:-3}}"

    [ -n "$_rl_log" ] || return 0
    [ ! -L "$_rl_log" ] && [ -f "$_rl_log" ] || return 0
    case "$_rl_max_bytes" in
      ''|*[!0-9]*) return 0 ;;
    esac
    [ "$_rl_max_bytes" -gt 0 ] || return 0
    case "$_rl_max_backups" in
      ''|*[!0-9]*) _rl_max_backups=3 ;;
    esac

    _rl_size=$(get_file_size "$_rl_log") || return 0
    if [ "$_rl_size" -lt "$_rl_max_bytes" ]; then
      return 0
    fi

    if [ "$_rl_max_backups" -gt 0 ]; then
      rm -f "${_rl_log}.${_rl_max_backups}" 2>/dev/null
      _rl_i=$((_rl_max_backups - 1))
      while [ "$_rl_i" -ge 1 ]; do
        _rl_next=$((_rl_i + 1))
        if [ -f "${_rl_log}.${_rl_i}" ] && [ ! -L "${_rl_log}.${_rl_i}" ]; then
          mv -f "${_rl_log}.${_rl_i}" "${_rl_log}.${_rl_next}" 2>/dev/null || true
        fi
        _rl_i=$((_rl_i - 1))
      done
      rm -f "${_rl_log}.1" 2>/dev/null
      cp "${_rl_log}" "${_rl_log}.1" 2>/dev/null && chmod 600 "${_rl_log}.1" 2>/dev/null || true
    fi
    : > "${_rl_log}" 2>/dev/null || true
    return 0
  }
fi

# Log to the boot log and /dev/kmsg (when writable and safe).
bcb_log() {
  _bcb_log_msg="[BCB] $1"
  _bcb_kmsg_written=0
  if [ -n "${BCB_LOG_FILE:-}" ]; then
    if verify_trusted_log "$BCB_LOG_FILE" "$BCB_EXPECTED_UID"; then
      rotate_log "$BCB_LOG_FILE" "${LOG_MAX_BYTES:-2097152}" "${LOG_MAX_BACKUPS:-3}"
      printf '%s\n' "$_bcb_log_msg" >> "$BCB_LOG_FILE" 2>/dev/null
    else
      printf '%s\n' "$_bcb_log_msg" >&2
    fi
  elif command -v boot_log >/dev/null 2>&1; then
    boot_log "$_bcb_log_msg"
    if [ -z "${BCB_KMSG_PATH:-}" ] || [ "${KMSG:-}" = "$BCB_KMSG_PATH" ]; then
      _bcb_kmsg_written=1
    elif [ -n "${KMSG:-}" ] && [ ! -L "$KMSG" ] && [ -w "$KMSG" ] && { [ -c "$KMSG" ] || [ -f "$KMSG" ]; }; then
      _bcb_kmsg_written=1
    fi
  else
    printf '%s\n' "$_bcb_log_msg" >&2
  fi

  if [ "$_bcb_kmsg_written" -eq 0 ] && [ -n "${BCB_KMSG_PATH:-}" ] && [ ! -L "$BCB_KMSG_PATH" ]; then
    if [ -c "$BCB_KMSG_PATH" ] && [ -w "$BCB_KMSG_PATH" ]; then
      printf '<6>%s\n' "$_bcb_log_msg" >> "$BCB_KMSG_PATH" 2>/dev/null || true
    elif [ "${BCB_ALLOW_REGULAR_FILE_FOR_TEST:-0}" = "1" ] && [ -f "$BCB_KMSG_PATH" ] && [ -w "$BCB_KMSG_PATH" ]; then
      printf '<6>%s\n' "$_bcb_log_msg" >> "$BCB_KMSG_PATH" 2>/dev/null || true
    fi
  fi
}

# Reuse verify_trusted_dir / verify_trusted_log / get_uid / rotate_log / boot_log
# from boot/99-deck.sh when not already sourced by the caller, after verifying
# library trust (non-symlink, expected UID, no 0022 write bits, readable file).
if [ "$_bcb_boot_lib_loaded" -eq 0 ]; then
  _bcb_boot_lib="${BCB_BOOT_LIB:-}"
  if [ -z "$_bcb_boot_lib" ]; then
    _bcb_script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd)
    if [ -n "$_bcb_script_dir" ] && { [ -e "$_bcb_script_dir/99-deck.sh" ] || [ -L "$_bcb_script_dir/99-deck.sh" ]; }; then
      _bcb_boot_lib="$_bcb_script_dir/99-deck.sh"
    elif [ -e "/data/adb/service.d/99-deck.sh" ] || [ -L "/data/adb/service.d/99-deck.sh" ]; then
      _bcb_boot_lib="/data/adb/service.d/99-deck.sh"
    fi
  fi
  if [ -n "$_bcb_boot_lib" ] && { [ -e "$_bcb_boot_lib" ] || [ -L "$_bcb_boot_lib" ]; }; then
    if _bcb_verify_trusted_file "$_bcb_boot_lib" "$BCB_EXPECTED_UID" && [ -r "$_bcb_boot_lib" ]; then
      DECK_BOOT_LIB_ONLY=1
      # shellcheck source=./99-deck.sh
      . "$_bcb_boot_lib"
    else
      if [ -z "$TRUST_ERR" ]; then
        TRUST_ERR="file $_bcb_boot_lib is not readable"
      fi
      bcb_log "REFUSED: untrusted BCB_BOOT_LIB ($_bcb_boot_lib): $TRUST_ERR"
    fi
  fi
fi

# Portable SHA-256 of a file; validates 64-char hex output.
sha256_file() {
  _path="$1"
  _raw=""
  if command -v sha256sum >/dev/null 2>&1; then
    _raw=$(sha256sum "$_path" 2>/dev/null) || return 1
  elif command -v shasum >/dev/null 2>&1; then
    _raw=$(shasum -a 256 "$_path" 2>/dev/null) || return 1
  else
    return 1
  fi
  set -- $_raw
  _hex="$1"
  _hex=$(printf '%s' "$_hex" | tr 'A-F' 'a-f')
  case "$_hex" in
    ''|*[!0-9a-f]*) return 1 ;;
  esac
  if [ "${#_hex}" -ne 64 ]; then
    return 1
  fi
  printf '%s\n' "$_hex"
}

# Resolve symlink to canonical target path.
resolve_canonical_path() {
  _p="$1"
  _res=$(readlink -f "$_p" 2>/dev/null) || _res=$(realpath "$_p" 2>/dev/null) || return 1
  if [ -z "$_res" ]; then
    return 1
  fi
  printf '%s\n' "$_res"
}

# Requirement 2: Wait for sys.boot_completed=1 with bounded timeout.
wait_for_boot_completed() {
  _timeout="${1:-$BCB_BOOT_TIMEOUT_SECS}"
  _poll="${2:-$BCB_BOOT_POLL_SECS}"
  BCB_ERR=""

  case "$_timeout" in ''|*[!0-9]*) BCB_ERR="invalid boot timeout $_timeout"; return 1 ;; esac
  case "$_poll" in ''|*[!0-9]*) BCB_ERR="invalid boot poll interval $_poll"; return 1 ;; esac

  _elapsed=0
  while true; do
    _val=$(getprop sys.boot_completed 2>/dev/null | tr -d '\r\n')
    if [ "$_val" = "1" ]; then
      return 0
    fi
    if [ "$_elapsed" -ge "$_timeout" ]; then
      BCB_ERR="sys.boot_completed did not reach 1 within ${_timeout}s (last='${_val}')"
      return 1
    fi
    if [ "$_poll" -gt 0 ]; then
      sleep "$_poll"
      _elapsed=$((_elapsed + _poll))
    else
      _elapsed=$((_elapsed + 1))
    fi
  done
}

# Requirement 3: Resolve /dev/block/bootdevice/by-name/misc and verify root-owned block device.
resolve_and_verify_misc_device() {
  _link="${1:-$BCB_MISC_LINK}"
  _expected_uid="${2:-$BCB_EXPECTED_UID}"
  _alt_link="${3:-$BCB_MISC_ALT_LINK}"
  BCB_ERR=""
  BCB_RESOLVED_DEV=""

  if [ -z "$_link" ]; then
    BCB_ERR="empty misc by-name link path"
    return 1
  fi
  if [ ! -L "$_link" ]; then
    BCB_ERR="misc path $_link is missing or not a symlink"
    return 1
  fi

  _target=$(resolve_canonical_path "$_link") || {
    BCB_ERR="failed to resolve canonical target for $_link"
    return 1
  }
  if [ ! -e "$_target" ] || [ -L "$_target" ]; then
    BCB_ERR="resolved misc target $_target does not exist or is still a symlink"
    return 1
  fi

  # If an alternate by-name link exists, verify it agrees on the canonical target.
  if [ -n "$_alt_link" ] && [ "$_alt_link" != "$_link" ] && { [ -L "$_alt_link" ] || [ -e "$_alt_link" ]; }; then
    _alt_target=$(resolve_canonical_path "$_alt_link") || {
      BCB_ERR="failed to resolve alternate by-name link $_alt_link"
      return 1
    }
    if [ "$_alt_target" != "$_target" ]; then
      BCB_ERR="by-name misc paths disagree: $_link -> $_target vs $_alt_link -> $_alt_target"
      return 1
    fi
  fi

  if [ ! -b "$_target" ]; then
    if [ "${BCB_ALLOW_REGULAR_FILE_FOR_TEST:-0}" = "1" ] && [ -f "$_target" ]; then
      :
    else
      BCB_ERR="resolved misc target $_target is not a block device"
      return 1
    fi
  fi

  _uid=$(get_uid "$_target") || {
    BCB_ERR="failed to stat uid for misc target $_target"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    BCB_ERR="misc target $_target owned by uid $_uid (expected $_expected_uid)"
    return 1
  fi

  BCB_RESOLVED_DEV="$_target"
  return 0
}

# Overflow-safe unsigned decimal integer comparison for 32-bit mksh shells.
# Returns: 0 if a == b, 1 if a < b, 2 if a > b, 3 if either input is invalid.
_bcb_uint_cmp() {
  _uc_a="$1"
  _uc_b="$2"
  case "$_uc_a" in
    ''|*[!0-9]*) return 3 ;;
  esac
  case "$_uc_b" in
    ''|*[!0-9]*) return 3 ;;
  esac
  while [ "${#_uc_a}" -gt 1 ]; do
    case "$_uc_a" in
      0*) _uc_a="${_uc_a#0}" ;;
      *) break ;;
    esac
  done
  while [ "${#_uc_b}" -gt 1 ]; do
    case "$_uc_b" in
      0*) _uc_b="${_uc_b#0}" ;;
      *) break ;;
    esac
  done
  if [ "${#_uc_a}" -lt "${#_uc_b}" ]; then
    return 1
  fi
  if [ "${#_uc_a}" -gt "${#_uc_b}" ]; then
    return 2
  fi
  if [ "$_uc_a" = "$_uc_b" ]; then
    return 0
  fi
  while [ -n "$_uc_a" ]; do
    _uc_da="${_uc_a%"${_uc_a#?}"}"
    _uc_db="${_uc_b%"${_uc_b#?}"}"
    if [ "$_uc_da" -lt "$_uc_db" ]; then
      return 1
    fi
    if [ "$_uc_da" -gt "$_uc_db" ]; then
      return 2
    fi
    _uc_a="${_uc_a#?}"
    _uc_b="${_uc_b#?}"
  done
  return 0
}

# Convert a 512-byte sector count to decimal bytes without 32-bit signed overflow.
_bcb_sectors_to_bytes() {
  _stb_s="$1"
  case "$_stb_s" in
    ''|*[!0-9]*) return 1 ;;
  esac
  while [ "${#_stb_s}" -gt 1 ]; do
    case "$_stb_s" in
      0*) _stb_s="${_stb_s#0}" ;;
      *) break ;;
    esac
  done
  # 4194303 * 512 = 2147483136 <= 2147483647 (INT32_MAX).
  _stb_cmp=0
  _bcb_uint_cmp "$_stb_s" "4194303" || _stb_cmp=$?
  if [ "$_stb_cmp" -eq 3 ]; then
    return 1
  fi
  if [ "$_stb_cmp" -ne 2 ]; then
    printf '%s\n' "$((_stb_s * 512))"
    return 0
  fi
  # Chunked decimal multiplication by 512 (6-digit chunks: max 999999*512+511 < INT32_MAX).
  _stb_carry=0
  _stb_out=""
  while [ -n "$_stb_s" ]; do
    if [ "${#_stb_s}" -gt 6 ]; then
      _stb_prefix="${_stb_s%??????}"
      _stb_chunk="${_stb_s#"$_stb_prefix"}"
      _stb_s="$_stb_prefix"
    else
      _stb_chunk="$_stb_s"
      _stb_s=""
    fi
    while [ "${#_stb_chunk}" -gt 1 ]; do
      case "$_stb_chunk" in
        0*) _stb_chunk="${_stb_chunk#0}" ;;
        *) break ;;
      esac
    done
    _stb_prod=$((_stb_chunk * 512 + _stb_carry))
    if [ -n "$_stb_s" ]; then
      _stb_carry=$((_stb_prod / 1000000))
      _stb_rem=$((_stb_prod % 1000000))
      _stb_out="$(printf '%06d' "$_stb_rem")$_stb_out"
    else
      _stb_out="${_stb_prod}${_stb_out}"
    fi
  done
  printf '%s\n' "$_stb_out"
  return 0
}

# Requirement 4: Query and validate resolved partition size.
get_device_size_bytes() {
  _dev="$1"
  _size=""

  if [ -b "$_dev" ]; then
    if command -v blockdev >/dev/null 2>&1; then
      _size=$(blockdev --getsize64 "$_dev" 2>/dev/null) || _size=""
    fi
    if [ -z "$_size" ]; then
      _base=$(basename "$_dev")
      if [ -r "/sys/class/block/$_base/size" ]; then
        _sectors=$(cat "/sys/class/block/$_base/size" 2>/dev/null | tr -d ' \t\r\n')
        _size=$(_bcb_sectors_to_bytes "$_sectors") || _size=""
      fi
    fi
  elif [ "${BCB_ALLOW_REGULAR_FILE_FOR_TEST:-0}" = "1" ] && [ -f "$_dev" ]; then
    _size=$(get_file_size "$_dev") || _size=""
  fi

  case "$_size" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_size"
}

verify_misc_partition_size() {
  _dev="$1"
  _min="${2:-$BCB_MIN_PART_BYTES}"
  _max="${3:-$BCB_MAX_PART_BYTES}"
  BCB_ERR=""

  _size=$(get_device_size_bytes "$_dev") || {
    BCB_ERR="failed to determine partition size for $_dev"
    return 1
  }
  _min_cmp=0
  _bcb_uint_cmp "$_size" "$_min" || _min_cmp=$?
  if [ "$_min_cmp" -eq 3 ]; then
    BCB_ERR="invalid partition size or min bound (${_size} vs ${_min})"
    return 1
  fi
  if [ "$_min_cmp" -eq 1 ]; then
    BCB_ERR="partition $_dev too small (${_size} bytes < ${_min} bytes)"
    return 1
  fi
  _max_cmp=0
  _bcb_uint_cmp "$_size" "$_max" || _max_cmp=$?
  if [ "$_max_cmp" -eq 3 ]; then
    BCB_ERR="invalid partition size or max bound (${_size} vs ${_max})"
    return 1
  fi
  if [ "$_max_cmp" -eq 2 ]; then
    BCB_ERR="partition $_dev too large (${_size} bytes > ${_max} bytes; refusing non-misc partition)"
    return 1
  fi
  return 0
}

# Ensure backup directory exists (if absent and not symlink) and passes verify_trusted_dir.
ensure_trusted_backup_dir() {
  _dir="${1:-$BCB_BACKUP_DIR}"
  _expected_uid="${2:-$BCB_EXPECTED_UID}"
  BCB_ERR=""

  if [ -z "$_dir" ]; then
    BCB_ERR="empty backup directory path"
    return 1
  fi
  if [ -L "$_dir" ]; then
    BCB_ERR="backup directory $_dir is a symlink"
    return 1
  fi
  if [ ! -e "$_dir" ]; then
    (umask 077 && mkdir -p "$_dir") 2>/dev/null || {
      BCB_ERR="failed to create backup directory $_dir"
      return 1
    }
    chmod 700 "$_dir" 2>/dev/null || {
      BCB_ERR="failed to chmod 700 backup directory $_dir"
      return 1
    }
  fi
  if ! verify_trusted_dir "$_dir" "$_expected_uid"; then
    BCB_ERR="untrusted backup directory: $TRUST_ERR"
    return 1
  fi
  return 0
}

# Requirement 5: Read exactly 2048 bytes and verify length + non-empty SHA-256.
# Sets BCB_READ_SHA on success; sets BCB_ERR on failure.
read_bcb_header() {
  _dev="$1"
  _out_file="$2"
  BCB_ERR=""
  BCB_READ_SHA=""

  if [ -L "$_out_file" ]; then
    BCB_ERR="header temp path $_out_file is a symlink"
    return 1
  fi

  rm -f "$_out_file" 2>/dev/null
  (umask 077 && dd if="$_dev" of="$_out_file" bs="$BCB_HEADER_BYTES" count=1 2>/dev/null) || {
    BCB_ERR="dd failed while reading $BCB_HEADER_BYTES bytes from $_dev"
    return 1
  }

  _len=$(get_file_size "$_out_file") || {
    BCB_ERR="failed to stat header read file $_out_file"
    return 1
  }
  if [ "$_len" -ne "$BCB_HEADER_BYTES" ]; then
    BCB_ERR="short or empty BCB read from $_dev (got ${_len} bytes, expected ${BCB_HEADER_BYTES})"
    return 1
  fi

  _sha=$(sha256_file "$_out_file") || {
    BCB_ERR="failed to compute SHA-256 of BCB header"
    return 1
  }
  if [ "$_sha" = "$BCB_EMPTY_SHA256" ]; then
    BCB_ERR="empty-input SHA-256 detected on BCB read from $_dev"
    return 1
  fi

  BCB_READ_SHA="$_sha"
  return 0
}

# Requirement 6: Parse 32-byte command field at offset 0 using hex dump (NUL-safe).
# Sets BCB_PARSED_CMD to one of: empty, boot-recovery, bootonce-bootloader, unknown:<hex>
parse_bcb_command() {
  _hdr_file="$1"
  BCB_ERR=""
  BCB_PARSED_CMD=""

  _hex_raw=$(od -v -An -tx1 -N 32 "$_hdr_file" 2>/dev/null) || {
    BCB_ERR="failed to inspect 32-byte command field via od"
    return 1
  }

  _all_zero=1
  _prefix=""
  _seen_nul=0
  _count=0

  for _b in $_hex_raw; do
    _b=$(printf '%s' "$_b" | tr 'A-F' 'a-f')
    case "$_b" in
      [0-9a-f][0-9a-f]) ;;
      *)
        BCB_ERR="unexpected byte '$_b' from od"
        return 1
        ;;
    esac
    _count=$((_count + 1))
    if [ "$_b" != "00" ]; then
      _all_zero=0
    fi
    if [ "$_seen_nul" -eq 0 ]; then
      if [ "$_b" = "00" ]; then
        _seen_nul=1
      else
        if [ -z "$_prefix" ]; then
          _prefix="$_b"
        else
          _prefix="$_prefix $_b"
        fi
      fi
    fi
  done

  if [ "$_count" -ne 32 ]; then
    BCB_ERR="incomplete command field read (got ${_count} bytes, expected 32)"
    return 1
  fi

  if [ "$_all_zero" -eq 1 ]; then
    BCB_PARSED_CMD="empty"
    return 0
  fi

  if [ "$_seen_nul" -eq 1 ] && [ "$_prefix" = "$BCB_HEX_BOOT_RECOVERY" ]; then
    BCB_PARSED_CMD="boot-recovery"
    return 0
  fi

  if [ "$_seen_nul" -eq 1 ] && [ "$_prefix" = "$BCB_HEX_BOOTONCE_BOOTLOADER" ]; then
    BCB_PARSED_CMD="bootonce-bootloader"
    return 0
  fi

  if [ -z "$_prefix" ]; then
    BCB_PARSED_CMD="unknown:leading-nul-nonzero"
  else
    BCB_PARSED_CMD="unknown:$_prefix"
  fi
  return 0
}

# Requirement 7: Back up the original 2048-byte header into verified backup dir.
backup_bcb_header() {
  _hdr_file="$1"
  _before_sha="$2"
  _backup_dir="${3:-$BCB_BACKUP_DIR}"
  _expected_uid="${4:-$BCB_EXPECTED_UID}"
  BCB_ERR=""
  BCB_LAST_BACKUP_PATH=""

  ensure_trusted_backup_dir "$_backup_dir" "$_expected_uid" || return 1

  _ts=$(date -u '+%Y%m%dT%H%M%SZ' 2>/dev/null || printf 'unknown')
  _short=$(printf '%s' "$_before_sha" | cut -c1-12)
  _dest="$_backup_dir/bcb-header-${_ts}-${_short}.bin"

  if [ -L "$_dest" ]; then
    BCB_ERR="backup destination $_dest is a symlink"
    return 1
  fi

  (umask 077 && cp "$_hdr_file" "$_dest" 2>/dev/null) || {
    BCB_ERR="failed to write BCB backup to $_dest"
    return 1
  }
  chmod 600 "$_dest" 2>/dev/null || {
    BCB_ERR="failed to chmod 600 BCB backup $_dest"
    return 1
  }
  sync

  if [ -L "$_dest" ] || [ ! -f "$_dest" ]; then
    BCB_ERR="backup file $_dest missing or not a regular file"
    return 1
  fi
  _bak_len=$(get_file_size "$_dest") || {
    BCB_ERR="failed to stat backup file $_dest"
    return 1
  }
  if [ "$_bak_len" -ne "$BCB_HEADER_BYTES" ]; then
    BCB_ERR="backup file $_dest size mismatch (got ${_bak_len}, expected ${BCB_HEADER_BYTES})"
    return 1
  fi
  _bak_sha=$(sha256_file "$_dest") || {
    BCB_ERR="failed to hash backup file $_dest"
    return 1
  }
  if [ "$_bak_sha" != "$_before_sha" ]; then
    BCB_ERR="backup SHA-256 mismatch (got ${_bak_sha}, expected ${_before_sha})"
    return 1
  fi

  BCB_LAST_BACKUP_PATH="$_dest"
  return 0
}

# Requirement 8: Zero ONLY the first 2048 bytes in place, sync, and verify hash.
clear_bcb_header() {
  _dev="$1"
  _verify_tmp="$2"
  BCB_ERR=""
  BCB_LAST_AFTER_SHA=""

  dd if=/dev/zero of="$_dev" bs="$BCB_HEADER_BYTES" count=1 conv=notrunc 2>/dev/null || {
    BCB_ERR="dd failed while zeroing first $BCB_HEADER_BYTES bytes of $_dev"
    return 1
  }
  sync

  if ! read_bcb_header "$_dev" "$_verify_tmp"; then
    BCB_ERR="post-clear re-read failed: $BCB_ERR"
    return 1
  fi
  _after_sha="$BCB_READ_SHA"
  if [ "$_after_sha" != "$BCB_ZERO2048_SHA256" ]; then
    BCB_ERR="post-clear SHA-256 mismatch (got ${_after_sha}, expected ${BCB_ZERO2048_SHA256})"
    return 1
  fi

  BCB_LAST_AFTER_SHA="$_after_sha"
  return 0
}

# Full gated hygiene pass (inspect -> classify -> backup -> surgical clear -> verify).
bcb_hygiene_run() {
  BCB_ERR=""
  BCB_LAST_CMD=""
  BCB_LAST_BEFORE_SHA=""
  BCB_LAST_AFTER_SHA=""
  BCB_LAST_BACKUP_PATH=""
  BCB_RESOLVED_DEV=""

  if ! wait_for_boot_completed "$BCB_BOOT_TIMEOUT_SECS" "$BCB_BOOT_POLL_SECS"; then
    bcb_log "REFUSED: $BCB_ERR"
    return 1
  fi

  if ! resolve_and_verify_misc_device "$BCB_MISC_LINK" "$BCB_EXPECTED_UID" "$BCB_MISC_ALT_LINK"; then
    bcb_log "REFUSED: $BCB_ERR"
    return 1
  fi
  _dev="$BCB_RESOLVED_DEV"

  if ! verify_misc_partition_size "$_dev" "$BCB_MIN_PART_BYTES" "$BCB_MAX_PART_BYTES"; then
    bcb_log "REFUSED: $BCB_ERR"
    return 1
  fi

  if ! ensure_trusted_backup_dir "$BCB_BACKUP_DIR" "$BCB_EXPECTED_UID"; then
    bcb_log "REFUSED: $BCB_ERR"
    return 1
  fi

  _hdr_tmp="$BCB_BACKUP_DIR/.bcb_read.$$.tmp"
  _after_tmp="$BCB_BACKUP_DIR/.bcb_after.$$.tmp"

  if ! read_bcb_header "$_dev" "$_hdr_tmp"; then
    rm -f "$_hdr_tmp" "$_after_tmp" 2>/dev/null
    bcb_log "REFUSED: $BCB_ERR"
    return 1
  fi
  _before_sha="$BCB_READ_SHA"
  BCB_LAST_BEFORE_SHA="$_before_sha"

  if ! parse_bcb_command "$_hdr_tmp"; then
    rm -f "$_hdr_tmp" "$_after_tmp" 2>/dev/null
    bcb_log "REFUSED: $BCB_ERR"
    return 1
  fi
  _cmd="$BCB_PARSED_CMD"
  BCB_LAST_CMD="$_cmd"

  case "$_cmd" in
    empty)
      rm -f "$_hdr_tmp" "$_after_tmp" 2>/dev/null
      bcb_log "CLEAN: dev=$_dev command=<empty> sha256=$_before_sha (no writes)"
      return 0
      ;;
    boot-recovery|bootonce-bootloader)
      if ! backup_bcb_header "$_hdr_tmp" "$_before_sha" "$BCB_BACKUP_DIR" "$BCB_EXPECTED_UID"; then
        rm -f "$_hdr_tmp" "$_after_tmp" 2>/dev/null
        bcb_log "REFUSED: backup failed before clear: $BCB_ERR"
        return 1
      fi
      if ! clear_bcb_header "$_dev" "$_after_tmp"; then
        rm -f "$_hdr_tmp" "$_after_tmp" 2>/dev/null
        bcb_log "ERROR: clear failed after backup=$BCB_LAST_BACKUP_PATH: $BCB_ERR"
        return 1
      fi
      rm -f "$_hdr_tmp" "$_after_tmp" 2>/dev/null
      bcb_log "CLEARED: dev=$_dev command=$_cmd before_sha256=$BCB_LAST_BEFORE_SHA after_sha256=$BCB_LAST_AFTER_SHA backup=$BCB_LAST_BACKUP_PATH"
      return 0
      ;;
    *)
      rm -f "$_hdr_tmp" "$_after_tmp" 2>/dev/null
      BCB_ERR="unrecognized BCB command '$_cmd' on $_dev (sha256=$_before_sha); refusing to write"
      bcb_log "REFUSED: $BCB_ERR"
      return 1
      ;;
  esac
}

if [ "${BCB_HYGIENE_LIB_ONLY:-0}" != "1" ]; then
  bcb_hygiene_run "$@"
fi
