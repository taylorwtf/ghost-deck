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
BCB_EXPECTED_UID="$CURRENT_UID"
BCB_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh"
# shellcheck source=../boot/bcb_hygiene.sh
. "$REPO_ROOT/boot/bcb_hygiene.sh"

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
  assert_fail "non-root misc target rejected under default uid 0" bcb_hygiene_run
  assert_contains "uid mismatch error mentions expected 0" "$BCB_ERR" "expected 0"
fi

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
export BCB_EXPECTED_UID BCB_MIN_PART_BYTES BCB_MAX_PART_BYTES
export BCB_BOOT_TIMEOUT_SECS BCB_BOOT_POLL_SECS BCB_ALLOW_REGULAR_FILE_FOR_TEST
export BCB_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh"
unset BCB_HYGIENE_LIB_ONLY

assert_pass "99-deck.sh run_bcb_hygiene_once runs trusted helper and clears stale BCB" run_bcb_hygiene_once
AFTER_HDR=$(dd if="$CASE_DIR/misc.img" bs=2048 count=1 2>/dev/null | sha256sum | awk '{print $1}')
assert_eq "99-deck.sh end-to-end clears first 2048 bytes" "$AFTER_HDR" "$BCB_ZERO2048_SHA256"

# ============================================================================
# 10. Untrusted BCB_BOOT_LIB rejection (symlink, group/world-writable, wrong UID)
# ============================================================================
reset_env "case_untrusted_boot_lib"
LIB_DIR="$CASE_DIR/lib_dir"
mkdir -p "$LIB_DIR"
chmod 700 "$LIB_DIR"

# Helper: run bcb_hygiene.sh in a fresh shell with a tampered BCB_BOOT_LIB and
# verify zero lines of the tampered library execute, refusal is logged, and
# built-in fail-closed helpers remain functional.
check_untrusted_boot_lib_case() {
  _label="$1"
  _lib_path="$2"
  _expected_uid="$3"
  _marker="$CASE_DIR/marker_${_label}"
  _case_log="$CASE_DIR/refusal_${_label}.log"
  _case_kmsg="$CASE_DIR/refusal_${_label}.kmsg"
  rm -f "$_marker" "$_case_log" "$_case_kmsg"
  : > "$_case_log"
  : > "$_case_kmsg"
  chmod 600 "$_case_log" "$_case_kmsg"

  _out=$(
    BCB_HYGIENE_LIB_ONLY=1 \
    BCB_BOOT_LIB="$_lib_path" \
    BCB_EXPECTED_UID="$_expected_uid" \
    BCB_LOG_FILE="$_case_log" \
    BCB_KMSG_PATH="$_case_kmsg" \
    BCB_ALLOW_REGULAR_FILE_FOR_TEST=1 \
    sh -c '. "$1"; command -v verify_trusted_dir >/dev/null 2>&1 && printf "HELPERS_OK\n"' _ "$REPO_ROOT/boot/bcb_hygiene.sh" 2>&1
  )
  if [ -e "$_marker" ]; then
    FAIL=$((FAIL + 1))
    printf 'FAIL: untrusted BCB_BOOT_LIB (%s) executed payload!\n' "$_label" >&2
  else
    PASS=$((PASS + 1))
    printf 'PASS: untrusted BCB_BOOT_LIB (%s) executed zero lines\n' "$_label"
  fi
  assert_contains "untrusted BCB_BOOT_LIB ($_label) keeps built-in helpers" "$_out" "HELPERS_OK"
  if [ "$_expected_uid" = "$CURRENT_UID" ]; then
    assert_file_contains "untrusted BCB_BOOT_LIB ($_label) logs refusal" "$_case_log" "REFUSED: untrusted BCB_BOOT_LIB"
  else
    assert_contains "untrusted BCB_BOOT_LIB ($_label) logs refusal to stderr" "$_out" "REFUSED: untrusted BCB_BOOT_LIB"
  fi
}

# 10a. World-writable (0777) BCB_BOOT_LIB
WW_LIB="$LIB_DIR/ww_lib.sh"
printf 'touch "%s"\n' "$CASE_DIR/marker_ww" > "$WW_LIB"
chmod 777 "$WW_LIB"
check_untrusted_boot_lib_case "ww" "$WW_LIB" "$CURRENT_UID"

# 10b. Group-writable (0660) BCB_BOOT_LIB
GW_LIB="$LIB_DIR/gw_lib.sh"
printf 'touch "%s"\n' "$CASE_DIR/marker_gw" > "$GW_LIB"
chmod 660 "$GW_LIB"
check_untrusted_boot_lib_case "gw" "$GW_LIB" "$CURRENT_UID"

# 10c. Symlinked BCB_BOOT_LIB
REAL_LIB="$LIB_DIR/real_lib.sh"
printf 'touch "%s"\n' "$CASE_DIR/marker_sym" > "$REAL_LIB"
chmod 600 "$REAL_LIB"
SYM_LIB="$LIB_DIR/sym_lib.sh"
ln -s "$REAL_LIB" "$SYM_LIB"
check_untrusted_boot_lib_case "sym" "$SYM_LIB" "$CURRENT_UID"

# 10d. Wrong-UID BCB_BOOT_LIB (when running non-root, expect uid 0)
if [ "$CURRENT_UID" != "0" ]; then
  UID_LIB="$LIB_DIR/uid_lib.sh"
  printf 'touch "%s"\n' "$CASE_DIR/marker_uid" > "$UID_LIB"
  chmod 600 "$UID_LIB"
  check_untrusted_boot_lib_case "uid" "$UID_LIB" "0"
fi

# 10e. Untrusted world-writable parent directory
WW_DIR="$CASE_DIR/ww_parent"
mkdir -p "$WW_DIR"
chmod 777 "$WW_DIR"
WW_PARENT_LIB="$WW_DIR/lib.sh"
printf 'touch "%s"\n' "$CASE_DIR/marker_ww_parent" > "$WW_PARENT_LIB"
chmod 600 "$WW_PARENT_LIB"
check_untrusted_boot_lib_case "ww_parent" "$WW_PARENT_LIB" "$CURRENT_UID"
chmod 700 "$WW_DIR"

# ============================================================================
# 11. 64-bit / >4 GiB partition size guard (32-bit mksh wraparound protection)
# ============================================================================
reset_env "case_64bit_sizes"
assert_eq "sectors_to_bytes 4194303 (max 32-bit safe)" "$(_bcb_sectors_to_bytes 4194303)" "2147483136"
assert_eq "sectors_to_bytes 4194304 (2 GiB boundary)" "$(_bcb_sectors_to_bytes 4194304)" "2147483648"
assert_eq "sectors_to_bytes 8388616 (4 GiB + 4 KiB)" "$(_bcb_sectors_to_bytes 8388616)" "4294971392"
assert_eq "sectors_to_bytes 50333696 (24 GiB + 1 MiB)" "$(_bcb_sectors_to_bytes 50333696)" "25770852352"

# Test verify_misc_partition_size and bcb_hygiene_run against 4 GiB+4 KiB and
# 24 GiB+1 MiB using a PATH stat shim that reports the oversized byte counts
# for the target misc image while preserving real stat for everything else.
for _pair in "4gib_4kib:4294971392" "24gib_1mib:25770852352"; do
  _tag="${_pair%%:*}"
  _bytes="${_pair#*:}"
  reset_env "case_overflow_${_tag}"
  make_misc_fixture "$CASE_DIR/userdata.img" "boot-recovery" 4096
  ln -s "$CASE_DIR/userdata.img" "$BCB_MISC_LINK"
  BEFORE_FULL=$(sha256_file "$CASE_DIR/userdata.img")

  STAT_SHIM_BIN="$CASE_DIR/stat_shim"
  mkdir -p "$STAT_SHIM_BIN"
  REAL_STAT=$(command -v stat)
  cat > "$STAT_SHIM_BIN/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%s" ] && [ "\$3" = "$CASE_DIR/userdata.img" ]; then
  printf '%s\n' "$_bytes"
  exit 0
fi
exec "$REAL_STAT" "\$@"
EOF
  chmod 755 "$STAT_SHIM_BIN/stat"
  PATH="$STAT_SHIM_BIN:$MOCK_BIN:$ORIG_PATH"

  assert_fail "verify_misc_partition_size rejects $_bytes bytes ($_tag) against default 8 MiB limit" \
    verify_misc_partition_size "$CASE_DIR/userdata.img"
  assert_contains "overflow ($_tag) error mentions too large" "$BCB_ERR" "too large"
  assert_fail "bcb_hygiene_run refuses $_bytes-byte partition ($_tag)" bcb_hygiene_run
  PATH="$MOCK_BIN:$ORIG_PATH"
  assert_eq "overflow ($_tag) partition receives zero writes" "$(sha256_file "$CASE_DIR/userdata.img")" "$BEFORE_FULL"
done

# ============================================================================
# 12. Single kmsg line when boot_log is loaded and BCB_LOG_FILE is unset
# ============================================================================
reset_env "case_single_kmsg"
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
KMSG="$CASE_DIR/single_kmsg.log"
DECK_EXPECTED_UID="$CURRENT_UID"
mkdir -p "$CH" "$CH/root" "$DECK_DIR" "$LOG_DIR"
chmod 700 "$CH" "$CH/root" "$DECK_DIR" "$LOG_DIR"
: > "$HOST_LOG"
: > "$KMSG"
chmod 600 "$HOST_LOG" "$KMSG"

BCB_LOG_FILE=""
BCB_KMSG_PATH="$KMSG"
bcb_log "SINGLE_KMSG_EVENT"

_kmsg_lines=$(wc -l < "$KMSG" | tr -d ' \t\n')
assert_eq "bcb_log with boot_log and unset BCB_LOG_FILE emits exactly 1 kmsg line" "$_kmsg_lines" "1"
assert_file_contains "single kmsg line contains event" "$KMSG" "[BCB] SINGLE_KMSG_EVENT"
assert_file_contains "host log also receives event via boot_log" "$HOST_LOG" "[BCB] SINGLE_KMSG_EVENT"

CH="$_saved_ch"
DECK_DIR="$_saved_deck_dir"
LOG_DIR="$_saved_log_dir"
HOST_LOG="$_saved_host_log"
KMSG="$_saved_kmsg"
DECK_EXPECTED_UID="$_saved_deck_uid"

# ============================================================================
# 13. BCB_LOG_FILE rotation (both with 99-deck.sh loaded and built-in fallback)
# ============================================================================
reset_env "case_log_rotation"
ROT_LOG="$CASE_DIR/bcb_rot.log"
printf '12345678901234567890123456789012345678901234567890\n' > "$ROT_LOG"
chmod 600 "$ROT_LOG"
_saved_log_max_bytes="${LOG_MAX_BYTES:-2097152}"
_saved_log_max_backups="${LOG_MAX_BACKUPS:-3}"

BCB_LOG_FILE="$ROT_LOG"
LOG_MAX_BYTES=32
LOG_MAX_BACKUPS=2
bcb_log "POST_ROTATE_EVENT"

assert_pass "BCB_LOG_FILE rotation creates .1 backup" test -f "${ROT_LOG}.1"
assert_file_contains "rotated .1 backup preserves prior content" "${ROT_LOG}.1" "1234567890"
assert_file_contains "fresh BCB_LOG_FILE receives new event" "$ROT_LOG" "POST_ROTATE_EVENT"
if grep -F -q "1234567890" "$ROT_LOG" 2>/dev/null; then
  FAIL=$((FAIL + 1))
  printf 'FAIL: BCB_LOG_FILE still contains pre-rotation content\n' >&2
else
  PASS=$((PASS + 1))
  printf 'PASS: BCB_LOG_FILE truncated before appending post-rotation event\n'
fi

LOG_MAX_BYTES="$_saved_log_max_bytes"
LOG_MAX_BACKUPS="$_saved_log_max_backups"

# Also verify built-in fallback rotate_log when 99-deck.sh is NOT sourced
FALLBACK_ROT_LOG="$CASE_DIR/bcb_fallback_rot.log"
printf 'OLD_FALLBACK_CONTENT_OVER_LIMIT_1234567890\n' > "$FALLBACK_ROT_LOG"
chmod 600 "$FALLBACK_ROT_LOG"
BCB_HYGIENE_LIB_ONLY=1 \
BCB_BOOT_LIB="$CASE_DIR/nonexistent_boot_lib.sh" \
BCB_EXPECTED_UID="$CURRENT_UID" \
BCB_LOG_FILE="$FALLBACK_ROT_LOG" \
BCB_KMSG_PATH="$TEST_KMSG" \
BCB_ALLOW_REGULAR_FILE_FOR_TEST=1 \
LOG_MAX_BYTES=32 \
LOG_MAX_BACKUPS=2 \
sh -c '. "$1"; bcb_log "FALLBACK_POST_ROTATE"' _ "$REPO_ROOT/boot/bcb_hygiene.sh"

assert_pass "built-in fallback rotate_log creates .1 backup" test -f "${FALLBACK_ROT_LOG}.1"
assert_file_contains "built-in fallback .1 preserves prior content" "${FALLBACK_ROT_LOG}.1" "OLD_FALLBACK_CONTENT"
assert_file_contains "built-in fallback log receives new event" "$FALLBACK_ROT_LOG" "FALLBACK_POST_ROTATE"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
