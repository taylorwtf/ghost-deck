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

json_escape_sh() {
  _JSON_IN="$1" awk 'BEGIN {
    for (i = 1; i < 32; i++) {
      ctrl[sprintf("%c", i)] = sprintf("\\u%04x", i)
    }
    ctrl["\b"] = "\\b"
    ctrl["\f"] = "\\f"
    ctrl["\n"] = "\\n"
    ctrl["\r"] = "\\r"
    ctrl["\t"] = "\\t"
    s = ENVIRON["_JSON_IN"]
    out = ""
    n = length(s)
    for (i = 1; i <= n; i++) {
      c = substr(s, i, 1)
      if (c == "\\") out = out "\\\\"
      else if (c == "\"") out = out "\\\""
      else if (c in ctrl) out = out ctrl[c]
      else out = out c
    }
    printf "%s", out
  }'
}

emit_json_status() {
  _status="$1"
  _reason="$2"
  _detail="$3"
  if command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    if "$PYTHON_BIN" - "$_status" "$_reason" "$_detail" <<'PYEOF'
import json, sys
print(json.dumps({
    "status": sys.argv[1],
    "reason": sys.argv[2],
    "detail": sys.argv[3],
}, separators=(",", ":")))
PYEOF
    then
      return 0
    fi
  fi
  printf '{"status":"%s","reason":"%s","detail":"%s"}\n' \
    "$(json_escape_sh "$_status")" \
    "$(json_escape_sh "$_reason")" \
    "$(json_escape_sh "$_detail")"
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
  _out=""
  if command -v sha256sum >/dev/null 2>&1; then
    _out=$(sha256sum < "$_f") || return 1
  elif command -v shasum >/dev/null 2>&1; then
    _out=$(shasum -a 256 < "$_f") || return 1
  else
    _out=$("$PYTHON_BIN" -c 'import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as fh:
    while True:
        chunk = fh.read(1048576)
        if not chunk:
            break
        h.update(chunk)
print(h.hexdigest())' "$_f") || return 1
  fi
  _hash="${_out%%[[:space:]]*}"
  _hash=$(printf '%s' "$_hash" | tr 'A-F' 'a-f')
  case "$_hash" in
    ''|*[!0-9a-f]*)
      return 1
      ;;
  esac
  [ "${#_hash}" -eq 64 ] || return 1
  printf '%s\n' "$_hash"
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
EXPECTED_SHA256=$(printf '%s' "$EXPECTED_SHA256" | tr 'A-F' 'a-f')

ACTUAL_SHA256=$(sha256_file "$STOCK_IMG")
[ "$ACTUAL_SHA256" = "$EXPECTED_SHA256" ] || \
  die "SHA-256 mismatch for $STOCK_IMG (expected $EXPECTED_SHA256, actual $ACTUAL_SHA256)"

# Cross-check rollback_manifest.json if present
if [ -f "$ROLLBACK_MANIFEST" ]; then
  MANIFEST_SHA256=$("$PYTHON_BIN" -c 'import json,sys; print(json.load(open(sys.argv[1],"r",encoding="utf-8")).get("stock_boot_sha256",""))' "$ROLLBACK_MANIFEST")
  MANIFEST_SHA256=$(printf '%s' "$MANIFEST_SHA256" | tr 'A-F' 'a-f')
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
  "$FASTBOOT_BIN_ABS" -s "$SERIAL" flash boot "$STOCK_IMG" >&2
else
  "$FASTBOOT_BIN_ABS" flash boot "$STOCK_IMG" >&2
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
