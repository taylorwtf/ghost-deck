#!/bin/sh
# POSIX shell unit tests for deck/lab/kernel_tier1/{build_tier1,swap_boot_kernel,rollback_boot}.sh
# Zero external dependencies; runnable with `sh tests/test_kernel_tier1_scripts.sh`.

set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
LAB_DIR="$REPO_ROOT/deck/lab/kernel_tier1"

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/kernel_tier1_sh_test.XXXXXX") || {
  printf 'FAIL: could not create temp dir\n' >&2
  exit 1
}
trap 'rm -rf "$TMPDIR_ROOT"' EXIT INT TERM

assert_eq() {
  _name="$1"
  _expected="$2"
  _actual="$3"
  if [ "$_expected" = "$_actual" ]; then
    PASS=$((PASS + 1))
    printf 'PASS: %s\n' "$_name"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (expected "%s", got "%s")\n' "$_name" "$_expected" "$_actual" >&2
  fi
}

assert_contains() {
  _name="$1"
  _haystack="$2"
  _needle="$3"
  case "$_haystack" in
    *"$_needle"*)
      PASS=$((PASS + 1))
      printf 'PASS: %s\n' "$_name"
      ;;
    *)
      FAIL=$((FAIL + 1))
      printf 'FAIL: %s (expected "%s" to contain "%s")\n' "$_name" "$_haystack" "$_needle" >&2
      ;;
  esac
}

# Helper: generate synthetic valid Image.gz-dtb (exact 252,059-byte DTB) and bad Image.gz-dtb
VALID_IMG="$TMPDIR_ROOT/valid_Image.gz-dtb"
VALID_DTB="$TMPDIR_ROOT/tbx704-msm8953-qrd.dtb"
BAD_IMG="$TMPDIR_ROOT/bad_Image.gz-dtb"

python3 - "$VALID_IMG" "$VALID_DTB" "$BAD_IMG" <<'PYEOF'
import gzip, struct, sys
from pathlib import Path

valid_img, valid_dtb, bad_img = [Path(p) for p in sys.argv[1:4]]

def make_fdt(totalsize: int) -> bytes:
    hdr = struct.pack(">10I", 0xD00DFEED, totalsize, 64, 96, 40, 17, 16, 0, 16, 32)
    return hdr + b"\x00" * (totalsize - len(hdr))

gz = gzip.compress(b"SYNTHETIC_KERNEL_3_18_140" * 32)
dtb_good = make_fdt(252059)
dtb_bad = make_fdt(251000)

valid_dtb.write_bytes(dtb_good)
valid_img.write_bytes(gz + dtb_good)
bad_img.write_bytes(gz + dtb_bad)
PYEOF

# --- Mock binaries ---
MOCK_BIN="$TMPDIR_ROOT/mock_bin"
mkdir -p "$MOCK_BIN"

cat > "$MOCK_BIN/mock_git" <<'EOF'
#!/bin/sh
# Returns pinned commit unless MOCK_GIT_HEAD is overridden
printf '%s\n' "${MOCK_GIT_HEAD:-f21bb40e154a1111222233334444555566667777}"
EOF

cat > "$MOCK_BIN/mock_make" <<EOF
#!/bin/sh
# Parse O=<dir> and target arguments
OUT_B=""
TARGET=""
for arg in "\$@"; do
  case "\$arg" in
    O=*) OUT_B="\${arg#O=}" ;;
    lineageos_tbx704_defconfig|olddefconfig|Image.gz-dtb|modules) TARGET="\$TARGET \$arg" ;;
  esac
done

case "\$TARGET" in
  *lineageos_tbx704_defconfig*)
    mkdir -p "\$OUT_B"
    printf '# base defconfig\n# CONFIG_MODULES is not set\n' > "\$OUT_B/.config"
    exit 0
    ;;
  *olddefconfig*)
    exit 0
    ;;
  *Image.gz-dtb*)
    if [ "\${MOCK_MAKE_RC:-0}" -ne 0 ]; then
      printf 'drivers/net/wireless/prima/CORE/HDD/src/wlan_hdd_main.c:42:1: error: simulated gcc-14 wall\n' >&2
      exit "\${MOCK_MAKE_RC}"
    fi
    mkdir -p "\$OUT_B/arch/arm64/boot/dts/qcom" "\$OUT_B/drivers/usb/serial"
    cp "$VALID_IMG" "\$OUT_B/arch/arm64/boot/Image.gz-dtb"
    cp "$VALID_DTB" "\$OUT_B/arch/arm64/boot/dts/qcom/tbx704-msm8953-qrd.dtb"
    printf 'ELF_KO_SYNTHETIC' > "\$OUT_B/drivers/usb/serial/ftdi_sio.ko"
    exit 0
    ;;
esac
exit 0
EOF

cat > "$MOCK_BIN/mock_magiskboot" <<'EOF'
#!/bin/sh
set -eu
cmd="$1"
shift
case "$cmd" in
  unpack)
    no_comp=0
    if [ "${1:-}" = "-n" ]; then
      no_comp=1
      shift
    fi
    img="$1"
    python3 - "$img" "$no_comp" <<'PYEOF'
import gzip, os, struct, sys
from pathlib import Path

img_path = Path(sys.argv[1])
no_comp = sys.argv[2] == "1"
data = img_path.read_bytes()

MAGIC = b"MOCKBOOT"
if data.startswith(MAGIC) and len(data) >= 24:
    k_len, r_len = struct.unpack(">QQ", data[8:24])
    kernel = data[24 : 24 + k_len]
    ramdisk = data[24 + k_len : 24 + k_len + r_len]
    split_dtb = os.environ.get("MOCK_SPLIT_KERNEL_DTB", "0") == "1"
    if split_dtb and len(kernel) > 252059 and kernel[-252059 : -252055] == b"\xd0\x0d\xfe\xed":
        Path("kernel").write_bytes(kernel[:-252059])
        Path("kernel_dtb").write_bytes(kernel[-252059:])
    else:
        Path("kernel").write_bytes(kernel)
    Path("ramdisk.cpio").write_bytes(ramdisk)
else:
    raw_ramdisk = b"MOCK_RAMDISK_CPIO_CONTENT_V27"
    if no_comp:
        Path("kernel").write_bytes(gzip.compress(b"MOCK_KERNEL_OLD"))
        Path("ramdisk.cpio").write_bytes(gzip.compress(raw_ramdisk))
    else:
        Path("kernel").write_bytes(b"MOCK_KERNEL_OLD")
        Path("ramdisk.cpio").write_bytes(raw_ramdisk)
    # Emit stale kernel_dtb on stock unpack to verify swap_boot_kernel removes it
    Path("kernel_dtb").write_bytes(b"MOCK_STALE_KERNEL_DTB")
PYEOF
    exit 0
    ;;
  cpio)
    # $1 is ramdisk.cpio, $2 is "exists <entry>"
    ramdisk_file="$1"
    entry="${2#exists }"
    # Reject compressed ramdisk.cpio (gzip magic 1f 8b) to enforce non-`-n` inspection
    python3 - "$ramdisk_file" <<'PYEOF'
import sys
from pathlib import Path
head = Path(sys.argv[1]).read_bytes()[:2]
if head == b"\x1f\x8b":
    sys.stderr.write("mock_magiskboot cpio: refusing compressed ramdisk.cpio\n")
    sys.exit(1)
PYEOF
    if [ -n "${MOCK_MISSING_ENTRY:-}" ] && [ "$entry" = "$MOCK_MISSING_ENTRY" ]; then
      exit 1
    fi
    exit 0
    ;;
  repack)
    no_comp=0
    if [ "${1:-}" = "-n" ]; then
      no_comp=1
      shift
    fi
    orig_boot="$1"
    out_boot="$2"
    python3 - "$orig_boot" "$out_boot" "$no_comp" <<'PYEOF'
import gzip, os, struct, sys
from pathlib import Path

out_path = Path(sys.argv[2])
no_comp = sys.argv[3] == "1"

kernel = Path("kernel").read_bytes()
if not no_comp:
    # Simulate magiskboot recompressing kernel when -n is omitted
    kernel = gzip.compress(kernel)

if Path("kernel_dtb").is_file():
    # Simulate magiskboot appending stale kernel_dtb if still present
    kernel += Path("kernel_dtb").read_bytes()

ramdisk = Path("ramdisk.cpio").read_bytes()

corrupt_mode = os.environ.get("MOCK_CORRUPT_REPACK", "")
if corrupt_mode == "kernel":
    kernel += b"CORRUPT_KERNEL_TAIL"
elif corrupt_mode == "ramdisk":
    ramdisk += b"CORRUPT_RAMDISK_TAIL"
elif corrupt_mode == "compress":
    kernel = gzip.compress(kernel)

out_path.write_bytes(b"MOCKBOOT" + struct.pack(">QQ", len(kernel), len(ramdisk)) + kernel + ramdisk)
PYEOF
    exit 0
    ;;
esac
exit 1
EOF

FASTBOOT_LOG="$TMPDIR_ROOT/fastboot_calls.log"
cat > "$MOCK_BIN/mock_fastboot" <<EOF
#!/bin/sh
printf 'fastboot %s\n' "\$*" >> "$FASTBOOT_LOG"
exit 0
EOF

chmod 755 "$MOCK_BIN/mock_git" "$MOCK_BIN/mock_make" "$MOCK_BIN/mock_magiskboot" "$MOCK_BIN/mock_fastboot"

# ==============================================================================
# 1. build_tier1.sh tests
# ==============================================================================
OUT=$(sh "$LAB_DIR/build_tier1.sh" --kernel-src "$TMPDIR_ROOT/ksrc" --out-dir "$TMPDIR_ROOT/bout")
RC=$?
assert_eq "build_tier1 opt-in disabled exits 0" "0" "$RC"
assert_contains "build_tier1 opt-in disabled reports STANDBY" "$OUT" "STANDBY_OPT_IN_DISABLED"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" --kernel-src "$TMPDIR_ROOT/no_such_src" --out-dir "$TMPDIR_ROOT/bout" --allow-standby)
RC=$?
assert_eq "build_tier1 missing kernel src with --allow-standby exits 0" "0" "$RC"
assert_contains "build_tier1 missing kernel src reports STANDBY" "$OUT" "STANDBY_KERNEL_SRC_MISSING"

KSRC="$TMPDIR_ROOT/fake_kernel_src"
mkdir -p "$KSRC"

# Wrong commit must fail closed
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_GIT_HEAD="deadbeef0000" sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_wrong" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" 2>&1)
RC=$?
assert_eq "build_tier1 wrong commit fails closed" "1" "$RC"
assert_contains "build_tier1 wrong commit mentions pinned commit" "$OUT" "f21bb40e154a"

# BUILD_RC=2 diagnostic capture and fail-closed exit
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_MAKE_RC=2 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_rc2" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" 2>&1)
RC=$?
assert_eq "build_tier1 propagates BUILD_RC=2" "2" "$RC"
assert_contains "build_tier1 BUILD_RC=2 captures compiler diagnostic" "$OUT" "simulated gcc-14 wall"

# Successful build with exact 252,059-byte DTB and .ko artifact
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_ok" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make")
RC=$?
assert_eq "build_tier1 valid build exits 0" "0" "$RC"
assert_contains "build_tier1 valid build status PASS" "$OUT" '"status":"PASS"'
assert_contains "build_tier1 valid build lists .ko artifact" "$OUT" 'ftdi_sio.ko'
assert_eq "build_tier1 writes build_manifest.json" "1" "$([ -f "$TMPDIR_ROOT/bout_ok/build_manifest.json" ] && echo 1 || echo 0)"

# ==============================================================================
# 2. swap_boot_kernel.sh tests
# ==============================================================================
STOCK_BOOT="$TMPDIR_ROOT/stock_magisk_adb_boot.img"
printf 'ANDROID!STOCK_MAGISK_V27_ADB_BOOT_IMG_DATA' > "$STOCK_BOOT"

OUT=$(sh "$LAB_DIR/swap_boot_kernel.sh" --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$TMPDIR_ROOT/bak0" --dry-run)
RC=$?
assert_eq "swap_boot_kernel opt-in disabled exits 0" "0" "$RC"
assert_contains "swap_boot_kernel opt-in disabled reports STANDBY" "$OUT" "STANDBY_OPT_IN_DISABLED"

# Missing magiskboot -> STANDBY
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$TMPDIR_ROOT/bak0" \
  --magiskboot "$TMPDIR_ROOT/no_such_magiskboot" --dry-run --allow-standby)
RC=$?
assert_eq "swap_boot_kernel missing magiskboot with --allow-standby exits 0" "0" "$RC"
assert_contains "swap_boot_kernel missing magiskboot reports STANDBY" "$OUT" "STANDBY_MAGISKBOOT_MISSING"

# Bad DTB size fails closed before touching boot.img
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$BAD_IMG" --backup-dir "$TMPDIR_ROOT/bak_bad" \
  --out "$TMPDIR_ROOT/out_bad.img" --magiskboot "$MOCK_BIN/mock_magiskboot" 2>&1)
RC=$?
assert_eq "swap_boot_kernel rejects bad DTB size" "1" "$RC"
assert_eq "swap_boot_kernel bad DTB creates no output image" "0" "$([ -e "$TMPDIR_ROOT/out_bad.img" ] && echo 1 || echo 0)"

# Missing Magisk v27 entry fails closed
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_MISSING_ENTRY="overlay.d/sbin/magisk64.xz" sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$TMPDIR_ROOT/bak_nomagisk" \
  --out "$TMPDIR_ROOT/out_nomagisk.img" --magiskboot "$MOCK_BIN/mock_magiskboot" 2>&1)
RC=$?
assert_eq "swap_boot_kernel fails closed when Magisk entry missing" "1" "$RC"
assert_contains "swap_boot_kernel reports missing magisk64.xz" "$OUT" "magisk64.xz"

# Dry-run succeeds without creating backup or output
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$TMPDIR_ROOT/bak_dry" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" --dry-run)
RC=$?
assert_eq "swap_boot_kernel --dry-run exits 0" "0" "$RC"
assert_contains "swap_boot_kernel --dry-run reports DRY_RUN_PASS" "$OUT" '"status":"DRY_RUN_PASS"'
assert_eq "swap_boot_kernel --dry-run does not create backup dir" "0" "$([ -d "$TMPDIR_ROOT/bak_dry" ] && echo 1 || echo 0)"

# Full swap succeeds, archives stock boot.img + SHA-256 manifest, writes swapped boot.img
BACKUP_DIR="$TMPDIR_ROOT/backup_ok"
SWAPPED_IMG="$TMPDIR_ROOT/tier1-boot.img"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$BACKUP_DIR" --out "$SWAPPED_IMG" --magiskboot "$MOCK_BIN/mock_magiskboot")
RC=$?
assert_eq "swap_boot_kernel full swap exits 0" "0" "$RC"
assert_contains "swap_boot_kernel full swap status PASS" "$OUT" '"status":"PASS"'
assert_eq "swap_boot_kernel creates swapped image" "1" "$([ -f "$SWAPPED_IMG" ] && echo 1 || echo 0)"
assert_eq "swap_boot_kernel archives stock_boot.img" "1" "$([ -f "$BACKUP_DIR/stock_boot.img" ] && echo 1 || echo 0)"
assert_eq "swap_boot_kernel writes stock_boot.sha256" "1" "$([ -f "$BACKUP_DIR/stock_boot.sha256" ] && echo 1 || echo 0)"
assert_eq "swap_boot_kernel writes rollback_manifest.json" "1" "$([ -f "$BACKUP_DIR/rollback_manifest.json" ] && echo 1 || echo 0)"

# Verify raw -n round-trip preserved exact Image.gz-dtb without double compression or stale kernel_dtb
ROUNDTRIP_DIR="$TMPDIR_ROOT/roundtrip_check"
mkdir -p "$ROUNDTRIP_DIR"
(
  cd "$ROUNDTRIP_DIR"
  "$MOCK_BIN/mock_magiskboot" unpack -n "$SWAPPED_IMG"
)
RC=$?
assert_eq "swap_boot_kernel repacked image unpacks cleanly with -n" "0" "$RC"
cmp -s "$VALID_IMG" "$ROUNDTRIP_DIR/kernel"
RC=$?
assert_eq "swap_boot_kernel repacked kernel is byte-identical to Image.gz-dtb (no double-gzip or stale kernel_dtb)" "0" "$RC"
python3 "$LAB_DIR/dtb_verify.py" --image "$ROUNDTRIP_DIR/kernel" --dtb "$VALID_DTB" --compact >/dev/null
RC=$?
assert_eq "swap_boot_kernel repacked kernel passes dtb_verify.py" "0" "$RC"

# Split kernel_dtb during post-repack unpack -n still reconstructs and passes verification
BACKUP_SPLIT="$TMPDIR_ROOT/backup_split"
SWAPPED_SPLIT="$TMPDIR_ROOT/tier1-boot-split.img"
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_SPLIT_KERNEL_DTB=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$BACKUP_SPLIT" --out "$SWAPPED_SPLIT" --magiskboot "$MOCK_BIN/mock_magiskboot")
RC=$?
assert_eq "swap_boot_kernel handles split kernel_dtb during post-repack unpack -n" "0" "$RC"
assert_contains "swap_boot_kernel split kernel_dtb status PASS" "$OUT" '"status":"PASS"'
assert_eq "swap_boot_kernel split kernel_dtb creates swapped image" "1" "$([ -f "$SWAPPED_SPLIT" ] && echo 1 || echo 0)"

# Simulated repack kernel corruption fails closed and leaves no --out or staged tmp file
CORRUPT_OUT_DIR="$TMPDIR_ROOT/corrupt_out_kernel"
mkdir -p "$CORRUPT_OUT_DIR"
CORRUPT_OUT="$CORRUPT_OUT_DIR/bad-kernel.img"
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_CORRUPT_REPACK=kernel sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$TMPDIR_ROOT/bak_corrupt_kernel" --out "$CORRUPT_OUT" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" 2>&1)
RC=$?
assert_eq "swap_boot_kernel rejects corrupted repacked kernel" "1" "$RC"
assert_contains "swap_boot_kernel reports kernel SHA-256 mismatch" "$OUT" "kernel SHA-256 mismatch"
assert_eq "swap_boot_kernel corrupted kernel creates no --out file" "0" "$([ -e "$CORRUPT_OUT" ] && echo 1 || echo 0)"
STAGED_LEFTOVERS=$(ls -A "$CORRUPT_OUT_DIR" | wc -l | tr -d ' ')
assert_eq "swap_boot_kernel cleans up staged temp file on kernel corruption" "0" "$STAGED_LEFTOVERS"

# Simulated repack double-compression fails closed with no --out file
CORRUPT_COMP_DIR="$TMPDIR_ROOT/corrupt_out_comp"
mkdir -p "$CORRUPT_COMP_DIR"
CORRUPT_COMP_OUT="$CORRUPT_COMP_DIR/bad-comp.img"
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_CORRUPT_REPACK=compress sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" \
  --backup-dir "$TMPDIR_ROOT/bak_corrupt_comp" --out "$CORRUPT_COMP_OUT" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" 2>&1)
RC=$?
assert_eq "swap_boot_kernel rejects double-compressed repacked kernel" "1" "$RC"
assert_eq "swap_boot_kernel double-compressed kernel creates no --out file" "0" "$([ -e "$CORRUPT_COMP_OUT" ] && echo 1 || echo 0)"

# Simulated repack ramdisk corruption fails closed and preserves any pre-existing --out file
CORRUPT_RAMDISK_DIR="$TMPDIR_ROOT/corrupt_out_ramdisk"
mkdir -p "$CORRUPT_RAMDISK_DIR"
CORRUPT_RAMDISK_OUT="$CORRUPT_RAMDISK_DIR/existing-out.img"
printf 'PRE_EXISTING_SENTINEL' > "$CORRUPT_RAMDISK_OUT"
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_CORRUPT_REPACK=ramdisk sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" \
  --backup-dir "$TMPDIR_ROOT/bak_corrupt_ramdisk" --out "$CORRUPT_RAMDISK_OUT" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" 2>&1)
RC=$?
assert_eq "swap_boot_kernel rejects corrupted repacked ramdisk" "1" "$RC"
assert_contains "swap_boot_kernel reports ramdisk.cpio SHA-256 mismatch" "$OUT" "ramdisk.cpio SHA-256 mismatch"
assert_eq "swap_boot_kernel preserves pre-existing --out on failure" "PRE_EXISTING_SENTINEL" "$(cat "$CORRUPT_RAMDISK_OUT")"
STAGED_RAMDISK_COUNT=$(ls -A "$CORRUPT_RAMDISK_DIR" | wc -l | tr -d ' ')
assert_eq "swap_boot_kernel leaves no staged temp file on ramdisk corruption" "1" "$STAGED_RAMDISK_COUNT"

# Symlinked input boot.img refused
SYM_BOOT="$TMPDIR_ROOT/sym_boot.img"
ln -s "$STOCK_BOOT" "$SYM_BOOT"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$SYM_BOOT" --kernel "$VALID_IMG" --backup-dir "$TMPDIR_ROOT/bak_sym" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" --dry-run 2>&1)
RC=$?
assert_eq "swap_boot_kernel refuses symlinked --boot" "1" "$RC"
assert_contains "swap_boot_kernel symlink error message" "$OUT" "refusing symlink"

# ==============================================================================
# 3. rollback_boot.sh tests
# ==============================================================================
OUT=$(sh "$LAB_DIR/rollback_boot.sh" --backup-dir "$BACKUP_DIR")
RC=$?
assert_eq "rollback_boot opt-in disabled exits 0" "0" "$RC"
assert_contains "rollback_boot opt-in disabled reports STANDBY" "$OUT" "STANDBY_OPT_IN_DISABLED"

# Default safe emit mode
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" --backup-dir "$BACKUP_DIR")
RC=$?
assert_eq "rollback_boot emit mode exits 0" "0" "$RC"
assert_contains "rollback_boot emit mode status READY" "$OUT" '"status":"READY"'
assert_contains "rollback_boot emits fastboot flash boot command" "$OUT" "fastboot flash boot $BACKUP_DIR/stock_boot.img"

# --execute mode invokes fastboot with verified stock image
: > "$FASTBOOT_LOG"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" \
  --backup-dir "$BACKUP_DIR" --serial 29c95dba --fastboot "$MOCK_BIN/mock_fastboot" --execute)
RC=$?
assert_eq "rollback_boot --execute exits 0" "0" "$RC"
assert_contains "rollback_boot --execute status EXECUTED" "$OUT" '"status":"EXECUTED"'
FB_CALLS=$(cat "$FASTBOOT_LOG")
assert_contains "rollback_boot invoked fastboot flash boot" "$FB_CALLS" "fastboot -s 29c95dba flash boot $BACKUP_DIR/stock_boot.img"

# Corrupted stock_boot.img must fail closed before touching fastboot
CORRUPT_DIR="$TMPDIR_ROOT/backup_corrupt"
cp -R "$BACKUP_DIR" "$CORRUPT_DIR"
printf 'CORRUPTED_BYTES' >> "$CORRUPT_DIR/stock_boot.img"
: > "$FASTBOOT_LOG"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" \
  --backup-dir "$CORRUPT_DIR" --fastboot "$MOCK_BIN/mock_fastboot" --execute 2>&1)
RC=$?
assert_eq "rollback_boot corrupted stock_boot.img fails closed" "1" "$RC"
assert_contains "rollback_boot reports SHA-256 mismatch" "$OUT" "SHA-256 mismatch"
assert_eq "rollback_boot did not invoke fastboot on mismatch" "" "$(cat "$FASTBOOT_LOG")"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
