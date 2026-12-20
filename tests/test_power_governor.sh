#!/bin/sh
# POSIX shell tests for shared root-owned shed-state contract and hardened
# power-governor.sh supervision in boot/99-deck.sh and deck/deck_watchdog.sh.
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

CURRENT_UID=$(id -u)
ORIG_PATH="$PATH"
REAL_STAT=$(command -v stat)
REAL_SLEEP=$(command -v sleep)

pass() {
  PASS=$((PASS + 1))
  printf 'PASS: %s\n' "$1"
}

fail() {
  FAIL=$((FAIL + 1))
  printf 'FAIL: %s (%s)\n' "$1" "$2" >&2
}

assert_eq() {
  _name="$1"
  _expected="$2"
  _actual="$3"
  if [ "$_expected" = "$_actual" ]; then
    pass "$_name"
  else
    fail "$_name" "expected '$_expected', got '$_actual'"
  fi
}

assert_file_contains() {
  _name="$1"
  _file="$2"
  _needle="$3"
  if [ -f "$_file" ] && grep -F -- "$_needle" "$_file" >/dev/null 2>&1; then
    pass "$_name"
  else
    fail "$_name" "expected '$_file' to contain '$_needle'"
  fi
}

# ==============================================================================
# 0. Strict POSIX sh -n syntax checks
# ==============================================================================
for _sh_file in boot/power-governor.sh boot/99-deck.sh deck/deck_watchdog.sh; do
  if sh -n "$REPO_ROOT/$_sh_file"; then
    pass "$_sh_file passes sh -n syntax check"
  else
    fail "$_sh_file passes sh -n syntax check" "syntax error"
  fi
done

# ==============================================================================
# 1. power-governor.sh: stale flag cleanup on startup, <15%, <8%, >=22%, flock
# ==============================================================================
GOV_CASE="$TMPDIR_ROOT/gov_case"
GOV_MOCK="$GOV_CASE/mock_bin"
GOV_CH="$GOV_CASE/chroot"
GOV_DECK="$GOV_CH/root/deck"
GOV_RUN="$GOV_DECK/run"
GOV_BAT="$GOV_CASE/battery"
GOV_SENT="$GOV_CASE/sentinel-core"
GOV_LOG="$GOV_SENT/power-governor.log"
GOV_EVENTS="$GOV_CASE/events.log"
mkdir -p "$GOV_MOCK" "$GOV_DECK" "$GOV_BAT" "$GOV_SENT"
chmod 755 "$GOV_CH" "$GOV_CH/root"
chmod 700 "$GOV_DECK" "$GOV_SENT"

# Pre-seed stale shed flags in $GOV_RUN before startup (simulated reboot)
mkdir -p "$GOV_RUN"
chmod 700 "$GOV_RUN"
: > "$GOV_RUN/shed_ui"
: > "$GOV_RUN/shed_daemons"
chmod 600 "$GOV_RUN/shed_ui" "$GOV_RUN/shed_daemons"

# Sequence of battery readings across 4 loop iterations: 50 -> 14 -> 7 -> 22
printf '50\n14\n7\n22\n' > "$GOV_CASE/caps.seq"
printf '0\n' > "$GOV_CASE/cap.idx"

cat > "$GOV_MOCK/cat" <<EOF
#!/bin/sh
if [ "\$1" = "$GOV_BAT/capacity" ]; then
  idx=\$(/bin/cat "$GOV_CASE/cap.idx")
  idx=\$((idx + 1))
  printf '%s\n' "\$idx" > "$GOV_CASE/cap.idx"
  if [ "\$idx" -eq 1 ]; then
    # On first battery check, stale flags MUST already be cleared
    if [ -e "$GOV_RUN/shed_ui" ] || [ -e "$GOV_RUN/shed_daemons" ]; then
      printf 'STALE_FLAGS_PRESENT\n' >> "$GOV_EVENTS"
    else
      printf 'STALE_FLAGS_CLEARED\n' >> "$GOV_EVENTS"
    fi
  fi
  sed -n "\${idx}p" "$GOV_CASE/caps.seq"
  exit 0
fi
exec /bin/cat "\$@"
EOF

cat > "$GOV_MOCK/input" <<EOF
#!/bin/sh
printf 'input %s\n' "\$*" >> "$GOV_EVENTS"
EOF

cat > "$GOV_MOCK/am" <<EOF
#!/bin/sh
if [ "\$1" = "force-stop" ]; then
  if [ -f "$GOV_RUN/shed_ui" ]; then
    printf 'am_force_stop_with_shed_ui %s\n' "\$2" >> "$GOV_EVENTS"
  else
    printf 'am_force_stop_MISSING_shed_ui %s\n' "\$2" >> "$GOV_EVENTS"
  fi
elif [ "\$1" = "start" ]; then
  if [ ! -e "$GOV_RUN/shed_ui" ] && [ ! -e "$GOV_RUN/shed_daemons" ]; then
    printf 'am_start_flags_cleared %s\n' "\$*" >> "$GOV_EVENTS"
  else
    printf 'am_start_FLAGS_STILL_PRESENT %s\n' "\$*" >> "$GOV_EVENTS"
  fi
fi
EOF

cat > "$GOV_MOCK/chroot" <<EOF
#!/bin/sh
if [ -f "$GOV_RUN/shed_daemons" ]; then
  printf 'chroot_with_shed_daemons %s\n' "\$*" >> "$GOV_EVENTS"
else
  printf 'chroot_MISSING_shed_daemons %s\n' "\$*" >> "$GOV_EVENTS"
fi
EOF

cat > "$GOV_MOCK/sleep" <<'EOF'
#!/bin/sh
exit 0
EOF

chmod 755 "$GOV_MOCK/cat" "$GOV_MOCK/input" "$GOV_MOCK/am" "$GOV_MOCK/chroot" "$GOV_MOCK/sleep"

PATH="$GOV_MOCK:$ORIG_PATH" \
  CH="$GOV_CH" \
  DECK_DIR="$GOV_DECK" \
  RUN_DIR="$GOV_RUN" \
  B="$GOV_BAT" \
  LOG="$GOV_LOG" \
  EXPECTED_UID="$CURRENT_UID" \
  POLL_INTERVAL=0 \
  POWER_GOV_MAX_LOOPS=4 \
  sh "$REPO_ROOT/boot/power-governor.sh"
_gov_rc=$?
assert_eq "power-governor.sh completed 4-step battery transition cleanly" "0" "$_gov_rc"

assert_file_contains "startup cleared stale shed_ui and shed_daemons before first check" \
  "$GOV_EVENTS" "STALE_FLAGS_CLEARED"
assert_file_contains "<15% slept screen via input keyevent 26" \
  "$GOV_EVENTS" "input keyevent 26"
assert_file_contains "<15% wrote shed_ui before am force-stop com.local.deckkiosk" \
  "$GOV_EVENTS" "am_force_stop_with_shed_ui com.local.deckkiosk"
for _d in lte_decode.py modem_log.py gnss_log.py talk_ptt.py; do
  assert_file_contains "<8% wrote shed_daemons before stopping $_d via deck_cycle.py" \
    "$GOV_EVENTS" "chroot_with_shed_daemons $GOV_CH /usr/bin/python3 -u /root/deck/deck_cycle.py /root/deck/$_d"
done
assert_file_contains ">=22% removed both flags before relaunching com.local.deckkiosk" \
  "$GOV_EVENTS" "am_start_flags_cleared start -n com.local.deckkiosk/.MainActivity --activity-task-on-home"

if [ ! -e "$GOV_RUN/shed_ui" ] && [ ! -e "$GOV_RUN/shed_daemons" ]; then
  pass ">=22% left no shed flags in $GOV_RUN"
else
  fail ">=22% left no shed flags in $GOV_RUN" "flag files still exist"
fi

# Check permissions on RUN_DIR created from scratch
rm -rf "$GOV_RUN"
printf '14\n' > "$GOV_CASE/caps.seq"
printf '0\n' > "$GOV_CASE/cap.idx"
PATH="$GOV_MOCK:$ORIG_PATH" \
  CH="$GOV_CH" \
  DECK_DIR="$GOV_DECK" \
  RUN_DIR="$GOV_RUN" \
  B="$GOV_BAT" \
  LOG="$GOV_LOG" \
  EXPECTED_UID="$CURRENT_UID" \
  POLL_INTERVAL=0 \
  POWER_GOV_MAX_LOOPS=1 \
  sh "$REPO_ROOT/boot/power-governor.sh"
_run_mode=$("$REAL_STAT" -c '%a' "$GOV_RUN" 2>/dev/null || "$REAL_STAT" -f '%Lp' "$GOV_RUN")
_flag_mode=$("$REAL_STAT" -c '%a' "$GOV_RUN/shed_ui" 2>/dev/null || "$REAL_STAT" -f '%Lp' "$GOV_RUN/shed_ui")
assert_eq "RUN_DIR created with mode 700" "700" "$_run_mode"
assert_eq "shed_ui flag created with mode 600" "600" "$_flag_mode"

# ==============================================================================
# 2. power-governor.sh single-instance flock enforcement
# ==============================================================================
FLOCK_CASE="$TMPDIR_ROOT/flock_case"
FLOCK_CH="$FLOCK_CASE/chroot"
FLOCK_DECK="$FLOCK_CH/root/deck"
FLOCK_RUN="$FLOCK_DECK/run"
FLOCK_BAT="$FLOCK_CASE/battery"
FLOCK_SENT="$FLOCK_CASE/sentinel-core"
FLOCK_LOG="$FLOCK_SENT/power-governor.log"
mkdir -p "$FLOCK_DECK" "$FLOCK_BAT" "$FLOCK_SENT"
chmod 755 "$FLOCK_CH" "$FLOCK_CH/root"
chmod 700 "$FLOCK_DECK" "$FLOCK_SENT"
printf '5\n' > "$FLOCK_BAT/capacity"

FLOCK_MOCK="$FLOCK_CASE/mock_bin"
mkdir -p "$FLOCK_MOCK"
cat > "$FLOCK_MOCK/input" <<'EOF'
#!/bin/sh
exit 0
EOF
cat > "$FLOCK_MOCK/am" <<'EOF'
#!/bin/sh
exit 0
EOF
cat > "$FLOCK_MOCK/chroot" <<'EOF'
#!/bin/sh
exit 0
EOF
chmod 755 "$FLOCK_MOCK/input" "$FLOCK_MOCK/am" "$FLOCK_MOCK/chroot"

# Start first instance holding the flock lock
PATH="$FLOCK_MOCK:$ORIG_PATH" \
  CH="$FLOCK_CH" \
  DECK_DIR="$FLOCK_DECK" \
  RUN_DIR="$FLOCK_RUN" \
  B="$FLOCK_BAT" \
  LOG="$FLOCK_LOG" \
  EXPECTED_UID="$CURRENT_UID" \
  POLL_INTERVAL=30 \
  POWER_GOV_MAX_LOOPS=0 \
  sh "$REPO_ROOT/boot/power-governor.sh" &
FIRST_PID=$!

# Wait until first instance has acquired lock and written shed_daemons
_wait=0
while [ "$_wait" -lt 40 ] && [ ! -f "$FLOCK_RUN/shed_daemons" ]; do
  "$REAL_SLEEP" 0.05 2>/dev/null || "$REAL_SLEEP" 1
  _wait=$((_wait + 1))
done

if [ -f "$FLOCK_RUN/shed_daemons" ]; then
  pass "first power-governor.sh instance running and wrote shed_daemons"
else
  fail "first power-governor.sh instance running and wrote shed_daemons" "shed_daemons not found"
fi

# Launch second concurrent instance: must exit immediately with non-zero and NOT remove flags
PATH="$FLOCK_MOCK:$ORIG_PATH" \
  CH="$FLOCK_CH" \
  DECK_DIR="$FLOCK_DECK" \
  RUN_DIR="$FLOCK_RUN" \
  B="$FLOCK_BAT" \
  LOG="$FLOCK_LOG" \
  EXPECTED_UID="$CURRENT_UID" \
  POLL_INTERVAL=30 \
  POWER_GOV_MAX_LOOPS=1 \
  sh "$REPO_ROOT/boot/power-governor.sh"
SECOND_RC=$?

kill "$FIRST_PID" 2>/dev/null || true
wait "$FIRST_PID" 2>/dev/null || true

if [ "$SECOND_RC" -ne 0 ]; then
  pass "second concurrent power-governor.sh exited immediately due to flock (rc=$SECOND_RC)"
else
  fail "second concurrent power-governor.sh exited immediately due to flock" "exited 0"
fi
if [ -f "$FLOCK_RUN/shed_daemons" ] && [ -f "$FLOCK_RUN/shed_ui" ]; then
  pass "second concurrent invocation did not clear active shed flags"
else
  fail "second concurrent invocation did not clear active shed flags" "flags were removed"
fi
assert_file_contains "lock contention logged" "$FLOCK_LOG" "lock busy"

# ==============================================================================
# 3. boot/99-deck.sh: supervise_power_governor trust checks, log rotation, restart
# ==============================================================================
DECK_BOOT_LIB_ONLY=1
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"

BOOT_CASE="$TMPDIR_ROOT/boot_case"
BOOT_SENT="$BOOT_CASE/sentinel-core"
BOOT_CH="$BOOT_CASE/chroot"
BOOT_DECK="$BOOT_CH/root/deck"
BOOT_LOGS="$BOOT_DECK/logs"
BOOT_MOCK="$BOOT_CASE/mock_bin"
mkdir -p "$BOOT_SENT" "$BOOT_LOGS" "$BOOT_MOCK"
chmod 755 "$BOOT_CH" "$BOOT_CH/root"
chmod 700 "$BOOT_SENT" "$BOOT_DECK" "$BOOT_LOGS"

CH="$BOOT_CH"
DECK_DIR="$BOOT_DECK"
LOG_DIR="$BOOT_LOGS"
HOST_LOG="$BOOT_LOGS/deck.log"
KMSG="$BOOT_CASE/kmsg"
DECK_EXPECTED_UID="$CURRENT_UID"
LOG_MAX_BYTES=64
LOG_MAX_BACKUPS=3
: > "$HOST_LOG"
chmod 600 "$HOST_LOG"
: > "$KMSG"

GOV_SCRIPT="$BOOT_SENT/power-governor.sh"
GOV_LOG_99="$BOOT_SENT/power-governor.log"
printf '#!/bin/sh\nsleep 30\n' > "$GOV_SCRIPT"
chmod 700 "$GOV_SCRIPT"

# 3a. Group-writable script refused
chmod 770 "$GOV_SCRIPT"
if supervise_power_governor "$GOV_SCRIPT" "$GOV_LOG_99" "$CURRENT_UID"; then
  fail "99-deck.sh refuses group-writable power-governor.sh" "returned 0"
else
  pass "99-deck.sh refuses group-writable power-governor.sh ($TRUST_ERR)"
fi
chmod 700 "$GOV_SCRIPT"

# 3b. Symlinked script refused
SYM_GOV="$BOOT_SENT/sym-power-governor.sh"
ln -s "$GOV_SCRIPT" "$SYM_GOV"
if supervise_power_governor "$SYM_GOV" "$GOV_LOG_99" "$CURRENT_UID"; then
  fail "99-deck.sh refuses symlinked power-governor.sh" "returned 0"
else
  pass "99-deck.sh refuses symlinked power-governor.sh ($TRUST_ERR)"
fi

# 3c. Symlinked log refused
SYM_LOG="$BOOT_SENT/sym-power-governor.log"
: > "$BOOT_CASE/target.log"
ln -s "$BOOT_CASE/target.log" "$SYM_LOG"
if supervise_power_governor "$GOV_SCRIPT" "$SYM_LOG" "$CURRENT_UID"; then
  fail "99-deck.sh refuses symlinked power-governor.log" "returned 0"
else
  pass "99-deck.sh refuses symlinked power-governor.log ($TRUST_ERR)"
fi

# 3d. World-writable log refused
: > "$GOV_LOG_99"
chmod 666 "$GOV_LOG_99"
if supervise_power_governor "$GOV_SCRIPT" "$GOV_LOG_99" "$CURRENT_UID"; then
  fail "99-deck.sh refuses world-writable power-governor.log" "returned 0"
else
  pass "99-deck.sh refuses world-writable power-governor.log ($TRUST_ERR)"
fi
chmod 600 "$GOV_LOG_99"

# 3e. Log rotation when exceeding LOG_MAX_BYTES + restart when killed
# Create mock pgrep and setsid that track launches
LAUNCH_COUNT_FILE="$BOOT_CASE/launch_count"
RUNNING_FLAG="$BOOT_CASE/gov_running"
printf '0\n' > "$LAUNCH_COUNT_FILE"

cat > "$BOOT_MOCK/pgrep" <<EOF
#!/bin/sh
if [ -f "$RUNNING_FLAG" ]; then
  printf '12345\n'
  exit 0
fi
exit 1
EOF

cat > "$BOOT_MOCK/setsid" <<EOF
#!/bin/sh
c=\$(/bin/cat "$LAUNCH_COUNT_FILE")
c=\$((c + 1))
printf '%s\n' "\$c" > "$LAUNCH_COUNT_FILE"
: > "$RUNNING_FLAG"
exit 0
EOF
chmod 755 "$BOOT_MOCK/pgrep" "$BOOT_MOCK/setsid"

# Fill log beyond LOG_MAX_BYTES=64
printf 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n' > "$GOV_LOG_99"
chmod 600 "$GOV_LOG_99"

PATH="$BOOT_MOCK:$ORIG_PATH"
hash -r 2>/dev/null || true

if supervise_power_governor "$GOV_SCRIPT" "$GOV_LOG_99" "$CURRENT_UID"; then
  pass "99-deck.sh launched trusted power-governor.sh"
else
  fail "99-deck.sh launched trusted power-governor.sh" "$TRUST_ERR"
fi
wait 2>/dev/null || true

assert_eq "governor launch count is 1 after initial launch" "1" "$(/bin/cat "$LAUNCH_COUNT_FILE")"
if [ -f "${GOV_LOG_99}.1" ]; then
  pass "99-deck.sh rotated power-governor.log to .1 when exceeding LOG_MAX_BYTES"
else
  fail "99-deck.sh rotated power-governor.log to .1 when exceeding LOG_MAX_BYTES" ".1 missing"
fi

# Calling again while running must NOT relaunch
supervise_power_governor "$GOV_SCRIPT" "$GOV_LOG_99" "$CURRENT_UID"
wait 2>/dev/null || true
assert_eq "governor not relaunched while running" "1" "$(/bin/cat "$LAUNCH_COUNT_FILE")"

# Simulate governor killed -> next cycle restarts it
rm -f "$RUNNING_FLAG"
supervise_power_governor "$GOV_SCRIPT" "$GOV_LOG_99" "$CURRENT_UID"
wait 2>/dev/null || true
assert_eq "governor restarted within one supervision cycle after being killed" "2" "$(/bin/cat "$LAUNCH_COUNT_FILE")"

PATH="$ORIG_PATH"
hash -r 2>/dev/null || true

# ==============================================================================
# 4. deck/deck_watchdog.sh: is_shed_flag_active and is_shed_daemon
# ==============================================================================
DECK_WATCHDOG_LIB_ONLY=1
# shellcheck source=../deck/deck_watchdog.sh
. "$REPO_ROOT/deck/deck_watchdog.sh"

WD_CASE="$TMPDIR_ROOT/wd_case"
WD_DECK="$WD_CASE/deck"
WD_RUN="$WD_DECK/run"
WD_LOGS="$WD_DECK/logs"
mkdir -p "$WD_RUN" "$WD_LOGS"
chmod 700 "$WD_DECK" "$WD_RUN" "$WD_LOGS"
DECK="$WD_DECK"
RUN_DIR="$WD_RUN"
LOG_DIR="$WD_LOGS"
LOG="$WD_LOGS/deck.log"
KMSG="$WD_CASE/kmsg"
: > "$LOG"
chmod 600 "$LOG"
: > "$KMSG"

for _sd in lte_decode modem_log gnss_log talk_ptt; do
  if is_shed_daemon "$_sd"; then
    pass "deck_watchdog.sh classifies $_sd as shed target"
  else
    fail "deck_watchdog.sh classifies $_sd as shed target" "returned non-zero"
  fi
done

for _cd in deck_server rf_collector lte/lte_watch rf_watchdog usb_pull; do
  if is_shed_daemon "$_cd"; then
    fail "deck_watchdog.sh keeps core daemon $_cd supervised" "classified as shed target"
  else
    pass "deck_watchdog.sh keeps core daemon $_cd supervised"
  fi
done

: > "$WD_RUN/shed_daemons"
chmod 600 "$WD_RUN/shed_daemons"
if is_shed_flag_active "shed_daemons" "$CURRENT_UID" "$WD_RUN"; then
  pass "deck_watchdog.sh accepts trusted shed_daemons flag"
else
  fail "deck_watchdog.sh accepts trusted shed_daemons flag" "$TRUST_ERR"
fi

chmod 660 "$WD_RUN/shed_daemons"
if is_shed_flag_active "shed_daemons" "$CURRENT_UID" "$WD_RUN"; then
  fail "deck_watchdog.sh ignores group-writable shed_daemons flag" "returned 0"
else
  pass "deck_watchdog.sh ignores group-writable shed_daemons flag"
fi
chmod 600 "$WD_RUN/shed_daemons"

ln -s "$WD_RUN/shed_daemons" "$WD_RUN/shed_ui"
if is_shed_flag_active "shed_ui" "$CURRENT_UID" "$WD_RUN"; then
  fail "deck_watchdog.sh ignores symlinked shed_ui flag" "returned 0"
else
  pass "deck_watchdog.sh ignores symlinked shed_ui flag"
fi

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
