#!/bin/sh
# POSIX shell unit tests for boot/99-deck.sh and boot/stage2-service.sh mount helpers.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/boot_mounts_test.XXXXXX") || {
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

# --- Source boot/99-deck.sh helpers without starting main_loop ---
DECK_BOOT_LIB_ONLY=1
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"

# ==============================================================================
# 1. is_mounted() exact field-2 matching
# ==============================================================================
MOUNTS_FIXTURE="$TMPDIR_ROOT/mounts_exact"
cat > "$MOUNTS_FIXTURE" <<'EOF'
proc /data/local/linux/proc proc rw,relatime 0 0
/dev/block/dm-0 /tmp/backup_linux/data/misc/wifi/sockets/old ext4 rw 0 0
/data/local/linux/dev /other/mountpoint none rw 0 0
tmpfs /data/local/linux/dev/pts_decoy tmpfs rw 0 0
EOF
printf 'devpts /data/local/linux/dev/pts devpts rw 0 0' >> "$MOUNTS_FIXTURE"

if is_mounted "/data/local/linux/proc" "$MOUNTS_FIXTURE"; then
  pass "is_mounted matches exact field 2 (/proc)"
else
  fail "is_mounted matches exact field 2 (/proc)" "returned non-zero"
fi

if is_mounted "/data/local/linux/dev/pts" "$MOUNTS_FIXTURE"; then
  pass "is_mounted matches exact field 2 on EOF line without trailing newline"
else
  fail "is_mounted matches exact field 2 on EOF line without trailing newline" "returned non-zero"
fi

if is_mounted "/data/local/linux/data/misc/wifi/sockets" "$MOUNTS_FIXTURE"; then
  fail "is_mounted rejects decoy wifi sockets path" "matched decoy path"
else
  pass "is_mounted rejects decoy wifi sockets path"
fi

if is_mounted "/data/local/linux/dev" "$MOUNTS_FIXTURE"; then
  fail "is_mounted rejects field-1 match and suffix decoy" "matched non-field-2 or decoy"
else
  pass "is_mounted rejects field-1 match and suffix decoy"
fi

if is_mounted "/data/local/linux/proc" "$TMPDIR_ROOT/does_not_exist"; then
  fail "is_mounted returns non-zero for missing mounts file" "returned 0"
else
  pass "is_mounted returns non-zero for missing mounts file"
fi

# ==============================================================================
# Helper to set up isolated mock environment for prep() / main_loop() tests
# ==============================================================================
ORIG_PATH="$PATH"

setup_case() {
  _sc_name="$1"
  CASE_DIR="$TMPDIR_ROOT/$_sc_name"
  MOCK_BIN="$CASE_DIR/mock_bin"
  STATE_DIR="$CASE_DIR/state"
  CH="$CASE_DIR/chroot"
  DECK_DIR="$CH/root/deck"
  LOG_DIR="$DECK_DIR/logs"
  HOST_LOG="$LOG_DIR/deck.log"
  PROC_MOUNTS="$CASE_DIR/proc_mounts"
  MOUNT_MAX_ATTEMPTS=4
  MOUNT_INITIAL_DELAY=1
  OPT_MOUNT_MAX_ATTEMPTS=1
  OPT_MOUNT_COOLDOWN=300
  OPT_MOUNT_NOW_OVERRIDE=""
  OPT_MOUNT_SYSTEM_SRC="$CASE_DIR/missing_system"
  OPT_MOUNT_APEX_RUNTIME_SRC="$CASE_DIR/missing_apex_runtime"
  WIFISCAN_PKG="com.local.wifiscan"
  WIFISCAN_APP_DIR="$CASE_DIR/missing_wifiscan_app"
  WIFISCAN_SRC=""
  ANDROID_PACKAGES_LIST="$CASE_DIR/missing_packages.list"
  reset_optional_mount_cooldowns
  LOOP_INTERVAL=1
  BOOT_MAX_LOOPS=1
  TRUST_ERR=""
  MOUNT_ERR=""

  mkdir -p "$MOCK_BIN" "$STATE_DIR" "$LOG_DIR"
  chmod 755 "$CH" "$CH/root"
  chmod 700 "$DECK_DIR" "$LOG_DIR"
  printf '#!/usr/bin/env python3\nprint("supervisor")\n' > "$DECK_DIR/deck_supervisor.py"
  chmod 700 "$DECK_DIR/deck_supervisor.py"
  : > "$PROC_MOUNTS"
  : > "$HOST_LOG"
  chmod 600 "$HOST_LOG"
  : > "$STATE_DIR/sleep.log"
  : > "$STATE_DIR/mount.log"
  : > "$STATE_DIR/chroot.log"

  # Mock stat returning uid 0 and safe mode so verify_trusted_* passes as non-root
  cat > "$MOCK_BIN/stat" <<'EOF'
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
  chmod 755 "$MOCK_BIN/stat"

  # Mock sleep recording every delay
  cat > "$MOCK_BIN/sleep" <<EOF
#!/bin/sh
printf '%s\n' "\$1" >> "$STATE_DIR/sleep.log"
exit 0
EOF
  chmod 755 "$MOCK_BIN/sleep"

  # Mock chroot recording invocations
  cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
exit 0
EOF
  chmod 755 "$MOCK_BIN/chroot"

  # Mock pgrep returning 1 (nothing running)
  cat > "$MOCK_BIN/pgrep" <<'EOF'
#!/bin/sh
exit 1
EOF
  chmod 755 "$MOCK_BIN/pgrep"

  PATH="$MOCK_BIN:$ORIG_PATH"
}

teardown_case() {
  PATH="$ORIG_PATH"
}

# ==============================================================================
# 2. Transient mount failure recovers on attempt 3 with exponential backoff + logs
# ==============================================================================
setup_case "transient_recovery"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
# Target is the last argument
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
if [ "\$_tgt" = "$CH/proc" ]; then
  _c=0
  [ -f "$STATE_DIR/proc_tries" ] && _c=\$(cat "$STATE_DIR/proc_tries")
  _c=\$((_c + 1))
  printf '%s' "\$_c" > "$STATE_DIR/proc_tries"
  if [ "\$_c" -le 2 ]; then
    printf 'proc busy attempt %s\n' "\$_c" >&2
    exit 32
  fi
fi
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() recovers when /proc fails twice and succeeds on attempt 3"
else
  fail "prep() recovers when /proc fails twice and succeeds on attempt 3" "returned non-zero: $MOUNT_ERR"
fi

SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "transient failure uses exponential backoff delays (1 2)" "1 2" "$SLEEP_SEQ"
LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "failed attempt 1 stderr logged" "proc busy attempt 1" "$LOG_CONTENT"
assert_contains "failed attempt 2 stderr logged" "proc busy attempt 2" "$LOG_CONTENT"
assert_contains "failed attempt exit code logged" "rc=32" "$LOG_CONTENT"
teardown_case

# ==============================================================================
# 3. Required mount failure returns non-zero even if wifi/sockets succeeds
# ==============================================================================
for _req_rel in proc dev dev/pts; do
  _safe_name=$(printf '%s' "$_req_rel" | tr '/' '_')
  setup_case "fail_req_${_safe_name}"
  cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
if [ "\$_tgt" = "$CH/$_req_rel" ]; then
  printf 'fatal mount error on %s\n' "\$_tgt" >&2
  exit 16
fi
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
  chmod 755 "$MOCK_BIN/mount"

  if prep; then
    fail "prep() fails when required mount /$_req_rel fails all attempts" "returned 0"
  else
    pass "prep() fails when required mount /$_req_rel fails all attempts"
  fi

  assert_contains "MOUNT_ERR describes /$_req_rel failure" "$CH/$_req_rel" "$MOUNT_ERR"
  SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
  assert_eq "required failure /$_req_rel uses bounded backoff (1 2 4)" "1 2 4" "$SLEEP_SEQ"
  teardown_case
done

# ==============================================================================
# 4. mount exits 0 but target not present in /proc/mounts -> fails verification
# ==============================================================================
setup_case "phantom_mount_zero"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if mount_with_retry "$CH/proc" required -t proc proc "$CH/proc"; then
  fail "mount_with_retry rejects exit-0 mount absent from /proc/mounts" "returned 0"
else
  pass "mount_with_retry rejects exit-0 mount absent from /proc/mounts"
fi
assert_contains "phantom mount error explains /proc/mounts verification failure" "not found in" "$MOUNT_ERR"
teardown_case

# ==============================================================================
# 5. Mount ordering: $CH/dev/pts created ONLY after /dev bind mount succeeds
# ==============================================================================
setup_case "mount_ordering"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
if [ "\$_tgt" = "$CH/dev" ]; then
  if [ -e "$CH/dev/pts" ]; then
    printf 'pts_existed_before_dev_mount\n' > "$STATE_DIR/order_violation"
  fi
fi
if [ "\$_tgt" = "$CH/dev/pts" ]; then
  if [ ! -d "$CH/dev/pts" ]; then
    printf 'pts_missing_at_devpts_mount\n' > "$STATE_DIR/order_violation"
  fi
fi
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() succeeds with ordered mount sequence"
else
  fail "prep() succeeds with ordered mount sequence" "returned non-zero: $MOUNT_ERR"
fi

if [ -f "$STATE_DIR/order_violation" ]; then
  fail "prep() creates \$CH/dev/pts only after /dev bind mount" "$(cat "$STATE_DIR/order_violation")"
else
  pass "prep() creates \$CH/dev/pts only after /dev bind mount"
fi
teardown_case

# ==============================================================================
# 6. Optional wifi/sockets degradation: prep() returns 0 and logs warning
# ==============================================================================
setup_case "optional_wifi_degraded"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
if [ "\$_tgt" = "$CH/data/misc/wifi/sockets" ]; then
  printf 'ENOENT: /data/misc/wifi/sockets not ready\n' >&2
  exit 2
fi
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() returns 0 when only optional wifi/sockets mount fails"
else
  fail "prep() returns 0 when only optional wifi/sockets mount fails" "returned non-zero: $MOUNT_ERR"
fi

LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "optional failure logs degraded warning" "WARN optional mount degraded" "$LOG_CONTENT"
assert_contains "optional failure logs mount stderr" "not ready" "$LOG_CONTENT"
SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "optional failure retries with bounded backoff (1 2 4)" "1 2 4" "$SLEEP_SEQ"
teardown_case

# ==============================================================================
# 7. Idempotency: repeated prep() skips already-mounted targets (0 mounts, 0 sleeps)
# ==============================================================================
setup_case "idempotent_prep"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
exit 99
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() is idempotent when all mounts are already present"
else
  fail "prep() is idempotent when all mounts are already present" "returned non-zero"
fi

MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
SLEEP_CALLS=$(wc -l < "$STATE_DIR/sleep.log" | tr -d ' ')
assert_eq "idempotent prep() invokes mount 0 times" "0" "$MOUNT_CALLS"
assert_eq "idempotent prep() invokes sleep 0 times" "0" "$SLEEP_CALLS"
teardown_case

# ==============================================================================
# 8. main_loop() launch gating: 0 chroot calls on prep() failure + logs MOUNT_ERR
# ==============================================================================
setup_case "main_loop_gating_fail"
MOUNT_MAX_ATTEMPTS=2
BOOT_MAX_LOOPS=1
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
printf 'device busy\n' >&2
exit 16
EOF
chmod 755 "$MOCK_BIN/mount"

main_loop

CHROOT_CALLS=$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')
assert_eq "main_loop() invokes chroot 0 times when prep() fails" "0" "$CHROOT_CALLS"
LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "main_loop() logs REFUSED prep with mount error" "REFUSED prep: failed to mount $CH/proc" "$LOG_CONTENT"
assert_contains "main_loop() logs REFUSED chroot launch with mount error" "REFUSED chroot launch (prep failed): failed to mount $CH/proc" "$LOG_CONTENT"
assert_not_contains "main_loop() does not log empty REFUSED prep reason" "REFUSED prep: 
" "$LOG_CONTENT"
teardown_case

# ==============================================================================
# 9. main_loop() launches watchdog and sshd once required mounts succeed
# ==============================================================================
setup_case "main_loop_gating_pass"
BOOT_MAX_LOOPS=1
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
if [ "\$_tgt" = "$CH/data/misc/wifi/sockets" ]; then
  printf 'wifi not ready\n' >&2
  exit 2
fi
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

main_loop

CHROOT_LOG_CONTENT=$(cat "$STATE_DIR/chroot.log")
assert_contains "main_loop() launches deck_supervisor.py when required mounts succeed" "deck_supervisor.py" "$CHROOT_LOG_CONTENT"
assert_not_contains "main_loop() does not launch deck_watchdog.sh" "deck_watchdog.sh" "$CHROOT_LOG_CONTENT"
assert_contains "main_loop() launches sshd -p 2222 when required mounts succeed" "sshd -p 2222" "$CHROOT_LOG_CONTENT"
teardown_case

# ==============================================================================
# 10. boot/stage2-service.sh: library-sourced retry + library-absent fallback
# ==============================================================================
# 10a. Library present: rejects decoy, retries transient failure, and succeeds
setup_case "stage2_with_lib_retry"
WIFI_DST="$CH/data/misc/wifi/sockets"
cat > "$PROC_MOUNTS" <<EOF
/dev/block/dm-0 /tmp/backup_linux/data/misc/wifi/sockets/old ext4 rw 0 0
EOF
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
_c=0
[ -f "$STATE_DIR/s2_tries" ] && _c=\$(cat "$STATE_DIR/s2_tries")
_c=\$((_c + 1))
printf '%s' "\$_c" > "$STATE_DIR/s2_tries"
if [ "\$_c" -eq 1 ]; then
  printf 'wifi socket not ready yet\n' >&2
  exit 2
fi
printf 'tmpfs %s tmpfs rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_MOUNT_ONLY=1 \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  MOUNT_MAX_ATTEMPTS=3 \
  MOUNT_INITIAL_DELAY=1 \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2-service.sh (with lib) exits 0 after transient retry" "0" "$S2_RC"
MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
assert_eq "stage2-service.sh (with lib) ignores decoy and retries twice" "2" "$MOUNT_CALLS"
LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "stage2-service.sh (with lib) logs first attempt stderr" "wifi socket not ready yet" "$LOG_CONTENT"
teardown_case

# 10b. Library absent fallback: rejects decoy and logs mount failure (never silent)
setup_case "stage2_fallback_fail"
WIFI_DST="$CH/data/misc/wifi/sockets"
cat > "$PROC_MOUNTS" <<EOF
/dev/block/dm-0 /tmp/backup_linux/data/misc/wifi/sockets/old ext4 rw 0 0
EOF
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
printf 'permission denied on sockets\n' >&2
exit 13
EOF
chmod 755 "$MOCK_BIN/mount"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_MOUNT_ONLY=1 \
  DECK_BOOT_LIB="$CASE_DIR/missing_99_deck.sh" \
  CH="$CH" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2-service.sh (fallback) exits 0 without crashing" "0" "$S2_RC"
assert_contains "stage2-service.sh (fallback) logs exit code on failure" "rc=13" "$S2_OUT"
assert_contains "stage2-service.sh (fallback) logs stderr on failure" "permission denied on sockets" "$S2_OUT"
teardown_case

# 10c. Library absent fallback: skips mount when exact field-2 match is present
setup_case "stage2_fallback_mounted"
WIFI_DST="$CH/data/misc/wifi/sockets"
cat > "$PROC_MOUNTS" <<EOF
tmpfs $WIFI_DST tmpfs rw 0 0
EOF
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
exit 99
EOF
chmod 755 "$MOCK_BIN/mount"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_MOUNT_ONLY=1 \
  DECK_BOOT_LIB="$CASE_DIR/missing_99_deck.sh" \
  CH="$CH" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
assert_eq "stage2-service.sh (fallback) skips mount when already mounted" "0" "$MOUNT_CALLS"
teardown_case

# ==============================================================================
# 11. boot/stage2-service.sh non-STAGE2_MOUNT_ONLY launch gating & PATH tests
# ==============================================================================
REAL_STAT=$(command -v stat)
REAL_SLEEP=$(command -v sleep)

setup_stage2_full_case() {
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

  # Mock stat returning uid 0 while preserving real file mode for permission checks
  cat > "$MOCK_BIN/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%a" ]; then
  exec "$REAL_STAT" -c '%a' "\$3"
fi
exit 1
EOF
  chmod 755 "$MOCK_BIN/stat"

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

  cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
  chmod 755 "$MOCK_BIN/mount"
}

wait_for_lines() {
  _wfl_file="$1"
  _wfl_want="$2"
  _wfl_i=0
  while [ "$_wfl_i" -lt 30 ]; do
    _wfl_cur=$(wc -l < "$_wfl_file" | tr -d ' ')
    if [ "$_wfl_cur" -ge "$_wfl_want" ]; then
      return 0
    fi
    "$REAL_SLEEP" 0.05 2>/dev/null || "$REAL_SLEEP" 1
    _wfl_i=$((_wfl_i + 1))
  done
  return 1
}

# 11a. :8400 timeout fails closed (0 pkill, 0 chroot, non-zero exit)
setup_stage2_full_case "stage2_timeout_fail_closed"
cat > "$MOCK_BIN/netstat" <<'EOF'
#!/bin/sh
printf 'tcp        0      0 0.0.0.0:2222            0.0.0.0:*               LISTEN\n'
exit 0
EOF
chmod 755 "$MOCK_BIN/netstat"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=3 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2 :8400 timeout exits non-zero" "1" "$S2_RC"
assert_contains "stage2 :8400 timeout logs timeout error" "timed out waiting for :8400" "$S2_OUT"
SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "stage2 :8400 timeout honors custom attempt count and interval" "1 1 1" "$SLEEP_SEQ"
PKILL_CALLS=$(wc -l < "$STATE_DIR/pkill.log" | tr -d ' ')
CHROOT_CALLS=$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')
assert_eq "stage2 :8400 timeout invokes pkill 0 times" "0" "$PKILL_CALLS"
assert_eq "stage2 :8400 timeout invokes chroot 0 times" "0" "$CHROOT_CALLS"
teardown_case

# 11b. Unreadable DECK_BOOT_LIB fails closed before pkill/chroot
setup_stage2_full_case "stage2_missing_boot_lib"
S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$CASE_DIR/missing_99_deck.sh" \
  CH="$CH" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2 missing boot lib exits non-zero" "1" "$S2_RC"
assert_contains "stage2 missing boot lib logs unavailable error" "boot library unavailable" "$S2_OUT"
PKILL_CALLS=$(wc -l < "$STATE_DIR/pkill.log" | tr -d ' ')
CHROOT_CALLS=$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')
assert_eq "stage2 missing boot lib invokes pkill 0 times" "0" "$PKILL_CALLS"
assert_eq "stage2 missing boot lib invokes chroot 0 times" "0" "$CHROOT_CALLS"
teardown_case

# 11c. Missing required mounts ($CH/proc, $CH/dev, $CH/dev/pts) fail closed
for _s2_miss in proc dev dev/pts; do
  _s2_safe=$(printf '%s' "$_s2_miss" | tr '/' '_')
  setup_stage2_full_case "stage2_missing_mount_${_s2_safe}"
  : > "$PROC_MOUNTS"
  for _s2_keep in proc dev dev/pts; do
    if [ "$_s2_keep" != "$_s2_miss" ]; then
      printf 'mock %s/%s mock rw 0 0\n' "$CH" "$_s2_keep" >> "$PROC_MOUNTS"
    fi
  done
  printf 'tmpfs %s tmpfs rw 0 0\n' "$WIFI_DST" >> "$PROC_MOUNTS"

  S2_OUT=$(
    STAGE2_NO_EXEC_LOG=1 \
    STAGE2_WAIT_MAX_ATTEMPTS=1 \
    STAGE2_WAIT_INTERVAL=1 \
    STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
    DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
    CH="$CH" \
    DECK_DIR="$DECK_DIR" \
    LOG_DIR="$LOG_DIR" \
    HOST_LOG="$HOST_LOG" \
    PROC_MOUNTS="$PROC_MOUNTS" \
    WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
    WIFI_SOCKETS_DST="$WIFI_DST" \
    sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
  )
  S2_RC=$?
  assert_eq "stage2 missing /$_s2_miss exits non-zero" "1" "$S2_RC"
  assert_contains "stage2 missing /$_s2_miss logs missing mount path" "$CH/$_s2_miss" "$S2_OUT"
  PKILL_CALLS=$(wc -l < "$STATE_DIR/pkill.log" | tr -d ' ')
  CHROOT_CALLS=$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')
  assert_eq "stage2 missing /$_s2_miss invokes pkill 0 times" "0" "$PKILL_CALLS"
  assert_eq "stage2 missing /$_s2_miss invokes chroot 0 times" "0" "$CHROOT_CALLS"
  teardown_case
done

# 11d. Untrusted chroot paths: symlinked $CH and group-writable $CH/root/deck
setup_stage2_full_case "stage2_untrusted_ch_symlink"
CH_SYM="$CASE_DIR/chroot_symlink"
ln -s "$CH" "$CH_SYM"
cat > "$PROC_MOUNTS" <<EOF
proc $CH_SYM/proc proc rw 0 0
tmpfs $CH_SYM/dev tmpfs rw 0 0
devpts $CH_SYM/dev/pts devpts rw 0 0
tmpfs $CH_SYM/data/misc/wifi/sockets tmpfs rw 0 0
EOF

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH_SYM" \
  DECK_DIR="$CH_SYM/root/deck" \
  LOG_DIR="$CH_SYM/root/deck/logs" \
  HOST_LOG="$CH_SYM/root/deck/logs/deck.log" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$CH_SYM/data/misc/wifi/sockets" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2 symlinked \$CH exits non-zero" "1" "$S2_RC"
assert_contains "stage2 symlinked \$CH logs TRUST_ERR" "TRUST_ERR" "$S2_OUT"
assert_contains "stage2 symlinked \$CH mentions symlink" "symlink" "$S2_OUT"
PKILL_CALLS=$(wc -l < "$STATE_DIR/pkill.log" | tr -d ' ')
CHROOT_CALLS=$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')
assert_eq "stage2 symlinked \$CH invokes pkill 0 times" "0" "$PKILL_CALLS"
assert_eq "stage2 symlinked \$CH invokes chroot 0 times" "0" "$CHROOT_CALLS"
teardown_case

setup_stage2_full_case "stage2_untrusted_deck_gw"
chmod 770 "$DECK_DIR"
S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2 group-writable \$CH/root/deck exits non-zero" "1" "$S2_RC"
assert_contains "stage2 group-writable \$CH/root/deck logs TRUST_ERR" "TRUST_ERR" "$S2_OUT"
assert_contains "stage2 group-writable \$CH/root/deck mentions unsafe mode" "group/world-writable" "$S2_OUT"
PKILL_CALLS=$(wc -l < "$STATE_DIR/pkill.log" | tr -d ' ')
CHROOT_CALLS=$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')
assert_eq "stage2 group-writable \$CH/root/deck invokes pkill 0 times" "0" "$PKILL_CALLS"
assert_eq "stage2 group-writable \$CH/root/deck invokes chroot 0 times" "0" "$CHROOT_CALLS"
teardown_case

# 11e. Untrusted individual scripts: symlinked rf_watchdog.py + group-writable launch_keep.sh
setup_stage2_full_case "stage2_untrusted_scripts"
rm -f "$DECK_DIR/rf_watchdog.py"
printf '#!/bin/sh\n' > "$CASE_DIR/decoy.py"
chmod 700 "$CASE_DIR/decoy.py"
ln -s "$CASE_DIR/decoy.py" "$DECK_DIR/rf_watchdog.py"
chmod 770 "$DECK_DIR/launch_keep.sh"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
wait_for_lines "$STATE_DIR/chroot.log" 4 || true
CHROOT_LOG_CONTENT=$(cat "$STATE_DIR/chroot.log")
assert_contains "stage2 logs TRUST_ERR for symlinked rf_watchdog.py" "REFUSED rf_watchdog: TRUST_ERR=" "$S2_OUT"
assert_contains "stage2 logs TRUST_ERR for group-writable launch_keep.sh" "REFUSED launch_keep.sh: TRUST_ERR=" "$S2_OUT"
assert_not_contains "stage2 skips symlinked rf_watchdog.py" "rf_watchdog.py" "$CHROOT_LOG_CONTENT"
assert_not_contains "stage2 skips group-writable launch_keep.sh" "launch_keep.sh" "$CHROOT_LOG_CONTENT"
assert_contains "stage2 still launches trusted lte_watch.py" "lte_watch.py" "$CHROOT_LOG_CONTENT"
assert_not_contains "stage2 does not launch duplicate deck_supervisor.py" "deck_supervisor.py" "$CHROOT_LOG_CONTENT"
teardown_case

# 11f. Healthy Stage 2 setup launches all 6 one-shot daemons (no duplicate supervisor) with Linux PATH and $CH
setup_stage2_full_case "stage2_healthy_path_propagation"
S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
wait_for_lines "$STATE_DIR/chroot.log" 6 || true
CHROOT_CALLS=$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')
CHROOT_LOG_CONTENT=$(cat "$STATE_DIR/chroot.log")
PKILL_LOG_CONTENT=$(cat "$STATE_DIR/pkill.log")
AM_LOG_CONTENT=$(cat "$STATE_DIR/am.log")

assert_eq "stage2 healthy run exits 0" "0" "$S2_RC"
assert_eq "stage2 healthy run launches all 6 chroot commands (no duplicate supervisor)" "6" "$CHROOT_CALLS"
assert_not_contains "stage2 healthy run does not launch duplicate deck_supervisor.py" "deck_supervisor.py" "$CHROOT_LOG_CONTENT"
assert_contains "stage2 healthy run evicts hq_ftm" "-f hq_ftm" "$PKILL_LOG_CONTENT"
assert_contains "stage2 healthy run starts deckkiosk activity" "com.local.deckkiosk/.MainActivity" "$AM_LOG_CONTENT"
assert_not_contains "stage2 healthy run uses \$CH instead of hardcoded /data/local/linux" "/data/local/linux" "$CHROOT_LOG_CONTENT"

for _s2_expected in \
  "/root/deck/lte/lte_watch.py" \
  "/root/deck/rf_collector.py" \
  "/root/deck/rf_watchdog.py" \
  "/root/deck/usb_pull.py" \
  "/root/deck/lte_decode.py" \
  "/root/deck/launch_keep.sh"; do
  _s2_line=$(grep -- "$_s2_expected" "$STATE_DIR/chroot.log" | head -n 1)
  assert_contains "stage2 chroot launches $_s2_expected using \$CH" "$CH /bin/sh -c" "$_s2_line"
  assert_contains "stage2 chroot exports Linux PATH for $_s2_expected" "export PATH=/usr/bin:/bin:/usr/sbin:/sbin;" "$_s2_line"
done

LAUNCH_KEEP_CONTENT=$(cat "$REPO_ROOT/deck/launch_keep.sh")
assert_contains "deck/launch_keep.sh exports Linux PATH" "export PATH=/usr/bin:/bin:/usr/sbin:/sbin" "$LAUNCH_KEEP_CONTENT"
teardown_case

# ==============================================================================
# 12. boot/stage2-service.sh bootstrap, mount-order, and log trust regressions
# ==============================================================================

# 12a. Symlinked DECK_BOOT_LIB is refused before sourcing (0 payload execution)
setup_stage2_full_case "stage2_boot_lib_symlink"
EVIL_PAYLOAD="$CASE_DIR/evil_lib.sh"
EVIL_MARKER="$STATE_DIR/evil_executed"
EVIL_LINK="$CASE_DIR/symlink_99_deck.sh"
S2_KMSG="$STATE_DIR/kmsg"
: > "$S2_KMSG"
cat > "$EVIL_PAYLOAD" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 700 "$EVIL_PAYLOAD"
ln -s "$EVIL_PAYLOAD" "$EVIL_LINK"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$EVIL_LINK" \
  CH="$CH" \
  KMSG="$S2_KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
KMSG_CONTENT=$(cat "$S2_KMSG")
assert_eq "stage2 symlinked DECK_BOOT_LIB exits non-zero" "1" "$S2_RC"
if [ ! -e "$EVIL_MARKER" ]; then
  pass "stage2 symlinked DECK_BOOT_LIB executes 0 payload commands"
else
  fail "stage2 symlinked DECK_BOOT_LIB executes 0 payload commands" "payload marker was created"
fi
assert_contains "stage2 symlinked DECK_BOOT_LIB logs refusal to stdout" "REFUSED boot library" "$S2_OUT"
assert_contains "stage2 symlinked DECK_BOOT_LIB logs symlink reason" "symlink" "$S2_OUT"
assert_contains "stage2 symlinked DECK_BOOT_LIB logs refusal to kmsg" "REFUSED boot library" "$KMSG_CONTENT"
assert_eq "stage2 symlinked DECK_BOOT_LIB invokes pkill 0 times" "0" "$(wc -l < "$STATE_DIR/pkill.log" | tr -d ' ')"
assert_eq "stage2 symlinked DECK_BOOT_LIB invokes chroot 0 times" "0" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"
teardown_case

# 12b. World-writable (0777) and non-root-owned DECK_BOOT_LIB are refused before sourcing
setup_stage2_full_case "stage2_boot_lib_world_writable"
EVIL_PAYLOAD="$CASE_DIR/ww_lib.sh"
EVIL_MARKER="$STATE_DIR/evil_ww_executed"
cat > "$EVIL_PAYLOAD" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 777 "$EVIL_PAYLOAD"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$EVIL_PAYLOAD" \
  CH="$CH" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2 mode-0777 DECK_BOOT_LIB exits non-zero" "1" "$S2_RC"
if [ ! -e "$EVIL_MARKER" ]; then
  pass "stage2 mode-0777 DECK_BOOT_LIB executes 0 payload commands"
else
  fail "stage2 mode-0777 DECK_BOOT_LIB executes 0 payload commands" "payload marker was created"
fi
assert_contains "stage2 mode-0777 DECK_BOOT_LIB logs refusal" "REFUSED boot library" "$S2_OUT"
assert_contains "stage2 mode-0777 DECK_BOOT_LIB mentions group/world-writable" "group/world-writable" "$S2_OUT"
assert_eq "stage2 mode-0777 DECK_BOOT_LIB invokes chroot 0 times" "0" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"
teardown_case

setup_stage2_full_case "stage2_boot_lib_nonroot"
EVIL_PAYLOAD="$CASE_DIR/nonroot_lib.sh"
EVIL_MARKER="$STATE_DIR/evil_nonroot_executed"
cat > "$EVIL_PAYLOAD" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 700 "$EVIL_PAYLOAD"
cat > "$MOCK_BIN/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  if [ "\$3" = "$EVIL_PAYLOAD" ]; then
    printf '1000\n'
  else
    printf '0\n'
  fi
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%a" ]; then
  exec "$REAL_STAT" -c '%a' "\$3"
fi
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$EVIL_PAYLOAD" \
  CH="$CH" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2 non-root DECK_BOOT_LIB exits non-zero" "1" "$S2_RC"
if [ ! -e "$EVIL_MARKER" ]; then
  pass "stage2 non-root DECK_BOOT_LIB executes 0 payload commands"
else
  fail "stage2 non-root DECK_BOOT_LIB executes 0 payload commands" "payload marker was created"
fi
assert_contains "stage2 non-root DECK_BOOT_LIB logs refusal" "REFUSED boot library" "$S2_OUT"
assert_contains "stage2 non-root DECK_BOOT_LIB mentions wrong uid" "owned by uid 1000" "$S2_OUT"
teardown_case

# 12c. Symlinked / world-writable CH prevents WIFI_SOCKETS_DST mkdir and mount
setup_stage2_full_case "stage2_ch_symlink_blocks_wifi_mkdir_normal"
ESCAPE_TARGET="$CASE_DIR/escape_target"
mkdir -p "$ESCAPE_TARGET"
chmod 700 "$ESCAPE_TARGET"
CH_SYM="$CASE_DIR/ch_symlink_escape"
ln -s "$ESCAPE_TARGET" "$CH_SYM"
: > "$PROC_MOUNTS"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH_SYM" \
  DECK_DIR="$CH_SYM/root/deck" \
  LOG_DIR="$CH_SYM/root/deck/logs" \
  HOST_LOG="$CH_SYM/root/deck/logs/deck.log" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$CH_SYM/data/misc/wifi/sockets" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2 normal mode symlinked CH exits non-zero" "1" "$S2_RC"
if [ ! -e "$ESCAPE_TARGET/data/misc/wifi/sockets" ]; then
  pass "stage2 normal mode symlinked CH does not create WIFI_SOCKETS_DST outside chroot"
else
  fail "stage2 normal mode symlinked CH does not create WIFI_SOCKETS_DST outside chroot" "directory was created"
fi
assert_eq "stage2 normal mode symlinked CH invokes mount 0 times" "0" "$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')"
assert_contains "stage2 normal mode symlinked CH logs wifi mount refusal" "REFUSED wifi sockets mount" "$S2_OUT"
teardown_case

setup_stage2_full_case "stage2_ch_symlink_blocks_wifi_mkdir_mount_only"
ESCAPE_TARGET="$CASE_DIR/escape_target"
mkdir -p "$ESCAPE_TARGET"
chmod 700 "$ESCAPE_TARGET"
CH_SYM="$CASE_DIR/ch_symlink_escape"
ln -s "$ESCAPE_TARGET" "$CH_SYM"
: > "$PROC_MOUNTS"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_MOUNT_ONLY=1 \
  DECK_BOOT_LIB="$CASE_DIR/missing_99_deck.sh" \
  CH="$CH_SYM" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$CH_SYM/data/misc/wifi/sockets" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2 STAGE2_MOUNT_ONLY symlinked CH exits non-zero" "1" "$S2_RC"
if [ ! -e "$ESCAPE_TARGET/data/misc/wifi/sockets" ]; then
  pass "stage2 STAGE2_MOUNT_ONLY symlinked CH does not create WIFI_SOCKETS_DST"
else
  fail "stage2 STAGE2_MOUNT_ONLY symlinked CH does not create WIFI_SOCKETS_DST" "directory was created"
fi
assert_eq "stage2 STAGE2_MOUNT_ONLY symlinked CH invokes mount 0 times" "0" "$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')"
assert_contains "stage2 STAGE2_MOUNT_ONLY symlinked CH logs refusal" "REFUSED wifi sockets mount" "$S2_OUT"
teardown_case

setup_stage2_full_case "stage2_ch_ww_blocks_wifi_mkdir_mount_only"
rm -rf "$WIFI_DST"
chmod 777 "$CH"
: > "$PROC_MOUNTS"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_MOUNT_ONLY=1 \
  DECK_BOOT_LIB="$CASE_DIR/missing_99_deck.sh" \
  CH="$CH" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2 STAGE2_MOUNT_ONLY world-writable CH exits non-zero" "1" "$S2_RC"
if [ ! -e "$WIFI_DST" ]; then
  pass "stage2 STAGE2_MOUNT_ONLY world-writable CH does not create WIFI_SOCKETS_DST"
else
  fail "stage2 STAGE2_MOUNT_ONLY world-writable CH does not create WIFI_SOCKETS_DST" "directory was created"
fi
assert_eq "stage2 STAGE2_MOUNT_ONLY world-writable CH invokes mount 0 times" "0" "$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')"
assert_contains "stage2 STAGE2_MOUNT_ONLY world-writable CH mentions unsafe mode" "group/world-writable" "$S2_OUT"
chmod 755 "$CH"
teardown_case

# 12d. Symlinked or world-writable STAGE2_DECK_LOG / DECK_LOG_DIR skips rotation and writes
setup_stage2_full_case "stage2_untrusted_deck_log_symlink"
DECOY_LOG="$CASE_DIR/decoy_target.txt"
SYM_LOG="$LOG_DIR/symlink_deck.log"
printf 'ORIGINAL_SECRET_CONTENT_LONGER_THAN_LIMIT\n' > "$DECOY_LOG"
chmod 600 "$DECOY_LOG"
ln -s "$DECOY_LOG" "$SYM_LOG"
cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
printf 'DAEMON_WRITE_MARKER:%s\n' "\$*"
exit 0
EOF
chmod 755 "$MOCK_BIN/chroot"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  LOG_MAX_BYTES=10 \
  LOG_MAX_BACKUPS=3 \
  DECK_LOG_DIR="$LOG_DIR" \
  STAGE2_DECK_LOG="$SYM_LOG" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
wait_for_lines "$STATE_DIR/chroot.log" 7 || true
DECOY_AFTER=$(cat "$DECOY_LOG")
assert_eq "stage2 symlinked STAGE2_DECK_LOG leaves decoy target untouched" "ORIGINAL_SECRET_CONTENT_LONGER_THAN_LIMIT" "$DECOY_AFTER"
if [ ! -e "${SYM_LOG}.1" ]; then
  pass "stage2 symlinked STAGE2_DECK_LOG does not rotate"
else
  fail "stage2 symlinked STAGE2_DECK_LOG does not rotate" "backup .1 was created"
fi
assert_not_contains "stage2 symlinked STAGE2_DECK_LOG receives no daemon output" "DAEMON_WRITE_MARKER" "$DECOY_AFTER"
assert_contains "stage2 symlinked STAGE2_DECK_LOG logs untrusted warning" "deck log untrusted" "$S2_OUT"
assert_contains "stage2 symlinked STAGE2_DECK_LOG mentions symlink" "symlink" "$S2_OUT"
teardown_case

setup_stage2_full_case "stage2_untrusted_deck_log_world_writable"
WW_LOG="$LOG_DIR/ww_deck.log"
printf 'ORIGINAL_WW_CONTENT_LONGER_THAN_LIMIT\n' > "$WW_LOG"
chmod 666 "$WW_LOG"
cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
printf 'DAEMON_WRITE_MARKER:%s\n' "\$*"
exit 0
EOF
chmod 755 "$MOCK_BIN/chroot"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  LOG_MAX_BYTES=10 \
  LOG_MAX_BACKUPS=3 \
  DECK_LOG_DIR="$LOG_DIR" \
  STAGE2_DECK_LOG="$WW_LOG" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
wait_for_lines "$STATE_DIR/chroot.log" 7 || true
WW_AFTER=$(cat "$WW_LOG")
assert_eq "stage2 world-writable STAGE2_DECK_LOG leaves file untouched" "ORIGINAL_WW_CONTENT_LONGER_THAN_LIMIT" "$WW_AFTER"
if [ ! -e "${WW_LOG}.1" ]; then
  pass "stage2 world-writable STAGE2_DECK_LOG does not rotate"
else
  fail "stage2 world-writable STAGE2_DECK_LOG does not rotate" "backup .1 was created"
fi
assert_not_contains "stage2 world-writable STAGE2_DECK_LOG receives no daemon output" "DAEMON_WRITE_MARKER" "$WW_AFTER"
assert_contains "stage2 world-writable STAGE2_DECK_LOG logs untrusted warning" "deck log untrusted" "$S2_OUT"
assert_contains "stage2 world-writable STAGE2_DECK_LOG mentions group/world-writable" "group/world-writable" "$S2_OUT"
teardown_case

setup_stage2_full_case "stage2_untrusted_deck_log_dir_world_writable"
WW_LOG_DIR="$CASE_DIR/ww_logs"
mkdir -p "$WW_LOG_DIR"
chmod 777 "$WW_LOG_DIR"
DIR_LOG="$WW_LOG_DIR/deck.log"
printf 'ORIGINAL_DIR_CONTENT_LONGER_THAN_LIMIT\n' > "$DIR_LOG"
chmod 600 "$DIR_LOG"
cat > "$MOCK_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chroot.log"
printf 'DAEMON_WRITE_MARKER:%s\n' "\$*"
exit 0
EOF
chmod 755 "$MOCK_BIN/chroot"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  LOG_MAX_BYTES=10 \
  LOG_MAX_BACKUPS=3 \
  DECK_LOG_DIR="$WW_LOG_DIR" \
  STAGE2_DECK_LOG="$DIR_LOG" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
wait_for_lines "$STATE_DIR/chroot.log" 7 || true
DIR_AFTER=$(cat "$DIR_LOG")
assert_eq "stage2 world-writable DECK_LOG_DIR leaves log file untouched" "ORIGINAL_DIR_CONTENT_LONGER_THAN_LIMIT" "$DIR_AFTER"
if [ ! -e "${DIR_LOG}.1" ]; then
  pass "stage2 world-writable DECK_LOG_DIR does not rotate"
else
  fail "stage2 world-writable DECK_LOG_DIR does not rotate" "backup .1 was created"
fi
assert_not_contains "stage2 world-writable DECK_LOG_DIR receives no daemon output" "DAEMON_WRITE_MARKER" "$DIR_AFTER"
assert_contains "stage2 world-writable DECK_LOG_DIR logs untrusted warning" "deck log untrusted" "$S2_OUT"
chmod 700 "$WW_LOG_DIR"
teardown_case

# ==============================================================================
# 12. Shared optional mount helper: missing sources, cooldown, symlinks, dynamic UID
# ==============================================================================

# 12a. Missing optional sources skip mount_with_retry, log once per cooldown, no stalls
setup_case "opt_missing_sources_cooldown"
OPT_MOUNT_COOLDOWN=300
OPT_MOUNT_NOW_OVERRIDE=1000
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
exit 99
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() succeeds when optional sources are missing"
else
  fail "prep() succeeds when optional sources are missing" "returned non-zero"
fi

MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
SLEEP_CALLS=$(wc -l < "$STATE_DIR/sleep.log" | tr -d ' ')
assert_eq "missing optional sources invoke mount 0 times" "0" "$MOUNT_CALLS"
assert_eq "missing optional sources invoke sleep 0 times" "0" "$SLEEP_CALLS"

LOG_AFTER_FIRST=$(cat "$HOST_LOG")
assert_contains "missing /system logs warning" "optional mount skipped (system)" "$LOG_AFTER_FIRST"
assert_contains "missing /apex runtime logs warning" "optional mount skipped (apex_runtime)" "$LOG_AFTER_FIRST"
assert_contains "missing wifiscan logs warning" "optional mount skipped (wifiscan)" "$LOG_AFTER_FIRST"
FIRST_WARN_COUNT=$(grep -c "WARN optional mount skipped" "$HOST_LOG" || true)
assert_eq "first prep() logs 3 missing-source warnings" "3" "$FIRST_WARN_COUNT"

# Subsequent prep() within cooldown window must not re-log or stall
OPT_MOUNT_NOW_OVERRIDE=1100
prep
MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
SLEEP_CALLS=$(wc -l < "$STATE_DIR/sleep.log" | tr -d ' ')
SECOND_WARN_COUNT=$(grep -c "WARN optional mount skipped" "$HOST_LOG" || true)
assert_eq "prep() during cooldown invokes mount 0 times" "0" "$MOUNT_CALLS"
assert_eq "prep() during cooldown invokes sleep 0 times" "0" "$SLEEP_CALLS"
assert_eq "prep() during cooldown does not duplicate warnings" "3" "$SECOND_WARN_COUNT"
teardown_case

# 12b. Optional source appearing after cooldown expiry mounts on subsequent prep()
setup_case "opt_late_source_after_cooldown"
OPT_MOUNT_COOLDOWN=60
OPT_MOUNT_NOW_OVERRIDE=2000
LATE_SYS_SRC="$CASE_DIR/late_system"
OPT_MOUNT_SYSTEM_SRC="$LATE_SYS_SRC"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'bind %s none rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

# Initial prep: source absent -> enters cooldown
prep
MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
assert_eq "initial prep() with absent late source invokes mount 0 times" "0" "$MOUNT_CALLS"

# Source appears, but still inside cooldown -> skipped
mkdir -p "$LATE_SYS_SRC"
OPT_MOUNT_NOW_OVERRIDE=2030
prep
MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
assert_eq "prep() before cooldown expiry skips late-appearing source" "0" "$MOUNT_CALLS"

# After cooldown expires -> mounts successfully
OPT_MOUNT_NOW_OVERRIDE=2060
prep
MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
assert_eq "prep() after cooldown expiry mounts late-appearing source" "1" "$MOUNT_CALLS"
if is_mounted "$CH/system"; then
  pass "late-appearing optional source is mounted after cooldown expiry"
else
  fail "late-appearing optional source is mounted after cooldown expiry" "not in PROC_MOUNTS"
fi
teardown_case

# 12c. Symlinked source or target paths are rejected before mkdir, chown, chmod, or mount
REAL_CHMOD=$(command -v chmod)
setup_case "opt_symlink_rejection"
OPT_MOUNT_COOLDOWN=300
OPT_MOUNT_NOW_OVERRIDE=3000
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF
: > "$STATE_DIR/chown.log"
: > "$STATE_DIR/chmod.log"

cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
exit 99
EOF
"$REAL_CHMOD" 755 "$MOCK_BIN/mount"

cat > "$MOCK_BIN/chown" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chown.log"
exit 0
EOF
"$REAL_CHMOD" 755 "$MOCK_BIN/chown"

cat > "$MOCK_BIN/chmod" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chmod.log"
exit 0
EOF
"$REAL_CHMOD" 755 "$MOCK_BIN/chmod"
hash -r

# Real decoy dirs outside chroot
mkdir -p "$CASE_DIR/real_sys" "$CASE_DIR/real_apex" "$CASE_DIR/outside_target" "$CASE_DIR/real_ws_app/files"

# Case 1: symlinked host source for /system
ln -s "$CASE_DIR/real_sys" "$CASE_DIR/sym_system"
OPT_MOUNT_SYSTEM_SRC="$CASE_DIR/sym_system"

# Case 2: symlinked intermediate target component under $CH for /apex/com.android.runtime
ln -s "$CASE_DIR/outside_target" "$CH/apex"
OPT_MOUNT_APEX_RUNTIME_SRC="$CASE_DIR/real_apex"

# Case 3: symlinked parent in wifiscan app path
ln -s "$CASE_DIR/real_ws_app" "$CASE_DIR/sym_ws_app"
WIFISCAN_APP_DIR="$CASE_DIR/sym_ws_app"
WIFISCAN_SRC=""
printf 'com.local.wifiscan 10234 0 /data/user/0/com.local.wifiscan default\n' > "$CASE_DIR/packages.list"
ANDROID_PACKAGES_LIST="$CASE_DIR/packages.list"

prep

MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
CHOWN_CALLS=$(wc -l < "$STATE_DIR/chown.log" | tr -d ' ')
CHMOD_CALLS=$(wc -l < "$STATE_DIR/chmod.log" | tr -d ' ')
assert_eq "symlinked optional paths invoke mount 0 times" "0" "$MOUNT_CALLS"
assert_eq "symlinked wifiscan path invokes chown 0 times" "0" "$CHOWN_CALLS"
assert_eq "symlinked wifiscan path invokes chmod 0 times" "0" "$CHMOD_CALLS"
if [ ! -e "$CH/system" ]; then
  pass "symlinked /system source does not create target directory"
else
  fail "symlinked /system source does not create target directory" "$CH/system was created"
fi
if [ ! -e "$CASE_DIR/outside_target/com.android.runtime" ]; then
  pass "symlinked \$CH/apex parent blocks mkdir outside chroot"
else
  fail "symlinked \$CH/apex parent blocks mkdir outside chroot" "created directory through symlink"
fi
LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "symlinked /system source logs refusal" "optional mount refused (system)" "$LOG_CONTENT"
assert_contains "symlinked \$CH/apex target logs refusal" "optional mount refused (apex_runtime)" "$LOG_CONTENT"
assert_contains "symlinked wifiscan app path logs refusal" "optional mount refused (wifiscan)" "$LOG_CONTENT"

# Also verify symlinked wifiscan target under $CH rejects before chown/chmod
reset_optional_mount_cooldowns
: > "$HOST_LOG"
mkdir -p "$CASE_DIR/legit_ws_app/files"
WIFISCAN_APP_DIR="$CASE_DIR/legit_ws_app"
WIFISCAN_SRC=""
mkdir -p "$CH/data/adb"
ln -s "$CASE_DIR/outside_target" "$CH/data/adb/edge-core"
prep
MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
CHOWN_CALLS=$(wc -l < "$STATE_DIR/chown.log" | tr -d ' ')
CHMOD_CALLS=$(wc -l < "$STATE_DIR/chmod.log" | tr -d ' ')
assert_eq "symlinked wifiscan target invokes mount 0 times" "0" "$MOUNT_CALLS"
assert_eq "symlinked wifiscan target invokes chown 0 times" "0" "$CHOWN_CALLS"
assert_eq "symlinked wifiscan target invokes chmod 0 times" "0" "$CHMOD_CALLS"
if [ ! -e "$CASE_DIR/outside_target/wifiscan" ]; then
  pass "symlinked wifiscan target blocks mkdir outside chroot"
else
  fail "symlinked wifiscan target blocks mkdir outside chroot" "created directory through symlink"
fi
teardown_case
hash -r

# 12d. mkdir errors on optional mount targets are logged (not silenced)
setup_case "opt_mkdir_error_logged"
OPT_MOUNT_COOLDOWN=300
OPT_MOUNT_NOW_OVERRIDE=4000
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF
mkdir -p "$CASE_DIR/real_sys"
OPT_MOUNT_SYSTEM_SRC="$CASE_DIR/real_sys"
# Place a regular file at $CH/system so mkdir -p fails with File exists
printf 'blocker\n' > "$CH/system"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
exit 99
EOF
"$REAL_CHMOD" 755 "$MOCK_BIN/mount"

prep
MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
assert_eq "mkdir failure on optional target invokes mount 0 times" "0" "$MOUNT_CALLS"
LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "mkdir failure logs degraded warning with target" "failed to create $CH/system" "$LOG_CONTENT"
assert_not_contains "mkdir failure does not report no stderr" "no stderr" "$LOG_CONTENT"
teardown_case

# 12e. Dynamic UID resolution for com.local.wifiscan (get_uid, packages.list, uninstalled)
setup_case "opt_wifiscan_dynamic_uid"
OPT_MOUNT_COOLDOWN=300
OPT_MOUNT_NOW_OVERRIDE=5000
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF
: > "$STATE_DIR/chown.log"
: > "$STATE_DIR/chmod.log"

cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'bind %s none rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
"$REAL_CHMOD" 755 "$MOCK_BIN/mount"

cat > "$MOCK_BIN/chown" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chown.log"
exit 0
EOF
"$REAL_CHMOD" 755 "$MOCK_BIN/chown"

cat > "$MOCK_BIN/chmod" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chmod.log"
exit 0
EOF
"$REAL_CHMOD" 755 "$MOCK_BIN/chmod"
hash -r

# Subcase 1: UID resolved from existing app dir via get_uid (10234)
mkdir -p "$CASE_DIR/app_uid_dir"
WIFISCAN_APP_DIR="$CASE_DIR/app_uid_dir"
WIFISCAN_SRC=""
cat > "$MOCK_BIN/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  if [ "\$3" = "$CASE_DIR/app_uid_dir" ]; then
    printf '10234\n'
    exit 0
  fi
  printf '0\n'
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%a" ]; then
  printf '700\n'
  exit 0
fi
exit 1
EOF
"$REAL_CHMOD" 755 "$MOCK_BIN/stat"

prep
CHOWN_LOG=$(cat "$STATE_DIR/chown.log")
CHMOD_LOG=$(cat "$STATE_DIR/chmod.log")
assert_contains "wifiscan get_uid applies resolved uid 10234:10234" "10234:10234 $CASE_DIR/app_uid_dir/files" "$CHOWN_LOG"
assert_contains "wifiscan get_uid applies mode 755" "755 $CASE_DIR/app_uid_dir/files" "$CHMOD_LOG"
if is_mounted "$CH/data/adb/edge-core/wifiscan"; then
  pass "wifiscan mounts after dynamic get_uid resolution"
else
  fail "wifiscan mounts after dynamic get_uid resolution" "not mounted"
fi

# Subcase 2: UID resolved via packages.list fallback (10456) when stat returns 0
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF
: > "$STATE_DIR/chown.log"
: > "$STATE_DIR/chmod.log"
: > "$STATE_DIR/mount.log"
reset_optional_mount_cooldowns
mkdir -p "$CASE_DIR/app_pkglist_dir"
WIFISCAN_APP_DIR="$CASE_DIR/app_pkglist_dir"
WIFISCAN_SRC=""
cat > "$CASE_DIR/packages.list" <<'EOF'
com.other.app 10111 0 /data/user/0/com.other.app default
com.local.wifiscan 10456 0 /data/user/0/com.local.wifiscan default
EOF
ANDROID_PACKAGES_LIST="$CASE_DIR/packages.list"

prep
CHOWN_LOG=$(cat "$STATE_DIR/chown.log")
CHMOD_LOG=$(cat "$STATE_DIR/chmod.log")
assert_contains "wifiscan packages.list fallback applies uid 10456:10456" "10456:10456 $CASE_DIR/app_pkglist_dir/files" "$CHOWN_LOG"
assert_contains "wifiscan packages.list fallback applies mode 755" "755 $CASE_DIR/app_pkglist_dir/files" "$CHMOD_LOG"
if is_mounted "$CH/data/adb/edge-core/wifiscan"; then
  pass "wifiscan mounts after packages.list UID fallback"
else
  fail "wifiscan mounts after packages.list UID fallback" "not mounted"
fi

# Subcase 3: Uninstalled package (no app dir uid, not in packages.list) -> skips chown/chmod/mount
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF
: > "$STATE_DIR/chown.log"
: > "$STATE_DIR/chmod.log"
: > "$STATE_DIR/mount.log"
reset_optional_mount_cooldowns
WIFISCAN_APP_DIR="$CASE_DIR/uninstalled_app"
WIFISCAN_SRC=""
printf 'com.other.app 10111 0 /data/user/0/com.other.app default\n' > "$CASE_DIR/packages_uninstalled.list"
ANDROID_PACKAGES_LIST="$CASE_DIR/packages_uninstalled.list"

prep
CHOWN_CALLS=$(wc -l < "$STATE_DIR/chown.log" | tr -d ' ')
CHMOD_CALLS=$(wc -l < "$STATE_DIR/chmod.log" | tr -d ' ')
MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
assert_eq "uninstalled wifiscan skips chown" "0" "$CHOWN_CALLS"
assert_eq "uninstalled wifiscan skips chmod" "0" "$CHMOD_CALLS"
assert_eq "uninstalled wifiscan skips mount" "0" "$MOUNT_CALLS"
if [ ! -e "$CASE_DIR/uninstalled_app/files" ]; then
  pass "uninstalled wifiscan does not create files dir"
else
  fail "uninstalled wifiscan does not create files dir" "directory was created"
fi
teardown_case
hash -r

# 12f. Bounded optional retry limit does not stall or mutate MOUNT_MAX_ATTEMPTS
setup_case "opt_bounded_retry_limit"
OPT_MOUNT_MAX_ATTEMPTS=1
OPT_MOUNT_COOLDOWN=300
OPT_MOUNT_NOW_OVERRIDE=6000
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF
mkdir -p "$CASE_DIR/real_sys"
OPT_MOUNT_SYSTEM_SRC="$CASE_DIR/real_sys"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'EPERM bind failed\n' >&2
exit 32
EOF
chmod 755 "$MOCK_BIN/mount"

prep
MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
SLEEP_CALLS=$(wc -l < "$STATE_DIR/sleep.log" | tr -d ' ')
assert_eq "failing present optional source respects OPT_MOUNT_MAX_ATTEMPTS=1" "1" "$MOUNT_CALLS"
assert_eq "failing present optional source invokes sleep 0 times" "0" "$SLEEP_CALLS"
assert_eq "optional_bind_mount preserves global MOUNT_MAX_ATTEMPTS=4" "4" "$MOUNT_MAX_ATTEMPTS"

# Second call inside cooldown does not retry mount
OPT_MOUNT_NOW_OVERRIDE=6020
prep
MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
assert_eq "failed optional mount does not retry during cooldown" "1" "$MOUNT_CALLS"
teardown_case

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
