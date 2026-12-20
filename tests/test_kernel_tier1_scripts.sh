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
# Supports rev-parse, merge-base, and status --porcelain via MOCK_GIT_* env vars
subcmd=""
for arg in "$@"; do
  case "$arg" in
    rev-parse|merge-base|status)
      subcmd="$arg"
      break
      ;;
  esac
done
case "$subcmd" in
  rev-parse)
    printf '%s\n' "${MOCK_GIT_HEAD:-f21bb40e154a1111222233334444555566667777}"
    ;;
  merge-base)
    printf '%s\n' "${MOCK_GIT_MERGE_BASE:-${MOCK_GIT_HEAD:-f21bb40e154a1111222233334444555566667777}}"
    ;;
  status)
    if [ -n "${MOCK_GIT_STATUS:-}" ]; then
      printf '%s\n' "$MOCK_GIT_STATUS"
    fi
    ;;
  *)
    printf '%s\n' "${MOCK_GIT_HEAD:-f21bb40e154a1111222233334444555566667777}"
    ;;
esac
EOF

cat > "$MOCK_BIN/mock_make" <<EOF
#!/bin/sh
# Optional argv recorder for quoting/forwarding assertions
if [ -n "\${MOCK_MAKE_ARGV_LOG:-}" ]; then
  printf '===CALL===\n' >> "\$MOCK_MAKE_ARGV_LOG"
  for arg in "\$@"; do
    printf 'ARG:%s\n' "\$arg" >> "\$MOCK_MAKE_ARGV_LOG"
  done
fi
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
    mkdir -p "\$OUT_B/arch/arm64/boot/dts/qcom" "\$OUT_B/drivers/usb/serial" "\$OUT_B/include/config"
    cp "$VALID_IMG" "\$OUT_B/arch/arm64/boot/Image.gz-dtb"
    cp "$VALID_DTB" "\$OUT_B/arch/arm64/boot/dts/qcom/tbx704-msm8953-qrd.dtb"
    printf 'ELF_KO_SYNTHETIC' > "\$OUT_B/drivers/usb/serial/ftdi_sio.ko"
    printf '%s\n' "\${MOCK_KERNEL_RELEASE:-3.18.140-lineageos-gf21bb40e154a}" > "\$OUT_B/include/config/kernel.release"
    exit 0
    ;;
esac
exit 0
EOF

cat > "$MOCK_BIN/mock_magiskboot" <<'EOF'
#!/bin/sh
cmd="$1"
shift
case "$cmd" in
  unpack)
    printf 'MOCK_KERNEL_OLD' > kernel
    printf 'MOCK_RAMDISK_CPIO_CONTENT_V27' > ramdisk.cpio
    exit 0
    ;;
  cpio)
    # $1 is ramdisk.cpio, $2 is "exists <entry>"
    entry="${2#exists }"
    if [ -n "${MOCK_MISSING_ENTRY:-}" ] && [ "$entry" = "$MOCK_MISSING_ENTRY" ]; then
      exit 1
    fi
    exit 0
    ;;
  repack)
    # $1 is orig boot.img, $2 is output boot.img
    cat kernel ramdisk.cpio > "$2"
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
assert_contains "build_tier1 manifest records kernel_release" "$OUT" '"kernel_release":"3.18.140-lineageos-gf21bb40e154a"'
assert_contains "build_tier1 manifest records base_commit" "$OUT" '"base_commit":"f21bb40e154a1111222233334444555566667777"'
assert_contains "build_tier1 manifest records git_dirty false" "$OUT" '"git_dirty":false'

# Quoted multi-flag KCFLAGS and HOSTCFLAGS via --extra-make-args delivered intact to all 3 make stages
MAKE_ARGV_LOG="$TMPDIR_ROOT/make_argv_extra.log"
: > "$MAKE_ARGV_LOG"
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_MAKE_ARGV_LOG="$MAKE_ARGV_LOG" sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_extra_args" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --extra-make-args 'KCFLAGS="-Wno-error=incompatible-pointer-types -Wno-error=int-conversion" HOSTCFLAGS="-std=gnu11 -O2"')
RC=$?
assert_eq "build_tier1 quoted --extra-make-args exits 0" "0" "$RC"
ARG_CHECK=$(python3 - "$MAKE_ARGV_LOG" <<'PYEOF'
import sys
from pathlib import Path

calls = []
cur = []
for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    if line == "===CALL===":
        if cur:
            calls.append(cur)
        cur = []
    elif line.startswith("ARG:"):
        cur.append(line[4:])
if cur:
    calls.append(cur)

expected_kc = "KCFLAGS=-Wno-error=incompatible-pointer-types -Wno-error=int-conversion"
expected_hc = "HOSTCFLAGS=-std=gnu11 -O2"
ok = (
    len(calls) == 3
    and "lineageos_tbx704_defconfig" in calls[0]
    and "olddefconfig" in calls[1]
    and "Image.gz-dtb" in calls[2]
    and "modules" in calls[2]
    and all(expected_kc in c and expected_hc in c for c in calls)
)
print("OK" if ok else f"MISMATCH:{calls}")
PYEOF
)
assert_eq "build_tier1 --extra-make-args delivered intact to defconfig, olddefconfig, and build" "OK" "$ARG_CHECK"

# Repeatable --make-arg delivered intact to all 3 make stages
MAKE_ARGV_LOG2="$TMPDIR_ROOT/make_argv_repeatable.log"
: > "$MAKE_ARGV_LOG2"
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_MAKE_ARGV_LOG="$MAKE_ARGV_LOG2" sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_make_arg" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --make-arg 'KCFLAGS=-Wno-error=incompatible-pointer-types -Wno-error=int-conversion' \
  --make-arg 'HOSTCFLAGS=-std=gnu11 -O2')
RC=$?
assert_eq "build_tier1 repeatable --make-arg exits 0" "0" "$RC"
ARG_CHECK2=$(python3 - "$MAKE_ARGV_LOG2" <<'PYEOF'
import sys
from pathlib import Path

calls = []
cur = []
for line in Path(sys.argv[1]).read_text(encoding="utf-8").splitlines():
    if line == "===CALL===":
        if cur:
            calls.append(cur)
        cur = []
    elif line.startswith("ARG:"):
        cur.append(line[4:])
if cur:
    calls.append(cur)

expected_kc = "KCFLAGS=-Wno-error=incompatible-pointer-types -Wno-error=int-conversion"
expected_hc = "HOSTCFLAGS=-std=gnu11 -O2"
ok = (
    len(calls) == 3
    and all(expected_kc in c and expected_hc in c for c in calls)
)
print("OK" if ok else f"MISMATCH:{calls}")
PYEOF
)
assert_eq "build_tier1 repeatable --make-arg delivered intact to all 3 make stages" "OK" "$ARG_CHECK2"

# Unmatched quotes in --extra-make-args fail closed before running make
MAKE_ARGV_LOG3="$TMPDIR_ROOT/make_argv_badquote.log"
: > "$MAKE_ARGV_LOG3"
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_MAKE_ARGV_LOG="$MAKE_ARGV_LOG3" sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_badquote" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --extra-make-args 'KCFLAGS="-Wno-error=int-conversion' 2>&1)
RC=$?
assert_eq "build_tier1 unmatched quotes fail closed" "1" "$RC"
assert_contains "build_tier1 unmatched quotes error mentions quoting" "$OUT" "invalid --extra-make-args quoting"
assert_eq "build_tier1 unmatched quotes do not invoke make" "" "$(cat "$MAKE_ARGV_LOG3")"

# Descendant commit on top of pinned commit succeeds and records commit, base_commit, and kernel_release
OUT=$(DECK_LAB_KERNEL_TIER1=1 \
  MOCK_GIT_HEAD="1234abcd56789000111122223333444455556666" \
  MOCK_GIT_MERGE_BASE="f21bb40e154a1111222233334444555566667777" \
  MOCK_KERNEL_RELEASE="3.18.140-lineageos-g1234abcd5678" \
  sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_descendant" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make")
RC=$?
assert_eq "build_tier1 descendant commit exits 0" "0" "$RC"
assert_contains "build_tier1 descendant commit records HEAD commit" "$OUT" '"commit":"1234abcd56789000111122223333444455556666"'
assert_contains "build_tier1 descendant commit records base_commit" "$OUT" '"base_commit":"f21bb40e154a1111222233334444555566667777"'
assert_contains "build_tier1 descendant commit records descendant kernel_release" "$OUT" '"kernel_release":"3.18.140-lineageos-g1234abcd5678"'

# Dirty working tree fails closed by default and passes with --allow-dirty
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_GIT_STATUS=" M drivers/net/wireless/prima/foo.c" \
  sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_dirty_fail" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" 2>&1)
RC=$?
assert_eq "build_tier1 dirty tree fails closed without --allow-dirty" "1" "$RC"
assert_contains "build_tier1 dirty tree error mentions --allow-dirty" "$OUT" "--allow-dirty"

OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_GIT_STATUS=" M drivers/net/wireless/prima/foo.c" \
  MOCK_KERNEL_RELEASE="3.18.140-lineageos-gf21bb40e154a-dirty" \
  sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_dirty_ok" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" --allow-dirty)
RC=$?
assert_eq "build_tier1 dirty tree with --allow-dirty exits 0" "0" "$RC"
assert_contains "build_tier1 --allow-dirty records git_dirty true" "$OUT" '"git_dirty":true'
assert_contains "build_tier1 --allow-dirty records dirty kernel_release" "$OUT" '"kernel_release":"3.18.140-lineageos-gf21bb40e154a-dirty"'

# Real local git repo ancestry + dirty check end-to-end
REAL_GIT_SRC="$TMPDIR_ROOT/real_git_ksrc"
mkdir -p "$REAL_GIT_SRC"
git -C "$REAL_GIT_SRC" init -q
git -C "$REAL_GIT_SRC" config user.email "test@example.com"
git -C "$REAL_GIT_SRC" config user.name "Test"
printf 'base\n' > "$REAL_GIT_SRC/Makefile"
git -C "$REAL_GIT_SRC" add Makefile
git -C "$REAL_GIT_SRC" commit -q -m "base"
BASE_SHA=$(git -C "$REAL_GIT_SRC" rev-parse HEAD)
BASE_PREFIX=$(printf '%s' "$BASE_SHA" | cut -c1-12)
printf 'gcc14 fix\n' >> "$REAL_GIT_SRC/Makefile"
git -C "$REAL_GIT_SRC" add Makefile
git -C "$REAL_GIT_SRC" commit -q -m "gcc14 fix"
HEAD_SHA=$(git -C "$REAL_GIT_SRC" rev-parse HEAD)

OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_KERNEL_RELEASE="3.18.140-lineageos-g$(printf '%s' "$HEAD_SHA" | cut -c1-12)" \
  sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$REAL_GIT_SRC" --out-dir "$TMPDIR_ROOT/bout_realgit_clean" \
  --expected-commit "$BASE_PREFIX" --make-bin "$MOCK_BIN/mock_make")
RC=$?
assert_eq "build_tier1 real git descendant commit exits 0" "0" "$RC"
assert_contains "build_tier1 real git records base_commit" "$OUT" "\"base_commit\":\"$BASE_SHA\""
assert_contains "build_tier1 real git records HEAD commit" "$OUT" "\"commit\":\"$HEAD_SHA\""
assert_contains "build_tier1 real git clean records git_dirty false" "$OUT" '"git_dirty":false'

printf 'uncommitted\n' >> "$REAL_GIT_SRC/Makefile"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$REAL_GIT_SRC" --out-dir "$TMPDIR_ROOT/bout_realgit_dirty" \
  --expected-commit "$BASE_PREFIX" --make-bin "$MOCK_BIN/mock_make" 2>&1)
RC=$?
assert_eq "build_tier1 real git dirty tree fails closed" "1" "$RC"

# Minimal hash-only mock git compatibility check
cat > "$MOCK_BIN/mock_git_hash_only" <<'EOF'
#!/bin/sh
printf '%s\n' "${MOCK_GIT_HEAD:-f21bb40e154a1111222233334444555566667777}"
EOF
chmod 755 "$MOCK_BIN/mock_git_hash_only"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_hashonly" \
  --git-bin "$MOCK_BIN/mock_git_hash_only" --make-bin "$MOCK_BIN/mock_make" --allow-dirty)
RC=$?
assert_eq "build_tier1 hash-only mock_git merge-base prefix check passes" "0" "$RC"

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
