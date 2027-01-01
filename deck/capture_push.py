#!/usr/bin/env python3
"""Lightweight authenticated push capture uploader for Ghost Deck peers (i9 & Scout).

Streams completed `.dlf` and `.pcap` capture segments to Ghost Deck's
`POST /api/ring/upload` broker in 64 KiB chunks with per-node HMAC-SHA256
authentication and clean retry/backoff on transient network failures.

Zero external dependencies (Python 3 standard library only), portable across
Windows (i9 companion host) and Linux/Android chroot (Scout).
"""

import argparse
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import secrets
import sys
import time
import urllib.parse

LOGGER = logging.getLogger("capture_push")

HEADER_NODE = "X-Capture-Node"
HEADER_FILENAME = "X-Capture-Filename"
HEADER_NONCE = "X-Capture-Nonce"
HEADER_AUTH = "X-Capture-Auth"

CHUNK_SIZE = 64 * 1024
DEFAULT_TIMEOUT = 60.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BACKOFF = 1.5
CAPTURE_EXTS = (".pcap", ".dlf")
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.(?:pcap|dlf)$")
_TRANSIENT_HTTP_CODES = frozenset((408, 429, 500, 502, 503, 504))


def compute_upload_signature(secret, node_id, filename, nonce):
    """Compute HMAC-SHA256 hex digest matching deck_server.compute_capture_upload_hmac."""
    msg = f"UPLOAD:{node_id}:{filename}:{nonce}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _is_safe_filename(name):
    if not name or name.startswith(".") or ".." in name:
        return False
    if os.path.basename(name) != name:
        return False
    return bool(_SAFE_FILENAME_RE.match(name))


def _upload_once(filepath, parsed_url, node_id, secret, filename, timeout, chunk_size):
    size = os.path.getsize(filepath)
    if size <= 0:
        raise ValueError(f"Refusing to upload empty capture file: {filepath}")

    nonce = secrets.token_hex(16)
    sig = compute_upload_signature(secret, node_id, filename, nonce)

    host = parsed_url.hostname
    if not host:
        raise ValueError(f"Invalid upload URL (missing host): {parsed_url.geturl()}")
    scheme = (parsed_url.scheme or "http").lower()
    if scheme == "https":
        port = parsed_url.port or 443
        conn = http.client.HTTPSConnection(host, port, timeout=timeout)
    elif scheme == "http":
        port = parsed_url.port or 80
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    else:
        raise ValueError(f"Unsupported URL scheme: {scheme!r}")

    req_path = parsed_url.path or "/api/ring/upload"
    if parsed_url.query:
        req_path = f"{req_path}?{parsed_url.query}"

    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Length": str(size),
        HEADER_NODE: node_id,
        HEADER_FILENAME: filename,
        HEADER_NONCE: nonce,
        HEADER_AUTH: sig,
    }

    try:
        conn.putrequest("POST", req_path)
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.endheaders()

        sent = 0
        with open(filepath, "rb") as fh:
            while True:
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                conn.send(chunk)
                sent += len(chunk)
        if sent != size:
            raise OSError(f"File size changed during upload ({sent} != {size})")

        resp = conn.getresponse()
        raw_body = resp.read(65536)
        status = resp.status
        try:
            body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
        except ValueError:
            body = {"ok": False, "raw": raw_body.decode("utf-8", errors="replace")}
        return status, body
    finally:
        try:
            conn.close()
        except Exception:
            pass


def upload_capture_file(
    filepath,
    url,
    node_id,
    secret,
    filename=None,
    timeout=DEFAULT_TIMEOUT,
    max_retries=DEFAULT_MAX_RETRIES,
    retry_backoff=DEFAULT_RETRY_BACKOFF,
    chunk_size=CHUNK_SIZE,
    sleep_fn=time.sleep,
):
    """Stream-upload a capture file to Ghost Deck with exponential backoff retries.

    Retries on transient network/socket errors and 5xx/408/429 responses.
    Does NOT retry permanent 4xx errors (400/401/403/413).

    Returns ``(ok, status_code, response_dict)``.
    """
    fname = filename or os.path.basename(filepath)
    if not _is_safe_filename(fname):
        raise ValueError(f"Unsafe capture filename: {fname!r}")
    if not secret or not isinstance(secret, str):
        raise ValueError("Upload secret must be a non-empty string")
    parsed_url = urllib.parse.urlsplit(url)
    attempts = max(1, int(max_retries) + 1)
    step = max(1, int(chunk_size))

    last_status = 0
    last_body = {"ok": False, "err": "network_error"}

    for attempt in range(attempts):
        try:
            status, body = _upload_once(
                filepath=filepath,
                parsed_url=parsed_url,
                node_id=node_id,
                secret=secret,
                filename=fname,
                timeout=timeout,
                chunk_size=step,
            )
            last_status = status
            last_body = body
            if status in (200, 201) and isinstance(body, dict) and body.get("ok"):
                return True, status, body
            if status not in _TRANSIENT_HTTP_CODES:
                return False, status, body
        except (OSError, http.client.HTTPException) as exc:
            last_status = 0
            last_body = {"ok": False, "err": str(exc)}

        if attempt + 1 < attempts:
            delay = max(0.0, float(retry_backoff)) * (2 ** attempt)
            if delay > 0:
                sleep_fn(delay)

    return False, last_status, last_body


def _load_push_state(state_file):
    if not state_file:
        return {}
    try:
        with open(state_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_push_state(state_file, state):
    if not state_file:
        return
    parent = os.path.dirname(os.path.abspath(state_file))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = f"{state_file}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, state_file)


def push_directory(
    watch_dir,
    url,
    node_id,
    secret,
    state_file=None,
    min_age_s=0.0,
    timeout=DEFAULT_TIMEOUT,
    max_retries=DEFAULT_MAX_RETRIES,
    retry_backoff=DEFAULT_RETRY_BACKOFF,
    sleep_fn=time.sleep,
):
    """Scan watch_dir for completed .dlf/.pcap files and push any new ones."""
    state = _load_push_state(state_file)
    uploaded = state.get("uploaded")
    if not isinstance(uploaded, dict):
        uploaded = {}

    now = time.time()
    pushed = []
    failed = []
    try:
        names = sorted(os.listdir(watch_dir))
    except OSError as exc:
        return {"ok": False, "err": str(exc), "pushed": [], "failed": []}

    for name in names:
        if name.startswith(".") or name.endswith(".part") or not _is_safe_filename(name):
            continue
        fp = os.path.join(watch_dir, name)
        try:
            st = os.lstat(fp)
        except OSError:
            continue
        if st.st_size <= 0 or os.path.islink(fp):
            continue
        if min_age_s > 0 and (now - st.st_mtime) < min_age_s:
            continue
        sig_key = f"{st.st_size}:{int(st.st_mtime)}"
        if uploaded.get(name) == sig_key:
            continue

        ok, status, body = upload_capture_file(
            filepath=fp,
            url=url,
            node_id=node_id,
            secret=secret,
            filename=name,
            timeout=timeout,
            max_retries=max_retries,
            retry_backoff=retry_backoff,
            sleep_fn=sleep_fn,
        )
        if ok:
            uploaded[name] = sig_key
            pushed.append(name)
        else:
            failed.append({"filename": name, "status": status, "err": body.get("err") if isinstance(body, dict) else None})

    if state_file and pushed:
        # Keep bounded history of last 500 uploaded filenames
        if len(uploaded) > 500:
            for old_key in list(uploaded.keys())[:-500]:
                del uploaded[old_key]
        state["uploaded"] = uploaded
        state["updated_ts"] = time.time()
        _save_push_state(state_file, state)

    return {"ok": len(failed) == 0, "pushed": pushed, "failed": failed}


def _load_secret(args):
    if args.secret:
        return args.secret.strip()
    env_secret = os.environ.get("CAPTURE_UPLOAD_SECRET", "").strip()
    if env_secret:
        return env_secret
    if args.secret_file:
        with open(args.secret_file, "r", encoding="utf-8") as fh:
            return fh.read().strip()
    return ""


def main(argv=None):
    parser = argparse.ArgumentParser(description="Push DIAG captures (.dlf/.pcap) to Ghost Deck.")
    parser.add_argument("--url", required=True, help="Ghost Deck upload URL (e.g. http://192.168.43.1:8400/api/ring/upload)")
    parser.add_argument("--node", required=True, help="Capture node ID (e.g. i9 or scout)")
    parser.add_argument("--secret", help="Per-node shared secret (or use --secret-file / CAPTURE_UPLOAD_SECRET)")
    parser.add_argument("--secret-file", help="Path to file containing per-node shared secret")
    parser.add_argument("--file", help="Upload a single capture file")
    parser.add_argument("--dir", help="Upload completed capture files from directory")
    parser.add_argument("--state-file", help="Optional JSON state file tracking uploaded files")
    parser.add_argument("--min-age", type=float, default=2.0, help="Minimum file age in seconds before uploading from --dir")
    parser.add_argument("--watch", type=float, default=0.0, help="Poll interval in seconds for continuous --dir watching (0 = once)")
    parser.add_argument("--retries", type=int, default=DEFAULT_MAX_RETRIES, help="Max retries on transient failures")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="HTTP timeout in seconds")
    args = parser.parse_args(argv)

    secret = _load_secret(args)
    if not secret:
        print("Error: upload secret is required (--secret, --secret-file, or CAPTURE_UPLOAD_SECRET)", file=sys.stderr)
        return 2

    if args.file:
        ok, status, body = upload_capture_file(
            filepath=args.file,
            url=args.url,
            node_id=args.node,
            secret=secret,
            timeout=args.timeout,
            max_retries=args.retries,
        )
        print(json.dumps({"ok": ok, "status": status, "response": body}))
        return 0 if ok else 1

    if args.dir:
        while True:
            res = push_directory(
                watch_dir=args.dir,
                url=args.url,
                node_id=args.node,
                secret=secret,
                state_file=args.state_file,
                min_age_s=args.min_age,
                timeout=args.timeout,
                max_retries=args.retries,
            )
            print(json.dumps(res), flush=True)
            if args.watch <= 0:
                return 0 if res["ok"] else 1
            time.sleep(args.watch)

    parser.error("Either --file or --dir is required")
    return 2


if __name__ == "__main__":
    sys.exit(main())
