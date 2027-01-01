#!/bin/sh
# gate3_module_probe.sh - Opt-in POSIX shell Gate 3 live .ko load/unload probe for TB-X704V.
#
# Verifies a single .ko module's ELF .modinfo vermagic against /proc/version,
# inspects /proc/modules and /sys/fs/pstore, and executes a clean insmod/rmmod
# cycle when --execute is explicitly passed.
#
# Defaults to dry-run mode (--dry-run) unless --execute is passed, matching
# rollback_boot.sh.
#
# Guardrails:
# - Requires explicit opt-in: DECK_LAB_KERNEL_TIER1=1
# - OFFLINE-FIRST: POSIX shell + Python 3 stdlib only; zero network calls.
# - ZERO-MOCK: emits STANDBY when opt-in is disabled or /proc files or
#   insmod/rmmod binaries are absent.
# - SELF-HEALING: refuses symlinks and fails closed on vermagic mismatch,
#   non-clean pstore, already-loaded module, or insmod/rmmod failure.

set -eu

KO_PATH=""
MODULE_NAME=""
PROC_VERSION="/proc/version"
PROC_MODULES="/proc/modules"
PSTORE_DIR="/sys/fs/pstore"
INSMOD_BIN=""
RMMOD_BIN=""
PYTHON_BIN="python3"
EXECUTE=0
ALLOW_STANDBY=0

usage() {
  cat >&2 <<'EOF'
Usage: DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/gate3_module_probe.sh \
         --ko <path.ko> [options]

Options:
  --ko <path>            Path to a single .ko kernel module file (required)
  --module-name <name>   Kernel module name for /proc/modules and rmmod
                         (default: derived from .ko filename, '-' normalized to '_')
  --proc-version <path>  Path to /proc/version (default: /proc/version)
  --proc-modules <path>  Path to /proc/modules (default: /proc/modules)
  --pstore-dir <dir>     Path to /sys/fs/pstore (default: /sys/fs/pstore)
  --insmod-bin <path>    Path to insmod binary (default: insmod on PATH)
  --rmmod-bin <path>     Path to rmmod binary (default: rmmod on PATH)
  --python-bin <path>    Python 3 binary (default: python3)
  --dry-run              Verify vermagic, /proc/modules, and pstore without loading (default)
  --execute              Execute insmod and rmmod cycle after preflight checks pass
  --allow-standby        Exit 0 when STANDBY due to missing /proc files or insmod/rmmod
  -h, --help             Show this help message
EOF
}

emit_json_status() {
  _status="$1"
  _reason="$2"
  _detail="$3"
  printf '{"status":"%s","reason":"%s","detail":"%s"}\n' "$_status" "$_reason" "$_detail"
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

resolve_executable_path() {
  _p="$1"
  [ -n "$_p" ] || return 1
  if command -v readlink >/dev/null 2>&1; then
    _resolved=$(readlink -f -- "$_p" 2>/dev/null || true)
    if [ -n "$_resolved" ]; then
      printf '%s\n' "$_resolved"
      return 0
    fi
  fi
  if command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    _resolved=$("$PYTHON_BIN" -c 'import os, sys; print(os.path.realpath(sys.argv[1]))' "$_p" 2>/dev/null || true)
    if [ -n "$_resolved" ]; then
      printf '%s\n' "$_resolved"
      return 0
    fi
  fi
  return 1
}

inspect_module_loaded() {
  _mod_file="$1"
  _mod_name="$2"
  "$PYTHON_BIN" - "$_mod_file" "$_mod_name" <<'PYEOF'
import sys
from pathlib import Path

mod_file, target = sys.argv[1], sys.argv[2]
target_norm = target.replace("-", "_")
loaded = False
for line in Path(mod_file).read_text(encoding="utf-8", errors="replace").splitlines():
    parts = line.strip().split()
    if parts and parts[0].replace("-", "_") == target_norm:
        loaded = True
        break
print("1" if loaded else "0")
PYEOF
}

inspect_pstore_artifacts() {
  _ps_dir="$1"
  "$PYTHON_BIN" - "$_ps_dir" <<'PYEOF'
import json, os, sys

ps_dir = sys.argv[1]
if not os.path.isdir(ps_dir):
    print(json.dumps({"present": False, "clean": True, "crash_artifacts": []}))
    sys.exit(0)
artifacts = sorted(
    name for name in os.listdir(ps_dir)
    if name.startswith("console-ramoops") or name.startswith("dmesg-ramoops")
)
print(json.dumps({"present": True, "clean": len(artifacts) == 0, "crash_artifacts": artifacts}))
PYEOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --ko)
      [ $# -ge 2 ] || die "--ko requires a .ko file path"
      KO_PATH="$2"
      shift 2
      ;;
    --module-name)
      [ $# -ge 2 ] || die "--module-name requires a value"
      MODULE_NAME="$2"
      shift 2
      ;;
    --proc-version)
      [ $# -ge 2 ] || die "--proc-version requires a path"
      PROC_VERSION="$2"
      shift 2
      ;;
    --proc-modules)
      [ $# -ge 2 ] || die "--proc-modules requires a path"
      PROC_MODULES="$2"
      shift 2
      ;;
    --pstore-dir)
      [ $# -ge 2 ] || die "--pstore-dir requires a directory"
      PSTORE_DIR="$2"
      shift 2
      ;;
    --insmod-bin)
      [ $# -ge 2 ] || die "--insmod-bin requires a path"
      INSMOD_BIN="$2"
      shift 2
      ;;
    --rmmod-bin)
      [ $# -ge 2 ] || die "--rmmod-bin requires a path"
      RMMOD_BIN="$2"
      shift 2
      ;;
    --python-bin)
      [ $# -ge 2 ] || die "--python-bin requires a path"
      PYTHON_BIN="$2"
      shift 2
      ;;
    --dry-run)
      EXECUTE=0
      shift 1
      ;;
    --execute)
      EXECUTE=1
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
  emit_json_status "STANDBY" "STANDBY_OPT_IN_DISABLED" "Set DECK_LAB_KERNEL_TIER1=1 to run Gate 3 module probe"
  exit 0
fi

[ -n "$KO_PATH" ] || { usage; die "--ko is required"; }

refuse_non_regular_file "$KO_PATH" "--ko"
refuse_non_regular_file "$PROC_VERSION" "--proc-version"
refuse_non_regular_file "$PROC_MODULES" "--proc-modules"
refuse_symlink "$PSTORE_DIR" "--pstore-dir"

[ -f "$KO_PATH" ] || die "module file not found: $KO_PATH"

if [ ! -f "$PROC_VERSION" ]; then
  emit_json_status "STANDBY" "STANDBY_PROC_VERSION_MISSING" "proc version file not found: $PROC_VERSION"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if [ ! -f "$PROC_MODULES" ]; then
  emit_json_status "STANDBY" "STANDBY_PROC_MODULES_MISSING" "proc modules file not found: $PROC_MODULES"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  emit_json_status "STANDBY" "STANDBY_PYTHON_MISSING" "python3 binary not found: $PYTHON_BIN"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

KO_PATH_ABS=$("$PYTHON_BIN" -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$KO_PATH")
if [ -z "$MODULE_NAME" ]; then
  _base=$(basename -- "$KO_PATH_ABS")
  _base="${_base%.ko}"
  MODULE_NAME=$(printf '%s' "$_base" | tr '-' '_')
fi
[ -n "$MODULE_NAME" ] || die "could not derive module name from $KO_PATH"

# Verify ELF .modinfo vermagic against /proc/version
set +e
VERMAGIC_JSON=$("$PYTHON_BIN" - "$KO_PATH_ABS" "$PROC_VERSION" <<'PYEOF'
import json, re, struct, sys
from pathlib import Path

ko_path, proc_version_path = sys.argv[1], sys.argv[2]

proc_text = Path(proc_version_path).read_text(encoding="utf-8", errors="replace").strip()
m = re.match(r"^Linux\s+version\s+(\S+)", proc_text)
proc_release = m.group(1) if m else None


def read_elf_vermagic(path_str: str):
    data = Path(path_str).read_bytes()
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
        return fields[0], fields[4], fields[5]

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


ko_vermagic, ko_err = read_elf_vermagic(ko_path)
ko_release = ko_vermagic.split()[0] if ko_vermagic else None
matched = bool(proc_release and ko_err is None and ko_release == proc_release)

print(json.dumps({
    "proc_version_release": proc_release,
    "ko_vermagic": ko_vermagic,
    "ko_vermagic_release": ko_release,
    "vermagic_match": matched,
    "error": ko_err if ko_err else (None if proc_release else "UNPARSEABLE_PROC_VERSION"),
}, separators=(",", ":"), sort_keys=True))
sys.exit(0 if matched else 1)
PYEOF
)
VERMAGIC_RC=$?
set -e

PSTORE_BEFORE_JSON=$(inspect_pstore_artifacts "$PSTORE_DIR")
LOADED_BEFORE=$(inspect_module_loaded "$PROC_MODULES" "$MODULE_NAME")

if [ "$VERMAGIC_RC" -ne 0 ]; then
  "$PYTHON_BIN" - "$KO_PATH_ABS" "$MODULE_NAME" "$VERMAGIC_JSON" "$LOADED_BEFORE" "$PSTORE_BEFORE_JSON" <<'PYEOF'
import json, sys
ko_path, mod_name, vm_str, loaded_b, ps_str = sys.argv[1:6]
vm = json.loads(vm_str)
ps = json.loads(ps_str)
print(json.dumps({
    "status": "FAIL",
    "reason": "VERMAGIC_MISMATCH",
    "executed": False,
    "ko_path": ko_path,
    "module_name": mod_name,
    "proc_version_release": vm["proc_version_release"],
    "ko_vermagic": vm["ko_vermagic"],
    "ko_vermagic_release": vm["ko_vermagic_release"],
    "vermagic_match": False,
    "error": vm["error"],
    "loaded_before": loaded_b == "1",
    "pstore": ps,
}, separators=(",", ":"), sort_keys=True))
PYEOF
  exit 1
fi

PSTORE_CLEAN_BEFORE=$("$PYTHON_BIN" -c 'import json,sys; print("1" if json.loads(sys.argv[1])["clean"] else "0")' "$PSTORE_BEFORE_JSON")
if [ "$PSTORE_CLEAN_BEFORE" -ne 1 ]; then
  "$PYTHON_BIN" - "$KO_PATH_ABS" "$MODULE_NAME" "$VERMAGIC_JSON" "$LOADED_BEFORE" "$PSTORE_BEFORE_JSON" <<'PYEOF'
import json, sys
ko_path, mod_name, vm_str, loaded_b, ps_str = sys.argv[1:6]
vm = json.loads(vm_str)
ps = json.loads(ps_str)
print(json.dumps({
    "status": "FAIL",
    "reason": "PSTORE_CRASH_ARTIFACTS",
    "executed": False,
    "ko_path": ko_path,
    "module_name": mod_name,
    "proc_version_release": vm["proc_version_release"],
    "ko_vermagic": vm["ko_vermagic"],
    "vermagic_match": True,
    "loaded_before": loaded_b == "1",
    "pstore": ps,
}, separators=(",", ":"), sort_keys=True))
PYEOF
  exit 1
fi

# Default safe dry-run mode
if [ "$EXECUTE" -eq 0 ]; then
  "$PYTHON_BIN" - "$KO_PATH_ABS" "$MODULE_NAME" "$VERMAGIC_JSON" "$LOADED_BEFORE" "$PSTORE_BEFORE_JSON" <<'PYEOF'
import json, sys
ko_path, mod_name, vm_str, loaded_b, ps_str = sys.argv[1:6]
vm = json.loads(vm_str)
ps = json.loads(ps_str)
print(json.dumps({
    "status": "DRY_RUN_PASS",
    "reason": "VERMAGIC_VERIFIED",
    "executed": False,
    "ko_path": ko_path,
    "module_name": mod_name,
    "proc_version_release": vm["proc_version_release"],
    "ko_vermagic": vm["ko_vermagic"],
    "vermagic_match": True,
    "loaded_before": loaded_b == "1",
    "pstore": ps,
    "planned_commands": [f"insmod {ko_path}", f"rmmod {mod_name}"],
}, separators=(",", ":"), sort_keys=True))
PYEOF
  exit 0
fi

# --execute mode: verify insmod and rmmod binaries exist
if [ -z "$INSMOD_BIN" ]; then
  INSMOD_BIN=$(command -v insmod 2>/dev/null || true)
fi
if [ -z "$RMMOD_BIN" ]; then
  RMMOD_BIN=$(command -v rmmod 2>/dev/null || true)
fi

INSMOD_BIN_ABS=$(resolve_executable_path "$INSMOD_BIN" || true)
RMMOD_BIN_ABS=$(resolve_executable_path "$RMMOD_BIN" || true)

if [ -z "$INSMOD_BIN_ABS" ] || [ ! -f "$INSMOD_BIN_ABS" ] || [ ! -x "$INSMOD_BIN_ABS" ]; then
  emit_json_status "STANDBY" "STANDBY_KMOD_BIN_MISSING" "insmod executable not found"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if [ -z "$RMMOD_BIN_ABS" ] || [ ! -f "$RMMOD_BIN_ABS" ] || [ ! -x "$RMMOD_BIN_ABS" ]; then
  emit_json_status "STANDBY" "STANDBY_KMOD_BIN_MISSING" "rmmod executable not found"
  [ "$ALLOW_STANDBY" -eq 1 ] && exit 0
  exit 2
fi

if [ "$LOADED_BEFORE" = "1" ]; then
  "$PYTHON_BIN" - "$KO_PATH_ABS" "$MODULE_NAME" "$VERMAGIC_JSON" "$PSTORE_BEFORE_JSON" <<'PYEOF'
import json, sys
ko_path, mod_name, vm_str, ps_str = sys.argv[1:5]
vm = json.loads(vm_str)
ps = json.loads(ps_str)
print(json.dumps({
    "status": "FAIL",
    "reason": "MODULE_ALREADY_LOADED",
    "executed": False,
    "ko_path": ko_path,
    "module_name": mod_name,
    "proc_version_release": vm["proc_version_release"],
    "ko_vermagic": vm["ko_vermagic"],
    "vermagic_match": True,
    "loaded_before": True,
    "pstore": ps,
}, separators=(",", ":"), sort_keys=True))
PYEOF
  exit 1
fi

set +e
"$INSMOD_BIN_ABS" "$KO_PATH_ABS"
INSMOD_RC=$?
set -e
if [ "$INSMOD_RC" -ne 0 ]; then
  PSTORE_AFTER_JSON=$(inspect_pstore_artifacts "$PSTORE_DIR")
  "$PYTHON_BIN" - "$KO_PATH_ABS" "$MODULE_NAME" "$VERMAGIC_JSON" "$INSMOD_RC" "$PSTORE_AFTER_JSON" <<'PYEOF'
import json, sys
ko_path, mod_name, vm_str, rc_s, ps_str = sys.argv[1:6]
vm = json.loads(vm_str)
ps = json.loads(ps_str)
print(json.dumps({
    "status": "FAIL",
    "reason": "INSMOD_FAILED",
    "executed": True,
    "insmod_rc": int(rc_s),
    "ko_path": ko_path,
    "module_name": mod_name,
    "proc_version_release": vm["proc_version_release"],
    "ko_vermagic": vm["ko_vermagic"],
    "vermagic_match": True,
    "loaded_before": False,
    "loaded_after_insmod": False,
    "pstore": ps,
}, separators=(",", ":"), sort_keys=True))
PYEOF
  exit 1
fi

LOADED_AFTER_INSMOD=$(inspect_module_loaded "$PROC_MODULES" "$MODULE_NAME")

set +e
"$RMMOD_BIN_ABS" "$MODULE_NAME"
RMMOD_RC=$?
set -e

LOADED_AFTER_RMMOD=$(inspect_module_loaded "$PROC_MODULES" "$MODULE_NAME")
PSTORE_AFTER_JSON=$(inspect_pstore_artifacts "$PSTORE_DIR")

"$PYTHON_BIN" - "$KO_PATH_ABS" "$MODULE_NAME" "$VERMAGIC_JSON" "$INSMOD_RC" "$RMMOD_RC" \
  "$LOADED_AFTER_INSMOD" "$LOADED_AFTER_RMMOD" "$PSTORE_AFTER_JSON" <<'PYEOF'
import json, sys

(
    ko_path,
    mod_name,
    vm_str,
    insmod_rc_s,
    rmmod_rc_s,
    loaded_insmod_s,
    loaded_rmmod_s,
    ps_str,
) = sys.argv[1:9]

vm = json.loads(vm_str)
ps = json.loads(ps_str)
insmod_rc = int(insmod_rc_s)
rmmod_rc = int(rmmod_rc_s)
loaded_after_insmod = loaded_insmod_s == "1"
loaded_after_rmmod = loaded_rmmod_s == "1"

reason = "OK"
if not loaded_after_insmod:
    reason = "MODULE_NOT_IN_PROC_MODULES"
elif rmmod_rc != 0:
    reason = "RMMOD_FAILED"
elif loaded_after_rmmod:
    reason = "MODULE_STILL_LOADED_AFTER_RMMOD"
elif not ps["clean"]:
    reason = "PSTORE_CRASH_ARTIFACTS"

ok = reason == "OK"
print(json.dumps({
    "status": "PASS" if ok else "FAIL",
    "reason": reason,
    "executed": True,
    "insmod_rc": insmod_rc,
    "rmmod_rc": rmmod_rc,
    "ko_path": ko_path,
    "module_name": mod_name,
    "proc_version_release": vm["proc_version_release"],
    "ko_vermagic": vm["ko_vermagic"],
    "vermagic_match": True,
    "loaded_before": False,
    "loaded_after_insmod": loaded_after_insmod,
    "loaded_after_rmmod": loaded_after_rmmod,
    "pstore": ps,
}, separators=(",", ":"), sort_keys=True))
sys.exit(0 if ok else 1)
PYEOF
