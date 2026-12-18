#!/usr/bin/env python3
"""Automated ES5 syntax check and feed transport state-machine tests for deck/index.html."""

import os
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HARNESS = os.path.join(REPO_ROOT, "tests", "feed_transport_harness.js")


class TestFeedTransportStateMachine(unittest.TestCase):
    def _run_js_test(self, test_name):
        proc = subprocess.run(
            ["node", HARNESS, test_name],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(
            proc.returncode,
            0,
            msg=f"{test_name} failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )
        self.assertIn(f"PASS {test_name}", proc.stdout)

    def test_es5_compliance(self):
        self._run_js_test("testES5Compliance")

    def test_silent_outage_and_recovery(self):
        self._run_js_test("testSilentOutageAndRecovery")

    def test_poll_fallback_backoff_and_ws_recovery(self):
        self._run_js_test("testPollFallbackBackoffAndWsRecovery")

    def test_poll_error_transitions_immediately(self):
        self._run_js_test("testPollErrorTransitionsImmediately")

    def test_cache_boot_to_live_http_poll_with_alert(self):
        self._run_js_test("testCacheBootToLiveHttpPollWithAlert")

    def test_single_flight_and_no_duplicate_sockets_or_poll_loops(self):
        self._run_js_test("testSingleFlightAndNoDuplicateSocketsOrPollLoops")


if __name__ == "__main__":
    unittest.main()
