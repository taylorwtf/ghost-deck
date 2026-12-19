#!/system/bin/sh
# POSIX shell helper for two-stage USB gadget probe from Android root shell
# when /sys is not bind-mounted into the Ubuntu chroot (boot/99-deck.sh:L482-L539).
#
# Stage 1 (default, zero sysfs writes):
#   sh deck/lab/usb_gadget_probe/android_probe.sh
#
# Stage 2 (opt-in with deadman-switch rollback):
#   DECK_LAB_USB_GADGET_PROBE=1 sh deck/lab/usb_gadget_probe/android_probe.sh \
#     --profile rndis,adb,acm --duration 30

set -u

SYSFS_ROOT="/sys/class/android_usb/android0"
REPORT_PATH="/data/adb/edge-core/usb_gadget_lab_report.json"
LOCKFILE="/data/adb/edge-core/usb_gadget_lab.lock"
PROC_ROOT="/proc"
PROFILE=""
DURATION=30
MAX_DURATION=120

while [ "$#" -gt 0 ]; do
  case "$1" in
    --sysfs-root)
      SYSFS_ROOT="$2"
      shift 2
      ;;
    --report-path)
      REPORT_PATH="$2"
      shift 2
      ;;
    --lockfile)
      LOCKFILE="$2"
      shift 2
      ;;
    --proc-root)
      PROC_ROOT="$2"
      shift 2
      ;;
    --profile)
      PROFILE="$2"
      shift 2
      ;;
    --duration)
      DURATION="$2"
      shift 2
      ;;
    -h|--help)
      echo "Usage: $0 [--profile <allowlisted>] [--duration <1..120>] [--sysfs-root <dir>] [--report-path <file>] [--lockfile <file>]"
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

json_escape() {
  printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g' | tr -d '\r\n'
}

read_attr() {
  _f="$1"
  if [ -r "$_f" ]; then
    tr -d '\r\n' < "$_f" 2>/dev/null || true
  fi
}

write_atomic_report() {
  _json="$1"
  _dir=$(dirname "$REPORT_PATH")
  if [ -n "$_dir" ] && [ ! -d "$_dir" ]; then
    mkdir -p "$_dir" 2>/dev/null || true
  fi
  _tmp="${REPORT_PATH}.tmp.$$"
  if printf '%s\n' "$_json" > "$_tmp" 2>/dev/null; then
    mv -f "$_tmp" "$REPORT_PATH" 2>/dev/null || rm -f "$_tmp"
  fi
  printf '%s\n' "$_json"
}

is_profile_allowed() {
  case "$1" in
    rndis,adb|rndis,adb,acm|rndis,adb,mass_storage|rndis,adb,serial|rndis,adb,gps|mtp,adb|mtp,adb,acm)
      return 0
      ;;
    *)
      return 1
      ;;
  esac
}

# Stage 1: strictly read-only inventory (zero sysfs writes).
TS=$(date -u +"%Y-%m-%dT%H:%M:%SZ" 2>/dev/null || echo "unknown")

if [ ! -d "$SYSFS_ROOT" ]; then
  REPORT=$(printf '{"timestamp":"%s","status":"STANDBY_SYSFS_ABSENT","stage1_writes":0,"synthetic_values":0,"sysfs_root":"%s","sysfs_present":false}' \
    "$(json_escape "$TS")" "$(json_escape "$SYSFS_ROOT")")
  write_atomic_report "$REPORT"
  exit 0
fi

BASE_FUNCTIONS=$(read_attr "$SYSFS_ROOT/functions")
BASE_ENABLE=$(read_attr "$SYSFS_ROOT/enable")
BASE_STATE=$(read_attr "$SYSFS_ROOT/state")
BASE_VID=$(read_attr "$SYSFS_ROOT/idVendor")
BASE_PID=$(read_attr "$SYSFS_ROOT/idProduct")
BASE_CLASS=$(read_attr "$SYSFS_ROOT/bDeviceClass")

SYS_USB_CONFIG=""
SYS_USB_STATE=""
if command -v getprop >/dev/null 2>&1; then
  SYS_USB_CONFIG=$(getprop sys.usb.config 2>/dev/null | tr -d '\r\n' || true)
  SYS_USB_STATE=$(getprop sys.usb.state 2>/dev/null | tr -d '\r\n' || true)
fi

FUNC_DIRS_JSON=""
for _d in "$SYSFS_ROOT"/f_*; do
  if [ -d "$_d" ]; then
    _name=$(basename "$_d")
    if [ -n "$FUNC_DIRS_JSON" ]; then
      FUNC_DIRS_JSON="${FUNC_DIRS_JSON},\"$(json_escape "$_name")\""
    else
      FUNC_DIRS_JSON="\"$(json_escape "$_name")\""
    fi
  fi
done

emit_standby() {
  _status="$1"
  _reason="$2"
  _json=$(printf '{"timestamp":"%s","status":"%s","reason":"%s","stage1_writes":0,"synthetic_values":0,"sysfs_root":"%s","sysfs_present":true,"attributes":{"functions":"%s","enable":"%s","state":"%s","idVendor":"%s","idProduct":"%s","bDeviceClass":"%s"},"sys_usb_config":"%s","sys_usb_state":"%s","function_dirs":[%s]}' \
    "$(json_escape "$TS")" \
    "$(json_escape "$_status")" \
    "$(json_escape "$_reason")" \
    "$(json_escape "$SYSFS_ROOT")" \
    "$(json_escape "$BASE_FUNCTIONS")" \
    "$(json_escape "$BASE_ENABLE")" \
    "$(json_escape "$BASE_STATE")" \
    "$(json_escape "$BASE_VID")" \
    "$(json_escape "$BASE_PID")" \
    "$(json_escape "$BASE_CLASS")" \
    "$(json_escape "$SYS_USB_CONFIG")" \
    "$(json_escape "$SYS_USB_STATE")" \
    "$FUNC_DIRS_JSON")
  write_atomic_report "$_json"
  exit 0
}

# Gate 2: Opt-in env + explicit --profile.
if [ "${DECK_LAB_USB_GADGET_PROBE:-0}" != "1" ] || [ -z "$PROFILE" ]; then
  emit_standby "STANDBY_OPT_IN_REQUIRED" "set DECK_LAB_USB_GADGET_PROBE=1 and pass --profile"
fi

# Gate 3: Strict allowlist + Stage 1 inventory verification.
if ! is_profile_allowed "$PROFILE"; then
  emit_standby "STANDBY_UNSAFE_PROFILE" "profile not in strict allowlist or omits adb"
fi

OLD_IFS="$IFS"
IFS=","
for _fn in $PROFILE; do
  if [ "$_fn" = "adb" ]; then
    if [ ! -d "$SYSFS_ROOT/f_adb" ] && [ ! -d "$SYSFS_ROOT/f_ffs" ]; then
      IFS="$OLD_IFS"
      emit_standby "STANDBY_UNSAFE_PROFILE" "adb function absent from Stage 1 inventory"
    fi
  elif [ ! -d "$SYSFS_ROOT/f_${_fn}" ]; then
    IFS="$OLD_IFS"
    emit_standby "STANDBY_UNSAFE_PROFILE" "function f_${_fn} absent from Stage 1 inventory"
  fi
done
IFS="$OLD_IFS"

# Gate 4: Active DIAG guard.
case ",${SYS_USB_CONFIG},${BASE_FUNCTIONS}," in
  *,diag,*)
    emit_standby "STANDBY_DIAG_ACTIVE" "diag active in sys.usb.config or android0/functions"
    ;;
esac

if [ -d "$PROC_ROOT" ]; then
  for _fd in "$PROC_ROOT"/[0-9]*/fd/*; do
    if [ -L "$_fd" ]; then
      _target=$(readlink "$_fd" 2>/dev/null || true)
      case "$_target" in
        /dev/diag|/dev/diag\ \(deleted\))
          emit_standby "STANDBY_DIAG_ACTIVE" "/dev/diag held by active process"
          ;;
      esac
    fi
  done
fi

# Clamp duration to [1, 120].
case "$DURATION" in
  ''|*[!0-9]*)
    echo "Invalid --duration: $DURATION" >&2
    exit 2
    ;;
esac
if [ "$DURATION" -lt 1 ]; then
  echo "Duration must be >= 1" >&2
  exit 2
fi
if [ "$DURATION" -gt "$MAX_DURATION" ]; then
  DURATION="$MAX_DURATION"
fi

# Gate 5: Exclusive lockfile (refuse symlinks).
if [ -L "$LOCKFILE" ]; then
  emit_standby "STANDBY_LOCK_CONTENDED" "lockfile is a symlink"
fi
_lock_dir=$(dirname "$LOCKFILE")
if [ -n "$_lock_dir" ] && [ ! -d "$_lock_dir" ]; then
  mkdir -p "$_lock_dir" 2>/dev/null || emit_standby "STANDBY_LOCK_CONTENDED" "cannot create lockfile directory"
fi
if ! (set -C; printf '%s\n' "$$" > "$LOCKFILE") 2>/dev/null; then
  emit_standby "STANDBY_LOCK_CONTENDED" "lockfile already held"
fi

WRITES_PERFORMED=0
ROLLED_BACK=0
ROLLBACK_TRIGGER="TIMEOUT"
CONFIGURED_OBSERVED="false"

rollback_and_cleanup() {
  if [ "$ROLLED_BACK" -eq 0 ] && [ "$WRITES_PERFORMED" -gt 0 ]; then
    ROLLED_BACK=1
    printf '0\n' > "$SYSFS_ROOT/enable" 2>/dev/null || true
    [ -n "$BASE_FUNCTIONS" ] && printf '%s\n' "$BASE_FUNCTIONS" > "$SYSFS_ROOT/functions" 2>/dev/null || true
    [ -n "$BASE_VID" ] && printf '%s\n' "$BASE_VID" > "$SYSFS_ROOT/idVendor" 2>/dev/null || true
    [ -n "$BASE_PID" ] && printf '%s\n' "$BASE_PID" > "$SYSFS_ROOT/idProduct" 2>/dev/null || true
    printf '%s\n' "${BASE_ENABLE:-1}" > "$SYSFS_ROOT/enable" 2>/dev/null || true
  fi
  rm -f "$LOCKFILE" 2>/dev/null || true
}

on_signal() {
  ROLLBACK_TRIGGER="$1"
  rollback_and_cleanup
  _json=$(printf '{"timestamp":"%s","status":"ROLLED_BACK_SIGNAL","stage1_writes":0,"synthetic_values":0,"profile":"%s","rollback_trigger":"%s","configured_observed":%s}' \
    "$(json_escape "$TS")" "$(json_escape "$PROFILE")" "$(json_escape "$ROLLBACK_TRIGGER")" "$CONFIGURED_OBSERVED")
  write_atomic_report "$_json"
  exit 0
}

trap 'on_signal SIGTERM' TERM
trap 'on_signal SIGINT' INT
trap 'rollback_and_cleanup' EXIT

if ! printf '0\n' > "$SYSFS_ROOT/enable" 2>/dev/null; then
  rollback_and_cleanup
  emit_standby "STANDBY_PERMISSION_DENIED" "permission denied writing android0/enable"
fi
WRITES_PERFORMED=1

printf '%s\n' "$PROFILE" > "$SYSFS_ROOT/functions" 2>/dev/null || {
  ROLLBACK_TRIGGER="ERROR"
  rollback_and_cleanup
  emit_standby "STANDBY_PERMISSION_DENIED" "failed writing android0/functions"
}
WRITES_PERFORMED=2

printf '1\n' > "$SYSFS_ROOT/enable" 2>/dev/null || {
  ROLLBACK_TRIGGER="ERROR"
  rollback_and_cleanup
  emit_standby "STANDBY_PERMISSION_DENIED" "failed re-enabling android0/enable"
}
WRITES_PERFORMED=3

_elapsed=0
while [ "$_elapsed" -lt "$DURATION" ]; do
  _st=$(read_attr "$SYSFS_ROOT/state")
  if [ "$_st" = "CONFIGURED" ]; then
    CONFIGURED_OBSERVED="true"
  fi
  sleep 1
  _elapsed=$((_elapsed + 1))
done

rollback_and_cleanup
trap - EXIT TERM INT

_final_status="COMPLETED_UNCONFIGURED"
if [ "$CONFIGURED_OBSERVED" = "true" ]; then
  _final_status="PASS"
fi

REPORT=$(printf '{"timestamp":"%s","status":"%s","stage1_writes":0,"synthetic_values":0,"profile":"%s","duration_seconds":%s,"rollback_trigger":"%s","configured_observed":%s,"baseline":{"functions":"%s","idVendor":"%s","idProduct":"%s","enable":"%s"}}' \
  "$(json_escape "$TS")" \
  "$_final_status" \
  "$(json_escape "$PROFILE")" \
  "$DURATION" \
  "$ROLLBACK_TRIGGER" \
  "$CONFIGURED_OBSERVED" \
  "$(json_escape "$BASE_FUNCTIONS")" \
  "$(json_escape "$BASE_VID")" \
  "$(json_escape "$BASE_PID")" \
  "$(json_escape "$BASE_ENABLE")")
write_atomic_report "$REPORT"
exit 0
