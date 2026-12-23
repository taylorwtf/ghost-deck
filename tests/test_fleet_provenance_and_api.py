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

    def test_legacy_usb_manifest_migration_and_reseal_idempotency(self):
        now = 1_750_000_000.0
        _create_legacy_rfdb(self.db_path, now)
        # Add legacy usb__* and single-underscore usb_x* rows before migration
        raw_conn = sqlite3.connect(self.db_path)
        try:
            raw_conn.execute(
                "INSERT INTO ring_manifest VALUES(?,?,?,?)",
                ("usb__0001.dlf", 128, "oldusbsha", now - 20),
            )
            raw_conn.execute(
                "INSERT INTO ring_manifest VALUES(?,?,?,?)",
                ("usb_x0001.dlf", 256, "singleunderscore", now - 15),
            )
            raw_conn.commit()
        finally:
            raw_conn.close()

        conn = rf_collector.db_init()
        try:
            rows = sorted(
                conn.execute(
                    "SELECT node_id, path, size, sha FROM ring_manifest"
                ).fetchall()
            )
            self.assertEqual(
                rows,
                [
                    ("i9-com3", "usb__0001.dlf", 128, "oldusbsha"),
                    ("tb-x704v", "0001.dlf", 4096, "deadbeef"),
                    ("tb-x704v", "usb_x0001.dlf", 256, "singleunderscore"),
                ],
            )
        finally:
            conn.close()

        # Re-sealing the migrated usb__0001.dlf file must update the single i9-com3 row without duplicates
        usb_ring = os.path.join(self.tmpdir, "usb_ring")
        loc_ring = os.path.join(self.tmpdir, "ring")
        os.makedirs(usb_ring, exist_ok=True)
        os.makedirs(loc_ring, exist_ok=True)
        base_q = ((int(now) - lte_decode.QC_EPOCH) * 50) << 20
        new_pkt = _dlf_packet(lte_decode.LOG_PHY_SERING, _phy_body(-82), base_q) * 3
        with open(os.path.join(usb_ring, "0001.dlf"), "wb") as fh:
            fh.write(new_pkt)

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
             mock.patch.multiple(lte_decode, **lte_patches):
            lte_decode.decode_once()

        check_conn = sqlite3.connect(self.db_path)
        try:
            usb_rows = check_conn.execute(
                "SELECT node_id, path, size FROM ring_manifest WHERE path='usb__0001.dlf'"
            ).fetchall()
            self.assertEqual(usb_rows, [("i9-com3", "usb__0001.dlf", len(new_pkt))])
        finally:
            check_conn.close()

    def test_legacy_ring_manifest_with_existing_node_id_preserves_nonempty_and_sets_usb(self):
        now = 1_750_000_000.0
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        try:
            conn.execute(
                "CREATE TABLE ring_manifest("
                "path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL, node_id TEXT)"
            )
            conn.executemany(
                "INSERT INTO ring_manifest VALUES(?,?,?,?,?)",
                [
                    ("usb__empty.dlf", 10, "s1", now, ""),
                    ("usb__null.dlf", 20, "s2", now, None),
                    ("usb__scout.dlf", 30, "s3", now, "scout"),
                    ("local_empty.dlf", 40, "s4", now, ""),
                ],
            )
            rfdb_fleet.migrate_rfdb_node_provenance(conn, default_node_id="tb-x704v")
            rows = sorted(
                conn.execute("SELECT node_id, path FROM ring_manifest").fetchall()
            )
            self.assertEqual(
                rows,
                [
                    ("i9-com3", "usb__empty.dlf"),
                    ("i9-com3", "usb__null.dlf"),
                    ("scout", "usb__scout.dlf"),
                    ("tb-x704v", "local_empty.dlf"),
                ],
            )
        finally:
            conn.close()

    def test_repair_already_migrated_usb_manifest_rows_is_idempotent_and_guarded(self):
        now = 1_750_000_000.0
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        try:
            conn.execute(
                "CREATE TABLE ring_manifest("
                "path TEXT, size INTEGER, sha TEXT, ts REAL, "
                "node_id TEXT NOT NULL DEFAULT 'tb-x704v', PRIMARY KEY(node_id, path))"
            )
            conn.executemany(
                "INSERT INTO ring_manifest(path, size, sha, ts, node_id) VALUES(?,?,?,?,?)",
                [
                    # Misattributed single row (should be updated to i9-com3)
                    ("usb__only_old.dlf", 100, "sha_only", now - 30, "tb-x704v"),
                    # Duplicate pair from prior re-seal (tb-x704v row deleted, i9-com3 row kept)
                    ("usb__dup.dlf", 200, "sha_stale", now - 20, "tb-x704v"),
                    ("usb__dup.dlf", 220, "sha_fresh", now - 10, "i9-com3"),
                    # Non-USB rows including single-underscore prefix (untouched)
                    ("0001.dlf", 300, "sha_loc", now - 5, "tb-x704v"),
                    ("usb_notdouble.dlf", 310, "sha_single", now - 4, "tb-x704v"),
                    # Another fleet node's row (untouched)
                    ("usb__remote.dlf", 400, "sha_scout", now - 3, "scout"),
                ],
            )

            # First migration repairs duplicates and misattributed usb__* rows
            rfdb_fleet.migrate_rfdb_node_provenance(conn, default_node_id="tb-x704v")
            expected = [
                ("i9-com3", "usb__dup.dlf", 220, "sha_fresh"),
                ("i9-com3", "usb__only_old.dlf", 100, "sha_only"),
                ("scout", "usb__remote.dlf", 400, "sha_scout"),
                ("tb-x704v", "0001.dlf", 300, "sha_loc"),
                ("tb-x704v", "usb_notdouble.dlf", 310, "sha_single"),
            ]
            self.assertEqual(
                sorted(conn.execute("SELECT node_id, path, size, sha FROM ring_manifest").fetchall()),
                expected,
            )

            # Idempotent on repeated calls
            rfdb_fleet.migrate_rfdb_node_provenance(conn, default_node_id="tb-x704v")
            self.assertEqual(
                sorted(conn.execute("SELECT node_id, path, size, sha FROM ring_manifest").fetchall()),
                expected,
            )

            # Guard when default_node_id == USB_DIAG_NODE_ID must NOT delete valid i9-com3 rows
            rfdb_fleet.migrate_rfdb_node_provenance(conn, default_node_id=rfdb_fleet.USB_DIAG_NODE_ID)
            self.assertEqual(
                sorted(conn.execute("SELECT node_id, path, size, sha FROM ring_manifest").fetchall()),
                expected,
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


if __name__ == "__main__":
    unittest.main()
