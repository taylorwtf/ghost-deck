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
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

try:
    from deck.lab.kernel_tier1 import (
        DEFAULT_HISTORY_PATH,
        DEFAULT_LOCK_PATH,
        DEFAULT_PROC_CONFIG_GZ,
        DEFAULT_PROC_MODULES,
        DEFAULT_PROC_VERSION,
        DEFAULT_PSTORE_DIR,
        DEFAULT_REPORT_PATH,
        ENV_OPT_IN,
        EXPECTED_KERNEL_RELEASE,
        LAB_MODULE_NAME,
        REASON_CONFIG_GZ_MISSING,
        REASON_OPT_IN_DISABLED,
        REASON_PROC_MODULES_MISSING,
        STATE_FAIL,
        STATE_PASS,
        STATE_STANDBY,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        has_symlink_component,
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
        DEFAULT_HISTORY_PATH,
        DEFAULT_LOCK_PATH,
        DEFAULT_PROC_CONFIG_GZ,
        DEFAULT_PROC_MODULES,
        DEFAULT_PROC_VERSION,
        DEFAULT_PSTORE_DIR,
        DEFAULT_REPORT_PATH,
        ENV_OPT_IN,
        EXPECTED_KERNEL_RELEASE,
        LAB_MODULE_NAME,
        REASON_CONFIG_GZ_MISSING,
        REASON_OPT_IN_DISABLED,
        REASON_PROC_MODULES_MISSING,
        STATE_FAIL,
        STATE_PASS,
        STATE_STANDBY,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        has_symlink_component,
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
    if has_symlink_component(manifest_path):
        err_msg = f"UNSAFE_SYMLINK:{p_str}"
        return (
            None,
            {
                "path": p_str,
                "kernel_release": None,
                "error": err_msg,
            },
            err_msg,
        )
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


def inspect_pstore(pstore_dir: Path) -> Dict[str, Any]:
    """Inspect ``/sys/fs/pstore`` for ramoops crash artifacts."""
    p_str = os.fspath(pstore_dir)
    if has_symlink_component(pstore_dir):
        return {
            "present": False,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "error": f"UNSAFE_SYMLINK:{p_str}",
        }
    try:
        st = os.lstat(p_str)
    except FileNotFoundError:
        return {
            "present": False,
            "path": p_str,
            "clean": True,
            "artifact_count": 0,
            "artifacts": [],
            "error": None,
        }
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return {
                "present": False,
                "path": p_str,
                "clean": True,
                "artifact_count": 0,
                "artifacts": [],
                "error": None,
            }
        return {
            "present": False,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "error": f"STAT_ERROR:{exc.errno}:{p_str}",
        }

    if stat.S_ISLNK(st.st_mode):
        return {
            "present": False,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "error": f"UNSAFE_SYMLINK:{p_str}",
        }
    if not stat.S_ISDIR(st.st_mode):
        return {
            "present": True,
            "path": p_str,
            "clean": False,
            "artifact_count": 0,
            "artifacts": [],
            "error": f"NOT_A_DIRECTORY:{p_str}",
        }

    artifacts: List[str] = []
    try:
        entries = sorted(os.listdir(p_str))
    except OSError as exc:
        return {
            "present": True,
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
        try:
            entry_st = os.lstat(full)
        except OSError as exc:
            return {
                "present": True,
                "path": p_str,
                "clean": False,
                "artifact_count": len(artifacts),
                "artifacts": artifacts,
                "error": f"STAT_ERROR:{exc.errno}:{full}",
            }
        if stat.S_ISLNK(entry_st.st_mode):
            return {
                "present": True,
                "path": p_str,
                "clean": False,
                "artifact_count": len(artifacts),
                "artifacts": artifacts,
                "error": f"UNSAFE_SYMLINK:{full}",
            }
        if not stat.S_ISREG(entry_st.st_mode):
            return {
                "present": True,
                "path": p_str,
                "clean": False,
                "artifact_count": len(artifacts),
                "artifacts": artifacts,
                "error": f"NOT_REGULAR_FILE:{full}",
            }
        artifacts.append(entry)

    return {
        "present": True,
        "path": p_str,
        "clean": len(artifacts) == 0,
        "artifact_count": len(artifacts),
        "artifacts": artifacts,
        "error": None,
    }


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> Optional[str]:
    p_str = os.fspath(path)
    if has_symlink_component(path):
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

        # Check for unsafe symlinks first (fail closed)
        for candidate in (
            config_gz_path,
            modules_path,
            version_path,
            pstore_dir,
            resolved_report,
            resolved_history,
        ):
            if has_symlink_component(candidate):
                failure = f"UNSAFE_SYMLINK:{candidate}"
                return {
                    "timestamp_utc": timestamp,
                    "module": LAB_MODULE_NAME,
                    "status": STATE_FAIL,
                    "reason": failure,
                    "lock": lock_res.to_dict(),
                    "unsafe_path": os.fspath(candidate),
                    "failures": [failure],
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
        pstore_result = inspect_pstore(pstore_dir)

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
            if not pstore_result["clean"]:
                pstore_err = pstore_result.get("error")
                if pstore_err:
                    failures.append(f"PSTORE_INSPECT_FAILED:{pstore_err}")
                else:
                    failures.append(
                        f"PSTORE_CRASH_ARTIFACTS:{pstore_result['artifact_count']}"
                    )
            status = STATE_FAIL
            reason = failures[0]
        elif kconfig_missing:
            status = STATE_STANDBY
            reason = REASON_CONFIG_GZ_MISSING
        elif modules_missing:
            status = STATE_STANDBY
            reason = REASON_PROC_MODULES_MISSING
        else:
            if not kconfig_result["ok"]:
                failures.append("KCONFIG_TIER1_VALIDATION_FAILED")
            if not version_result["present"] or not version_result["vermagic_match"]:
                failures.append("VERMAGIC_MISMATCH")
            if not pstore_result["clean"]:
                pstore_err = pstore_result.get("error")
                if pstore_err:
                    failures.append(f"PSTORE_INSPECT_FAILED:{pstore_err}")
                else:
                    failures.append(
                        f"PSTORE_CRASH_ARTIFACTS:{pstore_result['artifact_count']}"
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
                "pstore_clean": bool(pstore_result.get("clean")),
                "pstore_artifacts": list(pstore_result.get("artifacts", [])),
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
