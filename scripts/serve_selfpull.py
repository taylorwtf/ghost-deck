#!/usr/bin/env python3
"""Host-side HTTP server for manifest-verified Ghost Deck self-pull.

Serves ``/manifest.json`` (listing each allowlisted target path, byte length,
and SHA-256 hex digest) and the seven allowlisted files from ``deck/`` on
``127.0.0.1:8099`` (forwarded to the tablet via ``adb reverse tcp:8099 tcp:8099``).
"""

import argparse
import hashlib
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DECK_DIR = os.path.join(REPO_ROOT, "deck")

ALLOWED_FILES = (
    "lte_decode.py",
    "deck_server.py",
    "usb_pull.py",
    "rf_collector.py",
    "rf_watchdog.py",
    "lte/lte_watch.py",
    "index.html",
)
ALLOWED_SET = frozenset(ALLOWED_FILES)
PATH_ALIASES = {
    "lte_watch.py": "lte/lte_watch.py",
}


def build_manifest(deck_dir, files=ALLOWED_FILES):
    """Build manifest dict with target path, byte length, and SHA-256 hex digest."""
    entries = {}
    for rel_path in files:
        full_path = os.path.join(deck_dir, rel_path)
        with open(full_path, "rb") as fh:
            data = fh.read()
        entries[rel_path] = {
            "size": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    return {"version": 1, "files": entries}


def make_selfpull_handler(deck_dir):
    deck_root = os.path.abspath(deck_dir)

    class SelfpullHandler(BaseHTTPRequestHandler):
        def _send_bytes(self, status, body, content_type):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            rel = self.path.split("?", 1)[0].lstrip("/")
            if rel == "manifest.json":
                try:
                    manifest = build_manifest(deck_root)
                except OSError as exc:
                    body = json.dumps({"ok": False, "err": str(exc)}).encode("utf-8")
                    self._send_bytes(500, body, "application/json")
                    return
                body = json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8")
                self._send_bytes(200, body, "application/json")
                return

            canonical = PATH_ALIASES.get(rel, rel)
            if canonical not in ALLOWED_SET:
                self._send_bytes(404, b"not found\n", "text/plain")
                return

            full_path = os.path.join(deck_root, canonical)
            try:
                with open(full_path, "rb") as fh:
                    data = fh.read()
            except OSError:
                self._send_bytes(404, b"not found\n", "text/plain")
                return

            ctype = "text/html; charset=utf-8" if canonical.endswith(".html") else "text/x-python; charset=utf-8"
            self._send_bytes(200, data, ctype)

        def log_message(self, format, *args):
            sys.stderr.write("[serve_selfpull] %s\n" % (format % args))

    return SelfpullHandler


def main(argv=None):
    ap = argparse.ArgumentParser(description="Serve manifest-verified Ghost Deck self-pull files")
    ap.add_argument("--deck-dir", default=DEFAULT_DECK_DIR, help="Path to deck/ directory")
    ap.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    ap.add_argument("--port", type=int, default=8099, help="Bind port (default: 8099)")
    ap.add_argument(
        "--print-manifest",
        action="store_true",
        help="Print manifest.json to stdout and exit without starting the HTTP server",
    )
    args = ap.parse_args(argv)

    if args.print_manifest:
        print(json.dumps(build_manifest(args.deck_dir), sort_keys=True, indent=2))
        return 0

    srv = ThreadingHTTPServer((args.host, args.port), make_selfpull_handler(args.deck_dir))
    sys.stderr.write(
        "[serve_selfpull] serving %s on http://%s:%d/manifest.json\n"
        % (os.path.abspath(args.deck_dir), args.host, args.port)
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
