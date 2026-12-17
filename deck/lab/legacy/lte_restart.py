#!/usr/bin/env python3
"""QUARANTINED LEGACY PROBE — lte_restart.py

Previously sent SIGKILL to supervised lte_watch.py, qcsuper, and lte_decode.py
processes. Fails closed to preserve SELF-HEALING supervision.
"""
import os
import sys

_LAB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _LAB_DIR not in sys.path:
    sys.path.insert(0, _LAB_DIR)

import lab_guard  # noqa: E402


def main() -> int:
    lab_guard.guard_legacy_script(
        script_name="deck/lab/legacy/lte_restart.py",
        reason=(
            "Legacy script sends SIGKILL to supervised lte_watch.py, qcsuper, and "
            "lte_decode.py daemons instead of using the safe lifecycle controller."
        ),
        alternative="python3 /root/deck/deck_cycle.py",
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
