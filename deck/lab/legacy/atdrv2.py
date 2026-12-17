#!/usr/bin/env python3
"""QUARANTINED LEGACY PROBE — atdrv2.py

Previously opened /dev/at_usb0 directly and issued raw AT commands to the live
modem without lab isolation. Fails closed to prevent modem contention.
"""
import os
import sys

_LAB_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _LAB_DIR not in sys.path:
    sys.path.insert(0, _LAB_DIR)

import lab_guard  # noqa: E402


def main() -> int:
    lab_guard.guard_legacy_script(
        script_name="deck/lab/legacy/atdrv2.py",
        reason=(
            "Legacy probe opens /dev/at_usb0 directly and sends active AT commands "
            "to the live Qualcomm modem."
        ),
        alternative="python3 /root/deck/lab/audit/passive_audit.py",
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
