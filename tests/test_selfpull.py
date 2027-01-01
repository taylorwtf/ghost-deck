#!/usr/bin/env python3
"""Unit and integration tests for manifest-verified atomic self-pull and UI confirmation."""

import hashlib
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DECK_DIR = os.path.join(REPO_ROOT, "deck")
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
for _p in (DECK_DIR, SCRIPTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import deck_server  # noqa: E402
import deck_supervisor  # noqa: E402
import serve_selfpull  # noqa: E402


VALID_HTML_V1 = (
    b"<!DOCTYPE html>\n"
    b"<html lang=\"en\"><head><meta charset=\"utf-8\"><title>Deck v1</title></head>"
    b"<body><div id=\"app\">v1</div></body></html>\n"
)
VALID_HTML_V2 = (
    b"<!DOCTYPE html>\n"
    b"<html lang=\"en\"><head><meta charset=\"utf-8\"><title>Deck v2</title></head>"
    b"<body><div id=\"app\">v2</div></body></html>\n"
)


def _make_release_payloads(tag="v2"):
    payloads = {}
    for rel in deck_server.SELFPULL_ALLOWED_FILES:
        if rel == "index.html":
            payloads[rel] = VALID_HTML_V2 if tag == "v2" else VALID_HTML_V1
        else:
            payloads[rel] = (
                f"# {rel} release {tag}\n"
                f"RELEASE_TAG = {tag!r}\n"
                f"def main():\n"
                f"    return {rel!r}\n"
            ).encode("utf-8")
    return payloads


def _build_manifest_bytes(payloads, alias_lte_watch=False):
    files = {}
    for rel, data in payloads.items():
        key = "lte_watch.py" if (alias_lte_watch and rel == "lte/lte_watch.py") else rel
        files[key] = {
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    return json.dumps({"version": 1, "files": files}, sort_keys=True).encode("utf-8")


class _MockReleaseServer:
    """In-process HTTP server for simulating port 8099 self-pull responses."""

    def __init__(self, routes):
        self.routes = dict(routes)
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path = self.path.split("?", 1)[0]
                outer.requests.append(path)
                spec = outer.routes.get(path)
                if spec is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "9")
                    self.end_headers()
                    self.wfile.write(b"not found")
                    return
                if isinstance(spec, tuple):
                    status, body = spec
                else:
                    status, body = 200, spec
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                pass

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._srv.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._srv.shutdown()
        self._srv.server_close()
        self._thread.join(timeout=3)


class TestAtomicSelfPull(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="ghost_deck_selfpull_test_")
        os.chmod(self.tmpdir, 0o755)
        self.token = "selfpull-test-token-0123456789abcdef"
        self._orig_token = deck_server.AUTH_TOKEN
        deck_server.AUTH_TOKEN = self.token
        self.v1_payloads = _make_release_payloads("v1")
        self._seed_live_files(self.v1_payloads)

    def tearDown(self):
        deck_server.AUTH_TOKEN = self._orig_token
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _seed_live_files(self, payloads):
        for rel, data in payloads.items():
            full = os.path.join(self.tmpdir, rel)
            parent = os.path.dirname(full)
            os.makedirs(parent, mode=0o755, exist_ok=True)
            os.chmod(parent, 0o755)
            with open(full, "wb") as fh:
                fh.write(data)
            os.chmod(full, 0o755 if rel.endswith(".py") else 0o644)

    def _snapshot_live(self):
        snap = {}
        for rel in deck_server.SELFPULL_ALLOWED_FILES:
            full = os.path.join(self.tmpdir, rel)
            with open(full, "rb") as fh:
                content = fh.read()
            st = os.lstat(full)
            snap[rel] = (content, st.st_mtime_ns)
        return snap

    def _run_selfpull(self, base_url):
        with mock.patch.object(deck_server, "DECK_DIR", self.tmpdir), \
             mock.patch.object(deck_server, "SELFPULL_BASE_URL", base_url), \
             mock.patch.object(deck_server, "evt"):
            return deck_server.do_action({"action": "selfpull"}, auth_token=self.token)

    def test_valid_manifest_updates_all_seven_files_atomically_and_canonically(self):
        v2 = _make_release_payloads("v2")
        routes = {"/manifest.json": _build_manifest_bytes(v2)}
        for rel, data in v2.items():
            routes["/" + rel] = data

        with _MockReleaseServer(routes) as srv:
            res = self._run_selfpull(srv.base_url)

        self.assertTrue(res["ok"], res)
        self.assertEqual(len(res["pulled"]), 7)
        # Canonical lte/lte_watch.py updated; root-level lte_watch.py must NEVER exist.
        self.assertFalse(os.path.exists(os.path.join(self.tmpdir, "lte_watch.py")))
        uid = os.geteuid()
        for rel, expected_data in v2.items():
            live_path = os.path.join(self.tmpdir, rel)
            with open(live_path, "rb") as fh:
                self.assertEqual(fh.read(), expected_data)
            mode = stat.S_IMODE(os.lstat(live_path).st_mode)
            self.assertEqual(mode & 0o022, 0, f"{rel} must not be group/world-writable")
            if rel.endswith(".py"):
                ok, err = deck_supervisor.verify_trusted_script(live_path, expected_uid=uid)
                self.assertTrue(ok, f"supervisor trust check failed for {rel}: {err}")
        # No leftover staging or backup dirs.
        leftovers = [n for n in os.listdir(self.tmpdir) if n.startswith(".selfpull_")]
        self.assertEqual(leftovers, [])

    def test_legacy_lte_watch_manifest_key_maps_to_canonical_path(self):
        v2 = _make_release_payloads("v2")
        routes = {"/manifest.json": _build_manifest_bytes(v2, alias_lte_watch=True)}
        for rel, data in v2.items():
            key = "lte_watch.py" if rel == "lte/lte_watch.py" else rel
            routes["/" + key] = data

        with _MockReleaseServer(routes) as srv:
            res = self._run_selfpull(srv.base_url)

        self.assertTrue(res["ok"], res)
        self.assertFalse(os.path.exists(os.path.join(self.tmpdir, "lte_watch.py")))
        with open(os.path.join(self.tmpdir, "lte", "lte_watch.py"), "rb") as fh:
            self.assertEqual(fh.read(), v2["lte/lte_watch.py"])

    def test_root_chown_called_when_running_as_root(self):
        v2 = _make_release_payloads("v2")
        routes = {"/manifest.json": _build_manifest_bytes(v2)}
        for rel, data in v2.items():
            routes["/" + rel] = data

        with _MockReleaseServer(routes) as srv, \
             mock.patch.object(deck_server.os, "geteuid", return_value=0), \
             mock.patch.object(deck_server.os, "chown") as mock_chown:
            res = self._run_selfpull(srv.base_url)

        self.assertTrue(res["ok"], res)
        self.assertGreaterEqual(mock_chown.call_count, 7)
        for call in mock_chown.call_args_list:
            self.assertEqual(call.args[1:], (0, 0))

    def test_failure_mode_1_html_served_on_port_8099_leaves_live_untouched(self):
        before = self._snapshot_live()
        # Case A: stale adb reverse 8099->8400 returns DECK HTML for manifest.json
        routes_html_manifest = {"/manifest.json": VALID_HTML_V1}
        with _MockReleaseServer(routes_html_manifest) as srv:
            res = self._run_selfpull(srv.base_url)
        self.assertFalse(res["ok"])
        self.assertIn("manifest.json", res["errors"])
        self.assertEqual(self._snapshot_live(), before)

        # Case B: manifest is valid JSON, but a .py endpoint returns HTML (matching manifest)
        v2 = _make_release_payloads("v2")
        v2["deck_server.py"] = VALID_HTML_V1
        routes_html_py = {"/manifest.json": _build_manifest_bytes(v2)}
        for rel, data in v2.items():
            routes_html_py["/" + rel] = data
        with _MockReleaseServer(routes_html_py) as srv:
            res = self._run_selfpull(srv.base_url)
        self.assertFalse(res["ok"])
        self.assertIn("deck_server.py", res["errors"])
        self.assertIn("HTML", res["errors"]["deck_server.py"])
        self.assertEqual(self._snapshot_live(), before)

    def test_failure_mode_2_zero_byte_payload_rejected_leaves_live_untouched(self):
        before = self._snapshot_live()
        v2 = _make_release_payloads("v2")
        routes = {"/manifest.json": _build_manifest_bytes(v2)}
        for rel, data in v2.items():
            routes["/" + rel] = b"" if rel == "rf_collector.py" else data

        with _MockReleaseServer(routes) as srv:
            res = self._run_selfpull(srv.base_url)

        self.assertFalse(res["ok"])
        self.assertIn("rf_collector.py", res["errors"])
        self.assertIn("empty", res["errors"]["rf_collector.py"].lower())
        self.assertEqual(self._snapshot_live(), before)

    def test_failure_mode_3_truncated_payload_rejected_leaves_live_untouched(self):
        before = self._snapshot_live()
        v2 = _make_release_payloads("v2")
        routes = {"/manifest.json": _build_manifest_bytes(v2)}
        for rel, data in v2.items():
            routes["/" + rel] = data[: max(1, len(data) // 2)] if rel == "usb_pull.py" else data

        with _MockReleaseServer(routes) as srv:
            res = self._run_selfpull(srv.base_url)

        self.assertFalse(res["ok"])
        self.assertIn("usb_pull.py", res["errors"])
        self.assertIn("size mismatch", res["errors"]["usb_pull.py"])
        self.assertEqual(self._snapshot_live(), before)

    def test_failure_mode_4_connection_refused_returns_ok_false_leaves_live_untouched(self):
        before = self._snapshot_live()
        # Allocate and immediately close a local port so connection is refused.
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        unused_port = sock.getsockname()[1]
        sock.close()

        res = self._run_selfpull(f"http://127.0.0.1:{unused_port}")

        self.assertFalse(res["ok"])
        self.assertIn("manifest.json", res["errors"])
        self.assertEqual(self._snapshot_live(), before)

    def test_syntax_invalid_python_rejected_in_staging_leaves_live_untouched(self):
        before = self._snapshot_live()
        v2 = _make_release_payloads("v2")
        v2["lte/lte_watch.py"] = b"def broken(:\n    pass\n"
        routes = {"/manifest.json": _build_manifest_bytes(v2)}
        for rel, data in v2.items():
            routes["/" + rel] = data

        with _MockReleaseServer(routes) as srv:
            res = self._run_selfpull(srv.base_url)

        self.assertFalse(res["ok"])
        self.assertIn("lte/lte_watch.py", res["errors"])
        self.assertIn("syntax", res["errors"]["lte/lte_watch.py"].lower())
        self.assertEqual(self._snapshot_live(), before)

    def test_truncated_or_invalid_html_rejected_in_staging_leaves_live_untouched(self):
        before = self._snapshot_live()
        v2 = _make_release_payloads("v2")
        v2["index.html"] = b"<!DOCTYPE html><html><body><div>truncated without closing tags"
        routes = {"/manifest.json": _build_manifest_bytes(v2)}
        for rel, data in v2.items():
            routes["/" + rel] = data

        with _MockReleaseServer(routes) as srv:
            res = self._run_selfpull(srv.base_url)

        self.assertFalse(res["ok"])
        self.assertIn("index.html", res["errors"])
        self.assertEqual(self._snapshot_live(), before)

    def test_real_deck_index_html_passes_staged_html_validation(self):
        with open(os.path.join(DECK_DIR, "index.html"), "rb") as fh:
            real_html = fh.read()
        self.assertIsNone(deck_server._validate_staged_html("index.html", real_html))

    def test_manifest_rejects_traversal_and_unallowlisted_paths(self):
        before = self._snapshot_live()
        v2 = _make_release_payloads("v2")

        bad_cases = [
            ("../evil.py", b"print('x')\n"),
            ("/etc/passwd", b"root:x:0:0\n"),
            ("extra_unlisted.py", b"print('x')\n"),
            ("lte/../deck_server.py", b"print('x')\n"),
        ]
        for bad_path, bad_bytes in bad_cases:
            manifest = json.loads(_build_manifest_bytes(v2).decode("utf-8"))
            manifest["files"][bad_path] = {
                "size": len(bad_bytes),
                "sha256": hashlib.sha256(bad_bytes).hexdigest(),
            }
            routes = {"/manifest.json": json.dumps(manifest).encode("utf-8")}
            with _MockReleaseServer(routes) as srv:
                res = self._run_selfpull(srv.base_url)
            self.assertFalse(res["ok"], f"expected rejection for {bad_path}")
            self.assertIn(bad_path, res["errors"])
            self.assertEqual(self._snapshot_live(), before)

    def test_commit_os_error_rolls_back_all_previously_replaced_files(self):
        before = self._snapshot_live()
        v2 = _make_release_payloads("v2")
        routes = {"/manifest.json": _build_manifest_bytes(v2)}
        for rel, data in v2.items():
            routes["/" + rel] = data

        real_replace = os.replace
        replace_calls = {"n": 0}

        def flaky_replace(src, dst):
            replace_calls["n"] += 1
            # Fail on the 4th live commit (after 3 files were replaced), while allowing rollbacks.
            if replace_calls["n"] == 4:
                raise OSError("simulated EIO during atomic commit")
            return real_replace(src, dst)

        with _MockReleaseServer(routes) as srv, \
             mock.patch.object(deck_server.os, "replace", side_effect=flaky_replace):
            res = self._run_selfpull(srv.base_url)

        self.assertFalse(res["ok"])
        self.assertEqual(len(res.get("rolled_back", [])), 3)
        # All live file contents AND index.html mtime must match pre-pull state.
        after = self._snapshot_live()
        for rel in deck_server.SELFPULL_ALLOWED_FILES:
            self.assertEqual(after[rel][0], before[rel][0], f"{rel} content was not rolled back")
        self.assertEqual(after["index.html"][1], before["index.html"][1])

    def test_symlink_target_is_refused_before_any_live_write(self):
        before_target = os.path.join(self.tmpdir, "outside.py")
        with open(before_target, "wb") as fh:
            fh.write(b"# untouched\n")
        live_rf = os.path.join(self.tmpdir, "rf_watchdog.py")
        os.unlink(live_rf)
        os.symlink(before_target, live_rf)

        v2 = _make_release_payloads("v2")
        routes = {"/manifest.json": _build_manifest_bytes(v2)}
        for rel, data in v2.items():
            routes["/" + rel] = data

        with _MockReleaseServer(routes) as srv:
            res = self._run_selfpull(srv.base_url)

        self.assertFalse(res["ok"])
        self.assertIn("rf_watchdog.py", res["errors"])
        self.assertIn("symlink", res["errors"]["rf_watchdog.py"])
        with open(before_target, "rb") as fh:
            self.assertEqual(fh.read(), b"# untouched\n")

    def test_serve_selfpull_end_to_end(self):
        src_dir = tempfile.mkdtemp(prefix="ghost_deck_selfpull_src_")
        try:
            v2 = _make_release_payloads("v2")
            for rel, data in v2.items():
                fp = os.path.join(src_dir, rel)
                os.makedirs(os.path.dirname(fp), exist_ok=True)
                with open(fp, "wb") as fh:
                    fh.write(data)

            srv = ThreadingHTTPServer(("127.0.0.1", 0), serve_selfpull.make_selfpull_handler(src_dir))
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                res = self._run_selfpull(f"http://127.0.0.1:{port}")
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=3)

            self.assertTrue(res["ok"], res)
            for rel, expected in v2.items():
                with open(os.path.join(self.tmpdir, rel), "rb") as fh:
                    self.assertEqual(fh.read(), expected)
            self.assertFalse(os.path.exists(os.path.join(self.tmpdir, "lte_watch.py")))
        finally:
            shutil.rmtree(src_dir, ignore_errors=True)

    def test_deck_watchdog_targets_canonical_lte_watch(self):
        with open(os.path.join(DECK_DIR, "deck_watchdog.sh"), "r", encoding="utf-8") as fh:
            src = fh.read()
        self.assertIn("lte/lte_watch", src)
        self.assertNotIn("$DECK/lte_watch.py", src)


class TestPullCodeUiConfirmation(unittest.TestCase):
    def test_pull_code_button_warning_confirm_and_error_toast(self):
        with open(os.path.join(DECK_DIR, "index.html"), "r", encoding="utf-8") as fh:
            html_src = fh.read()

        start = html_src.index("var ACTS=[")
        end = html_src.index("function renderFoot(", start)
        block = html_src[start:end]

        node_script = (
            """
var elements = {};
function makeEl(id) {
  var classes = {};
  var attrs = {};
  var el = {
    id: id,
    innerHTML: "",
    textContent: "",
    childNodes: [],
    style: {},
    onclick: null,
    classList: {
      add: function(c) { classes[c] = true; },
      remove: function(c) { delete classes[c]; },
      contains: function(c) { return !!classes[c]; }
    },
    setAttribute: function(k, v) { attrs[k] = String(v); },
    getAttribute: function(k) { return attrs[k] || null; },
    removeAttribute: function(k) { delete attrs[k]; },
    querySelector: function() { return null; }
  };
  elements[id] = el;
  return el;
}
function $(id) { return elements[id] || null; }
makeEl("actGrid");
makeEl("btnExport");
makeEl("toast");

var confirmCalls = [];
var confirmResult = false;
var window = {
  confirm: function(msg) {
    confirmCalls.push(String(msg));
    return confirmResult;
  }
};

var fetchCalls = [];
var fetchQueue = [];
function fetch(url, opts) {
  fetchCalls.push({ url: url, body: opts && opts.body ? JSON.parse(opts.body) : null });
  var spec = fetchQueue.shift();
  return Promise.resolve({
    ok: spec.httpOk,
    status: spec.status,
    json: function() { return Promise.resolve(spec.body); }
  });
}
function drawACTLog() {}
"""
            + block
            + """
renderActs();
var htmlOut = $("actGrid").innerHTML;

// 1. Dismiss confirm -> must NOT fetch /api/action
confirmResult = false;
act("selfpull", "PULL CODE");
var fetchesAfterCancel = fetchCalls.length;

// 2. Accept confirm + server returns ok: false -> error toast
confirmResult = true;
fetchQueue.push({ httpOk: true, status: 200, body: { ok: false, err: "manifest invalid", errors: { "manifest.json": "received HTML" } } });
act("selfpull", "PULL CODE");

setTimeout(function() {
  var errToastText = $("toast").textContent;
  var errToastClass = $("toast").classList.contains("err");

  // 3. Accept confirm + server returns ok: true -> success toast
  fetchQueue.push({ httpOk: true, status: 200, body: { ok: true, msg: "updated 7 files" } });
  act("selfpull", "PULL CODE");

  setTimeout(function() {
    var okToastText = $("toast").textContent;
    var okToastClass = $("toast").classList.contains("err");
    console.log(JSON.stringify({
      htmlOut: htmlOut,
      confirmCalls: confirmCalls,
      fetchesAfterCancel: fetchesAfterCancel,
      fetchCalls: fetchCalls,
      errToastText: errToastText,
      errToastClass: errToastClass,
      okToastText: okToastText,
      okToastClass: okToastClass
    }));
  }, 20);
}, 20);
"""
        )

        proc = subprocess.run(
            ["node", "-e", node_script],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout.strip())

        self.assertIn('class="btn warn" data-a="selfpull" data-label="PULL CODE">PULL CODE</span>', data["htmlOut"])
        self.assertIn("overwrite live deck code from i9 host", data["htmlOut"])
        self.assertNotIn("SELF-PULL", data["htmlOut"])
        self.assertEqual(data["fetchesAfterCancel"], 0)
        self.assertEqual(len(data["confirmCalls"]), 3)
        self.assertEqual(len(data["fetchCalls"]), 2)
        self.assertEqual(data["fetchCalls"][0]["body"], {"action": "selfpull"})
        self.assertIn("PULL CODE: ERR manifest invalid", data["errToastText"])
        self.assertTrue(data["errToastClass"])
        self.assertEqual(data["okToastText"], "PULL CODE: updated 7 files")
        self.assertFalse(data["okToastClass"])


if __name__ == "__main__":
    unittest.main()
