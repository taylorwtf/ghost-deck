#!/usr/bin/env python3
"""Unit tests for Ghost Deck selfpull path routing, payload validation, atomic writes, and status reporting."""

import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class _FakeResponse:
    def __init__(self, body, status=200):
        self._body = body
        self.status = status
        self.closed = False

    def read(self):
        return self._body

    def getcode(self):
        return self.status

    def close(self):
        self.closed = True


def _valid_payloads():
    return {
        "lte_decode.py": b"# lte_decode\nVALUE = 1\n",
        "deck_server.py": b"# deck_server\nVALUE = 2\n",
        "usb_pull.py": b"# usb_pull\nVALUE = 3\n",
        "rf_collector.py": b"# rf_collector\nVALUE = 4\n",
        "rf_watchdog.py": b"# rf_watchdog\nVALUE = 5\n",
        "lte_watch.py": b"# lte_watch\nVALUE = 6\n",
        "index.html": b"<!DOCTYPE html><html lang=\"en\"><body>deck</body></html>\n",
    }


class TestDeckServerSelfpull(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_selfpull_")
        self.token = "test-selfpull-token-0123456789abcdef"
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_root = deck_server.SELFPULL_ROOT
        deck_server.AUTH_TOKEN = self.token
        deck_server.SELFPULL_ROOT = self.tmpdir

    def tearDown(self):
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.SELFPULL_ROOT = self._orig_root
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _seed_existing_files(self, marker=b"ORIGINAL"):
        seeded = {}
        for name, rel_path in deck_server.SELFPULL_TARGETS.items():
            dst = os.path.join(self.tmpdir, rel_path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            content = (
                b"<!DOCTYPE html><html><body>" + marker + b"</body></html>"
                if name.endswith(".html")
                else b"# " + marker + b"\n"
            )
            with open(dst, "wb") as fh:
                fh.write(content)
            seeded[name] = (dst, content)
        return seeded

    def _list_tmp_files(self):
        leftovers = []
        for root, _, files in os.walk(self.tmpdir):
            for f in files:
                if f.endswith(".tmp"):
                    leftovers.append(os.path.join(root, f))
        return leftovers

    def test_default_targets_route_lte_watch_to_lte_subdir(self):
        self.assertEqual(
            os.path.join(self._orig_root, deck_server.SELFPULL_TARGETS["lte_watch.py"]),
            "/root/deck/lte/lte_watch.py",
        )
        for name in (
            "lte_decode.py",
            "deck_server.py",
            "usb_pull.py",
            "rf_collector.py",
            "rf_watchdog.py",
            "index.html",
        ):
            self.assertEqual(
                os.path.join(self._orig_root, deck_server.SELFPULL_TARGETS[name]),
                f"/root/deck/{name}",
            )

    def test_selfpull_full_success_routes_paths_and_creates_lte_dir(self):
        payloads = _valid_payloads()

        def fake_urlopen(url, timeout=20):
            name = url.rsplit("/", 1)[-1]
            return _FakeResponse(payloads[name], status=200)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)

        self.assertTrue(res["ok"])
        self.assertIn("msg", res)
        self.assertIn("7", res["msg"])
        self.assertNotIn("failed", res)
        self.assertEqual(len(res["pulled"]), 7)

        # lte_watch.py must be in <root>/lte/lte_watch.py, NOT <root>/lte_watch.py
        lte_dst = os.path.join(self.tmpdir, "lte", "lte_watch.py")
        self.assertTrue(os.path.isfile(lte_dst))
        self.assertFalse(os.path.exists(os.path.join(self.tmpdir, "lte_watch.py")))
        with open(lte_dst, "rb") as fh:
            self.assertEqual(fh.read(), payloads["lte_watch.py"])

        # Other 6 files must be in <root>/<name>
        for name, expected in payloads.items():
            if name == "lte_watch.py":
                continue
            dst = os.path.join(self.tmpdir, name)
            self.assertTrue(os.path.isfile(dst), f"missing {dst}")
            with open(dst, "rb") as fh:
                self.assertEqual(fh.read(), expected)

        self.assertEqual(self._list_tmp_files(), [])

    def test_selfpull_total_fetch_failure_returns_ok_false_and_preserves_files(self):
        seeded = self._seed_existing_files()

        with mock.patch("urllib.request.urlopen", side_effect=OSError("connection refused")):
            res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)

        self.assertFalse(res["ok"])
        self.assertEqual(res["failed"], list(deck_server.SELFPULL_TARGETS.keys()))
        self.assertIn("7/7 failed", res["err"])
        for name in deck_server.SELFPULL_TARGETS:
            self.assertIn(name, res["err"])
        for name, (dst, orig) in seeded.items():
            with open(dst, "rb") as fh:
                self.assertEqual(fh.read(), orig)
        self.assertEqual(self._list_tmp_files(), [])

    def test_selfpull_partial_failure_non_200_and_network_error(self):
        seeded = self._seed_existing_files()
        payloads = _valid_payloads()

        def fake_urlopen(url, timeout=20):
            name = url.rsplit("/", 1)[-1]
            if name == "lte_watch.py":
                raise OSError("timed out")
            if name == "usb_pull.py":
                return _FakeResponse(b"not found", status=404)
            return _FakeResponse(payloads[name], status=200)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)

        self.assertFalse(res["ok"])
        self.assertEqual(set(res["failed"]), {"lte_watch.py", "usb_pull.py"})
        self.assertIn("lte_watch.py", res["err"])
        self.assertIn("usb_pull.py", res["err"])

        # Failed files remain untouched
        for failed_name in ("lte_watch.py", "usb_pull.py"):
            dst, orig = seeded[failed_name]
            with open(dst, "rb") as fh:
                self.assertEqual(fh.read(), orig)

        # Successful files were updated
        for ok_name in payloads:
            if ok_name in ("lte_watch.py", "usb_pull.py"):
                continue
            dst, _ = seeded[ok_name]
            with open(dst, "rb") as fh:
                self.assertEqual(fh.read(), payloads[ok_name])

        self.assertEqual(self._list_tmp_files(), [])

    def test_selfpull_rejects_invalid_python_syntax_and_misrouted_html(self):
        seeded = self._seed_existing_files()
        payloads = _valid_payloads()
        # Simulate stale port forward on 8099 serving deck HTML into a .py fetch
        payloads["deck_server.py"] = b"<!DOCTYPE html><html><body>stale 8099</body></html>"
        # Simulate truncated/invalid Python syntax
        payloads["lte_watch.py"] = b"def broken(:\n    pass\n"
        # Simulate empty response
        payloads["rf_watchdog.py"] = b""
        # Simulate non-HTML response served into index.html
        payloads["index.html"] = b'{"error": "wrong service"}'

        def fake_urlopen(url, timeout=20):
            name = url.rsplit("/", 1)[-1]
            return _FakeResponse(payloads[name], status=200)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)

        self.assertFalse(res["ok"])
        expected_failed = {"deck_server.py", "lte_watch.py", "rf_watchdog.py", "index.html"}
        self.assertEqual(set(res["failed"]), expected_failed)
        for name in expected_failed:
            self.assertIn(name, res["err"])
            dst, orig = seeded[name]
            with open(dst, "rb") as fh:
                self.assertEqual(fh.read(), orig, f"{name} should remain unchanged")

        self.assertEqual(self._list_tmp_files(), [])

    def test_selfpull_cleans_up_temp_file_when_replace_fails(self):
        seeded = self._seed_existing_files()
        payloads = _valid_payloads()
        real_replace = os.replace

        def flaky_replace(src, dst):
            if dst.endswith("lte_watch.py"):
                raise OSError("simulated replace failure")
            return real_replace(src, dst)

        def fake_urlopen(url, timeout=20):
            name = url.rsplit("/", 1)[-1]
            return _FakeResponse(payloads[name], status=200)

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), \
             mock.patch("os.replace", side_effect=flaky_replace):
            res = deck_server.do_action({"action": "selfpull"}, auth_token=self.token)

        self.assertFalse(res["ok"])
        self.assertEqual(res["failed"], ["lte_watch.py"])
        dst, orig = seeded["lte_watch.py"]
        with open(dst, "rb") as fh:
            self.assertEqual(fh.read(), orig)
        self.assertEqual(self._list_tmp_files(), [])

    def test_index_html_has_updated_selfpull_label(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html_src = fh.read()
        self.assertIn(
            '["selfpull","SELF-PULL","pull updated deck scripts and UI from i9"]',
            html_src,
        )
        self.assertNotIn("tablet fetches latest captures from i9", html_src)


if __name__ == "__main__":
    unittest.main()
