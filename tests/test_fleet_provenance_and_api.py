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

    def test_multinode_six_read_queries_and_node_filtering(self):
        """Regression test reproducing two-node corruption across heat, contact, atlas, meta, insights, vault."""
        now = time.time()
        bssid = "11:22:33:44:55:66"
        key = "w:" + bssid

        conn = sqlite3.connect(self.db_path)
        try:
            # Clear baseline rows so counts match the two-node reproduction cleanly
            for tbl in ("wifi", "rssi_hist", "ring_manifest", "events", "notes", "watch"):
                conn.execute(f"DELETE FROM {tbl}")

            # Insert alpha-node first (older last, ch 1, -55 dBm) and beta-node second (newer last, ch 6, -75 dBm)
            conn.execute(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last,node_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (bssid, "AlphaSSID", 1, 2412, -55, "WPA2", "VendorA", now - 3000, now - 1200, "alpha-node"),
            )
            conn.execute(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last,node_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (bssid, "BetaSSID", 6, 2437, -75, "WPA2", "VendorB", now - 900, now - 60, "beta-node"),
            )

            # 3 buckets for alpha-node (earlier) and 3 buckets for beta-node (later)
            # Total 6 distinct (chan, bucket) hits; without w.node_id=r.node_id join this fanned out to 12.
            alpha_ts = [now - 2700, now - 2100, now - 1500]
            beta_ts = [now - 800, now - 450, now - 100]
            for ts in alpha_ts:
                conn.execute(
                    "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES(?,?,?,?)",
                    (key, ts, -55.0, "alpha-node"),
                )
            for ts in beta_ts:
                conn.execute(
                    "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES(?,?,?,?)",
                    (key, ts, -75.0, "beta-node"),
                )

            # Stationary AP seen by both nodes with >= 5 samples each over > 5 minutes:
            # alpha-node sees -55 dBm from t-3000..t-1800, beta-node sees -75 dBm from t-1500..t-300.
            # Merging across nodes produced a false receding slope (~ -16.87 dB/h).
            stat_bssid = "22:33:44:55:66:77"
            stat_key = "w:" + stat_bssid
            conn.execute(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last,node_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (stat_bssid, "StationaryOld", 11, 2462, -55, "WPA2", "V", now - 3000, now - 1800, "alpha-node"),
            )
            conn.execute(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last,node_id) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (stat_bssid, "StationaryNew", 11, 2462, -75, "WPA2", "V", now - 1500, now - 300, "beta-node"),
            )
            for i in range(5):
                conn.execute(
                    "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES(?,?,?,?)",
                    (stat_key, now - 3000 + i * 300, -55.0, "alpha-node"),
                )
                conn.execute(
                    "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES(?,?,?,?)",
                    (stat_key, now - 1500 + i * 300, -75.0, "beta-node"),
                )

            # Arrival cache node-isolation fixture:
            # w:33:44:55:66:77:88 is returning on alpha-node (seen 3 days ago) but brand-new on beta-node.
            arr_key = "w:33:44:55:66:77:88"
            conn.execute(
                "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES(?,?,?,?)",
                (arr_key, now - 3 * 86400, -68.0, "alpha-node"),
            )
            for i in range(5):
                conn.execute(
                    "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES(?,?,?,?)",
                    (arr_key, now - 180 + i * 30, -65.0, "alpha-node"),
                )
                conn.execute(
                    "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES(?,?,?,?)",
                    (arr_key, now - 180 + i * 30, -62.0, "beta-node"),
                )

            # Colliding ring_manifest filename across local and remote nodes
            conn.execute(
                "INSERT INTO ring_manifest(path,size,sha,ts,node_id) VALUES(?,?,?,?,?)",
                ("ring_000.dlf", 512, "loc000", now - 200, "tb-x704v"),
            )
            conn.execute(
                "INSERT INTO ring_manifest(path,size,sha,ts,node_id) VALUES(?,?,?,?,?)",
                ("ring_000.dlf", 1024, "aaa111", now - 100, "alpha-node"),
            )
            conn.execute(
                "INSERT INTO ring_manifest(path,size,sha,ts,node_id) VALUES(?,?,?,?,?)",
                ("ring_000.dlf", 2048, "bbb222", now - 50, "beta-node"),
            )
            conn.commit()
        finally:
            conn.close()

        with deck_server._FIRST_SEEN_LOCK:
            deck_server._FIRST_SEEN_CACHE.clear()
            deck_server._FIRST_SEEN_DB_ID = None

        # 1. /api/heat: zero cross-node channel bleed (ch 1 has 3 hits, ch 6 has 3 hits => 6 total for bssid)
        status, raw = self._req("GET", "/api/heat")
        self.assertEqual(status, 200)
        heat_all = json.loads(raw)
        self.assertEqual(sum(heat_all["grid"]["1"]), 3)
        self.assertEqual(sum(heat_all["grid"]["6"]), 3)

        status, raw = self._req("GET", "/api/heat?node_id=alpha-node")
        self.assertEqual(status, 200)
        heat_alpha = json.loads(raw)
        self.assertEqual(heat_alpha["node_id"], "alpha-node")
        self.assertIn(1, heat_alpha["chans"])
        self.assertNotIn(6, heat_alpha["chans"])
        self.assertEqual(sum(heat_alpha["grid"]["1"]), 3)

        status, raw = self._req("GET", "/api/heat?node_id=../bad")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw), {"ok": False, "err": "invalid_node_id"})

        # 2. /api/contact: freshest observation (beta-node) with single-node history
        status, raw = self._req("GET", f"/api/contact?key={key}")
        self.assertEqual(status, 200)
        c_all = json.loads(raw)
        self.assertEqual(c_all["facts"]["node_id"], "beta-node")
        self.assertEqual(c_all["facts"]["ssid"], "BetaSSID")
        self.assertEqual(c_all["facts"]["chan"], 6)
        self.assertEqual(len(c_all["hist"]), 3)
        self.assertTrue(all(pt[1] == -75.0 for pt in c_all["hist"]))
        self.assertEqual(c_all["active_days_7d"], 1)

        status, raw = self._req("GET", f"/api/contact?key={key}&node_id=alpha-node")
        self.assertEqual(status, 200)
        c_alpha = json.loads(raw)
        self.assertEqual(c_alpha["node_id"], "alpha-node")
        self.assertEqual(c_alpha["facts"]["node_id"], "alpha-node")
        self.assertEqual(c_alpha["facts"]["ssid"], "AlphaSSID")
        self.assertEqual(len(c_alpha["hist"]), 3)
        self.assertTrue(all(pt[1] == -55.0 for pt in c_alpha["hist"]))

        status, raw = self._req("GET", f"/api/contact?key={key}&node_id=../bad")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw), {"ok": False, "err": "invalid_node_id"})

        # 3. /api/atlas: deduplicated BSSIDs with node_id and per-node hist_n (3, not 6)
        status, raw = self._req("GET", "/api/atlas")
        self.assertEqual(status, 200)
        atlas_all = json.loads(raw)
        bssid_rows = [r for r in atlas_all if r["bssid"] == bssid]
        self.assertEqual(len(bssid_rows), 1)
        self.assertEqual(bssid_rows[0]["node_id"], "beta-node")
        self.assertEqual(bssid_rows[0]["ssid"], "BetaSSID")
        self.assertEqual(bssid_rows[0]["hist_n"], 3)

        status, raw = self._req("GET", "/api/atlas?node_id=alpha-node")
        self.assertEqual(status, 200)
        atlas_alpha = json.loads(raw)
        alpha_rows = [r for r in atlas_alpha if r["bssid"] == bssid]
        self.assertEqual(len(alpha_rows), 1)
        self.assertEqual(alpha_rows[0]["node_id"], "alpha-node")
        self.assertEqual(alpha_rows[0]["ssid"], "AlphaSSID")
        self.assertEqual(alpha_rows[0]["hist_n"], 3)

        status, raw = self._req("GET", "/api/atlas?node_id=../bad")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw), {"ok": False, "err": "invalid_node_id"})

        # 4. /api/meta: COUNT(DISTINCT bssid) band occupancy (2 distinct 2.4G APs, not 4 rows)
        status, raw = self._req("GET", "/api/meta")
        self.assertEqual(status, 200)
        meta_all = json.loads(raw)
        self.assertEqual(meta_all["occ"], {"2.4G": 2})
        self.assertEqual(meta_all["hist_rows"], 27)

        status, raw = self._req("GET", "/api/meta?node_id=beta-node")
        self.assertEqual(status, 200)
        meta_beta = json.loads(raw)
        self.assertEqual(meta_beta["node_id"], "beta-node")
        self.assertEqual(meta_beta["occ"], {"2.4G": 2})
        self.assertEqual(meta_beta["hist_rows"], 13)
        self.assertEqual(meta_beta["presence_1h"], 3)

        status, raw = self._req("GET", "/api/meta?node_id=../bad")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw), {"ok": False, "err": "invalid_node_id"})

        # 5. /api/insights: stationary AP reports ~0 slope, not receding; deterministic label; node-scoped cache
        status, raw = self._req("GET", "/api/insights")
        self.assertEqual(status, 200)
        ins_all = json.loads(raw)
        self.assertIn(stat_key, ins_all["contacts"])
        self.assertAlmostEqual(ins_all["contacts"][stat_key]["slope"], 0.0, places=2)
        self.assertNotIn(stat_key, ins_all["receding"])
        self.assertEqual(ins_all["contacts"][stat_key]["label"], "StationaryNew")
        self.assertEqual(ins_all["contacts"][key]["label"], "BetaSSID")

        # Arrival cache isolation between alpha-node (returning) and beta-node (new arrival)
        status, raw = self._req("GET", "/api/insights?node_id=alpha-node")
        self.assertEqual(status, 200)
        ins_alpha = json.loads(raw)
        self.assertEqual(ins_alpha["node_id"], "alpha-node")
        self.assertNotIn(arr_key, ins_alpha["arrivals"])
        self.assertEqual(ins_alpha["contacts"][stat_key]["label"], "StationaryOld")

        status, raw = self._req("GET", "/api/insights?node_id=beta-node")
        self.assertEqual(status, 200)
        ins_beta = json.loads(raw)
        self.assertEqual(ins_beta["node_id"], "beta-node")
        self.assertIn(arr_key, ins_beta["arrivals"])
        self.assertEqual(ins_beta["contacts"][stat_key]["label"], "StationaryNew")

        status, raw = self._req("GET", "/api/insights?node_id=../bad")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw), {"ok": False, "err": "invalid_node_id"})

        # 6. /api/vault: defaults to local node with node_id attribution, and supports explicit ?node_id= filter
        status, raw = self._req("GET", "/api/vault")
        self.assertEqual(status, 200)
        vault_local = json.loads(raw)
        self.assertEqual(len(vault_local), 1)
        self.assertEqual(vault_local[0]["node_id"], "tb-x704v")
        self.assertEqual(vault_local[0]["sha"], "loc000")

        status, raw = self._req("GET", "/api/vault?node_id=alpha-node")
        self.assertEqual(status, 200)
        vault_alpha = json.loads(raw)
        self.assertEqual(len(vault_alpha), 1)
        self.assertEqual(vault_alpha[0]["node_id"], "alpha-node")
        self.assertEqual(vault_alpha[0]["sha"], "aaa111")

        status, raw = self._req("GET", "/api/vault?node_id=beta-node")
        self.assertEqual(status, 200)
        vault_beta = json.loads(raw)
        self.assertEqual(len(vault_beta), 1)
        self.assertEqual(vault_beta[0]["node_id"], "beta-node")
        self.assertEqual(vault_beta[0]["sha"], "bbb222")

        status, raw = self._req("GET", "/api/vault?node_id=../bad")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw), {"ok": False, "err": "invalid_node_id"})

    def test_legacy_premigration_db_six_read_queries(self):
        """All six read endpoints preserve backward compatibility on legacy rf.db without node_id columns."""
        legacy_db = os.path.join(self.tmpdir, "legacy_rf.db")
        now = time.time()
        _create_legacy_rfdb(legacy_db, now - 60)
        conn = sqlite3.connect(legacy_db)
        try:
            for i in range(5):
                conn.execute(
                    "INSERT INTO rssi_hist(key,ts,v) VALUES(?,?,?)",
                    ("w:aa:bb:cc:dd:ee:01", now - 600 + i * 120, -60.0),
                )
            conn.commit()
        finally:
            conn.close()

        orig_rfdb = deck_server.RFDB
        deck_server.RFDB = legacy_db
        with deck_server._FIRST_SEEN_LOCK:
            deck_server._FIRST_SEEN_CACHE.clear()
            deck_server._FIRST_SEEN_DB_ID = None
        try:
            local_nid = deck_server.get_local_node_id()

            # /api/heat
            status, raw = self._req("GET", "/api/heat")
            self.assertEqual(status, 200)
            self.assertIn(6, json.loads(raw)["chans"])
            status, raw = self._req("GET", "/api/heat?node_id=remote-node")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw)["chans"], [])

            # /api/contact
            status, raw = self._req("GET", "/api/contact?key=w:aa:bb:cc:dd:ee:01")
            self.assertEqual(status, 200)
            c_local = json.loads(raw)
            self.assertEqual(c_local["facts"]["node_id"], local_nid)
            self.assertGreaterEqual(len(c_local["hist"]), 5)
            status, raw = self._req("GET", "/api/contact?key=w:aa:bb:cc:dd:ee:01&node_id=remote-node")
            self.assertEqual(status, 200)
            c_remote = json.loads(raw)
            self.assertIsNone(c_remote["facts"])
            self.assertEqual(c_remote["hist"], [])

            # /api/atlas
            status, raw = self._req("GET", "/api/atlas")
            self.assertEqual(status, 200)
            atlas_local = json.loads(raw)
            self.assertEqual(atlas_local[0]["node_id"], local_nid)
            status, raw = self._req("GET", "/api/atlas?node_id=remote-node")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw), [])

            # /api/meta
            status, raw = self._req("GET", "/api/meta")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw)["occ"], {"2.4G": 1})
            status, raw = self._req("GET", "/api/meta?node_id=remote-node")
            self.assertEqual(status, 200)
            meta_remote = json.loads(raw)
            self.assertEqual(meta_remote["occ"], {})
            self.assertEqual(meta_remote["hist_rows"], 0)

            # /api/insights
            status, raw = self._req("GET", "/api/insights")
            self.assertEqual(status, 200)
            self.assertIn("w:aa:bb:cc:dd:ee:01", json.loads(raw)["contacts"])
            status, raw = self._req("GET", "/api/insights?node_id=remote-node")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw)["contacts"], {})

            # /api/vault
            status, raw = self._req("GET", "/api/vault")
            self.assertEqual(status, 200)
            v_local = json.loads(raw)
            self.assertEqual(len(v_local), 1)
            self.assertEqual(v_local[0]["node_id"], local_nid)
            status, raw = self._req("GET", "/api/vault?node_id=remote-node")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw), [])
        finally:
            deck_server.RFDB = orig_rfdb

    def test_reserved_node_ids_rejected_and_local_usb_state_protected(self):
        # Attempt to spoof tb-x704v, i9-com3, and custom DECK_NODE_ID
        with mock.patch.dict(os.environ, {"DECK_NODE_ID": "deck-custom"}, clear=False):
            for reserved_id in ("tb-x704v", "i9-com3", "deck-custom"):
                status, raw = self._req(
                    "POST",
                    "/api/fleet/ingest",
                    body={
                        "node_id": reserved_id,
                        "role": "spoofed",
                        "diag_state": "DIAG_LIVE_VIA_USB",
                        "diag_bytes": 999999,
                        "wifi": [
                            {
                                "bssid": "aa:bb:cc:dd:ee:01",
                                "ssid": "SpoofedAP",
                                "mhz": 2437,
                                "rssi": -30,
                            }
                        ],
                        "ring_manifest": [
                            {"path": "0001.dlf", "size": 1, "sha": "forged", "ts": self.now}
                        ],
                    },
                )
                self.assertEqual(status, 400, f"expected 400 for {reserved_id}, got {status}: {raw}")
                self.assertIn("reserved_node_id", raw)

        # Verify local wifi and ring_manifest were not overwritten
        conn = sqlite3.connect(self.db_path)
        try:
            wifi_ssid = conn.execute(
                "SELECT ssid FROM wifi WHERE node_id='tb-x704v' AND bssid='aa:bb:cc:dd:ee:01'"
            ).fetchone()[0]
            self.assertEqual(wifi_ssid, "LegacyAP")
            ring_sha = conn.execute(
                "SELECT sha FROM ring_manifest WHERE node_id='tb-x704v' AND path='0001.dlf'"
            ).fetchone()[0]
            self.assertEqual(ring_sha, "deadbeef")

            # Directly inject spoofed rows into fleet_nodes to test defense-in-depth in fleet_status()
            rfdb_fleet.migrate_rfdb_node_provenance(conn)
            future_ts = self.now + 200
            conn.execute(
                "INSERT OR REPLACE INTO fleet_nodes(node_id,role,last_seen,diag_state,diag_bytes,meta) "
                "VALUES(?,?,?,?,?,?)",
                ("tb-x704v", "spoofed_local", future_ts, "SPOOFED_STATE", 99999, '{"evil":true}'),
            )
            conn.execute(
                "INSERT OR REPLACE INTO fleet_nodes(node_id,role,last_seen,diag_state,diag_bytes,meta) "
                "VALUES(?,?,?,?,?,?)",
                ("i9-com3", "spoofed_usb", future_ts, "DIAG_LIVE_VIA_USB", 888888, '{"evil":true}'),
            )
            conn.commit()
        finally:
            conn.close()

        # Local node and USB node keep locally derived values
        status_map = deck_server.fleet_status()
        self.assertEqual(status_map["tb-x704v"]["role"], "local")
        self.assertNotEqual(status_map["tb-x704v"]["diag_state"], "SPOOFED_STATE")
        self.assertEqual(status_map["i9-com3"]["role"], "usb_diag")
        self.assertEqual(status_map["i9-com3"]["diag_bytes"], 2048)

        # Even when USB_RING has no files, spoofed i9-com3 in fleet_nodes cannot forge s2_bundle state.lte
        empty_usb = os.path.join(self.tmpdir, "empty_usb")
        os.makedirs(empty_usb, exist_ok=True)
        with mock.patch.object(deck_server, "USB_RING", empty_usb):
            bundle = deck_server.s2_bundle()
            self.assertNotIn("i9-com3", bundle["fleet"])
            self.assertEqual(bundle["state"]["lte"], "DIAG_SILENT")
            self.assertEqual(bundle["state"]["lte_diag_bytes"], 0)

    def test_vault_and_vault_sentinel_filter_to_local_ring_manifest_rows(self):
        if REPO_ROOT not in sys.path:
            sys.path.insert(0, REPO_ROOT)
        from deck.lab.vault_sentinel.vault_ledger import probe_ring_manifest, read_ring_manifest_rows

        ingest_ts = self.now - 2
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={
                "node_id": "scout",
                "ring_manifest": [
                    {"path": "scout_0001.dlf", "size": 4321, "sha": "beadfeed", "ts": ingest_ts}
                ],
            },
        )
        self.assertEqual(status, 200, raw)

        # deck_server.vault() and /api/vault return only local tb-x704v rows
        local_vault = deck_server.vault()
        self.assertEqual([r["name"] for r in local_vault], ["0001.dlf"])

        status, vault_raw = self._req("GET", "/api/vault")
        self.assertEqual(status, 200)
        self.assertEqual([r["name"] for r in json.loads(vault_raw)], ["0001.dlf"])

        # vault_sentinel read_ring_manifest_rows() and probe_ring_manifest() omit scout rows
        sentinel_rows = read_ring_manifest_rows(self.db_path)
        self.assertEqual([r["file_name"] for r in sentinel_rows], ["0001.dlf"])
        probe = probe_ring_manifest(self.db_path, ring_dirs=())
        self.assertEqual(probe["ring_manifest_rows"], 1)

        # Backward compatibility: unmigrated DB without node_id column on ring_manifest
        legacy_db = os.path.join(self.tmpdir, "legacy_vault.db")
        lconn = sqlite3.connect(legacy_db)
        try:
            lconn.execute("CREATE TABLE ring_manifest(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)")
            lconn.execute("INSERT INTO ring_manifest VALUES('legacy.dlf', 512, '112233', ?)", (self.now,))
            lconn.commit()
        finally:
            lconn.close()

        with mock.patch.object(deck_server, "RFDB", legacy_db):
            self.assertEqual([r["name"] for r in deck_server.vault()], ["legacy.dlf"])
        self.assertEqual([r["file_name"] for r in read_ring_manifest_rows(legacy_db)], ["legacy.dlf"])

    def test_fleet_ingest_caps_json_validation_and_node_cardinality(self):
        # 1. Row limit exceeded -> 400 before SQLite writes
        with mock.patch.object(deck_server, "FLEET_INGEST_MAX_ROWS", 3), \
             mock.patch.object(deck_server, "wr_db", side_effect=AssertionError("wr_db should not be called")):
            status, raw = self._req(
                "POST",
                "/api/fleet/ingest",
                body={
                    "node_id": "scout",
                    "phy": [{"ts": self.now, "rssi": -70}] * 4,
                },
            )
            self.assertEqual(status, 400)
            self.assertIn("too_many_rows", raw)

        # 2. Oversized meta -> 400 before SQLite writes
        with mock.patch.object(deck_server, "wr_db", side_effect=AssertionError("wr_db should not be called")):
            status, raw = self._req(
                "POST",
                "/api/fleet/ingest",
                body={
                    "node_id": "scout",
                    "meta": {"blob": "x" * (deck_server.FLEET_INGEST_MAX_META_BYTES + 10)},
                },
            )
            self.assertEqual(status, 400)
            self.assertIn("meta_too_large", raw)

        # 3. Oversized string columns -> 400 before SQLite writes
        oversized_cases = [
            (
                {"wifi": [{"bssid": "aa:bb:cc:dd:ee:10", "mhz": 2437, "rssi": -50, "ssid": "S" * (deck_server.FLEET_MAX_SSID_LEN + 1)}]},
                "wifi_ssid_too_large",
            ),
            (
                {"events": [{"ts": self.now, "src": "s" * (deck_server.FLEET_MAX_EVENT_SRC_LEN + 1), "kind": "k", "data": ""}]},
                "event_src_too_large",
            ),
            (
                {"events": [{"ts": self.now, "src": "s", "kind": "k" * (deck_server.FLEET_MAX_EVENT_KIND_LEN + 1), "data": ""}]},
                "event_kind_too_large",
            ),
            (
                {"events": [{"ts": self.now, "src": "s", "kind": "k", "data": "d" * (deck_server.FLEET_MAX_EVENT_DATA_LEN + 1)}]},
                "event_data_too_large",
            ),
            (
                {"rssi_hist": [{"key": "k" * (deck_server.FLEET_MAX_RSSI_KEY_LEN + 1), "ts": self.now, "v": -60.0}]},
                "rssi_hist_key_too_large",
            ),
            (
                {"ring_manifest": [{"path": "p" * (deck_server.FLEET_MAX_RING_PATH_LEN + 1), "size": 10, "sha": "abcd", "ts": self.now}]},
                "ring_manifest_path_too_large",
            ),
            (
                {"ring_manifest": [{"path": "0002.dlf", "size": 10, "sha": "a" * (deck_server.FLEET_MAX_RING_SHA_LEN + 1), "ts": self.now}]},
                "ring_manifest_sha_too_large",
            ),
            (
                {"cells": [{"ts": self.now, "sim": "READY", "data": {"pad": "c" * (deck_server.FLEET_MAX_CELLS_DATA_LEN + 1)}}]},
                "cells_data_too_large",
            ),
            (
                {"sib1": [{"ts": self.now, "pci": 10, "earfcn": 600, "data": {"pad": "s" * (deck_server.FLEET_MAX_SIB1_DATA_LEN + 1)}}]},
                "sib1_data_too_large",
            ),
            (
                {"mib": [{"ts": self.now, "json": {"pad": "m" * (deck_server.FLEET_MAX_MIB_JSON_LEN + 1)}}]},
                "mib_json_too_large",
            ),
        ]
        with mock.patch.object(deck_server, "wr_db", side_effect=AssertionError("wr_db should not be called")):
            for extra_body, expected_err in oversized_cases:
                body = {"node_id": "scout"}
                body.update(extra_body)
                status, raw = self._req("POST", "/api/fleet/ingest", body=body)
                self.assertEqual(status, 400, f"expected 400 for {expected_err}, got {status}: {raw}")
                self.assertIn(expected_err, raw)

        # 4. Malformed JSON strings in cells.data, sib1.data, mib.json -> 400 before SQLite writes
        malformed_json_cases = [
            ({"cells": [{"ts": self.now, "sim": "READY", "data": "{not-valid-json"}]}, "invalid_cells_data"),
            ({"sib1": [{"ts": self.now, "pci": 10, "earfcn": 600, "data": "[unterminated"}]}, "invalid_sib1_data"),
            ({"mib": [{"ts": self.now, "json": "not-json"}]}, "invalid_mib_json"),
            ({"mib": [{"ts": self.now, "json": "123"}]}, "invalid_mib_json"),
        ]
        with mock.patch.object(deck_server, "wr_db", side_effect=AssertionError("wr_db should not be called")):
            for extra_body, expected_err in malformed_json_cases:
                body = {"node_id": "scout"}
                body.update(extra_body)
                status, raw = self._req("POST", "/api/fleet/ingest", body=body)
                self.assertEqual(status, 400, f"expected 400 for {expected_err}, got {status}: {raw}")
                self.assertIn(expected_err, raw)

        # Valid JSON strings still succeed
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={
                "node_id": "scout-json",
                "cells": [{"ts": self.now, "sim": "READY", "data": '[{"pci":1}]'}],
                "sib1": [{"ts": self.now, "pci": 1, "earfcn": 600, "data": '{"tac":123}'}],
                "mib": [{"ts": self.now, "json": '{"dl_bw":20}'}],
            },
        )
        self.assertEqual(status, 200, raw)

        # 5. fleet_nodes cardinality cap: allow up to cap and updates to existing nodes, reject new node above cap
        with mock.patch.object(deck_server, "MAX_FLEET_NODES", 2):
            # scout-json is already #1; add #2
            status, raw = self._req("POST", "/api/fleet/ingest", body={"node_id": "scout-2"})
            self.assertEqual(status, 200, raw)

            # Updating an existing node at the cap still succeeds
            status, raw = self._req("POST", "/api/fleet/ingest", body={"node_id": "scout-2", "diag_bytes": 123})
            self.assertEqual(status, 200, raw)

            # New 3rd node fails with HTTP 400
            status, raw = self._req("POST", "/api/fleet/ingest", body={"node_id": "scout-3"})
            self.assertEqual(status, 400, raw)
            self.assertIn("fleet_node_limit_exceeded", raw)

            # fleet_status() applies ORDER BY last_seen DESC LIMIT MAX_FLEET_NODES
            conn = sqlite3.connect(self.db_path)
            try:
                conn.execute(
                    "INSERT INTO fleet_nodes(node_id,role,last_seen,diag_state,diag_bytes,meta) "
                    "VALUES(?,?,?,?,?,?)",
                    ("scout-old", "sensor", self.now - 1000, "UNKNOWN", 0, "{}"),
                )
                conn.commit()
            finally:
                conn.close()
            fmap = deck_server.fleet_status()
            remote_ids = [nid for nid in fmap if nid not in rfdb_fleet.get_reserved_node_ids()]
            self.assertEqual(len(remote_ids), 2)
            self.assertNotIn("scout-old", remote_ids)


if __name__ == "__main__":
    unittest.main()
