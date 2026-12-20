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

# 10b. Verify production deck/deck_watchdog.sh has zero deck/lab coupling and
#      test optional wifi_motion_lab trust checks in isolated deck/lab/wifi_motion_lab_ctl.sh
if grep -q 'deck/lab\|wifi_motion_lab' "$REPO_ROOT/deck/deck_watchdog.sh"; then
  FAIL=$((FAIL + 1))
  printf 'FAIL: deck/deck_watchdog.sh still references deck/lab or wifi_motion_lab\n' >&2
else
  PASS=$((PASS + 1))
  printf 'PASS: deck/deck_watchdog.sh contains zero deck/lab or wifi_motion_lab references\n'
fi

DECK_LAB_CTL_LIB_ONLY=1
# shellcheck source=../deck/lab/wifi_motion_lab_ctl.sh
. "$REPO_ROOT/deck/lab/wifi_motion_lab_ctl.sh"

LAB_DIR="$GOOD_DIR/lab"
mkdir -p "$LAB_DIR"
chmod 700 "$LAB_DIR"
LAB_SCRIPT="$LAB_DIR/wifi_motion_lab.py"
printf '#!/usr/bin/env python3\nprint("ok")\n' > "$LAB_SCRIPT"
chmod 700 "$LAB_SCRIPT"

assert_pass "0700 lab/wifi_motion_lab.py in 0700 lab and 0700 deck passes isolated check_wifi_motion_lab_target" \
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
assert_fail "symlinked lab directory is rejected by isolated check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$SYM_LAB_DIR/wifi_motion_lab.py" "$CURRENT_UID"

# Re-source deck_watchdog.sh so subsequent tests exercise production watchdog functions directly
DECK_WATCHDOG_LIB_ONLY=1
# shellcheck source=../deck/deck_watchdog.sh
. "$REPO_ROOT/deck/deck_watchdog.sh"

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

# 12. Relative daemon path resolution (lte/lte_watch -> /root/deck/lte/lte_watch.py) and FILES manifest
RESOLVED_LTE=$(resolve_daemon_script "lte/lte_watch" "/root/deck")
if [ "$RESOLVED_LTE" = "/root/deck/lte/lte_watch.py" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: resolve_daemon_script resolves lte/lte_watch to /root/deck/lte/lte_watch.py\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: resolve_daemon_script returned "%s" (expected /root/deck/lte/lte_watch.py)\n' "$RESOLVED_LTE" >&2
fi

for _req in lte/lte_watch rf_watchdog usb_pull modem_log gnss_log; do
  case " $FILES " in
    *" $_req "*)
      PASS=$((PASS + 1))
      printf 'PASS: FILES includes %s\n' "$_req"
      ;;
    *)
      FAIL=$((FAIL + 1))
      printf 'FAIL: FILES missing %s (FILES="%s")\n' "$_req" "$FILES" >&2
      ;;
  esac
done

# 13. Trust checks on /root/deck/lte subdirectory for lte/lte_watch.py
LTE_SUBDIR="$GOOD_DIR/lte"
mkdir -p "$LTE_SUBDIR"
chmod 700 "$LTE_SUBDIR"
LTE_SCRIPT=$(resolve_daemon_script "lte/lte_watch" "$GOOD_DIR")
printf '#!/usr/bin/python3\nprint("ok")\n' > "$LTE_SCRIPT"
chmod 700 "$LTE_SCRIPT"

assert_pass "0700 lte/lte_watch.py in 0700 lte subdir passes verify_trusted_script" \
  verify_trusted_script "$LTE_SCRIPT" "$CURRENT_UID"

if [ "$CURRENT_UID" != "0" ]; then
  assert_fail "non-root-owned lte/ subdir is rejected by default uid 0 check" \
    verify_trusted_script "$LTE_SCRIPT"
  assert_err_contains "non-root lte/ rejection mentions uid mismatch" "expected 0"
fi

chmod 770 "$LTE_SUBDIR"
assert_fail "group-writable lte/ subdir is rejected" \
  verify_trusted_script "$LTE_SCRIPT" "$CURRENT_UID"
chmod 700 "$LTE_SUBDIR"

# 14. Mode-matrix regression tests for boot/99-deck.sh (mksh-safe POSIX case checks)
MODE_MOCK_BIN="$TMPDIR_ROOT/mode_mock_bin"
mkdir -p "$MODE_MOCK_BIN"
cat > "$MODE_MOCK_BIN/stat" <<'EOF'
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
chmod 755 "$MODE_MOCK_BIN/stat"

MODE_TEST_DIR="$TMPDIR_ROOT/boot99_mode_matrix"
mkdir -p "$MODE_TEST_DIR"
chmod 700 "$MODE_TEST_DIR"
MODE_TEST_SCRIPT="$MODE_TEST_DIR/script.sh"
MODE_TEST_LOG="$MODE_TEST_DIR/deck.log"
printf '#!/bin/sh\necho ok\n' > "$MODE_TEST_SCRIPT"
printf 'log\n' > "$MODE_TEST_LOG"
chmod 700 "$MODE_TEST_SCRIPT"
chmod 600 "$MODE_TEST_LOG"

SAFE_MODES="0755 0750 0700 0644 0640 0600 2755"
UNSAFE_MODES="0777 0776 0775 0770 0720 0664 0602 0020 0002"

PATH="$MODE_MOCK_BIN:$ORIG_PATH"
MOCK_STAT_UID="0"
MOCK_STAT_DEFAULT_MODE="0700"
export MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE

for _m in $SAFE_MODES; do
  MOCK_STAT_MODE="$_m"
  export MOCK_STAT_MODE

  MOCK_STAT_TARGET="$MODE_TEST_DIR"
  export MOCK_STAT_TARGET
  assert_pass "boot/99-deck.sh verify_trusted_dir accepts safe mode $_m" \
    verify_trusted_dir "$MODE_TEST_DIR" 0

  MOCK_STAT_TARGET="$MODE_TEST_SCRIPT"
  export MOCK_STAT_TARGET
  assert_pass "boot/99-deck.sh verify_trusted_script accepts safe mode $_m" \
    verify_trusted_script "$MODE_TEST_SCRIPT" 0

  MOCK_STAT_TARGET="$MODE_TEST_LOG"
  export MOCK_STAT_TARGET
  assert_pass "boot/99-deck.sh verify_trusted_log accepts safe mode $_m" \
    verify_trusted_log "$MODE_TEST_LOG" 0
done

for _m in $UNSAFE_MODES; do
  MOCK_STAT_MODE="$_m"
  export MOCK_STAT_MODE

  MOCK_STAT_TARGET="$MODE_TEST_DIR"
  export MOCK_STAT_TARGET
  assert_fail "boot/99-deck.sh verify_trusted_dir rejects unsafe mode $_m" \
    verify_trusted_dir "$MODE_TEST_DIR" 0
  assert_err_contains "boot/99-deck.sh verify_trusted_dir unsafe mode $_m error format" "unsafe mode $_m (group/world-writable)"

  MOCK_STAT_TARGET="$MODE_TEST_SCRIPT"
  export MOCK_STAT_TARGET
  assert_fail "boot/99-deck.sh verify_trusted_script rejects unsafe mode $_m" \
    verify_trusted_script "$MODE_TEST_SCRIPT" 0
  assert_err_contains "boot/99-deck.sh verify_trusted_script unsafe mode $_m error format" "unsafe mode $_m (group/world-writable)"

  MOCK_STAT_TARGET="$MODE_TEST_LOG"
  export MOCK_STAT_TARGET
  assert_fail "boot/99-deck.sh verify_trusted_log rejects unsafe mode $_m" \
    verify_trusted_log "$MODE_TEST_LOG" 0
  assert_err_contains "boot/99-deck.sh verify_trusted_log unsafe mode $_m error format" "unsafe mode $_m (group/world-writable)"
done

for _bad in "" "0888" "rwxr-xr-x"; do
  MOCK_STAT_MODE="$_bad"
  export MOCK_STAT_MODE
  MOCK_STAT_TARGET="$MODE_TEST_DIR"
  export MOCK_STAT_TARGET
  assert_fail "boot/99-deck.sh verify_trusted_dir fails closed on invalid stat mode '$_bad'" \
    verify_trusted_dir "$MODE_TEST_DIR" 0
done

unset MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE MOCK_STAT_MODE MOCK_STAT_TARGET
PATH="$ORIG_PATH"

# 15. Static regression check: block leading-zero octal arithmetic in $(( ... )) across boot/*.sh
OCTAL_ARITH_HITS=$(grep -En '(&[[:space:]]*0[0-7]+|\$\(\([^)]*([^0-9a-zA-Z_]|^)0([0-7]|\$))' "$REPO_ROOT"/boot/*.sh || true)
if [ -z "$OCTAL_ARITH_HITS" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: static check confirms zero leading-zero octal arithmetic in boot/*.sh\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: leading-zero octal arithmetic detected in boot/*.sh:\n%s\n' "$OCTAL_ARITH_HITS" >&2
fi

# 16. boot/99-deck.sh main_loop() trust enforcement & opt-in DECK_BIND_HOST tests
REAL_STAT=$(command -v stat)

setup_boot_main_loop_case() {
  _mlc_name="$1"
  ML_CASE_DIR="$TMPDIR_ROOT/$_mlc_name"
  ML_MOCK_BIN="$ML_CASE_DIR/mock_bin"
  ML_STATE_DIR="$ML_CASE_DIR/state"
  CH="$ML_CASE_DIR/chroot"
  DECK_DIR="$CH/root/deck"
  LOG_DIR="$DECK_DIR/logs"
  HOST_LOG="$LOG_DIR/deck.log"
  CHROOT_LOG="/root/deck/logs/deck.log"
  KMSG="$ML_CASE_DIR/kmsg"
  PROC_MOUNTS="$ML_CASE_DIR/proc_mounts"
  BOOT_HEALTH_FILE="$ML_CASE_DIR/edge-core/boot-health.state"
  BOOT_HEALTH_EXPECTED_UID=0
  BCB_HELPER="$ML_CASE_DIR/missing_bcb.sh"
  PIL_STATUS_FILE="$ML_CASE_DIR/missing_pil"
  PIL_FIRMWARE_IMAGE_DIR="$ML_CASE_DIR/missing_fw"
  PSTORE_DIR="$ML_CASE_DIR/missing_pstore"
  MOUNT_MAX_ATTEMPTS=1
  MOUNT_INITIAL_DELAY=1
  LOOP_INTERVAL=1
  BOOT_BACKOFF_BASE=1
  BOOT_BACKOFF_MAX=2
  BOOT_DEGRADED_THRESHOLD=2
  BOOT_HUNG_THRESHOLD=4
  BOOT_DAEMON_VERIFY_DELAY=0
  BOOT_MAX_LOOPS=1
  DECK_BIND_HOST=""
  DECK_BIND_HOST_FILE=""
  RESOLVED_DECK_BIND_HOST=""
  TRUST_ERR=""
  MOUNT_ERR=""

  mkdir -p "$ML_MOCK_BIN" "$ML_STATE_DIR" "$ML_CASE_DIR/edge-core" "$LOG_DIR"
  chmod 755 "$CH" "$CH/root"
  chmod 700 "$ML_CASE_DIR/edge-core" "$DECK_DIR" "$LOG_DIR"
  printf '#!/usr/bin/env python3\nprint("supervisor")\n' > "$DECK_DIR/deck_supervisor.py"
  chmod 700 "$DECK_DIR/deck_supervisor.py"
  : > "$HOST_LOG"
  chmod 600 "$HOST_LOG"
  : > "$KMSG"
  : > "$ML_STATE_DIR/chroot.log"
  : > "$ML_STATE_DIR/chroot_env.log"
  cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
tmpfs $CH/data/vendor/wifi/wpa/sockets tmpfs rw 0 0
ext4 $CH/system ext4 ro 0 0
ext4 $CH/apex/com.android.runtime ext4 ro 0 0
ext4 $CH/data/adb/edge-core/wifiscan ext4 rw 0 0
EOF

  # Mock stat returning uid 0 (or overridden MOCK_UID_TARGET/MOCK_UID_VAL) with real file mode
  cat > "$ML_MOCK_BIN/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  if [ -n "\${MOCK_UID_TARGET:-}" ] && [ "\${3:-}" = "\${MOCK_UID_TARGET:-}" ]; then
    printf '%s\n' "\${MOCK_UID_VAL:-2000}"
  else
    printf '0\n'
  fi
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%a" ]; then
  exec "$REAL_STAT" -c '%a' "\$3"
fi
exec "$REAL_STAT" "\$@"
EOF
  chmod 755 "$ML_MOCK_BIN/stat"

  cat > "$ML_MOCK_BIN/sleep" <<'EOF'
#!/bin/sh
exit 0
EOF
  chmod 755 "$ML_MOCK_BIN/sleep"

  cat > "$ML_MOCK_BIN/sync" <<'EOF'
#!/bin/sh
exit 0
EOF
  chmod 755 "$ML_MOCK_BIN/sync"

  cat > "$ML_MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
  chmod 755 "$ML_MOCK_BIN/mount"

  cat > "$ML_MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$ML_STATE_DIR/chroot.log"
printf 'DECK_BIND_HOST=%s\n' "\${DECK_BIND_HOST-<unset>}" >> "$ML_STATE_DIR/chroot_env.log"
case "\$*" in
  *"/usr/bin/python3 -u /root/deck/deck_supervisor.py"*) : > "$ML_STATE_DIR/sup_up" ;;
  *"sshd -p 2222"*) : > "$ML_STATE_DIR/sshd_up" ;;
esac
exit 0
EOF
  chmod 755 "$ML_MOCK_BIN/chroot"

  cat > "$ML_MOCK_BIN/pgrep" <<EOF
#!/bin/sh
case "\$*" in
  *"/usr/bin/python3 -u /root/deck/deck_supervisor.py"*) [ -f "$ML_STATE_DIR/sup_up" ] && exit 0 || exit 1 ;;
  *"sshd -p 2222"*) [ -f "$ML_STATE_DIR/sshd_up" ] && exit 0 || exit 1 ;;
esac
exit 1
EOF
  chmod 755 "$ML_MOCK_BIN/pgrep"

  PATH="$ML_MOCK_BIN:$ORIG_PATH"
}

teardown_boot_main_loop_case() {
  unset MOCK_UID_TARGET MOCK_UID_VAL
  DECK_BIND_HOST=""
  DECK_BIND_HOST_FILE=""
  RESOLVED_DECK_BIND_HOST=""
  PATH="$ORIG_PATH"
}

assert_str_contains() {
  _asc_name="$1"
  _asc_needle="$2"
  _asc_haystack="$3"
  case "$_asc_haystack" in
    *"$_asc_needle"*)
      PASS=$((PASS + 1))
      printf 'PASS: %s\n' "$_asc_name"
      ;;
    *)
      FAIL=$((FAIL + 1))
      printf 'FAIL: %s (expected to contain "%s")\n' "$_asc_name" "$_asc_needle" >&2
      ;;
  esac
}

assert_str_not_contains() {
  _asnc_name="$1"
  _asnc_needle="$2"
  _asnc_haystack="$3"
  case "$_asnc_haystack" in
    *"$_asnc_needle"*)
      FAIL=$((FAIL + 1))
      printf 'FAIL: %s (expected NOT to contain "%s")\n' "$_asnc_name" "$_asnc_needle" >&2
      ;;
    *)
      PASS=$((PASS + 1))
      printf 'PASS: %s\n' "$_asnc_name"
      ;;
  esac
}

# 16a. Untrusted deck_supervisor.py (symlink, group-writable, wrong UID) is refused by main_loop()
setup_boot_main_loop_case "ml_refuse_symlink_sup"
rm -f "$DECK_DIR/deck_supervisor.py"
printf '#!/usr/bin/env python3\n' > "$ML_CASE_DIR/decoy_sup.py"
chmod 700 "$ML_CASE_DIR/decoy_sup.py"
ln -s "$ML_CASE_DIR/decoy_sup.py" "$DECK_DIR/deck_supervisor.py"
main_loop 2>/dev/null
CHROOT_OUT=$(cat "$ML_STATE_DIR/chroot.log")
LOG_OUT=$(cat "$HOST_LOG")
HEALTH_OUT=$(cat "$BOOT_HEALTH_FILE")
assert_str_not_contains "main_loop() refuses to chroot-launch symlinked deck_supervisor.py" "deck_supervisor.py" "$CHROOT_OUT"
assert_str_not_contains "main_loop() never falls back to deck_watchdog.sh on symlinked supervisor" "deck_watchdog.sh" "$CHROOT_OUT"
assert_str_contains "main_loop() logs REFUSED deck_supervisor.py for symlink" "REFUSED deck_supervisor.py:" "$LOG_OUT"
assert_str_contains "main_loop() records stage1_watchdog refusal in boot-health.state" "phase=stage1_watchdog" "$HEALTH_OUT"
teardown_boot_main_loop_case

setup_boot_main_loop_case "ml_refuse_writable_sup"
chmod 777 "$DECK_DIR/deck_supervisor.py"
main_loop 2>/dev/null
CHROOT_OUT=$(cat "$ML_STATE_DIR/chroot.log")
LOG_OUT=$(cat "$HOST_LOG")
assert_str_not_contains "main_loop() refuses to chroot-launch world-writable deck_supervisor.py" "deck_supervisor.py" "$CHROOT_OUT"
assert_str_contains "main_loop() logs unsafe mode refusal for deck_supervisor.py" "unsafe mode" "$LOG_OUT"
teardown_boot_main_loop_case

setup_boot_main_loop_case "ml_refuse_nonroot_sup"
MOCK_UID_TARGET="$DECK_DIR/deck_supervisor.py"
MOCK_UID_VAL="2000"
export MOCK_UID_TARGET MOCK_UID_VAL
main_loop 2>/dev/null
CHROOT_OUT=$(cat "$ML_STATE_DIR/chroot.log")
LOG_OUT=$(cat "$HOST_LOG")
assert_str_not_contains "main_loop() refuses to chroot-launch non-root deck_supervisor.py" "deck_supervisor.py" "$CHROOT_OUT"
assert_str_contains "main_loop() logs uid mismatch refusal for deck_supervisor.py" "expected 0" "$LOG_OUT"
teardown_boot_main_loop_case

# 16b. Trusted deck_supervisor.py default launch omits DECK_BIND_HOST (logged & log-fallback paths)
setup_boot_main_loop_case "ml_default_loopback_logged"
main_loop 2>/dev/null
CHROOT_OUT=$(cat "$ML_STATE_DIR/chroot.log")
HEALTH_OUT=$(cat "$BOOT_HEALTH_FILE")
assert_str_contains "main_loop() launches /usr/bin/python3 -u /root/deck/deck_supervisor.py in logged path" "/usr/bin/python3 -u /root/deck/deck_supervisor.py >> /root/deck/logs/deck.log" "$CHROOT_OUT"
assert_str_not_contains "main_loop() logged path does not launch deck_watchdog.sh" "deck_watchdog.sh" "$CHROOT_OUT"
assert_str_not_contains "main_loop() logged path omits DECK_BIND_HOST by default" "DECK_BIND_HOST" "$CHROOT_OUT"
assert_str_contains "main_loop() reaches HEALTHY after launching deck_supervisor.py" "status=HEALTHY" "$HEALTH_OUT"
teardown_boot_main_loop_case

setup_boot_main_loop_case "ml_default_loopback_untrusted_log"
chmod 666 "$HOST_LOG"
main_loop 2>/dev/null
CHROOT_OUT=$(cat "$ML_STATE_DIR/chroot.log")
assert_str_contains "main_loop() launches /usr/bin/python3 -u /root/deck/deck_supervisor.py in log-fallback path" "/usr/bin/python3 -u /root/deck/deck_supervisor.py >/dev/null 2>&1" "$CHROOT_OUT"
assert_str_not_contains "main_loop() log-fallback path does not launch deck_watchdog.sh" "deck_watchdog.sh" "$CHROOT_OUT"
assert_str_not_contains "main_loop() log-fallback path omits DECK_BIND_HOST by default" "DECK_BIND_HOST" "$CHROOT_OUT"
teardown_boot_main_loop_case

# 16c. Opt-in DECK_BIND_HOST via environment variable is forwarded into chroot
setup_boot_main_loop_case "ml_optin_env_bind_host"
DECK_BIND_HOST="192.168.1.50"
main_loop 2>/dev/null
CHROOT_OUT=$(cat "$ML_STATE_DIR/chroot.log")
assert_str_contains "main_loop() forwards explicit DECK_BIND_HOST env into chroot" "DECK_BIND_HOST=192.168.1.50" "$CHROOT_OUT"
assert_str_contains "main_loop() still launches deck_supervisor.py with explicit DECK_BIND_HOST" "/usr/bin/python3 -u /root/deck/deck_supervisor.py" "$CHROOT_OUT"
teardown_boot_main_loop_case

# 16d. Opt-in DECK_BIND_HOST via trusted root-owned config file is forwarded; untrusted file is ignored
setup_boot_main_loop_case "ml_optin_trusted_file_bind_host"
DECK_BIND_HOST_FILE="$DECK_DIR/deck_bind_host"
printf '# operator LAN bind config\nDECK_BIND_HOST=0.0.0.0\n' > "$DECK_BIND_HOST_FILE"
chmod 600 "$DECK_BIND_HOST_FILE"
main_loop 2>/dev/null
CHROOT_OUT=$(cat "$ML_STATE_DIR/chroot.log")
assert_str_contains "main_loop() forwards DECK_BIND_HOST from trusted config file" "DECK_BIND_HOST=0.0.0.0" "$CHROOT_OUT"
teardown_boot_main_loop_case

setup_boot_main_loop_case "ml_reject_untrusted_file_bind_host"
DECK_BIND_HOST_FILE="$DECK_DIR/deck_bind_host"
printf '0.0.0.0\n' > "$DECK_BIND_HOST_FILE"
chmod 666 "$DECK_BIND_HOST_FILE"
main_loop 2>/dev/null
CHROOT_OUT=$(cat "$ML_STATE_DIR/chroot.log")
LOG_OUT=$(cat "$HOST_LOG")
assert_str_not_contains "main_loop() ignores world-writable DECK_BIND_HOST file" "DECK_BIND_HOST" "$CHROOT_OUT"
assert_str_contains "main_loop() logs warning for untrusted DECK_BIND_HOST file" "ignoring untrusted DECK_BIND_HOST file" "$LOG_OUT"
teardown_boot_main_loop_case

# 16e. Malicious/invalid DECK_BIND_HOST env value is rejected and stripped before chroot
setup_boot_main_loop_case "ml_reject_invalid_env_bind_host"
DECK_BIND_HOST="0.0.0.0; touch /tmp/pwn"
export DECK_BIND_HOST
main_loop 2>/dev/null
unset DECK_BIND_HOST
CHROOT_OUT=$(cat "$ML_STATE_DIR/chroot.log")
CHROOT_ENV_OUT=$(cat "$ML_STATE_DIR/chroot_env.log")
LOG_OUT=$(cat "$HOST_LOG")
assert_str_not_contains "main_loop() does not forward shell-injection DECK_BIND_HOST into chroot args" "DECK_BIND_HOST" "$CHROOT_OUT"
assert_str_contains "main_loop() unsets invalid DECK_BIND_HOST before invoking chroot" "DECK_BIND_HOST=<unset>" "$CHROOT_ENV_OUT"
assert_str_contains "main_loop() logs warning for invalid DECK_BIND_HOST" "ignoring invalid DECK_BIND_HOST" "$LOG_OUT"
teardown_boot_main_loop_case

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
