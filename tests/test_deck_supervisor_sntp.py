import os
import socket
import struct
import sys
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


def _build_ntp_reply(unix_seconds=None, raw_tx_seconds=None):
    """Build a valid 48-byte RFC 5905 NTP server reply packet."""
    if raw_tx_seconds is None:
        raw_tx_seconds = int(unix_seconds) + NTP_EPOCH_OFFSET
    packet = bytearray(48)
    packet[0] = 0x1C  # LI=0, VN=3, Mode=4 (server)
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

    def test_valid_48_byte_reply_steps_clock_and_closes_socket(self):
        target_ts = 1765000000
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
        logs = []

        with mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(deck_supervisor, "SNTP_HOST", "129.6.1.1"), \
             mock.patch.object(deck_supervisor, "SNTP_PORT", 123), \
             mock.patch.object(deck_supervisor, "SNTP_TIMEOUT", 2.0), \
             mock.patch.object(deck_supervisor.socket, "socket", return_value=sock) as m_sock, \
             mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 60), \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0) as m_call, \
             mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
            os.environ.pop("DECK_SNTP_HOST", None)
            os.environ.pop("DECK_SNTP_PORT", None)
            os.environ.pop("DECK_SNTP_TIMEOUT", None)
            ok = deck_supervisor.sntp()

        self.assertTrue(ok)
        m_sock.assert_called_once_with(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout.assert_called_once_with(2.0)
        sock.sendto.assert_called_once_with(b"\x1b" + 47 * b"\0", ("129.6.1.1", 123))
        sock.__exit__.assert_called_once()
        m_call.assert_called_once_with(["/bin/date", "-u", "-s", "@%d" % target_ts])
        self.assertEqual(logs, ["NTP step to %d" % target_ts])

    def test_sub_2_second_drift_is_noop(self):
        target_ts = 1765000000
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
        logs = []

        with mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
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

        with mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
             mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
            ok = deck_supervisor.sntp()

        self.assertFalse(ok)
        m_call.assert_not_called()
        sock.__exit__.assert_called_once()
        self.assertEqual(len(logs), 1)
        self.assertIn("truncated packet", logs[0])

    def test_zero_and_non_positive_transmit_timestamp_skips_step(self):
        for raw_tx in (0, NTP_EPOCH_OFFSET, NTP_EPOCH_OFFSET - 10):
            sock = _make_mock_socket(reply=_build_ntp_reply(raw_tx_seconds=raw_tx))
            logs = []

            with mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
                 mock.patch.object(deck_supervisor.subprocess, "call") as m_call, \
                 mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
                ok = deck_supervisor.sntp()

            self.assertFalse(ok)
            m_call.assert_not_called()
            sock.__exit__.assert_called_once()
            self.assertEqual(len(logs), 1)
            self.assertIn("invalid transmit timestamp", logs[0])

    def test_nonzero_date_exit_code_logs_failure_without_step_log(self):
        target_ts = 1765000000
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
        logs = []

        with mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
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

        with mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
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

        with mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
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
             mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.time, "time", return_value=target_ts), \
             mock.patch.object(deck_supervisor, "_log"):
            ok = deck_supervisor.sntp()

        self.assertTrue(ok)
        sock.settimeout.assert_called_once_with(0.75)
        sock.sendto.assert_called_once_with(b"\x1b" + 47 * b"\0", ("10.0.0.5", 1123))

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
                 mock.patch.object(deck_supervisor.socket, "socket", return_value=sock2), \
                 mock.patch.object(deck_supervisor.time, "time", return_value=target_ts), \
                 mock.patch.object(deck_supervisor, "_log"):
                ok = deck_supervisor.sntp()

            self.assertTrue(ok)
            sock2.settimeout.assert_called_once_with(2.0)
            sock2.sendto.assert_called_once_with(b"\x1b" + 47 * b"\0", ("10.0.0.6", 123))

    def test_real_loopback_udp_socket_closes_without_resource_warning(self):
        target_ts = 1765000123
        reply = _build_ntp_reply(unix_seconds=target_ts)
        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        server.settimeout(2.0)

        def serve_once():
            try:
                _data, addr = server.recvfrom(1024)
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
        m_call.assert_called_once_with(["/bin/date", "-u", "-s", "@%d" % target_ts])
        self.assertEqual(logs, ["NTP step to %d" % target_ts])
        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])

    def test_run_cycle_sntp_survives_backward_wall_clock_step(self):
        orig_last_sntp = deck_supervisor.last_sntp
        wall_clock = [1765007200.0]
        mono_clock = [15.0]
        sntp_calls = []

        def fake_sntp():
            sntp_calls.append((mono_clock[0], wall_clock[0]))
            if len(sntp_calls) == 1:
                # Simulate SNTP stepping a fast RTC backward by 2 hours
                wall_clock[0] -= 7200.0
            return True

        try:
            deck_supervisor.last_sntp = None
            with mock.patch.object(deck_supervisor.time, "time", side_effect=lambda: wall_clock[0]), \
                 mock.patch.object(deck_supervisor.time, "monotonic", side_effect=lambda: mono_clock[0]), \
                 mock.patch.object(deck_supervisor, "snapshot_proc", return_value=[]), \
                 mock.patch.object(deck_supervisor, "is_kiosk_alive", return_value=True), \
                 mock.patch.object(deck_supervisor, "check_ble_poll_target", return_value=(False, "absent")), \
                 mock.patch.object(deck_supervisor, "write_log", return_value=True), \
                 mock.patch.object(deck_supervisor, "verify_trusted_log", return_value=(False, "skip")), \
                 mock.patch.object(deck_supervisor, "maybe_daily_export_async", return_value=False), \
                 mock.patch.object(deck_supervisor, "sntp", side_effect=fake_sntp):
                # First cycle right after boot (monotonic < 1800): must still run SNTP
                deck_supervisor.run_cycle(
                    daemons=[],
                    expected_uid=os.getuid(),
                    refusal_state={},
                    run_periodic=True,
                    enable_wifi_motion_lab=False,
                )
                self.assertEqual(len(sntp_calls), 1)

                # Advance monotonic by 985s (wall clock still well behind initial value)
                mono_clock[0] = 1000.0
                wall_clock[0] += 985.0
                deck_supervisor.run_cycle(
                    daemons=[],
                    expected_uid=os.getuid(),
                    refusal_state={},
                    run_periodic=True,
                    enable_wifi_motion_lab=False,
                )
                self.assertEqual(len(sntp_calls), 1)

                # Advance monotonic past 1800s since first sync (wall clock STILL < initial 1765007200)
                mono_clock[0] = 1816.0
                wall_clock[0] += 816.0
                self.assertLess(wall_clock[0], 1765007200.0)
                deck_supervisor.run_cycle(
                    daemons=[],
                    expected_uid=os.getuid(),
                    refusal_state={},
                    run_periodic=True,
                    enable_wifi_motion_lab=False,
                )
                self.assertEqual(len(sntp_calls), 2)
        finally:
            deck_supervisor.last_sntp = orig_last_sntp


if __name__ == "__main__":
    unittest.main()
