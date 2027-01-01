#!/bin/sh
# POSIX shell unit tests for boot/restore-adb-keys.sh and boot/patch-boot-adb-keys.sh.
# Zero external dependencies; runnable with `sh tests/test_adb_keys_restore.sh`.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/adb_keys_restore_test.XXXXXX") || {
  printf 'FAIL: could not create temp dir\n' >&2
  exit 1
}
trap 'rm -rf "$TMPDIR_ROOT"' EXIT INT TERM

CURRENT_UID=$(id -u)
ORIG_PATH="$PATH"

assert_pass() {
  _name="$1"
  shift
  if "$@"; then
    PASS=$((PASS + 1))
    printf 'PASS: %s\n' "$_name"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (expected pass, got failure: %s)\n' "$_name" "${TRUST_ERR:-<none>}" >&2
  fi
}

assert_fail() {
  _name="$1"
  shift
  if "$@"; then
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (expected rejection, but passed)\n' "$_name" >&2
  else
    PASS=$((PASS + 1))
    printf 'PASS: %s (rejected: %s)\n' "$_name" "${TRUST_ERR:-<none>}"
  fi
}

assert_eq() {
  _name="$1"
  _expected="$2"
  _actual="$3"
  if [ "$_expected" = "$_actual" ]; then
    PASS=$((PASS + 1))
    printf 'PASS: %s\n' "$_name"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (expected "%s", got "%s")\n' "$_name" "$_expected" "$_actual" >&2
  fi
}

assert_contains() {
  _name="$1"
  _haystack="$2"
  _needle="$3"
  case "$_haystack" in
    *"$_needle"*)
      PASS=$((PASS + 1))
      printf 'PASS: %s\n' "$_name"
      ;;
    *)
      FAIL=$((FAIL + 1))
      printf 'FAIL: %s (expected "%s" to contain "%s")\n' "$_name" "$_haystack" "$_needle" >&2
      ;;
  esac
}

assert_not_contains() {
  _name="$1"
  _haystack="$2"
  _needle="$3"
  case "$_haystack" in
    *"$_needle"*)
      FAIL=$((FAIL + 1))
      printf 'FAIL: %s (expected "%s" not to contain "%s")\n' "$_name" "$_haystack" "$_needle" >&2
      ;;
    *)
      PASS=$((PASS + 1))
      printf 'PASS: %s\n' "$_name"
      ;;
  esac
}

# --- Source boot/restore-adb-keys.sh with LIB_ONLY=1 ---
LIB_ONLY=1
# shellcheck source=../boot/restore-adb-keys.sh
. "$REPO_ROOT/boot/restore-adb-keys.sh"

# Setup mock binaries (chown, chcon, restorecon) to record calls without needing root/SELinux
MOCK_BIN="$TMPDIR_ROOT/mock_bin"
MOCK_LOG="$TMPDIR_ROOT/mock_calls.log"
mkdir -p "$MOCK_BIN"
: > "$MOCK_LOG"

cat > "$MOCK_BIN/chown" <<EOF
#!/bin/sh
printf 'chown %s\n' "\$*" >> "$MOCK_LOG"
exit 0
EOF

cat > "$MOCK_BIN/chcon" <<EOF
#!/bin/sh
printf 'chcon %s\n' "\$*" >> "$MOCK_LOG"
exit 0
EOF

cat > "$MOCK_BIN/restorecon" <<EOF
#!/bin/sh
printf 'restorecon %s\n' "\$*" >> "$MOCK_LOG"
exit 0
EOF

cat > "$MOCK_BIN/sync" <<EOF
#!/bin/sh
printf 'sync\n' >> "$MOCK_LOG"
exit 0
EOF

chmod 755 "$MOCK_BIN/chown" "$MOCK_BIN/chcon" "$MOCK_BIN/restorecon" "$MOCK_BIN/sync"
PATH="$MOCK_BIN:$ORIG_PATH"

# Setup valid source payload
SRC_DIR="$TMPDIR_ROOT/overlay_sbin"
mkdir -p "$SRC_DIR"
chmod 750 "$SRC_DIR"
SRC_KEYS="$SRC_DIR/deck_adb_keys"
KEY1="QAAAAHFWNBIlJicoKSorLC0uLzAxMjM0NTY3ODk6Ozw9Pj9AQUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVpbXF1eX2BhYmNkZWZnaGlqa2xtbm9wcXJzdHV2d3h5ent8fX5/gIGCg4SFhoeIiYqLjI2Oj5CRkpOUlZaXmJmam5ydnp+goaKjpKWmp6ipqqusra6vsLGys7S1tre4ubq7vL2+v8DBwsPExcbHyMnKy8zNzs/Q0dLT1NXW19jZ2tvc3d7f4OHi4+Tl5ufo6err7O3u7/Dx8vP09fb3+Pn6+/z9/v8AAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHyAhIiMkSUpLTE1OT1BRUlNUVVZXWFlaW1xdXl9gYWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1+f4CBgoOEhYaHiImKi4yNjo+QkZKTlJWWl5iZmpucnZ6foKGio6SlpqeoqaqrrK2ur7CxsrO0tba3uLm6u7y9vr/AwcLDxMXGx8jJysvMzc7P0NHS09TV1tfY2drb3N3e3+Dh4uPk5ebn6Onq6+zt7u/w8fLz9PX29/j5+vv8/f7/AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8gISIjJCUmJygpKissLS4vMDEyMzQ1Njc4OTo7PD0+P0BBQkNERUZHSAEAAQA= operator@i9-host"
KEY2="QAAAAHJWNBJKS0xNTk9QUVJTVFVWV1hZWltcXV5fYGFiY2RlZmdoaWprbG1ub3BxcnN0dXZ3eHl6e3x9fn+AgYKDhIWGh4iJiouMjY6PkJGSk5SVlpeYmZqbnJ2en6ChoqOkpaanqKmqq6ytrq+wsbKztLW2t7i5uru8vb6/wMHCw8TFxsfIycrLzM3Oz9DR0tPU1dbX2Nna29zd3t/g4eLj5OXm5+jp6uvs7e7v8PHy8/T19vf4+fr7/P3+/wABAgMEBQYHCAkKCwwNDg8QERITFBUWFxgZGhscHR4fICEiIyQlJicoKSorLC0uLzAxMjM0NTY3ODk6Ozw9Pj9AQUJDREVGR0hJkpOUlZaXmJmam5ydnp+goaKjpKWmp6ipqqusra6vsLGys7S1tre4ubq7vL2+v8DBwsPExcbHyMnKy8zNzs/Q0dLT1NXW19jZ2tvc3d7f4OHi4+Tl5ufo6err7O3u7/Dx8vP09fb3+Pn6+/z9/v8AAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHyAhIiMkJSYnKCkqKywtLi8wMTIzNDU2Nzg5Ojs8PT4/QEFCQ0RFRkdISUpLTE1OT1BRUlNUVVZXWFlaW1xdXl9gYWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1+f4CBgoOEhYaHiImKi4yNjo+QkQEAAQA= backup@workstation"
printf '# operator keys\n%s\r\n\n%s\n%s\n' "$KEY1" "$KEY2" "$KEY1" > "$SRC_KEYS"
chmod 600 "$SRC_KEYS"

# --- Test 1: Restore missing /data/misc/adb and /data/misc/adb/adb_keys ---
DATA_MISC_1="$TMPDIR_ROOT/case1/misc"
mkdir -p "$DATA_MISC_1"
chmod 771 "$DATA_MISC_1"
ADB_DIR_1="$DATA_MISC_1/adb"
ADB_DST_1="$ADB_DIR_1/adb_keys"
: > "$MOCK_LOG"

assert_pass "restore missing /data/misc/adb and adb_keys succeeds" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_1" "$ADB_DST_1" "$CURRENT_UID" "$CURRENT_UID"

assert_eq "created /data/misc/adb has mode 2750" "2750" "$(get_mode "$ADB_DIR_1")"
assert_eq "restored adb_keys has mode 640" "640" "$(get_mode "$ADB_DST_1")"

# Check no leftover sibling temp files
LEFTOVER=$(ls -A "$ADB_DIR_1" | tr '\n' ' ')
assert_eq "no leftover temporary files in adb dir" "adb_keys " "$LEFTOVER"

# Check exact deduplicated content (KEY1 once, KEY2 once, no comments/CR)
EXPECTED_1=$(printf '%s\n%s' "$KEY1" "$KEY2")
ACTUAL_1=$(cat "$ADB_DST_1")
assert_eq "restored adb_keys has deduplicated keys without CR or comments" "$EXPECTED_1" "$ACTUAL_1"

# Check ownership, SELinux, and sync helper invocations
CALLS_1=$(cat "$MOCK_LOG")
assert_contains "chown 1000:2000 invoked on created /data/misc/adb" "$CALLS_1" "chown 1000:2000 $ADB_DIR_1"
assert_contains "chown 1000:2000 invoked on temp adb_keys before atomic mv" "$CALLS_1" "chown 1000:2000 $ADB_DIR_1/.adb_keys.tmp."
assert_contains "chcon u:object_r:adb_keys_file:s0 invoked on adb_keys" "$CALLS_1" "chcon u:object_r:adb_keys_file:s0 $ADB_DST_1"
assert_contains "restorecon invoked on adb_keys" "$CALLS_1" "restorecon $ADB_DST_1"
assert_contains "sync invoked after atomic adb_keys replacement" "$CALLS_1" "sync"

# --- Test 2: Idempotency on already populated adb_keys (inode unchanged, no duplication) ---
INODE_BEFORE=$(stat -c '%i' "$ADB_DST_1" 2>/dev/null || stat -f '%i' "$ADB_DST_1")
: > "$MOCK_LOG"

assert_pass "re-running restore on populated adb_keys succeeds" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_1" "$ADB_DST_1" "$CURRENT_UID" "$CURRENT_UID"

INODE_AFTER=$(stat -c '%i' "$ADB_DST_1" 2>/dev/null || stat -f '%i' "$ADB_DST_1")
assert_eq "idempotent re-run skips file rewrite (inode unchanged)" "$INODE_BEFORE" "$INODE_AFTER"
assert_eq "idempotent re-run preserves exact content without duplication" "$EXPECTED_1" "$(cat "$ADB_DST_1")"

# --- Test 2b/2c: Fast-path ownership preservation (1000:2000) and legacy repair (0:2000 -> 1000:2000) ---
FP_STAT_BIN="$TMPDIR_ROOT/fp_stat_bin"
mkdir -p "$FP_STAT_BIN"
cat > "$FP_STAT_BIN/stat" <<'EOF'
#!/bin/sh
if [ "$1" = "-c" ] && [ "$2" = "%u" ]; then
  if [ "${3:-}" = "${MOCK_FP_DST:-}" ]; then
    printf '%s\n' "${MOCK_FP_DST_UID:-1000}"
  elif [ "${3:-}" = "${MOCK_FP_DIR:-}" ]; then
    printf '1000\n'
  else
    printf '0\n'
  fi
  exit 0
fi
if [ "$1" = "-c" ] && [ "$2" = "%g" ]; then
  if [ "${3:-}" = "${MOCK_FP_DST:-}" ]; then
    printf '%s\n' "${MOCK_FP_DST_GID:-2000}"
  else
    printf '2000\n'
  fi
  exit 0
fi
if [ "$1" = "-c" ] && [ "$2" = "%a" ]; then
  if [ "${3:-}" = "${MOCK_FP_DST:-}" ]; then
    printf '640\n'
  elif [ "${3:-}" = "${MOCK_FP_DIR:-}" ]; then
    printf '2750\n'
  elif [ -d "${3:-}" ]; then
    printf '750\n'
  else
    printf '600\n'
  fi
  exit 0
fi
exit 1
EOF
chmod 755 "$FP_STAT_BIN/stat"

MOCK_FP_DIR="$ADB_DIR_1"
MOCK_FP_DST="$ADB_DST_1"
MOCK_FP_DST_GID="2000"
export MOCK_FP_DIR MOCK_FP_DST MOCK_FP_DST_GID

# 2b: Existing 1000:2000 ownership stays intact without calling chown
MOCK_FP_DST_UID="1000"
export MOCK_FP_DST_UID
INODE_FP_BEFORE=$(stat -c '%i' "$ADB_DST_1" 2>/dev/null || stat -f '%i' "$ADB_DST_1")
: > "$MOCK_LOG"
PATH="$FP_STAT_BIN:$MOCK_BIN:$ORIG_PATH"
assert_pass "fast path succeeds when existing adb_keys is owned by 1000:2000" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_1" "$ADB_DST_1"
PATH="$MOCK_BIN:$ORIG_PATH"
INODE_FP_AFTER=$(stat -c '%i' "$ADB_DST_1" 2>/dev/null || stat -f '%i' "$ADB_DST_1")
CALLS_2B=$(cat "$MOCK_LOG")
assert_eq "fast path with 1000:2000 keeps inode unchanged" "$INODE_FP_BEFORE" "$INODE_FP_AFTER"
assert_not_contains "fast path does not re-chown already 1000:2000 adb_keys" "$CALLS_2B" "chown "

# 2c: Existing legacy 0:2000 ownership is repaired to 1000:2000
MOCK_FP_DST_UID="0"
export MOCK_FP_DST_UID
INODE_FP2_BEFORE=$(stat -c '%i' "$ADB_DST_1" 2>/dev/null || stat -f '%i' "$ADB_DST_1")
: > "$MOCK_LOG"
PATH="$FP_STAT_BIN:$MOCK_BIN:$ORIG_PATH"
assert_pass "fast path succeeds when existing adb_keys is owned by legacy 0:2000" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_1" "$ADB_DST_1"
PATH="$MOCK_BIN:$ORIG_PATH"
INODE_FP2_AFTER=$(stat -c '%i' "$ADB_DST_1" 2>/dev/null || stat -f '%i' "$ADB_DST_1")
CALLS_2C=$(cat "$MOCK_LOG")
assert_eq "fast path repairing 0:2000 keeps inode unchanged" "$INODE_FP2_BEFORE" "$INODE_FP2_AFTER"
assert_contains "fast path repairs 0:2000 adb_keys to 1000:2000" "$CALLS_2C" "chown 1000:2000 $ADB_DST_1"

unset MOCK_FP_DIR MOCK_FP_DST MOCK_FP_DST_UID MOCK_FP_DST_GID

# --- Test 3: Key merging preserves extra existing operator keys ---
DATA_MISC_3="$TMPDIR_ROOT/case3/misc"
ADB_DIR_3="$DATA_MISC_3/adb"
ADB_DST_3="$ADB_DIR_3/adb_keys"
mkdir -p "$ADB_DIR_3"
chmod 750 "$ADB_DIR_3"
EXTRA_KEY="QAAAAHNWNBJvcHFyc3R1dnd4eXp7fH1+f4CBgoOEhYaHiImKi4yNjo+QkZKTlJWWl5iZmpucnZ6foKGio6SlpqeoqaqrrK2ur7CxsrO0tba3uLm6u7y9vr/AwcLDxMXGx8jJysvMzc7P0NHS09TV1tfY2drb3N3e3+Dh4uPk5ebn6Onq6+zt7u/w8fLz9PX29/j5+vv8/f7/AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8gISIjJCUmJygpKissLS4vMDEyMzQ1Njc4OTo7PD0+P0BBQkNERUZHSElKS0xNTk9QUVJTVFVWV1hZWltcXV5fYGFiY2RlZmdoaWprbG1u29zd3t/g4eLj5OXm5+jp6uvs7e7v8PHy8/T19vf4+fr7/P3+/wABAgMEBQYHCAkKCwwNDg8QERITFBUWFxgZGhscHR4fICEiIyQlJicoKSorLC0uLzAxMjM0NTY3ODk6Ozw9Pj9AQUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVpbXF1eX2BhYmNkZWZnaGlqa2xtbm9wcXJzdHV2d3h5ent8fX5/gIGCg4SFhoeIiYqLjI2Oj5CRkpOUlZaXmJmam5ydnp+goaKjpKWmp6ipqqusra6vsLGys7S1tre4ubq7vL2+v8DBwsPExcbHyMnKy8zNzs/Q0dLT1NXW19jZ2gEAAQA= existing@laptop"
# Intentionally omit trailing newline on existing file and include KEY1 already
printf '%s\n%s' "$EXTRA_KEY" "$KEY1" > "$ADB_DST_3"
chmod 640 "$ADB_DST_3"

assert_pass "merging missing baked keys into existing adb_keys succeeds" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_3" "$ADB_DST_3" "$CURRENT_UID" "$CURRENT_UID"

EXPECTED_3=$(printf '%s\n%s\n%s' "$EXTRA_KEY" "$KEY1" "$KEY2")
assert_eq "merged adb_keys preserves extra key and appends only missing baked key" "$EXPECTED_3" "$(cat "$ADB_DST_3")"
assert_eq "merged adb_keys has mode 640" "640" "$(get_mode "$ADB_DST_3")"

# --- Test 4: Restore empty existing adb_keys atomically ---
DATA_MISC_4="$TMPDIR_ROOT/case4/misc"
ADB_DIR_4="$DATA_MISC_4/adb"
ADB_DST_4="$ADB_DIR_4/adb_keys"
mkdir -p "$ADB_DIR_4"
chmod 750 "$ADB_DIR_4"
: > "$ADB_DST_4"
chmod 640 "$ADB_DST_4"

assert_pass "restoring empty existing adb_keys succeeds" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_4" "$ADB_DST_4" "$CURRENT_UID" "$CURRENT_UID"
assert_eq "empty adb_keys populated with baked keys" "$EXPECTED_1" "$(cat "$ADB_DST_4")"

# --- Test 5: Symlink refusal (fail-closed, zero target modification) ---
# 5a. Source payload is a symlink
SYM_SRC="$SRC_DIR/sym_keys"
ln -s "$SRC_KEYS" "$SYM_SRC"
DATA_MISC_5A="$TMPDIR_ROOT/case5a/misc"
mkdir -p "$DATA_MISC_5A"
assert_fail "symlinked source payload is refused" \
  restore_adb_keys "$SYM_SRC" "$DATA_MISC_5A/adb" "$DATA_MISC_5A/adb/adb_keys" "$CURRENT_UID" "$CURRENT_UID"
assert_contains "symlink source error mentions symlink" "$TRUST_ERR" "symlink"
assert_eq "target dir not created when source is symlink" "0" "$([ -e "$DATA_MISC_5A/adb" ] && printf 1 || printf 0)"

# 5b. Source parent directory is a symlink
SYM_SRC_DIR="$TMPDIR_ROOT/sym_overlay_sbin"
ln -s "$SRC_DIR" "$SYM_SRC_DIR"
assert_fail "source inside symlinked parent directory is refused" \
  restore_adb_keys "$SYM_SRC_DIR/deck_adb_keys" "$DATA_MISC_5A/adb" "$DATA_MISC_5A/adb/adb_keys" "$CURRENT_UID" "$CURRENT_UID"
assert_contains "symlink source parent error mentions symlink" "$TRUST_ERR" "symlink"

# 5c. /data/misc/adb is a symlink
DATA_MISC_5C="$TMPDIR_ROOT/case5c/misc"
REAL_VICTIM_DIR="$TMPDIR_ROOT/case5c/victim_dir"
mkdir -p "$DATA_MISC_5C" "$REAL_VICTIM_DIR"
chmod 750 "$REAL_VICTIM_DIR"
ln -s "$REAL_VICTIM_DIR" "$DATA_MISC_5C/adb"
assert_fail "symlinked /data/misc/adb is refused" \
  restore_adb_keys "$SRC_KEYS" "$DATA_MISC_5C/adb" "$DATA_MISC_5C/adb/adb_keys" "$CURRENT_UID" "$CURRENT_UID"
assert_contains "symlink adb dir error mentions symlink" "$TRUST_ERR" "symlink"
assert_eq "victim dir untouched when /data/misc/adb is symlink" "0" "$([ -e "$REAL_VICTIM_DIR/adb_keys" ] && printf 1 || printf 0)"

# 5d. /data/misc/adb/adb_keys is a symlink to another file
DATA_MISC_5D="$TMPDIR_ROOT/case5d/misc"
ADB_DIR_5D="$DATA_MISC_5D/adb"
VICTIM_FILE="$TMPDIR_ROOT/case5d/victim.txt"
mkdir -p "$ADB_DIR_5D"
chmod 750 "$ADB_DIR_5D"
printf 'DO_NOT_TOUCH\n' > "$VICTIM_FILE"
chmod 640 "$VICTIM_FILE"
ln -s "$VICTIM_FILE" "$ADB_DIR_5D/adb_keys"
assert_fail "symlinked /data/misc/adb/adb_keys is refused" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_5D" "$ADB_DIR_5D/adb_keys" "$CURRENT_UID" "$CURRENT_UID"
assert_contains "symlink adb_keys error mentions symlink" "$TRUST_ERR" "symlink"
assert_eq "victim file untouched when adb_keys is symlink" "DO_NOT_TOUCH" "$(cat "$VICTIM_FILE")"

# 5e. /data/misc/adb/adb_keys is a dangling symlink
rm -f "$ADB_DIR_5D/adb_keys"
ln -s "$TMPDIR_ROOT/case5d/nonexistent_victim" "$ADB_DIR_5D/adb_keys"
assert_fail "dangling symlink /data/misc/adb/adb_keys is refused" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_5D" "$ADB_DIR_5D/adb_keys" "$CURRENT_UID" "$CURRENT_UID"
assert_eq "dangling symlink target not created" "0" "$([ -e "$TMPDIR_ROOT/case5d/nonexistent_victim" ] && printf 1 || printf 0)"

# --- Test 6: Permission, ownership, and stat trust checks ---
# 6a. Group/world-writable source file refused
WW_SRC="$SRC_DIR/ww_keys"
printf '%s\n' "$KEY1" > "$WW_SRC"
chmod 664 "$WW_SRC"
assert_fail "group-writable source payload is refused" \
  restore_adb_keys "$WW_SRC" "$DATA_MISC_5A/adb" "$DATA_MISC_5A/adb/adb_keys" "$CURRENT_UID" "$CURRENT_UID"
chmod 600 "$WW_SRC"

# 6b. Empty/comment-only source file refused
EMPTY_SRC="$SRC_DIR/empty_keys"
printf '# only comments\n\n' > "$EMPTY_SRC"
chmod 600 "$EMPTY_SRC"
assert_fail "empty/comment-only source payload is refused" \
  restore_adb_keys "$EMPTY_SRC" "$DATA_MISC_5A/adb" "$DATA_MISC_5A/adb/adb_keys" "$CURRENT_UID" "$CURRENT_UID"

# 6c. Mock stat returning untrusted Android shell uid 2000 -> refused
MOCK_STAT_BIN="$TMPDIR_ROOT/mock_stat_bin"
mkdir -p "$MOCK_STAT_BIN"
cat > "$MOCK_STAT_BIN/stat" <<'EOF'
#!/bin/sh
if [ "$1" = "-c" ] && [ "$2" = "%u" ]; then printf '2000\n'; exit 0; fi
if [ "$1" = "-c" ] && [ "$2" = "%a" ]; then printf '640\n'; exit 0; fi
exit 1
EOF
chmod 755 "$MOCK_STAT_BIN/stat"
PATH="$MOCK_STAT_BIN:$MOCK_BIN:$ORIG_PATH"
assert_fail "untrusted uid 2000 on source/target is refused" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_1" "$ADB_DST_1"

# 6d. Failing stat -> fail-closed
cat > "$MOCK_STAT_BIN/stat" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$MOCK_STAT_BIN/stat"
assert_fail "failing stat is refused (fail-closed)" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_1" "$ADB_DST_1"

PATH="$MOCK_BIN:$ORIG_PATH"

# --- Test 7: Direct execution exits 0 on failure so boot is never blocked ---
DIRECT_ERR=$(ADB_KEYS_SRC="$SYM_SRC" ADB_KEYS_DIR="$DATA_MISC_5A/adb" ADB_KEYS_DST="$DATA_MISC_5A/adb/adb_keys" \
  sh "$REPO_ROOT/boot/restore-adb-keys.sh" 2>&1)
DIRECT_RC=$?
assert_eq "direct execution exits 0 even on symlink refusal" "0" "$DIRECT_RC"
assert_contains "direct execution logs refusal reason to stderr" "$DIRECT_ERR" "REFUSED ADB key restore"

# --- Test 7b: ADB_KEYS_KMSG_PATH logging on success, refusal, and symlink refusal ---
KMSG_OK_FILE="$TMPDIR_ROOT/kmsg_ok.log"
: > "$KMSG_OK_FILE"
DATA_MISC_7B="$TMPDIR_ROOT/case7b/misc"
mkdir -p "$DATA_MISC_7B"
chmod 771 "$DATA_MISC_7B"
KMSG_OK_ERR=$(PATH="$MOCK_BIN:$ORIG_PATH" \
  ADB_KEYS_SRC="$SRC_KEYS" \
  ADB_KEYS_DIR="$DATA_MISC_7B/adb" \
  ADB_KEYS_DST="$DATA_MISC_7B/adb/adb_keys" \
  ADB_SRC_EXPECTED_UID="$CURRENT_UID" \
  ADB_TARGET_EXPECTED_UIDS="$CURRENT_UID" \
  ADB_KEYS_KMSG_PATH="$KMSG_OK_FILE" \
  sh "$REPO_ROOT/boot/restore-adb-keys.sh" 2>&1)
KMSG_OK_RC=$?
assert_eq "direct execution with kmsg file exits 0 on success" "0" "$KMSG_OK_RC"
assert_contains "kmsg file records successful ADB key restore" "$(cat "$KMSG_OK_FILE")" "[ADB-KEYS] restored ADB keys from $SRC_KEYS to $DATA_MISC_7B/adb/adb_keys"

KMSG_REFUSE_FILE="$TMPDIR_ROOT/kmsg_refuse.log"
: > "$KMSG_REFUSE_FILE"
KMSG_REFUSE_ERR=$(PATH="$MOCK_BIN:$ORIG_PATH" \
  ADB_KEYS_SRC="$SYM_SRC" \
  ADB_KEYS_DIR="$DATA_MISC_5A/adb" \
  ADB_KEYS_DST="$DATA_MISC_5A/adb/adb_keys" \
  ADB_KEYS_KMSG_PATH="$KMSG_REFUSE_FILE" \
  sh "$REPO_ROOT/boot/restore-adb-keys.sh" 2>&1)
KMSG_REFUSE_RC=$?
assert_eq "direct execution with kmsg file exits 0 on refusal" "0" "$KMSG_REFUSE_RC"
assert_contains "kmsg file records ADB key restore refusal" "$(cat "$KMSG_REFUSE_FILE")" "[ADB-KEYS] REFUSED ADB key restore:"

KMSG_VICTIM="$TMPDIR_ROOT/kmsg_victim.txt"
printf 'UNTOUCHED_KMSG_VICTIM\n' > "$KMSG_VICTIM"
KMSG_SYM="$TMPDIR_ROOT/kmsg_symlink"
ln -s "$KMSG_VICTIM" "$KMSG_SYM"
DATA_MISC_7C="$TMPDIR_ROOT/case7c/misc"
mkdir -p "$DATA_MISC_7C"
chmod 771 "$DATA_MISC_7C"
KMSG_SYM_ERR=$(PATH="$MOCK_BIN:$ORIG_PATH" \
  ADB_KEYS_SRC="$SRC_KEYS" \
  ADB_KEYS_DIR="$DATA_MISC_7C/adb" \
  ADB_KEYS_DST="$DATA_MISC_7C/adb/adb_keys" \
  ADB_SRC_EXPECTED_UID="$CURRENT_UID" \
  ADB_TARGET_EXPECTED_UIDS="$CURRENT_UID" \
  ADB_KEYS_KMSG_PATH="$KMSG_SYM" \
  sh "$REPO_ROOT/boot/restore-adb-keys.sh" 2>&1)
KMSG_SYM_RC=$?
assert_eq "symlinked ADB_KEYS_KMSG_PATH does not block restore" "0" "$KMSG_SYM_RC"
assert_eq "symlinked ADB_KEYS_KMSG_PATH leaves victim file untouched" "UNTOUCHED_KMSG_VICTIM" "$(cat "$KMSG_VICTIM")"
assert_contains "restore still logs to stderr when ADB_KEYS_KMSG_PATH is a symlink" "$KMSG_SYM_ERR" "[ADB-KEYS] restored ADB keys from"

# --- Test 7c: Fast-path ownership repair from 0:2000 to 1000:2000 + sync ---
FAST_STAT_BIN="$TMPDIR_ROOT/fast_stat_bin"
mkdir -p "$FAST_STAT_BIN"
cat > "$FAST_STAT_BIN/stat" <<'EOF'
#!/bin/sh
if [ "$1" = "-c" ] && [ "$2" = "%u" ]; then
  if [ "${3:-}" = "${MOCK_FAST_DST:-}" ]; then
    printf '%s\n' "${MOCK_FAST_DST_UID:-0}"
  elif [ "${3:-}" = "${MOCK_FAST_DIR:-}" ]; then
    printf '1000\n'
  else
    printf '0\n'
  fi
  exit 0
fi
if [ "$1" = "-c" ] && [ "$2" = "%g" ]; then
  printf '2000\n'
  exit 0
fi
if [ "$1" = "-c" ] && [ "$2" = "%a" ]; then
  if [ "${3:-}" = "${MOCK_FAST_DST:-}" ]; then
    printf '640\n'
  else
    printf '2750\n'
  fi
  exit 0
fi
exit 1
EOF
chmod 755 "$FAST_STAT_BIN/stat"

FAST_INODE_BEFORE=$(stat -c '%i' "$ADB_DST_1" 2>/dev/null || stat -f '%i' "$ADB_DST_1")
: > "$MOCK_LOG"
MOCK_FAST_DIR="$ADB_DIR_1"
MOCK_FAST_DST="$ADB_DST_1"
MOCK_FAST_DST_UID="0"
export MOCK_FAST_DIR MOCK_FAST_DST MOCK_FAST_DST_UID
PATH="$FAST_STAT_BIN:$MOCK_BIN:$ORIG_PATH"

assert_pass "fast-path repairs 0:2000 ownership on existing adb_keys" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_1" "$ADB_DST_1" 0 "0 1000"

PATH="$MOCK_BIN:$ORIG_PATH"
FAST_INODE_AFTER=$(stat -c '%i' "$ADB_DST_1" 2>/dev/null || stat -f '%i' "$ADB_DST_1")
FAST_REPAIR_CALLS=$(cat "$MOCK_LOG")
assert_eq "fast-path ownership repair keeps inode unchanged" "$FAST_INODE_BEFORE" "$FAST_INODE_AFTER"
assert_contains "fast-path ownership repair invokes chown 1000:2000" "$FAST_REPAIR_CALLS" "chown 1000:2000 $ADB_DST_1"
assert_contains "fast-path ownership repair invokes sync" "$FAST_REPAIR_CALLS" "sync"

: > "$MOCK_LOG"
MOCK_FAST_DST_UID="1000"
export MOCK_FAST_DST_UID
PATH="$FAST_STAT_BIN:$MOCK_BIN:$ORIG_PATH"

assert_pass "fast-path with matching 1000:2000 ownership succeeds without rewrite" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_1" "$ADB_DST_1" 0 "0 1000"

PATH="$MOCK_BIN:$ORIG_PATH"
unset MOCK_FAST_DIR MOCK_FAST_DST MOCK_FAST_DST_UID
FAST_NOOP_CALLS=$(cat "$MOCK_LOG")
assert_eq "fast-path no-op skips chown when already 1000:2000" "0" "$(printf '%s\n' "$FAST_NOOP_CALLS" | grep -c '^chown ' || true)"
assert_eq "fast-path no-op skips sync when metadata unchanged" "0" "$(printf '%s\n' "$FAST_NOOP_CALLS" | grep -c '^sync$' || true)"

# --- Test 7d: Existing /data/misc/adb directory metadata drift repair, idempotency, and fail-closed checks ---
REAL_STAT=$(PATH="$ORIG_PATH" command -v stat)
REAL_CHMOD=$(PATH="$ORIG_PATH" command -v chmod)
DRIFT_BIN="$TMPDIR_ROOT/drift_bin"
mkdir -p "$DRIFT_BIN"

cat > "$DRIFT_BIN/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  if [ "\${3:-}" = "\${MOCK_DRIFT_DIR:-}" ]; then
    printf '%s\n' "\${MOCK_DRIFT_DIR_UID:-1000}"
  elif [ "\${3:-}" = "\${MOCK_DRIFT_DST:-}" ]; then
    printf '1000\n'
  else
    printf '0\n'
  fi
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%g" ]; then
  if [ "\${3:-}" = "\${MOCK_DRIFT_DIR:-}" ]; then
    if [ "\${MOCK_DRIFT_GID_FAIL:-0}" = "1" ]; then
      exit 1
    fi
    printf '%s\n' "\${MOCK_DRIFT_DIR_GID:-2000}"
  else
    printf '2000\n'
  fi
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%a" ]; then
  if [ "\${3:-}" = "\${MOCK_DRIFT_DIR:-}" ]; then
    "$REAL_STAT" -c '%a' "\$3"
    exit \$?
  elif [ "\${3:-}" = "\${MOCK_DRIFT_DST:-}" ]; then
    printf '640\n'
  elif [ -d "\${3:-}" ]; then
    printf '750\n'
  else
    printf '600\n'
  fi
  exit 0
fi
exit 1
EOF

cat > "$DRIFT_BIN/chmod" <<EOF
#!/bin/sh
printf 'chmod %s\n' "\$*" >> "$MOCK_LOG"
exec "$REAL_CHMOD" "\$@"
EOF
chmod 755 "$DRIFT_BIN/stat" "$DRIFT_BIN/chmod"

# Helper fixture for Test 7d fast-path cases
DATA_MISC_7D_FP="$TMPDIR_ROOT/case7d_fp/misc"
ADB_DIR_7D_FP="$DATA_MISC_7D_FP/adb"
ADB_DST_7D_FP="$ADB_DIR_7D_FP/adb_keys"
mkdir -p "$ADB_DIR_7D_FP"
printf '%s\n%s\n' "$KEY1" "$KEY2" > "$ADB_DST_7D_FP"
chmod 640 "$ADB_DST_7D_FP"

# Helper fixture for Test 7d merge-path cases
DATA_MISC_7D_MG="$TMPDIR_ROOT/case7d_mg/misc"
ADB_DIR_7D_MG="$DATA_MISC_7D_MG/adb"
ADB_DST_7D_MG="$ADB_DIR_7D_MG/adb_keys"
mkdir -p "$ADB_DIR_7D_MG"

# 7d.1: Fast path with drifted mode 0700 (already 1000:2000)
chmod 0700 "$ADB_DIR_7D_FP"
: > "$MOCK_LOG"
MOCK_DRIFT_DIR="$ADB_DIR_7D_FP"
MOCK_DRIFT_DST="$ADB_DST_7D_FP"
MOCK_DRIFT_DIR_UID="1000"
MOCK_DRIFT_DIR_GID="2000"
MOCK_DRIFT_GID_FAIL="0"
export MOCK_DRIFT_DIR MOCK_DRIFT_DST MOCK_DRIFT_DIR_UID MOCK_DRIFT_DIR_GID MOCK_DRIFT_GID_FAIL
PATH="$DRIFT_BIN:$MOCK_BIN:$ORIG_PATH"
assert_pass "7d.1 fast-path repairs drifted 0700 adb dir mode" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_7D_FP" "$ADB_DST_7D_FP" 0 "0 1000"
PATH="$MOCK_BIN:$ORIG_PATH"
CALLS_7D1=$(cat "$MOCK_LOG")
assert_eq "7d.1 drifted 0700 dir repaired to mode 2750" "2750" "$(get_mode "$ADB_DIR_7D_FP")"
assert_eq "7d.1 skips chown when dir ownership already 1000:2000" "0" "$(printf '%s\n' "$CALLS_7D1" | grep -c '^chown ' || true)"
assert_contains "7d.1 invokes chmod 02750 on dir" "$CALLS_7D1" "chmod 02750 $ADB_DIR_7D_FP"
assert_contains "7d.1 invokes restorecon on dir" "$CALLS_7D1" "restorecon $ADB_DIR_7D_FP"
assert_contains "7d.1 invokes sync after dir mode repair" "$CALLS_7D1" "sync"

# 7d.2: Merge path with drifted mode 0750 (already 1000:2000)
chmod 0750 "$ADB_DIR_7D_MG"
printf '%s\n' "$KEY1" > "$ADB_DST_7D_MG"
chmod 640 "$ADB_DST_7D_MG"
: > "$MOCK_LOG"
MOCK_DRIFT_DIR="$ADB_DIR_7D_MG"
MOCK_DRIFT_DST="$ADB_DST_7D_MG"
MOCK_DRIFT_DIR_UID="1000"
MOCK_DRIFT_DIR_GID="2000"
export MOCK_DRIFT_DIR MOCK_DRIFT_DST MOCK_DRIFT_DIR_UID MOCK_DRIFT_DIR_GID
PATH="$DRIFT_BIN:$MOCK_BIN:$ORIG_PATH"
assert_pass "7d.2 merge-path repairs drifted 0750 adb dir mode" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_7D_MG" "$ADB_DST_7D_MG" 0 "0 1000"
PATH="$MOCK_BIN:$ORIG_PATH"
CALLS_7D2=$(cat "$MOCK_LOG")
assert_eq "7d.2 drifted 0750 dir repaired to mode 2750" "2750" "$(get_mode "$ADB_DIR_7D_MG")"
assert_contains "7d.2 invokes chmod 02750 on dir" "$CALLS_7D2" "chmod 02750 $ADB_DIR_7D_MG"
assert_contains "7d.2 invokes restorecon on dir" "$CALLS_7D2" "restorecon $ADB_DIR_7D_MG"
assert_contains "7d.2 invokes sync" "$CALLS_7D2" "sync"

# 7d.3: Fast path with drifted UID 0:2000 (even when mode is already 2750, chmod 02750 re-runs after chown)
chmod 02750 "$ADB_DIR_7D_FP"
: > "$MOCK_LOG"
MOCK_DRIFT_DIR="$ADB_DIR_7D_FP"
MOCK_DRIFT_DST="$ADB_DST_7D_FP"
MOCK_DRIFT_DIR_UID="0"
MOCK_DRIFT_DIR_GID="2000"
export MOCK_DRIFT_DIR MOCK_DRIFT_DST MOCK_DRIFT_DIR_UID MOCK_DRIFT_DIR_GID
PATH="$DRIFT_BIN:$MOCK_BIN:$ORIG_PATH"
assert_pass "7d.3 fast-path repairs drifted UID 0:2000 on existing adb dir" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_7D_FP" "$ADB_DST_7D_FP" 0 "0 1000"
PATH="$MOCK_BIN:$ORIG_PATH"
CALLS_7D3=$(cat "$MOCK_LOG")
assert_eq "7d.3 dir mode remains 2750 after chown + chmod" "2750" "$(get_mode "$ADB_DIR_7D_FP")"
assert_contains "7d.3 invokes chown 1000:2000 on dir" "$CALLS_7D3" "chown 1000:2000 $ADB_DIR_7D_FP"
assert_contains "7d.3 re-applies chmod 02750 after chown to preserve setgid" "$CALLS_7D3" "chmod 02750 $ADB_DIR_7D_FP"
assert_contains "7d.3 invokes restorecon on dir" "$CALLS_7D3" "restorecon $ADB_DIR_7D_FP"
assert_contains "7d.3 invokes sync after dir chown" "$CALLS_7D3" "sync"

# 7d.4: Merge path with drifted UID 0:2000 and mode 0700
chmod g-s "$ADB_DIR_7D_MG"
chmod 0700 "$ADB_DIR_7D_MG"
printf '%s\n' "$KEY1" > "$ADB_DST_7D_MG"
chmod 640 "$ADB_DST_7D_MG"
: > "$MOCK_LOG"
MOCK_DRIFT_DIR="$ADB_DIR_7D_MG"
MOCK_DRIFT_DST="$ADB_DST_7D_MG"
MOCK_DRIFT_DIR_UID="0"
MOCK_DRIFT_DIR_GID="2000"
export MOCK_DRIFT_DIR MOCK_DRIFT_DST MOCK_DRIFT_DIR_UID MOCK_DRIFT_DIR_GID
PATH="$DRIFT_BIN:$MOCK_BIN:$ORIG_PATH"
assert_pass "7d.4 merge-path repairs drifted UID 0:2000 and mode 0700 on existing adb dir" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_7D_MG" "$ADB_DST_7D_MG" 0 "0 1000"
PATH="$MOCK_BIN:$ORIG_PATH"
CALLS_7D4=$(cat "$MOCK_LOG")
assert_eq "7d.4 dir mode repaired to 2750" "2750" "$(get_mode "$ADB_DIR_7D_MG")"
assert_contains "7d.4 invokes chown 1000:2000 on dir" "$CALLS_7D4" "chown 1000:2000 $ADB_DIR_7D_MG"
assert_contains "7d.4 invokes restorecon on dir" "$CALLS_7D4" "restorecon $ADB_DIR_7D_MG"
assert_contains "7d.4 invokes sync" "$CALLS_7D4" "sync"

# 7d.5: Fast path with drifted GID 1000:0
chmod 02750 "$ADB_DIR_7D_FP"
: > "$MOCK_LOG"
MOCK_DRIFT_DIR="$ADB_DIR_7D_FP"
MOCK_DRIFT_DST="$ADB_DST_7D_FP"
MOCK_DRIFT_DIR_UID="1000"
MOCK_DRIFT_DIR_GID="0"
export MOCK_DRIFT_DIR MOCK_DRIFT_DST MOCK_DRIFT_DIR_UID MOCK_DRIFT_DIR_GID
PATH="$DRIFT_BIN:$MOCK_BIN:$ORIG_PATH"
assert_pass "7d.5 fast-path repairs drifted GID 1000:0 on existing adb dir" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_7D_FP" "$ADB_DST_7D_FP" 0 "0 1000"
PATH="$MOCK_BIN:$ORIG_PATH"
CALLS_7D5=$(cat "$MOCK_LOG")
assert_eq "7d.5 dir mode remains 2750 after GID repair" "2750" "$(get_mode "$ADB_DIR_7D_FP")"
assert_contains "7d.5 invokes chown 1000:2000 on dir" "$CALLS_7D5" "chown 1000:2000 $ADB_DIR_7D_FP"
assert_contains "7d.5 re-applies chmod 02750 after GID chown" "$CALLS_7D5" "chmod 02750 $ADB_DIR_7D_FP"
assert_contains "7d.5 invokes restorecon on dir" "$CALLS_7D5" "restorecon $ADB_DIR_7D_FP"
assert_contains "7d.5 invokes sync after dir GID repair" "$CALLS_7D5" "sync"

# 7d.6: Merge path with drifted GID 1000:0 and mode 0750
chmod g-s "$ADB_DIR_7D_MG"
chmod 0750 "$ADB_DIR_7D_MG"
printf '%s\n' "$KEY1" > "$ADB_DST_7D_MG"
chmod 640 "$ADB_DST_7D_MG"
: > "$MOCK_LOG"
MOCK_DRIFT_DIR="$ADB_DIR_7D_MG"
MOCK_DRIFT_DST="$ADB_DST_7D_MG"
MOCK_DRIFT_DIR_UID="1000"
MOCK_DRIFT_DIR_GID="0"
export MOCK_DRIFT_DIR MOCK_DRIFT_DST MOCK_DRIFT_DIR_UID MOCK_DRIFT_DIR_GID
PATH="$DRIFT_BIN:$MOCK_BIN:$ORIG_PATH"
assert_pass "7d.6 merge-path repairs drifted GID 1000:0 and mode 0750 on existing adb dir" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_7D_MG" "$ADB_DST_7D_MG" 0 "0 1000"
PATH="$MOCK_BIN:$ORIG_PATH"
CALLS_7D6=$(cat "$MOCK_LOG")
assert_eq "7d.6 dir mode repaired to 2750" "2750" "$(get_mode "$ADB_DIR_7D_MG")"
assert_contains "7d.6 invokes chown 1000:2000 on dir" "$CALLS_7D6" "chown 1000:2000 $ADB_DIR_7D_MG"
assert_contains "7d.6 invokes restorecon on dir" "$CALLS_7D6" "restorecon $ADB_DIR_7D_MG"
assert_contains "7d.6 invokes sync" "$CALLS_7D6" "sync"

# 7d.7: Idempotent already-compliant 1000:2000 2750 directory performs zero chown, zero chmod, zero sync
chmod 02750 "$ADB_DIR_7D_FP"
: > "$MOCK_LOG"
MOCK_DRIFT_DIR="$ADB_DIR_7D_FP"
MOCK_DRIFT_DST="$ADB_DST_7D_FP"
MOCK_DRIFT_DIR_UID="1000"
MOCK_DRIFT_DIR_GID="2000"
export MOCK_DRIFT_DIR MOCK_DRIFT_DST MOCK_DRIFT_DIR_UID MOCK_DRIFT_DIR_GID
PATH="$DRIFT_BIN:$MOCK_BIN:$ORIG_PATH"
assert_pass "7d.7 compliant 1000:2000 2750 adb dir succeeds idempotently" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_7D_FP" "$ADB_DST_7D_FP" 0 "0 1000"
PATH="$MOCK_BIN:$ORIG_PATH"
CALLS_7D7=$(cat "$MOCK_LOG")
assert_eq "7d.7 compliant dir invokes zero chown calls" "0" "$(printf '%s\n' "$CALLS_7D7" | grep -c '^chown ' || true)"
assert_eq "7d.7 compliant dir invokes zero chmod calls" "0" "$(printf '%s\n' "$CALLS_7D7" | grep -c '^chmod ' || true)"
assert_eq "7d.7 compliant dir invokes zero sync calls" "0" "$(printf '%s\n' "$CALLS_7D7" | grep -c '^sync$' || true)"

# 7d.8: Fail-closed on untrusted existing directory UID 2000 (zero mutations)
chmod g-s "$ADB_DIR_7D_FP"
chmod 0700 "$ADB_DIR_7D_FP"
: > "$MOCK_LOG"
MOCK_DRIFT_DIR="$ADB_DIR_7D_FP"
MOCK_DRIFT_DST="$ADB_DST_7D_FP"
MOCK_DRIFT_DIR_UID="2000"
MOCK_DRIFT_DIR_GID="2000"
export MOCK_DRIFT_DIR MOCK_DRIFT_DST MOCK_DRIFT_DIR_UID MOCK_DRIFT_DIR_GID
PATH="$DRIFT_BIN:$MOCK_BIN:$ORIG_PATH"
assert_fail "7d.8 untrusted existing adb dir UID 2000 is rejected" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_7D_FP" "$ADB_DST_7D_FP" 0 "0 1000"
PATH="$MOCK_BIN:$ORIG_PATH"
CALLS_7D8=$(cat "$MOCK_LOG")
assert_eq "7d.8 rejected UID 2000 dir keeps mode 700 unchanged" "700" "$(get_mode "$ADB_DIR_7D_FP")"
assert_eq "7d.8 rejected UID 2000 dir invokes zero mutations" "" "$CALLS_7D8"

# 7d.9: Fail-closed on untrusted existing directory group-writable mode 0770 (zero mutations)
chmod g-s "$ADB_DIR_7D_FP"
chmod 0770 "$ADB_DIR_7D_FP"
: > "$MOCK_LOG"
MOCK_DRIFT_DIR="$ADB_DIR_7D_FP"
MOCK_DRIFT_DST="$ADB_DST_7D_FP"
MOCK_DRIFT_DIR_UID="1000"
MOCK_DRIFT_DIR_GID="2000"
export MOCK_DRIFT_DIR MOCK_DRIFT_DST MOCK_DRIFT_DIR_UID MOCK_DRIFT_DIR_GID
PATH="$DRIFT_BIN:$MOCK_BIN:$ORIG_PATH"
assert_fail "7d.9 untrusted existing adb dir mode 0770 is rejected" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_7D_FP" "$ADB_DST_7D_FP" 0 "0 1000"
PATH="$MOCK_BIN:$ORIG_PATH"
CALLS_7D9=$(cat "$MOCK_LOG")
assert_eq "7d.9 rejected 0770 dir keeps mode 770 unchanged" "770" "$(get_mode "$ADB_DIR_7D_FP")"
assert_eq "7d.9 rejected 0770 dir invokes zero mutations" "" "$CALLS_7D9"

# 7d.10: Fail-closed when get_gid fails on existing trusted directory (zero mutations)
chmod g-s "$ADB_DIR_7D_FP"
chmod 0700 "$ADB_DIR_7D_FP"
: > "$MOCK_LOG"
MOCK_DRIFT_DIR="$ADB_DIR_7D_FP"
MOCK_DRIFT_DST="$ADB_DST_7D_FP"
MOCK_DRIFT_DIR_UID="1000"
MOCK_DRIFT_DIR_GID="2000"
MOCK_DRIFT_GID_FAIL="1"
export MOCK_DRIFT_DIR MOCK_DRIFT_DST MOCK_DRIFT_DIR_UID MOCK_DRIFT_DIR_GID MOCK_DRIFT_GID_FAIL
PATH="$DRIFT_BIN:$MOCK_BIN:$ORIG_PATH"
assert_fail "7d.10 failing get_gid on existing adb dir fails closed" \
  restore_adb_keys "$SRC_KEYS" "$ADB_DIR_7D_FP" "$ADB_DST_7D_FP" 0 "0 1000"
PATH="$MOCK_BIN:$ORIG_PATH"
CALLS_7D10=$(cat "$MOCK_LOG")
assert_eq "7d.10 failing get_gid keeps mode 700 unchanged" "700" "$(get_mode "$ADB_DIR_7D_FP")"
assert_eq "7d.10 failing get_gid invokes zero mutations" "" "$CALLS_7D10"

unset MOCK_DRIFT_DIR MOCK_DRIFT_DST MOCK_DRIFT_DIR_UID MOCK_DRIFT_DIR_GID MOCK_DRIFT_GID_FAIL

# --- Test 8: Host packaging script boot/patch-boot-adb-keys.sh with mock magiskboot ---
PKG_DIR="$TMPDIR_ROOT/pkg_test"
FAKE_MAGISK_DIR="$PKG_DIR/magisk_tools"
mkdir -p "$FAKE_MAGISK_DIR"

# Mock magiskboot that records cpio entries into a text manifest
cat > "$FAKE_MAGISK_DIR/magiskboot" <<'EOF'
#!/bin/sh
set -eu
cmd="$1"
shift
case "$cmd" in
  unpack)
    img="$1"
    if [ -f "$img" ]; then
      cp "$img" ramdisk.cpio
    else
      : > ramdisk.cpio
    fi
    ;;
  cpio)
    cpio_file="$1"
    shift
    for op in "$@"; do
      set -- $op
      action="$1"
      case "$action" in
        mkdir)
          printf 'DIR %s %s\n' "$2" "$3" >> "$cpio_file"
          ;;
        add)
          [ -f "$4" ] || { printf 'mock magiskboot: missing src %s\n' "$4" >&2; exit 1; }
          printf 'FILE %s %s\n' "$2" "$3" >> "$cpio_file"
          ;;
        exists)
          grep -q " $2\$" "$cpio_file"
          ;;
        *)
          printf 'mock magiskboot: unknown cpio op %s\n' "$op" >&2
          exit 1
          ;;
      esac
    done
    ;;
  repack)
    base_img="$1"
    out_img="$2"
    # Simulate real magiskboot behavior: truncate output before reading base_img.
    : > "$out_img"
    if [ ! -s "$base_img" ]; then
      printf 'mock magiskboot: base_img truncated or empty: %s\n' "$base_img" >&2
      exit 1
    fi
    if [ "${MOCK_REPACK_FAIL:-0}" = "1" ]; then
      printf 'PARTIAL_CORRUPT_OUTPUT\n' > "$out_img"
      exit 1
    fi
    if [ "${MOCK_REPACK_EMPTY:-0}" = "1" ]; then
      exit 0
    fi
    cp ramdisk.cpio "$out_img"
    ;;
  *)
    printf 'mock magiskboot: unknown cmd %s\n' "$cmd" >&2
    exit 1
    ;;
esac
EOF
chmod 755 "$FAKE_MAGISK_DIR/magiskboot"

# Mock Magisk boot_patch.sh that simulates adding magisk32/magisk64/stub.xz
cat > "$FAKE_MAGISK_DIR/boot_patch.sh" <<'EOF'
#!/bin/sh
set -eu
cat > new-boot.img <<'MANIFEST'
DIR 0750 overlay.d
DIR 0750 overlay.d/sbin
FILE 0644 overlay.d/sbin/magisk32.xz
FILE 0644 overlay.d/sbin/magisk64.xz
FILE 0644 overlay.d/sbin/stub.xz
MANIFEST
EOF
chmod 755 "$FAKE_MAGISK_DIR/boot_patch.sh"

STOCK_BOOT="$PKG_DIR/stock-boot.img"
printf 'STOCK_BOOT_IMAGE\n' > "$STOCK_BOOT"
PUB_KEY_FILE="$PKG_DIR/operator_adbkey.pub"
printf '%s\n' "$KEY1" > "$PUB_KEY_FILE"
OUT_BOOT="$PKG_DIR/patched-boot.img"

assert_pass "patch-boot-adb-keys.sh succeeds on stock boot.img with --magisk-dir" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$STOCK_BOOT" \
    --keys "$PUB_KEY_FILE" \
    --magisk-dir "$FAKE_MAGISK_DIR" \
    --out "$OUT_BOOT"

MANIFEST_OUT=$(cat "$OUT_BOOT")
assert_contains "patched boot.img contains overlay.d/init.deck_adb.rc" "$MANIFEST_OUT" "FILE 0644 overlay.d/init.deck_adb.rc"
assert_contains "patched boot.img contains overlay.d/sbin/lib-trust.sh" "$MANIFEST_OUT" "FILE 0750 overlay.d/sbin/lib-trust.sh"
assert_contains "patched boot.img contains overlay.d/sbin/restore-adb-keys.sh" "$MANIFEST_OUT" "FILE 0750 overlay.d/sbin/restore-adb-keys.sh"
assert_contains "patched boot.img contains overlay.d/sbin/deck_adb_keys" "$MANIFEST_OUT" "FILE 0600 overlay.d/sbin/deck_adb_keys"
assert_contains "patched boot.img preserves overlay.d/sbin/magisk64.xz" "$MANIFEST_OUT" "FILE 0644 overlay.d/sbin/magisk64.xz"
assert_contains "patched boot.img preserves overlay.d/sbin/magisk32.xz" "$MANIFEST_OUT" "FILE 0644 overlay.d/sbin/magisk32.xz"
assert_contains "patched boot.img preserves overlay.d/sbin/stub.xz" "$MANIFEST_OUT" "FILE 0644 overlay.d/sbin/stub.xz"

# Reject private key material
PRIV_KEY_FILE="$PKG_DIR/adbkey"
printf '%s\n%s\n%s\n' '-----BEGIN PRIVATE KEY-----' 'SECRET' '-----END PRIVATE KEY-----' > "$PRIV_KEY_FILE"
assert_fail "patch-boot-adb-keys.sh rejects private key material" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$STOCK_BOOT" \
    --keys "$PRIV_KEY_FILE" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$PKG_DIR/should-not-exist.img"

# Reject symlinked keys file
SYM_PUB_KEY="$PKG_DIR/sym_adbkey.pub"
ln -s "$PUB_KEY_FILE" "$SYM_PUB_KEY"
assert_fail "patch-boot-adb-keys.sh rejects symlinked keys file" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$STOCK_BOOT" \
    --keys "$SYM_PUB_KEY" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$PKG_DIR/should-not-exist2.img"

# Pre-patched Magisk boot image fixture (without running --magisk-dir)
PREPATCHED_BOOT="$PKG_DIR/prepatched-boot.img"
cat > "$PREPATCHED_BOOT" <<'MANIFEST'
PREPATCHED_MAGISK_BOOT_IMAGE
DIR 0750 overlay.d
DIR 0750 overlay.d/sbin
FILE 0644 overlay.d/sbin/magisk32.xz
FILE 0644 overlay.d/sbin/magisk64.xz
FILE 0644 overlay.d/sbin/stub.xz
MANIFEST

# Accept pre-patched Magisk boot.img without --magisk-dir (using --magiskboot only)
PREPATCHED_OUT="$PKG_DIR/prepatched-out.img"
assert_pass "patch-boot-adb-keys.sh accepts pre-patched Magisk boot.img without --magisk-dir" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$PREPATCHED_BOOT" \
    --keys "$PUB_KEY_FILE" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$PREPATCHED_OUT"

PREPATCHED_MANIFEST=$(cat "$PREPATCHED_OUT")
assert_contains "pre-patched boot.img contains overlay.d/init.deck_adb.rc" "$PREPATCHED_MANIFEST" "FILE 0644 overlay.d/init.deck_adb.rc"
assert_contains "pre-patched boot.img contains overlay.d/sbin/lib-trust.sh" "$PREPATCHED_MANIFEST" "FILE 0750 overlay.d/sbin/lib-trust.sh"
assert_contains "pre-patched boot.img contains overlay.d/sbin/restore-adb-keys.sh" "$PREPATCHED_MANIFEST" "FILE 0750 overlay.d/sbin/restore-adb-keys.sh"
assert_contains "pre-patched boot.img contains overlay.d/sbin/deck_adb_keys" "$PREPATCHED_MANIFEST" "FILE 0600 overlay.d/sbin/deck_adb_keys"
assert_contains "pre-patched boot.img preserves overlay.d/sbin/magisk32.xz" "$PREPATCHED_MANIFEST" "FILE 0644 overlay.d/sbin/magisk32.xz"
assert_contains "pre-patched boot.img preserves overlay.d/sbin/magisk64.xz" "$PREPATCHED_MANIFEST" "FILE 0644 overlay.d/sbin/magisk64.xz"
assert_contains "pre-patched boot.img preserves overlay.d/sbin/stub.xz" "$PREPATCHED_MANIFEST" "FILE 0644 overlay.d/sbin/stub.xz"

# Reject stock (non-Magisk) boot.img without --magisk-dir and write no output image
STOCK_NO_MAGISK_OUT="$PKG_DIR/stock-no-magisk-out.img"
STOCK_NO_MAGISK_ERR=$(sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
  --boot "$STOCK_BOOT" \
  --keys "$PUB_KEY_FILE" \
  --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
  --out "$STOCK_NO_MAGISK_OUT" 2>&1)
STOCK_NO_MAGISK_RC=$?
assert_eq "patch-boot-adb-keys.sh rejects stock boot.img without --magisk-dir" "1" "$STOCK_NO_MAGISK_RC"
assert_contains "stock boot.img rejection explains Magisk requirement and --magisk-dir" "$STOCK_NO_MAGISK_ERR" "--magisk-dir"
assert_eq "rejected stock boot.img writes no output image" "0" "$([ -e "$STOCK_NO_MAGISK_OUT" ] && printf 1 || printf 0)"

# Reject stock (non-Magisk) boot.img in-place without modifying input or leaving staging files
STOCK_INPLACE_DIR="$PKG_DIR/stock_inplace_reject"
mkdir -p "$STOCK_INPLACE_DIR"
STOCK_INPLACE_BOOT="$STOCK_INPLACE_DIR/boot.img"
printf 'UNTOUCHED_STOCK_BOOT_IMAGE\n' > "$STOCK_INPLACE_BOOT"
assert_fail "patch-boot-adb-keys.sh rejects stock boot.img for in-place repack without --magisk-dir" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$STOCK_INPLACE_BOOT" \
    --keys "$PUB_KEY_FILE" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$STOCK_INPLACE_BOOT"
assert_eq "rejected in-place stock boot.img preserves original content" "UNTOUCHED_STOCK_BOOT_IMAGE" "$(cat "$STOCK_INPLACE_BOOT")"
STOCK_INPLACE_FILES=$(ls -A "$STOCK_INPLACE_DIR" | tr '\n' ' ')
assert_eq "no leftover staging files after rejected in-place stock boot.img" "boot.img " "$STOCK_INPLACE_FILES"

# Reject incomplete --magisk-dir lacking boot_patch.sh and write no output image
INCOMPLETE_MAGISK_DIR="$PKG_DIR/incomplete_magisk_tools"
mkdir -p "$INCOMPLETE_MAGISK_DIR"
cp "$FAKE_MAGISK_DIR/magiskboot" "$INCOMPLETE_MAGISK_DIR/magiskboot"
chmod 755 "$INCOMPLETE_MAGISK_DIR/magiskboot"
INCOMPLETE_MAGISK_OUT="$PKG_DIR/incomplete-magisk-out.img"
INCOMPLETE_MAGISK_ERR=$(sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
  --boot "$STOCK_BOOT" \
  --keys "$PUB_KEY_FILE" \
  --magisk-dir "$INCOMPLETE_MAGISK_DIR" \
  --out "$INCOMPLETE_MAGISK_OUT" 2>&1)
INCOMPLETE_MAGISK_RC=$?
assert_eq "patch-boot-adb-keys.sh rejects incomplete --magisk-dir lacking boot_patch.sh" "1" "$INCOMPLETE_MAGISK_RC"
assert_contains "incomplete --magisk-dir error mentions boot_patch.sh" "$INCOMPLETE_MAGISK_ERR" "boot_patch.sh"
assert_eq "incomplete --magisk-dir writes no output image" "0" "$([ -e "$INCOMPLETE_MAGISK_OUT" ] && printf 1 || printf 0)"

# Same-path --boot and --out repack without --magisk-dir preserves pre-patched input during repack
INPLACE_DIR="$PKG_DIR/inplace_ok"
mkdir -p "$INPLACE_DIR"
INPLACE_BOOT="$INPLACE_DIR/boot.img"
cat > "$INPLACE_BOOT" <<'MANIFEST'
PREPATCHED_INPLACE_BOOT_IMAGE
DIR 0750 overlay.d
DIR 0750 overlay.d/sbin
FILE 0644 overlay.d/sbin/magisk32.xz
FILE 0644 overlay.d/sbin/magisk64.xz
FILE 0644 overlay.d/sbin/stub.xz
MANIFEST
assert_pass "patch-boot-adb-keys.sh succeeds on same-path --boot and --out for pre-patched image" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$INPLACE_BOOT" \
    --keys "$PUB_KEY_FILE" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$INPLACE_BOOT"

INPLACE_OUT=$(cat "$INPLACE_BOOT")
assert_contains "in-place repacked boot.img contains original payload" "$INPLACE_OUT" "PREPATCHED_INPLACE_BOOT_IMAGE"
assert_contains "in-place repacked boot.img preserves overlay.d/sbin/magisk64.xz" "$INPLACE_OUT" "FILE 0644 overlay.d/sbin/magisk64.xz"
assert_contains "in-place repacked boot.img contains overlay.d/sbin/lib-trust.sh" "$INPLACE_OUT" "FILE 0750 overlay.d/sbin/lib-trust.sh"
assert_contains "in-place repacked boot.img contains overlay.d/sbin/deck_adb_keys" "$INPLACE_OUT" "FILE 0600 overlay.d/sbin/deck_adb_keys"
INPLACE_FILES=$(ls -A "$INPLACE_DIR" | tr '\n' ' ')
assert_eq "no leftover temporary staging files after in-place repack" "boot.img " "$INPLACE_FILES"

# Failed repack preserves original in-place boot image and cleans up staging file
FAIL_REPACK_DIR="$PKG_DIR/inplace_fail"
mkdir -p "$FAIL_REPACK_DIR"
FAIL_REPACK_BOOT="$FAIL_REPACK_DIR/boot.img"
cat > "$FAIL_REPACK_BOOT" <<'MANIFEST'
ORIGINAL_UNTOUCHED_BOOT_IMAGE
DIR 0750 overlay.d
DIR 0750 overlay.d/sbin
FILE 0644 overlay.d/sbin/magisk32.xz
FILE 0644 overlay.d/sbin/magisk64.xz
FILE 0644 overlay.d/sbin/stub.xz
MANIFEST
FAIL_REPACK_ORIG=$(cat "$FAIL_REPACK_BOOT")
assert_fail "patch-boot-adb-keys.sh fails when magiskboot repack exits non-zero" \
  env MOCK_REPACK_FAIL=1 sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$FAIL_REPACK_BOOT" \
    --keys "$PUB_KEY_FILE" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$FAIL_REPACK_BOOT"
assert_eq "failed repack preserves original boot.img content" "$FAIL_REPACK_ORIG" "$(cat "$FAIL_REPACK_BOOT")"
FAIL_REPACK_FILES=$(ls -A "$FAIL_REPACK_DIR" | tr '\n' ' ')
assert_eq "no leftover temporary staging files after failed repack" "boot.img " "$FAIL_REPACK_FILES"

# Empty repack output (exit 0, 0-byte output) is rejected and preserves original boot image
assert_fail "patch-boot-adb-keys.sh fails when magiskboot repack produces empty output" \
  env MOCK_REPACK_EMPTY=1 sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$FAIL_REPACK_BOOT" \
    --keys "$PUB_KEY_FILE" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$FAIL_REPACK_BOOT"
assert_eq "empty repack preserves original boot.img content" "$FAIL_REPACK_ORIG" "$(cat "$FAIL_REPACK_BOOT")"
EMPTY_REPACK_FILES=$(ls -A "$FAIL_REPACK_DIR" | tr '\n' ' ')
assert_eq "no leftover temporary staging files after empty repack" "boot.img " "$EMPTY_REPACK_FILES"

# Reject OpenSSH ssh-rsa public key
SSH_RSA_KEY="$PKG_DIR/id_rsa.pub"
printf 'ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQDummyOpenSSHKeyData== operator@host\n' > "$SSH_RSA_KEY"
assert_fail "patch-boot-adb-keys.sh rejects OpenSSH ssh-rsa public key" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$STOCK_BOOT" \
    --keys "$SSH_RSA_KEY" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$PKG_DIR/should-not-exist-ssh-rsa.img"

# Reject OpenSSH ssh-ed25519 public key
SSH_ED25519_KEY="$PKG_DIR/id_ed25519.pub"
printf 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDummyEd25519KeyData operator@host\n' > "$SSH_ED25519_KEY"
assert_fail "patch-boot-adb-keys.sh rejects OpenSSH ssh-ed25519 public key" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$STOCK_BOOT" \
    --keys "$SSH_ED25519_KEY" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$PKG_DIR/should-not-exist-ssh-ed25519.img"

# Reject PEM PUBLIC KEY header
PEM_PUB_KEY="$PKG_DIR/pem_pub.pem"
printf '%s\n%s\n%s\n' '-----BEGIN PUBLIC KEY-----' 'MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A' '-----END PUBLIC KEY-----' > "$PEM_PUB_KEY"
assert_fail "patch-boot-adb-keys.sh rejects PEM PUBLIC KEY format" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$STOCK_BOOT" \
    --keys "$PEM_PUB_KEY" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$PKG_DIR/should-not-exist-pem-pub.img"

# Reject malformed / non-base64 key lines
MALFORMED_KEY="$PKG_DIR/malformed.pub"
printf 'not-valid-base64!!! operator@host\n' > "$MALFORMED_KEY"
assert_fail "patch-boot-adb-keys.sh rejects malformed non-base64 key line" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$STOCK_BOOT" \
    --keys "$MALFORMED_KEY" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$PKG_DIR/should-not-exist-malformed.img"

# Reject truncated base64 token (valid base64 but not 524-byte Android RSAPublicKey)
SHORT_KEY="$PKG_DIR/short.pub"
printf 'QAAAAB3NzaC1yc2EAAAADAQABAAABAQTestKeyOne+slash/eq== operator@host\n' > "$SHORT_KEY"
assert_fail "patch-boot-adb-keys.sh rejects truncated base64 RSAPublicKey" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$STOCK_BOOT" \
    --keys "$SHORT_KEY" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$PKG_DIR/should-not-exist-short.img"

# Reject 524-byte base64 payload with invalid RSAPublicKey header (modulus_size_words != 64)
BAD_HDR_KEY="$PKG_DIR/bad_hdr.pub"
printf '%0699d= operator@host\n' 0 | tr '0' 'A' > "$BAD_HDR_KEY"
assert_fail "patch-boot-adb-keys.sh rejects 524-byte base64 with invalid RSAPublicKey header" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$STOCK_BOOT" \
    --keys "$BAD_HDR_KEY" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$PKG_DIR/should-not-exist-bad-hdr.img"
assert_eq "rejected key validation does not create output image" "0" "$([ -e "$PKG_DIR/should-not-exist-bad-hdr.img" ] && printf 1 || printf 0)"

# Accept valid Android RSAPublicKey without trailing comment (and exponent 3)
NO_COMMENT_KEY="$PKG_DIR/nocomment.pub"
KEY_EXP3="QAAAAHRWNBKUlZaXmJmam5ydnp+goaKjpKWmp6ipqqusra6vsLGys7S1tre4ubq7vL2+v8DBwsPExcbHyMnKy8zNzs/Q0dLT1NXW19jZ2tvc3d7f4OHi4+Tl5ufo6err7O3u7/Dx8vP09fb3+Pn6+/z9/v8AAQIDBAUGBwgJCgsMDQ4PEBESExQVFhcYGRobHB0eHyAhIiMkJSYnKCkqKywtLi8wMTIzNDU2Nzg5Ojs8PT4/QEFCQ0RFRkdISUpLTE1OT1BRUlNUVVZXWFlaW1xdXl9gYWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXp7fH1+f4CBgoOEhYaHiImKi4yNjo+QkZKTJCUmJygpKissLS4vMDEyMzQ1Njc4OTo7PD0+P0BBQkNERUZHSElKS0xNTk9QUVJTVFVWV1hZWltcXV5fYGFiY2RlZmdoaWprbG1ub3BxcnN0dXZ3eHl6e3x9fn+AgYKDhIWGh4iJiouMjY6PkJGSk5SVlpeYmZqbnJ2en6ChoqOkpaanqKmqq6ytrq+wsbKztLW2t7i5uru8vb6/wMHCw8TFxsfIycrLzM3Oz9DR0tPU1dbX2Nna29zd3t/g4eLj5OXm5+jp6uvs7e7v8PHy8/T19vf4+fr7/P3+/wABAgMEBQYHCAkKCwwNDg8QERITFBUWFxgZGhscHR4fICEiIwMAAAA="
printf '%s\n' "$KEY_EXP3" > "$NO_COMMENT_KEY"
assert_pass "patch-boot-adb-keys.sh accepts valid Android RSAPublicKey without comment" \
  sh "$REPO_ROOT/boot/patch-boot-adb-keys.sh" \
    --boot "$PREPATCHED_BOOT" \
    --keys "$NO_COMMENT_KEY" \
    --magiskboot "$FAKE_MAGISK_DIR/magiskboot" \
    --out "$PKG_DIR/nocomment-out.img"

PATH="$ORIG_PATH"

# --- Test 10: Mode-matrix regression tests for boot/restore-adb-keys.sh ---
ADB_MODE_MOCK_BIN="$TMPDIR_ROOT/adb_mode_mock_bin"
mkdir -p "$ADB_MODE_MOCK_BIN"
cat > "$ADB_MODE_MOCK_BIN/stat" <<'EOF'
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
chmod 755 "$ADB_MODE_MOCK_BIN/stat"

ADB_MODE_DIR="$TMPDIR_ROOT/adb_mode_matrix"
mkdir -p "$ADB_MODE_DIR"
chmod 700 "$ADB_MODE_DIR"
ADB_MODE_SRC="$ADB_MODE_DIR/deck_adb_keys"
ADB_MODE_DST="$ADB_MODE_DIR/adb_keys"
printf '%s\n' "$KEY1" > "$ADB_MODE_SRC"
printf '%s\n' "$KEY1" > "$ADB_MODE_DST"
chmod 600 "$ADB_MODE_SRC" "$ADB_MODE_DST"

PATH="$ADB_MODE_MOCK_BIN:$ORIG_PATH"
MOCK_STAT_UID="0"
MOCK_STAT_DEFAULT_MODE="0700"
export MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE

for _m in 0755 0750 0700 0644 0640 0600 2750 2755; do
  MOCK_STAT_MODE="$_m"
  export MOCK_STAT_MODE

  MOCK_STAT_TARGET="$ADB_MODE_DIR"
  export MOCK_STAT_TARGET
  assert_pass "restore-adb-keys.sh verify_trusted_dir accepts safe mode $_m" \
    verify_trusted_dir "$ADB_MODE_DIR" 0

  MOCK_STAT_TARGET="$ADB_MODE_SRC"
  export MOCK_STAT_TARGET
  assert_pass "restore-adb-keys.sh verify_trusted_source accepts safe mode $_m" \
    verify_trusted_source "$ADB_MODE_SRC" 0

  MOCK_STAT_TARGET="$ADB_MODE_DST"
  export MOCK_STAT_TARGET
  assert_pass "restore-adb-keys.sh verify_trusted_adb_keys_target accepts safe mode $_m" \
    verify_trusted_adb_keys_target "$ADB_MODE_DST" "0 1000"
done

for _m in 0777 0776 0775 0770 0720 0664 0602 0020 0002; do
  MOCK_STAT_MODE="$_m"
  export MOCK_STAT_MODE

  MOCK_STAT_TARGET="$ADB_MODE_DIR"
  export MOCK_STAT_TARGET
  assert_fail "restore-adb-keys.sh verify_trusted_dir rejects unsafe mode $_m" \
    verify_trusted_dir "$ADB_MODE_DIR" 0

  MOCK_STAT_TARGET="$ADB_MODE_SRC"
  export MOCK_STAT_TARGET
  assert_fail "restore-adb-keys.sh verify_trusted_source rejects unsafe mode $_m" \
    verify_trusted_source "$ADB_MODE_SRC" 0

  MOCK_STAT_TARGET="$ADB_MODE_DST"
  export MOCK_STAT_TARGET
  assert_fail "restore-adb-keys.sh verify_trusted_adb_keys_target rejects unsafe mode $_m" \
    verify_trusted_adb_keys_target "$ADB_MODE_DST" "0 1000"
done

for _bad in "" "0888" "rwxr-xr-x"; do
  MOCK_STAT_MODE="$_bad"
  export MOCK_STAT_MODE
  MOCK_STAT_TARGET="$ADB_MODE_DIR"
  export MOCK_STAT_TARGET
  assert_fail "restore-adb-keys.sh verify_trusted_dir fails closed on invalid stat mode '$_bad'" \
    verify_trusted_dir "$ADB_MODE_DIR" 0
done

unset MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE MOCK_STAT_MODE MOCK_STAT_TARGET
PATH="$ORIG_PATH"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
