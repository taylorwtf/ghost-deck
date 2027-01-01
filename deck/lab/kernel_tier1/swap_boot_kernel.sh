#!/bin/sh
# swap_boot_kernel.sh - Offline Python boot.img repacker & magiskboot audit wrapper for TB-X704V.
#
# Archives the input stock boot.img with a verified SHA-256 manifest, verifies
# the new Image.gz-dtb carries the exact 252,059-byte tbx704-msm8953-qrd.dtb,
# audits ramdisk.cpio read-only via magiskboot to confirm Magisk v27 and
# overlay.d ADB keys (boot/patch-boot-adb-keys.sh), swaps ONLY the kernel
# payload via pure-Python bootimg_swap.py (preserving ramdisk, second stage,
# and trailing AVB/signature metadata verbatim), and verifies post-swap
# kernel and ramdisk SHA-256 identity before committing backup and output.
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
BOOTIMG_SWAP_PY="$SCRIPT_DIR/bootimg_swap.py"

BOOT_IMG=""
KERNEL_IMG=""
OUT_IMG=""
BACKUP_DIR=""
MAGISKBOOT=""
STANDALONE_DTB=""
PYTHON_BIN="python3"
SKIP_MAGISK_CHECK=0
OVERWRITE_BACKUP=0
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
  --overwrite-backup    Allow overwriting existing backup files in --backup-dir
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
  [ -n "$_p" ] || return 0
  _check="$_p"
  while [ "$_check" != "/" ]; do
    case "$_check" in
      */) _check="${_check%/}" ;;
      *) break ;;
    esac
  done
  if [ -L "$_check" ]; then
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

resolve_executable_path() {
  _p="$1"
  [ -n "$_p" ] || return 1
  if command -v readlink >/dev/null 2>&1; then
    _resolved=$(readlink -f -- "$_p" 2>/dev/null || true)
    if [ -n "$_resolved" ]; then
      printf '%s\n' "$_resolved"
      return 0
    fi
  fi
  if command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    _resolved=$("$PYTHON_BIN" -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$_p" 2>/dev/null || true)
    if [ -n "$_resolved" ]; then
      printf '%s\n' "$_resolved"
      return 0
    fi
  fi
  return 1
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
    --overwrite-backup)
      OVERWRITE_BACKUP=1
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
MAGISKBOOT_ABS=$(resolve_executable_path "$MAGISKBOOT" || true)
if [ -z "$MAGISKBOOT_ABS" ] || [ ! -f "$MAGISKBOOT_ABS" ] || [ ! -x "$MAGISKBOOT_ABS" ]; then
  emit_json_status "STANDBY" "STANDBY_MAGISKBOOT_MISSING" "magiskboot executable not found"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

[ -f "$DTB_VERIFY_PY" ] || die "missing DTB verifier: $DTB_VERIFY_PY"
[ -f "$BOOTIMG_SWAP_PY" ] || die "missing bootimg repacker: $BOOTIMG_SWAP_PY"

BOOT_IMG_ABS=$(resolve_existing_path "$BOOT_IMG")
KERNEL_IMG_ABS=$(resolve_existing_path "$KERNEL_IMG")

if [ "$DRY_RUN" -eq 0 ]; then
  [ ! -d "$OUT_IMG" ] || die "--out exists and is a directory: $OUT_IMG"
  OUT_DIR_PARENT=$(dirname -- "$OUT_IMG")
  [ -d "$OUT_DIR_PARENT" ] || die "output directory does not exist: $OUT_DIR_PARENT"
  OUT_DIR_PARENT_ABS=$(CDPATH= cd -- "$OUT_DIR_PARENT" && pwd)
  OUT_IMG_ABS="$OUT_DIR_PARENT_ABS/$(basename -- "$OUT_IMG")"
  [ ! -d "$OUT_IMG_ABS" ] || die "--out exists and is a directory: $OUT_IMG_ABS"
else
  OUT_DIR_PARENT_ABS=""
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

# Step 2: Unpack boot.img in an isolated temporary directory and verify ramdisk entries
WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/deck_tier1_swap.XXXXXX")
ARCHIVED_TMP=""
SHA_MANIFEST_TMP=""
ROLLBACK_MANIFEST_TMP=""
OUT_TMP=""
cleanup() {
  rm -rf "$WORK_DIR"
  if [ -n "$ARCHIVED_TMP" ]; then
    rm -f "$ARCHIVED_TMP"
  fi
  if [ -n "$SHA_MANIFEST_TMP" ]; then
    rm -f "$SHA_MANIFEST_TMP"
  fi
  if [ -n "$ROLLBACK_MANIFEST_TMP" ]; then
    rm -f "$ROLLBACK_MANIFEST_TMP"
  fi
  if [ -n "$OUT_TMP" ]; then
    rm -f "$OUT_TMP"
  fi
}

handle_signal() {
  _sig_rc="$1"
  trap - EXIT INT TERM
  cleanup
  exit "$_sig_rc"
}

trap cleanup EXIT
trap 'handle_signal 130' INT
trap 'handle_signal 143' TERM

INSPECT_DIR="$WORK_DIR/inspect"
mkdir -p "$INSPECT_DIR"

# Read-only ramdisk audit: unpack without -n in an isolated inspect directory so
# magiskboot cpio reads an uncompressed ramdisk.cpio (matching boot/patch-boot-adb-keys.sh:L269-L297).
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

# Validate ANDROID! v0/v1 boot header and simulate pure-Python kernel swap in memory
DRY_SWAP_JSON=$("$PYTHON_BIN" "$BOOTIMG_SWAP_PY" \
  --boot "$BOOT_IMG_ABS" --kernel "$KERNEL_IMG_ABS" --dry-run --compact) || \
  die "bootimg_swap preflight validation failed for $BOOT_IMG_ABS"

RAMDISK_SHA_BEFORE=$("$PYTHON_BIN" - "$DRY_SWAP_JSON" <<'PYEOF'
import json, sys
data = json.loads(sys.argv[1])
if not data.get("ok") or not data.get("ramdisk_sha256"):
    sys.exit(1)
print(data["ramdisk_sha256"])
PYEOF
) || die "bootimg_swap preflight did not report ramdisk_sha256"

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

# Step 3: Preflight-validate --backup-dir without creating or modifying files before repacking
REUSE_EXISTING_BACKUP=0
if [ -e "$BACKUP_DIR" ]; then
  [ -d "$BACKUP_DIR" ] || die "--backup-dir exists and is not a directory: $BACKUP_DIR"
  BACKUP_DIR_ABS=$(CDPATH= cd -- "$BACKUP_DIR" && pwd)
  ARCHIVED_STOCK="$BACKUP_DIR_ABS/stock_boot.img"
  SHA_MANIFEST="$BACKUP_DIR_ABS/stock_boot.sha256"
  ROLLBACK_MANIFEST="$BACKUP_DIR_ABS/rollback_manifest.json"

  refuse_symlink "$ARCHIVED_STOCK" "archived stock_boot.img"
  refuse_symlink "$SHA_MANIFEST" "stock_boot.sha256"
  refuse_symlink "$ROLLBACK_MANIFEST" "rollback_manifest.json"

  [ ! -d "$ARCHIVED_STOCK" ] || die "archived stock_boot.img exists and is a directory: $ARCHIVED_STOCK"
  [ ! -d "$SHA_MANIFEST" ] || die "stock_boot.sha256 exists and is a directory: $SHA_MANIFEST"
  [ ! -d "$ROLLBACK_MANIFEST" ] || die "rollback_manifest.json exists and is a directory: $ROLLBACK_MANIFEST"

  if [ -e "$ARCHIVED_STOCK" ] || [ -e "$SHA_MANIFEST" ] || [ -e "$ROLLBACK_MANIFEST" ]; then
    if [ "$OVERWRITE_BACKUP" -eq 0 ]; then
      [ -f "$ARCHIVED_STOCK" ] || \
        die "existing backup in $BACKUP_DIR_ABS is incomplete: missing stock_boot.img (pass --overwrite-backup to replace)"
      [ -f "$SHA_MANIFEST" ] || \
        die "existing backup in $BACKUP_DIR_ABS is incomplete: missing stock_boot.sha256 (pass --overwrite-backup to replace)"
      [ -f "$ROLLBACK_MANIFEST" ] || \
        die "existing backup in $BACKUP_DIR_ABS is incomplete: missing rollback_manifest.json (pass --overwrite-backup to replace)"

      EXISTING_EXPECTED_SHA=$(awk 'NR==1 {print $1}' "$SHA_MANIFEST")
      case "$EXISTING_EXPECTED_SHA" in
        ''|*[!0-9a-fA-F]*)
          die "malformed SHA-256 in existing $SHA_MANIFEST (pass --overwrite-backup to replace)"
          ;;
      esac
      [ "${#EXISTING_EXPECTED_SHA}" -eq 64 ] || \
        die "invalid SHA-256 length in existing $SHA_MANIFEST (pass --overwrite-backup to replace)"
      [ "$EXISTING_EXPECTED_SHA" = "$STOCK_SHA256" ] || \
        die "existing backup SHA-256 mismatch in $SHA_MANIFEST ($EXISTING_EXPECTED_SHA != $STOCK_SHA256; pass --overwrite-backup to replace)"

      EXISTING_ACTUAL_SHA=$(sha256_file "$ARCHIVED_STOCK")
      [ "$EXISTING_ACTUAL_SHA" = "$STOCK_SHA256" ] || \
        die "existing backup SHA-256 mismatch in $ARCHIVED_STOCK ($EXISTING_ACTUAL_SHA != $STOCK_SHA256; pass --overwrite-backup to replace)"

      EXISTING_MANIFEST_SHA=$("$PYTHON_BIN" - "$ROLLBACK_MANIFEST" <<'PYEOF' || true
import json, sys
try:
    with open(sys.argv[1], "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        sys.exit(1)
    val = data.get("stock_boot_sha256", "")
    if not isinstance(val, str) or not val:
        sys.exit(1)
    print(val)
except Exception:
    sys.exit(1)
PYEOF
)
      [ -n "$EXISTING_MANIFEST_SHA" ] || \
        die "malformed existing $ROLLBACK_MANIFEST (pass --overwrite-backup to replace)"
      [ "$EXISTING_MANIFEST_SHA" = "$STOCK_SHA256" ] || \
        die "existing backup SHA-256 mismatch in $ROLLBACK_MANIFEST ($EXISTING_MANIFEST_SHA != $STOCK_SHA256; pass --overwrite-backup to replace)"

      REUSE_EXISTING_BACKUP=1
    fi
  fi
fi

# Step 4: Repack boot image via pure-Python bootimg_swap.py into a staged temp file
# and independently verify embedded kernel, ramdisk, tail, and header SHA-1 ID.
OUT_TMP=$(mktemp "$OUT_DIR_PARENT_ABS/.$(basename -- "$OUT_IMG_ABS").tmp.XXXXXX")
"$PYTHON_BIN" "$BOOTIMG_SWAP_PY" \
  --boot "$BOOT_IMG_ABS" --kernel "$KERNEL_IMG_ABS" --out "$OUT_TMP" --compact >/dev/null || \
  die "bootimg_swap failed to repack staged image $OUT_TMP"

[ -f "$OUT_TMP" ] || die "bootimg_swap did not produce staged image $OUT_TMP"

set +e
VERIFY_JSON=$("$PYTHON_BIN" "$BOOTIMG_SWAP_PY" \
  --boot "$BOOT_IMG_ABS" --kernel "$KERNEL_IMG_ABS" --verify "$OUT_TMP" --compact)
VERIFY_RC=$?
set -e

if [ "$VERIFY_RC" -ne 0 ]; then
  VERIFY_ERR=$("$PYTHON_BIN" - "$VERIFY_JSON" "$KERNEL_SHA256" "$RAMDISK_SHA_BEFORE" <<'PYEOF' || true
import json, sys
try:
    data = json.loads(sys.argv[1])
except Exception:
    print("post-repack verification failed: unreadable verify output")
    sys.exit(0)
exp_k, exp_r = sys.argv[2], sys.argv[3]
errs = data.get("errors") or []
act_k = data.get("swapped_kernel_sha256")
act_r = data.get("swapped_ramdisk_sha256")
if "KERNEL_PAYLOAD_MISMATCH" in errs or "KERNEL_SIZE_MISMATCH" in " ".join(errs) or (act_k and act_k != exp_k):
    print(f"post-repack verification failed: kernel SHA-256 mismatch ({act_k} != {exp_k})")
elif "RAMDISK_PAYLOAD_MISMATCH" in errs or (act_r and act_r != exp_r):
    print(f"post-repack verification failed: ramdisk.cpio SHA-256 mismatch ({act_r} != {exp_r})")
else:
    detail = data.get("error") or (errs[0] if errs else "unknown error")
    print(f"post-repack verification failed: {detail}")
PYEOF
)
  die "${VERIFY_ERR:-post-repack verification failed}"
fi

# Step 5: Stage backup files and rollback manifest, then commit backup before --out
mkdir -p "$BACKUP_DIR"
BACKUP_DIR_ABS=$(CDPATH= cd -- "$BACKUP_DIR" && pwd)
ARCHIVED_STOCK="$BACKUP_DIR_ABS/stock_boot.img"
SHA_MANIFEST="$BACKUP_DIR_ABS/stock_boot.sha256"
ROLLBACK_MANIFEST="$BACKUP_DIR_ABS/rollback_manifest.json"

if [ "$REUSE_EXISTING_BACKUP" -eq 0 ]; then
  ARCHIVED_TMP=$(mktemp "$BACKUP_DIR_ABS/.stock_boot.img.tmp.XXXXXX")
  cp "$BOOT_IMG_ABS" "$ARCHIVED_TMP"
  chmod 0600 "$ARCHIVED_TMP"
  ARCHIVED_SHA256=$(sha256_file "$ARCHIVED_TMP")
  [ "$ARCHIVED_SHA256" = "$STOCK_SHA256" ] || \
    die "archived stock_boot.img SHA-256 mismatch ($ARCHIVED_SHA256 != $STOCK_SHA256)"

  SHA_MANIFEST_TMP=$(mktemp "$BACKUP_DIR_ABS/.stock_boot.sha256.tmp.XXXXXX")
  printf '%s  stock_boot.img\n' "$STOCK_SHA256" > "$SHA_MANIFEST_TMP"
fi

OUT_SHA256=$(sha256_file "$OUT_TMP")
TS_UTC=$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo "1970-01-01T00:00:00Z")

ROLLBACK_MANIFEST_TMP=$(mktemp "$BACKUP_DIR_ABS/.rollback_manifest.json.tmp.XXXXXX")
RESULT_JSON=$("$PYTHON_BIN" - "$ROLLBACK_MANIFEST_TMP" "$TS_UTC" "$BOOT_IMG_ABS" "$ARCHIVED_STOCK" \
  "$STOCK_SHA256" "$STOCK_SIZE" "$KERNEL_IMG_ABS" "$KERNEL_SHA256" \
  "$RAMDISK_SHA_BEFORE" "$OUT_IMG_ABS" "$OUT_SHA256" "$DTB_JSON" <<'PYEOF'
import json, sys
from pathlib import Path

(
    manifest_tmp_path,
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
        "rollback_command": f"DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/rollback_boot.sh --backup-dir {Path(manifest_tmp_path).parent}",
    },
}
Path(manifest_tmp_path).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
PYEOF
)

if [ "$REUSE_EXISTING_BACKUP" -eq 0 ]; then
  mv -f "$ARCHIVED_TMP" "$ARCHIVED_STOCK"
  ARCHIVED_TMP=""
  mv -f "$SHA_MANIFEST_TMP" "$SHA_MANIFEST"
  SHA_MANIFEST_TMP=""
fi
mv -f "$ROLLBACK_MANIFEST_TMP" "$ROLLBACK_MANIFEST"
ROLLBACK_MANIFEST_TMP=""
mv -f "$OUT_TMP" "$OUT_IMG_ABS"
OUT_TMP=""
printf '%s\n' "$RESULT_JSON"
