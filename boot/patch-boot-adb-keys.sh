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
#     [--magiskboot /path/to/magiskboot]

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
RC_SRC="$SCRIPT_DIR/overlay.d/init.deck_adb.rc"
RESTORE_SRC="$SCRIPT_DIR/restore-adb-keys.sh"
TRUST_LIB_SRC="$SCRIPT_DIR/lib-trust.sh"

BOOT_IMG=""
KEYS_FILE=""
OUT_IMG="new-boot-adb.img"
MAGISK_DIR=""
MAGISKBOOT=""

usage() {
  cat >&2 <<'EOF'
Usage: sh boot/patch-boot-adb-keys.sh --boot <boot.img> --keys <adbkey.pub> [options]

Options:
  --boot <path>         Input stock or Magisk-patched boot.img (required)
  --keys <path>         Operator ADB public key file, e.g. ~/.android/adbkey.pub (required)
  --out <path>          Output patched boot image path (default: new-boot-adb.img)
  --magisk-dir <dir>    Directory with extracted Magisk toolset (magiskboot, boot_patch.sh,
                        magiskinit, magisk32, magisk64, stub.apk). Requires boot_patch.sh and
                        always runs offline Magisk patching before injecting overlay.d keys.
  --magiskboot <path>   Explicit path to magiskboot binary (default: <magisk-dir>/magiskboot
                        or magiskboot on PATH)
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

decode_base64_to_file() {
  _b64_in="$1"
  _b64_out="$2"
  if command -v base64 >/dev/null 2>&1; then
    if printf '%s' "$_b64_in" | base64 -d > "$_b64_out" 2>/dev/null; then
      return 0
    fi
    if printf '%s' "$_b64_in" | base64 -D > "$_b64_out" 2>/dev/null; then
      return 0
    fi
    return 1
  elif command -v openssl >/dev/null 2>&1; then
    printf '%s' "$_b64_in" | openssl base64 -d -A > "$_b64_out" 2>/dev/null
    return $?
  else
    die "no base64 decoder found (install base64 or openssl)"
  fi
}

validate_public_keys_file() {
  _keys="$1"
  _out_sanitized="$2"
  _decoded="${_out_sanitized}.decoded"
  _cr=$(printf '\r')
  _tab=$(printf '\t')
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
      *'-----BEGIN'*|*'-----END'*)
        die "refusing PEM-formatted key material in $_keys (pass Android adbkey.pub format only)"
        ;;
      ' '*|"$_tab"*)
        die "invalid ADB public key line (unexpected leading whitespace) in $_keys"
        ;;
    esac

    _tok="${_line%%[ "$_tab"]*}"
    case "$_tok" in
      ssh-*|ecdsa-sha2-*|sk-ssh-*|sk-ecdsa-*)
        die "refusing OpenSSH public key ($_tok) in $_keys (pass Android adbkey.pub format only)"
        ;;
      ''|*[!A-Za-z0-9+/=]*|*'='*[!=]*|*'==='*)
        die "invalid ADB public key (malformed base64 token) in $_keys"
        ;;
    esac

    if [ $(( ${#_tok} % 4 )) -ne 0 ]; then
      die "invalid ADB public key (base64 token length not a multiple of 4) in $_keys"
    fi

    if ! decode_base64_to_file "$_tok" "$_decoded"; then
      die "invalid ADB public key (base64 decode failed) in $_keys"
    fi

    _byte_len=$(wc -c < "$_decoded" | tr -d ' \n\t')
    if [ "$_byte_len" != "524" ]; then
      die "invalid ADB public key (decoded RSAPublicKey is $_byte_len bytes, expected 524) in $_keys"
    fi

    _mod_words=$(dd if="$_decoded" bs=1 count=4 2>/dev/null | od -An -tx1 | tr -d ' \n\t')
    if [ "$_mod_words" != "40000000" ]; then
      die "invalid ADB public key (unexpected RSAPublicKey modulus size header: $_mod_words) in $_keys"
    fi

    _exp_hex=$(dd if="$_decoded" bs=1 skip=520 count=4 2>/dev/null | od -An -tx1 | tr -d ' \n\t')
    case "$_exp_hex" in
      01000100|03000000) ;;
      *)
        die "invalid ADB public key (unexpected RSAPublicKey exponent: $_exp_hex) in $_keys"
        ;;
    esac

    printf '%s\n' "$_line" >> "$_out_sanitized"
    _count=$((_count + 1))
  done < "$_keys"

  rm -f "$_decoded"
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
[ -f "$TRUST_LIB_SRC" ] || die "missing repo file: $TRUST_LIB_SRC"

BOOT_IMG_ABS=$(resolve_existing_path "$BOOT_IMG")
KEYS_FILE_ABS=$(resolve_existing_path "$KEYS_FILE")
OUT_IMG_ABS=$(resolve_output_path "$OUT_IMG")

if [ -n "$MAGISK_DIR" ]; then
  [ -d "$MAGISK_DIR" ] || die "magisk directory not found: $MAGISK_DIR"
  MAGISK_DIR_ABS=$(CDPATH= cd -- "$MAGISK_DIR" && pwd)
  [ -f "$MAGISK_DIR_ABS/boot_patch.sh" ] || \
    die "magisk directory is missing boot_patch.sh: $MAGISK_DIR_ABS (extract assets/boot_patch.sh from Magisk APK)"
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

WORK_DIR=""
STAGED_OUT=""
cleanup() {
  if [ -n "${WORK_DIR:-}" ]; then
    rm -rf "$WORK_DIR"
  fi
  if [ -n "${STAGED_OUT:-}" ]; then
    rm -f "$STAGED_OUT"
  fi
}
trap cleanup EXIT
trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM

WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/deck_boot_patch.XXXXXX")
OUT_DIR=$(dirname -- "$OUT_IMG_ABS")
OUT_BASE=$(basename -- "$OUT_IMG_ABS")
STAGED_OUT=$(mktemp "$OUT_DIR/.${OUT_BASE}.tmp.XXXXXX")

STAGED_KEYS="$WORK_DIR/deck_adb_keys"
validate_public_keys_file "$KEYS_FILE_ABS" "$STAGED_KEYS"

BASE_IMG="$BOOT_IMG_ABS"

# Step 1 (optional): Run offline Magisk boot_patch.sh on stock boot.img
if [ -n "$MAGISK_DIR_ABS" ]; then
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
    "add 0644 overlay.d/init.deck_adb.rc $RC_SRC" \
    "add 0750 overlay.d/sbin/lib-trust.sh $TRUST_LIB_SRC" \
    "add 0750 overlay.d/sbin/restore-adb-keys.sh $RESTORE_SRC" \
    "add 0600 overlay.d/sbin/deck_adb_keys $STAGED_KEYS"

  # Step 3: Verify injected overlay.d entries exist in ramdisk.cpio
  for _entry in \
    overlay.d/init.deck_adb.rc \
    overlay.d/sbin/lib-trust.sh \
    overlay.d/sbin/restore-adb-keys.sh \
    overlay.d/sbin/deck_adb_keys; do
    "$MAGISKBOOT_ABS" cpio ramdisk.cpio "exists $_entry" || \
      die "verification failed: $_entry missing from ramdisk.cpio"
  done

  for _magisk_entry in \
    overlay.d/sbin/magisk32.xz \
    overlay.d/sbin/magisk64.xz \
    overlay.d/sbin/stub.xz; do
    "$MAGISKBOOT_ABS" cpio ramdisk.cpio "exists $_magisk_entry" || \
      die "verification failed: Magisk binary $_magisk_entry missing from ramdisk.cpio (Magisk is required for overlay.d ADB key restoration; pass --magisk-dir for stock boot.img or supply a Magisk-patched boot.img)"
  done

  printf '[PATCH] Repacking boot image to %s...\n' "$OUT_IMG_ABS"
  "$MAGISKBOOT_ABS" repack "$BASE_IMG" "$STAGED_OUT"
)

[ -s "$STAGED_OUT" ] || die "magiskboot repack produced empty or missing output: $OUT_IMG_ABS"
mv -f "$STAGED_OUT" "$OUT_IMG_ABS"
STAGED_OUT=""
printf '[PATCH] Success: wrote %s with overlay.d ADB key restore hook.\n' "$OUT_IMG_ABS"
