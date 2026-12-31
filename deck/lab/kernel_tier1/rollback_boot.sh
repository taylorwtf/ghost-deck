#!/bin/sh
# rollback_boot.sh - One-command verified stock boot.img rollback script.
#
# Validates the archived stock_boot.img SHA-256 against stock_boot.sha256 (and
# rollback_manifest.json if present), failing closed on any missing file,
# symlink, or checksum mismatch before touching fastboot.
#
# By default, emits the exact verified `fastboot flash boot` command as JSON.
# Pass `--execute` to run fastboot directly after SHA-256 verification succeeds.
#
# Guardrails:
# - Requires explicit opt-in: DECK_LAB_KERNEL_TIER1=1
# - OFFLINE-FIRST: zero network calls.
# - ZERO-MOCK: emits STANDBY when opt-in is disabled or fastboot is absent.
# - SELF-HEALING: refuses symlinks and fails closed on SHA-256 mismatch.

set -eu

BACKUP_DIR=""
SERIAL=""
FASTBOOT_BIN=""
PYTHON_BIN="python3"
EXECUTE=0
ALLOW_STANDBY=0

usage() {
  cat >&2 <<'EOF'
Usage: DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/rollback_boot.sh \
         --backup-dir <dir> [--serial <id>] [--fastboot <path>] [--execute]

Options:
  --backup-dir <dir>   Backup directory produced by swap_boot_kernel.sh (required)
  --serial <id>        Optional fastboot device serial (-s <id>)
  --fastboot <path>    Explicit path to fastboot binary (default: fastboot on PATH)
  --python-bin <path>  Python 3 binary (default: python3)
  --execute            Execute `fastboot flash boot` after SHA-256 verification
  --allow-standby      Exit 0 when STANDBY due to missing fastboot in --execute mode
  -h, --help           Show this help message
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

resolve_executable_path() {
  _p="$1"
  [ -n "$_p" ] || return 1
  case "$_p" in
    */*) ;;
    *)
      _p=$(command -v -- "$_p" 2>/dev/null || true)
      case "$_p" in
        */*) ;;
        *) return 1 ;;
      esac
      ;;
  esac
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
    --backup-dir)
      [ $# -ge 2 ] || die "--backup-dir requires a directory argument"
      BACKUP_DIR="$2"
      shift 2
      ;;
    --serial)
      [ $# -ge 2 ] || die "--serial requires a device serial"
      SERIAL="$2"
      shift 2
      ;;
    --fastboot)
      [ $# -ge 2 ] || die "--fastboot requires a path argument"
      FASTBOOT_BIN="$2"
      shift 2
      ;;
    --python-bin)
      [ $# -ge 2 ] || die "--python-bin requires a path argument"
      PYTHON_BIN="$2"
      shift 2
      ;;
    --execute)
      EXECUTE=1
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
  emit_json_status "STANDBY" "STANDBY_OPT_IN_DISABLED" "Set DECK_LAB_KERNEL_TIER1=1 to run rollback"
  exit 0
fi

[ -n "$BACKUP_DIR" ] || { usage; die "--backup-dir is required"; }
refuse_symlink "$BACKUP_DIR" "--backup-dir"
[ -d "$BACKUP_DIR" ] || die "backup directory not found: $BACKUP_DIR"

BACKUP_DIR_ABS=$(CDPATH= cd -- "$BACKUP_DIR" && pwd)
STOCK_IMG="$BACKUP_DIR_ABS/stock_boot.img"
SHA_MANIFEST="$BACKUP_DIR_ABS/stock_boot.sha256"
ROLLBACK_MANIFEST="$BACKUP_DIR_ABS/rollback_manifest.json"

refuse_symlink "$STOCK_IMG" "stock_boot.img"
refuse_symlink "$SHA_MANIFEST" "stock_boot.sha256"
refuse_symlink "$ROLLBACK_MANIFEST" "rollback_manifest.json"

[ -f "$STOCK_IMG" ] || die "archived stock_boot.img missing: $STOCK_IMG"
[ -f "$SHA_MANIFEST" ] || die "SHA-256 manifest missing: $SHA_MANIFEST"

EXPECTED_SHA256=$(awk 'NR==1 {print $1}' "$SHA_MANIFEST")
case "$EXPECTED_SHA256" in
  ''|*[!0-9a-fA-F]*)
    die "malformed SHA-256 in $SHA_MANIFEST"
    ;;
esac
[ "${#EXPECTED_SHA256}" -eq 64 ] || die "invalid SHA-256 length in $SHA_MANIFEST"

ACTUAL_SHA256=$(sha256_file "$STOCK_IMG")
[ "$ACTUAL_SHA256" = "$EXPECTED_SHA256" ] || \
  die "SHA-256 mismatch for $STOCK_IMG (expected $EXPECTED_SHA256, actual $ACTUAL_SHA256)"

# Cross-check rollback_manifest.json if present
if [ -e "$ROLLBACK_MANIFEST" ]; then
  [ -f "$ROLLBACK_MANIFEST" ] || \
    die "rollback_manifest.json exists and is not a regular file: $ROLLBACK_MANIFEST"
  MANIFEST_SHA256=$("$PYTHON_BIN" - "$ROLLBACK_MANIFEST" <<'PYEOF' || true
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
  [ -n "$MANIFEST_SHA256" ] || \
    die "malformed rollback_manifest.json: $ROLLBACK_MANIFEST"
  [ "$MANIFEST_SHA256" = "$ACTUAL_SHA256" ] || \
    die "rollback_manifest.json SHA-256 mismatch ($MANIFEST_SHA256 != $ACTUAL_SHA256)"
fi

if [ -n "$SERIAL" ]; then
  FB_DISPLAY_CMD="fastboot -s $SERIAL flash boot $STOCK_IMG"
else
  FB_DISPLAY_CMD="fastboot flash boot $STOCK_IMG"
fi

if [ "$EXECUTE" -eq 0 ]; then
  "$PYTHON_BIN" - "$STOCK_IMG" "$ACTUAL_SHA256" "$FB_DISPLAY_CMD" <<'PYEOF'
import json, sys
stock_img, sha256, cmd = sys.argv[1:4]
print(json.dumps({
    "status": "READY",
    "reason": "SHA256_VERIFIED",
    "executed": False,
    "stock_boot_img": stock_img,
    "verified_sha256": sha256,
    "command": cmd,
    "post_flash_command": "fastboot reboot",
}, separators=(",", ":"), sort_keys=True))
PYEOF
  exit 0
fi

# --execute mode: verify fastboot binary exists
if [ -z "$FASTBOOT_BIN" ]; then
  FASTBOOT_BIN=$(command -v fastboot 2>/dev/null || true)
fi
FASTBOOT_BIN_ABS=$(resolve_executable_path "$FASTBOOT_BIN" || true)
if [ -z "$FASTBOOT_BIN_ABS" ] || [ ! -f "$FASTBOOT_BIN_ABS" ] || [ ! -x "$FASTBOOT_BIN_ABS" ]; then
  emit_json_status "STANDBY" "STANDBY_FASTBOOT_MISSING" "fastboot executable not found"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if [ -n "$SERIAL" ]; then
  "$FASTBOOT_BIN_ABS" -s "$SERIAL" flash boot "$STOCK_IMG"
else
  "$FASTBOOT_BIN_ABS" flash boot "$STOCK_IMG"
fi

"$PYTHON_BIN" - "$STOCK_IMG" "$ACTUAL_SHA256" "$FB_DISPLAY_CMD" <<'PYEOF'
import json, sys
stock_img, sha256, cmd = sys.argv[1:4]
print(json.dumps({
    "status": "EXECUTED",
    "reason": "ROLLBACK_FLASHED",
    "executed": True,
    "stock_boot_img": stock_img,
    "verified_sha256": sha256,
    "command": cmd,
    "post_flash_command": "fastboot reboot",
}, separators=(",", ":"), sort_keys=True))
PYEOF
