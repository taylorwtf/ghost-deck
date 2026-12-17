#!/usr/bin/env python3
"""Regression tests for readf exact allowlist, symlink containment, and bounded read."""

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class TestReadfSecurity(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_readf_test_")
        self.allowed_dir = os.path.join(self.tmpdir, "edge-core")
        os.makedirs(self.allowed_dir, exist_ok=True)

        self.outside_dir = os.path.join(self.tmpdir, "outside")
        os.makedirs(self.outside_dir, exist_ok=True)
        self.outside_secret = os.path.join(self.outside_dir, "secret.txt")
        with open(self.outside_secret, "w", encoding="utf-8") as fh:
            fh.write("TOP_SECRET_OUTSIDE_CONTENT")

        # Canary path outside /data/adb/ whose path contains an allowlisted substring
        self.canary_dir = os.path.join(self.outside_dir, "edge-core")
        os.makedirs(self.canary_dir, exist_ok=True)
        self.canary_path = os.path.join(self.canary_dir, "lte_state.json")
        with open(self.canary_path, "w", encoding="utf-8") as fh:
            fh.write("CANARY_CONTENT_MUST_NOT_LEAK")

        self.token = "readf-test-token-0123456789abcdef0123456789"
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_readf_root = deck_server.READF_ROOT
        self._orig_readf_allowlist = deck_server.READF_ALLOWLIST

        deck_server.AUTH_TOKEN = self.token
        deck_server.READF_ROOT = self.allowed_dir
        deck_server.READF_ALLOWLIST = {
            "edge-core/lte_state.json": os.path.join(self.allowed_dir, "lte_state.json"),
            "edge-core/decoded_cells.json": os.path.join(self.allowed_dir, "decoded_cells.json"),
            "edge-core/decode_state.json": os.path.join(self.allowed_dir, "decode_state.json"),
            "edge-core/watchdog_state.json": os.path.join(self.allowed_dir, "watchdog_state.json"),
        }

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.READF_ROOT = self._orig_readf_root
        deck_server.READF_ALLOWLIST = self._orig_readf_allowlist
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _post_readf(self, file_value, include_file_key=True):
        body = {"action": "readf"}
        if include_file_key:
            body["file"] = file_value
        payload = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/action",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_default_allowlist_maps_exact_canonical_paths(self):
        expected = {
            "edge-core/lte_state.json": "/data/adb/edge-core/lte_state.json",
            "edge-core/decoded_cells.json": "/data/adb/edge-core/decoded_cells.json",
            "edge-core/decode_state.json": "/data/adb/edge-core/decode_state.json",
            "edge-core/watchdog_state.json": "/data/adb/edge-core/watchdog_state.json",
        }
        self.assertEqual(self._orig_readf_root, "/data/adb/edge-core")
        self.assertEqual(self._orig_readf_allowlist, expected)

    def test_exact_allowlisted_files_succeed(self):
        for key, filename in (
            ("edge-core/lte_state.json", "lte_state.json"),
            ("edge-core/decoded_cells.json", "decoded_cells.json"),
            ("edge-core/decode_state.json", "decode_state.json"),
            ("edge-core/watchdog_state.json", "watchdog_state.json"),
        ):
            content = json.dumps({"file": filename, "ok": True})
            with open(os.path.join(self.allowed_dir, filename), "w", encoding="utf-8") as fh:
                fh.write(content)
            data = self._post_readf(key)
            self.assertTrue(data["ok"], f"Expected ok=True for {key}, got {data}")
            self.assertEqual(data["len"], len(content.encode("utf-8")))
            self.assertEqual(data["head"], content)

    def test_bounded_read_limits_head_to_900_chars(self):
        big_content = ("A" * 900) + ("B" * 4100)
        target = os.path.join(self.allowed_dir, "lte_state.json")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(big_content)

        data = self._post_readf("edge-core/lte_state.json")
        self.assertTrue(data["ok"])
        self.assertEqual(data["len"], 5000)
        self.assertEqual(len(data["head"]), 900)
        self.assertEqual(data["head"], "A" * 900)

    def test_canary_absolute_path_rejected_via_http(self):
        data = self._post_readf(self.canary_path)
        self.assertFalse(data["ok"])
        self.assertEqual(data["err"], "not whitelisted")

    def test_leading_slash_and_substring_bypass_paths_rejected(self):
        rejected_inputs = [
            "/data/adb/edge-core/lte_state.json",
            "/etc/passwd",
            self.canary_path,
            "edge-core/lte_state.json.canary",
            "prefix/edge-core/lte_state.json",
            "edge-core/lte_state.json/",
            "edge-core/lte_state.json\x00",
            "edge-core/../edge-core/lte_state.json",
            "",
            "edge-core/guard.log",
        ]
        for bad_path in rejected_inputs:
            data = self._post_readf(bad_path)
            self.assertFalse(data["ok"], f"Expected rejection for {bad_path!r}")
            self.assertEqual(data["err"], "not whitelisted", f"Unexpected err for {bad_path!r}: {data}")

    def test_non_string_file_values_rejected(self):
        for bad_val in (None, 123, True, ["edge-core/lte_state.json"], {"file": "edge-core/lte_state.json"}):
            data = self._post_readf(bad_val)
            self.assertFalse(data["ok"], f"Expected rejection for {bad_val!r}")
            self.assertEqual(data["err"], "not whitelisted")

        # Missing 'file' key altogether
        data = self._post_readf(None, include_file_key=False)
        self.assertFalse(data["ok"])
        self.assertEqual(data["err"], "not whitelisted")

    def test_symlink_escaping_allowed_dir_rejected(self):
        link_path = os.path.join(self.allowed_dir, "lte_state.json")
        os.symlink(self.outside_secret, link_path)

        data = self._post_readf("edge-core/lte_state.json")
        self.assertFalse(data["ok"])
        self.assertEqual(data["err"], "not whitelisted")

    def test_dangling_symlink_escaping_allowed_dir_rejected(self):
        link_path = os.path.join(self.allowed_dir, "decode_state.json")
        os.symlink(os.path.join(self.outside_dir, "does_not_exist.json"), link_path)

        data = self._post_readf("edge-core/decode_state.json")
        self.assertFalse(data["ok"])
        self.assertEqual(data["err"], "not whitelisted")

    def test_symlink_within_allowed_dir_succeeds(self):
        real_file = os.path.join(self.allowed_dir, "real_state.json")
        with open(real_file, "w", encoding="utf-8") as fh:
            fh.write('{"inside": true}')
        link_path = os.path.join(self.allowed_dir, "watchdog_state.json")
        os.symlink(real_file, link_path)

        data = self._post_readf("edge-core/watchdog_state.json")
        self.assertTrue(data["ok"])
        self.assertEqual(data["head"], '{"inside": true}')

    def test_missing_and_non_regular_files_handled_cleanly(self):
        # Missing file
        data = self._post_readf("edge-core/decoded_cells.json")
        self.assertFalse(data["ok"])
        self.assertIn("err", data)

        # Directory at allowlisted path (non-regular file)
        os.makedirs(os.path.join(self.allowed_dir, "decoded_cells.json"), exist_ok=True)
        data = self._post_readf("edge-core/decoded_cells.json")
        self.assertFalse(data["ok"])
        self.assertEqual(data["err"], "not a regular file")


if __name__ == "__main__":
    unittest.main()
