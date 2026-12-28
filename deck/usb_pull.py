"""Authenticated, bounded USB capture puller for Ghost Deck.

Pulls `.pcap` and `.dlf` capture files from the companion host HTTP server
(`http://127.0.0.1:8099/` over `adb reverse tcp:8099`) into
`/root/deck/lte/usb_ring`.

Authentication protocol (mutual shared-token auth):
- Shared secret token is loaded from `USB_PULL_TOKEN` env var or the root-only
  file `TOKEN_FILE` (`/data/adb/edge-core/usb-pull-auth/usb_pull_token`, mode 0600/0400).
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

import errno
import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import stat
import struct
import sys
import time
import urllib.parse
import urllib.request

LOGGER = logging.getLogger("usb_pull")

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
    "USB_PULL_TOKEN_FILE", "/data/adb/edge-core/usb-pull-auth/usb_pull_token"
)
LOCK = os.environ.get("USB_PULL_LOCK_FILE", "/root/deck/usb_pull.lock")

CAP = 250 * 1024 * 1024
MAX_LISTING_BYTES = 256 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
MAX_FILES_PER_SYNC = 64
MAX_TOKEN_BYTES = 4096
MAX_EVICTED = 2000
PART_STALE_SECONDS = 3600
MAX_ERROR_LEN = 256

HEADER_NONCE = "X-USB-Pull-Nonce"
HEADER_AUTH = "X-USB-Pull-Auth"
HEADER_TOKEN = "X-USB-Pull-Token"

EVICTION_SIG_VERSION = 1
_EVICTION_KEY_DOMAIN = b"ghost-deck:usb-eviction-key:v1"
_EVICTION_MSG_DOMAIN = "ghost-deck:usb-eviction-state"

_HREF_RE = re.compile(r'href="([^"/]+?)"')
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.(?:pcap|dlf)$")
_PART_PID_RE = re.compile(r"^.+\.([0-9]+)\.part$")

_PCAP_LE_MAGICS = frozenset(
    (
        b"\xd4\xc3\xb2\xa1",  # little-endian microsecond
        b"\x4d\x3c\xb2\xa1",  # little-endian nanosecond
    )
)
_PCAP_BE_MAGICS = frozenset(
    (
        b"\xa1\xb2\xc3\xd4",  # big-endian microsecond
        b"\xa1\xb2\x3c\x4d",  # big-endian nanosecond
    )
)
_PCAP_MAGICS = _PCAP_LE_MAGICS | _PCAP_BE_MAGICS
_PCAPNG_MAGIC = b"\x0a\x0d\x0d\x0a"
_PCAPNG_BOM_LE = b"\x4d\x3c\x2b\x1a"
_PCAPNG_BOM_BE = b"\x1a\x2b\x3c\x4d"
_MIN_PCAP_BYTES = 24
_PCAP_PKT_HDR_BYTES = 16
_MIN_PCAPNG_BYTES = 28
_MIN_PCAPNG_BLOCK_BYTES = 12
_MIN_DLF_BYTES = 12


def _state_path():
    if STATE_FILE != _DEFAULT_STATE:
        return STATE_FILE
    return STATE


def _ring_files(out_dir=None):
    target_dir = OUT if out_dir is None else out_dir
    if not os.path.isdir(target_dir):
        return []
    return [x for x in os.listdir(target_dir) if not x.endswith(".part")]


def _load_evicted(state_path=None):
    target_state = _state_path() if state_path is None else state_path
    if not target_state:
        return []
    try:
        with open(target_state, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("evicted"), list):
            return [x for x in data["evicted"] if isinstance(x, str)][-MAX_EVICTED:]
    except Exception:
        pass
    return []


def _compute_hmac(token, direction, path, nonce):
    msg = f"{direction}:{path}:{nonce}".encode("utf-8")
    return hmac.new(token.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def derive_eviction_key(token):
    """Derive a domain-separated HMAC-SHA256 subkey for USB eviction records."""
    secret = token.encode("utf-8") if isinstance(token, str) else bytes(token)
    return hmac.new(secret, _EVICTION_KEY_DOMAIN, hashlib.sha256).digest()


def compute_eviction_signature(token, evicted, version=EVICTION_SIG_VERSION):
    """Compute domain-separated HMAC-SHA256 hex digest over canonical eviction state."""
    subkey = derive_eviction_key(token)
    canonical = json.dumps(
        {
            "domain": _EVICTION_MSG_DOMAIN,
            "evicted": list(evicted),
            "version": int(version),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hmac.new(subkey, canonical, hashlib.sha256).hexdigest()


def _attach_eviction_signature(state, evicted, token=None, prev=None):
    """Attach HMAC-SHA256 signature fields to state dict without ever fabricating a key."""
    tok = token if token is not None else load_token()
    if isinstance(tok, str) and tok:
        state["eviction_sig_version"] = EVICTION_SIG_VERSION
        state["eviction_sig"] = compute_eviction_signature(
            tok, evicted, version=EVICTION_SIG_VERSION
        )
        return
    # ZERO-MOCK: when no signing key is available, preserve an existing signature
    # only if the evicted list is unchanged; never synthesize a fallback key.
    if isinstance(prev, dict):
        prev_evicted = (
            prev.get("evicted") if isinstance(prev.get("evicted"), list) else None
        )
        prev_sig = prev.get("eviction_sig")
        prev_ver = prev.get("eviction_sig_version")
        if (
            prev_evicted == evicted
            and isinstance(prev_sig, str)
            and prev_sig
            and isinstance(prev_ver, int)
            and not isinstance(prev_ver, bool)
        ):
            state["eviction_sig_version"] = prev_ver
            state["eviction_sig"] = prev_sig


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


def _build_url(filename="", base=None):
    base_url = (BASE if base is None else base).rstrip("/") + "/"
    if not filename:
        return base_url
    return urllib.parse.urljoin(base_url, filename)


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
        if cl is not None and total > cl:
            raise ValueError(
                f"Response body exceeds Content-Length ({total} > {cl})"
            )
        chunks.append(chunk)
    if cl is not None and total != cl:
        raise ValueError(
            f"Truncated response body: received {total} of {cl} bytes"
        )
    return b"".join(chunks)


def _is_safe_capture_name(name):
    if not name or name.startswith(".") or ".." in name:
        return False
    if os.path.basename(name) != name:
        return False
    return bool(_SAFE_FILENAME_RE.match(name))


def _resolve_within_dir(out_dir, filename):
    """Return path inside out_dir if its realpath stays strictly within realpath(out_dir)."""
    real_out = os.path.realpath(out_dir)
    candidate = os.path.join(out_dir, filename)
    real_candidate = os.path.realpath(candidate)
    try:
        if (
            os.path.commonpath([real_out, real_candidate]) != real_out
            or real_candidate == real_out
        ):
            return None
    except ValueError:
        return None
    return candidate


def _validate_pcap_stream(fh, size, endian):
    if size < _MIN_PCAP_BYTES:
        return False
    pkt_fmt = endian + "IIII"
    offset = _MIN_PCAP_BYTES
    fh.seek(offset)
    while offset < size:
        if size - offset < _PCAP_PKT_HDR_BYTES:
            return False
        pkt_hdr = fh.read(_PCAP_PKT_HDR_BYTES)
        if len(pkt_hdr) != _PCAP_PKT_HDR_BYTES:
            return False
        _ts_sec, _ts_subsec, incl_len, _orig_len = struct.unpack(pkt_fmt, pkt_hdr)
        offset += _PCAP_PKT_HDR_BYTES
        if incl_len > size - offset:
            return False
        offset += incl_len
        if incl_len:
            fh.seek(offset)
    return offset == size


def _validate_pcapng_stream(fh, size):
    if size < _MIN_PCAPNG_BYTES:
        return False
    offset = 0
    endian = None
    fh.seek(0)
    while offset < size:
        if size - offset < _MIN_PCAPNG_BLOCK_BYTES:
            return False
        hdr = fh.read(8)
        if len(hdr) != 8:
            return False
        block_type_bytes = hdr[:4]
        block_len_bytes = hdr[4:8]
        if block_type_bytes == _PCAPNG_MAGIC:
            if size - offset < _MIN_PCAPNG_BYTES:
                return False
            bom = fh.read(4)
            if bom == _PCAPNG_BOM_LE:
                endian = "<"
            elif bom == _PCAPNG_BOM_BE:
                endian = ">"
            else:
                return False
            min_block_len = _MIN_PCAPNG_BYTES
        else:
            if endian is None:
                return False
            min_block_len = _MIN_PCAPNG_BLOCK_BYTES
        block_len = struct.unpack(endian + "I", block_len_bytes)[0]
        if (
            block_len < min_block_len
            or (block_len % 4) != 0
            or block_len > size - offset
        ):
            return False
        fh.seek(offset + block_len - 4)
        trail = fh.read(4)
        if len(trail) != 4:
            return False
        trailing_len = struct.unpack(endian + "I", trail)[0]
        if trailing_len != block_len:
            return False
        offset += block_len
    return offset == size and endian is not None


def _validate_dlf_stream(fh, size):
    if size < _MIN_DLF_BYTES:
        return False
    offset = 0
    fh.seek(0)
    while offset < size:
        if size - offset < _MIN_DLF_BYTES:
            return False
        hdr = fh.read(_MIN_DLF_BYTES)
        if len(hdr) != _MIN_DLF_BYTES:
            return False
        ln, log_code, _qc_time = struct.unpack("<HHQ", hdr)
        if ln < _MIN_DLF_BYTES or ln > 65535 or ln > size - offset:
            return False
        if log_code == 0:
            return False
        offset += ln
        if ln > _MIN_DLF_BYTES:
            fh.seek(offset)
    return offset == size


def validate_capture_file(path, filename):
    """Validate full capture record/block framing to EOF for `.pcap` and `.dlf`."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    size = st.st_size
    try:
        if filename.endswith(".pcap"):
            if size < _MIN_PCAP_BYTES:
                return False
            with open(path, "rb") as fh:
                magic = fh.read(4)
                if magic in _PCAP_LE_MAGICS:
                    return _validate_pcap_stream(fh, size, "<")
                if magic in _PCAP_BE_MAGICS:
                    return _validate_pcap_stream(fh, size, ">")
                if magic == _PCAPNG_MAGIC:
                    return _validate_pcapng_stream(fh, size)
            return False
        if filename.endswith(".dlf"):
            if size < _MIN_DLF_BYTES:
                return False
            with open(path, "rb") as fh:
                return _validate_dlf_stream(fh, size)
    except OSError:
        return False
    return False


def _is_pid_alive(pid):
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OverflowError, OSError):
        return False


def sweep_orphan_parts(out_dir=None, stale_seconds=None, exclude_names=None):
    """Remove orphaned regular `.part` files whose owning PID is dead or stale.

    Uses `os.lstat` so symlinks and non-regular entries are never followed or
    unlinked. Returns `(removed_count, removed_bytes)`.
    """
    target_dir = OUT if out_dir is None else out_dir
    threshold = PART_STALE_SECONDS if stale_seconds is None else stale_seconds
    excluded = set(exclude_names) if exclude_names else set()

    try:
        names = os.listdir(target_dir)
    except OSError:
        return 0, 0

    now = time.time()
    removed_count = 0
    removed_bytes = 0

    for name in names:
        if not name.endswith(".part") or name in excluded:
            continue
        full = os.path.join(target_dir, name)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue

        is_stale = (now - st.st_mtime) > threshold
        match = _PART_PID_RE.match(name)
        is_dead_pid = False
        if match is not None:
            try:
                pid = int(match.group(1))
            except ValueError:
                pid = -1
            is_dead_pid = not _is_pid_alive(pid)

        if not (is_stale or is_dead_pid):
            continue

        try:
            os.unlink(full)
        except OSError:
            continue
        removed_count += 1
        removed_bytes += st.st_size
        LOGGER.warning(
            "Removed orphaned part file %s (%d bytes)", name, st.st_size
        )

    return removed_count, removed_bytes


def enforce_cap(
    out_dir=None, cap=None, reserve=0, evicted_out=None, exclude_names=None
):
    """Evict oldest capture files so retained bytes + reserve <= cap.

    Sweeps orphaned `.part` files first, counts any surviving live `.part`
    files (excluding `exclude_names`) as non-evictable overhead, and never
    adds `.part` filenames to `evicted_out`. When `reserve > 0` and live
    `.part` overhead plus `reserve` already exceeds `cap`, returns early
    without unlinking existing captures or recording evictions. Unlinked file
    sizes are not counted against remaining files. Returns
    `(kept_bytes, fits_within_cap)`.
    """
    target_dir = OUT if out_dir is None else out_dir
    budget = CAP if cap is None else cap
    if reserve < 0 or reserve > budget:
        return 0, False
    limit = budget - reserve
    excluded = set(exclude_names) if exclude_names else set()

    sweep_orphan_parts(target_dir, exclude_names=excluded)

    entries = []
    part_bytes = 0
    try:
        names = os.listdir(target_dir)
    except OSError:
        return 0, False

    for name in names:
        if name in excluded:
            continue
        full = os.path.join(target_dir, name)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if name.endswith(".part"):
            part_bytes += st.st_size
            continue
        entries.append((st.st_mtime, name, full, st.st_size))

    if reserve > 0 and part_bytes + reserve > budget:
        existing_bytes = sum(sz for _mtime, _name, _full, sz in entries)
        return part_bytes + existing_bytes, False

    entries.sort(key=lambda item: (item[0], item[1]), reverse=True)

    kept = part_bytes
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


def listing(token=None, base=None):
    tok = token if token is not None else load_token()
    if not tok:
        return None
    url = _build_url("", base=base)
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
        return files
    except Exception:
        return None


def _download_file(filename, tmp_path, token, max_bytes, base=None):
    url = _build_url(filename, base=base)
    with _open_authenticated(url, token, timeout=60) as resp:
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
                if cl is not None and written > cl:
                    raise ValueError(
                        f"Capture {filename} stream exceeds Content-Length "
                        f"({written} > {cl})"
                    )
                fh.write(chunk)
            if cl is not None and written != cl:
                raise ValueError(
                    f"Truncated capture {filename}: received {written} of {cl} bytes"
                )
            fh.flush()
            os.fsync(fh.fileno())
    return written


def _record_evicted(names, evicted, evicted_set):
    for name in names:
        if name not in evicted_set:
            evicted.append(name)
            evicted_set.add(name)


_last_sync_status = None


def _update_state_auth_unconfigured(state_path=None, out_dir=None, token=None):
    target_state = _state_path() if state_path is None else state_path
    if not target_state:
        return

    def _mark_unconfigured(prev):
        prev = prev if isinstance(prev, dict) else {}
        evicted = (
            prev.get("evicted") if isinstance(prev.get("evicted"), list) else []
        )
        evicted = [x for x in evicted if isinstance(x, str)][-MAX_EVICTED:]
        state = {
            "ts": time.strftime("%FT%T%z"),
            "status": "auth_unconfigured",
            "pulled": 0,
            "files": len(_ring_files(out_dir=out_dir)),
            "evicted": evicted,
        }
        _attach_eviction_signature(state, evicted, token=token, prev=prev)
        return state

    try:
        atomic_update_json(target_state, _mark_unconfigured, default=dict)
    except OSError as exc:
        LOGGER.warning(
            "Failed to write auth_unconfigured state to %s: %s", target_state, exc
        )


def _update_state_channel_down(state_path=None, out_dir=None, token=None):
    target_state = _state_path() if state_path is None else state_path
    if not target_state:
        return

    def _mark_down(prev):
        prev = prev if isinstance(prev, dict) else {}
        evicted = (
            prev.get("evicted") if isinstance(prev.get("evicted"), list) else []
        )
        evicted = [x for x in evicted if isinstance(x, str)][-MAX_EVICTED:]
        state = {
            "ts": time.strftime("%FT%T%z"),
            "status": "channel_down",
            "pulled": 0,
            "files": len(_ring_files(out_dir=out_dir)),
            "evicted": evicted,
        }
        _attach_eviction_signature(state, evicted, token=token, prev=prev)
        return state

    try:
        atomic_update_json(target_state, _mark_down, default=dict)
    except OSError as exc:
        LOGGER.warning("Failed to write channel_down state to %s: %s", target_state, exc)


def _format_last_error(fname, exc):
    detail = " ".join(str(exc).split()) or type(exc).__name__
    msg = f"{fname}: {detail}"
    if len(msg) > MAX_ERROR_LEN:
        return msg[: MAX_ERROR_LEN - 3] + "..."
    return msg


def _update_state_ok(
    pulled,
    evicted,
    state_path=None,
    out_dir=None,
    errors=0,
    last_error=None,
    token=None,
):
    target_state = _state_path() if state_path is None else state_path
    if not target_state:
        return
    bounded_evicted = evicted[-MAX_EVICTED:]
    status = "degraded" if errors > 0 else "ok"

    def _mark_ok(prev):
        state = {
            "ts": time.strftime("%FT%T%z"),
            "status": status,
            "pulled": pulled,
            "files": len(_ring_files(out_dir=out_dir)),
            "evicted": bounded_evicted,
            "errors": errors,
        }
        if errors > 0 and last_error:
            state["last_error"] = last_error[:MAX_ERROR_LEN]
        _attach_eviction_signature(state, bounded_evicted, token=token, prev=prev)
        return state

    try:
        atomic_update_json(target_state, _mark_ok, default=dict)
    except OSError as exc:
        LOGGER.warning("Failed to write %s state to %s: %s", status, target_state, exc)


def sync(base=None, out_dir=None, state_file=None, cap=None, token=None):
    global _last_sync_status
    target_out = OUT if out_dir is None else out_dir
    target_state = _state_path() if state_file is None else state_file
    target_cap = CAP if cap is None else cap

    tok = token if token is not None else load_token()
    if not tok:
        _update_state_auth_unconfigured(
            state_path=target_state, out_dir=target_out
        )
        if _last_sync_status != "auth_unconfigured":
            sys.stderr.write(
                f"usb_pull: auth_unconfigured: missing or untrusted token "
                f"(set USB_PULL_TOKEN or provision root-only 0600 {TOKEN_FILE})\n"
            )
            sys.stderr.flush()
        _last_sync_status = "auth_unconfigured"
        return "auth_unconfigured"

    os.makedirs(target_out, exist_ok=True)
    sweep_orphan_parts(target_out)
    files = listing(token=tok, base=base)
    if files is None:
        _update_state_channel_down(
            state_path=target_state, out_dir=target_out, token=tok
        )
        _last_sync_status = "channel_down"
        return "channel_down"

    evicted = _load_evicted(state_path=target_state)
    evicted_set = set(evicted)
    effective_max = min(MAX_FILE_BYTES, target_cap)
    got = 0
    attempts = 0
    errors = 0
    last_error = None

    for fname in files:
        if attempts >= MAX_FILES_PER_SYNC:
            break
        if not _is_safe_capture_name(fname):
            continue
        if fname in evicted_set:
            continue
        dst = _resolve_within_dir(target_out, fname)
        if dst is None:
            LOGGER.warning("Refusing destination outside OUT directory: %s", fname)
            continue
        if os.path.exists(dst):
            continue
        if effective_max <= 0:
            continue
        tmp_name = ".%s.%d.part" % (fname, os.getpid())
        tmp = _resolve_within_dir(target_out, tmp_name)
        if tmp is None:
            LOGGER.warning("Refusing temp path outside OUT directory: %s", tmp_name)
            continue
        attempts += 1
        try:
            written = _download_file(fname, tmp, tok, effective_max, base=base)
            if not validate_capture_file(tmp, fname):
                raise ValueError(f"Invalid capture framing for {fname}")
            newly_evicted = []
            _kept, fits = enforce_cap(
                target_out,
                target_cap,
                reserve=written,
                evicted_out=newly_evicted,
                exclude_names={tmp_name},
            )
            if not fits:
                raise ValueError(f"Insufficient ring capacity for {fname}")
            if _resolve_within_dir(target_out, fname) is None:
                raise ValueError(f"Destination escaped OUT directory: {fname}")
            os.replace(tmp, dst)
            _record_evicted(newly_evicted, evicted, evicted_set)
            got += 1
        except Exception as exc:
            errors += 1
            last_error = _format_last_error(fname, exc)
            LOGGER.warning("Failed to pull capture %s: %s", fname, exc)
            try:
                os.unlink(tmp)
            except OSError:
                pass

    newly_evicted = []
    enforce_cap(target_out, target_cap, reserve=0, evicted_out=newly_evicted)
    _record_evicted(newly_evicted, evicted, evicted_set)
    _update_state_ok(
        got,
        evicted,
        state_path=target_state,
        out_dir=target_out,
        errors=errors,
        last_error=last_error,
        token=tok,
    )
    _last_sync_status = "degraded" if errors > 0 else "ok"
    return got


def acquire_lock(lock_path=None):
    path = LOCK if lock_path is None else lock_path
    parent = os.path.dirname(path)
    if parent and not os.path.isdir(parent):
        raise OSError(errno.ENOENT, "Lockfile directory does not exist", parent)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        lf = os.fdopen(fd, "r+")
    except Exception:
        os.close(fd)
        raise
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        lf.close()
        if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):
            return None
        raise
    lf.seek(0)
    lf.truncate(0)
    lf.write(str(os.getpid()))
    lf.flush()
    return lf


def main():
    try:
        lf = acquire_lock(LOCK)
    except OSError as exc:
        print(
            f"[usb_pull] failed to open lockfile {LOCK}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        sys.exit(1)
    if lf is None:
        print(f"[usb_pull] another instance holds {LOCK} — exiting", flush=True)
        sys.exit(0)
    try:
        os.makedirs(OUT, exist_ok=True)
        sweep_orphan_parts(OUT)
        while True:
            sync()
            time.sleep(45)
    finally:
        lf.close()


if __name__ == "__main__":
    main()
