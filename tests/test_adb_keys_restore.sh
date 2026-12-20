#!/bin/sh
# POSIX shell unit tests for boot/restore-adb-keys.sh and boot/patch-boot-adb-keys.sh.
# Zero external dependencies; runnable with `sh tests/test_adb_keys_restore.sh`.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/adb_keys_restore_test.XXXXXX") || {
  printf 'FAIL: could not create temp dir\n' >&2
  exit 1
}
trap 'rm -rf "$TMPDIR_ROOT"' EXIT INT TERM

CURRENT_UID=$(id -u)
ORIG_PATH="$PATH"

assert_pass() {
  _name="$1"
  shift
  if "$@"; then
    PASS=$((PASS + 1))
    printf 'PASS: %s\n' "$_name"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (expected pass, got failure: %s)\n' "$_name" "${TRUST_ERR:-<none>}" >&2
  fi
}

assert_fail() {
  _name="$1"
  shift
  if "$@"; then
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (expected rejection, but passed)\n' "$_name" >&2
  else
    PASS=$((PASS + 1))
    printf 'PASS: %s (rejected: %s)\n' "$_name" "${TRUST_ERR:-<none>}"
  fi
}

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

# --- Source boot/restore-adb-keys.sh with LIB_ONLY=1 ---
LIB_ONLY=1
# shellcheck source=../boot/restore-adb-keys.sh
. "$REPO_ROOT/boot/restore-adb-keys.sh"

# Setup mock binaries (chown, chcon, restorecon) to record calls without needing root/SELinux
MOCK_BIN="$TMPDIR_ROOT/mock_bin"
MOCK_LOG="$TMPDIR_ROOT/mock_calls.log"
mkdir -p "$MOCK_BIN"
: > "$MOCK_LOG"

cat > "$MOCK_BIN/chown" <<EOF
#!/bin/sh
printf 'chown %s\n' "\$*" >> "$MOCK_LOG"
exit 0
EOF

cat > "$MOCK_BIN/chcon" <<EOF
#!/bin/sh
printf 'chcon %s\n' "\$*" >> "$MOCK_LOG"
exit 0
EOF

cat > "$MOCK_BIN/restorecon" <<EOF
#!/bin/sh
printf 'restorecon %s\n' "\$*" >> "$MOCK_LOG"
exit 0
EOF

chmod 755 "$MOCK_BIN/chown" "$MOCK_BIN/chcon" "$MOCK_BIN/restorecon"
PATH="$MOCK_BIN:$ORIG_PATH"

# Setup valid source payload
SRC_DIR="$TMPDIR_ROOT/overlay_sbin"
mkdir -p "$SRC_DIR"
chmod 750 "$SRC_DIR"
SRC_KEYS="$SRC_DIR/deck_adb_keys"
KEY1="QAAAAB3NzaC1yc2EAAAADAQABAAABAQTestKeyOne+slash/eq== operator@i9-host"
KEY2="QAAAAB3NzaC1yc2EAAAADAQABAAABAQTestKeyTwo+slash/eq== backup@workstation"
printf '# operator keys\n%s\r\n\n%s\n%s\n' "$KEY1" "$KEY2" "$KEY1" > "$SRC_KEYS"
chmod 600 "$SRC_KEYS"

# --- Test 1: Restore missing /data/misc/adb and /data/misc/adb/adb_keys ---
DATA_MISC_1="$TMPDIR_ROOT/case1/misc"
mkdir -p "$DATA_MISC_1"
chmod 771 "$DATA_MISC_1"
ADB_DIR_1="$DATA_MISC_1/adb"
ADB_DST_1="$ADB_DIR_1/adb_keys"
: > "$MOCK_LOG"

assert_pass "restore missing /data/misc/adb and adb_keys succeeds" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_1" "$ADB_DST_1" "$CURRENT_UID" "$CURRENT_UID"

assert_eq "created /data/misc/adb has mode 750" "750" "$(get_mode "$ADB_DIR_1")"
assert_eq "restored adb_keys has mode 640" "640" "$(get_mode "$ADB_DST_1")"

# Check no leftover sibling temp files
LEFTOVER=$(ls -A "$ADB_DIR_1" | tr '\n' ' ')
assert_eq "no leftover temporary files in adb dir" "adb_keys " "$LEFTOVER"

# Check exact deduplicated content (KEY1 once, KEY2 once, no comments/CR)
EXPECTED_1=$(printf '%s\n%s' "$KEY1" "$KEY2")
ACTUAL_1=$(cat "$ADB_DST_1")
assert_eq "restored adb_keys has deduplicated keys without CR or comments" "$EXPECTED_1" "$ACTUAL_1"

# Check ownership and SELinux helper invocations
CALLS_1=$(cat "$MOCK_LOG")
assert_contains "chown 1000:2000 invoked on created /data/misc/adb" "$CALLS_1" "chown 1000:2000 $ADB_DIR_1"
assert_contains "chown 0:2000 invoked on temp adb_keys before atomic mv" "$CALLS_1" "chown 0:2000 $ADB_DIR_1/.adb_keys.tmp."
assert_contains "chcon u:object_r:adb_keys_file:s0 invoked on adb_keys" "$CALLS_1" "chcon u:object_r:adb_keys_file:s0 $ADB_DST_1"
assert_contains "restorecon invoked on adb_keys" "$CALLS_1" "restorecon $ADB_DST_1"

# --- Test 2: Idempotency on already populated adb_keys (inode unchanged, no duplication) ---
INODE_BEFORE=$(stat -c '%i' "$ADB_DST_1" 2>/dev/null || stat -f '%i' "$ADB_DST_1")
: > "$MOCK_LOG"

assert_pass "re-running restore on populated adb_keys succeeds" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_1" "$ADB_DST_1" "$CURRENT_UID" "$CURRENT_UID"

INODE_AFTER=$(stat -c '%i' "$ADB_DST_1" 2>/dev/null || stat -f '%i' "$ADB_DST_1")
assert_eq "idempotent re-run skips file rewrite (inode unchanged)" "$INODE_BEFORE" "$INODE_AFTER"
assert_eq "idempotent re-run preserves exact content without duplication" "$EXPECTED_1" "$(cat "$ADB_DST_1")"

# --- Test 3: Key merging preserves extra existing operator keys ---
DATA_MISC_3="$TMPDIR_ROOT/case3/misc"
ADB_DIR_3="$DATA_MISC_3/adb"
ADB_DST_3="$ADB_DIR_3/adb_keys"
mkdir -p "$ADB_DIR_3"
chmod 750 "$ADB_DIR_3"
EXTRA_KEY="QAAAAB3NzaC1yc2EAAAADAQABAAABAQExistingExtraKey== existing@laptop"
# Intentionally omit trailing newline on existing file and include KEY1 already
printf '%s\n%s' "$EXTRA_KEY" "$KEY1" > "$ADB_DST_3"
chmod 640 "$ADB_DST_3"

assert_pass "merging missing baked keys into existing adb_keys succeeds" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_3" "$ADB_DST_3" "$CURRENT_UID" "$CURRENT_UID"

EXPECTED_3=$(printf '%s\n%s\n%s' "$EXTRA_KEY" "$KEY1" "$KEY2")
assert_eq "merged adb_keys preserves extra key and appends only missing baked key" "$EXPECTED_3" "$(cat "$ADB_DST_3")"
assert_eq "merged adb_keys has mode 640" "640" "$(get_mode "$ADB_DST_3")"

# --- Test 4: Restore empty existing adb_keys atomically ---
DATA_MISC_4="$TMPDIR_ROOT/case4/misc"
ADB_DIR_4="$DATA_MISC_4/adb"
ADB_DST_4="$ADB_DIR_4/adb_keys"
mkdir -p "$ADB_DIR_4"
chmod 750 "$ADB_DIR_4"
: > "$ADB_DST_4"
chmod 640 "$ADB_DST_4"

assert_pass "restoring empty existing adb_keys succeeds" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_4" "$ADB_DST_4" "$CURRENT_UID" "$CURRENT_UID"
assert_eq "empty adb_keys populated with baked keys" "$EXPECTED_1" "$(cat "$ADB_DST_4")"

# --- Test 5: Symlink refusal (fail-closed, zero target modification) ---
# 5a. Source payload is a symlink
SYM_SRC="$SRC_DIR/sym_keys"
ln -s "$SRC_KEYS" "$SYM_SRC"
DATA_MISC_5A="$TMPDIR_ROOT/case5a/misc"
mkdir -p "$DATA_MISC_5A"
assert_fail "symlinked source payload is refused" \
  restore_adb_keys "$SYM_SRC" "$DATA_MISC_5A/adb" "$DATA_MISC_5A/adb/adb_keys" "$CURRENT_UID" "$CURRENT_UID"
assert_contains "symlink source error mentions symlink" "$TRUST_ERR" "symlink"
assert_eq "target dir not created when source is symlink" "0" "$([ -e "$DATA_MISC_5A/adb" ] && printf 1 || printf 0)"

# 5b. Source parent directory is a symlink
SYM_SRC_DIR="$TMPDIR_ROOT/sym_overlay_sbin"
ln -s "$SRC_DIR" "$SYM_SRC_DIR"
assert_fail "source inside symlinked parent directory is refused" \
  restore_adb_keys "$SYM_SRC_DIR/deck_adb_keys" "$DATA_MISC_5A/adb" "$DATA_MISC_5A/adb/adb_keys" "$CURRENT_UID" "$CURRENT_UID"
assert_contains "symlink source parent error mentions symlink" "$TRUST_ERR" "symlink"

# 5c. /data/misc/adb is a symlink
DATA_MISC_5C="$TMPDIR_ROOT/case5c/misc"
REAL_VICTIM_DIR="$TMPDIR_ROOT/case5c/victim_dir"
mkdir -p "$DATA_MISC_5C" "$REAL_VICTIM_DIR"
chmod 750 "$REAL_VICTIM_DIR"
ln -s "$REAL_VICTIM_DIR" "$DATA_MISC_5C/adb"
assert_fail "symlinked /data/misc/adb is refused" \
  restore_adb_keys "$SRC_KEYS" "$DATA_MISC_5C/adb" "$DATA_MISC_5C/adb/adb_keys" "$CURRENT_UID" "$CURRENT_UID"
assert_contains "symlink adb dir error mentions symlink" "$TRUST_ERR" "symlink"
assert_eq "victim dir untouched when /data/misc/adb is symlink" "0" "$([ -e "$REAL_VICTIM_DIR/adb_keys" ] && printf 1 || printf 0)"

# 5d. /data/misc/adb/adb_keys is a symlink to another file
DATA_MISC_5D="$TMPDIR_ROOT/case5d/misc"
ADB_DIR_5D="$DATA_MISC_5D/adb"
VICTIM_FILE="$TMPDIR_ROOT/case5d/victim.txt"
mkdir -p "$ADB_DIR_5D"
chmod 750 "$ADB_DIR_5D"
printf 'DO_NOT_TOUCH\n' > "$VICTIM_FILE"
chmod 640 "$VICTIM_FILE"
ln -s "$VICTIM_FILE" "$ADB_DIR_5D/adb_keys"
assert_fail "symlinked /data/misc/adb/adb_keys is refused" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_5D" "$ADB_DIR_5D/adb_keys" "$CURRENT_UID" "$CURRENT_UID"
assert_contains "symlink adb_keys error mentions symlink" "$TRUST_ERR" "symlink"
assert_eq "victim file untouched when adb_keys is symlink" "DO_NOT_TOUCH" "$(cat "$VICTIM_FILE")"

# 5e. /data/misc/adb/adb_keys is a dangling symlink
rm -f "$ADB_DIR_5D/adb_keys"
ln -s "$TMPDIR_ROOT/case5d/nonexistent_victim" "$ADB_DIR_5D/adb_keys"
assert_fail "dangling symlink /data/misc/adb/adb_keys is refused" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_5D" "$ADB_DIR_5D/adb_keys" "$CURRENT_UID" "$CURRENT_UID"
assert_eq "dangling symlink target not created" "0" "$([ -e "$TMPDIR_ROOT/case5d/nonexistent_victim" ] && printf 1 || printf 0)"

# --- Test 6: Permission, ownership, and stat trust checks ---
# 6a. Group/world-writable source file refused
WW_SRC="$SRC_DIR/ww_keys"
printf '%s\n' "$KEY1" > "$WW_SRC"
chmod 664 "$WW_SRC"
assert_fail "group-writable source payload is refused" \
  restore_adb_keys "$WW_SRC" "$DATA_MISC_5A/adb" "$DATA_MISC_5A/adb/adb_keys" "$CURRENT_UID" "$CURRENT_UID"
chmod 600 "$WW_SRC"

# 6b. Empty/comment-only source file refused
EMPTY_SRC="$SRC_DIR/empty_keys"
printf '# only comments\n\n' > "$EMPTY_SRC"
chmod 600 "$EMPTY_SRC"
assert_fail "empty/comment-only source payload is refused" \
  restore_adb_keys "$EMPTY_SRC" "$DATA_MISC_5A/adb" "$DATA_MISC_5A/adb/adb_keys" "$CURRENT_UID" "$CURRENT_UID"

# 6c. Mock stat returning untrusted Android shell uid 2000 -> refused
MOCK_STAT_BIN="$TMPDIR_ROOT/mock_stat_bin"
mkdir -p "$MOCK_STAT_BIN"
cat > "$MOCK_STAT_BIN/stat" <<'EOF'
#!/bin/sh
if [ "$1" = "-c" ] && [ "$2" = "%u" ]; then printf '2000\n'; exit 0; fi
if [ "$1" = "-c" ] && [ "$2" = "%a" ]; then printf '640\n'; exit 0; fi
exit 1
EOF
chmod 755 "$MOCK_STAT_BIN/stat"
PATH="$MOCK_STAT_BIN:$MOCK_BIN:$ORIG_PATH"
assert_fail "untrusted uid 2000 on source/target is refused" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_1" "$ADB_DST_1"

# 6d. Failing stat -> fail-closed
cat > "$MOCK_STAT_BIN/stat" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$MOCK_STAT_BIN/stat"
assert_fail "failing stat is refused (fail-closed)" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_1" "$ADB_DST_1"

PATH="$MOCK_BIN:$ORIG_PATH"

# --- Test 7: Direct execution exits 0 on failure so boot is never blocked ---
DIRECT_ERR=$(ADB_KEYS_SRC="$SYM_SRC" ADB_KEYS_DIR="$DATA_MISC_5A/adb" ADB_KEYS_DST="$DATA_MISC_5A/adb/adb_keys" \
  sh "$REPO_ROOT/boot/restore-adb-keys.sh" 2>&1)
DIRECT_RC=$?
assert_eq "direct execution exits 0 even on symlink refusal" "0" "$DIRECT_RC"
assert_contains "direct execution logs refusal reason to stderr" "$DIRECT_ERR" "REFUSED ADB key restore"

# --- Test 8: Host packaging script boot/patch-boot-adb-keys.sh with mock magiskboot ---
PKG_DIR="$TMPDIR_ROOT/pkg_test"
FAKE_MAGISK_DIR="$PKG_DIR/magisk_tools"
mkdir -p "$FAKE_MAGISK_DIR"

# Mock magiskboot that records cpio entries into a text manifest
cat > "$FAKE_MAGISK_DIR/magiskboot" <<'EOF'
#!/bin/sh
set -eu
cmd="$1"
shift
case "$cmd" in
  unpack)
    img="$1"
    if [ -f "$img" ]; then
      cp "$img" ramdisk.cpio
    else
      : > ramdisk.cpio
    fi
    ;;
  cpio)
    cpio_file="$1"
    shift
    for op in "$@"; do
      set -- $op
      action="$1"
      case "$action" in
        mkdir)
          printf 'DIR %s %s\n' "$2" "$3" >> "$cpio_file"
          ;;
        add)
          [ -f "$4" ] || { printf 'mock magiskboot: missing src %s\n' "$4" >&2; exit 1; }
          printf 'FILE %s %s\n' "$2" "$3" >> "$cpio_file"
          ;;
        exists)
          grep -q " $2\$" "$cpio_file"
          ;;
        *)
          printf 'mock magiskboot: unknown cpio op %s\n' "$op" >&2
          exit 1
          ;;
      esac
    done
    ;;
  repack)
    out_img="$2"
    cp ramdisk.cpio "$out_img"
    ;;
  *)
    printf 'mock magiskboot: unknown cmd %s\n' "$cmd" >&2
    exit 1
    ;;
esac
EOF
chmod 755 "$FAKE_MAGISK_DIR/magiskboot"

# Mock Magisk boot_patch.sh that simulates adding magisk32/magisk64/stub.xz
cat > "$FAKE_MAGISK_DIR/boot_patch.sh" <<'EOF'
#!/bin/sh
set -eu
cat > new-boot.img <<'MANIFEST'
DIR 0750 overlay.d
DIR 0750 overlay.d/sbin
FILE 0644 overlay.d/sbin/magisk32.xz
FILE 0644 overlay.d/sbin/magisk64.xz
FILE 0644 overlay.d/sbin/stub.xz
MANIFEST
EOF
chmod 755 "$FAKE_MAGISK_DIR/boot_patch.sh"

STOCK_BOOT="$PKG_DIR/stock-boot.img"
printf 'STOCK_BOOT_IMAGE\n' > "$STOCK_BOOT"
PUB_KEY_FILE="$PKG_DIR/operator_adbkey.pub"
printf '%s\n' "$KEY1" > "$PUB_KEY_FILE"
OUT_BOOT="$PKG_DIR/patched-boot.img"

assert_pass "patch-boot-adb-keys.sh succeeds on stock boot.img with --magisk-dir" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$STOCK_BOOT" \
    --keys "$PUB_KEY_FILE" \
    --magisk-dir "$FAKE_MAGISK_DIR" \
    --out "$OUT_BOOT"

MANIFEST_OUT=$(cat "$OUT_BOOT")
assert_contains "patched boot.img contains overlay.d/init.deck_adb.rc" "$MANIFEST_OUT" "FILE 0644 overlay.d/init.deck_adb.rc"
assert_contains "patched boot.img contains overlay.d/sbin/restore-adb-keys.sh" "$MANIFEST_OUT" "FILE 0750 overlay.d/sbin/restore-adb-keys.sh"
assert_contains "patched boot.img contains overlay.d/sbin/deck_adb_keys" "$MANIFEST_OUT" "FILE 0600 overlay.d/sbin/deck_adb_keys"
assert_contains "patched boot.img preserves overlay.d/sbin/magisk64.xz" "$MANIFEST_OUT" "FILE 0644 overlay.d/sbin/magisk64.xz"
assert_contains "patched boot.img preserves overlay.d/sbin/magisk32.xz" "$MANIFEST_OUT" "FILE 0644 overlay.d/sbin/magisk32.xz"
assert_contains "patched boot.img preserves overlay.d/sbin/stub.xz" "$MANIFEST_OUT" "FILE 0644 overlay.d/sbin/stub.xz"

# Reject private key material
PRIV_KEY_FILE="$PKG_DIR/adbkey"
printf '%s\n%s\n%s\n' '-----BEGIN PRIVATE KEY-----' 'SECRET' '-----END PRIVATE KEY-----' > "$PRIV_KEY_FILE"
assert_fail "patch-boot-adb-keys.sh rejects private key material" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$STOCK_BOOT" \
    --keys "$PRIV_KEY_FILE" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$PKG_DIR/should-not-exist.img"

# Reject symlinked keys file
SYM_PUB_KEY="$PKG_DIR/sym_adbkey.pub"
ln -s "$PUB_KEY_FILE" "$SYM_PUB_KEY"
assert_fail "patch-boot-adb-keys.sh rejects symlinked keys file" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$STOCK_BOOT" \
    --keys "$SYM_PUB_KEY" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$PKG_DIR/should-not-exist2.img"

PATH="$ORIG_PATH"

# --- Test 10: Mode-matrix regression tests for boot/restore-adb-keys.sh ---
ADB_MODE_MOCK_BIN="$TMPDIR_ROOT/adb_mode_mock_bin"
mkdir -p "$ADB_MODE_MOCK_BIN"
cat > "$ADB_MODE_MOCK_BIN/stat" <<'EOF'
#!/bin/sh
if [ "$1" = "-c" ] && [ "$2" = "%u" ]; then
  printf '%s\n' "${MOCK_STAT_UID:-0}"
  exit 0
fi
if [ "$1" = "-c" ] && [ "$2" = "%a" ]; then
  if [ "${3:-}" = "${MOCK_STAT_TARGET:-}" ]; then
    printf '%s\n' "${MOCK_STAT_MODE:-}"
  else
    printf '%s\n' "${MOCK_STAT_DEFAULT_MODE:-0700}"
  fi
  exit 0
fi
exit 1
EOF
chmod 755 "$ADB_MODE_MOCK_BIN/stat"

ADB_MODE_DIR="$TMPDIR_ROOT/adb_mode_matrix"
mkdir -p "$ADB_MODE_DIR"
chmod 700 "$ADB_MODE_DIR"
ADB_MODE_SRC="$ADB_MODE_DIR/deck_adb_keys"
ADB_MODE_DST="$ADB_MODE_DIR/adb_keys"
printf '%s\n' "$KEY1" > "$ADB_MODE_SRC"
printf '%s\n' "$KEY1" > "$ADB_MODE_DST"
chmod 600 "$ADB_MODE_SRC" "$ADB_MODE_DST"

PATH="$ADB_MODE_MOCK_BIN:$ORIG_PATH"
MOCK_STAT_UID="0"
MOCK_STAT_DEFAULT_MODE="0700"
export MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE

for _m in 0755 0750 0700 0644 0640 0600 2755; do
  MOCK_STAT_MODE="$_m"
  export MOCK_STAT_MODE

  MOCK_STAT_TARGET="$ADB_MODE_DIR"
  export MOCK_STAT_TARGET
  assert_pass "restore-adb-keys.sh verify_trusted_dir accepts safe mode $_m" \
    verify_trusted_dir "$ADB_MODE_DIR" 0

  MOCK_STAT_TARGET="$ADB_MODE_SRC"
  export MOCK_STAT_TARGET
  assert_pass "restore-adb-keys.sh verify_trusted_source accepts safe mode $_m" \
    verify_trusted_source "$ADB_MODE_SRC" 0

  MOCK_STAT_TARGET="$ADB_MODE_DST"
  export MOCK_STAT_TARGET
  assert_pass "restore-adb-keys.sh verify_trusted_adb_keys_target accepts safe mode $_m" \
    verify_trusted_adb_keys_target "$ADB_MODE_DST" "0 1000"
done

for _m in 0777 0776 0775 0770 0720 0664 0602 0020 0002; do
  MOCK_STAT_MODE="$_m"
  export MOCK_STAT_MODE

  MOCK_STAT_TARGET="$ADB_MODE_DIR"
  export MOCK_STAT_TARGET
  assert_fail "restore-adb-keys.sh verify_trusted_dir rejects unsafe mode $_m" \
    verify_trusted_dir "$ADB_MODE_DIR" 0

  MOCK_STAT_TARGET="$ADB_MODE_SRC"
  export MOCK_STAT_TARGET
  assert_fail "restore-adb-keys.sh verify_trusted_source rejects unsafe mode $_m" \
    verify_trusted_source "$ADB_MODE_SRC" 0

  MOCK_STAT_TARGET="$ADB_MODE_DST"
  export MOCK_STAT_TARGET
  assert_fail "restore-adb-keys.sh verify_trusted_adb_keys_target rejects unsafe mode $_m" \
    verify_trusted_adb_keys_target "$ADB_MODE_DST" "0 1000"
done

for _bad in "" "0888" "rwxr-xr-x"; do
  MOCK_STAT_MODE="$_bad"
  export MOCK_STAT_MODE
  MOCK_STAT_TARGET="$ADB_MODE_DIR"
  export MOCK_STAT_TARGET
  assert_fail "restore-adb-keys.sh verify_trusted_dir fails closed on invalid stat mode '$_bad'" \
    verify_trusted_dir "$ADB_MODE_DIR" 0
done

unset MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE MOCK_STAT_MODE MOCK_STAT_TARGET
PATH="$ORIG_PATH"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
