"""Opt-in four-stage host-side ADB/fastboot live capture orchestrator.

Automates the TB-X704V mainline feasibility verification sequence during a
maintenance window:
1. ``stage1_dtb_dump``: Dump ``/sys/firmware/devicetree/base`` over ``adb shell``
   via ``dtc``, pull to an isolated artifacts directory, and parse NT51021B
   panel properties via ``dtb_ingest.py``.
2. ``stage2_lk2nd_ram_boot``: Reboot to bootloader, volatile-RAM boot
   ``lk2nd-msm8953.img`` via ``ram_boot.py``, capture ``fastboot getvar all``,
   and parse the ``lk2nd`` banner via ``boot_verify.py``.
3. ``stage3_mainline_kernel_boot``: Volatile-RAM boot Linux 7.3.0 via
   ``ram_boot.py``, wait for USB gadget/SSH readiness within a bounded timeout,
   capture ``uname -r`` and ``dmesg``, and verify required drivers via
   ``boot_verify.py``.
4. ``stage4_cold_reboot_recovery``: Trigger cold reboot back to LineageOS 18.1,
   wait for ADB within a bounded timeout, and audit ``deck_watchdog.sh``,
   ``/dev/diag``, and ``:8400`` via ``boot_verify.py``.

Guardrails:
- DOUBLE-GATED: Requires BOTH ``DECK_LAB_MAINLINE_PROBE=1`` AND ``--execute``
  (``execute=True``) before running any ``adb``, ``fastboot``, or ``ssh``
  command. Defaults to ``STANDBY`` with zero subprocess calls.
- ZERO FLASH WRITES: Enforces ``FORBIDDEN_FASTBOOT_SUBCOMMANDS`` and
  ``validate_fastboot_argv`` on every fastboot invocation and delegates RAM
  boots to ``ram_boot.run_ram_boot``.
- RESUMABLE CHECKPOINTS: Atomically writes each stage's raw log, parsed JSON,
  and ``checkpoint.json`` so timeouts in later stages never lose earlier
  artifacts.
- OFFLINE-FIRST & STDLIB-ONLY: Python 3 standard library only.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from . import (
    ENV_OPT_IN,
    FAIL_ADB_ERROR,
    FAIL_FASTBOOT_ERROR,
    FAIL_FORBIDDEN_COMMAND,
    FAIL_STAGE_TIMEOUT,
    FAIL_STAGE_VERIFICATION,
    FILE_READ_OK,
    MODULE_NAME,
    STANDBY_ADB_MISSING,
    STANDBY_EXECUTE_FLAG_REQUIRED,
    STANDBY_NO_ADB_DEVICE,
    STANDBY_OPT_IN_REQUIRED,
    STATUS_FAIL,
    STATUS_OK,
    STATUS_STANDBY,
    read_regular_file_text_with_status,
)
from .boot_verify import (
    parse_lk2nd_banner,
    parse_mainline_dmesg,
    parse_recovery_audit,
)
from .dtb_ingest import parse_downstream_dts_file
from .ram_boot import (
    FORBIDDEN_FASTBOOT_SUBCOMMANDS,
    detect_fastboot_devices,
    run_ram_boot,
    validate_fastboot_argv,
)

STAGE_DTB_DUMP = "stage1_dtb_dump"
STAGE_LK2ND_RAM_BOOT = "stage2_lk2nd_ram_boot"
STAGE_MAINLINE_KERNEL_BOOT = "stage3_mainline_kernel_boot"
STAGE_COLD_REBOOT_RECOVERY = "stage4_cold_reboot_recovery"

STAGE_NAMES: Tuple[str, ...] = (
    STAGE_DTB_DUMP,
    STAGE_LK2ND_RAM_BOOT,
    STAGE_MAINLINE_KERNEL_BOOT,
    STAGE_COLD_REBOOT_RECOVERY,
)

REMOTE_DTS_TMP_PATH = "/data/local/tmp/tb_x704v_downstream.dts"
LOCAL_DTS_FILENAME = "tb_x704v_downstream.dts"
CHECKPOINT_FILENAME = "checkpoint.json"
DMESG_BOUNDARY = "__MAINLINE_PROBE_DMESG_BOUNDARY__"

DEFAULT_SSH_TARGET = "root@172.16.42.1"
DEFAULT_STAGE_TIMEOUT_S = 60.0
DEFAULT_COMMAND_TIMEOUT_S = 15.0
DEFAULT_POLL_INTERVAL_S = 2.0

RECOVERY_AUDIT_SHELL_CMD = (
    'echo "LINEAGE_VERSION=$(getprop ro.lineage.version)"; '
    'echo "UNAME=$(uname -r)"; '
    "(ps -ef 2>/dev/null || ps) | grep -q '[d]eck_watchdog.sh' "
    '&& echo "DECK_WATCHDOG=1" || echo "DECK_WATCHDOG=0"; '
    '[ -c /dev/diag ] && echo "DEV_DIAG=1" || echo "DEV_DIAG=0"; '
    "(grep -qi ':20D0 ' /proc/net/tcp /proc/net/tcp6 2>/dev/null "
    "|| ss -ltn 2>/dev/null | grep -q ':8400') "
    '&& echo "PORT_8400=1" || echo "PORT_8400=0"'
)


def _utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _resolve_binary(
    binary: str,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
) -> Optional[str]:
    if not binary or not binary.strip():
        return None
    if os.sep in binary:
        return binary if os.path.isfile(binary) and os.access(binary, os.X_OK) else None
    return which_fn(binary)


def _atomic_write_text(path: Path, content: str) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to write through symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    with open(tmp_path, "w", encoding="utf-8") as fh:
        fh.write(content)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _load_checkpoint(checkpoint_path: Path) -> Dict[str, Any]:
    read_res = read_regular_file_text_with_status(checkpoint_path)
    if read_res.status != FILE_READ_OK or read_res.text is None:
        return {}
    try:
        data = json.loads(read_res.text)
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _adb_argv(adb_bin: str, serial: Optional[str], *args: str) -> List[str]:
    argv = [adb_bin]
    if serial and serial.strip():
        argv.extend(["-s", serial.strip()])
    argv.extend(args)
    return argv


def run_checked_fastboot(
    argv: Sequence[str],
    *,
    timeout_s: float = DEFAULT_COMMAND_TIMEOUT_S,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Validate a fastboot command against ``FORBIDDEN_FASTBOOT_SUBCOMMANDS`` and execute it."""
    cmd = [str(a) for a in argv]
    # Explicit defense-in-depth check against forbidden subcommands before allowlist check
    for tok in cmd[1:]:
        if tok.strip().lower() in FORBIDDEN_FASTBOOT_SUBCOMMANDS:
            return {
                "status": STATUS_FAIL,
                "reason": FAIL_FORBIDDEN_COMMAND,
                "executed": False,
                "command": cmd,
                "stdout": "",
                "stderr": "",
                "detail": f"Forbidden fastboot subcommand rejected: {tok!r}",
            }

    allowed, msg = validate_fastboot_argv(cmd)
    if not allowed:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_FORBIDDEN_COMMAND,
            "executed": False,
            "command": cmd,
            "stdout": "",
            "stderr": "",
            "detail": msg,
        }

    exec_fn = subprocess.run if runner is None else runner
    try:
        proc = exec_fn(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_STAGE_TIMEOUT,
            "executed": True,
            "command": cmd,
            "stdout": "",
            "stderr": "",
            "detail": f"fastboot command timed out after {timeout_s}s: {exc}",
        }
    except OSError as exc:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_FASTBOOT_ERROR,
            "executed": True,
            "command": cmd,
            "stdout": "",
            "stderr": "",
            "detail": f"fastboot command failed: {exc}",
        }

    stdout_text = proc.stdout or ""
    stderr_text = proc.stderr or ""
    if proc.returncode != 0:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_FASTBOOT_ERROR,
            "executed": True,
            "returncode": proc.returncode,
            "command": cmd,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "detail": f"fastboot exited with code {proc.returncode}",
        }

    return {
        "status": STATUS_OK,
        "reason": "OK",
        "executed": True,
        "returncode": 0,
        "command": cmd,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "detail": "fastboot command succeeded",
    }


def _run_subprocess(
    argv: Sequence[str],
    *,
    timeout_s: float,
    runner: Optional[Callable[..., Any]],
    error_reason: str,
) -> Dict[str, Any]:
    cmd = [str(a) for a in argv]
    exec_fn = subprocess.run if runner is None else runner
    try:
        proc = exec_fn(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_STAGE_TIMEOUT,
            "executed": True,
            "command": cmd,
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "detail": f"Command timed out after {timeout_s}s: {' '.join(cmd)} ({exc})",
        }
    except OSError as exc:
        return {
            "status": STATUS_FAIL,
            "reason": error_reason,
            "executed": True,
            "command": cmd,
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "detail": f"Command execution failed: {exc}",
        }

    stdout_text = proc.stdout or ""
    stderr_text = proc.stderr or ""
    if proc.returncode != 0:
        return {
            "status": STATUS_FAIL,
            "reason": error_reason,
            "executed": True,
            "command": cmd,
            "returncode": proc.returncode,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "detail": f"Command exited with code {proc.returncode}: {' '.join(cmd)}",
        }

    return {
        "status": STATUS_OK,
        "reason": "OK",
        "executed": True,
        "command": cmd,
        "returncode": 0,
        "stdout": stdout_text,
        "stderr": stderr_text,
        "detail": "OK",
    }


def detect_adb_devices(
    *,
    adb_bin: str = "adb",
    serial: Optional[str] = None,
    timeout_s: float = 5.0,
    runner: Optional[Callable[..., Any]] = None,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
) -> Dict[str, Any]:
    """Detect attached online ADB devices."""
    resolved = _resolve_binary(adb_bin, which_fn=which_fn)
    if not resolved:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_ADB_MISSING,
            "adb_bin": None,
            "devices": [],
            "detail": f"adb binary not found in PATH: {adb_bin}",
        }

    res = _run_subprocess(
        [resolved, "devices"],
        timeout_s=timeout_s,
        runner=runner,
        error_reason=FAIL_ADB_ERROR,
    )
    if res["status"] != STATUS_OK:
        return {
            "status": res["status"],
            "reason": res["reason"],
            "adb_bin": resolved,
            "devices": [],
            "stdout": res["stdout"],
            "stderr": res["stderr"],
            "detail": res["detail"],
        }

    devices: List[Dict[str, str]] = []
    for raw_line in res["stdout"].splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith("list of devices"):
            continue
        parts = line.split()
        if len(parts) >= 2 and parts[1].lower() == "device":
            if serial and serial.strip() and parts[0] != serial.strip():
                continue
            devices.append({"serial": parts[0], "state": parts[1]})

    if not devices:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_NO_ADB_DEVICE,
            "adb_bin": resolved,
            "devices": [],
            "detail": "No online ADB device detected",
        }

    return {
        "status": STATUS_OK,
        "reason": "OK",
        "adb_bin": resolved,
        "devices": devices,
        "detail": f"Detected {len(devices)} online ADB device(s)",
    }


def _poll_until(
    check_fn: Callable[[], Tuple[bool, Any]],
    *,
    timeout_s: float,
    poll_interval_s: float,
    monotonic_fn: Callable[[], float],
    sleep_fn: Callable[[float], None],
) -> Tuple[bool, Any, int]:
    """Poll ``check_fn`` until it returns ``(True, payload)`` or ``timeout_s`` elapses."""
    deadline = monotonic_fn() + max(0.0, timeout_s)
    attempts = 0
    last_payload: Any = None
    while True:
        attempts += 1
        ok, payload = check_fn()
        last_payload = payload
        if ok:
            return True, payload, attempts
        now = monotonic_fn()
        if now >= deadline:
            return False, last_payload, attempts
        remaining = deadline - now
        sleep_fn(min(max(0.0, poll_interval_s), remaining))


def _save_stage_checkpoint(
    artifacts_dir: Path,
    stage_name: str,
    stage_result: Dict[str, Any],
    raw_log: str,
    checkpoint: Dict[str, Any],
) -> None:
    log_path = artifacts_dir / f"{stage_name}.log"
    json_path = artifacts_dir / f"{stage_name}.json"
    _atomic_write_text(log_path, raw_log)
    stage_with_files = dict(stage_result)
    stage_with_files["raw_log_path"] = str(log_path)
    stage_with_files["result_json_path"] = str(json_path)
    _atomic_write_json(json_path, stage_with_files)

    checkpoint["stages"][stage_name] = stage_with_files
    checkpoint["updated_at_utc"] = _utc_iso()
    _atomic_write_json(artifacts_dir / CHECKPOINT_FILENAME, checkpoint)


def _stage1_dtb_dump(
    *,
    artifacts_dir: Path,
    adb_bin: str,
    serial: Optional[str],
    command_timeout_s: float,
    runner: Optional[Callable[..., Any]],
    which_fn: Callable[[str], Optional[str]],
) -> Tuple[Dict[str, Any], str]:
    logs: List[str] = []
    adb_check = detect_adb_devices(
        adb_bin=adb_bin,
        serial=serial,
        timeout_s=min(command_timeout_s, 10.0),
        runner=runner,
        which_fn=which_fn,
    )
    if adb_check["status"] != STATUS_OK:
        return (
            {
                "stage": STAGE_DTB_DUMP,
                "status": adb_check["status"],
                "reason": adb_check["reason"],
                "adb": adb_check,
                "detail": adb_check["detail"],
            },
            adb_check["detail"] + "\n",
        )

    resolved_adb = adb_check["adb_bin"]
    dump_cmd = _adb_argv(
        resolved_adb,
        serial,
        "shell",
        f"su -c 'dtc -I fs -O dts /sys/firmware/devicetree/base > {REMOTE_DTS_TMP_PATH}'",
    )
    dump_res = _run_subprocess(
        dump_cmd,
        timeout_s=command_timeout_s,
        runner=runner,
        error_reason=FAIL_ADB_ERROR,
    )
    logs.append(f"$ {' '.join(dump_cmd)}\n{dump_res['stdout']}\n{dump_res['stderr']}\n")
    if dump_res["status"] != STATUS_OK:
        return (
            {
                "stage": STAGE_DTB_DUMP,
                "status": dump_res["status"],
                "reason": dump_res["reason"],
                "command": dump_cmd,
                "detail": dump_res["detail"],
            },
            "\n".join(logs),
        )

    local_dts = artifacts_dir / LOCAL_DTS_FILENAME
    pull_cmd = _adb_argv(resolved_adb, serial, "pull", REMOTE_DTS_TMP_PATH, str(local_dts))
    pull_res = _run_subprocess(
        pull_cmd,
        timeout_s=command_timeout_s,
        runner=runner,
        error_reason=FAIL_ADB_ERROR,
    )
    logs.append(f"$ {' '.join(pull_cmd)}\n{pull_res['stdout']}\n{pull_res['stderr']}\n")
    if pull_res["status"] != STATUS_OK:
        return (
            {
                "stage": STAGE_DTB_DUMP,
                "status": pull_res["status"],
                "reason": pull_res["reason"],
                "command": pull_cmd,
                "detail": pull_res["detail"],
            },
            "\n".join(logs),
        )

    parsed = parse_downstream_dts_file(local_dts)
    return (
        {
            "stage": STAGE_DTB_DUMP,
            "status": parsed["status"],
            "reason": parsed["reason"],
            "dts_path": str(local_dts),
            "parsed": parsed,
            "detail": parsed["detail"],
        },
        "\n".join(logs),
    )


def _stage2_lk2nd_ram_boot(
    *,
    adb_bin: str,
    fastboot_bin: str,
    serial: Optional[str],
    lk2nd_image: Optional[str],
    lk2nd_sha256: Optional[str],
    lk2nd_sha256_manifest: Optional[str],
    command_timeout_s: float,
    stage_timeout_s: float,
    poll_interval_s: float,
    runner: Optional[Callable[..., Any]],
    which_fn: Callable[[str], Optional[str]],
    monotonic_fn: Callable[[], float],
    sleep_fn: Callable[[float], None],
) -> Tuple[Dict[str, Any], str]:
    logs: List[str] = []
    resolved_adb = _resolve_binary(adb_bin, which_fn=which_fn)
    if not resolved_adb:
        return (
            {
                "stage": STAGE_LK2ND_RAM_BOOT,
                "status": STATUS_STANDBY,
                "reason": STANDBY_ADB_MISSING,
                "detail": f"adb binary not found in PATH: {adb_bin}",
            },
            f"adb missing: {adb_bin}\n",
        )

    reboot_cmd = _adb_argv(resolved_adb, serial, "reboot", "bootloader")
    reboot_res = _run_subprocess(
        reboot_cmd,
        timeout_s=command_timeout_s,
        runner=runner,
        error_reason=FAIL_ADB_ERROR,
    )
    logs.append(f"$ {' '.join(reboot_cmd)}\n{reboot_res['stdout']}\n{reboot_res['stderr']}\n")
    if reboot_res["status"] != STATUS_OK:
        return (
            {
                "stage": STAGE_LK2ND_RAM_BOOT,
                "status": reboot_res["status"],
                "reason": reboot_res["reason"],
                "command": reboot_cmd,
                "detail": reboot_res["detail"],
            },
            "\n".join(logs),
        )

    # Wait for stock bootloader fastboot device
    def _check_fb() -> Tuple[bool, Dict[str, Any]]:
        fb = detect_fastboot_devices(
            fastboot_bin=fastboot_bin,
            timeout_s=min(command_timeout_s, 10.0),
            runner=runner,
        )
        return fb["status"] == STATUS_OK, fb

    fb_ready, fb_last, fb_attempts = _poll_until(
        _check_fb,
        timeout_s=stage_timeout_s,
        poll_interval_s=poll_interval_s,
        monotonic_fn=monotonic_fn,
        sleep_fn=sleep_fn,
    )
    if not fb_ready:
        reason = (
            fb_last["reason"]
            if isinstance(fb_last, dict) and fb_last.get("status") == STATUS_STANDBY and fb_last.get("reason") != "STANDBY_NO_DEVICE"
            else FAIL_STAGE_TIMEOUT
        )
        status = STATUS_STANDBY if reason != FAIL_STAGE_TIMEOUT else STATUS_FAIL
        return (
            {
                "stage": STAGE_LK2ND_RAM_BOOT,
                "status": status,
                "reason": reason,
                "poll_attempts": fb_attempts,
                "fastboot": fb_last,
                "detail": f"Timed out waiting for fastboot device after {stage_timeout_s}s",
            },
            "\n".join(logs),
        )

    boot_res = run_ram_boot(
        image_path=lk2nd_image,
        expected_sha256=lk2nd_sha256,
        manifest_path=lk2nd_sha256_manifest,
        serial=serial,
        fastboot_bin=fastboot_bin,
        dry_run=False,
        timeout_s=command_timeout_s,
        runner=runner,
    )
    logs.append(
        f"$ ram_boot lk2nd -> {boot_res.get('status')}/{boot_res.get('reason')}\n"
        f"{boot_res.get('stdout', '')}\n{boot_res.get('stderr', '')}\n"
    )
    if boot_res["status"] != STATUS_OK:
        return (
            {
                "stage": STAGE_LK2ND_RAM_BOOT,
                "status": boot_res["status"],
                "reason": boot_res["reason"],
                "ram_boot": boot_res,
                "detail": boot_res["detail"],
            },
            "\n".join(logs),
        )

    # Wait for lk2nd USB fastboot interface to re-enumerate
    lk2nd_ready, lk2nd_fb, lk2nd_attempts = _poll_until(
        _check_fb,
        timeout_s=stage_timeout_s,
        poll_interval_s=poll_interval_s,
        monotonic_fn=monotonic_fn,
        sleep_fn=sleep_fn,
    )
    if not lk2nd_ready:
        return (
            {
                "stage": STAGE_LK2ND_RAM_BOOT,
                "status": STATUS_FAIL,
                "reason": FAIL_STAGE_TIMEOUT,
                "poll_attempts": lk2nd_attempts,
                "ram_boot": boot_res,
                "detail": f"Timed out waiting for lk2nd fastboot enumeration after {stage_timeout_s}s",
            },
            "\n".join(logs),
        )

    resolved_fb = lk2nd_fb["fastboot_bin"]
    getvar_cmd: List[str] = [resolved_fb]
    if serial and serial.strip():
        getvar_cmd.extend(["-s", serial.strip()])
    getvar_cmd.extend(["getvar", "all"])

    getvar_res = run_checked_fastboot(
        getvar_cmd,
        timeout_s=command_timeout_s,
        runner=runner,
    )
    combined_banner = "\n".join(
        part for part in (getvar_res.get("stdout", ""), getvar_res.get("stderr", "")) if part
    )
    logs.append(f"$ {' '.join(getvar_cmd)}\n{combined_banner}\n")
    if getvar_res["status"] != STATUS_OK:
        return (
            {
                "stage": STAGE_LK2ND_RAM_BOOT,
                "status": getvar_res["status"],
                "reason": getvar_res["reason"],
                "ram_boot": boot_res,
                "getvar": getvar_res,
                "detail": getvar_res["detail"],
            },
            "\n".join(logs),
        )

    parsed_banner = parse_lk2nd_banner(combined_banner)
    return (
        {
            "stage": STAGE_LK2ND_RAM_BOOT,
            "status": parsed_banner["status"],
            "reason": parsed_banner["reason"],
            "ram_boot": boot_res,
            "parsed": parsed_banner,
            "detail": parsed_banner["detail"],
        },
        "\n".join(logs),
    )


def _stage3_mainline_kernel_boot(
    *,
    fastboot_bin: str,
    ssh_bin: str,
    ssh_target: str,
    serial: Optional[str],
    kernel_image: Optional[str],
    kernel_sha256: Optional[str],
    kernel_sha256_manifest: Optional[str],
    command_timeout_s: float,
    stage_timeout_s: float,
    poll_interval_s: float,
    runner: Optional[Callable[..., Any]],
    which_fn: Callable[[str], Optional[str]],
    monotonic_fn: Callable[[], float],
    sleep_fn: Callable[[float], None],
) -> Tuple[Dict[str, Any], str]:
    logs: List[str] = []
    boot_res = run_ram_boot(
        image_path=kernel_image,
        expected_sha256=kernel_sha256,
        manifest_path=kernel_sha256_manifest,
        serial=serial,
        fastboot_bin=fastboot_bin,
        dry_run=False,
        timeout_s=command_timeout_s,
        runner=runner,
    )
    logs.append(
        f"$ ram_boot mainline_kernel -> {boot_res.get('status')}/{boot_res.get('reason')}\n"
        f"{boot_res.get('stdout', '')}\n{boot_res.get('stderr', '')}\n"
    )
    if boot_res["status"] != STATUS_OK:
        return (
            {
                "stage": STAGE_MAINLINE_KERNEL_BOOT,
                "status": boot_res["status"],
                "reason": boot_res["reason"],
                "ram_boot": boot_res,
                "detail": boot_res["detail"],
            },
            "\n".join(logs),
        )

    resolved_ssh = _resolve_binary(ssh_bin, which_fn=which_fn) or ssh_bin
    connect_timeout = max(1, int(min(command_timeout_s, 10.0)))
    remote_cmd = f"uname -r && printf '\\n{DMESG_BOUNDARY}\\n' && dmesg"
    ssh_cmd = [
        resolved_ssh,
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        "-o",
        "StrictHostKeyChecking=no",
        ssh_target,
        remote_cmd,
    ]

    def _poll_mainline() -> Tuple[bool, Dict[str, Any]]:
        res = _run_subprocess(
            ssh_cmd,
            timeout_s=command_timeout_s,
            runner=runner,
            error_reason=FAIL_STAGE_TIMEOUT,
        )
        return res["status"] == STATUS_OK, res

    ready, ssh_res, attempts = _poll_until(
        _poll_mainline,
        timeout_s=stage_timeout_s,
        poll_interval_s=poll_interval_s,
        monotonic_fn=monotonic_fn,
        sleep_fn=sleep_fn,
    )
    logs.append(
        f"$ {' '.join(ssh_cmd)} (attempts={attempts})\n"
        f"{ssh_res.get('stdout', '')}\n{ssh_res.get('stderr', '')}\n"
    )
    if not ready:
        return (
            {
                "stage": STAGE_MAINLINE_KERNEL_BOOT,
                "status": STATUS_FAIL,
                "reason": FAIL_STAGE_TIMEOUT,
                "ram_boot": boot_res,
                "poll_attempts": attempts,
                "detail": (
                    f"Timed out waiting for mainline USB gadget/SSH ({ssh_target}) "
                    f"after {stage_timeout_s}s ({ssh_res.get('detail', '')})"
                ),
            },
            "\n".join(logs),
        )

    raw_stdout = ssh_res.get("stdout", "")
    if DMESG_BOUNDARY in raw_stdout:
        uname_out, dmesg_out = raw_stdout.split(DMESG_BOUNDARY, 1)
    else:
        lines = raw_stdout.splitlines()
        uname_out = lines[0] if lines else ""
        dmesg_out = "\n".join(lines[1:]) if len(lines) > 1 else ""

    parsed_dmesg = parse_mainline_dmesg(uname_out, dmesg_out)
    return (
        {
            "stage": STAGE_MAINLINE_KERNEL_BOOT,
            "status": parsed_dmesg["status"],
            "reason": parsed_dmesg["reason"],
            "ram_boot": boot_res,
            "poll_attempts": attempts,
            "parsed": parsed_dmesg,
            "detail": parsed_dmesg["detail"],
        },
        "\n".join(logs),
    )


def _stage4_cold_reboot_recovery(
    *,
    adb_bin: str,
    ssh_bin: str,
    ssh_target: str,
    serial: Optional[str],
    command_timeout_s: float,
    stage_timeout_s: float,
    poll_interval_s: float,
    runner: Optional[Callable[..., Any]],
    which_fn: Callable[[str], Optional[str]],
    monotonic_fn: Callable[[], float],
    sleep_fn: Callable[[float], None],
) -> Tuple[Dict[str, Any], str]:
    logs: List[str] = []
    resolved_ssh = _resolve_binary(ssh_bin, which_fn=which_fn) or ssh_bin
    connect_timeout = max(1, int(min(command_timeout_s, 10.0)))
    reboot_cmd = [
        resolved_ssh,
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        "-o",
        "StrictHostKeyChecking=no",
        ssh_target,
        "reboot",
    ]
    # Note: SSH frequently exits non-zero (e.g. 255) or drops connection when rebooting.
    reboot_res = _run_subprocess(
        reboot_cmd,
        timeout_s=min(command_timeout_s, 10.0),
        runner=runner,
        error_reason=FAIL_STAGE_TIMEOUT,
    )
    logs.append(
        f"$ {' '.join(reboot_cmd)} (rc={reboot_res.get('returncode')})\n"
        f"{reboot_res.get('stdout', '')}\n{reboot_res.get('stderr', '')}\n"
    )

    def _poll_adb() -> Tuple[bool, Dict[str, Any]]:
        adb_state = detect_adb_devices(
            adb_bin=adb_bin,
            serial=serial,
            timeout_s=min(command_timeout_s, 10.0),
            runner=runner,
            which_fn=which_fn,
        )
        return adb_state["status"] == STATUS_OK, adb_state

    adb_ready, adb_state, attempts = _poll_until(
        _poll_adb,
        timeout_s=stage_timeout_s,
        poll_interval_s=poll_interval_s,
        monotonic_fn=monotonic_fn,
        sleep_fn=sleep_fn,
    )
    if not adb_ready:
        return (
            {
                "stage": STAGE_COLD_REBOOT_RECOVERY,
                "status": STATUS_FAIL,
                "reason": FAIL_STAGE_TIMEOUT,
                "poll_attempts": attempts,
                "adb": adb_state,
                "detail": (
                    f"Timed out waiting for LineageOS 18.1 ADB recovery after {stage_timeout_s}s"
                ),
            },
            "\n".join(logs),
        )

    resolved_adb = adb_state["adb_bin"]
    audit_cmd = _adb_argv(resolved_adb, serial, "shell", RECOVERY_AUDIT_SHELL_CMD)
    audit_res = _run_subprocess(
        audit_cmd,
        timeout_s=command_timeout_s,
        runner=runner,
        error_reason=FAIL_ADB_ERROR,
    )
    logs.append(
        f"$ {' '.join(audit_cmd)}\n{audit_res.get('stdout', '')}\n{audit_res.get('stderr', '')}\n"
    )
    if audit_res["status"] != STATUS_OK:
        return (
            {
                "stage": STAGE_COLD_REBOOT_RECOVERY,
                "status": audit_res["status"],
                "reason": audit_res["reason"],
                "poll_attempts": attempts,
                "detail": audit_res["detail"],
            },
            "\n".join(logs),
        )

    parsed_recovery = parse_recovery_audit(audit_res.get("stdout", ""))
    return (
        {
            "stage": STAGE_COLD_REBOOT_RECOVERY,
            "status": parsed_recovery["status"],
            "reason": parsed_recovery["reason"],
            "poll_attempts": attempts,
            "parsed": parsed_recovery,
            "detail": parsed_recovery["detail"],
        },
        "\n".join(logs),
    )


def run_live_capture(
    *,
    execute: bool = False,
    resume: bool = False,
    env: Optional[Mapping[str, str]] = None,
    require_opt_in: bool = True,
    artifacts_dir: Optional[Union[str, os.PathLike[str]]] = None,
    lk2nd_image: Optional[str] = None,
    lk2nd_sha256: Optional[str] = None,
    lk2nd_sha256_manifest: Optional[str] = None,
    kernel_image: Optional[str] = None,
    kernel_sha256: Optional[str] = None,
    kernel_sha256_manifest: Optional[str] = None,
    serial: Optional[str] = None,
    adb_bin: str = "adb",
    fastboot_bin: str = "fastboot",
    ssh_bin: str = "ssh",
    ssh_target: str = DEFAULT_SSH_TARGET,
    stage_timeout_s: float = DEFAULT_STAGE_TIMEOUT_S,
    command_timeout_s: float = DEFAULT_COMMAND_TIMEOUT_S,
    poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
    runner: Optional[Callable[..., Any]] = None,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    monotonic_fn: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """Execute the four-stage live ADB/fastboot capture state machine."""
    if require_opt_in:
        source = os.environ if env is None else env
        if source.get(ENV_OPT_IN, "").strip() != "1":
            return {
                "module": MODULE_NAME,
                "status": STATUS_STANDBY,
                "reason": STANDBY_OPT_IN_REQUIRED,
                "executed": False,
                "planned_stages": list(STAGE_NAMES),
                "stages": {},
                "detail": (
                    f"Opt-in required: set {ENV_OPT_IN}=1 and pass --execute "
                    "to run live ADB/fastboot capture."
                ),
            }

    if not execute:
        return {
            "module": MODULE_NAME,
            "status": STATUS_STANDBY,
            "reason": STANDBY_EXECUTE_FLAG_REQUIRED,
            "executed": False,
            "planned_stages": list(STAGE_NAMES),
            "stages": {},
            "artifacts_dir": str(artifacts_dir) if artifacts_dir is not None else None,
            "detail": (
                "Live capture is gated behind --execute (maintenance window flag). "
                "Zero adb/fastboot/ssh commands were executed."
            ),
        }

    if artifacts_dir is None or not str(artifacts_dir).strip():
        raise ValueError("artifacts_dir must be provided when execute=True")
    out_dir = Path(artifacts_dir)
    if out_dir.is_symlink():
        return {
            "module": MODULE_NAME,
            "status": STATUS_FAIL,
            "reason": FAIL_STAGE_VERIFICATION,
            "executed": False,
            "artifacts_dir": str(out_dir),
            "stages": {},
            "detail": f"Refusing symlinked artifacts directory: {out_dir}",
        }
    out_dir.mkdir(parents=True, exist_ok=True)

    checkpoint_path = out_dir / CHECKPOINT_FILENAME
    prior = _load_checkpoint(checkpoint_path) if resume else {}
    prior_stages = prior.get("stages") if isinstance(prior.get("stages"), dict) else {}

    checkpoint: Dict[str, Any] = {
        "module": MODULE_NAME,
        "started_at_utc": prior.get("started_at_utc") or _utc_iso(),
        "updated_at_utc": _utc_iso(),
        "artifacts_dir": str(out_dir),
        "resumed": bool(resume and prior_stages),
        "stages": dict(prior_stages),
    }

    stage_runners: List[Tuple[str, Callable[[], Tuple[Dict[str, Any], str]]]] = [
        (
            STAGE_DTB_DUMP,
            lambda: _stage1_dtb_dump(
                artifacts_dir=out_dir,
                adb_bin=adb_bin,
                serial=serial,
                command_timeout_s=command_timeout_s,
                runner=runner,
                which_fn=which_fn,
            ),
        ),
        (
            STAGE_LK2ND_RAM_BOOT,
            lambda: _stage2_lk2nd_ram_boot(
                adb_bin=adb_bin,
                fastboot_bin=fastboot_bin,
                serial=serial,
                lk2nd_image=lk2nd_image,
                lk2nd_sha256=lk2nd_sha256,
                lk2nd_sha256_manifest=lk2nd_sha256_manifest,
                command_timeout_s=command_timeout_s,
                stage_timeout_s=stage_timeout_s,
                poll_interval_s=poll_interval_s,
                runner=runner,
                which_fn=which_fn,
                monotonic_fn=monotonic_fn,
                sleep_fn=sleep_fn,
            ),
        ),
        (
            STAGE_MAINLINE_KERNEL_BOOT,
            lambda: _stage3_mainline_kernel_boot(
                fastboot_bin=fastboot_bin,
                ssh_bin=ssh_bin,
                ssh_target=ssh_target,
                serial=serial,
                kernel_image=kernel_image,
                kernel_sha256=kernel_sha256,
                kernel_sha256_manifest=kernel_sha256_manifest,
                command_timeout_s=command_timeout_s,
                stage_timeout_s=stage_timeout_s,
                poll_interval_s=poll_interval_s,
                runner=runner,
                which_fn=which_fn,
                monotonic_fn=monotonic_fn,
                sleep_fn=sleep_fn,
            ),
        ),
        (
            STAGE_COLD_REBOOT_RECOVERY,
            lambda: _stage4_cold_reboot_recovery(
                adb_bin=adb_bin,
                ssh_bin=ssh_bin,
                ssh_target=ssh_target,
                serial=serial,
                command_timeout_s=command_timeout_s,
                stage_timeout_s=stage_timeout_s,
                poll_interval_s=poll_interval_s,
                runner=runner,
                which_fn=which_fn,
                monotonic_fn=monotonic_fn,
                sleep_fn=sleep_fn,
            ),
        ),
    ]

    completed_stages: List[str] = []
    skipped_stages: List[str] = []
    failed_stage: Optional[str] = None
    overall_status = STATUS_OK
    overall_reason = "OK"
    overall_detail = "All four live capture stages completed and verified"

    for stage_name, fn in stage_runners:
        prev = checkpoint["stages"].get(stage_name)
        if resume and isinstance(prev, dict) and prev.get("status") == STATUS_OK:
            completed_stages.append(stage_name)
            skipped_stages.append(stage_name)
            continue

        stage_res, raw_log = fn()
        stage_res["completed_at_utc"] = _utc_iso()
        _save_stage_checkpoint(out_dir, stage_name, stage_res, raw_log, checkpoint)

        if stage_res["status"] == STATUS_OK:
            completed_stages.append(stage_name)
            continue

        failed_stage = stage_name
        overall_status = stage_res["status"]
        overall_reason = stage_res["reason"]
        overall_detail = f"Halted at {stage_name}: {stage_res.get('detail', overall_reason)}"
        break

    checkpoint["status"] = overall_status
    checkpoint["reason"] = overall_reason
    checkpoint["completed_stages"] = completed_stages
    checkpoint["skipped_stages"] = skipped_stages
    checkpoint["failed_stage"] = failed_stage
    checkpoint["updated_at_utc"] = _utc_iso()
    _atomic_write_json(checkpoint_path, checkpoint)

    return {
        "module": MODULE_NAME,
        "status": overall_status,
        "reason": overall_reason,
        "executed": True,
        "resumed": bool(resume and skipped_stages),
        "artifacts_dir": str(out_dir),
        "checkpoint_path": str(checkpoint_path),
        "completed_stages": completed_stages,
        "skipped_stages": skipped_stages,
        "failed_stage": failed_stage,
        "stages": checkpoint["stages"],
        "detail": overall_detail,
    }
