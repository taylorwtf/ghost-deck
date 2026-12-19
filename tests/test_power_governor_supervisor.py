import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_supervisor


def _make_script(path, mode=0o700, content="#!/usr/bin/env python3\n"):
    parent = os.path.dirname(path)
    if not os.path.exists(parent):
        os.makedirs(parent, mode=0o700, exist_ok=True)
        os.chmod(parent, 0o700)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(path, mode)


class TestPowerGovernorShedFlagsInSupervisor(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.uid = os.getuid()
        self.deck = os.path.join(self.tmpdir.name, "deck")
        self.log_dir = os.path.join(self.deck, "logs")
        self.state_dir = os.path.join(self.deck, "state")
        self.log_path = os.path.join(self.log_dir, "deck.log")
        self.kmsg_path = os.path.join(self.tmpdir.name, "kmsg")
        self.proc_root = os.path.join(self.tmpdir.name, "proc")
        self.no_legacy_ble = os.path.join(self.tmpdir.name, "no_legacy_ble.sh")

        os.makedirs(self.log_dir, mode=0o700)
        os.makedirs(self.state_dir, mode=0o700)
        os.makedirs(self.proc_root, mode=0o700)
        os.chmod(self.deck, 0o700)
        os.chmod(self.log_dir, 0o700)
        os.chmod(self.state_dir, 0o700)

        self.core_paths = [
            os.path.join(self.deck, rel) for rel in deck_supervisor.CORE_DAEMON_REL
        ]
        for path in self.core_paths:
            _make_script(path, 0o700)

    def _write_flag(self, name, mode=0o600):
        flag_path = os.path.join(self.state_dir, name)
        with open(flag_path, "w", encoding="utf-8") as fh:
            fh.write("1\n")
        os.chmod(flag_path, mode)
        return flag_path

    def _run_cycle(self, refusal_state=None):
        spawned = []
        am_calls = []
        next_pid = [2000]

        def fake_popen(cmd, **kwargs):
            spawned.append(cmd)
            next_pid[0] += 1
            m = mock.MagicMock()
            m.pid = next_pid[0]
            return m

        def fake_call(cmd, **kwargs):
            am_calls.append(cmd)
            return 0

        with (
            mock.patch.object(deck_supervisor.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(deck_supervisor.subprocess, "call", side_effect=fake_call),
        ):
            deck_supervisor.run_cycle(
                deck_dir=self.deck,
                log_path=self.log_path,
                kmsg_path=self.kmsg_path,
                proc_root=self.proc_root,
                expected_uid=self.uid,
                legacy_ble=self.no_legacy_ble,
                refusal_state={} if refusal_state is None else refusal_state,
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
            )
        return spawned, am_calls

    def test_shed_flags_keep_four_daemons_and_kiosk_stopped_across_cycles(self):
        self._write_flag("shed_ui", 0o600)
        self._write_flag("shed_daemons", 0o600)

        shed_paths = {
            os.path.join(self.deck, rel) for rel in deck_supervisor.SHED_DAEMON_REL
        }
        expected_kept = [
            ["/usr/bin/python3", "-u", path]
            for path in self.core_paths
            if path not in shed_paths
        ]

        refusal_state = {}
        for _ in range(3):
            spawned, am_calls = self._run_cycle(refusal_state=refusal_state)
            self.assertEqual(spawned, expected_kept)
            self.assertEqual(am_calls, [])

    def test_removing_shed_flags_restores_kiosk_and_four_daemons_on_next_cycle(self):
        ui_flag = self._write_flag("shed_ui", 0o600)
        daemons_flag = self._write_flag("shed_daemons", 0o600)

        spawned, am_calls = self._run_cycle()
        self.assertEqual(am_calls, [])
        self.assertEqual(len(spawned), len(self.core_paths) - 4)

        os.unlink(ui_flag)
        os.unlink(daemons_flag)

        spawned_after, am_calls_after = self._run_cycle()
        expected_all = [["/usr/bin/python3", "-u", path] for path in self.core_paths]
        self.assertEqual(spawned_after, expected_all)
        self.assertEqual(
            am_calls_after,
            [["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"]],
        )

    def test_untrusted_symlink_and_writable_shed_flags_fail_open_with_deduped_warning(self):
        ext = os.path.join(self.tmpdir.name, "ext_flag")
        with open(ext, "w", encoding="utf-8") as fh:
            fh.write("1\n")
        os.chmod(ext, 0o600)

        os.symlink(ext, os.path.join(self.state_dir, "shed_ui"))
        self._write_flag("shed_daemons", 0o666)

        refusal_state = {}
        expected_all = [["/usr/bin/python3", "-u", path] for path in self.core_paths]
        for _ in range(3):
            spawned, am_calls = self._run_cycle(refusal_state=refusal_state)
            self.assertEqual(spawned, expected_all)
            self.assertEqual(
                am_calls,
                [["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"]],
            )

        with open(self.log_path, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        ui_warns = [ln for ln in lines if "ignoring untrusted shed_ui flag" in ln]
        daemon_warns = [
            ln for ln in lines if "ignoring untrusted shed_daemons flag" in ln
        ]
        self.assertEqual(len(ui_warns), 1)
        self.assertEqual(len(daemon_warns), 1)

    def test_untrusted_state_dir_and_wrong_uid_fail_open(self):
        flag = self._write_flag("shed_ui", 0o600)
        os.chmod(self.state_dir, 0o777)
        ok, err = deck_supervisor.is_shed_flag_active(
            flag, expected_uid=self.uid, deck_dir=self.deck
        )
        self.assertFalse(ok)
        self.assertIn("group/world-writable", err)
        os.chmod(self.state_dir, 0o700)

        if self.uid != 0:
            ok, err = deck_supervisor.is_shed_flag_active(
                flag, expected_uid=0, deck_dir=self.deck
            )
            self.assertFalse(ok)
            self.assertIn("expected 0", err)


if __name__ == "__main__":
    unittest.main()
