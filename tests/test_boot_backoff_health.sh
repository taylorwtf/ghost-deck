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
  printf '#!/bin/sh\necho watchdog\n' > "$DECK_DIR/deck_watchdog.sh"
  chmod 700 "$DECK_DIR/deck_watchdog.sh"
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
# 4. 99-deck.sh: immediate deck_watchdog.sh exit detected -> DEGRADED / HUNG
# ==============================================================================
setup_case "watchdog_immediate_exit"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF
# sshd is running, deck_watchdog.sh is NEVER running (exits immediately after launch)
cat > "$MOCK_BIN/pgrep" <<'EOF'
#!/bin/sh
case "$*" in
  *"sshd -p 2222"*) exit 0 ;;
  *deck_watchdog.sh*) exit 1 ;;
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
assert_eq "immediate deck_watchdog.sh exit backs off (2 4 8)" "2 4 8" "$SLEEP_SEQ"
assert_eq "deck_watchdog.sh immediate exit phase is stage1_watchdog" "stage1_watchdog" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "deck_watchdog.sh immediate exit reaches HUNG" "HUNG" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "deck_watchdog.sh immediate exit records consecutive_failures=3" "3" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
assert_contains "deck_watchdog.sh immediate exit records reason" "deck_watchdog.sh exited immediately" "$(get_health_field "$BOOT_HEALTH_FILE" last_error)"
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
# deck_watchdog.sh is running, sshd exits immediately after launch
cat > "$MOCK_BIN/pgrep" <<'EOF'
#!/bin/sh
case "$*" in
  *deck_watchdog.sh*) exit 0 ;;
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
  *deck_watchdog.sh*) : > "$STATE_DIR/wd_up" ;;
  *"sshd -p 2222"*) : > "$STATE_DIR/sshd_up" ;;
esac
exit 0
EOF
chmod 755 "$MOCK_BIN/chroot"

cat > "$MOCK_BIN/pgrep" <<EOF
#!/bin/sh
case "\$*" in
  *deck_watchdog.sh*) [ -f "$STATE_DIR/wd_up" ] && exit 0 || exit 1 ;;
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
assert_eq "stage2 exhaustion health phase is stage2_wait_8400" "stage2_wait_8400" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "stage2 exhaustion health status is DEGRADED" "DEGRADED" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "stage2 exhaustion records consecutive_failures=3" "3" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
assert_contains "stage2 exhaustion records :8400 timeout reason" "timed out waiting for :8400" "$(get_health_field "$BOOT_HEALTH_FILE" last_error)"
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
wait_for_lines "$STATE_DIR/chroot.log" 7 || true

assert_eq "stage2 recovers on outer cycle 2 and exits 0" "0" "$S2_RC"
SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "stage2 recovery slept cycle 1 attempts + backoff (1 1 5)" "1 1 5" "$SLEEP_SEQ"
assert_eq "stage2 recovery writes phase=stage2_complete" "stage2_complete" "$(get_health_field "$BOOT_HEALTH_FILE" phase)"
assert_eq "stage2 recovery writes status=HEALTHY" "HEALTHY" "$(get_health_field "$BOOT_HEALTH_FILE" status)"
assert_eq "stage2 recovery resets consecutive_failures=0" "0" "$(get_health_field "$BOOT_HEALTH_FILE" consecutive_failures)"
teardown_case

# ==============================================================================
# 9. stage2-service.sh: pgrep -f deck_supervisor.py skips already-running instance
# ==============================================================================
setup_stage2_case "stage2_supervisor_pgrep_guard"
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
assert_contains "stage2 logs deck_supervisor already up" "deck_supervisor already up" "$S2_OUT"
assert_not_contains "stage2 skips launching duplicate deck_supervisor.py" "deck_supervisor.py" "$CHROOT_LOG_CONTENT"
assert_eq "stage2 launches only the 6 missing chroot commands" "6" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"
assert_contains "stage2 still launches missing lte_watch.py" "lte_watch.py" "$CHROOT_LOG_CONTENT"
assert_contains "stage2 still launches missing rf_collector.py" "rf_collector.py" "$CHROOT_LOG_CONTENT"
assert_contains "stage2 still launches missing launch_keep.sh" "launch_keep.sh" "$CHROOT_LOG_CONTENT"
teardown_case

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
