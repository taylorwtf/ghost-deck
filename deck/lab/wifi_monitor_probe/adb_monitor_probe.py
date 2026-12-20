#!/usr/bin/env python3
"""Host-driven USB ADB prima con_mode=4 monitor probe with dead-man timer and lease.

Safely validates raw 802.11 radiotap frame capture on the Lenovo Tab 4 10 Plus
(TB-X704V, MSM8953, 3.18.140 prima driver) over a verified USB ADB transport:

1. Refuses execution over SSH sessions or Wi-Fi/TCP ADB transports before
   touching sysfs or creating a lease file.
2. Writes a time-bounded cooperative lease file under
   /data/adb/edge-core/monitor_lease.json so production rf_collector.py and
   rf_watchdog.py pause Wi-Fi polling and defer HA HTTP delivery without being
   stopped or relaunched.
3. Arms a detached on-device dead-man restore timer BEFORE writing
   /sys/module/wlan/parameters/con_mode so con_mode=0 and station Wi-Fi always
   return even if the host crashes or the USB cable disconnects.
4. Probes raw 802.11 radiotap frame reception on wlan0, captures dmesg
   diagnostics, restores con_mode=0, removes the lease file, and prints a
   structured JSON summary pointing to the fallback prima patch if firmware
   rejects con_mode=4.

Stdlib-only Python 3; zero external dependencies.
"""

import argparse
import base64
import json
import os
import re
import shlex
import signal
import struct
import subprocess
import sys
import time

_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)
_DECK_DIR = os.path.join(_REPO_ROOT, "deck")
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)

import monitor_lease  # noqa: E402

DEFAULT_CON_MODE_PATH = "/sys/module/wlan/parameters/con_mode"
DEFAULT_LEASE_PATH = monitor_lease.DEFAULT_MONITOR_LEASE_PATH
DEFAULT_IFACE = "wlan0"
DEFAULT_DURATION_S = monitor_lease.DEFAULT_DURATION_S
MAX_DURATION_S = monitor_lease.MAX_DURATION_S
DEFAULT_DEADMAN_GRACE_S = monitor_lease.DEFAULT_DEADMAN_GRACE_S
MAX_DEADMAN_S = monitor_lease.MAX_LEASE_TTL_S

ARPHRD_IEEE80211 = 801
ARPHRD_IEEE80211_RADIOTAP = 803

FALLBACK_PATCH_RELPATH = "deck/lab/wifi_monitor_probe/prima_con_mode4_fallback.patch"
TARGET_KERNEL_VERSION = "3.18.140-lineageos-gf21bb40e154a"
TARGET_KERNEL_COMMIT = "lukaspieper/msm8953@f21bb40e154a"

SSH_ENV_VARS = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")

FRAME_TYPE_NAMES = {
    0: "mgmt",
    1: "ctrl",
    2: "data",
    3: "ext",
}

_WIFI_TCP_SERIAL_RE = re.compile(
    r"^(?:"
    r"(?:\d{1,3}\.){3}\d{1,3}:\d+"
    r"|\[[0-9a-fA-F:]+\]:\d+"
    r"|[A-Za-z0-9._-]+:\d+"
    r"|.*_adb-tls-(?:connect|pairing)\._tcp.*"
    r"|.*_adb\._tcp.*"
    r")$"
)

_DMESG_RELEVANT_RE = re.compile(
    r"\b(?:wlan0?|prima|wcnss|wcn36\w*|con_mode|hdd\w*|monitor|radiotap|cfg80211|vos_\w*)\b",
    re.IGNORECASE,
)

_FIRMWARE_REJECTION_PATTERNS = (
    ("monitor_mode_not_supported", re.compile(r"monitor\s+mode\s+(?:is\s+)?not\s+supported", re.I)),
    ("invalid_con_mode", re.compile(r"(?:invalid|unsupported)\s+con_mode|con_mode\s*=?\s*4.*(?:invalid|fail|reject|unsupport)", re.I)),
    ("hdd_monitor_open_failed", re.compile(r"(?:hdd_open_adapter|wlan_hdd_open_adapter|hdd_start_adapter).*(?:fail|err|reject|monitor)", re.I)),
    ("wcnss_firmware_reject", re.compile(r"(?:wcnss|wcn36\w*|firmware|hal).*(?:reject|not\s+support|fail.*monitor|eopnotsupp|einval)", re.I)),
    ("eopnotsupp_or_einval", re.compile(r"(?:con_mode|monitor|wlan0?).*(?:EOPNOTSUPP|EINVAL|Operation not supported|Invalid argument|-95|-22)", re.I)),
)


class TransportError(RuntimeError):
    """Raised when execution environment or ADB transport violates USB-only guardrail."""


def check_ssh_environment(env=None):
    """Refuse execution if running inside an SSH session."""
    mapping = os.environ if env is None else env
    present = [var for var in SSH_ENV_VARS if str(mapping.get(var, "")).strip()]
    if present:
        raise TransportError(
            "Refusing to run monitor probe over SSH (%s set). "
            "Switching con_mode=4 drops the tablet Wi-Fi uplink; run locally over USB ADB."
            % ", ".join(present)
        )


def is_wifi_or_tcp_serial(serial):
    """Return True if an ADB serial string looks like Wi-Fi/TCP or mDNS ADB."""
    s = (serial or "").strip()
    if not s:
        return True
    return bool(_WIFI_TCP_SERIAL_RE.match(s))


def parse_adb_devices_long(output):
    """Parse `adb devices -l` stdout into a list of device metadata dicts."""
    devices = []
    for raw_line in (output or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("List of devices") or line.startswith("* "):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial, state = parts[0], parts[1]
        meta = {}
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                meta[k] = v
        usb_path = meta.get("usb", "")
        is_usb = bool(usb_path) and not is_wifi_or_tcp_serial(serial)
        devices.append(
            {
                "serial": serial,
                "state": state,
                "usb": usb_path,
                "product": meta.get("product", ""),
                "model": meta.get("model", ""),
                "device": meta.get("device", ""),
                "transport_id": meta.get("transport_id", ""),
                "is_usb": is_usb,
            }
        )
    return devices


def select_usb_adb_device(devices, requested_serial=None):
    """Select and validate a single active USB ADB device; raise TransportError otherwise."""
    req = (requested_serial or "").strip() or None
    if req is not None:
        if is_wifi_or_tcp_serial(req):
            raise TransportError(
                f"Refusing Wi-Fi/TCP ADB serial '{req}'. "
                "Monitor mode drops Wi-Fi; a direct USB ADB serial is required."
            )
        matches = [d for d in devices if d.get("serial") == req]
        if not matches:
            raise TransportError(
                f"Requested USB ADB serial '{req}' not found in `adb devices -l`."
            )
        dev = matches[0]
        if dev.get("state") != "device":
            raise TransportError(
                f"ADB device '{req}' is in state '{dev.get('state')}', expected 'device'."
            )
        if not dev.get("is_usb"):
            raise TransportError(
                f"ADB device '{req}' is not a verified USB transport (missing usb: descriptor)."
            )
        return dev

    active = [d for d in devices if d.get("state") == "device"]
    if not active:
        raise TransportError(
            "No active USB ADB device detected. Connect TB-X704V via USB and authorize ADB."
        )
    usb_devices = [d for d in active if d.get("is_usb")]
    if not usb_devices:
        serials = ", ".join(d["serial"] for d in active)
        raise TransportError(
            f"Refusing non-USB / Wi-Fi ADB device(s) ({serials}). "
            "Connect TB-X704V over direct USB ADB."
        )
    if len(usb_devices) > 1:
        serials = ", ".join(d["serial"] for d in usb_devices)
        raise TransportError(
            f"Multiple USB ADB devices connected ({serials}); specify --serial <serial>."
        )
    return usb_devices[0]


def validate_window(duration_s, grace_s=DEFAULT_DEADMAN_GRACE_S):
    """Validate bounded monitor duration and dead-man timeout."""
    try:
        dur = float(duration_s)
        grace = float(grace_s)
    except (TypeError, ValueError) as exc:
        raise ValueError("duration and deadman-grace must be numeric") from exc
    if dur <= 0 or dur > MAX_DURATION_S:
        raise ValueError(f"duration must be in (0, {MAX_DURATION_S}] seconds, got {duration_s}")
    if grace < 1 or grace > 60:
        raise ValueError(f"deadman-grace must be in [1, 60] seconds, got {grace_s}")
    deadman_s = dur + grace
    if deadman_s > MAX_DEADMAN_S:
        raise ValueError(
            f"deadman timeout ({deadman_s}s) exceeds hard ceiling ({MAX_DEADMAN_S}s)"
        )
    return dur, deadman_s


def build_deadman_shell_command(
    deadman_s,
    con_mode_path=DEFAULT_CON_MODE_PATH,
    lease_path=DEFAULT_LEASE_PATH,
    iface=DEFAULT_IFACE,
    restore_wifi=True,
):
    """Build a detached POSIX shell command that restores con_mode=0 and clears lease."""
    sleep_arg = f"{float(deadman_s):.3f}".rstrip("0").rstrip(".")
    q_con = shlex.quote(con_mode_path)
    q_lease = shlex.quote(lease_path)
    q_iface = shlex.quote(iface)

    steps = [f"sleep {sleep_arg}"]
    if restore_wifi:
        steps.append(f"ip link set {q_iface} down 2>/dev/null || true")
    steps.append(f"printf '0\\n' > {q_con} 2>/dev/null || echo 0 > {q_con} 2>/dev/null || true")
    if restore_wifi:
        steps.append(f"ip link set {q_iface} up 2>/dev/null || true")
        steps.append("svc wifi enable 2>/dev/null || true")
    steps.append(f"rm -f {q_lease}")

    inner = "; ".join(steps)
    return f"nohup sh -c {shlex.quote(inner)} </dev/null >/dev/null 2>&1 & echo $!"


def _align_up(offset, align):
    if align <= 1:
        return offset
    rem = offset % align
    return offset if rem == 0 else offset + (align - rem)


# (bit_index, size_bytes, alignment_bytes, field_name)
_RADIOTAP_FIELDS = (
    (0, 8, 8, "tsft"),
    (1, 1, 1, "flags"),
    (2, 1, 1, "rate"),
    (3, 4, 2, "channel"),
    (4, 2, 2, "fhss"),
    (5, 1, 1, "dbm_antsignal"),
)


def parse_radiotap_frame(frame_bytes):
    """Parse a raw radiotap v0 + IEEE 802.11 frame header.

    Returns a dict with `valid=True` and parsed metadata, or `valid=False` with `error`.
    """
    if not isinstance(frame_bytes, (bytes, bytearray, memoryview)):
        return {"valid": False, "error": "frame_not_bytes"}
    buf = bytes(frame_bytes)
    if len(buf) < 8:
        return {"valid": False, "error": "truncated_radiotap_header"}

    version, _pad, rt_len, present = struct.unpack_from("<BBHI", buf, 0)
    if version != 0:
        return {"valid": False, "error": f"unsupported_radiotap_version_{version}"}
    if rt_len < 8 or rt_len > len(buf):
        return {"valid": False, "error": f"invalid_radiotap_length_{rt_len}"}

    # Skip any extended present bitmasks (bit 31 set).
    pos = 8
    cur_present = present
    while cur_present & 0x80000000:
        if pos + 4 > rt_len:
            return {"valid": False, "error": "truncated_extended_present"}
        (cur_present,) = struct.unpack_from("<I", buf, pos)
        pos += 4

    channel_mhz = None
    rssi_dbm = None
    for bit_idx, size, align, name in _RADIOTAP_FIELDS:
        if not (present & (1 << bit_idx)):
            continue
        pos = _align_up(pos, align)
        if pos + size > rt_len:
            break
        if name == "channel":
            freq, _flags = struct.unpack_from("<HH", buf, pos)
            if freq > 0:
                channel_mhz = freq
        elif name == "dbm_antsignal":
            (sig,) = struct.unpack_from("<b", buf, pos)
            rssi_dbm = sig
        pos += size

    dot11 = buf[rt_len:]
    if len(dot11) < 2:
        return {"valid": False, "error": "truncated_80211_frame_control"}

    (fc,) = struct.unpack_from("<H", dot11, 0)
    frame_type = (fc >> 2) & 0x3
    frame_subtype = (fc >> 4) & 0xF

    return {
        "valid": True,
        "radiotap_version": version,
        "radiotap_len": rt_len,
        "present": present,
        "channel_mhz": channel_mhz,
        "rssi_dbm": rssi_dbm,
        "frame_type": frame_type,
        "frame_type_name": FRAME_TYPE_NAMES.get(frame_type, "unknown"),
        "frame_subtype": frame_subtype,
        "frame_len": len(buf),
    }


def analyze_dmesg_diagnostics(dmesg_text):
    """Extract prima/WCN/con_mode lines from dmesg and detect firmware rejections."""
    matched_lines = []
    signatures = []
    seen_sigs = set()
    for raw_line in (dmesg_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _DMESG_RELEVANT_RE.search(line):
            matched_lines.append(line)
        for sig_name, pattern in _FIRMWARE_REJECTION_PATTERNS:
            if pattern.search(line) and sig_name not in seen_sigs:
                seen_sigs.add(sig_name)
                signatures.append(sig_name)
    return {
        "matched_lines": matched_lines[-80:],
        "rejection_signatures": signatures,
        "firmware_rejected": bool(signatures),
    }


def classify_probe_result(
    *,
    device,
    duration_s,
    deadman_s,
    lease_path,
    iface,
    con_mode_before,
    con_mode_during,
    con_mode_after,
    con_mode_write_ok,
    con_mode_write_error,
    arphrd_type,
    capture_result,
    dmesg_diag,
    deadman_armed,
    deadman_pid,
    deadman_cancelled,
):
    """Classify driver/firmware behavior into a structured JSON report."""
    frames_total = int(capture_result.get("frames_total", 0) or 0)
    radiotap_valid = int(capture_result.get("radiotap_valid", 0) or 0)
    capture_err = capture_result.get("error")
    fw_rejected = bool(dmesg_diag.get("firmware_rejected"))

    if not con_mode_write_ok:
        status = "FIRMWARE_REJECTED_CON_MODE_4" if fw_rejected else "SYSFS_WRITE_FAILED"
    elif fw_rejected:
        status = "FIRMWARE_REJECTED_CON_MODE_4"
    elif radiotap_valid > 0:
        status = "PASS_RADIOTAP_CAPTURED"
    elif capture_err:
        status = "CAPTURE_ERROR"
    else:
        status = "DRIVER_ACCEPTED_NO_FRAMES"

    fallback_required = status in (
        "FIRMWARE_REJECTED_CON_MODE_4",
        "SYSFS_WRITE_FAILED",
    ) or (status == "DRIVER_ACCEPTED_NO_FRAMES" and arphrd_type not in (ARPHRD_IEEE80211_RADIOTAP, ARPHRD_IEEE80211))

    return {
        "schema_version": 1,
        "ts": time.strftime("%FT%T%z"),
        "status": status,
        "transport": {
            "type": "usb_adb",
            "serial": device.get("serial", ""),
            "usb": device.get("usb", ""),
            "model": device.get("model", ""),
        },
        "window": {
            "duration_s": duration_s,
            "deadman_s": deadman_s,
            "lease_path": lease_path,
        },
        "con_mode": {
            "before": con_mode_before,
            "during": con_mode_during,
            "after": con_mode_after,
            "write_ok": bool(con_mode_write_ok),
            "write_error": con_mode_write_error or None,
            "restored": str(con_mode_after).strip() == "0",
        },
        "interface": {
            "name": iface,
            "arphrd_type": arphrd_type,
            "is_radiotap_arphrd": arphrd_type == ARPHRD_IEEE80211_RADIOTAP,
        },
        "capture": {
            "frames_total": frames_total,
            "radiotap_valid": radiotap_valid,
            "frame_types": capture_result.get("frame_types", {}),
            "channels_mhz": capture_result.get("channels_mhz", []),
            "rssi_dbm_min": capture_result.get("rssi_dbm_min"),
            "rssi_dbm_max": capture_result.get("rssi_dbm_max"),
            "error": capture_err,
        },
        "dmesg": dmesg_diag,
        "deadman": {
            "armed": bool(deadman_armed),
            "pid": deadman_pid,
            "cancelled": bool(deadman_cancelled),
        },
        "fallback_patch": {
            "required": fallback_required,
            "path": FALLBACK_PATCH_RELPATH,
            "target_kernel": TARGET_KERNEL_VERSION,
            "target_commit": TARGET_KERNEL_COMMIT,
        },
    }


def _build_remote_capture_python(iface, duration_s, max_frames=200):
    """Build a compact stdlib-only on-device Python script to capture radiotap frames."""
    code = f"""
import json, socket, struct, time
iface = {iface!r}
dur = {float(duration_s)!r}
max_frames = {int(max_frames)!r}
res = {{"frames_total": 0, "radiotap_valid": 0, "frame_types": {{}}, "channels_mhz": [], "rssi_dbm_min": None, "rssi_dbm_max": None, "error": None}}
try:
    s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
    s.bind((iface, 0))
    s.settimeout(0.5)
except Exception as e:
    res["error"] = str(e)
    print(json.dumps(res))
    raise SystemExit(0)
t_end = time.monotonic() + dur
chans = set()
ft_names = {{0: "mgmt", 1: "ctrl", 2: "data", 3: "ext"}}
try:
    while time.monotonic() < t_end and res["frames_total"] < max_frames:
        try:
            pkt = s.recv(4096)
        except socket.timeout:
            continue
        except Exception as e:
            res["error"] = str(e)
            break
        if not pkt:
            continue
        res["frames_total"] += 1
        if len(pkt) >= 10:
            ver, _pad, rlen, present = struct.unpack_from("<BBHI", pkt, 0)
            if ver == 0 and 8 <= rlen <= len(pkt) - 2:
                res["radiotap_valid"] += 1
                pos = 8
                cp = present
                while cp & 0x80000000 and pos + 4 <= rlen:
                    (cp,) = struct.unpack_from("<I", pkt, pos)
                    pos += 4
                for bit, sz, al in ((0,8,8),(1,1,1),(2,1,1),(3,4,2),(4,2,2),(5,1,1)):
                    if not (present & (1 << bit)):
                        continue
                    rem = pos % al
                    if rem:
                        pos += al - rem
                    if pos + sz > rlen:
                        break
                    if bit == 3:
                        f, _ = struct.unpack_from("<HH", pkt, pos)
                        if f > 0:
                            chans.add(f)
                    elif bit == 5:
                        (sig,) = struct.unpack_from("<b", pkt, pos)
                        if res["rssi_dbm_min"] is None or sig < res["rssi_dbm_min"]:
                            res["rssi_dbm_min"] = sig
                        if res["rssi_dbm_max"] is None or sig > res["rssi_dbm_max"]:
                            res["rssi_dbm_max"] = sig
                    pos += sz
                (fc,) = struct.unpack_from("<H", pkt, rlen)
                fn = ft_names.get((fc >> 2) & 3, "unknown")
                res["frame_types"][fn] = res["frame_types"].get(fn, 0) + 1
finally:
    s.close()
res["channels_mhz"] = sorted(chans)
print(json.dumps(res))
""".strip()
    return code


class AdbRunner:
    """Thin wrapper around host `adb` invocations."""

    def __init__(self, adb_bin="adb", serial=None, use_su=True):
        self.adb_bin = adb_bin
        self.serial = serial
        self.use_su = use_su

    def run_adb(self, args, timeout=15):
        cmd = [self.adb_bin]
        if self.serial:
            cmd.extend(["-s", self.serial])
        cmd.extend(args)
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )

    def devices_long(self, timeout=10):
        return self.run_adb(["devices", "-l"], timeout=timeout)

    def shell(self, command, timeout=20, root=None):
        want_root = self.use_su if root is None else root
        if want_root:
            remote_cmd = f"su -c {shlex.quote(command)}"
        else:
            remote_cmd = command
        return self.run_adb(["shell", remote_cmd], timeout=timeout)


def _read_remote_int(runner, path):
    proc = runner.shell(f"cat {shlex.quote(path)} 2>/dev/null || true", timeout=10)
    raw = (proc.stdout or "").strip()
    try:
        return int(raw)
    except ValueError:
        return None


def _read_remote_text(runner, path):
    proc = runner.shell(f"cat {shlex.quote(path)} 2>/dev/null || true", timeout=10)
    return (proc.stdout or "").strip()


def run_probe(
    *,
    adb_bin="adb",
    serial=None,
    duration_s=DEFAULT_DURATION_S,
    deadman_grace_s=DEFAULT_DEADMAN_GRACE_S,
    iface=DEFAULT_IFACE,
    con_mode_path=DEFAULT_CON_MODE_PATH,
    lease_path=DEFAULT_LEASE_PATH,
    use_su=True,
    restore_wifi=True,
    remote_python="python3",
    env=None,
):
    """Execute the full bounded USB ADB con_mode=4 probe lifecycle."""
    # Step 1: Enforce non-SSH and bounded window BEFORE touching ADB or device.
    check_ssh_environment(env=env)
    dur, deadman_s = validate_window(duration_s, deadman_grace_s)

    probe_runner = AdbRunner(adb_bin=adb_bin, serial=None, use_su=use_su)
    try:
        dev_proc = probe_runner.devices_long(timeout=10)
    except FileNotFoundError as exc:
        raise TransportError(f"ADB binary '{adb_bin}' not found on host PATH.") from exc
    if dev_proc.returncode != 0:
        raise TransportError(
            f"`{adb_bin} devices -l` failed (rc={dev_proc.returncode}): {(dev_proc.stderr or '').strip()}"
        )
    devices = parse_adb_devices_long(dev_proc.stdout)
    selected = select_usb_adb_device(devices, requested_serial=serial)

    runner = AdbRunner(adb_bin=adb_bin, serial=selected["serial"], use_su=use_su)

    con_mode_before = _read_remote_text(runner, con_mode_path)
    lease_payload = monitor_lease.build_lease_payload(
        duration_s=dur,
        deadman_s=deadman_s,
        serial=selected["serial"],
        iface=iface,
    )
    lease_b64 = base64.b64encode(json.dumps(lease_payload).encode("utf-8")).decode("ascii")
    lease_dir = os.path.dirname(lease_path) or "/data/adb/edge-core"

    deadman_armed = False
    deadman_pid = None
    deadman_cancelled = False
    con_mode_write_ok = False
    con_mode_write_error = ""
    con_mode_during = ""
    con_mode_after = ""
    arphrd_type = None
    capture_result = {
        "frames_total": 0,
        "radiotap_valid": 0,
        "frame_types": {},
        "channels_mhz": [],
        "rssi_dbm_min": None,
        "rssi_dbm_max": None,
        "error": None,
    }
    dmesg_text = ""

    # Step 2: Write cooperative monitor lease file atomically on-device.
    write_lease_cmd = (
        f"mkdir -p {shlex.quote(lease_dir)} && "
        f"printf '%s' {shlex.quote(lease_b64)} | base64 -d > {shlex.quote(lease_path + '.tmp')} && "
        f"mv {shlex.quote(lease_path + '.tmp')} {shlex.quote(lease_path)}"
    )
    lease_proc = runner.shell(write_lease_cmd, timeout=15)
    if lease_proc.returncode != 0:
        raise RuntimeError(
            f"Failed to write monitor lease {lease_path}: {(lease_proc.stderr or lease_proc.stdout).strip()}"
        )

    try:
        # Step 3: Arm detached on-device dead-man restore timer BEFORE writing con_mode.
        dm_cmd = build_deadman_shell_command(
            deadman_s=deadman_s,
            con_mode_path=con_mode_path,
            lease_path=lease_path,
            iface=iface,
            restore_wifi=restore_wifi,
        )
        dm_proc = runner.shell(dm_cmd, timeout=15)
        if dm_proc.returncode != 0:
            raise RuntimeError(
                f"Failed to arm on-device dead-man timer: {(dm_proc.stderr or dm_proc.stdout).strip()}"
            )
        pid_str = (dm_proc.stdout or "").strip().splitlines()[-1].strip() if (dm_proc.stdout or "").strip() else ""
        if pid_str.isdigit():
            deadman_pid = int(pid_str)
        deadman_armed = True

        # Step 4: Switch con_mode=4 and bring interface up.
        switch_cmd = (
            f"printf '4\\n' > {shlex.quote(con_mode_path)}"
            + (f" && (ip link set {shlex.quote(iface)} up 2>/dev/null || true)" if restore_wifi else "")
        )
        sw_proc = runner.shell(switch_cmd, timeout=15)
        con_mode_during = _read_remote_text(runner, con_mode_path)
        if sw_proc.returncode == 0 and con_mode_during == "4":
            con_mode_write_ok = True
        else:
            con_mode_write_ok = False
            con_mode_write_error = (
                (sw_proc.stderr or sw_proc.stdout or "").strip()
                or f"con_mode readback='{con_mode_during}' (rc={sw_proc.returncode})"
            )

        # Step 5: Inspect interface ARPHRD type and probe raw 802.11 radiotap capture.
        arphrd_type = _read_remote_int(runner, f"/sys/class/net/{iface}/type")
        if con_mode_write_ok:
            cap_py = _build_remote_capture_python(iface=iface, duration_s=dur)
            cap_b64 = base64.b64encode(cap_py.encode("utf-8")).decode("ascii")
            cap_cmd = (
                f"PY={shlex.quote(remote_python)}; "
                f"if ! command -v \"$PY\" >/dev/null 2>&1; then "
                f"  if [ -x /data/local/linux/usr/bin/python3 ]; then PY=/data/local/linux/usr/bin/python3; fi; "
                f"fi; "
                f"printf '%s' {shlex.quote(cap_b64)} | base64 -d | \"$PY\" -"
            )
            cap_proc = runner.shell(cap_cmd, timeout=int(dur) + 20)
            out_lines = [ln.strip() for ln in (cap_proc.stdout or "").splitlines() if ln.strip()]
            if out_lines:
                try:
                    parsed_cap = json.loads(out_lines[-1])
                    if isinstance(parsed_cap, dict):
                        capture_result.update(parsed_cap)
                except ValueError:
                    capture_result["error"] = f"unparseable_capture_output: {out_lines[-1][:200]}"
            elif cap_proc.returncode != 0:
                capture_result["error"] = (cap_proc.stderr or "").strip() or f"capture_rc_{cap_proc.returncode}"

        # Step 6: Collect recent kernel dmesg diagnostics.
        dmesg_proc = runner.shell("dmesg | tail -n 200 2>/dev/null || true", timeout=15)
        dmesg_text = dmesg_proc.stdout or ""
    finally:
        # Step 7: Always restore con_mode=0, remove lease, and cancel dead-man timer.
        restore_steps = []
        if restore_wifi:
            restore_steps.append(f"ip link set {shlex.quote(iface)} down 2>/dev/null || true")
        restore_steps.append(
            f"printf '0\\n' > {shlex.quote(con_mode_path)} 2>/dev/null || echo 0 > {shlex.quote(con_mode_path)} 2>/dev/null || true"
        )
        if restore_wifi:
            restore_steps.append(f"ip link set {shlex.quote(iface)} up 2>/dev/null || true")
            restore_steps.append("svc wifi enable 2>/dev/null || true")
        restore_steps.append(f"rm -f {shlex.quote(lease_path)}")
        runner.shell("; ".join(restore_steps), timeout=15)
        con_mode_after = _read_remote_text(runner, con_mode_path)
        if deadman_pid is not None:
            kill_proc = runner.shell(f"kill {deadman_pid} 2>/dev/null || true", timeout=10)
            deadman_cancelled = kill_proc.returncode == 0

    dmesg_diag = analyze_dmesg_diagnostics(dmesg_text)
    return classify_probe_result(
        device=selected,
        duration_s=dur,
        deadman_s=deadman_s,
        lease_path=lease_path,
        iface=iface,
        con_mode_before=con_mode_before,
        con_mode_during=con_mode_during,
        con_mode_after=con_mode_after,
        con_mode_write_ok=con_mode_write_ok,
        con_mode_write_error=con_mode_write_error,
        arphrd_type=arphrd_type,
        capture_result=capture_result,
        dmesg_diag=dmesg_diag,
        deadman_armed=deadman_armed,
        deadman_pid=deadman_pid,
        deadman_cancelled=deadman_cancelled,
    )


def build_arg_parser():
    p = argparse.ArgumentParser(
        description=(
            "Host USB ADB prima con_mode=4 monitor probe with detached on-device "
            "dead-man restore timer and cooperative daemon lease."
        )
    )
    p.add_argument("--serial", default=os.environ.get("ANDROID_SERIAL"), help="USB ADB device serial")
    p.add_argument("--adb-bin", default="adb", help="Path to adb binary (default: adb)")
    p.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_DURATION_S,
        help=f"Bounded monitor probe duration in seconds (default: {DEFAULT_DURATION_S}, max: {MAX_DURATION_S})",
    )
    p.add_argument(
        "--deadman-grace",
        type=float,
        default=DEFAULT_DEADMAN_GRACE_S,
        help=f"Extra seconds before on-device dead-man timer restores con_mode=0 (default: {DEFAULT_DEADMAN_GRACE_S})",
    )
    p.add_argument("--iface", default=DEFAULT_IFACE, help=f"Wi-Fi interface name (default: {DEFAULT_IFACE})")
    p.add_argument("--con-mode-path", default=DEFAULT_CON_MODE_PATH, help="Sysfs con_mode path")
    p.add_argument("--lease-path", default=DEFAULT_LEASE_PATH, help="On-device cooperative lease path")
    p.add_argument("--no-su", action="store_true", help="Do not wrap remote shell commands in `su -c`")
    p.add_argument("--no-wifi-restore", action="store_true", help="Skip ip/svc wifi commands (for testing)")
    p.add_argument("--remote-python", default="python3", help="Python 3 binary on device for raw capture")
    p.add_argument("--output", default=None, help="Optional path to write structured JSON report")
    return p


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    # Handle SIGTERM gracefully so finally block restores con_mode=0 when possible.
    signal.signal(signal.SIGTERM, lambda _s, _f: (_ for _ in ()).throw(SystemExit(143)))
    try:
        report = run_probe(
            adb_bin=args.adb_bin,
            serial=args.serial,
            duration_s=args.duration,
            deadman_grace_s=args.deadman_grace,
            iface=args.iface,
            con_mode_path=args.con_mode_path,
            lease_path=args.lease_path,
            use_su=not args.no_su,
            restore_wifi=not args.no_wifi_restore,
            remote_python=args.remote_python,
        )
    except (TransportError, ValueError, RuntimeError) as exc:
        err_doc = {
            "schema_version": 1,
            "status": "REFUSED_TRANSPORT" if isinstance(exc, TransportError) else "ERROR",
            "error": str(exc),
        }
        print(json.dumps(err_doc, indent=2), file=sys.stderr)
        return 2 if isinstance(exc, TransportError) else 1

    rendered = json.dumps(report, indent=2)
    print(rendered)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(rendered + "\n")
    return 0 if report.get("status") == "PASS_RADIOTAP_CAPTURED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
