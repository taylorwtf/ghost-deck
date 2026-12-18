#!/usr/bin/env python3
"""Unit and integration tests for merged alerts_export, allowlisted log downloads, and streamed ring captures."""

import hashlib
import http.client
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _init_events_db(db_path):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
        conn.commit()
    finally:
        conn.close()


class TestAlertsLogsAndRing(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_export_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _init_events_db(self.db_path)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring_dir, exist_ok=True)

        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        self.alerts_file = os.path.join(self.tmpdir, "alerts.jsonl")
        self.actlog_file = os.path.join(self.tmpdir, "actlog.jsonl")
        self.log_streams = {
            "gnss": os.path.join(self.tmpdir, "gnss.jsonl"),
            "modem": os.path.join(self.tmpdir, "modem.jsonl"),
            "sensors": os.path.join(self.tmpdir, "sensors.jsonl"),
            "talk": os.path.join(self.tmpdir, "talk.jsonl"),
            "actlog": self.actlog_file,
            "alerts": self.alerts_file,
        }

        self.token = "test-alerts-logs-ring-token-0123456789abcdef"

        self._orig_rfdb = deck_server.RFDB
        self._orig_ring = deck_server.RING_DIR
        self._orig_usb_ring = deck_server.USB_RING
        self._orig_acks = deck_server.ACKS_FILE
        self._orig_alerts = deck_server.ALERTS_FILE
        self._orig_actlog = deck_server.ACTLOG_FILE
        self._orig_log_streams = deck_server.LOG_STREAMS
        self._orig_token = deck_server.AUTH_TOKEN

        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.ACKS_FILE = self.acks_file
        deck_server.ALERTS_FILE = self.alerts_file
        deck_server.ACTLOG_FILE = self.actlog_file
        deck_server.LOG_STREAMS = dict(self.log_streams)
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
        deck_server.RING_DIR = self._orig_ring
        deck_server.USB_RING = self._orig_usb_ring
        deck_server.ACKS_FILE = self._orig_acks
        deck_server.ALERTS_FILE = self._orig_alerts
        deck_server.ACTLOG_FILE = self._orig_actlog
        deck_server.LOG_STREAMS = self._orig_log_streams
        deck_server.AUTH_TOKEN = self._orig_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _auth_headers(self, extra=None):
        hdrs = {"Authorization": f"Bearer {self.token}"}
        if extra:
            hdrs.update(extra)
        return hdrs

    def _get(self, path, headers=None):
        req = urllib.request.Request(self.base_url + path, headers=dict(headers or {}), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            try:
                return e.code, e.read(), dict(e.headers)
            finally:
                e.close()

    def _raw_get(self, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", path, headers=dict(headers or {}))
            resp = conn.getresponse()
            body = resp.read()
            return resp.status, body, dict(resp.getheaders())
        finally:
            conn.close()

    def test_alerts_export_merges_voice_and_rf_watchdog_sorted_with_valid_sha256(self):
        with open(self.acks_file, "w", encoding="utf-8") as fh:
            json.dump({"alert-1": "ACK"}, fh)

        with open(self.alerts_file, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "ts": 1000.0,
                "type": "talk",
                "detail": "ptt release (touch) dur=1.2 wav=/data/local/talk/talk_1000.wav bytes=38400",
                "extra_field": "voice-raw",
            }) + "\n")
            fh.write(json.dumps({
                "ts": 1030.0,
                "type": "talk",
                "detail": "ptt release (fp) dur=0.8",
            }) + "\n")

        conn = sqlite3.connect(self.db_path)
        try:
            conn.executemany(
                "INSERT INTO events VALUES(?,?,?,?)",
                [
                    (1010.0, "watchdog", "NEW_CELL", "123:456"),
                    (1020.0, "watch", "WATCHLIST_SEEN", "w:aa:bb:cc:dd:ee:ff"),
                    (1005.0, "wifi", "NEW_BSSID", "11:22:33:44:55:66"),
                    (1015.0, "modem_log", "cell_gone", "ignored-non-watchdog"),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        code, body, _ = self._get("/api/alerts_export", headers=self._auth_headers())
        self.assertEqual(code, 200)
        payload = json.loads(body.decode("utf-8"))

        self.assertEqual(payload["acks"], {"alert-1": "ACK"})
        alerts = payload["alerts"]
        self.assertEqual(len(alerts), 5)

        # Chronological ordering
        timestamps = [a["ts"] for a in alerts]
        self.assertEqual(timestamps, [1000.0, 1005.0, 1010.0, 1020.0, 1030.0])

        # Normalized schema + raw fields preserved
        for a in alerts:
            self.assertIn("ts", a)
            self.assertIn("source", a)
            self.assertIn("type", a)
            self.assertIn("detail", a)

        self.assertEqual(alerts[0]["source"], "alerts.jsonl")
        self.assertEqual(alerts[0]["type"], "talk")
        self.assertEqual(alerts[0]["extra_field"], "voice-raw")

        self.assertEqual(alerts[1]["source"], "wifi")
        self.assertEqual(alerts[1]["type"], "NEW_BSSID")
        self.assertEqual(alerts[1]["detail"], "11:22:33:44:55:66")
        self.assertEqual(alerts[1]["src"], "wifi")
        self.assertEqual(alerts[1]["kind"], "NEW_BSSID")
        self.assertEqual(alerts[1]["data"], "11:22:33:44:55:66")

        self.assertEqual(alerts[2]["source"], "watchdog")
        self.assertEqual(alerts[2]["type"], "NEW_CELL")
        self.assertEqual(alerts[3]["source"], "watch")
        self.assertEqual(alerts[3]["type"], "WATCHLIST_SEEN")

        # Valid SHA-256 over payload without sha256
        expected_sha = hashlib.sha256(
            json.dumps({"alerts": payload["alerts"], "acks": payload["acks"]}, sort_keys=True).encode()
        ).hexdigest()
        self.assertEqual(payload["sha256"], expected_sha)

    def test_alerts_export_degrades_cleanly_when_either_source_missing(self):
        # Case 1: alerts.jsonl missing, rf.db present
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("INSERT INTO events VALUES(?,?,?,?)", (2000.0, "watchdog", "CELL_RECONFIG", '{"dl_bw":50}'))
            conn.commit()
        finally:
            conn.close()

        res = deck_server.alerts_export()
        self.assertEqual(len(res["alerts"]), 1)
        self.assertEqual(res["alerts"][0]["type"], "CELL_RECONFIG")

        # Case 2: rf.db missing, alerts.jsonl present
        os.unlink(self.db_path)
        with open(self.alerts_file, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": 2001.0, "type": "talk", "detail": "voice only"}) + "\n")

        res2 = deck_server.alerts_export()
        self.assertEqual(len(res2["alerts"]), 1)
        self.assertEqual(res2["alerts"][0]["type"], "talk")

    def test_allowlisted_log_downloads_and_range_and_empty_file(self):
        for stream, path in self.log_streams.items():
            line = json.dumps({"stream": stream, "ts": 1234.5, "ok": True}) + "\n"
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(line * 3)

        for stream, path in self.log_streams.items():
            with open(path, "rb") as fh:
                expected = fh.read()
            code, body, hdrs = self._get(f"/api/logs/{stream}.jsonl", headers=self._auth_headers())
            self.assertEqual(code, 200, f"Failed for stream {stream}")
            self.assertEqual(body, expected)
            self.assertEqual(hdrs.get("Content-Type"), "application/x-ndjson")
            self.assertEqual(hdrs.get("Cache-Control"), "no-store")
            self.assertIn("attachment", hdrs.get("Content-Disposition", ""))
            self.assertIn(f"{stream}.jsonl", hdrs.get("Content-Disposition", ""))

            # Range request returns 206
            code_r, body_r, hdrs_r = self._get(
                f"/api/logs/{stream}.jsonl",
                headers=self._auth_headers({"Range": "bytes=0-15"}),
            )
            self.assertEqual(code_r, 206)
            self.assertEqual(body_r, expected[:16])
            self.assertEqual(hdrs_r.get("Content-Range"), f"bytes 0-15/{len(expected)}")
            self.assertEqual(hdrs_r.get("Content-Type"), "application/x-ndjson")
            self.assertEqual(hdrs_r.get("Cache-Control"), "no-store")

        # Empty (0-byte) log file returns 200 with Content-Length: 0 and no Content-Range
        with open(self.log_streams["gnss"], "wb"):
            pass
        code_e, body_e, hdrs_e = self._get(
            "/api/logs/gnss.jsonl",
            headers=self._auth_headers({"Range": "bytes=0-10"}),
        )
        self.assertEqual(code_e, 200)
        self.assertEqual(body_e, b"")
        self.assertEqual(hdrs_e.get("Content-Length"), "0")
        self.assertIsNone(hdrs_e.get("Content-Range"))

    def test_log_downloads_reject_unknown_and_traversal_and_enforce_auth(self):
        # Unauthenticated requests must be rejected with 401
        for path in ("/api/logs/gnss.jsonl", "/api/alerts_export", "/ring/test.dlf"):
            code, _, _ = self._get(path)
            self.assertEqual(code, 401, f"Expected 401 for unauthenticated {path}")

        # Unknown streams and traversal must return 404
        for bad_path in (
            "/api/logs/unknown.jsonl",
            "/api/logs/../etc/passwd",
            "/api/logs/..%2Fetc%2Fpasswd",
            "/api/logs/gnss",
            "/api/logs/gnss.jsonl/extra",
        ):
            code, _, _ = self._raw_get(bad_path, headers=self._auth_headers())
            self.assertEqual(code, 404, f"Expected 404 for {bad_path}, got {code}")

        # Existing /api/logs tail endpoint still works
        code, body, _ = self._get("/api/logs", headers=self._auth_headers())
        self.assertEqual(code, 200)
        self.assertIn("lines", json.loads(body.decode("utf-8")))

    def test_ring_streams_multi_megabyte_file_with_range_and_usb_prefix_and_no_resource_warning(self):
        # 2 MiB capture in RING_DIR
        big_data = (b"DLF0123456789ABCDEF" * 6000)[: 2 * 1024 * 1024]
        big_path = os.path.join(self.ring_dir, "capture_big.dlf")
        with open(big_path, "wb") as fh:
            fh.write(big_data)

        # USB capture in USB_RING
        usb_data = b"USBPCAP" * 2048
        usb_path = os.path.join(self.usb_ring_dir, "capture_usb.pcap")
        with open(usb_path, "wb") as fh:
            fh.write(usb_data)

        # Full download of multi-megabyte capture
        code, body, hdrs = self._get("/ring/capture_big.dlf", headers=self._auth_headers())
        self.assertEqual(code, 200)
        self.assertEqual(len(body), len(big_data))
        self.assertEqual(hashlib.sha256(body).hexdigest(), hashlib.sha256(big_data).hexdigest())
        self.assertEqual(hdrs.get("Content-Type"), "application/octet-stream")
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertIn("attachment", hdrs.get("Content-Disposition", ""))

        # Range download: bytes=0-1023
        code_r, body_r, hdrs_r = self._get(
            "/ring/capture_big.dlf",
            headers=self._auth_headers({"Range": "bytes=0-1023"}),
        )
        self.assertEqual(code_r, 206)
        self.assertEqual(body_r, big_data[:1024])
        self.assertEqual(hdrs_r.get("Content-Range"), f"bytes 0-1023/{len(big_data)}")
        self.assertEqual(hdrs_r.get("Content-Length"), "1024")

        # USB prefix resolution
        code_u, body_u, hdrs_u = self._get("/ring/usb__capture_usb.pcap", headers=self._auth_headers())
        self.assertEqual(code_u, 200)
        self.assertEqual(body_u, usb_data)
        self.assertEqual(hdrs_u.get("Cache-Control"), "no-store")

        # Traversal on /ring/ returns 404
        code_t, _, _ = self._raw_get("/ring/../etc/passwd", headers=self._auth_headers())
        self.assertEqual(code_t, 404)

    def test_actlog_and_acks_close_file_handles(self):
        with open(self.actlog_file, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": 1.0, "action": "ping", "result": {"ok": True}}) + "\n")
        with open(self.acks_file, "w", encoding="utf-8") as fh:
            json.dump({"k": "ACK"}, fh)

        code, body, _ = self._get("/api/actlog", headers=self._auth_headers())
        self.assertEqual(code, 200)
        rows = json.loads(body.decode("utf-8"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["action"], "ping")

        code_a, body_a, _ = self._get("/api/acks", headers=self._auth_headers())
        self.assertEqual(code_a, 200)
        self.assertEqual(json.loads(body_a.decode("utf-8")), {"k": "ACK"})


if __name__ == "__main__":
    unittest.main()
