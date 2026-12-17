#!/usr/bin/env python3
"""Unit tests for offline/timeout error handling in deck_server._op_generate."""

import io
import os
import socket
import sys
import unittest
import urllib.error
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402


class _FakeHandler:
    _op_generate = deck_server.H._op_generate


class TestOpGenerateOfflineErrors(unittest.TestCase):
    def setUp(self):
        self.handler = _FakeHandler()
        self.payload = {
            "prompt": "cybernetic netrunner",
            "api_key": "xai-test-key",
            "save_key": False,
        }

    def test_socket_timeout_returns_clear_timeout_error(self):
        with mock.patch("urllib.request.urlopen", side_effect=socket.timeout("timed out")):
            res = self.handler._op_generate(self.payload)
        self.assertFalse(res["ok"])
        self.assertIn("timed out", res["err"].lower())

    def test_urlerror_with_timeout_reason_returns_clear_timeout_error(self):
        err = urllib.error.URLError(socket.timeout("The read operation timed out"))
        with mock.patch("urllib.request.urlopen", side_effect=err):
            res = self.handler._op_generate(self.payload)
        self.assertFalse(res["ok"])
        self.assertIn("timed out", res["err"].lower())

    def test_urlerror_network_unreachable_returns_clear_offline_error(self):
        err = urllib.error.URLError(OSError("Network is unreachable"))
        with mock.patch("urllib.request.urlopen", side_effect=err):
            res = self.handler._op_generate(self.payload)
        self.assertFalse(res["ok"])
        self.assertIn("unreachable", res["err"].lower())
        self.assertIn("offline", res["err"].lower())
        self.assertIn("Network is unreachable", res["err"])

    def test_http_error_preserved_before_urlerror(self):
        err = urllib.error.HTTPError(
            "https://api.x.ai/v1/images/generations",
            401,
            "Unauthorized",
            {},
            io.BytesIO(b'{"error":"invalid key"}'),
        )
        with mock.patch("urllib.request.urlopen", side_effect=err):
            res = self.handler._op_generate(self.payload)
        self.assertFalse(res["ok"])
        self.assertIn("xAI HTTP 401", res["err"])


if __name__ == "__main__":
    unittest.main()
