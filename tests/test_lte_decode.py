import json
import os
import sqlite3
import struct
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import diag_parsers
import lte_decode


def make_dlf_record(log_type, body, qc_timestamp=0x1000000000):
    """Build a native 12-byte-header Qualcomm DLF log record."""
    total_len = 12 + len(body)
    return struct.pack("<HHQ", total_len, log_type, qc_timestamp) + body


def make_lte_rrc_ota_body(pci, earfcn, chtype=0x2E, msg=b"\x01\x02\x03\x04", ev=14):
    """Build a 0xB0C0 LTE RRC OTA payload compatible with lte_decode.parse_ext()."""
    # ev=14 (<25, >=8): 6-byte prefix (<BBBBH) + <IHBH (10 bytes) + msg
    prefix = struct.pack("<BBBBH", ev, 13, 0, 0, pci)
    ext = struct.pack("<IHBH", earfcn, 100, chtype, len(msg))
    return prefix + ext + msg


def make_phy_rssi_body(rssi_dbm=-85):
    """Build a 0xB112 PHY log payload with signed i8 RSSI at offset 17."""
    buf = bytearray(32)
    buf[lte_decode.PHY_RSSI_OFF] = rssi_dbm & 0xFF
    return bytes(buf)


def make_nr_rrc_v17_body(pdu_type, pci=42, nrarfcn=632628, msg=b"\xAA\xBB\xCC", pkt_ver=17):
    """Build a 0xB821 NR RRC v17+ 31-byte header + payload."""
    hdr = bytearray(31)
    hdr[0] = pkt_ver
    hdr[4] = 15  # RRC release
    hdr[5] = 3   # RRC version
    hdr[6] = 1   # radio bearer ID
    struct.pack_into("<H", hdr, 7, pci)
    struct.pack_into("<I", hdr, 17, nrarfcn)
    hdr[24] = pdu_type
    struct.pack_into("<H", hdr, 29, len(msg))
    return bytes(hdr) + msg


def make_nr_rrc_legacy_body(pdu_type, pci=77, msg=b"\x11\x22", pkt_ver=14):
    """Build a 0xB821 NR RRC legacy (<17) 24-byte header + payload."""
    hdr = bytearray(24)
    hdr[0] = pkt_ver
    struct.pack_into("<H", hdr, 7, pci)
    # pkt_ver=14 -> extra_off=0 -> pdu_type at 16, msg_len at 21..22
    hdr[16] = pdu_type
    struct.pack_into("<H", hdr, 21, len(msg))
    return bytes(hdr) + msg


class TestSib1Facts(unittest.TestCase):
    def test_sib1_facts_dict_style_ts36331(self):
        payload = {
            "message": {
                "c1": {
                    "systemInformationBlockType1": {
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
                            "cellIdentity": (0x1A2B3C4, 28),
                            "cellBarred": "notBarred",
                        }
                    }
                }
            }
        }
        facts = lte_decode.sib1_facts(payload)
        self.assertEqual(
            facts,
            {
                "cell_id": 0x1A2B3C4,
                "tac": 0x1234,
                "mcc": "310",
                "mnc": "410",
            },
        )

    def test_sib1_facts_tuple_style_pycrate_choice(self):
        payload = {
            "message": (
                "c1",
                (
                    "systemInformationBlockType1",
                    {
                        "cellAccessRelatedInfo": {
                            "plmn-IdentityList": [
                                {
                                    "plmn-Identity": {
                                        "mcc": [2, 6, 2],
                                        "mnc": [0, 1],
                                    }
                                }
                            ],
                            "trackingAreaCode": (4096, 16),
                            "cellIdentity": (9876543, 28),
                        }
                    },
                ),
            )
        }
        facts = lte_decode.sib1_facts(payload)
        self.assertEqual(
            facts,
            {
                "cell_id": 9876543,
                "tac": 4096,
                "mcc": "262",
                "mnc": "01",
            },
        )

    def test_sib1_facts_si_message_list_fallback(self):
        payload = {
            "message": (
                "c1",
                (
                    "systemInformation",
                    {
                        "criticalExtensions": (
                            "systemInformation-r8",
                            {
                                "si-MessageList": [
                                    (
                                        "sIB1",
                                        {
                                            "cellAccessRelatedInfo": {
                                                "plmn-IdentityList": [
                                                    {
                                                        "plmn-Identity": {
                                                            "mcc": [3, 1, 1],
                                                            "mnc": [4, 8, 0],
                                                        }
                                                    }
                                                ],
                                                "trackingAreaCode": (0x00FF, 16),
                                                "cellIdentity": (0x00ABCDEF, 28),
                                            }
                                        },
                                    )
                                ]
                            },
                        )
                    },
                ),
            )
        }
        facts = lte_decode.sib1_facts(payload)
        self.assertEqual(
            facts,
            {
                "cell_id": 0x00ABCDEF,
                "tac": 0x00FF,
                "mcc": "311",
                "mnc": "480",
            },
        )

    def test_sib1_facts_zero_bitstring_and_optional_mcc(self):
        payload = {
            "message": {
                "c1": {
                    "systemInformationBlockType1": {
                        "cellAccessRelatedInfo": {
                            "plmn-IdentityList": [{"plmn-Identity": {"mnc": [0, 7]}}],
                            "trackingAreaCode": (0, 16),
                            "cellIdentity": (0, 28),
                        }
                    }
                }
            }
        }
        facts = lte_decode.sib1_facts(payload)
        self.assertEqual(
            facts,
            {"cell_id": 0, "tac": 0, "mcc": None, "mnc": "07"},
        )

    def test_sib1_facts_empty_or_invalid_returns_none(self):
        self.assertIsNone(lte_decode.sib1_facts(None))
        self.assertIsNone(lte_decode.sib1_facts({}))
        self.assertIsNone(
            lte_decode.sib1_facts(
                {
                    "message": {
                        "c1": {
                            "systemInformationBlockType1": {
                                "cellAccessRelatedInfo": {
                                    "plmn-IdentityList": [],
                                }
                            }
                        }
                    }
                }
            )
        )


class TestDecodeOncePipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = self.tmp.name
        self.usb_ring = os.path.join(self.base, "usb_ring")
        self.local_ring = os.path.join(self.base, "ring")
        self.edge = os.path.join(self.base, "edge")
        os.makedirs(self.usb_ring, exist_ok=True)
        os.makedirs(self.edge, exist_ok=True)

        self._orig = {
            "RING": lte_decode.RING,
            "RING_DIRS": lte_decode.RING_DIRS,
            "RFDB": lte_decode.RFDB,
            "LTE_STATE": lte_decode.LTE_STATE,
            "STATE_F": lte_decode.STATE_F,
            "CELLS_F": lte_decode.CELLS_F,
            "PHY_F": lte_decode.PHY_F,
            "MIB_F": lte_decode.MIB_F,
            "PAGE_F": lte_decode.PAGE_F,
            "RF_STATE_F": lte_decode.RF_STATE_F,
        }
        lte_decode.RING = self.local_ring
        lte_decode.RING_DIRS = (self.usb_ring, self.local_ring)
        lte_decode.RFDB = os.path.join(self.base, "rf.db")
        lte_decode.LTE_STATE = os.path.join(self.edge, "lte_state.json")
        lte_decode.STATE_F = os.path.join(self.edge, "decode_state.json")
        lte_decode.CELLS_F = os.path.join(self.edge, "decoded_cells.json")
        lte_decode.PHY_F = os.path.join(self.edge, "phy_rssi.json")
        lte_decode.MIB_F = os.path.join(self.edge, "mib_obs.json")
        lte_decode.PAGE_F = os.path.join(self.edge, "paging_obs.json")
        lte_decode.RF_STATE_F = os.path.join(self.base, "rf_state.json")

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(lte_decode, k, v)
        self.tmp.cleanup()

    def test_usb_ring_only_ingestion_with_missing_local_ring(self):
        # local_ring intentionally does not exist
        dlf_path = os.path.join(self.usb_ring, "cap_usb_01.dlf")
        rrc_rec = make_dlf_record(lte_decode.LOG_RRC_OTA, make_lte_rrc_ota_body(pci=123, earfcn=2050))
        phy_rec = make_dlf_record(lte_decode.LOG_PHY_SERING, make_phy_rssi_body(-82))
        with open(dlf_path, "wb") as fh:
            fh.write(rrc_rec + phy_rec)

        lte_decode.decode_once()

        with open(lte_decode.STATE_F) as fh:
            st = json.load(fh)
        self.assertEqual(st["offsets"].get(dlf_path), len(rrc_rec) + len(phy_rec))
        self.assertIn("qc_offset", st)

        with open(lte_decode.LTE_STATE) as fh:
            ls = json.load(fh)
        self.assertEqual(ls["state"], "DIAG_SIB_LIVE")
        self.assertEqual(len(ls["cells"]), 1)
        self.assertEqual(ls["cells"][0]["pci"], 123)
        self.assertEqual(ls["cells"][0]["earfcn"], 2050)

        con = sqlite3.connect(lte_decode.RFDB)
        try:
            cells_rows = con.execute("SELECT sim, data FROM cells").fetchall()
            phy_rows = con.execute("SELECT rssi FROM phy").fetchall()
            manifest_rows = con.execute("SELECT path, size FROM ring_manifest").fetchall()
        finally:
            con.close()
        self.assertEqual(len(cells_rows), 1)
        self.assertEqual(phy_rows, [(-82,)])
        self.assertEqual(manifest_rows, [(dlf_path, len(rrc_rec) + len(phy_rec))])

    def test_dual_ring_same_filename_no_cursor_collision(self):
        os.makedirs(self.local_ring, exist_ok=True)
        usb_dlf = os.path.join(self.usb_ring, "cap_001.dlf")
        local_dlf = os.path.join(self.local_ring, "cap_001.dlf")

        rec_usb = make_dlf_record(lte_decode.LOG_RRC_OTA, make_lte_rrc_ota_body(pci=101, earfcn=2050))
        rec_local = make_dlf_record(lte_decode.LOG_RRC_OTA, make_lte_rrc_ota_body(pci=202, earfcn=2100))
        with open(usb_dlf, "wb") as fh:
            fh.write(rec_usb)
        with open(local_dlf, "wb") as fh:
            fh.write(rec_local)

        lte_decode.decode_once()

        with open(lte_decode.STATE_F) as fh:
            st = json.load(fh)
        self.assertEqual(st["offsets"][usb_dlf], len(rec_usb))
        self.assertEqual(st["offsets"][local_dlf], len(rec_local))

        with open(lte_decode.CELLS_F) as fh:
            decoded = json.load(fh)
        pcis = {(c["pci"], c["earfcn"]) for c in decoded}
        self.assertEqual(pcis, {(101, 2050), (202, 2100)})

    def test_partial_trailing_dlf_record_does_not_advance_past_eof(self):
        dlf_path = os.path.join(self.usb_ring, "partial.dlf")
        rec1 = make_dlf_record(lte_decode.LOG_RRC_OTA, make_lte_rrc_ota_body(pci=11, earfcn=2050))
        rec2 = make_dlf_record(lte_decode.LOG_RRC_OTA, make_lte_rrc_ota_body(pci=22, earfcn=2050))

        # Write rec1 completely + only the first 16 bytes of rec2 (truncated body)
        partial_bytes = rec1 + rec2[:16]
        with open(dlf_path, "wb") as fh:
            fh.write(partial_bytes)

        lte_decode.decode_once()

        with open(lte_decode.STATE_F) as fh:
            st = json.load(fh)
        saved_off = st["offsets"][dlf_path]
        self.assertEqual(saved_off, len(rec1))
        self.assertLessEqual(saved_off, len(partial_bytes))

        # Complete rec2 and verify resume decodes it cleanly
        with open(dlf_path, "ab") as fh:
            fh.write(rec2[16:])

        lte_decode.decode_once()

        with open(lte_decode.STATE_F) as fh:
            st2 = json.load(fh)
        self.assertEqual(st2["offsets"][dlf_path], len(rec1) + len(rec2))

        with open(lte_decode.CELLS_F) as fh:
            decoded = json.load(fh)
        self.assertEqual({c["pci"] for c in decoded}, {11, 22})

    def test_sim_state_preserved_from_rf_state_and_fallback(self):
        dlf_path = os.path.join(self.usb_ring, "sim_test.dlf")
        rec = make_dlf_record(lte_decode.LOG_RRC_OTA, make_lte_rrc_ota_body(pci=55, earfcn=2050))
        with open(dlf_path, "wb") as fh:
            fh.write(rec)

        # Case 1: rf_state.json reports READY
        with open(lte_decode.RF_STATE_F, "w") as fh:
            json.dump({"sim": "READY"}, fh)

        lte_decode.decode_once()

        with open(lte_decode.LTE_STATE) as fh:
            ls = json.load(fh)
        self.assertEqual(ls["sim"], "READY")

        con = sqlite3.connect(lte_decode.RFDB)
        try:
            sims = [r[0] for r in con.execute("SELECT sim FROM cells").fetchall()]
        finally:
            con.close()
        self.assertEqual(sims, ["READY"])

        # Case 2: rf_state.json removed -> falls back to existing lte_state.json ("READY")
        os.unlink(lte_decode.RF_STATE_F)
        with open(dlf_path, "ab") as fh:
            fh.write(make_dlf_record(lte_decode.LOG_RRC_OTA, make_lte_rrc_ota_body(pci=56, earfcn=2050)))

        lte_decode.decode_once()

        with open(lte_decode.LTE_STATE) as fh:
            ls2 = json.load(fh)
        self.assertEqual(ls2["sim"], "READY")

        # Case 3: neither rf_state.json nor lte_state.json exists -> "UNKNOWN"
        os.unlink(lte_decode.LTE_STATE)
        with open(dlf_path, "ab") as fh:
            fh.write(make_dlf_record(lte_decode.LOG_RRC_OTA, make_lte_rrc_ota_body(pci=57, earfcn=2050)))

        lte_decode.decode_once()

        with open(lte_decode.LTE_STATE) as fh:
            ls3 = json.load(fh)
        self.assertEqual(ls3["sim"], "UNKNOWN")

    def test_multi_rat_and_nas_dispatch(self):
        dlf_path = os.path.join(self.usb_ring, "multi_rat.dlf")

        # 4G LTE NAS frames (4-byte header + NAS PDU)
        nas_esm_in = make_dlf_record(
            diag_parsers.LOG_LTE_NAS_ESM_OTA_IN,
            struct.pack("<BBBB", 1, 13, 0, 1) + bytes([0x52, 0x01, 0xC1, 0x00]),
        )
        nas_esm_out = make_dlf_record(
            diag_parsers.LOG_LTE_NAS_ESM_OTA_OUT,
            struct.pack("<BBBB", 1, 13, 0, 1) + bytes([0x02, 0x01, 0xD0, 0x11]),
        )
        nas_emm_in = make_dlf_record(
            diag_parsers.LOG_LTE_NAS_EMM_OTA_IN,
            struct.pack("<BBBB", 1, 13, 0, 1) + bytes([0x07, 0x55, 0x01]),
        )
        nas_emm_out = make_dlf_record(
            diag_parsers.LOG_LTE_NAS_EMM_OTA_OUT,
            struct.pack("<BBBB", 1, 13, 0, 1) + bytes([0x07, 0x41, 0x02, 0x03]),
        )

        # 2G GSM RR frames (3-byte header <BBB: channel_type, msg_type, length)
        gsm_dl_bcch = make_dlf_record(
            diag_parsers.LOG_GSM_RR_SIGNALING,
            struct.pack("<BBB", 0x80 | 0x01, 0x1B, 5) + b"\x01\x02\x03\x04\x05",
        )
        gsm_ul_sdcch = make_dlf_record(
            diag_parsers.LOG_GSM_RR_SIGNALING,
            struct.pack("<BBB", 0x05, 0x24, 3) + b"\xAA\xBB\xCC",
        )

        # 3G WCDMA RRC frames (4-byte header <BBH: channel_type, radio_bearer, length)
        wcdma_dl_bcch = make_dlf_record(
            diag_parsers.LOG_WCDMA_SIGNALLING,
            struct.pack("<BBH", 4, 0, 4) + b"\x10\x20\x30\x40",
        )
        wcdma_ul_dcch_arfcn = make_dlf_record(
            diag_parsers.LOG_WCDMA_SIGNALLING,
            struct.pack("<BBH", 0x80 | 1, 2, 3) + b"\x00\x00\x00\x00" + b"\xDE\xAD\xBE",
        )
        wcdma_ignored = make_dlf_record(
            diag_parsers.LOG_WCDMA_SIGNALLING,
            struct.pack("<BBH", 0xF0, 0, 2) + b"\x00\x00",
        )

        # 5G NR RRC frames (v17, v26, legacy)
        nr_v17 = make_dlf_record(
            diag_parsers.LOG_NR_RRC_OTA,
            make_nr_rrc_v17_body(pdu_type=0x04, pci=100, msg=b"\x01\x02\x03"),
        )
        nr_v26 = make_dlf_record(
            diag_parsers.LOG_NR_RRC_OTA,
            make_nr_rrc_v17_body(pdu_type=0x07, pci=101, msg=b"\x04\x05", pkt_ver=26),
        )
        nr_legacy = make_dlf_record(
            diag_parsers.LOG_NR_RRC_OTA,
            make_nr_rrc_legacy_body(pdu_type=0x02, pci=77, msg=b"\x06\x07"),
        )

        with open(dlf_path, "wb") as fh:
            fh.write(
                nas_esm_in
                + nas_esm_out
                + nas_emm_in
                + nas_emm_out
                + gsm_dl_bcch
                + gsm_ul_sdcch
                + wcdma_dl_bcch
                + wcdma_ul_dcch_arfcn
                + wcdma_ignored
                + nr_v17
                + nr_v26
                + nr_legacy
            )

        lte_decode.decode_once()

        con = sqlite3.connect(lte_decode.RFDB)
        try:
            rows = con.execute(
                "SELECT log_type, rat, direction, channel, msg_type, payload_len FROM signalling"
            ).fetchall()
        finally:
            con.close()

        self.assertEqual(len(rows), 11)
        self.assertIn((0xB0E2, "LTE_NAS", "DL", "ESM", "ACTIVATE_DEFAULT_EPS_BEARER_REQ", 4), rows)
        self.assertIn((0xB0E3, "LTE_NAS", "UL", "ESM", "PDN_CONNECTIVITY_REQUEST", 4), rows)
        self.assertIn((0xB0EC, "LTE_NAS", "DL", "EMM", "IDENTITY_REQUEST", 3), rows)
        self.assertIn((0xB0ED, "LTE_NAS", "UL", "EMM", "ATTACH_REQUEST", 4), rows)
        self.assertIn((0x512F, "GSM", "DL", "BCCH", "0x1b", 5), rows)
        self.assertIn((0x512F, "GSM", "UL", "SDCCH", "0x24", 3), rows)
        self.assertIn((0x412F, "WCDMA", "DL", "DL_BCCH_BCH", "DL_BCCH_BCH", 4), rows)
        self.assertIn((0x412F, "WCDMA", "UL", "UL_DCCH", "UL_DCCH", 3), rows)
        self.assertIn((0xB821, "NR", "DL", "DL_DCCH", "DL_DCCH", 3), rows)
        self.assertIn((0xB821, "NR", "UL", "UL_CCCH", "UL_CCCH", 2), rows)
        self.assertIn((0xB821, "NR", "DL", "BCCH_DL_SCH", "BCCH_DL_SCH", 2), rows)

        with open(lte_decode.LTE_STATE) as fh:
            ls = json.load(fh)
        self.assertEqual(
            ls["rat_counts"],
            {"LTE_NAS": 4, "GSM": 2, "WCDMA": 2, "NR": 3},
        )
        self.assertEqual(ls["signalling_total"], 11)
        self.assertEqual(len(ls["recent_signalling"]), 11)

        # Appending another GSM frame increments counters cumulatively
        with open(dlf_path, "ab") as fh:
            fh.write(gsm_dl_bcch)

        lte_decode.decode_once()

        with open(lte_decode.LTE_STATE) as fh:
            ls2 = json.load(fh)
        self.assertEqual(ls2["rat_counts"]["GSM"], 3)
        self.assertEqual(ls2["signalling_total"], 12)


if __name__ == "__main__":
    unittest.main()
