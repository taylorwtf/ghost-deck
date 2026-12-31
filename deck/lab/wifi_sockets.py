"""Shared read-only wpa_supplicant Unix socket resolver for Ghost Deck lab modules.

Probes the vendor control socket path first (/data/vendor/wifi/wpa/sockets/wlan0)
and the legacy chroot mount path second (/data/misc/wifi/sockets/wlan0) using
stat.S_ISSOCK and a zero-write AF_UNIX SOCK_DGRAM connect() liveness check,
without ever invoking mount(), binding a client socket, or creating directories.

Guardrails:
- OFFLINE-FIRST: Python 3 standard library only; zero network calls.
- ZERO-MOCK: Only reports paths that exist as live Unix domain sockets.
- ISOLATED: Read-only filesystem inspection; never touches rf.db or mounts.
"""

from __future__ import annotations

import os
import socket
import stat
from typing import Callable, Optional, Sequence, Tuple

DEFAULT_VENDOR_WPA_SOCK = "/data/vendor/wifi/wpa/sockets/wlan0"
DEFAULT_LEGACY_WPA_SOCK = "/data/misc/wifi/sockets/wlan0"
DEFAULT_WPA_SOCK_CANDIDATES: Tuple[str, ...] = (
    DEFAULT_VENDOR_WPA_SOCK,
    DEFAULT_LEGACY_WPA_SOCK,
)


def is_unix_socket(path: str) -> bool:
    """Read-only check that ``path`` exists as a Unix domain socket via ``stat.S_ISSOCK``."""
    if not path:
        return False
    try:
        st = os.stat(path)
        return stat.S_ISSOCK(st.st_mode)
    except OSError:
        return False


def is_live_unix_socket(path: str) -> bool:
    """Read-only liveness check for a ``SOCK_DGRAM`` Unix domain socket.

    Verifies ``stat.S_ISSOCK`` and performs an unbound ``AF_UNIX`` ``SOCK_DGRAM``
    ``connect()`` probe without creating any temporary socket file on disk.
    """
    if not is_unix_socket(path):
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as probe:
            probe.connect(path)
        return True
    except OSError:
        return False


def candidate_wpa_sockets(
    sock_path: Optional[str] = None,
    candidates: Sequence[str] = DEFAULT_WPA_SOCK_CANDIDATES,
) -> Tuple[str, ...]:
    """Return ordered candidate socket paths to probe.

    When ``sock_path`` is explicitly provided (non-empty), returns ``(sock_path,)``
    so explicit ``--sock`` overrides are honored strictly. Otherwise returns the
    vendor-first candidate sequence.
    """
    if sock_path:
        return (sock_path,)
    return tuple(candidates)


def resolve_wpa_socket(
    sock_path: Optional[str] = None,
    candidates: Sequence[str] = DEFAULT_WPA_SOCK_CANDIDATES,
    verifier: Callable[[str], bool] = is_live_unix_socket,
) -> Optional[str]:
    """Resolve the first available live Unix domain socket without mounting or mkdir.

    Returns the resolved socket path if found, or ``None`` if no candidate passes
    ``verifier`` (which defaults to ``is_live_unix_socket``).
    """
    for candidate in candidate_wpa_sockets(sock_path, candidates=candidates):
        if verifier(candidate):
            return candidate
    return None
