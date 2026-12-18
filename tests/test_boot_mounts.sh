#!/bin/sh
# POSIX shell unit tests for boot/99-deck.sh and boot/stage2-service.sh
# mount verification helpers and fail-closed chroot gates.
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

CURRENT_UID=$(id -u)
ORIG_PATH="$PATH"
REAL_STAT=$(command -v stat)

pass() {
  PASS=$((PASS + 1))
  printf 'PASS: %s\n' "$1"
}

fail() {
  FAIL=$((FAIL + 1))
  printf 'FAIL: %s (%s)\n' "$1" "$2" >&2
}

assert_pass() {
  _ap_name="$1"
  shift
  if "$@"; then
    pass "$_ap_name"
  else
    fail "$_ap_name" "expected pass, got failure: MOUNT_ERR=${MOUNT_ERR:-<none>} TRUST_ERR=${TRUST_ERR:-<none>}"
  fi
}

assert_fail() {
  _af_name="$1"
  shift
  if "$@"; then
    fail "$_af_name" "expected failure, but passed"
  else
    pass "$_af_name"
  fi
}

assert_contains() {
  _ac_name="$1"
  _ac_haystack="$2"
  _ac_needle="$3"
  case "$_ac_haystack" in
    *"$_ac_needle"*) pass "$_ac_name" ;;
    *) fail "$_ac_name" "expected '$_ac_needle' in '$_ac_haystack'" ;;
  esac
}

assert_file_contains() {
  _afc_name="$1"
  _afc_file="$2"
  _afc_needle="$3"
  if [ -f "$_afc_file" ] && grep -F -- "$_afc_needle" "$_afc_file" >/dev/null 2>&1; then
    pass "$_afc_name"
  else
    fail "$_afc_name" "expected '$_afc_needle' in $_afc_file"
  fi
}

assert_file_empty_or_absent() {
  _afe_name="$1"
  _afe_file="$2"
  if [ ! -s "$_afe_file" ]; then
    pass "$_afe_name"
  else
    fail "$_afe_name" "expected $_afe_file to be empty, got: $(cat "$_afe_file")"
  fi
}

assert_line_count() {
  _alc_name="$1"
  _alc_file="$2"
  _alc_expected="$3"
  _alc_actual=0
  if [ -f "$_alc_file" ]; then
    _alc_actual=$(wc -l < "$_alc_file" | tr -d ' ')
  fi
  if [ "$_alc_actual" -eq "$_alc_expected" ]; then
    pass "$_alc_name"
  else
    fail "$_alc_name" "expected $_alc_expected lines in $_alc_file, got $_alc_actual"
  fi
}

# Create a mock bin directory with a root-uid stat wrapper (preserving real mode!)
# plus configurable mocks for mount, chroot, pgrep, pkill, netstat, setsid, am.
setup_mock_bin() {
  _smb_dir="$1"
  mkdir -p "$_smb_dir"

  # stat wrapper: reports uid 0 while delegating mode checks to real stat
  cat > "$_smb_dir/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  if "$REAL_STAT" -c '%u' "\$3" >/dev/null 2>&1; then
    printf '0\n'
    exit 0
  fi
  exit 1
fi
exec "$REAL_STAT" "\$@"
EOF
  chmod 755 "$_smb_dir/stat"

  # Configurable mock mount
  cat > "$_smb_dir/mount" <<'EOF'
#!/bin/sh
[ -n "${MOCK_MOUNT_LOG:-}" ] && printf '%s\n' "$*" >> "$MOCK_MOUNT_LOG"
_target=""
for _arg in "$@"; do
  _target="$_arg"
done
if [ -n "${MOCK_MOUNT_FAIL_COUNT_FILE:-}" ] && [ -f "$MOCK_MOUNT_FAIL_COUNT_FILE" ]; then
  _rem=$(cat "$MOCK_MOUNT_FAIL_COUNT_FILE")
  if [ "$_rem" -gt 0 ]; then
    printf '%s\n' "$((_rem - 1))" > "$MOCK_MOUNT_FAIL_COUNT_FILE"
    printf 'mock mount transient failure on %s\n' "$_target" >&2
    exit 32
  fi
fi
if [ -n "${MOCK_MOUNT_FAIL_TARGET:-}" ] && [ "$_target" = "$MOCK_MOUNT_FAIL_TARGET" ]; then
  printf '%s\n' "${MOCK_MOUNT_FAIL_MSG:-mount failed: permission denied}" >&2
  exit "${MOCK_MOUNT_FAIL_RC:-32}"
fi
if [ "${MOCK_MOUNT_NOOP:-0}" = "1" ]; then
  exit 0
fi
if [ -n "${PROC_MOUNTS:-}" ]; then
  printf 'mockdev %s mockfs rw 0 0\n' "$_target" >> "$PROC_MOUNTS"
fi
exit 0
EOF
  chmod 755 "$_smb_dir/mount"

  # Mock chroot that logs every invocation
  cat > "$_smb_dir/chroot" <<'EOF'
#!/bin/sh
[ -n "${MOCK_CHROOT_LOG:-}" ] && printf '%s\n' "$*" >> "$MOCK_CHROOT_LOG"
exit 0
EOF
  chmod 755 "$_smb_dir/chroot"

  # Mock pgrep: returns 1 (not running) so daemons are attempted
  cat > "$_smb_dir/pgrep" <<'EOF'
#!/bin/sh
exit 1
EOF
  chmod 755 "$_smb_dir/pgrep"

  # Mock pkill: no-op
  cat > "$_smb_dir/pkill" <<'EOF'
#!/bin/sh
exit 0
EOF
  chmod 755 "$_smb_dir/pkill"

  # Mock netstat: reports :8400 listening (and not :9999)
  cat > "$_smb_dir/netstat" <<'EOF'
#!/bin/sh
printf 'tcp 0 0 127.0.0.1:8400 0.0.0.0:* LISTEN\n'
exit 0
EOF
  chmod 755 "$_smb_dir/netstat"

  # Mock setsid: execute directly so background chroot invocations are recorded quickly
  cat > "$_smb_dir/setsid" <<'EOF'
#!/bin/sh
"$@"
EOF
  chmod 755 "$_smb_dir/setsid"

  # Mock am: no-op
  cat > "$_smb_dir/am" <<'EOF'
#!/bin/sh
exit 0
EOF
  chmod 755 "$_smb_dir/am"
}

setup_fake_chroot() {
  _sfc_dir="$1"
  rm -rf "$_sfc_dir"
  mkdir -p "$_sfc_dir/root/deck/logs" \
           "$_sfc_dir/proc" \
           "$_sfc_dir/dev/pts" \
           "$_sfc_dir/data/misc/wifi/sockets"
  chmod 755 "$_sfc_dir" "$_sfc_dir/root" "$_sfc_dir/proc" "$_sfc_dir/dev" \
            "$_sfc_dir/dev/pts" "$_sfc_dir/data" "$_sfc_dir/data/misc" \
            "$_sfc_dir/data/misc/wifi" "$_sfc_dir/data/misc/wifi/sockets"
  chmod 700 "$_sfc_dir/root/deck" "$_sfc_dir/root/deck/logs"
  printf '#!/bin/sh\necho watchdog\n' > "$_sfc_dir/root/deck/deck_watchdog.sh"
  chmod 700 "$_sfc_dir/root/deck/deck_watchdog.sh"
}

write_full_mounts() {
  _wfm_ch="$1"
  _wfm_file="$2"
  cat > "$_wfm_file" <<EOF
proc $_wfm_ch/proc proc rw,relatime 0 0
tmpfs $_wfm_ch/dev tmpfs rw,nosuid 0 0
devpts $_wfm_ch/dev/pts devpts rw,nosuid 0 0
/dev/block/dm-0 $_wfm_ch/data/misc/wifi/sockets ext4 rw 0 0
EOF
}

# ============================================================================
# 1. Exact /proc/mounts matcher tests (boot/99-deck.sh)
# ============================================================================
DECK_BOOT_LIB_ONLY=1
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"

MOUNTS_FIX="$TMPDIR_ROOT/mounts_fixture"
cat > "$MOUNTS_FIX" <<'EOF'
/dev/block/dm-0 /mnt/backup/data/local/linux/data/misc/wifi/sockets ext4 rw 0 0
/dev/block/dm-0 /data/local/linux/data/misc/wifi/sockets_extra ext4 rw 0 0
devpts /data/local/linux/dev/pts devpts rw 0 0
proc /data/local/linux/proc proc rw 0 0
EOF

assert_pass "is_mounted matches exact /proc mount point" \
  is_mounted "/data/local/linux/proc" "$MOUNTS_FIX"

assert_pass "is_mounted normalizes trailing slash" \
  is_mounted "/data/local/linux/proc/" "$MOUNTS_FIX"

assert_fail "is_mounted rejects prefix substring collision for wifi sockets" \
  is_mounted "/data/local/linux/data/misc/wifi/sockets" "$MOUNTS_FIX"

assert_fail "is_mounted rejects child mount /dev/pts when checking /dev" \
  is_mounted "/data/local/linux/dev" "$MOUNTS_FIX"

assert_fail "is_mounted fails closed when mounts file is missing" \
  is_mounted "/data/local/linux/proc" "$TMPDIR_ROOT/no_such_mounts"

# ============================================================================
# 2. prep() tests with mocked mount & fixture /proc/mounts
# ============================================================================
MOCK_BIN="$TMPDIR_ROOT/mock_bin"
setup_mock_bin "$MOCK_BIN"
PATH="$MOCK_BIN:$ORIG_PATH"

FAKE_CH="$TMPDIR_ROOT/chroot_prep"
setup_fake_chroot "$FAKE_CH"
CH="$FAKE_CH"
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
PROC_MOUNTS="$TMPDIR_ROOT/prep_mounts"
: > "$PROC_MOUNTS"
MOCK_MOUNT_LOG="$TMPDIR_ROOT/prep_mount.log"
: > "$MOCK_MOUNT_LOG"
export PROC_MOUNTS MOCK_MOUNT_LOG

# 2a. Happy path: prep mounts all 4 targets
assert_pass "prep() mounts all four required targets on cold boot" prep 0
assert_line_count "prep() invoked mount exactly 4 times" "$MOCK_MOUNT_LOG" 4
assert_pass "prep() leaves all four mounts verified" verify_chroot_mounts "$CH" 0

# 2b. Idempotency: second prep() does not call mount again
: > "$MOCK_MOUNT_LOG"
assert_pass "prep() is idempotent when all four mounts exist" prep 0
assert_file_empty_or_absent "idempotent prep() invokes mount 0 times" "$MOCK_MOUNT_LOG"

# 2c. Failing mount captures target path, exit code, and stderr
: > "$PROC_MOUNTS"
: > "$MOCK_MOUNT_LOG"
MOCK_MOUNT_FAIL_TARGET="$CH/data/misc/wifi/sockets"
MOCK_MOUNT_FAIL_RC=32
MOCK_MOUNT_FAIL_MSG="mount: bind source missing"
export MOCK_MOUNT_FAIL_TARGET MOCK_MOUNT_FAIL_RC MOCK_MOUNT_FAIL_MSG
assert_fail "prep() returns non-zero when wifi sockets mount fails" prep 0
assert_contains "MOUNT_ERR includes failing target path" "$MOUNT_ERR" "$CH/data/misc/wifi/sockets"
assert_contains "MOUNT_ERR includes exit code" "$MOUNT_ERR" "rc=32"
assert_contains "MOUNT_ERR includes captured stderr" "$MOUNT_ERR" "mount: bind source missing"
unset MOCK_MOUNT_FAIL_TARGET MOCK_MOUNT_FAIL_RC MOCK_MOUNT_FAIL_MSG

# 2d. Silent no-op mount (exit 0 without updating /proc/mounts) fails closed
: > "$PROC_MOUNTS"
MOCK_MOUNT_NOOP=1
export MOCK_MOUNT_NOOP
assert_fail "prep() fails closed when mount exits 0 without updating /proc/mounts" prep 0
assert_contains "MOUNT_ERR notes target missing from /proc/mounts" "$MOUNT_ERR" "not listed"
unset MOCK_MOUNT_NOOP

# 2e. Substring collision in /proc/mounts does not satisfy wifi sockets check
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
/dev/block/dm-0 /mnt/other/$CH/data/misc/wifi/sockets ext4 rw 0 0
EOF
MOCK_MOUNT_FAIL_TARGET="$CH/data/misc/wifi/sockets"
MOCK_MOUNT_FAIL_RC=1
MOCK_MOUNT_FAIL_MSG="bind refused"
export MOCK_MOUNT_FAIL_TARGET MOCK_MOUNT_FAIL_RC MOCK_MOUNT_FAIL_MSG
assert_fail "prep() does not accept substring /proc/mounts collision" prep 0
assert_contains "substring collision triggers real mount attempt and captures error" "$MOUNT_ERR" "bind refused"
unset MOCK_MOUNT_FAIL_TARGET MOCK_MOUNT_FAIL_RC MOCK_MOUNT_FAIL_MSG

# 2f. Symlinked wifi sockets target is rejected before mount
setup_fake_chroot "$FAKE_CH"
rm -rf "$FAKE_CH/data/misc/wifi/sockets"
EVIL_DIR="$TMPDIR_ROOT/evil_sockets"
mkdir -p "$EVIL_DIR"
chmod 755 "$EVIL_DIR"
ln -s "$EVIL_DIR" "$FAKE_CH/data/misc/wifi/sockets"
cat > "$PROC_MOUNTS" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
EOF
: > "$MOCK_MOUNT_LOG"
assert_fail "prep() rejects symlinked wifi sockets mount target" prep 0
assert_contains "symlink rejection mentions symlink" "$MOUNT_ERR" "symlink"
assert_file_empty_or_absent "prep() does not call mount on symlinked target" "$MOCK_MOUNT_LOG"

# 2g. Unsafe mode (0777) on wifi sockets target is rejected before mount
setup_fake_chroot "$FAKE_CH"
chmod 777 "$FAKE_CH/data/misc/wifi/sockets"
: > "$MOCK_MOUNT_LOG"
assert_fail "prep() rejects world-writable wifi sockets mount target" prep 0
assert_contains "unsafe mode rejection mentions unsafe mode" "$MOUNT_ERR" "unsafe mode"
assert_file_empty_or_absent "prep() does not call mount on world-writable target" "$MOCK_MOUNT_LOG"

# 2h. Symlinked intermediate directory rejects mkdir -p / mount
setup_fake_chroot "$FAKE_CH"
rm -rf "$FAKE_CH/data/misc/wifi"
ln -s "$EVIL_DIR" "$FAKE_CH/data/misc/wifi"
: > "$MOCK_MOUNT_LOG"
assert_fail "prep() rejects symlinked intermediate parent directory" prep 0
assert_contains "symlinked parent rejection mentions symlink" "$MOUNT_ERR" "symlink"
assert_file_empty_or_absent "prep() does not call mount through symlinked parent" "$MOCK_MOUNT_LOG"

# 2i. Failing mkdir captures stderr
setup_fake_chroot "$FAKE_CH"
rm -rf "$FAKE_CH/data/misc/wifi/sockets"
chmod 555 "$FAKE_CH/data/misc/wifi"
: > "$MOCK_MOUNT_LOG"
assert_fail "prep() fails when mkdir -p cannot create mount target" prep 0
assert_contains "MOUNT_ERR captures mkdir failure" "$MOUNT_ERR" "mkdir -p"
chmod 755 "$FAKE_CH/data/misc/wifi"

# ============================================================================
# 3. main_loop() transient mount failure & recovery test (boot/99-deck.sh)
# ============================================================================
LOOP_CH="$TMPDIR_ROOT/chroot_loop"
setup_fake_chroot "$LOOP_CH"
LOOP_MOUNTS="$TMPDIR_ROOT/loop_mounts"
: > "$LOOP_MOUNTS"
LOOP_CHROOT_LOG="$TMPDIR_ROOT/loop_chroot.log"
: > "$LOOP_CHROOT_LOG"
FAIL_COUNT_FILE="$TMPDIR_ROOT/fail_count"
# Fail twice: once on initial prep() before loop, once on loop pass 1.
# Pass 2 should succeed and invoke chroot for deck_watchdog.sh and sshd.
printf '2\n' > "$FAIL_COUNT_FILE"

(
  CH="$LOOP_CH"
  PROC_MOUNTS="$LOOP_MOUNTS"
  DECK_LOOP_SLEEP=0
  DECK_MAX_LOOPS=2
  MOCK_CHROOT_LOG="$LOOP_CHROOT_LOG"
  MOCK_MOUNT_FAIL_COUNT_FILE="$FAIL_COUNT_FILE"
  DECK_BOOT_LIB_ONLY=0
  export CH PROC_MOUNTS DECK_LOOP_SLEEP DECK_MAX_LOOPS MOCK_CHROOT_LOG MOCK_MOUNT_FAIL_COUNT_FILE DECK_BOOT_LIB_ONLY
  sh "$REPO_ROOT/boot/99-deck.sh"
) >/dev/null 2>&1

assert_file_contains "main_loop logs REFUSED prep on initial mount failure" \
  "$LOOP_CH/root/deck/logs/deck.log" "REFUSED prep:"
assert_file_contains "main_loop logs REFUSED chroot on pass 1 mount failure" \
  "$LOOP_CH/root/deck/logs/deck.log" "REFUSED chroot:"
assert_file_contains "main_loop logs captured mount stderr" \
  "$LOOP_CH/root/deck/logs/deck.log" "mock mount transient failure"
assert_file_contains "main_loop recovers on pass 2 and launches deck_watchdog.sh" \
  "$LOOP_CHROOT_LOG" "deck_watchdog.sh"
assert_file_contains "main_loop recovers on pass 2 and launches sshd" \
  "$LOOP_CHROOT_LOG" "/usr/sbin/sshd -p 2222"

# Verify that when mount stays failing on every pass, chroot is NEVER called
LOOP_CH2="$TMPDIR_ROOT/chroot_loop_fail"
setup_fake_chroot "$LOOP_CH2"
LOOP_MOUNTS2="$TMPDIR_ROOT/loop_mounts2"
: > "$LOOP_MOUNTS2"
LOOP_CHROOT_LOG2="$TMPDIR_ROOT/loop_chroot2.log"
: > "$LOOP_CHROOT_LOG2"
(
  CH="$LOOP_CH2"
  PROC_MOUNTS="$LOOP_MOUNTS2"
  DECK_LOOP_SLEEP=0
  DECK_MAX_LOOPS=2
  MOCK_CHROOT_LOG="$LOOP_CHROOT_LOG2"
  MOCK_MOUNT_FAIL_TARGET="$LOOP_CH2/proc"
  MOCK_MOUNT_FAIL_MSG="proc mount broken"
  DECK_BOOT_LIB_ONLY=0
  export CH PROC_MOUNTS DECK_LOOP_SLEEP DECK_MAX_LOOPS MOCK_CHROOT_LOG MOCK_MOUNT_FAIL_TARGET MOCK_MOUNT_FAIL_MSG DECK_BOOT_LIB_ONLY
  sh "$REPO_ROOT/boot/99-deck.sh"
) >/dev/null 2>&1
assert_file_empty_or_absent "main_loop never calls chroot while prep fails" "$LOOP_CHROOT_LOG2"

# ============================================================================
# 4. boot/stage2-service.sh tests (with 99-deck.sh library AND inline fallback)
# ============================================================================
run_stage2_suite() {
  _mode_label="$1"
  _lib_path="$2"

  # 4a. Healthy chroot + all 4 mounts -> launches all 7 chroot commands
  _s_ch="$TMPDIR_ROOT/s2_ok_${_mode_label}"
  setup_fake_chroot "$_s_ch"
  _s_mounts="$TMPDIR_ROOT/s2_mounts_ok_${_mode_label}"
  write_full_mounts "$_s_ch" "$_s_mounts"
  _s_log="$TMPDIR_ROOT/s2_log_ok_${_mode_label}"
  _s_deck_log="$TMPDIR_ROOT/s2_deck_log_ok_${_mode_label}"
  _s_chroot="$TMPDIR_ROOT/s2_chroot_ok_${_mode_label}"
  : > "$_s_chroot"

  if CH="$_s_ch" PROC_MOUNTS="$_s_mounts" STAGE2_LOG="$_s_log" STAGE2_DECK_LOG="$_s_deck_log" DECK_BOOT_LIB="$_lib_path" \
     STAGE2_WAIT_MAX=1 STAGE2_WAIT_SLEEP=0 MOCK_CHROOT_LOG="$_s_chroot" \
     sh "$REPO_ROOT/boot/stage2-service.sh"; then
    pass "stage2 ($_mode_label): exits 0 when trust and all four mounts are healthy"
  else
    fail "stage2 ($_mode_label): exits 0 when trust and all four mounts are healthy" "non-zero exit; log: $(cat "$_s_log")"
  fi
  # Give brief moment for backgrounded subshells if any
  sleep 1
  assert_line_count "stage2 ($_mode_label): invokes all 7 chroot commands when healthy" "$_s_chroot" 7

  # 4a-sub. Substring collision in /proc/mounts does not satisfy wifi sockets check
  _sub_ch="$TMPDIR_ROOT/s2_sub_${_mode_label}"
  setup_fake_chroot "$_sub_ch"
  _sub_mounts="$TMPDIR_ROOT/s2_mounts_sub_${_mode_label}"
  cat > "$_sub_mounts" <<EOF
proc $_sub_ch/proc proc rw,relatime 0 0
tmpfs $_sub_ch/dev tmpfs rw,nosuid 0 0
devpts $_sub_ch/dev/pts devpts rw,nosuid 0 0
/dev/block/dm-0 /mnt/other/$_sub_ch/data/misc/wifi/sockets ext4 rw 0 0
EOF
  _sub_log="$TMPDIR_ROOT/s2_log_sub_${_mode_label}"
  _sub_chroot="$TMPDIR_ROOT/s2_chroot_sub_${_mode_label}"
  : > "$_sub_chroot"

  if CH="$_sub_ch" PROC_MOUNTS="$_sub_mounts" STAGE2_LOG="$_sub_log" STAGE2_DECK_LOG="$_s_deck_log" DECK_BOOT_LIB="$_lib_path" \
     STAGE2_WAIT_MAX=1 STAGE2_WAIT_SLEEP=0 MOCK_CHROOT_LOG="$_sub_chroot" \
     MOCK_MOUNT_FAIL_TARGET="$_sub_ch/data/misc/wifi/sockets" MOCK_MOUNT_FAIL_MSG="bind refused" \
     sh "$REPO_ROOT/boot/stage2-service.sh"; then
    fail "stage2 ($_mode_label): rejects substring collision for wifi sockets" "unexpected exit 0"
  else
    pass "stage2 ($_mode_label): rejects substring collision for wifi sockets"
  fi
  assert_file_empty_or_absent "stage2 ($_mode_label): 0 chroot calls on substring collision" "$_sub_chroot"

  # 4b. Missing each of the four mounts refuses all 7 chroot commands
  for _missing in proc dev dev/pts data/misc/wifi/sockets; do
    _tag=$(printf '%s' "$_missing" | tr '/' '_')
    _m_ch="$TMPDIR_ROOT/s2_miss_${_mode_label}_${_tag}"
    setup_fake_chroot "$_m_ch"
    _m_mounts="$TMPDIR_ROOT/s2_mounts_miss_${_mode_label}_${_tag}"
    write_full_mounts "$_m_ch" "$_m_mounts"
    # Remove the specific mount line
    grep -v " $_m_ch/$_missing " "$_m_mounts" > "${_m_mounts}.tmp"
    mv "${_m_mounts}.tmp" "$_m_mounts"
    _m_log="$TMPDIR_ROOT/s2_log_miss_${_mode_label}_${_tag}"
    _m_chroot="$TMPDIR_ROOT/s2_chroot_miss_${_mode_label}_${_tag}"
    : > "$_m_chroot"

    if CH="$_m_ch" PROC_MOUNTS="$_m_mounts" STAGE2_LOG="$_m_log" DECK_BOOT_LIB="$_lib_path" \
       STAGE2_WAIT_MAX=1 STAGE2_WAIT_SLEEP=0 MOCK_CHROOT_LOG="$_m_chroot" \
       MOCK_MOUNT_FAIL_TARGET="$_m_ch/data/misc/wifi/sockets" MOCK_MOUNT_FAIL_MSG="bind failed" \
       sh "$REPO_ROOT/boot/stage2-service.sh"; then
      fail "stage2 ($_mode_label): refuses chroot when $_missing is unmounted" "unexpected exit 0"
    else
      pass "stage2 ($_mode_label): exits non-zero when $_missing is unmounted"
    fi
    assert_file_empty_or_absent "stage2 ($_mode_label): 0 chroot calls when $_missing is unmounted" "$_m_chroot"
    assert_file_contains "stage2 ($_mode_label): logs refusal when $_missing is unmounted" "$_m_log" "REFUSED chroot launches"
  done

  # 4c. Symlinked wifi sockets target refuses mount and all 7 chroot calls
  _sym_ch="$TMPDIR_ROOT/s2_sym_${_mode_label}"
  setup_fake_chroot "$_sym_ch"
  rm -rf "$_sym_ch/data/misc/wifi/sockets"
  ln -s "$EVIL_DIR" "$_sym_ch/data/misc/wifi/sockets"
  _sym_mounts="$TMPDIR_ROOT/s2_mounts_sym_${_mode_label}"
  write_full_mounts "$_sym_ch" "$_sym_mounts"
  _sym_log="$TMPDIR_ROOT/s2_log_sym_${_mode_label}"
  _sym_chroot="$TMPDIR_ROOT/s2_chroot_sym_${_mode_label}"
  _sym_mount_log="$TMPDIR_ROOT/s2_mount_sym_${_mode_label}"
  : > "$_sym_chroot"
  : > "$_sym_mount_log"

  if CH="$_sym_ch" PROC_MOUNTS="$_sym_mounts" STAGE2_LOG="$_sym_log" DECK_BOOT_LIB="$_lib_path" \
     STAGE2_WAIT_MAX=1 STAGE2_WAIT_SLEEP=0 MOCK_CHROOT_LOG="$_sym_chroot" MOCK_MOUNT_LOG="$_sym_mount_log" \
     sh "$REPO_ROOT/boot/stage2-service.sh"; then
    fail "stage2 ($_mode_label): rejects symlinked wifi sockets" "unexpected exit 0"
  else
    pass "stage2 ($_mode_label): rejects symlinked wifi sockets"
  fi
  assert_file_empty_or_absent "stage2 ($_mode_label): does not call mount on symlinked wifi sockets" "$_sym_mount_log"
  assert_file_empty_or_absent "stage2 ($_mode_label): does not call chroot on symlinked wifi sockets" "$_sym_chroot"
  assert_file_contains "stage2 ($_mode_label): logs symlink trust error" "$_sym_log" "symlink"

  # 4d. Unsafe directory mode (0777) on wifi sockets refuses mount and chroot
  _ww_ch="$TMPDIR_ROOT/s2_ww_${_mode_label}"
  setup_fake_chroot "$_ww_ch"
  chmod 777 "$_ww_ch/data/misc/wifi/sockets"
  _ww_mounts="$TMPDIR_ROOT/s2_mounts_ww_${_mode_label}"
  write_full_mounts "$_ww_ch" "$_ww_mounts"
  _ww_log="$TMPDIR_ROOT/s2_log_ww_${_mode_label}"
  _ww_chroot="$TMPDIR_ROOT/s2_chroot_ww_${_mode_label}"
  _ww_mount_log="$TMPDIR_ROOT/s2_mount_ww_${_mode_label}"
  : > "$_ww_chroot"
  : > "$_ww_mount_log"

  if CH="$_ww_ch" PROC_MOUNTS="$_ww_mounts" STAGE2_LOG="$_ww_log" DECK_BOOT_LIB="$_lib_path" \
     STAGE2_WAIT_MAX=1 STAGE2_WAIT_SLEEP=0 MOCK_CHROOT_LOG="$_ww_chroot" MOCK_MOUNT_LOG="$_ww_mount_log" \
     sh "$REPO_ROOT/boot/stage2-service.sh"; then
    fail "stage2 ($_mode_label): rejects world-writable wifi sockets" "unexpected exit 0"
  else
    pass "stage2 ($_mode_label): rejects world-writable wifi sockets"
  fi
  assert_file_empty_or_absent "stage2 ($_mode_label): does not call mount on world-writable wifi sockets" "$_ww_mount_log"
  assert_file_empty_or_absent "stage2 ($_mode_label): does not call chroot on world-writable wifi sockets" "$_ww_chroot"
  assert_file_contains "stage2 ($_mode_label): logs unsafe mode trust error" "$_ww_log" "unsafe mode"
}

run_stage2_suite "sourced" "$REPO_ROOT/boot/99-deck.sh"
run_stage2_suite "fallback" "$TMPDIR_ROOT/nonexistent_99_deck.sh"

PATH="$ORIG_PATH"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
