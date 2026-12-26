"""Unit tests for QCSuper JSON-geo reader/dumper framing, timestamps, and GPS caching."""

import base64
import importlib
import io
import json
import os
import queue
import struct
import subprocess
import sys
import threading
import time as real_time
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


class _NonClosingStringIO(io.StringIO):
    """StringIO that retains its buffer content for assertions after close()."""

    def __init__(self):
        super().__init__()
        self.final_value = ""

    def close(self):
        if not self.closed:
            self.final_value = self.getvalue()
        super().close()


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
        buf = _NonClosingStringIO()
        dumper = self.json_geo_dump_mod.JsonGeoDumper(gps_input, buf)
        self.addCleanup(dumper.close)

        times = [100.0, 120.0, 140.0, 160.0]
        for t in times:
            with mock.patch.object(self.json_geo_dump_mod, "time", return_value=t):
                dumper._poll_gps_once()

        dumper.close()
        records = [json.loads(line) for line in buf.final_value.splitlines()]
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
        buf = _NonClosingStringIO()
        dumper = self.json_geo_dump_mod.JsonGeoDumper(gps_input, buf)
        self.addCleanup(dumper.close)

        for idx in range(8):
            t = 100.0 + idx * 20.0
            with mock.patch.object(self.json_geo_dump_mod, "time", return_value=t):
                dumper._poll_gps_once()

        dumper.close()
        records = [json.loads(line) for line in buf.final_value.splitlines()]
        gps_records = [r for r in records if "lat" in r]
        self.assertEqual(
            [(r["lat"], r["lng"]) for r in gps_records],
            [(0.0, 0.0), (0.0, 2.17), (49.52, 0.0)],
        )
        self.assertEqual((dumper.lat, dumper.lng), (49.52, 0.0))

    def test_round_trip_dumper_to_reader(self):
        gps_input = _StubGpsInput([(0.0, -78.4678)])
        buf = _NonClosingStringIO()
        dumper = self.json_geo_dump_mod.JsonGeoDumper(gps_input, buf)
        self.addCleanup(dumper.close)

        hdr, pay, _ = _pack_dlf_record(0xB0C0, b"\xca\xfe\xba\xbe")
        with mock.patch.object(self.json_geo_dump_mod, "time", return_value=100.0):
            dumper._poll_gps_once()
            # Prevent on_log from spawning a redundant worker after explicit poll.
            dumper._gps_thread = threading.current_thread()
            dumper.on_log(0xB0C0, pay, hdr, timestamp=1600000000.75)
        dumper._gps_thread = None
        dumper.close()

        reader = self.json_geo_read_mod.JsonGeoReader(io.StringIO(buf.final_value))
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

    def test_stalled_gps_does_not_block_on_log_dispatch_or_deinit_teardown(self):
        base_input_mod = importlib.import_module("qcsuper.inputs._base_input")
        messages_mod = importlib.import_module("qcsuper.protocol.messages")
        mixin_mod = importlib.import_module("qcsuper.modules._enable_log_mixin")

        gps_started = threading.Event()
        release_gps = threading.Event()
        gps_thread_ident = []
        read_thread_ident = []

        class StalledGpsDiagInput(base_input_mod.BaseInput):
            def __init__(self):
                super().__init__()
                self.DIAG_TIMEOUT = 1.0
                self._rx_queue = queue.Queue()
                self._reader = None
                self.set_mask_calls = []

            def start_reader(self):
                self._reader = threading.Thread(target=self._read_thread, daemon=True)
                self._reader.start()

            def stop_reader(self):
                if self._reader is not None:
                    self._rx_queue.put(None)
                    self._reader.join(timeout=2)
                    self._reader = None

            def read_loop(self):
                read_thread_ident.append(threading.current_thread().ident)
                while True:
                    packet = self._rx_queue.get()
                    if packet is None:
                        return
                    self.dispatch_received_diag_packet(packet)

            def get_gps_location(self):
                gps_thread_ident.append(threading.current_thread().ident)
                gps_started.set()
                release_gps.wait(timeout=5.0)
                return (49.52531, 2.17493)

            def send_request(self, req_opcode, req_payload):
                if req_opcode == messages_mod.DIAG_LOG_CONFIG_F:
                    (op,) = struct.unpack_from("<3xI", req_payload)
                    if op == base_input_mod.LOG_CONFIG_DISABLE_OP:
                        resp = struct.pack(
                            "<B3xII",
                            messages_mod.DIAG_LOG_CONFIG_F,
                            base_input_mod.LOG_CONFIG_DISABLE_OP,
                            mixin_mod.LOG_CONFIG_SUCCESS_S,
                        )
                    elif op == mixin_mod.LOG_CONFIG_RETRIEVE_ID_RANGES_OP:
                        ranges = [0] * 16
                        ranges[0xB] = 2560
                        resp = struct.pack(
                            "<B3xII16I",
                            messages_mod.DIAG_LOG_CONFIG_F,
                            mixin_mod.LOG_CONFIG_RETRIEVE_ID_RANGES_OP,
                            mixin_mod.LOG_CONFIG_SUCCESS_S,
                            *ranges,
                        )
                    elif op == mixin_mod.LOG_CONFIG_SET_MASK_OP:
                        _, equip_id, num_bits = struct.unpack_from("<3xIII", req_payload)
                        mask_bytes = req_payload[struct.calcsize("<3xIII") :]
                        self.set_mask_calls.append((equip_id, num_bits, mask_bytes))
                        resp = struct.pack(
                            "<B3xIII",
                            messages_mod.DIAG_LOG_CONFIG_F,
                            mixin_mod.LOG_CONFIG_SET_MASK_OP,
                            mixin_mod.LOG_CONFIG_SUCCESS_S,
                            equip_id,
                        )
                    else:
                        raise AssertionError(f"Unexpected op {op}")
                else:
                    resp = bytes([req_opcode]) + b"\x00" * 8
                self._rx_queue.put(resp)

        inp = StalledGpsDiagInput()
        inp.start_reader()
        self.addCleanup(inp.stop_reader)
        self.addCleanup(release_gps.set)

        buf = _NonClosingStringIO()
        dumper = self.json_geo_dump_mod.JsonGeoDumper(inp, buf)
        self.addCleanup(dumper.close)
        inp.add_module(dumper)

        inp._init_modules()
        self.assertTrue(
            gps_started.wait(timeout=1.0),
            "Background GPS worker did not start on_init",
        )
        self.assertNotEqual(gps_thread_ident[0], read_thread_ident[0])

        # Push DIAG log packets while get_gps_location() is stalled.
        log_processed = threading.Event()
        orig_write = dumper._write_record
        log_count = 0

        def _counting_write(line):
            nonlocal log_count
            orig_write(line)
            if '"log_type"' in line:
                log_count += 1
                if log_count >= 3:
                    log_processed.set()

        dumper._write_record = _counting_write

        t0 = real_time.monotonic()
        for idx in range(3):
            payload = bytes([idx, 1, 2, 3])
            inner_hdr = struct.pack("<HHQ", 12 + len(payload), 0xB0C0, 0)
            outer = struct.pack(
                "<BBH", messages_mod.DIAG_LOG_F, 0, 12 + len(payload)
            )
            inp._rx_queue.put(outer + inner_hdr + payload)

        self.assertTrue(
            log_processed.wait(timeout=1.0),
            "DIAG log frames were blocked by stalled get_gps_location()",
        )
        self.assertLess(real_time.monotonic() - t0, 1.0)

        # Teardown must also finish promptly and clear log masks while GPS is stalled.
        inp.set_mask_calls.clear()
        t_deinit = real_time.monotonic()
        inp._deinit_modules()
        deinit_elapsed = real_time.monotonic() - t_deinit
        self.assertLess(deinit_elapsed, 1.0)
        self.assertEqual([eq for eq, _, _ in inp.set_mask_calls], [0xB])
        self.assertEqual(inp.set_mask_calls[0][2], bytes((2560 + 7) // 8))

        # Unblock stalled GPS worker and ensure clean exit without write-after-close.
        release_gps.set()
        if dumper._gps_thread is not None:
            dumper._gps_thread.join(timeout=1.0)
            self.assertFalse(dumper._gps_thread.is_alive())

        records = [json.loads(line) for line in buf.final_value.splitlines()]
        log_records = [r for r in records if "log_type" in r]
        self.assertEqual(len(log_records), 3)

    def test_backward_wall_clock_jump_does_not_stall_gps_polling(self):
        coords = [(10.0, 20.0), (11.0, 21.0), (12.0, 22.0)]
        third_poll_done = threading.Event()

        class CountingGpsInput:
            def __init__(self):
                self.calls = 0

            def get_gps_location(self):
                idx = min(self.calls, len(coords) - 1)
                self.calls += 1
                if self.calls >= 3:
                    third_poll_done.set()
                return coords[idx]

        gps_input = CountingGpsInput()
        buf = _NonClosingStringIO()
        dumper = self.json_geo_dump_mod.JsonGeoDumper(gps_input, buf)
        self.addCleanup(dumper.close)

        # Wall-clock time jumps backward by 1 hour on each call.
        wall_times = iter([1700007200.0, 1700003600.0, 1700000000.0, 1699996400.0])

        def _jumping_time():
            return next(wall_times, 1699990000.0)

        with mock.patch.object(
            self.json_geo_dump_mod, "DELAY_CHECK_GEOLOCATION", 0.02
        ), mock.patch.object(
            self.json_geo_dump_mod, "time", side_effect=_jumping_time
        ):
            dumper.on_init()
            self.assertTrue(
                third_poll_done.wait(timeout=1.0),
                "GPS polling stalled across backward wall-clock jump",
            )
            # Wait briefly for the 3rd record to be written before closing.
            deadline = real_time.monotonic() + 1.0
            while dumper.lat != 12.0 and real_time.monotonic() < deadline:
                real_time.sleep(0.01)
            dumper.close()

        records = [json.loads(line) for line in buf.final_value.splitlines()]
        gps_records = [r for r in records if "lat" in r]
        self.assertEqual(
            [(r["lat"], r["lng"]) for r in gps_records],
            [(10.0, 20.0), (11.0, 21.0), (12.0, 22.0)],
        )
        # Emitted JSON records still carry wall-clock timestamps.
        self.assertEqual(
            [r["timestamp"] for r in gps_records],
            [1700007200.0, 1700003600.0, 1700000000.0],
        )

    def test_gps_worker_stops_promptly_on_deinit_and_close(self):
        first_poll = threading.Event()

        class FastGpsInput:
            def get_gps_location(self):
                first_poll.set()
                return (49.5, 2.1)

        buf = _NonClosingStringIO()
        dumper = self.json_geo_dump_mod.JsonGeoDumper(FastGpsInput(), buf)
        self.addCleanup(dumper.close)

        dumper.on_init()
        self.assertTrue(first_poll.wait(timeout=1.0))
        self.assertIsNotNone(dumper._gps_thread)
        self.assertTrue(dumper._gps_thread.is_alive())

        t0 = real_time.monotonic()
        dumper.on_deinit()
        self.assertLess(real_time.monotonic() - t0, 0.5)
        self.assertFalse(dumper._gps_thread.is_alive())
        dumper.close()


class TestAdbConnectorGetGpsLocation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._stubs = _missing_pycrate_stubs()
        # Stub optional usb/crcmod dependencies if absent so adb.py imports cleanly.
        try:
            importlib.import_module("crcmod")
        except ImportError:
            crcmod_mod = types.ModuleType("crcmod")
            crcmod_mod.mkCrcFun = lambda *args, **kwargs: (lambda data: 0)
            cls._stubs["crcmod"] = crcmod_mod

        try:
            importlib.import_module("usb.core")
            importlib.import_module("usb.util")
        except ImportError:
            usb_mod = types.ModuleType("usb")
            usb_core = types.ModuleType("usb.core")
            usb_util = types.ModuleType("usb.util")

            class _USBError(Exception):
                pass

            usb_core.USBError = _USBError
            usb_core.find = lambda *args, **kwargs: None
            usb_core.Device = object
            usb_core.Configuration = object
            usb_core.Interface = object
            usb_core.Endpoint = object

            usb_util.dispose_resources = lambda *args, **kwargs: None
            usb_util.find_descriptor = lambda *args, **kwargs: None
            usb_util.endpoint_direction = lambda *args, **kwargs: 0
            usb_util.ENDPOINT_IN = 0x80
            usb_util.ENDPOINT_OUT = 0x00

            usb_mod.core = usb_core
            usb_mod.util = usb_util
            cls._stubs["usb"] = usb_mod
            cls._stubs["usb.core"] = usb_core
            cls._stubs["usb.util"] = usb_util

        cls._patcher = mock.patch.dict(sys.modules, cls._stubs)
        cls._patcher.start()
        cls.adb_mod = importlib.import_module("qcsuper.inputs.adb")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def _make_adb_connector(self):
        conn = self.adb_mod.AdbConnector.__new__(self.adb_mod.AdbConnector)
        conn.adb_exe = "adb"
        conn.can_use_exec_out = True
        conn.ADB_TIMEOUT = 10
        return conn

    def test_get_gps_location_passes_timeout_and_devnull_and_parses_coords(self):
        conn = self._make_adb_connector()
        fake_res = types.SimpleNamespace(
            stdout=b"Last Known Locations:\n  gps: Location[gps 49.52531,2.17493]\n",
            stderr=b"",
            returncode=0,
        )

        with mock.patch.object(
            self.adb_mod, "run_safe", return_value=fake_res
        ) as run_mock, mock.patch.object(self.adb_mod, "warning") as warn_mock:
            lat, lng = conn.get_gps_location()

        self.assertEqual((lat, lng), (49.52531, 2.17493))
        warn_mock.assert_not_called()
        run_mock.assert_called_once_with(
            ["adb", "exec-out", "dumpsys", "location"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            timeout=10,
        )

    def test_get_gps_location_handles_timeout_expired(self):
        conn = self._make_adb_connector()
        timeout_exc = subprocess.TimeoutExpired(
            cmd=["adb", "exec-out", "dumpsys", "location"], timeout=10
        )

        with mock.patch.object(
            self.adb_mod, "run_safe", side_effect=timeout_exc
        ), mock.patch.object(self.adb_mod, "warning") as warn_mock:
            lat, lng = conn.get_gps_location()

        self.assertEqual((lat, lng), (None, None))
        warn_mock.assert_called_once()
        self.assertIn("timed out", warn_mock.call_args[0][0])

    def test_get_gps_location_handles_subprocess_and_os_errors(self):
        conn = self._make_adb_connector()

        for exc in (
            subprocess.SubprocessError("adb crashed"),
            OSError("No such file or directory"),
        ):
            with self.subTest(exc=type(exc).__name__):
                with mock.patch.object(
                    self.adb_mod, "run_safe", side_effect=exc
                ), mock.patch.object(self.adb_mod, "warning") as warn_mock:
                    lat, lng = conn.get_gps_location()

                self.assertEqual((lat, lng), (None, None))
                warn_mock.assert_called_once()

    def test_get_gps_location_handles_invalid_utf8_output(self):
        conn = self._make_adb_connector()

        # Invalid UTF-8 with no coordinates -> warns and returns (None, None).
        bad_no_coords = types.SimpleNamespace(
            stdout=b"\xff\xfe\xfd invalid bytes", stderr=b"", returncode=0
        )
        with mock.patch.object(
            self.adb_mod, "run_safe", return_value=bad_no_coords
        ), mock.patch.object(self.adb_mod, "warning") as warn_mock:
            lat, lng = conn.get_gps_location()
        self.assertEqual((lat, lng), (None, None))
        warn_mock.assert_called_once()
        self.assertIn("UTF-8", warn_mock.call_args[0][0])

        # Invalid UTF-8 prefix alongside valid coordinates -> warns and still parses.
        bad_with_coords = types.SimpleNamespace(
            stdout=b"\xff\xfe Location[gps 48.8566,2.3522]",
            stderr=b"",
            returncode=0,
        )
        with mock.patch.object(
            self.adb_mod, "run_safe", return_value=bad_with_coords
        ), mock.patch.object(self.adb_mod, "warning") as warn_mock:
            lat, lng = conn.get_gps_location()
        self.assertEqual((lat, lng), (48.8566, 2.3522))
        warn_mock.assert_called_once()

    def test_get_gps_location_parses_all_hemispheres_integers_and_zero(self):
        conn = self._make_adb_connector()
        cases = [
            ("NE", b"Last Known Locations:\n  gps: Location[gps 49.52531,2.17493 hAcc=5]\n", (49.52531, 2.17493)),
            ("NW", b"Last Known Locations:\n  gps: Location[gps 37.7749,-122.4194 hAcc=5]\n", (37.7749, -122.4194)),
            ("SE", b"Last Known Locations:\n  gps: Location[gps -33.8688,151.2093 hAcc=5]\n", (-33.8688, 151.2093)),
            ("SW", b"Last Known Locations:\n  fused: Location[fused -23.550520, -46.633308 hAcc=8]\n", (-23.55052, -46.633308)),
            ("zero_float", b"Last Known Locations:\n  gps: Location[gps 0.0,0.0]\n", (0.0, 0.0)),
            ("signed_int", b"Last Known Locations:\n  gps: Location[gps -12,45]\n", (-12.0, 45.0)),
            ("zero_int", b"Last Known Locations:\n  gps: Location[gps 0,0]\n", (0.0, 0.0)),
        ]

        for name, stdout, expected in cases:
            with self.subTest(case=name):
                fake_res = types.SimpleNamespace(
                    stdout=stdout, stderr=b"", returncode=0
                )
                with mock.patch.object(
                    self.adb_mod, "run_safe", return_value=fake_res
                ), mock.patch.object(self.adb_mod, "warning") as warn_mock:
                    lat, lng = conn.get_gps_location()
                self.assertEqual((lat, lng), expected)
                warn_mock.assert_not_called()

    def test_get_gps_location_enforces_coordinate_bounds_and_finiteness(self):
        conn = self._make_adb_connector()

        valid_boundary_cases = [
            ("min_bounds", b"Last Known Locations:\n  gps: Location[gps -90.0,-180.0]\n", (-90.0, -180.0)),
            ("max_bounds", b"Last Known Locations:\n  gps: Location[gps 90.0,180.0]\n", (90.0, 180.0)),
        ]
        for name, stdout, expected in valid_boundary_cases:
            with self.subTest(case=name):
                fake_res = types.SimpleNamespace(
                    stdout=stdout, stderr=b"", returncode=0
                )
                with mock.patch.object(
                    self.adb_mod, "run_safe", return_value=fake_res
                ):
                    self.assertEqual(conn.get_gps_location(), expected)

        invalid_cases = [
            ("lat_too_high", b"Last Known Locations:\n  gps: Location[gps 90.0001,0.0]\n"),
            ("lat_too_low", b"Last Known Locations:\n  gps: Location[gps -90.1,0.0]\n"),
            ("lon_too_high", b"Last Known Locations:\n  gps: Location[gps 0.0,180.0001]\n"),
            ("lon_too_low", b"Last Known Locations:\n  gps: Location[gps 0.0,-180.1]\n"),
            ("nan_lat", b"Last Known Locations:\n  gps: Location[gps NaN,10.0]\n"),
            ("inf_lon", b"Last Known Locations:\n  gps: Location[gps 10.0,inf]\n"),
            ("neg_inf_lat", b"Last Known Locations:\n  gps: Location[gps -inf,10.0]\n"),
            ("unanchored_numbers", b"Active Location Requests:\n  interval=12.34,56.78\n"),
        ]
        for name, stdout in invalid_cases:
            with self.subTest(case=name):
                fake_res = types.SimpleNamespace(
                    stdout=stdout, stderr=b"", returncode=0
                )
                with mock.patch.object(
                    self.adb_mod, "run_safe", return_value=fake_res
                ):
                    self.assertEqual(conn.get_gps_location(), (None, None))

    def test_get_gps_location_android12_to_15_skips_coarse_and_prefers_fine(self):
        conn = self._make_adb_connector()
        dump = (
            b"Location Manager:\n"
            b"Location Providers:\n"
            b"  passive provider:\n"
            b"    last coarse location=Location[passive 37.70,-122.40 hAcc=2000.0]\n"
            b"    last location=null\n"
            b"  gps provider:\n"
            b"    last coarse location=Location[gps 37.75,-122.45 hAcc=2000.0]\n"
            b"    last location=Location[gps 37.774929,-122.419416 hAcc=4.5 et=+1h2m]\n"
        )
        fake_res = types.SimpleNamespace(stdout=dump, stderr=b"", returncode=0)
        with mock.patch.object(
            self.adb_mod, "run_safe", return_value=fake_res
        ), mock.patch.object(self.adb_mod, "warning") as warn_mock:
            lat, lng = conn.get_gps_location()

        self.assertEqual((lat, lng), (37.774929, -122.419416))
        warn_mock.assert_not_called()

        # Coarse-only Location Providers dump must return (None, None).
        coarse_only = (
            b"Location Providers:\n"
            b"  gps provider:\n"
            b"    last coarse location=Location[gps 37.75,-122.45 hAcc=2000.0]\n"
            b"    last location=null\n"
        )
        fake_coarse = types.SimpleNamespace(
            stdout=coarse_only, stderr=b"", returncode=0
        )
        with mock.patch.object(
            self.adb_mod, "run_safe", return_value=fake_coarse
        ):
            self.assertEqual(conn.get_gps_location(), (None, None))

    def test_get_gps_location_skips_last_known_locations_coarse_section(self):
        conn = self._make_adb_connector()
        coarse_before_fine = (
            b"Last Known Locations Coarse Intervals:\n"
            b"  gps: Location[gps -33.80,151.10 hAcc=2000.0]\n"
            b"Last Known Locations:\n"
            b"  gps: Location[gps -33.8688,151.2093 hAcc=5.0]\n"
        )
        fake_res = types.SimpleNamespace(
            stdout=coarse_before_fine, stderr=b"", returncode=0
        )
        with mock.patch.object(
            self.adb_mod, "run_safe", return_value=fake_res
        ):
            self.assertEqual(conn.get_gps_location(), (-33.8688, 151.2093))

        # Coarse section alone must return (None, None).
        coarse_only = (
            b"Last Known Locations Coarse:\n"
            b"  gps: Location[gps -33.80,151.10 hAcc=2000.0]\n"
        )
        fake_coarse = types.SimpleNamespace(
            stdout=coarse_only, stderr=b"", returncode=0
        )
        with mock.patch.object(
            self.adb_mod, "run_safe", return_value=fake_coarse
        ):
            self.assertEqual(conn.get_gps_location(), (None, None))

    def test_get_gps_location_prefers_section_over_unrelated_fallback_location(self):
        conn = self._make_adb_connector()
        dump = (
            b"Historical Event: Location[network 10.0,20.0]\n"
            b"Location Providers:\n"
            b"  gps provider:\n"
            b"    last location=Location[gps -22.9068,-43.1729 hAcc=3.2]\n"
        )
        fake_res = types.SimpleNamespace(stdout=dump, stderr=b"", returncode=0)
        with mock.patch.object(
            self.adb_mod, "run_safe", return_value=fake_res
        ):
            self.assertEqual(conn.get_gps_location(), (-22.9068, -43.1729))

    def test_get_gps_location_handles_nonzero_exit_status(self):
        conn = self._make_adb_connector()
        for returncode, stdout in (
            (1, b"error: device 12.34,56.78 offline\n"),
            (255, b"Last Known Locations:\n  gps: Location[gps 37.7749,-122.4194]\n"),
        ):
            with self.subTest(returncode=returncode):
                fake_res = types.SimpleNamespace(
                    stdout=stdout, stderr=b"adb error", returncode=returncode
                )
                with mock.patch.object(
                    self.adb_mod, "run_safe", return_value=fake_res
                ), mock.patch.object(self.adb_mod, "warning") as warn_mock:
                    lat, lng = conn.get_gps_location()

                self.assertEqual((lat, lng), (None, None))
                warn_mock.assert_called_once()
                self.assertIn(str(returncode), warn_mock.call_args[0][0])


if __name__ == "__main__":
    unittest.main()
