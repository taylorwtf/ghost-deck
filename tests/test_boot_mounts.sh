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
  WIFI_SOCKETS_SRC=""
  WIFI_SOCKETS_DST=""
  WIFI_SOCKETS_VENDOR_DST=""
  WIFI_SOCKETS_VENDOR_SRC="/data/vendor/wifi/wpa/sockets"
  WIFI_SOCKETS_LEGACY_SRC="/data/misc/wifi/sockets"
  BATTERY_SYSFS_SRC="/sys/class/power_supply/battery"
  BATTERY_SYSFS_DST=""
  SYSTEM_SRC="/system"
  APEX_RUNTIME_SRC="/apex/com.android.runtime"
  WIFISCAN_PKG_DIR="/data/data/com.local.wifiscan"
  WIFISCAN_SRC=""
  WIFISCAN_DST=""
  unset EDGE_CORE_DIR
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
WIFI_SRC_REAL="$CASE_DIR/host_wifi_sockets"
mkdir -p "$WIFI_SRC_REAL"
WIFI_SOCKETS_SRC="$WIFI_SRC_REAL"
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
WIFI_SOCKETS_VENDOR_SRC="$CASE_DIR/absent_vendor_wifi"
WIFI_SOCKETS_LEGACY_SRC="$CASE_DIR/absent_legacy_wifi"
SYSTEM_SRC="$CASE_DIR/absent_system"
APEX_RUNTIME_SRC="$CASE_DIR/absent_apex"
WIFISCAN_PKG_DIR="$CASE_DIR/absent_wifiscan"
BATTERY_SYSFS_SRC="$CASE_DIR/absent_battery"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
sysfs $CH/sys sysfs rw 0 0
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
  EDGE_CORE_DIR="$CASE_DIR/edge-core"
  WIFI_DST="$CH/data/misc/wifi/sockets"
  mkdir -p "$EDGE_CORE_DIR" "$DECK_DIR/lte" "$WIFI_DST"
  chmod 700 "$EDGE_CORE_DIR" "$DECK_DIR/lte"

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
exec "$REAL_STAT" "\$@"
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
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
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

# 11d. Untrusted chroot paths: symlinked $CH, group-writable $CH/root/deck, and untrusted $CH/root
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

setup_stage2_full_case "stage2_untrusted_root_symlink"
DECOY_ROOT="$CASE_DIR/decoy_root"
mv "$CH/root" "$DECOY_ROOT"
ln -s "$DECOY_ROOT" "$CH/root"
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
assert_eq "stage2 symlinked \$CH/root exits non-zero" "1" "$S2_RC"
assert_contains "stage2 symlinked \$CH/root logs TRUST_ERR" "TRUST_ERR" "$S2_OUT"
assert_contains "stage2 symlinked \$CH/root mentions symlink" "symlink" "$S2_OUT"
PKILL_CALLS=$(wc -l < "$STATE_DIR/pkill.log" | tr -d ' ')
CHROOT_CALLS=$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')
assert_eq "stage2 symlinked \$CH/root invokes pkill 0 times" "0" "$PKILL_CALLS"
assert_eq "stage2 symlinked \$CH/root invokes chroot 0 times" "0" "$CHROOT_CALLS"
teardown_case

setup_stage2_full_case "stage2_untrusted_root_gw"
chmod 770 "$CH/root"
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
assert_eq "stage2 group-writable \$CH/root exits non-zero" "1" "$S2_RC"
assert_contains "stage2 group-writable \$CH/root logs TRUST_ERR" "TRUST_ERR" "$S2_OUT"
assert_contains "stage2 group-writable \$CH/root mentions unsafe mode" "group/world-writable" "$S2_OUT"
PKILL_CALLS=$(wc -l < "$STATE_DIR/pkill.log" | tr -d ' ')
CHROOT_CALLS=$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')
assert_eq "stage2 group-writable \$CH/root invokes pkill 0 times" "0" "$PKILL_CALLS"
assert_eq "stage2 group-writable \$CH/root invokes chroot 0 times" "0" "$CHROOT_CALLS"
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
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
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
assert_contains "stage2 still launches trusted usb_pull.py" "usb_pull.py" "$CHROOT_LOG_CONTENT"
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
  EDGE_CORE_DIR="$EDGE_CORE_DIR" \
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

# 11g. Symlinked rndis_keep.py is refused with DEGRADED health even when launch_keep.sh is trusted
setup_stage2_full_case "stage2_untrusted_rndis_keep_symlink"
rm -f "$DECK_DIR/rndis_keep.py"
printf '#!/usr/bin/env python3\n' > "$CASE_DIR/decoy_rndis_keep.py"
chmod 700 "$CASE_DIR/decoy_rndis_keep.py"
ln -s "$CASE_DIR/decoy_rndis_keep.py" "$DECK_DIR/rndis_keep.py"
S2_EDGE="$CASE_DIR/edge-core"
mkdir -p "$S2_EDGE"
chmod 700 "$S2_EDGE"
S2_HEALTH="$S2_EDGE/stage2-health.state"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$S2_EDGE" \
  STAGE2_HEALTH_FILE="$S2_HEALTH" \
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
wait_for_lines "$STATE_DIR/chroot.log" 5 || true
CHROOT_LOG_CONTENT=$(cat "$STATE_DIR/chroot.log")
HEALTH_CONTENT=$(cat "$S2_HEALTH")
assert_contains "stage2 logs TRUST_ERR for symlinked rndis_keep.py" "REFUSED rndis_keep.py: TRUST_ERR=" "$S2_OUT"
assert_contains "stage2 mentions symlink for rndis_keep.py" "symlink" "$S2_OUT"
assert_not_contains "stage2 skips launch_keep.sh when rndis_keep.py is symlinked" "launch_keep.sh" "$CHROOT_LOG_CONTENT"
assert_contains "stage2 records DEGRADED health for symlinked rndis_keep.py" "status=DEGRADED" "$HEALTH_CONTENT"
assert_contains "stage2 health last_error names rndis_keep.py" "rndis_keep.py" "$HEALTH_CONTENT"
teardown_case

# 11h. World-writable rndis_keep.py is refused with DEGRADED health
setup_stage2_full_case "stage2_untrusted_rndis_keep_writable"
chmod 666 "$DECK_DIR/rndis_keep.py"
S2_EDGE="$CASE_DIR/edge-core"
mkdir -p "$S2_EDGE"
chmod 700 "$S2_EDGE"
S2_HEALTH="$S2_EDGE/stage2-health.state"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$S2_EDGE" \
  STAGE2_HEALTH_FILE="$S2_HEALTH" \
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
wait_for_lines "$STATE_DIR/chroot.log" 5 || true
CHROOT_LOG_CONTENT=$(cat "$STATE_DIR/chroot.log")
HEALTH_CONTENT=$(cat "$S2_HEALTH")
assert_contains "stage2 logs TRUST_ERR for writable rndis_keep.py" "REFUSED rndis_keep.py: TRUST_ERR=" "$S2_OUT"
assert_contains "stage2 mentions group/world-writable for rndis_keep.py" "group/world-writable" "$S2_OUT"
assert_not_contains "stage2 skips launch_keep.sh when rndis_keep.py is writable" "launch_keep.sh" "$CHROOT_LOG_CONTENT"
assert_contains "stage2 records DEGRADED health for writable rndis_keep.py" "status=DEGRADED" "$HEALTH_CONTENT"
assert_contains "stage2 health last_error names rndis_keep.py for writable mode" "rndis_keep.py" "$HEALTH_CONTENT"
teardown_case

# 11i. Symlinked deck.log passes DECK_KEEP_LOG=/dev/null to launch_keep.sh and logs warning
setup_stage2_full_case "stage2_launch_keep_symlink_deck_log"
DECOY_KEEP_LOG="$CASE_DIR/decoy_keep_log.txt"
SYM_KEEP_LOG="$LOG_DIR/deck.log"
printf 'KEEP_CANARY_UNTOUCHED\n' > "$DECOY_KEEP_LOG"
chmod 600 "$DECOY_KEEP_LOG"
rm -f "$SYM_KEEP_LOG"
ln -s "$DECOY_KEEP_LOG" "$SYM_KEEP_LOG"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  DECK_LOG_DIR="$LOG_DIR" \
  STAGE2_DECK_LOG="$SYM_KEEP_LOG" \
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
wait_for_lines "$STATE_DIR/chroot.log" 6 || true
LAUNCH_KEEP_LINE=$(grep -- "/root/deck/launch_keep.sh" "$STATE_DIR/chroot.log" | head -n 1)
assert_contains "stage2 logs untrusted deck log warning for launch_keep.sh" "launching launch_keep.sh without log file" "$S2_OUT"
assert_contains "stage2 passes DECK_KEEP_LOG=/dev/null for symlinked deck.log" "DECK_KEEP_LOG=/dev/null" "$LAUNCH_KEEP_LINE"
assert_eq "stage2 symlinked deck.log leaves decoy target untouched" "KEEP_CANARY_UNTOUCHED" "$(cat "$DECOY_KEEP_LOG")"
teardown_case

# 11j. Missing deck.log and log dir under permissive umask (0000, 0002) are created with 0700/0600 and stay trusted
for _s2_umask in 0000 0002; do
  setup_stage2_full_case "stage2_missing_deck_log_umask_${_s2_umask}"
  rm -rf "$LOG_DIR"
  cat > "$MOCK_BIN/pgrep" <<'EOF'
#!/bin/sh
exit 0
EOF
  chmod 755 "$MOCK_BIN/pgrep"

  S2_OUT=$(
    umask "$_s2_umask"
    STAGE2_NO_EXEC_LOG=1 \
    STAGE2_WAIT_MAX_ATTEMPTS=1 \
    STAGE2_WAIT_INTERVAL=1 \
    DECK_LOG_DIR="$LOG_DIR" \
    STAGE2_DECK_LOG="$LOG_DIR/deck.log" \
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
  wait_for_lines "$STATE_DIR/chroot.log" 1 || true
  LAUNCH_KEEP_LINE=$(grep -- "/root/deck/launch_keep.sh" "$STATE_DIR/chroot.log" | head -n 1)
  LOG_DIR_MODE=$("$REAL_STAT" -c '%a' "$LOG_DIR" 2>/dev/null || printf 'MISSING')
  LOG_FILE_MODE=$("$REAL_STAT" -c '%a' "$LOG_DIR/deck.log" 2>/dev/null || printf 'MISSING')

  assert_eq "stage2 umask $_s2_umask exits 0" "0" "$S2_RC"
  assert_eq "stage2 umask $_s2_umask creates DECK_LOG_DIR with mode 700" "700" "$LOG_DIR_MODE"
  assert_eq "stage2 umask $_s2_umask creates STAGE2_DECK_LOG with mode 600" "600" "$LOG_FILE_MODE"
  if verify_trusted_log "$LOG_DIR/deck.log" 0; then
    pass "stage2 umask $_s2_umask STAGE2_DECK_LOG passes verify_trusted_log"
  else
    fail "stage2 umask $_s2_umask STAGE2_DECK_LOG passes verify_trusted_log" "TRUST_ERR=$TRUST_ERR"
  fi
  assert_contains "stage2 umask $_s2_umask invokes launch_keep.sh" "/root/deck/launch_keep.sh" "$LAUNCH_KEEP_LINE"
  assert_not_contains "stage2 umask $_s2_umask does not pass DECK_KEEP_LOG=/dev/null" "DECK_KEEP_LOG=/dev/null" "$LAUNCH_KEEP_LINE"
  teardown_case
done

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

# 12b2. Bare filename DECK_BOOT_LIB is refused even with safe file in CWD and untrusted 0777 payload on PATH
setup_stage2_full_case "stage2_boot_lib_bare_filename"
SAFE_CWD="$CASE_DIR/safe_cwd"
EVIL_PATH_DIR="$CASE_DIR/evil_path"
mkdir -p "$SAFE_CWD" "$EVIL_PATH_DIR"
chmod 700 "$SAFE_CWD" "$EVIL_PATH_DIR"
CWD_MARKER="$STATE_DIR/cwd_bare_executed"
EVIL_MARKER="$STATE_DIR/evil_path_bare_executed"
S2_KMSG="$STATE_DIR/kmsg"
: > "$S2_KMSG"
cat > "$SAFE_CWD/99-deck.sh" <<EOF
#!/bin/sh
printf 'cwd\n' > "$CWD_MARKER"
EOF
chmod 600 "$SAFE_CWD/99-deck.sh"
cat > "$EVIL_PATH_DIR/99-deck.sh" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 777 "$EVIL_PATH_DIR/99-deck.sh"

S2_OUT=$(
  cd "$SAFE_CWD" && \
  PATH="$EVIL_PATH_DIR:$PATH" \
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="99-deck.sh" \
  CH="$CH" \
  KMSG="$S2_KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
KMSG_CONTENT=$(cat "$S2_KMSG")
assert_eq "stage2 bare DECK_BOOT_LIB exits non-zero" "1" "$S2_RC"
if [ ! -e "$EVIL_MARKER" ] && [ ! -e "$CWD_MARKER" ]; then
  pass "stage2 bare DECK_BOOT_LIB executes 0 payload commands"
else
  fail "stage2 bare DECK_BOOT_LIB executes 0 payload commands" "payload marker was created"
fi
assert_contains "stage2 bare DECK_BOOT_LIB logs refusal to stdout" "REFUSED boot library" "$S2_OUT"
assert_contains "stage2 bare DECK_BOOT_LIB mentions not an absolute path" "not an absolute path" "$S2_OUT"
assert_contains "stage2 bare DECK_BOOT_LIB logs refusal to kmsg" "REFUSED boot library" "$KMSG_CONTENT"
assert_eq "stage2 bare DECK_BOOT_LIB invokes pkill 0 times" "0" "$(wc -l < "$STATE_DIR/pkill.log" | tr -d ' ')"
assert_eq "stage2 bare DECK_BOOT_LIB invokes chroot 0 times" "0" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"
teardown_case

# 12b3. Relative path DECK_BOOT_LIB (./99-deck.sh) is refused
setup_stage2_full_case "stage2_boot_lib_relative_path"
SAFE_CWD="$CASE_DIR/safe_cwd"
EVIL_PATH_DIR="$CASE_DIR/evil_path"
mkdir -p "$SAFE_CWD" "$EVIL_PATH_DIR"
chmod 700 "$SAFE_CWD" "$EVIL_PATH_DIR"
CWD_MARKER="$STATE_DIR/cwd_rel_executed"
EVIL_MARKER="$STATE_DIR/evil_path_rel_executed"
S2_KMSG="$STATE_DIR/kmsg"
: > "$S2_KMSG"
cat > "$SAFE_CWD/99-deck.sh" <<EOF
#!/bin/sh
printf 'cwd\n' > "$CWD_MARKER"
EOF
chmod 600 "$SAFE_CWD/99-deck.sh"
cat > "$EVIL_PATH_DIR/99-deck.sh" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 777 "$EVIL_PATH_DIR/99-deck.sh"

S2_OUT=$(
  cd "$SAFE_CWD" && \
  PATH="$EVIL_PATH_DIR:$PATH" \
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="./99-deck.sh" \
  CH="$CH" \
  KMSG="$S2_KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
KMSG_CONTENT=$(cat "$S2_KMSG")
assert_eq "stage2 relative DECK_BOOT_LIB exits non-zero" "1" "$S2_RC"
if [ ! -e "$EVIL_MARKER" ] && [ ! -e "$CWD_MARKER" ]; then
  pass "stage2 relative DECK_BOOT_LIB executes 0 payload commands"
else
  fail "stage2 relative DECK_BOOT_LIB executes 0 payload commands" "payload marker was created"
fi
assert_contains "stage2 relative DECK_BOOT_LIB logs refusal to stdout" "REFUSED boot library" "$S2_OUT"
assert_contains "stage2 relative DECK_BOOT_LIB mentions not an absolute path" "not an absolute path" "$S2_OUT"
assert_contains "stage2 relative DECK_BOOT_LIB logs refusal to kmsg" "REFUSED boot library" "$KMSG_CONTENT"
assert_eq "stage2 relative DECK_BOOT_LIB invokes pkill 0 times" "0" "$(wc -l < "$STATE_DIR/pkill.log" | tr -d ' ')"
assert_eq "stage2 relative DECK_BOOT_LIB invokes chroot 0 times" "0" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"
teardown_case

# 12b4. Bare filename DECK_BOOT_LIB is still refused and logged when absent from CWD
setup_stage2_full_case "stage2_boot_lib_bare_missing_cwd"
EMPTY_CWD="$CASE_DIR/empty_cwd"
EVIL_PATH_DIR="$CASE_DIR/evil_path"
mkdir -p "$EMPTY_CWD" "$EVIL_PATH_DIR"
chmod 700 "$EMPTY_CWD" "$EVIL_PATH_DIR"
EVIL_MARKER="$STATE_DIR/evil_path_missing_cwd_executed"
S2_KMSG="$STATE_DIR/kmsg"
: > "$S2_KMSG"
cat > "$EVIL_PATH_DIR/99-deck.sh" <<EOF
#!/bin/sh
printf 'pwned\n' > "$EVIL_MARKER"
EOF
chmod 777 "$EVIL_PATH_DIR/99-deck.sh"

S2_OUT=$(
  cd "$EMPTY_CWD" && \
  PATH="$EVIL_PATH_DIR:$PATH" \
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_DECK_LOG="$STATE_DIR/deck.log" \
  DECK_BOOT_LIB="99-deck.sh" \
  CH="$CH" \
  KMSG="$S2_KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
KMSG_CONTENT=$(cat "$S2_KMSG")
assert_eq "stage2 bare DECK_BOOT_LIB missing in CWD exits non-zero" "1" "$S2_RC"
if [ ! -e "$EVIL_MARKER" ]; then
  pass "stage2 bare DECK_BOOT_LIB missing in CWD executes 0 payload commands"
else
  fail "stage2 bare DECK_BOOT_LIB missing in CWD executes 0 payload commands" "payload marker was created"
fi
assert_contains "stage2 bare DECK_BOOT_LIB missing in CWD logs refusal to stdout" "REFUSED boot library" "$S2_OUT"
assert_contains "stage2 bare DECK_BOOT_LIB missing in CWD mentions not an absolute path" "not an absolute path" "$S2_OUT"
assert_contains "stage2 bare DECK_BOOT_LIB missing in CWD logs refusal to kmsg" "REFUSED boot library" "$KMSG_CONTENT"
assert_eq "stage2 bare DECK_BOOT_LIB missing in CWD invokes pkill 0 times" "0" "$(wc -l < "$STATE_DIR/pkill.log" | tr -d ' ')"
assert_eq "stage2 bare DECK_BOOT_LIB missing in CWD invokes chroot 0 times" "0" "$(wc -l < "$STATE_DIR/chroot.log" | tr -d ' ')"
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

# 12e. STAGE2_LOG trust verification (STAGE2_NO_EXEC_LOG=0): mode, parent dir, uid, symlink/non-regular, and trusted creation/rotation
setup_stage2_full_case "stage2_boot_log_world_writable"
S2_EDGE="$CASE_DIR/edge-core"
mkdir -p "$S2_EDGE"
chmod 700 "$S2_EDGE"
S2_BOOT_LOG="$S2_EDGE/stage2-boot.log"
S2_KMSG="$STATE_DIR/kmsg"
: > "$S2_KMSG"
printf 'ORIGINAL_STAGE2_WW_CONTENT_LONGER_THAN_LIMIT\n' > "$S2_BOOT_LOG"
chmod 666 "$S2_BOOT_LOG"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=0 \
  STAGE2_MOUNT_ONLY=1 \
  EDGE_CORE_DIR="$S2_EDGE" \
  STAGE2_LOG="$S2_BOOT_LOG" \
  STAGE2_LOG_MAX_BYTES=10 \
  STAGE2_LOG_MAX_BACKUPS=3 \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  KMSG="$S2_KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
KMSG_CONTENT=$(cat "$S2_KMSG")
BOOT_LOG_AFTER=$(cat "$S2_BOOT_LOG")
assert_eq "stage2 world-writable STAGE2_LOG falls back without crashing" "0" "$S2_RC"
assert_eq "stage2 world-writable STAGE2_LOG leaves file untouched" "ORIGINAL_STAGE2_WW_CONTENT_LONGER_THAN_LIMIT" "$BOOT_LOG_AFTER"
if [ ! -e "${S2_BOOT_LOG}.1" ]; then
  pass "stage2 world-writable STAGE2_LOG does not rotate"
else
  fail "stage2 world-writable STAGE2_LOG does not rotate" "backup .1 was created"
fi
assert_contains "stage2 world-writable STAGE2_LOG logs TRUST_ERR to kmsg" "TRUST_ERR=" "$KMSG_CONTENT"
assert_contains "stage2 world-writable STAGE2_LOG mentions group/world-writable in kmsg" "group/world-writable" "$KMSG_CONTENT"
assert_contains "stage2 world-writable STAGE2_LOG falls back to stderr/stdout" "==== stage2 service" "$S2_OUT"
chmod 600 "$S2_BOOT_LOG"
teardown_case

setup_stage2_full_case "stage2_boot_log_parent_dir_world_writable"
S2_EDGE="$CASE_DIR/edge-core"
mkdir -p "$S2_EDGE"
chmod 700 "$S2_EDGE"
S2_CUSTOM_DIR="$CASE_DIR/ww_stage2_dir"
mkdir -p "$S2_CUSTOM_DIR"
chmod 777 "$S2_CUSTOM_DIR"
S2_BOOT_LOG="$S2_CUSTOM_DIR/custom-stage2.log"
S2_KMSG="$STATE_DIR/kmsg"
: > "$S2_KMSG"
printf 'ORIGINAL_PARENT_WW_CONTENT_LONGER_THAN_LIMIT\n' > "$S2_BOOT_LOG"
chmod 600 "$S2_BOOT_LOG"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=0 \
  STAGE2_MOUNT_ONLY=1 \
  EDGE_CORE_DIR="$S2_EDGE" \
  STAGE2_LOG="$S2_BOOT_LOG" \
  STAGE2_LOG_MAX_BYTES=10 \
  STAGE2_LOG_MAX_BACKUPS=3 \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  KMSG="$S2_KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
KMSG_CONTENT=$(cat "$S2_KMSG")
BOOT_LOG_AFTER=$(cat "$S2_BOOT_LOG")
assert_eq "stage2 world-writable parent dir falls back without crashing" "0" "$S2_RC"
assert_eq "stage2 world-writable parent dir leaves STAGE2_LOG untouched" "ORIGINAL_PARENT_WW_CONTENT_LONGER_THAN_LIMIT" "$BOOT_LOG_AFTER"
if [ ! -e "${S2_BOOT_LOG}.1" ]; then
  pass "stage2 world-writable parent dir does not rotate STAGE2_LOG"
else
  fail "stage2 world-writable parent dir does not rotate STAGE2_LOG" "backup .1 was created"
fi
assert_contains "stage2 world-writable parent dir logs TRUST_ERR to kmsg" "TRUST_ERR=" "$KMSG_CONTENT"
assert_contains "stage2 world-writable parent dir mentions group/world-writable in kmsg" "group/world-writable" "$KMSG_CONTENT"
assert_contains "stage2 world-writable parent dir falls back to stderr/stdout" "==== stage2 service" "$S2_OUT"

# Also verify missing log dir under a world-writable grandparent is not created
S2_MISSING_SUBDIR="$S2_CUSTOM_DIR/new-sub"
: > "$S2_KMSG"
S2_OUT=$(
  STAGE2_NO_EXEC_LOG=0 \
  STAGE2_MOUNT_ONLY=1 \
  EDGE_CORE_DIR="$S2_EDGE" \
  STAGE2_LOG="$S2_MISSING_SUBDIR/stage2-boot.log" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  KMSG="$S2_KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
KMSG_CONTENT=$(cat "$S2_KMSG")
if [ ! -e "$S2_MISSING_SUBDIR" ]; then
  pass "stage2 untrusted parent refuses mkdir for missing STAGE2_LOG dir"
else
  fail "stage2 untrusted parent refuses mkdir for missing STAGE2_LOG dir" "subdir was created"
fi
assert_contains "stage2 untrusted parent logs TRUST_ERR to kmsg" "stage2 log dir parent" "$KMSG_CONTENT"
chmod 700 "$S2_CUSTOM_DIR"
teardown_case

setup_stage2_full_case "stage2_boot_log_nonroot"
S2_EDGE="$CASE_DIR/edge-core"
mkdir -p "$S2_EDGE"
chmod 700 "$S2_EDGE"
S2_BOOT_LOG="$S2_EDGE/stage2-boot.log"
S2_KMSG="$STATE_DIR/kmsg"
: > "$S2_KMSG"
printf 'ORIGINAL_NONROOT_CONTENT_LONGER_THAN_LIMIT\n' > "$S2_BOOT_LOG"
chmod 600 "$S2_BOOT_LOG"
cat > "$MOCK_BIN/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  if [ "\$3" = "$S2_BOOT_LOG" ]; then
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
  STAGE2_NO_EXEC_LOG=0 \
  STAGE2_MOUNT_ONLY=1 \
  EDGE_CORE_DIR="$S2_EDGE" \
  STAGE2_LOG="$S2_BOOT_LOG" \
  STAGE2_LOG_MAX_BYTES=10 \
  STAGE2_LOG_MAX_BACKUPS=3 \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  KMSG="$S2_KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
KMSG_CONTENT=$(cat "$S2_KMSG")
BOOT_LOG_AFTER=$(cat "$S2_BOOT_LOG")
assert_eq "stage2 non-root STAGE2_LOG falls back without crashing" "0" "$S2_RC"
assert_eq "stage2 non-root STAGE2_LOG leaves file untouched" "ORIGINAL_NONROOT_CONTENT_LONGER_THAN_LIMIT" "$BOOT_LOG_AFTER"
if [ ! -e "${S2_BOOT_LOG}.1" ]; then
  pass "stage2 non-root STAGE2_LOG does not rotate"
else
  fail "stage2 non-root STAGE2_LOG does not rotate" "backup .1 was created"
fi
assert_contains "stage2 non-root STAGE2_LOG logs TRUST_ERR to kmsg" "TRUST_ERR=" "$KMSG_CONTENT"
assert_contains "stage2 non-root STAGE2_LOG mentions wrong uid in kmsg" "owned by uid 1000" "$KMSG_CONTENT"
assert_contains "stage2 non-root STAGE2_LOG falls back to stderr/stdout" "==== stage2 service" "$S2_OUT"
teardown_case

setup_stage2_full_case "stage2_boot_log_symlink_and_nonregular"
S2_EDGE="$CASE_DIR/edge-core"
mkdir -p "$S2_EDGE"
chmod 700 "$S2_EDGE"
S2_DECOY="$CASE_DIR/stage2_decoy.log"
S2_SYM_LOG="$S2_EDGE/stage2-symlink.log"
S2_KMSG="$STATE_DIR/kmsg"
: > "$S2_KMSG"
printf 'ORIGINAL_SYMLINK_DECOY_LONGER_THAN_LIMIT\n' > "$S2_DECOY"
chmod 600 "$S2_DECOY"
ln -s "$S2_DECOY" "$S2_SYM_LOG"

S2_OUT=$(
  STAGE2_NO_EXEC_LOG=0 \
  STAGE2_MOUNT_ONLY=1 \
  EDGE_CORE_DIR="$S2_EDGE" \
  STAGE2_LOG="$S2_SYM_LOG" \
  STAGE2_LOG_MAX_BYTES=10 \
  STAGE2_LOG_MAX_BACKUPS=3 \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  KMSG="$S2_KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
KMSG_CONTENT=$(cat "$S2_KMSG")
DECOY_AFTER=$(cat "$S2_DECOY")
assert_eq "stage2 symlinked STAGE2_LOG falls back without crashing" "0" "$S2_RC"
assert_eq "stage2 symlinked STAGE2_LOG leaves decoy untouched" "ORIGINAL_SYMLINK_DECOY_LONGER_THAN_LIMIT" "$DECOY_AFTER"
if [ ! -e "${S2_SYM_LOG}.1" ]; then
  pass "stage2 symlinked STAGE2_LOG does not rotate"
else
  fail "stage2 symlinked STAGE2_LOG does not rotate" "backup .1 was created"
fi
assert_contains "stage2 symlinked STAGE2_LOG logs TRUST_ERR symlink reason to kmsg" "is a symlink" "$KMSG_CONTENT"
assert_contains "stage2 symlinked STAGE2_LOG falls back to stderr/stdout" "==== stage2 service" "$S2_OUT"

# Non-regular file target (directory at STAGE2_LOG path)
S2_DIR_AS_LOG="$S2_EDGE/stage2-dir-target.log"
mkdir -p "$S2_DIR_AS_LOG"
chmod 700 "$S2_DIR_AS_LOG"
: > "$S2_KMSG"
S2_OUT=$(
  STAGE2_NO_EXEC_LOG=0 \
  STAGE2_MOUNT_ONLY=1 \
  EDGE_CORE_DIR="$S2_EDGE" \
  STAGE2_LOG="$S2_DIR_AS_LOG" \
  STAGE2_LOG_MAX_BYTES=10 \
  STAGE2_LOG_MAX_BACKUPS=3 \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  KMSG="$S2_KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
KMSG_CONTENT=$(cat "$S2_KMSG")
assert_eq "stage2 non-regular STAGE2_LOG falls back without crashing" "0" "$S2_RC"
assert_contains "stage2 non-regular STAGE2_LOG logs not a regular file to kmsg" "not a regular file" "$KMSG_CONTENT"
assert_contains "stage2 non-regular STAGE2_LOG falls back to stderr/stdout" "==== stage2 service" "$S2_OUT"
teardown_case

setup_stage2_full_case "stage2_boot_log_trusted_create_and_rotate"
S2_EDGE="$CASE_DIR/fresh-edge-core"
S2_BOOT_LOG="$S2_EDGE/stage2-boot.log"
S2_KMSG="$STATE_DIR/kmsg"
: > "$S2_KMSG"

# First boot: directory and log file do not exist yet
S2_OUT=$(
  umask 022
  STAGE2_NO_EXEC_LOG=0 \
  STAGE2_MOUNT_ONLY=1 \
  EDGE_CORE_DIR="$S2_EDGE" \
  STAGE2_LOG="$S2_BOOT_LOG" \
  STAGE2_LOG_MAX_BYTES=20 \
  STAGE2_LOG_MAX_BACKUPS=3 \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  KMSG="$S2_KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2 trusted first-boot log creation exits 0" "0" "$S2_RC"
if [ -d "$S2_EDGE" ] && [ -f "$S2_BOOT_LOG" ]; then
  pass "stage2 trusted first-boot creates missing dir and STAGE2_LOG"
else
  fail "stage2 trusted first-boot creates missing dir and STAGE2_LOG" "dir or log missing"
fi
S2_DIR_MODE=$("$REAL_STAT" -c '%a' "$S2_EDGE")
S2_LOG_MODE=$("$REAL_STAT" -c '%a' "$S2_BOOT_LOG")
assert_eq "stage2 trusted first-boot creates dir with mode 700" "700" "$S2_DIR_MODE"
assert_eq "stage2 trusted first-boot creates STAGE2_LOG with mode 600" "600" "$S2_LOG_MODE"
S2_LOG_CONTENT=$(cat "$S2_BOOT_LOG")
assert_contains "stage2 trusted first-boot writes startup banner to STAGE2_LOG" "==== stage2 service" "$S2_LOG_CONTENT"
assert_eq "stage2 trusted first-boot redirects stdout away from caller" "" "$S2_OUT"

# Second boot: existing trusted log exceeds max bytes and rotates to .1
S2_OUT=$(
  umask 022
  STAGE2_NO_EXEC_LOG=0 \
  STAGE2_MOUNT_ONLY=1 \
  EDGE_CORE_DIR="$S2_EDGE" \
  STAGE2_LOG="$S2_BOOT_LOG" \
  STAGE2_LOG_MAX_BYTES=20 \
  STAGE2_LOG_MAX_BACKUPS=3 \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  KMSG="$S2_KMSG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="/data/misc/wifi/sockets" \
  WIFI_SOCKETS_DST="$WIFI_DST" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2 trusted second-boot rotation exits 0" "0" "$S2_RC"
if [ -f "${S2_BOOT_LOG}.1" ]; then
  pass "stage2 trusted second-boot rotates STAGE2_LOG to .1"
else
  fail "stage2 trusted second-boot rotates STAGE2_LOG to .1" "backup .1 missing"
fi
S2_BAK_MODE=$("$REAL_STAT" -c '%a' "${S2_BOOT_LOG}.1")
assert_eq "stage2 trusted rotation creates .1 backup with mode 600" "600" "$S2_BAK_MODE"
S2_LOG_AFTER=$(cat "$S2_BOOT_LOG")
assert_contains "stage2 trusted second-boot writes new startup banner to rotated STAGE2_LOG" "==== stage2 service" "$S2_LOG_AFTER"
teardown_case

# ==============================================================================
# 13. Vendor-first Wi-Fi socket selection, legacy fallback, and symlink checks
# ==============================================================================

# 13a. boot/99-deck.sh prefers vendor sockets dir when present and mirrors vendor path
setup_case "deck_vendor_wifi_first"
VENDOR_SRC="$CASE_DIR/host_vendor_sockets"
LEGACY_SRC="$CASE_DIR/host_legacy_sockets"
mkdir -p "$VENDOR_SRC" "$LEGACY_SRC"
WIFI_SOCKETS_VENDOR_SRC="$VENDOR_SRC"
WIFI_SOCKETS_LEGACY_SRC="$LEGACY_SRC"
WIFI_SOCKETS_SRC=""
WIFI_SOCKETS_DST=""
WIFI_SOCKETS_VENDOR_DST=""
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "99-deck.sh prep() succeeds when vendor sockets dir is present"
else
  fail "99-deck.sh prep() succeeds when vendor sockets dir is present" "returned non-zero: $MOUNT_ERR"
fi
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
assert_contains "99-deck.sh binds vendor sockets into canonical /data/misc/wifi/sockets" "-o bind $VENDOR_SRC $CH/data/misc/wifi/sockets" "$MOUNT_LOG_CONTENT"
assert_contains "99-deck.sh mirrors vendor sockets into /data/vendor/wifi/wpa/sockets" "-o bind $VENDOR_SRC $CH/data/vendor/wifi/wpa/sockets" "$MOUNT_LOG_CONTENT"
assert_not_contains "99-deck.sh does not bind legacy sockets when vendor dir exists" "$LEGACY_SRC" "$MOUNT_LOG_CONTENT"
WIFI_SOCKETS_VENDOR_SRC="/data/vendor/wifi/wpa/sockets"
WIFI_SOCKETS_LEGACY_SRC="/data/misc/wifi/sockets"
teardown_case

# 13b. boot/99-deck.sh falls back to legacy sockets dir when vendor dir is absent
setup_case "deck_legacy_wifi_fallback"
VENDOR_SRC="$CASE_DIR/missing_vendor_sockets"
LEGACY_SRC="$CASE_DIR/host_legacy_sockets"
mkdir -p "$LEGACY_SRC"
WIFI_SOCKETS_VENDOR_SRC="$VENDOR_SRC"
WIFI_SOCKETS_LEGACY_SRC="$LEGACY_SRC"
WIFI_SOCKETS_SRC=""
WIFI_SOCKETS_DST=""
WIFI_SOCKETS_VENDOR_DST=""
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "99-deck.sh prep() succeeds when falling back to legacy sockets dir"
else
  fail "99-deck.sh prep() succeeds when falling back to legacy sockets dir" "returned non-zero: $MOUNT_ERR"
fi
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
assert_contains "99-deck.sh binds legacy sockets into canonical target when vendor absent" "-o bind $LEGACY_SRC $CH/data/misc/wifi/sockets" "$MOUNT_LOG_CONTENT"
assert_not_contains "99-deck.sh skips vendor mirror when vendor dir absent" "$CH/data/vendor/wifi/wpa/sockets" "$MOUNT_LOG_CONTENT"
WIFI_SOCKETS_VENDOR_SRC="/data/vendor/wifi/wpa/sockets"
WIFI_SOCKETS_LEGACY_SRC="/data/misc/wifi/sockets"
teardown_case

# 13c. boot/99-deck.sh stays healthy when neither vendor nor legacy dir exists
setup_case "deck_neither_wifi_dir_exists"
WIFI_SOCKETS_VENDOR_SRC="$CASE_DIR/no_vendor"
WIFI_SOCKETS_LEGACY_SRC="$CASE_DIR/no_legacy"
WIFI_SOCKETS_SRC=""
WIFI_SOCKETS_DST=""
WIFI_SOCKETS_VENDOR_DST=""
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
if [ "\$_tgt" = "$CH/data/misc/wifi/sockets" ]; then
  printf 'ENOENT: no wifi sockets dir\n' >&2
  exit 2
fi
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "99-deck.sh prep() stays healthy when neither vendor nor legacy dir exists"
else
  fail "99-deck.sh prep() stays healthy when neither vendor nor legacy dir exists" "returned non-zero: $MOUNT_ERR"
fi
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
assert_not_contains "99-deck.sh skips wifi mount when neither vendor nor legacy dir exists" "$CH/data/misc/wifi/sockets" "$MOUNT_LOG_CONTENT"
assert_eq "99-deck.sh invokes sleep 0 times when neither wifi dir exists" "0" "$(wc -l < "$STATE_DIR/sleep.log" | tr -d ' ')"
WIFI_SOCKETS_VENDOR_SRC="/data/vendor/wifi/wpa/sockets"
WIFI_SOCKETS_LEGACY_SRC="/data/misc/wifi/sockets"
teardown_case

# 13d. boot/stage2-service.sh prefers vendor sockets dir, mirrors vendor path, falls back to legacy, and rejects symlinks
setup_case "stage2_vendor_wifi_first"
VENDOR_SRC="$CASE_DIR/host_vendor_sockets"
LEGACY_SRC="$CASE_DIR/host_legacy_sockets"
mkdir -p "$VENDOR_SRC" "$LEGACY_SRC"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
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
  WIFI_SOCKETS_VENDOR_SRC="$VENDOR_SRC" \
  WIFI_SOCKETS_LEGACY_SRC="$LEGACY_SRC" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2-service.sh vendor-first exits 0" "0" "$S2_RC"
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
assert_contains "stage2-service.sh binds vendor src to canonical /data/misc/wifi/sockets" "-o bind $VENDOR_SRC $CH/data/misc/wifi/sockets" "$MOUNT_LOG_CONTENT"
assert_contains "stage2-service.sh mirrors vendor src to /data/vendor/wifi/wpa/sockets" "-o bind $VENDOR_SRC $CH/data/vendor/wifi/wpa/sockets" "$MOUNT_LOG_CONTENT"
assert_not_contains "stage2-service.sh ignores legacy src when vendor dir exists" "$LEGACY_SRC" "$MOUNT_LOG_CONTENT"
teardown_case

setup_case "stage2_legacy_wifi_fallback"
VENDOR_SRC="$CASE_DIR/missing_vendor_sockets"
LEGACY_SRC="$CASE_DIR/host_legacy_sockets"
mkdir -p "$LEGACY_SRC"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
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
  WIFI_SOCKETS_VENDOR_SRC="$VENDOR_SRC" \
  WIFI_SOCKETS_LEGACY_SRC="$LEGACY_SRC" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2-service.sh legacy fallback exits 0" "0" "$S2_RC"
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
assert_contains "stage2-service.sh binds legacy src when vendor dir absent" "-o bind $LEGACY_SRC $CH/data/misc/wifi/sockets" "$MOUNT_LOG_CONTENT"
assert_not_contains "stage2-service.sh skips vendor mirror when vendor dir absent" "$CH/data/vendor/wifi/wpa/sockets" "$MOUNT_LOG_CONTENT"
teardown_case

setup_case "stage2_rejects_symlink_wifi_src_and_dst"
REAL_SRC="$CASE_DIR/real_wifi_src"
SYM_SRC="$CASE_DIR/sym_wifi_src"
mkdir -p "$REAL_SRC"
ln -s "$REAL_SRC" "$SYM_SRC"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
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
  WIFI_SOCKETS_SRC="$SYM_SRC" \
  WIFI_SOCKETS_DST="$CH/data/misc/wifi/sockets" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2-service.sh rejects symlink WIFI_SOCKETS_SRC" "1" "$S2_RC"
assert_contains "stage2-service.sh logs symlink source refusal" "is a symlink" "$S2_OUT"
assert_eq "stage2-service.sh invokes mount 0 times for symlink source" "0" "$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')"

mkdir -p "$CH/data/misc/wifi"
ln -s "$REAL_SRC" "$CH/data/misc/wifi/sockets"
S2_OUT=$(
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_MOUNT_ONLY=1 \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  CH="$CH" \
  DECK_DIR="$DECK_DIR" \
  LOG_DIR="$LOG_DIR" \
  HOST_LOG="$HOST_LOG" \
  PROC_MOUNTS="$PROC_MOUNTS" \
  WIFI_SOCKETS_SRC="$REAL_SRC" \
  WIFI_SOCKETS_DST="$CH/data/misc/wifi/sockets" \
  sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
)
S2_RC=$?
assert_eq "stage2-service.sh rejects symlink WIFI_SOCKETS_DST" "1" "$S2_RC"
assert_contains "stage2-service.sh logs symlink target refusal" "is a symlink" "$S2_OUT"
assert_eq "stage2-service.sh invokes mount 0 times for symlink target" "0" "$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')"
teardown_case

# 13e. boot/stage2-service.sh rejects symlinked ancestors of WIFI_SOCKETS_VENDOR_DST
#      both with DECK_BOOT_LIB loaded and when running standalone without DECK_BOOT_LIB
for _s2_lib_mode in loaded unloaded; do
  for _s2_anc in data data/vendor data/vendor/wifi data/vendor/wifi/wpa; do
    _s2_case_slug=$(printf '%s_%s' "$_s2_lib_mode" "$_s2_anc" | tr '/' '_')
    setup_case "stage2_vendor_anc_sym_${_s2_case_slug}"
    VENDOR_SRC="$CASE_DIR/host_vendor_sockets"
    LEGACY_SRC="$CASE_DIR/host_legacy_sockets"
    DECOY_DIR="$CASE_DIR/decoy_vendor"
    mkdir -p "$VENDOR_SRC" "$LEGACY_SRC" "$DECOY_DIR"
    _s2_anc_path="$CH/$_s2_anc"
    mkdir -p "$(dirname "$_s2_anc_path")"
    ln -s "$DECOY_DIR" "$_s2_anc_path"
    cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
    chmod 755 "$MOCK_BIN/mount"

    if [ "$_s2_lib_mode" = "loaded" ]; then
      _s2_lib_path="$REPO_ROOT/boot/99-deck.sh"
    else
      _s2_lib_path="$CASE_DIR/missing_99_deck.sh"
    fi

    S2_OUT=$(
      STAGE2_NO_EXEC_LOG=1 \
      STAGE2_MOUNT_ONLY=1 \
      DECK_BOOT_LIB="$_s2_lib_path" \
      CH="$CH" \
      DECK_DIR="$DECK_DIR" \
      LOG_DIR="$LOG_DIR" \
      HOST_LOG="$HOST_LOG" \
      PROC_MOUNTS="$PROC_MOUNTS" \
      WIFI_SOCKETS_VENDOR_SRC="$VENDOR_SRC" \
      WIFI_SOCKETS_LEGACY_SRC="$LEGACY_SRC" \
      WIFI_SOCKETS_DST="$CH/data/misc/wifi/sockets" \
      WIFI_SOCKETS_VENDOR_DST="$CH/data/vendor/wifi/wpa/sockets" \
      sh "$REPO_ROOT/boot/stage2-service.sh" 2>&1
    )
    MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
    assert_contains "stage2 ($_s2_lib_mode) logs refusal for symlinked \$CH/$_s2_anc" "REFUSED" "$S2_OUT"
    assert_contains "stage2 ($_s2_lib_mode) reports symlink for \$CH/$_s2_anc" "is a symlink" "$S2_OUT"
    assert_not_contains "stage2 ($_s2_lib_mode) runs mount 0 times for WIFI_SOCKETS_VENDOR_DST when \$CH/$_s2_anc is a symlink" \
      "$CH/data/vendor/wifi/wpa/sockets" "$MOUNT_LOG_CONTENT"
    if [ ! -e "$DECOY_DIR/sockets" ] && [ ! -e "$DECOY_DIR/wpa/sockets" ] && [ ! -e "$DECOY_DIR/wifi/wpa/sockets" ] && [ ! -e "$DECOY_DIR/vendor/wifi/wpa/sockets" ]; then
      pass "stage2 ($_s2_lib_mode) does not mkdir through symlinked \$CH/$_s2_anc"
    else
      fail "stage2 ($_s2_lib_mode) does not mkdir through symlinked \$CH/$_s2_anc" "created directory inside symlink target"
    fi
    teardown_case
  done
done

# ==============================================================================
# 14. boot/99-deck.sh battery sysfs bind mount & power-governor removal
# ==============================================================================
BOOT_99_CONTENT=$(cat "$REPO_ROOT/boot/99-deck.sh")
assert_not_contains "99-deck.sh has no reference to power-governor.sh" "power-governor.sh" "$BOOT_99_CONTENT"
assert_not_contains "99-deck.sh has no reference to power-governor.log" "power-governor.log" "$BOOT_99_CONTENT"
assert_not_contains "99-deck.sh has no reference to sentinel-core" "sentinel-core" "$BOOT_99_CONTENT"
if [ ! -e "$REPO_ROOT/boot/power-governor.sh" ]; then
  pass "boot/power-governor.sh is retired"
else
  fail "boot/power-governor.sh is retired" "file still exists"
fi

# 14a. prep() mounts full sysfs at $CH/sys idempotently without battery bind fallback
setup_case "full_sysfs_mount_and_idempotent"
BAT_SRC="$CASE_DIR/host_battery_sysfs"
BAT_DST="$CH/sys/class/power_supply/battery"
mkdir -p "$BAT_SRC"
printf '50\n' > "$BAT_SRC/capacity"
BATTERY_SYSFS_SRC="$BAT_SRC"
BATTERY_SYSFS_DST="$BAT_DST"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
if [ "\$_tgt" = "$CH/sys" ]; then
  printf 'sysfs %s sysfs rw,relatime 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
else
  printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
fi
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() mounts full sysfs into chroot"
else
  fail "prep() mounts full sysfs into chroot" "returned non-zero: $MOUNT_ERR"
fi
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
assert_contains "prep() mounts full sysfs at \$CH/sys" "-t sysfs sysfs $CH/sys" "$MOUNT_LOG_CONTENT"
assert_not_contains "prep() skips battery bind fallback when full sysfs succeeds" "$BAT_DST" "$MOUNT_LOG_CONTENT"
PROC_MOUNTS_CONTENT=$(cat "$PROC_MOUNTS")
assert_contains "proc mounts contains sysfs entry at \$CH/sys" "sysfs $CH/sys sysfs" "$PROC_MOUNTS_CONTENT"

# Second prep() call must be idempotent (0 additional mount calls)
: > "$STATE_DIR/mount.log"
if prep; then
  pass "prep() is idempotent when full sysfs and other mounts are present"
else
  fail "prep() is idempotent when full sysfs and other mounts are present" "returned non-zero: $MOUNT_ERR"
fi
assert_eq "second prep() invokes mount 0 times" "0" "$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')"
BATTERY_SYSFS_SRC="/sys/class/power_supply/battery"
BATTERY_SYSFS_DST=""
teardown_case

# 14b. When full sysfs mount fails, prep() falls back to battery bind mount and stays healthy
setup_case "full_sysfs_fails_battery_fallback"
BAT_SRC="$CASE_DIR/host_battery_sysfs"
BAT_DST="$CH/sys/class/power_supply/battery"
mkdir -p "$BAT_SRC"
printf '50\n' > "$BAT_SRC/capacity"
BATTERY_SYSFS_SRC="$BAT_SRC"
BATTERY_SYSFS_DST="$BAT_DST"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
if [ "\$_tgt" = "$CH/sys" ]; then
  printf 'EPERM: sysfs mount blocked\n' >&2
  exit 32
fi
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() falls back to battery bind mount when full sysfs fails"
else
  fail "prep() falls back to battery bind mount when full sysfs fails" "returned non-zero: $MOUNT_ERR"
fi
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
assert_contains "prep() attempts full sysfs mount first" "-t sysfs sysfs $CH/sys" "$MOUNT_LOG_CONTENT"
assert_contains "prep() falls back to binding BATTERY_SYSFS_SRC to BATTERY_SYSFS_DST" "-o bind $BAT_SRC $BAT_DST" "$MOUNT_LOG_CONTENT"
LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "full sysfs failure logs optional mount degraded warning" "WARN optional mount degraded" "$LOG_CONTENT"
assert_contains "full sysfs failure logs stderr" "sysfs mount blocked" "$LOG_CONTENT"
BATTERY_SYSFS_SRC="/sys/class/power_supply/battery"
BATTERY_SYSFS_DST=""
teardown_case

# 14c. Optional full sysfs + battery fallback failure both degrade gracefully (prep() returns 0)
setup_case "battery_sysfs_optional_degraded"
BAT_SRC="$CASE_DIR/host_battery_sysfs_fail"
BAT_DST="$CH/sys/class/power_supply/battery"
mkdir -p "$BAT_SRC"
BATTERY_SYSFS_SRC="$BAT_SRC"
BATTERY_SYSFS_DST="$BAT_DST"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
if [ "\$_tgt" = "$CH/sys" ]; then
  printf 'EPERM: sysfs mount unavailable\n' >&2
  exit 32
fi
if [ "\$_tgt" = "$BAT_DST" ]; then
  printf 'ENOENT: battery sysfs unavailable\n' >&2
  exit 2
fi
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() returns 0 when both optional full sysfs and battery fallback fail"
else
  fail "prep() returns 0 when both optional full sysfs and battery fallback fail" "returned non-zero: $MOUNT_ERR"
fi
LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "battery sysfs failure logs degraded warning" "WARN optional mount degraded" "$LOG_CONTENT"
assert_contains "battery sysfs failure logs stderr" "battery sysfs unavailable" "$LOG_CONTENT"
BATTERY_SYSFS_SRC="/sys/class/power_supply/battery"
BATTERY_SYSFS_DST=""
teardown_case

# 14d. Symlink at $CH/sys is refused without mounting full sysfs or traversing into battery fallback
setup_case "full_sysfs_symlink_target"
SYS_REAL="$CASE_DIR/real_sys"
mkdir -p "$SYS_REAL"
ln -s "$SYS_REAL" "$CH/sys"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() stays healthy when \$CH/sys symlink is refused"
else
  fail "prep() stays healthy when \$CH/sys symlink is refused" "returned non-zero: $MOUNT_ERR"
fi
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
assert_not_contains "prep() does not mount over symlink \$CH/sys" "-t sysfs sysfs $CH/sys" "$MOUNT_LOG_CONTENT"
assert_not_contains "prep() does not fall back through symlink \$CH/sys" "$CH/sys/class/power_supply/battery" "$MOUNT_LOG_CONTENT"
LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "prep() logs \$CH/sys symlink refusal" "sysfs target $CH/sys is a symlink" "$LOG_CONTENT"
teardown_case

# 14e. Symlink battery sysfs fallback target is refused without mounting when full sysfs fails
setup_case "battery_sysfs_symlink_target"
BAT_SRC="$CASE_DIR/host_battery_sysfs"
BAT_REAL="$CASE_DIR/real_target"
BAT_DST="$CH/sys/class/power_supply/battery"
mkdir -p "$BAT_SRC" "$BAT_REAL" "$(dirname "$BAT_DST")"
ln -s "$BAT_REAL" "$BAT_DST"
BATTERY_SYSFS_SRC="$BAT_SRC"
BATTERY_SYSFS_DST="$BAT_DST"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
if [ "\$_tgt" = "$CH/sys" ]; then
  printf 'EPERM: sysfs mount unavailable\n' >&2
  exit 32
fi
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() stays healthy when battery sysfs target symlink is refused"
else
  fail "prep() stays healthy when battery sysfs target symlink is refused" "returned non-zero: $MOUNT_ERR"
fi
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
assert_not_contains "prep() does not mount over symlink battery sysfs target" "$BAT_DST" "$MOUNT_LOG_CONTENT"
LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "prep() logs battery sysfs symlink refusal" "battery sysfs target" "$LOG_CONTENT"
BATTERY_SYSFS_SRC="/sys/class/power_supply/battery"
BATTERY_SYSFS_DST=""
teardown_case

# ==============================================================================
# 15. boot/99-deck.sh prep() rejects symlinked mount targets before mkdir/mount
# ==============================================================================
for _sym_rel in proc dev dev/pts; do
  _sym_safe=$(printf '%s' "$_sym_rel" | tr '/' '_')
  setup_case "prep_symlink_req_${_sym_safe}"
  ESCAPE_DIR="$CASE_DIR/escape_${_sym_safe}"
  mkdir -p "$ESCAPE_DIR"
  if [ "$_sym_rel" = "dev/pts" ]; then
    mkdir -p "$CH/dev"
  fi
  ln -s "$ESCAPE_DIR" "$CH/$_sym_rel"

  cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
  chmod 755 "$MOCK_BIN/mount"

  if prep; then
    fail "99-deck.sh prep() refuses symlinked \$CH/$_sym_rel" "returned 0"
  else
    pass "99-deck.sh prep() refuses symlinked \$CH/$_sym_rel"
  fi
  MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
  assert_not_contains "99-deck.sh prep() does not mount symlinked \$CH/$_sym_rel" "$CH/$_sym_rel" "$MOUNT_LOG_CONTENT"
  assert_contains "99-deck.sh prep() sets MOUNT_ERR for symlinked \$CH/$_sym_rel" "symlink" "$MOUNT_ERR"
  teardown_case
done

setup_case "prep_symlink_wifi_sockets"
ESCAPE_WIFI="$CASE_DIR/escape_wifi"
mkdir -p "$ESCAPE_WIFI" "$CH/data/misc/wifi"
ln -s "$ESCAPE_WIFI" "$CH/data/misc/wifi/sockets"
WIFI_SOCKETS_VENDOR_SRC="$CASE_DIR/no_vendor"
WIFI_SOCKETS_LEGACY_SRC="$CASE_DIR/real_legacy_wifi"
mkdir -p "$WIFI_SOCKETS_LEGACY_SRC"
WIFI_SOCKETS_SRC=""
WIFI_SOCKETS_DST=""
WIFI_SOCKETS_VENDOR_DST=""
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "99-deck.sh prep() continues when optional wifi sockets target is a symlink"
else
  fail "99-deck.sh prep() continues when optional wifi sockets target is a symlink" "returned non-zero: $MOUNT_ERR"
fi
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
LOG_CONTENT=$(cat "$HOST_LOG")
assert_not_contains "99-deck.sh prep() does not mount symlinked \$CH/data/misc/wifi/sockets" "$CH/data/misc/wifi/sockets" "$MOUNT_LOG_CONTENT"
assert_contains "99-deck.sh prep() logs optional mount refusal for symlinked wifi sockets target" "optional mount refused" "$LOG_CONTENT"
WIFI_SOCKETS_VENDOR_SRC="/data/vendor/wifi/wpa/sockets"
WIFI_SOCKETS_LEGACY_SRC="/data/misc/wifi/sockets"
teardown_case

# ==============================================================================
# 16. boot/99-deck.sh Wi-Fi scan bind mount hardening
# ==============================================================================
BOOT_99_CONTENT=$(cat "$REPO_ROOT/boot/99-deck.sh")
assert_not_contains "99-deck.sh has no hardcoded uid 10154" "10154" "$BOOT_99_CONTENT"

# 16a. get_gid() returns numeric gid and fails closed on missing/invalid paths
_gid_actual=$(get_gid "$TMPDIR_ROOT") || _gid_actual=""
case "$_gid_actual" in
  ''|*[!0-9]*) fail "get_gid returns numeric gid for existing dir" "got '$_gid_actual'" ;;
  *) pass "get_gid returns numeric gid for existing dir" ;;
esac
if get_gid "$TMPDIR_ROOT/does_not_exist_gid" >/dev/null 2>&1; then
  fail "get_gid fails closed for missing path" "returned 0"
else
  pass "get_gid fails closed for missing path"
fi

# 16b. Normal bind mount (absent files dir) uses dynamic UID/GID and is idempotent
setup_case "wifiscan_mount_dynamic_uid_and_idempotent"
WS_PKG="$CASE_DIR/pkg_wifiscan"
WS_SRC="$WS_PKG/files"
WS_DST="$CH/data/adb/edge-core/wifiscan"
mkdir -p "$WS_PKG"
WIFISCAN_PKG_DIR="$WS_PKG"
WIFISCAN_SRC=""
WIFISCAN_DST=""
: > "$STATE_DIR/chown.log"
: > "$STATE_DIR/chmod.log"
cat > "$MOCK_BIN/stat" <<EOF
#!/bin/sh
if [ "\$3" = "$WS_PKG" ] || [ "\$3" = "$WS_SRC" ]; then
  if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
    printf '10234\n'
    exit 0
  fi
  if [ "\$1" = "-c" ] && [ "\$2" = "%g" ]; then
    printf '10234\n'
    exit 0
  fi
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%a" ]; then
  printf '700\n'
  exit 0
fi
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
cat > "$MOCK_BIN/chown" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chown.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/chown"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"
cat > "$MOCK_BIN/chmod" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chmod.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/chmod"
hash -r

if prep; then
  pass "prep() mounts wifiscan dir when package is present"
else
  fail "prep() mounts wifiscan dir when package is present" "returned non-zero: $MOUNT_ERR"
fi
if [ -d "$WS_SRC" ] && [ ! -L "$WS_SRC" ]; then
  pass "prep() creates absent wifiscan files dir"
else
  fail "prep() creates absent wifiscan files dir" "directory missing"
fi
CHOWN_LOG_CONTENT=$(cat "$STATE_DIR/chown.log")
CHMOD_LOG_CONTENT=$(cat "$STATE_DIR/chmod.log")
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
assert_contains "prep() chowns new wifiscan files dir with -h and dynamic uid:gid" "-h 10234:10234 $WS_SRC" "$CHOWN_LOG_CONTENT"
assert_not_contains "prep() never chowns with hardcoded uid 10154" "10154" "$CHOWN_LOG_CONTENT"
assert_contains "prep() chmods new wifiscan files dir to 755" "755 $WS_SRC" "$CHMOD_LOG_CONTENT"
assert_contains "prep() bind-mounts wifiscan source to chroot destination" "-o bind $WS_SRC $WS_DST" "$MOUNT_LOG_CONTENT"

# Second prep() call must be idempotent (0 additional mount/chown/chmod calls)
: > "$STATE_DIR/mount.log"
: > "$STATE_DIR/chown.log"
: > "$STATE_DIR/chmod.log"
if prep; then
  pass "prep() is idempotent when wifiscan mount is already present"
else
  fail "prep() is idempotent when wifiscan mount is already present" "returned non-zero: $MOUNT_ERR"
fi
assert_eq "second prep() invokes mount 0 times for wifiscan" "0" "$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')"
assert_eq "second prep() invokes chown 0 times for wifiscan" "0" "$(wc -l < "$STATE_DIR/chown.log" | tr -d ' ')"
assert_eq "second prep() invokes chmod 0 times for wifiscan" "0" "$(wc -l < "$STATE_DIR/chmod.log" | tr -d ' ')"
WIFISCAN_PKG_DIR="/data/data/com.local.wifiscan"
WIFISCAN_SRC=""
WIFISCAN_DST=""
teardown_case

# 16c. Existing files dir: matching UID skips chown; mismatched UID repairs with chown -h
setup_case "wifiscan_existing_files_matching_uid"
WS_PKG="$CASE_DIR/pkg_wifiscan"
WS_SRC="$WS_PKG/files"
WS_DST="$CH/data/adb/edge-core/wifiscan"
mkdir -p "$WS_SRC"
WIFISCAN_PKG_DIR="$WS_PKG"
WIFISCAN_SRC=""
WIFISCAN_DST=""
: > "$STATE_DIR/chown.log"
: > "$STATE_DIR/chmod.log"
cat > "$MOCK_BIN/stat" <<EOF
#!/bin/sh
if [ "\$3" = "$WS_PKG" ] || [ "\$3" = "$WS_SRC" ]; then
  if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
    printf '10234\n'
    exit 0
  fi
  if [ "\$1" = "-c" ] && [ "\$2" = "%g" ]; then
    printf '10234\n'
    exit 0
  fi
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%a" ]; then
  printf '700\n'
  exit 0
fi
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
cat > "$MOCK_BIN/chown" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chown.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/chown"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"
cat > "$MOCK_BIN/chmod" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chmod.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/chmod"
hash -r

if prep; then
  pass "prep() mounts existing wifiscan files dir with matching uid"
else
  fail "prep() mounts existing wifiscan files dir with matching uid" "returned non-zero: $MOUNT_ERR"
fi
assert_eq "existing matching-uid files dir skips chown" "0" "$(wc -l < "$STATE_DIR/chown.log" | tr -d ' ')"
assert_eq "existing matching-uid files dir skips chmod" "0" "$(wc -l < "$STATE_DIR/chmod.log" | tr -d ' ')"
assert_contains "existing matching-uid files dir is bind-mounted" "-o bind $WS_SRC $WS_DST" "$(cat "$STATE_DIR/mount.log")"
WIFISCAN_PKG_DIR="/data/data/com.local.wifiscan"
WIFISCAN_SRC=""
WIFISCAN_DST=""
teardown_case

setup_case "wifiscan_existing_files_mismatched_uid"
WS_PKG="$CASE_DIR/pkg_wifiscan"
WS_SRC="$WS_PKG/files"
WS_DST="$CH/data/adb/edge-core/wifiscan"
mkdir -p "$WS_SRC"
WIFISCAN_PKG_DIR="$WS_PKG"
WIFISCAN_SRC=""
WIFISCAN_DST=""
: > "$STATE_DIR/chown.log"
: > "$STATE_DIR/chmod.log"
cat > "$MOCK_BIN/stat" <<EOF
#!/bin/sh
if [ "\$3" = "$WS_PKG" ]; then
  if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
    printf '10288\n'
    exit 0
  fi
  if [ "\$1" = "-c" ] && [ "\$2" = "%g" ]; then
    printf '10288\n'
    exit 0
  fi
fi
if [ "\$3" = "$WS_SRC" ]; then
  if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
    printf '10154\n'
    exit 0
  fi
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%a" ]; then
  printf '700\n'
  exit 0
fi
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
cat > "$MOCK_BIN/chown" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chown.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/chown"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"
cat > "$MOCK_BIN/chmod" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chmod.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/chmod"
hash -r

if prep; then
  pass "prep() repairs mismatched uid on existing wifiscan files dir"
else
  fail "prep() repairs mismatched uid on existing wifiscan files dir" "returned non-zero: $MOUNT_ERR"
fi
CHOWN_LOG_CONTENT=$(cat "$STATE_DIR/chown.log")
assert_contains "mismatched uid repaired with chown -h dynamic uid:gid" "-h 10288:10288 $WS_SRC" "$CHOWN_LOG_CONTENT"
assert_not_contains "mismatched uid repair never uses 10154" "10154" "$CHOWN_LOG_CONTENT"
assert_contains "repaired wifiscan files dir is bind-mounted" "-o bind $WS_SRC $WS_DST" "$(cat "$STATE_DIR/mount.log")"
WIFISCAN_PKG_DIR="/data/data/com.local.wifiscan"
WIFISCAN_SRC=""
WIFISCAN_DST=""
teardown_case

# 16d. Absent package dir skips mount cleanly without creating directories
setup_case "wifiscan_absent_pkg"
WS_PKG="$CASE_DIR/not_installed_pkg"
WS_DST="$CH/data/adb/edge-core/wifiscan"
WIFISCAN_PKG_DIR="$WS_PKG"
WIFISCAN_SRC=""
WIFISCAN_DST=""
: > "$STATE_DIR/chown.log"
cat > "$MOCK_BIN/chown" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chown.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/chown"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() returns 0 when wifiscan package is absent"
else
  fail "prep() returns 0 when wifiscan package is absent" "returned non-zero: $MOUNT_ERR"
fi
if [ ! -e "$WS_PKG" ] && [ ! -e "$WS_DST" ]; then
  pass "absent wifiscan package creates neither host nor chroot dirs"
else
  fail "absent wifiscan package creates neither host nor chroot dirs" "unexpected directory created"
fi
assert_eq "absent wifiscan package invokes chown 0 times" "0" "$(wc -l < "$STATE_DIR/chown.log" | tr -d ' ')"
assert_not_contains "absent wifiscan package invokes mount 0 times for wifiscan" "$WS_DST" "$(cat "$STATE_DIR/mount.log")"
WIFISCAN_PKG_DIR="/data/data/com.local.wifiscan"
WIFISCAN_SRC=""
WIFISCAN_DST=""
teardown_case

# 16e. Symlink refusal on package dir, source dir, and target dir
setup_case "wifiscan_symlink_pkg"
WS_REAL="$CASE_DIR/real_pkg"
WS_PKG="$CASE_DIR/link_pkg"
WS_DST="$CH/data/adb/edge-core/wifiscan"
mkdir -p "$WS_REAL/files"
ln -s "$WS_REAL" "$WS_PKG"
WIFISCAN_PKG_DIR="$WS_PKG"
WIFISCAN_SRC=""
WIFISCAN_DST=""
: > "$STATE_DIR/chown.log"
cat > "$MOCK_BIN/chown" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chown.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/chown"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() stays healthy when wifiscan package dir symlink is refused"
else
  fail "prep() stays healthy when wifiscan package dir symlink is refused" "returned non-zero: $MOUNT_ERR"
fi
assert_not_contains "symlink wifiscan package dir is not mounted" "$WS_DST" "$(cat "$STATE_DIR/mount.log")"
assert_eq "symlink wifiscan package dir invokes chown 0 times" "0" "$(wc -l < "$STATE_DIR/chown.log" | tr -d ' ')"
assert_contains "symlink wifiscan package dir logs refusal warning" "wifiscan package dir" "$(cat "$HOST_LOG")"
WIFISCAN_PKG_DIR="/data/data/com.local.wifiscan"
WIFISCAN_SRC=""
WIFISCAN_DST=""
teardown_case

setup_case "wifiscan_symlink_src"
WS_PKG="$CASE_DIR/pkg_wifiscan"
WS_VICTIM="$CASE_DIR/victim_dir"
WS_SRC="$WS_PKG/files"
WS_DST="$CH/data/adb/edge-core/wifiscan"
mkdir -p "$WS_PKG" "$WS_VICTIM"
ln -s "$WS_VICTIM" "$WS_SRC"
WIFISCAN_PKG_DIR="$WS_PKG"
WIFISCAN_SRC=""
WIFISCAN_DST=""
: > "$STATE_DIR/chown.log"
: > "$STATE_DIR/chmod.log"
cat > "$MOCK_BIN/chown" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chown.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/chown"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"
cat > "$MOCK_BIN/chmod" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chmod.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/chmod"
hash -r

if prep; then
  pass "prep() stays healthy when wifiscan source symlink is refused"
else
  fail "prep() stays healthy when wifiscan source symlink is refused" "returned non-zero: $MOUNT_ERR"
fi
assert_not_contains "symlink wifiscan source is not mounted" "$WS_DST" "$(cat "$STATE_DIR/mount.log")"
assert_eq "symlink wifiscan source invokes chown 0 times" "0" "$(wc -l < "$STATE_DIR/chown.log" | tr -d ' ')"
assert_eq "symlink wifiscan source invokes chmod 0 times" "0" "$(wc -l < "$STATE_DIR/chmod.log" | tr -d ' ')"
assert_contains "symlink wifiscan source logs refusal warning" "wifiscan source" "$(cat "$HOST_LOG")"
WIFISCAN_PKG_DIR="/data/data/com.local.wifiscan"
WIFISCAN_SRC=""
WIFISCAN_DST=""
teardown_case

setup_case "wifiscan_symlink_dst"
WS_PKG="$CASE_DIR/pkg_wifiscan"
WS_VICTIM="$CASE_DIR/victim_dst"
WS_DST="$CH/data/adb/edge-core/wifiscan"
mkdir -p "$WS_PKG/files" "$WS_VICTIM" "$(dirname "$WS_DST")"
ln -s "$WS_VICTIM" "$WS_DST"
WIFISCAN_PKG_DIR="$WS_PKG"
WIFISCAN_SRC=""
WIFISCAN_DST=""
: > "$STATE_DIR/chown.log"
cat > "$MOCK_BIN/chown" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chown.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/chown"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() stays healthy when wifiscan target symlink is refused"
else
  fail "prep() stays healthy when wifiscan target symlink is refused" "returned non-zero: $MOUNT_ERR"
fi
assert_not_contains "symlink wifiscan target is not mounted" "$WS_DST" "$(cat "$STATE_DIR/mount.log")"
assert_eq "symlink wifiscan target invokes chown 0 times" "0" "$(wc -l < "$STATE_DIR/chown.log" | tr -d ' ')"
assert_contains "symlink wifiscan target logs refusal warning" "wifiscan target" "$(cat "$HOST_LOG")"
WIFISCAN_PKG_DIR="/data/data/com.local.wifiscan"
WIFISCAN_SRC=""
WIFISCAN_DST=""
teardown_case

# 16f. Refuses wifiscan mount when package dir is owned by uid 0 or stat fails
setup_case "wifiscan_uid_zero_refused"
WS_PKG="$CASE_DIR/pkg_wifiscan"
WS_DST="$CH/data/adb/edge-core/wifiscan"
mkdir -p "$WS_PKG"
WIFISCAN_PKG_DIR="$WS_PKG"
WIFISCAN_SRC=""
WIFISCAN_DST=""
: > "$STATE_DIR/chown.log"
cat > "$MOCK_BIN/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%g" ]; then
  printf '0\n'
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%a" ]; then
  printf '700\n'
  exit 0
fi
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
cat > "$MOCK_BIN/chown" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chown.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/chown"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() stays healthy when wifiscan package dir has uid 0"
else
  fail "prep() stays healthy when wifiscan package dir has uid 0" "returned non-zero: $MOUNT_ERR"
fi
assert_not_contains "uid 0 wifiscan package dir is not mounted" "$WS_DST" "$(cat "$STATE_DIR/mount.log")"
assert_eq "uid 0 wifiscan package dir invokes chown 0 times" "0" "$(wc -l < "$STATE_DIR/chown.log" | tr -d ' ')"
assert_contains "uid 0 wifiscan package dir logs refusal warning" "owned by uid 0" "$(cat "$HOST_LOG")"
WIFISCAN_PKG_DIR="/data/data/com.local.wifiscan"
WIFISCAN_SRC=""
WIFISCAN_DST=""
teardown_case

setup_case "wifiscan_stat_failure_refused"
WS_PKG="$CASE_DIR/pkg_wifiscan"
WS_DST="$CH/data/adb/edge-core/wifiscan"
mkdir -p "$WS_PKG"
WIFISCAN_PKG_DIR="$WS_PKG"
WIFISCAN_SRC=""
WIFISCAN_DST=""
: > "$STATE_DIR/chown.log"
cat > "$MOCK_BIN/stat" <<EOF
#!/bin/sh
if [ "\$3" = "$WS_PKG" ]; then
  exit 1
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%a" ]; then
  printf '700\n'
  exit 0
fi
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
cat > "$MOCK_BIN/chown" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STATE_DIR/chown.log"
exit 0
EOF
chmod 755 "$MOCK_BIN/chown"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() stays healthy when stat fails on wifiscan package dir"
else
  fail "prep() stays healthy when stat fails on wifiscan package dir" "returned non-zero: $MOUNT_ERR"
fi
assert_not_contains "stat failure on wifiscan package dir skips mount" "$WS_DST" "$(cat "$STATE_DIR/mount.log")"
assert_eq "stat failure on wifiscan package dir invokes chown 0 times" "0" "$(wc -l < "$STATE_DIR/chown.log" | tr -d ' ')"
assert_contains "stat failure on wifiscan package dir logs refusal warning" "failed to stat uid/gid" "$(cat "$HOST_LOG")"
WIFISCAN_PKG_DIR="/data/data/com.local.wifiscan"
WIFISCAN_SRC=""
WIFISCAN_DST=""
teardown_case

# 16g. mkdir -p error on wifiscan destination logs degraded warning with stderr
setup_case "wifiscan_dst_mkdir_failure"
WS_PKG="$CASE_DIR/pkg_wifiscan"
WS_SRC="$WS_PKG/files"
WS_DST="$CH/data/adb/edge-core/wifiscan"
mkdir -p "$WS_SRC" "$CH/data/adb"
printf 'blocker\n' > "$CH/data/adb/edge-core"
WIFISCAN_PKG_DIR="$WS_PKG"
WIFISCAN_SRC=""
WIFISCAN_DST=""
cat > "$MOCK_BIN/stat" <<EOF
#!/bin/sh
if [ "\$3" = "$WS_PKG" ] || [ "\$3" = "$WS_SRC" ]; then
  if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
    printf '10234\n'
    exit 0
  fi
  if [ "\$1" = "-c" ] && [ "\$2" = "%g" ]; then
    printf '10234\n'
    exit 0
  fi
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%a" ]; then
  printf '700\n'
  exit 0
fi
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() stays healthy when wifiscan destination mkdir fails"
else
  fail "prep() stays healthy when wifiscan destination mkdir fails" "returned non-zero: $MOUNT_ERR"
fi
LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "wifiscan destination mkdir failure logs degraded warning" "WARN optional mount degraded: failed to create $WS_DST" "$LOG_CONTENT"
assert_not_contains "wifiscan destination mkdir failure does not silence stderr" "no stderr" "$LOG_CONTENT"
assert_not_contains "wifiscan destination mkdir failure skips mount" "$WS_DST" "$(cat "$STATE_DIR/mount.log")"
WIFISCAN_PKG_DIR="/data/data/com.local.wifiscan"
WIFISCAN_SRC=""
WIFISCAN_DST=""
teardown_case

# ==============================================================================
# 17. configure_usb_input_current(): PMIC auto-negotiation & gated opt-in override
# ==============================================================================
# 17a. Default (USB_INPUT_CURRENT_MAX_UA empty) does not write sysfs and logs state
setup_case "usb_current_default_nowrite"
USB_SRC="$CASE_DIR/usb_sysfs"
mkdir -p "$USB_SRC"
printf 'USB\n' > "$USB_SRC/type"
printf '1\n' > "$USB_SRC/online"
printf '500000\n' > "$USB_SRC/input_current_max"
USB_SYSFS_SRC="$USB_SRC"
USB_INPUT_CURRENT_MAX_UA=""

if configure_usb_input_current; then
  pass "configure_usb_input_current() succeeds with default empty override"
else
  fail "configure_usb_input_current() succeeds with default empty override" "returned non-zero"
fi
assert_eq "default mode preserves PMIC input_current_max" "500000" "$(cat "$USB_SRC/input_current_max")"
LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "default mode logs PMIC auto-negotiation active" "PMIC auto-negotiation active" "$LOG_CONTENT"
assert_contains "default mode logs detected usb/type" "type=USB" "$LOG_CONTENT"
assert_contains "default mode logs detected usb/online" "online=1" "$LOG_CONTENT"
assert_contains "default mode logs detected input_current_max" "input_current_max=500000" "$LOG_CONTENT"
USB_SYSFS_SRC="/sys/class/power_supply/usb"
USB_INPUT_CURRENT_MAX_UA=""
teardown_case

# 17b. main_loop() invokes configure_usb_input_current() without unconditional 1000000 write
setup_case "usb_current_main_loop_default"
USB_SRC="$CASE_DIR/usb_sysfs"
mkdir -p "$USB_SRC"
printf 'USB_DCP\n' > "$USB_SRC/type"
printf '1\n' > "$USB_SRC/online"
printf '1500000\n' > "$USB_SRC/input_current_max"
USB_SYSFS_SRC="$USB_SRC"
USB_INPUT_CURRENT_MAX_UA=""
BOOT_MAX_LOOPS=1
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

main_loop

assert_eq "main_loop() leaves PMIC-negotiated 1500000uA untouched by default" "1500000" "$(cat "$USB_SRC/input_current_max")"
LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "main_loop() logs USB PMIC auto-negotiation state" "type=USB_DCP online=1 input_current_max=1500000" "$LOG_CONTENT"
USB_SYSFS_SRC="/sys/class/power_supply/usb"
USB_INPUT_CURRENT_MAX_UA=""
teardown_case

# 17c. Valid wall-charger opt-in (USB_DCP and other high-current charger types)
for _usb_type in USB_DCP USB_CDP USB_HVDCP USB_HVDCP_3 USB_PD; do
  setup_case "usb_current_optin_${_usb_type}"
  USB_SRC="$CASE_DIR/usb_sysfs"
  mkdir -p "$USB_SRC"
  printf '%s\n' "$_usb_type" > "$USB_SRC/type"
  printf '1\n' > "$USB_SRC/online"
  printf '500000\n' > "$USB_SRC/input_current_max"
  USB_SYSFS_SRC="$USB_SRC"
  USB_INPUT_CURRENT_MAX_UA="1500000"

  if configure_usb_input_current; then
    pass "opt-in 1500000uA override succeeds on $_usb_type"
  else
    fail "opt-in 1500000uA override succeeds on $_usb_type" "returned non-zero"
  fi
  assert_eq "opt-in override writes 1500000 on $_usb_type" "1500000" "$(cat "$USB_SRC/input_current_max")"
  assert_contains "opt-in override logs applied value on $_usb_type" "override applied: 1500000uA (type=${_usb_type} online=1)" "$(cat "$HOST_LOG")"
  USB_SYSFS_SRC="/sys/class/power_supply/usb"
  USB_INPUT_CURRENT_MAX_UA=""
  teardown_case
done

# 17d. Safe <=500000uA opt-in on SDP (USB) is permitted when online=1
setup_case "usb_current_sdp_500ma_allowed"
USB_SRC="$CASE_DIR/usb_sysfs"
mkdir -p "$USB_SRC"
printf 'USB\n' > "$USB_SRC/type"
printf '1\n' > "$USB_SRC/online"
printf '400000\n' > "$USB_SRC/input_current_max"
USB_SYSFS_SRC="$USB_SRC"
USB_INPUT_CURRENT_MAX_UA="500000"

if configure_usb_input_current; then
  pass "opt-in 500000uA override succeeds on online SDP (USB)"
else
  fail "opt-in 500000uA override succeeds on online SDP (USB)" "returned non-zero"
fi
assert_eq "500000uA override writes to input_current_max on SDP" "500000" "$(cat "$USB_SRC/input_current_max")"
USB_SYSFS_SRC="/sys/class/power_supply/usb"
USB_INPUT_CURRENT_MAX_UA=""
teardown_case

# 17e. SDP overcurrent refusal (USB with 1000000uA)
setup_case "usb_current_sdp_overcurrent_refused"
USB_SRC="$CASE_DIR/usb_sysfs"
mkdir -p "$USB_SRC"
printf 'USB\n' > "$USB_SRC/type"
printf '1\n' > "$USB_SRC/online"
printf '500000\n' > "$USB_SRC/input_current_max"
USB_SYSFS_SRC="$USB_SRC"
USB_INPUT_CURRENT_MAX_UA="1000000"

if configure_usb_input_current; then
  fail "SDP overcurrent (1000000uA on USB) is refused" "returned 0"
else
  pass "SDP overcurrent (1000000uA on USB) is refused"
fi
assert_eq "SDP refusal preserves existing input_current_max" "500000" "$(cat "$USB_SRC/input_current_max")"
assert_contains "SDP refusal logs REFUSED and usb type=USB" "REFUSED usb input_current_max override=1000000uA: unsafe for usb type=USB" "$(cat "$HOST_LOG")"
USB_SYSFS_SRC="/sys/class/power_supply/usb"
USB_INPUT_CURRENT_MAX_UA=""
teardown_case

# 17f. Offline USB skip (online=0)
setup_case "usb_current_offline_skip"
USB_SRC="$CASE_DIR/usb_sysfs"
mkdir -p "$USB_SRC"
printf 'USB_DCP\n' > "$USB_SRC/type"
printf '0\n' > "$USB_SRC/online"
printf '500000\n' > "$USB_SRC/input_current_max"
USB_SYSFS_SRC="$USB_SRC"
USB_INPUT_CURRENT_MAX_UA="1500000"

if configure_usb_input_current; then
  pass "offline USB override returns cleanly after skipping"
else
  fail "offline USB override returns cleanly after skipping" "returned non-zero"
fi
assert_eq "offline USB skip preserves existing input_current_max" "500000" "$(cat "$USB_SRC/input_current_max")"
assert_contains "offline USB skip logs SKIPPED usb offline" "SKIPPED usb input_current_max override=1500000uA: usb offline (online=0 type=USB_DCP)" "$(cat "$HOST_LOG")"
USB_SYSFS_SRC="/sys/class/power_supply/usb"
USB_INPUT_CURRENT_MAX_UA=""
teardown_case

# 17g. Invalid non-numeric / zero / negative input refused
for _bad_val in abc 0 -500000 0500000 1000uA; do
  _bad_safe=$(printf '%s' "$_bad_val" | tr -c 'A-Za-z0-9_' '_')
  setup_case "usb_current_invalid_${_bad_safe}"
  USB_SRC="$CASE_DIR/usb_sysfs"
  mkdir -p "$USB_SRC"
  printf 'USB_DCP\n' > "$USB_SRC/type"
  printf '1\n' > "$USB_SRC/online"
  printf '500000\n' > "$USB_SRC/input_current_max"
  USB_SYSFS_SRC="$USB_SRC"
  USB_INPUT_CURRENT_MAX_UA="$_bad_val"

  if configure_usb_input_current; then
    fail "invalid USB_INPUT_CURRENT_MAX_UA='$_bad_val' is refused" "returned 0"
  else
    pass "invalid USB_INPUT_CURRENT_MAX_UA='$_bad_val' is refused"
  fi
  assert_eq "invalid value '$_bad_val' preserves input_current_max" "500000" "$(cat "$USB_SRC/input_current_max")"
  assert_contains "invalid value '$_bad_val' logs REFUSED" "REFUSED usb input_current_max override: invalid value '${_bad_val}'" "$(cat "$HOST_LOG")"
  USB_SYSFS_SRC="/sys/class/power_supply/usb"
  USB_INPUT_CURRENT_MAX_UA=""
  teardown_case
done

# 17g2. Upper bound 3000000uA is allowed on USB_DCP
setup_case "usb_current_max_3000000_allowed"
USB_SRC="$CASE_DIR/usb_sysfs"
mkdir -p "$USB_SRC"
printf 'USB_DCP\n' > "$USB_SRC/type"
printf '1\n' > "$USB_SRC/online"
printf '500000\n' > "$USB_SRC/input_current_max"
USB_SYSFS_SRC="$USB_SRC"
USB_INPUT_CURRENT_MAX_UA="3000000"

if configure_usb_input_current; then
  pass "upper-bound 3000000uA override succeeds on USB_DCP"
else
  fail "upper-bound 3000000uA override succeeds on USB_DCP" "returned non-zero"
fi
assert_eq "3000000uA override writes 3000000 on USB_DCP" "3000000" "$(cat "$USB_SRC/input_current_max")"
assert_contains "3000000uA override logs applied value" "override applied: 3000000uA (type=USB_DCP online=1)" "$(cat "$HOST_LOG")"
USB_SYSFS_SRC="/sys/class/power_supply/usb"
USB_INPUT_CURRENT_MAX_UA=""
teardown_case

# 17g3. Values above 3000000uA are refused without writing sysfs
setup_case "usb_current_above_max_3000001_refused"
USB_SRC="$CASE_DIR/usb_sysfs"
mkdir -p "$USB_SRC"
printf 'USB_DCP\n' > "$USB_SRC/type"
printf '1\n' > "$USB_SRC/online"
printf '500000\n' > "$USB_SRC/input_current_max"
USB_SYSFS_SRC="$USB_SRC"
USB_INPUT_CURRENT_MAX_UA="3000001"

if configure_usb_input_current; then
  fail "out-of-range 3000001uA override is refused" "returned 0"
else
  pass "out-of-range 3000001uA override is refused"
fi
assert_eq "3000001uA refusal preserves input_current_max" "500000" "$(cat "$USB_SRC/input_current_max")"
assert_contains "3000001uA refusal logs REFUSED and 3000000uA cap" "REFUSED usb input_current_max override: value '3000001' exceeds maximum 3000000uA" "$(cat "$HOST_LOG")"
USB_SYSFS_SRC="/sys/class/power_supply/usb"
USB_INPUT_CURRENT_MAX_UA=""
teardown_case

# 17g4. 32-bit, 64-bit, and 21-digit overflow values on type=USB are refused before -gt runs
for _ovf_val in 2147483648 9223372036854775808 999999999999999999999; do
  setup_case "usb_current_overflow_${_ovf_val}"
  USB_SRC="$CASE_DIR/usb_sysfs"
  OVF_STDERR="$CASE_DIR/ovf.stderr"
  mkdir -p "$USB_SRC"
  printf 'USB\n' > "$USB_SRC/type"
  printf '1\n' > "$USB_SRC/online"
  printf '500000\n' > "$USB_SRC/input_current_max"
  USB_SYSFS_SRC="$USB_SRC"
  USB_INPUT_CURRENT_MAX_UA="$_ovf_val"

  if configure_usb_input_current 2>"$OVF_STDERR"; then
    fail "overflow USB_INPUT_CURRENT_MAX_UA='$_ovf_val' on USB is refused" "returned 0"
  else
    pass "overflow USB_INPUT_CURRENT_MAX_UA='$_ovf_val' on USB is refused"
  fi
  assert_eq "overflow '$_ovf_val' preserves input_current_max" "500000" "$(cat "$USB_SRC/input_current_max")"
  assert_eq "overflow '$_ovf_val' emits no shell arithmetic stderr" "" "$(cat "$OVF_STDERR")"
  assert_contains "overflow '$_ovf_val' logs REFUSED and 3000000uA cap" "REFUSED usb input_current_max override: value '${_ovf_val}' exceeds maximum 3000000uA" "$(cat "$HOST_LOG")"
  USB_SYSFS_SRC="/sys/class/power_supply/usb"
  USB_INPUT_CURRENT_MAX_UA=""
  teardown_case
done

# 17h. Symlink refusal on input_current_max
setup_case "usb_current_symlink_refused"
USB_SRC="$CASE_DIR/usb_sysfs"
USB_DECOY="$CASE_DIR/decoy_target"
mkdir -p "$USB_SRC"
printf 'USB_DCP\n' > "$USB_SRC/type"
printf '1\n' > "$USB_SRC/online"
printf 'ORIGINAL\n' > "$USB_DECOY"
ln -s "$USB_DECOY" "$USB_SRC/input_current_max"
USB_SYSFS_SRC="$USB_SRC"
USB_INPUT_CURRENT_MAX_UA="1500000"

if configure_usb_input_current; then
  fail "symlink input_current_max is refused" "returned 0"
else
  pass "symlink input_current_max is refused"
fi
assert_eq "symlink refusal leaves decoy target untouched" "ORIGINAL" "$(cat "$USB_DECOY")"
assert_contains "symlink refusal logs REFUSED symlink" "REFUSED usb input_current_max override: target $USB_SRC/input_current_max is a symlink" "$(cat "$HOST_LOG")"
USB_SYSFS_SRC="/sys/class/power_supply/usb"
USB_INPUT_CURRENT_MAX_UA=""
teardown_case

# 17i. Missing sysfs directory logs warning and returns cleanly without blocking prep()
setup_case "usb_current_missing_sysfs"
USB_SYSFS_SRC="$CASE_DIR/nonexistent_usb_sysfs"
USB_INPUT_CURRENT_MAX_UA=""

if configure_usb_input_current; then
  pass "missing sysfs dir in default mode returns cleanly"
else
  fail "missing sysfs dir in default mode returns cleanly" "returned non-zero"
fi
assert_contains "missing sysfs dir logs warning" "WARN usb input_current_max: sysfs dir $CASE_DIR/nonexistent_usb_sysfs missing" "$(cat "$HOST_LOG")"

USB_INPUT_CURRENT_MAX_UA="1500000"
if configure_usb_input_current; then
  fail "missing sysfs dir in override mode returns non-zero" "returned 0"
else
  pass "missing sysfs dir in override mode returns non-zero"
fi
assert_contains "missing sysfs dir in override mode logs warning" "WARN usb input_current_max override=1500000uA skipped: $CASE_DIR/nonexistent_usb_sysfs/input_current_max missing" "$(cat "$HOST_LOG")"
USB_SYSFS_SRC="/sys/class/power_supply/usb"
USB_INPUT_CURRENT_MAX_UA=""
teardown_case

# 17j. Write error on read-only input_current_max logs stderr via boot_log
setup_case "usb_current_write_error"
USB_SRC="$CASE_DIR/usb_sysfs"
mkdir -p "$USB_SRC"
printf 'USB_DCP\n' > "$USB_SRC/type"
printf '1\n' > "$USB_SRC/online"
printf '500000\n' > "$USB_SRC/input_current_max"
chmod 444 "$USB_SRC/input_current_max"
USB_SYSFS_SRC="$USB_SRC"
USB_INPUT_CURRENT_MAX_UA="1500000"

if configure_usb_input_current; then
  fail "write error on read-only input_current_max returns non-zero" "returned 0"
else
  pass "write error on read-only input_current_max returns non-zero"
fi
LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "write error logs WARN with failed override" "WARN usb input_current_max override=1500000uA failed (rc=" "$LOG_CONTENT"
assert_not_contains "write error does not discard stderr" "no stderr" "$LOG_CONTENT"
chmod 644 "$USB_SRC/input_current_max"
USB_SYSFS_SRC="/sys/class/power_supply/usb"
USB_INPUT_CURRENT_MAX_UA=""
teardown_case

# ==============================================================================
# 18. Optional mount source gating & /system + /apex symlink refusal
# ==============================================================================

# 18a. Absent optional host sources perform 0 mount calls, 0 sleeps, and create no target dirs
setup_case "optional_mounts_absent_sources"
WIFI_SOCKETS_VENDOR_SRC="$CASE_DIR/absent_vendor_wifi"
WIFI_SOCKETS_LEGACY_SRC="$CASE_DIR/absent_legacy_wifi"
SYSTEM_SRC="$CASE_DIR/absent_system"
APEX_RUNTIME_SRC="$CASE_DIR/absent_apex"
WIFISCAN_PKG_DIR="$CASE_DIR/absent_wifiscan"
BATTERY_SYSFS_SRC="$CASE_DIR/absent_battery"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() returns 0 when all optional host directories are absent"
else
  fail "prep() returns 0 when all optional host directories are absent" "returned non-zero: $MOUNT_ERR"
fi
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
assert_not_contains "absent wifi source performs 0 mount attempts" "$CH/data/misc/wifi/sockets" "$MOUNT_LOG_CONTENT"
assert_not_contains "absent vendor wifi source performs 0 mount attempts" "$CH/data/vendor/wifi/wpa/sockets" "$MOUNT_LOG_CONTENT"
assert_not_contains "absent /system source performs 0 mount attempts" "$CH/system" "$MOUNT_LOG_CONTENT"
assert_not_contains "absent /apex source performs 0 mount attempts" "$CH/apex/com.android.runtime" "$MOUNT_LOG_CONTENT"
assert_not_contains "absent wifiscan source performs 0 mount attempts" "$CH/data/adb/edge-core/wifiscan" "$MOUNT_LOG_CONTENT"
assert_not_contains "absent battery source performs 0 mount attempts" "$CH/sys/class/power_supply/battery" "$MOUNT_LOG_CONTENT"
assert_eq "absent optional sources perform 0 backoff sleeps" "0" "$(wc -l < "$STATE_DIR/sleep.log" | tr -d ' ')"
if [ ! -e "$CH/system" ] && [ ! -e "$CH/apex/com.android.runtime" ] && [ ! -e "$CH/data/misc/wifi/sockets" ]; then
  pass "absent optional sources do not create chroot mount target directories"
else
  fail "absent optional sources do not create chroot mount target directories" "unexpected target dir created"
fi
teardown_case

# 18b. Present SYSTEM_SRC and APEX_RUNTIME_SRC mount, stay idempotent, and degrade on mount failure
setup_case "system_and_apex_present_and_degraded"
SYS_HOST="$CASE_DIR/host_system"
APEX_HOST="$CASE_DIR/host_apex_runtime"
mkdir -p "$SYS_HOST" "$APEX_HOST"
SYSTEM_SRC="$SYS_HOST"
APEX_RUNTIME_SRC="$APEX_HOST"
WIFI_SOCKETS_VENDOR_SRC="$CASE_DIR/absent_vendor_wifi"
WIFI_SOCKETS_LEGACY_SRC="$CASE_DIR/absent_legacy_wifi"
WIFISCAN_PKG_DIR="$CASE_DIR/absent_wifiscan"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() succeeds when SYSTEM_SRC and APEX_RUNTIME_SRC exist"
else
  fail "prep() succeeds when SYSTEM_SRC and APEX_RUNTIME_SRC exist" "returned non-zero: $MOUNT_ERR"
fi
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
assert_contains "prep() bind-mounts SYSTEM_SRC to \$CH/system" "-o bind $SYS_HOST $CH/system" "$MOUNT_LOG_CONTENT"
assert_contains "prep() bind-mounts APEX_RUNTIME_SRC to \$CH/apex/com.android.runtime" "-o bind $APEX_HOST $CH/apex/com.android.runtime" "$MOUNT_LOG_CONTENT"

: > "$STATE_DIR/mount.log"
if prep; then
  pass "second prep() is idempotent with /system and /apex mounted"
else
  fail "second prep() is idempotent with /system and /apex mounted" "returned non-zero: $MOUNT_ERR"
fi
assert_eq "second prep() with /system and /apex invokes mount 0 times" "0" "$(wc -l < "$STATE_DIR/mount.log" | tr -d ' ')"
teardown_case

setup_case "system_mount_failure_degrades_with_backoff"
SYS_HOST="$CASE_DIR/host_system"
mkdir -p "$SYS_HOST"
SYSTEM_SRC="$SYS_HOST"
APEX_RUNTIME_SRC="$CASE_DIR/absent_apex"
WIFI_SOCKETS_VENDOR_SRC="$CASE_DIR/absent_vendor_wifi"
WIFI_SOCKETS_LEGACY_SRC="$CASE_DIR/absent_legacy_wifi"
WIFISCAN_PKG_DIR="$CASE_DIR/absent_wifiscan"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
if [ "\$_tgt" = "$CH/system" ]; then
  printf 'EBUSY: system bind failed\n' >&2
  exit 32
fi
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() returns 0 when existing SYSTEM_SRC fails to mount"
else
  fail "prep() returns 0 when existing SYSTEM_SRC fails to mount" "returned non-zero: $MOUNT_ERR"
fi
LOG_CONTENT=$(cat "$HOST_LOG")
assert_contains "system mount failure logs degraded warning" "WARN optional mount degraded" "$LOG_CONTENT"
assert_contains "system mount failure logs stderr" "system bind failed" "$LOG_CONTENT"
SLEEP_SEQ=$(tr '\n' ' ' < "$STATE_DIR/sleep.log" | sed 's/ $//')
assert_eq "system mount failure retries with bounded backoff (1 2 4)" "1 2 4" "$SLEEP_SEQ"
teardown_case

# 18c. Target symlink refusal for $CH/system, $CH/apex/com.android.runtime, and intermediate $CH/apex
setup_case "system_and_apex_target_symlinks_refused"
SYS_HOST="$CASE_DIR/host_system"
APEX_HOST="$CASE_DIR/host_apex_runtime"
ESCAPE_SYS="$CASE_DIR/escape_system"
ESCAPE_APEX="$CASE_DIR/escape_apex"
mkdir -p "$SYS_HOST" "$APEX_HOST" "$ESCAPE_SYS" "$ESCAPE_APEX" "$CH/apex"
ln -s "$ESCAPE_SYS" "$CH/system"
ln -s "$ESCAPE_APEX" "$CH/apex/com.android.runtime"
SYSTEM_SRC="$SYS_HOST"
APEX_RUNTIME_SRC="$APEX_HOST"
WIFI_SOCKETS_VENDOR_SRC="$CASE_DIR/absent_vendor_wifi"
WIFI_SOCKETS_LEGACY_SRC="$CASE_DIR/absent_legacy_wifi"
WIFISCAN_PKG_DIR="$CASE_DIR/absent_wifiscan"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() stays healthy when \$CH/system and \$CH/apex/com.android.runtime are symlinks"
else
  fail "prep() stays healthy when \$CH/system and \$CH/apex/com.android.runtime are symlinks" "returned non-zero: $MOUNT_ERR"
fi
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
LOG_CONTENT=$(cat "$HOST_LOG")
assert_not_contains "prep() does not mount over symlink \$CH/system" "$CH/system" "$MOUNT_LOG_CONTENT"
assert_not_contains "prep() does not mount over symlink \$CH/apex/com.android.runtime" "$CH/apex/com.android.runtime" "$MOUNT_LOG_CONTENT"
assert_contains "prep() logs refusal for symlink \$CH/system" "optional mount refused: system target $CH/system" "$LOG_CONTENT"
assert_contains "prep() logs refusal for symlink \$CH/apex/com.android.runtime" "optional mount refused: apex runtime target $CH/apex/com.android.runtime" "$LOG_CONTENT"
teardown_case

setup_case "apex_parent_symlink_refused"
APEX_HOST="$CASE_DIR/host_apex_runtime"
ESCAPE_APEX_PARENT="$CASE_DIR/escape_apex_parent"
mkdir -p "$APEX_HOST" "$ESCAPE_APEX_PARENT"
ln -s "$ESCAPE_APEX_PARENT" "$CH/apex"
SYSTEM_SRC="$CASE_DIR/absent_system"
APEX_RUNTIME_SRC="$APEX_HOST"
WIFI_SOCKETS_VENDOR_SRC="$CASE_DIR/absent_vendor_wifi"
WIFI_SOCKETS_LEGACY_SRC="$CASE_DIR/absent_legacy_wifi"
WIFISCAN_PKG_DIR="$CASE_DIR/absent_wifiscan"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() stays healthy when \$CH/apex parent is a symlink"
else
  fail "prep() stays healthy when \$CH/apex parent is a symlink" "returned non-zero: $MOUNT_ERR"
fi
assert_not_contains "prep() does not mount through symlinked \$CH/apex" "$CH/apex/com.android.runtime" "$(cat "$STATE_DIR/mount.log")"
assert_contains "prep() logs refusal for symlinked \$CH/apex parent" "optional mount refused: apex runtime target" "$(cat "$HOST_LOG")"
if [ ! -e "$ESCAPE_APEX_PARENT/com.android.runtime" ]; then
  pass "prep() does not mkdir inside symlinked \$CH/apex target"
else
  fail "prep() does not mkdir inside symlinked \$CH/apex target" "directory created inside symlink target"
fi
teardown_case

# 18d. Source symlink refusal for SYSTEM_SRC and APEX_RUNTIME_SRC before mkdir
setup_case "system_and_apex_source_symlinks_refused"
REAL_SYS="$CASE_DIR/real_system"
REAL_APEX="$CASE_DIR/real_apex"
SYM_SYS="$CASE_DIR/sym_system"
SYM_APEX="$CASE_DIR/sym_apex"
mkdir -p "$REAL_SYS" "$REAL_APEX"
ln -s "$REAL_SYS" "$SYM_SYS"
ln -s "$REAL_APEX" "$SYM_APEX"
SYSTEM_SRC="$SYM_SYS"
APEX_RUNTIME_SRC="$SYM_APEX"
WIFI_SOCKETS_VENDOR_SRC="$CASE_DIR/absent_vendor_wifi"
WIFI_SOCKETS_LEGACY_SRC="$CASE_DIR/absent_legacy_wifi"
WIFISCAN_PKG_DIR="$CASE_DIR/absent_wifiscan"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() stays healthy when SYSTEM_SRC and APEX_RUNTIME_SRC are symlinks"
else
  fail "prep() stays healthy when SYSTEM_SRC and APEX_RUNTIME_SRC are symlinks" "returned non-zero: $MOUNT_ERR"
fi
MOUNT_LOG_CONTENT=$(cat "$STATE_DIR/mount.log")
LOG_CONTENT=$(cat "$HOST_LOG")
assert_not_contains "prep() does not mount symlink SYSTEM_SRC" "$CH/system" "$MOUNT_LOG_CONTENT"
assert_not_contains "prep() does not mount symlink APEX_RUNTIME_SRC" "$CH/apex/com.android.runtime" "$MOUNT_LOG_CONTENT"
assert_contains "prep() logs refusal for symlink SYSTEM_SRC" "optional mount refused: system source $SYM_SYS is a symlink" "$LOG_CONTENT"
assert_contains "prep() logs refusal for symlink APEX_RUNTIME_SRC" "optional mount refused: apex runtime source $SYM_APEX is a symlink" "$LOG_CONTENT"
if [ ! -e "$CH/system" ] && [ ! -e "$CH/apex" ]; then
  pass "symlinked SYSTEM_SRC and APEX_RUNTIME_SRC do not create chroot target dirs"
else
  fail "symlinked SYSTEM_SRC and APEX_RUNTIME_SRC do not create chroot target dirs" "target dir was created"
fi
teardown_case

# 18e. Absent BATTERY_SYSFS_SRC skips fallback with 0 mount attempts when full sysfs fails
setup_case "battery_sysfs_absent_skips_fallback"
BAT_SRC="$CASE_DIR/absent_battery_sysfs"
BAT_DST="$CH/sys/class/power_supply/battery"
BATTERY_SYSFS_SRC="$BAT_SRC"
BATTERY_SYSFS_DST="$BAT_DST"
SYSTEM_SRC="$CASE_DIR/absent_system"
APEX_RUNTIME_SRC="$CASE_DIR/absent_apex"
WIFI_SOCKETS_VENDOR_SRC="$CASE_DIR/absent_vendor_wifi"
WIFI_SOCKETS_LEGACY_SRC="$CASE_DIR/absent_legacy_wifi"
WIFISCAN_PKG_DIR="$CASE_DIR/absent_wifiscan"
cat > "$MOCK_BIN/mount" <<EOF
#!/bin/sh
for _arg in "\$@"; do _tgt="\$_arg"; done
printf '%s\n' "\$*" >> "$STATE_DIR/mount.log"
if [ "\$_tgt" = "$CH/sys" ]; then
  printf 'EPERM: sysfs blocked\n' >&2
  exit 32
fi
printf 'mock %s mock rw 0 0\n' "\$_tgt" >> "$PROC_MOUNTS"
exit 0
EOF
chmod 755 "$MOCK_BIN/mount"

if prep; then
  pass "prep() returns 0 when full sysfs fails and BATTERY_SYSFS_SRC is absent"
else
  fail "prep() returns 0 when full sysfs fails and BATTERY_SYSFS_SRC is absent" "returned non-zero: $MOUNT_ERR"
fi
assert_not_contains "absent BATTERY_SYSFS_SRC performs 0 mount attempts" "$BAT_DST" "$(cat "$STATE_DIR/mount.log")"
if [ ! -e "$BAT_DST" ]; then
  pass "absent BATTERY_SYSFS_SRC does not create battery target dir"
else
  fail "absent BATTERY_SYSFS_SRC does not create battery target dir" "target dir was created"
fi
teardown_case

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
