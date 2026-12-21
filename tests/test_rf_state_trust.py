#!/usr/bin/env python3
"""Unit tests for root-only rf_state.json trusted reader and consumer hardening."""

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LTE_DIR = os.path.join(DECK_DIR, "lte")
LAB_DIR = os.path.join(DECK_DIR, "lab")
for _p in (DECK_DIR, LTE_DIR, LAB_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import lte_phy_tap
import lte_watch
import rf_collector
import trusted_io


def _make_cells_db():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE cells(ts REAL, sim TEXT, data TEXT)")
    db.commit()
    return db


def _write_json(path, payload, mode=0o600):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    os.chmod(path, mode)


class TestRfStateTrust(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="rf_state_trust_")
        os.chmod(self.tmpdir, 0o700)
        self.orig_rf_side = rf_collector.SIDE
        self.orig_rf_lte_state = rf_collector.LTE_STATE
        self.orig_watch_side = lte_watch.SIDE
        rf_collector.LTE_STATE = os.path.join(self.tmpdir, "missing_lte_state.json")

    def tearDown(self):
        rf_collector.SIDE = self.orig_rf_side
        rf_collector.LTE_STATE = self.orig_rf_lte_state
        lte_watch.SIDE = self.orig_watch_side
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_default_sidecar_paths_point_under_root_only_dir(self):
        expected = "/data/adb/edge-core/rf_state.json"
        self.assertEqual(trusted_io.DEFAULT_RF_STATE_PATH, expected)
        self.assertEqual(rf_collector.SIDE, expected)
        self.assertEqual(lte_watch.SIDE, expected)
        self.assertEqual(lte_phy_tap.DEFAULT_SIDECAR_FILE, expected)
        for path in (
            rf_collector.SIDE,
            lte_watch.SIDE,
            lte_phy_tap.DEFAULT_SIDECAR_FILE,
        ):
            self.assertFalse(path.startswith("/data/local/tmp/"))

    def test_symlink_to_0666_sidecar_rejected_by_all_three_consumers(self):
        target = os.path.join(self.tmpdir, "forged_target.json")
        symlink = os.path.join(self.tmpdir, "rf_state.json")
        _write_json(
            target,
            {"sim": "INERT_MARKER_SIM", "operator": "INERT_MARKER_OP"},
            mode=0o666,
        )
        os.symlink(target, symlink)

        db = _make_cells_db()
        try:
            st = {}
            rf_collector.SIDE = symlink
            rf_collector.lte_poll(db, st)
            rows = db.execute("SELECT sim, data FROM cells").fetchall()
            self.assertEqual(rows, [])
        finally:
            db.close()

        lte_watch.SIDE = symlink
        self.assertEqual(lte_watch.sim_state(), "ABSENT")
        self.assertEqual(lte_phy_tap.read_sim_state(symlink), "ABSENT")

    def test_symlink_to_0600_valid_sidecar_rejected(self):
        target = os.path.join(self.tmpdir, "real_target.json")
        symlink = os.path.join(self.tmpdir, "rf_state.json")
        _write_json(
            target,
            {"sim": "READY", "cells": [{"pci": 208, "earfcn": 2000}]},
            mode=0o600,
        )
        os.symlink(target, symlink)

        with self.assertRaises(OSError):
            trusted_io.read_trusted_json(symlink, require_root_owner=False)

        db = _make_cells_db()
        try:
            rf_collector.SIDE = symlink
            rf_collector.lte_poll(db, {})
            self.assertEqual(db.execute("SELECT sim, data FROM cells").fetchall(), [])
        finally:
            db.close()

        lte_watch.SIDE = symlink
        self.assertEqual(lte_watch.sim_state(), "ABSENT")
        self.assertEqual(lte_phy_tap.read_sim_state(symlink), "ABSENT")

    def test_group_and_world_writable_file_rejected(self):
        for mode in (0o666, 0o664, 0o620, 0o602):
            path = os.path.join(self.tmpdir, "rf_%o.json" % mode)
            _write_json(
                path,
                {"sim": "READY", "cells": [{"pci": 10, "earfcn": 1000}]},
                mode=mode,
            )
            with self.assertRaises(PermissionError):
                trusted_io.read_trusted_json(path, require_root_owner=False)

            db = _make_cells_db()
            try:
                rf_collector.SIDE = path
                rf_collector.lte_poll(db, {})
                self.assertEqual(
                    db.execute("SELECT sim, data FROM cells").fetchall(), []
                )
            finally:
                db.close()

            lte_watch.SIDE = path
            self.assertEqual(lte_watch.sim_state(), "ABSENT")
            self.assertEqual(lte_phy_tap.read_sim_state(path), "ABSENT")

    def test_symlink_or_writable_parent_directory_rejected(self):
        real_dir = os.path.join(self.tmpdir, "real_dir")
        os.mkdir(real_dir, 0o700)
        file_in_real = os.path.join(real_dir, "rf_state.json")
        _write_json(
            file_in_real,
            {"sim": "READY", "cells": [{"pci": 1, "earfcn": 100}]},
            mode=0o600,
        )

        # Symlinked parent directory
        link_dir = os.path.join(self.tmpdir, "link_dir")
        os.symlink(real_dir, link_dir)
        via_link_dir = os.path.join(link_dir, "rf_state.json")
        with self.assertRaises(PermissionError):
            trusted_io.read_trusted_json(via_link_dir, require_root_owner=False)
        self.assertEqual(lte_phy_tap.read_sim_state(via_link_dir), "ABSENT")

        # Group-writable and world-writable parent directories
        for dmode in (0o770, 0o775, 0o777):
            os.chmod(real_dir, dmode)
            with self.assertRaises(PermissionError):
                trusted_io.read_trusted_json(file_in_real, require_root_owner=False)
            self.assertEqual(lte_phy_tap.read_sim_state(file_in_real), "ABSENT")
        os.chmod(real_dir, 0o700)

    def test_non_root_owner_rejected_when_require_root_owner_enabled(self):
        path = os.path.join(self.tmpdir, "rf_state.json")
        _write_json(
            path,
            {"sim": "READY", "cells": [{"pci": 42, "earfcn": 1800}]},
            mode=0o600,
        )
        if os.geteuid() != 0:
            with self.assertRaises(PermissionError):
                trusted_io.read_trusted_json(path, require_root_owner=True)
            with mock.patch("os.geteuid", return_value=0):
                self.assertEqual(lte_phy_tap.read_sim_state(path), "ABSENT")
                lte_watch.SIDE = path
                self.assertEqual(lte_watch.sim_state(), "ABSENT")

    def test_oversized_payload_rejected(self):
        path = os.path.join(self.tmpdir, "huge.json")
        payload = {"sim": "READY", "pad": "A" * (trusted_io.DEFAULT_MAX_BYTES + 1024)}
        _write_json(path, payload, mode=0o600)
        with self.assertRaises(ValueError):
            trusted_io.read_trusted_json(path, require_root_owner=False)
        self.assertEqual(lte_phy_tap.read_sim_state(path), "ABSENT")

    def test_non_regular_file_rejected(self):
        fifo_path = os.path.join(self.tmpdir, "rf_state.fifo")
        os.mkfifo(fifo_path, 0o600)
        with self.assertRaises(PermissionError):
            trusted_io.read_trusted_json(fifo_path, require_root_owner=False)
        self.assertEqual(lte_phy_tap.read_sim_state(fifo_path), "ABSENT")

    def test_non_allowlisted_sim_rejected_by_all_three_consumers(self):
        for bad_sim in (
            "INERT_MARKER_SIM",
            "<img src=x onerror=alert(1)>",
            "ready",
            "",
            123,
            None,
        ):
            path = os.path.join(self.tmpdir, "bad_sim.json")
            payload = {"cells": [{"pci": 208, "earfcn": 2000}]}
            if bad_sim is not None:
                payload["sim"] = bad_sim
            _write_json(path, payload, mode=0o600)

            db = _make_cells_db()
            try:
                rf_collector.SIDE = path
                rf_collector.lte_poll(db, {})
                self.assertEqual(
                    db.execute("SELECT sim, data FROM cells").fetchall(), []
                )
            finally:
                db.close()

            lte_watch.SIDE = path
            self.assertEqual(lte_watch.sim_state(), "ABSENT")
            self.assertEqual(lte_phy_tap.read_sim_state(path), "ABSENT")

    def test_invalid_cells_schema_rejected_in_rf_collector(self):
        bad_payloads = [
            {"sim": "READY"},
            {"sim": "READY", "cells": {"pci": 208, "earfcn": 2000}},
            {"sim": "READY", "cells": ["not-a-dict"]},
            {"sim": "READY", "cells": [{"pci": "208", "earfcn": 2000}]},
            {"sim": "READY", "cells": [{"pci": True, "earfcn": 2000}]},
            {"sim": "READY", "cells": [{"pci": 208, "earfcn": False}]},
            {"sim": "READY", "cells": [{"pci": 208}]},
        ]
        for idx, payload in enumerate(bad_payloads):
            path = os.path.join(self.tmpdir, "bad_cells_%d.json" % idx)
            _write_json(path, payload, mode=0o600)
            db = _make_cells_db()
            try:
                rf_collector.SIDE = path
                rf_collector.lte_poll(db, {})
                self.assertEqual(
                    db.execute("SELECT sim, data FROM cells").fetchall(),
                    [],
                    msg="Expected rejection for payload %r" % (payload,),
                )
            finally:
                db.close()

    def test_valid_root_owned_sidecar_ingestion(self):
        path = os.path.join(self.tmpdir, "rf_state.json")
        _write_json(
            path,
            {
                "sim": "READY",
                "cells": [
                    {"pci": 208, "earfcn": 2000, "extra": "ignored"},
                    {"pci": 310, "earfcn": 5110},
                ],
            },
            mode=0o600,
        )

        # Simulate root-owned directory and file under root execution
        real_lstat = os.lstat
        real_fstat = os.fstat

        def _root_stat_result(st_res):
            return os.stat_result(
                (
                    st_res.st_mode,
                    st_res.st_ino,
                    st_res.st_dev,
                    st_res.st_nlink,
                    0,  # st_uid = root
                    0,  # st_gid = root
                    st_res.st_size,
                    st_res.st_atime,
                    st_res.st_mtime,
                    st_res.st_ctime,
                )
            )

        with (
            mock.patch("os.geteuid", return_value=0),
            mock.patch(
                "os.lstat", side_effect=lambda p: _root_stat_result(real_lstat(p))
            ),
            mock.patch(
                "os.fstat", side_effect=lambda fd: _root_stat_result(real_fstat(fd))
            ),
        ):
            lte_watch.SIDE = path
            self.assertEqual(lte_watch.sim_state(), "READY")
            self.assertEqual(lte_phy_tap.read_sim_state(path), "READY")

            db = _make_cells_db()
            try:
                rf_collector.SIDE = path
                rf_collector.lte_poll(db, {})
                rows = db.execute("SELECT sim, data FROM cells").fetchall()
                self.assertEqual(len(rows), 1)
                sim_val, data_json = rows[0]
                self.assertEqual(sim_val, "READY")
                parsed_cells = json.loads(data_json)
                self.assertEqual(
                    parsed_cells,
                    [{"pci": 208, "earfcn": 2000}, {"pci": 310, "earfcn": 5110}],
                )
            finally:
                db.close()

    def test_all_allowlisted_sim_tokens_accepted(self):
        path = os.path.join(self.tmpdir, "rf_state.json")
        for token in trusted_io.ALLOWED_SIM_STATES:
            _write_json(path, {"sim": token, "cells": []}, mode=0o600)
            lte_watch.SIDE = path
            self.assertEqual(lte_watch.sim_state(), token)
            self.assertEqual(lte_phy_tap.read_sim_state(path), token)

    def test_allowlisted_scout_metadata_preserved_and_unknown_keys_stripped(self):
        path = os.path.join(self.tmpdir, "scout_b66.json")
        scout_cell = {
            "pci": 281,
            "earfcn": 66786,
            "rsrp": -94.5,
            "rsrq": -11.2,
            "rssi": -68,
            "sinr": 12.5,
            "mcc": 310,
            "mnc": 410,
            "tac": 12345,
            "cell_id": 146800641,
            "band": "B66",
            "node_id": "scout-node-01",
            "source": "scout-lte",
            "ts": 1735000000.5,
            "extra": "ignored",
            "nested": {"drop": True},
        }
        second_cell = {
            "pci": 102,
            "earfcn": 5110,
            "band": 12,
            "rsrp": -102,
            "unknown_flag": 999,
        }
        _write_json(
            path,
            {"sim": "READY", "cells": [scout_cell, second_cell]},
            mode=0o600,
        )

        sim, cells = trusted_io.read_rf_state(path, require_root_owner=False)
        self.assertEqual(sim, "READY")
        expected_first = {
            "pci": 281,
            "earfcn": 66786,
            "rsrp": -94.5,
            "rsrq": -11.2,
            "rssi": -68,
            "sinr": 12.5,
            "mcc": 310,
            "mnc": 410,
            "tac": 12345,
            "cell_id": 146800641,
            "band": "B66",
            "node_id": "scout-node-01",
            "source": "scout-lte",
            "ts": 1735000000.5,
        }
        expected_second = {
            "pci": 102,
            "earfcn": 5110,
            "band": 12,
            "rsrp": -102,
        }
        self.assertEqual(cells, [expected_first, expected_second])

        db = _make_cells_db()
        try:
            rf_collector.SIDE = path
            rf_collector.lte_poll(db, {})
            rows = db.execute("SELECT sim, data FROM cells").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], "READY")
            self.assertEqual(json.loads(rows[0][1]), [expected_first, expected_second])
        finally:
            db.close()

    def test_invalid_allowlisted_optional_fields_rejected(self):
        invalid_entries = [
            {"pci": 281, "earfcn": 66786, "rsrp": True},
            {"pci": 281, "earfcn": 66786, "rsrq": False},
            {"pci": 281, "earfcn": 66786, "rsrp": -200},
            {"pci": 281, "earfcn": 66786, "rsrp": 5},
            {"pci": 281, "earfcn": 66786, "rsrp": None},
            {"pci": 281, "earfcn": 66786, "rsrp": "-95"},
            {"pci": 281, "earfcn": 66786, "rsrq": -60},
            {"pci": 281, "earfcn": 66786, "rssi": 50},
            {"pci": 281, "earfcn": 66786, "sinr": 100},
            {"pci": 281, "earfcn": 66786, "mcc": True},
            {"pci": 281, "earfcn": 66786, "mcc": "310"},
            {"pci": 281, "earfcn": 66786, "mcc": 1000},
            {"pci": 281, "earfcn": 66786, "mnc": -1},
            {"pci": 281, "earfcn": 66786, "tac": 0x1000000},
            {"pci": 281, "earfcn": 66786, "cell_id": -5},
            {"pci": 281, "earfcn": 66786, "band": True},
            {"pci": 281, "earfcn": 66786, "band": 0},
            {"pci": 281, "earfcn": 66786, "band": 513},
            {"pci": 281, "earfcn": 66786, "band": 66.5},
            {"pci": 281, "earfcn": 66786, "band": ""},
            {"pci": 281, "earfcn": 66786, "band": "B66\n"},
            {"pci": 281, "earfcn": 66786, "band": "B" * 33},
            {"pci": 281, "earfcn": 66786, "node_id": "scout\x00node"},
            {"pci": 281, "earfcn": 66786, "node_id": "scout\tnode"},
            {"pci": 281, "earfcn": 66786, "node_id": "   "},
            {"pci": 281, "earfcn": 66786, "node_id": "n" * 65},
            {"pci": 281, "earfcn": 66786, "node_id": 42},
            {"pci": 281, "earfcn": 66786, "source": "src\r\n"},
            {"pci": 281, "earfcn": 66786, "ts": True},
            {"pci": 281, "earfcn": 66786, "ts": 0},
            {"pci": 281, "earfcn": 66786, "ts": -100},
            {"pci": 281, "earfcn": 66786, "ts": 1700000000000},
            {"pci": 281, "earfcn": 66786, "ts": float("nan")},
            {"pci": 281, "earfcn": 66786, "ts": float("inf")},
            {"pci": 281, "earfcn": 66786, "rsrp": float("nan")},
        ]
        for idx, bad_cell in enumerate(invalid_entries):
            with self.assertRaises(ValueError, msg="Expected ValueError for %r" % (bad_cell,)):
                trusted_io.validate_cells([bad_cell])

            path = os.path.join(self.tmpdir, "bad_opt_%d.json" % idx)
            _write_json(path, {"sim": "READY", "cells": [bad_cell]}, mode=0o600)
            db = _make_cells_db()
            try:
                rf_collector.SIDE = path
                rf_collector.lte_poll(db, {})
                self.assertEqual(
                    db.execute("SELECT sim, data FROM cells").fetchall(),
                    [],
                    msg="Expected 0 rows inserted for %r" % (bad_cell,),
                )
            finally:
                db.close()

    def test_index_html_escapes_d_sim_in_lte_truth_sinks(self):
        index_path = os.path.join(DECK_DIR, "index.html")
        with open(index_path, "r", encoding="utf-8") as fh:
            html = fh.read()
        self.assertIn('kv0.innerHTML="<div>SIM: <b>"+esc(d.sim||"ABSENT")+"</b></div>"', html)
        self.assertIn('h+="<div>SIM: <b>"+esc(d.sim||"ABSENT")+"</b>', html)
        self.assertNotIn('"<div>SIM: <b>"+(d.sim||"ABSENT")+"</b>', html)


if __name__ == "__main__":
    unittest.main()
