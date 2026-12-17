#!/usr/bin/env python3
"""Unit and integration tests for deck/lab/ session recorder, CLI, API routes, exporter, and supervisors."""

import csv
import hashlib
import io
import json
import os
import signal
import shutil
import sqlite3
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import deck_supervisor  # noqa: E402
from lab import TABLE_NAMES  # noqa: E402
from lab import capture_daemon, export_dataset, label_cli, store  # noqa: E402


class FakeClock:
    """Deterministic monotonic + wall clock for testing cadences and SNTP wall-clock steps."""

    def __init__(self, wall_start=1760000000.0, mono_start_ns=10_000_000_000):
        self.wall = float(wall_start)
        self.mono_ns = int(mono_start_ns)

    def wall_fn(self):
        return self.wall

    def mono_fn(self):
        return self.mono_ns

    def advance(self, seconds):
        self.wall += float(seconds)
        self.mono_ns += int(round(float(seconds) * 1e9))

    def step_wall(self, delta_seconds):
        """Simulate an SNTP wall-clock step without moving the monotonic clock."""
        self.wall += float(delta_seconds)


def _make_dlf_phy_packet(raw_qc_ts, rssi_dbm, rssi_ant2_dbm=None):
    """Build a valid 12-byte DLF header + 0xB112 body matching lte_decode/modem_log."""
    body = bytearray(32)
    body[17] = rssi_dbm & 0xFF
    if rssi_ant2_dbm is not None:
        body[22] = rssi_ant2_dbm & 0xFF
    else:
        body[22] = 0  # out of -140..-20 range => ignored (NULL)
    # Invert qc_ts(q) = (q >> 20) / 50.0 + QC_EPOCH + (q & 0xFFFFF) / 0x100000
    secs = raw_qc_ts - capture_daemon.QC_EPOCH
    ticks = int(round(secs * 50.0))
    q = ticks << 20
    ln = 12 + len(body)
    hdr = struct.pack("<HHQ", ln, capture_daemon.LOG_PHY_SERING, q)
    return hdr + bytes(body)


def _create_rf_db(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS phy(ts REAL, rssi INTEGER)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib(ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS cells(ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS paging(ts REAL, n INTEGER, recs INTEGER)")
    conn.execute("CREATE TABLE IF NOT EXISTS events(ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi(bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, "
        "rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT, ts REAL, v REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS watch(key TEXT PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE IF NOT EXISTS notes(key TEXT PRIMARY KEY, txt TEXT)")
    conn.commit()
    conn.close()


class TestLabRecorderAndExporter(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_lab_test_")
        self.db_path = os.path.join(self.tmpdir, "datasets.db")
        self.rf_db_path = os.path.join(self.tmpdir, "rf.db")
        self.decode_state_path = os.path.join(self.tmpdir, "decode_state.json")
        self.modem_jsonl = os.path.join(self.tmpdir, "modem.jsonl")
        self.gnss_jsonl = os.path.join(self.tmpdir, "gnss.jsonl")
        self.sensors_jsonl = os.path.join(self.tmpdir, "sensors.jsonl")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.export_dir = os.path.join(self.tmpdir, "export")
        self.boot_id_file = os.path.join(self.tmpdir, "boot_id")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.export_dir, exist_ok=True)
        with open(self.boot_id_file, "w", encoding="utf-8") as fh:
            fh.write("boot-uuid-1111\n")
        _create_rf_db(self.rf_db_path)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_wal_mode_and_all_tables_created(self):
        conn = store.init_db(self.db_path)
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            for expected in TABLE_NAMES:
                self.assertIn(expected, tables)
        finally:
            conn.close()

    def test_cli_session_capture_unthrottled_wifi_and_streams(self):
        # Start session via label_cli.py subprocess
        proc = subprocess.run(
            [
                sys.executable,
                os.path.join(DECK_DIR, "lab", "label_cli.py"),
                "--db",
                self.db_path,
                "--boot-id-path",
                self.boot_id_file,
                "start",
                "--name",
                "hallway_walk",
                "--operator",
                "RECON01",
                "--note",
                "offline capture",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        start_out = json.loads(proc.stdout)
        self.assertTrue(start_out["ok"])
        sid = start_out["session"]["session_id"]
        self.assertEqual(start_out["session"]["status"], "ACTIVE")

        # Add immutable room + activity labels via CLI
        lbl_proc = subprocess.run(
            [
                sys.executable,
                os.path.join(DECK_DIR, "lab", "label_cli.py"),
                "--db",
                self.db_path,
                "--boot-id-path",
                self.boot_id_file,
                "label",
                "--room",
                "kitchen",
                "--activity",
                "walking",
                "--boundary",
                "enter",
                "--note",
                "crossed doorway",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        lbl_out = json.loads(lbl_proc.stdout)
        self.assertTrue(lbl_out["ok"])
        self.assertEqual(lbl_out["label"]["room"], "kitchen")
        self.assertEqual(lbl_out["label"]["activity"], "walking")
        self.assertEqual(lbl_out["label"]["boundary"], "enter")

        # Prepare decode_state.json with qc_offset
        with open(self.decode_state_path, "w", encoding="utf-8") as fh:
            json.dump({"qc_offset": 18.0}, fh)

        # Prepare DLF ring packet, rf.db mib row, gnss.jsonl (NO_FIX + LIVE), sensors.jsonl
        with open(os.path.join(self.ring_dir, "0001.dlf"), "wb") as fh:
            fh.write(_make_dlf_phy_packet(1760000018.0, -82, -77))

        rc = sqlite3.connect(self.rf_db_path)
        rc.execute(
            "INSERT INTO mib VALUES(?, ?)",
            (1760000018.5, json.dumps({"dl_bw": "n50", "phich": "oneSixth"})),
        )
        rc.commit()
        rc.close()

        with open(self.gnss_jsonl, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"type": "nofix", "fix": 0, "ts": 1760000001.0}) + "\n")
        with open(self.sensors_jsonl, "w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "type": "sensor_tick",
                        "ts": 1760000001.0,
                        "accel": {"n": 12, "max_abs": 1024.5, "last": 980},
                        "light": {"n": 2, "max_abs": 120.0, "last": 115},
                    }
                )
                + "\n"
            )

        clock = FakeClock()
        scan_rssis = [-55, -58, -61]
        scan_call = [0]

        def fake_wifi():
            idx = min(scan_call[0], len(scan_rssis) - 1)
            scan_call[0] += 1
            return "wpa_ctrl", [
                {
                    "bssid": "aa:bb:cc:dd:ee:01",
                    "ssid": "LAB_AP",
                    "mhz": 2437,
                    "chan": 6,
                    "rssi": scan_rssis[idx],
                    "cipher": "[WPA2-PSK-CCMP]",
                    "vendor": "TestVendor",
                }
            ]

        daemon = capture_daemon.CaptureDaemon(
            db_path=self.db_path,
            decode_state_path=self.decode_state_path,
            rf_db_path=self.rf_db_path,
            modem_jsonl=self.modem_jsonl,
            gnss_jsonl=self.gnss_jsonl,
            sensors_jsonl=self.sensors_jsonl,
            ring_dirs=(self.ring_dir,),
            boot_id_path=self.boot_id_file,
            wifi_cadence_s=15.0,
            anchor_cadence_s=30.0,
            wall_fn=clock.wall_fn,
            mono_fn=clock.mono_fn,
            wifi_scanner=fake_wifi,
            tail_from_end=False,
        )
        try:
            # 3 scans spaced 15 s apart (total 30 s < 60 s rf_collector throttle)
            daemon.run_once()
            clock.advance(15.0)
            daemon.run_once()
            clock.advance(15.0)
            daemon.run_once()
        finally:
            daemon.close()

        conn = store.init_db(self.db_path)
        try:
            wifi_rows = conn.execute(
                "SELECT mono_ns, wall_ts, boot_id, status, rssi FROM wifi_scans WHERE session_id = ? ORDER BY id",
                (sid,),
            ).fetchall()
            # Full 15 s cadence: all 3 scans recorded within 30 s (no 60 s throttle!)
            self.assertEqual(len(wifi_rows), 3)
            self.assertEqual([r["rssi"] for r in wifi_rows], [-55, -58, -61])
            self.assertTrue(all(r["status"] == "LIVE" for r in wifi_rows))
            self.assertTrue(all(r["boot_id"] == "boot-uuid-1111" for r in wifi_rows))
            # Strictly non-decreasing mono_ns inside boot
            monos = [r["mono_ns"] for r in wifi_rows]
            self.assertEqual(monos, sorted(monos))

            # LTE PHY has aligned qc_aligned_ts and NULL rsrp/rsrq (ZERO-MOCK)
            phy_rows = conn.execute(
                "SELECT * FROM lte_phy WHERE session_id = ? AND status = 'LIVE'", (sid,)
            ).fetchall()
            self.assertEqual(len(phy_rows), 1)
            self.assertAlmostEqual(phy_rows[0]["qc_ts"], 1760000018.0, places=2)
            self.assertAlmostEqual(phy_rows[0]["qc_aligned_ts"], 1760000000.0, places=2)
            self.assertEqual(phy_rows[0]["qc_offset_status"], "APPLIED")
            self.assertEqual(phy_rows[0]["rssi"], -82)
            self.assertEqual(phy_rows[0]["rssi_ant2"], -77)
            self.assertIsNone(phy_rows[0]["rsrp"])
            self.assertIsNone(phy_rows[0]["rsrq"])

            # LTE MIB aligned
            mib_rows = conn.execute("SELECT * FROM lte_mib WHERE session_id = ?", (sid,)).fetchall()
            self.assertEqual(len(mib_rows), 1)
            self.assertAlmostEqual(mib_rows[0]["qc_aligned_ts"], 1760000000.5, places=2)
            self.assertEqual(mib_rows[0]["dl_bw"], "n50")

            # GNSS honest NO_FIX with NULL lat/lon
            gnss_rows = conn.execute("SELECT * FROM gnss_obs WHERE session_id = ?", (sid,)).fetchall()
            self.assertEqual(len(gnss_rows), 1)
            self.assertEqual(gnss_rows[0]["status"], "NO_FIX")
            self.assertIsNone(gnss_rows[0]["lat"])
            self.assertIsNone(gnss_rows[0]["lon"])

            # IMU has accel/light live and gyro/mag/prox NULL (ZERO-MOCK)
            imu_rows = conn.execute("SELECT * FROM imu_ticks WHERE session_id = ?", (sid,)).fetchall()
            self.assertEqual(len(imu_rows), 1)
            self.assertEqual(imu_rows[0]["status"], "LIVE")
            self.assertEqual(imu_rows[0]["accel_max_abs"], 1024.5)
            self.assertIsNone(imu_rows[0]["gyro_max_abs"])
        finally:
            conn.close()

        # Stop session via CLI
        stop_proc = subprocess.run(
            [
                sys.executable,
                os.path.join(DECK_DIR, "lab", "label_cli.py"),
                "--db",
                self.db_path,
                "--boot-id-path",
                self.boot_id_file,
                "stop",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        stop_out = json.loads(stop_proc.stdout)
        self.assertEqual(stop_out["session"]["status"], "STOPPED")

    def test_wall_clock_step_creates_discontinuity_anchor(self):
        clock = FakeClock()
        conn = store.init_db(self.db_path)
        sess = store.start_session(
            conn,
            name="sntp_step_test",
            boot_id_path=self.boot_id_file,
            wall_fn=clock.wall_fn,
            mono_fn=clock.mono_fn,
        )
        sid = sess["session_id"]
        conn.close()

        daemon = capture_daemon.CaptureDaemon(
            db_path=self.db_path,
            decode_state_path=self.decode_state_path,
            rf_db_path=self.rf_db_path,
            modem_jsonl=self.modem_jsonl,
            gnss_jsonl=self.gnss_jsonl,
            sensors_jsonl=self.sensors_jsonl,
            ring_dirs=(self.ring_dir,),
            boot_id_path=self.boot_id_file,
            wall_fn=clock.wall_fn,
            mono_fn=clock.mono_fn,
            wifi_scanner=lambda: ("none", []),
        )
        try:
            daemon.run_once()
            clock.advance(5.0)
            daemon.run_once()
            # Simulate a +5.0 s SNTP wall-clock step while monotonic advances 1.0 s
            clock.advance(1.0)
            clock.step_wall(5.0)
            daemon.run_once()
            # Advance 30 s cleanly -> periodic anchor
            clock.advance(30.0)
            daemon.run_once()
        finally:
            daemon.close()

        conn = store.init_db(self.db_path)
        try:
            anchors = conn.execute(
                "SELECT * FROM clock_anchors WHERE session_id = ? ORDER BY id", (sid,)
            ).fetchall()
            steps = [a for a in anchors if a["discontinuity"] == 1 and a["reason"] == "clock_step"]
            self.assertEqual(len(steps), 1)
            self.assertAlmostEqual(steps[0]["drift_s"], 5.0, places=3)
            self.assertAlmostEqual(steps[0]["delta_mono_s"], 1.0, places=3)
            self.assertAlmostEqual(steps[0]["delta_wall_s"], 6.0, places=3)

            periodics = [a for a in anchors if a["reason"] == "periodic"]
            self.assertGreaterEqual(len(periodics), 1)

            monos = [a["mono_ns"] for a in anchors]
            self.assertEqual(monos, sorted(monos))
        finally:
            conn.close()

    def test_missing_qc_offset_records_null_and_unavailable(self):
        # Ensure decode_state.json does not exist
        self.assertFalse(os.path.exists(self.decode_state_path))
        clock = FakeClock()
        conn = store.init_db(self.db_path)
        sess = store.start_session(
            conn,
            name="no_qc_offset",
            boot_id_path=self.boot_id_file,
            wall_fn=clock.wall_fn,
            mono_fn=clock.mono_fn,
        )
        sid = sess["session_id"]
        conn.close()

        with open(os.path.join(self.ring_dir, "0001.dlf"), "wb") as fh:
            fh.write(_make_dlf_phy_packet(1760000050.0, -91))

        daemon = capture_daemon.CaptureDaemon(
            db_path=self.db_path,
            decode_state_path=self.decode_state_path,
            rf_db_path=self.rf_db_path,
            modem_jsonl=self.modem_jsonl,
            gnss_jsonl=self.gnss_jsonl,
            sensors_jsonl=self.sensors_jsonl,
            ring_dirs=(self.ring_dir,),
            boot_id_path=self.boot_id_file,
            wall_fn=clock.wall_fn,
            mono_fn=clock.mono_fn,
            wifi_scanner=lambda: ("none", []),
        )
        try:
            daemon.run_once()
        finally:
            daemon.close()

        conn = store.init_db(self.db_path)
        try:
            row = conn.execute(
                "SELECT qc_ts, qc_aligned_ts, qc_offset, qc_offset_status, rssi "
                "FROM lte_phy WHERE session_id = ? AND status = 'LIVE'",
                (sid,),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertAlmostEqual(row["qc_ts"], 1760000050.0, places=2)
            self.assertIsNone(row["qc_aligned_ts"])
            self.assertIsNone(row["qc_offset"])
            self.assertEqual(row["qc_offset_status"], "UNAVAILABLE")
            self.assertEqual(row["rssi"], -91)
        finally:
            conn.close()

    def test_reboot_resumption_and_verified_tar_export(self):
        clock1 = FakeClock(wall_start=1760000100.0, mono_start_ns=5_000_000_000)
        conn = store.init_db(self.db_path)
        sess = store.start_session(
            conn,
            name="reboot_export",
            boot_id_path=self.boot_id_file,
            wall_fn=clock1.wall_fn,
            mono_fn=clock1.mono_fn,
        )
        sid = sess["session_id"]
        store.add_label_event(
            conn,
            session_id=sid,
            room="office",
            activity="stationary",
            boundary="start",
            boot_id_path=self.boot_id_file,
            wall_fn=clock1.wall_fn,
            mono_fn=clock1.mono_fn,
        )
        conn.close()

        with open(self.decode_state_path, "w", encoding="utf-8") as fh:
            json.dump({"qc_offset": 18.0}, fh)
        with open(os.path.join(self.ring_dir, "0001.dlf"), "wb") as fh:
            fh.write(_make_dlf_phy_packet(1760000118.0, -84))

        # Boot 1 capture
        d1 = capture_daemon.CaptureDaemon(
            db_path=self.db_path,
            decode_state_path=self.decode_state_path,
            rf_db_path=self.rf_db_path,
            modem_jsonl=self.modem_jsonl,
            gnss_jsonl=self.gnss_jsonl,
            sensors_jsonl=self.sensors_jsonl,
            ring_dirs=(self.ring_dir,),
            boot_id_path=self.boot_id_file,
            wall_fn=clock1.wall_fn,
            mono_fn=clock1.mono_fn,
            wifi_scanner=lambda: (
                "wpa_ctrl",
                [{"bssid": "11:22:33:44:55:66", "ssid": "AP1", "mhz": 5180, "rssi": -62, "cipher": "WPA2"}],
            ),
        )
        try:
            d1.run_once()
        finally:
            d1.close()

        # Simulate reboot: new boot_id, monotonic clock resets to 1 s
        with open(self.boot_id_file, "w", encoding="utf-8") as fh:
            fh.write("boot-uuid-2222\n")
        clock2 = FakeClock(wall_start=1760000200.0, mono_start_ns=1_000_000_000)

        d2 = capture_daemon.CaptureDaemon(
            db_path=self.db_path,
            decode_state_path=self.decode_state_path,
            rf_db_path=self.rf_db_path,
            modem_jsonl=self.modem_jsonl,
            gnss_jsonl=self.gnss_jsonl,
            sensors_jsonl=self.sensors_jsonl,
            ring_dirs=(self.ring_dir,),
            boot_id_path=self.boot_id_file,
            wall_fn=clock2.wall_fn,
            mono_fn=clock2.mono_fn,
            wifi_scanner=lambda: (
                "wpa_ctrl",
                [{"bssid": "11:22:33:44:55:66", "ssid": "AP1", "mhz": 5180, "rssi": -65, "cipher": "WPA2"}],
            ),
        )
        try:
            resumed_sid = d2.run_once()
            self.assertEqual(resumed_sid, sid)
        finally:
            d2.close()

        # Export via CLI
        exp_proc = subprocess.run(
            [
                sys.executable,
                os.path.join(DECK_DIR, "lab", "export_dataset.py"),
                "--session-id",
                sid,
                "--db",
                self.db_path,
                "--out-dir",
                self.export_dir,
                "--decode-state",
                self.decode_state_path,
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        exp_out = json.loads(exp_proc.stdout)
        self.assertTrue(exp_out["ok"])
        self.assertEqual(exp_out["reboot_boundaries"], 1)
        archive_path = exp_out["archive"]
        self.assertTrue(os.path.isfile(archive_path))

        # Inspect archive and verify EVERY SHA-256 hash in manifest.json
        with tarfile.open(archive_path, "r:gz") as tf:
            names = tf.getnames()
            prefix = f"lab_{sid}"
            manifest_member = tf.extractfile(f"{prefix}/manifest.json")
            self.assertIsNotNone(manifest_member)
            manifest = json.loads(manifest_member.read().decode("utf-8"))

            self.assertEqual(manifest["session_id"], sid)
            self.assertEqual(manifest["boot_ids"], ["boot-uuid-1111", "boot-uuid-2222"])
            self.assertEqual(manifest["reboot_boundaries"], 1)
            self.assertEqual(manifest["sensor_verdicts"]["wifi"]["status"], "LIVE")
            self.assertEqual(manifest["sensor_verdicts"]["lte_phy"]["status"], "LIVE")
            self.assertEqual(manifest["sensor_verdicts"]["lte_phy"]["qc_offset_status"], "APPLIED")

            # Every table has both .csv and .jsonl and valid SHA-256
            for t in TABLE_NAMES:
                self.assertIn(f"{prefix}/tables/{t}.csv", manifest["files"])
                self.assertIn(f"{prefix}/tables/{t}.jsonl", manifest["files"])

            for rel_path, meta in manifest["files"].items():
                self.assertIn(rel_path, names)
                data = tf.extractfile(rel_path).read()
                self.assertEqual(len(data), meta["bytes"])
                self.assertEqual(hashlib.sha256(data).hexdigest(), meta["sha256"])

            # Verify aligned_features flags reboot_boundary on boot 2
            af_csv = tf.extractfile(f"{prefix}/aligned_features.csv").read().decode("utf-8")
            rows = list(csv.DictReader(io.StringIO(af_csv)))
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["boot_id"], "boot-uuid-1111")
            self.assertEqual(rows[0]["reboot_boundary"], "0")
            self.assertEqual(rows[0]["label_room"], "office")
            self.assertEqual(rows[1]["boot_id"], "boot-uuid-2222")
            self.assertEqual(rows[1]["reboot_boundary"], "1")

    def test_flock_single_instance_guard(self):
        lock_path = os.path.join(self.tmpdir, "capture.lock")
        fh1 = capture_daemon.acquire_lock(lock_path)
        self.assertIsNotNone(fh1)
        try:
            fh2 = capture_daemon.acquire_lock(lock_path)
            self.assertIsNone(fh2)
        finally:
            fh1.close()
        # Lock released cleanly
        fh3 = capture_daemon.acquire_lock(lock_path)
        self.assertIsNotNone(fh3)
        fh3.close()


class TestDeckServerLabRoutes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_lab_api_")
        self.rf_db = os.path.join(self.tmpdir, "rf.db")
        self.lab_db = os.path.join(self.tmpdir, "datasets.db")
        self.token = "lab-api-test-token-9876543210abcdef"
        _create_rf_db(self.rf_db)

        self._orig_rfdb = deck_server.RFDB
        self._orig_labdb = deck_server.LAB_DB
        self._orig_token = deck_server.AUTH_TOKEN

        deck_server.RFDB = self.rf_db
        deck_server.LAB_DB = self.lab_db
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.LAB_DB = self._orig_labdb
        deck_server.AUTH_TOKEN = self._orig_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _req(self, method, path, body=None, auth=True):
        headers = {}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_lab_routes_require_auth_and_manage_sessions_and_labels(self):
        # Unauthenticated requests must be rejected with 401
        code, _ = self._req("GET", "/api/lab/session", auth=False)
        self.assertEqual(code, 401)
        code, _ = self._req("POST", "/api/lab/session", {"action": "start", "name": "unauth"}, auth=False)
        self.assertEqual(code, 401)
        code, _ = self._req("POST", "/api/lab/label", {"room": "lab"}, auth=False)
        self.assertEqual(code, 401)

        # Start session
        code, res = self._req(
            "POST",
            "/api/lab/session",
            {"action": "start", "name": "api_walk", "operator": "RECON01"},
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        sid = res["session"]["session_id"]

        # Starting a second concurrent session fails with 409
        code, _ = self._req("POST", "/api/lab/session", {"action": "start", "name": "dup"})
        self.assertEqual(code, 409)

        # Record label event
        code, lres = self._req(
            "POST",
            "/api/lab/label",
            {"room": "living_room", "activity": "standing", "boundary": "mark", "note": "center"},
        )
        self.assertEqual(code, 200)
        self.assertTrue(lres["ok"])
        self.assertEqual(lres["label"]["session_id"], sid)
        self.assertEqual(lres["label"]["source"], "api")
        self.assertIsInstance(lres["label"]["mono_ns"], int)
        self.assertIsInstance(lres["label"]["wall_ts"], float)

        # Read back labels and active session
        code, gres = self._req("GET", "/api/lab/session")
        self.assertEqual(code, 200)
        self.assertEqual(gres["active"]["session_id"], sid)

        code, glabels = self._req("GET", f"/api/lab/label?session_id={sid}")
        self.assertEqual(code, 200)
        self.assertEqual(len(glabels["labels"]), 1)
        self.assertEqual(glabels["labels"][0]["room"], "living_room")

        # Stop session
        code, sres = self._req("POST", "/api/lab/session", {"action": "stop"})
        self.assertEqual(code, 200)
        self.assertEqual(sres["session"]["status"], "STOPPED")

        # Existing /api/stage2 remains intact
        code, s2 = self._req("GET", "/api/stage2")
        self.assertEqual(code, 200)
        self.assertIsInstance(s2, dict)


class TestSupervisionAndWatchdog(unittest.TestCase):
    def test_supervisor_daemon_list_and_relaunch_after_kill(self):
        for expected in (
            "/root/deck/modem_log.py",
            "/root/deck/gnss_log.py",
            "/root/deck/sensor_daemon.py",
            "/root/deck/lab/capture_daemon.py",
        ):
            self.assertIn(expected, deck_supervisor.DAEMONS)

        tmpdir = tempfile.mkdtemp(prefix="ghost_sup_test_")
        try:
            dummy_script = os.path.join(tmpdir, "dummy_daemon.py")
            log_path = os.path.join(tmpdir, "sup.log")
            with open(dummy_script, "w", encoding="utf-8") as fh:
                fh.write("import time\nwhile True:\n    time.sleep(0.5)\n")

            launched = deck_supervisor.supervise_once(
                daemons=[dummy_script], log_path=log_path, python_bin=sys.executable
            )
            self.assertEqual(len(launched), 1)
            pid1 = launched[0][1]
            try:
                time.sleep(0.2)
                self.assertTrue(deck_supervisor.alive(dummy_script, python_bin=sys.executable))
                # Kill it and verify supervise_once relaunches it
                os.kill(pid1, signal.SIGKILL)
                os.waitpid(pid1, 0)
                self.assertFalse(deck_supervisor.alive(dummy_script, python_bin=sys.executable))

                relaunch = deck_supervisor.supervise_once(
                    daemons=[dummy_script], log_path=log_path, python_bin=sys.executable
                )
                self.assertEqual(len(relaunch), 1)
                pid2 = relaunch[0][1]
                self.assertNotEqual(pid1, pid2)
                try:
                    time.sleep(0.2)
                    self.assertTrue(deck_supervisor.alive(dummy_script, python_bin=sys.executable))
                finally:
                    os.kill(pid2, signal.SIGKILL)
                    os.waitpid(pid2, 0)
            except ProcessLookupError:
                pass
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def test_watchdog_files_and_nested_trust_check(self):
        watchdog_path = os.path.join(DECK_DIR, "deck_watchdog.sh")
        with open(watchdog_path, "r", encoding="utf-8") as fh:
            src = fh.read()
        for token in ("modem_log", "gnss_log", "sensor_daemon", "lab/capture_daemon"):
            self.assertIn(token, src)

        # Verify verify_trusted_script accepts a 0700 nested lab/capture_daemon.py
        tmpdir = tempfile.mkdtemp(prefix="ghost_wd_nested_")
        try:
            lab_dir = os.path.join(tmpdir, "lab")
            os.makedirs(lab_dir, mode=0o700)
            os.chmod(tmpdir, 0o700)
            os.chmod(lab_dir, 0o700)
            script = os.path.join(lab_dir, "capture_daemon.py")
            with open(script, "w", encoding="utf-8") as fh:
                fh.write("#!/usr/bin/env python3\n")
            os.chmod(script, 0o700)

            uid = os.getuid()
            res = subprocess.run(
                [
                    "sh",
                    "-c",
                    f'DECK_WATCHDOG_LIB_ONLY=1 . "{watchdog_path}" && verify_trusted_script "{script}" "{uid}"',
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
