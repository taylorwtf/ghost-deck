#!/usr/bin/env python3
"""Regression tests for vault_verify path confinement and chunked hashing."""

import hashlib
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

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class TestVaultVerify(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_vault_test_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        self.usb_ring_dir = os.path.join(self.tmpdir, "usb_ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        os.makedirs(self.usb_ring_dir, exist_ok=True)

        # Canary file outside both ring directories
        self.canary_path = os.path.join(self.tmpdir, "canary.txt")
        self.canary_bytes = b"TOP-SECRET-CANARY-OUTSIDE-RING\n"
        with open(self.canary_path, "wb") as fh:
            fh.write(self.canary_bytes)
        self.canary_sha = hashlib.sha256(self.canary_bytes).hexdigest()

        # Valid file inside RING_DIR
        self.ring_file = "seg_001.dlf"
        self.ring_bytes = b"RING-DLF-SEGMENT-PAYLOAD"
        with open(os.path.join(self.ring_dir, self.ring_file), "wb") as fh:
            fh.write(self.ring_bytes)
        self.ring_sha = hashlib.sha256(self.ring_bytes).hexdigest()
        self.ring_md5 = hashlib.md5(self.ring_bytes).hexdigest()

        # Valid file inside USB_RING
        self.usb_file = "usb_001.dlf"
        self.usb_bytes = b"USB-RING-SEGMENT-PAYLOAD"
        with open(os.path.join(self.usb_ring_dir, self.usb_file), "wb") as fh:
            fh.write(self.usb_bytes)
        self.usb_sha = hashlib.sha256(self.usb_bytes).hexdigest()

        # Symlink inside RING_DIR pointing to canary outside RING_DIR
        self.escape_link = "escape_link.dlf"
        os.symlink(self.canary_path, os.path.join(self.ring_dir, self.escape_link))

        # Symlink inside RING_DIR pointing to another file inside RING_DIR
        self.internal_link = "internal_link.dlf"
        os.symlink(os.path.join(self.ring_dir, self.ring_file), os.path.join(self.ring_dir, self.internal_link))

        # Subdirectory inside RING_DIR
        self.sub_dir = "subdir"
        os.makedirs(os.path.join(self.ring_dir, self.sub_dir), exist_ok=True)

        self.token = "vault-verify-test-token-0123456789abcdef"
        self._orig_ring = deck_server.RING_DIR
        self._orig_usb_ring = deck_server.USB_RING
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_max_bytes = deck_server.VAULT_VERIFY_MAX_BYTES

        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.RING_DIR = self._orig_ring
        deck_server.USB_RING = self._orig_usb_ring
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.VAULT_VERIFY_MAX_BYTES = self._orig_max_bytes
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _post_verify(self, payload):
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/verify",
            data=data,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_valid_ring_file_matches_sha256_prefix_and_md5(self):
        for expected in (self.ring_sha, self.ring_sha[:32], self.ring_md5):
            code, body = self._post_verify({"name": self.ring_file, "sha": expected})
            self.assertEqual(code, 200)
            self.assertTrue(body["ok"])
            self.assertEqual(body["sha"], self.ring_sha)
            self.assertEqual(body["name"], self.ring_file)

        code, body = self._post_verify({"name": self.ring_file, "sha": "0" * 64})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertEqual(body["sha"], self.ring_sha)

    def test_valid_usb_ring_file_succeeds(self):
        code, body = self._post_verify({"name": self.usb_file, "sha": self.usb_sha})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["sha"], self.usb_sha)

    def test_rejects_parent_traversal_and_absolute_path_canary(self):
        for bad_name in ("../canary.txt", self.canary_path):
            code, body = self._post_verify({"name": bad_name, "sha": self.canary_sha})
            self.assertEqual(code, 400, f"Expected 400 for {bad_name!r}, got {code}: {body}")
            self.assertFalse(body["ok"])
            self.assertEqual(body["err"], "invalid_name")
            self.assertNotIn("sha", body)
            self.assertNotEqual(body.get("sha"), self.canary_sha)

    def test_rejects_invalid_filenames(self):
        invalid_names = [
            "",
            ".",
            "..",
            "sub/seg.dlf",
            "sub\\seg.dlf",
            "seg\x00.dlf",
            "/etc/passwd",
            None,
            123,
        ]
        for bad_name in invalid_names:
            code, body = self._post_verify({"name": bad_name, "sha": ""})
            self.assertEqual(code, 400, f"Expected 400 for {bad_name!r}, got {code}: {body}")
            self.assertFalse(body["ok"])
            self.assertEqual(body["err"], "invalid_name")
            self.assertNotIn("sha", body)

    def test_rejects_symlinks_pointing_outside_and_inside_ring(self):
        for link_name, expect_sha in (
            (self.escape_link, self.canary_sha),
            (self.internal_link, self.ring_sha),
        ):
            code, body = self._post_verify({"name": link_name, "sha": expect_sha})
            self.assertEqual(code, 400, f"Expected 400 for symlink {link_name!r}, got {code}: {body}")
            self.assertFalse(body["ok"])
            self.assertEqual(body["err"], "invalid_path")
            self.assertNotIn("sha", body)

    def test_rejects_directory_inside_ring(self):
        code, body = self._post_verify({"name": self.sub_dir, "sha": ""})
        self.assertFalse(body["ok"])
        self.assertNotIn("sha", body)

    def test_missing_ring_directories_handled_cleanly(self):
        deck_server.RING_DIR = os.path.join(self.tmpdir, "does_not_exist_ring")
        # USB_RING still works when RING_DIR is missing
        code, body = self._post_verify({"name": self.usb_file, "sha": self.usb_sha})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["sha"], self.usb_sha)

        # Both missing returns missing cleanly without raising
        deck_server.USB_RING = os.path.join(self.tmpdir, "does_not_exist_usb")
        code, body = self._post_verify({"name": self.usb_file, "sha": self.usb_sha})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertEqual(body["err"], "missing")

    def test_multi_chunk_streaming_hash(self):
        big_name = "multichunk.dlf"
        # > 2 chunks of 65536 bytes
        big_bytes = os.urandom(deck_server.VAULT_VERIFY_CHUNK_SIZE * 2 + 1337)
        with open(os.path.join(self.ring_dir, big_name), "wb") as fh:
            fh.write(big_bytes)
        expected_sha = hashlib.sha256(big_bytes).hexdigest()

        code, body = self._post_verify({"name": big_name, "sha": expected_sha})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["sha"], expected_sha)

    def test_rejects_oversized_file(self):
        deck_server.VAULT_VERIFY_MAX_BYTES = 1024
        oversized_name = "too_big.dlf"
        with open(os.path.join(self.ring_dir, oversized_name), "wb") as fh:
            fh.write(b"A" * 2048)

        code, body = self._post_verify({"name": oversized_name, "sha": ""})
        self.assertEqual(code, 413)
        self.assertFalse(body["ok"])
        self.assertEqual(body["err"], "too_large")
        self.assertNotIn("sha", body)

    def test_usb_prefix_verifies_usb_ring_and_disambiguates_duplicates(self):
        # Same filename in both RING_DIR and USB_RING with different contents
        same_ring_bytes = b"PRIMARY-RING-SAME-PAYLOAD"
        same_usb_bytes = b"USB-RING-SAME-PAYLOAD-DIFFERENT"
        with open(os.path.join(self.ring_dir, "same.dlf"), "wb") as fh:
            fh.write(same_ring_bytes)
        with open(os.path.join(self.usb_ring_dir, "same.dlf"), "wb") as fh:
            fh.write(same_usb_bytes)
        same_ring_sha = hashlib.sha256(same_ring_bytes).hexdigest()
        same_usb_sha = hashlib.sha256(same_usb_bytes).hexdigest()

        # Bare name resolves primary RING_DIR
        code, body = self._post_verify({"name": "same.dlf", "sha": same_ring_sha})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["sha"], same_ring_sha)

        # usb__-prefixed name resolves USB_RING
        code, body = self._post_verify({"name": "usb__same.dlf", "sha": same_usb_sha[:32]})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["sha"], same_usb_sha)
        self.assertEqual(body["name"], "usb__same.dlf")

        # usb__-prefixed name must NOT fall back to RING_DIR
        code, body = self._post_verify({"name": f"usb__{self.ring_file}", "sha": self.ring_sha})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertEqual(body["err"], "missing")

    def test_usb_prefix_rejects_traversal_invalid_basenames_and_symlinks(self):
        for bad_name in ("usb__../canary.txt", "usb__", "usb__.", "usb__..", "usb__sub/a.dlf"):
            code, body = self._post_verify({"name": bad_name, "sha": self.canary_sha})
            self.assertEqual(code, 400, f"Expected 400 for {bad_name!r}, got {code}: {body}")
            self.assertFalse(body["ok"])
            self.assertEqual(body["err"], "invalid_name")
            self.assertNotIn("sha", body)

        usb_link = "usb_escape.dlf"
        os.symlink(self.canary_path, os.path.join(self.usb_ring_dir, usb_link))
        code, body = self._post_verify({"name": f"usb__{usb_link}", "sha": self.canary_sha})
        self.assertEqual(code, 400)
        self.assertFalse(body["ok"])
        self.assertEqual(body["err"], "invalid_path")
        self.assertNotIn("sha", body)

    def test_vault_ledger_hash_confined_ring_file_supports_usb_prefix(self):
        if REPO_ROOT not in sys.path:
            sys.path.insert(0, REPO_ROOT)
        from deck.lab.vault_sentinel.vault_ledger import hash_confined_ring_file

        same_ring_bytes = b"LEDGER-PRIMARY-SAME"
        same_usb_bytes = b"LEDGER-USB-SAME-PAYLOAD"
        with open(os.path.join(self.ring_dir, "same.dlf"), "wb") as fh:
            fh.write(same_ring_bytes)
        with open(os.path.join(self.usb_ring_dir, "same.dlf"), "wb") as fh:
            fh.write(same_usb_bytes)

        ring_dirs = (self.ring_dir, self.usb_ring_dir)
        res_primary = hash_confined_ring_file("same.dlf", ring_dirs=ring_dirs)
        self.assertTrue(res_primary["ok"])
        self.assertEqual(res_primary["sha256"], hashlib.sha256(same_ring_bytes).hexdigest())

        res_usb = hash_confined_ring_file("usb__same.dlf", ring_dirs=ring_dirs)
        self.assertTrue(res_usb["ok"])
        self.assertEqual(res_usb["sha256"], hashlib.sha256(same_usb_bytes).hexdigest())
        self.assertEqual(res_usb["name"], "usb__same.dlf")

        # Must not resolve RING_DIR-only file via usb__ prefix
        res_missing = hash_confined_ring_file(f"usb__{self.ring_file}", ring_dirs=ring_dirs)
        self.assertFalse(res_missing["ok"])
        self.assertEqual(res_missing["err"], "missing")

        # Invalid usb__ names rejected cleanly
        for bad in ("usb__../canary.txt", "usb__", "usb__.", "usb__.."):
            res_bad = hash_confined_ring_file(bad, ring_dirs=ring_dirs)
            self.assertFalse(res_bad["ok"])
            self.assertEqual(res_bad["err"], "invalid_name")


if __name__ == "__main__":
    unittest.main()
