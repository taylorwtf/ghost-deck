#!/system/bin/sh
# ble_poll.sh - Supervised Android shell-domain BLE sidecar feeder (TB-X704V).
# Canonical source: deck/lab/ble_poll.sh
# Deployed as root:root mode 0700 at /root/deck/ble_poll.sh (never /data/local/ble_poll.sh).
#
# Polls Android `dumpsys bluetooth_manager` (and `cmd bluetooth_manager` status
# checks on LineageOS 18.1) under uid 2000 where needed without touching HCI or
# disrupting Android Bluetooth stack ownership.
#
# Writes atomic JSON to /data/local/tmp/ble_state.json:
#   - LIVE + real parsed BLE MAC/RSSI/name/ts sightings when Bluetooth is active
#   - STANDBY_STACK_LOCKED + empty devices when Bluetooth is disabled/locked/unavailable
#
# ZERO-MOCK · OFFLINE-FIRST · SELF-HEALING

PATH="/usr/bin:/bin:/usr/sbin:/sbin:/system/bin:$PATH"
export PATH

STATE_FILE="${BLE_STATE_FILE:-/data/local/tmp/ble_state.json}"
LOCK_FILE="${BLE_LOCK_FILE:-/tmp/ble_poll.lock}"
INTERVAL_S="${BLE_POLL_INTERVAL_S:-15}"
PYTHON_BIN="${BLE_PYTHON_BIN:-/usr/bin/python3}"
ONCE=0

for arg in "$@"; do
  case "$arg" in
    --once) ONCE=1 ;;
  esac
done

# Single-instance lock via flock when available
LOCK_DIR=$(dirname "$LOCK_FILE")
mkdir -p "$LOCK_DIR" 2>/dev/null || true
if command -v flock >/dev/null 2>&1; then
  exec 9>"$LOCK_FILE"
  if ! flock -n 9; then
    exit 0
  fi
  printf '%s\n' "$$" >&9
fi

if [ ! -x "$PYTHON_BIN" ]; then
  PYTHON_BIN=$(command -v python3 2>/dev/null || echo python3)
fi

poll_ble_once() {
  BLE_STATE_FILE="$STATE_FILE" "$PYTHON_BIN" - <<'PYEOF'
import json
import os
import re
import shlex
import subprocess
import time

STATE_FILE = os.environ.get("BLE_STATE_FILE", "/data/local/tmp/ble_state.json")
DUMPSYS_CMD = os.environ.get("BLE_DUMPSYS_CMD", "").strip()
STATUS_CMD = os.environ.get("BLE_CMD_STATUS", "").strip()
TIMEOUT_S = float(os.environ.get("BLE_DUMPSYS_TIMEOUT_S", "8.0"))

PERM_ERR_RE = re.compile(
    r"(permission denial|can't find service|binder.*denied|securityexception)",
    re.IGNORECASE,
)
MAC_RE = re.compile(r"\b([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})\b")
LOCAL_ADDR_RE = re.compile(
    r"(?:^\s*address\s*[:=]\s*|LocalAddress\s*[:=]\s*|mAddress\s*[:=]\s*)"
    r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})",
    re.IGNORECASE,
)
RSSI_RE = re.compile(r"(?:rssi\s*[:=]\s*|[\(\s])(-\d{1,3})(?:\s*dBm|\s*[\)\}\],]|$)", re.IGNORECASE)
NAME_RE = re.compile(
    r"(?:name\s*[:=]\s*|mDeviceName\s*[:=]\s*)['\"]?([^,'\"\r\n\]\}]+)['\"]?",
    re.IGNORECASE,
)


def _usable(text):
    if not text or not text.strip():
        return False
    if PERM_ERR_RE.search(text):
        return False
    return True


def _run_android_cmd(override, direct_cmds, uid2000_cmds):
    if override:
        try:
            argv = shlex.split(override)
            r = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT_S)
            if r.returncode == 0 and _usable(r.stdout):
                return r.stdout, "override"
        except Exception:
            pass
        return "", "error"

    for argv, src in direct_cmds:
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT_S)
            if r.returncode == 0 and _usable(r.stdout):
                return r.stdout, src
        except Exception:
            continue

    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    for argv, src, use_user in uid2000_cmds:
        kwargs = {}
        if use_user:
            if not is_root:
                continue
            kwargs = {"user": 2000, "group": 2000}
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT_S, **kwargs)
            if r.returncode == 0 and _usable(r.stdout):
                return r.stdout, src
        except Exception:
            continue

    return "", "unavailable"


def query_bt_status():
    return _run_android_cmd(
        STATUS_CMD,
        [
            (["/system/bin/cmd", "bluetooth_manager", "status"], "cmd_bluetooth_manager"),
            (["/system/bin/sh", "-c", "PATH=/system/bin:$PATH cmd bluetooth_manager status"], "cmd_bluetooth_manager"),
        ],
        [
            (["/system/bin/cmd", "bluetooth_manager", "status"], "cmd_bluetooth_manager_uid2000", True),
            (["/system/bin/su", "2000", "-c", "/system/bin/cmd bluetooth_manager status"], "cmd_bluetooth_manager_uid2000", False),
        ],
    )


def query_bt_dumpsys():
    return _run_android_cmd(
        DUMPSYS_CMD,
        [
            (["/system/bin/dumpsys", "bluetooth_manager"], "dumpsys_bluetooth_manager"),
            (["/system/bin/sh", "-c", "PATH=/system/bin:$PATH dumpsys bluetooth_manager"], "dumpsys_bluetooth_manager"),
        ],
        [
            (["/system/bin/dumpsys", "bluetooth_manager"], "dumpsys_bluetooth_manager_uid2000", True),
            (["/system/bin/su", "2000", "-c", "/system/bin/dumpsys bluetooth_manager"], "dumpsys_bluetooth_manager_uid2000", False),
        ],
    )


def parse_bluetooth_manager(dump_text, status_text="", now=None):
    ts = time.time() if now is None else now
    combined = (dump_text or "") + "\n" + (status_text or "")

    if not dump_text or not dump_text.strip():
        return {
            "ts": ts,
            "ts_iso": time.strftime("%FT%T%z"),
            "status": "STANDBY_STACK_LOCKED",
            "adapter_enabled": False,
            "adapter_state": "UNAVAILABLE",
            "count": 0,
            "devices": [],
        }

    adapter_state = "UNKNOWN"
    adapter_enabled = False

    m_state = re.search(r"^\s*(?:state|mState)\s*[:=]\s*([A-Z_]+)", combined, re.MULTILINE | re.IGNORECASE)
    if m_state:
        adapter_state = m_state.group(1).upper()

    m_en = re.search(r"^\s*(?:enabled|mEnable)\s*[:=]\s*(true|false)", combined, re.MULTILINE | re.IGNORECASE)
    if m_en:
        adapter_enabled = m_en.group(1).lower() == "true"

    if adapter_state in ("ON", "BLE_ON"):
        adapter_enabled = True
    elif adapter_state in ("OFF", "TURNING_OFF"):
        adapter_enabled = False

    if not adapter_enabled:
        return {
            "ts": ts,
            "ts_iso": time.strftime("%FT%T%z"),
            "status": "STANDBY_STACK_LOCKED",
            "adapter_enabled": False,
            "adapter_state": adapter_state if adapter_state != "UNKNOWN" else "OFF",
            "count": 0,
            "devices": [],
        }

    # Collect local adapter MAC(s) to exclude self from sightings.
    local_macs = set()
    for ln in dump_text.splitlines():
        lm = LOCAL_ADDR_RE.search(ln)
        if lm:
            local_macs.add(lm.group(1).upper())

    seen = {}
    for ln in dump_text.splitlines():
        s = ln.strip()
        if not s:
            continue
        if LOCAL_ADDR_RE.search(s):
            continue
        macs = MAC_RE.findall(s)
        if not macs:
            continue
        # Only accept lines that look like scan/device/GATT/bonded records (or include rssi)
        low = s.lower()
        rssi_m = RSSI_RE.search(s)
        is_device_line = (
            rssi_m is not None
            or any(k in low for k in (
                "scanresult", "device=", "mdevice=", "addr=", "address=",
                "bonded", "cached", "gatt", "le ", "ble", "beacon", "client",
            ))
        )
        if not is_device_line:
            continue

        mac = macs[0].upper()
        if mac in local_macs or mac == "00:00:00:00:00:00":
            continue

        rssi = None
        if rssi_m:
            try:
                rv = int(rssi_m.group(1))
                if -127 <= rv <= 20:
                    rssi = rv
            except ValueError:
                pass

        name = ""
        nm = NAME_RE.search(s)
        if nm:
            cand = nm.group(1).strip()
            if cand.lower() not in ("null", "none", "<null>"):
                name = cand

        prev = seen.get(mac)
        if prev is None:
            seen[mac] = {"mac": mac, "rssi": rssi, "name": name, "ts": ts}
        else:
            if rssi is not None:
                prev["rssi"] = rssi
            if name and not prev["name"]:
                prev["name"] = name

    devices = sorted(seen.values(), key=lambda d: d["mac"])
    return {
        "ts": ts,
        "ts_iso": time.strftime("%FT%T%z"),
        "status": "LIVE",
        "adapter_enabled": True,
        "adapter_state": adapter_state if adapter_state != "UNKNOWN" else "ON",
        "count": len(devices),
        "devices": devices,
    }


def write_atomic(path, data):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, sort_keys=True)
        fh.flush()
    os.replace(tmp, path)


status_txt, _ = query_bt_status()
dump_txt, src = query_bt_dumpsys()
rec = parse_bluetooth_manager(dump_txt, status_txt)
rec["src"] = src
write_atomic(STATE_FILE, rec)
PYEOF
}

while true; do
  poll_ble_once || true
  if [ "$ONCE" -eq 1 ]; then
    break
  fi
  sleep "$INTERVAL_S"
done
