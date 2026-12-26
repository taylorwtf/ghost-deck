#!/bin/sh
# POSIX shell tests for Stage 1 (boot/99-deck.sh) and Stage 2 (boot/stage2-service.sh)
# USB pull token provisioning, legacy migration, and read-only chroot bind mounting.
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
WRONG_UID=$((CURRENT_UID + 1))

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

assert_contains() {
  _name="$1"
  _needle="$2"
  _haystack="$3"
  case "$_haystack" in
    *"$_needle"*) pass "$_name" ;;
    *) fail "$_name" "expected output to contain '$_needle'" ;;
  esac
}

get_mode() {
  stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1" 2>/dev/null
}

assert_valid_reprovisioned_token() {
  _avrt_name="$1"
  _avrt_file="$2"
  if [ -f "$_avrt_file" ] && [ ! -L "$_avrt_file" ]; then
    pass "$_avrt_name: regular non-symlink file"
  else
    fail "$_avrt_name: regular non-symlink file" "missing or symlink"
    return 1
  fi
  assert_eq "$_avrt_name: mode is 600" "600" "$(get_mode "$_avrt_file")"
  _avrt_val=$(tr -d '\r\n' < "$_avrt_file")
  assert_eq "$_avrt_name: 64 hex chars" "64" "${#_avrt_val}"
  case "$_avrt_val" in
    ''|*[!0-9a-fA-F]*)
      fail "$_avrt_name: hex characters only" "got non-hex value"
      ;;
    *)
      pass "$_avrt_name: hex characters only"
      ;;
  esac
  _avrt_py=$(USB_PULL_TOKEN="" python3 -c "
import sys
sys.path.insert(0, '$REPO_ROOT/deck')
import usb_pull
print(usb_pull.load_token(token_file='$_avrt_file', require_root_owner=False) or '')
")
  assert_eq "$_avrt_name: accepted by deck/usb_pull.py" "$_avrt_val" "$_avrt_py"
}

# ==============================================================================
# 1. Strict POSIX sh -n syntax checks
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

# Verify default TOKEN_FILE in deck/usb_pull.py matches dedicated directory path
DEFAULT_PY_TOKEN_FILE=$(USB_PULL_TOKEN_FILE="" python3 -c "
import os, sys
os.environ.pop('USB_PULL_TOKEN_FILE', None)
sys.path.insert(0, '$REPO_ROOT/deck')
import usb_pull
print(usb_pull.TOKEN_FILE)
")
assert_eq "deck/usb_pull.py default TOKEN_FILE uses dedicated usb-pull-auth dir" \
  "/data/adb/edge-core/usb-pull-auth/usb_pull_token" "$DEFAULT_PY_TOKEN_FILE"

# ==============================================================================
# 2. Standalone boot/stage2-service.sh provisioning tests
# ==============================================================================
DECK_STAGE2_LIB_ONLY=1
KMSG="$TMPDIR_ROOT/kmsg"
: > "$KMSG"
# shellcheck source=../boot/stage2-service.sh
. "$REPO_ROOT/boot/stage2-service.sh"

CLEAN_DIR="$TMPDIR_ROOT/clean/edge-core/usb-pull-auth"
mkdir -p "$CLEAN_DIR"
chmod 700 "$CLEAN_DIR"
TOK_FILE="$CLEAN_DIR/usb_pull_token"

if _s2_provision_usb_pull_token "$TOK_FILE" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "stage2 provisions usb_pull_token in clean usb-pull-auth directory"
else
  fail "stage2 provisions usb_pull_token in clean usb-pull-auth directory" "non-zero exit"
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

# Re-running does not overwrite existing token
if _s2_provision_usb_pull_token "$TOK_FILE" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "re-running stage2 provisioning succeeds when token exists"
else
  fail "re-running stage2 provisioning succeeds when token exists" "non-zero exit"
fi
TOK_VAL_AFTER=$(tr -d '\r\n' < "$TOK_FILE")
assert_eq "existing usb_pull_token is not overwritten" "$TOK_VAL" "$TOK_VAL_AFTER"

# Missing usb-pull-auth directory is created with 0700 and token provisioned
NEW_PARENT="$TMPDIR_ROOT/new_parent/edge-core/usb-pull-auth"
NEW_TOK="$NEW_PARENT/usb_pull_token"
if _s2_provision_usb_pull_token "$NEW_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "creates missing usb-pull-auth dir and provisions token"
else
  fail "creates missing usb-pull-auth dir and provisions token" "non-zero exit"
fi
assert_eq "created usb-pull-auth dir mode is 700" "700" "$(get_mode "$NEW_PARENT")"
assert_eq "created token mode is 600" "600" "$(get_mode "$NEW_TOK")"

# Symlink at token path is refused fail-closed
SYM_DIR="$TMPDIR_ROOT/sym/edge-core/usb-pull-auth"
mkdir -p "$SYM_DIR"
chmod 700 "$SYM_DIR"
DECOY="$TMPDIR_ROOT/decoy_target"
printf 'keep-me\n' > "$DECOY"
ln -s "$DECOY" "$SYM_DIR/usb_pull_token"
if _s2_provision_usb_pull_token "$SYM_DIR/usb_pull_token" "$CURRENT_UID" "" >/dev/null 2>&1; then
  fail "refuses symlink at usb_pull_token" "unexpectedly succeeded"
else
  pass "refuses symlink at usb_pull_token"
fi
assert_eq "symlink target untouched" "keep-me" "$(tr -d '\r\n' < "$DECOY")"

# Group/world-writable parent directory is refused fail-closed
BAD_DIR="$TMPDIR_ROOT/bad_dir/edge-core/usb-pull-auth"
mkdir -p "$BAD_DIR"
chmod 777 "$BAD_DIR"
if _s2_provision_usb_pull_token "$BAD_DIR/usb_pull_token" "$CURRENT_UID" "" >/dev/null 2>&1; then
  fail "refuses group/world-writable usb-pull-auth dir" "unexpectedly succeeded"
else
  pass "refuses group/world-writable usb-pull-auth dir"
fi
if [ ! -e "$BAD_DIR/usb_pull_token" ]; then
  pass "no token created in untrusted parent dir"
else
  fail "no token created in untrusted parent dir" "file exists"
fi

# Existing group/world-accessible token file is refused fail-closed
BAD_TOK_DIR="$TMPDIR_ROOT/bad_tok/edge-core/usb-pull-auth"
mkdir -p "$BAD_TOK_DIR"
chmod 700 "$BAD_TOK_DIR"
printf '%s\n' "$TOK_VAL" > "$BAD_TOK_DIR/usb_pull_token"
chmod 644 "$BAD_TOK_DIR/usb_pull_token"
if _s2_provision_usb_pull_token "$BAD_TOK_DIR/usb_pull_token" "$CURRENT_UID" "" >/dev/null 2>&1; then
  fail "refuses group/world-readable existing token file (0644)" "unexpectedly succeeded"
else
  pass "refuses group/world-readable existing token file (0644)"
fi

# Wrong uid is refused fail-closed
if _s2_provision_usb_pull_token "$TOK_FILE" "$WRONG_UID" "" >/dev/null 2>&1; then
  fail "refuses token file with non-matching uid" "unexpectedly succeeded"
else
  pass "refuses token file with non-matching uid"
fi

# 2b. Stage 2 malformed token recovery, boundary validation, and whitespace-only legacy rejection
# 0-byte 0600 token is detected as malformed and atomically re-provisioned
S2_EMPTY_DIR="$TMPDIR_ROOT/s2_empty/usb-pull-auth"
mkdir -p "$S2_EMPTY_DIR"
chmod 700 "$S2_EMPTY_DIR"
S2_EMPTY_TOK="$S2_EMPTY_DIR/usb_pull_token"
: > "$S2_EMPTY_TOK"
chmod 600 "$S2_EMPTY_TOK"
if _s2_verify_trusted_token_file "$S2_EMPTY_TOK" "$CURRENT_UID"; then
  fail "stage2 _s2_verify_trusted_token_file rejects 0-byte token" "unexpectedly succeeded"
else
  pass "stage2 _s2_verify_trusted_token_file rejects 0-byte token"
fi
: > "$KMSG"
if _s2_provision_usb_pull_token "$S2_EMPTY_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "stage2 re-provisions 0-byte 0600 token"
else
  fail "stage2 re-provisions 0-byte 0600 token" "non-zero exit"
fi
assert_contains "stage2 logs warning for 0-byte token" "WARN: existing usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "stage2 0-byte recovery" "$S2_EMPTY_TOK"

# Whitespace-only 0600 token is detected as malformed and atomically re-provisioned
S2_WS_DIR="$TMPDIR_ROOT/s2_ws/usb-pull-auth"
mkdir -p "$S2_WS_DIR"
chmod 700 "$S2_WS_DIR"
S2_WS_TOK="$S2_WS_DIR/usb_pull_token"
printf ' \t\r\n  \t\n' > "$S2_WS_TOK"
chmod 600 "$S2_WS_TOK"
if _s2_verify_trusted_token_file "$S2_WS_TOK" "$CURRENT_UID"; then
  fail "stage2 _s2_verify_trusted_token_file rejects whitespace-only token" "unexpectedly succeeded"
else
  pass "stage2 _s2_verify_trusted_token_file rejects whitespace-only token"
fi
: > "$KMSG"
if _s2_provision_usb_pull_token "$S2_WS_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "stage2 re-provisions whitespace-only 0600 token"
else
  fail "stage2 re-provisions whitespace-only 0600 token" "non-zero exit"
fi
assert_contains "stage2 logs warning for whitespace-only token" "WARN: existing usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "stage2 whitespace-only recovery" "$S2_WS_TOK"

# 4097-byte 0600 token is detected as oversized and atomically re-provisioned
S2_BIG_DIR="$TMPDIR_ROOT/s2_big/usb-pull-auth"
mkdir -p "$S2_BIG_DIR"
chmod 700 "$S2_BIG_DIR"
S2_BIG_TOK="$S2_BIG_DIR/usb_pull_token"
python3 -c "open('$S2_BIG_TOK', 'wb').write(b'a' * 4097)"
chmod 600 "$S2_BIG_TOK"
if _s2_verify_trusted_token_file "$S2_BIG_TOK" "$CURRENT_UID"; then
  fail "stage2 _s2_verify_trusted_token_file rejects 4097-byte token" "unexpectedly succeeded"
else
  pass "stage2 _s2_verify_trusted_token_file rejects 4097-byte token"
fi
: > "$KMSG"
if _s2_provision_usb_pull_token "$S2_BIG_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "stage2 re-provisions 4097-byte 0600 token"
else
  fail "stage2 re-provisions 4097-byte 0600 token" "non-zero exit"
fi
assert_contains "stage2 logs warning for 4097-byte token" "WARN: existing usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "stage2 4097-byte recovery" "$S2_BIG_TOK"

# Exact 4096-byte 0600 token is valid and preserved untouched
S2_MAX_DIR="$TMPDIR_ROOT/s2_max/usb-pull-auth"
mkdir -p "$S2_MAX_DIR"
chmod 700 "$S2_MAX_DIR"
S2_MAX_TOK="$S2_MAX_DIR/usb_pull_token"
python3 -c "open('$S2_MAX_TOK', 'wb').write(b'b' * 4096)"
chmod 600 "$S2_MAX_TOK"
: > "$KMSG"
if _s2_provision_usb_pull_token "$S2_MAX_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "stage2 preserves exact 4096-byte 0600 token"
else
  fail "stage2 preserves exact 4096-byte 0600 token" "non-zero exit"
fi
assert_eq "stage2 4096-byte token size unchanged" "4096" "$(get_size "$S2_MAX_TOK")"
S2_MAX_PY_LEN=$(USB_PULL_TOKEN="" python3 -c "
import sys; sys.path.insert(0, '$REPO_ROOT/deck'); import usb_pull
t = usb_pull.load_token(token_file='$S2_MAX_TOK', require_root_owner=False)
print(len(t) if t else 0)
")
assert_eq "stage2 4096-byte token accepted by deck/usb_pull.py" "4096" "$S2_MAX_PY_LEN"

# Whitespace-only 0600 legacy token is ignored and fresh token generated in Stage 2
S2_WS_LEG_EDGE="$TMPDIR_ROOT/s2_ws_leg/edge-core"
mkdir -p "$S2_WS_LEG_EDGE"
chmod 700 "$S2_WS_LEG_EDGE"
printf '  \t \r\n' > "$S2_WS_LEG_EDGE/usb_pull_token"
chmod 600 "$S2_WS_LEG_EDGE/usb_pull_token"
S2_WS_LEG_NEW="$S2_WS_LEG_EDGE/usb-pull-auth/usb_pull_token"
: > "$KMSG"
if _s2_provision_usb_pull_token "$S2_WS_LEG_NEW" "$CURRENT_UID" "$S2_WS_LEG_EDGE/usb_pull_token" >/dev/null 2>&1; then
  pass "stage2 ignores whitespace-only legacy token and generates fresh secret"
else
  fail "stage2 ignores whitespace-only legacy token and generates fresh secret" "non-zero exit"
fi
assert_contains "stage2 logs warning for whitespace-only legacy token" "WARN: ignoring legacy usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "stage2 whitespace-only legacy fallback" "$S2_WS_LEG_NEW"

# Untrusted malformed files still fail closed without being overwritten in Stage 2
S2_BADMODE_EMPTY_DIR="$TMPDIR_ROOT/s2_badmode_empty/usb-pull-auth"
mkdir -p "$S2_BADMODE_EMPTY_DIR"
chmod 700 "$S2_BADMODE_EMPTY_DIR"
S2_BADMODE_EMPTY_TOK="$S2_BADMODE_EMPTY_DIR/usb_pull_token"
: > "$S2_BADMODE_EMPTY_TOK"
chmod 644 "$S2_BADMODE_EMPTY_TOK"
if _s2_provision_usb_pull_token "$S2_BADMODE_EMPTY_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  fail "stage2 refuses 0-byte 0644 token file fail-closed" "unexpectedly succeeded"
else
  pass "stage2 refuses 0-byte 0644 token file fail-closed"
fi
assert_eq "stage2 0-byte 0644 token file remains untouched (0 bytes)" "0" "$(get_size "$S2_BADMODE_EMPTY_TOK")"

S2_WRONGUID_EMPTY_DIR="$TMPDIR_ROOT/s2_wronguid_empty/usb-pull-auth"
mkdir -p "$S2_WRONGUID_EMPTY_DIR"
chmod 700 "$S2_WRONGUID_EMPTY_DIR"
S2_WRONGUID_EMPTY_TOK="$S2_WRONGUID_EMPTY_DIR/usb_pull_token"
: > "$S2_WRONGUID_EMPTY_TOK"
chmod 600 "$S2_WRONGUID_EMPTY_TOK"
if _s2_provision_usb_pull_token "$S2_WRONGUID_EMPTY_TOK" "$WRONG_UID" "" >/dev/null 2>&1; then
  fail "stage2 refuses 0-byte wrong-uid token file fail-closed" "unexpectedly succeeded"
else
  pass "stage2 refuses 0-byte wrong-uid token file fail-closed"
fi
assert_eq "stage2 0-byte wrong-uid token file remains untouched (0 bytes)" "0" "$(get_size "$S2_WRONGUID_EMPTY_TOK")"

# 2c. Stage 2 non-UTF-8, NUL, and control byte rejection & recovery
# Non-UTF-8 bytes (\xff\xfe\xfd\n) in 0600 token file are rejected and atomically re-provisioned
S2_NONUTF8_DIR="$TMPDIR_ROOT/s2_nonutf8/usb-pull-auth"
mkdir -p "$S2_NONUTF8_DIR"
chmod 700 "$S2_NONUTF8_DIR"
S2_NONUTF8_TOK="$S2_NONUTF8_DIR/usb_pull_token"
python3 -c "open('$S2_NONUTF8_TOK', 'wb').write(b'\xff\xfe\xfd\n')"
chmod 600 "$S2_NONUTF8_TOK"
if _s2_verify_trusted_token_file "$S2_NONUTF8_TOK" "$CURRENT_UID"; then
  fail "stage2 _s2_verify_trusted_token_file rejects non-UTF-8 bytes" "unexpectedly succeeded"
else
  pass "stage2 _s2_verify_trusted_token_file rejects non-UTF-8 bytes"
fi
assert_contains "stage2 TRUST_ERR explains non-ASCII/control rejection" "non-ASCII or control bytes" "$TRUST_ERR"
: > "$KMSG"
if _s2_provision_usb_pull_token "$S2_NONUTF8_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "stage2 re-provisions non-UTF-8 0600 token"
else
  fail "stage2 re-provisions non-UTF-8 0600 token" "non-zero exit"
fi
assert_contains "stage2 logs warning for non-UTF-8 token" "WARN: existing usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "stage2 non-UTF-8 recovery" "$S2_NONUTF8_TOK"

# Embedded NUL byte in 0600 token file is rejected and atomically re-provisioned
S2_NUL_DIR="$TMPDIR_ROOT/s2_nul/usb-pull-auth"
mkdir -p "$S2_NUL_DIR"
chmod 700 "$S2_NUL_DIR"
S2_NUL_TOK="$S2_NUL_DIR/usb_pull_token"
python3 -c "open('$S2_NUL_TOK', 'wb').write(b'abc\x00def\n')"
chmod 600 "$S2_NUL_TOK"
if _s2_verify_trusted_token_file "$S2_NUL_TOK" "$CURRENT_UID"; then
  fail "stage2 _s2_verify_trusted_token_file rejects embedded NUL byte" "unexpectedly succeeded"
else
  pass "stage2 _s2_verify_trusted_token_file rejects embedded NUL byte"
fi
: > "$KMSG"
if _s2_provision_usb_pull_token "$S2_NUL_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "stage2 re-provisions NUL-byte 0600 token"
else
  fail "stage2 re-provisions NUL-byte 0600 token" "non-zero exit"
fi
assert_contains "stage2 logs warning for NUL-byte token" "WARN: existing usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "stage2 NUL-byte recovery" "$S2_NUL_TOK"

# Control bytes (\x01, \x1b, \x7f) in 0600 token file are rejected and atomically re-provisioned
S2_CTRL_DIR="$TMPDIR_ROOT/s2_ctrl/usb-pull-auth"
mkdir -p "$S2_CTRL_DIR"
chmod 700 "$S2_CTRL_DIR"
S2_CTRL_TOK="$S2_CTRL_DIR/usb_pull_token"
python3 -c "open('$S2_CTRL_TOK', 'wb').write(b'tok\x01\x1b\x7fen\n')"
chmod 600 "$S2_CTRL_TOK"
if _s2_verify_trusted_token_file "$S2_CTRL_TOK" "$CURRENT_UID"; then
  fail "stage2 _s2_verify_trusted_token_file rejects control bytes" "unexpectedly succeeded"
else
  pass "stage2 _s2_verify_trusted_token_file rejects control bytes"
fi
: > "$KMSG"
if _s2_provision_usb_pull_token "$S2_CTRL_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "stage2 re-provisions control-byte 0600 token"
else
  fail "stage2 re-provisions control-byte 0600 token" "non-zero exit"
fi
assert_contains "stage2 logs warning for control-byte token" "WARN: existing usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "stage2 control-byte recovery" "$S2_CTRL_TOK"

# Printable ASCII operator token with spaces, tabs, and CRLF is accepted untouched
S2_OP_DIR="$TMPDIR_ROOT/s2_op/usb-pull-auth"
mkdir -p "$S2_OP_DIR"
chmod 700 "$S2_OP_DIR"
S2_OP_TOK="$S2_OP_DIR/usb_pull_token"
python3 -c "open('$S2_OP_TOK', 'wb').write(b'\t operator-token 123 \r\n')"
chmod 600 "$S2_OP_TOK"
if _s2_verify_trusted_token_file "$S2_OP_TOK" "$CURRENT_UID"; then
  pass "stage2 accepts printable ASCII operator token with spaces/tabs/CRLF"
else
  fail "stage2 accepts printable ASCII operator token with spaces/tabs/CRLF" "$TRUST_ERR"
fi
if _s2_provision_usb_pull_token "$S2_OP_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "stage2 preserves printable ASCII operator token"
else
  fail "stage2 preserves printable ASCII operator token" "non-zero exit"
fi
S2_OP_HEX=$(python3 -c "print(open('$S2_OP_TOK', 'rb').read().hex())")
assert_eq "stage2 operator token bytes untouched" "09206f70657261746f722d746f6b656e20313233200d0a" "$S2_OP_HEX"

# Corrupted non-UTF-8 legacy token is ignored and fresh token generated in Stage 2
S2_CORRUPT_LEG_EDGE="$TMPDIR_ROOT/s2_corrupt_leg/edge-core"
mkdir -p "$S2_CORRUPT_LEG_EDGE"
chmod 700 "$S2_CORRUPT_LEG_EDGE"
python3 -c "open('$S2_CORRUPT_LEG_EDGE/usb_pull_token', 'wb').write(b'\xff\xfe\xfd\n')"
chmod 600 "$S2_CORRUPT_LEG_EDGE/usb_pull_token"
S2_CORRUPT_LEG_NEW="$S2_CORRUPT_LEG_EDGE/usb-pull-auth/usb_pull_token"
: > "$KMSG"
if _s2_provision_usb_pull_token "$S2_CORRUPT_LEG_NEW" "$CURRENT_UID" "$S2_CORRUPT_LEG_EDGE/usb_pull_token" >/dev/null 2>&1; then
  pass "stage2 ignores corrupted non-UTF-8 legacy token and generates fresh secret"
else
  fail "stage2 ignores corrupted non-UTF-8 legacy token and generates fresh secret" "non-zero exit"
fi
assert_contains "stage2 logs warning for corrupted legacy token" "WARN: ignoring legacy usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "stage2 corrupted legacy fallback" "$S2_CORRUPT_LEG_NEW"

# Untrusted corrupted files (symlink, 0644, wrong-uid) fail closed without overwrite in Stage 2
S2_SYM_CORRUPT_DIR="$TMPDIR_ROOT/s2_sym_corrupt/usb-pull-auth"
mkdir -p "$S2_SYM_CORRUPT_DIR"
chmod 700 "$S2_SYM_CORRUPT_DIR"
S2_SYM_CORRUPT_TARGET="$TMPDIR_ROOT/s2_sym_corrupt_target"
python3 -c "open('$S2_SYM_CORRUPT_TARGET', 'wb').write(b'\xff\xfe\xfd\n')"
chmod 600 "$S2_SYM_CORRUPT_TARGET"
ln -s "$S2_SYM_CORRUPT_TARGET" "$S2_SYM_CORRUPT_DIR/usb_pull_token"
if _s2_provision_usb_pull_token "$S2_SYM_CORRUPT_DIR/usb_pull_token" "$CURRENT_UID" "" >/dev/null 2>&1; then
  fail "stage2 refuses symlink to corrupted token fail-closed" "unexpectedly succeeded"
else
  pass "stage2 refuses symlink to corrupted token fail-closed"
fi
assert_eq "stage2 symlink corrupted target untouched" "fffefd0a" \
  "$(python3 -c "print(open('$S2_SYM_CORRUPT_TARGET', 'rb').read().hex())")"

S2_BADMODE_CORRUPT_DIR="$TMPDIR_ROOT/s2_badmode_corrupt/usb-pull-auth"
mkdir -p "$S2_BADMODE_CORRUPT_DIR"
chmod 700 "$S2_BADMODE_CORRUPT_DIR"
S2_BADMODE_CORRUPT_TOK="$S2_BADMODE_CORRUPT_DIR/usb_pull_token"
python3 -c "open('$S2_BADMODE_CORRUPT_TOK', 'wb').write(b'\xff\xfe\xfd\n')"
chmod 644 "$S2_BADMODE_CORRUPT_TOK"
if _s2_provision_usb_pull_token "$S2_BADMODE_CORRUPT_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  fail "stage2 refuses corrupted 0644 token file fail-closed" "unexpectedly succeeded"
else
  pass "stage2 refuses corrupted 0644 token file fail-closed"
fi
assert_eq "stage2 corrupted 0644 token file untouched" "fffefd0a" \
  "$(python3 -c "print(open('$S2_BADMODE_CORRUPT_TOK', 'rb').read().hex())")"

S2_WRONGUID_CORRUPT_DIR="$TMPDIR_ROOT/s2_wronguid_corrupt/usb-pull-auth"
mkdir -p "$S2_WRONGUID_CORRUPT_DIR"
chmod 700 "$S2_WRONGUID_CORRUPT_DIR"
S2_WRONGUID_CORRUPT_TOK="$S2_WRONGUID_CORRUPT_DIR/usb_pull_token"
python3 -c "open('$S2_WRONGUID_CORRUPT_TOK', 'wb').write(b'\xff\xfe\xfd\n')"
chmod 600 "$S2_WRONGUID_CORRUPT_TOK"
if _s2_provision_usb_pull_token "$S2_WRONGUID_CORRUPT_TOK" "$WRONG_UID" "" >/dev/null 2>&1; then
  fail "stage2 refuses corrupted wrong-uid token file fail-closed" "unexpectedly succeeded"
else
  pass "stage2 refuses corrupted wrong-uid token file fail-closed"
fi
assert_eq "stage2 corrupted wrong-uid token file untouched" "fffefd0a" \
  "$(python3 -c "print(open('$S2_WRONGUID_CORRUPT_TOK', 'rb').read().hex())")"

# ==============================================================================
# 3. Stage 1 (boot/99-deck.sh) legacy migration & provisioning tests
# ==============================================================================
DECK_BOOT_LIB_ONLY=1
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"

# 3a. Trusted legacy token is migrated atomically to usb-pull-auth/usb_pull_token
MIG_EDGE="$TMPDIR_ROOT/migrate_ok/edge-core"
mkdir -p "$MIG_EDGE"
chmod 700 "$MIG_EDGE"
LEGACY_SECRET="0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
printf '%s\n' "$LEGACY_SECRET" > "$MIG_EDGE/usb_pull_token"
chmod 600 "$MIG_EDGE/usb_pull_token"
MIG_NEW_TOK="$MIG_EDGE/usb-pull-auth/usb_pull_token"

if provision_usb_pull_token "$MIG_NEW_TOK" "$CURRENT_UID" "$MIG_EDGE/usb_pull_token" >/dev/null 2>&1; then
  pass "Stage 1 migrates trusted legacy usb_pull_token"
else
  fail "Stage 1 migrates trusted legacy usb_pull_token" "non-zero exit"
fi
assert_eq "migrated token preserves exact secret" "$LEGACY_SECRET" "$(tr -d '\r\n' < "$MIG_NEW_TOK")"
assert_eq "migrated token mode is 600" "600" "$(get_mode "$MIG_NEW_TOK")"
assert_eq "migrated usb-pull-auth dir mode is 700" "700" "$(get_mode "$MIG_EDGE/usb-pull-auth")"
if [ ! -e "$MIG_EDGE/usb_pull_token" ]; then
  pass "legacy token file removed after atomic migration"
else
  fail "legacy token file removed after atomic migration" "legacy file still present"
fi

# 3b. Untrusted legacy token (symlink) is ignored and fresh token is generated
MIG_SYM_EDGE="$TMPDIR_ROOT/migrate_sym/edge-core"
mkdir -p "$MIG_SYM_EDGE"
chmod 700 "$MIG_SYM_EDGE"
SYM_LEGACY_TARGET="$TMPDIR_ROOT/sym_legacy_target"
printf 'stolen-secret\n' > "$SYM_LEGACY_TARGET"
chmod 600 "$SYM_LEGACY_TARGET"
ln -s "$SYM_LEGACY_TARGET" "$MIG_SYM_EDGE/usb_pull_token"
MIG_SYM_NEW="$MIG_SYM_EDGE/usb-pull-auth/usb_pull_token"

if provision_usb_pull_token "$MIG_SYM_NEW" "$CURRENT_UID" "$MIG_SYM_EDGE/usb_pull_token" >/dev/null 2>&1; then
  pass "Stage 1 ignores symlink legacy token and generates fresh secret"
else
  fail "Stage 1 ignores symlink legacy token and generates fresh secret" "non-zero exit"
fi
MIG_SYM_VAL=$(tr -d '\r\n' < "$MIG_SYM_NEW")
if [ "$MIG_SYM_VAL" != "stolen-secret" ] && [ "${#MIG_SYM_VAL}" -eq 64 ]; then
  pass "symlink legacy token content was not migrated"
else
  fail "symlink legacy token content was not migrated" "got '$MIG_SYM_VAL'"
fi
assert_eq "symlink legacy target remains untouched" "stolen-secret" "$(tr -d '\r\n' < "$SYM_LEGACY_TARGET")"

# 3c. Untrusted legacy token (0644) is ignored and fresh token is generated
MIG_BAD_EDGE="$TMPDIR_ROOT/migrate_badmode/edge-core"
mkdir -p "$MIG_BAD_EDGE"
chmod 700 "$MIG_BAD_EDGE"
printf 'world-readable-secret\n' > "$MIG_BAD_EDGE/usb_pull_token"
chmod 644 "$MIG_BAD_EDGE/usb_pull_token"
MIG_BAD_NEW="$MIG_BAD_EDGE/usb-pull-auth/usb_pull_token"

if provision_usb_pull_token "$MIG_BAD_NEW" "$CURRENT_UID" "$MIG_BAD_EDGE/usb_pull_token" >/dev/null 2>&1; then
  pass "Stage 1 ignores 0644 legacy token and generates fresh secret"
else
  fail "Stage 1 ignores 0644 legacy token and generates fresh secret" "non-zero exit"
fi
MIG_BAD_VAL=$(tr -d '\r\n' < "$MIG_BAD_NEW")
if [ "$MIG_BAD_VAL" != "world-readable-secret" ] && [ "${#MIG_BAD_VAL}" -eq 64 ]; then
  pass "0644 legacy token content was not migrated"
else
  fail "0644 legacy token content was not migrated" "got '$MIG_BAD_VAL'"
fi

# 3d. Stage 1 malformed token recovery, boundary validation, whitespace-only legacy, and fail-closed refusal
# 0-byte 0600 token
S1_EMPTY_DIR="$TMPDIR_ROOT/s1_empty/usb-pull-auth"
mkdir -p "$S1_EMPTY_DIR"
chmod 700 "$S1_EMPTY_DIR"
S1_EMPTY_TOK="$S1_EMPTY_DIR/usb_pull_token"
: > "$S1_EMPTY_TOK"
chmod 600 "$S1_EMPTY_TOK"
if _verify_trusted_token_file "$S1_EMPTY_TOK" "$CURRENT_UID"; then
  fail "Stage 1 _verify_trusted_token_file rejects 0-byte token" "unexpectedly succeeded"
else
  pass "Stage 1 _verify_trusted_token_file rejects 0-byte token"
fi
: > "$KMSG"
if provision_usb_pull_token "$S1_EMPTY_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "Stage 1 re-provisions 0-byte 0600 token"
else
  fail "Stage 1 re-provisions 0-byte 0600 token" "non-zero exit"
fi
assert_contains "Stage 1 logs warning for 0-byte token" "WARN: existing usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "Stage 1 0-byte recovery" "$S1_EMPTY_TOK"

# Whitespace-only 0600 token
S1_WS_DIR="$TMPDIR_ROOT/s1_ws/usb-pull-auth"
mkdir -p "$S1_WS_DIR"
chmod 700 "$S1_WS_DIR"
S1_WS_TOK="$S1_WS_DIR/usb_pull_token"
printf '  \t\r\n \n' > "$S1_WS_TOK"
chmod 600 "$S1_WS_TOK"
if _verify_trusted_token_file "$S1_WS_TOK" "$CURRENT_UID"; then
  fail "Stage 1 _verify_trusted_token_file rejects whitespace-only token" "unexpectedly succeeded"
else
  pass "Stage 1 _verify_trusted_token_file rejects whitespace-only token"
fi
: > "$KMSG"
if provision_usb_pull_token "$S1_WS_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "Stage 1 re-provisions whitespace-only 0600 token"
else
  fail "Stage 1 re-provisions whitespace-only 0600 token" "non-zero exit"
fi
assert_contains "Stage 1 logs warning for whitespace-only token" "WARN: existing usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "Stage 1 whitespace-only recovery" "$S1_WS_TOK"

# 4097-byte 0600 token
S1_BIG_DIR="$TMPDIR_ROOT/s1_big/usb-pull-auth"
mkdir -p "$S1_BIG_DIR"
chmod 700 "$S1_BIG_DIR"
S1_BIG_TOK="$S1_BIG_DIR/usb_pull_token"
python3 -c "open('$S1_BIG_TOK', 'wb').write(b'c' * 4097)"
chmod 600 "$S1_BIG_TOK"
if _verify_trusted_token_file "$S1_BIG_TOK" "$CURRENT_UID"; then
  fail "Stage 1 _verify_trusted_token_file rejects 4097-byte token" "unexpectedly succeeded"
else
  pass "Stage 1 _verify_trusted_token_file rejects 4097-byte token"
fi
: > "$KMSG"
if provision_usb_pull_token "$S1_BIG_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "Stage 1 re-provisions 4097-byte 0600 token"
else
  fail "Stage 1 re-provisions 4097-byte 0600 token" "non-zero exit"
fi
assert_contains "Stage 1 logs warning for 4097-byte token" "WARN: existing usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "Stage 1 4097-byte recovery" "$S1_BIG_TOK"

# Exact 4096-byte 0600 token is preserved untouched
S1_MAX_DIR="$TMPDIR_ROOT/s1_max/usb-pull-auth"
mkdir -p "$S1_MAX_DIR"
chmod 700 "$S1_MAX_DIR"
S1_MAX_TOK="$S1_MAX_DIR/usb_pull_token"
python3 -c "open('$S1_MAX_TOK', 'wb').write(b'd' * 4096)"
chmod 600 "$S1_MAX_TOK"
if provision_usb_pull_token "$S1_MAX_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "Stage 1 preserves exact 4096-byte 0600 token"
else
  fail "Stage 1 preserves exact 4096-byte 0600 token" "non-zero exit"
fi
assert_eq "Stage 1 4096-byte token size unchanged" "4096" "$(get_size "$S1_MAX_TOK")"
S1_MAX_PY_LEN=$(USB_PULL_TOKEN="" python3 -c "
import sys; sys.path.insert(0, '$REPO_ROOT/deck'); import usb_pull
t = usb_pull.load_token(token_file='$S1_MAX_TOK', require_root_owner=False)
print(len(t) if t else 0)
")
assert_eq "Stage 1 4096-byte token accepted by deck/usb_pull.py" "4096" "$S1_MAX_PY_LEN"

# Whitespace-only 0600 legacy token is rejected and fresh token generated
MIG_WS_EDGE="$TMPDIR_ROOT/migrate_ws/edge-core"
mkdir -p "$MIG_WS_EDGE"
chmod 700 "$MIG_WS_EDGE"
printf ' \t \r\n' > "$MIG_WS_EDGE/usb_pull_token"
chmod 600 "$MIG_WS_EDGE/usb_pull_token"
MIG_WS_NEW="$MIG_WS_EDGE/usb-pull-auth/usb_pull_token"
: > "$KMSG"
if provision_usb_pull_token "$MIG_WS_NEW" "$CURRENT_UID" "$MIG_WS_EDGE/usb_pull_token" >/dev/null 2>&1; then
  pass "Stage 1 ignores whitespace-only legacy token and generates fresh secret"
else
  fail "Stage 1 ignores whitespace-only legacy token and generates fresh secret" "non-zero exit"
fi
assert_contains "Stage 1 logs warning for whitespace-only legacy token" "WARN: ignoring legacy usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "Stage 1 whitespace-only legacy fallback" "$MIG_WS_NEW"

# Fail-closed refusal in Stage 1 for symlink, 0644, and wrong-uid (even if malformed)
S1_SYM_DIR="$TMPDIR_ROOT/s1_sym_empty/usb-pull-auth"
mkdir -p "$S1_SYM_DIR"
chmod 700 "$S1_SYM_DIR"
S1_SYM_TARGET="$TMPDIR_ROOT/s1_sym_empty_target"
: > "$S1_SYM_TARGET"
chmod 600 "$S1_SYM_TARGET"
ln -s "$S1_SYM_TARGET" "$S1_SYM_DIR/usb_pull_token"
if provision_usb_pull_token "$S1_SYM_DIR/usb_pull_token" "$CURRENT_UID" "" >/dev/null 2>&1; then
  fail "Stage 1 refuses symlink to 0-byte token fail-closed" "unexpectedly succeeded"
else
  pass "Stage 1 refuses symlink to 0-byte token fail-closed"
fi
assert_eq "Stage 1 symlink target untouched (0 bytes)" "0" "$(get_size "$S1_SYM_TARGET")"

S1_BADMODE_DIR="$TMPDIR_ROOT/s1_badmode_empty/usb-pull-auth"
mkdir -p "$S1_BADMODE_DIR"
chmod 700 "$S1_BADMODE_DIR"
S1_BADMODE_TOK="$S1_BADMODE_DIR/usb_pull_token"
: > "$S1_BADMODE_TOK"
chmod 644 "$S1_BADMODE_TOK"
if provision_usb_pull_token "$S1_BADMODE_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  fail "Stage 1 refuses 0-byte 0644 token fail-closed" "unexpectedly succeeded"
else
  pass "Stage 1 refuses 0-byte 0644 token fail-closed"
fi
assert_eq "Stage 1 0-byte 0644 token remains untouched (0 bytes)" "0" "$(get_size "$S1_BADMODE_TOK")"

S1_WRONGUID_DIR="$TMPDIR_ROOT/s1_wronguid_empty/usb-pull-auth"
mkdir -p "$S1_WRONGUID_DIR"
chmod 700 "$S1_WRONGUID_DIR"
S1_WRONGUID_TOK="$S1_WRONGUID_DIR/usb_pull_token"
: > "$S1_WRONGUID_TOK"
chmod 600 "$S1_WRONGUID_TOK"
if provision_usb_pull_token "$S1_WRONGUID_TOK" "$WRONG_UID" "" >/dev/null 2>&1; then
  fail "Stage 1 refuses 0-byte wrong-uid token fail-closed" "unexpectedly succeeded"
else
  pass "Stage 1 refuses 0-byte wrong-uid token fail-closed"
fi
assert_eq "Stage 1 0-byte wrong-uid token remains untouched (0 bytes)" "0" "$(get_size "$S1_WRONGUID_TOK")"

# 3e. Stage 1 non-UTF-8, NUL, and control byte rejection & recovery
# Non-UTF-8 bytes (\xff\xfe\xfd\n) in 0600 token file are rejected and atomically re-provisioned
S1_NONUTF8_DIR="$TMPDIR_ROOT/s1_nonutf8/usb-pull-auth"
mkdir -p "$S1_NONUTF8_DIR"
chmod 700 "$S1_NONUTF8_DIR"
S1_NONUTF8_TOK="$S1_NONUTF8_DIR/usb_pull_token"
python3 -c "open('$S1_NONUTF8_TOK', 'wb').write(b'\xff\xfe\xfd\n')"
chmod 600 "$S1_NONUTF8_TOK"
if _verify_trusted_token_file "$S1_NONUTF8_TOK" "$CURRENT_UID"; then
  fail "Stage 1 _verify_trusted_token_file rejects non-UTF-8 bytes" "unexpectedly succeeded"
else
  pass "Stage 1 _verify_trusted_token_file rejects non-UTF-8 bytes"
fi
assert_contains "Stage 1 TRUST_ERR explains non-ASCII/control rejection" "non-ASCII or control bytes" "$TRUST_ERR"
: > "$KMSG"
if provision_usb_pull_token "$S1_NONUTF8_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "Stage 1 re-provisions non-UTF-8 0600 token"
else
  fail "Stage 1 re-provisions non-UTF-8 0600 token" "non-zero exit"
fi
assert_contains "Stage 1 logs warning for non-UTF-8 token" "WARN: existing usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "Stage 1 non-UTF-8 recovery" "$S1_NONUTF8_TOK"

# Embedded NUL byte in 0600 token file is rejected and atomically re-provisioned
S1_NUL_DIR="$TMPDIR_ROOT/s1_nul/usb-pull-auth"
mkdir -p "$S1_NUL_DIR"
chmod 700 "$S1_NUL_DIR"
S1_NUL_TOK="$S1_NUL_DIR/usb_pull_token"
python3 -c "open('$S1_NUL_TOK', 'wb').write(b'abc\x00def\n')"
chmod 600 "$S1_NUL_TOK"
if _verify_trusted_token_file "$S1_NUL_TOK" "$CURRENT_UID"; then
  fail "Stage 1 _verify_trusted_token_file rejects embedded NUL byte" "unexpectedly succeeded"
else
  pass "Stage 1 _verify_trusted_token_file rejects embedded NUL byte"
fi
: > "$KMSG"
if provision_usb_pull_token "$S1_NUL_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "Stage 1 re-provisions NUL-byte 0600 token"
else
  fail "Stage 1 re-provisions NUL-byte 0600 token" "non-zero exit"
fi
assert_contains "Stage 1 logs warning for NUL-byte token" "WARN: existing usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "Stage 1 NUL-byte recovery" "$S1_NUL_TOK"

# Control bytes (\x01, \x1b, \x7f) in 0600 token file are rejected and atomically re-provisioned
S1_CTRL_DIR="$TMPDIR_ROOT/s1_ctrl/usb-pull-auth"
mkdir -p "$S1_CTRL_DIR"
chmod 700 "$S1_CTRL_DIR"
S1_CTRL_TOK="$S1_CTRL_DIR/usb_pull_token"
python3 -c "open('$S1_CTRL_TOK', 'wb').write(b'tok\x01\x1b\x7fen\n')"
chmod 600 "$S1_CTRL_TOK"
if _verify_trusted_token_file "$S1_CTRL_TOK" "$CURRENT_UID"; then
  fail "Stage 1 _verify_trusted_token_file rejects control bytes" "unexpectedly succeeded"
else
  pass "Stage 1 _verify_trusted_token_file rejects control bytes"
fi
: > "$KMSG"
if provision_usb_pull_token "$S1_CTRL_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "Stage 1 re-provisions control-byte 0600 token"
else
  fail "Stage 1 re-provisions control-byte 0600 token" "non-zero exit"
fi
assert_contains "Stage 1 logs warning for control-byte token" "WARN: existing usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "Stage 1 control-byte recovery" "$S1_CTRL_TOK"

# Printable ASCII operator token with spaces, tabs, and CRLF is accepted untouched
S1_OP_DIR="$TMPDIR_ROOT/s1_op/usb-pull-auth"
mkdir -p "$S1_OP_DIR"
chmod 700 "$S1_OP_DIR"
S1_OP_TOK="$S1_OP_DIR/usb_pull_token"
python3 -c "open('$S1_OP_TOK', 'wb').write(b'\t operator-token 123 \r\n')"
chmod 600 "$S1_OP_TOK"
if _verify_trusted_token_file "$S1_OP_TOK" "$CURRENT_UID"; then
  pass "Stage 1 accepts printable ASCII operator token with spaces/tabs/CRLF"
else
  fail "Stage 1 accepts printable ASCII operator token with spaces/tabs/CRLF" "$TRUST_ERR"
fi
if provision_usb_pull_token "$S1_OP_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  pass "Stage 1 preserves printable ASCII operator token"
else
  fail "Stage 1 preserves printable ASCII operator token" "non-zero exit"
fi
S1_OP_HEX=$(python3 -c "print(open('$S1_OP_TOK', 'rb').read().hex())")
assert_eq "Stage 1 operator token bytes untouched" "09206f70657261746f722d746f6b656e20313233200d0a" "$S1_OP_HEX"

# Corrupted non-UTF-8 legacy token is rejected and fresh token generated in Stage 1
MIG_CORRUPT_EDGE="$TMPDIR_ROOT/migrate_corrupt/edge-core"
mkdir -p "$MIG_CORRUPT_EDGE"
chmod 700 "$MIG_CORRUPT_EDGE"
python3 -c "open('$MIG_CORRUPT_EDGE/usb_pull_token', 'wb').write(b'\xff\xfe\xfd\n')"
chmod 600 "$MIG_CORRUPT_EDGE/usb_pull_token"
MIG_CORRUPT_NEW="$MIG_CORRUPT_EDGE/usb-pull-auth/usb_pull_token"
: > "$KMSG"
if provision_usb_pull_token "$MIG_CORRUPT_NEW" "$CURRENT_UID" "$MIG_CORRUPT_EDGE/usb_pull_token" >/dev/null 2>&1; then
  pass "Stage 1 ignores corrupted non-UTF-8 legacy token and generates fresh secret"
else
  fail "Stage 1 ignores corrupted non-UTF-8 legacy token and generates fresh secret" "non-zero exit"
fi
assert_contains "Stage 1 logs warning for corrupted legacy token" "WARN: ignoring legacy usb_pull_token" "$(cat "$KMSG")"
assert_valid_reprovisioned_token "Stage 1 corrupted legacy fallback" "$MIG_CORRUPT_NEW"

# Untrusted corrupted files (symlink, 0644, wrong-uid) fail closed without overwrite in Stage 1
S1_SYM_CORRUPT_DIR="$TMPDIR_ROOT/s1_sym_corrupt/usb-pull-auth"
mkdir -p "$S1_SYM_CORRUPT_DIR"
chmod 700 "$S1_SYM_CORRUPT_DIR"
S1_SYM_CORRUPT_TARGET="$TMPDIR_ROOT/s1_sym_corrupt_target"
python3 -c "open('$S1_SYM_CORRUPT_TARGET', 'wb').write(b'\xff\xfe\xfd\n')"
chmod 600 "$S1_SYM_CORRUPT_TARGET"
ln -s "$S1_SYM_CORRUPT_TARGET" "$S1_SYM_CORRUPT_DIR/usb_pull_token"
if provision_usb_pull_token "$S1_SYM_CORRUPT_DIR/usb_pull_token" "$CURRENT_UID" "" >/dev/null 2>&1; then
  fail "Stage 1 refuses symlink to corrupted token fail-closed" "unexpectedly succeeded"
else
  pass "Stage 1 refuses symlink to corrupted token fail-closed"
fi
assert_eq "Stage 1 symlink corrupted target untouched" "fffefd0a" \
  "$(python3 -c "print(open('$S1_SYM_CORRUPT_TARGET', 'rb').read().hex())")"

S1_BADMODE_CORRUPT_DIR="$TMPDIR_ROOT/s1_badmode_corrupt/usb-pull-auth"
mkdir -p "$S1_BADMODE_CORRUPT_DIR"
chmod 700 "$S1_BADMODE_CORRUPT_DIR"
S1_BADMODE_CORRUPT_TOK="$S1_BADMODE_CORRUPT_DIR/usb_pull_token"
python3 -c "open('$S1_BADMODE_CORRUPT_TOK', 'wb').write(b'\xff\xfe\xfd\n')"
chmod 644 "$S1_BADMODE_CORRUPT_TOK"
if provision_usb_pull_token "$S1_BADMODE_CORRUPT_TOK" "$CURRENT_UID" "" >/dev/null 2>&1; then
  fail "Stage 1 refuses corrupted 0644 token fail-closed" "unexpectedly succeeded"
else
  pass "Stage 1 refuses corrupted 0644 token fail-closed"
fi
assert_eq "Stage 1 corrupted 0644 token untouched" "fffefd0a" \
  "$(python3 -c "print(open('$S1_BADMODE_CORRUPT_TOK', 'rb').read().hex())")"

S1_WRONGUID_CORRUPT_DIR="$TMPDIR_ROOT/s1_wronguid_corrupt/usb-pull-auth"
mkdir -p "$S1_WRONGUID_CORRUPT_DIR"
chmod 700 "$S1_WRONGUID_CORRUPT_DIR"
S1_WRONGUID_CORRUPT_TOK="$S1_WRONGUID_CORRUPT_DIR/usb_pull_token"
python3 -c "open('$S1_WRONGUID_CORRUPT_TOK', 'wb').write(b'\xff\xfe\xfd\n')"
chmod 600 "$S1_WRONGUID_CORRUPT_TOK"
if provision_usb_pull_token "$S1_WRONGUID_CORRUPT_TOK" "$WRONG_UID" "" >/dev/null 2>&1; then
  fail "Stage 1 refuses corrupted wrong-uid token fail-closed" "unexpectedly succeeded"
else
  pass "Stage 1 refuses corrupted wrong-uid token fail-closed"
fi
assert_eq "Stage 1 corrupted wrong-uid token untouched" "fffefd0a" \
  "$(python3 -c "print(open('$S1_WRONGUID_CORRUPT_TOK', 'rb').read().hex())")"

# ==============================================================================
# 4. Stage 1 read-only bind mount, idempotency, chroot resolution, & rotation
# ==============================================================================
ORIG_PATH="$PATH"
S1_ROOT="$TMPDIR_ROOT/stage1_mount"
S1_BIN="$S1_ROOT/bin"
S1_HOST_EDGE="$S1_ROOT/host_edge_core"
S1_CH="$S1_ROOT/chroot"
S1_DECK="$S1_CH/root/deck"
S1_LOG_DIR="$S1_DECK/logs"
S1_MOUNTS="$S1_ROOT/proc_mounts"
S1_MOUNT_LOG="$S1_ROOT/mount.log"
S1_UMOUNT_LOG="$S1_ROOT/umount.log"

mkdir -p "$S1_BIN" "$S1_HOST_EDGE" "$S1_LOG_DIR" "$S1_CH/proc" "$S1_CH/dev/pts" "$S1_CH/data/adb/edge-core"
chmod 700 "$S1_HOST_EDGE" "$S1_CH" "$S1_DECK" "$S1_LOG_DIR" "$S1_CH/data/adb/edge-core"
printf 'host-boot-secret\n' > "$S1_HOST_EDGE/boot-health.state"
: > "$S1_MOUNT_LOG"
: > "$S1_UMOUNT_LOG"
: > "$S1_LOG_DIR/deck.log"
chmod 600 "$S1_LOG_DIR/deck.log"

# Pre-populate non-usb-pull mounts so prep() only mounts usb-pull-auth
cat > "$S1_MOUNTS" <<EOF
proc $S1_CH/proc proc rw 0 0
tmpfs $S1_CH/dev tmpfs rw 0 0
devpts $S1_CH/dev/pts devpts rw 0 0
tmpfs $S1_CH/data/misc/wifi/sockets tmpfs rw 0 0
tmpfs $S1_CH/system tmpfs rw 0 0
tmpfs $S1_CH/apex/com.android.runtime tmpfs rw 0 0
sysfs $S1_CH/sys sysfs rw 0 0
EOF

# Mock mount that handles -o bind and -o remount,ro,bind and mirrors directory
# entries via hardlinks/re-sync for separate host/chroot testing
cat > "$S1_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$S1_MOUNT_LOG"
if [ "\${1:-}" = "-o" ] && [ "\${2:-}" = "bind" ]; then
  _src="\$3"
  _dst="\$4"
  printf '%s %s none rw,bind 0 0\n' "\$_src" "\$_dst" >> "$S1_MOUNTS"
  # Simulate bind mount view into separate chroot directory (without mounting parent edge-core)
  if [ -d "\$_src" ] && [ -d "\$_dst" ]; then
    cp -a "\$_src"/. "\$_dst"/ 2>/dev/null || true
  fi
  exit 0
fi
if [ "\${1:-}" = "-o" ] && [ "\${2:-}" = "remount,ro,bind" ]; then
  _dst="\$3"
  _tmp="$S1_MOUNTS.tmp"
  awk -v tgt="\$_dst" '\$2 == tgt { \$4 = "ro,bind" } { print }' "$S1_MOUNTS" > "\$_tmp" && mv "\$_tmp" "$S1_MOUNTS"
  exit 0
fi
exit 0
EOF
cat > "$S1_BIN/umount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$S1_UMOUNT_LOG"
_dst="\$1"
_tmp="$S1_MOUNTS.tmp"
awk -v tgt="\$_dst" '\$2 != tgt { print }' "$S1_MOUNTS" > "\$_tmp" && mv "\$_tmp" "$S1_MOUNTS"
exit 0
EOF
chmod 755 "$S1_BIN/mount" "$S1_BIN/umount"

PATH="$S1_BIN:$ORIG_PATH"
CH="$S1_CH"
DECK_DIR="$S1_DECK"
LOG_DIR="$S1_LOG_DIR"
HOST_LOG="$S1_LOG_DIR/deck.log"
PROC_MOUNTS="$S1_MOUNTS"
EDGE_CORE_DIR="$S1_HOST_EDGE"
USB_PULL_AUTH_DIR=""
USB_PULL_TOKEN_FILE=""
USB_PULL_LEGACY_TOKEN_FILE=""
USB_PULL_AUTH_DST=""
BOOT_HEALTH_EXPECTED_UID="$CURRENT_UID"
WIFISCAN_PKG_DIR="$S1_ROOT/no_wifiscan"

if mount_usb_pull_auth_ro "$CURRENT_UID" >/dev/null 2>&1; then
  pass "mount_usb_pull_auth_ro provisions and bind-mounts dedicated dir read-only"
else
  fail "mount_usb_pull_auth_ro provisions and bind-mounts dedicated dir read-only" "returned non-zero: $TRUST_ERR $MOUNT_ERR"
fi

S1_HOST_TOK="$S1_HOST_EDGE/usb-pull-auth/usb_pull_token"
S1_CH_TOK="$S1_CH/data/adb/edge-core/usb-pull-auth/usb_pull_token"
assert_eq "host token mode is 600" "600" "$(get_mode "$S1_HOST_TOK")"
assert_eq "host usb-pull-auth dir mode is 700" "700" "$(get_mode "$S1_HOST_EDGE/usb-pull-auth")"
S1_MOUNT_CONTENT=$(cat "$S1_MOUNT_LOG")
assert_contains "bind mounts host usb-pull-auth onto chroot target" \
  "-o bind $S1_HOST_EDGE/usb-pull-auth $S1_CH/data/adb/edge-core/usb-pull-auth" "$S1_MOUNT_CONTENT"
assert_contains "remounts chroot usb-pull-auth read-only" \
  "-o remount,ro,bind $S1_CH/data/adb/edge-core/usb-pull-auth" "$S1_MOUNT_CONTENT"

if _is_mounted_ro "$S1_CH/data/adb/edge-core/usb-pull-auth" "$S1_MOUNTS"; then
  pass "proc mounts records chroot usb-pull-auth as read-only"
else
  fail "proc mounts records chroot usb-pull-auth as read-only" "not ro in $S1_MOUNTS"
fi

# Host boot files in host edge-core must NOT appear in chroot edge-core
if [ ! -e "$S1_CH/data/adb/edge-core/boot-health.state" ]; then
  pass "host boot-health.state remains isolated from chroot"
else
  fail "host boot-health.state remains isolated from chroot" "leaked into chroot"
fi

# Re-running mount_usb_pull_auth_ro is idempotent (0 new mount calls, token preserved)
S1_TOK_BEFORE=$(tr -d '\r\n' < "$S1_HOST_TOK")
MOUNT_COUNT_BEFORE=$(wc -l < "$S1_MOUNT_LOG" | tr -d ' ')
if mount_usb_pull_auth_ro "$CURRENT_UID" >/dev/null 2>&1; then
  pass "re-running mount_usb_pull_auth_ro succeeds idempotently"
else
  fail "re-running mount_usb_pull_auth_ro succeeds idempotently" "non-zero exit"
fi
MOUNT_COUNT_AFTER=$(wc -l < "$S1_MOUNT_LOG" | tr -d ' ')
assert_eq "idempotent re-run invokes mount 0 additional times" "$MOUNT_COUNT_BEFORE" "$MOUNT_COUNT_AFTER"
assert_eq "idempotent re-run preserves existing host token" "$S1_TOK_BEFORE" "$(tr -d '\r\n' < "$S1_HOST_TOK")"

# Chroot path resolution: deck/usb_pull.py loads token from separate chroot dir and leaves auth_unconfigured
S1_CH_STATE="$S1_CH/data/adb/edge-core/usb_pull_state.json"
S1_CH_OUT="$S1_CH/root/deck/lte/usb_ring"
mkdir -p "$S1_CH_OUT"
PY_CHROOT_RES=$(USB_PULL_TOKEN="" python3 -c "
import json, sys
sys.path.insert(0, '$REPO_ROOT/deck')
import usb_pull
usb_pull.TOKEN_FILE = '$S1_CH_TOK'
usb_pull.STATE = '$S1_CH_STATE'
usb_pull.STATE_FILE = '$S1_CH_STATE'
usb_pull.OUT = '$S1_CH_OUT'
usb_pull.BASE = 'http://127.0.0.1:1/'
tok = usb_pull.load_token(require_root_owner=False)
usb_pull.sync()
with open('$S1_CH_STATE', 'r', encoding='utf-8') as fh:
    st = json.load(fh)
print(f'{tok}|{st.get(\"status\")}')
")
assert_eq "usb_pull.py loads chroot token and leaves auth_unconfigured" \
  "${S1_TOK_BEFORE}|channel_down" "$PY_CHROOT_RES"

# Atomic host-side token rotation: replacing via temp+mv makes new secret visible
# without remounting (simulated via real directory view on same directory)
ROT_DIR="$TMPDIR_ROOT/rotation/usb-pull-auth"
mkdir -p "$ROT_DIR"
chmod 700 "$ROT_DIR"
ROT_TOK="$ROT_DIR/usb_pull_token"
printf '%s\n' "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" > "$ROT_TOK"
chmod 600 "$ROT_TOK"
ROT_BEFORE=$(USB_PULL_TOKEN="" python3 -c "
import sys; sys.path.insert(0, '$REPO_ROOT/deck'); import usb_pull
print(usb_pull.load_token(token_file='$ROT_TOK', require_root_owner=False) or '')
")
printf '%s\n' "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" > "${ROT_TOK}.new"
chmod 600 "${ROT_TOK}.new"
mv -f "${ROT_TOK}.new" "$ROT_TOK"
ROT_AFTER=$(USB_PULL_TOKEN="" python3 -c "
import sys; sys.path.insert(0, '$REPO_ROOT/deck'); import usb_pull
print(usb_pull.load_token(token_file='$ROT_TOK', require_root_owner=False) or '')
")
assert_eq "initial token loaded before atomic rotation" \
  "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" "$ROT_BEFORE"
assert_eq "rotated token visible immediately after atomic mv" \
  "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" "$ROT_AFTER"

# ==============================================================================
# 5. Fail-closed refusal tests for mount_usb_pull_auth_ro
# ==============================================================================

# 5a. Remount RO failure unmounts target fail-closed
ROF_ROOT="$TMPDIR_ROOT/ro_fail"
ROF_BIN="$ROF_ROOT/bin"
ROF_EDGE="$ROF_ROOT/edge-core"
ROF_CH="$ROF_ROOT/chroot"
ROF_MOUNTS="$ROF_ROOT/proc_mounts"
ROF_UMOUNT_LOG="$ROF_ROOT/umount.log"
mkdir -p "$ROF_BIN" "$ROF_EDGE" "$ROF_CH/root/deck/logs"
chmod 700 "$ROF_EDGE" "$ROF_CH" "$ROF_CH/root/deck" "$ROF_CH/root/deck/logs"
: > "$ROF_MOUNTS"
: > "$ROF_UMOUNT_LOG"
cat > "$ROF_BIN/mount" <<EOF
#!/bin/sh
if [ "\${1:-}" = "-o" ] && [ "\${2:-}" = "bind" ]; then
  printf '%s %s none rw,bind 0 0\n' "\$3" "\$4" >> "$ROF_MOUNTS"
  exit 0
fi
if [ "\${1:-}" = "-o" ] && [ "\${2:-}" = "remount,ro,bind" ]; then
  printf 'permission denied\n' >&2
  exit 32
fi
exit 0
EOF
cat > "$ROF_BIN/umount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$ROF_UMOUNT_LOG"
exit 0
EOF
chmod 755 "$ROF_BIN/mount" "$ROF_BIN/umount"

PATH="$ROF_BIN:$ORIG_PATH"
CH="$ROF_CH"
DECK_DIR="$ROF_CH/root/deck"
LOG_DIR="$ROF_CH/root/deck/logs"
HOST_LOG="$LOG_DIR/deck.log"
PROC_MOUNTS="$ROF_MOUNTS"
EDGE_CORE_DIR="$ROF_EDGE"
USB_PULL_AUTH_DIR=""
USB_PULL_TOKEN_FILE=""
USB_PULL_LEGACY_TOKEN_FILE=""
USB_PULL_AUTH_DST=""

if mount_usb_pull_auth_ro "$CURRENT_UID" >/dev/null 2>&1; then
  fail "mount_usb_pull_auth_ro fails closed when remount,ro,bind fails" "unexpectedly succeeded"
else
  pass "mount_usb_pull_auth_ro fails closed when remount,ro,bind fails"
fi
assert_contains "remount,ro,bind failure unmounts target fail-closed" \
  "$ROF_CH/data/adb/edge-core/usb-pull-auth" "$(cat "$ROF_UMOUNT_LOG")"

# 5b. Symlink at host source directory refused
SYMSRC_ROOT="$TMPDIR_ROOT/sym_src"
mkdir -p "$SYMSRC_ROOT/real_dir" "$SYMSRC_ROOT/edge-core" "$SYMSRC_ROOT/chroot/root/deck/logs"
chmod 700 "$SYMSRC_ROOT/real_dir" "$SYMSRC_ROOT/edge-core" "$SYMSRC_ROOT/chroot"
ln -s "$SYMSRC_ROOT/real_dir" "$SYMSRC_ROOT/edge-core/usb-pull-auth"
PATH="$S1_BIN:$ORIG_PATH"
CH="$SYMSRC_ROOT/chroot"
EDGE_CORE_DIR="$SYMSRC_ROOT/edge-core"
PROC_MOUNTS="$SYMSRC_ROOT/proc_mounts"
: > "$PROC_MOUNTS"
if mount_usb_pull_auth_ro "$CURRENT_UID" >/dev/null 2>&1; then
  fail "mount_usb_pull_auth_ro refuses symlink host source dir" "unexpectedly succeeded"
else
  pass "mount_usb_pull_auth_ro refuses symlink host source dir"
fi

# 5c. Symlink at chroot mount target refused
SYMDST_ROOT="$TMPDIR_ROOT/sym_dst"
mkdir -p "$SYMDST_ROOT/edge-core" "$SYMDST_ROOT/chroot/data/adb/edge-core" "$SYMDST_ROOT/decoy_dst"
chmod 700 "$SYMDST_ROOT/edge-core" "$SYMDST_ROOT/chroot" "$SYMDST_ROOT/chroot/data/adb/edge-core" "$SYMDST_ROOT/decoy_dst"
ln -s "$SYMDST_ROOT/decoy_dst" "$SYMDST_ROOT/chroot/data/adb/edge-core/usb-pull-auth"
CH="$SYMDST_ROOT/chroot"
EDGE_CORE_DIR="$SYMDST_ROOT/edge-core"
PROC_MOUNTS="$SYMDST_ROOT/proc_mounts"
: > "$PROC_MOUNTS"
if mount_usb_pull_auth_ro "$CURRENT_UID" >/dev/null 2>&1; then
  fail "mount_usb_pull_auth_ro refuses symlink chroot mount target" "unexpectedly succeeded"
else
  pass "mount_usb_pull_auth_ro refuses symlink chroot mount target"
fi
if ! is_mounted "$SYMDST_ROOT/chroot/data/adb/edge-core/usb-pull-auth" "$PROC_MOUNTS"; then
  pass "symlink chroot mount target is not mounted"
else
  fail "symlink chroot mount target is not mounted" "mount entry present"
fi

# 5d. Symlink at intermediate chroot component ($CH/data/adb/edge-core) refused
SYMMID_ROOT="$TMPDIR_ROOT/sym_mid"
mkdir -p "$SYMMID_ROOT/edge-core" "$SYMMID_ROOT/chroot/data/adb" "$SYMMID_ROOT/decoy_mid"
chmod 700 "$SYMMID_ROOT/edge-core" "$SYMMID_ROOT/chroot" "$SYMMID_ROOT/chroot/data/adb" "$SYMMID_ROOT/decoy_mid"
ln -s "$SYMMID_ROOT/decoy_mid" "$SYMMID_ROOT/chroot/data/adb/edge-core"
CH="$SYMMID_ROOT/chroot"
EDGE_CORE_DIR="$SYMMID_ROOT/edge-core"
PROC_MOUNTS="$SYMMID_ROOT/proc_mounts"
: > "$PROC_MOUNTS"
if mount_usb_pull_auth_ro "$CURRENT_UID" >/dev/null 2>&1; then
  fail "mount_usb_pull_auth_ro refuses symlink intermediate chroot dir" "unexpectedly succeeded"
else
  pass "mount_usb_pull_auth_ro refuses symlink intermediate chroot dir"
fi

# 5e. Group/world-writable chroot target refused
WW_DST_ROOT="$TMPDIR_ROOT/ww_dst"
mkdir -p "$WW_DST_ROOT/edge-core" "$WW_DST_ROOT/chroot/data/adb/edge-core/usb-pull-auth"
chmod 700 "$WW_DST_ROOT/edge-core" "$WW_DST_ROOT/chroot"
chmod 777 "$WW_DST_ROOT/chroot/data/adb/edge-core/usb-pull-auth"
CH="$WW_DST_ROOT/chroot"
EDGE_CORE_DIR="$WW_DST_ROOT/edge-core"
PROC_MOUNTS="$WW_DST_ROOT/proc_mounts"
: > "$PROC_MOUNTS"
if mount_usb_pull_auth_ro "$CURRENT_UID" >/dev/null 2>&1; then
  fail "mount_usb_pull_auth_ro refuses group/world-writable chroot target" "unexpectedly succeeded"
else
  pass "mount_usb_pull_auth_ro refuses group/world-writable chroot target"
fi

# 5f. _is_mounted_ro unit tests for single, stacked, and edge-case /proc/mounts entries
IMR_DIR="$TMPDIR_ROOT/is_mounted_ro"
mkdir -p "$IMR_DIR"
IMR_TGT="/chroot/data/adb/edge-core/usb-pull-auth"

printf '/src %s none ro,bind 0 0\n' "$IMR_TGT" > "$IMR_DIR/single_ro"
if _is_mounted_ro "$IMR_TGT" "$IMR_DIR/single_ro"; then
  pass "_is_mounted_ro returns 0 for single ro entry"
else
  fail "_is_mounted_ro returns 0 for single ro entry" "returned non-zero"
fi

printf '/src %s none rw,bind 0 0\n' "$IMR_TGT" > "$IMR_DIR/single_rw"
if _is_mounted_ro "$IMR_TGT" "$IMR_DIR/single_rw"; then
  fail "_is_mounted_ro returns 1 for single rw entry" "unexpectedly returned 0"
else
  pass "_is_mounted_ro returns 1 for single rw entry"
fi

cat > "$IMR_DIR/stacked_rw_then_ro" <<EOF
/src $IMR_TGT none rw,bind 0 0
/src $IMR_TGT none ro,bind 0 0
EOF
if _is_mounted_ro "$IMR_TGT" "$IMR_DIR/stacked_rw_then_ro"; then
  pass "_is_mounted_ro returns 0 for stacked rw-then-ro entries"
else
  fail "_is_mounted_ro returns 0 for stacked rw-then-ro entries" "returned non-zero"
fi

cat > "$IMR_DIR/stacked_ro_then_rw" <<EOF
/src $IMR_TGT none ro,bind 0 0
/src $IMR_TGT none rw,bind 0 0
EOF
if _is_mounted_ro "$IMR_TGT" "$IMR_DIR/stacked_ro_then_rw"; then
  fail "_is_mounted_ro returns 1 for stacked ro-then-rw entries" "unexpectedly returned 0"
else
  pass "_is_mounted_ro returns 1 for stacked ro-then-rw entries"
fi

# Edge cases: no trailing newline, errors=remount-ro, empty final options, absent target, unreadable file
printf '/src %s none ro,bind 0 0\n/src %s none rw,bind 0 0' "$IMR_TGT" "$IMR_TGT" > "$IMR_DIR/stacked_ro_then_rw_nonl"
if _is_mounted_ro "$IMR_TGT" "$IMR_DIR/stacked_ro_then_rw_nonl"; then
  fail "_is_mounted_ro returns 1 for stacked ro-then-rw without trailing newline" "unexpectedly returned 0"
else
  pass "_is_mounted_ro returns 1 for stacked ro-then-rw without trailing newline"
fi

printf '/src %s none rw,errors=remount-ro 0 0\n' "$IMR_TGT" > "$IMR_DIR/remount_ro_opt"
if _is_mounted_ro "$IMR_TGT" "$IMR_DIR/remount_ro_opt"; then
  fail "_is_mounted_ro does not match errors=remount-ro as ro" "unexpectedly returned 0"
else
  pass "_is_mounted_ro does not match errors=remount-ro as ro"
fi

printf '/src %s none ro,bind 0 0\n/src %s none\n' "$IMR_TGT" "$IMR_TGT" > "$IMR_DIR/stacked_ro_then_empty_opts"
if _is_mounted_ro "$IMR_TGT" "$IMR_DIR/stacked_ro_then_empty_opts"; then
  fail "_is_mounted_ro returns 1 when final stacked entry has empty options" "unexpectedly returned 0"
else
  pass "_is_mounted_ro returns 1 when final stacked entry has empty options"
fi

if _is_mounted_ro "/not/mounted" "$IMR_DIR/single_ro"; then
  fail "_is_mounted_ro returns 1 when target is absent" "unexpectedly returned 0"
else
  pass "_is_mounted_ro returns 1 when target is absent"
fi

if _is_mounted_ro "$IMR_TGT" "$IMR_DIR/does_not_exist"; then
  fail "_is_mounted_ro returns 1 when mounts file is unreadable" "unexpectedly returned 0"
else
  pass "_is_mounted_ro returns 1 when mounts file is unreadable"
fi

# 5g. Stacked ro-then-rw mount in mount_usb_pull_auth_ro attempts remount,ro,bind and unmounts fail-closed
STK_ROOT="$TMPDIR_ROOT/stacked_ro_rw"
STK_BIN="$STK_ROOT/bin"
STK_EDGE="$STK_ROOT/edge-core"
STK_CH="$STK_ROOT/chroot"
STK_DST="$STK_CH/data/adb/edge-core/usb-pull-auth"
STK_MOUNTS="$STK_ROOT/proc_mounts"
STK_MOUNT_LOG="$STK_ROOT/mount.log"
STK_UMOUNT_LOG="$STK_ROOT/umount.log"
mkdir -p "$STK_BIN" "$STK_EDGE" "$STK_CH/root/deck/logs" "$STK_DST"
chmod 700 "$STK_EDGE" "$STK_CH" "$STK_CH/root" "$STK_CH/root/deck" "$STK_CH/root/deck/logs" "$STK_CH/data/adb/edge-core" "$STK_DST"
: > "$STK_MOUNT_LOG"
: > "$STK_UMOUNT_LOG"

cat > "$STK_MOUNTS" <<EOF
$STK_EDGE/usb-pull-auth $STK_DST none ro,bind 0 0
$STK_EDGE/usb-pull-auth $STK_DST none rw,bind 0 0
EOF

cat > "$STK_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STK_MOUNT_LOG"
if [ "\${1:-}" = "-o" ] && [ "\${2:-}" = "remount,ro,bind" ]; then
  printf 'remount failed\n' >&2
  exit 32
fi
exit 0
EOF
cat > "$STK_BIN/umount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STK_UMOUNT_LOG"
exit 0
EOF
chmod 755 "$STK_BIN/mount" "$STK_BIN/umount"

PATH="$STK_BIN:$ORIG_PATH"
CH="$STK_CH"
DECK_DIR="$STK_CH/root/deck"
LOG_DIR="$STK_CH/root/deck/logs"
HOST_LOG="$LOG_DIR/deck.log"
PROC_MOUNTS="$STK_MOUNTS"
EDGE_CORE_DIR="$STK_EDGE"
USB_PULL_AUTH_DIR=""
USB_PULL_TOKEN_FILE=""
USB_PULL_LEGACY_TOKEN_FILE=""
USB_PULL_AUTH_DST=""

if mount_usb_pull_auth_ro "$CURRENT_UID" >/dev/null 2>&1; then
  fail "mount_usb_pull_auth_ro fails closed on stacked ro-then-rw when remount fails" "unexpectedly succeeded"
else
  pass "mount_usb_pull_auth_ro fails closed on stacked ro-then-rw when remount fails"
fi
assert_contains "stacked ro-then-rw attempts remount,ro,bind" \
  "-o remount,ro,bind $STK_DST" "$(cat "$STK_MOUNT_LOG")"
assert_contains "stacked ro-then-rw unmounts target fail-closed when remount fails" \
  "$STK_DST" "$(cat "$STK_UMOUNT_LOG")"

# Also verify fail-closed when remount exits 0 but leaves stacked top entry rw in /proc/mounts
: > "$STK_MOUNT_LOG"
: > "$STK_UMOUNT_LOG"
cat > "$STK_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$STK_MOUNT_LOG"
exit 0
EOF
chmod 755 "$STK_BIN/mount"

if mount_usb_pull_auth_ro "$CURRENT_UID" >/dev/null 2>&1; then
  fail "mount_usb_pull_auth_ro fails closed when stacked top entry remains rw after remount" "unexpectedly succeeded"
else
  pass "mount_usb_pull_auth_ro fails closed when stacked top entry remains rw after remount"
fi
assert_contains "stacked ro-then-rw silent no-op remount attempts remount,ro,bind" \
  "-o remount,ro,bind $STK_DST" "$(cat "$STK_MOUNT_LOG")"
assert_contains "stacked ro-then-rw silent no-op remount unmounts target fail-closed" \
  "$STK_DST" "$(cat "$STK_UMOUNT_LOG")"

PATH="$ORIG_PATH"

# ==============================================================================
# 6. End-to-end invocation of boot/stage2-service.sh sourcing real boot/99-deck.sh
# ==============================================================================
E2E_ROOT="$TMPDIR_ROOT/e2e"
E2E_BIN="$E2E_ROOT/bin"
E2E_EDGE="$E2E_ROOT/edge-core"
E2E_CH="$E2E_ROOT/chroot"
E2E_DECK="$E2E_CH/root/deck"
E2E_MOUNTS="$E2E_ROOT/mounts"
E2E_TCP="$E2E_ROOT/tcp"
E2E_KMSG="$E2E_ROOT/kmsg"
E2E_MOUNT_LOG="$E2E_ROOT/mount.log"
mkdir -p "$E2E_BIN" "$E2E_EDGE" "$E2E_CH/proc" "$E2E_CH/dev/pts" "$E2E_DECK/lte" "$E2E_DECK/logs"
chmod 700 "$E2E_EDGE" "$E2E_CH" "$E2E_DECK" "$E2E_DECK/lte" "$E2E_DECK/logs"
: > "$E2E_KMSG"
: > "$E2E_MOUNT_LOG"
: > "$E2E_DECK/logs/deck.log"
chmod 600 "$E2E_DECK/logs/deck.log"
for _f in lte/lte_watch.py rf_collector.py rf_watchdog.py usb_pull.py lte_decode.py rndis_keep.py launch_keep.sh; do
  printf '#!/bin/sh\n' > "$E2E_DECK/$_f"
  chmod 700 "$E2E_DECK/$_f"
done
printf 'proc %s/proc proc rw 0 0\ndev %s/dev tmpfs rw 0 0\ndevpts %s/dev/pts devpts rw 0 0\n' \
  "$E2E_CH" "$E2E_CH" "$E2E_CH" > "$E2E_MOUNTS"
printf '  sl  local_address rem_address   st\n   0: 0100007F:20D0 00000000:0000 0A\n' > "$E2E_TCP"

REAL_STAT=$(command -v stat)
cat > "$E2E_BIN/stat" <<EOF
#!/bin/sh
if [ "\${1:-}" = "-c" ] && [ "\${2:-}" = "%u" ]; then
  echo 0
  exit 0
fi
exec "$REAL_STAT" "\$@"
EOF
cat > "$E2E_BIN/mount" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$E2E_MOUNT_LOG"
if [ "\${1:-}" = "-o" ] && [ "\${2:-}" = "bind" ]; then
  printf '%s %s none rw,bind 0 0\n' "\$3" "\$4" >> "$E2E_MOUNTS"
  if [ -d "\$3" ] && [ -d "\$4" ]; then
    cp -a "\$3"/. "\$4"/ 2>/dev/null || true
  fi
  exit 0
fi
if [ "\${1:-}" = "-o" ] && [ "\${2:-}" = "remount,ro,bind" ]; then
  _tmp="$E2E_MOUNTS.tmp"
  awk -v tgt="\$3" '\$2 == tgt { \$4 = "ro,bind" } { print }' "$E2E_MOUNTS" > "\$_tmp" && mv "\$_tmp" "$E2E_MOUNTS"
  exit 0
fi
exit 0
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
chmod 755 "$E2E_BIN/stat" "$E2E_BIN/mount" "$E2E_BIN/chroot" "$E2E_BIN/pgrep" "$E2E_BIN/pkill" "$E2E_BIN/am"

# Copy 99-deck.sh into temp dir with 0700 so _s2_verify_trusted_file passes
E2E_LIB="$E2E_ROOT/99-deck.sh"
cp "$REPO_ROOT/boot/99-deck.sh" "$E2E_LIB"
chmod 700 "$E2E_LIB"

PATH="$E2E_BIN:$ORIG_PATH" \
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

E2E_HOST_TOK="$E2E_EDGE/usb-pull-auth/usb_pull_token"
E2E_CH_TOK="$E2E_CH/data/adb/edge-core/usb-pull-auth/usb_pull_token"
if [ -f "$E2E_HOST_TOK" ] && [ ! -L "$E2E_HOST_TOK" ]; then
  pass "stage2-service.sh end-to-end creates usb-pull-auth/usb_pull_token on clean edge-core"
else
  fail "stage2-service.sh end-to-end creates usb-pull-auth/usb_pull_token on clean edge-core" "file missing"
fi
assert_eq "stage2-service.sh end-to-end token mode is 600" "600" "$(get_mode "$E2E_HOST_TOK")"
E2E_TOK1=$(tr -d '\r\n' < "$E2E_HOST_TOK")
assert_eq "stage2-service.sh end-to-end token length is 64" "64" "${#E2E_TOK1}"
if [ -f "$E2E_CH_TOK" ]; then
  assert_eq "stage2-service.sh end-to-end mounts token into chroot" "$E2E_TOK1" "$(tr -d '\r\n' < "$E2E_CH_TOK")"
else
  fail "stage2-service.sh end-to-end mounts token into chroot" "chroot token missing"
fi
if _is_mounted_ro "$E2E_CH/data/adb/edge-core/usb-pull-auth" "$E2E_MOUNTS"; then
  pass "stage2-service.sh end-to-end remounts chroot usb-pull-auth read-only"
else
  fail "stage2-service.sh end-to-end remounts chroot usb-pull-auth read-only" "not ro in mounts"
fi

# Second run must preserve the provisioned token
PATH="$E2E_BIN:$ORIG_PATH" \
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

E2E_TOK2=$(tr -d '\r\n' < "$E2E_HOST_TOK")
assert_eq "stage2-service.sh end-to-end preserves existing token" "$E2E_TOK1" "$E2E_TOK2"

# 6b. Stage 2 refuses usb_pull and marks DEGRADED when edge-core/usb-pull-auth is a symlink
SYM_E2E_ROOT="$TMPDIR_ROOT/e2e_symlink_fail"
SYM_E2E_BIN="$SYM_E2E_ROOT/bin"
SYM_E2E_EDGE="$SYM_E2E_ROOT/edge-core"
SYM_E2E_CH="$SYM_E2E_ROOT/chroot"
SYM_E2E_DECK="$SYM_E2E_CH/root/deck"
SYM_E2E_MOUNTS="$SYM_E2E_ROOT/mounts"
SYM_E2E_TCP="$SYM_E2E_ROOT/tcp"
SYM_E2E_KMSG="$SYM_E2E_ROOT/kmsg"
SYM_E2E_CHROOT_LOG="$SYM_E2E_ROOT/chroot.log"
SYM_E2E_OUTSIDE="$SYM_E2E_ROOT/outside_auth"
mkdir -p "$SYM_E2E_BIN" "$SYM_E2E_EDGE" "$SYM_E2E_CH/proc" "$SYM_E2E_CH/dev/pts" \
  "$SYM_E2E_DECK/lte" "$SYM_E2E_DECK/logs" "$SYM_E2E_OUTSIDE"
chmod 700 "$SYM_E2E_EDGE" "$SYM_E2E_CH" "$SYM_E2E_DECK" "$SYM_E2E_DECK/lte" "$SYM_E2E_DECK/logs" "$SYM_E2E_OUTSIDE"
ln -s "$SYM_E2E_OUTSIDE" "$SYM_E2E_EDGE/usb-pull-auth"
: > "$SYM_E2E_KMSG"
: > "$SYM_E2E_CHROOT_LOG"
: > "$SYM_E2E_DECK/logs/deck.log"
chmod 600 "$SYM_E2E_DECK/logs/deck.log"
for _f in lte/lte_watch.py rf_collector.py rf_watchdog.py usb_pull.py lte_decode.py rndis_keep.py launch_keep.sh; do
  printf '#!/bin/sh\n' > "$SYM_E2E_DECK/$_f"
  chmod 700 "$SYM_E2E_DECK/$_f"
done
printf 'proc %s/proc proc rw 0 0\ndev %s/dev tmpfs rw 0 0\ndevpts %s/dev/pts devpts rw 0 0\n' \
  "$SYM_E2E_CH" "$SYM_E2E_CH" "$SYM_E2E_CH" > "$SYM_E2E_MOUNTS"
printf '  sl  local_address rem_address   st\n   0: 0100007F:20D0 00000000:0000 0A\n' > "$SYM_E2E_TCP"

cp "$E2E_BIN/stat" "$E2E_BIN/pgrep" "$E2E_BIN/pkill" "$E2E_BIN/am" "$SYM_E2E_BIN/"
cat > "$SYM_E2E_BIN/mount" <<EOF
#!/bin/sh
if [ "\${1:-}" = "-o" ] && [ "\${2:-}" = "bind" ]; then
  if [ ! -e "\$3" ]; then
    echo "mount: \$3: No such file or directory" >&2
    exit 1
  fi
  printf '%s %s none rw,bind 0 0\n' "\$3" "\$4" >> "$SYM_E2E_MOUNTS"
  exit 0
fi
exit 0
EOF
cat > "$SYM_E2E_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$SYM_E2E_CHROOT_LOG"
exit 0
EOF
chmod 755 "$SYM_E2E_BIN/mount" "$SYM_E2E_BIN/chroot"

PATH="$SYM_E2E_BIN:$ORIG_PATH" \
  MOUNT_MAX_ATTEMPTS=1 \
  MOUNT_INITIAL_DELAY=0 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$SYM_E2E_EDGE" \
  STAGE2_LOG="$SYM_E2E_EDGE/stage2-boot.log" \
  STAGE2_HEALTH_FILE="$SYM_E2E_EDGE/stage2-health.state" \
  STAGE2_DECK_LOG="$SYM_E2E_DECK/logs/deck.log" \
  DECK_BOOT_LIB="$E2E_LIB" \
  CH="$SYM_E2E_CH" \
  KMSG="$SYM_E2E_KMSG" \
  PROC_MOUNTS="$SYM_E2E_MOUNTS" \
  PROC_NET_TCP="$SYM_E2E_TCP" \
  PROC_NET_TCP6="" \
  WIFI_SOCKETS_SRC="$SYM_E2E_ROOT/missing_wifi" \
  WIFI_SOCKETS_DST="$SYM_E2E_CH/data/misc/wifi/sockets" \
  sh "$REPO_ROOT/boot/stage2-service.sh" >/dev/null 2>&1

if grep -q '^status=DEGRADED$' "$SYM_E2E_EDGE/stage2-health.state" 2>/dev/null && \
   grep -q '^phase=stage2_daemons$' "$SYM_E2E_EDGE/stage2-health.state" 2>/dev/null && \
   grep -q '^last_error=.*usb_pull' "$SYM_E2E_EDGE/stage2-health.state" 2>/dev/null; then
  pass "stage2-service.sh symlink auth failure records DEGRADED stage2_daemons health"
else
  fail "stage2-service.sh symlink auth failure records DEGRADED stage2_daemons health" \
    "got: $(cat "$SYM_E2E_EDGE/stage2-health.state" 2>/dev/null || echo missing)"
fi

if grep -q '\[STAGE2\] ERROR: REFUSED usb_pull: .*is a symlink' "$SYM_E2E_EDGE/stage2-boot.log" 2>/dev/null; then
  pass "stage2-service.sh symlink auth failure logs real symlink reason to stage2-boot.log"
else
  fail "stage2-service.sh symlink auth failure logs real symlink reason to stage2-boot.log" \
    "stage2-boot.log missing symlink refusal"
fi

if ! grep -q 'usb_pull\.py' "$SYM_E2E_CHROOT_LOG" 2>/dev/null && \
   ! grep -q 'usb_pull launched' "$SYM_E2E_EDGE/stage2-boot.log" 2>/dev/null; then
  pass "stage2-service.sh symlink auth failure skips launching usb_pull.py"
else
  fail "stage2-service.sh symlink auth failure skips launching usb_pull.py" "usb_pull.py was launched"
fi

if grep -q 'launch_keep\.sh' "$SYM_E2E_CHROOT_LOG" 2>/dev/null; then
  pass "stage2-service.sh symlink auth failure still launches healthy daemons"
else
  fail "stage2-service.sh symlink auth failure still launches healthy daemons" "launch_keep.sh not launched"
fi

if grep -q 'usb-pull-auth provisioning failed (.*is a symlink)' "$SYM_E2E_DECK/logs/deck.log" 2>/dev/null && \
   ! grep -q 'unknown error' "$SYM_E2E_DECK/logs/deck.log" 2>/dev/null; then
  pass "stage2-service.sh symlink auth failure logs real TRUST_ERR in deck.log without unknown error"
else
  fail "stage2-service.sh symlink auth failure logs real TRUST_ERR in deck.log without unknown error" \
    "deck.log: $(cat "$SYM_E2E_DECK/logs/deck.log" 2>/dev/null)"
fi

# 6c. Stage 2 refuses usb_pull and marks DEGRADED when remount,ro,bind fails
RO_E2E_ROOT="$TMPDIR_ROOT/e2e_remount_fail"
RO_E2E_BIN="$RO_E2E_ROOT/bin"
RO_E2E_EDGE="$RO_E2E_ROOT/edge-core"
RO_E2E_CH="$RO_E2E_ROOT/chroot"
RO_E2E_DECK="$RO_E2E_CH/root/deck"
RO_E2E_MOUNTS="$RO_E2E_ROOT/mounts"
RO_E2E_TCP="$RO_E2E_ROOT/tcp"
RO_E2E_KMSG="$RO_E2E_ROOT/kmsg"
RO_E2E_CHROOT_LOG="$RO_E2E_ROOT/chroot.log"
mkdir -p "$RO_E2E_BIN" "$RO_E2E_EDGE" "$RO_E2E_CH/proc" "$RO_E2E_CH/dev/pts" \
  "$RO_E2E_DECK/lte" "$RO_E2E_DECK/logs"
chmod 700 "$RO_E2E_EDGE" "$RO_E2E_CH" "$RO_E2E_DECK" "$RO_E2E_DECK/lte" "$RO_E2E_DECK/logs"
: > "$RO_E2E_KMSG"
: > "$RO_E2E_CHROOT_LOG"
: > "$RO_E2E_DECK/logs/deck.log"
chmod 600 "$RO_E2E_DECK/logs/deck.log"
for _f in lte/lte_watch.py rf_collector.py rf_watchdog.py usb_pull.py lte_decode.py rndis_keep.py launch_keep.sh; do
  printf '#!/bin/sh\n' > "$RO_E2E_DECK/$_f"
  chmod 700 "$RO_E2E_DECK/$_f"
done
printf 'proc %s/proc proc rw 0 0\ndev %s/dev tmpfs rw 0 0\ndevpts %s/dev/pts devpts rw 0 0\n' \
  "$RO_E2E_CH" "$RO_E2E_CH" "$RO_E2E_CH" > "$RO_E2E_MOUNTS"
printf '  sl  local_address rem_address   st\n   0: 0100007F:20D0 00000000:0000 0A\n' > "$RO_E2E_TCP"

cp "$E2E_BIN/stat" "$E2E_BIN/pgrep" "$E2E_BIN/pkill" "$E2E_BIN/am" "$RO_E2E_BIN/"
cat > "$RO_E2E_BIN/mount" <<EOF
#!/bin/sh
if [ "\${1:-}" = "-o" ] && [ "\${2:-}" = "bind" ]; then
  if [ ! -e "\$3" ]; then
    echo "mount: \$3: No such file or directory" >&2
    exit 1
  fi
  printf '%s %s none rw,bind 0 0\n' "\$3" "\$4" >> "$RO_E2E_MOUNTS"
  exit 0
fi
if [ "\${1:-}" = "-o" ] && [ "\${2:-}" = "remount,ro,bind" ]; then
  echo "mount: permission denied" >&2
  exit 1
fi
exit 0
EOF
cat > "$RO_E2E_BIN/umount" <<EOF
#!/bin/sh
_tmp="$RO_E2E_MOUNTS.tmp"
awk -v tgt="\$1" '\$2 != tgt { print }' "$RO_E2E_MOUNTS" > "\$_tmp" && mv "\$_tmp" "$RO_E2E_MOUNTS"
exit 0
EOF
cat > "$RO_E2E_BIN/chroot" <<EOF
#!/bin/sh
printf '%s\n' "\$*" >> "$RO_E2E_CHROOT_LOG"
exit 0
EOF
chmod 755 "$RO_E2E_BIN/mount" "$RO_E2E_BIN/umount" "$RO_E2E_BIN/chroot"

PATH="$RO_E2E_BIN:$ORIG_PATH" \
  MOUNT_MAX_ATTEMPTS=1 \
  MOUNT_INITIAL_DELAY=0 \
  STAGE2_WAIT_MAX_CYCLES=1 \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  EDGE_CORE_DIR="$RO_E2E_EDGE" \
  STAGE2_LOG="$RO_E2E_EDGE/stage2-boot.log" \
  STAGE2_HEALTH_FILE="$RO_E2E_EDGE/stage2-health.state" \
  STAGE2_DECK_LOG="$RO_E2E_DECK/logs/deck.log" \
  DECK_BOOT_LIB="$E2E_LIB" \
  CH="$RO_E2E_CH" \
  KMSG="$RO_E2E_KMSG" \
  PROC_MOUNTS="$RO_E2E_MOUNTS" \
  PROC_NET_TCP="$RO_E2E_TCP" \
  PROC_NET_TCP6="" \
  WIFI_SOCKETS_SRC="$RO_E2E_ROOT/missing_wifi" \
  WIFI_SOCKETS_DST="$RO_E2E_CH/data/misc/wifi/sockets" \
  sh "$REPO_ROOT/boot/stage2-service.sh" >/dev/null 2>&1

if grep -q '^status=DEGRADED$' "$RO_E2E_EDGE/stage2-health.state" 2>/dev/null && \
   grep -q '^phase=stage2_daemons$' "$RO_E2E_EDGE/stage2-health.state" 2>/dev/null && \
   grep -q '^last_error=.*usb_pull' "$RO_E2E_EDGE/stage2-health.state" 2>/dev/null; then
  pass "stage2-service.sh remount,ro,bind failure records DEGRADED stage2_daemons health"
else
  fail "stage2-service.sh remount,ro,bind failure records DEGRADED stage2_daemons health" \
    "got: $(cat "$RO_E2E_EDGE/stage2-health.state" 2>/dev/null || echo missing)"
fi

if grep -q '\[STAGE2\] ERROR: REFUSED usb_pull: failed to remount .* read-only' "$RO_E2E_EDGE/stage2-boot.log" 2>/dev/null; then
  pass "stage2-service.sh remount,ro,bind failure logs remount error to stage2-boot.log"
else
  fail "stage2-service.sh remount,ro,bind failure logs remount error to stage2-boot.log" \
    "stage2-boot.log missing remount refusal"
fi

if ! grep -q 'usb_pull\.py' "$RO_E2E_CHROOT_LOG" 2>/dev/null && \
   ! grep -q 'usb_pull launched' "$RO_E2E_EDGE/stage2-boot.log" 2>/dev/null; then
  pass "stage2-service.sh remount,ro,bind failure skips launching usb_pull.py"
else
  fail "stage2-service.sh remount,ro,bind failure skips launching usb_pull.py" "usb_pull.py was launched"
fi

if grep -q 'launch_keep\.sh' "$RO_E2E_CHROOT_LOG" 2>/dev/null; then
  pass "stage2-service.sh remount,ro,bind failure still launches healthy daemons"
else
  fail "stage2-service.sh remount,ro,bind failure still launches healthy daemons" "launch_keep.sh not launched"
fi

if grep -q 'failed to remount .* read-only' "$RO_E2E_DECK/logs/deck.log" 2>/dev/null && \
   ! grep -q 'unknown error' "$RO_E2E_DECK/logs/deck.log" 2>/dev/null; then
  pass "stage2-service.sh remount,ro,bind failure logs remount error in deck.log without unknown error"
else
  fail "stage2-service.sh remount,ro,bind failure logs remount error in deck.log without unknown error" \
    "deck.log: $(cat "$RO_E2E_DECK/logs/deck.log" 2>/dev/null)"
fi

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
