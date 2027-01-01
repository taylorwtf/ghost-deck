"""Regression tests for QCSuper SIGTERM handling, capture file flushing, and EOF teardown."""

import gzip
import importlib
import io
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
QCSUPER_SRC_DIR = os.path.join(REPO_ROOT, "deck", "lte", "qcsuper", "src")


def _ccitt_crc16(data):
    """Pure-Python CRC-16/X-25 matching crcmod.mkCrcFun(0x11021, initCrc=0, xorOut=0xFFFF)."""
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 1:
                crc = (crc >> 1) ^ 0x8408
            else:
                crc >>= 1
    return crc ^ 0xFFFF


def _hdlc_encapsulate(payload):
    payload = payload + struct.pack("<H", _ccitt_crc16(payload))
    payload = payload.replace(b"\x7d", b"\x7d\x5d").replace(b"\x7e", b"\x7d\x5e")
    return payload + b"\x7e"


def _hdlc_decapsulate(frame):
    assert frame.endswith(b"\x7e")
    raw = frame[:-1].replace(b"\x7d\x5e", b"\x7e").replace(b"\x7d\x5d", b"\x7d")
    assert len(raw) >= 3
    body, crc_bytes = raw[:-2], raw[-2:]
    assert struct.pack("<H", _ccitt_crc16(body)) == crc_bytes
    return body


def _make_lte_rrc_diag_frame(seq_byte):
    """Build a valid DIAG_LOG_F packet carrying an LTE RRC OTA v2 BCCH_DL_SCH log."""
    # DIAG_LOG_F = 0x10, LOG_LTE_RRC_OTA_MSG_LOG_C = 0xB0C0
    lte_rrc_payload = (
        struct.pack("<BBBBH", 2, 0, 0, 0, 100 + seq_byte)
        + struct.pack("<HHBH", 0, 0, 2, 4)
        + bytes([0xAA, 0xBB, 0xCC, seq_byte & 0xFF])
    )
    inner_len = 12 + len(lte_rrc_payload)
    inner_header = struct.pack("<HHQ", inner_len, 0xB0C0, seq_byte * 1000)
    outer = struct.pack("<BBH", 0x10, 0, inner_len)
    return outer + inner_header + lte_rrc_payload


def _parse_pcap(raw_bytes):
    """Parse a raw PCAP byte stream, asserting valid global header and exact record boundaries."""
    if len(raw_bytes) < 24:
        raise AssertionError(f"PCAP too short for global header: {len(raw_bytes)} bytes")
    magic, v_maj, v_min, thiszone, sigfigs, snaplen, linktype = struct.unpack_from(
        "<IHHiIII", raw_bytes, 0
    )
    assert magic == 0xA1B2C3D4, f"Bad PCAP magic: {hex(magic)}"
    assert (v_maj, v_min) == (2, 4), f"Bad PCAP version: {(v_maj, v_min)}"
    assert snaplen == 65535
    assert linktype == 101

    records = []
    offset = 24
    while offset < len(raw_bytes):
        assert offset + 16 <= len(raw_bytes), (
            f"Truncated PCAP record header at offset {offset} / {len(raw_bytes)}"
        )
        ts_sec, ts_usec, incl_len, orig_len = struct.unpack_from("<IIII", raw_bytes, offset)
        offset += 16
        assert incl_len == orig_len
        assert offset + incl_len <= len(raw_bytes), (
            f"Truncated PCAP record payload: need {incl_len}, have {len(raw_bytes) - offset}"
        )
        records.append((ts_sec, ts_usec, raw_bytes[offset : offset + incl_len]))
        offset += incl_len
    assert offset == len(raw_bytes)
    return records


def _parse_dlf(raw_bytes):
    """Parse a raw DLF byte stream, asserting exact record boundaries."""
    records = []
    offset = 0
    while offset < len(raw_bytes):
        assert offset + 12 <= len(raw_bytes), (
            f"Truncated DLF header at offset {offset} / {len(raw_bytes)}"
        )
        rec_len, log_code, log_time = struct.unpack_from("<HHQ", raw_bytes, offset)
        assert rec_len >= 12, f"Invalid DLF record length {rec_len}"
        assert offset + rec_len <= len(raw_bytes), (
            f"Truncated DLF payload: need {rec_len}, have {len(raw_bytes) - offset}"
        )
        records.append((log_code, log_time, raw_bytes[offset : offset + rec_len]))
        offset += rec_len
    assert offset == len(raw_bytes)
    return records


class _MockDiagUnixServer:
    """Minimal HDLC-framed mock DIAG server over a Unix domain socket."""

    DIAG_LOG_CONFIG_F = 0x73
    LOG_CONFIG_DISABLE_OP = 0
    LOG_CONFIG_RETRIEVE_ID_RANGES_OP = 1
    LOG_CONFIG_SET_MASK_OP = 3
    LOG_CONFIG_SUCCESS_S = 0

    def __init__(self, sock_path, num_frames=10, stall_after_frames=False):
        self.sock_path = sock_path
        self.num_frames = num_frames
        self.stall_after_frames = stall_after_frames
        self.equip_ranges = {0x1: 2048, 0x4: 512, 0x5: 1024, 0x7: 512, 0xB: 2560}
        self.active_masks = {}
        self.set_mask_history = []
        self.frames_sent = threading.Event()
        self.client_disconnected = threading.Event()
        self._stop = threading.Event()
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(sock_path)
        self._srv.listen(1)
        self._srv.settimeout(0.2)
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._conn = None

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def _serve(self):
        conn = None
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
                break
            except socket.timeout:
                continue
            except OSError:
                return
        if conn is None:
            return
        self._conn = conn
        conn.settimeout(0.2)
        buf = b""
        sent_log_frames = False

        try:
            while not self._stop.is_set():
                try:
                    chunk = conn.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf += chunk
                while b"\x7e" in buf:
                    raw, buf = buf.split(b"\x7e", 1)
                    if not raw:
                        continue
                    msg = _hdlc_decapsulate(raw + b"\x7e")
                    if sent_log_frames and self.stall_after_frames:
                        # Intentionally ignore teardown requests to simulate a stalled modem.
                        continue
                    self._handle_request(conn, msg)
                    if (
                        not sent_log_frames
                        and len(self.active_masks) == len(self.equip_ranges)
                        and any(any(m) for m in self.active_masks.values())
                    ):
                        for i in range(self.num_frames):
                            conn.sendall(_hdlc_encapsulate(_make_lte_rrc_diag_frame(i)))
                        sent_log_frames = True
                        self.frames_sent.set()
        finally:
            self.client_disconnected.set()
            try:
                conn.close()
            except OSError:
                pass

    def _handle_request(self, conn, msg):
        opcode, payload = msg[0], msg[1:]
        if opcode == self.DIAG_LOG_CONFIG_F:
            (op,) = struct.unpack_from("<3xI", payload)
            if op == self.LOG_CONFIG_DISABLE_OP:
                resp = struct.pack(
                    "<B3xII",
                    self.DIAG_LOG_CONFIG_F,
                    self.LOG_CONFIG_DISABLE_OP,
                    self.LOG_CONFIG_SUCCESS_S,
                )
            elif op == self.LOG_CONFIG_RETRIEVE_ID_RANGES_OP:
                ranges = [self.equip_ranges.get(i, 0) for i in range(16)]
                resp = struct.pack(
                    "<B3xII16I",
                    self.DIAG_LOG_CONFIG_F,
                    self.LOG_CONFIG_RETRIEVE_ID_RANGES_OP,
                    self.LOG_CONFIG_SUCCESS_S,
                    *ranges,
                )
            elif op == self.LOG_CONFIG_SET_MASK_OP:
                _, equip_id, num_bits = struct.unpack_from("<3xIII", payload)
                mask_bytes = payload[struct.calcsize("<3xIII") :]
                self.active_masks[equip_id] = mask_bytes
                self.set_mask_history.append((equip_id, num_bits, mask_bytes))
                resp = struct.pack(
                    "<B3xII",
                    self.DIAG_LOG_CONFIG_F,
                    self.LOG_CONFIG_SET_MASK_OP,
                    self.LOG_CONFIG_SUCCESS_S,
                )
            else:
                raise AssertionError(f"Unexpected LOG_CONFIG op {op}")
        else:
            resp = bytes([opcode]) + b"\x00" * 8
        conn.sendall(_hdlc_encapsulate(resp))


_SUBPROCESS_RUNNER = r"""
import importlib
import sys
import types

src_dir, sock_path, pcap_path, dlf_path, json_path, deinit_timeout = sys.argv[1:7]
sys.path.insert(0, src_dir)

# Provide pure-Python crcmod shim when crcmod is not installed in the test env.
try:
    import crcmod  # noqa: F401
except ImportError:
    crcmod_mod = types.ModuleType("crcmod")
    def _mkCrcFun(poly, initCrc=0, rev=True, xorOut=0):
        def _crc(data):
            crc = 0xFFFF
            for b in data:
                crc ^= b
                for _ in range(8):
                    crc = ((crc >> 1) ^ 0x8408) if (crc & 1) else (crc >> 1)
            return crc ^ 0xFFFF
        return _crc
    crcmod_mod.mkCrcFun = _mkCrcFun
    sys.modules["crcmod"] = crcmod_mod

# Provide minimal pycrate stubs when pycrate is absent.
try:
    importlib.import_module("pycrate_core.utils")
    importlib.import_module("pycrate_asn1dir.RRC3G")
except ImportError:
    pycrate_core = types.ModuleType("pycrate_core")
    pycrate_core_utils = types.ModuleType("pycrate_core.utils")
    pycrate_core_utils.pack_val = lambda *a, **k: b""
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
    sys.modules["pycrate_core"] = pycrate_core
    sys.modules["pycrate_core.utils"] = pycrate_core_utils
    sys.modules["pycrate_asn1dir"] = pycrate_asn1dir
    sys.modules["pycrate_asn1dir.RRC3G"] = rrc3g

from qcsuper.inputs.tcp_connector import TcpConnector
from qcsuper.modules._utils import FileType
from qcsuper.modules.dlf_dump import DlfDumper
from qcsuper.modules.json_geo_dump import JsonGeoDumper
from qcsuper.modules.pcap_dump import PcapDumper

diag_input = TcpConnector("unix:" + sock_path)
diag_input.DEINIT_TIMEOUT = float(deinit_timeout)
diag_input.add_module(PcapDumper(diag_input, FileType("ab")(pcap_path), False, False, False))
diag_input.add_module(DlfDumper(diag_input, FileType("ab")(dlf_path)))
if json_path:
    diag_input.add_module(JsonGeoDumper(diag_input, FileType("a")(json_path)))

try:
    diag_input.run()
finally:
    diag_input.dispose()
"""


def _missing_pycrate_stubs():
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


class TestQCSuperSigtermAndFlush(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_sys_path = list(sys.path)
        if QCSUPER_SRC_DIR not in sys.path:
            sys.path.insert(0, QCSUPER_SRC_DIR)
        cls._patcher = mock.patch.dict(sys.modules, _missing_pycrate_stubs())
        cls._patcher.start()
        cls.base_input_mod = importlib.import_module("qcsuper.inputs._base_input")
        cls.pcap_mod = importlib.import_module("qcsuper.modules.pcap_dump")
        cls.dlf_mod = importlib.import_module("qcsuper.modules.dlf_dump")
        cls.json_geo_mod = importlib.import_module("qcsuper.modules.json_geo_dump")
        cls.utils_mod = importlib.import_module("qcsuper.modules._utils")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="qcsuper_sigterm_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _spawn_qcsuper(self, sock_path, pcap_path, dlf_path, json_path="", deinit_timeout=2.5):
        return subprocess.Popen(
            [
                sys.executable,
                "-c",
                _SUBPROCESS_RUNNER,
                QCSUPER_SRC_DIR,
                sock_path,
                pcap_path,
                dlf_path,
                json_path,
                str(deinit_timeout),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def test_sigterm_flushes_small_pcap_dlf_json_and_disables_diag_masks(self):
        sock_path = os.path.join(self.tmpdir, "diag.sock")
        pcap_path = os.path.join(self.tmpdir, "cap.pcap")
        dlf_path = os.path.join(self.tmpdir, "cap.dlf")
        json_path = os.path.join(self.tmpdir, "cap.jsonl")

        server = _MockDiagUnixServer(sock_path, num_frames=10, stall_after_frames=False)
        server.start()
        self.addCleanup(server.stop)

        proc = self._spawn_qcsuper(sock_path, pcap_path, dlf_path, json_path)
        try:
            self.assertTrue(
                server.frames_sent.wait(timeout=3.0),
                "Mock DIAG server did not finish sending initial frames",
            )
            # Allow read thread to consume the 10 small frames (<8 KiB total).
            time.sleep(0.2)

            t0 = time.monotonic()
            proc.terminate()
            rc = proc.wait(timeout=5.0)
            elapsed = time.monotonic() - t0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        self.assertEqual(rc, 0, f"stderr: {proc.stderr.read().decode(errors='replace')}")
        self.assertLess(elapsed, 5.0)

        # Verify all modem DIAG log masks were zeroed cleanly during SIGTERM teardown.
        for equip_id, num_bits in server.equip_ranges.items():
            self.assertEqual(
                server.active_masks.get(equip_id),
                bytes((num_bits + 7) // 8),
                f"DIAG log mask for equip_id {hex(equip_id)} was not cleared on SIGTERM",
            )

        with open(pcap_path, "rb") as f:
            pcap_bytes = f.read()
        with open(dlf_path, "rb") as f:
            dlf_bytes = f.read()
        with open(json_path, "r", encoding="utf-8") as f:
            json_lines = [line for line in f.read().splitlines() if line.strip()]

        # Confirm the payloads are well below 8 KiB (previously lost on SIGTERM).
        self.assertLess(len(pcap_bytes), 8192)
        self.assertLess(len(dlf_bytes), 8192)

        pcap_records = _parse_pcap(pcap_bytes)
        dlf_records = _parse_dlf(dlf_bytes)
        self.assertEqual(len(pcap_records), 10)
        self.assertEqual(len(dlf_records), 10)
        self.assertEqual(len(json_lines), 10)
        for line in json_lines:
            obj = json.loads(line)
            self.assertEqual(obj["log_type"], 0xB0C0)

    def test_sigterm_closes_gzip_outputs_with_valid_trailers(self):
        sock_path = os.path.join(self.tmpdir, "diag_gz.sock")
        pcap_path = os.path.join(self.tmpdir, "cap.pcap.gz")
        dlf_path = os.path.join(self.tmpdir, "cap.dlf.gz")

        server = _MockDiagUnixServer(sock_path, num_frames=10, stall_after_frames=False)
        server.start()
        self.addCleanup(server.stop)

        proc = self._spawn_qcsuper(sock_path, pcap_path, dlf_path)
        try:
            self.assertTrue(server.frames_sent.wait(timeout=3.0))
            time.sleep(0.2)
            proc.terminate()
            rc = proc.wait(timeout=5.0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        self.assertEqual(rc, 0, f"stderr: {proc.stderr.read().decode(errors='replace')}")

        with gzip.open(pcap_path, "rb") as f:
            pcap_bytes = f.read()
        with gzip.open(dlf_path, "rb") as f:
            dlf_bytes = f.read()

        self.assertEqual(len(_parse_pcap(pcap_bytes)), 10)
        self.assertEqual(len(_parse_dlf(dlf_bytes)), 10)

    def test_sigterm_persists_files_even_when_diag_socket_stalls(self):
        sock_path = os.path.join(self.tmpdir, "diag_stall.sock")
        pcap_path = os.path.join(self.tmpdir, "stall.pcap")
        dlf_path = os.path.join(self.tmpdir, "stall.dlf")

        server = _MockDiagUnixServer(sock_path, num_frames=10, stall_after_frames=True)
        server.start()
        self.addCleanup(server.stop)

        proc = self._spawn_qcsuper(sock_path, pcap_path, dlf_path, deinit_timeout=1.0)
        try:
            self.assertTrue(server.frames_sent.wait(timeout=3.0))
            time.sleep(0.2)

            t0 = time.monotonic()
            proc.terminate()
            # Files must already be flushed to disk promptly even while remote
            # DIAG teardown is blocked on the stalled socket.
            deadline = time.monotonic() + 2.0
            flushed_early = False
            while time.monotonic() < deadline:
                try:
                    with open(pcap_path, "rb") as f:
                        p_raw = f.read()
                    with open(dlf_path, "rb") as f:
                        d_raw = f.read()
                    if len(_parse_pcap(p_raw)) == 10 and len(_parse_dlf(d_raw)) == 10:
                        flushed_early = True
                        break
                except (OSError, AssertionError):
                    pass
                time.sleep(0.05)

            self.assertTrue(
                flushed_early,
                "Buffered PCAP/DLF records were not flushed promptly when DIAG socket stalled",
            )
            rc = proc.wait(timeout=5.0)
            elapsed = time.monotonic() - t0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        self.assertEqual(rc, 0, f"stderr: {proc.stderr.read().decode(errors='replace')}")
        self.assertLess(elapsed, 5.0)

    def test_clean_eof_flushes_and_closes_modules_without_gc(self):
        BaseInput = self.base_input_mod.BaseInput
        pcap_path = os.path.join(self.tmpdir, "eof.pcap")
        dlf_path = os.path.join(self.tmpdir, "eof.dlf")
        json_path = os.path.join(self.tmpdir, "eof.jsonl")

        frames = [_make_lte_rrc_diag_frame(i) for i in range(5)]

        class _EofInput(BaseInput):
            def read_loop(self):
                for frame in frames:
                    self.dispatch_received_diag_packet(frame)
                # Return cleanly to simulate socket EOF.

        inp = _EofInput()
        pcap_file = self.utils_mod.FileType("ab")(pcap_path)
        dlf_file = self.utils_mod.FileType("ab")(dlf_path)
        json_file = self.utils_mod.FileType("a")(json_path)

        pcap_mod = self.pcap_mod.PcapDumper(inp, pcap_file, False, False, False)
        dlf_mod = self.dlf_mod.DlfDumper(inp, dlf_file)
        json_mod = self.json_geo_mod.JsonGeoDumper(inp, json_file)
        inp.add_module(pcap_mod)
        inp.add_module(dlf_mod)
        inp.add_module(json_mod)

        prev_handler = signal.getsignal(signal.SIGTERM)
        inp.run()

        # Verify previous SIGTERM handler is restored cleanly.
        self.assertEqual(signal.getsignal(signal.SIGTERM), prev_handler)
        # Verify clean EOF path ran even though read_thread_did_shutdown is True.
        self.assertTrue(inp.read_thread_did_shutdown)
        self.assertEqual(inp.modules, [])
        # Strong references to modules are still held, yet files must already be closed.
        self.assertTrue(pcap_file.closed)
        self.assertTrue(dlf_file.closed)
        self.assertTrue(json_file.closed)

        with open(pcap_path, "rb") as f:
            self.assertEqual(len(_parse_pcap(f.read())), 5)
        with open(dlf_path, "rb") as f:
            self.assertEqual(len(_parse_dlf(f.read())), 5)
        with open(json_path, "r", encoding="utf-8") as f:
            self.assertEqual(len(f.read().splitlines()), 5)

        # Idempotent close and post-close on_log must not raise.
        pcap_mod.close()
        dlf_mod.close()
        json_mod.close()
        extra_inner = _make_lte_rrc_diag_frame(99)[4:]
        pcap_mod.on_log(0xB0C0, extra_inner[12:], extra_inner[:12], 1.0)
        dlf_mod.on_log(0xB0C0, extra_inner[12:], extra_inner[:12], 1.0)
        json_mod.on_log(0xB0C0, extra_inner[12:], extra_inner[:12], 1.0)

    def test_run_on_non_main_thread_does_not_fail_signal_registration(self):
        BaseInput = self.base_input_mod.BaseInput
        dlf_path = os.path.join(self.tmpdir, "worker.dlf")
        frame = _make_lte_rrc_diag_frame(7)

        class _WorkerInput(BaseInput):
            def read_loop(self):
                self.dispatch_received_diag_packet(frame)

        inp = _WorkerInput()
        dlf_file = self.utils_mod.FileType("ab")(dlf_path)
        inp.add_module(self.dlf_mod.DlfDumper(inp, dlf_file))

        errors = []

        def _worker():
            try:
                inp.run()
            except Exception as exc:
                errors.append(exc)

        t = threading.Thread(target=_worker)
        t.start()
        t.join(timeout=3.0)

        self.assertEqual(errors, [])
        self.assertTrue(dlf_file.closed)
        with open(dlf_path, "rb") as f:
            self.assertEqual(len(_parse_dlf(f.read())), 1)

    def test_pcap_header_flushed_immediately_and_bounded_record_flush(self):
        BaseInput = self.base_input_mod.BaseInput
        pcap_path = os.path.join(self.tmpdir, "immediate.pcap")
        dlf_path = os.path.join(self.tmpdir, "immediate.dlf")

        inp = BaseInput()
        pcap_file = self.utils_mod.FileType("ab")(pcap_path)
        dlf_file = self.utils_mod.FileType("ab")(dlf_path)
        pcap_mod = self.pcap_mod.PcapDumper(inp, pcap_file, False, False, False)
        dlf_mod = self.dlf_mod.DlfDumper(inp, dlf_file)
        self.addCleanup(pcap_mod.close)
        self.addCleanup(dlf_mod.close)

        # Immediately after PcapDumper.__init__ (before any packet or close),
        # the 24-byte PCAP global header must already be flushed to disk.
        with open(pcap_path, "rb") as f:
            initial_bytes = f.read()
        self.assertEqual(len(initial_bytes), 24)
        self.assertEqual(_parse_pcap(initial_bytes), [])

        # Write FLUSH_RECORD_INTERVAL + 1 records (1st flushes immediately,
        # next FLUSH_RECORD_INTERVAL flush on threshold) without calling close().
        count = self.dlf_mod.DlfDumper.FLUSH_RECORD_INTERVAL + 1
        for i in range(count):
            frame = _make_lte_rrc_diag_frame(i)
            # Extract inner header + payload from DIAG_LOG_F frame.
            inner = frame[4:]
            pcap_mod.on_log(0xB0C0, inner[12:], inner[:12], float(1000 + i))
            dlf_mod.on_log(0xB0C0, inner[12:], inner[:12], float(1000 + i))

        with open(pcap_path, "rb") as f:
            self.assertEqual(len(_parse_pcap(f.read())), count)
        with open(dlf_path, "rb") as f:
            self.assertEqual(len(_parse_dlf(f.read())), count)

    def test_lte_watch_terminate_proc_sends_sigint_and_clears_diag_masks(self):
        lte_dir = os.path.join(REPO_ROOT, "deck", "lte")
        if lte_dir not in sys.path:
            sys.path.insert(0, lte_dir)
        lte_watch = importlib.import_module("lte_watch")

        sock_path = os.path.join(self.tmpdir, "diag_sigint.sock")
        pcap_path = os.path.join(self.tmpdir, "sigint.pcap")
        dlf_path = os.path.join(self.tmpdir, "sigint.dlf")

        server = _MockDiagUnixServer(sock_path, num_frames=10, stall_after_frames=False)
        server.start()
        self.addCleanup(server.stop)

        proc = self._spawn_qcsuper(sock_path, pcap_path, dlf_path)
        try:
            self.assertTrue(
                server.frames_sent.wait(timeout=3.0),
                "Mock DIAG server did not finish sending initial frames",
            )
            time.sleep(0.2)

            t0 = time.monotonic()
            lte_watch._terminate_proc(proc)
            elapsed = time.monotonic() - t0
            rc = proc.returncode
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        self.assertEqual(rc, 0, f"stderr: {proc.stderr.read().decode(errors='replace')}")
        self.assertLess(elapsed, 5.0)
        for equip_id, num_bits in server.equip_ranges.items():
            self.assertEqual(
                server.active_masks.get(equip_id),
                bytes((num_bits + 7) // 8),
                f"DIAG log mask for equip_id {hex(equip_id)} was not cleared on SIGINT",
            )

        with open(pcap_path, "rb") as f:
            self.assertEqual(len(_parse_pcap(f.read())), 10)
        with open(dlf_path, "rb") as f:
            self.assertEqual(len(_parse_dlf(f.read())), 10)

    def test_filetype_unbuffered_only_for_regular_binary_outputs(self):
        FileType = self.utils_mod.FileType

        pcap_path = os.path.join(self.tmpdir, "raw.pcap")
        dlf_path = os.path.join(self.tmpdir, "raw.dlf")
        gz_path = os.path.join(self.tmpdir, "comp.pcap.gz")
        txt_path = os.path.join(self.tmpdir, "geo.jsonl")

        with FileType("ab")(pcap_path) as fh:
            self.assertIsInstance(fh, io.FileIO)
        with FileType("ab")(dlf_path) as fh:
            self.assertIsInstance(fh, io.FileIO)
        with FileType("rb")(dlf_path) as fh:
            self.assertIsInstance(fh, io.BufferedReader)
        with FileType("a")(txt_path) as fh:
            self.assertIsInstance(fh, io.TextIOWrapper)
        with FileType("ab")(gz_path) as fh:
            self.assertIsInstance(fh, gzip.GzipFile)

    def test_unbuffered_writes_persist_ten_small_dlf_and_pcap_records_immediately(self):
        BaseInput = self.base_input_mod.BaseInput
        pcap_path = os.path.join(self.tmpdir, "unbuf.pcap")
        dlf_path = os.path.join(self.tmpdir, "unbuf.dlf")

        inp = BaseInput()
        pcap_file = self.utils_mod.FileType("ab")(pcap_path)
        dlf_file = self.utils_mod.FileType("ab")(dlf_path)
        self.assertIsInstance(pcap_file, io.FileIO)
        self.assertIsInstance(dlf_file, io.FileIO)

        # Wrap write() to count syscalls per record while still writing unbuffered.
        class _CountingFile:
            def __init__(self, inner):
                self._inner = inner
                self.appending_to_file = inner.appending_to_file
                self.write_sizes = []

            @property
            def closed(self):
                return self._inner.closed

            def write(self, data):
                self.write_sizes.append(len(data))
                return self._inner.write(data)

            def flush(self):
                return self._inner.flush()

            def close(self):
                return self._inner.close()

        pcap_wrapped = _CountingFile(pcap_file)
        dlf_wrapped = _CountingFile(dlf_file)
        pcap_mod = self.pcap_mod.PcapDumper(inp, pcap_wrapped, False, False, False)
        dlf_mod = self.dlf_mod.DlfDumper(inp, dlf_wrapped)
        self.addCleanup(pcap_mod.close)
        self.addCleanup(dlf_mod.close)

        # 10 small DLF records of 32 bytes each (12-byte header + 20-byte payload) = 320 bytes.
        # Plus 10 LTE RRC PCAP packets written without calling flush() or close().
        for i in range(10):
            dlf_payload = bytes([i]) * 20
            dlf_header = struct.pack("<HHQ", 32, 0xB0C0, i * 1000)
            dlf_mod.on_log(0xB0C0, dlf_payload, dlf_header, float(1000 + i))

            frame = _make_lte_rrc_diag_frame(i)
            inner = frame[4:]
            pcap_mod.on_log(0xB0C0, inner[12:], inner[:12], float(1000 + i))

        # 100% of bytes must be on disk immediately without waiting for process exit or close().
        with open(dlf_path, "rb") as f:
            dlf_raw = f.read()
        self.assertEqual(len(dlf_raw), 320)
        self.assertEqual(len(_parse_dlf(dlf_raw)), 10)
        self.assertEqual(dlf_wrapped.write_sizes, [32] * 10)

        with open(pcap_path, "rb") as f:
            pcap_raw = f.read()
        pcap_records = _parse_pcap(pcap_raw)
        self.assertEqual(len(pcap_records), 10)
        # 1 write for 24-byte global header + 1 write per packet record.
        self.assertEqual(len(pcap_wrapped.write_sizes), 11)
        self.assertEqual(pcap_wrapped.write_sizes[0], 24)
        self.assertEqual(sum(pcap_wrapped.write_sizes), len(pcap_raw))


if __name__ == "__main__":
    unittest.main()
