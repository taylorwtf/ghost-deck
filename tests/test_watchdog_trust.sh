#!/bin/sh
# POSIX shell unit tests for deck/deck_watchdog.sh and boot/99-deck.sh permission guards.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/watchdog_trust_test.XXXXXX") || {
  printf 'FAIL: could not create temp dir\n' >&2
  exit 1
}
trap 'rm -rf "$TMPDIR_ROOT"' EXIT INT TERM

CURRENT_UID=$(id -u)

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

assert_err_contains() {
  _name="$1"
  _needle="$2"
  case "${TRUST_ERR:-}" in
    *"$_needle"*)
      PASS=$((PASS + 1))
      printf 'PASS: %s\n' "$_name"
      ;;
    *)
      FAIL=$((FAIL + 1))
      printf 'FAIL: %s (expected TRUST_ERR to contain "%s", got "%s")\n' "$_name" "$_needle" "${TRUST_ERR:-}" >&2
      ;;
  esac
}

# --- Source deck/deck_watchdog.sh helpers without starting main_loop ---
DECK_WATCHDOG_LIB_ONLY=1
# shellcheck source=../deck/deck_watchdog.sh
. "$REPO_ROOT/deck/deck_watchdog.sh"

# Setup fixture directories and files
GOOD_DIR="$TMPDIR_ROOT/good_deck"
mkdir -p "$GOOD_DIR"
chmod 700 "$GOOD_DIR"

GOOD_SCRIPT="$GOOD_DIR/ble_poll.sh"
printf '#!/bin/sh\necho ok\n' > "$GOOD_SCRIPT"
chmod 700 "$GOOD_SCRIPT"

# 1. Valid 0700 regular file in 0700 dir passes when owned by expected UID
assert_pass "0700 regular file in 0700 dir passes" \
  verify_trusted_script "$GOOD_SCRIPT" "$CURRENT_UID"

# 2. Non-root-owned file is rejected by default uid 0 check (when running as non-root)
if [ "$CURRENT_UID" != "0" ]; then
  assert_fail "non-root-owned file rejected by default uid 0 check" \
    verify_trusted_script "$GOOD_SCRIPT"
  assert_err_contains "non-root rejection mentions uid mismatch" "expected 0"
fi

# 3. Symlinked script is rejected
SYM_SCRIPT="$GOOD_DIR/sym_ble_poll.sh"
ln -s "$GOOD_SCRIPT" "$SYM_SCRIPT"
assert_fail "symlinked script is rejected" \
  verify_trusted_script "$SYM_SCRIPT" "$CURRENT_UID"
assert_err_contains "symlink script error mentions symlink" "symlink"

# 4. Script inside symlinked parent directory is rejected
SYM_DIR="$TMPDIR_ROOT/sym_deck"
ln -s "$GOOD_DIR" "$SYM_DIR"
assert_fail "script inside symlinked parent directory is rejected" \
  verify_trusted_script "$SYM_DIR/ble_poll.sh" "$CURRENT_UID"
assert_err_contains "symlink parent error mentions symlink" "symlink"

# 5. Group-writable script (0770 and 0720) is rejected
GW_SCRIPT="$GOOD_DIR/gw_ble_poll.sh"
printf '#!/bin/sh\necho gw\n' > "$GW_SCRIPT"
chmod 770 "$GW_SCRIPT"
assert_fail "group-writable 0770 script is rejected" \
  verify_trusted_script "$GW_SCRIPT" "$CURRENT_UID"
chmod 720 "$GW_SCRIPT"
assert_fail "group-writable 0720 script is rejected" \
  verify_trusted_script "$GW_SCRIPT" "$CURRENT_UID"

# 6. World-writable script (0702 and 0777) is rejected
WW_SCRIPT="$GOOD_DIR/ww_ble_poll.sh"
printf '#!/bin/sh\necho ww\n' > "$WW_SCRIPT"
chmod 702 "$WW_SCRIPT"
assert_fail "world-writable 0702 script is rejected" \
  verify_trusted_script "$WW_SCRIPT" "$CURRENT_UID"
chmod 777 "$WW_SCRIPT"
assert_fail "world-writable 0777 script is rejected" \
  verify_trusted_script "$WW_SCRIPT" "$CURRENT_UID"

# 7. Script inside group-writable or world-writable parent directory is rejected
GW_DIR="$TMPDIR_ROOT/gw_deck"
mkdir -p "$GW_DIR"
printf '#!/bin/sh\necho ok\n' > "$GW_DIR/ble_poll.sh"
chmod 700 "$GW_DIR/ble_poll.sh"
chmod 770 "$GW_DIR"
assert_fail "script in group-writable parent dir is rejected" \
  verify_trusted_script "$GW_DIR/ble_poll.sh" "$CURRENT_UID"
chmod 702 "$GW_DIR"
assert_fail "script in world-writable parent dir is rejected" \
  verify_trusted_script "$GW_DIR/ble_poll.sh" "$CURRENT_UID"
chmod 700 "$GW_DIR"

# 8. Missing file and directory passed as script are rejected
assert_fail "missing script is rejected" \
  verify_trusted_script "$GOOD_DIR/does_not_exist.sh" "$CURRENT_UID"

SUBDIR_AS_SCRIPT="$GOOD_DIR/subdir.sh"
mkdir -p "$SUBDIR_AS_SCRIPT"
chmod 700 "$SUBDIR_AS_SCRIPT"
assert_fail "directory passed as script is rejected" \
  verify_trusted_script "$SUBDIR_AS_SCRIPT" "$CURRENT_UID"

# 9. Log file trust checks
LOG_DIR_TEST="$GOOD_DIR/logs"
mkdir -p "$LOG_DIR_TEST"
chmod 700 "$LOG_DIR_TEST"
assert_pass "non-existent log inside 0700 dir passes" \
  verify_trusted_log "$LOG_DIR_TEST/deck.log" "$CURRENT_UID"

printf 'boot\n' > "$LOG_DIR_TEST/deck.log"
chmod 600 "$LOG_DIR_TEST/deck.log"
assert_pass "0600 regular log inside 0700 dir passes" \
  verify_trusted_log "$LOG_DIR_TEST/deck.log" "$CURRENT_UID"

ln -s "$LOG_DIR_TEST/deck.log" "$LOG_DIR_TEST/sym.log"
assert_fail "symlinked log file is rejected" \
  verify_trusted_log "$LOG_DIR_TEST/sym.log" "$CURRENT_UID"

chmod 666 "$LOG_DIR_TEST/deck.log"
assert_fail "world-writable log file is rejected" \
  verify_trusted_log "$LOG_DIR_TEST/deck.log" "$CURRENT_UID"
chmod 600 "$LOG_DIR_TEST/deck.log"

# 10. Legacy /data/local/ble_poll.sh migration warning (no fallback)
LEGACY_BLE="$TMPDIR_ROOT/legacy_ble_poll.sh"
printf '#!/bin/sh\necho legacy\n' > "$LEGACY_BLE"
chmod 700 "$LEGACY_BLE"
assert_fail "missing new ble_poll with legacy file present refuses without fallback" \
  check_ble_poll_target "$GOOD_DIR/missing_ble_poll.sh" "$LEGACY_BLE" "$CURRENT_UID"
assert_err_contains "legacy refusal logs migration warning" "migrate to"

assert_pass "migrated 0700 ble_poll.sh passes check_ble_poll_target" \
  check_ble_poll_target "$GOOD_SCRIPT" "$LEGACY_BLE" "$CURRENT_UID"

# 10b. Verify production deck/deck_watchdog.sh has zero deck/lab coupling and
#      test optional wifi_motion_lab trust checks in isolated deck/lab/wifi_motion_lab_ctl.sh
if grep -q 'deck/lab\|wifi_motion_lab' "$REPO_ROOT/deck/deck_watchdog.sh"; then
  FAIL=$((FAIL + 1))
  printf 'FAIL: deck/deck_watchdog.sh still references deck/lab or wifi_motion_lab\n' >&2
else
  PASS=$((PASS + 1))
  printf 'PASS: deck/deck_watchdog.sh contains zero deck/lab or wifi_motion_lab references\n'
fi

DECK_LAB_CTL_LIB_ONLY=1
# shellcheck source=../deck/lab/wifi_motion_lab_ctl.sh
. "$REPO_ROOT/deck/lab/wifi_motion_lab_ctl.sh"

LAB_DIR="$GOOD_DIR/lab"
mkdir -p "$LAB_DIR"
chmod 700 "$LAB_DIR"
LAB_SCRIPT="$LAB_DIR/wifi_motion_lab.py"
printf '#!/usr/bin/env python3\nprint("ok")\n' > "$LAB_SCRIPT"
chmod 700 "$LAB_SCRIPT"
for _lab_dep in \
  "$LAB_DIR/runtime.py" \
  "$LAB_DIR/validation.py" \
  "$LAB_DIR/terminal_layout.py" \
  "$LAB_DIR/wifi_sockets.py" \
  "$GOOD_DIR/terminal_layout.py"
do
  printf 'TRUSTED = True\n' > "$_lab_dep"
  chmod 600 "$_lab_dep"
done

assert_pass "0700 lab/wifi_motion_lab.py with trusted modules in 0700 lab and 0700 deck passes isolated check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"

chmod 770 "$LAB_DIR"
assert_fail "lab/wifi_motion_lab.py in group-writable lab dir is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
chmod 700 "$LAB_DIR"

chmod 777 "$LAB_SCRIPT"
assert_fail "world-writable lab/wifi_motion_lab.py is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
chmod 700 "$LAB_SCRIPT"

chmod 666 "$LAB_DIR/runtime.py"
assert_fail "world-writable lab/runtime.py is rejected by check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
assert_fail "launch_wifi_motion_lab refuses world-writable lab/runtime.py" \
  sh -c 'DECK_LAB_CTL_LIB_ONLY=1; . "$1"; DECK="$2" DECK_LAB_RUNTIME_ROOT="$3" DECK_ENABLE_WIFI_MOTION_LAB=1 launch_wifi_motion_lab "$4" >/dev/null 2>&1' \
  _ "$REPO_ROOT/deck/lab/wifi_motion_lab_ctl.sh" "$GOOD_DIR" "$TMPDIR_ROOT/lab_rt" "$CURRENT_UID"
chmod 600 "$LAB_DIR/runtime.py"

chmod 666 "$LAB_DIR/validation.py"
assert_fail "world-writable lab/validation.py is rejected by check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
assert_fail "launch_wifi_motion_lab refuses world-writable lab/validation.py" \
  sh -c 'DECK_LAB_CTL_LIB_ONLY=1; . "$1"; DECK="$2" DECK_LAB_RUNTIME_ROOT="$3" DECK_ENABLE_WIFI_MOTION_LAB=1 launch_wifi_motion_lab "$4" >/dev/null 2>&1' \
  _ "$REPO_ROOT/deck/lab/wifi_motion_lab_ctl.sh" "$GOOD_DIR" "$TMPDIR_ROOT/lab_rt" "$CURRENT_UID"
chmod 600 "$LAB_DIR/validation.py"

mv "$LAB_DIR/validation.py" "$TMPDIR_ROOT/validation.py.bak"
ln -s "$TMPDIR_ROOT/validation.py.bak" "$LAB_DIR/validation.py"
assert_fail "symlinked lab/validation.py is rejected by check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
assert_err_contains "symlinked lab/validation.py error mentions symlink" "symlink"
rm -f "$LAB_DIR/validation.py"

assert_fail "missing lab/validation.py is rejected by check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
mv "$TMPDIR_ROOT/validation.py.bak" "$LAB_DIR/validation.py"

UNTRUSTED_REPO_ROOT="$TMPDIR_ROOT/untrusted_repo_root"
mkdir -p "$UNTRUSTED_REPO_ROOT/deck/lab"
chmod 700 "$UNTRUSTED_REPO_ROOT" "$UNTRUSTED_REPO_ROOT/deck" "$UNTRUSTED_REPO_ROOT/deck/lab"
printf '#!/usr/bin/env python3\nprint("ok")\n' > "$UNTRUSTED_REPO_ROOT/deck/lab/wifi_motion_lab.py"
chmod 700 "$UNTRUSTED_REPO_ROOT/deck/lab/wifi_motion_lab.py"
for _lab_dep in \
  "$UNTRUSTED_REPO_ROOT/deck/lab/runtime.py" \
  "$UNTRUSTED_REPO_ROOT/deck/lab/validation.py" \
  "$UNTRUSTED_REPO_ROOT/deck/lab/terminal_layout.py" \
  "$UNTRUSTED_REPO_ROOT/deck/lab/wifi_sockets.py" \
  "$UNTRUSTED_REPO_ROOT/deck/terminal_layout.py"
do
  printf 'TRUSTED = True\n' > "$_lab_dep"
  chmod 600 "$_lab_dep"
done
assert_pass "trusted parent repo root passes check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$UNTRUSTED_REPO_ROOT/deck/lab/wifi_motion_lab.py" "$CURRENT_UID"
chmod 770 "$UNTRUSTED_REPO_ROOT"
assert_fail "group-writable parent repo root is rejected by check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$UNTRUSTED_REPO_ROOT/deck/lab/wifi_motion_lab.py" "$CURRENT_UID"
assert_err_contains "group-writable parent repo root error mentions repo root" "repo root"
chmod 777 "$UNTRUSTED_REPO_ROOT"
assert_fail "world-writable parent repo root is rejected by check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$UNTRUSTED_REPO_ROOT/deck/lab/wifi_motion_lab.py" "$CURRENT_UID"
assert_fail "launch_wifi_motion_lab refuses world-writable parent repo root" \
  sh -c 'DECK_LAB_CTL_LIB_ONLY=1; . "$1"; DECK="$2" DECK_LAB_RUNTIME_ROOT="$3" DECK_ENABLE_WIFI_MOTION_LAB=1 launch_wifi_motion_lab "$4" >/dev/null 2>&1' \
  _ "$REPO_ROOT/deck/lab/wifi_motion_lab_ctl.sh" "$UNTRUSTED_REPO_ROOT/deck" "$TMPDIR_ROOT/lab_rt" "$CURRENT_UID"
chmod 700 "$UNTRUSTED_REPO_ROOT"

SYM_REPO_ROOT="$TMPDIR_ROOT/sym_repo_root"
ln -s "$UNTRUSTED_REPO_ROOT" "$SYM_REPO_ROOT"
assert_fail "symlinked parent repo root is rejected by check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$SYM_REPO_ROOT/deck/lab/wifi_motion_lab.py" "$CURRENT_UID"
assert_err_contains "symlinked parent repo root error mentions symlink" "symlink"

chmod 666 "$GOOD_DIR/terminal_layout.py"
assert_fail "world-writable deck/terminal_layout.py is rejected by check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
chmod 600 "$GOOD_DIR/terminal_layout.py"

mv "$LAB_DIR/terminal_layout.py" "$TMPDIR_ROOT/terminal_layout.py.bak"
ln -s "$TMPDIR_ROOT/terminal_layout.py.bak" "$LAB_DIR/terminal_layout.py"
assert_fail "symlinked lab/terminal_layout.py is rejected by check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
assert_err_contains "symlinked lab/terminal_layout.py error mentions symlink" "symlink"
rm -f "$LAB_DIR/terminal_layout.py"
mv "$TMPDIR_ROOT/terminal_layout.py.bak" "$LAB_DIR/terminal_layout.py"

mv "$LAB_DIR/wifi_sockets.py" "$TMPDIR_ROOT/wifi_sockets.py.bak"
assert_fail "missing lab/wifi_sockets.py is rejected by check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
mv "$TMPDIR_ROOT/wifi_sockets.py.bak" "$LAB_DIR/wifi_sockets.py"

mv "$GOOD_DIR/terminal_layout.py" "$TMPDIR_ROOT/deck_terminal_layout.py.bak"
assert_fail "missing deck/terminal_layout.py is rejected by check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
mv "$TMPDIR_ROOT/deck_terminal_layout.py.bak" "$GOOD_DIR/terminal_layout.py"

printf '# trusted init\n' > "$LAB_DIR/__init__.py"
chmod 600 "$LAB_DIR/__init__.py"
printf '# trusted deck init\n' > "$GOOD_DIR/__init__.py"
chmod 600 "$GOOD_DIR/__init__.py"
assert_pass "trusted 0600 lab/__init__.py and deck/__init__.py pass check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"

chmod 666 "$LAB_DIR/__init__.py"
assert_fail "world-writable lab/__init__.py is rejected by check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
rm -f "$LAB_DIR/__init__.py"

rm -f "$GOOD_DIR/__init__.py"
ln -s "$TMPDIR_ROOT/nonexistent_init_target.py" "$GOOD_DIR/__init__.py"
assert_fail "dangling symlink deck/__init__.py is rejected by check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
assert_err_contains "dangling symlink deck/__init__.py error mentions symlink" "symlink"
rm -f "$GOOD_DIR/__init__.py"

# 10c. __pycache__ and .pyc trust checks in deck/lab/wifi_motion_lab_ctl.sh
mkdir -p "$LAB_DIR/__pycache__" "$GOOD_DIR/__pycache__"
chmod 700 "$LAB_DIR/__pycache__" "$GOOD_DIR/__pycache__"
assert_pass "empty 0700 lab/__pycache__ and deck/__pycache__ pass check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"

printf 'trusted bytecode' > "$LAB_DIR/__pycache__/wifi_sockets.cpython-312.pyc"
chmod 600 "$LAB_DIR/__pycache__/wifi_sockets.cpython-312.pyc"
printf 'trusted bytecode' > "$GOOD_DIR/__pycache__/terminal_layout.cpython-312.pyc"
chmod 600 "$GOOD_DIR/__pycache__/terminal_layout.cpython-312.pyc"
assert_pass "trusted 0700/__pycache__ with 0600 .pyc files passes check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"

chmod 770 "$LAB_DIR/__pycache__"
assert_fail "group-writable 0770 lab/__pycache__ is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
assert_err_contains "group-writable lab/__pycache__ error mentions unsafe mode" "unsafe mode"
chmod 777 "$LAB_DIR/__pycache__"
assert_fail "world-writable 0777 lab/__pycache__ is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
chmod 700 "$LAB_DIR/__pycache__"

chmod 770 "$GOOD_DIR/__pycache__"
assert_fail "group-writable 0770 deck/__pycache__ is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
chmod 700 "$GOOD_DIR/__pycache__"

chmod 777 "$LAB_DIR/__pycache__/wifi_sockets.cpython-312.pyc"
assert_fail "world-writable 0777 .pyc inside lab/__pycache__ is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
assert_fail "launch_wifi_motion_lab refuses world-writable poisoned .pyc in lab/__pycache__" \
  sh -c 'DECK_LAB_CTL_LIB_ONLY=1; . "$1"; DECK="$2" DECK_LAB_RUNTIME_ROOT="$3" DECK_ENABLE_WIFI_MOTION_LAB=1 launch_wifi_motion_lab "$4" >/dev/null 2>&1' \
  _ "$REPO_ROOT/deck/lab/wifi_motion_lab_ctl.sh" "$GOOD_DIR" "$TMPDIR_ROOT/lab_rt" "$CURRENT_UID"
chmod 600 "$LAB_DIR/__pycache__/wifi_sockets.cpython-312.pyc"

chmod 666 "$GOOD_DIR/__pycache__/terminal_layout.cpython-312.pyc"
assert_fail "world-writable 0666 .pyc inside deck/__pycache__ is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
chmod 600 "$GOOD_DIR/__pycache__/terminal_layout.cpython-312.pyc"

ln -s "$LAB_DIR/__pycache__/wifi_sockets.cpython-312.pyc" "$LAB_DIR/__pycache__/sym.pyc"
assert_fail "symlinked .pyc inside lab/__pycache__ is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
assert_err_contains "symlinked .pyc error mentions symlink" "symlink"
rm -f "$LAB_DIR/__pycache__/sym.pyc"

mkdir -p "$LAB_DIR/__pycache__/nested_subdir"
chmod 700 "$LAB_DIR/__pycache__/nested_subdir"
assert_fail "nested subdirectory inside lab/__pycache__ is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
rmdir "$LAB_DIR/__pycache__/nested_subdir"

rm -rf "$LAB_DIR/__pycache__"
ln -s "$TMPDIR_ROOT/nonexistent_pycache" "$LAB_DIR/__pycache__"
assert_fail "symlinked lab/__pycache__ is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
assert_err_contains "symlinked lab/__pycache__ error mentions symlink" "symlink"
rm -f "$LAB_DIR/__pycache__"

rm -rf "$GOOD_DIR/__pycache__"
ln -s "$TMPDIR_ROOT/nonexistent_deck_pycache" "$GOOD_DIR/__pycache__"
assert_fail "symlinked deck/__pycache__ is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
assert_err_contains "symlinked deck/__pycache__ error mentions symlink" "symlink"
rm -f "$GOOD_DIR/__pycache__"

printf 'direct pyc' > "$LAB_DIR/runtime.pyc"
chmod 600 "$LAB_DIR/runtime.pyc"
assert_pass "trusted 0600 direct .pyc in lab dir passes check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
chmod 666 "$LAB_DIR/runtime.pyc"
assert_fail "world-writable direct .pyc in lab dir is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
rm -f "$LAB_DIR/runtime.pyc"

ln -s "$TMPDIR_ROOT/nonexistent_direct.pyc" "$GOOD_DIR/terminal_layout.pyc"
assert_fail "symlinked direct .pyc in deck dir is rejected" \
  check_wifi_motion_lab_target "$LAB_SCRIPT" "$CURRENT_UID"
assert_err_contains "symlinked direct .pyc error mentions symlink" "symlink"
rm -f "$GOOD_DIR/terminal_layout.pyc"

SYM_LAB_DIR="$GOOD_DIR/sym_lab"
ln -s "$LAB_DIR" "$SYM_LAB_DIR"
assert_fail "symlinked lab directory is rejected by isolated check_wifi_motion_lab_target" \
  check_wifi_motion_lab_target "$SYM_LAB_DIR/wifi_motion_lab.py" "$CURRENT_UID"
assert_fail "trailing-slash symlinked directory is rejected by verify_trusted_dir" \
  verify_trusted_dir "$SYM_LAB_DIR/" "$CURRENT_UID"
assert_err_contains "trailing-slash symlinked directory error mentions symlink" "symlink"
assert_fail "multi-trailing-slash symlinked directory is rejected by verify_trusted_dir" \
  verify_trusted_dir "$SYM_LAB_DIR///" "$CURRENT_UID"
assert_pass "valid directory with trailing slash passes verify_trusted_dir" \
  verify_trusted_dir "$LAB_DIR/" "$CURRENT_UID"
assert_pass "root directory with repeated slashes normalizes to / in verify_trusted_dir" \
  verify_trusted_dir "///" 0

# Verify launch_wifi_motion_lab defaults to --transitions-only, honors DECK_WIFI_MOTION_LAB_LOG_SAMPLES=1,
# and runs python3 in isolated mode (-I) with -B so PYTHONPATH cannot shadow trusted modules and no bytecode is written.
printf '#!/usr/bin/env python3\nimport sys\nprint(" ".join(sys.argv[1:]))\n' > "$LAB_SCRIPT"
chmod 700 "$LAB_SCRIPT"
_default_lab_args=$(DECK="$GOOD_DIR" DECK_LAB_RUNTIME_ROOT="$TMPDIR_ROOT/lab_rt" \
  DECK_ENABLE_WIFI_MOTION_LAB=1 launch_wifi_motion_lab "$CURRENT_UID" --max-samples 1)
if [ "$_default_lab_args" = "--transitions-only --max-samples 1" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: launch_wifi_motion_lab passes --transitions-only by default\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: launch_wifi_motion_lab expected "--transitions-only --max-samples 1", got "%s"\n' "$_default_lab_args" >&2
fi
_override_lab_args=$(DECK="$GOOD_DIR" DECK_LAB_RUNTIME_ROOT="$TMPDIR_ROOT/lab_rt" \
  DECK_ENABLE_WIFI_MOTION_LAB=1 DECK_WIFI_MOTION_LAB_LOG_SAMPLES=1 \
  launch_wifi_motion_lab "$CURRENT_UID" --max-samples 1)
if [ "$_override_lab_args" = "--max-samples 1" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: launch_wifi_motion_lab omits --transitions-only when DECK_WIFI_MOTION_LAB_LOG_SAMPLES=1\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: launch_wifi_motion_lab override expected "--max-samples 1", got "%s"\n' "$_override_lab_args" >&2
fi

SHADOW_PY_DIR="$TMPDIR_ROOT/shadow_py"
mkdir -p "$SHADOW_PY_DIR"
printf 'SHADOWED = True\n' > "$SHADOW_PY_DIR/runtime.py"
cat > "$LAB_SCRIPT" <<'EOF'
#!/usr/bin/env python3
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import runtime
print("isolated=%s no_pyc=%s shadowed=%s" % (sys.flags.isolated, sys.flags.dont_write_bytecode, getattr(runtime, "SHADOWED", False)))
EOF
chmod 700 "$LAB_SCRIPT"
rm -rf "$LAB_DIR/__pycache__"
_iso_out=$(PYTHONPATH="$SHADOW_PY_DIR" DECK="$GOOD_DIR" DECK_LAB_RUNTIME_ROOT="$TMPDIR_ROOT/lab_rt" \
  DECK_ENABLE_WIFI_MOTION_LAB=1 launch_wifi_motion_lab "$CURRENT_UID")
if [ "$_iso_out" = "isolated=1 no_pyc=1 shadowed=False" ] && [ ! -e "$LAB_DIR/__pycache__" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: launch_wifi_motion_lab runs python3 with -I -B ignoring PYTHONPATH and not writing __pycache__\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: launch_wifi_motion_lab isolated/-B expected "isolated=1 no_pyc=1 shadowed=False" and no __pycache__, got "%s"\n' "$_iso_out" >&2
fi

# Re-source deck_watchdog.sh so subsequent tests exercise production watchdog functions directly
DECK_WATCHDOG_LIB_ONLY=1
# shellcheck source=../deck/deck_watchdog.sh
. "$REPO_ROOT/deck/deck_watchdog.sh"

# 11. Cross-platform stat handling (GNU/Toybox/BusyBox -c, BSD -f, uid 0 vs uid 2000, fail-closed)
MOCK_BIN="$TMPDIR_ROOT/mock_bin"
mkdir -p "$MOCK_BIN"
ORIG_PATH="$PATH"

# 11a. Toybox/BusyBox-style stat -c returning uid 0 and leading-zero mode 0700
cat > "$MOCK_BIN/stat" <<'EOF'
#!/bin/sh
if [ "$1" = "-c" ] && [ "$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
if [ "$1" = "-c" ] && [ "$2" = "%a" ]; then
  printf '0700\n'
  exit 0
fi
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
PATH="$MOCK_BIN:$ORIG_PATH"
assert_pass "stat -c returning uid 0 and mode 0700 passes default uid 0 check" \
  verify_trusted_script "$GOOD_SCRIPT"

# 11b. Mock stat returning Android shell uid 2000
cat > "$MOCK_BIN/stat" <<'EOF'
#!/bin/sh
if [ "$1" = "-c" ] && [ "$2" = "%u" ]; then
  printf '2000\n'
  exit 0
fi
if [ "$1" = "-c" ] && [ "$2" = "%a" ]; then
  printf '700\n'
  exit 0
fi
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
assert_fail "stat -c returning Android shell uid 2000 is rejected" \
  verify_trusted_script "$GOOD_SCRIPT"

# 11c. BSD stat -f fallback when -c is unsupported
cat > "$MOCK_BIN/stat" <<'EOF'
#!/bin/sh
if [ "$1" = "-f" ] && [ "$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
if [ "$1" = "-f" ] && [ "$2" = "%Lp" ]; then
  printf '700\n'
  exit 0
fi
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
assert_pass "BSD stat -f fallback returning uid 0 and 700 passes" \
  verify_trusted_script "$GOOD_SCRIPT"

# 11d. Failing stat (fail-closed)
cat > "$MOCK_BIN/stat" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$MOCK_BIN/stat"
assert_fail "failing stat is rejected (fail-closed)" \
  verify_trusted_script "$GOOD_SCRIPT"

PATH="$ORIG_PATH"

# --- Source boot/99-deck.sh helpers without starting main_loop ---
DECK_BOOT_LIB_ONLY=1
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"

FAKE_CH="$TMPDIR_ROOT/fake_chroot"
mkdir -p "$FAKE_CH/root/deck"
chmod 755 "$FAKE_CH"
chmod 700 "$FAKE_CH/root" "$FAKE_CH/root/deck"

assert_pass "boot/99-deck.sh verify_chroot_paths accepts valid dirs" \
  verify_chroot_paths "$FAKE_CH" "$CURRENT_UID"

if [ "$CURRENT_UID" != "0" ]; then
  assert_fail "boot/99-deck.sh verify_chroot_paths rejects non-root chroot by default" \
    verify_chroot_paths "$FAKE_CH"
fi

SYM_CH="$TMPDIR_ROOT/sym_chroot"
ln -s "$FAKE_CH" "$SYM_CH"
assert_fail "boot/99-deck.sh verify_chroot_paths rejects symlinked chroot" \
  verify_chroot_paths "$SYM_CH" "$CURRENT_UID"

chmod 777 "$FAKE_CH"
assert_fail "boot/99-deck.sh verify_chroot_paths rejects world-writable chroot" \
  verify_chroot_paths "$FAKE_CH" "$CURRENT_UID"
chmod 755 "$FAKE_CH"

SYM_DECK_CH="$TMPDIR_ROOT/fake_chroot_sym_deck"
mkdir -p "$SYM_DECK_CH/root"
chmod 755 "$SYM_DECK_CH" "$SYM_DECK_CH/root"
ln -s "$GOOD_DIR" "$SYM_DECK_CH/root/deck"
assert_fail "boot/99-deck.sh verify_chroot_paths rejects symlinked chroot/root/deck" \
  verify_chroot_paths "$SYM_DECK_CH" "$CURRENT_UID"

SYM_ROOT_DECOY="$TMPDIR_ROOT/decoy_root"
mkdir -p "$SYM_ROOT_DECOY/deck"
chmod 700 "$SYM_ROOT_DECOY" "$SYM_ROOT_DECOY/deck"
SYM_ROOT_CH="$TMPDIR_ROOT/fake_chroot_sym_root"
mkdir -p "$SYM_ROOT_CH"
chmod 755 "$SYM_ROOT_CH"
ln -s "$SYM_ROOT_DECOY" "$SYM_ROOT_CH/root"
assert_fail "boot/99-deck.sh verify_chroot_paths rejects symlinked chroot/root pointing to trusted decoy" \
  verify_chroot_paths "$SYM_ROOT_CH" "$CURRENT_UID"
assert_err_contains "symlinked chroot/root error mentions symlink" "symlink"

_SAVED_CH="${CH:-}"
_SAVED_LOG_DIR="${LOG_DIR:-}"
_SAVED_HOST_LOG="${HOST_LOG:-}"
CH="$SYM_ROOT_CH"
LOG_DIR="$SYM_ROOT_CH/root/deck/logs"
HOST_LOG="$SYM_ROOT_CH/root/deck/logs/deck.log"
assert_fail "boot/99-deck.sh prepare_host_log rejects symlinked chroot/root" \
  prepare_host_log "$CURRENT_UID"
assert_err_contains "prepare_host_log symlinked chroot/root error mentions symlink" "symlink"
CH="$_SAVED_CH"
LOG_DIR="$_SAVED_LOG_DIR"
HOST_LOG="$_SAVED_HOST_LOG"

chmod 770 "$FAKE_CH/root"
assert_fail "boot/99-deck.sh verify_chroot_paths rejects group-writable 0770 chroot/root" \
  verify_chroot_paths "$FAKE_CH" "$CURRENT_UID"
assert_err_contains "group-writable chroot/root error mentions unsafe mode" "group/world-writable"

chmod 775 "$FAKE_CH/root"
assert_fail "boot/99-deck.sh verify_chroot_paths rejects 0775 chroot/root" \
  verify_chroot_paths "$FAKE_CH" "$CURRENT_UID"
assert_err_contains "0775 chroot/root rejection mentions unsafe mode" "unsafe mode"

chmod 777 "$FAKE_CH/root"
assert_fail "boot/99-deck.sh verify_chroot_paths rejects world-writable 0777 chroot/root" \
  verify_chroot_paths "$FAKE_CH" "$CURRENT_UID"
assert_err_contains "world-writable chroot/root error mentions unsafe mode" "group/world-writable"
chmod 700 "$FAKE_CH/root"

ROOT_UID_MOCK_BIN="$TMPDIR_ROOT/root_uid_mock_bin"
mkdir -p "$ROOT_UID_MOCK_BIN"
cat > "$ROOT_UID_MOCK_BIN/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  if [ "\$3" = "$FAKE_CH/root" ]; then
    echo 1000
  else
    echo 0
  fi
  exit 0
fi
if [ "\$1" = "-c" ] && [ "\$2" = "%a" ]; then
  echo 700
  exit 0
fi
exit 1
EOF
chmod 755 "$ROOT_UID_MOCK_BIN/stat"
PATH="$ROOT_UID_MOCK_BIN:$ORIG_PATH"
assert_fail "boot/99-deck.sh verify_chroot_paths rejects wrong-owner chroot/root" \
  verify_chroot_paths "$FAKE_CH" 0
assert_err_contains "wrong-owner chroot/root rejection mentions uid mismatch" "expected 0"
PATH="$ORIG_PATH"

# 12. Relative daemon path resolution (lte/lte_watch -> /root/deck/lte/lte_watch.py) and FILES manifest
RESOLVED_LTE=$(resolve_daemon_script "lte/lte_watch" "/root/deck")
if [ "$RESOLVED_LTE" = "/root/deck/lte/lte_watch.py" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: resolve_daemon_script resolves lte/lte_watch to /root/deck/lte/lte_watch.py\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: resolve_daemon_script returned "%s" (expected /root/deck/lte/lte_watch.py)\n' "$RESOLVED_LTE" >&2
fi

for _req in lte/lte_watch rf_watchdog usb_pull modem_log gnss_log; do
  case " $FILES " in
    *" $_req "*)
      PASS=$((PASS + 1))
      printf 'PASS: FILES includes %s\n' "$_req"
      ;;
    *)
      FAIL=$((FAIL + 1))
      printf 'FAIL: FILES missing %s (FILES="%s")\n' "$_req" "$FILES" >&2
      ;;
  esac
done

# 13. Trust checks on /root/deck/lte subdirectory for lte/lte_watch.py
LTE_SUBDIR="$GOOD_DIR/lte"
mkdir -p "$LTE_SUBDIR"
chmod 700 "$LTE_SUBDIR"
LTE_SCRIPT=$(resolve_daemon_script "lte/lte_watch" "$GOOD_DIR")
printf '#!/usr/bin/python3\nprint("ok")\n' > "$LTE_SCRIPT"
chmod 700 "$LTE_SCRIPT"

assert_pass "0700 lte/lte_watch.py in 0700 lte subdir passes verify_trusted_script" \
  verify_trusted_script "$LTE_SCRIPT" "$CURRENT_UID"

if [ "$CURRENT_UID" != "0" ]; then
  assert_fail "non-root-owned lte/ subdir is rejected by default uid 0 check" \
    verify_trusted_script "$LTE_SCRIPT"
  assert_err_contains "non-root lte/ rejection mentions uid mismatch" "expected 0"
fi

chmod 770 "$LTE_SUBDIR"
assert_fail "group-writable lte/ subdir is rejected" \
  verify_trusted_script "$LTE_SCRIPT" "$CURRENT_UID"
chmod 700 "$LTE_SUBDIR"

# 14. Mode-matrix regression tests for boot/99-deck.sh (mksh-safe POSIX case checks)
MODE_MOCK_BIN="$TMPDIR_ROOT/mode_mock_bin"
mkdir -p "$MODE_MOCK_BIN"
cat > "$MODE_MOCK_BIN/stat" <<'EOF'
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
chmod 755 "$MODE_MOCK_BIN/stat"

MODE_TEST_DIR="$TMPDIR_ROOT/boot99_mode_matrix"
mkdir -p "$MODE_TEST_DIR"
chmod 700 "$MODE_TEST_DIR"
MODE_TEST_SCRIPT="$MODE_TEST_DIR/script.sh"
MODE_TEST_LOG="$MODE_TEST_DIR/deck.log"
printf '#!/bin/sh\necho ok\n' > "$MODE_TEST_SCRIPT"
printf 'log\n' > "$MODE_TEST_LOG"
chmod 700 "$MODE_TEST_SCRIPT"
chmod 600 "$MODE_TEST_LOG"

SAFE_MODES="0755 0750 0700 0644 0640 0600 2755"
UNSAFE_MODES="0777 0776 0775 0770 0720 0664 0602 0020 0002"

PATH="$MODE_MOCK_BIN:$ORIG_PATH"
MOCK_STAT_UID="0"
MOCK_STAT_DEFAULT_MODE="0700"
export MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE

for _m in $SAFE_MODES; do
  MOCK_STAT_MODE="$_m"
  export MOCK_STAT_MODE

  MOCK_STAT_TARGET="$MODE_TEST_DIR"
  export MOCK_STAT_TARGET
  assert_pass "boot/99-deck.sh verify_trusted_dir accepts safe mode $_m" \
    verify_trusted_dir "$MODE_TEST_DIR" 0

  MOCK_STAT_TARGET="$MODE_TEST_SCRIPT"
  export MOCK_STAT_TARGET
  assert_pass "boot/99-deck.sh verify_trusted_script accepts safe mode $_m" \
    verify_trusted_script "$MODE_TEST_SCRIPT" 0

  MOCK_STAT_TARGET="$MODE_TEST_LOG"
  export MOCK_STAT_TARGET
  assert_pass "boot/99-deck.sh verify_trusted_log accepts safe mode $_m" \
    verify_trusted_log "$MODE_TEST_LOG" 0
done

for _m in $UNSAFE_MODES; do
  MOCK_STAT_MODE="$_m"
  export MOCK_STAT_MODE

  MOCK_STAT_TARGET="$MODE_TEST_DIR"
  export MOCK_STAT_TARGET
  assert_fail "boot/99-deck.sh verify_trusted_dir rejects unsafe mode $_m" \
    verify_trusted_dir "$MODE_TEST_DIR" 0
  assert_err_contains "boot/99-deck.sh verify_trusted_dir unsafe mode $_m error format" "unsafe mode $_m (group/world-writable)"

  MOCK_STAT_TARGET="$MODE_TEST_SCRIPT"
  export MOCK_STAT_TARGET
  assert_fail "boot/99-deck.sh verify_trusted_script rejects unsafe mode $_m" \
    verify_trusted_script "$MODE_TEST_SCRIPT" 0
  assert_err_contains "boot/99-deck.sh verify_trusted_script unsafe mode $_m error format" "unsafe mode $_m (group/world-writable)"

  MOCK_STAT_TARGET="$MODE_TEST_LOG"
  export MOCK_STAT_TARGET
  assert_fail "boot/99-deck.sh verify_trusted_log rejects unsafe mode $_m" \
    verify_trusted_log "$MODE_TEST_LOG" 0
  assert_err_contains "boot/99-deck.sh verify_trusted_log unsafe mode $_m error format" "unsafe mode $_m (group/world-writable)"
done

for _bad in "" "0888" "rwxr-xr-x"; do
  MOCK_STAT_MODE="$_bad"
  export MOCK_STAT_MODE
  MOCK_STAT_TARGET="$MODE_TEST_DIR"
  export MOCK_STAT_TARGET
  assert_fail "boot/99-deck.sh verify_trusted_dir fails closed on invalid stat mode '$_bad'" \
    verify_trusted_dir "$MODE_TEST_DIR" 0
done

unset MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE MOCK_STAT_MODE MOCK_STAT_TARGET
PATH="$ORIG_PATH"

# 14b. Mode-matrix regression tests for deck/lab/wifi_motion_lab_ctl.sh (mksh-safe POSIX case checks)
DECK_LAB_CTL_LIB_ONLY=1
# shellcheck source=../deck/lab/wifi_motion_lab_ctl.sh
. "$REPO_ROOT/deck/lab/wifi_motion_lab_ctl.sh"

PATH="$MODE_MOCK_BIN:$ORIG_PATH"
MOCK_STAT_UID="0"
MOCK_STAT_DEFAULT_MODE="0700"
export MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE

for _m in $SAFE_MODES; do
  MOCK_STAT_MODE="$_m"
  export MOCK_STAT_MODE

  MOCK_STAT_TARGET="$MODE_TEST_DIR"
  export MOCK_STAT_TARGET
  assert_pass "wifi_motion_lab_ctl.sh verify_trusted_dir accepts safe mode $_m" \
    verify_trusted_dir "$MODE_TEST_DIR" 0

  MOCK_STAT_TARGET="$MODE_TEST_SCRIPT"
  export MOCK_STAT_TARGET
  assert_pass "wifi_motion_lab_ctl.sh verify_trusted_script accepts safe mode $_m" \
    verify_trusted_script "$MODE_TEST_SCRIPT" 0
done

for _m in $UNSAFE_MODES; do
  MOCK_STAT_MODE="$_m"
  export MOCK_STAT_MODE

  MOCK_STAT_TARGET="$MODE_TEST_DIR"
  export MOCK_STAT_TARGET
  assert_fail "wifi_motion_lab_ctl.sh verify_trusted_dir rejects unsafe mode $_m" \
    verify_trusted_dir "$MODE_TEST_DIR" 0
  assert_err_contains "wifi_motion_lab_ctl.sh verify_trusted_dir unsafe mode $_m error format" "unsafe mode $_m (group/world-writable)"

  MOCK_STAT_TARGET="$MODE_TEST_SCRIPT"
  export MOCK_STAT_TARGET
  assert_fail "wifi_motion_lab_ctl.sh verify_trusted_script rejects unsafe mode $_m" \
    verify_trusted_script "$MODE_TEST_SCRIPT" 0
  assert_err_contains "wifi_motion_lab_ctl.sh verify_trusted_script unsafe mode $_m error format" "unsafe mode $_m (group/world-writable)"
done

for _bad in "" "0888" "rwxr-xr-x"; do
  MOCK_STAT_MODE="$_bad"
  export MOCK_STAT_MODE
  MOCK_STAT_TARGET="$MODE_TEST_DIR"
  export MOCK_STAT_TARGET
  assert_fail "wifi_motion_lab_ctl.sh verify_trusted_dir fails closed on invalid stat mode '$_bad'" \
    verify_trusted_dir "$MODE_TEST_DIR" 0

  MOCK_STAT_TARGET="$MODE_TEST_SCRIPT"
  export MOCK_STAT_TARGET
  assert_fail "wifi_motion_lab_ctl.sh verify_trusted_script fails closed on invalid stat mode '$_bad'" \
    verify_trusted_script "$MODE_TEST_SCRIPT" 0
done

unset MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE MOCK_STAT_MODE MOCK_STAT_TARGET
PATH="$ORIG_PATH"

# 15. Static regression check: block leading-zero octal arithmetic in $(( ... )) across boot/*.sh, deck/*.sh, and deck/lab/*.sh
OCTAL_ARITH_HITS=$(grep -En '(&[[:space:]]*0[0-7]+|\$\(\([^)]*([^0-9a-zA-Z_]|^)0([0-7]|\$))' "$REPO_ROOT"/boot/*.sh "$REPO_ROOT"/deck/*.sh "$REPO_ROOT"/deck/lab/*.sh || true)
if [ -z "$OCTAL_ARITH_HITS" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: static check confirms zero leading-zero octal arithmetic in boot/*.sh, deck/*.sh, and deck/lab/*.sh\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: leading-zero octal arithmetic detected in boot/*.sh, deck/*.sh, or deck/lab/*.sh:\n%s\n' "$OCTAL_ARITH_HITS" >&2
fi

# 15b. Static consolidation check: only boot/lib-trust.sh defines get_uid, get_mode, and mode_has_group_or_world_write
# (boot/flash-modem.sh embeds a self-contained remote adb su -c string for host-to-device verification).
DUP_TRUST_HITS=$(grep -En '^[[:space:]]*(get_uid|get_mode|mode_has_group_or_world_write)\(\)' \
  "$REPO_ROOT"/boot/99-deck.sh \
  "$REPO_ROOT"/boot/10-a506-zap-pil.sh \
  "$REPO_ROOT"/boot/bcb_hygiene.sh \
  "$REPO_ROOT"/boot/restore-adb-keys.sh \
  "$REPO_ROOT"/boot/stage2-service.sh \
  "$REPO_ROOT"/deck/deck_watchdog.sh \
  "$REPO_ROOT"/deck/lab/wifi_motion_lab_ctl.sh || true)
if [ -z "$DUP_TRUST_HITS" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: static check confirms zero duplicated get_uid/get_mode/mode_has_group_or_world_write definitions across boot and deck scripts\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: duplicated trust helper definitions detected:\n%s\n' "$DUP_TRUST_HITS" >&2
fi

# 16. Optional capability-checked sensor_daemon helpers in deck/deck_watchdog.sh
DECK_WATCHDOG_LIB_ONLY=1
# shellcheck source=../deck/deck_watchdog.sh
. "$REPO_ROOT/deck/deck_watchdog.sh"

SENSOR_DEV_DIR="$TMPDIR_ROOT/dev_input"
mkdir -p "$SENSOR_DEV_DIR"
: > "$SENSOR_DEV_DIR/event0"
: > "$SENSOR_DEV_DIR/event2"
chmod 600 "$SENSOR_DEV_DIR/event0" "$SENSOR_DEV_DIR/event2"
SENSOR_DEV_DIR_EMPTY="$TMPDIR_ROOT/dev_input_empty"
mkdir -p "$SENSOR_DEV_DIR_EMPTY"

SENSOR_DEV_EMPTY="$TMPDIR_ROOT/input_devices_empty"
printf 'N: Name="TouchScreen"\nH: Handlers=event0\n\n' > "$SENSOR_DEV_EMPTY"
SENSOR_DEV_ACCEL="$TMPDIR_ROOT/input_devices_accel"
printf 'N: Name="bmi160_accel"\nH: Handlers=kbd event2\n\n' > "$SENSOR_DEV_ACCEL"
SENSOR_DEV_MULTI="$TMPDIR_ROOT/input_devices_multi"
printf 'N: Name="bmi160_accel"\nH: Handlers=event9 event2\n\n' > "$SENSOR_DEV_MULTI"

assert_fail "has_evdev_sensors rejects missing input devices file" \
  has_evdev_sensors "$TMPDIR_ROOT/does_not_exist_input_devices" "$SENSOR_DEV_DIR"
assert_fail "has_evdev_sensors rejects non-sensor input devices" \
  has_evdev_sensors "$SENSOR_DEV_EMPTY" "$SENSOR_DEV_DIR"
assert_fail "has_evdev_sensors rejects matching sensor with missing event node" \
  has_evdev_sensors "$SENSOR_DEV_ACCEL" "$SENSOR_DEV_DIR_EMPTY"
assert_pass "has_evdev_sensors detects matching evdev sensor with readable node" \
  has_evdev_sensors "$SENSOR_DEV_ACCEL" "$SENSOR_DEV_DIR"
assert_pass "has_evdev_sensors checks remaining event* tokens when first is missing" \
  has_evdev_sensors "$SENSOR_DEV_MULTI" "$SENSOR_DEV_DIR"

if [ "$CURRENT_UID" -ne 0 ]; then
  chmod 000 "$SENSOR_DEV_DIR/event2"
  assert_fail "has_evdev_sensors rejects unreadable event node" \
    has_evdev_sensors "$SENSOR_DEV_ACCEL" "$SENSOR_DEV_DIR"
  chmod 600 "$SENSOR_DEV_DIR/event2"
fi

unset DECK_ENABLE_SENSOR_DAEMON
assert_fail "sensor_daemon_enabled returns false without sensors or opt-in" \
  sensor_daemon_enabled "$GOOD_DIR" "$SENSOR_DEV_EMPTY" "$CURRENT_UID" "$SENSOR_DEV_DIR"
assert_fail "sensor_daemon_enabled returns false when matching sensor node is missing" \
  sensor_daemon_enabled "$GOOD_DIR" "$SENSOR_DEV_ACCEL" "$CURRENT_UID" "$SENSOR_DEV_DIR_EMPTY"
assert_pass "sensor_daemon_enabled returns true when matching evdev sensor node is readable" \
  sensor_daemon_enabled "$GOOD_DIR" "$SENSOR_DEV_ACCEL" "$CURRENT_UID" "$SENSOR_DEV_DIR"

DECK_ENABLE_SENSOR_DAEMON=1
export DECK_ENABLE_SENSOR_DAEMON
assert_pass "sensor_daemon_enabled honors DECK_ENABLE_SENSOR_DAEMON=1 override" \
  sensor_daemon_enabled "$GOOD_DIR" "$SENSOR_DEV_EMPTY" "$CURRENT_UID" "$SENSOR_DEV_DIR_EMPTY"

DECK_ENABLE_SENSOR_DAEMON=0
export DECK_ENABLE_SENSOR_DAEMON
assert_fail "sensor_daemon_enabled honors DECK_ENABLE_SENSOR_DAEMON=0 opt-out" \
  sensor_daemon_enabled "$GOOD_DIR" "$SENSOR_DEV_ACCEL" "$CURRENT_UID" "$SENSOR_DEV_DIR"
unset DECK_ENABLE_SENSOR_DAEMON

SENSOR_FLAG="$GOOD_DIR/.enable_sensor_daemon"
printf '1\n' > "$SENSOR_FLAG"
chmod 777 "$SENSOR_FLAG"
assert_fail "sensor_daemon_enabled ignores world-writable .enable_sensor_daemon flag" \
  sensor_daemon_enabled "$GOOD_DIR" "$SENSOR_DEV_EMPTY" "$CURRENT_UID" "$SENSOR_DEV_DIR_EMPTY"
chmod 600 "$SENSOR_FLAG"
assert_pass "sensor_daemon_enabled honors trusted .enable_sensor_daemon flag" \
  sensor_daemon_enabled "$GOOD_DIR" "$SENSOR_DEV_EMPTY" "$CURRENT_UID" "$SENSOR_DEV_DIR_EMPTY"
rm -f "$SENSOR_FLAG"

# 17. Hardened log_msg (umask 0002/0000), rotate_log (cp failure, symlink .1, stale lock), and kmsg_log (symlink/FIFO)
_ORIG_UMASK=$(umask)
for _test_umask in 0002 0000; do
  _um_deck="$TMPDIR_ROOT/umask_${_test_umask}_deck"
  mkdir -p "$_um_deck"
  chmod 700 "$_um_deck"
  DECK="$_um_deck"
  LOG_DIR="$_um_deck/logs"
  LOG="$LOG_DIR/deck.log"
  LOG_MAX_BYTES=2097152
  LOG_MAX_BACKUPS=3
  KMSG="$TMPDIR_ROOT/umask_${_test_umask}_kmsg"
  : > "$KMSG"

  umask "$_test_umask"
  log_msg "first line under $_test_umask" "$CURRENT_UID"
  _after_umask=$(umask)
  umask "$_ORIG_UMASK"

  if [ "$_after_umask" = "$_test_umask" ]; then
    PASS=$((PASS + 1))
    printf 'PASS: log_msg under umask %s preserves caller umask\n' "$_test_umask"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: log_msg under umask %s mutated caller umask to %s\n' "$_test_umask" "$_after_umask" >&2
  fi

  _log_mode=$(get_mode "$LOG" 2>/dev/null || printf 'MISSING')
  if [ "$_log_mode" = "600" ]; then
    PASS=$((PASS + 1))
    printf 'PASS: log_msg under umask %s creates deck.log with mode 600\n' "$_test_umask"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: log_msg under umask %s created deck.log with mode %s (expected 600)\n' "$_test_umask" "$_log_mode" >&2
  fi

  assert_pass "verify_trusted_log accepts deck.log created under umask $_test_umask" \
    verify_trusted_log "$LOG" "$CURRENT_UID"

  umask "$_test_umask"
  log_msg "second line under $_test_umask" "$CURRENT_UID"
  umask "$_ORIG_UMASK"

  if grep -q "first line under $_test_umask" "$LOG" && grep -q "second line under $_test_umask" "$LOG"; then
    PASS=$((PASS + 1))
    printf 'PASS: log_msg under umask %s persists both initial and subsequent writes\n' "$_test_umask"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: log_msg under umask %s missed expected log lines\n' "$_test_umask" >&2
  fi
done
umask "$_ORIG_UMASK"

# 17b. rotate_log copy-failure preserves active log, preserves existing .1, and cleans lock/temp
ROT_CP_DIR="$TMPDIR_ROOT/rot_cp_fail"
mkdir -p "$ROT_CP_DIR"
chmod 700 "$ROT_CP_DIR"
ROT_CP_LOG="$ROT_CP_DIR/deck.log"
printf 'ACTIVE_LOG_PAYLOAD_MUST_SURVIVE_CP_FAILURE_1234567890\n' > "$ROT_CP_LOG"
chmod 600 "$ROT_CP_LOG"
printf 'EXISTING_BACKUP_ONE\n' > "${ROT_CP_LOG}.1"
chmod 600 "${ROT_CP_LOG}.1"

FAIL_CP_BIN="$TMPDIR_ROOT/fail_cp_bin"
mkdir -p "$FAIL_CP_BIN"
cat > "$FAIL_CP_BIN/cp" <<'EOF'
#!/bin/sh
exit 1
EOF
chmod 755 "$FAIL_CP_BIN/cp"

PATH="$FAIL_CP_BIN:$ORIG_PATH"
hash -r 2>/dev/null || true
assert_fail "rotate_log returns non-zero when cp fails" \
  rotate_log "$ROT_CP_LOG" 16 3 30 1
PATH="$ORIG_PATH"
hash -r 2>/dev/null || true

if grep -q "ACTIVE_LOG_PAYLOAD_MUST_SURVIVE_CP_FAILURE_1234567890" "$ROT_CP_LOG"; then
  PASS=$((PASS + 1))
  printf 'PASS: rotate_log cp failure leaves active deck.log untruncated\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: rotate_log cp failure truncated or altered active deck.log\n' >&2
fi
if grep -q "EXISTING_BACKUP_ONE" "${ROT_CP_LOG}.1"; then
  PASS=$((PASS + 1))
  printf 'PASS: rotate_log cp failure preserves existing .1 backup\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: rotate_log cp failure clobbered existing .1 backup\n' >&2
fi
if [ ! -e "${ROT_CP_LOG}.rotate.lock" ] && [ ! -e "${ROT_CP_LOG}.1.tmp.$$" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: rotate_log cp failure cleans up .rotate.lock and temp file\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: rotate_log cp failure left behind .rotate.lock or temp file\n' >&2
fi

# 17c. rotate_log refuses symlinked .1 without truncating deck.log or touching target
ROT_SYM_DIR="$TMPDIR_ROOT/rot_sym_one"
mkdir -p "$ROT_SYM_DIR"
chmod 700 "$ROT_SYM_DIR"
ROT_SYM_LOG="$ROT_SYM_DIR/deck.log"
ROT_SYM_CANARY="$TMPDIR_ROOT/rot_sym_canary"
printf 'CANARY_UNTOUCHED\n' > "$ROT_SYM_CANARY"
printf 'ACTIVE_LOG_PAYLOAD_SYMLINK_REFUSAL_1234567890\n' > "$ROT_SYM_LOG"
chmod 600 "$ROT_SYM_LOG"
ln -s "$ROT_SYM_CANARY" "${ROT_SYM_LOG}.1"

assert_fail "rotate_log returns non-zero when .1 is a symlink" \
  rotate_log "$ROT_SYM_LOG" 16 3 30 1

if grep -q "ACTIVE_LOG_PAYLOAD_SYMLINK_REFUSAL_1234567890" "$ROT_SYM_LOG"; then
  PASS=$((PASS + 1))
  printf 'PASS: rotate_log symlinked .1 refusal leaves deck.log untruncated\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: rotate_log symlinked .1 refusal truncated deck.log\n' >&2
fi
if [ -L "${ROT_SYM_LOG}.1" ] && grep -q "^CANARY_UNTOUCHED$" "$ROT_SYM_CANARY"; then
  PASS=$((PASS + 1))
  printf 'PASS: rotate_log symlinked .1 refusal leaves symlink and canary target untouched\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: rotate_log symlinked .1 refusal modified symlink or canary target\n' >&2
fi
if [ ! -e "${ROT_SYM_LOG}.rotate.lock" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: rotate_log symlinked .1 refusal cleans up .rotate.lock\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: rotate_log symlinked .1 refusal left behind .rotate.lock\n' >&2
fi

# 17d. rotate_log reclaims stale .rotate.lock and completes rotation
ROT_STALE_DIR="$TMPDIR_ROOT/rot_stale_lock"
mkdir -p "$ROT_STALE_DIR"
chmod 700 "$ROT_STALE_DIR"
ROT_STALE_LOG="$ROT_STALE_DIR/deck.log"
printf 'STALE_LOCK_ROTATION_PAYLOAD_1234567890\n' > "$ROT_STALE_LOG"
chmod 600 "$ROT_STALE_LOG"
mkdir "${ROT_STALE_LOG}.rotate.lock"
chmod 700 "${ROT_STALE_LOG}.rotate.lock"
printf '999999 1000000000\n' > "${ROT_STALE_LOG}.rotate.lock/owner"

assert_pass "rotate_log reclaims stale .rotate.lock and succeeds" \
  rotate_log "$ROT_STALE_LOG" 16 3 30 2

_stale_b1_mode=$(get_mode "${ROT_STALE_LOG}.1" 2>/dev/null || printf 'MISSING')
if [ -f "${ROT_STALE_LOG}.1" ] && [ "$_stale_b1_mode" = "600" ] && \
   grep -q "STALE_LOCK_ROTATION_PAYLOAD_1234567890" "${ROT_STALE_LOG}.1" && \
   [ ! -s "$ROT_STALE_LOG" ] && [ ! -e "${ROT_STALE_LOG}.rotate.lock" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: rotate_log stale lock reclaim rotated to mode 600 .1, truncated log, and cleaned lock\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: rotate_log stale lock reclaim post-state invalid (mode=%s)\n' "$_stale_b1_mode" >&2
fi

# 17e. kmsg_log rejects symlinks and FIFOs without writing or hanging, and writes to regular files
KMSG_SYM_TARGET="$TMPDIR_ROOT/wd_kmsg_sym_target"
KMSG_SYM="$TMPDIR_ROOT/wd_kmsg_sym"
: > "$KMSG_SYM_TARGET"
ln -s "$KMSG_SYM_TARGET" "$KMSG_SYM"
KMSG="$KMSG_SYM"
_wd_km_err=$(kmsg_log "should not write through symlink" 2>&1)
_wd_km_rc=$?
if [ "$_wd_km_rc" -eq 0 ] && [ -z "$_wd_km_err" ] && [ ! -s "$KMSG_SYM_TARGET" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: kmsg_log skips symlink target silently without writing\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: kmsg_log wrote through or errored on symlink target (rc=%d err="%s")\n' "$_wd_km_rc" "$_wd_km_err" >&2
fi

KMSG_FIFO="$TMPDIR_ROOT/wd_kmsg_fifo"
mkfifo "$KMSG_FIFO"
KMSG="$KMSG_FIFO"
_wd_km_err=$(kmsg_log "should not hang on fifo" 2>&1)
_wd_km_rc=$?
if [ "$_wd_km_rc" -eq 0 ] && [ -z "$_wd_km_err" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: kmsg_log skips FIFO target silently without hanging\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: kmsg_log errored on FIFO target (rc=%d err="%s")\n' "$_wd_km_rc" "$_wd_km_err" >&2
fi

KMSG_REG="$TMPDIR_ROOT/wd_kmsg_reg"
: > "$KMSG_REG"
KMSG="$KMSG_REG"
_wd_km_err=$(kmsg_log "regular kmsg ok" 2>&1)
_wd_km_rc=$?
if [ "$_wd_km_rc" -eq 0 ] && [ -z "$_wd_km_err" ] && grep -q '\[ghost-deck\] regular kmsg ok' "$KMSG_REG"; then
  PASS=$((PASS + 1))
  printf 'PASS: kmsg_log writes formatted line to writable regular file\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: kmsg_log failed writing to writable regular file (rc=%d err="%s")\n' "$_wd_km_rc" "$_wd_km_err" >&2
fi

# 17f. Hardened rotation lock tests for deck/deck_watchdog.sh
# Re-source deck_watchdog.sh to guarantee we test its functions directly.
DECK_WATCHDOG_LIB_ONLY=1
# shellcheck source=../deck/deck_watchdog.sh
. "$REPO_ROOT/deck/deck_watchdog.sh"

# 17f-i. 3-field owner record format (<pid> <mono> <token>) and 0600 permissions
WD_FMT_DIR="$TMPDIR_ROOT/wd_lock_fmt"
mkdir -p "$WD_FMT_DIR"
chmod 700 "$WD_FMT_DIR"
WD_FMT_LOG="$WD_FMT_DIR/deck.log"
printf 'WATCHDOG_OWNER_FORMAT_PAYLOAD_1234567890_EXCEEDING_LIMIT\n' > "$WD_FMT_LOG"
chmod 600 "$WD_FMT_LOG"
WD_OWNER_CAP="$TMPDIR_ROOT/wd_owner_cap.txt"
WD_OWNER_MODE_CAP="$TMPDIR_ROOT/wd_owner_mode.txt"
WD_LOCK_MODE_CAP="$TMPDIR_ROOT/wd_lock_mode.txt"
WD_REAL_CP=$(command -v cp)
WD_CP_INSPECT="$TMPDIR_ROOT/wd_cp_inspect"
mkdir -p "$WD_CP_INSPECT"
cat > "$WD_CP_INSPECT/cp" <<EOF
#!/bin/sh
_owner="${WD_FMT_LOG}.rotate.lock/owner"
if [ -f "\$_owner" ]; then
  cat "\$_owner" > "$WD_OWNER_CAP"
  stat -c '%a' "\$_owner" 2>/dev/null || stat -f '%Lp' "\$_owner" 2>/dev/null
fi > "$WD_OWNER_MODE_CAP"
if [ -d "${WD_FMT_LOG}.rotate.lock" ]; then
  stat -c '%a' "${WD_FMT_LOG}.rotate.lock" 2>/dev/null || stat -f '%Lp' "${WD_FMT_LOG}.rotate.lock" 2>/dev/null
fi > "$WD_LOCK_MODE_CAP"
exec "$WD_REAL_CP" "\$@"
EOF
chmod 755 "$WD_CP_INSPECT/cp"
PATH="$WD_CP_INSPECT:$ORIG_PATH"
hash -r 2>/dev/null || true
assert_pass "deck_watchdog rotate_log rotates cleanly while capturing 4-field owner record" \
  rotate_log "$WD_FMT_LOG" 16 3 30 1
PATH="$ORIG_PATH"
hash -r 2>/dev/null || true
read -r _wd_cap_pid _wd_cap_mono _wd_cap_tok _wd_cap_boot _wd_cap_extra < "$WD_OWNER_CAP"
if [ "$_wd_cap_pid" = "$$" ] && [ -n "$_wd_cap_tok" ] && [ -n "$_wd_cap_boot" ] && [ -z "$_wd_cap_extra" ] && \
   [ "$(cat "$WD_OWNER_MODE_CAP")" = "600" ] && [ "$(cat "$WD_LOCK_MODE_CAP")" = "700" ] && \
   [ ! -e "${WD_FMT_LOG}.rotate.lock" ]; then
  case "$_wd_cap_mono" in
    0|[1-9]*)
      case "$_wd_cap_mono" in
        *[!0-9]*)
          FAIL=$((FAIL + 1))
          printf 'FAIL: deck_watchdog owner record mono field is non-numeric (%s)\n' "$_wd_cap_mono" >&2
          ;;
        *)
          PASS=$((PASS + 1))
          printf 'PASS: deck_watchdog rotate_log writes 0600 4-field owner record in 0700 lock dir and releases lock\n'
          ;;
      esac
      ;;
    *)
      FAIL=$((FAIL + 1))
      printf 'FAIL: deck_watchdog owner record mono field invalid (%s)\n' "$_wd_cap_mono" >&2
      ;;
  esac
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: deck_watchdog 4-field owner check failed (pid=%s mono=%s tok=%s boot=%s extra=%s mode=%s dir_mode=%s)\n' \
    "$_wd_cap_pid" "$_wd_cap_mono" "$_wd_cap_tok" "$_wd_cap_boot" "$_wd_cap_extra" "$(cat "$WD_OWNER_MODE_CAP")" "$(cat "$WD_LOCK_MODE_CAP")" >&2
fi

# 17f-ii. Forward SNTP clock step (+60s) respects live 3-field lock from supervisor/99-deck.sh
WD_FWD_DIR="$TMPDIR_ROOT/wd_lock_fwd"
mkdir -p "$WD_FWD_DIR"
chmod 700 "$WD_FWD_DIR"
WD_FWD_LOG="$WD_FWD_DIR/deck.log"
printf 'WATCHDOG_FWD_SNTP_PAYLOAD_1234567890_EXCEEDING_LIMIT\n' > "$WD_FWD_LOG"
chmod 600 "$WD_FWD_LOG"
mkdir -p "${WD_FWD_LOG}.rotate.lock"
chmod 700 "${WD_FWD_LOG}.rotate.lock"
_wd_mono_now=$(_rotate_now_mono || echo 100)
printf '%s %s supervisor_live_tok\n' "$$" "$_wd_mono_now" > "${WD_FWD_LOG}.rotate.lock/owner"
touch -t 202001010000 "${WD_FWD_LOG}.rotate.lock" 2>/dev/null || true
WD_FUTURE_DATE_BIN="$TMPDIR_ROOT/wd_future_date_bin"
mkdir -p "$WD_FUTURE_DATE_BIN"
cat > "$WD_FUTURE_DATE_BIN/date" <<'EOF'
#!/bin/sh
printf '2000000000\n'
EOF
chmod 755 "$WD_FUTURE_DATE_BIN/date"
PATH="$WD_FUTURE_DATE_BIN:$ORIG_PATH"
hash -r 2>/dev/null || true
assert_pass "deck_watchdog rotate_log exits 0 during forward SNTP step under live 3-field lock" \
  rotate_log "$WD_FWD_LOG" 16 3 30 0
PATH="$ORIG_PATH"
hash -r 2>/dev/null || true
if [ -d "${WD_FWD_LOG}.rotate.lock" ] && grep -q "supervisor_live_tok" "${WD_FWD_LOG}.rotate.lock/owner" && \
   grep -q "WATCHDOG_FWD_SNTP_PAYLOAD_1234567890" "$WD_FWD_LOG" && [ ! -e "${WD_FWD_LOG}.1" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: deck_watchdog respects live 3-field lock during forward SNTP step\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: deck_watchdog stole or corrupted live 3-field lock during forward SNTP step\n' >&2
fi
rm -rf "${WD_FWD_LOG}.rotate.lock"

# 17f-iii. Dead PID with future timestamp reclaims immediately (< 2s)
WD_DEAD_DIR="$TMPDIR_ROOT/wd_lock_dead"
mkdir -p "$WD_DEAD_DIR"
chmod 700 "$WD_DEAD_DIR"
WD_DEAD_LOG="$WD_DEAD_DIR/deck.log"
printf 'WATCHDOG_DEAD_FUTURE_PAYLOAD_1234567890_EXCEEDING_LIMIT\n' > "$WD_DEAD_LOG"
chmod 600 "$WD_DEAD_LOG"
mkdir -p "${WD_DEAD_LOG}.rotate.lock"
printf '999999 999999999 dead_wd_tok\n' > "${WD_DEAD_LOG}.rotate.lock/owner"
_wd_t0=$(_rotate_now_mono || echo 0)
assert_pass "deck_watchdog rotate_log reclaims dead PID with future timestamp" \
  rotate_log "$WD_DEAD_LOG" 16 3 30 5
_wd_t1=$(_rotate_now_mono || echo 0)
if [ -f "${WD_DEAD_LOG}.1" ] && grep -q "WATCHDOG_DEAD_FUTURE_PAYLOAD" "${WD_DEAD_LOG}.1" && \
   [ ! -s "$WD_DEAD_LOG" ] && [ ! -e "${WD_DEAD_LOG}.rotate.lock" ] && [ $((_wd_t1 - _wd_t0)) -le 2 ]; then
  PASS=$((PASS + 1))
  printf 'PASS: deck_watchdog dead-PID future-ts lock reclaimed immediately and rotated\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: deck_watchdog dead-PID future-ts lock reclaim failed (elapsed=%ds)\n' "$((_wd_t1 - _wd_t0))" >&2
fi

# 17f-iv. Zombie PID owner is detected via LOG_ROTATE_PROC_ROOT and reclaimed immediately
WD_ZMB_DIR="$TMPDIR_ROOT/wd_lock_zombie"
mkdir -p "$WD_ZMB_DIR"
chmod 700 "$WD_ZMB_DIR"
WD_ZMB_LOG="$WD_ZMB_DIR/deck.log"
printf 'WATCHDOG_ZOMBIE_PAYLOAD_1234567890_EXCEEDING_LIMIT\n' > "$WD_ZMB_LOG"
chmod 600 "$WD_ZMB_LOG"
WD_FAKE_PROC="$TMPDIR_ROOT/wd_fake_proc"
mkdir -p "$WD_FAKE_PROC/$$"
printf '%s (sh) Z 1 1 1 0 -1 0 0 0 0 0\n' "$$" > "$WD_FAKE_PROC/$$/stat"
mkdir -p "${WD_ZMB_LOG}.rotate.lock"
printf '%s 999999999 wd_zombie_tok\n' "$$" > "${WD_ZMB_LOG}.rotate.lock/owner"
assert_pass "deck_watchdog rotate_log reclaims zombie PID lock immediately" \
  env LOG_ROTATE_PROC_ROOT="$WD_FAKE_PROC" sh -c 'DECK_WATCHDOG_LIB_ONLY=1; . "$1"; rotate_log "$2" 16 3 30 5' _ "$REPO_ROOT/deck/deck_watchdog.sh" "$WD_ZMB_LOG"
if [ -f "${WD_ZMB_LOG}.1" ] && grep -q "WATCHDOG_ZOMBIE_PAYLOAD" "${WD_ZMB_LOG}.1" && \
   [ ! -s "$WD_ZMB_LOG" ] && [ ! -e "${WD_ZMB_LOG}.rotate.lock" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: deck_watchdog zombie PID lock reclaimed and rotated cleanly\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: deck_watchdog zombie PID lock post-state invalid\n' >&2
fi

# 17f-v. Unreadable /proc/uptime under live lock exits bounded without deleting lock
WD_NOUP_DIR="$TMPDIR_ROOT/wd_lock_noup"
mkdir -p "$WD_NOUP_DIR"
chmod 700 "$WD_NOUP_DIR"
WD_NOUP_LOG="$WD_NOUP_DIR/deck.log"
printf 'WATCHDOG_NO_UPTIME_PAYLOAD_1234567890_EXCEEDING_LIMIT\n' > "$WD_NOUP_LOG"
chmod 600 "$WD_NOUP_LOG"
mkdir -p "${WD_NOUP_LOG}.rotate.lock"
printf '%s 100 wd_noup_tok\n' "$$" > "${WD_NOUP_LOG}.rotate.lock/owner"
assert_pass "deck_watchdog rotate_log handles unreadable /proc/uptime bounded under live lock" \
  env LOG_ROTATE_PROC_UPTIME="/nonexistent/proc/uptime" sh -c 'DECK_WATCHDOG_LIB_ONLY=1; . "$1"; rotate_log "$2" 16 3 1 1' _ "$REPO_ROOT/deck/deck_watchdog.sh" "$WD_NOUP_LOG"
if [ -d "${WD_NOUP_LOG}.rotate.lock" ] && grep -q "wd_noup_tok" "${WD_NOUP_LOG}.rotate.lock/owner"; then
  PASS=$((PASS + 1))
  printf 'PASS: deck_watchdog unreadable /proc/uptime respects live lock\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: deck_watchdog unreadable /proc/uptime deleted live lock\n' >&2
fi
rm -rf "${WD_NOUP_LOG}.rotate.lock"

# 17f-vi. _release_rotate_lock refuses mismatched token and symlinked owner file
WD_OWN_LOCK="$TMPDIR_ROOT/wd_own.log.rotate.lock"
mkdir -p "$WD_OWN_LOCK"
printf '%s 100 foreign_wd_tok\n' "$$" > "$WD_OWN_LOCK/owner"
_release_rotate_lock "$WD_OWN_LOCK" "$$" "my_old_wd_tok"
if [ -d "$WD_OWN_LOCK" ] && grep -q "foreign_wd_tok" "$WD_OWN_LOCK/owner"; then
  PASS=$((PASS + 1))
  printf 'PASS: deck_watchdog _release_rotate_lock leaves foreign lock intact on token mismatch\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: deck_watchdog _release_rotate_lock deleted foreign lock on token mismatch\n' >&2
fi
rm -f "$WD_OWN_LOCK/owner"
WD_DECOY_OWNER="$TMPDIR_ROOT/wd_decoy_owner"
printf '%s 100 my_old_wd_tok\n' "$$" > "$WD_DECOY_OWNER"
ln -s "$WD_DECOY_OWNER" "$WD_OWN_LOCK/owner"
_release_rotate_lock "$WD_OWN_LOCK" "$$" "my_old_wd_tok"
if [ -d "$WD_OWN_LOCK" ] && [ -f "$WD_DECOY_OWNER" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: deck_watchdog _release_rotate_lock refuses symlinked owner file\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: deck_watchdog _release_rotate_lock deleted lock or decoy through symlinked owner\n' >&2
fi
rm -rf "$WD_OWN_LOCK" "$WD_DECOY_OWNER"

# 18. Direct unit tests for boot/lib-trust.sh and deck/deck_watchdog.sh mode matrix
# shellcheck source=../boot/lib-trust.sh
. "$REPO_ROOT/boot/lib-trust.sh"

for _m in 755 750 700 644 640 600 0755 0750 0700 0644 0640 0600 2750 2755 000 0; do
  if mode_has_group_or_world_write "$_m"; then
    FAIL=$((FAIL + 1))
    printf 'FAIL: mode_has_group_or_world_write wrongly flagged safe mode %s as unsafe\n' "$_m" >&2
  else
    PASS=$((PASS + 1))
    printf 'PASS: mode_has_group_or_world_write accepts safe mode %s\n' "$_m"
  fi
done

for _m in 777 776 775 770 720 664 602 020 002 20 2 0777 0776 0775 0770 0720 0664 0602 0020 0002 2770 2752 "" "0888" "rwxr-xr-x" "755a"; do
  if mode_has_group_or_world_write "$_m"; then
    PASS=$((PASS + 1))
    printf 'PASS: mode_has_group_or_world_write rejects unsafe/invalid mode "%s"\n' "$_m"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: mode_has_group_or_world_write wrongly accepted unsafe/invalid mode "%s"\n' "$_m" >&2
  fi
done

assert_pass "uid_in_list matches single UID 0" uid_in_list "0" "0"
assert_pass "uid_in_list matches UID 1000 in multi-UID allowlist" uid_in_list "1000" "0 1000"
assert_fail "uid_in_list rejects UID 2000 not in allowlist" uid_in_list "2000" "0 1000"
assert_fail "uid_in_list fails closed on empty allowlist" uid_in_list "0" ""
assert_fail "uid_in_list fails closed on non-numeric allowlist" uid_in_list "0" "0 root"
assert_fail "uid_in_list fails closed on non-numeric UID" uid_in_list "root" "0"

# Mode-matrix test for deck/deck_watchdog.sh (verifies 0022 arithmetic removal)
DECK_WATCHDOG_LIB_ONLY=1
# shellcheck source=../deck/deck_watchdog.sh
. "$REPO_ROOT/deck/deck_watchdog.sh"

PATH="$MODE_MOCK_BIN:$ORIG_PATH"
hash -r 2>/dev/null || true
MOCK_STAT_UID="0"
MOCK_STAT_DEFAULT_MODE="0700"
export MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE

for _m in 755 750 700 644 640 600 0755 0750 0700 0644 0640 0600 2755; do
  MOCK_STAT_MODE="$_m"
  export MOCK_STAT_MODE
  MOCK_STAT_TARGET="$MODE_TEST_DIR"
  export MOCK_STAT_TARGET
  assert_pass "deck_watchdog.sh verify_trusted_dir accepts safe mode $_m" \
    verify_trusted_dir "$MODE_TEST_DIR" 0
  MOCK_STAT_TARGET="$MODE_TEST_SCRIPT"
  export MOCK_STAT_TARGET
  assert_pass "deck_watchdog.sh verify_trusted_script accepts safe mode $_m" \
    verify_trusted_script "$MODE_TEST_SCRIPT" 0
  MOCK_STAT_TARGET="$MODE_TEST_LOG"
  export MOCK_STAT_TARGET
  assert_pass "deck_watchdog.sh verify_trusted_log accepts safe mode $_m" \
    verify_trusted_log "$MODE_TEST_LOG" 0
done

for _m in 777 0777 0770 0720 0664 0602 0020 0002; do
  MOCK_STAT_MODE="$_m"
  export MOCK_STAT_MODE
  MOCK_STAT_TARGET="$MODE_TEST_DIR"
  export MOCK_STAT_TARGET
  assert_fail "deck_watchdog.sh verify_trusted_dir rejects unsafe mode $_m" \
    verify_trusted_dir "$MODE_TEST_DIR" 0
  MOCK_STAT_TARGET="$MODE_TEST_SCRIPT"
  export MOCK_STAT_TARGET
  assert_fail "deck_watchdog.sh verify_trusted_script rejects unsafe mode $_m" \
    verify_trusted_script "$MODE_TEST_SCRIPT" 0
  MOCK_STAT_TARGET="$MODE_TEST_LOG"
  export MOCK_STAT_TARGET
  assert_fail "deck_watchdog.sh verify_trusted_log rejects unsafe mode $_m" \
    verify_trusted_log "$MODE_TEST_LOG" 0
done

unset MOCK_STAT_UID MOCK_STAT_DEFAULT_MODE MOCK_STAT_MODE MOCK_STAT_TARGET
PATH="$ORIG_PATH"
hash -r 2>/dev/null || true

# 19. Fail-closed runtime tests when TRUST_LIB is missing or untrusted across all 6 scripts
TL_FAIL_DIR="$TMPDIR_ROOT/trust_lib_fail_closed"
mkdir -p "$TL_FAIL_DIR/safe_dir" "$TL_FAIL_DIR/world_dir"
chmod 700 "$TL_FAIL_DIR/safe_dir"
chmod 777 "$TL_FAIL_DIR/world_dir"

TL_PWN_MARKER="$TL_FAIL_DIR/pwned_marker"
cat > "$TL_FAIL_DIR/safe_dir/evil_world_lib.sh" <<EOF
printf 'pwned\n' > "$TL_PWN_MARKER"
EOF
chmod 777 "$TL_FAIL_DIR/safe_dir/evil_world_lib.sh"

cat > "$TL_FAIL_DIR/safe_dir/evil_target_lib.sh" <<EOF
printf 'pwned\n' > "$TL_PWN_MARKER"
EOF
chmod 600 "$TL_FAIL_DIR/safe_dir/evil_target_lib.sh"
ln -s "$TL_FAIL_DIR/safe_dir/evil_target_lib.sh" "$TL_FAIL_DIR/safe_dir/sym_lib.sh"

cat > "$TL_FAIL_DIR/world_dir/lib-trust.sh" <<EOF
printf 'pwned\n' > "$TL_PWN_MARKER"
EOF
chmod 600 "$TL_FAIL_DIR/world_dir/lib-trust.sh"

for _fc_spec in \
  "boot/99-deck.sh:DECK_BOOT_LIB_ONLY" \
  "boot/10-a506-zap-pil.sh:LIB_ONLY" \
  "boot/bcb_hygiene.sh:BCB_HYGIENE_LIB_ONLY" \
  "boot/restore-adb-keys.sh:ADB_KEYS_RESTORE_LIB_ONLY" \
  "deck/deck_watchdog.sh:DECK_WATCHDOG_LIB_ONLY" \
  "deck/lab/wifi_motion_lab_ctl.sh:DECK_LAB_CTL_LIB_ONLY"
do
  _fc_rel="${_fc_spec%%:*}"
  _fc_var="${_fc_spec#*:}"
  _fc_path="$REPO_ROOT/$_fc_rel"

  assert_fail "$_fc_rel fails closed when TRUST_LIB is missing" \
    env TRUST_LIB="$TL_FAIL_DIR/safe_dir/nonexistent-lib-trust.sh" "$_fc_var=1" \
    sh -c '. "$1"' _ "$_fc_path" >/dev/null 2>&1

  assert_fail "$_fc_rel fails closed when TRUST_LIB is relative path" \
    env TRUST_LIB="boot/lib-trust.sh" "$_fc_var=1" \
    sh -c '. "$1"' _ "$_fc_path" >/dev/null 2>&1

  assert_fail "$_fc_rel fails closed when TRUST_LIB is world-writable (0777)" \
    env TRUST_LIB="$TL_FAIL_DIR/safe_dir/evil_world_lib.sh" "$_fc_var=1" \
    sh -c '. "$1"' _ "$_fc_path" >/dev/null 2>&1

  assert_fail "$_fc_rel fails closed when TRUST_LIB is a symlink" \
    env TRUST_LIB="$TL_FAIL_DIR/safe_dir/sym_lib.sh" "$_fc_var=1" \
    sh -c '. "$1"' _ "$_fc_path" >/dev/null 2>&1

  assert_fail "$_fc_rel fails closed when TRUST_LIB parent dir is world-writable (0777)" \
    env TRUST_LIB="$TL_FAIL_DIR/world_dir/lib-trust.sh" "$_fc_var=1" \
    sh -c '. "$1"' _ "$_fc_path" >/dev/null 2>&1

  assert_fail "$_fc_rel fails closed when TRUST_LIB UID mismatches TRUST_LIB_EXPECTED_UID" \
    env TRUST_LIB="$REPO_ROOT/boot/lib-trust.sh" TRUST_LIB_EXPECTED_UID="$((CURRENT_UID + 1))" "$_fc_var=1" \
    sh -c '. "$1"' _ "$_fc_path" >/dev/null 2>&1
done

if [ ! -e "$TL_PWN_MARKER" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: untrusted TRUST_LIB refusal tests executed 0 payload commands\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: untrusted TRUST_LIB payload was executed!\n' >&2
fi

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
