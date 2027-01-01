#!/usr/bin/env python3
"""Tests for background telemetry caching, incremental JSONL tailing, daemon scan caching, and FD hygiene."""

import hashlib
import json
import math
import os
import shutil
import socket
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
            if not isinstance(j, dict):
                continue
            rec_type = j.get("type")
            if rec_type == "init":
                continue
            has_fix_key = "fix" in j
            if not has_fix_key and rec_type not in ("fix", "nofix"):
                continue
            if rec_type == "fix" or (has_fix_key and bool(j.get("fix"))):
                d["fix_n"] += 1
                d["streak"] = 0
                ts = j.get("ts")
                if isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts):
                    d["last_fix_ts"] = ts
            elif rec_type == "nofix" or (has_fix_key and not j.get("fix")):
                d["nofix_n"] += 1
                d["streak"] += 1
    return d


def _fresh_alerts_export(alerts_path, acks_path, watchdog_path=None):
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
                    rec = json.loads(s)
                    if isinstance(rec, dict) and not rec.get("source"):
                        rec["source"] = "talk_ptt"
                    alerts.append(rec)
                except Exception:
                    continue
    if watchdog_path and os.path.exists(watchdog_path):
        try:
            with open(watchdog_path, "r", encoding="utf-8") as f:
                wd_data = json.loads(f.read())
            if isinstance(wd_data, dict) and isinstance(wd_data.get("alerts"), list):
                for item in wd_data["alerts"]:
                    if not isinstance(item, dict):
                        continue
                    rec = {
                        k: v
                        for k, v in item.items()
                        if not (isinstance(k, str) and k.startswith("_"))
                    }
                    rec["source"] = "watchdog"
                    ts_val = "" if rec.get("ts") is None else rec.get("ts")
                    rule_val = "" if rec.get("rule") is None else rec.get("rule")
                    rec["ack_id"] = f"{ts_val}|{rule_val}"
                    alerts.append(rec)
        except Exception:
            pass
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
        self.sent_dir = os.path.join(self.tmpdir, "edge-core")
        os.makedirs(self.sent_dir, exist_ok=True)
        self.watchdog_path = os.path.join(self.sent_dir, "watchdog_state.json")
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
            "SENT": deck_server.SENT,
            "ESTATE_MAC_FILE": deck_server.ESTATE_MAC_FILE,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "DECK_TOKEN_FILE": deck_server.DECK_TOKEN_FILE,
            "_TELEMETRY_SNAPSHOT": deck_server._TELEMETRY_SNAPSHOT,
            "_TELEMETRY_LAST_REQUEST_TS": deck_server._TELEMETRY_LAST_REQUEST_TS,
            "TELEMETRY_ACTIVE_WINDOW": deck_server.TELEMETRY_ACTIVE_WINDOW,
            "TELEMETRY_SUBPROC_TTL": deck_server.TELEMETRY_SUBPROC_TTL,
            "DAEMON_SCAN_TTL": deck_server.DAEMON_SCAN_TTL,
            "HEARTBEAT_TARGET": deck_server.HEARTBEAT_TARGET,
        }
        with deck_server.LOCK:
            self._orig_hb = (deck_server.STATE["hb_ok"], deck_server.STATE["hb_ms"])
            deck_server.STATE["hb_ok"] = False
            deck_server.STATE["hb_ms"] = None

        deck_server.RFDB = self.db_path
        deck_server.GNSS_JSONL = self.gnss_path
        deck_server.ALERTS_JSONL = self.alerts_path
        deck_server.ACTLOG_JSONL = self.actlog_path
        deck_server.ACKS_FILE = self.acks_path
        deck_server.RING_MANIFEST = self.ring_manifest_path
        deck_server.TALK_DIR = self.talk_dir
        deck_server.SENT = self.sent_dir
        deck_server.ESTATE_MAC_FILE = self.estate_mac_path
        deck_server.AUTH_TOKEN = self.token
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server._TELEMETRY_SNAPSHOT = None
        deck_server._TELEMETRY_LAST_REQUEST_TS = None
        deck_server._TELEMETRY_WAKE.clear()
        deck_server._HEARTBEAT_WAKE.clear()
        deck_server._reset_telemetry_subproc_cache()
        deck_server._GNSS_TAILER.reset()
        deck_server._ALERTS_TAILER.reset()
        deck_server._ACTLOG_TAILER.reset()
        with deck_server._DAEMON_CACHE_LOCK:
            deck_server._DAEMON_CACHE["alive"] = None
            deck_server._DAEMON_CACHE["ts"] = 0.0

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        with deck_server.LOCK:
            deck_server.STATE["hb_ok"], deck_server.STATE["hb_ms"] = self._orig_hb
        deck_server._TELEMETRY_WAKE.clear()
        deck_server._HEARTBEAT_WAKE.clear()
        deck_server._reset_telemetry_subproc_cache()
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

    def test_gnss_tailer_filters_init_metadata_non_dicts_and_malformed_ts(self):
        # Startup init record alone must not inflate nofix_n or streak
        with open(self.gnss_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": 1700000000.0,
                "type": "init",
                "pid": 1234,
                "cadence_s": 10,
                "source": "dumpsys_location",
            }) + "\n")
            # Non-dict JSON lines and unrelated metadata dicts must be ignored safely
            f.write("[1, 2, 3]\n")
            f.write("42\n")
            f.write("null\n")
            f.write('"hello"\n')
            f.write(json.dumps({"type": "heartbeat", "ts": 1700000001.0}) + "\n")
            f.write("{}\n")

        fp0 = deck_server.field_prov()
        self.assertEqual((fp0["fix_n"], fp0["nofix_n"], fp0["streak"], fp0["last_fix_ts"]), (0, 0, 0, None))
        self.assertEqual(
            (fp0["fix_n"], fp0["nofix_n"], fp0["streak"], fp0["last_fix_ts"]),
            tuple(_fresh_gnss_scan(self.gnss_path)[k] for k in ("fix_n", "nofix_n", "streak", "last_fix_ts")),
        )

        # Append a typed fix, followed by a restart init record, followed by typed/legacy nofix & fix with malformed ts
        with open(self.gnss_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": 1700000010.0, "type": "fix", "fix": 1}) + "\n")
            f.write(json.dumps({"ts": 1700000020.0, "type": "init", "pid": 5678}) + "\n")

        fp1 = deck_server.field_prov()
        self.assertEqual((fp1["fix_n"], fp1["nofix_n"], fp1["streak"], fp1["last_fix_ts"]), (1, 0, 0, 1700000010.0))

        # Malformed ts values (string, bool, null, NaN, Infinity) must count fix but preserve last valid last_fix_ts
        with open(self.gnss_path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": "not-a-timestamp", "type": "fix", "fix": 1}) + "\n")
            f.write(json.dumps({"ts": True, "type": "fix"}) + "\n")
            f.write(json.dumps({"ts": None, "fix": 1}) + "\n")
            f.write('{"ts": NaN, "type": "fix", "fix": 1}\n')
            f.write('{"ts": Infinity, "type": "fix", "fix": 1}\n')
            f.write(json.dumps({"ts": 1700000030.0, "type": "nofix"}) + "\n")
            f.write(json.dumps({"ts": 1700000040.0, "fix": 0}) + "\n")
            f.write(json.dumps({"ts": 1700000050.0, "type": "init", "pid": 9999}) + "\n")

        fp2 = deck_server.field_prov()
        self.assertEqual((fp2["fix_n"], fp2["nofix_n"], fp2["streak"], fp2["last_fix_ts"]), (6, 2, 2, 1700000010.0))
        expected = _fresh_gnss_scan(self.gnss_path)
        self.assertEqual(
            (fp2["fix_n"], fp2["nofix_n"], fp2["streak"], fp2["last_fix_ts"]),
            (expected["fix_n"], expected["nofix_n"], expected["streak"], expected["last_fix_ts"]),
        )

    def test_field_prov_missing_storage_returns_negative_one_sentinels(self):
        # Missing ring manifest + missing SQLite DB and missing talk directory -> -1 sentinels preserved
        deck_server.RING_MANIFEST = os.path.join(self.tmpdir, "no_such_ring_manifest.txt")
        deck_server.RFDB = os.path.join(self.tmpdir, "no_such_dir", "missing.db")
        deck_server.TALK_DIR = os.path.join(self.tmpdir, "no_such_talk_dir")

        fp = deck_server.field_prov()
        self.assertEqual(fp["ring_n"], -1)
        self.assertEqual(fp["talk_n"], -1)
        self.assertEqual(fp["alerts_n"], 0)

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

    def test_estate_tracks_rf_watchdog_daemon_health(self):
        self.assertEqual(deck_server.DAEMON_NAMES.get("rf_watchdog"), "rf_watchdog.py")
        self.assertEqual(deck_server.DAEMON_NAMES.get("watchdog"), "deck_supervisor.py")

        all_up = {k: 1 for k in deck_server.DAEMON_NAMES}
        watchdog_down = dict(all_up)
        watchdog_down["rf_watchdog"] = 0

        deck_server.DAEMON_SCAN_TTL = 0.0
        with mock.patch.object(deck_server, "_scan_daemons", return_value=all_up):
            e_up = deck_server.estate()
        self.assertEqual(e_up["daemons"]["rf_watchdog"], 1)
        self.assertEqual(e_up["daemons_total"], len(deck_server.DAEMON_NAMES))
        self.assertEqual(e_up["daemons_up"], len(deck_server.DAEMON_NAMES))

        with mock.patch.object(deck_server, "_scan_daemons", return_value=watchdog_down):
            e_down = deck_server.estate()
        self.assertEqual(e_down["daemons"]["rf_watchdog"], 0)
        self.assertEqual(e_down["daemons_total"], len(deck_server.DAEMON_NAMES))
        self.assertEqual(e_down["daemons_up"], len(deck_server.DAEMON_NAMES) - 1)

    def test_estate_tracks_rndis_keep_and_status_file(self):
        self.assertEqual(deck_server.DAEMON_NAMES.get("rndis_keep"), "rndis_keep.py")
        all_up = {k: 1 for k in deck_server.DAEMON_NAMES}
        rndis_down = dict(all_up)
        rndis_down["rndis_keep"] = 0

        status_path = os.path.join(self.tmpdir, "rndis_keep.status.json")
        status_payload = {
            "iface": "rndis0",
            "cidr": "10.77.77.2/24",
            "state": "UP",
            "mode": "netlink",
            "has_ip": True,
            "recovery_count": 3,
            "last_reconcile_ts": 1700000123.5,
            "last_error": None,
        }
        with open(status_path, "w", encoding="utf-8") as fh:
            json.dump(status_payload, fh)

        deck_server.DAEMON_SCAN_TTL = 0.0
        with mock.patch.object(deck_server, "RNDIS_STATUS_FILE", status_path), \
             mock.patch.object(deck_server, "_scan_daemons", return_value=dict(all_up)):
            e_up = deck_server.estate()
        self.assertEqual(e_up["daemons"]["rndis_keep"], 1)
        self.assertEqual(e_up["daemons_total"], len(deck_server.DAEMON_NAMES))
        self.assertEqual(e_up["daemons_up"], len(deck_server.DAEMON_NAMES))
        self.assertEqual(e_up["rndis_keep"]["state"], "UP")
        self.assertEqual(e_up["rndis_keep"]["mode"], "netlink")
        self.assertTrue(e_up["rndis_keep"]["has_ip"])
        self.assertEqual(e_up["rndis_keep"]["recovery_count"], 3)
        self.assertEqual(e_up["rndis_keep"]["last_reconcile_ts"], 1700000123.5)
        self.assertIsNone(e_up["rndis_keep"]["last_error"])

        # Down daemon decrements daemons_up; error field surfaces from status file
        status_payload["state"] = "ERROR"
        status_payload["has_ip"] = False
        status_payload["last_error"] = "ip link set rndis0 up exited with code 2"
        with open(status_path, "w", encoding="utf-8") as fh:
            json.dump(status_payload, fh)
        with mock.patch.object(deck_server, "RNDIS_STATUS_FILE", status_path), \
             mock.patch.object(deck_server, "_scan_daemons", return_value=dict(rndis_down)):
            e_down = deck_server.estate()
        self.assertEqual(e_down["daemons"]["rndis_keep"], 0)
        self.assertEqual(e_down["daemons_up"], len(deck_server.DAEMON_NAMES) - 1)
        self.assertEqual(e_down["rndis_keep"]["state"], "ERROR")
        self.assertEqual(e_down["rndis_keep"]["last_error"], "ip link set rndis0 up exited with code 2")

        # Symlinked status file is rejected safely (returns None)
        sym_status = os.path.join(self.tmpdir, "sym_rndis_status.json")
        os.symlink(status_path, sym_status)
        with mock.patch.object(deck_server, "RNDIS_STATUS_FILE", sym_status), \
             mock.patch.object(deck_server, "_scan_daemons", return_value=dict(all_up)):
            e_sym = deck_server.estate()
        self.assertIsNone(e_sym["rndis_keep"])

    def test_estate_sensor_daemon_capability_and_health_reporting(self):
        self.assertEqual(
            deck_server.OPTIONAL_DAEMON_NAMES.get("sensor_daemon"),
            "sensor_daemon.py",
        )
        input_devs = os.path.join(self.tmpdir, "input_devices")
        deck_server.DAEMON_SCAN_TTL = 0.0

        all_core_up = {k: 1 for k in deck_server.DAEMON_NAMES}
        all_core_up["sensor_daemon"] = 0

        # 1. Sensor hardware absent: no false degraded count, state == "unsupported"
        with open(input_devs, "w", encoding="utf-8") as fh:
            fh.write('N: Name="Touchscreen"\nH: Handlers=event0\n\n')
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_ENABLE_SENSOR_DAEMON", None)
            with mock.patch.object(deck_server, "INPUT_DEVICES_PATH", input_devs), \
                 mock.patch.object(deck_server, "DECK_DIR", self.tmpdir), \
                 mock.patch.object(deck_server, "_scan_daemons", return_value=dict(all_core_up)):
                e_unsup = deck_server.estate()
        self.assertEqual(e_unsup["daemons"]["sensor_daemon"], 0)
        self.assertEqual(e_unsup["sensor_daemon"]["state"], "unsupported")
        self.assertFalse(e_unsup["sensor_daemon"]["hardware_available"])
        self.assertFalse(e_unsup["sensor_daemon"]["expected"])
        self.assertFalse(e_unsup["sensor_daemon"]["running"])
        self.assertEqual(e_unsup["daemons_total"], len(deck_server.DAEMON_NAMES))
        self.assertEqual(e_unsup["daemons_up"], len(deck_server.DAEMON_NAMES))

        # 2. Sensor hardware present + daemon crashed: degraded count, state == "down"
        with open(input_devs, "w", encoding="utf-8") as fh:
            fh.write('N: Name="bmi160_accel"\nH: Handlers=event2\n\n')
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_ENABLE_SENSOR_DAEMON", None)
            with mock.patch.object(deck_server, "INPUT_DEVICES_PATH", input_devs), \
                 mock.patch.object(deck_server, "DECK_DIR", self.tmpdir), \
                 mock.patch.object(deck_server, "_scan_daemons", return_value=dict(all_core_up)):
                e_crashed = deck_server.estate()
        self.assertEqual(e_crashed["sensor_daemon"]["state"], "down")
        self.assertTrue(e_crashed["sensor_daemon"]["hardware_available"])
        self.assertTrue(e_crashed["sensor_daemon"]["expected"])
        self.assertEqual(e_crashed["daemons_total"], len(deck_server.DAEMON_NAMES) + 1)
        self.assertEqual(e_crashed["daemons_up"], len(deck_server.DAEMON_NAMES))

        # 3. Sensor hardware present + daemon running: healthy count, state == "running"
        all_with_sensor = dict(all_core_up)
        all_with_sensor["sensor_daemon"] = 1
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_ENABLE_SENSOR_DAEMON", None)
            with mock.patch.object(deck_server, "INPUT_DEVICES_PATH", input_devs), \
                 mock.patch.object(deck_server, "DECK_DIR", self.tmpdir), \
                 mock.patch.object(deck_server, "_scan_daemons", return_value=all_with_sensor):
                e_running = deck_server.estate()
        self.assertEqual(e_running["daemons"]["sensor_daemon"], 1)
        self.assertEqual(e_running["sensor_daemon"]["state"], "running")
        self.assertTrue(e_running["sensor_daemon"]["running"])
        self.assertEqual(e_running["daemons_total"], len(deck_server.DAEMON_NAMES) + 1)
        self.assertEqual(e_running["daemons_up"], len(deck_server.DAEMON_NAMES) + 1)

        # 4. Explicit disable via DECK_ENABLE_SENSOR_DAEMON=0 on sensor-equipped host
        with mock.patch.dict(os.environ, {"DECK_ENABLE_SENSOR_DAEMON": "0"}), \
             mock.patch.object(deck_server, "INPUT_DEVICES_PATH", input_devs), \
             mock.patch.object(deck_server, "DECK_DIR", self.tmpdir), \
             mock.patch.object(deck_server, "_scan_daemons", return_value=dict(all_core_up)):
            e_disabled = deck_server.estate()
        self.assertEqual(e_disabled["sensor_daemon"]["state"], "disabled")
        self.assertTrue(e_disabled["sensor_daemon"]["hardware_available"])
        self.assertFalse(e_disabled["sensor_daemon"]["expected"])
        self.assertEqual(e_disabled["daemons_total"], len(deck_server.DAEMON_NAMES))
        self.assertEqual(e_disabled["daemons_up"], len(deck_server.DAEMON_NAMES))

    def test_estate_battery_pct_validation(self):
        all_up = {k: 1 for k in deck_server.DAEMON_NAMES}
        deck_server.DAEMON_SCAN_TTL = 0.0
        cases = [
            (None, None),
            ("", None),
            ("not-a-number", None),
            ("-1", None),
            ("-50", None),
            ("101", None),
            ("999", None),
            (True, None),
            (False, None),
            ("0", 0),
            ("20", 20),
            ("85", 85),
            ("100", 100),
        ]
        for raw_val, expected in cases:
            with self.subTest(raw_val=raw_val):
                def _fake_rd(path, default=None, _v=raw_val):
                    if path == "/sys/class/power_supply/battery/capacity":
                        return _v
                    return default
                with mock.patch.object(deck_server, "rd", side_effect=_fake_rd), \
                     mock.patch.object(deck_server, "_scan_daemons", return_value=dict(all_up)):
                    res = deck_server.estate()
                self.assertEqual(res["battery_pct"], expected)
                if expected is None:
                    self.assertIsNone(res["battery_pct"])
                else:
                    self.assertIs(type(res["battery_pct"]), int)

    def test_estate_mac_payload_validation(self):
        all_up = {k: 1 for k in deck_server.DAEMON_NAMES}
        deck_server.DAEMON_SCAN_TTL = 0.0

        # Missing ESTATE_MAC_FILE -> None
        if os.path.exists(self.estate_mac_path):
            os.unlink(self.estate_mac_path)
        with mock.patch.object(deck_server, "_scan_daemons", return_value=dict(all_up)):
            self.assertIsNone(deck_server.estate()["mac"])

        # Malformed JSON and non-dict JSON payloads -> None
        for raw_payload in ["{bad json", "[]", "[1, 2]", '"ok"', "123", "null", "true"]:
            with self.subTest(non_dict=raw_payload):
                with open(self.estate_mac_path, "w", encoding="utf-8") as fh:
                    fh.write(raw_payload)
                with mock.patch.object(deck_server, "_scan_daemons", return_value=dict(all_up)):
                    self.assertIsNone(deck_server.estate()["mac"])

        # Dict payloads with valid numeric ts (int and float)
        for ts_val in [1700000000, 1700000000.5, 0]:
            with self.subTest(valid_ts=ts_val):
                with open(self.estate_mac_path, "w", encoding="utf-8") as fh:
                    json.dump({"brain": "ok", "ts": ts_val}, fh)
                with mock.patch.object(deck_server, "_scan_daemons", return_value=dict(all_up)):
                    mac = deck_server.estate()["mac"]
                self.assertIsInstance(mac, dict)
                self.assertEqual(mac["brain"], "ok")
                self.assertEqual(mac["ts"], ts_val)

        # Dict payloads with missing, string, bool, or non-finite ts -> ts coerced to None
        invalid_ts_payloads = [
            '{"brain": "ok"}',
            '{"brain": "ok", "ts": null}',
            '{"brain": "ok", "ts": "1700000000"}',
            '{"brain": "ok", "ts": true}',
            '{"brain": "ok", "ts": false}',
            '{"brain": "ok", "ts": NaN}',
            '{"brain": "ok", "ts": Infinity}',
            '{"brain": "ok", "ts": -Infinity}',
            '{"brain": "stale", "ts": {}}',
        ]
        for raw_payload in invalid_ts_payloads:
            with self.subTest(invalid_ts=raw_payload):
                with open(self.estate_mac_path, "w", encoding="utf-8") as fh:
                    fh.write(raw_payload)
                with mock.patch.object(deck_server, "_scan_daemons", return_value=dict(all_up)):
                    mac = deck_server.estate()["mac"]
                self.assertIsInstance(mac, dict)
                self.assertIsNone(mac["ts"])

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

    def test_parse_heartbeat_target_valid_blank_and_malformed(self):
        """DECK_HEARTBEAT_TARGET parser handles opt-in default, IPv4/host/IPv6, and warns on malformed inputs."""
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_HEARTBEAT_TARGET", None)
            with self.assertNoLogs(deck_server.LOGGER, level="WARNING"):
                self.assertIsNone(deck_server.parse_heartbeat_target())

        for blank in ("", "   ", "\t\n "):
            with self.assertNoLogs(deck_server.LOGGER, level="WARNING"):
                self.assertIsNone(deck_server.parse_heartbeat_target(blank))

        valid_cases = (
            ("192.168.0.103:18080", ("192.168.0.103", 18080)),
            (" example.com:443 ", ("example.com", 443)),
            ("localhost:1", ("localhost", 1)),
            ("localhost:65535", ("localhost", 65535)),
            ("[::1]:18080", ("::1", 18080)),
            ("[2001:db8::1]:443", ("2001:db8::1", 443)),
        )
        for raw, expected in valid_cases:
            with self.assertNoLogs(deck_server.LOGGER, level="WARNING"):
                self.assertEqual(deck_server.parse_heartbeat_target(raw), expected)

        with mock.patch.dict(os.environ, {"DECK_HEARTBEAT_TARGET": "[::1]:18080"}, clear=False):
            with self.assertNoLogs(deck_server.LOGGER, level="WARNING"):
                self.assertEqual(deck_server.parse_heartbeat_target(), ("::1", 18080))

        malformed_cases = (
            "192.168.0.103",
            "192.168.0.103:",
            ":18080",
            "[]:18080",
            "[::1]",
            "[::1]18080",
            "::1:18080",
            "192.168.0.103:0",
            "192.168.0.103:65536",
            "192.168.0.103:-1",
            "192.168.0.103:abc",
            "bad host:18080",
        )
        for raw in malformed_cases:
            with self.assertLogs(deck_server.LOGGER, level="WARNING") as cm:
                self.assertIsNone(deck_server.parse_heartbeat_target(raw), f"Expected None for {raw!r}")
            self.assertTrue(any("DECK_HEARTBEAT_TARGET" in msg for msg in cm.output))

    def test_heartbeat_loop_returns_early_when_unconfigured(self):
        """heartbeat_loop exits immediately with zero probes when target is None."""
        deck_server.HEARTBEAT_TARGET = None
        stop = threading.Event()
        with mock.patch.object(deck_server.socket, "create_connection") as m_conn:
            t = threading.Thread(
                target=deck_server.heartbeat_loop,
                kwargs={"interval": 0.02, "stop_event": stop, "target": None, "active_window": 0.2},
                daemon=True,
            )
            t.start()
            t.join(timeout=1.0)
            self.assertFalse(t.is_alive(), "heartbeat_loop did not return early when target is None")
            self.assertEqual(m_conn.call_count, 0)

    def test_heartbeat_loop_idle_gating_demand_wake_and_clean_stop(self):
        """heartbeat_loop does zero probes while idle, wakes on telemetry(), pauses after window, and stops cleanly."""
        stop = threading.Event()
        probed = threading.Event()
        calls = []

        class _DummySock:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        def fake_create_connection(addr, timeout=None):
            calls.append((addr, timeout))
            probed.set()
            return _DummySock()

        with mock.patch.object(deck_server.socket, "create_connection", side_effect=fake_create_connection):
            # 1. Clean non-blocking stop while idle waiting on _TELEMETRY_WAKE
            idle_stop = threading.Event()
            t_idle = threading.Thread(
                target=deck_server.heartbeat_loop,
                kwargs={"interval": 10.0, "stop_event": idle_stop, "target": ("127.0.0.1", 18080), "active_window": 0.2},
                daemon=True,
            )
            t_idle.start()
            time.sleep(0.08)
            self.assertEqual(len(calls), 0)
            t0 = time.monotonic()
            idle_stop.set()
            t_idle.join(timeout=1.0)
            self.assertFalse(t_idle.is_alive(), "heartbeat_loop blocked on _TELEMETRY_WAKE when stop_event was set")
            self.assertLess(time.monotonic() - t0, 0.5)
            self.assertEqual(len(calls), 0)

            # 2. Demand wake on telemetry() and pause after active_window
            t = threading.Thread(
                target=deck_server.heartbeat_loop,
                kwargs={"interval": 0.02, "stop_event": stop, "target": ("127.0.0.1", 18080), "active_window": 0.12},
                daemon=True,
            )
            t.start()
            try:
                time.sleep(0.08)
                self.assertEqual(len(calls), 0, "Idle heartbeat_loop probed before any telemetry() request")

                deck_server.telemetry()
                self.assertTrue(probed.wait(timeout=0.5), "heartbeat_loop did not wake on telemetry()")
                self.assertEqual(calls[0], (("127.0.0.1", 18080), deck_server.HEARTBEAT_TIMEOUT))

                time.sleep(0.06)
                self.assertGreaterEqual(len(calls), 2)

                # Let active_window expire and verify probes stop
                time.sleep(0.18)
                count_after_pause = len(calls)
                time.sleep(0.10)
                self.assertEqual(len(calls), count_after_pause, "heartbeat_loop kept probing after active_window expired")

                # Re-wake on next telemetry() call
                probed.clear()
                deck_server.telemetry()
                self.assertTrue(probed.wait(timeout=0.5), "heartbeat_loop did not re-wake on demand")
                self.assertGreater(len(calls), count_after_pause)
            finally:
                stop.set()
                t.join(timeout=1.0)
                self.assertFalse(t.is_alive())

    def test_heartbeat_loop_closes_sockets_on_success_and_failure(self):
        """heartbeat_loop closes sockets deterministically on both success and failure without leaking FDs."""
        # 1. Context-manager closure verification with mocked socket
        closed = []

        class _TrackedSock:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                closed.append(True)
                return False

        probed = threading.Event()

        def fake_conn(addr, timeout=None):
            probed.set()
            return _TrackedSock()

        stop = threading.Event()
        with mock.patch.object(deck_server.socket, "create_connection", side_effect=fake_conn):
            t = threading.Thread(
                target=deck_server.heartbeat_loop,
                kwargs={"interval": 0.02, "stop_event": stop, "target": ("127.0.0.1", 18080), "active_window": 1.0},
                daemon=True,
            )
            t.start()
            try:
                deck_server.telemetry()
                self.assertTrue(probed.wait(timeout=0.5))
                time.sleep(0.05)
            finally:
                stop.set()
                t.join(timeout=1.0)
                self.assertFalse(t.is_alive())
        self.assertGreaterEqual(len(closed), 1)
        snap_ok = deck_server.telemetry()
        self.assertTrue(snap_ok["hb_ok"])
        self.assertIsInstance(snap_ok["hb_ms"], float)

        # 2. Real loopback TCP server (success) then closed port (failure) with FD leak check
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(8)
        port = srv.getsockname()[1]

        stop_srv = threading.Event()

        def _accept_loop():
            srv.settimeout(0.05)
            while not stop_srv.is_set():
                try:
                    conn, _ = srv.accept()
                    conn.close()
                except socket.timeout:
                    continue
                except OSError:
                    break

        acc_thread = threading.Thread(target=_accept_loop, daemon=True)
        acc_thread.start()

        fd_before = len(os.listdir("/proc/self/fd"))
        stop_ok = threading.Event()
        try:
            t_ok = threading.Thread(
                target=deck_server.heartbeat_loop,
                kwargs={"interval": 0.02, "stop_event": stop_ok, "target": ("127.0.0.1", port), "active_window": 2.0},
                daemon=True,
            )
            t_ok.start()
            deck_server.telemetry()
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if deck_server.telemetry()["hb_ok"]:
                    break
                time.sleep(0.01)
            snap_live = deck_server.telemetry()
            self.assertTrue(snap_live["hb_ok"])
            self.assertIsInstance(snap_live["hb_ms"], float)
        finally:
            stop_ok.set()
            t_ok.join(timeout=1.0)
            stop_srv.set()
            srv.close()
            acc_thread.join(timeout=1.0)

        # Now probe the closed port repeatedly and verify hb_ok resets to False and FDs do not leak
        stop_fail = threading.Event()
        t_fail = threading.Thread(
            target=deck_server.heartbeat_loop,
            kwargs={"interval": 0.02, "stop_event": stop_fail, "target": ("127.0.0.1", port), "active_window": 2.0},
            daemon=True,
        )
        t_fail.start()
        try:
            deck_server.telemetry()
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                if not deck_server.telemetry()["hb_ok"]:
                    break
                time.sleep(0.01)
            time.sleep(0.08)
            snap_fail = deck_server.telemetry()
            self.assertFalse(snap_fail["hb_ok"])
            self.assertIsNone(snap_fail["hb_ms"])
        finally:
            stop_fail.set()
            t_fail.join(timeout=1.0)
            self.assertFalse(t_fail.is_alive())

        fd_after = len(os.listdir("/proc/self/fd"))
        self.assertLessEqual(fd_after, fd_before, f"Socket FD leak detected: before={fd_before}, after={fd_after}")

    def test_api_telemetry_preserves_hb_keys_when_unconfigured(self):
        """/api/telemetry keeps hb_ok=False and hb_ms=None when heartbeat target is unconfigured."""
        deck_server.HEARTBEAT_TARGET = None
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = httpd.server_address[1]
        http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        http_thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/telemetry",
                headers={"Authorization": f"Bearer {self.token}"},
            )
            with urllib.request.urlopen(req, timeout=2) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            self.assertIn("hb_ok", body)
            self.assertIn("hb_ms", body)
            self.assertFalse(body["hb_ok"])
            self.assertIsNone(body["hb_ms"])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_rd_returns_default_on_empty_whitespace_or_missing(self):
        """rd() returns default for empty, whitespace-only, or missing files."""
        empty_path = os.path.join(self.tmpdir, "empty")
        ws_path = os.path.join(self.tmpdir, "whitespace")
        val_path = os.path.join(self.tmpdir, "value")
        missing_path = os.path.join(self.tmpdir, "does_not_exist")
        with open(empty_path, "w", encoding="utf-8") as f:
            f.write("")
        with open(ws_path, "w", encoding="utf-8") as f:
            f.write("  \n\t \n")
        with open(val_path, "w", encoding="utf-8") as f:
            f.write(" 1401600 \n")

        self.assertEqual(deck_server.rd(empty_path, 0), 0)
        self.assertIsNone(deck_server.rd(empty_path))
        self.assertEqual(deck_server.rd(ws_path, "fallback"), "fallback")
        self.assertEqual(deck_server.rd(missing_path, 255), 255)
        self.assertEqual(deck_server.rd(val_path, 0), "1401600")

    def test_collect_telemetry_cpu_hotplug_offline_and_online_and_clamping(self):
        """collect_telemetry_once pairs CPU cores by name across hotplug transitions and clamps load."""
        # Previous snapshot with cpu0..cpu3 online; cpu2 and cpu3 have very different baselines
        # so positional zip would shift cpu3 against cpu2 and produce an inflated load (>100%).
        prev_cores = [
            ("cpu", 10000, 20000),
            ("cpu0", 1000, 2000),
            ("cpu1", 2000, 4000),
            ("cpu2", 5000, 6000),
            ("cpu3", 1000, 2000),
        ]
        # Tick 1: cpu2 hotplugged offline; cpu0=25% load, cpu1=50% load, cpu3=10% load.
        cur_offline = [
            ("cpu", 10200, 20300),
            ("cpu0", 1075, 2100),  # dt=100, di=75 -> 25.0%
            ("cpu1", 2050, 4100),  # dt=100, di=50 -> 50.0%
            ("cpu3", 1090, 2100),  # dt=100, di=90 -> 10.0%
        ]
        # Tick 2: cpu2 comes back online (no prior sample -> 0.0%); cpu0 has di < 0 (clamps to 100.0%);
        # cpu1 has di > dt (clamps to 0.0%); cpu3 has dt == 0 (0.0%).
        cur_online = [
            ("cpu", 10400, 20600),
            ("cpu0", 1060, 2200),  # dt=100, di=-15 -> raw 115% -> clamped 100.0%
            ("cpu1", 2200, 4200),  # dt=100, di=150 -> raw -50% -> clamped 0.0%
            ("cpu2", 5100, 6200),  # newly online -> 0.0%
            ("cpu3", 1090, 2100),  # dt=0 -> 0.0%
        ]

        def fake_rd(path, default=None):
            if path.endswith("scaling_cur_freq"):
                return "1401600"
            return default

        with (
            mock.patch.dict(deck_server.PREV, {"cores": list(prev_cores)}),
            mock.patch.object(deck_server, "cpu_snapshot", side_effect=[cur_offline, cur_online]),
            mock.patch.object(deck_server, "rd", side_effect=fake_rd),
            mock.patch.object(deck_server, "zram_stats", return_value=None),
            mock.patch.object(deck_server, "thermal_zones", return_value=[{"zone": "tsens0", "c": 41.2}]),
            mock.patch.object(deck_server, "battery", return_value={"capacity": "82"}),
            mock.patch.object(deck_server, "_collect_wifi_with_cached_fallback", return_value={}),
            mock.patch.object(deck_server, "_collect_cached_ips", return_value=[]),
            mock.patch.object(deck_server, "_scan_proc_telemetry", return_value=(4, True)),
        ):
            snap1 = deck_server.collect_telemetry_once()
            self.assertEqual(
                snap1["cpu"],
                [
                    {"core": 0, "load": 25.0, "mhz": 1401},
                    {"core": 1, "load": 50.0, "mhz": 1401},
                    {"core": 3, "load": 10.0, "mhz": 1401},
                ],
            )
            snap2 = deck_server.collect_telemetry_once()
            self.assertEqual(
                snap2["cpu"],
                [
                    {"core": 0, "load": 100.0, "mhz": 1401},
                    {"core": 1, "load": 0.0, "mhz": 1401},
                    {"core": 2, "load": 0.0, "mhz": 1401},
                    {"core": 3, "load": 0.0, "mhz": 1401},
                ],
            )

    def test_collect_telemetry_empty_and_non_numeric_scaling_cur_freq(self):
        """Empty or non-numeric scaling_cur_freq falls back to 0 MHz and still updates thermal/battery/snapshot."""
        prev_cores = [("cpu", 100, 200), ("cpu0", 100, 200), ("cpu1", 100, 200)]
        cur_cores = [("cpu", 150, 300), ("cpu0", 150, 300), ("cpu1", 125, 300)]

        def fake_rd(path, default=None):
            if "cpu0/cpufreq/scaling_cur_freq" in path:
                return ""
            if "cpu1/cpufreq/scaling_cur_freq" in path:
                return "not-a-number"
            return default

        with (
            mock.patch.dict(deck_server.PREV, {"cores": list(prev_cores)}),
            mock.patch.object(deck_server, "cpu_snapshot", return_value=cur_cores),
            mock.patch.object(deck_server, "rd", side_effect=fake_rd),
            mock.patch.object(deck_server, "zram_stats", return_value=None),
            mock.patch.object(deck_server, "thermal_zones", return_value=[{"zone": "tsens0", "c": 38.5}]) as m_therm,
            mock.patch.object(deck_server, "battery", return_value={"capacity": "75"}) as m_batt,
            mock.patch.object(deck_server, "_collect_wifi_with_cached_fallback", return_value={}),
            mock.patch.object(deck_server, "_collect_cached_ips", return_value=[]),
            mock.patch.object(deck_server, "_scan_proc_telemetry", return_value=(4, False)),
        ):
            snap = deck_server.collect_telemetry_once()
            self.assertEqual(
                snap["cpu"],
                [
                    {"core": 0, "load": 50.0, "mhz": 0},
                    {"core": 1, "load": 75.0, "mhz": 0},
                ],
            )
            self.assertEqual(m_therm.call_count, 1)
            self.assertEqual(m_batt.call_count, 1)
            self.assertEqual(snap["thermal"], [{"zone": "tsens0", "c": 38.5}])
            self.assertEqual(snap["battery"], {"capacity": "75"})
            self.assertIs(deck_server._TELEMETRY_SNAPSHOT, snap)

    def test_zram_stats_handles_malformed_and_valid_mm_stat(self):
        """zram_stats() returns None on empty, short, or non-numeric mm_stat and parses valid rows."""
        zram_dir = os.path.join(self.tmpdir, "zram0")
        os.makedirs(zram_dir, exist_ok=True)
        mm_file = os.path.join(zram_dir, "mm_stat")

        with mock.patch.object(deck_server, "Z", zram_dir):
            # Missing file
            self.assertIsNone(deck_server.zram_stats())

            # Empty file
            with open(mm_file, "w", encoding="utf-8") as f:
                f.write("\n")
            self.assertIsNone(deck_server.zram_stats())

            # Short file (< 5 tokens)
            with open(mm_file, "w", encoding="utf-8") as f:
                f.write("1048576 524288 0\n")
            self.assertIsNone(deck_server.zram_stats())

            # Non-numeric tokens
            with open(mm_file, "w", encoding="utf-8") as f:
                f.write("1048576 bad 0 2097152 4194304\n")
            self.assertIsNone(deck_server.zram_stats())

            # Valid 5+ tokens
            with open(mm_file, "w", encoding="utf-8") as f:
                f.write(f"{10 << 20} {5 << 20} 0 {6 << 20} {8 << 20} 0 0\n")
            self.assertEqual(
                deck_server.zram_stats(),
                {"orig_mb": 10, "compr_mb": 5, "same_pages": 0, "used_mb": 6, "ratio": 2.0},
            )

    def test_collect_telemetry_isolates_subsystem_faults(self):
        """A failing subsystem reader does not block thermal_zones, battery, or _TELEMETRY_SNAPSHOT."""
        with (
            mock.patch.object(deck_server, "cpu_snapshot", side_effect=OSError("proc stat busy")),
            mock.patch.object(deck_server, "zram_stats", side_effect=ValueError("bad zram")),
            mock.patch.object(deck_server, "thermal_zones", return_value=[{"zone": "tsens1", "c": 42.0}]) as m_therm,
            mock.patch.object(deck_server, "battery", return_value={"capacity": "91", "status": "Charging"}) as m_batt,
            mock.patch.object(deck_server, "_collect_wifi_with_cached_fallback", side_effect=RuntimeError("wifi error")),
            mock.patch.object(deck_server, "_collect_cached_ips", return_value=["10.0.0.2"]),
            mock.patch.object(deck_server, "_scan_proc_telemetry", return_value=(4, True)),
            mock.patch.object(deck_server.LOGGER, "warning") as m_warn,
        ):
            snap = deck_server.collect_telemetry_once()
            self.assertEqual(snap["cpu"], [])
            self.assertIsNone(snap["zram"])
            self.assertEqual(snap["wifi"], {})
            self.assertEqual(snap["thermal"], [{"zone": "tsens1", "c": 42.0}])
            self.assertEqual(snap["battery"], {"capacity": "91", "status": "Charging"})
            self.assertEqual(snap["ips"], ["10.0.0.2"])
            self.assertTrue(snap["sshd"])
            self.assertEqual(m_therm.call_count, 1)
            self.assertEqual(m_batt.call_count, 1)
            self.assertIs(deck_server._TELEMETRY_SNAPSHOT, snap)
            self.assertGreaterEqual(m_warn.call_count, 3)

    def test_telemetry_loop_logs_unexpected_exceptions(self):
        """telemetry_loop logs unexpected exceptions from collect_telemetry_once instead of swallowing them."""
        stop = threading.Event()
        called = threading.Event()

        def failing_collect():
            called.set()
            raise RuntimeError("unexpected collector failure")

        with (
            mock.patch.object(deck_server, "collect_telemetry_once", side_effect=failing_collect),
            mock.patch.object(deck_server.LOGGER, "exception") as m_exc,
        ):
            t = threading.Thread(
                target=deck_server.telemetry_loop,
                kwargs={"interval": 0.02, "stop_event": stop, "active_window": 1.0},
                daemon=True,
            )
            t.start()
            try:
                deck_server.telemetry()
                self.assertTrue(called.wait(timeout=0.5), "telemetry_loop did not invoke collect_telemetry_once")
                deadline = time.monotonic() + 0.5
                while m_exc.call_count == 0 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertGreaterEqual(m_exc.call_count, 1)
            finally:
                stop.set()
                t.join(timeout=1.0)
                self.assertFalse(t.is_alive())

    def test_concurrent_telemetry_and_heartbeat_loops_independent_wakeups(self):
        """telemetry_loop and heartbeat_loop use independent wake events and never lose wakeups across idle/active cycles."""
        self.assertIsNot(deck_server._TELEMETRY_WAKE, deck_server._HEARTBEAT_WAKE)

        stop = threading.Event()
        tel_woke = threading.Event()
        hb_woke = threading.Event()
        tel_calls = []
        hb_calls = []

        class _DummySock:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        def fake_collect():
            tel_calls.append(time.monotonic())
            tel_woke.set()
            return deck_server._empty_telemetry_snapshot()

        def fake_connect(addr, timeout=None):
            hb_calls.append(time.monotonic())
            hb_woke.set()
            return _DummySock()

        with (
            mock.patch.object(deck_server, "collect_telemetry_once", side_effect=fake_collect),
            mock.patch.object(deck_server.socket, "create_connection", side_effect=fake_connect),
        ):
            t_tel = threading.Thread(
                target=deck_server.telemetry_loop,
                kwargs={"interval": 0.02, "stop_event": stop, "active_window": 0.08},
                daemon=True,
            )
            t_hb = threading.Thread(
                target=deck_server.heartbeat_loop,
                kwargs={"interval": 0.02, "stop_event": stop, "target": ("127.0.0.1", 18080), "active_window": 0.08},
                daemon=True,
            )
            t_tel.start()
            t_hb.start()
            try:
                # Both start idle with zero work
                time.sleep(0.06)
                self.assertEqual(len(tel_calls), 0)
                self.assertEqual(len(hb_calls), 0)

                # Exercise multiple idle -> active -> idle transitions concurrently
                for cycle in range(4):
                    tel_woke.clear()
                    hb_woke.clear()
                    deck_server.telemetry()
                    self.assertTrue(
                        tel_woke.wait(timeout=0.5),
                        f"telemetry_loop lost wakeup on cycle {cycle}",
                    )
                    self.assertTrue(
                        hb_woke.wait(timeout=0.5),
                        f"heartbeat_loop lost wakeup on cycle {cycle}",
                    )
                    # Wait past active_window so both return to idle
                    time.sleep(0.13)
                    tel_paused = len(tel_calls)
                    hb_paused = len(hb_calls)
                    time.sleep(0.06)
                    self.assertEqual(len(tel_calls), tel_paused, f"telemetry_loop did not pause on cycle {cycle}")
                    self.assertEqual(len(hb_calls), hb_paused, f"heartbeat_loop did not pause on cycle {cycle}")
            finally:
                stop.set()
                t_tel.join(timeout=1.0)
                t_hb.join(timeout=1.0)
                self.assertFalse(t_tel.is_alive())
                self.assertFalse(t_hb.is_alive())

        # Direct check: telemetry() sets both events independently so clearing one never clears the other
        deck_server._TELEMETRY_WAKE.clear()
        deck_server._HEARTBEAT_WAKE.clear()
        deck_server.telemetry()
        self.assertTrue(deck_server._TELEMETRY_WAKE.is_set())
        self.assertTrue(deck_server._HEARTBEAT_WAKE.is_set())
        deck_server._TELEMETRY_WAKE.clear()
        self.assertTrue(deck_server._HEARTBEAT_WAKE.is_set())
        deck_server._TELEMETRY_WAKE.set()
        deck_server._HEARTBEAT_WAKE.clear()
        self.assertTrue(deck_server._TELEMETRY_WAKE.is_set())

    def test_collect_telemetry_once_caches_subprocs_and_scans_proc_once(self):
        """collect_telemetry_once() caches ip and dumpsys fallback with monotonic TTL, prefers live /proc/net/wireless, and scans /proc once per cycle."""
        deck_server.TELEMETRY_SUBPROC_TTL = 20.0
        clock = [1000.0]
        ip_calls = []
        dumpsys_calls = []
        proc_listdir_calls = []
        wireless_state = {"content": None}
        subproc_mode = {"ok": True, "ip": "10.1.2.3", "rssi": -58}

        def fake_monotonic():
            return clock[0]

        def fake_run(cmd, *args, **kwargs):
            if cmd and cmd[0] == "ip":
                ip_calls.append(clock[0])
                if not subproc_mode["ok"]:
                    raise FileNotFoundError("ip")
                return subprocess.CompletedProcess(cmd, 0, stdout=f"inet {subproc_mode['ip']}/24\n", stderr="")
            if cmd and cmd[0] == "/system/bin/dumpsys":
                dumpsys_calls.append(clock[0])
                if not subproc_mode["ok"]:
                    raise FileNotFoundError("dumpsys")
                return subprocess.CompletedProcess(cmd, 0, stdout=f"rssi[{subproc_mode['rssi']}]\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        orig_listdir = os.listdir

        def fake_listdir(path):
            if path == "/proc":
                proc_listdir_calls.append(clock[0])
                return ["1", "2", "3", "4", "self", "meminfo"]
            return orig_listdir(path)

        orig_open = open
        wireless_file = os.path.join(self.tmpdir, "wireless")
        cmdline_1 = os.path.join(self.tmpdir, "cmdline_1")
        cmdline_4 = os.path.join(self.tmpdir, "cmdline_4")
        with open(cmdline_1, "wb") as fh:
            fh.write(b"/sbin/init\x00")
        with open(cmdline_4, "wb") as fh:
            fh.write(b"/usr/sbin/sshd\x00-D\x00")

        def fake_open(path, *args, **kwargs):
            if path == "/proc/net/wireless":
                if wireless_state["content"] is None:
                    raise FileNotFoundError(path)
                with orig_open(wireless_file, "w", encoding="utf-8") as fh:
                    fh.write(wireless_state["content"])
                return orig_open(wireless_file, *args, **kwargs)
            if path == "/proc/1/cmdline":
                return orig_open(cmdline_1, *args, **kwargs)
            if path == "/proc/2/cmdline":
                raise FileNotFoundError(path)
            if path == "/proc/3/cmdline":
                raise ProcessLookupError(path)
            if path == "/proc/4/cmdline":
                return orig_open(cmdline_4, *args, **kwargs)
            return orig_open(path, *args, **kwargs)

        with (
            mock.patch.object(deck_server.time, "monotonic", side_effect=fake_monotonic),
            mock.patch.object(deck_server.subprocess, "run", side_effect=fake_run),
            mock.patch.object(deck_server.os, "listdir", side_effect=fake_listdir),
            mock.patch("builtins.open", side_effect=fake_open),
        ):
            # 5 cycles within TTL (every 2s): 1 ip fork, 1 dumpsys fork, 5 /proc scans (1 per cycle)
            snaps = []
            for i in range(5):
                clock[0] = 1000.0 + i * 2.0
                snaps.append(deck_server.collect_telemetry_once())

            self.assertEqual(len(ip_calls), 1)
            self.assertEqual(len(dumpsys_calls), 1)
            self.assertEqual(len(proc_listdir_calls), 5)
            for s in snaps:
                self.assertEqual(s["ips"], ["10.1.2.3"])
                self.assertEqual(s["wifi"], {"link": None, "rssi": -58})
                self.assertEqual(s["nproc"], 4)
                self.assertTrue(s["sshd"])

            # Live /proc/net/wireless immediately takes precedence over cached dumpsys fallback
            wireless_state["content"] = (
                "Inter-| sta-|   Quality\n"
                " face | tus | link level noise\n"
                " wlan0: 0000 62. -49. -95.\n"
            )
            clock[0] = 1010.0
            live_snap = deck_server.collect_telemetry_once()
            self.assertEqual(live_snap["wifi"], {"link": 62.0, "rssi": -49.0, "noise": -95.0})
            self.assertEqual(len(dumpsys_calls), 1)
            self.assertEqual(len(ip_calls), 1)
            self.assertEqual(len(proc_listdir_calls), 6)

            # Live /proc/net/wireless stays uncached on the next cycle
            wireless_state["content"] = (
                "Inter-| sta-|   Quality\n"
                " face | tus | link level noise\n"
                " wlan0: 0000 65. -44. -96.\n"
            )
            clock[0] = 1012.0
            live_snap2 = deck_server.collect_telemetry_once()
            self.assertEqual(live_snap2["wifi"], {"link": 65.0, "rssi": -44.0, "noise": -96.0})
            self.assertEqual(len(dumpsys_calls), 1)
            self.assertEqual(len(proc_listdir_calls), 7)

            # Advance past TTL with /proc/net/wireless absent again -> refreshes both ip and dumpsys
            wireless_state["content"] = None
            subproc_mode["ip"] = "10.9.8.7"
            subproc_mode["rssi"] = -63
            clock[0] = 1025.0
            refreshed = deck_server.collect_telemetry_once()
            self.assertEqual(len(ip_calls), 2)
            self.assertEqual(len(dumpsys_calls), 2)
            self.assertEqual(refreshed["ips"], ["10.9.8.7"])
            self.assertEqual(refreshed["wifi"], {"link": None, "rssi": -63})

            # Advance past TTL with probe failures -> ZERO-MOCK empty defaults ([], {})
            subproc_mode["ok"] = False
            clock[0] = 1050.0
            failed = deck_server.collect_telemetry_once()
            self.assertEqual(len(ip_calls), 3)
            self.assertEqual(len(dumpsys_calls), 3)
            self.assertEqual(failed["ips"], [])
            self.assertEqual(failed["wifi"], {})

    def test_watchdog_only_alerts_count_estate_and_export_normalization(self):
        """Watchdog alerts alone drive alerts_count(), estate(), field_prov(), and normalized alerts_export()."""
        wd_alerts = [
            {
                "ts": "2027-01-01T01:00:00+0000",
                "sev": "HIGH",
                "rule": "EVIL_TWIN",
                "data": "ssid=Corp bssid=aa:bb:cc:dd:ee:01",
                "_pushed": True,
                "_internal": "drop-me",
            },
            {
                "ts": "2027-01-01T01:01:00+0000",
                "sev": "INFO",
                "rule": "NEW_BSSID",
                "data": "aa:bb:cc:dd:ee:02",
                "_pushed": False,
            },
            {
                "ts": "2027-01-01T01:02:00+0000",
                "sev": "HIGH",
                "rule": "IMSI_CATCHER",
                "data": "cell_id=999",
            },
        ]
        with open(self.watchdog_path, "w", encoding="utf-8") as f:
            json.dump({"ts": "2027-01-01T01:02:00+0000", "alerts": wd_alerts}, f)

        # alerts.jsonl missing -> count is 3
        self.assertEqual(deck_server.alerts_count(), 3)
        self.assertEqual(deck_server.estate()["alerts_n"], 3)
        self.assertEqual(deck_server.field_prov()["alerts_n"], 3)

        # alerts.jsonl empty -> count is still 3
        with open(self.alerts_path, "w", encoding="utf-8"):
            pass
        self.assertEqual(deck_server.alerts_count(), 3)
        self.assertEqual(deck_server.estate()["alerts_n"], 3)

        exp = deck_server.alerts_export()
        self.assertEqual(exp, _fresh_alerts_export(self.alerts_path, self.acks_path, self.watchdog_path))
        self.assertEqual(len(exp["alerts"]), 3)
        for rec in exp["alerts"]:
            self.assertEqual(rec["source"], "watchdog")
            self.assertEqual(rec["ack_id"], f"{rec['ts']}|{rec['rule']}")
            self.assertNotIn("_pushed", rec)
            self.assertNotIn("_internal", rec)

    def test_dual_source_alerts_count_and_export_merge(self):
        """alerts_count() sums alerts.jsonl and watchdog_state.json; alerts_export() merges both with acks."""
        with open(self.alerts_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": 1700000010.0, "type": "talk", "detail": "ptt release"}) + "\n")
            f.write(json.dumps({"ts": 1700000020.0, "type": "custom", "source": "custom_src"}) + "\n")
        with open(self.watchdog_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "ts": "2027-01-01T02:00:00+0000",
                    "alerts": [
                        {
                            "ts": "2027-01-01T02:00:00+0000",
                            "sev": "HIGH",
                            "rule": "NEW_CELL",
                            "data": "pci=42",
                            "_pushed": True,
                        },
                        {
                            "ts": "2027-01-01T02:00:30+0000",
                            "sev": "INFO",
                            "rule": "PAGING_SPIKE",
                            "data": "rate=12/s",
                            "_pushed": True,
                        },
                    ],
                },
                f,
            )
        with open(self.acks_path, "w", encoding="utf-8") as f:
            json.dump({"2027-01-01T02:00:00+0000|NEW_CELL": "ACK"}, f)

        self.assertEqual(deck_server.alerts_count(), 4)
        self.assertEqual(deck_server.estate()["alerts_n"], 4)
        self.assertEqual(deck_server.field_prov()["alerts_n"], 4)

        exp = deck_server.alerts_export()
        self.assertEqual(exp, _fresh_alerts_export(self.alerts_path, self.acks_path, self.watchdog_path))
        self.assertEqual(len(exp["alerts"]), 4)
        self.assertEqual(exp["alerts"][0]["source"], "talk_ptt")
        self.assertEqual(exp["alerts"][1]["source"], "custom_src")
        self.assertEqual(exp["alerts"][2]["source"], "watchdog")
        self.assertEqual(exp["alerts"][2]["ack_id"], "2027-01-01T02:00:00+0000|NEW_CELL")
        self.assertNotIn("_pushed", exp["alerts"][2])
        self.assertEqual(exp["acks"], {"2027-01-01T02:00:00+0000|NEW_CELL": "ACK"})

    def test_watchdog_state_update_invalidates_export_cache_and_reuses_cache_when_unchanged(self):
        """Updating watchdog_state.json invalidates _ALERTS_EXPORT_CACHE; unchanged file hits stat-sig cache."""
        with open(self.alerts_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": 100.0, "type": "talk"}) + "\n")
        with open(self.acks_path, "w", encoding="utf-8") as f:
            json.dump({"a": "ACK"}, f)
        with open(self.watchdog_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "alerts": [
                        {"ts": "2027-01-01T03:00:00+0000", "sev": "INFO", "rule": "NEW_BSSID", "data": "1"}
                    ]
                },
                f,
            )

        exp1 = deck_server.alerts_export()
        self.assertEqual(exp1, _fresh_alerts_export(self.alerts_path, self.acks_path, self.watchdog_path))

        # Repeated calls without modifying watchdog_state.json must not re-open the file
        real_open = open
        wd_opens = []

        def tracked_open(path, *args, **kwargs):
            if path == self.watchdog_path:
                wd_opens.append(path)
            return real_open(path, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=tracked_open):
            self.assertEqual(deck_server.alerts_count(), 2)
            exp1_cached = deck_server.alerts_export()
            self.assertEqual(exp1_cached["sha256"], exp1["sha256"])
        self.assertEqual(wd_opens, [], "Unchanged watchdog_state.json should be served from stat-sig cache")

        # Atomically replace watchdog_state.json without touching alerts.jsonl or acks.json
        tmp_wd = self.watchdog_path + ".tmp"
        with open(tmp_wd, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "alerts": [
                        {"ts": "2027-01-01T03:00:00+0000", "sev": "INFO", "rule": "NEW_BSSID", "data": "1"},
                        {"ts": "2027-01-01T03:01:00+0000", "sev": "HIGH", "rule": "EVIL_TWIN", "data": "2"},
                    ]
                },
                f,
            )
        os.replace(tmp_wd, self.watchdog_path)

        exp2 = deck_server.alerts_export()
        self.assertNotEqual(exp2["sha256"], exp1["sha256"])
        self.assertEqual(exp2, _fresh_alerts_export(self.alerts_path, self.acks_path, self.watchdog_path))
        self.assertEqual(deck_server.alerts_count(), 3)

        # Removing watchdog_state.json also invalidates cache and reverts to alerts.jsonl only
        os.unlink(self.watchdog_path)
        exp3 = deck_server.alerts_export()
        self.assertNotEqual(exp3["sha256"], exp2["sha256"])
        self.assertEqual(exp3, _fresh_alerts_export(self.alerts_path, self.acks_path, self.watchdog_path))
        self.assertEqual(deck_server.alerts_count(), 1)

    def test_missing_or_corrupted_watchdog_state_degrades_gracefully(self):
        """Missing or malformed watchdog_state.json yields 0 watchdog alerts without raising."""
        with open(self.alerts_path, "w", encoding="utf-8") as f:
            f.write(json.dumps({"ts": 10.0, "type": "talk"}) + "\n")

        # 1. Missing watchdog_state.json
        self.assertEqual(deck_server.alerts_count(), 1)
        self.assertEqual(deck_server.estate()["alerts_n"], 1)
        self.assertEqual(deck_server.field_prov()["alerts_n"], 1)
        self.assertEqual(len(deck_server.alerts_export()["alerts"]), 1)

        # 2. Malformed JSON, non-dict JSON, and non-list alerts field
        for payload in ("{not-valid-json", "[1, 2, 3]", '{"alerts": "not-a-list"}', '{"alerts": 42}'):
            tmp_wd = self.watchdog_path + ".tmp"
            with open(tmp_wd, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp_wd, self.watchdog_path)
            self.assertEqual(deck_server.alerts_count(), 1)
            self.assertEqual(deck_server.estate()["alerts_n"], 1)
            self.assertEqual(deck_server.field_prov()["alerts_n"], 1)
            exp = deck_server.alerts_export()
            self.assertEqual(len(exp["alerts"]), 1)
            self.assertEqual(exp, _fresh_alerts_export(self.alerts_path, self.acks_path, self.watchdog_path))

        # 3. Mixed valid dict and non-dict entries inside alerts list
        tmp_wd = self.watchdog_path + ".tmp"
        with open(tmp_wd, "w", encoding="utf-8") as f:
            json.dump({"alerts": ["bad", None, 123, {"ts": "2027-01-01T04:00:00+0000", "rule": "OK"}]}, f)
        os.replace(tmp_wd, self.watchdog_path)
        self.assertEqual(deck_server.alerts_count(), 2)
        exp_mixed = deck_server.alerts_export()
        self.assertEqual(len(exp_mixed["alerts"]), 2)
        self.assertEqual(exp_mixed["alerts"][1]["ack_id"], "2027-01-01T04:00:00+0000|OK")


if __name__ == "__main__":
    unittest.main()
