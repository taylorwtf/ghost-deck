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
FLASH_SEGMENTS="a506_zap.mdt a506_zap.b00 a506_zap.b01 a506_zap.b02"
FLASH_ERR=""

flash_usage() {
  cat <<'EOF'
Usage: flash-modem.sh [options] [modem.img]

Options:
  --image <path>      Local modem partition image to flash via fastboot
  --manifest <path>   Local a506_zap.sha256 manifest to validate offline and compare on-device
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
     In rooted Android (non-root adb shell):
       adb shell "su -c 'mkdir -p $DEVICE_STAGE_DIR && mv /data/local/tmp/a506_zap.* $DEVICE_STAGE_DIR/ && chown -R 0:0 $DEVICE_STAGE_DIR && chmod 0700 $DEVICE_STAGE_DIR && chmod 0644 $DEVICE_STAGE_DIR/a506_zap.*'"
       adb shell "su -c 'mkdir -p /data/adb/post-fs-data.d && mv /data/local/tmp/10-a506-zap-pil.sh $DEVICE_HOOK_PATH && chown 0:0 $DEVICE_HOOK_PATH && chmod 0755 $DEVICE_HOOK_PATH'"
     In TWRP recovery (direct root adb shell, uid 0):
       adb shell "mkdir -p $DEVICE_STAGE_DIR && mv /data/local/tmp/a506_zap.* $DEVICE_STAGE_DIR/ && chown -R 0:0 $DEVICE_STAGE_DIR && chmod 0700 $DEVICE_STAGE_DIR && chmod 0644 $DEVICE_STAGE_DIR/a506_zap.*"
       adb shell "mkdir -p /data/adb/post-fs-data.d && mv /data/local/tmp/10-a506-zap-pil.sh $DEVICE_HOOK_PATH && chown 0:0 $DEVICE_HOOK_PATH && chmod 0755 $DEVICE_HOOK_PATH"

  See docs/reconstruction.md for full modem-reflash recovery details.
EOF
}

flash_sh_quote() {
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

flash_adb_shell() {
  _fas_serial="$1"
  _fas_cmd="$2"
  if [ -n "$_fas_serial" ]; then
    "$ADB_BIN" -s "$_fas_serial" shell "$_fas_cmd" 2>&1
  else
    "$ADB_BIN" shell "$_fas_cmd" 2>&1
  fi
}

flash_extract_verified_hash() {
  _feh_out="$1"
  _feh_target="$2"
  _feh_found=""
  _feh_count=0

  while IFS= read -r _feh_line || [ -n "$_feh_line" ]; do
    _feh_line=$(printf '%s' "$_feh_line" | tr -d '\r')
    case "$_feh_line" in
      ''|'STAGE_OK') continue ;;
    esac
    _feh_h=""
    _feh_f=""
    _feh_extra=""
    IFS=$(printf ' \t') read -r _feh_h _feh_f _feh_extra <<EOF
$_feh_line
EOF
    if [ "$_feh_f" = "$_feh_target" ] && [ -z "$_feh_extra" ]; then
      case "$_feh_h" in
        ''|*[!0-9a-fA-F]*) return 1 ;;
      esac
      if [ "${#_feh_h}" -ne 64 ]; then
        return 1
      fi
      _feh_found=$(printf '%s' "$_feh_h" | tr 'A-F' 'a-f')
      _feh_count=$((_feh_count + 1))
    fi
  done <<EOF
$_feh_out
EOF

  if [ "$_feh_count" -ne 1 ] || [ -z "$_feh_found" ]; then
    return 1
  fi
  printf '%s\n' "$_feh_found"
  return 0
}

flash_verify_device_stage() {
  _fvd_serial="${1:-}"
  _fvd_manifest="${2:-}"
  FLASH_ERR=""

  _fvd_uid_out=$(flash_adb_shell "$_fvd_serial" "id -u")
  _fvd_uid_rc=$?
  if [ "$_fvd_uid_rc" -ne 0 ]; then
    FLASH_ERR="failed to probe adb shell uid: $_fvd_uid_out"
    return 1
  fi

  _fvd_uid=$(printf '%s' "$_fvd_uid_out" | tr -d '\r\n \t')
  case "$_fvd_uid" in
    ''|*[!0-9]*)
      FLASH_ERR="unexpected adb shell uid output: $_fvd_uid_out"
      return 1
      ;;
  esac

  _fvd_header=$(printf 'DEVICE_HOOK_PATH=%s\nDEVICE_STAGE_DIR=%s\nDEVICE_MANIFEST_FILE=%s\nFLASH_SEGMENTS=%s\n' \
    "$(flash_sh_quote "$DEVICE_HOOK_PATH")" \
    "$(flash_sh_quote "$DEVICE_STAGE_DIR")" \
    "$(flash_sh_quote "$DEVICE_MANIFEST_FILE")" \
    "$(flash_sh_quote "$FLASH_SEGMENTS")")

  _fvd_body=$(cat <<'__FLASH_REMOTE_VERIFY_EOF__'
[ -f "$DEVICE_HOOK_PATH" ] && [ ! -L "$DEVICE_HOOK_PATH" ] && [ -x "$DEVICE_HOOK_PATH" ] || { echo "MISSING_HOOK:$DEVICE_HOOK_PATH"; exit 11; }
[ -d "$DEVICE_STAGE_DIR" ] && [ ! -L "$DEVICE_STAGE_DIR" ] || { echo "MISSING_STAGE_DIR:$DEVICE_STAGE_DIR"; exit 12; }
[ -f "$DEVICE_MANIFEST_FILE" ] && [ ! -L "$DEVICE_MANIFEST_FILE" ] || { echo "MISSING_MANIFEST:$DEVICE_MANIFEST_FILE"; exit 13; }

_hash_mode=""
if command -v sha256sum >/dev/null 2>&1; then
  _hash_mode="sha256sum"
elif command -v toybox >/dev/null 2>&1 && toybox sha256sum /dev/null >/dev/null 2>&1; then
  _hash_mode="toybox"
elif command -v busybox >/dev/null 2>&1 && busybox sha256sum /dev/null >/dev/null 2>&1; then
  _hash_mode="busybox"
else
  echo "MISSING_SHA256_TOOL:no sha256sum, toybox sha256sum, or busybox sha256sum found"
  exit 16
fi

dev_sha256_file() {
  _ds_file="$1"
  [ -f "$_ds_file" ] && [ ! -L "$_ds_file" ] || return 1
  case "$_hash_mode" in
    sha256sum) _ds_out=$(sha256sum "$_ds_file" 2>/dev/null) || return 1 ;;
    toybox) _ds_out=$(toybox sha256sum "$_ds_file" 2>/dev/null) || return 1 ;;
    busybox) _ds_out=$(busybox sha256sum "$_ds_file" 2>/dev/null) || return 1 ;;
    *) return 1 ;;
  esac
  _ds_hash="${_ds_out%% *}"
  _ds_hash="${_ds_hash%%	*}"
  case "$_ds_hash" in
    ''|*[!0-9a-fA-F]*) return 1 ;;
  esac
  [ "${#_ds_hash}" -eq 64 ] || return 1
  printf '%s\n' "$_ds_hash" | tr 'A-F' 'a-f'
}

dev_manifest_hash_for() {
  _dm_manifest="$1"
  _dm_target="$2"
  _dm_found=""
  _dm_count=0
  while IFS= read -r _dm_line || [ -n "$_dm_line" ]; do
    _dm_line=$(printf '%s' "$_dm_line" | tr -d '\r')
    case "$_dm_line" in
      ''|'#'*) continue ;;
    esac
    _dm_h=""
    _dm_f=""
    _dm_extra=""
    IFS=$(printf ' \t') read -r _dm_h _dm_f _dm_extra <<DEV_EOF
$_dm_line
DEV_EOF
    if [ -z "$_dm_h" ] || [ -z "$_dm_f" ] || [ -n "$_dm_extra" ]; then
      return 1
    fi
    _dm_f="${_dm_f#\*}"
    _dm_f="${_dm_f#./}"
    if [ "$_dm_f" = "$_dm_target" ]; then
      case "$_dm_h" in
        ''|*[!0-9a-fA-F]*) return 1 ;;
      esac
      [ "${#_dm_h}" -eq 64 ] || return 1
      _dm_found=$(printf '%s' "$_dm_h" | tr 'A-F' 'a-f')
      _dm_count=$((_dm_count + 1))
    fi
  done < "$_dm_manifest"
  [ "$_dm_count" -eq 1 ] && [ -n "$_dm_found" ] || return 1
  printf '%s\n' "$_dm_found"
}

for _s in $FLASH_SEGMENTS; do
  _seg_path="$DEVICE_STAGE_DIR/$_s"
  [ -f "$_seg_path" ] && [ ! -L "$_seg_path" ] || { echo "MISSING_SEGMENT:$_s"; exit 14; }
  _exp=$(dev_manifest_hash_for "$DEVICE_MANIFEST_FILE" "$_s") || { echo "INVALID_MANIFEST_ENTRY:$_s"; exit 15; }
  _act=$(dev_sha256_file "$_seg_path") || { echo "HASH_FAILED:$_s"; exit 16; }
  if [ "$_act" != "$_exp" ]; then
    echo "HASH_MISMATCH:$_s:expected=$_exp:actual=$_act"
    exit 15
  fi
  printf '%s %s\n' "$_act" "$_s"
done
echo "STAGE_OK"
__FLASH_REMOTE_VERIFY_EOF__
)

  _fvd_check_script="${_fvd_header}
${_fvd_body}"

  if [ "$_fvd_uid" = "0" ]; then
    _fvd_remote_cmd="$_fvd_check_script"
  else
    _fvd_quoted_script=$(flash_sh_quote "$_fvd_check_script")
    _fvd_remote_cmd="command -v su >/dev/null 2>&1 || { echo \"MISSING_SU:non-root adb shell (uid=$_fvd_uid) has no su binary\"; exit 10; }; su -c $_fvd_quoted_script"
  fi

  _fvd_out=$(flash_adb_shell "$_fvd_serial" "$_fvd_remote_cmd")
  _fvd_rc=$?

  if [ "$_fvd_rc" -ne 0 ]; then
    FLASH_ERR="on-device staged bundle check failed: $_fvd_out"
    return 1
  fi

  _fvd_has_ok=0
  while IFS= read -r _fvd_line || [ -n "$_fvd_line" ]; do
    _fvd_line=$(printf '%s' "$_fvd_line" | tr -d '\r')
    if [ "$_fvd_line" = "STAGE_OK" ]; then
      _fvd_has_ok=1
      break
    fi
  done <<EOF
$_fvd_out
EOF

  if [ "$_fvd_has_ok" -ne 1 ]; then
    FLASH_ERR="unexpected adb verification output: $_fvd_out"
    return 1
  fi

  for _fvd_seg in $FLASH_SEGMENTS; do
    _fvd_dev_hash=$(flash_extract_verified_hash "$_fvd_out" "$_fvd_seg") || {
      FLASH_ERR="missing or invalid verified device hash for $_fvd_seg: $_fvd_out"
      return 1
    }
    if [ -n "$_fvd_manifest" ]; then
      _fvd_local_hash=$(flash_manifest_hash_for "$_fvd_manifest" "$_fvd_seg") || {
        FLASH_ERR="local manifest $_fvd_manifest is missing a valid 64-hex SHA-256 entry for $_fvd_seg"
        return 1
      }
      if [ "$_fvd_dev_hash" != "$_fvd_local_hash" ]; then
        FLASH_ERR="device hash mismatch against local manifest $_fvd_manifest for $_fvd_seg (expected $_fvd_local_hash, device $_fvd_dev_hash)"
        return 1
      fi
    fi
  done

  return 0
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
        shift
        _fm_image="${1:-}"
        ;;
      --manifest)
        shift
        _fm_manifest="${1:-}"
        ;;
      --serial)
        shift
        _fm_serial="${1:-}"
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
      _fm_hint="flash-modem.sh --verify-only"
      if [ -n "$_fm_manifest" ]; then
        _fm_hint="$_fm_hint --manifest $_fm_manifest"
      fi
      if [ -n "$_fm_serial" ]; then
        _fm_hint="$_fm_hint --serial $_fm_serial"
      fi
      printf '[NEXT] Reboot Android/recovery with adb enabled, then run:\n'
      printf '       %s\n' "$_fm_hint"
      return 0
    fi
  fi

  if ! flash_verify_device_stage "$_fm_serial" "$_fm_manifest"; then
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
