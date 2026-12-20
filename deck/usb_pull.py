"""Authenticated, bounded USB capture puller for Ghost Deck.

Pulls `.pcap` and `.dlf` capture files from the companion host HTTP server
(`http://127.0.0.1:8099/` over `adb reverse tcp:8099`) into
`/root/deck/lte/usb_ring`.

Authentication protocol (mutual shared-token auth):
- Shared secret token is loaded from `USB_PULL_TOKEN` env var or the root-only
  file `TOKEN_FILE` (`/data/adb/edge-core/usb_pull_token`, mode 0600/0400).
  Fails closed when missing or untrusted.
- Each request sends:
    X-USB-Pull-Nonce: <32-char hex random nonce>
    X-USB-Pull-Auth:  HMAC-SHA256(token, "REQ:<path>:<nonce>")
  The raw token is never transmitted on the wire, preventing a rogue local
  listener on 127.0.0.1:8099 from learning the secret.
- Each response must present either:
    X-USB-Pull-Auth:  HMAC-SHA256(token, "RESP:<path>:<nonce>")  (preferred)
  or:
    X-USB-Pull-Token: <token>
  verified in constant time before any response body is read.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import struct
import sys
import threading
import time
import urllib.parse
import urllib.request

_DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if _DECK_DIR not in sys.path:
    sys.path.insert(0, _DECK_DIR)
from state_io import atomic_update_json

BASE = os.environ.get("USB_PULL_BASE", "http://127.0.0.1:8099/")
OUT = os.environ.get("USB_PULL_OUT", "/root/deck/lte/usb_ring")
_DEFAULT_STATE = os.environ.get(
    "USB_PULL_STATE_FILE", "/data/adb/edge-core/usb_pull_state.json"
)
STATE = _DEFAULT_STATE
STATE_FILE = _DEFAULT_STATE
TOKEN_FILE = os.environ.get(
    "USB_PULL_TOKEN_FILE", "/data/adb/edge-core/usb_pull_token"
)

CAP = 250 * 1024 * 1024
MAX_LISTING_BYTES = 256 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
MAX_FILES_PER_SYNC = 64
MAX_TOKEN_BYTES = 4096
MAX_EVICTED = 2000

HEADER_NONCE = "X-USB-Pull-Nonce"
HEADER_AUTH = "X-USB-Pull-Auth"
HEADER_TOKEN = "X-USB-Pull-Token"

_HREF_RE = re.compile(r'href="([^"/]+?)"')
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.(?:pcap|dlf)$")

_PCAP_MAGICS = frozenset(
    (
        b"\xd4\xc3\xb2\xa1",  # little-endian microsecond
        b"\xa1\xb2\xc3\xd4",  # big-endian microsecond
        b"\x4d\x3c\xb2\xa1",  # little-endian nanosecond
        b"\xa1\xb2\x3c\x4d",  # big-endian nanosecond
    )
)
_PCAPNG_MAGIC = b"\x0a\x0d\x0d\x0a"
_MIN_PCAP_BYTES = 24
_MIN_PCAPNG_BYTES = 28
_MIN_DLF_BYTES = 12
_HTML_PREFIXES = (
    b"<!doctype",
    b"<html",
    b"<head",
    b"<body",
    b"<script",
    b"<title",
    b"<?xml",
    b"<!--",
)
_SYNC_LOCK = threading.Lock()


def _looks_like_html(data):
    if not data:
        return False
    stripped = data.lstrip(b" \t\r\n\x0c").lower()
    return any(stripped.startswith(prefix) for prefix in _HTML_PREFIXES)


def _state_path():
    if STATE_FILE != _DEFAULT_STATE:
        return STATE_FILE
    return STATE


def _ring_files(out_dir=None):
    target_dir = OUT if out_dir is None else out_dir
    if not os.path.isdir(target_dir):
        return []
    return [x for x in os.listdir(target_dir) if not x.endswith(".part")]


def _load_evicted():
    state_path = _state_path()
    if not state_path:
        return []
    try:
        with open(state_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("evicted"), list):
            return [x for x in data["evicted"] if isinstance(x, str)][-MAX_EVICTED:]
    except Exception:
        pass
    return []


def _compute_hmac(token, direction, path, nonce):
    msg = f"{direction}:{path}:{nonce}".encode("utf-8")
    return hmac.new(token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _validate_token_parent_dir(path, require_root_owner):
    parent_dir = os.path.dirname(os.path.abspath(path))
    parent_st = os.lstat(parent_dir)
    if stat.S_ISLNK(parent_st.st_mode) or not stat.S_ISDIR(parent_st.st_mode):
        raise PermissionError(
            f"Refusing token with non-directory or symlink parent: {parent_dir}"
        )
    if (parent_st.st_mode & 0o022) != 0:
        raise PermissionError(
            f"Refusing token in group/world-writable directory: {parent_dir}"
        )
    if require_root_owner and parent_st.st_uid != 0:
        raise PermissionError(
            f"Refusing token in non-root-owned directory: {parent_dir}"
        )


def _read_trusted_token_file(path, require_root_owner=None):
    path_str = os.fspath(path)
    if not path_str:
        return None
    if require_root_owner is None:
        require_root_owner = os.geteuid() == 0

    _validate_token_parent_dir(path_str, require_root_owner)

    flags = os.O_RDONLY | os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC

    fd = os.open(path_str, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(f"Refusing non-regular token file: {path_str}")
        if require_root_owner and st.st_uid != 0:
            raise PermissionError(f"Refusing non-root-owned token file: {path_str}")
        if (st.st_mode & 0o077) != 0:
            raise PermissionError(
                f"Refusing group/world-accessible token file: {path_str}"
            )
        if st.st_size > MAX_TOKEN_BYTES:
            raise ValueError(f"Refusing oversized token file: {path_str}")

        chunks = []
        total = 0
        limit = MAX_TOKEN_BYTES + 1
        while total < limit:
            chunk = os.read(fd, min(4096, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > MAX_TOKEN_BYTES:
            raise ValueError(f"Refusing oversized token stream: {path_str}")
        tok = b"".join(chunks).decode("utf-8").strip()
        return tok or None
    finally:
        os.close(fd)


def load_token(token_file=None, require_root_owner=None):
    """Load shared secret token from USB_PULL_TOKEN env var or root-only token file.

    Fails closed (returns None) if missing, empty, symlinked, or overly permissive.
    """
    env_tok = os.environ.get("USB_PULL_TOKEN", "").strip()
    if env_tok:
        return env_tok
    tf = token_file if token_file is not None else TOKEN_FILE
    if not tf:
        return None
    try:
        return _read_trusted_token_file(tf, require_root_owner=require_root_owner)
    except Exception:
        return None


def _verify_server_auth(headers, token, path, nonce):
    if headers is None or not token:
        return False
    srv_auth = headers.get(HEADER_AUTH)
    if isinstance(srv_auth, str) and srv_auth.strip():
        expected = _compute_hmac(token, "RESP", path, nonce)
        return hmac.compare_digest(srv_auth.strip().lower(), expected.lower())
    srv_tok = headers.get(HEADER_TOKEN)
    if isinstance(srv_tok, str) and srv_tok.strip():
        return hmac.compare_digest(srv_tok.strip(), token)
    return False


def _parse_content_length(headers):
    if headers is None:
        return None
    raw = headers.get("Content-Length")
    if raw is None:
        return None
    raw_str = str(raw).strip()
    if not raw_str:
        return None
    try:
        val = int(raw_str)
    except ValueError as exc:
        raise ValueError(f"Invalid Content-Length header: {raw!r}") from exc
    if val < 0:
        raise ValueError(f"Negative Content-Length header: {val}")
    return val


def _build_url(filename=""):
    base = BASE.rstrip("/") + "/"
    if not filename:
        return base
    return urllib.parse.urljoin(base, filename)


def _open_authenticated(url, token, timeout):
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path or "/"
    nonce = secrets.token_hex(16)
    req_mac = _compute_hmac(token, "REQ", path, nonce)
    req = urllib.request.Request(
        url,
        headers={
            HEADER_NONCE: nonce,
            HEADER_AUTH: req_mac,
        },
        method="GET",
    )
    resp = urllib.request.urlopen(req, timeout=timeout)
    try:
        resp_url = resp.geturl() if hasattr(resp, "geturl") else url
        if resp_url:
            resp_parsed = urllib.parse.urlsplit(resp_url)
            if (resp_parsed.scheme, resp_parsed.netloc) != (
                parsed.scheme,
                parsed.netloc,
            ):
                raise PermissionError("Refusing cross-origin redirect")
        if not _verify_server_auth(resp.headers, token, path, nonce):
            raise PermissionError("Server failed USB pull authentication")
        return resp
    except Exception:
        resp.close()
        raise


def _read_bounded(resp, max_bytes, chunk_size=CHUNK_SIZE):
    cl = _parse_content_length(resp.headers)
    if cl is not None and cl > max_bytes:
        raise ValueError(f"Response Content-Length {cl} exceeds limit {max_bytes}")

    chunks = []
    total = 0
    step = max(1, int(chunk_size))
    while True:
        to_read = min(step, max_bytes - total + 1)
        chunk = resp.read(to_read)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Response body exceeds limit {max_bytes}")
        chunks.append(chunk)
    return b"".join(chunks)


def _is_safe_capture_name(name):
    if not name or name.startswith(".") or ".." in name:
        return False
    if os.path.basename(name) != name:
        return False
    return bool(_SAFE_FILENAME_RE.match(name))


def validate_capture_file(path, filename):
    """Validate basic magic bytes / framing for `.pcap` and `.dlf` captures."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    size = st.st_size
    if size <= 0:
        return False
    with open(path, "rb") as fh:
        head = fh.read(64)
    if not head or _looks_like_html(head):
        return False
    if filename.endswith(".pcap"):
        if size < _MIN_PCAP_BYTES:
            return False
        magic = head[:4]
        if magic in _PCAP_MAGICS:
            return True
        if magic == _PCAPNG_MAGIC and size >= _MIN_PCAPNG_BYTES:
            return True
        return False
    if filename.endswith(".dlf"):
        if size < _MIN_DLF_BYTES or len(head) < _MIN_DLF_BYTES:
            return False
        ln, log_code, _qc_time = struct.unpack("<HHQ", head[:_MIN_DLF_BYTES])
        if ln < _MIN_DLF_BYTES or ln > 65535 or ln > size:
            return False
        if log_code == 0:
            return False
        return True
    return False


def enforce_cap(out_dir=None, cap=None, reserve=0, evicted_out=None):
    """Evict oldest capture files so retained bytes + reserve <= cap.

    Unlinked file sizes are not counted against remaining files.
    Returns (kept_bytes, fits_within_cap).
    """
    target_dir = OUT if out_dir is None else out_dir
    budget = CAP if cap is None else cap
    if reserve < 0 or reserve > budget:
        return 0, False
    limit = budget - reserve

    entries = []
    try:
        names = os.listdir(target_dir)
    except OSError:
        return 0, False

    for name in names:
        if name.endswith(".part"):
            continue
        full = os.path.join(target_dir, name)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        entries.append((st.st_mtime, name, full, st.st_size))

    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)

    kept = 0
    for _mtime, name, full, sz in entries:
        if kept + sz > limit:
            try:
                os.unlink(full)
                if evicted_out is not None:
                    evicted_out.append(name)
            except OSError:
                kept += sz
        else:
            kept += sz

    return kept, (kept + reserve <= budget)


def _listing_with_error(token=None):
    tok = token if token is not None else load_token()
    if not tok:
        return None, "auth_unconfigured"
    url = _build_url("")
    try:
        with _open_authenticated(url, tok, timeout=8) as resp:
            raw = _read_bounded(resp, MAX_LISTING_BYTES, chunk_size=CHUNK_SIZE)
        html = raw.decode("utf-8", errors="replace")
        seen = set()
        files = []
        for candidate in _HREF_RE.findall(html):
            if not _is_safe_capture_name(candidate):
                continue
            if candidate in seen:
                continue
            seen.add(candidate)
            files.append(candidate)
            if len(files) >= MAX_FILES_PER_SYNC:
                break
        return files, None
    except Exception as exc:
        return None, str(exc)


def listing(token=None):
    files, _err = _listing_with_error(token=token)
    return files


def _download_file(filename, tmp_path, token, max_bytes):
    url = _build_url(filename)
    with _open_authenticated(url, token, timeout=60) as resp:
        ct = (
            (resp.headers.get("Content-Type") or "").strip().lower()
            if resp.headers is not None
            else ""
        )
        if ct.startswith("text/html"):
            raise ValueError(
                f"Capture {filename} returned HTML Content-Type ({ct})"
            )
        cl = _parse_content_length(resp.headers)
        if cl is not None and cl > max_bytes:
            raise ValueError(
                f"Capture {filename} Content-Length {cl} exceeds limit {max_bytes}"
            )
        written = 0
        step = max(1, int(CHUNK_SIZE))
        with open(tmp_path, "wb") as fh:
            while True:
                to_read = min(step, max_bytes - written + 1)
                chunk = resp.read(to_read)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise ValueError(
                        f"Capture {filename} stream exceeds limit {max_bytes}"
                    )
                fh.write(chunk)
            fh.flush()
            os.fsync(fh.fileno())
    if written <= 0:
        raise ValueError(f"Capture {filename} returned empty response")
    return written


def _record_evicted(names, evicted, evicted_set):
    for name in names:
        if name not in evicted_set:
            evicted.append(name)
            evicted_set.add(name)


def _update_state_channel_down():
    state_path = _state_path()
    if not state_path:
        return

    def _mark_down(prev):
        prev = prev if isinstance(prev, dict) else {}
        evicted = (
            prev.get("evicted") if isinstance(prev.get("evicted"), list) else []
        )
        evicted = [x for x in evicted if isinstance(x, str)][-MAX_EVICTED:]
        return {
            "ts": time.strftime("%FT%T%z"),
            "status": "channel_down",
            "pulled": 0,
            "files": len(_ring_files()),
            "evicted": evicted,
        }

    try:
        atomic_update_json(state_path, _mark_down, default=dict)
    except OSError:
        pass


def _update_state_ok(pulled, evicted):
    state_path = _state_path()
    if not state_path:
        return
    bounded_evicted = evicted[-MAX_EVICTED:]

    def _mark_ok(_prev):
        return {
            "ts": time.strftime("%FT%T%z"),
            "status": "ok",
            "pulled": pulled,
            "files": len(_ring_files()),
            "evicted": bounded_evicted,
        }

    try:
        atomic_update_json(state_path, _mark_ok, default=dict)
    except OSError:
        pass


def sync_detailed():
    """Run one capture sync pass and return a structured result dict."""
    with _SYNC_LOCK:
        token = load_token()
        if not token:
            return {
                "ok": False,
                "status": "auth_unconfigured",
                "pulled": 0,
                "files": len(_ring_files()),
                "rejected": [],
                "err": "USB pull auth token not configured",
            }

        os.makedirs(OUT, exist_ok=True)
        files, list_err = _listing_with_error(token=token)
        if files is None:
            _update_state_channel_down()
            detail = f": {list_err}" if list_err else ""
            return {
                "ok": False,
                "status": "channel_down",
                "pulled": 0,
                "files": len(_ring_files()),
                "rejected": [],
                "err": f"port 8099 channel down or returned invalid data{detail}",
            }

        evicted = _load_evicted()
        evicted_set = set(evicted)
        effective_max = min(MAX_FILE_BYTES, CAP)
        got = 0
        rejected = []

        for fname in files[:MAX_FILES_PER_SYNC]:
            if not _is_safe_capture_name(fname):
                continue
            if fname in evicted_set:
                continue
            dst = os.path.join(OUT, fname)
            if os.path.exists(dst):
                continue
            if effective_max <= 0:
                continue
            tmp = os.path.join(
                OUT, "%s.%d.%d.part" % (fname, os.getpid(), threading.get_ident())
            )
            try:
                written = _download_file(fname, tmp, token, effective_max)
                if not validate_capture_file(tmp, fname):
                    raise ValueError(f"Invalid capture payload for {fname}")
                newly_evicted = []
                _kept, fits = enforce_cap(
                    OUT, CAP, reserve=written, evicted_out=newly_evicted
                )
                _record_evicted(newly_evicted, evicted, evicted_set)
                if not fits:
                    raise ValueError(f"Insufficient ring capacity for {fname}")
                os.replace(tmp, dst)
                got += 1
            except Exception as exc:
                rejected.append({"file": fname, "err": str(exc)[:160]})
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

        newly_evicted = []
        enforce_cap(OUT, CAP, reserve=0, evicted_out=newly_evicted)
        _record_evicted(newly_evicted, evicted, evicted_set)
        _update_state_ok(got, evicted)
        total_files = len(_ring_files())

        if rejected and got == 0:
            first = rejected[0]
            return {
                "ok": False,
                "status": "invalid_payload",
                "pulled": 0,
                "files": total_files,
                "rejected": rejected,
                "err": (
                    f"port 8099 returned invalid data "
                    f"({len(rejected)} rejected; {first['file']}: {first['err']})"
                ),
            }

        noun = "capture" if got == 1 else "captures"
        msg = f"pulled {got} {noun} ({total_files} in ring)"
        if rejected:
            msg += f", {len(rejected)} rejected"
        return {
            "ok": True,
            "status": "ok",
            "pulled": got,
            "files": total_files,
            "rejected": rejected,
            "msg": msg,
        }


def sync():
    res = sync_detailed()
    if res["status"] in ("auth_unconfigured", "channel_down"):
        return res["status"]
    return res["pulled"]


def main():
    os.makedirs(OUT, exist_ok=True)
    while True:
        sync()
        time.sleep(45)


if __name__ == "__main__":
    main()
