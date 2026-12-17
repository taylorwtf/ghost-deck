#!/usr/bin/env python3
"""Offline tests for RFC 4180 CSV exports, JSONL exports, batch exports, and USB ring hashing."""

import csv
import hashlib
import io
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import usb_pull  # noqa: E402


EXPECTED_TABLES = (
    "wifi",
    "cells",
    "events",
    "gnss",
    "sib1",
    "mib",
    "phy",
    "paging",
    "rssi_hist",
    "ring_manifest",
)


def _create_all_tables(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS wifi "
        "(bssid TEXT, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER, "
        "cipher TEXT, vendor TEXT, first REAL, last REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS cells (ts REAL, sim TEXT, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS events (ts REAL, src TEXT, kind TEXT, data TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS gnss "
        "(ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS sib1 (ts REAL, pci INTEGER, earfcn INTEGER, data TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS mib (ts REAL, json TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS phy (ts REAL, rssi INTEGER)")
    conn.execute("CREATE TABLE IF NOT EXISTS paging (ts REAL, n INTEGER, recs INTEGER)")
    conn.execute("CREATE TABLE IF NOT EXISTS rssi_hist (key TEXT, ts REAL, v REAL)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS ring_manifest "
        "(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)"
    )
    conn.commit()
    conn.close()


def _seed_sample_rows(db_path):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
        ("aa:bb:cc:dd:ee:ff", 'Cafe, "Free" WiFi', 6, 2437, -58, "WPA2", "Cisco", 1000.0, 1005.0),
    )
    conn.execute(
        "INSERT INTO cells VALUES(?,?,?)",
        (1700000001.5, "sim0", json.dumps([{"pci": 208, "earfcn": 2000}])),
    )
    conn.execute(
        "INSERT INTO events VALUES(?,?,?,?)",
        (1700000002.0, "lte", "cell_change", json.dumps({"msg": "a,b", "note": "line1\nline2"})),
    )
    conn.execute(
        "INSERT INTO gnss VALUES(?,?,?,?,?,?)",
        (1700000003.0, 37.7749, -122.4194, 15.2, 9, 34.5),
    )
    conn.execute(
        "INSERT INTO sib1 VALUES(?,?,?,?)",
        (1700000004.0, 208, 2000, json.dumps({"cell_id": 123456, "tac": 77, "mcc": "310", "mnc": "410"})),
    )
    conn.execute(
        "INSERT INTO mib VALUES(?,?)",
        (1700000005.0, json.dumps({"dl_bw": 100, "phich": "normal"})),
    )
    conn.execute("INSERT INTO phy VALUES(?,?)", (1700000006.0, -72))
    conn.execute("INSERT INTO paging VALUES(?,?,?)", (1700000007.0, 4, 12))
    conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("wifi:aa:bb", 1700000008.0, -61.5))
    conn.execute(
        "INSERT INTO ring_manifest VALUES(?,?,?,?)",
        ("existing.dlf", 128, "a" * 64, 1700000009.0),
    )
    conn.commit()
    conn.close()


class TestForensicsExports(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_forensics_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.export_dir = os.path.join(self.tmpdir, "export")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring_dir, exist_ok=True)

        _create_all_tables(self.db_path)
        _seed_sample_rows(self.db_path)

        self.token = "forensics-test-token-0123456789abcdef"
        self.token_file = os.path.join(self.tmpdir, "deck_token")
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_rfdb = deck_server.RFDB
        self._orig_export_dir = deck_server.EXPORT_DIR
        self._orig_ring_dir = deck_server.RING_DIR
        self._orig_usb_ring = deck_server.USB_RING
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE

        deck_server.RFDB = self.db_path
        deck_server.EXPORT_DIR = self.export_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.AUTH_TOKEN = self.token
        deck_server.DECK_TOKEN_FILE = self.token_file

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RFDB = self._orig_rfdb
        deck_server.EXPORT_DIR = self._orig_export_dir
        deck_server.RING_DIR = self._orig_ring_dir
        deck_server.USB_RING = self._orig_usb_ring
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.headers.get("Content-Type", ""), resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Content-Type", ""), exc.read().decode("utf-8")

    def test_csv_export_cells_json_roundtrip(self):
        raw_csv = deck_server.csv_export("cells")
        rows = list(csv.reader(io.StringIO(raw_csv)))
        self.assertEqual(rows[0], ["ts", "sim", "data"])
        self.assertEqual(len(rows), 2)
        parsed = json.loads(rows[1][2])
        self.assertEqual(parsed, [{"pci": 208, "earfcn": 2000}])

    def test_csv_export_events_quotes_commas_newlines_roundtrip(self):
        raw_csv = deck_server.csv_export("events")
        rows = list(csv.reader(io.StringIO(raw_csv)))
        self.assertEqual(rows[0], ["ts", "src", "kind", "data"])
        self.assertEqual(len(rows), 2)
        parsed = json.loads(rows[1][3])
        self.assertEqual(parsed, {"msg": "a,b", "note": "line1\nline2"})

    def test_export_helpers_reject_unlisted_tables(self):
        for bad in ("watch", "notes", "cells; DROP TABLE cells", "../etc/passwd"):
            with self.assertRaises(ValueError):
                deck_server.csv_export(bad)
            with self.assertRaises(ValueError):
                deck_server.jsonl_export(bad)

    def test_http_export_all_10_tables_csv_and_jsonl(self):
        self.assertEqual(tuple(deck_server.EXPORT_TABLES), EXPECTED_TABLES)
        for table in EXPECTED_TABLES:
            status, ctype, body = self._get(f"/api/export/{table}")
            self.assertEqual(status, 200, f"CSV export failed for {table}")
            self.assertTrue(ctype.startswith("text/csv"), f"Unexpected CSV content-type: {ctype}")
            rows = list(csv.reader(io.StringIO(body)))
            self.assertEqual(len(rows), 2, f"Expected header + 1 row for {table}")

            status_j, ctype_j, body_j = self._get(f"/api/export/{table}?format=jsonl")
            self.assertEqual(status_j, 200, f"JSONL export failed for {table}")
            self.assertEqual(ctype_j, "application/x-ndjson; charset=utf-8")
            lines = [ln for ln in body_j.splitlines() if ln.strip()]
            self.assertEqual(len(lines), 1, f"Expected 1 JSONL object for {table}")
            obj = json.loads(lines[0])
            self.assertIsInstance(obj, dict)
            self.assertEqual(list(obj.keys()), rows[0])

        # Verify embedded JSON in cells over HTTP CSV
        _, _, cells_csv = self._get("/api/export/cells")
        cells_rows = list(csv.reader(io.StringIO(cells_csv)))
        self.assertEqual(json.loads(cells_rows[1][2]), [{"pci": 208, "earfcn": 2000}])

        # Verify geojson remains supported
        status_g, ctype_g, body_g = self._get("/api/export/geojson")
        self.assertEqual(status_g, 200)
        self.assertEqual(ctype_g, "application/geo+json")
        geo = json.loads(body_g)
        self.assertEqual(geo["type"], "FeatureCollection")
        self.assertEqual(len(geo["features"]), 1)

        # Verify unlisted tables return 404 and unsupported format returns 400
        for bad in ("watch", "notes", "unknown_table", "cells/extra"):
            status_bad, _, _ = self._get(f"/api/export/{bad}")
            self.assertEqual(status_bad, 404, f"Expected 404 for {bad}")

        status_fmt, _, _ = self._get("/api/export/cells?format=xml")
        self.assertEqual(status_fmt, 400)

    def test_empty_tables_preserve_zero_mock_fidelity(self):
        empty_db = os.path.join(self.tmpdir, "empty_rf.db")
        _create_all_tables(empty_db)
        deck_server.RFDB = empty_db

        raw_csv = deck_server.csv_export("sib1")
        rows = list(csv.reader(io.StringIO(raw_csv)))
        self.assertEqual(rows, [["ts", "pci", "earfcn", "data"]])

        raw_jsonl = deck_server.jsonl_export("sib1")
        self.assertEqual(raw_jsonl, "")

        geo = json.loads(deck_server.geojson_export())
        self.assertEqual(geo["features"], [])

    def test_batch_export_twice_same_minute_and_full_sha256(self):
        # Two exports within the same minute (different seconds) produce distinct directories
        with mock.patch.object(deck_server.time, "strftime", side_effect=["20261217_083001", "20261217_083002"]):
            r1 = deck_server.do_action({"action": "export"}, auth_token=self.token)
            r2 = deck_server.do_action({"action": "export"}, auth_token=self.token)

        self.assertTrue(r1["ok"], r1)
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r1["tables"], 10)
        self.assertEqual(r2["tables"], 10)
        self.assertNotEqual(r1["dir"], r2["dir"])

        # Same-second repeat also succeeds without FileExistsError
        with mock.patch.object(deck_server.time, "strftime", return_value="20261217_083002"):
            r3 = deck_server.do_action({"action": "export"}, auth_token=self.token)
        self.assertTrue(r3["ok"], r3)

        for export_path in (r1["dir"], r2["dir"]):
            manifest_path = os.path.join(export_path, "manifest.json")
            with open(manifest_path, "r", encoding="utf-8") as fh:
                manifest = json.load(fh)
            self.assertEqual(set(manifest.keys()), set(EXPECTED_TABLES))
            for table in EXPECTED_TABLES:
                count, digest = manifest[table]
                self.assertEqual(count, 1)
                self.assertEqual(len(digest), 64)
                csv_path = os.path.join(export_path, f"{table}.csv")
                with open(csv_path, "rb") as cfh:
                    actual_sha = hashlib.sha256(cfh.read()).hexdigest()
                self.assertEqual(digest, actual_sha)

        # Verify /api/exports and /api/exportfile backward compatibility
        status, _, body = self._get("/api/exports")
        self.assertEqual(status, 200)
        exports_data = json.loads(body)
        dirs = [e["dir"] for e in exports_data["exports"]]
        self.assertIn("20261217_083001", dirs)
        self.assertIn("20261217_083002", dirs)

        status_f, ctype_f, body_f = self._get("/api/exportfile?dir=20261217_083001&table=cells")
        self.assertEqual(status_f, 200)
        self.assertEqual(ctype_f, "text/csv; charset=utf-8")
        cells_rows = list(csv.reader(io.StringIO(body_f)))
        self.assertEqual(json.loads(cells_rows[1][2]), [{"pci": 208, "earfcn": 2000}])


class TestUsbPullManifestHashing(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_usb_pull_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.out_dir = os.path.join(self.tmpdir, "usb_ring")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.state_file = os.path.join(self.tmpdir, "usb_pull_state.json")
        os.makedirs(self.ring_dir, exist_ok=True)
        _create_all_tables(self.db_path)

        self.files = {
            "capture_01.dlf": b"\x10\x00\x01\x02DLF_PAYLOAD_BYTES_1234",
            "capture_02.pcap": b"\xd4\xc3\xb2\xa1PCAP_PAYLOAD_BYTES_5678",
            "ignore_me.txt": b"not a capture",
        }
        files_map = self.files

        class _MockRingHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_GET(self):
                if self.path == "/":
                    links = "".join(f'<a href="{name}">{name}</a>' for name in files_map)
                    body = f"<html><body>{links}</body></html>".encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                name = self.path.lstrip("/")
                if name in files_map:
                    body = files_map[name]
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        self.mock_server = ThreadingHTTPServer(("127.0.0.1", 0), _MockRingHandler)
        port = self.mock_server.server_address[1]
        self.mock_thread = threading.Thread(target=self.mock_server.serve_forever, daemon=True)
        self.mock_thread.start()

        self._orig_usb_base = usb_pull.BASE
        self._orig_usb_out = usb_pull.OUT
        self._orig_usb_rfdb = usb_pull.RFDB
        self._orig_usb_state = usb_pull.STATE_FILE
        self._orig_ds_rfdb = deck_server.RFDB
        self._orig_ds_ring = deck_server.RING_DIR
        self._orig_ds_usb_ring = deck_server.USB_RING

        usb_pull.BASE = f"http://127.0.0.1:{port}/"
        usb_pull.OUT = self.out_dir
        usb_pull.RFDB = self.db_path
        usb_pull.STATE_FILE = self.state_file
        deck_server.RFDB = self.db_path
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.out_dir

    def tearDown(self):
        self.mock_server.shutdown()
        self.mock_server.server_close()
        usb_pull.BASE = self._orig_usb_base
        usb_pull.OUT = self._orig_usb_out
        usb_pull.RFDB = self._orig_usb_rfdb
        usb_pull.STATE_FILE = self._orig_usb_state
        deck_server.RFDB = self._orig_ds_rfdb
        deck_server.RING_DIR = self._orig_ds_ring
        deck_server.USB_RING = self._orig_ds_usb_ring
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_sync_hashes_dlf_and_pcap_and_passes_vault_verify(self):
        pulled = usb_pull.sync()
        self.assertEqual(pulled, 2)

        # Ignored non-capture file was not pulled
        self.assertFalse(os.path.exists(os.path.join(self.out_dir, "ignore_me.txt")))

        # Check ring_manifest entries in rf.db
        conn = sqlite3.connect(self.db_path)
        rows = {
            path: (size, sha, ts)
            for path, size, sha, ts in conn.execute("SELECT path, size, sha, ts FROM ring_manifest")
        }
        conn.close()

        self.assertEqual(set(rows.keys()), {"capture_01.dlf", "capture_02.pcap"})

        for name in ("capture_01.dlf", "capture_02.pcap"):
            expected_bytes = self.files[name]
            expected_sha = hashlib.sha256(expected_bytes).hexdigest()
            size, sha, ts = rows[name]
            self.assertEqual(size, len(expected_bytes))
            self.assertEqual(sha, expected_sha)
            self.assertEqual(len(sha), 64)
            self.assertGreater(ts, 0)

            res = deck_server.vault_verify(name, sha)
            self.assertTrue(res["ok"], res)
            self.assertEqual(res["sha"], expected_sha)

        # Verify /api/vault helper sees both entries
        vault_rows = deck_server.vault()
        self.assertEqual({r["name"] for r in vault_rows}, {"capture_01.dlf", "capture_02.pcap"})

        # Verify tampering causes vault_verify to return ok=False
        with open(os.path.join(self.out_dir, "capture_01.dlf"), "ab") as fh:
            fh.write(b"TAMPERED")
        tampered = deck_server.vault_verify("capture_01.dlf", rows["capture_01.dlf"][1])
        self.assertFalse(tampered["ok"])


if __name__ == "__main__":
    unittest.main()
