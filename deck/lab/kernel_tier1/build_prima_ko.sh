#!/bin/sh
# build_prima_ko.sh - Out-of-tree Kbuild wrapper for TB-X704V prima wlan.ko.
#
# Stage 2 of the unified prima monitor-mode harness: compiles the prima Wi-Fi
# driver as a loadable .ko module against a Tier-1 O= build tree produced by
# build_tier1.sh (with CONFIG_MODULES=y and CONFIG_MODVERSIONS=y), optionally
# applying a unified diff patch to a staged copy of the prima source without
# mutating --kernel-src, and validates modinfo vermagic and CONFIG_MODVERSIONS
# symbols against 3.18.140-lineageos-gf21bb40e154a.
#
# Guardrails:
# - Requires explicit opt-in: DECK_LAB_KERNEL_TIER1=1 (otherwise STANDBY).
# - OFFLINE-FIRST: zero network calls; uses local kernel checkout and O= tree.
# - ZERO-MOCK: emits STANDBY when opt-in is disabled or checkout/build-dir/
#   toolchain/modinfo is absent.
# - SELF-HEALING: refuses symlinks and non-regular files; stages patches in an
#   isolated temp dir; fails closed on vermagic/modversions mismatch or
#   non-zero BUILD_RC.

set -eu

KERNEL_SRC=""
BUILD_DIR=""
OUT_DIR=""
PRIMA_DIR=""
PATCH_FILE=""
EXPECTED_VERMAGIC="3.18.140-lineageos-gf21bb40e154a"
CROSS_COMPILE="aarch64-linux-gnu-"
JOBS=""
MAKE_BIN="make"
MODINFO_BIN="modinfo"
PATCH_BIN="patch"
PYTHON_BIN="python3"
EXTRA_MAKE_ARGS=""
MAKE_ARGS_QUOTED=""
ALLOW_STANDBY=0
STAGE_DIR=""
MANIFEST_TMP=""
KO_TMP=""

cleanup() {
  if [ -n "$STAGE_DIR" ] && [ -d "$STAGE_DIR" ]; then
    rm -rf "$STAGE_DIR"
  fi
  if [ -n "$MANIFEST_TMP" ]; then
    rm -f "$MANIFEST_TMP"
  fi
  if [ -n "$KO_TMP" ]; then
    rm -f "$KO_TMP"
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
Usage: DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/build_prima_ko.sh \
         --kernel-src <dir> --build-dir <dir> [options]

Options:
  --kernel-src <dir>          Local checkout of lukaspieper/msm8953
  --build-dir <dir>           Tier-1 O= build tree from build_tier1.sh (contains .config & Module.symvers)
  --out-dir <dir>             Output directory for wlan.ko, logs, and manifest (default: <build-dir>/prima_ko_out)
  --prima-dir <dir>           Prima driver directory relative to --kernel-src or absolute
                              (default: auto-detect drivers/staging/prima or drivers/net/wireless/prima)
  --patch <file>              Optional unified diff patch applied to a staged copy of prima source
  --expected-vermagic <str>   Expected kernel release vermagic prefix
                              (default: 3.18.140-lineageos-gf21bb40e154a)
  --cross-compile <prefix>    Cross-compiler prefix (default: aarch64-linux-gnu-)
  --jobs <n>                  Parallel make jobs (default: nproc or 4)
  --make-bin <path>           Make binary (default: make)
  --modinfo-bin <path>        Modinfo binary (default: modinfo)
  --patch-bin <path>          Patch binary (default: patch)
  --python-bin <path>         Python 3 binary (default: python3)
  --extra-make-args <str>     Optional extra make arguments (shell-quoted string)
  --make-arg <arg>            Repeatable single make argument (passed verbatim)
  --allow-standby             Exit 0 when STANDBY due to missing paths/toolchain/modinfo
  -h, --help                  Show this help message
EOF
}

emit_json_status() {
  _status="$1"
  _reason="$2"
  _detail="$3"
  "$PYTHON_BIN" -c 'import json, sys
print(json.dumps({
    "status": sys.argv[1],
    "reason": sys.argv[2],
    "detail": sys.argv[3],
    "expected_vermagic": sys.argv[4],
}, separators=(",", ":"), sort_keys=True))
' "$_status" "$_reason" "$_detail" "$EXPECTED_VERMAGIC"
}

die() {
  printf 'ERROR: %s\n' "$1" >&2
  exit 1
}

strip_trailing_slashes() {
  _s="$1"
  while [ "$_s" != "/" ]; do
    case "$_s" in
      */) _s="${_s%/}" ;;
      *) break ;;
    esac
  done
  printf '%s' "$_s"
}

refuse_symlink() {
  _p="$1"
  _label="$2"
  [ -n "$_p" ] || return 0
  _check=$(strip_trailing_slashes "$_p")
  if [ -L "$_check" ]; then
    die "refusing symlink for $_label: $_p"
  fi
}

refuse_non_regular_file() {
  _nr_p="$1"
  _nr_label="$2"
  [ -n "$_nr_p" ] || return 0
  refuse_symlink "$_nr_p" "$_nr_label"
  _nr_check=$(strip_trailing_slashes "$_nr_p")
  if [ -e "$_nr_check" ] && [ ! -f "$_nr_check" ]; then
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

run_kbuild_module() {
  _log_file="$1"
  _jobs_flag="$2"
  _m_dir="$3"
  "$PYTHON_BIN" - "$MAKE_BIN" "$KERNEL_SRC_ABS" "$BUILD_DIR_ABS" "$CROSS_COMPILE" \
    "$_jobs_flag" "$_m_dir" "$MAKE_ARGS_JSON" "$_log_file" <<'PYEOF'
import json, subprocess, sys

(
    make_bin,
    kernel_src,
    build_dir,
    cross_compile,
    jobs_flag,
    m_dir,
    extra_json,
    log_file,
) = sys.argv[1:9]
extra_args = json.loads(extra_json)

cmd = [make_bin, "-C", kernel_src]
if jobs_flag:
    cmd.append(jobs_flag)
cmd.extend(
    [
        f"O={build_dir}",
        "ARCH=arm64",
        f"CROSS_COMPILE={cross_compile}",
        f"M={m_dir}",
        "CONFIG_PRIMA_WLAN=m",
    ]
)
cmd.extend(extra_args)
cmd.append("modules")

with open(log_file, "wb") as fh:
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
    --build-dir)
      [ $# -ge 2 ] || die "--build-dir requires a directory argument"
      BUILD_DIR="$2"
      shift 2
      ;;
    --out-dir)
      [ $# -ge 2 ] || die "--out-dir requires a directory argument"
      OUT_DIR="$2"
      shift 2
      ;;
    --prima-dir)
      [ $# -ge 2 ] || die "--prima-dir requires a directory argument"
      PRIMA_DIR="$2"
      shift 2
      ;;
    --patch)
      [ $# -ge 2 ] || die "--patch requires a file argument"
      PATCH_FILE="$2"
      shift 2
      ;;
    --expected-vermagic)
      [ $# -ge 2 ] || die "--expected-vermagic requires a value"
      EXPECTED_VERMAGIC="$2"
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
    --modinfo-bin)
      [ $# -ge 2 ] || die "--modinfo-bin requires a path"
      MODINFO_BIN="$2"
      shift 2
      ;;
    --patch-bin)
      [ $# -ge 2 ] || die "--patch-bin requires a path"
      PATCH_BIN="$2"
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
  emit_json_status "STANDBY" "STANDBY_OPT_IN_DISABLED" "Set DECK_LAB_KERNEL_TIER1=1 to run prima .ko build"
  exit 0
fi

# Default to STANDBY when --kernel-src is omitted
if [ -z "$KERNEL_SRC" ]; then
  emit_json_status "STANDBY" "STANDBY_KERNEL_SRC_MISSING" "--kernel-src not provided; defaulting to STANDBY"
  exit 0
fi

refuse_symlink "$KERNEL_SRC" "--kernel-src"
refuse_symlink "$BUILD_DIR" "--build-dir"
refuse_symlink "$OUT_DIR" "--out-dir"
refuse_symlink "$PRIMA_DIR" "--prima-dir"
if [ -n "$PATCH_FILE" ]; then
  refuse_non_regular_file "$PATCH_FILE" "--patch"
fi

if [ ! -d "$KERNEL_SRC" ]; then
  emit_json_status "STANDBY" "STANDBY_KERNEL_SRC_MISSING" "Local kernel checkout not found: $KERNEL_SRC"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if [ -z "$BUILD_DIR" ] || [ ! -d "$BUILD_DIR" ]; then
  emit_json_status "STANDBY" "STANDBY_BUILD_DIR_MISSING" "Tier-1 O= build directory not found: ${BUILD_DIR:-<omitted>}"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if ! command -v "$MAKE_BIN" >/dev/null 2>&1; then
  emit_json_status "STANDBY" "STANDBY_TOOLCHAIN_MISSING" "make binary not found: $MAKE_BIN"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if ! command -v "${CROSS_COMPILE}gcc" >/dev/null 2>&1; then
  emit_json_status "STANDBY" "STANDBY_TOOLCHAIN_MISSING" "cross-compiler not found: ${CROSS_COMPILE}gcc"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if ! command -v "$MODINFO_BIN" >/dev/null 2>&1; then
  emit_json_status "STANDBY" "STANDBY_MODINFO_MISSING" "modinfo binary not found: $MODINFO_BIN"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if [ -n "$PATCH_FILE" ]; then
  [ -f "$PATCH_FILE" ] || die "patch file not found: $PATCH_FILE"
  if ! command -v "$PATCH_BIN" >/dev/null 2>&1; then
    emit_json_status "STANDBY" "STANDBY_PATCH_MISSING" "patch binary not found: $PATCH_BIN"
    [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
    exit 2
  fi
fi

if [ -z "$JOBS" ]; then
  JOBS=$(nproc 2>/dev/null || echo 4)
fi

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

KERNEL_SRC_ABS=$(CDPATH= cd -- "$KERNEL_SRC" && pwd)
BUILD_DIR_ABS=$(CDPATH= cd -- "$BUILD_DIR" && pwd)

if [ -z "$OUT_DIR" ]; then
  OUT_DIR="$BUILD_DIR_ABS/prima_ko_out"
fi
refuse_symlink "$OUT_DIR" "--out-dir"

# Step 1: Validate Tier-1 build tree has CONFIG_MODULES=y, CONFIG_MODVERSIONS=y, and Module.symvers
BUILD_CONFIG="$BUILD_DIR_ABS/.config"
MODULE_SYMVERS="$BUILD_DIR_ABS/Module.symvers"
refuse_non_regular_file "$BUILD_CONFIG" ".config"
refuse_non_regular_file "$MODULE_SYMVERS" "Module.symvers"

[ -f "$BUILD_CONFIG" ] || die "Tier-1 .config not found in --build-dir: $BUILD_CONFIG"
[ -f "$MODULE_SYMVERS" ] || die "Module.symvers not found in --build-dir (run build_tier1.sh first): $MODULE_SYMVERS"

SYMVERS_COUNT=$("$PYTHON_BIN" - "$BUILD_CONFIG" "$MODULE_SYMVERS" <<'PYEOF'
import re, sys
from pathlib import Path

cfg_path = Path(sys.argv[1])
symvers_path = Path(sys.argv[2])

cfg_lines = {line.strip() for line in cfg_path.read_text(encoding="utf-8", errors="replace").splitlines()}
for required in ("CONFIG_MODULES=y", "CONFIG_MODVERSIONS=y"):
    if required not in cfg_lines:
        sys.stderr.write(f"ERROR: Tier-1 build .config missing {required}: {cfg_path}\n")
        sys.exit(1)

sym_re = re.compile(r"^0x[0-9a-fA-F]+\s+\S+\s+\S+")
valid_syms = 0
for line in symvers_path.read_text(encoding="utf-8", errors="replace").splitlines():
    if sym_re.match(line.strip()):
        valid_syms += 1

if valid_syms == 0:
    sys.stderr.write(f"ERROR: Module.symvers contains zero valid CONFIG_MODVERSIONS CRC entries: {symvers_path}\n")
    sys.exit(1)

print(valid_syms)
PYEOF
) || exit 1

# Step 2: Locate prima driver source directory
if [ -n "$PRIMA_DIR" ]; then
  case "$PRIMA_DIR" in
    /*) PRIMA_SRC="$PRIMA_DIR" ;;
    *) PRIMA_SRC="$KERNEL_SRC_ABS/$PRIMA_DIR" ;;
  esac
else
  if [ -d "$KERNEL_SRC_ABS/drivers/staging/prima" ]; then
    PRIMA_SRC="$KERNEL_SRC_ABS/drivers/staging/prima"
  elif [ -d "$KERNEL_SRC_ABS/drivers/net/wireless/prima" ]; then
    PRIMA_SRC="$KERNEL_SRC_ABS/drivers/net/wireless/prima"
  else
    die "prima driver source not found under $KERNEL_SRC_ABS (checked drivers/staging/prima and drivers/net/wireless/prima); pass --prima-dir"
  fi
fi

refuse_symlink "$PRIMA_SRC" "prima source directory"
[ -d "$PRIMA_SRC" ] || die "prima source directory not found: $PRIMA_SRC"
PRIMA_SRC_ABS=$(CDPATH= cd -- "$PRIMA_SRC" && pwd)

# Step 3: Prepare output directories
OUT_DIR_CLEAN=$(strip_trailing_slashes "$OUT_DIR")
if [ "$OUT_DIR_CLEAN" = "/" ]; then
  OUT_LOGS_PATH="/logs"
else
  OUT_LOGS_PATH="$OUT_DIR_CLEAN/logs"
fi
refuse_symlink "$OUT_LOGS_PATH" "logs output directory"
mkdir -p "$OUT_DIR_CLEAN" "$OUT_LOGS_PATH"
OUT_DIR_ABS=$(CDPATH= cd -- "$OUT_DIR_CLEAN" && pwd)
LOG_DIR=$(CDPATH= cd -- "$OUT_LOGS_PATH" && pwd)

BUILD_LOG="$LOG_DIR/build_prima_ko.log"
PATCH_LOG="$LOG_DIR/patch_prima_ko.log"
MANIFEST_PATH="$OUT_DIR_ABS/prima_ko_manifest.json"
OUT_KO_PATH="$OUT_DIR_ABS/wlan.ko"

refuse_non_regular_file "$BUILD_LOG" "build_prima_ko.log"
refuse_non_regular_file "$PATCH_LOG" "patch_prima_ko.log"
refuse_non_regular_file "$MANIFEST_PATH" "prima_ko_manifest.json"
refuse_non_regular_file "$OUT_KO_PATH" "wlan.ko"

# Step 4: Optional patch application on an isolated staged copy (never mutates --kernel-src)
PRIMA_BUILD_SRC="$PRIMA_SRC_ABS"
PATCH_APPLIED=0
PATCH_SHA256=""

if [ -n "$PATCH_FILE" ]; then
  PATCH_ABS=$(CDPATH= cd -- "$(dirname -- "$PATCH_FILE")" && printf '%s/%s' "$(pwd)" "$(basename -- "$PATCH_FILE")")
  PATCH_SHA256=$(sha256_file "$PATCH_ABS")
  STAGE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/prima_ko_stage.XXXXXX")
  PRIMA_BUILD_SRC="$STAGE_DIR/prima"
  cp -R "$PRIMA_SRC_ABS" "$PRIMA_BUILD_SRC"
  set +e
  (cd "$PRIMA_BUILD_SRC" && "$PATCH_BIN" -p1 --batch --forward < "$PATCH_ABS") >"$PATCH_LOG" 2>&1
  PATCH_RC=$?
  set -e
  if [ "$PATCH_RC" -ne 0 ]; then
    die "failed to apply patch ($PATCH_FILE) with RC=$PATCH_RC (see $PATCH_LOG)"
  fi
  PATCH_APPLIED=1
fi

# Step 5: Compile prima wlan.ko against Tier-1 O= build tree
set +e
run_kbuild_module "$BUILD_LOG" "-j$JOBS" "$PRIMA_BUILD_SRC"
BUILD_RC=$?
set -e

if [ "$BUILD_RC" -ne 0 ]; then
  refuse_non_regular_file "$MANIFEST_PATH" "prima_ko_manifest.json"
  MANIFEST_TMP=$(mktemp "$OUT_DIR_ABS/.prima_ko_manifest.json.tmp.XXXXXX")
  RESULT_JSON=$("$PYTHON_BIN" - "$MANIFEST_TMP" "$BUILD_RC" "$BUILD_LOG" "$EXPECTED_VERMAGIC" \
    "$PATCH_APPLIED" "$PATCH_FILE" <<'PYEOF'
import json, sys
from pathlib import Path

manifest_tmp, rc_s, log_path, expected_vm, patch_applied_s, patch_file = sys.argv[1:7]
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
    "expected_vermagic": expected_vm,
    "patch_applied": patch_applied_s == "1",
    "patch_file": patch_file or None,
    "build_log": log_path,
    "diagnostic_tail": log_tail,
}
Path(manifest_tmp).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
PYEOF
  )
  refuse_non_regular_file "$MANIFEST_PATH" "prima_ko_manifest.json"
  atomic_replace_file "$MANIFEST_TMP" "$MANIFEST_PATH" "prima_ko_manifest.json"
  MANIFEST_TMP=""
  printf '%s\n' "$RESULT_JSON"
  exit "$BUILD_RC"
fi

# Step 6: Locate built wlan.ko
BUILT_KO=""
if [ -f "$PRIMA_BUILD_SRC/wlan.ko" ]; then
  BUILT_KO="$PRIMA_BUILD_SRC/wlan.ko"
else
  BUILT_KO=$(find "$PRIMA_BUILD_SRC" -type f -name 'wlan.ko' | head -n 1 || true)
fi
[ -n "$BUILT_KO" ] && [ -f "$BUILT_KO" ] || die "BUILD_RC=0 but wlan.ko not found under $PRIMA_BUILD_SRC"
refuse_symlink "$BUILT_KO" "built wlan.ko"

# Step 7: Validate modinfo vermagic and CONFIG_MODVERSIONS / mod_unload flags
set +e
MODINFO_OUT=$("$MODINFO_BIN" "$BUILT_KO" 2>&1)
MODINFO_RC=$?
set -e
[ "$MODINFO_RC" -eq 0 ] || die "modinfo failed on $BUILT_KO (RC=$MODINFO_RC): $MODINFO_OUT"

MODINFO_JSON=$("$PYTHON_BIN" - "$MODINFO_OUT" "$EXPECTED_VERMAGIC" <<'PYEOF'
import json, sys

modinfo_out, expected_vm = sys.argv[1], sys.argv[2]
vermagic = ""
for raw_line in modinfo_out.splitlines():
    line = raw_line.strip()
    if line.lower().startswith("vermagic:"):
        vermagic = line.split(":", 1)[1].strip()
        break

if not vermagic:
    sys.stderr.write("ERROR: modinfo output missing vermagic field\n")
    sys.exit(1)

tokens = vermagic.split()
release_token = tokens[0] if tokens else ""
if release_token != expected_vm:
    sys.stderr.write(
        f"ERROR: wlan.ko vermagic mismatch: got {release_token!r}, expected {expected_vm!r} (full: {vermagic!r})\n"
    )
    sys.exit(1)

has_modversions = "modversions" in tokens
has_mod_unload = "mod_unload" in tokens
if not has_modversions:
    sys.stderr.write(f"ERROR: wlan.ko vermagic missing CONFIG_MODVERSIONS ('modversions'): {vermagic!r}\n")
    sys.exit(1)
if not has_mod_unload:
    sys.stderr.write(f"ERROR: wlan.ko vermagic missing CONFIG_MODULE_UNLOAD ('mod_unload'): {vermagic!r}\n")
    sys.exit(1)

print(json.dumps({
    "vermagic": vermagic,
    "release": release_token,
    "modversions_verified": has_modversions,
    "mod_unload_verified": has_mod_unload,
}, separators=(",", ":"), sort_keys=True))
PYEOF
) || exit 1

# Step 8: Atomically stage wlan.ko and write prima_ko_manifest.json
refuse_non_regular_file "$OUT_KO_PATH" "wlan.ko"
KO_TMP=$(mktemp "$OUT_DIR_ABS/.wlan.ko.tmp.XXXXXX")
cp "$BUILT_KO" "$KO_TMP"
refuse_non_regular_file "$OUT_KO_PATH" "wlan.ko"
atomic_replace_file "$KO_TMP" "$OUT_KO_PATH" "wlan.ko"
KO_TMP=""

KO_SHA256=$(sha256_file "$OUT_KO_PATH")

refuse_non_regular_file "$MANIFEST_PATH" "prima_ko_manifest.json"
MANIFEST_TMP=$(mktemp "$OUT_DIR_ABS/.prima_ko_manifest.json.tmp.XXXXXX")
RESULT_JSON=$("$PYTHON_BIN" - "$MANIFEST_TMP" "$OUT_KO_PATH" "$KO_SHA256" "$EXPECTED_VERMAGIC" \
  "$MODINFO_JSON" "$SYMVERS_COUNT" "$PATCH_APPLIED" "$PATCH_FILE" "$PATCH_SHA256" \
  "$BUILD_LOG" "$KERNEL_SRC_ABS" "$BUILD_DIR_ABS" <<'PYEOF'
import json, sys
from pathlib import Path

(
    manifest_tmp,
    out_ko,
    ko_sha256,
    expected_vm,
    modinfo_json_s,
    symvers_count_s,
    patch_applied_s,
    patch_file,
    patch_sha256,
    build_log,
    kernel_src,
    build_dir,
) = sys.argv[1:13]

modinfo_data = json.loads(modinfo_json_s)
payload = {
    "status": "PASS",
    "reason": "OK",
    "build_rc": 0,
    "wlan_ko": out_ko,
    "wlan_ko_sha256": ko_sha256,
    "expected_vermagic": expected_vm,
    "vermagic": modinfo_data["vermagic"],
    "modversions_verified": modinfo_data["modversions_verified"],
    "mod_unload_verified": modinfo_data["mod_unload_verified"],
    "symvers_count": int(symvers_count_s),
    "patch_applied": patch_applied_s == "1",
    "patch_file": patch_file or None,
    "patch_sha256": patch_sha256 or None,
    "kernel_src": kernel_src,
    "build_dir": build_dir,
    "build_log": build_log,
}
Path(manifest_tmp).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
PYEOF
)
refuse_non_regular_file "$MANIFEST_PATH" "prima_ko_manifest.json"
atomic_replace_file "$MANIFEST_TMP" "$MANIFEST_PATH" "prima_ko_manifest.json"
MANIFEST_TMP=""
printf '%s\n' "$RESULT_JSON"
