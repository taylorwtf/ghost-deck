#!/system/bin/sh
# gate2_host_audit.sh - Host-side Gate 2 Tier-1 audit wrapper (POSIX /system/bin/sh).
#
# Runs on the Android host shell during a Tier-1 kernel graduation window
# (with DECK_MOUNT_TIER1_FS=1 enabled for the lab boot):
#   Stage 1 (Android host):
#     - Verifies /data/adb/a506_zap/pil_status reports OK_HEALTHY.
#     - Verifies misc BCB 32-byte command field is all-zero (boot/bcb_hygiene.sh rules, read-only).
#     - Verifies host /sys/fs/pstore is actively mounted as pstore with zero ramoops artifacts.
#   Stage 2 (Ubuntu chroot):
#     - Invokes /root/deck/lab/kernel_tier1/audit_probe.py inside the chroot.
#
# Fails closed (exit 1) if any host guard or the chroot probe fails.
# Exits 0 ONLY when host PIL, misc BCB, host pstore, and chroot audit_probe.py all PASS.

set -u

CHROOT_DIR="${CH:-/data/local/linux}"
CHROOT_BIN="${CHROOT_BIN:-chroot}"
CHROOT_PYTHON="${CHROOT_PYTHON:-python3}"
CHROOT_AUDIT_PROBE="${CHROOT_AUDIT_PROBE:-/root/deck/lab/kernel_tier1/audit_probe.py}"
PIL_STATUS_FILE="${PIL_STATUS_FILE:-/data/adb/a506_zap/pil_status}"
MISC_DEVICE="${MISC_DEVICE:-/dev/block/bootdevice/by-name/misc}"
MISC_ALT_DEVICE="${MISC_ALT_DEVICE:-/dev/block/platform/soc/7824900.sdhci/by-name/misc}"
HOST_PSTORE_DIR="${HOST_PSTORE_DIR:-/sys/fs/pstore}"
HOST_PROC_MOUNTS="${HOST_PROC_MOUNTS:-/proc/mounts}"
BCB_HEADER_BYTES=2048
SKIP_CHROOT_ENV=0

usage() {
  cat >&2 <<'EOF'
Usage: DECK_LAB_KERNEL_TIER1=1 sh deck/lab/kernel_tier1/gate2_host_audit.sh [options] [-- <audit_probe args...>]

Options:
  --chroot-dir <dir>       Chroot root directory (default: /data/local/linux)
  --chroot-bin <path>      Chroot binary (default: chroot)
  --chroot-python <path>   Python 3 binary inside chroot (default: python3)
  --audit-probe <path>     audit_probe.py path inside chroot (default: /root/deck/lab/kernel_tier1/audit_probe.py)
  --pil-status <path>      Host a506_zap PIL status file (default: /data/adb/a506_zap/pil_status)
  --misc-device <path>     Host misc partition device or test image (default: /dev/block/bootdevice/by-name/misc)
  --host-pstore-dir <dir>  Host pstore mount directory (default: /sys/fs/pstore)
  --proc-mounts <path>     Host /proc/mounts path (default: /proc/mounts)
  -h, --help               Show this help message
EOF
}

_json_escape() {
  printf '%s' "$1" | tr '\r\n' '  ' | sed 's/\\/\\\\/g; s/"/\\"/g'
}

_strip_trailing_slashes() {
  _s="$1"
  while [ "$_s" != "/" ]; do
    case "$_s" in
      */) _s="${_s%/}" ;;
      *) break ;;
    esac
  done
  printf '%s' "$_s"
}

while [ $# -gt 0 ]; do
  case "$1" in
    --chroot-dir)
      [ $# -ge 2 ] || { printf 'ERROR: --chroot-dir requires a value\n' >&2; exit 1; }
      CHROOT_DIR="$2"
      shift 2
      ;;
    --chroot-bin)
      [ $# -ge 2 ] || { printf 'ERROR: --chroot-bin requires a value\n' >&2; exit 1; }
      CHROOT_BIN="$2"
      shift 2
      ;;
    --chroot-python)
      [ $# -ge 2 ] || { printf 'ERROR: --chroot-python requires a value\n' >&2; exit 1; }
      CHROOT_PYTHON="$2"
      shift 2
      ;;
    --audit-probe)
      [ $# -ge 2 ] || { printf 'ERROR: --audit-probe requires a value\n' >&2; exit 1; }
      CHROOT_AUDIT_PROBE="$2"
      shift 2
      ;;
    --pil-status)
      [ $# -ge 2 ] || { printf 'ERROR: --pil-status requires a value\n' >&2; exit 1; }
      PIL_STATUS_FILE="$2"
      shift 2
      ;;
    --misc-device)
      [ $# -ge 2 ] || { printf 'ERROR: --misc-device requires a value\n' >&2; exit 1; }
      MISC_DEVICE="$2"
      MISC_ALT_DEVICE=""
      shift 2
      ;;
    --host-pstore-dir)
      [ $# -ge 2 ] || { printf 'ERROR: --host-pstore-dir requires a value\n' >&2; exit 1; }
      HOST_PSTORE_DIR="$2"
      shift 2
      ;;
    --proc-mounts)
      [ $# -ge 2 ] || { printf 'ERROR: --proc-mounts requires a value\n' >&2; exit 1; }
      HOST_PROC_MOUNTS="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --)
      shift
      break
      ;;
    *)
      printf 'ERROR: unknown option: %s\n' "$1" >&2
      usage
      exit 1
      ;;
  esac
done

# Opt-in guard matching all deck/lab/kernel_tier1/ entrypoints.
if [ "${DECK_LAB_KERNEL_TIER1:-0}" != "1" ]; then
  printf '{"status":"STANDBY","reason":"STANDBY_OPT_IN_DISABLED","opt_in_env":"DECK_LAB_KERNEL_TIER1"}\n'
  exit 0
fi

# ------------------------------------------------------------------------------
# Stage 1a: Verify /data/adb/a506_zap/pil_status reports OK_HEALTHY
# ------------------------------------------------------------------------------
PIL_STATUS="FAIL"
PIL_DETAIL=""
_pil_clean=$(_strip_trailing_slashes "$PIL_STATUS_FILE")

if [ -L "$_pil_clean" ]; then
  PIL_DETAIL="UNSAFE_SYMLINK:$PIL_STATUS_FILE"
elif [ ! -f "$_pil_clean" ] || [ ! -r "$_pil_clean" ]; then
  PIL_DETAIL="PIL_STATUS_MISSING:$PIL_STATUS_FILE"
else
  _pil_line=""
  IFS= read -r _pil_line < "$_pil_clean" 2>/dev/null || true
  _pil_line=$(printf '%s' "$_pil_line" | tr -d '\r\n' | sed 's/^[ 	]*//;s/[ 	]*$//')
  case "$_pil_line" in
    OK_HEALTHY|status=OK_HEALTHY|"status=OK_HEALTHY "*)
      PIL_STATUS="PASS"
      PIL_DETAIL="$_pil_line"
      ;;
    *)
      PIL_DETAIL="PIL_STATUS_UNHEALTHY:${_pil_line:-empty}"
      ;;
  esac
fi

# ------------------------------------------------------------------------------
# Stage 1b: Verify misc BCB cleanliness via boot/bcb_hygiene.sh rules (read-only)
# ------------------------------------------------------------------------------
BCB_STATUS="FAIL"
BCB_DETAIL=""
_misc_dev="$MISC_DEVICE"
if [ ! -e "$_misc_dev" ] && [ -n "$MISC_ALT_DEVICE" ] && [ -e "$MISC_ALT_DEVICE" ]; then
  _misc_dev="$MISC_ALT_DEVICE"
fi

_bcb_tmp="${TMPDIR:-/tmp}/.gate2_bcb_hdr.$$.tmp"
rm -f "$_bcb_tmp" 2>/dev/null || true

if [ ! -e "$_misc_dev" ]; then
  BCB_DETAIL="MISC_DEVICE_MISSING:$_misc_dev"
elif [ ! -r "$_misc_dev" ]; then
  BCB_DETAIL="MISC_DEVICE_UNREADABLE:$_misc_dev"
elif [ ! -b "$_misc_dev" ] && [ ! -f "$_misc_dev" ]; then
  BCB_DETAIL="MISC_DEVICE_INVALID_TYPE:$_misc_dev"
else
  if dd if="$_misc_dev" of="$_bcb_tmp" bs="$BCB_HEADER_BYTES" count=1 2>/dev/null; then
    _bcb_len=$(wc -c < "$_bcb_tmp" 2>/dev/null | tr -d '[:space:]')
    if [ "${_bcb_len:-0}" != "$BCB_HEADER_BYTES" ]; then
      BCB_DETAIL="SHORT_BCB_READ:${_bcb_len:-0}"
    else
      _hex_raw=$(od -v -An -tx1 -N 32 "$_bcb_tmp" 2>/dev/null)
      if [ -z "$_hex_raw" ]; then
        BCB_DETAIL="BCB_OD_READ_FAILED"
      else
        _all_zero=1
        _count=0
        _bad_byte=0
        for _b in $_hex_raw; do
          _b=$(printf '%s' "$_b" | tr 'A-F' 'a-f')
          case "$_b" in
            [0-9a-f][0-9a-f]) ;;
            *) _bad_byte=1; break ;;
          esac
          _count=$((_count + 1))
          if [ "$_b" != "00" ]; then
            _all_zero=0
          fi
        done
        if [ "$_bad_byte" -ne 0 ] || [ "$_count" -ne 32 ]; then
          BCB_DETAIL="BCB_PARSE_ERROR:count=$_count"
        elif [ "$_all_zero" -eq 1 ]; then
          BCB_STATUS="PASS"
          BCB_DETAIL="empty"
        else
          BCB_DETAIL="BCB_COMMAND_NONZERO"
        fi
      fi
    fi
  else
    BCB_DETAIL="BCB_DD_READ_FAILED:$_misc_dev"
  fi
fi
rm -f "$_bcb_tmp" 2>/dev/null || true

# ------------------------------------------------------------------------------
# Stage 1c: Verify host /sys/fs/pstore is mounted and free of ramoops artifacts
# ------------------------------------------------------------------------------
PSTORE_STATUS="FAIL"
PSTORE_DETAIL=""
_pstore_clean=$(_strip_trailing_slashes "$HOST_PSTORE_DIR")

if [ -L "$_pstore_clean" ]; then
  PSTORE_DETAIL="UNSAFE_SYMLINK:$HOST_PSTORE_DIR"
elif [ ! -r "$HOST_PROC_MOUNTS" ]; then
  PSTORE_DETAIL="PROC_MOUNTS_UNREADABLE:$HOST_PROC_MOUNTS"
else
  _pstore_mounted=0
  _pm_mnt=""
  _pm_fstype=""
  while IFS=' 	' read -r _pm_src _pm_mnt _pm_fstype _pm_rest || [ -n "${_pm_mnt:-}" ]; do
    if [ "${_pm_mnt:-}" = "$_pstore_clean" ] && [ "${_pm_fstype:-}" = "pstore" ]; then
      _pstore_mounted=1
    fi
    _pm_mnt=""
    _pm_fstype=""
  done < "$HOST_PROC_MOUNTS"

  if [ "$_pstore_mounted" -ne 1 ]; then
    PSTORE_DETAIL="PSTORE_NOT_MOUNTED:$HOST_PSTORE_DIR"
  elif [ ! -d "$_pstore_clean" ]; then
    PSTORE_DETAIL="PSTORE_DIR_MISSING:$HOST_PSTORE_DIR"
  else
    _pstore_hits=0
    for _pf in "$_pstore_clean"/console-ramoops* "$_pstore_clean"/dmesg-ramoops*; do
      if [ -f "$_pf" ] && [ ! -L "$_pf" ]; then
        _pstore_hits=$((_pstore_hits + 1))
      fi
    done
    if [ "$_pstore_hits" -gt 0 ]; then
      PSTORE_DETAIL="PSTORE_CRASH_ARTIFACTS:$_pstore_hits"
    else
      PSTORE_STATUS="PASS"
      PSTORE_DETAIL="clean"
    fi
  fi
fi

# ------------------------------------------------------------------------------
# Stage 2: Invoke audit_probe.py inside the chroot
# ------------------------------------------------------------------------------
CHROOT_STATUS="FAIL"
CHROOT_DETAIL=""
CHROOT_RC=1
_ch_clean=$(_strip_trailing_slashes "$CHROOT_DIR")

if [ -L "$_ch_clean" ]; then
  CHROOT_DETAIL="UNSAFE_SYMLINK:$CHROOT_DIR"
elif [ ! -d "$_ch_clean" ]; then
  CHROOT_DETAIL="CHROOT_DIR_MISSING:$CHROOT_DIR"
elif ! command -v "$CHROOT_BIN" >/dev/null 2>&1 && [ ! -x "$CHROOT_BIN" ]; then
  CHROOT_DETAIL="CHROOT_BIN_MISSING:$CHROOT_BIN"
else
  _probe_out=$(DECK_LAB_KERNEL_TIER1=1 "$CHROOT_BIN" "$_ch_clean" "$CHROOT_PYTHON" "$CHROOT_AUDIT_PROBE" --compact "$@" 2>&1)
  CHROOT_RC=$?
  if [ "$CHROOT_RC" -eq 0 ]; then
    case "$_probe_out" in
      *'"status":"PASS"'*|*'"status": "PASS"'*)
        CHROOT_STATUS="PASS"
        CHROOT_DETAIL="PASS"
        ;;
      *)
        CHROOT_DETAIL="CHROOT_AUDIT_NOT_PASS"
        ;;
    esac
  else
    CHROOT_DETAIL="CHROOT_AUDIT_EXIT_$CHROOT_RC"
  fi
fi

# ------------------------------------------------------------------------------
# Combined Gate 2 verdict (fail closed if ANY stage failed)
# ------------------------------------------------------------------------------
OVERALL_STATUS="PASS"
OVERALL_RC=0
if [ "$PIL_STATUS" != "PASS" ] || [ "$BCB_STATUS" != "PASS" ] || [ "$PSTORE_STATUS" != "PASS" ] || [ "$CHROOT_STATUS" != "PASS" ]; then
  OVERALL_STATUS="FAIL"
  OVERALL_RC=1
fi

printf '{"status":"%s","host_pil":{"status":"%s","detail":"%s"},"host_misc_bcb":{"status":"%s","detail":"%s"},"host_pstore":{"status":"%s","detail":"%s"},"chroot_audit":{"status":"%s","rc":%d,"detail":"%s"}}\n' \
  "$OVERALL_STATUS" \
  "$PIL_STATUS" "$(_json_escape "$PIL_DETAIL")" \
  "$BCB_STATUS" "$(_json_escape "$BCB_DETAIL")" \
  "$PSTORE_STATUS" "$(_json_escape "$PSTORE_DETAIL")" \
  "$CHROOT_STATUS" "$CHROOT_RC" "$(_json_escape "$CHROOT_DETAIL")"

exit "$OVERALL_RC"
