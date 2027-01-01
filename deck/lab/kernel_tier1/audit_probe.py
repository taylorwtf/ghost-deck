#!/usr/bin/env python3
"""Opt-in on-device post-boot kernel audit probe for TB-X704V Tier-1 flips.

Inspects:
- ``/proc/config.gz``: verifies all six Tier-1 zero-risk Kconfig feature groups
  are enabled (``=y``) and no forbidden non-Tier-1 flags are enabled.
- ``/proc/modules``: confirms module interface is readable and records actually
  loaded modules (never fabricated).
- ``/proc/version``: verifies ``vermagic`` / kernel release parity against
  ``3.18.140-lineageos-gf21bb40e154a``.
- ``/sys/fs/pstore``: verifies zero new ``console-ramoops*`` or
  ``dmesg-ramoops*`` crash artifacts.

Uses ``deck.lab.runtime.LabInstanceLock`` and ``RotatingJsonlWriter`` under
``/data/local/lab/kernel_tier1/``.

Guardrails:
- Explicit opt-in required: ``DECK_LAB_KERNEL_TIER1=1``.
- ZERO-MOCK: emits explicit ``STANDBY`` status when opt-in is disabled, lock is
  contended, or ``/proc/config.gz`` / ``/proc/modules`` are absent.
- OFFLINE-FIRST: Python 3 stdlib only, zero network calls.
- SELF-HEALING: refuses symlinked paths and uses atomic report writes.
"""

from __future__ import annotations

import argparse
import datetime
import errno
import json
import os
import re
import socket
import stat
import struct
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    from deck.lab.kernel_tier1 import (
        DEFAULT_CONFIGFS_DIR,
        DEFAULT_DEBUGFS_TRACING_DIR,
        DEFAULT_DECK_HOST,
        DEFAULT_DECK_PORT,
        DEFAULT_DIAG_DEVICE,
        DEFAULT_HISTORY_PATH,
        DEFAULT_LIB_MODULES_DIR,
        DEFAULT_LOCK_PATH,
        DEFAULT_NF_TABLES_PATH,
        DEFAULT_PROC_CONFIG_GZ,
        DEFAULT_PROC_MODULES,
        DEFAULT_PROC_MOUNTS,
        DEFAULT_PROC_ROOT,
        DEFAULT_PROC_VERSION,
        DEFAULT_PSTORE_DIR,
        DEFAULT_REPORT_PATH,
        DEFAULT_TRACING_DIR,
        ENV_OPT_IN,
        EXPECTED_KERNEL_RELEASE,
        LAB_MODULE_NAME,
        REASON_CONFIG_GZ_MISSING,
        REASON_OPT_IN_DISABLED,
        REASON_PROC_MODULES_MISSING,
        REASON_UNSAFE_SYMLINK,
        STATE_FAIL,
        STATE_PASS,
        STATE_STANDBY,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        is_opt_in_enabled,
    )
    from deck.lab.kernel_tier1.kconfig import (
        parse_kconfig_text,
        read_kconfig_file,
        validate_kconfig_mapping,
    )
    from deck.lab.runtime import (
        LabInstanceLock,
        RotatingJsonlWriter,
        lab_runtime_path,
        read_bounded_regular_file,
    )
except ImportError:  # pragma: no cover - direct execution fallback
    _repo_root = str(Path(__file__).resolve().parents[3])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from deck.lab.kernel_tier1 import (
        DEFAULT_CONFIGFS_DIR,
        DEFAULT_DEBUGFS_TRACING_DIR,
        DEFAULT_DECK_HOST,
        DEFAULT_DECK_PORT,
        DEFAULT_DIAG_DEVICE,
        DEFAULT_HISTORY_PATH,
        DEFAULT_LIB_MODULES_DIR,
        DEFAULT_LOCK_PATH,
        DEFAULT_NF_TABLES_PATH,
        DEFAULT_PROC_CONFIG_GZ,
        DEFAULT_PROC_MODULES,
        DEFAULT_PROC_MOUNTS,
        DEFAULT_PROC_ROOT,
        DEFAULT_PROC_VERSION,
        DEFAULT_PSTORE_DIR,
        DEFAULT_REPORT_PATH,
        DEFAULT_TRACING_DIR,
        ENV_OPT_IN,
        EXPECTED_KERNEL_RELEASE,
        LAB_MODULE_NAME,
        REASON_CONFIG_GZ_MISSING,
        REASON_OPT_IN_DISABLED,
        REASON_PROC_MODULES_MISSING,
        REASON_UNSAFE_SYMLINK,
        STATE_FAIL,
        STATE_PASS,
        STATE_STANDBY,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        is_opt_in_enabled,
    )
    from deck.lab.kernel_tier1.kconfig import (
        parse_kconfig_text,
        read_kconfig_file,
        validate_kconfig_mapping,
    )
    from deck.lab.runtime import (
        LabInstanceLock,
        RotatingJsonlWriter,
        lab_runtime_path,
        read_bounded_regular_file,
    )

_PROC_VERSION_RE = re.compile(r"^Linux\s+version\s+(\S+)")
_PSTORE_PREFIXES = ("console-ramoops", "dmesg-ramoops")
MAX_PROC_TEXT_BYTES = 1 * 1024 * 1024


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_text_no_symlink(
    path: Path,
    *,
    max_bytes: int = MAX_PROC_TEXT_BYTES,
) -> Tuple[Optional[str], Optional[str]]:
    raw, err = read_bounded_regular_file(path, max_bytes=max_bytes)
    if err is not None or raw is None:
        return None, err or f"READ_ERROR:{os.fspath(path)}"
    return raw.decode("utf-8", errors="replace"), None


def load_build_manifest_vermagic(
    manifest_path: Path,
) -> Tuple[Optional[str], Dict[str, Any], Optional[str]]:
    """Load and validate ``kernel_release`` from a ``build_manifest.json`` file."""
    p_str = os.fspath(manifest_path)
    raw, err = _read_text_no_symlink(manifest_path)
    if err is not None or raw is None:
        return (
            None,
            {
                "path": p_str,
                "kernel_release": None,
                "error": err or f"READ_ERROR:{p_str}",
            },
            err or f"READ_ERROR:{p_str}",
        )

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        err_msg = f"INVALID_JSON:{exc.msg}:{p_str}"
        return (
            None,
            {"path": p_str, "kernel_release": None, "error": err_msg},
            err_msg,
        )

    if not isinstance(parsed, dict):
        err_msg = f"INVALID_MANIFEST_TYPE:{p_str}"
        return (
            None,
            {"path": p_str, "kernel_release": None, "error": err_msg},
            err_msg,
        )

    kernel_release = parsed.get("kernel_release")
    if (
        not isinstance(kernel_release, str)
        or not kernel_release.strip()
        or any(ch.isspace() for ch in kernel_release.strip())
    ):
        err_msg = f"MISSING_OR_INVALID_KERNEL_RELEASE:{p_str}"
        return (
            None,
            {"path": p_str, "kernel_release": None, "error": err_msg},
            err_msg,
        )

    cleaned = kernel_release.strip()
    meta: Dict[str, Any] = {
        "path": p_str,
        "kernel_release": cleaned,
        "commit": parsed.get("commit"),
        "base_commit": parsed.get("base_commit"),
        "git_dirty": parsed.get("git_dirty"),
        "error": None,
    }
    return cleaned, meta, None


def inspect_proc_version(
    version_path: Path,
    *,
    expected_vermagic: str = EXPECTED_KERNEL_RELEASE,
) -> Dict[str, Any]:
    """Read ``/proc/version`` and check kernel release / ``vermagic`` parity."""
    raw, err = _read_text_no_symlink(version_path)
    if err is not None or raw is None:
        return {
            "present": False,
            "path": os.fspath(version_path),
            "expected_vermagic": expected_vermagic,
            "detected_release": None,
            "vermagic_match": False,
            "raw": None,
            "error": err,
        }

    stripped = raw.strip()
    match = _PROC_VERSION_RE.match(stripped)
    detected_release = match.group(1) if match else None
    vermagic_match = detected_release == expected_vermagic if detected_release else False

    return {
        "present": True,
        "path": os.fspath(version_path),
        "expected_vermagic": expected_vermagic,
        "detected_release": detected_release,
        "vermagic_match": vermagic_match,
        "raw": stripped,
        "error": None,
    }


def inspect_proc_modules(modules_path: Path) -> Dict[str, Any]:
    """Read ``/proc/modules`` without fabricating entries when absent."""
    raw, err = _read_text_no_symlink(modules_path)
    if err is not None or raw is None:
        return {
            "present": False,
            "path": os.fspath(modules_path),
            "module_count": 0,
            "loaded_modules": [],
            "error": err,
        }

    modules: List[Dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        name = parts[0]
        size = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        state = parts[4] if len(parts) > 4 else None
        modules.append({"name": name, "size": size, "state": state})

    return {
        "present": True,
        "path": os.fspath(modules_path),
        "module_count": len(modules),
        "loaded_modules": modules,
        "error": None,
    }


def _parse_proc_mounts(
    proc_mounts_path: Path,
) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Parse ``/proc/mounts`` into structured entries without following symlinks."""
    raw, err = _read_text_no_symlink(proc_mounts_path)
    if err is not None or raw is None:
        return [], err or f"READ_ERROR:{os.fspath(proc_mounts_path)}"

    entries: List[Dict[str, Any]] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 3:
            continue
        mount_point = os.path.normpath(parts[1].replace("\\040", " "))
        fs_type = parts[2]
        options = parts[3].split(",") if len(parts) > 3 else []
        entries.append(
            {
                "source": parts[0],
                "mount_point": mount_point,
                "fs_type": fs_type,
                "options": options,
            }
        )
    return entries, None


def _find_mount_entry(
    mounts: Sequence[Mapping[str, Any]],
    target: Path,
    fs_types: Sequence[str],
) -> Optional[Mapping[str, Any]]:
    norm_target = os.path.normpath(os.fspath(target))
    matched: Optional[Mapping[str, Any]] = None
    for entry in mounts:
        if entry.get("mount_point") == norm_target and entry.get("fs_type") in fs_types:
            matched = entry
    return matched


def inspect_pstore(
    pstore_dir: Path,
    *,
    proc_mounts_path: Path = Path(DEFAULT_PROC_MOUNTS),
) -> Dict[str, Any]:
    """Inspect ``/sys/fs/pstore`` for ramoops crash artifacts; fail closed if unmounted."""
    p_str = os.fspath(pstore_dir)
    if os.path.islink(p_str):
        return {
            "present": False,
            "mounted": False,
            "read_only": False,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "error": f"UNSAFE_SYMLINK:{p_str}",
        }

    mounts, mounts_err = _parse_proc_mounts(proc_mounts_path)
    mount_entry = (
        _find_mount_entry(mounts, pstore_dir, ("pstore",))
        if mounts_err is None
        else None
    )
    if mount_entry is None:
        return {
            "present": os.path.isdir(p_str),
            "mounted": False,
            "read_only": False,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "error": "PSTORE_NOT_MOUNTED",
        }

    read_only = "ro" in mount_entry.get("options", [])
    if not os.path.isdir(p_str):
        return {
            "present": False,
            "mounted": True,
            "read_only": read_only,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "error": "PSTORE_NOT_MOUNTED",
        }

    artifacts: List[str] = []
    try:
        entries = sorted(os.listdir(p_str))
    except OSError as exc:
        return {
            "present": True,
            "mounted": True,
            "read_only": read_only,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "error": f"LIST_ERROR:{exc.errno}:{p_str}",
        }

    for entry in entries:
        if not entry.startswith(_PSTORE_PREFIXES):
            continue
        full = os.path.join(p_str, entry)
        if os.path.islink(full):
            continue
        if os.path.isfile(full):
            artifacts.append(entry)

    return {
        "present": True,
        "mounted": True,
        "read_only": read_only,
        "path": p_str,
        "clean": len(artifacts) == 0,
        "artifact_count": len(artifacts),
        "artifacts": artifacts,
        "error": None,
    }


def _probe_nf_tables_netlink() -> Tuple[bool, str]:
    """Read-only NETLINK_NETFILTER NFT_MSG_GETTABLES probe (stdlib-only)."""
    af_netlink = getattr(socket, "AF_NETLINK", None)
    if af_netlink is None:
        return False, "AF_NETLINK_UNAVAILABLE"
    netlink_netfilter = 12
    nfnl_subsys_nftables = 10
    nft_msg_gettables = 1
    msg_type = (nfnl_subsys_nftables << 8) | nft_msg_gettables
    nlm_f_request = 0x01
    nlm_f_dump = 0x300
    # struct nlmsghdr (16B) + struct nfgenmsg (4B: nfgen_family=0, version=0, res_id=0)
    nlmsg = struct.pack("=IHHIIBBH", 20, msg_type, nlm_f_request | nlm_f_dump, 1, 0, 0, 0, 0)
    sock: Optional[socket.socket] = None
    try:
        sock = socket.socket(af_netlink, socket.SOCK_RAW, netlink_netfilter)
        sock.settimeout(0.5)
        sock.bind((0, 0))
        sock.send(nlmsg)
        resp = sock.recv(4096)
        if len(resp) >= 20:
            _rlen, rtype, _rflags, _rseq, _rpid = struct.unpack_from("=IHHII", resp, 0)
            if rtype == 2:  # NLMSG_ERROR
                (err_code,) = struct.unpack_from("=i", resp, 16)
                abs_err = -err_code if err_code < 0 else err_code
                if abs_err == 0:
                    return True, "NETLINK_OK"
                if abs_err in (errno.EPERM, errno.EACCES):
                    return True, "NETLINK_EPERM_SUBSYS_PRESENT"
                return False, f"NETLINK_ERRNO:{abs_err}"
        return True, "NETLINK_OK"
    except OSError as exc:
        if exc.errno in (errno.EPERM, errno.EACCES):
            return True, "NETLINK_EPERM"
        return False, f"NETLINK_OSERROR:{exc.errno}"
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def inspect_tier1_interfaces(
    *,
    proc_mounts_path: Path = Path(DEFAULT_PROC_MOUNTS),
    tracing_dir: Path = Path(DEFAULT_TRACING_DIR),
    debugfs_tracing_dir: Path = Path(DEFAULT_DEBUGFS_TRACING_DIR),
    configfs_dir: Path = Path(DEFAULT_CONFIGFS_DIR),
    lib_modules_dir: Path = Path(DEFAULT_LIB_MODULES_DIR),
    nf_tables_path: Path = Path(DEFAULT_NF_TABLES_PATH),
    loaded_modules: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    """Verify live Tier-1 kernel interfaces: ftrace, configfs, nf_tables, /lib/modules."""
    mounts, mounts_err = _parse_proc_mounts(proc_mounts_path)
    failures: List[str] = []

    # 1. ftrace tracing directory (tracefs or debugfs/tracing)
    ftrace_candidates = [tracing_dir]
    if tracing_dir == Path(DEFAULT_TRACING_DIR) and debugfs_tracing_dir != tracing_dir:
        ftrace_candidates.append(debugfs_tracing_dir)

    ftrace_ok = False
    ftrace_resolved: Optional[str] = None
    ftrace_mounted = False
    ftrace_err: Optional[str] = "FTRACE_TRACING_UNAVAILABLE"
    for cand in ftrace_candidates:
        c_str = os.fspath(cand)
        if os.path.islink(c_str):
            ftrace_err = f"UNSAFE_SYMLINK:{c_str}"
            continue
        if not os.path.isdir(c_str):
            continue
        events_path = os.path.join(c_str, "events")
        avail_path = os.path.join(c_str, "available_tracers")
        has_interface = (
            (not os.path.islink(events_path) and os.path.isdir(events_path))
            or (not os.path.islink(avail_path) and os.path.isfile(avail_path))
        )
        if not has_interface:
            continue
        if mounts_err is None:
            norm_c = os.path.normpath(c_str)
            norm_parent = os.path.dirname(norm_c)
            mounted_here = any(
                m.get("fs_type") in ("tracefs", "debugfs")
                and m.get("mount_point") in (norm_c, norm_parent)
                for m in mounts
            )
        else:
            mounted_here = False
        ftrace_resolved = c_str
        ftrace_mounted = mounted_here
        if mounted_here:
            ftrace_ok = True
            ftrace_err = None
            break
        ftrace_err = "FTRACE_NOT_MOUNTED"

    if not ftrace_ok:
        failures.append("TIER1_INTERFACE_FTRACE_MISSING")
    ftrace_info: Dict[str, Any] = {
        "ok": ftrace_ok,
        "mounted": ftrace_mounted,
        "path": ftrace_resolved or os.fspath(tracing_dir),
        "error": ftrace_err,
    }

    # 2. configfs
    cfg_str = os.fspath(configfs_dir)
    if os.path.islink(cfg_str):
        configfs_info: Dict[str, Any] = {
            "ok": False,
            "mounted": False,
            "path": cfg_str,
            "error": f"UNSAFE_SYMLINK:{cfg_str}",
        }
    else:
        cfg_entry = (
            _find_mount_entry(mounts, configfs_dir, ("configfs",))
            if mounts_err is None
            else None
        )
        cfg_mounted = cfg_entry is not None
        cfg_dir_ok = os.path.isdir(cfg_str)
        cfg_ok = cfg_mounted and cfg_dir_ok
        configfs_info = {
            "ok": cfg_ok,
            "mounted": cfg_mounted,
            "path": cfg_str,
            "error": None if cfg_ok else "CONFIGFS_NOT_MOUNTED",
        }
    if not configfs_info["ok"]:
        failures.append("TIER1_INTERFACE_CONFIGFS_MISSING")

    # 3. nf_tables
    nft_str = os.fspath(nf_tables_path)
    loaded_names = {
        str(m.get("name", "")) for m in (loaded_modules or []) if isinstance(m, Mapping)
    }
    if os.path.islink(nft_str):
        nft_info: Dict[str, Any] = {
            "ok": False,
            "path": nft_str,
            "method": "symlink_refused",
            "error": f"UNSAFE_SYMLINK:{nft_str}",
        }
    elif os.path.exists(nft_str):
        nft_info = {
            "ok": True,
            "path": nft_str,
            "method": "sysfs_path",
            "error": None,
        }
    elif "nf_tables" in loaded_names:
        nft_info = {
            "ok": True,
            "path": nft_str,
            "method": "proc_modules",
            "error": None,
        }
    elif nf_tables_path == Path(DEFAULT_NF_TABLES_PATH):
        nl_ok, nl_detail = _probe_nf_tables_netlink()
        nft_info = {
            "ok": nl_ok,
            "path": nft_str,
            "method": "netlink",
            "error": None if nl_ok else nl_detail,
        }
    else:
        nft_info = {
            "ok": False,
            "path": nft_str,
            "method": "sysfs_path",
            "error": f"NF_TABLES_MISSING:{nft_str}",
        }
    if not nft_info["ok"]:
        failures.append("TIER1_INTERFACE_NF_TABLES_MISSING")

    # 4. /lib/modules
    mod_dir_str = os.fspath(lib_modules_dir)
    if os.path.islink(mod_dir_str):
        lib_modules_info: Dict[str, Any] = {
            "ok": False,
            "path": mod_dir_str,
            "entries": [],
            "error": f"UNSAFE_SYMLINK:{mod_dir_str}",
        }
    elif not os.path.isdir(mod_dir_str):
        lib_modules_info = {
            "ok": False,
            "path": mod_dir_str,
            "entries": [],
            "error": f"LIB_MODULES_MISSING:{mod_dir_str}",
        }
    else:
        try:
            mod_entries = sorted(os.listdir(mod_dir_str))
            lib_modules_info = {
                "ok": True,
                "path": mod_dir_str,
                "entries": mod_entries[:32],
                "error": None,
            }
        except OSError as exc:
            lib_modules_info = {
                "ok": False,
                "path": mod_dir_str,
                "entries": [],
                "error": f"LIST_ERROR:{exc.errno}:{mod_dir_str}",
            }
    if not lib_modules_info["ok"]:
        failures.append("TIER1_INTERFACE_LIB_MODULES_MISSING")

    return {
        "ok": len(failures) == 0,
        "ftrace": ftrace_info,
        "configfs": configfs_info,
        "nf_tables": nft_info,
        "lib_modules": lib_modules_info,
        "failures": failures,
    }


def _inspect_watchdog_process(proc_root: Path) -> Dict[str, Any]:
    """Check ``/proc/<pid>/cmdline`` for a live ``deck_watchdog.sh`` or ``deck_supervisor.py``."""
    p_str = os.fspath(proc_root)
    if os.path.islink(p_str):
        return {
            "ok": False,
            "proc_root": p_str,
            "matched_pids": [],
            "error": f"UNSAFE_SYMLINK:{p_str}",
        }
    if not os.path.isdir(p_str):
        return {
            "ok": False,
            "proc_root": p_str,
            "matched_pids": [],
            "error": f"PROC_ROOT_MISSING:{p_str}",
        }

    matched_pids: List[int] = []
    matched_names: List[str] = []
    try:
        entries = os.listdir(p_str)
    except OSError as exc:
        return {
            "ok": False,
            "proc_root": p_str,
            "matched_pids": [],
            "error": f"LIST_ERROR:{exc.errno}:{p_str}",
        }

    for entry in entries:
        if not entry.isdigit():
            continue
        cmdline_path = Path(p_str) / entry / "cmdline"
        raw, err = read_bounded_regular_file(cmdline_path, max_bytes=4096)
        if err is not None or not raw:
            continue
        tokens = [t for t in raw.decode("utf-8", errors="replace").split("\x00") if t]
        joined = " ".join(tokens)
        for target in ("deck_watchdog.sh", "deck_supervisor.py"):
            if target in joined:
                matched_pids.append(int(entry))
                if target not in matched_names:
                    matched_names.append(target)
                break

    ok = len(matched_pids) > 0
    return {
        "ok": ok,
        "proc_root": p_str,
        "matched_pids": sorted(matched_pids),
        "matched_processes": matched_names,
        "error": None if ok else "DECK_WATCHDOG_NOT_RUNNING",
    }


def _inspect_diag_device(diag_device_path: Path) -> Dict[str, Any]:
    """Verify ``/dev/diag`` exists, is not a symlink, and has expected device mode."""
    p_str = os.fspath(diag_device_path)
    try:
        st = os.lstat(p_str)
    except OSError as exc:
        return {
            "ok": False,
            "path": p_str,
            "error": f"DIAG_DEVICE_MISSING:{exc.errno}:{p_str}",
        }
    if stat.S_ISLNK(st.st_mode):
        return {
            "ok": False,
            "path": p_str,
            "error": f"UNSAFE_SYMLINK:{p_str}",
        }
    is_chr = stat.S_ISCHR(st.st_mode)
    is_test_reg = (
        diag_device_path != Path(DEFAULT_DIAG_DEVICE) and stat.S_ISREG(st.st_mode)
    )
    if not (is_chr or is_test_reg):
        return {
            "ok": False,
            "path": p_str,
            "error": f"DIAG_DEVICE_INVALID_MODE:{p_str}",
        }
    return {
        "ok": True,
        "path": p_str,
        "is_char_device": is_chr,
        "error": None,
    }


def _inspect_deck_port(host: str, port: int, timeout: float = 1.0) -> Dict[str, Any]:
    """Verify local Deck HTTP port (``:8400``) accepts TCP connections."""
    if port <= 0 or port > 65535:
        return {
            "ok": False,
            "host": host,
            "port": port,
            "error": f"INVALID_PORT:{port}",
        }
    sock: Optional[socket.socket] = None
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
        return {
            "ok": True,
            "host": host,
            "port": port,
            "error": None,
        }
    except OSError as exc:
        return {
            "ok": False,
            "host": host,
            "port": port,
            "error": f"PORT_UNREACHABLE:{exc.errno}:{host}:{port}",
        }
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _inspect_optional_pil_status(pil_status_path: Path) -> Dict[str, Any]:
    """Verify explicitly supplied host ``pil_status`` reports ``OK_HEALTHY``."""
    raw, err = _read_text_no_symlink(pil_status_path, max_bytes=4096)
    p_str = os.fspath(pil_status_path)
    if err is not None or raw is None:
        return {"ok": False, "path": p_str, "status": None, "error": err}
    stripped = raw.strip()
    is_healthy = (
        stripped == "OK_HEALTHY"
        or stripped.startswith("status=OK_HEALTHY ")
        or stripped == "status=OK_HEALTHY"
    )
    return {
        "ok": is_healthy,
        "path": p_str,
        "raw": stripped,
        "error": None if is_healthy else "PIL_STATUS_NOT_OK_HEALTHY",
    }


def _inspect_optional_misc_bcb(misc_device_path: Path) -> Dict[str, Any]:
    """Verify explicitly supplied host ``misc`` BCB 32-byte command field is all-zero."""
    p_str = os.fspath(misc_device_path)
    try:
        with open(p_str, "rb") as fh:
            hdr = fh.read(2048)
    except OSError as exc:
        return {"ok": False, "path": p_str, "command": None, "error": f"READ_ERROR:{exc.errno}:{p_str}"}
    if len(hdr) < 2048:
        return {"ok": False, "path": p_str, "command": None, "error": f"SHORT_BCB_READ:{len(hdr)}"}
    cmd_bytes = hdr[:32]
    if cmd_bytes == b"\x00" * 32:
        return {"ok": True, "path": p_str, "command": "empty", "error": None}
    nul_idx = cmd_bytes.find(b"\x00")
    prefix = cmd_bytes[:nul_idx] if nul_idx >= 0 else cmd_bytes
    cmd_str = prefix.decode("ascii", errors="replace") or "nonzero"
    return {
        "ok": False,
        "path": p_str,
        "command": cmd_str,
        "error": f"BCB_NOT_CLEAN:{cmd_str}",
    }


def inspect_production_guards(
    *,
    proc_root: Path = Path(DEFAULT_PROC_ROOT),
    diag_device_path: Path = Path(DEFAULT_DIAG_DEVICE),
    deck_host: str = DEFAULT_DECK_HOST,
    deck_port: int = DEFAULT_DECK_PORT,
    pil_status_path: Optional[Path] = None,
    misc_device_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Inspect chroot-local production guards (and optional host paths if explicitly passed)."""
    failures: List[str] = []

    watchdog_res = _inspect_watchdog_process(proc_root)
    if not watchdog_res["ok"]:
        failures.append("PROD_GUARD_WATCHDOG_FAILED")

    diag_res = _inspect_diag_device(diag_device_path)
    if not diag_res["ok"]:
        failures.append("PROD_GUARD_DIAG_FAILED")

    port_res = _inspect_deck_port(deck_host, deck_port)
    if not port_res["ok"]:
        failures.append("PROD_GUARD_PORT_8400_FAILED")

    result: Dict[str, Any] = {
        "ok": len(failures) == 0,
        "deck_watchdog": watchdog_res,
        "diag_device": diag_res,
        "deck_port": port_res,
        "failures": failures,
    }

    if pil_status_path is not None:
        pil_res = _inspect_optional_pil_status(pil_status_path)
        result["pil_status"] = pil_res
        if not pil_res["ok"]:
            failures.append("PROD_GUARD_PIL_STATUS_FAILED")

    if misc_device_path is not None:
        bcb_res = _inspect_optional_misc_bcb(misc_device_path)
        result["misc_bcb"] = bcb_res
        if not bcb_res["ok"]:
            failures.append("PROD_GUARD_MISC_BCB_FAILED")

    result["ok"] = len(failures) == 0
    return result


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> Optional[str]:
    p_str = os.fspath(path)
    if os.path.islink(p_str):
        return f"UNSAFE_SYMLINK:{p_str}"
    parent = os.path.dirname(os.path.abspath(p_str))
    fd: Optional[int] = None
    tmp_path: Optional[str] = None
    try:
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".audit_tmp_", dir=parent)
        fh = os.fdopen(fd, "w", encoding="utf-8")
        fd = None
        with fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, p_str)
    except OSError as exc:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return f"WRITE_ERROR:{exc.errno}:{p_str}"
    return None


def run_audit(
    *,
    env: Optional[Mapping[str, str]] = None,
    config_gz_path: Path = Path(DEFAULT_PROC_CONFIG_GZ),
    modules_path: Path = Path(DEFAULT_PROC_MODULES),
    version_path: Path = Path(DEFAULT_PROC_VERSION),
    pstore_dir: Path = Path(DEFAULT_PSTORE_DIR),
    proc_mounts_path: Path = Path(DEFAULT_PROC_MOUNTS),
    tracing_dir: Path = Path(DEFAULT_TRACING_DIR),
    debugfs_tracing_dir: Path = Path(DEFAULT_DEBUGFS_TRACING_DIR),
    configfs_dir: Path = Path(DEFAULT_CONFIGFS_DIR),
    lib_modules_dir: Path = Path(DEFAULT_LIB_MODULES_DIR),
    nf_tables_path: Path = Path(DEFAULT_NF_TABLES_PATH),
    proc_root: Path = Path(DEFAULT_PROC_ROOT),
    diag_device_path: Path = Path(DEFAULT_DIAG_DEVICE),
    deck_host: str = DEFAULT_DECK_HOST,
    deck_port: int = DEFAULT_DECK_PORT,
    pil_status_path: Optional[Path] = None,
    misc_device_path: Optional[Path] = None,
    expected_vermagic: Optional[str] = None,
    build_manifest_path: Optional[Path] = None,
    lock_path: Optional[Path] = None,
    report_path: Optional[Path] = None,
    history_path: Optional[Path] = None,
    max_history_bytes: int = 2 * 1024 * 1024,
) -> Dict[str, Any]:
    """Execute one opt-in post-boot kernel audit pass and return structured JSON."""
    timestamp = _utc_now_iso()
    source_env = os.environ if env is None else env

    if not is_opt_in_enabled(source_env):
        return {
            "timestamp_utc": timestamp,
            "module": LAB_MODULE_NAME,
            "status": STATE_STANDBY,
            "reason": REASON_OPT_IN_DISABLED,
            "opt_in_env": ENV_OPT_IN,
            "failures": [],
            "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
        }

    resolved_lock = (
        lock_path
        if lock_path is not None
        else lab_runtime_path(LAB_MODULE_NAME, "audit_probe.lock", env=source_env)
    )
    resolved_report = (
        report_path
        if report_path is not None
        else lab_runtime_path(LAB_MODULE_NAME, "latest_audit.json", env=source_env)
    )
    resolved_history = (
        history_path
        if history_path is not None
        else lab_runtime_path(LAB_MODULE_NAME, "audit_history.jsonl", env=source_env)
    )

    lock = LabInstanceLock(resolved_lock)
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        return {
            "timestamp_utc": timestamp,
            "module": LAB_MODULE_NAME,
            "status": STATE_STANDBY,
            "reason": lock_res.reason,
            "lock": lock_res.to_dict(),
            "failures": [],
            "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
        }

    try:
        # Resolve expected vermagic before inspecting /proc/version (fail closed on manifest errors/conflicts)
        build_manifest_info: Optional[Dict[str, Any]] = None
        if build_manifest_path is not None and expected_vermagic is not None:
            return {
                "timestamp_utc": timestamp,
                "module": LAB_MODULE_NAME,
                "status": STATE_FAIL,
                "reason": "BUILD_MANIFEST_CONFLICT",
                "lock": lock_res.to_dict(),
                "build_manifest": {
                    "path": os.fspath(build_manifest_path),
                    "kernel_release": None,
                    "error": "CONFLICTS_WITH_EXPECTED_VERMAGIC",
                },
                "failures": ["BUILD_MANIFEST_CONFLICT"],
                "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
            }

        if build_manifest_path is not None:
            manifest_release, build_manifest_info, manifest_err = (
                load_build_manifest_vermagic(build_manifest_path)
            )
            if manifest_err is not None or manifest_release is None:
                return {
                    "timestamp_utc": timestamp,
                    "module": LAB_MODULE_NAME,
                    "status": STATE_FAIL,
                    "reason": "BUILD_MANIFEST_INVALID",
                    "lock": lock_res.to_dict(),
                    "build_manifest": build_manifest_info,
                    "failures": ["BUILD_MANIFEST_INVALID"],
                    "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
                }
            resolved_expected_vermagic = manifest_release
        elif expected_vermagic is not None:
            resolved_expected_vermagic = expected_vermagic
        else:
            resolved_expected_vermagic = EXPECTED_KERNEL_RELEASE

        # Check for unsafe symlinks first
        for candidate in (config_gz_path, modules_path, version_path, pstore_dir, resolved_report):
            if os.path.islink(os.fspath(candidate)):
                return {
                    "timestamp_utc": timestamp,
                    "module": LAB_MODULE_NAME,
                    "status": STATE_STANDBY,
                    "reason": REASON_UNSAFE_SYMLINK,
                    "unsafe_path": os.fspath(candidate),
                    "failures": [f"UNSAFE_SYMLINK:{candidate}"],
                    "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
                }

        cfg_text, cfg_err = read_kconfig_file(config_gz_path)
        if cfg_err is None:
            parsed_cfg, malformed = parse_kconfig_text(cfg_text)
            kconfig_result = validate_kconfig_mapping(parsed_cfg, malformed_lines=malformed)
            kconfig_result["present"] = True
            kconfig_result["path"] = os.fspath(config_gz_path)
            kconfig_result["error"] = None
        else:
            kconfig_result = {
                "ok": False,
                "status": STATE_STANDBY if cfg_err.startswith("MISSING_FILE:") else STATE_FAIL,
                "present": False,
                "path": os.fspath(config_gz_path),
                "error": cfg_err,
                "required_flags": {},
                "feature_groups": {},
                "missing_or_disabled": [],
                "forbidden_enabled": [],
                "malformed_lines": [],
                "total_parsed_entries": 0,
            }

        modules_result = inspect_proc_modules(modules_path)
        version_result = inspect_proc_version(
            version_path, expected_vermagic=resolved_expected_vermagic
        )
        pstore_result = inspect_pstore(
            pstore_dir, proc_mounts_path=proc_mounts_path
        )
        tier1_interfaces_result = inspect_tier1_interfaces(
            proc_mounts_path=proc_mounts_path,
            tracing_dir=tracing_dir,
            debugfs_tracing_dir=debugfs_tracing_dir,
            configfs_dir=configfs_dir,
            lib_modules_dir=lib_modules_dir,
            nf_tables_path=nf_tables_path,
            loaded_modules=modules_result.get("loaded_modules"),
        )
        production_guards_result = inspect_production_guards(
            proc_root=proc_root,
            diag_device_path=diag_device_path,
            deck_host=deck_host,
            deck_port=deck_port,
            pil_status_path=pil_status_path,
            misc_device_path=misc_device_path,
        )

        def _append_pstore_failure(target_failures: List[str]) -> None:
            if not pstore_result["clean"]:
                if not pstore_result.get("mounted", False):
                    target_failures.append("PSTORE_NOT_MOUNTED")
                elif pstore_result.get("error"):
                    target_failures.append(str(pstore_result["error"]))
                else:
                    target_failures.append(
                        f"PSTORE_CRASH_ARTIFACTS:{pstore_result['artifact_count']}"
                    )

        failures: List[str] = []
        status = STATE_PASS
        reason = "OK"

        kconfig_err = kconfig_result.get("error")
        modules_err = modules_result.get("error")
        kconfig_missing = (
            not kconfig_result["present"]
            and isinstance(kconfig_err, str)
            and kconfig_err.startswith("MISSING_FILE:")
        )
        modules_missing = (
            not modules_result["present"]
            and isinstance(modules_err, str)
            and modules_err.startswith("MISSING_FILE:")
        )
        kconfig_read_failed = not kconfig_result["present"] and not kconfig_missing
        modules_read_failed = not modules_result["present"] and not modules_missing

        if kconfig_read_failed or modules_read_failed:
            if kconfig_read_failed:
                failures.append(
                    f"KCONFIG_READ_FAILED:{kconfig_err}"
                    if kconfig_err
                    else "KCONFIG_READ_FAILED"
                )
            elif kconfig_result["present"] and not kconfig_result["ok"]:
                failures.append("KCONFIG_TIER1_VALIDATION_FAILED")
            if modules_read_failed:
                failures.append(
                    f"PROC_MODULES_READ_FAILED:{modules_err}"
                    if modules_err
                    else "PROC_MODULES_READ_FAILED"
                )
            if not version_result["present"] or not version_result["vermagic_match"]:
                failures.append("VERMAGIC_MISMATCH")
            _append_pstore_failure(failures)
            failures.extend(tier1_interfaces_result["failures"])
            failures.extend(production_guards_result["failures"])
            status = STATE_FAIL
            reason = failures[0]
        elif kconfig_missing:
            status = STATE_STANDBY
            reason = REASON_CONFIG_GZ_MISSING
        elif not kconfig_result["ok"]:
            # Evaluate kconfig_result["ok"] BEFORE /proc/modules absence so stock
            # kernels (which lack CONFIG_MODULES and /proc/modules) fail closed.
            failures.append("KCONFIG_TIER1_VALIDATION_FAILED")
            if modules_missing:
                failures.append(REASON_PROC_MODULES_MISSING)
            if not version_result["present"] or not version_result["vermagic_match"]:
                failures.append("VERMAGIC_MISMATCH")
            _append_pstore_failure(failures)
            failures.extend(tier1_interfaces_result["failures"])
            failures.extend(production_guards_result["failures"])
            status = STATE_FAIL
            reason = failures[0]
        elif modules_missing:
            status = STATE_STANDBY
            reason = REASON_PROC_MODULES_MISSING
        else:
            if not version_result["present"] or not version_result["vermagic_match"]:
                failures.append("VERMAGIC_MISMATCH")
            _append_pstore_failure(failures)
            failures.extend(tier1_interfaces_result["failures"])
            failures.extend(production_guards_result["failures"])
            if failures:
                status = STATE_FAIL
                reason = failures[0]

        report: Dict[str, Any] = {
            "timestamp_utc": timestamp,
            "module": LAB_MODULE_NAME,
            "status": status,
            "reason": reason,
            "lock": lock_res.to_dict(),
            "kconfig": kconfig_result,
            "modules": modules_result,
            "version": version_result,
            "pstore": pstore_result,
            "tier1_interfaces": tier1_interfaces_result,
            "production_guards": production_guards_result,
            "failures": failures,
            "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
        }
        if build_manifest_info is not None:
            report["build_manifest"] = build_manifest_info

        write_err = _atomic_write_json(resolved_report, report)
        if write_err is not None:
            report["report_write_error"] = write_err

        writer = RotatingJsonlWriter(
            resolved_history,
            max_total_bytes=max_history_bytes,
            backup_count=2,
        )
        writer.append(
            {
                "timestamp_utc": timestamp,
                "status": status,
                "reason": reason,
                "kconfig_ok": bool(kconfig_result.get("ok")),
                "modules_present": bool(modules_result.get("present")),
                "module_count": int(modules_result.get("module_count", 0)),
                "detected_release": version_result.get("detected_release"),
                "vermagic_match": bool(version_result.get("vermagic_match")),
                "pstore_mounted": bool(pstore_result.get("mounted")),
                "pstore_clean": bool(pstore_result.get("clean")),
                "pstore_artifacts": list(pstore_result.get("artifacts", [])),
                "tier1_interfaces_ok": bool(tier1_interfaces_result.get("ok")),
                "production_guards_ok": bool(production_guards_result.get("ok")),
                "failures": failures,
            }
        )
        return report
    finally:
        lock.release()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Opt-in TB-X704V post-boot Tier-1 kernel audit probe. "
            f"Requires {ENV_OPT_IN}=1."
        )
    )
    parser.add_argument(
        "--config-gz",
        type=Path,
        default=Path(DEFAULT_PROC_CONFIG_GZ),
        help=f"Path to /proc/config.gz (default: {DEFAULT_PROC_CONFIG_GZ}).",
    )
    parser.add_argument(
        "--modules",
        type=Path,
        default=Path(DEFAULT_PROC_MODULES),
        help=f"Path to /proc/modules (default: {DEFAULT_PROC_MODULES}).",
    )
    parser.add_argument(
        "--version",
        type=Path,
        default=Path(DEFAULT_PROC_VERSION),
        help=f"Path to /proc/version (default: {DEFAULT_PROC_VERSION}).",
    )
    parser.add_argument(
        "--pstore-dir",
        type=Path,
        default=Path(DEFAULT_PSTORE_DIR),
        help=f"Path to /sys/fs/pstore (default: {DEFAULT_PSTORE_DIR}).",
    )
    parser.add_argument(
        "--proc-mounts",
        type=Path,
        default=Path(DEFAULT_PROC_MOUNTS),
        help=f"Path to /proc/mounts (default: {DEFAULT_PROC_MOUNTS}).",
    )
    parser.add_argument(
        "--tracing-dir",
        type=Path,
        default=Path(DEFAULT_TRACING_DIR),
        help=f"Path to ftrace tracing dir (default: {DEFAULT_TRACING_DIR}).",
    )
    parser.add_argument(
        "--configfs-dir",
        type=Path,
        default=Path(DEFAULT_CONFIGFS_DIR),
        help=f"Path to configfs mountpoint (default: {DEFAULT_CONFIGFS_DIR}).",
    )
    parser.add_argument(
        "--lib-modules-dir",
        type=Path,
        default=Path(DEFAULT_LIB_MODULES_DIR),
        help=f"Path to /lib/modules (default: {DEFAULT_LIB_MODULES_DIR}).",
    )
    parser.add_argument(
        "--nf-tables-path",
        type=Path,
        default=Path(DEFAULT_NF_TABLES_PATH),
        help=f"Path to nf_tables sysfs indicator (default: {DEFAULT_NF_TABLES_PATH}).",
    )
    parser.add_argument(
        "--proc-root",
        type=Path,
        default=Path(DEFAULT_PROC_ROOT),
        help=f"Path to /proc for watchdog process inspection (default: {DEFAULT_PROC_ROOT}).",
    )
    parser.add_argument(
        "--diag-device",
        type=Path,
        default=Path(DEFAULT_DIAG_DEVICE),
        help=f"Path to /dev/diag device node (default: {DEFAULT_DIAG_DEVICE}).",
    )
    parser.add_argument(
        "--deck-host",
        default=DEFAULT_DECK_HOST,
        help=f"Local Deck HTTP host (default: {DEFAULT_DECK_HOST}).",
    )
    parser.add_argument(
        "--deck-port",
        type=int,
        default=DEFAULT_DECK_PORT,
        help=f"Local Deck HTTP port (default: {DEFAULT_DECK_PORT}).",
    )
    parser.add_argument(
        "--pil-status-file",
        type=Path,
        default=None,
        help="Optional host /data/adb/a506_zap/pil_status path (omitted by default inside chroot).",
    )
    parser.add_argument(
        "--misc-device",
        type=Path,
        default=None,
        help="Optional host misc BCB device path (omitted by default inside chroot).",
    )
    parser.add_argument(
        "--expected-vermagic",
        default=None,
        help=(
            "Expected kernel release / vermagic "
            f"(default: {EXPECTED_KERNEL_RELEASE}; mutually exclusive with --build-manifest)."
        ),
    )
    parser.add_argument(
        "--build-manifest",
        type=Path,
        default=None,
        help="Path to build_manifest.json from build_tier1.sh to load expected kernel_release.",
    )
    parser.add_argument(
        "--lock-file",
        type=Path,
        default=None,
        help=f"Override lock file path (default: {DEFAULT_LOCK_PATH}).",
    )
    parser.add_argument(
        "--report-path",
        type=Path,
        default=None,
        help=f"Override latest JSON report path (default: {DEFAULT_REPORT_PATH}).",
    )
    parser.add_argument(
        "--history-path",
        type=Path,
        default=None,
        help=f"Override rotating JSONL history path (default: {DEFAULT_HISTORY_PATH}).",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Emit compact single-line JSON output.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_audit(
        config_gz_path=args.config_gz,
        modules_path=args.modules,
        version_path=args.version,
        pstore_dir=args.pstore_dir,
        proc_mounts_path=args.proc_mounts,
        tracing_dir=args.tracing_dir,
        configfs_dir=args.configfs_dir,
        lib_modules_dir=args.lib_modules_dir,
        nf_tables_path=args.nf_tables_path,
        proc_root=args.proc_root,
        diag_device_path=args.diag_device,
        deck_host=args.deck_host,
        deck_port=args.deck_port,
        pil_status_path=args.pil_status_file,
        misc_device_path=args.misc_device,
        expected_vermagic=args.expected_vermagic,
        build_manifest_path=args.build_manifest,
        lock_path=args.lock_file,
        report_path=args.report_path,
        history_path=args.history_path,
    )
    if args.compact:
        print(json.dumps(report, separators=(",", ":"), sort_keys=True))
    else:
        print(json.dumps(report, indent=2, sort_keys=True))

    if report["status"] in (STATE_PASS, STATE_STANDBY):
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
