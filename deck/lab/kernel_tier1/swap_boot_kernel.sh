#!/bin/sh
# swap_boot_kernel.sh - Offline magiskboot kernel-swap wrapper for TB-X704V.
#
# Archives the input stock boot.img with a verified SHA-256 manifest, verifies
# the new Image.gz-dtb carries the exact 252,059-byte tbx704-msm8953-qrd.dtb,
# unpacks boot.img via magiskboot, verifies ramdisk.cpio retains Magisk v27 and
# overlay.d ADB keys (boot/patch-boot-adb-keys.sh), swaps ONLY the kernel
# payload, confirms ramdisk.cpio SHA-256 is byte-identical, and repacks.
#
# Guardrails:
# - Requires explicit opt-in: DECK_LAB_KERNEL_TIER1=1
# - OFFLINE-FIRST: zero network calls.
# - ZERO-MOCK: emits STANDBY when opt-in is disabled or magiskboot/artifacts absent.
# - SELF-HEALING: refuses symlinks, fails closed on DTB mismatch or missing
#   overlay.d / Magisk entries, never invokes fastboot automatically.

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DTB_VERIFY_PY="$SCRIPT_DIR/dtb_verify.py"

BOOT_IMG=""
KERNEL_IMG=""
OUT_IMG=""
BACKUP_DIR=""
MAGISKBOOT=""
STANDALONE_DTB=""
PYTHON_BIN="python3"
SKIP_MAGISK_CHECK=0
DRY_RUN=0
ALLOW_STANDBY=0

usage() {
  cat >&2 <<'EOF'
Usage: DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/swap_boot_kernel.sh \
         --boot <boot.img> --kernel <Image.gz-dtb> --backup-dir <dir> \
         [--out <new-boot.img>] [options]

Options:
  --boot <path>         Input stock or Magisk-patched boot.img (required)
  --kernel <path>       New Tier-1 Image.gz-dtb kernel payload (required)
  --backup-dir <dir>    Directory to archive stock boot.img + SHA-256 manifest (required)
  --out <path>          Output repacked boot image (required unless --dry-run)
  --dtb <path>          Optional standalone tbx704-msm8953-qrd.dtb for byte-match check
  --magiskboot <path>   Explicit path to magiskboot binary (default: magiskboot on PATH)
  --python-bin <path>   Python 3 binary (default: python3)
  --skip-magisk-check   Skip Magisk v27 overlay.d binary check (overlay.d ADB keys still checked)
  --dry-run             Run all validations and unpack checks without writing --out or backup
  --allow-standby       Exit 0 when STANDBY due to missing magiskboot or input files
  -h, --help            Show this help message
EOF
}

emit_json_status() {
  _status="$1"
  _reason="$2"
  _detail="$3"
  printf '{"status":"%s","reason":"%s","detail":"%s"}\n' "$_status" "$_reason" "$_detail"
}

die() {
  printf 'ERROR: %s\n' "$1" >&2
  exit 1
}

refuse_symlink() {
  _p="$1"
  _label="$2"
  if [ -n "$_p" ] && [ -L "$_p" ]; then
    die "refusing symlink for $_label: $_p"
  fi
}

resolve_existing_path() {
  _p="$1"
  _dir=$(dirname -- "$_p")
  _base=$(basename -- "$_p")
  _abs_dir=$(CDPATH= cd -- "$_dir" && pwd)
  printf '%s/%s\n' "$_abs_dir" "$_base"
}

sha256_file() {
  _f="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$_f" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$_f" | awk '{print $1}'
  else
    "$PYTHON_BIN" -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$_f"
  fi
}

while [ $# -gt 0 ]; do
  case "$1" in
    --boot)
      [ $# -ge 2 ] || die "--boot requires a path argument"
      BOOT_IMG="$2"
      shift 2
      ;;
    --kernel)
      [ $# -ge 2 ] || die "--kernel requires a path argument"
      KERNEL_IMG="$2"
      shift 2
      ;;
    --out)
      [ $# -ge 2 ] || die "--out requires a path argument"
      OUT_IMG="$2"
      shift 2
      ;;
    --backup-dir)
      [ $# -ge 2 ] || die "--backup-dir requires a directory argument"
      BACKUP_DIR="$2"
      shift 2
      ;;
    --dtb)
      [ $# -ge 2 ] || die "--dtb requires a path argument"
      STANDALONE_DTB="$2"
      shift 2
      ;;
    --magiskboot)
      [ $# -ge 2 ] || die "--magiskboot requires a path argument"
      MAGISKBOOT="$2"
      shift 2
      ;;
    --python-bin)
      [ $# -ge 2 ] || die "--python-bin requires a path argument"
      PYTHON_BIN="$2"
      shift 2
      ;;
    --skip-magisk-check)
      SKIP_MAGISK_CHECK=1
      shift 1
      ;;
    --dry-run)
      DRY_RUN=1
      shift 1
      ;;
    --allow-standby)
      ALLOW_STANDBY=1
      shift 1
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

# Explicit opt-in guard
if [ "${DECK_LAB_KERNEL_TIER1:-0}" != "1" ]; then
  emit_json_status "STANDBY" "STANDBY_OPT_IN_DISABLED" "Set DECK_LAB_KERNEL_TIER1=1 to run kernel swap"
  exit 0
fi

[ -n "$BOOT_IMG" ] || { usage; die "--boot is required"; }
[ -n "$KERNEL_IMG" ] || { usage; die "--kernel is required"; }
[ -n "$BACKUP_DIR" ] || { usage; die "--backup-dir is required"; }
if [ "$DRY_RUN" -eq 0 ]; then
  [ -n "$OUT_IMG" ] || { usage; die "--out is required unless --dry-run is set"; }
fi

refuse_symlink "$BOOT_IMG" "--boot"
refuse_symlink "$KERNEL_IMG" "--kernel"
refuse_symlink "$OUT_IMG" "--out"
refuse_symlink "$BACKUP_DIR" "--backup-dir"
refuse_symlink "$MAGISKBOOT" "--magiskboot"
refuse_symlink "$STANDALONE_DTB" "--dtb"

if [ ! -f "$BOOT_IMG" ]; then
  emit_json_status "STANDBY" "STANDBY_BOOT_IMG_MISSING" "Input boot.img not found: $BOOT_IMG"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if [ ! -f "$KERNEL_IMG" ]; then
  emit_json_status "STANDBY" "STANDBY_KERNEL_IMG_MISSING" "Input Image.gz-dtb not found: $KERNEL_IMG"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if [ -z "$MAGISKBOOT" ]; then
  MAGISKBOOT=$(command -v magiskboot 2>/dev/null || true)
fi
if [ -z "$MAGISKBOOT" ] || [ ! -x "$MAGISKBOOT" ]; then
  emit_json_status "STANDBY" "STANDBY_MAGISKBOOT_MISSING" "magiskboot executable not found"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi
refuse_symlink "$MAGISKBOOT" "resolved magiskboot"

BOOT_IMG_ABS=$(resolve_existing_path "$BOOT_IMG")
KERNEL_IMG_ABS=$(resolve_existing_path "$KERNEL_IMG")
MAGISKBOOT_ABS=$(resolve_existing_path "$MAGISKBOOT")

if [ "$DRY_RUN" -eq 0 ]; then
  OUT_DIR_PARENT=$(dirname -- "$OUT_IMG")
  [ -d "$OUT_DIR_PARENT" ] || die "output directory does not exist: $OUT_DIR_PARENT"
  OUT_IMG_ABS="$(CDPATH= cd -- "$OUT_DIR_PARENT" && pwd)/$(basename -- "$OUT_IMG")"
else
  OUT_IMG_ABS=""
fi

# Step 1: Verify Image.gz-dtb DTB size (exact 252,059 bytes) before touching boot.img
if [ -n "$STANDALONE_DTB" ]; then
  [ -f "$STANDALONE_DTB" ] || die "standalone DTB not found: $STANDALONE_DTB"
  DTB_JSON=$("$PYTHON_BIN" "$DTB_VERIFY_PY" --image "$KERNEL_IMG_ABS" --dtb "$STANDALONE_DTB" --compact) || \
    die "DTB verification failed for $KERNEL_IMG_ABS"
else
  DTB_JSON=$("$PYTHON_BIN" "$DTB_VERIFY_PY" --image "$KERNEL_IMG_ABS" --compact) || \
    die "DTB verification failed for $KERNEL_IMG_ABS"
fi

STOCK_SHA256=$(sha256_file "$BOOT_IMG_ABS")
KERNEL_SHA256=$(sha256_file "$KERNEL_IMG_ABS")
STOCK_SIZE=$(wc -c < "$BOOT_IMG_ABS" | tr -d ' ')

# Step 2: Unpack boot.img in isolated temporary directories:
# - UNPACK_DIR uses `unpack -n` so kernel and ramdisk.cpio stay raw (no decompression)
# - INSPECT_DIR uses plain `unpack` so `magiskboot cpio` can inspect decompressed ramdisk.cpio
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

WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/deck_tier1_swap.XXXXXX")

UNPACK_DIR="$WORK_DIR/unpack"
INSPECT_DIR="$WORK_DIR/inspect"
mkdir -p "$UNPACK_DIR" "$INSPECT_DIR"

(
  cd "$UNPACK_DIR"
  "$MAGISKBOOT_ABS" unpack -n "$BOOT_IMG_ABS" >/dev/null
  [ -f ramdisk.cpio ] || die "magiskboot unpack -n did not produce ramdisk.cpio"
)

(
  cd "$INSPECT_DIR"
  "$MAGISKBOOT_ABS" unpack "$BOOT_IMG_ABS" >/dev/null
  [ -f ramdisk.cpio ] || die "magiskboot unpack did not produce ramdisk.cpio"

  # Verify overlay.d ADB key restore entries (from boot/patch-boot-adb-keys.sh:L188-L206)
  for _entry in \
    overlay.d/init.deck_adb.rc \
    overlay.d/sbin/restore-adb-keys.sh \
    overlay.d/sbin/deck_adb_keys; do
    "$MAGISKBOOT_ABS" cpio ramdisk.cpio "exists $_entry" >/dev/null 2>&1 || \
      die "verification failed: required ADB entry $_entry missing from ramdisk.cpio"
  done

  # Verify Magisk v27 entries (from boot/patch-boot-adb-keys.sh:L208-L216)
  if [ "$SKIP_MAGISK_CHECK" -eq 0 ]; then
    for _magisk_entry in \
      overlay.d/sbin/magisk32.xz \
      overlay.d/sbin/magisk64.xz \
      overlay.d/sbin/stub.xz; do
      "$MAGISKBOOT_ABS" cpio ramdisk.cpio "exists $_magisk_entry" >/dev/null 2>&1 || \
        die "verification failed: required Magisk v27 entry $_magisk_entry missing from ramdisk.cpio"
    done
  fi
)

RAMDISK_SHA_BEFORE=$(sha256_file "$UNPACK_DIR/ramdisk.cpio")

# Swap ONLY the raw kernel payload and remove any stale split kernel_dtb
rm -f "$UNPACK_DIR/kernel_dtb"
cp "$KERNEL_IMG_ABS" "$UNPACK_DIR/kernel"

RAMDISK_SHA_AFTER=$(sha256_file "$UNPACK_DIR/ramdisk.cpio")
[ "$RAMDISK_SHA_BEFORE" = "$RAMDISK_SHA_AFTER" ] || \
  die "ramdisk.cpio SHA-256 changed unexpectedly during kernel swap"

if [ "$DRY_RUN" -eq 1 ]; then
  "$PYTHON_BIN" - "$BOOT_IMG_ABS" "$STOCK_SHA256" "$KERNEL_IMG_ABS" "$KERNEL_SHA256" \
    "$RAMDISK_SHA_BEFORE" "$BACKUP_DIR" "$DTB_JSON" <<'PYEOF'
import json, sys
boot_img, stock_sha, kernel_img, kernel_sha, ramdisk_sha, backup_dir, dtb_json = sys.argv[1:8]
print(json.dumps({
    "status": "DRY_RUN_PASS",
    "reason": "OK",
    "boot_img": boot_img,
    "stock_boot_sha256": stock_sha,
    "kernel_img": kernel_img,
    "kernel_sha256": kernel_sha,
    "ramdisk_cpio_sha256": ramdisk_sha,
    "backup_dir": backup_dir,
    "dtb_verification": json.loads(dtb_json),
}, separators=(",", ":"), sort_keys=True))
PYEOF
  exit 0
fi

# Step 3: Archive stock boot.img with verified SHA-256 manifest before repacking
mkdir -p "$BACKUP_DIR"
BACKUP_DIR_ABS=$(CDPATH= cd -- "$BACKUP_DIR" && pwd)
ARCHIVED_STOCK="$BACKUP_DIR_ABS/stock_boot.img"
SHA_MANIFEST="$BACKUP_DIR_ABS/stock_boot.sha256"
ROLLBACK_MANIFEST="$BACKUP_DIR_ABS/rollback_manifest.json"

refuse_symlink "$ARCHIVED_STOCK" "archived stock_boot.img"
refuse_symlink "$SHA_MANIFEST" "stock_boot.sha256"
refuse_symlink "$ROLLBACK_MANIFEST" "rollback_manifest.json"

cp "$BOOT_IMG_ABS" "$ARCHIVED_STOCK"
chmod 0600 "$ARCHIVED_STOCK"
ARCHIVED_SHA256=$(sha256_file "$ARCHIVED_STOCK")
[ "$ARCHIVED_SHA256" = "$STOCK_SHA256" ] || \
  die "archived stock_boot.img SHA-256 mismatch ($ARCHIVED_SHA256 != $STOCK_SHA256)"

printf '%s  stock_boot.img\n' "$STOCK_SHA256" > "$SHA_MANIFEST"

# Step 4: Stage, repack without recompression, verify round-trip, and promote atomically
OUT_DIR=$(dirname -- "$OUT_IMG_ABS")
OUT_BASE=$(basename -- "$OUT_IMG_ABS")
STAGED_OUT=$(mktemp "$OUT_DIR/.${OUT_BASE}.tmp.XXXXXX")

(
  cd "$UNPACK_DIR"
  "$MAGISKBOOT_ABS" repack -n "$BOOT_IMG_ABS" "$STAGED_OUT" >/dev/null
)

[ -s "$STAGED_OUT" ] || die "magiskboot repack -n produced empty or missing output: $STAGED_OUT"

# Post-repack verification: re-unpack staged image with -n and confirm exact kernel, DTB, and ramdisk
VERIFY_DIR="$WORK_DIR/verify"
mkdir -p "$VERIFY_DIR"
(
  cd "$VERIFY_DIR"
  "$MAGISKBOOT_ABS" unpack -n "$STAGED_OUT" >/dev/null
)

[ -f "$VERIFY_DIR/kernel" ] || die "post-repack verification failed: magiskboot unpack -n did not produce kernel"
[ -f "$VERIFY_DIR/ramdisk.cpio" ] || die "post-repack verification failed: magiskboot unpack -n did not produce ramdisk.cpio"

if [ -f "$VERIFY_DIR/kernel_dtb" ]; then
  VERIFY_KERNEL="$VERIFY_DIR/reconstructed_kernel"
  cat "$VERIFY_DIR/kernel" "$VERIFY_DIR/kernel_dtb" > "$VERIFY_KERNEL"
else
  VERIFY_KERNEL="$VERIFY_DIR/kernel"
fi

REPACKED_KERNEL_SHA256=$(sha256_file "$VERIFY_KERNEL")
[ "$REPACKED_KERNEL_SHA256" = "$KERNEL_SHA256" ] || \
  die "post-repack verification failed: kernel SHA-256 mismatch ($REPACKED_KERNEL_SHA256 != $KERNEL_SHA256)"

if [ -n "$STANDALONE_DTB" ]; then
  "$PYTHON_BIN" "$DTB_VERIFY_PY" --image "$VERIFY_KERNEL" --dtb "$STANDALONE_DTB" --compact >/dev/null || \
    die "post-repack verification failed: DTB verification failed for repacked kernel payload"
else
  "$PYTHON_BIN" "$DTB_VERIFY_PY" --image "$VERIFY_KERNEL" --compact >/dev/null || \
    die "post-repack verification failed: DTB verification failed for repacked kernel payload"
fi

RAMDISK_SHA_REPACKED=$(sha256_file "$VERIFY_DIR/ramdisk.cpio")
[ "$RAMDISK_SHA_REPACKED" = "$RAMDISK_SHA_BEFORE" ] || \
  die "post-repack verification failed: ramdisk.cpio SHA-256 mismatch ($RAMDISK_SHA_REPACKED != $RAMDISK_SHA_BEFORE)"

mv -f "$STAGED_OUT" "$OUT_IMG_ABS"
STAGED_OUT=""

OUT_SHA256=$(sha256_file "$OUT_IMG_ABS")
TS_UTC=$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "1970-01-01T00:00:00Z")

"$PYTHON_BIN" - "$ROLLBACK_MANIFEST" "$TS_UTC" "$BOOT_IMG_ABS" "$ARCHIVED_STOCK" \
  "$STOCK_SHA256" "$STOCK_SIZE" "$KERNEL_IMG_ABS" "$KERNEL_SHA256" \
  "$RAMDISK_SHA_BEFORE" "$OUT_IMG_ABS" "$OUT_SHA256" "$DTB_JSON" <<'PYEOF'
import json, sys
from pathlib import Path

(
    manifest_path,
    ts_utc,
    orig_boot,
    archived_stock,
    stock_sha,
    stock_size,
    kernel_img,
    kernel_sha,
    ramdisk_sha,
    out_img,
    out_sha,
    dtb_json,
) = sys.argv[1:13]

payload = {
    "status": "PASS",
    "reason": "OK",
    "created_utc": ts_utc,
    "source_boot_img": orig_boot,
    "archived_stock_boot_img": archived_stock,
    "stock_boot_filename": "stock_boot.img",
    "stock_boot_sha256": stock_sha,
    "stock_boot_bytes": int(stock_size),
    "kernel_img": kernel_img,
    "kernel_sha256": kernel_sha,
    "ramdisk_cpio_sha256": ramdisk_sha,
    "swapped_boot_img": out_img,
    "swapped_boot_sha256": out_sha,
    "dtb_verification": json.loads(dtb_json),
    "next_steps": {
        "ram_test_preferred": f"fastboot boot {out_img}",
        "flash_if_ram_boot_unsupported": f"fastboot flash boot {out_img}",
        "rollback_command": f"DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/rollback_boot.sh --backup-dir {Path(manifest_path).parent}",
    },
}
Path(manifest_path).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
PYEOF
