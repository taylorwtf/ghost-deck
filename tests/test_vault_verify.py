#!/usr/bin/env python3
"""Regression tests for vault_verify path confinement and chunked hashing."""

import errno
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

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
        self.rfdb_path = os.path.join(self.tmpdir, "rf.db")
        self._orig_ring = deck_server.RING_DIR
        self._orig_usb_ring = deck_server.USB_RING
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_max_bytes = deck_server.VAULT_VERIFY_MAX_BYTES
        self._orig_rfdb = deck_server.RFDB

        deck_server.RING_DIR = self.ring_dir
        deck_server.USB_RING = self.usb_ring_dir
        deck_server.AUTH_TOKEN = self.token
        deck_server.RFDB = self.rfdb_path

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
        deck_server.RFDB = self._orig_rfdb
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_vault(self):
        req = urllib.request.Request(
            f"{self.base_url}/api/vault",
            headers={"Authorization": f"Bearer {self.token}"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def _post_verify(self, payload, auth=True):
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(
            f"{self.base_url}/api/verify",
            data=data,
            headers=headers,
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

    def test_usb_prefixed_name_disambiguates_same_filename_across_rings(self):
        shared_name = "0001.dlf"
        local_bytes = b"LOCAL-RING-SAME-NAME-PAYLOAD"
        usb_bytes = b"USB-RING-SAME-NAME-PAYLOAD!!"
        with open(os.path.join(self.ring_dir, shared_name), "wb") as fh:
            fh.write(local_bytes)
        with open(os.path.join(self.usb_ring_dir, shared_name), "wb") as fh:
            fh.write(usb_bytes)
        local_sha = hashlib.sha256(local_bytes).hexdigest()
        usb_sha = hashlib.sha256(usb_bytes).hexdigest()

        # Bare name verifies local RING_DIR
        code, body = self._post_verify({"name": shared_name, "sha": local_sha})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["sha"], local_sha)
        self.assertEqual(body["name"], shared_name)

        # usb__-prefixed name verifies USB_RING strictly
        code, body = self._post_verify({"name": "usb__" + shared_name, "sha": usb_sha})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["sha"], usb_sha)
        self.assertEqual(body["name"], "usb__" + shared_name)

        # usb__-prefixed name must not match local ring's hash
        code, body = self._post_verify({"name": "usb__" + shared_name, "sha": local_sha})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertEqual(body["sha"], usb_sha)

        # usb__-prefixed name absent from USB_RING must NOT fall back to RING_DIR
        code, body = self._post_verify({"name": "usb__" + self.ring_file, "sha": self.ring_sha})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertEqual(body["err"], "missing")

    def test_usb_prefixed_rejects_malformed_names_and_symlinks(self):
        for bad_name in ("usb__", "usb__.", "usb__..", "usb__../canary.txt", "usb__a/b.dlf"):
            code, body = self._post_verify({"name": bad_name, "sha": self.canary_sha})
            self.assertEqual(code, 400, f"Expected 400 for {bad_name!r}, got {code}: {body}")
            self.assertFalse(body["ok"])
            self.assertEqual(body["err"], "invalid_name")
            self.assertNotIn("sha", body)

        usb_link = "usb_escape.dlf"
        os.symlink(self.canary_path, os.path.join(self.usb_ring_dir, usb_link))
        code, body = self._post_verify({"name": "usb__" + usb_link, "sha": self.canary_sha})
        self.assertEqual(code, 400)
        self.assertFalse(body["ok"])
        self.assertEqual(body["err"], "invalid_path")
        self.assertNotIn("sha", body)

    def test_vault_reports_present_flags_for_local_usb_and_evicted_rows(self):
        conn = sqlite3.connect(self.rfdb_path)
        try:
            conn.execute(
                "CREATE TABLE ring_manifest (path TEXT, size INTEGER, sha TEXT, ts REAL)"
            )
            rows = [
                (self.ring_file, len(self.ring_bytes), self.ring_sha, 1007.0),
                (self.usb_file, len(self.usb_bytes), self.usb_sha, 1006.0),
                ("usb__" + self.usb_file, len(self.usb_bytes), self.usb_sha, 1005.0),
                ("usb__" + self.ring_file, len(self.ring_bytes), self.ring_sha, 1004.0),
                ("evicted_old.dlf", 4096, "a" * 64, 1003.0),
                (self.escape_link, len(self.canary_bytes), self.canary_sha, 1002.0),
                ("../canary.txt", len(self.canary_bytes), self.canary_sha, 1001.0),
            ]
            conn.executemany(
                "INSERT INTO ring_manifest (path, size, sha, ts) VALUES (?, ?, ?, ?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()

        expected_present = {
            self.ring_file: True,
            self.usb_file: True,
            "usb__" + self.usb_file: True,
            "usb__" + self.ring_file: False,
            "evicted_old.dlf": False,
            self.escape_link: False,
            "../canary.txt": False,
        }

        direct_rows = deck_server.vault()
        self.assertEqual(len(direct_rows), len(expected_present))
        for item in direct_rows:
            self.assertIn("name", item)
            self.assertIn("size", item)
            self.assertIn("sha", item)
            self.assertIn("ts", item)
            self.assertIsInstance(item["present"], bool)
            self.assertEqual(item["present"], expected_present[item["name"]], item)

        code, api_rows = self._get_vault()
        self.assertEqual(code, 200)
        self.assertEqual(api_rows, direct_rows)

    def test_verify_error_code_distinctions(self):
        # True hash mismatch: HTTP 200, ok=False, sha present, err absent
        code, body = self._post_verify({"name": self.ring_file, "sha": "f" * 64})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertEqual(body["sha"], self.ring_sha)
        self.assertNotIn("err", body)

        # Evicted / missing file: HTTP 200, ok=False, err='missing', no sha
        code, body = self._post_verify({"name": "evicted_missing.dlf", "sha": "0" * 64})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertEqual(body["err"], "missing")
        self.assertNotIn("sha", body)

        # Oversized file: HTTP 413, ok=False, err='too_large', no sha
        deck_server.VAULT_VERIFY_MAX_BYTES = 8
        code, body = self._post_verify({"name": self.ring_file, "sha": self.ring_sha})
        self.assertEqual(code, 413)
        self.assertFalse(body["ok"])
        self.assertEqual(body["err"], "too_large")
        self.assertNotIn("sha", body)
        deck_server.VAULT_VERIFY_MAX_BYTES = self._orig_max_bytes

        # Unreadable file / I/O error: HTTP 200, ok=False, err='io_error', no sha
        with mock.patch("deck_server.os.open", side_effect=OSError(errno.EIO, "i/o error")):
            code, body = self._post_verify({"name": self.ring_file, "sha": self.ring_sha})
        self.assertEqual(code, 200)
        self.assertFalse(body["ok"])
        self.assertEqual(body["err"], "io_error")
        self.assertNotIn("sha", body)

        # Unauthenticated request: HTTP 401
        code, body = self._post_verify({"name": self.ring_file, "sha": self.ring_sha}, auth=False)
        self.assertEqual(code, 401)
        self.assertFalse(body["ok"])
        self.assertEqual(body["err"], "unauthorized")


@unittest.skipIf(sync_playwright is None, "playwright not installed")
class TestVaultUIStates(unittest.TestCase):
    def setUp(self):
        class QuietHandler(SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=DECK_DIR, **kwargs)

            def log_message(self, fmt, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_draw_vault_and_verify_click_states(self):
        manifest_rows = [
            {"name": "ok_seg.dlf", "size": 4096, "sha": "1" * 64, "ts": 1009, "present": True},
            {"name": "evicted_pre.dlf", "size": 8192, "sha": "2" * 64, "ts": 1008, "present": False},
            {"name": "raced_rotated.dlf", "size": 4096, "sha": "3" * 64, "ts": 1007, "present": True},
            {"name": "huge_seg.dlf", "size": 300000000, "sha": "4" * 64, "ts": 1006, "present": True},
            {"name": "auth_json.dlf", "size": 4096, "sha": "5" * 64, "ts": 1005, "present": True},
            {"name": "auth_text.dlf", "size": 4096, "sha": "6" * 64, "ts": 1004, "present": True},
            {"name": "io_err.dlf", "size": 4096, "sha": "7" * 64, "ts": 1003, "present": True},
            {"name": "server_500.dlf", "size": 4096, "sha": "8" * 64, "ts": 1002, "present": True},
            {"name": "net_fail.dlf", "size": 4096, "sha": "9" * 64, "ts": 1001, "present": True},
            {"name": "tampered.dlf", "size": 4096, "sha": "a" * 64, "ts": 1000, "present": True},
        ]

        verify_responses = {
            "ok_seg.dlf": (200, "application/json", json.dumps({"ok": True, "sha": "1" * 64, "name": "ok_seg.dlf"})),
            "raced_rotated.dlf": (200, "application/json", json.dumps({"ok": False, "err": "missing", "name": "raced_rotated.dlf"})),
            "huge_seg.dlf": (413, "application/json", json.dumps({"ok": False, "err": "too_large", "name": "huge_seg.dlf"})),
            "auth_json.dlf": (401, "application/json", json.dumps({"ok": False, "err": "unauthorized"})),
            "auth_text.dlf": (401, "text/plain", "Unauthorized"),
            "io_err.dlf": (200, "application/json", json.dumps({"ok": False, "err": "io_error", "name": "io_err.dlf"})),
            "server_500.dlf": (500, "text/plain", "Internal Server Error"),
            "tampered.dlf": (200, "application/json", json.dumps({"ok": False, "sha": "b" * 64, "name": "tampered.dlf"})),
        }

        page_errors = []
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.on("pageerror", lambda err: page_errors.append(str(err)))

                def handle_api(route):
                    url = route.request.url
                    if "/api/vault" in url:
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps(manifest_rows),
                        )
                        return
                    if "/api/verify" in url:
                        payload = json.loads(route.request.post_data or "{}")
                        nm = payload.get("name")
                        if nm == "net_fail.dlf":
                            route.abort("failed")
                            return
                        status, ctype, body = verify_responses[nm]
                        route.fulfill(status=status, content_type=ctype, body=body)
                        return
                    route.fulfill(status=200, content_type="application/json", body="{}")

                page.route("**/api/**", handle_api)
                page.goto(f"http://127.0.0.1:{self.port}/index.html", wait_until="domcontentloaded")
                page.evaluate(
                    """() => {
                        var eb = document.getElementById('enterB');
                        if (eb) eb.click();
                        var ao = document.getElementById('deckAuthOverlay');
                        if (ao) ao.style.display = 'none';
                        if (typeof setView === 'function') setView('fx');
                    }"""
                )
                page.wait_for_selector("#vv_9", state="attached")

                # Pre-populated ROTATED for present === false, empty for present === true
                pre_rotated = page.eval_on_selector(
                    "#vv_1",
                    "el => ({text: el.textContent, color: getComputedStyle(el).color})",
                )
                self.assertEqual(pre_rotated["text"], "ROTATED")
                self.assertEqual(pre_rotated["color"], "rgb(139, 151, 173)")

                pre_present = page.eval_on_selector("#vv_0", "el => el.textContent")
                self.assertEqual(pre_present, "")

                expected_after_click = [
                    (0, "OK", "rgb(45, 204, 211)"),
                    (2, "ROTATED", "rgb(139, 151, 173)"),
                    (3, "TOO LARGE", "rgb(148, 160, 184)"),
                    (4, "AUTH", "rgb(148, 160, 184)"),
                    (5, "AUTH", "rgb(148, 160, 184)"),
                    (6, "ERROR", "rgb(148, 160, 184)"),
                    (7, "ERROR", "rgb(148, 160, 184)"),
                    (8, "ERROR", "rgb(148, 160, 184)"),
                    (9, "MISMATCH", "rgb(255, 77, 158)"),
                ]

                for idx, exp_text, exp_color in expected_after_click:
                    nm = manifest_rows[idx]["name"]
                    page.eval_on_selector(
                        f'#vaultRows .alr-act[data-vname="{nm}"]',
                        "el => el.click()",
                    )
                    page.wait_for_function(
                        f"() => document.getElementById('vv_{idx}').textContent === {json.dumps(exp_text)}"
                    )
                    got = page.eval_on_selector(
                        f"#vv_{idx}",
                        "el => ({text: el.textContent, color: getComputedStyle(el).color})",
                    )
                    self.assertEqual(got["text"], exp_text, f"Row {nm}: {got}")
                    self.assertEqual(got["color"], exp_color, f"Row {nm}: {got}")

                self.assertEqual(page_errors, [])
            finally:
                browser.close()


if __name__ == "__main__":
    unittest.main()
