import importlib.util
import json
import os
import sqlite3
import struct
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from deck import lte_decode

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


def _pack_dlf_record(log_type, body, qc_ts_raw=0x0010000000000000):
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
        lte_decode._rspec = None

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


if __name__ == "__main__":
    unittest.main()
