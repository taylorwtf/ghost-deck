import errno
import functools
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
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
LTE_DIR = os.path.join(DECK_DIR, "lte")
for path in (DECK_DIR, LTE_DIR):
    if path not in sys.path:
        sys.path.insert(0, path)

import lte_decode
import lte_watch
import usb_pull


class _QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        pass


def _make_phy_dlf_record(total_len=100, rssi_dbm=-85, qc_timestamp=0):
    """Build a valid DLF LOG_PHY_SERING (0xB112) record of total_len bytes."""
    assert total_len >= 12 + lte_decode.PHY_RSSI_OFF + 1
    header = struct.pack("<HHQ", total_len, lte_decode.LOG_PHY_SERING, qc_timestamp)
    body = bytearray(total_len - 12)
    body[lte_decode.PHY_RSSI_OFF] = rssi_dbm & 0xFF
    return header + bytes(body)


class TestLteWatchHardening(unittest.TestCase):
    def test_pump_waits_on_idle_nonblocking_pipe_and_forwards_bytes(self):
        r_fd, w_fd = os.pipe()
        os.set_blocking(r_fd, False)
        s_dst, s_peer = socket.socketpair()
        s_peer.settimeout(3.0)
        st = {"bytes": 0}
        t = threading.Thread(target=lte_watch.pump, args=(r_fd, s_dst, st), daemon=True)
        try:
            t.start()
            # Keep the pipe idle longer than a single non-blocking read would fail.
            time.sleep(0.25)
            self.assertTrue(t.is_alive(), "pump() must not exit on idle non-blocking pipe")

            os.write(w_fd, b"DIAG_FRAME_1")
            chunk1 = s_peer.recv(1024)
            self.assertEqual(chunk1, b"DIAG_FRAME_1")

            # Another idle gap before second write.
            time.sleep(0.15)
            self.assertTrue(t.is_alive())
            os.write(w_fd, b"DIAG_FRAME_2")
            chunk2 = s_peer.recv(1024)
            self.assertEqual(chunk2, b"DIAG_FRAME_2")
            self.assertEqual(st["bytes"], len(b"DIAG_FRAME_1") + len(b"DIAG_FRAME_2"))

            # Real EOF on pipe writer should cleanly shut down dst write side.
            os.close(w_fd)
            w_fd = -1
            t.join(timeout=3.0)
            self.assertFalse(t.is_alive(), "pump() should exit after real EOF")
            self.assertEqual(s_peer.recv(1024), b"")
        finally:
            if w_fd >= 0:
                os.close(w_fd)
            os.close(r_fd)
            s_dst.close()
            s_peer.close()

    def test_pump2_ignores_blocking_io_error_on_nonblocking_write(self):
        r_fd, w_fd = os.pipe()
        os.set_blocking(w_fd, False)
        s_srv, s_cli = socket.socketpair()
        st = {}
        real_write = os.write
        calls = {"count": 0}

        def flaky_write(fd, data):
            if fd == w_fd and calls["count"] == 0:
                calls["count"] += 1
                raise BlockingIOError(errno.EAGAIN, "temporarily unavailable")
            return real_write(fd, data)

        t = threading.Thread(target=lte_watch.pump2, args=(s_srv, w_fd, st), daemon=True)
        try:
            with mock.patch.object(lte_watch.os, "write", side_effect=flaky_write):
                t.start()
                s_cli.sendall(b"AT_DIAG_REQ")
                s_cli.shutdown(socket.SHUT_WR)
                t.join(timeout=3.0)
            self.assertFalse(t.is_alive())
            self.assertEqual(calls["count"], 1)
            received = os.read(r_fd, 1024)
            self.assertEqual(received, b"AT_DIAG_REQ")
        finally:
            os.close(r_fd)
            os.close(w_fd)
            s_srv.close()
            s_cli.close()

    def test_trim_ring_protects_active_pair_and_newest_file(self):
        tmpdir = tempfile.mkdtemp()
        try:
            with mock.patch.object(lte_watch, "RING", tmpdir), mock.patch.object(
                lte_watch, "CAP_BYTES", 50
            ):
                # Single active window exceeding CAP_BYTES must never be unlinked.
                active_pcap = os.path.join(tmpdir, "cap_20261217_080000.pcap")
                active_dlf = os.path.join(tmpdir, "cap_20261217_080000.pcap.dlf")
                with open(active_pcap, "wb") as f:
                    f.write(b"a" * 40)
                with open(active_dlf, "wb") as f:
                    f.write(b"b" * 40)

                st = {"active_files": ["cap_20261217_080000.pcap", "cap_20261217_080000.pcap.dlf"]}
                lte_watch.trim_ring(st)
                self.assertTrue(os.path.exists(active_pcap))
                self.assertTrue(os.path.exists(active_dlf))
                self.assertEqual(st.get("ring_trimmed", 0), 0)

                # Add a newer active window; older pair should be trimmed, newer pair kept.
                old_mtime = time.time() - 120
                os.utime(active_pcap, (old_mtime, old_mtime))
                os.utime(active_dlf, (old_mtime, old_mtime))

                new_pcap = os.path.join(tmpdir, "cap_20261217_081000.pcap")
                new_dlf = os.path.join(tmpdir, "cap_20261217_081000.pcap.dlf")
                with open(new_pcap, "wb") as f:
                    f.write(b"c" * 40)
                with open(new_dlf, "wb") as f:
                    f.write(b"d" * 40)

                st["active_files"] = ["cap_20261217_081000.pcap", "cap_20261217_081000.pcap.dlf"]
                lte_watch.trim_ring(st)
                self.assertFalse(os.path.exists(active_pcap))
                self.assertFalse(os.path.exists(active_dlf))
                self.assertTrue(os.path.exists(new_pcap))
                self.assertTrue(os.path.exists(new_dlf))
                self.assertEqual(st["ring_trimmed"], 2)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


class TestLteDecodeHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self.patches = [
            mock.patch.object(lte_decode, "RING", self.ring_dir),
            mock.patch.object(lte_decode, "RFDB", os.path.join(self.tmpdir, "rf.db")),
            mock.patch.object(lte_decode, "LTE_STATE", os.path.join(self.tmpdir, "lte_state.json")),
            mock.patch.object(lte_decode, "STATE_F", os.path.join(self.tmpdir, "decode_state.json")),
            mock.patch.object(lte_decode, "CELLS_F", os.path.join(self.tmpdir, "decoded_cells.json")),
            mock.patch.object(lte_decode, "PHY_F", os.path.join(self.tmpdir, "phy_rssi.json")),
            mock.patch.object(lte_decode, "MIB_F", os.path.join(self.tmpdir, "mib_obs.json")),
            mock.patch.object(lte_decode, "PAGE_F", os.path.join(self.tmpdir, "paging_obs.json")),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_partial_dlf_record_holds_offset_and_decodes_when_completed(self):
        dlf_name = "cap_20261217_080000.pcap.dlf"
        dlf_path = os.path.join(self.ring_dir, dlf_name)
        full_rec = _make_phy_dlf_record(total_len=100, rssi_dbm=-85)

        # Write only the first 32 bytes (partial record with ln=100).
        with open(dlf_path, "wb") as f:
            f.write(full_rec[:32])

        lte_decode.decode_once()

        with open(lte_decode.STATE_F) as f:
            st1 = json.load(f)
        self.assertEqual(st1["offsets"][dlf_name], 0)
        self.assertFalse(os.path.exists(lte_decode.PHY_F))

        # Append the remaining 68 bytes and re-run decode_once().
        with open(dlf_path, "ab") as f:
            f.write(full_rec[32:])

        lte_decode.decode_once()

        with open(lte_decode.STATE_F) as f:
            st2 = json.load(f)
        self.assertEqual(st2["offsets"][dlf_name], 100)
        self.assertEqual(st2["sha"][dlf_name], 100)

        with open(lte_decode.PHY_F) as f:
            phy = json.load(f)
        self.assertEqual(phy["last_rssi"], -85)
        self.assertEqual(phy["n"], 1)

        # No leftover .tmp files from atomic JSON writes.
        leftover_tmps = [x for x in os.listdir(self.tmpdir) if x.endswith(".tmp")]
        self.assertEqual(leftover_tmps, [])

    def test_prunes_deleted_dlf_keys_from_offsets_and_sha(self):
        live_name = "cap_live.pcap.dlf"
        gone_name = "cap_rotated_out.pcap.dlf"
        live_path = os.path.join(self.ring_dir, live_name)
        with open(live_path, "wb") as f:
            f.write(_make_phy_dlf_record(total_len=64, rssi_dbm=-90))

        # Seed decode_state.json with both live and rotated-out files.
        lte_decode.save_state(
            {
                "offsets": {live_name: 0, gone_name: 4096},
                "sha": {live_name: 0, gone_name: 4096},
            }
        )

        lte_decode.decode_once()

        with open(lte_decode.STATE_F) as f:
            st = json.load(f)
        self.assertIn(live_name, st["offsets"])
        self.assertEqual(st["offsets"][live_name], 64)
        self.assertNotIn(gone_name, st["offsets"])
        self.assertNotIn(gone_name, st.get("sha", {}))


class TestUsbPullHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.remote_dir = os.path.join(self.tmpdir, "remote")
        self.local_dir = os.path.join(self.tmpdir, "local")
        self.state_path = os.path.join(self.tmpdir, "usb_pull_state.json")
        os.makedirs(self.remote_dir, exist_ok=True)
        os.makedirs(self.local_dir, exist_ok=True)

        handler = functools.partial(_QuietHandler, directory=self.remote_dir)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.server_thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.server_thread.join(timeout=2.0)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_sync_refreshes_growing_dlf_and_writes_state_atomically(self):
        remote_dlf = os.path.join(self.remote_dir, "cap_001.pcap.dlf")
        with open(remote_dlf, "wb") as f:
            f.write(b"A" * 50)

        replace_calls = []
        real_replace = os.replace

        def tracking_replace(src, dst):
            replace_calls.append((src, dst))
            return real_replace(src, dst)

        with mock.patch.object(usb_pull, "BASE", f"http://127.0.0.1:{self.port}/"), mock.patch.object(
            usb_pull, "OUT", self.local_dir
        ), mock.patch.object(usb_pull, "STATE", self.state_path), mock.patch.object(
            usb_pull, "CAP", 1024 * 1024
        ), mock.patch.object(
            usb_pull.os, "replace", side_effect=tracking_replace
        ):
            # Initial sync pulls the 50-byte file.
            self.assertEqual(usb_pull.sync(), 1)
            local_dlf = os.path.join(self.local_dir, "cap_001.pcap.dlf")
            self.assertEqual(os.path.getsize(local_dlf), 50)
            self.assertTrue(
                any(dst == self.state_path and src.endswith(".tmp") for src, dst in replace_calls),
                "usb_pull_state.json must be written atomically via os.replace()",
            )

            # Second sync with unchanged remote file skips re-download.
            self.assertEqual(usb_pull.sync(), 0)

            # Remote file grows to 120 bytes; next sync re-downloads it.
            with open(remote_dlf, "ab") as f:
                f.write(b"B" * 70)
            self.assertEqual(usb_pull.sync(), 1)
            with open(local_dlf, "rb") as f:
                self.assertEqual(f.read(), b"A" * 50 + b"B" * 70)

            with open(self.state_path) as f:
                state = json.load(f)
            self.assertEqual(state["pulled"], 1)
            self.assertEqual(state["files"], 1)
            self.assertIn("ts", state)
            self.assertFalse(os.path.exists(self.state_path + ".tmp"))

    def test_sync_cap_trimming_protects_newest_local_file(self):
        old_file = os.path.join(self.local_dir, "cap_001.pcap")
        new_file = os.path.join(self.local_dir, "cap_002.pcap")
        with open(old_file, "wb") as f:
            f.write(b"X" * 80)
        old_mtime = time.time() - 60
        os.utime(old_file, (old_mtime, old_mtime))
        with open(new_file, "wb") as f:
            f.write(b"Y" * 80)

        with mock.patch.object(usb_pull, "BASE", f"http://127.0.0.1:{self.port}/"), mock.patch.object(
            usb_pull, "OUT", self.local_dir
        ), mock.patch.object(usb_pull, "STATE", self.state_path), mock.patch.object(
            usb_pull, "CAP", 50
        ):
            usb_pull.sync()
            self.assertFalse(os.path.exists(old_file), "older file over CAP should be trimmed")
            self.assertTrue(os.path.exists(new_file), "newest local file must be protected")


if __name__ == "__main__":
    unittest.main()
