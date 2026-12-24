"""Regression tests for centralized unioned log mask ownership on BaseInput."""

import importlib
import io
import os
import queue
import struct
import sys
import threading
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


class _MemoryFile(io.BytesIO):
    def __init__(self):
        super().__init__()
        self.appending_to_file = False


class _BrokenPipePcapFile:
    def __init__(self):
        self.appending_to_file = False
        self.header_written = False
        self.closed = False

    def write(self, data):
        if not self.header_written:
            self.header_written = True
            return len(data)
        raise BrokenPipeError("simulated broken pipe")

    def close(self):
        self.closed = True


class TestBaseInputLogMasks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)

        cls._pycrate_stubs = _missing_pycrate_stubs()
        cls._patcher = mock.patch.dict(sys.modules, cls._pycrate_stubs)
        cls._patcher.start()

        cls.base_input_mod = importlib.import_module("qcsuper.inputs._base_input")
        cls.mixin_mod = importlib.import_module("qcsuper.modules._enable_log_mixin")
        cls.messages_mod = importlib.import_module("qcsuper.protocol.messages")
        cls.dlf_mod = importlib.import_module("qcsuper.modules.dlf_dump")
        cls.json_geo_mod = importlib.import_module("qcsuper.modules.json_geo_dump")
        cls.decoded_sibs_mod = importlib.import_module(
            "qcsuper.modules.decoded_sibs_dump"
        )
        cls.pcap_mod = importlib.import_module("qcsuper.modules.pcap_dump")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def _make_mock_input(self, equip_ranges=None):
        BaseInput = self.base_input_mod.BaseInput
        DIAG_LOG_CONFIG_F = self.messages_mod.DIAG_LOG_CONFIG_F
        LOG_CONFIG_DISABLE_OP = self.base_input_mod.LOG_CONFIG_DISABLE_OP
        LOG_CONFIG_RETRIEVE_ID_RANGES_OP = (
            self.mixin_mod.LOG_CONFIG_RETRIEVE_ID_RANGES_OP
        )
        LOG_CONFIG_SET_MASK_OP = self.mixin_mod.LOG_CONFIG_SET_MASK_OP
        LOG_CONFIG_SUCCESS_S = self.mixin_mod.LOG_CONFIG_SUCCESS_S

        if equip_ranges is None:
            # 5 non-zero equipment IDs covering 1X/DPL, WCDMA, GSM, UMTS, LTE/NR
            equip_ranges = {
                0x1: 2048,
                0x4: 512,
                0x5: 1024,
                0x7: 512,
                0xB: 2560,
            }

        class MockDiagInput(BaseInput):
            def __init__(self):
                super().__init__()
                self.DIAG_TIMEOUT = 2
                self.equip_ranges = dict(equip_ranges)
                self._rx_queue = queue.Queue()
                self._reader = None
                self.retrieve_ranges_calls = 0
                self.set_mask_calls = []
                self.active_masks = {}
                self.disable_calls = 0
                self.sent_requests = []
                self.disable_responses = []
                self.retrieve_ranges_responses = []
                self.set_mask_responses = {}

            def start_reader(self):
                self._reader = threading.Thread(target=self._read_thread, daemon=True)
                self._reader.start()

            def stop_reader(self):
                if self._reader is not None:
                    self._rx_queue.put(None)
                    self._reader.join(timeout=2)
                    self._reader = None

            def read_loop(self):
                while True:
                    packet = self._rx_queue.get()
                    if packet is None:
                        return
                    self.dispatch_received_diag_packet(packet)

            def push_log_packet(self, log_code, log_payload=b"\x00\x00\x00\x00"):
                inner_len = 12 + len(log_payload)
                inner_header = struct.pack("<HHQ", inner_len, log_code, 0)
                outer = struct.pack("<BBH", self.messages_mod.DIAG_LOG_F, 0, inner_len)
                self._rx_queue.put(outer + inner_header + log_payload)

            def send_request(self, req_opcode, req_payload):
                self.sent_requests.append((req_opcode, req_payload))

                if req_opcode == DIAG_LOG_CONFIG_F:
                    (op,) = struct.unpack_from("<3xI", req_payload)
                    if op == LOG_CONFIG_DISABLE_OP:
                        self.disable_calls += 1
                        if self.disable_responses:
                            resp = self.disable_responses.pop(0)
                        else:
                            resp = struct.pack(
                                "<B3xII",
                                DIAG_LOG_CONFIG_F,
                                LOG_CONFIG_DISABLE_OP,
                                LOG_CONFIG_SUCCESS_S,
                            )
                    elif op == LOG_CONFIG_RETRIEVE_ID_RANGES_OP:
                        self.retrieve_ranges_calls += 1
                        if self.retrieve_ranges_responses:
                            resp = self.retrieve_ranges_responses.pop(0)
                        else:
                            ranges = [self.equip_ranges.get(i, 0) for i in range(16)]
                            resp = struct.pack(
                                "<B3xII16I",
                                DIAG_LOG_CONFIG_F,
                                LOG_CONFIG_RETRIEVE_ID_RANGES_OP,
                                LOG_CONFIG_SUCCESS_S,
                                *ranges,
                            )
                    elif op == LOG_CONFIG_SET_MASK_OP:
                        _, equip_id, num_bits = struct.unpack_from(
                            "<3xIII", req_payload
                        )
                        mask_bytes = req_payload[struct.calcsize("<3xIII") :]
                        self.set_mask_calls.append((equip_id, num_bits, mask_bytes))
                        equip_queue = self.set_mask_responses.get(equip_id)
                        if equip_queue:
                            resp = equip_queue.pop(0)
                        else:
                            resp = struct.pack(
                                "<B3xII",
                                DIAG_LOG_CONFIG_F,
                                LOG_CONFIG_SET_MASK_OP,
                                LOG_CONFIG_SUCCESS_S,
                            )
                        if len(resp) >= struct.calcsize("<B3xII") and (
                            struct.unpack_from("<B3xII", resp)
                            == (
                                DIAG_LOG_CONFIG_F,
                                LOG_CONFIG_SET_MASK_OP,
                                LOG_CONFIG_SUCCESS_S,
                            )
                        ):
                            self.active_masks[equip_id] = mask_bytes
                    else:
                        raise AssertionError(f"Unexpected LOG_CONFIG op {op}")
                else:
                    resp = bytes([req_opcode]) + b"\x00" * 8

                self._rx_queue.put(resp)

            def bit_enabled(self, log_code):
                equip_id = log_code >> 12
                bit_idx = log_code & 0x0FFF
                mask = self.active_masks.get(equip_id, b"")
                byte_idx = bit_idx >> 3
                if byte_idx >= len(mask):
                    return False
                return bool((mask[byte_idx] >> (bit_idx & 7)) & 1)

        MockDiagInput.messages_mod = self.messages_mod
        inp = MockDiagInput()
        inp.start_reader()
        self.addCleanup(inp.stop_reader)
        return inp

    def test_pcap_ip_and_json_geo_or_decoded_sibs_preserve_ip_codes(self):
        ip_codes = [0x11EB, 0x1574, 0x1575]
        raw_codes = list(self.mixin_mod.TYPES_FOR_RAW_PACKET_LOGGING)

        for second_kind in ("json_geo", "decoded_sibs"):
            for reverse_order in (False, True):
                with self.subTest(second=second_kind, reverse_order=reverse_order):
                    inp = self._make_mock_input()
                    pcap = self.pcap_mod.PcapDumper(
                        inp, _MemoryFile(), False, False, True
                    )
                    if second_kind == "json_geo":
                        second = self.json_geo_mod.JsonGeoDumper(inp, io.StringIO())
                    else:
                        second = self.decoded_sibs_mod.DecodedSibsDumper(inp)

                    mods = [second, pcap] if reverse_order else [pcap, second]
                    for m in mods:
                        inp.add_module(m)

                    inp._init_modules()

                    for code in ip_codes:
                        self.assertTrue(
                            inp.bit_enabled(code),
                            f"IP code {hex(code)} was cleared",
                        )
                    for code in raw_codes:
                        self.assertTrue(
                            inp.bit_enabled(code),
                            f"Raw code {hex(code)} was cleared",
                        )

    def test_dlf_and_pcap_preserve_all_bits_regardless_of_order(self):
        for reverse_order in (False, True):
            with self.subTest(reverse_order=reverse_order):
                inp = self._make_mock_input()
                dlf = self.dlf_mod.DlfDumper(inp, _MemoryFile())
                pcap = self.pcap_mod.PcapDumper(inp, _MemoryFile(), False, False, False)

                mods = [pcap, dlf] if reverse_order else [dlf, pcap]
                for m in mods:
                    inp.add_module(m)

                inp._init_modules()

                self.assertTrue(inp.bit_enabled(0xB112))
                self.assertTrue(inp.bit_enabled(0xB0CB))
                self.assertTrue(inp.bit_enabled(0xB0C0))
                self.assertTrue(inp.bit_enabled(0x11EB))
                for equip_id, num_bits in inp.equip_ranges.items():
                    expected = self.mixin_mod.build_log_mask(
                        equip_id, num_bits, allowed_codes=None, bit_value=1
                    )
                    self.assertEqual(inp.active_masks[equip_id], expected)

    def test_startup_pcap_and_dlf_batched_single_range_query_and_mask_pass(self):
        inp = self._make_mock_input()
        pcap = self.pcap_mod.PcapDumper(inp, _MemoryFile(), False, False, False)
        dlf = self.dlf_mod.DlfDumper(inp, _MemoryFile())
        inp.add_module(pcap)
        inp.add_module(dlf)

        inp._init_modules()

        self.assertEqual(inp.retrieve_ranges_calls, 1)
        self.assertEqual(len(inp.set_mask_calls), len(inp.equip_ranges))
        seen_equip_ids = [eq for eq, _, _ in inp.set_mask_calls]
        self.assertEqual(len(seen_equip_ids), len(set(seen_equip_ids)))

    def test_remove_pcap_keeps_dlf_enabled_then_remove_dlf_zeroes_all(self):
        inp = self._make_mock_input()
        pcap = self.pcap_mod.PcapDumper(inp, _MemoryFile(), False, False, False)
        dlf = self.dlf_mod.DlfDumper(inp, _MemoryFile())
        inp.add_module(pcap)
        inp.add_module(dlf)
        inp._init_modules()

        writes_after_init = len(inp.set_mask_calls)

        inp.remove_module(pcap)
        self.assertEqual(len(inp.set_mask_calls), writes_after_init)
        self.assertTrue(inp.bit_enabled(0xB0C0))
        self.assertTrue(inp.bit_enabled(0xB112))

        inp.remove_module(dlf)
        for equip_id, num_bits in inp.equip_ranges.items():
            self.assertEqual(
                inp.active_masks[equip_id],
                bytes((num_bits + 7) // 8),
                f"Equipment ID {hex(equip_id)} was not zeroed",
            )

    def test_dynamic_add_and_remove_updates_only_changed_equipment_ids(self):
        inp = self._make_mock_input()
        json_geo = self.json_geo_mod.JsonGeoDumper(inp, io.StringIO())
        inp.add_module(json_geo)
        inp._init_modules()

        self.assertEqual(inp.retrieve_ranges_calls, 1)
        self.assertFalse(inp.bit_enabled(0x11EB))
        inp.set_mask_calls.clear()

        # Dynamically add PcapDumper with IP traffic: only equip_id 0x1 changes.
        pcap_ip = self.pcap_mod.PcapDumper(inp, _MemoryFile(), False, False, True)
        inp.add_module(pcap_ip)

        self.assertEqual(inp.retrieve_ranges_calls, 1)
        self.assertEqual([eq for eq, _, _ in inp.set_mask_calls], [0x1])
        self.assertTrue(inp.bit_enabled(0x11EB))
        self.assertTrue(inp.bit_enabled(0x1574))
        self.assertTrue(inp.bit_enabled(0x1575))
        inp.set_mask_calls.clear()

        # Dynamically remove PcapDumper: only equip_id 0x1 changes back to zero.
        inp.remove_module(pcap_ip)
        self.assertEqual([eq for eq, _, _ in inp.set_mask_calls], [0x1])
        self.assertFalse(inp.bit_enabled(0x11EB))
        self.assertTrue(inp.bit_enabled(0xB0C0))
        inp.set_mask_calls.clear()

        # Dynamically add DlfDumper: all 5 equipment IDs expand to all-1s.
        dlf = self.dlf_mod.DlfDumper(inp, _MemoryFile())
        inp.add_module(dlf)
        self.assertEqual(inp.retrieve_ranges_calls, 1)
        self.assertEqual({eq for eq, _, _ in inp.set_mask_calls}, set(inp.equip_ranges))
        self.assertTrue(inp.bit_enabled(0xB112))
        inp.set_mask_calls.clear()

        # Dynamically remove DlfDumper: reverts to JsonGeoDumper's restricted set.
        inp.remove_module(dlf)
        self.assertFalse(inp.bit_enabled(0xB112))
        self.assertTrue(inp.bit_enabled(0xB0C0))
        inp.set_mask_calls.clear()

        # Remove last module: zeroes all remaining non-zero equipment IDs.
        inp.remove_module(json_geo)
        for equip_id, num_bits in inp.equip_ranges.items():
            self.assertEqual(inp.active_masks[equip_id], bytes((num_bits + 7) // 8))

    def test_broken_pipe_on_read_thread_preserves_sibling_and_no_deadlock(self):
        inp = self._make_mock_input()
        pcap = self.pcap_mod.PcapDumper(inp, _BrokenPipePcapFile(), False, False, False)
        dlf_buf = _MemoryFile()
        dlf = self.dlf_mod.DlfDumper(inp, dlf_buf)

        dlf_received = threading.Event()
        orig_on_log = dlf.on_log

        def _tracking_on_log(*args, **kwargs):
            orig_on_log(*args, **kwargs)
            dlf_received.set()

        dlf.on_log = _tracking_on_log

        inp.add_module(pcap)
        inp.add_module(dlf)
        inp._init_modules()

        # Minimal valid LTE RRC OTA v2 log payload (log_type 0xB0C0):
        # base header '<BBBBH' + ext header '<HHBH' (channel_type=2 BCCH_DL_SCH)
        lte_rrc_payload = (
            struct.pack("<BBBBH", 2, 0, 0, 0, 100)
            + struct.pack("<HHBH", 0, 0, 2, 2)
            + b"\xaa\xbb"
        )
        inp.push_log_packet(0xB0C0, lte_rrc_payload)

        self.assertTrue(
            dlf_received.wait(timeout=2.0),
            "DlfDumper did not receive log packet after PcapDumper BrokenPipeError",
        )
        self.assertNotIn(pcap, inp.modules)
        self.assertIn(dlf, inp.modules)
        self.assertTrue(inp.bit_enabled(0xB0C0))
        self.assertTrue(inp.bit_enabled(0xB112))

    def test_broken_pipe_last_module_on_read_thread_zeroes_masks_async(self):
        inp = self._make_mock_input()
        pcap = self.pcap_mod.PcapDumper(inp, _BrokenPipePcapFile(), False, False, True)
        inp.add_module(pcap)
        inp._init_modules()

        shutdown_seen = threading.Event()

        def _wait_shutdown():
            with inp.shutdown_event:
                if inp.modules or any(any(m) for m in inp.active_masks.values()):
                    inp.shutdown_event.wait(timeout=2.0)
            shutdown_seen.set()

        waiter = threading.Thread(target=_wait_shutdown, daemon=True)
        waiter.start()

        lte_rrc_payload = (
            struct.pack("<BBBBH", 2, 0, 0, 0, 100)
            + struct.pack("<HHBH", 0, 0, 2, 2)
            + b"\xaa\xbb"
        )
        inp.push_log_packet(0xB0C0, lte_rrc_payload)

        self.assertTrue(
            shutdown_seen.wait(timeout=2.5),
            "shutdown_event was not notified after async mask zeroing",
        )
        waiter.join(timeout=1.0)
        self.assertEqual(inp.modules, [])
        for equip_id, num_bits in inp.equip_ranges.items():
            self.assertEqual(
                inp.active_masks[equip_id],
                bytes((num_bits + 7) // 8),
                f"Equipment ID {hex(equip_id)} was not zeroed on async detach",
            )

    def test_offline_input_without_send_request_never_sends_log_config(self):
        BaseInput = self.base_input_mod.BaseInput

        class OfflineInput(BaseInput):
            pass

        inp = OfflineInput()
        self.assertFalse(hasattr(inp, "send_request"))

        pcap = self.pcap_mod.PcapDumper(inp, _MemoryFile(), False, False, True)
        dlf = self.dlf_mod.DlfDumper(inp, _MemoryFile())
        inp.add_module(pcap)
        inp.add_module(dlf)

        inp._init_modules()
        self.assertTrue(inp.modules_already_initialized)
        self.assertIsNone(inp._log_type_to_mask_bitsize)

        # Adding/removing after init also does not require send_request.
        json_geo = self.json_geo_mod.JsonGeoDumper(inp, io.StringIO())
        inp.add_module(json_geo)
        inp.remove_module(pcap)
        inp.remove_module(dlf)
        inp.remove_module(json_geo)
        self.assertEqual(inp.modules, [])

    def test_retrieve_log_id_ranges_rejects_malformed_and_error_replies_then_retries(
        self,
    ):
        DIAG_LOG_CONFIG_F = self.messages_mod.DIAG_LOG_CONFIG_F
        DIAG_BAD_PARM_F = self.messages_mod.DIAG_BAD_PARM_F
        DIAG_BAD_LEN_F = self.messages_mod.DIAG_BAD_LEN_F
        LOG_CONFIG_RETRIEVE_ID_RANGES_OP = (
            self.mixin_mod.LOG_CONFIG_RETRIEVE_ID_RANGES_OP
        )
        LOG_CONFIG_SET_MASK_OP = self.mixin_mod.LOG_CONFIG_SET_MASK_OP
        LOG_CONFIG_SUCCESS_S = self.mixin_mod.LOG_CONFIG_SUCCESS_S

        cases = [
            (
                "diag_bad_parm_opcode",
                bytes([DIAG_BAD_PARM_F]) + b"\x73\x00\x00\x00",
                "DIAG_BAD_PARM_F",
            ),
            (
                "diag_bad_len_opcode",
                bytes([DIAG_BAD_LEN_F]),
                "DIAG_BAD_LEN_F",
            ),
            (
                "truncated_header_4_bytes",
                bytes([DIAG_LOG_CONFIG_F]) + b"\x00\x00\x00\x01",
                None,
            ),
            (
                "mismatched_operation",
                struct.pack(
                    "<B3xII16I",
                    DIAG_LOG_CONFIG_F,
                    LOG_CONFIG_SET_MASK_OP,
                    LOG_CONFIG_SUCCESS_S,
                    *([0] * 16),
                ),
                None,
            ),
            (
                "nonzero_status_header_only",
                struct.pack(
                    "<B3xII",
                    DIAG_LOG_CONFIG_F,
                    LOG_CONFIG_RETRIEVE_ID_RANGES_OP,
                    1,
                ),
                None,
            ),
            (
                "nonzero_status_with_ranges",
                struct.pack(
                    "<B3xII16I",
                    DIAG_LOG_CONFIG_F,
                    LOG_CONFIG_RETRIEVE_ID_RANGES_OP,
                    2,
                    *([256] * 16),
                ),
                None,
            ),
            (
                "truncated_ranges_27_bytes",
                struct.pack(
                    "<B3xII4I",
                    DIAG_LOG_CONFIG_F,
                    LOG_CONFIG_RETRIEVE_ID_RANGES_OP,
                    LOG_CONFIG_SUCCESS_S,
                    128,
                    256,
                    512,
                    1024,
                ),
                None,
            ),
        ]

        for label, bad_reply, expected_warn_substr in cases:
            with self.subTest(case=label):
                inp = self._make_mock_input(equip_ranges={0x1: 2048, 0xB: 2560})
                inp.retrieve_ranges_responses.append(bad_reply)
                dlf = self.dlf_mod.DlfDumper(inp, _MemoryFile())
                inp.add_module(dlf)

                with mock.patch.object(
                    self.base_input_mod, "warning"
                ) as warn_mock, mock.patch.object(
                    self.base_input_mod, "error"
                ) as err_mock:
                    inp._init_modules()

                self.assertEqual(inp.retrieve_ranges_calls, 1)
                self.assertIsNone(inp._log_type_to_mask_bitsize)
                self.assertEqual(inp.set_mask_calls, [])
                self.assertEqual(inp._active_log_masks, {})
                self.assertTrue(warn_mock.called)
                if expected_warn_substr is not None:
                    self.assertIn(expected_warn_substr, warn_mock.call_args[0][0])
                self.assertFalse(err_mock.called)

                # Subsequent sync retries range retrieval and programs all masks.
                inp._sync_log_masks()
                self.assertEqual(inp.retrieve_ranges_calls, 2)
                self.assertEqual(
                    inp._log_type_to_mask_bitsize, {0x1: 2048, 0xB: 2560}
                )
                self.assertEqual(
                    [eq for eq, _, _ in inp.set_mask_calls], [0x1, 0xB]
                )
                self.assertTrue(inp.bit_enabled(0xB0C0))
                self.assertTrue(inp.bit_enabled(0x11EB))

    def test_set_mask_malformed_and_error_replies_skip_cache_logging_and_retry(self):
        DIAG_LOG_CONFIG_F = self.messages_mod.DIAG_LOG_CONFIG_F
        DIAG_BAD_PARM_F = self.messages_mod.DIAG_BAD_PARM_F
        DIAG_BAD_LEN_F = self.messages_mod.DIAG_BAD_LEN_F
        LOG_CONFIG_RETRIEVE_ID_RANGES_OP = (
            self.mixin_mod.LOG_CONFIG_RETRIEVE_ID_RANGES_OP
        )
        LOG_CONFIG_SET_MASK_OP = self.mixin_mod.LOG_CONFIG_SET_MASK_OP
        LOG_CONFIG_SUCCESS_S = self.mixin_mod.LOG_CONFIG_SUCCESS_S

        cases = [
            (
                "diag_bad_parm_opcode",
                bytes([DIAG_BAD_PARM_F]) + b"\x73\x00\x00\x00",
                "DIAG_BAD_PARM_F",
            ),
            (
                "diag_bad_len_opcode",
                bytes([DIAG_BAD_LEN_F]),
                "DIAG_BAD_LEN_F",
            ),
            (
                "truncated_2_bytes",
                bytes([DIAG_LOG_CONFIG_F]) + b"\x00\x00",
                None,
            ),
            (
                "mismatched_operation",
                struct.pack(
                    "<B3xII",
                    DIAG_LOG_CONFIG_F,
                    LOG_CONFIG_RETRIEVE_ID_RANGES_OP,
                    LOG_CONFIG_SUCCESS_S,
                ),
                None,
            ),
            (
                "nonzero_status",
                struct.pack(
                    "<B3xII",
                    DIAG_LOG_CONFIG_F,
                    LOG_CONFIG_SET_MASK_OP,
                    1,
                ),
                None,
            ),
        ]

        for label, bad_reply, expected_warn_substr in cases:
            with self.subTest(case=label):
                inp = self._make_mock_input(
                    equip_ranges={0x1: 2048, 0x4: 512, 0xB: 2560}
                )
                inp.set_mask_responses[0x4] = [bad_reply]
                dlf = self.dlf_mod.DlfDumper(inp, _MemoryFile())
                inp.add_module(dlf)

                with mock.patch.object(
                    self.base_input_mod, "warning"
                ) as warn_mock, mock.patch.object(
                    self.base_input_mod, "info"
                ) as info_mock, mock.patch.object(
                    self.base_input_mod, "error"
                ) as err_mock:
                    inp._init_modules()

                self.assertTrue(warn_mock.called)
                if expected_warn_substr is not None:
                    warn_msg = warn_mock.call_args[0][0]
                    self.assertIn(expected_warn_substr, warn_msg)
                    self.assertIn("4", warn_msg)
                self.assertFalse(err_mock.called)
                self.assertEqual(
                    [eq for eq, _, _ in inp.set_mask_calls], [0x1, 0x4, 0xB]
                )
                self.assertIn(0x1, inp._active_log_masks)
                self.assertNotIn(0x4, inp._active_log_masks)
                self.assertIn(0xB, inp._active_log_masks)
                self.assertTrue(inp.bit_enabled(0x11EB))
                self.assertFalse(inp.bit_enabled(0x4000))
                self.assertTrue(inp.bit_enabled(0xB0C0))

                info_mock.assert_called_once()
                enabled_msg = info_mock.call_args[0][0]
                self.assertIn("(1)", enabled_msg)
                self.assertNotIn("(4)", enabled_msg)
                self.assertIn("(11)", enabled_msg)

                # Subsequent sync retries only the failed equipment ID.
                inp.set_mask_calls.clear()
                inp._sync_log_masks()
                self.assertEqual([eq for eq, _, _ in inp.set_mask_calls], [0x4])
                self.assertIn(0x4, inp._active_log_masks)
                self.assertTrue(inp.bit_enabled(0x4000))

    def test_teardown_clears_remaining_equipment_ids_after_per_equipment_error(self):
        DIAG_LOG_CONFIG_F = self.messages_mod.DIAG_LOG_CONFIG_F
        DIAG_BAD_PARM_F = self.messages_mod.DIAG_BAD_PARM_F
        DIAG_BAD_LEN_F = self.messages_mod.DIAG_BAD_LEN_F
        LOG_CONFIG_DISABLE_OP = self.base_input_mod.LOG_CONFIG_DISABLE_OP
        LOG_CONFIG_SET_MASK_OP = self.mixin_mod.LOG_CONFIG_SET_MASK_OP
        LOG_CONFIG_SUCCESS_S = self.mixin_mod.LOG_CONFIG_SUCCESS_S

        cases = [
            (
                "diag_bad_parm_opcode",
                bytes([DIAG_BAD_PARM_F]) + b"\x73\x00\x00\x00",
                "DIAG_BAD_PARM_F",
            ),
            (
                "diag_bad_len_opcode",
                bytes([DIAG_BAD_LEN_F]),
                "DIAG_BAD_LEN_F",
            ),
            (
                "truncated_2_bytes",
                bytes([DIAG_LOG_CONFIG_F]) + b"\x00\x00",
                None,
            ),
            (
                "mismatched_operation",
                struct.pack(
                    "<B3xII",
                    DIAG_LOG_CONFIG_F,
                    LOG_CONFIG_DISABLE_OP,
                    LOG_CONFIG_SUCCESS_S,
                ),
                None,
            ),
            (
                "nonzero_status",
                struct.pack(
                    "<B3xII",
                    DIAG_LOG_CONFIG_F,
                    LOG_CONFIG_SET_MASK_OP,
                    1,
                ),
                None,
            ),
        ]

        for label, bad_reply, expected_warn_substr in cases:
            with self.subTest(case=label):
                inp = self._make_mock_input(
                    equip_ranges={0x1: 2048, 0x4: 512, 0xB: 2560}
                )
                dlf = self.dlf_mod.DlfDumper(inp, _MemoryFile())
                inp.add_module(dlf)
                inp._init_modules()
                inp.set_mask_calls.clear()

                # Fail the middle equipment ID during teardown.
                inp.set_mask_responses[0x4] = [bad_reply]

                with mock.patch.object(
                    self.base_input_mod, "warning"
                ) as warn_mock, mock.patch.object(
                    self.base_input_mod, "error"
                ) as err_mock:
                    inp._deinit_modules()

                self.assertTrue(warn_mock.called)
                if expected_warn_substr is not None:
                    warn_msg = warn_mock.call_args[0][0]
                    self.assertIn(expected_warn_substr, warn_msg)
                    self.assertIn("4", warn_msg)
                self.assertFalse(err_mock.called)
                self.assertEqual(
                    [eq for eq, _, _ in inp.set_mask_calls], [0x1, 0x4, 0xB]
                )
                self.assertEqual(
                    inp.active_masks[0x1], bytes((2048 + 7) // 8)
                )
                self.assertEqual(
                    inp.active_masks[0xB], bytes((2560 + 7) // 8)
                )
                # Failed equipment ID was not cached as zeroed and is retried on next sync.
                self.assertNotEqual(
                    inp._active_log_masks[0x4], bytes((512 + 7) // 8)
                )

                inp.set_mask_calls.clear()
                inp._sync_log_masks()
                self.assertEqual([eq for eq, _, _ in inp.set_mask_calls], [0x4])
                self.assertEqual(inp.active_masks[0x4], bytes((512 + 7) // 8))

    def test_async_teardown_clears_remaining_equipment_ids_after_mismatched_reply(
        self,
    ):
        DIAG_LOG_CONFIG_F = self.messages_mod.DIAG_LOG_CONFIG_F
        LOG_CONFIG_DISABLE_OP = self.base_input_mod.LOG_CONFIG_DISABLE_OP
        LOG_CONFIG_SUCCESS_S = self.mixin_mod.LOG_CONFIG_SUCCESS_S

        inp = self._make_mock_input(
            equip_ranges={0x1: 2048, 0x4: 512, 0xB: 2560}
        )
        pcap = self.pcap_mod.PcapDumper(
            inp, _BrokenPipePcapFile(), False, False, True
        )
        inp.add_module(pcap)
        inp._init_modules()
        inp.set_mask_calls.clear()

        inp.set_mask_responses[0x1] = [
            struct.pack(
                "<B3xII",
                DIAG_LOG_CONFIG_F,
                LOG_CONFIG_DISABLE_OP,
                LOG_CONFIG_SUCCESS_S,
            )
        ]

        shutdown_seen = threading.Event()

        def _wait_shutdown():
            with inp.shutdown_event:
                if inp.modules or any(inp.active_masks.get(0xB, b"")):
                    inp.shutdown_event.wait(timeout=2.0)
            shutdown_seen.set()

        waiter = threading.Thread(target=_wait_shutdown, daemon=True)
        waiter.start()

        lte_rrc_payload = (
            struct.pack("<BBBBH", 2, 0, 0, 0, 100)
            + struct.pack("<HHBH", 0, 0, 2, 2)
            + b"\xaa\xbb"
        )
        inp.push_log_packet(0xB0C0, lte_rrc_payload)

        self.assertTrue(
            shutdown_seen.wait(timeout=2.5),
            "shutdown_event was not notified after async teardown with bad reply",
        )
        waiter.join(timeout=1.0)
        self.assertEqual(inp.modules, [])
        # Equipment ID 0xB was still cleared even though 0x1 returned a mismatched op.
        self.assertEqual(inp.active_masks[0xB], bytes((2560 + 7) // 8))
        self.assertNotEqual(inp._active_log_masks[0x1], bytes((2048 + 7) // 8))

    def test_startup_skips_initial_zero_masks_and_omits_unused_equipment_from_log(self):
        EnableLogMixin = self.mixin_mod.EnableLogMixin

        class LteOnlyModule(EnableLogMixin):
            limit_registered_logs = [0xB0C0, 0xB0E2]

            def on_log(self, log_type, log_payload, log_header, timestamp):
                pass

        inp = self._make_mock_input(
            equip_ranges={0x1: 2048, 0x4: 512, 0x5: 1024, 0xB: 2560, 0xC: 256}
        )
        mod = LteOnlyModule()
        inp.add_module(mod)

        with mock.patch.object(self.base_input_mod, "info") as info_mock:
            inp._init_modules()

        # Only 0xB has enabled bits; unused equipment IDs are not probed.
        self.assertEqual([eq for eq, _, _ in inp.set_mask_calls], [0xB])
        self.assertTrue(inp.bit_enabled(0xB0C0))
        self.assertTrue(inp.bit_enabled(0xB0E2))
        for unused_eq in (0x1, 0x4, 0x5, 0xC):
            self.assertNotIn(unused_eq, inp.active_masks)
            self.assertEqual(
                inp._active_log_masks[unused_eq],
                bytes((inp.equip_ranges[unused_eq] + 7) // 8),
            )

        info_mock.assert_called_once()
        enabled_msg = info_mock.call_args[0][0]
        self.assertIn("APPS/LTE/WIMAX (11)", enabled_msg)
        for unused_eq in (1, 4, 5, 12):
            self.assertNotIn(f"({unused_eq})", enabled_msg)

        # Removing the last module zeroes only previously enabled equipment IDs
        # and skips already-zero unused equipment IDs.
        inp.set_mask_calls.clear()
        inp.remove_module(mod)
        self.assertEqual([eq for eq, _, _ in inp.set_mask_calls], [0xB])
        self.assertEqual(inp.active_masks[0xB], bytes((2560 + 7) // 8))

    def test_failed_startup_disable_does_not_skip_zero_masks_or_log_as_enabled(self):
        DIAG_LOG_CONFIG_F = self.messages_mod.DIAG_LOG_CONFIG_F
        DIAG_BAD_CMD_F = self.messages_mod.DIAG_BAD_CMD_F
        LOG_CONFIG_DISABLE_OP = self.base_input_mod.LOG_CONFIG_DISABLE_OP
        EnableLogMixin = self.mixin_mod.EnableLogMixin

        class LteOnlyModule(EnableLogMixin):
            limit_registered_logs = [0xB0C0]

            def on_log(self, log_type, log_payload, log_header, timestamp):
                pass

        cases = [
            ("diag_bad_cmd_opcode", bytes([DIAG_BAD_CMD_F])),
            (
                "nonzero_status",
                struct.pack("<B3xII", DIAG_LOG_CONFIG_F, LOG_CONFIG_DISABLE_OP, 1),
            ),
            ("truncated_reply", bytes([DIAG_LOG_CONFIG_F]) + b"\x00\x00"),
        ]

        for label, bad_disable_reply in cases:
            with self.subTest(case=label):
                inp = self._make_mock_input(
                    equip_ranges={0x1: 2048, 0x4: 512, 0xB: 2560}
                )
                inp.disable_responses.append(bad_disable_reply)
                mod = LteOnlyModule()
                inp.add_module(mod)

                with mock.patch.object(self.base_input_mod, "info") as info_mock:
                    inp._init_modules()

                # Baseline is not assumed zeroed, so all equipment IDs are written.
                self.assertEqual(
                    [eq for eq, _, _ in inp.set_mask_calls], [0x1, 0x4, 0xB]
                )
                self.assertEqual(inp.active_masks[0x1], bytes((2048 + 7) // 8))
                self.assertEqual(inp.active_masks[0x4], bytes((512 + 7) // 8))
                self.assertTrue(inp.bit_enabled(0xB0C0))

                # Only equipment IDs with non-zero desired masks appear as enabled.
                info_mock.assert_called_once()
                enabled_msg = info_mock.call_args[0][0]
                self.assertIn("(11)", enabled_msg)
                self.assertNotIn("(1)", enabled_msg)
                self.assertNotIn("(4)", enabled_msg)

    def test_dynamic_update_isolates_diag_error_opcode_and_skips_zero_mask_logging(
        self,
    ):
        DIAG_BAD_PARM_F = self.messages_mod.DIAG_BAD_PARM_F
        DIAG_BAD_LEN_F = self.messages_mod.DIAG_BAD_LEN_F

        inp = self._make_mock_input(equip_ranges={0x1: 2048, 0x4: 512, 0xB: 2560})
        json_geo = self.json_geo_mod.JsonGeoDumper(inp, io.StringIO())
        inp.add_module(json_geo)
        inp._init_modules()
        inp.set_mask_calls.clear()

        # Dynamically adding PcapDumper(enable_ip=True) attempts 0x1; return DIAG_BAD_PARM_F.
        inp.set_mask_responses[0x1] = [bytes([DIAG_BAD_PARM_F])]
        pcap_ip = self.pcap_mod.PcapDumper(inp, _MemoryFile(), False, False, True)
        with mock.patch.object(
            self.base_input_mod, "warning"
        ) as warn_mock, mock.patch.object(
            self.base_input_mod, "error"
        ) as err_mock:
            inp.add_module(pcap_ip)

        self.assertTrue(warn_mock.called)
        self.assertIn("DIAG_BAD_PARM_F", warn_mock.call_args[0][0])
        self.assertFalse(err_mock.called)
        self.assertEqual([eq for eq, _, _ in inp.set_mask_calls], [0x1])
        self.assertFalse(inp.bit_enabled(0x11EB))
        # Cached mask for 0x1 remains all-zero so a subsequent sync retries it.
        inp.set_mask_calls.clear()
        inp._sync_log_masks()
        self.assertEqual([eq for eq, _, _ in inp.set_mask_calls], [0x1])
        self.assertTrue(inp.bit_enabled(0x11EB))

        # Removing pcap_ip zeroes 0x1 while json_geo stays active; zero-mask write
        # must NOT be logged under "Enabled logging for".
        inp.set_mask_calls.clear()
        with mock.patch.object(self.base_input_mod, "info") as info_mock:
            inp.remove_module(pcap_ip)
        self.assertEqual([eq for eq, _, _ in inp.set_mask_calls], [0x1])
        self.assertFalse(inp.bit_enabled(0x11EB))
        info_mock.assert_not_called()

        # Dynamic add of DlfDumper with DIAG_BAD_LEN_F on 0x4 still enables 0x1 and 0xB.
        inp.set_mask_calls.clear()
        inp.set_mask_responses[0x4] = [bytes([DIAG_BAD_LEN_F])]
        dlf = self.dlf_mod.DlfDumper(inp, _MemoryFile())
        with mock.patch.object(
            self.base_input_mod, "warning"
        ) as warn_mock, mock.patch.object(
            self.base_input_mod, "error"
        ) as err_mock:
            inp.add_module(dlf)

        self.assertTrue(warn_mock.called)
        self.assertIn("DIAG_BAD_LEN_F", warn_mock.call_args[0][0])
        self.assertFalse(err_mock.called)
        self.assertEqual([eq for eq, _, _ in inp.set_mask_calls], [0x1, 0x4, 0xB])
        self.assertTrue(inp.bit_enabled(0x11EB))
        self.assertTrue(inp.bit_enabled(0xB112))

    def test_send_recv_ignores_late_duplicate_retransmit_reply_for_next_request(self):
        DIAG_VERNO_F = self.messages_mod.DIAG_VERNO_F
        DIAG_EXT_MSG_CONFIG_F = self.messages_mod.DIAG_EXT_MSG_CONFIG_F

        inp = self._make_mock_input(equip_ranges={0xB: 2560})
        inp.DIAG_TIMEOUT = 0.06
        inp.DIAG_MAX_RETRANSMITS = 2

        verno_attempts = 0
        duplicate_sent = threading.Event()
        ext_reply_ready = threading.Event()

        def custom_send_request(req_opcode, req_payload):
            nonlocal verno_attempts
            inp.sent_requests.append((req_opcode, req_payload))
            if req_opcode == DIAG_VERNO_F:
                verno_attempts += 1
                if verno_attempts == 1:
                    # Attempt 1 reply arrives late, after attempt 2 is sent.
                    def _late_attempt1():
                        threading.Event().wait(0.08)
                        inp._rx_queue.put(bytes([DIAG_VERNO_F]) + b"attempt1")
                        # Attempt 2's duplicate reply arrives even later.
                        threading.Event().wait(0.04)
                        inp._rx_queue.put(bytes([DIAG_VERNO_F]) + b"attempt2")
                        duplicate_sent.set()

                    threading.Thread(target=_late_attempt1, daemon=True).start()
                return
            if req_opcode == DIAG_EXT_MSG_CONFIG_F:
                # Wait until the late duplicate VERNO reply is queued, then send real reply.
                def _ext_reply():
                    duplicate_sent.wait(timeout=1.0)
                    inp._rx_queue.put(bytes([DIAG_EXT_MSG_CONFIG_F]) + b"ext-ok")
                    ext_reply_ready.set()

                threading.Thread(target=_ext_reply, daemon=True).start()

        inp.send_request = custom_send_request

        with mock.patch.object(
            self.base_input_mod, "warning"
        ) as warn_mock, mock.patch.object(
            self.base_input_mod, "error"
        ) as err_mock:
            op1, pay1 = inp.send_recv(DIAG_VERNO_F, b"")
            self.assertIsNone(inp.raw_diag_response)
            self.assertFalse(inp._response_ready)
            self.assertEqual(op1, DIAG_VERNO_F)
            self.assertEqual(pay1, b"attempt1")
            self.assertEqual(verno_attempts, 2)

            # Next send_recv must not abort or wake with the stale VERNO reply.
            op2, pay2 = inp.send_recv(DIAG_EXT_MSG_CONFIG_F, b"\x05\x00\x00")

        self.assertTrue(ext_reply_ready.is_set())
        self.assertEqual(op2, DIAG_EXT_MSG_CONFIG_F)
        self.assertEqual(pay2, b"ext-ok")
        self.assertTrue(warn_mock.called)
        self.assertFalse(err_mock.called)
        self.assertIsNone(inp.raw_diag_response)

    def test_send_recv_ignores_spurious_wakeup_until_real_response(self):
        DIAG_VERNO_F = self.messages_mod.DIAG_VERNO_F

        inp = self._make_mock_input(equip_ranges={0xB: 2560})
        inp.DIAG_TIMEOUT = 0.4
        inp.DIAG_MAX_RETRANSMITS = 0

        def custom_send_request(req_opcode, req_payload):
            inp.sent_requests.append((req_opcode, req_payload))

            def _spurious_then_real():
                threading.Event().wait(0.02)
                with inp.event_diag_response_received:
                    inp.event_diag_response_received.notify_all()
                threading.Event().wait(0.02)
                with inp.event_diag_response_received:
                    inp.event_diag_response_received.notify_all()
                threading.Event().wait(0.03)
                inp._rx_queue.put(bytes([DIAG_VERNO_F]) + b"real-reply")

            threading.Thread(target=_spurious_then_real, daemon=True).start()

        inp.send_request = custom_send_request

        op, pay = inp.send_recv(DIAG_VERNO_F, b"")
        self.assertEqual(op, DIAG_VERNO_F)
        self.assertEqual(pay, b"real-reply")
        self.assertEqual(len(inp.sent_requests), 1)
        self.assertIsNone(inp.raw_diag_response)

    def test_dispatch_diag_response_drops_unsolicited_and_mismatched_replies(self):
        DIAG_VERNO_F = self.messages_mod.DIAG_VERNO_F
        DIAG_EXT_MSG_CONFIG_F = self.messages_mod.DIAG_EXT_MSG_CONFIG_F

        inp = self._make_mock_input(equip_ranges={0xB: 2560})
        inp.DIAG_TIMEOUT = 0.5
        inp.DIAG_MAX_RETRANSMITS = 0

        # Unsolicited reply when no request is in flight is dropped and logged.
        with mock.patch.object(self.base_input_mod, "warning") as warn_mock:
            inp.dispatch_diag_response(bytes([DIAG_VERNO_F]) + b"unsolicited")
        self.assertTrue(warn_mock.called)
        self.assertIsNone(inp.raw_diag_response)
        self.assertFalse(inp._response_ready)

        # Mismatched opcode during an active request is dropped; matching reply succeeds.
        def custom_send_request(req_opcode, req_payload):
            inp._rx_queue.put(bytes([DIAG_VERNO_F]) + b"wrong-opcode")
            inp._rx_queue.put(bytes([DIAG_EXT_MSG_CONFIG_F]) + b"right-opcode")

        inp.send_request = custom_send_request
        with mock.patch.object(self.base_input_mod, "warning") as warn_mock:
            op, pay = inp.send_recv(DIAG_EXT_MSG_CONFIG_F, b"")
        self.assertTrue(warn_mock.called)
        self.assertEqual(op, DIAG_EXT_MSG_CONFIG_F)
        self.assertEqual(pay, b"right-opcode")

    def test_sync_log_masks_rejects_late_wrong_equipment_reply_and_verifies_echoed_id(
        self,
    ):
        DIAG_LOG_CONFIG_F = self.messages_mod.DIAG_LOG_CONFIG_F
        LOG_CONFIG_SET_MASK_OP = self.mixin_mod.LOG_CONFIG_SET_MASK_OP
        LOG_CONFIG_SUCCESS_S = self.mixin_mod.LOG_CONFIG_SUCCESS_S

        # Part A: Late reply echoing equip 0x1 arrives when requesting equip 0x4,
        # followed by the real equip 0x4 reply.
        inp = self._make_mock_input(equip_ranges={0x1: 2048, 0x4: 512})
        orig_send = inp.send_request

        def send_with_late_equip_reply(req_opcode, req_payload):
            if req_opcode == DIAG_LOG_CONFIG_F:
                (op,) = struct.unpack_from("<3xI", req_payload)
                if op == LOG_CONFIG_SET_MASK_OP:
                    _, equip_id, num_bits = struct.unpack_from("<3xIII", req_payload)
                    mask_bytes = req_payload[struct.calcsize("<3xIII") :]
                    inp.sent_requests.append((req_opcode, req_payload))
                    inp.set_mask_calls.append((equip_id, num_bits, mask_bytes))
                    if equip_id == 0x4:
                        # Push stale reply for 0x1 first, then valid reply for 0x4.
                        inp._rx_queue.put(
                            struct.pack(
                                "<B3xIII",
                                DIAG_LOG_CONFIG_F,
                                LOG_CONFIG_SET_MASK_OP,
                                LOG_CONFIG_SUCCESS_S,
                                0x1,
                            )
                        )
                    inp._rx_queue.put(
                        struct.pack(
                            "<B3xIII",
                            DIAG_LOG_CONFIG_F,
                            LOG_CONFIG_SET_MASK_OP,
                            LOG_CONFIG_SUCCESS_S,
                            equip_id,
                        )
                    )
                    inp.active_masks[equip_id] = mask_bytes
                    return
            orig_send(req_opcode, req_payload)

        inp.send_request = send_with_late_equip_reply
        dlf = self.dlf_mod.DlfDumper(inp, _MemoryFile())
        inp.add_module(dlf)

        with mock.patch.object(self.base_input_mod, "warning") as warn_mock:
            inp._init_modules()

        self.assertTrue(warn_mock.called)
        self.assertIn(0x1, inp._active_log_masks)
        self.assertIn(0x4, inp._active_log_masks)

        # Part B: If _sync_log_masks receives a reply echoing equipment A while
        # configuring equipment B, equipment B must NOT be marked active.
        inp2 = self._make_mock_input(equip_ranges={0x1: 2048, 0x4: 512})
        inp2._log_type_to_mask_bitsize = {0x1: 2048, 0x4: 512}
        dlf2 = self.dlf_mod.DlfDumper(inp2, _MemoryFile())
        inp2.add_module(dlf2)

        def fake_send_recv(req_opcode, req_payload, accept_error=False, response_matcher=None):
            _, equip_id, _ = struct.unpack_from("<3xIII", req_payload)
            # Echo 0x1 even when asked for 0x4.
            echoed = 0x1
            return (
                DIAG_LOG_CONFIG_F,
                struct.pack(
                    "<3xIII",
                    LOG_CONFIG_SET_MASK_OP,
                    LOG_CONFIG_SUCCESS_S,
                    echoed,
                ),
            )

        with mock.patch.object(
            inp2, "send_recv", side_effect=fake_send_recv
        ), mock.patch.object(self.base_input_mod, "warning") as warn_mock:
            inp2._sync_log_masks()

        self.assertTrue(warn_mock.called)
        self.assertIn(0x1, inp2._active_log_masks)
        self.assertNotIn(0x4, inp2._active_log_masks)


if __name__ == "__main__":
    unittest.main()
