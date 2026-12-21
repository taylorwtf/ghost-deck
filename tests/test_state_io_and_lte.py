#!/usr/bin/env python3
"""Unit and concurrency tests for deck/state_io.py, deck/lte/lte_watch.py, and deck/lte_decode.py."""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LTE_DIR = os.path.join(DECK_DIR, "lte")
for p in (DECK_DIR, LTE_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

import state_io  # noqa: E402
import lte_watch  # noqa: E402
import lte_decode  # noqa: E402


class TestStateIoAndLte(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_state_io_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_atomic_write_json_commits_and_leaves_no_tmp(self):
        target = os.path.join(self.tmpdir, "state.json")
        payload = {"status": "ok", "count": 42, "nested": {"a": [1, 2, 3]}}
        state_io.atomic_write_json(target, payload)
        with open(target, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), payload)
        leftovers = [f for f in os.listdir(self.tmpdir) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_atomic_update_json_concurrent_increments(self):
        target = os.path.join(self.tmpdir, "counter.json")
        errors = []

        def worker():
            try:
                for _ in range(40):
                    state_io.atomic_update_json(
                        target,
                        lambda d: {"n": d.get("n", 0) + 1},
                        default=dict,
                    )
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(data["n"], 160)

    def test_lte_watch_preserves_decoded_fields_including_mib_and_paging(self):
        state_path = os.path.join(self.tmpdir, "lte_state.json")
        orig_state = lte_watch.STATE
        lte_watch.STATE = state_path
        try:
            now = time.time()
            decoded = {
                "state": "DIAG_SIB_LIVE",
                "cells": [{"pci": 123, "earfcn": 2050, "t": now}],
                "diag_decode_ts": now,
                "rrc_logs_total": 17,
                "mib_obs": 5,
                "paging_win": 3,
            }
            state_io.atomic_write_json(state_path, decoded)

            watch_st = {
                "started": "2026-12-18T00:00:00+0000",
                "status": "CAPTURE_STANDBY_NO_SIM",
                "bytes": 1024,
                "sim": "ABSENT",
                "diag_open": True,
            }
            lte_watch.write_state(watch_st)

            with open(state_path, "r", encoding="utf-8") as fh:
                merged = json.load(fh)

            self.assertEqual(merged["state"], "DIAG_SIB_LIVE")
            self.assertEqual(merged["cells"], decoded["cells"])
            self.assertEqual(merged["diag_decode_ts"], now)
            self.assertEqual(merged["rrc_logs_total"], 17)
            self.assertEqual(merged["mib_obs"], 5)
            self.assertEqual(merged["paging_win"], 3)
            self.assertEqual(merged["bytes"], 1024)
            self.assertTrue(merged["diag_open"])
        finally:
            lte_watch.STATE = orig_state

    def test_concurrent_lte_watch_and_lte_decode_no_corruption_or_field_loss(self):
        state_path = os.path.join(self.tmpdir, "lte_state.json")
        orig_watch_state = lte_watch.STATE
        lte_watch.STATE = state_path
        stop = threading.Event()
        read_errors = []
        writer_errors = []
        observed_snapshots = []

        # Seed initial decoded state so every subsequent cycle must retain mib_obs and paging_win
        now = time.time()
        state_io.atomic_write_json(
            state_path,
            {
                "state": "DIAG_SIB_LIVE",
                "cells": [{"pci": 101, "earfcn": 2100, "t": now}],
                "diag_decode_ts": now,
                "rrc_logs_total": 10,
                "mib_obs": 4,
                "paging_win": 2,
            },
        )

        def watch_writer():
            try:
                for i in range(60):
                    lte_watch.write_state(
                        {
                            "status": "CAPTURE_STANDBY_NO_SIM",
                            "sim": "ABSENT",
                            "diag_open": True,
                            "bytes": i * 512,
                            "ts": "2026-12-18T00:00:%02d+0000" % (i % 60),
                        }
                    )
            except Exception as exc:
                writer_errors.append(exc)

        def decode_writer():
            try:
                for i in range(1, 61):
                    upd = {
                        "state": "DIAG_SIB_LIVE",
                        "sim": "ABSENT",
                        "cells": [{"pci": 101, "earfcn": 2100, "t": time.time()}],
                        "ts": "2026-12-18T00:01:%02d+0000" % (i % 60),
                        "rrc_logs_total": 10 + i,
                        "mib_obs": 4 + i,
                        "paging_win": 2 + i,
                        "diag_decode_ts": time.time(),
                    }

                    def _merge(ls):
                        if not isinstance(ls, dict):
                            ls = {}
                        ls.update(upd)
                        return ls

                    state_io.atomic_update_json(state_path, _merge, default=dict)
            except Exception as exc:
                writer_errors.append(exc)

        def reader():
            while not stop.is_set():
                try:
                    with open(state_path, "r", encoding="utf-8") as fh:
                        snap = json.load(fh)
                    observed_snapshots.append(snap)
                except json.JSONDecodeError as exc:
                    read_errors.append(exc)
                except FileNotFoundError:
                    pass

        try:
            rt = threading.Thread(target=reader)
            wt = threading.Thread(target=watch_writer)
            dt = threading.Thread(target=decode_writer)
            rt.start()
            wt.start()
            dt.start()
            wt.join()
            dt.join()
            stop.set()
            rt.join()

            self.assertEqual(writer_errors, [])
            self.assertEqual(read_errors, [])
            self.assertGreater(len(observed_snapshots), 0)

            for snap in observed_snapshots:
                for key in ("mib_obs", "paging_win", "cells", "state", "diag_decode_ts", "rrc_logs_total"):
                    self.assertIn(key, snap, f"Missing {key} in snapshot {snap}")
                self.assertEqual(snap["state"], "DIAG_SIB_LIVE")
                self.assertGreaterEqual(snap["mib_obs"], 4)
                self.assertGreaterEqual(snap["paging_win"], 2)

            with open(state_path, "r", encoding="utf-8") as fh:
                final_state = json.load(fh)
            self.assertEqual(final_state["mib_obs"], 64)
            self.assertEqual(final_state["paging_win"], 62)
            self.assertEqual(final_state["rrc_logs_total"], 70)
        finally:
            lte_watch.STATE = orig_watch_state

    def test_lte_decode_save_state_and_decode_once_atomic_writes(self):
        ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(ring_dir, exist_ok=True)
        orig_attrs = {
            "RING": lte_decode.RING,
            "RINGS": list(lte_decode.RINGS),
            "RFDB": lte_decode.RFDB,
            "LTE_STATE": lte_decode.LTE_STATE,
            "STATE_F": lte_decode.STATE_F,
            "CELLS_F": lte_decode.CELLS_F,
            "MIB_F": lte_decode.MIB_F,
            "PAGE_F": lte_decode.PAGE_F,
            "PHY_F": lte_decode.PHY_F,
        }
        try:
            lte_decode.RING = ring_dir
            lte_decode.RINGS = [ring_dir]
            lte_decode.RFDB = os.path.join(self.tmpdir, "rf.db")
            lte_decode.LTE_STATE = os.path.join(self.tmpdir, "lte_state.json")
            lte_decode.STATE_F = os.path.join(self.tmpdir, "decode_state.json")
            lte_decode.CELLS_F = os.path.join(self.tmpdir, "decoded_cells.json")
            lte_decode.MIB_F = os.path.join(self.tmpdir, "mib_obs.json")
            lte_decode.PAGE_F = os.path.join(self.tmpdir, "paging_obs.json")
            lte_decode.PHY_F = os.path.join(self.tmpdir, "phy_rssi.json")

            # Seed existing watch fields in lte_state.json
            state_io.atomic_write_json(
                lte_decode.LTE_STATE,
                {"status": "CAPTURE_STANDBY_NO_SIM", "diag_open": True},
            )
            lte_decode.decode_once()

            with open(lte_decode.LTE_STATE, "r", encoding="utf-8") as fh:
                ls = json.load(fh)
            self.assertTrue(ls["diag_open"])
            self.assertEqual(ls["state"], "DIAG_SILENT")
            self.assertTrue(os.path.isfile(lte_decode.STATE_F))
            self.assertTrue(os.path.isfile(lte_decode.CELLS_F))
            leftovers = [f for f in os.listdir(self.tmpdir) if f.endswith(".tmp")]
            self.assertEqual(leftovers, [])
        finally:
            for k, v in orig_attrs.items():
                setattr(lte_decode, k, v)

    def test_lte_watch_preserves_fresh_diag_silent_and_drops_stale(self):
        state_path = os.path.join(self.tmpdir, "lte_state.json")
        orig_state = lte_watch.STATE
        lte_watch.STATE = state_path
        try:
            now = time.time()
            # 1. Fresh DIAG_SILENT with empty cells must be preserved
            fresh_silent = {
                "state": "DIAG_SILENT",
                "cells": [],
                "diag_decode_ts": now,
                "rrc_logs_total": 0,
            }
            state_io.atomic_write_json(state_path, fresh_silent)

            watch_st = {
                "started": "2026-12-18T00:00:00+0000",
                "status": "CAPTURE_STANDBY_NO_SIM",
                "bytes": 2048,
                "sim": "ABSENT",
                "diag_open": True,
            }
            lte_watch.write_state(watch_st)

            with open(state_path, "r", encoding="utf-8") as fh:
                merged = json.load(fh)

            self.assertEqual(merged["state"], "DIAG_SILENT")
            self.assertEqual(merged["cells"], [])
            self.assertEqual(merged["diag_decode_ts"], now)
            self.assertEqual(merged["rrc_logs_total"], 0)
            self.assertEqual(merged["bytes"], 2048)
            self.assertTrue(merged["diag_open"])

            # 2. Fresh DIAG_SILENT must not overwrite a newer DIAG_SIB_LIVE with cells
            live_watch_st = dict(
                watch_st,
                state="DIAG_SIB_LIVE",
                cells=[{"pci": 42, "earfcn": 2050, "t": now}],
            )
            lte_watch.write_state(live_watch_st)

            with open(state_path, "r", encoding="utf-8") as fh:
                live_merged = json.load(fh)

            self.assertEqual(live_merged["state"], "DIAG_SIB_LIVE")
            self.assertEqual(live_merged["cells"], live_watch_st["cells"])

            # 3. Stale DIAG_SILENT (> 900s old) must be dropped
            stale_silent = {
                "state": "DIAG_SILENT",
                "cells": [],
                "diag_decode_ts": now - 901,
                "rrc_logs_total": 0,
            }
            state_io.atomic_write_json(state_path, stale_silent)
            lte_watch.write_state(watch_st)

            with open(state_path, "r", encoding="utf-8") as fh:
                stale_merged = json.load(fh)

            self.assertNotIn("state", stale_merged)
            self.assertNotIn("cells", stale_merged)
            self.assertNotIn("diag_decode_ts", stale_merged)
            self.assertEqual(stale_merged["bytes"], 2048)
        finally:
            lte_watch.STATE = orig_state

    def test_lte_watch_write_state_concurrent_dict_mutation_with_lock(self):
        state_path = os.path.join(self.tmpdir, "lte_state.json")
        orig_state = lte_watch.STATE
        lte_watch.STATE = state_path
        state_lock = threading.Lock()
        st = {
            "started": "2026-12-18T00:00:00+0000",
            "status": "CAPTURE_STANDBY_NO_SIM",
            "bytes": 0,
            "sim": "ABSENT",
            "diag_open": True,
        }
        stop = threading.Event()
        errors = []

        def mutator():
            try:
                i = 0
                while not stop.is_set():
                    key = "dyn_%d" % (i % 64)
                    with state_lock:
                        st[key] = i
                        st["bytes"] = i
                        if i >= 64:
                            st.pop("dyn_%d" % ((i - 32) % 64), None)
                    i += 1
            except Exception as exc:
                errors.append(exc)

        def writer():
            try:
                for _ in range(120):
                    lte_watch.write_state(st, state_lock=state_lock)
            except Exception as exc:
                errors.append(exc)

        try:
            mt = threading.Thread(target=mutator)
            wt = threading.Thread(target=writer)
            mt.start()
            wt.start()
            wt.join()
            stop.set()
            mt.join()

            self.assertEqual(errors, [])
            with open(state_path, "r", encoding="utf-8") as fh:
                saved = json.load(fh)
            self.assertEqual(saved["status"], "CAPTURE_STANDBY_NO_SIM")
            self.assertTrue(saved["diag_open"])
        finally:
            lte_watch.STATE = orig_state

    def test_lte_decode_error_run_preserves_prior_live_state_and_watch_fields(self):
        ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(ring_dir, exist_ok=True)
        state_path = os.path.join(self.tmpdir, "lte_state.json")
        orig_watch_state = lte_watch.STATE
        orig_attrs = {
            "RING": lte_decode.RING,
            "RINGS": list(lte_decode.RINGS),
            "RFDB": lte_decode.RFDB,
            "LTE_STATE": lte_decode.LTE_STATE,
            "STATE_F": lte_decode.STATE_F,
            "CELLS_F": lte_decode.CELLS_F,
            "MIB_F": lte_decode.MIB_F,
            "PAGE_F": lte_decode.PAGE_F,
            "PHY_F": lte_decode.PHY_F,
            "load_state": lte_decode.load_state,
        }
        try:
            lte_watch.STATE = state_path
            lte_decode.RING = ring_dir
            lte_decode.RINGS = [ring_dir]
            lte_decode.RFDB = os.path.join(self.tmpdir, "rf.db")
            lte_decode.LTE_STATE = state_path
            lte_decode.STATE_F = os.path.join(self.tmpdir, "decode_state.json")
            lte_decode.CELLS_F = os.path.join(self.tmpdir, "decoded_cells.json")
            lte_decode.MIB_F = os.path.join(self.tmpdir, "mib_obs.json")
            lte_decode.PAGE_F = os.path.join(self.tmpdir, "paging_obs.json")
            lte_decode.PHY_F = os.path.join(self.tmpdir, "phy_rssi.json")

            now = time.time()
            seeded = {
                "status": "CAPTURE_STANDBY_NO_SIM",
                "diag_open": True,
                "state": "DIAG_SIB_LIVE",
                "cells": [{"pci": 321, "earfcn": 2100, "t": now}],
                "diag_decode_ts": now,
                "rrc_logs_total": 12,
                "mib_obs": 3,
                "paging_win": 1,
            }
            state_io.atomic_write_json(state_path, seeded)

            # Force unhandled exception in decode_once (n_parsed == -1)
            def _boom():
                raise RuntimeError("forced decode failure")

            lte_decode.load_state = _boom
            lte_decode.decode_once()

            with open(state_path, "r", encoding="utf-8") as fh:
                after_err = json.load(fh)
            self.assertEqual(after_err["state"], "DIAG_SIB_LIVE")
            self.assertEqual(after_err["cells"], seeded["cells"])
            self.assertEqual(after_err["diag_decode_ts"], now)
            self.assertEqual(after_err["rrc_logs_total"], 12)
            self.assertEqual(after_err["mib_obs"], 3)
            self.assertEqual(after_err["paging_win"], 1)
            self.assertTrue(after_err["diag_open"])

            # Subsequent lte_watch.write_state continues preserving DIAG_SIB_LIVE
            lte_watch.write_state(
                {
                    "status": "CAPTURE_STANDBY_NO_SIM",
                    "bytes": 4096,
                    "sim": "ABSENT",
                    "diag_open": True,
                }
            )
            with open(state_path, "r", encoding="utf-8") as fh:
                after_watch = json.load(fh)
            self.assertEqual(after_watch["state"], "DIAG_SIB_LIVE")
            self.assertEqual(after_watch["cells"], seeded["cells"])
            self.assertEqual(after_watch["bytes"], 4096)
        finally:
            lte_watch.STATE = orig_watch_state
            for k, v in orig_attrs.items():
                setattr(lte_decode, k, v)


if __name__ == "__main__":
    unittest.main()
