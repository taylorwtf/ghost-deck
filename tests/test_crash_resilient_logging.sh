#!/bin/sh
# POSIX shell tests for crash-resilient boot & watchdog logging:
# - boot/99-deck.sh pstore harvesting, /dev/kmsg mirroring, copy-truncate rotation
# - deck/deck_watchdog.sh copy-truncate rotation and /dev/kmsg fallback
# - boot/stage2-service.sh edge-core mkdir, stage2-boot.log rotation, kmsg, unified deck.log
# - zero active /data/local/deck.log references across repo targets
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/crash_logging_test.XXXXXX") || {
  printf 'FAIL: could not create temp dir\n' >&2
  exit 1
}
trap 'rm -rf "$TMPDIR_ROOT"' EXIT INT TERM

CURRENT_UID=$(id -u)

pass() {
  PASS=$((PASS + 1))
  printf 'PASS: %s\n' "$1"
}

fail() {
  FAIL=$((FAIL + 1))
  printf 'FAIL: %s\n' "$1" >&2
}

assert_eq() {
  _name="$1"
  _expected="$2"
  _actual="$3"
  if [ "$_expected" = "$_actual" ]; then
    pass "$_name"
  else
    fail "$_name (expected '$_expected', got '$_actual')"
  fi
}

assert_file_contains() {
  _name="$1"
  _file="$2"
  _needle="$3"
  if [ -f "$_file" ] && grep -F -- "$_needle" "$_file" >/dev/null 2>&1; then
    pass "$_name"
  else
    fail "$_name (expected '$_file' to contain '$_needle')"
  fi
}

get_inode() {
  stat -c '%i' "$1" 2>/dev/null || stat -f '%i' "$1" 2>/dev/null
}

# ============================================================================
# 1. boot/99-deck.sh tests (sourced with DECK_BOOT_LIB_ONLY=1)
# ============================================================================
DECK_BOOT_LIB_ONLY=1
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"

FAKE_CH="$TMPDIR_ROOT/ch"
mkdir -p "$FAKE_CH/root/deck"
chmod 755 "$FAKE_CH"
chmod 700 "$FAKE_CH/root" "$FAKE_CH/root/deck"

CH="$FAKE_CH"
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
PSTORE_ARCHIVE_DIR="$LOG_DIR/pstore"
PSTORE_DIR="$TMPDIR_ROOT/pstore"
PSTORE_MAX_FILES=3
LOG_MAX_BYTES=64
LOG_MAX_BACKUPS=3
KMSG="$TMPDIR_ROOT/kmsg"
: > "$KMSG"

# 1a. Missing pstore directory does not fail or block
if harvest_pstore "$CURRENT_UID"; then
  pass "harvest_pstore returns 0 when /sys/fs/pstore is absent"
else
  fail "harvest_pstore failed when /sys/fs/pstore is absent"
fi

# 1b. Empty pstore directory does not fail
mkdir -p "$PSTORE_DIR"
if harvest_pstore "$CURRENT_UID"; then
  pass "harvest_pstore returns 0 when /sys/fs/pstore is empty"
else
  fail "harvest_pstore failed when /sys/fs/pstore is empty"
fi

# 1c. Harvest console-ramoops-0 and dmesg-ramoops-0, ignore unrelated files, enforce retention cap
printf 'panic console log\n' > "$PSTORE_DIR/console-ramoops-0"
printf 'panic dmesg log\n' > "$PSTORE_DIR/dmesg-ramoops-0"
printf 'unrelated pmsg\n' > "$PSTORE_DIR/pmsg-ramoops-0"

# Pre-seed 2 older archives so harvesting 2 new ones (total 4) triggers pruning to cap=3
mkdir -p "$PSTORE_ARCHIVE_DIR"
chmod 700 "$LOG_DIR" "$PSTORE_ARCHIVE_DIR"
printf 'oldest1\n' > "$PSTORE_ARCHIVE_DIR/20200101T000001Z_console-ramoops-0"
printf 'older2\n' > "$PSTORE_ARCHIVE_DIR/20200101T000002Z_dmesg-ramoops-0"

if harvest_pstore "$CURRENT_UID"; then
  pass "harvest_pstore succeeds with mock ramoops artifacts"
else
  fail "harvest_pstore failed with mock ramoops artifacts"
fi

ARCHIVE_COUNT=0
FOUND_CONSOLE=0
FOUND_DMESG=0
FOUND_PMSG=0
for _f in "$PSTORE_ARCHIVE_DIR"/*; do
  if [ -f "$_f" ]; then
    ARCHIVE_COUNT=$((ARCHIVE_COUNT + 1))
    case "$_f" in
      *_*console-ramoops-0*)
        if grep -Fq "panic console log" "$_f"; then
          FOUND_CONSOLE=1
        fi
        ;;
      *_*dmesg-ramoops-0*)
        if grep -Fq "panic dmesg log" "$_f"; then
          FOUND_DMESG=1
        fi
        ;;
      *pmsg-ramoops-0*)
        FOUND_PMSG=1
        ;;
    esac
  fi
done

assert_eq "pstore archive count capped at PSTORE_MAX_FILES=3" "3" "$ARCHIVE_COUNT"
assert_eq "console-ramoops-0 archived with contents" "1" "$FOUND_CONSOLE"
assert_eq "dmesg-ramoops-0 archived with contents" "1" "$FOUND_DMESG"
assert_eq "unrelated pmsg-ramoops-0 not archived" "0" "$FOUND_PMSG"
if [ ! -e "$PSTORE_ARCHIVE_DIR/20200101T000001Z_console-ramoops-0" ]; then
  pass "oldest pstore archive pruned first"
else
  fail "oldest pstore archive was not pruned"
fi
assert_file_contains "pstore harvest mirrored to kmsg" "$KMSG" "[ghost-deck] [BOOT] harvested 2 pstore file(s)"
assert_file_contains "pstore harvest written to host deck.log" "$HOST_LOG" "[BOOT] harvested 2 pstore file(s)"

# Helper to reset an isolated pstore test case environment
setup_pstore_case() {
  _spc_dir="$TMPDIR_ROOT/pstore_case_$1"
  mkdir -p "$_spc_dir/ch/root/deck/logs/pstore" "$_spc_dir/pstore"
  chmod 755 "$_spc_dir/ch"
  chmod 700 "$_spc_dir/ch/root" "$_spc_dir/ch/root/deck" "$_spc_dir/ch/root/deck/logs" "$_spc_dir/ch/root/deck/logs/pstore"
  CH="$_spc_dir/ch"
  DECK_DIR="$CH/root/deck"
  LOG_DIR="$DECK_DIR/logs"
  HOST_LOG="$LOG_DIR/deck.log"
  PSTORE_ARCHIVE_DIR="$LOG_DIR/pstore"
  PSTORE_DIR="$_spc_dir/pstore"
  PSTORE_MAX_FILES="${2:-3}"
  PSTORE_CONSUME_SOURCE=0
  KMSG="$_spc_dir/kmsg"
  : > "$KMSG"
  : > "$HOST_LOG"
  chmod 600 "$HOST_LOG"
}

count_pstore_archives() {
  _cpa_dir="$1"
  _cpa_n=0
  for _cpa_f in "$_cpa_dir"/*; do
    if [ -f "$_cpa_f" ] && [ ! -L "$_cpa_f" ]; then
      _cpa_n=$((_cpa_n + 1))
    fi
  done
  printf '%s\n' "$_cpa_n"
}

# Save original env vars before isolated pstore sub-tests
_ORIG_CH="$CH"
_ORIG_DECK_DIR="$DECK_DIR"
_ORIG_LOG_DIR="$LOG_DIR"
_ORIG_HOST_LOG="$HOST_LOG"
_ORIG_PSTORE_ARCHIVE_DIR="$PSTORE_ARCHIVE_DIR"
_ORIG_PSTORE_DIR="$PSTORE_DIR"
_ORIG_PSTORE_MAX_FILES="$PSTORE_MAX_FILES"
_ORIG_KMSG="$KMSG"
_ORIG_PATH="$PATH"

# Mock date binary returning a 1970 RTC-reset UTC timestamp
MOCK_DATE_BIN="$TMPDIR_ROOT/mock_date_bin"
mkdir -p "$MOCK_DATE_BIN"
cat > "$MOCK_DATE_BIN/date" <<'EOF'
#!/bin/sh
for _arg in "$@"; do
  if [ "$_arg" = "+%s" ]; then
    printf '12\n'
    exit 0
  fi
done
printf '19700101T000012Z\n'
EOF
chmod 755 "$MOCK_DATE_BIN/date"

# 1c2. 1970-clock test with full legacy archive retains fresh dump and prunes oldest legacy first
setup_pstore_case "rtc1970" 3
printf 'legacy_oldest\n' > "$PSTORE_ARCHIVE_DIR/20200101T000001Z_console-ramoops-0"
printf 'legacy_middle\n' > "$PSTORE_ARCHIVE_DIR/20250601T120000Z_console-ramoops-0"
printf 'legacy_newest\n' > "$PSTORE_ARCHIVE_DIR/20261201T235959Z_dmesg-ramoops-0"
printf 'CRITICAL_NEW_PANIC_STACK\n' > "$PSTORE_DIR/console-ramoops-0"

PATH="$MOCK_DATE_BIN:$_ORIG_PATH" harvest_pstore "$CURRENT_UID"
assert_eq "1970-clock harvest_pstore returns 0" "0" "$?"
assert_eq "1970-clock archive count capped at 3" "3" "$(count_pstore_archives "$PSTORE_ARCHIVE_DIR")"
_seq1_file="$PSTORE_ARCHIVE_DIR/seq000001_19700101T000012Z_console-ramoops-0"
assert_file_contains "1970-clock fresh dump retained under seq000001" "$_seq1_file" "CRITICAL_NEW_PANIC_STACK"
assert_eq "1970-clock fresh dump has mode 600" "600" "$(get_mode "$_seq1_file")"
if [ ! -e "$PSTORE_ARCHIVE_DIR/20200101T000001Z_console-ramoops-0" ]; then
  pass "1970-clock pruned oldest legacy archive first"
else
  fail "1970-clock did not prune oldest legacy archive"
fi
if [ -f "$PSTORE_ARCHIVE_DIR/20250601T120000Z_console-ramoops-0" ] && [ -f "$PSTORE_ARCHIVE_DIR/20261201T235959Z_dmesg-ramoops-0" ]; then
  pass "1970-clock retained newer legacy archives"
else
  fail "1970-clock unexpectedly pruned newer legacy archives"
fi
assert_eq "pstore sequence state file has mode 600" "600" "$(get_mode "$PSTORE_ARCHIVE_DIR/.pstore_seq")"
assert_eq "pstore hash index file has mode 600" "600" "$(get_mode "$PSTORE_ARCHIVE_DIR/.pstore_hashes")"
assert_file_contains "1970-clock harvest logged true count to kmsg" "$KMSG" "[ghost-deck] [BOOT] harvested 1 pstore file(s)"
assert_file_contains "1970-clock harvest logged true count to deck.log" "$HOST_LOG" "[BOOT] harvested 1 pstore file(s)"

# Continue adding 3 more unique dumps under 1970 clock to verify legacy-first then ascending-seq pruning
printf 'PANIC_SEQ_2\n' > "$PSTORE_DIR/console-ramoops-0"
PATH="$MOCK_DATE_BIN:$_ORIG_PATH" harvest_pstore "$CURRENT_UID"
printf 'PANIC_SEQ_3\n' > "$PSTORE_DIR/console-ramoops-0"
PATH="$MOCK_DATE_BIN:$_ORIG_PATH" harvest_pstore "$CURRENT_UID"
printf 'PANIC_SEQ_4\n' > "$PSTORE_DIR/console-ramoops-0"
PATH="$MOCK_DATE_BIN:$_ORIG_PATH" harvest_pstore "$CURRENT_UID"

assert_eq "sequence-pruned archive count stays capped at 3" "3" "$(count_pstore_archives "$PSTORE_ARCHIVE_DIR")"
if [ ! -e "$PSTORE_ARCHIVE_DIR/20250601T120000Z_console-ramoops-0" ] && \
   [ ! -e "$PSTORE_ARCHIVE_DIR/20261201T235959Z_dmesg-ramoops-0" ] && \
   [ ! -e "$PSTORE_ARCHIVE_DIR/seq000001_19700101T000012Z_console-ramoops-0" ]; then
  pass "pruning removes remaining legacy archives then lowest seq000001"
else
  fail "pruning did not remove legacy archives and seq000001 in expected order"
fi
if [ -f "$PSTORE_ARCHIVE_DIR/seq000002_19700101T000012Z_console-ramoops-0" ] && \
   [ -f "$PSTORE_ARCHIVE_DIR/seq000003_19700101T000012Z_console-ramoops-0" ] && \
   [ -f "$PSTORE_ARCHIVE_DIR/seq000004_19700101T000012Z_console-ramoops-0" ]; then
  pass "pruning retained newest seq000002..seq000004 archives"
else
  fail "pruning did not retain newest seq000002..seq000004 archives"
fi

# 1c3. Three repeated runs against unchanged pstore files deduplicate without evicting older unique dumps
setup_pstore_case "dedup3" 4
printf 'UNIQUE_OLD_CRASH_1\n' > "$PSTORE_ARCHIVE_DIR/20240101T000001Z_console-ramoops-0"
printf 'UNIQUE_OLD_CRASH_2\n' > "$PSTORE_ARCHIVE_DIR/20240101T000002Z_dmesg-ramoops-0"
printf 'NEW_PANIC_A\n' > "$PSTORE_DIR/console-ramoops-0"
printf 'NEW_PANIC_B\n' > "$PSTORE_DIR/dmesg-ramoops-0"

harvest_pstore "$CURRENT_UID"
_rc1=$?
harvest_pstore "$CURRENT_UID"
_rc2=$?
harvest_pstore "$CURRENT_UID"
_rc3=$?
assert_eq "3-run deduplication runs all return 0" "0:0:0" "${_rc1}:${_rc2}:${_rc3}"
assert_eq "3-run deduplication keeps exact 4 unique archives" "4" "$(count_pstore_archives "$PSTORE_ARCHIVE_DIR")"
assert_file_contains "3-run deduplication retains UNIQUE_OLD_CRASH_1" "$PSTORE_ARCHIVE_DIR/20240101T000001Z_console-ramoops-0" "UNIQUE_OLD_CRASH_1"
assert_file_contains "3-run deduplication retains UNIQUE_OLD_CRASH_2" "$PSTORE_ARCHIVE_DIR/20240101T000002Z_dmesg-ramoops-0" "UNIQUE_OLD_CRASH_2"
assert_eq "3-run deduplication advances sequence only once per unique file" "2" "$(cat "$PSTORE_ARCHIVE_DIR/.pstore_seq")"
assert_eq "3-run deduplication logs harvest count only on first run" "1" "$(grep -c 'harvested 2 pstore file(s)' "$HOST_LOG")"
if [ -f "$PSTORE_DIR/console-ramoops-0" ] && [ -f "$PSTORE_DIR/dmesg-ramoops-0" ]; then
  pass "default PSTORE_CONSUME_SOURCE=0 leaves /sys/fs/pstore files intact"
else
  fail "default PSTORE_CONSUME_SOURCE=0 unexpectedly removed source files"
fi

# 1c4. Pre-existing dangling symlink at target filename triggers .1 fallback with mode 0600
setup_pstore_case "dangling" 3
_dangling_target="$TMPDIR_ROOT/dangling_target_must_not_exist"
rm -f "$_dangling_target"
_expected_dst="$PSTORE_ARCHIVE_DIR/seq000001_19700101T000012Z_console-ramoops-0"
ln -s "$_dangling_target" "$_expected_dst"
printf 'DANGLING_SAFE_PANIC\n' > "$PSTORE_DIR/console-ramoops-0"

PATH="$MOCK_DATE_BIN:$_ORIG_PATH" harvest_pstore "$CURRENT_UID"
assert_eq "dangling symlink harvest_pstore returns 0" "0" "$?"
if [ ! -e "$_dangling_target" ] && [ ! -L "$_dangling_target" ]; then
  pass "dangling symlink target was left untouched"
else
  fail "dangling symlink target was created or modified"
fi
if [ -f "${_expected_dst}.1" ] && [ ! -L "${_expected_dst}.1" ]; then
  pass "dangling symlink collision archived to .1 regular file"
else
  fail "dangling symlink collision did not create .1 regular file"
fi
assert_file_contains "dangling symlink .1 archive contains panic payload" "${_expected_dst}.1" "DANGLING_SAFE_PANIC"
assert_eq "dangling symlink .1 archive has mode 600" "600" "$(get_mode "${_expected_dst}.1")"

# 1c5. Corrupted or symlinked sequence and hash state files fail closed with diagnostics in boot_log and kmsg
setup_pstore_case "bad_seq_symlink" 3
printf 'PAYLOAD_A\n' > "$PSTORE_DIR/console-ramoops-0"
ln -s "$TMPDIR_ROOT/nowhere_seq" "$PSTORE_ARCHIVE_DIR/.pstore_seq"
if harvest_pstore "$CURRENT_UID"; then
  fail "symlinked .pstore_seq should fail closed"
else
  pass "symlinked .pstore_seq fails closed"
fi
assert_eq "symlinked .pstore_seq writes zero archive files" "0" "$(count_pstore_archives "$PSTORE_ARCHIVE_DIR")"
assert_file_contains "symlinked .pstore_seq refusal logged to deck.log" "$HOST_LOG" "[BOOT] REFUSED pstore sequence state"
assert_file_contains "symlinked .pstore_seq refusal logged to kmsg" "$KMSG" "[ghost-deck] [BOOT] REFUSED pstore sequence state"

setup_pstore_case "bad_seq_corrupt" 3
printf 'PAYLOAD_B\n' > "$PSTORE_DIR/console-ramoops-0"
printf 'not-a-number\n' > "$PSTORE_ARCHIVE_DIR/.pstore_seq"
chmod 600 "$PSTORE_ARCHIVE_DIR/.pstore_seq"
if harvest_pstore "$CURRENT_UID"; then
  fail "corrupted .pstore_seq should fail closed"
else
  pass "corrupted .pstore_seq fails closed"
fi
assert_eq "corrupted .pstore_seq writes zero archive files" "0" "$(count_pstore_archives "$PSTORE_ARCHIVE_DIR")"
assert_file_contains "corrupted .pstore_seq diagnostic logged to deck.log" "$HOST_LOG" "corrupt sequence counter"
assert_file_contains "corrupted .pstore_seq diagnostic logged to kmsg" "$KMSG" "corrupt sequence counter"

setup_pstore_case "bad_hash_symlink" 3
printf 'PAYLOAD_C\n' > "$PSTORE_DIR/console-ramoops-0"
ln -s "$TMPDIR_ROOT/nowhere_hashes" "$PSTORE_ARCHIVE_DIR/.pstore_hashes"
if harvest_pstore "$CURRENT_UID"; then
  fail "symlinked .pstore_hashes should fail closed"
else
  pass "symlinked .pstore_hashes fails closed"
fi
assert_eq "symlinked .pstore_hashes writes zero archive files" "0" "$(count_pstore_archives "$PSTORE_ARCHIVE_DIR")"
assert_file_contains "symlinked .pstore_hashes refusal logged to deck.log" "$HOST_LOG" "[BOOT] REFUSED pstore hash index"
assert_file_contains "symlinked .pstore_hashes refusal logged to kmsg" "$KMSG" "[ghost-deck] [BOOT] REFUSED pstore hash index"

setup_pstore_case "bad_hash_corrupt" 3
printf 'PAYLOAD_D\n' > "$PSTORE_DIR/console-ramoops-0"
printf 'corrupt-digest-line\n' > "$PSTORE_ARCHIVE_DIR/.pstore_hashes"
chmod 600 "$PSTORE_ARCHIVE_DIR/.pstore_hashes"
if harvest_pstore "$CURRENT_UID"; then
  fail "corrupted .pstore_hashes should fail closed"
else
  pass "corrupted .pstore_hashes fails closed"
fi
assert_eq "corrupted .pstore_hashes writes zero archive files" "0" "$(count_pstore_archives "$PSTORE_ARCHIVE_DIR")"
assert_file_contains "corrupted .pstore_hashes diagnostic logged to deck.log" "$HOST_LOG" "corrupt entry"
assert_file_contains "corrupted .pstore_hashes diagnostic logged to kmsg" "$KMSG" "corrupt entry"

# 1c6. POSIX cksum fallback when sha256sum is unavailable
setup_pstore_case "cksum_fallback" 3
NO_SHA_BIN="$TMPDIR_ROOT/no_sha_bin"
mkdir -p "$NO_SHA_BIN"
cat > "$NO_SHA_BIN/sha256sum" <<'EOF'
#!/bin/sh
exit 127
EOF
chmod 755 "$NO_SHA_BIN/sha256sum"
printf 'CKSUM_PANIC_PAYLOAD\n' > "$PSTORE_DIR/console-ramoops-0"
PATH="$NO_SHA_BIN:$_ORIG_PATH" harvest_pstore "$CURRENT_UID"
assert_eq "cksum fallback harvest_pstore returns 0" "0" "$?"
assert_file_contains "cksum fallback records cksum digest in .pstore_hashes" "$PSTORE_ARCHIVE_DIR/.pstore_hashes" "cksum:"
PATH="$NO_SHA_BIN:$_ORIG_PATH" harvest_pstore "$CURRENT_UID"
assert_eq "cksum fallback deduplicates on second run" "1" "$(count_pstore_archives "$PSTORE_ARCHIVE_DIR")"

# 1c7. Opt-in PSTORE_CONSUME_SOURCE=1 removes source only after archive and metadata sync
setup_pstore_case "consume_optin" 3
PSTORE_CONSUME_SOURCE=1
printf 'CONSUME_ME_PANIC\n' > "$PSTORE_DIR/console-ramoops-0"
harvest_pstore "$CURRENT_UID"
assert_eq "PSTORE_CONSUME_SOURCE=1 harvest returns 0" "0" "$?"
assert_eq "PSTORE_CONSUME_SOURCE=1 archived the dump" "1" "$(count_pstore_archives "$PSTORE_ARCHIVE_DIR")"
if [ ! -e "$PSTORE_DIR/console-ramoops-0" ]; then
  pass "PSTORE_CONSUME_SOURCE=1 removed source file after sync"
else
  fail "PSTORE_CONSUME_SOURCE=1 did not remove source file"
fi

# Restore original env vars for subsequent tests
CH="$_ORIG_CH"
DECK_DIR="$_ORIG_DECK_DIR"
LOG_DIR="$_ORIG_LOG_DIR"
HOST_LOG="$_ORIG_HOST_LOG"
PSTORE_ARCHIVE_DIR="$_ORIG_PSTORE_ARCHIVE_DIR"
PSTORE_DIR="$_ORIG_PSTORE_DIR"
PSTORE_MAX_FILES="$_ORIG_PSTORE_MAX_FILES"
PSTORE_CONSUME_SOURCE=0
KMSG="$_ORIG_KMSG"
PATH="$_ORIG_PATH"

# 1d. Copy-truncate rotation in boot/99-deck.sh preserves inode and caps backups at 3
: > "$HOST_LOG"
chmod 600 "$HOST_LOG"
ORIG_INODE=$(get_inode "$HOST_LOG")
_round=1
while [ "$_round" -le 5 ]; do
  boot_log "LINE_${_round}_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" "$CURRENT_UID"
  _round=$((_round + 1))
done
NEW_INODE=$(get_inode "$HOST_LOG")
assert_eq "boot/99-deck.sh copy-truncate rotation preserves deck.log inode" "$ORIG_INODE" "$NEW_INODE"
if [ -f "${HOST_LOG}.1" ] && [ -f "${HOST_LOG}.2" ] && [ -f "${HOST_LOG}.3" ]; then
  pass "boot/99-deck.sh created rotated archives .1, .2, .3"
else
  fail "boot/99-deck.sh missing expected rotated archives .1/.2/.3"
fi
if [ ! -e "${HOST_LOG}.4" ]; then
  pass "boot/99-deck.sh enforces LOG_MAX_BACKUPS=3 (no .4)"
else
  fail "boot/99-deck.sh exceeded LOG_MAX_BACKUPS=3 (.4 exists)"
fi

# 1e. Refusal messages reach /dev/kmsg when prepare_host_log or verify_chroot_paths fails
: > "$KMSG"
BAD_CH="$TMPDIR_ROOT/bad_ch"
mkdir -p "$BAD_CH/root/deck"
chmod 777 "$BAD_CH"
CH="$BAD_CH"
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"

if ! verify_chroot_paths "$CH" "$CURRENT_UID"; then
  boot_log "[BOOT] REFUSED chroot: $TRUST_ERR" "$CURRENT_UID" 2>/dev/null
fi
assert_file_contains "verify_chroot_paths refusal reaches kmsg" "$KMSG" "[ghost-deck] [BOOT] REFUSED chroot:"
assert_file_contains "prepare_host_log refusal reaches kmsg" "$KMSG" "[ghost-deck] [BOOT] REFUSED host_log:"
chmod 755 "$BAD_CH"

# 1f. Read-only or missing /dev/kmsg never fails, blocks, or leaks stderr
RO_KMSG="$TMPDIR_ROOT/ro_kmsg"
: > "$RO_KMSG"
chmod 444 "$RO_KMSG"
KMSG="$RO_KMSG"
_km_stderr=$(kmsg_log "should not fail on ro kmsg" 2>&1)
_km_rc=$?
if [ "$_km_rc" -eq 0 ] && [ -z "$_km_stderr" ]; then
  pass "kmsg_log succeeds with zero stderr when /dev/kmsg is read-only"
else
  fail "kmsg_log failed or leaked stderr when /dev/kmsg is read-only (rc=$_km_rc stderr='$_km_stderr')"
fi
KMSG="$TMPDIR_ROOT/does_not_exist_kmsg"
_km_stderr=$(kmsg_log "should not fail on missing kmsg" 2>&1)
_km_rc=$?
if [ "$_km_rc" -eq 0 ] && [ -z "$_km_stderr" ]; then
  pass "kmsg_log succeeds with zero stderr when /dev/kmsg is absent"
else
  fail "kmsg_log failed or leaked stderr when /dev/kmsg is absent (rc=$_km_rc stderr='$_km_stderr')"
fi
SYM_KMSG_TARGET="$TMPDIR_ROOT/sym_kmsg_target"
SYM_KMSG="$TMPDIR_ROOT/sym_kmsg"
: > "$SYM_KMSG_TARGET"
ln -s "$SYM_KMSG_TARGET" "$SYM_KMSG"
KMSG="$SYM_KMSG"
_km_stderr=$(kmsg_log "should not write through symlink kmsg" 2>&1)
_km_rc=$?
if [ "$_km_rc" -eq 0 ] && [ -z "$_km_stderr" ] && [ ! -s "$SYM_KMSG_TARGET" ]; then
  pass "kmsg_log skips symlink KMSG silently with zero stderr and returns 0"
else
  fail "kmsg_log wrote through, failed, or leaked stderr on symlink KMSG (rc=$_km_rc stderr='$_km_stderr')"
fi
DIR_KMSG="$TMPDIR_ROOT/dir_kmsg"
mkdir -p "$DIR_KMSG"
KMSG="$DIR_KMSG"
_km_stderr=$(kmsg_log "should not fail on directory kmsg" 2>&1)
_km_rc=$?
if [ "$_km_rc" -eq 0 ] && [ -z "$_km_stderr" ]; then
  pass "kmsg_log skips directory KMSG silently with zero stderr and returns 0"
else
  fail "kmsg_log failed or leaked stderr when KMSG is a directory (rc=$_km_rc stderr='$_km_stderr')"
fi

# 1g. KMSG="" skips writing silently; KMSG_PATH fallback only applies when KMSG=/dev/kmsg
FALLBACK_KMSG="$TMPDIR_ROOT/fallback_kmsg"
OVERRIDE_KMSG="$TMPDIR_ROOT/override_kmsg"
: > "$FALLBACK_KMSG"
: > "$OVERRIDE_KMSG"
KMSG=""
KMSG_PATH="$FALLBACK_KMSG"
_km_stderr=$(kmsg_log "should skip when KMSG is empty" 2>&1)
_km_rc=$?
if [ "$_km_rc" -eq 0 ] && [ -z "$_km_stderr" ] && [ ! -s "$FALLBACK_KMSG" ]; then
  pass "kmsg_log skips writing silently when KMSG is empty even if KMSG_PATH is set"
else
  fail "kmsg_log did not skip cleanly when KMSG is empty (rc=$_km_rc stderr='$_km_stderr')"
fi
KMSG="/dev/kmsg"
KMSG_PATH="$FALLBACK_KMSG"
_km_stderr=$(kmsg_log "fallback to KMSG_PATH message" 2>&1)
_km_rc=$?
if [ "$_km_rc" -eq 0 ] && [ -z "$_km_stderr" ]; then
  assert_file_contains "kmsg_log falls back to KMSG_PATH when KMSG=/dev/kmsg" "$FALLBACK_KMSG" "[ghost-deck] fallback to KMSG_PATH message"
else
  fail "kmsg_log failed or leaked stderr on KMSG_PATH fallback (rc=$_km_rc stderr='$_km_stderr')"
fi
: > "$FALLBACK_KMSG"
KMSG="$OVERRIDE_KMSG"
KMSG_PATH="$FALLBACK_KMSG"
_km_stderr=$(kmsg_log "KMSG override wins" 2>&1)
_km_rc=$?
if [ "$_km_rc" -eq 0 ] && [ -z "$_km_stderr" ] && [ ! -s "$FALLBACK_KMSG" ]; then
  assert_file_contains "explicit KMSG override takes precedence over KMSG_PATH" "$OVERRIDE_KMSG" "[ghost-deck] KMSG override wins"
else
  fail "explicit KMSG override did not take precedence over KMSG_PATH (rc=$_km_rc stderr='$_km_stderr')"
fi
unset KMSG_PATH

# ============================================================================
# 2. deck/deck_watchdog.sh tests (sourced with DECK_WATCHDOG_LIB_ONLY=1)
# ============================================================================
DECK_WATCHDOG_LIB_ONLY=1
# shellcheck source=../deck/deck_watchdog.sh
. "$REPO_ROOT/deck/deck_watchdog.sh"

WD_DECK="$TMPDIR_ROOT/wd_deck"
mkdir -p "$WD_DECK/logs"
chmod 700 "$WD_DECK" "$WD_DECK/logs"
DECK="$WD_DECK"
LOG_DIR="$WD_DECK/logs"
LOG="$LOG_DIR/deck.log"
LOG_MAX_BYTES=64
LOG_MAX_BACKUPS=3
KMSG="$TMPDIR_ROOT/wd_kmsg"
: > "$KMSG"

: > "$LOG"
chmod 600 "$LOG"
WD_INODE=$(get_inode "$LOG")
_r=1
while [ "$_r" -le 5 ]; do
  log_msg "WD_LINE_${_r}_BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB" "$CURRENT_UID"
  _r=$((_r + 1))
done
WD_NEW_INODE=$(get_inode "$LOG")
assert_eq "deck_watchdog.sh copy-truncate rotation preserves inode" "$WD_INODE" "$WD_NEW_INODE"
if [ -f "${LOG}.1" ] && [ -f "${LOG}.2" ] && [ -f "${LOG}.3" ] && [ ! -e "${LOG}.4" ]; then
  pass "deck_watchdog.sh rotation keeps .1-.3 and enforces max backups=3"
else
  fail "deck_watchdog.sh rotation backup files out of bounds"
fi

# Untrusted log dir falls back to kmsg
chmod 777 "$LOG_DIR"
log_msg "[SUP] REFUSED untrusted test" "$CURRENT_UID" 2>/dev/null
assert_file_contains "deck_watchdog.sh untrusted log dir falls back to kmsg" "$KMSG" "[ghost-deck] [SUP] REFUSED untrusted test"
chmod 700 "$LOG_DIR"

# ============================================================================
# 3. boot/stage2-service.sh end-to-end test with mock tools
# ============================================================================
S2_ROOT="$TMPDIR_ROOT/stage2_env"
S2_EDGE="$S2_ROOT/edge-core"
S2_CH="$S2_ROOT/linux"
S2_KMSG="$S2_ROOT/kmsg"
S2_MOUNTS="$S2_ROOT/mounts"
S2_BIN="$S2_ROOT/bin"
S2_CALLS="$S2_ROOT/chroot_calls.log"
mkdir -p "$S2_CH/root/deck/lte" "$S2_BIN"
chmod 755 "$S2_CH"
chmod 700 "$S2_CH/root" "$S2_CH/root/deck" "$S2_CH/root/deck/lte"
for _s2_script in \
  "$S2_CH/root/deck/lte/lte_watch.py" \
  "$S2_CH/root/deck/rf_collector.py" \
  "$S2_CH/root/deck/rf_watchdog.py" \
  "$S2_CH/root/deck/usb_pull.py" \
  "$S2_CH/root/deck/lte_decode.py" \
  "$S2_CH/root/deck/deck_supervisor.py" \
  "$S2_CH/root/deck/rndis_keep.py" \
  "$S2_CH/root/deck/launch_keep.sh"; do
  printf '#!/bin/sh\n' > "$_s2_script"
  chmod 700 "$_s2_script"
done
: > "$S2_KMSG"
cat > "$S2_MOUNTS" <<EOF
proc $S2_CH/proc proc rw 0 0
tmpfs $S2_CH/dev tmpfs rw 0 0
devpts $S2_CH/dev/pts devpts rw 0 0
tmpfs $S2_CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF

# Mock tools so stage2-service.sh executes completely without Android hardware or sleeping
REAL_STAT=$(command -v stat)
cat > "$S2_BIN/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
exec "$REAL_STAT" "\$@"
EOF
cat > "$S2_BIN/netstat" <<'EOF'
#!/bin/sh
printf 'tcp 0 0 127.0.0.1:8400 0.0.0.0:* LISTEN\n'
EOF
cat > "$S2_BIN/pgrep" <<'EOF'
#!/bin/sh
exit 1
EOF
cat > "$S2_BIN/pkill" <<'EOF'
#!/bin/sh
exit 0
EOF
cat > "$S2_BIN/am" <<'EOF'
#!/bin/sh
exit 0
EOF
cat > "$S2_BIN/setsid" <<'EOF'
#!/bin/sh
exec "$@"
EOF
cat > "$S2_BIN/mount" <<EOF
#!/bin/sh
if [ "\${1:-}" = "-o" ] && [ "\${2:-}" = "bind" ]; then
  printf '%s %s none rw,bind 0 0\n' "\$3" "\$4" >> "$S2_MOUNTS"
  exit 0
fi
if [ "\${1:-}" = "-o" ] && [ "\${2:-}" = "remount,ro,bind" ]; then
  _tmp="$S2_MOUNTS.tmp"
  awk -v tgt="\$3" '\$2 == tgt { \$4 = "ro,bind" } { print }' "$S2_MOUNTS" > "\$_tmp" && mv "\$_tmp" "$S2_MOUNTS"
  exit 0
fi
exit 0
EOF
cat > "$S2_BIN/chroot" <<EOF
#!/bin/sh
printf 'CHROOT:%s\n' "\$*" >> "$S2_CALLS"
printf 'DAEMON_OUT:%s\n' "\$*"
EOF
chmod 755 "$S2_BIN/stat" "$S2_BIN/netstat" "$S2_BIN/pgrep" "$S2_BIN/pkill" "$S2_BIN/am" "$S2_BIN/setsid" "$S2_BIN/mount" "$S2_BIN/chroot"

# Run stage2-service.sh when EDGE_CORE_DIR does NOT exist yet
PATH="$S2_BIN:$PATH" \
EDGE_CORE_DIR="$S2_EDGE" \
STAGE2_LOG="$S2_EDGE/stage2-boot.log" \
STAGE2_LOG_MAX_BYTES=64 \
STAGE2_LOG_MAX_BACKUPS=3 \
DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
CH="$S2_CH" \
DECK_LOG_DIR="$S2_CH/root/deck/logs" \
HOST_DECK_LOG="$S2_CH/root/deck/logs/deck.log" \
KMSG="$S2_KMSG" \
PROC_MOUNTS="$S2_MOUNTS" \
  sh "$REPO_ROOT/boot/stage2-service.sh"

# Give backgrounded mock sh -c processes a moment to flush
sleep 1

if [ -d "$S2_EDGE" ] && [ -f "$S2_EDGE/stage2-boot.log" ]; then
  pass "stage2-service.sh creates missing edge-core dir and stage2-boot.log"
else
  fail "stage2-service.sh failed to create edge-core dir or stage2-boot.log"
fi

assert_file_contains "stage2-service.sh mirrors startup to kmsg" "$S2_KMSG" "[ghost-deck] [STAGE2] [ghost-deck:stage2] stage2 service"
assert_file_contains "stage2-service.sh mirrors completion to kmsg" "$S2_KMSG" "[ghost-deck] [STAGE2] stage2 service complete"
if grep -F "99-deck:" "$S2_KMSG" >/dev/null 2>&1; then
  fail "stage2-service.sh leaked legacy 99-deck: prefix to kmsg after sourcing boot/99-deck.sh"
else
  pass "stage2-service.sh has zero legacy 99-deck: lines in kmsg"
fi

# Verify Stage 2 preserves [ghost-deck] KMSG logging on kmsg_log after sourcing boot/99-deck.sh
S2_POST_SOURCE_KMSG="$TMPDIR_ROOT/s2_post_source_kmsg"
: > "$S2_POST_SOURCE_KMSG"
_s2_ps_stderr=$(
  KMSG="$S2_POST_SOURCE_KMSG" \
  DECK_BOOT_LIB_ONLY=1 \
  sh -c '. "$1"; kmsg_log "[STAGE2] post-source kmsg check"' _ "$REPO_ROOT/boot/99-deck.sh" 2>&1
)
_s2_ps_rc=$?
if [ "$_s2_ps_rc" -eq 0 ] && [ -z "$_s2_ps_stderr" ]; then
  assert_file_contains "Stage 2 keeps [ghost-deck] KMSG logging after sourcing boot/99-deck.sh" "$S2_POST_SOURCE_KMSG" "[ghost-deck] [STAGE2] post-source kmsg check"
else
  fail "Stage 2 post-source kmsg_log failed or leaked stderr (rc=$_s2_ps_rc stderr='$_s2_ps_stderr')"
fi

S2_DECK_LOG="$S2_CH/root/deck/logs/deck.log"
for _daemon in lte/lte_watch.py rf_collector.py rf_watchdog.py usb_pull.py lte_decode.py; do
  assert_file_contains "stage2-service.sh redirects $_daemon to unified deck.log" "$S2_DECK_LOG" "$_daemon"
done

# Run stage2-service.sh a second time to verify stage2-boot.log copy-truncate rotation on startup
S2_LOG_INODE=$(get_inode "$S2_EDGE/stage2-boot.log")
PATH="$S2_BIN:$PATH" \
EDGE_CORE_DIR="$S2_EDGE" \
STAGE2_LOG="$S2_EDGE/stage2-boot.log" \
STAGE2_LOG_MAX_BYTES=64 \
STAGE2_LOG_MAX_BACKUPS=3 \
DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
CH="$S2_CH" \
DECK_LOG_DIR="$S2_CH/root/deck/logs" \
HOST_DECK_LOG="$S2_CH/root/deck/logs/deck.log" \
KMSG="$S2_KMSG" \
PROC_MOUNTS="$S2_MOUNTS" \
  sh "$REPO_ROOT/boot/stage2-service.sh"
sleep 1

S2_LOG_NEW_INODE=$(get_inode "$S2_EDGE/stage2-boot.log")
assert_eq "stage2-service.sh copy-truncate rotation preserves stage2-boot.log inode" "$S2_LOG_INODE" "$S2_LOG_NEW_INODE"
if [ -f "$S2_EDGE/stage2-boot.log.1" ]; then
  pass "stage2-service.sh rotated stage2-boot.log to .1 on startup"
else
  fail "stage2-service.sh did not rotate stage2-boot.log on startup"
fi

# 3b. Copy/chmod failure aborts truncation and symlinked .1 is refused in 99-deck.sh, stage2-service.sh, and deck_watchdog.sh
FAIL_CP_BIN="$TMPDIR_ROOT/fail_cp_bin"
FAIL_CHMOD_BIN="$TMPDIR_ROOT/fail_chmod_bin"
mkdir -p "$FAIL_CP_BIN" "$FAIL_CHMOD_BIN"
cat > "$FAIL_CP_BIN/cp" <<'EOF'
#!/bin/sh
if [ -n "${2:-}" ]; then
  printf 'PARTIAL_ENOSPC_BYTES' > "$2" 2>/dev/null || true
fi
printf 'cp: No space left on device\n' >&2
exit 1
EOF
cat > "$FAIL_CHMOD_BIN/chmod" <<'EOF'
#!/bin/sh
printf 'chmod: Operation not permitted\n' >&2
exit 1
EOF
chmod 755 "$FAIL_CP_BIN/cp" "$FAIL_CHMOD_BIN/chmod"

for _rot_script_name in 99-deck stage2-service deck_watchdog; do
  _rot_case="$TMPDIR_ROOT/rot_fail_${_rot_script_name}"
  mkdir -p "$_rot_case"
  chmod 700 "$_rot_case"
  if [ "$_rot_script_name" = "99-deck" ]; then
    _rot_src="DECK_BOOT_LIB_ONLY=1; . \"$REPO_ROOT/boot/99-deck.sh\""
  elif [ "$_rot_script_name" = "stage2-service" ]; then
    _rot_src="DECK_STAGE2_LIB_ONLY=1; . \"$REPO_ROOT/boot/stage2-service.sh\""
  else
    _rot_src="DECK_WATCHDOG_LIB_ONLY=1; . \"$REPO_ROOT/deck/deck_watchdog.sh\""
  fi

  # Simulated ENOSPC during cp leaves live deck.log untruncated, existing .1/.2 intact, and no stray .tmp file
  _flog="$_rot_case/cp_fail.log"
  printf 'CRITICAL_LIVE_PAYLOAD_%s\n' "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" > "$_flog"
  printf 'EXISTING_BACKUP_1\n' > "${_flog}.1"
  printf 'EXISTING_BACKUP_2\n' > "${_flog}.2"
  chmod 600 "$_flog" "${_flog}.1" "${_flog}.2"
  _orig_sz=$(get_size "$_flog")
  PATH="$FAIL_CP_BIN:$_ORIG_PATH" sh -c "$_rot_src; rotate_log \"$_flog\" 32 3"
  _cp_rc=$?
  _after_sz=$(get_size "$_flog")
  assert_eq "$_rot_script_name cp failure returns non-zero" "1" "$_cp_rc"
  assert_eq "$_rot_script_name cp failure leaves deck.log untruncated" "$_orig_sz" "$_after_sz"
  assert_file_contains "$_rot_script_name cp failure preserves deck.log content" "$_flog" "CRITICAL_LIVE_PAYLOAD_"
  assert_file_contains "$_rot_script_name cp failure preserves existing .1 backup" "${_flog}.1" "EXISTING_BACKUP_1"
  assert_file_contains "$_rot_script_name cp failure preserves existing .2 backup" "${_flog}.2" "EXISTING_BACKUP_2"
  if [ ! -e "${_flog}.3" ]; then
    pass "$_rot_script_name cp failure does not shift backups to .3"
  else
    fail "$_rot_script_name cp failure unexpectedly shifted backups to .3"
  fi
  _stray_cp_tmp=0
  for _tf in "${_flog}".1.tmp.*; do
    if [ -e "$_tf" ] || [ -L "$_tf" ]; then
      _stray_cp_tmp=1
    fi
  done
  assert_eq "$_rot_script_name cp failure removes stray staging .tmp file" "0" "$_stray_cp_tmp"
  if [ ! -e "${_flog}.rotate.lock" ]; then
    pass "$_rot_script_name cp failure cleans up rotate lock"
  else
    fail "$_rot_script_name cp failure left rotate lock behind"
  fi

  # Simulated chmod failure leaves live deck.log untruncated and removes staging .tmp file
  _clog="$_rot_case/chmod_fail.log"
  printf 'CHMOD_LIVE_PAYLOAD_%s\n' "BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB" > "$_clog"
  chmod 600 "$_clog"
  _c_orig_sz=$(get_size "$_clog")
  PATH="$FAIL_CHMOD_BIN:$_ORIG_PATH" sh -c "$_rot_src; rotate_log \"$_clog\" 32 3"
  _chmod_rc=$?
  _c_after_sz=$(get_size "$_clog")
  assert_eq "$_rot_script_name chmod failure returns non-zero" "1" "$_chmod_rc"
  assert_eq "$_rot_script_name chmod failure leaves deck.log untruncated" "$_c_orig_sz" "$_c_after_sz"
  if [ ! -e "${_clog}.1" ]; then
    pass "$_rot_script_name chmod failure does not install unhardened .1 backup"
  else
    fail "$_rot_script_name chmod failure created .1 backup"
  fi
  _stray_chmod_tmp=0
  for _tf in "${_clog}".1.tmp.*; do
    if [ -e "$_tf" ] || [ -L "$_tf" ]; then
      _stray_chmod_tmp=1
    fi
  done
  assert_eq "$_rot_script_name chmod failure removes stray staging .tmp file" "0" "$_stray_chmod_tmp"

  # Symlinked deck.log.1 is refused without following target or truncating deck.log
  _slog="$_rot_case/sym_b1.log"
  _canary="$_rot_case/canary.txt"
  printf 'CANARY_UNTOUCHED\n' > "$_canary"
  printf 'SYM_LIVE_PAYLOAD_%s\n' "CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC" > "$_slog"
  chmod 600 "$_slog" "$_canary"
  ln -s "$_canary" "${_slog}.1"
  _s_orig_sz=$(get_size "$_slog")
  sh -c "$_rot_src; rotate_log \"$_slog\" 32 3"
  _sym_rc=$?
  _s_after_sz=$(get_size "$_slog")
  assert_eq "$_rot_script_name symlinked .1 returns non-zero" "1" "$_sym_rc"
  assert_eq "$_rot_script_name symlinked .1 leaves deck.log untruncated" "$_s_orig_sz" "$_s_after_sz"
  assert_eq "$_rot_script_name symlinked .1 leaves canary target untouched" "CANARY_UNTOUCHED" "$(cat "$_canary")"
done

# 3c. stage2_kmsg_log guards against symlinks, directories, FIFOs, and special files
S2_KM_DIR="$TMPDIR_ROOT/s2_kmsg_guards"
mkdir -p "$S2_KM_DIR"

# Regular file KMSG receives [ghost-deck] message cleanly
S2_KM_REG="$S2_KM_DIR/regular_kmsg"
: > "$S2_KM_REG"
_s2_km_stderr=$(
  sh -c '
    DECK_STAGE2_LIB_ONLY=1
    . "$1"
    KMSG="$2"
    stage2_kmsg_log "regular file write"
  ' _ "$REPO_ROOT/boot/stage2-service.sh" "$S2_KM_REG" 2>&1
)
_s2_km_rc=$?
if [ "$_s2_km_rc" -eq 0 ] && [ -z "$_s2_km_stderr" ]; then
  assert_file_contains "stage2_kmsg_log appends to regular-file KMSG" "$S2_KM_REG" "[ghost-deck] regular file write"
else
  fail "stage2_kmsg_log failed or leaked stderr on regular-file KMSG (rc=$_s2_km_rc stderr='$_s2_km_stderr')"
fi

# Character device KMSG (/dev/null) succeeds cleanly
if [ -c /dev/null ] && [ -w /dev/null ]; then
  _s2_km_stderr=$(
    sh -c '
      DECK_STAGE2_LIB_ONLY=1
      . "$1"
      KMSG="/dev/null"
      stage2_kmsg_log "char device write"
    ' _ "$REPO_ROOT/boot/stage2-service.sh" 2>&1
  )
  _s2_km_rc=$?
  if [ "$_s2_km_rc" -eq 0 ] && [ -z "$_s2_km_stderr" ]; then
    pass "stage2_kmsg_log succeeds with zero stderr on character-device KMSG"
  else
    fail "stage2_kmsg_log failed or leaked stderr on character-device KMSG (rc=$_s2_km_rc stderr='$_s2_km_stderr')"
  fi
fi

# Symlink KMSG is skipped silently without touching decoy target
S2_KM_SYM_TARGET="$S2_KM_DIR/sym_decoy"
S2_KM_SYM="$S2_KM_DIR/sym_kmsg"
printf 'DECOY_INTACT\n' > "$S2_KM_SYM_TARGET"
ln -s "$S2_KM_SYM_TARGET" "$S2_KM_SYM"
_s2_km_stderr=$(
  sh -c '
    DECK_STAGE2_LIB_ONLY=1
    . "$1"
    KMSG="$2"
    stage2_kmsg_log "must not follow symlink"
  ' _ "$REPO_ROOT/boot/stage2-service.sh" "$S2_KM_SYM" 2>&1
)
_s2_km_rc=$?
if [ "$_s2_km_rc" -eq 0 ] && [ -z "$_s2_km_stderr" ] && [ "$(cat "$S2_KM_SYM_TARGET")" = "DECOY_INTACT" ]; then
  pass "stage2_kmsg_log skips symlink KMSG with zero stderr and leaves decoy untouched"
else
  fail "stage2_kmsg_log followed symlink, failed, or leaked stderr (rc=$_s2_km_rc stderr='$_s2_km_stderr')"
fi

# Directory KMSG is skipped silently with zero stderr
S2_KM_DIR_TARGET="$S2_KM_DIR/dir_kmsg"
mkdir -p "$S2_KM_DIR_TARGET"
_s2_km_stderr=$(
  sh -c '
    DECK_STAGE2_LIB_ONLY=1
    . "$1"
    KMSG="$2"
    stage2_kmsg_log "must not write directory"
  ' _ "$REPO_ROOT/boot/stage2-service.sh" "$S2_KM_DIR_TARGET" 2>&1
)
_s2_km_rc=$?
if [ "$_s2_km_rc" -eq 0 ] && [ -z "$_s2_km_stderr" ]; then
  pass "stage2_kmsg_log skips directory KMSG silently with zero stderr and returns 0"
else
  fail "stage2_kmsg_log failed or leaked stderr on directory KMSG (rc=$_s2_km_rc stderr='$_s2_km_stderr')"
fi

# FIFO KMSG is skipped without blocking (no reader), emitting zero stderr and returning 0
S2_KM_FIFO="$S2_KM_DIR/fifo_kmsg"
mkfifo "$S2_KM_FIFO"
if command -v timeout >/dev/null 2>&1; then
  _s2_km_stderr=$(
    timeout 2 sh -c '
      DECK_STAGE2_LIB_ONLY=1
      . "$1"
      KMSG="$2"
      stage2_kmsg_log "must not block on fifo"
    ' _ "$REPO_ROOT/boot/stage2-service.sh" "$S2_KM_FIFO" 2>&1
  )
  _s2_km_rc=$?
else
  _s2_km_stderr=$(
    sh -c '
      DECK_STAGE2_LIB_ONLY=1
      . "$1"
      KMSG="$2"
      stage2_kmsg_log "must not block on fifo"
    ' _ "$REPO_ROOT/boot/stage2-service.sh" "$S2_KM_FIFO" 2>&1
  )
  _s2_km_rc=$?
fi
if [ "$_s2_km_rc" -eq 0 ] && [ -z "$_s2_km_stderr" ]; then
  pass "stage2_kmsg_log skips FIFO KMSG without blocking, zero stderr, returns 0"
else
  fail "stage2_kmsg_log blocked, failed, or leaked stderr on FIFO KMSG (rc=$_s2_km_rc stderr='$_s2_km_stderr')"
fi

# Empty, missing, and read-only KMSG paths skip silently and return 0
S2_KM_RO="$S2_KM_DIR/ro_kmsg"
: > "$S2_KM_RO"
chmod 444 "$S2_KM_RO"
for _s2_km_case in "empty:" "missing:$S2_KM_DIR/does_not_exist" "readonly:$S2_KM_RO"; do
  _s2_km_label=$(printf '%s' "$_s2_km_case" | cut -d':' -f1)
  _s2_km_path=$(printf '%s' "$_s2_km_case" | cut -d':' -f2-)
  _s2_km_stderr=$(
    sh -c '
      DECK_STAGE2_LIB_ONLY=1
      . "$1"
      KMSG="$2"
      stage2_kmsg_log "should skip quietly"
    ' _ "$REPO_ROOT/boot/stage2-service.sh" "$_s2_km_path" 2>&1
  )
  _s2_km_rc=$?
  if [ "$_s2_km_rc" -eq 0 ] && [ -z "$_s2_km_stderr" ]; then
    pass "stage2_kmsg_log skips $_s2_km_label KMSG silently with zero stderr and returns 0"
  else
    fail "stage2_kmsg_log failed or leaked stderr on $_s2_km_label KMSG (rc=$_s2_km_rc stderr='$_s2_km_stderr')"
  fi
done

# ============================================================================
# 4. Static check: zero active /data/local/deck.log references in target files
# ============================================================================
for _target in \
  boot/stage2-service.sh \
  deck/deck_supervisor.py \
  deck/launch_loggers.sh \
  deck/launch_keep.sh \
  deck/deck_server.py \
  README.md; do
  if grep -F "/data/local/deck.log" "$REPO_ROOT/$_target" >/dev/null 2>&1; then
    fail "$_target still contains /data/local/deck.log"
  else
    pass "$_target has zero references to /data/local/deck.log"
  fi
done

# ============================================================================
# 5. Boot rotate_log hardening regressions (99-deck.sh, stage2-service.sh, bcb_hygiene.sh)
# ============================================================================
RL_TEST_ROOT="$TMPDIR_ROOT/rotate_log_hardening"
mkdir -p "$RL_TEST_ROOT/bin_nonnum_date" "$RL_TEST_ROOT/bin_fail_date" "$RL_TEST_ROOT/bin_fail_cp" "$RL_TEST_ROOT/bin_fail_chmod"

cat > "$RL_TEST_ROOT/bin_nonnum_date/date" <<'EOF'
#!/bin/sh
printf '19700101T000012Z\n'
EOF
cat > "$RL_TEST_ROOT/bin_fail_date/date" <<'EOF'
#!/bin/sh
exit 1
EOF
cat > "$RL_TEST_ROOT/bin_fail_cp/cp" <<'EOF'
#!/bin/sh
if [ -n "${2:-}" ]; then
  printf 'PARTIAL_COPY' > "$2" 2>/dev/null || true
fi
exit 1
EOF
cat > "$RL_TEST_ROOT/bin_fail_chmod/chmod" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 \
  "$RL_TEST_ROOT/bin_nonnum_date/date" \
  "$RL_TEST_ROOT/bin_fail_date/date" \
  "$RL_TEST_ROOT/bin_fail_cp/cp" \
  "$RL_TEST_ROOT/bin_fail_chmod/chmod"

_run_boot_rotate_case() {
  _rb_label="$1"
  _rb_load_cmd="$2"
  _rb_rot_fn="${3:-rotate_log}"
  _rb_rel_fn="${4:-_release_rotate_lock}"
  _rb_case_dir="$RL_TEST_ROOT/$_rb_label"
  mkdir -p "$_rb_case_dir"

  # 5a. Non-numeric date +%s does not abort and still rotates cleanly
  _rb_log="$_rb_case_dir/nonnum.log"
  printf 'NONNUM_PAYLOAD_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n' > "$_rb_log"
  PATH="$RL_TEST_ROOT/bin_nonnum_date:$_ORIG_PATH" sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 30 1" _ "$_rb_log"
  assert_eq "$_rb_label: non-numeric date +%s returns 0" "0" "$?"
  assert_file_contains "$_rb_label: non-numeric date +%s creates .1 backup" "${_rb_log}.1" "NONNUM_PAYLOAD_"
  assert_eq "$_rb_label: non-numeric date +%s truncates active log" "0" "$(wc -c < "$_rb_log" | tr -d '[:space:]')"
  if [ ! -e "${_rb_log}.rotate.lock" ]; then
    pass "$_rb_label: non-numeric date +%s releases lock"
  else
    fail "$_rb_label: non-numeric date +%s left lock behind"
  fi

  # 5b. Failing date +%s under an active lock exits bounded without reclaiming lock
  _rb_lock_log="$_rb_case_dir/locked.log"
  printf 'LOCKED_PAYLOAD_BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB\n' > "$_rb_lock_log"
  mkdir -p "${_rb_lock_log}.rotate.lock"
  printf '%s 1\n' "$$" > "${_rb_lock_log}.rotate.lock/owner"
  if command -v timeout >/dev/null 2>&1; then
    PATH="$RL_TEST_ROOT/bin_fail_date:$_ORIG_PATH" timeout 5 sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 1 1" _ "$_rb_lock_log"
    _rb_rc=$?
  else
    PATH="$RL_TEST_ROOT/bin_fail_date:$_ORIG_PATH" sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 1 1" _ "$_rb_lock_log"
    _rb_rc=$?
  fi
  assert_eq "$_rb_label: failing date +%s under active lock exits 0 within timeout" "0" "$_rb_rc"
  if [ -d "${_rb_lock_log}.rotate.lock" ] && [ -f "${_rb_lock_log}.rotate.lock/owner" ]; then
    pass "$_rb_label: failing date +%s does not reclaim active lock"
  else
    fail "$_rb_label: failing date +%s unexpectedly reclaimed active lock"
  fi
  assert_file_contains "$_rb_label: failing date +%s under active lock preserves active log" "$_rb_lock_log" "LOCKED_PAYLOAD_"
  rm -rf "${_rb_lock_log}.rotate.lock"

  # 5c. Failing cp returns 1, preserves active log, removes partial temp/backup, and releases lock
  _rb_cp_log="$_rb_case_dir/fail_cp.log"
  printf 'KEEP_ME_ON_CP_FAIL_CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC\n' > "$_rb_cp_log"
  PATH="$RL_TEST_ROOT/bin_fail_cp:$_ORIG_PATH" sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 30 1" _ "$_rb_cp_log"
  assert_eq "$_rb_label: failing cp returns 1" "1" "$?"
  assert_file_contains "$_rb_label: failing cp preserves active log contents" "$_rb_cp_log" "KEEP_ME_ON_CP_FAIL_"
  if [ ! -e "${_rb_cp_log}.1" ]; then
    pass "$_rb_label: failing cp removes partial .1 backup"
  else
    fail "$_rb_label: failing cp left partial .1 backup behind"
  fi
  _rb_stray_tmp=0
  for _rb_tf in "${_rb_cp_log}".1.tmp.*; do
    if [ -e "$_rb_tf" ] || [ -L "$_rb_tf" ]; then
      _rb_stray_tmp=1
    fi
  done
  assert_eq "$_rb_label: failing cp removes partial staging .tmp file" "0" "$_rb_stray_tmp"
  if [ ! -e "${_rb_cp_log}.rotate.lock" ]; then
    pass "$_rb_label: failing cp releases lock"
  else
    fail "$_rb_label: failing cp left lock behind"
  fi

  # 5d. Failing chmod after cp returns 1, leaves active log untruncated, does not install .1, and releases lock
  _rb_chmod_log="$_rb_case_dir/fail_chmod.log"
  printf 'CHMOD_FAIL_OK_DDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD\n' > "$_rb_chmod_log"
  PATH="$RL_TEST_ROOT/bin_fail_chmod:$_ORIG_PATH" sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 30 1" _ "$_rb_chmod_log"
  assert_eq "$_rb_label: failing chmod after cp returns 1" "1" "$?"
  assert_file_contains "$_rb_label: failing chmod after cp preserves active log" "$_rb_chmod_log" "CHMOD_FAIL_OK_"
  if [ ! -e "${_rb_chmod_log}.1" ]; then
    pass "$_rb_label: failing chmod after cp does not install unhardened .1 backup"
  else
    fail "$_rb_label: failing chmod after cp installed unhardened .1 backup"
  fi
  if [ ! -e "${_rb_chmod_log}.rotate.lock" ]; then
    pass "$_rb_label: failing chmod after cp releases lock"
  else
    fail "$_rb_label: failing chmod after cp left lock behind"
  fi

  # 5e. Forward wall-clock step does not trigger premature lock reclamation
  _rb_fwd_log="$_rb_case_dir/fwd_clock.log"
  printf 'FWD_CLOCK_PAYLOAD_EEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEE\n' > "$_rb_fwd_log"
  mkdir -p "${_rb_fwd_log}.rotate.lock"
  _rb_mono_now=$(awk '{split($1,a,"."); print a[1]}' /proc/uptime 2>/dev/null || echo 100)
  printf '%s %s fwd_live_tok\n' "$$" "$_rb_mono_now" > "${_rb_fwd_log}.rotate.lock/owner"
  touch -t 202001010000 "${_rb_fwd_log}.rotate.lock" 2>/dev/null || true
  mkdir -p "$RL_TEST_ROOT/bin_future_date"
  cat > "$RL_TEST_ROOT/bin_future_date/date" <<'EOF'
#!/bin/sh
printf '2000000000\n'
EOF
  chmod 755 "$RL_TEST_ROOT/bin_future_date/date"
  PATH="$RL_TEST_ROOT/bin_future_date:$_ORIG_PATH" sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 30 0" _ "$_rb_fwd_log"
  assert_eq "$_rb_label: forward wall-clock step returns 0 without wedging" "0" "$?"
  if [ -d "${_rb_fwd_log}.rotate.lock" ] && [ -f "${_rb_fwd_log}.rotate.lock/owner" ]; then
    pass "$_rb_label: forward wall-clock step does not reclaim active lock"
  else
    fail "$_rb_label: forward wall-clock step prematurely reclaimed active lock"
  fi
  assert_file_contains "$_rb_label: forward wall-clock step preserves active log" "$_rb_fwd_log" "FWD_CLOCK_PAYLOAD_"
  rm -rf "${_rb_fwd_log}.rotate.lock"

  # 5f. Backward clock step with dead PID and future timestamp reclaims immediately
  _rb_dead_log="$_rb_case_dir/bwd_dead.log"
  printf 'DEAD_PID_PAYLOAD_FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF\n' > "$_rb_dead_log"
  mkdir -p "${_rb_dead_log}.rotate.lock"
  printf '999999 999999999 dead_tok\n' > "${_rb_dead_log}.rotate.lock/owner"
  _rb_t0=$(awk '{split($1,a,"."); print a[1]}' /proc/uptime 2>/dev/null || echo 0)
  sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 30 5" _ "$_rb_dead_log"
  _rb_dead_rc=$?
  _rb_t1=$(awk '{split($1,a,"."); print a[1]}' /proc/uptime 2>/dev/null || echo 0)
  assert_eq "$_rb_label: dead PID with future ts returns 0" "0" "$_rb_dead_rc"
  assert_file_contains "$_rb_label: dead PID with future ts creates .1 backup" "${_rb_dead_log}.1" "DEAD_PID_PAYLOAD_"
  assert_eq "$_rb_label: dead PID with future ts truncates active log" "0" "$(wc -c < "$_rb_dead_log" | tr -d '[:space:]')"
  if [ ! -e "${_rb_dead_log}.rotate.lock" ]; then
    pass "$_rb_label: dead PID with future ts cleans up lock"
  else
    fail "$_rb_label: dead PID with future ts left lock behind"
  fi
  if [ $((_rb_t1 - _rb_t0)) -le 2 ]; then
    pass "$_rb_label: dead PID reclaimed immediately without full wait timeout"
  else
    fail "$_rb_label: dead PID reclaim stalled ($((_rb_t1 - _rb_t0))s)"
  fi

  # 5g. Zombie PID owner is detected via /proc/<pid>/stat and reclaimed immediately
  _rb_zmb_log="$_rb_case_dir/zombie.log"
  _rb_zmb_proc="$_rb_case_dir/fake_proc"
  mkdir -p "$_rb_zmb_proc/$$"
  printf '%s (sh) Z 1 1 1 0 -1 0 0 0 0 0\n' "$$" > "$_rb_zmb_proc/$$/stat"
  printf 'ZOMBIE_PID_PAYLOAD_GGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGGG\n' > "$_rb_zmb_log"
  mkdir -p "${_rb_zmb_log}.rotate.lock"
  printf '%s 999999999 zombie_tok\n' "$$" > "${_rb_zmb_log}.rotate.lock/owner"
  LOG_ROTATE_PROC_ROOT="$_rb_zmb_proc" sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 30 5" _ "$_rb_zmb_log"
  assert_eq "$_rb_label: zombie PID lock returns 0" "0" "$?"
  assert_file_contains "$_rb_label: zombie PID lock rotates to .1 backup" "${_rb_zmb_log}.1" "ZOMBIE_PID_PAYLOAD_"
  assert_eq "$_rb_label: zombie PID lock truncates active log" "0" "$(wc -c < "$_rb_zmb_log" | tr -d '[:space:]')"
  if [ ! -e "${_rb_zmb_log}.rotate.lock" ]; then
    pass "$_rb_label: zombie PID lock removed after rotation"
  else
    fail "$_rb_label: zombie PID lock left behind"
  fi

  # 5h. Ownership-verified release leaves foreign lock and symlinked owner untouched
  _rb_own_lock="$_rb_case_dir/own.log.rotate.lock"
  mkdir -p "$_rb_own_lock"
  printf '%s 100 foreign_tok_b\n' "$$" > "$_rb_own_lock/owner"
  sh -c "$_rb_load_cmd; $_rb_rel_fn \"\$1\" \"\$2\" \"old_tok_a\"" _ "$_rb_own_lock" "$$"
  if [ -d "$_rb_own_lock" ] && [ -f "$_rb_own_lock/owner" ]; then
    pass "$_rb_label: mismatched token release leaves foreign lock intact"
  else
    fail "$_rb_label: mismatched token release deleted foreign lock"
  fi
  assert_file_contains "$_rb_label: mismatched token release preserves foreign owner file" "$_rb_own_lock/owner" "foreign_tok_b"
  # Symlinked owner file also refused
  rm -f "$_rb_own_lock/owner"
  printf '%s 100 old_tok_a\n' "$$" > "$_rb_case_dir/decoy_owner"
  ln -s "$_rb_case_dir/decoy_owner" "$_rb_own_lock/owner"
  sh -c "$_rb_load_cmd; $_rb_rel_fn \"\$1\" \"\$2\" \"old_tok_a\"" _ "$_rb_own_lock" "$$"
  if [ -d "$_rb_own_lock" ] && [ -f "$_rb_case_dir/decoy_owner" ]; then
    pass "$_rb_label: symlinked owner file refused on release"
  else
    fail "$_rb_label: symlinked owner file was removed on release"
  fi
  rm -rf "$_rb_own_lock" "$_rb_case_dir/decoy_owner"

  # 5i. Unreadable /proc/uptime under active live lock falls back to bounded steps without deleting lock
  _rb_noup_log="$_rb_case_dir/no_uptime.log"
  printf 'NO_UPTIME_PAYLOAD_HHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHHH\n' > "$_rb_noup_log"
  mkdir -p "${_rb_noup_log}.rotate.lock"
  printf '%s 100 live_tok_noup\n' "$$" > "${_rb_noup_log}.rotate.lock/owner"
  if command -v timeout >/dev/null 2>&1; then
    LOG_ROTATE_PROC_UPTIME="/nonexistent/proc/uptime" timeout 5 sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 1 1" _ "$_rb_noup_log"
    _rb_noup_rc=$?
  else
    LOG_ROTATE_PROC_UPTIME="/nonexistent/proc/uptime" sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 1 1" _ "$_rb_noup_log"
    _rb_noup_rc=$?
  fi
  assert_eq "$_rb_label: unreadable /proc/uptime under live lock exits 0 bounded" "0" "$_rb_noup_rc"
  if [ -d "${_rb_noup_log}.rotate.lock" ] && [ -f "${_rb_noup_log}.rotate.lock/owner" ]; then
    pass "$_rb_label: unreadable /proc/uptime respects live lock"
  else
    fail "$_rb_label: unreadable /proc/uptime deleted live lock"
  fi
  rm -rf "${_rb_noup_log}.rotate.lock"

  # 5j. Owner file records 4 fields "<pid> <monotonic_sec> <token> <boot_id>" with mode 0600
  #     (and writes "-" when boot_id is unreadable)
  _rb_fmt_boot="$_rb_case_dir/boot_id_fmt"
  printf 'aaaa1111-bbbb-cccc-dddd-eeee22223333\n' > "$_rb_fmt_boot"
  _rb_fmt_up="$_rb_case_dir/uptime_fmt"
  printf '42.50 20.00\n' > "$_rb_fmt_up"
  _rb_fmt_log="$_rb_case_dir/owner_fmt.log"
  printf 'OWNER_FMT_PAYLOAD_IIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIIII\n' > "$_rb_fmt_log"
  _rb_fmt_cap="$_rb_case_dir/owner_fmt_captured"
  _rb_fmt_mode_cap="$_rb_case_dir/owner_mode_captured"
  mkdir -p "$RL_TEST_ROOT/bin_cap_owner"
  cat > "$RL_TEST_ROOT/bin_cap_owner/cp" <<'EOF'
#!/bin/sh
if [ -n "$CAP_OWNER_LOCK" ] && [ -f "$CAP_OWNER_LOCK/owner" ]; then
  cat "$CAP_OWNER_LOCK/owner" > "$CAP_OWNER_OUT"
  stat -c %a "$CAP_OWNER_LOCK/owner" > "$CAP_OWNER_MODE" 2>/dev/null || true
fi
exec /bin/cp "$@"
EOF
  chmod 755 "$RL_TEST_ROOT/bin_cap_owner/cp"
  rm -f "$_rb_fmt_cap" "$_rb_fmt_mode_cap"
  CAP_OWNER_LOCK="${_rb_fmt_log}.rotate.lock" CAP_OWNER_OUT="$_rb_fmt_cap" CAP_OWNER_MODE="$_rb_fmt_mode_cap" \
    LOG_ROTATE_PROC_BOOT_ID="$_rb_fmt_boot" LOG_ROTATE_PROC_UPTIME="$_rb_fmt_up" \
    PATH="$RL_TEST_ROOT/bin_cap_owner:$_ORIG_PATH" \
    sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 30 1" _ "$_rb_fmt_log"
  assert_eq "$_rb_label: 4-field owner capture rotation returns 0" "0" "$?"
  _rb_c_pid=""; _rb_c_mono=""; _rb_c_tok=""; _rb_c_bid=""; _rb_c_extra=""
  read -r _rb_c_pid _rb_c_mono _rb_c_tok _rb_c_bid _rb_c_extra < "$_rb_fmt_cap" 2>/dev/null || true
  assert_eq "$_rb_label: 4-field owner records monotonic uptime" "42" "$_rb_c_mono"
  assert_eq "$_rb_label: 4-field owner records boot_id" "aaaa1111-bbbb-cccc-dddd-eeee22223333" "$_rb_c_bid"
  assert_eq "$_rb_label: 4-field owner has no extra fields" "" "$_rb_c_extra"
  if [ -n "$_rb_c_tok" ]; then
    pass "$_rb_label: 4-field owner records non-empty token"
  else
    fail "$_rb_label: 4-field owner missing token"
  fi
  if [ -s "$_rb_fmt_mode_cap" ]; then
    assert_eq "$_rb_label: 4-field owner file mode is 600" "600" "$(tr -d '[:space:]' < "$_rb_fmt_mode_cap")"
  fi

  # Unreadable boot_id writes "-" as 4th field
  _rb_dash_log="$_rb_case_dir/owner_dash.log"
  printf 'OWNER_DASH_PAYLOAD_JJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJJ\n' > "$_rb_dash_log"
  rm -f "$_rb_fmt_cap" "$_rb_fmt_mode_cap"
  CAP_OWNER_LOCK="${_rb_dash_log}.rotate.lock" CAP_OWNER_OUT="$_rb_fmt_cap" CAP_OWNER_MODE="$_rb_fmt_mode_cap" \
    LOG_ROTATE_PROC_BOOT_ID="/nonexistent/boot_id" LOG_ROTATE_PROC_UPTIME="$_rb_fmt_up" \
    PATH="$RL_TEST_ROOT/bin_cap_owner:$_ORIG_PATH" \
    sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 30 1" _ "$_rb_dash_log"
  assert_eq "$_rb_label: unreadable boot_id rotation returns 0" "0" "$?"
  _rb_d_pid=""; _rb_d_mono=""; _rb_d_tok=""; _rb_d_bid=""; _rb_d_extra=""
  read -r _rb_d_pid _rb_d_mono _rb_d_tok _rb_d_bid _rb_d_extra < "$_rb_fmt_cap" 2>/dev/null || true
  assert_eq "$_rb_label: unreadable boot_id writes '-' as 4th field" "-" "$_rb_d_bid"

  # 5k. Prior-boot lock with different boot_id and reused live PID reclaims immediately even when owner_mono < cur_mono
  _rb_early_log="$_rb_case_dir/early_boot_crash.log"
  printf 'EARLY_BOOT_CRASH_KKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKKK\n' > "$_rb_early_log"
  _rb_cur_boot="$_rb_case_dir/cur_boot_id"
  printf '22222222-2222-2222-2222-222222222222\n' > "$_rb_cur_boot"
  _rb_cur_up="$_rb_case_dir/cur_uptime_15"
  printf '15.00 10.00\n' > "$_rb_cur_up"
  mkdir -p "${_rb_early_log}.rotate.lock"
  printf '%s 10 prior_tok 11111111-1111-1111-1111-111111111111\n' "$$" > "${_rb_early_log}.rotate.lock/owner"
  _rb_et0=$(awk '{split($1,a,"."); print a[1]}' /proc/uptime 2>/dev/null || echo 0)
  LOG_ROTATE_PROC_BOOT_ID="$_rb_cur_boot" LOG_ROTATE_PROC_UPTIME="$_rb_cur_up" \
    sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 30 5" _ "$_rb_early_log"
  _rb_early_rc=$?
  _rb_et1=$(awk '{split($1,a,"."); print a[1]}' /proc/uptime 2>/dev/null || echo 0)
  assert_eq "$_rb_label: prior-boot boot_id mismatch returns 0" "0" "$_rb_early_rc"
  assert_file_contains "$_rb_label: prior-boot boot_id mismatch rotates to .1" "${_rb_early_log}.1" "EARLY_BOOT_CRASH_"
  assert_eq "$_rb_label: prior-boot boot_id mismatch truncates active log" "0" "$(wc -c < "$_rb_early_log" | tr -d '[:space:]')"
  if [ ! -e "${_rb_early_log}.rotate.lock" ]; then
    pass "$_rb_label: prior-boot boot_id mismatch cleans up lock"
  else
    fail "$_rb_label: prior-boot boot_id mismatch left lock behind"
  fi
  if [ $((_rb_et1 - _rb_et0)) -le 1 ]; then
    pass "$_rb_label: prior-boot boot_id mismatch reclaimed immediately"
  else
    fail "$_rb_label: prior-boot boot_id mismatch stalled ($((_rb_et1 - _rb_et0))s)"
  fi

  # 5l. Prior-boot 3-field lock (no boot_id) with owner_mono > cur_mono + 1 and reused live PID reclaims immediately
  _rb_mreset_log="$_rb_case_dir/mono_reset.log"
  printf 'MONO_RESET_PAYLOAD_LLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLLL\n' > "$_rb_mreset_log"
  mkdir -p "${_rb_mreset_log}.rotate.lock"
  printf '%s 86400 prior_3field_tok\n' "$$" > "${_rb_mreset_log}.rotate.lock/owner"
  touch -t 202001010000 "${_rb_mreset_log}.rotate.lock" 2>/dev/null || true
  _rb_mt0=$(awk '{split($1,a,"."); print a[1]}' /proc/uptime 2>/dev/null || echo 0)
  LOG_ROTATE_PROC_UPTIME="$_rb_cur_up" \
    sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 30 5" _ "$_rb_mreset_log"
  _rb_mreset_rc=$?
  _rb_mt1=$(awk '{split($1,a,"."); print a[1]}' /proc/uptime 2>/dev/null || echo 0)
  assert_eq "$_rb_label: 3-field monotonic regression returns 0" "0" "$_rb_mreset_rc"
  assert_file_contains "$_rb_label: 3-field monotonic regression rotates to .1" "${_rb_mreset_log}.1" "MONO_RESET_PAYLOAD_"
  assert_eq "$_rb_label: 3-field monotonic regression truncates active log" "0" "$(wc -c < "$_rb_mreset_log" | tr -d '[:space:]')"
  if [ ! -e "${_rb_mreset_log}.rotate.lock" ]; then
    pass "$_rb_label: 3-field monotonic regression cleans up lock"
  else
    fail "$_rb_label: 3-field monotonic regression left lock behind"
  fi
  if [ $((_rb_mt1 - _rb_mt0)) -le 1 ]; then
    pass "$_rb_label: 3-field monotonic regression reclaimed immediately"
  else
    fail "$_rb_label: 3-field monotonic regression stalled ($((_rb_mt1 - _rb_mt0))s)"
  fi

  # 5m. Same-boot active lock with matching boot_id and owner_mono == cur_mono + 1 is respected
  _rb_skew_log="$_rb_case_dir/skew_1s.log"
  printf 'SKEW_1S_PAYLOAD_MMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMMM\n' > "$_rb_skew_log"
  mkdir -p "${_rb_skew_log}.rotate.lock"
  printf '%s 16 same_boot_tok 22222222-2222-2222-2222-222222222222\n' "$$" > "${_rb_skew_log}.rotate.lock/owner"
  touch -t 202001010000 "${_rb_skew_log}.rotate.lock" 2>/dev/null || true
  LOG_ROTATE_PROC_BOOT_ID="$_rb_cur_boot" LOG_ROTATE_PROC_UPTIME="$_rb_cur_up" \
    sh -c "$_rb_load_cmd; $_rb_rot_fn \"\$1\" 32 3 30 0" _ "$_rb_skew_log"
  assert_eq "$_rb_label: same-boot 1s skew returns 0" "0" "$?"
  if [ -d "${_rb_skew_log}.rotate.lock" ] && [ -f "${_rb_skew_log}.rotate.lock/owner" ]; then
    pass "$_rb_label: same-boot 1s skew lock is respected"
  else
    fail "$_rb_label: same-boot 1s skew lock was prematurely reclaimed"
  fi
  assert_file_contains "$_rb_label: same-boot 1s skew preserves active log" "$_rb_skew_log" "SKEW_1S_PAYLOAD_"
  rm -rf "${_rb_skew_log}.rotate.lock"

  # 5n. Ownership-verified release tolerates 4th boot_id field
  _rb_own4_lock="$_rb_case_dir/own4.log.rotate.lock"
  mkdir -p "$_rb_own4_lock"
  printf '%s 100 tok_match_4 22222222-2222-2222-2222-222222222222\n' "$$" > "$_rb_own4_lock/owner"
  sh -c "$_rb_load_cmd; $_rb_rel_fn \"\$1\" \"\$2\" \"tok_match_4\"" _ "$_rb_own4_lock" "$$"
  if [ ! -e "$_rb_own4_lock" ]; then
    pass "$_rb_label: 4-field matching ownership release removes lock"
  else
    fail "$_rb_label: 4-field matching ownership release left lock behind"
    rm -rf "$_rb_own4_lock"
  fi
}

_run_boot_rotate_case "99_deck" "DECK_BOOT_LIB_ONLY=1; . \"$REPO_ROOT/boot/99-deck.sh\""
_run_boot_rotate_case "stage2_service" "DECK_STAGE2_LIB_ONLY=1; . \"$REPO_ROOT/boot/stage2-service.sh\""
_run_boot_rotate_case "bcb_hygiene" "BCB_HYGIENE_LIB_ONLY=1; BCB_BOOT_LIB=/nonexistent; . \"$REPO_ROOT/boot/bcb_hygiene.sh\"" "rotate_log" "_bcb_release_rotate_lock"
_run_boot_rotate_case "deck_watchdog" "DECK_WATCHDOG_LIB_ONLY=1; . \"$REPO_ROOT/deck/deck_watchdog.sh\"" "rotate_log" "_release_rotate_lock"
_run_boot_rotate_case "a506_zap_pil" "LIB_ONLY=1; . \"$REPO_ROOT/boot/10-a506-zap-pil.sh\"" "pil_rotate_log" "_pil_release_rotate_lock"

# ============================================================================
# 6. Permissive-umask (0000, 0002) host log creation regressions
# ============================================================================
UMASK_TEST_ROOT="$TMPDIR_ROOT/umask_host_log"
mkdir -p "$UMASK_TEST_ROOT"

for _um in 0000 0002; do
  _um_case="$UMASK_TEST_ROOT/um_${_um}"
  mkdir -p "$_um_case/ch/root/deck" "$_um_case/pstore"
  chmod 755 "$_um_case/ch"
  chmod 700 "$_um_case/ch/root" "$_um_case/ch/root/deck"
  : > "$_um_case/kmsg"
  printf 'UMASK_PANIC_DUMP_%s\n' "$_um" > "$_um_case/pstore/console-ramoops-0"

  # 6a. boot_log, prepare_host_log, repeated boot_log, and harvest_pstore under permissive umask
  _um_out=$(
    sh -c '
      umask "$1"
      _expected_um=$(umask)
      DECK_BOOT_LIB_ONLY=1
      . "$2"
      CH="$3"
      DECK_DIR="$CH/root/deck"
      LOG_DIR="$DECK_DIR/logs"
      HOST_LOG="$LOG_DIR/deck.log"
      PSTORE_ARCHIVE_DIR="$LOG_DIR/pstore"
      PSTORE_DIR="$4"
      PSTORE_MAX_FILES=3
      PSTORE_CONSUME_SOURCE=0
      LOG_MAX_BYTES=65536
      LOG_MAX_BACKUPS=3
      KMSG="$5"
      DECK_EXPECTED_UID="$6"

      boot_log "first_boot_msg_$1" "$6"
      _rc_first=$?
      _um_after_boot_log=$(umask)
      _mode_first=$(get_mode "$HOST_LOG" 2>/dev/null || echo missing)
      prepare_host_log "$6"
      _rc_phl=$?
      boot_log "second_boot_msg_$1" "$6"
      _rc_second=$?
      harvest_pstore "$6"
      _rc_pstore=$?
      _mode_final=$(get_mode "$HOST_LOG" 2>/dev/null || echo missing)
      printf "%s|%s|%s|%s|%s|%s|%s|%s\n" \
        "$_expected_um" "$_um_after_boot_log" "$_rc_first" "$_mode_first" \
        "$_rc_phl" "$_rc_second" "$_rc_pstore" "$_mode_final"
    ' _ "$_um" "$REPO_ROOT/boot/99-deck.sh" "$_um_case/ch" "$_um_case/pstore" "$_um_case/kmsg" "$CURRENT_UID"
  )
  _um_exp=$(printf '%s' "$_um_out" | cut -d'|' -f1)
  _um_got=$(printf '%s' "$_um_out" | cut -d'|' -f2)
  _um_rc1=$(printf '%s' "$_um_out" | cut -d'|' -f3)
  _um_m1=$(printf '%s' "$_um_out" | cut -d'|' -f4)
  _um_phl=$(printf '%s' "$_um_out" | cut -d'|' -f5)
  _um_rc2=$(printf '%s' "$_um_out" | cut -d'|' -f6)
  _um_ps=$(printf '%s' "$_um_out" | cut -d'|' -f7)
  _um_mf=$(printf '%s' "$_um_out" | cut -d'|' -f8)
  _um_log="$_um_case/ch/root/deck/logs/deck.log"

  assert_eq "umask $_um: boot_log preserves caller umask" "$_um_exp" "$_um_got"
  assert_eq "umask $_um: first boot_log returns 0" "0" "$_um_rc1"
  assert_eq "umask $_um: boot_log creates missing deck.log with mode 600" "600" "$_um_m1"
  assert_eq "umask $_um: prepare_host_log succeeds after boot_log" "0" "$_um_phl"
  assert_eq "umask $_um: repeated boot_log returns 0" "0" "$_um_rc2"
  assert_eq "umask $_um: harvest_pstore succeeds after boot_log" "0" "$_um_ps"
  assert_eq "umask $_um: deck.log remains mode 600 after repeated writes and pstore harvest" "600" "$_um_mf"
  assert_file_contains "umask $_um: deck.log contains first boot_log message" "$_um_log" "first_boot_msg_${_um}"
  assert_file_contains "umask $_um: deck.log contains second boot_log message" "$_um_log" "second_boot_msg_${_um}"
  assert_file_contains "umask $_um: deck.log contains harvest_pstore message" "$_um_log" "[BOOT] harvested 1 pstore file(s)"

  # 6b. _s2_log under permissive umask creates mode 600 deck.log, preserves umask, allows repeated writes
  _s2um_case="$UMASK_TEST_ROOT/s2_um_${_um}"
  mkdir -p "$_s2um_case/ch/root/deck"
  chmod 755 "$_s2um_case/ch"
  chmod 700 "$_s2um_case/ch/root" "$_s2um_case/ch/root/deck"
  : > "$_s2um_case/kmsg"

  _s2um_out=$(
    sh -c '
      umask "$1"
      _expected_um=$(umask)
      DECK_STAGE2_LIB_ONLY=1
      . "$2"
      DECK_BOOT_LIB_ONLY=1
      . "$3"
      _s2_lib_loaded=1
      CH="$4"
      DECK_DIR="$CH/root/deck"
      LOG_DIR="$DECK_DIR/logs"
      HOST_LOG="$LOG_DIR/deck.log"
      KMSG="$5"
      DECK_EXPECTED_UID="$6"

      _s2_log "s2_first_msg_$1" >/dev/null
      _um_after=$(umask)
      _mode_first=$(get_mode "$HOST_LOG" 2>/dev/null || echo missing)
      prepare_host_log "$6"
      _rc_phl=$?
      _s2_log "s2_second_msg_$1" >/dev/null
      _mode_second=$(get_mode "$HOST_LOG" 2>/dev/null || echo missing)
      printf "%s|%s|%s|%s|%s\n" "$_expected_um" "$_um_after" "$_mode_first" "$_rc_phl" "$_mode_second"
    ' _ "$_um" "$REPO_ROOT/boot/stage2-service.sh" "$REPO_ROOT/boot/99-deck.sh" "$_s2um_case/ch" "$_s2um_case/kmsg" "$CURRENT_UID"
  )
  _s2_exp=$(printf '%s' "$_s2um_out" | cut -d'|' -f1)
  _s2_got=$(printf '%s' "$_s2um_out" | cut -d'|' -f2)
  _s2_m1=$(printf '%s' "$_s2um_out" | cut -d'|' -f3)
  _s2_phl=$(printf '%s' "$_s2um_out" | cut -d'|' -f4)
  _s2_m2=$(printf '%s' "$_s2um_out" | cut -d'|' -f5)
  _s2_log_file="$_s2um_case/ch/root/deck/logs/deck.log"

  assert_eq "umask $_um: _s2_log preserves caller umask" "$_s2_exp" "$_s2_got"
  assert_eq "umask $_um: _s2_log creates missing deck.log with mode 600" "600" "$_s2_m1"
  assert_eq "umask $_um: prepare_host_log succeeds after _s2_log" "0" "$_s2_phl"
  assert_eq "umask $_um: deck.log remains mode 600 after repeated _s2_log" "600" "$_s2_m2"
  assert_file_contains "umask $_um: _s2_log wrote first message" "$_s2_log_file" "s2_first_msg_${_um}"
  assert_file_contains "umask $_um: _s2_log wrote second message" "$_s2_log_file" "s2_second_msg_${_um}"

  # 6c. _s2_launch_py under permissive umask creates missing STAGE2_DECK_LOG with mode 600
  _lp_case="$UMASK_TEST_ROOT/lp_um_${_um}"
  mkdir -p "$_lp_case/ch/root/deck"
  chmod 755 "$_lp_case/ch"
  chmod 700 "$_lp_case/ch/root" "$_lp_case/ch/root/deck"
  printf '#!/bin/sh\n' > "$_lp_case/ch/root/deck/rf_watchdog.py"
  chmod 700 "$_lp_case/ch/root/deck/rf_watchdog.py"
  : > "$_lp_case/kmsg"

  _lp_out=$(
    PATH="$S2_BIN:$_ORIG_PATH" sh -c '
      umask "$1"
      _expected_um=$(umask)
      DECK_STAGE2_LIB_ONLY=1
      . "$2"
      DECK_BOOT_LIB_ONLY=1
      . "$3"
      _s2_lib_loaded=1
      CH="$4"
      DECK_DIR="$CH/root/deck"
      LOG_DIR="$DECK_DIR/logs"
      DECK_LOG_DIR="$LOG_DIR"
      HOST_LOG="$LOG_DIR/deck.log"
      STAGE2_DECK_LOG="$LOG_DIR/deck.log"
      KMSG="$5"

      _s2_launch_py "rf_watchdog" "/root/deck/rf_watchdog.py" 0
      _rc_lp=$?
      _um_after=$(umask)
      sleep 1
      _mode_lp=$(get_mode "$STAGE2_DECK_LOG" 2>/dev/null || echo missing)
      _s2_prepare_deck_log
      _rc_prep=$?
      printf "%s|%s|%s|%s|%s\n" "$_expected_um" "$_um_after" "$_rc_lp" "$_mode_lp" "$_rc_prep"
    ' _ "$_um" "$REPO_ROOT/boot/stage2-service.sh" "$REPO_ROOT/boot/99-deck.sh" "$_lp_case/ch" "$_lp_case/kmsg"
  )
  _lp_exp=$(printf '%s' "$_lp_out" | cut -d'|' -f1)
  _lp_got=$(printf '%s' "$_lp_out" | cut -d'|' -f2)
  _lp_rc=$(printf '%s' "$_lp_out" | cut -d'|' -f3)
  _lp_mode=$(printf '%s' "$_lp_out" | cut -d'|' -f4)
  _lp_prep=$(printf '%s' "$_lp_out" | cut -d'|' -f5)

  assert_eq "umask $_um: _s2_launch_py preserves caller umask" "$_lp_exp" "$_lp_got"
  assert_eq "umask $_um: _s2_launch_py returns 0" "0" "$_lp_rc"
  assert_eq "umask $_um: _s2_launch_py creates missing deck.log with mode 600" "600" "$_lp_mode"
  assert_eq "umask $_um: _s2_prepare_deck_log succeeds after _s2_launch_py" "0" "$_lp_prep"
done

# 6d. Existing group/world-writable deck.log is still rejected fail-closed without chmod repair
for _bad_mode in 664 666; do
  _bm_case="$UMASK_TEST_ROOT/tampered_${_bad_mode}"
  mkdir -p "$_bm_case/ch/root/deck/logs"
  chmod 755 "$_bm_case/ch"
  chmod 700 "$_bm_case/ch/root" "$_bm_case/ch/root/deck" "$_bm_case/ch/root/deck/logs"
  : > "$_bm_case/ch/root/deck/logs/deck.log"
  chmod "$_bad_mode" "$_bm_case/ch/root/deck/logs/deck.log"
  : > "$_bm_case/kmsg"

  _bm_out=$(
    sh -c '
      DECK_BOOT_LIB_ONLY=1
      . "$1"
      CH="$2"
      DECK_DIR="$CH/root/deck"
      LOG_DIR="$DECK_DIR/logs"
      HOST_LOG="$LOG_DIR/deck.log"
      KMSG="$3"
      prepare_host_log "$4"
      _rc_phl=$?
      boot_log "must_not_write_tampered" "$4" 2>/dev/null
      _mode_after=$(get_mode "$HOST_LOG" 2>/dev/null || echo missing)
      printf "%s|%s\n" "$_rc_phl" "$_mode_after"
    ' _ "$REPO_ROOT/boot/99-deck.sh" "$_bm_case/ch" "$_bm_case/kmsg" "$CURRENT_UID"
  )
  _bm_rc=$(printf '%s' "$_bm_out" | cut -d'|' -f1)
  _bm_mode=$(printf '%s' "$_bm_out" | cut -d'|' -f2)

  assert_eq "tampered mode $_bad_mode deck.log rejected by prepare_host_log" "1" "$_bm_rc"
  assert_eq "tampered mode $_bad_mode deck.log is not chmod-repaired" "$_bad_mode" "$_bm_mode"
  if [ ! -s "$_bm_case/ch/root/deck/logs/deck.log" ]; then
    pass "tampered mode $_bad_mode deck.log receives no writes from boot_log"
  else
    fail "tampered mode $_bad_mode deck.log was written to by boot_log"
  fi
done

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
