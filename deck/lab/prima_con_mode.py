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
- SELF-HEALING: Provides shared ``ip link set dev <iface> up`` restoration so
  returning to ``con_mode=0`` restores STA connectivity.
"""

from __future__ import annotations

import argparse
import dataclasses
import errno
import os
import re
import stat
import subprocess
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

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
IFNAMSIZ = 16
MAX_INTERFACE_NAME_BYTES = IFNAMSIZ - 1

CON_MODE_STA = 0
CON_MODE_MONITOR = 4

CON_MODE_LOCK_FILENAME = "prima_con_mode.lock"

REASON_WIFI_TRANSPORT_REFUSED = "REFUSED_WIFI_TRANSPORT"
REASON_USB_ADB_UNVERIFIED = "REFUSED_USB_ADB_UNVERIFIED"
REASON_UNSAFE_SYMLINK = "STANDBY_UNSAFE_SYMLINK"

_SSH_ENV_VARS: Tuple[str, ...] = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")
_MDNS_ADB_SERVICE_RE = re.compile(
    r"(?:^|\.)_adb(?:-tls-(?:connect|pairing))?\._tcp(?:\.local)?\.?$",
    re.IGNORECASE,
)
_BRACKETED_IPV6_PORT_RE = re.compile(r"^\[[0-9a-fA-F:.]+(?:%[^\]\s]+)?\]:\d+$")
_BARE_TCP_SERIAL_RE = re.compile(r"^[0-9a-fA-F.:]+:\d+$")
_HOST_PORT_SERIAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*:\d+$")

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
    """Read UTF-8 text from an existing regular file without following symlinks or blocking."""
    p_str = os.fspath(path)
    try:
        pre_st = os.lstat(p_str)
    except FileNotFoundError:
        return None, f"MISSING_FILE:{p_str}"
    except OSError as exc:
        return None, f"OPEN_ERROR:{exc.errno}:{p_str}"
    if stat.S_ISLNK(pre_st.st_mode):
        return None, f"UNSAFE_SYMLINK:{p_str}"
    if not stat.S_ISREG(pre_st.st_mode):
        return None, f"NOT_REGULAR_FILE:{p_str}"

    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK

    try:
        fd = os.open(p_str, flags)
    except OSError as exc:
        if exc.errno in (errno.EISDIR, errno.ENXIO):
            return None, f"NOT_REGULAR_FILE:{p_str}"
        return None, f"OPEN_ERROR:{exc.errno}:{p_str}"

    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, f"NOT_REGULAR_FILE:{p_str}"
        fh = os.fdopen(fd, "rb")
        fd_owned = False
        with fh:
            return fh.read().decode("utf-8", errors="replace"), None
    except OSError as exc:
        return None, f"READ_ERROR:{exc.errno}:{p_str}"
    finally:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass


def write_text_no_symlink(path: PathLike, content: str) -> Optional[str]:
    """Write ASCII text to an existing regular file without following symlinks or blocking."""
    p_str = os.fspath(path)
    try:
        pre_st = os.lstat(p_str)
    except FileNotFoundError:
        return f"MISSING_FILE:{p_str}"
    except OSError as exc:
        return f"OPEN_ERROR:{exc.errno}:{p_str}"
    if stat.S_ISLNK(pre_st.st_mode):
        return f"UNSAFE_SYMLINK:{p_str}"
    if not stat.S_ISREG(pre_st.st_mode):
        return f"NOT_REGULAR_FILE:{p_str}"

    flags = os.O_WRONLY | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK

    try:
        fd = os.open(p_str, flags)
    except OSError as exc:
        if exc.errno in (errno.EISDIR, errno.ENXIO):
            return f"NOT_REGULAR_FILE:{p_str}"
        return f"OPEN_ERROR:{exc.errno}:{p_str}"

    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return f"NOT_REGULAR_FILE:{p_str}"
        fh = os.fdopen(fd, "wb")
        fd_owned = False
        with fh:
            fh.write(content.encode("ascii"))
            fh.flush()
    except OSError as exc:
        return f"WRITE_ERROR:{exc.errno}:{p_str}"
    finally:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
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


def is_wireless_adb_serial(serial: str) -> bool:
    """Return True if ``serial`` represents a wireless/network ADB transport target.

    Matches Android 11+ Wireless Debugging mDNS TLS serials (``_adb-tls-connect._tcp``,
    ``_adb-tls-pairing._tcp``, ``_adb._tcp`` with optional ``.local``/trailing dot, or
    ``adb-`` prefix), ``hostname:port`` targets, bare IPv4/IPv6 ``host:port`` targets,
    and bracketed IPv6 ``[...]:port`` targets (including optional ``%zone`` IDs).
    """
    cand = (serial or "").strip()
    if not cand:
        return False
    lower = cand.lower()
    if lower.startswith("adb-") or _MDNS_ADB_SERVICE_RE.search(lower):
        return True
    if _BRACKETED_IPV6_PORT_RE.match(cand):
        return True
    if _BARE_TCP_SERIAL_RE.match(cand) or _HOST_PORT_SERIAL_RE.match(cand):
        return True
    return False


def parse_adb_online_devices(stdout: str) -> List[str]:
    """Return list of all online (state == ``device``) ADB serials from ``adb devices -l`` output."""
    online_serials: List[str] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("List of devices"):
            continue
        parts = line.split()
        if len(parts) < 2 or parts[1] != "device":
            continue
        online_serials.append(parts[0])
    return online_serials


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
        if is_wireless_adb_serial(serial):
            # Wireless ADB over TCP/IP or mDNS TLS drops when wlan0 enters monitor mode.
            continue
        if any(tok.startswith("usb:") for tok in parts[2:]):
            usb_serials.append(serial)
    return usb_serials


def _unverified_getprop_result(prop: str, res: CommandResult) -> Dict[str, Any]:
    """Build a fail-closed result when ``getprop`` times out or fails with an error."""
    stderr_summary = (res.stderr or "").strip()
    if res.timed_out:
        error = f"GETPROP_TIMEOUT:{prop}"
    elif stderr_summary:
        error = stderr_summary
    else:
        error = f"GETPROP_EXIT:{res.returncode}"
    return {
        "tcp_adb_detected": False,
        "tcp_adb_unverified": True,
        "tcp_adb_source": prop,
        "getprop_timed_out": bool(res.timed_out),
        "getprop_returncode": res.returncode,
        "getprop_error": error,
    }


def detect_wireless_tcp_adb(
    env: Mapping[str, str],
    command_runner: CommandRunner = default_command_runner,
) -> Optional[Dict[str, Any]]:
    """Detect wireless TCP/TLS/mDNS ADB via ``ANDROID_SERIAL`` or Android ADB system properties.

    Inspects ``ANDROID_SERIAL``, ``service.adb.tcp.port``, ``persist.adb.tcp.port``,
    Android 11+ TLS ``service.adb.tls.port``, and ``persist.adb.tls_server.enable``.
    Fails closed immediately if any ``getprop`` call times out or exits with a code
    other than ``0`` or ``127`` (missing ``getprop`` binary).
    """
    android_serial = env.get("ANDROID_SERIAL", "").strip()
    if android_serial and is_wireless_adb_serial(android_serial):
        return {
            "tcp_adb_detected": True,
            "tcp_adb_source": "android_serial",
            "android_serial": android_serial,
        }

    for prop in ("service.adb.tcp.port", "persist.adb.tcp.port", "service.adb.tls.port"):
        tcp_port_res = command_runner(["getprop", prop], 3.0)
        if tcp_port_res.timed_out or tcp_port_res.returncode not in (0, 127):
            return _unverified_getprop_result(prop, tcp_port_res)
        if tcp_port_res.returncode == 0:
            raw_port = tcp_port_res.stdout.strip()
            if raw_port:
                try:
                    port_val = int(raw_port, 10)
                except ValueError:
                    port_val = 0
                if port_val > 0:
                    return {
                        "tcp_adb_detected": True,
                        "tcp_adb_source": prop,
                        "adb_tcp_port": port_val,
                    }

    tls_enable_res = command_runner(["getprop", "persist.adb.tls_server.enable"], 3.0)
    if tls_enable_res.timed_out or tls_enable_res.returncode not in (0, 127):
        return _unverified_getprop_result("persist.adb.tls_server.enable", tls_enable_res)
    if tls_enable_res.returncode == 0:
        if tls_enable_res.stdout.strip().lower() in {"1", "true"}:
            return {
                "tcp_adb_detected": True,
                "tcp_adb_source": "persist.adb.tls_server.enable",
                "adb_tls_enabled": True,
            }
    return None


def check_transport_safety(
    *,
    env: Mapping[str, str],
    usb_state_path: PathLike = Path(DEFAULT_USB_STATE_PATH),
    usb_functions_path: PathLike = Path(DEFAULT_USB_FUNCTIONS_PATH),
    command_runner: CommandRunner = default_command_runner,
) -> Dict[str, Any]:
    """Verify session is NOT over Wi-Fi SSH or wireless TCP/TLS ADB and USB ADB is active."""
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
    functions = (
        [tok.strip().lower() for tok in func_raw.strip().split(",") if tok.strip()]
        if func_err is None and func_raw is not None
        else []
    )
    if state_err is None and state_raw is not None:
        state_val = state_raw.strip().upper()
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
        return {
            "safe": False,
            "ssh_detected": False,
            "ssh_env_vars": [],
            "usb_adb_verified": False,
            "verification_method": None,
            "usb_state": state_val,
            "usb_functions": functions,
            "usb_adb_devices": [],
            "reason": REASON_USB_ADB_UNVERIFIED,
        }

    if func_err is None and func_raw is not None and "adb" not in functions:
        return {
            "safe": False,
            "ssh_detected": False,
            "ssh_env_vars": [],
            "usb_adb_verified": False,
            "verification_method": None,
            "usb_state": None,
            "usb_functions": functions,
            "usb_adb_devices": [],
            "reason": REASON_USB_ADB_UNVERIFIED,
        }

    # Method 2: Host-side or local `adb devices -l` with explicit usb: transport
    android_serial = env.get("ANDROID_SERIAL", "").strip()
    adb_res = command_runner(["adb", "devices", "-l"], 5.0)
    if adb_res.returncode == 0 and not adb_res.timed_out:
        online_serials = parse_adb_online_devices(adb_res.stdout)
        usb_serials = parse_adb_usb_devices(adb_res.stdout)
        if android_serial:
            if android_serial in usb_serials:
                return {
                    "safe": True,
                    "ssh_detected": False,
                    "ssh_env_vars": [],
                    "usb_adb_verified": True,
                    "verification_method": "adb_devices_usb",
                    "usb_adb_devices": usb_serials,
                    "android_serial": android_serial,
                    "reason": "OK",
                }
        elif len(online_serials) == 1 and online_serials[0] in usb_serials:
            return {
                "safe": True,
                "ssh_detected": False,
                "ssh_env_vars": [],
                "usb_adb_verified": True,
                "verification_method": "adb_devices_usb",
                "usb_adb_devices": usb_serials,
                "reason": "OK",
            }
        return {
            "safe": False,
            "ssh_detected": False,
            "ssh_env_vars": [],
            "usb_adb_verified": False,
            "verification_method": None,
            "usb_adb_devices": usb_serials,
            "adb_online_devices": online_serials,
            **({"android_serial": android_serial} if android_serial else {}),
            "reason": REASON_USB_ADB_UNVERIFIED,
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


def validate_interface_name(interface: Any, name: str = "interface") -> str:
    """Validate a Linux network interface name against ``IFNAMSIZ`` and safety rules.

    Enforces:
    - ``str`` type and 1 to 15 UTF-8 bytes (Linux ``IFNAMSIZ`` is 16 incl. NUL).
    - Rejects empty strings, whitespace, ``.``, ``..``, ``/``, ``\\``, NUL bytes,
      control characters, and leading ``-`` (CLI option injection).
    """
    if not isinstance(interface, str):
        raise ValueError(f"Invalid {name}: expected str, got {type(interface).__name__}")
    if not interface:
        raise ValueError(f"Invalid {name}: interface name must not be empty")
    if interface in (".", ".."):
        raise ValueError(f"Invalid {name}: path traversal segment {interface!r} is not allowed")
    if interface.startswith("-"):
        raise ValueError(f"Invalid {name}: leading '-' is not allowed in {interface!r}")
    if "/" in interface or "\\" in interface:
        raise ValueError(f"Invalid {name}: path separators are not allowed in {interface!r}")
    for ch in interface:
        code = ord(ch)
        if code == 0 or code < 0x20 or code == 0x7F or ch.isspace() or unicodedata.category(ch).startswith("C"):
            raise ValueError(
                f"Invalid {name}: whitespace or control characters are not allowed in {interface!r}"
            )
    try:
        encoded = interface.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"Invalid {name}: invalid UTF-8 in {interface!r}") from exc
    if len(encoded) > MAX_INTERFACE_NAME_BYTES:
        raise ValueError(
            f"Invalid {name}: UTF-8 byte length {len(encoded)} exceeds "
            f"Linux IFNAMSIZ limit ({MAX_INTERFACE_NAME_BYTES} bytes) for {interface!r}"
        )
    return interface


def argparse_interface_name(raw: str) -> str:
    """argparse ``type=`` converter enforcing ``validate_interface_name``."""
    try:
        return validate_interface_name(raw, name="interface")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def sysfs_iface_type_path(sys_net_root: PathLike, interface: str) -> Path:
    """Return validated ``<sys_net_root>/<interface>/type`` confirmed inside ``sys_net_root``.

    Uses lexical path normalization rather than symlink resolution so real Linux
    ``/sys/class/net/<iface>`` device symlinks remain supported while symlinked
    ``type`` files continue to be rejected by ``read_text_no_symlink()``.
    """
    iface = validate_interface_name(interface)
    root_str = os.fspath(sys_net_root)
    if not root_str or "\x00" in root_str:
        raise ValueError(f"Invalid sys_net_root: {sys_net_root!r}")
    root_abs = Path(os.path.abspath(root_str))
    candidate = Path(os.path.abspath(os.path.join(os.fspath(root_abs), iface, "type")))
    try:
        rel = candidate.relative_to(root_abs)
    except ValueError as exc:
        raise ValueError(
            f"Interface sysfs path escapes sys_net_root {root_abs}: {candidate}"
        ) from exc
    if rel.parts != (iface, "type"):
        raise ValueError(
            f"Interface sysfs path escapes sys_net_root {root_abs}: {candidate}"
        )
    return candidate


def bring_interface_up(
    interface: str,
    *,
    command_runner: CommandRunner = default_command_runner,
    timeout_s: float = 5.0,
    retry_timeout_s: float = 0.0,
    retry_poll_s: float = 0.05,
) -> Tuple[bool, Optional[str]]:
    """Bring ``interface`` up via ``ip link set dev <interface> up``.

    When ``retry_timeout_s > 0``, retries transient non-zero exit codes (such
    as transient ``ENODEV`` during driver mode transitions) until the timeout
    expires, while returning immediately on invalid interface names, command
    timeouts, or ``returncode == 127`` (``NOT_FOUND``). Defaults to single-shot
    behavior (``retry_timeout_s=0.0``).
    """
    try:
        iface = validate_interface_name(interface)
    except ValueError:
        return False, f"invalid_interface:{interface!r}"

    retry_window_s = max(0.0, float(retry_timeout_s))
    poll_s = max(0.001, float(retry_poll_s))
    deadline = time.monotonic() + retry_window_s

    while True:
        res = command_runner(["ip", "link", "set", "dev", iface, "up"], timeout_s)
        if res.timed_out:
            return False, f"iface_up_timeout:{iface}"
        if res.returncode == 0:
            return True, None
        last_error = f"iface_up_failed:rc={res.returncode}"
        if res.returncode == 127:
            return False, last_error
        remaining = deadline - time.monotonic()
        if retry_window_s <= 0.0 or remaining <= 0.0:
            return False, last_error
        time.sleep(min(poll_s, remaining))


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
    "IFNAMSIZ",
    "MAX_INTERFACE_NAME_BYTES",
    "REASON_UNSAFE_SYMLINK",
    "REASON_USB_ADB_UNVERIFIED",
    "REASON_WIFI_TRANSPORT_REFUSED",
    "argparse_interface_name",
    "bring_interface_up",
    "check_transport_safety",
    "default_command_runner",
    "default_con_mode_lockfile",
    "detect_wireless_tcp_adb",
    "is_wireless_adb_serial",
    "parse_adb_online_devices",
    "parse_adb_usb_devices",
    "read_con_mode",
    "read_text_no_symlink",
    "sysfs_iface_type_path",
    "validate_interface_name",
    "write_con_mode",
    "write_text_no_symlink",
]
