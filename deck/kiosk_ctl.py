#!/usr/bin/env python3
"""Shared Android kiosk control helpers for deck_server and deck_supervisor.

Centralizes defense-in-depth Android PATH handling, bounded subprocess
timeouts, and structured success/error reporting for /system/bin/am,
/system/bin/input, and /system/bin/wm.
"""

from dataclasses import dataclass
import os
import subprocess
import tempfile
import time
from typing import List, Optional, Sequence


ANDROID_SYSTEM_BIN = "/system/bin"
AM_BIN = "/system/bin/am"
INPUT_BIN = "/system/bin/input"
WM_BIN = "/system/bin/wm"
KIOSK_PKG = "com.local.deckkiosk"
KIOSK_ACTIVITY = "com.local.deckkiosk/.MainActivity"
KEYCODE_SLEEP = "223"
KEYCODE_WAKEUP = "224"
DEFAULT_CMD_TIMEOUT = 10.0
DEFAULT_STOP_TIMEOUT = 5.0
DEFAULT_MAX_STDERR = 240


@dataclass(frozen=True)
class KioskCmdResult:
    ok: bool
    returncode: Optional[int]
    err: str
    cmd: List[str]
    timed_out: bool = False
    stdout: str = ""
    stderr: str = ""


def android_cmd_env(base_env=None, system_bin=ANDROID_SYSTEM_BIN):
    """Return a subprocess environment ensuring system_bin is present on PATH.

    When system_bin is already on PATH (for example when launched from chroot
    with PATH=/usr/bin:/bin:/usr/sbin:/sbin:/system/bin), PATH is preserved
    as-is without duplication or reordering. When absent (e.g. standalone
    invocation outside boot/99-deck.sh), system_bin is injected as
    defense-in-depth so Android wrapper scripts can resolve app_process/cmd.
    """
    env = dict(os.environ if base_env is None else base_env)
    path_val = env.get("PATH", "")
    path_parts = [p for p in path_val.split(os.pathsep) if p]
    if system_bin and system_bin not in path_parts:
        env["PATH"] = (
            system_bin + os.pathsep + path_val if path_val else system_bin
        )
    return env


def format_stderr_snippet(raw, max_chars=DEFAULT_MAX_STDERR):
    """Collapse whitespace and bound stderr/stdout error output."""
    if not raw:
        return ""
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", "replace")
    else:
        text = str(raw)
    collapsed = " ".join(text.split())
    if len(collapsed) > max_chars:
        return collapsed[: max(0, max_chars - 3)] + "..."
    return collapsed


def run_kiosk_cmd(
    cmd: Sequence[str],
    *,
    env=None,
    timeout: float = DEFAULT_CMD_TIMEOUT,
    system_bin: str = ANDROID_SYSTEM_BIN,
    max_stderr: int = DEFAULT_MAX_STDERR,
) -> KioskCmdResult:
    """Run an Android kiosk command via subprocess.run with bounded timeout."""
    cmd_list = list(cmd)
    cmd_env = android_cmd_env(env, system_bin=system_bin)
    try:
        res = subprocess.run(
            cmd_list,
            env=cmd_env,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
    except subprocess.TimeoutExpired:
        return KioskCmdResult(
            ok=False,
            returncode=None,
            err=f"timeout ({timeout}s): {' '.join(cmd_list)}",
            cmd=cmd_list,
            timed_out=True,
        )
    except OSError as exc:
        return KioskCmdResult(
            ok=False,
            returncode=None,
            err=str(exc),
            cmd=cmd_list,
        )

    stdout = res.stdout or ""
    stderr = res.stderr or ""
    rc = res.returncode
    if rc == 0:
        return KioskCmdResult(
            ok=True,
            returncode=0,
            err="",
            cmd=cmd_list,
            stdout=stdout,
            stderr=stderr,
        )
    snippet = format_stderr_snippet(stderr or stdout, max_chars=max_stderr)
    err_text = f"exit {rc}: {snippet}" if snippet else f"exit {rc}"
    return KioskCmdResult(
        ok=False,
        returncode=rc,
        err=err_text,
        cmd=cmd_list,
        stdout=stdout,
        stderr=stderr,
    )


def run_android_call(
    cmd: Sequence[str],
    *,
    env=None,
    timeout: float = DEFAULT_CMD_TIMEOUT,
    system_bin: str = ANDROID_SYSTEM_BIN,
    max_stderr: int = DEFAULT_MAX_STDERR,
) -> KioskCmdResult:
    """Run an Android wrapper command via subprocess.call with bounded stderr capture."""
    cmd_list = list(cmd)
    cmd_env = android_cmd_env(env, system_bin=system_bin)
    err_fh = None
    try:
        try:
            err_fh = tempfile.TemporaryFile()
        except OSError:
            err_fh = None
        stderr_target = err_fh if err_fh is not None else subprocess.DEVNULL
        rc = subprocess.call(
            cmd_list,
            stdout=subprocess.DEVNULL,
            stderr=stderr_target,
            stdin=subprocess.DEVNULL,
            env=cmd_env,
            timeout=timeout,
        )
        err_text = ""
        if err_fh is not None:
            try:
                err_fh.seek(0)
                raw = err_fh.read(max(1024, max_stderr * 4))
                err_text = format_stderr_snippet(raw, max_chars=max_stderr)
            except OSError:
                err_text = ""
        if rc == 0:
            return KioskCmdResult(
                ok=True,
                returncode=0,
                err="",
                cmd=cmd_list,
                stderr=err_text,
            )
        msg = f"exit {rc}: {err_text}" if err_text else f"exit {rc}"
        return KioskCmdResult(
            ok=False,
            returncode=rc,
            err=msg,
            cmd=cmd_list,
            stderr=err_text,
        )
    except subprocess.TimeoutExpired as exc:
        return KioskCmdResult(
            ok=False,
            returncode=None,
            err=str(exc),
            cmd=cmd_list,
            timed_out=True,
        )
    except OSError as exc:
        return KioskCmdResult(
            ok=False,
            returncode=None,
            err=str(exc),
            cmd=cmd_list,
        )
    finally:
        if err_fh is not None:
            try:
                err_fh.close()
            except OSError:
                pass


def force_stop_kiosk(
    pkg: str = KIOSK_PKG,
    *,
    am_bin: str = AM_BIN,
    env=None,
    timeout: float = DEFAULT_CMD_TIMEOUT,
    system_bin: str = ANDROID_SYSTEM_BIN,
) -> KioskCmdResult:
    return run_kiosk_cmd(
        [am_bin, "force-stop", pkg],
        env=env,
        timeout=timeout,
        system_bin=system_bin,
    )


def start_kiosk(
    activity: str = KIOSK_ACTIVITY,
    *,
    am_bin: str = AM_BIN,
    env=None,
    timeout: float = DEFAULT_CMD_TIMEOUT,
    system_bin: str = ANDROID_SYSTEM_BIN,
) -> KioskCmdResult:
    return run_kiosk_cmd(
        [am_bin, "start", "-n", activity],
        env=env,
        timeout=timeout,
        system_bin=system_bin,
    )


def wake_kiosk_screen(
    *,
    input_bin: str = INPUT_BIN,
    wm_bin: str = WM_BIN,
    env=None,
    timeout: float = DEFAULT_CMD_TIMEOUT,
    system_bin: str = ANDROID_SYSTEM_BIN,
) -> List[KioskCmdResult]:
    return [
        run_kiosk_cmd(
            [input_bin, "keyevent", KEYCODE_WAKEUP],
            env=env,
            timeout=timeout,
            system_bin=system_bin,
        ),
        run_kiosk_cmd(
            [wm_bin, "dismiss-keyguard"],
            env=env,
            timeout=timeout,
            system_bin=system_bin,
        ),
    ]


def reload_kiosk(
    pkg: str = KIOSK_PKG,
    activity: str = KIOSK_ACTIVITY,
    *,
    am_bin: str = AM_BIN,
    env=None,
    stop_timeout: float = DEFAULT_STOP_TIMEOUT,
    start_timeout: float = DEFAULT_CMD_TIMEOUT,
    sleep_s: float = 2.0,
    sleep_fn=time.sleep,
    system_bin: str = ANDROID_SYSTEM_BIN,
) -> dict:
    """Stop and restart the kiosk app with verified exit codes and timeouts."""
    cmd_env = android_cmd_env(env, system_bin=system_bin)
    stop_res = force_stop_kiosk(
        pkg,
        am_bin=am_bin,
        env=cmd_env,
        timeout=stop_timeout,
        system_bin=system_bin,
    )
    if not stop_res.ok:
        return {"ok": False, "err": f"force-stop failed: {stop_res.err}"}

    if sleep_s and sleep_s > 0:
        sleep_fn(sleep_s)

    start_res = start_kiosk(
        activity,
        am_bin=am_bin,
        env=cmd_env,
        timeout=start_timeout,
        system_bin=system_bin,
    )
    if not start_res.ok:
        return {"ok": False, "err": f"am start failed: {start_res.err}"}

    return {"ok": True}
