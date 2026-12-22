import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import census  # noqa: E402
import deck_supervisor  # noqa: E402


def _make_fake_proc(root, procs, fds=None):
    """Populate a fake /proc directory mapping pid -> argv list and optional fds."""
    fds = fds or {}
    for pid, argv in procs.items():
        pdir = os.path.join(root, str(pid))
        os.makedirs(pdir, exist_ok=True)
        with open(os.path.join(pdir, "cmdline"), "wb") as fh:
            if argv is not None:
                fh.write(b"\x00".join(a.encode("utf-8") for a in argv) + b"\x00")
        if str(pid) in fds or pid in fds:
            fd_dir = os.path.join(pdir, "fd")
            os.makedirs(fd_dir, exist_ok=True)
            pid_fds = fds.get(pid, fds.get(str(pid), {}))
            for fd_num, target in pid_fds.items():
                os.symlink(target, os.path.join(fd_dir, str(fd_num)))


class TestCensusDaemonParity(unittest.TestCase):
    def test_tracked_daemons_match_supervisor_plus_supervisor_rndis_and_qcsuper(self):
        expected_python_rel = (
            ("deck_supervisor.py", "rndis_keep.py") + tuple(deck_supervisor.CORE_DAEMON_REL)
        )
        expected_names = [
            os.path.splitext(os.path.basename(rel))[0] for rel in expected_python_rel
        ] + ["qcsuper"]

        self.assertEqual(list(census.TRACKED_DAEMONS), expected_names)
        self.assertNotIn("deck_watchdog", census.TRACKED_DAEMONS)
        for required in (
            "deck_supervisor",
            "rndis_keep",
            "modem_log",
            "gnss_log",
            "talk_ptt",
            "qcsuper",
        ):
            self.assertIn(required, census.TRACKED_DAEMONS)

    def test_importing_census_produces_no_stdout(self):
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.path.insert(0, %r); import census" % DECK_DIR,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "")


class TestCensusArgvMatching(unittest.TestCase):
    def test_matches_real_python_daemons_and_flags(self):
        cases = [
            (["/usr/bin/python3", "-u", "/root/deck/deck_supervisor.py"], ["deck_supervisor"]),
            (["/usr/bin/python3", "-u", "/root/deck/rndis_keep.py"], ["rndis_keep"]),
            (["/usr/bin/python3", "-u", "/root/deck/deck_server.py"], ["deck_server"]),
            (["python3.12", "-B", "-u", "/root/deck/lte/lte_watch.py"], ["lte_watch"]),
            (["python3", "lte/lte_watch.py"], ["lte_watch"]),
            (["python", "-W", "ignore", "/root/deck/lte_decode.py"], ["lte_decode"]),
            (["/usr/bin/python3", "-X", "utf8", "modem_log.py"], ["modem_log"]),
            (["/usr/bin/python3", "--", "/root/deck/gnss_log.py"], ["gnss_log"]),
            (["/usr/bin/python3", "-u", "/root/deck/talk_ptt.py"], ["talk_ptt"]),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                self.assertEqual(census.match_daemon_argv(argv), expected)

    def test_matches_qcsuper_invocations(self):
        cases = [
            ["/usr/local/bin/qcsuper", "--tcp", "127.0.0.1:9999"],
            ["qcsuper", "--adb"],
            ["/usr/bin/python3", "qcsuper.py", "--tcp", "unix:/run/diag.sock"],
            ["/usr/bin/python3", "-u", "/root/deck/lte/qcsuper/qcsuper.py", "--tcp", "127.0.0.1:9999"],
            ["/usr/bin/python3", "-m", "qcsuper", "--tcp", "127.0.0.1:9999"],
            ["/usr/bin/python3", "-m", "qcsuper.main", "--tcp", "127.0.0.1:9999"],
            ["/usr/bin/python3", "-mqcsuper", "--tcp", "127.0.0.1:9999"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                self.assertEqual(census.match_daemon_argv(argv), ["qcsuper"])

    def test_rejects_shell_grep_and_inline_false_positives(self):
        false_positives = [
            ["sh", "-c", "grep lte_decode /root/deck/logs/deck.log"],
            ["/bin/sh", "-c", "tail -f /root/deck/logs/deck.log | grep deck_server"],
            ["grep", "lte_decode", "/root/deck/logs/deck.log"],
            ["grep", "qcsuper", "/var/log/syslog"],
            ["/usr/bin/python3", "-c", "print('lte_decode.py')"],
            ["/usr/bin/python3", "-cimport lte_decode"],
            ["/usr/bin/python3", "/root/deck/other_tool.py", "--target", "lte_decode.py"],
            ["/usr/bin/python3", "/root/deck/other_tool.py", "qcsuper.py"],
            ["/usr/bin/python3", "-m", "qcsuper_helper"],
            ["/usr/bin/python3", "/root/deck/not_lte_decode.py"],
        ]
        for argv in false_positives:
            with self.subTest(argv=argv):
                self.assertEqual(census.match_daemon_argv(argv), [])

    def test_scan_proc_ignores_self_pid_and_handles_diag_and_missing_entries(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            _make_fake_proc(
                tmpdir,
                procs={
                    "100": ["/usr/bin/python3", "-u", "/root/deck/deck_supervisor.py"],
                    "101": ["/usr/bin/python3", "-u", "/root/deck/lte_decode.py"],
                    "102": ["sh", "-c", "grep lte_decode /root/deck/logs/deck.log"],
                    "103": ["/usr/bin/python3", "qcsuper.py", "--tcp", "unix:/run/diag.sock"],
                    "200": ["/usr/bin/python3", "-u", "/root/deck/census.py"],
                    "201": ["/usr/bin/python3", "-u", "/root/deck/rf_collector.py"],
                    "202": [],
                },
                fds={
                    "103": {"3": "/dev/diag", "4": "/dev/null"},
                    "200": {"3": "/dev/diag"},
                },
            )
            # Add a non-numeric entry and a PID directory with no cmdline
            os.makedirs(os.path.join(tmpdir, "self"), exist_ok=True)
            os.makedirs(os.path.join(tmpdir, "999"), exist_ok=True)

            procs, diag = census.scan_proc(proc_root=tmpdir, self_pid=200)

            self.assertEqual(procs["deck_supervisor"], ["100"])
            self.assertEqual(procs["lte_decode"], ["101"])
            self.assertEqual(procs["qcsuper"], ["103"])
            self.assertEqual(procs["rf_collector"], ["201"])
            self.assertEqual(procs["rndis_keep"], [])
            self.assertEqual(len(diag), 1)
            self.assertEqual(diag[0]["pid"], "103")
            self.assertEqual(diag[0]["target"], "/dev/diag")


class TestCensusRndis0(unittest.TestCase):
    def test_rndis0_up_with_expected_ip(self):
        def fake_runner(cmd, **kwargs):
            self.assertEqual(kwargs.get("timeout"), 5)
            if cmd == ["ip", "link", "show", "rndis0"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout="7: rndis0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 state UP qlen 1000\n",
                    stderr="",
                )
            if cmd == ["ip", "-4", "addr", "show", "dev", "rndis0"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=(
                        "7: rndis0: <BROADCAST,MULTICAST,UP,LOWER_UP> state UP\n"
                        "    inet 10.77.77.2/24 scope global rndis0\n"
                    ),
                    stderr="",
                )
            raise AssertionError("unexpected cmd: %r" % (cmd,))

        res = census.check_rndis0(runner=fake_runner, timeout=5)
        self.assertTrue(res["present"])
        self.assertEqual(res["state"], "UP")
        self.assertEqual(res["ips"], ["10.77.77.2"])
        self.assertTrue(res["has_expected_ip"])
        self.assertIsNone(res["error"])

    def test_rndis0_up_missing_expected_ip(self):
        def fake_runner(cmd, **kwargs):
            if cmd == ["ip", "link", "show", "rndis0"]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout="7: rndis0: <BROADCAST,MULTICAST,UP,LOWER_UP> state UP\n",
                    stderr="",
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="7: rndis0: <BROADCAST,MULTICAST,UP,LOWER_UP> state UP\n    inet 192.168.42.10/24\n",
                stderr="",
            )

        res = census.check_rndis0(runner=fake_runner)
        self.assertTrue(res["present"])
        self.assertEqual(res["state"], "UP")
        self.assertEqual(res["ips"], ["192.168.42.10"])
        self.assertFalse(res["has_expected_ip"])
        self.assertIsNone(res["error"])

    def test_rndis0_absent(self):
        calls = []

        def fake_runner(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr='Device "rndis0" does not exist.\n'
            )

        res = census.check_rndis0(runner=fake_runner)
        self.assertFalse(res["present"])
        self.assertEqual(res["state"], "ABSENT")
        self.assertFalse(res["has_expected_ip"])
        self.assertIn("does not exist", res["error"])
        self.assertEqual(len(calls), 1)

    def test_rndis0_timeout_on_link_check(self):
        def fake_runner(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)

        res = census.check_rndis0(runner=fake_runner, timeout=5)
        self.assertFalse(res["present"])
        self.assertEqual(res["state"], "TIMEOUT")
        self.assertFalse(res["has_expected_ip"])
        self.assertIn("timed out", res["error"])

    def test_rndis0_timeout_on_addr_check(self):
        def fake_runner(cmd, **kwargs):
            if cmd == ["ip", "link", "show", "rndis0"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="7: rndis0: state UP\n", stderr=""
                )
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)

        res = census.check_rndis0(runner=fake_runner, timeout=5)
        self.assertTrue(res["present"])
        self.assertEqual(res["state"], "UP")
        self.assertFalse(res["has_expected_ip"])
        self.assertIn("timed out", res["error"])

    def test_rndis0_missing_ip_binary(self):
        def fake_runner(cmd, **kwargs):
            raise FileNotFoundError("No such file or directory: 'ip'")

        res = census.check_rndis0(runner=fake_runner)
        self.assertFalse(res["present"])
        self.assertEqual(res["state"], "ERROR")
        self.assertIn("ip binary not found", res["error"])


class TestCensusUsbPullState(unittest.TestCase):
    def test_valid_usb_pull_state(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = os.path.join(tmpdir, "usb_pull_state.json")
            payload = {
                "ts": "2026-12-21T08:00:00-0800",
                "status": "ok",
                "pulled": 4,
                "files": 17,
                "evicted": [],
            }
            with open(state_file, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.utime(state_file, (1700000000, 1700000000))

            res = census.read_usb_pull_state(state_path=state_file, now=1700000042)
            self.assertTrue(res["present"])
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["ts"], "2026-12-21T08:00:00-0800")
            self.assertEqual(res["pulled"], 4)
            self.assertEqual(res["files"], 17)
            self.assertEqual(res["errors"], 0)
            self.assertIsNone(res["last_error"])
            self.assertEqual(res["backed_off"], 0)
            self.assertEqual(res["age_s"], 42)
            self.assertIsNone(res["error"])

    def test_usb_pull_state_extracts_errors_last_error_and_backed_off(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = os.path.join(tmpdir, "usb_pull_state.json")
            payload = {
                "ts": "2026-12-21T08:05:00-0800",
                "status": "degraded",
                "pulled": 1,
                "files": 3,
                "errors": 2,
                "last_error": "bad.pcap: Invalid capture header",
                "backed_off": 2,
            }
            with open(state_file, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.utime(state_file, (1700000000, 1700000000))

            res = census.read_usb_pull_state(state_path=state_file, now=1700000010)
            self.assertTrue(res["present"])
            self.assertEqual(res["status"], "degraded")
            self.assertEqual(res["errors"], 2)
            self.assertEqual(res["last_error"], "bad.pcap: Invalid capture header")
            self.assertEqual(res["backed_off"], 2)
            self.assertEqual(res["age_s"], 10)
            self.assertIsNone(res["error"])

    def test_env_var_default_usb_pull_state_path(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = os.path.join(tmpdir, "env_state.json")
            with open(state_file, "w", encoding="utf-8") as fh:
                json.dump({"status": "channel_down", "ts": "2026-12-21T08:01:00Z", "pulled": 0, "files": 2}, fh)
            os.utime(state_file, (1700000090, 1700000090))

            with mock.patch.dict(os.environ, {"USB_PULL_STATE_FILE": state_file}):
                res = census.read_usb_pull_state(now=1700000100)
            self.assertEqual(res["path"], state_file)
            self.assertEqual(res["status"], "channel_down")
            self.assertEqual(res["age_s"], 10)

    def test_missing_usb_pull_state(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = os.path.join(tmpdir, "does_not_exist.json")
            res = census.read_usb_pull_state(state_path=missing, now=1700000000)
            self.assertFalse(res["present"])
            self.assertEqual(res["status"], "MISSING")
            self.assertIsNone(res["age_s"])
            self.assertIsNone(res["error"])

    def test_corrupt_usb_pull_state_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bad = os.path.join(tmpdir, "usb_pull_state.json")
            with open(bad, "w", encoding="utf-8") as fh:
                fh.write("{not valid json")
            os.utime(bad, (1700000000, 1700000000))

            res = census.read_usb_pull_state(state_path=bad, now=1700000015)
            self.assertTrue(res["present"])
            self.assertEqual(res["status"], "CORRUPT")
            self.assertEqual(res["age_s"], 15)
            self.assertIsNotNone(res["error"])

    def test_non_object_usb_pull_state_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            bad = os.path.join(tmpdir, "usb_pull_state.json")
            with open(bad, "w", encoding="utf-8") as fh:
                fh.write("[1, 2, 3]")
            res = census.read_usb_pull_state(state_path=bad, now=1700000000)
            self.assertTrue(res["present"])
            self.assertEqual(res["status"], "CORRUPT")
            self.assertIn("JSON object", res["error"])


class TestCensusCliOutput(unittest.TestCase):
    def _build_fixture(self, tmpdir):
        proc_dir = os.path.join(tmpdir, "proc")
        os.makedirs(proc_dir)
        _make_fake_proc(
            proc_dir,
            procs={
                "10": ["/usr/bin/python3", "-u", "/root/deck/deck_supervisor.py"],
                "11": ["/usr/bin/python3", "-u", "/root/deck/rndis_keep.py"],
                "12": ["/usr/bin/python3", "-u", "/root/deck/modem_log.py"],
                "13": ["sh", "-c", "grep lte_decode /root/deck/logs/deck.log"],
            },
            fds={"12": {"5": "/dev/diag"}},
        )

        rfdb = os.path.join(tmpdir, "rf.db")
        with open(rfdb, "wb") as fh:
            fh.write(b"sqlite")
        os.utime(rfdb, (1700000080, 1700000080))

        usb_ring = os.path.join(tmpdir, "usb_ring")
        os.makedirs(usb_ring)
        cap = os.path.join(usb_ring, "capture_01.pcap")
        with open(cap, "wb") as fh:
            fh.write(b"pcap")
        os.utime(cap, (1700000095, 1700000095))

        ups = os.path.join(tmpdir, "usb_pull_state.json")
        with open(ups, "w", encoding="utf-8") as fh:
            json.dump(
                {"status": "ok", "ts": "2026-12-21T08:00:00Z", "pulled": 2, "files": 1},
                fh,
            )
        os.utime(ups, (1700000090, 1700000090))

        def fake_runner(cmd, **kwargs):
            if cmd == ["ip", "link", "show", "rndis0"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="7: rndis0: state UP\n", stderr=""
                )
            return subprocess.CompletedProcess(
                cmd, 0, stdout="    inet 10.77.77.2/24 scope global rndis0\n", stderr=""
            )

        return {
            "proc_root": proc_dir,
            "rfdb_path": rfdb,
            "usb_ring_dir": usb_ring,
            "usb_pull_state_path": ups,
            "now": 1700000100,
            "self_pid": 99999,
            "runner": fake_runner,
        }

    def test_text_output_contains_all_sections(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            kwargs = self._build_fixture(tmpdir)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = census.main([], **kwargs)
            self.assertEqual(rc, 0)
            out = buf.getvalue()

            self.assertIn("NOW 1700000100", out)
            self.assertIn("CENSUS:", out)
            self.assertIn("deck_supervisor  ['10']", out)
            self.assertIn("rndis_keep       ['11']", out)
            self.assertIn("modem_log        ['12']", out)
            self.assertIn("lte_decode       MISSING", out)
            self.assertNotIn("deck_watchdog", out)
            self.assertIn("DIAG HOLDERS:", out)
            self.assertIn("/dev/diag", out)
            self.assertIn("RFDB age_s 20", out)
            self.assertIn("USB_RING newest capture_01.pcap age_s 5", out)
            self.assertIn("RNDIS0 state=UP ip_10_77_77_2=yes ips=10.77.77.2", out)
            self.assertIn(
                "USB_PULL_STATE status=ok ts=2026-12-21T08:00:00Z pulled=2 files=1 age_s=10",
                out,
            )

    def test_json_output_is_structured_and_complete(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            kwargs = self._build_fixture(tmpdir)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = census.main(["--json"], **kwargs)
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())

            self.assertEqual(data["now"], 1700000100)
            self.assertEqual(data["census"]["deck_supervisor"], ["10"])
            self.assertEqual(data["census"]["rndis_keep"], ["11"])
            self.assertEqual(data["census"]["modem_log"], ["12"])
            self.assertEqual(data["census"]["lte_decode"], [])
            self.assertNotIn("deck_watchdog", data["census"])
            self.assertEqual(data["diag_holders"][0]["pid"], "12")
            self.assertEqual(data["rfdb"]["age_s"], 20)
            self.assertEqual(data["usb_ring"]["newest"], "capture_01.pcap")
            self.assertEqual(data["usb_ring"]["age_s"], 5)
            self.assertTrue(data["rndis0"]["has_expected_ip"])
            self.assertEqual(data["rndis0"]["state"], "UP")
            self.assertEqual(data["usb_pull_state"]["status"], "ok")
            self.assertEqual(data["usb_pull_state"]["pulled"], 2)
            self.assertEqual(data["usb_pull_state"]["files"], 1)
            self.assertEqual(data["usb_pull_state"]["errors"], 0)
            self.assertIsNone(data["usb_pull_state"]["last_error"])
            self.assertEqual(data["usb_pull_state"]["backed_off"], 0)
            self.assertEqual(data["usb_pull_state"]["age_s"], 10)

    def test_text_and_json_output_include_usb_pull_errors_for_failing_states(self):
        cases = [
            (
                "degraded",
                {
                    "status": "degraded",
                    "ts": "2026-12-21T08:00:00Z",
                    "pulled": 1,
                    "files": 1,
                    "errors": 1,
                    "last_error": "corrupt.pcap:\nInvalid\tcapture   header",
                    "backed_off": 1,
                },
                "USB_PULL_STATE status=degraded ts=2026-12-21T08:00:00Z pulled=1 files=1 age_s=10 backed_off=1 errors=1 last_error=corrupt.pcap: Invalid capture header",
            ),
            (
                "auth_failed",
                {
                    "status": "auth_failed",
                    "ts": "2026-12-21T08:00:00Z",
                    "pulled": 0,
                    "files": 1,
                    "errors": 1,
                    "last_error": "listing: HTTP 401 Unauthorized",
                },
                "USB_PULL_STATE status=auth_failed ts=2026-12-21T08:00:00Z pulled=0 files=1 age_s=10 errors=1 last_error=listing: HTTP 401 Unauthorized",
            ),
            (
                "channel_down",
                {
                    "status": "channel_down",
                    "ts": "2026-12-21T08:00:00Z",
                    "pulled": 0,
                    "files": 1,
                    "errors": 1,
                    "last_error": "listing: Connection refused",
                },
                "USB_PULL_STATE status=channel_down ts=2026-12-21T08:00:00Z pulled=0 files=1 age_s=10 errors=1 last_error=listing: Connection refused",
            ),
        ]
        for label, state_payload, expected_line in cases:
            with self.subTest(status=label), tempfile.TemporaryDirectory() as tmpdir:
                kwargs = self._build_fixture(tmpdir)
                with open(kwargs["usb_pull_state_path"], "w", encoding="utf-8") as fh:
                    json.dump(state_payload, fh)
                os.utime(kwargs["usb_pull_state_path"], (1700000090, 1700000090))

                text_buf = io.StringIO()
                with contextlib.redirect_stdout(text_buf):
                    rc = census.main([], **kwargs)
                self.assertEqual(rc, 0)
                ups_lines = [
                    ln
                    for ln in text_buf.getvalue().splitlines()
                    if ln.startswith("USB_PULL_STATE ")
                ]
                self.assertEqual(ups_lines, [expected_line])

                json_buf = io.StringIO()
                with contextlib.redirect_stdout(json_buf):
                    rc_json = census.main(["--json"], **kwargs)
                self.assertEqual(rc_json, 0)
                data = json.loads(json_buf.getvalue())
                self.assertEqual(data["usb_pull_state"]["status"], label)
                self.assertEqual(
                    data["usb_pull_state"]["errors"], state_payload["errors"]
                )
                self.assertEqual(
                    data["usb_pull_state"]["last_error"], state_payload["last_error"]
                )
                self.assertEqual(
                    data["usb_pull_state"]["backed_off"],
                    state_payload.get("backed_off", 0),
                )


if __name__ == "__main__":
    unittest.main()
