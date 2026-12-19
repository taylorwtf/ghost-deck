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
PIL_REMOUNT_RO_RETRIES="${PIL_REMOUNT_RO_RETRIES:-5}"
PIL_REMOUNT_RO_DELAY="${PIL_REMOUNT_RO_DELAY:-0.2}"

PIL_SEGMENTS="a506_zap.mdt a506_zap.b00 a506_zap.b01 a506_zap.b02"
PIL_ERR=""
PIL_LAST_STATUS=""
_PIL_ACTIVE_TARGET_DIR=""
_PIL_ACTIVE_ROLLBACK_DIR=""
_PIL_IN_TRAP=0

# Portable stat helpers supporting Toybox, BusyBox, GNU coreutils (-c) and BSD (-f).
# Uses lstat semantics (does not follow symlinks). Fails closed on unexpected output.
pil_get_uid() {
  _uid_path="$1"
  _uid_out=$(stat -c '%u' "$_uid_path" 2>/dev/null) || _uid_out=$(stat -f '%u' "$_uid_path" 2>/dev/null) || return 1
  case "$_uid_out" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_uid_out"
}

pil_get_mode() {
  _mode_path="$1"
  _mode_out=$(stat -c '%a' "$_mode_path" 2>/dev/null) || _mode_out=$(stat -f '%Lp' "$_mode_path" 2>/dev/null) || return 1
  case "$_mode_out" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%s\n' "$_mode_out"
}

pil_verify_trusted_dir() {
  _td_dir="$1"
  _td_expected_uid="${2:-$PIL_EXPECTED_UID}"
  PIL_ERR=""

  if [ -z "$_td_dir" ]; then
    PIL_ERR="empty directory path"
    return 1
  fi
  if [ -L "$_td_dir" ]; then
    PIL_ERR="directory $_td_dir is a symlink"
    return 1
  fi
  if [ ! -d "$_td_dir" ]; then
    PIL_ERR="directory $_td_dir does not exist"
    return 1
  fi

  _td_uid=$(pil_get_uid "$_td_dir") || {
    PIL_ERR="failed to stat uid for directory $_td_dir"
    return 1
  }
  if [ "$_td_uid" != "$_td_expected_uid" ]; then
    PIL_ERR="directory $_td_dir owned by uid $_td_uid (expected $_td_expected_uid)"
    return 1
  fi

  _td_mode=$(pil_get_mode "$_td_dir") || {
    PIL_ERR="failed to stat mode for directory $_td_dir"
    return 1
  }
  if [ $(( (0$_td_mode) & 0022 )) -ne 0 ]; then
    PIL_ERR="directory $_td_dir has unsafe mode $_td_mode (group/world-writable)"
    return 1
  fi

  return 0
}

pil_verify_trusted_file() {
  _tf_file="$1"
  _tf_expected_uid="${2:-$PIL_EXPECTED_UID}"
  PIL_ERR=""

  if [ -z "$_tf_file" ]; then
    PIL_ERR="empty file path"
    return 1
  fi

  _tf_parent=$(dirname "$_tf_file")
  if ! pil_verify_trusted_dir "$_tf_parent" "$_tf_expected_uid"; then
    PIL_ERR="parent $PIL_ERR"
    return 1
  fi

  if [ -L "$_tf_file" ]; then
    PIL_ERR="file $_tf_file is a symlink"
    return 1
  fi
  if [ ! -f "$_tf_file" ]; then
    PIL_ERR="file $_tf_file is not a regular file"
    return 1
  fi

  _tf_uid=$(pil_get_uid "$_tf_file") || {
    PIL_ERR="failed to stat uid for file $_tf_file"
    return 1
  }
  if [ "$_tf_uid" != "$_tf_expected_uid" ]; then
    PIL_ERR="file $_tf_file owned by uid $_tf_uid (expected $_tf_expected_uid)"
    return 1
  fi

  _tf_mode=$(pil_get_mode "$_tf_file") || {
    PIL_ERR="failed to stat mode for file $_tf_file"
    return 1
  }
  if [ $(( (0$_tf_mode) & 0022 )) -ne 0 ]; then
    PIL_ERR="file $_tf_file has unsafe mode $_tf_mode (group/world-writable)"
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

# Size-bounded POSIX log rotation (never follows symlinks for log or backups).
pil_rotate_log() {
  _rl_log="$1"
  _rl_max_bytes="${2:-$PIL_BOOT_LOG_MAX_BYTES}"
  _rl_max_backups="${3:-$PIL_BOOT_LOG_MAX_BACKUPS}"

  [ -n "$_rl_log" ] || return 0
  [ ! -L "$_rl_log" ] && [ -f "$_rl_log" ] || return 0
  case "$_rl_max_bytes" in
    ''|*[!0-9]*) return 0 ;;
  esac
  [ "$_rl_max_bytes" -gt 0 ] || return 0
  case "$_rl_max_backups" in
    ''|*[!0-9]*) _rl_max_backups=3 ;;
  esac

  _rl_size=$(pil_get_size "$_rl_log") || return 0
  if [ "$_rl_size" -lt "$_rl_max_bytes" ]; then
    return 0
  fi

  if [ "$_rl_max_backups" -gt 0 ]; then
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
    if [ ! -L "${_rl_log}.1" ]; then
      rm -f "${_rl_log}.1" 2>/dev/null || true
      cp "${_rl_log}" "${_rl_log}.1" 2>/dev/null && chmod 600 "${_rl_log}.1" 2>/dev/null || true
    fi
  fi
  : > "${_rl_log}" 2>/dev/null || true
  return 0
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

  if [ -n "${PIL_BOOT_LOG:-}" ] && [ ! -L "$PIL_BOOT_LOG" ]; then
    _lg_parent=$(dirname "$PIL_BOOT_LOG")
    if pil_verify_trusted_dir "$_lg_parent" "$PIL_EXPECTED_UID" 2>/dev/null; then
      if [ ! -e "$PIL_BOOT_LOG" ] || [ -f "$PIL_BOOT_LOG" ]; then
        pil_rotate_log "$PIL_BOOT_LOG" "$PIL_BOOT_LOG_MAX_BYTES" "$PIL_BOOT_LOG_MAX_BACKUPS"
        printf '%s\n' "$_lg_line" >> "$PIL_BOOT_LOG" 2>/dev/null || true
      fi
    fi
  fi
}

pil_write_status() {
  _ws_status="$1"
  _ws_detail="${2:-}"
  PIL_LAST_STATUS="$_ws_status"
  if [ -n "${PIL_STATUS_FILE:-}" ] && [ ! -L "$PIL_STATUS_FILE" ]; then
    _ws_parent=$(dirname "$PIL_STATUS_FILE")
    if pil_verify_trusted_dir "$_ws_parent" "$PIL_EXPECTED_UID" 2>/dev/null; then
      _ws_tmp="${PIL_STATUS_FILE}.tmp.$$"
      rm -f "$_ws_tmp" 2>/dev/null || true
      if printf 'status=%s detail=%s\n' "$_ws_status" "$_ws_detail" > "$_ws_tmp" 2>/dev/null; then
        chmod 0644 "$_ws_tmp" 2>/dev/null || true
        mv -f "$_ws_tmp" "$PIL_STATUS_FILE" 2>/dev/null || rm -f "$_ws_tmp" 2>/dev/null || true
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

pil_mount_opts() {
  _mo_mount="${1:-$PIL_FIRMWARE_MOUNT}"
  _mo_found=""
  if [ -z "$_mo_mount" ] || [ -z "${PIL_PROC_MOUNTS:-}" ] || [ ! -f "$PIL_PROC_MOUNTS" ] || [ ! -r "$PIL_PROC_MOUNTS" ]; then
    return 1
  fi
  while IFS=' ' read -r _mo_dev _mo_mp _mo_type _mo_opts _mo_rest || [ -n "$_mo_dev" ]; do
    if [ "$_mo_mp" = "$_mo_mount" ] && [ -n "$_mo_opts" ]; then
      _mo_found="$_mo_opts"
    fi
  done < "$PIL_PROC_MOUNTS"
  if [ -z "$_mo_found" ]; then
    return 1
  fi
  printf '%s\n' "$_mo_found"
  return 0
}

pil_remount_firmware() {
  _rm_mode="$1"
  PIL_ERR=""
  if [ "$_rm_mode" != "rw" ] && [ "$_rm_mode" != "ro" ]; then
    PIL_ERR="invalid remount mode: $_rm_mode"
    return 1
  fi

  _rm_max_attempts=1
  if [ "$_rm_mode" = "ro" ]; then
    _rm_max_attempts="${PIL_REMOUNT_RO_RETRIES:-5}"
    case "$_rm_max_attempts" in
      ''|*[!0-9]*) _rm_max_attempts=5 ;;
    esac
    if [ "$_rm_max_attempts" -lt 1 ]; then
      _rm_max_attempts=1
    fi
  fi

  _rm_attempt=0
  _rm_last_err=""
  while [ "$_rm_attempt" -lt "$_rm_max_attempts" ]; do
    _rm_attempt=$((_rm_attempt + 1))
    _rm_err_out=$("$PIL_MOUNT_BIN" -o "remount,$_rm_mode" "$PIL_FIRMWARE_MOUNT" 2>&1 >/dev/null)
    _rm_rc=$?
    _rm_err_clean=$(printf '%s' "$_rm_err_out" | tr '\r\n' '  ')
    while :; do
      case "$_rm_err_clean" in
        ' '*) _rm_err_clean="${_rm_err_clean# }" ;;
        *' ') _rm_err_clean="${_rm_err_clean% }" ;;
        *) break ;;
      esac
    done

    if [ "$_rm_rc" -eq 0 ]; then
      if _rm_opts=$(pil_mount_opts "$PIL_FIRMWARE_MOUNT"); then
        case ",$_rm_opts," in
          *",$_rm_mode,"*)
            PIL_ERR=""
            return 0
            ;;
          *)
            _rm_last_err="mount exited 0 but $PIL_PROC_MOUNTS options are '$_rm_opts' (expected $_rm_mode)"
            ;;
        esac
      else
        PIL_ERR=""
        return 0
      fi
    else
      if [ -n "$_rm_err_clean" ]; then
        _rm_last_err="$_rm_err_clean"
      else
        _rm_last_err="exit code $_rm_rc"
      fi
    fi

    if [ "$_rm_attempt" -lt "$_rm_max_attempts" ]; then
      pil_log "WARN_REMOUNT_RO_RETRY: attempt $_rm_attempt/$_rm_max_attempts failed for $PIL_FIRMWARE_MOUNT ($_rm_last_err)"
      if [ -n "${PIL_REMOUNT_RO_DELAY:-}" ] && [ "$PIL_REMOUNT_RO_DELAY" != "0" ]; then
        sleep "$PIL_REMOUNT_RO_DELAY" 2>/dev/null || sleep 1 2>/dev/null || true
      fi
      if [ -n "${PIL_SYNC_BIN:-}" ]; then
        "$PIL_SYNC_BIN" 2>/dev/null || true
      fi
    fi
  done

  if [ "$_rm_mode" = "ro" ] && [ "$_rm_max_attempts" -gt 1 ]; then
    PIL_ERR="failed to remount $PIL_FIRMWARE_MOUNT as $_rm_mode after $_rm_attempt attempts${_rm_last_err:+: $_rm_last_err}"
  else
    PIL_ERR="failed to remount $PIL_FIRMWARE_MOUNT as $_rm_mode${_rm_last_err:+: $_rm_last_err}"
  fi
  return 1
}

# Sweep pre-existing regular orphan temp/backup/rollback files on rw entry without following symlinks.
pil_sweep_orphans() {
  _so_dir="$1"
  if [ -z "$_so_dir" ] || [ -L "$_so_dir" ] || [ ! -d "$_so_dir" ]; then
    return 0
  fi
  for _so_path in "$_so_dir"/.a506_zap.*.tmp.* "$_so_dir"/.a506_zap.*.bak.* "$_so_dir"/.a506_zap.*.rb.*; do
    if [ -L "$_so_path" ]; then
      pil_log "WARN_ORPHAN_SYMLINK: skipping symlinked orphan $_so_path"
      continue
    fi
    if [ ! -f "$_so_path" ]; then
      continue
    fi
    if rm -f "$_so_path" 2>/dev/null; then
      pil_log "ORPHAN_REMOVED: removed stale file $_so_path"
    else
      pil_log "WARN_ORPHAN_REMOVE: failed to remove stale file $_so_path"
    fi
  done
  return 0
}

# Sweep stale off-partition rollback directories under $PIL_STAGE_DIR without following symlinks.
pil_sweep_stale_rollbacks() {
  _sr_stage_dir="$1"
  if [ -z "$_sr_stage_dir" ] || [ -L "$_sr_stage_dir" ] || [ ! -d "$_sr_stage_dir" ]; then
    return 0
  fi
  for _sr_dir in "$_sr_stage_dir"/.rollback.*; do
    if [ -L "$_sr_dir" ]; then
      pil_log "WARN_ROLLBACK_SYMLINK: skipping symlinked rollback path $_sr_dir"
      continue
    fi
    if [ ! -d "$_sr_dir" ]; then
      continue
    fi
    if rm -rf "$_sr_dir" 2>/dev/null; then
      pil_log "ROLLBACK_CLEANED: removed stale rollback dir $_sr_dir"
    else
      pil_log "WARN_ROLLBACK_CLEAN: failed to remove stale rollback dir $_sr_dir"
    fi
  done
  return 0
}

# Signal cleanup handler registered while /firmware is mounted read-write.
pil_restore_cleanup_trap() {
  _tr_sig="${1:-TERM}"
  if [ "${_PIL_IN_TRAP:-0}" -eq 1 ]; then
    return 0
  fi
  _PIL_IN_TRAP=1
  trap '' INT TERM HUP

  if [ -n "${_PIL_ACTIVE_TARGET_DIR:-}" ] && [ ! -L "$_PIL_ACTIVE_TARGET_DIR" ] && [ -d "$_PIL_ACTIVE_TARGET_DIR" ]; then
    for _tr_seg in $PIL_SEGMENTS; do
      _tr_tmp="$_PIL_ACTIVE_TARGET_DIR/.${_tr_seg}.tmp.$$"
      _tr_rb="$_PIL_ACTIVE_TARGET_DIR/.${_tr_seg}.rb.$$"
      if [ ! -L "$_tr_tmp" ]; then
        rm -f "$_tr_tmp" 2>/dev/null || true
      fi
      if [ ! -L "$_tr_rb" ]; then
        rm -f "$_tr_rb" 2>/dev/null || true
      fi
    done
  fi

  if [ -n "${_PIL_ACTIVE_ROLLBACK_DIR:-}" ] && [ ! -L "$_PIL_ACTIVE_ROLLBACK_DIR" ] && [ -d "$_PIL_ACTIVE_ROLLBACK_DIR" ]; then
    rm -rf "$_PIL_ACTIVE_ROLLBACK_DIR" 2>/dev/null || true
  fi
  _PIL_ACTIVE_ROLLBACK_DIR=""
  _PIL_ACTIVE_TARGET_DIR=""

  if [ -n "${PIL_SYNC_BIN:-}" ]; then
    "$PIL_SYNC_BIN" 2>/dev/null || true
  fi

  if pil_remount_firmware ro; then
    _tr_msg="interrupted by SIG${_tr_sig} during restore; cleaned up and remounted $PIL_FIRMWARE_MOUNT ro"
  else
    _tr_ro_err="$PIL_ERR"
    _tr_msg="interrupted by SIG${_tr_sig} during restore; $_tr_ro_err"
  fi

  pil_log "FAIL_RESTORE: $_tr_msg"
  pil_write_status "FAIL_RESTORE" "$_tr_msg"
  PIL_ERR="$_tr_msg"

  case "$_tr_sig" in
    HUP)  exit 129 ;;
    INT)  exit 130 ;;
    TERM) exit 143 ;;
    *)    exit 1 ;;
  esac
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

  _PIL_IN_TRAP=0
  _PIL_ACTIVE_TARGET_DIR="$_rs_target_dir"
  _PIL_ACTIVE_ROLLBACK_DIR=""
  trap 'pil_restore_cleanup_trap INT' INT
  trap 'pil_restore_cleanup_trap TERM' TERM
  trap 'pil_restore_cleanup_trap HUP' HUP

  # Sweep pre-existing orphans on /firmware/image and stale rollback dirs on /data.
  pil_sweep_orphans "$_rs_target_dir"
  pil_sweep_stale_rollbacks "$_rs_stage_dir"

  _rs_failed=0
  _rs_fail_reason=""
  _rs_rollback_dir=""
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

  # Phase 2a: Back up existing live segments into a private 0700 directory under $PIL_STAGE_DIR (/data).
  if [ "$_rs_failed" -eq 0 ]; then
    _rs_rollback_dir="$_rs_stage_dir/.rollback.$$"
    if [ -L "$_rs_rollback_dir" ]; then
      _rs_failed=1
      _rs_fail_reason="rollback path $_rs_rollback_dir is a symlink"
      _rs_rollback_dir=""
    else
      if [ -e "$_rs_rollback_dir" ]; then
        rm -rf "$_rs_rollback_dir" 2>/dev/null || true
      fi
      if ! mkdir -m 0700 "$_rs_rollback_dir" 2>/dev/null || ! chmod 0700 "$_rs_rollback_dir" 2>/dev/null; then
        _rs_failed=1
        _rs_fail_reason="failed to create private rollback dir $_rs_rollback_dir"
        rm -rf "$_rs_rollback_dir" 2>/dev/null || true
        _rs_rollback_dir=""
      else
        _PIL_ACTIVE_ROLLBACK_DIR="$_rs_rollback_dir"
      fi
    fi

    if [ "$_rs_failed" -eq 0 ]; then
      for _rs_seg in $PIL_SEGMENTS; do
        _rs_dst="$_rs_target_dir/$_rs_seg"
        _rs_bak="$_rs_rollback_dir/$_rs_seg"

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
  fi

  # Phase 2b: Commit all staged files into live paths, rolling back from /data on any move failure.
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
        _rs_bak="$_rs_rollback_dir/$_rs_seg"
        _rs_rb_tmp="$_rs_target_dir/.${_rs_seg}.rb.$$"
        if [ -n "$_rs_rollback_dir" ] && [ -f "$_rs_bak" ] && [ ! -L "$_rs_bak" ]; then
          rm -f "$_rs_rb_tmp" 2>/dev/null || true
          if cp "$_rs_bak" "$_rs_rb_tmp" 2>/dev/null && "$PIL_MV_BIN" -f "$_rs_rb_tmp" "$_rs_dst" 2>/dev/null; then
            :
          elif cp "$_rs_bak" "$_rs_dst" 2>/dev/null; then
            rm -f "$_rs_rb_tmp" 2>/dev/null || true
          else
            rm -f "$_rs_rb_tmp" 2>/dev/null || true
            pil_log "WARN_ROLLBACK: failed to restore backup $_rs_bak to $_rs_dst"
          fi
        else
          rm -f "$_rs_dst" 2>/dev/null || true
        fi
      done
    fi
  fi

  # Phase 2c: Clean up all temporary files on /firmware and rollback backups on /data before remounting ro.
  for _rs_seg in $PIL_SEGMENTS; do
    rm -f "$_rs_target_dir/.${_rs_seg}.tmp.$$" "$_rs_target_dir/.${_rs_seg}.rb.$$" 2>/dev/null || true
  done
  if [ -n "$_rs_rollback_dir" ] && [ ! -L "$_rs_rollback_dir" ] && [ -d "$_rs_rollback_dir" ]; then
    rm -rf "$_rs_rollback_dir" 2>/dev/null || true
  fi
  _PIL_ACTIVE_ROLLBACK_DIR=""

  # Phase 2d: Run best-effort restorecon on committed segments.
  if [ "$_rs_failed" -eq 0 ] && command -v "$PIL_RESTORECON_BIN" >/dev/null 2>&1; then
    for _rs_seg in $PIL_SEGMENTS; do
      "$PIL_RESTORECON_BIN" "$_rs_target_dir/$_rs_seg" 2>/dev/null || true
    done
  fi

  if [ -n "${PIL_SYNC_BIN:-}" ]; then
    "$PIL_SYNC_BIN" 2>/dev/null || true
  fi

  _rs_ro_rc=0
  _rs_ro_err=""
  if ! pil_remount_firmware ro; then
    _rs_ro_rc=1
    _rs_ro_err="$PIL_ERR"
  fi

  trap - INT TERM HUP
  _PIL_ACTIVE_TARGET_DIR=""
  _PIL_ACTIVE_ROLLBACK_DIR=""

  if [ "$_rs_ro_rc" -ne 0 ]; then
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
