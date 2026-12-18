#!/usr/bin/env python3
"""Security regression tests for Ghost Deck selfpull manifest verification and atomic writes."""

import hashlib
import hmac
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


def _sign_manifest(manifest_bytes, key_bytes):
    return hmac.new(key_bytes, manifest_bytes, hashlib.sha256).hexdigest().encode("ascii")


def _make_stub_handler(routes_ref, requests_log):
    class StubUpdateHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            requests_log.append(self.path)
            entry = routes_ref.get(self.path)
            if entry is None:
                self.send_response(404)
                self.end_headers()
                return
            status = entry.get("status", 200)
            headers = entry.get("headers", {})
            body = entry.get("body", b"")
            omit_cl = entry.get("omit_content_length", False)
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            if not omit_cl and "Content-Length" not in headers:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if body:
                self.wfile.write(body)

    return StubUpdateHandler


class TestSelfpullSecurity(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_selfpull_")
        self.target_dir = os.path.join(self.tmpdir, "deck_target")
        os.makedirs(self.target_dir, mode=0o700)

        self.orig_contents = {}
        for name in deck_server.SELFPULL_ALLOWED_FILES:
            data = f"# original-{name}\n".encode("utf-8")
            self.orig_contents[name] = data
            path = os.path.join(self.target_dir, name)
            with open(path, "wb") as fh:
                fh.write(data)
            os.chmod(path, 0o700 if name.endswith(".py") else 0o600)

        self.key_bytes = b"super-secret-selfpull-hmac-key-0123456789abcdef"
        self.key_file = os.path.join(self.tmpdir, "update.key")
        with open(self.key_file, "wb") as fh:
            fh.write(self.key_bytes + b"\n")
        os.chmod(self.key_file, 0o600)

        self.routes = {}
        self.update_requests = []
        handler_cls = _make_stub_handler(self.routes, self.update_requests)
        self.update_srv = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.update_port = self.update_srv.server_address[1]
        self.update_thread = threading.Thread(target=self.update_srv.serve_forever, daemon=True)
        self.update_thread.start()

        self._saved_env = {
            k: os.environ.get(k)
            for k in ("DECK_ENABLE_SELFPULL", "DECK_UPDATE_KEY_FILE", "DECK_DIR")
        }
        os.environ.pop("DECK_ENABLE_SELFPULL", None)
        os.environ.pop("DECK_UPDATE_KEY_FILE", None)
        os.environ["DECK_DIR"] = self.target_dir

        self._orig_auth_token = deck_server.AUTH_TOKEN
        self._orig_base_url = deck_server.SELFPULL_BASE_URL
        self._orig_max_bytes = deck_server.SELFPULL_MAX_FILE_BYTES

        self.test_token = "test-selfpull-bearer-token-0123456789abcdef"
        deck_server.AUTH_TOKEN = self.test_token
        deck_server.SELFPULL_BASE_URL = f"http://127.0.0.1:{self.update_port}"

        self.deck_srv = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.deck_port = self.deck_srv.server_address[1]
        self.deck_thread = threading.Thread(target=self.deck_srv.serve_forever, daemon=True)
        self.deck_thread.start()

    def tearDown(self):
        self.deck_srv.shutdown()
        self.deck_srv.server_close()
        self.update_srv.shutdown()
        self.update_srv.server_close()

        deck_server.AUTH_TOKEN = self._orig_auth_token
        deck_server.SELFPULL_BASE_URL = self._orig_base_url
        deck_server.SELFPULL_MAX_FILE_BYTES = self._orig_max_bytes

        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _post_selfpull(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.deck_port}/api/action",
            data=json.dumps({"action": "selfpull"}).encode("utf-8"),
            method="POST",
            headers={
                "Host": f"127.0.0.1:{self.deck_port}",
                "Origin": f"http://127.0.0.1:{self.deck_port}",
                "Authorization": f"Bearer {self.test_token}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def _assert_all_files_unchanged(self):
        for name, expected in self.orig_contents.items():
            path = os.path.join(self.target_dir, name)
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), expected, f"{name} should remain unchanged")
        leftovers = [f for f in os.listdir(self.target_dir) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [], f"unexpected temp files left behind: {leftovers}")

    def _populate_valid_update(self, payloads=None):
        if payloads is None:
            payloads = {
                name: f"# updated-{name}\n".encode("utf-8")
                for name in deck_server.SELFPULL_ALLOWED_FILES
            }
        manifest = {
            name: hashlib.sha256(data).hexdigest()
            for name, data in payloads.items()
        }
        manifest_bytes = json.dumps(manifest, sort_keys=True).encode("utf-8")
        sig_bytes = _sign_manifest(manifest_bytes, self.key_bytes)
        self.routes.clear()
        self.routes["/manifest.json"] = {"status": 200, "body": manifest_bytes}
        self.routes["/manifest.sig"] = {"status": 200, "body": sig_bytes}
        for name, data in payloads.items():
            self.routes[f"/{name}"] = {"status": 200, "body": data}
        return payloads, manifest_bytes, sig_bytes

    def test_selfpull_disabled_by_default(self):
        """Default deployment fails closed even if a stub server serves canary payloads."""
        canary = b"# inert-selfpull-canary\n"
        for name in deck_server.SELFPULL_ALLOWED_FILES:
            self.routes[f"/{name}"] = {"status": 200, "body": canary}

        status, body = self._post_selfpull()
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": False, "err": "selfpull disabled"})
        self.assertEqual(self.update_requests, [])
        self._assert_all_files_unchanged()

    def test_selfpull_disabled_when_key_env_missing_or_file_absent(self):
        self._populate_valid_update()
        os.environ["DECK_ENABLE_SELFPULL"] = "1"

        # Key env var unset
        status, body = self._post_selfpull()
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": False, "err": "selfpull disabled"})
        self._assert_all_files_unchanged()

        # Key file does not exist
        os.environ["DECK_UPDATE_KEY_FILE"] = os.path.join(self.tmpdir, "nonexistent.key")
        status, body = self._post_selfpull()
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": False, "err": "selfpull disabled"})
        self._assert_all_files_unchanged()

    def test_selfpull_rejects_insecure_key_files(self):
        self._populate_valid_update()
        os.environ["DECK_ENABLE_SELFPULL"] = "1"

        # 1. Group/world readable key file (0644)
        loose_key = os.path.join(self.tmpdir, "loose.key")
        with open(loose_key, "wb") as fh:
            fh.write(self.key_bytes)
        os.chmod(loose_key, 0o644)
        os.environ["DECK_UPDATE_KEY_FILE"] = loose_key
        _, body = self._post_selfpull()
        self.assertFalse(body["ok"])
        self.assertIn("permissions", body["err"])
        self._assert_all_files_unchanged()

        # 2. Symlink key file
        sym_key = os.path.join(self.tmpdir, "sym.key")
        os.symlink(self.key_file, sym_key)
        os.environ["DECK_UPDATE_KEY_FILE"] = sym_key
        _, body = self._post_selfpull()
        self.assertFalse(body["ok"])
        self._assert_all_files_unchanged()

        # 3. Empty key file
        empty_key = os.path.join(self.tmpdir, "empty.key")
        with open(empty_key, "wb") as fh:
            fh.write(b"   \n")
        os.chmod(empty_key, 0o600)
        os.environ["DECK_UPDATE_KEY_FILE"] = empty_key
        _, body = self._post_selfpull()
        self.assertFalse(body["ok"])
        self.assertIn("empty", body["err"])
        self._assert_all_files_unchanged()

        # 4. Wrong owner check (when running as non-root, requiring uid 0 rejects current uid)
        if os.geteuid() != 0:
            key, err = deck_server._load_selfpull_key(self.key_file, expected_uid=0)
            self.assertIsNone(key)
            self.assertIn("owner uid", err)

    def test_selfpull_rejects_unsigned_and_bad_signature(self):
        os.environ["DECK_ENABLE_SELFPULL"] = "1"
        os.environ["DECK_UPDATE_KEY_FILE"] = self.key_file

        # Missing manifest.sig
        self._populate_valid_update()
        del self.routes["/manifest.sig"]
        _, body = self._post_selfpull()
        self.assertFalse(body["ok"])
        self._assert_all_files_unchanged()

        # Wrong HMAC signature
        self._populate_valid_update()
        self.routes["/manifest.sig"] = {"status": 200, "body": b"0" * 64}
        _, body = self._post_selfpull()
        self.assertFalse(body["ok"])
        self.assertIn("signature", body["err"])
        self._assert_all_files_unchanged()

        # Tampered manifest after signing
        self._populate_valid_update()
        self.routes["/manifest.json"]["body"] += b" "
        _, body = self._post_selfpull()
        self.assertFalse(body["ok"])
        self.assertIn("signature", body["err"])
        self._assert_all_files_unchanged()

    def test_selfpull_rejects_disallowed_filename_in_manifest(self):
        os.environ["DECK_ENABLE_SELFPULL"] = "1"
        os.environ["DECK_UPDATE_KEY_FILE"] = self.key_file

        evil_payload = b"#!/bin/sh\necho pwn\n"
        manifest = {
            "lte_decode.py": hashlib.sha256(b"# ok\n").hexdigest(),
            "../evil.sh": hashlib.sha256(evil_payload).hexdigest(),
        }
        manifest_bytes = json.dumps(manifest).encode("utf-8")
        self.routes["/manifest.json"] = {"status": 200, "body": manifest_bytes}
        self.routes["/manifest.sig"] = {"status": 200, "body": _sign_manifest(manifest_bytes, self.key_bytes)}
        self.routes["/lte_decode.py"] = {"status": 200, "body": b"# ok\n"}
        self.routes["/../evil.sh"] = {"status": 200, "body": evil_payload}

        _, body = self._post_selfpull()
        self.assertFalse(body["ok"])
        self.assertIn("disallowed", body["err"])
        self._assert_all_files_unchanged()
        self.assertFalse(os.path.exists(os.path.join(self.tmpdir, "evil.sh")))

    def test_selfpull_rejects_tampered_payload_atomically(self):
        """If 1 of 7 files fails digest check, zero files on disk are modified."""
        os.environ["DECK_ENABLE_SELFPULL"] = "1"
        os.environ["DECK_UPDATE_KEY_FILE"] = self.key_file

        self._populate_valid_update()
        # Tamper with the last file in the batch (index.html)
        self.routes["/index.html"] = {"status": 200, "body": b"<html>tampered</html>"}

        _, body = self._post_selfpull()
        self.assertFalse(body["ok"])
        self.assertIn("sha256 mismatch", body["err"])
        self._assert_all_files_unchanged()

    def test_selfpull_rejects_http_redirects(self):
        os.environ["DECK_ENABLE_SELFPULL"] = "1"
        os.environ["DECK_UPDATE_KEY_FILE"] = self.key_file

        # Redirect on manifest.json
        self._populate_valid_update()
        self.routes["/manifest.json"] = {
            "status": 302,
            "headers": {"Location": f"http://127.0.0.1:{self.update_port}/other"},
            "body": b"",
        }
        self.routes["/other"] = {"status": 200, "body": b"{}"}
        _, body = self._post_selfpull()
        self.assertFalse(body["ok"])
        self.assertNotIn("/other", self.update_requests)
        self._assert_all_files_unchanged()

        # Redirect on payload file
        self.update_requests.clear()
        self._populate_valid_update()
        self.routes["/deck_server.py"] = {
            "status": 301,
            "headers": {"Location": f"http://127.0.0.1:{self.update_port}/redirected.py"},
            "body": b"",
        }
        self.routes["/redirected.py"] = {"status": 200, "body": b"# redirected\n"}
        _, body = self._post_selfpull()
        self.assertFalse(body["ok"])
        self.assertNotIn("/redirected.py", self.update_requests)
        self._assert_all_files_unchanged()

    def test_selfpull_rejects_oversized_responses(self):
        os.environ["DECK_ENABLE_SELFPULL"] = "1"
        os.environ["DECK_UPDATE_KEY_FILE"] = self.key_file
        deck_server.SELFPULL_MAX_FILE_BYTES = 1024

        # Oversized with Content-Length header
        big_data = b"A" * 2048
        payloads = {
            name: (big_data if name == "index.html" else f"# small-{name}\n".encode("utf-8"))
            for name in deck_server.SELFPULL_ALLOWED_FILES
        }
        self._populate_valid_update(payloads)
        _, body = self._post_selfpull()
        self.assertFalse(body["ok"])
        self.assertIn("exceeds limit", body["err"])
        self._assert_all_files_unchanged()

        # Oversized streaming response without Content-Length header
        self._populate_valid_update(payloads)
        self.routes["/index.html"]["omit_content_length"] = True
        _, body = self._post_selfpull()
        self.assertFalse(body["ok"])
        self.assertIn("exceeds limit", body["err"])
        self._assert_all_files_unchanged()

    def test_selfpull_succeeds_with_valid_signed_manifest_and_permissions(self):
        os.environ["DECK_ENABLE_SELFPULL"] = "1"
        os.environ["DECK_UPDATE_KEY_FILE"] = self.key_file

        payloads, _, _ = self._populate_valid_update()
        status, body = self._post_selfpull()
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"], f"expected ok=True, got {body}")
        self.assertEqual(len(body["pulled"]), len(deck_server.SELFPULL_ALLOWED_FILES))

        for name, expected in payloads.items():
            path = os.path.join(self.target_dir, name)
            with open(path, "rb") as fh:
                self.assertEqual(fh.read(), expected)
            mode = stat.S_IMODE(os.stat(path).st_mode)
            expected_mode = 0o700 if name.endswith(".py") else 0o600
            self.assertEqual(mode, expected_mode, f"{name} mode {oct(mode)} != {oct(expected_mode)}")

        leftovers = [f for f in os.listdir(self.target_dir) if f.endswith(".tmp")]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
