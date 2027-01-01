#!/usr/bin/env python3
"""Unit and integration tests for read-only DIAG fanout and opt-in lab PHY tap."""
import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LTE_DIR = os.path.join(DECK_DIR, "lte")
LAB_DIR = os.path.join(DECK_DIR, "lab")
for _p in (DECK_DIR, LTE_DIR, LAB_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import lte_decode
import lte_phy_tap
import lte_watch


def _make_diag_log_hdlc(log_type, qc_ts_raw, log_payload, multi_radio=False):
    """Build a valid HDLC-framed DIAG_LOG_F packet matching QCSuper wire format."""
    inner_len = 12 + len(log_payload)
    inner = struct.pack("<HHQ", inner_len, log_type, qc_ts_raw) + log_payload
    outer = struct.pack("<BBH", lte_phy_tap.DIAG_LOG_F, 0, inner_len) + inner
    if multi_radio:
        outer = struct.pack("<B7x", lte_phy_tap.DIAG_MULTI_RADIO_CMD_F) + outer
    return lte_phy_tap.hdlc_encapsulate(outer)


def _make_0xb112_payload(rssi0=-85, rssi1=-77, length=200):
    buf = bytearray(length)
    buf[17] = rssi0 & 0xFF
    buf[22] = rssi1 & 0xFF
    return bytes(buf)


def _make_0xb0c0_payload(pci=208, earfcn=2000, sfn=512, chtype=0x2D, msg=b"\x01\x02\x03"):
    # ev=19 (<25, >=8 => 4-byte freq), rrc_rel=12, rrc_ver=0, bearer=0, phy=pci
    hdr = struct.pack("<BBBBH", 19, 12, 0, 0, pci)
    ext = struct.pack("<IHBH", earfcn, sfn, chtype, len(msg))
    return hdr + ext + msg


def _recv_exact(sock, n, timeout=5.0):
    sock.settimeout(timeout)
    out = bytearray()
    while len(out) < n:
        chunk = sock.recv(n - len(out))
        if not chunk:
            break
        out.extend(chunk)
    return bytes(out)


def _wait_for(pred, timeout=5.0, step=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    return pred()


def _connect_unix(sock_path, timeout=2.0):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(sock_path)
    return s


class TestDiagBridgeFanout(unittest.TestCase):
    def setUp(self):
        # Use socketpair to simulate bidirectional /dev/diag fd (supports os.read/os.write/select)
        self.tmpdir = tempfile.mkdtemp(prefix="diag_fanout_test_")
        self.sock_path = os.path.join(self.tmpdir, "lte_watch", "diag.sock")
        self.diag_bridge_sock, self.diag_peer_sock = socket.socketpair()
        self.diag_bridge_sock.setblocking(False)
        self.diag_peer_sock.settimeout(2.0)
        self.st = {}
        self.bridge = None

    def tearDown(self):
        if self.bridge is not None:
            self.bridge.stop()
        for s in (self.diag_bridge_sock, self.diag_peer_sock):
            try:
                s.close()
            except Exception:
                pass
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_parse_tap_port_defaults_disabled(self):
        self.assertIsNone(lte_watch.parse_tap_port(""))
        self.assertIsNone(lte_watch.parse_tap_port("0"))
        self.assertIsNone(lte_watch.parse_tap_port("-1"))
        self.assertIsNone(lte_watch.parse_tap_port("70000"))
        self.assertIsNone(lte_watch.parse_tap_port("notaport"))
        self.assertEqual(lte_watch.parse_tap_port("10000"), 10000)

    def test_fanout_disabled_by_default(self):
        self.bridge = lte_watch.DiagBridge(
            self.diag_bridge_sock.fileno(),
            self.st,
            sock_path=self.sock_path,
            allowed_uid=os.geteuid(),
            tap_port=None,
        )
        self.bridge.start()
        self.assertTrue(os.path.exists(self.sock_path))
        self.assertIsNone(self.bridge.bound_tap_port)
        self.assertIsNone(self.st["tap_port"])

    def test_exclusive_control_socket_rejects_concurrent_writer_and_allows_rotation(self):
        self.bridge = lte_watch.DiagBridge(
            self.diag_bridge_sock.fileno(),
            self.st,
            sock_path=self.sock_path,
            allowed_uid=os.geteuid(),
            tap_port=None,
        )
        self.bridge.start()

        c1 = _connect_unix(self.sock_path)
        try:
            self.assertTrue(_wait_for(lambda: self.st["bridge_clients"] == 1))

            # Concurrent second client must be rejected immediately and never write to /dev/diag
            c2 = _connect_unix(self.sock_path)
            try:
                self.assertTrue(_wait_for(lambda: self.st["control_rejected"] == 1))
                try:
                    c2.sendall(b"ROGUE_WRITE")
                except OSError:
                    pass
                c2.settimeout(1.0)
                try:
                    leftover = c2.recv(64)
                    self.assertEqual(leftover, b"")
                except (ConnectionResetError, BrokenPipeError):
                    pass
            finally:
                c2.close()

            # Primary control client can write to /dev/diag and receives lossless reads
            c1.sendall(b"QCSUPER_CMD")
            self.assertEqual(self.diag_peer_sock.recv(64), b"QCSUPER_CMD")

            payload = b"DIAG_FRAME_0123456789"
            self.diag_peer_sock.sendall(payload)
            self.assertEqual(_recv_exact(c1, len(payload)), payload)
            self.assertEqual(self.st["bytes"], len(payload))
        finally:
            c1.close()

        # After c1 disconnects (600s QCSuper rotation), a new control client connects cleanly
        self.assertTrue(_wait_for(lambda: self.bridge._ctrl_sock is None))
        c3 = _connect_unix(self.sock_path)
        try:
            self.assertTrue(_wait_for(lambda: self.st["bridge_clients"] == 2))
            self.diag_peer_sock.sendall(b"ROTATED_OK")
            self.assertEqual(_recv_exact(c3, 10), b"ROTATED_OK")
        finally:
            c3.close()

    def test_tap_client_write_attempt_is_closed_and_never_reaches_diag(self):
        self.bridge = lte_watch.DiagBridge(
            self.diag_bridge_sock.fileno(),
            self.st,
            sock_path=self.sock_path,
            allowed_uid=os.geteuid(),
            tap_port=0,
        )
        self.bridge.start()
        self.assertEqual(self.st["tap_port"], self.bridge.bound_tap_port)

        tap = socket.create_connection(("127.0.0.1", self.bridge.bound_tap_port), timeout=2.0)
        try:
            self.assertTrue(_wait_for(lambda: self.st["tap_clients"] == 1))
            tap.sendall(b"\x73\x00\x00\x7e")
            self.assertTrue(_wait_for(lambda: self.st["tap_write_rejected"] == 1))
            self.assertTrue(_wait_for(lambda: self.st["tap_clients"] == 0))
            tap.settimeout(1.0)
            try:
                self.assertEqual(tap.recv(64), b"")
            except (ConnectionResetError, BrokenPipeError):
                pass
            # Verify nothing was written to /dev/diag
            self.diag_peer_sock.settimeout(0.2)
            with self.assertRaises(socket.timeout):
                self.diag_peer_sock.recv(64)
        finally:
            tap.close()

    def test_slow_stalled_tap_drops_oldest_without_stalling_control_or_diag(self):
        self.bridge = lte_watch.DiagBridge(
            self.diag_bridge_sock.fileno(),
            self.st,
            sock_path=self.sock_path,
            allowed_uid=os.geteuid(),
            tap_port=0,
            tap_queue_max=4,
        )
        self.bridge.start()

        ctrl = _connect_unix(self.sock_path)
        stalled = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        stalled.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        stalled.connect(("127.0.0.1", self.bridge.bound_tap_port))
        try:
            self.assertTrue(_wait_for(lambda: self.st["bridge_clients"] == 1 and self.st["tap_clients"] == 1))

            # Pump enough 32 KB chunks without stalling to saturate Linux loopback TCP buffers
            # and overflow the subscriber's bounded queue (maxlen=4).
            chunk = b"X" * 32768
            n_chunks = 320
            expected_total = len(chunk) * n_chunks
            received = bytearray()

            def _drain_ctrl():
                received.extend(_recv_exact(ctrl, expected_total, timeout=15.0))

            t = threading.Thread(target=_drain_ctrl, daemon=True)
            t.start()
            for _ in range(n_chunks):
                self.diag_peer_sock.sendall(chunk)
            t.join(timeout=15.0)

            self.assertEqual(len(received), expected_total)
            self.assertEqual(self.st["bytes"], expected_total)
            self.assertGreater(self.st["tap_dropped"], 0)
        finally:
            stalled.close()
            ctrl.close()

    def test_tap_subscriber_drops_oldest_frames_when_queue_full(self):
        s1, s2 = socket.socketpair()
        try:
            sub = lte_watch._TapSubscriber(s1, maxlen=3, on_close=lambda _: None, on_write_reject=lambda: None)
            self.assertFalse(sub.enqueue(b"f1"))
            self.assertFalse(sub.enqueue(b"f2"))
            self.assertFalse(sub.enqueue(b"f3"))
            self.assertTrue(sub.enqueue(b"f4"))
            self.assertTrue(sub.enqueue(b"f5"))
            self.assertEqual(sub.dropped, 2)
            self.assertEqual(list(sub.buf), [b"f3", b"f4", b"f5"])
        finally:
            s1.close()
            s2.close()

    def test_parse_ctrl_queue_max_defaults_and_bounds(self):
        self.assertEqual(lte_watch.parse_ctrl_queue_max(""), lte_watch.DEFAULT_CTRL_QUEUE_MAX)
        self.assertEqual(lte_watch.parse_ctrl_queue_max("invalid"), lte_watch.DEFAULT_CTRL_QUEUE_MAX)
        self.assertEqual(lte_watch.parse_ctrl_queue_max("0"), 1)
        self.assertEqual(lte_watch.parse_ctrl_queue_max("-5"), 1)
        self.assertEqual(lte_watch.parse_ctrl_queue_max("64"), 64)
        with mock.patch.dict(os.environ, {lte_watch.CTRL_QUEUE_MAX_ENV: "128"}):
            self.assertEqual(lte_watch.parse_ctrl_queue_max(), 128)

    def _assert_socket_closed(self, sock):
        sock.settimeout(1.0)
        try:
            data = sock.recv(64)
            self.assertEqual(data, b"")
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass

    def test_diag_eof_fails_closed_and_tears_down_bridge(self):
        self.st["diag_open"] = True
        self.bridge = lte_watch.DiagBridge(
            self.diag_bridge_sock.fileno(),
            self.st,
            sock_path=self.sock_path,
            allowed_uid=os.geteuid(),
            tap_port=0,
        )
        self.bridge.start()

        ctrl = _connect_unix(self.sock_path)
        tap = socket.create_connection(("127.0.0.1", self.bridge.bound_tap_port), timeout=2.0)
        try:
            self.assertTrue(_wait_for(lambda: self.st["bridge_clients"] == 1 and self.st["tap_clients"] == 1))
            self.diag_peer_sock.sendall(b"PING")
            self.assertEqual(_recv_exact(ctrl, 4), b"PING")
            self.assertEqual(_recv_exact(tap, 4), b"PING")

            # Simulate /dev/diag EOF
            self.diag_peer_sock.close()

            self.assertTrue(_wait_for(lambda: self.bridge._stop.is_set(), timeout=3.0))
            self.assertTrue(_wait_for(lambda: not os.path.lexists(self.sock_path), timeout=3.0))
            self.assertTrue(_wait_for(lambda: all(not t.is_alive() for t in self.bridge._threads), timeout=3.0))
            self.assertFalse(self.st["diag_open"])
            self.assertEqual(self.st["diag_error"], "diag_eof")
            self._assert_socket_closed(ctrl)
            self._assert_socket_closed(tap)

            # Calling stop() again must be idempotent
            self.bridge.stop()
        finally:
            ctrl.close()
            tap.close()

    def test_diag_ebadf_fails_closed_and_tears_down_bridge(self):
        self.st["diag_open"] = True
        self.bridge = lte_watch.DiagBridge(
            self.diag_bridge_sock.fileno(),
            self.st,
            sock_path=self.sock_path,
            allowed_uid=os.geteuid(),
            tap_port=0,
        )
        self.bridge.start()

        ctrl = _connect_unix(self.sock_path)
        tap = socket.create_connection(("127.0.0.1", self.bridge.bound_tap_port), timeout=2.0)
        try:
            self.assertTrue(_wait_for(lambda: self.st["bridge_clients"] == 1 and self.st["tap_clients"] == 1))

            # Close bridge's diag fd directly to induce EBADF on select/read
            self.diag_bridge_sock.close()

            self.assertTrue(_wait_for(lambda: self.bridge._stop.is_set(), timeout=3.0))
            self.assertTrue(_wait_for(lambda: not os.path.lexists(self.sock_path), timeout=3.0))
            self.assertTrue(_wait_for(lambda: all(not t.is_alive() for t in self.bridge._threads), timeout=3.0))
            self.assertFalse(self.st["diag_open"])
            self.assertTrue(self.st["diag_error"])
            self._assert_socket_closed(ctrl)
            self._assert_socket_closed(tap)
        finally:
            ctrl.close()
            tap.close()

    def test_tap_port_eaddrinuse_isolates_failure_and_keeps_control_running(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        occupied_port = blocker.getsockname()[1]
        logged = []

        try:
            with mock.patch.object(lte_watch, "log", side_effect=lambda *a: logged.append(" ".join(str(x) for x in a))):
                self.bridge = lte_watch.DiagBridge(
                    self.diag_bridge_sock.fileno(),
                    self.st,
                    sock_path=self.sock_path,
                    allowed_uid=os.geteuid(),
                    tap_port=occupied_port,
                )
                self.bridge.start()

            self.assertTrue(any("WARNING" in m and str(occupied_port) in m for m in logged))
            self.assertIsNone(self.bridge.bound_tap_port)
            self.assertIsNone(self.st["tap_port"])
            self.assertTrue(self.st["tap_error"])
            self.assertTrue(os.path.exists(self.sock_path))

            ctrl = _connect_unix(self.sock_path)
            try:
                self.assertTrue(_wait_for(lambda: self.st["bridge_clients"] == 1))
                self.diag_peer_sock.sendall(b"CTRL_ALIVE")
                self.assertEqual(_recv_exact(ctrl, 10), b"CTRL_ALIVE")
            finally:
                ctrl.close()

            self.bridge.stop()
            self.bridge = None
            self.assertFalse(os.path.lexists(self.sock_path))
        finally:
            blocker.close()

    def test_fatal_startup_failure_runs_stop_cleanup_and_removes_sock(self):
        # 1. Direct DiagBridge.start() fatal error after diag.sock bind
        bridge = lte_watch.DiagBridge(
            self.diag_bridge_sock.fileno(),
            self.st,
            sock_path=self.sock_path,
            allowed_uid=os.geteuid(),
            tap_port=None,
        )
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("thread start failed")):
            with self.assertRaises(RuntimeError):
                bridge.start()
        self.assertTrue(bridge._stop.is_set())
        self.assertFalse(os.path.lexists(self.sock_path))

        # 2. serve_diag() fatal startup error runs finally bridge.stop() and sets exit_event
        exit_event = threading.Event()
        with mock.patch.object(threading.Thread, "start", side_effect=RuntimeError("thread start failed")):
            with self.assertRaises(RuntimeError):
                lte_watch.serve_diag(
                    self.diag_bridge_sock.fileno(),
                    {},
                    sock_path=self.sock_path,
                    allowed_uid=os.geteuid(),
                    tap_port=None,
                    exit_event=exit_event,
                )
        self.assertTrue(exit_event.is_set())
        self.assertFalse(os.path.lexists(self.sock_path))

    def test_stalled_ctrl_client_caps_queue_disconnects_and_keeps_tap_flowing(self):
        ctrl_max = 4
        self.bridge = lte_watch.DiagBridge(
            self.diag_bridge_sock.fileno(),
            self.st,
            sock_path=self.sock_path,
            allowed_uid=os.geteuid(),
            tap_port=0,
            tap_queue_max=256,
            ctrl_queue_max=ctrl_max,
        )
        self.bridge.start()

        stalled_ctrl = _connect_unix(self.sock_path)
        stalled_ctrl.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        tap = socket.create_connection(("127.0.0.1", self.bridge.bound_tap_port), timeout=2.0)
        tap.settimeout(5.0)
        try:
            self.assertTrue(_wait_for(lambda: self.st["bridge_clients"] == 1 and self.st["tap_clients"] == 1))

            ctrl_q = self.bridge._ctrl_queue
            self.assertIsNotNone(ctrl_q)
            self.assertEqual(ctrl_q.maxsize, ctrl_max)

            chunk = b"Q" * 32768
            tap_received = bytearray()
            tap_stop = threading.Event()

            def _drain_tap():
                while not tap_stop.is_set():
                    try:
                        data = tap.recv(65536)
                        if not data:
                            break
                        tap_received.extend(data)
                    except socket.timeout:
                        continue
                    except OSError:
                        break

            tap_thread = threading.Thread(target=_drain_tap, daemon=True)
            tap_thread.start()

            max_observed_qsize = 0
            sent_chunks = 0
            for _ in range(400):
                self.diag_peer_sock.sendall(chunk)
                sent_chunks += 1
                qsz = ctrl_q.qsize()
                if qsz > max_observed_qsize:
                    max_observed_qsize = qsz
                if self.st["ctrl_overflow_disconnects"] >= 1:
                    break

            self.assertTrue(_wait_for(lambda: self.st["ctrl_overflow_disconnects"] >= 1, timeout=5.0))
            self.assertTrue(_wait_for(lambda: self.bridge._ctrl_sock is None, timeout=5.0))
            self.assertLessEqual(max_observed_qsize, ctrl_max)

            # Verify tap continues receiving new frames after control overflow disconnect
            marker = b"TAP_AFTER_OVERFLOW_OK"
            self.diag_peer_sock.sendall(marker)
            self.assertTrue(_wait_for(lambda: marker in tap_received, timeout=5.0))

            tap_stop.set()
            tap_thread.join(timeout=2.0)

            # A fresh control client can connect cleanly (rotation recovery)
            fresh_ctrl = _connect_unix(self.sock_path)
            try:
                self.assertTrue(_wait_for(lambda: self.st["bridge_clients"] == 2, timeout=3.0))
                self.diag_peer_sock.sendall(b"FRESH_OK")
                self.assertEqual(_recv_exact(fresh_ctrl, 8), b"FRESH_OK")
            finally:
                fresh_ctrl.close()
        finally:
            stalled_ctrl.close()
            tap.close()

    def test_main_exits_nonzero_and_updates_state_when_serve_diag_terminates(self):
        state_file = os.path.join(self.tmpdir, "lte_state.json")
        ring_dir = os.path.join(self.tmpdir, "ring")
        # Duplicate fd because main() closes fd on exit
        dup_fd = os.dup(self.diag_bridge_sock.fileno())

        def _failing_serve_diag(fd, st, exit_event=None, **kwargs):
            time.sleep(0.05)
            st["diag_open"] = False
            st["diag_error"] = "diag_eof"
            if exit_event is not None:
                exit_event.set()

        def _fake_capture_window(cmd, timeout_s, cwd=None, stop_event=None):
            if stop_event is not None:
                stop_event.wait(timeout=2.0)
            return False

        with mock.patch.object(lte_watch, "RING", ring_dir), \
             mock.patch.object(lte_watch, "STATE", state_file), \
             mock.patch.object(lte_watch, "open_diag", return_value=dup_fd), \
             mock.patch.object(lte_watch, "sim_state", return_value="ABSENT"), \
             mock.patch.object(lte_watch, "serve_diag", side_effect=_failing_serve_diag), \
             mock.patch.object(lte_watch, "_run_capture_window", side_effect=_fake_capture_window):
            with self.assertRaises(SystemExit) as cm:
                lte_watch.main()

        self.assertEqual(cm.exception.code, 1)
        with open(state_file, "r", encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertFalse(saved["diag_open"])
        self.assertEqual(saved["status"], "DIAG_FAILED")
        self.assertEqual(saved["diag_error"], "diag_eof")


class TestHdlcAndPhyTap(unittest.TestCase):
    def test_crc16_x25_standard_vector_and_deframer(self):
        self.assertEqual(lte_phy_tap.crc16_x25(b"123456789"), 0x906E)

        # Payload containing both escape (0x7d) and trailer (0x7e) bytes
        raw1 = b"\x10\x7d\x7e\x00\xff\x7d\x5e"
        raw2 = b"\x10\x01\x02\x03\x04"
        stream = b"garbage_bad_crc\x7e" + lte_phy_tap.hdlc_encapsulate(raw1) + lte_phy_tap.hdlc_encapsulate(raw2)

        deframer = lte_phy_tap.HdlcDeframer()
        out = []
        # Feed 3 bytes at a time to verify arbitrary TCP chunk boundary handling
        for i in range(0, len(stream), 3):
            out.extend(deframer.feed(stream[i : i + 3]))

        self.assertEqual(out, [raw1, raw2])
        self.assertEqual(deframer.invalid_frames, 1)

    def test_multi_radio_wrapper_unpack(self):
        qc_raw = ((50 * 1000000) << 20) + (15 << 16)
        pkt = _make_diag_log_hdlc(0xB112, qc_raw, _make_0xb112_payload(-91, -83), multi_radio=True)
        deframer = lte_phy_tap.HdlcDeframer()
        frames = deframer.feed(pkt)
        self.assertEqual(len(frames), 1)
        log_type, qraw, payload = lte_phy_tap.unpack_diag_log(frames[0])
        self.assertEqual(log_type, 0xB112)
        self.assertEqual(qraw, qc_raw)
        rec = lte_phy_tap.decode_log_record(log_type, qraw, payload, sim="ABSENT")
        self.assertAlmostEqual(
            rec["qc_ts"],
            lte_decode.QC_EPOCH - lte_decode.GPS_UTC_LEAP_SECONDS + (qc_raw >> 16) * 1.25e-3,
            delta=1e-6,
        )
        self.assertEqual(rec["rssi_ant0_dbm"], -91)
        self.assertEqual(rec["rssi_ant1_uncertified_dbm"], -83)
        self.assertIsNone(rec["rsrp"])
        self.assertIsNone(rec["rsrq"])

    def test_decode_log_record_monotonic_qc_ts_across_20ms_boundary(self):
        base_ticks = (1700000000 - lte_decode.QC_EPOCH) * 50
        base_q = base_ticks << 20
        payload = _make_0xb112_payload(-87, -78)
        prev = None
        for step in range(32):
            q = base_q + (step << 16)
            rec = lte_phy_tap.decode_log_record(0xB112, q, payload, sim="ABSENT")
            expected = lte_decode.QC_EPOCH - lte_decode.GPS_UTC_LEAP_SECONDS + (q >> 16) * 1.25e-3
            self.assertAlmostEqual(rec["qc_ts"], expected, delta=1e-6)
            if prev is not None:
                self.assertGreater(rec["qc_ts"], prev)
                self.assertAlmostEqual(rec["qc_ts"] - prev, 1.25e-3, delta=1e-6)
            prev = rec["qc_ts"]

        r_before = lte_phy_tap.decode_log_record(0xB112, base_q | 0xFFFFF, payload, sim="ABSENT")
        r_after = lte_phy_tap.decode_log_record(0xB112, (base_ticks + 1) << 20, payload, sim="ABSENT")
        self.assertGreaterEqual(r_after["qc_ts"], r_before["qc_ts"])
        self.assertLess(r_after["qc_ts"] - r_before["qc_ts"], 1e-6)

    def test_offline_first_rejects_non_loopback_host(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                lte_phy_tap.LtePhyTapWorker(
                    tap_host="192.168.1.50",
                    tap_port=10000,
                    out_dir=os.path.join(td, "out"),
                    state_file=os.path.join(td, "state.json"),
                )

    def test_capped_jsonl_writer_rotates_and_trims(self):
        with tempfile.TemporaryDirectory() as td:
            w = lte_phy_tap.CappedJsonlWriter(td, cap_bytes=2048, max_file_bytes=600)
            try:
                for i in range(40):
                    w.write({"type": "phy_0xb112", "seq": i, "pad": "A" * 80})
            finally:
                w.close()
            self.assertGreater(w.files_trimmed, 0)
            self.assertLessEqual(w.total_bytes(), 2048)

    def test_end_to_end_bridge_to_lab_phy_tap_lossless_parity(self):
        diag_bridge_sock, diag_peer_sock = socket.socketpair()
        diag_bridge_sock.setblocking(False)
        st = {}

        with tempfile.TemporaryDirectory() as td:
            sock_path = os.path.join(td, "lte_watch", "diag.sock")
            bridge = lte_watch.DiagBridge(
                diag_bridge_sock.fileno(),
                st,
                sock_path=sock_path,
                allowed_uid=os.geteuid(),
                tap_port=0,
            )
            bridge.start()
            out_dir = os.path.join(td, "phy_tap")
            state_file = os.path.join(td, "state.json")
            missing_sidecar = os.path.join(td, "no_rf_state.json")
            worker = lte_phy_tap.LtePhyTapWorker(
                tap_host="127.0.0.1",
                tap_port=bridge.bound_tap_port,
                out_dir=out_dir,
                state_file=state_file,
                sidecar_file=missing_sidecar,
                silence_timeout_s=5.0,
                backoff_min_s=0.05,
                backoff_max_s=0.2,
            )
            wt = threading.Thread(target=worker.run, daemon=True)
            wt.start()
            ctrl = _connect_unix(sock_path)

            try:
                self.assertTrue(_wait_for(lambda: st["bridge_clients"] == 1 and st["tap_clients"] == 1))

                base_q = ((1700000000 - lte_decode.QC_EPOCH) * 50) << 20
                qc_raw_1 = base_q + (15 << 16)
                qc_raw_2 = base_q + (16 << 16)
                f1 = _make_diag_log_hdlc(0xB112, qc_raw_1, _make_0xb112_payload(-85, -77))
                f2 = _make_diag_log_hdlc(
                    0xB0C0, qc_raw_2, _make_0xb0c0_payload(pci=208, earfcn=2000, sfn=512, chtype=0x2D)
                )
                wire = f1 + f2
                diag_peer_sock.sendall(wire)

                # Control socket gets exact lossless wire bytes (0% QCSuper loss)
                self.assertEqual(_recv_exact(ctrl, len(wire)), wire)

                # Lab PHY tap extracts both frames with sub-second latency
                self.assertTrue(_wait_for(lambda: worker.state["frames_total"] == 2))
                self.assertEqual(worker.state["status"], "LIVE")
                self.assertEqual(worker.state["frames_0xb112"], 1)
                self.assertEqual(worker.state["frames_0xb0c0"], 1)

                # Read JSONL records and verify exact fields
                files = sorted(f for f in os.listdir(out_dir) if f.endswith(".jsonl"))
                self.assertEqual(len(files), 1)
                with open(os.path.join(out_dir, files[0]), "r", encoding="utf-8") as fh:
                    recs = [json.loads(line) for line in fh if line.strip()]
                self.assertEqual(len(recs), 2)

                phy_rec, rrc_rec = recs[0], recs[1]
                self.assertEqual(phy_rec["type"], "phy_0xb112")
                self.assertAlmostEqual(
                    phy_rec["qc_ts"],
                    lte_decode.QC_EPOCH - lte_decode.GPS_UTC_LEAP_SECONDS + (qc_raw_1 >> 16) * 1.25e-3,
                    delta=1e-6,
                )
                self.assertEqual(phy_rec["rssi_ant0_dbm"], -85)
                self.assertEqual(phy_rec["rssi_ant0_cert"], "field_verified_off17")
                self.assertEqual(phy_rec["rssi_ant1_uncertified_dbm"], -77)
                self.assertEqual(
                    phy_rec["rssi_ant1_cert"], "uncertified_off22_plausible_second_antenna"
                )
                self.assertIsNone(phy_rec["rsrp"])
                self.assertIsNone(phy_rec["rsrq"])
                self.assertEqual(phy_rec["sim"], "ABSENT")

                self.assertEqual(rrc_rec["type"], "rrc_ota_0xb0c0")
                self.assertAlmostEqual(
                    rrc_rec["qc_ts"],
                    lte_decode.QC_EPOCH - lte_decode.GPS_UTC_LEAP_SECONDS + (qc_raw_2 >> 16) * 1.25e-3,
                    delta=1e-6,
                )
                self.assertAlmostEqual(rrc_rec["qc_ts"] - phy_rec["qc_ts"], 1.25e-3, delta=1e-6)
                self.assertEqual(rrc_rec["pci"], 208)
                self.assertEqual(rrc_rec["earfcn"], 2000)
                self.assertEqual(rrc_rec["sfn"], 512)
                self.assertEqual(rrc_rec["ch"], "BCCH_BCH")
            finally:
                worker.stop()
                wt.join(timeout=2.0)
                ctrl.close()
                bridge.stop()
                diag_bridge_sock.close()
                diag_peer_sock.close()

    def test_standby_when_tap_unavailable_and_self_healing_reconnect(self):
        # Grab an unused port, then close it so connection is refused initially
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        probe.bind(("127.0.0.1", 0))
        tap_port = probe.getsockname()[1]
        probe.close()

        with tempfile.TemporaryDirectory() as td:
            out_dir = os.path.join(td, "phy_tap")
            state_file = os.path.join(td, "state.json")
            worker = lte_phy_tap.LtePhyTapWorker(
                tap_host="127.0.0.1",
                tap_port=tap_port,
                out_dir=out_dir,
                state_file=state_file,
                sidecar_file=os.path.join(td, "missing.json"),
                silence_timeout_s=0.3,
                backoff_min_s=0.05,
                backoff_max_s=0.1,
            )
            wt = threading.Thread(target=worker.run, daemon=True)
            wt.start()

            diag_b = diag_p = bridge = None
            try:
                # 1. Unavailable tap => STANDBY with zero fabricated frames
                self.assertTrue(_wait_for(lambda: os.path.exists(state_file)))
                self.assertTrue(_wait_for(lambda: worker.state["reconnects"] >= 1))
                with open(state_file, "r", encoding="utf-8") as fh:
                    st_json = json.load(fh)
                self.assertEqual(st_json["status"], "STANDBY")
                self.assertEqual(st_json["frames_total"], 0)
                self.assertEqual(os.listdir(out_dir), [])

                # 2. Bring up bridge on tap_port => self-healing reconnect -> LIVE
                diag_b, diag_p = socket.socketpair()
                diag_b.setblocking(False)
                bst = {}
                bridge = lte_watch.DiagBridge(
                    diag_b.fileno(),
                    bst,
                    sock_path=os.path.join(td, "lte_watch", "diag.sock"),
                    allowed_uid=os.geteuid(),
                    tap_port=tap_port,
                )
                bridge.start()

                self.assertTrue(_wait_for(lambda: bst["tap_clients"] == 1))
                qc_raw = (1700000000 - lte_decode.QC_EPOCH) * 50 << 20
                diag_p.sendall(_make_diag_log_hdlc(0xB112, qc_raw, _make_0xb112_payload(-88, -79)))
                self.assertTrue(_wait_for(lambda: worker.state["status"] == "LIVE"))
                self.assertEqual(worker.state["frames_total"], 1)

                # 3. Silence past timeout => transitions back to STANDBY with zero synthetic frames
                self.assertTrue(
                    _wait_for(
                        lambda: worker.state["status"] == "STANDBY"
                        and worker.state["reason"] == "tap_silent_timeout",
                        timeout=3.0,
                    )
                )
                self.assertEqual(worker.state["frames_total"], 1)

                # 4. Stop bridge (simulating lte_watch restart) => stays STANDBY cleanly
                bridge.stop()
                bridge = None
                self.assertTrue(_wait_for(lambda: not worker.state["connected"]))
                with open(state_file, "r", encoding="utf-8") as fh:
                    st_after = json.load(fh)
                self.assertEqual(st_after["status"], "STANDBY")
                self.assertEqual(st_after["frames_total"], 1)
            finally:
                worker.stop()
                wt.join(timeout=2.0)
                if bridge is not None:
                    bridge.stop()
                for s in (diag_b, diag_p):
                    if s is not None:
                        try:
                            s.close()
                        except Exception:
                            pass

    def test_deframer_overflow_burst_preserves_valid_frames(self):
        deframer = lte_phy_tap.HdlcDeframer(max_buf=64)
        payloads = [bytes([0x10, i]) + (b"\xAA" * 16) for i in range(6)]
        burst = b"".join(lte_phy_tap.hdlc_encapsulate(p) for p in payloads)
        self.assertGreater(len(burst), 64)

        extracted = deframer.feed(burst)
        self.assertEqual(extracted, payloads)
        self.assertEqual(deframer.invalid_frames, 0)
        self.assertEqual(len(deframer._buf), 0)

    def test_deframer_corrupt_prefix_then_valid_frames_over_max_buf(self):
        deframer = lte_phy_tap.HdlcDeframer(max_buf=64)
        p1 = b"\x10\x01\x02\x03\x04\x05"
        p2 = b"\x10\x06\x07\x08\x09\x0a"
        stream = (b"X" * 80) + b"\x7e" + lte_phy_tap.hdlc_encapsulate(p1) + lte_phy_tap.hdlc_encapsulate(p2)
        self.assertGreater(len(stream), 64)

        extracted = deframer.feed(stream)
        self.assertEqual(extracted, [p1, p2])
        self.assertEqual(deframer.invalid_frames, 1)
        self.assertEqual(len(deframer._buf), 0)

    def test_deframer_unterminated_overflow_clears_buffer(self):
        deframer = lte_phy_tap.HdlcDeframer(max_buf=64)

        # Pure unterminated corrupt stream without 0x7e
        self.assertEqual(deframer.feed(b"Z" * 100), [])
        self.assertEqual(deframer.invalid_frames, 1)
        self.assertEqual(len(deframer._buf), 0)

        # Valid frame followed by oversized unterminated trailing garbage
        p1 = b"\x10\xaa\xbb\xcc"
        extracted = deframer.feed(lte_phy_tap.hdlc_encapsulate(p1) + (b"Y" * 100))
        self.assertEqual(extracted, [p1])
        self.assertEqual(deframer.invalid_frames, 2)
        self.assertEqual(len(deframer._buf), 0)

        # Subsequent valid frame still decodes cleanly
        p2 = b"\x10\x11\x22\x33"
        self.assertEqual(deframer.feed(lte_phy_tap.hdlc_encapsulate(p2)), [p2])
        self.assertEqual(deframer.invalid_frames, 2)

    def test_unpack_diag_log_rejects_truncated_payloads(self):
        qc_raw = ((50 * 1000000) << 20) + (15 << 16)

        # Truncated 0xB112: declared inner_len exceeds actual inner bytes
        phy_full = _make_0xb112_payload(-85, -77, length=200)
        phy_trunc = phy_full[:24]
        declared_phy_len = 12 + len(phy_full)
        phy_pkt = (
            struct.pack("<BBH", lte_phy_tap.DIAG_LOG_F, 0, declared_phy_len)
            + struct.pack("<HHQ", declared_phy_len, lte_phy_tap.LOG_PHY_SERING, qc_raw)
            + phy_trunc
        )
        self.assertIsNone(lte_phy_tap.unpack_diag_log(phy_pkt))

        # Truncated 0xB0C0: declared inner_len exceeds actual inner bytes
        # Craft bytes that would trigger parse_ext() fallback SIB branch if clamped
        rrc_hdr = struct.pack("<BBBBH", 19, 12, 0, 0, 208)
        rrc_ext = struct.pack("<IHBH", 2000, 512, 0x2D, 32)  # base_len=32
        # 4 bytes padding + sib_len=2 + 2 bytes payload (0xdead) -> clamped len triggers SIB fallback
        rrc_trunc_body = b"\x00\x00\x00\x00" + struct.pack("<H", 2) + b"\xde\xad"
        rrc_trunc = rrc_hdr + rrc_ext + rrc_trunc_body
        declared_rrc_len = 12 + len(rrc_hdr) + len(rrc_ext) + 32
        rrc_pkt = (
            struct.pack("<BBH", lte_phy_tap.DIAG_LOG_F, 0, declared_rrc_len)
            + struct.pack("<HHQ", declared_rrc_len, lte_phy_tap.LOG_RRC_OTA, qc_raw)
            + rrc_trunc
        )
        self.assertIsNone(lte_phy_tap.unpack_diag_log(rrc_pkt))

        # Valid packet with extra trailing bytes (log_inner_len < len(inner)) remains accepted
        valid_payload = _make_0xb112_payload(-89, -81, length=32)
        valid_inner_len = 12 + len(valid_payload)
        valid_with_trailing = (
            struct.pack("<BBH", lte_phy_tap.DIAG_LOG_F, 0, valid_inner_len)
            + struct.pack("<HHQ", valid_inner_len, lte_phy_tap.LOG_PHY_SERING, qc_raw)
            + valid_payload
            + b"\x99\x88\x77\x66"
        )
        unpacked = lte_phy_tap.unpack_diag_log(valid_with_trailing)
        self.assertIsNotNone(unpacked)
        log_type, qraw, payload = unpacked
        self.assertEqual(log_type, lte_phy_tap.LOG_PHY_SERING)
        self.assertEqual(qraw, qc_raw)
        self.assertEqual(payload, valid_payload)

    def test_worker_connects_over_ipv6_loopback(self):
        if not socket.has_ipv6:
            self.skipTest("IPv6 not supported by Python build")

        srv = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        try:
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("::1", 0))
            srv.listen(1)
        except OSError as exc:
            srv.close()
            self.skipTest(f"IPv6 loopback unavailable: {exc}")

        port = srv.getsockname()[1]
        qc_raw = ((1700000000 - lte_decode.QC_EPOCH) * 50) << 20
        frame = _make_diag_log_hdlc(0xB112, qc_raw, _make_0xb112_payload(-84, -76))
        stop_srv = threading.Event()

        def _serve_one():
            srv.settimeout(2.0)
            try:
                conn, _ = srv.accept()
            except OSError:
                return
            try:
                conn.sendall(frame)
                stop_srv.wait(timeout=2.0)
            finally:
                conn.close()

        st_thread = threading.Thread(target=_serve_one, daemon=True)
        st_thread.start()

        with tempfile.TemporaryDirectory() as td:
            out_dir = os.path.join(td, "phy_tap")
            state_file = os.path.join(td, "state.json")
            worker = lte_phy_tap.LtePhyTapWorker(
                tap_host="::1",
                tap_port=port,
                out_dir=out_dir,
                state_file=state_file,
                sidecar_file=os.path.join(td, "missing.json"),
                silence_timeout_s=5.0,
                backoff_min_s=0.05,
                backoff_max_s=0.2,
            )
            wt = threading.Thread(target=worker.run, daemon=True)
            wt.start()
            try:
                self.assertTrue(_wait_for(lambda: worker.state["frames_total"] == 1))
                self.assertEqual(worker.state["status"], "LIVE")
                self.assertEqual(worker.state["frames_0xb112"], 1)
                self.assertEqual(worker.state["tap_host"], "::1")

                files = sorted(f for f in os.listdir(out_dir) if f.endswith(".jsonl"))
                self.assertEqual(len(files), 1)
                with open(os.path.join(out_dir, files[0]), "r", encoding="utf-8") as fh:
                    recs = [json.loads(line) for line in fh if line.strip()]
                self.assertEqual(len(recs), 1)
                self.assertEqual(recs[0]["rssi_ant0_dbm"], -84)
                self.assertEqual(recs[0]["rssi_ant1_uncertified_dbm"], -76)
            finally:
                stop_srv.set()
                worker.stop()
                wt.join(timeout=2.0)
                st_thread.join(timeout=2.0)
                srv.close()

    def test_diag_gnss_log_mask_and_decode_0x1476_0x1477_0x1478(self):
        from deck.lab.gnss_probe.diag_gnss_decoder import (
            build_0x1476_payload,
            build_0x1477_payload,
            build_0x1478_payload,
        )

        masks = lte_phy_tap.build_diag_gnss_log_mask()
        self.assertIn(1, masks)
        self.assertEqual(masks[1]["codes"], ["0x1476", "0x1477", "0x1478"])
        mbytes = masks[1]["mask_bytes"]
        for code in (0x1476, 0x1477, 0x1478):
            item = code & 0x0FFF
            self.assertTrue(mbytes[item // 8] & (1 << (item % 8)))

        qc_raw = ((1700000000 - lte_decode.QC_EPOCH) * 50) << 20
        r_pos = lte_phy_tap.decode_log_record(0x1476, qc_raw, build_0x1476_payload(lat_deg=34.0522, lon_deg=-118.2437, alt_msl_m=89.0, sats_used=7))
        self.assertIsNotNone(r_pos)
        self.assertEqual(r_pos["type"], "gnss_0x1476")
        self.assertEqual(r_pos["log_code"], "0x1476")
        self.assertTrue(r_pos["fix_valid"])
        self.assertAlmostEqual(r_pos["lat"], 34.0522, places=4)
        self.assertAlmostEqual(r_pos["lon"], -118.2437, places=4)
        self.assertAlmostEqual(r_pos["alt"], 89.0, places=1)

        r_meas = lte_phy_tap.decode_log_record(
            0x1477,
            qc_raw,
            build_0x1477_payload([(0, 4, 40.5, 15.0, 21234567.0), (0, 9, 36.5, -20.0, 22345678.0)]),
        )
        self.assertIsNotNone(r_meas)
        self.assertEqual(r_meas["type"], "gnss_0x1477")
        self.assertAlmostEqual(r_meas["cn0_mean"], 38.5, places=2)

        r_clk = lte_phy_tap.decode_log_record(0x1478, qc_raw, build_0x1478_payload(clock_bias_ns=99.5))
        self.assertIsNotNone(r_clk)
        self.assertEqual(r_clk["type"], "gnss_0x1478")
        self.assertAlmostEqual(r_clk["clock_bias_ns"], 99.5, places=2)

        # Truncated GNSS payloads return None cleanly
        self.assertIsNone(lte_phy_tap.decode_log_record(0x1476, qc_raw, b"\x01\x02"))
        self.assertIsNone(lte_phy_tap.decode_log_record(0x1477, qc_raw, b"\x01\x03"))
        self.assertIsNone(lte_phy_tap.decode_log_record(0x1478, qc_raw, b"\x01\x01"))

    def test_end_to_end_bridge_fanout_diag_gnss_feeds_gnss_probe_and_verify_gate1(self):
        from pathlib import Path
        from deck.lab.gnss_probe import STATE_LIVE_MODEM_DIAG, STATE_STANDBY_DIAG_BUSY
        from deck.lab.gnss_probe.diag_gnss_decoder import (
            build_0x1476_payload,
            build_0x1477_payload,
            build_0x1478_payload,
        )
        from deck.lab.gnss_probe.verify import (
            load_jsonl,
            verify_consecutive_fixes,
            verify_geojson_projection,
        )

        diag_bridge_sock, diag_peer_sock = socket.socketpair()
        diag_bridge_sock.setblocking(False)
        st = {}

        with tempfile.TemporaryDirectory() as td:
            sock_path = os.path.join(td, "lte_watch", "diag.sock")
            bridge = lte_watch.DiagBridge(
                diag_bridge_sock.fileno(),
                st,
                sock_path=sock_path,
                allowed_uid=os.geteuid(),
                tap_port=0,
            )
            bridge.start()
            out_dir = os.path.join(td, "phy_tap")
            gnss_out_dir = os.path.join(td, "gnss_out")
            state_file = os.path.join(td, "state.json")
            worker = lte_phy_tap.LtePhyTapWorker(
                tap_host="127.0.0.1",
                tap_port=bridge.bound_tap_port,
                out_dir=out_dir,
                state_file=state_file,
                sidecar_file=os.path.join(td, "missing.json"),
                silence_timeout_s=5.0,
                backoff_min_s=0.05,
                backoff_max_s=0.2,
                enable_gnss=True,
                gnss_out_dir=gnss_out_dir,
            )
            wt = threading.Thread(target=worker.run, daemon=True)
            wt.start()
            ctrl = _connect_unix(sock_path)

            try:
                self.assertTrue(_wait_for(lambda: st["bridge_clients"] == 1 and st["tap_clients"] == 1))

                base_q = ((1700000000 - lte_decode.QC_EPOCH) * 50) << 20
                frames = [
                    _make_diag_log_hdlc(0xB112, base_q, _make_0xb112_payload(-85, -77)),
                    _make_diag_log_hdlc(0xB0C0, base_q + (1 << 16), _make_0xb0c0_payload()),
                    _make_diag_log_hdlc(
                        0x1477,
                        base_q + (2 << 16),
                        build_0x1477_payload(
                            [
                                (0, 3, 41.0, 25.0, 21100000.0),
                                (0, 8, 39.0, -15.0, 21900000.0),
                                (2, 14, 42.0, 40.0, 22800000.0),
                                (1, 6, 38.0, -50.0, 21500000.0),
                            ]
                        ),
                    ),
                    _make_diag_log_hdlc(0x1478, base_q + (3 << 16), build_0x1478_payload()),
                ]
                for i in range(10):
                    frames.append(
                        _make_diag_log_hdlc(
                            0x1476,
                            base_q + ((4 + i) << 16),
                            build_0x1476_payload(
                                gps_ms=345600000 + i * 1000,
                                lat_deg=37.7749 + i * 0.0001,
                                lon_deg=-122.4194 - i * 0.0001,
                                alt_msl_m=20.0 + i * 0.1,
                                sats_used=8,
                            ),
                        )
                    )
                wire = b"".join(frames)
                diag_peer_sock.sendall(wire)

                # Lossless control socket parity (0% QCSuper loss)
                self.assertEqual(_recv_exact(ctrl, len(wire)), wire)

                # Worker decodes all 14 frames (1 LTE PHY + 1 RRC + 1 0x1477 + 1 0x1478 + 10 0x1476)
                self.assertTrue(_wait_for(lambda: worker.state["frames_total"] == 14))
                self.assertEqual(worker.state["frames_0xb112"], 1)
                self.assertEqual(worker.state["frames_0xb0c0"], 1)
                self.assertEqual(worker.state["frames_0x1477"], 1)
                self.assertEqual(worker.state["frames_0x1478"], 1)
                self.assertEqual(worker.state["frames_0x1476"], 10)

                # gnss_probe artifacts populated with LIVE_MODEM_DIAG and pass Gate 1 / GeoJSON checks
                gnss_jsonl = Path(gnss_out_dir) / "gnss.jsonl"
                self.assertTrue(gnss_jsonl.is_file())
                records = load_jsonl(gnss_jsonl)
                self.assertEqual(len(records), 10)
                self.assertTrue(all(r["state"] == STATE_LIVE_MODEM_DIAG for r in records))
                self.assertTrue(all(r["source"] == "modem_diag" for r in records))
                self.assertTrue(verify_consecutive_fixes(records, min_consecutive=10)["passed"])
                self.assertTrue(verify_geojson_projection(records)["passed"])

                status_live = json.loads((Path(gnss_out_dir) / "status.json").read_text(encoding="utf-8"))
                self.assertEqual(status_live["state"], STATE_LIVE_MODEM_DIAG)
                self.assertEqual(status_live["synthetic_rows"], 0)
                self.assertIsNotNone(status_live["lat"])

                # Stop bridge -> gnss_probe status transitions strictly read-only to STANDBY_DIAG_BUSY
                bridge.stop()
                bridge = None
                self.assertTrue(
                    _wait_for(
                        lambda: json.loads(
                            (Path(gnss_out_dir) / "status.json").read_text(encoding="utf-8")
                        )["state"]
                        == STATE_STANDBY_DIAG_BUSY,
                        timeout=3.0,
                    )
                )
                status_standby = json.loads((Path(gnss_out_dir) / "status.json").read_text(encoding="utf-8"))
                self.assertIsNone(status_standby["lat"])
                self.assertIsNone(status_standby["lon"])
                self.assertIsNone(status_standby["alt"])
                self.assertEqual(status_standby["synthetic_rows"], 0)
            finally:
                worker.stop()
                wt.join(timeout=2.0)
                ctrl.close()
                if bridge is not None:
                    bridge.stop()
                diag_bridge_sock.close()
                diag_peer_sock.close()


if __name__ == "__main__":
    unittest.main()
