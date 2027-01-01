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
import re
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
from .capabilities import CommandRunner, default_run_command


def snapshot_rndis0(
    *,
    iface: str = EXPECTED_RNDIS_IFACE,
    expected_cidr: str = EXPECTED_RNDIS_CIDR,
    ip_path: Optional[str] = None,
    run_cmd: CommandRunner = default_run_command,
) -> Dict[str, Any]:
    """Snapshot whether ``rndis0`` exists and holds ``10.77.77.2/24``."""
    resolved_ip = ip_path if ip_path is not None else shutil.which("ip")
    if not resolved_ip:
        return {
            "interface": iface,
            "expected_cidr": expected_cidr,
            "present": False,
            "link_up": False,
            "has_expected_addr": False,
            "status": "STANDBY",
            "detail": "ip binary unavailable",
        }

    rc, out, err = run_cmd([resolved_ip, "addr", "show", "dev", iface], 5.0)
    if rc != 0:
        return {
            "interface": iface,
            "expected_cidr": expected_cidr,
            "present": False,
            "link_up": False,
            "has_expected_addr": False,
            "status": "ABSENT",
            "detail": err.strip() or f"interface {iface} not present (rc={rc})",
        }

    lines = out.splitlines()
    has_addr = any(
        len(parts) >= 2 and parts[0] in ("inet", "inet6") and parts[1] == expected_cidr
        for parts in (line.split() for line in lines)
    )
    link_up = False
    if lines:
        flags_match = re.search(r"<([^>]*)>", lines[0])
        if flags_match:
            flags = [tok.strip() for tok in flags_match.group(1).split(",") if tok.strip()]
            link_up = "UP" in flags

    if has_addr and link_up:
        status = "OK"
        detail = f"{iface} holds {expected_cidr}"
    elif has_addr and not link_up:
        status = "DEGRADED"
        detail = f"{iface} holds {expected_cidr} but link is down"
    elif not has_addr and link_up:
        status = "DEGRADED"
        detail = f"{iface} present but missing {expected_cidr}"
    else:
        status = "DEGRADED"
        detail = f"{iface} link is down and missing {expected_cidr}"

    return {
        "interface": iface,
        "expected_cidr": expected_cidr,
        "present": True,
        "link_up": link_up,
        "has_expected_addr": has_addr,
        "status": status,
        "detail": detail,
    }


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
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return {
            "host": host,
            "port": port,
            "path": path,
            "reachable": False,
            "healthy": False,
            "http_status": None,
            "latency_ms": None,
            "status": "UNREACHABLE",
            "error": str(exc).strip() or type(exc).__name__,
        }
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def _normalize_fd_path(path: str) -> str:
    norm = os.path.normpath(path)
    if norm.startswith("//"):
        norm = "/" + norm.lstrip("/")
    return norm


def _self_open_fds_targeting(target_path: str, proc_fd_dir: str = "/proc/self/fd") -> List[str]:
    hits: List[str] = []
    if not os.path.isdir(proc_fd_dir):
        return hits
    try:
        entries = os.listdir(proc_fd_dir)
    except OSError:
        return hits

    targets = {_normalize_fd_path(target_path)}
    try:
        if os.path.exists(target_path):
            targets.add(_normalize_fd_path(os.path.realpath(target_path)))
    except OSError:
        pass

    deleted_suffix = " (deleted)"
    for name in entries:
        link_path = os.path.join(proc_fd_dir, name)
        try:
            dest = os.readlink(link_path)
        except OSError:
            continue
        if dest.endswith(deleted_suffix):
            dest = dest[: -len(deleted_suffix)]
        if _normalize_fd_path(dest) in targets:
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
    else:
        if pre_r.get("has_expected_addr") and not post_r.get("has_expected_addr"):
            regressions.append("rndis0_lost_expected_addr")
        if pre_r.get("link_up") and not post_r.get("link_up"):
            regressions.append("rndis0_link_down")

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
