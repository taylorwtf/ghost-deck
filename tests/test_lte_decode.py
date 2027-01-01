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
        self.rf_state = os.path.join(self.tmpdir, "rf_state.json")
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
            "RF_STATE": lte_decode.RF_STATE,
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
        lte_decode.RF_STATE = self.rf_state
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
                payload = _pack_rrc_ota_ext(pci, earfcn, i, 2, msg)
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
                payload = _pack_rrc_ota_ext(10 + i, 5110, i, 2, f"SIB1:{i}".encode())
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
                expected_ts = lte_decode.QC_EPOCH - lte_decode.GPS_UTC_LEAP_SECONDS + (q >> 16) * 1.25e-3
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
                expected_ts = lte_decode.QC_EPOCH - lte_decode.GPS_UTC_LEAP_SECONDS + (q >> 16) * 1.25e-3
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
                _pack_rrc_ota_ext(10, 5110, 1, 2, b"SIB1:1"),
            )
            + _pack_dlf_record(
                lte_decode.LOG_RRC_OTA,
                _pack_rrc_ota_ext(11, 5110, 2, 2, b"SIB1:2"),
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
            _pack_rrc_ota_ext(101, 2100, 1, 1, b"MIB_PKT", ev=2),
            _pack_rrc_ota_ext(102, 2100, 2, 4, b"PCCH_PKT", ev=2),
            _pack_rrc_ota_ext(103, 2100, 3, 2, b"SIB1_PKT", ev=2),
            _pack_rrc_ota_ext(104, 2100, 4, 5, b"CCCH_PKT", ev=2),
            _pack_rrc_ota_ext(105, 2100, 5, 6, b"DCCH_PKT", ev=2),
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

    def _write_rf_state(self, raw_text):
        with open(self.rf_state, "w", encoding="utf-8") as fh:
            fh.write(raw_text)
        os.chmod(self.rf_state, 0o600)

    def _write_sib1_dlf(self, name="sim_cell.dlf", pci=401):
        dlf_path = os.path.join(self.ring_dir, name)
        payload = _pack_rrc_ota_ext(pci, 2100, 1, 2, b"SIB1_PKT", ev=2)
        with open(dlf_path, "wb") as fh:
            fh.write(_pack_dlf_record(lte_decode.LOG_RRC_OTA, payload))
        lte_decode._rspec = self._make_channel_spec()

    def test_sim_state_ready_propagates_to_rfdb_and_standalone_lte_state(self):
        self._write_rf_state(json.dumps({"sim": "READY", "cells": []}))
        self._write_sib1_dlf("sim_ready.dlf", pci=401)

        res = lte_decode.decode_once()
        self.assertTrue(res["ok"])
        self.assertEqual(res["cells"], 1)

        conn = sqlite3.connect(self.rfdb)
        rows = conn.execute("SELECT sim, data FROM cells").fetchall()
        conn.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "READY")
        self.assertEqual(json.loads(rows[0][1])[0]["pci"], 401)

        with open(self.lte_state, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["state"], "DIAG_SIB_LIVE")
        self.assertEqual(state["sim"], "READY")

    def test_sim_state_preserves_existing_lte_state_sim_during_merge(self):
        # Simulate lte_watch.py having already written live SIM state to lte_state.json
        with open(self.lte_state, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "sim": "READY",
                    "status": "CAPTURE_ARMED",
                    "diag_open": True,
                },
                fh,
            )
        # Even if sidecar is absent on this pass, decode_once() must not clobber lte_state.json["sim"]
        self._write_sib1_dlf("sim_preserve.dlf", pci=402)

        res = lte_decode.decode_once()
        self.assertTrue(res["ok"])

        with open(self.lte_state, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["state"], "DIAG_SIB_LIVE")
        self.assertEqual(state["sim"], "READY")
        self.assertEqual(state["status"], "CAPTURE_ARMED")
        self.assertTrue(state["diag_open"])

        # Subsequent idle pass (no new packets) also preserves existing sim
        res2 = lte_decode.decode_once()
        self.assertTrue(res2["ok"])
        with open(self.lte_state, "r", encoding="utf-8") as fh:
            state2 = json.load(fh)
        self.assertEqual(state2["sim"], "READY")

    def test_sim_state_missing_and_invalid_sidecar_fall_back_to_absent(self):
        # 1. Missing sidecar
        self._write_sib1_dlf("sim_missing.dlf", pci=403)
        res = lte_decode.decode_once()
        self.assertTrue(res["ok"])

        conn = sqlite3.connect(self.rfdb)
        sims = [r[0] for r in conn.execute("SELECT sim FROM cells ORDER BY rowid").fetchall()]
        conn.close()
        self.assertEqual(sims, ["ABSENT"])
        with open(self.lte_state, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["sim"], "ABSENT")

        # 2. Invalid JSON in sidecar
        os.remove(self.lte_state)
        self._write_rf_state("{not valid json")
        self._write_sib1_dlf("sim_bad_json.dlf", pci=404)
        res2 = lte_decode.decode_once()
        self.assertTrue(res2["ok"])

        # 3. Unlisted SIM state token in sidecar
        os.remove(self.lte_state)
        self._write_rf_state(json.dumps({"sim": "INVALID_TOKEN"}))
        self._write_sib1_dlf("sim_unlisted.dlf", pci=405)
        res3 = lte_decode.decode_once()
        self.assertTrue(res3["ok"])

        conn = sqlite3.connect(self.rfdb)
        sims = [r[0] for r in conn.execute("SELECT sim FROM cells ORDER BY rowid").fetchall()]
        conn.close()
        self.assertEqual(sims, ["ABSENT", "ABSENT", "ABSENT"])
        with open(self.lte_state, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["sim"], "ABSENT")

    def test_multi_ring_phy_and_mib_buffers_partitioned_by_node_under_high_volume(self):
        usb_ring = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(usb_ring, exist_ok=True)
        lte_decode.RINGS = [usb_ring, self.ring_dir]
        lte_decode.RING = self.ring_dir

        # Build usb_ring (i9-com3) DLF with 12 PHY samples and 8 MIB records
        usb_base_q = 1000 << 20
        usb_buf = bytearray()
        for i in range(12):
            usb_buf.extend(
                _pack_dlf_record(
                    lte_decode.LOG_PHY_SERING,
                    _pack_phy_sering(-75 - (i % 5)),
                    qc_time=usb_base_q + (i << 16),
                )
            )
        for i in range(8):
            payload = _pack_rrc_ota_ext(
                400 + i, 2100, i, 1, f"MIB:usb:{i}".encode("ascii"), ev=2
            )
            usb_buf.extend(
                _pack_dlf_record(lte_decode.LOG_RRC_OTA, payload, qc_time=usb_base_q + ((20 + i) << 16))
            )
        with open(os.path.join(usb_ring, "0001.dlf"), "wb") as fh:
            fh.write(usb_buf)

        # Build local ring (tb-x704v) DLF exceeding 6000 PHY samples (6500) and 40 MIB records (55)
        loc_base_q = 2000 << 20
        loc_buf = bytearray()
        for i in range(6500):
            loc_buf.extend(
                _pack_dlf_record(
                    lte_decode.LOG_PHY_SERING,
                    _pack_phy_sering(-110 + (i % 20)),
                    qc_time=loc_base_q + (i << 16),
                )
            )
        for i in range(55):
            payload = _pack_rrc_ota_ext(
                500 + i, 5110, i, 1, f"MIB:loc:{i}".encode("ascii"), ev=2
            )
            loc_buf.extend(
                _pack_dlf_record(lte_decode.LOG_RRC_OTA, payload, qc_time=loc_base_q + ((7000 + i) << 16))
            )
        with open(os.path.join(self.ring_dir, "0001.dlf"), "wb") as fh:
            fh.write(loc_buf)

        def dec_bch(obj, raw):
            if raw.startswith(b"MIB:"):
                tag = raw.decode("ascii")
                obj._val = {
                    "message": {
                        "dl-Bandwidth": "n50" if ":usb:" in tag else "n100",
                        "phich-Config": {"phich-Resource": "one"},
                        "schedulingInfoSIB1-BR-r13": 0,
                        "systemInfoUnchanged-BR-r15": False,
                        "partEARFCN-r17": ("n0", tag),
                    }
                }
            else:
                raise ValueError("not mib")

        lte_decode._rspec = _FakeRRCSpec({
            "BCCH_BCH_Message": _FakeASN1Obj("BCCH_BCH_Message", dec_bch),
        })

        with mock.patch.dict(os.environ, {"DECK_NODE_ID": "tb-x704v"}):
            res = lte_decode.decode_once()

        self.assertTrue(res["ok"])
        self.assertEqual(res["mibs"], 8 + 55)

        conn = sqlite3.connect(self.rfdb)
        try:
            phy_by_node = dict(
                conn.execute("SELECT node_id, COUNT(*) FROM phy GROUP BY node_id").fetchall()
            )
            mib_by_node = dict(
                conn.execute("SELECT node_id, COUNT(*) FROM mib GROUP BY node_id").fetchall()
            )
            usb_phy_rssis = [
                r[0]
                for r in conn.execute(
                    "SELECT rssi FROM phy WHERE node_id='i9-com3' ORDER BY ts"
                ).fetchall()
            ]
            usb_mib_tags = [
                json.loads(r[0])["part_earfcn"]
                for r in conn.execute(
                    "SELECT json FROM mib WHERE node_id='i9-com3' ORDER BY ts"
                ).fetchall()
            ]
        finally:
            conn.close()

        # i9-com3 rows must NOT be evicted/dropped by high-volume tb-x704v ring
        self.assertEqual(phy_by_node.get("i9-com3"), 12)
        self.assertEqual(phy_by_node.get("tb-x704v"), 240)
        self.assertEqual(usb_phy_rssis, [-75 - (i % 5) for i in range(12)])

        self.assertEqual(mib_by_node.get("i9-com3"), 8)
        self.assertEqual(mib_by_node.get("tb-x704v"), 40)
        self.assertEqual(usb_mib_tags, [f"MIB:usb:{i}" for i in range(8)])

        # Sidecar JSON files remain valid and compatible
        with open(self.phy_f) as fh:
            phy_json = json.load(fh)
        self.assertEqual(phy_json["n"], 6000)
        self.assertEqual(len(phy_json["vals"]), 180)
        self.assertEqual(phy_json["last_rssi"], -110 + (6499 % 20))

        with open(self.mib_f) as fh:
            mib_json = json.load(fh)
        self.assertEqual(mib_json["last"]["part_earfcn"], "MIB:loc:54")
        self.assertEqual(len(mib_json["fps"]), 20)

        with open(self.lte_state) as fh:
            lte_st = json.load(fh)
        self.assertEqual(lte_st["mib_obs"], 63)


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
            expected = lte_decode.QC_EPOCH - lte_decode.GPS_UTC_LEAP_SECONDS + (q >> 16) * 1.25e-3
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

        # ld_test shares the exact same monotonic UTC qc_ts implementation
        self.assertAlmostEqual(
            ld_test.qc_ts(base_q + (15 << 16)),
            lte_decode.QC_EPOCH - lte_decode.GPS_UTC_LEAP_SECONDS + ((base_q + (15 << 16)) >> 16) * 1.25e-3,
            delta=1e-6,
        )

    def test_qc_ts_converts_gps_to_utc_and_supports_env_leap_override(self):
        from datetime import datetime, timezone

        # Known UTC instant: 2026-12-18T12:35:00Z -> GPS time is +18s ahead
        known_utc = datetime(2026, 12, 18, 12, 35, 0, tzinfo=timezone.utc).timestamp()
        gps_time = known_utc + lte_decode.GPS_UTC_LEAP_SECONDS
        q = int(round((gps_time - lte_decode.QC_EPOCH) * 50.0)) << 20

        self.assertEqual(lte_decode.GPS_UTC_LEAP_SECONDS, 18)
        self.assertAlmostEqual(lte_decode.qc_ts(q), known_utc, delta=1e-3)
        self.assertAlmostEqual(ld_test.qc_ts(q), known_utc, delta=1e-3)

        # Optional offline env override for future leap seconds
        with mock.patch.dict(os.environ, {lte_decode.ENV_GPS_UTC_LEAP_SECONDS: "19"}):
            self.assertEqual(lte_decode.get_gps_utc_leap_seconds(), 19)
            self.assertAlmostEqual(lte_decode.qc_ts(q), known_utc - 1.0, delta=1e-3)

        # Invalid env override safely falls back to GPS_UTC_LEAP_SECONDS
        with mock.patch.dict(os.environ, {lte_decode.ENV_GPS_UTC_LEAP_SECONDS: "not-a-number"}):
            self.assertEqual(lte_decode.get_gps_utc_leap_seconds(), 18)
            self.assertAlmostEqual(lte_decode.qc_ts(q), known_utc, delta=1e-3)

    def test_decode_once_writes_utc_qc_offset_and_timescale_metadata(self):
        from datetime import datetime, timezone
        from deck.lab.chronometer import MODEM_QC_STRATUM, STATE_LIVE_MODEM_QC
        from deck.lab.chronometer.sources import read_modem_qc_offset

        known_utc = datetime(2026, 12, 18, 12, 35, 0, tzinfo=timezone.utc).timestamp()
        # Qualcomm Diag timestamp is in GPS time (+18s ahead of UTC)
        gps_time = known_utc + lte_decode.GPS_UTC_LEAP_SECONDS
        q = int(round((gps_time - lte_decode.QC_EPOCH) * 50.0)) << 20

        with tempfile.TemporaryDirectory() as td:
            ring_dir = os.path.join(td, "ring")
            os.makedirs(ring_dir, exist_ok=True)
            dlf_path = os.path.join(ring_dir, "0001.dlf")
            with open(dlf_path, "wb") as fh:
                fh.write(_pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-88), qc_time=q))
            os.utime(dlf_path, (known_utc, known_utc))

            state_f = os.path.join(td, "decode_state.json")
            with mock.patch.object(lte_decode, "RING", ring_dir), \
                 mock.patch.object(lte_decode, "RINGS", [ring_dir]), \
                 mock.patch.object(lte_decode, "STATE_F", state_f), \
                 mock.patch.object(lte_decode, "RFDB", os.path.join(td, "rf.db")), \
                 mock.patch.object(lte_decode, "LTE_STATE", os.path.join(td, "lte_state.json")), \
                 mock.patch.object(lte_decode, "CELLS_F", os.path.join(td, "decoded_cells.json")), \
                 mock.patch.object(lte_decode, "MIB_F", os.path.join(td, "mib_obs.json")), \
                 mock.patch.object(lte_decode, "PAGE_F", os.path.join(td, "paging_obs.json")), \
                 mock.patch.object(lte_decode, "PHY_F", os.path.join(td, "phy_rssi.json")):
                lte_decode._rspec = False
                res = lte_decode.decode_once()
                self.assertTrue(res["ok"])

            with open(state_f, "r", encoding="utf-8") as fh:
                st = json.load(fh)
            self.assertAlmostEqual(st["qc_offset"], 0.0, delta=0.1)
            self.assertEqual(st["qc_timescale"], "utc")
            self.assertEqual(st["qc_leap_seconds"], 18)

            os.utime(state_f, (known_utc, known_utc))
            sample = read_modem_qc_offset(state_f, now_ts=known_utc + 5.0, max_age_s=120.0)
            self.assertIsNotNone(sample)
            assert sample is not None
            self.assertEqual(sample.state, STATE_LIVE_MODEM_QC)
            self.assertEqual(sample.stratum, MODEM_QC_STRATUM)
            self.assertAlmostEqual(sample.offset_s, 0.0, delta=0.1)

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
        # In-bounds packets (vendored dlf_read uses raw GPS epoch without leap subtraction)
        self.assertAlmostEqual(dispatched_ts[1], lte_decode.qc_ts(q_at_min, leap_seconds=0), delta=1e-6)
        self.assertEqual(dispatched_ts[1], ts_min)
        self.assertAlmostEqual(dispatched_ts[2], lte_decode.qc_ts(q_mid, leap_seconds=0), delta=1e-6)
        self.assertAlmostEqual(dispatched_ts[3], lte_decode.qc_ts(q_at_max, leap_seconds=0), delta=1e-6)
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
            expected_last = lte_decode.QC_EPOCH - lte_decode.GPS_UTC_LEAP_SECONDS + (qs[-1] >> 16) * 1.25e-3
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
            # Legacy v9 IDs (9..15) must not bleed into v0
            for bled_id in range(9, 16):
                self.assertIsNone(lte_decode.resolve_lte_channel(ev, bled_id))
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
            for bled_id in range(10, 16):
                self.assertIsNone(lte_decode.resolve_lte_channel(ev, bled_id))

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
            for bled_id in range(12, 16):
                self.assertIsNone(lte_decode.resolve_lte_channel(ev, bled_id))

        # NB-IoT (45..52) and shifted NB-IoT range (53..61 -> subtract 9)
        for ev in (0, 9, 14, 19, 26):
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 45), "BCCH_BCH_NB")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 46), "BCCH_DL_SCH_NB")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 47), "PCCH_NB")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 48), "DL_CCCH_NB")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 49), "DL_DCCH_NB")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 50), "UL_CCCH_NB")
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 51))
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 52), "UL_DCCH_NB")
            # Shifted NB-IoT 53..61 (-9 => 44..52)
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 53))
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 54), "BCCH_BCH_NB")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 55), "BCCH_DL_SCH_NB")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 56), "PCCH_NB")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 57), "DL_CCCH_NB")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 58), "DL_DCCH_NB")
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 59), "UL_CCCH_NB")
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 60))
            self.assertEqual(lte_decode.resolve_lte_channel(ev, 61), "UL_DCCH_NB")
            self.assertIsNone(lte_decode.resolve_lte_channel(ev, 62))

    def test_non_v9_bled_pdu_ids_return_none_and_skip_asn1_decoders(self):
        bled_cases = [
            (2, range(9, 16)),
            (14, range(10, 16)),
            (19, range(12, 16)),
            (26, range(12, 16)),
        ]
        adec_mock = mock.Mock(side_effect=AssertionError("adec_fn should not be called"))
        dl_sch_mock = mock.Mock(side_effect=AssertionError("dl_sch_fn should not be called"))

        for ev, pdu_ids in bled_cases:
            for pdu_id in pdu_ids:
                with self.subTest(ev=ev, pdu_id=pdu_id):
                    self.assertIsNone(lte_decode.resolve_lte_channel(ev, pdu_id))
                    body = _pack_rrc_ota_ext(412, 1850, 99, pdu_id, b"\xaa\xbb\xcc", ev=ev)
                    res = lte_decode.dispatch_rrc_ota(
                        body,
                        qc_ts_raw=1000,
                        now=1700000000.0,
                        adec_fn=adec_mock,
                        dl_sch_fn=dl_sch_mock,
                    )
                    self.assertIsNone(res)

        adec_mock.assert_not_called()
        dl_sch_mock.assert_not_called()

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
        self.assertIs(ld_test._rrc_spec, lte_decode._rrc_spec)
        self.assertIs(ld_test._adec, lte_decode._adec)
        self.assertIs(ld_test.dl_sch_facts, lte_decode.dl_sch_facts)
        self.assertIs(ld_test.dl_sch_nb_facts, lte_decode.dl_sch_nb_facts)
        self.assertIs(ld_test.mib_nb_facts, lte_decode.mib_nb_facts)
        self.assertIs(ld_test.page_nb_count, lte_decode.page_nb_count)
        self.assertIs(ld_test.sib1_nb_facts, lte_decode.sib1_nb_facts)

        def fake_adec(cls_name, raw, maxoff=1):
            if cls_name == "BCCH_BCH_Message_NB":
                return {
                    "message": {
                        "schedulingInfoSIB1-r13": 4,
                        "systemInfoValueTag-r13": 7,
                        "ab-Enabled-r13": False,
                        "operationModeInfo-r13": ("standalone-r13", {}),
                    }
                }
            if cls_name == "PCCH_Message" and raw.startswith(b"PCCH"):
                return {"message": ("c1", ("paging", {"pagingRecordList": [{"ue": 1}]}))}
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
                    bch_eutra_calls = [c for c in spy_adec.call_args_list if c.args[0] == "BCCH_BCH_Message"]
                    bch_nb_calls = [c for c in spy_adec.call_args_list if c.args[0] == "BCCH_BCH_Message_NB"]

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
                    "bch_eutra_call_count": len(bch_eutra_calls),
                    "bch_nb_call_count": len(bch_nb_calls),
                }

        expected = {
            "rrc_logs_total": 4,
            "mib_obs": 1,
            "paging_win": 1,
            "cells": {10: "BCCH_DL_SCH", 11: "PCCH", 12: "BCCH_BCH_NB", 15: "DL_CCCH"},
            "sib1_pcis": [10],
            "bch_eutra_call_count": 0,
            "bch_nb_call_count": 1,
        }
        self.assertEqual(results["lte_decode"], expected)
        self.assertEqual(results["ld_test"], expected)


class TestNbIotAndStrictUperDecoding(unittest.TestCase):
    def setUp(self):
        self._orig_rspec = lte_decode._rspec
        self._orig_nbiot_rspec = lte_decode._nbiot_rspec
        self._orig_cache = dict(lte_decode._rrc_cache)
        lte_decode._rrc_cache.clear()

    def tearDown(self):
        lte_decode._rspec = self._orig_rspec
        lte_decode._nbiot_rspec = self._orig_nbiot_rspec
        lte_decode._rrc_cache.clear()
        lte_decode._rrc_cache.update(self._orig_cache)

    def test_rrc_spec_loads_eutra_and_nbiot_definitions_separately(self):
        import types
        fake_pkg = types.ModuleType("pycrate_asn1dir")
        fake_rrclte = types.ModuleType("pycrate_asn1dir.RRCLTE")
        eutra_sentinel = object()
        nbiot_sentinel = object()
        fake_rrclte.EUTRA_RRC_Definitions = mock.Mock(return_value=eutra_sentinel)
        fake_rrclte.NBIOT_RRC_Definitions = mock.Mock(return_value=nbiot_sentinel)
        fake_pkg.RRCLTE = fake_rrclte

        lte_decode._rspec = None
        lte_decode._nbiot_rspec = None
        with mock.patch.dict(sys.modules, {
            "pycrate_asn1dir": fake_pkg,
            "pycrate_asn1dir.RRCLTE": fake_rrclte,
        }):
            self.assertIs(lte_decode._rrc_spec(nbiot=False), eutra_sentinel)
            self.assertIs(lte_decode._rrc_spec(nbiot=True), nbiot_sentinel)
            fake_rrclte.EUTRA_RRC_Definitions.assert_called_once()
            fake_rrclte.NBIOT_RRC_Definitions.assert_called_once()

    def test_nbiot_channels_decode_with_nbiot_grammar_only_and_never_fabricate_eutra_fields(self):
        def forbid_eutra(obj, raw):
            raise AssertionError(f"E-UTRA grammar {obj.name} must not be invoked for NB-IoT")

        def dec_mib_nb(obj, raw):
            if raw == b"NB_MIB":
                obj._val = {
                    "message": {
                        "systemFrameNumber-MSB-r13": (5, 4),
                        "hyperSFN-LSB-r13": (1, 2),
                        "schedulingInfoSIB1-r13": 6,
                        "systemInfoValueTag-r13": 19,
                        "ab-Enabled-r13": True,
                        "operationModeInfo-r13": ("inband-SamePCI-r13", {"eutra-CRS-SequenceInfo-r13": 12}),
                        "partEARFCN-r17": ("earfcn-LSB", (2, 2)),
                    }
                }
            else:
                raise ValueError("bad NB MIB")

        def dec_dlsch_nb(obj, raw):
            if raw == b"NB_SIB1":
                obj._val = {
                    "message": (
                        "c1",
                        (
                            "systemInformationBlockType1-r13",
                            {
                                "hyperSFN-MSB-r13": (0x12, 8),
                                "cellAccessRelatedInfo-r13": {
                                    "plmn-IdentityList-r13": [
                                        {
                                            "plmn-Identity-r13": {"mcc": [3, 1, 0], "mnc": [4, 1, 0]},
                                            "cellReservedForOperatorUse-r13": "notReserved",
                                        }
                                    ],
                                    "trackingAreaCode-r13": (0x04D2, 16),
                                    "cellIdentity-r13": (0x0ABCDEF, 28),
                                },
                            },
                        ),
                    )
                }
            elif raw == b"NB_SI":
                obj._val = {
                    "message": (
                        "c1",
                        (
                            "systemInformation-r13",
                            {
                                "criticalExtensions": (
                                    "systemInformation-r13",
                                    {
                                        "sib-TypeAndInfo-r13": [
                                            ("sib3-r13", {}),
                                            ("sib2-r13", {}),
                                        ]
                                    },
                                )
                            },
                        ),
                    )
                }
            else:
                raise ValueError("bad NB DL-SCH")

        def dec_pcch_nb(obj, raw):
            if raw == b"NB_PCCH":
                obj._val = {
                    "message": (
                        "c1",
                        (
                            "paging-r13",
                            {
                                "pagingRecordList-r13": [
                                    {"ue-Identity-r13": ("s-TMSI", {"mmec": (1, 8), "m-TMSI": (2, 32)})},
                                    {"ue-Identity-r13": ("s-TMSI", {"mmec": (3, 8), "m-TMSI": (4, 32)})},
                                ]
                            },
                        ),
                    )
                }
            else:
                raise ValueError("bad NB PCCH")

        lte_decode._rspec = _FakeRRCSpec({
            "BCCH_BCH_Message": _FakeASN1Obj("BCCH_BCH_Message", forbid_eutra),
            "BCCH_DL_SCH_Message": _FakeASN1Obj("BCCH_DL_SCH_Message", forbid_eutra),
            "PCCH_Message": _FakeASN1Obj("PCCH_Message", forbid_eutra),
        })
        lte_decode._nbiot_rspec = _FakeRRCSpec({
            "BCCH_BCH_Message_NB": _FakeASN1Obj("BCCH_BCH_Message_NB", dec_mib_nb),
            "BCCH_DL_SCH_Message_NB": _FakeASN1Obj("BCCH_DL_SCH_Message_NB", dec_dlsch_nb),
            "PCCH_Message_NB": _FakeASN1Obj("PCCH_Message_NB", dec_pcch_nb),
        })

        # Direct NB-IoT IDs (45, 46, 47) and shifted IDs (54, 55, 56)
        for mib_ch, dlsch_ch, pcch_ch in ((45, 46, 47), (54, 55, 56)):
            mib_res = lte_decode.dispatch_rrc_ota(
                _pack_rrc_ota_ext(201, 5110, 1, mib_ch, b"NB_MIB", ev=19),
                0x1000000000,
                now=1700000000.0,
            )
            self.assertEqual(mib_res["ch"], "BCCH_BCH_NB")
            self.assertEqual(mib_res["rat"], "NB-IoT")
            self.assertEqual(mib_res["rec"]["rat"], "NB-IoT")
            self.assertIsNotNone(mib_res["mib"])
            mfp = mib_res["mib"][1]
            self.assertEqual(
                mfp,
                {
                    "rat": "NB-IoT",
                    "sched_sib1": 6,
                    "si_value_tag": 19,
                    "op_mode": "inband-SamePCI-r13",
                    "ab_enabled": True,
                    "part_earfcn": "2",
                },
            )
            self.assertNotIn("dl_bw", mfp)
            self.assertNotIn("phich", mfp)

            sib1_res = lte_decode.dispatch_rrc_ota(
                _pack_rrc_ota_ext(202, 5110, 2, dlsch_ch, b"NB_SIB1", ev=19),
                0x1000000000,
                now=1700000000.0,
            )
            self.assertEqual(sib1_res["ch"], "BCCH_DL_SCH_NB")
            self.assertEqual(sib1_res["rat"], "NB-IoT")
            self.assertEqual(sib1_res["rec"]["rat"], "NB-IoT")
            self.assertEqual(sib1_res["rec"]["cell_id"], 0x0ABCDEF)
            self.assertEqual(sib1_res["rec"]["tac"], 0x04D2)
            self.assertEqual(sib1_res["rec"]["mcc"], [3, 1, 0])
            self.assertEqual(sib1_res["rec"]["mnc"], [4, 1, 0])
            self.assertIsNotNone(sib1_res["sib1_row"])
            self.assertEqual(json.loads(sib1_res["sib1_row"][3])["rat"], "NB-IoT")

            si_res = lte_decode.dispatch_rrc_ota(
                _pack_rrc_ota_ext(203, 5110, 3, dlsch_ch, b"NB_SI", ev=19),
                0x1000000000,
                now=1700000000.0,
            )
            self.assertEqual(si_res["rec"]["si_types"], ["sib2-r13", "sib3-r13"])
            self.assertEqual(si_res["rec"]["rat"], "NB-IoT")

            pcch_res = lte_decode.dispatch_rrc_ota(
                _pack_rrc_ota_ext(204, 5110, 4, pcch_ch, b"NB_PCCH", ev=19),
                0x1000000000,
                now=1700000000.0,
            )
            self.assertEqual(pcch_res["ch"], "PCCH_NB")
            self.assertEqual(pcch_res["rat"], "NB-IoT")
            self.assertEqual(pcch_res["pages"], 1)
            self.assertEqual(pcch_res["page_recs"], 2)

    def test_strict_offset_zero_rejects_shifted_eutra_and_nbiot_payloads(self):
        def only_exact(tag, val):
            def _dec(obj, raw):
                if raw == tag:
                    obj._val = val
                else:
                    raise ValueError("offset mismatch")
            return _dec

        eutra_mib = {"message": {"dl-Bandwidth": "n50", "phich-Config": {"phich-Resource": "one"}}}
        eutra_pcch = {"message": ("c1", ("paging", {"pagingRecordList": [{"ue": 1}]}))}
        eutra_sib1 = {
            "message": (
                "c1",
                (
                    "systemInformationBlockType1",
                    {"cellAccessRelatedInfo": {"cellIdentity": (111, 28), "trackingAreaCode": (22, 16)}},
                ),
            )
        }
        nb_mib = {"message": {"schedulingInfoSIB1-r13": 1, "systemInfoValueTag-r13": 2, "ab-Enabled-r13": False, "operationModeInfo-r13": ("standalone-r13", {})}}
        nb_pcch = {"message": ("c1", ("paging-r13", {"pagingRecordList-r13": [{"ue": 1}]}))}
        nb_sib1 = {
            "message": (
                "c1",
                (
                    "systemInformationBlockType1-r13",
                    {"cellAccessRelatedInfo-r13": {"cellIdentity-r13": (333, 28), "trackingAreaCode-r13": (44, 16)}},
                ),
            )
        }

        lte_decode._rspec = _FakeRRCSpec({
            "BCCH_BCH_Message": _FakeASN1Obj("BCCH_BCH_Message", only_exact(b"GOOD_MIB", eutra_mib)),
            "PCCH_Message": _FakeASN1Obj("PCCH_Message", only_exact(b"GOOD_PCCH", eutra_pcch)),
            "BCCH_DL_SCH_Message": _FakeASN1Obj("BCCH_DL_SCH_Message", only_exact(b"GOOD_SIB1", eutra_sib1)),
        })
        lte_decode._nbiot_rspec = _FakeRRCSpec({
            "BCCH_BCH_Message_NB": _FakeASN1Obj("BCCH_BCH_Message_NB", only_exact(b"GOOD_NB_MIB", nb_mib)),
            "PCCH_Message_NB": _FakeASN1Obj("PCCH_Message_NB", only_exact(b"GOOD_NB_PCCH", nb_pcch)),
            "BCCH_DL_SCH_Message_NB": _FakeASN1Obj("BCCH_DL_SCH_Message_NB", only_exact(b"GOOD_NB_SIB1", nb_sib1)),
        })

        # Shifted by 1 leading corrupt byte: must fail at offset 0 and never retry offset 1
        self.assertIsNone(lte_decode._adec("BCCH_BCH_Message", b"\xffGOOD_MIB"))
        self.assertIsNone(lte_decode.dl_sch_facts(b"\xffGOOD_SIB1"))
        self.assertIsNone(lte_decode.dl_sch_nb_facts(b"\xffGOOD_NB_SIB1"))

        cases = [
            (1, b"\xffGOOD_MIB", "mib", None),
            (4, b"\xffGOOD_PCCH", "pages", 0),
            (2, b"\xffGOOD_SIB1", "sib1_row", None),
            (45, b"\xffGOOD_NB_MIB", "mib", None),
            (47, b"\xffGOOD_NB_PCCH", "pages", 0),
            (46, b"\xffGOOD_NB_SIB1", "sib1_row", None),
        ]
        for chtype, raw, field, expected in cases:
            res = lte_decode.dispatch_rrc_ota(
                _pack_rrc_ota_ext(300, 1850, 1, chtype, raw, ev=2),
                0x1000000000,
                now=1700000000.0,
            )
            self.assertEqual(res[field], expected, f"chtype={chtype}")

        # Verify each cached decoder was only attempted once per call (no offset-1 retries)
        self.assertEqual(lte_decode._rrc_cache["BCCH_BCH_Message"].from_uper_calls, 2)
        self.assertEqual(lte_decode._rrc_cache["PCCH_Message"].from_uper_calls, 1)
        self.assertEqual(lte_decode._rrc_cache["BCCH_DL_SCH_Message"].from_uper_calls, 2)
        self.assertEqual(lte_decode._rrc_cache[("nb", "BCCH_BCH_Message_NB")].from_uper_calls, 1)
        self.assertEqual(lte_decode._rrc_cache[("nb", "PCCH_Message_NB")].from_uper_calls, 1)
        self.assertEqual(lte_decode._rrc_cache[("nb", "BCCH_DL_SCH_Message_NB")].from_uper_calls, 2)

    def test_one_byte_and_two_byte_eutra_pcch_frames_decode_with_pages_1(self):
        def dec_short_pcch(obj, raw):
            if raw == b"\x00":
                obj._val = {"message": ("c1", ("paging", {"systemInfoModification": "true"}))}
            elif raw == b"\x00\x01":
                obj._val = {"message": ("c1", ("paging", {"pagingRecordList": [{"ue": 1}]}))}
            else:
                raise ValueError("unexpected payload")

        lte_decode._rspec = _FakeRRCSpec({
            "PCCH_Message": _FakeASN1Obj("PCCH_Message", dec_short_pcch),
        })

        # Empty buffer must return None without invoking from_uper
        self.assertIsNone(lte_decode._adec("PCCH_Message", b""))
        self.assertEqual(lte_decode._rrc_cache["PCCH_Message"].from_uper_calls, 0)

        # 1-byte E-UTRA PCCH frame
        pkt1 = _pack_rrc_ota_ext(401, 1850, 10, 5, b"\x00", ev=14)
        self.assertEqual(lte_decode.parse_ext(pkt1)[4], b"\x00")
        res1 = lte_decode.dispatch_rrc_ota(pkt1, 0x1000000000, now=1700000000.0)
        self.assertEqual(res1["ch"], "PCCH")
        self.assertEqual(res1["pages"], 1)
        self.assertEqual(res1["page_recs"], 0)

        # 2-byte E-UTRA PCCH frame
        pkt2 = _pack_rrc_ota_ext(402, 1850, 11, 5, b"\x00\x01", ev=14)
        self.assertEqual(lte_decode.parse_ext(pkt2)[4], b"\x00\x01")
        res2 = lte_decode.dispatch_rrc_ota(pkt2, 0x1000000000, now=1700000000.0)
        self.assertEqual(res2["ch"], "PCCH")
        self.assertEqual(res2["pages"], 1)
        self.assertEqual(res2["page_recs"], 1)

    def test_mixed_eutra_and_nbiot_decode_once_keeps_sidecars_compatible_and_separated(self):
        def dec_eutra_mib(obj, raw):
            if raw == b"E_MIB":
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
                raise ValueError("not eutra mib")

        def dec_eutra_sib1(obj, raw):
            if raw == b"E_SIB1":
                obj._val = {
                    "message": (
                        "c1",
                        (
                            "systemInformationBlockType1",
                            {
                                "cellAccessRelatedInfo": {
                                    "cellIdentity": (1111, 28),
                                    "trackingAreaCode": (11, 16),
                                    "plmn-IdentityList": [{"plmn-Identity": {"mcc": [3, 1, 0], "mnc": [4, 1, 0]}}],
                                }
                            },
                        ),
                    )
                }
            else:
                raise ValueError("not eutra sib1")

        def dec_eutra_pcch(obj, raw):
            if raw == b"E_PCCH":
                obj._val = {"message": ("c1", ("paging", {"pagingRecordList": [{"ue": 1}]}))}
            else:
                raise ValueError("not eutra pcch")

        def dec_nb_mib(obj, raw):
            if raw == b"N_MIB":
                obj._val = {
                    "message": {
                        "schedulingInfoSIB1-r13": 3,
                        "systemInfoValueTag-r13": 9,
                        "ab-Enabled-r13": False,
                        "operationModeInfo-r13": ("guardband-r13", {}),
                    }
                }
            else:
                raise ValueError("not nb mib")

        def dec_nb_sib1(obj, raw):
            if raw == b"N_SIB1":
                obj._val = {
                    "message": (
                        "c1",
                        (
                            "systemInformationBlockType1-r13",
                            {
                                "cellAccessRelatedInfo-r13": {
                                    "cellIdentity-r13": (2222, 28),
                                    "trackingAreaCode-r13": (22, 16),
                                    "plmn-IdentityList-r13": [{"plmn-Identity-r13": {"mcc": [3, 1, 0], "mnc": [2, 6, 0]}}],
                                }
                            },
                        ),
                    )
                }
            else:
                raise ValueError("not nb sib1")

        def dec_nb_pcch(obj, raw):
            if raw == b"N_PCCH":
                obj._val = {"message": ("c1", ("paging-r13", {"pagingRecordList-r13": [{"ue": 1}, {"ue": 2}]}))}
            else:
                raise ValueError("not nb pcch")

        lte_decode._rspec = _FakeRRCSpec({
            "BCCH_BCH_Message": _FakeASN1Obj("BCCH_BCH_Message", dec_eutra_mib),
            "BCCH_DL_SCH_Message": _FakeASN1Obj("BCCH_DL_SCH_Message", dec_eutra_sib1),
            "PCCH_Message": _FakeASN1Obj("PCCH_Message", dec_eutra_pcch),
        })
        lte_decode._nbiot_rspec = _FakeRRCSpec({
            "BCCH_BCH_Message_NB": _FakeASN1Obj("BCCH_BCH_Message_NB", dec_nb_mib),
            "BCCH_DL_SCH_Message_NB": _FakeASN1Obj("BCCH_DL_SCH_Message_NB", dec_nb_sib1),
            "PCCH_Message_NB": _FakeASN1Obj("PCCH_Message_NB", dec_nb_pcch),
        })

        with tempfile.TemporaryDirectory() as td:
            ring_dir = os.path.join(td, "ring")
            os.makedirs(ring_dir, exist_ok=True)
            frames = b"".join([
                _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_ext(10, 1850, 1, 1, b"E_MIB", ev=14)),
                _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_ext(10, 1850, 2, 2, b"E_SIB1", ev=14)),
                _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_ext(10, 1850, 3, 5, b"E_PCCH", ev=14)),
                _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_ext(20, 5110, 4, 45, b"N_MIB", ev=14)),
                _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_ext(20, 5110, 5, 46, b"N_SIB1", ev=14)),
                _pack_dlf_record(lte_decode.LOG_RRC_OTA, _pack_rrc_ota_ext(20, 5110, 6, 47, b"N_PCCH", ev=14)),
                # Shifted LOG_PCCH_V9 must be rejected (offset-0 strict)
                _pack_dlf_record(lte_decode.LOG_PCCH_V9, b"\xffE_PCCH"),
            ])
            with open(os.path.join(ring_dir, "mixed.dlf"), "wb") as fh:
                fh.write(frames)

            paths = {
                "RING": ring_dir,
                "RINGS": [ring_dir],
                "RFDB": os.path.join(td, "rf.db"),
                "LTE_STATE": os.path.join(td, "lte_state.json"),
                "STATE_F": os.path.join(td, "decode_state.json"),
                "CELLS_F": os.path.join(td, "decoded_cells.json"),
                "MIB_F": os.path.join(td, "mib_obs.json"),
                "PAGE_F": os.path.join(td, "paging_obs.json"),
                "PHY_F": os.path.join(td, "phy_rssi.json"),
            }
            with mock.patch.multiple(lte_decode, **paths):
                res = lte_decode.decode_once()

            self.assertTrue(res["ok"])
            self.assertEqual(res["mibs"], 2)
            self.assertEqual(res["pages"], 2)

            with open(paths["MIB_F"]) as fh:
                mib_obs = json.load(fh)
            self.assertEqual(mib_obs["last"]["dl_bw"], "n50")
            self.assertEqual(mib_obs["last_nb"]["rat"], "NB-IoT")
            self.assertEqual(mib_obs["last_nb"]["op_mode"], "guardband-r13")
            self.assertNotIn("dl_bw", mib_obs["last_nb"])
            self.assertNotIn("phich", mib_obs["last_nb"])

            with open(paths["PAGE_F"]) as fh:
                page_obs = json.load(fh)
            self.assertEqual(page_obs["pages"], 2)
            self.assertEqual(page_obs["recs"], 3)
            self.assertEqual(page_obs["nb_pages"], 1)
            self.assertEqual(page_obs["nb_recs"], 2)

            with open(paths["CELLS_F"]) as fh:
                by_pci = {c["pci"]: c for c in json.load(fh)}
            # E-UTRA cell retains E-UTRA MIB and is not overwritten by NB-IoT MIB
            self.assertNotIn("rat", by_pci[10])
            self.assertEqual(by_pci[10]["mib"]["dl_bw"], "n50")
            self.assertEqual(by_pci[10]["paging_win"], 1)
            self.assertEqual(by_pci[10]["paging_recs"], 1)
            # NB-IoT cell carries rat="NB-IoT" and NB-IoT MIB without E-UTRA fields
            self.assertEqual(by_pci[20]["rat"], "NB-IoT")
            self.assertEqual(by_pci[20]["mib"]["op_mode"], "guardband-r13")
            self.assertNotIn("dl_bw", by_pci[20]["mib"])
            self.assertEqual(by_pci[20]["paging_win"], 1)
            self.assertEqual(by_pci[20]["paging_recs"], 2)

            conn = sqlite3.connect(paths["RFDB"])
            try:
                sib1_rows = [json.loads(r[0]) for r in conn.execute("SELECT data FROM sib1 ORDER BY pci").fetchall()]
                mib_rows = [json.loads(r[0]) for r in conn.execute("SELECT json FROM mib ORDER BY rowid").fetchall()]
            finally:
                conn.close()
            self.assertEqual(len(sib1_rows), 2)
            self.assertNotIn("rat", sib1_rows[0])
            self.assertEqual(sib1_rows[1]["rat"], "NB-IoT")
            self.assertEqual(len(mib_rows), 2)
            self.assertEqual(mib_rows[0]["dl_bw"], "n50")
            self.assertEqual(mib_rows[1]["rat"], "NB-IoT")
            self.assertNotIn("dl_bw", mib_rows[1])


class TestEnsurePycrate(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ensure_pycrate_test_")
        self.pylibs_dir = os.path.join(self.tmpdir, "pylibs")
        self._orig_pylibs_dir = lte_decode.PYLIBS_DIR
        self._orig_sys_path = list(sys.path)
        self._orig_pycrate_mods = {
            name: mod
            for name, mod in list(sys.modules.items())
            if name == "pycrate_asn1dir" or name.startswith("pycrate_asn1dir.")
        }
        lte_decode.PYLIBS_DIR = self.pylibs_dir

    def tearDown(self):
        lte_decode.PYLIBS_DIR = self._orig_pylibs_dir
        sys.path[:] = self._orig_sys_path
        for name in list(sys.modules):
            if name == "pycrate_asn1dir" or name.startswith("pycrate_asn1dir."):
                sys.modules.pop(name, None)
        sys.modules.update(self._orig_pycrate_mods)
        import importlib
        importlib.invalidate_caches()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _clear_pycrate_modules(self):
        import importlib
        for name in list(sys.modules):
            if name == "pycrate_asn1dir" or name.startswith("pycrate_asn1dir."):
                sys.modules.pop(name, None)
        sys.path[:] = [
            p for p in sys.path
            if not os.path.exists(os.path.join(p or ".", "pycrate_asn1dir"))
        ]
        importlib.invalidate_caches()

    def _build_wheel_bytes(self, entries):
        import io
        import zipfile
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for arcname, content in entries.items():
                zf.writestr(arcname, content)
        return buf.getvalue()

    def _make_response(self, payload, content_type="application/octet-stream", status=200):
        import io

        class _Resp:
            def __init__(self):
                self.status = status
                self.headers = {"Content-Type": content_type}
                self._buf = io.BytesIO(payload)

            def read(self):
                return self._buf.read()

            def close(self):
                self._buf.close()

        return _Resp()

    def test_fast_path_returns_true_without_network_calls(self):
        import types
        pkg = types.ModuleType("pycrate_asn1dir")
        rrclte = types.ModuleType("pycrate_asn1dir.RRCLTE")
        pkg.RRCLTE = rrclte
        sys.modules["pycrate_asn1dir"] = pkg
        sys.modules["pycrate_asn1dir.RRCLTE"] = rrclte

        with mock.patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("fast path must not make network calls"),
        ) as mock_open:
            self.assertTrue(lte_decode.ensure_pycrate())
            self.assertEqual(mock_open.call_count, 0)
        self.assertFalse(os.path.exists(self.pylibs_dir))

    def test_html_payload_rejected_without_overwriting_existing_files(self):
        self._clear_pycrate_modules()
        os.makedirs(self.pylibs_dir, exist_ok=True)
        existing_sys = os.path.join(self.pylibs_dir, "sys.py")
        existing_whl = os.path.join(self.pylibs_dir, "pycrate.whl")
        with open(existing_sys, "wb") as fh:
            fh.write(b"# original sys.py\n")
        with open(existing_whl, "wb") as fh:
            fh.write(b"ORIGINAL_WHL_SENTINEL")

        html_payload = b"<!DOCTYPE html><html><head><title>DECK</title></head><body>index</body></html>"

        def fake_urlopen(url, timeout=20):
            return self._make_response(html_payload, content_type="text/html; charset=utf-8")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen) as mock_open:
            self.assertFalse(lte_decode.ensure_pycrate())
            self.assertEqual(mock_open.call_count, 3)

        with open(existing_sys, "rb") as fh:
            self.assertEqual(fh.read(), b"# original sys.py\n")
        with open(existing_whl, "rb") as fh:
            self.assertEqual(fh.read(), b"ORIGINAL_WHL_SENTINEL")
        leftovers = [f for f in os.listdir(self.pylibs_dir) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_html_payload_without_html_content_type_still_rejected(self):
        self._clear_pycrate_modules()
        os.makedirs(self.pylibs_dir, exist_ok=True)
        html_payload = b"   <html><body>DECK index.html</body></html>"

        def fake_urlopen(url, timeout=20):
            return self._make_response(html_payload, content_type="application/octet-stream")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            self.assertFalse(lte_decode.ensure_pycrate())

        self.assertFalse(os.path.exists(os.path.join(self.pylibs_dir, "sys.py")))
        self.assertFalse(os.path.exists(os.path.join(self.pylibs_dir, "pycrate.whl")))

    def test_wheel_path_traversal_rejected_and_cleaned_up(self):
        self._clear_pycrate_modules()
        os.makedirs(self.pylibs_dir, exist_ok=True)
        existing_whl = os.path.join(self.pylibs_dir, "pycrate.whl")
        with open(existing_whl, "wb") as fh:
            fh.write(b"SAFE_EXISTING_WHL")

        traversal_whl = self._build_wheel_bytes({
            "../escaped.txt": "pwned",
            "pycrate_asn1dir/__init__.py": "",
            "pycrate_asn1dir/RRCLTE.py": "class EUTRA_RRC_Definitions: pass\n",
        })
        abs_whl = self._build_wheel_bytes({
            "/tmp/abs_escaped.txt": "pwned",
            "pycrate_asn1dir/__init__.py": "",
            "pycrate_asn1dir/RRCLTE.py": "class EUTRA_RRC_Definitions: pass\n",
        })

        def fake_urlopen(url, timeout=20):
            if url.endswith("/sys.py"):
                raise OSError("not found")
            if url.endswith("/pycrate-0.8.1-py2.py3-none-any.whl"):
                return self._make_response(traversal_whl)
            return self._make_response(abs_whl)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            self.assertFalse(lte_decode.ensure_pycrate())

        self.assertFalse(os.path.exists(os.path.join(self.tmpdir, "escaped.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.pylibs_dir, "pycrate_asn1dir")))
        with open(existing_whl, "rb") as fh:
            self.assertEqual(fh.read(), b"SAFE_EXISTING_WHL")
        leftovers = [f for f in os.listdir(self.pylibs_dir) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_valid_wheel_extracted_into_temp_dir_and_imported(self):
        self._clear_pycrate_modules()
        valid_whl = self._build_wheel_bytes({
            "pycrate_asn1dir/__init__.py": "",
            "pycrate_asn1dir/RRCLTE.py": (
                "MARKER = 'from_temp_wheel'\n"
                "class EUTRA_RRC_Definitions:\n"
                "    pass\n"
            ),
        })

        def fake_urlopen(url, timeout=20):
            if url.endswith("/sys.py"):
                raise OSError("not served")
            if url.endswith("/pycrate-0.8.1-py2.py3-none-any.whl"):
                return self._make_response(valid_whl)
            raise AssertionError(f"unexpected extra download: {url}")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            self.assertTrue(lte_decode.ensure_pycrate())

        from pycrate_asn1dir import RRCLTE
        self.assertEqual(getattr(RRCLTE, "MARKER", None), "from_temp_wheel")
        self.assertTrue(os.path.realpath(RRCLTE.__file__).startswith(os.path.realpath(self.pylibs_dir)))
        self.assertTrue(os.path.exists(os.path.join(self.pylibs_dir, "pycrate.whl")))
        leftovers = [f for f in os.listdir(self.pylibs_dir) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])

    def test_concurrent_caller_waits_on_flock_and_rechecks_without_downloading(self):
        import fcntl
        import threading
        import time

        self._clear_pycrate_modules()
        os.makedirs(self.pylibs_dir, exist_ok=True)
        lock_path = os.path.join(self.pylibs_dir, ".pycrate.lock")

        result = []

        def worker():
            with mock.patch(
                "urllib.request.urlopen",
                side_effect=AssertionError("second caller should not download after first installs"),
            ):
                result.append(lte_decode.ensure_pycrate())

        with open(lock_path, "a+") as holder:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
            t = threading.Thread(target=worker)
            t.start()
            time.sleep(0.05)
            self.assertTrue(t.is_alive())

            # Simulate first holder completing installation before releasing lock
            pkg_dir = os.path.join(self.pylibs_dir, "pycrate_asn1dir")
            os.makedirs(pkg_dir, exist_ok=True)
            with open(os.path.join(pkg_dir, "__init__.py"), "w") as fh:
                fh.write("")
            with open(os.path.join(pkg_dir, "RRCLTE.py"), "w") as fh:
                fh.write("MARKER = 'installed_under_lock'\n")
            fcntl.flock(holder.fileno(), fcntl.LOCK_UN)

        t.join(timeout=5)
        self.assertFalse(t.is_alive())
        self.assertEqual(result, [True])

    def test_ld_test_delegates_ensure_pycrate(self):
        import types
        self.assertIs(ld_test.ensure_pycrate, lte_decode.ensure_pycrate)
        pkg = types.ModuleType("pycrate_asn1dir")
        rrclte = types.ModuleType("pycrate_asn1dir.RRCLTE")
        pkg.RRCLTE = rrclte
        sys.modules["pycrate_asn1dir"] = pkg
        sys.modules["pycrate_asn1dir.RRCLTE"] = rrclte

        with mock.patch(
            "urllib.request.urlopen",
            side_effect=AssertionError("ld_test fast path must not make network calls"),
        ):
            self.assertTrue(ld_test.ensure_pycrate())


if __name__ == "__main__":
    unittest.main()
