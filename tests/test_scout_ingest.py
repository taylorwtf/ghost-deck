"""Unit and integration tests for deck/scout_ingest.py and supervisor registration."""

import errno
import fcntl
import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import deck_supervisor  # noqa: E402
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
        for bad in (
            "",
            "   ",
            "-e",
            "192.168.1.1;rm -rf /",
            "192.168.1.1:0",
            "192.168.1.1:65536",
            "192.168.1.1:99999",
            "[fe80::1]:0",
            "[fe80::1]:65536",
            "host name:5555",
        ):
            self.assertIsNone(scout_ingest.validate_adb_target(bad), f"expected None for {bad!r}")
        self.assertEqual(scout_ingest.validate_adb_target("192.168.43.1:5555"), "192.168.43.1:5555")

    def test_bare_adb_targets_normalized_with_default_port(self):
        self.assertEqual(scout_ingest.DEFAULT_ADB_PORT, 5555)
        self.assertEqual(scout_ingest.validate_adb_target("192.168.43.1"), "192.168.43.1:5555")
        self.assertEqual(scout_ingest.validate_adb_target("  10.0.0.5  "), "10.0.0.5:5555")
        self.assertEqual(scout_ingest.validate_adb_target("scout.local"), "scout.local:5555")
        self.assertEqual(scout_ingest.validate_adb_target("[fe80::1]"), "[fe80::1]:5555")
        # Explicit valid ports remain unchanged
        self.assertEqual(scout_ingest.validate_adb_target("192.168.43.1:5556"), "192.168.43.1:5556")
        self.assertEqual(scout_ingest.validate_adb_target("scout.local:1"), "scout.local:1")
        self.assertEqual(scout_ingest.validate_adb_target("[fe80::1]:65535"), "[fe80::1]:65535")

        with mock.patch.dict(os.environ, {"SCOUT_ADB_TARGET": "192.168.43.1"}, clear=False):
            cfg = scout_ingest.load_scout_config(
                config_path=os.path.join(self.tmpdir.name, "missing.json"),
                require_root_owner=False,
            )
        self.assertEqual(cfg["target"], "192.168.43.1:5555")
        self.assertEqual(cfg["source"], "env")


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

    def test_adb_disconnect_handles_success_timeout_and_oserror(self):
        ok_proc = subprocess.CompletedProcess(
            args=["adb", "disconnect", "10.0.0.2:5555"],
            returncode=0,
            stdout="disconnected 10.0.0.2:5555\n",
            stderr="",
        )
        with mock.patch.object(scout_ingest.subprocess, "run", return_value=ok_proc) as run_mock:
            ok, detail = scout_ingest.adb_disconnect("10.0.0.2:5555", timeout_s=4.0)
        self.assertTrue(ok)
        self.assertIn("disconnected", detail)
        self.assertEqual(run_mock.call_args[0][0], ["adb", "disconnect", "10.0.0.2:5555"])
        self.assertEqual(run_mock.call_args[1]["shell"], False)
        self.assertEqual(run_mock.call_args[1]["timeout"], 4.0)

        with mock.patch.object(
            scout_ingest.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["adb", "disconnect", "10.0.0.2:5555"], timeout=4.0),
        ):
            ok, detail = scout_ingest.adb_disconnect("10.0.0.2:5555", timeout_s=4.0)
        self.assertFalse(ok)
        self.assertIn("timed out", detail)

        with mock.patch.object(
            scout_ingest.subprocess,
            "run",
            side_effect=OSError(errno.ENOENT, "adb not found"),
        ):
            ok, detail = scout_ingest.adb_disconnect("10.0.0.2:5555", timeout_s=4.0)
        self.assertFalse(ok)
        self.assertIn("exec failed", detail)

    def test_adb_connect_already_connected_disconnects_and_retries_once(self):
        calls = []

        def fake_run(cmd, **_kwargs):
            calls.append(cmd)
            if len(calls) == 1:
                return subprocess.CompletedProcess(
                    args=cmd, returncode=0, stdout="already connected to 10.0.0.2:5555\n", stderr=""
                )
            if len(calls) == 2:
                return subprocess.CompletedProcess(
                    args=cmd, returncode=0, stdout="disconnected 10.0.0.2:5555\n", stderr=""
                )
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="connected to 10.0.0.2:5555\n", stderr=""
            )

        with mock.patch.object(scout_ingest.subprocess, "run", side_effect=fake_run):
            ok, detail = scout_ingest.adb_connect("10.0.0.2:5555", timeout_s=5.0)

        self.assertTrue(ok)
        self.assertEqual(detail, "connected to 10.0.0.2:5555")
        self.assertEqual(
            calls,
            [
                ["adb", "connect", "10.0.0.2:5555"],
                ["adb", "disconnect", "10.0.0.2:5555"],
                ["adb", "connect", "10.0.0.2:5555"],
            ],
        )

    def test_adb_connect_already_connected_retry_failure_propagates(self):
        calls = []

        def fake_run(cmd, **_kwargs):
            calls.append(cmd)
            if len(calls) == 1:
                return subprocess.CompletedProcess(
                    args=cmd, returncode=0, stdout="already connected to 10.0.0.2:5555\n", stderr=""
                )
            if len(calls) == 2:
                return subprocess.CompletedProcess(
                    args=cmd, returncode=0, stdout="disconnected 10.0.0.2:5555\n", stderr=""
                )
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="cannot connect to 10.0.0.2:5555: Connection refused\n", stderr=""
            )

        with mock.patch.object(scout_ingest.subprocess, "run", side_effect=fake_run):
            ok, detail = scout_ingest.adb_connect("10.0.0.2:5555", timeout_s=5.0)

        self.assertFalse(ok)
        self.assertIn("cannot connect", detail)
        self.assertEqual(len(calls), 3)

    def test_poll_scout_disconnects_on_telephony_shell_failure_without_masking_error(self):
        calls = []

        def fake_run(cmd, **_kwargs):
            calls.append(cmd)
            if cmd[1:3] == ["-s", "10.0.0.2:5555"]:
                return subprocess.CompletedProcess(
                    args=cmd, returncode=1, stdout="", stderr="error: device offline\n"
                )
            raise OSError(errno.EIO, "disconnect io error")

        with mock.patch.object(scout_ingest.subprocess, "run", side_effect=fake_run):
            res = scout_ingest.poll_scout("10.0.0.2:5555", connected=True)

        self.assertFalse(res["ok"])
        self.assertFalse(res["connected"])
        self.assertEqual(res["error"], "error: device offline")
        self.assertEqual(
            calls,
            [
                ["adb", "-s", "10.0.0.2:5555", "shell", "dumpsys", "telephony.registry"],
                ["adb", "disconnect", "10.0.0.2:5555"],
            ],
        )

    def test_poll_scout_disconnects_on_location_shell_failure_without_masking_error(self):
        calls = []

        def fake_run(cmd, **_kwargs):
            calls.append(cmd)
            if "telephony.registry" in cmd:
                return subprocess.CompletedProcess(
                    args=cmd, returncode=0, stdout=LINEAGEOS_22_TELEPHONY_B66, stderr=""
                )
            if "location" in cmd:
                return subprocess.CompletedProcess(
                    args=cmd, returncode=1, stdout="", stderr="error: device offline\n"
                )
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5.0)

        with mock.patch.object(scout_ingest.subprocess, "run", side_effect=fake_run):
            res = scout_ingest.poll_scout("10.0.0.2:5555", connected=True)

        self.assertFalse(res["ok"])
        self.assertFalse(res["connected"])
        self.assertEqual(res["error"], "error: device offline")
        self.assertEqual(res["telephony_raw"], LINEAGEOS_22_TELEPHONY_B66)
        self.assertEqual(
            calls,
            [
                ["adb", "-s", "10.0.0.2:5555", "shell", "dumpsys", "telephony.registry"],
                ["adb", "-s", "10.0.0.2:5555", "shell", "dumpsys", "location"],
                ["adb", "disconnect", "10.0.0.2:5555"],
            ],
        )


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
            mock.patch.object(scout_ingest, "_sleep_interruptible", side_effect=fake_sleep),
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

    def test_sigterm_wakes_sleep_immediately_and_repeated_main_resets_stop_event(self):
        cfg_long = {
            "target": None,
            "cadence_s": 60.0,
            "adb_timeout_s": 10.0,
            "adb_connect_timeout_s": 10.0,
            "adb_bin": "adb",
            "source": "unconfigured",
            "error": None,
        }
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        prev_sigint = signal.getsignal(signal.SIGINT)

        def run_once_with_sigterm():
            writer = _MemoryWriter()
            lock_mock = mock.MagicMock()
            entered_sleep = threading.Event()
            real_sleep = scout_ingest._sleep_interruptible

            def spy_sleep(seconds):
                entered_sleep.set()
                real_sleep(seconds)

            def send_sigterm():
                if entered_sleep.wait(timeout=2.0):
                    time.sleep(0.02)
                    os.kill(os.getpid(), signal.SIGTERM)

            killer = threading.Thread(target=send_sigterm, daemon=True)
            killer.start()
            t_start = time.monotonic()
            with (
                mock.patch.object(scout_ingest, "RFDB", self.db_path),
                mock.patch.object(scout_ingest, "acquire_lock", return_value=lock_mock),
                mock.patch.object(scout_ingest, "open_log_writer", return_value=writer),
                mock.patch.object(scout_ingest, "load_scout_config", return_value=cfg_long),
                mock.patch.object(scout_ingest, "_sleep_interruptible", side_effect=spy_sleep),
            ):
                scout_ingest.main()
            elapsed = time.monotonic() - t_start
            killer.join(timeout=2.0)
            self.assertTrue(entered_sleep.is_set(), "main() never entered interruptible sleep")
            self.assertLess(elapsed, 2.0, f"SIGTERM wakeup took too long: {elapsed:.2f}s")
            lock_mock.close.assert_called_once()

        try:
            # First run exits promptly on SIGTERM
            run_once_with_sigterm()
            self.assertTrue(scout_ingest._STOP_REQUESTED)
            self.assertTrue(scout_ingest._STOP_EVENT.is_set())
            # Second run resets both _STOP_REQUESTED and _STOP_EVENT on entry and blocks until SIGTERM again
            run_once_with_sigterm()
        finally:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)
            scout_ingest._STOP_REQUESTED = False
            scout_ingest._STOP_EVENT.clear()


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
