"""Shared stdlib-only prima con_mode safety, symlink-safe sysfs I/O, and lock helpers.

Centralizes transport safety checks, symlink-safe sysfs I/O, canonical shared
``con_mode`` lockfile resolution, and Wi-Fi interface link-up restoration so
``deck/lab/wifi_monitor_probe.py`` and
``deck/lab/kernel_tier1/prima_monitor_probe.py`` enforce identical guardrails
and serialize all ``/sys/module/wlan/parameters/con_mode`` mutations.

Guardrails:
- OFFLINE-FIRST: Python 3 standard library only; zero external dependencies and
  zero network calls.
- FAIL-CLOSED: Rejects Wi-Fi SSH sessions, wireless TCP ADB, unverified USB ADB,
  and symlinked sysfs paths before touching ``con_mode``.
- SELF-HEALING: Provides shared ``ip link set <iface> up`` restoration so
  returning to ``con_mode=0`` restores STA connectivity.
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import re
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple, Union

try:
    from deck.lab.runtime import ENV_RUNTIME_ROOT, get_runtime_root
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.insert(0, _lab_dir)
    from runtime import ENV_RUNTIME_ROOT, get_runtime_root  # type: ignore

DEFAULT_CON_MODE_PATH = "/sys/module/wlan/parameters/con_mode"
DEFAULT_USB_STATE_PATH = "/sys/class/android_usb/android0/state"
DEFAULT_USB_FUNCTIONS_PATH = "/sys/class/android_usb/android0/functions"
DEFAULT_WIFI_INTERFACE = "wlan0"

CON_MODE_STA = 0
CON_MODE_MONITOR = 4

CON_MODE_LOCK_FILENAME = "prima_con_mode.lock"

REASON_WIFI_TRANSPORT_REFUSED = "REFUSED_WIFI_TRANSPORT"
REASON_USB_ADB_UNVERIFIED = "REFUSED_USB_ADB_UNVERIFIED"
REASON_UNSAFE_SYMLINK = "STANDBY_UNSAFE_SYMLINK"

_SSH_ENV_VARS: Tuple[str, ...] = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
_TCP_SERIAL_RE = re.compile(r"^[0-9a-fA-F.:]+:\d+$")

PathLike = Union[str, os.PathLike[str]]


@dataclasses.dataclass(frozen=True)
class CommandResult:
    """Structured result from running an external OS command."""

    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


CommandRunner = Callable[[Sequence[str], float], CommandResult]


def default_con_mode_lockfile(env: Optional[Mapping[str, str]] = None) -> Path:
    """Return the canonical shared ``prima`` ``con_mode`` lockfile path.

    Defaults to ``/data/local/lab/prima_con_mode.lock`` and honors
    ``DECK_LAB_RUNTIME_ROOT`` when set in ``env`` (or ``os.environ``).
    """
    return get_runtime_root(env=env) / CON_MODE_LOCK_FILENAME


DEFAULT_CON_MODE_LOCKFILE = str(default_con_mode_lockfile(env={}))


def default_command_runner(cmd: Sequence[str], timeout_s: float = 10.0) -> CommandResult:
    """Execute a command via ``subprocess.run`` without shell interpolation."""
    try:
        proc = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return CommandResult(
            returncode=proc.returncode,
            stdout=proc.stdout or "",
            stderr=proc.stderr or "",
            timed_out=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = (
            exc.stdout.decode("utf-8", errors="replace")
            if isinstance(exc.stdout, bytes)
            else (exc.stdout or "")
        )
        stderr = (
            exc.stderr.decode("utf-8", errors="replace")
            if isinstance(exc.stderr, bytes)
            else (exc.stderr or "")
        )
        return CommandResult(
            returncode=124,
            stdout=stdout,
            stderr=stderr,
            timed_out=True,
        )
    except FileNotFoundError:
        return CommandResult(returncode=127, stdout="", stderr=f"NOT_FOUND:{cmd[0]}")
    except OSError as exc:
        return CommandResult(returncode=126, stdout="", stderr=f"OS_ERROR:{exc.errno}:{exc}")


def read_text_no_symlink(path: PathLike) -> Tuple[Optional[str], Optional[str]]:
    """Read UTF-8 text from ``path`` without following symlinks."""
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


def write_text_no_symlink(path: PathLike, content: str) -> Optional[str]:
    """Write ASCII text to an existing file without following symlinks."""
    p_str = os.fspath(path)
    if os.path.islink(p_str):
        return f"UNSAFE_SYMLINK:{p_str}"
    if not os.path.exists(p_str):
        return f"MISSING_FILE:{p_str}"

    flags = os.O_WRONLY | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW

    try:
        fd = os.open(p_str, flags)
    except OSError as exc:
        return f"OPEN_ERROR:{exc.errno}:{p_str}"

    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content.encode("ascii"))
            fh.flush()
    except OSError as exc:
        return f"WRITE_ERROR:{exc.errno}:{p_str}"
    return None


def read_con_mode(con_mode_path: PathLike) -> Tuple[Optional[int], Optional[str]]:
    """Read integer ``con_mode`` from sysfs without following symlinks."""
    raw, err = read_text_no_symlink(con_mode_path)
    if err is not None or raw is None:
        return None, err
    stripped = raw.strip()
    try:
        return int(stripped, 0), None
    except ValueError:
        return None, f"INVALID_CON_MODE_VALUE:{stripped!r}"


def write_con_mode(con_mode_path: PathLike, mode: int) -> Optional[str]:
    """Write integer ``con_mode`` to sysfs without following symlinks."""
    return write_text_no_symlink(con_mode_path, f"{int(mode)}\n")


def parse_adb_usb_devices(stdout: str) -> List[str]:
    """Return list of USB-connected ADB device serials from ``adb devices -l`` output."""
    usb_serials: List[str] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) < 2 or parts[1] != "device":
            continue
        serial = parts[0]
        if _TCP_SERIAL_RE.match(serial):
            # Wireless ADB over TCP/IP drops when wlan0 enters monitor mode.
            continue
        if any(tok.startswith("usb:") for tok in parts[2:]):
            usb_serials.append(serial)
    return usb_serials


def detect_wireless_tcp_adb(
    env: Mapping[str, str],
    command_runner: CommandRunner = default_command_runner,
) -> Optional[Dict[str, Any]]:
    """Detect wireless TCP ADB via ``ANDROID_SERIAL`` or ``service.adb.tcp.port``."""
    android_serial = env.get("ANDROID_SERIAL", "").strip()
    if android_serial and _TCP_SERIAL_RE.match(android_serial):
        return {
            "tcp_adb_detected": True,
            "tcp_adb_source": "android_serial",
            "android_serial": android_serial,
        }

    tcp_port_res = command_runner(["getprop", "service.adb.tcp.port"], 3.0)
    if tcp_port_res.returncode == 0 and not tcp_port_res.timed_out:
        raw_port = tcp_port_res.stdout.strip()
        if raw_port:
            try:
                port_val = int(raw_port, 10)
            except ValueError:
                port_val = 0
            if port_val > 0:
                return {
                    "tcp_adb_detected": True,
                    "tcp_adb_source": "service.adb.tcp.port",
                    "adb_tcp_port": port_val,
                }
    return None


def check_transport_safety(
    *,
    env: Mapping[str, str],
    usb_state_path: PathLike = Path(DEFAULT_USB_STATE_PATH),
    usb_functions_path: PathLike = Path(DEFAULT_USB_FUNCTIONS_PATH),
    command_runner: CommandRunner = default_command_runner,
) -> Dict[str, Any]:
    """Verify session is NOT over Wi-Fi SSH or wireless TCP ADB and USB ADB is active."""
    ssh_vars_present = [var for var in _SSH_ENV_VARS if env.get(var, "").strip()]
    if ssh_vars_present:
        return {
            "safe": False,
            "ssh_detected": True,
            "ssh_env_vars": ssh_vars_present,
            "usb_adb_verified": False,
            "verification_method": None,
            "usb_adb_devices": [],
            "reason": REASON_WIFI_TRANSPORT_REFUSED,
        }

    tcp_adb_info = detect_wireless_tcp_adb(env, command_runner)
    if tcp_adb_info is not None:
        return {
            "safe": False,
            "ssh_detected": False,
            "ssh_env_vars": [],
            "usb_adb_verified": False,
            "verification_method": None,
            "usb_adb_devices": [],
            "reason": REASON_WIFI_TRANSPORT_REFUSED,
            **tcp_adb_info,
        }

    # Fail closed if USB gadget sysfs paths are symlinks
    state_raw, state_err = read_text_no_symlink(usb_state_path)
    if state_err is not None and state_err.startswith("UNSAFE_SYMLINK:"):
        return {
            "safe": False,
            "ssh_detected": False,
            "ssh_env_vars": [],
            "usb_adb_verified": False,
            "verification_method": None,
            "usb_adb_devices": [],
            "symlink_error": state_err,
            "reason": REASON_UNSAFE_SYMLINK,
        }

    func_raw, func_err = read_text_no_symlink(usb_functions_path)
    if func_err is not None and func_err.startswith("UNSAFE_SYMLINK:"):
        return {
            "safe": False,
            "ssh_detected": False,
            "ssh_env_vars": [],
            "usb_adb_verified": False,
            "verification_method": None,
            "usb_adb_devices": [],
            "symlink_error": func_err,
            "reason": REASON_UNSAFE_SYMLINK,
        }

    # Method 1: On-device Android USB gadget sysfs state + functions (strictly require "adb")
    if state_err is None and state_raw is not None:
        state_val = state_raw.strip().upper()
        functions = (
            [tok.strip().lower() for tok in func_raw.strip().split(",") if tok.strip()]
            if func_err is None and func_raw is not None
            else []
        )
        if state_val == "CONFIGURED" and func_err is None and "adb" in functions:
            return {
                "safe": True,
                "ssh_detected": False,
                "ssh_env_vars": [],
                "usb_adb_verified": True,
                "verification_method": "sysfs_android_usb",
                "usb_state": state_val,
                "usb_functions": functions,
                "usb_adb_devices": [],
                "reason": "OK",
            }

    # Method 2: Host-side or local `adb devices -l` with explicit usb: transport
    adb_res = command_runner(["adb", "devices", "-l"], 5.0)
    if adb_res.returncode == 0 and not adb_res.timed_out:
        usb_serials = parse_adb_usb_devices(adb_res.stdout)
        if usb_serials:
            return {
                "safe": True,
                "ssh_detected": False,
                "ssh_env_vars": [],
                "usb_adb_verified": True,
                "verification_method": "adb_devices_usb",
                "usb_adb_devices": usb_serials,
                "reason": "OK",
            }

    # Method 3: Android property `getprop sys.usb.state`
    prop_res = command_runner(["getprop", "sys.usb.state"], 3.0)
    if prop_res.returncode == 0 and not prop_res.timed_out:
        props = [tok.strip().lower() for tok in prop_res.stdout.strip().split(",") if tok.strip()]
        if "adb" in props:
            return {
                "safe": True,
                "ssh_detected": False,
                "ssh_env_vars": [],
                "usb_adb_verified": True,
                "verification_method": "getprop_sys_usb_state",
                "usb_functions": props,
                "usb_adb_devices": [],
                "reason": "OK",
            }

    return {
        "safe": False,
        "ssh_detected": False,
        "ssh_env_vars": [],
        "usb_adb_verified": False,
        "verification_method": None,
        "usb_adb_devices": [],
        "reason": REASON_USB_ADB_UNVERIFIED,
    }


def bring_interface_up(
    interface: str,
    *,
    command_runner: CommandRunner = default_command_runner,
    timeout_s: float = 5.0,
) -> Tuple[bool, Optional[str]]:
    """Bring ``interface`` up via ``ip link set <interface> up``."""
    iface = (interface or "").strip()
    if not iface or len(iface.encode("utf-8")) >= 16 or any(ch.isspace() for ch in iface):
        return False, f"invalid_interface:{interface!r}"
    res = command_runner(["ip", "link", "set", iface, "up"], timeout_s)
    if res.timed_out:
        return False, f"iface_up_timeout:{iface}"
    if res.returncode != 0:
        return False, f"iface_up_failed:rc={res.returncode}"
    return True, None


def default_managed_signals() -> Tuple[int, ...]:
    """Return managed termination signals (``SIGINT``, ``SIGTERM``, and optional ``SIGHUP``)."""
    sigs: List[int] = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        sigs.append(signal.SIGHUP)
    return tuple(sigs)


class PrimaSignalGuard:
    """Main-thread signal guard with cleanup ``SIG_IGN`` masking and guaranteed restore.

    Registers ``handler`` for ``SIGINT``, ``SIGTERM``, and (on POSIX platforms)
    ``SIGHUP`` only when ``enabled`` is ``True`` and executing on the main thread.
    During ``finally`` cleanup, ``mask_for_cleanup()`` switches managed signals
    to ``signal.SIG_IGN`` so a second signal cannot abort ``con_mode=0`` recovery
    and restores all saved prior handlers inside an inner ``try/finally`` block.
    """

    def __init__(
        self,
        handler: Callable[[int, Any], Any],
        *,
        enabled: bool = True,
        signals: Optional[Sequence[int]] = None,
    ) -> None:
        self._handler = handler
        self._enabled = bool(enabled)
        self._signals: Tuple[int, ...] = (
            tuple(signals) if signals is not None else default_managed_signals()
        )
        self._saved_handlers: List[Tuple[int, Any]] = []
        self._installed = False

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def active(self) -> bool:
        return self._installed

    @property
    def managed_signals(self) -> Tuple[int, ...]:
        return self._signals

    def install(self) -> bool:
        """Install managed signal handlers if enabled and running on the main thread."""
        if self._installed:
            return True
        if not self._enabled or threading.current_thread() is not threading.main_thread():
            return False

        saved: List[Tuple[int, Any]] = []
        try:
            for sig in self._signals:
                prev = signal.getsignal(sig)
                signal.signal(sig, self._handler)
                saved.append((sig, prev))
        except Exception:
            for sig, prev in reversed(saved):
                if prev is not None:
                    signal.signal(sig, prev)
            raise

        self._saved_handlers = saved
        self._installed = True
        return True

    def mask_signals(self) -> None:
        """Mask all installed managed signals to ``signal.SIG_IGN`` during cleanup."""
        if not self._installed or threading.current_thread() is not threading.main_thread():
            return
        for sig, _prev in self._saved_handlers:
            signal.signal(sig, signal.SIG_IGN)

    def restore(self) -> None:
        """Restore all previously saved signal handlers (idempotent)."""
        if not self._installed:
            return
        saved = list(self._saved_handlers)
        self._saved_handlers.clear()
        self._installed = False
        if threading.current_thread() is not threading.main_thread():
            return
        for sig, prev in saved:
            if prev is not None:
                signal.signal(sig, prev)

    @contextlib.contextmanager
    def mask_for_cleanup(self) -> Iterator[None]:
        """Mask managed signals to ``SIG_IGN`` for cleanup and always restore prior handlers."""
        try:
            self.mask_signals()
            yield
        finally:
            self.restore()

    def __enter__(self) -> "PrimaSignalGuard":
        self.install()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.restore()


__all__ = [
    "CON_MODE_LOCK_FILENAME",
    "CON_MODE_MONITOR",
    "CON_MODE_STA",
    "CommandResult",
    "CommandRunner",
    "DEFAULT_CON_MODE_LOCKFILE",
    "DEFAULT_CON_MODE_PATH",
    "DEFAULT_USB_FUNCTIONS_PATH",
    "DEFAULT_USB_STATE_PATH",
    "DEFAULT_WIFI_INTERFACE",
    "ENV_RUNTIME_ROOT",
    "PrimaSignalGuard",
    "REASON_UNSAFE_SYMLINK",
    "REASON_USB_ADB_UNVERIFIED",
    "REASON_WIFI_TRANSPORT_REFUSED",
    "bring_interface_up",
    "check_transport_safety",
    "default_command_runner",
    "default_con_mode_lockfile",
    "default_managed_signals",
    "detect_wireless_tcp_adb",
    "parse_adb_usb_devices",
    "read_con_mode",
    "read_text_no_symlink",
    "write_con_mode",
    "write_text_no_symlink",
]
