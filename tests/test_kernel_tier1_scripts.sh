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
# Parse O=<dir>, INSTALL_MOD_PATH=<dir>, and target arguments
OUT_B=""
MOD_STAGE=""
TARGET=""
for arg in "\$@"; do
  case "\$arg" in
    O=*) OUT_B="\${arg#O=}" ;;
    INSTALL_MOD_PATH=*) MOD_STAGE="\${arg#INSTALL_MOD_PATH=}" ;;
    lineageos_tbx704_defconfig|olddefconfig|Image.gz-dtb|modules|modules_install) TARGET="\$TARGET \$arg" ;;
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
  *modules_install*)
    REL="\${MOCK_KERNEL_RELEASE:-3.18.140-lineageos-gf21bb40e154a}"
    DEST_ROOT="\$MOD_STAGE/lib/modules/\$REL/kernel"
    mkdir -p "\$DEST_ROOT"
    if [ "\${MOCK_EMPTY_KO:-0}" != "1" ]; then
      find "\$OUT_B" -type f -name '*.ko' | while IFS= read -r ko; do
        rel="\${ko#\$OUT_B/}"
        mkdir -p "\$DEST_ROOT/\$(dirname "\$rel")"
        cp "\$ko" "\$DEST_ROOT/\$rel"
      done
    fi
    exit 0
    ;;
  *Image.gz-dtb*)
    if [ "\${MOCK_MAKE_RC:-0}" -ne 0 ]; then
      printf 'drivers/net/wireless/prima/CORE/HDD/src/wlan_hdd_main.c:42:1: error: simulated gcc-14 wall\n' >&2
      exit "\${MOCK_MAKE_RC}"
    fi
    mkdir -p "\$OUT_B/arch/arm64/boot/dts/qcom"
    cp "$VALID_IMG" "\$OUT_B/arch/arm64/boot/Image.gz-dtb"
    cp "$VALID_DTB" "\$OUT_B/arch/arm64/boot/dts/qcom/tbx704-msm8953-qrd.dtb"
    if [ "\${MOCK_OMIT_SYMVERS:-0}" != "1" ]; then
      printf '0x12345678\tusb_serial_register_drivers\tdrivers/usb/serial/usbserial\tEXPORT_SYMBOL_GPL\n' > "\$OUT_B/Module.symvers"
    fi
    # Generate ELF64 .ko artifacts ONLY for =m entries present in merged .config
    if [ "\${MOCK_EMPTY_KO:-0}" != "1" ]; then
      python3 - "\$OUT_B" "\${MOCK_VERMAGIC:-3.18.140-lineageos-gf21bb40e154a SMP preempt mod_unload modversions aarch64}" <<'PYEOF'
import struct, sys
from pathlib import Path

out_b = Path(sys.argv[1])
vermagic = sys.argv[2]
cfg_path = out_b / ".config"

SYMBOL_TO_KO = {
    "CONFIG_USB_SERIAL_FTDI_SIO": ("drivers/usb/serial/ftdi_sio.ko", "ftdi_sio"),
    "CONFIG_USB_SERIAL_CP210X": ("drivers/usb/serial/cp210x.ko", "cp210x"),
    "CONFIG_USB_SERIAL_PL2303": ("drivers/usb/serial/pl2303.ko", "pl2303"),
    "CONFIG_USB_SERIAL_CH341": ("drivers/usb/serial/ch341.ko", "ch341"),
    "CONFIG_USB_ACM": ("drivers/usb/class/cdc-acm.ko", "cdc_acm"),
    "CONFIG_ATH9K_HTC": ("drivers/net/wireless/ath/ath9k/ath9k_htc.ko", "ath9k_htc"),
    "CONFIG_DVB_USB_RTL28XXU": ("drivers/media/usb/dvb-usb-v2/dvb-usb-rtl28xxu.ko", "dvb_usb_rtl28xxu"),
}

def make_elf64_ko(mod_name: str, vermagic_str: str) -> bytes:
    shstrtab = b"\x00.shstrtab\x00.modinfo\x00"
    modinfo = f"vermagic={vermagic_str}\x00name={mod_name}\x00license=GPL\x00".encode("utf-8")
    ehdr_size = 64
    shstrtab_off = ehdr_size
    modinfo_off = shstrtab_off + len(shstrtab)
    shoff = modinfo_off + len(modinfo)
    # 64-bit little-endian ELF header
    e_ident = b"\x7fELF\x02\x01\x01" + b"\x00" * 9
    ehdr = e_ident + struct.pack("<HHIQQQIHHHHHH", 1, 183, 1, 0, 0, shoff, 0, ehdr_size, 0, 0, 64, 3, 1)
    sh_null = struct.pack("<IIQQQQIIQQ", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    sh_str = struct.pack("<IIQQQQIIQQ", 1, 3, 0, 0, shstrtab_off, len(shstrtab), 0, 0, 1, 0)
    sh_mod = struct.pack("<IIQQQQIIQQ", 11, 1, 0, 0, modinfo_off, len(modinfo), 0, 0, 1, 0)
    return ehdr + shstrtab + modinfo + sh_null + sh_str + sh_mod

m_entries = []
if cfg_path.is_file():
    for raw in cfg_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line.startswith("CONFIG_") and line.endswith("=m"):
            m_entries.append(line.split("=", 1)[0])

for sym in m_entries:
    if sym in SYMBOL_TO_KO:
        rel, name = SYMBOL_TO_KO[sym]
    else:
        name = sym[len("CONFIG_"):].lower()
        rel = f"drivers/misc/{name}.ko"
    dest = out_b / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(make_elf64_ko(name, vermagic))
PYEOF
    fi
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

# Successful build with exact 252,059-byte DTB, staged .ko artifacts, Module.symvers, and vermagic match
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_ok" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make")
RC=$?
assert_eq "build_tier1 valid build exits 0" "0" "$RC"
assert_contains "build_tier1 valid build status PASS" "$OUT" '"status":"PASS"'
assert_contains "build_tier1 valid build vermagic_all_match true" "$OUT" '"vermagic_all_match":true'
assert_contains "build_tier1 valid build lists ftdi_sio.ko" "$OUT" 'ftdi_sio.ko'
assert_contains "build_tier1 valid build lists ath9k_htc.ko" "$OUT" 'ath9k_htc.ko'
assert_contains "build_tier1 valid build lists dvb-usb-rtl28xxu.ko" "$OUT" 'dvb-usb-rtl28xxu.ko'
assert_eq "build_tier1 writes build_manifest.json" "1" "$([ -f "$TMPDIR_ROOT/bout_ok/build_manifest.json" ] && echo 1 || echo 0)"
assert_eq "build_tier1 archives Module.symvers" "1" "$([ -f "$TMPDIR_ROOT/bout_ok/Module.symvers" ] && echo 1 || echo 0)"
assert_eq "build_tier1 writes staged modules.sha256" "1" "$([ -f "$TMPDIR_ROOT/bout_ok/modules_stage/modules.sha256" ] && echo 1 || echo 0)"

# Verify manifest contents via Python (relative paths, SHA-256 digests, vermagic, Module.symvers checksum)
MANIFEST_CHECK=$(python3 - "$TMPDIR_ROOT/bout_ok/build_manifest.json" <<'PYEOF'
import json, sys
from pathlib import Path
m = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
assert m["status"] == "PASS"
assert m["ko_count"] == 7, m["ko_count"]
assert m["vermagic_all_match"] is True
assert m["module_symvers"]["sha256"] and len(m["module_symvers"]["sha256"]) == 64
for mod in m["ko_modules"]:
    assert not mod["rel_path"].startswith("/"), mod["rel_path"]
    assert len(mod["sha256"]) == 64
    assert mod["vermagic_match"] is True
print("MANIFEST_OK")
PYEOF
)
assert_eq "build_tier1 manifest has staged rel paths, sha256, vermagic, symvers" "MANIFEST_OK" "$MANIFEST_CHECK"

# Zero .ko output must fail closed
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_EMPTY_KO=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_empty_ko" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" 2>&1)
RC=$?
assert_eq "build_tier1 zero .ko fails closed" "1" "$RC"
assert_contains "build_tier1 zero .ko reports ZERO_KO_MODULES" "$OUT" "ZERO_KO_MODULES"

# Missing Module.symvers must fail closed
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_OMIT_SYMVERS=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_nosymvers" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" 2>&1)
RC=$?
assert_eq "build_tier1 missing Module.symvers fails closed" "1" "$RC"
assert_contains "build_tier1 missing Module.symvers reports MODULE_SYMVERS_MISSING" "$OUT" "MODULE_SYMVERS_MISSING"

# Mismatched vermagic must fail closed
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_VERMAGIC="4.9.337-other SMP preempt" sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_bad_vermagic" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" 2>&1)
RC=$?
assert_eq "build_tier1 bad vermagic fails closed" "1" "$RC"
assert_contains "build_tier1 bad vermagic reports VERMAGIC_MISMATCH" "$OUT" "VERMAGIC_MISMATCH"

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
