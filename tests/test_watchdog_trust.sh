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

# Verify launch_wifi_motion_lab defaults to --transitions-only and honors DECK_WIFI_MOTION_LAB_LOG_SAMPLES=1
printf '#!/usr/bin/env python3\nimport sys\nprint(" ".join(sys.argv[1:]))\n' > "$LAB_SCRIPT"
chmod 700 "$LAB_SCRIPT"
_default_lab_args=$(DECK="$GOOD_DIR" DECK_LAB_RUNTIME_ROOT="$TMPDIR_ROOT/lab_rt" \
  DECK_ENABLE_WIFI_MOTION_LAB=1 launch_wifi_motion_lab "$CURRENT_UID" --max-samples 1)
if [ "$_default_lab_args" = "--transitions-only --max-samples 1" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: launch_wifi_motion_lab passes --transitions-only by default\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: launch_wifi_motion_lab expected "--transitions-only --max-samples 1", got "%s"\n' "$_default_lab_args" >&2
fi
_override_lab_args=$(DECK="$GOOD_DIR" DECK_LAB_RUNTIME_ROOT="$TMPDIR_ROOT/lab_rt" \
  DECK_ENABLE_WIFI_MOTION_LAB=1 DECK_WIFI_MOTION_LAB_LOG_SAMPLES=1 \
  launch_wifi_motion_lab "$CURRENT_UID" --max-samples 1)
if [ "$_override_lab_args" = "--max-samples 1" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: launch_wifi_motion_lab omits --transitions-only when DECK_WIFI_MOTION_LAB_LOG_SAMPLES=1\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: launch_wifi_motion_lab override expected "--max-samples 1", got "%s"\n' "$_override_lab_args" >&2
fi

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

# 14. Mode-matrix regression tests for boot/99-deck.sh and deck/deck_watchdog.sh (mksh-safe POSIX case checks)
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

run_mode_matrix_suite() {
  _mm_label="$1"

  PATH="$MODE_MOCK_BIN:$ORIG_PATH"
  MOCK_STAT_UID="0"
  MOCK_STAT_DEFAULT_MODE="0700"
  export MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE

  for _m in $SAFE_MODES; do
    MOCK_STAT_MODE="$_m"
    export MOCK_STAT_MODE

    MOCK_STAT_TARGET="$MODE_TEST_DIR"
    export MOCK_STAT_TARGET
    assert_pass "$_mm_label verify_trusted_dir accepts safe mode $_m" \
      verify_trusted_dir "$MODE_TEST_DIR" 0

    MOCK_STAT_TARGET="$MODE_TEST_SCRIPT"
    export MOCK_STAT_TARGET
    assert_pass "$_mm_label verify_trusted_script accepts safe mode $_m" \
      verify_trusted_script "$MODE_TEST_SCRIPT" 0

    MOCK_STAT_TARGET="$MODE_TEST_LOG"
    export MOCK_STAT_TARGET
    assert_pass "$_mm_label verify_trusted_log accepts safe mode $_m" \
      verify_trusted_log "$MODE_TEST_LOG" 0
  done

  for _m in $UNSAFE_MODES; do
    MOCK_STAT_MODE="$_m"
    export MOCK_STAT_MODE

    MOCK_STAT_TARGET="$MODE_TEST_DIR"
    export MOCK_STAT_TARGET
    assert_fail "$_mm_label verify_trusted_dir rejects unsafe mode $_m" \
      verify_trusted_dir "$MODE_TEST_DIR" 0
    assert_err_contains "$_mm_label verify_trusted_dir unsafe mode $_m error format" "unsafe mode $_m (group/world-writable)"

    MOCK_STAT_TARGET="$MODE_TEST_SCRIPT"
    export MOCK_STAT_TARGET
    assert_fail "$_mm_label verify_trusted_script rejects unsafe mode $_m" \
      verify_trusted_script "$MODE_TEST_SCRIPT" 0
    assert_err_contains "$_mm_label verify_trusted_script unsafe mode $_m error format" "unsafe mode $_m (group/world-writable)"

    MOCK_STAT_TARGET="$MODE_TEST_LOG"
    export MOCK_STAT_TARGET
    assert_fail "$_mm_label verify_trusted_log rejects unsafe mode $_m" \
      verify_trusted_log "$MODE_TEST_LOG" 0
    assert_err_contains "$_mm_label verify_trusted_log unsafe mode $_m error format" "unsafe mode $_m (group/world-writable)"
  done

  for _bad in "" "0888" "rwxr-xr-x"; do
    MOCK_STAT_MODE="$_bad"
    export MOCK_STAT_MODE
    MOCK_STAT_TARGET="$MODE_TEST_DIR"
    export MOCK_STAT_TARGET
    assert_fail "$_mm_label verify_trusted_dir fails closed on invalid stat mode '$_bad'" \
      verify_trusted_dir "$MODE_TEST_DIR" 0
  done

  unset MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE MOCK_STAT_MODE MOCK_STAT_TARGET
  PATH="$ORIG_PATH"
}

run_mode_matrix_suite "boot/99-deck.sh"

DECK_WATCHDOG_LIB_ONLY=1
# shellcheck source=../deck/deck_watchdog.sh
. "$REPO_ROOT/deck/deck_watchdog.sh"
run_mode_matrix_suite "deck/deck_watchdog.sh"

# 15. Static regression check: block leading-zero octal arithmetic in $(( ... )) across boot/*.sh and deck/*.sh
OCTAL_ARITH_HITS=$(grep -En '(&[[:space:]]*0[0-7]+|\$\(\([^)]*([^0-9a-zA-Z_]|^)0([0-7]|\$))' "$REPO_ROOT"/boot/*.sh "$REPO_ROOT"/deck/*.sh || true)
if [ -z "$OCTAL_ARITH_HITS" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: static check confirms zero leading-zero octal arithmetic in boot/*.sh and deck/*.sh\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: leading-zero octal arithmetic detected in boot/*.sh or deck/*.sh:\n%s\n' "$OCTAL_ARITH_HITS" >&2
fi

# 16. /proc cmdline matching and sh -c wrapper immunity in deck/deck_watchdog.sh
FAKE_PROC="$TMPDIR_ROOT/fake_proc"
mkdir -p "$FAKE_PROC/101" "$FAKE_PROC/102" "$FAKE_PROC/103" "$FAKE_PROC/104" "$FAKE_PROC/105" "$FAKE_PROC/106"

# PID 101: lingering sh -c wrapper for dead python daemon (must NOT count as alive)
printf '/system/bin/sh\0-c\0/usr/bin/python3 -u /root/deck/deck_server.py\0' > "$FAKE_PROC/101/cmdline"
# PID 102: real python3 -u daemon (MUST count as alive)
printf '/usr/bin/python3\0-u\0/root/deck/rf_collector.py\0' > "$FAKE_PROC/102/cmdline"
# PID 103: lingering sh -c wrapper for ble_poll.sh (must NOT count as alive)
printf '/bin/sh\0-c\0/system/bin/sh /root/deck/ble_poll.sh\0' > "$FAKE_PROC/103/cmdline"
# PID 104: real shell interpreter running ble_poll.sh (MUST count as alive)
printf '/system/bin/sh\0/root/deck/ble_poll_live.sh\0' > "$FAKE_PROC/104/cmdline"
# PID 105: sh -c wrapper mentioning kiosk package (must NOT count as alive)
printf '/system/bin/sh\0-c\0am start com.local.deckkiosk\0' > "$FAKE_PROC/105/cmdline"
# PID 106: real kiosk process (MUST count as alive)
printf 'com.local.deckkiosk\0\0\0' > "$FAKE_PROC/106/cmdline"

assert_fail "sh -c wrapper does not mask dead python daemon" \
  is_python_daemon_alive "/root/deck/deck_server.py" "$FAKE_PROC"
assert_pass "real /usr/bin/python3 -u daemon is detected as alive" \
  is_python_daemon_alive "/root/deck/rf_collector.py" "$FAKE_PROC"
assert_fail "sh -c wrapper does not mask dead ble_poll.sh" \
  is_shell_daemon_alive "/root/deck/ble_poll.sh" "$FAKE_PROC"
assert_pass "real /system/bin/sh ble_poll_live.sh is detected as alive" \
  is_shell_daemon_alive "/root/deck/ble_poll_live.sh" "$FAKE_PROC"
assert_pass "real kiosk package argv[0] is detected as alive" \
  is_kiosk_alive "com.local.deckkiosk" "$FAKE_PROC"
_kpid=$(find_kiosk_pid "com.local.deckkiosk" "$FAKE_PROC")
if [ "$_kpid" = "106" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: find_kiosk_pid returns real kiosk pid 106 (not sh -c wrapper 105)\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: find_kiosk_pid expected 106, got "%s"\n' "$_kpid" >&2
fi

# Verify supervise_once relaunches dead daemon even when a lingering sh -c wrapper exists in /proc
SUP_DIR="$TMPDIR_ROOT/sup_relaunch"
SUP_BIN="$SUP_DIR/bin"
SUP_DECK="$SUP_DIR/deck"
SUP_PROC="$SUP_DIR/proc"
SUP_CALLS="$SUP_DIR/launched.log"
mkdir -p "$SUP_BIN" "$SUP_DECK/logs" "$SUP_PROC/201" "$SUP_PROC/202" "$SUP_PROC/203"
chmod 700 "$SUP_DECK" "$SUP_DECK/logs"
printf '#!/usr/bin/python3\nprint("ok")\n' > "$SUP_DECK/demo_daemon.py"
printf '#!/bin/sh\necho ble\n' > "$SUP_DECK/ble_poll.sh"
chmod 700 "$SUP_DECK/demo_daemon.py" "$SUP_DECK/ble_poll.sh"
: > "$SUP_CALLS"

cat > "$SUP_BIN/mock_python3" <<EOF
#!/bin/sh
printf 'PY:%s\n' "\$*" >> "$SUP_CALLS"
EOF
cat > "$SUP_BIN/mock_sh" <<EOF
#!/bin/sh
printf 'SH:%s\n' "\$*" >> "$SUP_CALLS"
EOF
cat > "$SUP_BIN/mock_am" <<EOF
#!/bin/sh
printf 'AM:%s\n' "\$*" >> "$SUP_CALLS"
EOF
cat > "$SUP_BIN/setsid" <<'EOF'
#!/bin/sh
exec "$@"
EOF
chmod 755 "$SUP_BIN/mock_python3" "$SUP_BIN/mock_sh" "$SUP_BIN/mock_am" "$SUP_BIN/setsid"

# Seed lingering sh -c wrappers for demo_daemon.py and ble_poll.sh, plus a live kiosk
printf '/bin/sh\0-c\0%s -u %s\0' "$SUP_BIN/mock_python3" "$SUP_DECK/demo_daemon.py" > "$SUP_PROC/201/cmdline"
printf '/bin/sh\0-c\0%s %s\0' "$SUP_BIN/mock_sh" "$SUP_DECK/ble_poll.sh" > "$SUP_PROC/202/cmdline"
printf 'com.local.deckkiosk\0' > "$SUP_PROC/203/cmdline"

DECK="$SUP_DECK"
LOG_DIR="$SUP_DECK/logs"
LOG="$LOG_DIR/deck.log"
KMSG="$SUP_DIR/kmsg"
: > "$KMSG"
FILES="demo_daemon"
PYTHON_BIN="$SUP_BIN/mock_python3"
SH_BIN="$SUP_BIN/mock_sh"
AM_BIN="$SUP_BIN/mock_am"
PROC_ROOT="$SUP_PROC"
LEGACY_BLE_POLL="$SUP_DIR/no_legacy_ble.sh"
WATCHDOG_KIOSK_DELAY=0

PATH="$SUP_BIN:$ORIG_PATH" supervise_once "$CURRENT_UID"
sleep 1

if grep -Fq "PY:-u $SUP_DECK/demo_daemon.py" "$SUP_CALLS"; then
  PASS=$((PASS + 1))
  printf 'PASS: supervise_once relaunches dead python daemon despite lingering sh -c wrapper\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: supervise_once failed to relaunch dead python daemon (calls: %s)\n' "$(cat "$SUP_CALLS")" >&2
fi
if grep -Fq "SH:$SUP_DECK/ble_poll.sh" "$SUP_CALLS"; then
  PASS=$((PASS + 1))
  printf 'PASS: supervise_once relaunches dead ble_poll.sh despite lingering sh -c wrapper\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: supervise_once failed to relaunch dead ble_poll.sh (calls: %s)\n' "$(cat "$SUP_CALLS")" >&2
fi

# 17. Refusal throttling in supervise_once / main_loop (log only on state or reason transitions)
REF_DIR="$TMPDIR_ROOT/sup_refusal"
REF_DECK="$REF_DIR/deck"
REF_PROC="$REF_DIR/proc"
mkdir -p "$REF_DECK/logs" "$REF_PROC/301"
chmod 700 "$REF_DECK" "$REF_DECK/logs"
printf 'com.local.deckkiosk\0' > "$REF_PROC/301/cmdline"

DECK="$REF_DECK"
LOG_DIR="$REF_DECK/logs"
LOG="$LOG_DIR/deck.log"
KMSG="$REF_DIR/kmsg"
: > "$KMSG"
: > "$LOG"
chmod 600 "$LOG"
FILES="missing_daemon"
PROC_ROOT="$REF_PROC"
LEGACY_BLE_POLL="$REF_DIR/no_legacy_ble.sh"
WATCHDOG_KIOSK_DELAY=0

# 3 identical refusal cycles -> exactly 1 REFUSED log per target (missing_daemon + ble_poll)
PATH="$SUP_BIN:$ORIG_PATH" supervise_once "$CURRENT_UID"
PATH="$SUP_BIN:$ORIG_PATH" supervise_once "$CURRENT_UID"
PATH="$SUP_BIN:$ORIG_PATH" supervise_once "$CURRENT_UID"

_ref_py_count=$(grep -c "\\[SUP\\] REFUSED $REF_DECK/missing_daemon.py:" "$LOG" || true)
_ref_ble_count=$(grep -c "\\[SUP\\] REFUSED $REF_DECK/ble_poll.sh:" "$LOG" || true)
if [ "$_ref_py_count" -eq 1 ]; then
  PASS=$((PASS + 1))
  printf 'PASS: repeated identical python daemon refusals emit only 1 REFUSED log\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: expected 1 python daemon REFUSED log across 3 cycles, got %s\n' "$_ref_py_count" >&2
fi
if [ "$_ref_ble_count" -eq 1 ]; then
  PASS=$((PASS + 1))
  printf 'PASS: repeated identical ble_poll.sh refusals emit only 1 REFUSED log\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: expected 1 ble_poll.sh REFUSED log across 3 cycles, got %s\n' "$_ref_ble_count" >&2
fi

# Changing refusal reason (missing -> world-writable) emits 1 new REFUSED log, then suppresses repeats
printf '#!/usr/bin/python3\nprint("unsafe")\n' > "$REF_DECK/missing_daemon.py"
chmod 777 "$REF_DECK/missing_daemon.py"
PATH="$SUP_BIN:$ORIG_PATH" supervise_once "$CURRENT_UID"
PATH="$SUP_BIN:$ORIG_PATH" supervise_once "$CURRENT_UID"

_ref_py_count2=$(grep -c "\\[SUP\\] REFUSED $REF_DECK/missing_daemon.py:" "$LOG" || true)
if [ "$_ref_py_count2" -eq 2 ]; then
  PASS=$((PASS + 1))
  printf 'PASS: refusal reason change emits 1 new REFUSED log and suppresses subsequent repeats\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: expected 2 python daemon REFUSED logs after reason change, got %s\n' "$_ref_py_count2" >&2
fi

# Recovering (0700) clears refusal state so a subsequent fault logs again
chmod 700 "$REF_DECK/missing_daemon.py"
PATH="$SUP_BIN:$ORIG_PATH" supervise_once "$CURRENT_UID"
chmod 777 "$REF_DECK/missing_daemon.py"
PATH="$SUP_BIN:$ORIG_PATH" supervise_once "$CURRENT_UID"
_ref_py_count3=$(grep -c "\\[SUP\\] REFUSED $REF_DECK/missing_daemon.py:" "$LOG" || true)
if [ "$_ref_py_count3" -eq 3 ]; then
  PASS=$((PASS + 1))
  printf 'PASS: recovery clears refusal state so a later fault logs REFUSED again\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: expected 3 python daemon REFUSED logs after recovery and re-fault, got %s\n' "$_ref_py_count3" >&2
fi

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
