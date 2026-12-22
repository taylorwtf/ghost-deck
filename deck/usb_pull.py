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
import http.client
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
LOCK_PATH = "/root/deck/run/usb_pull.lock"

CAP = 250 * 1024 * 1024
MAX_LISTING_BYTES = 256 * 1024
MAX_FILE_BYTES = 50 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
MAX_FILES_PER_SYNC = 64
MAX_TOKEN_BYTES = 4096
MAX_EVICTED = 2000
MAX_CONSECUTIVE_FAILURES = 3
PART_STALE_SECONDS = 3600
MAX_ERROR_LEN = 256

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


class _RingBackfillFull(Exception):
    """Raised when an older backfill capture does not fit alongside newer ring files."""


def acquire_lock(lock_path=None):
    """Acquire a non-blocking kernel flock on lock_path and write the current PID.

    Returns the open lock file descriptor (which must remain open for the lifetime
    of the process so the kernel releases it automatically on exit or crash), or
    None if another instance already holds the lock.
    """
    path = lock_path or os.environ.get("USB_PULL_LOCK_PATH", LOCK_PATH)
    lock_dir = os.path.dirname(path)
    if lock_dir:
        os.makedirs(lock_dir, mode=0o700, exist_ok=True)
        os.chmod(lock_dir, 0o700)

    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                os.close(fd)
                return None
            raise

        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        return fd
    except Exception:
        os.close(fd)
        raise


def _load_state_tracking(state_path=None):
    target_state = _state_path() if state_path is None else state_path
    if not target_state:
        return [], None
    try:
        with open(target_state, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            evicted = []
            if isinstance(data.get("evicted"), list):
                evicted = [x for x in data["evicted"] if isinstance(x, str)][
                    -MAX_EVICTED:
                ]
            ring_floor = data.get("ring_floor")
            if not isinstance(ring_floor, str) or not ring_floor:
                ring_floor = None
            return evicted, ring_floor
    except Exception:
        pass
    return [], None


def _load_evicted(state_path=None):
    evicted, _ring_floor = _load_state_tracking(state_path=state_path)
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


def _download_file(
    filename, tmp_path, token, max_bytes, base=None, backfill_budget=None
):
    url = _build_url(filename, base=base)
    with _open_authenticated(url, token, timeout=60) as resp:
        cl = _parse_content_length(resp.headers)
        if cl is not None and cl > max_bytes:
            raise ValueError(
                f"Capture {filename} Content-Length {cl} exceeds limit {max_bytes}"
            )
        if (
            backfill_budget is not None
            and cl is not None
            and cl > backfill_budget
        ):
            raise _RingBackfillFull(
                f"Capture {filename} ({cl}B) exceeds remaining backfill budget {backfill_budget}B"
            )
        effective_limit = (
            min(max_bytes, backfill_budget)
            if backfill_budget is not None
            else max_bytes
        )
        written = 0
        step = max(1, int(CHUNK_SIZE))
        with open(tmp_path, "wb") as fh:
            while True:
                to_read = min(step, effective_limit - written + 1)
                chunk = resp.read(to_read)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise ValueError(
                        f"Capture {filename} stream exceeds limit {max_bytes}"
                    )
                if backfill_budget is not None and written > backfill_budget:
                    raise _RingBackfillFull(
                        f"Capture {filename} stream exceeds remaining backfill budget {backfill_budget}B"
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


def _merge_evicted(prev_evicted, new_evicted):
    merged = []
    seen = set()
    for seq in (prev_evicted, new_evicted):
        if not isinstance(seq, list):
            continue
        for item in seq:
            if isinstance(item, str) and item not in seen:
                merged.append(item)
                seen.add(item)
    return merged[-MAX_EVICTED:]


def _merge_ring_floor(prev_floor, new_floor):
    candidates = [v for v in (prev_floor, new_floor) if isinstance(v, str) and v]
    return max(candidates) if candidates else None


def _format_last_error(fname, exc):
    detail = " ".join(str(exc).split())
    exc_type = type(exc).__name__
    msg = f"{fname}: {exc_type}: {detail}" if detail else f"{fname}: {exc_type}"
    if len(msg) > MAX_ERROR_LEN:
        return msg[: MAX_ERROR_LEN - 3] + "..."
    return msg


_format_error_summary = _format_last_error


_last_sync_status = None


def _update_state_auth_unconfigured(state_path=None, out_dir=None):
    target_state = _state_path() if state_path is None else state_path
    if not target_state:
        return

    def _mark_unconfigured(prev):
        prev = prev if isinstance(prev, dict) else {}
        evicted = _merge_evicted(prev.get("evicted"), [])
        ring_floor = _merge_ring_floor(prev.get("ring_floor"), None)
        state = {
            "ts": time.strftime("%FT%T%z"),
            "status": "auth_unconfigured",
            "pulled": 0,
            "files": len(_ring_files(out_dir=out_dir)),
            "evicted": evicted,
        }
        if ring_floor is not None:
            state["ring_floor"] = ring_floor
        return state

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
        evicted = _merge_evicted(prev.get("evicted"), [])
        ring_floor = _merge_ring_floor(prev.get("ring_floor"), None)
        state = {
            "ts": time.strftime("%FT%T%z"),
            "status": "channel_down",
            "pulled": 0,
            "files": len(_ring_files(out_dir=out_dir)),
            "evicted": evicted,
        }
        if ring_floor is not None:
            state["ring_floor"] = ring_floor
        return state

    try:
        atomic_update_json(target_state, _mark_down, default=dict)
    except OSError as exc:
        LOGGER.warning("Failed to write channel_down state to %s: %s", target_state, exc)


def _update_state_sync_result(
    status,
    pulled,
    evicted,
    ring_floor=None,
    failed=0,
    last_error=None,
    state_path=None,
    out_dir=None,
):
    target_state = _state_path() if state_path is None else state_path
    if not target_state:
        return

    def _mark_result(prev):
        prev = prev if isinstance(prev, dict) else {}
        merged_evicted = _merge_evicted(prev.get("evicted"), evicted)
        merged_floor = _merge_ring_floor(prev.get("ring_floor"), ring_floor)
        state = {
            "ts": time.strftime("%FT%T%z"),
            "status": status,
            "pulled": pulled,
            "files": len(_ring_files(out_dir=out_dir)),
            "evicted": merged_evicted,
            "failed": failed,
            "errors": failed,
        }
        if merged_floor is not None:
            state["ring_floor"] = merged_floor
        if failed > 0 and last_error:
            state["last_error"] = last_error[:MAX_ERROR_LEN]
        return state

    try:
        atomic_update_json(target_state, _mark_result, default=dict)
    except OSError as exc:
        LOGGER.warning("Failed to write %s state to %s: %s", status, target_state, exc)


def _update_state_ok(
    pulled,
    evicted,
    ring_floor=None,
    state_path=None,
    out_dir=None,
    errors=0,
    last_error=None,
):
    status = "degraded" if errors > 0 else "ok"
    _update_state_sync_result(
        status,
        pulled,
        evicted,
        ring_floor=ring_floor,
        failed=errors,
        last_error=last_error,
        state_path=state_path,
        out_dir=out_dir,
    )


def _update_state_degraded(
    pulled,
    failed,
    last_error,
    evicted,
    ring_floor=None,
    state_path=None,
    out_dir=None,
):
    _update_state_sync_result(
        "degraded",
        pulled,
        evicted,
        ring_floor=ring_floor,
        failed=failed,
        last_error=last_error,
        state_path=state_path,
        out_dir=out_dir,
    )


def _unlink_quiet(path):
    try:
        os.unlink(path)
    except OSError:
        pass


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
        _update_state_channel_down(state_path=target_state, out_dir=target_out)
        _last_sync_status = "channel_down"
        return "channel_down"

    evicted, ring_floor = _load_state_tracking(state_path=target_state)
    evicted_set = set(evicted)
    effective_max = min(MAX_FILE_BYTES, target_cap)
    got = 0
    attempts = 0
    failed = 0
    last_error = None
    consecutive_transport_failures = 0
    newer_in_ring_bytes = 0
    min_newer_mtime = None

    candidates = sorted(files, reverse=True)

    for fname in candidates:
        if attempts >= MAX_FILES_PER_SYNC:
            break
        if not _is_safe_capture_name(fname):
            continue
        if fname in evicted_set:
            continue
        if ring_floor is not None and fname <= ring_floor:
            continue
        dst = _resolve_within_dir(target_out, fname)
        if dst is None:
            LOGGER.warning("Refusing destination outside OUT directory: %s", fname)
            continue
        if os.path.exists(dst):
            try:
                st = os.lstat(dst)
                if stat.S_ISREG(st.st_mode):
                    newer_in_ring_bytes += st.st_size
                    if min_newer_mtime is None or st.st_mtime < min_newer_mtime:
                        min_newer_mtime = st.st_mtime
            except OSError:
                pass
            continue
        if effective_max <= 0:
            continue
        if newer_in_ring_bytes >= target_cap:
            _record_evicted([fname], evicted, evicted_set)
            ring_floor = _merge_ring_floor(ring_floor, fname)
            break
        tmp_name = "%s.%d.part" % (fname, os.getpid())
        tmp = _resolve_within_dir(target_out, tmp_name)
        if tmp is None:
            LOGGER.warning("Refusing temp path outside OUT directory: %s", tmp_name)
            continue
        backfill_budget = (
            target_cap - newer_in_ring_bytes if newer_in_ring_bytes > 0 else None
        )
        attempts += 1
        try:
            written = _download_file(
                fname,
                tmp,
                tok,
                effective_max,
                base=base,
                backfill_budget=backfill_budget,
            )
            if not validate_capture_file(tmp, fname):
                raise ValueError(f"Invalid capture header for {fname}")
            if (
                newer_in_ring_bytes > 0
                and newer_in_ring_bytes + written > target_cap
            ):
                raise _RingBackfillFull(
                    f"Capture {fname} ({written}B) does not fit alongside newer ring files"
                )
            newly_evicted = []
            _kept, fits = enforce_cap(
                target_out,
                target_cap,
                reserve=written,
                evicted_out=newly_evicted,
                exclude_names={tmp_name},
            )
            _record_evicted(newly_evicted, evicted, evicted_set)
            for ev_name in newly_evicted:
                if ev_name < fname:
                    ring_floor = _merge_ring_floor(ring_floor, ev_name)
            if not fits:
                raise ValueError(f"Insufficient ring capacity for {fname}")
            if _resolve_within_dir(target_out, fname) is None:
                raise ValueError(f"Destination escaped OUT directory: {fname}")
            os.replace(tmp, dst)
            try:
                dst_st = os.lstat(dst)
                dst_mtime = dst_st.st_mtime
                if min_newer_mtime is not None and dst_mtime >= min_newer_mtime:
                    backfill_mtime = min_newer_mtime - 0.001
                    os.utime(dst, (backfill_mtime, backfill_mtime))
                    dst_mtime = backfill_mtime
                if min_newer_mtime is None or dst_mtime < min_newer_mtime:
                    min_newer_mtime = dst_mtime
            except OSError:
                pass
            newer_in_ring_bytes += written
            got += 1
            consecutive_transport_failures = 0
        except _RingBackfillFull:
            _unlink_quiet(tmp)
            _record_evicted([fname], evicted, evicted_set)
            ring_floor = _merge_ring_floor(ring_floor, fname)
            break
        except PermissionError as exc:
            _unlink_quiet(tmp)
            failed += 1
            last_error = _format_error_summary(fname, exc)
            LOGGER.warning(
                "Aborting sync cycle on server authentication failure for %s (%s): %s",
                fname,
                type(exc).__name__,
                exc,
            )
            break
        except urllib.error.HTTPError as exc:
            _unlink_quiet(tmp)
            failed += 1
            last_error = _format_error_summary(fname, exc)
            LOGGER.warning(
                "Failed to pull %s (%s): %s", fname, type(exc).__name__, exc
            )
            if exc.code >= 500:
                consecutive_transport_failures += 1
                if consecutive_transport_failures >= MAX_CONSECUTIVE_FAILURES:
                    LOGGER.warning(
                        "Aborting sync cycle after %d consecutive transport failures (last=%s: %s)",
                        consecutive_transport_failures,
                        type(exc).__name__,
                        exc,
                    )
                    break
            else:
                consecutive_transport_failures = 0
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            http.client.HTTPException,
        ) as exc:
            _unlink_quiet(tmp)
            failed += 1
            last_error = _format_error_summary(fname, exc)
            consecutive_transport_failures += 1
            LOGGER.warning(
                "Failed to pull %s (%s): %s", fname, type(exc).__name__, exc
            )
            if consecutive_transport_failures >= MAX_CONSECUTIVE_FAILURES:
                LOGGER.warning(
                    "Aborting sync cycle after %d consecutive transport failures (last=%s: %s)",
                    consecutive_transport_failures,
                    type(exc).__name__,
                    exc,
                )
                break
        except ValueError as exc:
            _unlink_quiet(tmp)
            failed += 1
            last_error = _format_error_summary(fname, exc)
            consecutive_transport_failures = 0
            LOGGER.warning(
                "Failed to pull %s (%s): %s", fname, type(exc).__name__, exc
            )
        except Exception as exc:
            _unlink_quiet(tmp)
            failed += 1
            last_error = _format_error_summary(fname, exc)
            LOGGER.warning(
                "Failed to pull %s (%s): %s", fname, type(exc).__name__, exc
            )

    newly_evicted = []
    enforce_cap(target_out, target_cap, reserve=0, evicted_out=newly_evicted)
    _record_evicted(newly_evicted, evicted, evicted_set)
    if failed > 0:
        _update_state_degraded(
            got,
            failed,
            last_error,
            evicted,
            ring_floor=ring_floor,
            state_path=target_state,
            out_dir=target_out,
        )
        _last_sync_status = "degraded"
    else:
        _update_state_ok(
            got,
            evicted,
            ring_floor=ring_floor,
            state_path=target_state,
            out_dir=target_out,
        )
        _last_sync_status = "ok"
    return got


def main(lock_path=None, poll_interval=45):
    try:
        lock_fd = acquire_lock(lock_path)
    except OSError as exc:
        LOGGER.error("usb_pull: failed to open lockfile: %s", exc)
        return 1
    if lock_fd is None:
        return 0

    try:
        os.makedirs(OUT, exist_ok=True)
        sweep_orphan_parts(OUT)
        while True:
            sync()
            time.sleep(poll_interval)
    finally:
        os.close(lock_fd)


if __name__ == "__main__":
    sys.exit(main())
