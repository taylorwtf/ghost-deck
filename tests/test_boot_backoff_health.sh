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

# Source boot/99-deck.sh library helpers
DECK_BOOT_LIB_ONLY=1
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"

# ==============================================================================
# 1. write_boot_health() atomic write, format, sync, and trust enforcement
# ==============================================================================
BH_DIR="$TMPDIR_ROOT/bh_trust/edge-core"
BOOT_HEALTH_FILE="$BH_DIR/boot-health.state"
KMSG_PATH="$TMPDIR_ROOT/bh_trust/kmsg"
mkdir -p "$TMPDIR_ROOT/bh_trust"
: > "$KMSG_PATH"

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
  KMSG_PATH="$CASE_DIR/kmsg"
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
  : > "$KMSG_PATH"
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
TRANS_COUNT=$(grep -c '\[BOOT\] health ' "$KMSG_PATH" || true)
assert_eq "chroot failure emits only 3 state transition log lines across 6 cycles" "3" "$TRANS_COUNT"
REFUSED_COUNT=$(grep -c '\[BOOT\] REFUSED chroot:' "$KMSG_PATH" || true)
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
HEALTHY_LOGS=$(grep -c 'DEGRADED->HEALTHY' "$KMSG_PATH" || true)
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
  KMSG_PATH="$KMSG_PATH" \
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
  KMSG_PATH="$KMSG_PATH" \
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
  KMSG_PATH="$KMSG_PATH" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
wait_for_lines "$STATE_DIR/chroot.log" 6 || true
CHROOT_LOG_CONTENT=$(cat "$STATE_DIR/chroot.log")

assert_eq "stage2 with running deck_supervisor.py exits 0" "0" "$S2_RC"
assert_not_contains "stage2 skips launching duplicate deck_supervisor.py" "deck_supervisor.py" "$CHROOT_LOG_CONTENT"
assert_eq "stage2 launches only the 6 missing chroot commands" "6" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"
assert_contains "stage2 still launches missing lte_watch.py" "lte_watch.py" "$CHROOT_LOG_CONTENT"
assert_contains "stage2 still launches missing rf_collector.py" "rf_collector.py" "$CHROOT_LOG_CONTENT"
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
  KMSG_PATH="$KMSG_PATH" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
wait_for_lines "$STATE_DIR/chroot.log" 6 || true

assert_eq "Stage 2 completion exits 0" "0" "$S2_RC"
assert_eq "Stage 2 completion writes HEALTHY to stage2-health.state" "HEALTHY" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
assert_eq "Stage 2 completion leaves boot-health.state status HUNG" "HUNG" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "Stage 2 completion leaves boot-health.state phase stage1_chroot" "stage1_chroot" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "Stage 2 completion leaves boot-health.state consecutive_failures=6" "6" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
teardown_case

# ==============================================================================
# 11. stage2-service.sh: refused daemon launches report DEGRADED
# ==============================================================================
# 11a. Single refused daemon (rf_watchdog)
setup_stage2_case "stage2_refuse_single_daemon"
rm -f "$DECK_DIR/rf_watchdog.py"
printf '#!/bin/sh\n' > "$CASE_DIR/decoy.py"
ln -s "$CASE_DIR/decoy.py" "$DECK_DIR/rf_watchdog.py"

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
  KMSG_PATH="$KMSG_PATH" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
wait_for_lines "$STATE_DIR/chroot.log" 5 || true

assert_eq "single refused daemon writes phase=stage2_daemons" "stage2_daemons" "$(get_health_field "$STAGE2_HEALTH_FILE" phase)"
assert_eq "single refused daemon writes status=DEGRADED" "DEGRADED" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
assert_eq "single refused daemon records consecutive_failures=1" "1" "$(get_health_field "$STAGE2_HEALTH_FILE" consecutive_failures)"
assert_contains "single refused daemon records rf_watchdog in last_error" "rf_watchdog" "$(get_health_field "$STAGE2_HEALTH_FILE" last_error)"
teardown_case

# 11b. All 6 Stage 2 launches refused
setup_stage2_case "stage2_refuse_all_daemons"
chmod 777 \
  "$DECK_DIR/lte/lte_watch.py" \
  "$DECK_DIR/rf_collector.py" \
  "$DECK_DIR/rf_watchdog.py" \
  "$DECK_DIR/usb_pull.py" \
  "$DECK_DIR/lte_decode.py" \
  "$DECK_DIR/launch_keep.sh"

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
  KMSG_PATH="$KMSG_PATH" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)

S2_ALL_ERR=$(get_health_field "$STAGE2_HEALTH_FILE" last_error)
assert_eq "all refused daemons writes phase=stage2_daemons" "stage2_daemons" "$(get_health_field "$STAGE2_HEALTH_FILE" phase)"
assert_eq "all refused daemons writes status=DEGRADED" "DEGRADED" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
assert_eq "all refused daemons records consecutive_failures=6" "6" "$(get_health_field "$STAGE2_HEALTH_FILE" consecutive_failures)"
for _t in lte_watch rf_collector rf_watchdog usb_pull lte_decode launch_keep.sh; do
  assert_contains "all refused daemons last_error includes $_t" "$_t" "$S2_ALL_ERR"
done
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
  KMSG_PATH="$KMSG_PATH" \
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
    KMSG_PATH="$KMSG_PATH" \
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
# 14. stage2-service.sh: STAGE2_LOG directory, FIFO, symlink, and untrusted file
# ==============================================================================
# 14a. STAGE2_LOG is a directory -> no exit 2, warns to kmsg/stderr, writes health
setup_stage2_case "stage2_log_is_dir"
BAD_LOG_DIR="$EDGE_CORE_DIR/stage2-boot.log"
mkdir -p "$BAD_LOG_DIR"
chmod 700 "$BAD_LOG_DIR"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=0 \
  STAGE2_LOG="$BAD_LOG_DIR" \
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
S2_RC=$?
wait_for_lines "$STATE_DIR/chroot.log" 6 || true
KMSG_CONTENT=$(cat "$KMSG")

assert_eq "stage2 with directory STAGE2_LOG does not abort (exits 0)" "0" "$S2_RC"
assert_contains "stage2 with directory STAGE2_LOG warns to kmsg" "WARNING: unable to prepare" "$KMSG_CONTENT"
assert_contains "stage2 with directory STAGE2_LOG warns to stderr/stdout" "WARNING: unable to prepare" "$S2_OUT"
assert_eq "stage2 with directory STAGE2_LOG still writes HEALTHY health state" "HEALTHY" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
teardown_case

# 14b. STAGE2_LOG is a FIFO -> does not hang or exit 2, warns to kmsg, writes health
setup_stage2_case "stage2_log_is_fifo"
BAD_LOG_FIFO="$EDGE_CORE_DIR/stage2-boot.log"
mkfifo "$BAD_LOG_FIFO"
chmod 600 "$BAD_LOG_FIFO"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=0 \
  STAGE2_LOG="$BAD_LOG_FIFO" \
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
S2_RC=$?
wait_for_lines "$STATE_DIR/chroot.log" 6 || true
KMSG_CONTENT=$(cat "$KMSG")

assert_eq "stage2 with FIFO STAGE2_LOG does not hang or abort (exits 0)" "0" "$S2_RC"
assert_contains "stage2 with FIFO STAGE2_LOG warns to kmsg" "WARNING: unable to prepare" "$KMSG_CONTENT"
assert_eq "stage2 with FIFO STAGE2_LOG still writes HEALTHY health state" "HEALTHY" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
teardown_case

# 14c. STAGE2_LOG is a symlink or world-writable file -> untouched, warns to kmsg, continues
setup_stage2_case "stage2_log_is_symlink"
DECOY_S2_LOG="$CASE_DIR/decoy_s2.log"
printf 'UNTOUCHED\n' > "$DECOY_S2_LOG"
chmod 600 "$DECOY_S2_LOG"
SYM_S2_LOG="$EDGE_CORE_DIR/stage2-boot.log"
ln -s "$DECOY_S2_LOG" "$SYM_S2_LOG"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=0 \
  STAGE2_LOG="$SYM_S2_LOG" \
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
S2_RC=$?
wait_for_lines "$STATE_DIR/chroot.log" 6 || true
KMSG_CONTENT=$(cat "$KMSG")

assert_eq "stage2 with symlink STAGE2_LOG exits 0" "0" "$S2_RC"
assert_eq "stage2 with symlink STAGE2_LOG leaves decoy target untouched" "UNTOUCHED" "$(cat "$DECOY_S2_LOG")"
assert_contains "stage2 with symlink STAGE2_LOG warns to kmsg" "WARNING: unable to prepare" "$KMSG_CONTENT"
assert_eq "stage2 with symlink STAGE2_LOG still writes HEALTHY health state" "HEALTHY" "$(get_health_field "$STAGE2_HEALTH_FILE" status)"
teardown_case

setup_stage2_case "stage2_log_world_writable"
WW_S2_LOG="$EDGE_CORE_DIR/stage2-boot.log"
printf 'WW_ORIGINAL\n' > "$WW_S2_LOG"
chmod 666 "$WW_S2_LOG"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=0 \
  STAGE2_LOG="$WW_S2_LOG" \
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
S2_RC=$?
wait_for_lines "$STATE_DIR/chroot.log" 6 || true
KMSG_CONTENT=$(cat "$KMSG")

assert_eq "stage2 with world-writable STAGE2_LOG exits 0" "0" "$S2_RC"
assert_eq "stage2 with world-writable STAGE2_LOG leaves file untouched" "WW_ORIGINAL" "$(cat "$WW_S2_LOG")"
assert_contains "stage2 with world-writable STAGE2_LOG warns to kmsg" "WARNING: unable to prepare" "$KMSG_CONTENT"
teardown_case

# ==============================================================================
# 15. Ancestor symlink & untrusted nearest-parent checks before mkdir -p
# ==============================================================================
ANC_ROOT="$TMPDIR_ROOT/ancestor_guard"
ATTACKER_DIR="$ANC_ROOT/attacker_0777"
mkdir -p "$ATTACKER_DIR"
chmod 777 "$ATTACKER_DIR"
ANC_SYM="$ANC_ROOT/sym_edge"
ln -s "$ATTACKER_DIR" "$ANC_SYM"
ANC_KMSG="$ANC_ROOT/kmsg"
: > "$ANC_KMSG"

# 15a. write_boot_health refuses symlinked ancestor before mkdir -p
KMSG="$ANC_KMSG"
if write_boot_health "stage1_prep" "DEGRADED" 1 "anc sym" "$CURRENT_UID" "$ANC_SYM/nested/boot-health.state"; then
  fail "write_boot_health refuses symlinked ancestor before mkdir -p" "returned 0"
else
  pass "write_boot_health refuses symlinked ancestor before mkdir -p"
fi
assert_contains "write_boot_health symlinked ancestor error mentions symlink" "symlink" "$TRUST_ERR"
if [ ! -e "$ATTACKER_DIR/nested" ]; then
  pass "write_boot_health creates 0 dirs/files inside attacker target via symlinked ancestor"
else
  fail "write_boot_health creates 0 dirs/files inside attacker target via symlinked ancestor" "nested dir created"
fi

# 15b. write_boot_health refuses untrusted 0777 nearest existing parent before mkdir -p
if write_boot_health "stage1_prep" "DEGRADED" 1 "anc mode" "$CURRENT_UID" "$ATTACKER_DIR/direct_nested/boot-health.state"; then
  fail "write_boot_health refuses 0777 nearest existing parent before mkdir -p" "returned 0"
else
  pass "write_boot_health refuses 0777 nearest existing parent before mkdir -p"
fi
if [ ! -e "$ATTACKER_DIR/direct_nested" ]; then
  pass "write_boot_health creates 0 dirs/files inside 0777 nearest parent"
else
  fail "write_boot_health creates 0 dirs/files inside 0777 nearest parent" "direct_nested created"
fi

# 15c. _s2_write_health (standalone fallback) refuses symlinked ancestor & 0777 nearest parent
(
  DECK_STAGE2_LIB_ONLY=1
  KMSG="$ANC_KMSG"
  # shellcheck source=../boot/stage2-service.sh
  . "$REPO_ROOT/boot/stage2-service.sh"
  _s2_lib_loaded=0

  STAGE2_HEALTH_FILE="$ANC_SYM/s2_nested/stage2-health.state"
  if _s2_write_health "stage2_lib" "DEGRADED" 1 "s2 anc sym" "$CURRENT_UID"; then
    exit 21
  fi
  [ ! -e "$ATTACKER_DIR/s2_nested" ] || exit 22

  STAGE2_HEALTH_FILE="$ATTACKER_DIR/s2_direct/stage2-health.state"
  if _s2_write_health "stage2_lib" "DEGRADED" 1 "s2 anc mode" "$CURRENT_UID"; then
    exit 23
  fi
  [ ! -e "$ATTACKER_DIR/s2_direct" ] || exit 24
  exit 0
)
S2_ANC_RC=$?
assert_eq "_s2_write_health refuses symlinked ancestor and 0777 nearest parent without mkdir" "0" "$S2_ANC_RC"
chmod 700 "$ATTACKER_DIR"

# ==============================================================================
# 16. stage2_log prefix preservation & stage2_kmsg_log symlink/dir refusal
# ==============================================================================
LOG_TEST_DIR="$TMPDIR_ROOT/s2_log_prefix"
mkdir -p "$LOG_TEST_DIR"
LT_KMSG="$LOG_TEST_DIR/kmsg"
: > "$LT_KMSG"

LT_STDOUT=$(
  DECK_STAGE2_LIB_ONLY=1
  KMSG="$LT_KMSG"
  # shellcheck source=../boot/stage2-service.sh
  . "$REPO_ROOT/boot/stage2-service.sh"
  stage2_log "hello"
)
LT_KMSG_CONTENT=$(cat "$LT_KMSG")
assert_eq "stage2_log prints caller message once without duplicating [STAGE2]" "hello" "$LT_STDOUT"
assert_eq "stage2_log writes [ghost-deck] [STAGE2] hello to KMSG" "[ghost-deck] [STAGE2] hello" "$LT_KMSG_CONTENT"

# stage2_kmsg_log refuses symlinked KMSG and directory KMSG
LT_SYM_TARGET="$LOG_TEST_DIR/sym_kmsg_target"
LT_SYM_KMSG="$LOG_TEST_DIR/sym_kmsg"
LT_DIR_KMSG="$LOG_TEST_DIR/dir_kmsg"
: > "$LT_SYM_TARGET"
ln -s "$LT_SYM_TARGET" "$LT_SYM_KMSG"
mkdir -p "$LT_DIR_KMSG"

(
  DECK_STAGE2_LIB_ONLY=1
  # shellcheck source=../boot/stage2-service.sh
  . "$REPO_ROOT/boot/stage2-service.sh"
  KMSG="$LT_SYM_KMSG"
  stage2_kmsg_log "should not write through symlink" || exit 31
  [ ! -s "$LT_SYM_TARGET" ] || exit 32
  KMSG="$LT_DIR_KMSG"
  stage2_kmsg_log "should not fail on directory" || exit 33
  exit 0
)
LT_KMSG_RC=$?
assert_eq "stage2_kmsg_log refuses symlink and directory KMSG targets" "0" "$LT_KMSG_RC"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
