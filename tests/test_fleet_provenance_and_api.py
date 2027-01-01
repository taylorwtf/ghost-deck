#!/usr/bin/env python3
"""Unit and integration tests for rf.db node_id provenance and /api/fleet endpoints."""

import hashlib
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

    def test_get_local_ring_node_ids_and_deduplication(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DECK_NODE_ID", None)
            self.assertEqual(
                rfdb_fleet.get_local_ring_node_ids(),
                (rfdb_fleet.DEFAULT_NODE_ID, rfdb_fleet.USB_DIAG_NODE_ID),
            )
            self.assertEqual(
                rfdb_fleet.get_reserved_node_ids(),
                frozenset((rfdb_fleet.DEFAULT_NODE_ID, rfdb_fleet.USB_DIAG_NODE_ID)),
            )

        with mock.patch.dict(os.environ, {"DECK_NODE_ID": "deck-custom"}):
            self.assertEqual(
                rfdb_fleet.get_local_ring_node_ids(),
                ("deck-custom", rfdb_fleet.USB_DIAG_NODE_ID),
            )
            self.assertIn("deck-custom", rfdb_fleet.get_reserved_node_ids())
            self.assertIn(rfdb_fleet.USB_DIAG_NODE_ID, rfdb_fleet.get_reserved_node_ids())

        with mock.patch.dict(os.environ, {"DECK_NODE_ID": rfdb_fleet.USB_DIAG_NODE_ID}):
            self.assertEqual(
                rfdb_fleet.get_local_ring_node_ids(),
                (rfdb_fleet.USB_DIAG_NODE_ID,),
            )

        with mock.patch.dict(os.environ, {"DECK_NODE_ID": "../bad"}):
            self.assertEqual(
                rfdb_fleet.get_local_ring_node_ids(),
                (rfdb_fleet.DEFAULT_NODE_ID, rfdb_fleet.USB_DIAG_NODE_ID),
            )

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

        # Stage 2 cache was invalidated and now includes scout in fleet + deduplicated wifi row
        status, s2_after_raw = self._req("GET", "/api/stage2")
        self.assertEqual(status, 200)
        s2_after = json.loads(s2_after_raw)
        self.assertIn("scout", s2_after["fleet"])
        self.assertEqual(len(s2_after["wifi"]), 1)
        self.assertEqual(s2_after["wifi"][0]["bssid"], "aa:bb:cc:dd:ee:01")
        self.assertEqual(s2_after["wifi"][0]["node_id"], "scout")
        self.assertEqual(s2_after["wifi"][0]["node_count"], 2)

        # Node-scoped /api/stage2?node_id=scout
        status, s2_scout_raw = self._req("GET", "/api/stage2?node_id=scout")
        self.assertEqual(status, 200)
        s2_scout = json.loads(s2_scout_raw)
        self.assertEqual(s2_scout["node_id"], "scout")
        self.assertEqual(len(s2_scout["wifi"]), 1)
        self.assertEqual(s2_scout["wifi"][0]["node_id"], "scout")
        self.assertEqual(s2_scout["wifi"][0]["node_count"], 1)
        self.assertEqual(s2_scout["gnss_n"], 1)

        # /api/wifi (combined deduplicated vs node-filtered)
        status, wifi_all = self._req("GET", "/api/wifi")
        self.assertEqual(status, 200)
        wifi_all_rows = json.loads(wifi_all)
        self.assertEqual(len(wifi_all_rows), 1)
        self.assertEqual(wifi_all_rows[0]["node_id"], "scout")
        self.assertEqual(wifi_all_rows[0]["node_count"], 2)

        status, wifi_scout = self._req("GET", "/api/wifi?node_id=scout")
        self.assertEqual(status, 200)
        wifi_scout_rows = json.loads(wifi_scout)
        self.assertEqual(len(wifi_scout_rows), 1)
        self.assertEqual(wifi_scout_rows[0]["node_id"], "scout")
        self.assertEqual(wifi_scout_rows[0]["node_count"], 1)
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

    def test_usb_ring_part_and_non_capture_files_ignored_by_fleet_and_stage2(self):
        # Remove the default committed capture from setUp so USB_RING has only staging/non-capture files
        for name in os.listdir(self.usb_ring_dir):
            os.unlink(os.path.join(self.usb_ring_dir, name))
        with open(os.path.join(self.usb_ring_dir, "inflight.pcap.12345.part"), "wb") as fh:
            fh.write(b"P" * 4096)
        with open(os.path.join(self.usb_ring_dir, ".hidden.dlf.12345.part"), "wb") as fh:
            fh.write(b"H" * 4096)
        with open(os.path.join(self.usb_ring_dir, "scratch.tmp"), "wb") as fh:
            fh.write(b"T" * 1024)

        deck_server.invalidate_s2_cache()
        status, fleet_raw = self._req("GET", "/api/fleet")
        self.assertEqual(status, 200)
        fleet_only_part = json.loads(fleet_raw)
        self.assertNotIn(deck_server.USB_DIAG_NODE_ID, fleet_only_part)

        status, s2_raw = self._req("GET", "/api/stage2")
        self.assertEqual(status, 200)
        s2_only_part = json.loads(s2_raw)
        self.assertNotIn(deck_server.USB_DIAG_NODE_ID, s2_only_part["fleet"])
        self.assertEqual(s2_only_part["state"]["lte"], "DIAG_SILENT")
        self.assertNotEqual(s2_only_part["state"]["lte"], "DIAG_LIVE_VIA_USB")

        # Direct fleet_status() call with injected non-capture usb_entries must also ignore them
        part_stat = os.stat(os.path.join(self.usb_ring_dir, "inflight.pcap.12345.part"))
        injected_only_part = deck_server.fleet_status(
            usb_entries=[
                ("inflight.pcap.12345.part", part_stat),
                (".hidden.pcap", part_stat),
                ("notes.txt", part_stat),
            ]
        )
        self.assertNotIn(deck_server.USB_DIAG_NODE_ID, injected_only_part)

        # With a real capture present alongside a newer, larger .part file, only the real capture counts
        real_cap = os.path.join(self.usb_ring_dir, "committed.dlf")
        with open(real_cap, "wb") as fh:
            fh.write(b"R" * 1024)
        real_mtime = self.now - 10
        os.utime(real_cap, (real_mtime, real_mtime))

        newer_part = os.path.join(self.usb_ring_dir, "newer.pcap.99999.part")
        with open(newer_part, "wb") as fh:
            fh.write(b"N" * 8192)
        os.utime(newer_part, (self.now, self.now))

        real_stat = os.stat(real_cap)
        newer_part_stat = os.stat(newer_part)
        injected_mixed = deck_server.fleet_status(
            usb_entries=[
                ("committed.dlf", real_stat),
                ("newer.pcap.99999.part", newer_part_stat),
            ]
        )
        usb_node = injected_mixed[deck_server.USB_DIAG_NODE_ID]
        self.assertEqual(usb_node["diag_state"], "DIAG_LIVE_VIA_USB")
        self.assertEqual(usb_node["diag_bytes"], 1024)
        self.assertAlmostEqual(usb_node["last_seen"], real_stat.st_mtime, places=3)

        deck_server.invalidate_s2_cache()
        status, s2_mixed_raw = self._req("GET", "/api/stage2")
        self.assertEqual(status, 200)
        s2_mixed = json.loads(s2_mixed_raw)
        self.assertEqual(s2_mixed["state"]["lte"], "DIAG_LIVE_VIA_USB")
        self.assertEqual(s2_mixed["state"]["lte_diag_bytes"], 1024)
        self.assertEqual(s2_mixed["fleet"][deck_server.USB_DIAG_NODE_ID]["diag_bytes"], 1024)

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

        # Flush a live USB DIAG segment via lte_decode._flush_rfdb() under node_id='i9-com3'
        usb_payload = b"USB-DIAG-LIVE-SEGMENT"
        usb_sha = hashlib.sha256(usb_payload).hexdigest()
        usb_file = os.path.join(self.usb_ring_dir, "seg_0001.dlf")
        with open(usb_file, "wb") as fh:
            fh.write(usb_payload)
        usb_ts = self.now - 5
        with mock.patch.object(lte_decode, "RFDB", self.db_path):
            flushed = lte_decode._flush_rfdb(
                manifest_rows=[
                    ("usb__seg_0001.dlf", len(usb_payload), usb_sha, usb_ts, rfdb_fleet.USB_DIAG_NODE_ID)
                ]
            )
        self.assertTrue(flushed)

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

        # deck_server.vault() and /api/vault return local tb-x704v and USB DIAG i9-com3 rows, excluding scout
        local_vault = deck_server.vault()
        self.assertEqual([r["name"] for r in local_vault], ["usb__seg_0001.dlf", "0001.dlf"])

        status, vault_raw = self._req("GET", "/api/vault")
        self.assertEqual(status, 200)
        self.assertEqual([r["name"] for r in json.loads(vault_raw)], ["usb__seg_0001.dlf", "0001.dlf"])

        # vault_verify() verifies the i9-com3 usb__* segment against USB_RING
        ver = deck_server.vault_verify("usb__seg_0001.dlf", usb_sha)
        self.assertTrue(ver["ok"], ver)
        self.assertEqual(ver["sha"], usb_sha)

        # field_prov() counts tb-x704v + i9-com3 rows and excludes remote scout rows
        missing_manifest = os.path.join(self.tmpdir, "nonexistent_ring_manifest.txt")
        with mock.patch.object(deck_server, "RING_MANIFEST", missing_manifest):
            prov = deck_server.field_prov()
        self.assertEqual(prov["ring_n"], 2)

        # vault_sentinel read_ring_manifest_rows() and probe_ring_manifest() include i9-com3 and omit scout
        sentinel_rows = read_ring_manifest_rows(self.db_path)
        self.assertEqual([r["file_name"] for r in sentinel_rows], ["0001.dlf", "usb__seg_0001.dlf"])
        probe = probe_ring_manifest(self.db_path, ring_dirs=())
        self.assertEqual(probe["ring_manifest_rows"], 2)

        # Backward compatibility: unmigrated DB without node_id column on ring_manifest
        legacy_db = os.path.join(self.tmpdir, "legacy_vault.db")
        lconn = sqlite3.connect(legacy_db)
        try:
            lconn.execute("CREATE TABLE ring_manifest(path TEXT PRIMARY KEY, size INTEGER, sha TEXT, ts REAL)")
            lconn.execute("INSERT INTO ring_manifest VALUES('legacy.dlf', 512, '112233', ?)", (self.now,))
            lconn.commit()
        finally:
            lconn.close()

        with mock.patch.object(deck_server, "RFDB", legacy_db), \
             mock.patch.object(deck_server, "RING_MANIFEST", missing_manifest):
            self.assertEqual([r["name"] for r in deck_server.vault()], ["legacy.dlf"])
            self.assertEqual(deck_server.field_prov()["ring_n"], 1)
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

    def test_upsert_fleet_node_preserves_state_on_partial_and_stale_updates(self):
        conn = sqlite3.connect(self.db_path)
        try:
            t1 = self.now - 30
            t2 = self.now - 20
            t3 = self.now - 10

            # First-time partial insert writes non-null schema defaults
            rfdb_fleet.upsert_fleet_node(conn, "unit-scout", last_seen=t1)
            row = conn.execute(
                "SELECT role,last_seen,diag_state,diag_bytes,meta FROM fleet_nodes WHERE node_id=?",
                ("unit-scout",),
            ).fetchone()
            self.assertEqual(row, ("sensor", t1, "UNKNOWN", 0, "{}"))

            # Newer full heartbeat populates node state
            rfdb_fleet.upsert_fleet_node(
                conn,
                "unit-scout",
                role="mobile",
                last_seen=t2,
                diag_state="DIAG_SIB_LIVE",
                diag_bytes=4096,
                meta={"hw": "pi-zero-2w"},
            )
            row = conn.execute(
                "SELECT role,last_seen,diag_state,diag_bytes,meta FROM fleet_nodes WHERE node_id=?",
                ("unit-scout",),
            ).fetchone()
            self.assertEqual(row, ("mobile", t2, "DIAG_SIB_LIVE", 4096, '{"hw":"pi-zero-2w"}'))

            # Newer partial heartbeat preserves existing columns while advancing last_seen
            rfdb_fleet.upsert_fleet_node(conn, "unit-scout", last_seen=t3)
            row = conn.execute(
                "SELECT role,last_seen,diag_state,diag_bytes,meta FROM fleet_nodes WHERE node_id=?",
                ("unit-scout",),
            ).fetchone()
            self.assertEqual(row, ("mobile", t3, "DIAG_SIB_LIVE", 4096, '{"hw":"pi-zero-2w"}'))

            # Delayed heartbeat with older timestamp does not overwrite newer state or last_seen
            rfdb_fleet.upsert_fleet_node(
                conn,
                "unit-scout",
                role="sensor",
                last_seen=t1,
                diag_state="DIAG_STALE",
                diag_bytes=128,
                meta={"hw": "old"},
            )
            row = conn.execute(
                "SELECT role,last_seen,diag_state,diag_bytes,meta FROM fleet_nodes WHERE node_id=?",
                ("unit-scout",),
            ).fetchone()
            self.assertEqual(row, ("mobile", t3, "DIAG_SIB_LIVE", 4096, '{"hw":"pi-zero-2w"}'))

            # Equal-timestamp update applies explicitly provided fields (including 0 and {}) and preserves omitted fields
            rfdb_fleet.upsert_fleet_node(
                conn,
                "unit-scout",
                last_seen=t3,
                diag_state="DIAG_READY",
                diag_bytes=0,
                meta={},
            )
            row = conn.execute(
                "SELECT role,last_seen,diag_state,diag_bytes,meta FROM fleet_nodes WHERE node_id=?",
                ("unit-scout",),
            ).fetchone()
            self.assertEqual(row, ("mobile", t3, "DIAG_READY", 0, "{}"))
        finally:
            conn.close()

    def test_fleet_ingest_partial_stale_and_equal_ts_preserve_node_state(self):
        t_old = self.now - 40
        t_initial = self.now - 20
        t_followup = self.now - 10

        # First-time partial batch still writes non-null defaults
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={"node_id": "scout-minimal", "ts": t_initial},
        )
        self.assertEqual(status, 200, raw)
        status, raw = self._req("GET", "/api/fleet")
        self.assertEqual(status, 200)
        minimal = json.loads(raw)["nodes"]["scout-minimal"]
        self.assertEqual(minimal["role"], "sensor")
        self.assertEqual(minimal["diag_state"], "UNKNOWN")
        self.assertEqual(minimal["diag_bytes"], 0)
        self.assertEqual(minimal["meta"], {})

        # Initial complete heartbeat for scout
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={
                "node_id": "scout",
                "role": "mobile",
                "ts": t_initial,
                "diag_state": "DIAG_SIB_LIVE",
                "diag_bytes": 4096,
                "meta": {"hw": "pi-zero-2w", "ver": 2},
            },
        )
        self.assertEqual(status, 200, raw)

        # Follow-up partial telemetry-only batch omits role/diag_state/diag_bytes/meta
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={
                "node_id": "scout",
                "ts": t_followup,
                "events": [{"ts": t_followup, "src": "scout", "kind": "tick", "data": "1"}],
            },
        )
        self.assertEqual(status, 200, raw)
        status, raw = self._req("GET", "/api/fleet")
        self.assertEqual(status, 200)
        scout = json.loads(raw)["nodes"]["scout"]
        self.assertEqual(scout["role"], "mobile")
        self.assertEqual(scout["diag_state"], "DIAG_SIB_LIVE")
        self.assertEqual(scout["diag_bytes"], 4096)
        self.assertEqual(scout["meta"], {"hw": "pi-zero-2w", "ver": 2})
        self.assertAlmostEqual(scout["last_seen"], t_followup, places=3)
        self.assertEqual(scout["counts"]["events"], 1)

        # Sending explicit "meta": null preserves existing metadata
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={"node_id": "scout", "ts": t_followup, "meta": None},
        )
        self.assertEqual(status, 200, raw)
        status, raw = self._req("GET", "/api/fleet")
        self.assertEqual(json.loads(raw)["nodes"]["scout"]["meta"], {"hw": "pi-zero-2w", "ver": 2})

        # Delayed batch with older timestamp must not regress node attributes or last_seen
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={
                "node_id": "scout",
                "role": "sensor",
                "ts": t_old,
                "diag_state": "DIAG_SILENT",
                "diag_bytes": 0,
                "meta": {"hw": "stale"},
            },
        )
        self.assertEqual(status, 200, raw)
        status, raw = self._req("GET", "/api/fleet")
        scout = json.loads(raw)["nodes"]["scout"]
        self.assertEqual(scout["role"], "mobile")
        self.assertEqual(scout["diag_state"], "DIAG_SIB_LIVE")
        self.assertEqual(scout["diag_bytes"], 4096)
        self.assertEqual(scout["meta"], {"hw": "pi-zero-2w", "ver": 2})
        self.assertAlmostEqual(scout["last_seen"], t_followup, places=3)

        # Equal-timestamp update updates provided fields (including clearing meta with {}) and preserves omitted role
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={
                "node_id": "scout",
                "ts": t_followup,
                "diag_state": "DIAG_IDLE",
                "diag_bytes": 0,
                "meta": {},
            },
        )
        self.assertEqual(status, 200, raw)
        status, raw = self._req("GET", "/api/fleet")
        scout = json.loads(raw)["nodes"]["scout"]
        self.assertEqual(scout["role"], "mobile")
        self.assertEqual(scout["diag_state"], "DIAG_IDLE")
        self.assertEqual(scout["diag_bytes"], 0)
        self.assertEqual(scout["meta"], {})

        # Explicit invalid values still fail validation with 400
        for bad_body, expected_err in (
            ({"node_id": "scout", "role": None}, "invalid_role"),
            ({"node_id": "scout", "diag_state": ""}, "invalid_diag_state"),
            ({"node_id": "scout", "diag_bytes": -1}, "invalid_diag_bytes"),
            ({"node_id": "scout", "meta": "not-a-dict"}, "invalid_meta"),
        ):
            status, raw = self._req("POST", "/api/fleet/ingest", body=bad_body)
            self.assertEqual(status, 400, f"{bad_body} -> {raw}")
            self.assertIn(expected_err, raw)

    def test_fleet_ingest_out_of_order_wifi_preserves_newer_attributes(self):
        t_old = self.now - 60
        t_new = self.now - 10
        bssid = "aa:bb:cc:dd:ee:99"

        # Newer Wi-Fi observation arrives first
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={
                "node_id": "scout",
                "ts": t_new,
                "wifi": [
                    {
                        "bssid": bssid,
                        "ssid": "NewAP",
                        "chan": 36,
                        "mhz": 5180,
                        "rssi": -48,
                        "cipher": "WPA3",
                        "vendor": "NewVendor",
                        "first": t_new,
                        "last": t_new,
                    }
                ],
            },
        )
        self.assertEqual(status, 200, raw)

        # Delayed older observation arrives later: should expand first, keep last and newer attributes
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={
                "node_id": "scout",
                "ts": t_old,
                "wifi": [
                    {
                        "bssid": bssid,
                        "ssid": "OldAP",
                        "chan": 6,
                        "mhz": 2437,
                        "rssi": -76,
                        "cipher": "WPA2",
                        "vendor": "OldVendor",
                        "first": t_old,
                        "last": t_old,
                    }
                ],
            },
        )
        self.assertEqual(status, 200, raw)

        status, wifi_raw = self._req("GET", "/api/wifi?node_id=scout")
        self.assertEqual(status, 200)
        rows = [r for r in json.loads(wifi_raw) if r["bssid"] == bssid]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["ssid"], "NewAP")
        self.assertEqual(row["chan"], 36)
        self.assertEqual(row["mhz"], 5180)
        self.assertEqual(row["rssi"], -48)
        self.assertEqual(row["cipher"], "WPA3")
        self.assertEqual(row["vendor"], "NewVendor")
        self.assertAlmostEqual(row["first"], t_old, places=3)
        self.assertAlmostEqual(row["last"], t_new, places=3)

        # Equal-timestamp observation updates mutable attributes while preserving expanded first
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={
                "node_id": "scout",
                "ts": t_new,
                "wifi": [
                    {
                        "bssid": bssid,
                        "ssid": "EqualTsAP",
                        "chan": 40,
                        "mhz": 5200,
                        "rssi": -44,
                        "cipher": "WPA3-SAE",
                        "vendor": "EqualVendor",
                        "first": t_new,
                        "last": t_new,
                    }
                ],
            },
        )
        self.assertEqual(status, 200, raw)

        status, wifi_raw = self._req("GET", "/api/wifi?node_id=scout")
        self.assertEqual(status, 200)
        rows = [r for r in json.loads(wifi_raw) if r["bssid"] == bssid]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["ssid"], "EqualTsAP")
        self.assertEqual(row["chan"], 40)
        self.assertEqual(row["mhz"], 5200)
        self.assertEqual(row["rssi"], -44)
        self.assertEqual(row["cipher"], "WPA3-SAE")
        self.assertEqual(row["vendor"], "EqualVendor")
        self.assertAlmostEqual(row["first"], t_old, places=3)
        self.assertAlmostEqual(row["last"], t_new, places=3)

    def test_wifi_rows_and_atlas_api_deduplicate_overlapping_fleet_and_filter_node_id(self):
        # Populate 24 overlapping BSSIDs across 3 nodes (tb-x704v, scout-a, scout-b)
        # plus mixed-case BSSIDs and node-scoped rssi_hist / events.
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("DELETE FROM wifi")
            conn.execute("DELETE FROM rssi_hist")
            conn.execute("DELETE FROM events")
            nodes = ("tb-x704v", "scout-a", "scout-b")
            for idx in range(24):
                bssid_lower = f"aa:bb:cc:dd:ee:{idx:02x}"
                bssid_upper = bssid_lower.upper()
                for n_i, nid in enumerate(nodes):
                    # Use uppercase on oldest node for even indices to exercise mixed-case dedupe.
                    bssid = bssid_upper if (idx % 2 == 0 and n_i == 0) else bssid_lower
                    last_ts = self.now - idx * 5 - (2 - n_i)
                    first_ts = last_ts - 300
                    conn.execute(
                        "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last, node_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (bssid, f"FleetAP-{idx:02d}-{nid}", 6, 2437, -65 + n_i * 4, "WPA2", "V", first_ts, last_ts, nid),
                    )
                    conn.execute(
                        "INSERT INTO rssi_hist (key, ts, v, node_id) VALUES (?, ?, ?, ?)",
                        ("w:" + bssid_lower, last_ts, float(-65 + n_i * 4), nid),
                    )
                    conn.execute(
                        "INSERT INTO events (ts, src, kind, data, node_id) VALUES (?, ?, ?, ?, ?)",
                        (last_ts, "wifi", "NEW_BSSID", f"{bssid} FleetAP-{idx:02d}", nid),
                    )
            # Also add an extra rssi_hist sample on scout-b for AP 00 to verify node-scoped hist_n.
            conn.execute(
                "INSERT INTO rssi_hist (key, ts, v, node_id) VALUES (?, ?, ?, ?)",
                ("w:aa:bb:cc:dd:ee:00", self.now - 1, -55.0, "scout-b"),
            )
            conn.commit()
        finally:
            conn.close()
        deck_server.invalidate_s2_cache()

        # Combined /api/stage2, /api/wifi, and /api/atlas return all 24 unique BSSIDs with 0 duplicates.
        for ep in ("/api/stage2", "/api/wifi", "/api/atlas"):
            status, raw = self._req("GET", ep)
            self.assertEqual(status, 200, raw)
            doc = json.loads(raw)
            rows = doc["wifi"] if ep == "/api/stage2" else doc
            self.assertEqual(len(rows), 24, f"{ep} returned {len(rows)} rows")
            bssids = [r["bssid"].lower() for r in rows]
            self.assertEqual(len(set(bssids)), 24, f"{ep} returned duplicate BSSIDs")
            for idx, row in enumerate(rows):
                self.assertEqual(row["bssid"], f"aa:bb:cc:dd:ee:{idx:02x}")
                self.assertEqual(row["node_id"], "scout-b")
                self.assertEqual(row["node_count"], 3)

        # /api/atlas?node_id=scout-a filters cards and scopes hist_n/sight_n to scout-a.
        status, raw = self._req("GET", "/api/atlas?node_id=scout-a")
        self.assertEqual(status, 200, raw)
        atlas_a = json.loads(raw)
        self.assertEqual(len(atlas_a), 24)
        self.assertEqual(atlas_a[0]["node_id"], "scout-a")
        self.assertEqual(atlas_a[0]["node_count"], 1)
        self.assertEqual(atlas_a[0]["hist_n"], 1)
        self.assertEqual(atlas_a[0]["sight_n"], 1)

        # /api/atlas?node_id=scout-b shows scout-b's 2 rssi_hist samples for AP 00.
        status, raw = self._req("GET", "/api/atlas?node_id=scout-b")
        self.assertEqual(status, 200, raw)
        atlas_b = json.loads(raw)
        self.assertEqual(atlas_b[0]["node_id"], "scout-b")
        self.assertEqual(atlas_b[0]["node_count"], 1)
        self.assertEqual(atlas_b[0]["hist_n"], 2)
        self.assertEqual(atlas_b[0]["sight_n"], 1)

        # Invalid ?node_id= on /api/atlas returns HTTP 400 invalid_node_id.
        status, raw = self._req("GET", "/api/atlas?node_id=bad!id")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(raw), {"ok": False, "err": "invalid_node_id"})

        # Verify single-node wifi_rows query plan preserves idx_wifi_node_last.
        conn = sqlite3.connect(self.db_path)
        try:
            plan = " ".join(
                str(r[-1])
                for r in conn.execute(
                    "EXPLAIN QUERY PLAN " + deck_server._WIFI_ROWS_FLEET_NODE_SQL,
                    ("scout-a", 24),
                ).fetchall()
            )
            self.assertIn("idx_wifi_node_last", plan)
        finally:
            conn.close()

    def test_wifi_rows_legacy_schema_deduplicates_case_variants(self):
        legacy_path = os.path.join(self.tmpdir, "legacy_wifi.db")
        conn = sqlite3.connect(legacy_path)
        try:
            conn.execute(
                "CREATE TABLE wifi ("
                "bssid TEXT PRIMARY KEY, ssid TEXT, chan INTEGER, mhz INTEGER, "
                "rssi INTEGER, cipher TEXT, vendor TEXT, first REAL, last REAL)"
            )
            conn.executemany(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("AA:BB:CC:DD:EE:00", "OldCase", 1, 2412, -72, "WPA2", "V", self.now - 300, self.now - 20),
                    ("aa:bb:cc:dd:ee:00", "NewCase", 6, 2437, -50, "WPA3", "V", self.now - 200, self.now - 5),
                ],
            )
            conn.commit()
            local_nid = deck_server.get_local_node_id()
            rows = deck_server.wifi_rows(24, conn=conn)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["bssid"], "aa:bb:cc:dd:ee:00")
            self.assertEqual(rows[0]["ssid"], "NewCase")
            self.assertEqual(rows[0]["node_id"], local_nid)
            self.assertEqual(rows[0]["node_count"], 1)
            self.assertAlmostEqual(rows[0]["first"], self.now - 300, places=3)
            self.assertAlmostEqual(rows[0]["last"], self.now - 5, places=3)
            self.assertEqual(deck_server.wifi_rows(24, conn=conn, node_id="other-node"), [])
        finally:
            conn.close()

    def test_fleet_wifi_earliest_first_seen_dwell_and_contact_api(self):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute("DELETE FROM wifi")
            conn.execute("DELETE FROM rssi_hist")
            conn.execute("DELETE FROM events")
            conn.executemany(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last, node_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(node_id, bssid) DO UPDATE SET "
                "ssid=CASE WHEN wifi.last IS NULL OR excluded.last >= wifi.last THEN excluded.ssid ELSE wifi.ssid END,"
                "chan=CASE WHEN wifi.last IS NULL OR excluded.last >= wifi.last THEN excluded.chan ELSE wifi.chan END,"
                "mhz=CASE WHEN wifi.last IS NULL OR excluded.last >= wifi.last THEN excluded.mhz ELSE wifi.mhz END,"
                "rssi=CASE WHEN wifi.last IS NULL OR excluded.last >= wifi.last THEN excluded.rssi ELSE wifi.rssi END,"
                "cipher=CASE WHEN wifi.last IS NULL OR excluded.last >= wifi.last THEN excluded.cipher ELSE wifi.cipher END,"
                "vendor=CASE WHEN wifi.last IS NULL OR excluded.last >= wifi.last THEN excluded.vendor ELSE wifi.vendor END,"
                "first=MIN(wifi.first, excluded.first),"
                "last=MAX(wifi.last, excluded.last)",
                [
                    # Multi-node AP: tb-x704v saw it hours earlier; scout saw it more recently.
                    ("aa:bb:cc:dd:ee:01", "OldSSID", 1, 2412, -78, "WPA2", "OldVendor", 1000.0, 15400.0, "tb-x704v"),
                    ("aa:bb:cc:dd:ee:01", "NewSSID", 36, 5180, -48, "WPA3", "NewVendor", 15450.0, 15460.0, "scout"),
                    # Mixed-case on same node (scout) to test single-node earliest first aggregation.
                    ("AA:BB:CC:DD:EE:02", "UpperAP", 6, 2437, -70, "WPA2", "V1", 2000.0, 2100.0, "scout"),
                    ("aa:bb:cc:dd:ee:02", "LowerAP", 11, 2462, -55, "WPA3", "V2", 2500.0, 2600.0, "scout"),
                    # NULL and 0 first timestamps must not erase a positive first timestamp.
                    ("aa:bb:cc:dd:ee:03", "NullFirst", 1, 2412, -65, "WPA2", "V", None, 3100.0, "tb-x704v"),
                    ("aa:bb:cc:dd:ee:03", "ZeroFirst", 6, 2437, -60, "WPA2", "V", 0.0, 3200.0, "scout-a"),
                    ("AA:BB:CC:DD:EE:03", "PosFirst", 11, 2462, -50, "WPA3", "V3", 3000.0, 3500.0, "scout"),
                    # All-zero first fallback.
                    ("aa:bb:cc:dd:ee:04", "AllZero", 1, 2412, -62, "WPA2", "V", 0.0, 4000.0, "tb-x704v"),
                    ("aa:bb:cc:dd:ee:04", "AllZero2", 6, 2437, -58, "WPA2", "V", None, 4100.0, "scout"),
                    # All-NULL first fallback (no synthesized timestamps).
                    ("aa:bb:cc:dd:ee:05", "AllNull", 1, 2412, -64, "WPA2", "V", None, 5000.0, "scout"),
                    # Clock skew: first > last must clamp dwell_s to 0.
                    ("aa:bb:cc:dd:ee:06", "SkewAP", 6, 2437, -52, "WPA2", "V", 6100.0, 6000.0, "scout"),
                ],
            )
            conn.commit()
        finally:
            conn.close()
        deck_server.invalidate_s2_cache()

        # 1. /api/atlas fleet view
        status, raw = self._req("GET", "/api/atlas")
        self.assertEqual(status, 200, raw)
        atlas_by_mac = {r["bssid"].lower(): r for r in json.loads(raw)}

        ap1 = atlas_by_mac["aa:bb:cc:dd:ee:01"]
        self.assertEqual(ap1["first"], 1000.0)
        self.assertEqual(ap1["last"], 15460.0)
        self.assertEqual(ap1["dwell_s"], 14460)
        self.assertEqual(ap1["node_id"], "scout")
        self.assertEqual(ap1["node_count"], 2)
        self.assertEqual(ap1["ssid"], "NewSSID")
        self.assertEqual(ap1["chan"], 36)
        self.assertEqual(ap1["mhz"], 5180)
        self.assertEqual(ap1["rssi"], -48)

        ap2 = atlas_by_mac["aa:bb:cc:dd:ee:02"]
        self.assertEqual(ap2["first"], 2000.0)
        self.assertEqual(ap2["last"], 2600.0)
        self.assertEqual(ap2["dwell_s"], 600)
        self.assertEqual(ap2["ssid"], "LowerAP")

        ap3 = atlas_by_mac["aa:bb:cc:dd:ee:03"]
        self.assertEqual(ap3["first"], 3000.0)
        self.assertEqual(ap3["last"], 3500.0)
        self.assertEqual(ap3["dwell_s"], 500)
        self.assertEqual(ap3["node_count"], 3)

        ap4 = atlas_by_mac["aa:bb:cc:dd:ee:04"]
        self.assertEqual(ap4["first"], 0.0)
        self.assertEqual(ap4["last"], 4100.0)

        ap5 = atlas_by_mac["aa:bb:cc:dd:ee:05"]
        self.assertIsNone(ap5["first"])
        self.assertEqual(ap5["last"], 5000.0)
        self.assertEqual(ap5["dwell_s"], 0)

        ap6 = atlas_by_mac["aa:bb:cc:dd:ee:06"]
        self.assertEqual(ap6["first"], 6100.0)
        self.assertEqual(ap6["last"], 6000.0)
        self.assertEqual(ap6["dwell_s"], 0)

        # 2. /api/wifi and /api/stage2 match fleet first/last and latest radio metadata
        for ep in ("/api/wifi", "/api/stage2"):
            status, raw = self._req("GET", ep)
            self.assertEqual(status, 200, raw)
            doc = json.loads(raw)
            rows = doc["wifi"] if ep == "/api/stage2" else doc
            by_mac = {r["bssid"].lower(): r for r in rows}

            w1 = by_mac["aa:bb:cc:dd:ee:01"]
            self.assertEqual(w1["first"], 1000.0)
            self.assertEqual(w1["last"], 15460.0)
            self.assertEqual(w1["ssid"], "NewSSID")
            self.assertEqual(w1["chan"], 36)
            self.assertEqual(w1["rssi"], -48)
            self.assertEqual(w1["cipher"], "WPA3")
            self.assertEqual(w1["vendor"], "NewVendor")
            self.assertEqual(w1["node_id"], "scout")
            self.assertEqual(w1["node_count"], 2)

            w3 = by_mac["aa:bb:cc:dd:ee:03"]
            self.assertEqual(w3["first"], 3000.0)
            self.assertEqual(w3["last"], 3500.0)

            w5 = by_mac["aa:bb:cc:dd:ee:05"]
            self.assertIsNone(w5["first"])

        # 3. Single-node ?node_id= scopes first, last, and dwell_s to that node and merges mixed-case
        status, raw = self._req("GET", "/api/atlas?node_id=tb-x704v")
        self.assertEqual(status, 200, raw)
        atlas_tb = {r["bssid"].lower(): r for r in json.loads(raw)}
        self.assertEqual(atlas_tb["aa:bb:cc:dd:ee:01"]["first"], 1000.0)
        self.assertEqual(atlas_tb["aa:bb:cc:dd:ee:01"]["last"], 15400.0)
        self.assertEqual(atlas_tb["aa:bb:cc:dd:ee:01"]["dwell_s"], 14400)

        status, raw = self._req("GET", "/api/atlas?node_id=scout")
        self.assertEqual(status, 200, raw)
        atlas_scout = {r["bssid"].lower(): r for r in json.loads(raw)}
        self.assertEqual(atlas_scout["aa:bb:cc:dd:ee:01"]["first"], 15450.0)
        self.assertEqual(atlas_scout["aa:bb:cc:dd:ee:01"]["last"], 15460.0)
        self.assertEqual(atlas_scout["aa:bb:cc:dd:ee:01"]["dwell_s"], 10)
        self.assertEqual(atlas_scout["aa:bb:cc:dd:ee:02"]["first"], 2000.0)
        self.assertEqual(atlas_scout["aa:bb:cc:dd:ee:02"]["last"], 2600.0)
        self.assertEqual(atlas_scout["aa:bb:cc:dd:ee:02"]["dwell_s"], 600)

        status, raw = self._req("GET", "/api/wifi?node_id=scout")
        self.assertEqual(status, 200, raw)
        wifi_scout = {r["bssid"].lower(): r for r in json.loads(raw)}
        self.assertEqual(wifi_scout["aa:bb:cc:dd:ee:01"]["first"], 15450.0)
        self.assertEqual(wifi_scout["aa:bb:cc:dd:ee:02"]["first"], 2000.0)
        self.assertEqual(wifi_scout["aa:bb:cc:dd:ee:02"]["last"], 2600.0)

        # 4. /api/contact matches case-insensitively and returns fleet earliest first + latest radio metadata
        for key_param in ("w:aa:bb:cc:dd:ee:01", "w:AA:BB:CC:DD:EE:01"):
            status, raw = self._req("GET", f"/api/contact?key={key_param}")
            self.assertEqual(status, 200, raw)
            facts = json.loads(raw)["facts"]
            self.assertIsNotNone(facts)
            self.assertEqual(facts["first"], 1000.0)
            self.assertEqual(facts["last"], 15460.0)
            self.assertEqual(facts["ssid"], "NewSSID")
            self.assertEqual(facts["chan"], 36)
            self.assertEqual(facts["mhz"], 5180)
            self.assertEqual(facts["rssi"], -48)
            self.assertEqual(facts["cipher"], "WPA3")
            self.assertEqual(facts["vendor"], "NewVendor")

        # Mixed-case + NULL/zero first in contact lookup
        status, raw = self._req("GET", "/api/contact?key=w:aa:bb:cc:dd:ee:03")
        self.assertEqual(status, 200, raw)
        facts3 = json.loads(raw)["facts"]
        self.assertIsNotNone(facts3)
        self.assertEqual(facts3["first"], 3000.0)
        self.assertEqual(facts3["last"], 3500.0)
        self.assertEqual(facts3["ssid"], "PosFirst")

        # Missing BSSID returns facts: None
        status, raw = self._req("GET", "/api/contact?key=w:ff:ff:ff:ff:ff:ff")
        self.assertEqual(status, 200, raw)
        self.assertIsNone(json.loads(raw)["facts"])

    def test_atlas_legacy_schema_merges_mixed_case_earliest_first(self):
        legacy_path = os.path.join(self.tmpdir, "legacy_atlas.db")
        conn = sqlite3.connect(legacy_path)
        try:
            conn.execute(
                "CREATE TABLE wifi ("
                "bssid TEXT PRIMARY KEY, ssid TEXT, chan INTEGER, mhz INTEGER, "
                "rssi INTEGER, cipher TEXT, vendor TEXT, first REAL, last REAL)"
            )
            conn.execute("CREATE TABLE notes (key TEXT PRIMARY KEY, txt TEXT)")
            conn.execute("CREATE TABLE rssi_hist (key TEXT, ts REAL, v REAL)")
            conn.execute("CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)")
            conn.executemany(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    ("AA:BB:CC:DD:EE:09", "OldCase", 1, 2412, -72, "WPA2", "V", 1000.0, 2000.0),
                    ("aa:bb:cc:dd:ee:09", "NewCase", 6, 2437, -50, "WPA3", "V", 2500.0, 2600.0),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        orig_db = deck_server.RFDB
        deck_server.RFDB = legacy_path
        try:
            rows = deck_server.atlas(24)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["bssid"], "aa:bb:cc:dd:ee:09")
            self.assertEqual(rows[0]["ssid"], "NewCase")
            self.assertEqual(rows[0]["first"], 1000.0)
            self.assertEqual(rows[0]["last"], 2600.0)
            self.assertEqual(rows[0]["dwell_s"], 1600)
        finally:
            deck_server.RFDB = orig_db

    def test_fleet_ingest_normalizes_rssi_hist_keys_and_fuses_views(self):
        # Ingest uppercase w:, padded w:, legacy L:<pci>:<earfcn>, canonical c:, and custom keys
        bssid_upper = "AA:BB:CC:DD:EE:FF"
        bssid_lower = bssid_upper.lower()
        status, raw = self._req(
            "POST",
            "/api/fleet/ingest",
            body={
                "node_id": "scout-1",
                "ts": self.now,
                "wifi": [
                    {
                        "bssid": bssid_upper,
                        "ssid": "ScoutNet",
                        "chan": 6,
                        "mhz": 2437,
                        "rssi": -54,
                        "first": self.now - 120,
                        "last": self.now,
                    },
                ],
                "rssi_hist": [
                    {"key": f"w:{bssid_upper}", "ts": self.now - 60, "v": -58.0},
                    {"key": f" w:  {bssid_upper}  ", "ts": self.now - 30, "v": -55.0},
                    {"key": "L:42:1850", "ts": self.now - 50, "v": -91.0},
                    {"key": "c:42", "ts": self.now - 20, "v": -87.0},
                    {"key": "custom:Sensor-1", "ts": self.now - 10, "v": -42.5},
                ],
            },
        )
        self.assertEqual(status, 200, raw)
        self.assertTrue(json.loads(raw)["ok"])

        # 1. atlas reports fused hist_n=2 for scout-1 and combined fleet view
        for node_filter in ("scout-1", None):
            rows = deck_server.atlas(10, node_id=node_filter)
            by_bssid = {r["bssid"].lower(): r for r in rows}
            self.assertIn(bssid_lower, by_bssid)
            self.assertEqual(by_bssid[bssid_lower]["hist_n"], 2)

        # 2. query_hists emits canonical fused keys and leaves non-w:/L:/c: keys unchanged
        conn = deck_server.s2_db()
        try:
            hists = deck_server.query_hists(conn, mins=40, now=self.now, node_id="scout-1")
        finally:
            conn.close()
        self.assertEqual(set(hists.keys()), {f"w:{bssid_lower}", "c:42", "custom:Sensor-1"})
        self.assertEqual([v for _, v in hists[f"w:{bssid_lower}"]], [-58.0, -55.0])
        self.assertEqual([v for _, v in hists["c:42"]], [-91.0, -87.0])
        self.assertEqual([v for _, v in hists["custom:Sensor-1"]], [-42.5])

        # 3. /api/contact returns fused history for both canonical and legacy/uppercase query keys
        for w_key in (f"w:{bssid_lower}", f"w:{bssid_upper}"):
            status, raw = self._req("GET", f"/api/contact?key={w_key}")
            self.assertEqual(status, 200, raw)
            body = json.loads(raw)
            self.assertEqual(body["key"], f"w:{bssid_lower}")
            self.assertEqual([v for _, v in body["hist"]], [-58.0, -55.0])

        for c_key in ("c:42", "L:42:1850"):
            status, raw = self._req("GET", f"/api/contact?key={c_key}")
            self.assertEqual(status, 200, raw)
            body = json.loads(raw)
            self.assertEqual(body["key"], "c:42")
            self.assertEqual([v for _, v in body["hist"]], [-91.0, -87.0])

    def test_fleet_ingest_rssi_hist_key_validation_edge_cases(self):
        # Bare prefix keys must be rejected with invalid_rssi_hist_row before DB writes
        bare_keys = ["", "   ", "w:", "w:   ", "c:", "c:   ", "L:", "L:   "]
        with mock.patch.object(deck_server, "wr_db", side_effect=AssertionError("wr_db should not be called")):
            for bad_key in bare_keys:
                status, raw = self._req(
                    "POST",
                    "/api/fleet/ingest",
                    body={
                        "node_id": "scout-1",
                        "rssi_hist": [{"key": bad_key, "ts": self.now, "v": -65.0}],
                    },
                )
                self.assertEqual(status, 400, f"expected 400 for {bad_key!r}, got {status}: {raw}")
                self.assertIn("invalid_rssi_hist_row", raw)

        # Oversized raw keys (including whitespace-padded w: and oversized L: keys)
        # must be rejected with rssi_hist_key_too_large before normalization
        max_len = deck_server.FLEET_MAX_RSSI_KEY_LEN
        oversized_keys = [
            "w:" + (" " * max_len) + "aa",
            "L:42:" + ("1" * max_len),
            "k" * (max_len + 1),
        ]
        with mock.patch.object(deck_server, "wr_db", side_effect=AssertionError("wr_db should not be called")):
            for big_key in oversized_keys:
                status, raw = self._req(
                    "POST",
                    "/api/fleet/ingest",
                    body={
                        "node_id": "scout-1",
                        "rssi_hist": [{"key": big_key, "ts": self.now, "v": -65.0}],
                    },
                )
                self.assertEqual(status, 400, f"expected 400 for oversized key len={len(big_key)}, got {status}: {raw}")
                self.assertIn("rssi_hist_key_too_large", raw)

    def test_atlas_matches_lowercase_hist_and_notes_for_legacy_uppercase_wifi_bssid(self):
        legacy_path = os.path.join(self.tmpdir, "legacy_atlas_upper.db")
        conn = sqlite3.connect(legacy_path)
        try:
            conn.execute(
                "CREATE TABLE wifi ("
                "bssid TEXT PRIMARY KEY, ssid TEXT, chan INTEGER, mhz INTEGER, "
                "rssi INTEGER, cipher TEXT, vendor TEXT, first REAL, last REAL)"
            )
            conn.execute("CREATE TABLE notes (key TEXT PRIMARY KEY, txt TEXT)")
            conn.execute("CREATE TABLE rssi_hist (key TEXT, ts REAL, v REAL)")
            conn.execute("CREATE TABLE events (ts REAL, src TEXT, kind TEXT, data TEXT)")
            conn.execute(
                "INSERT INTO wifi (bssid, ssid, chan, mhz, rssi, cipher, vendor, first, last) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                ("AA:BB:CC:DD:EE:77", "UpperAP", 11, 2462, -61, "WPA2", "V", 1000.0, 2000.0),
            )
            conn.execute("INSERT INTO notes (key, txt) VALUES (?, ?)", ("w:aa:bb:cc:dd:ee:77", "KnownAP"))
            conn.executemany(
                "INSERT INTO rssi_hist (key, ts, v) VALUES (?, ?, ?)",
                [
                    ("w:aa:bb:cc:dd:ee:77", 1900.0, -63.0),
                    ("w:aa:bb:cc:dd:ee:77", 1950.0, -61.0),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        orig_db = deck_server.RFDB
        deck_server.RFDB = legacy_path
        try:
            rows = deck_server.atlas(24)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["bssid"], "aa:bb:cc:dd:ee:77")
            self.assertEqual(rows[0]["hist_n"], 2)
            self.assertEqual(rows[0]["label"], "KnownAP")
        finally:
            deck_server.RFDB = orig_db


if __name__ == "__main__":
    unittest.main()
