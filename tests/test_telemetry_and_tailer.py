#!/usr/bin/env python3
"""Tests for background telemetry caching, incremental JSONL tailing, daemon scan caching, and FD hygiene."""

import hashlib
import json
import os
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_test_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS ring_manifest (path TEXT, size INT, sha TEXT, ts REAL)")
    conn.execute("INSERT INTO ring_manifest VALUES ('a.dlf', 100, 'abc', 1.0)")
    conn.execute("INSERT INTO ring_manifest VALUES ('b.dlf', 200, 'def', 2.0)")
    conn.commit()
    conn.close()


def _fresh_gnss_scan(path):
    d = {"fix_n": 0, "nofix_n": 0, "streak": 0, "last_fix_ts": None}
    if not os.path.exists(path):
        return d
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                j = json.loads(line)
            except Exception:
                continue
            if j.get("fix"):
                d["fix_n"] += 1
                d["streak"] = 0
                d["last_fix_ts"] = j.get("ts")
            else:
                d["nofix_n"] += 1
                d["streak"] += 1
    return d


def _fresh_alerts_export(alerts_path, acks_path):
    acks = {}
    if os.path.exists(acks_path):
        with open(acks_path, "r", encoding="utf-8") as f:
            acks = json.loads(f.read())
    alerts = []
    if os.path.exists(alerts_path):
        with open(alerts_path, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    alerts.append(json.loads(s))
                except Exception:
                    continue
    out = {"alerts": alerts, "acks": acks}
    out["sha256"] = hashlib.sha256(json.dumps(out, sort_keys=True).encode()).hexdigest()
    return out


class TestTelemetryAndTailer(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_perf_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_test_db(self.db_path)

        self.gnss_path = os.path.join(self.tmpdir, "gnss.jsonl")
        self.alerts_path = os.path.join(self.tmpdir, "alerts.jsonl")
        self.actlog_path = os.path.join(self.tmpdir, "actlog.jsonl")
        self.acks_path = os.path.join(self.tmpdir, "acks.json")
        self.ring_manifest_path = os.path.join(self.tmpdir, "ring_manifest.txt")
        self.talk_dir = os.path.join(self.tmpdir, "talk")
        os.makedirs(self.talk_dir, exist_ok=True)
        self.estate_mac_path = os.path.join(self.tmpdir, "estate_mac.json")

        self.token = "test-perf-token-0123456789abcdef0123456789"
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig = {
            "RFDB": deck_server.RFDB,
            "GNSS_JSONL": deck_server.GNSS_JSONL,
            "ALERTS_JSONL": deck_server.ALERTS_JSONL,
            "ACTLOG_JSONL": deck_server.ACTLOG_JSONL,
            "ACKS_FILE": deck_server.ACKS_FILE,
            "RING_MANIFEST": deck_server.RING_MANIFEST,
            "TALK_DIR": deck_server.TALK_DIR,
            "ESTATE_MAC_FILE": deck_server.ESTATE_MAC_FILE,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "DECK_TOKEN_FILE": deck_server.DECK_TOKEN_FILE,
            "_TELEMETRY_SNAPSHOT": deck_server._TELEMETRY_SNAPSHOT,
            "_TELEMETRY_LAST_REQUEST_TS": deck_server._TELEMETRY_LAST_REQUEST_TS,
            "TELEMETRY_ACTIVE_WINDOW": deck_server.TELEMETRY_ACTIVE_WINDOW,
            "DAEMON_SCAN_TTL": deck_server.DAEMON_SCAN_TTL,
        }

        deck_server.RFDB = self.db_path
        deck_server.GNSS_JSONL = self.gnss_path
        deck_server.ALERTS_JSONL = self.alerts_path
        deck_server.ACTLOG_JSONL = self.actlog_path
        deck_server.ACKS_FILE = self.acks_path
        deck_server.RING_MANIFEST = self.ring_manifest_path
        deck_server.TALK_DIR = self.talk_dir
        deck_server.ESTATE_MAC_FILE = self.estate_mac_path
        deck_server.AUTH_TOKEN = self.token
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server._TELEMETRY_SNAPSHOT = None
        deck_server._TELEMETRY_LAST_REQUEST_TS = None
        deck_server._TELEMETRY_WAKE.clear()
        deck_server._GNSS_TAILER.reset()
        deck_server._ALERTS_TAILER.reset()
        deck_server._ACTLOG_TAILER.reset()
        with deck_server._DAEMON_CACHE_LOCK:
            deck_server._DAEMON_CACHE["alive"] = None
            deck_server._DAEMON_CACHE["ts"] = 0.0

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        deck_server._TELEMETRY_WAKE.clear()
        deck_server._GNSS_TAILER.reset()
        deck_server._ALERTS_TAILER.reset()
        deck_server._ACTLOG_TAILER.reset()
        with deck_server._DAEMON_CACHE_LOCK:
            deck_server._DAEMON_CACHE["alive"] = None
            deck_server._DAEMON_CACHE["ts"] = 0.0
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_concurrency_telemetry_and_evt_do_not_block_on_slow_dumpsys(self):
        """Mock dumpsys wifi with a 2s delay; /api/telemetry and evt() must return in < 20 ms."""
        entered_dumpsys = threading.Event()
        release_dumpsys = threading.Event()

        real_run = subprocess.run

        def slow_run(cmd, *args, **kwargs):
            if isinstance(cmd, (list, tuple)) and len(cmd) >= 2 and cmd[0] == "/system/bin/dumpsys" and cmd[1] == "wifi":
                entered_dumpsys.set()
                release_dumpsys.wait(timeout=2.0)
                return subprocess.CompletedProcess(cmd, 0, stdout="rssi[-55]\n", stderr="")
            return real_run(cmd, *args, **kwargs)

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        http_thread.start()

        try:
            with mock.patch.object(deck_server.subprocess, "run", side_effect=slow_run):
                # Force wifi() to hit the dumpsys fallback path by making /proc/net/wireless empty
                orig_open = open

                def fake_open(path, *args, **kwargs):
                    if path == "/proc/net/wireless":
                        raise FileNotFoundError(path)
                    return orig_open(path, *args, **kwargs)

                with mock.patch("builtins.open", side_effect=fake_open):
                    collector = threading.Thread(target=deck_server.collect_telemetry_once, daemon=True)
                    collector.start()
                    self.assertTrue(entered_dumpsys.wait(timeout=2.0), "Collector did not reach dumpsys wifi")

                    # Direct telemetry() and evt() must not wait on dumpsys
                    t0 = time.perf_counter()
                    snap = deck_server.telemetry()
                    t_tel = (time.perf_counter() - t0) * 1000.0
                    self.assertLess(t_tel, 20.0, f"telemetry() took {t_tel:.2f} ms")
                    for key in ("ts", "utc", "tz", "cpu", "mem", "wifi", "ips", "sshd", "hb_ok", "hb_ms", "events"):
                        self.assertIn(key, snap)

                    t1 = time.perf_counter()
                    deck_server.evt("TEST", "non-blocking-event")
                    t_evt = (time.perf_counter() - t1) * 1000.0
                    self.assertLess(t_evt, 20.0, f"evt() took {t_evt:.2f} ms")

                    # HTTP /api/telemetry must also return in < 20 ms while dumpsys is sleeping
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/telemetry",
                        headers={"Authorization": f"Bearer {self.token}"},
                    )
                    t2 = time.perf_counter()
                    with urllib.request.urlopen(req, timeout=2) as resp:
                        body = json.loads(resp.read().decode("utf-8"))
                    t_http = (time.perf_counter() - t2) * 1000.0
                    self.assertLess(t_http, 20.0, f"HTTP /api/telemetry took {t_http:.2f} ms")
                    self.assertTrue(any(e["msg"] == "non-blocking-event" for e in body["events"]))

                    # Release dumpsys and wait for background collection to populate cache
                    release_dumpsys.set()
                    collector.join(timeout=3.0)
                    self.assertFalse(collector.is_alive())

                    after = deck_server.telemetry()
                    self.assertEqual(after["wifi"], {"link": None, "rssi": -55})
        finally:
            release_dumpsys.set()
            httpd.shutdown()
            httpd.server_close()

    def test_telemetry_loop_idle_does_not_collect(self):
        """Idle telemetry_loop must perform zero collections and stop cleanly."""
        stop = threading.Event()
        with mock.patch.object(deck_server, "collect_telemetry_once") as m_collect:
            t = threading.Thread(
                target=deck_server.telemetry_loop,
                kwargs={"interval": 0.02, "stop_event": stop, "active_window": 0.2},
                daemon=True,
            )
            t.start()
            time.sleep(0.18)
            self.assertEqual(m_collect.call_count, 0)
            stop.set()
            t.join(timeout=1.0)
            self.assertFalse(t.is_alive(), "telemetry_loop did not exit on stop_event while idle")
            self.assertEqual(m_collect.call_count, 0)

    def test_telemetry_loop_wakes_on_demand_and_pauses_after_window(self):
        """telemetry() wakes telemetry_loop immediately; loop pauses after active_window expires."""
        stop = threading.Event()
        collected = threading.Event()
        calls = []

        def fake_collect():
            calls.append(time.monotonic())
            collected.set()
            return deck_server._empty_telemetry_snapshot()

        with mock.patch.object(deck_server, "collect_telemetry_once", side_effect=fake_collect):
            t = threading.Thread(
                target=deck_server.telemetry_loop,
                kwargs={"interval": 0.02, "stop_event": stop, "active_window": 0.12},
                daemon=True,
            )
            t.start()
            try:
                # Stays idle before any telemetry() call
                time.sleep(0.08)
                self.assertEqual(len(calls), 0)

                # First telemetry() call returns immediately and wakes the loop
                t0 = time.perf_counter()
                snap = deck_server.telemetry()
                self.assertLess((time.perf_counter() - t0) * 1000.0, 20.0)
                self.assertIn("cpu", snap)
                self.assertTrue(collected.wait(timeout=0.5), "telemetry_loop did not wake on telemetry()")

                # Keeps collecting periodically while inside active_window
                time.sleep(0.07)
                self.assertGreaterEqual(len(calls), 2)

                # Wait past active_window so loop transitions back to idle
                time.sleep(0.18)
                count_after_pause = len(calls)
                time.sleep(0.12)
                self.assertEqual(
                    len(calls),
                    count_after_pause,
                    "telemetry_loop continued collecting after active_window expired",
                )

                # A subsequent telemetry() call wakes the loop again
                collected.clear()
                deck_server.telemetry()
                self.assertTrue(collected.wait(timeout=0.5), "telemetry_loop did not re-wake on demand")
                self.assertGreater(len(calls), count_after_pause)
            finally:
                stop.set()
                t.join(timeout=1.0)
                self.assertFalse(t.is_alive())

    def test_telemetry_loop_idle_vs_active_subprocess_forks(self):
        """Idle loop performs zero subprocess forks; active loop collects and caches snapshot."""
        stop = threading.Event()
        collected = threading.Event()
        orig_collect = deck_server.collect_telemetry_once

        def tracked_collect():
            res = orig_collect()
            collected.set()
            return res

        def fake_run(cmd, *args, **kwargs):
            if cmd and cmd[0] == "ip":
                return subprocess.CompletedProcess(cmd, 0, stdout="inet 10.0.0.5/24\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="rssi[-48]\n", stderr="")

        with (
            mock.patch.object(deck_server.subprocess, "run", side_effect=fake_run) as m_run,
            mock.patch.object(deck_server, "collect_telemetry_once", side_effect=tracked_collect),
        ):
            t = threading.Thread(
                target=deck_server.telemetry_loop,
                kwargs={"interval": 0.05, "stop_event": stop, "active_window": 0.2},
                daemon=True,
            )
            t.start()
            try:
                time.sleep(0.15)
                self.assertEqual(m_run.call_count, 0, "Idle telemetry_loop forked subprocesses")

                # First call returns empty snapshot immediately while waking background collector
                first = deck_server.telemetry()
                self.assertEqual(first["ips"], [])
                self.assertTrue(collected.wait(timeout=1.0), "Active telemetry_loop did not collect")
                self.assertGreaterEqual(m_run.call_count, 1)

                # Subsequent call returns populated snapshot
                second = deck_server.telemetry()
                self.assertEqual(second["ips"], ["10.0.0.5"])
            finally:
                stop.set()
                t.join(timeout=1.0)
                self.assertFalse(t.is_alive())

    def test_ips_uses_explicit_timeout(self):
        with mock.patch.object(
            deck_server.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(["ip"], 0, stdout="inet 192.168.1.42/24\n", stderr=""),
        ) as m_run:
            res = deck_server.ips()
            self.assertEqual(res, ["192.168.1.42"])
            self.assertEqual(m_run.call_count, 1)
            self.assertIn("timeout", m_run.call_args.kwargs)
            self.assertIsNotNone(m_run.call_args.kwargs["timeout"])
            self.assertGreater(m_run.call_args.kwargs["timeout"], 0)

    def test_incremental_append_and_partial_lines(self):
        # Initially missing files
        fp0 = deck_server.field_prov()
        self.assertEqual((fp0["fix_n"], fp0["nofix_n"], fp0["streak"], fp0["last_fix_ts"]), (0, 0, 0, None))
        self.assertEqual(fp0["alerts_n"], 0)
        self.assertEqual(deck_server.actlog_recent(), [])

        # Write initial rows
        with open(self.gnss_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": 100.0, "fix": 0}) + "\n")
            f.write(json.dumps({"ts": 110.0, "fix": 1}) + "\n")
            f.write(json.dumps({"ts": 120.0, "fix": 0}) + "\n")
        with open(self.alerts_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": 10.0, "type": "talk", "id": "a1"}) + "\n")
            f.write(json.dumps({"ts": 20.0, "type": "wifi", "id": "a2"}) + "\n")
        with open(self.acks_path, "w", encoding="utf-8") as f:
            json.dump({"a1": "ACK"}, f)
        with open(self.actlog_path, "w", encoding="utf-8") as f:
            for i in range(35):
                f.write(json.dumps({"ts": float(i), "action": f"act_{i}"}) + "\n")

        fp1 = deck_server.field_prov()
        self.assertEqual(fp1["fix_n"], 1)
        self.assertEqual(fp1["nofix_n"], 2)
        self.assertEqual(fp1["streak"], 1)
        self.assertEqual(fp1["last_fix_ts"], 110.0)
        self.assertEqual(fp1["alerts_n"], 2)
        self.assertEqual(fp1["ring_n"], 2)  # from SQLite fallback

        exp1 = deck_server.alerts_export()
        self.assertEqual(exp1, _fresh_alerts_export(self.alerts_path, self.acks_path))

        act1 = deck_server.actlog_recent()
        self.assertEqual(len(act1), 30)
        self.assertEqual(act1[0]["action"], "act_5")
        self.assertEqual(act1[-1]["action"], "act_34")

        # Write a partial trailing line (no newline yet) to each file; must NOT corrupt or advance past it
        with open(self.gnss_path, "a", encoding="utf-8") as f:
            f.write('{"ts": 130.0, "fi')
        with open(self.alerts_path, "a", encoding="utf-8") as f:
            f.write('{"ts": 30.0, "type": "ta')
        with open(self.actlog_path, "a", encoding="utf-8") as f:
            f.write('{"ts": 35.0, "action": "ac')

        fp_partial = deck_server.field_prov()
        self.assertEqual((fp_partial["fix_n"], fp_partial["nofix_n"], fp_partial["streak"], fp_partial["last_fix_ts"]),
                         (1, 2, 1, 110.0))
        self.assertEqual(fp_partial["alerts_n"], 2)
        self.assertEqual(len(deck_server.actlog_recent()), 30)
        self.assertEqual(deck_server.actlog_recent()[-1]["action"], "act_34")

        # Complete the partial lines and append more
        with open(self.gnss_path, "a", encoding="utf-8") as f:
            f.write('x": 1}\n')
            f.write(json.dumps({"ts": 140.0, "fix": 0}) + "\n")
            f.write(json.dumps({"ts": 150.0, "fix": 0}) + "\n")
        with open(self.alerts_path, "a", encoding="utf-8") as f:
            f.write('lk", "id": "a3"}\n')
        with open(self.actlog_path, "a", encoding="utf-8") as f:
            f.write('t_35"}\n')

        fp2 = deck_server.field_prov()
        expected_gnss = _fresh_gnss_scan(self.gnss_path)
        self.assertEqual(
            (fp2["fix_n"], fp2["nofix_n"], fp2["streak"], fp2["last_fix_ts"]),
            (expected_gnss["fix_n"], expected_gnss["nofix_n"], expected_gnss["streak"], expected_gnss["last_fix_ts"]),
        )
        self.assertEqual((fp2["fix_n"], fp2["nofix_n"], fp2["streak"], fp2["last_fix_ts"]), (2, 4, 2, 130.0))
        self.assertEqual(fp2["alerts_n"], 3)
        self.assertEqual(deck_server.alerts_export(), _fresh_alerts_export(self.alerts_path, self.acks_path))

        # Updating acks.json invalidates cached sha256
        with open(self.acks_path, "w", encoding="utf-8") as f:
            json.dump({"a1": "ACK", "a3": "ACK"}, f)
        self.assertEqual(deck_server.alerts_export(), _fresh_alerts_export(self.alerts_path, self.acks_path))

        act2 = deck_server.actlog_recent()
        self.assertEqual(len(act2), 30)
        self.assertEqual(act2[0]["action"], "act_6")
        self.assertEqual(act2[-1]["action"], "act_35")

    def test_truncation_and_replacement_reset_tailers(self):
        # Populate initial files
        with open(self.gnss_path, "w", encoding="utf-8") as f:
            for i in range(10):
                f.write(json.dumps({"ts": float(i), "fix": 1 if i % 2 == 0 else 0}) + "\n")
        with open(self.alerts_path, "w", encoding="utf-8") as f:
            for i in range(5):
                f.write(json.dumps({"ts": float(i), "id": f"old_{i}"}) + "\n")
        with open(self.actlog_path, "w", encoding="utf-8") as f:
            for i in range(10):
                f.write(json.dumps({"ts": float(i), "action": f"old_{i}"}) + "\n")

        self.assertEqual(deck_server.field_prov()["fix_n"], 5)
        self.assertEqual(deck_server.alerts_count(), 5)
        self.assertEqual(len(deck_server.actlog_recent()), 10)

        # 1. In-place truncation (same inode, smaller size)
        with open(self.gnss_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": 500.0, "fix": 1}) + "\n")
        with open(self.alerts_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": 500.0, "id": "trunc_0"}) + "\n")
        with open(self.actlog_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": 500.0, "action": "trunc_0"}) + "\n")

        fp_trunc = deck_server.field_prov()
        self.assertEqual(
            (fp_trunc["fix_n"], fp_trunc["nofix_n"], fp_trunc["streak"], fp_trunc["last_fix_ts"]),
            (1, 0, 0, 500.0),
        )
        self.assertEqual(fp_trunc["alerts_n"], 1)
        self.assertEqual(deck_server.alerts_export(), _fresh_alerts_export(self.alerts_path, self.acks_path))
        self.assertEqual(deck_server.actlog_recent(), [{"ts": 500.0, "action": "trunc_0"}])

        # 2. Atomic file replacement (new inode, even if larger than previous size)
        for target, lines in (
            (self.gnss_path, [
                json.dumps({"ts": 900.0, "fix": 0}),
                json.dumps({"ts": 910.0, "fix": 0}),
                json.dumps({"ts": 920.0, "fix": 1}),
            ]),
            (self.alerts_path, [
                json.dumps({"ts": 900.0, "id": "rep_0"}),
                json.dumps({"ts": 901.0, "id": "rep_1"}),
            ]),
            (self.actlog_path, [
                json.dumps({"ts": 900.0, "action": "rep_0"}),
                json.dumps({"ts": 901.0, "action": "rep_1"}),
            ]),
        ):
            tmp = target + ".new"
            with open(tmp, "w", encoding="utf-8") as f:
                for ln in lines:
                    f.write(ln + "\n")
            os.replace(tmp, target)

        fp_rep = deck_server.field_prov()
        expected = _fresh_gnss_scan(self.gnss_path)
        self.assertEqual(
            (fp_rep["fix_n"], fp_rep["nofix_n"], fp_rep["streak"], fp_rep["last_fix_ts"]),
            (expected["fix_n"], expected["nofix_n"], expected["streak"], expected["last_fix_ts"]),
        )
        self.assertEqual(fp_rep["alerts_n"], 2)
        self.assertEqual(deck_server.alerts_export(), _fresh_alerts_export(self.alerts_path, self.acks_path))
        self.assertEqual([x["action"] for x in deck_server.actlog_recent()], ["rep_0", "rep_1"])

        # 3. Truncate to empty (0 bytes) vs delete
        with open(self.alerts_path, "w", encoding="utf-8"):
            pass
        self.assertEqual(deck_server.alerts_count(), 0)
        os.unlink(self.alerts_path)
        self.assertEqual(deck_server.alerts_count(), 0)

    def test_daemon_scan_is_cached_in_estate(self):
        deck_server.DAEMON_SCAN_TTL = 60.0
        with mock.patch.object(deck_server, "_scan_daemons", wraps=deck_server._scan_daemons) as m_scan:
            e1 = deck_server.estate()
            e2 = deck_server.estate()
            e3 = deck_server.estate()
            self.assertEqual(m_scan.call_count, 1)
            self.assertEqual(e1["daemons"], e2["daemons"])
            self.assertEqual(e2["daemons"], e3["daemons"])
            self.assertEqual(e1["daemons_total"], len(deck_server.DAEMON_NAMES))

    def test_no_file_descriptor_leak_over_100_calls(self):
        with open(self.gnss_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": 1.0, "fix": 1}) + "\n")
        with open(self.alerts_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": 1.0, "type": "talk"}) + "\n")
        with open(self.actlog_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": 1.0, "action": "ping"}) + "\n")
        with open(self.acks_path, "w", encoding="utf-8") as f:
            json.dump({}, f)

        # Warm up once
        deck_server.collect_telemetry_once()
        deck_server.telemetry()
        deck_server.estate()
        deck_server.field_prov()
        deck_server.alerts_export()
        deck_server.actlog_recent()

        fd_before = len(os.listdir("/proc/self/fd"))
        for _ in range(100):
            deck_server.telemetry()
            deck_server.estate()
            deck_server.field_prov()
            deck_server.alerts_export()
            deck_server.actlog_recent()
        # Also run background collector multiple times to ensure no FD leaks there
        for _ in range(10):
            deck_server.collect_telemetry_once()
        fd_after = len(os.listdir("/proc/self/fd"))
        self.assertLessEqual(fd_after, fd_before, f"FD leak detected: before={fd_before}, after={fd_after}")

    def test_24h_fixture_steady_state_under_5ms(self):
        """24-hour fixture: 8,640 GNSS rows, 2,000 alert rows, 1,000 action rows; steady-state combined median < 5 ms."""
        with open(self.gnss_path, "w", encoding="utf-8") as f:
            for i in range(8640):
                f.write(json.dumps({"ts": 1700000000.0 + i * 10, "fix": 1 if i % 600 == 0 else 0, "type": "nofix"}) + "\n")
        with open(self.alerts_path, "w", encoding="utf-8") as f:
            for i in range(2000):
                f.write(json.dumps({"ts": 1700000000.0 + i * 40, "type": "talk", "detail": f"alert {i}"}) + "\n")
        with open(self.actlog_path, "w", encoding="utf-8") as f:
            for i in range(1000):
                f.write(json.dumps({"ts": 1700000000.0 + i * 80, "action": "watch_add", "params": {"key": f"k{i}"}, "result": {"ok": True}}) + "\n")
        with open(self.acks_path, "w", encoding="utf-8") as f:
            json.dump({"0": "ACK"}, f)
        with open(self.ring_manifest_path, "w", encoding="utf-8") as f:
            f.write("ring1.dlf\nring2.dlf\n")

        # Initial cold pass builds tailer state
        fp = deck_server.field_prov()
        self.assertEqual(fp["fix_n"] + fp["nofix_n"], 8640)
        exp = deck_server.alerts_export()
        self.assertEqual(len(exp["alerts"]), 2000)
        act = deck_server.actlog_recent()
        self.assertEqual(len(act), 30)
        self.assertEqual(deck_server.alerts_count(), 2000)

        # Steady-state incremental reads (with periodic single-line appends)
        totals_ms = []
        for i in range(25):
            if i % 5 == 0:
                with open(self.gnss_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"ts": 1700100000.0 + i, "fix": 0}) + "\n")
            t0 = time.perf_counter()
            deck_server.field_prov()
            deck_server.alerts_export()
            deck_server.actlog_recent()
            deck_server.alerts_count()
            totals_ms.append((time.perf_counter() - t0) * 1000.0)

        med_ms = statistics.median(totals_ms)
        self.assertLess(med_ms, 5.0, f"Combined steady-state median latency {med_ms:.3f} ms >= 5.0 ms")

    def test_unified_rf_watchdog_and_ptt_alerts_count_export_and_rotation(self):
        import rf_watchdog
        import talk_ptt
        from state_io import RotatingJsonlWriter

        wd_db = os.path.join(self.tmpdir, "wd_rf.db")
        conn = sqlite3.connect(wd_db)
        conn.execute(
            "CREATE TABLE wifi (bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT, cipher TEXT, vendor TEXT, first REAL, last REAL)"
        )
        conn.execute("CREATE TABLE watch (key TEXT PRIMARY KEY, ts REAL)")
        conn.execute("CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)")
        now_ts = time.time()
        conn.executemany(
            "INSERT INTO wifi VALUES (?,?,?,?,?,?,?,?,?)",
            [
                ("aa:77:00:00:00:01", "UnifiedNet", 1, 2412, -45, "WPA2", "V", now_ts, now_ts),
                ("aa:77:00:00:00:02", "UnifiedNet", 6, 2437, -47, "WPA2", "V", now_ts, now_ts),
            ],
        )
        conn.commit()
        conn.close()

        wd_state = os.path.join(self.tmpdir, "wd_deck_state.json")
        with open(wd_state, "w", encoding="utf-8") as f:
            json.dump({}, f)

        orig_wd = {
            "DB": rf_watchdog.DB,
            "STATE": rf_watchdog.STATE,
            "BASE": rf_watchdog.BASE,
            "OUT": rf_watchdog.OUT,
            "ALERTS_JSONL": rf_watchdog.ALERTS_JSONL,
            "WD_RESET": rf_watchdog.WD_RESET,
            "LTE_STATE": rf_watchdog.LTE_STATE,
            "MIB_OBS": rf_watchdog.MIB_OBS,
            "PAGING_OBS": rf_watchdog.PAGING_OBS,
            "ha_push": rf_watchdog.ha_push,
            "_hb": rf_watchdog._hb,
        }
        orig_alert_t = dict(rf_watchdog.ALERT_T)
        try:
            rf_watchdog.DB = wd_db
            rf_watchdog.STATE = wd_state
            rf_watchdog.BASE = os.path.join(self.tmpdir, "wd_base.json")
            rf_watchdog.OUT = os.path.join(self.tmpdir, "wd_out.json")
            rf_watchdog.ALERTS_JSONL = self.alerts_path
            rf_watchdog.WD_RESET = os.path.join(self.tmpdir, "wd_reset")
            rf_watchdog.LTE_STATE = os.path.join(self.tmpdir, "wd_lte.json")
            rf_watchdog.MIB_OBS = os.path.join(self.tmpdir, "wd_mib.json")
            rf_watchdog.PAGING_OBS = os.path.join(self.tmpdir, "wd_paging.json")
            rf_watchdog.ha_push = lambda *args, **kwargs: None
            rf_watchdog._hb = 0
            rf_watchdog.ALERT_T.clear()

            # 1. RF watchdog emits 2 NEW_BSSID + 1 EVIL_TWIN into shared alerts.jsonl.
            rf_watchdog.run_cycle({"bssids": {}, "ssid_bss": {}}, [], dirty=False)

            # 2. PTT daemon appends a push-to-talk release into the same alerts.jsonl.
            ok = talk_ptt.append_alerts_jsonl(
                {"ts": now_ts, "type": "talk", "detail": "ptt release (ts-up) dur=1.2 wav=/data/local/talk/talk_1.wav bytes=3200"},
                path=self.alerts_path,
            )
            self.assertTrue(ok)

            # 3. Verify combined counts in alerts_count() and field_prov().
            self.assertEqual(deck_server.alerts_count(), 4)
            self.assertEqual(deck_server.field_prov()["alerts_n"], 4)

            # 4. Pair EVIL_TWIN alert with its ts|rule ack in acks.json and verify export + sha256.
            exp_pre = deck_server.alerts_export()
            evil = next(a for a in exp_pre["alerts"] if a.get("rule") == "EVIL_TWIN")
            ptt = next(a for a in exp_pre["alerts"] if a.get("type") == "talk")
            self.assertEqual(evil["source"], "rf_watchdog")
            self.assertEqual(evil["ack_id"], f"{evil['ts']}|EVIL_TWIN")
            self.assertEqual(ptt["source"], "talk_ptt")
            self.assertEqual(ptt["sev"], "INFO")

            with open(self.acks_path, "w", encoding="utf-8") as f:
                json.dump({evil["ack_id"]: "ACK"}, f)

            exp = deck_server.alerts_export()
            self.assertEqual(exp, _fresh_alerts_export(self.alerts_path, self.acks_path))
            self.assertEqual(exp["acks"][evil["ack_id"]], "ACK")
            self.assertEqual(len(exp["alerts"]), 4)

            # 5. Rotate alerts.jsonl via locked RotatingJsonlWriter and verify tailer resets cleanly.
            rot = RotatingJsonlWriter(
                self.alerts_path, max_bytes=200, backup_count=1, keep_open=False, file_lock=True
            )
            rot.write_record({"source": "rf_watchdog", "ts": "2026-12-20T12:00:00+0000", "sev": "HIGH", "rule": "CELL_RECONFIG", "data": "post-rot", "detail": "post-rot", "ack_id": "2026-12-20T12:00:00+0000|CELL_RECONFIG"})
            self.assertEqual(deck_server.alerts_count(), 1)
            exp_rot = deck_server.alerts_export()
            self.assertEqual(exp_rot, _fresh_alerts_export(self.alerts_path, self.acks_path))
            self.assertEqual(exp_rot["alerts"][0]["rule"], "CELL_RECONFIG")
        finally:
            for k, v in orig_wd.items():
                setattr(rf_watchdog, k, v)
            rf_watchdog.ALERT_T.clear()
            rf_watchdog.ALERT_T.update(orig_alert_t)


if __name__ == "__main__":
    unittest.main()
