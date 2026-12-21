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

# 8. End-to-end invocation of boot/stage2-service.sh on a clean EDGE_CORE_DIR
E2E_ROOT="$TMPDIR_ROOT/e2e"
E2E_BIN="$E2E_ROOT/bin"
E2E_EDGE="$E2E_ROOT/edge-core"
E2E_CH="$E2E_ROOT/chroot"
E2E_DECK="$E2E_CH/root/deck"
E2E_MOUNTS="$E2E_ROOT/mounts"
E2E_TCP="$E2E_ROOT/tcp"
E2E_KMSG="$E2E_ROOT/kmsg"
E2E_LIB="$E2E_ROOT/99-deck-stub.sh"
mkdir -p "$E2E_BIN" "$E2E_EDGE" "$E2E_CH/proc" "$E2E_CH/dev/pts" "$E2E_DECK/lte" "$E2E_DECK/logs"
chmod 700 "$E2E_EDGE" "$E2E_CH" "$E2E_DECK" "$E2E_DECK/lte" "$E2E_DECK/logs"
: > "$E2E_KMSG"
: > "$E2E_DECK/logs/deck.log"
chmod 600 "$E2E_DECK/logs/deck.log"
for _f in lte/lte_watch.py rf_collector.py rf_watchdog.py usb_pull.py lte_decode.py rndis_keep.py launch_keep.sh; do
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
write_boot_health() { return 0; }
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
cat > "$E2E_BIN/chroot" <<'EOF'
#!/bin/sh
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

PATH="$E2E_BIN:$PATH" \
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$E2E_EDGE" \
  STAGE2_HEALTH_FILE="$E2E_EDGE/stage2-health.state" \
  STAGE2_DECK_LOG="$E2E_DECK/logs/deck.log" \
  DECK_BOOT_LIB="$E2E_LIB" \
  CH="$E2E_CH" \
  KMSG="$E2E_KMSG" \
  PROC_MOUNTS="$E2E_MOUNTS" \
  PROC_NET_TCP="$E2E_TCP" \
  PROC_NET_TCP6="" \
  WIFI_SOCKETS_SRC="$E2E_ROOT/missing_wifi" \
  WIFI_SOCKETS_DST="$E2E_CH/data/misc/wifi/sockets" \
  sh "$REPO_ROOT/boot/stage2-service.sh" >/dev/null 2>&1

if [ -f "$E2E_EDGE/usb_pull_token" ] && [ ! -L "$E2E_EDGE/usb_pull_token" ]; then
  pass "stage2-service.sh end-to-end creates usb_pull_token on clean edge-core"
else
  fail "stage2-service.sh end-to-end creates usb_pull_token on clean edge-core" "file missing"
fi
assert_eq "stage2-service.sh end-to-end token mode is 600" "600" "$(get_mode "$E2E_EDGE/usb_pull_token")"
E2E_TOK1=$(tr -d '\r\n' < "$E2E_EDGE/usb_pull_token")
assert_eq "stage2-service.sh end-to-end token length is 64" "64" "${#E2E_TOK1}"

# Second run must preserve the provisioned token
PATH="$E2E_BIN:$PATH" \
  STAGE2_NO_EXEC_LOG=1 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$E2E_EDGE" \
  STAGE2_HEALTH_FILE="$E2E_EDGE/stage2-health.state" \
  STAGE2_DECK_LOG="$E2E_DECK/logs/deck.log" \
  DECK_BOOT_LIB="$E2E_LIB" \
  CH="$E2E_CH" \
  KMSG="$E2E_KMSG" \
  PROC_MOUNTS="$E2E_MOUNTS" \
  PROC_NET_TCP="$E2E_TCP" \
  PROC_NET_TCP6="" \
  WIFI_SOCKETS_SRC="$E2E_ROOT/missing_wifi" \
  WIFI_SOCKETS_DST="$E2E_CH/data/misc/wifi/sockets" \
  sh "$REPO_ROOT/boot/stage2-service.sh" >/dev/null 2>&1

E2E_TOK2=$(tr -d '\r\n' < "$E2E_EDGE/usb_pull_token")
assert_eq "stage2-service.sh end-to-end preserves existing token" "$E2E_TOK1" "$E2E_TOK2"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
