#!/bin/sh
# POSIX shell tests for boot/stage2-service.sh USB pull token auto-provisioning.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/usb_pull_provision_test.XXXXXX") || {
  printf 'FAIL: could not create temp dir\n' >&2
  exit 1
}
trap 'rm -rf "$TMPDIR_ROOT"' EXIT INT TERM

CURRENT_UID=$(id -u)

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
  if [ "$_actual" = "$_expected" ]; then
    pass "$_name"
  else
    fail "$_name" "expected '$_expected', got '$_actual'"
  fi
}

get_mode() {
  stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1" 2>/dev/null
}

# 1. Strict POSIX sh -n syntax check
if sh -n "$REPO_ROOT/boot/stage2-service.sh"; then
  pass "boot/stage2-service.sh passes sh -n syntax check"
else
  fail "boot/stage2-service.sh passes sh -n syntax check" "syntax error"
fi

# Source stage2-service.sh library helpers
DECK_STAGE2_LIB_ONLY=1
KMSG="$TMPDIR_ROOT/kmsg"
: > "$KMSG"
# shellcheck source=../boot/stage2-service.sh
. "$REPO_ROOT/boot/stage2-service.sh"

# 2. Clean EDGE_CORE_DIR creates 0600 64-char hex token
CLEAN_DIR="$TMPDIR_ROOT/clean/edge-core"
mkdir -p "$CLEAN_DIR"
chmod 700 "$CLEAN_DIR"
TOK_FILE="$CLEAN_DIR/usb_pull_token"

if _s2_provision_usb_pull_token "$TOK_FILE" "$CURRENT_UID" >/dev/null 2>&1; then
  pass "provisions usb_pull_token on clean edge-core directory"
else
  fail "provisions usb_pull_token on clean edge-core directory" "non-zero exit"
fi

if [ -f "$TOK_FILE" ] && [ ! -L "$TOK_FILE" ]; then
  pass "usb_pull_token is a regular file"
else
  fail "usb_pull_token is a regular file" "missing or symlink"
fi

TOK_MODE=$(get_mode "$TOK_FILE")
assert_eq "usb_pull_token mode is 600" "600" "$TOK_MODE"

TOK_VAL=$(tr -d '\r\n' < "$TOK_FILE")
assert_eq "usb_pull_token is 64 hex chars (32 bytes)" "64" "${#TOK_VAL}"
case "$TOK_VAL" in
  ''|*[!0-9a-fA-F]*)
    fail "usb_pull_token contains only hex characters" "got non-hex value"
    ;;
  *)
    pass "usb_pull_token contains only hex characters"
    ;;
esac

# 3. Re-running does not overwrite existing token
if _s2_provision_usb_pull_token "$TOK_FILE" "$CURRENT_UID" >/dev/null 2>&1; then
  pass "re-running provisioning succeeds when token exists"
else
  fail "re-running provisioning succeeds when token exists" "non-zero exit"
fi

TOK_VAL_AFTER=$(tr -d '\r\n' < "$TOK_FILE")
assert_eq "existing usb_pull_token is not overwritten" "$TOK_VAL" "$TOK_VAL_AFTER"

# 4. Provisioned token is accepted by deck/usb_pull.py load_token()
PY_TOK=$(USB_PULL_TOKEN="" python3 -c "
import sys
sys.path.insert(0, '$REPO_ROOT/deck')
import usb_pull
print(usb_pull.load_token(token_file='$TOK_FILE', require_root_owner=False) or '')
")
assert_eq "deck/usb_pull.py load_token() accepts provisioned token" "$TOK_VAL" "$PY_TOK"

# 5. Missing parent directory is created with 0700 and token provisioned
NEW_PARENT="$TMPDIR_ROOT/new_parent/edge-core"
NEW_TOK="$NEW_PARENT/usb_pull_token"
if _s2_provision_usb_pull_token "$NEW_TOK" "$CURRENT_UID" >/dev/null 2>&1; then
  pass "creates missing edge-core dir and provisions token"
else
  fail "creates missing edge-core dir and provisions token" "non-zero exit"
fi
assert_eq "created edge-core dir mode is 700" "700" "$(get_mode "$NEW_PARENT")"
assert_eq "created token mode is 600" "600" "$(get_mode "$NEW_TOK")"

# 6. Symlink at token path is refused fail-closed
SYM_DIR="$TMPDIR_ROOT/sym/edge-core"
mkdir -p "$SYM_DIR"
chmod 700 "$SYM_DIR"
DECOY="$TMPDIR_ROOT/decoy_target"
printf 'keep-me\n' > "$DECOY"
ln -s "$DECOY" "$SYM_DIR/usb_pull_token"
if _s2_provision_usb_pull_token "$SYM_DIR/usb_pull_token" "$CURRENT_UID" >/dev/null 2>&1; then
  fail "refuses symlink at usb_pull_token" "unexpectedly succeeded"
else
  pass "refuses symlink at usb_pull_token"
fi
assert_eq "symlink target untouched" "keep-me" "$(tr -d '\r\n' < "$DECOY")"

# 7. Group/world-writable parent directory is refused fail-closed
BAD_DIR="$TMPDIR_ROOT/bad_dir/edge-core"
mkdir -p "$BAD_DIR"
chmod 777 "$BAD_DIR"
if _s2_provision_usb_pull_token "$BAD_DIR/usb_pull_token" "$CURRENT_UID" >/dev/null 2>&1; then
  fail "refuses group/world-writable edge-core dir" "unexpectedly succeeded"
else
  pass "refuses group/world-writable edge-core dir"
fi
if [ ! -e "$BAD_DIR/usb_pull_token" ]; then
  pass "no token created in untrusted parent dir"
else
  fail "no token created in untrusted parent dir" "file exists"
fi

# 8. Valid existing 0400 token is accepted and preserved
RO_DIR="$TMPDIR_ROOT/ro/edge-core"
mkdir -p "$RO_DIR"
chmod 700 "$RO_DIR"
RO_TOK="$RO_DIR/usb_pull_token"
printf 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n' > "$RO_TOK"
chmod 400 "$RO_TOK"
if _s2_provision_usb_pull_token "$RO_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "accepts existing valid 0400 usb_pull_token"
else
  fail "accepts existing valid 0400 usb_pull_token" "unexpectedly failed"
fi
assert_eq "existing 0400 token content preserved" "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" "$(tr -d '\r\n' < "$RO_TOK")"

# 9. Drifted permissions (0644, 0640, 0604) on existing token are refused fail-closed
for _bad_mode in 644 640 604; do
  DRIFT_DIR="$TMPDIR_ROOT/drift_${_bad_mode}/edge-core"
  mkdir -p "$DRIFT_DIR"
  chmod 700 "$DRIFT_DIR"
  DRIFT_TOK="$DRIFT_DIR/usb_pull_token"
  printf 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n' > "$DRIFT_TOK"
  chmod "$_bad_mode" "$DRIFT_TOK"
  DRIFT_OUT=$(_s2_provision_usb_pull_token "$DRIFT_TOK" "$CURRENT_UID" "" 2>&1)
  DRIFT_RC=$?
  if [ "$DRIFT_RC" -ne 0 ]; then
    pass "refuses drifted mode $_bad_mode existing usb_pull_token"
  else
    fail "refuses drifted mode $_bad_mode existing usb_pull_token" "unexpectedly returned 0"
  fi
  case "$DRIFT_OUT" in
    *"WARN:"*"unsafe mode"*)
      pass "logs warning for drifted mode $_bad_mode token"
      ;;
    *)
      fail "logs warning for drifted mode $_bad_mode token" "got: $DRIFT_OUT"
      ;;
  esac
done

# 10. Wrong owner UID on existing token is refused fail-closed
WRONG_UID=$((CURRENT_UID + 1))
OWNER_DIR="$TMPDIR_ROOT/owner/edge-core"
mkdir -p "$OWNER_DIR"
chmod 700 "$OWNER_DIR"
OWNER_TOK="$OWNER_DIR/usb_pull_token"
printf 'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc\n' > "$OWNER_TOK"
chmod 600 "$OWNER_TOK"
OWNER_OUT=$(_s2_provision_usb_pull_token "$OWNER_TOK" "$WRONG_UID" "" 2>&1)
OWNER_RC=$?
if [ "$OWNER_RC" -ne 0 ]; then
  pass "refuses existing usb_pull_token with wrong owner uid"
else
  fail "refuses existing usb_pull_token with wrong owner uid" "unexpectedly returned 0"
fi
case "$OWNER_OUT" in
  *"WARN:"*"owned by uid"*)
    pass "logs warning for wrong owner uid"
    ;;
  *)
    fail "logs warning for wrong owner uid" "got: $OWNER_OUT"
    ;;
esac

# 11. Empty and whitespace-only existing token files are refused fail-closed
EMPTY_DIR="$TMPDIR_ROOT/empty/edge-core"
mkdir -p "$EMPTY_DIR"
chmod 700 "$EMPTY_DIR"
EMPTY_TOK="$EMPTY_DIR/usb_pull_token"
: > "$EMPTY_TOK"
chmod 600 "$EMPTY_TOK"
EMPTY_OUT=$(_s2_provision_usb_pull_token "$EMPTY_TOK" "$CURRENT_UID" "" 2>&1)
EMPTY_RC=$?
if [ "$EMPTY_RC" -ne 0 ]; then
  pass "refuses empty existing usb_pull_token"
else
  fail "refuses empty existing usb_pull_token" "unexpectedly returned 0"
fi
case "$EMPTY_OUT" in
  *"WARN:"*"empty"*)
    pass "logs warning for empty existing usb_pull_token"
    ;;
  *)
    fail "logs warning for empty existing usb_pull_token" "got: $EMPTY_OUT"
    ;;
esac

WS_TOK="$EMPTY_DIR/usb_pull_token_ws"
printf '   \n\t \n' > "$WS_TOK"
chmod 600 "$WS_TOK"
if _s2_provision_usb_pull_token "$WS_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  fail "refuses whitespace-only existing usb_pull_token" "unexpectedly returned 0"
else
  pass "refuses whitespace-only existing usb_pull_token"
fi

# 12. Symlink parent directory is refused fail-closed
SYM_PARENT_REAL="$TMPDIR_ROOT/sym_parent_real"
mkdir -p "$SYM_PARENT_REAL"
chmod 700 "$SYM_PARENT_REAL"
SYM_PARENT_LINK="$TMPDIR_ROOT/sym_parent_link"
ln -s "$SYM_PARENT_REAL" "$SYM_PARENT_LINK"
if _s2_provision_usb_pull_token "$SYM_PARENT_LINK/usb_pull_token" "$CURRENT_UID" "" >/dev/null 2>&1; then
  fail "refuses symlink parent directory" "unexpectedly succeeded"
else
  pass "refuses symlink parent directory"
fi
if [ ! -e "$SYM_PARENT_REAL/usb_pull_token" ]; then
  pass "no token created through symlink parent directory"
else
  fail "no token created through symlink parent directory" "file exists"
fi

# 13. One-time host-to-chroot migration from valid 0600 and 0400 host tokens
MIG_HOST_DIR="$TMPDIR_ROOT/mig/host_edge"
MIG_CH_DIR="$TMPDIR_ROOT/mig/chroot/data/adb/edge-core"
mkdir -p "$MIG_HOST_DIR"
chmod 700 "$MIG_HOST_DIR"
MIG_SECRET="0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
printf '%s\n' "$MIG_SECRET" > "$MIG_HOST_DIR/usb_pull_token"
chmod 400 "$MIG_HOST_DIR/usb_pull_token"
MIG_CH_TOK="$MIG_CH_DIR/usb_pull_token"
if _s2_provision_usb_pull_token "$MIG_CH_TOK" "$CURRENT_UID" "$MIG_HOST_DIR/usb_pull_token" >/dev/null 2>&1; then
  pass "migrates valid 0400 host token into chroot"
else
  fail "migrates valid 0400 host token into chroot" "non-zero exit"
fi
assert_eq "migrated chroot token mode is 600" "600" "$(get_mode "$MIG_CH_TOK")"
assert_eq "migrated chroot token preserves exact host secret" "$MIG_SECRET" "$(tr -d '\r\n' < "$MIG_CH_TOK")"

# Untrusted host token (0644) must NOT be migrated; fresh secret is generated instead
BAD_MIG_HOST_DIR="$TMPDIR_ROOT/bad_mig/host_edge"
BAD_MIG_CH_TOK="$TMPDIR_ROOT/bad_mig/chroot/data/adb/edge-core/usb_pull_token"
mkdir -p "$BAD_MIG_HOST_DIR"
chmod 700 "$BAD_MIG_HOST_DIR"
BAD_MIG_SECRET="dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
printf '%s\n' "$BAD_MIG_SECRET" > "$BAD_MIG_HOST_DIR/usb_pull_token"
chmod 644 "$BAD_MIG_HOST_DIR/usb_pull_token"
BAD_MIG_OUT=$(_s2_provision_usb_pull_token "$BAD_MIG_CH_TOK" "$CURRENT_UID" "$BAD_MIG_HOST_DIR/usb_pull_token" 2>&1)
BAD_MIG_RC=$?
if [ "$BAD_MIG_RC" -eq 0 ]; then
  pass "provisions fresh chroot token when legacy host token is untrusted"
else
  fail "provisions fresh chroot token when legacy host token is untrusted" "non-zero exit"
fi
BAD_MIG_ACTUAL=$(tr -d '\r\n' < "$BAD_MIG_CH_TOK")
if [ "$BAD_MIG_ACTUAL" != "$BAD_MIG_SECRET" ] && [ "${#BAD_MIG_ACTUAL}" -eq 64 ]; then
  pass "does not copy untrusted 0644 legacy host token secret"
else
  fail "does not copy untrusted 0644 legacy host token secret" "got '$BAD_MIG_ACTUAL'"
fi
case "$BAD_MIG_OUT" in
  *"WARN: ignoring untrusted legacy usb_pull_token"*)
    pass "logs warning when ignoring untrusted legacy host token"
    ;;
  *)
    fail "logs warning when ignoring untrusted legacy host token" "got: $BAD_MIG_OUT"
    ;;
esac

# 14. End-to-end invocation of boot/stage2-service.sh on a clean chroot
E2E_ROOT="$TMPDIR_ROOT/e2e"
E2E_BIN="$E2E_ROOT/bin"
E2E_EDGE="$E2E_ROOT/edge-core"
E2E_CH="$E2E_ROOT/chroot"
E2E_DECK="$E2E_CH/root/deck"
E2E_MOUNTS="$E2E_ROOT/mounts"
E2E_TCP="$E2E_ROOT/tcp"
E2E_KMSG="$E2E_ROOT/kmsg"
E2E_LIB="$E2E_ROOT/99-deck-stub.sh"
E2E_CHROOT_LOG="$E2E_ROOT/chroot_launch.log"
mkdir -p "$E2E_BIN" "$E2E_EDGE" "$E2E_CH/proc" "$E2E_CH/dev/pts" "$E2E_DECK/lte" "$E2E_DECK/logs"
chmod 700 "$E2E_EDGE" "$E2E_CH" "$E2E_DECK" "$E2E_DECK/lte" "$E2E_DECK/logs"
: > "$E2E_KMSG"
: > "$E2E_DECK/logs/deck.log"
: > "$E2E_CHROOT_LOG"
chmod 600 "$E2E_DECK/logs/deck.log"
for _f in lte/lte_watch.py rf_collector.py rf_watchdog.py usb_pull.py lte_decode.py launch_keep.sh; do
  printf '#!/bin/sh\n' > "$E2E_DECK/$_f"
  chmod 700 "$E2E_DECK/$_f"
done
printf 'proc %s/proc proc rw 0 0\ndev %s/dev tmpfs rw 0 0\ndevpts %s/dev/pts devpts rw 0 0\n' \
  "$E2E_CH" "$E2E_CH" "$E2E_CH" > "$E2E_MOUNTS"
printf '  sl  local_address rem_address   st\n   0: 0100007F:20D0 00000000:0000 0A\n' > "$E2E_TCP"
cat > "$E2E_LIB" <<'EOF'
verify_chroot_paths() { return 0; }
verify_trusted_dir() { return 0; }
verify_trusted_log() { return 0; }
verify_trusted_script() { return 0; }
is_mounted() { return 0; }
mount_with_retry() { return 0; }
write_boot_health() {
  _wbh_phase="${1:-unknown}"
  _wbh_status="${2:-UNKNOWN}"
  _wbh_failures="${3:-0}"
  _wbh_reason="${4:-none}"
  _wbh_file="${6:-${STAGE2_HEALTH_FILE:-}}"
  [ -n "$_wbh_file" ] || return 1
  printf 'phase=%s\nstatus=%s\nconsecutive_failures=%s\nlast_error=%s\n' \
    "$_wbh_phase" "$_wbh_status" "$_wbh_failures" "$_wbh_reason" > "$_wbh_file"
}
EOF
chmod 700 "$E2E_LIB"

REAL_STAT=$(command -v stat)
cat > "$E2E_BIN/stat" <<EOF
#!/bin/sh
if [ "\${1:-}" = "-c" ] && [ "\${2:-}" = "%u" ]; then
  echo 0
  exit 0
fi
exec "$REAL_STAT" "\$@"
EOF
cat > "$E2E_BIN/chroot" <<EOF
#!/bin/sh
_ch_root="\$1"
shift
case "\$*" in
  *usb_pull.py*)
    if [ -f "\$_ch_root/data/adb/edge-core/usb_pull_token" ]; then
      printf 'usb_pull_token_visible=1\n' >> "$E2E_CHROOT_LOG"
    else
      printf 'usb_pull_token_visible=0\n' >> "$E2E_CHROOT_LOG"
    fi
    ;;
esac
exit 0
EOF
cat > "$E2E_BIN/pgrep" <<'EOF'
#!/bin/sh
exit 1
EOF
cat > "$E2E_BIN/pkill" <<'EOF'
#!/bin/sh
exit 0
EOF
cat > "$E2E_BIN/am" <<'EOF'
#!/bin/sh
exit 0
EOF
chmod 755 "$E2E_BIN/stat" "$E2E_BIN/chroot" "$E2E_BIN/pgrep" "$E2E_BIN/pkill" "$E2E_BIN/am"

run_e2e_stage2() {
  _r_edge="$1"
  _r_ch="$2"
  PATH="$E2E_BIN:$PATH" \
    STAGE2_NO_EXEC_LOG=1 \
    STAGE2_WAIT_MAX_CYCLES=1 \
    STAGE2_WAIT_MAX_ATTEMPTS=1 \
    STAGE2_WAIT_INTERVAL=1 \
    EDGE_CORE_DIR="$_r_edge" \
    STAGE2_HEALTH_FILE="$_r_edge/stage2-health.state" \
    STAGE2_DECK_LOG="$_r_ch/root/deck/logs/deck.log" \
    DECK_BOOT_LIB="$E2E_LIB" \
    CH="$_r_ch" \
    KMSG="$E2E_KMSG" \
    PROC_MOUNTS="$E2E_MOUNTS" \
    PROC_NET_TCP="$E2E_TCP" \
    PROC_NET_TCP6="" \
    WIFI_SOCKETS_SRC="$E2E_ROOT/missing_wifi" \
    WIFI_SOCKETS_DST="$_r_ch/data/misc/wifi/sockets" \
    sh "$REPO_ROOT/boot/stage2-service.sh" >/dev/null 2>&1
}

run_e2e_stage2 "$E2E_EDGE" "$E2E_CH"

E2E_CH_TOK="$E2E_CH/data/adb/edge-core/usb_pull_token"
if [ -f "$E2E_CH_TOK" ] && [ ! -L "$E2E_CH_TOK" ]; then
  pass "stage2-service.sh end-to-end creates canonical chroot usb_pull_token"
else
  fail "stage2-service.sh end-to-end creates canonical chroot usb_pull_token" "file missing"
fi
if [ ! -e "$E2E_EDGE/usb_pull_token" ]; then
  pass "stage2-service.sh end-to-end does not write host edge-core usb_pull_token"
else
  fail "stage2-service.sh end-to-end does not write host edge-core usb_pull_token" "host file exists"
fi
assert_eq "stage2-service.sh end-to-end chroot token mode is 600" "600" "$(get_mode "$E2E_CH_TOK")"
E2E_TOK1=$(tr -d '\r\n' < "$E2E_CH_TOK")
assert_eq "stage2-service.sh end-to-end chroot token length is 64" "64" "${#E2E_TOK1}"

E2E_PY_TOK=$(USB_PULL_TOKEN="" python3 -c "
import sys
sys.path.insert(0, '$REPO_ROOT/deck')
import usb_pull
print(usb_pull.load_token(token_file='$E2E_CH_TOK', require_root_owner=False) or '')
")
assert_eq "deck/usb_pull.py load_token() reads E2E chroot token" "$E2E_TOK1" "$E2E_PY_TOK"

E2E_HEALTH1=$(cat "$E2E_EDGE/stage2-health.state" 2>/dev/null || true)
case "$E2E_HEALTH1" in
  *"status=HEALTHY"*)
    pass "stage2-service.sh records HEALTHY on clean chroot provisioning"
    ;;
  *)
    fail "stage2-service.sh records HEALTHY on clean chroot provisioning" "got: $E2E_HEALTH1"
    ;;
esac

# Wait briefly for backgrounded setsid chroot usb_pull launch to record visibility
sleep 1
if grep -q 'usb_pull_token_visible=1' "$E2E_CHROOT_LOG" 2>/dev/null; then
  pass "chroot usb_pull launch observes provisioned chroot token"
else
  fail "chroot usb_pull launch observes provisioned chroot token" "launch log: $(cat "$E2E_CHROOT_LOG" 2>/dev/null)"
fi

# Second run must preserve the provisioned chroot token and remain HEALTHY
run_e2e_stage2 "$E2E_EDGE" "$E2E_CH"
E2E_TOK2=$(tr -d '\r\n' < "$E2E_CH_TOK")
assert_eq "stage2-service.sh end-to-end preserves existing chroot token" "$E2E_TOK1" "$E2E_TOK2"
E2E_HEALTH2=$(cat "$E2E_EDGE/stage2-health.state" 2>/dev/null || true)
case "$E2E_HEALTH2" in
  *"status=HEALTHY"*)
    pass "stage2-service.sh remains HEALTHY on reboot with valid chroot token"
    ;;
  *)
    fail "stage2-service.sh remains HEALTHY on reboot with valid chroot token" "got: $E2E_HEALTH2"
    ;;
esac

# Drifted 0644 chroot token must mark stage2-health.state DEGRADED
chmod 644 "$E2E_CH_TOK"
run_e2e_stage2 "$E2E_EDGE" "$E2E_CH"
E2E_HEALTH_DRIFT=$(cat "$E2E_EDGE/stage2-health.state" 2>/dev/null || true)
case "$E2E_HEALTH_DRIFT" in
  *"status=DEGRADED"*"usb_pull_token"*)
    pass "stage2-service.sh records DEGRADED health on drifted 0644 chroot token"
    ;;
  *)
    fail "stage2-service.sh records DEGRADED health on drifted 0644 chroot token" "got: $E2E_HEALTH_DRIFT"
    ;;
esac

# E2E host-to-chroot one-time migration on clean chroot with existing host token
E2E_MIG_EDGE="$E2E_ROOT/mig_edge"
E2E_MIG_CH="$E2E_ROOT/mig_chroot"
mkdir -p "$E2E_MIG_EDGE" "$E2E_MIG_CH/proc" "$E2E_MIG_CH/dev/pts" "$E2E_MIG_CH/root/deck/lte" "$E2E_MIG_CH/root/deck/logs"
chmod 700 "$E2E_MIG_EDGE" "$E2E_MIG_CH" "$E2E_MIG_CH/root/deck" "$E2E_MIG_CH/root/deck/lte" "$E2E_MIG_CH/root/deck/logs"
: > "$E2E_MIG_CH/root/deck/logs/deck.log"
chmod 600 "$E2E_MIG_CH/root/deck/logs/deck.log"
for _f in lte/lte_watch.py rf_collector.py rf_watchdog.py usb_pull.py lte_decode.py launch_keep.sh; do
  printf '#!/bin/sh\n' > "$E2E_MIG_CH/root/deck/$_f"
  chmod 700 "$E2E_MIG_CH/root/deck/$_f"
done
E2E_HOST_SECRET="fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"
printf '%s\n' "$E2E_HOST_SECRET" > "$E2E_MIG_EDGE/usb_pull_token"
chmod 600 "$E2E_MIG_EDGE/usb_pull_token"
printf 'proc %s/proc proc rw 0 0\ndev %s/dev tmpfs rw 0 0\ndevpts %s/dev/pts devpts rw 0 0\n' \
  "$E2E_MIG_CH" "$E2E_MIG_CH" "$E2E_MIG_CH" > "$E2E_MOUNTS"

run_e2e_stage2 "$E2E_MIG_EDGE" "$E2E_MIG_CH"

E2E_MIG_CH_TOK="$E2E_MIG_CH/data/adb/edge-core/usb_pull_token"
assert_eq "stage2-service.sh E2E migrates host token to chroot with mode 600" "600" "$(get_mode "$E2E_MIG_CH_TOK")"
assert_eq "stage2-service.sh E2E migration preserves host secret" "$E2E_HOST_SECRET" "$(tr -d '\r\n' < "$E2E_MIG_CH_TOK")"
E2E_MIG_PY_TOK=$(USB_PULL_TOKEN="" python3 -c "
import sys
sys.path.insert(0, '$REPO_ROOT/deck')
import usb_pull
print(usb_pull.load_token(token_file='$E2E_MIG_CH_TOK', require_root_owner=False) or '')
")
assert_eq "deck/usb_pull.py load_token() reads E2E migrated chroot token" "$E2E_HOST_SECRET" "$E2E_MIG_PY_TOK"
E2E_MIG_HEALTH=$(cat "$E2E_MIG_EDGE/stage2-health.state" 2>/dev/null || true)
case "$E2E_MIG_HEALTH" in
  *"status=HEALTHY"*)
    pass "stage2-service.sh records HEALTHY after host-to-chroot migration"
    ;;
  *)
    fail "stage2-service.sh records HEALTHY after host-to-chroot migration" "got: $E2E_MIG_HEALTH"
    ;;
esac

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
