#!/bin/sh
# flash-modem.sh - Host post-flash wrapper for TB-X704V modem partition updates.
# Guides fastboot modem flashing, warns about the Adreno 506 (a506_zap) PIL
# dependency, validates offline manifest inputs, and verifies the on-device
# staged msm-variant a506_zap bundle and post-fs-data.d hook via adb.
#
# Never relies on `adb shell dd` block hashing (unreliable on TB-X704V); hashes
# only local offline files and regular staged files on device.

ADB_BIN="${ADB_BIN:-adb}"
FASTBOOT_BIN="${FASTBOOT_BIN:-fastboot}"
DEVICE_STAGE_DIR="${DEVICE_STAGE_DIR:-/data/adb/a506_zap}"
DEVICE_MANIFEST_FILE="${DEVICE_MANIFEST_FILE:-$DEVICE_STAGE_DIR/a506_zap.sha256}"
DEVICE_HOOK_PATH="${DEVICE_HOOK_PATH:-/data/adb/post-fs-data.d/10-a506-zap-pil.sh}"
DEVICE_EXPECTED_UID="${DEVICE_EXPECTED_UID:-0}"
FLASH_SEGMENTS="a506_zap.mdt a506_zap.b00 a506_zap.b01 a506_zap.b02"
FLASH_ERR=""

flash_sh_quote() {
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

flash_usage() {
  cat <<'EOF'
Usage: flash-modem.sh [options] [modem.img]

Options:
  --image <path>      Local modem partition image to flash via fastboot
  --manifest <path>   Local a506_zap.sha256 manifest to validate offline
  --serial <id>       Device serial passed to fastboot (-s) and adb (-s)
  --verify-only       Skip fastboot flash; only validate manifest / on-device stage
  --dry-run           Print fastboot commands without flashing
  -h, --help          Show this help message
EOF
}

flash_sha256_file() {
  _fs_file="$1"
  if [ -z "$_fs_file" ] || [ -L "$_fs_file" ] || [ ! -f "$_fs_file" ]; then
    return 1
  fi
  _fs_out=""
  if command -v sha256sum >/dev/null 2>&1; then
    _fs_out=$(sha256sum "$_fs_file" 2>/dev/null) || return 1
  elif command -v shasum >/dev/null 2>&1; then
    _fs_out=$(shasum -a 256 "$_fs_file" 2>/dev/null) || return 1
  else
    return 1
  fi
  _fs_hash="${_fs_out%% *}"
  _fs_hash="${_fs_hash%%	*}"
  case "$_fs_hash" in
    ''|*[!0-9a-fA-F]*) return 1 ;;
  esac
  if [ "${#_fs_hash}" -ne 64 ]; then
    return 1
  fi
  printf '%s\n' "$_fs_hash" | tr 'A-F' 'a-f'
}

flash_manifest_hash_for() {
  _fm_manifest="$1"
  _fm_target="$2"
  _fm_found=""
  _fm_count=0

  if [ -z "$_fm_manifest" ] || [ -L "$_fm_manifest" ] || [ ! -f "$_fm_manifest" ]; then
    return 1
  fi

  while IFS= read -r _fm_line || [ -n "$_fm_line" ]; do
    _fm_line=$(printf '%s' "$_fm_line" | tr -d '\r')
    case "$_fm_line" in
      ''|'#'*) continue ;;
    esac
    _fm_h=""
    _fm_f=""
    _fm_extra=""
    IFS=$(printf ' \t') read -r _fm_h _fm_f _fm_extra <<EOF
$_fm_line
EOF
    if [ -z "$_fm_h" ] || [ -z "$_fm_f" ] || [ -n "$_fm_extra" ]; then
      return 1
    fi
    _fm_f="${_fm_f#\*}"
    _fm_f="${_fm_f#./}"
    if [ "$_fm_f" = "$_fm_target" ]; then
      case "$_fm_h" in
        ''|*[!0-9a-fA-F]*) return 1 ;;
      esac
      if [ "${#_fm_h}" -ne 64 ]; then
        return 1
      fi
      _fm_found=$(printf '%s' "$_fm_h" | tr 'A-F' 'a-f')
      _fm_count=$((_fm_count + 1))
    fi
  done < "$_fm_manifest"

  if [ "$_fm_count" -ne 1 ] || [ -z "$_fm_found" ]; then
    return 1
  fi
  printf '%s\n' "$_fm_found"
  return 0
}

flash_validate_offline_manifest() {
  _fvm_manifest="$1"
  FLASH_ERR=""

  if [ -z "$_fvm_manifest" ]; then
    FLASH_ERR="empty manifest path"
    return 1
  fi
  if [ -L "$_fvm_manifest" ] || [ ! -f "$_fvm_manifest" ]; then
    FLASH_ERR="manifest $_fvm_manifest does not exist or is not a regular file"
    return 1
  fi

  for _fvm_seg in $FLASH_SEGMENTS; do
    if ! flash_manifest_hash_for "$_fvm_manifest" "$_fvm_seg" >/dev/null; then
      FLASH_ERR="manifest $_fvm_manifest is missing a valid 64-hex SHA-256 entry for $_fvm_seg"
      return 1
    fi
  done

  return 0
}

flash_print_warning() {
  cat <<'EOF'
[WARN] TB-X704V modem reflash dependency:
  Flashing the modem partition overwrites /firmware/image, including a506_zap.{mdt,b00,b01,b02}.
  A mismatched GPU firmware set causes TB-X704V to hang at the boot logo before KGSL init.
  Ensure /data/adb/post-fs-data.d/10-a506-zap-pil.sh and the verified msm-variant bundle
  under /data/adb/a506_zap are staged on the device before unattended reboot.
EOF
}

flash_print_recovery_instructions() {
  cat <<EOF
[RECOVERY] Staged msm-variant a506_zap bundle or early-boot hook is missing/invalid.
Run these steps from your workstation (using regular files, never adb shell dd):

  1. Generate manifest locally from verified msm-variant GPU firmware:
     sha256sum a506_zap.mdt a506_zap.b00 a506_zap.b01 a506_zap.b02 > a506_zap.sha256

  2. Push the staged bundle and post-fs-data.d hook to /data/local/tmp:
     adb push a506_zap.mdt a506_zap.b00 a506_zap.b01 a506_zap.b02 a506_zap.sha256 /data/local/tmp/
     adb push boot/10-a506-zap-pil.sh /data/local/tmp/10-a506-zap-pil.sh

  3. Install as root with safe permissions:
     adb shell "su -c 'mkdir -p $DEVICE_STAGE_DIR && mv /data/local/tmp/a506_zap.* $DEVICE_STAGE_DIR/ && chown -R 0:0 $DEVICE_STAGE_DIR && chmod 0700 $DEVICE_STAGE_DIR && chmod 0644 $DEVICE_STAGE_DIR/a506_zap.*'"
     adb shell "su -c 'mkdir -p /data/adb/post-fs-data.d && mv /data/local/tmp/10-a506-zap-pil.sh $DEVICE_HOOK_PATH && chown 0:0 $DEVICE_HOOK_PATH && chmod 0755 $DEVICE_HOOK_PATH'"

  See docs/reconstruction.md for full modem-reflash recovery details.
EOF
}

flash_verify_device_stage() {
  _fvd_serial="${1:-}"
  FLASH_ERR=""

  case "${DEVICE_EXPECTED_UID:-}" in
    ''|*[!0-9]*)
      FLASH_ERR="invalid DEVICE_EXPECTED_UID: ${DEVICE_EXPECTED_UID:-<empty>}"
      return 1
      ;;
  esac

  _fvd_hook_q=$(flash_sh_quote "$DEVICE_HOOK_PATH")
  _fvd_stage_q=$(flash_sh_quote "$DEVICE_STAGE_DIR")
  _fvd_manifest_q=$(flash_sh_quote "$DEVICE_MANIFEST_FILE")
  _fvd_uid_q=$(flash_sh_quote "$DEVICE_EXPECTED_UID")

  _fvd_script=$(cat <<'EOF'
set -e
set -f

get_uid() {
  _u=$(stat -c '%u' "$1" 2>/dev/null) || _u=$(stat -f '%u' "$1" 2>/dev/null) || return 1
  case "$_u" in
    ''|*[!0-9]*) return 1 ;;
  esac
  printf '%s\n' "$_u"
}

get_mode() {
  _m=$(stat -c '%a' "$1" 2>/dev/null) || _m=$(stat -f '%Lp' "$1" 2>/dev/null) || return 1
  case "$_m" in
    ''|*[!0-7]*) return 1 ;;
  esac
  printf '%s\n' "$_m"
}

verify_dir() {
  _vd_d="$1"
  _vd_label="$2"
  [ -n "$_vd_d" ] || { echo "UNTRUSTED_${_vd_label}:empty_dir"; return 1; }
  [ ! -L "$_vd_d" ] || { echo "UNTRUSTED_${_vd_label}:symlink:$_vd_d"; return 1; }
  [ -d "$_vd_d" ] || { echo "MISSING_${_vd_label}:$_vd_d"; return 1; }
  _vd_uid=$(get_uid "$_vd_d") || { echo "UNTRUSTED_${_vd_label}:stat_uid_failed:$_vd_d"; return 1; }
  [ "$_vd_uid" = "$DEVICE_EXPECTED_UID" ] || { echo "UNTRUSTED_${_vd_label}:uid_${_vd_uid}_expected_${DEVICE_EXPECTED_UID}:$_vd_d"; return 1; }
  _vd_mode=$(get_mode "$_vd_d") || { echo "UNTRUSTED_${_vd_label}:stat_mode_failed:$_vd_d"; return 1; }
  [ $(( (0$_vd_mode) & 0022 )) -eq 0 ] || { echo "UNTRUSTED_${_vd_label}:unsafe_mode_${_vd_mode}:$_vd_d"; return 1; }
  return 0
}

verify_file() {
  _vf_f="$1"
  _vf_label="$2"
  [ -n "$_vf_f" ] || { echo "UNTRUSTED_${_vf_label}:empty_file"; return 1; }
  _vf_p=$(dirname "$_vf_f")
  verify_dir "$_vf_p" "${_vf_label}_PARENT" || return 1
  [ ! -L "$_vf_f" ] || { echo "UNTRUSTED_${_vf_label}:symlink:$_vf_f"; return 1; }
  [ -f "$_vf_f" ] || { echo "MISSING_${_vf_label}:$_vf_f"; return 1; }
  _vf_uid=$(get_uid "$_vf_f") || { echo "UNTRUSTED_${_vf_label}:stat_uid_failed:$_vf_f"; return 1; }
  [ "$_vf_uid" = "$DEVICE_EXPECTED_UID" ] || { echo "UNTRUSTED_${_vf_label}:uid_${_vf_uid}_expected_${DEVICE_EXPECTED_UID}:$_vf_f"; return 1; }
  _vf_mode=$(get_mode "$_vf_f") || { echo "UNTRUSTED_${_vf_label}:stat_mode_failed:$_vf_f"; return 1; }
  [ $(( (0$_vf_mode) & 0022 )) -eq 0 ] || { echo "UNTRUSTED_${_vf_label}:unsafe_mode_${_vf_mode}:$_vf_f"; return 1; }
  return 0
}

sha256_file() {
  _sf="$1"
  [ -n "$_sf" ] && [ ! -L "$_sf" ] && [ -f "$_sf" ] || return 1
  _so=""
  if command -v sha256sum >/dev/null 2>&1; then
    _so=$(sha256sum "$_sf" 2>/dev/null) || return 1
  elif command -v shasum >/dev/null 2>&1; then
    _so=$(shasum -a 256 "$_sf" 2>/dev/null) || return 1
  elif command -v toybox >/dev/null 2>&1; then
    _so=$(toybox sha256sum "$_sf" 2>/dev/null) || return 1
  elif command -v busybox >/dev/null 2>&1; then
    _so=$(busybox sha256sum "$_sf" 2>/dev/null) || return 1
  else
    return 1
  fi
  _sh="${_so%% *}"
  _sh="${_sh%%	*}"
  case "$_sh" in
    ''|*[!0-9a-fA-F]*) return 1 ;;
  esac
  [ "${#_sh}" -eq 64 ] || return 1
  printf '%s\n' "$_sh" | tr 'A-F' 'a-f'
}

manifest_hash_for() {
  _mf="$1"
  _mt="$2"
  _mfound=""
  _mcount=0
  [ -n "$_mf" ] && [ ! -L "$_mf" ] && [ -f "$_mf" ] || return 1
  while IFS= read -r _mline || [ -n "$_mline" ]; do
    _mline=$(printf '%s' "$_mline" | tr -d '\r')
    case "$_mline" in
      ''|'#'*) continue ;;
    esac
    _mh=""
    _mname=""
    _mextra=""
    IFS=$(printf ' \t') read -r _mh _mname _mextra <<MLINE_EOF
$_mline
MLINE_EOF
    if [ -z "$_mh" ] || [ -z "$_mname" ] || [ -n "$_mextra" ]; then
      return 1
    fi
    _mname="${_mname#\*}"
    _mname="${_mname#./}"
    if [ "$_mname" = "$_mt" ]; then
      case "$_mh" in
        ''|*[!0-9a-fA-F]*) return 1 ;;
      esac
      [ "${#_mh}" -eq 64 ] || return 1
      _mfound=$(printf '%s' "$_mh" | tr 'A-F' 'a-f')
      _mcount=$((_mcount + 1))
    fi
  done < "$_mf"
  [ "$_mcount" -eq 1 ] && [ -n "$_mfound" ] || return 1
  printf '%s\n' "$_mfound"
}

verify_file "$DEVICE_HOOK_PATH" HOOK || exit 11
[ -x "$DEVICE_HOOK_PATH" ] || { echo "HOOK_NOT_EXECUTABLE:$DEVICE_HOOK_PATH"; exit 11; }
verify_dir "$DEVICE_STAGE_DIR" STAGE_DIR || exit 12
verify_file "$DEVICE_MANIFEST_FILE" MANIFEST || exit 13

for s in a506_zap.mdt a506_zap.b00 a506_zap.b01 a506_zap.b02; do
  expected=$(manifest_hash_for "$DEVICE_MANIFEST_FILE" "$s") || { echo "MANIFEST_INVALID:$s"; exit 15; }
  verify_file "$DEVICE_STAGE_DIR/$s" SEGMENT || exit 14
  actual=$(sha256_file "$DEVICE_STAGE_DIR/$s") || { echo "HASH_FAILED:$s"; exit 16; }
  [ "$actual" = "$expected" ] || { echo "HASH_MISMATCH:$s"; exit 17; }
done

echo "STAGE_OK"
EOF
)

  _fvd_inner="DEVICE_HOOK_PATH=$_fvd_hook_q
DEVICE_STAGE_DIR=$_fvd_stage_q
DEVICE_MANIFEST_FILE=$_fvd_manifest_q
DEVICE_EXPECTED_UID=$_fvd_uid_q
$_fvd_script"

  _fvd_remote_cmd="su -c $(flash_sh_quote "$_fvd_inner")"

  if [ -n "$_fvd_serial" ]; then
    _fvd_out=$("$ADB_BIN" -s "$_fvd_serial" shell "$_fvd_remote_cmd" 2>&1)
    _fvd_rc=$?
  else
    _fvd_out=$("$ADB_BIN" shell "$_fvd_remote_cmd" 2>&1)
    _fvd_rc=$?
  fi

  if [ "$_fvd_rc" -ne 0 ]; then
    FLASH_ERR="on-device staged bundle check failed: $_fvd_out"
    return 1
  fi

  case "$_fvd_out" in
    *STAGE_OK*) return 0 ;;
    *)
      FLASH_ERR="unexpected adb verification output: $_fvd_out"
      return 1
      ;;
  esac
}

flash_modem_main() {
  _fm_image=""
  _fm_manifest=""
  _fm_serial=""
  _fm_verify_only=0
  _fm_dry_run=0

  while [ "$#" -gt 0 ]; do
    case "$1" in
      --image)
        if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
          printf '[ERROR] Option %s requires a value\n' "$1" >&2
          flash_usage >&2
          return 2
        fi
        shift
        _fm_image="$1"
        ;;
      --manifest)
        if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
          printf '[ERROR] Option %s requires a value\n' "$1" >&2
          flash_usage >&2
          return 2
        fi
        shift
        _fm_manifest="$1"
        ;;
      --serial)
        if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
          printf '[ERROR] Option %s requires a value\n' "$1" >&2
          flash_usage >&2
          return 2
        fi
        shift
        _fm_serial="$1"
        ;;
      --verify-only)
        _fm_verify_only=1
        ;;
      --dry-run)
        _fm_dry_run=1
        ;;
      -h|--help)
        flash_usage
        return 0
        ;;
      -*)
        printf '[ERROR] Unknown option: %s\n' "$1" >&2
        flash_usage >&2
        return 2
        ;;
      *)
        if [ -z "$_fm_image" ]; then
          _fm_image="$1"
        else
          printf '[ERROR] Unexpected extra argument: %s\n' "$1" >&2
          return 2
        fi
        ;;
    esac
    shift
  done

  if [ -n "$_fm_manifest" ]; then
    if ! flash_validate_offline_manifest "$_fm_manifest"; then
      printf '[ERROR] Offline manifest validation failed: %s\n' "$FLASH_ERR" >&2
      return 1
    fi
    printf '[OK] Offline manifest validated: %s\n' "$_fm_manifest"
  fi

  if [ "$_fm_verify_only" -eq 0 ]; then
    if [ -z "$_fm_image" ]; then
      printf '[ERROR] Modem image path required (or pass --verify-only)\n' >&2
      flash_usage >&2
      return 2
    fi
    if [ -L "$_fm_image" ] || [ ! -f "$_fm_image" ]; then
      printf '[ERROR] Modem image not found or not a regular file: %s\n' "$_fm_image" >&2
      return 1
    fi

    _fm_img_hash=$(flash_sha256_file "$_fm_image") || {
      printf '[ERROR] Failed to compute offline SHA-256 for %s\n' "$_fm_image" >&2
      return 1
    }
    printf '[INFO] Offline modem image SHA-256: %s  %s\n' "$_fm_img_hash" "$_fm_image"
    flash_print_warning

    if [ "$_fm_dry_run" -eq 1 ]; then
      if [ -n "$_fm_serial" ]; then
        printf '[DRY-RUN] %s -s %s flash modem %s\n' "$FASTBOOT_BIN" "$_fm_serial" "$_fm_image"
      else
        printf '[DRY-RUN] %s flash modem %s\n' "$FASTBOOT_BIN" "$_fm_image"
      fi
      printf '[DRY-RUN] Skipping live adb stage check (use --verify-only to run adb verification).\n'
      return 0
    else
      if [ -n "$_fm_serial" ]; then
        "$FASTBOOT_BIN" -s "$_fm_serial" flash modem "$_fm_image" || return 1
      else
        "$FASTBOOT_BIN" flash modem "$_fm_image" || return 1
      fi
      printf '[OK] Modem partition flashed.\n'
      if [ -n "$_fm_serial" ]; then
        printf '[NEXT] Reboot Android/recovery with adb enabled, then run:\n'
        printf '       flash-modem.sh --verify-only --serial %s\n' "$_fm_serial"
      else
        printf '[NEXT] Reboot Android/recovery with adb enabled, then run:\n'
        printf '       flash-modem.sh --verify-only\n'
      fi
      return 0
    fi
  fi

  if ! flash_verify_device_stage "$_fm_serial"; then
    printf '[ERROR] %s\n' "$FLASH_ERR" >&2
    flash_print_recovery_instructions >&2
    return 1
  fi

  printf '[OK] Verified on-device staged a506_zap bundle, manifest, and post-fs-data.d hook.\n'
  return 0
}

if [ "${FLASH_MODEM_LIB_ONLY:-${LIB_ONLY:-0}}" != "1" ]; then
  flash_modem_main "$@"
fi
