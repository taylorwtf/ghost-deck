#!/usr/bin/env python3
"""Unit tests for deck/lte_decode.py using synthetic DLF records and mocked _adec."""

import io
import json
import os
import shutil
import sqlite3
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import lte_decode  # noqa: E402


def _make_dlf_record(log_type, body, qc_q=0):
    ln = 12 + len(body)
    return struct.pack("<HHQ", ln, log_type, qc_q) + body


def _make_rrc_ext_payload(ev, pci, earfcn, sfn, chtype, msg, pad4=False):
    if ev >= 25:
        prefix = struct.pack("<BBBHBH", ev, 1, 0, 0, 0, pci)
    else:
        prefix = struct.pack("<BBBBH", ev, 1, 0, 0, pci)
    fmt = "H" if ev < 8 else "I"
    if pad4:
        hdr = struct.pack("<" + fmt + "HB4xH", earfcn, sfn, chtype, len(msg))
    else:
        hdr = struct.pack("<" + fmt + "HBH", earfcn, sfn, chtype, len(msg))
    return prefix + hdr + msg


class TestLteDecodeHelpers(unittest.TestCase):
    def test_qc_ts_epoch_and_fractional(self):
        self.assertEqual(lte_decode.qc_ts(0), lte_decode.QC_EPOCH)
        q = (50 << 20) | 0x80000  # 1.0s + 0.5s
        self.assertAlmostEqual(lte_decode.qc_ts(q), lte_decode.QC_EPOCH + 1.5, places=6)

    def test_parse_ext_versions_and_padding(self):
        msg = b"\xaa\xbb\xcc\xdd"
        # ev < 8 (16-bit earfcn)
        p_v4 = _make_rrc_ext_payload(4, 123, 1650, 42, lte_decode.CH_BCCH_BCH, msg)
        self.assertEqual(lte_decode.parse_ext(p_v4), (123, 1650, 42, lte_decode.CH_BCCH_BCH, msg))

        # 8 <= ev < 25 (32-bit earfcn)
        p_v10 = _make_rrc_ext_payload(10, 200, 65536, 100, lte_decode.CH_BCCH_DLSCH, msg)
        self.assertEqual(lte_decode.parse_ext(p_v10), (200, 65536, 100, lte_decode.CH_BCCH_DLSCH, msg))

        # ev >= 25 (8-byte prefix)
        p_v25 = _make_rrc_ext_payload(25, 305, 2100, 7, lte_decode.CH_PCCH, msg)
        self.assertEqual(lte_decode.parse_ext(p_v25), (305, 2100, 7, lte_decode.CH_PCCH, msg))

        # 4-byte padded header variant
        p_pad = _make_rrc_ext_payload(10, 404, 2300, 9, lte_decode.CH_BCCH_DLSCH, msg, pad4=True)
        self.assertEqual(lte_decode.parse_ext(p_pad), (404, 2300, 9, lte_decode.CH_BCCH_DLSCH, msg))

    def test_parse_ext_rejects_short_payloads(self):
        self.assertIsNone(lte_decode.parse_ext(b"\x01\x02"))
        self.assertIsNone(lte_decode.parse_ext(struct.pack("<BBBBH", 25, 0, 0, 0, 1)))
        self.assertIsNone(lte_decode.parse_ext(struct.pack("<BBBBH", 10, 0, 0, 0, 1) + b"\x00\x01"))

    def test_mib_facts_valid_and_invalid(self):
        val = {
            "message": {
                "dl-Bandwidth": "n50",
                "phich-Config": {"phich-Resource": "oneSixth"},
                "schedulingInfoSIB1-BR-r13": 0,
                "systemInfoUnchanged-BR-r15": False,
                "partEARFCN-r17": ("earfcn-LSB", 3),
            }
        }
        facts = lte_decode.mib_facts(val)
        self.assertEqual(
            facts,
            {
                "dl_bw": "n50",
                "phich": "oneSixth",
                "sched_br": 0,
                "siunchanged": False,
                "part_earfcn": "3",
            },
        )
        self.assertIsNone(lte_decode.mib_facts({}))

    def test_page_count_variants(self):
        # Tuple-based message structure
        v1 = {"message": ("c1", ("paging", {"paging-RecordList": [{}, {}, {}]}))}
        self.assertEqual(lte_decode.page_count(v1), 3)

        # Dict c1 with nonCriticalExtension
        v2 = {"message": {"c1": ("paging", {"nonCriticalExtension": {"paging-RecordList": [{}, {}]}})}}
        self.assertEqual(lte_decode.page_count(v2), 2)

        # Invalid/empty
        self.assertEqual(lte_decode.page_count({}), 0)
        self.assertEqual(lte_decode.page_count({"message": {}}), 0)

    def test_sib1_facts_direct_and_nested(self):
        direct = {
            "message": {
                "c1": {
                    "systemInformationBlockType1": {
                        "criticalExtensions": {
                            "systemInformationBlockType1": {
                                "cellIdentity": "0x12345",
                                "trackingAreaCode": "0x00ff",
                                "cellAccessRelatedInfo": {
                                    "plmn-Identity": {
                                        "plmn-IdentityList": [{"mcc": [3, 1, 0], "mnc": [4, 1, 0]}]
                                    }
                                },
                            }
                        }
                    }
                }
            }
        }
        self.assertEqual(
            lte_decode.sib1_facts(direct),
            {"cell_id": "0x12345", "tac": "0x00ff", "mcc": [3, 1, 0], "mnc": [4, 1, 0]},
        )

        nested = {
            "message": {
                "c1": {
                    "systemInformation": {
                        "criticalExtensions": {
                            "c1": {
                                "systemInformation-r8": {
                                    "si-MessageList": [
                                        {
                                            "sIB1": {
                                                "cellIdentity": "0x99",
                                                "trackingAreaCode": "0x10",
                                                "plmn-Identity": {
                                                    "plmn-IdentityList": [{"mcc": [2, 0, 8], "mnc": [0, 1]}]
                                                },
                                            }
                                        }
                                    ]
                                }
                            }
                        }
                    }
                }
            }
        }
        self.assertEqual(
            lte_decode.sib1_facts(nested),
            {"cell_id": "0x99", "tac": "0x10", "mcc": [2, 0, 8], "mnc": [0, 1]},
        )
        self.assertIsNone(lte_decode.sib1_facts({"message": {}}))


class TestLteDecodeOnce(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="test_lte_decode_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)

        self._orig = {
            "RING": lte_decode.RING,
            "RFDB": lte_decode.RFDB,
            "LTE_STATE": lte_decode.LTE_STATE,
            "STATE_F": lte_decode.STATE_F,
            "CELLS_F": lte_decode.CELLS_F,
            "MIB_F": lte_decode.MIB_F,
            "PAGE_F": lte_decode.PAGE_F,
            "PHY_F": lte_decode.PHY_F,
        }
        lte_decode.RING = self.ring_dir
        lte_decode.RFDB = os.path.join(self.tmpdir, "rf.db")
        lte_decode.LTE_STATE = os.path.join(self.tmpdir, "lte_state.json")
        lte_decode.STATE_F = os.path.join(self.tmpdir, "decode_state.json")
        lte_decode.CELLS_F = os.path.join(self.tmpdir, "decoded_cells.json")
        lte_decode.MIB_F = os.path.join(self.tmpdir, "mib_obs.json")
        lte_decode.PAGE_F = os.path.join(self.tmpdir, "paging_obs.json")
        lte_decode.PHY_F = os.path.join(self.tmpdir, "phy_rssi.json")

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(lte_decode, k, v)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_decode_once_processes_phy_mib_paging_sib1_and_preserves_lte_state(self):
        # Pre-seed lte_state.json with lte_watch fields that must not be clobbered
        with open(lte_decode.LTE_STATE, "w", encoding="utf-8") as fh:
            json.dump({"status": "CAPTURE_STANDBY_NO_SIM", "bytes": 4096, "ring_bytes": 1024}, fh)

        phy_body = bytearray(24)
        phy_body[lte_decode.PHY_RSSI_OFF] = (-92) & 0xFF
        rec_phy = _make_dlf_record(lte_decode.LOG_PHY_SERING, bytes(phy_body), qc_q=(100 << 20))

        mib_msg = b"MIB_PAYLOAD"
        pcch_msg = b"PCCH_PAYLOAD"
        sib1_msg = b"SIB1_PAYLOAD"

        rec_mib = _make_dlf_record(
            lte_decode.LOG_RRC_OTA,
            _make_rrc_ext_payload(10, 101, 2100, 12, lte_decode.CH_BCCH_BCH, mib_msg),
            qc_q=(150 << 20),
        )
        rec_pcch_v9 = _make_dlf_record(lte_decode.LOG_PCCH_V9, pcch_msg, qc_q=(160 << 20))
        rec_sib1 = _make_dlf_record(
            lte_decode.LOG_RRC_OTA,
            _make_rrc_ext_payload(10, 101, 2100, 14, lte_decode.CH_BCCH_DLSCH, sib1_msg),
            qc_q=(170 << 20),
        )

        dlf_path = os.path.join(self.ring_dir, "cap_001.dlf")
        with open(dlf_path, "wb") as fh:
            fh.write(rec_phy + rec_mib + rec_pcch_v9 + rec_sib1)

        def fake_adec(cls_name, b, maxoff=3):
            if cls_name == "BCCH_BCH_Message" and b == mib_msg:
                return {
                    "message": {
                        "dl-Bandwidth": "n100",
                        "phich-Config": {"phich-Resource": "half"},
                        "partEARFCN-r17": 5,
                    }
                }
            if cls_name == "PCCH_Message" and b == pcch_msg:
                return {"message": ("c1", ("paging", {"paging-RecordList": [{}, {}]}))}
            if cls_name == "BCCH_DL_SCH_Message" and b == sib1_msg:
                return {
                    "message": {
                        "c1": {
                            "systemInformationBlockType1": {
                                "criticalExtensions": {
                                    "systemInformationBlockType1": {
                                        "cellIdentity": "0x555",
                                        "trackingAreaCode": "0x20",
                                        "cellAccessRelatedInfo": {
                                            "plmn-Identity": {
                                                "plmn-IdentityList": [{"mcc": [3, 1, 0], "mnc": [2, 6, 0]}]
                                            }
                                        },
                                    }
                                }
                            }
                        }
                    }
                }
            return None

        buf = io.StringIO()
        with mock.patch.object(lte_decode, "_adec", side_effect=fake_adec), redirect_stdout(buf):
            lte_decode.decode_once()

        summary = json.loads(buf.getvalue().strip())
        self.assertEqual(summary["rrc_parsed"], 2)
        self.assertEqual(summary["cells"], 1)
        self.assertEqual(summary["mibs"], 1)
        self.assertEqual(summary["pages"], 1)

        # Verify sidecar JSON outputs
        with open(lte_decode.PHY_F, encoding="utf-8") as fh:
            phy_json = json.load(fh)
        self.assertEqual(phy_json["last_rssi"], -92)

        with open(lte_decode.MIB_F, encoding="utf-8") as fh:
            mib_json = json.load(fh)
        self.assertEqual(mib_json["last"]["dl_bw"], "n100")

        with open(lte_decode.PAGE_F, encoding="utf-8") as fh:
            page_json = json.load(fh)
        self.assertEqual(page_json["pages"], 1)
        self.assertEqual(page_json["recs"], 2)

        with open(lte_decode.LTE_STATE, encoding="utf-8") as fh:
            lte_state = json.load(fh)
        self.assertEqual(lte_state["status"], "CAPTURE_STANDBY_NO_SIM")
        self.assertEqual(lte_state["bytes"], 4096)
        self.assertEqual(lte_state["state"], "DIAG_SIB_LIVE")
        self.assertEqual(len(lte_state["cells"]), 1)
        self.assertEqual(lte_state["cells"][0]["pci"], 101)
        self.assertEqual(lte_state["cells"][0]["cell_id"], "0x555")

        # Verify SQLite tables written
        conn = sqlite3.connect(lte_decode.RFDB)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM phy").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mib").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM paging").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sib1").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ring_manifest").fetchone()[0], 1)
        finally:
            conn.close()

        # Second pass with no new bytes keeps offset and preserves prior lte_state
        buf2 = io.StringIO()
        with mock.patch.object(lte_decode, "_adec", side_effect=fake_adec), redirect_stdout(buf2):
            lte_decode.decode_once()
        summary2 = json.loads(buf2.getvalue().strip())
        self.assertEqual(summary2["rrc_parsed"], 0)
        with open(lte_decode.LTE_STATE, encoding="utf-8") as fh:
            lte_state2 = json.load(fh)
        self.assertEqual(lte_state2["state"], "DIAG_SIB_LIVE")


if __name__ == "__main__":
    unittest.main()
