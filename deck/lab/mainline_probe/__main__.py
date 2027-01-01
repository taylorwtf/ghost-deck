"""CLI module entrypoint for ``python3 -m deck.lab.mainline_probe``.

Supports ``status``, ``validate``, ``ram-boot``, ``parity``, ``matrix``, and
the double-gated ``capture-all`` live ADB/fastboot orchestrator.
"""

from __future__ import annotations

import sys

from .probe import main

if __name__ == "__main__":
    sys.exit(main())
