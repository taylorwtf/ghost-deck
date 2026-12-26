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
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import deck_supervisor  # noqa: E402
import rf_collector  # noqa: E402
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

    def test_power_off_with_local_logs_yields_no_cells_and_unknown_sim(self):
        dump = """\
last known state:
  Phone Id=0
    mServiceState={mVoiceRegState=3(POWER_OFF), mDataRegState=3(POWER_OFF), mNetworkRegistrationInfos=[NetworkRegistrationInfo{ domain=CS transportType=WWAN registrationState=NOT_REG_OR_SEARCHING cellIdentity=CellIdentityLte:{ mCi=44123456 mPci=281 mTac=15432 mEarfcn=66786 mBands=[66] mMcc=310 mMnc=260 }}]}
    mSignalStrength=SignalStrength:{mLte=CellSignalStrengthLte: rssi=2147483647 rsrp=2147483647 rsrq=2147483647}
    mCellInfo=[]
Local Logs:
  2026-04-01 12:00:00: mSimState=READY
  2026-04-01 12:00:01: onCellInfoChanged mCellInfo=[CellInfoLte:{mRegistered=YES CellIdentityLte:{ mCi=44123456 mPci=281 mTac=15432 mEarfcn=66786 mBands=[66] mMcc=310 mMnc=260} CellSignalStrengthLte: rssi=-65 rsrp=-95 rsrq=-11}]
  2026-04-01 12:00:02: onServiceStateChanged mServiceState={mVoiceRegState=0(IN_SERVICE) NetworkRegistrationInfo{ registrationState=HOME cellIdentity=CellIdentityLte:{ mCi=44123456 mPci=281 mTac=15432 mEarfcn=66786 mBands=[66] mMcc=310 mMnc=260 }}}
"""
        cells = scout_ingest.parse_telephony_cells(dump)
        self.assertEqual(cells, [])
        self.assertEqual(scout_ingest.parse_sim_state_from_telephony(dump, cells), "UNKNOWN")

    def test_active_cell_info_ignores_local_logs_and_listen_log(self):
        dump = """\
last known state:
  Phone Id=0
    mServiceState={mVoiceRegState=0(IN_SERVICE), mDataRegState=0(IN_SERVICE)}
    mSimState=READY
    mCellInfo=[CellInfoLte:{mRegistered=YES mCellConnectionStatus=1 CellIdentityLte:{ mCi=44123456 mPci=281 mTac=15432 mEarfcn=66786 mBands=[66] mMcc=310 mMnc=260} CellSignalStrengthLte: rssi=-65 rsrp=-95 rsrq=-11}]
Local Logs:
  2026-04-01 11:55:00: onCellInfoChanged mCellInfo=[CellInfoLte:{mRegistered=YES CellIdentityLte:{ mCi=11111111 mPci=101 mTac=9999 mEarfcn=5230 mBands=[13] mMcc=311 mMnc=480} CellSignalStrengthLte: rssi=-70 rsrp=-101 rsrq=-13}]
mListenLog:
  2026-04-01 11:50:00: mCellInfo=[CellInfoLte:{mRegistered=YES CellIdentityLte:{ mCi=22222222 mPci=202 mTac=8888 mEarfcn=1100 mBands=[2] mMcc=310 mMnc=410} CellSignalStrengthLte: rssi=-72 rsrp=-102 rsrq=-14}]
"""
        cells = scout_ingest.parse_telephony_cells(dump)
        self.assertEqual(len(cells), 1)
        self.assertEqual(cells[0]["pci"], 281)
        self.assertEqual(cells[0]["ci"], 44123456)
        self.assertEqual(cells[0]["rsrp"], -95)
        self.assertTrue(cells[0]["registered"])

        # Also verify mListenLog: alone truncates when it appears before Local Logs:
        listen_first = """\
last known state:
  Phone Id=0
    mServiceState={mVoiceRegState=3(POWER_OFF), mDataRegState=3(POWER_OFF)}
    mCellInfo=[]
  mListenLog:
    mSimState=READY
    mCellInfo=[CellInfoLte:{mRegistered=YES CellIdentityLte:{ mCi=22222222 mPci=202 mTac=8888 mEarfcn=1100 mBands=[2] mMcc=310 mMnc=410} CellSignalStrengthLte: rssi=-72 rsrp=-102 rsrq=-14}]
"""
        self.assertEqual(scout_ingest.parse_telephony_cells(listen_first), [])
        self.assertEqual(scout_ingest.parse_sim_state_from_telephony(listen_first, []), "UNKNOWN")

    def test_out_of_service_and_unregistered_domains_rejected_in_fallback(self):
        oos_dump = """\
last known state:
  Phone Id=0
    mServiceState={mVoiceRegState=1(OUT_OF_SERVICE), mDataRegState=1(OUT_OF_SERVICE), mNetworkRegistrationInfos=[NetworkRegistrationInfo{ domain=CS transportType=WWAN registrationState=NOT_REG_OR_SEARCHING cellIdentity=CellIdentityLte:{ mCi=998877 mPci=281 mTac=1001 mEarfcn=66786 mBands=[66] mMcc=310 mMnc=410 }}]}
    mSignalStrength=SignalStrength:{mLte=CellSignalStrengthLte: rssi=-71 rsrp=-99 rsrq=-12}
    mCellInfo=[]
"""
        self.assertEqual(scout_ingest.parse_telephony_cells(oos_dump), [])
        self.assertEqual(scout_ingest.parse_sim_state_from_telephony(oos_dump, []), "UNKNOWN")

        denied_dump = """\
last known state:
  Phone Id=0
    mServiceState={mNetworkRegistrationInfos=[NetworkRegistrationInfo{ domain=PS transportType=WWAN registrationState=DENIED cellIdentity=CellIdentityLte:{ mCi=998877 mPci=281 mTac=1001 mEarfcn=66786 mBands=[66] mMcc=310 mMnc=410 }}]}
    mSignalStrength=SignalStrength:{mLte=CellSignalStrengthLte: rssi=-71 rsrp=-99 rsrq=-12}
    mCellInfo=[]
"""
        self.assertEqual(scout_ingest.parse_telephony_cells(denied_dump), [])

        mixed_domain_dump = """\
last known state:
  Phone Id=0
    mServiceState={mVoiceRegState=0(IN_SERVICE), mDataRegState=1(OUT_OF_SERVICE), mNetworkRegistrationInfos=[NetworkRegistrationInfo{ domain=CS transportType=WWAN registrationState=ROAMING cellIdentity=CellIdentityLte:{ mCi=111222 mPci=281 mTac=1001 mEarfcn=66786 mBands=[66] mMcc=310 mMnc=410 }}, NetworkRegistrationInfo{ domain=PS transportType=WWAN registrationState=NOT_REG_OR_SEARCHING cellIdentity=CellIdentityLte:{ mCi=333444 mPci=104 mTac=1002 mEarfcn=66786 mBands=[66] mMcc=310 mMnc=410 }}]}
    mSignalStrength=SignalStrength:{mLte=CellSignalStrengthLte: rssi=-70 rsrp=-96 rsrq=-11}
    mCellInfo=[]
"""
        cells = scout_ingest.parse_telephony_cells(mixed_domain_dump)
        self.assertEqual(len(cells), 1)
        self.assertEqual(cells[0]["pci"], 281)
        self.assertEqual(cells[0]["ci"], 111222)
        self.assertEqual(cells[0]["rsrp"], -96)
        self.assertTrue(cells[0]["registered"])

    def test_dual_sim_fallback_pairs_signal_per_phone_section(self):
        # Phone 0 POWER_OFF with unavailable mLte; Phone 1 IN_SERVICE with valid mLte
        one_active = """\
last known state:
  Phone Id=0
    mServiceState={mVoiceRegState=3(POWER_OFF), mDataRegState=3(POWER_OFF), mNetworkRegistrationInfos=[NetworkRegistrationInfo{ domain=CS transportType=WWAN registrationState=NOT_REG_OR_SEARCHING cellIdentity=CellIdentityLte:{ mCi=111000 mPci=111 mTac=1000 mEarfcn=5230 mBands=[13] mMcc=311 mMnc=480 }}]}
    mSignalStrength=SignalStrength:{mLte=CellSignalStrengthLte: rssi=2147483647 rsrp=2147483647 rsrq=2147483647}
    mCellInfo=[]
  Phone Id=1
    mServiceState={mVoiceRegState=0(IN_SERVICE), mDataRegState=0(IN_SERVICE), mNetworkRegistrationInfos=[NetworkRegistrationInfo{ domain=PS transportType=WWAN registrationState=HOME cellIdentity=CellIdentityLte:{ mCi=555111 mPci=333 mTac=2002 mEarfcn=66786 mBands=[66] mMcc=310 mMnc=260 }}]}
    mSignalStrength=SignalStrength:{mLte=CellSignalStrengthLte: rssi=-68 rsrp=-92 rsrq=-10}
    mCellInfo=[]
"""
        cells = scout_ingest.parse_telephony_cells(one_active)
        self.assertEqual(len(cells), 1)
        self.assertEqual(cells[0]["pci"], 333)
        self.assertEqual(cells[0]["ci"], 555111)
        self.assertEqual(cells[0]["rsrp"], -92)
        self.assertEqual(cells[0]["rsrq"], -10)
        self.assertEqual(cells[0]["rssi"], -68)
        self.assertTrue(cells[0]["registered"])

        # Both phones active with distinct signals
        both_active = """\
last known state:
  Phone Id=0
    mServiceState={mVoiceRegState=0(IN_SERVICE), mDataRegState=0(IN_SERVICE), mNetworkRegistrationInfos=[NetworkRegistrationInfo{ domain=CS transportType=WWAN registrationState=HOME cellIdentity=CellIdentityLte:{ mCi=111000 mPci=111 mTac=1000 mEarfcn=5230 mBands=[13] mMcc=311 mMnc=480 }}]}
    mSignalStrength=SignalStrength:{mLte=CellSignalStrengthLte: rssi=-75 rsrp=-105 rsrq=-14}
    mCellInfo=[]
  Phone Id=1
    mServiceState={mVoiceRegState=0(IN_SERVICE), mDataRegState=0(IN_SERVICE), mNetworkRegistrationInfos=[NetworkRegistrationInfo{ domain=PS transportType=WWAN registrationState=HOME cellIdentity=CellIdentityLte:{ mCi=555111 mPci=333 mTac=2002 mEarfcn=66786 mBands=[66] mMcc=310 mMnc=260 }}]}
    mSignalStrength=SignalStrength:{mLte=CellSignalStrengthLte: rssi=-64 rsrp=-88 rsrq=-9}
    mCellInfo=[]
"""
        cells = scout_ingest.parse_telephony_cells(both_active)
        self.assertEqual(len(cells), 2)
        by_pci = {c["pci"]: c for c in cells}
        self.assertEqual(by_pci[111]["rsrp"], -105)
        self.assertEqual(by_pci[111]["rsrq"], -14)
        self.assertEqual(by_pci[111]["rssi"], -75)
        self.assertEqual(by_pci[333]["rsrp"], -88)
        self.assertEqual(by_pci[333]["rsrq"], -9)
        self.assertEqual(by_pci[333]["rssi"], -64)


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
            mock.patch.object(scout_ingest.time, "monotonic", side_effect=fake_time),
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
            mock.patch.object(scout_ingest.time, "monotonic", side_effect=lambda: clock[0]),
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

    def test_backward_wall_clock_step_preserves_cadence_and_heartbeat(self):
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
        poll_res = {
            "ok": True,
            "connected": True,
            "error": None,
            "location_error": None,
            "cells": cells,
            "sim": "READY",
            "fixes": fixes,
            "gnss": best_fix,
        }

        writer = _MemoryWriter()
        wall_clock = [1700000000.0]
        mono_clock = [1000.0]
        cycle_idx = [0]
        sleeps = []
        poll_durations = [0.5, 0.25]

        def fake_poll(*_args, **_kwargs):
            idx = cycle_idx[0]
            # Simulate a 3600s backward wall-clock jump during polling
            wall_clock[0] -= 3600.0
            mono_clock[0] += poll_durations[idx]
            return dict(poll_res)

        def fake_sleep(dur):
            sleeps.append(dur)
            cycle_idx[0] += 1
            if cycle_idx[0] >= len(poll_durations):
                raise _StopLoop()
            # Advance monotonic clock past HEARTBEAT_S while wall clock stays behind initial value
            mono_clock[0] += scout_ingest.HEARTBEAT_S

        stdout_buf = io.StringIO()
        with (
            mock.patch.object(scout_ingest, "RFDB", self.db_path),
            mock.patch.object(scout_ingest, "acquire_lock", return_value=mock.MagicMock()),
            mock.patch.object(scout_ingest, "open_log_writer", return_value=writer),
            mock.patch.object(scout_ingest, "load_scout_config", return_value=dict(cfg)),
            mock.patch.object(scout_ingest, "poll_scout", side_effect=fake_poll),
            mock.patch.object(scout_ingest.time, "time", side_effect=lambda: wall_clock[0]),
            mock.patch.object(scout_ingest.time, "monotonic", side_effect=lambda: mono_clock[0]),
            mock.patch.object(scout_ingest.time, "sleep", side_effect=fake_sleep),
            redirect_stdout(stdout_buf),
            self.assertRaises(_StopLoop),
        ):
            scout_ingest.main()

        # Backward wall-clock jump must not inflate sleep_s (would have been 3610.0s before fix)
        self.assertEqual(sleeps, [9.5, 9.75])

        # Heartbeat still fires on monotonic schedule despite wall clock stepping backward
        hb_lines = [ln for ln in stdout_buf.getvalue().splitlines() if "[scout_ingest] heartbeat" in ln]
        self.assertEqual(len(hb_lines), 1)
        self.assertIn("cycles=2", hb_lines[0])
        self.assertIn("fixes=1", hb_lines[0])

        # Persisted DB timestamp still uses wall-clock t0
        conn = sqlite3.connect(self.db_path)
        try:
            gnss_ts = conn.execute("SELECT ts FROM gnss").fetchall()
            self.assertEqual(len(gnss_ts), 1)
            self.assertEqual(gnss_ts[0][0], 1700000000.0)
        finally:
            conn.close()

    def test_transient_db_insert_failures_retry_fix_and_cell_change_on_next_cycle(self):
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
        poll_res = {
            "ok": True,
            "connected": True,
            "error": None,
            "location_error": None,
            "cells": cells,
            "sim": "READY",
            "fixes": fixes,
            "gnss": best_fix,
        }

        real_insert_fix = scout_ingest.db_insert_fix
        real_insert_event = scout_ingest.db_insert_event
        fix_calls = [0]
        cell_change_calls = [0]

        def flaky_insert_fix(ts, fix, db_path=None):
            fix_calls[0] += 1
            if fix_calls[0] == 1:
                return False
            return real_insert_fix(ts, fix, db_path=db_path)

        def flaky_insert_event(ts, kind, data, db_path=None):
            if kind == "scout_cell_change":
                cell_change_calls[0] += 1
                if cell_change_calls[0] == 1:
                    return False
            return real_insert_event(ts, kind, data, db_path=db_path)

        with (
            mock.patch.object(scout_ingest, "db_insert_fix", side_effect=flaky_insert_fix),
            mock.patch.object(scout_ingest, "db_insert_event", side_effect=flaky_insert_event),
        ):
            records, _ = self._run_main_cycles([cfg, cfg, cfg], [poll_res, poll_res, poll_res])

        # Cycle 0 fails -> cycle 1 retries and succeeds -> cycle 2 deduplicates
        self.assertEqual(fix_calls[0], 2)
        self.assertEqual(cell_change_calls[0], 2)

        samples = [r for r in records if r.get("type") == "sample"]
        self.assertEqual([s["gnss_fresh"] for s in samples], [True, True, False])

        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM gnss").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 3)
            evts = [r[0] for r in conn.execute("SELECT kind FROM events ORDER BY ts, rowid").fetchall()]
            self.assertEqual(evts, ["scout_online", "scout_cell_change"])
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


class TestScoutIngestSchemaParity(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.fix = {"lat": 37.774929, "lon": -122.419416, "alt_m": 18.5}
        self.cells = [{"pci": 281, "earfcn": 66786, "rsrp": -95}]

    def test_inserts_succeed_on_migrated_rf_collector_db(self):
        db_path = os.path.join(self.tmpdir.name, "migrated.db")
        with mock.patch.object(rf_collector, "DB", db_path):
            conn = rf_collector.db_init()
        conn.close()

        expected_node = rfdb_fleet.get_local_node_id()
        self.assertTrue(scout_ingest.db_insert_fix(1000.0, self.fix, db_path=db_path))
        self.assertTrue(scout_ingest.db_insert_cells(1001.0, "READY", self.cells, db_path=db_path))
        self.assertTrue(scout_ingest.db_insert_event(1002.0, "scout_online", {"ok": True}, db_path=db_path))

        conn = sqlite3.connect(db_path)
        try:
            gnss_rows = conn.execute("SELECT ts, lat, lon, alt, sats, cn0, node_id FROM gnss").fetchall()
            self.assertEqual(len(gnss_rows), 1)
            self.assertAlmostEqual(gnss_rows[0][1], 37.774929)
            self.assertIsNone(gnss_rows[0][4])
            self.assertIsNone(gnss_rows[0][5])
            self.assertEqual(gnss_rows[0][6], expected_node)

            cell_rows = conn.execute("SELECT ts, sim, data, node_id FROM cells").fetchall()
            self.assertEqual(len(cell_rows), 1)
            self.assertEqual(cell_rows[0][1], "READY")
            self.assertEqual(cell_rows[0][3], expected_node)

            evt_rows = conn.execute("SELECT ts, src, kind, data, node_id FROM events").fetchall()
            self.assertEqual(len(evt_rows), 1)
            self.assertEqual(evt_rows[0][1], "scout_ingest")
            self.assertEqual(evt_rows[0][2], "scout_online")
            self.assertEqual(evt_rows[0][4], expected_node)
        finally:
            conn.close()

    def test_inserts_succeed_on_legacy_pre_migration_db(self):
        db_path = os.path.join(self.tmpdir.name, "legacy.db")
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("CREATE TABLE gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL)")
            conn.execute("CREATE TABLE cells(ts REAL,sim TEXT,data TEXT)")
            conn.execute("CREATE TABLE events(ts REAL,src TEXT,kind TEXT,data TEXT)")
            conn.commit()
        finally:
            conn.close()

        self.assertTrue(scout_ingest.db_insert_fix(2000.0, self.fix, db_path=db_path))
        self.assertTrue(scout_ingest.db_insert_cells(2001.0, "READY", self.cells, db_path=db_path))
        self.assertTrue(scout_ingest.db_insert_event(2002.0, "scout_online", {"ok": True}, db_path=db_path))

        conn = sqlite3.connect(db_path)
        try:
            self.assertFalse(rfdb_fleet.table_has_column(conn, "gnss", "node_id"))
            self.assertFalse(rfdb_fleet.table_has_column(conn, "cells", "node_id"))
            self.assertFalse(rfdb_fleet.table_has_column(conn, "events", "node_id"))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM gnss").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
        finally:
            conn.close()

    def test_sqlite_write_failures_log_to_stderr_and_return_false(self):
        db_path = os.path.join(self.tmpdir.name, "broken.db")
        with mock.patch.object(
            scout_ingest,
            "_open_rfdb",
            side_effect=sqlite3.OperationalError("simulated write failure"),
        ):
            buf_fix = io.StringIO()
            with redirect_stderr(buf_fix):
                self.assertFalse(scout_ingest.db_insert_fix(3000.0, self.fix, db_path=db_path))
            self.assertIn("db_insert_fix", buf_fix.getvalue())
            self.assertIn("simulated write failure", buf_fix.getvalue())

            buf_cells = io.StringIO()
            with redirect_stderr(buf_cells):
                self.assertFalse(scout_ingest.db_insert_cells(3001.0, "READY", self.cells, db_path=db_path))
            self.assertIn("db_insert_cells", buf_cells.getvalue())
            self.assertIn("simulated write failure", buf_cells.getvalue())

            buf_evt = io.StringIO()
            with redirect_stderr(buf_evt):
                self.assertFalse(scout_ingest.db_insert_event(3002.0, "scout_online", {}, db_path=db_path))
            self.assertIn("db_insert_event", buf_evt.getvalue())
            self.assertIn("simulated write failure", buf_evt.getvalue())


if __name__ == "__main__":
    unittest.main()
