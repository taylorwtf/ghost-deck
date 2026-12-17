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

# --- 12. Exact /proc/mounts column-2 matching (is_mounted) ---
MOCK_MOUNTS="$TMPDIR_ROOT/proc_mounts"
cat > "$MOCK_MOUNTS" <<EOF
proc $FAKE_CH/proc proc rw,relatime 0 0
devpts $FAKE_CH/dev/pts devpts rw,relatime 0 0
none $FAKE_CH/data/misc/wifi/sockets_extra tmpfs rw 0 0
$FAKE_CH/sys /other/mount sysfs rw 0 0
none /other/tmp tmpfs rw,target=$FAKE_CH/tmp 0 0
EOF

assert_pass "is_mounted matches exact column-2 mountpoint" \
  is_mounted "$FAKE_CH/proc" "$MOCK_MOUNTS"
assert_fail "is_mounted does not match /dev/pts when checking /dev" \
  is_mounted "$FAKE_CH/dev" "$MOCK_MOUNTS"
assert_fail "is_mounted does not match sockets_extra when checking sockets" \
  is_mounted "$FAKE_CH/data/misc/wifi/sockets" "$MOCK_MOUNTS"
assert_fail "is_mounted does not match path appearing only in column 1" \
  is_mounted "$FAKE_CH/sys" "$MOCK_MOUNTS"
assert_fail "is_mounted does not match path appearing only in options column 4" \
  is_mounted "$FAKE_CH/tmp" "$MOCK_MOUNTS"
assert_fail "is_mounted fails closed on missing mounts file" \
  is_mounted "$FAKE_CH/proc" "$TMPDIR_ROOT/no_such_mounts"

# Also verify file without trailing newline
NO_NL_MOUNTS="$TMPDIR_ROOT/proc_mounts_no_nl"
printf 'tmpfs %s/tmp tmpfs rw 0 0' "$FAKE_CH" > "$NO_NL_MOUNTS"
assert_pass "is_mounted handles last line without trailing newline" \
  is_mounted "$FAKE_CH/tmp" "$NO_NL_MOUNTS"

# --- 13. prep() mount order enforcement and all 6 mount targets ---
PREP_CH="$TMPDIR_ROOT/prep_chroot"
mkdir -p "$PREP_CH/root/deck"
chmod 755 "$PREP_CH"
chmod 700 "$PREP_CH/root" "$PREP_CH/root/deck"

PREP_MOUNTS="$TMPDIR_ROOT/prep_proc_mounts"
: > "$PREP_MOUNTS"
CALL_LOG="$TMPDIR_ROOT/mount_call_log"
: > "$CALL_LOG"
MOCK_MOUNT_BIN="$TMPDIR_ROOT/mock_mount_bin"
mkdir -p "$MOCK_MOUNT_BIN"

cat > "$MOCK_MOUNT_BIN/stat" <<'EOF'
#!/bin/sh
if [ "$1" = "-c" ] && [ "$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
if [ "$1" = "-c" ] && [ "$2" = "%a" ]; then
  printf '700\n'
  exit 0
fi
exit 1
EOF

REAL_MKDIR=$(command -v mkdir)
cat > "$MOCK_MOUNT_BIN/mkdir" <<EOF
#!/bin/sh
printf 'mkdir %s\n' "\$*" >> "$CALL_LOG"
exec "$REAL_MKDIR" "\$@"
EOF

cat > "$MOCK_MOUNT_BIN/mount" <<EOF
#!/bin/sh
printf 'mount %s\n' "\$*" >> "$CALL_LOG"
_last=""
for _arg in "\$@"; do
  _last="\$_arg"
done
printf 'mocksrc %s mockfs rw 0 0\n' "\$_last" >> "$PREP_MOUNTS"
exit 0
EOF

chmod 755 "$MOCK_MOUNT_BIN/stat" "$MOCK_MOUNT_BIN/mkdir" "$MOCK_MOUNT_BIN/mount"

CH="$PREP_CH"
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
PROC_MOUNTS="$PREP_MOUNTS"
PATH="$MOCK_MOUNT_BIN:$ORIG_PATH"

assert_pass "prep() mounts all 6 required targets and verifies /proc/mounts" \
  prep
assert_pass "verify_chroot_mounts passes after prep()" \
  verify_chroot_mounts "$PREP_CH" "$PREP_MOUNTS"

# Verify /dev is bind-mounted BEFORE mkdir -p $CH/dev/pts and BEFORE mount -t devpts
DEV_MOUNT_LINE=$(grep -n "^mount -o bind /dev $PREP_CH/dev\$" "$CALL_LOG" | head -n 1 | cut -d: -f1)
PTS_MKDIR_LINE=$(grep -n "^mkdir -p $PREP_CH/dev/pts\$" "$CALL_LOG" | head -n 1 | cut -d: -f1)
PTS_MOUNT_LINE=$(grep -n "^mount -t devpts devpts $PREP_CH/dev/pts\$" "$CALL_LOG" | head -n 1 | cut -d: -f1)
SYS_MOUNT_LINE=$(grep -n "^mount -t sysfs sysfs $PREP_CH/sys\$" "$CALL_LOG" | head -n 1 | cut -d: -f1)
TMP_MOUNT_LINE=$(grep -n "^mount -t tmpfs tmpfs $PREP_CH/tmp\$" "$CALL_LOG" | head -n 1 | cut -d: -f1)

if [ -n "$DEV_MOUNT_LINE" ] && [ -n "$PTS_MKDIR_LINE" ] && [ -n "$PTS_MOUNT_LINE" ] && \
   [ "$DEV_MOUNT_LINE" -lt "$PTS_MKDIR_LINE" ] && [ "$PTS_MKDIR_LINE" -lt "$PTS_MOUNT_LINE" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: prep() bind-mounts /dev before creating and mounting $CH/dev/pts\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: prep() mount order wrong (dev=%s pts_mkdir=%s pts_mount=%s)\n' \
    "${DEV_MOUNT_LINE:-missing}" "${PTS_MKDIR_LINE:-missing}" "${PTS_MOUNT_LINE:-missing}" >&2
fi

if [ -n "$SYS_MOUNT_LINE" ] && [ -n "$TMP_MOUNT_LINE" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: prep() mounts sysfs /sys and tmpfs /tmp\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: prep() missing /sys or /tmp mount (sys=%s tmp=%s)\n' \
    "${SYS_MOUNT_LINE:-missing}" "${TMP_MOUNT_LINE:-missing}" >&2
fi

# --- 14. Fail-closed prep() on mount error logs stderr and skips chroot launches ---
FAIL_MOUNTS="$TMPDIR_ROOT/fail_proc_mounts"
: > "$FAIL_MOUNTS"
PROC_MOUNTS="$FAIL_MOUNTS"
CHROOT_LOG_CALLS="$TMPDIR_ROOT/chroot_calls"
: > "$CHROOT_LOG_CALLS"
mkdir -p "$LOG_DIR"
chmod 700 "$LOG_DIR"
: > "$HOST_LOG"
chmod 600 "$HOST_LOG"

cat > "$MOCK_MOUNT_BIN/mount" <<EOF
#!/bin/sh
_last=""
for _arg in "\$@"; do
  _last="\$_arg"
done
case "\$_last" in
  */sys)
    printf 'mount: sysfs permission denied\n' >&2
    exit 32
    ;;
esac
printf 'mocksrc %s mockfs rw 0 0\n' "\$_last" >> "$FAIL_MOUNTS"
exit 0
EOF

cat > "$MOCK_MOUNT_BIN/chroot" <<EOF
#!/bin/sh
printf 'chroot %s\n' "\$*" >> "$CHROOT_LOG_CALLS"
exit 0
EOF

cat > "$MOCK_MOUNT_BIN/pgrep" <<'EOF'
#!/bin/sh
# Pretend host services are already running during chroot-skip test
case "$*" in
  *ble_poll.sh*|*com.local.deckkiosk*) exit 0 ;;
esac
exit 1
EOF

chmod 755 "$MOCK_MOUNT_BIN/mount" "$MOCK_MOUNT_BIN/chroot" "$MOCK_MOUNT_BIN/pgrep"

assert_fail "prep() returns non-zero when a required mount fails" \
  prep

if grep -q "mount: sysfs permission denied" "$HOST_LOG" 2>/dev/null; then
  PASS=$((PASS + 1))
  printf 'PASS: prep() logs mount stderr to HOST_LOG\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: prep() did not log mount stderr to HOST_LOG\n' >&2
fi

supervise_once
if [ ! -s "$CHROOT_LOG_CALLS" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: supervise_once() skips chroot launches when prep() fails\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: supervise_once() invoked chroot despite prep() failure: %s\n' "$(cat "$CHROOT_LOG_CALLS")" >&2
fi

# Verify stderr fallback when HOST_LOG is untrusted (symlink)
ln -sf "$HOST_LOG" "$LOG_DIR/sym_deck.log"
SAVED_HOST_LOG="$HOST_LOG"
HOST_LOG="$LOG_DIR/sym_deck.log"
STDERR_CAPTURE="$TMPDIR_ROOT/prep_stderr.txt"
if prep 2>"$STDERR_CAPTURE"; then
  FAIL=$((FAIL + 1))
  printf 'FAIL: prep() should fail when mount fails with untrusted HOST_LOG\n' >&2
elif grep -q "mount: sysfs permission denied" "$STDERR_CAPTURE"; then
  PASS=$((PASS + 1))
  printf 'PASS: prep() falls back to stderr when HOST_LOG is untrusted\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: prep() did not write mount error to stderr fallback\n' >&2
fi
HOST_LOG="$SAVED_HOST_LOG"

# Verify prep() fails closed if mount exits 0 without populating /proc/mounts
SILENT_MOUNTS="$TMPDIR_ROOT/silent_proc_mounts"
: > "$SILENT_MOUNTS"
PROC_MOUNTS="$SILENT_MOUNTS"
cat > "$MOCK_MOUNT_BIN/mount" <<'EOF'
#!/bin/sh
exit 0
EOF
chmod 755 "$MOCK_MOUNT_BIN/mount"
assert_fail "prep() fails closed when mount exits 0 but target is absent from /proc/mounts" \
  prep

# --- 15. Host-side supervision in boot/99-deck.sh and isolation in deck/deck_watchdog.sh ---
PATH="$ORIG_PATH"

assert_fail "boot/99-deck.sh check_ble_poll_target refuses legacy ble_poll without fallback" \
  check_ble_poll_target "$GOOD_DIR/missing_ble_poll.sh" "$LEGACY_BLE" "$CURRENT_UID"
assert_pass "boot/99-deck.sh check_ble_poll_target accepts valid 0700 ble_poll.sh" \
  check_ble_poll_target "$GOOD_SCRIPT" "$LEGACY_BLE" "$CURRENT_UID"

# Verify supervise_host_services launches ble_poll.sh via ANDROID_SH and kiosk via ANDROID_AM
HOST_CALLS="$TMPDIR_ROOT/host_service_calls"
: > "$HOST_CALLS"
printf '#!/bin/sh\necho ble\n' > "$DECK_DIR/ble_poll.sh"
chmod 700 "$DECK_DIR/ble_poll.sh"

cat > "$MOCK_MOUNT_BIN/mock_android_sh" <<EOF
#!/bin/sh
printf 'android_sh %s\n' "\$*" >> "$HOST_CALLS"
EOF
cat > "$MOCK_MOUNT_BIN/mock_android_am" <<EOF
#!/bin/sh
printf 'android_am %s\n' "\$*" >> "$HOST_CALLS"
EOF
cat > "$MOCK_MOUNT_BIN/pgrep" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$MOCK_MOUNT_BIN/mock_android_sh" "$MOCK_MOUNT_BIN/mock_android_am" "$MOCK_MOUNT_BIN/pgrep"

ANDROID_SH="$MOCK_MOUNT_BIN/mock_android_sh"
ANDROID_AM="$MOCK_MOUNT_BIN/mock_android_am"
KIOSK_RELAUNCH_SLEEP=0
PATH="$MOCK_MOUNT_BIN:$ORIG_PATH"
supervise_host_services
sleep 1
PATH="$ORIG_PATH"

if grep -q "^android_sh $DECK_DIR/ble_poll.sh\$" "$HOST_CALLS" && \
   grep -q "^android_am start -n com.local.deckkiosk/.MainActivity\$" "$HOST_CALLS"; then
  PASS=$((PASS + 1))
  printf 'PASS: boot/99-deck.sh supervises ble_poll.sh and com.local.deckkiosk on host\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: boot/99-deck.sh host supervision did not invoke expected commands (%s)\n' "$(cat "$HOST_CALLS")" >&2
fi

if grep -q '/system/bin/sh\|/system/bin/am' "$REPO_ROOT/deck/deck_watchdog.sh"; then
  FAIL=$((FAIL + 1))
  printf 'FAIL: deck/deck_watchdog.sh still references /system/bin/sh or /system/bin/am\n' >&2
else
  PASS=$((PASS + 1))
  printf 'PASS: deck/deck_watchdog.sh contains no /system/bin/sh or /system/bin/am references\n'
fi

# --- 16. boot/stage2-service.sh mount + port 8400 readiness and timeout abort ---
STAGE2_BIN="$TMPDIR_ROOT/stage2_bin"
mkdir -p "$STAGE2_BIN"
STAGE2_CHROOT_CALLS="$TMPDIR_ROOT/stage2_chroot_calls"
STAGE2_LOG_FILE="$TMPDIR_ROOT/stage2.log"

cat > "$STAGE2_BIN/chroot" <<EOF
#!/bin/sh
printf 'chroot %s\n' "\$*" >> "$STAGE2_CHROOT_CALLS"
exit 0
EOF
cat > "$STAGE2_BIN/netstat" <<'EOF'
#!/bin/sh
printf 'tcp 0 0 127.0.0.1:8400 0.0.0.0:* LISTEN\n'
EOF
chmod 755 "$STAGE2_BIN/chroot" "$STAGE2_BIN/netstat"

# 16a. All 6 mounts present + port 8400 listening -> wait_for_chroot_ready passes
if (
  DECK_STAGE2_LIB_ONLY=1
  CH="$PREP_CH"
  PROC_MOUNTS="$PREP_MOUNTS"
  STAGE2_MAX_WAIT_ITERS=1
  STAGE2_WAIT_SLEEP=0
  PATH="$STAGE2_BIN:$ORIG_PATH"
  . "$REPO_ROOT/boot/stage2-service.sh"
  wait_for_chroot_ready "$PREP_CH" "$PREP_MOUNTS"
); then
  PASS=$((PASS + 1))
  printf 'PASS: stage2-service.sh wait_for_chroot_ready passes when mounts and port 8400 are ready\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: stage2-service.sh wait_for_chroot_ready failed despite ready mounts and port 8400\n' >&2
fi

# 16b. Port 8400 unreachable -> stage2-service.sh logs timeout, exits non-zero, skips chroot
: > "$STAGE2_CHROOT_CALLS"
: > "$STAGE2_LOG_FILE"
cat > "$STAGE2_BIN/netstat" <<'EOF'
#!/bin/sh
printf 'tcp 0 0 127.0.0.1:2222 0.0.0.0:* LISTEN\n'
EOF
chmod 755 "$STAGE2_BIN/netstat"

if (
  CH="$PREP_CH" \
  PROC_MOUNTS="$PREP_MOUNTS" \
  STAGE2_LOG="$STAGE2_LOG_FILE" \
  STAGE2_MAX_WAIT_ITERS=1 \
  STAGE2_WAIT_SLEEP=0 \
  PATH="$STAGE2_BIN:$ORIG_PATH" \
  sh "$REPO_ROOT/boot/stage2-service.sh"
); then
  FAIL=$((FAIL + 1))
  printf 'FAIL: stage2-service.sh should exit non-zero when port 8400 is unreachable\n' >&2
elif grep -q "deck port 8400 unreachable" "$STAGE2_LOG_FILE" && [ ! -s "$STAGE2_CHROOT_CALLS" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: stage2-service.sh logs timeout and aborts without chroot when port 8400 is unreachable\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: stage2-service.sh port-8400 timeout behavior wrong (log=%s, chroot=%s)\n' \
    "$(cat "$STAGE2_LOG_FILE")" "$(cat "$STAGE2_CHROOT_CALLS")" >&2
fi

# 16c. Port 8400 reachable but a required chroot mount is missing -> logs missing mount, exits non-zero, skips chroot
: > "$STAGE2_CHROOT_CALLS"
: > "$STAGE2_LOG_FILE"
cat > "$STAGE2_BIN/netstat" <<'EOF'
#!/bin/sh
printf 'tcp 0 0 127.0.0.1:8400 0.0.0.0:* LISTEN\n'
EOF
chmod 755 "$STAGE2_BIN/netstat"

PARTIAL_MOUNTS="$TMPDIR_ROOT/stage2_partial_mounts"
grep -v " $PREP_CH/tmp " "$PREP_MOUNTS" > "$PARTIAL_MOUNTS"

if (
  CH="$PREP_CH" \
  PROC_MOUNTS="$PARTIAL_MOUNTS" \
  STAGE2_LOG="$STAGE2_LOG_FILE" \
  STAGE2_MAX_WAIT_ITERS=1 \
  STAGE2_WAIT_SLEEP=0 \
  PATH="$STAGE2_BIN:$ORIG_PATH" \
  sh "$REPO_ROOT/boot/stage2-service.sh"
); then
  FAIL=$((FAIL + 1))
  printf 'FAIL: stage2-service.sh should exit non-zero when a required mount is missing\n' >&2
elif grep -q "required chroot mount missing: $PREP_CH/tmp" "$STAGE2_LOG_FILE" && [ ! -s "$STAGE2_CHROOT_CALLS" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: stage2-service.sh logs missing mount and aborts without chroot on timeout\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: stage2-service.sh missing-mount timeout behavior wrong (log=%s, chroot=%s)\n' \
    "$(cat "$STAGE2_LOG_FILE")" "$(cat "$STAGE2_CHROOT_CALLS")" >&2
fi

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
