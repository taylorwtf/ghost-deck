#!/bin/sh
# POSIX shell integration tests for boot/stage2-service.sh and deck/rs.sh.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/lifecycle_shell_test.XXXXXX") || {
  printf 'FAIL: could not create temp dir\n' >&2
  exit 1
}

PIDS_TO_CLEAN=""
cleanup() {
  for _p in $PIDS_TO_CLEAN; do
    kill "$_p" 2>/dev/null || true
    kill -9 "$_p" 2>/dev/null || true
  done
  # Also clean any temp fake daemons spawned during the test
  pkill -f "$TMPDIR_ROOT" 2>/dev/null || true
  rm -rf "$TMPDIR_ROOT"
}
trap cleanup EXIT INT TERM

CURRENT_UID=$(id -u)

assert_eq() {
  _name="$1"
  _actual="$2"
  _expected="$3"
  if [ "$_actual" = "$_expected" ]; then
    PASS=$((PASS + 1))
    printf 'PASS: %s\n' "$_name"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (expected "%s", got "%s")\n' "$_name" "$_expected" "$_actual" >&2
  fi
}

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
    printf 'FAIL: %s (expected failure, got pass)\n' "$_name" >&2
  else
    PASS=$((PASS + 1))
    printf 'PASS: %s\n' "$_name"
  fi
}

# =========================================================================
# Part 1: boot/stage2-service.sh static & trust-helper checks
# =========================================================================

assert_fail "boot/stage2-service.sh has zero /data/local/deck.log references" \
  grep -q '/data/local/deck\.log' "$REPO_ROOT/boot/stage2-service.sh"

# Every pgrep -f / pkill -f in stage2-service.sh must use a bracketed pattern
UNBRACKETED=$(grep -E '(pgrep|pkill) -f ' "$REPO_ROOT/boot/stage2-service.sh" | grep -v "'\[" || true)
assert_eq "boot/stage2-service.sh uses bracketed patterns for all pgrep/pkill -f" "$UNBRACKETED" ""

# Source boot/99-deck.sh and stage2-service.sh helpers in library mode
DECK_BOOT_LIB_ONLY=1
STAGE2_LIB_ONLY=1
CH="$TMPDIR_ROOT/fake_chroot"
DECK_DIR="$CH/root/deck"
LOG_DIR="$DECK_DIR/logs"
HOST_LOG="$LOG_DIR/deck.log"
DECK_EXPECTED_UID="$CURRENT_UID"
STAGE2_EXPECTED_UID="$CURRENT_UID"
# shellcheck source=../boot/99-deck.sh
. "$REPO_ROOT/boot/99-deck.sh"
# shellcheck source=../boot/stage2-service.sh
. "$REPO_ROOT/boot/stage2-service.sh"

mkdir -p "$CH/root/deck/lte" "$CH/data/misc/wifi/sockets"
chmod 700 "$CH" "$CH/root" "$CH/root/deck" "$CH/root/deck/lte"

assert_pass "stage2 prepare_host_log succeeds on trusted chroot" prepare_host_log "$CURRENT_UID"

ln -s "$TMPDIR_ROOT/outside.log" "$CH/root/deck/logs/sym.log"
assert_fail "stage2 verify_trusted_log rejects symlinked log" \
  verify_trusted_log "$CH/root/deck/logs/sym.log" "$CURRENT_UID"

chmod 777 "$CH/root/deck/logs"
assert_fail "stage2 prepare_host_log rejects world-writable log dir" prepare_host_log "$CURRENT_UID"
chmod 700 "$CH/root/deck/logs"

# =========================================================================
# Part 2: Running boot/stage2-service.sh twice never spawns duplicate deck_supervisor.py
# =========================================================================

MOCK_BIN="$TMPDIR_ROOT/mock_bin"
mkdir -p "$MOCK_BIN"

# Create fake python daemons inside fake chroot
for _py in \
  "$CH/root/deck/lte/lte_watch.py" \
  "$CH/root/deck/rf_collector.py" \
  "$CH/root/deck/rf_watchdog.py" \
  "$CH/root/deck/usb_pull.py" \
  "$CH/root/deck/lte_decode.py" \
  "$CH/root/deck/deck_supervisor.py"
do
  cat > "$_py" <<'PY'
import sys, time
print("started " + sys.argv[0], flush=True)
while True:
    time.sleep(1)
PY
  chmod 700 "$_py"
done
cat > "$CH/root/deck/launch_keep.sh" <<'SH'
#!/bin/sh
exit 0
SH
chmod 700 "$CH/root/deck/launch_keep.sh"

PROC_MOUNTS_FIX="$TMPDIR_ROOT/proc_mounts"
cat > "$PROC_MOUNTS_FIX" <<EOF
proc $CH/proc proc rw 0 0
tmpfs $CH/dev tmpfs rw 0 0
devpts $CH/dev/pts devpts rw 0 0
tmpfs $CH/data/misc/wifi/sockets tmpfs rw 0 0
EOF

# Mock chroot: remap /root/deck/... -> $CH/root/deck/... and exec directly
cat > "$MOCK_BIN/chroot" <<'SH'
#!/bin/sh
_ch="$1"
shift
_cmd="$1"
shift
case "$_cmd" in
  /bin/sh)
    # Handle: /bin/sh -c "export PATH=...; exec /usr/bin/python3 -u /root/deck/..."
    if [ "$1" = "-c" ]; then
      _body="$2"
      case "$_body" in
        *"exec /usr/bin/python3 -u "*)
          _script="${_body##*exec /usr/bin/python3 -u }"
          exec /usr/bin/python3 -u "${_ch}${_script}"
          ;;
        *"exec /bin/sh "*)
          _script="${_body##*exec /bin/sh }"
          exec /bin/sh "${_ch}${_script}"
          ;;
      esac
    fi
    exit 0
    ;;
  /usr/bin/python3)
    _u="$1"; shift
    _script="$1"; shift
    exec /usr/bin/python3 "$_u" "${_ch}${_script}" "$@"
    ;;
  sh)
    _script="$1"; shift
    exec /bin/sh "${_ch}${_script}" "$@"
    ;;
  *)
    exit 0
    ;;
esac
SH
chmod 755 "$MOCK_BIN/chroot"

cat > "$MOCK_BIN/netstat" <<'SH'
#!/bin/sh
printf 'tcp 0 0 127.0.0.1:8400 0.0.0.0:* LISTEN\n'
SH
chmod 755 "$MOCK_BIN/netstat"

cat > "$MOCK_BIN/mount" <<'SH'
#!/bin/sh
exit 0
SH
chmod 755 "$MOCK_BIN/mount"

cat > "$MOCK_BIN/am" <<'SH'
#!/bin/sh
exit 0
SH
chmod 755 "$MOCK_BIN/am"

STAGE2_EDGE="$TMPDIR_ROOT/edge-core"
STAGE2_LOG_FILE="$STAGE2_EDGE/stage2-boot.log"
ORIG_PATH="$PATH"
PATH="$MOCK_BIN:$ORIG_PATH" \
  CH="$CH" \
  DECK_DIR="$CH/root/deck" \
  LOG_DIR="$CH/root/deck/logs" \
  HOST_LOG="$CH/root/deck/logs/deck.log" \
  DECK_LOG_DIR="$CH/root/deck/logs" \
  HOST_DECK_LOG="$CH/root/deck/logs/deck.log" \
  STAGE2_DECK_LOG="$CH/root/deck/logs/deck.log" \
  EDGE_CORE_DIR="$STAGE2_EDGE" \
  STAGE2_LOG="$STAGE2_LOG_FILE" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  PROC_MOUNTS="$PROC_MOUNTS_FIX" \
  WIFI_SOCKETS_DST="$CH/data/misc/wifi/sockets" \
  STAGE2_EXPECTED_UID="$CURRENT_UID" \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_LIB_ONLY=0 \
  /bin/sh "$REPO_ROOT/boot/stage2-service.sh"
sleep 0.4

PATH="$MOCK_BIN:$ORIG_PATH" \
  CH="$CH" \
  DECK_DIR="$CH/root/deck" \
  LOG_DIR="$CH/root/deck/logs" \
  HOST_LOG="$CH/root/deck/logs/deck.log" \
  DECK_LOG_DIR="$CH/root/deck/logs" \
  HOST_DECK_LOG="$CH/root/deck/logs/deck.log" \
  STAGE2_DECK_LOG="$CH/root/deck/logs/deck.log" \
  EDGE_CORE_DIR="$STAGE2_EDGE" \
  STAGE2_LOG="$STAGE2_LOG_FILE" \
  DECK_BOOT_LIB="$REPO_ROOT/boot/99-deck.sh" \
  PROC_MOUNTS="$PROC_MOUNTS_FIX" \
  WIFI_SOCKETS_DST="$CH/data/misc/wifi/sockets" \
  STAGE2_EXPECTED_UID="$CURRENT_UID" \
  STAGE2_WAIT_MAX_ATTEMPTS=1 \
  STAGE2_WAIT_INTERVAL=1 \
  STAGE2_LIB_ONLY=0 \
  /bin/sh "$REPO_ROOT/boot/stage2-service.sh"
sleep 0.4

SUP_COUNT=$(pgrep -f "$CH/root/deck/[d]eck_supervisor[.]py" | wc -l | tr -d ' ')
assert_eq "running boot/stage2-service.sh twice leaves exactly 1 deck_supervisor.py" "$SUP_COUNT" "1"

assert_pass "boot/stage2-service.sh writes logs to trusted /root/deck/logs/deck.log" \
  grep -q 'started .*deck_supervisor.py' "$CH/root/deck/logs/deck.log"

# Stop fake stage2 daemons before Part 3
pkill -f "$CH/root/deck/" 2>/dev/null || true
sleep 0.2

# =========================================================================
# Part 3: deck/rs.sh restarts server cleanly while supervisor/watchdog is active
# =========================================================================

RS_DECK="$TMPDIR_ROOT/rs_deck"
mkdir -p "$RS_DECK/logs"
chmod 700 "$RS_DECK" "$RS_DECK/logs"
cp "$REPO_ROOT/deck/deck_cycle.py" "$RS_DECK/deck_cycle.py"

TEST_PORT=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1]); s.close()')

cat > "$RS_DECK/deck_server.py" <<PY
import http.server, os, signal, socketserver, sys
port = int(os.environ.get("TEST_PORT", "$TEST_PORT"))
class ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")
    def log_message(self, *args):
        pass
httpd = ReusableTCPServer(("127.0.0.1", port), Handler)
def _stop(signum, frame):
    httpd.server_close()
    sys.exit(0)
signal.signal(signal.SIGTERM, _stop)
print("SERVER_UP pid=%d port=%d" % (os.getpid(), port), flush=True)
httpd.serve_forever()
PY

# Launch initial fake deck_server.py
TEST_PORT="$TEST_PORT" /usr/bin/python3 -u "$RS_DECK/deck_server.py" >> "$RS_DECK/logs/deck.log" 2>&1 </dev/null &
OLD_PID=$!
PIDS_TO_CLEAN="$PIDS_TO_CLEAN $OLD_PID"
sleep 0.4

# Launch a fast simulated supervisor/watchdog loop that races rs.sh
cat > "$RS_DECK/sim_supervisor.py" <<'PY'
import os, subprocess, sys, time
sys.path.insert(0, sys.argv[1])
import deck_cycle
srv = sys.argv[2]
log = sys.argv[3]
while True:
    if not deck_cycle.find_matching_pids(srv):
        with open(log, "a") as lf:
            subprocess.Popen(
                ["/usr/bin/python3", "-u", srv],
                stdout=lf, stderr=lf, stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
    time.sleep(0.3)
PY

TEST_PORT="$TEST_PORT" /usr/bin/python3 -u "$RS_DECK/sim_supervisor.py" "$RS_DECK" "$RS_DECK/deck_server.py" "$RS_DECK/logs/deck.log" >/dev/null 2>&1 &
SIM_SUP_PID=$!
PIDS_TO_CLEAN="$PIDS_TO_CLEAN $SIM_SUP_PID"

# Run deck/rs.sh
RS_OUT=$(
  TEST_PORT="$TEST_PORT" \
  DECK_DIR="$RS_DECK" \
  PYTHON="/usr/bin/python3" \
  SERVER_SCRIPT="$RS_DECK/deck_server.py" \
  CYCLE_SCRIPT="$RS_DECK/deck_cycle.py" \
  LOG_DIR="$RS_DECK/logs" \
  LOG_FILE="$RS_DECK/logs/deck.log" \
  DECK_PORT="$TEST_PORT" \
  CLOSE_TIMEOUT=5 \
  START_TIMEOUT=5 \
  /bin/sh "$REPO_ROOT/deck/rs.sh"
)

sleep 0.4

# Verify old PID is gone
if kill -0 "$OLD_PID" 2>/dev/null; then
  OLD_ALIVE="yes"
else
  OLD_ALIVE="no"
fi
assert_eq "deck/rs.sh stopped original deck_server.py PID" "$OLD_ALIVE" "no"

# Verify exactly 1 deck_server.py process is running
SRV_COUNT=$(/usr/bin/python3 -c "import sys; sys.path.insert(0, '$RS_DECK'); import deck_cycle; print(len(deck_cycle.find_matching_pids('$RS_DECK/deck_server.py')))")
assert_eq "deck/rs.sh with active supervisor leaves exactly 1 deck_server.py process" "$SRV_COUNT" "1"

# Verify server is actually listening on TEST_PORT
LISTEN_OK=$(/usr/bin/python3 -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:$TEST_PORT/', timeout=2).read().decode())")
assert_eq "deck/rs.sh leaves deck_server.py listening on port" "$LISTEN_OK" "ok"

assert_pass "deck/rs.sh outputs RESTART-DONE" \
  sh -c 'printf "%s\n" "$1" | grep -q "RESTART-DONE"' _ "$RS_OUT"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
