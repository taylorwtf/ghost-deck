"""Backward-compatibility re-export shim for ``deck.wifi_sockets``.

The canonical read-only wpa_supplicant Unix socket resolver now lives at
``deck/wifi_sockets.py``. Existing ``deck/lab/`` consumers may continue
importing ``deck.lab.wifi_sockets`` (or ``wifi_sockets`` when executed
directly from ``deck/lab/``) transparently.
"""

from __future__ import annotations

import os
import sys

try:
    from deck import wifi_sockets as _canonical
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _repo_root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from deck import wifi_sockets as _canonical

from deck.wifi_sockets import (
    DEFAULT_LEGACY_WPA_SOCK,
    DEFAULT_VENDOR_WPA_SOCK,
    DEFAULT_WPA_SOCK_CANDIDATES,
    candidate_wpa_sockets,
    is_unix_socket,
    resolve_wpa_socket,
    wpa_client_socket_dir,
)

__all__ = list(_canonical.__all__)
