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
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

try:
    from deck.lab.kernel_tier1 import (
        DEFAULT_BCB_MISC_PATHS,
        DEFAULT_CONFIGFS_DIR,
        DEFAULT_DECK_ENDPOINT_HOST,
        DEFAULT_DECK_ENDPOINT_PORT,
        DEFAULT_DIAG_PATH,
        DEFAULT_HISTORY_PATH,
        DEFAULT_LIB_MODULES_DIR,
        DEFAULT_LOCK_PATH,
        DEFAULT_NF_TABLES_PROC,
        DEFAULT_PIL_STATUS_PATH,
        DEFAULT_PROC_CONFIG_GZ,
        DEFAULT_PROC_MODULES,
        DEFAULT_PROC_MOUNTS,
        DEFAULT_PROC_ROOT,
        DEFAULT_PROC_VERSION,
        DEFAULT_PSTORE_DIR,
        DEFAULT_REPORT_PATH,
        DEFAULT_TRACING_DIRS,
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
        DEFAULT_BCB_MISC_PATHS,
        DEFAULT_CONFIGFS_DIR,
        DEFAULT_DECK_ENDPOINT_HOST,
        DEFAULT_DECK_ENDPOINT_PORT,
        DEFAULT_DIAG_PATH,
        DEFAULT_HISTORY_PATH,
        DEFAULT_LIB_MODULES_DIR,
        DEFAULT_LOCK_PATH,
        DEFAULT_NF_TABLES_PROC,
        DEFAULT_PIL_STATUS_PATH,
        DEFAULT_PROC_CONFIG_GZ,
        DEFAULT_PROC_MODULES,
        DEFAULT_PROC_MOUNTS,
        DEFAULT_PROC_ROOT,
        DEFAULT_PROC_VERSION,
        DEFAULT_PSTORE_DIR,
        DEFAULT_REPORT_PATH,
        DEFAULT_TRACING_DIRS,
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
_WATCHDOG_TOKENS = ("deck_watchdog.sh", "deck_supervisor.py")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_NETLINK_NETFILTER = getattr(socket, "NETLINK_NETFILTER", 12)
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


def _unescape_mount_field(raw: str) -> str:
    return (
        raw.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _parse_proc_mounts(
    proc_mounts_path: Path = Path(DEFAULT_PROC_MOUNTS),
) -> Tuple[Optional[Dict[str, Tuple[str, str]]], Optional[str]]:
    """Parse ``/proc/mounts`` into ``{norm_mountpoint: (fstype, options)}``."""
    raw, err = _read_text_no_symlink(proc_mounts_path)
    if err is not None or raw is None:
        return None, err or f"READ_ERROR:{os.fspath(proc_mounts_path)}"

    mounts: Dict[str, Tuple[str, str]] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) < 3:
            continue
        mountpoint = os.path.normpath(_unescape_mount_field(parts[1]))
        fstype = parts[2]
        opts = parts[3] if len(parts) > 3 else ""
        mounts[mountpoint] = (fstype, opts)
    return mounts, None


def inspect_pstore(
    pstore_dir: Path,
    *,
    proc_mounts_path: Path = Path(DEFAULT_PROC_MOUNTS),
) -> Dict[str, Any]:
    """Inspect ``/sys/fs/pstore`` for ramoops crash artifacts (fail-closed if unmounted)."""
    p_str = os.fspath(pstore_dir)
    if os.path.islink(p_str):
        return {
            "present": False,
            "mounted": False,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "error": f"UNSAFE_SYMLINK:{p_str}",
        }

    mounts, mounts_err = _parse_proc_mounts(proc_mounts_path)
    norm_target = os.path.normpath(p_str)
    mount_entry = mounts.get(norm_target) if mounts is not None else None
    is_pstore_mounted = bool(mount_entry is not None and mount_entry[0] == "pstore")

    if not os.path.isdir(p_str):
        return {
            "present": False,
            "mounted": False,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "error": mounts_err or "PSTORE_NOT_MOUNTED",
        }

    if not is_pstore_mounted:
        return {
            "present": True,
            "mounted": False,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "error": mounts_err or "PSTORE_NOT_MOUNTED",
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
        "path": p_str,
        "clean": len(artifacts) == 0,
        "artifact_count": len(artifacts),
        "artifacts": artifacts,
        "error": None,
    }


def inspect_ftrace_paths(
    tracing_dirs: Sequence[Path],
) -> Dict[str, Any]:
    """Verify at least one live ftrace tracing directory is mounted and readable."""
    checked = [os.fspath(p) for p in tracing_dirs]
    for cand in tracing_dirs:
        c_str = os.fspath(cand)
        if os.path.islink(c_str):
            continue
        if not os.path.isdir(c_str):
            continue
        events_path = cand / "events"
        avail_path = cand / "available_tracers"
        has_events = (not os.path.islink(os.fspath(events_path))) and events_path.is_dir()
        has_avail = (not os.path.islink(os.fspath(avail_path))) and avail_path.is_file()
        if has_events or has_avail:
            return {
                "ok": True,
                "path": c_str,
                "checked_paths": checked,
                "has_events_dir": has_events,
                "has_available_tracers": has_avail,
                "error": None,
            }
    return {
        "ok": False,
        "path": None,
        "checked_paths": checked,
        "has_events_dir": False,
        "has_available_tracers": False,
        "error": "FTRACE_TRACING_UNAVAILABLE",
    }


def inspect_configfs(
    configfs_dir: Path,
    *,
    proc_mounts_path: Path = Path(DEFAULT_PROC_MOUNTS),
) -> Dict[str, Any]:
    """Verify ``configfs`` is mounted and accessible."""
    c_str = os.fspath(configfs_dir)
    if os.path.islink(c_str):
        return {
            "ok": False,
            "present": False,
            "mounted": False,
            "path": c_str,
            "error": f"UNSAFE_SYMLINK:{c_str}",
        }
    mounts, mounts_err = _parse_proc_mounts(proc_mounts_path)
    norm_target = os.path.normpath(c_str)
    mount_entry = mounts.get(norm_target) if mounts is not None else None
    mounted = bool(mount_entry is not None and mount_entry[0] == "configfs")
    present = os.path.isdir(c_str)
    ok = present and mounted
    err = None if ok else (mounts_err or "CONFIGFS_NOT_MOUNTED")
    return {
        "ok": ok,
        "present": present,
        "mounted": mounted,
        "path": c_str,
        "error": err,
    }


def inspect_nf_tables(
    proc_path: Path = Path(DEFAULT_NF_TABLES_PROC),
    *,
    allow_netlink_probe: Optional[bool] = None,
) -> Dict[str, Any]:
    """Verify ``nf_tables`` availability via procfs or netfilter netlink socket."""
    p_str = os.fspath(proc_path)
    proc_available = False
    proc_err: Optional[str] = None
    if os.path.islink(p_str):
        proc_err = f"UNSAFE_SYMLINK:{p_str}"
    elif os.path.isdir(p_str) or os.path.isfile(p_str):
        proc_available = True

    should_probe_netlink = (
        (os.path.normpath(p_str) == os.path.normpath(DEFAULT_NF_TABLES_PROC))
        if allow_netlink_probe is None
        else allow_netlink_probe
    )

    netlink_available = False
    netlink_err: Optional[str] = None
    if should_probe_netlink and hasattr(socket, "AF_NETLINK"):
        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, _NETLINK_NETFILTER)
            netlink_available = True
        except PermissionError:
            # Protocol exists in kernel; process merely lacks CAP_NET_ADMIN.
            netlink_available = True
        except OSError as exc:
            netlink_err = f"NETLINK_ERROR:{exc.errno}"
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    ok = proc_available or netlink_available
    return {
        "ok": ok,
        "proc_path": p_str,
        "proc_available": proc_available,
        "netlink_available": netlink_available,
        "error": None if ok else (proc_err or netlink_err or "NF_TABLES_UNAVAILABLE"),
    }


def inspect_lib_modules(
    lib_modules_dir: Path = Path(DEFAULT_LIB_MODULES_DIR),
) -> Dict[str, Any]:
    """Verify ``/lib/modules`` is visible and non-empty inside the chroot."""
    m_str = os.fspath(lib_modules_dir)
    if os.path.islink(m_str):
        return {
            "ok": False,
            "present": False,
            "path": m_str,
            "entry_count": 0,
            "error": f"UNSAFE_SYMLINK:{m_str}",
        }
    if not os.path.isdir(m_str):
        return {
            "ok": False,
            "present": False,
            "path": m_str,
            "entry_count": 0,
            "error": "LIB_MODULES_MISSING",
        }
    try:
        entries = [e for e in os.listdir(m_str) if not e.startswith(".")]
    except OSError as exc:
        return {
            "ok": False,
            "present": True,
            "path": m_str,
            "entry_count": 0,
            "error": f"LIST_ERROR:{exc.errno}:{m_str}",
        }
    ok = len(entries) > 0
    return {
        "ok": ok,
        "present": True,
        "path": m_str,
        "entry_count": len(entries),
        "error": None if ok else "LIB_MODULES_EMPTY",
    }


def inspect_tier1_interfaces(
    *,
    tracing_dirs: Sequence[Path],
    configfs_dir: Path,
    proc_mounts_path: Path,
    nf_tables_proc_path: Path,
    nf_tables_netlink_probe: Optional[bool],
    lib_modules_dir: Path,
) -> Dict[str, Any]:
    """Run live Tier-1 interface visibility checks."""
    ftrace = inspect_ftrace_paths(tracing_dirs)
    configfs = inspect_configfs(configfs_dir, proc_mounts_path=proc_mounts_path)
    nf_tables = inspect_nf_tables(
        nf_tables_proc_path, allow_netlink_probe=nf_tables_netlink_probe
    )
    lib_modules = inspect_lib_modules(lib_modules_dir)

    failures: List[str] = []
    if not ftrace["ok"]:
        failures.append("TIER1_FTRACE_UNAVAILABLE")
    if not configfs["ok"]:
        failures.append("TIER1_CONFIGFS_UNAVAILABLE")
    if not nf_tables["ok"]:
        failures.append("TIER1_NF_TABLES_UNAVAILABLE")
    if not lib_modules["ok"]:
        failures.append("TIER1_LIB_MODULES_UNAVAILABLE")

    return {
        "ok": len(failures) == 0,
        "ftrace": ftrace,
        "configfs": configfs,
        "nf_tables": nf_tables,
        "lib_modules": lib_modules,
        "failures": failures,
    }


def inspect_pil_status(
    pil_status_path: Path = Path(DEFAULT_PIL_STATUS_PATH),
) -> Dict[str, Any]:
    """Verify ``a506_zap`` GPU PIL guard persisted ``OK_HEALTHY``."""
    p_str = os.fspath(pil_status_path)
    raw, err = _read_text_no_symlink(pil_status_path)
    if err is not None or raw is None:
        return {
            "ok": False,
            "present": False,
            "path": p_str,
            "status_value": None,
            "raw": None,
            "error": err or f"READ_ERROR:{p_str}",
        }

    first_line = raw.splitlines()[0].strip() if raw.splitlines() else ""
    status_value: Optional[str] = None
    for token in first_line.split():
        if token.startswith("status="):
            status_value = token.split("=", 1)[1].strip()
            break
    if status_value is None and first_line:
        status_value = first_line.split()[0]

    ok = status_value == "OK_HEALTHY"
    return {
        "ok": ok,
        "present": True,
        "path": p_str,
        "status_value": status_value,
        "raw": first_line,
        "error": None if ok else f"PIL_STATUS_NOT_HEALTHY:{status_value or 'EMPTY'}",
    }


def inspect_bcb_misc(
    bcb_misc_paths: Sequence[Path],
) -> Dict[str, Any]:
    """Inspect the 32-byte ``misc`` BCB command field and confirm it is all-zero."""
    checked = [os.fspath(p) for p in bcb_misc_paths]
    last_err: Optional[str] = None

    for cand in bcb_misc_paths:
        c_str = os.fspath(cand)
        try:
            lst = os.lstat(c_str)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                continue
            last_err = f"STAT_ERROR:{exc.errno}:{c_str}"
            continue

        is_link = stat.S_ISLNK(lst.st_mode)
        try:
            st = os.stat(c_str)
        except OSError as exc:
            last_err = f"STAT_ERROR:{exc.errno}:{c_str}"
            continue

        if stat.S_ISREG(st.st_mode):
            if is_link:
                return {
                    "ok": False,
                    "present": False,
                    "clean": False,
                    "path": c_str,
                    "checked_paths": checked,
                    "command": None,
                    "error": f"UNSAFE_SYMLINK:{c_str}",
                }
        elif not stat.S_ISBLK(st.st_mode):
            return {
                "ok": False,
                "present": False,
                "clean": False,
                "path": c_str,
                "checked_paths": checked,
                "command": None,
                "error": f"INVALID_BCB_DEVICE:{c_str}",
            }

        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
        if not is_link:
            flags |= getattr(os, "O_NOFOLLOW", 0)
        fd: Optional[int] = None
        try:
            fd = os.open(c_str, flags)
            fst = os.fstat(fd)
            if not (stat.S_ISBLK(fst.st_mode) or stat.S_ISREG(fst.st_mode)):
                return {
                    "ok": False,
                    "present": False,
                    "clean": False,
                    "path": c_str,
                    "checked_paths": checked,
                    "command": None,
                    "error": f"INVALID_BCB_DEVICE:{c_str}",
                }
            buf = bytearray()
            while len(buf) < 32:
                chunk = os.read(fd, 32 - len(buf))
                if not chunk:
                    break
                buf.extend(chunk)
        except OSError as exc:
            return {
                "ok": False,
                "present": True,
                "clean": False,
                "path": c_str,
                "checked_paths": checked,
                "command": None,
                "error": f"READ_ERROR:{exc.errno}:{c_str}",
            }
        finally:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass

        if len(buf) < 32:
            return {
                "ok": False,
                "present": True,
                "clean": False,
                "path": c_str,
                "checked_paths": checked,
                "command": None,
                "error": f"SHORT_BCB_READ:{len(buf)}:{c_str}",
            }

        cmd_bytes = bytes(buf[:32])
        if cmd_bytes == b"\x00" * 32:
            return {
                "ok": True,
                "present": True,
                "clean": True,
                "path": c_str,
                "checked_paths": checked,
                "command": "empty",
                "error": None,
            }

        nul_idx = cmd_bytes.find(b"\x00")
        prefix = cmd_bytes[:nul_idx] if nul_idx >= 0 else cmd_bytes
        if prefix and all(32 <= b <= 126 for b in prefix):
            parsed_cmd = prefix.decode("ascii")
        elif not prefix:
            parsed_cmd = "unknown:leading-nul-nonzero"
        else:
            parsed_cmd = f"unknown:{prefix.hex()}"

        return {
            "ok": False,
            "present": True,
            "clean": False,
            "path": c_str,
            "checked_paths": checked,
            "command": parsed_cmd,
            "error": f"BCB_COMMAND_NONEMPTY:{parsed_cmd}",
        }

    return {
        "ok": False,
        "present": False,
        "clean": False,
        "path": None,
        "checked_paths": checked,
        "command": None,
        "error": last_err or "BCB_MISC_NOT_FOUND",
    }


def inspect_watchdog_process(
    proc_root: Path = Path(DEFAULT_PROC_ROOT),
) -> Dict[str, Any]:
    """Verify ``deck_watchdog.sh`` (or ``deck_supervisor.py``) is running."""
    p_str = os.fspath(proc_root)
    if os.path.islink(p_str) or not os.path.isdir(p_str):
        return {
            "ok": False,
            "active": False,
            "proc_root": p_str,
            "matched_pids": [],
            "matched_process": None,
            "error": f"PROC_ROOT_UNAVAILABLE:{p_str}",
        }

    matched_pids: List[int] = []
    matched_process: Optional[str] = None
    try:
        entries = sorted(os.listdir(p_str))
    except OSError as exc:
        return {
            "ok": False,
            "active": False,
            "proc_root": p_str,
            "matched_pids": [],
            "matched_process": None,
            "error": f"LIST_ERROR:{exc.errno}:{p_str}",
        }

    for entry in entries:
        if not entry.isdigit():
            continue
        cmdline_path = proc_root / entry / "cmdline"
        raw, err = read_bounded_regular_file(cmdline_path, max_bytes=16384)
        if err is not None or not raw:
            continue
        cmdline_text = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace")
        for token in _WATCHDOG_TOKENS:
            if token in cmdline_text:
                matched_pids.append(int(entry))
                if matched_process is None:
                    matched_process = token
                break

    ok = len(matched_pids) > 0
    return {
        "ok": ok,
        "active": ok,
        "proc_root": p_str,
        "matched_pids": matched_pids,
        "matched_process": matched_process,
        "error": None if ok else "WATCHDOG_PROCESS_NOT_RUNNING",
    }


def inspect_diag_device(
    diag_path: Path = Path(DEFAULT_DIAG_PATH),
) -> Dict[str, Any]:
    """Verify ``/dev/diag`` exists (non-symlink) and is readable."""
    d_str = os.fspath(diag_path)
    try:
        st = os.lstat(d_str)
    except OSError as exc:
        return {
            "ok": False,
            "present": False,
            "readable": False,
            "path": d_str,
            "error": f"MISSING_OR_STAT_ERROR:{exc.errno}:{d_str}",
        }

    if stat.S_ISLNK(st.st_mode):
        return {
            "ok": False,
            "present": False,
            "readable": False,
            "path": d_str,
            "error": f"UNSAFE_SYMLINK:{d_str}",
        }
    if not (stat.S_ISCHR(st.st_mode) or stat.S_ISREG(st.st_mode)):
        return {
            "ok": False,
            "present": True,
            "readable": False,
            "path": d_str,
            "error": f"INVALID_DEVICE_TYPE:{d_str}",
        }

    flags = (
        os.O_RDONLY
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd: Optional[int] = None
    try:
        fd = os.open(d_str, flags)
    except OSError as exc:
        return {
            "ok": False,
            "present": True,
            "readable": False,
            "path": d_str,
            "error": f"OPEN_ERROR:{exc.errno}:{d_str}",
        }
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    return {
        "ok": True,
        "present": True,
        "readable": True,
        "path": d_str,
        "error": None,
    }


def inspect_deck_endpoint(
    host: str = DEFAULT_DECK_ENDPOINT_HOST,
    port: int = DEFAULT_DECK_ENDPOINT_PORT,
    timeout: float = 1.0,
) -> Dict[str, Any]:
    """Verify the local ``:8400`` deck endpoint is listening (loopback-only)."""
    if host not in _LOOPBACK_HOSTS:
        return {
            "ok": False,
            "listening": False,
            "host": host,
            "port": port,
            "error": f"REFUSED_NON_LOOPBACK_HOST:{host}",
        }
    if port <= 0 or port > 65535:
        return {
            "ok": False,
            "listening": False,
            "host": host,
            "port": port,
            "error": f"INVALID_PORT:{port}",
        }

    sock: Optional[socket.socket] = None
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
        return {
            "ok": True,
            "listening": True,
            "host": host,
            "port": port,
            "error": None,
        }
    except OSError as exc:
        return {
            "ok": False,
            "listening": False,
            "host": host,
            "port": port,
            "error": f"CONNECT_ERROR:{exc.errno}:{host}:{port}",
        }
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def inspect_production_guards(
    *,
    pil_status_path: Path,
    bcb_misc_paths: Sequence[Path],
    proc_root: Path,
    diag_path: Path,
    endpoint_host: str,
    endpoint_port: int,
    endpoint_timeout: float = 1.0,
) -> Dict[str, Any]:
    """Run all Gate 2 production-guard health checks."""
    pil = inspect_pil_status(pil_status_path)
    bcb = inspect_bcb_misc(bcb_misc_paths)
    watchdog = inspect_watchdog_process(proc_root)
    diag = inspect_diag_device(diag_path)
    endpoint = inspect_deck_endpoint(
        host=endpoint_host, port=endpoint_port, timeout=endpoint_timeout
    )

    failures: List[str] = []
    if not pil["ok"]:
        failures.append("GUARD_PIL_UNHEALTHY")
    if not bcb["ok"]:
        if bcb["present"] and not bcb["clean"] and bcb.get("command"):
            failures.append(f"GUARD_BCB_DIRTY:{bcb['command']}")
        else:
            failures.append("GUARD_BCB_UNREADABLE")
    if not watchdog["ok"]:
        failures.append("GUARD_WATCHDOG_INACTIVE")
    if not diag["ok"]:
        failures.append("GUARD_DIAG_UNREADABLE")
    if not endpoint["ok"]:
        failures.append("GUARD_ENDPOINT_8400_UNREACHABLE")

    return {
        "ok": len(failures) == 0,
        "a506_zap_pil": pil,
        "misc_bcb": bcb,
        "watchdog": watchdog,
        "diag": diag,
        "endpoint_8400": endpoint,
        "failures": failures,
    }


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
    tracing_dirs: Optional[Sequence[Path]] = None,
    configfs_dir: Path = Path(DEFAULT_CONFIGFS_DIR),
    nf_tables_proc_path: Path = Path(DEFAULT_NF_TABLES_PROC),
    nf_tables_netlink_probe: Optional[bool] = None,
    lib_modules_dir: Path = Path(DEFAULT_LIB_MODULES_DIR),
    pil_status_path: Path = Path(DEFAULT_PIL_STATUS_PATH),
    bcb_misc_path: Optional[Path] = None,
    proc_root: Path = Path(DEFAULT_PROC_ROOT),
    diag_path: Path = Path(DEFAULT_DIAG_PATH),
    endpoint_host: str = DEFAULT_DECK_ENDPOINT_HOST,
    endpoint_port: int = DEFAULT_DECK_ENDPOINT_PORT,
    endpoint_timeout: float = 1.0,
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

        resolved_tracing_dirs = (
            tuple(tracing_dirs)
            if tracing_dirs is not None
            else tuple(Path(p) for p in DEFAULT_TRACING_DIRS)
        )
        resolved_bcb_paths = (
            (bcb_misc_path,)
            if bcb_misc_path is not None
            else tuple(Path(p) for p in DEFAULT_BCB_MISC_PATHS)
        )

        modules_result = inspect_proc_modules(modules_path)
        version_result = inspect_proc_version(
            version_path, expected_vermagic=resolved_expected_vermagic
        )
        pstore_result = inspect_pstore(
            pstore_dir, proc_mounts_path=proc_mounts_path
        )
        tier1_interfaces_result = inspect_tier1_interfaces(
            tracing_dirs=resolved_tracing_dirs,
            configfs_dir=configfs_dir,
            proc_mounts_path=proc_mounts_path,
            nf_tables_proc_path=nf_tables_proc_path,
            nf_tables_netlink_probe=nf_tables_netlink_probe,
            lib_modules_dir=lib_modules_dir,
        )
        production_guards_result = inspect_production_guards(
            pil_status_path=pil_status_path,
            bcb_misc_paths=resolved_bcb_paths,
            proc_root=proc_root,
            diag_path=diag_path,
            endpoint_host=endpoint_host,
            endpoint_port=endpoint_port,
            endpoint_timeout=endpoint_timeout,
        )

        def _append_pstore_failure(dst: List[str]) -> None:
            if not pstore_result["clean"]:
                if not pstore_result.get("mounted", False):
                    dst.append("PSTORE_NOT_MOUNTED")
                elif pstore_result.get("error"):
                    dst.append(f"PSTORE_INSPECT_ERROR:{pstore_result['error']}")
                else:
                    dst.append(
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
            failures.append("KCONFIG_TIER1_VALIDATION_FAILED")
            if modules_missing:
                failures.append("PROC_MODULES_MISSING")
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
        dest="tracing_dirs",
        action="append",
        type=Path,
        default=None,
        help="Tracing directory to probe for ftrace (repeatable; defaults to debugfs/tracefs paths).",
    )
    parser.add_argument(
        "--configfs-dir",
        type=Path,
        default=Path(DEFAULT_CONFIGFS_DIR),
        help=f"Path to configfs mountpoint (default: {DEFAULT_CONFIGFS_DIR}).",
    )
    parser.add_argument(
        "--nf-tables-proc",
        type=Path,
        default=Path(DEFAULT_NF_TABLES_PROC),
        help=f"Path to netfilter proc entry (default: {DEFAULT_NF_TABLES_PROC}).",
    )
    parser.add_argument(
        "--lib-modules-dir",
        type=Path,
        default=Path(DEFAULT_LIB_MODULES_DIR),
        help=f"Path to /lib/modules directory (default: {DEFAULT_LIB_MODULES_DIR}).",
    )
    parser.add_argument(
        "--pil-status",
        type=Path,
        default=Path(DEFAULT_PIL_STATUS_PATH),
        help=f"Path to a506_zap PIL status file (default: {DEFAULT_PIL_STATUS_PATH}).",
    )
    parser.add_argument(
        "--bcb-misc",
        type=Path,
        default=None,
        help="Override path to misc BCB block device or image.",
    )
    parser.add_argument(
        "--proc-root",
        type=Path,
        default=Path(DEFAULT_PROC_ROOT),
        help=f"Path to /proc root for watchdog inspection (default: {DEFAULT_PROC_ROOT}).",
    )
    parser.add_argument(
        "--diag-path",
        type=Path,
        default=Path(DEFAULT_DIAG_PATH),
        help=f"Path to /dev/diag character device (default: {DEFAULT_DIAG_PATH}).",
    )
    parser.add_argument(
        "--endpoint-host",
        default=DEFAULT_DECK_ENDPOINT_HOST,
        help=f"Loopback host for :8400 health probe (default: {DEFAULT_DECK_ENDPOINT_HOST}).",
    )
    parser.add_argument(
        "--endpoint-port",
        type=int,
        default=DEFAULT_DECK_ENDPOINT_PORT,
        help=f"TCP port for deck endpoint health probe (default: {DEFAULT_DECK_ENDPOINT_PORT}).",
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
        tracing_dirs=args.tracing_dirs,
        configfs_dir=args.configfs_dir,
        nf_tables_proc_path=args.nf_tables_proc,
        lib_modules_dir=args.lib_modules_dir,
        pil_status_path=args.pil_status,
        bcb_misc_path=args.bcb_misc,
        proc_root=args.proc_root,
        diag_path=args.diag_path,
        endpoint_host=args.endpoint_host,
        endpoint_port=args.endpoint_port,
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
