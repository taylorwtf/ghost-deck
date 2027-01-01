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

    def test_file_flock_shared_concurrent_and_exclusive_ordering(self):
        lock_path = os.path.join(self.tmpdir, "ring.lock")
        with self.assertRaises(ValueError):
            with state_io.file_flock(lock_path, timeout=-0.1):
                pass
        with self.assertRaises(ValueError):
            with state_io.file_flock(lock_path, poll_interval=0):
                pass

        both_readers_in = threading.Barrier(2, timeout=5)
        release_readers = threading.Event()
        events = []
        errors = []

        def reader(idx):
            try:
                with state_io.file_flock(lock_path, shared=True, timeout=5.0):
                    events.append(("reader_enter", idx))
                    both_readers_in.wait()
                    release_readers.wait(timeout=5.0)
                events.append(("reader_exit", idx))
            except Exception as exc:
                errors.append(exc)

        r1 = threading.Thread(target=reader, args=(1,))
        r2 = threading.Thread(target=reader, args=(2,))
        r1.start()
        r2.start()

        deadline = time.monotonic() + 5.0
        while len([e for e in events if e[0] == "reader_enter"]) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(len([e for e in events if e[0] == "reader_enter"]), 2)

        # Exclusive lock must time out while shared locks are held
        with self.assertRaises(TimeoutError):
            with state_io.file_flock(lock_path, shared=False, timeout=0.05):
                pass

        writer_acquired = threading.Event()

        def writer():
            try:
                with state_io.file_flock(lock_path, shared=False, timeout=5.0):
                    events.append(("writer_enter", 0))
                    writer_acquired.set()
            except Exception as exc:
                errors.append(exc)

        wt = threading.Thread(target=writer)
        wt.start()
        time.sleep(0.06)
        self.assertFalse(writer_acquired.is_set(), "writer must wait while readers hold LOCK_SH")

        release_readers.set()
        r1.join(timeout=5)
        r2.join(timeout=5)
        wt.join(timeout=5)

        self.assertEqual(errors, [])
        self.assertTrue(writer_acquired.is_set())
        writer_idx = next(i for i, e in enumerate(events) if e[0] == "writer_enter")
        exit_indices = [i for i, e in enumerate(events) if e[0] == "reader_exit"]
        self.assertEqual(len(exit_indices), 2)
        self.assertGreater(writer_idx, max(exit_indices))

    def test_trim_ring_waits_for_shared_ring_lock_then_unlinks_oldest(self):
        ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(ring_dir, exist_ok=True)
        oldest = os.path.join(ring_dir, "cap_0001.dlf")
        newest = os.path.join(ring_dir, "cap_0002.dlf")
        with open(oldest, "wb") as fh:
            fh.write(b"A" * 600)
        with open(newest, "wb") as fh:
            fh.write(b"B" * 600)

        orig_ring = lte_watch.RING
        orig_cap = lte_watch.CAP_BYTES
        orig_lock = lte_watch.RING_LOCK
        lte_watch.RING = ring_dir
        lte_watch.CAP_BYTES = 700
        lte_watch.RING_LOCK = None
        st = {}
        errors = []
        try:
            lock_path = state_io.ring_lock_path(ring_dir)
            with state_io.file_flock(lock_path, shared=True):
                def run_trim():
                    try:
                        lte_watch.trim_ring(st, lock_timeout=5.0)
                    except Exception as exc:
                        errors.append(exc)

                t = threading.Thread(target=run_trim)
                t.start()
                time.sleep(0.1)
                self.assertTrue(t.is_alive(), "trim_ring should wait while reader holds LOCK_SH")
                self.assertTrue(os.path.exists(oldest), "oldest file must not be unlinked while locked")
                self.assertEqual(st.get("ring_trimmed", 0), 0)

            t.join(timeout=5)
            self.assertFalse(t.is_alive())
            self.assertEqual(errors, [])
            self.assertFalse(os.path.exists(oldest))
            self.assertTrue(os.path.exists(newest))
            self.assertLessEqual(lte_watch.ring_bytes(), 700)
            self.assertEqual(st.get("ring_trimmed"), 1)
        finally:
            lte_watch.RING = orig_ring
            lte_watch.CAP_BYTES = orig_cap
            lte_watch.RING_LOCK = orig_lock

    def test_trim_ring_timeout_logs_warning_and_enforces_cap(self):
        ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(ring_dir, exist_ok=True)
        oldest = os.path.join(ring_dir, "cap_0001.dlf")
        newest = os.path.join(ring_dir, "cap_0002.dlf")
        with open(oldest, "wb") as fh:
            fh.write(b"A" * 600)
        with open(newest, "wb") as fh:
            fh.write(b"B" * 600)

        orig_ring = lte_watch.RING
        orig_cap = lte_watch.CAP_BYTES
        orig_lock = lte_watch.RING_LOCK
        orig_log = lte_watch.log
        lte_watch.RING = ring_dir
        lte_watch.CAP_BYTES = 700
        lte_watch.RING_LOCK = None
        logged = []
        lte_watch.log = lambda *args: logged.append(" ".join(str(a) for a in args))
        st = {}
        try:
            lock_path = state_io.ring_lock_path(ring_dir)
            with state_io.file_flock(lock_path, shared=True):
                t0 = time.monotonic()
                lte_watch.trim_ring(st, lock_timeout=0.06)
                elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 2.0)
            self.assertTrue(
                any("warning:" in msg and "timed out" in msg for msg in logged),
                f"Expected timeout warning in logs, got {logged}",
            )
            self.assertFalse(os.path.exists(oldest))
            self.assertTrue(os.path.exists(newest))
            self.assertLessEqual(lte_watch.ring_bytes(), 700)
            self.assertEqual(st.get("ring_trimmed"), 1)
        finally:
            lte_watch.RING = orig_ring
            lte_watch.CAP_BYTES = orig_cap
            lte_watch.RING_LOCK = orig_lock
            lte_watch.log = orig_log

    def test_lte_decode_and_modem_log_run_concurrently_and_release_lock_before_flush(self):
        import modem_log
        import struct
        from unittest import mock

        ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(ring_dir, exist_ok=True)
        dlf_path = os.path.join(ring_dir, "0001.dlf")
        body = bytearray(24)
        body[lte_decode.PHY_RSSI_OFF] = (-85) & 0xFF
        pkt = struct.pack("<HHQ", 12 + len(body), lte_decode.LOG_PHY_SERING, 0x1000000000) + bytes(body)
        with open(dlf_path, "wb") as fh:
            fh.write(pkt)

        orig_attrs = {
            "RING": lte_decode.RING,
            "RINGS": list(lte_decode.RINGS),
            "RING_LOCK": lte_decode.RING_LOCK,
            "RFDB": lte_decode.RFDB,
            "LTE_STATE": lte_decode.LTE_STATE,
            "STATE_F": lte_decode.STATE_F,
            "CELLS_F": lte_decode.CELLS_F,
            "MIB_F": lte_decode.MIB_F,
            "PAGE_F": lte_decode.PAGE_F,
            "PHY_F": lte_decode.PHY_F,
            "_rspec": lte_decode._rspec,
        }
        orig_modem_rings = modem_log.RING_DIRS
        orig_modem_lock = modem_log.RING_LOCK
        orig_sha_cache = dict(lte_decode._sha_cache)
        lte_decode._sha_cache.clear()
        try:
            lte_decode.RING = ring_dir
            lte_decode.RINGS = [ring_dir]
            lte_decode.RING_LOCK = None
            lte_decode.RFDB = os.path.join(self.tmpdir, "rf.db")
            lte_decode.LTE_STATE = os.path.join(self.tmpdir, "lte_state.json")
            lte_decode.STATE_F = os.path.join(self.tmpdir, "decode_state.json")
            lte_decode.CELLS_F = os.path.join(self.tmpdir, "decoded_cells.json")
            lte_decode.MIB_F = os.path.join(self.tmpdir, "mib_obs.json")
            lte_decode.PAGE_F = os.path.join(self.tmpdir, "paging_obs.json")
            lte_decode.PHY_F = os.path.join(self.tmpdir, "phy_rssi.json")
            lte_decode._rspec = False
            modem_log.RING_DIRS = (ring_dir,)
            modem_log.RING_LOCK = None

            barrier = threading.Barrier(2, timeout=5.0)
            lock_path = state_io.ring_lock_path(ring_dir)
            orig_open = open

            def synced_open(path, mode="r", *args, **kwargs):
                if os.path.abspath(os.fspath(path)) == os.path.abspath(dlf_path) and "rb" in mode:
                    barrier.wait()
                return orig_open(path, mode, *args, **kwargs)

            lock_free_during_flush = []
            orig_flush = lte_decode._flush_rfdb

            def spy_flush(*args, **kwargs):
                try:
                    with state_io.file_flock(lock_path, shared=False, timeout=0):
                        lock_free_during_flush.append(True)
                except TimeoutError:
                    lock_free_during_flush.append(False)
                return orig_flush(*args, **kwargs)

            modem_state = {"off": {}}
            errors = []

            def run_modem():
                try:
                    modem_log.scan_ring_dirs(modem_state)
                except Exception as exc:
                    errors.append(exc)

            with mock.patch("builtins.open", side_effect=synced_open), \
                 mock.patch.object(lte_decode, "_flush_rfdb", side_effect=spy_flush):
                mt = threading.Thread(target=run_modem)
                mt.start()
                res = lte_decode.decode_once()
                mt.join(timeout=5)

            self.assertEqual(errors, [])
            self.assertTrue(res["ok"])
            self.assertEqual(lock_free_during_flush, [True])
            self.assertEqual(modem_state["off"].get(dlf_path), len(pkt))
        finally:
            for k, v in orig_attrs.items():
                setattr(lte_decode, k, v)
            lte_decode._sha_cache.clear()
            lte_decode._sha_cache.update(orig_sha_cache)
            modem_log.RING_DIRS = orig_modem_rings
            modem_log.RING_LOCK = orig_modem_lock


if __name__ == "__main__":
    unittest.main()
