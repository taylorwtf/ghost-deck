"""CLI module entrypoint for ``python3 -m deck.lab.net_mesh_probe``."""

from __future__ import annotations

import sys

from .probe import main

if __name__ == "__main__":
    sys.exit(main())
