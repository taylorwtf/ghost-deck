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
    # ev < 8 => uint16 freq; ev >= 8 => uint32 freq; ev >= 25 => 8B prefix with nc_rel
    if ev >= 25:
        prefix = struct.pack("<BBBHBH", ev, 10, 0, 0, 0, phy)
    else:
        prefix = struct.pack("<BBBBH", ev, 10, 0, 0, phy)
    fmt = "<HHBH" if ev < 8 else "<IHBH"
    hdr = struct.pack(fmt, freq, sfn, chtype, len(msg))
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

    def test_chunked_sha256_matches_full_file_hash_and_ring_manifest(self):
        for size in (0, 123, 65536, 65536 * 3 + 777):
            p = os.path.join(self.tmpdir, f"blob_{size}.bin")
            data = os.urandom(size)
            with open(p, "wb") as fh:
                fh.write(data)
            expected = hashlib.sha256(data).hexdigest()[:32]
            self.assertEqual(lte_decode._sha256_file(p), expected)

        # Verify decode_once writes the exact same chunked SHA-256 into ring_manifest
        dlf_name = "multi_chunk.dlf"
        dlf_path = os.path.join(self.ring_dir, dlf_name)
        # Write > 128 KiB of valid PHY records so multiple 65,536-byte chunks are read
        rec = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-85))
        blob = rec * ((150_000 // len(rec)) + 1)
        with open(dlf_path, "wb") as fh:
            fh.write(blob)

        lte_decode._rspec = False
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
            # Cycle 1: initial write, streamed without _sha256_file
            with open(dlf_path, "wb") as fh:
                fh.write(rec1)
            lte_decode.decode_once()
            self.assertEqual(spy_sha.call_count, 0)

            # Simulate mid-file daemon restart: clear in-memory _sha_cache, append more data
            lte_decode._sha_cache.clear()
            with open(dlf_path, "ab") as fh:
                fh.write(rec2)
            lte_decode.decode_once()
            self.assertEqual(spy_sha.call_count, 1)

            expected_after_restart = hashlib.sha256(rec1 + rec2).hexdigest()[:32]
            conn = sqlite3.connect(self.rfdb)
            row = conn.execute(
                "SELECT size, sha FROM ring_manifest WHERE path=?", (dlf_name,)
            ).fetchone()
            conn.close()
            self.assertEqual(row, (len(rec1 + rec2), expected_after_restart))

            # Seed cache with current state, then replace file with a new inode that is larger
            rec3 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-92)) * 15
            # Prime cache for current inode/offset first so mismatch is strictly due to inode change
            st_now = os.stat(dlf_path)
            lte_decode._sha_cache[self.ring_dir + ":" + dlf_name] = (st_now.st_ino, st_now.st_size, hashlib.sha256(rec1 + rec2))

            tmp_new = dlf_path + ".new"
            with open(tmp_new, "wb") as fh:
                fh.write(rec3)
            os.replace(tmp_new, dlf_path)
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

            # Cycle 3 replays cleanly without calling _sha256_file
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
                    "message": (
                        "c1",
                        ("paging", {"pagingRecordList": [{"ue": 1}]}),
                    )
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
        self.assertEqual(by_pci[104]["ch"], "DL_CCCH")
        self.assertEqual(by_pci[105]["ch"], "DL_DCCH")
        self.assertEqual(by_pci[103]["cell_id"], 4242)
        self.assertEqual(by_pci[102]["paging_recs"], 1)

        with open(self.lte_state) as fh:
            state = json.load(fh)
        self.assertEqual(state["rrc_logs_total"], 5)
        self.assertEqual(state["mib_obs"], 1)
        self.assertEqual(state["paging_win"], 1)

    def test_rrc_strict_dispatch_skips_unmapped_reserved_and_non_decoded_without_mib_probe(self):
        dlf_path = os.path.join(self.ring_dir, "strict_skip.dlf")
        records = [
            # ev == 0 unmapped chtype (0, 0x99): must be skipped, never probed
            _pack_rrc_ota_ext(201, 2200, 1, 0, b"MIB_V0_UNMAPPED", ev=0),
            _pack_rrc_ota_ext(202, 2200, 2, 0x99, b"MIB_V0_UNK", ev=0),
            # ev > 0 with unknown chtype (0x99) and reserved 254/255: must be skipped
            _pack_rrc_ota_ext(203, 2200, 3, 0x99, b"MIB_UNK", ev=14),
            _pack_rrc_ota_ext(204, 2200, 4, 254, b"MIB_RES254", ev=14),
            _pack_rrc_ota_ext(205, 2200, 5, 255, b"MIB_RES255", ev=19),
            # Recognized non-decoded channels (DL_CCCH, DL_DCCH): record cell metadata, never probe
            _pack_rrc_ota_ext(206, 2200, 6, 6, b"MIB_LOOKALIKE_CCCH", ev=14),
            _pack_rrc_ota_ext(207, 2200, 7, 7, b"MIB_LOOKALIKE_DCCH", ev=14),
        ]
        with open(dlf_path, "wb") as fh:
            for payload in records:
                fh.write(_pack_dlf_record(lte_decode.LOG_RRC_OTA, payload))

        lte_decode._rspec = self._make_channel_spec()
        with mock.patch("lte_decode._adec", wraps=lte_decode._adec) as spy_adec:
            lte_decode.decode_once()

        self.assertEqual(spy_adec.call_count, 0)
        self.assertFalse(os.path.exists(self.mib_f))

        with open(self.cells_f) as fh:
            cells = json.load(fh)
        by_pci = {c["pci"]: c for c in cells}
        self.assertEqual(set(by_pci.keys()), {206, 207})
        self.assertEqual(by_pci[206]["ch"], "DL_CCCH")
        self.assertEqual(by_pci[207]["ch"], "DL_DCCH")

        with open(self.lte_state) as fh:
            state = json.load(fh)
        self.assertEqual(state["rrc_logs_total"], 2)
        self.assertEqual(state["mib_obs"], 0)
        self.assertEqual(state["paging_win"], 0)

    def test_standard_lte_versions_decode_sib1_si_pcch_without_fake_mibs(self):
        dlf_path = os.path.join(self.ring_dir, "std_lte_versions.dlf")
        # Across v0, v9, v14, v19 (and v26 >= 26): SIB1, SI, PCCH, plus one real BCCH_BCH
        records = [
            # v0: BCCH_DL_SCH=2 (SIB1), PCCH=4
            _pack_rrc_ota_ext(301, 5110, 1, 2, b"SIB1_V0", ev=0),
            _pack_rrc_ota_ext(302, 5110, 2, 4, b"PCCH_V0", ev=0),
            # v9: BCCH_DL_SCH=9 (SI), PCCH=11
            _pack_rrc_ota_ext(303, 5110, 3, 9, b"SI_V9", ev=9),
            _pack_rrc_ota_ext(304, 5110, 4, 11, b"PCCH_V9", ev=9),
            # v14: BCCH_DL_SCH=2 (SIB1), PCCH=5
            _pack_rrc_ota_ext(305, 5110, 5, 2, b"SIB1_V14", ev=14),
            _pack_rrc_ota_ext(306, 5110, 6, 5, b"PCCH_V14", ev=14),
            # v19: BCCH_DL_SCH=3 (SI), PCCH=7, and v26 BCCH_DL_SCH=3 (SIB1)
            _pack_rrc_ota_ext(307, 5110, 7, 3, b"SI_V19", ev=19),
            _pack_rrc_ota_ext(308, 5110, 8, 7, b"PCCH_V19", ev=19),
            _pack_rrc_ota_ext(309, 5110, 9, 3, b"SIB1_V26", ev=26),
        ]
        with open(dlf_path, "wb") as fh:
            for payload in records:
                fh.write(_pack_dlf_record(lte_decode.LOG_RRC_OTA, payload))

        # Simulate greedy 3GPP MIB decoder that would accept ANY payload if wrongly invoked!
        def greedy_bch(obj, raw):
            obj._val = {
                "message": {
                    "dl-Bandwidth": "n50",
                    "phich-Config": {"phich-Resource": "one"},
                    "schedulingInfoSIB1-BR-r13": 0,
                    "systemInfoUnchanged-BR-r15": False,
                    "partEARFCN-r17": ("n0", 0),
                }
            }

        def dec_pcch(obj, raw):
            if raw.startswith(b"PCCH"):
                obj._val = {"message": {"c1": ("paging", {"paging-RecordList": [{"ue": 1}]})}}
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
                                    "cellIdentity": (9001, 28),
                                    "trackingAreaCode": (88, 16),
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
            elif raw.startswith(b"SI_"):
                obj._val = {
                    "message": (
                        "c1",
                        (
                            "systemInformation",
                            {
                                "criticalExtensions": (
                                    "systemInformation-r8",
                                    {
                                        "sib-TypeAndInfo": [
                                            ("sib2", {}),
                                            ("sib3", {}),
                                        ]
                                    },
                                )
                            },
                        ),
                    )
                }
            else:
                raise ValueError("not dlsch")

        lte_decode._rspec = _FakeRRCSpec({
            "BCCH_BCH_Message": _FakeASN1Obj("BCCH_BCH_Message", greedy_bch),
            "PCCH_Message": _FakeASN1Obj("PCCH_Message", dec_pcch),
            "BCCH_DL_SCH_Message": _FakeASN1Obj("BCCH_DL_SCH_Message", dec_dlsch),
        })

        with mock.patch("lte_decode._adec", wraps=lte_decode._adec) as spy_adec:
            lte_decode.decode_once()

        called_classes = [c.args[0] for c in spy_adec.call_args_list]
        self.assertNotIn("BCCH_BCH_Message", called_classes)
        self.assertFalse(os.path.exists(self.mib_f))

        with open(self.lte_state) as fh:
            state = json.load(fh)
        self.assertEqual(state["rrc_logs_total"], 9)
        self.assertEqual(state["mib_obs"], 0)
        self.assertEqual(state["paging_win"], 4)

        with open(self.cells_f) as fh:
            by_pci = {c["pci"]: c for c in json.load(fh)}
        self.assertEqual(by_pci[301]["cell_id"], 9001)
        self.assertEqual(by_pci[303]["si_types"], ["sib2", "sib3"])
        self.assertEqual(by_pci[305]["cell_id"], 9001)
        self.assertEqual(by_pci[307]["si_types"], ["sib2", "sib3"])
        self.assertEqual(by_pci[309]["cell_id"], 9001)

        conn = sqlite3.connect(self.rfdb)
        sib1_pcis = [r[0] for r in conn.execute("SELECT pci FROM sib1 ORDER BY pci").fetchall()]
        conn.close()
        self.assertEqual(sib1_pcis, [301, 305, 309])

    def test_missing_and_unreadable_ring_dir_does_not_abort_decode_once(self):
        missing_usb_ring = os.path.join(self.tmpdir, "usb_ring_missing")
        dlf_name = "0001.dlf"
        dlf_path = os.path.join(self.ring_dir, dlf_name)
        blob = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-84)) * 3
        with open(dlf_path, "wb") as fh:
            fh.write(blob)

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
        blob2 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-89)) * 2
        with open(os.path.join(self.ring_dir, dlf2_name), "wb") as fh:
            fh.write(blob2)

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

        with open(os.path.join(usb_ring, "0001.dlf"), "wb") as fh:
            fh.write(usb_blob)
        with open(os.path.join(self.ring_dir, "0001.dlf"), "wb") as fh:
            fh.write(local_blob)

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

        with open(os.path.join(usb_ring, "0002.dlf"), "wb") as fh:
            fh.write(usb_blob2)
        lte_decode.decode_once()

        with open(os.path.join(self.ring_dir, "0002.dlf"), "wb") as fh:
            fh.write(local_blob2)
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

    def test_vendored_dlf_reader_uses_utc_epoch_and_bounds_under_non_utc_tz(self):
        import importlib
        import io
        import time
        from datetime import datetime, timezone

        if not hasattr(time, "tzset"):
            self.skipTest("time.tzset() is not available on this platform")

        qcsuper_src = os.path.join(DECK_DIR, "lte", "qcsuper", "src")
        if qcsuper_src not in sys.path:
            sys.path.insert(0, qcsuper_src)

        def _utc_to_qc_time(unix_ts, mantissa=0):
            ticks = int(round((unix_ts - lte_decode.QC_EPOCH) * 50))
            return (ticks << 20) | mantissa

        ts_min = datetime(2010, 1, 1, tzinfo=timezone.utc).timestamp()
        ts_max = datetime(2050, 1, 1, tzinfo=timezone.utc).timestamp()

        q_below_min = _utc_to_qc_time(ts_min - 1)
        q_at_min = _utc_to_qc_time(ts_min)
        q_mid = _utc_to_qc_time(1700000000, mantissa=0x80000)
        q_at_max = _utc_to_qc_time(ts_max)
        q_above_max = _utc_to_qc_time(ts_max + 1)
        q_below_min_after = _utc_to_qc_time(ts_min - 1)

        qs = [q_below_min, q_at_min, q_mid, q_at_max, q_above_max, q_below_min_after]
        stream = b"".join(_pack_dlf_record(0xB112, b"\x00" * 4, qc_time=q) for q in qs)

        orig_tz = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "EST5EDT"
            time.tzset()

            import qcsuper.inputs.dlf_read as dlf_read
            dlf_read = importlib.reload(dlf_read)

            self.assertEqual(dlf_read.TIMESTAMP_OFFSET, float(lte_decode.QC_EPOCH))
            self.assertEqual(dlf_read.TIMESTAMP_MIN, ts_min)
            self.assertEqual(dlf_read.TIMESTAMP_MAX, ts_max)

            reader = dlf_read.DlfReader(io.BytesIO(stream))
            dispatched_ts = []
            reader.dispatch_diag_log = lambda lt, data, hdr, ts: dispatched_ts.append(ts)
            with self.assertRaises(SystemExit) as cm:
                reader.read_loop()
            self.assertEqual(cm.exception.code, 0)
        finally:
            if orig_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = orig_tz
            time.tzset()

        self.assertEqual(len(dispatched_ts), len(qs))
        # Out-of-bounds below TIMESTAMP_MIN before any valid packet keeps initial 0
        self.assertEqual(dispatched_ts[0], 0)
        # In-bounds packets (including exact UTC boundaries) match lte_decode.qc_ts exactly
        self.assertAlmostEqual(dispatched_ts[1], lte_decode.qc_ts(q_at_min), delta=1e-6)
        self.assertEqual(dispatched_ts[1], ts_min)
        self.assertAlmostEqual(dispatched_ts[2], lte_decode.qc_ts(q_mid), delta=1e-6)
        self.assertAlmostEqual(dispatched_ts[3], lte_decode.qc_ts(q_at_max), delta=1e-6)
        self.assertEqual(dispatched_ts[3], ts_max)
        # Out-of-bounds packets above TIMESTAMP_MAX or below TIMESTAMP_MIN retain previous timestamp
        self.assertEqual(dispatched_ts[4], ts_max)
        self.assertEqual(dispatched_ts[5], ts_max)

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

    def test_page_count_unwraps_pcch_choice_tuples_and_reads_paging_record_list(self):
        # Shared alias between lte_decode and ld_test
        self.assertIs(ld_test.page_count, lte_decode.page_count)

        # Standard PCCH_Message with pagingRecordList and sibling nonCriticalExtension
        paging_with_ext = {
            "message": (
                "c1",
                (
                    "paging",
                    {
                        "pagingRecordList": [
                            {"ue-Identity": ("s-TMSI", {"mmec": (1, 8), "m-TMSI": (2, 32)}), "cn-Domain": "ps"},
                            {"ue-Identity": ("s-TMSI", {"mmec": (3, 8), "m-TMSI": (4, 32)}), "cn-Domain": "cs"},
                        ],
                        "nonCriticalExtension": {
                            "lateNonCriticalExtension": b"\x00",
                            "pagingRecordList": [{"ue": 99}],
                        },
                    },
                ),
            )
        }
        self.assertEqual(lte_decode.page_count(paging_with_ext), 2)

        # Empty or absent pagingRecordList (e.g. systemInfoModification / etws-Indication)
        self.assertEqual(
            lte_decode.page_count({"message": ("c1", ("paging", {"pagingRecordList": []}))}),
            0,
        )
        self.assertEqual(
            lte_decode.page_count({
                "message": (
                    "c1",
                    (
                        "paging",
                        {
                            "systemInfoModification": "true",
                            "nonCriticalExtension": {"lateNonCriticalExtension": b"\x01"},
                        },
                    ),
                )
            }),
            0,
        )
        # Hyphenated legacy key must not be matched
        self.assertEqual(
            lte_decode.page_count({
                "message": ("c1", ("paging", {"paging-RecordList": [{"ue": 1}]}))
            }),
            0,
        )

        # messageClassExtension and unknown c1 choice
        self.assertEqual(
            lte_decode.page_count({"message": ("messageClassExtension", {})}),
            0,
        )
        self.assertEqual(
            lte_decode.page_count({
                "message": ("c1", ("otherChoice", {"pagingRecordList": [{"ue": 1}]}))
            }),
            0,
        )

        # Malformed inputs and non-list pagingRecordList
        for bad in (
            None,
            [],
            "pcch",
            {},
            {"message": None},
            {"message": ("c1",)},
            {"message": ("c1", "not-a-tuple")},
            {"message": ("c1", ("paging", None))},
            {"message": ("c1", ("paging", []))},
            {"message": ("c1", ("paging", {"pagingRecordList": None}))},
            {"message": ("c1", ("paging", {"pagingRecordList": "not-a-list"}))},
            {"message": ("c1", ("paging", {"pagingRecordList": {"ue": 1}}))},
            {"message": ("c1", ("paging", {"pagingRecordList": 3}))},
        ):
            self.assertEqual(lte_decode.page_count(bad), 0)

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


class TestLteChannelMappingAndLdTestParity(unittest.TestCase):
    def test_resolve_lte_channel_matches_qcsuper_tables_and_normalization(self):
        # Reserved values 254 and 255 always return None across all versions
        for ev in (0, 2, 9, 12, 14, 15, 19, 25, 26, 30):
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 254))
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 255))

        # v0 (and other non-v9/v14/v19 versions like ev=0, 2, 8)
        for ev in (0, 2, 8):
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 1), "BCCH_BCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 2), "BCCH_DL_SCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 3), "MCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 4), "PCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 5), "DL_CCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 6), "DL_DCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 7), "UL_CCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 8), "UL_DCCH")
            # Non-overlapping v9 IDs remain available (matching qcsuper)
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 9), "BCCH_DL_SCH")
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 0))
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 0x99))

        # v9 (ev=9, 12)
        for ev in (9, 12):
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 1))
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 7))
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 8), "BCCH_BCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 9), "BCCH_DL_SCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 10), "MCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 11), "PCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 12), "DL_CCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 13), "DL_DCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 14), "UL_CCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 15), "UL_DCCH")

        # v14 (ev in 14, 15, 16, 20, 24, 25)
        for ev in (14, 15, 16, 20, 24, 25):
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 1), "BCCH_BCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 2), "BCCH_DL_SCH")
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 3))
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 4), "MCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 5), "PCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 6), "DL_CCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 7), "DL_DCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 8), "UL_CCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 9), "UL_DCCH")

        # v19 (ev == 19 or ev >= 26)
        for ev in (19, 26, 30):
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 1), "BCCH_BCH")
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 2))
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 3), "BCCH_DL_SCH")
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 4))
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 5))
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 6), "MCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 7), "PCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 8), "DL_CCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 9), "DL_DCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 10), "UL_CCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 11), "UL_DCCH")

        # NB-IoT (45..52) and shifted NB-IoT range (53..61 -> subtract 9)
        for ev in (0, 9, 14, 19, 26):
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 45), "BCCH_BCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 46), "BCCH_DL_SCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 47), "PCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 48), "DL_CCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 49), "DL_DCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 50), "UL_CCCH")
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 51))
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 52), "UL_DCCH")
            # Shifted NB-IoT 53..61 (-9 => 44..52)
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 53))
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 54), "BCCH_BCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 55), "BCCH_DL_SCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 56), "PCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 57), "DL_CCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 58), "DL_DCCH")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 59), "UL_CCCH")
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 60))
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 61), "UL_DCCH")
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 62))

    def test_parse_ext_preserves_ev_and_filters_reserved_chtypes(self):
        payload = _pack_rrc_ota_ext(412, 1850, 99, 3, b"HELLO", ev=19)
        pr = lte_decode.parse_ext(payload)
        self.assertEqual(pr, (412, 1850, 99, 3, b"HELLO", 19))

        for reserved in (254, 255):
            self.assertIsNone(lte_decode.parse_ext(_pack_rrc_ota_ext(412, 1850, 99, reserved, b"HELLO", ev=14)))

    def test_parse_ext_padded_v4_and_v14_frames_strip_padding_without_sib_shift(self):
        rrc_body = b"\x10\x20\x30\x40\x50\x60"

        # v4 (2-byte freq), no SIB mask, 2 bytes trailing padding
        payload_v4_padded = _pack_rrc_ota_ext(50, 300, 10, 6, rrc_body, ev=4) + b"\xff\xff"
        self.assertEqual(
            lte_decode.parse_ext(payload_v4_padded),
            (50, 300, 10, 6, rrc_body, 4),
        )

        # v14 (4-byte freq), no SIB mask, 4 bytes trailing padding
        payload_v14_padded = _pack_rrc_ota_ext(100, 1850, 123, 2, rrc_body, ev=14) + b"\x00\x00\x00\x00"
        self.assertEqual(
            lte_decode.parse_ext(payload_v14_padded),
            (100, 1850, 123, 2, rrc_body, 14),
        )

    def test_parse_ext_v25_sib_mask_unpadded_and_padded(self):
        rrc_body = b"\x10\x20\x30\x40\x50\x60"

        # v25 (8-byte prefix, 4-byte freq), 4-byte SIB mask, exact length
        payload_v25_sib = (
            struct.pack("<BBBHBH", 25, 15, 0, 0, 1, 200)
            + struct.pack("<IHBIH", 6300, 456, 2, 0x00000001, len(rrc_body))
            + rrc_body
        )
        self.assertEqual(
            lte_decode.parse_ext(payload_v25_sib),
            (200, 6300, 456, 2, rrc_body, 25),
        )

        # v25 with 4-byte SIB mask (lower 16 bits == 0 or > avail_base) and trailing padding
        payload_v25_sib_padded = (
            struct.pack("<BBBHBH", 25, 15, 0, 0, 1, 201)
            + struct.pack("<IHBIH", 6300, 457, 2, 0x00010000, len(rrc_body))
            + rrc_body
            + b"\xaa\xbb\xcc\xdd"
        )
        self.assertEqual(
            lte_decode.parse_ext(payload_v25_sib_padded),
            (201, 6300, 457, 2, rrc_body, 25),
        )

    def test_parse_ext_rejects_truncated_frames(self):
        # Declared length 10, only 2 bytes available (shorter than sib_hsz)
        trunc_short = (
            struct.pack("<BBBBH", 14, 10, 0, 1, 100)
            + struct.pack("<IHBH", 1850, 123, 2, 10)
            + b"\xaa\xbb"
        )
        self.assertIsNone(lte_decode.parse_ext(trunc_short))

        # Declared length 20, 6 bytes available (>= sib_hsz) with invalid sib_len (0xffff)
        trunc_long = (
            struct.pack("<BBBBH", 14, 10, 0, 1, 100)
            + struct.pack("<IHBH", 1850, 123, 2, 20)
            + b"\xaa\xbb\xff\xff\xcc\xdd"
        )
        self.assertIsNone(lte_decode.parse_ext(trunc_long))

        # Truncated SIB-mask frame on v25 (declared sib_len 12, only 4 bytes available)
        trunc_v25_sib = (
            struct.pack("<BBBHBH", 25, 15, 0, 0, 1, 200)
            + struct.pack("<IHBIH", 6300, 456, 2, 0x0000FFFF, 12)
            + b"\x01\x02\x03\x04"
        )
        self.assertIsNone(lte_decode.parse_ext(trunc_v25_sib))

    def test_parse_ext_accepts_zero_and_one_byte_payloads(self):
        payload_0 = _pack_rrc_ota_ext(301, 1850, 12, 3, b"", ev=14)
        self.assertEqual(
            lte_decode.parse_ext(payload_0),
            (301, 1850, 12, 3, b"", 14),
        )

        payload_1 = _pack_rrc_ota_ext(302, 1850, 13, 3, b"\x7f", ev=14)
        self.assertEqual(
            lte_decode.parse_ext(payload_1),
            (302, 1850, 13, 3, b"\x7f", 14),
        )

    def test_dispatch_rrc_ota_decodes_padded_mib_frame(self):
        mib_bytes = b"\x68\x00\x00"
        padded_mib = _pack_rrc_ota_ext(412, 1850, 99, 1, mib_bytes, ev=14) + b"\x00\x00\x00\x00"
        seen_msgs = []

        def fake_adec(cls_name, raw, maxoff=3):
            seen_msgs.append((cls_name, raw))
            if cls_name == "BCCH_BCH_Message" and raw == mib_bytes:
                return {
                    "message": {
                        "dl-Bandwidth": "n50",
                        "phich-Config": {"phich-Resource": "one"},
                        "schedulingInfoSIB1-BR-r13": 0,
                        "systemInfoUnchanged-BR-r15": False,
                        "partEARFCN-r17": ("n0", 0),
                    }
                }
            return None

        res = lte_decode.dispatch_rrc_ota(padded_mib, 0x1000000000, now=1234.5, adec_fn=fake_adec)
        self.assertIsNotNone(res)
        self.assertEqual(res["ch"], "BCCH_BCH")
        self.assertEqual(seen_msgs, [("BCCH_BCH_Message", mib_bytes)])
        self.assertIsNotNone(res["mib"])
        self.assertEqual(res["mib"][1]["dl_bw"], "n50")

    def test_ld_test_delegates_and_matches_lte_decode_parity(self):
        self.assertIs(ld_test.resolve_lte_channel, lte_decode.resolve_lte_channel)
        self.assertIs(ld_test.dispatch_rrc_ota, lte_decode.dispatch_rrc_ota)
        self.assertIs(ld_test.parse_ext, lte_decode.parse_ext)

        def fake_adec(cls_name, raw, maxoff=3):
            if cls_name == "BCCH_BCH_Message":
                return {
                    "message": {
                        "dl-Bandwidth": "n50",
                        "phich-Config": {"phich-Resource": "one"},
                        "schedulingInfoSIB1-BR-r13": 0,
                        "systemInfoUnchanged-BR-r15": False,
                        "partEARFCN-r17": ("n0", 0),
                    }
                }
            if cls_name == "PCCH_Message" and raw.startswith(b"PCCH"):
                return {"message": {"c1": ("paging", {"paging-RecordList": [{"ue": 1}]})}}
            if cls_name == "BCCH_DL_SCH_Message" and raw.startswith(b"SIB1"):
                return {
                    "message": (
                        "c1",
                        (
                            "systemInformationBlockType1",
                            {
                                "cellAccessRelatedInfo": {
                                    "cellIdentity": (5555, 28),
                                    "trackingAreaCode": (44, 16),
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

        frames = b"".join([
            _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_ext(10, 5110, 1, 2, b"SIB1_V14", ev=14)),
            _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_ext(11, 5110, 2, 7, b"PCCH_V19", ev=19)),
            _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_ext(12, 5110, 3, 54, b"MIB_NB_SHIFT", ev=19)),
            _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_ext(13, 5110, 4, 254, b"RES_254", ev=14)),
            _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_ext(14, 5110, 5, 0x99, b"UNKNOWN", ev=14)),
            _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_ext(15, 5110, 6, 8, b"DL_CCCH_V19", ev=19)),
        ])

        results = {}
        for mod in (lte_decode, ld_test):
            with tempfile.TemporaryDirectory() as td:
                ring_dir = os.path.join(td, "ring")
                os.makedirs(ring_dir, exist_ok=True)
                with open(os.path.join(ring_dir, "parity.dlf"), "wb") as fh:
                    fh.write(frames)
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
                with mock.patch.multiple(mod, **paths), \
                     mock.patch.object(mod, "_adec", side_effect=fake_adec) as spy_adec:
                    mod.decode_once()
                    bch_calls = [c for c in spy_adec.call_args_list if c.args[0] == "BCCH_BCH_Message"]

                with open(paths["LTE_STATE"]) as fh:
                    st = json.load(fh)
                with open(paths["CELLS_F"]) as fh:
                    cells = {c["pci"]: c["ch"] for c in json.load(fh)}
                conn = sqlite3.connect(paths["RFDB"])
                sib1_pcis = [r[0] for r in conn.execute("SELECT pci FROM sib1 ORDER BY pci").fetchall()]
                conn.close()
                results[mod.__name__] = {
                    "rrc_logs_total": st["rrc_logs_total"],
                    "mib_obs": st["mib_obs"],
                    "paging_win": st["paging_win"],
                    "cells": cells,
                    "sib1_pcis": sib1_pcis,
                    "bch_call_count": len(bch_calls),
                }

        expected = {
            "rrc_logs_total": 4,
            "mib_obs": 1,
            "paging_win": 1,
            "cells": {10: "BCCH_DL_SCH", 11: "PCCH", 12: "BCCH_BCH", 15: "DL_CCCH"},
            "sib1_pcis": [10],
            "bch_call_count": 1,
        }
        self.assertEqual(results["lte_decode"], expected)
        self.assertEqual(results["ld_test"], expected)


class TestCrossRingPartitioning(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="lte_cross_ring_")
        self.usb_ring = os.path.join(self.tmpdir, "usb_ring")
        self.local_ring = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.usb_ring, exist_ok=True)
        os.makedirs(self.local_ring, exist_ok=True)
        self.rfdb = os.path.join(self.tmpdir, "rf.db")
        self.rf_state = os.path.join(self.tmpdir, "rf_state.json")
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
            "RF_STATE_F": lte_decode.RF_STATE_F,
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

        lte_decode.RING = self.local_ring
        lte_decode.RINGS = [self.usb_ring, self.local_ring]
        lte_decode.RFDB = self.rfdb
        lte_decode.RF_STATE_F = self.rf_state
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

    @staticmethod
    def _epoch_to_qc(epoch_s):
        return int(round((epoch_s - lte_decode.QC_EPOCH) * 50.0)) << 20

    @staticmethod
    def _fake_adec(cls_name, data, maxoff=3):
        if cls_name == "BCCH_BCH_Message" and data.startswith(b"MIB_SCOUT"):
            return {
                "message": {
                    "dl-Bandwidth": "n100",
                    "phich-Config": {"phich-Resource": "oneSixth"},
                    "schedulingInfoSIB1-BR-r13": 0,
                    "systemInfoUnchanged-BR-r15": False,
                    "partEARFCN-r17": ("n0", 0),
                }
            }
        if cls_name == "PCCH_Message" and data.startswith(b"PCCH"):
            return {
                "message": (
                    "c1",
                    ("paging", {"pagingRecordList": [{"ue": 1}, {"ue": 2}, {"ue": 3}]}),
                )
            }
        if cls_name == "BCCH_DL_SCH_Message" and data.startswith(b"SIB1_"):
            cid = int(data.decode("ascii").split("_")[1])
            return {
                "message": (
                    "c1",
                    (
                        "systemInformationBlockType1",
                        {
                            "cellAccessRelatedInfo": {
                                "cellIdentity": (cid, 28),
                                "trackingAreaCode": (100, 16),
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

    def test_cross_ring_qc_offset_anchors_to_own_file_mtime(self):
        now = 1766000000.0
        local_mtime = now - 3600.0
        usb_mtime = now

        local_dlf = os.path.join(self.local_ring, "0001_local.dlf")
        with open(local_dlf, "wb") as fh:
            fh.write(_pack_dlf_record(
                lte_decode.LOG_PHY_SERING,
                _pack_phy_sering(-95),
                qc_time=self._epoch_to_qc(local_mtime + 0.4),
            ))
        os.utime(local_dlf, (local_mtime, local_mtime))

        usb_dlf = os.path.join(self.usb_ring, "0001_scout.dlf")
        with open(usb_dlf, "wb") as fh:
            fh.write(_pack_dlf_record(
                lte_decode.LOG_PHY_SERING,
                _pack_phy_sering(-78),
                qc_time=self._epoch_to_qc(usb_mtime - 1.2),
            ))
        os.utime(usb_dlf, (usb_mtime, usb_mtime))

        lte_decode._rspec = False
        res = lte_decode.decode_once()
        self.assertTrue(res["ok"])

        with open(self.state_f, "r", encoding="utf-8") as fh:
            st = json.load(fh)

        self.assertAlmostEqual(st["qc_offset"], 0.4, delta=1.0)
        self.assertEqual(st["qc_offset_source"], "local")
        self.assertAlmostEqual(st["qc_offset_ts"], local_mtime, delta=1e-3)
        self.assertIn("rings", st)
        self.assertAlmostEqual(st["rings"]["local"]["qc_offset"], 0.4, delta=1.0)
        self.assertAlmostEqual(st["rings"]["local"]["qc_offset_ts"], local_mtime, delta=1e-3)
        self.assertAlmostEqual(st["rings"]["usb"]["qc_offset"], -1.2, delta=1.0)
        self.assertAlmostEqual(st["rings"]["usb"]["qc_offset_ts"], usb_mtime, delta=1e-3)

        # A second fresh usb_ring capture must NOT skew top-level local qc_offset
        usb_dlf2 = os.path.join(self.usb_ring, "0002_scout.dlf")
        usb_mtime2 = now + 120.0
        with open(usb_dlf2, "wb") as fh:
            fh.write(_pack_dlf_record(
                lte_decode.LOG_PHY_SERING,
                _pack_phy_sering(-76),
                qc_time=self._epoch_to_qc(usb_mtime2 + 2.5),
            ))
        os.utime(usb_dlf2, (usb_mtime2, usb_mtime2))

        res2 = lte_decode.decode_once()
        self.assertTrue(res2["ok"])
        with open(self.state_f, "r", encoding="utf-8") as fh:
            st2 = json.load(fh)
        self.assertAlmostEqual(st2["qc_offset"], 0.4, delta=1.0)
        self.assertAlmostEqual(st2["qc_offset_ts"], local_mtime, delta=1e-3)
        self.assertAlmostEqual(st2["rings"]["usb"]["qc_offset"], 2.5, delta=1.0)

    def test_empty_local_ring_with_fresh_usb_ring_omits_top_level_qc_offset(self):
        from lab.chronometer.sources import read_modem_qc_offset

        now = 1766000000.0
        usb_dlf = os.path.join(self.usb_ring, "0001_scout.dlf")
        with open(usb_dlf, "wb") as fh:
            fh.write(_pack_dlf_record(
                lte_decode.LOG_PHY_SERING,
                _pack_phy_sering(-80),
                qc_time=self._epoch_to_qc(now + 0.5),
            ))
        os.utime(usb_dlf, (now, now))

        lte_decode._rspec = False
        res = lte_decode.decode_once()
        self.assertTrue(res["ok"])

        with open(self.state_f, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertNotIn("qc_offset", st)
        self.assertNotIn("qc_offset_ts", st)
        self.assertAlmostEqual(st["rings"]["usb"]["qc_offset"], 0.5, delta=1.0)
        self.assertIsNone(read_modem_qc_offset(self.state_f, now_ts=now, max_age_s=120.0))

    def test_idle_decode_rewrite_does_not_extend_expired_qc_offset(self):
        from lab.chronometer.sources import read_modem_qc_offset

        old_mtime = 1766000000.0
        local_dlf = os.path.join(self.local_ring, "0001_local.dlf")
        with open(local_dlf, "wb") as fh:
            fh.write(_pack_dlf_record(
                lte_decode.LOG_PHY_SERING,
                _pack_phy_sering(-90),
                qc_time=self._epoch_to_qc(old_mtime - 0.8),
            ))
        os.utime(local_dlf, (old_mtime, old_mtime))

        lte_decode._rspec = False
        self.assertTrue(lte_decode.decode_once()["ok"])

        # Fresh right after capture
        sample_fresh = read_modem_qc_offset(self.state_f, now_ts=old_mtime + 10.0, max_age_s=120.0)
        self.assertIsNotNone(sample_fresh)
        self.assertAlmostEqual(sample_fresh.offset_s, -0.8, delta=0.2)

        # Idle decode pass 300s later rewrites decode_state.json with a brand-new mtime
        later = old_mtime + 300.0
        self.assertTrue(lte_decode.decode_once()["ok"])
        os.utime(self.state_f, (later, later))

        # Must still be rejected as expired because qc_offset_ts stayed at old_mtime
        self.assertIsNone(read_modem_qc_offset(self.state_f, now_ts=later, max_age_s=120.0))

    def test_cross_ring_mib_paging_isolation_and_hud_merge(self):
        import deck_server

        # Local ring: cell (local, 101, 5230) and cell (local, 281, 66786) with SIB1 only
        local_dlf = os.path.join(self.local_ring, "0001_local.dlf")
        with open(local_dlf, "wb") as fh:
            fh.write(_pack_dlf_record(
                lte_decode.LOG_RRC_OTA,
                _pack_rrc_ota_ext(101, 5230, 1, lte_decode.CH_BCCH_DLSCH, b"SIB1_101", ev=8),
            ))
            fh.write(_pack_dlf_record(
                lte_decode.LOG_RRC_OTA,
                _pack_rrc_ota_ext(281, 66786, 2, lte_decode.CH_BCCH_DLSCH, b"SIB1_2810", ev=8),
            ))

        # USB ring: Scout B66 cell (usb, 281, 66786) with MIB, 0xB0C0 PCCH, 0xB0CB LOG_PCCH_V9, and SIB1
        usb_dlf = os.path.join(self.usb_ring, "0001_scout.dlf")
        with open(usb_dlf, "wb") as fh:
            fh.write(_pack_dlf_record(
                lte_decode.LOG_RRC_OTA,
                _pack_rrc_ota_ext(281, 66786, 10, lte_decode.CH_BCCH_BCH, b"MIB_SCOUT", ev=8),
            ))
            fh.write(_pack_dlf_record(
                lte_decode.LOG_RRC_OTA,
                _pack_rrc_ota_ext(281, 66786, 11, lte_decode.CH_PCCH, b"PCCH_SCOUT", ev=8),
            ))
            fh.write(_pack_dlf_record(
                lte_decode.LOG_PCCH_V9,
                b"PCCH_V9_SCOUT",
            ))
            fh.write(_pack_dlf_record(
                lte_decode.LOG_RRC_OTA,
                _pack_rrc_ota_ext(281, 66786, 12, lte_decode.CH_BCCH_DLSCH, b"SIB1_2811", ev=8),
            ))

        with mock.patch.object(lte_decode, "_adec", side_effect=self._fake_adec):
            res = lte_decode.decode_once()
        self.assertTrue(res["ok"])

        with open(self.cells_f, "r", encoding="utf-8") as fh:
            cells = json.load(fh)
        by_key = {(c["source"], c["pci"], c["earfcn"]): c for c in cells}
        self.assertEqual(
            set(by_key.keys()),
            {("local", 101, 5230), ("local", 281, 66786), ("usb", 281, 66786)},
        )

        # Scout cell has MIB and paging (1 from 0xB0C0 PCCH + 1 from usb 0xB0CB LOG_PCCH_V9)
        scout_cell = by_key[("usb", 281, 66786)]
        self.assertEqual(scout_cell["mib"]["dl_bw"], "n100")
        self.assertEqual(scout_cell["paging_win"], 2)
        self.assertEqual(scout_cell["paging_recs"], 6)
        self.assertEqual(scout_cell["cell_id"], 2811)

        # Local cells are completely untouched by Scout MIB and paging
        for local_key in (("local", 101, 5230), ("local", 281, 66786)):
            lc = by_key[local_key]
            self.assertNotIn("mib", lc)
            self.assertNotIn("paging_win", lc)
            self.assertNotIn("paging_recs", lc)

        # Verify summary files retain top-level keys and add by_source attribution
        with open(self.mib_f, "r", encoding="utf-8") as fh:
            mib_j = json.load(fh)
        self.assertEqual(mib_j["last"]["dl_bw"], "n100")
        self.assertIn("usb", mib_j["by_source"])
        self.assertNotIn("local", mib_j["by_source"])

        with open(self.page_f, "r", encoding="utf-8") as fh:
            page_j = json.load(fh)
        self.assertEqual(page_j["pages"], 2)
        self.assertEqual(page_j["recs"], 6)
        self.assertEqual(page_j["by_source"], {"usb": {"pages": 2, "recs": 6}})

        # Verify deck_server.s2_bundle() HUD merge keeps local (281, 66786) separate from usb (281, 66786)
        sent_dir = self.tmpdir
        with open(os.path.join(sent_dir, "deck_state.json"), "w", encoding="utf-8") as fh:
            json.dump({
                "lte_cells": [
                    {"source": "local", "pci": 101, "earfcn": 5230, "cell_id": 101},
                    {"pci": 281, "earfcn": 66786, "cell_id": 2810},  # implicit local cell
                ]
            }, fh)
        with mock.patch.object(deck_server, "SENT", sent_dir), \
             mock.patch.object(deck_server, "USB_RING", self.usb_ring), \
             mock.patch.object(deck_server, "s2_db", side_effect=OSError("no db")):
            bundle = deck_server.s2_bundle()
        hud_cells = bundle["state"]["lte_cells"]
        hud_by_key = {(c.get("source") or "local", c["pci"], c["earfcn"]): c for c in hud_cells}
        self.assertEqual(
            set(hud_by_key.keys()),
            {("local", 101, 5230), ("local", 281, 66786), ("usb", 281, 66786)},
        )
        self.assertNotIn("mib", hud_by_key[("local", 101, 5230)])
        self.assertNotIn("mib", hud_by_key[("local", 281, 66786)])
        self.assertNotIn("paging_win", hud_by_key[("local", 281, 66786)])
        self.assertEqual(hud_by_key[("local", 281, 66786)]["cell_id"], 2810)
        self.assertEqual(hud_by_key[("usb", 281, 66786)]["mib"]["dl_bw"], "n100")
        self.assertEqual(hud_by_key[("usb", 281, 66786)]["paging_win"], 2)

    def test_sim_state_preserved_and_remote_never_hardcodes_absent(self):
        # Seed lte_state.json as written by lte_watch.py with SIM READY
        with open(self.lte_state, "w", encoding="utf-8") as fh:
            json.dump({"sim": "READY", "status": "LIVE"}, fh)

        local_dlf = os.path.join(self.local_ring, "0001_local.dlf")
        with open(local_dlf, "wb") as fh:
            fh.write(_pack_dlf_record(
                lte_decode.LOG_RRC_OTA,
                _pack_rrc_ota_ext(101, 5230, 1, lte_decode.CH_BCCH_DLSCH, b"SIB1_101", ev=8),
            ))

        usb_dlf = os.path.join(self.usb_ring, "0001_scout.dlf")
        with open(usb_dlf, "wb") as fh:
            fh.write(_pack_dlf_record(
                lte_decode.LOG_RRC_OTA,
                _pack_rrc_ota_ext(281, 66786, 2, lte_decode.CH_BCCH_DLSCH, b"SIB1_281", ev=8),
            ))

        with mock.patch.object(lte_decode, "_adec", side_effect=self._fake_adec):
            res = lte_decode.decode_once()
        self.assertTrue(res["ok"])

        with open(self.lte_state, "r", encoding="utf-8") as fh:
            ls = json.load(fh)
        self.assertEqual(ls["sim"], "READY")
        self.assertEqual(ls["sim_by_source"], {"local": "READY", "usb": "UNKNOWN"})

        conn = sqlite3.connect(self.rfdb)
        try:
            rows = conn.execute("SELECT sim, data FROM cells").fetchall()
        finally:
            conn.close()
        sim_by_src = {}
        for sim_val, raw_data in rows:
            parsed = json.loads(raw_data)
            self.assertTrue(parsed)
            sim_by_src[parsed[0]["source"]] = sim_val
        self.assertEqual(sim_by_src, {"local": "READY", "usb": "UNKNOWN"})

        # Explicit remote source_meta.json overrides UNKNOWN for remote ring
        with open(os.path.join(self.usb_ring, "source_meta.json"), "w", encoding="utf-8") as fh:
            json.dump({"sim": "READY"}, fh)
        usb_dlf2 = os.path.join(self.usb_ring, "0002_scout.dlf")
        with open(usb_dlf2, "wb") as fh:
            fh.write(_pack_dlf_record(
                lte_decode.LOG_RRC_OTA,
                _pack_rrc_ota_ext(282, 66786, 3, lte_decode.CH_BCCH_DLSCH, b"SIB1_282", ev=8),
            ))
        with mock.patch.object(lte_decode, "_adec", side_effect=self._fake_adec):
            res2 = lte_decode.decode_once()
        self.assertTrue(res2["ok"])
        with open(self.lte_state, "r", encoding="utf-8") as fh:
            ls2 = json.load(fh)
        self.assertEqual(ls2["sim_by_source"]["usb"], "READY")


if __name__ == "__main__":
    unittest.main()
