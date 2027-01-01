import os
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import warnings
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_maintenance  # noqa: E402
import heartbeat  # noqa: E402

NTP_EPOCH_OFFSET = 2208988800


def _build_ntp_reply(unix_seconds=None, raw_tx_seconds=None, stratum=1):
    """Build a valid 48-byte RFC 5905 NTP server reply packet."""
    if raw_tx_seconds is None:
        raw_tx_seconds = int(unix_seconds) + NTP_EPOCH_OFFSET
    packet = bytearray(48)
    packet[0] = 0x1C  # LI=0, VN=3, Mode=4 (server)
    packet[1] = stratum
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


class TestDeckMaintenanceSNTP(unittest.TestCase):
    def test_default_sntp_configuration(self):
        self.assertEqual(deck_maintenance.SNTP_DEFAULT_HOST, "129.6.1.1")
        self.assertEqual(deck_maintenance.SNTP_DEFAULT_PORT, 123)
        self.assertEqual(deck_maintenance.SNTP_DEFAULT_TIMEOUT, 2.0)

    def test_valid_48_byte_reply_steps_clock_and_closes_socket(self):
        target_ts = 1765000000
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
        logs = []

        with mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(deck_maintenance, "SNTP_HOST", "129.6.1.1"), \
             mock.patch.object(deck_maintenance, "SNTP_PORT", 123), \
             mock.patch.object(deck_maintenance, "SNTP_TIMEOUT", 2.0), \
             mock.patch.object(deck_maintenance.socket, "socket", return_value=sock) as m_sock, \
             mock.patch.object(deck_maintenance.time, "time", return_value=target_ts - 60), \
             mock.patch.object(deck_maintenance.subprocess, "call", return_value=0) as m_call, \
             mock.patch.object(deck_maintenance, "_log", side_effect=logs.append):
            os.environ.pop("DECK_SNTP_HOST", None)
            os.environ.pop("DECK_SNTP_PORT", None)
            os.environ.pop("DECK_SNTP_TIMEOUT", None)
            ok = deck_maintenance.sntp()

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

        with mock.patch.object(deck_maintenance.socket, "socket", return_value=sock), \
             mock.patch.object(deck_maintenance.time, "time", return_value=target_ts - 1.5), \
             mock.patch.object(deck_maintenance.subprocess, "call") as m_call, \
             mock.patch.object(deck_maintenance, "_log", side_effect=logs.append):
            ok = deck_maintenance.sntp()

        self.assertTrue(ok)
        m_call.assert_not_called()
        sock.__exit__.assert_called_once()
        self.assertEqual(logs, [])

    def test_truncated_packet_logs_error_and_skips_step(self):
        sock = _make_mock_socket(reply=b"\x1c" + b"\x00" * 40)  # 41 bytes (< 48)
        logs = []

        with mock.patch.object(deck_maintenance.socket, "socket", return_value=sock), \
             mock.patch.object(deck_maintenance.subprocess, "call") as m_call, \
             mock.patch.object(deck_maintenance, "_log", side_effect=logs.append):
            ok = deck_maintenance.sntp()

        self.assertFalse(ok)
        m_call.assert_not_called()
        sock.__exit__.assert_called_once()
        self.assertEqual(len(logs), 1)
        self.assertIn("truncated packet", logs[0])

    def test_zero_stratum_packet_logs_error_and_skips_step(self):
        sock = _make_mock_socket(
            reply=_build_ntp_reply(unix_seconds=1765000000, stratum=0)
        )
        logs = []

        with mock.patch.object(deck_maintenance.socket, "socket", return_value=sock), \
             mock.patch.object(deck_maintenance.subprocess, "call") as m_call, \
             mock.patch.object(deck_maintenance, "_log", side_effect=logs.append):
            ok = deck_maintenance.sntp()

        self.assertFalse(ok)
        m_call.assert_not_called()
        sock.__exit__.assert_called_once()
        self.assertEqual(len(logs), 1)
        self.assertIn("stratum", logs[0])

    def test_zero_and_non_positive_transmit_timestamp_skips_step(self):
        for raw_tx in (0, NTP_EPOCH_OFFSET, NTP_EPOCH_OFFSET - 10):
            sock = _make_mock_socket(reply=_build_ntp_reply(raw_tx_seconds=raw_tx))
            logs = []

            with mock.patch.object(deck_maintenance.socket, "socket", return_value=sock), \
                 mock.patch.object(deck_maintenance.subprocess, "call") as m_call, \
                 mock.patch.object(deck_maintenance, "_log", side_effect=logs.append):
                ok = deck_maintenance.sntp()

            self.assertFalse(ok)
            m_call.assert_not_called()
            sock.__exit__.assert_called_once()
            self.assertEqual(len(logs), 1)
            self.assertIn("invalid transmit timestamp", logs[0])

    def test_nonzero_date_exit_code_logs_failure_without_step_log(self):
        target_ts = 1765000000
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
        logs = []

        with mock.patch.object(deck_maintenance.socket, "socket", return_value=sock), \
             mock.patch.object(deck_maintenance.time, "time", return_value=target_ts - 120), \
             mock.patch.object(deck_maintenance.subprocess, "call", return_value=1), \
             mock.patch.object(deck_maintenance, "_log", side_effect=logs.append):
            ok = deck_maintenance.sntp()

        self.assertFalse(ok)
        sock.__exit__.assert_called_once()
        self.assertEqual(len(logs), 1)
        self.assertIn("NTP step failed", logs[0])
        self.assertIn("1", logs[0])
        self.assertNotIn("NTP step to", logs[0])

    def test_timeout_closes_socket_and_logs_error(self):
        sock = _make_mock_socket(recv_side_effect=socket.timeout("timed out"))
        logs = []

        with mock.patch.object(deck_maintenance.socket, "socket", return_value=sock), \
             mock.patch.object(deck_maintenance.subprocess, "call") as m_call, \
             mock.patch.object(deck_maintenance, "_log", side_effect=logs.append):
            ok = deck_maintenance.sntp()

        self.assertFalse(ok)
        m_call.assert_not_called()
        sock.__exit__.assert_called_once()
        self.assertEqual(len(logs), 1)
        self.assertIn("NTP sync error", logs[0])
        self.assertIn("timed out", logs[0])

    def test_unpack_error_logs_error_and_closes_socket(self):
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=1765000000))
        logs = []

        with mock.patch.object(deck_maintenance.socket, "socket", return_value=sock), \
             mock.patch.object(deck_maintenance.struct, "unpack", side_effect=struct.error("bad buffer")), \
             mock.patch.object(deck_maintenance.subprocess, "call") as m_call, \
             mock.patch.object(deck_maintenance, "_log", side_effect=logs.append):
            ok = deck_maintenance.sntp()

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
                 mock.patch.object(deck_maintenance.socket, "socket") as m_sock, \
                 mock.patch.object(deck_maintenance.subprocess, "call") as m_call, \
                 mock.patch.object(deck_maintenance, "_log", side_effect=logs.append):
                ok = deck_maintenance.sntp()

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
             mock.patch.object(deck_maintenance.socket, "socket", return_value=sock), \
             mock.patch.object(deck_maintenance.time, "time", return_value=target_ts), \
             mock.patch.object(deck_maintenance, "_log"):
            ok = deck_maintenance.sntp()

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
                 mock.patch.object(deck_maintenance, "SNTP_PORT", 123), \
                 mock.patch.object(deck_maintenance, "SNTP_TIMEOUT", 2.0), \
                 mock.patch.object(deck_maintenance.socket, "socket", return_value=sock2), \
                 mock.patch.object(deck_maintenance.time, "time", return_value=target_ts), \
                 mock.patch.object(deck_maintenance, "_log"):
                ok = deck_maintenance.sntp()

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
                 mock.patch.object(deck_maintenance.time, "time", return_value=target_ts - 30), \
                 mock.patch.object(deck_maintenance.subprocess, "call", return_value=0) as m_call, \
                 mock.patch.object(deck_maintenance, "_log", side_effect=logs.append):
                ok = deck_maintenance.sntp()

        thread.join(timeout=2.0)
        self.assertTrue(ok)
        m_call.assert_called_once_with(["/bin/date", "-u", "-s", "@%d" % target_ts])
        self.assertEqual(logs, ["NTP step to %d" % target_ts])
        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])


class TestDeckMaintenanceDailyExportAndCycle(unittest.TestCase):
    def setUp(self):
        self._orig_day = deck_maintenance.last_export_day
        self._orig_attempt = deck_maintenance.last_export_attempt
        self._orig_sntp = deck_maintenance.last_sntp
        deck_maintenance.last_export_day = None
        deck_maintenance.last_export_attempt = None
        deck_maintenance.last_sntp = 0.0

    def tearDown(self):
        deck_maintenance.last_export_day = self._orig_day
        deck_maintenance.last_export_attempt = self._orig_attempt
        deck_maintenance.last_sntp = self._orig_sntp

    def test_maybe_daily_export_honors_injected_now_via_localtime(self):
        # Construct local timestamps for 00:05 and 12:30 on two distinct days,
        # completely independent of the wall clock.
        day1_window = time.mktime((2026, 5, 10, 0, 5, 0, 0, 0, -1))
        day1_outside = time.mktime((2026, 5, 10, 12, 30, 0, 0, 0, -1))
        day2_window = time.mktime((2026, 5, 11, 0, 4, 0, 0, 0, -1))

        with mock.patch.object(deck_maintenance, "daily_export", return_value=True) as m_export:
            # Outside midnight window -> does not run
            self.assertFalse(deck_maintenance.maybe_daily_export(now=day1_outside))
            self.assertEqual(m_export.call_count, 0)

            # Inside 00:00-00:09 window on day 1 -> runs once
            self.assertTrue(deck_maintenance.maybe_daily_export(now=day1_window))
            self.assertEqual(m_export.call_count, 1)
            self.assertEqual(deck_maintenance.last_export_day, "20260510")

            # Same day, later inside window -> already exported for day 1
            self.assertFalse(deck_maintenance.maybe_daily_export(now=day1_window + 120))
            self.assertEqual(m_export.call_count, 1)

            # Next day inside window -> exports for day 2
            self.assertTrue(deck_maintenance.maybe_daily_export(now=day2_window))
            self.assertEqual(m_export.call_count, 2)
            self.assertEqual(deck_maintenance.last_export_day, "20260511")

    def test_maybe_daily_export_respects_retry_cooldown_on_failure(self):
        t0 = time.mktime((2026, 6, 1, 0, 2, 0, 0, 0, -1))
        with mock.patch.object(deck_maintenance, "daily_export", side_effect=[False, True]) as m_export:
            self.assertFalse(deck_maintenance.maybe_daily_export(now=t0))
            self.assertEqual(m_export.call_count, 1)
            self.assertIsNone(deck_maintenance.last_export_day)

            # Within 60s cooldown -> skipped
            self.assertFalse(deck_maintenance.maybe_daily_export(now=t0 + 30))
            self.assertEqual(m_export.call_count, 1)

            # After cooldown -> retries and succeeds
            self.assertTrue(deck_maintenance.maybe_daily_export(now=t0 + 65))
            self.assertEqual(m_export.call_count, 2)
            self.assertEqual(deck_maintenance.last_export_day, "20260601")

    def test_run_maintenance_cycle_updates_heartbeat_and_runs_periodic_jobs(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hb_dir = os.path.join(tmpdir, "hb")
            os.makedirs(hb_dir, mode=0o700)
            os.chmod(hb_dir, 0o700)
            uid = os.getuid()
            logs = []
            ts = time.mktime((2026, 6, 2, 0, 3, 0, 0, 0, -1))
            with mock.patch.object(deck_maintenance, "sntp", return_value=True) as m_sntp, \
                 mock.patch.object(deck_maintenance, "daily_export", return_value=True) as m_export:
                res = deck_maintenance.run_maintenance_cycle(
                    now=ts, log_fn=logs.append, heartbeat_dir=hb_dir, expected_uid=uid
                )

            self.assertTrue(res["sntp_ran"])
            self.assertTrue(res["exported"])
            m_sntp.assert_called_once()
            m_export.assert_called_once()

            hb_data, hb_err = heartbeat.read_heartbeat(
                "deck_maintenance.py", hb_dir=hb_dir, expected_uid=uid
            )
            self.assertIsNotNone(hb_data, hb_err)
            self.assertEqual(hb_data["pid"], os.getpid())


if __name__ == "__main__":
    unittest.main()
