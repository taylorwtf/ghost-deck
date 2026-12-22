#!/usr/bin/env python3
"""Unit and integration tests for rf.db node_id provenance and /api/fleet endpoints."""

import json
import os
import shutil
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
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import gnss_log  # noqa: E402
import lte_decode  # noqa: E402
import modem_log  # noqa: E402
import rf_collector  # noqa: E402
import rfdb_fleet  # noqa: E402


def _create_legacy_rfdb(db_path, now):
    """Create a legacy 10-table rf.db with single-column PKs and no node_id."""
    c = sqlite3.connect(db_path)
    c.executescript(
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
    c.execute(
        "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?)",
        ("aa:bb:cc:dd:ee:01", "LegacyAP", 6, 2437, -62, "WPA2", "VendorA", now - 100, now - 10),
    )
    c.execute("INSERT INTO events VALUES(?,?,?,?)", (now - 50, "wifi", "new_bss", "legacy"))
    c.execute("INSERT INTO cells VALUES(?,?,?)", (now - 40, "ABSENT", json.dumps([{"pci": 101, "earfcn": 2100}])))
    c.execute("INSERT INTO rssi_hist VALUES(?,?,?)", ("w:aa:bb:cc:dd:ee:01", now - 30, -62.0))
    c.execute("INSERT INTO gnss VALUES(?,?,?,?,?,?)", (now - 20, 37.7749, -122.4194, 15.0, 9, 34.5))
    c.execute("INSERT INTO sib1 VALUES(?,?,?,?)", (now - 15, 101, 2100, json.dumps({"cell_id": 1234, "tac": 55})))
    c.execute("INSERT INTO ring_manifest VALUES(?,?,?,?)", ("0001.dlf", 4096, "deadbeef", now - 10))
    c.execute("INSERT INTO phy VALUES(?,?)", (now - 8, -88))
    c.execute("INSERT INTO mib VALUES(?,?)", (now - 7, json.dumps({"bw": 10})))
    c.execute("INSERT INTO paging VALUES(?,?,?)", (now - 6, 2, 4))
    c.commit()
    c.close()


def _dlf_packet(log_type, body, q_ts):
    ln = 12 + len(body)
    return struct.pack("<HHQ", ln, log_type, q_ts) + body


def _rrc_ota_body(pci, earfcn, sfn, chtype, msg):
    return (
        struct.pack("<BBBBH", 2, 10, 0, 0, pci)
        + struct.pack("<HHBH", earfcn, sfn, chtype, len(msg))
        + msg
    )


def _phy_body(rssi_dbm):
    buf = bytearray(24)
    buf[lte_decode.PHY_RSSI_OFF] = rssi_dbm & 0xFF
    return bytes(buf)


def _fake_adec(cls_name, data, maxoff=3):
    if cls_name == "BCCH_BCH_Message" and data.startswith(b"MIB"):
        return {
            "message": {
                "dl-Bandwidth": "n50",
                "phich-Config": {"phich-Resource": "one"},
                "schedulingInfoSIB1-BR-r13": 0,
                "systemInfoUnchanged-BR-r15": False,
                "partEARFCN-r17": ("n0", 0),
            }
        }
    if cls_name == "PCCH_Message" and data.startswith(b"PCCH"):
        return {"message": ("c1", ("paging", {"pagingRecordList": [{"ue": 1}]}))}
    if cls_name == "BCCH_DL_SCH_Message" and data.startswith(b"SIB1"):
        return {
            "message": (
                "c1",
                (
                    "systemInformationBlockType1",
                    {
                        "cellAccessRelatedInfo": {
                            "cellIdentity": (2001, 28),
                            "trackingAreaCode": (301, 16),
                            "plmn-IdentityList": [
                                {
                                    "plmn-Identity": {"mcc": [3, 1, 0], "mnc": [4, 1, 0]},
                                    "cellReservedForOperatorUse": "notReserved",
                                }
                            ],
                        }
                    },
                ),
            )
        }
    return None


class TestFleetSchemaMigrationAndWriters(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_fleet_test_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_collector_db = rf_collector.DB
        self._orig_lte_rfdb = lte_decode.RFDB
        self._orig_gnss_rfdb = gnss_log.RFDB
        self._orig_modem_rfdb = modem_log.RFDB
        rf_collector.DB = self.db_path
        lte_decode.RFDB = self.db_path
        gnss_log.RFDB = self.db_path
        modem_log.RFDB = self.db_path

    def tearDown(self):
        rf_collector.DB = self._orig_collector_db
        lte_decode.RFDB = self._orig_lte_rfdb
        gnss_log.RFDB = self._orig_gnss_rfdb
        modem_log.RFDB = self._orig_modem_rfdb
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_legacy_migration_adds_node_id_composite_pks_fleet_nodes_and_preserves_rows(self):
        now = 1_750_000_000.0
        _create_legacy_rfdb(self.db_path, now)

        conn = rf_collector.db_init()
        try:
            # Verify all 10 telemetry tables have node_id and preserved their historical row
            for tbl in rfdb_fleet.TELEMETRY_TABLES:
                cols = rfdb_fleet.table_columns(conn, tbl)
                self.assertIn("node_id", cols, f"{tbl} missing node_id")
                rows = conn.execute(f"SELECT node_id FROM {tbl}").fetchall()
                self.assertEqual(rows, [("tb-x704v",)], f"{tbl} historical row lost or wrong node_id")

            # Verify composite primary keys on wifi and ring_manifest
            self.assertEqual(rfdb_fleet.table_pk_columns(conn, "wifi"), ["node_id", "bssid"])
            self.assertEqual(rfdb_fleet.table_pk_columns(conn, "ring_manifest"), ["node_id", "path"])

            # Verify fleet_nodes table exists with expected columns
            self.assertTrue(rfdb_fleet.table_exists(conn, "fleet_nodes"))
            self.assertEqual(
                rfdb_fleet.table_columns(conn, "fleet_nodes"),
                ["node_id", "role", "last_seen", "diag_state", "diag_bytes", "meta"],
            )

            # Verify idempotency: running db_init() again drops no rows and raises no errors
            conn2 = rf_collector.db_init()
            try:
                for tbl in rfdb_fleet.TELEMETRY_TABLES:
                    self.assertEqual(conn2.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0], 1)
            finally:
                conn2.close()
        finally:
            conn.close()

    def test_composite_pk_preserves_same_bssid_and_ring_path_across_nodes(self):
        now = 1_750_000_000.0
        _create_legacy_rfdb(self.db_path, now)
        conn = rf_collector.db_init()
        try:
            # Insert identical BSSID and ring_manifest path for scout
            conn.execute(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last,node_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("aa:bb:cc:dd:ee:01", "LegacyAP", 6, 2437, -58, "WPA2", "VendorA", now, now, "scout"),
            )
            conn.execute(
                "INSERT OR REPLACE INTO ring_manifest(path,size,sha,ts,node_id) VALUES(?,?,?,?,?)",
                ("0001.dlf", 8192, "cafebabe", now, "scout"),
            )
            conn.commit()

            wifi_nodes = sorted(
                r[0]
                for r in conn.execute(
                    "SELECT node_id FROM wifi WHERE bssid=?", ("aa:bb:cc:dd:ee:01",)
                ).fetchall()
            )
            self.assertEqual(wifi_nodes, ["scout", "tb-x704v"])

            ring_nodes = sorted(
                r[0]
                for r in conn.execute(
                    "SELECT node_id FROM ring_manifest WHERE path=?", ("0001.dlf",)
                ).fetchall()
            )
            self.assertEqual(ring_nodes, ["scout", "tb-x704v"])
        finally:
            conn.close()

    def test_all_local_writers_and_usb_ring_tagging_succeed_on_migrated_schema(self):
        now = 1_750_000_000.0
        _create_legacy_rfdb(self.db_path, now)
        conn = rf_collector.db_init()
        try:
            # 1. rf_collector wifi_poll (wpa_ctrl path) + usb_poll + lte_poll
            wpa_out = "bssid / frequency / signal level / flags / ssid\n11:22:33:44:55:66\t2437\t-55\t[WPA2]\tDeckNet\n"
            side_path = os.path.join(self.tmpdir, "rf_state.json")
            with open(side_path, "w") as fh:
                json.dump({"sim": "READY", "cells": [{"pci": 77, "earfcn": 5180}]}, fh)
            os.chmod(side_path, 0o600)

            with mock.patch.dict(os.environ, {"DECK_NODE_ID": "tb-x704v"}), \
                 mock.patch.object(rf_collector, "wifiscan_poll", return_value=False), \
                 mock.patch.object(rf_collector, "wpa", return_value=wpa_out), \
                 mock.patch.object(rf_collector, "SIDE", side_path), \
                 mock.patch.object(rf_collector, "LTE_STATE", os.path.join(self.tmpdir, "missing_lte.json")):
                st = {}
                rf_collector.wifi_poll(conn, {}, st)
                rf_collector.lte_poll(conn, st)
                self.assertEqual(st["wifi"], "LIVE")

            # 2. gnss_log.db_insert_fix
            with mock.patch.dict(os.environ, {"DECK_NODE_ID": "tb-x704v"}):
                ok = gnss_log.db_insert_fix(now + 5, {"lat": 37.8, "lon": -122.4, "alt_m": 22.0})
                self.assertTrue(ok)

            # 3. modem_log.evts_insert
            with mock.patch.dict(os.environ, {"DECK_NODE_ID": "tb-x704v"}):
                modem_log.evts_insert("cell_change", {"pci": 77})

            # 4. lte_decode.decode_once with BOTH usb_ring (i9-com3) and ring (tb-x704v)
            usb_ring = os.path.join(self.tmpdir, "usb_ring")
            loc_ring = os.path.join(self.tmpdir, "ring")
            os.makedirs(usb_ring, exist_ok=True)
            os.makedirs(loc_ring, exist_ok=True)
            base_q = ((int(now) - lte_decode.QC_EPOCH) * 50) << 20
            pkt = b"".join(
                [
                    _dlf_packet(lte_decode.LOG_PHY_SERING, _phy_body(-84), base_q),
                    _dlf_packet(lte_decode.LOG_PCCH_V9, b"PCCH_1", base_q),
                    _dlf_packet(
                        lte_decode.LOG_RRC_OTA,
                        _rrc_ota_body(201, 2100, 10, lte_decode.CH_BCCH_BCH, b"MIB_1"),
                        base_q,
                    ),
                    _dlf_packet(
                        lte_decode.LOG_RRC_OTA,
                        _rrc_ota_body(201, 2100, 11, lte_decode.CH_BCCH_DLSCH, b"SIB1_1"),
                        base_q,
                    ),
                ]
            )
            with open(os.path.join(usb_ring, "cap.dlf"), "wb") as fh:
                fh.write(pkt)
            with open(os.path.join(loc_ring, "cap.dlf"), "wb") as fh:
                fh.write(pkt)

            lte_patches = {
                "RINGS": [usb_ring, loc_ring],
                "RING": loc_ring,
                "RFDB": self.db_path,
                "PHY_F": os.path.join(self.tmpdir, "phy_rssi.json"),
                "LTE_STATE": os.path.join(self.tmpdir, "lte_state.json"),
                "STATE_F": os.path.join(self.tmpdir, "decode_state.json"),
                "CELLS_F": os.path.join(self.tmpdir, "decoded_cells.json"),
                "MIB_F": os.path.join(self.tmpdir, "mib_obs.json"),
                "PAGE_F": os.path.join(self.tmpdir, "paging_obs.json"),
            }
            with mock.patch.dict(os.environ, {"DECK_NODE_ID": "tb-x704v"}), \
                 mock.patch.multiple(lte_decode, **lte_patches), \
                 mock.patch.object(lte_decode, "_adec", side_effect=_fake_adec):
                lte_decode.decode_once()

            # Verify usb_ring tagged i9-com3 and local ring tagged tb-x704v
            for tbl in ("sib1", "ring_manifest", "phy", "mib", "paging", "cells"):
                nids = {r[0] for r in conn.execute(f"SELECT DISTINCT node_id FROM {tbl}").fetchall()}
                self.assertIn("i9-com3", nids, f"{tbl} missing i9-com3 rows from usb_ring")
                self.assertIn("tb-x704v", nids, f"{tbl} missing tb-x704v rows from local ring")

            # Verify gnss_log and modem_log wrote rows with tb-x704v
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM gnss WHERE node_id='tb-x704v'").fetchone()[0],
                2,
            )
            self.assertTrue(
                conn.execute(
                    "SELECT 1 FROM events WHERE src='modem_log' AND kind='cell_change' AND node_id='tb-x704v'"
                ).fetchone()
            )
        finally:
            conn.close()


class TestFleetHttpEndpointsAndFiltering(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_fleet_http_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.sent_dir = os.path.join(self.tmpdir, "sent")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.sent_dir, exist_ok=True)
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring_dir, exist_ok=True)

        self.token = "fleet-test-token-0123456789abcdef"
        self.now = time.time()

        # Seed deck_state.json + fresh usb_ring file for i9-com3
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w") as fh:
            json.dump({"wifi": "LIVE", "lte": "DIAG_SILENT", "lte_diag_bytes": 0}, fh)
        with open(os.path.join(self.usb_ring_dir, "0001.dlf"), "wb") as fh:
            fh.write(b"X" * 2048)

        # Initialize migrated rf.db with local tb-x704v rows
        self._orig_collector_db = rf_collector.DB
        rf_collector.DB = self.db_path
        _create_legacy_rfdb(self.db_path, self.now - 30)
        c = rf_collector.db_init()
        c.close()

        self._orig_rfdb = deck_server.RFDB
        self._orig_sent = deck_server.SENT
        self._orig_ring = deck_server.RING_DIR
        self._orig_usb = deck_server.USB_RING
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_max_post = deck_server.MAX_POST_BYTES

        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.AUTH_TOKEN = self.token
        deck_server.invalidate_s2_cache()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        deck_server.RFDB = self._orig_rfdb
        deck_server.SENT = self._orig_sent
        deck_server.RING_DIR = self._orig_ring
        deck_server.USB_RING = self._orig_usb
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.MAX_POST_BYTES = self._orig_max_post
        rf_collector.DB = self._orig_collector_db
        deck_server.invalidate_s2_cache()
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

    def test_fleet_auth_and_validation_guardrails(self):
        # Unauthenticated GET /api/fleet -> 401
        status, _ = self._req("GET", "/api/fleet", auth=False)
        self.assertEqual(status, 401)

        # Unauthenticated POST /api/fleet/ingest -> 401
        status, _ = self._req("POST", "/api/fleet/ingest", body={"node_id": "scout"}, auth=False)
        self.assertEqual(status, 401)

        # Invalid node_id -> 400
        status, raw = self._req("POST", "/api/fleet/ingest", body={"node_id": "../bad"})
        self.assertEqual(status, 400)
        self.assertIn("invalid_node_id", raw)

        # Synthetic / malformed Wi-Fi row rejected (ZERO-MOCK) -> 400
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={
                "node_id": "scout",
                "wifi": [{"bssid": "00:00:00:00:00:00", "mhz": 2437, "rssi": -55, "ssid": "Fake"}],
            },
        )
        self.assertEqual(status, 400)
        self.assertIn("invalid_wifi_row", raw)

        # Out-of-range GNSS rejected -> 400
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={"node_id": "scout", "gnss": [{"ts": self.now, "lat": 123.0, "lon": -122.4}]},
        )
        self.assertEqual(status, 400)
        self.assertIn("invalid_gnss_row", raw)

        # Pre-2020 timestamp rejected -> 400
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={"node_id": "scout", "ts": 100.0},
        )
        self.assertEqual(status, 400)
        self.assertIn("invalid_timestamp", raw)

        # Payload exceeding MAX_POST_BYTES -> 413
        with mock.patch.object(deck_server, "MAX_POST_BYTES", 64):
            status, _ = self._req(
                "POST",
                "/api/fleet/ingest",
                body={"node_id": "scout", "meta": {"pad": "A" * 200}},
            )
            self.assertEqual(status, 413)

        # Invalid ?node_id= on read endpoint -> 400
        status, _ = self._req("GET", "/api/wifi?node_id=../etc")
        self.assertEqual(status, 400)

    def test_fleet_ingest_status_s2_bundle_and_node_filtering(self):
        # Prime s2 cache first so we can verify invalidation on ingest
        status, s2_before_raw = self._req("GET", "/api/stage2")
        self.assertEqual(status, 200)
        s2_before = json.loads(s2_before_raw)
        # Backward-compatible state.lte preserved AND per-node fleet map present
        self.assertEqual(s2_before["state"]["lte"], "DIAG_LIVE_VIA_USB")
        self.assertEqual(s2_before["state"]["lte_diag_bytes"], 2048)
        self.assertIn("fleet", s2_before)
        self.assertEqual(s2_before["fleet"]["i9-com3"]["diag_state"], "DIAG_LIVE_VIA_USB")
        self.assertNotIn("scout", s2_before["fleet"])

        # Ingest valid Scout batch with colliding BSSID and ring_manifest path
        ingest_ts = self.now - 5
        payload = {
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
                    "rssi": -51,
                    "cipher": "WPA3",
                    "vendor": "ScoutVendor",
                    "first": ingest_ts,
                    "last": ingest_ts,
                }
            ],
            "ring_manifest": [
                {"path": "0001.dlf", "size": 9999, "sha": "abcd1234", "ts": ingest_ts}
            ],
            "gnss": [
                {"ts": ingest_ts, "lat": 34.0522, "lon": -118.2437, "alt": 90.0, "sats": 11, "cn0": 38.0}
            ],
            "rssi_hist": [{"key": "w:scout:01", "ts": ingest_ts, "v": -51.0}],
            "phy": [{"ts": ingest_ts, "rssi": -79}],
            "cells": [{"ts": ingest_ts, "sim": "ABSENT", "data": [{"pci": 303, "earfcn": 600}]}],
            "events": [{"ts": ingest_ts, "src": "scout", "kind": "boot", "data": "ok"}],
        }
        status, raw = self._req("POST", "/api/fleet/ingest", body=payload)
        self.assertEqual(status, 200)
        res = json.loads(raw)
        self.assertTrue(res["ok"])
        self.assertEqual(res["node_id"], "scout")
        self.assertEqual(res["total"], 7)

        # GET /api/fleet shows tb-x704v, i9-com3, and scout with heartbeat_age_s, diag_state, and counts
        status, raw = self._req("GET", "/api/fleet")
        self.assertEqual(status, 200)
        fleet_doc = json.loads(raw)
        self.assertTrue(fleet_doc["ok"])
        nodes = fleet_doc["nodes"]
        self.assertIn("tb-x704v", nodes)
        self.assertIn("i9-com3", nodes)
        self.assertIn("scout", nodes)
        self.assertEqual(nodes["scout"]["diag_state"], "DIAG_SIB_LIVE")
        self.assertEqual(nodes["scout"]["diag_bytes"], 4096)
        self.assertIsNotNone(nodes["scout"]["heartbeat_age_s"])
        self.assertEqual(nodes["scout"]["counts"]["wifi"], 1)
        self.assertEqual(nodes["scout"]["counts"]["gnss"], 1)
        self.assertEqual(nodes["scout"]["meta"], {"hw": "pi-zero-2w"})

        # Stage 2 cache was invalidated and now includes scout in fleet + both wifi rows
        status, s2_after_raw = self._req("GET", "/api/stage2")
        self.assertEqual(status, 200)
        s2_after = json.loads(s2_after_raw)
        self.assertIn("scout", s2_after["fleet"])
        self.assertEqual(len(s2_after["wifi"]), 2)

        # Node-scoped /api/stage2?node_id=scout
        status, s2_scout_raw = self._req("GET", "/api/stage2?node_id=scout")
        self.assertEqual(status, 200)
        s2_scout = json.loads(s2_scout_raw)
        self.assertEqual(s2_scout["node_id"], "scout")
        self.assertEqual(len(s2_scout["wifi"]), 1)
        self.assertEqual(s2_scout["wifi"][0]["node_id"], "scout")
        self.assertEqual(s2_scout["gnss_n"], 1)

        # /api/wifi (combined vs filtered)
        status, wifi_all = self._req("GET", "/api/wifi")
        self.assertEqual(status, 200)
        self.assertEqual(len(json.loads(wifi_all)), 2)

        status, wifi_scout = self._req("GET", "/api/wifi?node_id=scout")
        self.assertEqual(status, 200)
        wifi_scout_rows = json.loads(wifi_scout)
        self.assertEqual(len(wifi_scout_rows), 1)
        self.assertEqual(wifi_scout_rows[0]["node_id"], "scout")
        self.assertEqual(wifi_scout_rows[0]["ssid"], "ScoutAP")

        # /api/hist?node_id=scout
        status, hist_scout_raw = self._req("GET", "/api/hist?node_id=scout")
        self.assertEqual(status, 200)
        hist_scout = json.loads(hist_scout_raw)
        self.assertEqual(hist_scout["node_id"], "scout")
        self.assertEqual(len(hist_scout["phy"]), 1)
        self.assertEqual(hist_scout["phy"][0][1], -79)

        # /api/hists?node_id=scout
        status, hists_scout_raw = self._req("GET", "/api/hists?mins=40&node_id=scout")
        self.assertEqual(status, 200)
        hists_scout = json.loads(hists_scout_raw)
        self.assertEqual(list(hists_scout.keys()), ["w:scout:01"])

        # /api/export/geojson (combined vs filtered) includes node_id in properties
        status, geo_all_raw = self._req("GET", "/api/export/geojson")
        self.assertEqual(status, 200)
        geo_all = json.loads(geo_all_raw)
        self.assertEqual(len(geo_all["features"]), 2)
        self.assertEqual(
            {f["properties"]["node_id"] for f in geo_all["features"]},
            {"tb-x704v", "scout"},
        )

        status, geo_scout_raw = self._req("GET", "/api/export/geojson?node_id=scout")
        self.assertEqual(status, 200)
        geo_scout = json.loads(geo_scout_raw)
        self.assertEqual(len(geo_scout["features"]), 1)
        self.assertEqual(geo_scout["features"][0]["properties"]["node_id"], "scout")
        self.assertEqual(geo_scout["features"][0]["geometry"]["coordinates"], [-118.2437, 34.0522])

        # /api/export/wifi (combined vs filtered) includes node_id column
        status, csv_all = self._req("GET", "/api/export/wifi")
        self.assertEqual(status, 200)
        lines_all = csv_all.splitlines()
        self.assertIn("node_id", lines_all[0].split(","))
        self.assertEqual(len(lines_all), 3)

        status, csv_scout = self._req("GET", "/api/export/wifi?node_id=scout")
        self.assertEqual(status, 200)
        lines_scout = csv_scout.splitlines()
        self.assertEqual(len(lines_scout), 2)
        self.assertIn("scout", lines_scout[1])

    def test_stage2_remote_sidecar_isolation_and_rfdb_hydration(self):
        # Seed every local sidecar file + local ring + usb ring with distinct local/i9-com3 values
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w") as fh:
            json.dump(
                {
                    "wifi": "LIVE",
                    "lte": "DIAG_LOCAL_ONLY",
                    "lte_diag_bytes": 1111,
                    "lte_cells": [{"pci": 999, "earfcn": 9999}],
                },
                fh,
            )
        with open(os.path.join(self.sent_dir, "watchdog_state.json"), "w") as fh:
            json.dump({"alerts": [{"ts": "2026-01-01T00:00:00Z", "rule": "LOCAL_ONLY_ALERT"}]}, fh)
        with open(os.path.join(self.sent_dir, "decoded_cells.json"), "w") as fh:
            json.dump([{"pci": 888, "earfcn": 8888, "tac": 888}], fh)
        with open(os.path.join(self.sent_dir, "phy_rssi.json"), "w") as fh:
            json.dump({"ts": self.now, "vals": [-42, -41], "last_rssi": -41, "n": 2}, fh)
        with open(os.path.join(self.sent_dir, "mib_obs.json"), "w") as fh:
            json.dump({"ts": self.now, "last": {"bw": "LOCAL_BW"}, "fps": [{"bw": "LOCAL_BW"}]}, fh)
        with open(os.path.join(self.sent_dir, "paging_obs.json"), "w") as fh:
            json.dump({"ts": self.now, "pages": 77, "recs": 88}, fh)
        with open(os.path.join(self.sent_dir, "ha_ok"), "w") as fh:
            fh.write("ok")
        with open(os.path.join(self.ring_dir, "local_only.dlf"), "wb") as fh:
            fh.write(b"L" * 1024)
        with open(os.path.join(self.usb_ring_dir, "usb_only.dlf"), "wb") as fh:
            fh.write(b"U" * 4096)
        deck_server.invalidate_s2_cache()

        # Ingest full remote telemetry batch for scout
        ingest_ts = self.now - 4
        payload = {
            "node_id": "scout",
            "role": "mobile",
            "ts": ingest_ts,
            "diag_state": "DIAG_SIB_LIVE",
            "diag_bytes": 4096,
            "wifi": [
                {
                    "bssid": "aa:bb:cc:dd:ee:01",
                    "ssid": "ScoutAP",
                    "mhz": 5180,
                    "rssi": -51,
                    "cipher": "WPA3",
                    "vendor": "ScoutVendor",
                    "first": ingest_ts,
                    "last": ingest_ts,
                }
            ],
            "ring_manifest": [
                {"path": "scout_01.dlf", "size": 9999, "sha": "abcd1234", "ts": ingest_ts}
            ],
            "phy": [{"ts": ingest_ts - 2, "rssi": -81}, {"ts": ingest_ts, "rssi": -79}],
            "mib": [{"ts": ingest_ts, "json": {"bw": "SCOUT_BW"}}],
            "paging": [{"ts": ingest_ts, "n": 3, "recs": 5}],
            "cells": [{"ts": ingest_ts, "sim": "READY_SCOUT", "data": [{"pci": 303, "earfcn": 600}]}],
            "sib1": [{"ts": ingest_ts, "pci": 303, "earfcn": 600, "data": {"cell_id": 5555, "tac": 77}}],
        }
        status, _ = self._req("POST", "/api/fleet/ingest", body=payload)
        self.assertEqual(status, 200)

        # Remote node_id=scout must NOT receive any local sidecars or i9-com3 USB state
        status, raw = self._req("GET", "/api/stage2?node_id=scout")
        self.assertEqual(status, 200)
        s2_scout = json.loads(raw)
        self.assertEqual(s2_scout["node_id"], "scout")
        self.assertIsNone(s2_scout["watchdog"])
        self.assertIsNone(s2_scout["ha_ts"])
        self.assertEqual(s2_scout["phy"]["last_rssi"], -79)
        self.assertEqual(s2_scout["phy"]["vals"], [-81, -79])
        self.assertEqual(s2_scout["mib"]["last"], {"bw": "SCOUT_BW"})
        self.assertEqual(s2_scout["paging"]["pages"], 3)
        self.assertEqual(s2_scout["paging"]["recs"], 5)
        self.assertEqual([r["name"] for r in s2_scout["ring"]], ["scout_01.dlf"])
        self.assertEqual(s2_scout["state"]["lte"], "DIAG_SIB_LIVE")
        self.assertEqual(s2_scout["state"]["lte_diag_bytes"], 4096)
        self.assertEqual(s2_scout["state"]["sim"], "READY_SCOUT")
        scout_pcis = [c["pci"] for c in s2_scout["state"]["lte_cells"]]
        self.assertEqual(scout_pcis, [303])
        self.assertEqual(s2_scout["state"]["lte_cells"][0]["cell_id"], 5555)
        self.assertEqual(s2_scout["state"]["lte_cells"][0]["tac"], 77)
        self.assertNotIn(999, scout_pcis)
        self.assertNotIn(888, scout_pcis)

        # Local node_id=tb-x704v must NOT be overwritten by i9-com3 USB DIAG state or usb__ ring files
        status, raw_local = self._req("GET", "/api/stage2?node_id=tb-x704v")
        self.assertEqual(status, 200)
        s2_local = json.loads(raw_local)
        self.assertEqual(s2_local["state"]["lte"], "DIAG_LOCAL_ONLY")
        self.assertEqual(s2_local["state"]["lte_diag_bytes"], 1111)
        self.assertTrue(all(not r["name"].startswith("usb__") for r in s2_local["ring"]))
        self.assertEqual([r["name"] for r in s2_local["ring"]], ["local_only.dlf"])

        # Unfiltered /api/stage2 preserves backward-compatible USB DIAG state + combined ring
        status, raw_all = self._req("GET", "/api/stage2")
        self.assertEqual(status, 200)
        s2_all = json.loads(raw_all)
        self.assertEqual(s2_all["state"]["lte"], "DIAG_LIVE_VIA_USB")
        self.assertTrue(any(r["name"].startswith("usb__") for r in s2_all["ring"]))

    def test_lte_truth_contact_and_secondary_endpoints_node_isolation(self):
        # Seed rich multi-node telemetry for scout colliding on aa:bb:cc:dd:ee:01 and adding distinct cells/history
        t = self.now - 120
        payload = {
            "node_id": "scout",
            "role": "mobile",
            "ts": self.now - 5,
            "diag_state": "DIAG_SIB_LIVE",
            "diag_bytes": 4096,
            "wifi": [
                {
                    "bssid": "aa:bb:cc:dd:ee:01",
                    "ssid": "ScoutAP",
                    "mhz": 5180,
                    "rssi": -51,
                    "cipher": "WPA3",
                    "vendor": "ScoutVendor",
                    "first": t,
                    "last": self.now - 5,
                }
            ],
            "rssi_hist": [
                {"key": "w:aa:bb:cc:dd:ee:01", "ts": t - 240, "v": -60.0},
                {"key": "w:aa:bb:cc:dd:ee:01", "ts": t - 180, "v": -59.0},
                {"key": "w:aa:bb:cc:dd:ee:01", "ts": t - 120, "v": -57.0},
                {"key": "w:aa:bb:cc:dd:ee:01", "ts": t - 60, "v": -54.0},
                {"key": "w:aa:bb:cc:dd:ee:01", "ts": t, "v": -51.0},
            ],
            "cells": [
                {"ts": t - 120, "sim": "SCOUT_SIM", "data": [{"pci": 303, "earfcn": 600}]},
                {"ts": t - 60, "sim": "SCOUT_SIM", "data": [{"pci": 303, "earfcn": 600}]},
                {"ts": t, "sim": "SCOUT_SIM", "data": [{"pci": 303, "earfcn": 600}]},
            ],
            "mib": [{"ts": t, "json": {"bw": "n100"}}],
            "events": [
                {"ts": t, "src": "scout", "kind": "NEW_BSSID", "data": "aa:bb:cc:dd:ee:99"},
            ],
        }
        status, _ = self._req("POST", "/api/fleet/ingest", body=payload)
        self.assertEqual(status, 200)

        # 1. /api/lte_truth
        status, raw = self._req("GET", "/api/lte_truth?node_id=scout")
        self.assertEqual(status, 200)
        lt_scout = json.loads(raw)
        self.assertEqual(lt_scout["node_id"], "scout")
        self.assertEqual(lt_scout["sim"], "SCOUT_SIM")
        self.assertEqual([c["pci"] for c in lt_scout["cells"]], [303])
        self.assertEqual(lt_scout["mib"], {"bw": "n100"})

        status, raw = self._req("GET", "/api/lte_truth?node_id=tb-x704v")
        self.assertEqual(status, 200)
        lt_local = json.loads(raw)
        self.assertEqual(lt_local["sim"], "ABSENT")
        self.assertEqual([c["pci"] for c in lt_local["cells"]], [101])
        self.assertEqual(lt_local["mib"], {"bw": 10})

        status, raw = self._req("GET", "/api/lte_truth")
        self.assertEqual(status, 200)
        lt_all = json.loads(raw)
        self.assertEqual({c["pci"] for c in lt_all["cells"]}, {101, 303})

        # 2. /api/contact
        status, raw = self._req("GET", "/api/contact?key=w:aa:bb:cc:dd:ee:01&node_id=scout")
        self.assertEqual(status, 200)
        ct_scout = json.loads(raw)
        self.assertEqual(ct_scout["node_id"], "scout")
        self.assertEqual(ct_scout["facts"]["ssid"], "ScoutAP")
        self.assertEqual(ct_scout["facts"]["node_id"], "scout")
        self.assertEqual(len(ct_scout["hist"]), 5)
        self.assertTrue(all(pt[1] >= -60.0 for pt in ct_scout["hist"]))

        status, raw = self._req("GET", "/api/contact?key=w:aa:bb:cc:dd:ee:01&node_id=tb-x704v")
        self.assertEqual(status, 200)
        ct_local = json.loads(raw)
        self.assertEqual(ct_local["facts"]["ssid"], "LegacyAP")
        self.assertEqual(ct_local["facts"]["node_id"], "tb-x704v")
        self.assertEqual(len(ct_local["hist"]), 1)
        self.assertEqual(ct_local["hist"][0][1], -62.0)

        status, raw = self._req("GET", "/api/contact?key=w:aa:bb:cc:dd:ee:01")
        self.assertEqual(status, 200)
        ct_all = json.loads(raw)
        self.assertIn("node_id", ct_all["facts"])
        self.assertEqual(ct_all["nodes"], ["scout", "tb-x704v"])
        self.assertEqual(len(ct_all["hist"]), 6)

        # 3. /api/heat
        status, raw = self._req("GET", "/api/heat?node_id=scout")
        self.assertEqual(status, 200)
        heat_scout = json.loads(raw)
        self.assertEqual(heat_scout["node_id"], "scout")
        self.assertEqual(heat_scout["chans"], [36])

        status, raw = self._req("GET", "/api/heat?node_id=tb-x704v")
        self.assertEqual(status, 200)
        heat_local = json.loads(raw)
        self.assertEqual(heat_local["chans"], [6])

        # 4. /api/atlas (filtered + unfiltered node_id provenance)
        status, raw = self._req("GET", "/api/atlas?node_id=scout")
        self.assertEqual(status, 200)
        atlas_scout = json.loads(raw)
        self.assertTrue(len(atlas_scout) >= 1)
        self.assertTrue(all(r["node_id"] == "scout" for r in atlas_scout))

        status, raw = self._req("GET", "/api/atlas")
        self.assertEqual(status, 200)
        atlas_all = json.loads(raw)
        self.assertEqual({r["node_id"] for r in atlas_all if r["bssid"] == "aa:bb:cc:dd:ee:01"}, {"scout", "tb-x704v"})

        # 5. /api/insights
        status, raw = self._req("GET", "/api/insights?node_id=scout")
        self.assertEqual(status, 200)
        ins_scout = json.loads(raw)
        self.assertEqual(ins_scout["node_id"], "scout")
        self.assertIn("w:aa:bb:cc:dd:ee:01", ins_scout["contacts"])
        self.assertEqual(ins_scout["contacts"]["w:aa:bb:cc:dd:ee:01"]["n"], 5)

        status, raw = self._req("GET", "/api/insights?node_id=tb-x704v")
        self.assertEqual(status, 200)
        ins_local = json.loads(raw)
        self.assertEqual(ins_local["contacts"], {})

        # 6. /api/field
        status, raw = self._req("GET", "/api/field?node_id=scout")
        self.assertEqual(status, 200)
        fld_scout = json.loads(raw)
        self.assertEqual(fld_scout["node_id"], "scout")
        fld_scout_keys = {k["k"] for k in fld_scout["keys"]}
        self.assertIn("w:aa:bb:cc:dd:ee:01", fld_scout_keys)
        self.assertIn("L:303:600", fld_scout_keys)
        self.assertNotIn("L:101:2100", fld_scout_keys)

        # 7. /api/meta
        status, raw = self._req("GET", "/api/meta?node_id=scout")
        self.assertEqual(status, 200)
        meta_scout = json.loads(raw)
        self.assertEqual(meta_scout["node_id"], "scout")
        self.assertEqual(meta_scout["occ"], {"5G": 1})
        self.assertEqual(meta_scout["hist_rows"], 5)

        status, raw = self._req("GET", "/api/meta?node_id=tb-x704v")
        self.assertEqual(status, 200)
        meta_local = json.loads(raw)
        self.assertEqual(meta_local["occ"], {"2.4G": 1})
        self.assertEqual(meta_local["hist_rows"], 1)

        # 8. Invalid node_id -> HTTP 400 on every updated endpoint
        for ep in (
            "/api/stage2?node_id=../bad",
            "/api/lte_truth?node_id=../bad",
            "/api/contact?key=w:aa:bb:cc:dd:ee:01&node_id=../bad",
            "/api/heat?node_id=../bad",
            "/api/atlas?node_id=../bad",
            "/api/insights?node_id=../bad",
            "/api/field?node_id=../bad",
            "/api/meta?node_id=../bad",
        ):
            status, raw = self._req("GET", ep)
            self.assertEqual(status, 400, f"Expected 400 for {ep}, got {status}")
            self.assertEqual(json.loads(raw), {"ok": False, "err": "invalid_node_id"})

    def test_index_html_fleet_selector_and_node_id_propagation(self):
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn('id="fleetBar"', html)
        self.assertIn('id="fleetNodes"', html)
        self.assertIn('fetch("/api/fleet")', html)
        self.assertIn("NODE SCOPED", html)
        for ep in (
            'apiUrl("/api/stage2")',
            'apiUrl("/api/wifi")',
            'apiUrl("/api/hist")',
            'apiUrl("/api/hists?mins=1440")',
            'apiUrl("/api/lte_truth")',
            'apiUrl("/api/contact?key=',
            'apiUrl("/api/field")',
            'apiUrl("/api/insights")',
            'apiUrl("/api/heat")',
            'apiUrl("/api/atlas")',
            'apiUrl("/api/meta")',
        ):
            self.assertIn(ep, html, f"Missing node_id propagation for {ep} in deck/index.html")
        self.assertIn("if(ACTIVE_NODE){return;}", html)
        self.assertIn("if(ACTIVE_NODE)return;", html)


if __name__ == "__main__":
    unittest.main()
