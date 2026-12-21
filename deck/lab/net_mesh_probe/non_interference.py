"""Pre-test and post-test non-interference checks for TB-X704V production links.

Verifies that lab activity never disturbs:
1. ``rndis0`` holding ``10.77.77.2/24`` (``deck/rndis_keep.py:L48-L82``).
2. ``deck_server.py`` responding on ``127.0.0.1:8400``.
3. ``/dev/diag`` remaining untouched (same inode/rdev/mode, zero open FDs held
   by this probe process).
"""

from __future__ import annotations

import http.client
import os
import shutil
import stat
import time
from typing import Any, Callable, Dict, List, Optional

from . import (
    EXPECTED_DECK_HOST,
    EXPECTED_DECK_PORT,
    EXPECTED_DIAG_PATH,
    EXPECTED_RNDIS_CIDR,
    EXPECTED_RNDIS_IFACE,
)
from .capabilities import CommandRunner, default_run_command, parse_tc_qdiscs


def snapshot_rndis0(
    *,
    iface: str = EXPECTED_RNDIS_IFACE,
    expected_cidr: str = EXPECTED_RNDIS_CIDR,
    ip_path: Optional[str] = None,
    tc_path: Optional[str] = None,
    run_cmd: CommandRunner = default_run_command,
) -> Dict[str, Any]:
    """Snapshot whether ``rndis0`` exists, holds ``10.77.77.2/24``, and its root qdisc."""
    resolved_ip = ip_path if ip_path is not None else shutil.which("ip")
    if not resolved_ip:
        return {
            "interface": iface,
            "expected_cidr": expected_cidr,
            "present": False,
            "has_expected_addr": False,
            "qdisc_checked": False,
            "root_qdisc_kind": None,
            "root_qdisc_handle": None,
            "root_qdisc_raw": None,
            "status": "STANDBY",
            "detail": "ip binary unavailable",
        }

    rc, out, err = run_cmd([resolved_ip, "addr", "show", "dev", iface], 5.0)
    if rc != 0:
        return {
            "interface": iface,
            "expected_cidr": expected_cidr,
            "present": False,
            "has_expected_addr": False,
            "qdisc_checked": False,
            "root_qdisc_kind": None,
            "root_qdisc_handle": None,
            "root_qdisc_raw": None,
            "status": "ABSENT",
            "detail": err.strip() or f"interface {iface} not present (rc={rc})",
        }

    has_addr = expected_cidr in out
    link_up = "UP" in out.splitlines()[0] if out.splitlines() else False

    qdisc_checked = False
    root_qdisc_kind: Optional[str] = None
    root_qdisc_handle: Optional[str] = None
    root_qdisc_raw: Optional[str] = None
    qdisc_error: Optional[str] = None
    if tc_path:
        q_rc, q_out, q_err = run_cmd([tc_path, "qdisc", "show", "dev", iface], 5.0)
        if q_rc == 0:
            qdisc_checked = True
            qdiscs = parse_tc_qdiscs(q_out)
            root_q = next((q for q in qdiscs if q.get("root")), qdiscs[0] if qdiscs else None)
            root_qdisc_kind = root_q["kind"] if root_q else None
            root_qdisc_handle = root_q["handle"] if root_q else None
            root_qdisc_raw = root_q["raw"] if root_q else (q_out.strip() or None)
        else:
            qdisc_error = q_err.strip() or f"tc qdisc show failed (rc={q_rc})"

    result: Dict[str, Any] = {
        "interface": iface,
        "expected_cidr": expected_cidr,
        "present": True,
        "link_up": link_up,
        "has_expected_addr": has_addr,
        "qdisc_checked": qdisc_checked,
        "root_qdisc_kind": root_qdisc_kind,
        "root_qdisc_handle": root_qdisc_handle,
        "root_qdisc_raw": root_qdisc_raw,
        "status": "OK" if has_addr else "DEGRADED",
        "detail": (
            f"{iface} holds {expected_cidr}"
            if has_addr
            else f"{iface} present but missing {expected_cidr}"
        ),
    }
    if qdisc_error is not None:
        result["qdisc_error"] = qdisc_error
    return result


def snapshot_deck_server(
    *,
    host: str = EXPECTED_DECK_HOST,
    port: int = EXPECTED_DECK_PORT,
    path: str = "/",
    timeout: float = 2.0,
) -> Dict[str, Any]:
    """Check whether ``deck_server.py`` responds on ``127.0.0.1:8400``."""
    t0 = time.monotonic()
    conn: Optional[http.client.HTTPConnection] = None
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("GET", path)
        resp = conn.getresponse()
        # Drain a bounded amount so the socket closes cleanly.
        resp.read(4096)
        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 3)
        # HTTP 200 or 401 (auth-gated API) both prove deck_server.py is alive.
        healthy = resp.status in (200, 204, 301, 302, 401, 403)
        return {
            "host": host,
            "port": port,
            "path": path,
            "reachable": True,
            "healthy": healthy,
            "http_status": resp.status,
            "latency_ms": elapsed_ms,
            "status": "OK" if healthy else "DEGRADED",
            "error": None,
        }
    except OSError as exc:
        return {
            "host": host,
            "port": port,
            "path": path,
            "reachable": False,
            "healthy": False,
            "http_status": None,
            "latency_ms": None,
            "status": "UNREACHABLE",
            "error": str(exc),
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def _self_open_fds_targeting(target_path: str, proc_fd_dir: str = "/proc/self/fd") -> List[str]:
    hits: List[str] = []
    if not os.path.isdir(proc_fd_dir):
        return hits
    try:
        entries = os.listdir(proc_fd_dir)
    except OSError:
        return hits
    for name in entries:
        link_path = os.path.join(proc_fd_dir, name)
        try:
            dest = os.readlink(link_path)
        except OSError:
            continue
        if dest == target_path:
            hits.append(name)
    return hits


def snapshot_dev_diag(
    *,
    diag_path: str = EXPECTED_DIAG_PATH,
    proc_fd_dir: str = "/proc/self/fd",
) -> Dict[str, Any]:
    """Snapshot ``/dev/diag`` metadata and verify zero open FDs held by this probe."""
    open_fds = _self_open_fds_targeting(diag_path, proc_fd_dir=proc_fd_dir)
    try:
        st = os.lstat(diag_path)
        return {
            "path": diag_path,
            "exists": True,
            "ino": st.st_ino,
            "rdev": st.st_rdev,
            "mode_octal": oct(stat.S_IMODE(st.st_mode)),
            "self_open_fds": open_fds,
            "untouched": len(open_fds) == 0,
            "status": "OK" if len(open_fds) == 0 else "INTERFERENCE",
        }
    except FileNotFoundError:
        return {
            "path": diag_path,
            "exists": False,
            "ino": None,
            "rdev": None,
            "mode_octal": None,
            "self_open_fds": open_fds,
            "untouched": len(open_fds) == 0,
            "status": "ABSENT",
        }
    except OSError as exc:
        return {
            "path": diag_path,
            "exists": False,
            "ino": None,
            "rdev": None,
            "mode_octal": None,
            "self_open_fds": open_fds,
            "untouched": len(open_fds) == 0,
            "status": "ERROR",
            "error": str(exc),
        }


def capture_non_interference_snapshot(
    *,
    rndis_iface: str = EXPECTED_RNDIS_IFACE,
    rndis_cidr: str = EXPECTED_RNDIS_CIDR,
    deck_host: str = EXPECTED_DECK_HOST,
    deck_port: int = EXPECTED_DECK_PORT,
    diag_path: str = EXPECTED_DIAG_PATH,
    ip_path: Optional[str] = None,
    tc_path: Optional[str] = None,
    run_cmd: CommandRunner = default_run_command,
    deck_probe_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    proc_fd_dir: str = "/proc/self/fd",
) -> Dict[str, Any]:
    """Capture a complete non-interference snapshot across rndis0, :8400, and /dev/diag."""
    deck_fn = deck_probe_fn or snapshot_deck_server
    return {
        "ts": time.time(),
        "rndis0": snapshot_rndis0(
            iface=rndis_iface,
            expected_cidr=rndis_cidr,
            ip_path=ip_path,
            tc_path=tc_path,
            run_cmd=run_cmd,
        ),
        "deck_server": deck_fn(host=deck_host, port=deck_port),
        "dev_diag": snapshot_dev_diag(diag_path=diag_path, proc_fd_dir=proc_fd_dir),
    }


def compare_non_interference(
    pre: Dict[str, Any],
    post: Dict[str, Any],
) -> Dict[str, Any]:
    """Compare pre-test and post-test snapshots to detect any production interference."""
    regressions: List[str] = []

    pre_r = pre.get("rndis0") or {}
    post_r = post.get("rndis0") or {}
    if pre_r.get("present") and not post_r.get("present"):
        regressions.append("rndis0_interface_disappeared")
    elif pre_r.get("has_expected_addr") and not post_r.get("has_expected_addr"):
        regressions.append("rndis0_lost_expected_addr")
    if pre_r.get("present") and post_r.get("present"):
        if pre_r.get("root_qdisc_kind") is not None:
            if post_r.get("root_qdisc_kind") != pre_r.get("root_qdisc_kind"):
                regressions.append("rndis0_root_qdisc_changed")
        elif (
            pre_r.get("qdisc_checked")
            and post_r.get("qdisc_checked")
            and post_r.get("root_qdisc_kind") is not None
        ):
            regressions.append("rndis0_root_qdisc_changed")

    pre_d = pre.get("deck_server") or {}
    post_d = post.get("deck_server") or {}
    if pre_d.get("healthy") and not post_d.get("healthy"):
        regressions.append("deck_server_8400_regressed")

    pre_diag = pre.get("dev_diag") or {}
    post_diag = post.get("dev_diag") or {}
    if post_diag.get("self_open_fds"):
        regressions.append("dev_diag_fd_opened_by_probe")
    if pre_diag.get("exists") and not post_diag.get("exists"):
        regressions.append("dev_diag_disappeared")
    elif pre_diag.get("exists") and post_diag.get("exists"):
        if (
            pre_diag.get("ino") != post_diag.get("ino")
            or pre_diag.get("rdev") != post_diag.get("rdev")
            or pre_diag.get("mode_octal") != post_diag.get("mode_octal")
        ):
            regressions.append("dev_diag_metadata_changed")

    return {
        "interference_detected": len(regressions) > 0,
        "status": "OK" if not regressions else "INTERFERENCE_DETECTED",
        "regressions": regressions,
        "pre": pre,
        "post": post,
    }
