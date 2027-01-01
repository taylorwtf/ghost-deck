#!/system/bin/sh
# bcb_hygiene.sh - Gated, fail-closed Bootloader Control Block (BCB) inspection
# and surgical clearing helper for Lenovo Tab 4 10 Plus (TB-X704V).
#
# Runs once per boot after sys.boot_completed=1. Reads the first 2048 bytes of
# the verified canonical `misc` block device, backs up the header into a
# root-owned directory, and zeros ONLY those 2048 bytes when the 32-byte
# `command` field is a stale `boot-recovery` or `bootonce-bootloader`.
command set -o posix 2>/dev/null || true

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
BCB_MAX_BACKUPS="${BCB_MAX_BACKUPS:-10}"
BCB_KMSG_PATH="${BCB_KMSG_PATH:-/dev/kmsg}"
BCB_LOG_FILE="${BCB_LOG_FILE:-}"
BCB_LOG_MAX_BYTES="${BCB_LOG_MAX_BYTES:-${LOG_MAX_BYTES:-2097152}}"
BCB_LOG_MAX_BACKUPS="${BCB_LOG_MAX_BACKUPS:-${LOG_MAX_BACKUPS:-3}}"
BCB_EXPECTED_UID="${BCB_EXPECTED_UID:-0}"
BCB_MISC_EXPECTED_UIDS="${BCB_MISC_EXPECTED_UIDS-0 1000}"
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

TRUST_ERR="${TRUST_ERR:-}"

# Private bootstrap trust helpers used before sourcing 99-deck.sh.
# Keeping these under _bcb_* names leaves verify_trusted_dir undefined until a
# verified 99-deck.sh is sourced (or the built-in fallbacks below are installed).
_bcb_get_uid() {
  _path="$1"
  _out=$(stat -c '%u' "$_path" 2>/dev/null) || _out=$(stat -f '%u' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

_bcb_get_mode() {
  _path="$1"
  _out=$(stat -c '%a' "$_path" 2>/dev/null) || _out=$(stat -f '%Lp' "$_path" 2>/dev/null) || return 1
  case "$_out" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%s\n' "$_out"
}

_bcb_verify_trusted_dir() {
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

  _uid=$(_bcb_get_uid "$_dir") || {
    TRUST_ERR="failed to stat uid for directory $_dir"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    TRUST_ERR="directory $_dir owned by uid $_uid (expected $_expected_uid)"
    return 1
  fi

  _mode=$(_bcb_get_mode "$_dir") || {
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

_bcb_verify_trusted_file() {
  _file="$1"
  _expected_uid="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_file" ]; then
    TRUST_ERR="empty file path"
    return 1
  fi
  case "$_file" in
    /*) ;;
    *)
      TRUST_ERR="file $_file is not an absolute path"
      return 1
      ;;
  esac

  _parent=$(dirname "$_file")
  if ! _bcb_verify_trusted_dir "$_parent" "$_expected_uid"; then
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

  _uid=$(_bcb_get_uid "$_file") || {
    TRUST_ERR="failed to stat uid for file $_file"
    return 1
  }
  if [ "$_uid" != "$_expected_uid" ]; then
    TRUST_ERR="file $_file owned by uid $_uid (expected $_expected_uid)"
    return 1
  fi

  _mode=$(_bcb_get_mode "$_file") || {
    TRUST_ERR="failed to stat mode for file $_file"
    return 1
  }
  case "$_mode" in
    *[2367]?|*[2367])
      TRUST_ERR="file $_file has unsafe mode $_mode (group/world-writable)"
      return 1
      ;;
  esac

  return 0
}

# Reuse verify_trusted_dir / verify_trusted_log / get_uid / boot_log from boot/99-deck.sh
# when not already sourced by the caller.
if ! command -v verify_trusted_dir >/dev/null 2>&1; then
  _bcb_boot_lib="${BCB_BOOT_LIB:-}"
  if [ -z "$_bcb_boot_lib" ]; then
    _bcb_script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd)
    if [ -n "$_bcb_script_dir" ] && { [ -e "$_bcb_script_dir/99-deck.sh" ] || [ -L "$_bcb_script_dir/99-deck.sh" ]; }; then
      _bcb_boot_lib="$_bcb_script_dir/99-deck.sh"
    elif [ -e "/data/adb/service.d/99-deck.sh" ] || [ -L "/data/adb/service.d/99-deck.sh" ]; then
      _bcb_boot_lib="/data/adb/service.d/99-deck.sh"
    fi
  fi
  if [ -n "$_bcb_boot_lib" ]; then
    _bcb_refuse_lib=0
    case "$_bcb_boot_lib" in
      /*)
        if [ -e "$_bcb_boot_lib" ] || [ -L "$_bcb_boot_lib" ]; then
          if _bcb_verify_trusted_file "$_bcb_boot_lib" "$BCB_EXPECTED_UID" && [ -r "$_bcb_boot_lib" ]; then
            DECK_BOOT_LIB_ONLY=1
            # shellcheck source=./99-deck.sh
            . "$_bcb_boot_lib"
          else
            if [ -z "$TRUST_ERR" ]; then
              TRUST_ERR="file $_bcb_boot_lib is not readable"
            fi
            _bcb_refuse_lib=1
          fi
        fi
        ;;
      *)
        TRUST_ERR="file $_bcb_boot_lib is not an absolute path"
        _bcb_refuse_lib=1
        ;;
    esac
    if [ "$_bcb_refuse_lib" -eq 1 ]; then
      _bcb_refuse_msg="[BCB] ERROR: REFUSED boot library ($_bcb_boot_lib): TRUST_ERR=${TRUST_ERR}"
      printf '%s\n' "$_bcb_refuse_msg" >&2
      if [ -n "${BCB_KMSG_PATH:-}" ] && [ ! -L "$BCB_KMSG_PATH" ]; then
        if [ -c "$BCB_KMSG_PATH" ] && [ -w "$BCB_KMSG_PATH" ]; then
          printf '<6>%s\n' "$_bcb_refuse_msg" >> "$BCB_KMSG_PATH" 2>/dev/null || true
        elif [ "${BCB_ALLOW_REGULAR_FILE_FOR_TEST:-0}" = "1" ] && [ -f "$BCB_KMSG_PATH" ] && [ -w "$BCB_KMSG_PATH" ]; then
          printf '<6>%s\n' "$_bcb_refuse_msg" >> "$BCB_KMSG_PATH" 2>/dev/null || true
        fi
      fi
    fi
  fi
fi

# Minimal fail-closed fallbacks if 99-deck.sh was not found at runtime.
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
    case "$_mode" in
      *[2367]?|*[2367])
        TRUST_ERR="directory $_dir has unsafe mode $_mode (group/world-writable)"
        return 1
        ;;
    esac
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
      case "$_mode" in
        *[2367]?|*[2367])
          TRUST_ERR="log $_log has unsafe mode $_mode (group/world-writable)"
          return 1
          ;;
      esac
    fi
    return 0
  }
fi

if ! command -v rotate_log >/dev/null 2>&1; then
  _bcb_get_mtime() {
    _path="$1"
    _out=$(stat -c '%Y' "$_path" 2>/dev/null) || _out=$(stat -f '%m' "$_path" 2>/dev/null) || return 1
    case "$_out" in
      ''|*[!0-9]*) return 1 ;;
    esac
    printf '%s\n' "$_out"
  }

  _bcb_now_epoch() {
    _bne_out=$(date +%s 2>/dev/null) || _bne_out=""
    case "$_bne_out" in
      ''|*[!0-9]*|0?*) printf '0\n' ;;
      *) printf '%s\n' "$_bne_out" ;;
    esac
  }

  _bcb_now_mono() {
    _bnm_path="${LOG_ROTATE_PROC_UPTIME:-/proc/uptime}"
    _bnm_up=""
    _bnm_rest=""
    if [ -r "$_bnm_path" ]; then
      if read -r _bnm_up _bnm_rest < "$_bnm_path" 2>/dev/null || [ -n "$_bnm_up" ]; then
        _bnm_sec="${_bnm_up%%.*}"
        case "$_bnm_sec" in
          0) printf '0\n'; return 0 ;;
          ''|*[!0-9]*|0?*) ;;
          *) printf '%s\n' "$_bnm_sec"; return 0 ;;
        esac
      fi
    fi
    return 1
  }

  _bcb_boot_id() {
    _bbi_path="${LOG_ROTATE_PROC_BOOT_ID:-/proc/sys/kernel/random/boot_id}"
    _bbi_val=""
    if [ -r "$_bbi_path" ]; then
      if IFS= read -r _bbi_val < "$_bbi_path" 2>/dev/null || [ -n "$_bbi_val" ]; then
        case "$_bbi_val" in
          ''|'-'|*[!A-Za-z0-9._-]*) ;;
          *) printf '%s\n' "$_bbi_val"; return 0 ;;
        esac
      fi
    fi
    return 1
  }

  _bcb_pid_is_alive() {
    _bpa_pid="$1"
    _bpa_proc="${LOG_ROTATE_PROC_ROOT:-/proc}"
    case "$_bpa_pid" in
      ''|*[!0-9]*|0|0?*) return 2 ;;
    esac
    if ! kill -0 "$_bpa_pid" 2>/dev/null; then
      if [ ! -d "${_bpa_proc}/${_bpa_pid}" ]; then
        return 1
      fi
    fi
    if [ -r "${_bpa_proc}/${_bpa_pid}/stat" ]; then
      _bpa_line=""
      if IFS= read -r _bpa_line < "${_bpa_proc}/${_bpa_pid}/stat" 2>/dev/null || [ -n "$_bpa_line" ]; then
        _bpa_after="${_bpa_line##*) }"
        case "$_bpa_after" in
          Z*|X*) return 1 ;;
        esac
      fi
    elif [ -r "${_bpa_proc}/${_bpa_pid}/status" ]; then
      while IFS= read -r _bpa_line || [ -n "$_bpa_line" ]; do
        case "$_bpa_line" in
          State:*)
            case "$_bpa_line" in
              *Z*zombie*|*"	Z "*|*" Z "*|*"	Z"|*" Z") return 1 ;;
            esac
            break
            ;;
        esac
      done < "${_bpa_proc}/${_bpa_pid}/status" 2>/dev/null
    fi
    return 0
  }

  _bcb_lock_is_stale() {
    _bl_dir="$1"
    _bl_stale_secs="$2"
    _bl_now_mono="$3"

    _bl_mono_ok=0
    case "$_bl_now_mono" in
      0) _bl_mono_ok=1 ;;
      ''|*[!0-9]*|0?*) _bl_mono_ok=0 ;;
      *) _bl_mono_ok=1 ;;
    esac

    _bl_pid_state="unknown"
    _bl_has_tok=0
    _bl_owner_ts=""
    if [ -f "$_bl_dir/owner" ] && [ ! -L "$_bl_dir/owner" ]; then
      _bl_pid=""
      _bl_ts_raw=""
      _bl_tok=""
      _bl_boot_raw=""
      _bl_extra=""
      if read -r _bl_pid _bl_ts_raw _bl_tok _bl_boot_raw _bl_extra < "$_bl_dir/owner" 2>/dev/null || [ -n "$_bl_pid" ]; then
        case "$_bl_boot_raw" in
          ''|'-'|*[!A-Za-z0-9._-]*) ;;
          *)
            _bl_cur_boot=$(_bcb_boot_id) || _bl_cur_boot=""
            if [ -n "$_bl_cur_boot" ] && [ "$_bl_boot_raw" != "$_bl_cur_boot" ]; then
              return 0
            fi
            ;;
        esac

        _bcb_pid_is_alive "$_bl_pid"
        _bl_p_rc=$?
        if [ "$_bl_p_rc" -eq 1 ]; then
          return 0
        elif [ "$_bl_p_rc" -eq 0 ]; then
          _bl_pid_state="alive"
        fi

        if [ -n "$_bl_tok" ]; then
          _bl_has_tok=1
          case "$_bl_ts_raw" in
            0) _bl_owner_ts="0" ;;
            ''|*[!0-9]*|0?*) ;;
            *) _bl_owner_ts="$_bl_ts_raw" ;;
          esac
        elif [ -n "$_bl_ts_raw" ] && [ "$_bl_pid_state" = "alive" ]; then
          return 1
        fi
      fi
    fi

    if [ "$_bl_has_tok" -eq 1 ]; then
      if [ "$_bl_mono_ok" -eq 1 ] && [ -n "$_bl_owner_ts" ]; then
        if [ "$_bl_owner_ts" -gt $((_bl_now_mono + 1)) ] || [ $((_bl_now_mono - _bl_owner_ts)) -ge "$_bl_stale_secs" ]; then
          return 0
        fi
        return 1
      fi
      if [ "$_bl_pid_state" = "alive" ]; then
        return 1
      fi
    fi

    _bl_now_epoch=$(_bcb_now_epoch)
    case "$_bl_now_epoch" in
      ''|*[!0-9]*|0|0?*) return 1 ;;
    esac
    _bl_mtime=$(_bcb_get_mtime "$_bl_dir") || _bl_mtime=""
    if [ -n "$_bl_mtime" ] && [ $((_bl_now_epoch - _bl_mtime)) -ge "$_bl_stale_secs" ]; then
      return 0
    fi
    return 1
  }

  _bcb_release_rotate_lock() {
    _brl_dir="$1"
    _brl_pid="$2"
    _brl_tok="$3"

    [ -n "$_brl_dir" ] && [ -n "$_brl_pid" ] && [ -n "$_brl_tok" ] || return 0
    [ ! -L "$_brl_dir" ] && [ -d "$_brl_dir" ] || return 0
    [ ! -L "$_brl_dir/owner" ] && [ -f "$_brl_dir/owner" ] || return 0

    _brl_fpid=""
    _brl_fts=""
    _brl_ftok=""
    _brl_fextra=""
    if ! read -r _brl_fpid _brl_fts _brl_ftok _brl_fextra < "$_brl_dir/owner" 2>/dev/null; then
      [ -n "$_brl_fpid" ] || return 0
    fi
    if [ "$_brl_fpid" != "$_brl_pid" ] || [ "$_brl_ftok" != "$_brl_tok" ]; then
      return 0
    fi

    _brl_priv="${_brl_dir}.release.${_brl_pid}.${_brl_tok}"
    if [ ! -L "$_brl_priv" ] && mv "$_brl_dir" "$_brl_priv" 2>/dev/null; then
      rm -rf "$_brl_priv" 2>/dev/null || true
    fi
    return 0
  }

  rotate_log() {
    _log="$1"
    _max_bytes="${2:-${BCB_LOG_MAX_BYTES:-2097152}}"
    _max_backups="${3:-${BCB_LOG_MAX_BACKUPS:-3}}"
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

    _size=$(get_file_size "$_log") || return 0
    if [ "$_size" -lt "$_max_bytes" ]; then
      return 0
    fi

    _lock_dir="${_log}.rotate.lock"
    if [ -L "$_lock_dir" ]; then
      return 0
    fi

    _acquired=0
    _start_mono=$(_bcb_now_mono) || _start_mono=""
    _deadline=""
    if [ -n "$_start_mono" ]; then
      _deadline=$((_start_mono + _wait_secs))
    fi
    _max_steps=$((_wait_secs * 20))
    _wait_steps=0
    _attempt=0
    _lock_token=""
    while true; do
      if [ -L "$_lock_dir" ]; then
        return 0
      fi
      if mkdir "$_lock_dir" 2>/dev/null; then
        chmod 700 "$_lock_dir" 2>/dev/null || true
        _now_mono=$(_bcb_now_mono) || _now_mono=""
        _bcb_lock_seq=$((${_bcb_lock_seq:-0} + 1))
        _lock_token=""
        if [ -r /proc/sys/kernel/random/uuid ]; then
          IFS= read -r _lock_token < /proc/sys/kernel/random/uuid 2>/dev/null || true
        fi
        case "$_lock_token" in
          ''|*[!A-Za-z0-9._-]*) _lock_token="$$.${_now_mono:-0}.${_bcb_lock_seq}" ;;
        esac
        _boot_id=$(_bcb_boot_id) || _boot_id="-"
        ( umask 077 && [ ! -L "$_lock_dir/owner" ] && printf '%s %s %s %s\n' "$$" "${_now_mono:--}" "$_lock_token" "${_boot_id:--}" > "$_lock_dir/owner" ) 2>/dev/null || true
        _acquired=1
        break
      fi
      if [ -L "$_lock_dir" ] || [ ! -d "$_lock_dir" ]; then
        return 0
      fi
      _now_mono=$(_bcb_now_mono) || _now_mono=""
      if _bcb_lock_is_stale "$_lock_dir" "$_stale_secs" "$_now_mono"; then
        _attempt=$((_attempt + 1))
        _reclaim="${_lock_dir}.reclaim.$$.${_attempt}"
        if mv "$_lock_dir" "$_reclaim" 2>/dev/null; then
          rm -rf "$_reclaim" 2>/dev/null || true
          continue
        fi
      fi
      if [ "$_wait_secs" -eq 0 ] || [ "$_wait_steps" -ge "$_max_steps" ]; then
        return 0
      fi
      if [ -n "$_deadline" ] && [ -n "$_now_mono" ] && [ "$_now_mono" -gt "$_deadline" ]; then
        return 0
      fi
      if sleep 0.05 2>/dev/null; then
        _wait_steps=$((_wait_steps + 1))
      else
        sleep 1 2>/dev/null || true
        _wait_steps=$((_wait_steps + 20))
      fi
    done

    if [ "$_acquired" -ne 1 ]; then
      return 0
    fi

    _rot_rc=0
    if [ ! -L "$_log" ] && [ -f "$_log" ]; then
      _size=$(get_file_size "$_log") || _size=0
      if [ "$_size" -ge "$_max_bytes" ]; then
        _rot_ok=1
        if [ "$_max_backups" -gt 0 ]; then
          if [ -L "${_log}.1" ]; then
            _rot_ok=0
          else
            _tmp="${_log}.1.tmp.$$"
            if [ -L "$_tmp" ]; then
              _rot_ok=0
            else
              rm -f "$_tmp" 2>/dev/null || true
              if ( umask 077 && cp "$_log" "$_tmp" ) 2>/dev/null && [ ! -L "$_tmp" ] && chmod 600 "$_tmp" 2>/dev/null; then
                rm -f "${_log}.${_max_backups}" 2>/dev/null || true
                _i=$((_max_backups - 1))
                while [ "$_i" -ge 1 ]; do
                  _next=$((_i + 1))
                  if [ -f "${_log}.${_i}" ] && [ ! -L "${_log}.${_i}" ]; then
                    mv -f "${_log}.${_i}" "${_log}.${_next}" 2>/dev/null || true
                  fi
                  _i=$((_i - 1))
                done
                if [ -L "${_log}.1" ] || ! mv -f "$_tmp" "${_log}.1" 2>/dev/null; then
                  rm -f "$_tmp" 2>/dev/null || true
                  _rot_ok=0
                fi
              else
                rm -f "$_tmp" 2>/dev/null || true
                _rot_ok=0
              fi
            fi
          fi
        fi
        if [ "$_rot_ok" -eq 1 ]; then
          : > "${_log}" 2>/dev/null || true
        else
          _rot_rc=1
        fi
      fi
    fi

    _bcb_release_rotate_lock "$_lock_dir" "$$" "$_lock_token"
    return "$_rot_rc"
  }
fi

# Log to the boot log and /dev/kmsg (when writable and safe).
bcb_log() {
  _bcb_msg="[BCB] $1"
  _kmsg_written=0
  if [ -n "${BCB_LOG_FILE:-}" ]; then
    if verify_trusted_log "$BCB_LOG_FILE" "$BCB_EXPECTED_UID"; then
      rotate_log "$BCB_LOG_FILE" "${BCB_LOG_MAX_BYTES:-${LOG_MAX_BYTES:-2097152}}" "${BCB_LOG_MAX_BACKUPS:-${LOG_MAX_BACKUPS:-3}}"
      ( umask 077 && printf '%s\n' "$_bcb_msg" >> "$BCB_LOG_FILE" ) 2>/dev/null
    else
      printf '%s\n' "$_bcb_msg" >&2
    fi
  elif command -v boot_log >/dev/null 2>&1; then
    boot_log "$_bcb_msg"
    if [ -n "${KMSG:-}" ] && [ "${KMSG:-}" = "${BCB_KMSG_PATH:-}" ]; then
      _kmsg_written=1
    fi
  else
    printf '%s\n' "$_bcb_msg" >&2
  fi

  if [ "$_kmsg_written" -eq 0 ] && [ -n "${BCB_KMSG_PATH:-}" ] && [ ! -L "$BCB_KMSG_PATH" ]; then
    if [ -c "$BCB_KMSG_PATH" ] && [ -w "$BCB_KMSG_PATH" ]; then
      printf '<6>%s\n' "$_bcb_msg" >> "$BCB_KMSG_PATH" 2>/dev/null || true
    elif [ "${BCB_ALLOW_REGULAR_FILE_FOR_TEST:-0}" = "1" ] && [ -f "$BCB_KMSG_PATH" ] && [ -w "$BCB_KMSG_PATH" ]; then
      printf '<6>%s\n' "$_bcb_msg" >> "$BCB_KMSG_PATH" 2>/dev/null || true
    fi
  fi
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

# Check whether a numeric UID is present in a whitespace-separated allowlist
# of numeric UIDs. Fails closed on empty, whitespace-only, or non-numeric lists.
bcb_uid_in_list() {
  _uil_uid="$1"
  _uil_allowed="$2"
  case "$_uil_uid" in
    ''|*[!0-9]*) return 1 ;;
  esac
  case "$_uil_allowed" in
    ''|*[!0-9[:space:]]*) return 1 ;;
  esac
  _uil_seen=0
  _uil_matched=0
  for _uil_cand in $_uil_allowed; do
    case "$_uil_cand" in
      ''|*[!0-9]*) return 1 ;;
    esac
    _uil_seen=1
    if [ "$_uil_uid" = "$_uil_cand" ]; then
      _uil_matched=1
    fi
  done
  [ "$_uil_seen" -eq 1 ] && [ "$_uil_matched" -eq 1 ]
}

# Requirement 3: Resolve /dev/block/bootdevice/by-name/misc and verify trusted block device.
resolve_and_verify_misc_device() {
  _link="${1:-$BCB_MISC_LINK}"
  _expected_uids="${2-$BCB_MISC_EXPECTED_UIDS}"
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
  if ! bcb_uid_in_list "$_uid" "$_expected_uids"; then
    BCB_ERR="misc target $_target owned by uid $_uid (expected ${_expected_uids:-<empty>})"
    return 1
  fi

  BCB_RESOLVED_DEV="$_target"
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
        case "$_sectors" in
          ''|*[!0-9]*) _size="" ;;
          *) _size=$((_sectors * 512)) ;;
        esac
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
  if [ "$_size" -lt "$_min" ]; then
    BCB_ERR="partition $_dev too small (${_size} bytes < ${_min} bytes)"
    return 1
  fi
  if [ "$_size" -gt "$_max" ]; then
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
  _tmp="$_backup_dir/.bcb-header-${_ts}-${_short}.$$.tmp"

  if [ -L "$_dest" ]; then
    BCB_ERR="backup destination $_dest is a symlink"
    return 1
  fi
  if [ -L "$_tmp" ]; then
    BCB_ERR="backup staging path $_tmp is a symlink"
    return 1
  fi
  rm -f "$_tmp" 2>/dev/null || true

  (umask 077 && cp "$_hdr_file" "$_tmp" 2>/dev/null) || {
    [ ! -L "$_tmp" ] && rm -f "$_tmp" 2>/dev/null || true
    BCB_ERR="failed to write BCB backup to $_tmp"
    return 1
  }
  chmod 600 "$_tmp" 2>/dev/null || {
    [ ! -L "$_tmp" ] && rm -f "$_tmp" 2>/dev/null || true
    BCB_ERR="failed to chmod 600 BCB backup $_tmp"
    return 1
  }

  if [ -L "$_tmp" ] || [ ! -f "$_tmp" ]; then
    [ ! -L "$_tmp" ] && rm -f "$_tmp" 2>/dev/null || true
    BCB_ERR="backup staging file $_tmp missing or not a regular file"
    return 1
  fi
  _bak_mode=$(get_mode "$_tmp") || {
    [ ! -L "$_tmp" ] && rm -f "$_tmp" 2>/dev/null || true
    BCB_ERR="failed to stat mode for backup staging file $_tmp"
    return 1
  }
  case "$_bak_mode" in
    600|0600) ;;
    *)
      [ ! -L "$_tmp" ] && rm -f "$_tmp" 2>/dev/null || true
      BCB_ERR="backup staging file $_tmp has unexpected mode $_bak_mode (expected 600)"
      return 1
      ;;
  esac
  _bak_len=$(get_file_size "$_tmp") || {
    [ ! -L "$_tmp" ] && rm -f "$_tmp" 2>/dev/null || true
    BCB_ERR="failed to stat backup file $_tmp"
    return 1
  }
  if [ "$_bak_len" -ne "$BCB_HEADER_BYTES" ]; then
    [ ! -L "$_tmp" ] && rm -f "$_tmp" 2>/dev/null || true
    BCB_ERR="backup file $_tmp size mismatch (got ${_bak_len}, expected ${BCB_HEADER_BYTES})"
    return 1
  fi
  _bak_sha=$(sha256_file "$_tmp") || {
    [ ! -L "$_tmp" ] && rm -f "$_tmp" 2>/dev/null || true
    BCB_ERR="failed to hash backup file $_tmp"
    return 1
  }
  if [ "$_bak_sha" != "$_before_sha" ]; then
    [ ! -L "$_tmp" ] && rm -f "$_tmp" 2>/dev/null || true
    BCB_ERR="backup SHA-256 mismatch (got ${_bak_sha}, expected ${_before_sha})"
    return 1
  fi

  if [ -L "$_dest" ]; then
    [ ! -L "$_tmp" ] && rm -f "$_tmp" 2>/dev/null || true
    BCB_ERR="backup destination $_dest is a symlink"
    return 1
  fi
  mv -f "$_tmp" "$_dest" 2>/dev/null || {
    [ ! -L "$_tmp" ] && rm -f "$_tmp" 2>/dev/null || true
    BCB_ERR="failed to move staged BCB backup $_tmp to $_dest"
    return 1
  }
  sync

  _max_backups="${BCB_MAX_BACKUPS:-10}"
  case "$_max_backups" in
    ''|*[!0-9]*) _max_backups=10 ;;
  esac
  while [ "${#_max_backups}" -gt 1 ] && [ "${_max_backups#0}" != "$_max_backups" ]; do
    _max_backups="${_max_backups#0}"
  done
  if [ "$_max_backups" -gt 0 ]; then
    _bak_count=0
    for _bf in "$_backup_dir"/bcb-header-*.bin; do
      [ -f "$_bf" ] && [ ! -L "$_bf" ] || continue
      _bak_count=$((_bak_count + 1))
    done
    if [ "$_bak_count" -gt "$_max_backups" ]; then
      _bak_excess=$((_bak_count - _max_backups))
      _bak_removed=0
      for _bf in "$_backup_dir"/bcb-header-*.bin; do
        if [ "$_bak_removed" -ge "$_bak_excess" ]; then
          break
        fi
        [ -f "$_bf" ] && [ ! -L "$_bf" ] || continue
        if [ "$_bf" = "$_dest" ]; then
          continue
        fi
        rm -f "$_bf" 2>/dev/null || true
        _bak_removed=$((_bak_removed + 1))
      done
    fi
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

  if ! resolve_and_verify_misc_device "$BCB_MISC_LINK" "$BCB_MISC_EXPECTED_UIDS" "$BCB_MISC_ALT_LINK"; then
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
