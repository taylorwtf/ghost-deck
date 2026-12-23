#!/usr/bin/env python3
"""Regression tests for deck/monotonic_clock.py and all seven daemons under
backward wall-clock steps (-3600s) and low-uptime boots (time.monotonic() < 900).
"""

import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import gnss_log  # noqa: E402
import modem_log  # noqa: E402
import monotonic_clock  # noqa: E402
import rf_collector  # noqa: E402
import rf_watchdog  # noqa: E402
import scout_ingest  # noqa: E402
import sensor_daemon  # noqa: E402
import talk_ptt  # noqa: E402


class _StopLoop(Exception):
    """Sentinel exception used to exit infinite daemon loops in tests."""


class _MemoryWriter:
    def __init__(self):
        self.records = []
        self.closed = False

    def write_record(self, rec):
        self.records.append(json.loads(json.dumps(rec)))
        return 1

    def close(self):
        self.closed = True


class _DummyProc:
    def __init__(self, wav_path):
        self.wav_path = wav_path
        self.signals = []
        self.killed = False
        os.makedirs(os.path.dirname(wav_path), exist_ok=True)
        with open(wav_path, "wb") as fh:
            fh.write(b"RIFFtestwav")

    def send_signal(self, sig):
        self.signals.append(sig)

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.killed = True


class TestMonotonicClockHelpers(unittest.TestCase):
    def test_compute_cadence_sleep_clamping_bounds(self):
        # Normal execution: 2.5s elapsed out of 15s cadence -> 12.5s
        self.assertAlmostEqual(
            monotonic_clock.compute_cadence_sleep(100.0, 15.0, min_sleep_s=1.0, now_mono=102.5),
            12.5,
        )
        # Overrun: 20s elapsed out of 15s cadence -> clamped to min_sleep_s
        self.assertEqual(
            monotonic_clock.compute_cadence_sleep(100.0, 15.0, min_sleep_s=1.0, now_mono=120.0),
            1.0,
        )
        # Negative elapsed (skewed start_mono): clamped to default max_sleep_s == cadence_s
        self.assertEqual(
            monotonic_clock.compute_cadence_sleep(500.0, 15.0, min_sleep_s=1.0, now_mono=100.0),
            15.0,
        )
        # Explicit max_sleep_s cap
        self.assertEqual(
            monotonic_clock.compute_cadence_sleep(
                100.0, 30.0, min_sleep_s=1.0, max_sleep_s=10.0, now_mono=100.5
            ),
            10.0,
        )
        # Cadence below min_sleep_s clamps to min_sleep_s
        self.assertEqual(
            monotonic_clock.compute_cadence_sleep(100.0, 0.2, min_sleep_s=1.0, now_mono=100.0),
            1.0,
        )

    def test_interval_due_handles_none_and_boundaries(self):
        # None is always due, even at low boot uptime
        self.assertTrue(monotonic_clock.interval_due(None, 60.0, now_mono=0.0))
        self.assertTrue(monotonic_clock.interval_due(None, 900.0, now_mono=30.0))
        # Just under interval
        self.assertFalse(monotonic_clock.interval_due(30.0, 60.0, now_mono=89.999))
        # Exact boundary and past
        self.assertTrue(monotonic_clock.interval_due(30.0, 60.0, now_mono=90.0))
        self.assertTrue(monotonic_clock.interval_due(30.0, 60.0, now_mono=95.0))

    def test_cooldown_allow_low_uptime_and_expiry(self):
        store = {}
        # Fresh boot uptime (30s < 900s cooldown) must allow first alert
        self.assertTrue(monotonic_clock.cooldown_allow(store, "k1", 900.0, now_mono=30.0))
        self.assertEqual(store["k1"], 30.0)
        # Second alert within cooldown is suppressed and preserves original timestamp
        self.assertFalse(monotonic_clock.cooldown_allow(store, "k1", 900.0, now_mono=500.0))
        self.assertEqual(store["k1"], 30.0)
        # Different key is independent
        self.assertTrue(monotonic_clock.cooldown_allow(store, "k2", 900.0, now_mono=35.0))
        # After 900s monotonic elapsed, k1 is allowed again
        self.assertTrue(monotonic_clock.cooldown_allow(store, "k1", 900.0, now_mono=930.0))
        self.assertEqual(store["k1"], 930.0)


class TestRfCollectorMonotonicTiming(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_collector_mono_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.out_path = os.path.join(self.tmpdir, "deck_state.json")
        self.oui_path = os.path.join(self.tmpdir, "oui.txt")
        with open(self.oui_path, "w", encoding="utf-8") as fh:
            fh.write("AA-BB-CC\t(hex)\tTestVendor\n")

        self._orig = {
            "DB": rf_collector.DB,
            "OUT": rf_collector.OUT,
            "OUI": rf_collector.OUI,
        }
        rf_collector.DB = self.db_path
        rf_collector.OUT = self.out_path
        rf_collector.OUI = self.oui_path

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(rf_collector, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_backward_wall_clock_step_keeps_sleep_bounded_and_prunes_with_wall_time(self):
        wall = [1_750_000_000.0]
        mono = [4000.0]
        sleeps = []
        prune_wall_ts = []

        def fake_wifi_poll(_db, _oui, st):
            # Simulate a -3600s SNTP backward step mid-cycle while monotonic advances 1.5s
            wall[0] -= 3600.0
            mono[0] += 1.5
            st["wifi"] = "LIVE"

        def fake_prune(_db, ts):
            prune_wall_ts.append(ts)
            return True

        def fake_sleep(dur):
            sleeps.append(dur)
            raise _StopLoop()

        with (
            mock.patch.object(rf_collector, "wpa", return_value="OK"),
            mock.patch.object(rf_collector, "wifi_poll", side_effect=fake_wifi_poll),
            mock.patch.object(rf_collector, "usb_poll", side_effect=lambda _db, st: None),
            mock.patch.object(rf_collector, "lte_poll", side_effect=lambda _db, st: None),
            mock.patch.object(rf_collector, "prune_db", side_effect=fake_prune),
            mock.patch.object(rf_collector.time, "time", side_effect=lambda: wall[0]),
            mock.patch.object(rf_collector.time, "monotonic", side_effect=lambda: mono[0]),
            mock.patch.object(rf_collector.time, "sleep", side_effect=fake_sleep),
            self.assertRaises(_StopLoop),
        ):
            rf_collector.main()

        self.assertEqual(len(sleeps), 1)
        self.assertLessEqual(sleeps[0], rf_collector.SCAN_S)
        self.assertAlmostEqual(sleeps[0], rf_collector.SCAN_S - 1.5, places=3)
        self.assertEqual(prune_wall_ts, [1_750_000_000.0 - 3600.0])


class TestScoutIngestMonotonicTiming(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="scout_mono_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_backward_wall_clock_step_preserves_cadence_and_heartbeat(self):
        writer = _MemoryWriter()
        wall = [1_750_000_000.0]
        mono = [100.0]
        sleeps = []
        fix_inserts = []
        cycle = [0]

        cfg = {
            "target": "10.0.0.2:5555",
            "cadence_s": 10.0,
            "adb_timeout_s": 10.0,
            "adb_connect_timeout_s": 10.0,
            "adb_bin": "adb",
            "source": "env",
            "error": None,
        }
        fix = {
            "provider": "gps",
            "reported_time": "+10s",
            "lat": 37.422,
            "lon": -122.084,
            "alt_m": 12.0,
            "speed_mps": 0.0,
            "accuracy_m": 5.0,
        }
        updated_fix = dict(fix, reported_time="+11m10s")
        poll_res = {
            "ok": True,
            "connected": True,
            "error": None,
            "cells": [],
            "sim": "READY",
            "fixes": [fix],
            "gnss": fix,
        }

        def fake_poll(*_args, **_kwargs):
            # Step wall clock backward by 3600s during cycle 0
            if cycle[0] == 0:
                wall[0] -= 3600.0
                mono[0] += 1.0
                return dict(poll_res)
            mono[0] += 0.5
            if cycle[0] == 2:
                return dict(poll_res, fixes=[updated_fix], gnss=updated_fix)
            return dict(poll_res)

        def fake_db_insert_fix(ts, f):
            fix_inserts.append((ts, f))
            return True

        def fake_sleep(dur):
            sleeps.append(dur)
            cycle[0] += 1
            if cycle[0] == 1:
                # Advance 60s monotonic while wall clock stays stepped back (duplicate fix stays suppressed)
                mono[0] += 60.0
                wall[0] += 60.0
            elif cycle[0] == 2:
                # Advance 600s monotonic for heartbeat with a fresh fix
                mono[0] += 600.0
                wall[0] += 600.0
            else:
                raise _StopLoop()

        buf = io.StringIO()
        with (
            mock.patch.object(scout_ingest, "RFDB", self.db_path),
            mock.patch.object(scout_ingest, "acquire_lock", return_value=mock.MagicMock()),
            mock.patch.object(scout_ingest, "open_log_writer", return_value=writer),
            mock.patch.object(scout_ingest, "load_scout_config", return_value=cfg),
            mock.patch.object(scout_ingest, "poll_scout", side_effect=fake_poll),
            mock.patch.object(scout_ingest, "db_insert_fix", side_effect=fake_db_insert_fix),
            mock.patch.object(scout_ingest, "db_insert_event", return_value=True),
            mock.patch.object(scout_ingest.time, "time", side_effect=lambda: wall[0]),
            mock.patch.object(scout_ingest.time, "monotonic", side_effect=lambda: mono[0]),
            mock.patch.object(scout_ingest.time, "sleep", side_effect=fake_sleep),
            mock.patch("sys.stdout", buf),
            self.assertRaises(_StopLoop),
        ):
            scout_ingest.main()

        # All sleeps bounded by cadence_s (10.0s), never 3610s
        self.assertEqual(len(sleeps), 3)
        self.assertTrue(all(1.0 <= s <= 10.0 for s in sleeps), sleeps)
        self.assertAlmostEqual(sleeps[0], 9.0, places=3)
        # Initial fix + fresh fix on cycle 2 (duplicate on cycle 1 suppressed), using wall-clock timestamps
        self.assertEqual(len(fix_inserts), 2)
        self.assertEqual(fix_inserts[0][0], 1_750_000_000.0)
        self.assertEqual(fix_inserts[1][0], 1_750_000_000.0 - 3600.0 + 660.0)
        # Heartbeat printed after 600 monotonic seconds
        self.assertIn("[scout_ingest] heartbeat", buf.getvalue())


class TestModemLogMonotonicTiming(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="modem_mono_")
        self.state_path = os.path.join(self.tmpdir, "modem_log_state.json")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_backward_wall_clock_step_sleep_heartbeat_cell_aging_and_wall_state(self):
        writer = _MemoryWriter()
        wall = [1_750_000_000.0]
        mono = [50.0]
        sleeps = []
        cycle = [0]

        def fake_scan(_state):
            if cycle[0] == 0:
                # Observe cell (101, 1950) and step wall clock backward -3600s mid-cycle
                wall[0] -= 3600.0
                mono[0] += 2.0
                return {(101, 1950): {"ch": "BCCH", "recs": 3}}, {}
            mono[0] += 1.0
            return {}, {}

        def fake_sleep(dur):
            sleeps.append(dur)
            cycle[0] += 1
            if cycle[0] == 1:
                # 600s monotonic -> heartbeat fires, cell not yet gone (< 900s)
                mono[0] += 600.0
                wall[0] += 600.0
            elif cycle[0] == 2:
                # +350s monotonic (total 950s >= GONE_AFTER_S=900) -> cell_gone fires
                mono[0] += 350.0
                wall[0] += 350.0
            else:
                raise _StopLoop()

        buf = io.StringIO()
        with (
            mock.patch.object(modem_log, "STATE_F", self.state_path),
            mock.patch.object(modem_log, "EDGE", self.tmpdir),
            mock.patch.object(modem_log, "acquire_lock", return_value=object()),
            mock.patch.object(modem_log, "open_log_writer", return_value=writer),
            mock.patch.object(modem_log, "scan_ring_dirs", side_effect=fake_scan),
            mock.patch.object(modem_log, "db_latest", return_value={}),
            mock.patch.object(modem_log, "evts_insert", return_value=None),
            mock.patch.object(modem_log, "ring_feed_status", return_value={}),
            mock.patch.object(modem_log.time, "time", side_effect=lambda: wall[0]),
            mock.patch.object(modem_log.time, "monotonic", side_effect=lambda: mono[0]),
            mock.patch.object(modem_log.time, "sleep", side_effect=fake_sleep),
            mock.patch("sys.stdout", buf),
            self.assertRaises(_StopLoop),
        ):
            modem_log.main()

        # Sleeps stay bounded <= CADENCE_S (30s)
        self.assertEqual(len(sleeps), 3)
        self.assertTrue(all(1.0 <= s <= modem_log.CADENCE_S for s in sleeps), sleeps)
        self.assertAlmostEqual(sleeps[0], modem_log.CADENCE_S - 2.0, places=3)
        # Heartbeat printed after 600 monotonic seconds
        self.assertIn("[modem_log] heartbeat", buf.getvalue())
        # Cell was added on cycle 0 and expired on cycle 2 despite -3600s wall-clock step
        types = [r.get("type") for r in writer.records]
        self.assertIn("cell_new", types)
        self.assertIn("cell_gone", types)
        cell_new = [r for r in writer.records if r.get("type") == "cell_new"][0]
        self.assertGreater(cell_new["first_seen_t"], 1_700_000_000.0)

    def test_persisted_state_uses_wall_clock_never_monotonic(self):
        writer = _MemoryWriter()
        wall = [1_750_000_500.0]
        mono = [42.0]

        def fake_scan(_state):
            return {(202, 1950): {"ch": "BCCH", "recs": 1}}, {}

        with (
            mock.patch.object(modem_log, "STATE_F", self.state_path),
            mock.patch.object(modem_log, "EDGE", self.tmpdir),
            mock.patch.object(modem_log, "acquire_lock", return_value=object()),
            mock.patch.object(modem_log, "open_log_writer", return_value=writer),
            mock.patch.object(modem_log, "scan_ring_dirs", side_effect=fake_scan),
            mock.patch.object(modem_log, "db_latest", return_value={}),
            mock.patch.object(modem_log, "evts_insert", return_value=None),
            mock.patch.object(modem_log, "ring_feed_status", return_value={}),
            mock.patch.object(modem_log.time, "time", side_effect=lambda: wall[0]),
            mock.patch.object(modem_log.time, "monotonic", side_effect=lambda: mono[0]),
            mock.patch.object(modem_log.time, "sleep", side_effect=_StopLoop()),
            self.assertRaises(_StopLoop),
        ):
            modem_log.main()

        with open(self.state_path, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        cs = saved["cells_seen"]["202:1950"]
        self.assertEqual(cs["last"], 1_750_000_500.0)
        self.assertEqual(cs["first"], 1_750_000_500.0)
        self.assertNotIn("mono", json.dumps(saved))

    def test_cross_restart_persisted_cell_ages_out_under_backward_step(self):
        # Pre-seed modem_log_state.json as if persisted 800s before restart
        wall = [1_750_000_800.0]
        mono = [30.0]
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "off": {},
                    "cells_seen": {
                        "303:1950": {
                            "last": 1_750_000_000.0,
                            "first": 1_749_999_500.0,
                            "recs": 5,
                        }
                    },
                },
                fh,
            )

        writer = _MemoryWriter()
        cycle = [0]

        def fake_sleep(_dur):
            cycle[0] += 1
            if cycle[0] == 1:
                # Backward wall-clock step -3600s, monotonic advances +120s (total 920s >= 900s)
                wall[0] -= 3600.0
                mono[0] += 120.0
            else:
                raise _StopLoop()

        with (
            mock.patch.object(modem_log, "STATE_F", self.state_path),
            mock.patch.object(modem_log, "EDGE", self.tmpdir),
            mock.patch.object(modem_log, "acquire_lock", return_value=object()),
            mock.patch.object(modem_log, "open_log_writer", return_value=writer),
            mock.patch.object(modem_log, "scan_ring_dirs", return_value=({}, {})),
            mock.patch.object(modem_log, "db_latest", return_value={}),
            mock.patch.object(modem_log, "evts_insert", return_value=None),
            mock.patch.object(modem_log, "ring_feed_status", return_value={}),
            mock.patch.object(modem_log.time, "time", side_effect=lambda: wall[0]),
            mock.patch.object(modem_log.time, "monotonic", side_effect=lambda: mono[0]),
            mock.patch.object(modem_log.time, "sleep", side_effect=fake_sleep),
            self.assertRaises(_StopLoop),
        ):
            modem_log.main()

        gone = [r for r in writer.records if r.get("type") == "cell_gone"]
        self.assertEqual(len(gone), 1)
        self.assertEqual(gone[0]["pci"], 303)
        self.assertEqual(gone[0]["earfcn"], 1950)


class TestGnssLogMonotonicTiming(unittest.TestCase):
    def test_backward_wall_clock_step_preserves_cadence_keepalive_and_heartbeat(self):
        writer = _MemoryWriter()
        wall = [1_750_000_000.0]
        mono = [50.0]
        sleeps = []
        db_inserts = []
        cycle = [0]

        dump = (
            "  Last Known Locations:\n"
            "    gps: Location[gps 37.421998,-122.084000 hAcc=5 et=+10s alt=10.5 vel=1.2]\n"
        )

        def fake_dumpsys():
            if cycle[0] == 0:
                wall[0] -= 3600.0
                mono[0] += 1.0
            else:
                mono[0] += 0.5
            return dump

        def fake_db_insert(ts, f):
            db_inserts.append((ts, dict(f)))
            return True

        def fake_sleep(dur):
            sleeps.append(dur)
            cycle[0] += 1
            if cycle[0] == 1:
                mono[0] += 60.0
                wall[0] += 60.0
            elif cycle[0] == 2:
                mono[0] += 600.0
                wall[0] += 600.0
            else:
                raise _StopLoop()

        buf = io.StringIO()
        with (
            mock.patch.object(gnss_log, "acquire_lock", return_value=object()),
            mock.patch.object(gnss_log, "open_log_writer", return_value=writer),
            mock.patch.object(gnss_log, "dumpsys_location", side_effect=fake_dumpsys),
            mock.patch.object(gnss_log, "db_insert_fix", side_effect=fake_db_insert),
            mock.patch.object(gnss_log.time, "time", side_effect=lambda: wall[0]),
            mock.patch.object(gnss_log.time, "monotonic", side_effect=lambda: mono[0]),
            mock.patch.object(gnss_log.time, "sleep", side_effect=fake_sleep),
            mock.patch("sys.stdout", buf),
            self.assertRaises(_StopLoop),
        ):
            gnss_log.main()

        self.assertEqual(len(sleeps), 3)
        self.assertTrue(all(1.0 <= s <= gnss_log.CADENCE_S for s in sleeps), sleeps)
        self.assertAlmostEqual(sleeps[0], gnss_log.CADENCE_S - 1.0, places=3)
        self.assertEqual(len(db_inserts), 3)
        self.assertEqual(db_inserts[0][0], 1_750_000_000.0)
        self.assertEqual(db_inserts[1][0], 1_750_000_000.0 - 3600.0 + 60.0)
        self.assertIn("[gnss_log] heartbeat", buf.getvalue())


class TestTalkPttMonotonicTiming(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="talk_ptt_mono_")
        self._orig = {
            "ALSA_LOCK": talk_ptt.ALSA_LOCK,
            "TALK_DIR": talk_ptt.TALK_DIR,
            "TALK_JSONL": talk_ptt.TALK_JSONL,
            "ALERTS": talk_ptt.ALERTS,
            "MAX_DUR": talk_ptt.MAX_DUR,
            "GAP": talk_ptt.GAP,
        }
        talk_ptt.ALSA_LOCK = os.path.join(self.tmpdir, "alsa_pcm0c8.lock")
        talk_ptt.TALK_DIR = os.path.join(self.tmpdir, "talk")
        talk_ptt.TALK_JSONL = os.path.join(self.tmpdir, "talk.jsonl")
        talk_ptt.ALERTS = os.path.join(self.tmpdir, "alerts.jsonl")
        talk_ptt.MAX_DUR = 60
        talk_ptt.GAP = 1.5
        self._reset_globals()

    def tearDown(self):
        self._reset_globals()
        for k, v in self._orig.items():
            setattr(talk_ptt, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _reset_globals(self):
        talk_ptt._release_alsa_lock()
        talk_ptt.rec_proc = None
        talk_ptt.rec_start = None
        talk_ptt.rec_start_mono = None
        talk_ptt.rec_path = None
        talk_ptt.n_events = 0
        talk_ptt.slots.clear()
        talk_ptt.cur_slot = 0
        talk_ptt.touch_last = 0.0
        talk_ptt.touch_last_mono = None
        talk_ptt.active = False
        talk_ptt.ts_active = False
        talk_ptt.fp_active = False

    def _read_jsonl(self, path):
        with open(path, "r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def test_max_dur_and_gap_enforced_across_backward_wall_clock_step(self):
        wall = [1_750_000_000.0]
        mono = [100.0]

        def fake_popen(cmd, **_kwargs):
            return _DummyProc(cmd[1])

        with (
            mock.patch.object(talk_ptt.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(talk_ptt.time, "time", side_effect=lambda: wall[0]),
            mock.patch.object(talk_ptt.time, "monotonic", side_effect=lambda: mono[0]),
        ):
            # 1) Touchscreen press starts recording at wall=1750000000, mono=100
            talk_ptt.handle_event(talk_ptt.TS_NODE, (talk_ptt.EV_ABS, talk_ptt.TRACKING_ID, 1))
            self.assertTrue(talk_ptt.active)
            self.assertIsNotNone(talk_ptt.alsa_lock_fh)
            expected_wav = os.path.join(talk_ptt.TALK_DIR, "talk_1750000000.wav")
            self.assertEqual(talk_ptt.rec_path, expected_wav)

            # Wall clock steps backward -3600s while monotonic advances 60s
            wall[0] -= 3600.0
            mono[0] += 60.0
            talk_ptt.check_timeouts()

            self.assertFalse(talk_ptt.active)
            self.assertIsNone(talk_ptt.alsa_lock_fh)

            # 2) Fingerprint press starts recording, then wall clock steps backward -3600s
            wall[0] = 1_750_001_000.0
            mono[0] = 200.0
            talk_ptt.handle_event(talk_ptt.FP_NODE, (1, 102, 1))
            self.assertTrue(talk_ptt.active)

            wall[0] -= 3600.0
            mono[0] += 1.5
            talk_ptt.check_timeouts()

            self.assertFalse(talk_ptt.active)
            self.assertIsNone(talk_ptt.alsa_lock_fh)

        recs = self._read_jsonl(talk_ptt.TALK_JSONL)
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0]["why"], "max-dur")
        self.assertEqual(recs[0]["dur"], 60.0)
        self.assertEqual(recs[0]["ts"], 1_750_000_000.0)
        self.assertEqual(recs[0]["ts_end"], 1_750_000_000.0 - 3600.0)
        self.assertEqual(recs[0]["wav"], expected_wav)

        self.assertEqual(recs[1]["why"], "fp-gap")
        self.assertEqual(recs[1]["dur"], 1.5)
        self.assertEqual(recs[1]["ts"], 1_750_001_000.0)
        self.assertEqual(recs[1]["ts_end"], 1_750_001_000.0 - 3600.0)


class TestSensorDaemonMonotonicTiming(unittest.TestCase):
    def test_low_uptime_immediate_first_tick_and_backward_wall_clock_step(self):
        writer = _MemoryWriter()
        # Boot uptime 30.0s (< 900s)
        wall = [1_750_000_000.0]
        mono = [30.0]
        iter_count = [0]

        class _FakeNode:
            name = "/dev/input/event3"

            def read(self, _n):
                return b""

        def fake_sleep(_dur):
            iter_count[0] += 1
            if iter_count[0] == 1:
                # Backward wall-clock step -3600s, monotonic advances +1.0s
                wall[0] -= 3600.0
                mono[0] += 1.0
            elif iter_count[0] == 2:
                # Monotonic advances +0.5s (< 1.0s) -> should NOT emit
                mono[0] += 0.5
                wall[0] += 0.5
            elif iter_count[0] == 3:
                # Monotonic advances +0.5s (total +1.0s since last write) -> should emit
                mono[0] += 0.5
                wall[0] += 0.5
            else:
                raise _StopLoop()

        with (
            mock.patch.object(sensor_daemon, "acquire_lock", return_value=object()),
            mock.patch.object(sensor_daemon, "input_map", return_value={"accel_dev": "/dev/input/event3"}),
            mock.patch.object(sensor_daemon, "open_node", return_value=_FakeNode()),
            mock.patch.object(sensor_daemon, "open_log_writer", return_value=writer),
            mock.patch.object(sensor_daemon.time, "time", side_effect=lambda: wall[0]),
            mock.patch.object(sensor_daemon.time, "monotonic", side_effect=lambda: mono[0]),
            mock.patch.object(sensor_daemon.time, "sleep", side_effect=fake_sleep),
            self.assertRaises(_StopLoop),
        ):
            sensor_daemon.main()

        ticks = [r for r in writer.records if r.get("type") == "sensor_tick"]
        self.assertEqual(len(ticks), 3)
        self.assertEqual(ticks[0]["ts"], 1_750_000_000.0)
        self.assertEqual(ticks[1]["ts"], 1_750_000_000.0 - 3600.0)
        self.assertEqual(ticks[2]["ts"], 1_750_000_000.0 - 3600.0 + 1.0)


class TestRfWatchdogMonotonicTiming(unittest.TestCase):
    def test_low_uptime_first_alert_and_backward_wall_clock_step(self):
        store = {}
        wall = [1_750_000_000.0]
        mono = [30.0]

        with (
            mock.patch.object(rf_watchdog.time, "time", side_effect=lambda: wall[0]),
            mock.patch.object(rf_watchdog.time, "monotonic", side_effect=lambda: mono[0]),
        ):
            # Boot uptime 30.0s (< 900s cooldown) must allow initial alert
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "corp-ssid", cool=900, alert_t=store))

            # Backward wall-clock step of -3600s, only 100s monotonic elapsed -> suppressed
            wall[0] -= 3600.0
            mono[0] += 100.0
            self.assertFalse(rf_watchdog.fresh("EVIL_TWIN", "corp-ssid", cool=900, alert_t=store))

            # After 900s total monotonic elapsed (still stepped back in wall clock) -> allowed
            mono[0] += 800.0
            self.assertTrue(rf_watchdog.fresh("EVIL_TWIN", "corp-ssid", cool=900, alert_t=store))


if __name__ == "__main__":
    unittest.main()
