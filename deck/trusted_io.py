#!/usr/bin/env python3
"""Trusted local JSON sidecar reader for root-owned ghost-deck daemons.

Enforces the Android shell-to-root trust boundary for rf_state.json using
Python 3 standard library modules only (hashlib, json, math, os, stat).
"""

import hashlib
import json
import math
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

# Typed allowlist bounds for optional sidecar cell metadata fields.
_CELL_FLOAT_RANGES = {
    "rsrp": (-160.0, 0.0),
    "rsrq": (-50.0, 20.0),
    "rssi": (-160.0, 20.0),
    "sinr": (-40.0, 60.0),
}
_CELL_INT_RANGES = {
    "mcc": (0, 999),
    "mnc": (0, 999),
    "tac": (0, 0xFFFFFF),
    "cell_id": (0, 0xFFFFFFFFF),
}
_CELL_STR_MAX_LEN = {
    "node_id": 64,
    "source": 64,
}
_CELL_BAND_INT_RANGE = (1, 512)
_CELL_BAND_STR_MAX_LEN = 32
_CELL_TS_MAX_EPOCH_S = 4102444800.0  # 2100-01-01T00:00:00Z


def _validate_parent_dir(path, require_root_owner):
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
    if require_root_owner and parent_st.st_uid != 0:
        raise PermissionError(
            "Refusing sidecar in non-root-owned directory: %s (uid %d)"
            % (parent_dir, parent_st.st_uid)
        )


def _read_trusted_json_with_meta(path, max_bytes=DEFAULT_MAX_BYTES, require_root_owner=None):
    """Open and parse a trusted local JSON file, returning (data, (st_mtime_ns, st_size))."""
    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    path_str = os.fspath(path)
    if not path_str:
        raise ValueError("path must be non-empty")

    if require_root_owner is None:
        require_root_owner = os.geteuid() == 0

    _validate_parent_dir(path_str, require_root_owner)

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
        file_sig = (st.st_mtime_ns, st.st_size)
    finally:
        os.close(fd)

    return json.loads(raw.decode("utf-8")), file_sig


def read_trusted_json(path, max_bytes=DEFAULT_MAX_BYTES, require_root_owner=None):
    """Open and parse a trusted local JSON file without following symlinks.

    Validates parent directory (via lstat) and opened file descriptor (via fstat):
    - Parent directory must be a real directory (not a symlink), not group/world-writable,
      and owned by root when require_root_owner is enabled.
    - Target file is opened with O_RDONLY | O_NOFOLLOW (and O_NONBLOCK/O_CLOEXEC),
      must be a regular file, must not be group/world-writable, must be owned by root
      when require_root_owner is enabled, and must not exceed max_bytes.
    """
    data, _ = _read_trusted_json_with_meta(
        path, max_bytes=max_bytes, require_root_owner=require_root_owner
    )
    return data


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


def _is_non_bool_int(val):
    return isinstance(val, int) and not isinstance(val, bool)


def _is_finite_number(val):
    return (
        isinstance(val, (int, float))
        and not isinstance(val, bool)
        and math.isfinite(val)
    )


def _validate_bounded_str(field, val, max_len):
    if (
        not isinstance(val, str)
        or not val.strip()
        or len(val) > max_len
        or not val.isprintable()
    ):
        raise ValueError("Invalid string for cell field %s" % field)
    return val


def validate_cells(raw_cells):
    """Validate sidecar cell observations with required pci/earfcn and allowlisted metadata."""
    if not isinstance(raw_cells, list):
        raise ValueError("Sidecar cells must be a list")
    validated = []
    for entry in raw_cells:
        if not isinstance(entry, dict):
            raise ValueError("Cell entry must be a dict")
        pci = entry.get("pci")
        earfcn = entry.get("earfcn")
        if not _is_non_bool_int(pci) or not _is_non_bool_int(earfcn):
            raise ValueError("Cell entry requires integer pci and earfcn")
        cell = {"pci": pci, "earfcn": earfcn}

        for key, (lo, hi) in _CELL_FLOAT_RANGES.items():
            if key in entry:
                val = entry[key]
                if not _is_finite_number(val) or val < lo or val > hi:
                    raise ValueError("Invalid numeric value for cell field %s" % key)
                cell[key] = val

        for key, (lo, hi) in _CELL_INT_RANGES.items():
            if key in entry:
                val = entry[key]
                if not _is_non_bool_int(val) or val < lo or val > hi:
                    raise ValueError("Invalid integer value for cell field %s" % key)
                cell[key] = val

        if "band" in entry:
            band = entry["band"]
            if _is_non_bool_int(band):
                lo, hi = _CELL_BAND_INT_RANGE
                if band < lo or band > hi:
                    raise ValueError("Out-of-range integer band: %r" % (band,))
                cell["band"] = band
            elif isinstance(band, str):
                cell["band"] = _validate_bounded_str(
                    "band", band, _CELL_BAND_STR_MAX_LEN
                )
            else:
                raise ValueError("Invalid band type: %r" % (band,))

        for key, max_len in _CELL_STR_MAX_LEN.items():
            if key in entry:
                cell[key] = _validate_bounded_str(key, entry[key], max_len)

        if "ts" in entry:
            ts = entry["ts"]
            if not _is_finite_number(ts) or ts <= 0 or ts > _CELL_TS_MAX_EPOCH_S:
                raise ValueError("Invalid timestamp for cell field ts: %r" % (ts,))
            cell["ts"] = ts

        validated.append(cell)
    return validated


def _parse_rf_state_payload(data):
    if not isinstance(data, dict):
        raise ValueError("Sidecar JSON root must be an object")
    sim = data.get("sim")
    if not isinstance(sim, str) or sim not in ALLOWED_SIM_STATES:
        raise ValueError("Invalid or non-allowlisted SIM state: %r" % (sim,))
    cells = validate_cells(data.get("cells"))
    return sim, cells


def _hash_rf_state(sim, cells):
    canonical = json.dumps(
        {"sim": sim, "cells": cells}, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def read_rf_state_with_meta(
    path=DEFAULT_RF_STATE_PATH,
    max_bytes=DEFAULT_MAX_BYTES,
    require_root_owner=None,
):
    """Read and validate (sim, cells, file_sig, payload_hash) from a trusted rf_state.json."""
    data, file_sig = _read_trusted_json_with_meta(
        path, max_bytes=max_bytes, require_root_owner=require_root_owner
    )
    sim, cells = _parse_rf_state_payload(data)
    payload_hash = _hash_rf_state(sim, cells)
    return sim, cells, file_sig, payload_hash


def read_rf_state(
    path=DEFAULT_RF_STATE_PATH,
    max_bytes=DEFAULT_MAX_BYTES,
    require_root_owner=None,
):
    """Read and validate (sim, cells) from a trusted rf_state.json sidecar."""
    sim, cells, _, _ = read_rf_state_with_meta(
        path, max_bytes=max_bytes, require_root_owner=require_root_owner
    )
    return sim, cells
