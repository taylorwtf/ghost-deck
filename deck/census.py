#!/usr/bin/env python3
"""Fleet census and tether diagnostics for Ghost Deck."""

import argparse
import json
import os
import re
import subprocess
import sys
import time

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)

try:
    from deck_supervisor import CORE_DAEMON_REL as _SUPERVISOR_CORE_DAEMON_REL
except Exception:
    _SUPERVISOR_CORE_DAEMON_REL = (
        "deck_server.py",
        "rf_collector.py",
        "lte/lte_watch.py",
        "lte_decode.py",
        "rf_watchdog.py",
        "usb_pull.py",
        "modem_log.py",
        "gnss_log.py",
        "talk_ptt.py",
    )

CORE_DAEMON_REL = tuple(_SUPERVISOR_CORE_DAEMON_REL)
EXTRA_PYTHON_DAEMONS = (
    "deck_supervisor.py",
    "rndis_keep.py",
)

DEFAULT_PROC_ROOT = "/proc"
DEFAULT_RFDB_PATH = "/root/deck/rf.db"
DEFAULT_USB_RING_DIR = "/root/deck/lte/usb_ring"
DEFAULT_USB_PULL_STATE_FILE = "/data/adb/edge-core/usb_pull_state.json"
DEFAULT_RNDIS_IFACE = "rndis0"
DEFAULT_RNDIS_IP = "10.77.77.2"
IP_TIMEOUT = 5

_PYTHON_BASENAME_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")
_LINK_STATE_RE = re.compile(r"\bstate\s+(\S+)")
_IPV4_RE = re.compile(r"\binet\s+(\d+\.\d+\.\d+\.\d+)(?:/\d+)?")
_PYTHON_VALUE_FLAGS = frozenset(("-W", "-X", "--check-hash-based-pycs"))


def _daemon_name(rel_path):
    return os.path.splitext(os.path.basename(rel_path))[0]


def build_daemon_specs(core_daemon_rel=CORE_DAEMON_REL):
    """Build the ordered tuple of (name, kind, target) specs tracked by census."""
    specs = []
    seen = set()
    for rel_path in EXTRA_PYTHON_DAEMONS + tuple(core_daemon_rel):
        name = _daemon_name(rel_path)
        if name not in seen:
            specs.append((name, "python", rel_path))
            seen.add(name)
    if "qcsuper" not in seen:
        specs.append(("qcsuper", "qcsuper", "qcsuper"))
    return tuple(specs)


DAEMON_SPECS = build_daemon_specs()
TRACKED_DAEMONS = tuple(name for name, _kind, _target in DAEMON_SPECS)


def is_python_interpreter(executable):
    """Return True if executable basename looks like a Python interpreter."""
    if not executable:
        return False
    base = os.path.basename(executable)
    return bool(_PYTHON_BASENAME_RE.match(base))


def parse_python_invocation(argv):
    """Return (script_arg, module_arg) for a Python argv, or (None, None)."""
    if not argv or not is_python_interpreter(argv[0]):
        return None, None

    i = 1
    n = len(argv)
    while i < n:
        arg = argv[i]
        if arg == "--":
            if i + 1 < n and argv[i + 1] != "-":
                return argv[i + 1], None
            return None, None
        if arg == "-":
            return None, None
        if arg == "-c" or arg.startswith("-c"):
            return None, None
        if arg == "-m":
            if i + 1 < n:
                return None, argv[i + 1]
            return None, None
        if arg.startswith("-m") and len(arg) > 2:
            return None, arg[2:]
        if arg in _PYTHON_VALUE_FLAGS:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        return arg, None
    return None, None


def _script_matches(script_arg, target_rel):
    if not script_arg:
        return False
    norm_script = os.path.normpath(script_arg.replace("\\", "/"))
    norm_rel = os.path.normpath(target_rel.replace("\\", "/"))
    if norm_script == norm_rel:
        return True
    if norm_script.endswith("/" + norm_rel):
        return True
    return os.path.basename(norm_script) == os.path.basename(norm_rel)


def match_daemon_argv(argv, specs=DAEMON_SPECS):
    """Return list of tracked daemon names matched by a process argv."""
    if not argv:
        return []

    exe_base = os.path.basename(argv[0])
    script_arg, module_arg = parse_python_invocation(argv)
    matched = []

    for name, kind, target in specs:
        if kind == "python":
            if script_arg and _script_matches(script_arg, target):
                matched.append(name)
        elif kind == "qcsuper":
            if exe_base in ("qcsuper", "qcsuper.py"):
                matched.append(name)
            elif module_arg and (
                module_arg == "qcsuper" or module_arg.startswith("qcsuper.")
            ):
                matched.append(name)
            elif script_arg and os.path.basename(script_arg) == "qcsuper.py":
                matched.append(name)
    return matched


def scan_proc(proc_root=DEFAULT_PROC_ROOT, specs=DAEMON_SPECS, self_pid=None):
    """Scan /proc once and return (procs_by_name, diag_holders)."""
    ignore_pid = str(os.getpid() if self_pid is None else self_pid)
    procs = {name: [] for name, _kind, _target in specs}
    diag_holders = []

    try:
        entries = os.listdir(proc_root)
    except OSError:
        return procs, diag_holders

    numeric_pids = sorted((e for e in entries if e.isdigit()), key=int)
    for pid in numeric_pids:
        if pid == ignore_pid:
            continue

        pid_dir = os.path.join(proc_root, pid)
        cmdline_path = os.path.join(pid_dir, "cmdline")
        try:
            with open(cmdline_path, "rb") as fh:
                raw = fh.read()
        except OSError:
            continue

        if raw:
            parts = raw.rstrip(b"\0").split(b"\0")
            argv = [part.decode("utf-8", "replace") for part in parts]
        else:
            argv = []

        for name in match_daemon_argv(argv, specs=specs):
            procs[name].append(pid)

        fd_dir = os.path.join(pid_dir, "fd")
        try:
            fd_names = os.listdir(fd_dir)
        except OSError:
            continue

        cmdline_preview = " ".join(argv)[:55]
        for fd_name in fd_names:
            try:
                target = os.readlink(os.path.join(fd_dir, fd_name))
            except OSError:
                continue
            if "diag" in target:
                diag_holders.append(
                    {
                        "pid": pid,
                        "cmdline": cmdline_preview,
                        "target": target,
                    }
                )

    diag_holders.sort(key=lambda item: (int(item["pid"]), item["target"]))
    return procs, diag_holders


def _decode_output(val):
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", "replace")
    return str(val)


def check_rndis0(
    runner=subprocess.run,
    timeout=IP_TIMEOUT,
    iface=DEFAULT_RNDIS_IFACE,
    expected_ip=DEFAULT_RNDIS_IP,
):
    """Check rndis0 link state and whether expected_ip is assigned."""
    result = {
        "iface": iface,
        "present": False,
        "state": "ABSENT",
        "ips": [],
        "expected_ip": expected_ip,
        "has_expected_ip": False,
        "error": None,
    }

    try:
        link = runner(
            ["ip", "link", "show", iface],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        result["state"] = "TIMEOUT"
        result["error"] = "ip link show %s timed out after %ss" % (iface, timeout)
        return result
    except FileNotFoundError as exc:
        result["state"] = "ERROR"
        result["error"] = "ip binary not found: %s" % exc
        return result
    except OSError as exc:
        result["state"] = "ERROR"
        result["error"] = str(exc)
        return result

    link_out = _decode_output(link.stdout)
    link_err = _decode_output(link.stderr).strip()
    if link.returncode != 0:
        result["state"] = "ABSENT"
        result["error"] = link_err or ("exit code %s" % link.returncode)
        return result

    result["present"] = True
    state_match = _LINK_STATE_RE.search(link_out)
    result["state"] = state_match.group(1) if state_match else "UNKNOWN"

    try:
        addr = runner(
            ["ip", "-4", "addr", "show", "dev", iface],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        result["error"] = "ip -4 addr show dev %s timed out after %ss" % (
            iface,
            timeout,
        )
        return result
    except OSError as exc:
        result["error"] = str(exc)
        return result

    addr_out = _decode_output(addr.stdout)
    addr_err = _decode_output(addr.stderr).strip()
    if addr.returncode != 0:
        result["error"] = addr_err or ("addr exit code %s" % addr.returncode)
        return result

    ips = _IPV4_RE.findall(addr_out)
    result["ips"] = ips
    result["has_expected_ip"] = expected_ip in ips
    return result


def read_usb_pull_state(state_path=None, now=None):
    """Read usb_pull_state.json and report status, ts, pulled, files, errors, last_error, backed_off, and age_s."""
    target_path = (
        state_path
        if state_path is not None
        else os.environ.get("USB_PULL_STATE_FILE", DEFAULT_USB_PULL_STATE_FILE)
    )
    now_ts = int(time.time()) if now is None else int(now)

    result = {
        "path": target_path,
        "present": False,
        "status": "MISSING",
        "ts": None,
        "pulled": None,
        "files": None,
        "errors": 0,
        "last_error": None,
        "backed_off": 0,
        "age_s": None,
        "error": None,
    }

    try:
        st = os.stat(target_path)
    except FileNotFoundError:
        return result
    except OSError as exc:
        result["status"] = "ERROR"
        result["error"] = str(exc)
        return result

    result["present"] = True
    result["age_s"] = now_ts - int(st.st_mtime)

    try:
        with open(target_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except json.JSONDecodeError as exc:
        result["status"] = "CORRUPT"
        result["error"] = str(exc)
        return result
    except OSError as exc:
        result["status"] = "ERROR"
        result["error"] = str(exc)
        return result

    if not isinstance(data, dict):
        result["status"] = "CORRUPT"
        result["error"] = "expected JSON object"
        return result

    result["status"] = data.get("status", "UNKNOWN")
    result["ts"] = data.get("ts")
    result["pulled"] = data.get("pulled")
    result["files"] = data.get("files")

    raw_errors = data.get("errors", 0)
    if isinstance(raw_errors, int) and not isinstance(raw_errors, bool) and raw_errors >= 0:
        result["errors"] = raw_errors

    raw_last_error = data.get("last_error")
    if isinstance(raw_last_error, str) and raw_last_error.strip():
        result["last_error"] = raw_last_error

    raw_backed_off = data.get("backed_off", 0)
    if isinstance(raw_backed_off, int) and not isinstance(raw_backed_off, bool) and raw_backed_off >= 0:
        result["backed_off"] = raw_backed_off

    return result


def _check_rfdb(rfdb_path, now_ts):
    try:
        mtime = os.path.getmtime(rfdb_path)
    except OSError as exc:
        return {
            "path": rfdb_path,
            "ok": False,
            "age_s": None,
            "error": str(exc),
        }
    return {
        "path": rfdb_path,
        "ok": True,
        "age_s": now_ts - int(mtime),
        "error": None,
    }


def _check_usb_ring(usb_ring_dir, now_ts):
    try:
        names = os.listdir(usb_ring_dir)
    except OSError as exc:
        return {
            "path": usb_ring_dir,
            "ok": False,
            "empty": False,
            "newest": None,
            "age_s": None,
            "error": str(exc),
        }

    entries = []
    for name in names:
        if name.startswith("."):
            continue
        full_path = os.path.join(usb_ring_dir, name)
        try:
            mtime = os.path.getmtime(full_path)
        except OSError:
            continue
        entries.append((mtime, name))

    if not entries:
        return {
            "path": usb_ring_dir,
            "ok": True,
            "empty": True,
            "newest": None,
            "age_s": None,
            "error": None,
        }

    entries.sort(key=lambda item: (item[0], item[1]))
    newest_mtime, newest_name = entries[-1]
    return {
        "path": usb_ring_dir,
        "ok": True,
        "empty": False,
        "newest": newest_name,
        "age_s": now_ts - int(newest_mtime),
        "error": None,
    }


def collect_census(
    proc_root=DEFAULT_PROC_ROOT,
    rfdb_path=DEFAULT_RFDB_PATH,
    usb_ring_dir=DEFAULT_USB_RING_DIR,
    usb_pull_state_path=None,
    now=None,
    self_pid=None,
    runner=subprocess.run,
    ip_timeout=IP_TIMEOUT,
    specs=DAEMON_SPECS,
):
    """Collect a structured census snapshot of daemons, diag holders, storage, and tether."""
    now_ts = int(time.time()) if now is None else int(now)
    procs, diag_holders = scan_proc(
        proc_root=proc_root,
        specs=specs,
        self_pid=self_pid,
    )
    rfdb = _check_rfdb(rfdb_path, now_ts)
    usb_ring = _check_usb_ring(usb_ring_dir, now_ts)
    rndis0 = check_rndis0(runner=runner, timeout=ip_timeout)
    usb_pull_state = read_usb_pull_state(state_path=usb_pull_state_path, now=now_ts)

    return {
        "now": now_ts,
        "census": procs,
        "diag_holders": diag_holders,
        "rfdb": rfdb,
        "usb_ring": usb_ring,
        "rndis0": rndis0,
        "usb_pull_state": usb_pull_state,
    }


def format_census_text(snapshot):
    """Format a census snapshot dict as human-readable plain text."""
    lines = [
        "NOW %s" % snapshot["now"],
        "CENSUS:",
    ]
    for name, pids in snapshot["census"].items():
        val = pids if pids else "MISSING"
        lines.append("  %-16s %s" % (name, val))

    lines.append("DIAG HOLDERS:")
    for holder in snapshot["diag_holders"]:
        lines.append(
            "   %s" % ((holder["pid"], holder["cmdline"], holder["target"]),)
        )

    rfdb = snapshot["rfdb"]
    if rfdb["ok"]:
        lines.append("RFDB age_s %s" % rfdb["age_s"])
    else:
        lines.append("ERR rf.db %s" % rfdb["error"])

    usb_ring = snapshot["usb_ring"]
    if not usb_ring["ok"]:
        lines.append("ERR usb_ring %s" % usb_ring["error"])
    elif usb_ring["empty"]:
        lines.append("USB_RING empty")
    else:
        lines.append(
            "USB_RING newest %s age_s %s" % (usb_ring["newest"], usb_ring["age_s"])
        )

    rndis0 = snapshot["rndis0"]
    ip_flag = "yes" if rndis0["has_expected_ip"] else "no"
    rndis_parts = [
        "RNDIS0",
        "state=%s" % rndis0["state"],
        "ip_%s=%s" % (rndis0["expected_ip"].replace(".", "_"), ip_flag),
    ]
    if rndis0["present"]:
        rndis_parts.append(
            "ips=%s" % (",".join(rndis0["ips"]) if rndis0["ips"] else "none")
        )
    if rndis0["error"]:
        rndis_parts.append("err=%s" % rndis0["error"])
    lines.append(" ".join(rndis_parts))

    ups = snapshot["usb_pull_state"]
    ups_parts = ["USB_PULL_STATE", "status=%s" % ups["status"]]
    if ups["present"] and ups["error"] is None:
        ups_parts.append("ts=%s" % ups["ts"])
        ups_parts.append("pulled=%s" % ups["pulled"])
        ups_parts.append("files=%s" % ups["files"])
        ups_parts.append("age_s=%s" % ups["age_s"])
        backed_off = ups.get("backed_off", 0)
        if isinstance(backed_off, int) and not isinstance(backed_off, bool) and backed_off > 0:
            ups_parts.append("backed_off=%s" % backed_off)
        raw_errors = ups.get("errors", 0)
        errors_count = (
            raw_errors
            if isinstance(raw_errors, int) and not isinstance(raw_errors, bool) and raw_errors >= 0
            else 0
        )
        raw_last_error = ups.get("last_error")
        sanitized_last_error = (
            " ".join(str(raw_last_error).split())
            if isinstance(raw_last_error, str) and raw_last_error.strip()
            else ""
        )
        if errors_count > 0 or sanitized_last_error:
            ups_parts.append("errors=%s" % errors_count)
            if sanitized_last_error:
                ups_parts.append("last_error=%s" % sanitized_last_error)
    else:
        if ups["age_s"] is not None:
            ups_parts.append("age_s=%s" % ups["age_s"])
        if ups["error"]:
            ups_parts.append("err=%s" % ups["error"])
        else:
            ups_parts.append("path=%s" % ups["path"])
    lines.append(" ".join(ups_parts))

    return "\n".join(lines)


def build_arg_parser():
    parser = argparse.ArgumentParser(
        description="Ghost Deck fleet census and tether diagnostics."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit a structured JSON snapshot instead of plain text.",
    )
    return parser


def main(argv=None, **collect_kwargs):
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    snapshot = collect_census(**collect_kwargs)
    if args.json:
        print(json.dumps(snapshot, indent=2))
    else:
        print(format_census_text(snapshot))
    return 0


if __name__ == "__main__":
    sys.exit(main())
