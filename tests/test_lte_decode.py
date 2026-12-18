import importlib.util
import io
import json
import os
import socket
import sqlite3
import struct
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LTE_DECODE_PATH = os.path.join(REPO_ROOT, "deck", "lte_decode.py")
LD_TEST_PATH = os.path.join(REPO_ROOT, "deck", "ld_test.py")


def _load_lte_decode():
    spec = importlib.util.spec_from_file_location("lte_decode_under_test", LTE_DECODE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_dlf_record(log_type, payload, qc_ts_raw=0):
    ln = 12 + len(payload)
    return struct.pack("<HHQ", ln, log_type, qc_ts_raw) + payload


def _make_rrc_ota_payload(ev, phy, freq, sfn, chtype, msg, sib_mask=False):
    if ev >= 25:
        base = struct.pack("<BBBHBH", ev, 15, 0, 0, 0, phy)
    else:
        base = struct.pack("<BBBBH", ev, 14, 0, 0, phy)
    fmt = "H" if ev < 8 else "I"
    if sib_mask:
        ext = struct.pack("<" + fmt + "HB4xH", freq, sfn, chtype, len(msg))
    else:
        ext = struct.pack("<" + fmt + "HBH", freq, sfn, chtype, len(msg))
    return base + ext + msg


class TestLteDecode(unittest.TestCase):
    def setUp(self):
        self.mod = _load_lte_decode()

    def test_no_pycrate_lte_or_decode_sib_or_localhost_download(self):
        for path in (LTE_DECODE_PATH, LD_TEST_PATH):
            with open(path, "r", encoding="utf-8") as f:
                src = f.read()
            self.assertNotIn("pycrate_lte", src, f"pycrate_lte found in {path}")
            self.assertNotIn("decode_sib", src, f"decode_sib found in {path}")
            self.assertNotIn("127.0.0.1:8099", src, f"localhost download found in {path}")
            self.assertNotIn("urllib.request", src, f"urllib.request found in {path}")
        with open(LD_TEST_PATH, "r", encoding="utf-8") as f:
            ld_src = f.read()
        self.assertIn("import lte_decode", ld_src)
        self.assertNotIn("def decode_once", ld_src)
        self.assertNotIn("def parse_ext", ld_src)

    def test_ensure_pycrate_offline_when_absent(self):
        def _forbid_network(*args, **kwargs):
            raise AssertionError("ensure_pycrate must not open any network socket")

        with mock.patch.dict(sys.modules, {"pycrate_asn1dir": None, "pycrate_asn1dir.RRCLTE": None}):
            with mock.patch.object(socket, "create_connection", side_effect=_forbid_network), \
                 mock.patch.object(socket.socket, "connect", side_effect=_forbid_network):
                self.assertFalse(self.mod.ensure_pycrate())

    def test_ensure_pycrate_true_when_present(self):
        pkg = types.ModuleType("pycrate_asn1dir")
        rrclte = types.ModuleType("pycrate_asn1dir.RRCLTE")
        pkg.RRCLTE = rrclte
        with mock.patch.dict(sys.modules, {"pycrate_asn1dir": pkg, "pycrate_asn1dir.RRCLTE": rrclte}):
            self.assertTrue(self.mod.ensure_pycrate())

    def test_parse_ext_returns_ev_across_header_versions(self):
        msg = b"\x01\x02\x03\x04"
        # ev=0 (2-byte freq, no SIB mask)
        p0 = _make_rrc_ota_payload(0, 208, 2000, 123, 1, msg, sib_mask=False)
        self.assertEqual(self.mod.parse_ext(p0), (0, 208, 2000, 123, 1, msg))

        # ev=8 (4-byte freq, with 4-byte SIB mask)
        p8 = _make_rrc_ota_payload(8, 367, 66786, 456, 2, msg, sib_mask=True)
        self.assertEqual(self.mod.parse_ext(p8), (8, 367, 66786, 456, 2, msg))

        # ev=25 (8-byte base header, 4-byte freq)
        p25 = _make_rrc_ota_payload(25, 101, 5110, 789, 5, msg, sib_mask=False)
        self.assertEqual(self.mod.parse_ext(p25), (25, 101, 5110, 789, 5, msg))

        # Truncated payload returns None
        self.assertIsNone(self.mod.parse_ext(b"\x00\x01"))

    def test_resolve_channel_versioned_tables(self):
        rc = self.mod.resolve_channel
        # v0 (ev < 8, etc.)
        self.assertEqual(rc(0, 1), "BCCH_BCH")
        self.assertEqual(rc(0, 2), "BCCH_DL_SCH")
        self.assertEqual(rc(0, 4), "PCCH")
        self.assertEqual(rc(0, 6), "DL_DCCH")
        self.assertEqual(rc(0, 8), "UL_DCCH")

        # v9 (ev in 9, 12)
        self.assertEqual(rc(9, 8), "BCCH_BCH")
        self.assertEqual(rc(9, 9), "BCCH_DL_SCH")
        self.assertEqual(rc(9, 11), "PCCH")
        self.assertEqual(rc(12, 13), "DL_DCCH")
        self.assertIsNone(rc(9, 1))

        # v14 (ev in 14, 15, 16, 20, 24, 25)
        self.assertEqual(rc(14, 1), "BCCH_BCH")
        self.assertEqual(rc(14, 2), "BCCH_DL_SCH")
        self.assertEqual(rc(14, 5), "PCCH")
        self.assertEqual(rc(25, 7), "DL_DCCH")
        self.assertEqual(rc(25, 8), "UL_CCCH")

        # v19 / v26+
        self.assertEqual(rc(19, 1), "BCCH_BCH")
        self.assertEqual(rc(19, 3), "BCCH_DL_SCH")
        self.assertEqual(rc(26, 7), "PCCH")
        self.assertEqual(rc(30, 9), "DL_DCCH")

        # NB-IoT & offset normalization
        self.assertEqual(rc(14, 45), "BCCH_BCH_NB")
        self.assertEqual(rc(14, 46), "BCCH_DL_SCH_NB")
        self.assertEqual(rc(14, 47), "PCCH_NB")
        self.assertEqual(rc(14, 54), "BCCH_BCH_NB")  # 54 - 9 = 45

        # Ignored / unmapped
        self.assertIsNone(rc(14, 254))
        self.assertIsNone(rc(14, 255))
        self.assertIsNone(rc(14, 0))
        self.assertIsNone(rc(14, 0x99))

    def test_sib1_facts_pycrate_choice_and_bitstring_normalization(self):
        top = {
            "message": (
                "c1",
                (
                    "systemInformationBlockType1",
                    {
                        "cellAccessRelatedInfo": {
                            "plmn-IdentityList": [
                                {
                                    "plmn-Identity": {
                                        "mcc": [3, 1, 0],
                                        "mnc": [4, 1, 0],
                                    },
                                    "cellReservedForOperatorUse": "notReserved",
                                }
                            ],
                            "trackingAreaCode": (0x1234, 16),
                            "cellIdentity": (0x0123456, 28),
                            "cellBarred": "notBarred",
                            "intraFreqReselection": "allowed",
                            "csg-Indication": False,
                        }
                    },
                ),
            )
        }
        facts = self.mod.sib1_facts(top)
        self.assertEqual(
            facts,
            {
                "mcc": "310",
                "mnc": "410",
                "tac": 0x1234,
                "cell_id": 0x0123456,
            },
        )
        # Leading zero preservation in 2-digit MNC
        top["message"][1][1]["cellAccessRelatedInfo"]["plmn-IdentityList"][0]["plmn-Identity"]["mnc"] = [0, 1]
        self.assertEqual(self.mod.sib1_facts(top)["mnc"], "01")

        # Non-SIB1 and invalid inputs return None
        self.assertIsNone(self.mod.sib1_facts({"message": ("c1", ("systemInformation", {}))}))
        self.assertIsNone(self.mod.sib1_facts({}))
        self.assertIsNone(self.mod.sib1_facts(None))

    def test_page_count_pycrate_choice(self):
        pcch_one = {
            "message": (
                "c1",
                (
                    "paging",
                    {
                        "pagingRecordList": [
                            {
                                "ue-Identity": ("s-TMSI", {"mmec": (0x12, 8), "m-TMSI": (0x12345678, 32)}),
                                "cn-Domain": "ps",
                            }
                        ]
                    },
                ),
            )
        }
        self.assertEqual(self.mod.page_count(pcch_one), 1)

        pcch_empty = {"message": ("c1", ("paging", {"systemInfoModification": "true"}))}
        self.assertEqual(self.mod.page_count(pcch_empty), 0)
        self.assertEqual(self.mod.page_count({}), 0)
        self.assertEqual(self.mod.page_count(None), 0)

    def _patch_paths(self, tmpdir):
        ring = os.path.join(tmpdir, "ring")
        os.makedirs(ring, exist_ok=True)
        return {
            "RING": ring,
            "RFDB": os.path.join(tmpdir, "rf.db"),
            "LTE_STATE": os.path.join(tmpdir, "lte_state.json"),
            "STATE_F": os.path.join(tmpdir, "decode_state.json"),
            "CELLS_F": os.path.join(tmpdir, "decoded_cells.json"),
            "MIB_F": os.path.join(tmpdir, "mib_obs.json"),
            "PAGE_F": os.path.join(tmpdir, "paging_obs.json"),
            "PHY_F": os.path.join(tmpdir, "phy_rssi.json"),
        }

    def test_decode_once_blocks_false_mib_on_non_bch_and_unmapped(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._patch_paths(tmp)
            # 3-byte payloads on non-BCH and unmapped channels must NEVER invoke BCCH_BCH_Message
            dl_dcch_rec = _make_dlf_record(
                self.mod.LOG_RRC_OTA,
                _make_rrc_ota_payload(14, 208, 2000, 10, 7, b"\xaa\xbb\xcc"),
            )
            unmapped_rec = _make_dlf_record(
                self.mod.LOG_RRC_OTA,
                _make_rrc_ota_payload(14, 209, 2000, 11, 0x99, b"\xaa\xbb\xcc"),
            )
            dl_sch_rec = _make_dlf_record(
                self.mod.LOG_RRC_OTA,
                _make_rrc_ota_payload(14, 210, 2000, 12, 2, b"\x11\x22\x33\x44"),
            )
            pcch_rec = _make_dlf_record(
                self.mod.LOG_RRC_OTA,
                _make_rrc_ota_payload(14, 210, 2000, 13, 5, b"\x55\x66\x77"),
            )
            with open(os.path.join(paths["RING"], "001.dlf"), "wb") as f:
                f.write(dl_dcch_rec + unmapped_rec + dl_sch_rec + pcch_rec)

            called_classes = []

            def fake_adec(cls_name, b, maxoff=3):
                called_classes.append(cls_name)
                if cls_name == "BCCH_BCH_Message":
                    raise AssertionError("BCCH_BCH_Message must not be called for non-BCH frames")
                if cls_name == "BCCH_DL_SCH_Message":
                    return {
                        "message": (
                            "c1",
                            (
                                "systemInformationBlockType1",
                                {
                                    "cellAccessRelatedInfo": {
                                        "plmn-IdentityList": [
                                            {"plmn-Identity": {"mcc": [3, 1, 0], "mnc": [4, 1, 0]}}
                                        ],
                                        "trackingAreaCode": (0x2222, 16),
                                        "cellIdentity": (0x0ABCDEF, 28),
                                    }
                                },
                            ),
                        )
                    }
                if cls_name == "PCCH_Message":
                    return {
                        "message": (
                            "c1",
                            ("paging", {"pagingRecordList": [{"cn-Domain": "ps"}]}),
                        )
                    }
                return None

            with mock.patch.multiple(self.mod, **paths), \
                 mock.patch.object(self.mod, "_adec", side_effect=fake_adec):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.mod.decode_once()

            summary = json.loads(buf.getvalue().strip())
            self.assertEqual(summary["mibs"], 0)
            self.assertEqual(summary["pages"], 1)
            self.assertEqual(summary["unmapped"], 1)
            self.assertEqual(summary["rrc_parsed"], 4)
            self.assertEqual(called_classes, ["BCCH_DL_SCH_Message", "PCCH_Message"])

            # Zero false MIBs in mib_obs.json or rf.db
            self.assertFalse(os.path.exists(paths["MIB_F"]))
            conn = sqlite3.connect(paths["RFDB"])
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "mib" in tables:
                self.assertEqual(conn.execute("SELECT count(*) FROM mib").fetchone()[0], 0)
            sib1_rows = conn.execute("SELECT pci, earfcn, data FROM sib1").fetchall()
            conn.close()
            self.assertEqual(len(sib1_rows), 1)
            sib1_data = json.loads(sib1_rows[0][2])
            self.assertEqual(sib1_data["mcc"], "310")
            self.assertEqual(sib1_data["mnc"], "410")
            self.assertEqual(sib1_data["tac"], 0x2222)
            self.assertEqual(sib1_data["cell_id"], 0x0ABCDEF)

            # Paging recorded accurately
            with open(paths["PAGE_F"], "r", encoding="utf-8") as f:
                pobs = json.load(f)
            self.assertEqual(pobs["pages"], 1)
            self.assertEqual(pobs["recs"], 1)

            # SIB1 facts preserved on PCI 210 even though PCCH frame followed on same PCI/EARFCN
            with open(paths["CELLS_F"], "r", encoding="utf-8") as f:
                cells = json.load(f)
            by_pci = {c["pci"]: c for c in cells}
            self.assertEqual(by_pci[210]["mcc"], "310")
            self.assertEqual(by_pci[210]["mnc"], "410")
            self.assertEqual(by_pci[210]["tac"], 0x2222)
            self.assertEqual(by_pci[210]["cell_id"], 0x0ABCDEF)
            self.assertTrue(by_pci[209]["ch"].startswith("unmapped:14:0x99"))

    def test_real_pycrate_aper_end_to_end(self):
        if not self.mod.ensure_pycrate():
            self.skipTest("pycrate_asn1dir.RRCLTE not installed in test environment")

        from pycrate_asn1dir import RRCLTE

        sp = RRCLTE.EUTRA_RRC_Definitions()

        # Encode real MIB
        mib_pdu = sp.BCCH_BCH_Message
        mib_pdu.set_val({
            "message": {
                "dl-Bandwidth": "n50",
                "phich-Config": {"phich-Duration": "normal", "phich-Resource": "oneSixth"},
                "systemFrameNumber": (42, 8),
                "schedulingInfoSIB1-BR-r13": 0,
                "systemInfoUnchanged-BR-r15": False,
                "partEARFCN-r17": ("spare", (0, 2)),
                "spare": (0, 1),
            }
        })
        mib_bytes = mib_pdu.to_aper()

        # Encode real SIB1 (PLMN 310-410, TAC 0x1234, cellIdentity 0x0123456)
        sib1_pdu = sp.BCCH_DL_SCH_Message
        sib1_pdu.set_val({
            "message": (
                "c1",
                (
                    "systemInformationBlockType1",
                    {
                        "cellAccessRelatedInfo": {
                            "plmn-IdentityList": [
                                {
                                    "plmn-Identity": {"mcc": [3, 1, 0], "mnc": [4, 1, 0]},
                                    "cellReservedForOperatorUse": "notReserved",
                                }
                            ],
                            "trackingAreaCode": (0x1234, 16),
                            "cellIdentity": (0x0123456, 28),
                            "cellBarred": "notBarred",
                            "intraFreqReselection": "allowed",
                            "csg-Indication": False,
                        },
                        "cellSelectionInfo": {"q-RxLevMin": -60},
                        "freqBandIndicator": 2,
                        "schedulingInfoList": [{"si-Periodicity": "rf16", "sib-MappingInfo": []}],
                        "si-WindowLength": "ms20",
                        "systemInfoValueTag": 0,
                    },
                ),
            )
        })
        sib1_bytes = sib1_pdu.to_aper()

        # Encode real SI (sib3)
        si_pdu = sp.BCCH_DL_SCH_Message
        si_pdu.set_val({
            "message": (
                "c1",
                (
                    "systemInformation",
                    {
                        "criticalExtensions": (
                            "systemInformation-r8",
                            {
                                "sib-TypeAndInfo": [
                                    (
                                        "sib3",
                                        {
                                            "cellReselectionInfoCommon": {"q-Hyst": "dB4"},
                                            "cellReselectionServingFreqInfo": {
                                                "threshServingLow": 2,
                                                "cellReselectionPriority": 4,
                                            },
                                            "intraFreqCellReselectionInfo": {
                                                "q-RxLevMin": -60,
                                                "s-IntraSearch": 10,
                                                "presenceAntennaPort1": True,
                                                "neighCellConfig": (1, 2),
                                                "t-ReselectionEUTRA": 1,
                                            },
                                        },
                                    )
                                ]
                            },
                        )
                    },
                ),
            )
        })
        si_bytes = si_pdu.to_aper()

        # Encode real PCCH (1 paging record)
        pcch_pdu = sp.PCCH_Message
        pcch_pdu.set_val({
            "message": (
                "c1",
                (
                    "paging",
                    {
                        "pagingRecordList": [
                            {
                                "ue-Identity": ("s-TMSI", {"mmec": (0x12, 8), "m-TMSI": (0x12345678, 32)}),
                                "cn-Domain": "ps",
                            }
                        ]
                    },
                ),
            )
        })
        pcch_bytes = pcch_pdu.to_aper()

        # Verify direct helper functions on real APER payloads
        sib1_out = self.mod.dl_sch_facts(sib1_bytes)
        self.assertEqual(sib1_out, {"mcc": "310", "mnc": "410", "tac": 0x1234, "cell_id": 0x0123456})
        self.assertEqual(self.mod.dl_sch_facts(si_bytes), {"si_types": ["sib3"]})
        self.assertEqual(self.mod.page_count(self.mod._adec("PCCH_Message", pcch_bytes, 1)), 1)

        # End-to-end decode_once with real DLF: 1 BCH + 1 SIB1 + 1 SI + 1 PCCH + 1 DL-DCCH(mib_bytes) + 1 unmapped(mib_bytes)
        with tempfile.TemporaryDirectory() as tmp:
            paths = self._patch_paths(tmp)
            records = b"".join([
                _make_dlf_record(self.mod.LOG_RRC_OTA, _make_rrc_ota_payload(14, 208, 2000, 1, 1, mib_bytes)),
                _make_dlf_record(self.mod.LOG_RRC_OTA, _make_rrc_ota_payload(14, 208, 2000, 2, 2, sib1_bytes)),
                _make_dlf_record(self.mod.LOG_RRC_OTA, _make_rrc_ota_payload(14, 208, 2000, 3, 2, si_bytes)),
                _make_dlf_record(self.mod.LOG_RRC_OTA, _make_rrc_ota_payload(14, 208, 2000, 4, 5, pcch_bytes)),
                # Non-BCH and unmapped carrying valid 3-byte MIB bytes must NOT register as MIBs
                _make_dlf_record(self.mod.LOG_RRC_OTA, _make_rrc_ota_payload(14, 208, 2000, 5, 7, mib_bytes)),
                _make_dlf_record(self.mod.LOG_RRC_OTA, _make_rrc_ota_payload(14, 208, 2000, 6, 0x88, mib_bytes)),
            ])
            with open(os.path.join(paths["RING"], "001.dlf"), "wb") as f:
                f.write(records)

            with mock.patch.multiple(self.mod, **paths):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    self.mod.decode_once()

            summary = json.loads(buf.getvalue().strip())
            self.assertEqual(summary["mibs"], 1)
            self.assertEqual(summary["pages"], 1)
            self.assertEqual(summary["unmapped"], 1)
            self.assertEqual(summary["rrc_parsed"], 6)

            with open(paths["MIB_F"], "r", encoding="utf-8") as f:
                mobs = json.load(f)
            self.assertEqual(len(mobs["fps"]), 1)
            self.assertEqual(mobs["last"]["dl_bw"], "n50")

            with open(paths["PAGE_F"], "r", encoding="utf-8") as f:
                pobs = json.load(f)
            self.assertEqual(pobs["pages"], 1)
            self.assertEqual(pobs["recs"], 1)

            conn = sqlite3.connect(paths["RFDB"])
            self.assertEqual(conn.execute("SELECT count(*) FROM mib").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT count(*) FROM paging").fetchone()[0], 1)
            sib1_rows = conn.execute("SELECT data FROM sib1").fetchall()
            conn.close()
            self.assertEqual(len(sib1_rows), 1)
            self.assertEqual(
                json.loads(sib1_rows[0][0]),
                {"mcc": "310", "mnc": "410", "tac": 0x1234, "cell_id": 0x0123456},
            )


if __name__ == "__main__":
    unittest.main()
