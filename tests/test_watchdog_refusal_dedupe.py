"""Regression tests for the watchdog refusal storm measured on 2026-12-21.

The device log had 12,662 REFUSED lines growing at roughly +3/min because the
watchdog emitted every cycle without deduplication and ble_poll.sh never ships
in the repository or deploy bundle.  These tests pin one log line per state
change, including across watchdog restarts.
"""

import os
import signal
import stat
import subprocess
import tempfile
import time
import unittest
import shutil


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WATCHDOG = os.path.join(REPO_ROOT, "deck", "deck_watchdog.sh")


class TestWatchdogRefusalDedupe(unittest.TestCase):
    def _write_executable(self, path, body):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        os.chmod(path, 0o755)

    def _start_fixture(self):
        root = tempfile.mkdtemp(prefix="ghost_watchdog_refusal_")
        deck = os.path.join(root, "deck")
        logs = os.path.join(root, "logs")
        mock_bin = os.path.join(root, "mock_bin")
        os.makedirs(deck, mode=0o700)
        os.makedirs(logs, mode=0o700)
        os.makedirs(mock_bin, mode=0o700)
        open(os.path.join(logs, "kmsg.txt"), "w", encoding="utf-8").close()
        self._write_executable(
            os.path.join(mock_bin, "pgrep"),
            '#!/bin/sh\ncase "$*" in\n  *deckkiosk*) exit 0 ;;\n  *) exit 1 ;;\nesac\n',
        )
        self._write_executable(os.path.join(mock_bin, "setsid"), "#!/bin/sh\nexit 0\n")
        env = os.environ.copy()
        env.update(
            {
                "DECK": deck,
                "LOG_DIR": logs,
                "LOG": os.path.join(logs, "deck.log"),
                "KMSG": os.path.join(logs, "kmsg.txt"),
                "INPUT_DEVICES": os.path.join(root, "no_such_file"),
                "DECK_WATCHDOG_INTERVAL": "0",
                "PATH": mock_bin + os.pathsep + env["PATH"],
            }
        )
        return root, logs, deck, env

    def _run_watchdog(self, env, duration=1.6):
        proc = subprocess.Popen(
            ["sh", WATCHDOG],
            cwd=REPO_ROOT,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            time.sleep(duration)
        finally:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=2)

    def _refusal_lines(self, logs):
        lines = []
        for name in ("deck.log", "kmsg.txt"):
            path = os.path.join(logs, name)
            if os.path.exists(path):
                with open(path, encoding="utf-8", errors="replace") as fh:
                    lines.extend(line.rstrip("\n") for line in fh if "REFUSED" in line)
        return lines

    def test_refusals_are_deduped_and_survive_restart(self):
        """One line per state change stops the measured 12,662-line storm."""
        root, logs, deck, env = self._start_fixture()
        try:
            self._run_watchdog(env, 1.8)
            lines = self._refusal_lines(logs)
            self.assertEqual(len(lines), 10, lines)
            keys = [line.split(": ", 1)[0].split("REFUSED ", 1)[1] for line in lines]
            self.assertEqual(len(set(keys)), 10, lines)

            self._run_watchdog(env, 1.6)
            self.assertEqual(len(self._refusal_lines(logs)), 10)

            state_path = os.path.join(logs, ".refusal_state")
            ble_key = os.path.join(deck, "ble_poll.sh")
            with open(state_path, "r", encoding="utf-8") as fh:
                state_lines = fh.readlines()
            with open(state_path, "w", encoding="utf-8") as fh:
                for line in state_lines:
                    if line.split("\t", 1)[0] == ble_key:
                        fh.write(ble_key + "\tSENTINEL_OLD_REASON\n")
                    else:
                        fh.write(line)
            os.chmod(state_path, stat.S_IRUSR | stat.S_IWUSR)

            self._run_watchdog(env, 1.0)
            lines = self._refusal_lines(logs)
            self.assertEqual(len(lines), 11, lines)
            ble_lines = [line for line in lines if ble_key in line]
            self.assertEqual(len(ble_lines), 2)
            self.assertNotIn("SENTINEL_OLD_REASON", ble_lines[-1])

            self._run_watchdog(env, 0.5)
            self.assertEqual(len(self._refusal_lines(logs)), 11)
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_refusal_helpers_replace_and_clear_state(self):
        """The file-backed helper contract mirrors supervisor state semantics."""
        with tempfile.TemporaryDirectory(prefix="ghost_watchdog_helpers_") as tmp:
            state = os.path.join(tmp, "state")
            script = """\
            . "$WATCHDOG" || exit 10
            record_refusal k r1 || exit 11
            record_refusal k r1 && exit 12
            record_refusal k r2 || exit 13
            [ "$(cat "$REFUSAL_STATE_FILE")" = "$(printf 'k\\tr2')" ] || exit 14
            clear_refusal k
            record_refusal k r1 || exit 15
            [ "$(cat "$REFUSAL_STATE_FILE")" = "$(printf 'k\\tr1')" ] || exit 16
            """
            env = os.environ.copy()
            env.update(
                {
                    "WATCHDOG": WATCHDOG,
                    "REFUSAL_STATE_FILE": state,
                    "DECK_WATCHDOG_LIB_ONLY": "1",
                }
            )
            result = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
