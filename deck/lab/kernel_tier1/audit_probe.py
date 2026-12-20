#!/usr/bin/env python3
"""Opt-in on-device post-boot kernel audit probe for TB-X704V Tier-1 flips.

Inspects:
- ``/proc/config.gz``: verifies all six Tier-1 zero-risk Kconfig feature groups
  are enabled (``=y``) and no forbidden non-Tier-1 flags are enabled.
- ``/proc/modules``: confirms module interface is readable and records actually
  loaded modules (never fabricated).
- ``/proc/version``: verifies ``vermagic`` / kernel release parity against
  ``3.18.140-lineageos-gf21bb40e154a``.
- ``/sys/fs/pstore``: verifies via ``/proc/mounts`` that ``pstore`` is mounted,
  checks zero ``console-ramoops*`` or ``dmesg-ramoops*`` crash artifacts, and
  inspects the host-harvested archive directory when ``PSTORE_CONSUME_SOURCE=1``.
- Gate 2 production guards: ``a506_zap`` PIL status (``OK_HEALTHY``), clean
  ``misc`` BCB, ``deck_watchdog.sh`` process health, ``/dev/diag`` presence,
  and loopback ``:8400`` responsiveness.
- Live Tier-1 kernel interfaces: ``ftrace`` tracing directory visibility,
  ``nf_tables`` availability, and ``configfs`` mount status.

Uses ``deck.lab.runtime.LabInstanceLock`` and ``RotatingJsonlWriter`` under
``/data/local/lab/kernel_tier1/``.

Guardrails:
- Explicit opt-in required: ``DECK_LAB_KERNEL_TIER1=1``.
- ZERO-MOCK: never synthesizes kernel flags, mounts, modules, or guard state.
- OFFLINE-FIRST: Python 3 stdlib only, zero external network calls (loopback
  only for ``:8400``).
- SELF-HEALING: refuses symlinked paths and uses atomic report writes.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import socket
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

try:
    from deck.lab.kernel_tier1 import (
        DEFAULT_BCB_MISC_PATH,
        DEFAULT_CONFIGFS_DIR,
        DEFAULT_DEBUGFS_TRACING_DIR,
        DEFAULT_DECK_HTTP_HOST,
        DEFAULT_DECK_HTTP_PORT,
        DEFAULT_DEV_DIAG_PATH,
        DEFAULT_HISTORY_PATH,
        DEFAULT_LOCK_PATH,
        DEFAULT_PIL_STATUS_FILE,
        DEFAULT_PROC_CONFIG_GZ,
        DEFAULT_PROC_MODULES,
        DEFAULT_PROC_MOUNTS,
        DEFAULT_PROC_NET_NETFILTER,
        DEFAULT_PROC_ROOT,
        DEFAULT_PROC_VERSION,
        DEFAULT_PSTORE_ARCHIVE_DIR,
        DEFAULT_PSTORE_DIR,
        DEFAULT_REPORT_PATH,
        DEFAULT_SYS_MODULE_NF_TABLES,
        DEFAULT_TRACEFS_DIR,
        ENV_OPT_IN,
        EXPECTED_KERNEL_RELEASE,
        LAB_MODULE_NAME,
        REASON_CONFIG_GZ_MISSING,
        REASON_OPT_IN_DISABLED,
        REASON_PROC_MODULES_MISSING,
        REASON_PSTORE_UNMOUNTED,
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
    )
except ImportError:  # pragma: no cover - direct execution fallback
    _repo_root = str(Path(__file__).resolve().parents[3])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from deck.lab.kernel_tier1 import (
        DEFAULT_BCB_MISC_PATH,
        DEFAULT_CONFIGFS_DIR,
        DEFAULT_DEBUGFS_TRACING_DIR,
        DEFAULT_DECK_HTTP_HOST,
        DEFAULT_DECK_HTTP_PORT,
        DEFAULT_DEV_DIAG_PATH,
        DEFAULT_HISTORY_PATH,
        DEFAULT_LOCK_PATH,
        DEFAULT_PIL_STATUS_FILE,
        DEFAULT_PROC_CONFIG_GZ,
        DEFAULT_PROC_MODULES,
        DEFAULT_PROC_MOUNTS,
        DEFAULT_PROC_NET_NETFILTER,
        DEFAULT_PROC_ROOT,
        DEFAULT_PROC_VERSION,
        DEFAULT_PSTORE_ARCHIVE_DIR,
        DEFAULT_PSTORE_DIR,
        DEFAULT_REPORT_PATH,
        DEFAULT_SYS_MODULE_NF_TABLES,
        DEFAULT_TRACEFS_DIR,
        ENV_OPT_IN,
        EXPECTED_KERNEL_RELEASE,
        LAB_MODULE_NAME,
        REASON_CONFIG_GZ_MISSING,
        REASON_OPT_IN_DISABLED,
        REASON_PROC_MODULES_MISSING,
        REASON_PSTORE_UNMOUNTED,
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
    )

_PROC_VERSION_RE = re.compile(r"^Linux\s+version\s+(\S+)")
_HTTP_STATUS_RE = re.compile(r"^HTTP/\d+\.\d+\s+(\d{3})\b")
_PSTORE_PREFIXES = ("console-ramoops", "dmesg-ramoops")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_text_no_symlink(path: Path) -> Tuple[Optional[str], Optional[str]]:
    p_str = os.fspath(path)
    if os.path.islink(p_str):
        return None, f"UNSAFE_SYMLINK:{p_str}"
    if not os.path.exists(p_str):
        return None, f"MISSING_FILE:{p_str}"

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    try:
        fd = os.open(p_str, flags)
    except OSError as exc:
        return None, f"OPEN_ERROR:{exc.errno}:{p_str}"

    try:
        with os.fdopen(fd, "rb") as fh:
            return fh.read().decode("utf-8", errors="replace"), None
    except OSError as exc:
        return None, f"READ_ERROR:{exc.errno}:{p_str}"


def _read_proc_mounts(
    proc_mounts_path: Path = Path(DEFAULT_PROC_MOUNTS),
) -> Tuple[List[Tuple[str, str, str, str]], Optional[str]]:
    """Parse ``/proc/mounts`` into ``(source, mount_point, fs_type, options)`` tuples."""
    raw, err = _read_text_no_symlink(proc_mounts_path)
    if err is not None or raw is None:
        return [], err
    entries: List[Tuple[str, str, str, str]] = []
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        entries.append((parts[0], os.path.normpath(parts[1]), parts[2], parts[3]))
    return entries, None


def _is_mount_with_fstype(
    entries: List[Tuple[str, str, str, str]],
    target: Path,
    fs_type: str,
) -> bool:
    target_norm = os.path.normpath(os.fspath(target))
    for _src, mnt, fst, _opts in entries:
        if mnt == target_norm and fst == fs_type:
            return True
    return False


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


def _scan_pstore_archive(archive_dir: Path) -> Tuple[List[str], Optional[str]]:
    a_str = os.fspath(archive_dir)
    if os.path.islink(a_str):
        return [], f"UNSAFE_SYMLINK:{a_str}"
    if not os.path.isdir(a_str):
        return [], None
    try:
        entries = sorted(os.listdir(a_str))
    except OSError as exc:
        return [], f"LIST_ERROR:{exc.errno}:{a_str}"

    found: List[str] = []
    for entry in entries:
        if entry.startswith("."):
            continue
        if not any(token in entry for token in _PSTORE_PREFIXES):
            continue
        full = os.path.join(a_str, entry)
        if os.path.islink(full):
            continue
        if os.path.isfile(full):
            found.append(entry)
    return found, None


def inspect_pstore(
    pstore_dir: Path,
    *,
    proc_mounts_path: Path = Path(DEFAULT_PROC_MOUNTS),
    archive_dir: Optional[Path] = None,
    pstore_consume_source: bool = False,
) -> Dict[str, Any]:
    """Inspect ``/sys/fs/pstore`` mount status and ramoops crash artifacts.

    Fails closed (``clean: False``, ``error: "PSTORE_UNMOUNTED"``) when
    ``pstore_dir`` does not exist or is not a mounted ``pstore`` filesystem
    in ``/proc/mounts``. When ``pstore_consume_source`` is active, also
    inspects the host-harvested archive directory so consumed crash logs
    cannot hide a panic.
    """
    p_str = os.fspath(pstore_dir)
    resolved_archive = (
        archive_dir if archive_dir is not None else Path(DEFAULT_PSTORE_ARCHIVE_DIR)
    )
    archive_artifacts: List[str] = []
    archive_error: Optional[str] = None
    if pstore_consume_source:
        archive_artifacts, archive_error = _scan_pstore_archive(resolved_archive)

    if os.path.islink(p_str):
        return {
            "present": False,
            "mounted": False,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "archive_checked": bool(pstore_consume_source),
            "archive_path": os.fspath(resolved_archive) if pstore_consume_source else None,
            "archive_artifact_count": len(archive_artifacts),
            "archive_artifacts": archive_artifacts,
            "archive_error": archive_error,
            "error": f"UNSAFE_SYMLINK:{p_str}",
        }

    mount_entries, mounts_err = _read_proc_mounts(proc_mounts_path)
    if mounts_err is not None and mounts_err.startswith("UNSAFE_SYMLINK:"):
        return {
            "present": os.path.isdir(p_str),
            "mounted": False,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "archive_checked": bool(pstore_consume_source),
            "archive_path": os.fspath(resolved_archive) if pstore_consume_source else None,
            "archive_artifact_count": len(archive_artifacts),
            "archive_artifacts": archive_artifacts,
            "archive_error": archive_error,
            "error": mounts_err,
        }

    is_dir = os.path.isdir(p_str)
    is_mounted = _is_mount_with_fstype(mount_entries, pstore_dir, "pstore")
    if not is_dir or not is_mounted:
        return {
            "present": is_dir,
            "mounted": False,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "archive_checked": bool(pstore_consume_source),
            "archive_path": os.fspath(resolved_archive) if pstore_consume_source else None,
            "archive_artifact_count": len(archive_artifacts),
            "archive_artifacts": archive_artifacts,
            "archive_error": archive_error,
            "error": REASON_PSTORE_UNMOUNTED,
        }

    artifacts: List[str] = []
    try:
        entries = sorted(os.listdir(p_str))
    except OSError as exc:
        return {
            "present": True,
            "mounted": True,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "archive_checked": bool(pstore_consume_source),
            "archive_path": os.fspath(resolved_archive) if pstore_consume_source else None,
            "archive_artifact_count": len(archive_artifacts),
            "archive_artifacts": archive_artifacts,
            "archive_error": archive_error,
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

    clean = (
        len(artifacts) == 0
        and len(archive_artifacts) == 0
        and archive_error is None
    )
    return {
        "present": True,
        "mounted": True,
        "path": p_str,
        "clean": clean,
        "artifact_count": len(artifacts),
        "artifacts": artifacts,
        "archive_checked": bool(pstore_consume_source),
        "archive_path": os.fspath(resolved_archive) if pstore_consume_source else None,
        "archive_artifact_count": len(archive_artifacts),
        "archive_artifacts": archive_artifacts,
        "archive_error": archive_error,
        "error": archive_error,
    }


def inspect_pil_status(pil_status_path: Path) -> Dict[str, Any]:
    """Verify ``a506_zap`` PIL guard status file reports ``OK_HEALTHY``."""
    raw, err = _read_text_no_symlink(pil_status_path)
    if err is not None or raw is None:
        return {
            "ok": False,
            "present": False,
            "path": os.fspath(pil_status_path),
            "status": None,
            "raw": None,
            "error": err,
        }

    first_line = ""
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped:
            first_line = stripped
            break

    parsed_status: Optional[str] = None
    for token in first_line.split():
        if token.startswith("status="):
            parsed_status = token.split("=", 1)[1].strip()
            break
    if parsed_status is None and first_line == "OK_HEALTHY":
        parsed_status = "OK_HEALTHY"

    ok = parsed_status == "OK_HEALTHY"
    return {
        "ok": ok,
        "present": True,
        "path": os.fspath(pil_status_path),
        "status": parsed_status,
        "raw": first_line,
        "error": None if ok else f"PIL_STATUS_UNHEALTHY:{parsed_status or 'UNKNOWN'}",
    }


def inspect_bcb_misc(bcb_misc_path: Path) -> Dict[str, Any]:
    """Verify the first 32 bytes of the ``misc`` BCB command field are clean (all NUL)."""
    p_str = os.fspath(bcb_misc_path)
    follow_block_symlink = False
    if os.path.islink(p_str):
        try:
            st = os.stat(p_str)
            if stat.S_ISBLK(st.st_mode):
                follow_block_symlink = True
            else:
                return {
                    "ok": False,
                    "present": False,
                    "path": p_str,
                    "command": None,
                    "clean": False,
                    "error": f"UNSAFE_SYMLINK:{p_str}",
                }
        except OSError:
            return {
                "ok": False,
                "present": False,
                "path": p_str,
                "command": None,
                "clean": False,
                "error": f"UNSAFE_SYMLINK:{p_str}",
            }

    if not os.path.exists(p_str):
        return {
            "ok": False,
            "present": False,
            "path": p_str,
            "command": None,
            "clean": False,
            "error": f"MISSING_FILE:{p_str}",
        }

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW") and not follow_block_symlink:
        flags |= os.O_NOFOLLOW

    try:
        fd = os.open(p_str, flags)
    except OSError as exc:
        return {
            "ok": False,
            "present": False,
            "path": p_str,
            "command": None,
            "clean": False,
            "error": f"OPEN_ERROR:{exc.errno}:{p_str}",
        }

    try:
        with os.fdopen(fd, "rb") as fh:
            cmd_bytes = fh.read(32)
    except OSError as exc:
        return {
            "ok": False,
            "present": True,
            "path": p_str,
            "command": None,
            "clean": False,
            "error": f"READ_ERROR:{exc.errno}:{p_str}",
        }

    if len(cmd_bytes) < 32:
        return {
            "ok": False,
            "present": True,
            "path": p_str,
            "command": None,
            "clean": False,
            "error": f"BCB_SHORT_READ:{len(cmd_bytes)}",
        }

    if cmd_bytes == b"\x00" * 32:
        return {
            "ok": True,
            "present": True,
            "path": p_str,
            "command": "empty",
            "clean": True,
            "error": None,
        }

    nul_idx = cmd_bytes.find(b"\x00")
    prefix = cmd_bytes[:nul_idx] if nul_idx != -1 else cmd_bytes
    if prefix == b"boot-recovery":
        cmd = "boot-recovery"
    elif prefix == b"bootonce-bootloader":
        cmd = "bootonce-bootloader"
    elif nul_idx == 0:
        cmd = "unknown:leading-nul-nonzero"
    else:
        cmd = f"unknown:{prefix.hex()}"

    return {
        "ok": False,
        "present": True,
        "path": p_str,
        "command": cmd,
        "clean": False,
        "error": f"BCB_DIRTY:{cmd}",
    }


def inspect_watchdog_process(proc_root: Path) -> Dict[str, Any]:
    """Verify ``deck_watchdog.sh`` is running via ``/proc/<pid>/cmdline``."""
    p_str = os.fspath(proc_root)
    if os.path.islink(p_str):
        return {
            "ok": False,
            "running": False,
            "pids": [],
            "proc_root": p_str,
            "error": f"UNSAFE_SYMLINK:{p_str}",
        }
    if not os.path.isdir(p_str):
        return {
            "ok": False,
            "running": False,
            "pids": [],
            "proc_root": p_str,
            "error": f"MISSING_DIR:{p_str}",
        }

    matched_pids: List[int] = []
    try:
        entries = os.listdir(p_str)
    except OSError as exc:
        return {
            "ok": False,
            "running": False,
            "pids": [],
            "proc_root": p_str,
            "error": f"LIST_ERROR:{exc.errno}:{p_str}",
        }

    for entry in entries:
        if not entry.isdigit():
            continue
        cmdline_path = Path(p_str) / entry / "cmdline"
        raw, err = _read_text_no_symlink(cmdline_path)
        if err is not None or raw is None:
            continue
        args = [tok for tok in raw.split("\x00") if tok]
        if any("deck_watchdog.sh" in tok for tok in args):
            matched_pids.append(int(entry))

    matched_pids.sort()
    running = len(matched_pids) > 0
    return {
        "ok": running,
        "running": running,
        "pids": matched_pids,
        "proc_root": p_str,
        "error": None if running else "WATCHDOG_NOT_RUNNING",
    }


def inspect_dev_diag(dev_diag_path: Path) -> Dict[str, Any]:
    """Verify ``/dev/diag`` exists and is not a symlink or directory."""
    p_str = os.fspath(dev_diag_path)
    if os.path.islink(p_str):
        return {
            "ok": False,
            "present": False,
            "is_char_device": False,
            "path": p_str,
            "error": f"UNSAFE_SYMLINK:{p_str}",
        }
    try:
        st = os.lstat(p_str)
    except OSError:
        return {
            "ok": False,
            "present": False,
            "is_char_device": False,
            "path": p_str,
            "error": f"MISSING_DEVICE:{p_str}",
        }

    if stat.S_ISDIR(st.st_mode):
        return {
            "ok": False,
            "present": False,
            "is_char_device": False,
            "path": p_str,
            "error": f"INVALID_DEVICE_DIR:{p_str}",
        }

    is_chr = stat.S_ISCHR(st.st_mode)
    return {
        "ok": True,
        "present": True,
        "is_char_device": is_chr,
        "path": p_str,
        "error": None,
    }


def inspect_deck_http(
    host: str = DEFAULT_DECK_HTTP_HOST,
    port: int = DEFAULT_DECK_HTTP_PORT,
    *,
    timeout: float = 2.0,
) -> Dict[str, Any]:
    """Probe local loopback ``:8400`` HTTP responsiveness (offline-first)."""
    if host not in _LOOPBACK_HOSTS:
        return {
            "ok": False,
            "responsive": False,
            "host": host,
            "port": port,
            "http_status": None,
            "error": f"NON_LOOPBACK_HOST_REFUSED:{host}",
        }

    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            req = f"GET / HTTP/1.0\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n"
            sock.sendall(req.encode("ascii"))
            chunk = sock.recv(1024).decode("latin-1", errors="replace")
    except OSError as exc:
        return {
            "ok": False,
            "responsive": False,
            "host": host,
            "port": port,
            "http_status": None,
            "error": f"CONNECT_ERROR:{exc}",
        }

    first_line = chunk.splitlines()[0].strip() if chunk else ""
    match = _HTTP_STATUS_RE.match(first_line)
    http_status = int(match.group(1)) if match else None
    ok = http_status is not None and 100 <= http_status < 500
    return {
        "ok": ok,
        "responsive": ok,
        "host": host,
        "port": port,
        "http_status": http_status,
        "error": None if ok else f"UNHEALTHY_HTTP_RESPONSE:{first_line or 'EMPTY'}",
    }


def inspect_ftrace(
    tracefs_dir: Path,
    debugfs_tracing_dir: Path,
    *,
    proc_mounts_path: Path = Path(DEFAULT_PROC_MOUNTS),
) -> Dict[str, Any]:
    """Verify live ``ftrace`` tracing directory visibility and mount backing."""
    for cand in (tracefs_dir, debugfs_tracing_dir):
        if os.path.islink(os.fspath(cand)):
            return {
                "ok": False,
                "visible": False,
                "tracing_dir": os.fspath(cand),
                "available_tracers": [],
                "events_dir_exists": False,
                "mounts": {"debugfs_mounted": False, "tracefs_mounted": False},
                "error": f"UNSAFE_SYMLINK:{cand}",
            }

    mount_entries, mounts_err = _read_proc_mounts(proc_mounts_path)
    debugfs_mounted = any(fst == "debugfs" for _s, _m, fst, _o in mount_entries)
    tracefs_mounted = any(fst == "tracefs" for _s, _m, fst, _o in mount_entries)

    resolved: Optional[Path] = None
    events_exists = False
    tracers: List[str] = []
    for cand in (tracefs_dir, debugfs_tracing_dir):
        if not os.path.isdir(os.fspath(cand)):
            continue
        ev_dir = cand / "events"
        avail_file = cand / "available_tracers"
        if (ev_dir.is_dir() and not ev_dir.is_symlink()) or (
            avail_file.is_file() and not avail_file.is_symlink()
        ):
            resolved = cand
            events_exists = ev_dir.is_dir() and not ev_dir.is_symlink()
            raw_tracers, _err = _read_text_no_symlink(avail_file)
            if raw_tracers:
                tracers = [tok for tok in raw_tracers.split() if tok]
            break

    visible = resolved is not None
    mounted = debugfs_mounted or tracefs_mounted
    ok = visible and mounted
    err: Optional[str] = None
    if mounts_err is not None and mounts_err.startswith("UNSAFE_SYMLINK:"):
        ok = False
        err = mounts_err
    elif not mounted:
        err = "FTRACE_NOT_MOUNTED"
    elif not visible:
        err = "FTRACE_DIR_MISSING"

    return {
        "ok": ok,
        "visible": visible,
        "tracing_dir": os.fspath(resolved) if resolved is not None else None,
        "available_tracers": tracers,
        "events_dir_exists": events_exists,
        "mounts": {
            "debugfs_mounted": debugfs_mounted,
            "tracefs_mounted": tracefs_mounted,
        },
        "error": err,
    }


def inspect_nf_tables(
    sys_module_path: Path,
    proc_netfilter_path: Path,
    modules_result: Mapping[str, Any],
    kconfig_result: Mapping[str, Any],
) -> Dict[str, Any]:
    """Verify live ``nf_tables`` availability via sysfs, modules, or built-in netfilter."""
    for cand in (sys_module_path, proc_netfilter_path):
        if os.path.islink(os.fspath(cand)):
            return {
                "ok": False,
                "available": False,
                "sys_module_present": False,
                "proc_netfilter_present": False,
                "loaded_in_modules": False,
                "kconfig_enabled": False,
                "error": f"UNSAFE_SYMLINK:{cand}",
            }

    sys_mod_present = os.path.isdir(os.fspath(sys_module_path))
    proc_nf_present = os.path.isdir(os.fspath(proc_netfilter_path))
    loaded_in_modules = any(
        entry.get("name") == "nf_tables"
        for entry in modules_result.get("loaded_modules", [])
        if isinstance(entry, Mapping)
    )
    kconfig_enabled = (
        kconfig_result.get("required_flags", {}).get("CONFIG_NF_TABLES") == "y"
    )
    available = sys_mod_present or loaded_in_modules or (proc_nf_present and kconfig_enabled)
    return {
        "ok": available,
        "available": available,
        "sys_module_present": sys_mod_present,
        "proc_netfilter_present": proc_nf_present,
        "loaded_in_modules": loaded_in_modules,
        "kconfig_enabled": kconfig_enabled,
        "error": None if available else "NF_TABLES_UNAVAILABLE",
    }


def inspect_configfs(
    configfs_dir: Path,
    *,
    proc_mounts_path: Path = Path(DEFAULT_PROC_MOUNTS),
) -> Dict[str, Any]:
    """Verify ``configfs`` is mounted at ``/sys/kernel/config`` for ``CONFIG_USB_CONFIGFS``."""
    p_str = os.fspath(configfs_dir)
    if os.path.islink(p_str):
        return {
            "ok": False,
            "present": False,
            "mounted": False,
            "path": p_str,
            "usb_gadget_dir_exists": False,
            "error": f"UNSAFE_SYMLINK:{p_str}",
        }

    mount_entries, mounts_err = _read_proc_mounts(proc_mounts_path)
    if mounts_err is not None and mounts_err.startswith("UNSAFE_SYMLINK:"):
        return {
            "ok": False,
            "present": os.path.isdir(p_str),
            "mounted": False,
            "path": p_str,
            "usb_gadget_dir_exists": False,
            "error": mounts_err,
        }

    present = os.path.isdir(p_str)
    mounted = _is_mount_with_fstype(mount_entries, configfs_dir, "configfs")
    usb_gadget = configfs_dir / "usb_gadget"
    usb_gadget_exists = present and usb_gadget.is_dir() and not usb_gadget.is_symlink()
    ok = present and mounted
    return {
        "ok": ok,
        "present": present,
        "mounted": mounted,
        "path": p_str,
        "usb_gadget_dir_exists": usb_gadget_exists,
        "error": None if ok else "CONFIGFS_UNMOUNTED",
    }


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> Optional[str]:
    p_str = os.fspath(path)
    if os.path.islink(p_str):
        return f"UNSAFE_SYMLINK:{p_str}"
    parent = os.path.dirname(os.path.abspath(p_str))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".audit_tmp_", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, p_str)
    except OSError as exc:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        return f"WRITE_ERROR:{exc.errno}:{p_str}"
    return None


def _collect_secondary_failures(
    *,
    version_result: Mapping[str, Any],
    pstore_result: Mapping[str, Any],
    production_guards: Mapping[str, Mapping[str, Any]],
    tier1_interfaces: Mapping[str, Mapping[str, Any]],
) -> List[str]:
    failures: List[str] = []
    if not version_result["present"] or not version_result["vermagic_match"]:
        failures.append("VERMAGIC_MISMATCH")

    if not pstore_result["clean"]:
        p_err = pstore_result.get("error")
        if p_err == REASON_PSTORE_UNMOUNTED:
            failures.append(REASON_PSTORE_UNMOUNTED)
        elif p_err and pstore_result.get("artifact_count", 0) == 0 and pstore_result.get("archive_artifact_count", 0) == 0:
            failures.append(str(p_err))
        if pstore_result.get("artifact_count", 0) > 0:
            failures.append(
                f"PSTORE_CRASH_ARTIFACTS:{pstore_result['artifact_count']}"
            )
        if pstore_result.get("archive_artifact_count", 0) > 0:
            failures.append(
                f"PSTORE_ARCHIVE_CRASH_ARTIFACTS:{pstore_result['archive_artifact_count']}"
            )

    if not production_guards["a506_zap_pil"]["ok"]:
        failures.append("PIL_A506_ZAP_UNHEALTHY")
    if not production_guards["misc_bcb"]["ok"]:
        failures.append("BCB_MISC_UNHEALTHY")
    if not production_guards["deck_watchdog"]["ok"]:
        failures.append("DECK_WATCHDOG_NOT_RUNNING")
    if not production_guards["dev_diag"]["ok"]:
        failures.append("DEV_DIAG_MISSING")
    if not production_guards["deck_http_8400"]["ok"]:
        failures.append("DECK_HTTP_8400_UNRESPONSIVE")

    if not tier1_interfaces["ftrace"]["ok"]:
        failures.append("TIER1_FTRACE_UNAVAILABLE")
    if not tier1_interfaces["nf_tables"]["ok"]:
        failures.append("TIER1_NF_TABLES_UNAVAILABLE")
    if not tier1_interfaces["configfs"]["ok"]:
        failures.append("TIER1_CONFIGFS_UNMOUNTED")

    return failures


def run_audit(
    *,
    env: Optional[Mapping[str, str]] = None,
    config_gz_path: Path = Path(DEFAULT_PROC_CONFIG_GZ),
    modules_path: Path = Path(DEFAULT_PROC_MODULES),
    version_path: Path = Path(DEFAULT_PROC_VERSION),
    proc_mounts_path: Path = Path(DEFAULT_PROC_MOUNTS),
    pstore_dir: Path = Path(DEFAULT_PSTORE_DIR),
    pstore_archive_dir: Optional[Path] = None,
    pstore_consume_source: Optional[bool] = None,
    pil_status_path: Path = Path(DEFAULT_PIL_STATUS_FILE),
    bcb_misc_path: Path = Path(DEFAULT_BCB_MISC_PATH),
    proc_root: Path = Path(DEFAULT_PROC_ROOT),
    dev_diag_path: Path = Path(DEFAULT_DEV_DIAG_PATH),
    deck_http_host: str = DEFAULT_DECK_HTTP_HOST,
    deck_http_port: int = DEFAULT_DECK_HTTP_PORT,
    deck_http_timeout: float = 2.0,
    tracefs_dir: Path = Path(DEFAULT_TRACEFS_DIR),
    debugfs_tracing_dir: Path = Path(DEFAULT_DEBUGFS_TRACING_DIR),
    configfs_dir: Path = Path(DEFAULT_CONFIGFS_DIR),
    sys_module_nf_tables_path: Path = Path(DEFAULT_SYS_MODULE_NF_TABLES),
    proc_net_netfilter_path: Path = Path(DEFAULT_PROC_NET_NETFILTER),
    expected_vermagic: str = EXPECTED_KERNEL_RELEASE,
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
        # Check for unsafe symlinks first on core inputs/outputs
        for candidate in (
            config_gz_path,
            modules_path,
            version_path,
            proc_mounts_path,
            pstore_dir,
            resolved_report,
        ):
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

        consume_source = (
            pstore_consume_source
            if pstore_consume_source is not None
            else source_env.get("PSTORE_CONSUME_SOURCE", "").strip() == "1"
        )
        resolved_archive_dir = (
            pstore_archive_dir
            if pstore_archive_dir is not None
            else Path(source_env.get("PSTORE_ARCHIVE_DIR", DEFAULT_PSTORE_ARCHIVE_DIR))
        )

        modules_result = inspect_proc_modules(modules_path)
        version_result = inspect_proc_version(
            version_path, expected_vermagic=expected_vermagic
        )
        pstore_result = inspect_pstore(
            pstore_dir,
            proc_mounts_path=proc_mounts_path,
            archive_dir=resolved_archive_dir,
            pstore_consume_source=consume_source,
        )

        production_guards: Dict[str, Dict[str, Any]] = {
            "a506_zap_pil": inspect_pil_status(pil_status_path),
            "misc_bcb": inspect_bcb_misc(bcb_misc_path),
            "deck_watchdog": inspect_watchdog_process(proc_root),
            "dev_diag": inspect_dev_diag(dev_diag_path),
            "deck_http_8400": inspect_deck_http(
                deck_http_host, deck_http_port, timeout=deck_http_timeout
            ),
        }

        tier1_interfaces: Dict[str, Dict[str, Any]] = {
            "ftrace": inspect_ftrace(
                tracefs_dir, debugfs_tracing_dir, proc_mounts_path=proc_mounts_path
            ),
            "nf_tables": inspect_nf_tables(
                sys_module_nf_tables_path,
                proc_net_netfilter_path,
                modules_result,
                kconfig_result,
            ),
            "configfs": inspect_configfs(
                configfs_dir, proc_mounts_path=proc_mounts_path
            ),
        }

        failures: List[str] = []
        status = STATE_PASS
        reason = "OK"

        # Evaluate Kconfig before /proc/modules so stock kernels without
        # /proc/modules report Kconfig failures rather than masking as STANDBY.
        if not kconfig_result["present"]:
            status = STATE_STANDBY
            reason = REASON_CONFIG_GZ_MISSING
        elif not kconfig_result["ok"]:
            failures.append("KCONFIG_TIER1_VALIDATION_FAILED")
            if not modules_result["present"]:
                failures.append("PROC_MODULES_MISSING")
            failures.extend(
                _collect_secondary_failures(
                    version_result=version_result,
                    pstore_result=pstore_result,
                    production_guards=production_guards,
                    tier1_interfaces=tier1_interfaces,
                )
            )
            status = STATE_FAIL
            reason = failures[0]
        elif not modules_result["present"]:
            status = STATE_STANDBY
            reason = REASON_PROC_MODULES_MISSING
        else:
            failures.extend(
                _collect_secondary_failures(
                    version_result=version_result,
                    pstore_result=pstore_result,
                    production_guards=production_guards,
                    tier1_interfaces=tier1_interfaces,
                )
            )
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
            "production_guards": production_guards,
            "tier1_interfaces": tier1_interfaces,
            "failures": failures,
            "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
        }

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
                "pstore_archive_artifacts": list(
                    pstore_result.get("archive_artifacts", [])
                ),
                "production_guards_ok": all(
                    bool(g.get("ok")) for g in production_guards.values()
                ),
                "tier1_interfaces_ok": all(
                    bool(i.get("ok")) for i in tier1_interfaces.values()
                ),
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
        "--proc-mounts",
        type=Path,
        default=Path(DEFAULT_PROC_MOUNTS),
        help=f"Path to /proc/mounts (default: {DEFAULT_PROC_MOUNTS}).",
    )
    parser.add_argument(
        "--pstore-dir",
        type=Path,
        default=Path(DEFAULT_PSTORE_DIR),
        help=f"Path to /sys/fs/pstore (default: {DEFAULT_PSTORE_DIR}).",
    )
    parser.add_argument(
        "--pstore-archive-dir",
        type=Path,
        default=None,
        help=f"Path to host-harvested pstore archive (default: {DEFAULT_PSTORE_ARCHIVE_DIR}).",
    )
    parser.add_argument(
        "--pil-status",
        type=Path,
        default=Path(DEFAULT_PIL_STATUS_FILE),
        help=f"Path to a506_zap PIL status file (default: {DEFAULT_PIL_STATUS_FILE}).",
    )
    parser.add_argument(
        "--bcb-misc",
        type=Path,
        default=Path(DEFAULT_BCB_MISC_PATH),
        help=f"Path to misc BCB partition (default: {DEFAULT_BCB_MISC_PATH}).",
    )
    parser.add_argument(
        "--proc-root",
        type=Path,
        default=Path(DEFAULT_PROC_ROOT),
        help=f"Path to /proc root for process checks (default: {DEFAULT_PROC_ROOT}).",
    )
    parser.add_argument(
        "--dev-diag",
        type=Path,
        default=Path(DEFAULT_DEV_DIAG_PATH),
        help=f"Path to /dev/diag (default: {DEFAULT_DEV_DIAG_PATH}).",
    )
    parser.add_argument(
        "--deck-http-host",
        default=DEFAULT_DECK_HTTP_HOST,
        help=f"Loopback host for :8400 health check (default: {DEFAULT_DECK_HTTP_HOST}).",
    )
    parser.add_argument(
        "--deck-http-port",
        type=int,
        default=DEFAULT_DECK_HTTP_PORT,
        help=f"Port for deck HTTP health check (default: {DEFAULT_DECK_HTTP_PORT}).",
    )
    parser.add_argument(
        "--tracefs-dir",
        type=Path,
        default=Path(DEFAULT_TRACEFS_DIR),
        help=f"Path to tracefs tracing dir (default: {DEFAULT_TRACEFS_DIR}).",
    )
    parser.add_argument(
        "--debugfs-tracing-dir",
        type=Path,
        default=Path(DEFAULT_DEBUGFS_TRACING_DIR),
        help=f"Path to debugfs tracing dir (default: {DEFAULT_DEBUGFS_TRACING_DIR}).",
    )
    parser.add_argument(
        "--configfs-dir",
        type=Path,
        default=Path(DEFAULT_CONFIGFS_DIR),
        help=f"Path to configfs mount dir (default: {DEFAULT_CONFIGFS_DIR}).",
    )
    parser.add_argument(
        "--sys-module-nf-tables",
        type=Path,
        default=Path(DEFAULT_SYS_MODULE_NF_TABLES),
        help=f"Path to /sys/module/nf_tables (default: {DEFAULT_SYS_MODULE_NF_TABLES}).",
    )
    parser.add_argument(
        "--proc-net-netfilter",
        type=Path,
        default=Path(DEFAULT_PROC_NET_NETFILTER),
        help=f"Path to /proc/net/netfilter (default: {DEFAULT_PROC_NET_NETFILTER}).",
    )
    parser.add_argument(
        "--expected-vermagic",
        default=EXPECTED_KERNEL_RELEASE,
        help=f"Expected kernel release / vermagic (default: {EXPECTED_KERNEL_RELEASE}).",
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
        "--allow-standby",
        action="store_true",
        help="Return exit code 0 on STANDBY states (disabled in default gate mode).",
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
        proc_mounts_path=args.proc_mounts,
        pstore_dir=args.pstore_dir,
        pstore_archive_dir=args.pstore_archive_dir,
        pil_status_path=args.pil_status,
        bcb_misc_path=args.bcb_misc,
        proc_root=args.proc_root,
        dev_diag_path=args.dev_diag,
        deck_http_host=args.deck_http_host,
        deck_http_port=args.deck_http_port,
        tracefs_dir=args.tracefs_dir,
        debugfs_tracing_dir=args.debugfs_tracing_dir,
        configfs_dir=args.configfs_dir,
        sys_module_nf_tables_path=args.sys_module_nf_tables,
        proc_net_netfilter_path=args.proc_net_netfilter,
        expected_vermagic=args.expected_vermagic,
        lock_path=args.lock_file,
        report_path=args.report_path,
        history_path=args.history_path,
    )
    if args.compact:
        print(json.dumps(report, separators=(",", ":"), sort_keys=True))
    else:
        print(json.dumps(report, indent=2, sort_keys=True))

    if report["status"] == STATE_PASS:
        return 0
    if report["status"] == STATE_STANDBY:
        if report.get("reason") == REASON_OPT_IN_DISABLED or args.allow_standby:
            return 0
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
