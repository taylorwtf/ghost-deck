# -*- encoding: Utf-8 -*-
import logging
import sys
import types
from os.path import dirname, realpath
from unittest import TestCase

TESTS_DIR = dirname(realpath(__file__))
MODULE_DIR = dirname(TESTS_DIR)
SRC_DIR = dirname(MODULE_DIR)

if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

try:
    import crcmod  # noqa: F401
except ImportError:
    _crcmod_stub = types.ModuleType('crcmod')
    _crcmod_stub.mkCrcFun = lambda *args, **kwargs: lambda data: 0
    sys.modules['crcmod'] = _crcmod_stub

from qcsuper.inputs._base_input import BaseInput
from qcsuper.inputs._hdlc_mixin import HdlcMixin
from qcsuper.protocol.messages import DIAG_EXT_MSG_F, DIAG_VERNO_F

"""
    This file is an include file.

    It should be run from the "tests.py" entry point
    located into the current directory.

    It verifies that hot-path DIAG dispatch and HDLC framing debug() calls
    skip repr() / slicing / % formatting when debug logging is disabled,
    and emit exact debug messages when DEBUG logging is enabled.
"""


class _TrackingBytes(bytes):
    """bytes subclass that records __repr__ and slice __getitem__ calls."""

    def __new__(cls, data, tracker=None):
        obj = super().__new__(cls, data)
        obj._tracker = (
            tracker if tracker is not None else {'repr': 0, 'slice': 0}
        )
        return obj

    def __repr__(self):
        self._tracker['repr'] += 1
        return bytes.__repr__(self)

    def __getitem__(self, key):
        result = super().__getitem__(key)
        if isinstance(key, slice):
            self._tracker['slice'] += 1
            return _TrackingBytes(result, self._tracker)
        return result


class _RecordingHandler(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


class _DummyModule:
    def __init__(self):
        self.logs = []
        self.messages = []

    def on_log(self, log_type, log_payload, log_header, timestamp):
        self.logs.append((log_type, log_payload, log_header, timestamp))

    def on_message(self, opcode, payload):
        self.messages.append((opcode, payload))


class DiagDebugLoggingTests(TestCase):
    def setUp(self):
        self.root_logger = logging.getLogger()
        self._orig_level = self.root_logger.level
        self._orig_handlers = list(self.root_logger.handlers)
        self.handler = _RecordingHandler()
        self.root_logger.addHandler(self.handler)

    def tearDown(self):
        self.root_logger.removeHandler(self.handler)
        self.root_logger.setLevel(self._orig_level)
        self.root_logger.handlers[:] = self._orig_handlers

    def test_info_level_skips_formatting_for_all_four_methods(self):
        self.root_logger.setLevel(logging.INFO)
        base_input = BaseInput()
        module = _DummyModule()
        base_input.add_module(module)
        hdlc = HdlcMixin()

        # 1. dispatch_diag_response
        resp_tracker = {'repr': 0, 'slice': 0}
        resp_packet = _TrackingBytes(
            bytes([DIAG_VERNO_F]) + b'\x01\x02\x03', resp_tracker
        )
        base_input.dispatch_diag_response(resp_packet)
        self.assertEqual(resp_tracker['repr'], 0)
        self.assertEqual(resp_tracker['slice'], 0)
        self.assertEqual(base_input.raw_diag_response, resp_packet)

        # 2. dispatch_diag_log
        log_tracker = {'repr': 0, 'slice': 0}
        log_payload = _TrackingBytes(b'\xaa\xbb\xcc\xdd', log_tracker)
        base_input.dispatch_diag_log(0xB0C0, log_payload, b'\x00' * 12, 1.25)
        self.assertEqual(log_tracker['repr'], 0)
        self.assertEqual(len(module.logs), 1)
        self.assertEqual(module.logs[0][0], 0xB0C0)
        self.assertEqual(module.logs[0][1], log_payload)

        # 3. dispatch_diag_message
        msg_tracker = {'repr': 0, 'slice': 0}
        msg_payload = _TrackingBytes(b'\x10\x20\x30', msg_tracker)
        base_input.dispatch_diag_message(DIAG_EXT_MSG_F, msg_payload)
        self.assertEqual(msg_tracker['repr'], 0)
        self.assertEqual(len(module.messages), 1)
        self.assertEqual(module.messages[0], (DIAG_EXT_MSG_F, msg_payload))

        # 4. hdlc_encapsulate
        req_tracker = {'repr': 0, 'slice': 0}
        req_payload = _TrackingBytes(
            bytes([DIAG_VERNO_F]) + b'\x04\x05', req_tracker
        )
        framed_info = hdlc.hdlc_encapsulate(req_payload)
        self.assertEqual(req_tracker['repr'], 0)
        self.assertEqual(req_tracker['slice'], 0)
        self.assertTrue(framed_info.endswith(hdlc.TRAILER_CHAR))

        self.assertEqual(self.handler.messages, [])

    def test_debug_level_emits_exact_messages_for_all_four_methods(self):
        self.root_logger.setLevel(logging.DEBUG)
        base_input = BaseInput()
        module = _DummyModule()
        base_input.add_module(module)
        hdlc = HdlcMixin()

        resp_packet = bytes([DIAG_VERNO_F]) + b'\x01\x02\x03'
        base_input.dispatch_diag_response(resp_packet)

        log_payload = b'\xaa\xbb\xcc\xdd'
        base_input.dispatch_diag_log(0xB0C0, log_payload, b'\x00' * 12, 1.25)

        msg_payload = b'\x10\x20\x30'
        base_input.dispatch_diag_message(DIAG_EXT_MSG_F, msg_payload)

        req_payload = bytes([DIAG_VERNO_F]) + b'\x04\x05'
        framed_debug = hdlc.hdlc_encapsulate(req_payload)

        self.assertEqual(
            self.handler.messages,
            [
                "[<] Received response DIAG_VERNO_F of length 3: b'\\x01\\x02\\x03'",
                "[<] Received log 0xb0c0 of length 4: b'\\xaa\\xbb\\xcc\\xdd'",
                "[<] Received message with opcode DIAG_EXT_MSG_F of length 3: b'\\x10 0'",
                "[>] Sending request DIAG_VERNO_F of length 2: b'\\x04\\x05'",
            ],
        )

        # Verify HDLC output is identical regardless of log level
        self.root_logger.setLevel(logging.INFO)
        framed_info = hdlc.hdlc_encapsulate(req_payload)
        self.assertEqual(framed_debug, framed_info)

    def test_runtime_log_level_toggle(self):
        base_input = BaseInput()
        tracker = {'repr': 0, 'slice': 0}
        payload = _TrackingBytes(b'\xde\xad\xbe\xef', tracker)

        # Start at INFO: skipped
        self.root_logger.setLevel(logging.INFO)
        base_input.dispatch_diag_log(0xB0C0, payload, b'\x00' * 12, 0.0)
        self.assertEqual(tracker['repr'], 0)
        self.assertEqual(len(self.handler.messages), 0)

        # Switch to DEBUG at runtime: emitted immediately
        self.root_logger.setLevel(logging.DEBUG)
        base_input.dispatch_diag_log(0xB0C0, payload, b'\x00' * 12, 0.0)
        self.assertEqual(tracker['repr'], 1)
        self.assertEqual(len(self.handler.messages), 1)
        self.assertEqual(
            self.handler.messages[0],
            "[<] Received log 0xb0c0 of length 4: b'\\xde\\xad\\xbe\\xef'",
        )

        # Switch back to INFO: skipped again
        self.root_logger.setLevel(logging.INFO)
        base_input.dispatch_diag_log(0xB0C0, payload, b'\x00' * 12, 0.0)
        self.assertEqual(tracker['repr'], 1)
        self.assertEqual(len(self.handler.messages), 1)
