import os
import socket
import struct
import subprocess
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
        m_call.assert_called_once_with(
            ["/bin/date", "-u", "-s", "@%d" % target_ts],
            timeout=deck_supervisor.DATE_CMD_TIMEOUT,
        )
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
        m_call.assert_called_once_with(
            ["/bin/date", "-u", "-s", "@%d" % target_ts],
            timeout=deck_supervisor.DATE_CMD_TIMEOUT,
        )
        self.assertEqual(logs, ["NTP step to %d" % target_ts])
        resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(resource_warnings, [])

    def test_date_cmd_timeout_default_env_override_and_invalid_fallback(self):
        self.assertEqual(deck_supervisor.DATE_CMD_DEFAULT_TIMEOUT, 10.0)
        self.assertEqual(deck_supervisor.DATE_CMD_TIMEOUT, 10.0)

        target_ts = 1765000000
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
        with mock.patch.dict(os.environ, {"DECK_DATE_CMD_TIMEOUT": "4.5"}), \
             mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 60), \
             mock.patch.object(deck_supervisor.subprocess, "call", return_value=0) as m_call, \
             mock.patch.object(deck_supervisor, "_log"):
            ok = deck_supervisor.sntp()

        self.assertTrue(ok)
        m_call.assert_called_once_with(
            ["/bin/date", "-u", "-s", "@%d" % target_ts],
            timeout=4.5,
        )

        for bad_timeout in ("", "abc", "0", "-3", "nan", "inf"):
            sock2 = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
            with mock.patch.dict(os.environ, {"DECK_DATE_CMD_TIMEOUT": bad_timeout}), \
                 mock.patch.object(deck_supervisor.socket, "socket", return_value=sock2), \
                 mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 60), \
                 mock.patch.object(deck_supervisor.subprocess, "call", return_value=0) as m_call2, \
                 mock.patch.object(deck_supervisor, "_log"):
                ok = deck_supervisor.sntp()

            self.assertTrue(ok)
            m_call2.assert_called_once_with(
                ["/bin/date", "-u", "-s", "@%d" % target_ts],
                timeout=deck_supervisor.DATE_CMD_TIMEOUT,
            )

    def test_date_cmd_timeout_expired_logs_and_returns_false(self):
        target_ts = 1765000000
        sock = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
        logs = []
        date_cmd = ["/bin/date", "-u", "-s", "@%d" % target_ts]

        with mock.patch.object(deck_supervisor.socket, "socket", return_value=sock), \
             mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 120), \
             mock.patch.object(
                 deck_supervisor.subprocess,
                 "call",
                 side_effect=subprocess.TimeoutExpired(date_cmd, deck_supervisor.DATE_CMD_TIMEOUT),
             ) as m_call, \
             mock.patch.object(deck_supervisor, "_log", side_effect=logs.append):
            ok = deck_supervisor.sntp()

        self.assertFalse(ok)
        m_call.assert_called_once_with(date_cmd, timeout=deck_supervisor.DATE_CMD_TIMEOUT)
        sock.__exit__.assert_called_once()
        self.assertEqual(len(logs), 1)
        self.assertIn("timed out", logs[0])
        self.assertNotIn("NTP step to", logs[0])


class TestDeckSupervisorSNTPScheduling(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.uid = os.getuid()
        self.deck = os.path.join(self.tmpdir.name, "deck")
        self.log_dir = os.path.join(self.deck, "logs")
        self.log_path = os.path.join(self.log_dir, "deck.log")
        self.kmsg_path = os.path.join(self.tmpdir.name, "kmsg")
        self.proc_root = os.path.join(self.tmpdir.name, "proc")
        self.cap_path = os.path.join(self.tmpdir.name, "battery_capacity")
        os.makedirs(self.log_dir, mode=0o700)
        os.chmod(self.deck, 0o700)
        os.chmod(self.log_dir, 0o700)
        os.makedirs(self.proc_root, mode=0o700)
        with open(self.cap_path, "w", encoding="utf-8") as fh:
            fh.write("80\n")

        # Populate fake /proc with kiosk running so run_cycle does not fork am/daemons.
        kiosk_dir = os.path.join(self.proc_root, "500")
        os.makedirs(kiosk_dir, exist_ok=True)
        with open(os.path.join(kiosk_dir, "cmdline"), "wb") as fh:
            fh.write(deck_supervisor.KIOSK_PKG.encode("utf-8") + b"\x00")

        self._orig_last_sntp = deck_supervisor.last_sntp
        self._orig_last_sntp_ok = deck_supervisor.last_sntp_ok
        self._orig_last_export_day = deck_supervisor.last_export_day
        self._orig_last_export_attempt = deck_supervisor.last_export_attempt
        deck_supervisor.last_sntp = None
        deck_supervisor.last_sntp_ok = False
        deck_supervisor.last_export_day = None
        deck_supervisor.last_export_attempt = None

    def tearDown(self):
        deck_supervisor.last_sntp = self._orig_last_sntp
        deck_supervisor.last_sntp_ok = self._orig_last_sntp_ok
        deck_supervisor.last_export_day = self._orig_last_export_day
        deck_supervisor.last_export_attempt = self._orig_last_export_attempt

    def _run_periodic_cycle(self, now=None):
        deck_supervisor.run_cycle(
            deck_dir=self.deck,
            daemons=[],
            log_path=self.log_path,
            kmsg_path=self.kmsg_path,
            proc_root=self.proc_root,
            expected_uid=self.uid,
            legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
            refusal_state={},
            now=now,
            run_periodic=True,
            kiosk_wait=0,
            enable_wifi_motion_lab=False,
            battery_capacity_path=self.cap_path,
            shed_state={},
        )

    def test_cold_boot_cycle1_failure_retries_at_60s_then_waits_1800s_on_success(self):
        with mock.patch.object(deck_supervisor, "SNTP_HOST", "129.6.1.1"), \
             mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(deck_supervisor, "sntp", side_effect=[False, True, True]) as m_sntp, \
             mock.patch.object(deck_supervisor, "maybe_daily_export") as m_export:
            os.environ.pop("DECK_SNTP_HOST", None)

            # Cycle 1 at monotonic uptime 10.0 (< 1800s): runs SNTP and fails
            self._run_periodic_cycle(now=10.0)
            self.assertEqual(m_sntp.call_count, 1)
            m_export.assert_called_with(10.0)

            # 20s and 40s later: within 60s retry cooldown -> no retry
            self._run_periodic_cycle(now=30.0)
            self._run_periodic_cycle(now=50.0)
            self.assertEqual(m_sntp.call_count, 1)

            # 60s after failure (70.0): retries and succeeds
            self._run_periodic_cycle(now=70.0)
            self.assertEqual(m_sntp.call_count, 2)

            # After success, waits 1800s before next sync (not 60s)
            self._run_periodic_cycle(now=130.0)
            self._run_periodic_cycle(now=1869.0)
            self.assertEqual(m_sntp.call_count, 2)

            # At 1870.0 (70.0 + 1800.0): runs SNTP again
            self._run_periodic_cycle(now=1870.0)
            self.assertEqual(m_sntp.call_count, 3)

    def test_empty_sntp_host_skips_short_interval_retries_in_run_cycle(self):
        for empty_val in ("", "   "):
            deck_supervisor.last_sntp = None
            deck_supervisor.last_sntp_ok = False
            with mock.patch.dict(os.environ, {"DECK_SNTP_HOST": empty_val}), \
                 mock.patch.object(deck_supervisor, "sntp") as m_sntp, \
                 mock.patch.object(deck_supervisor, "maybe_daily_export"):
                for ts in (10.0, 30.0, 70.0, 130.0, 2000.0):
                    self._run_periodic_cycle(now=ts)
            self.assertEqual(m_sntp.call_count, 0)

    def test_backward_wall_clock_step_does_not_delay_sntp_schedule(self):
        # Monotonic advances normally while wall-clock time steps backward by 10000s.
        mono_values = iter([10.0, 70.0, 1869.0, 1870.0])
        wall_values = iter([1765010000.0, 1765000000.0, 1765000000.0, 1765000000.0])

        with mock.patch.object(deck_supervisor, "SNTP_HOST", "129.6.1.1"), \
             mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(deck_supervisor.time, "monotonic", side_effect=lambda: next(mono_values)), \
             mock.patch.object(deck_supervisor.time, "time", side_effect=lambda: next(wall_values)), \
             mock.patch.object(deck_supervisor, "sntp", side_effect=[False, True, True]) as m_sntp, \
             mock.patch.object(deck_supervisor, "maybe_daily_export"):
            os.environ.pop("DECK_SNTP_HOST", None)

            # Cycle 1 at monotonic 10.0 fails; wall clock then steps backward by 10000s.
            self._run_periodic_cycle(now=None)
            self.assertEqual(m_sntp.call_count, 1)

            # At monotonic 70.0 (60s later despite -10000s wall-clock step), retry fires and succeeds.
            self._run_periodic_cycle(now=None)
            self.assertEqual(m_sntp.call_count, 2)

            # At monotonic 1869.0 (1799s after success), does not fire yet.
            self._run_periodic_cycle(now=None)
            self.assertEqual(m_sntp.call_count, 2)

            # At monotonic 1870.0 (1800s after success), fires on schedule.
            self._run_periodic_cycle(now=None)
            self.assertEqual(m_sntp.call_count, 3)

    def test_date_cmd_timeout_in_run_cycle_finishes_normally_and_retries_at_60s(self):
        target_ts = 1765000000
        sock1 = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
        sock2 = _make_mock_socket(reply=_build_ntp_reply(unix_seconds=target_ts))
        date_cmd = ["/bin/date", "-u", "-s", "@%d" % target_ts]
        logs = []

        with mock.patch.object(deck_supervisor, "SNTP_HOST", "129.6.1.1"), \
             mock.patch.dict(os.environ, {}, clear=False), \
             mock.patch.object(deck_supervisor.socket, "socket", side_effect=[sock1, sock2]), \
             mock.patch.object(deck_supervisor.time, "time", return_value=target_ts - 120), \
             mock.patch.object(
                 deck_supervisor.subprocess,
                 "call",
                 side_effect=[
                     subprocess.TimeoutExpired(date_cmd, deck_supervisor.DATE_CMD_TIMEOUT),
                     0,
                 ],
             ) as m_call, \
             mock.patch.object(deck_supervisor, "_log", side_effect=logs.append), \
             mock.patch.object(deck_supervisor, "maybe_daily_export") as m_export:
            os.environ.pop("DECK_SNTP_HOST", None)

            # Cycle 1 at 10.0: /bin/date times out, run_cycle completes and still runs export check
            self._run_periodic_cycle(now=10.0)
            self.assertEqual(m_call.call_count, 1)
            m_export.assert_called_with(10.0)
            self.assertTrue(any("timed out" in ln for ln in logs))

            # At 40.0: within 60s retry cooldown
            self._run_periodic_cycle(now=40.0)
            self.assertEqual(m_call.call_count, 1)

            # At 70.0: retries and succeeds
            self._run_periodic_cycle(now=70.0)
            self.assertEqual(m_call.call_count, 2)
            self.assertTrue(any("NTP step to %d" % target_ts in ln for ln in logs))


if __name__ == "__main__":
    unittest.main()
