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

# 10b. Optional deck/lab/wifi_motion_lab.py trust checks
LAB_DIR="$GOOD_DIR/lab"
mkdir -p "$LAB_DIR"
chmod 700 "$LAB_DIR"
LAB_SCRIPT="$LAB_DIR/wifi_motion_lab.py"
printf '#!/usr/bin/env python3\nprint("ok")\n' > "$LAB_SCRIPT"
chmod 700 "$LAB_SCRIPT"

assert_pass "0700 lab/wifi_motion_lab.py in 0700 lab and 0700 deck passes check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"

chmod 770 "$LAB_DIR"
assert_fail "lab/wifi_motion_lab.py in group-writable lab dir is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
chmod 700 "$LAB_DIR"

chmod 777 "$LAB_SCRIPT"
assert_fail "world-writable lab/wifi_motion_lab.py is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
chmod 700 "$LAB_SCRIPT"

SYM_LAB_DIR="$GOOD_DIR/sym_lab"
ln -s "$LAB_DIR" "$SYM_LAB_DIR"
assert_fail "symlinked lab directory is rejected by check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$SYM_LAB_DIR/wifi_motion_lab.py" "$CURRENT_UID"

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

# 12. deck/deck_watchdog.sh exponential backoff (20 -> 40 -> 80 -> 160 -> 300 -> 300) and stability reset
backoff_reset "test_svc"
assert_pass "deck_watchdog.sh initial launch allowed at t=1000" \
  backoff_can_launch "test_svc" 1000
backoff_record_launch "test_svc" 1000

_t=1000
for _delay in 20 40 80 160 300 300; do
  _t=$((_t + 20))
  assert_fail "deck_watchdog.sh throttles rapid crash (delay=${_delay}s) at t=$_t" \
    backoff_can_launch "test_svc" "$_t"
  _before=$((_t + _delay - 1))
  assert_fail "deck_watchdog.sh still throttles 1s before retry (delay=${_delay}s) at t=$_before" \
    backoff_can_launch "test_svc" "$_before"
  _t=$((_t + _delay))
  assert_pass "deck_watchdog.sh allows relaunch at retry deadline (delay=${_delay}s) at t=$_t" \
    backoff_can_launch "test_svc" "$_t"
  backoff_record_launch "test_svc" "$_t"
done

# Healthy daemon stays alive past 120s stability window -> backoff resets and relaunches immediately on stop
backoff_mark_alive "test_svc" $((_t + 60))
backoff_mark_alive "test_svc" $((_t + 125))
assert_pass "deck_watchdog.sh resets backoff after 120s stability window and relaunches immediately" \
  backoff_can_launch "test_svc" $((_t + 145))

# 13. deck/deck_watchdog.sh copy-truncate log rotation & trust checks
ROT_LOG="$LOG_DIR_TEST/rot_deck.log"
: > "$ROT_LOG"
chmod 600 "$ROT_LOG"
_orig_ino=$(stat -c '%i' "$ROT_LOG" 2>/dev/null || stat -f '%i' "$ROT_LOG")

# Hold an open O_APPEND fd (fd 3) across rotations
exec 3>>"$ROT_LOG"
_rot_i=0
while [ "$_rot_i" -lt 5 ]; do
  printf '%0200d\n' "$_rot_i" >&3
  assert_pass "deck_watchdog.sh rotate_log succeeds on iteration $_rot_i" \
    rotate_log "$ROT_LOG" "$CURRENT_UID" 128
  _cur_ino=$(stat -c '%i' "$ROT_LOG" 2>/dev/null || stat -f '%i' "$ROT_LOG")
  if [ "$_cur_ino" = "$_orig_ino" ]; then
    PASS=$((PASS + 1))
    printf 'PASS: deck_watchdog.sh copy-truncate preserves inode (iter %d)\n' "$_rot_i"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: deck_watchdog.sh inode changed (%s -> %s)\n' "$_orig_ino" "$_cur_ino" >&2
  fi
  _rot_i=$((_rot_i + 1))
done
printf 'post-rotate-fd-write\n' >&3
exec 3>&-

if [ ! -e "${ROT_LOG}.3" ] && [ -f "${ROT_LOG}.1" ] && [ -f "${ROT_LOG}.2" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: deck_watchdog.sh keeps at most .1 and .2 archives\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: deck_watchdog.sh archive count invalid\n' >&2
fi

_total_bytes=0
for _p in "$ROT_LOG" "${ROT_LOG}.1" "${ROT_LOG}.2"; do
  if [ -f "$_p" ]; then
    _sz=$(get_size "$_p")
    _total_bytes=$((_total_bytes + _sz))
  fi
done
# Each rotated chunk was 201 bytes (2 archives = 402 bytes) + 21 bytes active = 423 <= 768
if [ "$_total_bytes" -le 768 ]; then
  PASS=$((PASS + 1))
  printf 'PASS: deck_watchdog.sh total rotated log bytes (%d) within cap\n' "$_total_bytes"
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: deck_watchdog.sh total rotated log bytes (%d) exceeded cap\n' "$_total_bytes" >&2
fi

if grep -q 'post-rotate-fd-write' "$ROT_LOG"; then
  PASS=$((PASS + 1))
  printf 'PASS: deck_watchdog.sh open O_APPEND fd writes into truncated active log\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: deck_watchdog.sh open O_APPEND fd lost writes after rotation\n' >&2
fi

# Refuses to rotate symlinked log, symlinked .1 archive, or non-root-owned log
assert_fail "deck_watchdog.sh refuses to rotate symlinked log" \
  rotate_log "$LOG_DIR_TEST/sym.log" "$CURRENT_UID" 1
SYM_ARCH_LOG="$LOG_DIR_TEST/sym_arch.log"
printf '%0200d\n' 1 > "$SYM_ARCH_LOG"
chmod 600 "$SYM_ARCH_LOG"
ln -s "$ROT_LOG" "${SYM_ARCH_LOG}.1"
assert_fail "deck_watchdog.sh refuses to rotate when .1 archive is a symlink" \
  rotate_log "$SYM_ARCH_LOG" "$CURRENT_UID" 128

if [ "$CURRENT_UID" != "0" ]; then
  printf '%0200d\n' 2 > "$ROT_LOG"
  assert_fail "deck_watchdog.sh refuses to rotate non-root-owned log by default uid 0" \
    rotate_log "$ROT_LOG" 0 128
  assert_err_contains "deck_watchdog.sh non-root rotate error mentions expected 0" "expected 0"
fi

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

# 14. boot/99-deck.sh exponential backoff & stability reset
backoff_reset "deck_watchdog"
assert_pass "boot/99-deck.sh initial deck_watchdog launch allowed" \
  backoff_can_launch "deck_watchdog" 2000
backoff_record_launch "deck_watchdog" 2000
assert_fail "boot/99-deck.sh throttles deck_watchdog after rapid exit (delay=20s)" \
  backoff_can_launch "deck_watchdog" 2020
assert_pass "boot/99-deck.sh allows deck_watchdog retry after 20s delay" \
  backoff_can_launch "deck_watchdog" 2040
backoff_record_launch "deck_watchdog" 2040
assert_fail "boot/99-deck.sh doubles deck_watchdog delay to 40s on second rapid exit" \
  backoff_can_launch "deck_watchdog" 2060
assert_fail "boot/99-deck.sh still throttles deck_watchdog at +39s" \
  backoff_can_launch "deck_watchdog" 2099
assert_pass "boot/99-deck.sh allows deck_watchdog retry at +40s" \
  backoff_can_launch "deck_watchdog" 2100
backoff_record_launch "deck_watchdog" 2100
backoff_mark_alive "deck_watchdog" 2225
assert_pass "boot/99-deck.sh resets deck_watchdog backoff after 120s stability" \
  backoff_can_launch "deck_watchdog" 2245

# 15. boot/99-deck.sh copy-truncate log rotation & trust checks
BOOT_LOG_DIR="$FAKE_CH/root/deck/logs"
mkdir -p "$BOOT_LOG_DIR"
chmod 700 "$BOOT_LOG_DIR"
BOOT_ROT_LOG="$BOOT_LOG_DIR/deck.log"
printf '%0200d\n' 1 > "$BOOT_ROT_LOG"
chmod 600 "$BOOT_ROT_LOG"
_boot_ino=$(stat -c '%i' "$BOOT_ROT_LOG" 2>/dev/null || stat -f '%i' "$BOOT_ROT_LOG")

assert_pass "boot/99-deck.sh rotate_log rotates oversized host log" \
  rotate_log "$BOOT_ROT_LOG" "$CURRENT_UID" 128
_boot_ino2=$(stat -c '%i' "$BOOT_ROT_LOG" 2>/dev/null || stat -f '%i' "$BOOT_ROT_LOG")
if [ "$_boot_ino" = "$_boot_ino2" ] && [ "$(get_size "$BOOT_ROT_LOG")" -eq 0 ] && [ -f "${BOOT_ROT_LOG}.1" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: boot/99-deck.sh copy-truncate preserved inode and truncated active log\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: boot/99-deck.sh copy-truncate rotation failed\n' >&2
fi

ln -s "$BOOT_ROT_LOG" "$BOOT_LOG_DIR/sym_boot.log"
assert_fail "boot/99-deck.sh refuses to rotate symlinked host log" \
  rotate_log "$BOOT_LOG_DIR/sym_boot.log" "$CURRENT_UID" 1

if [ "$CURRENT_UID" != "0" ]; then
  printf '%0200d\n' 2 > "$BOOT_ROT_LOG"
  assert_fail "boot/99-deck.sh refuses to rotate non-root-owned host log by default uid 0" \
    rotate_log "$BOOT_ROT_LOG" 0 128
fi

# 16. boot/stage2-service.sh copy-truncate log rotation for stage2-boot.log and deck.log
STAGE2_DIR="$TMPDIR_ROOT/stage2"
mkdir -p "$STAGE2_DIR"
STAGE2_BOOT_LOG="$STAGE2_DIR/stage2-boot.log"
STAGE2_DECK_LOG="$STAGE2_DIR/deck.log"
: > "$STAGE2_BOOT_LOG"
: > "$STAGE2_DECK_LOG"

DECK_STAGE2_LIB_ONLY=1
# shellcheck source=../boot/stage2-service.sh
. "$REPO_ROOT/boot/stage2-service.sh"

for _s2log in "$STAGE2_BOOT_LOG" "$STAGE2_DECK_LOG"; do
  _s2_ino=$(stat -c '%i' "$_s2log" 2>/dev/null || stat -f '%i' "$_s2log")
  exec 4>>"$_s2log"
  _k=0
  while [ "$_k" -lt 4 ]; do
    printf '%0200d\n' "$_k" >&4
    assert_pass "boot/stage2-service.sh rotate_log succeeds for $(basename "$_s2log") iter $_k" \
      rotate_log "$_s2log" 128
    _k=$((_k + 1))
  done
  printf 'stage2-tail\n' >&4
  exec 4>&-

  _s2_ino2=$(stat -c '%i' "$_s2log" 2>/dev/null || stat -f '%i' "$_s2log")
  if [ "$_s2_ino" = "$_s2_ino2" ] && [ ! -e "${_s2log}.3" ] && [ -f "${_s2log}.1" ] && [ -f "${_s2log}.2" ]; then
    PASS=$((PASS + 1))
    printf 'PASS: boot/stage2-service.sh copy-truncate preserves inode and caps archives for %s\n' "$(basename "$_s2log")"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: boot/stage2-service.sh rotation invariant violated for %s\n' "$(basename "$_s2log")" >&2
  fi
done

ln -s "$STAGE2_BOOT_LOG" "$STAGE2_DIR/sym_stage2.log"
assert_fail "boot/stage2-service.sh refuses to rotate symlinked log" \
  rotate_log "$STAGE2_DIR/sym_stage2.log" 1

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
