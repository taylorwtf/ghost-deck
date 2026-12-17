#!/usr/bin/env python3
"""Unit and integration tests for deck/lab/ ARM64 CPU inference runners and benchmarks."""

import hashlib
import json
import math
import os
import sqlite3
import stat
import struct
import sys
import tempfile
import time
import unittest
import wave

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAB_DIR = os.path.join(REPO_ROOT, "deck", "lab")
sys.path.insert(0, LAB_DIR)

import benchmark  # noqa: E402
import rf_anomaly  # noqa: E402
import runtime  # noqa: E402
import stt_runner  # noqa: E402


def _write_pcm16_wav(path, *, sample_rate=16000, channels=1, duration_s=0.25, freq_hz=440.0):
    """Create a real 16-bit PCM WAV clip matching deck/talk_ptt.py format."""
    nframes = int(sample_rate * duration_s)
    samples = []
    for i in range(nframes):
        val = int(16000 * math.sin(2.0 * math.pi * freq_hz * i / sample_rate))
        samples.append(val)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<" + "h" * len(samples), *samples))


def _create_rf_db(db_path, *, populate=False, anomalous=False):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE wifi(bssid TEXT, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER,
          cipher TEXT, vendor TEXT, first REAL, last REAL, PRIMARY KEY(bssid));
        CREATE TABLE events(ts REAL, src TEXT, kind TEXT, data TEXT);
        CREATE TABLE cells(ts REAL, sim TEXT, data TEXT);
        CREATE TABLE rssi_hist(key TEXT, ts REAL, v REAL);
        """
    )
    if populate:
        now = 1700000000.0
        if not anomalous:
            # Calm steady-state baseline: 2 long-lived APs, stable RSSI, 1 steady LTE cell
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:01", "BASE_NET", 6, 2437, -62, "WPA2", "ACME", now - 7200, now),
            )
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:02", "OFFICE_5G", 36, 5180, -68, "WPA2", "ACME", now - 7200, now),
            )
            for idx, rssi in enumerate((-62, -63, -61, -62, -62, -63)):
                conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:aa:bb:cc:dd:ee:01", now - 600 + idx * 60, rssi))
            for idx in range(4):
                conn.execute(
                    "INSERT INTO cells VALUES(?,?,?)",
                    (now - 300 + idx * 60, "READY", json.dumps({"pci": 208, "tac": 1001, "earfcn": 2000})),
                )
        else:
            # Anomalous telemetry: sudden +28 dB RSSI spike, burst of ephemeral BSSIDs + evil twin, LTE PCI churn + reconfig
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:01", "CORP_WIFI", 6, 2437, -34, "WPA2", "ACME", now - 30, now),
            )
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("de:ad:be:ef:00:02", "CORP_WIFI", 6, 2442, -32, "OPEN", "UNKNOWN", now - 15, now),
            )
            conn.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("de:ad:be:ef:00:03", "ROGUE_AP", 11, 2462, -45, "OPEN", "UNKNOWN", now - 10, now),
            )
            for idx, rssi in enumerate((-70, -71, -69, -70, -70, -34)):
                conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:aa:bb:cc:dd:ee:01", now - 600 + idx * 60, rssi))
            for idx in range(8):
                conn.execute("INSERT INTO events VALUES(?,?,?,?)", (now - 100 + idx * 5, "wifi", "NEW_BSSID", f"de:ad:00:00:00:0{idx}"))
            for idx, pci in enumerate((208, 367, 412, 208, 519)):
                conn.execute(
                    "INSERT INTO cells VALUES(?,?,?)",
                    (now - 240 + idx * 45, "READY", json.dumps({"pci": pci, "tac": 1001 + idx, "earfcn": 2000})),
                )
            conn.execute("INSERT INTO events VALUES(?,?,?,?)", (now - 30, "watchdog", "NEW_CELL", "519:1005"))
            conn.execute("INSERT INTO events VALUES(?,?,?,?)", (now - 20, "watchdog", "CELL_RECONFIG", "{}"))
            conn.execute("INSERT INTO events VALUES(?,?,?,?)", (now - 10, "watchdog", "CELL_RECONFIG", "{}"))
    conn.commit()
    conn.close()


def _create_fake_whisper_cli(path):
    """Create a local executable mimicking whisper.cpp CLI (-m, -f, -t, -oj, -of)."""
    script = """#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
def get_arg(flag):
    if flag in args:
        idx = args.index(flag)
        if idx + 1 < len(args):
            return args[idx + 1]
    return None

model = get_arg("-m")
wav = get_arg("-f")
threads = get_arg("-t")
out_prefix = get_arg("-of")

if not model or not os.path.isfile(model):
    sys.stderr.write("missing model\\n")
    sys.exit(2)
if not wav or not os.path.isfile(wav):
    sys.stderr.write("missing wav\\n")
    sys.exit(3)

payload = {
    "transcription": [
        {
            "timestamps": {"from": "00:00:00,000", "to": "00:00:00,250"},
            "text": f"copy alpha threads={threads} offline={os.environ.get('HF_HUB_OFFLINE', '')}"
        }
    ]
}
if out_prefix:
    with open(out_prefix + ".json", "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
"""
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(script)
    os.chmod(path, stat.S_IRWXU)


class TestDeckLabRuntime(unittest.TestCase):
    def test_clamp_threads(self):
        self.assertEqual(runtime.clamp_threads(1), 2)
        self.assertEqual(runtime.clamp_threads(2), 2)
        self.assertEqual(runtime.clamp_threads(3), 3)
        self.assertEqual(runtime.clamp_threads(4), 4)
        self.assertEqual(runtime.clamp_threads(16), 4)
        self.assertEqual(runtime.clamp_threads("bad"), 2)

    def test_thermal_zones_parsing_and_missing(self):
        with tempfile.TemporaryDirectory(prefix="deck_lab_therm_") as td:
            z0 = os.path.join(td, "thermal_zone0")
            z1 = os.path.join(td, "thermal_zone1")
            os.makedirs(z0)
            os.makedirs(z1)
            with open(os.path.join(z0, "type"), "w", encoding="utf-8") as fh:
                fh.write("cpu0-silver-usr\n")
            with open(os.path.join(z0, "temp"), "w", encoding="utf-8") as fh:
                fh.write("46500\n")
            with open(os.path.join(z1, "type"), "w", encoding="utf-8") as fh:
                fh.write("tsens_tz_sensor1\n")
            with open(os.path.join(z1, "temp"), "w", encoding="utf-8") as fh:
                fh.write("52100\n")

            res = runtime.read_thermal_zones(thermal_root=td)
            self.assertEqual(res["status"], "OK")
            self.assertEqual(len(res["zones"]), 2)
            self.assertEqual(res["max_temp_c"], 52.1)

        missing = runtime.read_thermal_zones(thermal_root="/nonexistent/thermal/path")
        self.assertEqual(missing["status"], "UNAVAILABLE")
        self.assertIsNone(missing["max_temp_c"])

    def test_guarded_subprocess_timeout_terminates_cleanly(self):
        res = runtime.run_guarded_subprocess(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            max_rss_mb=150,
            timeout_s=0.35,
            nice_value=10,
            threads=2,
            poll_interval_s=0.05,
        )
        self.assertEqual(res["status"], "TIMEOUT")
        self.assertTrue(res["timed_out"])
        self.assertFalse(res["rss_limit_exceeded"])

    def test_guarded_subprocess_rss_limit_kills_overrun(self):
        # Allocate ~35 MB in child while enforcing a 12 MB RSS cap
        code = "import time; buf = bytearray(35 * 1024 * 1024); buf[::4096] = b'x' * (len(buf)//4096); time.sleep(10)"
        res = runtime.run_guarded_subprocess(
            [sys.executable, "-c", code],
            max_rss_mb=12.0,
            timeout_s=10.0,
            nice_value=10,
            threads=2,
            poll_interval_s=0.02,
        )
        self.assertEqual(res["status"], "RSS_LIMIT_EXCEEDED")
        self.assertTrue(res["rss_limit_exceeded"])
        self.assertGreater(res["peak_rss_mb"], 12.0)


class TestDeckLabSttRunner(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="deck_lab_stt_test_")
        self.talk_dir = os.path.join(self.tmpdir, "talk")
        os.makedirs(self.talk_dir, exist_ok=True)
        self.wav_path = os.path.join(self.talk_dir, "talk_1700000000.wav")
        _write_pcm16_wav(self.wav_path)

        self.model_path = os.path.join(self.tmpdir, "ggml-tiny.en-q8_0.bin")
        with open(self.model_path, "wb") as fh:
            fh.write(b"GGML_TINY_Q8_LOCAL_WEIGHTS_BYTES" * 16)
        with open(self.model_path, "rb") as fh:
            self.model_sha = hashlib.sha256(fh.read()).hexdigest()

        self.checksums_path = os.path.join(self.tmpdir, "checksums.sha256")
        with open(self.checksums_path, "w", encoding="utf-8") as fh:
            fh.write(f"{self.model_sha}  ggml-tiny.en-q8_0.bin\n")

        self.bin_path = os.path.join(self.tmpdir, "whisper-cli")
        _create_fake_whisper_cli(self.bin_path)

    def test_missing_wav_returns_standby(self):
        empty_talk = os.path.join(self.tmpdir, "empty_talk")
        os.makedirs(empty_talk, exist_ok=True)
        res = stt_runner.transcribe_wav(
            wav_path=None,
            talk_dir=empty_talk,
            model_path=self.model_path,
            checksums_path=self.checksums_path,
            whisper_bin=self.bin_path,
        )
        self.assertEqual(res["status"], "STANDBY")
        self.assertIsNone(res["transcript"])
        self.assertEqual(res["network_calls"], 0)

    def test_missing_model_returns_standby(self):
        res = stt_runner.transcribe_wav(
            wav_path=self.wav_path,
            model_path=os.path.join(self.tmpdir, "missing.bin"),
            checksums_path=self.checksums_path,
            whisper_bin=self.bin_path,
        )
        self.assertEqual(res["status"], "STANDBY")
        self.assertIsNone(res["transcript"])

    def test_checksum_mismatch_returns_unavailable(self):
        res = stt_runner.transcribe_wav(
            wav_path=self.wav_path,
            model_path=self.model_path,
            model_sha256="0" * 64,
            whisper_bin=self.bin_path,
        )
        self.assertEqual(res["status"], "UNAVAILABLE")
        self.assertFalse(res["model"]["checksum_verified"])
        self.assertIsNone(res["transcript"])

    def test_wrong_wav_format_returns_unavailable(self):
        bad_wav = os.path.join(self.tmpdir, "stereo_44k.wav")
        _write_pcm16_wav(bad_wav, sample_rate=44100, channels=2)
        res = stt_runner.transcribe_wav(
            wav_path=bad_wav,
            model_path=self.model_path,
            checksums_path=self.checksums_path,
            whisper_bin=self.bin_path,
        )
        self.assertEqual(res["status"], "UNAVAILABLE")
        self.assertIn("WAV format mismatch", res["reason"])
        self.assertIsNone(res["transcript"])

    def test_offline_transcription_succeeds_with_verified_model(self):
        res = stt_runner.transcribe_wav(
            wav_path=None,
            talk_dir=self.talk_dir,
            model_path=self.model_path,
            checksums_path=self.checksums_path,
            whisper_bin=self.bin_path,
            threads=8,  # must clamp to 4
            nice_value=10,
            max_rss_mb=150,
            timeout_s=30,
        )
        self.assertEqual(res["status"], "OK")
        self.assertTrue(res["offline"])
        self.assertEqual(res["network_calls"], 0)
        self.assertTrue(res["model"]["checksum_verified"])
        self.assertEqual(res["metrics"]["threads"], 4)
        self.assertIn("copy alpha threads=4 offline=1", res["transcript"])
        self.assertEqual(res["wav"]["sample_rate"], 16000)
        self.assertEqual(res["wav"]["channels"], 1)


class TestDeckLabRfAnomaly(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="deck_lab_rf_test_")

    def test_missing_db_returns_standby_and_does_not_create_file(self):
        missing_db = os.path.join(self.tmpdir, "does_not_exist.db")
        res = rf_anomaly.score_rf_anomalies(
            db_path=missing_db,
            deck_state_path=os.path.join(self.tmpdir, "missing_state.json"),
            lte_state_path=os.path.join(self.tmpdir, "missing_lte.json"),
        )
        self.assertEqual(res["status"], "STANDBY")
        self.assertIsNone(res["composite_score"])
        self.assertFalse(os.path.exists(missing_db))

    def test_empty_db_returns_standby(self):
        empty_db = os.path.join(self.tmpdir, "empty.db")
        _create_rf_db(empty_db, populate=False)
        res = rf_anomaly.score_rf_anomalies(
            db_path=empty_db,
            deck_state_path=os.path.join(self.tmpdir, "no_state.json"),
            lte_state_path=os.path.join(self.tmpdir, "no_lte.json"),
        )
        self.assertEqual(res["status"], "STANDBY")
        self.assertIsNone(res["composite_score"])
        self.assertEqual(res["dimensions"]["wifi_rssi"]["status"], "STANDBY")
        self.assertEqual(res["dimensions"]["bssid_churn"]["status"], "STANDBY")
        self.assertEqual(res["dimensions"]["lte_cell_changes"]["status"], "STANDBY")

    def test_readonly_db_scores_calm_vs_anomalous_correctly(self):
        calm_db = os.path.join(self.tmpdir, "calm.db")
        anom_db = os.path.join(self.tmpdir, "anom.db")
        _create_rf_db(calm_db, populate=True, anomalous=False)
        _create_rf_db(anom_db, populate=True, anomalous=True)

        # Enforce OS read-only permissions on the SQLite file to verify ?mode=ro
        os.chmod(calm_db, 0o444)
        os.chmod(anom_db, 0o444)

        calm = rf_anomaly.score_rf_anomalies(
            db_path=calm_db,
            deck_state_path=os.path.join(self.tmpdir, "no_state.json"),
            lte_state_path=os.path.join(self.tmpdir, "no_lte.json"),
        )
        anom = rf_anomaly.score_rf_anomalies(
            db_path=anom_db,
            deck_state_path=os.path.join(self.tmpdir, "no_state.json"),
            lte_state_path=os.path.join(self.tmpdir, "no_lte.json"),
        )

        self.assertEqual(calm["status"], "OK")
        self.assertEqual(anom["status"], "OK")
        self.assertTrue(calm["readonly_db"])
        self.assertEqual(calm["network_calls"], 0)
        self.assertLess(calm["composite_score"], 0.25)
        self.assertGreater(anom["composite_score"], 0.65)
        self.assertGreater(
            anom["dimensions"]["wifi_rssi"]["score"],
            calm["dimensions"]["wifi_rssi"]["score"],
        )
        self.assertGreater(
            anom["dimensions"]["bssid_churn"]["score"],
            calm["dimensions"]["bssid_churn"]["score"],
        )
        self.assertGreater(
            anom["dimensions"]["lte_cell_changes"]["score"],
            calm["dimensions"]["lte_cell_changes"]["score"],
        )
        self.assertEqual(anom["dimensions"]["bssid_churn"]["evil_twin_collisions"], 1)

    def test_weights_checksum_verification(self):
        db = os.path.join(self.tmpdir, "rf.db")
        _create_rf_db(db, populate=True, anomalous=False)
        wpath = os.path.join(self.tmpdir, "weights.json")
        with open(wpath, "w", encoding="utf-8") as fh:
            json.dump({"wifi_rssi": 0.5, "bssid_churn": 0.3, "lte_cell_changes": 0.2}, fh)
        with open(wpath, "rb") as fh:
            wsha = hashlib.sha256(fh.read()).hexdigest()

        bad = rf_anomaly.score_rf_anomalies(db_path=db, weights_path=wpath, weights_sha256="f" * 64)
        self.assertEqual(bad["status"], "UNAVAILABLE")
        self.assertIsNone(bad["composite_score"])

        good = rf_anomaly.score_rf_anomalies(db_path=db, weights_path=wpath, weights_sha256=wsha)
        self.assertEqual(good["status"], "OK")
        self.assertTrue(good["weights"]["checksum_verified"])


class TestDeckLabBenchmark(unittest.TestCase):
    def test_benchmark_rf_suite_runs_and_reports_gates(self):
        with tempfile.TemporaryDirectory(prefix="deck_lab_bench_") as td:
            db_path = os.path.join(td, "rf.db")
            _create_rf_db(db_path, populate=True, anomalous=True)
            cmd = [
                sys.executable,
                os.path.join(LAB_DIR, "rf_anomaly.py"),
                "--db",
                db_path,
                "--state",
                os.path.join(td, "none.json"),
                "--lte-state",
                os.path.join(td, "none_lte.json"),
            ]
            res = benchmark.run_benchmark_suite(
                "rf",
                cmd,
                runs=3,
                threads=2,
                nice_value=10,
                max_rss_mb=150.0,
                timeout_s=15.0,
            )
            self.assertEqual(res["status"], "OK")
            self.assertEqual(len(res["runs"]), 3)
            self.assertEqual(res["network_calls"], 0)
            self.assertTrue(res["graduation_gates"]["peak_rss_under_150mb"])
            self.assertTrue(res["graduation_gates"]["zero_limit_kills"])
            self.assertIsNotNone(res["summary"]["latency"]["median_ms"])
            self.assertIsNotNone(res["summary"]["min_mem_available_mb"])


if __name__ == "__main__":
    unittest.main()
