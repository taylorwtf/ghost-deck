#!/usr/bin/python3
"""sensor_daemon.py - GHOST presence/motion/light logger.

Supports dual sensor backends:
  1. Legacy evdev (/dev/input/event* via /proc/bus/input/devices)
  2. Android SensorManager SLPI/QMI bridge (/data/adb/edge-core/sensor_bridge/sensor_bridge.json)

Writes 1 Hz JSONL ``sensor_tick`` records to /data/local/sensors.jsonl
(chroot view; host path /data/local/linux/data/local/sensors.jsonl so the
Mac export can pull it). Single instance via flock and bounded rotation via
RotatingJsonlWriter.
"""
import argparse
import errno
import fcntl
import json
import os
import signal
import struct
import sys
import time

LOCK = "/root/deck/sensor_daemon.lock"
OUT = "/data/local/sensors.jsonl"
INPUT_DEVICES_PATH = "/proc/bus/input/devices"
MAX_LOG_BYTES = int(os.environ.get("SENSOR_MAX_LOG_BYTES", str(10 * 1024 * 1024)))
LOG_BACKUPS = int(os.environ.get("SENSOR_LOG_BACKUPS", "1"))

VALID_BACKENDS = ("auto", "evdev", "bridge")
BRIDGE_REQUIRED_SENSORS = ("accel", "gyro", "mag")
BRIDGE_OPTIONAL_SENSORS = ("baro",)
DEFAULT_TICK_INTERVAL = 1.0
DEFAULT_POLL_INTERVAL = 0.25
DEFAULT_STANDBY_INTERVAL = 5.0

for _p in (os.path.dirname(os.path.abspath(__file__)), "/root/deck"):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)
from sensor_bridge import (
    DEFAULT_BRIDGE_FILENAME,
    DEFAULT_BRIDGE_STALE_SEC,
    SENSOR_UNITS,
    STATUS_LIVE,
    STATUS_STANDBY_NO_HARDWARE,
    SensorBridgeBackend,
    get_bridge_dir,
)
from state_io import RotatingJsonlWriter


def open_log_writer(path=None, max_bytes=None, backup_count=None):
    return RotatingJsonlWriter(
        path or OUT,
        max_bytes=MAX_LOG_BYTES if max_bytes is None else max_bytes,
        backup_count=LOG_BACKUPS if backup_count is None else backup_count,
    )


def emit(writer, rec):
    if hasattr(writer, "write_record"):
        writer.write_record(rec)
    else:
        writer.write(json.dumps(rec, sort_keys=True) + "\n")
        writer.flush()


def input_map(devices_path=None):
    """Map device name -> /dev/input/eventX from /proc/bus/input/devices."""
    path = INPUT_DEVICES_PATH if devices_path is None else devices_path
    m = {}
    cur = None
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("N: Name="):
                    cur = line[8:].strip('"')
                elif line.startswith("H: Handlers=") and cur:
                    for tok in line.split("=", 1)[1].split():
                        if tok.startswith("event"):
                            m[cur] = "/dev/input/" + tok
                            cur = None
    except OSError:
        return {}
    return m


EVT = struct.Struct("<qqHHi")  # sec usec type code value (arm64, 24 bytes)


def read_ev(f):
    b = f.read(24)
    if len(b) < 24:
        return None
    sec, usec, typ, code, val = EVT.unpack(b)
    return (typ, code, val)


def open_node(path):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    return os.fdopen(fd, "rb", buffering=0)


def acquire_lock(lock_path=None):
    path = LOCK if lock_path is None else lock_path
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        raise OSError(errno.ENOENT, "Lockfile directory does not exist", parent)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        lf = os.fdopen(fd, "r+")
    except Exception:
        os.close(fd)
        raise
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        lf.close()
        if e.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
            return None
        raise
    lf.seek(0)
    lf.truncate(0)
    lf.write(str(os.getpid()))
    lf.flush()
    return lf


def discover_evdev_nodes(devices_path=None):
    """Discover and open matching evdev sensor nodes."""
    m = input_map(devices_path)
    want = {
        "accel": ("accel",),
        "gyro": ("gyro",),
        "light": ("light", "als"),
        "mag": ("magn", "compass"),
        "prox": ("prox", "prs"),
    }
    nodes = {}
    for name, path in m.items():
        n = name.lower()
        for label, keys in want.items():
            if label in nodes:
                continue
            if any(k in n for k in keys):
                try:
                    nodes[label] = open_node(path)
                except OSError:
                    pass
    return m, nodes


def _env_float(name, default, minimum=0.01):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    if val < minimum:
        return minimum
    return val


def build_arg_parser():
    env_backend = os.environ.get("SENSOR_BACKEND", "auto").strip().lower() or "auto"
    parser = argparse.ArgumentParser(
        description="GHOST sensor daemon (evdev + Android SLPI/QMI SensorManager bridge)"
    )
    parser.add_argument(
        "--backend",
        choices=VALID_BACKENDS,
        default=env_backend,
        help="Sensor backend mode: auto (evdev then bridge), evdev, or bridge",
    )
    parser.add_argument(
        "--bridge-dir",
        default=None,
        help="Android sensor bridge directory (default: SENSOR_BRIDGE_DIR / DECK_LAB_SENSOR_BRIDGE_DIR / /data/adb/edge-core/sensor_bridge)",
    )
    parser.add_argument(
        "--bridge-filename",
        default=os.environ.get("SENSOR_BRIDGE_FILENAME", DEFAULT_BRIDGE_FILENAME).strip()
        or DEFAULT_BRIDGE_FILENAME,
        help="Snapshot filename inside bridge directory (default: sensor_bridge.json)",
    )
    parser.add_argument(
        "--stale-sec",
        type=float,
        default=_env_float("SENSOR_BRIDGE_STALE_SEC", DEFAULT_BRIDGE_STALE_SEC, minimum=0.1),
        help="Maximum bridge snapshot age in seconds before reporting STANDBY_BRIDGE_STALE",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="Output JSONL path (default: /data/local/sensors.jsonl)",
    )
    parser.add_argument(
        "--lock",
        default=None,
        help="Single-instance lockfile path (default: /root/deck/sensor_daemon.lock)",
    )
    parser.add_argument(
        "--input-devices",
        default=None,
        help="Path to /proc/bus/input/devices (default: /proc/bus/input/devices)",
    )
    parser.add_argument(
        "--tick-interval",
        type=float,
        default=_env_float("SENSOR_TICK_INTERVAL", DEFAULT_TICK_INTERVAL, minimum=0.05),
        help="Live sensor_tick emission interval in seconds (default: 1.0)",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=_env_float("SENSOR_POLL_INTERVAL", DEFAULT_POLL_INTERVAL, minimum=0.02),
        help="Internal sensor poll interval in seconds (default: 0.25)",
    )
    parser.add_argument(
        "--standby-interval",
        type=float,
        default=_env_float("SENSOR_STANDBY_INTERVAL", DEFAULT_STANDBY_INTERVAL, minimum=0.1),
        help="Bounded heartbeat interval in seconds while remaining in standby (default: 5.0)",
    )
    return parser


def _sleep_interruptible(seconds, stop_flag):
    deadline = time.monotonic() + max(0.0, float(seconds))
    while not stop_flag["stop"]:
        rem = deadline - time.monotonic()
        if rem <= 0.0:
            break
        time.sleep(min(0.05, rem))


class _BridgeTickAggregator:
    """Aggregates validated bridge snapshots into 1 Hz sensor_tick records."""

    def __init__(self):
        self.latest_snapshot = None
        self.sensors = {
            stype: {
                "n": 0,
                "max_abs": None,
                "last": None,
                "status": STATUS_STANDBY_NO_HARDWARE,
            }
            for stype in BRIDGE_REQUIRED_SENSORS + BRIDGE_OPTIONAL_SENSORS
        }

    def update(self, snapshot):
        self.latest_snapshot = snapshot
        for stype in BRIDGE_REQUIRED_SENSORS + BRIDGE_OPTIONAL_SENSORS:
            reading = snapshot.sensors.get(stype)
            acc = self.sensors[stype]
            if reading is not None and reading.status == STATUS_LIVE and reading.values is not None:
                acc["n"] += 1
                cur_max = max(abs(v) for v in reading.values.values())
                if acc["max_abs"] is None or cur_max > acc["max_abs"]:
                    acc["max_abs"] = cur_max
                acc["last"] = dict(reading.values)
                acc["status"] = STATUS_LIVE
            else:
                acc["n"] = 0
                acc["max_abs"] = None
                acc["last"] = None
                acc["status"] = (
                    reading.status if reading is not None else snapshot.status
                )

    def flush(self, now):
        snap = self.latest_snapshot
        source = (snap.source if snap and snap.source else "android_bridge")
        status = snap.status if snap is not None else STATUS_STANDBY_NO_HARDWARE
        rec = {
            "ts": now,
            "type": "sensor_tick",
            "source": source,
            "status": status,
        }
        if snap is not None and snap.status != STATUS_LIVE and snap.error:
            rec["error"] = snap.error

        for stype in BRIDGE_REQUIRED_SENSORS:
            acc = self.sensors[stype]
            rec[stype] = {
                "n": acc["n"],
                "max_abs": round(acc["max_abs"], 4) if acc["max_abs"] is not None else None,
                "last": acc["last"],
                "unit": SENSOR_UNITS[stype],
                "status": acc["status"],
            }
            acc["n"] = 0
            acc["max_abs"] = None
            if acc["status"] != STATUS_LIVE:
                acc["last"] = None

        for stype in BRIDGE_OPTIONAL_SENSORS:
            acc = self.sensors[stype]
            if acc["status"] == STATUS_LIVE or (
                status == STATUS_LIVE and acc["status"] != STATUS_STANDBY_NO_HARDWARE
            ):
                rec[stype] = {
                    "n": acc["n"],
                    "max_abs": round(acc["max_abs"], 4) if acc["max_abs"] is not None else None,
                    "last": acc["last"],
                    "unit": SENSOR_UNITS[stype],
                    "status": acc["status"],
                }
            acc["n"] = 0
            acc["max_abs"] = None
            if acc["status"] != STATUS_LIVE:
                acc["last"] = None

        return rec


def run_evdev_loop(writer, nodes, stop_flag, tick_interval=1.0, poll_interval=0.25):
    agg = {k: {"n": 0, "max_abs": 0.0, "last": None} for k in nodes}
    last_write = 0.0
    try:
        while not stop_flag["stop"]:
            for label, f in nodes.items():
                for _ in range(64):
                    ev = read_ev(f)
                    if ev is None:
                        break
                    typ, code, val = ev
                    if typ in (1, 3):  # EV_KEY / EV_ABS
                        a = agg[label]
                        a["n"] += 1
                        av = abs(val)
                        if av > a["max_abs"]:
                            a["max_abs"] = av
                        a["last"] = val
            now = time.time()
            if now - last_write >= tick_interval:
                rec = {"ts": now, "type": "sensor_tick", "source": "evdev"}
                for label, a in agg.items():
                    rec[label] = {
                        "n": a["n"],
                        "max_abs": round(a["max_abs"], 1),
                        "last": a["last"],
                    }
                    a["n"] = 0
                    a["max_abs"] = 0.0
                emit(writer, rec)
                last_write = now
            _sleep_interruptible(poll_interval, stop_flag)
    finally:
        for f in nodes.values():
            try:
                f.close()
            except OSError:
                pass


def run_bridge_loop(
    writer,
    backend,
    stop_flag,
    tick_interval=1.0,
    poll_interval=0.25,
    standby_interval=5.0,
):
    agg = _BridgeTickAggregator()
    last_write = 0.0
    last_emitted_status = None
    while not stop_flag["stop"]:
        now = time.time()
        snap = backend.read_snapshot(now=now)
        agg.update(snap)

        status_changed = snap.status != last_emitted_status
        if snap.status == STATUS_LIVE:
            should_emit = status_changed or (now - last_write >= tick_interval)
        else:
            should_emit = status_changed or (now - last_write >= standby_interval)

        if should_emit:
            rec = agg.flush(now)
            emit(writer, rec)
            last_write = now
            last_emitted_status = snap.status

        _sleep_interruptible(poll_interval, stop_flag)


def main(argv=None):
    parser = build_arg_parser()
    args = parser.parse_args([] if argv is None else argv)

    if args.backend not in VALID_BACKENDS:
        print(
            "[sensor_daemon] invalid backend %r (expected one of %s)"
            % (args.backend, ", ".join(VALID_BACKENDS)),
            file=sys.stderr,
            flush=True,
        )
        sys.exit(2)

    lock_path = LOCK if args.lock is None else args.lock
    out_path = OUT if args.out is None else args.out
    devices_path = (
        os.environ.get("SENSOR_INPUT_DEVICES_PATH", "").strip() or INPUT_DEVICES_PATH
        if args.input_devices is None
        else args.input_devices
    )
    bridge_dir = args.bridge_dir if args.bridge_dir is not None else get_bridge_dir()
    stale_sec = max(0.1, float(args.stale_sec))
    tick_interval = max(0.05, float(args.tick_interval))
    poll_interval = max(0.02, float(args.poll_interval))
    standby_interval = max(0.1, float(args.standby_interval))

    try:
        lock = acquire_lock(lock_path)
    except OSError as e:
        print(
            "[sensor_daemon] failed to open lockfile %s: %s" % (lock_path, e),
            file=sys.stderr,
            flush=True,
        )
        sys.exit(1)
    if lock is None:
        print(
            "[sensor_daemon] another instance holds %s — exiting" % lock_path,
            flush=True,
        )
        sys.exit(0)

    stop_flag = {"stop": False}

    def _handle_signal(_signum, _frame):
        stop_flag["stop"] = True

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    writer = open_log_writer(path=out_path)
    try:
        seen = {}
        nodes = {}
        if args.backend in ("auto", "evdev"):
            seen, nodes = discover_evdev_nodes(devices_path=devices_path)

        if args.backend == "evdev":
            if not nodes:
                emit(
                    writer,
                    {
                        "ts": time.time(),
                        "type": "init",
                        "backend": "evdev",
                        "error": "no input nodes",
                        "seen": list(seen),
                    },
                )
                sys.exit(1)
            emit(
                writer,
                {
                    "ts": time.time(),
                    "type": "init",
                    "backend": "evdev",
                    "source": "evdev",
                    "nodes": {k: v.name for k, v in nodes.items()},
                },
            )
            run_evdev_loop(
                writer,
                nodes,
                stop_flag,
                tick_interval=tick_interval,
                poll_interval=poll_interval,
            )
            return

        if args.backend == "auto" and nodes:
            emit(
                writer,
                {
                    "ts": time.time(),
                    "type": "init",
                    "backend": "evdev",
                    "source": "evdev",
                    "nodes": {k: v.name for k, v in nodes.items()},
                },
            )
            run_evdev_loop(
                writer,
                nodes,
                stop_flag,
                tick_interval=tick_interval,
                poll_interval=poll_interval,
            )
            return

        # Bridge mode (explicit --backend bridge or auto fallback when no evdev sensor nodes exist)
        backend = SensorBridgeBackend(
            bridge_dir=bridge_dir,
            filename=args.bridge_filename,
            stale_sec=stale_sec,
        )
        initial_snap = backend.read_snapshot()
        emit(
            writer,
            {
                "ts": time.time(),
                "type": "init",
                "backend": "bridge",
                "source": initial_snap.source or "android_bridge",
                "bridge_path": backend.bridge_path,
                "status": initial_snap.status,
                "error": initial_snap.error,
                "seen": list(seen),
            },
        )
        run_bridge_loop(
            writer,
            backend,
            stop_flag,
            tick_interval=tick_interval,
            poll_interval=poll_interval,
            standby_interval=standby_interval,
        )
    finally:
        try:
            writer.close()
        finally:
            try:
                lock.close()
            except OSError:
                pass


if __name__ == "__main__":
    main(sys.argv[1:])
