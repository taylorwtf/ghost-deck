#!/usr/bin/env python3
"""Unit and E2E tests for async lte_decode wake, status file, lock serialization, and shed fallback."""

import fcntl
import io
import json
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
sys.path.insert(0, DECK_DIR)

import deck_server  # noqa: E402
import lte_decode  # noqa: E402
from state_io import atomic_write_json  # noqa: E402


def _pack_dlf_record(log_type, body, qc_time=1000 << 20):
    ln = 12 + len(body)
    return struct.pack("<HHQ", ln, log_type, qc_time) + body


def _pack_rrc_ota_ext(pci, earfcn, sfn, chtype, msg, ev=2):
    return struct.pack("<BBBBHHHBH", ev, 13, 0, 0, pci, earfcn, sfn, chtype, len(msg)) + msg


def _fake_adec(cls_name, payload, maxoff=3):
    if cls_name == "BCCH_DL_SCH_Message" and payload.startswith(b"SIB1:"):
        cid = int(payload.split(b":")[1])
        return {
            "message": (
                "c1",
                (
                    "systemInformationBlockType1",
                    {
                        "cellAccessRelatedInfo": {
                            "cellIdentity": (cid, 28),
                            "trackingAreaCode": (101, 16),
                            "plmn-IdentityList": [
                                {"plmn-Identity": {"mcc": [3, 1, 0], "mnc": [4, 1, 0]}}
                            ],
                        }
                    },
                ),
            )
        }
    return None


class TestLteDecodeAsyncStatusAndWake(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_async_lte_")
        self.ring_dir = os.path.join(self.tmpdir, "ring")
        os.makedirs(self.ring_dir, exist_ok=True)
        self.db_path = os.path.join(self.tmpdir, "rf.db")
        self.state_path = os.path.join(self.tmpdir, "decode_state.json")
        self.status_path = os.path.join(self.tmpdir, "decode_status.json")
        self.wake_path = os.path.join(self.tmpdir, "decode_wake")
        self.lock_path = self.state_path + ".lock"
        self.paths = {
            "RINGS": [self.ring_dir],
            "RING": self.ring_dir,
            "RFDB": self.db_path,
            "LTE_STATE": os.path.join(self.tmpdir, "lte_state.json"),
            "RF_STATE": os.path.join(self.tmpdir, "rf_state.json"),
            "STATE_F": self.state_path,
            "LOCK_F": self.lock_path,
            "STATUS_F": self.status_path,
            "WAKE_F": self.wake_path,
            "CELLS_F": os.path.join(self.tmpdir, "decoded_cells.json"),
            "MIB_F": os.path.join(self.tmpdir, "mib_obs.json"),
            "PAGE_F": os.path.join(self.tmpdir, "paging_obs.json"),
        }

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_sib1_dlf(self, name="cap0.dlf", pci=120, cell_id=9001):
        payload = _pack_rrc_ota_ext(pci, 5230, 1, lte_decode.CH_BCCH_DLSCH, f"SIB1:{cell_id}".encode("ascii"), ev=2)
        with open(os.path.join(self.ring_dir, name), "wb") as fh:
            fh.write(_pack_dlf_record(lte_decode.LOG_RRC_OTA, payload))

    def test_decode_once_writes_running_then_ok_status(self):
        self._write_sib1_dlf()
        observed_running = []
        orig_flush = lte_decode._flush_rfdb

        def spy_flush(*args, **kwargs):
            with open(self.status_path, "r", encoding="utf-8") as fh:
                observed_running.append(json.load(fh))
            return orig_flush(*args, **kwargs)

        with mock.patch.multiple(lte_decode, **self.paths), \
             mock.patch.object(lte_decode, "_adec", side_effect=_fake_adec), \
             mock.patch.object(lte_decode, "_flush_rfdb", side_effect=spy_flush), \
             redirect_stdout(io.StringIO()), \
             redirect_stderr(io.StringIO()):
            res = lte_decode.decode_once(run_id="run-ok-1", trigger="wake")

        self.assertTrue(res["ok"])
        self.assertEqual(res["run_id"], "run-ok-1")
        self.assertEqual(res["state"], "ok")
        self.assertEqual(len(observed_running), 1)
        self.assertEqual(observed_running[0]["run_id"], "run-ok-1")
        self.assertEqual(observed_running[0]["state"], "running")
        self.assertEqual(observed_running[0]["trigger"], "wake")

        with open(self.status_path, "r", encoding="utf-8") as fh:
            final_st = json.load(fh)
        self.assertEqual(final_st["run_id"], "run-ok-1")
        self.assertEqual(final_st["state"], "ok")
        self.assertTrue(final_st["ok"])
        self.assertIsNone(final_st["err"])
        self.assertEqual(final_st["rrc_parsed"], 1)
        self.assertEqual(final_st["cells"], 1)
        self.assertIsNotNone(final_st["started_ts"])
        self.assertIsNotNone(final_st["finished_ts"])

    def test_decode_once_records_db_err_and_decode_err_in_status_file(self):
        self._write_sib1_dlf("err1.dlf", pci=121, cell_id=9002)

        with mock.patch.multiple(lte_decode, **self.paths), \
             mock.patch.object(lte_decode, "_adec", side_effect=_fake_adec), \
             mock.patch.object(lte_decode, "_flush_rfdb", side_effect=sqlite3.OperationalError("database is locked")), \
             redirect_stdout(io.StringIO()), \
             redirect_stderr(io.StringIO()):
            res_db = lte_decode.decode_once(run_id="run-dberr", trigger="wake")

        self.assertFalse(res_db["ok"])
        self.assertEqual(res_db["state"], "error")
        with open(self.status_path, "r", encoding="utf-8") as fh:
            st_db = json.load(fh)
        self.assertEqual(st_db["run_id"], "run-dberr")
        self.assertEqual(st_db["state"], "error")
        self.assertFalse(st_db["ok"])
        self.assertIn("database is locked", st_db["db_err"])
        self.assertIn("db_err:", st_db["err"])

        with mock.patch.multiple(lte_decode, **self.paths), \
             mock.patch.object(lte_decode, "load_state", side_effect=RuntimeError("corrupt decode_state")), \
             redirect_stdout(io.StringIO()), \
             redirect_stderr(io.StringIO()):
            res_dec = lte_decode.decode_once(run_id="run-decerr", trigger="fallback")

        self.assertFalse(res_dec["ok"])
        self.assertEqual(res_dec["state"], "error")
        with open(self.status_path, "r", encoding="utf-8") as fh:
            st_dec = json.load(fh)
        self.assertEqual(st_dec["run_id"], "run-decerr")
        self.assertEqual(st_dec["state"], "error")
        self.assertFalse(st_dec["ok"])
        self.assertIn("corrupt decode_state", st_dec["decode_err"])
        self.assertIn("decode_err:", st_dec["err"])

    def test_loop_wakes_promptly_on_sentinel_and_inserts_zero_duplicates(self):
        self._write_sib1_dlf("wake0.dlf", pci=130, cell_id=9010)
        first_cycle_done = threading.Event()
        orig_decode_once = lte_decode.decode_once
        seen_calls = []

        def wrapped_decode_once(*args, **kwargs):
            res = orig_decode_once(*args, **kwargs)
            seen_calls.append((args, kwargs, res))
            if len(seen_calls) == 1:
                first_cycle_done.set()
            return res

        with mock.patch.multiple(lte_decode, **self.paths), \
             mock.patch.object(lte_decode, "ensure_pycrate", return_value=True), \
             mock.patch.object(lte_decode, "_adec", side_effect=_fake_adec), \
             mock.patch.object(lte_decode, "decode_once", side_effect=wrapped_decode_once), \
             redirect_stdout(io.StringIO()), \
             redirect_stderr(io.StringIO()):
            t = threading.Thread(
                target=lte_decode.loop,
                kwargs={"interval": 120.0, "poll_interval": 0.05, "max_cycles": 2},
                daemon=True,
            )
            t.start()
            self.assertTrue(first_cycle_done.wait(timeout=5.0), "initial cycle did not finish")

            # Add second DLF file and trigger wake sentinel while loop is in 120s sleep
            self._write_sib1_dlf("wake1.dlf", pci=131, cell_id=9011)
            t_wake = time.monotonic()
            atomic_write_json(self.wake_path, {"run_id": "run-wake-42", "ts": time.time()})
            t.join(timeout=5.0)
            wake_elapsed = time.monotonic() - t_wake

        self.assertFalse(t.is_alive(), "loop did not wake within 5s")
        self.assertLess(wake_elapsed, 2.0, "loop took too long to wake on sentinel")
        self.assertEqual(len(seen_calls), 2)
        self.assertFalse(os.path.exists(self.wake_path), "wake sentinel should be consumed")

        with open(self.status_path, "r", encoding="utf-8") as fh:
            st = json.load(fh)
        self.assertEqual(st["run_id"], "run-wake-42")
        self.assertEqual(st["state"], "ok")
        self.assertEqual(st["trigger"], "wake")

        conn = sqlite3.connect(self.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM sib1").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0], 2)
        finally:
            conn.close()


class TestDeckServerAsyncDecode(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_srv_async_dec_")
        self.actlog_file = os.path.join(self.tmpdir, "actlog.jsonl")
        self.token = "async-decode-test-token-0123456789abcdef"

        self._orig_sent = deck_server.SENT
        self._orig_actlog = deck_server.ACTLOG_JSONL
        self._orig_token = deck_server.AUTH_TOKEN
        self._orig_grace = deck_server.DECODE_WAKE_GRACE_S
        self._orig_poll = deck_server.DECODE_WATCH_POLL_S

        deck_server.SENT = self.tmpdir
        deck_server.ACTLOG_JSONL = self.actlog_file
        deck_server.AUTH_TOKEN = self.token
        deck_server.DECODE_WAKE_GRACE_S = 0.2
        deck_server.DECODE_WATCH_POLL_S = 0.02

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), deck_server.H)
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with deck_server._DECODE_FALLBACK_LOCK:
                if not deck_server._DECODE_FALLBACK_STATE["active"]:
                    break
            time.sleep(0.01)
        deck_server.SENT = self._orig_sent
        deck_server.ACTLOG_JSONL = self._orig_actlog
        deck_server.AUTH_TOKEN = self._orig_token
        deck_server.DECODE_WAKE_GRACE_S = self._orig_grace
        deck_server.DECODE_WATCH_POLL_S = self._orig_poll
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _get_json(self, path):
        req = urllib.request.Request(
            self.base_url + path,
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def _post_json(self, path, payload):
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + path,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))

    def test_decode_status_endpoint_and_readf_allowlist(self):
        self.assertIn("decode_status.json", deck_server.READF_ALLOWED_FILENAMES)
        code, body = self._get_json("/api/decode_status")
        self.assertEqual(code, 200)
        self.assertEqual(body["state"], "idle")
        self.assertFalse(body["active"])

        # Holding the lockfile marks decode_status active=True
        lock_path = deck_server._decode_lock_path()
        with open(lock_path, "a+", encoding="utf-8") as lfh:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
            try:
                code2, body2 = self._get_json("/api/decode_status")
            finally:
                fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
        self.assertEqual(code2, 200)
        self.assertTrue(body2["active"])

    def test_daemon_running_wake_mode_queues_immediately_and_logs_final_receipt(self):
        with mock.patch.object(deck_server, "_is_lte_decode_daemon_running", return_value=True):
            t0 = time.monotonic()
            code, body = self._post_json("/api/action", {"action": "decode"})
            elapsed = time.monotonic() - t0

        self.assertEqual(code, 200)
        self.assertLess(elapsed, 1.0)
        self.assertTrue(body["ok"])
        self.assertTrue(body["queued"])
        self.assertEqual(body["mode"], "wake")
        run_id = body["run_id"]
        self.assertTrue(run_id)

        wake_path = deck_server._decode_wake_path()
        self.assertTrue(os.path.isfile(wake_path))
        with open(wake_path, "r", encoding="utf-8") as fh:
            wake_data = json.load(fh)
        self.assertEqual(wake_data["run_id"], run_id)

        # Second request while wake is pending must be rejected as busy
        with mock.patch.object(deck_server, "_is_lte_decode_daemon_running", return_value=True):
            code_busy, body_busy = self._post_json("/api/action", {"action": "decode"})
        self.assertEqual(code_busy, 200)
        self.assertFalse(body_busy["ok"])
        self.assertTrue(body_busy["busy"])

        # Simulate daemon consuming wake and writing terminal error status
        os.unlink(wake_path)
        atomic_write_json(
            deck_server._decode_status_path(),
            {
                "run_id": run_id,
                "state": "error",
                "trigger": "wake",
                "ok": False,
                "err": "db_err: disk full",
                "db_err": "disk full",
                "decode_err": None,
                "rrc_parsed": 0,
                "cells": 0,
                "mibs": 0,
                "pages": 0,
                "updated_ts": time.time(),
                "finished_ts": time.time(),
            },
        )

        # Wait for watcher thread to log completion receipt into actlog.jsonl
        deadline = time.monotonic() + 3.0
        complete_recs = []
        while time.monotonic() < deadline:
            if os.path.exists(self.actlog_file):
                with open(self.actlog_file, "r", encoding="utf-8") as fh:
                    recs = [json.loads(ln) for ln in fh.read().splitlines() if ln.strip()]
                complete_recs = [
                    r for r in recs
                    if r.get("action") == "decode" and r.get("params", {}).get("phase") == "complete"
                ]
                if complete_recs:
                    break
            time.sleep(0.02)

        self.assertEqual(len(complete_recs), 1)
        self.assertFalse(complete_recs[0]["result"]["ok"])
        self.assertIn("disk full", complete_recs[0]["result"]["err"])

    def test_unconsumed_wake_falls_back_to_single_flight_once_after_grace(self):
        ran = threading.Event()

        def fake_run(cmd, **kwargs):
            ran.set()
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout='{"rrc_parsed": 4, "cells": 2, "mibs": 0, "pages": 0}\n',
                stderr="",
            )

        with mock.patch.object(deck_server, "_is_lte_decode_daemon_running", return_value=True), \
             mock.patch.object(deck_server.subprocess, "run", side_effect=fake_run) as mock_run:
            code, body = self._post_json("/api/action", {"action": "decode"})
            self.assertEqual(code, 200)
            self.assertEqual(body["mode"], "wake")
            self.assertTrue(ran.wait(timeout=3.0), "unconsumed wake did not fall back to --once")

            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                st = deck_server.decode_status()
                if st.get("run_id") == body["run_id"] and st.get("state") == "ok":
                    break
                time.sleep(0.02)

        mock_run.assert_called_once()
        st = deck_server.decode_status()
        self.assertEqual(st["run_id"], body["run_id"])
        self.assertEqual(st["state"], "ok")
        self.assertEqual(st["rrc_parsed"], 4)

    def test_is_lte_decode_daemon_running_ignores_once_and_zombies(self):
        fake_proc = os.path.join(self.tmpdir, "fake_proc")
        # PID 101: --once subprocess (must be ignored)
        p101 = os.path.join(fake_proc, "101")
        os.makedirs(p101)
        with open(os.path.join(p101, "stat"), "w", encoding="utf-8") as fh:
            fh.write("101 (python3) S 1 1 1 0 -1\n")
        with open(os.path.join(p101, "cmdline"), "wb") as fh:
            fh.write(b"/usr/bin/python3\x00-u\x00/root/deck/lte_decode.py\x00--once\x00")
        # PID 102: zombie daemon (must be ignored)
        p102 = os.path.join(fake_proc, "102")
        os.makedirs(p102)
        with open(os.path.join(p102, "stat"), "w", encoding="utf-8") as fh:
            fh.write("102 (python3) Z 1 1 1 0 -1\n")
        with open(os.path.join(p102, "cmdline"), "wb") as fh:
            fh.write(b"/usr/bin/python3\x00-u\x00/root/deck/lte_decode.py\x00")

        self.assertFalse(deck_server._is_lte_decode_daemon_running(proc_root=fake_proc))

        # PID 103: live background daemon
        p103 = os.path.join(fake_proc, "103")
        os.makedirs(p103)
        with open(os.path.join(p103, "stat"), "w", encoding="utf-8") as fh:
            fh.write("103 (python3) S 1 1 1 0 -1\n")
        with open(os.path.join(p103, "cmdline"), "wb") as fh:
            fh.write(b"/usr/bin/python3\x00-u\x00/root/deck/lte_decode.py\x00")

        self.assertTrue(deck_server._is_lte_decode_daemon_running(proc_root=fake_proc))


class TestDecodeNowUIAsyncPolling(unittest.TestCase):
    def test_index_html_decode_now_polls_until_ok_and_error(self):
        try:
            from playwright.sync_api import sync_playwright
        except Exception:
            self.skipTest("playwright unavailable")

        with open(os.path.join(DECK_DIR, "index.html"), "rb") as fh:
            index_bytes = fh.read()

        class _StaticHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path.split("?", 1)[0] in ("/", "/index.html"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(index_bytes)))
                    self.end_headers()
                    self.wfile.write(index_bytes)
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b"{}")

            def log_message(self, *args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _StaticHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                try:
                    page = browser.new_page(viewport={"width": 1024, "height": 640})
                    poll_state = {"seq": [], "idx": 0, "action_resp": None}

                    def route_api(route):
                        url = route.request.url
                        if "/api/action" in url:
                            route.fulfill(
                                status=200,
                                content_type="application/json",
                                body=json.dumps(poll_state["action_resp"]),
                            )
                            return
                        if "/api/decode_status" in url:
                            seq = poll_state["seq"]
                            i = min(poll_state["idx"], len(seq) - 1)
                            poll_state["idx"] += 1
                            route.fulfill(
                                status=200,
                                content_type="application/json",
                                body=json.dumps(seq[i]),
                            )
                            return
                        if "/api/actlog" in url:
                            route.fulfill(status=200, content_type="application/json", body="[]")
                            return
                        route.fulfill(status=200, content_type="application/json", body="{}")

                    page.route("**/api/**", route_api)
                    page.goto(f"http://127.0.0.1:{port}/?boot=0", wait_until="domcontentloaded")
                    page.evaluate(
                        """() => {
                            var bz = document.getElementById('bootz');
                            if (bz) bz.remove();
                            var sp = document.getElementById('splash');
                            if (sp) sp.remove();
                            DECODE_POLL_MS = 40;
                            setView('act');
                        }"""
                    )

                    # 1. Success flow: queued -> running -> ok
                    poll_state["action_resp"] = {"ok": True, "queued": True, "run_id": "dec-ui-1", "mode": "wake"}
                    poll_state["seq"] = [
                        {"run_id": "dec-ui-1", "state": "running", "active": True},
                        {"run_id": "dec-ui-1", "state": "ok", "ok": True, "active": False, "rrc_parsed": 7, "cells": 2},
                    ]
                    poll_state["idx"] = 0

                    btn = page.locator('#actGrid [data-a="decode"]')
                    btn.click()
                    page.wait_for_function(
                        "() => document.getElementById('toast').textContent.indexOf('ok (7 rrc, 2 cells)') !== -1",
                        timeout=5000,
                    )
                    self.assertIsNone(btn.get_attribute("aria-disabled"))
                    self.assertEqual(btn.text_content(), "DECODE NOW")

                    # 2. Error flow: queued -> error
                    poll_state["action_resp"] = {"ok": True, "queued": True, "run_id": "dec-ui-2", "mode": "fallback"}
                    poll_state["seq"] = [
                        {"run_id": "dec-ui-2", "state": "error", "ok": False, "active": False, "err": "db_err: disk I/O error"},
                    ]
                    poll_state["idx"] = 0

                    btn.click()
                    page.wait_for_function(
                        "() => document.getElementById('toast').textContent.indexOf('db_err: disk I/O error') !== -1",
                        timeout=5000,
                    )
                    self.assertIsNone(btn.get_attribute("aria-disabled"))

                    # 3. Busy response: immediate BUSY toast & re-enabled
                    poll_state["action_resp"] = {"ok": False, "busy": True, "err": "decode already in progress"}
                    btn.click()
                    page.wait_for_function(
                        "() => document.getElementById('toast').textContent.indexOf('BUSY') !== -1",
                        timeout=5000,
                    )
                    self.assertIsNone(btn.get_attribute("aria-disabled"))
                finally:
                    browser.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
