#!/system/bin/sh
# 10-a506-zap-pil.sh - Magisk post-fs-data.d early-boot PIL guard for TB-X704V.
# Verifies Adreno 506 (a506_zap) GPU firmware across PIL search paths before KGSL
# initialization and idempotently restores a verified msm-variant staged copy when
# missing or mismatched (e.g. after a modem partition reflash).

PIL_STAGE_DIR="${PIL_STAGE_DIR:-/data/adb/a506_zap}"
PIL_MANIFEST_FILE="${PIL_MANIFEST_FILE:-$PIL_STAGE_DIR/a506_zap.sha256}"
PIL_FIRMWARE_MOUNT="${PIL_FIRMWARE_MOUNT:-/firmware}"
PIL_FIRMWARE_IMAGE_DIR="${PIL_FIRMWARE_IMAGE_DIR:-/firmware/image}"
PIL_VENDOR_FIRMWARE_DIR="${PIL_VENDOR_FIRMWARE_DIR:-/vendor/firmware}"
PIL_STATUS_FILE="${PIL_STATUS_FILE:-$PIL_STAGE_DIR/pil_status}"
PIL_BOOT_LOG="${PIL_BOOT_LOG:-$PIL_STAGE_DIR/pil_guard.log}"
PIL_BOOT_LOG_MAX_BYTES="${PIL_BOOT_LOG_MAX_BYTES:-524288}"
PIL_BOOT_LOG_MAX_BACKUPS="${PIL_BOOT_LOG_MAX_BACKUPS:-3}"
PIL_BOOT_LOG_ROTATE_LOCK_STALE_SECS="${PIL_BOOT_LOG_ROTATE_LOCK_STALE_SECS:-30}"
PIL_BOOT_LOG_ROTATE_LOCK_WAIT_SECS="${PIL_BOOT_LOG_ROTATE_LOCK_WAIT_SECS:-5}"
PIL_KMSG_PATH="${PIL_KMSG_PATH:-/dev/kmsg}"
PIL_EXPECTED_UID="${PIL_EXPECTED_UID:-0}"
PIL_TARGET_OWNER="${PIL_TARGET_OWNER:-0:0}"
PIL_PROC_MOUNTS="${PIL_PROC_MOUNTS:-/proc/mounts}"
PIL_MOUNT_BIN="${PIL_MOUNT_BIN:-mount}"
PIL_CHMOD_BIN="${PIL_CHMOD_BIN:-chmod}"
PIL_CHOWN_BIN="${PIL_CHOWN_BIN:-chown}"
PIL_MV_BIN="${PIL_MV_BIN:-mv}"
PIL_RESTORECON_BIN="${PIL_RESTORECON_BIN:-restorecon}"
PIL_SYNC_BIN="${PIL_SYNC_BIN:-sync}"

PIL_SEGMENTS="a506_zap.mdt a506_zap.b00 a506_zap.b01 a506_zap.b02"
PIL_ERR=""
PIL_LAST_STATUS=""

# Fail-closed loader for canonical shared POSIX trust library (boot/lib-trust.sh).
_pil_load_trust_lib() {
  _tl_cand=""
  if [ -n "${TRUST_LIB:-}" ]; then
    _tl_cand="$TRUST_LIB"
  else
    _tl_sdir=""
    case "$0" in
      */*) _tl_sdir=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd) ;;
    esac
    _tl_pdir=""
    if [ -z "$_tl_sdir" ] && [ -n "${1:-}" ]; then
      case "$1" in
        /*) _tl_pdir=$(dirname -- "$1") ;;
      esac
    fi
    _tl_lib_pwd=""
    if [ "${PIL_LIB_ONLY:-0}" = "1" ] || [ "${LIB_ONLY:-0}" = "1" ]; then
      _tl_lib_pwd="${PWD:-}"
    fi
    for _tl_try in \
      "${_tl_sdir:+$_tl_sdir/lib-trust.sh}" \
      "/data/adb/lib-trust.sh" \
      "/data/adb/post-fs-data.d/lib-trust.sh" \
      "${REPO_ROOT:+$REPO_ROOT/boot/lib-trust.sh}" \
      "${_tl_sdir:+$(dirname -- "$_tl_sdir")/boot/lib-trust.sh}" \
      "${_tl_pdir:+$_tl_pdir/lib-trust.sh}" \
      "${_tl_lib_pwd:+$_tl_lib_pwd/boot/lib-trust.sh}"
    do
      [ -n "$_tl_try" ] || continue
      if [ -e "$_tl_try" ] || [ -L "$_tl_try" ]; then
        _tl_cand="$_tl_try"
        break
      fi
    done
  fi

  if [ -z "$_tl_cand" ]; then
    PIL_ERR="shared trust library lib-trust.sh not found"
    TRUST_ERR="$PIL_ERR"
    return 1
  fi
  case "$_tl_cand" in
    /*) ;;
    *)
      PIL_ERR="trust library $_tl_cand is not an absolute path"
      TRUST_ERR="$PIL_ERR"
      return 1
      ;;
  esac
  _tl_dir=$(dirname -- "$_tl_cand")
  if [ -L "$_tl_dir" ] || [ ! -d "$_tl_dir" ]; then
    PIL_ERR="trust library parent $_tl_dir is missing or a symlink"
    TRUST_ERR="$PIL_ERR"
    return 1
  fi
  if [ -L "$_tl_cand" ] || [ ! -f "$_tl_cand" ] || [ ! -r "$_tl_cand" ]; then
    PIL_ERR="trust library $_tl_cand is missing, unreadable, or a symlink"
    TRUST_ERR="$PIL_ERR"
    return 1
  fi

  _tl_exp_uids=""
  if [ -n "${TRUST_LIB_EXPECTED_UID:-}" ]; then
    _tl_exp_uids="$TRUST_LIB_EXPECTED_UID"
  else
    _tl_cur_uid=$(id -u 2>/dev/null || printf '0')
    case "$_tl_cur_uid" in
      ''|*[!0-9]*|0) _tl_exp_uids="0" ;;
      *) _tl_exp_uids="0 $_tl_cur_uid" ;;
    esac
  fi

  for _tl_chk in "$_tl_dir" "$_tl_cand"; do
    _tl_u=$(stat -c '%u' "$_tl_chk" 2>/dev/null) || _tl_u=$(stat -f '%u' "$_tl_chk" 2>/dev/null) || {
      PIL_ERR="failed to stat uid for trust library path $_tl_chk"
      TRUST_ERR="$PIL_ERR"
      return 1
    }
    _tl_uid_ok=0
    for _tl_au in $_tl_exp_uids; do
      if [ "$_tl_u" = "$_tl_au" ]; then
        _tl_uid_ok=1
        break
      fi
    done
    if [ "$_tl_uid_ok" -ne 1 ]; then
      PIL_ERR="trust library path $_tl_chk owned by uid $_tl_u (expected $_tl_exp_uids)"
      TRUST_ERR="$PIL_ERR"
      return 1
    fi
    _tl_m=$(stat -c '%a' "$_tl_chk" 2>/dev/null) || _tl_m=$(stat -f '%Lp' "$_tl_chk" 2>/dev/null) || {
      PIL_ERR="failed to stat mode for trust library path $_tl_chk"
      TRUST_ERR="$PIL_ERR"
      return 1
    }
    case "$_tl_m" in
      ''|*[!0-7]*)
        PIL_ERR="trust library path $_tl_chk has invalid mode $_tl_m"
        TRUST_ERR="$PIL_ERR"
        return 1
        ;;
    esac
    case "00$_tl_m" in
      *[2367]?|*[2367])
        PIL_ERR="trust library path $_tl_chk has unsafe mode $_tl_m (group/world-writable)"
        TRUST_ERR="$PIL_ERR"
        return 1
        ;;
    esac
  done

  # shellcheck source=./lib-trust.sh
  . "$_tl_cand"
}

if [ -n "${TRUST_LIB:-}" ] || ! command -v mode_has_group_or_world_write >/dev/null 2>&1 || ! command -v verify_trusted_dir >/dev/null 2>&1 || ! command -v verify_trusted_file >/dev/null 2>&1 || ! command -v verify_trusted_log >/dev/null 2>&1 || ! command -v get_uid >/dev/null 2>&1 || ! command -v get_mode >/dev/null 2>&1; then
  if ! _pil_load_trust_lib "${1:-}"; then
    printf 'a506_zap_pil: REFUSED: %s\n' "${PIL_ERR:-trust library unavailable}" >&2
    if [ -n "${PIL_KMSG_PATH:-}" ] && [ ! -L "$PIL_KMSG_PATH" ] && [ -w "$PIL_KMSG_PATH" ] && { [ -c "$PIL_KMSG_PATH" ] || [ -f "$PIL_KMSG_PATH" ]; }; then
      printf 'a506_zap_pil: REFUSED: %s\n' "${PIL_ERR:-trust library unavailable}" >> "$PIL_KMSG_PATH" 2>/dev/null || true
    fi
    return 1 2>/dev/null || exit 1
  fi
fi

# Thin adapters preserving pil_* API and PIL_ERR error variable contract.
pil_get_uid() {
  get_uid "$1"
}

pil_get_mode() {
  get_mode "$1"
}

pil_verify_trusted_dir() {
  PIL_ERR=""
  if ! verify_trusted_dir "$1" "${2:-$PIL_EXPECTED_UID}"; then
    PIL_ERR="$TRUST_ERR"
    return 1
  fi
  return 0
}

pil_verify_trusted_file() {
  PIL_ERR=""
  if ! verify_trusted_file "$1" "${2:-$PIL_EXPECTED_UID}" "file"; then
    PIL_ERR="$TRUST_ERR"
    return 1
  fi
  return 0
}

pil_verify_trusted_target() {
  PIL_ERR=""
  if [ -z "$1" ]; then
    PIL_ERR="empty target path"
    return 1
  fi
  if ! verify_trusted_log "$1" "${2:-$PIL_EXPECTED_UID}" "file" "parent"; then
    PIL_ERR="$TRUST_ERR"
    return 1
  fi
  return 0
}

# Portable SHA-256 of a regular file (never uses dd block reads).
pil_sha256_file() {
  _sh_file="$1"
  if [ -z "$_sh_file" ] || [ -L "$_sh_file" ] || [ ! -f "$_sh_file" ]; then
    return 1
  fi

  _sh_out=""
  if command -v sha256sum >/dev/null 2>&1; then
    _sh_out=$(sha256sum "$_sh_file" 2>/dev/null) || return 1
  elif command -v shasum >/dev/null 2>&1; then
    _sh_out=$(shasum -a 256 "$_sh_file" 2>/dev/null) || return 1
  elif command -v toybox >/dev/null 2>&1; then
    _sh_out=$(toybox sha256sum "$_sh_file" 2>/dev/null) || return 1
  elif command -v busybox >/dev/null 2>&1; then
    _sh_out=$(busybox sha256sum "$_sh_file" 2>/dev/null) || return 1
  else
    return 1
  fi

  _sh_hash="${_sh_out%% *}"
  _sh_hash="${_sh_hash%%	*}"
  case "$_sh_hash" in
    ''|*[!0-9a-fA-F]*) return 1 ;;
  esac
  if [ "${#_sh_hash}" -ne 64 ]; then
    return 1
  fi
  printf '%s\n' "$_sh_hash" | tr 'A-F' 'a-f'
}

# Look up the expected 64-hex SHA-256 digest for a segment in the manifest.
pil_manifest_hash_for() {
  _mh_manifest="$1"
  _mh_target="$2"
  _mh_found=""
  _mh_count=0

  if [ -z "$_mh_manifest" ] || [ -L "$_mh_manifest" ] || [ ! -f "$_mh_manifest" ]; then
    return 1
  fi

  while IFS= read -r _mh_line || [ -n "$_mh_line" ]; do
    _mh_line=$(printf '%s' "$_mh_line" | tr -d '\r')
    case "$_mh_line" in
      ''|'#'*) continue ;;
    esac

    _mh_h=""
    _mh_f=""
    _mh_extra=""
    IFS=$(printf ' \t') read -r _mh_h _mh_f _mh_extra <<EOF
$_mh_line
EOF
    if [ -z "$_mh_h" ] || [ -z "$_mh_f" ] || [ -n "$_mh_extra" ]; then
      return 1
    fi

    _mh_f="${_mh_f#\*}"
    _mh_f="${_mh_f#./}"
    if [ "$_mh_f" = "$_mh_target" ]; then
      case "$_mh_h" in
        ''|*[!0-9a-fA-F]*) return 1 ;;
      esac
      if [ "${#_mh_h}" -ne 64 ]; then
        return 1
      fi
      _mh_found=$(printf '%s' "$_mh_h" | tr 'A-F' 'a-f')
      _mh_count=$((_mh_count + 1))
    fi
  done < "$_mh_manifest"

  if [ "$_mh_count" -ne 1 ] || [ -z "$_mh_found" ]; then
    return 1
  fi
  printf '%s\n' "$_mh_found"
  return 0
}

# Validate that the staging directory and manifest are trusted and contain all 4 segments.
pil_validate_manifest() {
  _vm_manifest="${1:-$PIL_MANIFEST_FILE}"
  _vm_expected_uid="${2:-$PIL_EXPECTED_UID}"
  PIL_ERR=""

  if ! pil_verify_trusted_file "$_vm_manifest" "$_vm_expected_uid"; then
    PIL_ERR="untrusted manifest: $PIL_ERR"
    return 1
  fi

  for _vm_seg in $PIL_SEGMENTS; do
    if ! pil_manifest_hash_for "$_vm_manifest" "$_vm_seg" >/dev/null; then
      PIL_ERR="manifest $_vm_manifest missing or invalid SHA-256 entry for $_vm_seg"
      return 1
    fi
  done

  return 0
}

# Portable file size helper (lstat semantics; never follows symlinks).
pil_get_size() {
  _sz_path="$1"
  if [ ! -f "$_sz_path" ] || [ -L "$_sz_path" ]; then
    return 1
  fi
  _sz_out=$(stat -c '%s' "$_sz_path" 2>/dev/null) || _sz_out=$(stat -f '%z' "$_sz_path" 2>/dev/null) || _sz_out=$(wc -c < "$_sz_path" 2>/dev/null | tr -d '[:space:]') || return 1
  case "$_sz_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_sz_out"
}

# Portable mtime helper supporting Toybox, BusyBox, GNU coreutils (-c) and BSD (-f).
pil_get_mtime() {
  _mt_path="$1"
  _mt_out=$(stat -c '%Y' "$_mt_path" 2>/dev/null) || _mt_out=$(stat -f '%m' "$_mt_path" 2>/dev/null) || return 1
  case "$_mt_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_mt_out"
}

_pil_rotate_now_epoch() {
  _prne_out=$(date +%s 2>/dev/null) || _prne_out=""
  case "$_prne_out" in
    ''|*[!0-9]*|0?*) printf '0\n' ;;
    *) printf '%s\n' "$_prne_out" ;;
  esac
}

_pil_rotate_now_mono() {
  _prnm_path="${LOG_ROTATE_PROC_UPTIME:-/proc/uptime}"
  _prnm_up=""
  _prnm_rest=""
  if [ -r "$_prnm_path" ]; then
    if read -r _prnm_up _prnm_rest < "$_prnm_path" 2>/dev/null || [ -n "$_prnm_up" ]; then
      _prnm_sec="${_prnm_up%%.*}"
      case "$_prnm_sec" in
        0) printf '0\n'; return 0 ;;
        ''|*[!0-9]*|0?*) ;;
        *) printf '%s\n' "$_prnm_sec"; return 0 ;;
      esac
    fi
  fi
  return 1
}

_pil_rotate_boot_id() {
  _prbi_path="${LOG_ROTATE_PROC_BOOT_ID:-/proc/sys/kernel/random/boot_id}"
  _prbi_val=""
  if [ -r "$_prbi_path" ]; then
    if IFS= read -r _prbi_val < "$_prbi_path" 2>/dev/null || [ -n "$_prbi_val" ]; then
      case "$_prbi_val" in
        ''|'-'|*[!A-Za-z0-9._-]*) ;;
        *) printf '%s\n' "$_prbi_val"; return 0 ;;
      esac
    fi
  fi
  return 1
}

_pil_rotate_pid_is_alive() {
  _prpa_pid="$1"
  _prpa_proc="${LOG_ROTATE_PROC_ROOT:-/proc}"
  case "$_prpa_pid" in
    ''|*[!0-9]*|0|0?*) return 2 ;;
  esac
  if ! kill -0 "$_prpa_pid" 2>/dev/null; then
    if [ ! -d "${_prpa_proc}/${_prpa_pid}" ]; then
      return 1
    fi
  fi
  if [ -r "${_prpa_proc}/${_prpa_pid}/stat" ]; then
    _prpa_line=""
    if IFS= read -r _prpa_line < "${_prpa_proc}/${_prpa_pid}/stat" 2>/dev/null || [ -n "$_prpa_line" ]; then
      _prpa_after="${_prpa_line##*) }"
      case "$_prpa_after" in
        Z*|X*) return 1 ;;
      esac
    fi
  elif [ -r "${_prpa_proc}/${_prpa_pid}/status" ]; then
    while IFS= read -r _prpa_line || [ -n "$_prpa_line" ]; do
      case "$_prpa_line" in
        State:*)
          case "$_prpa_line" in
            *Z*zombie*|*"	Z "*|*" Z "*|*"	Z"|*" Z") return 1 ;;
          esac
          break
          ;;
      esac
    done < "${_prpa_proc}/${_prpa_pid}/status" 2>/dev/null
  fi
  return 0
}

_pil_rotate_lock_is_stale() {
  _prl_dir="$1"
  _prl_stale_secs="$2"
  _prl_now_mono="$3"

  _prl_mono_ok=0
  case "$_prl_now_mono" in
    0) _prl_mono_ok=1 ;;
    ''|*[!0-9]*|0?*) _prl_mono_ok=0 ;;
    *) _prl_mono_ok=1 ;;
  esac

  _prl_pid_state="unknown"
  _prl_has_tok=0
  _prl_owner_ts=""
  if [ -f "$_prl_dir/owner" ] && [ ! -L "$_prl_dir/owner" ]; then
    # owner format: "<pid> <monotonic_sec> <token> <boot_id>" (or 3-field "<pid> <monotonic_sec> <token>" or legacy "<pid> <epoch_sec>")
    _prl_pid=""
    _prl_ts_raw=""
    _prl_tok=""
    _prl_boot_raw=""
    _prl_extra=""
    if read -r _prl_pid _prl_ts_raw _prl_tok _prl_boot_raw _prl_extra < "$_prl_dir/owner" 2>/dev/null || [ -n "$_prl_pid" ]; then
      case "$_prl_boot_raw" in
        ''|'-'|*[!A-Za-z0-9._-]*) ;;
        *)
          _prl_cur_boot=$(_pil_rotate_boot_id) || _prl_cur_boot=""
          if [ -n "$_prl_cur_boot" ] && [ "$_prl_boot_raw" != "$_prl_cur_boot" ]; then
            return 0
          fi
          ;;
      esac

      _pil_rotate_pid_is_alive "$_prl_pid"
      _prl_p_rc=$?
      if [ "$_prl_p_rc" -eq 1 ]; then
        return 0
      elif [ "$_prl_p_rc" -eq 0 ]; then
        _prl_pid_state="alive"
      fi

      if [ -n "$_prl_tok" ]; then
        _prl_has_tok=1
        case "$_prl_ts_raw" in
          0) _prl_owner_ts="0" ;;
          ''|*[!0-9]*|0?*) ;;
          *) _prl_owner_ts="$_prl_ts_raw" ;;
        esac
      elif [ -n "$_prl_ts_raw" ] && [ "$_prl_pid_state" = "alive" ]; then
        # Legacy 2-field "<pid> <epoch_sec>": live PID is respected; only fall back
        # to directory age when PID liveness cannot be determined.
        return 1
      fi
    fi
  fi

  if [ "$_prl_has_tok" -eq 1 ]; then
    if [ "$_prl_mono_ok" -eq 1 ] && [ -n "$_prl_owner_ts" ]; then
      if [ "$_prl_owner_ts" -gt $((_prl_now_mono + 1)) ] || [ $((_prl_now_mono - _prl_owner_ts)) -ge "$_prl_stale_secs" ]; then
        return 0
      fi
      return 1
    fi
    if [ "$_prl_pid_state" = "alive" ]; then
      return 1
    fi
  fi

  _prl_now_epoch=$(_pil_rotate_now_epoch)
  case "$_prl_now_epoch" in
    ''|*[!0-9]*|0|0?*) return 1 ;;
  esac
  _prl_mtime=$(pil_get_mtime "$_prl_dir") || _prl_mtime=""
  if [ -n "$_prl_mtime" ] && [ $((_prl_now_epoch - _prl_mtime)) -ge "$_prl_stale_secs" ]; then
    return 0
  fi
  return 1
}

_pil_release_rotate_lock() {
  _prrl_dir="$1"
  _prrl_pid="$2"
  _prrl_tok="$3"

  [ -n "$_prrl_dir" ] && [ -n "$_prrl_pid" ] && [ -n "$_prrl_tok" ] || return 0
  [ ! -L "$_prrl_dir" ] && [ -d "$_prrl_dir" ] || return 0
  [ ! -L "$_prrl_dir/owner" ] && [ -f "$_prrl_dir/owner" ] || return 0

  _prrl_fpid=""
  _prrl_fts=""
  _prrl_ftok=""
  _prrl_fextra=""
  if ! read -r _prrl_fpid _prrl_fts _prrl_ftok _prrl_fextra < "$_prrl_dir/owner" 2>/dev/null; then
    [ -n "$_prrl_fpid" ] || return 0
  fi
  if [ "$_prrl_fpid" != "$_prrl_pid" ] || [ "$_prrl_ftok" != "$_prrl_tok" ]; then
    return 0
  fi

  _prrl_priv="${_prrl_dir}.release.${_prrl_pid}.${_prrl_tok}"
  if [ ! -L "$_prrl_priv" ] && mv "$_prrl_dir" "$_prrl_priv" 2>/dev/null; then
    rm -rf "$_prrl_priv" 2>/dev/null || true
  fi
  return 0
}

# Size-bounded, lock-guarded, staged POSIX log rotation (never follows symlinks).
pil_rotate_log() {
  _rl_log="$1"
  _rl_max_bytes="${2:-$PIL_BOOT_LOG_MAX_BYTES}"
  _rl_max_backups="${3:-$PIL_BOOT_LOG_MAX_BACKUPS}"
  _rl_stale_secs="${4:-${PIL_BOOT_LOG_ROTATE_LOCK_STALE_SECS:-30}}"
  _rl_wait_secs="${5:-${PIL_BOOT_LOG_ROTATE_LOCK_WAIT_SECS:-5}}"

  [ -n "$_rl_log" ] || return 0
  [ ! -L "$_rl_log" ] && [ -f "$_rl_log" ] || return 0
  case "$_rl_max_bytes" in
    ''|*[!0-9]*) return 0 ;;
  esac
  [ "$_rl_max_bytes" -gt 0 ] || return 0
  case "$_rl_max_backups" in
    ''|*[!0-9]*) _rl_max_backups=3 ;;
  esac
  case "$_rl_stale_secs" in
    ''|*[!0-9]*|0) _rl_stale_secs=30 ;;
  esac
  case "$_rl_wait_secs" in
    ''|*[!0-9]*) _rl_wait_secs=5 ;;
  esac

  _rl_size=$(pil_get_size "$_rl_log") || return 0
  if [ "$_rl_size" -lt "$_rl_max_bytes" ]; then
    return 0
  fi

  _rl_lock_dir="${_rl_log}.rotate.lock"
  if [ -L "$_rl_lock_dir" ]; then
    return 0
  fi

  _rl_acquired=0
  _rl_start_mono=$(_pil_rotate_now_mono) || _rl_start_mono=""
  _rl_deadline=""
  if [ -n "$_rl_start_mono" ]; then
    _rl_deadline=$((_rl_start_mono + _rl_wait_secs))
  fi
  _rl_max_steps=$((_rl_wait_secs * 20))
  _rl_wait_steps=0
  _rl_attempt=0
  _rl_lock_token=""
  while true; do
    if [ -L "$_rl_lock_dir" ]; then
      return 0
    fi
    if mkdir "$_rl_lock_dir" 2>/dev/null; then
      chmod 700 "$_rl_lock_dir" 2>/dev/null || true
      _rl_now_mono=$(_pil_rotate_now_mono) || _rl_now_mono=""
      _pil_rotate_lock_seq=$((${_pil_rotate_lock_seq:-0} + 1))
      _rl_lock_token=""
      if [ -r /proc/sys/kernel/random/uuid ]; then
        IFS= read -r _rl_lock_token < /proc/sys/kernel/random/uuid 2>/dev/null || true
      fi
      case "$_rl_lock_token" in
        ''|*[!A-Za-z0-9._-]*) _rl_lock_token="$$.${_rl_now_mono:-0}.${_pil_rotate_lock_seq}" ;;
      esac
      _rl_boot_id=$(_pil_rotate_boot_id) || _rl_boot_id="-"
      ( umask 077 && [ ! -L "$_rl_lock_dir/owner" ] && printf '%s %s %s %s\n' "$$" "${_rl_now_mono:--}" "$_rl_lock_token" "${_rl_boot_id:--}" > "$_rl_lock_dir/owner" ) 2>/dev/null || true
      _rl_acquired=1
      break
    fi

    if [ -L "$_rl_lock_dir" ] || [ ! -d "$_rl_lock_dir" ]; then
      return 0
    fi

    _rl_now_mono=$(_pil_rotate_now_mono) || _rl_now_mono=""
    if _pil_rotate_lock_is_stale "$_rl_lock_dir" "$_rl_stale_secs" "$_rl_now_mono"; then
      _rl_attempt=$((_rl_attempt + 1))
      _rl_reclaim="${_rl_lock_dir}.reclaim.$$.${_rl_attempt}"
      if mv "$_rl_lock_dir" "$_rl_reclaim" 2>/dev/null; then
        rm -rf "$_rl_reclaim" 2>/dev/null || true
        continue
      fi
    fi

    if [ "$_rl_wait_secs" -eq 0 ] || [ "$_rl_wait_steps" -ge "$_rl_max_steps" ]; then
      return 0
    fi
    if [ -n "$_rl_deadline" ] && [ -n "$_rl_now_mono" ] && [ "$_rl_now_mono" -gt "$_rl_deadline" ]; then
      return 0
    fi
    if sleep 0.05 2>/dev/null; then
      _rl_wait_steps=$((_rl_wait_steps + 1))
    else
      sleep 1 2>/dev/null || true
      _rl_wait_steps=$((_rl_wait_steps + 20))
    fi
  done

  if [ "$_rl_acquired" -ne 1 ]; then
    return 0
  fi

  _rl_rot_rc=0
  # Re-verify target and re-check size under the lock so a second waiter exits cleanly.
  if [ ! -L "$_rl_log" ] && [ -f "$_rl_log" ]; then
    _rl_size=$(pil_get_size "$_rl_log") || _rl_size=0
    if [ "$_rl_size" -ge "$_rl_max_bytes" ]; then
      _rl_rot_ok=1
      if [ "$_rl_max_backups" -gt 0 ]; then
        if [ -L "${_rl_log}.1" ]; then
          _rl_rot_ok=0
        else
          _rl_tmp="${_rl_log}.1.tmp.$$"
          if [ -L "$_rl_tmp" ]; then
            _rl_rot_ok=0
          else
            rm -f "$_rl_tmp" 2>/dev/null || true
            if ( umask 077 && cp "$_rl_log" "$_rl_tmp" ) 2>/dev/null && [ ! -L "$_rl_tmp" ] && chmod 600 "$_rl_tmp" 2>/dev/null; then
              if [ ! -L "${_rl_log}.${_rl_max_backups}" ]; then
                rm -f "${_rl_log}.${_rl_max_backups}" 2>/dev/null || true
              fi
              _rl_i=$((_rl_max_backups - 1))
              while [ "$_rl_i" -ge 1 ]; do
                _rl_next=$((_rl_i + 1))
                if [ -f "${_rl_log}.${_rl_i}" ] && [ ! -L "${_rl_log}.${_rl_i}" ] && [ ! -L "${_rl_log}.${_rl_next}" ]; then
                  mv -f "${_rl_log}.${_rl_i}" "${_rl_log}.${_rl_next}" 2>/dev/null || true
                fi
                _rl_i=$((_rl_i - 1))
              done
              if [ -L "${_rl_log}.1" ] || ! mv -f "$_rl_tmp" "${_rl_log}.1" 2>/dev/null; then
                rm -f "$_rl_tmp" 2>/dev/null || true
                _rl_rot_ok=0
              fi
            else
              rm -f "$_rl_tmp" 2>/dev/null || true
              _rl_rot_ok=0
            fi
          fi
        fi
      fi
      if [ "$_rl_rot_ok" -eq 1 ]; then
        : > "${_rl_log}" 2>/dev/null || true
      else
        _rl_rot_rc=1
      fi
    fi
  fi

  _pil_release_rotate_lock "$_rl_lock_dir" "$$" "$_rl_lock_token"
  return "$_rl_rot_rc"
}

# Logging helpers (kmsg + persistent boot log + status file, never following symlinks).
pil_kmsg() {
  _km_msg="$1"
  if [ -n "${PIL_KMSG_PATH:-}" ] && [ ! -L "$PIL_KMSG_PATH" ] && [ -w "$PIL_KMSG_PATH" ]; then
    if [ -c "$PIL_KMSG_PATH" ] || [ -f "$PIL_KMSG_PATH" ]; then
      printf 'a506_zap_pil: %s\n' "$_km_msg" >> "$PIL_KMSG_PATH" 2>/dev/null || true
    fi
  fi
}

pil_log() {
  _lg_msg="$1"
  _lg_ts=$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || printf 'unknown-time')
  _lg_line="[$_lg_ts] [PIL] $_lg_msg"
  pil_kmsg "$_lg_msg"

  if [ -n "${PIL_BOOT_LOG:-}" ]; then
    if pil_verify_trusted_target "$PIL_BOOT_LOG" "$PIL_EXPECTED_UID" 2>/dev/null; then
      pil_rotate_log "$PIL_BOOT_LOG" "$PIL_BOOT_LOG_MAX_BYTES" "$PIL_BOOT_LOG_MAX_BACKUPS" || true
      ( umask 077 && printf '%s\n' "$_lg_line" >> "$PIL_BOOT_LOG" ) 2>/dev/null || true
    fi
  fi
}

pil_write_status() {
  _ws_status="$1"
  _ws_detail="${2:-}"
  PIL_LAST_STATUS="$_ws_status"
  if [ -n "${PIL_STATUS_FILE:-}" ]; then
    if pil_verify_trusted_target "$PIL_STATUS_FILE" "$PIL_EXPECTED_UID" 2>/dev/null; then
      _ws_tmp="${PIL_STATUS_FILE}.tmp.$$"
      if pil_verify_trusted_target "$_ws_tmp" "$PIL_EXPECTED_UID" 2>/dev/null; then
        rm -f "$_ws_tmp" 2>/dev/null || true
        if ( umask 077 && printf 'status=%s detail=%s\n' "$_ws_status" "$_ws_detail" > "$_ws_tmp" ) 2>/dev/null; then
          chmod 0644 "$_ws_tmp" 2>/dev/null || true
          mv -f "$_ws_tmp" "$PIL_STATUS_FILE" 2>/dev/null || rm -f "$_ws_tmp" 2>/dev/null || true
        else
          rm -f "$_ws_tmp" 2>/dev/null || true
        fi
      fi
    fi
  fi
}

# Check a PIL search directory against the manifest.
# Return codes:
#   0 = all 4 segments present as regular files and match manifest
#   1 = missing or hash mismatch (repairable for /firmware/image)
#   2 = fatal security/integrity error (symlinked dir or symlinked segment)
#   3 = directory absent or contains zero a506_zap segments (valid fallthrough for /vendor/firmware)
pil_check_dir() {
  _cd_dir="$1"
  _cd_manifest="${2:-$PIL_MANIFEST_FILE}"
  PIL_ERR=""

  if [ -L "$_cd_dir" ]; then
    PIL_ERR="PIL directory $_cd_dir is a symlink"
    return 2
  fi
  if [ ! -d "$_cd_dir" ]; then
    PIL_ERR="PIL directory $_cd_dir does not exist"
    return 3
  fi

  _cd_present=0
  _cd_missing=""
  _cd_mismatch=""

  for _cd_seg in $PIL_SEGMENTS; do
    _cd_path="$_cd_dir/$_cd_seg"
    if [ -L "$_cd_path" ]; then
      PIL_ERR="target firmware $_cd_path is a symlink"
      return 2
    fi
    if [ ! -e "$_cd_path" ]; then
      _cd_missing="$_cd_missing $_cd_seg"
      continue
    fi
    if [ ! -f "$_cd_path" ]; then
      PIL_ERR="target firmware $_cd_path is not a regular file"
      return 2
    fi

    _cd_present=$((_cd_present + 1))
    _cd_expected=$(pil_manifest_hash_for "$_cd_manifest" "$_cd_seg") || {
      PIL_ERR="manifest lookup failed for $_cd_seg"
      return 2
    }
    _cd_actual=$(pil_sha256_file "$_cd_path") || {
      PIL_ERR="failed to hash $_cd_path"
      return 1
    }
    if [ "$_cd_actual" != "$_cd_expected" ]; then
      _cd_mismatch="$_cd_mismatch $_cd_seg"
    fi
  done

  if [ "$_cd_present" -eq 0 ]; then
    PIL_ERR="no a506_zap segments present in $_cd_dir"
    return 3
  fi
  if [ -n "$_cd_missing" ] || [ -n "$_cd_mismatch" ]; then
    PIL_ERR="dir $_cd_dir mismatch (missing:${_cd_missing:- none}; hash_mismatch:${_cd_mismatch:- none})"
    return 1
  fi
  return 0
}

# Verify all 4 staged backup segments are trusted regular files matching the manifest.
pil_verify_staged_bundle() {
  _vs_stage_dir="${1:-$PIL_STAGE_DIR}"
  _vs_manifest="${2:-$PIL_MANIFEST_FILE}"
  _vs_expected_uid="${3:-$PIL_EXPECTED_UID}"
  PIL_ERR=""

  if ! pil_verify_trusted_dir "$_vs_stage_dir" "$_vs_expected_uid"; then
    PIL_ERR="untrusted staging dir: $PIL_ERR"
    return 1
  fi
  if ! pil_validate_manifest "$_vs_manifest" "$_vs_expected_uid"; then
    return 1
  fi

  for _vs_seg in $PIL_SEGMENTS; do
    _vs_file="$_vs_stage_dir/$_vs_seg"
    if ! pil_verify_trusted_file "$_vs_file" "$_vs_expected_uid"; then
      PIL_ERR="untrusted staged backup: $PIL_ERR"
      return 1
    fi
    _vs_expected=$(pil_manifest_hash_for "$_vs_manifest" "$_vs_seg") || {
      PIL_ERR="manifest missing expected hash for $_vs_seg"
      return 1
    }
    _vs_actual=$(pil_sha256_file "$_vs_file") || {
      PIL_ERR="failed to hash staged backup $_vs_file"
      return 1
    }
    if [ "$_vs_actual" != "$_vs_expected" ]; then
      PIL_ERR="staged backup $_vs_file hash mismatch (expected $_vs_expected, got $_vs_actual)"
      return 1
    fi
  done

  return 0
}

pil_mount_fstype() {
  _mf_mount="${1:-$PIL_FIRMWARE_MOUNT}"
  _mf_found=""
  if [ -z "$_mf_mount" ] || [ -z "${PIL_PROC_MOUNTS:-}" ] || [ ! -f "$PIL_PROC_MOUNTS" ] || [ ! -r "$PIL_PROC_MOUNTS" ]; then
    return 1
  fi
  while IFS=' ' read -r _mf_dev _mf_mp _mf_type _mf_rest || [ -n "$_mf_dev" ]; do
    if [ "$_mf_mp" = "$_mf_mount" ] && [ -n "$_mf_type" ]; then
      _mf_found="$_mf_type"
    fi
  done < "$PIL_PROC_MOUNTS"
  if [ -z "$_mf_found" ]; then
    return 1
  fi
  printf '%s\n' "$_mf_found"
  return 0
}

pil_remount_firmware() {
  _rm_mode="$1"
  PIL_ERR=""
  if [ "$_rm_mode" != "rw" ] && [ "$_rm_mode" != "ro" ]; then
    PIL_ERR="invalid remount mode: $_rm_mode"
    return 1
  fi
  if ! "$PIL_MOUNT_BIN" -o "remount,$_rm_mode" "$PIL_FIRMWARE_MOUNT" 2>/dev/null; then
    PIL_ERR="failed to remount $PIL_FIRMWARE_MOUNT as $_rm_mode"
    return 1
  fi
  return 0
}

pil_restore_segments() {
  _rs_stage_dir="${1:-$PIL_STAGE_DIR}"
  _rs_target_dir="${2:-$PIL_FIRMWARE_IMAGE_DIR}"
  _rs_manifest="${3:-$PIL_MANIFEST_FILE}"
  PIL_ERR=""

  if [ -L "$_rs_target_dir" ] || [ ! -d "$_rs_target_dir" ]; then
    PIL_ERR="target directory $_rs_target_dir is missing or a symlink"
    return 1
  fi

  # Verify backup bundle completely BEFORE remounting /firmware read-write.
  if ! pil_verify_staged_bundle "$_rs_stage_dir" "$_rs_manifest" "$PIL_EXPECTED_UID"; then
    return 1
  fi

  # Pre-check that no target segment is a symlink before remounting.
  for _rs_seg in $PIL_SEGMENTS; do
    if [ -L "$_rs_target_dir/$_rs_seg" ]; then
      PIL_ERR="refusing to overwrite symlinked target $_rs_target_dir/$_rs_seg"
      return 1
    fi
  done

  if ! pil_remount_firmware rw; then
    return 1
  fi

  _rs_failed=0
  _rs_fail_reason=""
  _rs_fstype=$(pil_mount_fstype "$PIL_FIRMWARE_MOUNT" 2>/dev/null || true)
  _rs_non_posix_fs=0
  case "$_rs_fstype" in
    vfat|msdos) _rs_non_posix_fs=1 ;;
  esac

  # Phase 1: Stage and verify all segments to temporary files before touching live targets.
  for _rs_seg in $PIL_SEGMENTS; do
    _rs_src="$_rs_stage_dir/$_rs_seg"
    _rs_dst="$_rs_target_dir/$_rs_seg"
    _rs_tmp="$_rs_target_dir/.${_rs_seg}.tmp.$$"

    if [ -L "$_rs_dst" ]; then
      _rs_failed=1
      _rs_fail_reason="target $_rs_dst became a symlink"
      break
    fi

    rm -f "$_rs_tmp" 2>/dev/null || true
    if ! cp "$_rs_src" "$_rs_tmp" 2>/dev/null; then
      _rs_failed=1
      _rs_fail_reason="failed to copy $_rs_src to $_rs_tmp"
      break
    fi

    if ! "$PIL_CHMOD_BIN" 0644 "$_rs_tmp" 2>/dev/null; then
      if [ "$_rs_non_posix_fs" -eq 1 ]; then
        pil_log "WARN_PERM_IGNORED: chmod 0644 failed on $_rs_fstype mount for $_rs_tmp (continuing)"
      else
        _rs_failed=1
        _rs_fail_reason="failed to chmod 0644 $_rs_tmp"
        rm -f "$_rs_tmp" 2>/dev/null || true
        break
      fi
    fi

    if [ -n "${PIL_TARGET_OWNER:-}" ]; then
      if ! "$PIL_CHOWN_BIN" "$PIL_TARGET_OWNER" "$_rs_tmp" 2>/dev/null; then
        if [ "$_rs_non_posix_fs" -eq 1 ]; then
          pil_log "WARN_PERM_IGNORED: chown $PIL_TARGET_OWNER failed on $_rs_fstype mount for $_rs_tmp (continuing)"
        else
          _rs_failed=1
          _rs_fail_reason="failed to chown $PIL_TARGET_OWNER $_rs_tmp"
          rm -f "$_rs_tmp" 2>/dev/null || true
          break
        fi
      fi
    fi

    if [ ! -r "$_rs_tmp" ]; then
      _rs_failed=1
      _rs_fail_reason="staged temp file $_rs_tmp is not readable"
      break
    fi

    _rs_expected=$(pil_manifest_hash_for "$_rs_manifest" "$_rs_seg") || {
      _rs_failed=1
      _rs_fail_reason="manifest lookup failed during copy for $_rs_seg"
      break
    }
    _rs_copied_hash=$(pil_sha256_file "$_rs_tmp") || {
      _rs_failed=1
      _rs_fail_reason="failed to hash copied temp file $_rs_tmp"
      break
    }
    if [ "$_rs_copied_hash" != "$_rs_expected" ]; then
      _rs_failed=1
      _rs_fail_reason="post-copy hash mismatch for $_rs_tmp"
      break
    fi
  done

  # Phase 2a: Back up existing live segments before committing staged files.
  if [ "$_rs_failed" -eq 0 ]; then
    for _rs_seg in $PIL_SEGMENTS; do
      _rs_dst="$_rs_target_dir/$_rs_seg"
      _rs_bak="$_rs_target_dir/.${_rs_seg}.bak.$$"

      rm -f "$_rs_bak" 2>/dev/null || true
      if [ -L "$_rs_dst" ]; then
        _rs_failed=1
        _rs_fail_reason="target $_rs_dst became a symlink"
        break
      fi
      if [ -f "$_rs_dst" ]; then
        if ! cp "$_rs_dst" "$_rs_bak" 2>/dev/null; then
          _rs_failed=1
          _rs_fail_reason="failed to back up $_rs_dst to $_rs_bak"
          break
        fi
      fi
    done
  fi

  # Phase 2b: Commit all staged files into live paths, rolling back on any move failure.
  _rs_committed=""
  if [ "$_rs_failed" -eq 0 ]; then
    for _rs_seg in $PIL_SEGMENTS; do
      _rs_dst="$_rs_target_dir/$_rs_seg"
      _rs_tmp="$_rs_target_dir/.${_rs_seg}.tmp.$$"

      if [ -L "$_rs_dst" ]; then
        _rs_failed=1
        _rs_fail_reason="target $_rs_dst became a symlink"
        break
      fi
      if ! "$PIL_MV_BIN" -f "$_rs_tmp" "$_rs_dst" 2>/dev/null; then
        _rs_failed=1
        _rs_fail_reason="failed to atomically move $_rs_tmp to $_rs_dst"
        break
      fi
      _rs_committed="$_rs_committed $_rs_seg"
    done

    if [ "$_rs_failed" -ne 0 ] && [ -n "$_rs_committed" ]; then
      for _rs_seg in $_rs_committed; do
        _rs_dst="$_rs_target_dir/$_rs_seg"
        _rs_bak="$_rs_target_dir/.${_rs_seg}.bak.$$"
        if [ -f "$_rs_bak" ]; then
          if ! "$PIL_MV_BIN" -f "$_rs_bak" "$_rs_dst" 2>/dev/null; then
            pil_log "WARN_ROLLBACK: failed to restore backup $_rs_bak to $_rs_dst"
          fi
        else
          rm -f "$_rs_dst" 2>/dev/null || true
        fi
      done
    fi
  fi

  # Phase 2c: Clean up all temporary and backup files before remounting read-only.
  for _rs_seg in $PIL_SEGMENTS; do
    rm -f "$_rs_target_dir/.${_rs_seg}.tmp.$$" "$_rs_target_dir/.${_rs_seg}.bak.$$" 2>/dev/null || true
  done

  # Phase 2d: Run best-effort restorecon on committed segments.
  if [ "$_rs_failed" -eq 0 ] && command -v "$PIL_RESTORECON_BIN" >/dev/null 2>&1; then
    for _rs_seg in $PIL_SEGMENTS; do
      "$PIL_RESTORECON_BIN" "$_rs_target_dir/$_rs_seg" 2>/dev/null || true
    done
  fi

  if [ -n "${PIL_SYNC_BIN:-}" ]; then
    "$PIL_SYNC_BIN" 2>/dev/null || true
  fi

  if ! pil_remount_firmware ro; then
    _rs_ro_err="$PIL_ERR"
    if [ "$_rs_failed" -eq 0 ]; then
      PIL_ERR="$_rs_ro_err"
      return 1
    fi
    PIL_ERR="$_rs_fail_reason; also $_rs_ro_err"
    return 1
  fi

  if [ "$_rs_failed" -ne 0 ]; then
    PIL_ERR="$_rs_fail_reason"
    return 1
  fi

  if ! pil_check_dir "$_rs_target_dir" "$_rs_manifest"; then
    PIL_ERR="post-restore verification failed: $PIL_ERR"
    return 1
  fi

  return 0
}

# Main early-boot guard entrypoint.
pil_guard_run() {
  PIL_ERR=""
  PIL_LAST_STATUS=""

  # 1. Verify trusted staging directory and manifest first (fail-closed).
  if ! pil_verify_trusted_dir "$PIL_STAGE_DIR" "$PIL_EXPECTED_UID"; then
    _gr_err="$PIL_ERR"
    pil_log "FAIL_UNTRUSTED_STAGE: $_gr_err"
    PIL_LAST_STATUS="FAIL_UNTRUSTED_STAGE"
    PIL_ERR="$_gr_err"
    return 1
  fi

  if ! pil_validate_manifest "$PIL_MANIFEST_FILE" "$PIL_EXPECTED_UID"; then
    _gr_err="$PIL_ERR"
    pil_log "FAIL_INVALID_MANIFEST: $_gr_err"
    pil_write_status "FAIL_INVALID_MANIFEST" "$_gr_err"
    PIL_ERR="$_gr_err"
    return 1
  fi

  # 2. Check secondary PIL search path (/vendor/firmware) for symlinks or shadowing mismatches.
  pil_check_dir "$PIL_VENDOR_FIRMWARE_DIR" "$PIL_MANIFEST_FILE"
  _gr_vendor_rc=$?
  _gr_vendor_err="$PIL_ERR"
  if [ "$_gr_vendor_rc" -eq 2 ]; then
    pil_log "FAIL_VENDOR_SYMLINK: $_gr_vendor_err"
    pil_write_status "FAIL_VENDOR_SYMLINK" "$_gr_vendor_err"
    PIL_ERR="$_gr_vendor_err"
    return 1
  fi
  if [ "$_gr_vendor_rc" -eq 1 ]; then
    pil_log "FAIL_VENDOR_MISMATCH: $_gr_vendor_err"
    pil_write_status "FAIL_VENDOR_MISMATCH" "$_gr_vendor_err"
    PIL_ERR="$_gr_vendor_err"
    return 1
  fi

  # 3. Check primary PIL firmware directory (/firmware/image).
  pil_check_dir "$PIL_FIRMWARE_IMAGE_DIR" "$PIL_MANIFEST_FILE"
  _gr_img_rc=$?
  _gr_img_err="$PIL_ERR"

  if [ "$_gr_img_rc" -eq 0 ]; then
    pil_log "OK_HEALTHY: all a506_zap segments verified in $PIL_FIRMWARE_IMAGE_DIR (no remount)"
    pil_write_status "OK_HEALTHY" "$PIL_FIRMWARE_IMAGE_DIR"
    return 0
  fi

  if [ "$_gr_img_rc" -eq 2 ]; then
    pil_log "FAIL_TARGET_UNSAFE: $_gr_img_err"
    pil_write_status "FAIL_TARGET_UNSAFE" "$_gr_img_err"
    PIL_ERR="$_gr_img_err"
    return 1
  fi

  if [ "$_gr_img_rc" -eq 3 ] && [ ! -d "$PIL_FIRMWARE_IMAGE_DIR" ]; then
    pil_log "FAIL_TARGET_MISSING_DIR: $_gr_img_err"
    pil_write_status "FAIL_TARGET_MISSING_DIR" "$_gr_img_err"
    PIL_ERR="$_gr_img_err"
    return 1
  fi

  # 4. Missing or mismatched segments in /firmware/image -> attempt verified restore.
  pil_log "REPAIR_NEEDED: $_gr_img_err"
  if ! pil_restore_segments "$PIL_STAGE_DIR" "$PIL_FIRMWARE_IMAGE_DIR" "$PIL_MANIFEST_FILE"; then
    _gr_err="$PIL_ERR"
    pil_log "FAIL_RESTORE: $_gr_err"
    pil_write_status "FAIL_RESTORE" "$_gr_err"
    PIL_ERR="$_gr_err"
    return 1
  fi

  pil_log "OK_RESTORED: restored verified msm-variant a506_zap segments to $PIL_FIRMWARE_IMAGE_DIR"
  pil_write_status "OK_RESTORED" "$PIL_FIRMWARE_IMAGE_DIR"
  return 0
}

if [ "${A506_ZAP_PIL_LIB_ONLY:-${LIB_ONLY:-0}}" != "1" ]; then
  pil_guard_run
fi
