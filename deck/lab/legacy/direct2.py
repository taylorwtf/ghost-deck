#!/usr/bin/env python3
"""QUARANTINED LEGACY PROBE — direct2.py

Previously sent SIGKILL to live lte_watch.py / qcsuper processes and opened
single-open /dev/diag directly, fighting deck_supervisor.py and causing
zero-byte QCSuper ring windows. Fails closed to protect production daemons.
"""
import os
import sys

_LAB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _LAB_DIR not in sys.path:
    sys.path.insert(0, _LAB_DIR)

import lab_guard  # noqa: E402


def main() -> int:
    lab_guard.guard_legacy_script(
        script_name="deck/lab/legacy/direct2.py",
        reason=(
            "Legacy probe sends SIGKILL to supervised lte_watch.py/qcsuper daemons "
            "and opens single-open /dev/diag directly, causing zero-byte ring windows."
        ),
        alternative="python3 /root/deck/lab/audit/passive_audit.py",
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
