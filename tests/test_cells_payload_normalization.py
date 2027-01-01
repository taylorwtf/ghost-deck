#!/usr/bin/env python3
"""Unit and loopback regression tests for cells.data payload normalization."""

import http.server
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.request

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import rf_collector  # noqa: E402


def _init_full_rfdb(db_path):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS wifi(
            bssid TEXT, ssid TEXT, chan INTEGER, mhz INTEGER, rssi INTEGER,
            cipher TEXT, vendor TEXT, first REAL, last REAL, PRIMARY KEY(bssid)
        );
        CREATE TABLE IF NOT EXISTS events(ts REAL, src TEXT, kind TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS cells(ts REAL, sim TEXT, data TEXT);
        CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT, ts REAL, v REAL);
        CREATE TABLE IF NOT EXISTS watch(key TEXT, ts REAL);
        CREATE TABLE IF NOT EXISTS notes(key TEXT, txt TEXT);
        CREATE TABLE IF NOT EXISTS gnss(ts REAL, lat REAL, lon REAL, alt REAL, sats INTEGER, cn0 REAL);
        CREATE TABLE IF NOT EXISTS phy(ts REAL, rssi INTEGER);
        CREATE TABLE IF NOT EXISTS mib(ts REAL, json TEXT);
        """
    )
    conn.commit()
    return conn


class TestParseCellsPayload(unittest.TestCase):
    """Unit tests for deck_server._parse_cells_payload()."""

    def test_json_list_of_cell_dicts(self):
        payload = json.dumps([
            {"pci": 101, "earfcn": 5180},
            {"pci": 0, "earfcn": 0},
            {"pci": 202},
            {"earfcn": 1950},
        ])
        parsed = deck_server._parse_cells_payload(payload)
        self.assertEqual(len(parsed), 4)
        self.assertEqual(parsed[0]["pci"], 101)
        self.assertEqual(parsed[1], {"pci": 0, "earfcn": 0})
        self.assertEqual(parsed[2], {"pci": 202})
        self.assertEqual(parsed[3], {"earfcn": 1950})

    def test_dict_with_cells_list_filters_invalid_items(self):
        payload = json.dumps({
            "sim": "READY",
            "cells": [
                {"pci": 12, "earfcn": 5180},
                "not-a-dict",
                123,
                None,
                {},
                {"foo": "bar"},
                {"pci": None, "earfcn": None},
                {"pci": 34, "earfcn": 1950},
            ],
        })
        parsed = deck_server._parse_cells_payload(payload)
        self.assertEqual(
            parsed,
            [
                {"pci": 12, "earfcn": 5180},
                {"pci": 34, "earfcn": 1950},
            ],
        )

    def test_single_cell_dict_shapes(self):
        c1 = {"pci": 77, "earfcn": 5180, "sim": "READY"}
        c2 = {"pci": 0}
        c3 = {"earfcn": 600}
        self.assertEqual(deck_server._parse_cells_payload(json.dumps(c1)), [c1])
        self.assertEqual(deck_server._parse_cells_payload(json.dumps(c2)), [c2])
        self.assertEqual(deck_server._parse_cells_payload(json.dumps(c3)), [c3])

    def test_invalid_json_and_non_cell_payloads_return_empty_list(self):
        bad_inputs = [
            None,
            123,
            "",
            "{not valid json",
            "null",
            "42",
            '"just a string"',
            "[]",
            "{}",
            json.dumps({"sim": "ABSENT", "gnss": {"lat": 37.0}}),
            json.dumps({"sim": "ABSENT", "cells": []}),
            json.dumps({"sim": "ABSENT", "cells": "not-a-list"}),
            json.dumps(["a", 1, None, {}, {"status": "ok"}]),
        ]
        for raw in bad_inputs:
            self.assertEqual(
                deck_server._parse_cells_payload(raw),
                [],
                f"Expected [] for payload {raw!r}",
            )


class TestRfCollectorLtePoll(unittest.TestCase):
    """Unit tests for rf_collector.lte_poll() sidecar normalization."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_collector_lte_poll_")
        os.chmod(self.tmpdir, 0o700)
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.side_path = os.path.join(self.tmpdir, "rf_state.json")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")

        self._orig_db = rf_collector.DB
        self._orig_side = rf_collector.SIDE
        self._orig_lte_state = rf_collector.LTE_STATE

        rf_collector.DB = self.db_path
        rf_collector.SIDE = self.side_path
        rf_collector.LTE_STATE = self.lte_state_path
        self.db = rf_collector.db_init()

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        rf_collector.DB = self._orig_db
        rf_collector.SIDE = self._orig_side
        rf_collector.LTE_STATE = self._orig_lte_state
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_sidecar(self, obj):
        with open(self.side_path, "w") as f:
            json.dump(obj, f)
        os.chmod(self.side_path, 0o600)

    def test_normalize_sidecar_cells_helper_shapes(self):
        self.assertEqual(
            rf_collector._normalize_sidecar_cells({
                "sim": "READY",
                "cells": [
                    {"pci": 101, "earfcn": 5180},
                    "bad-entry",
                    {"non_cell": True},
                    {"pci": 202, "earfcn": 1950},
                ],
            }),
            [{"pci": 101, "earfcn": 5180}, {"pci": 202, "earfcn": 1950}],
        )
        single = {"sim": "ABSENT", "pci": 303, "earfcn": 5230}
        self.assertEqual(rf_collector._normalize_sidecar_cells(single), [single])
        self.assertEqual(
            rf_collector._normalize_sidecar_cells([
                {"pci": 404, "earfcn": 600},
                "junk",
                {"pci": 0, "earfcn": 5180},
            ]),
            [{"pci": 404, "earfcn": 600}, {"pci": 0, "earfcn": 5180}],
        )

    def test_valid_trusted_sidecar_stores_canonical_json_list(self):
        self._write_sidecar({
            "sim": "READY",
            "cells": [
                {"pci": 101, "earfcn": 5180},
                {"pci": 0, "earfcn": 1950},
            ],
        })
        st = {}
        rf_collector.lte_poll(self.db, st)

        rows = self.db.execute("SELECT sim, data FROM cells").fetchall()
        self.assertEqual(len(rows), 1)
        sim, raw = rows[0]
        self.assertEqual(sim, "READY")
        decoded = json.loads(raw)
        self.assertIsInstance(decoded, list)
        self.assertEqual(
            decoded,
            [{"pci": 101, "earfcn": 5180}, {"pci": 0, "earfcn": 1950}],
        )

    def test_skips_insert_when_no_valid_cells_exist(self):
        empty_payloads = [
            {"sim": "ABSENT", "gnss": {"lat": 37.7, "lon": -122.4}},
            {"sim": "ABSENT", "cells": []},
            {"sim": "ABSENT", "cells": ["bad", 42, {}, {"foo": "bar"}]},
            {"sim": "ABSENT", "pci": 303, "earfcn": 5230},
            [],
            ["not", "cells", {}],
        ]
        for payload in empty_payloads:
            self._write_sidecar(payload)
            rf_collector.lte_poll(self.db, {})

        # Also test malformed JSON in sidecar
        with open(self.side_path, "w") as f:
            f.write("{broken json")
        os.chmod(self.side_path, 0o600)
        rf_collector.lte_poll(self.db, {})

        count = self.db.execute("SELECT COUNT(*) FROM cells").fetchone()[0]
        self.assertEqual(count, 0)


class TestLoopbackChartEndpointsMixedCells(unittest.TestCase):
    """Loopback HTTP regression tests for /api/field, /api/lte_truth, and /api/hist."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="deck_cells_loopback_")
        os.chmod(self.tmpdir, 0o700)
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.side_path = os.path.join(self.tmpdir, "rf_state.json")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")

        self.token = "test-cells-payload-token-0123456789abcdef"
        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_collector_db = rf_collector.DB
        self._orig_side = rf_collector.SIDE
        self._orig_lte_state = rf_collector.LTE_STATE

        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token
        rf_collector.DB = self.db_path
        rf_collector.SIDE = self.side_path
        rf_collector.LTE_STATE = self.lte_state_path

        self.conn = _init_full_rfdb(self.db_path)
        now = time.time()

        # 1) Canonical lte_decode.py list rows spanning >= 3 minutes (for field_bundle)
        for idx, offset in enumerate((600, 480, 360, 240)):
            mib_val = {"bw": 20, "sfn": 100 + idx}
            self.conn.execute(
                "INSERT INTO cells VALUES(?,?,?)",
                (
                    now - offset,
                    "ABSENT",
                    json.dumps([
                        {"pci": 101, "earfcn": 5180, "mib": mib_val},
                        "stray-non-dict",
                        {"not_a_cell": True},
                    ]),
                ),
            )

        # 2) Legacy dict-with-cells rows spanning >= 3 minutes
        for offset in (540, 420, 300):
            self.conn.execute(
                "INSERT INTO cells VALUES(?,?,?)",
                (
                    now - offset,
                    "READY",
                    json.dumps({
                        "sim": "READY",
                        "cells": [{"pci": 202, "earfcn": 1950}],
                    }),
                ),
            )

        # 3) Legacy single-cell dict rows spanning >= 3 minutes
        for offset in (510, 390, 270):
            self.conn.execute(
                "INSERT INTO cells VALUES(?,?,?)",
                (
                    now - offset,
                    "READY",
                    json.dumps({"sim": "READY", "pci": 303, "earfcn": 600}),
                ),
            )

        # 4) Malformed JSON row + metadata-only dict row (must be skipped safely)
        self.conn.execute(
            "INSERT INTO cells VALUES(?,?,?)",
            (now - 200, "READY", "{malformed json"),
        )
        self.conn.execute(
            "INSERT INTO cells VALUES(?,?,?)",
            (now - 180, "READY", json.dumps({"sim": "READY", "status": "idle"})),
        )

        # 5) Supporting tables for /api/lte_truth, /api/hist, and /api/field
        self.conn.execute(
            "INSERT INTO mib VALUES(?,?)",
            (now - 120, json.dumps({"bw": 20, "phich": "normal"})),
        )
        self.conn.execute("INSERT INTO phy VALUES(?,?)", (now - 120, -78))
        self.conn.execute(
            "INSERT INTO events VALUES(?,?,?,?)",
            (now - 120, "lte", "NEW_CELL", "pci=101 earfcn=5180"),
        )
        self.conn.commit()

        # 6) Also ingest a fresh sidecar payload via rf_collector.lte_poll()
        with open(self.side_path, "w") as f:
            json.dump(
                {"sim": "NOT_READY", "cells": [{"pci": 404, "earfcn": 5230}]},
                f,
            )
        os.chmod(self.side_path, 0o600)
        rf_collector.lte_poll(self.conn, {})

        # Start loopback HTTP server
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        try:
            self.conn.close()
        except Exception:
            pass
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        rf_collector.DB = self._orig_collector_db
        rf_collector.SIDE = self._orig_side
        rf_collector.LTE_STATE = self._orig_lte_state
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_json(self, path):
        url = f"http://127.0.0.1:{self.port}{path}"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_api_field_returns_200_with_mixed_lte_rows(self):
        status, data = self._get_json("/api/field")
        self.assertEqual(status, 200)
        lte_keys = {k["k"] for k in data["keys"] if k["kind"] == "lte"}
        self.assertIn("L:101:5180", lte_keys)
        self.assertIn("L:202:1950", lte_keys)
        self.assertIn("L:303:600", lte_keys)
        self.assertTrue(any(e["rule"] == "NEW_CELL" for e in data["evts"]))

    def test_api_lte_truth_returns_200_with_cells_sim_and_mib(self):
        status, data = self._get_json("/api/lte_truth")
        self.assertEqual(status, 200)
        self.assertEqual(data["hours"], 24)
        self.assertEqual(data["sim"], "NOT_READY")
        self.assertIsNotNone(data["sim_ts"])
        self.assertEqual(data["mib"], {"bw": 20, "phich": "normal"})
        self.assertIsNotNone(data["mib_ts"])
        pcis = {c["pci"] for c in data["cells"]}
        self.assertTrue({101, 202, 303, 404}.issubset(pcis))

    def test_api_hist_returns_200_with_cellcounts_and_events(self):
        status, data = self._get_json("/api/hist")
        self.assertEqual(status, 200)
        self.assertTrue(len(data["phy"]) >= 1)
        self.assertTrue(len(data["cellcounts"]) >= 1)
        total_cells_seen = sum(cnt for _, cnt in data["cellcounts"])
        self.assertGreaterEqual(total_cells_seen, 4)
        self.assertEqual(data["events"], [])

    def test_csv_export_cells_behavior_unchanged(self):
        csv_out = deck_server.csv_export("cells")
        lines = csv_out.splitlines()
        self.assertEqual(lines[0], "ts,sim,data")
        self.assertGreater(len(lines), 1)

    def test_field_bundle_does_not_mask_unexpected_db_errors(self):
        orig = deck_server.RFDB
        empty_db = os.path.join(self.tmpdir, "empty_schema.db")
        conn = sqlite3.connect(empty_db)
        conn.close()
        try:
            deck_server.RFDB = empty_db
            empty_bundle = deck_server.field_bundle()
            self.assertEqual(empty_bundle["keys"], [])
            self.assertEqual(empty_bundle["evts"], [])
            self.assertEqual(empty_bundle["watch"], [])
        finally:
            deck_server.RFDB = orig

        with unittest.mock.patch.object(
            deck_server, "s2_db", side_effect=RuntimeError("unexpected db failure")
        ):
            with self.assertRaises(RuntimeError):
                deck_server.field_bundle()


class TestSidecarStateTableAndReaders(unittest.TestCase):
    """Tests for sidecar_state persistence, SIM fallback, and live mixed-table endpoints."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="deck_sidecar_state_")
        os.chmod(self.tmpdir, 0o700)
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.side_path = os.path.join(self.tmpdir, "rf_state.json")
        self.lte_state_path = os.path.join(self.tmpdir, "lte_state.json")
        self.token = "test-sidecar-state-token-0123456789abcdef"

        self._orig_rfdb = deck_server.RFDB
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_collector_db = rf_collector.DB
        self._orig_side = rf_collector.SIDE
        self._orig_lte_state = rf_collector.LTE_STATE

        deck_server.RFDB = self.db_path
        deck_server.AUTH_TOKEN = self.token
        rf_collector.DB = self.db_path
        rf_collector.SIDE = self.side_path
        rf_collector.LTE_STATE = self.lte_state_path

    def tearDown(self):
        deck_server.RFDB = self._orig_rfdb
        deck_server.AUTH_TOKEN = self._orig_token
        rf_collector.DB = self._orig_collector_db
        rf_collector.SIDE = self._orig_side
        rf_collector.LTE_STATE = self._orig_lte_state
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_sidecar(self, obj):
        with open(self.side_path, "w", encoding="utf-8") as fh:
            json.dump(obj, fh)
        os.chmod(self.side_path, 0o600)

    def test_db_init_creates_sidecar_state_table_and_index(self):
        db = rf_collector.db_init()
        try:
            cols = [r[1] for r in db.execute("PRAGMA table_info(sidecar_state)").fetchall()]
            self.assertEqual(cols, ["ts", "sim", "data"])
            indexes = {
                r[0]
                for r in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='index'"
                ).fetchall()
            }
            self.assertIn("idx_sidecar_state_ts", indexes)
            self.assertIn("sidecar_state", rf_collector.TABLE_RETENTION_S)
        finally:
            db.close()

    def test_lte_poll_stores_raw_sidecar_losslessly_and_filters_cells(self):
        db = rf_collector.db_init()
        try:
            # 1) GNSS/BLE-only sidecar (no cells): saved in sidecar_state, not in cells
            gnss_payload = {
                "sim": "READY",
                "gnss": {"lat": 37.7749, "lon": -122.4194, "sats": 11},
                "ble": [{"addr": "aa:bb:cc:dd:ee:ff", "rssi": -61}],
            }
            self._write_sidecar(gnss_payload)
            rf_collector.lte_poll(db, {})

            sc_rows = db.execute("SELECT sim, data FROM sidecar_state").fetchall()
            self.assertEqual(len(sc_rows), 1)
            self.assertEqual(sc_rows[0][0], "READY")
            self.assertEqual(json.loads(sc_rows[0][1]), gnss_payload)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 0)

            # 2) Full sidecar with GNSS + cells: raw saved in sidecar_state, list in cells
            full_payload = {
                "sim": "NOT_READY",
                "gnss": {"lat": 37.78, "lon": -122.42},
                "cells": [{"pci": 155, "earfcn": 5180, "extra": "kept_in_sidecar"}],
            }
            self._write_sidecar(full_payload)
            rf_collector.lte_poll(db, {})

            sc_rows = db.execute("SELECT sim, data FROM sidecar_state ORDER BY ts").fetchall()
            self.assertEqual(len(sc_rows), 2)
            self.assertEqual(sc_rows[1][0], "NOT_READY")
            self.assertEqual(json.loads(sc_rows[1][1]), full_payload)

            cell_rows = db.execute("SELECT sim, data FROM cells").fetchall()
            self.assertEqual(len(cell_rows), 1)
            self.assertEqual(cell_rows[0][0], "NOT_READY")
            self.assertEqual(json.loads(cell_rows[0][1]), [{"pci": 155, "earfcn": 5180}])

            # 3) Non-allowlisted SIM is rejected from both tables
            self._write_sidecar({"sim": "INVALID_SIM", "gnss": {"lat": 1.0}})
            rf_collector.lte_poll(db, {})
            self.assertEqual(db.execute("SELECT COUNT(*) FROM sidecar_state").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 1)
        finally:
            db.close()

    def test_lte_truth_reads_sim_from_sidecar_state_with_cells_fallback(self):
        # Case A: sidecar_state absent -> falls back cleanly to cells.sim without OperationalError
        conn = _init_full_rfdb(self.db_path)
        now = time.time()
        conn.execute(
            "INSERT INTO cells VALUES(?,?,?)",
            (now - 60, "PIN_REQUIRED", json.dumps([{"pci": 101, "earfcn": 5180}])),
        )
        conn.commit()
        conn.close()

        truth_no_sc = deck_server.lte_truth(hours=24)
        self.assertEqual(truth_no_sc["sim"], "PIN_REQUIRED")
        self.assertIsNotNone(truth_no_sc["sim_ts"])
        self.assertEqual(len(truth_no_sc["cells"]), 1)

        # Case B: sidecar_state exists but empty -> still falls back to cells.sim
        conn = sqlite3.connect(self.db_path)
        conn.execute("CREATE TABLE sidecar_state(ts REAL, sim TEXT, data TEXT)")
        conn.commit()
        conn.close()

        truth_empty_sc = deck_server.lte_truth(hours=24)
        self.assertEqual(truth_empty_sc["sim"], "PIN_REQUIRED")

        # Case C: sidecar_state has live snapshots -> latest sidecar_state.sim wins
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO sidecar_state VALUES(?,?,?)",
            (now - 30, "ABSENT", json.dumps({"sim": "ABSENT"})),
        )
        conn.execute(
            "INSERT INTO sidecar_state VALUES(?,?,?)",
            (now - 10, "READY", json.dumps({"sim": "READY", "gnss": {"sats": 9}})),
        )
        conn.commit()
        conn.close()

        truth_with_sc = deck_server.lte_truth(hours=24)
        self.assertEqual(truth_with_sc["sim"], "READY")
        self.assertAlmostEqual(truth_with_sc["sim_ts"], now - 10, places=3)
        self.assertEqual(len(truth_with_sc["cells"]), 1)

    def test_live_sidecar_and_cells_endpoints_return_200(self):
        db = rf_collector.db_init()
        now = time.time()
        try:
            db.execute("CREATE TABLE IF NOT EXISTS phy(ts REAL, rssi INTEGER)")
            db.execute("CREATE TABLE IF NOT EXISTS mib(ts REAL, json TEXT)")
            # Legacy dict row in cells + valid DIAG list rows spanning >= 3 minutes
            db.execute(
                "INSERT INTO cells(ts,sim,data) VALUES(?,?,?)",
                (now - 500, "ABSENT", json.dumps({"sim": "ABSENT", "gnss": {"lat": 37.0}})),
            )
            for offset in (420, 300, 180):
                db.execute(
                    "INSERT INTO cells(ts,sim,data) VALUES(?,?,?)",
                    (now - offset, "ABSENT", json.dumps([{"pci": 222, "earfcn": 5180}])),
                )
            db.execute("INSERT INTO phy VALUES(?,?)", (now - 120, -75))
            db.execute("INSERT INTO mib VALUES(?,?)", (now - 120, json.dumps({"bw": 20})))
            db.execute(
                "INSERT INTO events(ts,src,kind,data) VALUES(?,?,?,?)",
                (now - 120, "lte", "NEW_CELL", "pci=222 earfcn=5180"),
            )
            db.commit()

            # Live sidecar snapshot via lte_poll
            self._write_sidecar(
                {"sim": "READY", "gnss": {"lat": 37.7, "lon": -122.4}, "cells": [{"pci": 333, "earfcn": 1950}]}
            )
            rf_collector.lte_poll(db, {})
        finally:
            db.close()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            headers = {"Authorization": f"Bearer {self.token}"}
            for path in ("/api/field", "/api/lte_truth", "/api/hist"):
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers)
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                if path == "/api/field":
                    lte_keys = {k["k"] for k in body["keys"] if k["kind"] == "lte"}
                    self.assertIn("L:222:5180", lte_keys)
                    self.assertTrue(any(e["rule"] == "NEW_CELL" for e in body["evts"]))
                elif path == "/api/lte_truth":
                    self.assertEqual(body["sim"], "READY")
                    pcis = {c["pci"] for c in body["cells"]}
                    self.assertTrue({222, 333}.issubset(pcis))
                elif path == "/api/hist":
                    self.assertGreaterEqual(len(body["cellcounts"]), 1)
                    self.assertIn("events", body)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
