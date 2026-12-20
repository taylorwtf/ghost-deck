#!/usr/bin/env python3
"""Opt-in Gate 3 kernel module lifecycle harness for TB-X704V Tier-1 `.ko` modules.

Verifies staged `.ko` SHA-256 checksums and ELF `.modinfo` `vermagic` parity
against the running `/proc/version` before any kernel entry, supports `--dry-run`,
executes `insmod` and `rmmod`, confirms `/proc/modules` state transitions and
`/sys/fs/pstore` cleanliness, and writes atomic JSON reports plus rotating JSONL
history under `/data/local/lab/kernel_tier1/`.

Guardrails:
- Explicit opt-in required: ``DECK_LAB_KERNEL_TIER1=1``.
- ZERO-MOCK: emits explicit ``STANDBY`` when opt-in is disabled, lock is
  contended, `/proc/modules` or `/proc/version` is absent, staged `.ko` files
  are absent, or `insmod`/`rmmod` binaries are unavailable.
- OFFLINE-FIRST: Python 3 stdlib only, zero network calls.
- FAIL-CLOSED: refuses symlinks and aborts before `insmod` on any checksum or
  `vermagic` mismatch.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

try:
    from deck.lab.kernel_tier1 import (
        DEFAULT_MODULE_LIFECYCLE_HISTORY_PATH,
        DEFAULT_MODULE_LIFECYCLE_LOCK_PATH,
        DEFAULT_MODULE_LIFECYCLE_REPORT_PATH,
        DEFAULT_PROC_MODULES,
        DEFAULT_PROC_VERSION,
        DEFAULT_PSTORE_DIR,
        ENV_OPT_IN,
        EXPECTED_KERNEL_RELEASE,
        LAB_MODULE_NAME,
        REASON_OPT_IN_DISABLED,
        REASON_PROC_MODULES_MISSING,
        REASON_PROC_VERSION_MISSING,
        REASON_STAGED_MODULES_MISSING,
        REASON_TOOL_MISSING,
        REASON_UNSAFE_SYMLINK,
        STATE_DRY_RUN_PASS,
        STATE_FAIL,
        STATE_PASS,
        STATE_STANDBY,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        is_opt_in_enabled,
    )
    from deck.lab.kernel_tier1.audit_probe import (
        inspect_proc_modules,
        inspect_proc_version,
        inspect_pstore,
    )
    from deck.lab.kernel_tier1.modinfo import (
        inspect_ko_file,
        read_file_no_symlink,
    )
    from deck.lab.runtime import (
        LabInstanceLock,
        RotatingJsonlWriter,
        lab_runtime_path,
        write_json_atomic,
    )
except ImportError:  # pragma: no cover - direct execution fallback
    _repo_root = str(Path(__file__).resolve().parents[3])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from deck.lab.kernel_tier1 import (
        DEFAULT_MODULE_LIFECYCLE_HISTORY_PATH,
        DEFAULT_MODULE_LIFECYCLE_LOCK_PATH,
        DEFAULT_MODULE_LIFECYCLE_REPORT_PATH,
        DEFAULT_PROC_MODULES,
        DEFAULT_PROC_VERSION,
        DEFAULT_PSTORE_DIR,
        ENV_OPT_IN,
        EXPECTED_KERNEL_RELEASE,
        LAB_MODULE_NAME,
        REASON_OPT_IN_DISABLED,
        REASON_PROC_MODULES_MISSING,
        REASON_PROC_VERSION_MISSING,
        REASON_STAGED_MODULES_MISSING,
        REASON_TOOL_MISSING,
        REASON_UNSAFE_SYMLINK,
        STATE_DRY_RUN_PASS,
        STATE_FAIL,
        STATE_PASS,
        STATE_STANDBY,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        is_opt_in_enabled,
    )
    from deck.lab.kernel_tier1.audit_probe import (
        inspect_proc_modules,
        inspect_proc_version,
        inspect_pstore,
    )
    from deck.lab.kernel_tier1.modinfo import (
        inspect_ko_file,
        read_file_no_symlink,
    )
    from deck.lab.runtime import (
        LabInstanceLock,
        RotatingJsonlWriter,
        lab_runtime_path,
        write_json_atomic,
    )


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_tool(tool: str) -> Optional[str]:
    if not tool:
        return None
    if os.path.sep in tool:
        if os.path.islink(tool):
            return None
        if os.path.isfile(tool) and os.access(tool, os.X_OK):
            return tool
        return None
    return shutil.which(tool)


def _normalize_module_name(name: str) -> str:
    return name.strip().replace("-", "_")


def load_expected_sha256(
    ko_path: Path,
    *,
    expected_sha256: Optional[str] = None,
    manifest_path: Optional[Path] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Resolve expected SHA-256 for ``ko_path`` from direct arg or manifest file.

    Supports both ``build_manifest.json`` (``ko_modules`` array) and
    ``sha256sum``-formatted ``modules.sha256`` files.
    """
    if expected_sha256 is not None:
        cleaned = expected_sha256.strip().lower()
        if len(cleaned) != 64 or any(c not in "0123456789abcdef" for c in cleaned):
            return None, "INVALID_EXPECTED_SHA256"
        return cleaned, None

    if manifest_path is None:
        return None, "CHECKSUM_SOURCE_MISSING"

    raw, err = read_file_no_symlink(manifest_path)
    if err is not None or raw is None:
        return None, err

    text = raw.decode("utf-8", errors="replace").strip()
    ko_basename = ko_path.name
    ko_abs = os.path.abspath(os.fspath(ko_path))

    # Try JSON build_manifest.json first
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError as exc:
            return None, f"MANIFEST_JSON_ERROR:{exc}"
        stage_dir = data.get("modules_stage_dir")
        for entry in data.get("ko_modules", []):
            rel = str(entry.get("rel_path", ""))
            sha = entry.get("sha256")
            if not sha:
                continue
            if stage_dir and os.path.abspath(os.path.join(stage_dir, rel)) == ko_abs:
                return str(sha).strip().lower(), None
            if os.path.basename(rel) == ko_basename:
                return str(sha).strip().lower(), None
        return None, f"CHECKSUM_ENTRY_MISSING:{ko_basename}"

    # Otherwise parse sha256sum format: "<64-hex>  <path>"
    manifest_dir = os.path.dirname(os.path.abspath(os.fspath(manifest_path)))
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, entry_path = parts[0].strip().lower(), parts[1].strip()
        if entry_path.startswith("*"):
            entry_path = entry_path[1:]
        candidate_abs = os.path.abspath(os.path.join(manifest_dir, entry_path))
        if candidate_abs == ko_abs or os.path.basename(entry_path) == ko_basename:
            return digest, None

    return None, f"CHECKSUM_ENTRY_MISSING:{ko_basename}"


def _module_is_loaded(modules_report: Mapping[str, Any], mod_name: str) -> bool:
    target = _normalize_module_name(mod_name)
    for entry in modules_report.get("loaded_modules", []):
        if _normalize_module_name(str(entry.get("name", ""))) == target:
            return True
    return False


def _run_module_cmd(
    binary: str,
    args: List[str],
    *,
    timeout_s: float = 30.0,
) -> Dict[str, Any]:
    cmd = [binary] + args
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return {
            "executed": True,
            "cmd": cmd,
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
            "error": None if proc.returncode == 0 else f"EXIT_{proc.returncode}",
        }
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "executed": False,
            "cmd": cmd,
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "error": str(exc),
        }


def run_module_lifecycle(
    *,
    ko_path: Path,
    env: Optional[Mapping[str, str]] = None,
    manifest_path: Optional[Path] = None,
    expected_sha256: Optional[str] = None,
    expected_vermagic: Optional[str] = None,
    module_name: Optional[str] = None,
    dry_run: bool = False,
    modules_path: Path = Path(DEFAULT_PROC_MODULES),
    version_path: Path = Path(DEFAULT_PROC_VERSION),
    pstore_dir: Path = Path(DEFAULT_PSTORE_DIR),
    insmod_bin: str = "insmod",
    rmmod_bin: str = "rmmod",
    lock_path: Optional[Path] = None,
    report_path: Optional[Path] = None,
    history_path: Optional[Path] = None,
    max_history_bytes: int = 2 * 1024 * 1024,
) -> Dict[str, Any]:
    """Execute one opt-in Gate 3 module verification & load/unload lifecycle pass."""
    timestamp = _utc_now_iso()
    source_env = os.environ if env is None else env

    if not is_opt_in_enabled(source_env):
        return {
            "timestamp_utc": timestamp,
            "module": LAB_MODULE_NAME,
            "harness": "module_lifecycle",
            "status": STATE_STANDBY,
            "reason": REASON_OPT_IN_DISABLED,
            "opt_in_env": ENV_OPT_IN,
            "dry_run": bool(dry_run),
            "failures": [],
            "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
        }

    resolved_lock = (
        lock_path
        if lock_path is not None
        else lab_runtime_path(
            LAB_MODULE_NAME, "module_lifecycle.lock", env=source_env
        )
    )
    resolved_report = (
        report_path
        if report_path is not None
        else lab_runtime_path(
            LAB_MODULE_NAME, "latest_module_lifecycle.json", env=source_env
        )
    )
    resolved_history = (
        history_path
        if history_path is not None
        else lab_runtime_path(
            LAB_MODULE_NAME, "module_lifecycle_history.jsonl", env=source_env
        )
    )

    lock = LabInstanceLock(resolved_lock)
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        return {
            "timestamp_utc": timestamp,
            "module": LAB_MODULE_NAME,
            "harness": "module_lifecycle",
            "status": STATE_STANDBY,
            "reason": lock_res.reason,
            "lock": lock_res.to_dict(),
            "dry_run": bool(dry_run),
            "failures": [],
            "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
        }

    try:
        # Fail closed on any symlinked input or output path
        symlink_candidates: List[Path] = [
            ko_path,
            modules_path,
            version_path,
            pstore_dir,
            resolved_report,
        ]
        if manifest_path is not None:
            symlink_candidates.append(manifest_path)

        for candidate in symlink_candidates:
            if os.path.islink(os.fspath(candidate)):
                return {
                    "timestamp_utc": timestamp,
                    "module": LAB_MODULE_NAME,
                    "harness": "module_lifecycle",
                    "status": STATE_STANDBY,
                    "reason": REASON_UNSAFE_SYMLINK,
                    "unsafe_path": os.fspath(candidate),
                    "dry_run": bool(dry_run),
                    "failures": [f"UNSAFE_SYMLINK:{candidate}"],
                    "unverified_hardware_assumptions": list(
                        UNVERIFIED_HARDWARE_ASSUMPTIONS
                    ),
                }

        def _persist(report: Dict[str, Any]) -> Dict[str, Any]:
            try:
                write_json_atomic(resolved_report, report)
            except OSError as exc:
                report["report_write_error"] = f"WRITE_ERROR:{exc.errno}:{resolved_report}"
            writer = RotatingJsonlWriter(
                resolved_history,
                max_total_bytes=max_history_bytes,
                backup_count=2,
            )
            writer.append(
                {
                    "timestamp_utc": timestamp,
                    "status": report["status"],
                    "reason": report["reason"],
                    "dry_run": bool(dry_run),
                    "ko_path": os.fspath(ko_path),
                    "module_name": report.get("target_module_name"),
                    "checksum_match": report.get("checksum", {}).get("match"),
                    "vermagic_match": report.get("modinfo", {}).get("vermagic_match"),
                    "insmod_rc": (report.get("insmod") or {}).get("returncode"),
                    "rmmod_rc": (report.get("rmmod") or {}).get("returncode"),
                    "pstore_new_artifacts": report.get("pstore", {}).get(
                        "new_artifacts", []
                    ),
                    "failures": report.get("failures", []),
                }
            )
            return report

        # ZERO-MOCK STANDBY checks for missing staged module / kernel procfs / tools
        if not ko_path.is_file():
            return _persist(
                {
                    "timestamp_utc": timestamp,
                    "module": LAB_MODULE_NAME,
                    "harness": "module_lifecycle",
                    "status": STATE_STANDBY,
                    "reason": REASON_STAGED_MODULES_MISSING,
                    "ko_path": os.fspath(ko_path),
                    "dry_run": bool(dry_run),
                    "lock": lock_res.to_dict(),
                    "failures": [],
                    "unverified_hardware_assumptions": list(
                        UNVERIFIED_HARDWARE_ASSUMPTIONS
                    ),
                }
            )

        modules_before = inspect_proc_modules(modules_path)
        if not modules_before["present"]:
            return _persist(
                {
                    "timestamp_utc": timestamp,
                    "module": LAB_MODULE_NAME,
                    "harness": "module_lifecycle",
                    "status": STATE_STANDBY,
                    "reason": REASON_PROC_MODULES_MISSING,
                    "ko_path": os.fspath(ko_path),
                    "dry_run": bool(dry_run),
                    "lock": lock_res.to_dict(),
                    "modules_before": modules_before,
                    "failures": [],
                    "unverified_hardware_assumptions": list(
                        UNVERIFIED_HARDWARE_ASSUMPTIONS
                    ),
                }
            )

        version_info = inspect_proc_version(
            version_path,
            expected_vermagic=expected_vermagic or EXPECTED_KERNEL_RELEASE,
        )
        if not version_info["present"] or not version_info["detected_release"]:
            return _persist(
                {
                    "timestamp_utc": timestamp,
                    "module": LAB_MODULE_NAME,
                    "harness": "module_lifecycle",
                    "status": STATE_STANDBY,
                    "reason": REASON_PROC_VERSION_MISSING,
                    "ko_path": os.fspath(ko_path),
                    "dry_run": bool(dry_run),
                    "lock": lock_res.to_dict(),
                    "version": version_info,
                    "failures": [],
                    "unverified_hardware_assumptions": list(
                        UNVERIFIED_HARDWARE_ASSUMPTIONS
                    ),
                }
            )

        resolved_insmod = _resolve_tool(insmod_bin)
        resolved_rmmod = _resolve_tool(rmmod_bin)
        if not dry_run and (resolved_insmod is None or resolved_rmmod is None):
            missing_tools = []
            if resolved_insmod is None:
                missing_tools.append(insmod_bin)
            if resolved_rmmod is None:
                missing_tools.append(rmmod_bin)
            return _persist(
                {
                    "timestamp_utc": timestamp,
                    "module": LAB_MODULE_NAME,
                    "harness": "module_lifecycle",
                    "status": STATE_STANDBY,
                    "reason": REASON_TOOL_MISSING,
                    "missing_tools": missing_tools,
                    "ko_path": os.fspath(ko_path),
                    "dry_run": bool(dry_run),
                    "lock": lock_res.to_dict(),
                    "failures": [],
                    "unverified_hardware_assumptions": list(
                        UNVERIFIED_HARDWARE_ASSUMPTIONS
                    ),
                }
            )

        # Target vermagic must match the running kernel release from /proc/version
        running_release = str(version_info["detected_release"])
        target_vermagic = expected_vermagic or running_release

        modinfo_res = inspect_ko_file(ko_path, expected_vermagic=target_vermagic)
        resolved_mod_name = _normalize_module_name(
            module_name or modinfo_res.get("module_name") or ko_path.stem
        )

        # Verify SHA-256 checksum BEFORE any kernel entry
        exp_sha, sha_err = load_expected_sha256(
            ko_path,
            expected_sha256=expected_sha256,
            manifest_path=manifest_path,
        )
        actual_sha = modinfo_res.get("sha256")
        checksum_match = bool(
            sha_err is None
            and exp_sha is not None
            and actual_sha is not None
            and actual_sha.lower() == exp_sha.lower()
        )
        checksum_info = {
            "expected_sha256": exp_sha,
            "actual_sha256": actual_sha,
            "match": checksum_match,
            "manifest_path": os.fspath(manifest_path) if manifest_path else None,
            "error": sha_err
            if sha_err is not None
            else (None if checksum_match else "CHECKSUM_MISMATCH"),
        }

        # Verify vermagic against BOTH running /proc/version and target_vermagic
        vermagic_matches_running = bool(
            modinfo_res.get("vermagic_release") == running_release
        )
        vermagic_ok = bool(modinfo_res.get("vermagic_match")) and vermagic_matches_running

        pstore_before = inspect_pstore(pstore_dir)
        failures: List[str] = []

        if not checksum_match:
            failures.append(checksum_info["error"] or "CHECKSUM_MISMATCH")
        if not vermagic_ok:
            failures.append(modinfo_res.get("error") or "VERMAGIC_MISMATCH")
        if not pstore_before["clean"]:
            failures.append(
                f"PSTORE_BASELINE_DIRTY:{pstore_before['artifact_count']}"
            )

        # Abort BEFORE insmod on any pre-flight failure
        if failures:
            return _persist(
                {
                    "timestamp_utc": timestamp,
                    "module": LAB_MODULE_NAME,
                    "harness": "module_lifecycle",
                    "status": STATE_FAIL,
                    "reason": failures[0],
                    "dry_run": bool(dry_run),
                    "ko_path": os.fspath(ko_path),
                    "target_module_name": resolved_mod_name,
                    "lock": lock_res.to_dict(),
                    "version": version_info,
                    "checksum": checksum_info,
                    "modinfo": modinfo_res,
                    "modules_before": modules_before,
                    "insmod": None,
                    "rmmod": None,
                    "pstore": {
                        "before": pstore_before,
                        "after": pstore_before,
                        "new_artifacts": [],
                        "clean": pstore_before["clean"],
                    },
                    "failures": failures,
                    "unverified_hardware_assumptions": list(
                        UNVERIFIED_HARDWARE_ASSUMPTIONS
                    ),
                }
            )

        if dry_run:
            return _persist(
                {
                    "timestamp_utc": timestamp,
                    "module": LAB_MODULE_NAME,
                    "harness": "module_lifecycle",
                    "status": STATE_DRY_RUN_PASS,
                    "reason": "DRY_RUN_VERIFIED",
                    "dry_run": True,
                    "ko_path": os.fspath(ko_path),
                    "target_module_name": resolved_mod_name,
                    "lock": lock_res.to_dict(),
                    "version": version_info,
                    "checksum": checksum_info,
                    "modinfo": modinfo_res,
                    "modules_before": modules_before,
                    "tools": {
                        "insmod": resolved_insmod,
                        "rmmod": resolved_rmmod,
                    },
                    "insmod": None,
                    "rmmod": None,
                    "pstore": {
                        "before": pstore_before,
                        "after": pstore_before,
                        "new_artifacts": [],
                        "clean": pstore_before["clean"],
                    },
                    "failures": [],
                    "unverified_hardware_assumptions": list(
                        UNVERIFIED_HARDWARE_ASSUMPTIONS
                    ),
                }
            )

        # Live Gate 3 execution: insmod -> verify /proc/modules -> rmmod -> verify /proc/modules + pstore
        already_loaded = _module_is_loaded(modules_before, resolved_mod_name)
        if already_loaded:
            failures.append(f"MODULE_ALREADY_LOADED:{resolved_mod_name}")
            return _persist(
                {
                    "timestamp_utc": timestamp,
                    "module": LAB_MODULE_NAME,
                    "harness": "module_lifecycle",
                    "status": STATE_FAIL,
                    "reason": failures[0],
                    "dry_run": False,
                    "ko_path": os.fspath(ko_path),
                    "target_module_name": resolved_mod_name,
                    "lock": lock_res.to_dict(),
                    "version": version_info,
                    "checksum": checksum_info,
                    "modinfo": modinfo_res,
                    "modules_before": modules_before,
                    "insmod": None,
                    "rmmod": None,
                    "pstore": {
                        "before": pstore_before,
                        "after": pstore_before,
                        "new_artifacts": [],
                        "clean": pstore_before["clean"],
                    },
                    "failures": failures,
                    "unverified_hardware_assumptions": list(
                        UNVERIFIED_HARDWARE_ASSUMPTIONS
                    ),
                }
            )

        assert resolved_insmod is not None and resolved_rmmod is not None
        insmod_res = _run_module_cmd(resolved_insmod, [os.fspath(ko_path)])
        modules_after_insmod = inspect_proc_modules(modules_path)
        loaded_after_insmod = _module_is_loaded(modules_after_insmod, resolved_mod_name)

        rmmod_res: Optional[Dict[str, Any]] = None
        modules_after_rmmod: Optional[Dict[str, Any]] = None
        unloaded_after_rmmod = False

        if insmod_res["returncode"] != 0:
            failures.append(f"INSMOD_FAILED:{insmod_res['error']}")
        elif not loaded_after_insmod:
            failures.append(f"MODULE_NOT_LOADED_AFTER_INSMOD:{resolved_mod_name}")
        else:
            rmmod_res = _run_module_cmd(resolved_rmmod, [resolved_mod_name])
            modules_after_rmmod = inspect_proc_modules(modules_path)
            unloaded_after_rmmod = not _module_is_loaded(
                modules_after_rmmod, resolved_mod_name
            )
            if rmmod_res["returncode"] != 0:
                failures.append(f"RMMOD_FAILED:{rmmod_res['error']}")
            elif not unloaded_after_rmmod:
                failures.append(f"MODULE_STILL_LOADED_AFTER_RMMOD:{resolved_mod_name}")

        pstore_after = inspect_pstore(pstore_dir)
        before_set = set(pstore_before.get("artifacts", []))
        after_set = set(pstore_after.get("artifacts", []))
        new_pstore = sorted(after_set - before_set)
        if new_pstore:
            failures.append(f"PSTORE_NEW_CRASH_ARTIFACTS:{len(new_pstore)}")

        status = STATE_PASS if not failures else STATE_FAIL
        reason = "OK" if not failures else failures[0]

        return _persist(
            {
                "timestamp_utc": timestamp,
                "module": LAB_MODULE_NAME,
                "harness": "module_lifecycle",
                "status": status,
                "reason": reason,
                "dry_run": False,
                "ko_path": os.fspath(ko_path),
                "target_module_name": resolved_mod_name,
                "lock": lock_res.to_dict(),
                "version": version_info,
                "checksum": checksum_info,
                "modinfo": modinfo_res,
                "modules_before": modules_before,
                "modules_after_insmod": modules_after_insmod,
                "modules_after_rmmod": modules_after_rmmod,
                "transitions": {
                    "loaded_after_insmod": loaded_after_insmod,
                    "unloaded_after_rmmod": unloaded_after_rmmod,
                },
                "insmod": insmod_res,
                "rmmod": rmmod_res,
                "pstore": {
                    "before": pstore_before,
                    "after": pstore_after,
                    "new_artifacts": new_pstore,
                    "clean": len(new_pstore) == 0 and bool(pstore_after.get("clean")),
                },
                "failures": failures,
                "unverified_hardware_assumptions": list(
                    UNVERIFIED_HARDWARE_ASSUMPTIONS
                ),
            }
        )
    finally:
        lock.release()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Opt-in TB-X704V Gate 3 kernel module verification and insmod/rmmod "
            f"lifecycle harness. Requires {ENV_OPT_IN}=1."
        )
    )
    parser.add_argument(
        "--ko",
        type=Path,
        required=True,
        help="Path to staged .ko kernel module file.",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help="Path to build_manifest.json or modules.sha256 for SHA-256 verification.",
    )
    parser.add_argument(
        "--expected-sha256",
        default=None,
        help="Direct expected 64-hex SHA-256 digest for --ko (alternative to --manifest).",
    )
    parser.add_argument(
        "--expected-vermagic",
        default=None,
        help=f"Override expected vermagic release (default: detected /proc/version or {EXPECTED_KERNEL_RELEASE}).",
    )
    parser.add_argument(
        "--module-name",
        default=None,
        help="Override kernel module name for /proc/modules and rmmod (default: from .modinfo or filename).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify checksum, vermagic, /proc/modules, and pstore without invoking insmod/rmmod.",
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
        "--insmod-bin",
        default="insmod",
        help="Path or name of insmod binary (default: insmod).",
    )
    parser.add_argument(
        "--rmmod-bin",
        default="rmmod",
        help="Path or name of rmmod binary (default: rmmod).",
    )
    parser.add_argument(
        "--lock-file",
        type=Path,
        default=None,
        help=f"Override lock file path (default: {DEFAULT_MODULE_LIFECYCLE_LOCK_PATH}).",
    )
    parser.add_argument(
        "--report-path",
        type=Path,
        default=None,
        help=f"Override latest JSON report path (default: {DEFAULT_MODULE_LIFECYCLE_REPORT_PATH}).",
    )
    parser.add_argument(
        "--history-path",
        type=Path,
        default=None,
        help=f"Override rotating JSONL history path (default: {DEFAULT_MODULE_LIFECYCLE_HISTORY_PATH}).",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="Emit compact single-line JSON output.",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    args = build_arg_parser().parse_args(argv)
    report = run_module_lifecycle(
        ko_path=args.ko,
        manifest_path=args.manifest,
        expected_sha256=args.expected_sha256,
        expected_vermagic=args.expected_vermagic,
        module_name=args.module_name,
        dry_run=args.dry_run,
        modules_path=args.modules,
        version_path=args.version,
        pstore_dir=args.pstore_dir,
        insmod_bin=args.insmod_bin,
        rmmod_bin=args.rmmod_bin,
        lock_path=args.lock_file,
        report_path=args.report_path,
        history_path=args.history_path,
    )
    if args.compact:
        print(json.dumps(report, separators=(",", ":"), sort_keys=True))
    else:
        print(json.dumps(report, indent=2, sort_keys=True))

    if report["status"] in (STATE_PASS, STATE_DRY_RUN_PASS, STATE_STANDBY):
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
