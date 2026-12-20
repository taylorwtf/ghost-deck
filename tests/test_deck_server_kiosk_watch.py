#!/usr/bin/env python3
"""Unit tests for deck_server.py kiosk_watch_loop() battery shed-state coordination."""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import deck_supervisor  # noqa: E402


class TestDeckServerKioskWatchBatteryShed(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.idx_path = os.path.join(self.tmpdir.name, "index.html")
        with open(self.idx_path, "w", encoding="utf-8") as fh:
            fh.write("<html>v1</html>")
        self.state_path = os.path.join(self.tmpdir.name, "battery_shed_state.json")
        self._orig_last_kiosk_ts = deck_server.LAST_KIOSK_TS[0]

    def tearDown(self):
        deck_server.LAST_KIOSK_TS[0] = self._orig_last_kiosk_ts

    def _write_state(self, payload):
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)

    def test_is_battery_shed_ui_active_fresh_false_stale_corrupt_missing(self):
        # Missing file fails open
        self.assertFalse(
            deck_server.is_battery_shed_ui_active(state_path=self.state_path, now=1000.0)
        )

        # Fresh shed_ui=True returns True
        self._write_state({"shed_ui": True, "shed_daemons": False, "ts": 950.0})
        self.assertTrue(
            deck_server.is_battery_shed_ui_active(state_path=self.state_path, now=1000.0)
        )

        # Exactly at max_age boundary (90s) is still fresh; >90s is stale (fail open)
        self.assertTrue(
            deck_server.is_battery_shed_ui_active(state_path=self.state_path, now=1040.0)
        )
        self.assertFalse(
            deck_server.is_battery_shed_ui_active(state_path=self.state_path, now=1040.1)
        )

        # shed_ui=False returns False
        self._write_state({"shed_ui": False, "shed_daemons": False, "ts": 1000.0})
        self.assertFalse(
            deck_server.is_battery_shed_ui_active(state_path=self.state_path, now=1000.0)
        )

        # Malformed JSON and bad types fail open
        with open(self.state_path, "w", encoding="utf-8") as fh:
            fh.write("{not-json")
        self.assertFalse(
            deck_server.is_battery_shed_ui_active(state_path=self.state_path, now=1000.0)
        )

        self._write_state({"shed_ui": True, "ts": "invalid"})
        self.assertFalse(
            deck_server.is_battery_shed_ui_active(state_path=self.state_path, now=1000.0)
        )

    def test_kiosk_watch_loop_skips_freeze_and_hot_reload_during_shed_ui(self):
        self._write_state({"shed_ui": True, "shed_daemons": False, "ts": 990.0})
        deck_server.LAST_KIOSK_TS[0] = 500.0  # >300s silent at now=1000.0

        step = [0]

        def fake_sleep(secs):
            if secs == 20:
                step[0] += 1
                # Modify index.html mtime during shed_ui to verify hot-reload is also skipped
                os.utime(self.idx_path, (2000.0 + step[0], 2000.0 + step[0]))

        with mock.patch.object(deck_server.subprocess, "run") as m_run, \
             mock.patch.object(deck_server, "evt") as m_evt:
            deck_server.kiosk_watch_loop(
                max_iterations=3,
                sleep_fn=fake_sleep,
                state_path=self.state_path,
                idx_path=self.idx_path,
                now_fn=lambda: 1000.0 + step[0] * 20.0,
            )

        self.assertEqual(m_run.call_count, 0)
        self.assertEqual(m_evt.call_count, 0)

    def test_kiosk_watch_loop_resets_last_ts_on_clear_and_resumes_normal_checks(self):
        # Iteration 1 (t=1000): shed_ui=True, LAST_KIOSK_TS is 400s old -> skipped
        # Iteration 2 (t=1020): shed_ui=False -> resets LAST_KIOSK_TS[0]=1020, NO immediate restart
        # Iteration 3 (t=1325): >300s since 1020 -> triggers 5m freeze restart
        # Iteration 4 (t=1345): index.html mtime changes -> triggers hot-reload
        self._write_state({"shed_ui": True, "shed_daemons": False, "ts": 995.0})
        deck_server.LAST_KIOSK_TS[0] = 600.0

        times = [1000.0, 1020.0, 1325.0, 1325.0, 1345.0, 1345.0]
        time_idx = [0]
        iter_num = [0]

        def fake_now():
            val = times[min(time_idx[0], len(times) - 1)]
            time_idx[0] += 1
            return val

        def fake_sleep(secs):
            if secs != 20:
                return
            iter_num[0] += 1
            if iter_num[0] == 1:
                # Clear shed_ui before iteration 2
                self._write_state({"shed_ui": False, "shed_daemons": False, "ts": 1020.0})
            elif iter_num[0] == 3:
                # Touch index.html before iteration 4
                os.utime(self.idx_path, (5000.0, 5000.0))

        runs = []
        evts = []

        def fake_run(cmd, **kwargs):
            runs.append(cmd)
            return mock.MagicMock(returncode=0)

        with mock.patch.object(deck_server.subprocess, "run", side_effect=fake_run), \
             mock.patch.object(deck_server, "evt", side_effect=lambda *a: evts.append(a)):
            deck_server.kiosk_watch_loop(
                max_iterations=4,
                sleep_fn=fake_sleep,
                state_path=self.state_path,
                idx_path=self.idx_path,
                now_fn=fake_now,
            )

        # Exactly two restarts: 5m freeze on iter 3, and hot-reload on iter 4 (none on iter 1 or 2)
        self.assertEqual(
            evts,
            [
                ("KIOSK", "auto-restart (silent 5m)"),
                ("KIOSK", "hot-reload (index changed)"),
            ],
        )
        expected_restart_seq = [
            ["/system/bin/am", "force-stop", "com.local.deckkiosk"],
            ["/system/bin/input", "keyevent", "224"],
            ["/system/bin/wm", "dismiss-keyguard"],
            ["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"],
        ]
        self.assertEqual(runs, expected_restart_seq * 2)

    def test_kiosk_watch_loop_fails_open_when_shed_state_is_stale(self):
        # shed_ui=True, but ts is 120s old (>90s) -> fails open and restarts silent kiosk
        self._write_state({"shed_ui": True, "shed_daemons": False, "ts": 880.0})
        deck_server.LAST_KIOSK_TS[0] = 600.0  # 400s silent at t=1000

        runs = []
        evts = []

        with mock.patch.object(
            deck_server.subprocess, "run", side_effect=lambda cmd, **kw: runs.append(cmd)
        ), mock.patch.object(deck_server, "evt", side_effect=lambda *a: evts.append(a)):
            deck_server.kiosk_watch_loop(
                max_iterations=1,
                sleep_fn=lambda _s: None,
                state_path=self.state_path,
                idx_path=self.idx_path,
                now_fn=lambda: 1000.0,
            )

        self.assertEqual(evts, [("KIOSK", "auto-restart (silent 5m)")])
        self.assertEqual(len(runs), 4)

    def test_supervisor_to_server_atomic_shed_state_handoff(self):
        # End-to-end handoff: supervisor writes atomic shed-state file -> server reads it
        deck_dir = os.path.join(self.tmpdir.name, "deck")
        log_dir = os.path.join(deck_dir, "logs")
        proc_root = os.path.join(self.tmpdir.name, "proc")
        os.makedirs(log_dir, mode=0o700)
        os.chmod(deck_dir, 0o700)
        os.chmod(log_dir, 0o700)
        os.makedirs(proc_root, mode=0o700)

        cap_path = os.path.join(self.tmpdir.name, "capacity")
        status_path = os.path.join(self.tmpdir.name, "status")
        shed_path = os.path.join(deck_dir, "battery_shed_state.json")

        with open(cap_path, "w", encoding="utf-8") as fh:
            fh.write("12\n")
        with open(status_path, "w", encoding="utf-8") as fh:
            fh.write("Discharging\n")

        shed_state = {}
        with mock.patch.object(deck_supervisor.subprocess, "call", return_value=0), \
             mock.patch.object(deck_supervisor.subprocess, "Popen"):
            deck_supervisor.run_cycle(
                deck_dir=deck_dir,
                daemons=[],
                log_path=os.path.join(log_dir, "deck.log"),
                kmsg_path=os.path.join(self.tmpdir.name, "kmsg"),
                proc_root=proc_root,
                expected_uid=os.getuid(),
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                refusal_state={},
                now=2000.0,
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
                battery_capacity_path=cap_path,
                battery_status_path=status_path,
                battery_shed_state_path=shed_path,
                shed_state=shed_state,
            )

        self.assertTrue(shed_state["shed_ui"])
        self.assertTrue(deck_server.is_battery_shed_ui_active(state_path=shed_path, now=2010.0))

        # Plug into charger -> supervisor clears shed state -> server sees cleared state
        with open(status_path, "w", encoding="utf-8") as fh:
            fh.write("Charging\n")
        with mock.patch.object(deck_supervisor.subprocess, "call", return_value=0), \
             mock.patch.object(deck_supervisor.subprocess, "Popen"):
            deck_supervisor.run_cycle(
                deck_dir=deck_dir,
                daemons=[],
                log_path=os.path.join(log_dir, "deck.log"),
                kmsg_path=os.path.join(self.tmpdir.name, "kmsg"),
                proc_root=proc_root,
                expected_uid=os.getuid(),
                legacy_ble=os.path.join(self.tmpdir.name, "no_legacy.sh"),
                refusal_state={},
                now=2020.0,
                run_periodic=False,
                kiosk_wait=0,
                enable_wifi_motion_lab=False,
                battery_capacity_path=cap_path,
                battery_status_path=status_path,
                battery_shed_state_path=shed_path,
                shed_state=shed_state,
            )

        self.assertFalse(shed_state["shed_ui"])
        self.assertFalse(deck_server.is_battery_shed_ui_active(state_path=shed_path, now=2025.0))


if __name__ == "__main__":
    unittest.main()
