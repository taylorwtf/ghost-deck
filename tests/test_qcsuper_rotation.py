"""Tests for in-process QCSuper PCAP/DLF rotation, SIGHUP/SIGTERM handling, and lte_watch supervision."""

import importlib
import json
import os
import re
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
LTE_DIR = os.path.join(REPO_ROOT, "deck", "lte")
QCSUPER_SRC_DIR = os.path.join(LTE_DIR, "qcsuper", "src")

if LTE_DIR not in sys.path:
    sys.path.insert(0, LTE_DIR)

import lte_watch  # noqa: E402


def _ccitt_crc16(data):
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = ((crc >> 1) ^ 0x8408) if (crc & 1) else (crc >> 1)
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


def _make_lte_rrc_diag_frame(seq):
    """Build a valid DIAG_LOG_F packet carrying an LTE RRC OTA v2 BCCH_DL_SCH log with seq tag."""
    lte_rrc_payload = (
        struct.pack("<BBBBH", 2, 0, 0, 0, 100 + (seq & 0xFF))
        + struct.pack("<HHBH", 0, 0, 2, 4)
        + struct.pack(">I", seq)
    )
    inner_len = 12 + len(lte_rrc_payload)
    inner_header = struct.pack("<HHQ", inner_len, 0xB0C0, seq * 1000)
    outer = struct.pack("<BBH", 0x10, 0, inner_len)
    return outer + inner_header + lte_rrc_payload


def _parse_pcap(raw_bytes):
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
        pkt = raw_bytes[offset : offset + incl_len]
        # Last 4 bytes of GSMTAP payload carry our big-endian uint32 seq tag.
        seq = struct.unpack(">I", pkt[-4:])[0]
        records.append((ts_sec, ts_usec, seq, pkt))
        offset += incl_len
    assert offset == len(raw_bytes)
    return records


def _parse_dlf(raw_bytes):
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
        rec = raw_bytes[offset : offset + rec_len]
        seq = struct.unpack(">I", rec[-4:])[0]
        records.append((log_code, log_time, seq, rec))
        offset += rec_len
    assert offset == len(raw_bytes)
    return records


class _StreamingMockDiagServer:
    """HDLC mock DIAG server that tracks connections, mask programming, and streams frames on demand."""

    DIAG_LOG_CONFIG_F = 0x73
    LOG_CONFIG_DISABLE_OP = 0
    LOG_CONFIG_RETRIEVE_ID_RANGES_OP = 1
    LOG_CONFIG_SET_MASK_OP = 3
    LOG_CONFIG_SUCCESS_S = 0

    def __init__(self, sock_path):
        self.sock_path = sock_path
        self.equip_ranges = {0x1: 2048, 0x4: 512, 0x5: 1024, 0x7: 512, 0xB: 2560}
        self.active_masks = {}
        self.retrieve_ranges_calls = 0
        self.set_mask_enable_calls = 0
        self.set_mask_disable_calls = 0
        self.accept_count = 0
        self.masks_ready = threading.Event()
        self.client_disconnected = threading.Event()
        self._stop = threading.Event()
        self._conn_lock = threading.Lock()
        self._conn = None
        self._srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._srv.bind(sock_path)
        self._srv.listen(4)
        self._srv.settimeout(0.1)
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        with self._conn_lock:
            conn = self._conn
            self._conn = None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        try:
            self._srv.close()
        except OSError:
            pass
        self._thread.join(timeout=2.0)

    def send_frame(self, seq):
        with self._conn_lock:
            conn = self._conn
            if conn is None:
                raise RuntimeError("No client connected")
            conn.sendall(_hdlc_encapsulate(_make_lte_rrc_diag_frame(seq)))

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.accept_count += 1
            with self._conn_lock:
                self._conn = conn
            conn.settimeout(0.1)
            buf = b""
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
                        self._handle_request(conn, msg)
                        if (
                            not self.masks_ready.is_set()
                            and len(self.active_masks) == len(self.equip_ranges)
                            and any(any(m) for m in self.active_masks.values())
                        ):
                            self.masks_ready.set()
            finally:
                with self._conn_lock:
                    if self._conn is conn:
                        self._conn = None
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
                self.retrieve_ranges_calls += 1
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
                if any(mask_bytes):
                    self.set_mask_enable_calls += 1
                else:
                    self.set_mask_disable_calls += 1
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
        with self._conn_lock:
            conn.sendall(_hdlc_encapsulate(resp))


_CLI_SUBPROCESS_RUNNER = r"""
import importlib
import sys
import types

src_dir = sys.argv[1]
cli_args = sys.argv[2:]
sys.path.insert(0, src_dir)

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

try:
    import serial  # noqa: F401
except ImportError:
    serial_mod = types.ModuleType("serial")
    serial_mod.Serial = object
    serial_tools = types.ModuleType("serial.tools")
    serial_list_ports = types.ModuleType("serial.tools.list_ports")
    serial_list_ports.comports = lambda: []
    serial_tools.list_ports = serial_list_ports
    serial_mod.tools = serial_tools
    sys.modules["serial"] = serial_mod
    sys.modules["serial.tools"] = serial_tools
    sys.modules["serial.tools.list_ports"] = serial_list_ports

try:
    import usb  # noqa: F401
except ImportError:
    class _StubMod(types.ModuleType):
        def __getattr__(self, name):
            return lambda *a, **k: None
    usb_mod = _StubMod("usb")
    usb_core = _StubMod("usb.core")
    usb_util = _StubMod("usb.util")
    usb_core.find = lambda *a, **k: []
    usb_core.USBError = Exception
    usb_core.NoBackendError = Exception
    usb_mod.core = usb_core
    usb_mod.util = usb_util
    sys.modules["usb"] = usb_mod
    sys.modules["usb.core"] = usb_core
    sys.modules["usb.util"] = usb_util

sys.argv = ["qcsuper.py"] + cli_args
from qcsuper.main import main
sys.exit(main())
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


class TestQCSuperRotation(unittest.TestCase):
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
        cls.utils_mod = importlib.import_module("qcsuper.modules._utils")

    @classmethod
    def tearDownClass(cls):
        cls._patcher.stop()
        sys.path[:] = cls._orig_sys_path

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="qcsuper_rotate_test_")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _spawn_qcsuper_cli(self, *cli_args):
        return subprocess.Popen(
            [sys.executable, "-c", _CLI_SUBPROCESS_RUNNER, QCSUPER_SRC_DIR, *cli_args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    def test_format_rotated_path_preserves_cap_naming_and_disambiguates(self):
        tm = time.strptime("20270101_061530", "%Y%m%d_%H%M%S")
        fmt = self.utils_mod.format_rotated_path

        self.assertEqual(
            fmt("/ring/cap_%Y%m%d_%H%M%S.pcap", tm=tm, suffix=0),
            "/ring/cap_20270101_061530.pcap",
        )
        self.assertEqual(
            fmt("/ring/cap_%Y%m%d_%H%M%S.pcap.dlf", tm=tm, suffix=0),
            "/ring/cap_20270101_061530.pcap.dlf",
        )
        self.assertEqual(
            fmt("/ring/cap_%Y%m%d_%H%M%S.pcap", tm=tm, suffix=1),
            "/ring/cap_20270101_061530_1.pcap",
        )
        self.assertEqual(
            fmt("/ring/cap_%Y%m%d_%H%M%S.pcap.dlf", tm=tm, suffix=1),
            "/ring/cap_20270101_061530_1.pcap.dlf",
        )
        self.assertEqual(
            fmt("/ring/cap.pcap", tm=tm, suffix=0),
            "/ring/cap_20270101_061530.pcap",
        )
        self.assertEqual(
            fmt("/ring/cap.pcap.dlf", tm=tm, suffix=0),
            "/ring/cap_20270101_061530.pcap.dlf",
        )
        self.assertEqual(
            fmt("/ring/cap.pcap.gz", tm=tm, suffix=2),
            "/ring/cap_20270101_061530_2.pcap.gz",
        )
        self.assertFalse(self.utils_mod.is_rotatable_path("-"))
        self.assertFalse(self.utils_mod.is_rotatable_path("/dev/stdout"))
        self.assertTrue(self.utils_mod.is_rotatable_path("/ring/cap.pcap"))

    def test_interval_rotation_lossless_single_session_and_clean_sigterm(self):
        sock_path = os.path.join(self.tmpdir, "diag.sock")
        ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(ring_dir, exist_ok=True)
        pcap_tpl = os.path.join(ring_dir, "cap_%Y%m%d_%H%M%S.pcap")
        dlf_tpl = pcap_tpl + ".dlf"

        server = _StreamingMockDiagServer(sock_path)
        server.start()
        self.addCleanup(server.stop)

        proc = self._spawn_qcsuper_cli(
            "--tcp", "unix:" + sock_path,
            "--pcap-dump", pcap_tpl,
            "--dlf-dump", dlf_tpl,
            "--rotate-interval", "0.25",
        )
        total_frames = 30
        try:
            self.assertTrue(
                server.masks_ready.wait(timeout=4.0),
                "Mock DIAG server did not observe initial mask programming",
            )
            for seq in range(total_frames):
                server.send_frame(seq)
                time.sleep(0.03)
            # Let final frames drain.
            time.sleep(0.15)

            t0 = time.monotonic()
            proc.terminate()
            rc = proc.wait(timeout=5.0)
            elapsed = time.monotonic() - t0
            stderr_text = proc.stderr.read().decode(errors="replace")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        self.assertEqual(rc, 0, f"stderr:\n{stderr_text}")
        self.assertLess(elapsed, 5.0)

        # Single connection, masks programmed once at startup and cleared on SIGTERM.
        self.assertEqual(server.accept_count, 1)
        self.assertEqual(server.retrieve_ranges_calls, 1)
        self.assertEqual(server.set_mask_enable_calls, len(server.equip_ranges))
        for equip_id, num_bits in server.equip_ranges.items():
            self.assertEqual(
                server.active_masks.get(equip_id),
                bytes((num_bits + 7) // 8),
                f"DIAG log mask for equip_id {hex(equip_id)} was not cleared on SIGTERM",
            )

        files = sorted(os.listdir(ring_dir))
        pcap_files = [f for f in files if f.endswith(".pcap")]
        dlf_files = [f for f in files if f.endswith(".pcap.dlf")]

        # Multiple rotated file pairs were created with matching cap_YYYYMMDD_HHMMSS* stems.
        self.assertGreaterEqual(len(pcap_files), 3, f"Expected >=3 rotated pcaps, got {pcap_files}")
        self.assertEqual([f + ".dlf" for f in pcap_files], dlf_files)

        name_re = re.compile(r"^cap_\d{8}_\d{6}(?:_\d+)?\.pcap$")
        pcap_seqs = []
        dlf_seqs = []
        for pf in pcap_files:
            self.assertRegex(pf, name_re)
            with open(os.path.join(ring_dir, pf), "rb") as fh:
                p_recs = _parse_pcap(fh.read())
            with open(os.path.join(ring_dir, pf + ".dlf"), "rb") as fh:
                d_recs = _parse_dlf(fh.read())
            p_file_seqs = [r[2] for r in p_recs]
            d_file_seqs = [r[2] for r in d_recs]
            # Atomicity: every rotated pair contains the exact same set of frames.
            self.assertEqual(p_file_seqs, d_file_seqs, f"Mismatch in pair {pf}")
            pcap_seqs.extend(p_file_seqs)
            dlf_seqs.extend(d_file_seqs)

        # Zero lost or duplicated frames across all rotation boundaries.
        self.assertEqual(pcap_seqs, list(range(total_frames)))
        self.assertEqual(dlf_seqs, list(range(total_frames)))

    def test_sighup_triggers_immediate_synchronized_rotation(self):
        sock_path = os.path.join(self.tmpdir, "diag_hup.sock")
        ring_dir = os.path.join(self.tmpdir, "ring_hup")
        os.makedirs(ring_dir, exist_ok=True)
        pcap_tpl = os.path.join(ring_dir, "cap_%Y%m%d_%H%M%S.pcap")
        dlf_tpl = pcap_tpl + ".dlf"

        server = _StreamingMockDiagServer(sock_path)
        server.start()
        self.addCleanup(server.stop)

        proc = self._spawn_qcsuper_cli(
            "--tcp", "unix:" + sock_path,
            "--pcap-dump", pcap_tpl,
            "--dlf-dump", dlf_tpl,
        )
        try:
            self.assertTrue(server.masks_ready.wait(timeout=4.0))
            for seq in range(5):
                server.send_frame(seq)
            time.sleep(0.15)

            proc.send_signal(signal.SIGHUP)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if len([f for f in os.listdir(ring_dir) if f.endswith(".pcap")]) >= 2:
                    break
                time.sleep(0.05)

            for seq in range(5, 10):
                server.send_frame(seq)
            time.sleep(0.15)

            proc.terminate()
            rc = proc.wait(timeout=5.0)
            stderr_text = proc.stderr.read().decode(errors="replace")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        self.assertEqual(rc, 0, f"stderr:\n{stderr_text}")
        self.assertEqual(server.accept_count, 1)
        self.assertEqual(server.set_mask_enable_calls, len(server.equip_ranges))

        pcap_files = sorted(f for f in os.listdir(ring_dir) if f.endswith(".pcap"))
        self.assertEqual(len(pcap_files), 2, f"Expected 2 files after SIGHUP, got {pcap_files}")

        with open(os.path.join(ring_dir, pcap_files[0]), "rb") as fh:
            p0 = [r[2] for r in _parse_pcap(fh.read())]
        with open(os.path.join(ring_dir, pcap_files[0] + ".dlf"), "rb") as fh:
            d0 = [r[2] for r in _parse_dlf(fh.read())]
        with open(os.path.join(ring_dir, pcap_files[1]), "rb") as fh:
            p1 = [r[2] for r in _parse_pcap(fh.read())]
        with open(os.path.join(ring_dir, pcap_files[1] + ".dlf"), "rb") as fh:
            d1 = [r[2] for r in _parse_dlf(fh.read())]

        self.assertEqual(p0, [0, 1, 2, 3, 4])
        self.assertEqual(d0, [0, 1, 2, 3, 4])
        self.assertEqual(p1, [5, 6, 7, 8, 9])
        self.assertEqual(d1, [5, 6, 7, 8, 9])

    def test_concurrent_dispatch_and_rotate_modules_never_splits_records(self):
        BaseInput = self.base_input_mod.BaseInput
        ring_dir = os.path.join(self.tmpdir, "ring_conc")
        os.makedirs(ring_dir, exist_ok=True)
        pcap_tpl = os.path.join(ring_dir, "cap_%Y%m%d_%H%M%S.pcap")
        dlf_tpl = pcap_tpl + ".dlf"

        inp = BaseInput()
        tm = time.localtime()
        p0 = self.utils_mod.format_rotated_path(pcap_tpl, tm=tm, suffix=0)
        d0 = self.utils_mod.format_rotated_path(dlf_tpl, tm=tm, suffix=0)
        pcap_mod = self.pcap_mod.PcapDumper(
            inp, self.utils_mod.FileType("ab")(p0), False, False, False,
            path_template=pcap_tpl, current_path=p0,
        )
        dlf_mod = self.dlf_mod.DlfDumper(
            inp, self.utils_mod.FileType("ab")(d0),
            path_template=dlf_tpl, current_path=d0,
        )
        inp.add_module(pcap_mod)
        inp.add_module(dlf_mod)

        total = 80
        done = threading.Event()
        errors = []

        def _rotator():
            try:
                for _ in range(8):
                    if done.is_set():
                        break
                    inp.rotate_modules()
                    time.sleep(0.005)
            except Exception as exc:
                errors.append(exc)

        t = threading.Thread(target=_rotator, daemon=True)
        t.start()
        for seq in range(total):
            frame = _make_lte_rrc_diag_frame(seq)
            inner = frame[4:]
            inp.dispatch_diag_log(0xB0C0, inner[12:], inner[:12], float(1700000000 + seq))
            time.sleep(0.001)
        done.set()
        t.join(timeout=3.0)
        pcap_mod.close()
        dlf_mod.close()

        self.assertEqual(errors, [])
        pcap_files = sorted(f for f in os.listdir(ring_dir) if f.endswith(".pcap"))
        self.assertGreaterEqual(len(pcap_files), 2)
        all_p = []
        all_d = []
        for pf in pcap_files:
            with open(os.path.join(ring_dir, pf), "rb") as fh:
                ps = [r[2] for r in _parse_pcap(fh.read())]
            with open(os.path.join(ring_dir, pf + ".dlf"), "rb") as fh:
                ds = [r[2] for r in _parse_dlf(fh.read())]
            self.assertEqual(ps, ds, f"Split frame between PCAP and DLF in {pf}")
            all_p.extend(ps)
            all_d.extend(ds)
        self.assertEqual(all_p, list(range(total)))
        self.assertEqual(all_d, list(range(total)))


class TestLteWatchLongLivedSupervision(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="lte_watch_rot_test_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_ring_file(self, name, size_bytes):
        path = os.path.join(self.ring_dir, name)
        with open(path, "wb") as fh:
            fh.write(b"\x5a" * size_bytes)
        return path

    def test_trim_ring_protects_open_files_by_proc_pid_and_exclude_paths(self):
        old_pcap = self._write_ring_file("cap_20270101_000100.pcap", 1000)
        old_dlf = self._write_ring_file("cap_20270101_000100.pcap.dlf", 1000)
        active_pcap = self._write_ring_file("cap_20270101_000200.pcap", 1500)
        active_dlf = self._write_ring_file("cap_20270101_000200.pcap.dlf", 1500)

        # Spawn a child process holding active_pcap and active_dlf open.
        holder_code = (
            "import sys, time\n"
            "f1 = open(sys.argv[1], 'ab')\n"
            "f2 = open(sys.argv[2], 'ab')\n"
            "print('READY', flush=True)\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", holder_code, active_pcap, active_dlf],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            self.assertEqual(proc.stdout.readline().strip(), b"READY")
            st = {}
            with mock.patch.object(lte_watch, "RING", self.ring_dir), \
                 mock.patch.object(lte_watch, "CAP_BYTES", 2000):
                removed = lte_watch.trim_ring(st, proc_pid=proc.pid)

            # Completed files removed; active open files preserved even though
            # their combined size (3000) exceeds CAP_BYTES (2000).
            self.assertEqual(removed, 2)
            self.assertEqual(st.get("ring_trimmed"), 2)
            self.assertFalse(os.path.exists(old_pcap))
            self.assertFalse(os.path.exists(old_dlf))
            self.assertTrue(os.path.exists(active_pcap))
            self.assertTrue(os.path.exists(active_dlf))

            # Calling trim_ring again must not delete active files or infinite-loop.
            with mock.patch.object(lte_watch, "RING", self.ring_dir), \
                 mock.patch.object(lte_watch, "CAP_BYTES", 500):
                removed_again = lte_watch.trim_ring(st, proc_pid=proc.pid)
            self.assertEqual(removed_again, 0)
            self.assertTrue(os.path.exists(active_pcap))
            self.assertTrue(os.path.exists(active_dlf))
        finally:
            proc.terminate()
            proc.wait(timeout=3.0)
            if proc.stdout:
                proc.stdout.close()

        # Also verify explicit exclude_paths protection directly.
        st2 = {}
        with mock.patch.object(lte_watch, "RING", self.ring_dir), \
             mock.patch.object(lte_watch, "CAP_BYTES", 100):
            removed_excl = lte_watch.trim_ring(
                st2, exclude_paths=[active_pcap, active_dlf]
            )
        self.assertEqual(removed_excl, 0)
        self.assertTrue(os.path.exists(active_pcap))
        self.assertTrue(os.path.exists(active_dlf))

    def test_capture_loop_supervises_single_long_lived_process_and_trims_periodically(self):
        # Create a fake qcsuper.py that opens a ring file pair, handles SIGTERM cleanly, and stays alive.
        fake_qcs_dir = os.path.join(self.tmpdir, "fake_qcs")
        os.makedirs(fake_qcs_dir, exist_ok=True)
        marker_file = os.path.join(self.tmpdir, "launches.log")
        term_file = os.path.join(self.tmpdir, "sigterm.flag")
        fake_qcs = os.path.join(fake_qcs_dir, "qcsuper.py")
        with open(fake_qcs, "w", encoding="utf-8") as fh:
            fh.write(
                f"""import os, signal, sys, time
with open({marker_file!r}, "a", encoding="utf-8") as lf:
    lf.write(" ".join(sys.argv) + "\\n")
pcap_tpl = sys.argv[sys.argv.index("--pcap-dump") + 1]
dlf_tpl = sys.argv[sys.argv.index("--dlf-dump") + 1]
tm = time.localtime()
pcap_path = time.strftime(pcap_tpl, tm)
dlf_path = time.strftime(dlf_tpl, tm)
f1 = open(pcap_path, "ab")
f2 = open(dlf_path, "ab")
f1.write(b"A" * 1200); f1.flush()
f2.write(b"B" * 1200); f2.flush()
stop = False
def _h(s, f):
    global stop
    stop = True
signal.signal(signal.SIGTERM, _h)
while not stop:
    time.sleep(0.05)
f1.close(); f2.close()
with open({term_file!r}, "w", encoding="utf-8") as tf:
    tf.write("clean\\n")
"""
            )

        # Pre-seed an old completed file pair that should be trimmed while active files remain safe.
        old_pcap = self._write_ring_file("cap_20200101_000000.pcap", 1500)
        old_dlf = self._write_ring_file("cap_20200101_000000.pcap.dlf", 1500)

        st = {}
        state_lock = threading.Lock()
        stop_event = threading.Event()

        with mock.patch.object(lte_watch, "RING", self.ring_dir), \
             mock.patch.object(lte_watch, "QCS", fake_qcs_dir), \
             mock.patch.object(lte_watch, "ROTATE_S", 600), \
             mock.patch.object(lte_watch, "TRIM_INTERVAL_S", 0.15), \
             mock.patch.object(lte_watch, "CAP_BYTES", 2500):
            t = threading.Thread(
                target=lte_watch.capture_loop,
                args=(0, st),
                kwargs={"stop_event": stop_event, "state_lock": state_lock},
                daemon=True,
            )
            t.start()

            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                if not os.path.exists(old_pcap) and not os.path.exists(old_dlf):
                    break
                time.sleep(0.05)

            # Old files trimmed while the single long-lived process is still running.
            self.assertFalse(os.path.exists(old_pcap))
            self.assertFalse(os.path.exists(old_dlf))
            # Active files created by fake qcsuper must still exist.
            remaining = sorted(os.listdir(self.ring_dir))
            self.assertEqual(len(remaining), 2, f"Expected 2 active files, got {remaining}")

            stop_event.set()
            t.join(timeout=4.0)
            self.assertFalse(t.is_alive())

        # Launched exactly once with --rotate-interval 600 and exited cleanly on SIGTERM.
        with open(marker_file, "r", encoding="utf-8") as fh:
            launches = [ln.strip() for ln in fh.read().splitlines() if ln.strip()]
        self.assertEqual(len(launches), 1)
        self.assertIn("--rotate-interval 600", launches[0])
        self.assertIn("cap_%Y%m%d_%H%M%S.pcap", launches[0])
        self.assertTrue(os.path.exists(term_file))

    def test_capture_loop_restarts_after_unexpected_crash_with_backoff(self):
        st = {}
        stop_event = threading.Event()
        calls = []

        def _crashing_window(cmd, timeout_s=None, cwd=None, stop_event=None):
            calls.append((cmd, timeout_s))
            if len(calls) >= 2:
                stop_event.set()
            return False

        # Patch stop_event.wait to observe backoff without sleeping 20 real seconds.
        wait_timeouts = []
        orig_wait = stop_event.wait

        def _fast_wait(timeout=None):
            wait_timeouts.append(timeout)
            return stop_event.is_set()

        stop_event.wait = _fast_wait
        try:
            with mock.patch.object(lte_watch, "RING", self.ring_dir), \
                 mock.patch.object(lte_watch, "TRIM_INTERVAL_S", 10.0), \
                 mock.patch.object(lte_watch, "_run_capture_window", side_effect=_crashing_window):
                lte_watch.capture_loop(0, st, stop_event=stop_event)
        finally:
            stop_event.wait = orig_wait

        self.assertEqual(len(calls), 2)
        self.assertTrue(all(t is None for _, t in calls))
        self.assertIn(20, wait_timeouts)

    def test_main_sigterm_stops_capture_before_bridge_and_exits_zero(self):
        state_file = os.path.join(self.tmpdir, "lte_state.json")
        dev_sock, bridge_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
        dup_fd = os.dup(bridge_sock.fileno())
        self.addCleanup(dev_sock.close)
        self.addCleanup(bridge_sock.close)

        events = []

        def _fake_serve_diag(fd, st, stop_event=None, exit_event=None, **kwargs):
            events.append("bridge_start")
            if stop_event is not None:
                stop_event.wait(timeout=3.0)
            events.append("bridge_stop")
            if exit_event is not None:
                exit_event.set()

        def _fake_capture_window(cmd, timeout_s=None, cwd=None, stop_event=None):
            events.append("capture_start")
            # Trigger SIGTERM to main thread once capture is running.
            threading.Timer(0.05, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
            if stop_event is not None:
                stop_event.wait(timeout=3.0)
            events.append("capture_stop")
            return False

        with mock.patch.object(lte_watch, "RING", self.ring_dir), \
             mock.patch.object(lte_watch, "STATE", state_file), \
             mock.patch.object(lte_watch, "TRIM_INTERVAL_S", 10.0), \
             mock.patch.object(lte_watch, "open_diag", return_value=dup_fd), \
             mock.patch.object(lte_watch, "sim_state", return_value="ABSENT"), \
             mock.patch.object(lte_watch, "serve_diag", side_effect=_fake_serve_diag), \
             mock.patch.object(lte_watch, "_run_capture_window", side_effect=_fake_capture_window):
            with self.assertRaises(SystemExit) as cm:
                lte_watch.main()

        self.assertEqual(cm.exception.code, 0)
        # QCSuper must be stopped BEFORE serve_diag stops so DIAG masks can be cleared.
        self.assertLess(events.index("capture_stop"), events.index("bridge_stop"))
        with open(state_file, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["status"], "STOPPED")
        self.assertFalse(saved["diag_open"])


if __name__ == "__main__":
    unittest.main()
