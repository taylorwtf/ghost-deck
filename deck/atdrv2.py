#!/usr/bin/env python3
"""Legacy `/dev/at_usb0` entrypoint delegated to `deck.lab.modem_ctrl_probe`.

All safety guards (opt-in gating, exclusive non-blocking `flock` with
`O_NOFOLLOW`, `/proc/<pid>/fd` holder scanning, strict read-only AT allowlist,
RX buffer flushing, TTY attribute save/restore, and guaranteed descriptor
cleanup) are enforced by `deck.lab.modem_ctrl_probe`.
"""

from __future__ import annotations

import os
import sys
from typing import Optional, Sequence, Tuple

DEFAULT_AT_DEVICE = "/dev/at_usb0"
DEFAULT_SMD_GLOBS: Tuple[str, ...] = (DEFAULT_AT_DEVICE,)


def _ensure_repo_root_on_sys_path() -> str:
    """Ensure the repository root is on `sys.path` for direct script execution."""
    repo_root = os.path.dirname(
        os.path.dirname(os.path.realpath(os.path.abspath(__file__)))
    )
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    return repo_root


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run the guarded AT probe targeting `/dev/at_usb0` by default."""
    _ensure_repo_root_on_sys_path()
    from deck.lab.modem_ctrl_probe import probe

    return probe.main(
        argv,
        default_smd_globs=DEFAULT_SMD_GLOBS,
        default_qmux_socket_globs=(),
    )


if __name__ == "__main__":
    sys.exit(main())
