#!/usr/bin/env python3
"""Non-intrusive, strictly read-only MSM8953 modem GNSS capability audit.

Inspects:
1. ``/dev/smdcntl*`` QMI control channel nodes (presence & permissions)
2. ``qmuxd`` / QMI LOC socket paths (presence & permissions)
3. ``/dev/diag`` presence, permissions, and active holders in ``/proc`` (following
   the contention guard pattern in ``deck/lab/standalone_diag_probe.py:L43-L91``)
4. Readiness assessment for Qualcomm DIAG GNSS log codes (``0x1476``, ``0x1477``,
   ``0x1478`` under ``DIAG_SUBSYS_GNSS_SOC = 92``) during a maintenance window.

Safety guarantee:
- This module NEVER opens ``/dev/diag``, NEVER writes to any modem node, and
  NEVER disturbs ``lte_watch.py`` or ``:8400``.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import stat
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.brand import add_banner_args, format_status, print_banner
from deck.lab.gnss_probe import (
    DEFAULT_MODEM_AUDIT_PATH,
    DEFAULT_OUT_DIR,
    DIAG_GNSS_LOG_CODES,
    DIAG_SUBSYS_GNSS_SOC,
    STATE_STANDBY_DIAG_BUSY,
    UNVERIFIED_HARDWARE_ASSUMPTIONS,
)
from deck.lab.gnss_probe.io_utils import utc_iso, write_json_atomic

DEFAULT_DIAG_PATH = "/dev/diag"
DEFAULT_DEV_ROOT = "/dev"
DEFAULT_PROC_ROOT = "/proc"
DEFAULT_QMUX_PATHS: Tuple[str, ...] = (
    "/dev/socket/qmux_gps",
    "/dev/socket/qmux_radio",
    "/data/misc/location/qmux_gps",
    "/var/qmux_connect_socket",
)


def find_diag_conflicts(
    diag_path: str = DEFAULT_DIAG_PATH,
    proc_root: str = DEFAULT_PROC_ROOT,
    self_pid: Optional[int] = None,
) -> Tuple[List[int], List[int]]:
    """Inspect ``proc_root`` for active ``lte_watch.py`` processes or ``/dev/diag`` holders.

    Mirrors ``deck/lab/standalone_diag_probe.py:find_diag_conflicts`` without ever
    opening ``diag_path``. Returns ``(lte_watch_pids, diag_holder_pids)``.
    """
    my_pid = os.getpid() if self_pid is None else self_pid
    lte_watch_pids: List[int] = []
    diag_holder_pids: List[int] = []
    target_diag = os.path.realpath(diag_path) if os.path.exists(diag_path) else diag_path

    if not os.path.isdir(proc_root):
        return lte_watch_pids, diag_holder_pids

    for entry in os.listdir(proc_root):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue

        cmdline_path = os.path.join(proc_root, entry, "cmdline")
        try:
            with open(cmdline_path, "rb") as fh:
                raw = fh.read()
            argv = [arg.decode("utf-8", "replace") for arg in raw.split(b"\0") if arg]
            if any(
                arg == "lte_watch.py" or arg.endswith("/lte_watch.py")
                for arg in argv
            ):
                lte_watch_pids.append(pid)
        except OSError:
            pass

        fd_dir = os.path.join(proc_root, entry, "fd")
        try:
            for fd_name in os.listdir(fd_dir):
                try:
                    link = os.readlink(os.path.join(fd_dir, fd_name))
                except OSError:
                    continue
                if link == diag_path or link == target_diag:
                    diag_holder_pids.append(pid)
                    break
        except OSError:
            pass

    return sorted(set(lte_watch_pids)), sorted(set(diag_holder_pids))


def _inspect_node_readonly(path: str) -> Dict[str, Any]:
    """Inspect a filesystem node using stat/access only (never opens the device)."""
    info: Dict[str, Any] = {
        "path": path,
        "exists": False,
        "type": "missing",
        "readable": False,
        "writable": False,
        "mode_octal": None,
    }
    try:
        st = os.lstat(path)
    except OSError:
        return info

    info["exists"] = True
    info["mode_octal"] = oct(stat.S_IMODE(st.st_mode))
    if stat.S_ISCHR(st.st_mode):
        info["type"] = "char_device"
    elif stat.S_ISSOCK(st.st_mode):
        info["type"] = "unix_socket"
    elif stat.S_ISDIR(st.st_mode):
        info["type"] = "directory"
    elif stat.S_ISREG(st.st_mode):
        info["type"] = "regular_file"
    elif stat.S_ISLNK(st.st_mode):
        info["type"] = "symlink"
    else:
        info["type"] = "other"

    info["readable"] = os.access(path, os.R_OK)
    info["writable"] = os.access(path, os.W_OK)
    return info


def scan_smdcntl_nodes(dev_root: str = DEFAULT_DEV_ROOT) -> List[Dict[str, Any]]:
    """List ``smdcntl*`` QMI control nodes under ``dev_root`` (read-only stat)."""
    pattern = os.path.join(dev_root, "smdcntl*")
    return [_inspect_node_readonly(p) for p in sorted(glob.glob(pattern))]


def scan_qmux_sockets(qmux_paths: Sequence[str] = DEFAULT_QMUX_PATHS) -> List[Dict[str, Any]]:
    """Inspect known ``qmuxd`` / ``qmux_gps`` socket paths and directory contents."""
    results: List[Dict[str, Any]] = []
    for path in qmux_paths:
        entry = _inspect_node_readonly(path)
        if entry["exists"] and entry["type"] == "directory":
            try:
                children = sorted(os.listdir(path))
            except OSError:
                children = []
            entry["entries"] = children
        results.append(entry)
    return results


def run_modem_audit(
    diag_path: str = DEFAULT_DIAG_PATH,
    dev_root: str = DEFAULT_DEV_ROOT,
    proc_root: str = DEFAULT_PROC_ROOT,
    qmux_paths: Sequence[str] = DEFAULT_QMUX_PATHS,
    self_pid: Optional[int] = None,
) -> Dict[str, Any]:
    """Execute a strictly read-only MSM8953 QMI LOC and DIAG GNSS capability audit.

    Never opens ``diag_path``. Skips any DIAG probing recommendation while
    ``lte_watch.py`` or any process holds ``/dev/diag``.
    """
    smdcntl_nodes = scan_smdcntl_nodes(dev_root=dev_root)
    qmux_sockets = scan_qmux_sockets(qmux_paths=qmux_paths)
    diag_node = _inspect_node_readonly(diag_path)
    lte_watch_pids, diag_holder_pids = find_diag_conflicts(
        diag_path=diag_path,
        proc_root=proc_root,
        self_pid=self_pid,
    )

    diag_busy = bool(lte_watch_pids or diag_holder_pids)
    if diag_busy:
        diag_state = STATE_STANDBY_DIAG_BUSY
        diag_reason = (
            f"/dev/diag is busy (lte_watch_pids={lte_watch_pids}, "
            f"diag_holder_pids={diag_holder_pids}); DIAG access skipped safely"
        )
        probe_allowed_now = False
    elif not diag_node["exists"]:
        diag_state = "STANDBY_NO_DIAG_NODE"
        diag_reason = f"{diag_path} is not present in this environment"
        probe_allowed_now = False
    elif not (diag_node["readable"] and diag_node["writable"]):
        diag_state = "STANDBY_DIAG_PERM_DENIED"
        diag_reason = f"{diag_path} exists but lacks R/W permissions"
        probe_allowed_now = False
    else:
        diag_state = "DIAG_IDLE_MAINTENANCE_CANDIDATE"
        diag_reason = (
            f"{diag_path} is present with R/W permissions and zero active holders; "
            "eligible for read-only DIAG GNSS packet probe in a maintenance window"
        )
        probe_allowed_now = True

    has_smdcntl = len(smdcntl_nodes) > 0
    has_qmux_gps = any(
        (
            q["exists"]
            and (
                q["type"] == "unix_socket"
                or (q["type"] == "directory" and bool(q.get("entries")))
            )
            and "gps" in q["path"].lower()
        )
        for q in qmux_sockets
    )
    if has_qmux_gps:
        qmi_loc_readiness = "QMUX_GPS_SOCKET_PRESENT"
    elif has_smdcntl:
        qmi_loc_readiness = "SMDCNTL_PRESENT_UNVERIFIED_QMI_LOC"
    else:
        qmi_loc_readiness = "UNAVAILABLE_NO_SMDCNTL_OR_QMUX_GPS"

    diag_gnss_codes = [
        {
            "code_hex": f"0x{code:04X}",
            "code_int": code,
            "name": name,
            "subsystem": "DIAG_SUBSYS_GNSS_SOC",
            "subsystem_id": DIAG_SUBSYS_GNSS_SOC,
            "probe_allowed_now": probe_allowed_now,
            "maintenance_window_candidate": bool(diag_node["exists"]),
            "verified_on_device": False,
        }
        for code, name in sorted(DIAG_GNSS_LOG_CODES.items())
    ]

    return {
        "ts": utc_iso(),
        "audit_mode": "READ_ONLY",
        "diag_opened": False,
        "synthetic_rows": 0,
        "qmi_loc": {
            "readiness": qmi_loc_readiness,
            "smdcntl_count": len(smdcntl_nodes),
            "smdcntl_nodes": smdcntl_nodes,
            "qmux_sockets": qmux_sockets,
            "qmux_gps_present": has_qmux_gps,
        },
        "diag_gnss": {
            "state": diag_state,
            "reason": diag_reason,
            "diag_node": diag_node,
            "lte_watch_pids": lte_watch_pids,
            "diag_holder_pids": diag_holder_pids,
            "diag_busy": diag_busy,
            "probe_allowed_now": probe_allowed_now,
            "maintenance_window_required": True,
            "subsystem_id": DIAG_SUBSYS_GNSS_SOC,
            "log_codes": diag_gnss_codes,
        },
        "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only MSM8953 modem GNSS capability audit (QMI LOC + DIAG GNSS)."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help="Directory for modem_audit.json output.",
    )
    parser.add_argument("--diag-path", default=DEFAULT_DIAG_PATH)
    parser.add_argument("--dev-root", default=DEFAULT_DEV_ROOT)
    parser.add_argument("--proc-root", default=DEFAULT_PROC_ROOT)
    parser.add_argument("--no-write", action="store_true", help="Do not write modem_audit.json.")
    parser.add_argument("--json", action="store_true", help="Print full JSON report.")
    add_banner_args(parser)
    args = parser.parse_args(argv)

    report = run_modem_audit(
        diag_path=args.diag_path,
        dev_root=args.dev_root,
        proc_root=args.proc_root,
    )
    if not args.no_write:
        out_path = args.out_dir / DEFAULT_MODEM_AUDIT_PATH.name
        write_json_atomic(out_path, report)

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    elif not args.quiet:
        diag = report["diag_gnss"]
        qmi = report["qmi_loc"]
        summary = (
            f"qmi_loc={qmi['readiness']} "
            f"smdcntl={qmi['smdcntl_count']} diag_state={diag['state']} "
            f"diag_busy={diag['diag_busy']}"
        )
        if not print_banner(
            "gnss-lab-modem-audit",
            summary,
            quiet=args.quiet,
            no_banner=args.no_banner,
            json_mode=args.json,
        ):
            print(format_status("gnss-lab-modem-audit", summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
