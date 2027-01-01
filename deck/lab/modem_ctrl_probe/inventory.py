"""Stage 1 passive device inventory and /proc open-FD holder contention guard.

Strictly read-only: uses ``os.lstat`` / ``os.stat`` (and best-effort ``os.getxattr``
for SELinux context) on candidate device paths and ``/proc/net/unix`` plus
``os.readlink`` / ``comm`` / ``cmdline`` reads under ``/proc``. Performs ZERO
``open()`` or ``connect()`` calls on any modem device node or socket.
"""

from __future__ import annotations

import glob
import os
import stat
from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import (
    DEFAULT_QMUX_SOCKET_GLOBS,
    DEFAULT_SMD_AT_PORTS,
    DEFAULT_SMD_GLOBS,
    PROTECTED_HOLDER_NAMES,
)


def classify_node_kind(
    path: str,
    is_socket: bool = False,
    smd_at_ports: Optional[Sequence[str]] = None,
) -> str:
    """Classify a candidate path into a control-plane channel kind."""
    base = os.path.basename(path)
    if is_socket or "qmux_radio" in path:
        return "qmux_socket"
    if base.startswith("smdcntl"):
        return "qmi_smdcntl"
    if base.startswith("at_usb"):
        return "at_usb"
    if base.startswith("smd"):
        allowed = DEFAULT_SMD_AT_PORTS if smd_at_ports is None else smd_at_ports
        allowed_bases = {os.path.basename(p.strip()) for p in allowed if p and p.strip()}
        if base in allowed_bases:
            return "smd_at"
        return "smd_other"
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


def _is_qmuxd_holder(holder: Dict[str, object]) -> bool:
    """Return True if a ``/proc`` holder record represents the ``qmuxd`` daemon."""
    if holder.get("comm") == "qmuxd" or holder.get("matched_protected") == "qmuxd":
        return True
    cmdline = holder.get("cmdline")
    if isinstance(cmdline, (list, tuple)):
        for arg in cmdline:
            if os.path.basename(str(arg)) == "qmuxd":
                return True
    return False


def _parse_socket_inode(link_target: str) -> Optional[int]:
    """Extract positive integer socket inode from a Linux ``socket:[<inode>]`` fd target."""
    if link_target.startswith("socket:[") and link_target.endswith("]"):
        inner = link_target[8:-1]
        if inner.isdigit():
            inode = int(inner)
            if inode > 0:
                return inode
    return None


def _read_proc_net_unix(
    proc_root: str = "/proc",
) -> Tuple[Optional[Dict[str, Set[int]]], Optional[str]]:
    """Parse ``<proc_root>/net/unix`` into ``{path_or_realpath: {inode, ...}}``.

    Returns ``(inodes_by_path, None)`` on success or ``(None, error_message)`` if
    ``<proc_root>/net/unix`` cannot be read. Abstract Unix sockets (``@name``)
    and unbound/zero-inode entries are ignored.
    """
    unix_table_path = os.path.join(proc_root, "net", "unix")
    try:
        with open(unix_table_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError as exc:
        return None, exc.strerror or str(exc)

    inodes_by_path: Dict[str, Set[int]] = {}
    for line in lines:
        parts = line.rstrip("\r\n").split(None, 7)
        if len(parts) < 8:
            continue
        inode_str = parts[6]
        if not inode_str.isdigit():
            continue
        inode = int(inode_str)
        if inode <= 0:
            continue
        sock_path = parts[7].rstrip()
        if not sock_path or sock_path.startswith("@"):
            continue
        inodes_by_path.setdefault(sock_path, set()).add(inode)
        try:
            real_sock_path = os.path.realpath(sock_path)
        except OSError:
            real_sock_path = sock_path
        inodes_by_path.setdefault(real_sock_path, set()).add(inode)

    return inodes_by_path, None


def _classify_socket_resolution(
    holders: Sequence[Dict[str, object]],
    proc_root_readable: bool,
    proc_root_error: Optional[str],
    proc_net_unix_readable: bool,
    proc_net_unix_error: Optional[str],
    active_inodes: Sequence[int],
    unresolved_inodes: Sequence[int],
) -> Tuple[str, Optional[str]]:
    """Compute ``(status, error_detail)`` describing socket holder verification state."""
    if not proc_root_readable:
        return "proc_root_unreadable", proc_root_error or "proc_root unreadable"
    if not proc_net_unix_readable:
        return "proc_net_unix_unreadable", proc_net_unix_error or "/proc/net/unix unreadable"
    if any(not _is_qmuxd_holder(h) for h in holders):
        return "verified_non_qmuxd", None
    if unresolved_inodes:
        inode_csv = ",".join(str(i) for i in unresolved_inodes)
        return (
            "unresolved_socket_inode",
            f"active socket inode(s) [{inode_csv}] could not be mapped to a process in /proc/<pid>/fd",
        )
    if holders:
        return "verified_qmuxd", None
    if not active_inodes:
        return "no_listener", None
    return "unresolved_socket_inode", "active socket inode has no verified holder"


def is_node_busy(
    holders: Sequence[Dict[str, object]],
    is_shared_socket: bool,
    holder_resolution: Optional[Dict[str, object]] = None,
) -> bool:
    """Return True if active ``/proc`` holders or incomplete socket verification should block Stage 2 probing."""
    if not is_shared_socket:
        return len(holders) > 0

    if holder_resolution is not None:
        if not holder_resolution.get("proc_root_readable", True):
            return True
        if not holder_resolution.get("proc_net_unix_readable", True):
            return True
        if holder_resolution.get("unresolved_socket_inodes"):
            return True

    return any(not _is_qmuxd_holder(h) for h in holders)


def inspect_node_holders(
    candidate_paths: Sequence[str],
    proc_root: str = "/proc",
    self_pid: Optional[int] = None,
) -> Tuple[Dict[str, List[Dict[str, object]]], Dict[str, Dict[str, object]]]:
    """Scan ``<proc_root>/net/unix`` and ``<proc_root>/<pid>/fd`` for candidate node holders.

    Resolves both direct filesystem path symlinks (for character devices) and Linux
    ``socket:[<inode>]`` descriptors (matched against ``<proc_root>/net/unix``).

    Returns ``(holders_by_path, resolution_by_path)`` where ``resolution_by_path``
    records passive socket holder-verification diagnostics for fail-closed gating.
    """
    my_pid = os.getpid() if self_pid is None else self_pid
    holders_by_path: Dict[str, List[Dict[str, object]]] = {p: [] for p in candidate_paths}
    resolution_by_path: Dict[str, Dict[str, object]] = {}

    if not candidate_paths:
        return holders_by_path, resolution_by_path

    # Map both exact path and resolved realpath back to all matching candidate paths.
    lookup: Dict[str, Set[str]] = {}
    cand_keys: Dict[str, Set[str]] = {}
    for path in candidate_paths:
        keys = {path}
        try:
            rp = os.path.realpath(path)
        except OSError:
            rp = path
        keys.add(rp)
        cand_keys[path] = keys
        for key in keys:
            lookup.setdefault(key, set()).add(path)

    # Parse <proc_root>/net/unix for bound AF_UNIX socket inodes.
    inodes_by_path, proc_net_unix_error = _read_proc_net_unix(proc_root)
    proc_net_unix_readable = inodes_by_path is not None

    active_inodes_by_path: Dict[str, Set[int]] = {p: set() for p in candidate_paths}
    inode_to_candidates: Dict[int, Set[str]] = {}
    if inodes_by_path is not None:
        for path in candidate_paths:
            for key in cand_keys[path]:
                matched_inodes = inodes_by_path.get(key)
                if matched_inodes:
                    active_inodes_by_path[path].update(matched_inodes)
                    for inode in matched_inodes:
                        inode_to_candidates.setdefault(inode, set()).add(path)

    resolved_inodes_by_path: Dict[str, Set[int]] = {p: set() for p in candidate_paths}
    seen_per_path: Dict[str, Set[int]] = {p: set() for p in candidate_paths}

    proc_root_readable = True
    proc_root_error: Optional[str] = None
    if not os.path.isdir(proc_root):
        proc_root_readable = False
        proc_root_error = f"{proc_root} is not a directory"
        proc_entries: List[str] = []
    else:
        try:
            proc_entries = os.listdir(proc_root)
        except OSError as exc:
            proc_root_readable = False
            proc_root_error = exc.strerror or str(exc)
            proc_entries = []

    for entry in proc_entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue

        fd_dir = os.path.join(proc_root, entry, "fd")
        try:
            fd_names = os.listdir(fd_dir)
        except OSError:
            continue

        matched_candidates: Set[str] = set()
        for fd_name in fd_names:
            try:
                link = os.readlink(os.path.join(fd_dir, fd_name))
            except OSError:
                continue

            sock_inode = _parse_socket_inode(link)
            if sock_inode is not None:
                if sock_inode in inode_to_candidates:
                    for cand in inode_to_candidates[sock_inode]:
                        matched_candidates.add(cand)
                        resolved_inodes_by_path[cand].add(sock_inode)
                continue

            normalized = link[:-10] if link.endswith(" (deleted)") else link
            if link in lookup:
                matched_candidates.update(lookup[link])
            elif normalized in lookup:
                matched_candidates.update(lookup[normalized])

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

    for path in candidate_paths:
        holders_by_path[path].sort(key=lambda h: int(h["pid"]))
        active_sorted = sorted(active_inodes_by_path[path])
        unresolved_sorted = sorted(
            active_inodes_by_path[path] - resolved_inodes_by_path[path]
        )
        status, detail = _classify_socket_resolution(
            holders=holders_by_path[path],
            proc_root_readable=proc_root_readable,
            proc_root_error=proc_root_error,
            proc_net_unix_readable=proc_net_unix_readable,
            proc_net_unix_error=proc_net_unix_error,
            active_inodes=active_sorted,
            unresolved_inodes=unresolved_sorted,
        )
        resolution_by_path[path] = {
            "proc_root_readable": proc_root_readable,
            "proc_net_unix_readable": proc_net_unix_readable,
            "socket_inodes": active_sorted,
            "unresolved_socket_inodes": unresolved_sorted,
            "status": status,
            "error": detail,
        }

    return holders_by_path, resolution_by_path


def find_node_holders(
    candidate_paths: Sequence[str],
    proc_root: str = "/proc",
    self_pid: Optional[int] = None,
) -> Dict[str, List[Dict[str, object]]]:
    """Scan ``proc_root/net/unix`` and ``proc_root/<pid>/fd`` to map each candidate node path to active holders.

    Modeled on ``deck/lab/standalone_diag_probe.py:find_diag_conflicts``.
    Returns a dict mapping each candidate ``path`` to a sorted list of holder dicts:
    ``{"pid": int, "comm": str, "cmdline": List[str], "protected": bool, "matched_protected": Optional[str]}``.
    """
    holders_by_path, _ = inspect_node_holders(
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


def stat_candidate_node(
    path: str,
    smd_at_ports: Optional[Sequence[str]] = None,
) -> Dict[str, object]:
    """Inspect a candidate path using ``os.lstat`` and ``os.stat`` ONLY (zero opens)."""
    initial_kind = classify_node_kind(path, smd_at_ports=smd_at_ports)
    entry: Dict[str, object] = {
        "path": path,
        "realpath": path,
        "exists": False,
        "is_symlink": False,
        "file_type": "missing",
        "kind": initial_kind,
        "shared_socket": initial_kind == "qmux_socket",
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
    kind = classify_node_kind(
        path,
        is_socket=(file_type == "socket"),
        smd_at_ports=smd_at_ports,
    )
    entry["kind"] = kind
    entry["shared_socket"] = kind == "qmux_socket" or file_type == "socket"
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
    smd_at_ports: Optional[Sequence[str]] = None,
) -> Tuple[List[Dict[str, object]], Dict[str, List[Dict[str, object]]]]:
    """Run Stage 1 passive inventory and ``/proc`` open-FD holder scan.

    Performs ZERO ``open()`` calls on any candidate device node or socket.
    Returns ``(inventory_entries, proc_holders_by_path)``.
    """
    paths = discover_candidate_paths(
        smd_globs=smd_globs,
        qmux_socket_globs=qmux_socket_globs,
    )
    holders_by_path, resolution_by_path = inspect_node_holders(
        candidate_paths=paths,
        proc_root=proc_root,
        self_pid=self_pid,
    )

    inventory: List[Dict[str, object]] = []
    for path in paths:
        node = stat_candidate_node(path, smd_at_ports=smd_at_ports)
        holders = holders_by_path.get(path, [])
        resolution = resolution_by_path.get(path)
        shared_socket = bool(
            node.get("shared_socket")
            or node.get("kind") == "qmux_socket"
            or node.get("file_type") == "socket"
        )
        node["shared_socket"] = shared_socket
        node["holders"] = holders
        if shared_socket:
            socket_inodes = (
                list(resolution.get("socket_inodes", []))  # type: ignore[arg-type]
                if resolution is not None
                else []
            )
            unresolved_inodes = (
                list(resolution.get("unresolved_socket_inodes", []))  # type: ignore[arg-type]
                if resolution is not None
                else []
            )
            node["listener_present"] = bool(holders) or bool(socket_inodes)
            node["holder_resolution_status"] = (
                resolution.get("status") if resolution is not None else "unknown"
            )
            node["holder_resolution_error"] = (
                resolution.get("error") if resolution is not None else None
            )
            node["socket_inodes"] = socket_inodes
            node["unresolved_socket_inodes"] = unresolved_inodes
        node["busy"] = is_node_busy(
            holders,
            shared_socket,
            holder_resolution=resolution if shared_socket else None,
        )
        node["protected_holders"] = [h for h in holders if h.get("protected")]
        inventory.append(node)

    return inventory, holders_by_path
