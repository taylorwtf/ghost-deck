#!/system/bin/sh
# restore-adb-keys.sh - Early post-fs-data hook to restore baked operator ADB
# public keys from Magisk overlay.d into /data/misc/adb/adb_keys.
#
# Strict POSIX /system/bin/sh compatible with Android toybox utilities.
# Fails closed on symlinks or untrusted ownership/permissions and exits cleanly
# when executed directly so Android boot and adbd startup are never blocked.
command set -o posix 2>/dev/null || true

ADB_KEYS_SRC="${ADB_KEYS_SRC:-/sbin/deck_adb_keys}"
ADB_KEYS_DIR="${ADB_KEYS_DIR:-/data/misc/adb}"
ADB_KEYS_DST="${ADB_KEYS_DST:-$ADB_KEYS_DIR/adb_keys}"
ADB_DIR_OWNER="${ADB_DIR_OWNER:-1000:2000}"
ADB_KEYS_OWNER="${ADB_KEYS_OWNER:-1000:2000}"
ADB_KEYS_SECONTEXT="${ADB_KEYS_SECONTEXT:-u:object_r:adb_keys_file:s0}"
ADB_SRC_EXPECTED_UID="${ADB_SRC_EXPECTED_UID:-0}"
ADB_TARGET_EXPECTED_UIDS="${ADB_TARGET_EXPECTED_UIDS:-0 1000}"
ADB_KEYS_KMSG_PATH="${ADB_KEYS_KMSG_PATH:-/dev/kmsg}"
TRUST_ERR=""

log_adb_restore() {
  _log_level="$1"
  _log_msg="$2"
  if command -v log >/dev/null 2>&1; then
    log -t deck_adb_keys -p "$_log_level" "$_log_msg" 2>/dev/null || true
  fi
  if [ -n "${ADB_KEYS_KMSG_PATH:-}" ] && [ ! -L "$ADB_KEYS_KMSG_PATH" ] && [ -w "$ADB_KEYS_KMSG_PATH" ]; then
    if [ -c "$ADB_KEYS_KMSG_PATH" ] || [ -f "$ADB_KEYS_KMSG_PATH" ]; then
      printf '[ADB-KEYS] %s\n' "$_log_msg" >> "$ADB_KEYS_KMSG_PATH" 2>/dev/null || true
    fi
  fi
  printf '[ADB-KEYS] %s\n' "$_log_msg" >&2
}

# Portable lstat helpers supporting Toybox, BusyBox, GNU coreutils (-c) and BSD (-f).
# Uses lstat semantics (does not follow symlinks). Fails closed on unexpected output.
get_uid() {
  _gu_path="$1"
  _gu_out=$(stat -c '%u' "$_gu_path" 2>/dev/null) || _gu_out=$(stat -f '%u' "$_gu_path" 2>/dev/null) || return 1
  case "$_gu_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_gu_out"
}

get_gid() {
  _gg_path="$1"
  _gg_out=$(stat -c '%g' "$_gg_path" 2>/dev/null) || _gg_out=$(stat -f '%g' "$_gg_path" 2>/dev/null) || return 1
  case "$_gg_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_gg_out"
}

get_mode() {
  _gm_path="$1"
  _gm_out=$(stat -c '%a' "$_gm_path" 2>/dev/null) || _gm_out=$(stat -f '%Lp' "$_gm_path" 2>/dev/null) || return 1
  case "$_gm_out" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%s\n' "$_gm_out"
}

uid_in_list() {
  _uil_uid="$1"
  _uil_allowed="$2"
  for _uil_cand in $_uil_allowed; do
    if [ "$_uil_uid" = "$_uil_cand" ]; then
      return 0
    fi
  done
  return 1
}

verify_trusted_dir() {
  _vtd_dir="$1"
  _vtd_allowed="${2:-0}"
  TRUST_ERR=""

  if [ -z "$_vtd_dir" ]; then
    TRUST_ERR="empty directory path"
    return 1
  fi
  if [ -L "$_vtd_dir" ]; then
    TRUST_ERR="directory $_vtd_dir is a symlink"
    return 1
  fi
  if [ ! -d "$_vtd_dir" ]; then
    TRUST_ERR="directory $_vtd_dir does not exist"
    return 1
  fi

  _vtd_uid=$(get_uid "$_vtd_dir") || {
    TRUST_ERR="failed to stat uid for directory $_vtd_dir"
    return 1
  }
  if ! uid_in_list "$_vtd_uid" "$_vtd_allowed"; then
    TRUST_ERR="directory $_vtd_dir owned by uid $_vtd_uid (expected $_vtd_allowed)"
    return 1
  fi

  _vtd_mode=$(get_mode "$_vtd_dir") || {
    TRUST_ERR="failed to stat mode for directory $_vtd_dir"
    return 1
  }
  case "$_vtd_mode" in
    *[2367]?|*[2367])
      TRUST_ERR="directory $_vtd_dir has unsafe mode $_vtd_mode (group/world-writable)"
      return 1
      ;;
  esac

  return 0
}

verify_trusted_source() {
  _vts_src="$1"
  _vts_uid="${2:-$ADB_SRC_EXPECTED_UID}"
  TRUST_ERR=""

  if [ -z "$_vts_src" ]; then
    TRUST_ERR="empty source path"
    return 1
  fi

  _vts_parent=$(dirname "$_vts_src")
  if ! verify_trusted_dir "$_vts_parent" "$_vts_uid"; then
    TRUST_ERR="source parent $TRUST_ERR"
    return 1
  fi

  if [ -L "$_vts_src" ]; then
    TRUST_ERR="source $_vts_src is a symlink"
    return 1
  fi
  if [ ! -f "$_vts_src" ]; then
    TRUST_ERR="source $_vts_src is not a regular file"
    return 1
  fi
  if [ ! -r "$_vts_src" ]; then
    TRUST_ERR="source $_vts_src is not readable"
    return 1
  fi

  _vts_fuid=$(get_uid "$_vts_src") || {
    TRUST_ERR="failed to stat uid for source $_vts_src"
    return 1
  }
  if ! uid_in_list "$_vts_fuid" "$_vts_uid"; then
    TRUST_ERR="source $_vts_src owned by uid $_vts_fuid (expected $_vts_uid)"
    return 1
  fi

  _vts_mode=$(get_mode "$_vts_src") || {
    TRUST_ERR="failed to stat mode for source $_vts_src"
    return 1
  }
  case "$_vts_mode" in
    *[2367]?|*[2367])
      TRUST_ERR="source $_vts_src has unsafe mode $_vts_mode (group/world-writable)"
      return 1
      ;;
  esac

  return 0
}

verify_trusted_adb_keys_target() {
  _vtk_dst="$1"
  _vtk_allowed="${2:-$ADB_TARGET_EXPECTED_UIDS}"
  TRUST_ERR=""

  if [ -z "$_vtk_dst" ]; then
    TRUST_ERR="empty target path"
    return 1
  fi

  # Check symlink before existence so dangling symlinks are also rejected.
  if [ -L "$_vtk_dst" ]; then
    TRUST_ERR="target $_vtk_dst is a symlink"
    return 1
  fi

  if [ -e "$_vtk_dst" ]; then
    if [ ! -f "$_vtk_dst" ]; then
      TRUST_ERR="target $_vtk_dst is not a regular file"
      return 1
    fi
    _vtk_uid=$(get_uid "$_vtk_dst") || {
      TRUST_ERR="failed to stat uid for target $_vtk_dst"
      return 1
    }
    if ! uid_in_list "$_vtk_uid" "$_vtk_allowed"; then
      TRUST_ERR="target $_vtk_dst owned by uid $_vtk_uid (expected $_vtk_allowed)"
      return 1
    fi
    _vtk_mode=$(get_mode "$_vtk_dst") || {
      TRUST_ERR="failed to stat mode for target $_vtk_dst"
      return 1
    }
    case "$_vtk_mode" in
      *[2367]?|*[2367])
        TRUST_ERR="target $_vtk_dst has unsafe mode $_vtk_mode (group/world-writable)"
        return 1
        ;;
    esac
  fi

  return 0
}

ensure_adb_dir() {
  _ead_dir="$1"
  _ead_allowed="${2:-$ADB_TARGET_EXPECTED_UIDS}"
  TRUST_ERR=""

  if [ -z "$_ead_dir" ]; then
    TRUST_ERR="empty adb directory path"
    return 1
  fi

  _ead_parent=$(dirname "$_ead_dir")
  if [ -L "$_ead_parent" ]; then
    TRUST_ERR="adb parent directory $_ead_parent is a symlink"
    return 1
  fi
  if [ ! -d "$_ead_parent" ]; then
    TRUST_ERR="adb parent directory $_ead_parent does not exist"
    return 1
  fi

  if [ -L "$_ead_dir" ]; then
    TRUST_ERR="directory $_ead_dir is a symlink"
    return 1
  fi

  if [ ! -e "$_ead_dir" ]; then
    mkdir "$_ead_dir" 2>/dev/null || {
      TRUST_ERR="failed to create directory $_ead_dir"
      return 1
    }
    chown "$ADB_DIR_OWNER" "$_ead_dir" 2>/dev/null || {
      TRUST_ERR="failed to chown $ADB_DIR_OWNER on $_ead_dir"
      return 1
    }
    chmod 02750 "$_ead_dir" 2>/dev/null || {
      TRUST_ERR="failed to chmod 02750 on $_ead_dir"
      return 1
    }
    if command -v restorecon >/dev/null 2>&1; then
      restorecon "$_ead_dir" 2>/dev/null || true
    fi
    verify_trusted_dir "$_ead_dir" "$_ead_allowed" || return 1
  else
    verify_trusted_dir "$_ead_dir" "$_ead_allowed" || return 1

    _ead_cur_uid=$(get_uid "$_ead_dir") || {
      TRUST_ERR="failed to stat uid for directory $_ead_dir"
      return 1
    }
    _ead_cur_gid=$(get_gid "$_ead_dir") || {
      TRUST_ERR="failed to stat gid for directory $_ead_dir"
      return 1
    }
    _ead_cur_mode=$(get_mode "$_ead_dir") || {
      TRUST_ERR="failed to stat mode for directory $_ead_dir"
      return 1
    }

    _ead_want_uid="${ADB_DIR_OWNER%%:*}"
    _ead_want_gid="${ADB_DIR_OWNER#*:}"
    _ead_meta_updated=0
    _ead_chowned=0

    if [ "$_ead_cur_uid" != "$_ead_want_uid" ] || [ "$_ead_cur_gid" != "$_ead_want_gid" ]; then
      chown "$ADB_DIR_OWNER" "$_ead_dir" 2>/dev/null || {
        TRUST_ERR="failed to chown $ADB_DIR_OWNER on $_ead_dir"
        return 1
      }
      _ead_chowned=1
      _ead_meta_updated=1
    fi

    _ead_need_chmod=0
    if [ "$_ead_chowned" -eq 1 ]; then
      _ead_need_chmod=1
    elif [ "$_ead_cur_mode" != "2750" ] && [ "$_ead_cur_mode" != "02750" ]; then
      _ead_need_chmod=1
    fi
    if [ "$_ead_need_chmod" -eq 1 ]; then
      chmod 02750 "$_ead_dir" 2>/dev/null || {
        TRUST_ERR="failed to chmod 02750 on $_ead_dir"
        return 1
      }
      _ead_meta_updated=1
    fi

    if command -v restorecon >/dev/null 2>&1; then
      restorecon "$_ead_dir" 2>/dev/null || true
    fi

    if [ "$_ead_meta_updated" -eq 1 ]; then
      sync 2>/dev/null || true
    fi
  fi

  return 0
}

# Exact line membership check using pure POSIX sh (immune to regex metacharacters
# in base64 keys and GNU-only grep flags).
key_present_in_file() {
  _kpf_needle="$1"
  _kpf_file="$2"
  _kpf_cr=$(printf '\r')

  [ -f "$_kpf_file" ] || return 1
  while IFS= read -r _kpf_line || [ -n "$_kpf_line" ]; do
    _kpf_line="${_kpf_line%"$_kpf_cr"}"
    if [ "$_kpf_line" = "$_kpf_needle" ]; then
      return 0
    fi
  done < "$_kpf_file"
  return 1
}

apply_adb_keys_selinux() {
  _ase_dst="$1"
  if command -v chcon >/dev/null 2>&1; then
    chcon "$ADB_KEYS_SECONTEXT" "$_ase_dst" 2>/dev/null || \
      log_adb_restore w "chcon $ADB_KEYS_SECONTEXT failed on $_ase_dst"
  fi
  if command -v restorecon >/dev/null 2>&1; then
    restorecon "$_ase_dst" 2>/dev/null || \
      log_adb_restore w "restorecon failed on $_ase_dst"
  fi
}

apply_adb_keys_perms() {
  _ap_file="$1"
  chmod 0640 "$_ap_file" 2>/dev/null || {
    TRUST_ERR="failed to chmod 0640 on $_ap_file"
    return 1
  }
  chown "$ADB_KEYS_OWNER" "$_ap_file" 2>/dev/null || {
    TRUST_ERR="failed to chown $ADB_KEYS_OWNER on $_ap_file"
    return 1
  }
  return 0
}

restore_adb_keys() {
  _rak_src="${1:-$ADB_KEYS_SRC}"
  _rak_dir="${2:-$ADB_KEYS_DIR}"
  _rak_dst="${3:-$_rak_dir/adb_keys}"
  _rak_src_uid="${4:-$ADB_SRC_EXPECTED_UID}"
  _rak_target_uids="${5:-$ADB_TARGET_EXPECTED_UIDS}"
  _rak_cr=$(printf '\r')
  TRUST_ERR=""

  verify_trusted_source "$_rak_src" "$_rak_src_uid" || return 1
  ensure_adb_dir "$_rak_dir" "$_rak_target_uids" || return 1
  verify_trusted_adb_keys_target "$_rak_dst" "$_rak_target_uids" || return 1

  # Verify source has at least one non-empty, non-comment key line and check if
  # every baked key is already present in an existing target file.
  _rak_valid=0
  _rak_missing=0
  while IFS= read -r _rak_line || [ -n "$_rak_line" ]; do
    _rak_line="${_rak_line%"$_rak_cr"}"
    case "$_rak_line" in
      ''|'#'*) continue ;;
    esac
    _rak_valid=$((_rak_valid + 1))
    if [ ! -e "$_rak_dst" ] || ! key_present_in_file "$_rak_line" "$_rak_dst"; then
      _rak_missing=$((_rak_missing + 1))
    fi
  done < "$_rak_src"

  if [ "$_rak_valid" -eq 0 ]; then
    TRUST_ERR="source $_rak_src contains no valid ADB public keys"
    return 1
  fi

  # Idempotent fast path: all baked keys are already present.
  if [ -e "$_rak_dst" ] && [ "$_rak_missing" -eq 0 ]; then
    _rak_meta_updated=0
    _rak_cur_mode=$(get_mode "$_rak_dst") || _rak_cur_mode=""
    if [ "$_rak_cur_mode" != "640" ] && [ "$_rak_cur_mode" != "0640" ]; then
      chmod 0640 "$_rak_dst" 2>/dev/null || {
        TRUST_ERR="failed to chmod 0640 on $_rak_dst"
        return 1
      }
      _rak_meta_updated=1
    fi
    _rak_want_uid="${ADB_KEYS_OWNER%%:*}"
    _rak_want_gid="${ADB_KEYS_OWNER#*:}"
    _rak_cur_uid=$(get_uid "$_rak_dst") || _rak_cur_uid=""
    _rak_cur_gid=$(get_gid "$_rak_dst") || _rak_cur_gid=""
    if [ "$_rak_cur_uid" != "$_rak_want_uid" ] || [ "$_rak_cur_gid" != "$_rak_want_gid" ]; then
      chown "$ADB_KEYS_OWNER" "$_rak_dst" 2>/dev/null || {
        TRUST_ERR="failed to chown $ADB_KEYS_OWNER on $_rak_dst"
        return 1
      }
      _rak_meta_updated=1
    fi
    apply_adb_keys_selinux "$_rak_dst"
    if [ "$_rak_meta_updated" -eq 1 ]; then
      sync 2>/dev/null || true
    fi
    return 0
  fi

  # Atomic merge via sibling temporary file in $_rak_dir.
  _rak_tmp="$_rak_dir/.adb_keys.tmp.$$"
  if [ -L "$_rak_tmp" ]; then
    TRUST_ERR="temporary path $_rak_tmp is a symlink"
    return 1
  fi

  _rak_umask=$(umask)
  umask 077
  : > "$_rak_tmp" 2>/dev/null || {
    umask "$_rak_umask"
    TRUST_ERR="failed to create temporary file $_rak_tmp"
    return 1
  }
  umask "$_rak_umask"

  # Preserve existing authorized keys if target exists.
  if [ -f "$_rak_dst" ]; then
    while IFS= read -r _rak_existing || [ -n "$_rak_existing" ]; do
      _rak_existing="${_rak_existing%"$_rak_cr"}"
      case "$_rak_existing" in
        '') continue ;;
      esac
      printf '%s\n' "$_rak_existing" >> "$_rak_tmp" || {
        rm -f "$_rak_tmp"
        TRUST_ERR="failed to copy existing keys to $_rak_tmp"
        return 1
      }
    done < "$_rak_dst"
  fi

  # Append any missing baked keys without duplicating lines.
  while IFS= read -r _rak_key || [ -n "$_rak_key" ]; do
    _rak_key="${_rak_key%"$_rak_cr"}"
    case "$_rak_key" in
      ''|'#'*) continue ;;
    esac
    if ! key_present_in_file "$_rak_key" "$_rak_tmp"; then
      printf '%s\n' "$_rak_key" >> "$_rak_tmp" || {
        rm -f "$_rak_tmp"
        TRUST_ERR="failed to append baked key to $_rak_tmp"
        return 1
      }
    fi
  done < "$_rak_src"

  if ! apply_adb_keys_perms "$_rak_tmp"; then
    rm -f "$_rak_tmp"
    return 1
  fi

  # Re-verify target is not a symlink immediately before atomic rename.
  if [ -L "$_rak_dst" ]; then
    rm -f "$_rak_tmp"
    TRUST_ERR="target $_rak_dst became a symlink before replace"
    return 1
  fi

  mv -f "$_rak_tmp" "$_rak_dst" 2>/dev/null || {
    rm -f "$_rak_tmp"
    TRUST_ERR="failed to atomically replace $_rak_dst"
    return 1
  }

  apply_adb_keys_selinux "$_rak_dst"
  sync 2>/dev/null || true
  return 0
}

main() {
  _main_src="${1:-$ADB_KEYS_SRC}"
  if restore_adb_keys "$_main_src" "$ADB_KEYS_DIR" "$ADB_KEYS_DST"; then
    log_adb_restore i "restored ADB keys from $_main_src to $ADB_KEYS_DST"
  else
    log_adb_restore e "REFUSED ADB key restore: $TRUST_ERR"
  fi
  # Always exit 0 when invoked at boot so post-fs-data and adbd are never blocked.
  exit 0
}

if [ "${ADB_KEYS_RESTORE_LIB_ONLY:-0}" != "1" ] && [ "${LIB_ONLY:-0}" != "1" ]; then
  main "$@"
fi
