#!/usr/bin/env python3
"""Regression tests for deck/lte_decode.py optimizations:
- Cached and reset ASN.1 RRC decoder instances in _adec()
- Batched SIB1 SQLite inserts in decode_once()
- Bounded collections.deque(maxlen=6000) for phy_samples
- Chunked 65,536-byte SHA-256 streaming for ring_manifest
"""

import collections
import copy
import hashlib
import json
import os
import shutil
import sqlite3
import struct
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import lte_decode  # noqa: E402
import ld_test  # noqa: E402
import modem_log  # noqa: E402


class _FakeASN1Obj:
    """Simulates a pycrate ASN.1 object with _val, from_uper(), get_val(), and reset_val()."""

    def __init__(self, name, decoder_fn):
        self.name = name
        self._decoder_fn = decoder_fn
        self._val = None
        self.reset_calls = 0
        self.from_uper_calls = 0

    def reset_val(self):
        self.reset_calls += 1
        self._val = None

    def from_uper(self, raw):
        self.from_uper_calls += 1
        self._decoder_fn(self, raw)

    def get_val(self):
        return self._val


class _FakeRRCSpec:
    def __init__(self, objects):
        for k, v in objects.items():
            setattr(self, k, v)


def _pack_dlf_record(log_type, body, qc_time=0x1000000000):
    ln = 12 + len(body)
    return struct.pack("<HHQ", ln, log_type, qc_time) + body


def _pack_rrc_ota_ext(phy, freq, sfn, chtype, msg, ev=1):
    # ev < 8 => freq is uint16; header = <BBBBH + <HHBH
    prefix = struct.pack("<BBBBH", ev, 10, 0, 0, phy)
    hdr = struct.pack("<HHBH", freq, sfn, chtype, len(msg))
    return prefix + hdr + msg


def _pack_phy_sering(rssi_dbm):
    body = bytearray(lte_decode.PHY_RSSI_OFF + 4)
    body[lte_decode.PHY_RSSI_OFF] = rssi_dbm & 0xFF
    return bytes(body)


class TestAdecCachingAndReset(unittest.TestCase):
    def setUp(self):
        self._orig_rspec = lte_decode._rspec
        self._orig_cache = dict(lte_decode._rrc_cache)
        lte_decode._rrc_cache.clear()

    def tearDown(self):
        lte_decode._rspec = self._orig_rspec
        lte_decode._rrc_cache.clear()
        lte_decode._rrc_cache.update(self._orig_cache)

    def test_adec_caches_decoder_and_avoids_repeated_deepcopy(self):
        def decode_ok(obj, raw):
            if raw.startswith(b"OK!"):
                obj._val = {"payload": raw.decode("ascii")}
            else:
                obj._val = {"stale": True}
                raise ValueError("bad offset")

        spec = _FakeRRCSpec({"BCCH_DL_SCH_Message": _FakeASN1Obj("BCCH_DL_SCH_Message", decode_ok)})
        lte_decode._rspec = spec

        with mock.patch("lte_decode.copy.deepcopy", wraps=copy.deepcopy) as spy_deepcopy:
            # First call fails at offset 0 (leaving partial state), succeeds at offset 1
            res1 = lte_decode._adec("BCCH_DL_SCH_Message", b"\x00OK!one", maxoff=3)
            res2 = lte_decode._adec("BCCH_DL_SCH_Message", b"\x00\x00OK!two", maxoff=3)
            res3 = lte_decode._adec("BCCH_DL_SCH_Message", b"OK!three", maxoff=3)

            self.assertEqual(spy_deepcopy.call_count, 1)

        self.assertEqual(res1, {"payload": "OK!one"})
        self.assertEqual(res2, {"payload": "OK!two"})
        self.assertEqual(res3, {"payload": "OK!three"})

        # Cached object must have been reset after the last call (no lingering _val)
        cached = lte_decode._rrc_cache["BCCH_DL_SCH_Message"]
        self.assertIsNone(cached._val)
        self.assertGreater(cached.from_uper_calls, 0)
        # Original schema template was never mutated
        self.assertIsNone(spec.BCCH_DL_SCH_Message._val)

    def test_adec_failed_offsets_do_not_leak_partial_state(self):
        seen_before_decode = []

        def decode_fn(obj, raw):
            seen_before_decode.append(obj._val)
            if raw.startswith(b"BAD"):
                # Mutate _val before raising, mimicking partial ASN.1 parse
                obj._val = {"corrupted": "partial"}
                raise RuntimeError("truncated UPER")
            if raw.startswith(b"GOOD"):
                obj._val = {"message": {"ok": raw.decode("ascii")}}

        spec = _FakeRRCSpec({"PCCH_Message": _FakeASN1Obj("PCCH_Message", decode_fn)})
        lte_decode._rspec = spec

        # Fails on all offsets
        self.assertIsNone(lte_decode._adec("PCCH_Message", b"BAD1234", maxoff=3))
        self.assertIsNone(lte_decode._rrc_cache["PCCH_Message"]._val)

        # Next call succeeds at offset 1; every attempt must start with _val is None
        res = lte_decode._adec("PCCH_Message", b"XGOOD99", maxoff=3)
        self.assertEqual(res, {"message": {"ok": "GOOD99"}})
        self.assertTrue(all(v is None for v in seen_before_decode))

    def test_adec_unknown_class_returns_none_without_caching(self):
        lte_decode._rspec = _FakeRRCSpec({})
        self.assertIsNone(lte_decode._adec("NonExistentMessage", b"12345"))
        self.assertNotIn("NonExistentMessage", lte_decode._rrc_cache)


class TestDecodeOnceOptimizations(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="lte_decode_test_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self.rfdb = os.path.join(self.tmpdir, "rf.db")
        self.lte_state = os.path.join(self.tmpdir, "lte_state.json")
        self.state_f = os.path.join(self.tmpdir, "decode_state.json")
        self.cells_f = os.path.join(self.tmpdir, "decoded_cells.json")
        self.mib_f = os.path.join(self.tmpdir, "mib_obs.json")
        self.page_f = os.path.join(self.tmpdir, "paging_obs.json")
        self.phy_f = os.path.join(self.tmpdir, "phy_rssi.json")

        self._saved = {
            "RING": lte_decode.RING,
            "RINGS": list(lte_decode.RINGS),
            "RFDB": lte_decode.RFDB,
            "LTE_STATE": lte_decode.LTE_STATE,
            "STATE_F": lte_decode.STATE_F,
            "CELLS_F": lte_decode.CELLS_F,
            "MIB_F": lte_decode.MIB_F,
            "PAGE_F": lte_decode.PAGE_F,
            "PHY_F": lte_decode.PHY_F,
            "_rspec": lte_decode._rspec,
        }
        self._saved_cache = dict(lte_decode._rrc_cache)
        self._saved_sha_cache = dict(lte_decode._sha_cache)
        lte_decode._rrc_cache.clear()
        lte_decode._sha_cache.clear()

        lte_decode.RING = self.ring_dir
        lte_decode.RINGS = [self.ring_dir]
        lte_decode.RFDB = self.rfdb
        lte_decode.LTE_STATE = self.lte_state
        lte_decode.STATE_F = self.state_f
        lte_decode.CELLS_F = self.cells_f
        lte_decode.MIB_F = self.mib_f
        lte_decode.PAGE_F = self.page_f
        lte_decode.PHY_F = self.phy_f

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(lte_decode, k, v)
        lte_decode._rrc_cache.clear()
        lte_decode._rrc_cache.update(self._saved_cache)
        lte_decode._sha_cache.clear()
        lte_decode._sha_cache.update(self._saved_sha_cache)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_batched_sib1_inserts_match_and_use_single_connection(self):
        # Build a DLF file with 15 SIB1 RRC OTA packets
        dlf_path = os.path.join(self.ring_dir, "0001.dlf")
        expected_rows = []
        with open(dlf_path, "wb") as fh:
            for i in range(15):
                pci = 100 + i
                earfcn = 5110 + i
                msg = f"SIB1:{i:02d}".encode("ascii")
                payload = _pack_rrc_ota_ext(pci, earfcn, i, lte_decode.CH_BCCH_DLSCH, msg)
                fh.write(_pack_dlf_record(lte_decode.LOG_RRC_OTA, payload))
                expected_rows.append((pci, earfcn, {
                    "cell_id": 1000 + i,
                    "tac": 200 + i,
                    "mcc": [3, 1, 0],
                    "mnc": [4, 1, 0],
                }))

        def fake_dlsch(obj, raw):
            if raw.startswith(b"SIB1:"):
                idx = int(raw.split(b":")[1])
                obj._val = {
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
            else:
                raise ValueError("not sib1")

        def fail_decode(obj, raw):
            raise ValueError("not this channel")

        lte_decode._rspec = _FakeRRCSpec({
            "BCCH_BCH_Message": _FakeASN1Obj("BCCH_BCH_Message", fail_decode),
            "PCCH_Message": _FakeASN1Obj("PCCH_Message", fail_decode),
            "BCCH_DL_SCH_Message": _FakeASN1Obj("BCCH_DL_SCH_Message", fake_dlsch),
        })

        connect_calls = []
        orig_connect = sqlite3.connect

        def counting_connect(*args, **kwargs):
            connect_calls.append(args[0])
            return orig_connect(*args, **kwargs)

        with mock.patch("lte_decode.sqlite3.connect", side_effect=counting_connect):
            lte_decode.decode_once()

        # All tables (ring_manifest, sib1, cells) are flushed in a single WAL transaction per pass
        self.assertEqual(len(connect_calls), 1)

        conn = sqlite3.connect(self.rfdb)
        rows = conn.execute("SELECT pci, earfcn, data FROM sib1 ORDER BY rowid").fetchall()
        conn.close()

        self.assertEqual(len(rows), 15)
        for (pci, earfcn, data_json), (exp_pci, exp_earfcn, exp_data) in zip(rows, expected_rows):
            self.assertEqual(pci, exp_pci)
            self.assertEqual(earfcn, exp_earfcn)
            self.assertEqual(json.loads(data_json), exp_data)

    def test_early_exception_skips_sib1_commit_and_save_state(self):
        dlf_path = os.path.join(self.ring_dir, "0001.dlf")
        with open(dlf_path, "wb") as fh:
            for i in range(3):
                payload = _pack_rrc_ota_ext(10 + i, 5110, i, lte_decode.CH_BCCH_DLSCH, f"SIB1:{i}".encode())
                fh.write(_pack_dlf_record(lte_decode.LOG_RRC_OTA, payload))

        calls = {"n": 0}

        def flaky_dl_sch(msg):
            calls["n"] += 1
            if calls["n"] == 3:
                raise RuntimeError("simulated crash mid-file")
            return {"cell_id": calls["n"], "tac": 1, "mcc": [3, 1, 0], "mnc": [4, 1, 0]}

        lte_decode._rspec = False
        with mock.patch("lte_decode.dl_sch_facts", side_effect=flaky_dl_sch):
            lte_decode.decode_once()

        # State file must not have been saved so next run replays cleanly
        self.assertFalse(os.path.exists(self.state_f))
        # No sib1 table should have been committed
        if os.path.exists(self.rfdb):
            conn = sqlite3.connect(self.rfdb)
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
            conn.close()
            self.assertNotIn("sib1", tables)

    def test_phy_samples_deque_slicing_matches_list_under_and_over_maxlen(self):
        # Under maxlen (500 samples) with non-zero 20-bit mantissa stepping by 1.25 ms (1 << 16)
        dlf_path = os.path.join(self.ring_dir, "0001.dlf")
        expected_pairs = []
        base_q = 1000 << 20
        with open(dlf_path, "wb") as fh:
            for i in range(500):
                q = base_q + (i << 16)
                rssi = -110 + (i % 40)
                fh.write(_pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(rssi), qc_time=q))
                expected_ts = lte_decode.QC_EPOCH + (q >> 16) * 1.25e-3
                expected_pairs.append((expected_ts, rssi))

        lte_decode._rspec = False
        lte_decode.decode_once()

        step = max(1, len(expected_pairs) // 240)
        exp_db = expected_pairs[::step][-240:]
        exp_tail = [v for _, v in expected_pairs[::step][-180:]]

        conn = sqlite3.connect(self.rfdb)
        db_rows = conn.execute("SELECT ts, rssi FROM phy").fetchall()
        conn.close()
        self.assertEqual(len(db_rows), len(exp_db))
        prev_ts = None
        for (ts, rssi), (ets, erssi) in zip(db_rows, exp_db):
            self.assertAlmostEqual(ts, ets, places=6)
            self.assertEqual(rssi, erssi)
            if prev_ts is not None:
                self.assertGreater(ts, prev_ts)
            prev_ts = ts

        with open(self.phy_f) as fh:
            phy_json = json.load(fh)
        self.assertEqual(phy_json["n"], 500)
        self.assertEqual(phy_json["last_rssi"], expected_pairs[-1][1])
        self.assertEqual(phy_json["vals"], exp_tail)

        # Over maxlen (7500 new samples in a second file): bounded to last 6000, non-zero mantissa
        dlf_path2 = os.path.join(self.ring_dir, "0002.dlf")
        over_pairs = []
        base_q2 = 2000 << 20
        with open(dlf_path2, "wb") as fh:
            for i in range(7500):
                q = base_q2 + (i << 16)
                rssi = -120 + (i % 50)
                fh.write(_pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(rssi), qc_time=q))
                expected_ts = lte_decode.QC_EPOCH + (q >> 16) * 1.25e-3
                over_pairs.append((expected_ts, rssi))

        lte_decode.decode_once()

        bounded = over_pairs[-6000:]
        step2 = max(1, len(bounded) // 240)
        exp_tail2 = [v for _, v in bounded[::step2][-180:]]

        with open(self.phy_f) as fh:
            phy_json2 = json.load(fh)
        self.assertEqual(phy_json2["n"], 6000)
        self.assertEqual(phy_json2["last_rssi"], over_pairs[-1][1])
        self.assertEqual(phy_json2["vals"], exp_tail2)

    def _make_quiescent(self, path, extra_s=10.0):
        old_ts = os.path.getmtime(path) - (lte_decode.MANIFEST_QUIESCE_S + extra_s)
        os.utime(path, (old_ts, old_ts))

    def test_chunked_sha256_matches_full_file_hash_and_ring_manifest(self):
        for size in (0, 123, 65536, 65536 * 3 + 777):
            p = os.path.join(self.tmpdir, f"blob_{size}.bin")
            data = os.urandom(size)
            with open(p, "wb") as fh:
                fh.write(data)
            expected = hashlib.sha256(data).hexdigest()[:32]
            self.assertEqual(lte_decode._sha256_file(p), expected)

        # Verify decode_once defers ring_manifest while active and writes exact SHA-256 once quiescent
        dlf_name = "multi_chunk.dlf"
        dlf_path = os.path.join(self.ring_dir, dlf_name)
        # Write > 128 KiB of valid PHY records so multiple 65,536-byte chunks are read
        rec = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-85))
        blob = rec * ((150_000 // len(rec)) + 1)
        with open(dlf_path, "wb") as fh:
            fh.write(blob)

        lte_decode._rspec = False
        lte_decode.decode_once()

        # Still active: decoded PHY rows, but zero ring_manifest rows yet
        conn = sqlite3.connect(self.rfdb)
        row_active = conn.execute(
            "SELECT path, size, sha FROM ring_manifest WHERE path=?", (dlf_name,)
        ).fetchone()
        conn.close()
        self.assertIsNone(row_active)

        # Once quiescent, even with off == sz from Pass 1, seals with exact SHA-256
        self._make_quiescent(dlf_path)
        lte_decode.decode_once()

        expected_sha = hashlib.sha256(blob).hexdigest()[:32]
        conn = sqlite3.connect(self.rfdb)
        row = conn.execute(
            "SELECT path, size, sha FROM ring_manifest WHERE path=?", (dlf_name,)
        ).fetchone()
        conn.close()
        self.assertEqual(row, (dlf_name, len(blob), expected_sha))

    def test_incremental_sha256_multi_cycle_appends_and_pruning(self):
        dlf_name = "growing.dlf"
        dlf_path = os.path.join(self.ring_dir, dlf_name)
        rec = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-88))
        chunk = rec * 20

        lte_decode._rspec = False
        full_data = bytearray()
        with mock.patch("lte_decode._sha256_file", wraps=lte_decode._sha256_file) as spy_sha:
            for cycle in range(5):
                with open(dlf_path, "ab") as fh:
                    fh.write(chunk)
                full_data.extend(chunk)
                lte_decode.decode_once()

                # Active growing file must not receive ring_manifest rows yet
                conn = sqlite3.connect(self.rfdb)
                row = conn.execute(
                    "SELECT path, size, sha FROM ring_manifest WHERE path=?", (dlf_name,)
                ).fetchone()
                conn.close()
                self.assertIsNone(row)
                self.assertEqual(
                    lte_decode._sha_cache[self.ring_dir + ":" + dlf_name][1],
                    len(full_data),
                )

            # Once quiescent, seals from incremental _sha_cache with zero full-file re-reads
            self._make_quiescent(dlf_path)
            lte_decode.decode_once()

            expected_sha = hashlib.sha256(full_data).hexdigest()[:32]
            conn = sqlite3.connect(self.rfdb)
            row = conn.execute(
                "SELECT path, size, sha FROM ring_manifest WHERE path=?", (dlf_name,)
            ).fetchone()
            conn.close()
            self.assertEqual(row, (dlf_name, len(full_data), expected_sha))
            self.assertEqual(spy_sha.call_count, 0)
            self.assertIn(self.ring_dir + ":" + dlf_name, lte_decode._sha_cache)

            # Removing the file from RING must prune its cache entry on the next pass
            os.unlink(dlf_path)
            lte_decode.decode_once()
            self.assertNotIn(self.ring_dir + ":" + dlf_name, lte_decode._sha_cache)

    def test_incremental_sha256_fallback_after_restart_and_inode_change(self):
        dlf_name = "restart.dlf"
        dlf_path = os.path.join(self.ring_dir, dlf_name)
        rec1 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-80)) * 5
        rec2 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-85)) * 5

        lte_decode._rspec = False
        with mock.patch("lte_decode._sha256_file", wraps=lte_decode._sha256_file) as spy_sha:
            # Cycle 1: initial write, streamed without _sha256_file (active, not sealed)
            with open(dlf_path, "wb") as fh:
                fh.write(rec1)
            lte_decode.decode_once()
            self.assertEqual(spy_sha.call_count, 0)

            # Simulate mid-file daemon restart: clear in-memory _sha_cache, append more data, then quiesce
            lte_decode._sha_cache.clear()
            with open(dlf_path, "ab") as fh:
                fh.write(rec2)
            self._make_quiescent(dlf_path)
            lte_decode.decode_once()
            self.assertEqual(spy_sha.call_count, 1)

            expected_after_restart = hashlib.sha256(rec1 + rec2).hexdigest()[:32]
            conn = sqlite3.connect(self.rfdb)
            row = conn.execute(
                "SELECT size, sha FROM ring_manifest WHERE path=?", (dlf_name,)
            ).fetchone()
            conn.close()
            self.assertEqual(row, (len(rec1 + rec2), expected_after_restart))

            # Seed cache with current state, then replace file with a new inode that is larger and quiescent
            rec3 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-92)) * 15
            # Prime cache for current inode/offset first so mismatch is strictly due to inode change
            st_now = os.stat(dlf_path)
            lte_decode._sha_cache[self.ring_dir + ":" + dlf_name] = (st_now.st_ino, st_now.st_size, hashlib.sha256(rec1 + rec2))

            tmp_new = dlf_path + ".new"
            with open(tmp_new, "wb") as fh:
                fh.write(rec3)
            os.replace(tmp_new, dlf_path)
            self._make_quiescent(dlf_path)
            lte_decode.decode_once()
            self.assertEqual(spy_sha.call_count, 2)

            expected_after_replace = hashlib.sha256(rec3).hexdigest()[:32]
            conn = sqlite3.connect(self.rfdb)
            row2 = conn.execute(
                "SELECT size, sha FROM ring_manifest WHERE path=?", (dlf_name,)
            ).fetchone()
            conn.close()
            self.assertEqual(row2, (len(rec3), expected_after_replace))

    def test_incremental_sha256_mid_pass_exception_does_not_corrupt_cache(self):
        dlf_name = "flaky.dlf"
        dlf_path = os.path.join(self.ring_dir, dlf_name)
        chunk1 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-84)) * 4
        chunk2 = (
            _pack_dlf_record(
                lte_decode.LOG_RRC_OTA,
                _pack_rrc_ota_ext(10, 5110, 1, lte_decode.CH_BCCH_DLSCH, b"SIB1:1"),
            )
            + _pack_dlf_record(
                lte_decode.LOG_RRC_OTA,
                _pack_rrc_ota_ext(11, 5110, 2, lte_decode.CH_BCCH_DLSCH, b"SIB1:2"),
            )
        )

        lte_decode._rspec = False
        with mock.patch("lte_decode._sha256_file", wraps=lte_decode._sha256_file) as spy_sha:
            # Cycle 1 succeeds and populates _sha_cache
            with open(dlf_path, "wb") as fh:
                fh.write(chunk1)
            lte_decode.decode_once()
            self.assertEqual(spy_sha.call_count, 0)
            self.assertEqual(lte_decode._sha_cache[self.ring_dir + ":" + dlf_name][1], len(chunk1))

            # Cycle 2 appends chunk2 and crashes mid-file
            with open(dlf_path, "ab") as fh:
                fh.write(chunk2)
            calls = {"n": 0}

            def flaky_dl_sch(msg):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("boom mid-pass")
                return {"cell_id": 1, "tac": 2, "mcc": [3, 1, 0], "mnc": [4, 1, 0]}

            with mock.patch("lte_decode.dl_sch_facts", side_effect=flaky_dl_sch):
                lte_decode.decode_once()

            # Cached offset must remain at chunk1 length (uncorrupted)
            self.assertEqual(lte_decode._sha_cache[self.ring_dir + ":" + dlf_name][1], len(chunk1))

            # Cycle 3 replays cleanly and seals once quiescent without calling _sha256_file
            self._make_quiescent(dlf_path)
            with mock.patch(
                "lte_decode.dl_sch_facts",
                return_value={"cell_id": 1, "tac": 2, "mcc": [3, 1, 0], "mnc": [4, 1, 0]},
            ):
                lte_decode.decode_once()

            self.assertEqual(spy_sha.call_count, 0)
            expected_sha = hashlib.sha256(chunk1 + chunk2).hexdigest()[:32]
            conn = sqlite3.connect(self.rfdb)
            row = conn.execute(
                "SELECT size, sha FROM ring_manifest WHERE path=?", (dlf_name,)
            ).fetchone()
            conn.close()
            self.assertEqual(row, (len(chunk1 + chunk2), expected_sha))

    def test_incremental_sha256_truncated_trailing_packet_falls_back(self):
        dlf_name = "truncated.dlf"
        dlf_path = os.path.join(self.ring_dir, dlf_name)
        good_rec = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-86))
        # Header claims ln=64 (52B body), but only 10B of body are present
        trunc_rec = struct.pack("<HHQ", 64, lte_decode.LOG_PHY_SERING, 0x1000000000) + b"\x00" * 10
        blob = good_rec + trunc_rec
        with open(dlf_path, "wb") as fh:
            fh.write(blob)

        lte_decode._rspec = False
        with mock.patch("lte_decode._sha256_file", wraps=lte_decode._sha256_file) as spy_sha:
            # Pass 1 (active): stops before truncated tail, does not seal
            lte_decode.decode_once()
            self.assertEqual(spy_sha.call_count, 0)
            with open(self.state_f) as sf:
                st1 = json.load(sf)
            self.assertEqual(st1["offsets"][self.ring_dir + ":" + dlf_name], len(good_rec))
            conn = sqlite3.connect(self.rfdb)
            self.assertIsNone(
                conn.execute("SELECT size, sha FROM ring_manifest WHERE path=?", (dlf_name,)).fetchone()
            )
            conn.close()

            # Pass 2 (rotated by newer sibling): hashes full file via fallback, seals, advances off to sz
            sibling_path = os.path.join(self.ring_dir, "truncated_next.dlf")
            with open(sibling_path, "wb") as fh:
                fh.write(_pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-82)))
            lte_decode.decode_once()
            self.assertEqual(spy_sha.call_count, 1)

            with open(self.state_f) as sf:
                st2 = json.load(sf)
            self.assertEqual(st2["offsets"][self.ring_dir + ":" + dlf_name], len(blob))

            # Pass 3: already sealed and off == sz, must not re-read or re-hash
            lte_decode.decode_once()
            self.assertEqual(spy_sha.call_count, 1)

        expected_sha = hashlib.sha256(blob).hexdigest()[:32]
        conn = sqlite3.connect(self.rfdb)
        row = conn.execute(
            "SELECT size, sha FROM ring_manifest WHERE path=?", (dlf_name,)
        ).fetchone()
        conn.close()
        self.assertEqual(row, (len(blob), expected_sha))

    def _make_channel_spec(self):
        def dec_bch(obj, raw):
            if raw.startswith(b"MIB"):
                obj._val = {
                    "message": {
                        "dl-Bandwidth": "n50",
                        "phich-Config": {"phich-Resource": "one"},
                        "schedulingInfoSIB1-BR-r13": 0,
                        "systemInfoUnchanged-BR-r15": False,
                        "partEARFCN-r17": ("n0", 0),
                    }
                }
            else:
                raise ValueError("not mib")

        def dec_pcch(obj, raw):
            if raw.startswith(b"PCCH"):
                obj._val = {
                    "message": {
                        "c1": ("paging", {"paging-RecordList": [{"ue": 1}]})
                    }
                }
            else:
                raise ValueError("not pcch")

        def dec_dlsch(obj, raw):
            if raw.startswith(b"SIB1"):
                obj._val = {
                    "message": (
                        "c1",
                        (
                            "systemInformationBlockType1",
                            {
                                "cellAccessRelatedInfo": {
                                    "cellIdentity": (4242, 28),
                                    "trackingAreaCode": (77, 16),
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
            else:
                raise ValueError("not sib1")

        return _FakeRRCSpec({
            "BCCH_BCH_Message": _FakeASN1Obj("BCCH_BCH_Message", dec_bch),
            "PCCH_Message": _FakeASN1Obj("PCCH_Message", dec_pcch),
            "BCCH_DL_SCH_Message": _FakeASN1Obj("BCCH_DL_SCH_Message", dec_dlsch),
        })

    def test_rrc_channel_dispatch_all_five_channels(self):
        dlf_path = os.path.join(self.ring_dir, "channels.dlf")
        records = [
            _pack_rrc_ota_ext(101, 2100, 1, lte_decode.CH_BCCH_BCH, b"MIB_PKT", ev=2),
            _pack_rrc_ota_ext(102, 2100, 2, lte_decode.CH_PCCH, b"PCCH_PKT", ev=2),
            _pack_rrc_ota_ext(103, 2100, 3, lte_decode.CH_BCCH_DLSCH, b"SIB1_PKT", ev=2),
            _pack_rrc_ota_ext(104, 2100, 4, lte_decode.CH_CCCH, b"CCCH_PKT", ev=2),
            _pack_rrc_ota_ext(105, 2100, 5, lte_decode.CH_DL_DCCH, b"DCCH_PKT", ev=2),
        ]
        with open(dlf_path, "wb") as fh:
            for payload in records:
                fh.write(_pack_dlf_record(lte_decode.LOG_RRC_OTA, payload))

        lte_decode._rspec = self._make_channel_spec()
        with mock.patch("lte_decode._adec", wraps=lte_decode._adec) as spy_adec:
            lte_decode.decode_once()

        called_classes = [c.args[0] for c in spy_adec.call_args_list]
        self.assertEqual(
            called_classes,
            ["BCCH_BCH_Message", "PCCH_Message", "BCCH_DL_SCH_Message"],
        )
        for cls_name in ("BCCH_BCH_Message", "PCCH_Message", "BCCH_DL_SCH_Message"):
            self.assertEqual(lte_decode._rrc_cache[cls_name].from_uper_calls, 1)

        with open(self.cells_f) as fh:
            cells = json.load(fh)
        by_pci = {c["pci"]: c for c in cells}
        self.assertEqual(set(by_pci.keys()), {101, 102, 103, 104, 105})
        self.assertEqual(by_pci[104]["ch"], "CCCH")
        self.assertEqual(by_pci[105]["ch"], "DL_DCCH")
        self.assertEqual(by_pci[103]["cell_id"], 4242)

        with open(self.lte_state) as fh:
            state = json.load(fh)
        self.assertEqual(state["rrc_logs_total"], 5)
        self.assertEqual(state["mib_obs"], 1)
        self.assertEqual(state["paging_win"], 1)

    def test_rrc_channel_fallback_for_ev0_and_unknown_chtype(self):
        dlf_path = os.path.join(self.ring_dir, "fallback.dlf")
        records = [
            # ev == 0: must probe all classes even if chtype claims CCCH
            _pack_rrc_ota_ext(201, 2200, 1, lte_decode.CH_CCCH, b"MIB_V0", ev=0),
            _pack_rrc_ota_ext(202, 2200, 2, lte_decode.CH_CCCH, b"PCCH_V0", ev=0),
            _pack_rrc_ota_ext(203, 2200, 3, lte_decode.CH_CCCH, b"SIB1_V0", ev=0),
            # ev > 0 with unknown chtype (0x99): must probe all classes
            _pack_rrc_ota_ext(204, 2200, 4, 0x99, b"MIB_UNK", ev=2),
            _pack_rrc_ota_ext(205, 2200, 5, 0x99, b"PCCH_UNK", ev=2),
            _pack_rrc_ota_ext(206, 2200, 6, 0x99, b"SIB1_UNK", ev=2),
        ]
        with open(dlf_path, "wb") as fh:
            for payload in records:
                fh.write(_pack_dlf_record(lte_decode.LOG_RRC_OTA, payload))

        lte_decode._rspec = self._make_channel_spec()
        lte_decode.decode_once()

        with open(self.lte_state) as fh:
            state = json.load(fh)
        self.assertEqual(state["rrc_logs_total"], 6)
        self.assertEqual(state["mib_obs"], 2)
        self.assertEqual(state["paging_win"], 2)

        conn = sqlite3.connect(self.rfdb)
        sib1_pcis = [r[0] for r in conn.execute("SELECT pci FROM sib1 ORDER BY pci").fetchall()]
        conn.close()
        self.assertEqual(sib1_pcis, [203, 206])

    def test_missing_and_unreadable_ring_dir_does_not_abort_decode_once(self):
        missing_usb_ring = os.path.join(self.tmpdir, "usb_ring_missing")
        dlf_name = "0001.dlf"
        dlf_path = os.path.join(self.ring_dir, dlf_name)
        blob = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-84)) * 3
        with open(dlf_path, "wb") as fh:
            fh.write(blob)
        self._make_quiescent(dlf_path)

        lte_decode.RINGS = [missing_usb_ring, self.ring_dir]
        lte_decode._rspec = False
        lte_decode.decode_once()

        expected_sha = hashlib.sha256(blob).hexdigest()[:32]
        conn = sqlite3.connect(self.rfdb)
        rows = conn.execute("SELECT path, size, sha FROM ring_manifest").fetchall()
        conn.close()
        self.assertEqual(rows, [(dlf_name, len(blob), expected_sha)])
        self.assertTrue(os.path.exists(self.state_f))

        # Also verify OSError (e.g. PermissionError) on os.listdir for an existing ring dir
        unreadable_usb_ring = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(unreadable_usb_ring, exist_ok=True)
        dlf2_name = "0002.dlf"
        dlf2_path = os.path.join(self.ring_dir, dlf2_name)
        blob2 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-89)) * 2
        with open(dlf2_path, "wb") as fh:
            fh.write(blob2)
        self._make_quiescent(dlf2_path)

        orig_listdir = os.listdir

        def flaky_listdir(p):
            if p == unreadable_usb_ring:
                raise PermissionError("unreadable usb_ring")
            return orig_listdir(p)

        lte_decode.RINGS = [unreadable_usb_ring, self.ring_dir]
        with mock.patch("lte_decode.os.listdir", side_effect=flaky_listdir):
            lte_decode.decode_once()

        conn = sqlite3.connect(self.rfdb)
        rows2 = dict(
            (r[0], (r[1], r[2]))
            for r in conn.execute("SELECT path, size, sha FROM ring_manifest").fetchall()
        )
        conn.close()
        self.assertIn(dlf2_name, rows2)
        self.assertEqual(rows2[dlf2_name], (len(blob2), hashlib.sha256(blob2).hexdigest()[:32]))

    def test_dual_ring_same_filename_manifest_and_sha_keys_do_not_collide(self):
        usb_ring = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(usb_ring, exist_ok=True)
        lte_decode.RINGS = [usb_ring, self.ring_dir]
        lte_decode._rspec = False

        # Same-pass collision with identical file sizes and different payloads
        usb_blob = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-75)) * 4
        local_blob = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-95)) * 4
        self.assertEqual(len(usb_blob), len(local_blob))
        self.assertNotEqual(usb_blob, local_blob)

        usb_p1 = os.path.join(usb_ring, "0001.dlf")
        local_p1 = os.path.join(self.ring_dir, "0001.dlf")
        with open(usb_p1, "wb") as fh:
            fh.write(usb_blob)
        with open(local_p1, "wb") as fh:
            fh.write(local_blob)
        self._make_quiescent(usb_p1)
        self._make_quiescent(local_p1)

        # Seed a legacy unprefixed st["sha"] key to verify upgrade preserves it and still hashes
        with open(self.state_f, "w", encoding="utf-8") as fh:
            json.dump({"offsets": {}, "sha": {"legacy.dlf": 42}}, fh)

        lte_decode.decode_once()

        usb_sha = hashlib.sha256(usb_blob).hexdigest()[:32]
        local_sha = hashlib.sha256(local_blob).hexdigest()[:32]
        conn = sqlite3.connect(self.rfdb)
        manifest = {
            r[0]: (r[1], r[2])
            for r in conn.execute("SELECT path, size, sha FROM ring_manifest").fetchall()
        }
        conn.close()
        self.assertEqual(manifest["usb__0001.dlf"], (len(usb_blob), usb_sha))
        self.assertEqual(manifest["0001.dlf"], (len(local_blob), local_sha))

        with open(self.state_f, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["sha"]["legacy.dlf"], 42)
        self.assertEqual(st["sha"][f"{usb_ring}:0001.dlf"], len(usb_blob))
        self.assertEqual(st["sha"][f"{self.ring_dir}:0001.dlf"], len(local_blob))

        # Cross-pass collision: same filename and identical size arrives in local ring on next pass
        usb_blob2 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-72)) * 2
        local_blob2 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-98)) * 2
        self.assertEqual(len(usb_blob2), len(local_blob2))

        usb_p2 = os.path.join(usb_ring, "0002.dlf")
        with open(usb_p2, "wb") as fh:
            fh.write(usb_blob2)
        self._make_quiescent(usb_p2)
        lte_decode.decode_once()

        local_p2 = os.path.join(self.ring_dir, "0002.dlf")
        with open(local_p2, "wb") as fh:
            fh.write(local_blob2)
        self._make_quiescent(local_p2)
        lte_decode.decode_once()

        conn = sqlite3.connect(self.rfdb)
        manifest2 = {
            r[0]: (r[1], r[2])
            for r in conn.execute("SELECT path, size, sha FROM ring_manifest").fetchall()
        }
        conn.close()
        self.assertEqual(
            manifest2["usb__0002.dlf"],
            (len(usb_blob2), hashlib.sha256(usb_blob2).hexdigest()[:32]),
        )
        self.assertEqual(
            manifest2["0002.dlf"],
            (len(local_blob2), hashlib.sha256(local_blob2).hexdigest()[:32]),
        )


class TestQcTimestampAndChoiceDecoding(unittest.TestCase):
    def setUp(self):
        self._orig_rspec = lte_decode._rspec
        self._orig_cache = dict(lte_decode._rrc_cache)
        lte_decode._rrc_cache.clear()

    def tearDown(self):
        lte_decode._rspec = self._orig_rspec
        lte_decode._rrc_cache.clear()
        lte_decode._rrc_cache.update(self._orig_cache)

    def test_qc_ts_monotonic_across_20ms_boundary_and_mantissa_rollover(self):
        base_ticks = (1700000000 - lte_decode.QC_EPOCH) * 50
        base_q = base_ticks << 20
        prev = None
        for step in range(64):
            q = base_q + (step << 16)
            ts = lte_decode.qc_ts(q)
            expected = lte_decode.QC_EPOCH + (q >> 16) * 1.25e-3
            self.assertAlmostEqual(ts, expected, delta=1e-6)
            if prev is not None:
                self.assertGreater(ts, prev)
                self.assertAlmostEqual(ts - prev, 1.25e-3, delta=1e-6)
            prev = ts

        # Worst-case mantissa rollover: 0xFFFFF -> 0x100000 (19 ns true delta, sub-ULP in float64
        # at Unix epoch; previously jumped backwards by -0.979999 s)
        for q_before, q_after in (
            (0xFFFFF, 0x100000),
            (base_q | 0xFFFFF, (base_ticks + 1) << 20),
        ):
            t0 = lte_decode.qc_ts(q_before)
            t1 = lte_decode.qc_ts(q_after)
            self.assertGreaterEqual(t1, t0)
            self.assertLess(t1 - t0, 1e-6)

        # ld_test shares the exact same monotonic qc_ts implementation
        self.assertAlmostEqual(
            ld_test.qc_ts(base_q + (15 << 16)),
            lte_decode.QC_EPOCH + ((base_q + (15 << 16)) >> 16) * 1.25e-3,
            delta=1e-6,
        )

    def test_vendored_dlf_reader_timestamps_monotonic_across_20ms_boundary(self):
        import io
        qcsuper_src = os.path.join(DECK_DIR, "lte", "qcsuper", "src")
        if qcsuper_src not in sys.path:
            sys.path.insert(0, qcsuper_src)
        from qcsuper.inputs.dlf_read import DlfReader

        base_ticks = (1700000000 - lte_decode.QC_EPOCH) * 50
        base_q = base_ticks << 20
        qs = [base_q + (i << 16) for i in range(20)] + [base_q | 0xFFFFF, (base_ticks + 1) << 20]
        stream = b"".join(_pack_dlf_record(0xB112, b"\x00" * 4, qc_time=q) for q in qs)

        reader = DlfReader(io.BytesIO(stream))
        dispatched_ts = []
        reader.dispatch_diag_log = lambda lt, data, hdr, ts: dispatched_ts.append(ts)
        with self.assertRaises(SystemExit) as cm:
            reader.read_loop()
        self.assertEqual(cm.exception.code, 0)

        self.assertEqual(len(dispatched_ts), len(qs))
        for i in range(1, 20):
            self.assertAlmostEqual(dispatched_ts[i] - dispatched_ts[i - 1], 1.25e-3, delta=1e-6)
        self.assertGreaterEqual(dispatched_ts[-1], dispatched_ts[-2])
        self.assertLess(dispatched_ts[-1] - dispatched_ts[-2], 1e-6)

    def test_sib1_facts_and_dl_sch_facts_unwrap_pycrate_choice_tuples(self):
        sib1_msg = {
            "message": (
                "c1",
                (
                    "systemInformationBlockType1",
                    {
                        "cellAccessRelatedInfo": {
                            "plmn-IdentityList": [
                                {
                                    "plmn-Identity": {"mcc": [3, 1, 0], "mnc": [2, 6, 0]},
                                    "cellReservedForOperatorUse": "notReserved",
                                }
                            ],
                            "trackingAreaCode": (0x1A2B, 16),
                            "cellIdentity": (0x0123456, 28),
                        }
                    },
                ),
            )
        }
        facts = lte_decode.sib1_facts(sib1_msg)
        self.assertEqual(
            facts,
            {"cell_id": 0x0123456, "tac": 0x1A2B, "mcc": [3, 1, 0], "mnc": [2, 6, 0]},
        )

        si_msg = {
            "message": (
                "c1",
                (
                    "systemInformation",
                    {
                        "criticalExtensions": (
                            "systemInformation-r8",
                            {
                                "sib-TypeAndInfo": [
                                    ("sib3", {"cellReselectionInfoCommon": {}}),
                                    ("sib2", {"radioResourceConfigCommon": {}}),
                                ]
                            },
                        )
                    },
                ),
            )
        }

        def decode_dlsch(obj, raw):
            if raw == b"SIB1_RAW":
                obj._val = sib1_msg
            elif raw == b"SI_RAW":
                obj._val = si_msg
            else:
                raise ValueError("malformed UPER")

        lte_decode._rspec = _FakeRRCSpec(
            {"BCCH_DL_SCH_Message": _FakeASN1Obj("BCCH_DL_SCH_Message", decode_dlsch)}
        )

        self.assertEqual(
            lte_decode.dl_sch_facts(b"SIB1_RAW"),
            {"cell_id": 0x0123456, "tac": 0x1A2B, "mcc": [3, 1, 0], "mnc": [2, 6, 0]},
        )
        self.assertEqual(lte_decode.dl_sch_facts(b"SI_RAW"), {"si_types": ["sib2", "sib3"]})
        self.assertIsNone(lte_decode.dl_sch_facts(b"GARBAGE"))
        self.assertIsNone(lte_decode.sib1_facts({"message": ("messageClassExtension", {})}))

    def test_decode_sib_removed_from_lte_decode_and_ld_test(self):
        self.assertFalse(hasattr(lte_decode, "decode_sib"))
        self.assertFalse(hasattr(ld_test, "decode_sib"))

    def test_modem_log_scan_ring_dirs_inherits_monotonic_qc_ts(self):
        with tempfile.TemporaryDirectory() as td:
            dlf_path = os.path.join(td, "0001.dlf")
            base_ticks = (1700000000 - lte_decode.QC_EPOCH) * 50
            base_q = base_ticks << 20
            qs = [base_q + (step << 16) for step in range(14, 19)]
            with open(dlf_path, "wb") as fh:
                for idx, q in enumerate(qs):
                    body = bytearray(24)
                    body[modem_log.PHY_RSSI_OFF] = (-88 + idx) & 0xFF
                    body[modem_log.PHY_RSSI2_OFF] = (-79 + idx) & 0xFF
                    fh.write(_pack_dlf_record(modem_log.LOG_PHY_SERING, bytes(body), qc_time=q))

            state = {}
            with mock.patch.object(modem_log, "RING_DIRS", (td,)):
                _, stats = modem_log.scan_ring_dirs(state)

            self.assertIsNotNone(stats)
            self.assertEqual(stats["n"], len(qs))
            expected_last = lte_decode.QC_EPOCH + (qs[-1] >> 16) * 1.25e-3
            self.assertAlmostEqual(stats["t_last"], expected_last, delta=1e-6)


class TestShortReadGuardAndDeferredSealing(unittest.TestCase):
    """Tests short-read guarding and deferred ring_manifest sealing for both lte_decode and ld_test."""

    def _run_for_module(self, mod, fn):
        with tempfile.TemporaryDirectory(prefix=f"dlf_guard_{mod.__name__}_") as td:
            ring_dir = os.path.join(td, "ring")
            os.makedirs(ring_dir, exist_ok=True)
            paths = {
                "RING": ring_dir,
                "RFDB": os.path.join(td, "rf.db"),
                "LTE_STATE": os.path.join(td, "lte_state.json"),
                "STATE_F": os.path.join(td, "decode_state.json"),
                "CELLS_F": os.path.join(td, "decoded_cells.json"),
                "MIB_F": os.path.join(td, "mib_obs.json"),
                "PAGE_F": os.path.join(td, "paging_obs.json"),
                "PHY_F": os.path.join(td, "phy_rssi.json"),
            }
            if hasattr(mod, "RINGS"):
                paths["RINGS"] = [ring_dir]
            orig_rspec = mod._rspec
            orig_rrc_cache = dict(mod._rrc_cache)
            orig_sha_cache = dict(mod._sha_cache)
            mod._rrc_cache.clear()
            mod._sha_cache.clear()
            try:
                with mock.patch.multiple(mod, **paths):
                    fn(mod, td, ring_dir, paths)
            finally:
                mod._rspec = orig_rspec
                mod._rrc_cache.clear()
                mod._rrc_cache.update(orig_rrc_cache)
                mod._sha_cache.clear()
                mod._sha_cache.update(orig_sha_cache)

    def _offset_key(self, mod, ring_dir, fname):
        return f"{ring_dir}:{fname}" if hasattr(mod, "RINGS") else fname

    def _make_quiescent(self, path, extra_s=10.0):
        old_ts = os.path.getmtime(path) - (lte_decode.MANIFEST_QUIESCE_S + extra_s)
        os.utime(path, (old_ts, old_ts))

    def test_split_42_byte_rrc_ota_record_preserves_offset_and_decodes_on_next_pass(self):
        # 12B DLF header + 30B body (6B ext prefix + 7B ext hdr + 17B msg) = 42 bytes total
        msg = b"SIB1_SPLIT_17BYTE"
        self.assertEqual(len(msg), 17)
        body = _pack_rrc_ota_ext(321, 5110, 42, lte_decode.CH_BCCH_DLSCH, msg, ev=1)
        pkt = _pack_dlf_record(lte_decode.LOG_RRC_OTA, body)
        self.assertEqual(len(pkt), 42)

        def _check(mod, td, ring_dir, paths):
            dlf_name = "split_rrc.dlf"
            dlf_path = os.path.join(ring_dir, dlf_name)
            key = self._offset_key(mod, ring_dir, dlf_name)
            sib1_val = {"cell_id": 9999, "tac": 123, "mcc": [3, 1, 0], "mnc": [4, 1, 0]}

            mod._rspec = False
            with mock.patch.object(mod, "dl_sch_facts", return_value=sib1_val) as spy_dlsch, \
                 mock.patch.object(mod, "_sha256_file", wraps=mod._sha256_file) as spy_sha:
                # Pass 1: write first 22 bytes of the 42-byte 0xB0C0 record
                with open(dlf_path, "wb") as fh:
                    fh.write(pkt[:22])
                mod.decode_once()

                with open(paths["STATE_F"]) as sf:
                    st1 = json.load(sf)
                self.assertEqual(st1["offsets"].get(key, 0), 0)
                self.assertEqual(spy_dlsch.call_count, 0)
                with open(paths["CELLS_F"]) as cf:
                    self.assertEqual(json.load(cf), [])
                self.assertFalse(os.path.exists(paths["RFDB"]))

                # Pass 2: append remaining 20 bytes -> decodes cell and advances offset to 42
                with open(dlf_path, "ab") as fh:
                    fh.write(pkt[22:])
                mod.decode_once()

                with open(paths["STATE_F"]) as sf:
                    st2 = json.load(sf)
                self.assertEqual(st2["offsets"][key], 42)
                self.assertEqual(spy_dlsch.call_count, 1)
                with open(paths["CELLS_F"]) as cf:
                    cells = json.load(cf)
                self.assertEqual(len(cells), 1)
                self.assertEqual(cells[0]["pci"], 321)
                self.assertEqual(cells[0]["earfcn"], 5110)
                self.assertEqual(cells[0]["cell_id"], 9999)

                # Still active: zero ring_manifest rows yet
                conn = sqlite3.connect(paths["RFDB"])
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM sib1").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM ring_manifest").fetchone()[0], 0)
                conn.close()

                # Pass 3: quiesce -> seals from incremental _sha_cache without re-hashing disk
                self._make_quiescent(dlf_path)
                mod.decode_once()
                self.assertEqual(spy_sha.call_count, 0)
                conn = sqlite3.connect(paths["RFDB"])
                row = conn.execute(
                    "SELECT path, size, sha FROM ring_manifest WHERE path=?", (dlf_name,)
                ).fetchone()
                conn.close()
                self.assertEqual(row, (dlf_name, 42, hashlib.sha256(pkt).hexdigest()[:32]))

        for mod in (lte_decode, ld_test):
            with self.subTest(module=mod.__name__):
                self._run_for_module(mod, _check)

    def test_split_phy_record_holds_offset_and_decodes_on_completion(self):
        pkt = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-83))

        def _check(mod, td, ring_dir, paths):
            dlf_name = "split_phy.dlf"
            dlf_path = os.path.join(ring_dir, dlf_name)
            key = self._offset_key(mod, ring_dir, dlf_name)
            mod._rspec = False

            # Write header + partial body (more than PHY_RSSI_OFF bytes, but still short of ln - 12)
            split_at = len(pkt) - 2
            with open(dlf_path, "wb") as fh:
                fh.write(pkt[:split_at])
            mod.decode_once()

            with open(paths["STATE_F"]) as sf:
                st1 = json.load(sf)
            self.assertEqual(st1["offsets"].get(key, 0), 0)
            self.assertFalse(os.path.exists(paths["PHY_F"]))
            self.assertFalse(os.path.exists(paths["RFDB"]))

            # Append remaining 2 bytes -> decodes PHY sample once and advances offset
            with open(dlf_path, "ab") as fh:
                fh.write(pkt[split_at:])
            mod.decode_once()

            with open(paths["STATE_F"]) as sf:
                st2 = json.load(sf)
            self.assertEqual(st2["offsets"][key], len(pkt))
            conn = sqlite3.connect(paths["RFDB"])
            rows = conn.execute("SELECT rssi FROM phy").fetchall()
            conn.close()
            self.assertEqual(rows, [(-83,)])

        for mod in (lte_decode, ld_test):
            with self.subTest(module=mod.__name__):
                self._run_for_module(mod, _check)

    def test_deferred_sealing_on_rotation_and_quiescence_when_off_equals_sz(self):
        pkt1 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-80))
        pkt2 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-84))

        def _check(mod, td, ring_dir, paths):
            mod._rspec = False
            f1_name = "cap_20261220_100000.pcap.dlf"
            f2_name = "cap_20261220_101000.pcap.dlf"
            f1 = os.path.join(ring_dir, f1_name)
            f2 = os.path.join(ring_dir, f2_name)

            with mock.patch.object(mod, "_sha256_file", wraps=mod._sha256_file) as spy_sha:
                # Pass 1: f1 is active -> decoded, off == sz, zero ring_manifest rows
                with open(f1, "wb") as fh:
                    fh.write(pkt1)
                mod.decode_once()
                conn = sqlite3.connect(paths["RFDB"])
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM ring_manifest").fetchone()[0], 0)
                conn.close()

                # Pass 2: newer sibling f2 appears -> f1 seals (off == sz from Pass 1), f2 stays active
                with open(f2, "wb") as fh:
                    fh.write(pkt2)
                mod.decode_once()
                conn = sqlite3.connect(paths["RFDB"])
                rows = conn.execute("SELECT path, size, sha FROM ring_manifest ORDER BY path").fetchall()
                conn.close()
                self.assertEqual(rows, [(f1_name, len(pkt1), hashlib.sha256(pkt1).hexdigest()[:32])])

                # Pass 3: f2 becomes quiescent -> f2 seals (off == sz from Pass 2)
                self._make_quiescent(f2)
                mod.decode_once()
                conn = sqlite3.connect(paths["RFDB"])
                rows2 = conn.execute("SELECT path, size, sha FROM ring_manifest ORDER BY path").fetchall()
                conn.close()
                self.assertEqual(
                    rows2,
                    [
                        (f1_name, len(pkt1), hashlib.sha256(pkt1).hexdigest()[:32]),
                        (f2_name, len(pkt2), hashlib.sha256(pkt2).hexdigest()[:32]),
                    ],
                )
                # Both files sealed purely from incremental _sha_cache
                self.assertEqual(spy_sha.call_count, 0)

        for mod in (lte_decode, ld_test):
            with self.subTest(module=mod.__name__):
                self._run_for_module(mod, _check)

    def test_rotated_file_with_truncated_tail_seals_and_advances_offset(self):
        good_rec = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-87))
        trunc_body = struct.pack("<HHQ", 48, lte_decode.LOG_PHY_SERING, 0x1000000000) + b"\xaa" * 6
        trunc_hdr = b"\x11\x22\x33\x44"

        for label, tail in (("truncated_body", trunc_body), ("truncated_header", trunc_hdr)):
            blob = good_rec + tail

            def _check(mod, td, ring_dir, paths):
                mod._rspec = False
                dlf_name = "0001.dlf"
                dlf_path = os.path.join(ring_dir, dlf_name)
                key = self._offset_key(mod, ring_dir, dlf_name)

                with open(dlf_path, "wb") as fh:
                    fh.write(blob)

                with mock.patch.object(mod, "_sha256_file", wraps=mod._sha256_file) as spy_sha:
                    # Active: stops at len(good_rec), no manifest
                    mod.decode_once()
                    with open(paths["STATE_F"]) as sf:
                        st1 = json.load(sf)
                    self.assertEqual(st1["offsets"][key], len(good_rec))
                    self.assertEqual(spy_sha.call_count, 0)

                    # Rotate by creating newer sibling -> hashes full file, seals, advances off to len(blob)
                    with open(os.path.join(ring_dir, "0002.dlf"), "wb") as fh:
                        fh.write(good_rec)
                    mod.decode_once()
                    self.assertEqual(spy_sha.call_count, 1)

                    with open(paths["STATE_F"]) as sf:
                        st2 = json.load(sf)
                    self.assertEqual(st2["offsets"][key], len(blob))
                    conn = sqlite3.connect(paths["RFDB"])
                    row = conn.execute(
                        "SELECT path, size, sha FROM ring_manifest WHERE path=?", (dlf_name,)
                    ).fetchone()
                    conn.close()
                    self.assertEqual(row, (dlf_name, len(blob), hashlib.sha256(blob).hexdigest()[:32]))

                    # Subsequent pass skips dead tail without re-hashing
                    mod.decode_once()
                    self.assertEqual(spy_sha.call_count, 1)

            for mod in (lte_decode, ld_test):
                with self.subTest(module=mod.__name__, case=label):
                    self._run_for_module(mod, _check)

    def test_quiescent_file_refreshes_manifest_when_later_appended(self):
        pkt1 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-81))
        pkt2 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-79))

        def _check(mod, td, ring_dir, paths):
            mod._rspec = False
            dlf_name = "paused.dlf"
            dlf_path = os.path.join(ring_dir, dlf_name)

            with mock.patch.object(mod, "_sha256_file", wraps=mod._sha256_file) as spy_sha:
                # Write pkt1 and quiesce -> seals with pkt1 hash
                with open(dlf_path, "wb") as fh:
                    fh.write(pkt1)
                self._make_quiescent(dlf_path)
                mod.decode_once()
                conn = sqlite3.connect(paths["RFDB"])
                row1 = conn.execute(
                    "SELECT size, sha FROM ring_manifest WHERE path=?", (dlf_name,)
                ).fetchone()
                conn.close()
                self.assertEqual(row1, (len(pkt1), hashlib.sha256(pkt1).hexdigest()[:32]))

                # Append pkt2 (fresh mtime -> active again; manifest stays at pkt1 until re-sealed)
                with open(dlf_path, "ab") as fh:
                    fh.write(pkt2)
                mod.decode_once()
                conn = sqlite3.connect(paths["RFDB"])
                row_mid = conn.execute(
                    "SELECT size, sha FROM ring_manifest WHERE path=?", (dlf_name,)
                ).fetchone()
                conn.close()
                self.assertEqual(row_mid, (len(pkt1), hashlib.sha256(pkt1).hexdigest()[:32]))

                # Quiesce again -> INSERT OR REPLACE refreshes manifest row using incremental _sha_cache
                self._make_quiescent(dlf_path)
                mod.decode_once()
                conn = sqlite3.connect(paths["RFDB"])
                row2 = conn.execute(
                    "SELECT size, sha FROM ring_manifest WHERE path=?", (dlf_name,)
                ).fetchone()
                conn.close()
                self.assertEqual(
                    row2,
                    (len(pkt1) + len(pkt2), hashlib.sha256(pkt1 + pkt2).hexdigest()[:32]),
                )
                self.assertEqual(spy_sha.call_count, 0)

        for mod in (lte_decode, ld_test):
            with self.subTest(module=mod.__name__):
                self._run_for_module(mod, _check)

    def test_multi_ring_sealing_is_scoped_per_ring_directory(self):
        pkt_usb = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-88))
        pkt_live = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-82))

        with tempfile.TemporaryDirectory(prefix="dlf_multiring_") as td:
            usb_ring = os.path.join(td, "usb_ring")
            live_ring = os.path.join(td, "ring")
            os.makedirs(usb_ring, exist_ok=True)
            os.makedirs(live_ring, exist_ok=True)
            rfdb = os.path.join(td, "rf.db")
            paths = {
                "RING": live_ring,
                "RINGS": [usb_ring, live_ring],
                "RFDB": rfdb,
                "LTE_STATE": os.path.join(td, "lte_state.json"),
                "STATE_F": os.path.join(td, "decode_state.json"),
                "CELLS_F": os.path.join(td, "decoded_cells.json"),
                "MIB_F": os.path.join(td, "mib_obs.json"),
                "PAGE_F": os.path.join(td, "paging_obs.json"),
                "PHY_F": os.path.join(td, "phy_rssi.json"),
            }
            orig_rspec = lte_decode._rspec
            orig_sha_cache = dict(lte_decode._sha_cache)
            lte_decode._sha_cache.clear()
            lte_decode._rspec = False
            try:
                with mock.patch.multiple(lte_decode, **paths):
                    usb_file = os.path.join(usb_ring, "0001_usb.dlf")
                    live_file = os.path.join(live_ring, "9999_live.dlf")
                    with open(usb_file, "wb") as fh:
                        fh.write(pkt_usb)
                    with open(live_file, "wb") as fh:
                        fh.write(pkt_live)

                    # Newer filename in live_ring must NOT prematurely seal usb_file in usb_ring
                    lte_decode.decode_once()
                    conn = sqlite3.connect(rfdb)
                    self.assertEqual(conn.execute("SELECT COUNT(*) FROM ring_manifest").fetchone()[0], 0)
                    conn.close()

                    # Once usb_file becomes quiescent, only usb_file seals
                    self._make_quiescent(usb_file)
                    lte_decode.decode_once()
                    conn = sqlite3.connect(rfdb)
                    rows = conn.execute("SELECT path, size, sha FROM ring_manifest").fetchall()
                    conn.close()
                    self.assertEqual(
                        rows,
                        [("usb__0001_usb.dlf", len(pkt_usb), hashlib.sha256(pkt_usb).hexdigest()[:32])],
                    )
            finally:
                lte_decode._rspec = orig_rspec
                lte_decode._sha_cache.clear()
                lte_decode._sha_cache.update(orig_sha_cache)


if __name__ == "__main__":
    unittest.main()
