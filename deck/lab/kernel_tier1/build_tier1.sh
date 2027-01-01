#!/bin/sh
# build_tier1.sh - Host-side DEATHSTAR Tier-1 kernel build wrapper for TB-X704V.
#
# Pinned to lukaspieper/msm8953 commit f21bb40e154a and lineageos_tbx704_defconfig.
# Applies deck/lab/kernel_tier1/tier1.fragment, captures full compiler diagnostics
# (including BUILD_RC=2), enforces BUILD_RC == 0, builds Image.gz-dtb and in-tree
# .ko modules, and verifies the exact 252,059-byte tbx704-msm8953-qrd.dtb via
# dtb_verify.py.
#
# Guardrails:
# - Requires explicit opt-in: DECK_LAB_KERNEL_TIER1=1
# - OFFLINE-FIRST: zero network calls; uses local pinned checkout only.
# - ZERO-MOCK: emits STANDBY when opt-in is disabled or checkout/toolchain absent.
# - SELF-HEALING: refuses symlinks and fails closed on commit mismatch, Kconfig
#   rejection, non-zero BUILD_RC, or DTB size mismatch.

set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
KCONFIG_PY="$SCRIPT_DIR/kconfig.py"
DTB_VERIFY_PY="$SCRIPT_DIR/dtb_verify.py"
FRAGMENT_PATH="$SCRIPT_DIR/tier1.fragment"

KERNEL_SRC=""
OUT_DIR=""
DEFCONFIG="lineageos_tbx704_defconfig"
EXPECTED_COMMIT="f21bb40e154a"
CROSS_COMPILE="aarch64-linux-gnu-"
JOBS=""
MAKE_BIN="make"
GIT_BIN="git"
PYTHON_BIN="python3"
EXTRA_MAKE_ARGS=""
MAKE_ARGS_QUOTED=""
ALLOW_STANDBY=0
ALLOW_DIRTY=0
MANIFEST_TMP=""
KO_MANIFEST_TMP=""

cleanup() {
  if [ -n "$MANIFEST_TMP" ]; then
    rm -f "$MANIFEST_TMP"
  fi
  if [ -n "$KO_MANIFEST_TMP" ]; then
    rm -f "$KO_MANIFEST_TMP"
  fi
}

handle_signal() {
  _sig_rc="$1"
  trap - EXIT INT TERM
  cleanup
  exit "$_sig_rc"
}

trap cleanup EXIT
trap 'handle_signal 130' INT
trap 'handle_signal 143' TERM

usage() {
  cat >&2 <<'EOF'
Usage: DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/build_tier1.sh \
         --kernel-src <dir> --out-dir <dir> [options]

Options:
  --kernel-src <dir>       Local checkout of lukaspieper/msm8953 (required)
  --out-dir <dir>          Output directory for build tree, logs, and manifest (required)
  --fragment <path>        Tier-1 Kconfig fragment (default: deck/lab/kernel_tier1/tier1.fragment)
  --defconfig <name>       Kernel defconfig (default: lineageos_tbx704_defconfig)
  --expected-commit <sha>  Pinned git commit prefix (default: f21bb40e154a)
  --cross-compile <prefix> Cross-compiler prefix (default: aarch64-linux-gnu-)
  --jobs <n>               Parallel make jobs (default: nproc or 4)
  --make-bin <path>        Make binary (default: make)
  --git-bin <path>         Git binary (default: git)
  --python-bin <path>      Python 3 binary (default: python3)
  --extra-make-args <str>  Optional extra make arguments (shell-quoted string)
  --make-arg <arg>         Repeatable single make argument (passed verbatim)
  --allow-dirty            Allow building from a dirty kernel working tree
  --allow-standby          Exit 0 when STANDBY due to missing checkout or toolchain
  -h, --help               Show this help message
EOF
}

json_escape_sh() {
  _JSON_IN="$1" awk 'BEGIN {
    for (i = 1; i < 32; i++) {
      ctrl[sprintf("%c", i)] = sprintf("\\u%04x", i)
    }
    ctrl["\b"] = "\\b"
    ctrl["\f"] = "\\f"
    ctrl["\n"] = "\\n"
    ctrl["\r"] = "\\r"
    ctrl["\t"] = "\\t"
    s = ENVIRON["_JSON_IN"]
    out = ""
    n = length(s)
    for (i = 1; i <= n; i++) {
      c = substr(s, i, 1)
      if (c == "\\") out = out "\\\\"
      else if (c == "\"") out = out "\\\""
      else if (c in ctrl) out = out ctrl[c]
      else out = out c
    }
    printf "%s", out
  }'
}

emit_json_status() {
  _status="$1"
  _reason="$2"
  _detail="$3"
  if command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    if "$PYTHON_BIN" - "$_status" "$_reason" "$_detail" "$EXPECTED_COMMIT" "$DEFCONFIG" <<'PYEOF'
import json, sys
print(json.dumps({
    "status": sys.argv[1],
    "reason": sys.argv[2],
    "detail": sys.argv[3],
    "pinned_commit": sys.argv[4],
    "defconfig": sys.argv[5],
}, separators=(",", ":")))
PYEOF
    then
      return 0
    fi
  fi
  printf '{"status":"%s","reason":"%s","detail":"%s","pinned_commit":"%s","defconfig":"%s"}\n' \
    "$(json_escape_sh "$_status")" \
    "$(json_escape_sh "$_reason")" \
    "$(json_escape_sh "$_detail")" \
    "$(json_escape_sh "$EXPECTED_COMMIT")" \
    "$(json_escape_sh "$DEFCONFIG")"
}

die() {
  printf 'ERROR: %s\n' "$1" >&2
  exit 1
}

refuse_symlink() {
  _p="$1"
  _label="$2"
  [ -n "$_p" ] || return 0
  _check="$_p"
  while [ "$_check" != "/" ]; do
    case "$_check" in
      */) _check="${_check%/}" ;;
      *) break ;;
    esac
  done
  if [ -L "$_check" ]; then
    die "refusing symlink for $_label: $_p"
  fi
}

refuse_non_regular_file() {
  _nr_p="$1"
  _nr_label="$2"
  [ -n "$_nr_p" ] || return 0
  refuse_symlink "$_nr_p" "$_nr_label"
  if [ -e "$_check" ] && [ ! -f "$_check" ]; then
    die "refusing non-regular file for $_nr_label: $_nr_p"
  fi
}

atomic_replace_file() {
  _ar_src="$1"
  _ar_dst="$2"
  _ar_label="$3"
  "$PYTHON_BIN" -c 'import os, sys
try:
    os.replace(sys.argv[1], sys.argv[2])
except OSError as exc:
    sys.stderr.write(f"ERROR: failed to replace {sys.argv[3]} ({sys.argv[2]}): {exc}\n")
    sys.exit(1)
' "$_ar_src" "$_ar_dst" "$_ar_label" || exit 1
}

sha256_file() {
  _f="$1"
  _out=""
  if command -v sha256sum >/dev/null 2>&1; then
    _out=$(sha256sum < "$_f") || return 1
  elif command -v shasum >/dev/null 2>&1; then
    _out=$(shasum -a 256 < "$_f") || return 1
  else
    _out=$("$PYTHON_BIN" -c 'import hashlib, sys
h = hashlib.sha256()
with open(sys.argv[1], "rb") as fh:
    while True:
        chunk = fh.read(1048576)
        if not chunk:
            break
        h.update(chunk)
print(h.hexdigest())' "$_f") || return 1
  fi
  _hash="${_out%%[[:space:]]*}"
  _hash=$(printf '%s' "$_hash" | tr 'A-F' 'a-f')
  case "$_hash" in
    ''|*[!0-9a-f]*)
      return 1
      ;;
  esac
  [ "${#_hash}" -eq 64 ] || return 1
  printf '%s\n' "$_hash"
}

append_make_arg() {
  _escaped=$(printf '%sx' "$1" | sed "s/'/'\\\\''/g")
  _escaped="${_escaped%x}"
  if [ -n "$MAKE_ARGS_QUOTED" ]; then
    MAKE_ARGS_QUOTED="$MAKE_ARGS_QUOTED '$_escaped'"
  else
    MAKE_ARGS_QUOTED="'$_escaped'"
  fi
}

run_make() {
  _log_file="$1"
  _log_mode="$2"
  _jobs_flag="$3"
  shift 3
  "$PYTHON_BIN" - "$MAKE_BIN" "$KERNEL_SRC_ABS" "$BUILD_DIR" "$CROSS_COMPILE" \
    "$_jobs_flag" "$MAKE_ARGS_JSON" "$_log_file" "$_log_mode" "$@" <<'PYEOF'
import json, subprocess, sys

(
    make_bin,
    kernel_src,
    build_dir,
    cross_compile,
    jobs_flag,
    extra_json,
    log_file,
    log_mode,
) = sys.argv[1:9]
targets = sys.argv[9:]
extra_args = json.loads(extra_json)

cmd = [make_bin, "-C", kernel_src]
if jobs_flag:
    cmd.append(jobs_flag)
cmd.extend(
    [
        f"O={build_dir}",
        "ARCH=arm64",
        f"CROSS_COMPILE={cross_compile}",
    ]
)
cmd.extend(extra_args)
cmd.extend(targets)

mode = "ab" if log_mode == "append" else "wb"
with open(log_file, mode) as fh:
    proc = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, check=False)
sys.exit(proc.returncode)
PYEOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --kernel-src)
      [ $# -ge 2 ] || die "--kernel-src requires a directory argument"
      KERNEL_SRC="$2"
      shift 2
      ;;
    --out-dir)
      [ $# -ge 2 ] || die "--out-dir requires a directory argument"
      OUT_DIR="$2"
      shift 2
      ;;
    --fragment)
      [ $# -ge 2 ] || die "--fragment requires a file argument"
      FRAGMENT_PATH="$2"
      shift 2
      ;;
    --defconfig)
      [ $# -ge 2 ] || die "--defconfig requires a value"
      DEFCONFIG="$2"
      shift 2
      ;;
    --expected-commit)
      [ $# -ge 2 ] || die "--expected-commit requires a value"
      EXPECTED_COMMIT="$2"
      shift 2
      ;;
    --cross-compile)
      [ $# -ge 2 ] || die "--cross-compile requires a value"
      CROSS_COMPILE="$2"
      shift 2
      ;;
    --jobs)
      [ $# -ge 2 ] || die "--jobs requires an integer"
      JOBS="$2"
      shift 2
      ;;
    --make-bin)
      [ $# -ge 2 ] || die "--make-bin requires a path"
      MAKE_BIN="$2"
      shift 2
      ;;
    --git-bin)
      [ $# -ge 2 ] || die "--git-bin requires a path"
      GIT_BIN="$2"
      shift 2
      ;;
    --python-bin)
      [ $# -ge 2 ] || die "--python-bin requires a path"
      PYTHON_BIN="$2"
      shift 2
      ;;
    --extra-make-args)
      [ $# -ge 2 ] || die "--extra-make-args requires a string"
      EXTRA_MAKE_ARGS="$2"
      shift 2
      ;;
    --make-arg)
      [ $# -ge 2 ] || die "--make-arg requires an argument"
      append_make_arg "$2"
      shift 2
      ;;
    --allow-dirty)
      ALLOW_DIRTY=1
      shift 1
      ;;
    --allow-standby)
      ALLOW_STANDBY=1
      shift 1
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      usage
      die "unknown argument: $1"
      ;;
  esac
done

# Explicit opt-in guard
if [ "${DECK_LAB_KERNEL_TIER1:-0}" != "1" ]; then
  emit_json_status "STANDBY" "STANDBY_OPT_IN_DISABLED" "Set DECK_LAB_KERNEL_TIER1=1 to run Tier-1 kernel build"
  exit 0
fi

[ -n "$KERNEL_SRC" ] || { usage; die "--kernel-src is required"; }
[ -n "$OUT_DIR" ] || { usage; die "--out-dir is required"; }

case "$EXPECTED_COMMIT" in
  ''|*[!0-9a-fA-F]*)
    die "invalid --expected-commit: must be a hexadecimal git commit prefix (at least 4 hex characters): $EXPECTED_COMMIT"
    ;;
esac
[ "${#EXPECTED_COMMIT}" -ge 4 ] || \
  die "invalid --expected-commit: must be at least 4 hexadecimal characters: $EXPECTED_COMMIT"
EXPECTED_COMMIT=$(printf '%s' "$EXPECTED_COMMIT" | tr 'A-F' 'a-f')

refuse_symlink "$KERNEL_SRC" "--kernel-src"
refuse_symlink "$OUT_DIR" "--out-dir"
refuse_symlink "$FRAGMENT_PATH" "--fragment"

if [ ! -d "$KERNEL_SRC" ]; then
  emit_json_status "STANDBY" "STANDBY_KERNEL_SRC_MISSING" "Local kernel checkout not found: $KERNEL_SRC"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if ! command -v "$MAKE_BIN" >/dev/null 2>&1; then
  emit_json_status "STANDBY" "STANDBY_TOOLCHAIN_MISSING" "make binary not found: $MAKE_BIN"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if ! command -v "$GIT_BIN" >/dev/null 2>&1; then
  emit_json_status "STANDBY" "STANDBY_GIT_MISSING" "git binary not found: $GIT_BIN"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if ! command -v "${CROSS_COMPILE}gcc" >/dev/null 2>&1; then
  emit_json_status "STANDBY" "STANDBY_TOOLCHAIN_MISSING" "cross-compiler not found: ${CROSS_COMPILE}gcc"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

[ -f "$FRAGMENT_PATH" ] || die "Kconfig fragment not found: $FRAGMENT_PATH"
[ -f "$KCONFIG_PY" ] || die "missing kconfig validator: $KCONFIG_PY"
[ -f "$DTB_VERIFY_PY" ] || die "missing DTB verifier: $DTB_VERIFY_PY"

if [ -z "$JOBS" ]; then
  JOBS=$(nproc 2>/dev/null || echo 4)
fi

# Parse and validate make arguments before running make (fail closed on bad quoting)
MAKE_ARGS_JSON=$("$PYTHON_BIN" - "$EXTRA_MAKE_ARGS" "$MAKE_ARGS_QUOTED" <<'PYEOF'
import json, shlex, sys

extra_str, direct_str = sys.argv[1], sys.argv[2]
try:
    extra_tokens = shlex.split(extra_str) if extra_str else []
except ValueError as exc:
    sys.stderr.write(f"ERROR: invalid --extra-make-args quoting: {exc}\n")
    sys.exit(1)

try:
    direct_tokens = shlex.split(direct_str) if direct_str else []
except ValueError as exc:
    sys.stderr.write(f"ERROR: invalid --make-arg quoting: {exc}\n")
    sys.exit(1)

print(json.dumps(extra_tokens + direct_tokens))
PYEOF
) || exit 1

# Step 1: Verify pinned commit ancestry f21bb40e154a and working tree cleanliness (offline local git check)
ACTUAL_COMMIT=$("$GIT_BIN" -C "$KERNEL_SRC" rev-parse HEAD 2>/dev/null || true)
[ -n "$ACTUAL_COMMIT" ] || die "failed to read git HEAD from $KERNEL_SRC"
BASE_COMMIT=$("$GIT_BIN" -C "$KERNEL_SRC" merge-base "$EXPECTED_COMMIT" HEAD 2>/dev/null || true)
[ -n "$BASE_COMMIT" ] || \
  die "failed to compute git merge-base for pinned commit ($EXPECTED_COMMIT) in $KERNEL_SRC"
BASE_COMMIT=$(printf '%s' "$BASE_COMMIT" | tr 'A-F' 'a-f')
case "$BASE_COMMIT" in
  "$EXPECTED_COMMIT"*)
    ;;
  *)
    die "kernel checkout HEAD ($ACTUAL_COMMIT) is not descended from pinned commit ($EXPECTED_COMMIT)"
    ;;
esac

set +e
GIT_STATUS_OUT=$("$GIT_BIN" -C "$KERNEL_SRC" status --porcelain 2>/dev/null)
GIT_STATUS_RC=$?
set -e
if [ "$GIT_STATUS_RC" -ne 0 ]; then
  die "git status --porcelain failed with RC=$GIT_STATUS_RC in $KERNEL_SRC"
fi
GIT_DIRTY=0
if [ -n "$GIT_STATUS_OUT" ]; then
  GIT_DIRTY=1
  if [ "$ALLOW_DIRTY" -ne 1 ]; then
    die "kernel checkout has uncommitted changes (dirty working tree); commit patches or pass --allow-dirty"
  fi
fi

# Step 2: Validate Tier-1 Kconfig fragment before touching build tree
"$PYTHON_BIN" "$KCONFIG_PY" --fragment "$FRAGMENT_PATH" --compact >/dev/null || \
  die "Tier-1 Kconfig fragment validation failed: $FRAGMENT_PATH"

OUT_DIR_CLEAN="$OUT_DIR"
while [ "$OUT_DIR_CLEAN" != "/" ]; do
  case "$OUT_DIR_CLEAN" in
    */) OUT_DIR_CLEAN="${OUT_DIR_CLEAN%/}" ;;
    *) break ;;
  esac
done
if [ "$OUT_DIR_CLEAN" = "/" ]; then
  OUT_BUILD_PATH="/build"
  OUT_LOGS_PATH="/logs"
else
  OUT_BUILD_PATH="$OUT_DIR_CLEAN/build"
  OUT_LOGS_PATH="$OUT_DIR_CLEAN/logs"
fi

refuse_symlink "$OUT_BUILD_PATH" "build output directory"
refuse_symlink "$OUT_LOGS_PATH" "logs output directory"

mkdir -p "$OUT_BUILD_PATH" "$OUT_LOGS_PATH"
BUILD_DIR=$(CDPATH= cd -- "$OUT_BUILD_PATH" && pwd)
LOG_DIR=$(CDPATH= cd -- "$OUT_LOGS_PATH" && pwd)
OUT_DIR_ABS=$(CDPATH= cd -- "$OUT_DIR_CLEAN" && pwd)
KERNEL_SRC_ABS=$(CDPATH= cd -- "$KERNEL_SRC" && pwd)

DEFCONFIG_LOG="$LOG_DIR/defconfig.log"
BUILD_LOG="$LOG_DIR/build.log"
MANIFEST_PATH="$OUT_DIR_ABS/build_manifest.json"
KO_MANIFEST_PATH="$OUT_DIR_ABS/modules.manifest"

refuse_non_regular_file "$DEFCONFIG_LOG" "defconfig.log"
refuse_non_regular_file "$BUILD_LOG" "build.log"
refuse_non_regular_file "$MANIFEST_PATH" "build_manifest.json"
refuse_non_regular_file "$KO_MANIFEST_PATH" "modules.manifest"
refuse_non_regular_file "$BUILD_DIR/.config" ".config"

# Step 3: Apply pinned defconfig
set +e
run_make "$DEFCONFIG_LOG" truncate "" "$DEFCONFIG"
DEFCONFIG_RC=$?
set -e
if [ "$DEFCONFIG_RC" -ne 0 ]; then
  if command -v "$PYTHON_BIN" >/dev/null 2>&1 && "$PYTHON_BIN" - "$DEFCONFIG_RC" "$DEFCONFIG_LOG" <<'PYEOF'
import json, sys
print(json.dumps({
    "status": "FAIL",
    "reason": "DEFCONFIG_FAILED",
    "build_rc": int(sys.argv[1]),
    "log": sys.argv[2],
}, separators=(",", ":")))
PYEOF
  then
    :
  else
    printf '{"status":"FAIL","reason":"DEFCONFIG_FAILED","build_rc":%d,"log":"%s"}\n' \
      "$DEFCONFIG_RC" "$(json_escape_sh "$DEFCONFIG_LOG")"
  fi
  exit "$DEFCONFIG_RC"
fi

# Step 4: Merge Tier-1 Kconfig fragment and run olddefconfig
if [ -x "$KERNEL_SRC_ABS/scripts/kconfig/merge_config.sh" ]; then
  set +e
  "$KERNEL_SRC_ABS/scripts/kconfig/merge_config.sh" -m -O "$BUILD_DIR" \
    "$BUILD_DIR/.config" "$FRAGMENT_PATH" >>"$DEFCONFIG_LOG" 2>&1
  MERGE_RC=$?
  set -e
  [ "$MERGE_RC" -eq 0 ] || die "merge_config.sh failed with RC=$MERGE_RC (see $DEFCONFIG_LOG)"
else
  cat "$FRAGMENT_PATH" >> "$BUILD_DIR/.config"
fi

set +e
run_make "$DEFCONFIG_LOG" append "" olddefconfig
OLDDEF_RC=$?
set -e
[ "$OLDDEF_RC" -eq 0 ] || die "olddefconfig failed with RC=$OLDDEF_RC (see $DEFCONFIG_LOG)"

# Re-validate merged .config to confirm all six Tier-1 flags survived olddefconfig
"$PYTHON_BIN" "$KCONFIG_PY" --fragment "$BUILD_DIR/.config" --compact >/dev/null || \
  die "merged .config failed Tier-1 Kconfig validation: $BUILD_DIR/.config"

# Step 5: Build Image.gz-dtb and in-tree modules, capturing full diagnostics & BUILD_RC
set +e
run_make "$BUILD_LOG" truncate "-j$JOBS" Image.gz-dtb modules
BUILD_RC=$?
set -e

if [ "$BUILD_RC" -ne 0 ]; then
  refuse_non_regular_file "$MANIFEST_PATH" "build_manifest.json"
  MANIFEST_TMP=$(mktemp "$OUT_DIR_ABS/.build_manifest.json.tmp.XXXXXX")
  RESULT_JSON=$("$PYTHON_BIN" - "$MANIFEST_TMP" "$ACTUAL_COMMIT" "$BASE_COMMIT" "$GIT_DIRTY" \
    "$DEFCONFIG" "$BUILD_RC" "$BUILD_LOG" <<'PYEOF'
import json, sys
from pathlib import Path
manifest_tmp_path, commit, base_commit, git_dirty_s, defconfig, rc_s, log_path = sys.argv[1:8]
log_tail = ""
try:
    lines = Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines()
    log_tail = "\n".join(lines[-40:])
except OSError:
    pass
payload = {
    "status": "FAIL",
    "reason": f"BUILD_RC_{rc_s}",
    "build_rc": int(rc_s),
    "commit": commit,
    "base_commit": base_commit,
    "git_dirty": git_dirty_s == "1",
    "defconfig": defconfig,
    "build_log": log_path,
    "diagnostic_tail": log_tail,
}
Path(manifest_tmp_path).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
PYEOF
  )
  refuse_non_regular_file "$MANIFEST_PATH" "build_manifest.json"
  atomic_replace_file "$MANIFEST_TMP" "$MANIFEST_PATH" "build_manifest.json"
  MANIFEST_TMP=""
  printf '%s\n' "$RESULT_JSON"
  exit "$BUILD_RC"
fi

IMAGE_GZ_DTB="$BUILD_DIR/arch/arm64/boot/Image.gz-dtb"
STANDALONE_DTB="$BUILD_DIR/arch/arm64/boot/dts/qcom/tbx704-msm8953-qrd.dtb"
KERNEL_RELEASE_FILE="$BUILD_DIR/include/config/kernel.release"

[ -f "$IMAGE_GZ_DTB" ] || die "BUILD_RC=0 but Image.gz-dtb missing: $IMAGE_GZ_DTB"
refuse_symlink "$KERNEL_RELEASE_FILE" "kernel.release"
[ -f "$KERNEL_RELEASE_FILE" ] || die "BUILD_RC=0 but kernel.release missing: $KERNEL_RELEASE_FILE"
KERNEL_RELEASE=$(tr -d '\r\n' < "$KERNEL_RELEASE_FILE")
[ -n "$KERNEL_RELEASE" ] || die "BUILD_RC=0 but kernel.release is empty: $KERNEL_RELEASE_FILE"

# Step 6: Verify exact 252,059-byte DTB inside Image.gz-dtb (and standalone DTB if present)
if [ -f "$STANDALONE_DTB" ]; then
  DTB_JSON=$("$PYTHON_BIN" "$DTB_VERIFY_PY" --image "$IMAGE_GZ_DTB" --dtb "$STANDALONE_DTB" --compact) || \
    die "DTB verification failed for $IMAGE_GZ_DTB"
else
  DTB_JSON=$("$PYTHON_BIN" "$DTB_VERIFY_PY" --image "$IMAGE_GZ_DTB" --compact) || \
    die "DTB verification failed for $IMAGE_GZ_DTB"
fi

# Step 7: Collect built in-tree .ko artifacts
refuse_non_regular_file "$KO_MANIFEST_PATH" "modules.manifest"
KO_MANIFEST_TMP=$(mktemp "$OUT_DIR_ABS/.modules.manifest.tmp.XXXXXX")
find "$BUILD_DIR" -type f -name '*.ko' | sort > "$KO_MANIFEST_TMP"
refuse_non_regular_file "$KO_MANIFEST_PATH" "modules.manifest"
atomic_replace_file "$KO_MANIFEST_TMP" "$KO_MANIFEST_PATH" "modules.manifest"
KO_MANIFEST_TMP=""
IMAGE_SHA256=$(sha256_file "$IMAGE_GZ_DTB")

refuse_non_regular_file "$MANIFEST_PATH" "build_manifest.json"
MANIFEST_TMP=$(mktemp "$OUT_DIR_ABS/.build_manifest.json.tmp.XXXXXX")
RESULT_JSON=$("$PYTHON_BIN" - "$MANIFEST_TMP" "$ACTUAL_COMMIT" "$BASE_COMMIT" "$GIT_DIRTY" "$KERNEL_RELEASE" \
  "$DEFCONFIG" "$CROSS_COMPILE" "$IMAGE_GZ_DTB" "$IMAGE_SHA256" "$KO_MANIFEST_PATH" \
  "$BUILD_LOG" "$DTB_JSON" <<'PYEOF'
import json, sys
from pathlib import Path

(
    manifest_tmp_path,
    commit,
    base_commit,
    git_dirty_s,
    kernel_release,
    defconfig,
    cross_compile,
    image_path,
    image_sha256,
    ko_manifest_path,
    build_log,
    dtb_json_str,
) = sys.argv[1:13]

ko_files = [
    line.strip()
    for line in Path(ko_manifest_path).read_text(encoding="utf-8").splitlines()
    if line.strip()
]
payload = {
    "status": "PASS",
    "reason": "OK",
    "build_rc": 0,
    "commit": commit,
    "base_commit": base_commit,
    "git_dirty": git_dirty_s == "1",
    "kernel_release": kernel_release,
    "defconfig": defconfig,
    "cross_compile": cross_compile,
    "image_gz_dtb": image_path,
    "image_gz_dtb_sha256": image_sha256,
    "dtb_verification": json.loads(dtb_json_str),
    "ko_count": len(ko_files),
    "ko_artifacts": ko_files,
    "build_log": build_log,
}
Path(manifest_tmp_path).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
PYEOF
)
refuse_non_regular_file "$MANIFEST_PATH" "build_manifest.json"
atomic_replace_file "$MANIFEST_TMP" "$MANIFEST_PATH" "build_manifest.json"
MANIFEST_TMP=""
printf '%s\n' "$RESULT_JSON"
