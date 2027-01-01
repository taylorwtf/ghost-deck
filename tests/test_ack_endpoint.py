#!/usr/bin/env python3
"""Regression tests for synchronized /api/ack writes and input bounds."""

import concurrent.futures
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class TestAckEndpoint(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_ack_test_")
        self.acks_file = os.path.join(self.tmpdir, "acks.json")
        self.token = "ack-endpoint-test-token-0123456789abcdef"

        self._orig_acks_file = deck_server.ACKS_FILE
        self._orig_auth_token = deck_server.AUTH_TOKEN
        self._orig_max_entries = deck_server.ACKS_MAX_ENTRIES

        deck_server.ACKS_FILE = self.acks_file
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.ACKS_FILE = self._orig_acks_file
        deck_server.AUTH_TOKEN = self._orig_auth_token
        deck_server.ACKS_MAX_ENTRIES = self._orig_max_entries
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _post_ack_raw(self, raw_bytes, content_type="application/json"):
        req = urllib.request.Request(
            f"{self.base_url}/api/ack",
            data=raw_bytes,
            headers={
                "Content-Type": content_type,
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def _post_ack(self, payload):
        return self._post_ack_raw(json.dumps(payload).encode("utf-8"))

    def _get_acks(self):
        req = urllib.request.Request(
            f"{self.base_url}/api/acks",
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_concurrent_ack_bursts_no_errors_and_no_lost_updates(self):
        """5 rounds x 5 concurrent POST /api/ack requests must lose zero updates."""
        expected_ids = []
        for round_idx in range(5):
            batch = [f"ack-race-{round_idx}-{slot}" for slot in range(5)]
            expected_ids.extend(batch)
            with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
                futures = [
                    pool.submit(self._post_ack, {"id": aid, "state": "ACK"})
                    for aid in batch
                ]
                results = [f.result() for f in futures]
            for status, body in results:
                self.assertEqual(status, 200)
                self.assertTrue(body.get("ok"))

        status, acks = self._get_acks()
        self.assertEqual(status, 200)
        self.assertEqual(len(acks), 25)
        for aid in expected_ids:
            self.assertEqual(acks.get(aid), "ACK")

        # Ensure no leftover temporary files remain in the directory
        leftover = [f for f in os.listdir(self.tmpdir) if f.endswith(".tmp")]
        self.assertEqual(leftover, [])

    def test_oversized_body_rejected_and_not_persisted(self):
        oversized_key = "k-" + "A" * 4096
        oversized_state = "UNBOUNDED_STATE_" + "B" * 4096
        status, body = self._post_ack({"id": oversized_key, "state": oversized_state})
        self.assertIn(status, (400, 413))
        self.assertEqual(status, 413)
        self.assertFalse(body.get("ok"))
        self.assertEqual(body.get("err"), "payload_too_large")

        get_status, acks = self._get_acks()
        self.assertEqual(get_status, 200)
        self.assertNotIn(oversized_key, acks)

    def test_invalid_id_rejected(self):
        for bad_id in ("", "   ", "x" * (deck_server.ACKS_MAX_ID_LEN + 1), None, 123, ["a"], {"a": 1}):
            status, body = self._post_ack({"id": bad_id, "state": "ACK"})
            self.assertEqual(status, 400, f"Expected 400 for id={bad_id!r}")
            self.assertFalse(body.get("ok"))
            self.assertEqual(body.get("err"), "invalid_id")

        # Missing id key altogether
        status, body = self._post_ack({"state": "ACK"})
        self.assertEqual(status, 400)
        self.assertEqual(body.get("err"), "invalid_id")

        # Boundary: exact ACKS_MAX_ID_LEN succeeds
        exact_id = "k" * deck_server.ACKS_MAX_ID_LEN
        status, body = self._post_ack({"id": exact_id, "state": "DIS"})
        self.assertEqual(status, 200)
        self.assertTrue(body.get("ok"))
        self.assertEqual(body["acks"][exact_id], "DIS")

    def test_invalid_state_rejected_and_allowed_states_accepted(self):
        for bad_state in ("", "ack", "dis", "UNKNOWN", "A" * 50, None, 1, ["ACK"]):
            status, body = self._post_ack({"id": "alert-1", "state": bad_state})
            self.assertEqual(status, 400, f"Expected 400 for state={bad_state!r}")
            self.assertFalse(body.get("ok"))
            self.assertEqual(body.get("err"), "invalid_state")

        # Default state when omitted is ACK
        status, body = self._post_ack({"id": "alert-default"})
        self.assertEqual(status, 200)
        self.assertEqual(body["acks"]["alert-default"], "ACK")

        # Explicit ACK and DIS succeed
        for st in ("ACK", "DIS"):
            status, body = self._post_ack({"id": "alert-valid", "state": st})
            self.assertEqual(status, 200)
            self.assertEqual(body["acks"]["alert-valid"], st)

    def test_non_dict_and_malformed_json_rejected(self):
        for payload in (b"[]", b'"hello"', b"123", b"null", b"true"):
            status, body = self._post_ack_raw(payload)
            self.assertEqual(status, 400, f"Expected 400 for payload={payload!r}")
            self.assertFalse(body.get("ok"))
            self.assertEqual(body.get("err"), "invalid_payload")

        status, body = self._post_ack_raw(b"{not valid json")
        self.assertEqual(status, 400)
        self.assertFalse(body.get("ok"))
        self.assertEqual(body.get("err"), "invalid_json")

    def test_max_entries_cap_rejects_new_keys_but_allows_existing_updates(self):
        deck_server.ACKS_MAX_ENTRIES = 5
        for i in range(5):
            status, body = self._post_ack({"id": f"cap-{i}", "state": "ACK"})
            self.assertEqual(status, 200)
            self.assertTrue(body.get("ok"))

        # New key beyond cap is rejected with HTTP 400
        status, body = self._post_ack({"id": "cap-overflow", "state": "ACK"})
        self.assertEqual(status, 400)
        self.assertFalse(body.get("ok"))
        self.assertEqual(body.get("err"), "ack_limit_exceeded")

        # Updating an existing key while at capacity still succeeds
        status, body = self._post_ack({"id": "cap-2", "state": "DIS"})
        self.assertEqual(status, 200)
        self.assertTrue(body.get("ok"))
        self.assertEqual(body["acks"]["cap-2"], "DIS")
        self.assertEqual(len(body["acks"]), 5)
        self.assertNotIn("cap-overflow", body["acks"])

    def test_missing_parent_dir_and_corrupted_acks_file_handled_safely(self):
        nested_acks = os.path.join(self.tmpdir, "nested", "subdir", "acks.json")
        deck_server.ACKS_FILE = nested_acks

        # Missing file returns {}
        status, acks = self._get_acks()
        self.assertEqual(status, 200)
        self.assertEqual(acks, {})

        # POST creates parent dirs and writes file
        status, body = self._post_ack({"id": "nested-1", "state": "ACK"})
        self.assertEqual(status, 200)
        self.assertEqual(body["acks"], {"nested-1": "ACK"})
        self.assertTrue(os.path.isfile(nested_acks))

        # Corrupted JSON file resets safely to {} on read and recovers on write
        with open(nested_acks, "w", encoding="utf-8") as fh:
            fh.write("{corrupted json")
        status, acks = self._get_acks()
        self.assertEqual(status, 200)
        self.assertEqual(acks, {})

        status, body = self._post_ack({"id": "recovered-1", "state": "DIS"})
        self.assertEqual(status, 200)
        self.assertEqual(body["acks"], {"recovered-1": "DIS"})

        # Non-dict JSON file also resets safely to {}
        with open(nested_acks, "w", encoding="utf-8") as fh:
            fh.write('["not", "a", "dict"]')
        status, acks = self._get_acks()
        self.assertEqual(status, 200)
        self.assertEqual(acks, {})

    def test_write_failure_cleans_up_temp_file_and_hides_raw_exception(self):
        with mock.patch("deck_server.os.replace", side_effect=OSError("disk full at /secret/internal/path")):
            with self.assertLogs("deck_server", level="ERROR") as cm:
                status, body = self._post_ack({"id": "fail-1", "state": "ACK"})

        self.assertEqual(status, 500)
        self.assertFalse(body.get("ok"))
        self.assertEqual(body.get("err"), "ack_write_failed")
        self.assertNotIn("/secret/internal/path", json.dumps(body))
        self.assertTrue(any("POST /api/ack failed" in msg for msg in cm.output))

        # Temp file must be cleaned up on failure
        leftover = [f for f in os.listdir(self.tmpdir) if f.endswith(".tmp")]
        self.assertEqual(leftover, [])

    def test_acks_read_rejects_symlink_without_reading_target(self):
        target = os.path.join(self.tmpdir, "secret_acks.json")
        with open(target, "w", encoding="utf-8") as fh:
            json.dump({"secret-alert": "ACK"}, fh)
        os.symlink(target, self.acks_file)

        self.assertEqual(deck_server._acks_read_unlocked(), {})
        status, acks = self._get_acks()
        self.assertEqual(status, 200)
        self.assertEqual(acks, {})

    def test_acks_read_rejects_oversized_and_fifo_files(self):
        orig_max = deck_server.ACKS_MAX_FILE_BYTES
        try:
            deck_server.ACKS_MAX_FILE_BYTES = 128
            oversized_payload = json.dumps({"alert": "A" * 200})
            with open(self.acks_file, "w", encoding="utf-8") as fh:
                fh.write(oversized_payload)

            self.assertEqual(deck_server._acks_read_unlocked(), {})
            status, acks = self._get_acks()
            self.assertEqual(status, 200)
            self.assertEqual(acks, {})
        finally:
            deck_server.ACKS_MAX_FILE_BYTES = orig_max

        # Non-regular file (FIFO) must fail closed without blocking
        os.unlink(self.acks_file)
        os.mkfifo(self.acks_file)
        self.assertEqual(deck_server._acks_read_unlocked(), {})
        status, acks = self._get_acks()
        self.assertEqual(status, 200)
        self.assertEqual(acks, {})


if __name__ == "__main__":
    unittest.main()
