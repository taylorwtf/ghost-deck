#!/bin/sh
# POSIX shell unit tests for deck/deck_watchdog.sh and boot/99-deck.sh permission guards.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/watchdog_trust_test.XXXXXX") || {
  printf 'FAIL: could not create temp dir\n' >&2
  exit 1
}
trap 'rm -rf "$TMPDIR_ROOT"' EXIT INT TERM

CURRENT_UID=$(id -u)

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

assert_err_contains() {
  _name="$1"
  _needle="$2"
  case "${TRUST_ERR:-}" in
    *"$_needle"*)
      PASS=$((PASS + 1))
      printf 'PASS: %s\n' "$_name"
      ;;
    *)
      FAIL=$((FAIL + 1))
      printf 'FAIL: %s (expected TRUST_ERR to contain "%s", got "%s")\n' "$_name" "$_needle" "${TRUST_ERR:-}" >&2
      ;;
  esac
}

# --- Source deck/deck_watchdog.sh helpers without starting main_loop ---
DECK_WATCHDOG_LIB_ONLY=1
# shellcheck source=../deck/deck_watchdog.sh
. "$REPO_ROOT/deck/deck_watchdog.sh"

# Setup fixture directories and files
GOOD_DIR="$TMPDIR_ROOT/good_deck"
mkdir -p "$GOOD_DIR"
chmod 700 "$GOOD_DIR"

GOOD_SCRIPT="$GOOD_DIR/ble_poll.sh"
printf '#!/bin/sh\necho ok\n' > "$GOOD_SCRIPT"
chmod 700 "$GOOD_SCRIPT"

# 1. Valid 0700 regular file in 0700 dir passes when owned by expected UID
assert_pass "0700 regular file in 0700 dir passes" \
  verify_trusted_script "$GOOD_SCRIPT" "$CURRENT_UID"

# 2. Non-root-owned file is rejected by default uid 0 check (when running as non-root)
if [ "$CURRENT_UID" != "0" ]; then
  assert_fail "non-root-owned file rejected by default uid 0 check" \
    verify_trusted_script "$GOOD_SCRIPT"
  assert_err_contains "non-root rejection mentions uid mismatch" "expected 0"
fi

# 3. Symlinked script is rejected
SYM_SCRIPT="$GOOD_DIR/sym_ble_poll.sh"
ln -s "$GOOD_SCRIPT" "$SYM_SCRIPT"
assert_fail "symlinked script is rejected" \
  verify_trusted_script "$SYM_SCRIPT" "$CURRENT_UID"
assert_err_contains "symlink script error mentions symlink" "symlink"

# 4. Script inside symlinked parent directory is rejected
SYM_DIR="$TMPDIR_ROOT/sym_deck"
ln -s "$GOOD_DIR" "$SYM_DIR"
assert_fail "script inside symlinked parent directory is rejected" \
  verify_trusted_script "$SYM_DIR/ble_poll.sh" "$CURRENT_UID"
assert_err_contains "symlink parent error mentions symlink" "symlink"

# 5. Group-writable script (0770 and 0720) is rejected
GW_SCRIPT="$GOOD_DIR/gw_ble_poll.sh"
printf '#!/bin/sh\necho gw\n' > "$GW_SCRIPT"
chmod 770 "$GW_SCRIPT"
assert_fail "group-writable 0770 script is rejected" \
  verify_trusted_script "$GW_SCRIPT" "$CURRENT_UID"
chmod 720 "$GW_SCRIPT"
assert_fail "group-writable 0720 script is rejected" \
  verify_trusted_script "$GW_SCRIPT" "$CURRENT_UID"

# 6. World-writable script (0702 and 0777) is rejected
WW_SCRIPT="$GOOD_DIR/ww_ble_poll.sh"
printf '#!/bin/sh\necho ww\n' > "$WW_SCRIPT"
chmod 702 "$WW_SCRIPT"
assert_fail "world-writable 0702 script is rejected" \
  verify_trusted_script "$WW_SCRIPT" "$CURRENT_UID"
chmod 777 "$WW_SCRIPT"
assert_fail "world-writable 0777 script is rejected" \
  verify_trusted_script "$WW_SCRIPT" "$CURRENT_UID"

# 7. Script inside group-writable or world-writable parent directory is rejected
GW_DIR="$TMPDIR_ROOT/gw_deck"
mkdir -p "$GW_DIR"
printf '#!/bin/sh\necho ok\n' > "$GW_DIR/ble_poll.sh"
chmod 700 "$GW_DIR/ble_poll.sh"
chmod 770 "$GW_DIR"
assert_fail "script in group-writable parent dir is rejected" \
  verify_trusted_script "$GW_DIR/ble_poll.sh" "$CURRENT_UID"
chmod 702 "$GW_DIR"
assert_fail "script in world-writable parent dir is rejected" \
  verify_trusted_script "$GW_DIR/ble_poll.sh" "$CURRENT_UID"
chmod 700 "$GW_DIR"

# 8. Missing file and directory passed as script are rejected
assert_fail "missing script is rejected" \
  verify_trusted_script "$GOOD_DIR/does_not_exist.sh" "$CURRENT_UID"

SUBDIR_AS_SCRIPT="$GOOD_DIR/subdir.sh"
mkdir -p "$SUBDIR_AS_SCRIPT"
chmod 700 "$SUBDIR_AS_SCRIPT"
assert_fail "directory passed as script is rejected" \
  verify_trusted_script "$SUBDIR_AS_SCRIPT" "$CURRENT_UID"

# 9. Log file trust checks
LOG_DIR_TEST="$GOOD_DIR/logs"
mkdir -p "$LOG_DIR_TEST"
chmod 700 "$LOG_DIR_TEST"
assert_pass "non-existent log inside 0700 dir passes" \
  verify_trusted_log "$LOG_DIR_TEST/deck.log" "$CURRENT_UID"

printf 'boot\n' > "$LOG_DIR_TEST/deck.log"
chmod 600 "$LOG_DIR_TEST/deck.log"
assert_pass "0600 regular log inside 0700 dir passes" \
  verify_trusted_log "$LOG_DIR_TEST/deck.log" "$CURRENT_UID"

ln -s "$LOG_DIR_TEST/deck.log" "$LOG_DIR_TEST/sym.log"
assert_fail "symlinked log file is rejected" \
  verify_trusted_log "$LOG_DIR_TEST/sym.log" "$CURRENT_UID"

chmod 666 "$LOG_DIR_TEST/deck.log"
assert_fail "world-writable log file is rejected" \
  verify_trusted_log "$LOG_DIR_TEST/deck.log" "$CURRENT_UID"
chmod 600 "$LOG_DIR_TEST/deck.log"

# 10. Legacy /data/local/ble_poll.sh migration warning (no fallback)
LEGACY_BLE="$TMPDIR_ROOT/legacy_ble_poll.sh"
printf '#!/bin/sh\necho legacy\n' > "$LEGACY_BLE"
chmod 700 "$LEGACY_BLE"
assert_fail "missing new ble_poll with legacy file present refuses without fallback" \
  check_ble_poll_target "$GOOD_DIR/missing_ble_poll.sh" "$LEGACY_BLE" "$CURRENT_UID"
assert_err_contains "legacy refusal logs migration warning" "migrate to"

assert_pass "migrated 0700 ble_poll.sh passes check_ble_poll_target" \
  check_ble_poll_target "$GOOD_SCRIPT" "$LEGACY_BLE" "$CURRENT_UID"

# 11. Cross-platform stat handling (GNU/Toybox/BusyBox -c, BSD -f, uid 0 vs uid 2000, fail-closed)
MOCK_BIN="$TMPDIR_ROOT/mock_bin"
mkdir -p "$MOCK_BIN"
ORIG_PATH="$PATH"

# 11a. Toybox/BusyBox-style stat -c returning uid 0 and leading-zero mode 0700
cat > "$MOCK_BIN/stat" <<'EOF'
#!/bin/sh
if [ "$1" = "-c" ] && [ "$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
if [ "$1" = "-c" ] && [ "$2" = "%a" ]; then
  printf '0700\n'
  exit 0
fi
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
PATH="$MOCK_BIN:$ORIG_PATH"
assert_pass "stat -c returning uid 0 and mode 0700 passes default uid 0 check" \
  verify_trusted_script "$GOOD_SCRIPT"

# 11b. Mock stat returning Android shell uid 2000
cat > "$MOCK_BIN/stat" <<'EOF'
#!/bin/sh
if [ "$1" = "-c" ] && [ "$2" = "%u" ]; then
  printf '2000\n'
  exit 0
fi
if [ "$1" = "-c" ] && [ "$2" = "%a" ]; then
  printf '700\n'
  exit 0
fi
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
assert_fail "stat -c returning Android shell uid 2000 is rejected" \
  verify_trusted_script "$GOOD_SCRIPT"

# 11c. BSD stat -f fallback when -c is unsupported
cat > "$MOCK_BIN/stat" <<'EOF'
#!/bin/sh
if [ "$1" = "-f" ] && [ "$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
if [ "$1" = "-f" ] && [ "$2" = "%Lp" ]; then
  printf '700\n'
  exit 0
fi
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
assert_pass "BSD stat -f fallback returning uid 0 and 700 passes" \
  verify_trusted_script "$GOOD_SCRIPT"

# 11d. Failing stat (fail-closed)
cat > "$MOCK_BIN/stat" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
assert_fail "failing stat is rejected (fail-closed)" \
  verify_trusted_script "$GOOD_SCRIPT"

PATH="$ORIG_PATH"

# 12. deck/deck_watchdog.sh must contain zero /system/bin/ references
assert_fail "deck/deck_watchdog.sh contains zero /system/bin/ references" \
  grep -q '/system/bin/' "$REPO_ROOT/deck/deck_watchdog.sh"

# 13. supervise_ble_poll launches trusted ble_poll.sh via /bin/sh and deduplicates notices
BLE_MOCK_BIN="$TMPDIR_ROOT/ble_mock_bin"
mkdir -p "$BLE_MOCK_BIN"
SETSID_ARGS="$TMPDIR_ROOT/setsid_ble.args"

cat > "$BLE_MOCK_BIN/pgrep" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$BLE_MOCK_BIN/pgrep"

cat > "$BLE_MOCK_BIN/setsid" <<EOF
#!/bin/sh
printf '%s\n' "\$*" > "$SETSID_ARGS"
exit 0
EOF
chmod 755 "$BLE_MOCK_BIN/setsid"

DECK="$GOOD_DIR"
LOG_DIR="$GOOD_DIR/logs"
LOG="$LOG_DIR/deck.log"
: > "$LOG"
chmod 600 "$LOG"
LAST_BLE_NOTICE=""
PATH="$BLE_MOCK_BIN:$ORIG_PATH"

assert_pass "supervise_ble_poll launches trusted ble_poll.sh" \
  supervise_ble_poll "$GOOD_SCRIPT" "$TMPDIR_ROOT/no_legacy_ble.sh" "$CURRENT_UID"
wait
assert_pass "supervise_ble_poll invokes /bin/sh for ble_poll.sh" \
  grep -qx "/bin/sh $GOOD_SCRIPT" "$SETSID_ARGS"
assert_pass "supervise_ble_poll logs relaunch to deck.log" \
  grep -q '\[SUP\] relaunched ble_poll pid=' "$LOG"

# Missing ble_poll.sh logs standby once and deduplicates repeated checks
: > "$LOG"
LAST_BLE_NOTICE=""
assert_fail "supervise_ble_poll returns standby when ble_poll.sh is absent (1st)" \
  supervise_ble_poll "$GOOD_DIR/absent_ble_poll.sh" "$TMPDIR_ROOT/no_legacy_ble.sh" "$CURRENT_UID"
assert_fail "supervise_ble_poll returns standby when ble_poll.sh is absent (2nd)" \
  supervise_ble_poll "$GOOD_DIR/absent_ble_poll.sh" "$TMPDIR_ROOT/no_legacy_ble.sh" "$CURRENT_UID"
STANDBY_COUNT=$(grep -c '\[SUP\] ble_poll standby:' "$LOG" || true)
assert_pass "missing ble_poll.sh standby notice is deduplicated to 1 line" \
  test "$STANDBY_COUNT" -eq 1

# Legacy /data/local/ble_poll.sh refusal is logged once and deduplicated
: > "$LOG"
LAST_BLE_NOTICE=""
assert_fail "supervise_ble_poll refuses legacy ble_poll.sh (1st)" \
  supervise_ble_poll "$GOOD_DIR/absent_ble_poll.sh" "$LEGACY_BLE" "$CURRENT_UID"
assert_fail "supervise_ble_poll refuses legacy ble_poll.sh (2nd)" \
  supervise_ble_poll "$GOOD_DIR/absent_ble_poll.sh" "$LEGACY_BLE" "$CURRENT_UID"
LEGACY_COUNT=$(grep -c 'migrate to' "$LOG" || true)
assert_pass "legacy ble_poll.sh refusal notice is deduplicated to 1 line" \
  test "$LEGACY_COUNT" -eq 1

PATH="$ORIG_PATH"

# --- Source boot/99-deck.sh helpers without starting main_loop ---
DECK_BOOT_LIB_ONLY=1
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"

FAKE_CH="$TMPDIR_ROOT/fake_chroot"
mkdir -p "$FAKE_CH/root/deck"
chmod 755 "$FAKE_CH"
chmod 700 "$FAKE_CH/root" "$FAKE_CH/root/deck"

assert_pass "boot/99-deck.sh verify_chroot_paths accepts valid dirs" \
  verify_chroot_paths "$FAKE_CH" "$CURRENT_UID"

if [ "$CURRENT_UID" != "0" ]; then
  assert_fail "boot/99-deck.sh verify_chroot_paths rejects non-root chroot by default" \
    verify_chroot_paths "$FAKE_CH"
fi

SYM_CH="$TMPDIR_ROOT/sym_chroot"
ln -s "$FAKE_CH" "$SYM_CH"
assert_fail "boot/99-deck.sh verify_chroot_paths rejects symlinked chroot" \
  verify_chroot_paths "$SYM_CH" "$CURRENT_UID"

chmod 777 "$FAKE_CH"
assert_fail "boot/99-deck.sh verify_chroot_paths rejects world-writable chroot" \
  verify_chroot_paths "$FAKE_CH" "$CURRENT_UID"
chmod 755 "$FAKE_CH"

SYM_DECK_CH="$TMPDIR_ROOT/fake_chroot_sym_deck"
mkdir -p "$SYM_DECK_CH/root"
chmod 755 "$SYM_DECK_CH" "$SYM_DECK_CH/root"
ln -s "$GOOD_DIR" "$SYM_DECK_CH/root/deck"
assert_fail "boot/99-deck.sh verify_chroot_paths rejects symlinked chroot/root/deck" \
  verify_chroot_paths "$SYM_DECK_CH" "$CURRENT_UID"

# 14. boot/99-deck.sh prep() does not bind-mount /system into the chroot
assert_fail "boot/99-deck.sh prep() does not mount /system" \
  sh -c 'awk "/^prep\(\)/,/^}/" "$1" | grep -q "/system"' _ "$REPO_ROOT/boot/99-deck.sh"

# 15. boot/99-deck.sh supervise_kiosk relaunches com.local.deckkiosk via am and logs to deck.log
KIOSK_MOCK_BIN="$TMPDIR_ROOT/kiosk_mock_bin"
mkdir -p "$KIOSK_MOCK_BIN"
AM_ARGS="$TMPDIR_ROOT/am.args"
KIOSK_STATE="$TMPDIR_ROOT/kiosk.running"

cat > "$KIOSK_MOCK_BIN/stat" <<'EOF'
#!/bin/sh
if [ "$1" = "-c" ] && [ "$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
if [ "$1" = "-c" ] && [ "$2" = "%a" ]; then
  if [ -d "$3" ]; then
    printf '700\n'
  else
    printf '600\n'
  fi
  exit 0
fi
exit 1
EOF
chmod 755 "$KIOSK_MOCK_BIN/stat"

cat > "$KIOSK_MOCK_BIN/pgrep" <<EOF
#!/bin/sh
if [ -f "$KIOSK_STATE" ]; then
  printf '4242\n'
  exit 0
fi
exit 1
EOF
chmod 755 "$KIOSK_MOCK_BIN/pgrep"

cat > "$KIOSK_MOCK_BIN/am" <<EOF
#!/bin/sh
printf '%s\n' "\$*" > "$AM_ARGS"
: > "$KIOSK_STATE"
exit 0
EOF
chmod 755 "$KIOSK_MOCK_BIN/am"

CH="$FAKE_CH"
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
PATH="$KIOSK_MOCK_BIN:$ORIG_PATH"

assert_pass "boot/99-deck.sh supervise_kiosk relaunches absent kiosk" \
  supervise_kiosk "$KIOSK_MOCK_BIN/am" 0
assert_pass "supervise_kiosk invokes am start -n com.local.deckkiosk/.MainActivity" \
  grep -qx 'start -n com.local.deckkiosk/.MainActivity' "$AM_ARGS"
assert_pass "supervise_kiosk logs relaunch pid via boot_log to deck.log" \
  grep -q '\[BOOT\] kiosk check relaunch pid=4242' "$HOST_LOG"

rm -f "$AM_ARGS"
assert_pass "supervise_kiosk succeeds without invoking am when kiosk is already running" \
  supervise_kiosk "$KIOSK_MOCK_BIN/am" 0
assert_fail "supervise_kiosk does not call am when kiosk is already running" \
  test -e "$AM_ARGS"

PATH="$ORIG_PATH"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
