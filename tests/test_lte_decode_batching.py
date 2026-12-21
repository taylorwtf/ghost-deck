import io
import json
import os
import sqlite3
import struct
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest import mock

DECK_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "deck"))
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import lte_decode
import ld_test


def _dlf_packet(log_type, body, q_ts=0x0010000000000000):
    ln = 12 + len(body)
    return struct.pack("<HHQ", ln, log_type, q_ts) + body


def _rrc_ota_body(pci, earfcn, sfn, chtype, msg):
    # ev=2 (<8) -> 6B prefix + "<HHBH" (7B) header + msg
    return struct.pack("<BBBBH", 2, 10, 0, 0, pci) + struct.pack(
        "<HHBH", earfcn, sfn, chtype, len(msg)
    ) + msg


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
        return {
            "message": (
                "c1",
                ("paging", {"pagingRecordList": [{"ue": 1}, {"ue": 2}]}),
            )
        }
    if cls_name == "BCCH_DL_SCH_Message" and data.startswith(b"SIB1"):
        idx = int(data.decode("ascii").split("_")[-1])
        return {
            "message": (
                "c1",
                (
                    "systemInformationBlockType1",
                    {
                        "cellAccessRelatedInfo": {
                            "cellIdentity": (1000 + idx, 28),
                            "trackingAreaCode": (200 + idx, 16),
                            "plmn-IdentityList": [
                                {
                                    "plmn-Identity": {
                                        "mcc": [3, 1, 0],
                                        "mnc": [4, 1, 0],
                                    },
                                    "cellReservedForOperatorUse": "notReserved",
                                }
                            ],
                        }
                    },
                ),
            )
        }
    return None


class _SpyConnection:
    def __init__(self, real_conn, fail_on_commit=False):
        self._conn = real_conn
        self._fail_on_commit = fail_on_commit
        self.executed = []
        self.executemany_calls = []
        self.closed = False

    @property
    def in_transaction(self):
        return self._conn.in_transaction

    def execute(self, sql, *args):
        self.executed.append(sql)
        if self._fail_on_commit and sql.strip().upper() == "COMMIT":
            raise sqlite3.OperationalError("simulated commit failure")
        return self._conn.execute(sql, *args)

    def executemany(self, sql, seq):
        rows = list(seq)
        self.executemany_calls.append((sql, rows))
        return self._conn.executemany(sql, rows)

    def close(self):
        self.closed = True
        return self._conn.close()


class TestLteDecodeBatching(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ring_dir = os.path.join(self.tmp.name, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self.db_path = os.path.join(self.tmp.name, "rf.db")
        self.paths = {
            "RING": self.ring_dir,
            "RINGS": [self.ring_dir],
            "RFDB": self.db_path,
            "PHY_F": os.path.join(self.tmp.name, "phy_rssi.json"),
            "LTE_STATE": os.path.join(self.tmp.name, "lte_state.json"),
            "STATE_F": os.path.join(self.tmp.name, "decode_state.json"),
            "CELLS_F": os.path.join(self.tmp.name, "decoded_cells.json"),
            "MIB_F": os.path.join(self.tmp.name, "mib_obs.json"),
            "PAGE_F": os.path.join(self.tmp.name, "paging_obs.json"),
        }

    def tearDown(self):
        self.tmp.cleanup()

    def _write_multi_file_dlfs(self):
        file1 = os.path.join(self.ring_dir, "0001.dlf")
        file2 = os.path.join(self.ring_dir, "0002.dlf")
        base_q = ((1700000000 - lte_decode.QC_EPOCH) * 50) << 20
        self._phy_qs = [
            base_q + (14 << 16),
            base_q + (15 << 16),
            base_q + (16 << 16),
        ]
        p1 = b"".join([
            _dlf_packet(lte_decode.LOG_PHY_SERING, _phy_body(-85), q_ts=self._phy_qs[0]),
            _dlf_packet(lte_decode.LOG_PHY_SERING, _phy_body(-90), q_ts=self._phy_qs[1]),
            _dlf_packet(lte_decode.LOG_PCCH_V9, b"PCCH_V9", q_ts=self._phy_qs[1]),
            _dlf_packet(
                lte_decode.LOG_RRC_OTA,
                _rrc_ota_body(101, 2100, 10, lte_decode.CH_BCCH_BCH, b"MIB_1"),
                q_ts=self._phy_qs[1],
            ),
            _dlf_packet(
                lte_decode.LOG_RRC_OTA,
                _rrc_ota_body(101, 2100, 11, lte_decode.CH_BCCH_DLSCH, b"SIB1_1"),
                q_ts=self._phy_qs[1],
            ),
        ])
        p2 = b"".join([
            _dlf_packet(lte_decode.LOG_PHY_SERING, _phy_body(-82), q_ts=self._phy_qs[2]),
            _dlf_packet(
                lte_decode.LOG_RRC_OTA,
                _rrc_ota_body(102, 2200, 12, lte_decode.CH_BCCH_BCH, b"MIB_2"),
                q_ts=self._phy_qs[2],
            ),
            _dlf_packet(
                lte_decode.LOG_RRC_OTA,
                _rrc_ota_body(102, 2200, 13, lte_decode.CH_PCCH, b"PCCH_2"),
                q_ts=self._phy_qs[2],
            ),
            _dlf_packet(
                lte_decode.LOG_RRC_OTA,
                _rrc_ota_body(102, 2200, 14, lte_decode.CH_BCCH_DLSCH, b"SIB1_2"),
                q_ts=self._phy_qs[2],
            ),
        ])
        with open(file1, "wb") as f:
            f.write(p1)
        with open(file2, "wb") as f:
            f.write(p2)
        return {"0001.dlf": len(p1), "0002.dlf": len(p2)}

    def _run_decode_with_spy(self, mod, fail_on_commit=False):
        connect_calls = []
        spies = []
        real_connect = sqlite3.connect

        def spy_connect(*args, **kwargs):
            connect_calls.append((args, kwargs))
            spy = _SpyConnection(real_connect(*args, **kwargs), fail_on_commit=fail_on_commit)
            spies.append(spy)
            return spy

        stdout_buf = io.StringIO()
        stderr_buf = io.StringIO()
        patch_paths = {k: v for k, v in self.paths.items() if hasattr(mod, k)}
        if hasattr(mod, "RINGS"):
            patch_paths["RINGS"] = [self.ring_dir]
        with mock.patch.multiple(mod, **patch_paths), \
             mock.patch.object(mod, "_adec", side_effect=_fake_adec), \
             mock.patch.object(mod.sqlite3, "connect", side_effect=spy_connect), \
             redirect_stdout(stdout_buf), \
             redirect_stderr(stderr_buf):
            mod.decode_once()
        return connect_calls, spies, stdout_buf.getvalue(), stderr_buf.getvalue()

    def test_multi_packet_multi_file_single_connection_all_six_tables(self):
        sizes = self._write_multi_file_dlfs()
        connect_calls, spies, out, err = self._run_decode_with_spy(lte_decode)

        self.assertEqual(err, "")
        self.assertEqual(len(connect_calls), 1)
        self.assertEqual(connect_calls[0][0], (self.db_path,))
        self.assertEqual(connect_calls[0][1].get("timeout"), 15)

        spy = spies[0]
        self.assertTrue(spy.closed)
        self.assertIn("PRAGMA journal_mode=WAL", spy.executed)
        self.assertIn("PRAGMA synchronous=NORMAL", spy.executed)
        self.assertIn("PRAGMA busy_timeout=15000", spy.executed)
        self.assertIn("BEGIN IMMEDIATE", spy.executed)
        self.assertIn("COMMIT", spy.executed)

        tables_via_executemany = {sql.split()[2].split("(")[0] if "OR REPLACE" not in sql else sql.split()[4].split("(")[0] for sql, _ in spy.executemany_calls}
        self.assertEqual(
            tables_via_executemany,
            {"sib1", "ring_manifest", "phy", "mib", "paging", "cells"},
        )

        # Verify actual committed rows in SQLite
        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sib1").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ring_manifest").fetchone()[0], 2)
            phy_ts_rows = [r[0] for r in conn.execute("SELECT ts FROM phy ORDER BY rowid").fetchall()]
            self.assertEqual(len(phy_ts_rows), 3)
            for ts, q in zip(phy_ts_rows, self._phy_qs):
                self.assertAlmostEqual(ts, lte_decode.QC_EPOCH + (q >> 16) * 1.25e-3, delta=1e-6)
            self.assertLess(phy_ts_rows[0], phy_ts_rows[1])
            self.assertLess(phy_ts_rows[1], phy_ts_rows[2])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mib").fetchone()[0], 2)
            paging_row = conn.execute("SELECT n, recs FROM paging").fetchone()
            self.assertEqual(paging_row, (2, 4))
            cells_rows = conn.execute("SELECT sim, data FROM cells").fetchall()
            self.assertEqual(len(cells_rows), 1)
            self.assertEqual(cells_rows[0][0], "ABSENT")
            stored_cells = json.loads(cells_rows[0][1])
            self.assertEqual(len(stored_cells), 2)
            for cell in stored_cells:
                self.assertIn("mib", cell)
                self.assertEqual(cell["paging_win"], 2)
                self.assertEqual(cell["paging_recs"], 4)
        finally:
            conn.close()

        # Verify st["sha"] updated for both files
        with open(self.paths["STATE_F"]) as sf:
            state = json.load(sf)
        self.assertEqual(
            state["sha"],
            {f"{self.ring_dir}:{k}": v for k, v in sizes.items()},
        )

        # Verify JSON sidecars and stdout summary
        for key in ("PHY_F", "MIB_F", "PAGE_F", "CELLS_F", "LTE_STATE"):
            self.assertTrue(os.path.exists(self.paths[key]), f"missing sidecar {key}")
        summary = json.loads(out.strip())
        self.assertEqual(summary, {"rrc_parsed": 5, "cells": 2, "mibs": 2, "pages": 2})

    def test_empty_pass_skips_opening_sqlite(self):
        connect_calls, spies, out, err = self._run_decode_with_spy(lte_decode)
        self.assertEqual(err, "")
        self.assertEqual(len(connect_calls), 0)
        self.assertEqual(len(spies), 0)
        self.assertFalse(os.path.exists(self.db_path))
        summary = json.loads(out.strip())
        self.assertEqual(summary, {"rrc_parsed": 0, "cells": 0, "mibs": 0, "pages": 0})

    def test_commit_failure_rolls_back_preserves_sha_and_updates_sidecars(self):
        self._write_multi_file_dlfs()
        connect_calls, spies, out, err = self._run_decode_with_spy(
            lte_decode, fail_on_commit=True
        )

        self.assertEqual(len(connect_calls), 1)
        self.assertIn("db_err", err)
        spy = spies[0]
        self.assertIn("ROLLBACK", spy.executed)
        self.assertTrue(spy.closed)

        # Verify rollback left no committed rows in SQLite
        conn = sqlite3.connect(self.db_path)
        try:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            for tbl in ("sib1", "ring_manifest", "phy", "mib", "paging", "cells"):
                if tbl in tables:
                    self.assertEqual(
                        conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0], 0
                    )
        finally:
            conn.close()

        # Verify st["sha"] and st["offsets"] were NOT updated
        with open(self.paths["STATE_F"]) as sf:
            state = json.load(sf)
        self.assertEqual(state.get("sha", {}), {})
        self.assertEqual(state.get("offsets", {}), {})

        # Verify JSON sidecars were still written so downstream readers do not stall
        for key in ("PHY_F", "MIB_F", "PAGE_F", "CELLS_F", "LTE_STATE"):
            self.assertTrue(os.path.exists(self.paths[key]), f"missing sidecar {key}")
        with open(self.paths["LTE_STATE"]) as lf:
            lte_state = json.load(lf)
        self.assertEqual(lte_state["state"], "DIAG_SIB_LIVE")
        self.assertEqual(len(lte_state["cells"]), 2)

    def test_db_upsert_obs_wrapper_uses_hardened_connection(self):
        connect_calls = []
        spies = []
        real_connect = sqlite3.connect

        def spy_connect(*args, **kwargs):
            connect_calls.append((args, kwargs))
            spy = _SpyConnection(real_connect(*args, **kwargs))
            spies.append(spy)
            return spy

        with mock.patch.object(lte_decode, "RFDB", self.db_path), \
             mock.patch.object(lte_decode.sqlite3, "connect", side_effect=spy_connect):
            lte_decode.db_upsert_obs(1234.5, "ABSENT", [{"pci": 7, "earfcn": 2100}])

        self.assertEqual(len(connect_calls), 1)
        self.assertEqual(connect_calls[0][1].get("timeout"), 15)
        self.assertTrue(spies[0].closed)
        self.assertIn("PRAGMA journal_mode=WAL", spies[0].executed)
        self.assertIn("BEGIN IMMEDIATE", spies[0].executed)

        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute("SELECT ts, sim, data FROM cells").fetchone()
            self.assertEqual(row[0], 1234.5)
            self.assertEqual(row[1], "ABSENT")
            self.assertEqual(json.loads(row[2]), [{"pci": 7, "earfcn": 2100}])
        finally:
            conn.close()

    def test_ld_test_mirrors_batching_and_preserves_ring_path(self):
        self.assertEqual(ld_test.RING, "/root/deck/ld_test_ring")
        self.assertFalse(hasattr(ld_test, "decode_sib"))
        self._write_multi_file_dlfs()
        connect_calls, spies, out, err = self._run_decode_with_spy(ld_test)

        self.assertEqual(err, "")
        self.assertEqual(len(connect_calls), 1)
        self.assertTrue(spies[0].closed)
        self.assertEqual(len(spies[0].executemany_calls), 6)
        summary = json.loads(out.strip())
        self.assertEqual(summary["rrc_parsed"], 5)

    def test_commit_failure_preserves_offsets_and_healthy_retry_populates_all_six_tables(self):
        for mod in (lte_decode, ld_test):
            with self.subTest(module=mod.__name__):
                with tempfile.TemporaryDirectory() as td:
                    ring_dir = os.path.join(td, "ring")
                    os.makedirs(ring_dir, exist_ok=True)
                    orig_ring, orig_db, orig_paths = self.ring_dir, self.db_path, self.paths
                    self.ring_dir = ring_dir
                    self.db_path = os.path.join(td, "rf.db")
                    self.paths = {
                        "RING": ring_dir,
                        "RFDB": self.db_path,
                        "PHY_F": os.path.join(td, "phy_rssi.json"),
                        "LTE_STATE": os.path.join(td, "lte_state.json"),
                        "STATE_F": os.path.join(td, "decode_state.json"),
                        "CELLS_F": os.path.join(td, "decoded_cells.json"),
                        "MIB_F": os.path.join(td, "mib_obs.json"),
                        "PAGE_F": os.path.join(td, "paging_obs.json"),
                    }
                    try:
                        sizes = self._write_multi_file_dlfs()

                        # Pass 1: commit fails -> offsets and sha must remain empty
                        connect_calls, spies, _, err = self._run_decode_with_spy(
                            mod, fail_on_commit=True
                        )
                        self.assertEqual(len(connect_calls), 1)
                        self.assertIn("db_err", err)
                        self.assertIn("ROLLBACK", spies[0].executed)
                        with open(self.paths["STATE_F"]) as sf:
                            state_after_fail = json.load(sf)
                        self.assertEqual(state_after_fail.get("offsets", {}), {})
                        self.assertEqual(state_after_fail.get("sha", {}), {})

                        # Pass 2: healthy retry -> all six tables, offsets, and sha populate
                        connect_calls, spies, out, err = self._run_decode_with_spy(
                            mod, fail_on_commit=False
                        )
                        self.assertEqual(err, "")
                        self.assertEqual(len(connect_calls), 1)
                        self.assertIn("COMMIT", spies[0].executed)

                        conn = sqlite3.connect(self.db_path)
                        try:
                            self.assertEqual(
                                conn.execute("SELECT COUNT(*) FROM sib1").fetchone()[0], 2
                            )
                            self.assertEqual(
                                conn.execute("SELECT COUNT(*) FROM ring_manifest").fetchone()[0], 2
                            )
                            self.assertEqual(
                                conn.execute("SELECT COUNT(*) FROM phy").fetchone()[0], 3
                            )
                            self.assertEqual(
                                conn.execute("SELECT COUNT(*) FROM mib").fetchone()[0], 2
                            )
                            self.assertEqual(
                                conn.execute("SELECT n, recs FROM paging").fetchone(), (2, 4)
                            )
                            self.assertEqual(
                                conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 1
                            )
                        finally:
                            conn.close()

                        with open(self.paths["STATE_F"]) as sf:
                            state_after_retry = json.load(sf)
                        _exp_offsets = (
                            {f"{ring_dir}:{k}": v for k, v in sizes.items()}
                            if hasattr(mod, "RINGS")
                            else sizes
                        )
                        self.assertEqual(state_after_retry["offsets"], _exp_offsets)
                        self.assertEqual(state_after_retry["sha"], _exp_offsets)
                        summary = json.loads(out.strip())
                        self.assertEqual(
                            summary, {"rrc_parsed": 5, "cells": 2, "mibs": 2, "pages": 2}
                        )
                    finally:
                        self.ring_dir, self.db_path, self.paths = orig_ring, orig_db, orig_paths

    def test_commit_failure_preserves_nonzero_prior_offset_and_retries_only_new_bytes(self):
        dlf_path = os.path.join(self.ring_dir, "0001.dlf")
        chunk1 = _dlf_packet(lte_decode.LOG_PHY_SERING, _phy_body(-85))
        with open(dlf_path, "wb") as f:
            f.write(chunk1)

        # Pass 1 succeeds and commits chunk1
        _, _, _, err = self._run_decode_with_spy(lte_decode, fail_on_commit=False)
        self.assertEqual(err, "")
        with open(self.paths["STATE_F"]) as sf:
            st1 = json.load(sf)
        self.assertEqual(st1["offsets"][f"{self.ring_dir}:0001.dlf"], len(chunk1))

        # Append chunk2 and fail commit on Pass 2
        chunk2 = _dlf_packet(lte_decode.LOG_PHY_SERING, _phy_body(-77))
        with open(dlf_path, "ab") as f:
            f.write(chunk2)
        _, _, _, err = self._run_decode_with_spy(lte_decode, fail_on_commit=True)
        self.assertIn("db_err", err)
        with open(self.paths["STATE_F"]) as sf:
            st2 = json.load(sf)
        self.assertEqual(st2["offsets"][f"{self.ring_dir}:0001.dlf"], len(chunk1))

        # Pass 3 succeeds and writes only chunk2 without duplicating chunk1
        _, _, _, err = self._run_decode_with_spy(lte_decode, fail_on_commit=False)
        self.assertEqual(err, "")
        with open(self.paths["STATE_F"]) as sf:
            st3 = json.load(sf)
        self.assertEqual(st3["offsets"][f"{self.ring_dir}:0001.dlf"], len(chunk1) + len(chunk2))
        self.assertEqual(st3["sha"][f"{self.ring_dir}:0001.dlf"], len(chunk1) + len(chunk2))

        conn = sqlite3.connect(self.db_path)
        try:
            rssi_vals = [r[0] for r in conn.execute("SELECT rssi FROM phy").fetchall()]
            self.assertEqual(rssi_vals, [-85, -77])
        finally:
            conn.close()

    def test_zero_row_pass_advances_offsets_without_opening_sqlite(self):
        # Unrecognized packet type + incomplete trailing header (< 12 bytes)
        # keeps off < sz so manifest_rows is empty and _flush_rfdb() returns False.
        ignored_pkt = _dlf_packet(0x9999, b"\x00" * 8)
        trailing_incomplete = b"\x01\x02\x03\x04"
        dlf_path = os.path.join(self.ring_dir, "ignored.dlf")
        with open(dlf_path, "wb") as f:
            f.write(ignored_pkt + trailing_incomplete)

        connect_calls, spies, _, err = self._run_decode_with_spy(lte_decode)
        self.assertEqual(err, "")
        self.assertEqual(len(connect_calls), 0)
        self.assertEqual(len(spies), 0)
        self.assertFalse(os.path.exists(self.db_path))

        with open(self.paths["STATE_F"]) as sf:
            state = json.load(sf)
        self.assertEqual(state["offsets"][f"{self.ring_dir}:ignored.dlf"], len(ignored_pkt))
        self.assertEqual(state.get("sha", {}), {})

    def _with_isolated_mod_env(self, mod, fn):
        with tempfile.TemporaryDirectory() as td:
            ring_dir = os.path.join(td, "ring")
            os.makedirs(ring_dir, exist_ok=True)
            orig_ring, orig_db, orig_paths = self.ring_dir, self.db_path, self.paths
            self.ring_dir = ring_dir
            self.db_path = os.path.join(td, "rf.db")
            self.paths = {
                "RING": ring_dir,
                "RINGS": [ring_dir],
                "RFDB": self.db_path,
                "PHY_F": os.path.join(td, "phy_rssi.json"),
                "LTE_STATE": os.path.join(td, "lte_state.json"),
                "STATE_F": os.path.join(td, "decode_state.json"),
                "CELLS_F": os.path.join(td, "decoded_cells.json"),
                "MIB_F": os.path.join(td, "mib_obs.json"),
                "PAGE_F": os.path.join(td, "paging_obs.json"),
            }
            orig_sha_cache = dict(mod._sha_cache)
            mod._sha_cache.clear()
            try:
                fn(mod)
            finally:
                mod._sha_cache.clear()
                mod._sha_cache.update(orig_sha_cache)
                self.ring_dir, self.db_path, self.paths = orig_ring, orig_db, orig_paths

    def test_idle_pass_with_seeded_cells_skips_sqlite_and_preserves_state_boot(self):
        for mod in (lte_decode, ld_test):
            with self.subTest(module=mod.__name__):
                def _run(m):
                    old_t = time.time() - 6 * 3600
                    seeded = [
                        {"pci": 11, "earfcn": 1950, "src": "diag", "ch": "BCCH_DLSCH", "t": old_t},
                        {"pci": 22, "earfcn": 2100, "src": "diag", "ch": "BCCH_DLSCH", "t": old_t - 60},
                    ]
                    with open(self.paths["CELLS_F"], "w", encoding="utf-8") as cf:
                        json.dump(seeded, cf)
                    cells_stat_before = os.stat(self.paths["CELLS_F"])

                    first_decode_ts = None
                    for cycle in range(5):
                        connect_calls, spies, out, err = self._run_decode_with_spy(m)
                        self.assertEqual(err, "")
                        self.assertEqual(len(connect_calls), 0, f"cycle {cycle} opened SQLite")
                        self.assertEqual(len(spies), 0)
                        self.assertFalse(os.path.exists(self.db_path))
                        summary = json.loads(out.strip())
                        self.assertEqual(
                            summary, {"rrc_parsed": 0, "cells": 2, "mibs": 0, "pages": 0}
                        )
                        with open(self.paths["LTE_STATE"], "r", encoding="utf-8") as lf:
                            lte_state = json.load(lf)
                        self.assertEqual(lte_state["state"], "DIAG_SIB_LIVE")
                        self.assertEqual([c["pci"] for c in lte_state["cells"]], [11, 22])
                        self.assertGreater(lte_state["diag_decode_ts"], 0)
                        if cycle == 0:
                            first_decode_ts = lte_state["diag_decode_ts"]
                        else:
                            self.assertEqual(lte_state["diag_decode_ts"], first_decode_ts)

                    cells_stat_after = os.stat(self.paths["CELLS_F"])
                    self.assertEqual(cells_stat_after.st_ino, cells_stat_before.st_ino)
                    self.assertEqual(cells_stat_after.st_mtime_ns, cells_stat_before.st_mtime_ns)

                self._with_isolated_mod_env(mod, _run)

    def test_mixed_pass_writes_only_fresh_cells_to_sqlite_with_mib_and_paging(self):
        for mod in (lte_decode, ld_test):
            with self.subTest(module=mod.__name__):
                def _run(m):
                    old_t = time.time() - 6 * 3600
                    seeded = [
                        {"pci": 55, "earfcn": 1950, "src": "diag", "ch": "BCCH_DLSCH", "t": old_t},
                    ]
                    with open(self.paths["CELLS_F"], "w", encoding="utf-8") as cf:
                        json.dump(seeded, cf)

                    base_q = ((1700000000 - lte_decode.QC_EPOCH) * 50) << 20
                    pkt = b"".join([
                        _dlf_packet(
                            lte_decode.LOG_RRC_OTA,
                            _rrc_ota_body(201, 2100, 10, lte_decode.CH_BCCH_BCH, b"MIB_1"),
                            q_ts=base_q,
                        ),
                        _dlf_packet(
                            lte_decode.LOG_RRC_OTA,
                            _rrc_ota_body(201, 2100, 11, lte_decode.CH_PCCH, b"PCCH_1"),
                            q_ts=base_q + (1 << 16),
                        ),
                        _dlf_packet(
                            lte_decode.LOG_RRC_OTA,
                            _rrc_ota_body(201, 2100, 12, lte_decode.CH_BCCH_DLSCH, b"SIB1_1"),
                            q_ts=base_q + (2 << 16),
                        ),
                    ])
                    with open(os.path.join(self.ring_dir, "mixed.dlf"), "wb") as f:
                        f.write(pkt)

                    connect_calls, spies, out, err = self._run_decode_with_spy(m)
                    self.assertEqual(err, "")
                    self.assertEqual(len(connect_calls), 1)
                    self.assertTrue(spies[0].closed)
                    summary = json.loads(out.strip())
                    self.assertEqual(
                        summary, {"rrc_parsed": 3, "cells": 2, "mibs": 1, "pages": 1}
                    )

                    conn = sqlite3.connect(self.db_path)
                    try:
                        rows = conn.execute("SELECT sim, data FROM cells").fetchall()
                    finally:
                        conn.close()
                    self.assertEqual(len(rows), 1)
                    self.assertEqual(rows[0][0], "ABSENT")
                    db_cells = json.loads(rows[0][1])
                    self.assertEqual(len(db_cells), 1)
                    fresh = db_cells[0]
                    self.assertEqual(fresh["pci"], 201)
                    self.assertEqual(fresh["earfcn"], 2100)
                    self.assertEqual(fresh["cell_id"], 1001)
                    self.assertIn("mib", fresh)
                    self.assertIn("mib_t", fresh)
                    self.assertEqual(fresh["paging_win"], 1)
                    self.assertEqual(fresh["paging_recs"], 2)

                    with open(self.paths["CELLS_F"], "r", encoding="utf-8") as cf:
                        persisted = json.load(cf)
                    self.assertEqual({c["pci"] for c in persisted}, {55, 201})

                    with open(self.paths["LTE_STATE"], "r", encoding="utf-8") as lf:
                        lte_state = json.load(lf)
                    self.assertEqual([c["pci"] for c in lte_state["cells"]], [201, 55])

                self._with_isolated_mod_env(mod, _run)

    def test_phy_only_and_pcch_v9_only_passes_skip_cells_table_writes(self):
        for mod in (lte_decode, ld_test):
            with self.subTest(module=mod.__name__):
                def _run(m):
                    old_t = time.time() - 6 * 3600
                    seeded = [
                        {"pci": 77, "earfcn": 1850, "src": "diag", "ch": "BCCH_DLSCH", "t": old_t},
                    ]
                    with open(self.paths["CELLS_F"], "w", encoding="utf-8") as cf:
                        json.dump(seeded, cf)
                    cells_stat_before = os.stat(self.paths["CELLS_F"])

                    # Pass 1: PHY-only DLF
                    base_q = ((1700000000 - lte_decode.QC_EPOCH) * 50) << 20
                    phy_pkt = _dlf_packet(lte_decode.LOG_PHY_SERING, _phy_body(-88), q_ts=base_q)
                    with open(os.path.join(self.ring_dir, "0001_phy.dlf"), "wb") as f:
                        f.write(phy_pkt)

                    connect_calls, _, out, err = self._run_decode_with_spy(m)
                    self.assertEqual(err, "")
                    self.assertEqual(len(connect_calls), 1)
                    self.assertEqual(
                        json.loads(out.strip()),
                        {"rrc_parsed": 0, "cells": 1, "mibs": 0, "pages": 0},
                    )
                    cells_stat_after_phy = os.stat(self.paths["CELLS_F"])
                    self.assertEqual(cells_stat_after_phy.st_ino, cells_stat_before.st_ino)
                    self.assertEqual(cells_stat_after_phy.st_mtime_ns, cells_stat_before.st_mtime_ns)

                    conn = sqlite3.connect(self.db_path)
                    try:
                        self.assertEqual(conn.execute("SELECT COUNT(*) FROM phy").fetchone()[0], 1)
                        self.assertEqual(conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 0)
                    finally:
                        conn.close()

                    # Pass 2: LOG_PCCH_V9-only DLF
                    pcch_pkt = _dlf_packet(
                        lte_decode.LOG_PCCH_V9, b"PCCH_V9", q_ts=base_q + (1 << 16)
                    )
                    with open(os.path.join(self.ring_dir, "0002_pcch.dlf"), "wb") as f:
                        f.write(pcch_pkt)

                    connect_calls, _, out, err = self._run_decode_with_spy(m)
                    self.assertEqual(err, "")
                    self.assertEqual(len(connect_calls), 1)
                    self.assertEqual(
                        json.loads(out.strip()),
                        {"rrc_parsed": 0, "cells": 1, "mibs": 0, "pages": 1},
                    )

                    conn = sqlite3.connect(self.db_path)
                    try:
                        self.assertEqual(
                            conn.execute("SELECT n, recs FROM paging").fetchone(), (1, 2)
                        )
                        self.assertEqual(conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 0)
                    finally:
                        conn.close()

                    with open(self.paths["CELLS_F"], "r", encoding="utf-8") as cf:
                        persisted = json.load(cf)
                    self.assertEqual(len(persisted), 1)
                    self.assertEqual(persisted[0]["paging_win"], 1)
                    self.assertEqual(persisted[0]["paging_recs"], 2)

                self._with_isolated_mod_env(mod, _run)

    def test_mid_pass_unlink_still_commits_remaining_files_in_single_transaction(self):
        for mod in (lte_decode, ld_test):
            with self.subTest(module=mod.__name__):
                def _run(m):
                    sizes = self._write_multi_file_dlfs()
                    f1 = os.path.join(self.ring_dir, "0001.dlf")
                    real_open = open

                    def racing_open(path, mode="r", *args, **kwargs):
                        if path == f1 and mode == "rb" and os.path.exists(f1):
                            os.unlink(f1)
                        return real_open(path, mode, *args, **kwargs)

                    with mock.patch("builtins.open", side_effect=racing_open):
                        connect_calls, spies, out, err = self._run_decode_with_spy(m)

                    self.assertEqual(err, "")
                    self.assertEqual(len(connect_calls), 1)
                    self.assertIn("COMMIT", spies[0].executed)
                    summary = json.loads(out.strip())
                    self.assertEqual(summary["rrc_parsed"], 3)
                    self.assertEqual(summary["cells"], 1)

                    with open(self.paths["LTE_STATE"], "r", encoding="utf-8") as lf:
                        lte_state = json.load(lf)
                    self.assertEqual(lte_state["state"], "DIAG_SIB_LIVE")
                    self.assertEqual([c["pci"] for c in lte_state["cells"]], [102])

                    with open(self.paths["STATE_F"], "r", encoding="utf-8") as sf:
                        st = json.load(sf)
                    k1 = f"{self.ring_dir}:0001.dlf" if hasattr(m, "RINGS") else "0001.dlf"
                    k2 = f"{self.ring_dir}:0002.dlf" if hasattr(m, "RINGS") else "0002.dlf"
                    self.assertNotIn(k1, st["offsets"])
                    self.assertEqual(st["offsets"].get(k2), sizes["0002.dlf"])

                self._with_isolated_mod_env(mod, _run)

    def test_unhandled_exception_n_parsed_neg1_preserves_prior_live_lte_state(self):
        for mod in (lte_decode, ld_test):
            with self.subTest(module=mod.__name__):
                def _run(m):
                    self._write_multi_file_dlfs()
                    _, _, _, err = self._run_decode_with_spy(m)
                    self.assertEqual(err, "")

                    with open(self.paths["LTE_STATE"], "r", encoding="utf-8") as lf:
                        before = json.load(lf)
                    self.assertEqual(before["state"], "DIAG_SIB_LIVE")
                    self.assertEqual(len(before["cells"]), 2)
                    self.assertGreater(before["diag_decode_ts"], 0)

                    # Force an unhandled exception inside decode_once -> n_parsed == -1
                    with mock.patch.object(m, "load_state", side_effect=RuntimeError("boom")):
                        _, _, out_err, err_out = self._run_decode_with_spy(m)

                    self.assertIn("decode_err", err_out)
                    self.assertEqual(json.loads(out_err.strip())["rrc_parsed"], -1)

                    with open(self.paths["LTE_STATE"], "r", encoding="utf-8") as lf:
                        after = json.load(lf)
                    self.assertEqual(after, before)

                self._with_isolated_mod_env(mod, _run)


if __name__ == "__main__":
    unittest.main()
