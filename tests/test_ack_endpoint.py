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
        self._orig_sent = deck_server.SENT
        self._orig_actlog = deck_server.ACTLOG_JSONL

        deck_server.ACKS_FILE = self.acks_file
        deck_server.AUTH_TOKEN = self.token
        deck_server.SENT = self.tmpdir
        deck_server.ACTLOG_JSONL = os.path.join(self.tmpdir, "actlog.jsonl")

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
        deck_server.SENT = self._orig_sent
        deck_server.ACTLOG_JSONL = self._orig_actlog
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

    def test_max_entries_evicts_oldest_and_refreshes_updated_key_recency(self):
        deck_server.ACKS_MAX_ENTRIES = 5
        for i in range(5):
            status, body = self._post_ack({"id": f"cap-{i}", "state": "ACK"})
            self.assertEqual(status, 200)
            self.assertTrue(body.get("ok"))

        # Updating oldest key (cap-0) moves it to most-recent position
        status, body = self._post_ack({"id": "cap-0", "state": "DIS"})
        self.assertEqual(status, 200)
        self.assertTrue(body.get("ok"))
        self.assertEqual(body["acks"]["cap-0"], "DIS")
        self.assertEqual(list(body["acks"].keys()), ["cap-1", "cap-2", "cap-3", "cap-4", "cap-0"])

        # Inserting a new key at capacity evicts the least-recently updated entry (cap-1)
        status, body = self._post_ack({"id": "cap-5", "state": "ACK"})
        self.assertEqual(status, 200)
        self.assertTrue(body.get("ok"))
        self.assertEqual(len(body["acks"]), 5)
        self.assertNotIn("cap-1", body["acks"])
        self.assertIn("cap-0", body["acks"])
        self.assertEqual(body["acks"]["cap-0"], "DIS")
        self.assertEqual(list(body["acks"].keys()), ["cap-2", "cap-3", "cap-4", "cap-0", "cap-5"])

        # Posting additional distinct keys beyond capacity keeps returning 200 and bounded count
        for i in range(6, 12):
            status, body = self._post_ack({"id": f"cap-{i}", "state": "ACK"})
            self.assertEqual(status, 200)
            self.assertTrue(body.get("ok"))
            self.assertEqual(len(body["acks"]), 5)

        status, acks = self._get_acks()
        self.assertEqual(status, 200)
        self.assertEqual(list(acks.keys()), ["cap-7", "cap-8", "cap-9", "cap-10", "cap-11"])

    def test_oversized_existing_acks_file_trimmed_to_capacity_on_insert(self):
        deck_server.ACKS_MAX_ENTRIES = 3
        with open(self.acks_file, "w", encoding="utf-8") as fh:
            json.dump({f"pre-{i}": "ACK" for i in range(6)}, fh)

        status, body = self._post_ack({"id": "new-1", "state": "DIS"})
        self.assertEqual(status, 200)
        self.assertTrue(body.get("ok"))
        self.assertEqual(len(body["acks"]), 3)
        self.assertEqual(list(body["acks"].keys()), ["pre-4", "pre-5", "new-1"])
        self.assertEqual(body["acks"]["new-1"], "DIS")

    def test_concurrent_bursts_at_capacity_evict_safely_with_no_errors(self):
        deck_server.ACKS_MAX_ENTRIES = 8
        for i in range(8):
            status, body = self._post_ack({"id": f"seed-{i}", "state": "ACK"})
            self.assertEqual(status, 200)
            self.assertTrue(body.get("ok"))

        for round_idx in range(4):
            batch = [f"burst-{round_idx}-{slot}" for slot in range(6)]
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                futures = [
                    pool.submit(self._post_ack, {"id": aid, "state": "DIS" if slot % 2 else "ACK"})
                    for slot, aid in enumerate(batch)
                ]
                results = [f.result() for f in futures]
            for status, body in results:
                self.assertEqual(status, 200)
                self.assertTrue(body.get("ok"))
                self.assertEqual(len(body["acks"]), 8)

        status, acks = self._get_acks()
        self.assertEqual(status, 200)
        self.assertEqual(len(acks), 8)
        for i in range(8):
            self.assertNotIn(f"seed-{i}", acks)
        leftover = [f for f in os.listdir(self.tmpdir) if f.endswith(".tmp")]
        self.assertEqual(leftover, [])

    def test_baseline_action_clears_acks_file_and_writes_wd_reset(self):
        for i in range(3):
            status, body = self._post_ack({"id": f"pre-base-{i}", "state": "ACK"})
            self.assertEqual(status, 200)
            self.assertTrue(body.get("ok"))

        status, acks = self._get_acks()
        self.assertEqual(status, 200)
        self.assertEqual(len(acks), 3)

        res = deck_server.do_action({"action": "baseline"}, auth_token=self.token)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(os.path.isfile(os.path.join(self.tmpdir, "wd_reset")))

        status, acks = self._get_acks()
        self.assertEqual(status, 200)
        self.assertEqual(acks, {})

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


class TestAckUiBehavior(unittest.TestCase):
    """Browser tests for postAck error toasts and baseline ACKS refresh."""

    def test_post_ack_errors_show_toast_and_preserve_acks_and_baseline_refreshes(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("playwright not installed")

        import http.server
        import socketserver

        class _QuietHandler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=DECK_DIR, **kwargs)

            def log_message(self, format, *args):
                pass

        class _ReusableTCPServer(socketserver.TCPServer):
            allow_reuse_address = True

        srv = _ReusableTCPServer(("127.0.0.1", 0), _QuietHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        alert_ts = "2026-12-21T17:00:00Z"
        alert_rule = "NEW_BSSID"
        alert_id = f"{alert_ts}|{alert_rule}"
        state_acks = {}
        ack_mode = {"kind": "http400"}
        fetch_acks_calls = {"count": 0}

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page(viewport={"width": 1280, "height": 800})

                def _route_api(route):
                    url = route.request.url
                    if "/api/acks" in url:
                        fetch_acks_calls["count"] += 1
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps(state_acks),
                        )
                        return
                    if "/api/ack" in url:
                        kind = ack_mode["kind"]
                        if kind == "http400":
                            route.fulfill(
                                status=400,
                                content_type="application/json",
                                body=json.dumps({"ok": False, "err": "invalid_id"}),
                            )
                            return
                        if kind == "http500":
                            route.fulfill(
                                status=500,
                                content_type="application/json",
                                body=json.dumps({"ok": False, "err": "ack_write_failed"}),
                            )
                            return
                        if kind == "ok_false":
                            route.fulfill(
                                status=200,
                                content_type="application/json",
                                body=json.dumps({"ok": False, "err": "custom_reject"}),
                            )
                            return
                        if kind == "network":
                            route.abort("failed")
                            return
                        payload = json.loads(route.request.post_data or "{}")
                        state_acks[payload["id"]] = payload.get("state", "ACK")
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"ok": True, "acks": dict(state_acks)}),
                        )
                        return
                    if "/api/action" in url:
                        payload = json.loads(route.request.post_data or "{}")
                        if payload.get("action") == "baseline":
                            state_acks.clear()
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"ok": True}),
                        )
                        return
                    if "/api/state" in url:
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({
                                "state": {"wifi": "SCANNING", "lte": "STANDBY", "ts": alert_ts},
                                "wifi": [],
                                "watchdog": {
                                    "alerts": [{
                                        "ts": alert_ts,
                                        "rule": alert_rule,
                                        "sev": "HIGH",
                                        "data": "Test alert row",
                                    }],
                                    "rules_active": ["NEW_BSSID"],
                                },
                                "phy": {"vals": []},
                                "ring": [],
                            }),
                        )
                        return
                    route.fulfill(status=200, content_type="application/json", body="{}")

                page.route("**/api/**", _route_api)
                page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded")
                page.wait_for_function("() => typeof postAck === 'function' && typeof reconcileAlrBox === 'function'")

                # Render a single alert row directly
                page.evaluate(
                    """(alr) => {
                        window.M = {
                            state: { wifi: "SCANNING", lte: "STANDBY", ts: alr.ts },
                            wifi: [],
                            watchdog: { alerts: [alr], rules_active: ["NEW_BSSID"] },
                            phy: { vals: [] },
                            ring: []
                        };
                        window.ACKS = {};
                        reconcileAlrBox([alr]);
                    }""",
                    {"ts": alert_ts, "rule": alert_rule, "sev": "HIGH", "data": "Test alert row"},
                )

                for mode, expected_substr in (
                    ("http400", "invalid_id"),
                    ("http500", "ack_write_failed"),
                    ("ok_false", "custom_reject"),
                    ("network", "network error"),
                ):
                    ack_mode["kind"] = mode
                    page.evaluate("() => { const t = document.getElementById('toast'); t.textContent = ''; t.style.display = 'none'; }")
                    page.evaluate("(aid) => postAck(aid, 'ACK')", alert_id)
                    page.wait_for_function("() => document.getElementById('toast').style.display === 'block'")
                    toast_text = page.locator("#toast").text_content()
                    self.assertIn(expected_substr, toast_text, f"mode={mode} toast={toast_text!r}")
                    acks_now = page.evaluate("() => window.ACKS")
                    self.assertNotIn(alert_id, acks_now, f"mode={mode} should not mutate window.ACKS")
                    row_state = page.locator("#alrBox .alr-state").first.text_content()
                    self.assertEqual((row_state or "").strip(), "", f"mode={mode} should leave row unacknowledged")

                # Now succeed with ACK
                ack_mode["kind"] = "ok"
                page.evaluate("(aid) => postAck(aid, 'ACK')", alert_id)
                page.wait_for_function("(aid) => window.ACKS && window.ACKS[aid] === 'ACK'", arg=alert_id)
                row_state = page.locator("#alrBox .alr-state").first.text_content()
                self.assertEqual((row_state or "").strip(), "ACK")

                # Trigger baseline action and verify fetchACKS() clears window.ACKS
                before_calls = fetch_acks_calls["count"]
                page.evaluate("() => act('baseline', 'BASELINE')")
                page.wait_for_function("() => window.ACKS && Object.keys(window.ACKS).length === 0")
                self.assertGreater(fetch_acks_calls["count"], before_calls)

                browser.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
