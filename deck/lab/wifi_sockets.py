"""Shared read-only wpa_supplicant Unix socket resolver for Ghost Deck lab modules.

Probes the vendor control socket path first (/data/vendor/wifi/wpa/sockets/wlan0)
and the legacy chroot mount path second (/data/misc/wifi/sockets/wlan0) using
stat.S_ISSOCK, without ever invoking mount() or creating directories.

Guardrails:
- OFFLINE-FIRST: Python 3 standard library only; zero network calls.
- ZERO-MOCK: Only reports paths that exist as real Unix domain sockets.
- ISOLATED: Read-only filesystem inspection; never touches rf.db or mounts.
"""

from __future__ import annotations

import os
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
    verifier: Callable[[str], bool] = is_unix_socket,
) -> Optional[str]:
    """Resolve the first available Unix domain socket without mounting or mkdir.

    Returns the resolved socket path if found, or ``None`` if no candidate exists
    as a Unix socket.
    """
    for candidate in candidate_wpa_sockets(sock_path, candidates=candidates):
        if verifier(candidate):
            return candidate
    return None
