#!/usr/bin/env python3
"""Offline, zero-mock unit tests for DLF framing guards, cursor handling, and USB ring ingestion."""

from datetime import datetime
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
import sqlite3
import struct
import sys
import threading

import pytest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
QCSUPER_SRC = os.path.join(DECK_DIR, "lte", "qcsuper", "src")

for path in (DECK_DIR, QCSUPER_SRC):
    if path not in sys.path:
        sys.path.insert(0, path)

from qcsuper.inputs.dlf_read import DlfReader  # noqa: E402
from qcsuper.modules.dlf_dump import DlfDumper  # noqa: E402
import lte_decode  # noqa: E402
import usb_pull  # noqa: E402


QC_EPOCH = datetime(1980, 1, 6).timestamp()


def _qc_timestamp_qword(epoch_seconds=None):
    if epoch_seconds is None:
        epoch_seconds = datetime(2026, 6, 1, 12, 0, 0).timestamp()
    ticks_20ms = int((epoch_seconds - QC_EPOCH) * 50)
    return ticks_20ms << 20


def _make_dlf_record(log_type, payload, log_time=None, declared_len=None):
    if log_time is None:
        log_time = _qc_timestamp_qword()
    if declared_len is None:
        declared_len = 12 + len(payload)
    header = struct.pack("<HHQ", declared_len, log_type, log_time)
    return header, payload


def _make_rrc_ota_payload(pci, earfcn, sfn=12, chtype=lte_decode.CH_BCCH_DLSCH, msg=b"\x01\x02"):
    # ev=9 (>=8, <25): <BBBBH + <IHBH + msg
    prefix = struct.pack("<BBBBH", 9, 10, 1, 0, pci)
    ext = struct.pack("<IHBH", earfcn, sfn, chtype, len(msg))
    return prefix + ext + msg


def _make_phy_sering_payload(rssi_dbm=-85):
    buf = bytearray(32)
    buf[lte_decode.PHY_RSSI_OFF] = rssi_dbm & 0xFF
    return bytes(buf)


def _configure_lte_decode_paths(tmp_path, monkeypatch, ring_dir, usb_ring_dir):
    rfdb = tmp_path / "rf.db"
    state_f = tmp_path / "decode_state.json"
    lte_state = tmp_path / "lte_state.json"
    cells_f = tmp_path / "decoded_cells.json"
    mib_f = tmp_path / "mib_obs.json"
    page_f = tmp_path / "paging_obs.json"
    phy_f = tmp_path / "phy_rssi.json"

    monkeypatch.setattr(lte_decode, "RING", str(ring_dir))
    monkeypatch.setattr(lte_decode, "USB_RING", str(usb_ring_dir))
    monkeypatch.setattr(lte_decode, "RING_DIRS", (str(ring_dir), str(usb_ring_dir)))
    monkeypatch.setattr(lte_decode, "RFDB", str(rfdb))
    monkeypatch.setattr(lte_decode, "STATE_F", str(state_f))
    monkeypatch.setattr(lte_decode, "LTE_STATE", str(lte_state))
    monkeypatch.setattr(lte_decode, "CELLS_F", str(cells_f))
    monkeypatch.setattr(lte_decode, "MIB_F", str(mib_f))
    monkeypatch.setattr(lte_decode, "PAGE_F", str(page_f))
    monkeypatch.setattr(lte_decode, "PHY_F", str(phy_f))
    return {
        "rfdb": rfdb,
        "state_f": state_f,
        "lte_state": lte_state,
        "cells_f": cells_f,
        "phy_f": phy_f,
    }


class _LogCollector:
    def __init__(self):
        self.logs = []

    def on_log(self, log_type, log_payload, log_header, timestamp=0):
        self.logs.append((log_type, log_payload, log_header, timestamp))


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


class _NoContentLengthHeadHandler(_QuietHandler):
    def do_HEAD(self):
        path = self.translate_path(self.path)
        if not os.path.isfile(path):
            self.send_error(404, "File not found")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()


def _start_local_server(directory, handler_cls=_QuietHandler):
    handler = partial(handler_cls, directory=str(directory))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}/"


# ---------------------------------------------------------------------------
# 1. DlfDumper.on_log tests
# ---------------------------------------------------------------------------

def test_dlf_dumper_drops_mismatched_and_short_headers(tmp_path, caplog):
    dlf_path = tmp_path / "dump.dlf"
    valid_hdr, valid_payload = _make_dlf_record(0xB0C0, b"\xaa\xbb\xcc\xdd")
    bad_hdr, bad_payload = _make_dlf_record(0xB0C0, b"\x11\x22", declared_len=99)

    with caplog.at_level(logging.WARNING):
        with open(dlf_path, "wb") as fh:
            dumper = DlfDumper(diag_input=None, dlf_file=fh)
            dumper.on_log(0xB0C0, valid_payload, valid_hdr)
            dumper.on_log(0xB0C0, bad_payload, bad_hdr)
            dumper.on_log(0xB0C0, b"\x00\x01", b"\x10\x00\xc0\xb0")  # 4-byte header
            dumper.on_log(0xB0C0, b"", b"\x05")  # 1-byte header

    raw = dlf_path.read_bytes()
    assert raw == valid_hdr + valid_payload
    assert any("indicating size 99 instead of 14" in rec.message for rec in caplog.records)
    assert any("truncated header" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# 2. DlfReader.read_loop tests
# ---------------------------------------------------------------------------

def test_dlf_reader_clean_eof_dispatches_all_records(tmp_path):
    dlf_path = tmp_path / "valid.dlf"
    hdr1, pay1 = _make_dlf_record(0xB0C0, b"\x01\x02\x03\x04")
    hdr2, pay2 = _make_dlf_record(0xB112, b"")  # valid 0-byte payload (len == 12)
    dlf_path.write_bytes(hdr1 + pay1 + hdr2 + pay2)

    collector = _LogCollector()
    with open(dlf_path, "rb") as fh:
        reader = DlfReader(fh)
        reader.add_module(collector)
        reader.read_loop()

    assert len(collector.logs) == 2
    assert collector.logs[0][0] == 0xB0C0
    assert collector.logs[0][1] == b"\x01\x02\x03\x04"
    assert collector.logs[1][0] == 0xB112
    assert collector.logs[1][1] == b""


def test_dlf_reader_handles_truncated_trailing_header(tmp_path, caplog):
    dlf_path = tmp_path / "trunc_hdr.dlf"
    hdr1, pay1 = _make_dlf_record(0xB0C0, b"\xde\xad\xbe\xef")
    dlf_path.write_bytes(hdr1 + pay1 + b"\x10\x00\xc0\xb0\x01")  # 5-byte partial header

    collector = _LogCollector()
    with caplog.at_level(logging.WARNING):
        with open(dlf_path, "rb") as fh:
            reader = DlfReader(fh)
            reader.add_module(collector)
            reader.read_loop()

    assert len(collector.logs) == 1
    assert collector.logs[0][1] == b"\xde\xad\xbe\xef"
    assert any("Truncated DLF header" in rec.message for rec in caplog.records)


def test_dlf_reader_handles_invalid_record_length_below_12(tmp_path, caplog):
    dlf_path = tmp_path / "bad_len.dlf"
    hdr1, pay1 = _make_dlf_record(0xB0C0, b"\x01\x02")
    bad_hdr, _ = _make_dlf_record(0xB0C0, b"", declared_len=4)
    dlf_path.write_bytes(hdr1 + pay1 + bad_hdr + b"\xff" * 16)

    collector = _LogCollector()
    with caplog.at_level(logging.WARNING):
        with open(dlf_path, "rb") as fh:
            reader = DlfReader(fh)
            reader.add_module(collector)
            reader.read_loop()

    assert len(collector.logs) == 1
    assert any("Invalid DLF record length 4" in rec.message for rec in caplog.records)


def test_dlf_reader_handles_truncated_payload(tmp_path, caplog):
    dlf_path = tmp_path / "trunc_payload.dlf"
    hdr1, pay1 = _make_dlf_record(0xB0C0, b"\xaa\xbb")
    hdr2, _ = _make_dlf_record(0xB0C0, b"\x00" * 20)
    dlf_path.write_bytes(hdr1 + pay1 + hdr2 + b"\x00" * 7)  # only 7 of 20 payload bytes

    collector = _LogCollector()
    with caplog.at_level(logging.WARNING):
        with open(dlf_path, "rb") as fh:
            reader = DlfReader(fh)
            reader.add_module(collector)
            reader.read_loop()

    assert len(collector.logs) == 1
    assert any("Truncated DLF payload" in rec.message for rec in caplog.records)


# ---------------------------------------------------------------------------
# 3. lte_decode.decode_once tests
# ---------------------------------------------------------------------------

def test_lte_decode_partial_trailing_record_preserved_across_two_passes(tmp_path, monkeypatch):
    ring_dir = tmp_path / "ring"
    usb_dir = tmp_path / "usb_ring"
    ring_dir.mkdir()
    paths = _configure_lte_decode_paths(tmp_path, monkeypatch, ring_dir, usb_dir)

    hdr1, pay1 = _make_dlf_record(lte_decode.LOG_RRC_OTA, _make_rrc_ota_payload(pci=101, earfcn=1000))
    hdr2, pay2 = _make_dlf_record(lte_decode.LOG_RRC_OTA, _make_rrc_ota_payload(pci=202, earfcn=2000))
    rec1 = hdr1 + pay1
    rec2 = hdr2 + pay2

    dlf_path = ring_dir / "live.dlf"
    # Pass 1: full rec1 + header and partial body of rec2
    split = len(hdr2) + 5
    dlf_path.write_bytes(rec1 + rec2[:split])

    lte_decode.decode_once()

    st1 = json.loads(paths["state_f"].read_text())
    assert st1["offsets"][str(dlf_path)] == len(rec1)
    assert str(dlf_path) not in st1.get("sha", {})
    cells1 = json.loads(paths["cells_f"].read_text())
    assert {(c["pci"], c["earfcn"]) for c in cells1} == {(101, 1000)}

    # Pass 2: complete rec2 arrives
    with open(dlf_path, "ab") as fh:
        fh.write(rec2[split:])

    lte_decode.decode_once()

    st2 = json.loads(paths["state_f"].read_text())
    assert st2["offsets"][str(dlf_path)] == len(rec1) + len(rec2)
    assert st2["sha"][str(dlf_path)] == len(rec1) + len(rec2)
    cells2 = json.loads(paths["cells_f"].read_text())
    assert {(c["pci"], c["earfcn"]) for c in cells2} == {(101, 1000), (202, 2000)}

    conn = sqlite3.connect(paths["rfdb"])
    rows = conn.execute("SELECT path, size FROM ring_manifest").fetchall()
    conn.close()
    assert rows == [(str(dlf_path), len(rec1) + len(rec2))]


def test_lte_decode_dual_ring_scans_usb_ring_without_filename_collision(tmp_path, monkeypatch):
    ring_dir = tmp_path / "ring"
    usb_dir = tmp_path / "usb_ring"
    ring_dir.mkdir()
    usb_dir.mkdir()
    paths = _configure_lte_decode_paths(tmp_path, monkeypatch, ring_dir, usb_dir)

    h1, p1 = _make_dlf_record(lte_decode.LOG_RRC_OTA, _make_rrc_ota_payload(pci=111, earfcn=1100))
    h2, p2 = _make_dlf_record(lte_decode.LOG_RRC_OTA, _make_rrc_ota_payload(pci=222, earfcn=2200))
    hp, pp = _make_dlf_record(lte_decode.LOG_PHY_SERING, _make_phy_sering_payload(rssi_dbm=-88))

    # Same basename in both rings to verify full-path keying
    ring_file = ring_dir / "cap_0001.dlf"
    usb_file = usb_dir / "cap_0001.dlf"
    ring_file.write_bytes(h1 + p1)
    usb_file.write_bytes(h2 + p2 + hp + pp)

    lte_decode.decode_once()

    st = json.loads(paths["state_f"].read_text())
    assert st["offsets"][str(ring_file)] == len(h1 + p1)
    assert st["offsets"][str(usb_file)] == len(h2 + p2 + hp + pp)
    assert st["sha"][str(ring_file)] == len(h1 + p1)
    assert st["sha"][str(usb_file)] == len(h2 + p2 + hp + pp)
    assert "qc_offset" in st

    cells = json.loads(paths["cells_f"].read_text())
    assert {(c["pci"], c["earfcn"]) for c in cells} == {(111, 1100), (222, 2200)}


def test_lte_decode_missing_ring_dir_still_ingests_usb_ring(tmp_path, monkeypatch):
    missing_ring = tmp_path / "does_not_exist_ring"
    usb_dir = tmp_path / "usb_ring"
    usb_dir.mkdir()
    paths = _configure_lte_decode_paths(tmp_path, monkeypatch, missing_ring, usb_dir)

    h1, p1 = _make_dlf_record(lte_decode.LOG_RRC_OTA, _make_rrc_ota_payload(pci=303, earfcn=3300))
    hp, pp = _make_dlf_record(lte_decode.LOG_PHY_SERING, _make_phy_sering_payload(rssi_dbm=-92))
    usb_file = usb_dir / "usb_only.dlf"
    usb_file.write_bytes(h1 + p1 + hp + pp)

    lte_decode.decode_once()

    st = json.loads(paths["state_f"].read_text())
    assert st["offsets"][str(usb_file)] == len(h1 + p1 + hp + pp)
    assert "qc_offset" in st
    phy_data = json.loads(paths["phy_f"].read_text())
    assert phy_data["last_rssi"] == -92
    cells = json.loads(paths["cells_f"].read_text())
    assert {(c["pci"], c["earfcn"]) for c in cells} == {(303, 3300)}


def test_lte_decode_resets_offset_when_rotated_file_shrinks(tmp_path, monkeypatch):
    ring_dir = tmp_path / "ring"
    usb_dir = tmp_path / "usb_ring"
    ring_dir.mkdir()
    paths = _configure_lte_decode_paths(tmp_path, monkeypatch, ring_dir, usb_dir)

    h1, p1 = _make_dlf_record(lte_decode.LOG_RRC_OTA, _make_rrc_ota_payload(pci=401, earfcn=4100))
    h2, p2 = _make_dlf_record(lte_decode.LOG_RRC_OTA, _make_rrc_ota_payload(pci=402, earfcn=4200))
    dlf_path = ring_dir / "rotated.dlf"
    dlf_path.write_bytes(h1 + p1 + h2 + p2)

    lte_decode.decode_once()
    st1 = json.loads(paths["state_f"].read_text())
    assert st1["offsets"][str(dlf_path)] == len(h1 + p1 + h2 + p2)

    # Simulate rotation: file shrinks and contains a new smaller record
    h3, p3 = _make_dlf_record(lte_decode.LOG_RRC_OTA, _make_rrc_ota_payload(pci=403, earfcn=4300))
    dlf_path.write_bytes(h3 + p3)
    assert len(h3 + p3) < st1["offsets"][str(dlf_path)]

    lte_decode.decode_once()
    st2 = json.loads(paths["state_f"].read_text())
    assert st2["offsets"][str(dlf_path)] == len(h3 + p3)
    cells = json.loads(paths["cells_f"].read_text())
    assert (403, 4300) in {(c["pci"], c["earfcn"]) for c in cells}


# ---------------------------------------------------------------------------
# 4. usb_pull.sync tests
# ---------------------------------------------------------------------------

def test_usb_pull_refreshes_growing_file_and_skips_unchanged(tmp_path, monkeypatch):
    serve_dir = tmp_path / "remote_ring"
    out_dir = tmp_path / "local_usb_ring"
    state_file = tmp_path / "usb_pull_state.json"
    serve_dir.mkdir()

    initial_bytes = b"DLF-INITIAL-RECORD-0001"
    (serve_dir / "cap_01.dlf").write_bytes(initial_bytes)
    (serve_dir / "notes.txt").write_text("ignored")

    httpd, base_url = _start_local_server(serve_dir)
    try:
        monkeypatch.setattr(usb_pull, "BASE", base_url)
        monkeypatch.setattr(usb_pull, "OUT", str(out_dir))
        monkeypatch.setattr(usb_pull, "STATE_F", str(state_file))

        # First sync: pulls cap_01.dlf, creates out_dir lazily
        assert usb_pull.sync() == 1
        assert (out_dir / "cap_01.dlf").read_bytes() == initial_bytes
        assert not (out_dir / "notes.txt").exists()

        # Second sync with unchanged file: skips via HEAD Content-Length check
        assert usb_pull.sync() == 0

        # Remote file grows: third sync must re-pull updated contents
        grown_bytes = initial_bytes + b"-APPENDED-RECORD-0002"
        (serve_dir / "cap_01.dlf").write_bytes(grown_bytes)
        assert usb_pull.sync() == 1
        assert (out_dir / "cap_01.dlf").read_bytes() == grown_bytes

        state = json.loads(state_file.read_text())
        assert state["pulled"] == 1
        assert state["files"] == 1
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_usb_pull_falls_back_to_get_when_head_omits_content_length(tmp_path, monkeypatch):
    serve_dir = tmp_path / "remote_no_cl"
    out_dir = tmp_path / "local_no_cl"
    state_file = tmp_path / "usb_pull_state.json"
    serve_dir.mkdir()

    v1 = b"DLF-V1"
    (serve_dir / "stream.dlf").write_bytes(v1)

    httpd, base_url = _start_local_server(serve_dir, handler_cls=_NoContentLengthHeadHandler)
    try:
        monkeypatch.setattr(usb_pull, "BASE", base_url)
        monkeypatch.setattr(usb_pull, "OUT", str(out_dir))
        monkeypatch.setattr(usb_pull, "STATE_F", str(state_file))

        assert usb_pull.sync() == 1
        assert (out_dir / "stream.dlf").read_bytes() == v1

        v2 = b"DLF-V1-PLUS-MORE"
        (serve_dir / "stream.dlf").write_bytes(v2)
        assert usb_pull.sync() == 1
        assert (out_dir / "stream.dlf").read_bytes() == v2
    finally:
        httpd.shutdown()
        httpd.server_close()
