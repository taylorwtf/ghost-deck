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
import urllib.error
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

CAP = 250 * 1024 * 1024
MAX_LISTING_BYTES = 256 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
MAX_FILES_PER_SYNC = 64
MAX_TOKEN_BYTES = 4096
MAX_EVICTED = 2000
PART_STALE_SECONDS = 3600
MAX_ERROR_LEN = 256
BACKOFF_BASE_SECONDS = 300
BACKOFF_MAX_SECONDS = 21600
DETERMINISTIC_COOLDOWN_SECONDS = 21600
DETERMINISTIC_COOLDOWN_THRESHOLD = 2
MAX_FAILED_FILES = 256

HEADER_NONCE = "X-USB-Pull-Nonce"
HEADER_AUTH = "X-USB-Pull-Auth"
HEADER_TOKEN = "X-USB-Pull-Token"

_HREF_RE = re.compile(r'href="([^"/]+?)"')
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.(?:pcap|dlf)$")
_PART_PID_RE = re.compile(r"^.+\.([0-9]+)\.part$")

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
    return [x for x in os.listdir(target_dir) if not x.endswith(".part")]


def _sanitize_failed_files(raw):
    if not isinstance(raw, dict):
        return {}
    cleaned = {}
    for fname, entry in raw.items():
        if not isinstance(fname, str) or not fname or not isinstance(entry, dict):
            continue
        count = entry.get("count")
        next_retry_at = entry.get("next_retry_at")
        err = entry.get("error", "")
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            continue
        if isinstance(next_retry_at, bool) or not isinstance(
            next_retry_at, (int, float)
        ):
            continue
        err_str = err if isinstance(err, str) else ""
        if len(err_str) > MAX_ERROR_LEN:
            err_str = err_str[: MAX_ERROR_LEN - 3] + "..."
        cleaned[fname] = {
            "count": count,
            "next_retry_at": int(next_retry_at),
            "error": err_str,
        }
    return _cap_failed_files(cleaned)


def _cap_failed_files(failed_files):
    if len(failed_files) <= MAX_FAILED_FILES:
        return dict(failed_files)
    items = sorted(
        failed_files.items(),
        key=lambda item: (item[1].get("next_retry_at", 0), item[0]),
        reverse=True,
    )
    return dict(items[:MAX_FAILED_FILES])


def _count_backed_off(failed_files, now):
    if not failed_files:
        return 0
    return sum(
        1
        for entry in failed_files.values()
        if isinstance(entry, dict) and entry.get("next_retry_at", 0) > now
    )


def _load_state_tracking(state_path=None):
    target_state = _state_path() if state_path is None else state_path
    if not target_state:
        return [], {}
    try:
        with open(target_state, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            evicted_raw = data.get("evicted")
            evicted = (
                [x for x in evicted_raw if isinstance(x, str)][-MAX_EVICTED:]
                if isinstance(evicted_raw, list)
                else []
            )
            failed_files = _sanitize_failed_files(data.get("failed_files"))
            return evicted, failed_files
    except Exception:
        pass
    return [], {}


def _load_evicted(state_path=None):
    evicted, _failed_files = _load_state_tracking(state_path=state_path)
    return evicted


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
    adds `.part` filenames to `evicted_out`. Unlinked file sizes are not
    counted against remaining files. Returns `(kept_bytes, fits_within_cap)`.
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


def _fetch_listing(token, base=None):
    url = _build_url("", base=base)
    with _open_authenticated(url, token, timeout=8) as resp:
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


def listing(token=None, base=None):
    tok = token if token is not None else load_token()
    if not tok:
        return None
    try:
        return _fetch_listing(tok, base=base)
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
_last_sync_error = None


def _sanitize_error_detail(exc, token=None):
    if isinstance(exc, urllib.error.HTTPError):
        reason = " ".join(str(exc.reason or "").split())
        detail = f"HTTP {exc.code} {reason}".strip()
    else:
        detail = " ".join(str(exc).split()) or type(exc).__name__
    if token and token in detail:
        detail = detail.replace(token, "[REDACTED]")
    return detail


def _bound_error_msg(msg):
    if len(msg) > MAX_ERROR_LEN:
        return msg[: MAX_ERROR_LEN - 3] + "..."
    return msg


def _format_last_error(fname, exc, token=None):
    detail = _sanitize_error_detail(exc, token=token)
    return _bound_error_msg(f"{fname}: {detail}")


def _format_listing_error(exc, token=None):
    detail = _sanitize_error_detail(exc, token=token)
    return _bound_error_msg(f"listing: {detail}")


def _classify_listing_error(exc):
    if isinstance(exc, PermissionError):
        return "auth_failed"
    if isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403):
        return "auth_failed"
    return "channel_down"


def _compute_backoff_seconds(exc, count):
    if isinstance(exc, ValueError) and count >= DETERMINISTIC_COOLDOWN_THRESHOLD:
        return DETERMINISTIC_COOLDOWN_SECONDS
    delay = BACKOFF_BASE_SECONDS * (2 ** max(0, count - 1))
    return min(delay, BACKOFF_MAX_SECONDS)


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
        failed_files = _sanitize_failed_files(prev.get("failed_files"))
        state = {
            "ts": time.strftime("%FT%T%z"),
            "status": "auth_unconfigured",
            "pulled": 0,
            "files": len(_ring_files(out_dir=out_dir)),
            "evicted": evicted,
        }
        if failed_files:
            state["failed_files"] = failed_files
            backed_off = _count_backed_off(failed_files, time.time())
            if backed_off > 0:
                state["backed_off"] = backed_off
        return state

    try:
        atomic_update_json(target_state, _mark_unconfigured, default=dict)
    except OSError as exc:
        LOGGER.warning(
            "Failed to write auth_unconfigured state to %s: %s", target_state, exc
        )


def _update_state_listing_error(
    status, last_error, state_path=None, out_dir=None
):
    target_state = _state_path() if state_path is None else state_path
    if not target_state:
        return
    bounded_error = _bound_error_msg(last_error) if last_error else None

    def _mark_listing_error(prev):
        prev = prev if isinstance(prev, dict) else {}
        evicted = (
            prev.get("evicted") if isinstance(prev.get("evicted"), list) else []
        )
        evicted = [x for x in evicted if isinstance(x, str)][-MAX_EVICTED:]
        failed_files = _sanitize_failed_files(prev.get("failed_files"))
        state = {
            "ts": time.strftime("%FT%T%z"),
            "status": status,
            "pulled": 0,
            "files": len(_ring_files(out_dir=out_dir)),
            "evicted": evicted,
            "errors": 1,
        }
        if bounded_error:
            state["last_error"] = bounded_error
        if failed_files:
            state["failed_files"] = failed_files
            backed_off = _count_backed_off(failed_files, time.time())
            if backed_off > 0:
                state["backed_off"] = backed_off
        return state

    try:
        atomic_update_json(target_state, _mark_listing_error, default=dict)
    except OSError as exc:
        LOGGER.warning(
            "Failed to write %s state to %s: %s", status, target_state, exc
        )


def _update_state_channel_down(state_path=None, out_dir=None, last_error=None):
    _update_state_listing_error(
        "channel_down",
        last_error,
        state_path=state_path,
        out_dir=out_dir,
    )


def _update_state_ok(
    pulled,
    evicted,
    state_path=None,
    out_dir=None,
    errors=0,
    last_error=None,
    failed_files=None,
    backed_off=0,
):
    target_state = _state_path() if state_path is None else state_path
    if not target_state:
        return
    bounded_evicted = evicted[-MAX_EVICTED:]
    bounded_failed = _cap_failed_files(failed_files) if failed_files else {}
    status = "degraded" if errors > 0 else "ok"

    def _mark_ok(_prev):
        state = {
            "ts": time.strftime("%FT%T%z"),
            "status": status,
            "pulled": pulled,
            "files": len(_ring_files(out_dir=out_dir)),
            "evicted": bounded_evicted,
            "errors": errors,
        }
        if errors > 0 and last_error:
            state["last_error"] = _bound_error_msg(last_error)
        if bounded_failed:
            state["failed_files"] = bounded_failed
        if backed_off > 0:
            state["backed_off"] = backed_off
        return state

    try:
        atomic_update_json(target_state, _mark_ok, default=dict)
    except OSError as exc:
        LOGGER.warning("Failed to write %s state to %s: %s", status, target_state, exc)


def sync(base=None, out_dir=None, state_file=None, cap=None, token=None):
    global _last_sync_status, _last_sync_error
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
        _last_sync_error = None
        return "auth_unconfigured"

    os.makedirs(target_out, exist_ok=True)
    sweep_orphan_parts(target_out)
    try:
        files = _fetch_listing(tok, base=base)
    except Exception as exc:
        if hasattr(exc, "close"):
            try:
                exc.close()
            except Exception:
                pass
        status = _classify_listing_error(exc)
        last_error = _format_listing_error(exc, token=tok)
        _update_state_listing_error(
            status,
            last_error,
            state_path=target_state,
            out_dir=target_out,
        )
        if _last_sync_status != status or _last_sync_error != last_error:
            LOGGER.warning("USB pull %s: %s", status, last_error)
        _last_sync_status = status
        _last_sync_error = last_error
        return status

    evicted, failed_files = _load_state_tracking(state_path=target_state)
    evicted_set = set(evicted)
    remote_set = set(files)
    # Prune failed_files entries that disappeared from remote listing or were evicted
    for stale_name in list(failed_files.keys()):
        if stale_name not in remote_set or stale_name in evicted_set:
            failed_files.pop(stale_name, None)

    now = time.time()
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
            failed_files.pop(fname, None)
            continue
        if effective_max <= 0:
            continue
        prev_fail = failed_files.get(fname)
        if prev_fail is not None and prev_fail.get("next_retry_at", 0) > now:
            continue
        tmp_name = "%s.%d.part" % (fname, os.getpid())
        tmp = _resolve_within_dir(target_out, tmp_name)
        if tmp is None:
            LOGGER.warning("Refusing temp path outside OUT directory: %s", tmp_name)
            continue
        attempts += 1
        try:
            written = _download_file(fname, tmp, tok, effective_max, base=base)
            if not validate_capture_file(tmp, fname):
                raise ValueError(f"Invalid capture header for {fname}")
            newly_evicted = []
            _kept, fits = enforce_cap(
                target_out,
                target_cap,
                reserve=written,
                evicted_out=newly_evicted,
                exclude_names={tmp_name},
            )
            _record_evicted(newly_evicted, evicted, evicted_set)
            if not fits:
                raise ValueError(f"Insufficient ring capacity for {fname}")
            if _resolve_within_dir(target_out, fname) is None:
                raise ValueError(f"Destination escaped OUT directory: {fname}")
            os.replace(tmp, dst)
            failed_files.pop(fname, None)
            got += 1
        except Exception as exc:
            if hasattr(exc, "close"):
                try:
                    exc.close()
                except Exception:
                    pass
            errors += 1
            file_err = _format_last_error(fname, exc, token=tok)
            last_error = file_err
            prev_count = (
                prev_fail.get("count", 0) if isinstance(prev_fail, dict) else 0
            )
            new_count = prev_count + 1
            delay = _compute_backoff_seconds(exc, new_count)
            failed_files[fname] = {
                "count": new_count,
                "next_retry_at": int(now + delay),
                "error": file_err,
            }
            LOGGER.warning(
                "Failed to pull capture %s: %s",
                fname,
                _sanitize_error_detail(exc, token=tok),
            )
            try:
                os.unlink(tmp)
            except OSError:
                pass

    newly_evicted = []
    enforce_cap(target_out, target_cap, reserve=0, evicted_out=newly_evicted)
    _record_evicted(newly_evicted, evicted, evicted_set)
    for ev_name in newly_evicted:
        failed_files.pop(ev_name, None)
    failed_files = _cap_failed_files(failed_files)
    backed_off = _count_backed_off(failed_files, now)
    _update_state_ok(
        got,
        evicted,
        state_path=target_state,
        out_dir=target_out,
        errors=errors,
        last_error=last_error,
        failed_files=failed_files,
        backed_off=backed_off,
    )
    _last_sync_status = "degraded" if errors > 0 else "ok"
    _last_sync_error = last_error if errors > 0 else None
    return got


def main():
    os.makedirs(OUT, exist_ok=True)
    sweep_orphan_parts(OUT)
    while True:
        sync()
        time.sleep(45)


if __name__ == "__main__":
    main()
