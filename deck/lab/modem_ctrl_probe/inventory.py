"""Stage 1 passive device inventory and /proc open-FD holder contention guard.

Strictly read-only: uses ``os.lstat`` / ``os.stat`` (and best-effort ``os.getxattr``
for SELinux context) on candidate device paths, passively reads ``/proc/net/unix``
for bound Unix socket inodes, and reads ``os.readlink`` / ``comm`` / ``cmdline``
under ``/proc``. Performs ZERO ``open()`` calls on any modem device node or socket.
"""

from __future__ import annotations

import errno
import glob
import os
import stat
from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import (
    DEFAULT_QMUX_SOCKET_GLOBS,
    DEFAULT_SMD_GLOBS,
    PROTECTED_HOLDER_NAMES,
)


def classify_node_kind(path: str, is_socket: bool = False) -> str:
    """Classify a candidate path into a control-plane channel kind."""
    base = os.path.basename(path)
    if is_socket or "qmux_radio" in path:
        return "qmux_socket"
    if base.startswith("smdcntl"):
        return "qmi_smdcntl"
    if base.startswith("at_usb"):
        return "at_usb"
    if base.startswith("smd"):
        return "smd_at"
    return "unknown"


def _file_type_from_mode(mode: int) -> str:
    if stat.S_ISCHR(mode):
        return "char"
    if stat.S_ISSOCK(mode):
        return "socket"
    if stat.S_ISBLK(mode):
        return "block"
    if stat.S_ISFIFO(mode):
        return "fifo"
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISDIR(mode):
        return "dir"
    if stat.S_ISLNK(mode):
        return "symlink"
    return "other"


def _read_selinux_context(path: str) -> Optional[str]:
    """Best-effort read-only SELinux label lookup via xattr (never writes)."""
    getxattr = getattr(os, "getxattr", None)
    if getxattr is None:
        return None
    try:
        raw = getxattr(path, "security.selinux", follow_symlinks=False)
        return raw.rstrip(b"\x00").decode("utf-8", "replace")
    except OSError:
        return None


def _read_proc_identity(proc_root: str, pid_entry: str) -> Tuple[str, List[str]]:
    """Read ``comm`` and ``cmdline`` for a ``/proc/<pid>`` entry."""
    comm = ""
    argv: List[str] = []

    comm_path = os.path.join(proc_root, pid_entry, "comm")
    try:
        with open(comm_path, "r", encoding="utf-8", errors="replace") as fh:
            comm = fh.read().strip()
    except OSError:
        pass

    cmdline_path = os.path.join(proc_root, pid_entry, "cmdline")
    try:
        with open(cmdline_path, "rb") as fh:
            raw = fh.read()
        argv = [arg.decode("utf-8", "replace") for arg in raw.split(b"\0") if arg]
    except OSError:
        pass

    if not comm and argv:
        comm = os.path.basename(argv[0])
    return comm, argv


def _is_protected_holder(comm: str, argv: Sequence[str]) -> Tuple[bool, Optional[str]]:
    """Return ``(is_protected, matched_name)`` if process matches rild/qmuxd/lte_watch.py."""
    if comm in PROTECTED_HOLDER_NAMES:
        return True, comm
    for arg in argv:
        base = os.path.basename(arg)
        if base in PROTECTED_HOLDER_NAMES:
            return True, base
    return False, None


def _is_permission_error(exc: OSError) -> bool:
    return isinstance(exc, PermissionError) or exc.errno in (errno.EACCES, errno.EPERM)


def parse_proc_net_unix(
    proc_root: str = "/proc",
) -> Tuple[Dict[str, Set[int]], Optional[str]]:
    """Passively read ``<proc_root>/net/unix`` and map socket paths/realpaths to inodes.

    Returns ``(inodes_by_path, error_message)``. Never opens or connects to any
    candidate socket. Abstract namespace sockets (``@*``) and inode ``0`` entries
    are ignored.
    """
    unix_path = os.path.join(proc_root, "net", "unix")
    inodes_by_path: Dict[str, Set[int]] = {}
    try:
        with open(unix_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError as exc:
        return {}, f"unreadable {unix_path}: {exc.strerror or exc}"

    for raw_line in lines:
        line = raw_line.rstrip("\r\n")
        if not line or line.lstrip().startswith("Num"):
            continue
        parts = line.split(None, 7)
        if len(parts) < 8:
            continue
        try:
            inode = int(parts[6])
        except ValueError:
            continue
        if inode <= 0:
            continue
        sock_path = parts[7]
        if not sock_path or sock_path.startswith("@"):
            continue
        inodes_by_path.setdefault(sock_path, set()).add(inode)
        try:
            rp = os.path.realpath(sock_path)
        except OSError:
            rp = sock_path
        inodes_by_path.setdefault(rp, set()).add(inode)

    return inodes_by_path, None


def _scan_node_holders(
    candidate_paths: Sequence[str],
    proc_root: str = "/proc",
    self_pid: Optional[int] = None,
) -> Tuple[Dict[str, List[Dict[str, object]]], Dict[str, object]]:
    """Scan ``<proc_root>/net/unix`` and ``<proc_root>/<pid>/fd`` for active holders.

    Returns ``(holders_by_path, scan_meta)`` where ``scan_meta`` tracks passive
    visibility diagnostics so Stage 1 can fail closed for Unix sockets when
    ``/proc/net/unix`` or ``/proc/<pid>/fd`` visibility is restricted.
    """
    my_pid = os.getpid() if self_pid is None else self_pid
    holders_by_path: Dict[str, List[Dict[str, object]]] = {p: [] for p in candidate_paths}
    socket_inodes_by_path: Dict[str, List[int]] = {p: [] for p in candidate_paths}
    scan_meta: Dict[str, object] = {
        "proc_net_unix_readable": True,
        "proc_net_unix_error": None,
        "proc_root_error": None,
        "fd_permission_denials": 0,
        "socket_inodes_by_path": socket_inodes_by_path,
    }

    if not candidate_paths:
        return holders_by_path, scan_meta

    if not os.path.isdir(proc_root):
        scan_meta["proc_root_error"] = f"proc_root missing or not a directory: {proc_root}"
        scan_meta["proc_net_unix_readable"] = False
        scan_meta["proc_net_unix_error"] = (
            f"unreadable {os.path.join(proc_root, 'net', 'unix')}: proc_root missing"
        )
        return holders_by_path, scan_meta

    inodes_by_path, unix_err = parse_proc_net_unix(proc_root)
    if unix_err is not None:
        scan_meta["proc_net_unix_readable"] = False
        scan_meta["proc_net_unix_error"] = unix_err

    # Map exact path, resolved realpath, and bound socket:[<inode>] targets back to candidates.
    lookup: Dict[str, Set[str]] = {}
    for path in candidate_paths:
        lookup.setdefault(path, set()).add(path)
        try:
            rp = os.path.realpath(path)
        except OSError:
            rp = path
        lookup.setdefault(rp, set()).add(path)

        matched_inodes: Set[int] = set()
        if path in inodes_by_path:
            matched_inodes.update(inodes_by_path[path])
        if rp in inodes_by_path:
            matched_inodes.update(inodes_by_path[rp])
        if matched_inodes:
            socket_inodes_by_path[path] = sorted(matched_inodes)
            for inode in matched_inodes:
                lookup.setdefault(f"socket:[{inode}]", set()).add(path)

    seen_per_path: Dict[str, Set[int]] = {p: set() for p in candidate_paths}

    try:
        proc_entries = os.listdir(proc_root)
    except OSError as exc:
        scan_meta["proc_root_error"] = f"unreadable {proc_root}: {exc.strerror or exc}"
        if _is_permission_error(exc):
            scan_meta["fd_permission_denials"] = int(scan_meta["fd_permission_denials"]) + 1
        return holders_by_path, scan_meta

    fd_permission_denials = 0
    for entry in proc_entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue

        fd_dir = os.path.join(proc_root, entry, "fd")
        try:
            fd_names = os.listdir(fd_dir)
        except OSError as exc:
            if _is_permission_error(exc):
                fd_permission_denials += 1
            continue

        matched_candidates: Set[str] = set()
        pid_readlink_denied = False
        for fd_name in fd_names:
            try:
                link = os.readlink(os.path.join(fd_dir, fd_name))
            except OSError as exc:
                if _is_permission_error(exc):
                    pid_readlink_denied = True
                continue
            normalized = link[:-10] if link.endswith(" (deleted)") else link
            if link in lookup:
                matched_candidates.update(lookup[link])
            elif normalized in lookup:
                matched_candidates.update(lookup[normalized])

        if pid_readlink_denied:
            fd_permission_denials += 1

        if not matched_candidates:
            continue

        comm, argv = _read_proc_identity(proc_root, entry)
        is_prot, matched_prot = _is_protected_holder(comm, argv)
        holder_record: Dict[str, object] = {
            "pid": pid,
            "comm": comm,
            "cmdline": argv,
            "protected": is_prot,
            "matched_protected": matched_prot,
        }

        for cand in matched_candidates:
            if pid not in seen_per_path[cand]:
                seen_per_path[cand].add(pid)
                holders_by_path[cand].append(dict(holder_record))

    scan_meta["fd_permission_denials"] = fd_permission_denials
    for path in holders_by_path:
        holders_by_path[path].sort(key=lambda h: int(h["pid"]))

    return holders_by_path, scan_meta


def find_node_holders(
    candidate_paths: Sequence[str],
    proc_root: str = "/proc",
    self_pid: Optional[int] = None,
) -> Dict[str, List[Dict[str, object]]]:
    """Scan ``proc_root/net/unix`` and ``proc_root/<pid>/fd`` to map candidates to holders.

    Modeled on ``deck/lab/standalone_diag_probe.py:find_diag_conflicts`` with
    Linux ``socket:[<inode>]`` resolution via ``/proc/net/unix``.
    Returns a dict mapping each candidate ``path`` to a sorted list of holder dicts:
    ``{"pid": int, "comm": str, "cmdline": List[str], "protected": bool, "matched_protected": Optional[str]}``.
    """
    holders_by_path, _ = _scan_node_holders(
        candidate_paths=candidate_paths,
        proc_root=proc_root,
        self_pid=self_pid,
    )
    return holders_by_path


def discover_candidate_paths(
    smd_globs: Sequence[str] = DEFAULT_SMD_GLOBS,
    qmux_socket_globs: Sequence[str] = DEFAULT_QMUX_SOCKET_GLOBS,
) -> List[str]:
    """Expand Stage 1 globs into a deduplicated, sorted list of candidate paths."""
    found: Set[str] = set()
    for pattern in list(smd_globs) + list(qmux_socket_globs):
        for match in glob.glob(pattern):
            found.add(match)
    return sorted(found)


def stat_candidate_node(path: str) -> Dict[str, object]:
    """Inspect a candidate path using ``os.lstat`` and ``os.stat`` ONLY (zero opens)."""
    entry: Dict[str, object] = {
        "path": path,
        "realpath": path,
        "exists": False,
        "is_symlink": False,
        "file_type": "missing",
        "kind": classify_node_kind(path),
        "mode_octal": None,
        "uid": None,
        "gid": None,
        "rdev_major": None,
        "rdev_minor": None,
        "selinux_context": None,
        "stat_error": None,
    }
    try:
        lst = os.lstat(path)
    except OSError as exc:
        entry["stat_error"] = exc.strerror or str(exc)
        return entry

    is_link = stat.S_ISLNK(lst.st_mode)
    entry["is_symlink"] = is_link
    try:
        entry["realpath"] = os.path.realpath(path)
    except OSError:
        entry["realpath"] = path

    try:
        st = os.stat(path) if is_link else lst
    except OSError as exc:
        entry["exists"] = False
        entry["file_type"] = "broken_symlink" if is_link else "missing"
        entry["stat_error"] = exc.strerror or str(exc)
        return entry

    entry["exists"] = True
    file_type = _file_type_from_mode(st.st_mode)
    entry["file_type"] = file_type
    entry["kind"] = classify_node_kind(path, is_socket=(file_type == "socket"))
    entry["mode_octal"] = oct(stat.S_IMODE(st.st_mode))
    entry["uid"] = st.st_uid
    entry["gid"] = st.st_gid
    if file_type in ("char", "block"):
        entry["rdev_major"] = os.major(st.st_rdev)
        entry["rdev_minor"] = os.minor(st.st_rdev)
    entry["selinux_context"] = _read_selinux_context(path)
    return entry


def run_stage1_inventory(
    smd_globs: Sequence[str] = DEFAULT_SMD_GLOBS,
    qmux_socket_globs: Sequence[str] = DEFAULT_QMUX_SOCKET_GLOBS,
    proc_root: str = "/proc",
    self_pid: Optional[int] = None,
) -> Tuple[List[Dict[str, object]], Dict[str, List[Dict[str, object]]]]:
    """Run Stage 1 passive inventory and ``/proc`` open-FD holder scan.

    Performs ZERO ``open()`` calls on any candidate device node or socket.
    Returns ``(inventory_entries, proc_holders_by_path)``.
    """
    paths = discover_candidate_paths(
        smd_globs=smd_globs,
        qmux_socket_globs=qmux_socket_globs,
    )
    holders_by_path, scan_meta = _scan_node_holders(
        candidate_paths=paths,
        proc_root=proc_root,
        self_pid=self_pid,
    )
    socket_inodes_by_path: Dict[str, List[int]] = scan_meta["socket_inodes_by_path"]  # type: ignore[assignment]
    proc_net_unix_readable = bool(scan_meta["proc_net_unix_readable"])
    proc_net_unix_error = scan_meta["proc_net_unix_error"]
    proc_root_error = scan_meta["proc_root_error"]
    fd_permission_denials = int(scan_meta["fd_permission_denials"])  # type: ignore[arg-type]

    inventory: List[Dict[str, object]] = []
    for path in paths:
        node = stat_candidate_node(path)
        holders = holders_by_path.get(path, [])
        socket_inodes = socket_inodes_by_path.get(path, [])
        is_unix_socket = bool(node.get("exists")) and (
            node.get("file_type") == "socket" or node.get("kind") == "qmux_socket"
        )

        visibility_warnings: List[str] = []
        contention_reasons: List[str] = []

        if holders:
            contention_reasons.append("active_holders_detected")

        if is_unix_socket:
            if not proc_net_unix_readable:
                msg = f"proc_net_unix_unreadable: {proc_net_unix_error}"
                visibility_warnings.append(msg)
                contention_reasons.append(msg)
            if proc_root_error:
                msg = f"proc_root_unreadable: {proc_root_error}"
                visibility_warnings.append(msg)
                contention_reasons.append(msg)
            if socket_inodes and not holders:
                msg = f"unix_socket_inode_owner_unresolved: inodes={socket_inodes}"
                visibility_warnings.append(msg)
                contention_reasons.append(msg)
            if fd_permission_denials > 0:
                msg = f"proc_fd_permission_denied: hidden_pids={fd_permission_denials}"
                visibility_warnings.append(msg)
                if not holders:
                    contention_reasons.append(msg)

        node["socket_inodes"] = socket_inodes
        node["holders"] = holders
        node["visibility_warnings"] = visibility_warnings
        node["busy"] = len(holders) > 0 or (is_unix_socket and len(visibility_warnings) > 0)
        node["contention_reason"] = "; ".join(contention_reasons) if contention_reasons else None
        node["protected_holders"] = [h for h in holders if h.get("protected")]
        inventory.append(node)

    return inventory, holders_by_path
