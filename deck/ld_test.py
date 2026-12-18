#!/usr/bin/env python3
# ld_test.py — test ring runner delegating to lte_decode.py
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import lte_decode

lte_decode.RING = "/root/deck/ld_test_ring"

if __name__ == "__main__":
    if "--once" in sys.argv:
        lte_decode.ensure_pycrate()
        lte_decode.decode_once()
    else:
        lte_decode.loop()
