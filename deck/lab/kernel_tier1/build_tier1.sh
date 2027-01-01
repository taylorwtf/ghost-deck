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
PROFILES_DIR="$SCRIPT_DIR/profiles"

KERNEL_SRC=""
OUT_DIR=""
DEFCONFIG="lineageos_tbx704_defconfig"
EXPECTED_COMMIT="f21bb40e154a"
EXPECTED_VERMAGIC=""
CROSS_COMPILE="aarch64-linux-gnu-"
JOBS=""
MAKE_BIN="make"
GIT_BIN="git"
PYTHON_BIN="python3"
EXTRA_MAKE_ARGS=""
MAKE_ARGS_QUOTED=""
MODULE_PROFILES_QUOTED=""
ALLOW_STANDBY=0
ALLOW_DIRTY=0
MANIFEST_TMP=""
KO_MANIFEST_TMP=""
SYMVERS_TMP=""

cleanup() {
  if [ -n "$MANIFEST_TMP" ]; then
    rm -f "$MANIFEST_TMP"
  fi
  if [ -n "$KO_MANIFEST_TMP" ]; then
    rm -f "$KO_MANIFEST_TMP"
  fi
  if [ -n "$SYMVERS_TMP" ]; then
    rm -f "$SYMVERS_TMP"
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
  --fragment <path>        Tier-1 base Kconfig fragment (default: deck/lab/kernel_tier1/tier1.fragment)
  --module-profile <spec>  Repeatable modular driver profile name (e.g. usb-serial, rf-dongles)
                           or path to a .fragment file to merge on top of --fragment
  --expected-vermagic <s>  Expected kernel release / ELF .modinfo vermagic (default: kernel.release)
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

emit_json_status() {
  _status="$1"
  _reason="$2"
  _detail="$3"
  printf '{"status":"%s","reason":"%s","detail":"%s","pinned_commit":"%s","defconfig":"%s"}\n' \
    "$_status" "$_reason" "$_detail" "$EXPECTED_COMMIT" "$DEFCONFIG"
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
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$_f" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$_f" | awk '{print $1}'
  else
    "$PYTHON_BIN" -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$_f"
  fi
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

append_module_profile() {
  _escaped=$(printf '%sx' "$1" | sed "s/'/'\\\\''/g")
  _escaped="${_escaped%x}"
  if [ -n "$MODULE_PROFILES_QUOTED" ]; then
    MODULE_PROFILES_QUOTED="$MODULE_PROFILES_QUOTED '$_escaped'"
  else
    MODULE_PROFILES_QUOTED="'$_escaped'"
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
    --module-profile)
      [ $# -ge 2 ] || die "--module-profile requires a profile name or path"
      append_module_profile "$2"
      shift 2
      ;;
    --expected-vermagic)
      [ $# -ge 2 ] || die "--expected-vermagic requires a value"
      EXPECTED_VERMAGIC="$2"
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

# Parse and resolve --module-profile entries (refusing symlinks and non-regular files)
MODULE_PROFILES_JSON=$("$PYTHON_BIN" - "$PROFILES_DIR" "$MODULE_PROFILES_QUOTED" <<'PYEOF'
import json, os, re, shlex, sys
from pathlib import Path

profiles_dir = Path(sys.argv[1])
raw_quoted = sys.argv[2]
try:
    specs = shlex.split(raw_quoted) if raw_quoted else []
except ValueError as exc:
    sys.stderr.write(f"ERROR: invalid --module-profile quoting: {exc}\n")
    sys.exit(1)

resolved = []
bare_re = re.compile(r"^[A-Za-z0-9._-]+$")

for spec in specs:
    if not spec:
        sys.stderr.write("ERROR: empty --module-profile argument\n")
        sys.exit(1)
    if "/" not in spec and "\\" not in spec and ".." not in spec and bare_re.match(spec):
        cand_name = spec if spec.endswith(".fragment") else f"{spec}.fragment"
        candidate = profiles_dir / cand_name
        if os.path.lexists(candidate):
            target = candidate
        else:
            target = Path(spec)
    else:
        target = Path(spec)

    t_str = os.fspath(target)
    if os.path.islink(t_str):
        sys.stderr.write(f"ERROR: refusing symlink for --module-profile: {t_str}\n")
        sys.exit(1)
    if not os.path.exists(t_str):
        sys.stderr.write(f"ERROR: module profile fragment not found: {spec}\n")
        sys.exit(1)
    if not os.path.isfile(t_str):
        sys.stderr.write(f"ERROR: refusing non-regular file for --module-profile: {t_str}\n")
        sys.exit(1)
    resolved.append(os.path.abspath(t_str))

print(json.dumps(resolved))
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

# Step 2: Validate Tier-1 base + modular driver profile Kconfig fragments before touching build tree
"$PYTHON_BIN" - "$PYTHON_BIN" "$KCONFIG_PY" "$FRAGMENT_PATH" "$MODULE_PROFILES_JSON" <<'PYEOF' >/dev/null || \
  die "Tier-1 Kconfig fragment validation failed: $FRAGMENT_PATH"
import json, subprocess, sys
py_bin, kconfig_py, frag, profiles_json = sys.argv[1:5]
profiles = json.loads(profiles_json)
cmd = [py_bin, kconfig_py, "--fragment", frag, "--compact"]
for p in profiles:
    cmd.extend(["--profile", p])
proc = subprocess.run(cmd, check=False)
sys.exit(proc.returncode)
PYEOF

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
  printf '{"status":"FAIL","reason":"DEFCONFIG_FAILED","build_rc":%d,"log":"%s"}\n' \
    "$DEFCONFIG_RC" "$DEFCONFIG_LOG"
  exit "$DEFCONFIG_RC"
fi

# Step 4: Merge Tier-1 base + modular profile Kconfig fragments and run olddefconfig
if [ -x "$KERNEL_SRC_ABS/scripts/kconfig/merge_config.sh" ]; then
  set +e
  "$PYTHON_BIN" - "$KERNEL_SRC_ABS/scripts/kconfig/merge_config.sh" "$BUILD_DIR" \
    "$FRAGMENT_PATH" "$MODULE_PROFILES_JSON" "$DEFCONFIG_LOG" <<'PYEOF'
import json, subprocess, sys
merge_sh, build_dir, base_frag, profiles_json, log_path = sys.argv[1:6]
profiles = json.loads(profiles_json)
cmd = [merge_sh, "-m", "-O", build_dir, f"{build_dir}/.config", base_frag] + profiles
with open(log_path, "ab") as fh:
    proc = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT, check=False)
sys.exit(proc.returncode)
PYEOF
  MERGE_RC=$?
  set -e
  [ "$MERGE_RC" -eq 0 ] || die "merge_config.sh failed with RC=$MERGE_RC (see $DEFCONFIG_LOG)"
else
  "$PYTHON_BIN" - "$BUILD_DIR/.config" "$FRAGMENT_PATH" "$MODULE_PROFILES_JSON" <<'PYEOF'
import json, sys
from pathlib import Path
cfg_path, base_frag, profiles_json = sys.argv[1:4]
profiles = json.loads(profiles_json)
with open(cfg_path, "ab") as dst:
    for src in [base_frag] + profiles:
        dst.write(b"\n")
        dst.write(Path(src).read_bytes())
PYEOF
fi

set +e
run_make "$DEFCONFIG_LOG" append "" olddefconfig
OLDDEF_RC=$?
set -e
[ "$OLDDEF_RC" -eq 0 ] || die "olddefconfig failed with RC=$OLDDEF_RC (see $DEFCONFIG_LOG)"

# Re-validate merged .config to confirm all Tier-1 flags (and =m drivers when profiles active) survived olddefconfig
"$PYTHON_BIN" - "$PYTHON_BIN" "$KCONFIG_PY" "$BUILD_DIR/.config" "$MODULE_PROFILES_JSON" <<'PYEOF' >/dev/null || \
  die "merged .config failed Tier-1 Kconfig validation: $BUILD_DIR/.config"
import json, subprocess, sys
py_bin, kconfig_py, cfg_path, profiles_json = sys.argv[1:5]
profiles = json.loads(profiles_json)
cmd = [py_bin, kconfig_py, "--fragment", cfg_path, "--compact"]
if profiles:
    cmd.append("--require-modules")
proc = subprocess.run(cmd, check=False)
sys.exit(proc.returncode)
PYEOF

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

# Step 7: Collect built in-tree .ko artifacts, enforce ko_count > 0, archive Module.symvers,
# and verify ELF .modinfo vermagic on every .ko module
refuse_non_regular_file "$KO_MANIFEST_PATH" "modules.manifest"
KO_MANIFEST_TMP=$(mktemp "$OUT_DIR_ABS/.modules.manifest.tmp.XXXXXX")
find "$BUILD_DIR" -type f -name '*.ko' | sort > "$KO_MANIFEST_TMP"
refuse_non_regular_file "$KO_MANIFEST_PATH" "modules.manifest"
atomic_replace_file "$KO_MANIFEST_TMP" "$KO_MANIFEST_PATH" "modules.manifest"
KO_MANIFEST_TMP=""
IMAGE_SHA256=$(sha256_file "$IMAGE_GZ_DTB")

KO_COUNT=$(wc -l < "$KO_MANIFEST_PATH" | tr -d '[:space:]')
if [ "${KO_COUNT:-0}" -eq 0 ]; then
  refuse_non_regular_file "$MANIFEST_PATH" "build_manifest.json"
  MANIFEST_TMP=$(mktemp "$OUT_DIR_ABS/.build_manifest.json.tmp.XXXXXX")
  RESULT_JSON=$("$PYTHON_BIN" - "$MANIFEST_TMP" "$ACTUAL_COMMIT" "$BASE_COMMIT" "$GIT_DIRTY" \
    "$KERNEL_RELEASE" "$DEFCONFIG" "$CROSS_COMPILE" "$IMAGE_GZ_DTB" "$IMAGE_SHA256" \
    "$BUILD_LOG" "$DTB_JSON" "$MODULE_PROFILES_JSON" <<'PYEOF'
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
    build_log,
    dtb_json_str,
    profiles_json_str,
) = sys.argv[1:13]

payload = {
    "status": "FAIL",
    "reason": "ZERO_KO_MODULES",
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
    "module_profiles": json.loads(profiles_json_str),
    "ko_count": 0,
    "ko_artifacts": [],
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
  exit 1
fi

# Archive Module.symvers atomically
BUILD_SYMVERS="$BUILD_DIR/Module.symvers"
OUT_SYMVERS="$OUT_DIR_ABS/Module.symvers"
refuse_non_regular_file "$BUILD_SYMVERS" "build Module.symvers"
[ -f "$BUILD_SYMVERS" ] || die "BUILD_RC=0 and ko_count=$KO_COUNT but Module.symvers missing: $BUILD_SYMVERS"
refuse_non_regular_file "$OUT_SYMVERS" "Module.symvers"
SYMVERS_TMP=$(mktemp "$OUT_DIR_ABS/.Module.symvers.tmp.XXXXXX")
cp "$BUILD_SYMVERS" "$SYMVERS_TMP"
refuse_non_regular_file "$OUT_SYMVERS" "Module.symvers"
atomic_replace_file "$SYMVERS_TMP" "$OUT_SYMVERS" "Module.symvers"
SYMVERS_TMP=""
SYMVERS_SHA256=$(sha256_file "$OUT_SYMVERS")

TARGET_VERMAGIC="${EXPECTED_VERMAGIC:-$KERNEL_RELEASE}"

refuse_non_regular_file "$MANIFEST_PATH" "build_manifest.json"
MANIFEST_TMP=$(mktemp "$OUT_DIR_ABS/.build_manifest.json.tmp.XXXXXX")
set +e
RESULT_JSON=$("$PYTHON_BIN" - "$MANIFEST_TMP" "$ACTUAL_COMMIT" "$BASE_COMMIT" "$GIT_DIRTY" "$KERNEL_RELEASE" \
  "$TARGET_VERMAGIC" "$DEFCONFIG" "$CROSS_COMPILE" "$IMAGE_GZ_DTB" "$IMAGE_SHA256" "$KO_MANIFEST_PATH" \
  "$OUT_SYMVERS" "$SYMVERS_SHA256" "$BUILD_LOG" "$DTB_JSON" "$MODULE_PROFILES_JSON" <<'PYEOF'
import hashlib, json, os, struct, sys
from pathlib import Path

(
    manifest_tmp_path,
    commit,
    base_commit,
    git_dirty_s,
    kernel_release,
    expected_vermagic,
    defconfig,
    cross_compile,
    image_path,
    image_sha256,
    ko_manifest_path,
    symvers_path,
    symvers_sha256,
    build_log,
    dtb_json_str,
    profiles_json_str,
) = sys.argv[1:17]


def read_elf_modinfo_vermagic(path_str: str):
    if os.path.islink(path_str):
        return None, f"UNSAFE_SYMLINK:{path_str}"
    if not os.path.isfile(path_str):
        return None, f"NOT_REGULAR_FILE:{path_str}"
    try:
        data = Path(path_str).read_bytes()
    except OSError as exc:
        return None, f"READ_ERROR:{exc}:{path_str}"
    if len(data) < 52 or data[:4] != b"\x7fELF":
        return None, f"INVALID_ELF_MAGIC:{path_str}"
    ei_class = data[4]
    ei_data = data[5]
    if ei_data == 1:
        endian = "<"
    elif ei_data == 2:
        endian = ">"
    else:
        return None, f"INVALID_ELF_ENDIAN:{path_str}"

    if ei_class == 2:
        if len(data) < 64:
            return None, f"TRUNCATED_ELF64_HEADER:{path_str}"
        e_shoff = struct.unpack_from(endian + "Q", data, 40)[0]
        e_shentsize, e_shnum, e_shstrndx = struct.unpack_from(endian + "HHH", data, 58)
        sh_fmt = endian + "IIQQQQIIQQ"
        sh_min_size = 64
    elif ei_class == 1:
        e_shoff = struct.unpack_from(endian + "I", data, 32)[0]
        e_shentsize, e_shnum, e_shstrndx = struct.unpack_from(endian + "HHH", data, 46)
        sh_fmt = endian + "IIIIIIIIII"
        sh_min_size = 40
    else:
        return None, f"UNSUPPORTED_ELF_CLASS:{ei_class}:{path_str}"

    if e_shoff == 0 or e_shnum == 0 or e_shentsize < sh_min_size or e_shstrndx >= e_shnum:
        return None, f"MISSING_SECTION_HEADERS:{path_str}"

    def parse_shdr(idx: int):
        off = e_shoff + idx * e_shentsize
        if off + sh_min_size > len(data):
            return None
        fields = struct.unpack_from(sh_fmt, data, off)
        return fields[0], fields[4], fields[5]  # sh_name, sh_offset, sh_size

    str_shdr = parse_shdr(e_shstrndx)
    if str_shdr is None:
        return None, f"INVALID_SHSTRTAB:{path_str}"
    _, str_off, str_size = str_shdr
    if str_off + str_size > len(data):
        return None, f"TRUNCATED_SHSTRTAB:{path_str}"
    shstrtab = data[str_off : str_off + str_size]

    modinfo_bytes = None
    for idx in range(e_shnum):
        shdr = parse_shdr(idx)
        if shdr is None:
            return None, f"TRUNCATED_SHDR:{idx}:{path_str}"
        sh_name, sh_off, sh_size = shdr
        if sh_name >= len(shstrtab):
            continue
        end = shstrtab.find(b"\x00", sh_name)
        name = shstrtab[sh_name:end] if end != -1 else shstrtab[sh_name:]
        if name == b".modinfo":
            if sh_off + sh_size > len(data):
                return None, f"TRUNCATED_MODINFO:{path_str}"
            modinfo_bytes = data[sh_off : sh_off + sh_size]
            break

    if modinfo_bytes is None:
        return None, f"MISSING_MODINFO_SECTION:{path_str}"

    for entry in modinfo_bytes.split(b"\x00"):
        if entry.startswith(b"vermagic="):
            val = entry[len(b"vermagic="):].decode("utf-8", errors="replace").strip()
            if val:
                return val, None
    return None, f"MISSING_VERMAGIC:{path_str}"


ko_files = [
    line.strip()
    for line in Path(ko_manifest_path).read_text(encoding="utf-8").splitlines()
    if line.strip()
]

vermagic_errors = []
ko_details = []
if kernel_release != expected_vermagic:
    vermagic_errors.append(
        f"KERNEL_RELEASE_MISMATCH:expected={expected_vermagic}:actual={kernel_release}"
    )

for ko_path in ko_files:
    vm_val, err = read_elf_modinfo_vermagic(ko_path)
    vm_release = vm_val.split()[0] if vm_val else None
    sha256_hex = None
    try:
        sha256_hex = hashlib.sha256(Path(ko_path).read_bytes()).hexdigest()
    except OSError:
        pass
    matched = err is None and vm_release == expected_vermagic
    if not matched:
        if err is not None:
            vermagic_errors.append(err)
        else:
            vermagic_errors.append(
                f"VERMAGIC_MISMATCH:{ko_path}:expected={expected_vermagic}:actual={vm_release}"
            )
    ko_details.append(
        {
            "path": ko_path,
            "sha256": sha256_hex,
            "vermagic": vm_val,
            "vermagic_release": vm_release,
            "vermagic_match": matched,
            "error": err,
        }
    )

ok = len(vermagic_errors) == 0
payload = {
    "status": "PASS" if ok else "FAIL",
    "reason": "OK" if ok else "VERMAGIC_MISMATCH",
    "build_rc": 0,
    "commit": commit,
    "base_commit": base_commit,
    "git_dirty": git_dirty_s == "1",
    "kernel_release": kernel_release,
    "expected_vermagic": expected_vermagic,
    "vermagic_verified": ok,
    "vermagic_errors": vermagic_errors,
    "defconfig": defconfig,
    "cross_compile": cross_compile,
    "image_gz_dtb": image_path,
    "image_gz_dtb_sha256": image_sha256,
    "dtb_verification": json.loads(dtb_json_str),
    "module_profiles": json.loads(profiles_json_str),
    "module_symvers": symvers_path,
    "module_symvers_sha256": symvers_sha256,
    "ko_count": len(ko_files),
    "ko_artifacts": ko_files,
    "ko_details": ko_details,
    "build_log": build_log,
}
Path(manifest_tmp_path).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
sys.exit(0 if ok else 1)
PYEOF
)
VERMAGIC_RC=$?
set -e
refuse_non_regular_file "$MANIFEST_PATH" "build_manifest.json"
atomic_replace_file "$MANIFEST_TMP" "$MANIFEST_PATH" "build_manifest.json"
MANIFEST_TMP=""
printf '%s\n' "$RESULT_JSON"
exit "$VERMAGIC_RC"
