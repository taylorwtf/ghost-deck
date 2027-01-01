"""Stage 1 passive device inventory and /proc open-FD holder contention guard.

Strictly read-only: uses ``os.lstat`` / ``os.stat`` (and best-effort ``os.getxattr``
for SELinux context) on candidate device paths and ``os.readlink`` / ``comm`` /
``cmdline`` reads under ``/proc``. Performs ZERO ``open()`` calls on any modem
device node or socket.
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


def is_node_busy(
    holders: Sequence[Dict[str, object]],
    is_shared_socket: bool,
) -> bool:
    """Return True if active ``/proc`` holders should block Stage 2 probing."""
    if is_shared_socket:
        return any(not _is_qmuxd_holder(h) for h in holders)
    return len(holders) > 0


def read_proc_net_unix_inodes(
    proc_root: str = "/proc",
) -> Tuple[Dict[str, Set[str]], bool]:
    """Parse ``<proc_root>/net/unix`` into ``(path_to_inodes, readable)``.

    Maps each bound filesystem Unix socket path (and its ``os.path.realpath``)
    to the set of decimal socket inode strings listed in ``/proc/net/unix``.
    Strictly read-only; returns ``({}, False)`` if ``<proc_root>/net/unix`` is
    absent or unreadable (for example, under SELinux restrictions in a chroot).
    """
    unix_path = os.path.join(proc_root, "net", "unix")
    path_to_inodes: Dict[str, Set[str]] = {}
    try:
        with open(unix_path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return path_to_inodes, False

    for idx, raw_line in enumerate(lines):
        line = raw_line.rstrip("\r\n")
        if idx == 0 and line.lstrip().startswith("Num"):
            continue
        parts = line.split(None, 7)
        if len(parts) < 8:
            continue
        inode = parts[6]
        sock_path = parts[7].strip()
        if not inode.isdigit() or inode == "0" or not sock_path:
            continue
        if sock_path.startswith("@"):
            continue
        path_to_inodes.setdefault(sock_path, set()).add(inode)
        try:
            rp = os.path.realpath(sock_path)
        except OSError:
            rp = sock_path
        path_to_inodes.setdefault(rp, set()).add(inode)

    return path_to_inodes, True


def find_node_holders(
    candidate_paths: Sequence[str],
    proc_root: str = "/proc",
    self_pid: Optional[int] = None,
    unix_inodes_by_path: Optional[Dict[str, Set[str]]] = None,
) -> Dict[str, List[Dict[str, object]]]:
    """Scan ``proc_root/<pid>/fd`` to map each candidate node path to active holders.

    Modeled on ``deck/lab/standalone_diag_probe.py:find_diag_conflicts``, extended
    with ``<proc_root>/net/unix`` inode resolution so ``AF_UNIX`` sockets whose
    ``/proc/<pid>/fd`` symlinks read as ``socket:[<inode>]`` map back to their
    bound filesystem paths.
    Returns a dict mapping each candidate ``path`` to a sorted list of holder dicts:
    ``{"pid": int, "comm": str, "cmdline": List[str], "protected": bool, "matched_protected": Optional[str]}``.
    """
    my_pid = os.getpid() if self_pid is None else self_pid
    holders_by_path: Dict[str, List[Dict[str, object]]] = {p: [] for p in candidate_paths}

    if not candidate_paths or not os.path.isdir(proc_root):
        return holders_by_path

    # Map both exact path and resolved realpath back to all matching candidate paths.
    lookup: Dict[str, Set[str]] = {}
    for path in candidate_paths:
        lookup.setdefault(path, set()).add(path)
        try:
            rp = os.path.realpath(path)
        except OSError:
            rp = path
        lookup.setdefault(rp, set()).add(path)

    # Augment lookup with socket:[<inode>] entries from <proc_root>/net/unix.
    if unix_inodes_by_path is None:
        unix_inodes_by_path, _ = read_proc_net_unix_inodes(proc_root)
    if unix_inodes_by_path:
        for key, cands in list(lookup.items()):
            for inode in unix_inodes_by_path.get(key, ()):
                lookup.setdefault(f"socket:[{inode}]", set()).update(cands)

    seen_per_path: Dict[str, Set[int]] = {p: set() for p in candidate_paths}

    try:
        proc_entries = os.listdir(proc_root)
    except OSError:
        return holders_by_path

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

    for path in holders_by_path:
        holders_by_path[path].sort(key=lambda h: int(h["pid"]))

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
    unix_inodes_by_path, proc_net_unix_readable = read_proc_net_unix_inodes(proc_root)
    holders_by_path = find_node_holders(
        candidate_paths=paths,
        proc_root=proc_root,
        self_pid=self_pid,
        unix_inodes_by_path=unix_inodes_by_path,
    )

    inventory: List[Dict[str, object]] = []
    for path in paths:
        node = stat_candidate_node(path, smd_at_ports=smd_at_ports)
        holders = holders_by_path.get(path, [])
        shared_socket = bool(
            node.get("shared_socket")
            or node.get("kind") == "qmux_socket"
            or node.get("file_type") == "socket"
        )
        node["shared_socket"] = shared_socket
        node["holders"] = holders
        if shared_socket:
            node["listener_present"] = len(holders) > 0
            node["proc_net_unix_readable"] = proc_net_unix_readable
        node["busy"] = is_node_busy(holders, shared_socket)
        node["protected_holders"] = [h for h in holders if h.get("protected")]
        inventory.append(node)

    return inventory, holders_by_path
