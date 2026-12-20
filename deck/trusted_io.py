#!/usr/bin/env python3
"""Trusted local JSON sidecar reader for root-owned ghost-deck daemons.

Enforces the Android shell-to-root trust boundary for rf_state.json using
Python 3 standard library modules only (json, os, stat).
"""

import json
import os
import stat

DEFAULT_RF_STATE_PATH = "/data/adb/edge-core/rf_state.json"
DEFAULT_MAX_BYTES = 64 * 1024
ALLOWED_SIM_STATES = frozenset(
    (
        "ABSENT",
        "READY",
        "UNKNOWN",
        "NOT_READY",
        "PIN_REQUIRED",
        "PUK_REQUIRED",
        "NETWORK_LOCKED",
    )
)


def _validate_parent_dir(path, require_root_owner, check_parent_owner=True):
    parent_dir = os.path.dirname(os.path.abspath(path))
    parent_st = os.lstat(parent_dir)
    if stat.S_ISLNK(parent_st.st_mode) or not stat.S_ISDIR(parent_st.st_mode):
        raise PermissionError(
            "Refusing sidecar with non-directory or symlink parent: %s" % parent_dir
        )
    if (parent_st.st_mode & 0o022) != 0:
        raise PermissionError(
            "Refusing sidecar in group/world-writable directory: %s (mode %04o)"
            % (parent_dir, stat.S_IMODE(parent_st.st_mode))
        )
    if check_parent_owner and require_root_owner and parent_st.st_uid != 0:
        raise PermissionError(
            "Refusing sidecar in non-root-owned directory: %s (uid %d)"
            % (parent_dir, parent_st.st_uid)
        )


def read_trusted_text(
    path,
    max_bytes=DEFAULT_MAX_BYTES,
    require_root_owner=None,
    reject_group_world_read=False,
    check_parent_owner=True,
):
    """Open and read a trusted local UTF-8 text file without following symlinks.

    Validates parent directory (via lstat) and opened file descriptor (via fstat):
    - Parent directory must be a real directory (not a symlink), not group/world-writable,
      and owned by root when require_root_owner and check_parent_owner are enabled.
    - Target file is opened with O_RDONLY | O_NOFOLLOW (and O_NONBLOCK/O_CLOEXEC),
      must be a regular file, must not be group/world-writable, must not be
      group/world-readable when reject_group_world_read is enabled, must be owned by
      root when require_root_owner is enabled, and must not exceed max_bytes.
    """
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    path_str = os.fspath(path)
    if not path_str:
        raise ValueError("path must be non-empty")

    if require_root_owner is None:
        require_root_owner = os.geteuid() == 0

    _validate_parent_dir(
        path_str, require_root_owner, check_parent_owner=check_parent_owner
    )

    flags = os.O_RDONLY | os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC

    fd = os.open(path_str, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError("Refusing non-regular file: %s" % path_str)
        if require_root_owner and st.st_uid != 0:
            raise PermissionError(
                "Refusing non-root-owned file: %s (uid %d)" % (path_str, st.st_uid)
            )
        if (st.st_mode & 0o022) != 0:
            raise PermissionError(
                "Refusing group/world-writable file: %s (mode %04o)"
                % (path_str, stat.S_IMODE(st.st_mode))
            )
        if reject_group_world_read and (st.st_mode & 0o044) != 0:
            raise PermissionError(
                "Refusing group/world-readable file: %s (mode %04o)"
                % (path_str, stat.S_IMODE(st.st_mode))
            )
        if st.st_size > max_bytes:
            raise ValueError(
                "Refusing oversized file: %s (%d > %d bytes)"
                % (path_str, st.st_size, max_bytes)
            )

        chunks = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(8192, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise ValueError(
                "Refusing oversized file stream: %s (> %d bytes)" % (path_str, max_bytes)
            )
        raw = b"".join(chunks)
    finally:
        os.close(fd)

    return raw.decode("utf-8")


def read_trusted_json(
    path,
    max_bytes=DEFAULT_MAX_BYTES,
    require_root_owner=None,
    reject_group_world_read=False,
    check_parent_owner=True,
):
    """Open and parse a trusted local JSON file without following symlinks."""
    text = read_trusted_text(
        path,
        max_bytes=max_bytes,
        require_root_owner=require_root_owner,
        reject_group_world_read=reject_group_world_read,
        check_parent_owner=check_parent_owner,
    )
    return json.loads(text)


def parse_sim_state(data, default="ABSENT"):
    """Validate and return an allowlisted SIM state token from parsed sidecar JSON."""
    if not isinstance(data, dict):
        return default
    sim = data.get("sim")
    if isinstance(sim, str) and sim in ALLOWED_SIM_STATES:
        return sim
    return default


def read_sim_state(
    path=DEFAULT_RF_STATE_PATH,
    default="ABSENT",
    max_bytes=DEFAULT_MAX_BYTES,
    require_root_owner=None,
):
    """Read and validate the SIM state token from a trusted sidecar file."""
    try:
        data = read_trusted_json(
            path, max_bytes=max_bytes, require_root_owner=require_root_owner
        )
    except Exception:
        return default
    return parse_sim_state(data, default=default)


def validate_cells(raw_cells):
    """Validate sidecar cell observations as a list of dicts with integer pci and earfcn."""
    if not isinstance(raw_cells, list):
        raise ValueError("Sidecar cells must be a list")
    validated = []
    for entry in raw_cells:
        if not isinstance(entry, dict):
            raise ValueError("Cell entry must be a dict")
        pci = entry.get("pci")
        earfcn = entry.get("earfcn")
        if (
            not isinstance(pci, int)
            or isinstance(pci, bool)
            or not isinstance(earfcn, int)
            or isinstance(earfcn, bool)
        ):
            raise ValueError("Cell entry requires integer pci and earfcn")
        validated.append({"pci": pci, "earfcn": earfcn})
    return validated


def read_rf_state(
    path=DEFAULT_RF_STATE_PATH,
    max_bytes=DEFAULT_MAX_BYTES,
    require_root_owner=None,
):
    """Read and validate (sim, cells) from a trusted rf_state.json sidecar."""
    data = read_trusted_json(
        path, max_bytes=max_bytes, require_root_owner=require_root_owner
    )
    if not isinstance(data, dict):
        raise ValueError("Sidecar JSON root must be an object")
    sim = data.get("sim")
    if not isinstance(sim, str) or sim not in ALLOWED_SIM_STATES:
        raise ValueError("Invalid or non-allowlisted SIM state: %r" % (sim,))
    cells = validate_cells(data.get("cells"))
    return sim, cells
