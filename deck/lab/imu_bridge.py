#!/usr/bin/env python3
"""imu_bridge.py - Android shell-domain IMU motion-gating bridge (TB-X704V).

Queries Android `sensorservice` via `/system/bin/dumpsys sensorservice` (with
shell-UID 2000 fallback when Magisk root binder access is denied) instead of
polling missing `/proc/bus/input/devices` kernel nodes.

Computes real 1 Hz accelerometer norm, variance, gyroscope magnitude, and a
boolean stationary gate from Qualcomm SLPI/QMI sensor events, writing:
  - 1 Hz JSONL rows to `/data/local/sensors.jsonl`
  - Atomic latest state to `/data/adb/edge-core/imu_state.json`

ZERO-MOCK: emits explicit `STANDBY_NO_SLPI_FEED` with null metrics whenever
Android `sensorservice` yields no real samples. Never exits 1 on absent kernel
input nodes. Single-instance enforced via `fcntl.flock`.
"""
import collections
import fcntl
import json
import math
import os
import re
import shlex
import subprocess
import sys
import time

OUT_JSONL = os.environ.get("IMU_OUT_JSONL", "/data/local/sensors.jsonl")
STATE_FILE = os.environ.get("IMU_STATE_FILE", "/data/adb/edge-core/imu_state.json")
LOCK_FILE = os.environ.get("IMU_LOCK_FILE", "/tmp/imu_bridge.lock")
CADENCE_S = float(os.environ.get("IMU_CADENCE_S", "1.0"))
ACCEL_VAR_THRESHOLD = float(os.environ.get("IMU_ACCEL_VAR_THRESHOLD", "0.05"))
GYRO_MAG_THRESHOLD = float(os.environ.get("IMU_GYRO_MAG_THRESHOLD", "0.15"))
WINDOW_SIZE = int(os.environ.get("IMU_WINDOW_SIZE", "10"))
DUMPSYS_TIMEOUT_S = float(os.environ.get("IMU_DUMPSYS_TIMEOUT_S", "5.0"))

_PERM_ERR_RE = re.compile(
    r"(permission denial|can't find service|binder.*denied|securityexception)",
    re.IGNORECASE,
)

# Matches event lines inside `Recent Sensor events:` such as:
#   1 (ts=123456.789012, wall=12:34:56.123) 0.12, -0.05, 9.81,
#   1 (ts=123456.789012) 0.12, -0.05, 9.81
#   0.12, -0.05, 9.81 (123456789)
_EVENT_TS_VALS_RE = re.compile(
    r"ts\s*=\s*([0-9]+(?:\.[0-9]+)?).*?\)\s*"
    r"(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)"
)
_EVENT_PLAIN_VALS_RE = re.compile(
    r"(?:^|[\s\):])(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)"
    r"(?:\s*,|\s*\(|\s*$)"
)
_SENSOR_HDR_RE = re.compile(r"^(.+?):\s*last\s+(\d+)\s+events\b", re.IGNORECASE)


def _is_usable_dump(output):
    if not output or not output.strip():
        return False
    if _PERM_ERR_RE.search(output):
        return False
    return True


def query_sensorservice(cmd_override=None, timeout=DUMPSYS_TIMEOUT_S):
    """Query Android sensorservice, falling back to shell UID 2000 if needed.

    Returns (stdout_text, source_label). Never raises on missing binaries.
    """
    override = cmd_override if cmd_override is not None else os.environ.get("IMU_DUMPSYS_CMD", "").strip()
    if override:
        try:
            argv = shlex.split(override) if isinstance(override, str) else list(override)
            r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
            out = r.stdout or ""
            if r.returncode == 0 and _is_usable_dump(out):
                return out, "dumpsys_sensorservice"
        except Exception:
            pass
        return "", "dumpsys_sensorservice_error"

    direct_cmds = (
        (["/system/bin/dumpsys", "sensorservice"], "dumpsys_sensorservice", {}),
        (["/system/bin/sh", "-c", "PATH=/system/bin:$PATH dumpsys sensorservice"], "dumpsys_sensorservice", {}),
    )
    for argv, src, kwargs in direct_cmds:
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, **kwargs)
            out = r.stdout or ""
            if r.returncode == 0 and _is_usable_dump(out):
                return out, src
        except Exception:
            continue

    # Shell-domain (uid 2000) fallback to bypass Magisk su binder denials.
    shell_cmds = []
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        shell_cmds.append(
            (["/system/bin/dumpsys", "sensorservice"], "dumpsys_sensorservice_uid2000", {"user": 2000, "group": 2000})
        )
    shell_cmds.append(
        (["/system/bin/su", "2000", "-c", "/system/bin/dumpsys sensorservice"], "dumpsys_sensorservice_uid2000", {})
    )
    for argv, src, kwargs in shell_cmds:
        try:
            r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, **kwargs)
            out = r.stdout or ""
            if r.returncode == 0 and _is_usable_dump(out):
                return out, src
        except Exception:
            continue

    return "", "dumpsys_sensorservice_unavailable"


def _classify_sensor_header(name):
    low = name.lower()
    if "uncalibrated" in low:
        return None
    if "accel" in low and "linear" not in low:
        return "accel"
    if "gyro" in low:
        return "gyro"
    return None


def parse_sensorservice(text):
    """Parse Accelerometer and Gyroscope (ts, x, y, z) samples from dumpsys output.

    Returns dict {"accel": [(ts, x, y, z), ...], "gyro": [(ts, x, y, z), ...]}.
    """
    samples = {"accel": [], "gyro": []}
    if not text:
        return samples

    in_recent = False
    cur_kind = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("Recent Sensor events:"):
            in_recent = True
            cur_kind = None
            continue

        # End of Recent Sensor events section when another top-level header begins
        if in_recent and not raw_line[0].isspace():
            hdr_match = _SENSOR_HDR_RE.match(line)
            if hdr_match:
                cur_kind = _classify_sensor_header(hdr_match.group(1))
                continue
            if line.endswith(":") and not _EVENT_TS_VALS_RE.search(line):
                in_recent = False
                cur_kind = None
                continue

        if not in_recent:
            # Also tolerate dumps that omit the "Recent Sensor events:" wrapper
            hdr_match = _SENSOR_HDR_RE.match(line)
            if hdr_match:
                cur_kind = _classify_sensor_header(hdr_match.group(1))
                continue

        if cur_kind is None:
            continue

        m = _EVENT_TS_VALS_RE.search(line)
        if m:
            try:
                ts = float(m.group(1))
                x, y, z = float(m.group(2)), float(m.group(3)), float(m.group(4))
                samples[cur_kind].append((ts, x, y, z))
                continue
            except ValueError:
                pass

        m2 = _EVENT_PLAIN_VALS_RE.search(line)
        if m2:
            try:
                x, y, z = float(m2.group(1)), float(m2.group(2)), float(m2.group(3))
                samples[cur_kind].append((None, x, y, z))
            except ValueError:
                pass

    return samples


def compute_metrics(samples, accel_window=None, accel_var_threshold=ACCEL_VAR_THRESHOLD,
                    gyro_mag_threshold=GYRO_MAG_THRESHOLD):
    """Compute real IMU motion-gating metrics from parsed SLPI/QMI samples.

    Returns dict with status, accel_norm, accel_var, gyro_mag, stationary, samples.
    When no real accel or gyro samples exist, returns STANDBY_NO_SLPI_FEED with None metrics.
    """
    accel_pts = samples.get("accel") or []
    gyro_pts = samples.get("gyro") or []

    if not accel_pts and not gyro_pts:
        return {
            "status": "STANDBY_NO_SLPI_FEED",
            "accel_norm": None,
            "accel_var": None,
            "gyro_mag": None,
            "stationary": None,
            "samples": {"accel": 0, "gyro": 0},
        }

    accel_norm = None
    accel_var = None
    if accel_pts:
        norms = [math.sqrt(x * x + y * y + z * z) for (_, x, y, z) in accel_pts]
        accel_norm = round(sum(norms) / len(norms), 4)
        if accel_window is not None:
            if len(norms) >= 2:
                calc_norms = norms
            else:
                accel_window.append(norms[0])
                calc_norms = list(accel_window)
        else:
            calc_norms = norms
        mean_n = sum(calc_norms) / len(calc_norms)
        accel_var = round(sum((v - mean_n) ** 2 for v in calc_norms) / len(calc_norms), 6)

    gyro_mag = None
    if gyro_pts:
        gmags = [math.sqrt(x * x + y * y + z * z) for (_, x, y, z) in gyro_pts]
        gyro_mag = round(sum(gmags) / len(gmags), 4)

    accel_ok = True if accel_var is None else (accel_var <= accel_var_threshold)
    gyro_ok = True if gyro_mag is None else (gyro_mag <= gyro_mag_threshold)
    stationary = bool(accel_ok and gyro_ok)

    return {
        "status": "LIVE",
        "accel_norm": accel_norm,
        "accel_var": accel_var,
        "gyro_mag": gyro_mag,
        "stationary": stationary,
        "samples": {"accel": len(accel_pts), "gyro": len(gyro_pts)},
    }


def write_outputs(rec, jsonl_path=OUT_JSONL, state_path=STATE_FILE):
    """Append JSONL tick and atomically replace imu_state.json."""
    jdir = os.path.dirname(jsonl_path)
    if jdir:
        os.makedirs(jdir, exist_ok=True)
    with open(jsonl_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, sort_keys=True) + "\n")
        fh.flush()

    sdir = os.path.dirname(state_path)
    if sdir:
        os.makedirs(sdir, exist_ok=True)
    tmp = state_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rec, fh, sort_keys=True)
        fh.flush()
    os.replace(tmp, state_path)


def poll_once(accel_window=None, jsonl_path=OUT_JSONL, state_path=STATE_FILE,
              cmd_override=None):
    """Execute one sensorservice poll cycle and write outputs."""
    now = time.time()
    text, src = query_sensorservice(cmd_override=cmd_override)
    samples = parse_sensorservice(text)
    metrics = compute_metrics(samples, accel_window=accel_window)
    rec = {
        "ts": now,
        "ts_iso": time.strftime("%FT%T%z"),
        "type": "imu_tick",
        "src": src,
        **metrics,
    }
    write_outputs(rec, jsonl_path=jsonl_path, state_path=state_path)
    return rec


def acquire_lock(lock_path=LOCK_FILE):
    ldir = os.path.dirname(lock_path)
    if ldir:
        os.makedirs(ldir, exist_ok=True)
    lf = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lf.close()
        return None
    lf.write(str(os.getpid()))
    lf.flush()
    return lf


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    once = "--once" in args

    lf = acquire_lock(LOCK_FILE)
    if lf is None:
        print("[imu_bridge] another instance holds %s — exiting" % LOCK_FILE, flush=True)
        return 0

    accel_window = collections.deque(maxlen=max(2, WINDOW_SIZE))
    print("[imu_bridge] start pid=%d cadence=%.1fs out=%s state=%s"
          % (os.getpid(), CADENCE_S, OUT_JSONL, STATE_FILE), flush=True)

    try:
        while True:
            t0 = time.time()
            try:
                poll_once(accel_window=accel_window, jsonl_path=OUT_JSONL, state_path=STATE_FILE)
            except Exception as e:
                print("[imu_bridge] cycle error: %r" % e, flush=True)
            if once:
                break
            dt = time.time() - t0
            time.sleep(max(0.1, CADENCE_S - dt))
    finally:
        try:
            lf.close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
