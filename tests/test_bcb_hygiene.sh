#!/bin/sh
# POSIX shell unit tests for boot/bcb_hygiene.sh and boot/99-deck.sh BCB integration.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/bcb_hygiene_test.XXXXXX") || {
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
    printf 'FAIL: %s (expected pass, got failure: BCB_ERR=%s TRUST_ERR=%s)\n' \
      "$_name" "${BCB_ERR:-<none>}" "${TRUST_ERR:-<none>}" >&2
  fi
}

assert_fail() {
  _name="$1"
  shift
  if "$@"; then
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (expected failure, but passed)\n' "$_name" >&2
  else
    PASS=$((PASS + 1))
    printf 'PASS: %s (rejected: %s)\n' "$_name" "${BCB_ERR:-${TRUST_ERR:-<none>}}"
  fi
}

assert_eq() {
  _name="$1"
  _actual="$2"
  _expected="$3"
  if [ "$_actual" = "$_expected" ]; then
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
      printf 'FAIL: %s (expected to contain "%s", got "%s")\n' "$_name" "$_needle" "$_haystack" >&2
      ;;
  esac
}

assert_file_contains() {
  _name="$1"
  _file="$2"
  _needle="$3"
  if grep -F -q -- "$_needle" "$_file" 2>/dev/null; then
    PASS=$((PASS + 1))
    printf 'PASS: %s\n' "$_name"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (file %s missing "%s")\n' "$_name" "$_file" "$_needle" >&2
  fi
}

# Helper: build a synthetic misc partition fixture (size default 8192 bytes)
# Args: <path> <command_string> <total_bytes> [<extra_body_at_64>]
make_misc_fixture() {
  _out="$1"
  _cmd="$2"
  _total="${3:-8192}"
  _extra="${4:-}"

  dd if=/dev/zero of="$_out" bs=1 count="$_total" 2>/dev/null
  if [ -n "$_cmd" ]; then
    printf '%s' "$_cmd" | dd of="$_out" bs=1 conv=notrunc 2>/dev/null
  fi
  if [ -n "$_extra" ]; then
    printf '%s' "$_extra" | dd of="$_out" bs=1 seek=64 conv=notrunc 2>/dev/null
  fi
  # Write deterministic sentinel bytes starting at offset 2048 (if partition > 2048)
  if [ "$_total" -gt 2048 ]; then
    printf 'SENTINEL_OFFSET_2048_DO_NOT_TOUCH_1234567890' | dd of="$_out" bs=1 seek=2048 conv=notrunc 2>/dev/null
  fi
  if [ "$_total" -gt 4096 ]; then
    printf 'SENTINEL_OFFSET_4096_TAIL_MARKER' | dd of="$_out" bs=1 seek=4096 conv=notrunc 2>/dev/null
  fi
}

hash_tail_from_2048() {
  _f="$1"
  dd if="$_f" bs=2048 skip=1 2>/dev/null | sha256sum | awk '{print $1}'
}

# Setup mock bin directory for getprop
MOCK_BIN="$TMPDIR_ROOT/mock_bin"
mkdir -p "$MOCK_BIN"
cat > "$MOCK_BIN/getprop" <<'EOF'
#!/bin/sh
if [ "$1" = "sys.boot_completed" ]; then
  printf '1\n'
  exit 0
fi
exit 0
EOF
chmod 755 "$MOCK_BIN/getprop"
PATH="$MOCK_BIN:$ORIG_PATH"

# Source boot/bcb_hygiene.sh in library-only mode
BCB_HYGIENE_LIB_ONLY=1
BCB_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh"
# shellcheck source=../boot/bcb_hygiene.sh
. "$REPO_ROOT/boot/bcb_hygiene.sh"

assert_eq "default BCB_EXPECTED_UID is 0" "$BCB_EXPECTED_UID" "0"
assert_eq "default BCB_MISC_EXPECTED_UIDS is '0 1000'" "$BCB_MISC_EXPECTED_UIDS" "0 1000"

# Shared trusted log + kmsg files for tests
LOG_DIR_TEST="$TMPDIR_ROOT/logs"
mkdir -p "$LOG_DIR_TEST"
chmod 700 "$LOG_DIR_TEST"
TEST_LOG="$LOG_DIR_TEST/deck.log"
TEST_KMSG="$LOG_DIR_TEST/kmsg.log"
: > "$TEST_LOG"
: > "$TEST_KMSG"
chmod 600 "$TEST_LOG" "$TEST_KMSG"

reset_env() {
  _case="$1"
  CASE_DIR="$TMPDIR_ROOT/$_case"
  mkdir -p "$CASE_DIR/by-name" "$CASE_DIR/backup"
  chmod 700 "$CASE_DIR" "$CASE_DIR/by-name" "$CASE_DIR/backup"
  : > "$TEST_LOG"
  : > "$TEST_KMSG"
  BCB_MISC_LINK="$CASE_DIR/by-name/misc"
  BCB_MISC_ALT_LINK="$CASE_DIR/by-name/misc-alt-absent"
  BCB_BACKUP_DIR="$CASE_DIR/backup"
  BCB_LOG_FILE="$TEST_LOG"
  BCB_KMSG_PATH="$TEST_KMSG"
  BCB_EXPECTED_UID="$CURRENT_UID"
  BCB_MISC_EXPECTED_UIDS="$CURRENT_UID"
  BCB_MIN_PART_BYTES=2048
  BCB_MAX_PART_BYTES=8388608
  BCB_BOOT_TIMEOUT_SECS=2
  BCB_BOOT_POLL_SECS=0
  BCB_ALLOW_REGULAR_FILE_FOR_TEST=1
}

# ============================================================================
# 1. Clean BCB (all zeros): no-op, zero writes, logs CLEAN
# ============================================================================
reset_env "case_clean"
make_misc_fixture "$CASE_DIR/misc.img" "" 8192
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
BEFORE_FULL=$(sha256_file "$CASE_DIR/misc.img")

assert_pass "clean BCB returns 0" bcb_hygiene_run
AFTER_FULL=$(sha256_file "$CASE_DIR/misc.img")
assert_eq "clean BCB makes zero writes to misc" "$AFTER_FULL" "$BEFORE_FULL"
assert_eq "clean BCB creates no backup file" "$(ls -A "$BCB_BACKUP_DIR" | wc -l | tr -d ' ')" "0"
assert_file_contains "clean BCB logged to boot log" "$TEST_LOG" "CLEAN:"
assert_file_contains "clean BCB logged to kmsg" "$TEST_KMSG" "CLEAN:"

# ============================================================================
# 2. Stale boot-recovery: backup, surgical 2048B zero, preserve >=2048, hashes
# ============================================================================
reset_env "case_boot_recovery"
make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 8192 "recovery\n--update_package=/cache/magisk.zip"
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
BEFORE_HDR=$(dd if="$CASE_DIR/misc.img" bs=2048 count=1 2>/dev/null | sha256sum | awk '{print $1}')
BEFORE_TAIL=$(hash_tail_from_2048 "$CASE_DIR/misc.img")

assert_pass "stale boot-recovery clears cleanly" bcb_hygiene_run
AFTER_HDR=$(dd if="$CASE_DIR/misc.img" bs=2048 count=1 2>/dev/null | sha256sum | awk '{print $1}')
AFTER_TAIL=$(hash_tail_from_2048 "$CASE_DIR/misc.img")
AFTER_SIZE=$(get_file_size "$CASE_DIR/misc.img")

assert_eq "boot-recovery first 2048 bytes are zeroed" "$AFTER_HDR" "$BCB_ZERO2048_SHA256"
assert_eq "boot-recovery preserves bytes at offset >= 2048" "$AFTER_TAIL" "$BEFORE_TAIL"
assert_eq "boot-recovery preserves total partition size" "$AFTER_SIZE" "8192"
assert_eq "boot-recovery backup matches pre-clear header SHA-256" "$(sha256_file "$BCB_LAST_BACKUP_PATH")" "$BEFORE_HDR"
assert_eq "boot-recovery backup is exactly 2048 bytes" "$(get_file_size "$BCB_LAST_BACKUP_PATH")" "2048"
assert_file_contains "boot-recovery logs before_sha256 to boot log" "$TEST_LOG" "before_sha256=$BEFORE_HDR"
assert_file_contains "boot-recovery logs after_sha256 to boot log" "$TEST_LOG" "after_sha256=$BCB_ZERO2048_SHA256"
assert_file_contains "boot-recovery logs hashes to kmsg" "$TEST_KMSG" "after_sha256=$BCB_ZERO2048_SHA256"

# ============================================================================
# 3. Stale bootonce-bootloader: surgical clear + preservation + backup
# ============================================================================
reset_env "case_bootonce"
make_misc_fixture "$CASE_DIR/misc.img" "bootonce-bootloader" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
BEFORE_HDR=$(dd if="$CASE_DIR/misc.img" bs=2048 count=1 2>/dev/null | sha256sum | awk '{print $1}')
BEFORE_TAIL=$(hash_tail_from_2048 "$CASE_DIR/misc.img")

assert_pass "stale bootonce-bootloader clears cleanly" bcb_hygiene_run
AFTER_HDR=$(dd if="$CASE_DIR/misc.img" bs=2048 count=1 2>/dev/null | sha256sum | awk '{print $1}')
AFTER_TAIL=$(hash_tail_from_2048 "$CASE_DIR/misc.img")

assert_eq "bootonce-bootloader first 2048 bytes are zeroed" "$AFTER_HDR" "$BCB_ZERO2048_SHA256"
assert_eq "bootonce-bootloader preserves bytes at offset >= 2048" "$AFTER_TAIL" "$BEFORE_TAIL"
assert_eq "bootonce-bootloader backup matches original header" "$(sha256_file "$BCB_LAST_BACKUP_PATH")" "$BEFORE_HDR"
assert_file_contains "bootonce-bootloader logs command" "$TEST_LOG" "command=bootonce-bootloader"

# ============================================================================
# 4. Unknown commands fail closed with zero writes
# ============================================================================
for _bad_cmd in "boot-fastboot" "boot-recovery-extra" "efitest"; do
  reset_env "case_unknown_${_bad_cmd}"
  make_misc_fixture "$CASE_DIR/misc.img" "$_bad_cmd" 4096
  ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
  BEFORE_FULL=$(sha256_file "$CASE_DIR/misc.img")

  assert_fail "unknown command '$_bad_cmd' is refused" bcb_hygiene_run
  AFTER_FULL=$(sha256_file "$CASE_DIR/misc.img")
  assert_eq "unknown command '$_bad_cmd' makes zero writes" "$AFTER_FULL" "$BEFORE_FULL"
  assert_eq "unknown command '$_bad_cmd' creates no backup" "$(ls -A "$BCB_BACKUP_DIR" | wc -l | tr -d ' ')" "0"
done

# Leading NUL followed by non-zero byte inside command[32] -> refused, zero writes
reset_env "case_leading_nul"
make_misc_fixture "$CASE_DIR/misc.img" "" 4096
printf 'X' | dd of="$CASE_DIR/misc.img" bs=1 seek=5 conv=notrunc 2>/dev/null
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
BEFORE_FULL=$(sha256_file "$CASE_DIR/misc.img")
assert_fail "leading-NUL with non-zero bytes in command[32] is refused" bcb_hygiene_run
assert_eq "leading-NUL non-zero makes zero writes" "$(sha256_file "$CASE_DIR/misc.img")" "$BEFORE_FULL"

# ============================================================================
# 5. Empty read / short read (unreliable block read) fails closed
# ============================================================================
reset_env "case_empty_read"
make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
BEFORE_FULL=$(sha256_file "$CASE_DIR/misc.img")

EMPTY_DD_BIN="$TMPDIR_ROOT/empty_dd_bin"
mkdir -p "$EMPTY_DD_BIN"
cat > "$EMPTY_DD_BIN/dd" <<'EOF'
#!/bin/sh
# Simulate adb/block read returning 0 bytes
for _arg in "$@"; do
  case "$_arg" in
    of=*) : > "${_arg#of=}" ;;
  esac
done
exit 0
EOF
chmod 755 "$EMPTY_DD_BIN/dd"
PATH="$EMPTY_DD_BIN:$MOCK_BIN:$ORIG_PATH"

assert_fail "empty block read (0 bytes) fails closed" bcb_hygiene_run
assert_contains "empty read error mentions short or empty" "$BCB_ERR" "short or empty"
PATH="$MOCK_BIN:$ORIG_PATH"
assert_eq "empty read makes zero writes" "$(sha256_file "$CASE_DIR/misc.img")" "$BEFORE_FULL"

# Short read (512 bytes instead of 2048)
cat > "$EMPTY_DD_BIN/dd" <<'EOF'
#!/bin/sh
for _arg in "$@"; do
  case "$_arg" in
    of=*) /bin/dd if=/dev/zero of="${_arg#of=}" bs=512 count=1 2>/dev/null || /usr/bin/dd if=/dev/zero of="${_arg#of=}" bs=512 count=1 2>/dev/null ;;
  esac
done
exit 0
EOF
chmod 755 "$EMPTY_DD_BIN/dd"
PATH="$EMPTY_DD_BIN:$MOCK_BIN:$ORIG_PATH"
assert_fail "short block read (512 bytes) fails closed" bcb_hygiene_run
PATH="$MOCK_BIN:$ORIG_PATH"
assert_eq "short read makes zero writes" "$(sha256_file "$CASE_DIR/misc.img")" "$BEFORE_FULL"

# ============================================================================
# 6. Device validation: missing symlink, non-block device, uid mismatch,
#    disagreeing by-name paths, too small / oversized partition
# ============================================================================
reset_env "case_missing_symlink"
assert_fail "missing by-name/misc symlink fails closed" bcb_hygiene_run
assert_contains "missing symlink error explains reason" "$BCB_ERR" "missing or not a symlink"

reset_env "case_non_block_default"
make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
BCB_ALLOW_REGULAR_FILE_FOR_TEST=0
assert_fail "regular file target rejected when block device required (default)" bcb_hygiene_run
assert_contains "non-block error mentions block device" "$BCB_ERR" "not a block device"

if [ "$CURRENT_UID" != "0" ]; then
  reset_env "case_uid_mismatch"
  make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096
  ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
  BCB_EXPECTED_UID=0
  BCB_MISC_EXPECTED_UIDS="0"
  assert_fail "non-root misc target rejected under explicit uid 0 allowlist" bcb_hygiene_run
  assert_contains "uid mismatch error mentions expected 0" "$BCB_ERR" "expected 0"
fi

# ============================================================================
# 6b. Decoupled misc UID allowlist (BCB_MISC_EXPECTED_UIDS) vs backup dir UID
# ============================================================================
assert_pass "bcb_uid_in_list accepts 0 in '0 1000'" bcb_uid_in_list "0" "0 1000"
assert_pass "bcb_uid_in_list accepts 1000 in '0 1000'" bcb_uid_in_list "1000" "0 1000"
assert_fail "bcb_uid_in_list rejects unlisted uid 2000" bcb_uid_in_list "2000" "0 1000"
assert_fail "bcb_uid_in_list rejects empty allowlist" bcb_uid_in_list "0" ""
assert_fail "bcb_uid_in_list rejects whitespace-only allowlist" bcb_uid_in_list "0" "   "
assert_fail "bcb_uid_in_list rejects non-numeric allowlist" bcb_uid_in_list "0" "root"
assert_fail "bcb_uid_in_list rejects mixed non-numeric allowlist" bcb_uid_in_list "0" "0 root"
assert_fail "bcb_uid_in_list rejects glob character in allowlist" bcb_uid_in_list "0" "0 *"

REAL_STAT=$(PATH="$ORIG_PATH" command -v stat)

make_uid_stat_shim() {
  _shim_dir="$1"
  _misc_path="$2"
  _misc_uid="$3"
  _backup_path="$4"
  _backup_uid="$5"
  mkdir -p "$_shim_dir"
  cat > "$_shim_dir/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  case "\$3" in
    "$_misc_path") printf '%s\n' "$_misc_uid"; exit 0 ;;
    "$_backup_path"|"$_backup_path"/*|"$LOG_DIR_TEST"|"$TEST_LOG") printf '%s\n' "$_backup_uid"; exit 0 ;;
  esac
fi
if [ "\$1" = "-f" ] && [ "\$2" = "%u" ]; then
  case "\$3" in
    "$_misc_path") printf '%s\n' "$_misc_uid"; exit 0 ;;
    "$_backup_path"|"$_backup_path"/*|"$LOG_DIR_TEST"|"$TEST_LOG") printf '%s\n' "$_backup_uid"; exit 0 ;;
  esac
fi
exec "$REAL_STAT" "\$@"
EOF
  chmod 755 "$_shim_dir/stat"
}

# uid 1000 misc target with uid 0 backup directory succeeds under defaults
reset_env "case_misc_uid1000_backup_uid0"
make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
BEFORE_TAIL=$(hash_tail_from_2048 "$CASE_DIR/misc.img")
make_uid_stat_shim "$CASE_DIR/stat_bin" "$CASE_DIR/misc.img" "1000" "$BCB_BACKUP_DIR" "0"
BCB_EXPECTED_UID=0
BCB_MISC_EXPECTED_UIDS="0 1000"
PATH="$CASE_DIR/stat_bin:$MOCK_BIN:$ORIG_PATH"
assert_pass "uid 1000 misc target with uid 0 backup dir clears under default allowlist" bcb_hygiene_run
PATH="$MOCK_BIN:$ORIG_PATH"
AFTER_HDR=$(dd if="$CASE_DIR/misc.img" bs=2048 count=1 2>/dev/null | sha256sum | awk '{print $1}')
assert_eq "uid 1000 misc target first 2048 bytes are zeroed" "$AFTER_HDR" "$BCB_ZERO2048_SHA256"
assert_eq "uid 1000 misc target preserves tail bytes" "$(hash_tail_from_2048 "$CASE_DIR/misc.img")" "$BEFORE_TAIL"

# Unlisted misc UID (2000) fails closed with zero writes
reset_env "case_misc_uid_unlisted"
make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
BEFORE_FULL=$(sha256_file "$CASE_DIR/misc.img")
make_uid_stat_shim "$CASE_DIR/stat_bin" "$CASE_DIR/misc.img" "2000" "$BCB_BACKUP_DIR" "0"
BCB_EXPECTED_UID=0
BCB_MISC_EXPECTED_UIDS="0 1000"
PATH="$CASE_DIR/stat_bin:$MOCK_BIN:$ORIG_PATH"
assert_fail "unlisted misc uid 2000 fails closed" bcb_hygiene_run
assert_contains "unlisted misc uid error mentions expected 0 1000" "$BCB_ERR" "expected 0 1000"
PATH="$MOCK_BIN:$ORIG_PATH"
assert_eq "unlisted misc uid makes zero writes" "$(sha256_file "$CASE_DIR/misc.img")" "$BEFORE_FULL"
assert_eq "unlisted misc uid creates no backup" "$(ls -A "$BCB_BACKUP_DIR" | wc -l | tr -d ' ')" "0"

# Empty, whitespace-only, and non-numeric allowlists fail closed with zero writes
for _bad_label_list in "empty:" "spaces:   " "non_numeric:root" "mixed:0 root"; do
  _bad_label="${_bad_label_list%%:*}"
  _bad_list="${_bad_label_list#*:}"
  reset_env "case_misc_allowlist_${_bad_label}"
  make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096
  ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
  BEFORE_FULL=$(sha256_file "$CASE_DIR/misc.img")
  BCB_MISC_EXPECTED_UIDS="$_bad_list"
  assert_fail "allowlist '${_bad_label}' fails closed" bcb_hygiene_run
  assert_eq "allowlist '${_bad_label}' makes zero writes" "$(sha256_file "$CASE_DIR/misc.img")" "$BEFORE_FULL"
  assert_eq "allowlist '${_bad_label}' creates no backup" "$(ls -A "$BCB_BACKUP_DIR" | wc -l | tr -d ' ')" "0"
done

# uid 1000 backup directory is still rejected under strict BCB_EXPECTED_UID=0
reset_env "case_backup_uid1000_rejected"
make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
BEFORE_FULL=$(sha256_file "$CASE_DIR/misc.img")
make_uid_stat_shim "$CASE_DIR/stat_bin" "$CASE_DIR/misc.img" "1000" "$BCB_BACKUP_DIR" "1000"
BCB_EXPECTED_UID=0
BCB_MISC_EXPECTED_UIDS="0 1000"
PATH="$CASE_DIR/stat_bin:$MOCK_BIN:$ORIG_PATH"
assert_fail "uid 1000 backup directory is rejected despite misc allowlist" bcb_hygiene_run
assert_contains "uid 1000 backup dir rejection mentions untrusted backup directory" "$BCB_ERR" "untrusted backup directory"
assert_contains "uid 1000 backup dir rejection mentions expected 0" "$BCB_ERR" "expected 0"
PATH="$MOCK_BIN:$ORIG_PATH"
assert_eq "uid 1000 backup dir rejection makes zero writes to misc" "$(sha256_file "$CASE_DIR/misc.img")" "$BEFORE_FULL"

reset_env "case_disagreeing_byname"
make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096
make_misc_fixture "$CASE_DIR/other.img" "boot-recovery" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
BCB_MISC_ALT_LINK="$CASE_DIR/by-name/alt_misc"
ln -s "$CASE_DIR/other.img" "$BCB_MISC_ALT_LINK"
assert_fail "disagreeing by-name misc paths fail closed" bcb_hygiene_run
assert_contains "disagreeing by-name error mentions disagree" "$BCB_ERR" "disagree"

reset_env "case_too_small"
make_misc_fixture "$CASE_DIR/small.img" "boot-recovery" 1024
ln -s "$CASE_DIR/small.img" "$BCB_MISC_LINK"
assert_fail "partition smaller than 2048 bytes is rejected" bcb_hygiene_run
assert_contains "small partition error mentions too small" "$BCB_ERR" "too small"

reset_env "case_oversized"
make_misc_fixture "$CASE_DIR/boot.img" "boot-recovery" 16384
ln -s "$CASE_DIR/boot.img" "$BCB_MISC_LINK"
BCB_MAX_PART_BYTES=8192
BEFORE_FULL=$(sha256_file "$CASE_DIR/boot.img")
assert_fail "oversized partition (simulating boot/system/userdata) is rejected" bcb_hygiene_run
assert_contains "oversized error mentions too large" "$BCB_ERR" "too large"
assert_eq "oversized partition receives zero writes" "$(sha256_file "$CASE_DIR/boot.img")" "$BEFORE_FULL"

# ============================================================================
# 7. Backup directory trust checks (symlinked / group/world writable)
# ============================================================================
reset_env "case_sym_backup_dir"
make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
ln -s "$CASE_DIR/backup" "$CASE_DIR/sym_backup"
BCB_BACKUP_DIR="$CASE_DIR/sym_backup"
BEFORE_FULL=$(sha256_file "$CASE_DIR/misc.img")
assert_fail "symlinked backup directory fails closed" bcb_hygiene_run
assert_eq "symlinked backup dir makes zero writes to misc" "$(sha256_file "$CASE_DIR/misc.img")" "$BEFORE_FULL"

reset_env "case_ww_backup_dir"
make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
chmod 777 "$BCB_BACKUP_DIR"
BEFORE_FULL=$(sha256_file "$CASE_DIR/misc.img")
assert_fail "world-writable backup directory fails closed" bcb_hygiene_run
chmod 700 "$BCB_BACKUP_DIR"
assert_eq "world-writable backup dir makes zero writes to misc" "$(sha256_file "$CASE_DIR/misc.img")" "$BEFORE_FULL"

# ============================================================================
# 8. Boot completion gate (delayed transition vs timeout)
# ============================================================================
reset_env "case_boot_gate_transition"
make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
COUNT_FILE="$CASE_DIR/boot_count"
printf '0\n' > "$COUNT_FILE"
GATE_BIN="$CASE_DIR/gate_bin"
mkdir -p "$GATE_BIN"
cat > "$GATE_BIN/getprop" <<EOF
#!/bin/sh
c=\$(cat "$COUNT_FILE")
c=\$((c + 1))
printf '%s\n' "\$c" > "$COUNT_FILE"
if [ "\$c" -ge 3 ]; then
  printf '1\n'
else
  printf '0\n'
fi
EOF
chmod 755 "$GATE_BIN/getprop"
PATH="$GATE_BIN:$ORIG_PATH"
BCB_BOOT_TIMEOUT_SECS=5
BCB_BOOT_POLL_SECS=0
assert_pass "boot gate succeeds once sys.boot_completed transitions to 1" bcb_hygiene_run
PATH="$MOCK_BIN:$ORIG_PATH"

reset_env "case_boot_gate_timeout"
make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
BEFORE_FULL=$(sha256_file "$CASE_DIR/misc.img")
cat > "$GATE_BIN/getprop" <<'EOF'
#!/bin/sh
printf '0\n'
EOF
chmod 755 "$GATE_BIN/getprop"
PATH="$GATE_BIN:$ORIG_PATH"
BCB_BOOT_TIMEOUT_SECS=2
BCB_BOOT_POLL_SECS=0
assert_fail "boot gate times out and fails closed when sys.boot_completed != 1" bcb_hygiene_run
assert_contains "boot gate timeout mentions sys.boot_completed" "$BCB_ERR" "sys.boot_completed"
PATH="$MOCK_BIN:$ORIG_PATH"
assert_eq "boot gate timeout makes zero writes" "$(sha256_file "$CASE_DIR/misc.img")" "$BEFORE_FULL"

# ============================================================================
# 9. Integration with boot/99-deck.sh run_bcb_hygiene_once
# ============================================================================
reset_env "case_99deck_integration"
make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"

TRUSTED_HELPER_DIR="$CASE_DIR/adb"
mkdir -p "$TRUSTED_HELPER_DIR"
chmod 700 "$TRUSTED_HELPER_DIR"
cp "$REPO_ROOT/boot/bcb_hygiene.sh" "$TRUSTED_HELPER_DIR/bcb_hygiene.sh"
chmod 700 "$TRUSTED_HELPER_DIR/bcb_hygiene.sh"

# Untrusted symlinked helper is refused by 99-deck.sh
ln -s "$TRUSTED_HELPER_DIR/bcb_hygiene.sh" "$TRUSTED_HELPER_DIR/sym_helper.sh"
BCB_HELPER="$TRUSTED_HELPER_DIR/sym_helper.sh"
BCB_SHELL="/bin/sh"
assert_fail "99-deck.sh run_bcb_hygiene_once refuses symlinked helper" run_bcb_hygiene_once

# Trusted helper executes end-to-end when invoked by 99-deck.sh
BCB_HELPER="$TRUSTED_HELPER_DIR/bcb_hygiene.sh"
export BCB_MISC_LINK BCB_MISC_ALT_LINK BCB_BACKUP_DIR BCB_LOG_FILE BCB_KMSG_PATH
export BCB_EXPECTED_UID BCB_MISC_EXPECTED_UIDS BCB_MIN_PART_BYTES BCB_MAX_PART_BYTES
export BCB_BOOT_TIMEOUT_SECS BCB_BOOT_POLL_SECS BCB_ALLOW_REGULAR_FILE_FOR_TEST
export BCB_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh"
unset BCB_HYGIENE_LIB_ONLY

assert_pass "99-deck.sh run_bcb_hygiene_once runs trusted helper and clears stale BCB" run_bcb_hygiene_once
AFTER_HDR=$(dd if="$CASE_DIR/misc.img" bs=2048 count=1 2>/dev/null | sha256sum | awk '{print $1}')
assert_eq "99-deck.sh end-to-end clears first 2048 bytes" "$AFTER_HDR" "$BCB_ZERO2048_SHA256"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
