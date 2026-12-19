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
        lte_decode._rrc_cache.clear()

        lte_decode.RING = self.ring_dir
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


if __name__ == "__main__":
    unittest.main()
