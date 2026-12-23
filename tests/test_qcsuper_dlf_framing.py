"""Unit tests for QCSuper DLF record length bounds and DIAG_LOG_F framing."""

import importlib
import io
import os
import struct
import sys
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QCSUPER_SRC_DIR = os.path.join(REPO_ROOT, "deck", "lte", "qcsuper", "src")


def _missing_pycrate_stubs():
    """Return minimal pycrate stubs when pycrate is absent in the test env."""
    stubs = {}
    try:
        importlib.import_module("pycrate_core.utils")
        importlib.import_module("pycrate_asn1dir.RRC3G")
        return stubs
    except ImportError:
        pass

    pycrate_core = types.ModuleType("pycrate_core")
    pycrate_core_utils = types.ModuleType("pycrate_core.utils")
    pycrate_core_utils.pack_val = lambda *args, **kwargs: b""
    pycrate_core_utils.TYPE_UINT = 0

    class _DummyElem:
        def __getattr__(self, _name):
            return object()

    rrc3g = types.ModuleType("pycrate_asn1dir.RRC3G")
    rrc3g.ASN1Obj = type("ASN1Obj", (), {"_SILENT": True})
    rrc3g.InformationElements = _DummyElem()
    rrc3g.Class_definitions = _DummyElem()

    pycrate_asn1dir = types.ModuleType("pycrate_asn1dir")
    pycrate_asn1dir.RRC3G = rrc3g

    stubs["pycrate_core"] = pycrate_core
    stubs["pycrate_core.utils"] = pycrate_core_utils
    stubs["pycrate_asn1dir"] = pycrate_asn1dir
    stubs["pycrate_asn1dir.RRC3G"] = rrc3g
    return stubs


def _pack_dlf_header(length, log_type=0xB0C0, qc_time=0):
    return struct.pack("<HHQ", length, log_type, qc_time)


def _pack_dlf_record(log_type=0xB0C0, payload=b"\x01\x02\x03\x04", qc_time=0):
    header = _pack_dlf_header(12 + len(payload), log_type, qc_time)
    return header, payload, header + payload


class _RecordingStream(io.BytesIO):
    """BytesIO that records all requested read sizes."""

    def __init__(self, initial_bytes=b""):
        super().__init__(initial_bytes)
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return super().read(size)


class TestQCSuperDlfFraming(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._pycrate_stubs = _missing_pycrate_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._pycrate_stubs)
        cls._patcher.start()

        cls.base_input_mod = importlib.import_module("qcsuper.inputs._base_input")
        cls.dlf_dump_mod = importlib.import_module("qcsuper.modules.dlf_dump")
        cls.dlf_read_mod = importlib.import_module("qcsuper.inputs.dlf_read")
        cls.messages_mod = importlib.import_module("qcsuper.protocol.messages")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    # --- DlfDumper tests ---

    def test_dlf_dumper_writes_valid_record_and_empty_12_byte_record(self):
        buf = io.BytesIO()
        dumper = self.dlf_dump_mod.DlfDumper(None, buf)

        hdr1, pay1, raw1 = _pack_dlf_record(0xB0C0, b"\xaa\xbb\xcc\xdd")
        hdr2, pay2, raw2 = _pack_dlf_record(0xB112, b"")

        with mock.patch.object(self.dlf_dump_mod, "warning") as warn_mock:
            dumper.on_log(0xB0C0, pay1, hdr1)
            dumper.on_log(0xB112, pay2, hdr2)

        warn_mock.assert_not_called()
        self.assertEqual(buf.getvalue(), raw1 + raw2)

    def test_dlf_dumper_skips_size_mismatched_records(self):
        for claimed_len, payload in (
            (20, b"\x01\x02\x03\x04"),  # claimed > actual (16)
            (14, b"\x01\x02\x03\x04"),  # claimed < actual (16)
            (8, b""),  # claimed < 12
        ):
            with self.subTest(claimed_len=claimed_len, payload_len=len(payload)):
                buf = io.BytesIO()
                dumper = self.dlf_dump_mod.DlfDumper(None, buf)
                bad_hdr = _pack_dlf_header(claimed_len, 0xB0C0)

                with mock.patch.object(self.dlf_dump_mod, "warning") as warn_mock:
                    dumper.on_log(0xB0C0, payload, bad_hdr)

                warn_mock.assert_called_once()
                self.assertEqual(buf.getvalue(), b"")

    def test_dlf_dumper_skips_invalid_header_lengths_without_struct_error(self):
        for bad_hdr in (b"", b"\x10", b"\x10\x00" + b"\x00" * 9, b"\x0e\x00" + b"\x00" * 12):
            with self.subTest(header_len=len(bad_hdr)):
                buf = io.BytesIO()
                dumper = self.dlf_dump_mod.DlfDumper(None, buf)

                with mock.patch.object(self.dlf_dump_mod, "warning") as warn_mock:
                    dumper.on_log(0xB0C0, b"", bad_hdr)

                warn_mock.assert_called_once()
                self.assertEqual(buf.getvalue(), b"")

    def test_dlf_dumper_preserves_stream_alignment_around_mismatched_record(self):
        buf = io.BytesIO()
        dumper = self.dlf_dump_mod.DlfDumper(None, buf)

        hdr1, pay1, raw1 = _pack_dlf_record(0xB0C0, b"\x11\x22")
        bad_hdr = _pack_dlf_header(99, 0xB0C0)
        hdr2, pay2, raw2 = _pack_dlf_record(0xB112, b"\x33\x44\x55")

        with mock.patch.object(self.dlf_dump_mod, "warning") as warn_mock:
            dumper.on_log(0xB0C0, pay1, hdr1)
            dumper.on_log(0xB0C0, b"\xff", bad_hdr)
            dumper.on_log(0xB112, pay2, hdr2)

        warn_mock.assert_called_once()
        self.assertEqual(buf.getvalue(), raw1 + raw2)

    # --- DlfReader tests ---

    def test_dlf_reader_clean_eof_exits_without_warning_and_accepts_empty_payload(self):
        _, _, raw1 = _pack_dlf_record(0xB0C0, b"\xde\xad\xbe\xef")
        _, _, raw2 = _pack_dlf_record(0xB112, b"")  # valid 12-byte record
        reader = self.dlf_read_mod.DlfReader(io.BytesIO(raw1 + raw2))

        dispatched = []
        reader.dispatch_diag_log = lambda lt, data, hdr, ts: dispatched.append(
            (lt, data, hdr)
        )

        with mock.patch.object(self.dlf_read_mod, "warning") as warn_mock:
            with self.assertRaises(SystemExit) as cm:
                reader.read_loop()

        self.assertEqual(cm.exception.code, 0)
        warn_mock.assert_not_called()
        self.assertEqual(len(dispatched), 2)
        self.assertEqual(dispatched[0][:2], (0xB0C0, b"\xde\xad\xbe\xef"))
        self.assertEqual(dispatched[1][:2], (0xB112, b""))

    def test_dlf_reader_stops_with_warning_on_truncated_header(self):
        _, _, valid_raw = _pack_dlf_record(0xB0C0, b"\x01\x02")
        for trailing_len in (1, 5, 11):
            with self.subTest(trailing_len=trailing_len):
                stream = io.BytesIO(valid_raw + b"\xaa" * trailing_len)
                reader = self.dlf_read_mod.DlfReader(stream)
                dispatched = []
                reader.dispatch_diag_log = lambda lt, data, hdr, ts: dispatched.append(
                    (lt, data, hdr)
                )

                with mock.patch.object(self.dlf_read_mod, "warning") as warn_mock:
                    reader.read_loop()

                warn_mock.assert_called_once()
                self.assertEqual(len(dispatched), 1)
                self.assertEqual(dispatched[0][:2], (0xB0C0, b"\x01\x02"))

    def test_dlf_reader_stops_with_warning_on_log_length_below_12(self):
        for bad_len in (0, 4, 11):
            with self.subTest(bad_len=bad_len):
                bad_hdr = _pack_dlf_header(bad_len, 0xB0C0)
                stream = _RecordingStream(bad_hdr + b"\x55" * 32)
                reader = self.dlf_read_mod.DlfReader(stream)
                dispatched = []
                reader.dispatch_diag_log = lambda lt, data, hdr, ts: dispatched.append(
                    (lt, data, hdr)
                )

                with mock.patch.object(self.dlf_read_mod, "warning") as warn_mock:
                    reader.read_loop()

                warn_mock.assert_called_once()
                self.assertEqual(dispatched, [])
                self.assertTrue(
                    all(sz >= 0 for sz in stream.read_sizes),
                    f"Negative read size requested: {stream.read_sizes}",
                )

    def test_dlf_reader_stops_with_warning_on_truncated_payload(self):
        _, _, valid_raw = _pack_dlf_record(0xB0C0, b"\xaa\xbb")
        truncated_hdr = _pack_dlf_header(20, 0xB112)  # expects 8 payload bytes
        truncated_body = b"\x01\x02\x03"  # only 3 bytes present

        reader = self.dlf_read_mod.DlfReader(
            io.BytesIO(valid_raw + truncated_hdr + truncated_body)
        )
        dispatched = []
        reader.dispatch_diag_log = lambda lt, data, hdr, ts: dispatched.append(
            (lt, data, hdr)
        )

        with mock.patch.object(self.dlf_read_mod, "warning") as warn_mock:
            reader.read_loop()

        warn_mock.assert_called_once()
        self.assertEqual(len(dispatched), 1)
        self.assertEqual(dispatched[0][:2], (0xB0C0, b"\xaa\xbb"))

    def test_dlf_reader_utc_timestamps_match_lte_decode_qc_ts_and_leap_override(self):
        deck_dir = os.path.join(REPO_ROOT, "deck")
        if deck_dir not in sys.path:
            sys.path.insert(0, deck_dir)
        lte_decode = importlib.import_module("lte_decode")

        # 2024-06-01T00:00:00Z approx in Qualcomm DIAG QWORD format (20ms ticks + 20-bit mantissa)
        sample_qwords = [
            (70000000000 << 20) | 0x00000,
            (70000000012 << 20) | 0x80000,
            (70000000050 << 20) | 0xF1234,
        ]

        # 1) Default 18-second GPS-UTC leap-second subtraction
        env_clean = {
            k: v
            for k, v in os.environ.items()
            if k != "DECK_GPS_UTC_LEAP_SECONDS"
        }
        with mock.patch.dict(os.environ, env_clean, clear=True):
            raw_stream = b"".join(
                _pack_dlf_record(0xB0C0, b"\x01\x02", qc_time=q)[2]
                for q in sample_qwords
            )
            reader = self.dlf_read_mod.DlfReader(io.BytesIO(raw_stream))
            timestamps = []
            reader.dispatch_diag_log = lambda lt, data, hdr, ts: timestamps.append(ts)
            with self.assertRaises(SystemExit) as cm:
                reader.read_loop()
            self.assertEqual(cm.exception.code, 0)

            self.assertEqual(len(timestamps), len(sample_qwords))
            for q, ts in zip(sample_qwords, timestamps):
                expected = lte_decode.qc_ts(q)
                self.assertLess(abs(ts - expected), 0.001)
                self.assertAlmostEqual(ts, expected, places=9)

        # 2) DECK_GPS_UTC_LEAP_SECONDS override (e.g. 19 seconds and fractional 18.5)
        for override_val in ("19", "18.5", "0"):
            with self.subTest(override=override_val):
                with mock.patch.dict(
                    os.environ, {"DECK_GPS_UTC_LEAP_SECONDS": override_val}
                ):
                    q = sample_qwords[1]
                    raw_stream = _pack_dlf_record(0xB0C0, b"\xaa", qc_time=q)[2]
                    reader = self.dlf_read_mod.DlfReader(io.BytesIO(raw_stream))
                    timestamps = []
                    reader.dispatch_diag_log = (
                        lambda lt, data, hdr, ts: timestamps.append(ts)
                    )
                    with self.assertRaises(SystemExit):
                        reader.read_loop()
                    self.assertEqual(len(timestamps), 1)
                    self.assertAlmostEqual(
                        timestamps[0], lte_decode.qc_ts(q), places=9
                    )

        # 3) Invalid / blank DECK_GPS_UTC_LEAP_SECONDS falls back to 18
        for bad_override in ("", "   ", "not-a-number", "nan", "inf"):
            with self.subTest(bad_override=bad_override):
                with mock.patch.dict(
                    os.environ, {"DECK_GPS_UTC_LEAP_SECONDS": bad_override}
                ):
                    q = sample_qwords[0]
                    raw_stream = _pack_dlf_record(0xB0C0, b"\xaa", qc_time=q)[2]
                    reader = self.dlf_read_mod.DlfReader(io.BytesIO(raw_stream))
                    timestamps = []
                    reader.dispatch_diag_log = (
                        lambda lt, data, hdr, ts: timestamps.append(ts)
                    )
                    with self.assertRaises(SystemExit):
                        reader.read_loop()
                    self.assertAlmostEqual(
                        timestamps[0], lte_decode.qc_ts(q, leap_seconds=18), places=9
                    )

    # --- BaseInput DIAG_LOG_F tests ---

    def _make_base_input(self):
        inp = self.base_input_mod.BaseInput()
        dispatched = []
        inp.dispatch_diag_log = lambda lt, payload, hdr, ts: dispatched.append(
            (lt, payload, hdr)
        )
        return inp, dispatched

    def test_base_input_dispatches_valid_and_empty_diag_log_f(self):
        inp, dispatched = self._make_base_input()
        DIAG_LOG_F = self.messages_mod.DIAG_LOG_F

        for log_code, payload in ((0xB0C0, b"\x01\x02\x03\x04"), (0xB112, b"")):
            inner_len = 12 + len(payload)
            inner_hdr = _pack_dlf_header(inner_len, log_code)
            pkt = struct.pack("<BBH", DIAG_LOG_F, 0, inner_len) + inner_hdr + payload

            with mock.patch.object(self.base_input_mod, "warning") as warn_mock:
                inp.dispatch_received_diag_packet(pkt)

            warn_mock.assert_not_called()

        self.assertEqual(len(dispatched), 2)
        self.assertEqual(dispatched[0][:2], (0xB0C0, b"\x01\x02\x03\x04"))
        self.assertEqual(dispatched[1][:2], (0xB112, b""))

    def test_base_input_trims_trailing_padding_on_diag_log_f(self):
        DIAG_LOG_F = self.messages_mod.DIAG_LOG_F
        payload = b"\xde\xad\xbe\xef"
        padding = b"\x00\x00\x00\x00"
        inner_len = 12 + len(payload)
        inner_hdr = _pack_dlf_header(inner_len, 0xB0C0)
        pkt = (
            struct.pack("<BBH", DIAG_LOG_F, 0, inner_len + len(padding))
            + inner_hdr
            + payload
            + padding
        )

        inp = self.base_input_mod.BaseInput()
        buf = io.BytesIO()
        dumper = self.dlf_dump_mod.DlfDumper(inp, buf)
        inp.modules.append(dumper)

        with (
            mock.patch.object(self.base_input_mod, "warning") as base_warn,
            mock.patch.object(self.dlf_dump_mod, "warning") as dlf_warn,
        ):
            inp.dispatch_received_diag_packet(pkt)

        base_warn.assert_not_called()
        dlf_warn.assert_not_called()
        self.assertEqual(buf.getvalue(), inner_hdr + payload)

    def test_base_input_rejects_short_outer_and_inner_diag_log_f_headers(self):
        DIAG_LOG_F = self.messages_mod.DIAG_LOG_F
        for payload_len in (0, 2, 3, 14):
            with self.subTest(payload_len=payload_len):
                inp, dispatched = self._make_base_input()
                pkt = bytes([DIAG_LOG_F]) + b"\x00" * payload_len

                with mock.patch.object(self.base_input_mod, "warning") as warn_mock:
                    inp.dispatch_received_diag_packet(pkt)

                warn_mock.assert_called_once()
                self.assertEqual(dispatched, [])

    def test_base_input_rejects_invalid_inner_length_and_truncated_payload(self):
        DIAG_LOG_F = self.messages_mod.DIAG_LOG_F

        # inner_length < 12
        for bad_inner_len in (0, 8, 11):
            with self.subTest(case="inner_len_lt_12", bad_inner_len=bad_inner_len):
                inp, dispatched = self._make_base_input()
                inner_hdr = _pack_dlf_header(bad_inner_len, 0xB0C0)
                pkt = struct.pack("<BBH", DIAG_LOG_F, 0, bad_inner_len) + inner_hdr

                with mock.patch.object(self.base_input_mod, "warning") as warn_mock:
                    inp.dispatch_received_diag_packet(pkt)

                warn_mock.assert_called_once()
                self.assertEqual(dispatched, [])

        # inner_length exceeds available bytes
        with self.subTest(case="truncated_payload"):
            inp, dispatched = self._make_base_input()
            inner_hdr = _pack_dlf_header(24, 0xB0C0)  # expects 12 payload bytes
            pkt = struct.pack("<BBH", DIAG_LOG_F, 0, 24) + inner_hdr + b"\x01\x02\x03"

            with mock.patch.object(self.base_input_mod, "warning") as warn_mock:
                inp.dispatch_received_diag_packet(pkt)

            warn_mock.assert_called_once()
            self.assertEqual(dispatched, [])


if __name__ == "__main__":
    unittest.main()
