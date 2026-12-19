#!/bin/sh
# patch-boot-adb-keys.sh - Host-side offline magiskboot helper that bundles
# operator ADB public keys and the early post-fs-data restore hook into a
# boot.img overlay.d ramdisk without committing any key material to Git.
#
# Usage:
#   sh boot/patch-boot-adb-keys.sh \
#     --boot /path/to/boot.img \
#     --keys ~/.android/adbkey.pub \
#     [--out new-boot-adb.img] \
#     [--magisk-dir /path/to/magisk-v27-tools] \
#     [--magiskboot /path/to/magiskboot] \
#     [--no-enable-usb-debug]

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
RC_SRC="$SCRIPT_DIR/overlay.d/init.deck_adb.rc"
RESTORE_SRC="$SCRIPT_DIR/restore-adb-keys.sh"

BOOT_IMG=""
KEYS_FILE=""
OUT_IMG="new-boot-adb.img"
MAGISK_DIR=""
MAGISKBOOT=""
ENABLE_USB_DEBUG=1

usage() {
  cat >&2 <<'EOF'
Usage: sh boot/patch-boot-adb-keys.sh --boot <boot.img> --keys <adbkey.pub> [options]

Options:
  --boot <path>         Input stock or Magisk-patched boot.img (required)
  --keys <path>         Operator ADB public key file, e.g. ~/.android/adbkey.pub (required)
  --out <path>          Output patched boot image path (default: new-boot-adb.img)
  --magisk-dir <dir>    Directory with extracted Magisk toolset (magiskboot, boot_patch.sh,
                        magiskinit, magisk32, magisk64, stub.apk). When boot_patch.sh is
                        present, runs offline Magisk patching before injecting overlay.d keys.
  --magiskboot <path>   Explicit path to magiskboot binary (default: <magisk-dir>/magiskboot
                        or magiskboot on PATH)
  --no-enable-usb-debug Opt out of automatic post-wipe USB debugging enablement while
                        keeping post-fs-data ADB key restoration active
  -h, --help            Show this help message
EOF
}

die() {
  printf 'ERROR: %s\n' "$1" >&2
  exit 1
}

resolve_existing_path() {
  _p="$1"
  _dir=$(dirname -- "$_p")
  _base=$(basename -- "$_p")
  _abs_dir=$(CDPATH= cd -- "$_dir" && pwd)
  printf '%s/%s\n' "$_abs_dir" "$_base"
}

resolve_output_path() {
  _p="$1"
  _dir=$(dirname -- "$_p")
  _base=$(basename -- "$_p")
  [ -d "$_dir" ] || die "output directory does not exist: $_dir"
  _abs_dir=$(CDPATH= cd -- "$_dir" && pwd)
  printf '%s/%s\n' "$_abs_dir" "$_base"
}

validate_public_keys_file() {
  _keys="$1"
  _out_sanitized="$2"
  _cr=$(printf '\r')
  _count=0

  [ ! -L "$_keys" ] || die "keys file must not be a symlink: $_keys"
  [ -f "$_keys" ] || die "keys file does not exist or is not a regular file: $_keys"
  [ -r "$_keys" ] || die "keys file is not readable: $_keys"

  : > "$_out_sanitized"
  while IFS= read -r _line || [ -n "$_line" ]; do
    _line="${_line%"$_cr"}"
    case "$_line" in
      ''|'#'*) continue ;;
      *'-----BEGIN'*'PRIVATE KEY'*)
        die "refusing private key material in $_keys (pass public adbkey.pub only)"
        ;;
    esac
    printf '%s\n' "$_line" >> "$_out_sanitized"
    _count=$((_count + 1))
  done < "$_keys"

  [ "$_count" -gt 0 ] || die "keys file contains no valid public key lines: $_keys"
  chmod 0600 "$_out_sanitized"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --boot)
      [ $# -ge 2 ] || die "--boot requires a path argument"
      BOOT_IMG="$2"
      shift 2
      ;;
    --keys)
      [ $# -ge 2 ] || die "--keys requires a path argument"
      KEYS_FILE="$2"
      shift 2
      ;;
    --out)
      [ $# -ge 2 ] || die "--out requires a path argument"
      OUT_IMG="$2"
      shift 2
      ;;
    --magisk-dir)
      [ $# -ge 2 ] || die "--magisk-dir requires a directory argument"
      MAGISK_DIR="$2"
      shift 2
      ;;
    --magiskboot)
      [ $# -ge 2 ] || die "--magiskboot requires a path argument"
      MAGISKBOOT="$2"
      shift 2
      ;;
    --no-enable-usb-debug)
      ENABLE_USB_DEBUG=0
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      usage
      die "unknown argument: $1"
      ;;
  esac
done

[ -n "$BOOT_IMG" ] || { usage; die "--boot is required"; }
[ -n "$KEYS_FILE" ] || { usage; die "--keys is required"; }
[ -f "$BOOT_IMG" ] || die "boot image not found: $BOOT_IMG"
[ -f "$RC_SRC" ] || die "missing repo file: $RC_SRC"
[ -f "$RESTORE_SRC" ] || die "missing repo file: $RESTORE_SRC"

BOOT_IMG_ABS=$(resolve_existing_path "$BOOT_IMG")
KEYS_FILE_ABS=$(resolve_existing_path "$KEYS_FILE")
OUT_IMG_ABS=$(resolve_output_path "$OUT_IMG")

if [ -n "$MAGISK_DIR" ]; then
  [ -d "$MAGISK_DIR" ] || die "magisk directory not found: $MAGISK_DIR"
  MAGISK_DIR_ABS=$(CDPATH= cd -- "$MAGISK_DIR" && pwd)
else
  MAGISK_DIR_ABS=""
fi

if [ -z "$MAGISKBOOT" ]; then
  if [ -n "$MAGISK_DIR_ABS" ] && [ -x "$MAGISK_DIR_ABS/magiskboot" ]; then
    MAGISKBOOT="$MAGISK_DIR_ABS/magiskboot"
  else
    MAGISKBOOT=$(command -v magiskboot 2>/dev/null || true)
  fi
fi
[ -n "$MAGISKBOOT" ] && [ -x "$MAGISKBOOT" ] || die "magiskboot executable not found (pass --magiskboot or --magisk-dir)"
MAGISKBOOT_ABS=$(resolve_existing_path "$MAGISKBOOT")

WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/deck_boot_patch.XXXXXX")
trap 'rm -rf "$WORK_DIR"' EXIT INT TERM

STAGED_KEYS="$WORK_DIR/deck_adb_keys"
validate_public_keys_file "$KEYS_FILE_ABS" "$STAGED_KEYS"

RC_TO_INJECT="$RC_SRC"
if [ "$ENABLE_USB_DEBUG" -eq 0 ]; then
  RC_TO_INJECT="$WORK_DIR/init.deck_adb.rc"
  cat > "$RC_TO_INJECT" <<'EOF'
# Magisk overlay.d init trigger: restore baked operator ADB public keys during
# post-fs-data only (--no-enable-usb-debug opt-out).
#
# Injected into boot.img ramdisk at overlay.d/init.deck_adb.rc by
# boot/patch-boot-adb-keys.sh. Magiskinit substitutes ${MAGISKTMP} at boot.

on post-fs-data
    exec u:r:magisk:s0 0 0 -- /system/bin/sh ${MAGISKTMP}/restore-adb-keys.sh --no-enable-usb-debug ${MAGISKTMP}/deck_adb_keys
EOF
  chmod 0644 "$RC_TO_INJECT"
fi

BASE_IMG="$BOOT_IMG_ABS"
MAGISK_PATCHED=0

# Step 1 (optional): Run offline Magisk boot_patch.sh on stock boot.img
if [ -n "$MAGISK_DIR_ABS" ] && [ -f "$MAGISK_DIR_ABS/boot_patch.sh" ]; then
  MAGISK_WORK="$WORK_DIR/magisk"
  mkdir -p "$MAGISK_WORK"
  cp -a "$MAGISK_DIR_ABS/." "$MAGISK_WORK/"
  cp "$BOOT_IMG_ABS" "$MAGISK_WORK/boot.img"
  printf '[PATCH] Running offline Magisk boot_patch.sh...\n'
  (
    cd "$MAGISK_WORK"
    KEEPVERITY=false KEEPFORCEENCRYPT=false PATCHVBMETAFLAG=false sh ./boot_patch.sh boot.img
  )
  [ -f "$MAGISK_WORK/new-boot.img" ] || die "Magisk boot_patch.sh did not produce new-boot.img"
  BASE_IMG="$MAGISK_WORK/new-boot.img"
  MAGISK_PATCHED=1
fi

# Step 2: Unpack boot image and inject overlay.d ADB key payload + restore hook
UNPACK_DIR="$WORK_DIR/unpack"
mkdir -p "$UNPACK_DIR"
(
  cd "$UNPACK_DIR"
  printf '[PATCH] Unpacking boot image with magiskboot...\n'
  "$MAGISKBOOT_ABS" unpack "$BASE_IMG"
  [ -f ramdisk.cpio ] || die "magiskboot unpack did not produce ramdisk.cpio"

  printf '[PATCH] Injecting overlay.d ADB key restore hook and payload...\n'
  "$MAGISKBOOT_ABS" cpio ramdisk.cpio \
    "mkdir 0750 overlay.d" \
    "mkdir 0750 overlay.d/sbin" \
    "add 0644 overlay.d/init.deck_adb.rc $RC_TO_INJECT" \
    "add 0750 overlay.d/sbin/restore-adb-keys.sh $RESTORE_SRC" \
    "add 0600 overlay.d/sbin/deck_adb_keys $STAGED_KEYS"

  # Step 3: Verify injected overlay.d entries exist in ramdisk.cpio
  for _entry in \
    overlay.d/init.deck_adb.rc \
    overlay.d/sbin/restore-adb-keys.sh \
    overlay.d/sbin/deck_adb_keys; do
    "$MAGISKBOOT_ABS" cpio ramdisk.cpio "exists $_entry" || \
      die "verification failed: $_entry missing from ramdisk.cpio"
  done

  if [ "$MAGISK_PATCHED" -eq 1 ]; then
    for _magisk_entry in \
      overlay.d/sbin/magisk32.xz \
      overlay.d/sbin/magisk64.xz \
      overlay.d/sbin/stub.xz; do
      "$MAGISKBOOT_ABS" cpio ramdisk.cpio "exists $_magisk_entry" || \
        die "verification failed: Magisk binary $_magisk_entry missing from ramdisk.cpio"
    done
  fi

  printf '[PATCH] Repacking boot image to %s...\n' "$OUT_IMG_ABS"
  "$MAGISKBOOT_ABS" repack "$BASE_IMG" "$OUT_IMG_ABS"
)

[ -f "$OUT_IMG_ABS" ] || die "magiskboot repack did not produce $OUT_IMG_ABS"
printf '[PATCH] Success: wrote %s with overlay.d ADB key restore hook.\n' "$OUT_IMG_ABS"
