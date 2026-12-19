"""Tests for deck/lte_decode.py:
- 3GPP TS 36.331 UPER decoding, versioned 0xB0C0 channel dispatch, 0xB0CB parsing, per-cell MIB tracking
- Cached and reset ASN.1 RRC decoder instances in _adec()
- Batched SIB1 SQLite inserts in decode_once()
- Bounded collections.deque(maxlen=6000) for phy_samples
- Chunked 65,536-byte SHA-256 streaming for ring_manifest
"""

import copy
import hashlib
import importlib.util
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
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

DECK_DIR = os.path.join(REPO_ROOT, "deck")
from deck import ld_test, lte_decode, modem_log

# Real 3GPP TS 36.331 UPER test vectors (verified against pycrate_asn1dir.RRCLTE):
# MIB1: dl-Bandwidth=n25, phich-Duration=normal, phich-Resource=oneSixth, sfn=0x55
VEC_MIB_N25 = bytes.fromhex("415400")
# MIB2: dl-Bandwidth=n50, phich-Duration=normal, phich-Resource=half, sfn=0x2a
VEC_MIB_N50 = bytes.fromhex("64a800")
# SIB1: MCC 310, MNC 410, TAC 0x1234, cellIdentity 0x0123456, band 7
VEC_SIB1 = bytes.fromhex("404c42821123401234568186010518")
# SI: SystemInformation-r8 carrying SIB3
VEC_SI_SIB3 = bytes.fromhex("000440a20d4a40")
# PCCH: empty Paging (1 byte)
VEC_PCCH_EMPTY = bytes.fromhex("00")
# PCCH: Paging with 1 S-TMSI record (mmec=0x12, m-TMSI=0x3456789a, cn-Domain=ps)
VEC_PCCH_1REC = bytes.fromhex("400123456789a0")


def _has_pycrate():
    try:
        from pycrate_asn1dir import RRCLTE  # noqa: F401
        return True
    except ImportError:
        return False


def _pack_dlf_record(log_type, body, qc_ts_raw=0x0010000000000000, qc_time=None):
    if qc_time is not None:
        qc_ts_raw = qc_time
    ln = 12 + len(body)
    return struct.pack("<HHQ", ln, log_type, qc_ts_raw) + body


def _pack_b0c0_body(ev, phy, freq, sfn, chtype, msg, sib_mask=None):
    if ev >= 25:
        base = struct.pack("<BBBHBH", ev, 15, 0, 15, 0, phy)
    else:
        base = struct.pack("<BBBBH", ev, 12, 0, 0, phy)
    fmt = "H" if ev < 8 else "I"
    if sib_mask is None:
        ext = struct.pack("<" + fmt + "HBH", freq, sfn, chtype, len(msg))
    else:
        ext = struct.pack("<" + fmt + "HBIH", freq, sfn, chtype, sib_mask, len(msg))
    return base + ext + msg


def _load_qcsuper_log_types():
    path = os.path.join(
        REPO_ROOT, "deck", "lte", "qcsuper", "src", "qcsuper", "protocol", "log_types.py"
    )
    spec = importlib.util.spec_from_file_location("qcsuper_log_types", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestChannelDispatchAndParsing(unittest.TestCase):
    def test_parse_ext_returns_ext_header_ver_across_versions(self):
        # v0 (16-bit freq, no SIB mask)
        b_v0 = _pack_b0c0_body(0, 208, 2000, 100, 1, VEC_MIB_N25)
        self.assertEqual(lte_decode.parse_ext(b_v0), (0, 208, 2000, 100, 1, VEC_MIB_N25))

        # v9 (32-bit freq, with 4-byte SIB mask)
        b_v9 = _pack_b0c0_body(9, 208, 66786, 200, 9, VEC_SIB1, sib_mask=0x00000001)
        self.assertEqual(lte_decode.parse_ext(b_v9), (9, 208, 66786, 200, 9, VEC_SIB1))

        # v14 (32-bit freq, 1-byte PCCH payload)
        b_v14 = _pack_b0c0_body(14, 367, 1850, 50, 5, VEC_PCCH_EMPTY)
        self.assertEqual(
            lte_decode.parse_ext(b_v14), (14, 367, 1850, 50, 5, VEC_PCCH_EMPTY)
        )

        # v19 (32-bit freq)
        b_v19 = _pack_b0c0_body(19, 367, 1850, 51, 3, VEC_SIB1)
        self.assertEqual(lte_decode.parse_ext(b_v19), (19, 367, 1850, 51, 3, VEC_SIB1))

        # v25 (8-byte base header with nc_rel)
        b_v25 = _pack_b0c0_body(25, 400, 66786, 12, 2, VEC_SIB1)
        self.assertEqual(lte_decode.parse_ext(b_v25), (25, 400, 66786, 12, 2, VEC_SIB1))

        # v26+ (8-byte base header with nc_rel)
        b_v26 = _pack_b0c0_body(26, 401, 66786, 13, 7, VEC_PCCH_1REC)
        self.assertEqual(
            lte_decode.parse_ext(b_v26), (26, 401, 66786, 13, 7, VEC_PCCH_1REC)
        )

    def test_resolve_channel_matches_qcsuper_pcap_dump(self):
        lt = _load_qcsuper_log_types()

        def qcsuper_reference(ev, ch):
            if ch in (254, 255):
                return None
            if lt.LTE_UL_DCCH_NB < ch <= lt.LTE_UL_DCCH_NB + 9:
                ch -= 9
            tbl = {
                lt.LTE_BCCH_BCH_NB: "BCCH_BCH_NB",
                lt.LTE_BCCH_DL_SCH_NB: "BCCH_DL_SCH_NB",
                lt.LTE_PCCH_NB: "PCCH_NB",
                lt.LTE_DL_CCCH_NB: "DL_CCCH_NB",
                lt.LTE_DL_DCCH_NB: "DL_DCCH_NB",
                lt.LTE_UL_CCCH_NB: "UL_CCCH_NB",
                lt.LTE_UL_DCCH_NB: "UL_DCCH_NB",
            }
            tbl.update(
                {
                    lt.LTE_BCCH_BCH_v9: "BCCH_BCH",
                    lt.LTE_BCCH_DL_SCH_v9: "BCCH_DL_SCH",
                    lt.LTE_MCCH_v9: "MCCH",
                    lt.LTE_PCCH_v9: "PCCH",
                    lt.LTE_DL_CCCH_v9: "DL_CCCH",
                    lt.LTE_DL_DCCH_v9: "DL_DCCH",
                    lt.LTE_UL_CCCH_v9: "UL_CCCH",
                    lt.LTE_UL_DCCH_v9: "UL_DCCH",
                }
            )
            if ev in (14, 15, 16, 20, 24, 25):
                tbl.update(
                    {
                        lt.LTE_BCCH_BCH_v14: "BCCH_BCH",
                        lt.LTE_BCCH_DL_SCH_v14: "BCCH_DL_SCH",
                        lt.LTE_MCCH_v14: "MCCH",
                        lt.LTE_PCCH_v14: "PCCH",
                        lt.LTE_DL_CCCH_v14: "DL_CCCH",
                        lt.LTE_DL_DCCH_v14: "DL_DCCH",
                        lt.LTE_UL_CCCH_v14: "UL_CCCH",
                        lt.LTE_UL_DCCH_v14: "UL_DCCH",
                    }
                )
            elif ev == 19 or ev >= 26:
                tbl.update(
                    {
                        lt.LTE_BCCH_BCH_v19: "BCCH_BCH",
                        lt.LTE_BCCH_DL_SCH_v19: "BCCH_DL_SCH",
                        lt.LTE_MCCH_v19: "MCCH",
                        lt.LTE_PCCH_v19: "PCCH",
                        lt.LTE_DL_CCCH_v19: "DL_CCCH",
                        lt.LTE_DL_DCCH_v19: "DL_DCCH",
                        lt.LTE_UL_CCCH_v19: "UL_CCCH",
                        lt.LTE_UL_DCCH_v19: "UL_DCCH",
                    }
                )
            elif ev not in (9, 12):
                tbl.update(
                    {
                        lt.LTE_BCCH_BCH_v0: "BCCH_BCH",
                        lt.LTE_BCCH_DL_SCH_v0: "BCCH_DL_SCH",
                        lt.LTE_MCCH_v0: "MCCH",
                        lt.LTE_PCCH_v0: "PCCH",
                        lt.LTE_DL_CCCH_v0: "DL_CCCH",
                        lt.LTE_DL_DCCH_v0: "DL_DCCH",
                        lt.LTE_UL_CCCH_v0: "UL_CCCH",
                        lt.LTE_UL_DCCH_v0: "UL_DCCH",
                    }
                )
            return tbl.get(ch)

        for ev in (0, 2, 7, 8, 9, 12, 14, 15, 16, 19, 20, 24, 25, 26, 30):
            for ch in range(256):
                self.assertEqual(
                    lte_decode.resolve_channel(ev, ch),
                    qcsuper_reference(ev, ch),
                    f"Mismatch for ext_header_ver={ev}, chtype={ch}",
                )

    def test_parse_pcch_v9_strips_valid_subheaders_and_skips_unknown(self):
        # v1: <BBBHHHH (11B)
        v1 = struct.pack("<BBBHHHH", 1, 12, 0, 208, 2000, 100, len(VEC_PCCH_1REC)) + VEC_PCCH_1REC
        self.assertEqual(lte_decode.parse_pcch_v9(v1), VEC_PCCH_1REC)

        # v2: <BBBHIHH (13B)
        v2 = struct.pack("<BBBHIHH", 2, 12, 0, 208, 66786, 100, len(VEC_PCCH_EMPTY)) + VEC_PCCH_EMPTY
        self.assertEqual(lte_decode.parse_pcch_v9(v2), VEC_PCCH_EMPTY)

        # v9: <BBBHIHH (13B)
        v9 = struct.pack("<BBBHIHH", 9, 12, 0, 208, 66786, 100, len(VEC_PCCH_1REC)) + VEC_PCCH_1REC
        self.assertEqual(lte_decode.parse_pcch_v9(v9), VEC_PCCH_1REC)

        # v9: 0xB0C0-style extended header
        v9_ext = _pack_b0c0_body(9, 208, 66786, 100, 11, VEC_PCCH_1REC)
        self.assertEqual(lte_decode.parse_pcch_v9(v9_ext), VEC_PCCH_1REC)

        # Unrecognized versions must return None
        bad_ver = struct.pack("<BBBHIHH", 99, 12, 0, 208, 2000, 100, len(VEC_PCCH_1REC)) + VEC_PCCH_1REC
        self.assertIsNone(lte_decode.parse_pcch_v9(bad_ver))
        self.assertIsNone(lte_decode.parse_pcch_v9(VEC_PCCH_1REC))
        self.assertIsNone(lte_decode.parse_pcch_v9(b"\x00" * 20))

    def test_unused_decode_sib_removed(self):
        self.assertFalse(hasattr(lte_decode, "decode_sib"))

    def test_ensure_pycrate_offline_no_network_calls(self):
        import urllib.request

        with mock.patch.object(
            urllib.request, "urlopen", side_effect=AssertionError("network call forbidden")
        ):
            if _has_pycrate():
                self.assertTrue(lte_decode.ensure_pycrate())
            with mock.patch.dict(sys.modules, {"pycrate_asn1dir": None}):
                self.assertFalse(lte_decode.ensure_pycrate())


@unittest.skipUnless(_has_pycrate(), "pycrate_asn1dir.RRCLTE not installed")
class TestUPERVectorsAndDecodeOnce(unittest.TestCase):
    def setUp(self):
        self._orig_rspec = lte_decode._rspec
        self._orig_cache = dict(lte_decode._rrc_cache)
        lte_decode._rspec = None
        lte_decode._rrc_cache.clear()

    def tearDown(self):
        lte_decode._rspec = self._orig_rspec
        lte_decode._rrc_cache.clear()
        lte_decode._rrc_cache.update(self._orig_cache)

    def test_uper_mib_sib1_si_pcch_vectors(self):
        # MIB n25
        m1 = lte_decode._adec("BCCH_BCH_Message", VEC_MIB_N25)
        self.assertIsNotNone(m1)
        fp1 = lte_decode.mib_facts(m1)
        self.assertEqual(fp1["dl_bw"], "n25")
        self.assertEqual(fp1["phich"], "oneSixth")

        # MIB n50
        m2 = lte_decode._adec("BCCH_BCH_Message", VEC_MIB_N50)
        self.assertIsNotNone(m2)
        fp2 = lte_decode.mib_facts(m2)
        self.assertEqual(fp2["dl_bw"], "n50")
        self.assertEqual(fp2["phich"], "half")

        # SIB1
        s1 = lte_decode._adec("BCCH_DL_SCH_Message", VEC_SIB1)
        self.assertIsNotNone(s1)
        self.assertEqual(s1["message"][0], "c1")
        self.assertEqual(s1["message"][1][0], "systemInformationBlockType1")
        s1_body = s1["message"][1][1]
        self.assertEqual(s1_body["freqBandIndicator"], 7)
        self.assertEqual(s1_body["cellAccessRelatedInfo"]["trackingAreaCode"], (0x1234, 16))
        self.assertEqual(s1_body["cellAccessRelatedInfo"]["cellIdentity"], (0x0123456, 28))

        # SI (SIB3)
        si = lte_decode._adec("BCCH_DL_SCH_Message", VEC_SI_SIB3)
        self.assertIsNotNone(si)
        self.assertEqual(si["message"][1][0], "systemInformation")

        # PCCH empty and 1-record
        p0 = lte_decode._adec("PCCH_Message", VEC_PCCH_EMPTY)
        self.assertIsNotNone(p0)
        self.assertEqual(lte_decode.page_count(p0), 0)

        p1 = lte_decode._adec("PCCH_Message", VEC_PCCH_1REC)
        self.assertIsNotNone(p1)
        self.assertEqual(lte_decode.page_count(p1), 1)

        # Offset 0 strictly: prepending 0xff (invalid dl-Bandwidth=7) must NOT
        # silently probe offset 1 and decode the shifted MIB or SIB1.
        self.assertIsNone(lte_decode._adec("BCCH_BCH_Message", b"\xff" + VEC_MIB_N25))
        shifted_sib1 = lte_decode._adec("BCCH_DL_SCH_Message", b"\xff" + VEC_SIB1)
        self.assertNotEqual(
            (shifted_sib1 or {}).get("message", (None,))[0], "c1"
        )

    def test_decode_once_dispatches_by_channel_and_keys_mib_per_cell(self):
        with tempfile.TemporaryDirectory() as td:
            ring_dir = os.path.join(td, "ring")
            os.makedirs(ring_dir)
            dlf_path = os.path.join(ring_dir, "0001.dlf")

            # Construct multi-cell DLF:
            # - Cell 208:2000: v14 BCCH_BCH (MIB n25), v14 BCCH_DL_SCH (SIB1),
            #   v14 PCCH (1 rec), ignored chtype 254 & 255
            # - Cell 367:1850: v19 BCCH_BCH (MIB n50), v19 BCCH_DL_SCH (SI SIB3)
            # - 0xB0CB valid v1 PCCH (1 rec) + invalid v99 (skipped)
            records = [
                _pack_dlf_record(
                    lte_decode.LOG_RRC_OTA,
                    _pack_b0c0_body(14, 208, 2000, 10, 1, VEC_MIB_N25),
                ),
                _pack_dlf_record(
                    lte_decode.LOG_RRC_OTA,
                    _pack_b0c0_body(14, 208, 2000, 11, 2, VEC_SIB1),
                ),
                _pack_dlf_record(
                    lte_decode.LOG_RRC_OTA,
                    _pack_b0c0_body(14, 208, 2000, 12, 5, VEC_PCCH_1REC),
                ),
                # Channel types 254 and 255 carrying valid MIB bytes must be skipped!
                _pack_dlf_record(
                    lte_decode.LOG_RRC_OTA,
                    _pack_b0c0_body(14, 999, 9999, 13, 254, VEC_MIB_N25),
                ),
                _pack_dlf_record(
                    lte_decode.LOG_RRC_OTA,
                    _pack_b0c0_body(14, 998, 9998, 14, 255, VEC_MIB_N50),
                ),
                # Cell 367:1850 on v19
                _pack_dlf_record(
                    lte_decode.LOG_RRC_OTA,
                    _pack_b0c0_body(19, 367, 1850, 20, 1, VEC_MIB_N50),
                ),
                _pack_dlf_record(
                    lte_decode.LOG_RRC_OTA,
                    _pack_b0c0_body(19, 367, 1850, 21, 3, VEC_SI_SIB3),
                ),
                # 0xB0CB valid v1 PCCH
                _pack_dlf_record(
                    lte_decode.LOG_PCCH_V9,
                    struct.pack("<BBBHHHH", 1, 12, 0, 208, 2000, 30, len(VEC_PCCH_1REC))
                    + VEC_PCCH_1REC,
                ),
                # 0xB0CB unrecognized version 99 (must be skipped)
                _pack_dlf_record(
                    lte_decode.LOG_PCCH_V9,
                    struct.pack("<BBBHHHH", 99, 12, 0, 208, 2000, 31, len(VEC_PCCH_1REC))
                    + VEC_PCCH_1REC,
                ),
            ]
            with open(dlf_path, "wb") as f:
                f.write(b"".join(records))

            rfdb = os.path.join(td, "rf.db")
            mib_f = os.path.join(td, "mib_obs.json")
            page_f = os.path.join(td, "paging_obs.json")
            cells_f = os.path.join(td, "decoded_cells.json")
            state_f = os.path.join(td, "decode_state.json")
            lte_state = os.path.join(td, "lte_state.json")

            with mock.patch.multiple(
                lte_decode,
                RING=ring_dir,
                RFDB=rfdb,
                MIB_F=mib_f,
                PAGE_F=page_f,
                CELLS_F=cells_f,
                STATE_F=state_f,
                LTE_STATE=lte_state,
            ):
                lte_decode.decode_once()

            # Verify mib_obs.json structure & per-cell keying
            with open(mib_f) as f:
                mob = json.load(f)
            self.assertIn("ts", mob)
            self.assertIn("last", mob)
            self.assertIn("fps", mob)
            self.assertIn("cells", mob)
            # Only 2 real MIBs decoded (no false positives from SIB1/SI/PCCH/254/255)
            self.assertEqual(len(mob["fps"]), 2)
            self.assertEqual(set(mob["cells"].keys()), {"208:2000", "367:1850"})
            self.assertEqual(mob["cells"]["208:2000"]["dl_bw"], "n25")
            self.assertEqual(mob["cells"]["208:2000"]["phich"], "oneSixth")
            self.assertEqual(mob["cells"]["367:1850"]["dl_bw"], "n50")
            self.assertEqual(mob["cells"]["367:1850"]["phich"], "half")

            # Verify decoded_cells.json attaches each MIB only to its matching cell
            with open(cells_f) as f:
                dcells = {(c["pci"], c["earfcn"]): c for c in json.load(f)}
            self.assertEqual(set(dcells.keys()), {(208, 2000), (367, 1850)})
            self.assertEqual(dcells[(208, 2000)]["mib"]["dl_bw"], "n25")
            self.assertEqual(dcells[(367, 1850)]["mib"]["dl_bw"], "n50")

            # Verify paging_obs.json counted 0xB0C0 PCCH + valid 0xB0CB (2 pages, 2 recs)
            with open(page_f) as f:
                pob = json.load(f)
            self.assertEqual(pob["pages"], 2)
            self.assertEqual(pob["recs"], 2)

            # Verify SQLite mib table has exactly 2 rows
            con = sqlite3.connect(rfdb)
            mib_rows = con.execute("SELECT count(*) FROM mib").fetchone()[0]
            con.close()
            self.assertEqual(mib_rows, 2)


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
                raise ValueError("bad payload")

        spec = _FakeRRCSpec({"BCCH_DL_SCH_Message": _FakeASN1Obj("BCCH_DL_SCH_Message", decode_ok)})
        lte_decode._rspec = spec

        with mock.patch.object(lte_decode.copy, "deepcopy", wraps=copy.deepcopy) as spy_deepcopy:
            res_bad = lte_decode._adec("BCCH_DL_SCH_Message", b"\x00OK!one")
            res1 = lte_decode._adec("BCCH_DL_SCH_Message", b"OK!one")
            res2 = lte_decode._adec("BCCH_DL_SCH_Message", b"OK!two")
            res3 = lte_decode._adec("BCCH_DL_SCH_Message", b"OK!three")

            self.assertEqual(spy_deepcopy.call_count, 1)

        self.assertIsNone(res_bad)
        self.assertEqual(res1, {"payload": "OK!one"})
        self.assertEqual(res2, {"payload": "OK!two"})
        self.assertEqual(res3, {"payload": "OK!three"})

        # Cached object must have been reset after the last call (no lingering _val)
        cached = lte_decode._rrc_cache["BCCH_DL_SCH_Message"]
        self.assertIsNone(cached._val)
        self.assertGreater(cached.from_uper_calls, 0)
        # Original schema template was never mutated
        self.assertIsNone(spec.BCCH_DL_SCH_Message._val)

    def test_adec_failed_decodes_do_not_leak_partial_state(self):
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

        # Fails on malformed payload
        self.assertIsNone(lte_decode._adec("PCCH_Message", b"BAD1234"))
        self.assertIsNone(lte_decode._rrc_cache["PCCH_Message"]._val)

        # Next call succeeds; every attempt must start with _val is None
        res = lte_decode._adec("PCCH_Message", b"GOOD99")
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
        self._saved_sha_cache = dict(lte_decode._sha_cache)
        lte_decode._rrc_cache.clear()
        lte_decode._sha_cache.clear()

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
        lte_decode._sha_cache.clear()
        lte_decode._sha_cache.update(self._saved_sha_cache)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_batched_sib1_inserts_match_and_use_single_connection(self):
        # Build a DLF file with 15 SIB1 RRC OTA packets (ev=1, chtype=2 => BCCH_DL_SCH)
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

        with mock.patch.object(lte_decode.sqlite3, "connect", side_effect=counting_connect):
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
        with mock.patch.object(lte_decode, "dl_sch_facts", side_effect=flaky_dl_sch):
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
        with mock.patch.object(lte_decode, "_sha256_file", wraps=lte_decode._sha256_file) as spy_sha:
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
            self.assertIn(dlf_name, lte_decode._sha_cache)

            # Removing the file from RING must prune its cache entry on the next pass
            os.unlink(dlf_path)
            lte_decode.decode_once()
            self.assertNotIn(dlf_name, lte_decode._sha_cache)

    def test_incremental_sha256_fallback_after_restart_and_inode_change(self):
        dlf_name = "restart.dlf"
        dlf_path = os.path.join(self.ring_dir, dlf_name)
        rec1 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-80)) * 5
        rec2 = _pack_dlf_record(lte_decode.LOG_PHY_SERING, _pack_phy_sering(-85)) * 5

        lte_decode._rspec = False
        with mock.patch.object(lte_decode, "_sha256_file", wraps=lte_decode._sha256_file) as spy_sha:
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
            lte_decode._sha_cache[dlf_name] = (st_now.st_ino, st_now.st_size, hashlib.sha256(rec1 + rec2))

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
        with mock.patch.object(lte_decode, "_sha256_file", wraps=lte_decode._sha256_file) as spy_sha:
            # Cycle 1 succeeds and populates _sha_cache
            with open(dlf_path, "wb") as fh:
                fh.write(chunk1)
            lte_decode.decode_once()
            self.assertEqual(spy_sha.call_count, 0)
            self.assertEqual(lte_decode._sha_cache[dlf_name][1], len(chunk1))

            # Cycle 2 appends chunk2 and crashes mid-file
            with open(dlf_path, "ab") as fh:
                fh.write(chunk2)
            calls = {"n": 0}

            def flaky_dl_sch(msg):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("boom mid-pass")
                return {"cell_id": 1, "tac": 2, "mcc": [3, 1, 0], "mnc": [4, 1, 0]}

            with mock.patch.object(lte_decode, "dl_sch_facts", side_effect=flaky_dl_sch):
                lte_decode.decode_once()

            # Cached offset must remain at chunk1 length (uncorrupted)
            self.assertEqual(lte_decode._sha_cache[dlf_name][1], len(chunk1))

            # Cycle 3 replays cleanly without calling _sha256_file
            with mock.patch.object(
                lte_decode,
                "dl_sch_facts",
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
        with mock.patch.object(lte_decode, "_sha256_file", wraps=lte_decode._sha256_file) as spy_sha:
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
        # ev=2 uses _CH_V0 channel IDs: 1=BCCH_BCH, 2=BCCH_DL_SCH, 4=PCCH, 5=DL_CCCH, 6=DL_DCCH
        records = [
            _pack_rrc_ota_ext(101, 2100, 1, 1, b"MIB_PKT", ev=2),
            _pack_rrc_ota_ext(102, 2100, 2, 4, b"PCCH_PKT", ev=2),
            _pack_rrc_ota_ext(103, 2100, 3, 2, b"SIB1_PKT", ev=2),
            _pack_rrc_ota_ext(104, 2100, 4, 5, b"CCCH_PKT", ev=2),
            _pack_rrc_ota_ext(105, 2100, 5, 6, b"DCCH_PKT", ev=2),
        ]
        with open(dlf_path, "wb") as fh:
            fh.writelines(_pack_dlf_record(lte_decode.LOG_RRC_OTA, payload) for payload in records)

        lte_decode._rspec = self._make_channel_spec()
        with mock.patch.object(lte_decode, "_adec", wraps=lte_decode._adec) as spy_adec:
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

        with open(self.lte_state) as fh:
            state = json.load(fh)
        self.assertEqual(state["rrc_logs_total"], 5)
        self.assertEqual(state["mib_obs"], 1)
        self.assertEqual(state["paging_win"], 1)

    def test_rrc_channel_v0_and_unknown_chtype_strict_dispatch(self):
        dlf_path = os.path.join(self.ring_dir, "strict.dlf")
        records = [
            # ev == 0 uses _CH_V0 strictly (1=BCCH_BCH, 4=PCCH, 2=BCCH_DL_SCH)
            _pack_rrc_ota_ext(201, 2200, 1, 1, b"MIB_V0", ev=0),
            _pack_rrc_ota_ext(202, 2200, 2, 4, b"PCCH_V0", ev=0),
            _pack_rrc_ota_ext(203, 2200, 3, 2, b"SIB1_V0", ev=0),
            # Unmapped chtype (0x99) and 254/255 must be skipped without blind probing
            _pack_rrc_ota_ext(204, 2200, 4, 0x99, b"MIB_UNK", ev=2),
            _pack_rrc_ota_ext(205, 2200, 5, 254, b"PCCH_UNK", ev=2),
            _pack_rrc_ota_ext(206, 2200, 6, 255, b"SIB1_UNK", ev=2),
        ]
        with open(dlf_path, "wb") as fh:
            fh.writelines(_pack_dlf_record(lte_decode.LOG_RRC_OTA, payload) for payload in records)

        lte_decode._rspec = self._make_channel_spec()
        lte_decode.decode_once()

        with open(self.lte_state) as fh:
            state = json.load(fh)
        self.assertEqual(state["rrc_logs_total"], 3)
        self.assertEqual(state["mib_obs"], 1)
        self.assertEqual(state["paging_win"], 1)

        conn = sqlite3.connect(self.rfdb)
        sib1_pcis = [r[0] for r in conn.execute("SELECT pci FROM sib1 ORDER BY pci").fetchall()]
        conn.close()
        self.assertEqual(sib1_pcis, [203])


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
