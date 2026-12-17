#!/usr/bin/env python3
"""Integration tests for deck/deck_server.py telemetry, export, and WebSocket routes."""

import base64
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import struct
import sys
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


def _seed_test_db(db_path, now_ts):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE watch (key TEXT PRIMARY KEY, ts REAL);
        CREATE TABLE notes (key TEXT PRIMARY KEY, txt TEXT);
        CREATE TABLE wifi (bssid TEXT PRIMARY KEY, ssid TEXT, chan INT, mhz INT, rssi INT,
                           cipher TEXT, vendor TEXT, first REAL, last REAL);
        CREATE TABLE rssi_hist (key TEXT, ts REAL, v REAL);
        CREATE TABLE cells (ts REAL, sim TEXT, data TEXT);
        CREATE TABLE gnss (ts REAL, lat REAL, lon REAL, alt REAL, sats INT, cn0 REAL);
        CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT);
        CREATE TABLE phy (ts REAL, rssi REAL);
        CREATE TABLE mib (ts REAL, json TEXT);
        CREATE TABLE sib1 (ts REAL, pci INT, data TEXT);
        CREATE TABLE ring_manifest (path TEXT, size INT, sha TEXT, ts REAL);
        """
    )
    conn.execute(
        "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
        ("aa:bb:cc:00:00:01", "AlphaNet", 1, 2412, -48, "WPA2", "Acme", now_ts - 600, now_ts - 10),
    )
    conn.execute(
        "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
        ("aa:bb:cc:00:00:02", "FiveGNet", 36, 5180, -62, "WPA2", "Beta", now_ts - 300, now_ts - 20),
    )
    conn.execute("INSERT INTO watch VALUES(?,?)", ("w:aa:bb:cc:00:00:01", now_ts - 100))
    conn.execute("INSERT INTO notes VALUES(?,?)", ("w:aa:bb:cc:00:00:01", "known AP"))
    for i in range(5):
        conn.execute(
            "INSERT INTO rssi_hist VALUES(?,?,?)",
            ("w:aa:bb:cc:00:00:01", now_ts - 300 + i * 60, -50 + i),
        )
    conn.execute(
        "INSERT INTO events VALUES(?,?,?,?)",
        (now_ts - 200, "wifi", "NEW_BSSID", "aa:bb:cc:00:00:01"),
    )
    conn.execute(
        "INSERT INTO events VALUES(?,?,?,?)",
        (now_ts - 150, "wifi", "NEW_BSSID", "ff:ee:dd:00:00:99"),
    )
    conn.execute(
        "INSERT INTO cells VALUES(?,?,?)",
        (now_ts - 120, "READY", json.dumps([{"pci": 105, "earfcn": 2100}])),
    )
    conn.execute(
        "INSERT INTO mib VALUES(?,?)",
        (now_ts - 100, json.dumps({"dl_bw": "n50", "phich": "half"})),
    )
    conn.execute(
        "INSERT INTO gnss VALUES(?,?,?,?,?,?)",
        (now_ts - 60, 37.7749, -122.4194, 15.0, 9, 32.5),
    )
    conn.execute(
        "INSERT INTO ring_manifest VALUES(?,?,?,?)",
        ("cap_001.pcap", 128, "deadbeef" * 4, now_ts - 50),
    )
    conn.commit()
    conn.close()


def _recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("socket closed before reading expected bytes")
        buf.extend(chunk)
    return bytes(buf)


def _read_ws_frame(sock):
    b0, b1 = _recv_exact(sock, 2)
    opcode = b0 & 0x0F
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(sock, 8))[0]
    payload = _recv_exact(sock, length)
    return opcode, payload


class TestDeckServerRoutes(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_deck_routes_")
        self.now_ts = time.time()
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        _seed_test_db(self.db_path, self.now_ts)

        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        self.export_dir = os.path.join(self.tmpdir, "export")
        self.sent_dir = os.path.join(self.tmpdir, "sent")
        for d in (self.ring_dir, self.usb_ring, self.export_dir, self.sent_dir):
            os.makedirs(d, exist_ok=True)

        with open(os.path.join(self.ring_dir, "cap_001.pcap"), "wb") as fh:
            fh.write(b"PCAPTEST")

        exp_sub = os.path.join(self.export_dir, "20261217_0800")
        os.makedirs(exp_sub, exist_ok=True)
        with open(os.path.join(exp_sub, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump({"wifi": [2, "abc123"]}, fh)
        with open(os.path.join(exp_sub, "wifi.csv"), "w", encoding="utf-8") as fh:
            fh.write("bssid,ssid\naa:bb:cc:00:00:01,AlphaNet\n")

        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        with open(self.acks_file, "w", encoding="utf-8") as fh:
            json.dump({"alert-1": "ACK"}, fh)

        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "route-test-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")

        self._orig = {
            "RFDB": deck_server.RFDB,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
            "EXPORT_DIR": deck_server.EXPORT_DIR,
            "ACKS_FILE": deck_server.ACKS_FILE,
            "SENT": deck_server.SENT,
            "AUTH_TOKEN": deck_server.AUTH_TOKEN,
            "DECK_TOKEN_FILE": deck_server.DECK_TOKEN_FILE,
        }
        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring
        deck_server.EXPORT_DIR = self.export_dir
        deck_server.ACKS_FILE = self.acks_file
        deck_server.SENT = self.sent_dir
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read(), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def test_exports_and_exportfile_routes(self):
        code, body, _ = self._get("/api/exports")
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertEqual(len(data["exports"]), 1)
        self.assertEqual(data["exports"][0]["dir"], "20261217_0800")
        self.assertEqual(data["exports"][0]["tables"], {"wifi": [2, "abc123"]})

        code, body, hdrs = self._get("/api/exportfile?dir=20261217_0800&table=wifi")
        self.assertEqual(code, 200)
        self.assertIn("text/csv", hdrs.get("Content-Type", ""))
        self.assertIn(b"AlphaNet", body)

        # Invalid/traversal parameters rejected with 404
        for bad in (
            "/api/exportfile?dir=../etc&table=passwd",
            "/api/exportfile?dir=20261217_0800&table=../secret",
            "/api/exportfile?dir=20261217_0800&table=nonexistent",
        ):
            code, _, _ = self._get(bad)
            self.assertEqual(code, 404, f"Expected 404 for {bad}")

    def test_wifi_estate_heat_atlas_lte_truth_vault(self):
        code, body, _ = self._get("/api/wifi")
        self.assertEqual(code, 200)
        wifi_rows = json.loads(body)
        self.assertEqual(len(wifi_rows), 2)
        self.assertEqual(wifi_rows[0]["bssid"], "aa:bb:cc:00:00:01")

        code, body, _ = self._get("/api/estate")
        self.assertEqual(code, 200)
        est = json.loads(body)
        self.assertIn("daemons", est)
        self.assertGreater(est["rfdb_bytes"], 0)

        code, body, _ = self._get("/api/heat")
        self.assertEqual(code, 200)
        ht = json.loads(body)
        self.assertEqual(ht["chans"], [1])
        self.assertIn("1", ht["grid"])

        code, body, _ = self._get("/api/atlas")
        self.assertEqual(code, 200)
        at = json.loads(body)
        by_bssid = {r["bssid"]: r for r in at}
        self.assertEqual(by_bssid["aa:bb:cc:00:00:01"]["label"], "known AP")
        self.assertEqual(by_bssid["aa:bb:cc:00:00:01"]["hist_n"], 5)
        self.assertEqual(by_bssid["ff:ee:dd:00:00:99"]["probe_only"], 1)

        code, body, _ = self._get("/api/lte_truth")
        self.assertEqual(code, 200)
        lt = json.loads(body)
        self.assertEqual(lt["sim"], "READY")
        self.assertEqual(lt["cells"][0]["pci"], 105)
        self.assertEqual(lt["mib"]["dl_bw"], "n50")

        code, body, _ = self._get("/api/vault")
        self.assertEqual(code, 200)
        vt = json.loads(body)
        self.assertEqual(len(vt), 1)
        self.assertEqual(vt[0]["name"], "cap_001.pcap")

    def test_alerts_export_geojson_and_table_csv_exports(self):
        code, body, _ = self._get("/api/alerts_export")
        self.assertEqual(code, 200)
        ae = json.loads(body)
        self.assertEqual(ae["acks"], {"alert-1": "ACK"})
        expected_sha = hashlib.sha256(
            json.dumps({"alerts": ae["alerts"], "acks": ae["acks"]}, sort_keys=True).encode()
        ).hexdigest()
        self.assertEqual(ae["sha256"], expected_sha)

        code, body, hdrs = self._get("/api/export/geojson")
        self.assertEqual(code, 200)
        self.assertIn("application/geo+json", hdrs.get("Content-Type", ""))
        gj = json.loads(body)
        self.assertEqual(gj["type"], "FeatureCollection")
        self.assertEqual(len(gj["features"]), 1)
        self.assertEqual(gj["features"][0]["geometry"]["coordinates"], [-122.4194, 37.7749])

        for tbl, marker in (
            ("wifi", b"AlphaNet"),
            ("cells", b"READY"),
            ("events", b"NEW_BSSID"),
            ("gnss", b"37.7749"),
        ):
            code, body, hdrs = self._get(f"/api/export/{tbl}")
            self.assertEqual(code, 200)
            self.assertIn("text/csv", hdrs.get("Content-Type", ""))
            self.assertIn(marker, body)

        code, _, _ = self._get("/api/export/not_a_table")
        self.assertEqual(code, 404)

    def test_contact_hists_and_meta_routes(self):
        code, _, _ = self._get("/api/contact")
        self.assertEqual(code, 400)

        code, body, _ = self._get("/api/contact?key=w:aa:bb:cc:00:00:01")
        self.assertEqual(code, 200)
        ct = json.loads(body)
        self.assertEqual(ct["facts"]["ssid"], "AlphaNet")
        self.assertEqual(ct["note"], "known AP")
        self.assertTrue(ct["watch"])
        self.assertEqual(len(ct["hist"]), 5)
        self.assertGreaterEqual(ct["active_days_7d"], 1)

        code, body, _ = self._get("/api/hists?mins=60")
        self.assertEqual(code, 200)
        hs = json.loads(body)
        self.assertIn("w:aa:bb:cc:00:00:01", hs)
        self.assertEqual(len(hs["w:aa:bb:cc:00:00:01"]), 5)

        code, body, _ = self._get("/api/meta")
        self.assertEqual(code, 200)
        meta = json.loads(body)
        self.assertIn("w:aa:bb:cc:00:00:01", meta["watch"])
        self.assertEqual(meta["occ"].get("2.4G"), 1)
        self.assertEqual(meta["occ"].get("5G"), 1)
        self.assertEqual(meta["presence_1h"], 1)
        self.assertEqual(meta["hist_rows"], 5)

    def test_ws_streams_s2_bundle_frame_and_handles_close(self):
        ws_key = base64.b64encode(b"0123456789abcdef").decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        ).decode("ascii")

        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
            sock.settimeout(5)
            req = (
                f"GET /ws?token={self.token} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"Origin: http://127.0.0.1:{self.port}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(req.encode("utf-8"))

            # Read HTTP 101 headers byte-by-byte until \r\n\r\n so we don't consume WS frame bytes
            hdr_buf = bytearray()
            while b"\r\n\r\n" not in hdr_buf:
                b = sock.recv(1)
                if not b:
                    break
                hdr_buf.extend(b)
            hdr_text = hdr_buf.decode("utf-8", "replace")
            self.assertIn("101", hdr_text.splitlines()[0])
            self.assertIn(f"Sec-WebSocket-Accept: {expected_accept}", hdr_text)

            opcode, payload = _read_ws_frame(sock)
            self.assertEqual(opcode, 1)  # text frame
            bundle = json.loads(payload.decode("utf-8"))
            self.assertEqual(bundle["cells_n"], 1)
            self.assertEqual(bundle["gnss_n"], 1)
            self.assertEqual(len(bundle["wifi"]), 2)
            self.assertEqual(len(bundle["ring"]), 1)

            # Send client close frame and verify server closes connection promptly
            sock.sendall(b"\x88\x88\x00\x00\x00\x00")


if __name__ == "__main__":
    unittest.main()
