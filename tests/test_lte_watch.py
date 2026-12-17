#!/usr/bin/env python3
"""Unit tests for deck/lte/lte_watch.py state preservation and ring buffer helpers."""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LTE_DIR = os.path.join(REPO_ROOT, "deck", "lte")
if LTE_DIR not in sys.path:
    sys.path.insert(0, LTE_DIR)

import lte_watch  # noqa: E402


class TestLteWatch(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_lte_watch_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self._orig = {
            "SIDE": lte_watch.SIDE,
            "STATE": lte_watch.STATE,
            "RING": lte_watch.RING,
            "CAP_BYTES": lte_watch.CAP_BYTES,
        }
        lte_watch.SIDE = os.path.join(self.tmpdir, "rf_state.json")
        lte_watch.STATE = os.path.join(self.tmpdir, "lte_state.json")
        lte_watch.RING = self.ring_dir
        lte_watch.CAP_BYTES = 100

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(lte_watch, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_sim_state_variants(self):
        self.assertEqual(lte_watch.sim_state(), "ABSENT")

        with open(lte_watch.SIDE, "w", encoding="utf-8") as fh:
            fh.write("{not valid json")
        self.assertEqual(lte_watch.sim_state(), "ABSENT")

        with open(lte_watch.SIDE, "w", encoding="utf-8") as fh:
            json.dump({"other": 1}, fh)
        self.assertEqual(lte_watch.sim_state(), "UNKNOWN")

        with open(lte_watch.SIDE, "w", encoding="utf-8") as fh:
            json.dump({"sim": "READY"}, fh)
        self.assertEqual(lte_watch.sim_state(), "READY")

    def test_write_state_preserves_fresh_diag_fields_and_drops_stale(self):
        now = time.time()
        with open(lte_watch.STATE, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "state": "DIAG_SIB_LIVE",
                    "cells": [{"pci": 77, "earfcn": 2100}],
                    "diag_decode_ts": now - 60,
                    "rrc_logs_total": 14,
                },
                fh,
            )

        st = {"status": "CAPTURE_STANDBY_NO_SIM", "bytes": 2048}
        lte_watch.write_state(st)

        with open(lte_watch.STATE, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["status"], "CAPTURE_STANDBY_NO_SIM")
        self.assertEqual(saved["state"], "DIAG_SIB_LIVE")
        self.assertEqual(saved["cells"], [{"pci": 77, "earfcn": 2100}])
        self.assertEqual(saved["rrc_logs_total"], 14)
        self.assertFalse(os.path.exists(lte_watch.STATE + ".tmp"))

        # Stale diag_decode_ts (>= 900s) is not preserved
        with open(lte_watch.STATE, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "state": "DIAG_SIB_LIVE",
                    "cells": [{"pci": 77}],
                    "diag_decode_ts": now - 1200,
                    "rrc_logs_total": 14,
                },
                fh,
            )
        st2 = {"status": "CAPTURE_STANDBY_NO_SIM", "bytes": 4096}
        lte_watch.write_state(st2)
        with open(lte_watch.STATE, encoding="utf-8") as fh:
            saved2 = json.load(fh)
        self.assertNotIn("cells", saved2)
        self.assertNotIn("state", saved2)

    def test_ring_bytes_and_trim_ring(self):
        for name, size in (("cap_01.pcap", 40), ("cap_02.pcap", 45), ("cap_03.pcap", 50)):
            with open(os.path.join(self.ring_dir, name), "wb") as fh:
                fh.write(b"x" * size)

        self.assertEqual(lte_watch.ring_bytes(), 135)
        st = {}
        lte_watch.trim_ring(st)
        self.assertEqual(st["ring_trimmed"], 1)
        self.assertEqual(lte_watch.ring_bytes(), 95)
        self.assertEqual(sorted(os.listdir(self.ring_dir)), ["cap_02.pcap", "cap_03.pcap"])


if __name__ == "__main__":
    unittest.main()
