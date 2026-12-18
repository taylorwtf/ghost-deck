#!/bin/sh
# POSIX shell unit tests for deck/deck_env.sh and boot/99-deck.sh config loading & trust checks.
set -u

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
REPO_ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)

PASS=0
FAIL=0

TMPDIR_ROOT=$(mktemp -d "${TMPDIR:-/tmp}/deck_env_test.XXXXXX") || {
  printf 'FAIL: could not create temp dir\n' >&2
  exit 1
}
trap 'rm -rf "$TMPDIR_ROOT"' EXIT INT TERM

CURRENT_UID=$(id -u)

assert_eq() {
  _name="$1"
  _got="$2"
  _want="$3"
  if [ "$_got" = "$_want" ]; then
    PASS=$((PASS + 1))
    printf 'PASS: %s\n' "$_name"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (got "%s", want "%s")\n' "$_name" "$_got" "$_want" >&2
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
    printf 'FAIL: %s (expected pass, err=%s)\n' "$_name" "${DECK_ENV_ERR:-${TRUST_ERR:-<none>}}" >&2
  fi
}

assert_fail() {
  _name="$1"
  shift
  if "$@"; then
    FAIL=$((FAIL + 1))
    printf 'FAIL: %s (expected failure, but passed)\n' "$_name" >&2
  else
    PASS=$((PASS + 1))
    printf 'PASS: %s (rejected: %s)\n' "$_name" "${DECK_ENV_ERR:-${TRUST_ERR:-<none>}}"
  fi
}

# 1. Syntax check all shell scripts with sh -n
for _sh in \
  "$REPO_ROOT/deck/deck_env.sh" \
  "$REPO_ROOT/boot/99-deck.sh" \
  "$REPO_ROOT/boot/stage2-service.sh" \
  "$REPO_ROOT/deck/deck_watchdog.sh" \
  "$REPO_ROOT/deck/launch_keep.sh" \
  "$REPO_ROOT/deck/rndis_keep.sh"
do
  assert_pass "sh -n syntax check: $(basename "$_sh")" sh -n "$_sh"
done

# 2. Default values when config file does not exist
_out=$(
  env -i PATH="$PATH" DECK_CONFIG="$TMPDIR_ROOT/does_not_exist.env" \
    sh -c ". '$REPO_ROOT/deck/deck_env.sh' && printf '%s|%s|%s|%s|%s|%s|%s|%s|%s|%s\n' \
      \"\$DECK_DIR\" \"\$DECK_DATA_DIR\" \"\$DECK_STATE_DIR\" \"\$DECK_CHROOT_DIR\" \
      \"\$DECK_HA_URL\" \"\$DECK_HEARTBEAT_HOST\" \"\$DECK_HEARTBEAT_PORT\" \
      \"\$DECK_HERMES_URL\" \"\$DECK_NTP_HOST\" \"\$DECK_RNDIS_CIDR\""
)
assert_eq "default values match tablet chroot layout" "$_out" \
  "/root/deck|/data/local|/data/adb/edge-core|/data/local/linux|http://192.168.137.1:8123|192.168.0.103|18080|http://172.20.10.5:8321|129.6.1.1|10.77.77.2/24"

# Setup trusted directory for config tests
GOOD_DIR="$TMPDIR_ROOT/good_etc"
mkdir -p "$GOOD_DIR"
chmod 700 "$GOOD_DIR"

GOOD_CFG="$GOOD_DIR/ghost-deck.env"
cat > "$GOOD_CFG" <<'EOF'
# Sample config
DECK_DIR=/opt/deck
DECK_DATA_DIR="/opt/data"
DECK_STATE_DIR='/opt/state'
export DECK_HA_URL=http://10.1.2.3:8123
DECK_RNDIS_CIDR=10.88.88.2/24
DECK_NTP_HOST=10.1.2.123
EOF
chmod 600 "$GOOD_CFG"

# Source deck_env.sh in library mode
DECK_ENV_LIB_ONLY=1
# shellcheck source=../deck/deck_env.sh
. "$REPO_ROOT/deck/deck_env.sh"

# 3. Trust checks on config file
assert_pass "0600 config in 0700 dir passes with expected UID" \
  deck_env_verify_config "$GOOD_CFG" "$CURRENT_UID"

if [ "$CURRENT_UID" != "0" ]; then
  assert_fail "non-root-owned config rejected by default uid 0 check" \
    deck_env_verify_config "$GOOD_CFG"
fi

SYM_CFG="$GOOD_DIR/sym.env"
ln -s "$GOOD_CFG" "$SYM_CFG"
assert_fail "symlinked config file is rejected" \
  deck_env_verify_config "$SYM_CFG" "$CURRENT_UID"

SYM_DIR="$TMPDIR_ROOT/sym_etc"
ln -s "$GOOD_DIR" "$SYM_DIR"
assert_fail "config inside symlinked parent dir is rejected" \
  deck_env_verify_config "$SYM_DIR/ghost-deck.env" "$CURRENT_UID"

chmod 660 "$GOOD_CFG"
assert_fail "group-writable 0660 config is rejected" \
  deck_env_verify_config "$GOOD_CFG" "$CURRENT_UID"

chmod 666 "$GOOD_CFG"
assert_fail "world-writable 0666 config is rejected" \
  deck_env_verify_config "$GOOD_CFG" "$CURRENT_UID"
chmod 600 "$GOOD_CFG"

chmod 770 "$GOOD_DIR"
assert_fail "config in group-writable parent dir is rejected" \
  deck_env_verify_config "$GOOD_CFG" "$CURRENT_UID"
chmod 700 "$GOOD_DIR"

DIR_AS_CFG="$GOOD_DIR/subdir.env"
mkdir -p "$DIR_AS_CFG"
chmod 700 "$DIR_AS_CFG"
assert_fail "directory passed as config file is rejected" \
  deck_env_verify_config "$DIR_AS_CFG" "$CURRENT_UID"

# 4. Parsing + environment override precedence (no eval!)
PWN_MARKER="$TMPDIR_ROOT/pwned_by_eval"
INJ_CFG="$GOOD_DIR/injection.env"
cat > "$INJ_CFG" <<EOF
DECK_DIR=\$(touch $PWN_MARKER)
DECK_HA_URL=\`touch ${PWN_MARKER}_2\`
DECK_RNDIS_CIDR=10.44.44.2/24
EOF
chmod 600 "$INJ_CFG"

_res=$(
  env -i PATH="$PATH" DECK_RNDIS_CIDR="10.55.55.2/24" \
    sh -c "DECK_ENV_LIB_ONLY=1; . '$REPO_ROOT/deck/deck_env.sh'; deck_env_load '$INJ_CFG' '$CURRENT_UID' && printf '%s|%s|%s\n' \"\$DECK_DIR\" \"\$DECK_HA_URL\" \"\$DECK_RNDIS_CIDR\""
)
assert_eq "no eval: command substitution not executed and env overrides file" "$_res" \
  "\$(touch $PWN_MARKER)|\`touch ${PWN_MARKER}_2\`|10.55.55.2/24"

if [ ! -e "$PWN_MARKER" ] && [ ! -e "${PWN_MARKER}_2" ]; then
  PASS=$((PASS + 1))
  printf 'PASS: no eval side-effect files created\n'
else
  FAIL=$((FAIL + 1))
  printf 'FAIL: command substitution was executed!\n' >&2
fi

# 5. Normal config loading + env precedence
_res2=$(
  env -i PATH="$PATH" DECK_DIR="/env/override" \
    sh -c "DECK_ENV_LIB_ONLY=1; . '$REPO_ROOT/deck/deck_env.sh'; deck_env_load '$GOOD_CFG' '$CURRENT_UID' && printf '%s|%s|%s|%s|%s\n' \"\$DECK_DIR\" \"\$DECK_DATA_DIR\" \"\$DECK_STATE_DIR\" \"\$DECK_HA_URL\" \"\$DECK_RNDIS_CIDR\""
)
assert_eq "env overrides config file which overrides defaults" "$_res2" \
  "/env/override|/opt/data|/opt/state|http://10.1.2.3:8123|10.88.88.2/24"

# 6. boot/99-deck.sh load_deck_env enforces trust checks on both deck_env.sh and config file
TRUSTED_DECK="$TMPDIR_ROOT/trusted_deck"
mkdir -p "$TRUSTED_DECK"
chmod 700 "$TRUSTED_DECK"
cp "$REPO_ROOT/deck/deck_env.sh" "$TRUSTED_DECK/deck_env.sh"
chmod 700 "$TRUSTED_DECK/deck_env.sh"

_boot_res=$(
  env -i PATH="$PATH" DECK_BOOT_LIB_ONLY=1 \
    sh -c ". '$REPO_ROOT/boot/99-deck.sh'; load_deck_env '$TRUSTED_DECK/deck_env.sh' '$CURRENT_UID' '$GOOD_CFG' && printf '%s|%s|%s\n' \"\$CH\" \"\$CHROOT_DECK_DIR\" \"\$HOST_DECK_DIR\""
)
assert_eq "boot/99-deck.sh load_deck_env loads trusted config" "$_boot_res" \
  "/data/local/linux|/opt/deck|/data/local/linux/opt/deck"

chmod 777 "$TRUSTED_DECK/deck_env.sh"
assert_fail "boot/99-deck.sh load_deck_env rejects world-writable deck_env.sh" \
  sh -c "DECK_BOOT_LIB_ONLY=1; . '$REPO_ROOT/boot/99-deck.sh'; load_deck_env '$TRUSTED_DECK/deck_env.sh' '$CURRENT_UID' '$GOOD_CFG' 2>/dev/null"
chmod 700 "$TRUSTED_DECK/deck_env.sh"

assert_fail "boot/99-deck.sh load_deck_env rejects symlinked config file" \
  sh -c "DECK_BOOT_LIB_ONLY=1; . '$REPO_ROOT/boot/99-deck.sh'; load_deck_env '$TRUSTED_DECK/deck_env.sh' '$CURRENT_UID' '$SYM_CFG' 2>/dev/null"

printf '\nSummary: %d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
