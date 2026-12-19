#!/usr/bin/env python3
"""Two-stage isolated USB gadget probe with deadman-switch rollback.

Stage 1 (always strictly read-only, zero sysfs writes):
- Inventories ``/sys/class/android_usb/android0/`` attributes and ``f_*``
  function directories.
- Reads ``getprop sys.usb.config`` and ``sys.usb.state`` when available.
- Checks ``rndis0`` link and ``10.77.77.2`` status.
- Scans ``/proc`` for active ``/dev/diag`` holders (e.g., ``lte_watch.py``).
- Writes an atomic JSON report to ``/data/adb/edge-core/usb_gadget_lab_report.json``.

Stage 2 (opt-in only):
- Gated behind ``DECK_LAB_USB_GADGET_PROBE=1``, an explicit ``--profile`` from
  ``ALLOWED_PROFILES``, active ``diag``/``/dev/diag`` guard, and a non-blocking
  exclusive ``flock`` opened with ``O_NOFOLLOW``.
- Snapshots baseline ``functions``, ``idVendor``, ``idProduct``, ``enable``, and
  ``sys.usb.config`` before any write.
- Arms an independent deadman-switch rollback timer (default 30s, max 120s).
- Monitors ``state`` and ``rndis0`` health during the bounded probe window.
- Restores baseline automatically on timeout, ``SIGTERM``, ``SIGINT``, or error,
  and cleans up the lockfile with zero orphaned lockfiles.
"""

from __future__ import annotations

import argparse
import dataclasses
import errno
import fcntl
import json
import os
import signal
import sys
import threading
import time
from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import (
    ALLOWED_PROFILES,
    ALLOWED_PROFILES_SET,
    DEFAULT_DIAG_PATH,
    DEFAULT_DURATION_SECONDS,
    DEFAULT_LOCKFILE,
    DEFAULT_NET_SYSFS_ROOT,
    DEFAULT_POLL_INTERVAL,
    DEFAULT_REPORT_PATH,
    DEFAULT_SYSFS_ROOT,
    ENV_OPT_IN,
    GRADUATION_CRITERIA,
    MAX_DURATION_SECONDS,
    MAX_MONITOR_SAMPLES,
    STANDBY_DIAG_ACTIVE,
    STANDBY_LOCK_CONTENDED,
    STANDBY_OPT_IN_REQUIRED,
    STANDBY_PERMISSION_DENIED,
    STANDBY_SYSFS_ABSENT,
    STANDBY_UNSAFE_PROFILE,
    UNVERIFIED_HARDWARE_ASSUMPTIONS,
)
from .inventory import (
    CommandRunner,
    inspect_rndis_status,
    read_sysfs_attr,
    run_stage1_inventory,
)
from .rollback import (
    DeadmanSwitch,
    apply_gadget_profile,
    capture_baseline,
    clamp_duration,
    is_permission_error,
)


@dataclasses.dataclass
class ProbeConfig:
    sysfs_root: str = DEFAULT_SYSFS_ROOT
    net_sysfs_root: str = DEFAULT_NET_SYSFS_ROOT
    lockfile: str = DEFAULT_LOCKFILE
    report_path: Optional[str] = DEFAULT_REPORT_PATH
    proc_root: str = "/proc"
    diag_path: str = DEFAULT_DIAG_PATH
    profile: Optional[str] = None
    duration: float = DEFAULT_DURATION_SECONDS
    poll_interval: float = DEFAULT_POLL_INTERVAL


def _utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def is_opt_in_enabled(env: Optional[Dict[str, str]] = None) -> bool:
    """Return True only when ``DECK_LAB_USB_GADGET_PROBE`` is explicitly ``"1"``."""
    source = os.environ if env is None else env
    return source.get(ENV_OPT_IN, "").strip() == "1"


def validate_profile(
    profile: str,
    exposed_functions: Sequence[str],
) -> Tuple[bool, str, List[str]]:
    """Validate a Stage 2 profile against safety rules and Stage 1 inventory.

    Returns ``(is_valid, reason, normalized_functions)``.
    """
    normalized = ",".join(part.strip() for part in profile.split(",") if part.strip())
    funcs = [f for f in normalized.split(",") if f]

    if not funcs:
        return False, "empty profile", []
    if len(set(funcs)) != len(funcs):
        return False, f"duplicate functions in profile: {normalized}", funcs
    if "diag" in funcs:
        return False, "diag function is forbidden in Stage 2 composite profiles", funcs
    if "adb" not in funcs:
        return False, "profile omits mandatory adb control-plane function", funcs
    if normalized not in ALLOWED_PROFILES_SET:
        return False, f"profile '{normalized}' is not in strict allowlist", funcs

    exposed_set: Set[str] = set(exposed_functions)
    missing: List[str] = []
    for fn in funcs:
        if fn == "adb":
            # On Android 3.18 kernels, adb may be backed by f_adb or f_ffs.
            if "adb" not in exposed_set and "ffs" not in exposed_set:
                missing.append("adb")
        elif fn not in exposed_set:
            missing.append(fn)

    if missing:
        return (
            False,
            f"profile references function(s) absent from Stage 1 inventory: {','.join(missing)}",
            funcs,
        )

    return True, "ok", funcs


def acquire_exclusive_lock(lockfile_path: str) -> Optional[int]:
    """Acquire a non-blocking exclusive ``flock`` on ``lockfile_path``.

    Refuses symlinks via ``os.path.islink`` and ``os.O_NOFOLLOW``.
    Returns the open file descriptor on success, or ``None`` if contended or unsafe.
    """
    parent = os.path.dirname(os.path.abspath(lockfile_path))
    if parent:
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError:
            return None
    if os.path.islink(lockfile_path):
        return None

    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        fd = os.open(lockfile_path, flags, 0o600)
    except OSError:
        return None

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        try:
            os.close(fd)
        except OSError:
            pass
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            return None
        return None

    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    except OSError:
        pass
    return fd


def release_exclusive_lock(fd: Optional[int], lockfile_path: Optional[str] = None) -> None:
    """Release ``flock``, unlink the owned lockfile (inode-verified), and close ``fd``."""
    if fd is None:
        return
    if lockfile_path:
        try:
            fd_stat = os.fstat(fd)
            path_stat = os.lstat(lockfile_path)
            if fd_stat.st_ino == path_stat.st_ino and fd_stat.st_dev == path_stat.st_dev:
                os.unlink(lockfile_path)
        except OSError:
            pass
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def write_report(report: Dict[str, object], report_path: Optional[str]) -> bool:
    """Atomically persist the JSON report via temp file + ``fsync`` + ``os.replace``."""
    if not report_path:
        return False
    try:
        parent = os.path.dirname(os.path.abspath(report_path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp_path = f"{report_path}.tmp.{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, report_path)
        return True
    except OSError:
        return False


def _build_report(
    status: str,
    stage2_status: str,
    stage1_inventory: Dict[str, object],
    config: ProbeConfig,
    reason: Optional[str] = None,
    stage2_details: Optional[Dict[str, object]] = None,
) -> Dict[str, object]:
    return {
        "timestamp": _utc_iso(),
        "status": status,
        "reason": reason,
        "stage1_status": "COMPLETED",
        "stage2_status": stage2_status,
        "stage1_writes": 0,
        "synthetic_values": 0,
        "opt_in_env": ENV_OPT_IN,
        "sysfs_root": config.sysfs_root,
        "lockfile": config.lockfile,
        "allowed_profiles": list(ALLOWED_PROFILES),
        "stage1": stage1_inventory,
        "stage2": stage2_details or {},
        "unverified_hardware_assumptions": list(UNVERIFIED_HARDWARE_ASSUMPTIONS),
        "graduation_criteria": GRADUATION_CRITERIA,
    }


class UsbGadgetProbe:
    """Orchestrates Stage 1 read-only inventory and Stage 2 deadman-switch probing."""

    def __init__(
        self,
        config: ProbeConfig,
        env: Optional[Dict[str, str]] = None,
        runner: Optional[CommandRunner] = None,
    ) -> None:
        self.config = config
        self.env = os.environ if env is None else env
        self.runner = runner
        self._lock_fd: Optional[int] = None
        self._deadman: Optional[DeadmanSwitch] = None

    def _handle_signal(self, signum: int, _frame: object = None) -> None:
        sig_name = "SIGTERM" if signum == signal.SIGTERM else "SIGINT"
        if self._deadman is not None:
            self._deadman.request_stop(sig_name)

    def _finish_standby(
        self,
        status: str,
        stage1: Dict[str, object],
        reason: str,
    ) -> Tuple[int, Dict[str, object]]:
        report = _build_report(
            status=status,
            stage2_status=status,
            stage1_inventory=stage1,
            config=self.config,
            reason=reason,
        )
        write_report(report, self.config.report_path)
        return 0, report

    def run(self) -> Tuple[int, Dict[str, object]]:
        """Run Stage 1 (always) and Stage 2 (if opted in and all gates pass)."""
        # Stage 1: strictly read-only inventory (ZERO sysfs writes).
        stage1 = run_stage1_inventory(
            sysfs_root=self.config.sysfs_root,
            proc_root=self.config.proc_root,
            diag_path=self.config.diag_path,
            net_sysfs_root=self.config.net_sysfs_root,
            runner=self.runner,
        )
        sysfs_info = stage1["sysfs"]

        # Gate 1: sysfs presence.
        if not sysfs_info["sysfs_present"]:
            return self._finish_standby(
                STANDBY_SYSFS_ABSENT,
                stage1,
                f"android_usb sysfs path absent: {self.config.sysfs_root}",
            )

        # Gate 2: opt-in env + explicit --profile.
        if not is_opt_in_enabled(self.env) or not self.config.profile:
            reason = (
                f"set {ENV_OPT_IN}=1 and pass --profile <allowlisted> to enable Stage 2"
                if not is_opt_in_enabled(self.env)
                else "explicit --profile argument required for Stage 2"
            )
            return self._finish_standby(STANDBY_OPT_IN_REQUIRED, stage1, reason)

        # Gate 3: strict profile allowlist & Stage 1 inventory presence.
        valid, val_reason, normalized_funcs = validate_profile(
            self.config.profile,
            sysfs_info["exposed_functions"],
        )
        if not valid:
            return self._finish_standby(STANDBY_UNSAFE_PROFILE, stage1, val_reason)
        normalized_profile = ",".join(normalized_funcs)

        # Gate 4: active DIAG / lte_watch.py guard.
        if stage1["diag_active"]:
            reasons = "; ".join(stage1["diag_active_reasons"]) or "diag active"
            return self._finish_standby(STANDBY_DIAG_ACTIVE, stage1, reasons)

        # Validate duration before acquiring lock or writing sysfs.
        effective_duration, duration_capped = clamp_duration(self.config.duration)

        # Gate 5: non-blocking exclusive flock with O_NOFOLLOW.
        self._lock_fd = acquire_exclusive_lock(self.config.lockfile)
        if self._lock_fd is None:
            return self._finish_standby(
                STANDBY_LOCK_CONTENDED,
                stage1,
                f"lockfile contended or unsafe: {self.config.lockfile}",
            )

        prev_sigterm = None
        prev_sigint = None
        installed_signals = False
        writes_performed = 0
        applied = False
        samples: List[Dict[str, object]] = []
        configured_observed = False
        rndis_healthy_observed = False
        stage2_error: Optional[str] = None
        permission_denied = False

        baseline = capture_baseline(
            self.config.sysfs_root,
            sys_usb_config=stage1["props"].get("sys.usb.config"),
        )
        deadman = DeadmanSwitch(
            sysfs_root=self.config.sysfs_root,
            baseline=baseline,
            duration_seconds=effective_duration,
        )
        self._deadman = deadman

        try:
            if threading.current_thread() is threading.main_thread():
                prev_sigterm = signal.signal(signal.SIGTERM, self._handle_signal)
                prev_sigint = signal.signal(signal.SIGINT, self._handle_signal)
                installed_signals = True

            # Arm independent deadman-switch timer BEFORE writing sysfs.
            deadman.arm()

            try:
                applied, writes_performed, apply_err = apply_gadget_profile(
                    self.config.sysfs_root,
                    normalized_profile,
                )
                if apply_err:
                    stage2_error = apply_err
            except OSError as exc:
                if is_permission_error(exc):
                    permission_denied = True
                    stage2_error = f"permission denied writing sysfs: {exc}"
                else:
                    stage2_error = f"{exc.__class__.__name__}: {exc}"

            if applied:
                poll_interval = max(0.01, float(self.config.poll_interval))
                deadline = time.monotonic() + effective_duration
                while not deadman.stop_event.is_set():
                    state_val, _ = read_sysfs_attr(os.path.join(self.config.sysfs_root, "state"))
                    funcs_val, _ = read_sysfs_attr(os.path.join(self.config.sysfs_root, "functions"))
                    enable_val, _ = read_sysfs_attr(os.path.join(self.config.sysfs_root, "enable"))
                    rndis_val = inspect_rndis_status(
                        runner=self.runner,
                        net_sysfs_root=self.config.net_sysfs_root,
                    )

                    if state_val == "CONFIGURED":
                        configured_observed = True
                    if rndis_val["present"] and rndis_val["up"] and rndis_val["has_expected_ip"]:
                        rndis_healthy_observed = True

                    if len(samples) < MAX_MONITOR_SAMPLES:
                        samples.append(
                            {
                                "timestamp": _utc_iso(),
                                "state": state_val,
                                "functions": funcs_val,
                                "enable": enable_val,
                                "rndis0": rndis_val,
                            }
                        )

                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        deadman.request_stop("TIMEOUT")
                        break
                    deadman.stop_event.wait(timeout=min(poll_interval, remaining))
        finally:
            if writes_performed > 0:
                trigger_reason = deadman.trigger or ("ERROR" if stage2_error else "COMPLETED")
                deadman.trigger_rollback(trigger_reason)
            else:
                deadman.cancel()

            release_exclusive_lock(self._lock_fd, self.config.lockfile)
            self._lock_fd = None
            self._deadman = None

            if installed_signals:
                signal.signal(signal.SIGTERM, prev_sigterm)
                signal.signal(signal.SIGINT, prev_sigint)

        if permission_denied and writes_performed == 0:
            return self._finish_standby(
                STANDBY_PERMISSION_DENIED,
                stage1,
                stage2_error or "permission denied writing android_usb sysfs",
            )

        rollback_info = deadman.rollback_result or {
            "succeeded": False,
            "elapsed_ms": 0.0,
            "restored_writes": [],
            "errors": {},
        }
        rollback_trigger = deadman.trigger or ("ERROR" if stage2_error else "COMPLETED")

        if stage2_error:
            overall_status = "ERROR_ROLLED_BACK" if rollback_info["succeeded"] else "ERROR"
            stage2_status = overall_status
        elif rollback_trigger in ("SIGTERM", "SIGINT"):
            overall_status = "ROLLED_BACK_SIGNAL"
            stage2_status = f"ROLLED_BACK_{rollback_trigger}"
        elif configured_observed:
            overall_status = "PASS"
            stage2_status = "VERIFIED_AND_ROLLED_BACK"
        else:
            overall_status = "COMPLETED_UNCONFIGURED"
            stage2_status = "ROLLED_BACK_TIMEOUT"

        stage2_details: Dict[str, object] = {
            "profile": normalized_profile,
            "requested_duration_seconds": self.config.duration,
            "effective_duration_seconds": effective_duration,
            "duration_capped": duration_capped,
            "baseline_snapshot": baseline.to_dict(),
            "applied": applied,
            "writes_performed": writes_performed,
            "configured_observed": configured_observed,
            "rndis_healthy_observed": rndis_healthy_observed,
            "sample_count": len(samples),
            "samples": samples,
            "rollback_trigger": rollback_trigger,
            "rollback": rollback_info,
            "error": stage2_error,
        }
        report = _build_report(
            status=overall_status,
            stage2_status=stage2_status,
            stage1_inventory=stage1,
            config=self.config,
            reason=stage2_error,
            stage2_details=stage2_details,
        )
        write_report(report, self.config.report_path)
        return 0, report


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Isolated two-stage USB gadget probe with deadman-switch rollback for TB-X704V "
            "(Stage 1 read-only inventory; Stage 2 opt-in composite probe)."
        )
    )
    parser.add_argument(
        "--profile",
        default=None,
        help=(
            "Allowlisted composite USB profile for Stage 2 "
            f"(e.g. {', '.join(ALLOWED_PROFILES)}). Requires {ENV_OPT_IN}=1."
        ),
    )
    parser.add_argument(
        "--duration",
        type=float,
        default=DEFAULT_DURATION_SECONDS,
        help=f"Bounded Stage 2 probe window in seconds (default {DEFAULT_DURATION_SECONDS}, max {MAX_DURATION_SECONDS}).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=DEFAULT_POLL_INTERVAL,
        help=f"Stage 2 state/rndis0 polling interval in seconds (default {DEFAULT_POLL_INTERVAL}).",
    )
    parser.add_argument("--sysfs-root", default=DEFAULT_SYSFS_ROOT)
    parser.add_argument("--net-sysfs-root", default=DEFAULT_NET_SYSFS_ROOT)
    parser.add_argument("--lockfile", default=DEFAULT_LOCKFILE)
    parser.add_argument("--report-path", default=DEFAULT_REPORT_PATH)
    parser.add_argument("--proc-root", default="/proc")
    parser.add_argument("--diag-path", default=DEFAULT_DIAG_PATH)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    config = ProbeConfig(
        sysfs_root=args.sysfs_root,
        net_sysfs_root=args.net_sysfs_root,
        lockfile=args.lockfile,
        report_path=args.report_path,
        proc_root=args.proc_root,
        diag_path=args.diag_path,
        profile=args.profile,
        duration=args.duration,
        poll_interval=args.poll_interval,
    )
    probe = UsbGadgetProbe(config)
    code, report = probe.run()
    print(json.dumps(report, indent=2, sort_keys=True), flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
