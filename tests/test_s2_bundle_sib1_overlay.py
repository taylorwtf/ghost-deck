#!/usr/bin/env python3
"""Unit tests for scoped composite-key SIB1 overlay in s2_bundle()."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class TestS2BundleSib1Overlay(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_s2_sib1_")
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.sent_dir = os.path.join(self.tmpdir, "sent")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.sent_dir, exist_ok=True)
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring, exist_ok=True)

        self._orig = {
            "RFDB": deck_server.RFDB,
            "SENT": deck_server.SENT,
            "RING_DIR": deck_server.RING_DIR,
            "USB_RING": deck_server.USB_RING,
        }
        deck_server.RFDB = self.db_path
        deck_server.SENT = self.sent_dir
        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring
        deck_server.invalidate_s2_cache()

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(deck_server, k, v)
        deck_server.invalidate_s2_cache()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_state(self, lte_cells):
        with open(os.path.join(self.sent_dir, "deck_state.json"), "w", encoding="utf-8") as fh:
            json.dump({"lte": "LIVE", "wifi": "STANDBY", "lte_cells": lte_cells}, fh)

    def _init_modern_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "CREATE TABLE sib1(ts REAL, pci INTEGER, earfcn INTEGER, data TEXT, "
            "node_id TEXT NOT NULL DEFAULT 'tb-x704v')"
        )
        conn.execute(
            "CREATE TABLE wifi(bssid TEXT, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER, "
            "cipher TEXT, vendor TEXT, first REAL, last REAL, node_id TEXT NOT NULL DEFAULT 'tb-x704v')"
        )
        conn.execute(
            "CREATE TABLE cells(ts REAL, sim TEXT, data TEXT, node_id TEXT NOT NULL DEFAULT 'tb-x704v')"
        )
        conn.execute(
            "CREATE TABLE gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL, "
            "node_id TEXT NOT NULL DEFAULT 'tb-x704v')"
        )
        conn.commit()
        return conn

    def _init_legacy_3col_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE sib1(ts REAL, pci INTEGER, data TEXT)")
        conn.execute(
            "CREATE TABLE wifi(bssid TEXT PRIMARY KEY, ssid TEXT, chan INTEGER, mhz INTEGER, "
            "rssi INTEGER, cipher TEXT, vendor TEXT, first REAL, last REAL)"
        )
        conn.execute("CREATE TABLE cells(ts REAL, sim TEXT, data TEXT)")
        conn.execute("CREATE TABLE gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL)")
        conn.commit()
        return conn

    def test_multiband_pci_collision_and_telemetry_protection(self):
        now = time.time()
        conn = self._init_modern_db()
        try:
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (
                    now - 10,
                    101,
                    100,
                    json.dumps(
                        {
                            "cell_id": 100001,
                            "tac": 1010,
                            "mcc": "310",
                            "mnc": "260",
                            "earfcn": 9999,
                            "pci": 404,
                            "rsrp": -40,
                            "rssi": -35,
                            "src": "spoof",
                            "t": 12345,
                        }
                    ),
                    "tb-x704v",
                ),
            )
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (
                    now - 5,
                    101,
                    1300,
                    json.dumps(
                        {
                            "cell_id": 200002,
                            "tac": 2020,
                            "mcc": "311",
                            "mnc": "480",
                            "earfcn": 100,
                            "rsrp": -55,
                        }
                    ),
                    "tb-x704v",
                ),
            )
            conn.commit()
        finally:
            conn.close()

        self._write_state(
            [
                {"pci": 101, "earfcn": 100, "rsrp": -88, "rssi": -61, "src": "diag", "t": 1000},
                {"pci": 101, "earfcn": 1300, "rsrp": -95, "rssi": -70, "src": "diag", "t": 1001},
            ]
        )

        bundle = deck_server.s2_bundle()
        cells = bundle["state"]["lte_cells"]
        self.assertEqual(len(cells), 2)

        c100, c1300 = cells[0], cells[1]
        self.assertEqual(c100["pci"], 101)
        self.assertEqual(c100["earfcn"], 100)
        self.assertEqual(c100["rsrp"], -88)
        self.assertEqual(c100["rssi"], -61)
        self.assertEqual(c100["src"], "diag")
        self.assertEqual(c100["t"], 1000)
        self.assertEqual(c100["cell_id"], 100001)
        self.assertEqual(c100["tac"], 1010)
        self.assertEqual(c100["mcc"], "310")
        self.assertEqual(c100["mnc"], "260")

        self.assertEqual(c1300["pci"], 101)
        self.assertEqual(c1300["earfcn"], 1300)
        self.assertEqual(c1300["rsrp"], -95)
        self.assertEqual(c1300["rssi"], -70)
        self.assertEqual(c1300["src"], "diag")
        self.assertEqual(c1300["t"], 1001)
        self.assertEqual(c1300["cell_id"], 200002)
        self.assertEqual(c1300["tac"], 2020)
        self.assertEqual(c1300["mcc"], "311")
        self.assertEqual(c1300["mnc"], "480")

    def test_null_identity_values_do_not_clobber_existing_fields(self):
        now = time.time()
        conn = self._init_modern_db()
        try:
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (
                    now,
                    101,
                    100,
                    json.dumps({"cell_id": 55555, "tac": None, "mcc": None, "mnc": "410"}),
                    "tb-x704v",
                ),
            )
            conn.commit()
        finally:
            conn.close()

        self._write_state(
            [{"pci": 101, "earfcn": 100, "rsrp": -82, "tac": 777, "mcc": "310"}]
        )

        bundle = deck_server.s2_bundle()
        cell = bundle["state"]["lte_cells"][0]
        self.assertEqual(cell["cell_id"], 55555)
        self.assertEqual(cell["tac"], 777)
        self.assertEqual(cell["mcc"], "310")
        self.assertEqual(cell["mnc"], "410")

    def test_forty_plus_rows_for_serving_cell_do_not_starve_neighbor_or_other_carrier(self):
        now = time.time()
        conn = self._init_modern_db()
        try:
            # Older neighbor cell pci=202 and second carrier (pci=101, earfcn=1300)
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (
                    now - 500,
                    202,
                    500,
                    json.dumps({"cell_id": 202202, "tac": 2020, "mcc": "310", "mnc": "410"}),
                    "tb-x704v",
                ),
            )
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (
                    now - 490,
                    101,
                    1300,
                    json.dumps({"cell_id": 1011300, "tac": 1300, "mcc": "310", "mnc": "260"}),
                    "tb-x704v",
                ),
            )
            # 50 newer rows for serving cell (pci=101, earfcn=100)
            for i in range(50):
                conn.execute(
                    "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                    (
                        now - 100 + i,
                        101,
                        100,
                        json.dumps({"cell_id": 101000 + i, "tac": 100 + i, "mcc": "310", "mnc": "260"}),
                        "tb-x704v",
                    ),
                )
            conn.commit()
        finally:
            conn.close()

        self._write_state(
            [
                {"pci": 101, "earfcn": 100, "rsrp": -78},
                {"pci": 101, "earfcn": 1300, "rsrp": -91},
                {"pci": 202, "earfcn": 500, "rsrp": -99},
            ]
        )

        bundle = deck_server.s2_bundle()
        cells = bundle["state"]["lte_cells"]
        self.assertEqual(cells[0]["cell_id"], 101049)
        self.assertEqual(cells[0]["tac"], 149)
        self.assertEqual(cells[1]["cell_id"], 1011300)
        self.assertEqual(cells[1]["tac"], 1300)
        self.assertEqual(cells[2]["cell_id"], 202202)
        self.assertEqual(cells[2]["tac"], 2020)

    def test_malformed_and_non_dict_json_rows_are_isolated(self):
        now = time.time()
        conn = self._init_modern_db()
        try:
            # Valid older rows for pci=101 and pci=202
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (now - 50, 101, 100, json.dumps({"cell_id": 11111, "tac": 111}), "tb-x704v"),
            )
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (now - 40, 202, 500, json.dumps({"cell_id": 22222, "tac": 222}), "tb-x704v"),
            )
            # Newer malformed / non-object / empty-identity rows
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (now - 10, 101, 100, "{truncated json", "tb-x704v"),
            )
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (now - 5, 101, 100, json.dumps([1, 2, 3]), "tb-x704v"),
            )
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (now - 4, 101, 100, json.dumps({"earfcn": 9999}), "tb-x704v"),
            )
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (now - 2, 202, 500, '"just a string"', "tb-x704v"),
            )
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (now - 1, 202, 500, None, "tb-x704v"),
            )
            conn.commit()
        finally:
            conn.close()

        self._write_state(
            [
                {"pci": 101, "earfcn": 100, "rsrp": -85},
                {"pci": 202, "earfcn": 500, "rsrp": -92},
            ]
        )

        bundle = deck_server.s2_bundle()
        cells = bundle["state"]["lte_cells"]
        self.assertEqual(cells[0]["cell_id"], 11111)
        self.assertEqual(cells[0]["tac"], 111)
        self.assertEqual(cells[1]["cell_id"], 22222)
        self.assertEqual(cells[1]["tac"], 222)

    def test_node_id_filtering_isolates_sib1_rows(self):
        now = time.time()
        conn = self._init_modern_db()
        try:
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (now - 10, 101, 100, json.dumps({"cell_id": 111, "tac": 11}), "tb-x704v"),
            )
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (now - 5, 101, 100, json.dumps({"cell_id": 999, "tac": 99}), "scout"),
            )
            conn.commit()
        finally:
            conn.close()

        self._write_state([{"pci": 101, "earfcn": 100, "rsrp": -80}])

        b_local = deck_server.s2_bundle(node_id="tb-x704v")
        self.assertEqual(b_local["state"]["lte_cells"][0]["cell_id"], 111)
        self.assertEqual(b_local["state"]["lte_cells"][0]["tac"], 11)

        b_scout = deck_server.s2_bundle(node_id="scout")
        self.assertEqual(b_scout["state"]["lte_cells"][0]["cell_id"], 999)
        self.assertEqual(b_scout["state"]["lte_cells"][0]["tac"], 99)

        b_other = deck_server.s2_bundle(node_id="remote-empty")
        self.assertNotIn("cell_id", b_other["state"]["lte_cells"][0])

    def test_legacy_3col_sib1_unambiguous_and_ambiguous_fallback(self):
        now = time.time()
        conn = self._init_legacy_3col_db()
        try:
            # Unambiguous PCI 303 without earfcn in data
            conn.execute(
                "INSERT INTO sib1(ts, pci, data) VALUES(?,?,?)",
                (now - 20, 303, json.dumps({"cell_id": 303303, "tac": 303, "mcc": "310", "mnc": "410"})),
            )
            # Colliding PCI 101: one row with earfcn=100 in data, one without earfcn
            conn.execute(
                "INSERT INTO sib1(ts, pci, data) VALUES(?,?,?)",
                (now - 15, 101, json.dumps({"earfcn": 100, "cell_id": 101100, "tac": 100})),
            )
            conn.execute(
                "INSERT INTO sib1(ts, pci, data) VALUES(?,?,?)",
                (now - 10, 101, json.dumps({"cell_id": 101999, "tac": 999})),
            )
            # Live cell lacking earfcn on PCI 404
            conn.execute(
                "INSERT INTO sib1(ts, pci, data) VALUES(?,?,?)",
                (now - 5, 404, json.dumps({"earfcn": 5230, "cell_id": 404404, "tac": 404})),
            )
            conn.commit()
        finally:
            conn.close()

        self._write_state(
            [
                {"pci": 303, "earfcn": 66786, "rsrp": -84},
                {"pci": 101, "earfcn": 100, "rsrp": -85},
                {"pci": 101, "earfcn": 1300, "rsrp": -93},
                {"pci": 404, "rsrp": -90},
            ]
        )

        bundle = deck_server.s2_bundle()
        cells = bundle["state"]["lte_cells"]

        # Unambiguous PCI 303 falls back cleanly
        self.assertEqual(cells[0]["cell_id"], 303303)
        self.assertEqual(cells[0]["tac"], 303)
        self.assertEqual(cells[0]["earfcn"], 66786)

        # Colliding PCI 101 on earfcn=100 matches via validated earfcn in data
        self.assertEqual(cells[1]["cell_id"], 101100)
        self.assertEqual(cells[1]["tac"], 100)
        self.assertEqual(cells[1]["earfcn"], 100)

        # Colliding PCI 101 on earfcn=1300 has no exact match and PCI is ambiguous -> NOT polluted
        self.assertNotIn("cell_id", cells[2])
        self.assertNotIn("tac", cells[2])
        self.assertEqual(cells[2]["earfcn"], 1300)

        # Live cell lacking earfcn gets PCI-only identity without inventing earfcn
        self.assertEqual(cells[3]["cell_id"], 404404)
        self.assertEqual(cells[3]["tac"], 404)
        self.assertNotIn("earfcn", cells[3])

        # Remote node_id on legacy DB without node_id column must not leak local rows
        b_remote = deck_server.s2_bundle(node_id="remote-node")
        self.assertNotIn("cell_id", b_remote["state"]["lte_cells"][0])

    def test_mismatched_earfcn_row_does_not_fallback_to_single_live_cell(self):
        now = time.time()
        conn = self._init_modern_db()
        try:
            # Only earfcn=1300 exists in sib1, while live cell is on earfcn=100
            conn.execute(
                "INSERT INTO sib1(ts, pci, earfcn, data, node_id) VALUES(?,?,?,?,?)",
                (now - 5, 101, 1300, json.dumps({"cell_id": 130099, "tac": 1300}), "tb-x704v"),
            )
            conn.commit()
        finally:
            conn.close()

        self._write_state([{"pci": 101, "earfcn": 100, "rsrp": -85}])

        bundle = deck_server.s2_bundle()
        cell = bundle["state"]["lte_cells"][0]
        self.assertEqual(cell["earfcn"], 100)
        self.assertNotIn("cell_id", cell)
        self.assertNotIn("tac", cell)


if __name__ == "__main__":
    unittest.main()
