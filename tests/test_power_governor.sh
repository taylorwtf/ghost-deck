#!/bin/sh
# POSIX shell unit & integration tests for hardened power-governor boot hook,
# boot/power-governor.sh trust/logging/shed-flag reconciliation, and
# deck/deck_watchdog.sh fallback shed-flag enforcement.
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
  _ae_name="$1"
  _ae_expected="$2"
  _ae_actual="$3"
  if [ "$_ae_actual" = "$_ae_expected" ]; then
    pass "$_ae_name"
  else
    fail "$_ae_name" "expected '$_ae_expected', got '$_ae_actual'"
  fi
}

assert_file_contains() {
  _afc_name="$1"
  _afc_file="$2"
  _afc_needle="$3"
  if [ -f "$_afc_file" ] && grep -F -- "$_afc_needle" "$_afc_file" >/dev/null 2>&1; then
    pass "$_afc_name"
  else
    fail "$_afc_name" "file '$_afc_file' missing '$_afc_needle'"
  fi
}

assert_file_not_contains() {
  _afnc_name="$1"
  _afnc_file="$2"
  _afnc_needle="$3"
  if [ -f "$_afnc_file" ] && grep -F -- "$_afnc_needle" "$_afnc_file" >/dev/null 2>&1; then
    fail "$_afnc_name" "file '$_afnc_file' unexpectedly contained '$_afnc_needle'"
  else
    pass "$_afnc_name"
  fi
}

# ==============================================================================
# 0. Strict POSIX sh -n syntax checks
# ==============================================================================
for _s in boot/99-deck.sh boot/power-governor.sh deck/deck_watchdog.sh; do
  if sh -n "$REPO_ROOT/$_s"; then
    pass "$_s passes sh -n syntax check"
  else
    fail "$_s passes sh -n syntax check" "syntax error"
  fi
done

# ==============================================================================
# 1. boot/99-deck.sh start_power_governor trust & log rotation checks
# ==============================================================================
DECK_BOOT_LIB_ONLY=1
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"

T1="$TMPDIR_ROOT/t1_99deck"
CH="$T1/ch"
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
KMSG="$T1/kmsg"
DECK_EXPECTED_UID="$CURRENT_UID"
LOG_MAX_BYTES=64
LOG_MAX_BACKUPS=2

SENT_DIR="$T1/sentinel-core"
mkdir -p "$CH/root/deck/logs" "$SENT_DIR" "$T1/mock_bin"
chmod 755 "$CH"
chmod 700 "$CH/root" "$CH/root/deck" "$CH/root/deck/logs" "$SENT_DIR"
: > "$KMSG"

EXEC_MARKER="$T1/executed"
REAL_GOV="$SENT_DIR/real-governor.sh"
cat > "$REAL_GOV" <<EOF
#!/bin/sh
printf 'ran\n' >> "$EXEC_MARKER"
printf 'gov-output\n'
EOF
chmod 700 "$REAL_GOV"

# Mock pgrep to always report not running
cat > "$T1/mock_bin/pgrep" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$T1/mock_bin/pgrep"
PATH="$T1/mock_bin:$ORIG_PATH"

# 1a. Symlinked power-governor.sh is refused and never executed
SYM_GOV="$SENT_DIR/power-governor.sh"
ln -s "$REAL_GOV" "$SYM_GOV"
POWER_GOVERNOR="$SYM_GOV"
POWER_GOVERNOR_LOG="$SENT_DIR/power-governor.log"
POWER_GOVERNOR_EXPECTED_UID="$CURRENT_UID"
POWER_GOVERNOR_SHELL="/bin/sh"

if start_power_governor "$CURRENT_UID"; then
  fail "start_power_governor refuses symlinked script" "returned 0"
else
  pass "start_power_governor refuses symlinked script"
fi
"$REAL_SLEEP" 0.1
if [ -e "$EXEC_MARKER" ]; then
  fail "symlinked power-governor.sh did not execute" "exec marker was created"
else
  pass "symlinked power-governor.sh did not execute"
fi
assert_file_contains "symlinked script refusal logged to host log" "$HOST_LOG" "REFUSED power-governor.sh:"
assert_file_contains "symlinked script refusal mirrored to kmsg" "$KMSG" "REFUSED power-governor.sh:"

# 1b. Mode 0777 power-governor.sh is refused and never executed
rm -f "$SYM_GOV" "$EXEC_MARKER"
: > "$HOST_LOG"
: > "$KMSG"
cp "$REAL_GOV" "$SYM_GOV"
chmod 777 "$SYM_GOV"

if start_power_governor "$CURRENT_UID"; then
  fail "start_power_governor refuses 0777 script" "returned 0"
else
  pass "start_power_governor refuses 0777 script"
fi
"$REAL_SLEEP" 0.1
if [ -e "$EXEC_MARKER" ]; then
  fail "0777 power-governor.sh did not execute" "exec marker was created"
else
  pass "0777 power-governor.sh did not execute"
fi
assert_file_contains "0777 script refusal logged to host log" "$HOST_LOG" "REFUSED power-governor.sh:"

# 1c. Non-root owned script rejected by default uid 0 check
if [ "$CURRENT_UID" != "0" ]; then
  chmod 700 "$SYM_GOV"
  rm -f "$EXEC_MARKER"
  : > "$HOST_LOG"
  if start_power_governor 0; then
    fail "start_power_governor rejects non-root script under uid 0" "returned 0"
  else
    pass "start_power_governor rejects non-root script under uid 0"
  fi
  if [ -e "$EXEC_MARKER" ]; then
    fail "non-root power-governor.sh did not execute" "exec marker was created"
  else
    pass "non-root power-governor.sh did not execute"
  fi
fi

# 1d. Symlinked log path writes zero bytes to symlink target and logs warning
chmod 700 "$SYM_GOV"
rm -f "$EXEC_MARKER" "$POWER_GOVERNOR_LOG"
: > "$HOST_LOG"
: > "$KMSG"
VICTIM_LOG="$T1/victim.log"
: > "$VICTIM_LOG"
ln -s "$VICTIM_LOG" "$POWER_GOVERNOR_LOG"

if start_power_governor "$CURRENT_UID"; then
  pass "start_power_governor launches trusted script with /dev/null fallback when log is symlink"
else
  fail "start_power_governor launches trusted script with /dev/null fallback when log is symlink" "returned non-zero"
fi
"$REAL_SLEEP" 0.2
assert_eq "symlinked log target receives zero bytes from 99-deck.sh" "0" "$(wc -c < "$VICTIM_LOG" | tr -d '[:space:]')"
assert_file_contains "symlinked log warning recorded in host log" "$HOST_LOG" "WARNING: power-governor log untrusted"
assert_file_contains "symlinked log warning mirrored to kmsg" "$KMSG" "WARNING: power-governor log untrusted"
if [ -f "$EXEC_MARKER" ]; then
  pass "trusted power-governor.sh executed with /dev/null log fallback"
else
  fail "trusted power-governor.sh executed with /dev/null log fallback" "exec marker missing"
fi

# 1e. Oversized trusted log is rotated before launching governor
rm -f "$POWER_GOVERNOR_LOG" "$EXEC_MARKER"
printf '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789\n' > "$POWER_GOVERNOR_LOG"
chmod 600 "$POWER_GOVERNOR_LOG"

if start_power_governor "$CURRENT_UID"; then
  pass "start_power_governor launches trusted script with trusted log"
else
  fail "start_power_governor launches trusted script with trusted log" "returned non-zero"
fi
"$REAL_SLEEP" 0.2
if [ -f "${POWER_GOVERNOR_LOG}.1" ]; then
  pass "start_power_governor rotated oversized power-governor.log to .1"
else
  fail "start_power_governor rotated oversized power-governor.log to .1" "backup .1 missing"
fi
assert_file_contains "new governor stdout written to rotated log" "$POWER_GOVERNOR_LOG" "gov-output"

PATH="$ORIG_PATH"

# ==============================================================================
# 2. boot/power-governor.sh trust, logging, shedding, and startup reconciliation
# ==============================================================================
T2="$TMPDIR_ROOT/t2_gov"
GOV_CH="$T2/ch"
GOV_DECK="$GOV_CH/root/deck"
GOV_STATE="$GOV_DECK/state"
GOV_BAT="$T2/battery"
GOV_LOG_DIR="$T2/logs"
GOV_LOG="$GOV_LOG_DIR/power-governor.log"
GOV_KMSG="$T2/kmsg"
GOV_MOCK="$T2/mock_bin"
GOV_CALLS="$T2/calls.log"

mkdir -p "$GOV_DECK" "$GOV_BAT" "$GOV_LOG_DIR" "$GOV_MOCK"
chmod 755 "$GOV_CH"
chmod 700 "$GOV_CH/root" "$GOV_DECK" "$GOV_LOG_DIR"
: > "$GOV_KMSG"
: > "$GOV_CALLS"

printf '#!/usr/bin/env python3\n' > "$GOV_DECK/deck_cycle.py"
chmod 700 "$GOV_DECK/deck_cycle.py"

cat > "$GOV_MOCK/input" <<EOF
#!/bin/sh
printf 'input %s\n' "\$*" >> "$GOV_CALLS"
EOF
cat > "$GOV_MOCK/am" <<EOF
#!/bin/sh
printf 'am %s\n' "\$*" >> "$GOV_CALLS"
EOF
cat > "$GOV_MOCK/chroot" <<EOF
#!/bin/sh
printf 'chroot %s\n' "\$*" >> "$GOV_CALLS"
EOF
chmod 755 "$GOV_MOCK/input" "$GOV_MOCK/am" "$GOV_MOCK/chroot"

PATH="$GOV_MOCK:$ORIG_PATH"

POWER_GOVERNOR_LIB_ONLY=1
# shellcheck source=../boot/power-governor.sh
. "$REPO_ROOT/boot/power-governor.sh"

CH="$GOV_CH"
B="$GOV_BAT"
PKG="com.local.deckkiosk"
LOG="$GOV_LOG"
KMSG="$GOV_KMSG"
LOG_MAX_BYTES=80
LOG_MAX_BACKUPS=2
GOVERNOR_EXPECTED_UID="$CURRENT_UID"
SHED_STATE_DIR=""
POLL_INTERVAL=0
MAX_LOOPS=1

# 2a. Symlinked log writes zero bytes to symlink target and warns to kmsg
GOV_VICTIM="$T2/gov_victim.log"
: > "$GOV_VICTIM"
ln -s "$GOV_VICTIM" "$GOV_LOG"
log "test symlink refusal" || true
assert_eq "power-governor symlinked log target receives zero bytes" "0" "$(wc -c < "$GOV_VICTIM" | tr -d '[:space:]')"
assert_file_contains "power-governor symlinked log warning recorded to kmsg" "$GOV_KMSG" "WARN untrusted log"
rm -f "$GOV_LOG"

# 2b. Log rotation at configured size cap
: > "$GOV_LOG"
chmod 600 "$GOV_LOG"
log "line-1-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
log "line-2-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
log "line-3-cccccccccccccccccccccccccccccccccccccccccccc"
if [ -f "${GOV_LOG}.1" ]; then
  pass "power-governor rotated log at LOG_MAX_BYTES"
else
  fail "power-governor rotated log at LOG_MAX_BYTES" "backup .1 missing"
fi

# 2c. Battery < 8%: writes both shared flags, sleeps screen, stops kiosk, stops 4 daemons, mirrors to kmsg
: > "$GOV_CALLS"
: > "$GOV_KMSG"
printf '5\n' > "$GOV_BAT/capacity"
main_loop

if [ -f "$GOV_STATE/shed_ui" ] && [ ! -L "$GOV_STATE/shed_ui" ]; then
  pass "cap=5 creates shared shed_ui flag in \$CH/root/deck/state"
else
  fail "cap=5 creates shared shed_ui flag in \$CH/root/deck/state" "missing or symlink"
fi
if [ -f "$GOV_STATE/shed_daemons" ] && [ ! -L "$GOV_STATE/shed_daemons" ]; then
  pass "cap=5 creates shared shed_daemons flag in \$CH/root/deck/state"
else
  fail "cap=5 creates shared shed_daemons flag in \$CH/root/deck/state" "missing or symlink"
fi
assert_file_contains "cap=5 sleeps screen" "$GOV_CALLS" "input keyevent 26"
assert_file_contains "cap=5 force-stops kiosk" "$GOV_CALLS" "am force-stop com.local.deckkiosk"
for _d in lte_decode.py modem_log.py gnss_log.py talk_ptt.py; do
  assert_file_contains "cap=5 stops $_d via chroot deck_cycle.py" "$GOV_CALLS" "chroot $GOV_CH /usr/bin/python3 -u /root/deck/deck_cycle.py /root/deck/$_d"
done
assert_file_contains "cap=5 mirrors shed_ui transition to kmsg" "$GOV_KMSG" "cap=5 shed_ui:"
assert_file_contains "cap=5 mirrors shed_daemons transition to kmsg" "$GOV_KMSG" "cap=5 shed_daemons:"

# 2d. Startup reconciliation: pre-existing shed_ui and shed_daemons at cap=50 removed on first iteration
: > "$GOV_CALLS"
: > "$GOV_KMSG"
printf '50\n' > "$GOV_BAT/capacity"
# Simulate fresh process restart with stale flags already on disk
shed_ui=0
shed_daemons=0
main_loop

if [ ! -e "$GOV_STATE/shed_ui" ] && [ ! -e "$GOV_STATE/shed_daemons" ]; then
  pass "startup reconciliation at cap=50 removes pre-existing shed_ui and shed_daemons on first loop"
else
  fail "startup reconciliation at cap=50 removes pre-existing shed_ui and shed_daemons on first loop" "flags still exist"
fi
assert_file_contains "startup reconciliation relaunches kiosk" "$GOV_CALLS" "am start -n com.local.deckkiosk/.MainActivity"
assert_file_contains "startup reconciliation mirrors restore to kmsg" "$GOV_KMSG" "cap=50 restore:"

# 2e. Recovery at cap=22 removes both flags
printf '1\n' > "$GOV_STATE/shed_ui"
printf '1\n' > "$GOV_STATE/shed_daemons"
chmod 600 "$GOV_STATE/shed_ui" "$GOV_STATE/shed_daemons"
: > "$GOV_CALLS"
printf '22\n' > "$GOV_BAT/capacity"
main_loop

if [ ! -e "$GOV_STATE/shed_ui" ] && [ ! -e "$GOV_STATE/shed_daemons" ]; then
  pass "cap=22 removes both shed_ui and shed_daemons flags"
else
  fail "cap=22 removes both shed_ui and shed_daemons flags" "flags still exist"
fi
assert_file_contains "cap=22 relaunches kiosk" "$GOV_CALLS" "am start -n com.local.deckkiosk/.MainActivity"

# 2f. Untrusted deck_cycle.py refuses chroot, while screen & kiosk shedding still work
chmod 777 "$GOV_DECK/deck_cycle.py"
: > "$GOV_CALLS"
: > "$GOV_KMSG"
printf '5\n' > "$GOV_BAT/capacity"
main_loop

assert_file_contains "untrusted deck_cycle.py still sleeps screen" "$GOV_CALLS" "input keyevent 26"
assert_file_contains "untrusted deck_cycle.py still force-stops kiosk" "$GOV_CALLS" "am force-stop com.local.deckkiosk"
assert_file_not_contains "untrusted deck_cycle.py never invokes chroot" "$GOV_CALLS" "chroot "
assert_file_contains "untrusted deck_cycle.py logs chroot refusal to kmsg" "$GOV_KMSG" "REFUSED chroot deck_cycle.py:"
chmod 700 "$GOV_DECK/deck_cycle.py"
rm -f "$GOV_STATE/shed_ui" "$GOV_STATE/shed_daemons"

# 2g. Missing/untrusted chroot still allows screen & kiosk shedding (independent of chroot health)
ORIG_CH="$CH"
CH="$T2/missing_chroot"
: > "$GOV_CALLS"
: > "$GOV_KMSG"
printf '10\n' > "$GOV_BAT/capacity"
main_loop

assert_file_contains "missing chroot still sleeps screen at cap=10" "$GOV_CALLS" "input keyevent 26"
assert_file_contains "missing chroot still force-stops kiosk at cap=10" "$GOV_CALLS" "am force-stop com.local.deckkiosk"
assert_file_not_contains "missing chroot never invokes chroot" "$GOV_CALLS" "chroot "
CH="$ORIG_CH"

PATH="$ORIG_PATH"

# ==============================================================================
# 3. deck/deck_watchdog.sh fallback loop shed-flag enforcement & fail-open
# ==============================================================================
T3="$TMPDIR_ROOT/t3_wd"
WD_DECK="$T3/deck"
WD_LOGS="$WD_DECK/logs"
WD_STATE="$WD_DECK/state"
WD_MOCK="$T3/mock_bin"
WD_CALLS="$T3/wd_calls.log"
WD_KMSG="$T3/wd_kmsg"

mkdir -p "$WD_DECK/lte" "$WD_LOGS" "$WD_STATE" "$WD_MOCK"
chmod 700 "$WD_DECK" "$WD_DECK/lte" "$WD_LOGS" "$WD_STATE"
: > "$WD_CALLS"
: > "$WD_KMSG"

for _rel in deck_server rf_collector rf_watchdog lte/lte_watch lte_decode usb_pull modem_log gnss_log talk_ptt; do
  printf '#!/usr/bin/env python3\n' > "$WD_DECK/${_rel}.py"
  chmod 700 "$WD_DECK/${_rel}.py"
done

cat > "$WD_MOCK/pgrep" <<'EOF'
#!/bin/sh
exit 1
EOF
cat > "$WD_MOCK/python3" <<EOF
#!/bin/sh
printf 'py %s\n' "\$*" >> "$WD_CALLS"
EOF
cat > "$WD_MOCK/am" <<EOF
#!/bin/sh
printf 'am %s\n' "\$*" >> "$WD_CALLS"
EOF
chmod 755 "$WD_MOCK/pgrep" "$WD_MOCK/python3" "$WD_MOCK/am"

DECK_WATCHDOG_LIB_ONLY=1
# shellcheck source=../deck/deck_watchdog.sh
. "$REPO_ROOT/deck/deck_watchdog.sh"

DECK="$WD_DECK"
LOG_DIR="$WD_LOGS"
LOG="$WD_LOGS/deck.log"
LOG_MAX_BYTES=2097152
LOG_MAX_BACKUPS=3
STATE_DIR=""
SHED_UI_FLAG=""
SHED_DAEMONS_FLAG=""
WATCHDOG_EXPECTED_UID="$CURRENT_UID"
WATCHDOG_LOOP_INTERVAL=0
WATCHDOG_MAX_LOOPS=1
PYTHON_BIN="$WD_MOCK/python3"
AM_BIN="$WD_MOCK/am"
KIOSK_WAIT=0
KMSG="$WD_KMSG"

# 3a. With trusted shed_ui and shed_daemons active, watchdog skips 4 shed daemons and kiosk
printf '1\n' > "$WD_STATE/shed_ui"
printf '1\n' > "$WD_STATE/shed_daemons"
chmod 600 "$WD_STATE/shed_ui" "$WD_STATE/shed_daemons"

PATH="$WD_MOCK:$ORIG_PATH"
main_loop
"$REAL_SLEEP" 0.2

assert_file_not_contains "watchdog skips kiosk when trusted shed_ui is active" "$WD_CALLS" "am start"
for _shed in lte_decode.py modem_log.py gnss_log.py talk_ptt.py; do
  assert_file_not_contains "watchdog skips $_shed when trusted shed_daemons is active" "$WD_CALLS" "$_shed"
done
for _keep in deck_server.py rf_collector.py rf_watchdog.py lte/lte_watch.py usb_pull.py; do
  assert_file_contains "watchdog still relaunches $_keep while shed_daemons is active" "$WD_CALLS" "$_keep"
done

# 3b. Symlinked or world-writable shed flags fail open to normal supervision
rm -f "$WD_STATE/shed_ui" "$WD_STATE/shed_daemons"
printf '1\n' > "$T3/external_flag"
chmod 600 "$T3/external_flag"
ln -s "$T3/external_flag" "$WD_STATE/shed_ui"
printf '1\n' > "$WD_STATE/shed_daemons"
chmod 666 "$WD_STATE/shed_daemons"
: > "$WD_CALLS"
: > "$LOG"
chmod 600 "$LOG"

main_loop
"$REAL_SLEEP" 0.2

assert_file_contains "watchdog fails open for symlinked shed_ui and relaunches kiosk" "$WD_CALLS" "am start"
for _shed in lte_decode.py modem_log.py gnss_log.py talk_ptt.py; do
  assert_file_contains "watchdog fails open for 0666 shed_daemons and relaunches $_shed" "$WD_CALLS" "$_shed"
done
assert_file_contains "watchdog logs warning for untrusted shed_ui" "$LOG" "ignoring untrusted shed_ui flag"
assert_file_contains "watchdog logs warning for untrusted shed_daemons" "$LOG" "ignoring untrusted shed_daemons flag"

# 3c. Removing both flags restores kiosk and all 4 daemons cleanly
rm -f "$WD_STATE/shed_ui" "$WD_STATE/shed_daemons"
: > "$WD_CALLS"
main_loop
"$REAL_SLEEP" 0.2

assert_file_contains "watchdog restores kiosk after flags removed" "$WD_CALLS" "am start"
for _shed in lte_decode.py modem_log.py gnss_log.py talk_ptt.py; do
  assert_file_contains "watchdog restores $_shed after flags removed" "$WD_CALLS" "$_shed"
done

PATH="$ORIG_PATH"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
