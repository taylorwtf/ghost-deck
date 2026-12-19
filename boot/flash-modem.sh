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

  _fvd_remote_cmd="su -c '
    set -e
    [ -f \"$DEVICE_HOOK_PATH\" ] && [ -x \"$DEVICE_HOOK_PATH\" ] || { echo \"MISSING_HOOK:$DEVICE_HOOK_PATH\"; exit 11; }
    [ -d \"$DEVICE_STAGE_DIR\" ] && [ ! -L \"$DEVICE_STAGE_DIR\" ] || { echo \"MISSING_STAGE_DIR:$DEVICE_STAGE_DIR\"; exit 12; }
    [ -f \"$DEVICE_MANIFEST_FILE\" ] && [ ! -L \"$DEVICE_MANIFEST_FILE\" ] || { echo \"MISSING_MANIFEST:$DEVICE_MANIFEST_FILE\"; exit 13; }
    for s in a506_zap.mdt a506_zap.b00 a506_zap.b01 a506_zap.b02; do
      [ -f \"$DEVICE_STAGE_DIR/\$s\" ] && [ ! -L \"$DEVICE_STAGE_DIR/\$s\" ] || { echo \"MISSING_SEGMENT:\$s\"; exit 14; }
    done
    (cd \"$DEVICE_STAGE_DIR\" && sha256sum -c \"$DEVICE_MANIFEST_FILE\") >/dev/null 2>&1 || { echo \"MANIFEST_VERIFY_FAILED\"; exit 15; }
    echo \"STAGE_OK\"
  '"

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
