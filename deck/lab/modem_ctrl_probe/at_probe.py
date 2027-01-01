"""Stage 2 read-only AT serial probe with strict allowlist and bounded select I/O.

Operating rules:
- Strict read-only allowlist: ``AT``, ``ATI``, ``AT+CGMR``, ``AT+CSQ``, ``AT+CFUN?``.
  Any mutating, chained, or unknown AT command raises ``ValueError``.
- Non-blocking open: ``os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK`` + best-effort raw TTY.
- Bounded timeout: every query is capped at ``timeout`` seconds (default 1.5s) via
  ``select.select``.
- ZERO-MOCK: Only reports values parsed from live bytes; never fabricates RSSI or
  firmware strings.
"""

from __future__ import annotations

import errno
import os
import re
import select
import termios
import threading
import time
import tty
from typing import Dict, List, Optional, Sequence, Tuple

from . import (
    DEFAULT_AT_TIMEOUT,
    READONLY_AT_ALLOWLIST,
    READONLY_AT_COMMANDS,
    STANDBY_NODE_ABSENT,
    STANDBY_NODE_BUSY,
    STANDBY_PERMISSION_DENIED,
    STANDBY_UNSUPPORTED,
)

_CSQ_RE = re.compile(r"\+CSQ:\s*(\d+)\s*,\s*(\d+)")
_CFUN_RE = re.compile(r"\+CFUN:\s*(\d+)")
_AT_URC_PREFIX_RE = re.compile(r"^[+^][A-Z0-9_]+\s*:")
_CGMR_PREFIX_RE = re.compile(r"^\+CGMR\s*:")
_AT_ERROR_EXACT = frozenset(
    {
        "ERROR",
        "+CME ERROR",
        "+CMS ERROR",
        "NO CARRIER",
        "BUSY",
        "NO DIALTONE",
        "NO ANSWER",
    }
)
_AT_ERROR_PREFIXES = ("+CME ERROR:", "+CMS ERROR:")


def validate_at_command(command: str) -> str:
    """Validate that a single AT command is strictly in the read-only allowlist.

    Rejects empty strings, embedded CR/LF, semicolon command chaining, write/set
    commands (e.g. ``AT+CFUN=``, ``AT+COPS=``, ``AT$QCNV``), and any command outside
    ``READONLY_AT_ALLOWLIST`` with ``ValueError``.
    """
    if not isinstance(command, str):
        raise ValueError(f"AT command must be a string, got {type(command).__name__}")
    if "\r" in command or "\n" in command or "\x00" in command:
        raise ValueError(f"Control characters forbidden in AT command: {command!r}")
    normalized = command.strip().upper()
    if ";" in normalized:
        raise ValueError(f"Chained AT commands forbidden: {command!r}")
    if normalized not in READONLY_AT_ALLOWLIST:
        raise ValueError(
            f"AT command {command!r} is not in strict read-only allowlist "
            f"{sorted(READONLY_AT_ALLOWLIST)}"
        )
    return normalized


def validate_at_commands(commands: Sequence[str]) -> List[str]:
    """Validate a sequence of AT commands against the strict read-only allowlist."""
    return [validate_at_command(cmd) for cmd in commands]


def _is_at_error_line(line: str) -> bool:
    """Return True if a single AT response line is a terminal error response."""
    normalized = line.strip().upper()
    return normalized in _AT_ERROR_EXACT or normalized.startswith(_AT_ERROR_PREFIXES)


def _is_terminal_at_response(buf: bytes) -> bool:
    """Check whether ``buf`` contains a complete AT response terminator."""
    text = buf.decode("utf-8", "replace")
    for raw_line in text.replace("\r", "\n").split("\n"):
        normalized = raw_line.strip().upper()
        if not normalized:
            continue
        if normalized == "OK" or _is_at_error_line(normalized):
            return True
    return False


def _flush_rx_buffer(fd: int) -> None:
    """Discard unread RX bytes before writing an AT command.

    Uses ``termios.tcflush(fd, termios.TCIFLUSH)`` for TTY descriptors and falls
    back to a bounded non-blocking read drain for non-TTY descriptors (pipes/sockets).
    """
    try:
        termios.tcflush(fd, termios.TCIFLUSH)
        return
    except (termios.error, OSError):
        pass

    try:
        for _ in range(64):
            readable, _, _ = select.select([fd], [], [], 0)
            if not readable:
                break
            chunk = os.read(fd, 1024)
            if not chunk:
                break
    except (BlockingIOError, OSError, ValueError):
        pass


def _write_all_nonblocking(
    fd: int,
    data: bytes,
    deadline: float,
    stop_event: Optional[threading.Event] = None,
) -> None:
    """Write all bytes to a non-blocking fd before ``deadline`` using ``select``."""
    view = memoryview(data)
    written = 0
    while written < len(data):
        if stop_event is not None and stop_event.is_set():
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Timed out waiting to write AT command")
        _, writable, _ = select.select([], [fd], [], min(0.15, remaining))
        if not writable:
            continue
        try:
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError(errno.EIO, "Short zero-byte write on serial fd")
            written += n
        except BlockingIOError:
            continue


def send_at_command_fd(
    fd: int,
    command: str,
    timeout: float = DEFAULT_AT_TIMEOUT,
    stop_event: Optional[threading.Event] = None,
) -> Tuple[bytes, bool]:
    """Send one validated read-only AT command over ``fd`` with a bounded timeout.

    Returns ``(raw_bytes, timed_out)``. Raises ``ValueError`` if ``command`` is not
    in the strict read-only allowlist.
    """
    validated = validate_at_command(command)
    deadline = time.monotonic() + max(0.05, float(timeout))
    payload = (validated + "\r\n").encode("ascii")

    _flush_rx_buffer(fd)

    try:
        _write_all_nonblocking(fd, payload, deadline, stop_event=stop_event)
    except TimeoutError:
        return b"", True

    buf = bytearray()
    while True:
        if stop_event is not None and stop_event.is_set():
            return bytes(buf), False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return bytes(buf), True
        readable, _, _ = select.select([fd], [], [], min(0.15, remaining))
        if not readable:
            continue
        try:
            chunk = os.read(fd, 1024)
        except BlockingIOError:
            continue
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                continue
            raise
        if not chunk:
            # Peer closed / EOF
            return bytes(buf), False
        buf.extend(chunk)
        if _is_terminal_at_response(bytes(buf)):
            return bytes(buf), False


def _is_unsolicited_result_code(line: str, command: str) -> bool:
    """Return True if a firmware response line is an unsolicited status prefix."""
    normalized = line.strip().upper()
    if not _AT_URC_PREFIX_RE.match(normalized):
        return False
    if command.upper() == "AT+CGMR" and _CGMR_PREFIX_RE.match(normalized):
        return False
    return True


def _extract_ok_payload_lines(text: str, command: str) -> Optional[List[str]]:
    """Return payload lines preceding ``OK`` only when ``OK`` appears with no prior error."""
    if not text:
        return None
    cmd_upper = command.strip().upper()
    payload: List[str] = []
    for raw_line in text.replace("\r", "\n").split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        normalized = line.upper()
        if _is_at_error_line(normalized):
            return None
        if normalized == "OK":
            return payload
        if normalized == cmd_upper:
            continue
        payload.append(line)
    return None


def parse_at_responses(responses: Dict[str, str]) -> Dict[str, object]:
    """Parse verified telemetry from raw AT command responses (ZERO-MOCK)."""
    at_ok = _extract_ok_payload_lines(responses.get("AT", ""), "AT") is not None
    firmware_lines: List[str] = []
    msm8953_present = False
    mpss_present = False
    csq_rssi_raw: Optional[int] = None
    csq_ber_raw: Optional[int] = None
    csq_rssi_dbm: Optional[int] = None
    cfun_mode: Optional[int] = None

    for key in ("ATI", "AT+CGMR"):
        payload_lines = _extract_ok_payload_lines(responses.get(key, ""), key)
        if payload_lines is None:
            continue
        for line in payload_lines:
            if _is_unsolicited_result_code(line, key):
                continue
            normalized = line.upper()
            firmware_lines.append(line)
            if "MSM8953" in normalized:
                msm8953_present = True
            if "MPSS" in normalized:
                mpss_present = True

    csq_lines = _extract_ok_payload_lines(responses.get("AT+CSQ", ""), "AT+CSQ")
    if csq_lines is not None:
        csq_match = _CSQ_RE.search("\n".join(csq_lines))
        if csq_match:
            rssi_val = int(csq_match.group(1))
            ber_val = int(csq_match.group(2))
            csq_rssi_raw = rssi_val
            csq_ber_raw = ber_val
            # 3GPP TS 27.007: 0..31 maps to -113..-51 dBm; 99 means unknown/unmeasurable.
            if 0 <= rssi_val <= 31:
                csq_rssi_dbm = -113 + (2 * rssi_val)

    cfun_lines = _extract_ok_payload_lines(responses.get("AT+CFUN?", ""), "AT+CFUN?")
    if cfun_lines is not None:
        cfun_match = _CFUN_RE.search("\n".join(cfun_lines))
        if cfun_match:
            cfun_mode = int(cfun_match.group(1))

    verified = bool(
        at_ok
        and (
            msm8953_present
            or mpss_present
            or firmware_lines
            or csq_rssi_dbm is not None
            or cfun_mode is not None
        )
    )

    return {
        "verified": verified,
        "at_ok": at_ok,
        "msm8953_present": msm8953_present,
        "mpss_present": mpss_present,
        "firmware_lines": firmware_lines[:8],
        "csq_rssi_raw": csq_rssi_raw,
        "csq_ber_raw": csq_ber_raw,
        "csq_rssi_dbm": csq_rssi_dbm,
        "cfun_mode": cfun_mode,
    }


def _errno_to_standby(err: int) -> str:
    if err in (errno.EACCES, errno.EPERM):
        return STANDBY_PERMISSION_DENIED
    if err in (errno.ENOENT, errno.ENXIO, errno.ENODEV):
        return STANDBY_NODE_ABSENT
    if err == errno.EBUSY:
        return STANDBY_NODE_BUSY
    return STANDBY_UNSUPPORTED


def probe_at_fd(
    fd: int,
    commands: Sequence[str] = READONLY_AT_COMMANDS,
    timeout: float = DEFAULT_AT_TIMEOUT,
    stop_event: Optional[threading.Event] = None,
) -> Dict[str, object]:
    """Run validated read-only AT queries against an already-open non-blocking fd."""
    validated = validate_at_commands(commands)

    # Best-effort raw TTY configuration; save and restore original attributes in finally.
    # Non-TTY fds (e.g., pipes/sockets in tests) are ok.
    orig_termios = None
    try:
        orig_termios = termios.tcgetattr(fd)
        tty.setraw(fd)
    except (termios.error, OSError):
        pass

    commands_attempted: List[str] = []
    raw_excerpts: Dict[str, str] = {}
    timeouts: List[str] = []
    io_error: Optional[str] = None
    io_standby: Optional[str] = None

    try:
        for cmd in validated:
            if stop_event is not None and stop_event.is_set():
                break
            commands_attempted.append(cmd)
            try:
                raw_bytes, timed_out = send_at_command_fd(
                    fd, cmd, timeout=timeout, stop_event=stop_event
                )
                text = raw_bytes.decode("utf-8", "replace").strip()
                raw_excerpts[cmd] = text[:512]
                if timed_out:
                    timeouts.append(cmd)
                    if cmd == "AT":
                        break
            except OSError as exc:
                io_error = exc.strerror or str(exc)
                io_standby = _errno_to_standby(exc.errno or errno.EIO)
                break
    finally:
        if orig_termios is not None:
            try:
                termios.tcsetattr(fd, termios.TCSANOW, orig_termios)
            except (termios.error, OSError):
                pass

    parsed = parse_at_responses(raw_excerpts)
    if parsed["verified"]:
        status = "VERIFIED"
    elif io_standby is not None:
        status = io_standby
    else:
        status = STANDBY_UNSUPPORTED

    return {
        "protocol": "AT",
        "status": status,
        "commands_attempted": commands_attempted,
        "timed_out_commands": timeouts,
        "io_error": io_error,
        "raw_excerpts": raw_excerpts,
        "parsed_telemetry": parsed,
        "client_ids_released": [],
    }


def probe_at_serial_node(
    path: str,
    commands: Sequence[str] = READONLY_AT_COMMANDS,
    timeout: float = DEFAULT_AT_TIMEOUT,
    stop_event: Optional[threading.Event] = None,
) -> Dict[str, object]:
    """Open an uncontested serial node with ``O_RDWR | O_NOCTTY | O_NONBLOCK`` and probe AT."""
    # Validate allowlist up front before touching any file descriptor.
    validated = validate_at_commands(commands)

    fd: Optional[int] = None
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    except OSError as exc:
        standby = _errno_to_standby(exc.errno or errno.EIO)
        return {
            "path": path,
            "protocol": "AT",
            "status": standby,
            "commands_attempted": [],
            "timed_out_commands": [],
            "io_error": exc.strerror or str(exc),
            "raw_excerpts": {},
            "parsed_telemetry": parse_at_responses({}),
            "client_ids_released": [],
        }

    try:
        result = probe_at_fd(
            fd,
            commands=validated,
            timeout=timeout,
            stop_event=stop_event,
        )
        result["path"] = path
        return result
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
