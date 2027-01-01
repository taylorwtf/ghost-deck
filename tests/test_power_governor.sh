#!/bin/sh
# POSIX shell unit tests for hardened boot/power-governor.sh, boot/99-deck.sh
# trust-gated launch & read-only power-state bind mount, and deck/deck_watchdog.sh
# shared shed-flag handling.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/power_governor_test.XXXXXX") || {
  printf 'FAIL: could not create temp dir\n' >&2
  exit 1
}
trap 'rm -rf "$TMPDIR_ROOT"' EXIT INT TERM

pass() {
  PASS=$((PASS + 1))
  printf 'PASS: %s\n' "$1"
}

fail() {
  FAIL=$((FAIL + 1))
  printf 'FAIL: %s (%s)\n' "$1" "$2" >&2
}

assert_eq() {
  _ae_name="$1"
  _ae_expected="$2"
  _ae_actual="$3"
  if [ "$_ae_actual" = "$_ae_expected" ]; then
    pass "$_ae_name"
  else
    fail "$_ae_name" "expected '$_ae_expected', got '$_ae_actual'"
  fi
}

assert_contains() {
  _ac_name="$1"
  _ac_needle="$2"
  _ac_haystack="$3"
  case "$_ac_haystack" in
    *"$_ac_needle"*) pass "$_ac_name" ;;
    *) fail "$_ac_name" "expected output to contain '$_ac_needle'" ;;
  esac
}

assert_not_contains() {
  _anc_name="$1"
  _anc_needle="$2"
  _anc_haystack="$3"
  case "$_anc_haystack" in
    *"$_anc_needle"*) fail "$_anc_name" "expected output NOT to contain '$_anc_needle'" ;;
    *) pass "$_anc_name" ;;
  esac
}

MY_UID=$(id -u)
ORIG_PATH="$PATH"

# ==============================================================================
# 1. boot/99-deck.sh launch_power_governor() trust gating + rotation + /dev/kmsg
# ==============================================================================
(
  DECK_BOOT_LIB_ONLY=1
  # shellcheck source=../boot/99-deck.sh
  . "$REPO_ROOT/boot/99-deck.sh"

  CASE_DIR="$TMPDIR_ROOT/boot_launch"
  MOCK_BIN="$CASE_DIR/mock_bin"
  EDGE_DIR="$CASE_DIR/edge-core"
  CH="$CASE_DIR/chroot"
  DECK_DIR="$CH/root/deck"
  LOG_DIR="$DECK_DIR/logs"
  HOST_LOG="$LOG_DIR/deck.log"
  KMSG="$CASE_DIR/kmsg"
  EDGE_CORE_DIR="$EDGE_DIR"
  POWER_STATE_DIR="$EDGE_DIR/power-state"
  POWER_GOVERNOR_LOG="$EDGE_DIR/power-governor.log"
  POWER_GOVERNOR_EXPECTED_UID="$MY_UID"
  DECK_EXPECTED_UID="$MY_UID"
  LOG_MAX_BYTES=64
  LOG_MAX_BACKUPS=2

  mkdir -p "$MOCK_BIN" "$EDGE_DIR" "$LOG_DIR"
  chmod 700 "$CASE_DIR" "$EDGE_DIR" "$CH" "$CH/root" "$DECK_DIR" "$LOG_DIR"
  : > "$KMSG"
  : > "$HOST_LOG"
  chmod 600 "$HOST_LOG"

  cat > "$MOCK_BIN/pgrep" <<'EOF'
#!/bin/sh
exit 1
EOF
  cat > "$MOCK_BIN/setsid" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$CASE_DIR/setsid.log"
exit 0
EOF
  chmod 755 "$MOCK_BIN/pgrep" "$MOCK_BIN/setsid"
  PATH="$MOCK_BIN:$ORIG_PATH"

  # 1a. Symlinked script refused and logged to /dev/kmsg
  REAL_GOV="$EDGE_DIR/real-gov.sh"
  printf '#!/bin/sh\nexit 0\n' > "$REAL_GOV"
  chmod 700 "$REAL_GOV"
  ln -s "$REAL_GOV" "$EDGE_DIR/power-governor.sh"
  POWER_GOVERNOR_SCRIPT="$EDGE_DIR/power-governor.sh"
  if launch_power_governor "$MY_UID"; then
    exit 11
  fi
  grep -q "REFUSED power-governor.sh:.*symlink" "$KMSG" || exit 12
  [ ! -s "$CASE_DIR/setsid.log" ] || exit 13
  rm -f "$EDGE_DIR/power-governor.sh"

  # 1b. Group/world-writable script refused
  : > "$KMSG"
  cp "$REAL_GOV" "$EDGE_DIR/power-governor.sh"
  chmod 777 "$EDGE_DIR/power-governor.sh"
  if launch_power_governor "$MY_UID"; then
    exit 14
  fi
  grep -q "REFUSED power-governor.sh:.*group/world-writable" "$KMSG" || exit 15
  chmod 700 "$EDGE_DIR/power-governor.sh"

  # 1c. Non-matching UID refused
  : > "$KMSG"
  WRONG_UID=$((MY_UID + 1))
  if launch_power_governor "$WRONG_UID"; then
    exit 16
  fi
  grep -q "REFUSED power-governor.sh:.*expected $WRONG_UID" "$KMSG" || exit 17

  # 1d. Symlinked log refused
  : > "$KMSG"
  ln -s "$CASE_DIR/decoy.log" "$POWER_GOVERNOR_LOG"
  if launch_power_governor "$MY_UID"; then
    exit 18
  fi
  grep -q "REFUSED power-governor.sh log:.*symlink" "$KMSG" || exit 19
  rm -f "$POWER_GOVERNOR_LOG"

  # 1e. Trusted script + oversized log rotates log and launches
  : > "$KMSG"
  printf '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789\n' > "$POWER_GOVERNOR_LOG"
  chmod 600 "$POWER_GOVERNOR_LOG"
  launch_power_governor "$MY_UID" || exit 20
  wait
  [ -f "${POWER_GOVERNOR_LOG}.1" ] || exit 21
  grep -q "power-governor.sh" "$CASE_DIR/setsid.log" || exit 22
  grep -q "power-governor.sh launched" "$KMSG" || exit 23
)
_rc=$?
assert_eq "boot/99-deck.sh launch_power_governor trust gating, kmsg refusal, rotation, and launch" "0" "$_rc"

# ==============================================================================
# 2. boot/99-deck.sh mount_power_state_ro() idempotent ro bind mount + fail-closed
# ==============================================================================
(
  DECK_BOOT_LIB_ONLY=1
  # shellcheck source=../boot/99-deck.sh
  . "$REPO_ROOT/boot/99-deck.sh"

  CASE_DIR="$TMPDIR_ROOT/mount_ro"
  MOCK_BIN="$CASE_DIR/mock_bin"
  CH="$CASE_DIR/chroot"
  DECK_DIR="$CH/root/deck"
  LOG_DIR="$DECK_DIR/logs"
  HOST_LOG="$LOG_DIR/deck.log"
  KMSG="$CASE_DIR/kmsg"
  PROC_MOUNTS="$CASE_DIR/proc_mounts"
  EDGE_CORE_DIR="$CASE_DIR/edge-core"
  POWER_STATE_DIR="$EDGE_CORE_DIR/power-state"
  POWER_STATE_DST="$CH/data/adb/edge-core/power-state"
  DECK_EXPECTED_UID="$MY_UID"
  POWER_GOVERNOR_EXPECTED_UID="$MY_UID"
  MOUNT_MAX_ATTEMPTS=2
  MOUNT_INITIAL_DELAY=0

  mkdir -p "$MOCK_BIN" "$EDGE_CORE_DIR" "$LOG_DIR"
  chmod 700 "$CASE_DIR" "$EDGE_CORE_DIR" "$CH" "$CH/root" "$DECK_DIR" "$LOG_DIR"
  : > "$KMSG"
  : > "$HOST_LOG"
  : > "$PROC_MOUNTS"
  : > "$CASE_DIR/mount.log"
  : > "$CASE_DIR/umount.log"
  chmod 600 "$HOST_LOG"

  cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$CASE_DIR/mount.log"
for _arg in "\$@"; do _tgt="\$_arg"; done
case "\$*" in
  *remount,ro,bind*)
    if [ -f "$CASE_DIR/fail_ro" ]; then
      printf 'remount ro denied\n' >&2
      exit 1
    fi
    printf 'mock %s none ro,bind 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
    exit 0
    ;;
  *)
    printf 'mock %s none rw,bind 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
    exit 0
    ;;
esac
EOF
  cat > "$MOCK_BIN/umount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$CASE_DIR/umount.log"
exit 0
EOF
  chmod 755 "$MOCK_BIN/mount" "$MOCK_BIN/umount"
  PATH="$MOCK_BIN:$ORIG_PATH"

  # 2a. First call creates dirs, bind-mounts, and remounts ro
  mount_power_state_ro "$MY_UID" || exit 31
  [ -d "$POWER_STATE_DIR" ] || exit 32
  [ -d "$POWER_STATE_DST" ] || exit 33
  _calls_1=$(wc -l < "$CASE_DIR/mount.log" | tr -d ' ')
  [ "$_calls_1" -eq 2 ] || exit 34

  # 2b. Second call is idempotent (0 additional mount calls)
  mount_power_state_ro "$MY_UID" || exit 35
  _calls_2=$(wc -l < "$CASE_DIR/mount.log" | tr -d ' ')
  [ "$_calls_2" -eq 2 ] || exit 36

  # 2c. Remount-ro failure unmounts fail-closed
  : > "$PROC_MOUNTS"
  : > "$CASE_DIR/fail_ro"
  if mount_power_state_ro "$MY_UID"; then
    exit 37
  fi
  grep -q "$POWER_STATE_DST" "$CASE_DIR/umount.log" || exit 38
  rm -f "$CASE_DIR/fail_ro"

  # 2d. Symlinked target refused
  rm -rf "$POWER_STATE_DST"
  ln -s "$CASE_DIR/edge-core" "$POWER_STATE_DST"
  if mount_power_state_ro "$MY_UID"; then
    exit 39
  fi
)
_rc=$?
assert_eq "boot/99-deck.sh mount_power_state_ro idempotency, ro enforcement, and symlink refusal" "0" "$_rc"

# ==============================================================================
# 3. boot/power-governor.sh: UI shed without chroot, <8% ordering, trust, rotation,
#    and startup reboot reconciliation
# ==============================================================================
(
  DECK_POWER_GOVERNOR_LIB_ONLY=1
  # shellcheck source=../boot/power-governor.sh
  . "$REPO_ROOT/boot/power-governor.sh"

  CASE_DIR="$TMPDIR_ROOT/governor"
  MOCK_BIN="$CASE_DIR/mock_bin"
  EDGE_CORE_DIR="$CASE_DIR/edge-core"
  POWER_STATE_DIR="$EDGE_CORE_DIR/power-state"
  LOG="$EDGE_CORE_DIR/power-governor.log"
  KMSG="$CASE_DIR/kmsg"
  BATTERY_SYSFS_DIR="$CASE_DIR/battery"
  CH="$CASE_DIR/chroot with space"
  EXPECTED_UID="$MY_UID"
  LOG_MAX_BYTES=80
  LOG_MAX_BACKUPS=2
  POLL_INTERVAL=0

  mkdir -p "$MOCK_BIN" "$EDGE_CORE_DIR" "$BATTERY_SYSFS_DIR"
  chmod 700 "$CASE_DIR" "$EDGE_CORE_DIR" "$BATTERY_SYSFS_DIR"
  : > "$KMSG"
  : > "$CASE_DIR/actions.log"

  cat > "$MOCK_BIN/input" <<EOF
#!/bin/sh
printf 'input %s\n' "\$*" >> "$CASE_DIR/actions.log"
exit 0
EOF
  cat > "$MOCK_BIN/am" <<EOF
#!/bin/sh
printf 'am %s\n' "\$*" >> "$CASE_DIR/actions.log"
exit 0
EOF
  cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
if [ ! -f "$POWER_STATE_DIR/shed_daemons" ]; then
  printf 'ERROR_NO_FLAG_BEFORE_CHROOT\n' >> "$CASE_DIR/actions.log"
  exit 99
fi
printf 'chroot %s\n' "\$*" >> "$CASE_DIR/actions.log"
exit 0
EOF
  chmod 755 "$MOCK_BIN/input" "$MOCK_BIN/am" "$MOCK_BIN/chroot"
  PATH="$MOCK_BIN:$ORIG_PATH"

  # 3a. Battery <15% while chroot is DOWN still writes shed_ui, sleeps screen, force-stops kiosk
  printf '14\n' > "$BATTERY_SYSFS_DIR/capacity"
  governor_step
  [ -f "$POWER_STATE_DIR/shed_ui" ] || exit 41
  _flag_mode=$(get_mode "$POWER_STATE_DIR/shed_ui")
  [ "$_flag_mode" = "600" ] || exit 42
  grep -q "input keyevent 223" "$CASE_DIR/actions.log" || exit 43
  grep -q "am force-stop com.local.deckkiosk" "$CASE_DIR/actions.log" || exit 44
  grep -q "\[PWR\] cap=14 shed_ui" "$KMSG" || exit 45

  # 3b. Battery <8% with untrusted/missing chroot writes shed_daemons and refuses chroot
  printf '7\n' > "$BATTERY_SYSFS_DIR/capacity"
  governor_step
  [ -f "$POWER_STATE_DIR/shed_daemons" ] || exit 46
  grep -q "REFUSED chroot for shed_daemons" "$KMSG" || exit 47
  if grep -q "^chroot " "$CASE_DIR/actions.log"; then
    exit 48
  fi

  # 3c. With trusted chroot (even with spaces in path!) and deck_cycle.py, writes shed_daemons BEFORE chroot
  mkdir -p "$CH/root/deck"
  chmod 700 "$CH" "$CH/root" "$CH/root/deck"
  printf '#!/usr/bin/env python3\n' > "$CH/root/deck/deck_cycle.py"
  chmod 700 "$CH/root/deck/deck_cycle.py"
  rm -f "$POWER_STATE_DIR/shed_daemons"
  shed_daemons=0
  : > "$CASE_DIR/actions.log"
  printf '6\n' > "$BATTERY_SYSFS_DIR/capacity"
  governor_step
  [ -f "$POWER_STATE_DIR/shed_daemons" ] || exit 49
  if grep -q "ERROR_NO_FLAG_BEFORE_CHROOT" "$CASE_DIR/actions.log"; then
    exit 50
  fi
  for _d in lte_decode.py modem_log.py gnss_log.py talk_ptt.py; do
    grep -q "/root/deck/$_d" "$CASE_DIR/actions.log" || exit 51
  done

  # 3d. Untrusted deck_cycle.py (world-writable) is refused before chroot
  chmod 777 "$CH/root/deck/deck_cycle.py"
  shed_daemons=0
  : > "$CASE_DIR/actions.log"
  : > "$KMSG"
  governor_step
  grep -q "REFUSED deck_cycle.py for shed_daemons" "$KMSG" || exit 52
  if grep -q "^chroot " "$CASE_DIR/actions.log"; then
    exit 53
  fi
  chmod 700 "$CH/root/deck/deck_cycle.py"

  # 3e. Log rotation works once LOG exceeds LOG_MAX_BYTES
  printf '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789\n' > "$LOG"
  chmod 600 "$LOG"
  gov_log "rotation trigger line" 0
  [ -f "${LOG}.1" ] || exit 54

  # 3f. Reboot reconciliation: fresh in-memory state (shed_ui=0, shed_daemons=0) with stale flags on disk
  #     and battery >= 22% clears stale flags and restores kiosk!
  shed_ui=0
  shed_daemons=0
  : > "$CASE_DIR/actions.log"
  : > "$KMSG"
  [ -f "$POWER_STATE_DIR/shed_ui" ] || exit 55
  [ -f "$POWER_STATE_DIR/shed_daemons" ] || exit 56
  printf '25\n' > "$BATTERY_SYSFS_DIR/capacity"
  GOVERNOR_MAX_LOOPS=1
  main_loop
  [ ! -e "$POWER_STATE_DIR/shed_ui" ] || exit 57
  [ ! -e "$POWER_STATE_DIR/shed_daemons" ] || exit 58
  grep -q "am start -n com.local.deckkiosk/.MainActivity" "$CASE_DIR/actions.log" || exit 59
  grep -q "startup reconcile: synced on-disk flags shed_ui=1 shed_daemons=1" "$KMSG" || exit 60
  grep -q "cap=25 restore:" "$KMSG" || exit 61
)
_rc=$?
assert_eq "boot/power-governor.sh shedding, chroot trust, ordering, rotation, and reboot reconciliation" "0" "$_rc"

# ==============================================================================
# 4. deck/deck_watchdog.sh trusted/untrusted shed_ui & shed_daemons handling
# ==============================================================================
(
  DECK_WATCHDOG_LIB_ONLY=1
  # shellcheck source=../deck/deck_watchdog.sh
  . "$REPO_ROOT/deck/deck_watchdog.sh"

  CASE_DIR="$TMPDIR_ROOT/watchdog_shed"
  MOCK_BIN="$CASE_DIR/mock_bin"
  DECK="$CASE_DIR/deck"
  LOG_DIR="$DECK/logs"
  LOG="$LOG_DIR/deck.log"
  KMSG="$CASE_DIR/kmsg"
  POWER_STATE_DIR="$CASE_DIR/power-state"
  POWER_STATE_EXPECTED_UID="$MY_UID"
  DECK_ENABLE_SENSOR_DAEMON=0
  AM_BIN="$MOCK_BIN/am"
  PYTHON_BIN="$MOCK_BIN/python3"

  mkdir -p "$MOCK_BIN" "$DECK/lte" "$LOG_DIR" "$POWER_STATE_DIR"
  chmod 700 "$CASE_DIR" "$DECK" "$DECK/lte" "$LOG_DIR" "$POWER_STATE_DIR"
  : > "$KMSG"
  : > "$LOG"
  chmod 600 "$LOG"

  for _f in $FILES; do
    _p="$DECK/${_f}.py"
    printf '#!/usr/bin/env python3\n' > "$_p"
    chmod 700 "$_p"
  done

  cat > "$MOCK_BIN/pgrep" <<'EOF'
#!/bin/sh
# Pretend ble_poll.sh is already running; everything else is dead
case "$*" in
  *ble_poll.sh*) exit 0 ;;
  *) exit 1 ;;
esac
EOF
  cat > "$MOCK_BIN/setsid" <<EOF
#!/bin/sh
printf 'setsid %s\n' "\$*" >> "$CASE_DIR/spawn.log"
exit 0
EOF
  cat > "$MOCK_BIN/am" <<EOF
#!/bin/sh
printf 'am %s\n' "\$*" >> "$CASE_DIR/am.log"
exit 0
EOF
  cat > "$MOCK_BIN/sleep" <<'EOF'
#!/bin/sh
exit 0
EOF
  cat > "$MOCK_BIN/python3" <<'EOF'
#!/bin/sh
exit 0
EOF
  chmod 755 "$MOCK_BIN/pgrep" "$MOCK_BIN/setsid" "$MOCK_BIN/am" "$MOCK_BIN/sleep" "$MOCK_BIN/python3"
  PATH="$MOCK_BIN:$ORIG_PATH"

  # 4a. Trusted shed_ui skips kiosk while core daemons still launch
  printf 'cap=12\n' > "$POWER_STATE_DIR/shed_ui"
  chmod 600 "$POWER_STATE_DIR/shed_ui"
  : > "$CASE_DIR/spawn.log"
  : > "$CASE_DIR/am.log"
  run_once "$MY_UID"
  wait
  [ ! -s "$CASE_DIR/am.log" ] || exit 71
  grep -q "deck_server.py" "$CASE_DIR/spawn.log" || exit 72

  # 4b. Trusted shed_daemons skips the 4 daemons while keeping deck_server & others supervised
  printf 'cap=6\n' > "$POWER_STATE_DIR/shed_daemons"
  chmod 600 "$POWER_STATE_DIR/shed_daemons"
  : > "$CASE_DIR/spawn.log"
  : > "$CASE_DIR/am.log"
  run_once "$MY_UID"
  wait
  grep -q "deck_server.py" "$CASE_DIR/spawn.log" || exit 73
  grep -q "rf_collector.py" "$CASE_DIR/spawn.log" || exit 74
  for _sd in lte_decode.py modem_log.py gnss_log.py talk_ptt.py; do
    if grep -q "$_sd" "$CASE_DIR/spawn.log"; then
      exit 75
    fi
  done

  # 4c. Untrusted/symlinked flags are ignored and refusal is logged ONCE across repeated ticks
  rm -f "$POWER_STATE_DIR/shed_ui" "$POWER_STATE_DIR/shed_daemons"
  printf 'decoy\n' > "$CASE_DIR/decoy_flag"
  chmod 600 "$CASE_DIR/decoy_flag"
  ln -s "$CASE_DIR/decoy_flag" "$POWER_STATE_DIR/shed_ui"
  printf 'cap=6\n' > "$POWER_STATE_DIR/shed_daemons"
  chmod 666 "$POWER_STATE_DIR/shed_daemons"
  : > "$LOG"
  : > "$CASE_DIR/spawn.log"
  : > "$CASE_DIR/am.log"
  run_once "$MY_UID"
  wait
  run_once "$MY_UID"
  wait
  grep -q "am start -n com.local.deckkiosk/.MainActivity" "$CASE_DIR/am.log" || exit 76
  grep -q "lte_decode.py" "$CASE_DIR/spawn.log" || exit 77
  _ui_refusals=$(grep -c "REFUSED $POWER_STATE_DIR/shed_ui:" "$LOG")
  _dm_refusals=$(grep -c "REFUSED $POWER_STATE_DIR/shed_daemons:" "$LOG")
  [ "$_ui_refusals" -eq 1 ] || exit 78
  [ "$_dm_refusals" -eq 1 ] || exit 79
)
_rc=$?
assert_eq "deck/deck_watchdog.sh trusted/untrusted shed_ui and shed_daemons handling" "0" "$_rc"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
