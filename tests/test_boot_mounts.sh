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
  LOOP_INTERVAL=1
  BOOT_MAX_LOOPS=1
  TRUST_ERR=""
  MOUNT_ERR=""

  mkdir -p "$MOCK_BIN" "$STATE_DIR" "$LOG_DIR"
  chmod 755 "$CH" "$CH/root"
  chmod 700 "$DECK_DIR" "$LOG_DIR"
  printf '#!/bin/sh\necho watchdog\n' > "$DECK_DIR/deck_watchdog.sh"
  chmod 700 "$DECK_DIR/deck_watchdog.sh"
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
assert_contains "main_loop() launches deck_watchdog.sh when required mounts succeed" "deck_watchdog.sh" "$CHROOT_LOG_CONTENT"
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
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
MOUNT_CALLS=$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')
assert_eq "stage2-service.sh (fallback) skips mount when already mounted" "0" "$MOUNT_CALLS"
teardown_case

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
