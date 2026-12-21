#!/bin/sh
# POSIX shell tests for boot/99-deck.sh + boot/stage2-service.sh USB pull token
# directory bind-mounting, provisioning, legacy migration, and chroot resolution.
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
ORIG_PATH="$PATH"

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
    *) fail "$_name" "expected output to contain '$_needle', got '$_haystack'" ;;
  esac
}

assert_not_contains() {
  _name="$1"
  _needle="$2"
  _haystack="$3"
  case "$_haystack" in
    *"$_needle"*) fail "$_name" "expected output NOT to contain '$_needle'" ;;
    *) pass "$_name" ;;
  esac
}

get_mode() {
  stat -c '%a' "$1" 2>/dev/null || stat -f '%Lp' "$1" 2>/dev/null
}

get_health_field() {
  _ghf_file="$1"
  _ghf_key="$2"
  [ -f "$_ghf_file" ] || { printf ''; return 0; }
  awk -F= -v k="$_ghf_key" '$1 == k { sub(/^[^=]*=/, ""); print; exit }' "$_ghf_file"
}

# Resolve deck/usb_pull.py's default TOKEN_FILE inside a chroot root by consulting
# the recorded bind mounts in $PROC_MOUNTS. If the token's directory is NOT
# bind-mounted into the chroot, this resolves to $CHROOT_ROOT + TOKEN_FILE (which
# will be missing when the token was only written on the host).
resolve_chroot_usb_pull_token() {
  _rc_ch="$1"
  _rc_mounts="$2"
  env -u USB_PULL_TOKEN -u USB_PULL_TOKEN_FILE python3 - "$_rc_ch" "$_rc_mounts" "$REPO_ROOT/deck" <<'PY'
import os
import sys

ch_root = os.path.abspath(sys.argv[1])
mounts_file = sys.argv[2]
deck_dir = sys.argv[3]
sys.path.insert(0, deck_dir)
import usb_pull  # noqa: E402

token_rel = usb_pull.TOKEN_FILE
chroot_target = os.path.normpath(ch_root + token_rel)

# Parse recorded bind mounts: "<src> <dst> <fstype> <opts> ..."
bind_mounts = []
if os.path.isfile(mounts_file):
    with open(mounts_file, "r", encoding="utf-8") as fh:
        for line in fh:
            parts = line.strip().split()
            if len(parts) >= 4 and "bind" in parts[3].split(","):
                bind_mounts.append((os.path.normpath(parts[0]), os.path.normpath(parts[1])))

# Longest-prefix match against bind mount destinations
resolved = chroot_target
best_len = -1
for src, dst in bind_mounts:
    if chroot_target == dst or chroot_target.startswith(dst + os.sep):
        if len(dst) > best_len:
            best_len = len(dst)
            suffix = chroot_target[len(dst):].lstrip(os.sep)
            resolved = os.path.join(src, suffix) if suffix else src

tok = usb_pull.load_token(token_file=resolved, require_root_owner=False)
print(tok or "")
PY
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

# Verify deck/usb_pull.py default TOKEN_FILE points to the dedicated auth directory
DEFAULT_PY_TOKEN_FILE=$(env -u USB_PULL_TOKEN_FILE python3 -c "
import sys
sys.path.insert(0, '$REPO_ROOT/deck')
import usb_pull
print(usb_pull.TOKEN_FILE)
")
assert_eq "deck/usb_pull.py default TOKEN_FILE is in usb_pull_auth dir" \
  "/data/adb/edge-core/usb_pull_auth/usb_pull_token" "$DEFAULT_PY_TOKEN_FILE"

# Source stage2-service.sh library helpers
DECK_STAGE2_LIB_ONLY=1
KMSG="$TMPDIR_ROOT/kmsg"
: > "$KMSG"
# shellcheck source=../boot/stage2-service.sh
. "$REPO_ROOT/boot/stage2-service.sh"

# ==============================================================================
# 2. Clean usb_pull_auth dir creates 0600 64-char hex token
# ==============================================================================
CLEAN_DIR="$TMPDIR_ROOT/clean/edge-core/usb_pull_auth"
mkdir -p "$CLEAN_DIR"
chmod 700 "$CLEAN_DIR"
TOK_FILE="$CLEAN_DIR/usb_pull_token"

if _s2_provision_usb_pull_token "$TOK_FILE" "$CURRENT_UID" >/dev/null 2>&1; then
  pass "provisions usb_pull_token on clean usb_pull_auth directory"
else
  fail "provisions usb_pull_token on clean usb_pull_auth directory" "non-zero exit"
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

# ==============================================================================
# 3. Re-running does not overwrite existing token
# ==============================================================================
if _s2_provision_usb_pull_token "$TOK_FILE" "$CURRENT_UID" >/dev/null 2>&1; then
  pass "re-running provisioning succeeds when token exists"
else
  fail "re-running provisioning succeeds when token exists" "non-zero exit"
fi

TOK_VAL_AFTER=$(tr -d '\r\n' < "$TOK_FILE")
assert_eq "existing usb_pull_token is not overwritten" "$TOK_VAL" "$TOK_VAL_AFTER"

# ==============================================================================
# 4. Missing parent directory is created with 0700 and token provisioned
# ==============================================================================
NEW_PARENT="$TMPDIR_ROOT/new_parent/edge-core/usb_pull_auth"
NEW_TOK="$NEW_PARENT/usb_pull_token"
if _s2_provision_usb_pull_token "$NEW_TOK" "$CURRENT_UID" >/dev/null 2>&1; then
  pass "creates missing usb_pull_auth dir and provisions token"
else
  fail "creates missing usb_pull_auth dir and provisions token" "non-zero exit"
fi
assert_eq "created usb_pull_auth dir mode is 700" "700" "$(get_mode "$NEW_PARENT")"
assert_eq "created token mode is 600" "600" "$(get_mode "$NEW_TOK")"

# ==============================================================================
# 5. Legacy host /data/adb/edge-core/usb_pull_token upgrade migration
# ==============================================================================
MIG_EDGE="$TMPDIR_ROOT/migrate/edge-core"
mkdir -p "$MIG_EDGE"
chmod 700 "$MIG_EDGE"
LEGACY_SECRET="0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
LEGACY_FILE="$MIG_EDGE/usb_pull_token"
printf '%s\n' "$LEGACY_SECRET" > "$LEGACY_FILE"
chmod 600 "$LEGACY_FILE"
MIG_NEW_FILE="$MIG_EDGE/usb_pull_auth/usb_pull_token"

if _s2_provision_usb_pull_token "$MIG_NEW_FILE" "$CURRENT_UID" "$LEGACY_FILE" >/dev/null 2>&1; then
  pass "migrates legacy usb_pull_token cleanly into usb_pull_auth"
else
  fail "migrates legacy usb_pull_token cleanly into usb_pull_auth" "non-zero exit"
fi
assert_eq "migrated token preserves exact legacy secret" "$LEGACY_SECRET" "$(tr -d '\r\n' < "$MIG_NEW_FILE")"
assert_eq "migrated token mode is 600" "600" "$(get_mode "$MIG_NEW_FILE")"
assert_eq "migrated usb_pull_auth dir mode is 700" "700" "$(get_mode "$MIG_EDGE/usb_pull_auth")"

# Existing active secret in usb_pull_auth must NOT be overwritten by legacy file
printf '%s\n' "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff" > "$LEGACY_FILE"
if _s2_provision_usb_pull_token "$MIG_NEW_FILE" "$CURRENT_UID" "$LEGACY_FILE" >/dev/null 2>&1; then
  pass "re-running with legacy file present succeeds"
else
  fail "re-running with legacy file present succeeds" "non-zero exit"
fi
assert_eq "active secret in usb_pull_auth is never overwritten by legacy file" \
  "$LEGACY_SECRET" "$(tr -d '\r\n' < "$MIG_NEW_FILE")"

# ==============================================================================
# 6. Symlink and unsafe-permission refusals (fail-closed)
# ==============================================================================
SYM_DIR="$TMPDIR_ROOT/sym/edge-core/usb_pull_auth"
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

BAD_DIR="$TMPDIR_ROOT/bad_dir/edge-core/usb_pull_auth"
mkdir -p "$BAD_DIR"
chmod 777 "$BAD_DIR"
if _s2_provision_usb_pull_token "$BAD_DIR/usb_pull_token" "$CURRENT_UID" >/dev/null 2>&1; then
  fail "refuses group/world-writable usb_pull_auth dir" "unexpectedly succeeded"
else
  pass "refuses group/world-writable usb_pull_auth dir"
fi
if [ ! -e "$BAD_DIR/usb_pull_token" ]; then
  pass "no token created in group/world-writable dir"
else
  fail "no token created in group/world-writable dir" "file exists"
fi

READABLE_DIR="$TMPDIR_ROOT/readable_dir/edge-core/usb_pull_auth"
mkdir -p "$READABLE_DIR"
chmod 755 "$READABLE_DIR"
if _s2_provision_usb_pull_token "$READABLE_DIR/usb_pull_token" "$CURRENT_UID" >/dev/null 2>&1; then
  fail "refuses group/world-readable (0755) usb_pull_auth dir" "unexpectedly succeeded"
else
  pass "refuses group/world-readable (0755) usb_pull_auth dir"
fi

# ==============================================================================
# 7. boot/99-deck.sh prep() bind-mount setup, idempotency, isolation & refusals
# ==============================================================================
run_prep_test() {
  _pt_name="$1"
  _pt_dir="$TMPDIR_ROOT/prep_${_pt_name}"
  _pt_bin="$_pt_dir/bin"
  _pt_ch="$_pt_dir/chroot"
  _pt_edge="$_pt_dir/host_edge_core"
  _pt_mounts="$_pt_dir/proc_mounts"
  _pt_mlog="$_pt_dir/mount.log"
  _pt_log="$_pt_ch/root/deck/logs/deck.log"
  mkdir -p "$_pt_bin" "$_pt_ch/root/deck/logs" "$_pt_edge"
  chmod 755 "$_pt_ch" "$_pt_ch/root"
  chmod 700 "$_pt_ch/root/deck" "$_pt_ch/root/deck/logs" "$_pt_edge"
  : > "$_pt_mounts"
  : > "$_pt_mlog"
  : > "$_pt_log"
  chmod 600 "$_pt_log"

  _real_stat=$(command -v stat)
  cat > "$_pt_bin/stat" <<EOF
#!/bin/sh
if [ "\${1:-}" = "-c" ] && [ "\${2:-}" = "%u" ]; then
  printf '0\n'
  exit 0
fi
exec "$_real_stat" "\$@"
EOF
  cat > "$_pt_bin/mount" <<EOF
#!/bin/sh
_m_src=""
_m_dst=""
_m_prev=""
for _arg in "\$@"; do
  _m_prev="\$_m_src"
  _m_src="\$_m_dst"
  _m_dst="\$_arg"
done
printf '%s\n' "\$*" >> "$_pt_mlog"
case " \$* " in
  *" -o bind "*)
    printf '%s %s none rw,bind 0 0\n' "\$_m_src" "\$_m_dst" >> "$_pt_mounts"
    ;;
  *)
    printf 'mock %s mock rw 0 0\n' "\$_m_dst" >> "$_pt_mounts"
    ;;
esac
exit 0
EOF
  cat > "$_pt_bin/sleep" <<'EOF'
#!/bin/sh
exit 0
EOF
  chmod 755 "$_pt_bin/stat" "$_pt_bin/mount" "$_pt_bin/sleep"

  PT_DIR="$_pt_dir"
  PT_BIN="$_pt_bin"
  PT_CH="$_pt_ch"
  PT_EDGE="$_pt_edge"
  PT_MOUNTS="$_pt_mounts"
  PT_MLOG="$_pt_mlog"
  PT_LOG="$_pt_log"
}

run_prep_test "clean_and_idempotent"
(
  PATH="$PT_BIN:$ORIG_PATH"
  DECK_BOOT_LIB_ONLY=1
  CH="$PT_CH"
  DECK_DIR="$PT_CH/root/deck"
  LOG_DIR="$PT_CH/root/deck/logs"
  HOST_LOG="$PT_LOG"
  PROC_MOUNTS="$PT_MOUNTS"
  KMSG="$TMPDIR_ROOT/kmsg"
  MOUNT_MAX_ATTEMPTS=2
  MOUNT_INITIAL_DELAY=0
  USB_PULL_AUTH_SRC="$PT_EDGE/usb_pull_auth"
  USB_PULL_AUTH_DST="$PT_CH/data/adb/edge-core/usb_pull_auth"
  # shellcheck source=../boot/99-deck.sh
  . "$REPO_ROOT/boot/99-deck.sh"
  prep
)
assert_eq "99-deck.sh prep() creates host usb_pull_auth with mode 700" "700" "$(get_mode "$PT_EDGE/usb_pull_auth")"
assert_contains "99-deck.sh prep() bind-mounts usb_pull_auth into chroot" \
  "-o bind $PT_EDGE/usb_pull_auth $PT_CH/data/adb/edge-core/usb_pull_auth" "$(cat "$PT_MLOG")"
assert_not_contains "99-deck.sh prep() never bind-mounts /data/adb/edge-core itself" \
  " $PT_CH/data/adb/edge-core " "$(cat "$PT_MOUNTS")"

# Idempotent second prep() must invoke mount 0 times
: > "$PT_MLOG"
(
  PATH="$PT_BIN:$ORIG_PATH"
  DECK_BOOT_LIB_ONLY=1
  CH="$PT_CH"
  DECK_DIR="$PT_CH/root/deck"
  LOG_DIR="$PT_CH/root/deck/logs"
  HOST_LOG="$PT_LOG"
  PROC_MOUNTS="$PT_MOUNTS"
  KMSG="$TMPDIR_ROOT/kmsg"
  MOUNT_MAX_ATTEMPTS=2
  MOUNT_INITIAL_DELAY=0
  USB_PULL_AUTH_SRC="$PT_EDGE/usb_pull_auth"
  USB_PULL_AUTH_DST="$PT_CH/data/adb/edge-core/usb_pull_auth"
  # shellcheck source=../boot/99-deck.sh
  . "$REPO_ROOT/boot/99-deck.sh"
  prep
)
assert_eq "99-deck.sh second prep() invokes mount 0 times for usb_pull_auth" \
  "0" "$(grep -c 'usb_pull_auth' "$PT_MLOG" || true)"

# Symlink refusal on host source and chroot target parent
run_prep_test "symlink_refusal"
ln -s "$TMPDIR_ROOT" "$PT_EDGE/usb_pull_auth"
(
  PATH="$PT_BIN:$ORIG_PATH"
  DECK_BOOT_LIB_ONLY=1
  CH="$PT_CH"
  DECK_DIR="$PT_CH/root/deck"
  LOG_DIR="$PT_CH/root/deck/logs"
  HOST_LOG="$PT_LOG"
  PROC_MOUNTS="$PT_MOUNTS"
  KMSG="$TMPDIR_ROOT/kmsg"
  MOUNT_MAX_ATTEMPTS=1
  MOUNT_INITIAL_DELAY=0
  USB_PULL_AUTH_SRC="$PT_EDGE/usb_pull_auth"
  USB_PULL_AUTH_DST="$PT_CH/data/adb/edge-core/usb_pull_auth"
  # shellcheck source=../boot/99-deck.sh
  . "$REPO_ROOT/boot/99-deck.sh"
  prep
)
assert_eq "99-deck.sh prep() refuses symlinked usb_pull_auth source (0 mounts)" \
  "0" "$(grep -c 'usb_pull_auth' "$PT_MLOG" || true)"

run_prep_test "target_parent_symlink_refusal"
mkdir -p "$PT_CH/data/adb"
ln -s "$TMPDIR_ROOT" "$PT_CH/data/adb/edge-core"
(
  PATH="$PT_BIN:$ORIG_PATH"
  DECK_BOOT_LIB_ONLY=1
  CH="$PT_CH"
  DECK_DIR="$PT_CH/root/deck"
  LOG_DIR="$PT_CH/root/deck/logs"
  HOST_LOG="$PT_LOG"
  PROC_MOUNTS="$PT_MOUNTS"
  KMSG="$TMPDIR_ROOT/kmsg"
  MOUNT_MAX_ATTEMPTS=1
  MOUNT_INITIAL_DELAY=0
  USB_PULL_AUTH_SRC="$PT_EDGE/usb_pull_auth"
  USB_PULL_AUTH_DST="$PT_CH/data/adb/edge-core/usb_pull_auth"
  # shellcheck source=../boot/99-deck.sh
  . "$REPO_ROOT/boot/99-deck.sh"
  prep
)
assert_eq "99-deck.sh prep() refuses symlinked intermediate chroot parent (0 mounts)" \
  "0" "$(grep -c 'usb_pull_auth' "$PT_MLOG" || true)"

# ==============================================================================
# 8. End-to-end boot/stage2-service.sh with real boot/99-deck.sh library
# ==============================================================================
setup_e2e_case() {
  _ec_name="$1"
  _ec_fail_mount="${2:-0}"
  E2E_ROOT="$TMPDIR_ROOT/e2e_${_ec_name}"
  E2E_BIN="$E2E_ROOT/bin"
  E2E_EDGE="$E2E_ROOT/edge-core"
  E2E_CH="$E2E_ROOT/chroot"
  E2E_DECK="$E2E_CH/root/deck"
  E2E_MOUNTS="$E2E_ROOT/mounts"
  E2E_MLOG="$E2E_ROOT/mount.log"
  E2E_TCP="$E2E_ROOT/tcp"
  E2E_KMSG="$E2E_ROOT/kmsg"
  E2E_HEALTH="$E2E_EDGE/stage2-health.state"

  mkdir -p "$E2E_BIN" "$E2E_EDGE" "$E2E_CH/proc" "$E2E_CH/dev/pts" \
    "$E2E_CH/data/misc/wifi/sockets" "$E2E_DECK/lte" "$E2E_DECK/logs"
  chmod 755 "$E2E_CH" "$E2E_CH/root"
  chmod 700 "$E2E_EDGE" "$E2E_DECK" "$E2E_DECK/lte" "$E2E_DECK/logs"
  : > "$E2E_KMSG"
  : > "$E2E_MLOG"
  : > "$E2E_DECK/logs/deck.log"
  chmod 600 "$E2E_DECK/logs/deck.log"
  for _f in lte/lte_watch.py rf_collector.py rf_watchdog.py usb_pull.py lte_decode.py launch_keep.sh; do
    printf '#!/bin/sh\n' > "$E2E_DECK/$_f"
    chmod 700 "$E2E_DECK/$_f"
  done
  cat > "$E2E_MOUNTS" <<EOF
proc $E2E_CH/proc proc rw 0 0
dev $E2E_CH/dev tmpfs rw 0 0
devpts $E2E_CH/dev/pts devpts rw 0 0
tmpfs $E2E_CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF
  printf '  sl  local_address rem_address   st\n   0: 0100007F:20D0 00000000:0000 0A\n' > "$E2E_TCP"

  _real_stat=$(command -v stat)
  cat > "$E2E_BIN/stat" <<EOF
#!/bin/sh
if [ "\${1:-}" = "-c" ] && [ "\${2:-}" = "%u" ]; then
  echo 0
  exit 0
fi
exec "$_real_stat" "\$@"
EOF
  cat > "$E2E_BIN/mount" <<EOF
#!/bin/sh
_m_src=""
_m_dst=""
for _arg in "\$@"; do
  _m_src="\$_m_dst"
  _m_dst="\$_arg"
done
printf '%s\n' "\$*" >> "$E2E_MLOG"
if [ "$_ec_fail_mount" = "1" ]; then
  case "\$_m_dst" in
    *usb_pull_auth)
      printf 'mock mount failure on %s\n' "\$_m_dst" >&2
      exit 32
      ;;
  esac
fi
case " \$* " in
  *" -o bind "*)
    if [ ! -d "\$_m_src" ] || [ -L "\$_m_src" ] || [ ! -d "\$_m_dst" ] || [ -L "\$_m_dst" ]; then
      printf 'invalid bind mount endpoints: %s -> %s\n' "\$_m_src" "\$_m_dst" >&2
      exit 1
    fi
    printf '%s %s none rw,bind 0 0\n' "\$_m_src" "\$_m_dst" >> "$E2E_MOUNTS"
    ;;
  *)
    printf 'mock %s mock rw 0 0\n' "\$_m_dst" >> "$E2E_MOUNTS"
    ;;
esac
exit 0
EOF
  cat > "$E2E_BIN/sleep" <<'EOF'
#!/bin/sh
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
  cat > "$E2E_BIN/setsid" <<'EOF'
#!/bin/sh
exec "$@"
EOF
  chmod 755 "$E2E_BIN/stat" "$E2E_BIN/mount" "$E2E_BIN/sleep" \
    "$E2E_BIN/chroot" "$E2E_BIN/pgrep" "$E2E_BIN/pkill" "$E2E_BIN/am" "$E2E_BIN/setsid"
}

run_e2e_stage2() {
  PATH="$E2E_BIN:$ORIG_PATH" \
    STAGE2_NO_EXEC_LOG=1 \
    STAGE2_WAIT_MAX_CYCLES=1 \
    STAGE2_WAIT_MAX_ATTEMPTS=1 \
    STAGE2_WAIT_INTERVAL=1 \
    MOUNT_MAX_ATTEMPTS=1 \
    MOUNT_INITIAL_DELAY=0 \
    EDGE_CORE_DIR="$E2E_EDGE" \
    STAGE2_HEALTH_FILE="$E2E_HEALTH" \
    STAGE2_DECK_LOG="$E2E_DECK/logs/deck.log" \
    DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
    CH="$E2E_CH" \
    DECK_DIR="$E2E_DECK" \
    LOG_DIR="$E2E_DECK/logs" \
    HOST_LOG="$E2E_DECK/logs/deck.log" \
    KMSG="$E2E_KMSG" \
    PROC_MOUNTS="$E2E_MOUNTS" \
    PROC_NET_TCP="$E2E_TCP" \
    PROC_NET_TCP6="" \
    WIFI_SOCKETS_SRC="$E2E_ROOT/missing_wifi" \
    WIFI_SOCKETS_DST="$E2E_CH/data/misc/wifi/sockets" \
    sh "$REPO_ROOT/boot/stage2-service.sh" >/dev/null 2>&1
}

setup_e2e_case "clean_boot" 0
run_e2e_stage2

E2E_HOST_AUTH_DIR="$E2E_EDGE/usb_pull_auth"
E2E_HOST_TOK="$E2E_HOST_AUTH_DIR/usb_pull_token"
if [ -f "$E2E_HOST_TOK" ] && [ ! -L "$E2E_HOST_TOK" ]; then
  pass "stage2-service.sh end-to-end creates usb_pull_token inside usb_pull_auth"
else
  fail "stage2-service.sh end-to-end creates usb_pull_token inside usb_pull_auth" "file missing"
fi
assert_eq "stage2-service.sh end-to-end auth dir mode is 700" "700" "$(get_mode "$E2E_HOST_AUTH_DIR")"
assert_eq "stage2-service.sh end-to-end token mode is 600" "600" "$(get_mode "$E2E_HOST_TOK")"
E2E_TOK1=$(tr -d '\r\n' < "$E2E_HOST_TOK")
assert_eq "stage2-service.sh end-to-end token length is 64" "64" "${#E2E_TOK1}"
assert_contains "stage2-service.sh bind-mounts usb_pull_auth into chroot" \
  "$E2E_HOST_AUTH_DIR $E2E_CH/data/adb/edge-core/usb_pull_auth none rw,bind" "$(cat "$E2E_MOUNTS")"
assert_eq "stage2-service.sh reports HEALTHY when mount and provisioning succeed" \
  "HEALTHY" "$(get_health_field "$E2E_HEALTH" status)"

# Verify chroot-side token resolution via deck/usb_pull.py load_token()
CHROOT_TOK=$(resolve_chroot_usb_pull_token "$E2E_CH" "$E2E_MOUNTS")
assert_eq "deck/usb_pull.py load_token() resolves provisioned token across chroot boundary" \
  "$E2E_TOK1" "$CHROOT_TOK"

# Verify that without the bind mount, host-only token is NOT visible inside chroot
EMPTY_MOUNTS="$E2E_ROOT/no_bind_mounts"
: > "$EMPTY_MOUNTS"
UNMOUNTED_TOK=$(resolve_chroot_usb_pull_token "$E2E_CH" "$EMPTY_MOUNTS")
assert_eq "host-only token without bind mount is NOT readable inside chroot" "" "$UNMOUNTED_TOK"

# Second run must preserve the provisioned token and remain HEALTHY
run_e2e_stage2
E2E_TOK2=$(tr -d '\r\n' < "$E2E_HOST_TOK")
assert_eq "stage2-service.sh end-to-end preserves existing token" "$E2E_TOK1" "$E2E_TOK2"
assert_eq "stage2-service.sh second run remains HEALTHY" \
  "HEALTHY" "$(get_health_field "$E2E_HEALTH" status)"

# Atomic host rotation via mv -f is immediately visible inside chroot through directory bind mount
ROTATED_SECRET="abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"
printf '%s\n' "$ROTATED_SECRET" > "$E2E_HOST_TOK.rot"
chmod 600 "$E2E_HOST_TOK.rot"
mv -f "$E2E_HOST_TOK.rot" "$E2E_HOST_TOK"
CHROOT_ROTATED=$(resolve_chroot_usb_pull_token "$E2E_CH" "$E2E_MOUNTS")
assert_eq "atomic host mv -f rotation is immediately visible via chroot directory bind mount" \
  "$ROTATED_SECRET" "$CHROOT_ROTATED"

# ==============================================================================
# 9. Failure case: bind mount failure marks stage2-health.state DEGRADED
# ==============================================================================
setup_e2e_case "mount_failure" 1
run_e2e_stage2
assert_eq "mount failure records DEGRADED in stage2-health.state" \
  "DEGRADED" "$(get_health_field "$E2E_HEALTH" status)"
assert_contains "mount failure last_error identifies usb_pull_auth_mount" \
  "usb_pull_auth_mount" "$(get_health_field "$E2E_HEALTH" last_error)"
CHROOT_TOK_FAIL_MNT=$(resolve_chroot_usb_pull_token "$E2E_CH" "$E2E_MOUNTS")
assert_eq "chroot load_token() fails closed when usb_pull_auth mount fails" "" "$CHROOT_TOK_FAIL_MNT"

# ==============================================================================
# 10. Failure case: token provisioning failure marks stage2-health.state DEGRADED
# ==============================================================================
setup_e2e_case "token_symlink_failure" 0
mkdir -p "$E2E_EDGE/usb_pull_auth"
chmod 700 "$E2E_EDGE/usb_pull_auth"
ln -s "$TMPDIR_ROOT/decoy_target" "$E2E_EDGE/usb_pull_auth/usb_pull_token"
run_e2e_stage2
assert_eq "token provisioning failure records DEGRADED in stage2-health.state" \
  "DEGRADED" "$(get_health_field "$E2E_HEALTH" status)"
assert_contains "token provisioning failure last_error identifies usb_pull_token" \
  "usb_pull_token" "$(get_health_field "$E2E_HEALTH" last_error)"
CHROOT_TOK_FAIL_PROV=$(resolve_chroot_usb_pull_token "$E2E_CH" "$E2E_MOUNTS")
assert_eq "chroot load_token() fails closed when usb_pull_token is symlinked" "" "$CHROOT_TOK_FAIL_PROV"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
