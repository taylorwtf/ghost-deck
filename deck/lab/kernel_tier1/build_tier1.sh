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
MODINFO_PY="$SCRIPT_DIR/modinfo.py"
FRAGMENT_PATH="$SCRIPT_DIR/tier1.fragment"

KERNEL_SRC=""
OUT_DIR=""
DEFCONFIG="lineageos_tbx704_defconfig"
EXPECTED_COMMIT="f21bb40e154a"
EXPECTED_VERMAGIC="3.18.140-lineageos-gf21bb40e154a"
CROSS_COMPILE="aarch64-linux-gnu-"
JOBS=""
MAKE_BIN="make"
GIT_BIN="git"
PYTHON_BIN="python3"
EXTRA_MAKE_ARGS=""
ALLOW_STANDBY=0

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
  --expected-vermagic <s>  Expected .ko vermagic release (default: 3.18.140-lineageos-gf21bb40e154a)
  --cross-compile <prefix> Cross-compiler prefix (default: aarch64-linux-gnu-)
  --jobs <n>               Parallel make jobs (default: nproc or 4)
  --make-bin <path>        Make binary (default: make)
  --git-bin <path>         Git binary (default: git)
  --python-bin <path>      Python 3 binary (default: python3)
  --extra-make-args <str>  Optional extra make arguments (e.g. gcc-14 wall flags)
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
  if [ -L "$_p" ]; then
    die "refusing symlink for $_label: $_p"
  fi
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

[ -f "$FRAGMENT_PATH" ] || die "Kconfig fragment not found: $FRAGMENT_PATH"
[ -f "$KCONFIG_PY" ] || die "missing kconfig validator: $KCONFIG_PY"
[ -f "$DTB_VERIFY_PY" ] || die "missing DTB verifier: $DTB_VERIFY_PY"
[ -f "$MODINFO_PY" ] || die "missing modinfo verifier: $MODINFO_PY"

if [ -z "$JOBS" ]; then
  JOBS=$(nproc 2>/dev/null || echo 4)
fi

# Step 1: Verify pinned commit f21bb40e154a (offline local git check)
ACTUAL_COMMIT=$("$GIT_BIN" -C "$KERNEL_SRC" rev-parse HEAD 2>/dev/null || true)
[ -n "$ACTUAL_COMMIT" ] || die "failed to read git HEAD from $KERNEL_SRC"
case "$ACTUAL_COMMIT" in
  "$EXPECTED_COMMIT"*)
    ;;
  *)
    die "kernel checkout HEAD ($ACTUAL_COMMIT) does not match pinned commit ($EXPECTED_COMMIT)"
    ;;
esac

# Step 2: Validate Tier-1 Kconfig fragment before touching build tree
"$PYTHON_BIN" "$KCONFIG_PY" --fragment "$FRAGMENT_PATH" --compact >/dev/null || \
  die "Tier-1 Kconfig fragment validation failed: $FRAGMENT_PATH"

mkdir -p "$OUT_DIR/build" "$OUT_DIR/logs"
BUILD_DIR=$(CDPATH= cd -- "$OUT_DIR/build" && pwd)
LOG_DIR=$(CDPATH= cd -- "$OUT_DIR/logs" && pwd)
OUT_DIR_ABS=$(CDPATH= cd -- "$OUT_DIR" && pwd)
KERNEL_SRC_ABS=$(CDPATH= cd -- "$KERNEL_SRC" && pwd)

DEFCONFIG_LOG="$LOG_DIR/defconfig.log"
BUILD_LOG="$LOG_DIR/build.log"
MANIFEST_PATH="$OUT_DIR_ABS/build_manifest.json"
KO_MANIFEST_PATH="$OUT_DIR_ABS/modules.manifest"

# Step 3: Apply pinned defconfig
set +e
"$MAKE_BIN" -C "$KERNEL_SRC_ABS" O="$BUILD_DIR" ARCH=arm64 CROSS_COMPILE="$CROSS_COMPILE" \
  "$DEFCONFIG" >"$DEFCONFIG_LOG" 2>&1
DEFCONFIG_RC=$?
set -e
if [ "$DEFCONFIG_RC" -ne 0 ]; then
  printf '{"status":"FAIL","reason":"DEFCONFIG_FAILED","build_rc":%d,"log":"%s"}\n' \
    "$DEFCONFIG_RC" "$DEFCONFIG_LOG"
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
"$MAKE_BIN" -C "$KERNEL_SRC_ABS" O="$BUILD_DIR" ARCH=arm64 CROSS_COMPILE="$CROSS_COMPILE" \
  olddefconfig >>"$DEFCONFIG_LOG" 2>&1
OLDDEF_RC=$?
set -e
[ "$OLDDEF_RC" -eq 0 ] || die "olddefconfig failed with RC=$OLDDEF_RC (see $DEFCONFIG_LOG)"

# Re-validate merged .config to confirm all six Tier-1 flags survived olddefconfig
"$PYTHON_BIN" "$KCONFIG_PY" --fragment "$BUILD_DIR/.config" --compact >/dev/null || \
  die "merged .config failed Tier-1 Kconfig validation: $BUILD_DIR/.config"

# Step 5: Build Image.gz-dtb and in-tree modules, capturing full diagnostics & BUILD_RC
set +e
if [ -n "$EXTRA_MAKE_ARGS" ]; then
  # shellcheck disable=SC2086
  "$MAKE_BIN" -C "$KERNEL_SRC_ABS" -j"$JOBS" O="$BUILD_DIR" ARCH=arm64 \
    CROSS_COMPILE="$CROSS_COMPILE" $EXTRA_MAKE_ARGS Image.gz-dtb modules >"$BUILD_LOG" 2>&1
  BUILD_RC=$?
else
  "$MAKE_BIN" -C "$KERNEL_SRC_ABS" -j"$JOBS" O="$BUILD_DIR" ARCH=arm64 \
    CROSS_COMPILE="$CROSS_COMPILE" Image.gz-dtb modules >"$BUILD_LOG" 2>&1
  BUILD_RC=$?
fi
set -e

if [ "$BUILD_RC" -ne 0 ]; then
  "$PYTHON_BIN" - "$MANIFEST_PATH" "$ACTUAL_COMMIT" "$DEFCONFIG" "$BUILD_RC" "$BUILD_LOG" <<'PYEOF'
import json, sys
from pathlib import Path
manifest_path, commit, defconfig, rc_s, log_path = sys.argv[1:6]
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
    "defconfig": defconfig,
    "build_log": log_path,
    "diagnostic_tail": log_tail,
}
Path(manifest_path).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
PYEOF
  exit "$BUILD_RC"
fi

IMAGE_GZ_DTB="$BUILD_DIR/arch/arm64/boot/Image.gz-dtb"
STANDALONE_DTB="$BUILD_DIR/arch/arm64/boot/dts/qcom/tbx704-msm8953-qrd.dtb"

[ -f "$IMAGE_GZ_DTB" ] || die "BUILD_RC=0 but Image.gz-dtb missing: $IMAGE_GZ_DTB"

# Step 6: Verify exact 252,059-byte DTB inside Image.gz-dtb (and standalone DTB if present)
if [ -f "$STANDALONE_DTB" ]; then
  DTB_JSON=$("$PYTHON_BIN" "$DTB_VERIFY_PY" --image "$IMAGE_GZ_DTB" --dtb "$STANDALONE_DTB" --compact) || \
    die "DTB verification failed for $IMAGE_GZ_DTB"
else
  DTB_JSON=$("$PYTHON_BIN" "$DTB_VERIFY_PY" --image "$IMAGE_GZ_DTB" --compact) || \
    die "DTB verification failed for $IMAGE_GZ_DTB"
fi

# Step 7: Archive Module.symvers and compute SHA-256 (fail closed if missing)
BUILD_SYMVERS="$BUILD_DIR/Module.symvers"
ARCHIVED_SYMVERS="$OUT_DIR_ABS/Module.symvers"
IMAGE_SHA256=$(sha256_file "$IMAGE_GZ_DTB")

if [ -L "$BUILD_SYMVERS" ] || [ ! -f "$BUILD_SYMVERS" ]; then
  "$PYTHON_BIN" - "$MANIFEST_PATH" "$ACTUAL_COMMIT" "$DEFCONFIG" "$CROSS_COMPILE" \
    "$IMAGE_GZ_DTB" "$IMAGE_SHA256" "$BUILD_LOG" "$DTB_JSON" "$EXPECTED_VERMAGIC" <<'PYEOF'
import json, sys
from pathlib import Path
(
    manifest_path,
    commit,
    defconfig,
    cross_compile,
    image_path,
    image_sha256,
    build_log,
    dtb_json_str,
    expected_vermagic,
) = sys.argv[1:10]
payload = {
    "status": "FAIL",
    "reason": "MODULE_SYMVERS_MISSING",
    "build_rc": 0,
    "commit": commit,
    "defconfig": defconfig,
    "cross_compile": cross_compile,
    "image_gz_dtb": image_path,
    "image_gz_dtb_sha256": image_sha256,
    "dtb_verification": json.loads(dtb_json_str),
    "expected_vermagic": expected_vermagic,
    "vermagic_all_match": False,
    "ko_count": 0,
    "ko_artifacts": [],
    "ko_modules": [],
    "module_symvers": None,
    "build_log": build_log,
}
Path(manifest_path).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
PYEOF
  exit 1
fi

refuse_symlink "$ARCHIVED_SYMVERS" "archived Module.symvers"
cp "$BUILD_SYMVERS" "$ARCHIVED_SYMVERS"
SYMVERS_SHA256=$(sha256_file "$ARCHIVED_SYMVERS")
SYMVERS_SIZE=$(wc -c < "$ARCHIVED_SYMVERS" | tr -d '[:space:]')

# Step 8: Run make modules_install into staged output directory
MODULES_STAGE_DIR="$OUT_DIR_ABS/modules_stage"
refuse_symlink "$MODULES_STAGE_DIR" "modules_stage"
rm -rf "$MODULES_STAGE_DIR"
mkdir -p "$MODULES_STAGE_DIR"

set +e
if [ -n "$EXTRA_MAKE_ARGS" ]; then
  # shellcheck disable=SC2086
  "$MAKE_BIN" -C "$KERNEL_SRC_ABS" O="$BUILD_DIR" ARCH=arm64 \
    CROSS_COMPILE="$CROSS_COMPILE" $EXTRA_MAKE_ARGS \
    INSTALL_MOD_PATH="$MODULES_STAGE_DIR" modules_install >>"$BUILD_LOG" 2>&1
  MODINST_RC=$?
else
  "$MAKE_BIN" -C "$KERNEL_SRC_ABS" O="$BUILD_DIR" ARCH=arm64 \
    CROSS_COMPILE="$CROSS_COMPILE" \
    INSTALL_MOD_PATH="$MODULES_STAGE_DIR" modules_install >>"$BUILD_LOG" 2>&1
  MODINST_RC=$?
fi
set -e

if [ "$MODINST_RC" -ne 0 ]; then
  "$PYTHON_BIN" - "$MANIFEST_PATH" "$ACTUAL_COMMIT" "$DEFCONFIG" "$MODINST_RC" "$BUILD_LOG" <<'PYEOF'
import json, sys
from pathlib import Path
manifest_path, commit, defconfig, rc_s, log_path = sys.argv[1:6]
payload = {
    "status": "FAIL",
    "reason": "MODULES_INSTALL_FAILED",
    "build_rc": int(rc_s),
    "commit": commit,
    "defconfig": defconfig,
    "build_log": log_path,
}
Path(manifest_path).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
PYEOF
  exit "$MODINST_RC"
fi

# Step 9: Inspect staged .ko modules (SHA-256 + ELF .modinfo vermagic) and fail closed
# if ko_count == 0 or any .ko has mismatched/missing vermagic.
set +e
MODINFO_JSON=$("$PYTHON_BIN" "$MODINFO_PY" --stage-dir "$MODULES_STAGE_DIR" \
  --expected-vermagic "$EXPECTED_VERMAGIC" --compact)
MODINFO_RC=$?
set -e

STAGED_SHA256_PATH="$MODULES_STAGE_DIR/modules.sha256"

set +e
"$PYTHON_BIN" - "$MANIFEST_PATH" "$ACTUAL_COMMIT" "$DEFCONFIG" "$CROSS_COMPILE" \
  "$IMAGE_GZ_DTB" "$IMAGE_SHA256" "$KO_MANIFEST_PATH" "$STAGED_SHA256_PATH" \
  "$MODULES_STAGE_DIR" "$ARCHIVED_SYMVERS" "$SYMVERS_SHA256" "$SYMVERS_SIZE" \
  "$BUILD_LOG" "$DTB_JSON" "$MODINFO_JSON" "$EXPECTED_VERMAGIC" <<'PYEOF'
import json, sys
from pathlib import Path

(
    manifest_path,
    commit,
    defconfig,
    cross_compile,
    image_path,
    image_sha256,
    ko_manifest_path,
    staged_sha256_path,
    modules_stage_dir,
    archived_symvers,
    symvers_sha256,
    symvers_size,
    build_log,
    dtb_json_str,
    modinfo_json_str,
    expected_vermagic,
) = sys.argv[1:17]

modinfo = json.loads(modinfo_json_str)
ko_modules = modinfo.get("ko_modules", [])
ko_artifacts = [m["rel_path"] for m in ko_modules]
ko_count = int(modinfo.get("ko_count", 0))
vermagic_all_match = bool(modinfo.get("vermagic_all_match", False))
mod_ok = bool(modinfo.get("ok", False)) and ko_count > 0 and vermagic_all_match

# Write plain lists & sha256sum-compatible manifest for staged .ko files
Path(ko_manifest_path).write_text(
    "".join(f"{rel}\n" for rel in ko_artifacts),
    encoding="utf-8",
)
Path(staged_sha256_path).write_text(
    "".join(
        f"{m['sha256']}  {m['rel_path']}\n"
        for m in ko_modules
        if m.get("sha256")
    ),
    encoding="utf-8",
)

status = "PASS" if mod_ok else "FAIL"
reason = "OK" if mod_ok else str(modinfo.get("reason") or "MODULE_VERIFICATION_FAILED")

payload = {
    "status": status,
    "reason": reason,
    "build_rc": 0,
    "commit": commit,
    "defconfig": defconfig,
    "cross_compile": cross_compile,
    "image_gz_dtb": image_path,
    "image_gz_dtb_sha256": image_sha256,
    "dtb_verification": json.loads(dtb_json_str),
    "expected_vermagic": expected_vermagic,
    "vermagic_all_match": vermagic_all_match,
    "modules_stage_dir": modules_stage_dir,
    "modules_sha256_manifest": staged_sha256_path,
    "ko_count": ko_count,
    "ko_artifacts": ko_artifacts,
    "ko_modules": [
        {
            "rel_path": m["rel_path"],
            "module_name": m.get("module_name"),
            "sha256": m.get("sha256"),
            "size_bytes": m.get("size_bytes"),
            "vermagic": m.get("vermagic"),
            "vermagic_release": m.get("vermagic_release"),
            "vermagic_match": bool(m.get("vermagic_match", False)),
            "error": m.get("error"),
        }
        for m in ko_modules
    ],
    "module_errors": list(modinfo.get("errors", [])),
    "module_symvers": {
        "path": archived_symvers,
        "sha256": symvers_sha256,
        "size_bytes": int(symvers_size),
    },
    "build_log": build_log,
}
Path(manifest_path).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
sys.exit(0 if mod_ok else 1)
PYEOF
FINAL_RC=$?
if [ "$MODINFO_RC" -ne 0 ] || [ "$FINAL_RC" -ne 0 ]; then
  exit 1
fi
