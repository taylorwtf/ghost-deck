"""Unit and integration tests for deck/scout_ingest.py and supervisor registration."""

import errno
import fcntl
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import deck_supervisor  # noqa: E402
import rfdb_fleet  # noqa: E402
import scout_ingest  # noqa: E402


LINEAGEOS_22_TELEPHONY_B66 = """\
Phone Id=0
  mServiceState=0 0 voice home data home T-Mobile T-Mobile 310260
  mSimState=READY
  mCellInfo=[CellInfoLte:{mRegistered=YES mTimeStamp=987654321000ns mCellConnectionStatus=1 CellIdentityLte:{ mCi=44123456 mPci=281 mTac=15432 mEarfcn=66786 mBands=[66] mBandwidth=20000 mMcc=310 mMnc=260 mAlphaLong=T-Mobile mAlphaShort=T-Mobile mAdditionalPlmns={} mCsgInfo=null} CellSignalStrengthLte: rssi=-65 rsrp=-95 rsrq=-11 rssnr=14 cqiTableIndex=2147483647 cqi=2147483647 ta=2147483647 level=3 parametersUseForLevel=0}, CellInfoLte:{mRegistered=NO mTimeStamp=987654321000ns mCellConnectionStatus=0 CellIdentityLte:{ mCi=2147483647 mPci=104 mTac=2147483647 mEarfcn=66786 mBands=[66] mBandwidth=2147483647 mMcc=null mMnc=null mAdditionalPlmns={} mCsgInfo=null} CellSignalStrengthLte: rssi=2147483647 rsrp=-108 rsrq=-15 rssnr=2147483647 cqi=2147483647 ta=2147483647 level=2}]
"""

LINEAGEOS_22_LOCATION = """\
Location Manager State:
  Location Providers:
    gps provider:
      last location=Location[gps 37.774929,-122.419416 hAcc=4.20 et=+1d2h3m4s567ms alt=18.5 vAcc=3.1 vel=1.4 sAcc=0.5 bear=90.0 bAcc=10.0]
      last coarse location=Location[gps 37.770000,-122.420000 hAcc=2000.0 et=+1d2h3m4s567ms]
    network provider:
      last location=Location[network 37.775100,-122.419000 hAcc=25.0 et=+1d2h3m0s0ms]
      last coarse location=Location[network 37.770000,-122.420000 hAcc=2000.0 et=+1d2h3m0s0ms]
"""

LEGACY_LOCATION = """\
Location Manager State:
  Last Known Locations:
    gps: Location[gps 37.421998,-122.084000 hAcc=5.0 et=+10m5s alt=10.5 vel=1.2]
    network: Location[network 37.422100,-122.084200 acc=20.5 et=+10m1s]
  Last Known Locations Coarse Intervals:
    gps: Location[gps 37.400000,-122.000000 hAcc=2000 et=+10m5s]
"""


class _StopLoop(Exception):
    pass


class _MemoryWriter:
    def __init__(self):
        self.records = []

    def write_record(self, rec):
        self.records.append(dict(rec))

    def close(self):
        pass


class TestTelephonyParsing(unittest.TestCase):
    def test_lineageos_22_lte_b66_serving_and_neighbor(self):
        cells = scout_ingest.parse_telephony_cells(LINEAGEOS_22_TELEPHONY_B66)
        self.assertEqual(len(cells), 2)

        serving, neighbor = cells[0], cells[1]
        self.assertTrue(serving["registered"])
        self.assertEqual(serving["pci"], 281)
        self.assertEqual(serving["earfcn"], 66786)
        self.assertEqual(serving["band"], "B66")
        self.assertAlmostEqual(serving["dl_mhz"], 2145.0)
        self.assertEqual(serving["ci"], 44123456)
        self.assertEqual(serving["tac"], 15432)
        self.assertEqual(serving["mcc"], "310")
        self.assertEqual(serving["mnc"], "260")
        self.assertEqual(serving["rsrp"], -95)
        self.assertEqual(serving["rsrq"], -11)
        self.assertEqual(serving["rssi"], -65)
        self.assertEqual(serving["src"], "scout_ingest")

        # Neighbor has Android UNAVAILABLE (2147483647) and null fields -> None, never fabricated
        self.assertFalse(neighbor["registered"])
        self.assertEqual(neighbor["pci"], 104)
        self.assertEqual(neighbor["earfcn"], 66786)
        self.assertEqual(neighbor["band"], "B66")
        self.assertIsNone(neighbor["ci"])
        self.assertIsNone(neighbor["tac"])
        self.assertIsNone(neighbor["mcc"])
        self.assertIsNone(neighbor["mnc"])
        self.assertIsNone(neighbor["rssi"])
        self.assertEqual(neighbor["rsrp"], -108)
        self.assertEqual(neighbor["rsrq"], -15)

        self.assertEqual(
            scout_ingest.parse_sim_state_from_telephony(LINEAGEOS_22_TELEPHONY_B66, cells),
            "READY",
        )

    def test_service_state_fallback_when_cell_info_absent(self):
        dump = """\
Phone Id=0
  mServiceState={mVoiceRegState=0(IN_SERVICE) NetworkRegistrationInfo{ cellIdentity=CellIdentityLte:{ mCi=998877 mPci=281 mTac=1001 mEarfcn=66786 mBands=[66] mMcc=310 mMnc=410 }}}
  mSignalStrength=SignalStrength:{mCdma=Invalid,mGsm=Invalid,mWcdma=Invalid,mTdscdma=Invalid,mLte=CellSignalStrengthLte: rssi=-71 rsrp=-99 rsrq=-12 rssnr=8 cqi=2147483647,mNr=Invalid}
"""
        cells = scout_ingest.parse_telephony_cells(dump)
        self.assertEqual(len(cells), 1)
        c = cells[0]
        self.assertEqual(c["pci"], 281)
        self.assertEqual(c["earfcn"], 66786)
        self.assertEqual(c["band"], "B66")
        self.assertEqual(c["ci"], 998877)
        self.assertEqual(c["tac"], 1001)
        self.assertEqual(c["mcc"], "310")
        self.assertEqual(c["mnc"], "410")
        self.assertEqual(c["rsrp"], -99)
        self.assertEqual(c["rsrq"], -12)
        self.assertEqual(c["rssi"], -71)
        self.assertTrue(c["registered"])

    def test_missing_and_out_of_range_fields_stay_none(self):
        dump = """\
  mCellInfo=[CellInfoLte:{mRegistered=YES CellIdentityLte:{ mCi=2147483647 mPci=281 mTac=2147483647 mEarfcn=2147483647 mBands=[] mMcc=2147483647 mMnc=null} CellSignalStrengthLte: rssi=99 rsrp=2147483647 rsrq=2147483647}]
"""
        cells = scout_ingest.parse_telephony_cells(dump)
        self.assertEqual(len(cells), 1)
        c = cells[0]
        self.assertEqual(c["pci"], 281)
        self.assertIsNone(c["earfcn"])
        self.assertIsNone(c["band"])
        self.assertIsNone(c["dl_mhz"])
        self.assertIsNone(c["ci"])
        self.assertIsNone(c["tac"])
        self.assertIsNone(c["mcc"])
        self.assertIsNone(c["mnc"])
        self.assertIsNone(c["rsrp"])
        self.assertIsNone(c["rsrq"])
        self.assertIsNone(c["rssi"])

    def test_empty_or_sim_absent_yields_no_cells(self):
        self.assertEqual(scout_ingest.parse_telephony_cells(""), [])
        self.assertEqual(
            scout_ingest.parse_telephony_cells("Phone Id=0\n  mServiceState=3 3 voice off\n  mCellInfo=[]\n"),
            [],
        )


class TestLocationParsing(unittest.TestCase):
    def test_android_15_location_providers_ignores_coarse(self):
        fixes = scout_ingest.parse_scout_fixes(LINEAGEOS_22_LOCATION)
        self.assertEqual(len(fixes), 2)
        self.assertEqual({f["provider"] for f in fixes}, {"gps", "network"})

        best = scout_ingest.select_freshest_fix(fixes)
        self.assertIsNotNone(best)
        self.assertEqual(best["provider"], "gps")
        self.assertAlmostEqual(best["lat"], 37.774929)
        self.assertAlmostEqual(best["lon"], -122.419416)
        self.assertAlmostEqual(best["alt_m"], 18.5)
        self.assertAlmostEqual(best["speed_mps"], 1.4)
        self.assertAlmostEqual(best["accuracy_m"], 4.2)
        self.assertEqual(best["reported_time"], "+1d2h3m4s567ms")

    def test_legacy_last_known_locations_reused_from_gnss_log(self):
        fixes = scout_ingest.parse_scout_fixes(LEGACY_LOCATION)
        self.assertEqual(len(fixes), 2)
        best = scout_ingest.select_freshest_fix(fixes)
        self.assertEqual(best["provider"], "gps")
        self.assertAlmostEqual(best["lat"], 37.421998)
        self.assertAlmostEqual(best["lon"], -122.084000)

    def test_invalid_coordinates_rejected(self):
        bad = """\
Location Manager State:
  Location Providers:
    gps provider:
      last location=Location[gps NaN,-122.0 hAcc=5]
      last location=Location[gps 95.0,-122.0 hAcc=5]
"""
        self.assertEqual(scout_ingest.parse_scout_fixes(bad), [])
        self.assertIsNone(scout_ingest.select_freshest_fix([]))

    def test_fresh_fused_beats_stale_gps(self):
        dump = """\
Location Manager State:
  Location Providers:
    gps provider:
      last location=Location[gps 37.774929,-122.419416 hAcc=4.20 et=+1d0h0m0s0ms alt=18.5]
    fused provider:
      last location=Location[fused 37.780000,-122.410000 hAcc=12.0 et=+1d2h3m4s567ms alt=20.0]
"""
        fixes = scout_ingest.parse_scout_fixes(dump)
        self.assertEqual(len(fixes), 2)
        best = scout_ingest.select_freshest_fix(fixes)
        self.assertIsNotNone(best)
        self.assertEqual(best["provider"], "fused")
        self.assertAlmostEqual(best["lat"], 37.780000)
        self.assertAlmostEqual(best["lon"], -122.410000)

    def test_gps_within_freshness_window_beats_slightly_newer_fused(self):
        dump = """\
Location Manager State:
  Location Providers:
    gps provider:
      last location=Location[gps 37.774929,-122.419416 hAcc=4.20 et=+1d2h3m0s0ms]
    fused provider:
      last location=Location[fused 37.780000,-122.410000 hAcc=12.0 et=+1d2h3m10s0ms]
"""
        fixes = scout_ingest.parse_scout_fixes(dump)
        best = scout_ingest.select_freshest_fix(fixes)
        self.assertIsNotNone(best)
        self.assertEqual(best["provider"], "gps")
        self.assertAlmostEqual(best["lat"], 37.774929)

    def test_select_freshest_fix_falls_back_when_no_parseable_et(self):
        fixes = [
            {"provider": "fused", "reported_time": None, "lat": 37.78, "lon": -122.41},
            {"provider": "gps", "reported_time": "2026-01-01 00:00:00", "lat": 37.77, "lon": -122.42},
            {"provider": "gps", "reported_time": None, "lat": 37.76, "lon": -122.43},
        ]
        best = scout_ingest.select_freshest_fix(fixes)
        self.assertIsNotNone(best)
        self.assertEqual(best["provider"], "gps")
        self.assertAlmostEqual(best["lat"], 37.76)


class TestTrustedConfig(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        os.chmod(self.tmpdir.name, 0o700)

    def test_env_var_config_overrides_file(self):
        cfg_path = os.path.join(self.tmpdir.name, "scout_config.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"target": "10.0.0.2:5555", "cadence_s": 15}, fh)
        os.chmod(cfg_path, 0o600)

        with mock.patch.dict(os.environ, {"SCOUT_ADB_TARGET": "192.168.43.1:5555"}, clear=False):
            cfg = scout_ingest.load_scout_config(config_path=cfg_path, require_root_owner=False)
        self.assertEqual(cfg["target"], "192.168.43.1:5555")
        self.assertEqual(cfg["source"], "env")
        self.assertEqual(cfg["cadence_s"], 15.0)

    def test_trusted_config_file_loaded_when_env_unset(self):
        cfg_path = os.path.join(self.tmpdir.name, "scout_config.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"target": "192.168.43.1:5555", "cadence_s": 12, "adb_timeout_s": 8}, fh)
        os.chmod(cfg_path, 0o600)

        with mock.patch.dict(os.environ, {"SCOUT_ADB_TARGET": ""}, clear=False):
            cfg = scout_ingest.load_scout_config(config_path=cfg_path, require_root_owner=False)
        self.assertEqual(cfg["target"], "192.168.43.1:5555")
        self.assertEqual(cfg["source"], "config_file")
        self.assertEqual(cfg["cadence_s"], 12.0)
        self.assertEqual(cfg["adb_timeout_s"], 8.0)

    def test_group_writable_or_symlinked_config_rejected_cleanly(self):
        cfg_path = os.path.join(self.tmpdir.name, "scout_config.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump({"target": "192.168.43.1:5555"}, fh)
        os.chmod(cfg_path, 0o660)

        with mock.patch.dict(os.environ, {"SCOUT_ADB_TARGET": ""}, clear=False):
            cfg = scout_ingest.load_scout_config(config_path=cfg_path, require_root_owner=False)
        self.assertIsNone(cfg["target"])
        self.assertEqual(cfg["source"], "unconfigured")
        self.assertIn("trusted config rejected", cfg["error"])

        os.chmod(cfg_path, 0o600)
        sym_path = os.path.join(self.tmpdir.name, "sym_config.json")
        os.symlink(cfg_path, sym_path)
        with mock.patch.dict(os.environ, {"SCOUT_ADB_TARGET": ""}, clear=False):
            cfg_sym = scout_ingest.load_scout_config(config_path=sym_path, require_root_owner=False)
        self.assertIsNone(cfg_sym["target"])
        self.assertIn("trusted config rejected", cfg_sym["error"])

    def test_invalid_adb_targets_rejected(self):
        for bad in ("", "   ", "-e", "192.168.1.1;rm -rf /", "192.168.1.1:99999", "host name:5555"):
            self.assertIsNone(scout_ingest.validate_adb_target(bad), f"expected None for {bad!r}")
        self.assertEqual(scout_ingest.validate_adb_target("192.168.43.1:5555"), "192.168.43.1:5555")


class TestAdbPollingAndTimeouts(unittest.TestCase):
    def test_adb_connect_timeout_handled(self):
        with mock.patch.object(
            scout_ingest.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["adb", "connect", "10.0.0.2:5555"], timeout=5),
        ):
            res = scout_ingest.poll_scout("10.0.0.2:5555", timeout_s=5.0, connect_timeout_s=5.0)
        self.assertFalse(res["ok"])
        self.assertFalse(res["connected"])
        self.assertIn("timed out", res["error"])
        self.assertEqual(res["cells"], [])
        self.assertIsNone(res["gnss"])

    def test_adb_shell_timeout_marks_disconnected(self):
        with mock.patch.object(
            scout_ingest.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["adb", "-s", "10.0.0.2:5555", "shell"], timeout=5),
        ):
            res = scout_ingest.poll_scout("10.0.0.2:5555", timeout_s=5.0, connected=True)
        self.assertFalse(res["ok"])
        self.assertFalse(res["connected"])
        self.assertIn("timed out", res["error"])

    def test_adb_offline_error_detected(self):
        completed = subprocess.CompletedProcess(
            args=["adb", "-s", "10.0.0.2:5555", "shell", "dumpsys", "telephony.registry"],
            returncode=1,
            stdout="",
            stderr="error: device '10.0.0.2:5555' not found\n",
        )
        with mock.patch.object(scout_ingest.subprocess, "run", return_value=completed):
            res = scout_ingest.poll_scout("10.0.0.2:5555", connected=True)
        self.assertFalse(res["ok"])
        self.assertFalse(res["connected"])
        self.assertIn("not found", res["error"])

    def test_backoff_is_bounded(self):
        self.assertEqual(scout_ingest.compute_backoff_s(10.0, 1), 10.0)
        self.assertEqual(scout_ingest.compute_backoff_s(10.0, 2), 20.0)
        self.assertEqual(scout_ingest.compute_backoff_s(10.0, 3), 40.0)
        self.assertEqual(scout_ingest.compute_backoff_s(10.0, 10), scout_ingest.MAX_BACKOFF_S)

    def test_location_timeout_preserves_telephony_and_stays_connected(self):
        tel_ok = subprocess.CompletedProcess(
            args=["adb", "-s", "10.0.0.2:5555", "shell", "dumpsys", "telephony.registry"],
            returncode=0,
            stdout=LINEAGEOS_22_TELEPHONY_B66,
            stderr="",
        )
        with mock.patch.object(
            scout_ingest.subprocess,
            "run",
            side_effect=[
                tel_ok,
                subprocess.TimeoutExpired(
                    cmd=["adb", "-s", "10.0.0.2:5555", "shell", "dumpsys", "location"],
                    timeout=5,
                ),
            ],
        ):
            res = scout_ingest.poll_scout("10.0.0.2:5555", timeout_s=5.0, connected=True)
        self.assertTrue(res["ok"])
        self.assertTrue(res["connected"])
        self.assertIsNone(res["error"])
        self.assertIn("timed out", res["location_error"])
        self.assertEqual(len(res["cells"]), 2)
        self.assertEqual(res["cells"][0]["pci"], 281)
        self.assertEqual(res["sim"], "READY")
        self.assertEqual(res["fixes"], [])
        self.assertIsNone(res["gnss"])

    def test_location_adb_disconnect_preserves_telephony_and_marks_disconnected(self):
        tel_ok = subprocess.CompletedProcess(
            args=["adb", "-s", "10.0.0.2:5555", "shell", "dumpsys", "telephony.registry"],
            returncode=0,
            stdout=LINEAGEOS_22_TELEPHONY_B66,
            stderr="",
        )
        for stderr_msg in ("error: device offline\n", "error: device '10.0.0.2:5555' not found\n"):
            loc_fail = subprocess.CompletedProcess(
                args=["adb", "-s", "10.0.0.2:5555", "shell", "dumpsys", "location"],
                returncode=1,
                stdout="",
                stderr=stderr_msg,
            )
            with mock.patch.object(
                scout_ingest.subprocess,
                "run",
                side_effect=[tel_ok, loc_fail],
            ):
                res = scout_ingest.poll_scout("10.0.0.2:5555", timeout_s=5.0, connected=True)
            self.assertTrue(res["ok"])
            self.assertFalse(res["connected"])
            self.assertIsNone(res["error"])
            self.assertIn(stderr_msg.strip(), res["location_error"])
            self.assertEqual(len(res["cells"]), 2)
            self.assertEqual(res["sim"], "READY")
            self.assertEqual(res["fixes"], [])
            self.assertIsNone(res["gnss"])


class TestDaemonLoopAndDeckServerIntegration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = os.path.join(self.tmpdir.name, "rf.db")

    def _run_main_cycles(self, configs, poll_results, step_s=10.0):
        writer = _MemoryWriter()
        clock = [time.time()]
        cycle_idx = [0]
        sleeps = []

        def fake_time():
            return clock[0]

        def fake_load_cfg():
            idx = min(cycle_idx[0], len(configs) - 1)
            return dict(configs[idx])

        def fake_poll(*_args, **_kwargs):
            idx = min(cycle_idx[0], len(poll_results) - 1)
            return dict(poll_results[idx])

        def fake_sleep(dur):
            sleeps.append(dur)
            cycle_idx[0] += 1
            if cycle_idx[0] >= max(len(configs), len(poll_results)):
                raise _StopLoop()
            clock[0] += step_s

        with (
            mock.patch.object(scout_ingest, "RFDB", self.db_path),
            mock.patch.object(scout_ingest, "acquire_lock", return_value=mock.MagicMock()),
            mock.patch.object(scout_ingest, "open_log_writer", return_value=writer),
            mock.patch.object(scout_ingest, "load_scout_config", side_effect=fake_load_cfg),
            mock.patch.object(scout_ingest, "poll_scout", side_effect=fake_poll),
            mock.patch.object(scout_ingest.time, "time", side_effect=fake_time),
            mock.patch.object(scout_ingest.time, "sleep", side_effect=fake_sleep),
            self.assertRaises(_StopLoop),
        ):
            scout_ingest.main()

        return writer.records, sleeps

    def test_unconfigured_and_offline_write_zero_synthetic_rows_and_recover(self):
        cfg_unconf = {
            "target": None,
            "cadence_s": 10.0,
            "adb_timeout_s": 10.0,
            "adb_connect_timeout_s": 10.0,
            "adb_bin": "adb",
            "source": "unconfigured",
            "error": None,
        }
        cfg_conf = dict(cfg_unconf, target="192.168.43.1:5555", source="env")

        offline_res = {
            "ok": False,
            "connected": False,
            "error": "cannot connect to 192.168.43.1:5555",
            "cells": [],
            "sim": "UNKNOWN",
            "fixes": [],
            "gnss": None,
        }
        cells = scout_ingest.parse_telephony_cells(LINEAGEOS_22_TELEPHONY_B66)
        fixes = scout_ingest.parse_scout_fixes(LINEAGEOS_22_LOCATION)
        online_res = {
            "ok": True,
            "connected": True,
            "error": None,
            "cells": cells,
            "sim": "READY",
            "fixes": fixes,
            "gnss": scout_ingest.select_freshest_fix(fixes),
        }

        # Cycle 0: unconfigured, Cycle 1: offline, Cycle 2: offline (backoff increases)
        records, sleeps = self._run_main_cycles(
            [cfg_unconf, cfg_conf, cfg_conf],
            [offline_res, offline_res, offline_res],
        )
        standby_recs = [r for r in records if r.get("type") == "standby"]
        self.assertEqual([r["status"] for r in standby_recs], ["unconfigured", "offline"])
        self.assertGreater(sleeps[2], sleeps[0])

        # Verify zero gnss or cells rows were created
        conn = sqlite3.connect(self.db_path)
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("gnss", tables)
            self.assertNotIn("cells", tables)
            evts = conn.execute("SELECT src, kind FROM events").fetchall()
            self.assertEqual(evts, [("scout_ingest", "scout_standby"), ("scout_ingest", "scout_offline")])
        finally:
            conn.close()

        # Now run a recovery cycle: offline -> online
        rec2, _ = self._run_main_cycles([cfg_conf, cfg_conf], [offline_res, online_res])
        samples = [r for r in rec2 if r.get("type") == "sample"]
        self.assertEqual(len(samples), 1)
        self.assertEqual(samples[0]["fix"], 1)
        self.assertEqual(samples[0]["cell_count"], 2)
        self.assertAlmostEqual(samples[0]["gnss"]["lat"], 37.774929)
        self.assertEqual(samples[0]["cells"][0]["pci"], 281)

        # Verify deck_server exports and lte_truth() serve the live Scout rows without schema changes
        with mock.patch.object(deck_server, "RFDB", self.db_path):
            gj = json.loads(deck_server.geojson_export())
            self.assertEqual(gj["type"], "FeatureCollection")
            self.assertEqual(len(gj["features"]), 1)
            feat = gj["features"][0]
            self.assertEqual(feat["geometry"]["type"], "Point")
            self.assertAlmostEqual(feat["geometry"]["coordinates"][0], -122.419416)
            self.assertAlmostEqual(feat["geometry"]["coordinates"][1], 37.774929)
            self.assertAlmostEqual(feat["properties"]["alt"], 18.5)
            self.assertIsNone(feat["properties"]["sats"])
            self.assertIsNone(feat["properties"]["cn0"])

            csv_text = deck_server.csv_export("gnss")
            csv_lines = [ln for ln in csv_text.splitlines() if ln.strip()]
            self.assertEqual(len(csv_lines), 2)
            self.assertIn("37.774929", csv_lines[1])
            self.assertIn("-122.419416", csv_lines[1])

            truth = deck_server.lte_truth(hours=24)
            self.assertEqual(truth["sim"], "READY")
            self.assertEqual(truth["total_cells"], 2)
            pcis = {c["pci"] for c in truth["cells"]}
            self.assertEqual(pcis, {281, 104})
            earfcns = {c["earfcn"] for c in truth["cells"]}
            self.assertEqual(earfcns, {66786})

        # Loopback security preserved
        self.assertEqual(deck_server.DEFAULT_BIND_HOST, "127.0.0.1")

    def test_partial_location_failure_persists_cells_and_propagates_connected_state(self):
        cfg = {
            "target": "192.168.43.1:5555",
            "cadence_s": 10.0,
            "adb_timeout_s": 10.0,
            "adb_connect_timeout_s": 10.0,
            "adb_bin": "adb",
            "source": "env",
            "error": None,
        }
        cells = scout_ingest.parse_telephony_cells(LINEAGEOS_22_TELEPHONY_B66)
        fixes = scout_ingest.parse_scout_fixes(LINEAGEOS_22_LOCATION)
        best_fix = scout_ingest.select_freshest_fix(fixes)

        poll_results = [
            {
                "ok": True,
                "connected": True,
                "error": None,
                "location_error": "adb shell dumpsys location timed out after 10.0s",
                "cells": cells,
                "sim": "READY",
                "fixes": [],
                "gnss": None,
            },
            {
                "ok": True,
                "connected": False,
                "error": None,
                "location_error": "error: device offline",
                "cells": cells,
                "sim": "READY",
                "fixes": [],
                "gnss": None,
            },
            {
                "ok": True,
                "connected": True,
                "error": None,
                "location_error": None,
                "cells": cells,
                "sim": "READY",
                "fixes": fixes,
                "gnss": best_fix,
            },
        ]

        writer = _MemoryWriter()
        clock = [time.time()]
        cycle_idx = [0]
        sleeps = []
        connected_args = []

        def fake_poll(*_args, **kwargs):
            connected_args.append(kwargs.get("connected"))
            idx = min(cycle_idx[0], len(poll_results) - 1)
            return dict(poll_results[idx])

        def fake_sleep(dur):
            sleeps.append(dur)
            cycle_idx[0] += 1
            if cycle_idx[0] >= len(poll_results):
                raise _StopLoop()
            clock[0] += 10.0

        with (
            mock.patch.object(scout_ingest, "RFDB", self.db_path),
            mock.patch.object(scout_ingest, "acquire_lock", return_value=mock.MagicMock()),
            mock.patch.object(scout_ingest, "open_log_writer", return_value=writer),
            mock.patch.object(scout_ingest, "load_scout_config", return_value=dict(cfg)),
            mock.patch.object(scout_ingest, "poll_scout", side_effect=fake_poll),
            mock.patch.object(scout_ingest.time, "time", side_effect=lambda: clock[0]),
            mock.patch.object(scout_ingest.time, "sleep", side_effect=fake_sleep),
            self.assertRaises(_StopLoop),
        ):
            scout_ingest.main()

        # Cycle 0 starts disconnected, cycle 1 stays connected, cycle 2 reconnects after ADB disconnect
        self.assertEqual(connected_args, [False, True, False])
        self.assertEqual(sleeps, [10.0, 10.0, 10.0])

        samples = [r for r in writer.records if r.get("type") == "sample"]
        self.assertEqual(len(samples), 3)
        self.assertIn("timed out", samples[0]["location_error"])
        self.assertFalse(samples[0]["gnss_fresh"])
        self.assertEqual(samples[0]["cell_count"], 2)
        self.assertEqual(samples[1]["location_error"], "error: device offline")
        self.assertFalse(samples[1]["gnss_fresh"])
        self.assertIsNone(samples[2]["location_error"])
        self.assertTrue(samples[2]["gnss_fresh"])

        conn = sqlite3.connect(self.db_path)
        try:
            cell_rows = conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0]
            gnss_rows = conn.execute("SELECT COUNT(*) FROM gnss").fetchone()[0]
            evts = [r[0] for r in conn.execute("SELECT kind FROM events").fetchall()]
            self.assertEqual(cell_rows, 3)
            self.assertEqual(gnss_rows, 1)
            self.assertNotIn("scout_offline", evts)
            self.assertIn("scout_online", evts)
        finally:
            conn.close()

    def test_repeated_cached_gnss_fix_over_60s_does_not_restamp_rfdb(self):
        cfg = {
            "target": "192.168.43.1:5555",
            "cadence_s": 10.0,
            "adb_timeout_s": 10.0,
            "adb_connect_timeout_s": 10.0,
            "adb_bin": "adb",
            "source": "env",
            "error": None,
        }
        cells = scout_ingest.parse_telephony_cells(LINEAGEOS_22_TELEPHONY_B66)
        fixes = scout_ingest.parse_scout_fixes(LINEAGEOS_22_LOCATION)
        cached_fix = scout_ingest.select_freshest_fix(fixes)
        updated_fix = dict(
            cached_fix,
            lat=37.775500,
            lon=-122.418900,
            reported_time="+1d2h4m35s0ms",
        )

        cached_res = {
            "ok": True,
            "connected": True,
            "error": None,
            "location_error": None,
            "cells": cells,
            "sim": "READY",
            "fixes": [cached_fix],
            "gnss": cached_fix,
        }
        updated_res = {
            "ok": True,
            "connected": True,
            "error": None,
            "location_error": None,
            "cells": cells,
            "sim": "READY",
            "fixes": [updated_fix],
            "gnss": updated_fix,
        }

        # 6 identical cycles spanning 75s (> 60s), followed by 1 updated fix at 90s
        poll_results = [cached_res] * 6 + [updated_res]
        records, _ = self._run_main_cycles([cfg] * len(poll_results), poll_results, step_s=15.0)

        samples = [r for r in records if r.get("type") == "sample"]
        self.assertEqual(len(samples), 7)
        self.assertEqual(
            [s["gnss_fresh"] for s in samples],
            [True, False, False, False, False, False, True],
        )

        conn = sqlite3.connect(self.db_path)
        try:
            gnss_rows = conn.execute("SELECT lat, lon FROM gnss ORDER BY ts").fetchall()
            self.assertEqual(len(gnss_rows), 2)
            self.assertAlmostEqual(gnss_rows[0][0], 37.774929)
            self.assertAlmostEqual(gnss_rows[1][0], 37.775500)
        finally:
            conn.close()

    def test_migrated_rfdb_exports_and_node_id_filtering(self):
        node_id = "scout-node-1"
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TABLE gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL)"
            )
            conn.execute("CREATE TABLE cells(ts REAL,sim TEXT,data TEXT)")
            conn.execute("CREATE TABLE events(ts REAL,src TEXT,kind TEXT,data TEXT)")
            rfdb_fleet.migrate_rfdb_node_provenance(conn, default_node_id=node_id)
        finally:
            conn.close()

        cells = scout_ingest.parse_telephony_cells(LINEAGEOS_22_TELEPHONY_B66)
        fixes = scout_ingest.parse_scout_fixes(LINEAGEOS_22_LOCATION)
        best_fix = scout_ingest.select_freshest_fix(fixes)
        cfg_conf = {
            "target": "192.168.43.1:5555",
            "cadence_s": 10.0,
            "adb_timeout_s": 10.0,
            "adb_connect_timeout_s": 10.0,
            "adb_bin": "adb",
            "source": "env",
            "error": None,
        }
        online_res = {
            "ok": True,
            "connected": True,
            "error": None,
            "cells": cells,
            "sim": "READY",
            "fixes": fixes,
            "gnss": best_fix,
        }

        with mock.patch.dict(os.environ, {"DECK_NODE_ID": node_id}, clear=False):
            records, _ = self._run_main_cycles([cfg_conf], [online_res])
            self.assertTrue(any(r.get("type") == "sample" for r in records))

            conn = sqlite3.connect(self.db_path)
            try:
                gnss_rows = conn.execute("SELECT lat, lon, node_id FROM gnss").fetchall()
                self.assertEqual(len(gnss_rows), 1)
                self.assertAlmostEqual(gnss_rows[0][0], 37.774929)
                self.assertAlmostEqual(gnss_rows[0][1], -122.419416)
                self.assertEqual(gnss_rows[0][2], node_id)

                cell_rows = conn.execute("SELECT sim, node_id FROM cells").fetchall()
                self.assertEqual(cell_rows, [("READY", node_id)])

                evt_rows = conn.execute(
                    "SELECT src, kind, node_id FROM events ORDER BY rowid"
                ).fetchall()
                self.assertEqual(
                    evt_rows,
                    [
                        ("scout_ingest", "scout_online", node_id),
                        ("scout_ingest", "scout_cell_change", node_id),
                    ],
                )
            finally:
                conn.close()

            with mock.patch.object(deck_server, "RFDB", self.db_path):
                gj = json.loads(deck_server.geojson_export(node_id=node_id))
                self.assertEqual(len(gj["features"]), 1)
                feat = gj["features"][0]
                self.assertAlmostEqual(feat["geometry"]["coordinates"][0], -122.419416)
                self.assertAlmostEqual(feat["geometry"]["coordinates"][1], 37.774929)
                self.assertEqual(feat["properties"]["node_id"], node_id)

                gj_other = json.loads(deck_server.geojson_export(node_id="other-node"))
                self.assertEqual(gj_other["features"], [])

                for tbl in ("gnss", "cells", "events"):
                    csv_match = [
                        ln for ln in deck_server.csv_export(tbl, node_id=node_id).splitlines() if ln.strip()
                    ]
                    self.assertIn("node_id", csv_match[0].split(","))
                    self.assertGreaterEqual(len(csv_match), 2)
                    self.assertTrue(all(node_id in ln for ln in csv_match[1:]))

                    csv_other = [
                        ln for ln in deck_server.csv_export(tbl, node_id="other-node").splitlines() if ln.strip()
                    ]
                    self.assertEqual(len(csv_other), 1)

                truth = deck_server.lte_truth(hours=24)
                self.assertEqual(truth["sim"], "READY")
                self.assertEqual(truth["total_cells"], 2)
                self.assertEqual({c["pci"] for c in truth["cells"]}, {281, 104})

    def test_unmigrated_legacy_tables_auto_migrated_on_insert(self):
        node_id = "legacy-node-7"
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "CREATE TABLE gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL)"
            )
            conn.execute(
                "INSERT INTO gnss VALUES(1000.0, 37.0, -122.0, 5.0, NULL, NULL)"
            )
            conn.execute("CREATE TABLE cells(ts REAL,sim TEXT,data TEXT)")
            conn.execute("CREATE TABLE events(ts REAL,src TEXT,kind TEXT,data TEXT)")
            conn.commit()
        finally:
            conn.close()

        cells = scout_ingest.parse_telephony_cells(LINEAGEOS_22_TELEPHONY_B66)
        fixes = scout_ingest.parse_scout_fixes(LINEAGEOS_22_LOCATION)
        best_fix = scout_ingest.select_freshest_fix(fixes)

        with mock.patch.dict(os.environ, {"DECK_NODE_ID": node_id}, clear=False):
            self.assertTrue(scout_ingest.db_insert_fix(2000.0, best_fix, db_path=self.db_path))
            self.assertTrue(scout_ingest.db_insert_cells(2000.0, "READY", cells, db_path=self.db_path))
            self.assertTrue(
                scout_ingest.db_insert_event(2000.0, "scout_online", {"status": "online"}, db_path=self.db_path)
            )

        conn = sqlite3.connect(self.db_path)
        try:
            for tbl in ("gnss", "cells", "events"):
                self.assertTrue(rfdb_fleet.table_has_column(conn, tbl, "node_id"))
            gnss_rows = conn.execute("SELECT ts, node_id FROM gnss ORDER BY ts").fetchall()
            self.assertEqual(gnss_rows, [(1000.0, node_id), (2000.0, node_id)])
            self.assertEqual(
                conn.execute("SELECT node_id FROM cells").fetchall(), [(node_id,)]
            )
            self.assertEqual(
                conn.execute("SELECT node_id FROM events").fetchall(), [(node_id,)]
            )
        finally:
            conn.close()

    def test_write_failures_log_to_stderr_increment_db_errors_and_retry_fix(self):
        cells = scout_ingest.parse_telephony_cells(LINEAGEOS_22_TELEPHONY_B66)
        fixes = scout_ingest.parse_scout_fixes(LINEAGEOS_22_LOCATION)
        best_fix = scout_ingest.select_freshest_fix(fixes)

        # Direct helper calls log table name and SQLite error to stderr
        err_buf = io.StringIO()
        with (
            mock.patch.object(
                scout_ingest,
                "_open_rfdb",
                side_effect=sqlite3.OperationalError("database is locked"),
            ),
            mock.patch.object(sys, "stderr", err_buf),
        ):
            self.assertFalse(scout_ingest.db_insert_fix(1000.0, best_fix, db_path=self.db_path))
            self.assertFalse(scout_ingest.db_insert_cells(1000.0, "READY", cells, db_path=self.db_path))
            self.assertFalse(scout_ingest.db_insert_event(1000.0, "scout_online", {}, db_path=self.db_path))

        stderr_text = err_buf.getvalue()
        self.assertIn("gnss", stderr_text)
        self.assertIn("cells", stderr_text)
        self.assertIn("events", stderr_text)
        self.assertIn("database is locked", stderr_text)

        # Daemon loop: transient DB error on cycle 0 does not advance last_fix_key,
        # so cycle 1 retries and persists the identical fix, and the heartbeat
        # reports db_errors.
        cfg_conf = {
            "target": "192.168.43.1:5555",
            "cadence_s": 10.0,
            "adb_timeout_s": 10.0,
            "adb_connect_timeout_s": 10.0,
            "adb_bin": "adb",
            "source": "env",
            "error": None,
        }
        online_res = {
            "ok": True,
            "connected": True,
            "error": None,
            "cells": cells,
            "sim": "READY",
            "fixes": fixes,
            "gnss": best_fix,
        }

        real_open = scout_ingest._open_rfdb
        open_calls = [0]

        def flaky_open(db_path=None):
            open_calls[0] += 1
            # Fail all 4 DB writes during cycle 0 (scout_online, gnss, cells, scout_cell_change)
            if open_calls[0] <= 4:
                raise sqlite3.OperationalError("database is locked")
            return real_open(db_path)

        out_buf = io.StringIO()
        loop_err_buf = io.StringIO()
        with (
            mock.patch.object(scout_ingest, "_open_rfdb", side_effect=flaky_open),
            mock.patch.object(scout_ingest, "HEARTBEAT_S", 5.0),
            mock.patch.object(sys, "stdout", out_buf),
            mock.patch.object(sys, "stderr", loop_err_buf),
        ):
            self._run_main_cycles([cfg_conf, cfg_conf], [online_res, online_res], step_s=10.0)

        self.assertIn("database is locked", loop_err_buf.getvalue())
        self.assertIn("db_errors=4", out_buf.getvalue())
        self.assertIn("fixes=1", out_buf.getvalue())

        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM gnss").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 1)
            evts = conn.execute("SELECT kind FROM events").fetchall()
            self.assertEqual(evts, [("scout_cell_change",)])
        finally:
            conn.close()


class TestLockfileAndSupervisorRegistration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)

    def test_lockfile_path_permissions_symlink_and_contention(self):
        self.assertEqual(scout_ingest.LOCK, "/root/deck/scout_ingest.lock")
        lock_path = os.path.join(self.tmpdir.name, "scout_ingest.lock")

        lf = scout_ingest.acquire_lock(lock_path)
        self.assertIsNotNone(lf)
        try:
            self.assertEqual(stat.S_IMODE(os.lstat(lock_path).st_mode), 0o600)
            # Second acquire on same held lock returns None
            self.assertIsNone(scout_ingest.acquire_lock(lock_path))
        finally:
            lf.close()

        # Symlink lockfile refused with ELOOP
        canary = os.path.join(self.tmpdir.name, "canary.txt")
        with open(canary, "w", encoding="utf-8") as fh:
            fh.write("KEEP\n")
        sym_lock = os.path.join(self.tmpdir.name, "sym.lock")
        os.symlink(canary, sym_lock)
        with self.assertRaises(OSError) as ctx:
            scout_ingest.acquire_lock(sym_lock)
        self.assertEqual(ctx.exception.errno, errno.ELOOP)
        with open(canary, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "KEEP\n")

    def test_registered_in_deck_supervisor_core_and_shed(self):
        self.assertIn("scout_ingest.py", deck_supervisor.CORE_DAEMON_REL)
        self.assertIn("scout_ingest.py", deck_supervisor.SHED_DAEMON_REL)
        self.assertTrue(
            any(p.endswith("/scout_ingest.py") for p in deck_supervisor.DAEMONS)
        )


if __name__ == "__main__":
    unittest.main()
