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

        # Stage 2 cache was invalidated and now includes scout in fleet + consolidated wifi row
        status, s2_after_raw = self._req("GET", "/api/stage2")
        self.assertEqual(status, 200)
        s2_after = json.loads(s2_after_raw)
        self.assertIn("scout", s2_after["fleet"])
        self.assertEqual(len(s2_after["wifi"]), 1)
        self.assertEqual(s2_after["wifi"][0]["node_id"], "scout")

        # Node-scoped /api/stage2?node_id=scout
        status, s2_scout_raw = self._req("GET", "/api/stage2?node_id=scout")
        self.assertEqual(status, 200)
        s2_scout = json.loads(s2_scout_raw)
        self.assertEqual(s2_scout["node_id"], "scout")
        self.assertEqual(len(s2_scout["wifi"]), 1)
        self.assertEqual(s2_scout["wifi"][0]["node_id"], "scout")
        self.assertEqual(s2_scout["gnss_n"], 1)

        # /api/wifi (consolidated vs filtered)
        status, wifi_all = self._req("GET", "/api/wifi")
        self.assertEqual(status, 200)
        wifi_all_rows = json.loads(wifi_all)
        self.assertEqual(len(wifi_all_rows), 1)
        self.assertEqual(wifi_all_rows[0]["node_id"], "scout")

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

    def test_multinode_consolidation_and_optional_node_scoping(self):
        """Verify stationary multi-node emitter consolidation and ?node_id= scoping across all endpoints."""
        now = time.time()
        bssid = "aa:bb:cc:dd:ee:01"
        key = "w:" + bssid

        # Reset DB tables with exact two-node stationary emitter scenario:
        # - tb-x704v: HomeNet, ch 6 (2437 MHz), 10 samples at -55.0 dBm over 50m (last = now - 10)
        # - remote-01: empty SSID, ch 11 (2462 MHz), 5 samples at -65.0 dBm over 20m (last = now - 2)
        c = sqlite3.connect(self.db_path)
        try:
            for tbl in ("wifi", "rssi_hist", "events", "cells", "notes", "watch"):
                c.execute(f"DELETE FROM {tbl}")
            c.execute(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last,node_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (bssid, "HomeNet", 6, 2437, -55, "WPA2", "VendorA", now - 3000, now - 10, "tb-x704v"),
            )
            c.execute(
                "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last,node_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (bssid, "", 11, 2462, -65, "WPA2", "VendorA", now - 1200, now - 2, "remote-01"),
            )
            # 10 stationary samples on tb-x704v (-55.0 dBm, spread over 50 min)
            for i in range(10):
                ts = now - 3000 + i * 332.0
                if i == 9:
                    ts = now - 10.0
                c.execute("INSERT INTO rssi_hist(key,ts,v,node_id) VALUES (?,?,?,?)", (key, ts, -55.0, "tb-x704v"))
            # 5 stationary samples on remote-01 (-65.0 dBm, spread over 20 min)
            for i in range(5):
                ts = now - 1200 + i * 299.5
                if i == 4:
                    ts = now - 2.0
                c.execute("INSERT INTO rssi_hist(key,ts,v,node_id) VALUES (?,?,?,?)", (key, ts, -65.0, "remote-01"))
            c.commit()
        finally:
            c.close()
        deck_server.invalidate_s2_cache()
        with deck_server._FIRST_SEEN_LOCK:
            deck_server._FIRST_SEEN_CACHE.clear()

        # 1. /api/insights unfiltered: slope == 0.0, omitted from receding/approaching, label == HomeNet, non-inflated n
        status, raw = self._req("GET", "/api/insights")
        self.assertEqual(status, 200)
        ins = json.loads(raw)
        self.assertIn(key, ins["contacts"])
        entry = ins["contacts"][key]
        self.assertEqual(entry["slope"], 0.0)
        self.assertNotIn(key, ins["receding"])
        self.assertNotIn(key, ins["approaching"])
        self.assertEqual(entry["label"], "HomeNet")
        self.assertEqual(entry["n"], 5)  # primary node remote-01 (fresher last), not 15
        self.assertEqual(entry["node_id"], "remote-01")
        # 24h hours buckets merged without double-counting (sum <= 10, not 15)
        self.assertLessEqual(sum(entry["hours"]), 10)

        # /api/insights?node_id=tb-x704v and ?node_id=remote-01
        status, raw_local = self._req("GET", "/api/insights?node_id=tb-x704v")
        self.assertEqual(status, 200)
        ins_local = json.loads(raw_local)
        self.assertEqual(ins_local["node_id"], "tb-x704v")
        self.assertEqual(ins_local["contacts"][key]["n"], 10)
        self.assertEqual(ins_local["contacts"][key]["last_rssi"], -55.0)
        self.assertEqual(ins_local["contacts"][key]["slope"], 0.0)
        self.assertEqual(ins_local["contacts"][key]["label"], "HomeNet")

        status, raw_rem = self._req("GET", "/api/insights?node_id=remote-01")
        self.assertEqual(status, 200)
        ins_rem = json.loads(raw_rem)
        self.assertEqual(ins_rem["node_id"], "remote-01")
        self.assertEqual(ins_rem["contacts"][key]["n"], 5)
        self.assertEqual(ins_rem["contacts"][key]["last_rssi"], -65.0)
        self.assertEqual(ins_rem["contacts"][key]["slope"], 0.0)
        self.assertEqual(ins_rem["contacts"][key]["label"], "<hidden>")

        # 2. _FIRST_SEEN_CACHE keyed by (node_id or "*", key): arrival on remote-01 does not collide with fleet-wide
        arr_key = "w:11:22:33:44:55:66"
        c = sqlite3.connect(self.db_path)
        try:
            # tb-x704v saw arr_key 2 days ago (not a new arrival fleet-wide)
            c.execute("INSERT INTO rssi_hist(key,ts,v,node_id) VALUES (?,?,?,?)", (arr_key, now - 2 * 86400, -70.0, "tb-x704v"))
            # remote-01 saw arr_key for the first time 3 minutes ago (5 samples) -> new arrival for remote-01 only
            for i in range(5):
                c.execute("INSERT INTO rssi_hist(key,ts,v,node_id) VALUES (?,?,?,?)", (arr_key, now - 180 + i * 30, -68.0, "remote-01"))
            c.commit()
        finally:
            c.close()

        status, raw_all_arr = self._req("GET", "/api/insights")
        self.assertEqual(status, 200)
        self.assertNotIn(arr_key, json.loads(raw_all_arr)["arrivals"])

        status, raw_rem_arr = self._req("GET", "/api/insights?node_id=remote-01")
        self.assertEqual(status, 200)
        self.assertIn(arr_key, json.loads(raw_rem_arr)["arrivals"])

        # Re-check fleet-wide to verify remote-01 did not overwrite ("*", arr_key)
        status, raw_all_arr2 = self._req("GET", "/api/insights")
        self.assertEqual(status, 200)
        self.assertNotIn(arr_key, json.loads(raw_all_arr2)["arrivals"])

        # 3. /api/contact?key=w:<bssid> returns freshest row, node_id + nodes_seen, and single-node hist
        status, raw_c = self._req("GET", f"/api/contact?key={key}")
        self.assertEqual(status, 200)
        contact = json.loads(raw_c)
        self.assertEqual(contact["facts"]["node_id"], "remote-01")
        self.assertEqual(contact["facts"]["nodes_seen"], ["remote-01", "tb-x704v"])
        self.assertEqual(len(contact["hist"]), 5)
        self.assertTrue(all(pt[1] == -65.0 for pt in contact["hist"]))

        status, raw_c_local = self._req("GET", f"/api/contact?key={key}&node_id=tb-x704v")
        self.assertEqual(status, 200)
        contact_local = json.loads(raw_c_local)
        self.assertEqual(contact_local["node_id"], "tb-x704v")
        self.assertEqual(contact_local["facts"]["node_id"], "tb-x704v")
        self.assertEqual(contact_local["facts"]["ssid"], "HomeNet")
        self.assertEqual(len(contact_local["hist"]), 10)
        self.assertTrue(all(pt[1] == -55.0 for pt in contact_local["hist"]))

        # 4. /api/meta reports 1 emitter on 2.4G (COUNT(DISTINCT bssid)) and scopes by node_id
        status, raw_meta = self._req("GET", "/api/meta")
        self.assertEqual(status, 200)
        meta = json.loads(raw_meta)
        self.assertEqual(meta["occ"], {"2.4G": 1})

        status, raw_meta_rem = self._req("GET", "/api/meta?node_id=remote-01")
        self.assertEqual(status, 200)
        meta_rem = json.loads(raw_meta_rem)
        self.assertEqual(meta_rem["node_id"], "remote-01")
        self.assertEqual(meta_rem["occ"], {"2.4G": 1})
        self.assertEqual(meta_rem["hist_rows"], 10)  # 5 for bssid + 5 for arr_key

        # 5. /api/heat joins on node_id -> no cross-channel bleed between ch 6 and ch 11
        status, raw_heat = self._req("GET", "/api/heat")
        self.assertEqual(status, 200)
        heat_doc = json.loads(raw_heat)
        self.assertEqual(heat_doc["chans"], [6, 11])
        # ch 11 only has remote-01's 5 samples over 20m (<= 5 active 5-min buckets),
        # whereas ch 6 has tb-x704v's 10 samples over 50m (more active buckets).
        ch6_active = sum(1 for v in heat_doc["grid"]["6"] if v > 0)
        ch11_active = sum(1 for v in heat_doc["grid"]["11"] if v > 0)
        self.assertGreater(ch6_active, ch11_active)

        status, raw_heat_local = self._req("GET", "/api/heat?node_id=tb-x704v")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw_heat_local)["chans"], [6])

        status, raw_heat_rem = self._req("GET", "/api/heat?node_id=remote-01")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw_heat_rem)["chans"], [11])

        # 6. /api/atlas consolidated without duplicates or pooled hist_n, and ?node_id= scoped
        status, raw_atlas = self._req("GET", "/api/atlas")
        self.assertEqual(status, 200)
        atlas_rows = json.loads(raw_atlas)
        self.assertEqual(len(atlas_rows), 1)
        self.assertEqual(atlas_rows[0]["bssid"], bssid)
        self.assertEqual(atlas_rows[0]["ssid"], "HomeNet")
        self.assertEqual(atlas_rows[0]["node_id"], "remote-01")
        self.assertEqual(atlas_rows[0]["hist_n"], 5)

        status, raw_atlas_local = self._req("GET", "/api/atlas?node_id=tb-x704v")
        self.assertEqual(status, 200)
        atlas_local = json.loads(raw_atlas_local)
        self.assertEqual(len(atlas_local), 1)
        self.assertEqual(atlas_local[0]["node_id"], "tb-x704v")
        self.assertEqual(atlas_local[0]["hist_n"], 10)

        # 7. /api/field consolidated without SSID clobbering or cross-node RSSI interleaving
        status, raw_field = self._req("GET", "/api/field")
        self.assertEqual(status, 200)
        field_doc = json.loads(raw_field)
        self.assertEqual(len(field_doc["keys"]), 1)
        fkey = field_doc["keys"][0]
        self.assertEqual(fkey["k"], key)
        self.assertEqual(fkey["label"], "HomeNet")
        # Non-space chars should all encode -65 dBm (remote-01 primary), never -55 dBm
        non_space = set(ch for ch in fkey["row"] if ch != " ")
        self.assertEqual(non_space, {chr(-65 + 143)})

        status, raw_field_local = self._req("GET", "/api/field?node_id=tb-x704v")
        self.assertEqual(status, 200)
        field_local = json.loads(raw_field_local)
        self.assertEqual(field_local["node_id"], "tb-x704v")
        self.assertEqual(len(field_local["keys"]), 1)
        self.assertEqual(set(ch for ch in field_local["keys"][0]["row"] if ch != " "), {chr(-55 + 143)})

        # 8. /api/hists unfiltered returns single-node non-interleaved trace (both 40m and 360m)
        for mins in (40, 360):
            status, raw_hists = self._req("GET", f"/api/hists?mins={mins}")
            self.assertEqual(status, 200)
            hists_doc = json.loads(raw_hists)
            self.assertIn(key, hists_doc)
            self.assertTrue(all(pt[1] == -65.0 for pt in hists_doc[key]))

        # 9. Invalid ?node_id= rejected with HTTP 400 on all telemetry read endpoints
        for endpoint in (
            "/api/insights?node_id=../etc",
            f"/api/contact?key={key}&node_id=../etc",
            "/api/meta?node_id=../etc",
            "/api/heat?node_id=../etc",
            "/api/atlas?node_id=../etc",
            "/api/field?node_id=../etc",
        ):
            status, err_body = self._req("GET", endpoint)
            self.assertEqual(status, 400, f"Expected 400 for {endpoint}, got {status}: {err_body}")
            self.assertIn("invalid_node_id", err_body)

    def test_legacy_db_without_node_id_columns_continues_working(self):
        """Legacy rf.db without node_id columns must still serve all read endpoints."""
        legacy_db = os.path.join(self.tmpdir, "legacy_only.db")
        now = time.time()
        _create_legacy_rfdb(legacy_db, now)
        # Add 3 rssi_hist samples so insights_bundle and field_bundle emit the contact
        c = sqlite3.connect(legacy_db)
        try:
            for i in range(4):
                c.execute(
                    "INSERT INTO rssi_hist VALUES(?,?,?)",
                    ("w:aa:bb:cc:dd:ee:01", now - 600 + i * 120, -62.0),
                )
            c.commit()
        finally:
            c.close()

        orig_rfdb = deck_server.RFDB
        deck_server.RFDB = legacy_db
        deck_server.invalidate_s2_cache()
        try:
            for endpoint in (
                "/api/insights",
                "/api/contact?key=w:aa:bb:cc:dd:ee:01",
                "/api/meta",
                "/api/heat",
                "/api/atlas",
                "/api/field",
                "/api/hists?mins=40",
                "/api/hists?mins=360",
                "/api/wifi",
                "/api/stage2",
            ):
                status, body = self._req("GET", endpoint)
                self.assertEqual(status, 200, f"Legacy DB failed on {endpoint}: {status} {body}")
                self.assertTrue(json.loads(body) is not None)
        finally:
            deck_server.RFDB = orig_rfdb
            deck_server.invalidate_s2_cache()


class TestWatchdogMultiNodeWifiLast(unittest.TestCase):
    def test_watchdog_uses_max_last_across_fleet_nodes(self):
        import rf_watchdog  # noqa: E402

        tmpdir = tempfile.mkdtemp(prefix="ghost_deck_wd_multinode_")
        try:
            db_path = os.path.join(tmpdir, "rf.db")
            state_path = os.path.join(tmpdir, "state.json")
            lte_state_path = os.path.join(tmpdir, "lte_state.json")
            base_path = os.path.join(tmpdir, "base.json")
            alerts_path = os.path.join(tmpdir, "alerts.json")
            reset_path = os.path.join(tmpdir, "reset.flag")
            now = time.time()
            bssid = "aa:bb:cc:dd:ee:01"

            c = sqlite3.connect(db_path)
            c.executescript(
                """
                CREATE TABLE wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,
                  cipher TEXT,vendor TEXT,first REAL,last REAL,node_id TEXT NOT NULL DEFAULT 'tb-x704v',
                  PRIMARY KEY(node_id,bssid));
                CREATE TABLE events(ts REAL,src TEXT,kind TEXT,data TEXT);
                CREATE TABLE watch(key TEXT PRIMARY KEY,ts REAL);
                """
            )
            # Insert fresher row FIRST (a-node) and stale row SECOND (z-node) so dict overwrite would pick stale row
            c.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?,?)",
                (bssid, "HomeNet", 6, 2437, -55, "WPA2", "V", now - 3600, now - 5, "a-node"),
            )
            c.execute(
                "INSERT INTO wifi VALUES(?,?,?,?,?,?,?,?,?,?)",
                (bssid, "HomeNet", 6, 2437, -70, "WPA2", "V", now - 7200, now - 4000, "z-node"),
            )
            c.execute("INSERT INTO watch VALUES(?,?)", ("w:" + bssid, now - 7200))
            c.commit()
            c.close()

            with open(state_path, "w") as f:
                json.dump({}, f)
            with open(lte_state_path, "w") as f:
                json.dump({"cells": []}, f)

            base = {
                "bssids": {bssid: {"ssid": "HomeNet", "first": now - 7200}},
                "ssid_bss": {"HomeNet": {bssid: 2437}},
                "watch_state": {"w:" + bssid: {"last": now - 4000}},
            }
            alerts = []
            with mock.patch.object(rf_watchdog, "DB", db_path), \
                 mock.patch.object(rf_watchdog, "STATE", state_path), \
                 mock.patch.object(rf_watchdog, "LTE_STATE", lte_state_path), \
                 mock.patch.object(rf_watchdog, "BASE", base_path), \
                 mock.patch.object(rf_watchdog, "OUT", alerts_path), \
                 mock.patch.object(rf_watchdog, "WD_RESET", reset_path), \
                 mock.patch.dict(rf_watchdog.ALERT_T, {}, clear=True):
                next_base, next_alerts, _ = rf_watchdog.run_cycle(base, alerts, False)

            watch_alerts = [a for a in next_alerts if a.get("rule") == "WATCHLIST_SEEN"]
            self.assertEqual(len(watch_alerts), 1)
            self.assertAlmostEqual(next_base["watch_state"]["w:" + bssid]["last"], now - 5, places=1)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestIndexHtmlWifiDeduplication(unittest.TestCase):
    def test_norm_contacts_and_render_wifi_deduplicate_raw_multinode_rows(self):
        from playwright.sync_api import sync_playwright  # noqa: E402
        import http.server
        import socketserver

        class _Quiet(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=DECK_DIR, **kwargs)

            def log_message(self, fmt, *args):
                pass

        class _Server(socketserver.TCPServer):
            allow_reuse_address = True

        httpd = _Server(("127.0.0.1", 0), _Quiet)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                page.route("**/api/**", lambda route: route.fulfill(status=200, content_type="application/json", body="{}"))
                page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded")
                res = page.evaluate("""() => {
                    var nowS = Date.now() / 1000;
                    M = {
                        state: {wifi_src: "wpa_ctrl", lte_cells: []},
                        wifi: [
                            {bssid: "aa:bb:cc:dd:ee:01", ssid: "", chan: 11, mhz: 2462, rssi: -65, cipher: "WPA2", first: nowS - 1200, last: nowS - 2, node_id: "remote-01"},
                            {bssid: "aa:bb:cc:dd:ee:01", ssid: "HomeNet", chan: 6, mhz: 2437, rssi: -55, cipher: "WPA2", first: nowS - 3000, last: nowS - 10, node_id: "tb-x704v"}
                        ]
                    };
                    var cons = normContacts();
                    reconcileCb(cons, nowS);
                    renderWifi();
                    var poolKeys = Object.keys(_cbPool || {});
                    var wifiRows = document.querySelectorAll("#wifiRows .row").length;
                    var hdr = (document.querySelector("#v-wifi .h2 .r") || {}).textContent || "";
                    return {
                        consLen: cons.length,
                        consId: cons[0] ? cons[0].id : null,
                        consSig: cons[0] ? cons[0].sig : null,
                        poolKeys: poolKeys,
                        wifiRows: wifiRows,
                        hdr: hdr
                    };
                }""")
                browser.close()
            self.assertEqual(res["consLen"], 1)
            self.assertEqual(res["consId"], "HomeNet")
            self.assertEqual(res["consSig"], -65)
            self.assertEqual(res["poolKeys"], ["W:aa:bb:cc:dd:ee:01"])
            self.assertFalse(any("#" in k for k in res["poolKeys"]))
            self.assertEqual(res["wifiRows"], 1)
            self.assertIn("1 BSS observed", res["hdr"])
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
