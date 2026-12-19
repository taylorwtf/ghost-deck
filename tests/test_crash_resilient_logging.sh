#!/bin/sh
# POSIX shell tests for crash-resilient boot & watchdog logging:
# - boot/99-deck.sh pstore harvesting, /dev/kmsg mirroring, copy-truncate rotation
# - deck/deck_watchdog.sh copy-truncate rotation and /dev/kmsg fallback
# - boot/stage2-service.sh edge-core mkdir, stage2-boot.log rotation, kmsg, unified deck.log
# - zero active /data/local/deck.log references across repo targets
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/crash_logging_test.XXXXXX") || {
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
  printf 'FAIL: %s\n' "$1" >&2
}

assert_eq() {
  _name="$1"
  _expected="$2"
  _actual="$3"
  if [ "$_expected" = "$_actual" ]; then
    pass "$_name"
  else
    fail "$_name (expected '$_expected', got '$_actual')"
  fi
}

assert_file_contains() {
  _name="$1"
  _file="$2"
  _needle="$3"
  if [ -f "$_file" ] && grep -F -- "$_needle" "$_file" >/dev/null 2>&1; then
    pass "$_name"
  else
    fail "$_name (expected '$_file' to contain '$_needle')"
  fi
}

get_inode() {
  stat -c '%i' "$1" 2>/dev/null || stat -f '%i' "$1" 2>/dev/null
}

# ============================================================================
# 1. boot/99-deck.sh tests (sourced with DECK_BOOT_LIB_ONLY=1)
# ============================================================================
DECK_BOOT_LIB_ONLY=1
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"

FAKE_CH="$TMPDIR_ROOT/ch"
mkdir -p "$FAKE_CH/root/deck"
chmod 755 "$FAKE_CH"
chmod 700 "$FAKE_CH/root" "$FAKE_CH/root/deck"

CH="$FAKE_CH"
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
PSTORE_ARCHIVE_DIR="$LOG_DIR/pstore"
PSTORE_DIR="$TMPDIR_ROOT/pstore"
PSTORE_MAX_FILES=3
LOG_MAX_BYTES=64
LOG_MAX_BACKUPS=3
KMSG="$TMPDIR_ROOT/kmsg"
: > "$KMSG"

# 1a. Missing pstore directory does not fail or block
if harvest_pstore "$CURRENT_UID"; then
  pass "harvest_pstore returns 0 when /sys/fs/pstore is absent"
else
  fail "harvest_pstore failed when /sys/fs/pstore is absent"
fi

# 1b. Empty pstore directory does not fail
mkdir -p "$PSTORE_DIR"
if harvest_pstore "$CURRENT_UID"; then
  pass "harvest_pstore returns 0 when /sys/fs/pstore is empty"
else
  fail "harvest_pstore failed when /sys/fs/pstore is empty"
fi

# 1c. Harvest console-ramoops-0 and dmesg-ramoops-0, ignore unrelated files, enforce retention cap
printf 'panic console log\n' > "$PSTORE_DIR/console-ramoops-0"
printf 'panic dmesg log\n' > "$PSTORE_DIR/dmesg-ramoops-0"
printf 'unrelated pmsg\n' > "$PSTORE_DIR/pmsg-ramoops-0"

# Pre-seed 2 older archives so harvesting 2 new ones (total 4) triggers pruning to cap=3
mkdir -p "$PSTORE_ARCHIVE_DIR"
chmod 700 "$LOG_DIR" "$PSTORE_ARCHIVE_DIR"
printf 'oldest1\n' > "$PSTORE_ARCHIVE_DIR/20200101T000001Z_console-ramoops-0"
printf 'older2\n' > "$PSTORE_ARCHIVE_DIR/20200101T000002Z_dmesg-ramoops-0"

if harvest_pstore "$CURRENT_UID"; then
  pass "harvest_pstore succeeds with mock ramoops artifacts"
else
  fail "harvest_pstore failed with mock ramoops artifacts"
fi

ARCHIVE_COUNT=0
FOUND_CONSOLE=0
FOUND_DMESG=0
FOUND_PMSG=0
for _f in "$PSTORE_ARCHIVE_DIR"/*; do
  if [ -f "$_f" ]; then
    ARCHIVE_COUNT=$((ARCHIVE_COUNT + 1))
    case "$_f" in
      *_*console-ramoops-0*)
        if grep -Fq "panic console log" "$_f"; then
          FOUND_CONSOLE=1
        fi
        ;;
      *_*dmesg-ramoops-0*)
        if grep -Fq "panic dmesg log" "$_f"; then
          FOUND_DMESG=1
        fi
        ;;
      *pmsg-ramoops-0*)
        FOUND_PMSG=1
        ;;
    esac
  fi
done

assert_eq "pstore archive count capped at PSTORE_MAX_FILES=3" "3" "$ARCHIVE_COUNT"
assert_eq "console-ramoops-0 archived with contents" "1" "$FOUND_CONSOLE"
assert_eq "dmesg-ramoops-0 archived with contents" "1" "$FOUND_DMESG"
assert_eq "unrelated pmsg-ramoops-0 not archived" "0" "$FOUND_PMSG"
if [ ! -e "$PSTORE_ARCHIVE_DIR/20200101T000001Z_console-ramoops-0" ]; then
  pass "oldest pstore archive pruned first"
else
  fail "oldest pstore archive was not pruned"
fi
assert_file_contains "pstore harvest mirrored to kmsg" "$KMSG" "[ghost-deck] [BOOT] harvested 2 pstore file(s)"
assert_file_contains "pstore harvest written to host deck.log" "$HOST_LOG" "[BOOT] harvested 2 pstore file(s)"

# 1d. Copy-truncate rotation in boot/99-deck.sh preserves inode and caps backups at 3
: > "$HOST_LOG"
chmod 600 "$HOST_LOG"
ORIG_INODE=$(get_inode "$HOST_LOG")
_round=1
while [ "$_round" -le 5 ]; do
  boot_log "LINE_${_round}_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" "$CURRENT_UID"
  _round=$((_round + 1))
done
NEW_INODE=$(get_inode "$HOST_LOG")
assert_eq "boot/99-deck.sh copy-truncate rotation preserves deck.log inode" "$ORIG_INODE" "$NEW_INODE"
if [ -f "${HOST_LOG}.1" ] && [ -f "${HOST_LOG}.2" ] && [ -f "${HOST_LOG}.3" ]; then
  pass "boot/99-deck.sh created rotated archives .1, .2, .3"
else
  fail "boot/99-deck.sh missing expected rotated archives .1/.2/.3"
fi
if [ ! -e "${HOST_LOG}.4" ]; then
  pass "boot/99-deck.sh enforces LOG_MAX_BACKUPS=3 (no .4)"
else
  fail "boot/99-deck.sh exceeded LOG_MAX_BACKUPS=3 (.4 exists)"
fi

# 1e. Refusal messages reach /dev/kmsg when prepare_host_log or verify_chroot_paths fails
: > "$KMSG"
BAD_CH="$TMPDIR_ROOT/bad_ch"
mkdir -p "$BAD_CH/root/deck"
chmod 777 "$BAD_CH"
CH="$BAD_CH"
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"

if ! verify_chroot_paths "$CH" "$CURRENT_UID"; then
  boot_log "[BOOT] REFUSED chroot: $TRUST_ERR" "$CURRENT_UID" 2>/dev/null
fi
assert_file_contains "verify_chroot_paths refusal reaches kmsg" "$KMSG" "[ghost-deck] [BOOT] REFUSED chroot:"
assert_file_contains "prepare_host_log refusal reaches kmsg" "$KMSG" "[ghost-deck] [BOOT] REFUSED host_log:"
chmod 755 "$BAD_CH"

# 1f. Read-only or missing /dev/kmsg never fails or blocks
RO_KMSG="$TMPDIR_ROOT/ro_kmsg"
: > "$RO_KMSG"
chmod 444 "$RO_KMSG"
KMSG="$RO_KMSG"
if kmsg_log "should not fail on ro kmsg"; then
  pass "kmsg_log succeeds silently when /dev/kmsg is read-only"
else
  fail "kmsg_log failed when /dev/kmsg is read-only"
fi
KMSG="$TMPDIR_ROOT/does_not_exist_kmsg"
if kmsg_log "should not fail on missing kmsg"; then
  pass "kmsg_log succeeds silently when /dev/kmsg is absent"
else
  fail "kmsg_log failed when /dev/kmsg is absent"
fi
SYM_KMSG_TARGET="$TMPDIR_ROOT/sym_kmsg_target"
SYM_KMSG="$TMPDIR_ROOT/sym_kmsg"
: > "$SYM_KMSG_TARGET"
ln -s "$SYM_KMSG_TARGET" "$SYM_KMSG"
KMSG="$SYM_KMSG"
if kmsg_log "should not write through symlink kmsg" && [ ! -s "$SYM_KMSG_TARGET" ]; then
  pass "kmsg_log skips symlink KMSG silently and returns 0"
else
  fail "kmsg_log wrote through or failed on symlink KMSG"
fi
DIR_KMSG="$TMPDIR_ROOT/dir_kmsg"
mkdir -p "$DIR_KMSG"
KMSG="$DIR_KMSG"
if kmsg_log "should not fail on directory kmsg"; then
  pass "kmsg_log skips directory KMSG silently and returns 0"
else
  fail "kmsg_log failed when KMSG is a directory"
fi

# ============================================================================
# 2. deck/deck_watchdog.sh tests (sourced with DECK_WATCHDOG_LIB_ONLY=1)
# ============================================================================
DECK_WATCHDOG_LIB_ONLY=1
# shellcheck source=../deck/deck_watchdog.sh
. "$REPO_ROOT/deck/deck_watchdog.sh"

WD_DECK="$TMPDIR_ROOT/wd_deck"
mkdir -p "$WD_DECK/logs"
chmod 700 "$WD_DECK" "$WD_DECK/logs"
DECK="$WD_DECK"
LOG_DIR="$WD_DECK/logs"
LOG="$LOG_DIR/deck.log"
LOG_MAX_BYTES=64
LOG_MAX_BACKUPS=3
KMSG="$TMPDIR_ROOT/wd_kmsg"
: > "$KMSG"

: > "$LOG"
chmod 600 "$LOG"
WD_INODE=$(get_inode "$LOG")
_r=1
while [ "$_r" -le 5 ]; do
  log_msg "WD_LINE_${_r}_BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB" "$CURRENT_UID"
  _r=$((_r + 1))
done
WD_NEW_INODE=$(get_inode "$LOG")
assert_eq "deck_watchdog.sh copy-truncate rotation preserves inode" "$WD_INODE" "$WD_NEW_INODE"
if [ -f "${LOG}.1" ] && [ -f "${LOG}.2" ] && [ -f "${LOG}.3" ] && [ ! -e "${LOG}.4" ]; then
  pass "deck_watchdog.sh rotation keeps .1-.3 and enforces max backups=3"
else
  fail "deck_watchdog.sh rotation backup files out of bounds"
fi

# Untrusted log dir falls back to kmsg
chmod 777 "$LOG_DIR"
log_msg "[SUP] REFUSED untrusted test" "$CURRENT_UID" 2>/dev/null
assert_file_contains "deck_watchdog.sh untrusted log dir falls back to kmsg" "$KMSG" "[ghost-deck] [SUP] REFUSED untrusted test"
chmod 700 "$LOG_DIR"

# ============================================================================
# 3. boot/stage2-service.sh end-to-end test with mock tools
# ============================================================================
S2_ROOT="$TMPDIR_ROOT/stage2_env"
S2_EDGE="$S2_ROOT/edge-core"
S2_CH="$S2_ROOT/linux"
S2_KMSG="$S2_ROOT/kmsg"
S2_MOUNTS="$S2_ROOT/mounts"
S2_BIN="$S2_ROOT/bin"
S2_CALLS="$S2_ROOT/chroot_calls.log"
mkdir -p "$S2_CH/root/deck/lte" "$S2_BIN"
chmod 755 "$S2_CH"
chmod 700 "$S2_CH/root" "$S2_CH/root/deck" "$S2_CH/root/deck/lte"
for _s2_script in \
  "$S2_CH/root/deck/lte/lte_watch.py" \
  "$S2_CH/root/deck/rf_collector.py" \
  "$S2_CH/root/deck/rf_watchdog.py" \
  "$S2_CH/root/deck/usb_pull.py" \
  "$S2_CH/root/deck/lte_decode.py" \
  "$S2_CH/root/deck/deck_supervisor.py" \
  "$S2_CH/root/deck/launch_keep.sh"; do
  printf '#!/bin/sh\n' > "$_s2_script"
  chmod 700 "$_s2_script"
done
: > "$S2_KMSG"
cat > "$S2_MOUNTS" <<EOF
proc $S2_CH/proc proc rw 0 0
tmpfs $S2_CH/dev tmpfs rw 0 0
devpts $S2_CH/dev/pts devpts rw 0 0
tmpfs $S2_CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF

# Mock tools so stage2-service.sh executes completely without Android hardware or sleeping
REAL_STAT=$(command -v stat)
cat > "$S2_BIN/stat" <<EOF
#!/bin/sh
if [ "\$1" = "-c" ] && [ "\$2" = "%u" ]; then
  printf '0\n'
  exit 0
fi
exec "$REAL_STAT" "\$@"
EOF
cat > "$S2_BIN/netstat" <<'EOF'
#!/bin/sh
printf 'tcp 0 0 127.0.0.1:8400 0.0.0.0:* LISTEN\n'
EOF
cat > "$S2_BIN/pgrep" <<'EOF'
#!/bin/sh
exit 1
EOF
cat > "$S2_BIN/pkill" <<'EOF'
#!/bin/sh
exit 0
EOF
cat > "$S2_BIN/am" <<'EOF'
#!/bin/sh
exit 0
EOF
cat > "$S2_BIN/setsid" <<'EOF'
#!/bin/sh
exec "$@"
EOF
cat > "$S2_BIN/chroot" <<EOF
#!/bin/sh
printf 'CHROOT:%s\n' "\$*" >> "$S2_CALLS"
printf 'DAEMON_OUT:%s\n' "\$*"
EOF
chmod 755 "$S2_BIN/stat" "$S2_BIN/netstat" "$S2_BIN/pgrep" "$S2_BIN/pkill" "$S2_BIN/am" "$S2_BIN/setsid" "$S2_BIN/chroot"

# Run stage2-service.sh when EDGE_CORE_DIR does NOT exist yet
PATH="$S2_BIN:$PATH" \
EDGE_CORE_DIR="$S2_EDGE" \
STAGE2_LOG="$S2_EDGE/stage2-boot.log" \
STAGE2_LOG_MAX_BYTES=64 \
STAGE2_LOG_MAX_BACKUPS=3 \
DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
CH="$S2_CH" \
DECK_LOG_DIR="$S2_CH/root/deck/logs" \
HOST_DECK_LOG="$S2_CH/root/deck/logs/deck.log" \
KMSG="$S2_KMSG" \
PROC_MOUNTS="$S2_MOUNTS" \
  sh "$REPO_ROOT/boot/stage2-service.sh"

# Give backgrounded mock sh -c processes a moment to flush
sleep 1

if [ -d "$S2_EDGE" ] && [ -f "$S2_EDGE/stage2-boot.log" ]; then
  pass "stage2-service.sh creates missing edge-core dir and stage2-boot.log"
else
  fail "stage2-service.sh failed to create edge-core dir or stage2-boot.log"
fi

assert_file_contains "stage2-service.sh mirrors startup to kmsg" "$S2_KMSG" "[ghost-deck] [STAGE2] ==== stage2 service"
assert_file_contains "stage2-service.sh mirrors completion to kmsg" "$S2_KMSG" "[ghost-deck] [STAGE2] stage2 service complete"

S2_DECK_LOG="$S2_CH/root/deck/logs/deck.log"
for _daemon in lte/lte_watch.py rf_collector.py rf_watchdog.py usb_pull.py lte_decode.py; do
  assert_file_contains "stage2-service.sh redirects $_daemon to unified deck.log" "$S2_DECK_LOG" "$_daemon"
done

# Run stage2-service.sh a second time to verify stage2-boot.log copy-truncate rotation on startup
S2_LOG_INODE=$(get_inode "$S2_EDGE/stage2-boot.log")
PATH="$S2_BIN:$PATH" \
EDGE_CORE_DIR="$S2_EDGE" \
STAGE2_LOG="$S2_EDGE/stage2-boot.log" \
STAGE2_LOG_MAX_BYTES=64 \
STAGE2_LOG_MAX_BACKUPS=3 \
DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
CH="$S2_CH" \
DECK_LOG_DIR="$S2_CH/root/deck/logs" \
HOST_DECK_LOG="$S2_CH/root/deck/logs/deck.log" \
KMSG="$S2_KMSG" \
PROC_MOUNTS="$S2_MOUNTS" \
  sh "$REPO_ROOT/boot/stage2-service.sh"
sleep 1

S2_LOG_NEW_INODE=$(get_inode "$S2_EDGE/stage2-boot.log")
assert_eq "stage2-service.sh copy-truncate rotation preserves stage2-boot.log inode" "$S2_LOG_INODE" "$S2_LOG_NEW_INODE"
if [ -f "$S2_EDGE/stage2-boot.log.1" ]; then
  pass "stage2-service.sh rotated stage2-boot.log to .1 on startup"
else
  fail "stage2-service.sh did not rotate stage2-boot.log on startup"
fi

# ============================================================================
# 3b. Cross-process lock serialization, symlink refusal, flock-absent fallback,
#     stale-lock recovery, and concurrent 2 MiB rotation
# ============================================================================
LOCK_TEST_DIR="$TMPDIR_ROOT/lock_tests"
mkdir -p "$LOCK_TEST_DIR"
chmod 700 "$LOCK_TEST_DIR"

# Re-source 99-deck.sh for clean rotate_log
DECK_BOOT_LIB_ONLY=1
. "$REPO_ROOT/boot/99-deck.sh"

# 3b-1. Lock file has 0600 permissions and symlinked .lock is refused
LOCK_LOG="$LOCK_TEST_DIR/deck.log"
printf 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\n' > "$LOCK_LOG"
chmod 600 "$LOCK_LOG"
rotate_log "$LOCK_LOG" 64 3
if [ -f "${LOCK_LOG}.lock" ]; then
  LOCK_MODE=$(stat -c '%a' "${LOCK_LOG}.lock" 2>/dev/null || stat -f '%Lp' "${LOCK_LOG}.lock" 2>/dev/null)
  assert_eq "shell rotate_log creates .lock with 0600 permissions" "600" "$LOCK_MODE"
else
  fail "shell rotate_log did not create ${LOCK_LOG}.lock when flock is present"
fi
if [ -f "${LOCK_LOG}.1" ]; then
  BAK_MODE=$(stat -c '%a' "${LOCK_LOG}.1" 2>/dev/null || stat -f '%Lp' "${LOCK_LOG}.1" 2>/dev/null)
  assert_eq "shell rotate_log creates .1 archive with 0600 permissions" "600" "$BAK_MODE"
else
  fail "shell rotate_log did not create ${LOCK_LOG}.1"
fi

SYM_LOCK_LOG="$LOCK_TEST_DIR/symlock.log"
SYM_LOCK_TARGET="$LOCK_TEST_DIR/symlock_target"
printf 'BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB\n' > "$SYM_LOCK_LOG"
printf 'untouched\n' > "$SYM_LOCK_TARGET"
ln -s "$SYM_LOCK_TARGET" "${SYM_LOCK_LOG}.lock"
rotate_log "$SYM_LOCK_LOG" 64 3
if [ -s "$SYM_LOCK_LOG" ] && [ ! -e "${SYM_LOCK_LOG}.1" ]; then
  pass "shell rotate_log refuses symlinked .lock file"
else
  fail "shell rotate_log followed symlinked .lock file"
fi

# 3b-2. Fallback to mkdir lock.d when flock is absent from PATH
NOFLOCK_BIN="$TMPDIR_ROOT/noflock_bin"
mkdir -p "$NOFLOCK_BIN"
for _cmd in sh stat wc tr rm mv cp chmod mkdir rmdir cat date kill grep sleep; do
  _cmd_path=$(command -v "$_cmd" 2>/dev/null || true)
  if [ -n "$_cmd_path" ]; then
    ln -sf "$_cmd_path" "$NOFLOCK_BIN/$_cmd"
  fi
done

NOFLOCK_LOG="$LOCK_TEST_DIR/noflock.log"
printf 'CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC\n' > "$NOFLOCK_LOG"
chmod 600 "$NOFLOCK_LOG"
NF_INODE=$(get_inode "$NOFLOCK_LOG")
PATH="$NOFLOCK_BIN" sh -c '
  DECK_BOOT_LIB_ONLY=1
  . "$1"
  rotate_log "$2" 64 3
' _ "$REPO_ROOT/boot/99-deck.sh" "$NOFLOCK_LOG"
NF_NEW_INODE=$(get_inode "$NOFLOCK_LOG")
assert_eq "flock-absent fallback preserves log inode" "$NF_INODE" "$NF_NEW_INODE"
if [ -f "${NOFLOCK_LOG}.1" ] && [ ! -s "$NOFLOCK_LOG" ] && [ ! -d "${NOFLOCK_LOG}.lock.d" ]; then
  pass "flock-absent fallback rotates log and cleans up .lock.d"
else
  fail "flock-absent fallback did not rotate cleanly or left .lock.d behind"
fi

# 3b-3. Stale-lock recovery (dead PID) and active-lock non-blocking skip
STALE_LOG="$LOCK_TEST_DIR/stale_pid.log"
printf 'DDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDDD\n' > "$STALE_LOG"
mkdir -p "${STALE_LOG}.lock.d"
printf '999999\n' > "${STALE_LOG}.lock.d/pid"
PATH="$NOFLOCK_BIN" sh -c '
  DECK_BOOT_LIB_ONLY=1
  . "$1"
  rotate_log "$2" 64 3
' _ "$REPO_ROOT/boot/99-deck.sh" "$STALE_LOG"
if [ -f "${STALE_LOG}.1" ] && [ ! -s "$STALE_LOG" ] && [ ! -d "${STALE_LOG}.lock.d" ]; then
  pass "flock-absent fallback recovers stale .lock.d with dead PID"
else
  fail "flock-absent fallback failed to recover stale .lock.d with dead PID"
fi

ACTIVE_LOG="$LOCK_TEST_DIR/active_pid.log"
printf 'EEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEEE\n' > "$ACTIVE_LOG"
mkdir -p "${ACTIVE_LOG}.lock.d"
printf '%s\n' "$$" > "${ACTIVE_LOG}.lock.d/pid"
PATH="$NOFLOCK_BIN" sh -c '
  DECK_BOOT_LIB_ONLY=1
  . "$1"
  rotate_log "$2" 64 3
' _ "$REPO_ROOT/boot/99-deck.sh" "$ACTIVE_LOG"
if [ -s "$ACTIVE_LOG" ] && [ ! -e "${ACTIVE_LOG}.1" ] && [ -d "${ACTIVE_LOG}.lock.d" ]; then
  pass "flock-absent fallback skips rotation non-blockingly when live PID holds .lock.d"
else
  fail "flock-absent fallback broke active .lock.d held by live PID"
fi
rm -rf "${ACTIVE_LOG}.lock.d"

# 3b-4. Concurrent 2 MiB rotation race across shell rotators + Python (with flock)
RACE_DIR="$LOCK_TEST_DIR/race_2m"
mkdir -p "$RACE_DIR"
chmod 700 "$RACE_DIR"
RACE_LOG="$RACE_DIR/deck.log"
TWO_MIB=2097152
RACE_CORRUPT=0
_trial=1
while [ "$_trial" -le 10 ]; do
  rm -f "${RACE_LOG}.1" "${RACE_LOG}.2" "${RACE_LOG}.3"
  python3 -c '
import sys
with open(sys.argv[1], "wb") as f:
    f.write(b"L" * (2 * 1024 * 1024))
' "$RACE_LOG"
  chmod 600 "$RACE_LOG"
  _orig_ino=$(get_inode "$RACE_LOG")

  sh -c 'DECK_BOOT_LIB_ONLY=1; . "$1"; rotate_log "$2" "$3" 3' _ "$REPO_ROOT/boot/99-deck.sh" "$RACE_LOG" "$TWO_MIB" &
  _p1=$!
  sh -c 'DECK_STAGE2_LIB_ONLY=1; . "$1"; rotate_log "$2" "$3" 3' _ "$REPO_ROOT/boot/stage2-service.sh" "$RACE_LOG" "$TWO_MIB" &
  _p2=$!
  sh -c 'DECK_WATCHDOG_LIB_ONLY=1; . "$1"; rotate_log "$2" "$3" 3' _ "$REPO_ROOT/deck/deck_watchdog.sh" "$RACE_LOG" "$TWO_MIB" &
  _p3=$!
  python3 -c '
import sys
sys.path.insert(0, sys.argv[1])
import deck_supervisor
deck_supervisor.rotate_log(sys.argv[2], max_bytes=int(sys.argv[3]), max_backups=3)
' "$REPO_ROOT/deck" "$RACE_LOG" "$TWO_MIB" &
  _p4=$!

  wait "$_p1" "$_p2" "$_p3" "$_p4"

  _cur_ino=$(get_inode "$RACE_LOG")
  _bak_size=$(get_size "${RACE_LOG}.1" 2>/dev/null || printf '0')
  _log_size=$(get_size "$RACE_LOG" 2>/dev/null || printf '-1')
  if [ "$_bak_size" != "$TWO_MIB" ] || [ "$_log_size" != "0" ] || [ "$_cur_ino" != "$_orig_ino" ]; then
    RACE_CORRUPT=$((RACE_CORRUPT + 1))
  fi
  _trial=$((_trial + 1))
done
assert_eq "concurrent 2 MiB shell+Python rotation produces zero corrupted archives (10 trials)" "0" "$RACE_CORRUPT"

# 3b-5. Concurrent 2 MiB shell rotation race without flock (mkdir fallback)
NF_RACE_LOG="$RACE_DIR/noflock_race.log"
NF_RACE_CORRUPT=0
_trial=1
while [ "$_trial" -le 5 ]; do
  rm -f "${NF_RACE_LOG}.1" "${NF_RACE_LOG}.2" "${NF_RACE_LOG}.3"
  python3 -c '
import sys
with open(sys.argv[1], "wb") as f:
    f.write(b"M" * (2 * 1024 * 1024))
' "$NF_RACE_LOG"
  chmod 600 "$NF_RACE_LOG"

  PATH="$NOFLOCK_BIN" sh -c 'DECK_BOOT_LIB_ONLY=1; . "$1"; rotate_log "$2" "$3" 3' _ "$REPO_ROOT/boot/99-deck.sh" "$NF_RACE_LOG" "$TWO_MIB" &
  _p1=$!
  PATH="$NOFLOCK_BIN" sh -c 'DECK_STAGE2_LIB_ONLY=1; . "$1"; rotate_log "$2" "$3" 3' _ "$REPO_ROOT/boot/stage2-service.sh" "$NF_RACE_LOG" "$TWO_MIB" &
  _p2=$!
  PATH="$NOFLOCK_BIN" sh -c 'DECK_WATCHDOG_LIB_ONLY=1; . "$1"; rotate_log "$2" "$3" 3' _ "$REPO_ROOT/deck/deck_watchdog.sh" "$NF_RACE_LOG" "$TWO_MIB" &
  _p3=$!

  wait "$_p1" "$_p2" "$_p3"

  _bak_size=$(get_size "${NF_RACE_LOG}.1" 2>/dev/null || printf '0')
  _log_size=$(get_size "$NF_RACE_LOG" 2>/dev/null || printf '-1')
  if [ "$_bak_size" != "$TWO_MIB" ] || [ "$_log_size" != "0" ]; then
    NF_RACE_CORRUPT=$((NF_RACE_CORRUPT + 1))
  fi
  _trial=$((_trial + 1))
done
assert_eq "concurrent 2 MiB flock-absent shell rotation produces zero corrupted archives (5 trials)" "0" "$NF_RACE_CORRUPT"

# ============================================================================
# 4. Static check: zero active /data/local/deck.log references in target files
# ============================================================================
for _target in \
  boot/stage2-service.sh \
  deck/deck_supervisor.py \
  deck/launch_loggers.sh \
  deck/launch_keep.sh \
  deck/deck_server.py \
  README.md; do
  if grep -F "/data/local/deck.log" "$REPO_ROOT/$_target" >/dev/null 2>&1; then
    fail "$_target still contains /data/local/deck.log"
  else
    pass "$_target has zero references to /data/local/deck.log"
  fi
done

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
