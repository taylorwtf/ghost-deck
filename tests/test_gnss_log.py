"""Unit and regression tests for Android Location parsing and per-provider deduplication in gnss_log.py."""

import os
import sys
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import gnss_log


class _StopLoop(Exception):
    pass


class _MemoryWriter:
    def __init__(self):
        self.records = []

    def write_record(self, rec):
        self.records.append(dict(rec))


class TestParseFixes(unittest.TestCase):
    def test_android_location_strings_with_hacc_acc_alt_vel_et_and_bundle(self):
        sample = """\
Location Manager State:
  Last Known Locations:
    gps: Location[gps 37.421998,-122.084000 hAcc=5 et=+1d2h3m4s567ms alt=10.5 vAcc=3.0 vel=1.2 sAcc=0.5 bear=90.0 bAcc=10.0 {Bundle[mParcelledData.dataSize=40]}]
    network: Location[network 37.422100,-122.084200 acc=20.5 et=+1d2h3m0s0ms]
    passive: Location[gps 37.421998,-122.084000 hAcc=5.0 et=+1d2h3m4s567ms alt=10.5 vel=1.2]
  Last Known Locations Coarse Intervals:
    gps: Location[gps 37.400000,-122.000000 hAcc=2000 et=+1d2h3m4s567ms]
"""
        fixes = gnss_log.parse_fixes(sample)
        self.assertEqual(len(fixes), 3)

        gps, network, passive = fixes
        self.assertEqual(gps["provider"], "gps")
        self.assertAlmostEqual(gps["lat"], 37.421998)
        self.assertAlmostEqual(gps["lon"], -122.084000)
        self.assertAlmostEqual(gps["alt_m"], 10.5)
        self.assertAlmostEqual(gps["speed_mps"], 1.2)
        self.assertAlmostEqual(gps["accuracy_m"], 5.0)
        self.assertEqual(gps["reported_time"], "+1d2h3m4s567ms")

        self.assertEqual(network["provider"], "network")
        self.assertAlmostEqual(network["lat"], 37.422100)
        self.assertAlmostEqual(network["lon"], -122.084200)
        self.assertIsNone(network["alt_m"])
        self.assertIsNone(network["speed_mps"])
        self.assertAlmostEqual(network["accuracy_m"], 20.5)
        self.assertEqual(network["reported_time"], "+1d2h3m0s0ms")

        # Outer "passive:" prefix is preferred so passive does not overwrite gps in best.
        self.assertEqual(passive["provider"], "passive")
        self.assertAlmostEqual(passive["lat"], 37.421998)
        self.assertAlmostEqual(passive["lon"], -122.084000)
        self.assertAlmostEqual(passive["accuracy_m"], 5.0)

    def test_android_location_without_outer_prefix_and_with_speed_accuracy_time(self):
        sample = """\
  Last Known Locations:
    Location[fused 40.712800,-74.006000 accuracy=8.5 speed=2.4 alt=-3.5 time=2026-12-11 10:00:00 GMT+0000]
"""
        fixes = gnss_log.parse_fixes(sample)
        self.assertEqual(len(fixes), 1)
        f = fixes[0]
        self.assertEqual(f["provider"], "fused")
        self.assertAlmostEqual(f["lat"], 40.712800)
        self.assertAlmostEqual(f["lon"], -74.006000)
        self.assertAlmostEqual(f["alt_m"], -3.5)
        self.assertAlmostEqual(f["speed_mps"], 2.4)
        self.assertAlmostEqual(f["accuracy_m"], 8.5)
        self.assertEqual(f["reported_time"], "2026-12-11 10:00:00 GMT+0000")

    def test_does_not_confuse_vacc_with_acc(self):
        sample = """\
  Last Known Locations:
    gps: Location[gps 37.421998,-122.084000 vAcc=3.0 sAcc=0.5 et=?!?]
"""
        fixes = gnss_log.parse_fixes(sample)
        self.assertEqual(len(fixes), 1)
        self.assertIsNone(fixes[0]["accuracy_m"])
        self.assertIsNone(fixes[0]["speed_mps"])
        self.assertIsNone(fixes[0]["reported_time"])

    def test_legacy_key_value_fallback(self):
        sample = """\
  Last Known Locations:
    provider=gps lat=37.421998 lon=-122.084000 alt=15.0 speed=0.8 accuracy=6.0 time=2026-12-11 12:34:56 GMT+0000
"""
        fixes = gnss_log.parse_fixes(sample)
        self.assertEqual(len(fixes), 1)
        f = fixes[0]
        self.assertEqual(f["provider"], "gps")
        self.assertAlmostEqual(f["lat"], 37.421998)
        self.assertAlmostEqual(f["lon"], -122.084000)
        self.assertAlmostEqual(f["alt_m"], 15.0)
        self.assertAlmostEqual(f["speed_mps"], 0.8)
        self.assertAlmostEqual(f["accuracy_m"], 6.0)
        self.assertEqual(f["reported_time"], "2026-12-11 12:34:56 GMT+0000")

    def test_strict_section_termination_on_historical_and_active_requests(self):
        sample = """\
Location Manager State:
  Last Known Locations:
    gps: Location[gps 37.421998,-122.084000 hAcc=5 et=+10s]

  Historical Locations:
    gps: Location[gps 35.000000,-120.000000 hAcc=10 et=+5s]
    provider=gps lat=34.000000 lon=-119.000000
  Active Requests:
    Location[network 36.000000,-121.000000 hAcc=15 et=+8s]
  Geofences:
    Location[gps 33.000000,-118.000000 hAcc=20 et=+1s]
"""
        fixes = gnss_log.parse_fixes(sample)
        self.assertEqual(len(fixes), 1)
        self.assertEqual(fixes[0]["provider"], "gps")
        self.assertAlmostEqual(fixes[0]["lat"], 37.421998)
        self.assertAlmostEqual(fixes[0]["lon"], -122.084000)

    def test_skips_missing_or_non_numeric_lat_lon(self):
        sample = """\
  Last Known Locations:
    gps: Location[gps NaN,-122.084000 hAcc=5]
    network: Location[network 37.421998,inf hAcc=5]
    fused: Location[fused abc,def hAcc=5]
    passive: Location[passive 37.421998 hAcc=5]
    provider=legacy_only_lat lat=37.421998
    provider=legacy_bad_lon lat=37.421998 lon=unknown
    gps: Location[gps 37.421998,-122.084000 hAcc=4]
"""
        fixes = gnss_log.parse_fixes(sample)
        self.assertEqual(len(fixes), 1)
        self.assertEqual(fixes[0]["provider"], "gps")
        self.assertAlmostEqual(fixes[0]["accuracy_m"], 4.0)


class TestDeriveFixTs(unittest.TestCase):
    def test_elapsed_realtime_duration_against_uptime(self):
        # now=1700000065.0, uptime=3665.0 => boot_ts=1699996400.0
        # et=+1h0m0s0ms (3600s) => fix_ts=1700000000.0 (65s ago)
        ts = gnss_log.derive_fix_ts("+1h0m0s0ms", now=1700000065.0, uptime_s=3665.0)
        self.assertAlmostEqual(ts, 1700000000.0)

        # Full d/h/m/s/ms format
        ts2 = gnss_log.derive_fix_ts("+1d2h3m4s567ms", now=1700100000.0, uptime_s=100000.0)
        self.assertAlmostEqual(ts2, 1700000000.0 + 93784.567)

        # Milliseconds-only format
        ts3 = gnss_log.derive_fix_ts("+500ms", now=1700000010.0, uptime_s=10.0)
        self.assertAlmostEqual(ts3, 1700000000.5)

    def test_explicit_time_strings_utc_and_offset(self):
        # 2026-12-11 10:00:00 UTC == 1796983200.0
        ts_utc = gnss_log.derive_fix_ts("2026-12-11 10:00:00 GMT+0000", now=1796983260.0)
        self.assertAlmostEqual(ts_utc, 1796983200.0)

        # 2026-12-11 05:00:00 GMT-0500 == 2026-12-11 10:00:00 UTC
        ts_off = gnss_log.derive_fix_ts("2026-12-11 05:00:00 GMT-0500", now=1796983260.0)
        self.assertAlmostEqual(ts_off, 1796983200.0)

        # Naive time string treated as UTC
        ts_naive = gnss_log.derive_fix_ts("2026-12-11 10:00:00", now=1796983260.0)
        self.assertAlmostEqual(ts_naive, 1796983200.0)

    def test_future_timestamps_clamped_to_now(self):
        # et slightly ahead of uptime
        ts_et = gnss_log.derive_fix_ts("+120s", now=1700000000.0, uptime_s=100.0)
        self.assertAlmostEqual(ts_et, 1700000000.0)

        # explicit time in the future
        ts_time = gnss_log.derive_fix_ts("2026-12-11 10:05:00 GMT+0000", now=1796983200.0)
        self.assertAlmostEqual(ts_time, 1796983200.0)

    def test_absent_unparseable_and_unsynced_clock_fallback_to_now(self):
        self.assertEqual(gnss_log.derive_fix_ts(None, now=1700000000.0), 1700000000.0)
        self.assertEqual(gnss_log.derive_fix_ts("", now=1700000000.0), 1700000000.0)
        self.assertEqual(gnss_log.derive_fix_ts("?!?", now=1700000000.0, uptime_s=500.0), 1700000000.0)
        self.assertEqual(gnss_log.derive_fix_ts("-10s", now=1700000000.0, uptime_s=500.0), 1700000000.0)
        # Unsynced boot clock where now < uptime_s (boot_ts < 0)
        self.assertEqual(gnss_log.derive_fix_ts("+10s", now=1000.0, uptime_s=5000.0), 1000.0)


class TestMainDeduplicationAndNofix(unittest.TestCase):
    def _run_cycles_with_sleeps(self, dumpsys_outputs, step_s=None):
        writer = _MemoryWriter()
        db_inserts = []
        sleeps = []
        clock = [1000.0]
        cycle_idx = [0]

        def fake_time():
            return clock[0]

        def fake_dumpsys():
            idx = cycle_idx[0]
            cycle_idx[0] += 1
            return dumpsys_outputs[idx]

        def fake_db_insert(ts, f):
            db_inserts.append((ts, dict(f)))
            return True

        def fake_sleep(dur):
            sleeps.append(dur)
            if cycle_idx[0] >= len(dumpsys_outputs):
                raise _StopLoop()
            clock[0] += dur if step_s is None else step_s

        with (
            mock.patch.object(gnss_log, "acquire_lock", return_value=object()),
            mock.patch.object(gnss_log, "open_log_writer", return_value=writer),
            mock.patch.object(gnss_log, "dumpsys_location", side_effect=fake_dumpsys),
            mock.patch.object(gnss_log, "db_insert_fix", side_effect=fake_db_insert),
            mock.patch.object(gnss_log.time, "time", side_effect=fake_time),
            mock.patch.object(gnss_log.time, "sleep", side_effect=fake_sleep),
            self.assertRaises(_StopLoop),
        ):
            gnss_log.main()

        return writer.records, db_inserts, sleeps

    def _run_cycles(self, dumpsys_outputs, step_s=10.0):
        records, db_inserts, _sleeps = self._run_cycles_with_sleeps(dumpsys_outputs, step_s=step_s)
        return records, db_inserts

    def test_multi_provider_deduplication_under_60_seconds(self):
        dump = """\
  Last Known Locations:
    gps: Location[gps 37.421998,-122.084000 hAcc=5 et=+10s alt=10.5 vel=1.2]
    network: Location[network 37.422100,-122.084200 acc=20.0 et=+8s]
"""
        # Three 10-second cycles (t=1000, 1010, 1020): only 2 fix records total (1 per provider).
        records, db_inserts = self._run_cycles([dump, dump, dump], step_s=10.0)
        fix_recs = [r for r in records if r.get("type") == "fix"]
        self.assertEqual(len(fix_recs), 2)
        self.assertEqual({r["provider"] for r in fix_recs}, {"gps", "network"})
        self.assertEqual(len(db_inserts), 2)

    def test_keepalive_reemits_at_60_seconds_per_provider(self):
        dump = """\
  Last Known Locations:
    gps: Location[gps 37.421998,-122.084000 hAcc=5 et=+10s alt=10.5 vel=1.2]
    network: Location[network 37.422100,-122.084200 acc=20.0 et=+8s]
"""
        # 7 cycles at 10s intervals: t=1000 (emit 2 fix + 2 db inserts),
        # 1010..1050 (dedup), 1060 (emit 2 fix_keepalive, NO db inserts).
        records, db_inserts = self._run_cycles([dump] * 7, step_s=10.0)
        fix_recs = [r for r in records if r.get("type") == "fix"]
        ka_recs = [r for r in records if r.get("type") == "fix_keepalive"]
        self.assertEqual(len(fix_recs), 2)
        self.assertEqual(len(ka_recs), 2)
        self.assertEqual(len(db_inserts), 2)
        for rec in ka_recs:
            self.assertEqual(rec["fix"], 0)
            self.assertTrue(rec["cached"])
            self.assertIn("fix_ts", rec)
            self.assertEqual(rec["ts"], 1060.0)
        self.assertEqual({r["provider"] for r in ka_recs}, {"gps", "network"})

    def test_cached_fix_after_65s_uses_derived_fix_ts_and_skips_db_insert(self):
        dump = """\
  Last Known Locations:
    gps: Location[gps 37.421998,-122.084000 hAcc=5 et=+1h0m0s0ms alt=10.5 vel=1.2]
"""
        writer = _MemoryWriter()
        db_inserts = []
        clock = [1700000000.0]
        uptime = [3600.0]
        cycle_idx = [0]

        def fake_time():
            return clock[0]

        def fake_uptime():
            return uptime[0]

        def fake_dumpsys():
            cycle_idx[0] += 1
            return dump

        def fake_db_insert(ts, f):
            db_inserts.append((ts, dict(f)))
            return True

        def fake_sleep(_dur):
            if cycle_idx[0] >= 2:
                raise _StopLoop()
            clock[0] += 65.0
            uptime[0] += 65.0

        with (
            mock.patch.object(gnss_log, "acquire_lock", return_value=object()),
            mock.patch.object(gnss_log, "open_log_writer", return_value=writer),
            mock.patch.object(gnss_log, "dumpsys_location", side_effect=fake_dumpsys),
            mock.patch.object(gnss_log, "db_insert_fix", side_effect=fake_db_insert),
            mock.patch.object(gnss_log, "_system_uptime_s", side_effect=fake_uptime),
            mock.patch.object(gnss_log.time, "time", side_effect=fake_time),
            mock.patch.object(gnss_log.time, "sleep", side_effect=fake_sleep),
            self.assertRaises(_StopLoop),
        ):
            gnss_log.main()

        fix_recs = [r for r in writer.records if r.get("type") == "fix"]
        ka_recs = [r for r in writer.records if r.get("type") == "fix_keepalive"]
        self.assertEqual(len(fix_recs), 1)
        self.assertEqual(len(ka_recs), 1)
        self.assertEqual(len(db_inserts), 1)
        self.assertAlmostEqual(db_inserts[0][0], 1700000000.0)
        self.assertAlmostEqual(fix_recs[0]["fix_ts"], 1700000000.0)
        self.assertAlmostEqual(ka_recs[0]["fix_ts"], 1700000000.0)
        self.assertEqual(ka_recs[0]["fix"], 0)
        self.assertTrue(ka_recs[0]["cached"])
        self.assertAlmostEqual(ka_recs[0]["ts"], 1700000065.0)

    def test_provider_change_reemits_only_changed_provider(self):
        dump_1 = """\
  Last Known Locations:
    gps: Location[gps 37.421998,-122.084000 hAcc=5 et=+10s]
    network: Location[network 37.422100,-122.084200 acc=20.0 et=+8s]
"""
        dump_2 = """\
  Last Known Locations:
    gps: Location[gps 37.422500,-122.084500 hAcc=4 et=+20s]
    network: Location[network 37.422100,-122.084200 acc=20.0 et=+8s]
"""
        records, db_inserts = self._run_cycles([dump_1, dump_2], step_s=10.0)
        fix_recs = [r for r in records if r.get("type") == "fix"]
        self.assertEqual(len(fix_recs), 3)
        self.assertEqual(len(db_inserts), 3)
        self.assertEqual([r["provider"] for r in fix_recs], ["gps", "network", "gps"])
        self.assertEqual(fix_recs[-1]["ts"], 1010.0)

    def test_empty_output_emits_nofix(self):
        records, db_inserts, sleeps = self._run_cycles_with_sleeps(
            ["", "  Last Known Locations:\n  Geofences:\n"], step_s=10.0
        )
        nofix_recs = [r for r in records if r.get("type") == "nofix"]
        fix_recs = [r for r in records if r.get("type") == "fix"]
        self.assertEqual(len(nofix_recs), 1)
        self.assertEqual(nofix_recs[0]["ts"], 1000.0)
        self.assertEqual(nofix_recs[0]["fix"], 0)
        self.assertEqual(nofix_recs[0]["src"], "dumpsys_location")
        self.assertEqual(sleeps, [10.0, 20.0])
        self.assertEqual(fix_recs, [])
        self.assertEqual(db_inserts, [])

    def test_nofix_exponential_backoff_caps_at_max_cadence(self):
        records, db_inserts, sleeps = self._run_cycles_with_sleeps([""] * 8, step_s=None)
        self.assertEqual(sleeps, [10.0, 20.0, 40.0, 80.0, 160.0, 320.0, 600.0, 600.0])
        self.assertEqual(db_inserts, [])
        nofix_ts = [r["ts"] for r in records if r.get("type") == "nofix"]
        # t=1000 (first), then 1010,1030,1070,1150,1310 suppressed; 1630 (>=600s) and 2230 (>=600s) emitted.
        self.assertEqual(nofix_ts, [1000.0, 1630.0, 2230.0])

    def test_nofix_keepalive_throttles_until_keepalive_interval(self):
        # Fixed 300s step: t=1000 (emit), t=1300 (suppressed, dt=300), t=1600 (emit, dt=600), t=1900 (suppressed).
        records, db_inserts, _sleeps = self._run_cycles_with_sleeps([""] * 4, step_s=300.0)
        nofix_ts = [r["ts"] for r in records if r.get("type") == "nofix"]
        self.assertEqual(nofix_ts, [1000.0, 1600.0])
        self.assertEqual(db_inserts, [])

    def test_fix_arrival_resets_backoff_and_nofix_throttle(self):
        fix_dump = """\
  Last Known Locations:
    gps: Location[gps 37.421998,-122.084000 hAcc=5 et=+10s]
"""
        # 3 empty cycles (backoff 10, 20, 40), then 1 fix (resets to 10), then 2 empty cycles (10, 20).
        outputs = ["", "", "", fix_dump, "", ""]
        records, db_inserts, sleeps = self._run_cycles_with_sleeps(outputs, step_s=None)
        self.assertEqual(sleeps, [10.0, 20.0, 40.0, 10.0, 10.0, 20.0])
        nofix_ts = [r["ts"] for r in records if r.get("type") == "nofix"]
        fix_ts = [r["ts"] for r in records if r.get("type") == "fix"]
        # Empty at 1000 (emit), 1010 (suppressed), 1030 (suppressed),
        # fix at 1070 (resets backoff & last_nofix_ts),
        # empty at 1080 (emits immediately at 10s cadence), 1090 (suppressed).
        self.assertEqual(fix_ts, [1070.0])
        self.assertEqual(nofix_ts, [1000.0, 1080.0])
        self.assertEqual(len(db_inserts), 1)

    def test_nofix_max_cadence_env_override_and_clamping(self):
        with mock.patch.dict(os.environ, {"GNSS_NOFIX_MAX_CADENCE_S": "45"}):
            _records, _db, sleeps = self._run_cycles_with_sleeps([""] * 5, step_s=None)
        self.assertEqual(sleeps, [10.0, 20.0, 40.0, 45.0, 45.0])

        # Positive values below CADENCE_S are floored to CADENCE_S.
        with mock.patch.dict(os.environ, {"GNSS_NOFIX_MAX_CADENCE_S": "3"}):
            _records, _db, sleeps = self._run_cycles_with_sleeps([""] * 3, step_s=None)
        self.assertEqual(sleeps, [10.0, 10.0, 10.0])

        # Invalid, non-positive, or non-finite values clamp to DEFAULT_NOFIX_MAX_CADENCE_S (600).
        for bad_val in ("0", "-10", "abc", "", "nan", "inf"):
            with self.subTest(bad_val=bad_val):
                with mock.patch.dict(os.environ, {"GNSS_NOFIX_MAX_CADENCE_S": bad_val}):
                    _records, _db, sleeps = self._run_cycles_with_sleeps([""] * 8, step_s=None)
                self.assertEqual(sleeps, [10.0, 20.0, 40.0, 80.0, 160.0, 320.0, 600.0, 600.0])


if __name__ == "__main__":
    unittest.main()
