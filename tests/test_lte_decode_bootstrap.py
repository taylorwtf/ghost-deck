#!/usr/bin/env python3
"""Regression tests for deck/lte_decode.py ensure_pycrate() bootstrap hardening."""

import io
import os
import shutil
import sys
import tempfile
import threading
import unittest
import zipfile
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)

import lte_decode  # noqa: E402


def _build_stub_wheel_bytes():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("pycrate_lte/__init__.py", 'AUDIT_MARKER = "unverified_code_loaded"\n')
    return buf.getvalue()


class TestLteDecodeBootstrap(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="lte_decode_test_")
        self._orig_sys_path = list(sys.path)
        self._orig_pylibs_dir = lte_decode.PYLIBS_DIR
        self._orig_pycrate_modules = {
            k: v for k, v in sys.modules.items()
            if k == "pycrate_lte" or k.startswith("pycrate_lte.")
        }
        for key in list(self._orig_pycrate_modules):
            sys.modules.pop(key, None)

    def tearDown(self):
        for key in list(sys.modules):
            if key == "pycrate_lte" or key.startswith("pycrate_lte."):
                sys.modules.pop(key, None)
        sys.modules.update(self._orig_pycrate_modules)
        sys.path[:] = self._orig_sys_path
        lte_decode.PYLIBS_DIR = self._orig_pylibs_dir
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def test_ensure_pycrate_never_downloads_over_http_8099(self):
        """Regression test: ensure_pycrate() makes zero HTTP requests and never writes sys.py or wheels."""
        requests_seen = []
        wheel_bytes = _build_stub_wheel_bytes()

        class StubBootstrapHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests_seen.append(self.path)
                if self.path == "/sys.py":
                    body = b"# untrusted sys.py shim\n"
                elif self.path in ("/pycrate-0.8.1-py2.py3-none-any.whl", "/pycrate.whl"):
                    body = wheel_bytes
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                pass

        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", 8099), StubBootstrapHandler)
        except OSError:
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), StubBootstrapHandler)

        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            pylibs_dir = os.path.join(self.tmpdir, "pylibs")
            os.makedirs(pylibs_dir, mode=0o755, exist_ok=True)
            lte_decode.PYLIBS_DIR = pylibs_dir

            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                ok = lte_decode.ensure_pycrate()

            self.assertFalse(ok)
            self.assertEqual(requests_seen, [])
            self.assertNotIn("pycrate_lte", sys.modules)
            self.assertFalse(os.path.exists(os.path.join(pylibs_dir, "sys.py")))
            self.assertFalse(os.path.exists(os.path.join(pylibs_dir, "pycrate.whl")))
            self.assertIn("pycrate_lte not available", stderr_buf.getvalue())
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_ensure_pycrate_loads_from_trusted_pylibs_dir_without_shadowing_stdlib(self):
        """Trusted pylibs directory is appended (not prepended) and allows pre-installed pycrate_lte."""
        pylibs_dir = os.path.join(self.tmpdir, "trusted_pylibs")
        pkg_dir = os.path.join(pylibs_dir, "pycrate_lte")
        os.makedirs(pkg_dir, mode=0o755, exist_ok=True)
        os.chmod(pylibs_dir, 0o755)
        with open(os.path.join(pkg_dir, "__init__.py"), "w", encoding="utf-8") as fh:
            fh.write('PREINSTALLED = True\n')

        ok = lte_decode.ensure_pycrate(pylibs_dir=pylibs_dir, expected_uid=os.getuid())
        self.assertTrue(ok)
        self.assertIn("pycrate_lte", sys.modules)
        self.assertTrue(getattr(sys.modules["pycrate_lte"], "PREINSTALLED", False))
        self.assertIn(pylibs_dir, sys.path)
        self.assertNotEqual(sys.path[0], pylibs_dir)

    def test_ensure_pycrate_rejects_untrusted_pylibs_directories(self):
        """Symlinked, group/world-writable, or non-root-owned pylibs directories are rejected."""
        base_pylibs = os.path.join(self.tmpdir, "real_pylibs")
        pkg_dir = os.path.join(base_pylibs, "pycrate_lte")
        os.makedirs(pkg_dir, mode=0o755, exist_ok=True)
        with open(os.path.join(pkg_dir, "__init__.py"), "w", encoding="utf-8") as fh:
            fh.write('LOADED = True\n')

        # 1. Symlinked directory
        sym_pylibs = os.path.join(self.tmpdir, "sym_pylibs")
        os.symlink(base_pylibs, sym_pylibs)
        stderr_buf = io.StringIO()
        with redirect_stderr(stderr_buf):
            ok = lte_decode.ensure_pycrate(pylibs_dir=sym_pylibs, expected_uid=os.getuid())
        self.assertFalse(ok)
        self.assertNotIn(sym_pylibs, sys.path)
        self.assertIn("not a real directory", stderr_buf.getvalue())

        # 2. World-writable directory (0o777)
        os.chmod(base_pylibs, 0o777)
        stderr_buf = io.StringIO()
        with redirect_stderr(stderr_buf):
            ok = lte_decode.ensure_pycrate(pylibs_dir=base_pylibs, expected_uid=os.getuid())
        self.assertFalse(ok)
        self.assertNotIn(base_pylibs, sys.path)
        self.assertIn("group/world-writable", stderr_buf.getvalue())

        # 3. Group-writable directory (0o775)
        os.chmod(base_pylibs, 0o775)
        stderr_buf = io.StringIO()
        with redirect_stderr(stderr_buf):
            ok = lte_decode.ensure_pycrate(pylibs_dir=base_pylibs, expected_uid=os.getuid())
        self.assertFalse(ok)
        self.assertNotIn(base_pylibs, sys.path)
        self.assertIn("group/world-writable", stderr_buf.getvalue())

        # 4. Non-root ownership check with default expected_uid=0 (when running as non-root)
        os.chmod(base_pylibs, 0o755)
        if os.getuid() != 0:
            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                ok = lte_decode.ensure_pycrate(pylibs_dir=base_pylibs)
            self.assertFalse(ok)
            self.assertNotIn(base_pylibs, sys.path)
            self.assertIn("expected 0", stderr_buf.getvalue())

    def test_duplicate_ld_test_removed_and_no_http_bootstrap_strings(self):
        """Ensure duplicate deck/ld_test.py is removed and lte_decode.py has no 8099/sys.py bootstrap."""
        self.assertFalse(os.path.exists(os.path.join(DECK_DIR, "ld_test.py")))
        with open(os.path.join(DECK_DIR, "lte_decode.py"), "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertNotIn("127.0.0.1:8099", src)
        self.assertNotIn("sys.py", src)
        self.assertNotIn("urllib.request", src)


if __name__ == "__main__":
    unittest.main()
