import json
import sqlite3
import struct
import sys
from pathlib import Path

DECK_DIR = str(Path(__file__).resolve().parent.parent / "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import lte_decode  # noqa: E402


def _make_rrc_ota_record(pci, earfcn, msg_bytes, qc_ts_raw=1 << 20):
    """Build a synthetic 0xB0C0 DLF frame parseable by lte_decode.parse_ext."""
    # ext header v1: <BBBBH (6B) + <HHBH (7B) + msg
    ext_hdr = struct.pack("<BBBBH", 1, 10, 0, 0, pci)
    sub_hdr = struct.pack("<HHBH", earfcn, 100, lte_decode.CH_BCCH_BCH, len(msg_bytes))
    body = ext_hdr + sub_hdr + msg_bytes
    dlf_hdr = struct.pack("<HHQ", 12 + len(body), lte_decode.LOG_RRC_OTA, qc_ts_raw)
    return dlf_hdr + body


def test_resolve_sim_state_preserves_existing_and_sidecar(tmp_path):
    missing_side = str(tmp_path / "missing_rf_state.json")
    assert lte_decode.resolve_sim_state({"sim": "READY"}, side_path=missing_side) == "READY"
    assert lte_decode.resolve_sim_state({}, side_path=missing_side) == "ABSENT"

    side = tmp_path / "rf_state.json"
    side.write_text(json.dumps({"sim": "READY"}))
    assert lte_decode.resolve_sim_state({"sim": "ABSENT"}, side_path=str(side)) == "READY"


def test_decode_once_preserves_sim_ready_and_tags_mib_per_cell(tmp_path, monkeypatch):
    ring = tmp_path / "ring"
    ring.mkdir()
    rfdb = tmp_path / "rf.db"
    lte_state = tmp_path / "lte_state.json"
    decode_state = tmp_path / "decode_state.json"
    cells_f = tmp_path / "decoded_cells.json"
    mib_f = tmp_path / "mib_obs.json"
    page_f = tmp_path / "paging_obs.json"
    phy_f = tmp_path / "phy_rssi.json"
    side_f = tmp_path / "rf_state.json"

    # Pre-populate lte_state.json as written by lte_watch with sim=READY
    lte_state.write_text(json.dumps({"status": "CAPTURE_ARMED", "sim": "READY", "bytes": 4096}))

    # Write a DLF file containing two distinct PCIs with distinct MIB payloads
    dlf_path = ring / "cap_test.dlf"
    rec1 = _make_rrc_ota_record(101, 2000, b"MIB_A")
    rec2 = _make_rrc_ota_record(202, 2100, b"MIB_B")
    dlf_path.write_bytes(rec1 + rec2)

    # Stub _adec so tests run offline without pycrate installed
    def fake_adec(cls_name, msg, maxoff=3):
        if cls_name == "BCCH_BCH_Message":
            if msg == b"MIB_A":
                return {"message": {"dl-Bandwidth": "n50", "phich-Config": {"phich-Resource": "one"}}}
            if msg == b"MIB_B":
                return {"message": {"dl-Bandwidth": "n100", "phich-Config": {"phich-Resource": "half"}}}
        return None

    monkeypatch.setattr(lte_decode, "RING", str(ring))
    monkeypatch.setattr(lte_decode, "RFDB", str(rfdb))
    monkeypatch.setattr(lte_decode, "LTE_STATE", str(lte_state))
    monkeypatch.setattr(lte_decode, "SIDE", str(side_f))
    monkeypatch.setattr(lte_decode, "STATE_F", str(decode_state))
    monkeypatch.setattr(lte_decode, "CELLS_F", str(cells_f))
    monkeypatch.setattr(lte_decode, "MIB_F", str(mib_f))
    monkeypatch.setattr(lte_decode, "PAGE_F", str(page_f))
    monkeypatch.setattr(lte_decode, "PHY_F", str(phy_f))
    monkeypatch.setattr(lte_decode, "_adec", fake_adec)

    lte_decode.decode_once()

    # 1. lte_state.json must preserve sim="READY"
    ls_after = json.loads(lte_state.read_text())
    assert ls_after["sim"] == "READY"
    assert ls_after["state"] == "DIAG_SIB_LIVE"
    assert len(ls_after["cells"]) == 2

    # 2. rf.db cells table must record sim="READY", never "ABSENT"
    con = sqlite3.connect(str(rfdb))
    rows = con.execute("SELECT sim, data FROM cells").fetchall()
    con.close()
    assert len(rows) == 1
    assert rows[0][0] == "READY"

    # 3. mib_obs.json must tag each MIB with (pci, earfcn) and populate by_pci
    mob = json.loads(mib_f.read_text())
    assert mob["last"]["pci"] == 202
    assert mob["last"]["earfcn"] == 2100
    assert mob["by_pci"]["101"]["dl_bw"] == "n50"
    assert mob["by_pci"]["101"]["earfcn"] == 2000
    assert mob["by_pci"]["202"]["dl_bw"] == "n100"
    assert mob["by_pci"]["202"]["earfcn"] == 2100

    # 4. decoded_cells.json must attach each cell's own MIB, not overwrite all cells with last MIB
    dec_cells = {c["pci"]: c for c in json.loads(cells_f.read_text())}
    assert dec_cells[101]["mib"]["dl_bw"] == "n50"
    assert dec_cells[202]["mib"]["dl_bw"] == "n100"
