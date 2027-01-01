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

# Source boot/bcb_hygiene.sh in library-only mode (without sourcing 99-deck.sh
# under default UID 0 on non-root checkouts) to verify production defaults.
BCB_HYGIENE_LIB_ONLY=1
BCB_BOOT_LIB="/nonexistent/99-deck.sh"
# shellcheck source=../boot/bcb_hygiene.sh
. "$REPO_ROOT/boot/bcb_hygiene.sh"

assert_eq "default BCB_EXPECTED_UID is 0" "$BCB_EXPECTED_UID" "0"
assert_eq "default BCB_MISC_EXPECTED_UIDS is '0 1000'" "$BCB_MISC_EXPECTED_UIDS" "0 1000"

# Source boot/99-deck.sh directly for integration helpers (run_bcb_hygiene_once,
# boot_log, verify_trusted_script) under non-root test runs.
DECK_BOOT_LIB_ONLY=1
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"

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
  BCB_MAX_BACKUPS=10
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
cp "$REPO_ROOT/boot/lib-trust.sh" "$TRUSTED_HELPER_DIR/lib-trust.sh"
chmod 600 "$TRUSTED_HELPER_DIR/lib-trust.sh"
cp "$REPO_ROOT/boot/bcb_hygiene.sh" "$TRUSTED_HELPER_DIR/bcb_hygiene.sh"
chmod 700 "$TRUSTED_HELPER_DIR/bcb_hygiene.sh"

# Untrusted symlinked helper is refused by 99-deck.sh
ln -s "$TRUSTED_HELPER_DIR/bcb_hygiene.sh" "$TRUSTED_HELPER_DIR/sym_helper.sh"
BCB_HELPER="$TRUSTED_HELPER_DIR/sym_helper.sh"
BCB_SHELL="/bin/sh"
assert_fail "99-deck.sh run_bcb_hygiene_once refuses symlinked helper" run_bcb_hygiene_once

# Trusted helper executes end-to-end when invoked by 99-deck.sh
cp "$REPO_ROOT/boot/99-deck.sh" "$TRUSTED_HELPER_DIR/99-deck.sh"
chmod 700 "$TRUSTED_HELPER_DIR/99-deck.sh"
BCB_HELPER="$TRUSTED_HELPER_DIR/bcb_hygiene.sh"
export BCB_MISC_LINK BCB_MISC_ALT_LINK BCB_BACKUP_DIR BCB_LOG_FILE BCB_KMSG_PATH
export BCB_EXPECTED_UID BCB_MISC_EXPECTED_UIDS BCB_MIN_PART_BYTES BCB_MAX_PART_BYTES
export BCB_BOOT_TIMEOUT_SECS BCB_BOOT_POLL_SECS BCB_ALLOW_REGULAR_FILE_FOR_TEST
export BCB_BOOT_LIB="$TRUSTED_HELPER_DIR/99-deck.sh"
unset BCB_HYGIENE_LIB_ONLY

assert_pass "99-deck.sh run_bcb_hygiene_once runs trusted helper and clears stale BCB" run_bcb_hygiene_once
AFTER_HDR=$(dd if="$CASE_DIR/misc.img" bs=2048 count=1 2>/dev/null | sha256sum | awk '{print $1}')
assert_eq "99-deck.sh end-to-end clears first 2048 bytes" "$AFTER_HDR" "$BCB_ZERO2048_SHA256"

# ============================================================================
# 10. Mode-matrix regression tests for boot/bcb_hygiene.sh fallback guards
# ============================================================================
BCB_MODE_MOCK_BIN="$TMPDIR_ROOT/bcb_mode_mock_bin"
mkdir -p "$BCB_MODE_MOCK_BIN"
cat > "$BCB_MODE_MOCK_BIN/stat" <<'EOF'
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
chmod 755 "$BCB_MODE_MOCK_BIN/stat"

BCB_MODE_DIR="$TMPDIR_ROOT/bcb_mode_matrix"
mkdir -p "$BCB_MODE_DIR"
chmod 700 "$BCB_MODE_DIR"
BCB_MODE_LOG="$BCB_MODE_DIR/bcb.log"
printf 'bcb\n' > "$BCB_MODE_LOG"
chmod 600 "$BCB_MODE_LOG"

(
  unset -f verify_trusted_dir verify_trusted_log verify_trusted_script get_uid get_mode 2>/dev/null || true
  PATH="$BCB_MODE_MOCK_BIN:$ORIG_PATH"
  MOCK_STAT_UID="0"
  MOCK_STAT_DEFAULT_MODE="0700"
  export PATH MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE

  BCB_BOOT_LIB="/nonexistent/99-deck.sh"
  BCB_HYGIENE_LIB_ONLY=1
  # shellcheck source=../boot/bcb_hygiene.sh
  . "$REPO_ROOT/boot/bcb_hygiene.sh"

  # Confirm fallback definitions are active (99-deck.sh was not sourced)
  if command -v verify_trusted_script >/dev/null 2>&1; then
    exit 19
  fi

  for _m in 0755 0750 0700 0644 0640 0600 2755; do
    MOCK_STAT_MODE="$_m"
    export MOCK_STAT_MODE

    MOCK_STAT_TARGET="$BCB_MODE_DIR"
    export MOCK_STAT_TARGET
    verify_trusted_dir "$BCB_MODE_DIR" 0 || exit 21

    MOCK_STAT_TARGET="$BCB_MODE_LOG"
    export MOCK_STAT_TARGET
    verify_trusted_log "$BCB_MODE_LOG" 0 || exit 22
  done

  for _m in 0777 0776 0775 0770 0720 0664 0602 0020 0002; do
    MOCK_STAT_MODE="$_m"
    export MOCK_STAT_MODE

    MOCK_STAT_TARGET="$BCB_MODE_DIR"
    export MOCK_STAT_TARGET
    if verify_trusted_dir "$BCB_MODE_DIR" 0; then exit 31; fi

    MOCK_STAT_TARGET="$BCB_MODE_LOG"
    export MOCK_STAT_TARGET
    if verify_trusted_log "$BCB_MODE_LOG" 0; then exit 32; fi
  done

  for _bad in "" "0888" "rwxr-xr-x"; do
    MOCK_STAT_MODE="$_bad"
    export MOCK_STAT_MODE
    MOCK_STAT_TARGET="$BCB_MODE_DIR"
    export MOCK_STAT_TARGET
    if verify_trusted_dir "$BCB_MODE_DIR" 0; then exit 41; fi
  done

  exit 0
)
BCB_MODE_RC=$?
assert_eq "boot/bcb_hygiene.sh fallback verify_trusted_dir and verify_trusted_log pass full mode matrix" "$BCB_MODE_RC" "0"

# ============================================================================
# 11. Single-line /dev/kmsg deduplication when BCB_LOG_FILE is empty
# ============================================================================
reset_env "case_kmsg_dedup_same"
make_misc_fixture "$CASE_DIR/misc.img" "" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
mkdir -p "$CASE_DIR/chroot/root/deck/logs"
chmod 700 "$CASE_DIR/chroot" "$CASE_DIR/chroot/root" "$CASE_DIR/chroot/root/deck" "$CASE_DIR/chroot/root/deck/logs"
_saved_ch="${CH:-}"
_saved_deck_dir="${DECK_DIR:-}"
_saved_log_dir="${LOG_DIR:-}"
_saved_host_log="${HOST_LOG:-}"
_saved_kmsg="${KMSG:-}"
_saved_deck_uid="${DECK_EXPECTED_UID:-}"
CH="$CASE_DIR/chroot"
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
: > "$HOST_LOG"
chmod 600 "$HOST_LOG"
KMSG="$TEST_KMSG"
DECK_EXPECTED_UID="$CURRENT_UID"
BCB_LOG_FILE=""
BCB_KMSG_PATH="$TEST_KMSG"

assert_pass "clean BCB succeeds with empty BCB_LOG_FILE (production boot_log path)" bcb_hygiene_run
assert_eq "single [BCB] line in kmsg when KMSG equals BCB_KMSG_PATH" "$(grep -c '\[BCB\]' "$TEST_KMSG")" "1"
assert_file_contains "boot_log still writes [BCB] line to HOST_LOG" "$HOST_LOG" "[BCB] CLEAN:"

# Different KMSG vs BCB_KMSG_PATH keeps direct BCB_KMSG_PATH write
reset_env "case_kmsg_dedup_diff"
make_misc_fixture "$CASE_DIR/misc.img" "" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
KMSG_BOOT="$CASE_DIR/kmsg_boot.log"
KMSG_BCB="$CASE_DIR/kmsg_bcb.log"
: > "$KMSG_BOOT"
: > "$KMSG_BCB"
chmod 600 "$KMSG_BOOT" "$KMSG_BCB"
KMSG="$KMSG_BOOT"
BCB_LOG_FILE=""
BCB_KMSG_PATH="$KMSG_BCB"

assert_pass "clean BCB succeeds when KMSG differs from BCB_KMSG_PATH" bcb_hygiene_run
assert_eq "boot_log writes [BCB] line to KMSG" "$(grep -c '\[BCB\]' "$KMSG_BOOT")" "1"
assert_eq "bcb_log also writes [BCB] line to distinct BCB_KMSG_PATH" "$(grep -c '\[BCB\]' "$KMSG_BCB")" "1"

# Standalone without boot_log preserves direct BCB_KMSG_PATH logging
KMSG_STANDALONE="$CASE_DIR/kmsg_standalone.log"
: > "$KMSG_STANDALONE"
chmod 600 "$KMSG_STANDALONE"
(
  unset -f boot_log kmsg_log 2>/dev/null || true
  BCB_BOOT_LIB="/nonexistent/99-deck.sh"
  BCB_HYGIENE_LIB_ONLY=1
  # shellcheck source=../boot/bcb_hygiene.sh
  . "$REPO_ROOT/boot/bcb_hygiene.sh"
  BCB_LOG_FILE=""
  BCB_KMSG_PATH="$KMSG_STANDALONE"
  BCB_ALLOW_REGULAR_FILE_FOR_TEST=1
  bcb_log "STANDALONE_DIRECT_KMSG" 2>/dev/null
)
assert_eq "standalone bcb_log without boot_log writes directly to BCB_KMSG_PATH" "$(grep -c '\[BCB\] STANDALONE_DIRECT_KMSG' "$KMSG_STANDALONE")" "1"

CH="$_saved_ch"
DECK_DIR="$_saved_deck_dir"
LOG_DIR="$_saved_log_dir"
HOST_LOG="$_saved_host_log"
KMSG="$_saved_kmsg"
DECK_EXPECTED_UID="$_saved_deck_uid"

# ============================================================================
# 12. Preserved stderr fallback from run_bcb_hygiene_once
# ============================================================================
reset_env "case_stderr_preserved"
assert_pass "boot/99-deck.sh launches run_bcb_hygiene_once without discarding stderr" \
  grep -F -q 'run_bcb_hygiene_once >/dev/null </dev/null &' "$REPO_ROOT/boot/99-deck.sh"
assert_fail "boot/99-deck.sh does not redirect run_bcb_hygiene_once stderr to /dev/null" \
  grep -F -q 'run_bcb_hygiene_once >/dev/null 2>&1' "$REPO_ROOT/boot/99-deck.sh"

STDERR_OUT="$CASE_DIR/run_bcb.stderr"
(
  CH="$CASE_DIR/missing_chroot"
  DECK_DIR="$CH/root/deck"
  LOG_DIR="$DECK_DIR/logs"
  HOST_LOG="$LOG_DIR/deck.log"
  DECK_EXPECTED_UID="$CURRENT_UID"
  KMSG="$CASE_DIR/kmsg_stderr.log"
  : > "$KMSG"
  BCB_HELPER="$CASE_DIR/missing_helper.sh"
  BCB_EXPECTED_UID="$CURRENT_UID"
  run_bcb_hygiene_once >/dev/null </dev/null 2>"$STDERR_OUT" &
  wait $!
)
assert_file_contains "run_bcb_hygiene_once preserves stderr fallback when HOST_LOG is unavailable" \
  "$STDERR_OUT" "[BOOT] REFUSED bcb_hygiene.sh:"

# ============================================================================
# 13. Zero leftover files after backup size or SHA-256 failures
# ============================================================================
reset_env "case_backup_size_fail"
dd if=/dev/zero of="$CASE_DIR/short_hdr.bin" bs=512 count=1 2>/dev/null
SHORT_SHA=$(sha256_file "$CASE_DIR/short_hdr.bin")
assert_fail "backup_bcb_header rejects truncated 512-byte header" \
  backup_bcb_header "$CASE_DIR/short_hdr.bin" "$SHORT_SHA" "$BCB_BACKUP_DIR" "$CURRENT_UID"
assert_contains "truncated backup error mentions size mismatch" "$BCB_ERR" "size mismatch"
assert_eq "truncated backup leaves zero files in backup dir" "$(ls -A "$BCB_BACKUP_DIR" | wc -l | tr -d ' ')" "0"

reset_env "case_backup_sha_fail"
dd if=/dev/zero of="$CASE_DIR/full_hdr.bin" bs=2048 count=1 2>/dev/null
BAD_SHA="0000000000000000000000000000000000000000000000000000000000000000"
assert_fail "backup_bcb_header rejects SHA-256 mismatch" \
  backup_bcb_header "$CASE_DIR/full_hdr.bin" "$BAD_SHA" "$BCB_BACKUP_DIR" "$CURRENT_UID"
assert_contains "mismatched backup error mentions SHA-256 mismatch" "$BCB_ERR" "SHA-256 mismatch"
assert_eq "mismatched backup leaves zero files in backup dir" "$(ls -A "$BCB_BACKUP_DIR" | wc -l | tr -d ' ')" "0"

# ============================================================================
# 14. BCB_MAX_BACKUPS pruning across repeated clears + symlink safety + opt-out
# ============================================================================
reset_env "case_backup_pruning"
DATE_SEQ_FILE="$CASE_DIR/date_seq"
printf '0\n' > "$DATE_SEQ_FILE"
DATE_MOCK_BIN="$CASE_DIR/date_bin"
mkdir -p "$DATE_MOCK_BIN"
cat > "$DATE_MOCK_BIN/date" <<EOF
#!/bin/sh
n=\$(cat "$DATE_SEQ_FILE")
n=\$((n + 1))
printf '%s\n' "\$n" > "$DATE_SEQ_FILE"
printf '20260101T0000%02dZ\n' "\$n"
EOF
chmod 755 "$DATE_MOCK_BIN/date"

OUTSIDE_TARGET="$CASE_DIR/outside_target.txt"
printf 'keep-me\n' > "$OUTSIDE_TARGET"
SYMLINK_BAK="$BCB_BACKUP_DIR/bcb-header-20250101T000001Z-symlink00000.bin"
ln -s "$OUTSIDE_TARGET" "$SYMLINK_BAK"

PATH="$DATE_MOCK_BIN:$MOCK_BIN:$ORIG_PATH"
BCB_MAX_BACKUPS=3
_i=1
while [ "$_i" -le 5 ]; do
  make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096 "iter_${_i}"
  ln -sf "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
  assert_pass "pruning clear iteration $_i succeeds" bcb_hygiene_run
  _i=$((_i + 1))
done

_reg_count=0
for _bf in "$BCB_BACKUP_DIR"/bcb-header-*.bin; do
  [ -f "$_bf" ] && [ ! -L "$_bf" ] || continue
  _reg_count=$((_reg_count + 1))
done
assert_eq "BCB_MAX_BACKUPS=3 caps regular backups at 3" "$_reg_count" "3"
assert_pass "latest backup is retained after pruning" test -f "$BCB_LAST_BACKUP_PATH"
assert_eq "latest backup has mode 600" "$(get_mode "$BCB_LAST_BACKUP_PATH")" "600"
assert_pass "oldest regular backup 01Z was pruned" sh -c 'test ! -e "$1"/bcb-header-20260101T000001Z-*.bin' _ "$BCB_BACKUP_DIR"
assert_pass "second oldest regular backup 02Z was pruned" sh -c 'test ! -e "$1"/bcb-header-20260101T000002Z-*.bin' _ "$BCB_BACKUP_DIR"
assert_pass "symlink inside backup dir was not deleted by pruning" test -L "$SYMLINK_BAK"
assert_eq "symlink target outside backup dir was untouched" "$(cat "$OUTSIDE_TARGET")" "keep-me"

# BCB_MAX_BACKUPS=0 opts out of pruning
BCB_MAX_BACKUPS=0
_i=6
while [ "$_i" -le 7 ]; do
  make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096 "iter_${_i}"
  ln -sf "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
  assert_pass "opt-out clear iteration $_i succeeds" bcb_hygiene_run
  _i=$((_i + 1))
done
_reg_count=0
for _bf in "$BCB_BACKUP_DIR"/bcb-header-*.bin; do
  [ -f "$_bf" ] && [ ! -L "$_bf" ] || continue
  _reg_count=$((_reg_count + 1))
done
assert_eq "BCB_MAX_BACKUPS=0 disables pruning (5 regular backups kept)" "$_reg_count" "5"

# Non-numeric BCB_MAX_BACKUPS falls back to 10
_i=1
while [ "$_i" -le 6 ]; do
  _pad=$(printf '%02d' "$_i")
  dd if=/dev/zero of="$BCB_BACKUP_DIR/bcb-header-20251201T0000${_pad}Z-seed00000000.bin" bs=2048 count=1 2>/dev/null
  chmod 600 "$BCB_BACKUP_DIR/bcb-header-20251201T0000${_pad}Z-seed00000000.bin"
  _i=$((_i + 1))
done
BCB_MAX_BACKUPS="invalid"
make_misc_fixture "$CASE_DIR/misc.img" "boot-recovery" 4096 "iter_8"
ln -sf "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
assert_pass "non-numeric BCB_MAX_BACKUPS clear succeeds" bcb_hygiene_run
_reg_count=0
for _bf in "$BCB_BACKUP_DIR"/bcb-header-*.bin; do
  [ -f "$_bf" ] && [ ! -L "$_bf" ] || continue
  _reg_count=$((_reg_count + 1))
done
assert_eq "non-numeric BCB_MAX_BACKUPS falls back to cap of 10" "$_reg_count" "10"
assert_pass "latest backup retained under non-numeric fallback" test -f "$BCB_LAST_BACKUP_PATH"
PATH="$MOCK_BIN:$ORIG_PATH"

# ============================================================================
# 15. Boot library trust verification before sourcing in boot/bcb_hygiene.sh
# ============================================================================
# 15a. Symlinked BCB_BOOT_LIB is refused (0 payload execution, logged, fallback runs)
reset_env "case_boot_lib_symlink"
make_misc_fixture "$CASE_DIR/misc.img" "" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
EVIL_PAYLOAD="$CASE_DIR/evil_lib.sh"
EVIL_MARKER="$CASE_DIR/evil_symlink_executed"
EVIL_LINK="$CASE_DIR/symlink_99_deck.sh"
cat > "$EVIL_PAYLOAD" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 700 "$EVIL_PAYLOAD"
ln -s "$EVIL_PAYLOAD" "$EVIL_LINK"

BCB_OUT=$(
  BCB_MISC_LINK="$BCB_MISC_LINK" \
  BCB_MISC_ALT_LINK="$BCB_MISC_ALT_LINK" \
  BCB_BACKUP_DIR="$BCB_BACKUP_DIR" \
  BCB_LOG_FILE="$TEST_LOG" \
  BCB_KMSG_PATH="$TEST_KMSG" \
  BCB_EXPECTED_UID="$CURRENT_UID" \
  BCB_MISC_EXPECTED_UIDS="$CURRENT_UID" \
  BCB_BOOT_TIMEOUT_SECS=2 \
  BCB_BOOT_POLL_SECS=0 \
  BCB_ALLOW_REGULAR_FILE_FOR_TEST=1 \
  BCB_BOOT_LIB="$EVIL_LINK" \
  sh "$REPO_ROOT/boot/bcb_hygiene.sh" 2>&1
)
BCB_RC=$?
assert_eq "symlinked BCB_BOOT_LIB continues cleanly with fallbacks" "$BCB_RC" "0"
assert_pass "symlinked BCB_BOOT_LIB executes 0 payload commands" test ! -e "$EVIL_MARKER"
assert_contains "symlinked BCB_BOOT_LIB logs refusal to stderr" "$BCB_OUT" "REFUSED boot library"
assert_contains "symlinked BCB_BOOT_LIB logs symlink reason" "$BCB_OUT" "is a symlink"
assert_file_contains "symlinked BCB_BOOT_LIB logs refusal to kmsg" "$TEST_KMSG" "REFUSED boot library"

# 15b. Group-writable (0770) BCB_BOOT_LIB is refused
reset_env "case_boot_lib_group_writable"
make_misc_fixture "$CASE_DIR/misc.img" "" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
EVIL_PAYLOAD="$CASE_DIR/gw_lib.sh"
EVIL_MARKER="$CASE_DIR/evil_gw_executed"
cat > "$EVIL_PAYLOAD" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 770 "$EVIL_PAYLOAD"

BCB_OUT=$(
  BCB_MISC_LINK="$BCB_MISC_LINK" \
  BCB_MISC_ALT_LINK="$BCB_MISC_ALT_LINK" \
  BCB_BACKUP_DIR="$BCB_BACKUP_DIR" \
  BCB_LOG_FILE="$TEST_LOG" \
  BCB_KMSG_PATH="$TEST_KMSG" \
  BCB_EXPECTED_UID="$CURRENT_UID" \
  BCB_MISC_EXPECTED_UIDS="$CURRENT_UID" \
  BCB_BOOT_TIMEOUT_SECS=2 \
  BCB_BOOT_POLL_SECS=0 \
  BCB_ALLOW_REGULAR_FILE_FOR_TEST=1 \
  BCB_BOOT_LIB="$EVIL_PAYLOAD" \
  sh "$REPO_ROOT/boot/bcb_hygiene.sh" 2>&1
)
BCB_RC=$?
assert_eq "group-writable BCB_BOOT_LIB continues cleanly with fallbacks" "$BCB_RC" "0"
assert_pass "group-writable BCB_BOOT_LIB executes 0 payload commands" test ! -e "$EVIL_MARKER"
assert_contains "group-writable BCB_BOOT_LIB logs refusal to stderr" "$BCB_OUT" "REFUSED boot library"
assert_contains "group-writable BCB_BOOT_LIB mentions group/world-writable" "$BCB_OUT" "group/world-writable"
assert_file_contains "group-writable BCB_BOOT_LIB logs refusal to kmsg" "$TEST_KMSG" "REFUSED boot library"

# 15c. World-writable (0666) BCB_BOOT_LIB is refused
reset_env "case_boot_lib_world_writable"
make_misc_fixture "$CASE_DIR/misc.img" "" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
EVIL_PAYLOAD="$CASE_DIR/ww_lib.sh"
EVIL_MARKER="$CASE_DIR/evil_ww_executed"
cat > "$EVIL_PAYLOAD" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 666 "$EVIL_PAYLOAD"

BCB_OUT=$(
  BCB_MISC_LINK="$BCB_MISC_LINK" \
  BCB_MISC_ALT_LINK="$BCB_MISC_ALT_LINK" \
  BCB_BACKUP_DIR="$BCB_BACKUP_DIR" \
  BCB_LOG_FILE="$TEST_LOG" \
  BCB_KMSG_PATH="$TEST_KMSG" \
  BCB_EXPECTED_UID="$CURRENT_UID" \
  BCB_MISC_EXPECTED_UIDS="$CURRENT_UID" \
  BCB_BOOT_TIMEOUT_SECS=2 \
  BCB_BOOT_POLL_SECS=0 \
  BCB_ALLOW_REGULAR_FILE_FOR_TEST=1 \
  BCB_BOOT_LIB="$EVIL_PAYLOAD" \
  sh "$REPO_ROOT/boot/bcb_hygiene.sh" 2>&1
)
BCB_RC=$?
assert_eq "world-writable BCB_BOOT_LIB continues cleanly with fallbacks" "$BCB_RC" "0"
assert_pass "world-writable BCB_BOOT_LIB executes 0 payload commands" test ! -e "$EVIL_MARKER"
assert_contains "world-writable BCB_BOOT_LIB logs refusal to stderr" "$BCB_OUT" "REFUSED boot library"
assert_contains "world-writable BCB_BOOT_LIB mentions group/world-writable" "$BCB_OUT" "group/world-writable"
assert_file_contains "world-writable BCB_BOOT_LIB logs refusal to kmsg" "$TEST_KMSG" "REFUSED boot library"

# 15d. Wrong-UID BCB_BOOT_LIB is refused
reset_env "case_boot_lib_wrong_uid"
make_misc_fixture "$CASE_DIR/misc.img" "" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
EVIL_PAYLOAD="$CASE_DIR/wrong_uid_lib.sh"
EVIL_MARKER="$CASE_DIR/evil_uid_executed"
cat > "$EVIL_PAYLOAD" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 600 "$EVIL_PAYLOAD"
UID_STAT_BIN="$CASE_DIR/uid_stat_bin"
mkdir -p "$UID_STAT_BIN"
cat > "$UID_STAT_BIN/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  if [ "\$3" = "$EVIL_PAYLOAD" ]; then
    printf '1000\n'
  else
    printf '0\n'
  fi
  exit 0
fi
if [ "\$1" = "-f" ] && [ "\$2" = "%u" ]; then
  if [ "\$3" = "$EVIL_PAYLOAD" ]; then
    printf '1000\n'
  else
    printf '0\n'
  fi
  exit 0
fi
exec "$REAL_STAT" "\$@"
EOF
chmod 755 "$UID_STAT_BIN/stat"

BCB_OUT=$(
  PATH="$UID_STAT_BIN:$MOCK_BIN:$ORIG_PATH" \
  BCB_MISC_LINK="$BCB_MISC_LINK" \
  BCB_MISC_ALT_LINK="$BCB_MISC_ALT_LINK" \
  BCB_BACKUP_DIR="$BCB_BACKUP_DIR" \
  BCB_LOG_FILE="$TEST_LOG" \
  BCB_KMSG_PATH="$TEST_KMSG" \
  BCB_EXPECTED_UID="0" \
  BCB_MISC_EXPECTED_UIDS="0" \
  BCB_BOOT_TIMEOUT_SECS=2 \
  BCB_BOOT_POLL_SECS=0 \
  BCB_ALLOW_REGULAR_FILE_FOR_TEST=1 \
  BCB_BOOT_LIB="$EVIL_PAYLOAD" \
  sh "$REPO_ROOT/boot/bcb_hygiene.sh" 2>&1
)
BCB_RC=$?
assert_eq "wrong-UID BCB_BOOT_LIB continues cleanly with fallbacks" "$BCB_RC" "0"
assert_pass "wrong-UID BCB_BOOT_LIB executes 0 payload commands" test ! -e "$EVIL_MARKER"
assert_contains "wrong-UID BCB_BOOT_LIB logs refusal to stderr" "$BCB_OUT" "REFUSED boot library"
assert_contains "wrong-UID BCB_BOOT_LIB mentions wrong uid" "$BCB_OUT" "owned by uid 1000 (expected 0)"
assert_file_contains "wrong-UID BCB_BOOT_LIB logs refusal to kmsg" "$TEST_KMSG" "REFUSED boot library"

# 15e. Untrusted-parent BCB_BOOT_LIB is refused
reset_env "case_boot_lib_untrusted_parent"
make_misc_fixture "$CASE_DIR/misc.img" "" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
UNTRUSTED_PARENT="$CASE_DIR/untrusted_parent"
mkdir -p "$UNTRUSTED_PARENT"
chmod 777 "$UNTRUSTED_PARENT"
EVIL_PAYLOAD="$UNTRUSTED_PARENT/99-deck.sh"
EVIL_MARKER="$CASE_DIR/evil_parent_executed"
cat > "$EVIL_PAYLOAD" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 600 "$EVIL_PAYLOAD"

BCB_OUT=$(
  BCB_MISC_LINK="$BCB_MISC_LINK" \
  BCB_MISC_ALT_LINK="$BCB_MISC_ALT_LINK" \
  BCB_BACKUP_DIR="$BCB_BACKUP_DIR" \
  BCB_LOG_FILE="$TEST_LOG" \
  BCB_KMSG_PATH="$TEST_KMSG" \
  BCB_EXPECTED_UID="$CURRENT_UID" \
  BCB_MISC_EXPECTED_UIDS="$CURRENT_UID" \
  BCB_BOOT_TIMEOUT_SECS=2 \
  BCB_BOOT_POLL_SECS=0 \
  BCB_ALLOW_REGULAR_FILE_FOR_TEST=1 \
  BCB_BOOT_LIB="$EVIL_PAYLOAD" \
  sh "$REPO_ROOT/boot/bcb_hygiene.sh" 2>&1
)
BCB_RC=$?
chmod 700 "$UNTRUSTED_PARENT"
assert_eq "untrusted-parent BCB_BOOT_LIB continues cleanly with fallbacks" "$BCB_RC" "0"
assert_pass "untrusted-parent BCB_BOOT_LIB executes 0 payload commands" test ! -e "$EVIL_MARKER"
assert_contains "untrusted-parent BCB_BOOT_LIB logs refusal to stderr" "$BCB_OUT" "REFUSED boot library"
assert_contains "untrusted-parent BCB_BOOT_LIB mentions parent directory unsafe mode" "$BCB_OUT" "parent directory"
assert_file_contains "untrusted-parent BCB_BOOT_LIB logs refusal to kmsg" "$TEST_KMSG" "REFUSED boot library"

# 15f. Symlinked sibling 99-deck.sh (with BCB_BOOT_LIB unset) is refused
reset_env "case_boot_lib_symlink_sibling"
make_misc_fixture "$CASE_DIR/misc.img" "" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
SIBLING_DIR="$CASE_DIR/sibling_dir"
mkdir -p "$SIBLING_DIR"
chmod 700 "$SIBLING_DIR"
cp "$REPO_ROOT/boot/lib-trust.sh" "$SIBLING_DIR/lib-trust.sh"
chmod 600 "$SIBLING_DIR/lib-trust.sh"
cp "$REPO_ROOT/boot/bcb_hygiene.sh" "$SIBLING_DIR/bcb_hygiene.sh"
chmod 700 "$SIBLING_DIR/bcb_hygiene.sh"
EVIL_PAYLOAD="$CASE_DIR/evil_sibling_target.sh"
EVIL_MARKER="$CASE_DIR/evil_sibling_executed"
cat > "$EVIL_PAYLOAD" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 700 "$EVIL_PAYLOAD"
ln -s "$EVIL_PAYLOAD" "$SIBLING_DIR/99-deck.sh"

BCB_OUT=$(
  env -u BCB_BOOT_LIB \
  BCB_MISC_LINK="$BCB_MISC_LINK" \
  BCB_MISC_ALT_LINK="$BCB_MISC_ALT_LINK" \
  BCB_BACKUP_DIR="$BCB_BACKUP_DIR" \
  BCB_LOG_FILE="$TEST_LOG" \
  BCB_KMSG_PATH="$TEST_KMSG" \
  BCB_EXPECTED_UID="$CURRENT_UID" \
  BCB_MISC_EXPECTED_UIDS="$CURRENT_UID" \
  BCB_BOOT_TIMEOUT_SECS=2 \
  BCB_BOOT_POLL_SECS=0 \
  BCB_ALLOW_REGULAR_FILE_FOR_TEST=1 \
  sh "$SIBLING_DIR/bcb_hygiene.sh" 2>&1
)
BCB_RC=$?
assert_eq "symlinked sibling 99-deck.sh continues cleanly with fallbacks" "$BCB_RC" "0"
assert_pass "symlinked sibling 99-deck.sh executes 0 payload commands" test ! -e "$EVIL_MARKER"
assert_contains "symlinked sibling 99-deck.sh logs refusal to stderr" "$BCB_OUT" "REFUSED boot library"
assert_contains "symlinked sibling 99-deck.sh logs symlink reason" "$BCB_OUT" "is a symlink"
assert_file_contains "symlinked sibling 99-deck.sh logs refusal to kmsg" "$TEST_KMSG" "REFUSED boot library"

# 15g. Trusted BCB_BOOT_LIB still loads canonical 99-deck.sh functions cleanly
reset_env "case_boot_lib_trusted_loads"
TRUSTED_LIB_DIR="$CASE_DIR/trusted_lib_dir"
mkdir -p "$TRUSTED_LIB_DIR"
chmod 700 "$TRUSTED_LIB_DIR"
cp "$REPO_ROOT/boot/99-deck.sh" "$TRUSTED_LIB_DIR/99-deck.sh"
chmod 600 "$TRUSTED_LIB_DIR/99-deck.sh"
BCB_OUT=$(
  BCB_EXPECTED_UID="$CURRENT_UID" \
  BCB_BOOT_LIB="$TRUSTED_LIB_DIR/99-deck.sh" \
  BCB_HYGIENE_LIB_ONLY=1 \
  sh -c '. "$1" && command -v verify_trusted_script >/dev/null 2>&1' _ "$REPO_ROOT/boot/bcb_hygiene.sh" 2>&1
)
BCB_RC=$?
assert_eq "trusted BCB_BOOT_LIB loads canonical 99-deck.sh functions" "$BCB_RC" "0"
assert_eq "trusted BCB_BOOT_LIB emits no refusal output" "$BCB_OUT" ""

# 15h. Bare filename BCB_BOOT_LIB is refused even when safe file exists in CWD and untrusted 0777 payload exists on PATH
reset_env "case_boot_lib_bare_filename"
make_misc_fixture "$CASE_DIR/misc.img" "" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
SAFE_CWD="$CASE_DIR/safe_cwd"
EVIL_PATH_DIR="$CASE_DIR/evil_path"
mkdir -p "$SAFE_CWD" "$EVIL_PATH_DIR"
chmod 700 "$SAFE_CWD" "$EVIL_PATH_DIR"
CWD_MARKER="$CASE_DIR/cwd_bare_executed"
EVIL_MARKER="$CASE_DIR/evil_path_bare_executed"
cat > "$SAFE_CWD/99-deck.sh" <<EOF
#!/bin/sh
printf 'cwd\n' > "$CWD_MARKER"
EOF
chmod 600 "$SAFE_CWD/99-deck.sh"
cat > "$EVIL_PATH_DIR/99-deck.sh" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 777 "$EVIL_PATH_DIR/99-deck.sh"

BCB_OUT=$(
  cd "$SAFE_CWD" && \
  PATH="$EVIL_PATH_DIR:$PATH" \
  BCB_MISC_LINK="$BCB_MISC_LINK" \
  BCB_MISC_ALT_LINK="$BCB_MISC_ALT_LINK" \
  BCB_BACKUP_DIR="$BCB_BACKUP_DIR" \
  BCB_LOG_FILE="$TEST_LOG" \
  BCB_KMSG_PATH="$TEST_KMSG" \
  BCB_EXPECTED_UID="$CURRENT_UID" \
  BCB_MISC_EXPECTED_UIDS="$CURRENT_UID" \
  BCB_BOOT_TIMEOUT_SECS=2 \
  BCB_BOOT_POLL_SECS=0 \
  BCB_ALLOW_REGULAR_FILE_FOR_TEST=1 \
  BCB_BOOT_LIB="99-deck.sh" \
  sh "$REPO_ROOT/boot/bcb_hygiene.sh" 2>&1
)
BCB_RC=$?
assert_eq "bare BCB_BOOT_LIB continues cleanly with fallbacks" "$BCB_RC" "0"
assert_pass "bare BCB_BOOT_LIB executes 0 PATH payload commands" test ! -e "$EVIL_MARKER"
assert_pass "bare BCB_BOOT_LIB executes 0 CWD payload commands" test ! -e "$CWD_MARKER"
assert_contains "bare BCB_BOOT_LIB logs refusal to stderr" "$BCB_OUT" "REFUSED boot library"
assert_contains "bare BCB_BOOT_LIB mentions not an absolute path" "$BCB_OUT" "not an absolute path"
assert_file_contains "bare BCB_BOOT_LIB logs refusal to kmsg" "$TEST_KMSG" "REFUSED boot library"

# 15i. Relative path BCB_BOOT_LIB (./99-deck.sh) is refused
reset_env "case_boot_lib_relative_path"
make_misc_fixture "$CASE_DIR/misc.img" "" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
SAFE_CWD="$CASE_DIR/safe_cwd"
EVIL_PATH_DIR="$CASE_DIR/evil_path"
mkdir -p "$SAFE_CWD" "$EVIL_PATH_DIR"
chmod 700 "$SAFE_CWD" "$EVIL_PATH_DIR"
CWD_MARKER="$CASE_DIR/cwd_rel_executed"
EVIL_MARKER="$CASE_DIR/evil_path_rel_executed"
cat > "$SAFE_CWD/99-deck.sh" <<EOF
#!/bin/sh
printf 'cwd\n' > "$CWD_MARKER"
EOF
chmod 600 "$SAFE_CWD/99-deck.sh"
cat > "$EVIL_PATH_DIR/99-deck.sh" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 777 "$EVIL_PATH_DIR/99-deck.sh"

BCB_OUT=$(
  cd "$SAFE_CWD" && \
  PATH="$EVIL_PATH_DIR:$PATH" \
  BCB_MISC_LINK="$BCB_MISC_LINK" \
  BCB_MISC_ALT_LINK="$BCB_MISC_ALT_LINK" \
  BCB_BACKUP_DIR="$BCB_BACKUP_DIR" \
  BCB_LOG_FILE="$TEST_LOG" \
  BCB_KMSG_PATH="$TEST_KMSG" \
  BCB_EXPECTED_UID="$CURRENT_UID" \
  BCB_MISC_EXPECTED_UIDS="$CURRENT_UID" \
  BCB_BOOT_TIMEOUT_SECS=2 \
  BCB_BOOT_POLL_SECS=0 \
  BCB_ALLOW_REGULAR_FILE_FOR_TEST=1 \
  BCB_BOOT_LIB="./99-deck.sh" \
  sh "$REPO_ROOT/boot/bcb_hygiene.sh" 2>&1
)
BCB_RC=$?
assert_eq "relative BCB_BOOT_LIB continues cleanly with fallbacks" "$BCB_RC" "0"
assert_pass "relative BCB_BOOT_LIB executes 0 PATH payload commands" test ! -e "$EVIL_MARKER"
assert_pass "relative BCB_BOOT_LIB executes 0 CWD payload commands" test ! -e "$CWD_MARKER"
assert_contains "relative BCB_BOOT_LIB logs refusal to stderr" "$BCB_OUT" "REFUSED boot library"
assert_contains "relative BCB_BOOT_LIB mentions not an absolute path" "$BCB_OUT" "not an absolute path"
assert_file_contains "relative BCB_BOOT_LIB logs refusal to kmsg" "$TEST_KMSG" "REFUSED boot library"

# 15j. Bare filename BCB_BOOT_LIB is still refused and logged when absent from CWD
reset_env "case_boot_lib_bare_missing_cwd"
make_misc_fixture "$CASE_DIR/misc.img" "" 4096
ln -s "$CASE_DIR/misc.img" "$BCB_MISC_LINK"
EMPTY_CWD="$CASE_DIR/empty_cwd"
EVIL_PATH_DIR="$CASE_DIR/evil_path"
mkdir -p "$EMPTY_CWD" "$EVIL_PATH_DIR"
chmod 700 "$EMPTY_CWD" "$EVIL_PATH_DIR"
EVIL_MARKER="$CASE_DIR/evil_path_missing_cwd_executed"
cat > "$EVIL_PATH_DIR/99-deck.sh" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 777 "$EVIL_PATH_DIR/99-deck.sh"

BCB_OUT=$(
  cd "$EMPTY_CWD" && \
  PATH="$EVIL_PATH_DIR:$PATH" \
  BCB_MISC_LINK="$BCB_MISC_LINK" \
  BCB_MISC_ALT_LINK="$BCB_MISC_ALT_LINK" \
  BCB_BACKUP_DIR="$BCB_BACKUP_DIR" \
  BCB_LOG_FILE="$TEST_LOG" \
  BCB_KMSG_PATH="$TEST_KMSG" \
  BCB_EXPECTED_UID="$CURRENT_UID" \
  BCB_MISC_EXPECTED_UIDS="$CURRENT_UID" \
  BCB_BOOT_TIMEOUT_SECS=2 \
  BCB_BOOT_POLL_SECS=0 \
  BCB_ALLOW_REGULAR_FILE_FOR_TEST=1 \
  BCB_BOOT_LIB="99-deck.sh" \
  sh "$REPO_ROOT/boot/bcb_hygiene.sh" 2>&1
)
BCB_RC=$?
assert_eq "bare BCB_BOOT_LIB missing in CWD continues cleanly with fallbacks" "$BCB_RC" "0"
assert_pass "bare BCB_BOOT_LIB missing in CWD executes 0 PATH payload commands" test ! -e "$EVIL_MARKER"
assert_contains "bare BCB_BOOT_LIB missing in CWD logs refusal to stderr" "$BCB_OUT" "REFUSED boot library"
assert_contains "bare BCB_BOOT_LIB missing in CWD mentions not an absolute path" "$BCB_OUT" "not an absolute path"
assert_file_contains "bare BCB_BOOT_LIB missing in CWD logs refusal to kmsg" "$TEST_KMSG" "REFUSED boot library"

# ============================================================================
# 16. Permissive-umask (0000, 0002) bcb_log creation and fail-closed checks
# ============================================================================
for _um in 0000 0002; do
  reset_env "case_bcb_log_umask_${_um}"
  _um_log_dir="$CASE_DIR/log_dir"
  mkdir -p "$_um_log_dir"
  chmod 700 "$_um_log_dir"
  _um_log="$_um_log_dir/bcb.log"
  _um_stderr="$CASE_DIR/bcb_log.stderr"

  _um_out=$(
    sh -c '
      umask "$1"
      _expected_um=$(umask)
      BCB_BOOT_LIB="/nonexistent/99-deck.sh"
      BCB_HYGIENE_LIB_ONLY=1
      . "$2"
      BCB_LOG_FILE="$3"
      BCB_KMSG_PATH=""
      BCB_EXPECTED_UID="$4"

      bcb_log "first_bcb_msg_$1"
      _um_after=$(umask)
      _mode_first=$(get_mode "$BCB_LOG_FILE" 2>/dev/null || echo missing)
      verify_trusted_log "$BCB_LOG_FILE" "$4"
      _rc_verify=$?
      bcb_log "second_bcb_msg_$1"
      _mode_second=$(get_mode "$BCB_LOG_FILE" 2>/dev/null || echo missing)
      printf "%s|%s|%s|%s|%s\n" \
        "$_expected_um" "$_um_after" "$_mode_first" "$_rc_verify" "$_mode_second"
    ' _ "$_um" "$REPO_ROOT/boot/bcb_hygiene.sh" "$_um_log" "$CURRENT_UID" 2>"$_um_stderr"
  )

  _um_exp=$(printf '%s' "$_um_out" | cut -d'|' -f1)
  _um_got=$(printf '%s' "$_um_out" | cut -d'|' -f2)
  _um_m1=$(printf '%s' "$_um_out" | cut -d'|' -f3)
  _um_vrc=$(printf '%s' "$_um_out" | cut -d'|' -f4)
  _um_m2=$(printf '%s' "$_um_out" | cut -d'|' -f5)

  assert_eq "umask $_um: bcb_log preserves caller umask" "$_um_got" "$_um_exp"
  assert_eq "umask $_um: bcb_log creates missing BCB_LOG_FILE with mode 600" "$_um_m1" "600"
  assert_eq "umask $_um: verify_trusted_log passes after first bcb_log write" "$_um_vrc" "0"
  assert_eq "umask $_um: BCB_LOG_FILE remains mode 600 after second bcb_log write" "$_um_m2" "600"
  assert_file_contains "umask $_um: BCB_LOG_FILE contains first entry" "$_um_log" "[BCB] first_bcb_msg_${_um}"
  assert_file_contains "umask $_um: BCB_LOG_FILE contains second entry" "$_um_log" "[BCB] second_bcb_msg_${_um}"
  assert_eq "umask $_um: repeated bcb_log writes emit no stderr fallback" "$(cat "$_um_stderr")" ""
done

for _bad_mode in 664 666; do
  reset_env "case_bcb_log_tampered_${_bad_mode}"
  _bm_log_dir="$CASE_DIR/log_dir"
  mkdir -p "$_bm_log_dir"
  chmod 700 "$_bm_log_dir"
  _bm_log="$_bm_log_dir/bcb.log"
  _bm_stderr="$CASE_DIR/bcb_tampered.stderr"
  : > "$_bm_log"
  chmod "$_bad_mode" "$_bm_log"

  _bm_out=$(
    sh -c '
      BCB_BOOT_LIB="/nonexistent/99-deck.sh"
      BCB_HYGIENE_LIB_ONLY=1
      . "$1"
      BCB_LOG_FILE="$2"
      BCB_KMSG_PATH=""
      BCB_EXPECTED_UID="$3"

      verify_trusted_log "$BCB_LOG_FILE" "$3"
      _rc_verify=$?
      bcb_log "must_not_write_tampered_$4"
      _mode_after=$(get_mode "$BCB_LOG_FILE" 2>/dev/null || echo missing)
      printf "%s|%s\n" "$_rc_verify" "$_mode_after"
    ' _ "$REPO_ROOT/boot/bcb_hygiene.sh" "$_bm_log" "$CURRENT_UID" "$_bad_mode" 2>"$_bm_stderr"
  )

  _bm_vrc=$(printf '%s' "$_bm_out" | cut -d'|' -f1)
  _bm_mode=$(printf '%s' "$_bm_out" | cut -d'|' -f2)

  assert_eq "tampered mode $_bad_mode BCB_LOG_FILE rejected by verify_trusted_log" "$_bm_vrc" "1"
  assert_eq "tampered mode $_bad_mode BCB_LOG_FILE is not chmod-repaired" "$_bm_mode" "$_bad_mode"
  assert_pass "tampered mode $_bad_mode BCB_LOG_FILE receives no writes from bcb_log" test ! -s "$_bm_log"
  assert_file_contains "tampered mode $_bad_mode BCB_LOG_FILE falls back to stderr" "$_bm_stderr" "[BCB] must_not_write_tampered_${_bad_mode}"
done

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
