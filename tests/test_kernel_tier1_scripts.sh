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
    exit "${MOCK_GIT_STATUS_RC:-0}"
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
    mkdir -p "\$OUT_B/arch/arm64/boot/dts/qcom" "\$OUT_B/include/config"
    cp "$VALID_IMG" "\$OUT_B/arch/arm64/boot/Image.gz-dtb"
    cp "$VALID_DTB" "\$OUT_B/arch/arm64/boot/dts/qcom/tbx704-msm8953-qrd.dtb"
    _krel="\${MOCK_KERNEL_RELEASE:-3.18.140-lineageos-gf21bb40e154a}"
    printf '%s\n' "\$_krel" > "\$OUT_B/include/config/kernel.release"
    python3 - "\$OUT_B" "\$_krel" "\${MOCK_KO_VERMAGIC:-}" "\${MOCK_OMIT_SYMVERS:-0}" <<'PYEOF'
import os, re, struct, sys
from pathlib import Path

out_b = Path(sys.argv[1])
krel = sys.argv[2]
vm_override = sys.argv[3]
omit_symvers = sys.argv[4] == "1"

cfg_path = out_b / ".config"
mod_flags = {}
if cfg_path.is_file():
    for raw in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        m_not = re.match(r"^#\s*(CONFIG_[A-Za-z0-9_]+)\s+is\s+not\s+set\s*$", line)
        if m_not:
            mod_flags[m_not.group(1)] = "n"
            continue
        m_set = re.match(r"^(CONFIG_[A-Za-z0-9_]+)=(.+)$", line)
        if m_set:
            mod_flags[m_set.group(1)] = m_set.group(2).strip()

flag_to_ko = {
    "CONFIG_USB_SERIAL_FTDI_SIO": "drivers/usb/serial/ftdi_sio.ko",
    "CONFIG_USB_SERIAL_CP210X": "drivers/usb/serial/cp210x.ko",
    "CONFIG_USB_SERIAL_PL2303": "drivers/usb/serial/pl2303.ko",
    "CONFIG_USB_SERIAL_CH341": "drivers/usb/serial/ch341.ko",
    "CONFIG_USB_ACM": "drivers/usb/class/cdc_acm.ko",
    "CONFIG_MAC80211": "net/mac80211/mac80211.ko",
    "CONFIG_ATH_COMMON": "drivers/net/wireless/ath/ath.ko",
    "CONFIG_ATH9K_HTC": "drivers/net/wireless/ath/ath9k/ath9k_htc.ko",
    "CONFIG_DVB_USB_V2": "drivers/media/usb/dvb-usb-v2/dvb_usb_v2.ko",
    "CONFIG_DVB_USB_RTL28XXU": "drivers/media/usb/dvb-usb-v2/dvb-usb-rtl28xxu.ko",
}

def make_minimal_elf64_ko(vermagic_str: str) -> bytes:
    shstrtab = b"\x00.shstrtab\x00.modinfo\x00"
    modinfo = f"vermagic={vermagic_str}\x00license=GPL\x00".encode("utf-8")
    shstr_off = 64
    modinfo_off = shstr_off + len(shstrtab)
    pad = (8 - (modinfo_off + len(modinfo)) % 8) % 8
    shoff = modinfo_off + len(modinfo) + pad

    e_ident = b"\x7fELF\x02\x01\x01" + b"\x00" * 9
    ehdr = e_ident + struct.pack(
        "<HHIQQQIHHHHHH",
        1, 183, 1, 0, 0, shoff, 0, 64, 0, 0, 64, 3, 1
    )
    sh_null = struct.pack("<IIQQQQIIQQ", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    sh_str = struct.pack("<IIQQQQIIQQ", 1, 3, 0, 0, shstr_off, len(shstrtab), 0, 0, 1, 0)
    sh_mod = struct.pack("<IIQQQQIIQQ", 11, 1, 0, 0, modinfo_off, len(modinfo), 0, 0, 1, 0)
    return ehdr + shstrtab + modinfo + (b"\x00" * pad) + sh_null + sh_str + sh_mod

vm_rel = vm_override if vm_override else krel
vm_full = f"{vm_rel} SMP preempt mod_unload modversions aarch64"
elf_blob = make_minimal_elf64_ko(vm_full)

emitted = 0
for flag, val in sorted(mod_flags.items()):
    if val != "m":
        continue
    rel_ko = flag_to_ko.get(flag)
    if rel_ko is None:
        slug = flag.replace("CONFIG_", "").lower()
        rel_ko = f"drivers/misc/{slug}.ko"
    dest = out_b / rel_ko
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(elf_blob)
    emitted += 1

if emitted > 0 and not omit_symvers:
    (out_b / "Module.symvers").write_text(
        "0x12345678\tusb_serial_register_drivers\tdrivers/usb/serial/usbserial\tEXPORT_SYMBOL_GPL\n",
        encoding="utf-8",
    )
PYEOF
    exit 0
    ;;
esac
exit 0
EOF

cat > "$MOCK_BIN/mock_aarch64-linux-gnu-gcc" <<'EOF'
#!/bin/sh
exit 0
EOF

cat > "$MOCK_BIN/mock_magiskboot" <<'EOF'
#!/bin/sh
cmd="$1"
shift
case "$cmd" in
  unpack)
    no_decomp=0
    if [ "${1:-}" = "-n" ]; then
      no_decomp=1
      shift
    fi
    img_path="$1"
    python3 - "$img_path" "$no_decomp" <<'PYEOF'
import gzip, os, struct, sys, time, zlib
from pathlib import Path

ready_file = os.environ.get("MOCK_UNPACK_READY_FILE")
release_file = os.environ.get("MOCK_UNPACK_RELEASE_FILE")
if ready_file and not os.path.exists(ready_file):
    Path(ready_file).write_text("ready\n", encoding="utf-8")
    if release_file:
        deadline = time.monotonic() + 5.0
        while not os.path.exists(release_file) and time.monotonic() < deadline:
            time.sleep(0.02)

img_bytes = Path(sys.argv[1]).read_bytes()
no_decomp = sys.argv[2] == "1"
magic = b"MOCKREPACK!"
if img_bytes.startswith(b"ANDROID!") and len(img_bytes) >= 1632:
    klen, _kaddr, rlen, _raddr, _slen, _saddr, _taddr, page_size = struct.unpack_from(
        "<8I", img_bytes, 8
    )
    k_aligned = ((klen + page_size - 1) // page_size) * page_size if klen else 0
    kernel_data = img_bytes[page_size : page_size + klen]
    ramdisk_offset = page_size + k_aligned
    ramdisk_data = img_bytes[ramdisk_offset : ramdisk_offset + rlen]
    if os.environ.get("MOCK_EMIT_KERNEL_DTB") == "1":
        Path("kernel_dtb").write_bytes(b"STALE_STOCK_KERNEL_DTB")
elif img_bytes.startswith(magic):
    offset = len(magic)
    klen, rlen = struct.unpack_from(">II", img_bytes, offset)
    offset += 8
    kernel_data = img_bytes[offset : offset + klen]
    offset += klen
    ramdisk_data = img_bytes[offset : offset + rlen]
else:
    kernel_data = gzip.compress(b"MOCK_KERNEL_OLD")
    ramdisk_data = gzip.compress(b"MOCK_RAMDISK_CPIO_CONTENT_V27")
    if os.environ.get("MOCK_EMIT_KERNEL_DTB") == "1":
        Path("kernel_dtb").write_bytes(b"STALE_STOCK_KERNEL_DTB")

if not no_decomp:
    if kernel_data.startswith(b"\x1f\x8b"):
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
        kernel_data = decomp.decompress(kernel_data)
    if ramdisk_data.startswith(b"\x1f\x8b"):
        ramdisk_data = gzip.decompress(ramdisk_data)

Path("kernel").write_bytes(kernel_data)
Path("ramdisk.cpio").write_bytes(ramdisk_data)
PYEOF
    exit $?
    ;;
  cpio)
    # $1 is ramdisk.cpio, $2 is "exists <entry>"
    ramdisk_path="$1"
    entry="${2#exists }"
    python3 - "$ramdisk_path" <<'PYEOF' || exit 1
import sys
from pathlib import Path

p = Path(sys.argv[1])
if not p.is_file():
    sys.stderr.write(f"mock_magiskboot: cpio missing file: {p}\n")
    sys.exit(1)
data = p.read_bytes()
if data.startswith(b"\x1f\x8b"):
    sys.stderr.write("mock_magiskboot: cpio cannot read gzip-compressed ramdisk.cpio\n")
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
    # $1 is orig boot.img, $2 is output boot.img
    orig_path="$1"
    out_path="$2"
    python3 - "$orig_path" "$out_path" "$no_comp" <<'PYEOF'
import gzip, os, struct, sys
from pathlib import Path

orig_bytes = Path(sys.argv[1]).read_bytes()
out_path = Path(sys.argv[2])
no_comp = sys.argv[3] == "1"

magic = b"MOCKREPACK!"
if orig_bytes.startswith(magic):
    offset = len(magic)
    klen, rlen = struct.unpack_from(">II", orig_bytes, offset)
    offset += 8
    orig_kernel = orig_bytes[offset : offset + klen]
    offset += klen
    orig_ramdisk = orig_bytes[offset : offset + rlen]
    orig_kernel_gz = orig_kernel.startswith(b"\x1f\x8b")
    orig_ramdisk_gz = orig_ramdisk.startswith(b"\x1f\x8b")
else:
    orig_kernel_gz = True
    orig_ramdisk_gz = True

kernel_data = Path("kernel").read_bytes()
if Path("kernel_dtb").exists():
    # Real magiskboot appends kernel_dtb back onto kernel during repack
    kernel_data += Path("kernel_dtb").read_bytes()
ramdisk_data = Path("ramdisk.cpio").read_bytes()

if not no_comp:
    # Real magiskboot repack without -n re-compresses payloads to match orig boot.img
    if orig_kernel_gz:
        kernel_data = gzip.compress(kernel_data)
    if orig_ramdisk_gz:
        ramdisk_data = gzip.compress(ramdisk_data)

if os.environ.get("MOCK_CORRUPT_REPACK_KERNEL") == "1":
    kernel_data += b"CORRUPTED_KERNEL"
if os.environ.get("MOCK_CORRUPT_REPACK_RAMDISK") == "1":
    ramdisk_data += b"CORRUPTED_RAMDISK"
blob = magic + struct.pack(">II", len(kernel_data), len(ramdisk_data)) + kernel_data + ramdisk_data
out_path.write_bytes(blob)
PYEOF
    exit $?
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

cat > "$MOCK_BIN/mock_corrupt_python" <<'EOF'
#!/bin/sh
# Test-only python3 wrapper that corrupts the staged output of bootimg_swap.py --out
# when MOCK_CORRUPT_REPACK_KERNEL=1 or MOCK_CORRUPT_REPACK_RAMDISK=1 is set so
# swap_boot_kernel.sh's post-repack --verify step is exercised end-to-end.
python3 "$@"
rc=$?
[ "$rc" -eq 0 ] || exit "$rc"
is_swap=0
out_target=""
prev=""
for arg in "$@"; do
  case "$arg" in
    *bootimg_swap.py) is_swap=1 ;;
  esac
  if [ "$prev" = "--out" ]; then
    out_target="$arg"
  fi
  prev="$arg"
done
if [ "$is_swap" -eq 1 ] && [ -n "$out_target" ] && [ -f "$out_target" ]; then
  if [ "${MOCK_CORRUPT_REPACK_KERNEL:-0}" = "1" ] || [ "${MOCK_CORRUPT_REPACK_RAMDISK:-0}" = "1" ]; then
    python3 - "$out_target" "${MOCK_CORRUPT_REPACK_KERNEL:-0}" "${MOCK_CORRUPT_REPACK_RAMDISK:-0}" <<'PYEOF'
import struct, sys
from pathlib import Path
p = Path(sys.argv[1])
corrupt_k = sys.argv[2] == "1"
corrupt_r = sys.argv[3] == "1"
buf = bytearray(p.read_bytes())
klen, _, rlen, _, _, _, _, page_size = struct.unpack_from("<8I", buf, 8)
k_aligned = ((klen + page_size - 1) // page_size) * page_size if klen else 0
if corrupt_k and klen > 0:
    buf[page_size] ^= 0xFF
if corrupt_r and rlen > 0:
    buf[page_size + k_aligned] ^= 0xFF
p.write_bytes(bytes(buf))
PYEOF
  fi
fi
exit 0
EOF

chmod 755 "$MOCK_BIN/mock_git" "$MOCK_BIN/mock_make" "$MOCK_BIN/mock_aarch64-linux-gnu-gcc" "$MOCK_BIN/mock_magiskboot" "$MOCK_BIN/mock_fastboot" "$MOCK_BIN/mock_corrupt_python"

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

# Missing cross-compiler must emit STANDBY_TOOLCHAIN_MISSING
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_notoolchain" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "nonexistent-aarch64-linux-gnu-" --allow-standby)
RC=$?
assert_eq "build_tier1 missing cross-compiler with --allow-standby exits 0" "0" "$RC"
assert_contains "build_tier1 missing cross-compiler reports STANDBY_TOOLCHAIN_MISSING" "$OUT" "STANDBY_TOOLCHAIN_MISSING"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_notoolchain2" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "nonexistent-aarch64-linux-gnu-")
RC=$?
assert_eq "build_tier1 missing cross-compiler without --allow-standby exits 2" "2" "$RC"
assert_contains "build_tier1 missing cross-compiler without --allow-standby reports STANDBY_TOOLCHAIN_MISSING" "$OUT" "STANDBY_TOOLCHAIN_MISSING"

# Wrong commit must fail closed
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_GIT_HEAD="deadbeef0000" sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_wrong" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
RC=$?
assert_eq "build_tier1 wrong commit fails closed" "1" "$RC"
assert_contains "build_tier1 wrong commit mentions pinned commit" "$OUT" "f21bb40e154a"

# BUILD_RC=2 diagnostic capture and fail-closed exit
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_MAKE_RC=2 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_rc2" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
RC=$?
assert_eq "build_tier1 propagates BUILD_RC=2" "2" "$RC"
assert_contains "build_tier1 BUILD_RC=2 captures compiler diagnostic" "$OUT" "simulated gcc-14 wall"

# Successful build with exact 252,059-byte DTB and usb-serial .ko artifacts
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_ok" \
  --module-profile usb-serial \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-")
RC=$?
assert_eq "build_tier1 valid build exits 0" "0" "$RC"
assert_contains "build_tier1 valid build status PASS" "$OUT" '"status":"PASS"'
assert_contains "build_tier1 valid build lists .ko artifact" "$OUT" 'ftdi_sio.ko'
assert_contains "build_tier1 valid build verifies vermagic" "$OUT" '"vermagic_verified":true'
assert_eq "build_tier1 writes build_manifest.json" "1" "$([ -f "$TMPDIR_ROOT/bout_ok/build_manifest.json" ] && echo 1 || echo 0)"
assert_eq "build_tier1 archives Module.symvers" "1" "$([ -f "$TMPDIR_ROOT/bout_ok/Module.symvers" ] && echo 1 || echo 0)"
assert_contains "build_tier1 manifest records kernel_release" "$OUT" '"kernel_release":"3.18.140-lineageos-gf21bb40e154a"'
assert_contains "build_tier1 manifest records base_commit" "$OUT" '"base_commit":"f21bb40e154a1111222233334444555566667777"'
assert_contains "build_tier1 manifest records git_dirty false" "$OUT" '"git_dirty":false'

# Zero-module build without --module-profile must fail closed (ko_count == 0)
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_zero_ko" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-")
RC=$?
assert_eq "build_tier1 zero-module build fails closed" "1" "$RC"
assert_contains "build_tier1 zero-module build status FAIL" "$OUT" '"status":"FAIL"'
assert_contains "build_tier1 zero-module build reason ZERO_KO_MODULES" "$OUT" '"reason":"ZERO_KO_MODULES"'
assert_contains "build_tier1 zero-module build records ko_count 0" "$OUT" '"ko_count":0'

# Multi-profile build with merge_config.sh merges usb-serial + rf-dongles and archives Module.symvers
KSRC_MERGE="$TMPDIR_ROOT/fake_kernel_src_merge"
mkdir -p "$KSRC_MERGE/scripts/kconfig"
MERGE_LOG="$TMPDIR_ROOT/merge_config_calls.log"
cat > "$KSRC_MERGE/scripts/kconfig/merge_config.sh" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$MERGE_LOG"
# -m -O <build_dir> <base_cfg> <frag1> [frag2...]
shift 3
base_cfg="\$1"
shift
for f in "\$@"; do
  printf '\n' >> "\$base_cfg"
  cat "\$f" >> "\$base_cfg"
done
EOF
chmod 755 "$KSRC_MERGE/scripts/kconfig/merge_config.sh"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC_MERGE" --out-dir "$TMPDIR_ROOT/bout_multi_profile" \
  --module-profile usb-serial --module-profile rf-dongles \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-")
RC=$?
assert_eq "build_tier1 multi-profile build exits 0" "0" "$RC"
assert_contains "build_tier1 multi-profile status PASS" "$OUT" '"status":"PASS"'
assert_contains "build_tier1 multi-profile includes ftdi_sio.ko" "$OUT" 'ftdi_sio.ko'
assert_contains "build_tier1 multi-profile includes ath9k_htc.ko" "$OUT" 'ath9k_htc.ko'
assert_contains "build_tier1 multi-profile includes dvb-usb-rtl28xxu.ko" "$OUT" 'dvb-usb-rtl28xxu.ko'
assert_contains "build_tier1 multi-profile invokes merge_config.sh with usb-serial" "$(cat "$MERGE_LOG")" 'usb-serial.fragment'
assert_contains "build_tier1 multi-profile invokes merge_config.sh with rf-dongles" "$(cat "$MERGE_LOG")" 'rf-dongles.fragment'
assert_eq "build_tier1 multi-profile archives Module.symvers" "1" "$([ -f "$TMPDIR_ROOT/bout_multi_profile/Module.symvers" ] && echo 1 || echo 0)"

# ELF .modinfo vermagic mismatch must fail closed
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_KO_VERMAGIC="4.9.337-mismatch" sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_bad_vermagic" \
  --module-profile usb-serial \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-")
RC=$?
assert_eq "build_tier1 vermagic mismatch fails closed" "1" "$RC"
assert_contains "build_tier1 vermagic mismatch status FAIL" "$OUT" '"status":"FAIL"'
assert_contains "build_tier1 vermagic mismatch reason VERMAGIC_MISMATCH" "$OUT" '"reason":"VERMAGIC_MISMATCH"'
assert_contains "build_tier1 vermagic mismatch records vermagic_verified false" "$OUT" '"vermagic_verified":false'

# Symlinked --module-profile must be refused
SYM_PROFILE="$TMPDIR_ROOT/sym_profile.fragment"
ln -s "$LAB_DIR/profiles/usb-serial.fragment" "$SYM_PROFILE"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_sym_profile" \
  --module-profile "$SYM_PROFILE" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
RC=$?
assert_eq "build_tier1 refuses symlinked --module-profile" "1" "$RC"
assert_contains "build_tier1 symlinked --module-profile error" "$OUT" "refusing symlink"

# Quoted multi-flag KCFLAGS and HOSTCFLAGS via --extra-make-args delivered intact to all 3 make stages
MAKE_ARGV_LOG="$TMPDIR_ROOT/make_argv_extra.log"
: > "$MAKE_ARGV_LOG"
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_MAKE_ARGV_LOG="$MAKE_ARGV_LOG" sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_extra_args" \
  --module-profile usb-serial \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" \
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
  --module-profile usb-serial \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" \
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
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" \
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
  --module-profile usb-serial \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-")
RC=$?
assert_eq "build_tier1 descendant commit exits 0" "0" "$RC"
assert_contains "build_tier1 descendant commit records HEAD commit" "$OUT" '"commit":"1234abcd56789000111122223333444455556666"'
assert_contains "build_tier1 descendant commit records base_commit" "$OUT" '"base_commit":"f21bb40e154a1111222233334444555566667777"'
assert_contains "build_tier1 descendant commit records descendant kernel_release" "$OUT" '"kernel_release":"3.18.140-lineageos-g1234abcd5678"'

# Dirty working tree fails closed by default and passes with --allow-dirty
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_GIT_STATUS=" M drivers/net/wireless/prima/foo.c" \
  sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_dirty_fail" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
RC=$?
assert_eq "build_tier1 dirty tree fails closed without --allow-dirty" "1" "$RC"
assert_contains "build_tier1 dirty tree error mentions --allow-dirty" "$OUT" "--allow-dirty"

OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_GIT_STATUS=" M drivers/net/wireless/prima/foo.c" \
  MOCK_KERNEL_RELEASE="3.18.140-lineageos-gf21bb40e154a-dirty" \
  sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_dirty_ok" \
  --module-profile usb-serial \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" --allow-dirty)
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
  --module-profile usb-serial \
  --expected-commit "$BASE_PREFIX" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-")
RC=$?
assert_eq "build_tier1 real git descendant commit exits 0" "0" "$RC"
assert_contains "build_tier1 real git records base_commit" "$OUT" "\"base_commit\":\"$BASE_SHA\""
assert_contains "build_tier1 real git records HEAD commit" "$OUT" "\"commit\":\"$HEAD_SHA\""
assert_contains "build_tier1 real git clean records git_dirty false" "$OUT" '"git_dirty":false'

printf 'uncommitted\n' >> "$REAL_GIT_SRC/Makefile"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$REAL_GIT_SRC" --out-dir "$TMPDIR_ROOT/bout_realgit_dirty" \
  --expected-commit "$BASE_PREFIX" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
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
  --module-profile usb-serial \
  --git-bin "$MOCK_BIN/mock_git_hash_only" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" --allow-dirty)
RC=$?
assert_eq "build_tier1 hash-only mock_git merge-base prefix check passes" "0" "$RC"

# Nested output symlink guards: build, logs, defconfig.log, build.log, build_manifest.json, modules.manifest, build/.config
SENTINEL_FILE="$TMPDIR_ROOT/external_sentinel.txt"
printf 'UNTOUCHED_SENTINEL\n' > "$SENTINEL_FILE"
EXTERNAL_DIR="$TMPDIR_ROOT/external_dir"
mkdir -p "$EXTERNAL_DIR"

# Symlinked $OUT_DIR/build (with trailing slash on --out-dir)
BOUT_SYM_BUILD="$TMPDIR_ROOT/bout_sym_build"
mkdir -p "$BOUT_SYM_BUILD"
ln -s "$EXTERNAL_DIR" "$BOUT_SYM_BUILD/build"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$BOUT_SYM_BUILD/" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
RC=$?
assert_eq "build_tier1 refuses symlinked build dir" "1" "$RC"
assert_contains "build_tier1 symlinked build dir error" "$OUT" "refusing symlink"
assert_eq "build_tier1 symlinked build dir leaves external dir empty" "" "$(ls -A "$EXTERNAL_DIR")"

# Symlinked $OUT_DIR/logs
BOUT_SYM_LOGS="$TMPDIR_ROOT/bout_sym_logs"
mkdir -p "$BOUT_SYM_LOGS"
ln -s "$EXTERNAL_DIR" "$BOUT_SYM_LOGS/logs"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$BOUT_SYM_LOGS" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
RC=$?
assert_eq "build_tier1 refuses symlinked logs dir" "1" "$RC"
assert_contains "build_tier1 symlinked logs dir error" "$OUT" "refusing symlink"
assert_eq "build_tier1 symlinked logs dir leaves external dir empty" "" "$(ls -A "$EXTERNAL_DIR")"

# Symlinked nested output files must be refused and leave external sentinel untouched
for _rel_path in \
  "logs/defconfig.log" \
  "logs/build.log" \
  "build_manifest.json" \
  "modules.manifest" \
  "build/.config"; do
  _case_tag=$(printf '%s' "$_rel_path" | tr '/.' '__')
  _case_out="$TMPDIR_ROOT/bout_sym_${_case_tag}"
  mkdir -p "$_case_out/build" "$_case_out/logs"
  ln -s "$SENTINEL_FILE" "$_case_out/$_rel_path"
  OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
    --kernel-src "$KSRC" --out-dir "$_case_out" \
    --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
    --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
  RC=$?
  assert_eq "build_tier1 refuses symlinked $_rel_path" "1" "$RC"
  assert_contains "build_tier1 symlinked $_rel_path error" "$OUT" "refusing symlink"
  assert_eq "build_tier1 symlinked $_rel_path leaves sentinel untouched" "UNTOUCHED_SENTINEL" "$(cat "$SENTINEL_FILE")"
done

# Empty, wildcard, short, and non-hex --expected-commit values must fail closed
for _bad_commit in "" "*" "f21" "zzzz" "f21bb40e*"; do
  _label="${_bad_commit:-<empty>}"
  OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
    --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_bad_commit" \
    --expected-commit "$_bad_commit" \
    --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
    --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
  RC=$?
  assert_eq "build_tier1 rejects invalid --expected-commit '$_label'" "1" "$RC"
  assert_contains "build_tier1 invalid --expected-commit '$_label' error" "$OUT" "--expected-commit"
done

# Empty BASE_COMMIT from git merge-base must fail closed
cat > "$MOCK_BIN/mock_git_empty_merge_base" <<'EOF'
#!/bin/sh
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
    printf '%s\n' "f21bb40e154a1111222233334444555566667777"
    ;;
  merge-base)
    exit 1
    ;;
esac
EOF
chmod 755 "$MOCK_BIN/mock_git_empty_merge_base"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_empty_merge_base" \
  --git-bin "$MOCK_BIN/mock_git_empty_merge_base" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
RC=$?
assert_eq "build_tier1 empty git merge-base fails closed" "1" "$RC"
assert_contains "build_tier1 empty git merge-base error" "$OUT" "merge-base"

# Atomic manifest staging leaves no leftover temp files on PASS or BUILD_RC=2 FAIL
assert_eq "build_tier1 PASS leaves no temp manifest files" "" "$(find "$TMPDIR_ROOT/bout_ok" -maxdepth 1 -name '.*.tmp.*')"
assert_eq "build_tier1 BUILD_RC=2 leaves no temp manifest files" "" "$(find "$TMPDIR_ROOT/bout_rc2" -maxdepth 1 -name '.*.tmp.*')"
assert_eq "build_tier1 BUILD_RC=2 writes build_manifest.json" "1" "$([ -f "$TMPDIR_ROOT/bout_rc2/build_manifest.json" ] && echo 1 || echo 0)"

# Pre-existing directory at output file paths must fail closed and leave directory empty
for _dir_rel_path in \
  "build_manifest.json" \
  "modules.manifest" \
  "logs/defconfig.log" \
  "logs/build.log" \
  "build/.config"; do
  _dir_tag=$(printf '%s' "$_dir_rel_path" | tr '/.' '__')
  _dir_out="$TMPDIR_ROOT/bout_dir_${_dir_tag}"
  mkdir -p "$_dir_out/build" "$_dir_out/logs" "$_dir_out/$_dir_rel_path"
  OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
    --kernel-src "$KSRC" --out-dir "$_dir_out" \
    --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
    --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
  RC=$?
  assert_eq "build_tier1 rejects directory $_dir_rel_path" "1" "$RC"
  assert_contains "build_tier1 directory $_dir_rel_path error" "$OUT" "refusing non-regular file"
  assert_eq "build_tier1 directory $_dir_rel_path stays empty" "" "$(ls -A "$_dir_out/$_dir_rel_path")"
  assert_eq "build_tier1 directory $_dir_rel_path leaves no temp files" "" "$(find "$_dir_out" -maxdepth 1 -name '.*.tmp.*')"
done

# Uppercase --expected-commit prefix matches lowercase git merge-base output
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_upper_commit" \
  --module-profile usb-serial \
  --expected-commit "F21BB40E154A" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-")
RC=$?
assert_eq "build_tier1 accepts uppercase --expected-commit" "0" "$RC"
assert_contains "build_tier1 uppercase --expected-commit status PASS" "$OUT" '"status":"PASS"'
assert_contains "build_tier1 uppercase --expected-commit records base_commit" "$OUT" '"base_commit":"f21bb40e154a1111222233334444555566667777"'

# Uppercase git merge-base output matches lowercase --expected-commit
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_GIT_MERGE_BASE="F21BB40E154A1111222233334444555566667777" \
  sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_upper_merge_base" \
  --module-profile usb-serial \
  --expected-commit "f21bb40e154a" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-")
RC=$?
assert_eq "build_tier1 accepts uppercase git merge-base output" "0" "$RC"
assert_contains "build_tier1 uppercase git merge-base status PASS" "$OUT" '"status":"PASS"'

# git status exit 128 must fail closed both without and with --allow-dirty
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_GIT_STATUS_RC=128 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_git_status_128" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
RC=$?
assert_eq "build_tier1 fails closed on git status exit 128" "1" "$RC"
assert_contains "build_tier1 git status exit 128 error" "$OUT" "git status --porcelain failed with RC=128"
assert_eq "build_tier1 git status exit 128 writes no manifest" "0" "$([ -e "$TMPDIR_ROOT/bout_git_status_128/build_manifest.json" ] && echo 1 || echo 0)"

OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_GIT_STATUS_RC=128 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$TMPDIR_ROOT/bout_git_status_128_dirty" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" --allow-dirty 2>&1)
RC=$?
assert_eq "build_tier1 fails closed on git status exit 128 even with --allow-dirty" "1" "$RC"
assert_contains "build_tier1 git status exit 128 with --allow-dirty error" "$OUT" "git status --porcelain failed with RC=128"
assert_eq "build_tier1 git status exit 128 with --allow-dirty writes no manifest" "0" "$([ -e "$TMPDIR_ROOT/bout_git_status_128_dirty/build_manifest.json" ] && echo 1 || echo 0)"

# ==============================================================================
# 2. swap_boot_kernel.sh tests
# ==============================================================================
STOCK_BOOT="$TMPDIR_ROOT/stock_magisk_adb_boot.img"
python3 - "$STOCK_BOOT" <<'PYEOF'
import gzip, hashlib, struct, sys
from pathlib import Path

def make_boot_v0(kernel: bytes, ramdisk: bytes, tail: bytes = b"", page_size: int = 4096) -> bytes:
    def pad(b: bytes) -> bytes:
        if not b:
            return b""
        rem = len(b) % page_size
        return b if rem == 0 else b + b"\x00" * (page_size - rem)
    sha = hashlib.sha1()
    for sec in (kernel, ramdisk, b""):
        sha.update(sec)
        sha.update(struct.pack("<I", len(sec)))
    boot_id = sha.digest() + b"\x00" * 12
    hdr = struct.pack(
        "<8s10I16s512s32s1024s",
        b"ANDROID!",
        len(kernel), 0x80008000,
        len(ramdisk), 0x81000000,
        0, 0x80F00000,
        0x80000100, page_size,
        0, 0x16000150,
        b"TBX704V".ljust(16, b"\x00"),
        b"console=ttyHSL0,115200,n8".ljust(512, b"\x00"),
        boot_id,
        b"".ljust(1024, b"\x00"),
    ).ljust(page_size, b"\x00")
    return hdr + pad(kernel) + pad(ramdisk) + tail

kernel = gzip.compress(b"ANDROID!STOCK_MAGISK_V27_OLD_KERNEL_IMAGE" * 32)
ramdisk = gzip.compress(b"070701MOCK_RAMDISK_CPIO_CONTENT_V27_ADB_KEYS")
tail = b"AVB_TRAILING_SIGNATURE_METADATA_STOCK"
Path(sys.argv[1]).write_bytes(make_boot_v0(kernel, ramdisk, tail=tail))
PYEOF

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

# Full swap succeeds even when magiskboot unpack emits a stale split kernel_dtb
BACKUP_DTB_DIR="$TMPDIR_ROOT/backup_dtb_clean"
SWAPPED_DTB_IMG="$TMPDIR_ROOT/tier1-boot-dtb-clean.img"
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_EMIT_KERNEL_DTB=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$BACKUP_DTB_DIR" --out "$SWAPPED_DTB_IMG" --magiskboot "$MOCK_BIN/mock_magiskboot")
RC=$?
assert_eq "swap_boot_kernel cleans split kernel_dtb and exits 0" "0" "$RC"
assert_contains "swap_boot_kernel split kernel_dtb cleanup status PASS" "$OUT" '"status":"PASS"'
assert_eq "swap_boot_kernel creates swapped image after kernel_dtb cleanup" "1" "$([ -f "$SWAPPED_DTB_IMG" ] && echo 1 || echo 0)"

# Post-repack verification fails closed when repacked kernel is corrupted and leaves output and backup untouched
CORRUPT_OUT_DIR="$TMPDIR_ROOT/corrupt_out_k"
CORRUPT_BAK_K_DIR="$TMPDIR_ROOT/bak_corrupt_k"
mkdir -p "$CORRUPT_OUT_DIR"
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_CORRUPT_REPACK_KERNEL=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$CORRUPT_BAK_K_DIR" \
  --out "$CORRUPT_OUT_DIR/tier1-corrupt-k.img" --magiskboot "$MOCK_BIN/mock_magiskboot" \
  --python-bin "$MOCK_BIN/mock_corrupt_python" 2>&1)
RC=$?
assert_eq "swap_boot_kernel fails closed on repacked kernel corruption" "1" "$RC"
assert_contains "swap_boot_kernel reports kernel SHA-256 mismatch" "$OUT" "kernel SHA-256 mismatch"
assert_eq "swap_boot_kernel creates no output on kernel corruption" "0" "$([ -e "$CORRUPT_OUT_DIR/tier1-corrupt-k.img" ] && echo 1 || echo 0)"
assert_eq "swap_boot_kernel leaves no temp files on kernel corruption" "" "$(ls -A "$CORRUPT_OUT_DIR")"
assert_eq "swap_boot_kernel does not create backup dir on kernel corruption" "0" "$([ -e "$CORRUPT_BAK_K_DIR" ] && echo 1 || echo 0)"

# Post-repack verification fails closed when repacked ramdisk is corrupted and leaves output and pre-existing empty backup untouched
CORRUPT_OUT_R_DIR="$TMPDIR_ROOT/corrupt_out_r"
CORRUPT_BAK_R_DIR="$TMPDIR_ROOT/bak_corrupt_r"
mkdir -p "$CORRUPT_OUT_R_DIR" "$CORRUPT_BAK_R_DIR"
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_CORRUPT_REPACK_RAMDISK=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$CORRUPT_BAK_R_DIR" \
  --out "$CORRUPT_OUT_R_DIR/tier1-corrupt-r.img" --magiskboot "$MOCK_BIN/mock_magiskboot" \
  --python-bin "$MOCK_BIN/mock_corrupt_python" 2>&1)
RC=$?
assert_eq "swap_boot_kernel fails closed on repacked ramdisk corruption" "1" "$RC"
assert_contains "swap_boot_kernel reports ramdisk SHA-256 mismatch" "$OUT" "ramdisk.cpio SHA-256 mismatch"
assert_eq "swap_boot_kernel creates no output on ramdisk corruption" "0" "$([ -e "$CORRUPT_OUT_R_DIR/tier1-corrupt-r.img" ] && echo 1 || echo 0)"
assert_eq "swap_boot_kernel leaves no temp files on ramdisk corruption" "" "$(ls -A "$CORRUPT_OUT_R_DIR")"
assert_eq "swap_boot_kernel leaves pre-existing empty backup dir untouched on ramdisk corruption" "" "$(ls -A "$CORRUPT_BAK_R_DIR")"

# Symlinked input boot.img refused
SYM_BOOT="$TMPDIR_ROOT/sym_boot.img"
ln -s "$STOCK_BOOT" "$SYM_BOOT"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$SYM_BOOT" --kernel "$VALID_IMG" --backup-dir "$TMPDIR_ROOT/bak_sym" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" --dry-run 2>&1)
RC=$?
assert_eq "swap_boot_kernel refuses symlinked --boot" "1" "$RC"
assert_contains "swap_boot_kernel symlink error message" "$OUT" "refusing symlink"

# Synthetic ANDROID! v0 boot images with explicit gzip-compressed and uncompressed ramdisk.cpio
GZ_STOCK_BOOT="$TMPDIR_ROOT/stock_gz_boot.img"
RAW_STOCK_BOOT="$TMPDIR_ROOT/stock_uncompressed_ramdisk_boot.img"
python3 - "$VALID_IMG" "$GZ_STOCK_BOOT" "$RAW_STOCK_BOOT" <<'PYEOF'
import gzip, hashlib, struct, sys
from pathlib import Path

kernel_gz_dtb = Path(sys.argv[1]).read_bytes()
gz_boot = Path(sys.argv[2])
raw_boot = Path(sys.argv[3])

def make_boot_v0(kernel: bytes, ramdisk: bytes, tail: bytes = b"", page_size: int = 4096) -> bytes:
    def pad(b: bytes) -> bytes:
        if not b:
            return b""
        rem = len(b) % page_size
        return b if rem == 0 else b + b"\x00" * (page_size - rem)
    sha = hashlib.sha1()
    for sec in (kernel, ramdisk, b""):
        sha.update(sec)
        sha.update(struct.pack("<I", len(sec)))
    boot_id = sha.digest() + b"\x00" * 12
    hdr = struct.pack(
        "<8s10I16s512s32s1024s",
        b"ANDROID!",
        len(kernel), 0x80008000,
        len(ramdisk), 0x81000000,
        0, 0x80F00000,
        0x80000100, page_size,
        0, 0x16000150,
        b"TBX704V".ljust(16, b"\x00"),
        b"console=ttyHSL0,115200,n8".ljust(512, b"\x00"),
        boot_id,
        b"".ljust(1024, b"\x00"),
    ).ljust(page_size, b"\x00")
    return hdr + pad(kernel) + pad(ramdisk) + tail

ramdisk_raw = b"070701MOCK_UNCOMPRESSED_RAMDISK_CPIO_V27"
ramdisk_gz = gzip.compress(ramdisk_raw)

gz_boot.write_bytes(make_boot_v0(kernel_gz_dtb, ramdisk_gz, tail=b"AVB_GZ_TAIL"))
raw_boot.write_bytes(make_boot_v0(kernel_gz_dtb, ramdisk_raw, tail=b"AVB_RAW_TAIL"))
PYEOF

# Gzip-compressed stock ramdisk + Image.gz-dtb: --dry-run and full swap
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$GZ_STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$TMPDIR_ROOT/bak_gz_dry" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" --dry-run)
RC=$?
assert_eq "swap_boot_kernel gzip stock --dry-run exits 0" "0" "$RC"
assert_contains "swap_boot_kernel gzip stock --dry-run reports DRY_RUN_PASS" "$OUT" '"status":"DRY_RUN_PASS"'

GZ_SWAPPED_IMG="$TMPDIR_ROOT/tier1-gz-boot.img"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$GZ_STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$TMPDIR_ROOT/bak_gz_ok" --out "$GZ_SWAPPED_IMG" --magiskboot "$MOCK_BIN/mock_magiskboot")
RC=$?
assert_eq "swap_boot_kernel gzip stock full swap exits 0" "0" "$RC"
assert_contains "swap_boot_kernel gzip stock full swap status PASS" "$OUT" '"status":"PASS"'

# Verify repacked gzip image unpacks cleanly without -n, passes cpio inspection,
# and preserves ramdisk & AVB tail byte-for-byte
REPACK_INSPECT_DIR="$TMPDIR_ROOT/repack_inspect"
mkdir -p "$REPACK_INSPECT_DIR"
(cd "$REPACK_INSPECT_DIR" && "$MOCK_BIN/mock_magiskboot" unpack "$GZ_SWAPPED_IMG" && "$MOCK_BIN/mock_magiskboot" cpio ramdisk.cpio "exists overlay.d/init.deck_adb.rc")
RC=$?
assert_eq "repacked gzip boot image passes plain unpack + cpio check" "0" "$RC"

BYTE_CHECK=$(python3 - "$REPO_ROOT" "$GZ_STOCK_BOOT" "$VALID_IMG" "$GZ_SWAPPED_IMG" <<'PYEOF'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from deck.lab.kernel_tier1 import bootimg_swap
orig, e0 = bootimg_swap.parse_boot_image(Path(sys.argv[2]).read_bytes())
swapped, e1 = bootimg_swap.parse_boot_image(Path(sys.argv[4]).read_bytes())
kern = Path(sys.argv[3]).read_bytes()
ok = (
    e0 is None and e1 is None and orig is not None and swapped is not None
    and swapped.kernel == kern
    and swapped.ramdisk == orig.ramdisk
    and swapped.tail == orig.tail == b"AVB_GZ_TAIL"
)
print("OK" if ok else f"FAIL:{e0}:{e1}")
PYEOF
)
assert_eq "repacked gzip ANDROID! image preserves ramdisk and AVB tail byte-for-byte" "OK" "$BYTE_CHECK"

# Uncompressed stock ramdisk: --dry-run and full swap
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$RAW_STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$TMPDIR_ROOT/bak_raw_dry" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" --dry-run)
RC=$?
assert_eq "swap_boot_kernel uncompressed ramdisk --dry-run exits 0" "0" "$RC"
assert_contains "swap_boot_kernel uncompressed ramdisk --dry-run reports DRY_RUN_PASS" "$OUT" '"status":"DRY_RUN_PASS"'

RAW_SWAPPED_IMG="$TMPDIR_ROOT/tier1-raw-boot.img"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$RAW_STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$TMPDIR_ROOT/bak_raw_ok" --out "$RAW_SWAPPED_IMG" --magiskboot "$MOCK_BIN/mock_magiskboot")
RC=$?
assert_eq "swap_boot_kernel uncompressed ramdisk full swap exits 0" "0" "$RC"
assert_contains "swap_boot_kernel uncompressed ramdisk full swap status PASS" "$OUT" '"status":"PASS"'

# Negative assertion: mock_magiskboot cpio rejects gzip-compressed ramdisk.cpio from unpack -n
NEG_CPIO_DIR="$TMPDIR_ROOT/neg_cpio"
mkdir -p "$NEG_CPIO_DIR"
(cd "$NEG_CPIO_DIR" && "$MOCK_BIN/mock_magiskboot" unpack -n "$GZ_STOCK_BOOT")
OUT=$(cd "$NEG_CPIO_DIR" && "$MOCK_BIN/mock_magiskboot" cpio ramdisk.cpio "exists overlay.d/init.deck_adb.rc" 2>&1)
RC=$?
assert_eq "mock_magiskboot cpio rejects gzip-compressed ramdisk.cpio" "1" "$RC"
assert_contains "mock_magiskboot cpio error mentions gzip-compressed ramdisk" "$OUT" "gzip-compressed"

# Negative assertion: repack without -n on raw unpack -n payloads double-compresses and breaks SHA-256 verification
NEG_REPACK_DIR="$TMPDIR_ROOT/neg_repack"
NEG_VERIFY_DIR="$TMPDIR_ROOT/neg_repack_verify"
mkdir -p "$NEG_REPACK_DIR" "$NEG_VERIFY_DIR"
(
  cd "$NEG_REPACK_DIR"
  "$MOCK_BIN/mock_magiskboot" unpack -n "$GZ_STOCK_BOOT"
  cp "$VALID_IMG" kernel
  "$MOCK_BIN/mock_magiskboot" repack "$GZ_STOCK_BOOT" "$TMPDIR_ROOT/double_compressed.img"
)
(
  cd "$NEG_VERIFY_DIR"
  "$MOCK_BIN/mock_magiskboot" unpack -n "$TMPDIR_ROOT/double_compressed.img"
)
NEG_SHA_CHECK=$(python3 - "$VALID_IMG" "$NEG_REPACK_DIR/ramdisk.cpio" "$NEG_VERIFY_DIR/kernel" "$NEG_VERIFY_DIR/ramdisk.cpio" <<'PYEOF'
import hashlib, sys
from pathlib import Path
def h(p): return hashlib.sha256(Path(p).read_bytes()).hexdigest()
k_match = h(sys.argv[1]) == h(sys.argv[3])
r_match = h(sys.argv[2]) == h(sys.argv[4])
print(f"kernel_match={k_match},ramdisk_match={r_match}")
PYEOF
)
assert_eq "repack without -n double-compresses payloads and fails raw SHA-256 check" "kernel_match=False,ramdisk_match=False" "$NEG_SHA_CHECK"

# Signal interruption tests: SIGINT (130) and SIGTERM (143) run cleanup once and exit immediately
for _sig_pair in "INT:130" "TERM:143"; do
  _sig_name="${_sig_pair%%:*}"
  _sig_expected_rc="${_sig_pair#*:}"
  SIG_CASE_DIR="$TMPDIR_ROOT/sig_${_sig_name}"
  SIG_TMPDIR="$SIG_CASE_DIR/tmp"
  SIG_OUT_DIR="$SIG_CASE_DIR/out"
  SIG_BAK_DIR="$SIG_CASE_DIR/bak"
  SIG_READY="$SIG_CASE_DIR/unpack.ready"
  SIG_RELEASE="$SIG_CASE_DIR/unpack.release"
  mkdir -p "$SIG_TMPDIR" "$SIG_OUT_DIR"

  SIG_RESULT=$(python3 - "$LAB_DIR/swap_boot_kernel.sh" "$STOCK_BOOT" "$VALID_IMG" \
    "$SIG_BAK_DIR" "$SIG_OUT_DIR/swapped.img" "$MOCK_BIN/mock_magiskboot" \
    "$SIG_TMPDIR" "$SIG_READY" "$SIG_RELEASE" "$_sig_name" <<'PYEOF'
import os, signal, subprocess, sys, time
from pathlib import Path

(
    script_path,
    boot_img,
    kernel_img,
    backup_dir,
    out_img,
    magiskboot,
    sig_tmpdir,
    ready_file,
    release_file,
    sig_name,
) = sys.argv[1:11]

env = os.environ.copy()
env["DECK_LAB_KERNEL_TIER1"] = "1"
env["TMPDIR"] = sig_tmpdir
env["MOCK_UNPACK_READY_FILE"] = ready_file
env["MOCK_UNPACK_RELEASE_FILE"] = release_file

def reset_signals():
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)

proc = subprocess.Popen(
    [
        "/bin/sh",
        script_path,
        "--boot", boot_img,
        "--kernel", kernel_img,
        "--backup-dir", backup_dir,
        "--out", out_img,
        "--magiskboot", magiskboot,
    ],
    env=env,
    stdout=subprocess.PIPE,
    stderr=subprocess.PIPE,
    text=True,
    preexec_fn=reset_signals,
)

deadline = time.monotonic() + 5.0
while not os.path.exists(ready_file) and time.monotonic() < deadline:
    if proc.poll() is not None:
        break
    time.sleep(0.02)

saw_workdir = any(
    name.startswith("deck_tier1_swap.") for name in os.listdir(sig_tmpdir)
)
sig_num = getattr(signal, f"SIG{sig_name}")
if proc.poll() is None:
    os.kill(proc.pid, sig_num)
Path(release_file).write_text("go\n", encoding="utf-8")
_, stderr = proc.communicate(timeout=10)
leftover_tmp = sorted(os.listdir(sig_tmpdir))
leftover_out = sorted(os.listdir(os.path.dirname(out_img)))
bak_exists = os.path.exists(backup_dir)
print(
    f"rc={proc.returncode},saw_workdir={saw_workdir},"
    f"leftover_tmp={len(leftover_tmp)},leftover_out={len(leftover_out)},"
    f"bak_exists={bak_exists}"
)
if stderr.strip():
    sys.stderr.write(stderr)
PYEOF
  )
  assert_eq "swap_boot_kernel SIG${_sig_name} exits ${_sig_expected_rc} and cleans up all artifacts" \
    "rc=${_sig_expected_rc},saw_workdir=True,leftover_tmp=0,leftover_out=0,bak_exists=False" \
    "$SIG_RESULT"
done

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

# ==============================================================================
# 4. Backup guard & idempotent reuse tests (swap_boot_kernel.sh)
# ==============================================================================
ALT_STOCK_BOOT="$TMPDIR_ROOT/alt_stock_magisk_adb_boot.img"
python3 - "$ALT_STOCK_BOOT" <<'PYEOF'
import gzip, hashlib, struct, sys
from pathlib import Path

page_size = 4096
def pad(b: bytes) -> bytes:
    rem = len(b) % page_size
    return b if rem == 0 else b + b"\x00" * (page_size - rem)

kernel = gzip.compress(b"ANDROID!DIFFERENT_STOCK_MAGISK_V27_KERNEL" * 24)
ramdisk = gzip.compress(b"070701ALT_MOCK_RAMDISK_CPIO_V27")
sha = hashlib.sha1()
for sec in (kernel, ramdisk, b""):
    sha.update(sec)
    sha.update(struct.pack("<I", len(sec)))
boot_id = sha.digest() + b"\x00" * 12
hdr = struct.pack(
    "<8s10I16s512s32s1024s",
    b"ANDROID!",
    len(kernel), 0x80008000,
    len(ramdisk), 0x81000000,
    0, 0x80F00000,
    0x80000100, page_size,
    0, 0x16000150,
    b"TBX704V_ALT".ljust(16, b"\x00"),
    b"console=ttyHSL0,115200,n8".ljust(512, b"\x00"),
    boot_id,
    b"".ljust(1024, b"\x00"),
).ljust(page_size, b"\x00")
Path(sys.argv[1]).write_bytes(hdr + pad(kernel) + pad(ramdisk) + b"AVB_ALT_TAIL")
PYEOF

# Backup mismatch without --overwrite-backup must fail closed and leave backup untouched
MISMATCH_DIR="$TMPDIR_ROOT/backup_mismatch"
cp -R "$BACKUP_DIR" "$MISMATCH_DIR"
ORIG_MISMATCH_SHA=$(cat "$MISMATCH_DIR/stock_boot.sha256")
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$ALT_STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$MISMATCH_DIR" --out "$TMPDIR_ROOT/out_mismatch.img" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" 2>&1)
RC=$?
assert_eq "swap_boot_kernel refuses mismatched stock into existing backup dir" "1" "$RC"
assert_contains "swap_boot_kernel mismatch error mentions SHA-256 mismatch" "$OUT" "SHA-256 mismatch"
assert_contains "swap_boot_kernel mismatch error mentions --overwrite-backup" "$OUT" "--overwrite-backup"
assert_eq "swap_boot_kernel mismatch leaves existing stock_boot.sha256 untouched" "$ORIG_MISMATCH_SHA" "$(cat "$MISMATCH_DIR/stock_boot.sha256")"
assert_eq "swap_boot_kernel mismatch creates no output image" "0" "$([ -e "$TMPDIR_ROOT/out_mismatch.img" ] && echo 1 || echo 0)"

# Partial backup (missing stock_boot.sha256) fails closed without --overwrite-backup
PARTIAL_DIR="$TMPDIR_ROOT/backup_partial"
cp -R "$BACKUP_DIR" "$PARTIAL_DIR"
rm -f "$PARTIAL_DIR/stock_boot.sha256"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$PARTIAL_DIR" --out "$TMPDIR_ROOT/out_partial.img" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" 2>&1)
RC=$?
assert_eq "swap_boot_kernel fails closed on partial backup missing stock_boot.sha256" "1" "$RC"
assert_contains "swap_boot_kernel partial backup error mentions incomplete" "$OUT" "incomplete"
assert_eq "swap_boot_kernel partial backup creates no output image" "0" "$([ -e "$TMPDIR_ROOT/out_partial.img" ] && echo 1 || echo 0)"

# Malformed rollback_manifest.json fails closed without --overwrite-backup
MALFORMED_DIR="$TMPDIR_ROOT/backup_malformed"
cp -R "$BACKUP_DIR" "$MALFORMED_DIR"
printf '{not valid json' > "$MALFORMED_DIR/rollback_manifest.json"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$MALFORMED_DIR" --out "$TMPDIR_ROOT/out_malformed.img" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" 2>&1)
RC=$?
assert_eq "swap_boot_kernel fails closed on malformed rollback_manifest.json" "1" "$RC"
assert_contains "swap_boot_kernel malformed manifest error mentions malformed" "$OUT" "malformed"

# Identical-stock idempotent reuse preserves stock_boot.img and stock_boot.sha256 untouched
REUSE_DIR="$TMPDIR_ROOT/backup_reuse"
cp -R "$BACKUP_DIR" "$REUSE_DIR"
BEFORE_STAT=$(python3 -c 'import os,sys; print([(os.stat(p).st_ino, os.stat(p).st_mtime_ns) for p in sys.argv[1:]])' \
  "$REUSE_DIR/stock_boot.img" "$REUSE_DIR/stock_boot.sha256")
REUSE_OUT="$TMPDIR_ROOT/tier1-boot-reuse.img"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$REUSE_DIR" --out "$REUSE_OUT" \
  --magiskboot "$MOCK_BIN/mock_magiskboot")
RC=$?
AFTER_STAT=$(python3 -c 'import os,sys; print([(os.stat(p).st_ino, os.stat(p).st_mtime_ns) for p in sys.argv[1:]])' \
  "$REUSE_DIR/stock_boot.img" "$REUSE_DIR/stock_boot.sha256")
assert_eq "swap_boot_kernel identical-stock reuse exits 0" "0" "$RC"
assert_contains "swap_boot_kernel identical-stock reuse status PASS" "$OUT" '"status":"PASS"'
assert_eq "swap_boot_kernel identical-stock reuse leaves stock_boot.img and stock_boot.sha256 untouched" "$BEFORE_STAT" "$AFTER_STAT"
assert_contains "swap_boot_kernel identical-stock reuse updates rollback_manifest.json out path" "$(cat "$REUSE_DIR/rollback_manifest.json")" "$REUSE_OUT"

# --overwrite-backup replaces mismatched backup cleanly
OVERWRITE_DIR="$TMPDIR_ROOT/backup_overwrite"
cp -R "$BACKUP_DIR" "$OVERWRITE_DIR"
OVERWRITE_OUT="$TMPDIR_ROOT/tier1-boot-overwrite.img"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$ALT_STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$OVERWRITE_DIR" --out "$OVERWRITE_OUT" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" --overwrite-backup)
RC=$?
ALT_SHA=$(python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$ALT_STOCK_BOOT")
assert_eq "swap_boot_kernel --overwrite-backup exits 0" "0" "$RC"
assert_contains "swap_boot_kernel --overwrite-backup status PASS" "$OUT" '"status":"PASS"'
assert_contains "swap_boot_kernel --overwrite-backup updates stock_boot.sha256" "$(cat "$OVERWRITE_DIR/stock_boot.sha256")" "$ALT_SHA"
OUT_RB=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" --backup-dir "$OVERWRITE_DIR")
RC_RB=$?
assert_eq "rollback_boot verifies overwritten backup cleanly" "0" "$RC_RB"
assert_contains "rollback_boot overwritten backup status READY" "$OUT_RB" '"status":"READY"'

# --backup-dir existing as a non-directory fails closed before repacking
NONDIR_BAK="$TMPDIR_ROOT/backup_is_regular_file"
printf 'NOT_A_DIRECTORY' > "$NONDIR_BAK"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$NONDIR_BAK" --out "$TMPDIR_ROOT/out_nondir.img" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" 2>&1)
RC=$?
assert_eq "swap_boot_kernel fails closed when --backup-dir is a regular file" "1" "$RC"
assert_contains "swap_boot_kernel non-directory error message" "$OUT" "not a directory"
assert_eq "swap_boot_kernel non-directory leaves regular file untouched" "NOT_A_DIRECTORY" "$(cat "$NONDIR_BAK")"
assert_eq "swap_boot_kernel non-directory creates no output image" "0" "$([ -e "$TMPDIR_ROOT/out_nondir.img" ] && echo 1 || echo 0)"

# Failed repack under --overwrite-backup leaves original backup intact and passing rollback_boot.sh
OVERWRITE_FAIL_DIR="$TMPDIR_ROOT/backup_overwrite_fail"
cp -R "$BACKUP_DIR" "$OVERWRITE_FAIL_DIR"
ORIG_OW_STAT=$(python3 -c 'import os,sys; print([(os.stat(p).st_ino, os.stat(p).st_mtime_ns) for p in sys.argv[1:]])' \
  "$OVERWRITE_FAIL_DIR/stock_boot.img" "$OVERWRITE_FAIL_DIR/stock_boot.sha256" "$OVERWRITE_FAIL_DIR/rollback_manifest.json")
ORIG_OW_FILES=$(ls -A "$OVERWRITE_FAIL_DIR" | sort)
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_CORRUPT_REPACK_KERNEL=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$ALT_STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$OVERWRITE_FAIL_DIR" --out "$TMPDIR_ROOT/out_overwrite_fail.img" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" --python-bin "$MOCK_BIN/mock_corrupt_python" --overwrite-backup 2>&1)
RC=$?
AFTER_OW_STAT=$(python3 -c 'import os,sys; print([(os.stat(p).st_ino, os.stat(p).st_mtime_ns) for p in sys.argv[1:]])' \
  "$OVERWRITE_FAIL_DIR/stock_boot.img" "$OVERWRITE_FAIL_DIR/stock_boot.sha256" "$OVERWRITE_FAIL_DIR/rollback_manifest.json")
AFTER_OW_FILES=$(ls -A "$OVERWRITE_FAIL_DIR" | sort)
assert_eq "swap_boot_kernel --overwrite-backup failed repack exits 1" "1" "$RC"
assert_contains "swap_boot_kernel --overwrite-backup failed repack reports kernel mismatch" "$OUT" "kernel SHA-256 mismatch"
assert_eq "swap_boot_kernel --overwrite-backup failed repack leaves original backup untouched" "$ORIG_OW_STAT" "$AFTER_OW_STAT"
assert_eq "swap_boot_kernel --overwrite-backup failed repack leaves no temp files in backup dir" "$ORIG_OW_FILES" "$AFTER_OW_FILES"
assert_eq "swap_boot_kernel --overwrite-backup failed repack creates no output image" "0" "$([ -e "$TMPDIR_ROOT/out_overwrite_fail.img" ] && echo 1 || echo 0)"
OUT_RB=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" --backup-dir "$OVERWRITE_FAIL_DIR")
RC_RB=$?
assert_eq "rollback_boot still passes after failed --overwrite-backup repack" "0" "$RC_RB"
assert_contains "rollback_boot status READY after failed --overwrite-backup repack" "$OUT_RB" '"status":"READY"'

# Fresh --backup-dir that fails repack allows an identical retry without --overwrite-backup and passes rollback_boot.sh
RETRY_BAK_DIR="$TMPDIR_ROOT/backup_fresh_retry"
RETRY_OUT_IMG="$TMPDIR_ROOT/tier1-boot-retry.img"
OUT=$(DECK_LAB_KERNEL_TIER1=1 MOCK_CORRUPT_REPACK_KERNEL=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$RETRY_BAK_DIR" --out "$RETRY_OUT_IMG" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" --python-bin "$MOCK_BIN/mock_corrupt_python" 2>&1)
RC=$?
assert_eq "swap_boot_kernel fresh backup dir failed repack exits 1" "1" "$RC"
assert_eq "swap_boot_kernel fresh backup dir not created on failed repack" "0" "$([ -e "$RETRY_BAK_DIR" ] && echo 1 || echo 0)"
assert_eq "swap_boot_kernel fresh backup dir creates no output on failed repack" "0" "$([ -e "$RETRY_OUT_IMG" ] && echo 1 || echo 0)"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$RETRY_BAK_DIR" --out "$RETRY_OUT_IMG" \
  --magiskboot "$MOCK_BIN/mock_magiskboot")
RC=$?
assert_eq "swap_boot_kernel identical retry without --overwrite-backup exits 0" "0" "$RC"
assert_contains "swap_boot_kernel identical retry status PASS" "$OUT" '"status":"PASS"'
assert_eq "swap_boot_kernel identical retry creates output image" "1" "$([ -f "$RETRY_OUT_IMG" ] && echo 1 || echo 0)"
OUT_RB=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" --backup-dir "$RETRY_BAK_DIR")
RC_RB=$?
assert_eq "rollback_boot passes after fresh-dir retry" "0" "$RC_RB"
assert_contains "rollback_boot status READY after fresh-dir retry" "$OUT_RB" '"status":"READY"'

# ==============================================================================
# 5. Symlinked executable resolution & data symlink refusal tests
# ==============================================================================
SYM_BIN_DIR="$TMPDIR_ROOT/sym_bin"
mkdir -p "$SYM_BIN_DIR"
ln -s "$MOCK_BIN/mock_magiskboot" "$SYM_BIN_DIR/magiskboot"
ln -s "$MOCK_BIN/mock_fastboot" "$SYM_BIN_DIR/fastboot"

# Symlinked magiskboot via --magiskboot flag
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$TMPDIR_ROOT/bak_sym_mb_flag" --out "$TMPDIR_ROOT/out_sym_mb_flag.img" \
  --magiskboot "$SYM_BIN_DIR/magiskboot")
RC=$?
assert_eq "swap_boot_kernel accepts symlinked --magiskboot flag" "0" "$RC"
assert_contains "swap_boot_kernel symlinked --magiskboot status PASS" "$OUT" '"status":"PASS"'

# Symlinked magiskboot via PATH
OUT=$(DECK_LAB_KERNEL_TIER1=1 PATH="$SYM_BIN_DIR:$PATH" sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$TMPDIR_ROOT/bak_sym_mb_path" --out "$TMPDIR_ROOT/out_sym_mb_path.img")
RC=$?
assert_eq "swap_boot_kernel accepts symlinked magiskboot on PATH" "0" "$RC"
assert_contains "swap_boot_kernel PATH symlinked magiskboot status PASS" "$OUT" '"status":"PASS"'

# Dangling magiskboot symlink triggers STANDBY_MAGISKBOOT_MISSING (exit 2, or 0 with --allow-standby)
DANGLING_MB="$TMPDIR_ROOT/dangling_magiskboot"
ln -s "$TMPDIR_ROOT/does_not_exist_magiskboot" "$DANGLING_MB"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$TMPDIR_ROOT/bak_dang_mb" \
  --magiskboot "$DANGLING_MB" --dry-run)
RC=$?
assert_eq "swap_boot_kernel dangling magiskboot symlink exits 2" "2" "$RC"
assert_contains "swap_boot_kernel dangling magiskboot symlink reports STANDBY_MAGISKBOOT_MISSING" "$OUT" "STANDBY_MAGISKBOOT_MISSING"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$TMPDIR_ROOT/bak_dang_mb2" \
  --magiskboot "$DANGLING_MB" --dry-run --allow-standby)
RC=$?
assert_eq "swap_boot_kernel dangling magiskboot symlink with --allow-standby exits 0" "0" "$RC"
assert_contains "swap_boot_kernel dangling magiskboot --allow-standby reports STANDBY_MAGISKBOOT_MISSING" "$OUT" "STANDBY_MAGISKBOOT_MISSING"

# Directory-targeting magiskboot symlink triggers STANDBY_MAGISKBOOT_MISSING
DIR_LINK_MB="$TMPDIR_ROOT/dir_link_magiskboot"
ln -s "$SYM_BIN_DIR" "$DIR_LINK_MB"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$TMPDIR_ROOT/bak_dir_mb" \
  --magiskboot "$DIR_LINK_MB" --dry-run)
RC=$?
assert_eq "swap_boot_kernel directory-targeting magiskboot symlink exits 2" "2" "$RC"
assert_contains "swap_boot_kernel directory-targeting magiskboot symlink reports STANDBY_MAGISKBOOT_MISSING" "$OUT" "STANDBY_MAGISKBOOT_MISSING"

# Symlinked fastboot via --fastboot flag
: > "$FASTBOOT_LOG"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" \
  --backup-dir "$BACKUP_DIR" --fastboot "$SYM_BIN_DIR/fastboot" --execute)
RC=$?
assert_eq "rollback_boot accepts symlinked --fastboot flag" "0" "$RC"
assert_contains "rollback_boot symlinked --fastboot status EXECUTED" "$OUT" '"status":"EXECUTED"'
assert_contains "rollback_boot symlinked --fastboot invoked fastboot" "$(cat "$FASTBOOT_LOG")" "fastboot flash boot $BACKUP_DIR/stock_boot.img"

# Symlinked fastboot via PATH
: > "$FASTBOOT_LOG"
OUT=$(DECK_LAB_KERNEL_TIER1=1 PATH="$SYM_BIN_DIR:$PATH" sh "$LAB_DIR/rollback_boot.sh" \
  --backup-dir "$BACKUP_DIR" --execute)
RC=$?
assert_eq "rollback_boot accepts symlinked fastboot on PATH" "0" "$RC"
assert_contains "rollback_boot PATH symlinked fastboot status EXECUTED" "$OUT" '"status":"EXECUTED"'
assert_contains "rollback_boot PATH symlinked fastboot invoked fastboot" "$(cat "$FASTBOOT_LOG")" "fastboot flash boot $BACKUP_DIR/stock_boot.img"

# Dangling fastboot symlink triggers STANDBY_FASTBOOT_MISSING (exit 2, or 0 with --allow-standby)
DANGLING_FB="$TMPDIR_ROOT/dangling_fastboot"
ln -s "$TMPDIR_ROOT/does_not_exist_fastboot" "$DANGLING_FB"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" \
  --backup-dir "$BACKUP_DIR" --fastboot "$DANGLING_FB" --execute)
RC=$?
assert_eq "rollback_boot dangling fastboot symlink exits 2" "2" "$RC"
assert_contains "rollback_boot dangling fastboot symlink reports STANDBY_FASTBOOT_MISSING" "$OUT" "STANDBY_FASTBOOT_MISSING"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" \
  --backup-dir "$BACKUP_DIR" --fastboot "$DANGLING_FB" --execute --allow-standby)
RC=$?
assert_eq "rollback_boot dangling fastboot symlink with --allow-standby exits 0" "0" "$RC"
assert_contains "rollback_boot dangling fastboot --allow-standby reports STANDBY_FASTBOOT_MISSING" "$OUT" "STANDBY_FASTBOOT_MISSING"

# Directory-targeting fastboot symlink triggers STANDBY_FASTBOOT_MISSING
DIR_LINK_FB="$TMPDIR_ROOT/dir_link_fastboot"
ln -s "$SYM_BIN_DIR" "$DIR_LINK_FB"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" \
  --backup-dir "$BACKUP_DIR" --fastboot "$DIR_LINK_FB" --execute)
RC=$?
assert_eq "rollback_boot directory-targeting fastboot symlink exits 2" "2" "$RC"
assert_contains "rollback_boot directory-targeting fastboot symlink reports STANDBY_FASTBOOT_MISSING" "$OUT" "STANDBY_FASTBOOT_MISSING"

# Continued refusal of symlinked data artifacts in both scripts
SYM_BAK_DIR="$TMPDIR_ROOT/sym_backup_dir"
ln -s "$BACKUP_DIR" "$SYM_BAK_DIR"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$SYM_BAK_DIR" \
  --magiskboot "$SYM_BIN_DIR/magiskboot" --dry-run 2>&1)
RC=$?
assert_eq "swap_boot_kernel still refuses symlinked --backup-dir" "1" "$RC"
assert_contains "swap_boot_kernel symlinked --backup-dir error" "$OUT" "refusing symlink"

SYM_STOCK_ART_DIR="$TMPDIR_ROOT/backup_sym_stock_art"
mkdir -p "$SYM_STOCK_ART_DIR"
ln -s "$STOCK_BOOT" "$SYM_STOCK_ART_DIR/stock_boot.img"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$SYM_STOCK_ART_DIR" --out "$TMPDIR_ROOT/out_sym_art.img" \
  --magiskboot "$SYM_BIN_DIR/magiskboot" --overwrite-backup 2>&1)
RC=$?
assert_eq "swap_boot_kernel refuses symlinked stock_boot.img even with --overwrite-backup" "1" "$RC"
assert_contains "swap_boot_kernel symlinked stock_boot.img error" "$OUT" "refusing symlink"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" \
  --backup-dir "$SYM_BAK_DIR" --fastboot "$SYM_BIN_DIR/fastboot" --execute 2>&1)
RC=$?
assert_eq "rollback_boot still refuses symlinked --backup-dir" "1" "$RC"
assert_contains "rollback_boot symlinked --backup-dir error" "$OUT" "refusing symlink"

SYM_RB_ART_DIR="$TMPDIR_ROOT/backup_sym_rb_art"
cp -R "$BACKUP_DIR" "$SYM_RB_ART_DIR"
rm -f "$SYM_RB_ART_DIR/stock_boot.img"
ln -s "$BACKUP_DIR/stock_boot.img" "$SYM_RB_ART_DIR/stock_boot.img"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" \
  --backup-dir "$SYM_RB_ART_DIR" --fastboot "$SYM_BIN_DIR/fastboot" --execute 2>&1)
RC=$?
assert_eq "rollback_boot still refuses symlinked stock_boot.img artifact" "1" "$RC"
assert_contains "rollback_boot symlinked stock_boot.img error" "$OUT" "refusing symlink"

# ==============================================================================
# 6. Directory target rejection & trailing-slash symlink validation tests
# ==============================================================================
# Existing directory --out (without and with trailing slash) must fail closed without creating temp files
OUT_IS_DIR="$TMPDIR_ROOT/out_existing_dir"
OUT_IS_DIR_BAK="$TMPDIR_ROOT/bak_out_existing_dir"
mkdir -p "$OUT_IS_DIR"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$OUT_IS_DIR_BAK" --out "$OUT_IS_DIR" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" 2>&1)
RC=$?
assert_eq "swap_boot_kernel rejects existing directory --out" "1" "$RC"
assert_contains "swap_boot_kernel directory --out error message" "$OUT" "is a directory"
assert_eq "swap_boot_kernel directory --out leaves target directory empty" "" "$(ls -A "$OUT_IS_DIR")"
assert_eq "swap_boot_kernel directory --out does not create backup dir" "0" "$([ -e "$OUT_IS_DIR_BAK" ] && echo 1 || echo 0)"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$OUT_IS_DIR_BAK" --out "$OUT_IS_DIR/" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" 2>&1)
RC=$?
assert_eq "swap_boot_kernel rejects existing directory --out with trailing slash" "1" "$RC"
assert_contains "swap_boot_kernel trailing-slash directory --out error message" "$OUT" "is a directory"
assert_eq "swap_boot_kernel trailing-slash directory --out leaves target directory empty" "" "$(ls -A "$OUT_IS_DIR")"

# Root / and repeated slashes /// are preserved by refuse_symlink and rejected as a directory
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$OUT_IS_DIR_BAK" --out "/" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" 2>&1)
RC=$?
assert_eq "swap_boot_kernel rejects root / as --out directory" "1" "$RC"
assert_contains "swap_boot_kernel root / --out error message" "$OUT" "is a directory"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$OUT_IS_DIR_BAK" --out "///" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" 2>&1)
RC=$?
assert_eq "swap_boot_kernel rejects /// as --out directory" "1" "$RC"
assert_contains "swap_boot_kernel /// --out error message" "$OUT" "is a directory"

# Existing directory backup artifacts must fail closed even under --overwrite-backup
for _art in stock_boot.img stock_boot.sha256 rollback_manifest.json; do
  ART_DIR_BAK="$TMPDIR_ROOT/bak_dir_art_$_art"
  ART_OUT_PARENT="$TMPDIR_ROOT/out_parent_art_$_art"
  mkdir -p "$ART_DIR_BAK/$_art" "$ART_OUT_PARENT"
  OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
    --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
    --backup-dir "$ART_DIR_BAK" --out "$ART_OUT_PARENT/tier1.img" \
    --magiskboot "$MOCK_BIN/mock_magiskboot" --overwrite-backup 2>&1)
  RC=$?
  assert_eq "swap_boot_kernel rejects directory $_art under --overwrite-backup" "1" "$RC"
  assert_contains "swap_boot_kernel directory $_art error message" "$OUT" "is a directory"
  assert_eq "swap_boot_kernel directory $_art leaves artifact directory empty" "" "$(ls -A "$ART_DIR_BAK/$_art")"
  assert_eq "swap_boot_kernel directory $_art leaves output parent empty" "" "$(ls -A "$ART_OUT_PARENT")"
done

# Trailing-slash directory symlinks refused across all three Tier-1 scripts
SYM_KSRC="$TMPDIR_ROOT/sym_ksrc"
SYM_BOUT="$TMPDIR_ROOT/sym_bout"
REAL_BOUT="$TMPDIR_ROOT/real_bout_target"
mkdir -p "$REAL_BOUT"
ln -s "$KSRC" "$SYM_KSRC"
ln -s "$REAL_BOUT" "$SYM_BOUT"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$SYM_KSRC/" --out-dir "$TMPDIR_ROOT/bout_sym_ksrc_slash" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
RC=$?
assert_eq "build_tier1 refuses trailing-slash symlink --kernel-src" "1" "$RC"
assert_contains "build_tier1 trailing-slash symlink --kernel-src error" "$OUT" "refusing symlink"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$SYM_KSRC///" --out-dir "$TMPDIR_ROOT/bout_sym_ksrc_slashes" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
RC=$?
assert_eq "build_tier1 refuses multi-trailing-slash symlink --kernel-src" "1" "$RC"
assert_contains "build_tier1 multi-trailing-slash symlink --kernel-src error" "$OUT" "refusing symlink"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC" --out-dir "$SYM_BOUT/" \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-" 2>&1)
RC=$?
assert_eq "build_tier1 refuses trailing-slash symlink --out-dir" "1" "$RC"
assert_contains "build_tier1 trailing-slash symlink --out-dir error" "$OUT" "refusing symlink"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$SYM_BAK_DIR/" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" --dry-run 2>&1)
RC=$?
assert_eq "swap_boot_kernel refuses trailing-slash symlink --backup-dir" "1" "$RC"
assert_contains "swap_boot_kernel trailing-slash symlink --backup-dir error" "$OUT" "refusing symlink"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$SYM_BAK_DIR///" \
  --magiskboot "$MOCK_BIN/mock_magiskboot" --dry-run 2>&1)
RC=$?
assert_eq "swap_boot_kernel refuses multi-trailing-slash symlink --backup-dir" "1" "$RC"
assert_contains "swap_boot_kernel multi-trailing-slash symlink --backup-dir error" "$OUT" "refusing symlink"

SYM_OUT_DIR="$TMPDIR_ROOT/sym_out_dir"
ln -s "$OUT_IS_DIR" "$SYM_OUT_DIR"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --backup-dir "$TMPDIR_ROOT/bak_sym_out_slash" \
  --out "$SYM_OUT_DIR/" --magiskboot "$MOCK_BIN/mock_magiskboot" 2>&1)
RC=$?
assert_eq "swap_boot_kernel refuses trailing-slash symlink --out" "1" "$RC"
assert_contains "swap_boot_kernel trailing-slash symlink --out error" "$OUT" "refusing symlink"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" \
  --backup-dir "$SYM_BAK_DIR/" 2>&1)
RC=$?
assert_eq "rollback_boot refuses trailing-slash symlink --backup-dir" "1" "$RC"
assert_contains "rollback_boot trailing-slash symlink --backup-dir error" "$OUT" "refusing symlink"

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" \
  --backup-dir "$SYM_BAK_DIR///" 2>&1)
RC=$?
assert_eq "rollback_boot refuses multi-trailing-slash symlink --backup-dir" "1" "$RC"
assert_contains "rollback_boot multi-trailing-slash symlink --backup-dir error" "$OUT" "refusing symlink"

# Normal (non-symlink) directories with trailing slashes still work across all three scripts
NORMAL_BOUT_SLASH="$TMPDIR_ROOT/bout_trailing_slash_ok"
mkdir -p "$NORMAL_BOUT_SLASH"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/build_tier1.sh" \
  --kernel-src "$KSRC/" --out-dir "$NORMAL_BOUT_SLASH/" \
  --module-profile usb-serial \
  --git-bin "$MOCK_BIN/mock_git" --make-bin "$MOCK_BIN/mock_make" \
  --cross-compile "$MOCK_BIN/mock_aarch64-linux-gnu-")
RC=$?
assert_eq "build_tier1 accepts normal directories with trailing slashes" "0" "$RC"
assert_contains "build_tier1 trailing-slash normal dirs status PASS" "$OUT" '"status":"PASS"'

NORMAL_BAK_SLASH="$TMPDIR_ROOT/bak_trailing_slash_ok"
mkdir -p "$NORMAL_BAK_SLASH"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/swap_boot_kernel.sh" \
  --boot "$STOCK_BOOT" --kernel "$VALID_IMG" --dtb "$VALID_DTB" \
  --backup-dir "$NORMAL_BAK_SLASH/" --out "$TMPDIR_ROOT/tier1-trailing-slash.img" \
  --magiskboot "$MOCK_BIN/mock_magiskboot")
RC=$?
assert_eq "swap_boot_kernel accepts normal --backup-dir with trailing slash" "0" "$RC"
assert_contains "swap_boot_kernel trailing-slash normal --backup-dir status PASS" "$OUT" '"status":"PASS"'

OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/rollback_boot.sh" \
  --backup-dir "$NORMAL_BAK_SLASH/")
RC=$?
assert_eq "rollback_boot accepts normal --backup-dir with trailing slash" "0" "$RC"
assert_contains "rollback_boot trailing-slash normal --backup-dir status READY" "$OUT" '"status":"READY"'

# ==============================================================================
# 4. gate3_module_probe.sh tests
# ==============================================================================
G3_DIR="$TMPDIR_ROOT/gate3"
mkdir -p "$G3_DIR/pstore_clean" "$G3_DIR/pstore_dirty"
G3_KO_OK="$TMPDIR_ROOT/bout_ok/build/drivers/usb/serial/ftdi_sio.ko"
G3_KO_BAD="$TMPDIR_ROOT/bout_bad_vermagic/build/drivers/usb/serial/ftdi_sio.ko"
G3_PROC_VER="$G3_DIR/proc_version"
G3_PROC_MODS="$G3_DIR/proc_modules"
G3_KMOD_LOG="$G3_DIR/kmod_calls.log"

printf 'Linux version 3.18.140-lineageos-gf21bb40e154a (builder@deathstar) #1 SMP PREEMPT\n' > "$G3_PROC_VER"
printf 'wlan 4194304 0 - Live 0xffffffbffc000000\n' > "$G3_PROC_MODS"
printf 'Kernel panic - not syncing\n' > "$G3_DIR/pstore_dirty/console-ramoops-0"

cat > "$MOCK_BIN/mock_insmod" <<EOF
#!/bin/sh
printf 'insmod %s\n' "\$1" >> "$G3_KMOD_LOG"
_b=\$(basename -- "\$1")
_m=\$(printf '%s' "\${_b%.ko}" | tr '-' '_')
printf '%s 45056 0 - Live 0xffffffbffc400000\n' "\$_m" >> "$G3_PROC_MODS"
exit 0
EOF

cat > "$MOCK_BIN/mock_rmmod" <<EOF
#!/bin/sh
printf 'rmmod %s\n' "\$1" >> "$G3_KMOD_LOG"
python3 - "$G3_PROC_MODS" "\$1" <<'PYEOF'
import sys
from pathlib import Path
p = Path(sys.argv[1])
target = sys.argv[2].replace("-", "_")
lines = [l for l in p.read_text(encoding="utf-8").splitlines() if not (l.split() and l.split()[0].replace("-", "_") == target)]
p.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
PYEOF
exit 0
EOF
chmod 755 "$MOCK_BIN/mock_insmod" "$MOCK_BIN/mock_rmmod"

# Opt-in disabled -> STANDBY
OUT=$(sh "$LAB_DIR/gate3_module_probe.sh" --ko "$G3_KO_OK")
RC=$?
assert_eq "gate3_module_probe opt-in disabled exits 0" "0" "$RC"
assert_contains "gate3_module_probe opt-in disabled reports STANDBY" "$OUT" "STANDBY_OPT_IN_DISABLED"

# Missing /proc/version -> STANDBY
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/gate3_module_probe.sh" \
  --ko "$G3_KO_OK" --proc-version "$G3_DIR/missing_ver" --proc-modules "$G3_PROC_MODS" --allow-standby)
RC=$?
assert_eq "gate3_module_probe missing /proc/version --allow-standby exits 0" "0" "$RC"
assert_contains "gate3_module_probe missing /proc/version reports STANDBY" "$OUT" "STANDBY_PROC_VERSION_MISSING"

# Missing /proc/modules -> STANDBY
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/gate3_module_probe.sh" \
  --ko "$G3_KO_OK" --proc-version "$G3_PROC_VER" --proc-modules "$G3_DIR/missing_mods")
RC=$?
assert_eq "gate3_module_probe missing /proc/modules exits 2" "2" "$RC"
assert_contains "gate3_module_probe missing /proc/modules reports STANDBY" "$OUT" "STANDBY_PROC_MODULES_MISSING"

# Default dry-run verifies vermagic without invoking insmod/rmmod
: > "$G3_KMOD_LOG"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/gate3_module_probe.sh" \
  --ko "$G3_KO_OK" --proc-version "$G3_PROC_VER" --proc-modules "$G3_PROC_MODS" \
  --pstore-dir "$G3_DIR/pstore_clean" \
  --insmod-bin "$MOCK_BIN/mock_insmod" --rmmod-bin "$MOCK_BIN/mock_rmmod")
RC=$?
assert_eq "gate3_module_probe default dry-run exits 0" "0" "$RC"
assert_contains "gate3_module_probe dry-run status DRY_RUN_PASS" "$OUT" '"status":"DRY_RUN_PASS"'
assert_contains "gate3_module_probe dry-run vermagic_match true" "$OUT" '"vermagic_match":true'
assert_contains "gate3_module_probe dry-run executed false" "$OUT" '"executed":false'
assert_eq "gate3_module_probe dry-run does not invoke insmod/rmmod" "" "$(cat "$G3_KMOD_LOG")"

# Vermagic mismatch rejected
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/gate3_module_probe.sh" \
  --ko "$G3_KO_BAD" --proc-version "$G3_PROC_VER" --proc-modules "$G3_PROC_MODS" \
  --pstore-dir "$G3_DIR/pstore_clean" \
  --insmod-bin "$MOCK_BIN/mock_insmod" --rmmod-bin "$MOCK_BIN/mock_rmmod" --execute)
RC=$?
assert_eq "gate3_module_probe vermagic mismatch exits 1" "1" "$RC"
assert_contains "gate3_module_probe vermagic mismatch status FAIL" "$OUT" '"status":"FAIL"'
assert_contains "gate3_module_probe vermagic mismatch reason VERMAGIC_MISMATCH" "$OUT" '"reason":"VERMAGIC_MISMATCH"'
assert_eq "gate3_module_probe vermagic mismatch does not invoke insmod/rmmod" "" "$(cat "$G3_KMOD_LOG")"

# Dirty pstore rejected
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/gate3_module_probe.sh" \
  --ko "$G3_KO_OK" --proc-version "$G3_PROC_VER" --proc-modules "$G3_PROC_MODS" \
  --pstore-dir "$G3_DIR/pstore_dirty")
RC=$?
assert_eq "gate3_module_probe dirty pstore exits 1" "1" "$RC"
assert_contains "gate3_module_probe dirty pstore reason PSTORE_CRASH_ARTIFACTS" "$OUT" '"reason":"PSTORE_CRASH_ARTIFACTS"'

# Missing insmod binary in --execute mode -> STANDBY
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/gate3_module_probe.sh" \
  --ko "$G3_KO_OK" --proc-version "$G3_PROC_VER" --proc-modules "$G3_PROC_MODS" \
  --pstore-dir "$G3_DIR/pstore_clean" \
  --insmod-bin "$G3_DIR/no_insmod" --rmmod-bin "$MOCK_BIN/mock_rmmod" --execute)
RC=$?
assert_eq "gate3_module_probe missing insmod exits 2" "2" "$RC"
assert_contains "gate3_module_probe missing insmod reports STANDBY" "$OUT" "STANDBY_KMOD_BIN_MISSING"

# Mocked --execute insmod/rmmod cycle passes cleanly
: > "$G3_KMOD_LOG"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/gate3_module_probe.sh" \
  --ko "$G3_KO_OK" --proc-version "$G3_PROC_VER" --proc-modules "$G3_PROC_MODS" \
  --pstore-dir "$G3_DIR/pstore_clean" \
  --insmod-bin "$MOCK_BIN/mock_insmod" --rmmod-bin "$MOCK_BIN/mock_rmmod" --execute)
RC=$?
assert_eq "gate3_module_probe --execute exits 0" "0" "$RC"
assert_contains "gate3_module_probe --execute status PASS" "$OUT" '"status":"PASS"'
assert_contains "gate3_module_probe --execute executed true" "$OUT" '"executed":true'
assert_contains "gate3_module_probe --execute loaded_after_insmod true" "$OUT" '"loaded_after_insmod":true'
assert_contains "gate3_module_probe --execute loaded_after_rmmod false" "$OUT" '"loaded_after_rmmod":false'
assert_contains "gate3_module_probe --execute invoked insmod" "$(cat "$G3_KMOD_LOG")" "insmod $G3_KO_OK"
assert_contains "gate3_module_probe --execute invoked rmmod" "$(cat "$G3_KMOD_LOG")" "rmmod ftdi_sio"

# Symlinked --ko refused
G3_SYM_KO="$G3_DIR/sym_ftdi.ko"
ln -s "$G3_KO_OK" "$G3_SYM_KO"
OUT=$(DECK_LAB_KERNEL_TIER1=1 sh "$LAB_DIR/gate3_module_probe.sh" \
  --ko "$G3_SYM_KO" --proc-version "$G3_PROC_VER" --proc-modules "$G3_PROC_MODS" 2>&1)
RC=$?
assert_eq "gate3_module_probe refuses symlinked --ko" "1" "$RC"
assert_contains "gate3_module_probe symlinked --ko error" "$OUT" "refusing symlink"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
