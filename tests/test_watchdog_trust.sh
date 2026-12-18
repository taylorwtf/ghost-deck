#!/bin/sh
# POSIX shell unit tests for boot/99-deck.sh permission guards and /proc/*/cmdline wrapper immunity.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/boot_trust_test.XXXXXX") || {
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

# --- Source boot/99-deck.sh helpers without starting main_loop ---
DECK_BOOT_LIB_ONLY=1
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"

# Setup fixture directories and files
GOOD_DIR="$TMPDIR_ROOT/good_deck"
mkdir -p "$GOOD_DIR"
chmod 700 "$GOOD_DIR"

GOOD_SCRIPT="$GOOD_DIR/deck_supervisor.py"
printf '#!/usr/bin/env python3\nprint("ok")\n' > "$GOOD_SCRIPT"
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
SYM_SCRIPT="$GOOD_DIR/sym_supervisor.py"
ln -s "$GOOD_SCRIPT" "$SYM_SCRIPT"
assert_fail "symlinked script is rejected" \
  verify_trusted_script "$SYM_SCRIPT" "$CURRENT_UID"
assert_err_contains "symlink script error mentions symlink" "symlink"

# 4. Script inside symlinked parent directory is rejected
SYM_DIR="$TMPDIR_ROOT/sym_deck"
ln -s "$GOOD_DIR" "$SYM_DIR"
assert_fail "script inside symlinked parent directory is rejected" \
  verify_trusted_script "$SYM_DIR/deck_supervisor.py" "$CURRENT_UID"
assert_err_contains "symlink parent error mentions symlink" "symlink"

# 5. Group-writable script (0770 and 0720) is rejected
GW_SCRIPT="$GOOD_DIR/gw_supervisor.py"
printf '#!/usr/bin/env python3\nprint("gw")\n' > "$GW_SCRIPT"
chmod 770 "$GW_SCRIPT"
assert_fail "group-writable 0770 script is rejected" \
  verify_trusted_script "$GW_SCRIPT" "$CURRENT_UID"
chmod 720 "$GW_SCRIPT"
assert_fail "group-writable 0720 script is rejected" \
  verify_trusted_script "$GW_SCRIPT" "$CURRENT_UID"

# 6. World-writable script (0702 and 0777) is rejected
WW_SCRIPT="$GOOD_DIR/ww_supervisor.py"
printf '#!/usr/bin/env python3\nprint("ww")\n' > "$WW_SCRIPT"
chmod 702 "$WW_SCRIPT"
assert_fail "world-writable 0702 script is rejected" \
  verify_trusted_script "$WW_SCRIPT" "$CURRENT_UID"
chmod 777 "$WW_SCRIPT"
assert_fail "world-writable 0777 script is rejected" \
  verify_trusted_script "$WW_SCRIPT" "$CURRENT_UID"

# 7. Script inside group-writable or world-writable parent directory is rejected
GW_DIR="$TMPDIR_ROOT/gw_deck"
mkdir -p "$GW_DIR"
printf '#!/usr/bin/env python3\nprint("ok")\n' > "$GW_DIR/deck_supervisor.py"
chmod 700 "$GW_DIR/deck_supervisor.py"
chmod 770 "$GW_DIR"
assert_fail "script in group-writable parent dir is rejected" \
  verify_trusted_script "$GW_DIR/deck_supervisor.py" "$CURRENT_UID"
chmod 702 "$GW_DIR"
assert_fail "script in world-writable parent dir is rejected" \
  verify_trusted_script "$GW_DIR/deck_supervisor.py" "$CURRENT_UID"
chmod 700 "$GW_DIR"

# 8. Missing file and directory passed as script are rejected
assert_fail "missing script is rejected" \
  verify_trusted_script "$GOOD_DIR/does_not_exist.py" "$CURRENT_UID"

SUBDIR_AS_SCRIPT="$GOOD_DIR/subdir.py"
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

# 10. Cross-platform stat handling (GNU/Toybox/BusyBox -c, BSD -f, uid 0 vs uid 2000, fail-closed)
MOCK_BIN="$TMPDIR_ROOT/mock_bin"
mkdir -p "$MOCK_BIN"
ORIG_PATH="$PATH"

# 10a. Toybox/BusyBox-style stat -c returning uid 0 and leading-zero mode 0700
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

# 10b. Mock stat returning Android shell uid 2000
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

# 10c. BSD stat -f fallback when -c is unsupported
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

# 10d. Failing stat (fail-closed)
cat > "$MOCK_BIN/stat" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
assert_fail "failing stat is rejected (fail-closed)" \
  verify_trusted_script "$GOOD_SCRIPT"

PATH="$ORIG_PATH"

# 11. boot/99-deck.sh verify_chroot_paths checks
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

# 12. boot/99-deck.sh /proc/*/cmdline wrapper immunity tests
FAKE_PROC="$TMPDIR_ROOT/fake_proc"
mkdir -p "$FAKE_PROC/1001" "$FAKE_PROC/1002" "$FAKE_PROC/1003"
printf '/bin/sh\0-c\0/usr/bin/python3 -u /root/deck/deck_supervisor.py\0' > "$FAKE_PROC/1001/cmdline"
printf 'chroot\0/data/local/linux\0/usr/bin/python3\0-u\0/root/deck/deck_supervisor.py\0' > "$FAKE_PROC/1002/cmdline"
printf '/usr/bin/python3\0-u\0/root/deck/deck_supervisor.py.bak\0' > "$FAKE_PROC/1003/cmdline"

assert_fail "boot/99-deck.sh is_supervisor_running ignores sh -c, chroot, and prefix collisions" \
  is_supervisor_running "$FAKE_PROC" "/root/deck/deck_supervisor.py"

mkdir -p "$FAKE_PROC/1004"
printf '/usr/bin/python3\0-u\0/root/deck/deck_supervisor.py\0' > "$FAKE_PROC/1004/cmdline"
assert_pass "boot/99-deck.sh is_supervisor_running matches exact python3 -u deck_supervisor.py" \
  is_supervisor_running "$FAKE_PROC" "/root/deck/deck_supervisor.py"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
