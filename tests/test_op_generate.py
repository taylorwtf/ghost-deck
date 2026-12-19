"""Regression tests for hardened xAI key persistence and safe image URL fetch in H._op_generate."""

import base64
import glob
import io
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from email.message import Message
from http.server import ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server

SAMPLE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
SAMPLE_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 32
SAMPLE_WEBP = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 24
SAMPLE_GIF = b"GIF89a" + b"\x00" * 24


class _DummyHTTPResponse:
    def __init__(self, payload, status=200, headers=None, url="https://cdn.example.com/img.png"):
        self._buf = io.BytesIO(payload)
        self.status = status
        self.code = status
        self.msg = "OK" if status == 200 else "Found"
        self.url = url
        self.headers = Message()
        for k, v in (headers or {}).items():
            self.headers[k] = v

    def read(self, amt=-1):
        if amt is None or amt < 0:
            return self._buf.read()
        return self._buf.read(amt)

    def info(self):
        return self.headers

    def geturl(self):
        return self.url

    def getcode(self):
        return self.status

    def close(self):
        self._buf.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class _FakeHTTPSHandler(urllib.request.HTTPSHandler):
    """Test HTTPSHandler that returns canned responses without network I/O."""

    def __init__(self, routes):
        super().__init__()
        self._routes = routes
        self.requested_urls = []

    def https_open(self, req):
        url = req.full_url
        self.requested_urls.append(url)
        handler = self._routes[url]
        return handler(req)


class TestOpGenerateHardening(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_opgen_test_")
        self.assets_dir = os.path.join(self.tmpdir, "assets")
        os.makedirs(self.assets_dir, exist_ok=True)

        self.token_file = os.path.join(self.tmpdir, "deck_token")
        self.token = "opgen-test-token-0123456789abcdef"
        with open(self.token_file, "w", encoding="utf-8") as fh:
            fh.write(self.token + "\n")
        os.chmod(self.token_file, 0o600)

        self._orig_deck_dir = deck_server.DECK_DIR
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_token_file = deck_server.DECK_TOKEN_FILE
        self._orig_xai_env = os.environ.pop("XAI_API_KEY", None)

        deck_server.DECK_DIR = self.tmpdir
        deck_server.DECK_TOKEN_FILE = self.token_file
        deck_server.AUTH_TOKEN = self.token

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deck_server.DECK_DIR = self._orig_deck_dir
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECK_TOKEN_FILE = self._orig_token_file
        if self._orig_xai_env is not None:
            os.environ["XAI_API_KEY"] = self._orig_xai_env
        else:
            os.environ.pop("XAI_API_KEY", None)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _post_generate(self, payload):
        req = urllib.request.Request(
            self.base_url + "/api/operator/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.token}",
                "Origin": self.base_url,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_verification_check_xai_key_mode_and_file_url_rejection(self):
        """Verify xai.key never has group/world bits and file:// URLs cannot leak canary bytes."""
        canary_path = os.path.join(self.tmpdir, "secret_canary.txt")
        canary_bytes = b"TOP-SECRET-CANARY-BYTES-918"
        with open(canary_path, "wb") as fh:
            fh.write(canary_bytes)

        key_file = os.path.join(self.tmpdir, "xai.key")
        observed_modes = []
        real_open = os.open
        real_replace = os.replace
        real_urlopen = urllib.request.urlopen

        def spy_open(path, flags, mode=0o777, *args, **kwargs):
            fd = real_open(path, flags, mode, *args, **kwargs)
            if os.path.dirname(os.path.abspath(path)) == os.path.abspath(self.tmpdir) and "xai.key" in os.path.basename(path):
                observed_modes.append(stat.S_IMODE(os.fstat(fd).st_mode))
            return fd

        def spy_replace(src, dst, *args, **kwargs):
            if os.path.abspath(dst) == os.path.abspath(key_file):
                observed_modes.append(stat.S_IMODE(os.stat(src).st_mode))
            return real_replace(src, dst, *args, **kwargs)

        def stub_urlopen(req, *args, **kwargs):
            url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
            if url == "https://api.x.ai/v1/images/generations":
                body = json.dumps({"data": [{"url": f"file://{canary_path}"}]}).encode("utf-8")
                return _DummyHTTPResponse(body, url=url)
            return real_urlopen(req, *args, **kwargs)

        old_umask = os.umask(0o022)
        try:
            with (
                mock.patch("os.open", side_effect=spy_open),
                mock.patch("os.replace", side_effect=spy_replace),
                mock.patch("urllib.request.urlopen", side_effect=stub_urlopen),
            ):
                status, res = self._post_generate(
                    {"prompt": "cyberpunk scout", "api_key": "xai-secret-test-key", "save_key": True}
                )
        finally:
            os.umask(old_umask)

        # Check 1: xai.key and its temp file were never created with group/world bits
        self.assertTrue(observed_modes, "expected os.open/os.replace to be observed for xai.key")
        for m in observed_modes:
            self.assertEqual(m & 0o077, 0, f"insecure mode observed before chmod: {oct(m)}")
        final_mode = stat.S_IMODE(os.stat(key_file).st_mode)
        self.assertEqual(final_mode, 0o600)

        # Check 2: file:// URL rejected and no canary written to deck/assets/grok_*.png
        self.assertEqual(status, 200)
        self.assertFalse(res.get("ok"))
        self.assertIn("scheme", res.get("err", "").lower())
        grok_files = glob.glob(os.path.join(self.assets_dir, "grok_*.png"))
        self.assertEqual(grok_files, [])

    def test_write_secret_replaces_loose_file_and_does_not_follow_symlink(self):
        key_file = os.path.join(self.tmpdir, "xai.key")

        # Pre-existing world-readable key file gets replaced by a 0o600 inode
        with open(key_file, "w", encoding="utf-8") as fh:
            fh.write("old-key\n")
        os.chmod(key_file, 0o644)
        old_ino = os.stat(key_file).st_ino

        deck_server._write_secret_file_atomic(key_file, "new-key\n")
        st = os.lstat(key_file)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
        self.assertNotEqual(st.st_ino, old_ino)
        with open(key_file, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "new-key\n")

        # Symlink at xai.key is replaced, never followed into target
        victim = os.path.join(self.tmpdir, "victim.txt")
        with open(victim, "w", encoding="utf-8") as fh:
            fh.write("untouched\n")
        os.unlink(key_file)
        os.symlink(victim, key_file)

        deck_server._write_secret_file_atomic(key_file, "replaced-key\n")
        self.assertFalse(os.path.islink(key_file))
        self.assertEqual(stat.S_IMODE(os.lstat(key_file).st_mode), 0o600)
        with open(victim, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "untouched\n")

    def test_save_key_permission_failure_returns_error_and_logs(self):
        with (
            mock.patch.object(
                deck_server, "_write_secret_file_atomic", side_effect=PermissionError("read-only fs")
            ),
            self.assertLogs(deck_server.LOGGER, level="WARNING") as cm,
        ):
            status, res = self._post_generate(
                {"prompt": "cyberpunk scout", "api_key": "xai-key-123", "save_key": True}
            )
        self.assertEqual(status, 200)
        self.assertFalse(res.get("ok"))
        self.assertIn("failed to save xAI key", res.get("err", ""))
        self.assertTrue(any("failed to save xAI key" in msg for msg in cm.output))

    def test_validate_public_https_url_rejects_unsafe_schemes_and_ips(self):
        bad_urls = [
            "",
            "file:///etc/passwd",
            "http://example.com/a.png",
            "ftp://example.com/a.png",
            "data:image/png;base64,iVBORw0KGgo=",
            "https://user:pass@example.com/a.png",
            "https://127.0.0.1/a.png",
            "https://[::1]/a.png",
            "https://10.0.0.5/a.png",
            "https://172.16.0.5/a.png",
            "https://192.168.1.5/a.png",
            "https://169.254.169.254/latest/meta-data/",
            "https://100.64.0.1/a.png",
            "https://[::ffff:127.0.0.1]/a.png",
            "https://224.0.0.1/a.png",
            "https://0.0.0.0/a.png",
        ]
        for u in bad_urls:
            with self.subTest(url=u), self.assertRaises(ValueError):
                deck_server._validate_public_https_url(u)

        # Hostname resolving to a mix of public and private IPs must be rejected
        mixed_dns = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443)),
        ]
        with mock.patch("socket.getaddrinfo", return_value=mixed_dns), self.assertRaises(ValueError):
            deck_server._validate_public_https_url("https://mixed.example.com/img.png")

    def test_redirects_to_private_or_non_https_blocked_and_public_redirect_allowed(self):
        dns_map = {
            "cdn.example.com": [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))],
            "cdn2.example.com": [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.35", 443))],
            "internal.example.com": [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))],
            "169.254.169.254": [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))],
        }

        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host in dns_map:
                return dns_map[host]
            raise socket.gaierror(f"unknown host {host}")

        blocked_targets = [
            "https://internal.example.com/secret.png",
            "http://cdn2.example.com/img.png",
            "file:///etc/passwd",
            "//169.254.169.254/latest/meta-data/",
        ]
        for location in blocked_targets:
            with self.subTest(location=location):
                fake_handler = _FakeHTTPSHandler(
                    {
                        "https://cdn.example.com/start.png": lambda req, loc=location: _DummyHTTPResponse(
                            b"", status=302, headers={"Location": loc}, url=req.full_url
                        ),
                    }
                )
                with (
                    mock.patch("socket.getaddrinfo", side_effect=fake_getaddrinfo),
                    mock.patch("urllib.request.HTTPSHandler", return_value=fake_handler),
                    self.assertRaises((ValueError, urllib.error.HTTPError)),
                ):
                    deck_server._fetch_safe_image_url("https://cdn.example.com/start.png")
                self.assertEqual(fake_handler.requested_urls, ["https://cdn.example.com/start.png"])

        # Valid redirect to another public HTTPS host succeeds
        fake_ok_handler = _FakeHTTPSHandler(
            {
                "https://cdn.example.com/start.png": lambda req: _DummyHTTPResponse(
                    b"", status=302, headers={"Location": "https://cdn2.example.com/final.png"}, url=req.full_url
                ),
                "https://cdn2.example.com/final.png": lambda req: _DummyHTTPResponse(
                    SAMPLE_PNG, status=200, headers={"Content-Length": str(len(SAMPLE_PNG))}, url=req.full_url
                ),
            }
        )
        with (
            mock.patch("socket.getaddrinfo", side_effect=fake_getaddrinfo),
            mock.patch("urllib.request.HTTPSHandler", return_value=fake_ok_handler),
        ):
            data = deck_server._fetch_safe_image_url("https://cdn.example.com/start.png")
        self.assertEqual(data, SAMPLE_PNG)
        self.assertEqual(
            fake_ok_handler.requested_urls,
            ["https://cdn.example.com/start.png", "https://cdn2.example.com/final.png"],
        )

    def test_oversized_and_non_image_payloads_rejected(self):
        public_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

        # Content-Length exceeds cap
        cl_handler = _FakeHTTPSHandler(
            {
                "https://cdn.example.com/big.png": lambda req: _DummyHTTPResponse(
                    SAMPLE_PNG, status=200, headers={"Content-Length": "2048"}, url=req.full_url
                )
            }
        )
        with (
            mock.patch("socket.getaddrinfo", return_value=public_dns),
            mock.patch("urllib.request.HTTPSHandler", return_value=cl_handler),
            self.assertRaises(ValueError),
        ):
            deck_server._fetch_safe_image_url("https://cdn.example.com/big.png", max_bytes=1024)

        # Streamed body exceeds cap without Content-Length
        stream_handler = _FakeHTTPSHandler(
            {
                "https://cdn.example.com/stream.png": lambda req: _DummyHTTPResponse(
                    SAMPLE_PNG + b"\x00" * 2048, status=200, headers={}, url=req.full_url
                )
            }
        )
        with (
            mock.patch("socket.getaddrinfo", return_value=public_dns),
            mock.patch("urllib.request.HTTPSHandler", return_value=stream_handler),
            self.assertRaises(ValueError),
        ):
            deck_server._fetch_safe_image_url("https://cdn.example.com/stream.png", max_bytes=1024)

        # Non-image bytes rejected
        html_handler = _FakeHTTPSHandler(
            {
                "https://cdn.example.com/not_img.png": lambda req: _DummyHTTPResponse(
                    b"<html><body>not an image</body></html>", status=200, headers={}, url=req.full_url
                )
            }
        )
        with (
            mock.patch("socket.getaddrinfo", return_value=public_dns),
            mock.patch("urllib.request.HTTPSHandler", return_value=html_handler),
            self.assertRaises(ValueError),
        ):
            deck_server._fetch_safe_image_url("https://cdn.example.com/not_img.png")

        # Supported magic bytes accepted
        for fmt, sample in (("png", SAMPLE_PNG), ("jpeg", SAMPLE_JPEG), ("webp", SAMPLE_WEBP), ("gif", SAMPLE_GIF)):
            with self.subTest(fmt=fmt):
                self.assertTrue(deck_server._is_valid_image_bytes(sample))

    def test_b64_json_generation_still_works(self):
        real_urlopen = urllib.request.urlopen

        def stub_urlopen(req, *args, **kwargs):
            url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
            if url == "https://api.x.ai/v1/images/generations":
                body = json.dumps({"data": [{"b64_json": base64.b64encode(SAMPLE_PNG).decode("ascii")}]}).encode(
                    "utf-8"
                )
                return _DummyHTTPResponse(body, url=url)
            return real_urlopen(req, *args, **kwargs)

        with mock.patch("urllib.request.urlopen", side_effect=stub_urlopen):
            status, res = self._post_generate(
                {"prompt": "recon operator", "api_key": "xai-b64-test-key", "save_key": True}
            )
        self.assertEqual(status, 200)
        self.assertTrue(res.get("ok"))
        portrait = res["active"]["portrait"]
        self.assertTrue(portrait.startswith("/assets/grok_"))
        saved_path = os.path.join(self.assets_dir, os.path.basename(portrait))
        with open(saved_path, "rb") as fh:
            self.assertEqual(fh.read(), SAMPLE_PNG)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.tmpdir, "xai.key")).st_mode), 0o600)

    def test_valid_public_https_url_generation_succeeds(self):
        real_urlopen = urllib.request.urlopen
        real_getaddrinfo = socket.getaddrinfo
        public_dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        image_url = "https://cdn.example.com/generated.png"

        def fake_getaddrinfo(host, port, *args, **kwargs):
            if host == "cdn.example.com":
                return public_dns
            return real_getaddrinfo(host, port, *args, **kwargs)

        def stub_urlopen(req, *args, **kwargs):
            url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
            if url == "https://api.x.ai/v1/images/generations":
                body = json.dumps({"data": [{"url": image_url}]}).encode("utf-8")
                return _DummyHTTPResponse(body, url=url)
            return real_urlopen(req, *args, **kwargs)

        fake_handler = _FakeHTTPSHandler(
            {
                image_url: lambda req: _DummyHTTPResponse(
                    SAMPLE_PNG, status=200, headers={"Content-Length": str(len(SAMPLE_PNG))}, url=req.full_url
                )
            }
        )
        with (
            mock.patch("urllib.request.urlopen", side_effect=stub_urlopen),
            mock.patch("socket.getaddrinfo", side_effect=fake_getaddrinfo),
            mock.patch("urllib.request.HTTPSHandler", return_value=fake_handler),
        ):
            status, res = self._post_generate(
                {"prompt": "recon operator url", "api_key": "xai-url-test-key", "save_key": True}
            )
        self.assertEqual(status, 200)
        self.assertTrue(res.get("ok"))
        portrait = res["active"]["portrait"]
        self.assertTrue(portrait.startswith("/assets/grok_"))
        saved_path = os.path.join(self.assets_dir, os.path.basename(portrait))
        with open(saved_path, "rb") as fh:
            self.assertEqual(fh.read(), SAMPLE_PNG)


if __name__ == "__main__":
    unittest.main()
