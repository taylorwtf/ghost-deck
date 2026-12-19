import os
import socket
import struct
import sys
import tempfile
import threading
import unittest
import warnings
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_supervisor  # noqa: E402

NTP_EPOCH_OFFSET = 2208988800
TEST_NONCE = b"\x11\x22\x33\x44\x55\x66\x77\x88"


def _build_ntp_reply(
    unix_seconds=None,
    raw_tx_seconds=None,
    originate_ts=TEST_NONCE,
    li=0,
    vn=3,
    mode=4,
    stratum=2,
):
    """Build a 48-byte RFC 5905 NTP reply packet (valid server defaults)."""
    if raw_tx_seconds is None:
        raw_tx_seconds = int(unix_seconds) + NTP_EPOCH_OFFSET
    packet = bytearray(48)
    packet[0] = ((li & 0x3) << 6) | ((vn & 0x7) << 3) | (mode & 0x7)
    packet[1] = stratum & 0xFF
    if originate_ts is not None:
        packet[24:32] = originate_ts
    struct.pack_into("!I", packet, 40, raw_tx_seconds)
    return bytes(packet)


def _make_mock_socket(reply=None, recv_side_effect=None):
    sock = mock.MagicMock()
    sock.__enter__.return_value = sock
    sock.__exit__.return_value = False
    if recv_side_effect is not None:
        sock.recv.side_effect = recv_side_effect
    else:
        sock.recv.return_value = reply
    return sock


class TestDeckSupervisorSNTP(unittest.TestCase):
    def test_default_sntp_configuration(self):
        self.assertEqual(deck_supervisor.SNTP_DEFAULT_HOST, "129.6.1.1")
        self.assertEqual(deck_supervisor.SNTP_DEFAULT_PORT, 123)
        self.assertEqual(deck_supervisor.SNTP_DEFAULT_TIMEOUT, 2.0)
        self.assertEqual(deck_supervisor.SNTP_MIN_UNIX_TS, 1735689600)
        self.assertEqual(deck_supervisor.SNTP_DEFAULT_MAX_STEP_S, 3600.0)

    def test_valid_48_byte_reply_steps_clock_and_closes_socket(self):
        target_ts = 1765000000
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
        logs = []

        with mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(deck_supervisor, "SNTP_HOST", "129.6.1.1"), \
             mock.patch.object(deck_supervisor, "SNTP_PORT", 123), \
             mock.patch.object(deck_supervisor, "SNTP_TIMEOUT", 2.0), \
             mock.patch.object(deck_supervisor, "SNTP_MAX_STEP_S", 3600.0), \
             mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
             mock.patch.object(deck_supervisor.socket, "socket", return_value=sock) as m_sock, \
             mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 60), \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0) as m_call, \
             mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
            os.environ.pop("DECK_SNTP_HOST", None)
            os.environ.pop("DECK_SNTP_PORT", None)
            os.environ.pop("DECK_SNTP_TIMEOUT", None)
            os.environ.pop("DECK_SNTP_MAX_STEP_S", None)
            ok = deck_supervisor.sntp()

        self.assertTrue(ok)
        m_sock.assert_called_once_with(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout.assert_called_once_with(2.0)
        sock.connect.assert_called_once_with(("129.6.1.1", 123))
        sock.send.assert_called_once_with(b"\x1b" + 39 * b"\0" + TEST_NONCE)
        sock.__exit__.assert_called_once()
        m_call.assert_called_once_with(["/bin/date", "-u", "-s", "@%d" % target_ts])
        self.assertEqual(logs, ["NTP step to %d" % target_ts])

    def test_sub_2_second_drift_is_noop(self):
        target_ts = 1765000000
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
        logs = []

        with mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
             mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 1.5), \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
             mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
            ok = deck_supervisor.sntp()

        self.assertTrue(ok)
        m_call.assert_not_called()
        sock.__exit__.assert_called_once()
        self.assertEqual(logs, [])

    def test_truncated_packet_logs_error_and_skips_step(self):
        sock = _make_mock_socket(reply=b"\x1c" + b"\x00" * 40)  # 41 bytes (< 48)
        logs = []

        with mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
             mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
             mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
            ok = deck_supervisor.sntp()

        self.assertFalse(ok)
        m_call.assert_not_called()
        sock.__exit__.assert_called_once()
        self.assertEqual(len(logs), 1)
        self.assertIn("truncated packet", logs[0])

    def test_mismatched_originate_timestamp_rejected(self):
        target_ts = 1765000000
        for bad_orig in (b"\x00" * 8, b"\xaa\xbb\xcc\xdd\xee\xff\x00\x11"):
            sock = _make_mock_socket(
                reply=_build_ntp_reply(unix_seconds=target_ts, originate_ts=bad_orig)
            )
            logs = []

            with mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
                 mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
                 mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 30), \
                 mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
                 mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
                ok = deck_supervisor.sntp()

            self.assertFalse(ok)
            m_call.assert_not_called()
            sock.__exit__.assert_called_once()
            self.assertEqual(len(logs), 1)
            self.assertIn("originate timestamp mismatch", logs[0])

    def test_invalid_header_li_mode_stratum_rejected(self):
        target_ts = 1765000000
        bad_headers = [
            {"li": 3, "mode": 4, "stratum": 2},   # LI=3 unsynchronized
            {"li": 0, "mode": 0, "stratum": 2},   # Mode=0 reserved
            {"li": 0, "mode": 3, "stratum": 2},   # Mode=3 client
            {"li": 0, "mode": 5, "stratum": 2},   # Mode=5 broadcast
            {"li": 0, "mode": 4, "stratum": 0},   # Stratum=0 Kiss-o'-Death
            {"li": 0, "mode": 4, "stratum": 16},  # Stratum=16 unsynchronized
            {"li": 0, "mode": 4, "stratum": 255}, # Stratum>16
        ]
        for hdr in bad_headers:
            sock = _make_mock_socket(
                reply=_build_ntp_reply(unix_seconds=target_ts, **hdr)
            )
            logs = []

            with mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
                 mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
                 mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 30), \
                 mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
                 mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
                ok = deck_supervisor.sntp()

            self.assertFalse(ok, "expected rejection for header %r" % (hdr,))
            m_call.assert_not_called()
            sock.__exit__.assert_called_once()
            self.assertEqual(len(logs), 1)
            self.assertIn("invalid header", logs[0])

    def test_zero_non_positive_and_pre_floor_transmit_timestamp_skips_step(self):
        pre_floor_raw = (
            0,
            NTP_EPOCH_OFFSET,
            NTP_EPOCH_OFFSET - 10,
            NTP_EPOCH_OFFSET + 86400,  # 1970-01-02T00:00:00Z
            NTP_EPOCH_OFFSET + deck_supervisor.SNTP_MIN_UNIX_TS - 1,
        )
        for raw_tx in pre_floor_raw:
            sock = _make_mock_socket(reply=_build_ntp_reply(raw_tx_seconds=raw_tx))
            logs = []

            with mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
                 mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
                 mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
                 mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
                ok = deck_supervisor.sntp()

            self.assertFalse(ok, "expected rejection for raw_tx=%d" % raw_tx)
            m_call.assert_not_called()
            sock.__exit__.assert_called_once()
            self.assertEqual(len(logs), 1)
            self.assertIn("invalid transmit timestamp", logs[0])

    def test_excessive_step_delta_refused_when_clock_above_floor(self):
        local_ts = 1765000000
        for target_ts in (
            local_ts + 3601,       # just over default 1h forward
            local_ts - 7200,       # 2h backward
            2085978495,            # year 2036 max 32-bit NTP forward attack
        ):
            sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
            logs = []

            with mock.patch.dict(os.environ, {}, clear=False), \
                 mock.patch.object(deck_supervisor, "SNTP_MAX_STEP_S", 3600.0), \
                 mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
                 mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
                 mock.patch.object(deck_supervisor.time, "time", return_value=local_ts), \
                 mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
                 mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
                os.environ.pop("DECK_SNTP_MAX_STEP_S", None)
                ok = deck_supervisor.sntp()

            self.assertFalse(ok, "expected step refusal for target_ts=%d" % target_ts)
            m_call.assert_not_called()
            sock.__exit__.assert_called_once()
            self.assertEqual(len(logs), 1)
            self.assertIn("NTP step refused", logs[0])

    def test_custom_max_step_env_and_invalid_fallback(self):
        local_ts = 1765000000
        target_ts = local_ts + 120  # 120s delta

        # Stricter threshold of 60s refuses 120s step
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
        logs = []
        with mock.patch.dict(os.environ, {"DECK_SNTP_MAX_STEP_S": "60"}), \
             mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
             mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.time, "time", return_value=local_ts), \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
             mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
            ok = deck_supervisor.sntp()

        self.assertFalse(ok)
        m_call.assert_not_called()
        self.assertEqual(len(logs), 1)
        self.assertIn("NTP step refused", logs[0])

        # Invalid max step values fall back to default 3600s, allowing 120s step
        for bad_max in ("notanumber", "0", "-10", "nan", "inf", ""):
            sock2 = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
            with mock.patch.dict(os.environ, {"DECK_SNTP_MAX_STEP_S": bad_max}), \
                 mock.patch.object(deck_supervisor, "SNTP_MAX_STEP_S", 3600.0), \
                 mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
                 mock.patch.object(deck_supervisor.socket, "socket", return_value=sock2), \
                 mock.patch.object(deck_supervisor.time, "time", return_value=local_ts), \
                 mock.patch.object(deck_supervisor.subprocess, "call", return_value=0) as m_call2, \
                 mock.patch.object(deck_supervisor, "_log"):
                ok = deck_supervisor.sntp()

            self.assertTrue(ok, "expected fallback to allow 120s step for %r" % bad_max)
            m_call2.assert_called_once_with(["/bin/date", "-u", "-s", "@%d" % target_ts])

    def test_cold_boot_dead_rtc_allows_forward_step_to_valid_post_floor_time(self):
        target_ts = 1765000000
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
        logs = []

        with mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
             mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.time, "time", return_value=100.0), \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0) as m_call, \
             mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
            ok = deck_supervisor.sntp()

        self.assertTrue(ok)
        m_call.assert_called_once_with(["/bin/date", "-u", "-s", "@%d" % target_ts])
        self.assertEqual(logs, ["NTP step to %d" % target_ts])

    def test_nonzero_date_exit_code_logs_failure_without_step_log(self):
        target_ts = 1765000000
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
        logs = []

        with mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
             mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 120), \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=1), \
             mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
            ok = deck_supervisor.sntp()

        self.assertFalse(ok)
        sock.__exit__.assert_called_once()
        self.assertEqual(len(logs), 1)
        self.assertIn("NTP step failed", logs[0])
        self.assertIn("1", logs[0])
        self.assertNotIn("NTP step to", logs[0])

    def test_timeout_closes_socket_and_logs_error(self):
        sock = _make_mock_socket(recv_side_effect=socket.timeout("timed out"))
        logs = []

        with mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
             mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
             mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
            ok = deck_supervisor.sntp()

        self.assertFalse(ok)
        m_call.assert_not_called()
        sock.__exit__.assert_called_once()
        self.assertEqual(len(logs), 1)
        self.assertIn("NTP sync error", logs[0])
        self.assertIn("timed out", logs[0])

    def test_unpack_error_logs_error_and_closes_socket(self):
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=1765000000))
        logs = []

        with mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
             mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.struct, "unpack", side_effect=struct.error("bad buffer")), \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
             mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
            ok = deck_supervisor.sntp()

        self.assertFalse(ok)
        m_call.assert_not_called()
        sock.__exit__.assert_called_once()
        self.assertEqual(len(logs), 1)
        self.assertIn("NTP sync error", logs[0])
        self.assertIn("bad buffer", logs[0])

    def test_empty_sntp_host_disables_sync(self):
        for empty_val in ("", "   "):
            logs = []
            with mock.patch.dict(os.environ, {"DECK_SNTP_HOST": empty_val}), \
                 mock.patch.object(deck_supervisor.socket, "socket") as m_sock, \
                 mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
                 mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
                ok = deck_supervisor.sntp()

            self.assertFalse(ok)
            m_sock.assert_not_called()
            m_call.assert_not_called()
            self.assertEqual(logs, [])

    def test_custom_env_config_and_invalid_fallbacks(self):
        target_ts = 1765000000
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))

        with mock.patch.dict(
            os.environ,
            {
                "DECK_SNTP_HOST": "10.0.0.5",
                "DECK_SNTP_PORT": "1123",
                "DECK_SNTP_TIMEOUT": "0.75",
            },
        ), \
             mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
             mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.time, "time", return_value=target_ts), \
             mock.patch.object(deck_supervisor, "_log"):
            ok = deck_supervisor.sntp()

        self.assertTrue(ok)
        sock.settimeout.assert_called_once_with(0.75)
        sock.connect.assert_called_once_with(("10.0.0.5", 1123))
        sock.send.assert_called_once_with(b"\x1b" + 39 * b"\0" + TEST_NONCE)

        # Invalid port and timeout fall back to defaults
        for bad_port, bad_timeout in (
            ("notanint", "notanumber"),
            ("0", "0"),
            ("-5", "-2.0"),
            ("70000", "nan"),
            ("", "inf"),
        ):
            sock2 = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
            with mock.patch.dict(
                os.environ,
                {
                    "DECK_SNTP_HOST": "10.0.0.6",
                    "DECK_SNTP_PORT": bad_port,
                    "DECK_SNTP_TIMEOUT": bad_timeout,
                },
            ), \
                 mock.patch.object(deck_supervisor, "SNTP_PORT", 123), \
                 mock.patch.object(deck_supervisor, "SNTP_TIMEOUT", 2.0), \
                 mock.patch.object(deck_supervisor.os, "urandom", return_value=TEST_NONCE), \
                 mock.patch.object(deck_supervisor.socket, "socket", return_value=sock2), \
                 mock.patch.object(deck_supervisor.time, "time", return_value=target_ts), \
                 mock.patch.object(deck_supervisor, "_log"):
                ok = deck_supervisor.sntp()

            self.assertTrue(ok)
            sock2.settimeout.assert_called_once_with(2.0)
            sock2.connect.assert_called_once_with(("10.0.0.6", 123))
            sock2.send.assert_called_once_with(b"\x1b" + 39 * b"\0" + TEST_NONCE)

    def test_real_loopback_udp_socket_echoes_nonce_and_closes_without_resource_warning(self):
        target_ts = 1765000123
        seen_requests = []
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        server.settimeout(2.0)

        def serve_once():
            try:
                data, addr = server.recvfrom(1024)
                seen_requests.append(data)
                reply = _build_ntp_reply(
                    unix_seconds=target_ts,
                    originate_ts=data[40:48],
                )
                server.sendto(reply, addr)
            finally:
                server.close()

        thread = threading.Thread(target=serve_once, daemon=True)
        thread.start()

        logs = []
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with mock.patch.dict(
                os.environ,
                {
                    "DECK_SNTP_HOST": "127.0.0.1",
                    "DECK_SNTP_PORT": str(port),
                    "DECK_SNTP_TIMEOUT": "1.0",
                },
            ), \
                 mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 30), \
                 mock.patch.object(deck_supervisor.subprocess, "call", return_value=0) as m_call, \
                 mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
                ok = deck_supervisor.sntp()

        thread.join(timeout=2.0)
        self.assertTrue(ok)
        self.assertEqual(len(seen_requests), 1)
        self.assertEqual(len(seen_requests[0]), 48)
        self.assertEqual(seen_requests[0][0], 0x1B)
        self.assertNotEqual(seen_requests[0][40:48], b"\x00" * 8)
        m_call.assert_called_once_with(["/bin/date", "-u", "-s", "@%d" % target_ts])
        self.assertEqual(logs, ["NTP step to %d" % target_ts])
        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])

    def test_real_loopback_rejects_li3_stratum0_1970_spoof(self):
        reply = bytearray(48)
        reply[0] = (3 << 6) | (3 << 3) | 4  # LI=3 (unsynchronized), VN=3, Mode=4
        reply[1] = 0                        # Stratum=0 (Kiss-o'-Death)
        struct.pack_into("!I", reply, 40, NTP_EPOCH_OFFSET + 86400)  # 1970-01-02T00:00:00Z

        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        server.settimeout(2.0)

        def serve_once():
            try:
                data, addr = server.recvfrom(1024)
                pkt = bytearray(reply)
                pkt[24:32] = data[40:48]  # even with echoed nonce, header/floor must reject
                server.sendto(bytes(pkt), addr)
            finally:
                server.close()

        thread = threading.Thread(target=serve_once, daemon=True)
        thread.start()

        logs = []
        with mock.patch.dict(
            os.environ,
            {
                "DECK_SNTP_HOST": "127.0.0.1",
                "DECK_SNTP_PORT": str(port),
                "DECK_SNTP_TIMEOUT": "1.0",
            },
        ), \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
             mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
            ok = deck_supervisor.sntp()

        thread.join(timeout=2.0)
        self.assertFalse(ok)
        m_call.assert_not_called()
        self.assertEqual(len(logs), 1)
        self.assertIn("invalid header", logs[0])

    def test_real_loopback_ignores_reply_from_unexpected_peer_port(self):
        target_ts = 1765000123
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        server.settimeout(2.0)

        spoofer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        spoofer.bind(("127.0.0.1", 0))

        def serve_from_wrong_port():
            try:
                data, addr = server.recvfrom(1024)
                forged = _build_ntp_reply(
                    unix_seconds=target_ts,
                    originate_ts=data[40:48],
                )
                # Send valid reply with matching nonce, but from a different UDP port
                spoofer.sendto(forged, addr)
            finally:
                spoofer.close()
                server.close()

        thread = threading.Thread(target=serve_from_wrong_port, daemon=True)
        thread.start()

        logs = []
        with mock.patch.dict(
            os.environ,
            {
                "DECK_SNTP_HOST": "127.0.0.1",
                "DECK_SNTP_PORT": str(port),
                "DECK_SNTP_TIMEOUT": "0.25",
            },
        ), \
             mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 30), \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
             mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
            ok = deck_supervisor.sntp()

        thread.join(timeout=2.0)
        self.assertFalse(ok)
        m_call.assert_not_called()
        self.assertEqual(len(logs), 1)
        self.assertIn("NTP sync error", logs[0])

    def test_run_cycle_uses_monotonic_clock_for_sntp_scheduling(self):
        with tempfile.TemporaryDirectory() as tmp:
            uid = os.getuid()
            deck_dir = os.path.join(tmp, "deck")
            log_dir = os.path.join(deck_dir, "logs")
            proc_root = os.path.join(tmp, "proc")
            os.makedirs(log_dir, mode=0o700)
            os.chmod(deck_dir, 0o700)
            os.chmod(log_dir, 0o700)
            os.makedirs(proc_root, mode=0o700)
            # Mark kiosk alive so run_cycle doesn't call /system/bin/am
            kiosk_dir = os.path.join(proc_root, "500")
            os.makedirs(kiosk_dir)
            with open(os.path.join(kiosk_dir, "cmdline"), "wb") as fh:
                fh.write(deck_supervisor.KIOSK_PKG.encode("utf-8") + b"\x00")

            log_path = os.path.join(log_dir, "deck.log")
            kmsg_path = os.path.join(tmp, "kmsg")
            no_legacy = os.path.join(tmp, "no_legacy.sh")
            refusal_state = {}

            # Simulate low uptime (50s), then +1000s (no sync), then +1801s with wall clock stepped backward to 1970
            mono_values = iter([50.0, 1050.0, 1851.0])
            wall_values = iter([1765000000.0, 1765001000.0, 86400.0])

            with mock.patch.object(deck_supervisor, "last_sntp", None), \
                 mock.patch.object(deck_supervisor.time, "monotonic", side_effect=mono_values), \
                 mock.patch.object(deck_supervisor.time, "time", side_effect=wall_values), \
                 mock.patch.object(deck_supervisor, "sntp", return_value=True) as m_sntp, \
                 mock.patch.object(deck_supervisor, "maybe_daily_export"):
                for _ in range(3):
                    deck_supervisor.run_cycle(
                        deck_dir=deck_dir,
                        daemons=[],
                        log_path=log_path,
                        kmsg_path=kmsg_path,
                        proc_root=proc_root,
                        expected_uid=uid,
                        legacy_ble=no_legacy,
                        refusal_state=refusal_state,
                        run_periodic=True,
                        kiosk_wait=0,
                        enable_wifi_motion_lab=False,
                    )

            # Should fire on startup (mono=50.0) and again at mono=1851.0 despite wall clock jumping to 86400
            self.assertEqual(m_sntp.call_count, 2)


if __name__ == "__main__":
    unittest.main()
