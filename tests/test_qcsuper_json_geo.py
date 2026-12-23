"""Unit tests for QCSuper JSON-geo reader/dumper framing, timestamps, and GPS caching."""

import base64
import importlib
import io
import json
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


def _encode_log_row(log_type, raw_frame, timestamp=1700000000.5):
    return json.dumps(
        {
            "log_type": log_type,
            "log_frame": base64.b64encode(raw_frame).decode("ascii"),
            "timestamp": timestamp,
        },
        sort_keys=True,
    )


class _StubGpsInput:
    def __init__(self, coords_sequence):
        self._coords = list(coords_sequence)
        self.calls = 0

    def get_gps_location(self):
        idx = min(self.calls, len(self._coords) - 1)
        self.calls += 1
        return self._coords[idx]


class TestQCSuperJsonGeo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._pycrate_stubs = _missing_pycrate_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._pycrate_stubs)
        cls._patcher.start()

        cls.json_geo_read_mod = importlib.import_module(
            "qcsuper.inputs.json_geo_read"
        )
        cls.json_geo_dump_mod = importlib.import_module(
            "qcsuper.modules.json_geo_dump"
        )

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    # --- JsonGeoReader tests ---

    def test_reader_dispatches_valid_frames_empty_payload_gps_and_skips_blank_lines(
        self,
    ):
        hdr1, pay1, raw1 = _pack_dlf_record(0xB0C0, b"\xaa\xbb\xcc\xdd")
        hdr2, pay2, raw2 = _pack_dlf_record(0xB112, b"")
        content = "\n".join(
            [
                "",
                "   \t  ",
                json.dumps({"lat": 0.0, "lng": 0.0, "timestamp": 100.0}),
                _encode_log_row(0xB0C0, raw1, timestamp=1521834122.25),
                "   ",
                _encode_log_row(0xB112, raw2, timestamp=1521834123.5),
                "",
            ]
        ) + "\n"

        reader = self.json_geo_read_mod.JsonGeoReader(io.StringIO(content))
        dispatched = []
        reader.dispatch_diag_log = lambda lt, payload, hdr, ts: dispatched.append(
            (lt, payload, hdr, ts)
        )

        with mock.patch.object(self.json_geo_read_mod, "warning") as warn_mock:
            with self.assertRaises(SystemExit) as cm:
                reader.read_loop()

        self.assertEqual(cm.exception.code, 0)
        warn_mock.assert_not_called()
        self.assertEqual((reader.latitude, reader.longitude), (0.0, 0.0))
        self.assertEqual(
            dispatched,
            [
                (0xB0C0, pay1, hdr1, 1521834122.25),
                (0xB112, pay2, hdr2, 1521834123.5),
            ],
        )

    def test_reader_warns_and_continues_on_malformed_json_and_non_dict_rows(self):
        hdr, pay, raw = _pack_dlf_record(0xB0C0, b"\x01\x02")
        content = "\n".join(
            [
                "{not valid json",
                json.dumps([1, 2, 3]),
                json.dumps("just a string"),
                json.dumps(42),
                json.dumps(None),
                _encode_log_row(0xB0C0, raw, timestamp=12345.0),
            ]
        ) + "\n"

        reader = self.json_geo_read_mod.JsonGeoReader(io.StringIO(content))
        dispatched = []
        reader.dispatch_diag_log = lambda lt, payload, hdr, ts: dispatched.append(
            (lt, payload, hdr, ts)
        )

        with mock.patch.object(self.json_geo_read_mod, "warning") as warn_mock:
            with self.assertRaises(SystemExit) as cm:
                reader.read_loop()

        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(warn_mock.call_count, 5)
        self.assertEqual(dispatched, [(0xB0C0, pay, hdr, 12345.0)])

    def test_reader_warns_and_continues_on_invalid_base64_and_missing_keys(self):
        hdr, pay, raw = _pack_dlf_record(0xB0C0, b"\xde\xad")
        content = "\n".join(
            [
                json.dumps({"log_frame": "AAAA"}),  # missing log_type & timestamp
                json.dumps(
                    {"log_type": 0xB0C0, "log_frame": 12345, "timestamp": 1.0}
                ),  # non-string log_frame
                json.dumps(
                    {"log_type": 0xB0C0, "log_frame": None, "timestamp": 1.0}
                ),  # None log_frame
                json.dumps(
                    {
                        "log_type": 0xB0C0,
                        "log_frame": "!!!not-base64!!!",
                        "timestamp": 1.0,
                    }
                ),  # invalid base64 chars
                json.dumps(
                    {
                        "log_type": 0xB0C0,
                        "log_frame": "ABC",
                        "timestamp": 1.0,
                    }
                ),  # bad base64 padding
                json.dumps({"lat": 48.85}),  # missing lng
                json.dumps({"lng": 2.35}),  # missing lat
                _encode_log_row(0xB0C0, raw, timestamp=999.0),
            ]
        ) + "\n"

        reader = self.json_geo_read_mod.JsonGeoReader(io.StringIO(content))
        reader.latitude = 10.0
        reader.longitude = 20.0
        dispatched = []
        reader.dispatch_diag_log = lambda lt, payload, hdr, ts: dispatched.append(
            (lt, payload, hdr, ts)
        )

        with mock.patch.object(self.json_geo_read_mod, "warning") as warn_mock:
            with self.assertRaises(SystemExit) as cm:
                reader.read_loop()

        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(warn_mock.call_count, 7)
        self.assertEqual((reader.latitude, reader.longitude), (10.0, 20.0))
        self.assertEqual(dispatched, [(0xB0C0, pay, hdr, 999.0)])

    def test_reader_rejects_short_and_length_mismatched_frames(self):
        hdr, pay, valid_raw = _pack_dlf_record(0xB0C0, b"\x11\x22\x33")
        short_frames = [b"", b"\x04\x00\x01\x02", b"\x0b\x00" + b"\x00" * 9]
        mismatched_frames = [
            _pack_dlf_header(8, 0xB0C0),  # claimed < 12
            _pack_dlf_header(20, 0xB0C0) + b"\x01\x02",  # claimed > actual (14)
            _pack_dlf_header(13, 0xB0C0) + b"\x01\x02\x03",  # claimed < actual (15)
        ]

        rows = [_encode_log_row(0xB0C0, frame, timestamp=1.0) for frame in short_frames + mismatched_frames]
        rows.append(_encode_log_row(0xB0C0, valid_raw, timestamp=2.0))
        content = "\n".join(rows) + "\n"

        reader = self.json_geo_read_mod.JsonGeoReader(io.StringIO(content))
        dispatched = []
        reader.dispatch_diag_log = lambda lt, payload, hdr, ts: dispatched.append(
            (lt, payload, hdr, ts)
        )

        with mock.patch.object(self.json_geo_read_mod, "warning") as warn_mock:
            with self.assertRaises(SystemExit) as cm:
                reader.read_loop()

        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(warn_mock.call_count, len(short_frames) + len(mismatched_frames))
        self.assertEqual(dispatched, [(0xB0C0, pay, hdr, 2.0)])

    # --- JsonGeoDumper tests ---

    def test_dumper_writes_valid_and_empty_12_byte_records(self):
        buf = io.StringIO()
        dumper = self.json_geo_dump_mod.JsonGeoDumper(None, buf)

        hdr1, pay1, raw1 = _pack_dlf_record(0xB0C0, b"\xaa\xbb\xcc\xdd")
        hdr2, pay2, raw2 = _pack_dlf_record(0xB0E2, b"")

        with mock.patch.object(self.json_geo_dump_mod, "warning") as warn_mock:
            dumper.on_log(0xB0C0, pay1, hdr1, timestamp=1521834122.25)
            dumper.on_log(0xB0E2, pay2, hdr2, timestamp=1521834123.5)

        warn_mock.assert_not_called()
        lines = [json.loads(line) for line in buf.getvalue().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["log_type"], 0xB0C0)
        self.assertEqual(base64.b64decode(lines[0]["log_frame"]), raw1)
        self.assertEqual(lines[0]["timestamp"], 1521834122.25)
        self.assertEqual(lines[1]["log_type"], 0xB0E2)
        self.assertEqual(base64.b64decode(lines[1]["log_frame"]), raw2)
        self.assertEqual(lines[1]["timestamp"], 1521834123.5)

    def test_dumper_skips_invalid_header_lengths_without_struct_error(self):
        for bad_hdr in (
            b"",
            b"\x10",
            b"\x10\x00" + b"\x00" * 9,
            b"\x0e\x00" + b"\x00" * 12,
        ):
            with self.subTest(header_len=len(bad_hdr)):
                buf = io.StringIO()
                dumper = self.json_geo_dump_mod.JsonGeoDumper(None, buf)

                with mock.patch.object(
                    self.json_geo_dump_mod, "warning"
                ) as warn_mock:
                    dumper.on_log(0xB0C0, b"", bad_hdr, timestamp=100.0)

                warn_mock.assert_called_once()
                self.assertEqual(buf.getvalue(), "")

    def test_dumper_skips_length_mismatched_records(self):
        for claimed_len, payload in (
            (20, b"\x01\x02\x03\x04"),  # claimed > actual (16)
            (14, b"\x01\x02\x03\x04"),  # claimed < actual (16)
            (8, b""),  # claimed < 12
        ):
            with self.subTest(claimed_len=claimed_len, payload_len=len(payload)):
                buf = io.StringIO()
                dumper = self.json_geo_dump_mod.JsonGeoDumper(None, buf)
                bad_hdr = _pack_dlf_header(claimed_len, 0xB0C0)

                with mock.patch.object(
                    self.json_geo_dump_mod, "warning"
                ) as warn_mock:
                    dumper.on_log(0xB0C0, payload, bad_hdr, timestamp=100.0)

                warn_mock.assert_called_once()
                self.assertEqual(buf.getvalue(), "")

    def test_dumper_preserves_historical_timestamp_and_falls_back_on_falsy(self):
        buf = io.StringIO()
        dumper = self.json_geo_dump_mod.JsonGeoDumper(None, buf)
        hdr, pay, _ = _pack_dlf_record(0xB0C0, b"\x01\x02")

        with mock.patch.object(self.json_geo_dump_mod, "time", return_value=2000000000.0):
            dumper.on_log(0xB0C0, pay, hdr, timestamp=1521834122.125)
            dumper.on_log(0xB0C0, pay, hdr, timestamp=0)
            dumper.on_log(0xB0C0, pay, hdr, timestamp=None)

        lines = [json.loads(line) for line in buf.getvalue().splitlines()]
        self.assertEqual(
            [row["timestamp"] for row in lines],
            [1521834122.125, 2000000000.0, 2000000000.0],
        )

    def test_dumper_deduplicates_static_gps_and_emits_on_change(self):
        gps_input = _StubGpsInput(
            [
                (49.52531, 2.17493),
                (49.52531, 2.17493),
                (48.8566, 2.3522),
                (48.8566, 2.3522),
            ]
        )
        buf = io.StringIO()
        dumper = self.json_geo_dump_mod.JsonGeoDumper(gps_input, buf)
        hdr, pay, _ = _pack_dlf_record(0xB0C0, b"\x01")

        # Advance mocked time by > DELAY_CHECK_GEOLOCATION on each log call.
        times = [100.0, 120.0, 140.0, 160.0]
        for t in times:
            with mock.patch.object(self.json_geo_dump_mod, "time", return_value=t):
                dumper.on_log(0xB0C0, pay, hdr, timestamp=t)

        records = [json.loads(line) for line in buf.getvalue().splitlines()]
        gps_records = [r for r in records if "lat" in r]
        self.assertEqual(
            [(r["lat"], r["lng"]) for r in gps_records],
            [(49.52531, 2.17493), (48.8566, 2.3522)],
        )
        self.assertEqual((dumper.lat, dumper.lng), (48.8566, 2.3522))

    def test_dumper_emits_zero_coordinates_and_ignores_none_gps(self):
        gps_input = _StubGpsInput(
            [
                (None, None),
                (0.0, 0.0),
                (0.0, 0.0),
                (0.0, 2.17),
                (49.52, 0.0),
                (None, None),
                (49.52, None),
                (None, 0.0),
            ]
        )
        buf = io.StringIO()
        dumper = self.json_geo_dump_mod.JsonGeoDumper(gps_input, buf)
        hdr, pay, _ = _pack_dlf_record(0xB0C0, b"\x01")

        for idx in range(8):
            t = 100.0 + idx * 20.0
            with mock.patch.object(self.json_geo_dump_mod, "time", return_value=t):
                dumper.on_log(0xB0C0, pay, hdr, timestamp=t)

        records = [json.loads(line) for line in buf.getvalue().splitlines()]
        gps_records = [r for r in records if "lat" in r]
        self.assertEqual(
            [(r["lat"], r["lng"]) for r in gps_records],
            [(0.0, 0.0), (0.0, 2.17), (49.52, 0.0)],
        )
        self.assertEqual((dumper.lat, dumper.lng), (49.52, 0.0))

    def test_round_trip_dumper_to_reader(self):
        gps_input = _StubGpsInput([(0.0, -78.4678)])
        buf = io.StringIO()
        dumper = self.json_geo_dump_mod.JsonGeoDumper(gps_input, buf)

        hdr, pay, _ = _pack_dlf_record(0xB0C0, b"\xca\xfe\xba\xbe")
        with mock.patch.object(self.json_geo_dump_mod, "time", return_value=100.0):
            dumper.on_log(0xB0C0, pay, hdr, timestamp=1600000000.75)

        reader = self.json_geo_read_mod.JsonGeoReader(io.StringIO(buf.getvalue()))
        dispatched = []
        reader.dispatch_diag_log = lambda lt, payload, h, ts: dispatched.append(
            (lt, payload, h, ts)
        )

        with mock.patch.object(self.json_geo_read_mod, "warning") as warn_mock:
            with self.assertRaises(SystemExit) as cm:
                reader.read_loop()

        self.assertEqual(cm.exception.code, 0)
        warn_mock.assert_not_called()
        self.assertEqual((reader.latitude, reader.longitude), (0.0, -78.4678))
        self.assertEqual(dispatched, [(0xB0C0, pay, hdr, 1600000000.75)])

    def test_reader_initializes_gps_to_none_and_implements_get_gps_location(self):
        reader = self.json_geo_read_mod.JsonGeoReader(io.StringIO(""))
        self.assertIsNone(reader.latitude)
        self.assertIsNone(reader.longitude)
        self.assertEqual(reader.get_gps_location(), (None, None))

    def test_reader_warns_and_skips_mismatched_log_type_invalid_timestamps_and_booleans(
        self,
    ):
        hdr, pay, valid_raw = _pack_dlf_record(0xB0C0, b"\x01\x02\x03")
        raw_b64 = base64.b64encode(valid_raw).decode("ascii")

        bad_rows = [
            # Mismatched log_type (header has 0xB0C0, row claims 0xB0E2)
            _encode_log_row(0xB0E2, valid_raw, timestamp=1700000000.0),
            # Boolean log_type (True == 1, False == 0 in Python)
            json.dumps({"log_type": True, "log_frame": raw_b64, "timestamp": 100.0}),
            json.dumps({"log_type": False, "log_frame": raw_b64, "timestamp": 100.0}),
            # Non-integer / out-of-range log_type
            json.dumps({"log_type": "0xB0C0", "log_frame": raw_b64, "timestamp": 100.0}),
            json.dumps({"log_type": 45248.0, "log_frame": raw_b64, "timestamp": 100.0}),
            json.dumps({"log_type": None, "log_frame": raw_b64, "timestamp": 100.0}),
            # Invalid timestamps: negative, > 0xFFFFFFFF, NaN, inf, -inf, bool, str, None
            _encode_log_row(0xB0C0, valid_raw, timestamp=-1.0),
            _encode_log_row(0xB0C0, valid_raw, timestamp=0x100000000),
            '{"log_type": 45248, "log_frame": "%s", "timestamp": NaN}' % raw_b64,
            '{"log_type": 45248, "log_frame": "%s", "timestamp": Infinity}' % raw_b64,
            '{"log_type": 45248, "log_frame": "%s", "timestamp": -Infinity}' % raw_b64,
            json.dumps({"log_type": 0xB0C0, "log_frame": raw_b64, "timestamp": True}),
            json.dumps({"log_type": 0xB0C0, "log_frame": raw_b64, "timestamp": False}),
            json.dumps({"log_type": 0xB0C0, "log_frame": raw_b64, "timestamp": "100.0"}),
            json.dumps({"log_type": 0xB0C0, "log_frame": raw_b64, "timestamp": None}),
            # Invalid GPS coordinates: booleans, non-finite, non-numeric
            json.dumps({"lat": True, "lng": 2.35}),
            json.dumps({"lat": 48.85, "lng": False}),
            '{"lat": NaN, "lng": 2.35}',
            '{"lat": 48.85, "lng": Infinity}',
            json.dumps({"lat": "48.85", "lng": 2.35}),
            json.dumps({"lat": None, "lng": 2.35}),
        ]

        # Valid boundary rows: timestamp=0, timestamp=0xFFFFFFFF, valid GPS
        good_rows = [
            json.dumps({"lat": 37.7749, "lng": -122.4194, "timestamp": 100.0}),
            _encode_log_row(0xB0C0, valid_raw, timestamp=0),
            _encode_log_row(0xB0C0, valid_raw, timestamp=0xFFFFFFFF),
        ]

        content = "\n".join(bad_rows + good_rows) + "\n"
        reader = self.json_geo_read_mod.JsonGeoReader(io.StringIO(content))
        dispatched = []
        reader.dispatch_diag_log = lambda lt, payload, h, ts: dispatched.append(
            (lt, payload, h, ts)
        )

        with mock.patch.object(self.json_geo_read_mod, "warning") as warn_mock:
            with self.assertRaises(SystemExit) as cm:
                reader.read_loop()

        self.assertEqual(cm.exception.code, 0)
        self.assertEqual(warn_mock.call_count, len(bad_rows))
        self.assertEqual(reader.get_gps_location(), (37.7749, -122.4194))
        self.assertEqual(
            dispatched,
            [
                (0xB0C0, pay, hdr, 0),
                (0xB0C0, pay, hdr, 0xFFFFFFFF),
            ],
        )

    def test_reader_piped_to_dumper_preserves_gps_location_records(self):
        hdr1, pay1, raw1 = _pack_dlf_record(0xB0C0, b"\x11\x22")
        hdr2, pay2, raw2 = _pack_dlf_record(0xB0E2, b"\x33\x44")

        input_lines = [
            # Log frame before any GPS fix -> should not crash or emit None GPS
            _encode_log_row(0xB0C0, raw1, timestamp=1700000000.5),
            # GPS fix followed by log frame -> should emit GPS record on re-export
            json.dumps({"lat": 48.8566, "lng": 2.3522, "timestamp": 1700000001.0}),
            _encode_log_row(0xB0E2, raw2, timestamp=1700000020.5),
        ]
        reader = self.json_geo_read_mod.JsonGeoReader(
            io.StringIO("\n".join(input_lines) + "\n")
        )
        out_buf = io.StringIO()
        dumper = self.json_geo_dump_mod.JsonGeoDumper(reader, out_buf)
        reader.modules.append(dumper)

        # Advance time past DELAY_CHECK_GEOLOCATION between log records
        fake_times = iter([100.0, 100.0, 200.0, 200.0, 200.0])
        with mock.patch.object(
            self.json_geo_dump_mod, "time", side_effect=lambda: next(fake_times, 300.0)
        ):
            with self.assertRaises(SystemExit) as cm:
                reader.read_loop()

        self.assertEqual(cm.exception.code, 0)
        records = [json.loads(line) for line in out_buf.getvalue().splitlines()]
        gps_records = [r for r in records if "lat" in r]
        log_records = [r for r in records if "log_frame" in r]

        self.assertEqual(len(gps_records), 1)
        self.assertEqual((gps_records[0]["lat"], gps_records[0]["lng"]), (48.8566, 2.3522))
        self.assertEqual(len(log_records), 2)
        self.assertEqual(log_records[0]["log_type"], 0xB0C0)
        self.assertEqual(log_records[1]["log_type"], 0xB0E2)


if __name__ == "__main__":
    unittest.main()
