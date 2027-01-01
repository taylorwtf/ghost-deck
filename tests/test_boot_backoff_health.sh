#!/bin/sh
# POSIX shell unit tests for bounded backoff, persistent boot-health state file,
# immediate daemon exit detection, Stage 2 outer retry cycles, and deck_supervisor guard.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/boot_backoff_health_test.XXXXXX") || {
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

get_health_field() {
  _ghf_file="$1"
  _ghf_key="$2"
  sed -n "s/^${_ghf_key}=//p" "$_ghf_file" 2>/dev/null | head -n 1
}

wait_for_lines() {
  _wfl_file="$1"
  _wfl_want="$2"
  _wfl_i=0
  while [ "$_wfl_i" -lt 40 ]; do
    _wfl_cur=$(wc -l < "$_wfl_file" | tr -d ' ')
    if [ "$_wfl_cur" -ge "$_wfl_want" ]; then
      return 0
    fi
    "$REAL_SLEEP" 0.05 2>/dev/null || "$REAL_SLEEP" 1
    _wfl_i=$((_wfl_i + 1))
  done
  return 1
}

# ==============================================================================
# 0. Strict POSIX sh -n syntax checks
# ==============================================================================
if sh -n "$REPO_ROOT/boot/99-deck.sh"; then
  pass "boot/99-deck.sh passes sh -n syntax check"
else
  fail "boot/99-deck.sh passes sh -n syntax check" "syntax error"
fi

if sh -n "$REPO_ROOT/boot/stage2-service.sh"; then
  pass "boot/stage2-service.sh passes sh -n syntax check"
else
  fail "boot/stage2-service.sh passes sh -n syntax check" "syntax error"
fi

if grep -nE '(^|[^A-Za-z0-9_])KMSG[_]PATH=|\$[{]?KMSG[_]PATH([^A-Za-z0-9_]|$)' "$SCRIPT_DIR/test_boot_backoff_health.sh" >/dev/null 2>&1; then
  fail "tests/test_boot_backoff_health.sh has zero stray KMSG_PATH assignments or references" "found unbound KMSG_PATH reference"
else
  pass "tests/test_boot_backoff_health.sh has zero stray KMSG_PATH assignments or references"
fi

# Source boot/99-deck.sh library helpers
DECK_BOOT_LIB_ONLY=1
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"

# ==============================================================================
# 1. write_boot_health() atomic write, format, sync, and trust enforcement
# ==============================================================================
BH_DIR="$TMPDIR_ROOT/bh_trust/edge-core"
BOOT_HEALTH_FILE="$BH_DIR/boot-health.state"
KMSG="$TMPDIR_ROOT/bh_trust/kmsg"
mkdir -p "$TMPDIR_ROOT/bh_trust"
: > "$KMSG"

if write_boot_health "stage1_prep" "DEGRADED" 3 "mount /proc busy" "$CURRENT_UID"; then
  pass "write_boot_health creates missing parent dir and writes state file atomically"
else
  fail "write_boot_health creates missing parent dir and writes state file atomically" "returned non-zero: $TRUST_ERR"
fi

assert_eq "health file records phase" "stage1_prep" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "health file records status" "DEGRADED" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "health file records consecutive_failures" "3" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
assert_eq "health file records last_error" "mount /proc busy" "$(get_health_field "$BOOT_HEALTH_FILE" last_error)"
_bh_utc=$(get_health_field "$BOOT_HEALTH_FILE" updated_utc)
case "$_bh_utc" in
  [0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]Z)
    pass "health file records ISO-8601 UTC timestamp ($_bh_utc)" ;;
  *)
    fail "health file records ISO-8601 UTC timestamp" "got '$_bh_utc'" ;;
esac

_bh_mode=$(get_mode "$BOOT_HEALTH_FILE")
assert_eq "health file has mode 600" "600" "$_bh_mode"

_leftover_tmp=0
for _f in "$BH_DIR"/*.tmp.*; do
  [ -e "$_f" ] && _leftover_tmp=1
done
assert_eq "write_boot_health leaves zero temp files" "0" "$_leftover_tmp"

# Reject wrong UID (default uid 0 when running as non-root)
if [ "$CURRENT_UID" != "0" ]; then
  if write_boot_health "stage1_prep" "DEGRADED" 1 "uid check" 0; then
    fail "write_boot_health rejects non-root owned directory by default" "returned 0"
  else
    pass "write_boot_health rejects non-root owned directory by default"
  fi
fi

# Reject symlinked target file
SYM_HEALTH="$BH_DIR/sym-health.state"
ln -s "$BOOT_HEALTH_FILE" "$SYM_HEALTH"
BOOT_HEALTH_FILE="$SYM_HEALTH"
if write_boot_health "stage1_prep" "HUNG" 5 "symlink target" "$CURRENT_UID"; then
  fail "write_boot_health rejects symlinked state file" "returned 0"
else
  pass "write_boot_health rejects symlinked state file"
fi
assert_contains "symlinked state file error mentions symlink" "symlink" "$TRUST_ERR"

# Reject symlinked parent directory
SYM_PARENT="$TMPDIR_ROOT/bh_trust/sym_parent"
ln -s "$BH_DIR" "$SYM_PARENT"
BOOT_HEALTH_FILE="$SYM_PARENT/boot-health.state"
if write_boot_health "stage1_prep" "HUNG" 5 "symlink parent" "$CURRENT_UID"; then
  fail "write_boot_health rejects symlinked parent directory" "returned 0"
else
  pass "write_boot_health rejects symlinked parent directory"
fi
assert_contains "symlinked parent error mentions symlink" "symlink" "$TRUST_ERR"

# Reject group/world-writable parent directory
GW_PARENT="$TMPDIR_ROOT/bh_trust/gw_parent"
mkdir -p "$GW_PARENT"
chmod 777 "$GW_PARENT"
BOOT_HEALTH_FILE="$GW_PARENT/boot-health.state"
if write_boot_health "stage1_prep" "HUNG" 5 "gw parent" "$CURRENT_UID"; then
  fail "write_boot_health rejects world-writable parent directory" "returned 0"
else
  pass "write_boot_health rejects world-writable parent directory"
fi
chmod 700 "$GW_PARENT"

# Verify optional 6th [target_file] argument writes to custom path without touching BOOT_HEALTH_FILE
BOOT_HEALTH_FILE="$BH_DIR/boot-health.state"
ALT_HEALTH_FILE="$BH_DIR/stage2-health.state"
if write_boot_health "stage2_complete" "HEALTHY" 0 "none" "$CURRENT_UID" "$ALT_HEALTH_FILE"; then
  pass "write_boot_health accepts optional target_file argument"
else
  fail "write_boot_health accepts optional target_file argument" "returned non-zero: $TRUST_ERR"
fi
assert_eq "target_file records stage2_complete phase" "stage2_complete" "$(get_health_field "$ALT_HEALTH_FILE" phase)"
assert_eq "BOOT_HEALTH_FILE remains untouched when target_file is supplied" "stage1_prep" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
if write_boot_health "stage2_complete" "HEALTHY" 0 "none" "$CURRENT_UID" ""; then
  fail "write_boot_health fails closed when explicit target_file is empty" "returned 0"
else
  pass "write_boot_health fails closed when explicit target_file is empty"
fi

# ==============================================================================
# Helper to set up isolated mock environment for main_loop() and stage2 tests
# ==============================================================================
setup_case() {
  _sc_name="$1"
  CASE_DIR="$TMPDIR_ROOT/$_sc_name"
  MOCK_BIN="$CASE_DIR/mock_bin"
  STATE_DIR="$CASE_DIR/state"
  EDGE_CORE_DIR="$CASE_DIR/edge-core"
  CH="$CASE_DIR/chroot"
  DECK_DIR="$CH/root/deck"
  LOG_DIR="$DECK_DIR/logs"
  HOST_LOG="$LOG_DIR/deck.log"
  KMSG="$CASE_DIR/kmsg"
  PROC_MOUNTS="$CASE_DIR/proc_mounts"
  BOOT_HEALTH_FILE="$EDGE_CORE_DIR/boot-health.state"
  STAGE2_HEALTH_FILE="$EDGE_CORE_DIR/stage2-health.state"
  BOOT_HEALTH_EXPECTED_UID=0
  BCB_HELPER="$CASE_DIR/missing_bcb.sh"
  PIL_STATUS_FILE="$CASE_DIR/missing_pil"
  PIL_FIRMWARE_IMAGE_DIR="$CASE_DIR/missing_fw"
  PSTORE_DIR="$CASE_DIR/missing_pstore"
  MOUNT_MAX_ATTEMPTS=1
  MOUNT_INITIAL_DELAY=1
  LOOP_INTERVAL=2
  BOOT_BACKOFF_BASE=""
  BOOT_BACKOFF_MAX=10
  BOOT_DEGRADED_THRESHOLD=2
  BOOT_HUNG_THRESHOLD=4
  BOOT_DAEMON_VERIFY_DELAY=0
  BOOT_MAX_LOOPS=1
  TRUST_ERR=""
  MOUNT_ERR=""

  mkdir -p "$MOCK_BIN" "$STATE_DIR" "$EDGE_CORE_DIR" "$LOG_DIR"
  chmod 755 "$CH" "$CH/root"
  chmod 700 "$EDGE_CORE_DIR" "$DECK_DIR" "$LOG_DIR"
  printf '#!/usr/bin/env python3\nprint("supervisor")\n' > "$DECK_DIR/deck_supervisor.py"
  chmod 700 "$DECK_DIR/deck_supervisor.py"
  : > "$PROC_MOUNTS"
  : > "$HOST_LOG"
  chmod 600 "$HOST_LOG"
  : > "$KMSG"
  : > "$STATE_DIR/sleep.log"
  : > "$STATE_DIR/sync.log"
  : > "$STATE_DIR/chroot.log"

  # Mock stat returning uid 0 while preserving real mode
  cat > "$MOCK_BIN/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%a" ]; then
  exec "$REAL_STAT" -c '%a' "\$3"
fi
exec "$REAL_STAT" "\$@"
EOF
  chmod 755 "$MOCK_BIN/stat"

  cat > "$MOCK_BIN/sleep" <<EOF
#!/bin/sh
printf '%s\n' "\$1" >> "$STATE_DIR/sleep.log"
exit 0
EOF
  chmod 755 "$MOCK_BIN/sleep"

  cat > "$MOCK_BIN/sync" <<EOF
#!/bin/sh
printf 'sync\n' >> "$STATE_DIR/sync.log"
exit 0
EOF
  chmod 755 "$MOCK_BIN/sync"

  cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
exit 0
EOF
  chmod 755 "$MOCK_BIN/chroot"

  cat > "$MOCK_BIN/pgrep" <<'EOF'
#!/bin/sh
exit 1
EOF
  chmod 755 "$MOCK_BIN/pgrep"

  cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
if [ "\${1:-}" = "-o" ] && [ "\${2:-}" = "remount,ro,bind" ]; then
  _tmp="$PROC_MOUNTS.tmp"
  awk -v tgt="\$3" '\$2 == tgt { \$4 = "ro,bind" } { print }' "$PROC_MOUNTS" > "\$_tmp" && mv "\$_tmp" "$PROC_MOUNTS"
  exit 0
fi
for _arg in "\$@"; do _tgt="\$_arg"; done
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
  chmod 755 "$MOCK_BIN/mount"

  PATH="$MOCK_BIN:$ORIG_PATH"
}

teardown_case() {
  PATH="$ORIG_PATH"
}

# ==============================================================================
# 2. 99-deck.sh: repeated verify_chroot_paths failures back off to cap & HUNG
# ==============================================================================
setup_case "chroot_backoff_hung"
CH_SYM="$CASE_DIR/symlinked_chroot"
ln -s "$CH" "$CH_SYM"
CH="$CH_SYM"
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
LOOP_INTERVAL=2
BOOT_BACKOFF_MAX=10
BOOT_DEGRADED_THRESHOLD=2
BOOT_HUNG_THRESHOLD=4
BOOT_MAX_LOOPS=6

main_loop 2>/dev/null

SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "verify_chroot_paths backoff caps at BOOT_BACKOFF_MAX (2 4 8 10 10 10)" "2 4 8 10 10 10" "$SLEEP_SEQ"
assert_eq "chroot failure health phase is stage1_chroot" "stage1_chroot" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "chroot failure health status reaches HUNG" "HUNG" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "chroot failure records consecutive_failures=6" "6" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
assert_contains "chroot failure records symlink error reason" "symlink" "$(get_health_field "$BOOT_HEALTH_FILE" last_error)"

# Verify concise transition logging (3 transitions: STARTING->RETRYING, RETRYING->DEGRADED, DEGRADED->HUNG)
TRANS_COUNT=$(grep -c '\[BOOT\] health ' "$KMSG" || true)
assert_eq "chroot failure emits only 3 state transition log lines across 6 cycles" "3" "$TRANS_COUNT"
REFUSED_COUNT=$(grep -c '\[BOOT\] REFUSED chroot:' "$KMSG" || true)
assert_eq "chroot failure logs REFUSED chroot once without spamming every cycle" "1" "$REFUSED_COUNT"
SYNC_COUNT=$(wc -l < "$STATE_DIR/sync.log" | tr -d ' ')
if [ "$SYNC_COUNT" -ge 6 ]; then
  pass "chroot failure calls sync after writing health file"
else
  fail "chroot failure calls sync after writing health file" "expected >=6 sync calls, got $SYNC_COUNT"
fi
teardown_case

# ==============================================================================
# 3. 99-deck.sh: repeated prep() failures back off to cap & record HUNG
# ==============================================================================
setup_case "prep_backoff_hung"
cat > "$MOCK_BIN/mount" <<'EOF'
#!/bin/sh
printf 'mount device busy\n' >&2
exit 16
EOF
chmod 755 "$MOCK_BIN/mount"
MOUNT_MAX_ATTEMPTS=1
LOOP_INTERVAL=2
BOOT_BACKOFF_MAX=10
BOOT_DEGRADED_THRESHOLD=2
BOOT_HUNG_THRESHOLD=4
BOOT_MAX_LOOPS=5

main_loop 2>/dev/null

SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "prep() failure backoff caps at BOOT_BACKOFF_MAX (2 4 8 10 10)" "2 4 8 10 10" "$SLEEP_SEQ"
assert_eq "prep() failure health phase is stage1_prep" "stage1_prep" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "prep() failure health status reaches HUNG" "HUNG" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "prep() failure records consecutive_failures=5" "5" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
assert_contains "prep() failure records mount error reason" "failed to mount" "$(get_health_field "$BOOT_HEALTH_FILE" last_error)"
teardown_case

# ==============================================================================
# 4. 99-deck.sh: immediate deck_supervisor.py exit detected -> DEGRADED / HUNG
# ==============================================================================
setup_case "watchdog_immediate_exit"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF
# sshd is running, deck_supervisor.py is NEVER running (exits immediately after launch)
cat > "$MOCK_BIN/pgrep" <<'EOF'
#!/bin/sh
case "$*" in
  *"sshd -p 2222"*) exit 0 ;;
  *deck_supervisor.py*) exit 1 ;;
esac
exit 1
EOF
chmod 755 "$MOCK_BIN/pgrep"
LOOP_INTERVAL=2
BOOT_BACKOFF_MAX=8
BOOT_DEGRADED_THRESHOLD=2
BOOT_HUNG_THRESHOLD=3
BOOT_DAEMON_VERIFY_DELAY=0
BOOT_MAX_LOOPS=3

main_loop 2>/dev/null

SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "immediate deck_supervisor.py exit backs off (2 4 8)" "2 4 8" "$SLEEP_SEQ"
assert_eq "deck_supervisor.py immediate exit phase is stage1_watchdog" "stage1_watchdog" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "deck_supervisor.py immediate exit reaches HUNG" "HUNG" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "deck_supervisor.py immediate exit records consecutive_failures=3" "3" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
assert_contains "deck_supervisor.py immediate exit records reason" "deck_supervisor.py exited immediately" "$(get_health_field "$BOOT_HEALTH_FILE" last_error)"
teardown_case

# ==============================================================================
# 5. 99-deck.sh: immediate sshd exit detected -> DEGRADED
# ==============================================================================
setup_case "sshd_immediate_exit"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF
# deck_supervisor.py is running, sshd exits immediately after launch
cat > "$MOCK_BIN/pgrep" <<'EOF'
#!/bin/sh
case "$*" in
  *deck_supervisor.py*) exit 0 ;;
  *"sshd -p 2222"*) exit 1 ;;
esac
exit 1
EOF
chmod 755 "$MOCK_BIN/pgrep"
LOOP_INTERVAL=2
BOOT_BACKOFF_MAX=8
BOOT_DEGRADED_THRESHOLD=2
BOOT_HUNG_THRESHOLD=4
BOOT_DAEMON_VERIFY_DELAY=0
BOOT_MAX_LOOPS=2

main_loop 2>/dev/null

SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "immediate sshd exit backs off (2 4)" "2 4" "$SLEEP_SEQ"
assert_eq "sshd immediate exit phase is stage1_sshd" "stage1_sshd" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "sshd immediate exit reaches DEGRADED" "DEGRADED" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "sshd immediate exit records consecutive_failures=2" "2" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
assert_contains "sshd immediate exit records reason" "sshd exited immediately" "$(get_health_field "$BOOT_HEALTH_FILE" last_error)"
teardown_case

# ==============================================================================
# 6. 99-deck.sh: transient failure recovers -> resets counters, delay, HEALTHY
# ==============================================================================
setup_case "transient_recovery_healthy"
# Initial prep() call before loop (call 1) + loop 1 (call 2) + loop 2 (call 3) + loop 3 (call 4) fail;
# loop 4 (call 5) succeeds and mounts all targets!
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
if [ "\$_tgt" = "$CH/proc" ]; then
  _c=0
  [ -f "$STATE_DIR/mount_tries" ] && _c=\$(cat "$STATE_DIR/mount_tries")
  _c=\$((_c + 1))
  printf '%s' "\$_c" > "$STATE_DIR/mount_tries"
  if [ "\$_c" -le 4 ]; then
    printf 'proc not ready try %s\n' "\$_c" >&2
    exit 16
  fi
fi
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

# pgrep reports daemons running once chroot launches them
cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
case "\$*" in
  *deck_supervisor.py*) : > "$STATE_DIR/wd_up" ;;
  *"sshd -p 2222"*) : > "$STATE_DIR/sshd_up" ;;
esac
exit 0
EOF
chmod 755 "$MOCK_BIN/chroot"

cat > "$MOCK_BIN/pgrep" <<EOF
#!/bin/sh
case "\$*" in
  *deck_supervisor.py*) [ -f "$STATE_DIR/wd_up" ] && exit 0 || exit 1 ;;
  *"sshd -p 2222"*) [ -f "$STATE_DIR/sshd_up" ] && exit 0 || exit 1 ;;
esac
exit 1
EOF
chmod 755 "$MOCK_BIN/pgrep"

MOUNT_MAX_ATTEMPTS=1
LOOP_INTERVAL=2
BOOT_BACKOFF_MAX=10
BOOT_DEGRADED_THRESHOLD=2
BOOT_HUNG_THRESHOLD=5
BOOT_DAEMON_VERIFY_DELAY=0
BOOT_MAX_LOOPS=5

main_loop 2>/dev/null

SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "recovery resets sleep interval back to LOOP_INTERVAL (2 4 8 2 2)" "2 4 8 2 2" "$SLEEP_SEQ"
assert_eq "recovery sets health phase to stage1_supervise" "stage1_supervise" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "recovery sets health status to HEALTHY" "HEALTHY" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "recovery resets consecutive_failures to 0" "0" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
assert_eq "recovery resets last_error to none" "none" "$(get_health_field "$BOOT_HEALTH_FILE" last_error)"
HEALTHY_LOGS=$(grep -c 'DEGRADED->HEALTHY' "$KMSG" || true)
assert_eq "recovery emits single DEGRADED->HEALTHY transition log" "1" "$HEALTHY_LOGS"
teardown_case

# ==============================================================================
# Helper for Stage 2 full mock environment
# ==============================================================================
setup_stage2_case() {
  setup_case "$1"
  WIFI_DST="$CH/data/misc/wifi/sockets"
  mkdir -p "$DECK_DIR/lte" "$WIFI_DST"
  chmod 700 "$DECK_DIR/lte"

  for _s2_script in \
    "$DECK_DIR/lte/lte_watch.py" \
    "$DECK_DIR/rf_collector.py" \
    "$DECK_DIR/rf_watchdog.py" \
    "$DECK_DIR/usb_pull.py" \
    "$DECK_DIR/lte_decode.py" \
    "$DECK_DIR/deck_supervisor.py" \
    "$DECK_DIR/rndis_keep.py" \
    "$DECK_DIR/launch_keep.sh"; do
    printf '#!/bin/sh\n' > "$_s2_script"
    chmod 700 "$_s2_script"
  done

  : > "$STATE_DIR/pkill.log"
  : > "$STATE_DIR/am.log"
  : > "$STATE_DIR/deck.log"

  cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $WIFI_DST tmpfs rw 0 0
EOF

  cat > "$MOCK_BIN/netstat" <<'EOF'
#!/bin/sh
printf 'tcp        0      0 0.0.0.0:8400            0.0.0.0:*               LISTEN\n'
exit 0
EOF
  chmod 755 "$MOCK_BIN/netstat"

  cat > "$MOCK_BIN/pkill" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/pkill.log"
exit 0
EOF
  chmod 755 "$MOCK_BIN/pkill"

  cat > "$MOCK_BIN/am" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/am.log"
exit 0
EOF
  chmod 755 "$MOCK_BIN/am"

  cat > "$MOCK_BIN/setsid" <<'EOF'
#!/bin/sh
exec "$@"
EOF
  chmod 755 "$MOCK_BIN/setsid"
}

# ==============================================================================
# 7. stage2-service.sh: bounded outer retry cycles on :8400 timeout + marker
# ==============================================================================
setup_stage2_case "stage2_8400_exhausted"
cat > "$MOCK_BIN/netstat" <<'EOF'
#!/bin/sh
printf 'tcp        0      0 0.0.0.0:2222            0.0.0.0:*               LISTEN\n'
exit 0
EOF
chmod 755 "$MOCK_BIN/netstat"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=3 \
  STAGE2_WAIT_MAX_ATTEMPTS=2 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_RETRY_BACKOFF_INITIAL=5 \
  STAGE2_RETRY_BACKOFF_MAX=8 \
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
  BOOT_HEALTH_FILE="$BOOT_HEALTH_FILE" \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  KMSG="$KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?

assert_eq "stage2 :8400 exhaustion exits 1" "1" "$S2_RC"
SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "stage2 :8400 exhaustion runs bounded outer retry cycles with capped backoff" "1 1 5 1 1 8 1 1" "$SLEEP_SEQ"
assert_eq "stage2 exhaustion health phase is stage2_wait_8400" "stage2_wait_8400" "$(get_health_field "$STAGE2_HEALTH_FILE" phase)"
assert_eq "stage2 exhaustion health status is DEGRADED" "DEGRADED" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
assert_eq "stage2 exhaustion records consecutive_failures=3" "3" "$(get_health_field "$STAGE2_HEALTH_FILE" consecutive_failures)"
assert_contains "stage2 exhaustion records :8400 timeout reason" "timed out waiting for :8400" "$(get_health_field "$STAGE2_HEALTH_FILE" last_error)"
assert_eq "stage2 exhaustion invokes pkill 0 times" "0" "$(wc -l < "$STATE_DIR/pkill.log" | tr -d ' ')"
assert_eq "stage2 exhaustion invokes chroot 0 times" "0" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"
teardown_case

# ==============================================================================
# 8. stage2-service.sh: :8400 becomes ready on outer retry cycle 2 -> HEALTHY
# ==============================================================================
setup_stage2_case "stage2_8400_recovers_cycle2"
# First 3 netstat calls fail (2 attempts + post-loop check of cycle 1), 4th succeeds (cycle 2)
cat > "$MOCK_BIN/netstat" <<EOF
#!/bin/sh
_c=0
[ -f "$STATE_DIR/ns_tries" ] && _c=\$(cat "$STATE_DIR/ns_tries")
_c=\$((_c + 1))
printf '%s' "\$_c" > "$STATE_DIR/ns_tries"
if [ "\$_c" -le 3 ]; then
  printf 'tcp        0      0 0.0.0.0:2222            0.0.0.0:*               LISTEN\n'
else
  printf 'tcp        0      0 0.0.0.0:8400            0.0.0.0:*               LISTEN\n'
fi
exit 0
EOF
chmod 755 "$MOCK_BIN/netstat"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=3 \
  STAGE2_WAIT_MAX_ATTEMPTS=2 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_RETRY_BACKOFF_INITIAL=5 \
  STAGE2_RETRY_BACKOFF_MAX=10 \
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
  BOOT_HEALTH_FILE="$BOOT_HEALTH_FILE" \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  KMSG="$KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
wait_for_lines "$STATE_DIR/chroot.log" 6 || true

assert_eq "stage2 recovers on outer cycle 2 and exits 0" "0" "$S2_RC"
SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "stage2 recovery slept cycle 1 attempts + backoff (1 1 5)" "1 1 5" "$SLEEP_SEQ"
assert_eq "stage2 recovery writes phase=stage2_complete" "stage2_complete" "$(get_health_field "$STAGE2_HEALTH_FILE" phase)"
assert_eq "stage2 recovery writes status=HEALTHY" "HEALTHY" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
assert_eq "stage2 recovery resets consecutive_failures=0" "0" "$(get_health_field "$STAGE2_HEALTH_FILE" consecutive_failures)"
teardown_case

# ==============================================================================
# 9. stage2-service.sh: never launches duplicate deck_supervisor.py
# ==============================================================================
setup_stage2_case "stage2_supervisor_single_launcher"
cat > "$MOCK_BIN/pgrep" <<'EOF'
#!/bin/sh
case "$*" in
  *deck_supervisor.py*) exit 0 ;;
esac
exit 1
EOF
chmod 755 "$MOCK_BIN/pgrep"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
  BOOT_HEALTH_FILE="$BOOT_HEALTH_FILE" \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  KMSG="$KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
wait_for_lines "$STATE_DIR/chroot.log" 1 || true
CHROOT_LOG_CONTENT=$(cat "$STATE_DIR/chroot.log")

assert_eq "stage2 with running deck_supervisor.py exits 0" "0" "$S2_RC"
assert_not_contains "stage2 skips launching duplicate deck_supervisor.py" "deck_supervisor.py" "$CHROOT_LOG_CONTENT"
assert_eq "stage2 launches only launch_keep.sh (1 chroot command)" "1" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"
assert_not_contains "stage2 does not launch supervisor-owned lte_watch.py" "lte_watch.py" "$CHROOT_LOG_CONTENT"
assert_not_contains "stage2 does not launch supervisor-owned rf_collector.py" "rf_collector.py" "$CHROOT_LOG_CONTENT"
assert_contains "stage2 still launches missing launch_keep.sh" "launch_keep.sh" "$CHROOT_LOG_CONTENT"
teardown_case

# ==============================================================================
# 10. Cross-stage write isolation (Stage 1 <-> Stage 2)
# ==============================================================================
# 10a. Stage 1 recovery after Stage 2 DEGRADED leaves stage2-health.state intact
setup_stage2_case "cross_stage1_recovery_preserves_stage2"
write_boot_health "stage2_daemons" "DEGRADED" 2 "REFUSED stage2 daemons: rf_watchdog,launch_keep.sh" 0 "$STAGE2_HEALTH_FILE"

cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
case "\$*" in
  *deck_supervisor.py*) : > "$STATE_DIR/wd_up" ;;
  *"sshd -p 2222"*) : > "$STATE_DIR/sshd_up" ;;
esac
exit 0
EOF
chmod 755 "$MOCK_BIN/chroot"

cat > "$MOCK_BIN/pgrep" <<EOF
#!/bin/sh
case "\$*" in
  *deck_supervisor.py*) [ -f "$STATE_DIR/wd_up" ] && exit 0 || exit 1 ;;
  *"sshd -p 2222"*) [ -f "$STATE_DIR/sshd_up" ] && exit 0 || exit 1 ;;
esac
exit 1
EOF
chmod 755 "$MOCK_BIN/pgrep"

BOOT_MAX_LOOPS=1
main_loop 2>/dev/null

assert_eq "Stage 1 recovery writes HEALTHY to boot-health.state" "HEALTHY" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "Stage 1 recovery leaves stage2-health.state status DEGRADED" "DEGRADED" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
assert_eq "Stage 1 recovery leaves stage2-health.state phase stage2_daemons" "stage2_daemons" "$(get_health_field "$STAGE2_HEALTH_FILE" phase)"
assert_eq "Stage 1 recovery leaves stage2-health.state consecutive_failures=2" "2" "$(get_health_field "$STAGE2_HEALTH_FILE" consecutive_failures)"
teardown_case

# 10b. Stage 2 completion after Stage 1 HUNG leaves boot-health.state intact
setup_stage2_case "cross_stage2_complete_preserves_stage1"
write_boot_health "stage1_chroot" "HUNG" 6 "directory chroot is a symlink" 0 "$BOOT_HEALTH_FILE"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
  BOOT_HEALTH_FILE="$BOOT_HEALTH_FILE" \
  STAGE2_HEALTH_FILE="$STAGE2_HEALTH_FILE" \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  KMSG="$KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
wait_for_lines "$STATE_DIR/chroot.log" 1 || true

assert_eq "Stage 2 completion exits 0" "0" "$S2_RC"
assert_eq "Stage 2 completion writes HEALTHY to stage2-health.state" "HEALTHY" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
assert_eq "Stage 2 completion leaves boot-health.state status HUNG" "HUNG" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "Stage 2 completion leaves boot-health.state phase stage1_chroot" "stage1_chroot" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "Stage 2 completion leaves boot-health.state consecutive_failures=6" "6" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
teardown_case

# ==============================================================================
# 11. stage2-service.sh: refused daemon launches report DEGRADED
# ==============================================================================
# 11a. Single refused Stage 2 launch (launch_keep.sh symlink)
setup_stage2_case "stage2_refuse_single_daemon"
rm -f "$DECK_DIR/launch_keep.sh"
printf '#!/bin/sh\n' > "$CASE_DIR/decoy.sh"
ln -s "$CASE_DIR/decoy.sh" "$DECK_DIR/launch_keep.sh"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
  STAGE2_HEALTH_FILE="$STAGE2_HEALTH_FILE" \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  KMSG="$KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)

assert_eq "single refused daemon writes phase=stage2_daemons" "stage2_daemons" "$(get_health_field "$STAGE2_HEALTH_FILE" phase)"
assert_eq "single refused daemon writes status=DEGRADED" "DEGRADED" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
assert_eq "single refused daemon records consecutive_failures=1" "1" "$(get_health_field "$STAGE2_HEALTH_FILE" consecutive_failures)"
assert_contains "single refused daemon records launch_keep.sh in last_error" "launch_keep.sh" "$(get_health_field "$STAGE2_HEALTH_FILE" last_error)"
teardown_case

# 11b. World-writable Stage 2 launch refused (and core daemons not launched by Stage 2)
setup_stage2_case "stage2_refuse_all_daemons"
chmod 777 "$DECK_DIR/launch_keep.sh"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
  STAGE2_HEALTH_FILE="$STAGE2_HEALTH_FILE" \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  KMSG="$KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)

S2_ALL_ERR=$(get_health_field "$STAGE2_HEALTH_FILE" last_error)
assert_eq "all refused daemons writes phase=stage2_daemons" "stage2_daemons" "$(get_health_field "$STAGE2_HEALTH_FILE" phase)"
assert_eq "all refused daemons writes status=DEGRADED" "DEGRADED" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
assert_eq "all refused daemons records consecutive_failures=1" "1" "$(get_health_field "$STAGE2_HEALTH_FILE" consecutive_failures)"
assert_contains "all refused daemons last_error includes launch_keep.sh" "launch_keep.sh" "$S2_ALL_ERR"
assert_eq "all refused daemons invokes chroot 0 times" "0" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"
teardown_case

# ==============================================================================
# 12. stage2-service.sh: missing/unreadable DECK_BOOT_LIB overwrites stale HEALTHY
# ==============================================================================
setup_stage2_case "stage2_missing_lib_fallback"
write_boot_health "stage2_complete" "HEALTHY" 0 "none" 0 "$STAGE2_HEALTH_FILE"
write_boot_health "stage1_prep" "HUNG" 5 "stage1 error" 0 "$BOOT_HEALTH_FILE"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
  STAGE2_HEALTH_FILE="$STAGE2_HEALTH_FILE" \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$CASE_DIR/nonexistent-99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  KMSG="$KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?

assert_eq "missing DECK_BOOT_LIB exits 1" "1" "$S2_RC"
assert_eq "missing DECK_BOOT_LIB overwrites stage2 phase to stage2_lib" "stage2_lib" "$(get_health_field "$STAGE2_HEALTH_FILE" phase)"
assert_eq "missing DECK_BOOT_LIB overwrites stale HEALTHY with DEGRADED" "DEGRADED" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
assert_eq "missing DECK_BOOT_LIB records consecutive_failures=1" "1" "$(get_health_field "$STAGE2_HEALTH_FILE" consecutive_failures)"
assert_contains "missing DECK_BOOT_LIB records unavailable reason" "boot library unavailable" "$(get_health_field "$STAGE2_HEALTH_FILE" last_error)"
assert_eq "missing DECK_BOOT_LIB preserves mode 600" "600" "$(get_mode "$STAGE2_HEALTH_FILE")"
assert_eq "missing DECK_BOOT_LIB leaves boot-health.state untouched" "HUNG" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
_s2_leftover_tmp=0
for _f in "$EDGE_CORE_DIR"/*.tmp.*; do
  [ -e "$_f" ] && _s2_leftover_tmp=1
done
assert_eq "missing DECK_BOOT_LIB fallback leaves zero temp files" "0" "$_s2_leftover_tmp"

# Unreadable DECK_BOOT_LIB (when running as non-root)
if [ "$CURRENT_UID" != "0" ]; then
  write_boot_health "stage2_complete" "HEALTHY" 0 "none" 0 "$STAGE2_HEALTH_FILE"
  UNREADABLE_LIB="$CASE_DIR/unreadable-99-deck.sh"
  printf '#!/bin/sh\n' > "$UNREADABLE_LIB"
  chmod 000 "$UNREADABLE_LIB"
  S2_OUT=$(
    STAGE2_NO_EXEC_LOG=1 \
    STAGE2_WAIT_MAX_CYCLES=1 \
    STAGE2_WAIT_MAX_ATTEMPTS=1 \
    STAGE2_WAIT_INTERVAL=1 \
    EDGE_CORE_DIR="$EDGE_CORE_DIR" \
    STAGE2_HEALTH_FILE="$STAGE2_HEALTH_FILE" \
    STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
    DECK_BOOT_LIB="$UNREADABLE_LIB" \
    CH="$CH" \
    DECK_DIR="$DECK_DIR" \
    LOG_DIR="$LOG_DIR" \
    HOST_LOG="$HOST_LOG" \
    KMSG="$KMSG" \
    PROC_MOUNTS="$PROC_MOUNTS" \
    WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
    WIFI_SOCKETS_DST="$WIFI_DST" \
    sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
  )
  S2_RC=$?
  chmod 600 "$UNREADABLE_LIB"
  assert_eq "unreadable DECK_BOOT_LIB exits 1" "1" "$S2_RC"
  assert_eq "unreadable DECK_BOOT_LIB overwrites stale HEALTHY with DEGRADED" "DEGRADED" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
fi
teardown_case

# ==============================================================================
# 13. Inline Stage 2 fallback writer trust checks (symlinks, perms, uid, zero tmp)
# ==============================================================================
FB_DIR="$TMPDIR_ROOT/s2_fb_trust/edge-core"
FB_KMSG="$TMPDIR_ROOT/s2_fb_trust/kmsg"
mkdir -p "$FB_DIR"
chmod 700 "$FB_DIR"
: > "$FB_KMSG"

# Run fallback writer checks in a subshell with real stat (no mock)
(
  DECK_STAGE2_LIB_ONLY=1
  KMSG="$FB_KMSG"
  # shellcheck source=../boot/stage2-service.sh
  . "$REPO_ROOT/boot/stage2-service.sh"
  _s2_lib_loaded=0

  # Valid fallback write
  STAGE2_HEALTH_FILE="$FB_DIR/stage2-health.state"
  _s2_write_health "stage2_lib" "DEGRADED" 1 "missing lib" "$CURRENT_UID" || exit 10

  # Reject symlinked target file
  ln -s "$FB_DIR/stage2-health.state" "$FB_DIR/sym-stage2.state"
  STAGE2_HEALTH_FILE="$FB_DIR/sym-stage2.state"
  if _s2_write_health "stage2_lib" "DEGRADED" 1 "sym target" "$CURRENT_UID"; then
    exit 11
  fi

  # Reject symlinked parent directory
  ln -s "$FB_DIR" "$TMPDIR_ROOT/s2_fb_trust/sym_parent"
  STAGE2_HEALTH_FILE="$TMPDIR_ROOT/s2_fb_trust/sym_parent/stage2-health.state"
  if _s2_write_health "stage2_lib" "DEGRADED" 1 "sym parent" "$CURRENT_UID"; then
    exit 12
  fi

  # Reject world-writable parent directory
  mkdir -p "$TMPDIR_ROOT/s2_fb_trust/gw_parent"
  chmod 777 "$TMPDIR_ROOT/s2_fb_trust/gw_parent"
  STAGE2_HEALTH_FILE="$TMPDIR_ROOT/s2_fb_trust/gw_parent/stage2-health.state"
  if _s2_write_health "stage2_lib" "DEGRADED" 1 "gw parent" "$CURRENT_UID"; then
    chmod 700 "$TMPDIR_ROOT/s2_fb_trust/gw_parent"
    exit 13
  fi
  chmod 700 "$TMPDIR_ROOT/s2_fb_trust/gw_parent"

  # Reject wrong UID when running non-root
  if [ "$CURRENT_UID" != "0" ]; then
    STAGE2_HEALTH_FILE="$FB_DIR/stage2-health.state"
    if _s2_write_health "stage2_lib" "DEGRADED" 1 "wrong uid" 0; then
      exit 14
    fi
  fi
  exit 0
)
FB_RC=$?
assert_eq "inline fallback writer enforces symlink, permission, and UID trust checks" "0" "$FB_RC"
assert_eq "inline fallback writer wrote phase=stage2_lib" "stage2_lib" "$(get_health_field "$FB_DIR/stage2-health.state" phase)"
assert_eq "inline fallback writer wrote status=DEGRADED" "DEGRADED" "$(get_health_field "$FB_DIR/stage2-health.state" status)"
_fb_leftover_tmp=0
for _f in "$FB_DIR"/*.tmp.* "$TMPDIR_ROOT/s2_fb_trust/gw_parent"/*.tmp.*; do
  [ -e "$_f" ] && _fb_leftover_tmp=1
done
assert_eq "inline fallback writer leaves zero temp files after refusals" "0" "$_fb_leftover_tmp"

# ==============================================================================
# 10. Mode-matrix regression tests for boot/stage2-service.sh (mksh-safe)
# ==============================================================================
S2_MODE_MOCK_BIN="$TMPDIR_ROOT/s2_mode_mock_bin"
mkdir -p "$S2_MODE_MOCK_BIN"
cat > "$S2_MODE_MOCK_BIN/stat" <<'EOF'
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
chmod 755 "$S2_MODE_MOCK_BIN/stat"

S2_MODE_DIR="$TMPDIR_ROOT/s2_mode_matrix"
mkdir -p "$S2_MODE_DIR"
chmod 700 "$S2_MODE_DIR"
S2_MODE_FILE="$S2_MODE_DIR/boot-lib.sh"
S2_MODE_HEALTH="$S2_MODE_DIR/stage2-health.state"
S2_MODE_KMSG="$TMPDIR_ROOT/s2_mode_kmsg"
printf '#!/bin/sh\n' > "$S2_MODE_FILE"
printf 'phase=init\n' > "$S2_MODE_HEALTH"
: > "$S2_MODE_KMSG"
chmod 700 "$S2_MODE_FILE"
chmod 600 "$S2_MODE_HEALTH"

(
  PATH="$S2_MODE_MOCK_BIN:$ORIG_PATH"
  MOCK_STAT_UID="0"
  MOCK_STAT_DEFAULT_MODE="0700"
  export PATH MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE

  DECK_STAGE2_LIB_ONLY=1
  KMSG="$S2_MODE_KMSG"
  STAGE2_HEALTH_FILE="$S2_MODE_HEALTH"
  # shellcheck source=../boot/stage2-service.sh
  . "$REPO_ROOT/boot/stage2-service.sh"
  _s2_lib_loaded=0

  for _m in 0755 0750 0700 0644 0640 0600 2755; do
    MOCK_STAT_MODE="$_m"
    export MOCK_STAT_MODE

    MOCK_STAT_TARGET="$S2_MODE_DIR"
    export MOCK_STAT_TARGET
    _s2_verify_trusted_dir "$S2_MODE_DIR" 0 || exit 21
    _s2_write_health "stage2_mode" "HEALTHY" 0 "safe parent $_m" 0 || exit 22

    MOCK_STAT_TARGET="$S2_MODE_FILE"
    export MOCK_STAT_TARGET
    _s2_verify_trusted_file "$S2_MODE_FILE" 0 || exit 23

    MOCK_STAT_TARGET="$S2_MODE_HEALTH"
    export MOCK_STAT_TARGET
    _s2_write_health "stage2_mode" "HEALTHY" 0 "safe file $_m" 0 || exit 24
  done

  for _m in 0777 0776 0775 0770 0720 0664 0602 0020 0002; do
    MOCK_STAT_MODE="$_m"
    export MOCK_STAT_MODE

    MOCK_STAT_TARGET="$S2_MODE_DIR"
    export MOCK_STAT_TARGET
    if _s2_verify_trusted_dir "$S2_MODE_DIR" 0; then exit 31; fi
    if _s2_write_health "stage2_mode" "DEGRADED" 1 "unsafe parent $_m" 0; then exit 32; fi

    MOCK_STAT_TARGET="$S2_MODE_FILE"
    export MOCK_STAT_TARGET
    if _s2_verify_trusted_file "$S2_MODE_FILE" 0; then exit 33; fi

    MOCK_STAT_TARGET="$S2_MODE_HEALTH"
    export MOCK_STAT_TARGET
    if _s2_write_health "stage2_mode" "DEGRADED" 1 "unsafe file $_m" 0; then exit 34; fi
  done

  for _bad in "" "0888" "rwxr-xr-x"; do
    MOCK_STAT_MODE="$_bad"
    export MOCK_STAT_MODE
    MOCK_STAT_TARGET="$S2_MODE_DIR"
    export MOCK_STAT_TARGET
    if _s2_verify_trusted_dir "$S2_MODE_DIR" 0; then exit 41; fi
    if _s2_write_health "stage2_mode" "DEGRADED" 1 "bad parent" 0; then exit 42; fi
  done

  exit 0
)
S2_MODE_RC=$?
assert_eq "boot/stage2-service.sh mode matrix (safe, unsafe, invalid) passes for dir, file, and fallback health writer" "0" "$S2_MODE_RC"

# ==============================================================================
# 14. Stage 2 port 8400 probe unit tests (_s2_port_8400_listening)
# ==============================================================================
P8400_DIR="$TMPDIR_ROOT/s2_port_probe"
P8400_BIN="$P8400_DIR/bin"
mkdir -p "$P8400_BIN"
for _p8400_cmd in grep cat chmod rm; do
  _p8400_real=$(command -v "$_p8400_cmd")
  ln -s "$_p8400_real" "$P8400_BIN/$_p8400_cmd"
done

P8400_TCP_V4="$P8400_DIR/proc_net_tcp_v4"
cat > "$P8400_TCP_V4" <<'EOF'
  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 00000000:20D0 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 12345 1 0000000000000000 100 0 0 10 0
EOF

P8400_TCP_V4_LOWER="$P8400_DIR/proc_net_tcp_v4_lower"
cat > "$P8400_TCP_V4_LOWER" <<'EOF'
  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 0100007F:20d0 00000000:0000 0a 00000000:00000000 00:00000000 00000000     0        0 12346 1 0000000000000000 100 0 0 10 0
EOF

P8400_TCP_V6="$P8400_DIR/proc_net_tcp6"
cat > "$P8400_TCP_V6" <<'EOF'
  sl  local_address                         remote_address                        st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 00000000000000000000000000000000:20D0 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 12347 1 0000000000000000 100 0 0 10 0
EOF

P8400_TCP_NON_LISTEN="$P8400_DIR/proc_net_tcp_non_listen"
cat > "$P8400_TCP_NON_LISTEN" <<'EOF'
  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 0100007F:20D0 0100007F:C350 01 00000000:00000000 00:00000000 00000000     0        0 12348 1 0000000000000000 100 0 0 10 0
   1: 0100007F:20D0 0100007F:C351 06 00000000:00000000 00:00000000 00000000     0        0 12349 1 0000000000000000 100 0 0 10 0
   2: 0100007F:C352 0100007F:20D0 0A 00000000:00000000 00:00000000 00000000     0        0 12350 1 0000000000000000 100 0 0 10 0
EOF

P8400_TCP_EMPTY="$P8400_DIR/proc_net_tcp_empty"
cat > "$P8400_TCP_EMPTY" <<'EOF'
  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
EOF

P8400_NO_FILE="$P8400_DIR/does_not_exist"

(
  PATH="$P8400_BIN"
  export PATH
  DECK_STAGE2_LIB_ONLY=1
  # shellcheck source=../boot/stage2-service.sh
  . "$REPO_ROOT/boot/stage2-service.sh"

  # 14a. IPv4 /proc/net/tcp LISTEN (0A) uppercase hex :20D0
  PROC_NET_TCP="$P8400_TCP_V4"
  PROC_NET_TCP6="$P8400_NO_FILE"
  _s2_port_8400_listening || exit 10
  [ "$S2_PORT_PROBE_BACKEND_RAN" = "1" ] || exit 11

  # 14b. IPv4 /proc/net/tcp LISTEN (0a) lowercase hex :20d0
  PROC_NET_TCP="$P8400_TCP_V4_LOWER"
  PROC_NET_TCP6="$P8400_NO_FILE"
  _s2_port_8400_listening || exit 12

  # 14c. IPv6 /proc/net/tcp6 LISTEN (0A)
  PROC_NET_TCP="$P8400_TCP_EMPTY"
  PROC_NET_TCP6="$P8400_TCP_V6"
  _s2_port_8400_listening || exit 13
  [ "$S2_PORT_PROBE_BACKEND_RAN" = "1" ] || exit 14

  # 14d. Non-LISTEN states (01 ESTABLISHED, 06 TIME_WAIT, remote :20D0) rejected
  PROC_NET_TCP="$P8400_TCP_NON_LISTEN"
  PROC_NET_TCP6="$P8400_NO_FILE"
  if _s2_port_8400_listening; then exit 15; fi
  [ "$S2_PORT_PROBE_BACKEND_RAN" = "1" ] || exit 16

  # 14e. Missing backends -> returns 1 and S2_PORT_PROBE_BACKEND_RAN=0
  PROC_NET_TCP="$P8400_NO_FILE"
  PROC_NET_TCP6="$P8400_NO_FILE"
  if _s2_port_8400_listening; then exit 17; fi
  [ "$S2_PORT_PROBE_BACKEND_RAN" = "0" ] || exit 18

  # 14f. Tab-separated netstat output matches
  cat > "$P8400_BIN/netstat" <<'EOF'
#!/bin/sh
printf 'tcp\t0\t0\t0.0.0.0:8400\t0.0.0.0:*\tLISTEN\n'
exit 0
EOF
  chmod 755 "$P8400_BIN/netstat"
  _s2_port_8400_listening || exit 19
  [ "$S2_PORT_PROBE_BACKEND_RAN" = "1" ] || exit 20

  # 14g. Port-prefix :84000 rejected in netstat output
  cat > "$P8400_BIN/netstat" <<'EOF'
#!/bin/sh
printf 'tcp\t0\t0\t0.0.0.0:84000\t0.0.0.0:*\tLISTEN\n'
exit 0
EOF
  chmod 755 "$P8400_BIN/netstat"
  if _s2_port_8400_listening; then exit 21; fi
  [ "$S2_PORT_PROBE_BACKEND_RAN" = "1" ] || exit 22

  # 14h. ss fallback when netstat is absent
  rm -f "$P8400_BIN/netstat"
  cat > "$P8400_BIN/ss" <<'EOF'
#!/bin/sh
printf 'State\tRecv-Q\tSend-Q\tLocal Address:Port\tPeer Address:Port\n'
printf 'LISTEN\t0\t128\t0.0.0.0:8400\t0.0.0.0:*\n'
exit 0
EOF
  chmod 755 "$P8400_BIN/ss"
  _s2_port_8400_listening || exit 23
  [ "$S2_PORT_PROBE_BACKEND_RAN" = "1" ] || exit 24

  # 14i. Port-prefix :84000 rejected in ss output
  cat > "$P8400_BIN/ss" <<'EOF'
#!/bin/sh
printf 'LISTEN 0 128 0.0.0.0:84000 0.0.0.0:*\n'
exit 0
EOF
  chmod 755 "$P8400_BIN/ss"
  if _s2_port_8400_listening; then exit 25; fi
  [ "$S2_PORT_PROBE_BACKEND_RAN" = "1" ] || exit 26

  # 14j. Failing ss and netstat commands leave S2_PORT_PROBE_BACKEND_RAN=0
  cat > "$P8400_BIN/ss" <<'EOF'
#!/bin/sh
exit 1
EOF
  cat > "$P8400_BIN/netstat" <<'EOF'
#!/bin/sh
exit 1
EOF
  chmod 755 "$P8400_BIN/ss" "$P8400_BIN/netstat"
  if _s2_port_8400_listening; then exit 27; fi
  [ "$S2_PORT_PROBE_BACKEND_RAN" = "0" ] || exit 28

  exit 0
)
P8400_UNIT_RC=$?
assert_eq "_s2_port_8400_listening unit matrix (/proc v4/v6, non-LISTEN, tab netstat, ss fallback, :84000 reject, missing/failing backends)" "0" "$P8400_UNIT_RC"

# ==============================================================================
# 15. Stage 2 integration tests for port 8400 probe backends & diagnostics
# ==============================================================================
# 15a. Stage 2 succeeds via IPv4 /proc/net/tcp LISTEN (0A) when ss and netstat fail
setup_stage2_case "stage2_probe_proc_tcp_v4"
cat > "$MOCK_BIN/ss" <<'EOF'
#!/bin/sh
exit 1
EOF
cat > "$MOCK_BIN/netstat" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$MOCK_BIN/ss" "$MOCK_BIN/netstat"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
  STAGE2_HEALTH_FILE="$STAGE2_HEALTH_FILE" \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  KMSG="$KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  PROC_NET_TCP="$P8400_TCP_V4" \
  PROC_NET_TCP6="$P8400_NO_FILE" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
wait_for_lines "$STATE_DIR/chroot.log" 6 || true
assert_eq "stage2 IPv4 /proc/net/tcp probe exits 0" "0" "$S2_RC"
assert_eq "stage2 IPv4 /proc/net/tcp probe writes status=HEALTHY" "HEALTHY" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
assert_not_contains "stage2 IPv4 /proc/net/tcp emits no missing-backend warning" "no port 8400 probe backend" "$S2_OUT"
teardown_case

# 15b. Stage 2 succeeds via IPv6 /proc/net/tcp6 LISTEN (0A)
setup_stage2_case "stage2_probe_proc_tcp_v6"
cat > "$MOCK_BIN/ss" <<'EOF'
#!/bin/sh
exit 1
EOF
cat > "$MOCK_BIN/netstat" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$MOCK_BIN/ss" "$MOCK_BIN/netstat"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
  STAGE2_HEALTH_FILE="$STAGE2_HEALTH_FILE" \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  KMSG="$KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  PROC_NET_TCP="$P8400_TCP_EMPTY" \
  PROC_NET_TCP6="$P8400_TCP_V6" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
wait_for_lines "$STATE_DIR/chroot.log" 6 || true
assert_eq "stage2 IPv6 /proc/net/tcp6 probe exits 0" "0" "$S2_RC"
assert_eq "stage2 IPv6 /proc/net/tcp6 probe writes status=HEALTHY" "HEALTHY" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
teardown_case

# 15c. Stage 2 succeeds via tab-separated netstat output
setup_stage2_case "stage2_probe_tab_netstat"
cat > "$MOCK_BIN/ss" <<'EOF'
#!/bin/sh
exit 1
EOF
cat > "$MOCK_BIN/netstat" <<'EOF'
#!/bin/sh
printf 'tcp\t0\t0\t0.0.0.0:8400\t0.0.0.0:*\tLISTEN\n'
exit 0
EOF
chmod 755 "$MOCK_BIN/ss" "$MOCK_BIN/netstat"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
  STAGE2_HEALTH_FILE="$STAGE2_HEALTH_FILE" \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  KMSG="$KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  PROC_NET_TCP="$P8400_NO_FILE" \
  PROC_NET_TCP6="$P8400_NO_FILE" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
wait_for_lines "$STATE_DIR/chroot.log" 6 || true
assert_eq "stage2 tab-separated netstat probe exits 0" "0" "$S2_RC"
assert_eq "stage2 tab-separated netstat probe writes status=HEALTHY" "HEALTHY" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
teardown_case

# 15d. Stage 2 succeeds via ss fallback when netstat is absent
setup_stage2_case "stage2_probe_ss_fallback"
rm -f "$MOCK_BIN/netstat"
cat > "$MOCK_BIN/ss" <<'EOF'
#!/bin/sh
printf 'LISTEN 0 128 0.0.0.0:8400 0.0.0.0:*\n'
exit 0
EOF
chmod 755 "$MOCK_BIN/ss"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
  STAGE2_HEALTH_FILE="$STAGE2_HEALTH_FILE" \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  KMSG="$KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  PROC_NET_TCP="$P8400_NO_FILE" \
  PROC_NET_TCP6="$P8400_NO_FILE" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
wait_for_lines "$STATE_DIR/chroot.log" 6 || true
assert_eq "stage2 ss fallback exits 0 when netstat is absent" "0" "$S2_RC"
assert_eq "stage2 ss fallback writes status=HEALTHY" "HEALTHY" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
teardown_case

# 15e. Stage 2 rejects non-LISTEN /proc states and :84000 port prefix
setup_stage2_case "stage2_probe_reject_non_listen_and_prefix"
cat > "$MOCK_BIN/ss" <<'EOF'
#!/bin/sh
printf 'LISTEN 0 128 0.0.0.0:84000 0.0.0.0:*\n'
exit 0
EOF
cat > "$MOCK_BIN/netstat" <<'EOF'
#!/bin/sh
printf 'tcp\t0\t0\t0.0.0.0:84000\t0.0.0.0:*\tLISTEN\n'
exit 0
EOF
chmod 755 "$MOCK_BIN/ss" "$MOCK_BIN/netstat"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
  STAGE2_HEALTH_FILE="$STAGE2_HEALTH_FILE" \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  KMSG="$KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  PROC_NET_TCP="$P8400_TCP_NON_LISTEN" \
  PROC_NET_TCP6="$P8400_NO_FILE" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2 non-LISTEN + :84000 prefix exits 1" "1" "$S2_RC"
assert_eq "stage2 non-LISTEN + :84000 prefix writes status=DEGRADED" "DEGRADED" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
assert_eq "stage2 non-LISTEN + :84000 prefix invokes chroot 0 times" "0" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"
assert_not_contains "stage2 non-LISTEN + :84000 emits no missing-backend warning" "no port 8400 probe backend" "$S2_OUT"
teardown_case

# 15f. Stage 2 logs exactly one diagnostic warning when no probe backend works
setup_stage2_case "stage2_probe_missing_backend_warning"
cat > "$MOCK_BIN/ss" <<'EOF'
#!/bin/sh
exit 1
EOF
cat > "$MOCK_BIN/netstat" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$MOCK_BIN/ss" "$MOCK_BIN/netstat"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=2 \
  STAGE2_WAIT_MAX_ATTEMPTS=2 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_RETRY_BACKOFF_INITIAL=3 \
  STAGE2_RETRY_BACKOFF_MAX=5 \
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
  STAGE2_HEALTH_FILE="$STAGE2_HEALTH_FILE" \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  KMSG="$KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  PROC_NET_TCP="$P8400_NO_FILE" \
  PROC_NET_TCP6="$P8400_NO_FILE" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
WARN_COUNT=$(printf '%s\n' "$S2_OUT" | grep -c 'no port 8400 probe backend' || true)
assert_eq "stage2 missing probe backends exits 1" "1" "$S2_RC"
assert_eq "stage2 missing probe backends emits exactly 1 warning across wait sequence" "1" "$WARN_COUNT"
assert_eq "stage2 missing probe backends writes phase=stage2_wait_8400" "stage2_wait_8400" "$(get_health_field "$STAGE2_HEALTH_FILE" phase)"
assert_eq "stage2 missing probe backends writes status=DEGRADED" "DEGRADED" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
assert_eq "stage2 missing probe backends invokes chroot 0 times" "0" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"
teardown_case

# ==============================================================================
# 16. 99-deck.sh: post-launch between-tick daemon crash loops & recovery
# ==============================================================================
# 16a. Post-launch deck_supervisor.py crash loop backs off and reaches HUNG
setup_case "watchdog_post_launch_crash_loop"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF

cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
case "\$*" in
  *deck_supervisor.py*) : > "$STATE_DIR/wd_up" ;;
  *"sshd -p 2222"*) : > "$STATE_DIR/sshd_up" ;;
esac
exit 0
EOF
chmod 755 "$MOCK_BIN/chroot"

cat > "$MOCK_BIN/pgrep" <<EOF
#!/bin/sh
case "\$*" in
  *deck_supervisor.py*) [ -f "$STATE_DIR/wd_up" ] && exit 0 || exit 1 ;;
  *"sshd -p 2222"*) [ -f "$STATE_DIR/sshd_up" ] && exit 0 || exit 1 ;;
esac
exit 1
EOF
chmod 755 "$MOCK_BIN/pgrep"

# Simulate deck_supervisor.py dying between every loop tick after surviving launch
cat > "$MOCK_BIN/sleep" <<EOF
#!/bin/sh
printf '%s\n' "\$1" >> "$STATE_DIR/sleep.log"
rm -f "$STATE_DIR/wd_up"
exit 0
EOF
chmod 755 "$MOCK_BIN/sleep"

LOOP_INTERVAL=2
BOOT_BACKOFF_MAX=10
BOOT_DEGRADED_THRESHOLD=2
BOOT_HUNG_THRESHOLD=4
BOOT_DAEMON_VERIFY_DELAY=0
BOOT_MAX_LOOPS=6

main_loop 2>/dev/null

SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "post-launch deck_supervisor.py crash loop backs off after healthy tick 1 (2 2 4 8 10 10)" "2 2 4 8 10 10" "$SLEEP_SEQ"
assert_eq "post-launch deck_supervisor.py crash loop phase is stage1_watchdog" "stage1_watchdog" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "post-launch deck_supervisor.py crash loop reaches HUNG" "HUNG" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "post-launch deck_supervisor.py crash loop records consecutive_failures=5" "5" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
assert_contains "post-launch deck_supervisor.py crash loop records between-tick crash reason" "deck_supervisor.py crashed between ticks" "$(get_health_field "$BOOT_HEALTH_FILE" last_error)"
KMSG_CONTENT=$(cat "$KMSG")
assert_contains "post-launch deck_supervisor.py crash loop logs initial STARTING->HEALTHY" "STARTING->HEALTHY" "$KMSG_CONTENT"
assert_contains "post-launch deck_supervisor.py crash loop logs HEALTHY->RETRYING" "HEALTHY->RETRYING" "$KMSG_CONTENT"
assert_contains "post-launch deck_supervisor.py crash loop logs RETRYING->DEGRADED" "RETRYING->DEGRADED" "$KMSG_CONTENT"
assert_contains "post-launch deck_supervisor.py crash loop logs DEGRADED->HUNG" "DEGRADED->HUNG" "$KMSG_CONTENT"
teardown_case

# 16b. Post-launch sshd crash loop (already running on tick 1) backs off and reaches DEGRADED
setup_case "sshd_post_launch_crash_loop"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF

: > "$STATE_DIR/wd_up"
: > "$STATE_DIR/sshd_up"

cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
case "\$*" in
  *deck_supervisor.py*) : > "$STATE_DIR/wd_up" ;;
  *"sshd -p 2222"*) : > "$STATE_DIR/sshd_up" ;;
esac
exit 0
EOF
chmod 755 "$MOCK_BIN/chroot"

cat > "$MOCK_BIN/pgrep" <<EOF
#!/bin/sh
case "\$*" in
  *deck_supervisor.py*) [ -f "$STATE_DIR/wd_up" ] && exit 0 || exit 1 ;;
  *"sshd -p 2222"*) [ -f "$STATE_DIR/sshd_up" ] && exit 0 || exit 1 ;;
esac
exit 1
EOF
chmod 755 "$MOCK_BIN/pgrep"

# Simulate sshd dying between every loop tick while deck_supervisor.py stays alive
cat > "$MOCK_BIN/sleep" <<EOF
#!/bin/sh
printf '%s\n' "\$1" >> "$STATE_DIR/sleep.log"
rm -f "$STATE_DIR/sshd_up"
exit 0
EOF
chmod 755 "$MOCK_BIN/sleep"

LOOP_INTERVAL=2
BOOT_BACKOFF_MAX=8
BOOT_DEGRADED_THRESHOLD=2
BOOT_HUNG_THRESHOLD=4
BOOT_DAEMON_VERIFY_DELAY=0
BOOT_MAX_LOOPS=4

main_loop 2>/dev/null

SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "post-launch sshd crash loop backs off after pre-running tick 1 (2 2 4 8)" "2 2 4 8" "$SLEEP_SEQ"
assert_eq "post-launch sshd crash loop phase is stage1_sshd" "stage1_sshd" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "post-launch sshd crash loop reaches DEGRADED" "DEGRADED" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "post-launch sshd crash loop records consecutive_failures=3" "3" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
assert_contains "post-launch sshd crash loop records between-tick crash reason" "sshd crashed between ticks" "$(get_health_field "$BOOT_HEALTH_FILE" last_error)"
teardown_case

# 16c. Combined deck_supervisor.py and sshd post-launch crash loop
setup_case "combined_post_launch_crash_loop"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF

cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
case "\$*" in
  *deck_supervisor.py*) : > "$STATE_DIR/wd_up" ;;
  *"sshd -p 2222"*) : > "$STATE_DIR/sshd_up" ;;
esac
exit 0
EOF
chmod 755 "$MOCK_BIN/chroot"

cat > "$MOCK_BIN/pgrep" <<EOF
#!/bin/sh
case "\$*" in
  *deck_supervisor.py*) [ -f "$STATE_DIR/wd_up" ] && exit 0 || exit 1 ;;
  *"sshd -p 2222"*) [ -f "$STATE_DIR/sshd_up" ] && exit 0 || exit 1 ;;
esac
exit 1
EOF
chmod 755 "$MOCK_BIN/pgrep"

cat > "$MOCK_BIN/sleep" <<EOF
#!/bin/sh
printf '%s\n' "\$1" >> "$STATE_DIR/sleep.log"
rm -f "$STATE_DIR/wd_up" "$STATE_DIR/sshd_up"
exit 0
EOF
chmod 755 "$MOCK_BIN/sleep"

LOOP_INTERVAL=2
BOOT_BACKOFF_MAX=8
BOOT_DEGRADED_THRESHOLD=2
BOOT_HUNG_THRESHOLD=3
BOOT_DAEMON_VERIFY_DELAY=0
BOOT_MAX_LOOPS=4

main_loop 2>/dev/null

SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "combined post-launch crash loop backs off after healthy tick 1 (2 2 4 8)" "2 2 4 8" "$SLEEP_SEQ"
assert_eq "combined post-launch crash loop phase is stage1_daemons" "stage1_daemons" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "combined post-launch crash loop reaches HUNG" "HUNG" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "combined post-launch crash loop records consecutive_failures=3" "3" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
COMBINED_ERR=$(get_health_field "$BOOT_HEALTH_FILE" last_error)
assert_contains "combined post-launch crash loop last_error includes deck_supervisor.py" "deck_supervisor.py crashed between ticks" "$COMBINED_ERR"
assert_contains "combined post-launch crash loop last_error includes sshd" "sshd crashed between ticks" "$COMBINED_ERR"
teardown_case

# 16d. Recovery to HEALTHY after one stable tick following post-launch crashes
setup_case "post_launch_crash_recovery"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF

cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
case "\$*" in
  *deck_supervisor.py*) : > "$STATE_DIR/wd_up" ;;
  *"sshd -p 2222"*) : > "$STATE_DIR/sshd_up" ;;
esac
exit 0
EOF
chmod 755 "$MOCK_BIN/chroot"

cat > "$MOCK_BIN/pgrep" <<EOF
#!/bin/sh
case "\$*" in
  *deck_supervisor.py*) [ -f "$STATE_DIR/wd_up" ] && exit 0 || exit 1 ;;
  *"sshd -p 2222"*) [ -f "$STATE_DIR/sshd_up" ] && exit 0 || exit 1 ;;
esac
exit 1
EOF
chmod 755 "$MOCK_BIN/pgrep"

# Kill deck_supervisor.py after ticks 1 and 2, then keep it alive for tick 4 recovery
cat > "$MOCK_BIN/sleep" <<EOF
#!/bin/sh
printf '%s\n' "\$1" >> "$STATE_DIR/sleep.log"
_n=0
[ -f "$STATE_DIR/sleep_count" ] && _n=\$(cat "$STATE_DIR/sleep_count")
_n=\$((_n + 1))
printf '%s' "\$_n" > "$STATE_DIR/sleep_count"
if [ "\$_n" -le 2 ]; then
  rm -f "$STATE_DIR/wd_up"
fi
exit 0
EOF
chmod 755 "$MOCK_BIN/sleep"

LOOP_INTERVAL=2
BOOT_BACKOFF_MAX=10
BOOT_DEGRADED_THRESHOLD=2
BOOT_HUNG_THRESHOLD=5
BOOT_DAEMON_VERIFY_DELAY=0
BOOT_MAX_LOOPS=4

main_loop 2>/dev/null

SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "post-launch crash recovery resets sleep interval after stable tick (2 2 4 2)" "2 2 4 2" "$SLEEP_SEQ"
assert_eq "post-launch crash recovery sets phase to stage1_supervise" "stage1_supervise" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "post-launch crash recovery sets status to HEALTHY" "HEALTHY" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "post-launch crash recovery resets consecutive_failures to 0" "0" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
assert_eq "post-launch crash recovery resets last_error to none" "none" "$(get_health_field "$BOOT_HEALTH_FILE" last_error)"
KMSG_CONTENT=$(cat "$KMSG")
assert_contains "post-launch crash recovery logs RETRYING->DEGRADED before recovery" "RETRYING->DEGRADED" "$KMSG_CONTENT"
assert_contains "post-launch crash recovery logs DEGRADED->HEALTHY on stable tick" "DEGRADED->HEALTHY" "$KMSG_CONTENT"
teardown_case

# ==============================================================================
# 17. Host-supervised restart_chroot.req handling and trust enforcement
# ==============================================================================
# 17a. Trusted restart_chroot.req consumes request, repairs mounts via prep(),
#      stops daemons by exact match, relaunches them in the same tick, and keeps
#      boot health HEALTHY with zero crash errors.
setup_case "restart_chroot_trusted"
: > "$STATE_DIR/pkill.log"
: > "$STATE_DIR/mount.log"

cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$_tgt" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
case "\$*" in
  *deck_supervisor.py*) : > "$STATE_DIR/wd_up"; : > "$STATE_DIR/server_up" ;;
  *"sshd -p 2222"*) : > "$STATE_DIR/sshd_up" ;;
esac
exit 0
EOF
chmod 755 "$MOCK_BIN/chroot"

cat > "$MOCK_BIN/pgrep" <<EOF
#!/bin/sh
case "\$*" in
  *deck_supervisor.py*) [ -f "$STATE_DIR/wd_up" ] && exit 0 || exit 1 ;;
  *"sshd -p 2222"*) [ -f "$STATE_DIR/sshd_up" ] && exit 0 || exit 1 ;;
esac
exit 1
EOF
chmod 755 "$MOCK_BIN/pgrep"

cat > "$MOCK_BIN/pkill" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/pkill.log"
case "\$*" in
  *"/usr/bin/python3 -u /root/deck/deck_supervisor.py"*) rm -f "$STATE_DIR/wd_up" ;;
  *"/usr/bin/python3 -u /root/deck/deck_server.py"*) rm -f "$STATE_DIR/server_up" ;;
  *"sshd -p 2222"*) rm -f "$STATE_DIR/sshd_up" ;;
esac
exit 0
EOF
chmod 755 "$MOCK_BIN/pkill"

# After tick 1 (healthy), break $CH/proc mount and queue a trusted restart_chroot.req
cat > "$MOCK_BIN/sleep" <<EOF
#!/bin/sh
printf '%s\n' "\$1" >> "$STATE_DIR/sleep.log"
_n=0
[ -f "$STATE_DIR/sleep_count" ] && _n=\$(cat "$STATE_DIR/sleep_count")
_n=\$((_n + 1))
printf '%s' "\$_n" > "$STATE_DIR/sleep_count"
if [ "\$_n" -eq 1 ]; then
  grep -v " $CH/proc " "$PROC_MOUNTS" > "$PROC_MOUNTS.tmp" || true
  mv "$PROC_MOUNTS.tmp" "$PROC_MOUNTS"
  printf '1700000000.000\n' > "$DECK_DIR/restart_chroot.req"
  chmod 600 "$DECK_DIR/restart_chroot.req"
fi
exit 0
EOF
chmod 755 "$MOCK_BIN/sleep"

LOOP_INTERVAL=2
BOOT_BACKOFF_MAX=10
BOOT_DEGRADED_THRESHOLD=2
BOOT_HUNG_THRESHOLD=4
BOOT_DAEMON_VERIFY_DELAY=0
BOOT_MAX_LOOPS=3

main_loop 2>/dev/null

if [ ! -e "$DECK_DIR/restart_chroot.req" ] && [ ! -L "$DECK_DIR/restart_chroot.req" ]; then
  pass "trusted restart_chroot.req is deleted before relaunch"
else
  fail "trusted restart_chroot.req is deleted before relaunch" "request file still exists"
fi

PKILL_LOG=$(cat "$STATE_DIR/pkill.log")
assert_contains "trusted restart_chroot stops deck_supervisor.py by exact command" "-f /usr/bin/python3 -u /root/deck/deck_supervisor.py" "$PKILL_LOG"
assert_contains "trusted restart_chroot stops deck_server.py by exact command" "-f /usr/bin/python3 -u /root/deck/deck_server.py" "$PKILL_LOG"
assert_contains "trusted restart_chroot stops sshd -p 2222 by exact command" "-f sshd -p 2222" "$PKILL_LOG"
assert_contains "Stage 1 evicts hq_ftm before launching deck_supervisor.py" "-f hq_ftm" "$PKILL_LOG"
PKILL_DAEMON_LINES=$(grep -v -- '^-f hq_ftm$' "$STATE_DIR/pkill.log" | wc -l | tr -d ' ')
assert_eq "trusted restart_chroot invokes daemon teardown pkill exactly once per daemon (3 total)" "3" "$PKILL_DAEMON_LINES"

PROC_MOUNT_CALLS=$(grep -c "^$CH/proc$" "$STATE_DIR/mount.log" || true)
assert_eq "trusted restart_chroot runs prep() and repairs missing /proc mount" "2" "$PROC_MOUNT_CALLS"

WD_LAUNCHES=$(grep -c "deck_supervisor.py" "$STATE_DIR/chroot.log" || true)
SSHD_LAUNCHES=$(grep -c "sshd -p 2222" "$STATE_DIR/chroot.log" || true)
assert_eq "trusted restart_chroot relaunches deck_supervisor.py in same tick (2 total)" "2" "$WD_LAUNCHES"
assert_eq "trusted restart_chroot relaunches sshd -p 2222 in same tick (2 total)" "2" "$SSHD_LAUNCHES"

SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "trusted restart_chroot keeps steady sleep interval without backoff (2 2 2)" "2 2 2" "$SLEEP_SEQ"
assert_eq "trusted restart_chroot keeps health status HEALTHY" "HEALTHY" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "trusted restart_chroot keeps consecutive_failures=0" "0" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
assert_eq "trusted restart_chroot keeps last_error=none" "none" "$(get_health_field "$BOOT_HEALTH_FILE" last_error)"
KMSG_CONTENT=$(cat "$KMSG")
assert_contains "trusted restart_chroot logs restart event" "restart_chroot requested" "$KMSG_CONTENT"
assert_not_contains "trusted restart_chroot does not report between-tick crash" "crashed between ticks" "$KMSG_CONTENT"
teardown_case

# 17b. Symlinked restart_chroot.req is refused without stopping daemons
setup_case "restart_chroot_symlink_refused"
: > "$STATE_DIR/pkill.log"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF

cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
case "\$*" in
  *deck_supervisor.py*) : > "$STATE_DIR/wd_up" ;;
  *"sshd -p 2222"*) : > "$STATE_DIR/sshd_up" ;;
esac
exit 0
EOF
chmod 755 "$MOCK_BIN/chroot"

cat > "$MOCK_BIN/pgrep" <<EOF
#!/bin/sh
case "\$*" in
  *deck_supervisor.py*) [ -f "$STATE_DIR/wd_up" ] && exit 0 || exit 1 ;;
  *"sshd -p 2222"*) [ -f "$STATE_DIR/sshd_up" ] && exit 0 || exit 1 ;;
esac
exit 1
EOF
chmod 755 "$MOCK_BIN/pgrep"

cat > "$MOCK_BIN/pkill" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/pkill.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/pkill"

printf 'target\n' > "$STATE_DIR/target.req"
chmod 600 "$STATE_DIR/target.req"
ln -s "$STATE_DIR/target.req" "$DECK_DIR/restart_chroot.req"

LOOP_INTERVAL=2
BOOT_DAEMON_VERIFY_DELAY=0
BOOT_MAX_LOOPS=2

main_loop 2>/dev/null

PKILL_DAEMON_LINES=$(grep -v -- '^-f hq_ftm$' "$STATE_DIR/pkill.log" | wc -l | tr -d ' ')
assert_eq "symlinked restart_chroot.req invokes daemon teardown pkill 0 times" "0" "$PKILL_DAEMON_LINES"
WD_LAUNCHES=$(grep -c "deck_supervisor.py" "$STATE_DIR/chroot.log" || true)
SSHD_LAUNCHES=$(grep -c "sshd -p 2222" "$STATE_DIR/chroot.log" || true)
assert_eq "symlinked restart_chroot.req leaves deck_supervisor.py untouched (1 initial launch)" "1" "$WD_LAUNCHES"
assert_eq "symlinked restart_chroot.req leaves sshd untouched (1 initial launch)" "1" "$SSHD_LAUNCHES"
KMSG_CONTENT=$(cat "$KMSG")
assert_contains "symlinked restart_chroot.req logs trust refusal" "REFUSED restart_chroot request:" "$KMSG_CONTENT"
assert_contains "symlinked restart_chroot.req refusal mentions symlink" "symlink" "$KMSG_CONTENT"
assert_eq "symlinked restart_chroot.req leaves health HEALTHY" "HEALTHY" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
teardown_case

# 17c. Group/world-writable restart_chroot.req is refused without stopping daemons
setup_case "restart_chroot_writable_refused"
: > "$STATE_DIR/pkill.log"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF

cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
case "\$*" in
  *deck_supervisor.py*) : > "$STATE_DIR/wd_up" ;;
  *"sshd -p 2222"*) : > "$STATE_DIR/sshd_up" ;;
esac
exit 0
EOF
chmod 755 "$MOCK_BIN/chroot"

cat > "$MOCK_BIN/pgrep" <<EOF
#!/bin/sh
case "\$*" in
  *deck_supervisor.py*) [ -f "$STATE_DIR/wd_up" ] && exit 0 || exit 1 ;;
  *"sshd -p 2222"*) [ -f "$STATE_DIR/sshd_up" ] && exit 0 || exit 1 ;;
esac
exit 1
EOF
chmod 755 "$MOCK_BIN/pgrep"

cat > "$MOCK_BIN/pkill" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/pkill.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/pkill"

printf '1700000000.000\n' > "$DECK_DIR/restart_chroot.req"
chmod 666 "$DECK_DIR/restart_chroot.req"

LOOP_INTERVAL=2
BOOT_DAEMON_VERIFY_DELAY=0
BOOT_MAX_LOOPS=2

main_loop 2>/dev/null

PKILL_DAEMON_LINES=$(grep -v -- '^-f hq_ftm$' "$STATE_DIR/pkill.log" | wc -l | tr -d ' ')
assert_eq "world-writable restart_chroot.req invokes daemon teardown pkill 0 times" "0" "$PKILL_DAEMON_LINES"
KMSG_CONTENT=$(cat "$KMSG")
assert_contains "world-writable restart_chroot.req logs trust refusal" "REFUSED restart_chroot request:" "$KMSG_CONTENT"
assert_contains "world-writable restart_chroot.req refusal mentions unsafe mode" "unsafe mode" "$KMSG_CONTENT"
assert_eq "world-writable restart_chroot.req leaves health HEALTHY" "HEALTHY" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
teardown_case

# 17d. Non-root-owned restart_chroot.req is refused without stopping daemons
setup_case "restart_chroot_nonroot_refused"
: > "$STATE_DIR/pkill.log"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF

cat > "$MOCK_BIN/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  if [ "\$3" = "$DECK_DIR/restart_chroot.req" ]; then
    printf '1000\n'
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
chmod 755 "$MOCK_BIN/stat"

cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
case "\$*" in
  *deck_supervisor.py*) : > "$STATE_DIR/wd_up" ;;
  *"sshd -p 2222"*) : > "$STATE_DIR/sshd_up" ;;
esac
exit 0
EOF
chmod 755 "$MOCK_BIN/chroot"

cat > "$MOCK_BIN/pgrep" <<EOF
#!/bin/sh
case "\$*" in
  *deck_supervisor.py*) [ -f "$STATE_DIR/wd_up" ] && exit 0 || exit 1 ;;
  *"sshd -p 2222"*) [ -f "$STATE_DIR/sshd_up" ] && exit 0 || exit 1 ;;
esac
exit 1
EOF
chmod 755 "$MOCK_BIN/pgrep"

cat > "$MOCK_BIN/pkill" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/pkill.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/pkill"

printf '1700000000.000\n' > "$DECK_DIR/restart_chroot.req"
chmod 600 "$DECK_DIR/restart_chroot.req"

LOOP_INTERVAL=2
BOOT_DAEMON_VERIFY_DELAY=0
BOOT_MAX_LOOPS=2

main_loop 2>/dev/null

PKILL_DAEMON_LINES=$(grep -v -- '^-f hq_ftm$' "$STATE_DIR/pkill.log" | wc -l | tr -d ' ')
assert_eq "non-root restart_chroot.req invokes daemon teardown pkill 0 times" "0" "$PKILL_DAEMON_LINES"
KMSG_CONTENT=$(cat "$KMSG")
assert_contains "non-root restart_chroot.req logs trust refusal" "REFUSED restart_chroot request:" "$KMSG_CONTENT"
assert_contains "non-root restart_chroot.req refusal mentions expected 0" "expected 0" "$KMSG_CONTENT"
assert_eq "non-root restart_chroot.req leaves health HEALTHY" "HEALTHY" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
teardown_case

# ==============================================================================
# 18. 99-deck.sh host-side singleton lock (permissions, contention, symlinks)
# ==============================================================================
# 18a. Acquiring lock creates 0700 dir and 0600 lockfile; second instance exits 0 without running loop
setup_case "stage1_singleton_lock_contention"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF

S1_LOCK_DIR="$EDGE_CORE_DIR/run"
S1_LOCK_FILE="$S1_LOCK_DIR/99-deck.lock"
mkdir -p "$S1_LOCK_DIR"
chmod 700 "$S1_LOCK_DIR"
: > "$S1_LOCK_FILE"
chmod 600 "$S1_LOCK_FILE"

# Hold exclusive flock on S1_LOCK_FILE in a background helper process
S1_HOLDER_READY="$STATE_DIR/holder_ready"
S1_HOLDER_STOP="$STATE_DIR/holder_stop"
python3 - "$S1_LOCK_FILE" "$S1_HOLDER_READY" "$S1_HOLDER_STOP" <<'PY' &
import fcntl, os, sys, time
lock_path, ready_path, stop_path = sys.argv[1], sys.argv[2], sys.argv[3]
fd = os.open(lock_path, os.O_RDWR)
fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
with open(ready_path, "w") as fh:
    fh.write("ready\n")
deadline = time.time() + 10.0
while time.time() < deadline and not os.path.exists(stop_path):
    time.sleep(0.05)
os.close(fd)
PY
S1_HOLDER_PID=$!
_wait_i=0
while [ ! -f "$S1_HOLDER_READY" ] && [ "$_wait_i" -lt 40 ]; do
  /bin/sleep 0.05
  _wait_i=$((_wait_i + 1))
done

BOOT_LOCK_FILE="$S1_LOCK_FILE"
BOOT_MAX_LOOPS=1
main_loop 2>/dev/null
S1_CONTEND_RC=$?
: > "$S1_HOLDER_STOP"
wait "$S1_HOLDER_PID" 2>/dev/null || true

assert_eq "contended 99-deck.sh main_loop exits 0" "0" "$S1_CONTEND_RC"
assert_eq "contended 99-deck.sh does not invoke chroot" "0" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"
assert_contains "contended 99-deck.sh logs duplicate instance message" "another 99-deck.sh instance holds" "$(cat "$KMSG")"

# Once released, acquiring lock creates/keeps 0700 dir and 0600 file and runs normally
rm -rf "$S1_LOCK_DIR"
BOOT_LOCK_FILE="$S1_LOCK_FILE"
BOOT_MAX_LOOPS=1
main_loop 2>/dev/null
S1_OK_RC=$?
assert_eq "uncontended 99-deck.sh main_loop exits 0" "0" "$S1_OK_RC"
assert_eq "99-deck.sh creates lock dir with mode 700" "700" "$("$REAL_STAT" -c '%a' "$S1_LOCK_DIR")"
assert_eq "99-deck.sh creates lockfile with mode 600" "600" "$("$REAL_STAT" -c '%a' "$S1_LOCK_FILE")"
teardown_case

# 18b. Symlinked lockfile and symlinked lock dir are refused without clobbering canary
setup_case "stage1_singleton_lock_symlink_refused"
S1_CANARY="$STATE_DIR/lock_canary.txt"
printf 'CANARY-DO-NOT-CLOBBER\n' > "$S1_CANARY"
mkdir -p "$EDGE_CORE_DIR/run"
chmod 700 "$EDGE_CORE_DIR/run"
ln -s "$S1_CANARY" "$EDGE_CORE_DIR/run/99-deck.lock"

BOOT_LOCK_FILE="$EDGE_CORE_DIR/run/99-deck.lock"
BOOT_MAX_LOOPS=1
main_loop 2>/dev/null
S1_SYM_RC=$?
assert_eq "symlinked 99-deck.lock fails closed with rc=1" "1" "$S1_SYM_RC"
assert_eq "symlinked 99-deck.lock leaves canary untouched" "CANARY-DO-NOT-CLOBBER" "$(cat "$S1_CANARY")"
assert_eq "symlinked 99-deck.lock does not invoke chroot" "0" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"

rm -rf "$EDGE_CORE_DIR/run"
mkdir -p "$STATE_DIR/real_run"
ln -s "$STATE_DIR/real_run" "$EDGE_CORE_DIR/run"
BOOT_LOCK_FILE="$EDGE_CORE_DIR/run/99-deck.lock"
main_loop 2>/dev/null
S1_SYMDIR_RC=$?
assert_eq "symlinked 99-deck lock dir fails closed with rc=1" "1" "$S1_SYMDIR_RC"
assert_eq "symlinked 99-deck lock dir does not invoke chroot" "0" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"
teardown_case

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
