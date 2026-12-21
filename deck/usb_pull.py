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
    "USB_PULL_TOKEN_FILE", "/data/adb/edge-core/usb_pull_token"
)
_DEFAULT_PEERS_FILE = os.environ.get("USB_PULL_PEERS_FILE", "")
PEERS_FILE = _DEFAULT_PEERS_FILE

CAP = 250 * 1024 * 1024
MAX_LISTING_BYTES = 256 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
MAX_FILES_PER_SYNC = 64
MAX_TOKEN_BYTES = 4096
MAX_PEERS_CONFIG_BYTES = 64 * 1024
MAX_EVICTED = 2000

HEADER_NONCE = "X-USB-Pull-Nonce"
HEADER_AUTH = "X-USB-Pull-Auth"
HEADER_TOKEN = "X-USB-Pull-Token"

_HREF_RE = re.compile(r'href="([^"/]+?)"')
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.(?:pcap|dlf)$")
_NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_RESERVED_NODE_IDS = frozenset(("usb", ".", ".."))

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


def _state_path():
    if STATE_FILE != _DEFAULT_STATE:
        return STATE_FILE
    return STATE


def _ring_files(out_dir=None):
    target_dir = OUT if out_dir is None else out_dir
    if not os.path.isdir(target_dir):
        return []
    files = []
    for x in os.listdir(target_dir):
        if x.endswith(".part"):
            continue
        full = os.path.join(target_dir, x)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            files.append(x)
    return files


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


def _load_peer_evicted(state_path=None):
    target_state = _state_path() if state_path is None else state_path
    if not target_state:
        return {}
    try:
        with open(target_state, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        peers = data.get("peers") if isinstance(data, dict) else None
        if not isinstance(peers, dict):
            return {}
        out = {}
        for nid, pstate in peers.items():
            if isinstance(nid, str) and isinstance(pstate, dict):
                ev = pstate.get("evicted")
                if isinstance(ev, list):
                    out[nid] = [x for x in ev if isinstance(x, str)][-MAX_EVICTED:]
        return out
    except Exception:
        return {}


def _is_valid_node_id(node_id):
    if not isinstance(node_id, str) or not node_id:
        return False
    if node_id in _RESERVED_NODE_IDS or "__" in node_id:
        return False
    return bool(_NODE_ID_RE.match(node_id))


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


def _read_trusted_file(path, max_bytes, require_root_owner=None, label="token"):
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
            raise PermissionError(f"Refusing non-regular {label} file: {path_str}")
        if require_root_owner and st.st_uid != 0:
            raise PermissionError(f"Refusing non-root-owned {label} file: {path_str}")
        if (st.st_mode & 0o077) != 0:
            raise PermissionError(
                f"Refusing group/world-accessible {label} file: {path_str}"
            )
        if st.st_size > max_bytes:
            raise ValueError(f"Refusing oversized {label} file: {path_str}")

        chunks = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(4096, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise ValueError(f"Refusing oversized {label} stream: {path_str}")
        return b"".join(chunks).decode("utf-8")
    finally:
        os.close(fd)


def _read_trusted_token_file(path, require_root_owner=None):
    raw = _read_trusted_file(
        path,
        max_bytes=MAX_TOKEN_BYTES,
        require_root_owner=require_root_owner,
        label="token",
    )
    if raw is None:
        return None
    tok = raw.strip()
    return tok or None


def _validate_peers_list(items):
    if not isinstance(items, list) or not items:
        raise ValueError("Peer registry must be a non-empty list")
    peers = []
    seen = set()
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise ValueError(f"Peer entry #{idx} must be an object")
        node_id = entry.get("node_id")
        if not _is_valid_node_id(node_id):
            raise ValueError(f"Invalid peer node_id: {node_id!r}")
        if node_id in seen:
            raise ValueError(f"Duplicate peer node_id: {node_id!r}")
        seen.add(node_id)

        base_url = entry.get("base_url")
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError(f"Peer {node_id!r} missing base_url")
        base_url = base_url.strip()
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"Peer {node_id!r} has invalid base_url: {base_url!r}")

        cap_bytes = entry.get("cap_bytes")
        if cap_bytes is not None:
            if (
                not isinstance(cap_bytes, int)
                or isinstance(cap_bytes, bool)
                or cap_bytes <= 0
            ):
                raise ValueError(f"Peer {node_id!r} has invalid cap_bytes: {cap_bytes!r}")

        token_file = entry.get("token_file")
        if token_file is not None and (
            not isinstance(token_file, str) or not token_file.strip()
        ):
            raise ValueError(f"Peer {node_id!r} has invalid token_file")

        token_env = entry.get("token_env")
        if token_env is not None and (
            not isinstance(token_env, str) or not token_env.strip()
        ):
            raise ValueError(f"Peer {node_id!r} has invalid token_env")

        token_val = entry.get("token")
        if token_val is not None and not isinstance(token_val, str):
            raise ValueError(f"Peer {node_id!r} has invalid token")

        peers.append(
            {
                "node_id": node_id,
                "base_url": base_url,
                "token_file": token_file.strip() if isinstance(token_file, str) else None,
                "token_env": token_env.strip() if isinstance(token_env, str) else None,
                "token": token_val.strip() if isinstance(token_val, str) else None,
                "cap_bytes": cap_bytes,
            }
        )
    return peers


def load_peers(peers_file=None, require_root_owner=None):
    """Load and validate multi-source peer registry.

    Returns None when no peer registry is configured (legacy single-source fallback).
    Raises ValueError or PermissionError (fail-closed) when configured but invalid
    or untrusted.
    """
    if peers_file is not None:
        raw = _read_trusted_file(
            peers_file,
            max_bytes=MAX_PEERS_CONFIG_BYTES,
            require_root_owner=require_root_owner,
            label="peers config",
        )
    else:
        env_peers = os.environ.get("USB_PULL_PEERS", "").strip()
        if env_peers:
            raw = env_peers
        else:
            pf = (
                PEERS_FILE
                if PEERS_FILE != _DEFAULT_PEERS_FILE
                else os.environ.get("USB_PULL_PEERS_FILE", PEERS_FILE)
            )
            pf = (pf or "").strip()
            if not pf:
                return None
            raw = _read_trusted_file(
                pf,
                max_bytes=MAX_PEERS_CONFIG_BYTES,
                require_root_owner=require_root_owner,
                label="peers config",
            )
    if not raw or not raw.strip():
        raise ValueError("Empty peer registry configuration")
    data = json.loads(raw)
    items = data["peers"] if isinstance(data, dict) and "peers" in data else data
    return _validate_peers_list(items)


def _load_peer_token(peer, require_root_owner=None):
    """Resolve auth token for a single peer, failing closed if untrusted/missing."""
    if peer.get("token_file") is not None:
        try:
            return _read_trusted_token_file(
                peer["token_file"], require_root_owner=require_root_owner
            )
        except Exception:
            return None
    if peer.get("token_env") is not None:
        val = os.environ.get(peer["token_env"], "").strip()
        return val or None
    if peer.get("token") is not None:
        val = peer["token"].strip()
        return val or None
    return load_token(require_root_owner=require_root_owner)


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
        chunks.append(chunk)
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


def validate_capture_file(path, filename):
    """Validate basic magic bytes / framing for `.pcap` and `.dlf` captures."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    size = st.st_size
    if filename.endswith(".pcap"):
        if size < _MIN_PCAP_BYTES:
            return False
        with open(path, "rb") as fh:
            magic = fh.read(4)
        if magic in _PCAP_MAGICS:
            return True
        if magic == _PCAPNG_MAGIC and size >= _MIN_PCAPNG_BYTES:
            return True
        return False
    if filename.endswith(".dlf"):
        if size < _MIN_DLF_BYTES:
            return False
        with open(path, "rb") as fh:
            hdr = fh.read(_MIN_DLF_BYTES)
        if len(hdr) < _MIN_DLF_BYTES:
            return False
        ln, log_code, _qc_time = struct.unpack("<HHQ", hdr)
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
                fh.write(chunk)
            fh.flush()
            os.fsync(fh.fileno())
    return written


def _record_evicted(names, evicted, evicted_set):
    for name in names:
        if name not in evicted_set:
            evicted.append(name)
            evicted_set.add(name)


_last_sync_status = None
_last_peer_sync_status = {}


def _update_state_auth_unconfigured(state_path=None, out_dir=None):
    target_state = _state_path() if state_path is None else state_path
    if not target_state:
        return

    def _mark_unconfigured(prev):
        prev = prev if isinstance(prev, dict) else {}
        evicted = (
            prev.get("evicted") if isinstance(prev.get("evicted"), list) else []
        )
        evicted = [x for x in evicted if isinstance(x, str)][-MAX_EVICTED:]
        return {
            "ts": time.strftime("%FT%T%z"),
            "status": "auth_unconfigured",
            "pulled": 0,
            "files": len(_ring_files(out_dir=out_dir)),
            "evicted": evicted,
        }

    try:
        atomic_update_json(target_state, _mark_unconfigured, default=dict)
    except OSError as exc:
        LOGGER.warning(
            "Failed to write auth_unconfigured state to %s: %s", target_state, exc
        )


def _update_state_channel_down(state_path=None, out_dir=None):
    target_state = _state_path() if state_path is None else state_path
    if not target_state:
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
            "files": len(_ring_files(out_dir=out_dir)),
            "evicted": evicted,
        }

    try:
        atomic_update_json(target_state, _mark_down, default=dict)
    except OSError as exc:
        LOGGER.warning("Failed to write channel_down state to %s: %s", target_state, exc)


def _update_state_ok(pulled, evicted, state_path=None, out_dir=None):
    target_state = _state_path() if state_path is None else state_path
    if not target_state:
        return
    bounded_evicted = evicted[-MAX_EVICTED:]

    def _mark_ok(_prev):
        return {
            "ts": time.strftime("%FT%T%z"),
            "status": "ok",
            "pulled": pulled,
            "files": len(_ring_files(out_dir=out_dir)),
            "evicted": bounded_evicted,
        }

    try:
        atomic_update_json(target_state, _mark_ok, default=dict)
    except OSError as exc:
        LOGGER.warning("Failed to write ok state to %s: %s", target_state, exc)


def _update_state_peers(peers_state, state_path=None):
    target_state = _state_path() if state_path is None else state_path
    statuses = [ps["status"] for ps in peers_state.values()]
    if any(s == "ok" for s in statuses):
        agg_status = "ok"
    elif statuses and all(s == "auth_unconfigured" for s in statuses):
        agg_status = "auth_unconfigured"
    else:
        agg_status = "channel_down"

    total_pulled = sum(int(ps.get("pulled", 0)) for ps in peers_state.values())
    total_files = sum(int(ps.get("files", 0)) for ps in peers_state.values())
    agg_evicted = []
    for nid, ps in peers_state.items():
        for fn in ps.get("evicted", []):
            agg_evicted.append(f"{nid}__{fn}")
    agg_evicted = agg_evicted[-MAX_EVICTED:]

    if target_state:
        def _mark_peers(_prev):
            return {
                "ts": time.strftime("%FT%T%z"),
                "status": agg_status,
                "pulled": total_pulled,
                "files": total_files,
                "evicted": agg_evicted,
                "peers": peers_state,
            }

        try:
            atomic_update_json(target_state, _mark_peers, default=dict)
        except OSError as exc:
            LOGGER.warning("Failed to write multi-peer state to %s: %s", target_state, exc)

    return agg_status, total_pulled


def _sync_single_dir(base_url, target_out, target_cap, tok, evicted):
    evicted_set = set(evicted)
    effective_max = min(MAX_FILE_BYTES, target_cap)
    files = listing(token=tok, base=base_url)
    if files is None:
        return "channel_down", 0, evicted

    got = 0
    attempts = 0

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
        tmp_name = "%s.%d.part" % (fname, os.getpid())
        tmp = _resolve_within_dir(target_out, tmp_name)
        if tmp is None:
            LOGGER.warning("Refusing temp path outside OUT directory: %s", tmp_name)
            continue
        attempts += 1
        try:
            written = _download_file(fname, tmp, tok, effective_max, base=base_url)
            if not validate_capture_file(tmp, fname):
                raise ValueError(f"Invalid capture header for {fname}")
            newly_evicted = []
            _kept, fits = enforce_cap(
                target_out, target_cap, reserve=written, evicted_out=newly_evicted
            )
            _record_evicted(newly_evicted, evicted, evicted_set)
            if not fits:
                raise ValueError(f"Insufficient ring capacity for {fname}")
            if _resolve_within_dir(target_out, fname) is None:
                raise ValueError(f"Destination escaped OUT directory: {fname}")
            os.replace(tmp, dst)
            got += 1
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    newly_evicted = []
    enforce_cap(target_out, target_cap, reserve=0, evicted_out=newly_evicted)
    _record_evicted(newly_evicted, evicted, evicted_set)
    return "ok", got, evicted[-MAX_EVICTED:]


def _sync_peers(peers, target_out, target_state, target_cap, require_root_owner=None):
    global _last_sync_status
    os.makedirs(target_out, exist_ok=True)
    prev_evicted_map = _load_peer_evicted(state_path=target_state)
    peers_state = {}

    for peer in peers:
        node_id = peer["node_id"]
        peer_evicted = list(prev_evicted_map.get(node_id, []))[-MAX_EVICTED:]
        peer_out = _resolve_within_dir(target_out, node_id)
        if peer_out is None or os.path.islink(peer_out):
            LOGGER.warning("Refusing peer directory outside OUT or symlink: %s", node_id)
            peers_state[node_id] = {
                "ts": time.strftime("%FT%T%z"),
                "status": "channel_down",
                "pulled": 0,
                "files": 0,
                "evicted": peer_evicted,
            }
            _last_peer_sync_status[node_id] = "channel_down"
            continue

        peer_tok = _load_peer_token(peer, require_root_owner=require_root_owner)
        if not peer_tok:
            if _last_peer_sync_status.get(node_id) != "auth_unconfigured":
                sys.stderr.write(
                    f"usb_pull[{node_id}]: auth_unconfigured: missing or untrusted token\n"
                )
                sys.stderr.flush()
            _last_peer_sync_status[node_id] = "auth_unconfigured"
            peers_state[node_id] = {
                "ts": time.strftime("%FT%T%z"),
                "status": "auth_unconfigured",
                "pulled": 0,
                "files": len(_ring_files(out_dir=peer_out)),
                "evicted": peer_evicted,
            }
            continue

        os.makedirs(peer_out, exist_ok=True)
        if os.path.islink(peer_out) or _resolve_within_dir(target_out, node_id) is None:
            LOGGER.warning("Peer directory escaped OUT: %s", node_id)
            peers_state[node_id] = {
                "ts": time.strftime("%FT%T%z"),
                "status": "channel_down",
                "pulled": 0,
                "files": 0,
                "evicted": peer_evicted,
            }
            _last_peer_sync_status[node_id] = "channel_down"
            continue

        peer_cap = peer["cap_bytes"] if peer.get("cap_bytes") is not None else target_cap
        status, got, bounded_evicted = _sync_single_dir(
            peer["base_url"], peer_out, peer_cap, peer_tok, peer_evicted
        )
        _last_peer_sync_status[node_id] = status
        peers_state[node_id] = {
            "ts": time.strftime("%FT%T%z"),
            "status": status,
            "pulled": got,
            "files": len(_ring_files(out_dir=peer_out)),
            "evicted": bounded_evicted,
        }

    agg_status, total_pulled = _update_state_peers(peers_state, state_path=target_state)
    _last_sync_status = agg_status
    if agg_status == "ok":
        return total_pulled
    return agg_status


def sync(
    base=None,
    out_dir=None,
    state_file=None,
    cap=None,
    token=None,
    peers=None,
    peers_file=None,
    require_root_owner=None,
):
    global _last_sync_status
    target_out = OUT if out_dir is None else out_dir
    target_state = _state_path() if state_file is None else state_file
    target_cap = CAP if cap is None else cap

    resolved_peers = None
    if peers is not None:
        resolved_peers = _validate_peers_list(peers)
    elif base is None or peers_file is not None:
        try:
            resolved_peers = load_peers(
                peers_file=peers_file, require_root_owner=require_root_owner
            )
        except Exception as exc:
            LOGGER.warning("Refusing invalid or untrusted peer registry: %s", exc)
            _update_state_auth_unconfigured(
                state_path=target_state, out_dir=target_out
            )
            _last_sync_status = "auth_unconfigured"
            return "auth_unconfigured"

    if resolved_peers is not None:
        return _sync_peers(
            resolved_peers,
            target_out=target_out,
            target_state=target_state,
            target_cap=target_cap,
            require_root_owner=require_root_owner,
        )

    tok = token if token is not None else load_token(require_root_owner=require_root_owner)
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
    evicted = _load_evicted(state_path=target_state)
    status, got, bounded_evicted = _sync_single_dir(
        base, target_out, target_cap, tok, evicted
    )
    if status == "channel_down":
        _update_state_channel_down(state_path=target_state, out_dir=target_out)
        _last_sync_status = "channel_down"
        return "channel_down"

    _update_state_ok(got, bounded_evicted, state_path=target_state, out_dir=target_out)
    _last_sync_status = "ok"
    return got


def main():
    os.makedirs(OUT, exist_ok=True)
    while True:
        sync()
        time.sleep(45)


if __name__ == "__main__":
    main()
