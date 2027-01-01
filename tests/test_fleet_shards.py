#!/usr/bin/env python3
"""Tests for per-node remote SQLite shards, registry.db, read-only ATTACH views, and shard pruning."""

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _create_unmodified_legacy_rfdb(db_path, now):
    """Create a stock single-node rf.db with ZERO node_id columns."""
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,
              cipher TEXT,vendor TEXT,first REAL,last REAL,PRIMARY KEY(bssid));
            CREATE TABLE events(ts REAL,src TEXT,kind TEXT,data TEXT);
            CREATE TABLE cells(ts REAL,sim TEXT,data TEXT);
            CREATE TABLE rssi_hist(key TEXT,ts REAL,v REAL);
            CREATE TABLE watch(key TEXT,ts REAL,PRIMARY KEY(key));
            CREATE TABLE notes(key TEXT,txt TEXT,PRIMARY KEY(key));
            CREATE TABLE gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL);
            CREATE TABLE sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT);
            CREATE TABLE ring_manifest(path TEXT PRIMARY KEY,size INTEGER,sha TEXT,ts REAL);
            CREATE TABLE phy(ts REAL,rssi INTEGER);
            CREATE TABLE mib(ts REAL,json TEXT);
            CREATE TABLE paging(ts REAL,n INTEGER,recs INTEGER);
            """
        )
        conn.execute(
            "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
            ("aa:bb:cc:dd:ee:01", "LocalDeckAP", 6, 2437, -64, "WPA2", "LocalVendor", now - 200, now - 20),
        )
        conn.execute(
            "INSERT INTO ring_manifest VALUES(?,?,?,?)",
            ("0001.dlf", 4096, "localsha1234", now - 15),
        )
        conn.execute(
            "INSERT INTO gnss VALUES(?,?,?,?,?,?)",
            (now - 10, 37.7749, -122.4194, 15.0, 9, 34.5),
        )
        conn.execute("INSERT INTO phy VALUES(?,?)", (now - 8, -86))
        conn.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:aa:bb:cc:dd:ee:01", now - 12, -64.0))
        conn.commit()
    finally:
        conn.close()


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class TestPerNodeFleetShards(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_shards_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.fleet_dir = os.path.join(self.tmpdir, "fleet")
        self.sent_dir = os.path.join(self.tmpdir, "sent")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.sent_dir, exist_ok=True)
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring_dir, exist_ok=True)

        self.token = "shard-test-token-0123456789abcdef"
        self.now = time.time()

        with open(os.path.join(self.sent_dir, "deck_state.json"), "w") as fh:
            json.dump({"wifi": "LIVE", "lte": "DIAG_SILENT", "lte_diag_bytes": 0}, fh)
        with open(os.path.join(self.usb_ring_dir, "0001.dlf"), "wb") as fh:
            fh.write(b"U" * 1024)

        _create_unmodified_legacy_rfdb(self.db_path, self.now)

        self._orig_rfdb = deck_server.RFDB
        self._orig_fleet_dir = deck_server.FLEET_DIR
        self._orig_sent = deck_server.SENT
        self._orig_ring = deck_server.RING_DIR
        self._orig_usb = deck_server.USB_RING
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_s2_ttl = deck_server.S2_CACHE_TTL

        deck_server.RFDB = self.db_path
        deck_server.FLEET_DIR = self.fleet_dir
        deck_server.SENT = self.sent_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.AUTH_TOKEN = self.token
        deck_server.invalidate_s2_cache()
        deck_server.invalidate_field_cache()
        deck_server.invalidate_graph_snapshot_cache()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        deck_server.RFDB = self._orig_rfdb
        deck_server.FLEET_DIR = self._orig_fleet_dir
        deck_server.SENT = self._orig_sent
        deck_server.RING_DIR = self._orig_ring
        deck_server.USB_RING = self._orig_usb
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.S2_CACHE_TTL = self._orig_s2_ttl
        deck_server.invalidate_s2_cache()
        deck_server.invalidate_field_cache()
        deck_server.invalidate_graph_snapshot_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _req(self, method, path, body=None, auth=True):
        url = f"http://127.0.0.1:{self.port}{path}"
        headers = {}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8") if not isinstance(body, bytes) else body
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode("utf-8")

    def test_remote_ingest_isolates_shard_without_touching_legacy_rfdb(self):
        rfdb_sha_before = _sha256_file(self.db_path)
        ingest_ts = self.now - 5

        with mock.patch.object(deck_server, "wr_db", side_effect=AssertionError("wr_db must not be called")):
            status, raw = self._req(
                "POST",
                "/api/fleet/ingest",
                body={
                    "node_id": "scout",
                    "role": "mobile",
                    "ts": ingest_ts,
                    "diag_state": "DIAG_SIB_LIVE",
                    "diag_bytes": 4096,
                    "meta": {"hw": "pi-zero-2w"},
                    "wifi": [
                        {
                            "bssid": "aa:bb:cc:dd:ee:01",
                            "ssid": "ScoutAP",
                            "mhz": 5180,
                            "rssi": -50,
                            "cipher": "WPA3",
                            "vendor": "ScoutVendor",
                            "first": ingest_ts,
                            "last": ingest_ts,
                        }
                    ],
                    "ring_manifest": [
                        {"path": "0001.dlf", "size": 9000, "sha": "scoutsha9999", "ts": ingest_ts}
                    ],
                    "gnss": [
                        {"ts": ingest_ts, "lat": 34.0522, "lon": -118.2437, "alt": 85.0, "sats": 10, "cn0": 37.0}
                    ],
                },
            )
        self.assertEqual(status, 200, raw)
        self.assertTrue(json.loads(raw)["ok"])

        # Local rf.db is byte-for-byte unmodified (zero migration, zero write lock)
        self.assertEqual(_sha256_file(self.db_path), rfdb_sha_before)

        # Remote shard and registry.db were created under fleet_dir
        shard_path = os.path.join(self.fleet_dir, "scout.db")
        reg_path = os.path.join(self.fleet_dir, "registry.db")
        self.assertTrue(os.path.isfile(shard_path))
        self.assertTrue(os.path.isfile(reg_path))

        # Local rf.db still holds LocalDeckAP and localsha1234 untouched
        lconn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(
                lconn.execute("SELECT ssid FROM wifi WHERE bssid='aa:bb:cc:dd:ee:01'").fetchone()[0],
                "LocalDeckAP",
            )
            self.assertEqual(
                lconn.execute("SELECT sha FROM ring_manifest WHERE path='0001.dlf'").fetchone()[0],
                "localsha1234",
            )
        finally:
            lconn.close()

        # GET /api/fleet reports per-node heartbeats, DIAG status, and shard_bytes
        status, fleet_raw = self._req("GET", "/api/fleet")
        self.assertEqual(status, 200)
        nodes = json.loads(fleet_raw)["nodes"]
        self.assertIn("scout", nodes)
        self.assertGreater(nodes["scout"]["shard_bytes"], 0)
        self.assertGreater(nodes["tb-x704v"]["shard_bytes"], 0)
        self.assertEqual(nodes["scout"]["diag_state"], "DIAG_SIB_LIVE")
        self.assertEqual(nodes["scout"]["diag_bytes"], 4096)
        self.assertIsNotNone(nodes["scout"]["heartbeat_age_s"])
        self.assertEqual(nodes["scout"]["counts"]["wifi"], 1)
        self.assertEqual(nodes["scout"]["counts"]["ring_manifest"], 1)
        self.assertEqual(nodes["scout"]["counts"]["gnss"], 1)

        # GET /api/wifi returns combined + filtered rows with node_id from legacy rf.db + scout.db
        status, wifi_all_raw = self._req("GET", "/api/wifi")
        self.assertEqual(status, 200)
        wifi_all = json.loads(wifi_all_raw)
        self.assertEqual(len(wifi_all), 1)
        self.assertEqual(wifi_all[0]["node_id"], "scout")
        self.assertEqual(wifi_all[0]["node_count"], 2)

        status, wifi_local_raw = self._req("GET", "/api/wifi?node_id=tb-x704v")
        self.assertEqual(status, 200)
        wifi_local = json.loads(wifi_local_raw)
        self.assertEqual(len(wifi_local), 1)
        self.assertEqual(wifi_local[0]["ssid"], "LocalDeckAP")
        self.assertEqual(wifi_local[0]["node_id"], "tb-x704v")

        status, wifi_scout_raw = self._req("GET", "/api/wifi?node_id=scout")
        self.assertEqual(status, 200)
        wifi_scout = json.loads(wifi_scout_raw)
        self.assertEqual(len(wifi_scout), 1)
        self.assertEqual(wifi_scout[0]["ssid"], "ScoutAP")
        self.assertEqual(wifi_scout[0]["node_id"], "scout")

        # GET /api/export/wifi returns combined rows with node_id and filters by ?node_id=
        status, csv_all = self._req("GET", "/api/export/wifi")
        self.assertEqual(status, 200)
        lines_all = csv_all.splitlines()
        self.assertIn("node_id", lines_all[0].split(","))
        self.assertEqual(len(lines_all), 3)
        self.assertTrue(any("LocalDeckAP" in ln and "tb-x704v" in ln for ln in lines_all[1:]))
        self.assertTrue(any("ScoutAP" in ln and "scout" in ln for ln in lines_all[1:]))

        status, csv_scout = self._req("GET", "/api/export/wifi?node_id=scout")
        self.assertEqual(status, 200)
        lines_scout = csv_scout.splitlines()
        self.assertEqual(len(lines_scout), 2)
        self.assertIn("ScoutAP", lines_scout[1])
        self.assertIn("scout", lines_scout[1])

        # GET /api/export/geojson returns combined features with node_id and filters by ?node_id=
        status, geo_all_raw = self._req("GET", "/api/export/geojson")
        self.assertEqual(status, 200)
        geo_all = json.loads(geo_all_raw)
        self.assertEqual({f["properties"]["node_id"] for f in geo_all["features"]}, {"tb-x704v", "scout"})

        status, geo_scout_raw = self._req("GET", "/api/export/geojson?node_id=scout")
        self.assertEqual(status, 200)
        geo_scout = json.loads(geo_scout_raw)
        self.assertEqual(len(geo_scout["features"]), 1)
        self.assertEqual(geo_scout["features"][0]["properties"]["node_id"], "scout")

    def test_strict_slug_validation_prevents_traversal_and_reserved_collisions(self):
        bad_ids = [
            "../escape",
            "../../etc/passwd",
            "scout/sub",
            "scout\\sub",
            "ScoutUpper",
            "scout.dot",
            "-leading-dash",
            "_leading_under",
            "registry",
            "rf",
            "main",
            "temp",
            "",
        ]
        for bad in bad_ids:
            status, raw = self._req("POST", "/api/fleet/ingest", body={"node_id": bad})
            self.assertEqual(status, 400, f"Expected 400 for {bad!r}, got {status}: {raw}")
            self.assertIn("invalid_node_id", raw)

        # Valid lowercase alphanumeric + hyphen + underscore succeeds
        status, raw = self._req("POST", "/api/fleet/ingest", body={"node_id": "scout_west-01"})
        self.assertEqual(status, 200, raw)
        self.assertTrue(os.path.isfile(os.path.join(self.fleet_dir, "scout_west-01.db")))

    def test_attach_limit_cap_and_targeted_node_query_beyond_cap(self):
        # Create 10 remote shards (> MAX_ATTACHED_SHARDS=8) with staggered timestamps
        total_shards = 10
        for i in range(total_shards):
            nid = f"node_{i:02d}"
            ts_i = self.now - (total_shards - i) * 10
            status, raw = self._req(
                "POST",
                "/api/fleet/ingest",
                body={
                    "node_id": nid,
                    "ts": ts_i,
                    "wifi": [
                        {
                            "bssid": f"aa:bb:cc:dd:00:{i:02x}",
                            "ssid": f"AP_{i:02d}",
                            "mhz": 2437,
                            "rssi": -60,
                            "first": ts_i,
                            "last": ts_i,
                        }
                    ],
                },
            )
            self.assertEqual(status, 200, raw)

        # Unified s2_db() attaches at most MAX_ATTACHED_SHARDS (8) remote databases
        conn = deck_server.s2_db()
        try:
            dbs = [r[1] for r in conn.execute("PRAGMA database_list").fetchall()]
            attached_shards = [name for name in dbs if name.startswith("shard_")]
            self.assertEqual(len(attached_shards), deck_server.MAX_ATTACHED_SHARDS)
            # Total databases (main + temp + shards) stays <= 10
            self.assertLessEqual(len(dbs), 10)
        finally:
            conn.close()

        # Oldest shard (node_00) is outside top-8 unified attach window, yet direct ?node_id=node_00 works!
        status, raw = self._req("GET", "/api/wifi?node_id=node_00")
        self.assertEqual(status, 200, raw)
        rows = json.loads(raw)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["ssid"], "AP_00")
        self.assertEqual(rows[0]["node_id"], "node_00")

    def test_s2_snapshot_cache_invalidates_on_shard_and_registry_changes(self):
        deck_server.S2_CACHE_TTL = 0.0
        # Prime cache
        payload1, hash1 = deck_server.get_s2_snapshot()
        b1 = json.loads(payload1.decode("utf-8"))
        self.assertNotIn("scout", b1["fleet"])

        # Re-read without any external mutation: fingerprint stays stable (no spurious refresh)
        fp_before, _ = deck_server._s2_source_fingerprint(
            (self.db_path, self.sent_dir, self.ring_dir, self.usb_ring_dir, self.fleet_dir),
            compute_usb_expiry=False,
        )
        c = deck_server.s2_db()
        c.close()
        fp_after_ro, _ = deck_server._s2_source_fingerprint(
            (self.db_path, self.sent_dir, self.ring_dir, self.usb_ring_dir, self.fleet_dir),
            compute_usb_expiry=False,
        )
        self.assertEqual(fp_before, fp_after_ro)

        # Directly mutate registry.db (bypassing invalidate_s2_cache) -> fingerprint changes
        reg = deck_server.FLEET_SHARDS.open_registry(readonly=False)
        try:
            deck_server.upsert_fleet_node(
                reg,
                node_id="scout",
                role="mobile",
                last_seen=self.now,
                diag_state="DIAG_SIB_LIVE",
                diag_bytes=512,
            )
            reg.commit()
        finally:
            reg.close()

        fp_after_reg, _ = deck_server._s2_source_fingerprint(
            (self.db_path, self.sent_dir, self.ring_dir, self.usb_ring_dir, self.fleet_dir),
            compute_usb_expiry=False,
        )
        self.assertNotEqual(fp_before, fp_after_reg)

        # Directly mutate scout.db shard -> fingerprint changes again
        shard = deck_server.FLEET_SHARDS.open_shard_writer("scout")
        try:
            deck_server.FLEET_SHARDS.ensure_shard_tables(shard, ["wifi"])
            shard.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("11:22:33:44:55:66", "DirectShardAP", 6, 2437, -55, "WPA2", "V", self.now, self.now),
            )
            shard.commit()
        finally:
            shard.close()

        fp_after_shard, _ = deck_server._s2_source_fingerprint(
            (self.db_path, self.sent_dir, self.ring_dir, self.usb_ring_dir, self.fleet_dir),
            compute_usb_expiry=False,
        )
        self.assertNotEqual(fp_after_reg, fp_after_shard)

        # Trigger background refresh via get_s2_snapshot() and wait briefly for updated snapshot
        deck_server.get_s2_snapshot()
        deadline = time.monotonic() + 3.0
        updated = False
        while time.monotonic() < deadline:
            payload2, hash2 = deck_server.get_s2_snapshot()
            if hash2 != hash1:
                b2 = json.loads(payload2.decode("utf-8"))
                if "scout" in b2.get("fleet", {}) and any(w["ssid"] == "DirectShardAP" for w in b2.get("wifi", [])):
                    updated = True
                    break
            time.sleep(0.05)
        self.assertTrue(updated, "Stage 2 snapshot cache did not invalidate on shard/registry update")

    def test_shard_bounded_retention_pruning(self):
        # Create a shard with both expired (>30d) and fresh rows
        fresh_ts = self.now - 60
        expired_ts = self.now - (45 * 86400)
        shard = deck_server.FLEET_SHARDS.open_shard_writer("scout")
        try:
            deck_server.FLEET_SHARDS.ensure_shard_tables(shard, ["wifi", "phy", "rssi_hist"])
            shard.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:aa:aa:aa:aa:01", "OldAP", 6, 2437, -70, "WPA2", "V", expired_ts, expired_ts),
            )
            shard.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
                ("aa:aa:aa:aa:aa:02", "FreshAP", 6, 2437, -55, "WPA2", "V", fresh_ts, fresh_ts),
            )
            shard.executemany(
                "INSERT INTO phy(ts,rssi) VALUES(?,?)",
                [(expired_ts + i, -85) for i in range(20)] + [(fresh_ts + i, -75) for i in range(5)],
            )
            shard.executemany(
                "INSERT INTO rssi_hist(key,ts,v) VALUES(?,?,?)",
                [("w:aa:aa:aa:aa:aa:01", expired_ts + i, -70.0) for i in range(15)]
                + [("w:aa:aa:aa:aa:aa:02", fresh_ts + i, -55.0) for i in range(5)],
            )
            shard.commit()
        finally:
            shard.close()

        # Clock-unsynced guard skips pruning
        unsynced = deck_server.FLEET_SHARDS.prune_shard("scout", now=1000.0)
        self.assertTrue(unsynced.get("skipped"))

        # Normal bounded retention pruning deletes expired rows and keeps fresh rows
        res = deck_server.FLEET_SHARDS.prune_shard("scout", now=self.now, max_db_bytes=16 * 1024 * 1024)
        self.assertFalse(res.get("skipped", False))
        self.assertGreater(res.get("deleted", 0), 0)

        check = sqlite3.connect(os.path.join(self.fleet_dir, "scout.db"))
        try:
            wifi_ssids = [r[0] for r in check.execute("SELECT ssid FROM wifi").fetchall()]
            self.assertEqual(wifi_ssids, ["FreshAP"])
            self.assertEqual(check.execute("SELECT COUNT(*) FROM phy").fetchone()[0], 5)
            self.assertEqual(check.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0], 5)
        finally:
            check.close()


if __name__ == "__main__":
    unittest.main()
