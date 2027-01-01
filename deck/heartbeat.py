#!/usr/bin/env python3
"""Shared atomic heartbeat writer/reader for ghost-deck core daemons.

Writes lightweight JSON heartbeats into a trusted root-owned tmpfs directory
(/dev/deck-heartbeats by default) using Python standard library modules only.
All directory and file trust checks use os.lstat / os.fstat with O_NOFOLLOW
and fail closed on symlinks, wrong ownership, or group/world-writable modes.
"""

import json
import math
import os
import stat
import time

DEFAULT_HEARTBEAT_DIR = "/dev/deck-heartbeats"
DEFAULT_MAX_BYTES = 4096

_LAST_WRITE_MONO = {}


def get_heartbeat_dir(hb_dir=None):
    """Return configured heartbeat directory path."""
    if hb_dir is not None:
        return hb_dir
    env_dir = os.environ.get("DECK_HEARTBEAT_DIR", "").strip()
    return env_dir or DEFAULT_HEARTBEAT_DIR


def heartbeat_name(daemon_rel_or_path):
    """Normalize a daemon path or relative name to a safe '<stem>.hb' filename."""
    base = os.path.basename(str(daemon_rel_or_path or "").strip())
    if base.endswith(".py"):
        base = base[:-3]
    elif base.endswith(".sh"):
        base = base[:-3]
    elif base.endswith(".hb"):
        base = base[:-3]
    cleaned = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in base)
    cleaned = cleaned.strip("._-") or "daemon"
    return cleaned + ".hb"


def heartbeat_path(daemon_rel_or_path, hb_dir=None):
    """Return full heartbeat file path for daemon_rel_or_path."""
    return os.path.join(get_heartbeat_dir(hb_dir), heartbeat_name(daemon_rel_or_path))


def verify_trusted_heartbeat_dir(hb_dir, expected_uid=0):
    """Verify heartbeat directory is a real directory (not symlink), owned by
    expected_uid, and neither group- nor world-writable (os.lstat, fail-closed)."""
    if not hb_dir:
        return False, "empty heartbeat directory path"
    try:
        st = os.lstat(hb_dir)
    except FileNotFoundError:
        return False, "heartbeat directory %s does not exist" % hb_dir
    except OSError as exc:
        return False, "failed to stat heartbeat directory %s: %s" % (hb_dir, exc)
    if stat.S_ISLNK(st.st_mode):
        return False, "heartbeat directory %s is a symlink" % hb_dir
    if not stat.S_ISDIR(st.st_mode):
        return False, "heartbeat directory %s is not a directory" % hb_dir
    if expected_uid is not None and st.st_uid != expected_uid:
        return False, "heartbeat directory %s owned by uid %d (expected %d)" % (
            hb_dir,
            st.st_uid,
            expected_uid,
        )
    mode = stat.S_IMODE(st.st_mode)
    if (mode & 0o022) != 0:
        return False, "heartbeat directory %s has unsafe mode %04o (group/world-writable)" % (
            hb_dir,
            mode,
        )
    return True, ""


def ensure_heartbeat_dir(hb_dir=None, expected_uid=None):
    """Ensure heartbeat directory exists with mode 0700 and passes trust checks.

    Returns (ok, err_msg, resolved_dir).
    """
    target = get_heartbeat_dir(hb_dir)
    if not target:
        return False, "empty heartbeat directory path", ""
    if expected_uid is None:
        expected_uid = int(os.environ.get("DECK_EXPECTED_UID", str(os.geteuid())))

    if os.path.islink(target):
        return False, "heartbeat directory %s is a symlink" % target, target

    if not os.path.exists(target):
        parent = os.path.dirname(os.path.abspath(target))
        if parent and parent != target:
            ok_p, err_p = verify_trusted_heartbeat_dir(parent, expected_uid=expected_uid)
            if not ok_p:
                # Allow root-owned parent like /dev when running as root; otherwise fail closed.
                return False, "heartbeat parent %s" % err_p, target
        try:
            os.makedirs(target, mode=0o700, exist_ok=True)
            os.chmod(target, 0o700)
        except OSError as exc:
            return False, "failed to create heartbeat directory %s: %s" % (target, exc), target

    ok, err = verify_trusted_heartbeat_dir(target, expected_uid=expected_uid)
    return ok, err, target


def _verify_existing_target_file(path, expected_uid):
    """Verify target path (if it already exists) is a trusted regular file, not a symlink."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return True, ""
    except OSError as exc:
        return False, "failed to stat heartbeat %s: %s" % (path, exc)
    if stat.S_ISLNK(st.st_mode):
        return False, "heartbeat %s is a symlink" % path
    if not stat.S_ISREG(st.st_mode):
        return False, "heartbeat %s is not a regular file" % path
    if expected_uid is not None and st.st_uid != expected_uid:
        return False, "heartbeat %s owned by uid %d (expected %d)" % (
            path,
            st.st_uid,
            expected_uid,
        )
    mode = stat.S_IMODE(st.st_mode)
    if (mode & 0o022) != 0:
        return False, "heartbeat %s has unsafe mode %04o (group/world-writable)" % (
            path,
            mode,
        )
    return True, ""


def write_heartbeat(
    daemon_name,
    hb_dir=None,
    expected_uid=None,
    now=None,
    pid=None,
    min_interval=0.0,
):
    """Atomically write a daemon heartbeat file into a trusted heartbeat directory.

    Returns True if written, False if throttled or refused.
    """
    if expected_uid is None:
        expected_uid = int(os.environ.get("DECK_EXPECTED_UID", str(os.geteuid())))

    name = heartbeat_name(daemon_name)
    mono = time.monotonic_ns() / 1e9
    if min_interval and min_interval > 0.0:
        last_mono = _LAST_WRITE_MONO.get(name)
        if last_mono is not None and (mono - last_mono) < min_interval:
            return False

    ok, _err, target_dir = ensure_heartbeat_dir(hb_dir=hb_dir, expected_uid=expected_uid)
    if not ok:
        return False

    target_path = os.path.join(target_dir, name)
    ok_t, _err_t = _verify_existing_target_file(target_path, expected_uid=expected_uid)
    if not ok_t:
        return False

    ts = time.time() if now is None else float(now)
    proc_pid = os.getpid() if pid is None else int(pid)
    payload = (
        json.dumps(
            {
                "daemon": name[:-3] if name.endswith(".hb") else name,
                "pid": proc_pid,
                "ts": round(ts, 3),
                "mono": round(mono, 3),
            },
            sort_keys=True,
            allow_nan=False,
        )
        + "\n"
    ).encode("utf-8")

    tmp_path = os.path.join(
        target_dir, ".tmp.%s.%d.%d" % (name, proc_pid, time.monotonic_ns())
    )
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow
    fd = -1
    try:
        fd = os.open(tmp_path, flags, 0o600)
        os.fchmod(fd, 0o600)
        view = memoryview(payload)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write on heartbeat temp file")
            written += n
        os.close(fd)
        fd = -1
        os.replace(tmp_path, target_path)
        _LAST_WRITE_MONO[name] = mono
        return True
    except OSError:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            if not os.path.islink(tmp_path) and os.path.lexists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        return False


def touch_heartbeat(
    daemon_name,
    hb_dir=None,
    expected_uid=None,
    now=None,
    pid=None,
    min_interval=0.0,
):
    """Best-effort heartbeat touch for daemons (never raises)."""
    try:
        return write_heartbeat(
            daemon_name,
            hb_dir=hb_dir,
            expected_uid=expected_uid,
            now=now,
            pid=pid,
            min_interval=min_interval,
        )
    except Exception:
        return False


def read_heartbeat(daemon_name, hb_dir=None, expected_uid=0, max_bytes=DEFAULT_MAX_BYTES):
    """Read and validate a daemon heartbeat file without following symlinks.

    Returns (data_dict, "") on success or (None, error_reason) on failure.
    """
    target_dir = get_heartbeat_dir(hb_dir)
    ok_d, err_d = verify_trusted_heartbeat_dir(target_dir, expected_uid=expected_uid)
    if not ok_d:
        return None, err_d

    path = os.path.join(target_dir, heartbeat_name(daemon_name))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC

    fd = -1
    try:
        fd = os.open(path, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None, "heartbeat %s is not a regular file" % path
        if expected_uid is not None and st.st_uid != expected_uid:
            return None, "heartbeat %s owned by uid %d (expected %d)" % (
                path,
                st.st_uid,
                expected_uid,
            )
        mode = stat.S_IMODE(st.st_mode)
        if (mode & 0o022) != 0:
            return None, "heartbeat %s has unsafe mode %04o (group/world-writable)" % (
                path,
                mode,
            )
        if st.st_size > max_bytes:
            return None, "heartbeat %s oversized (%d > %d)" % (path, st.st_size, max_bytes)

        chunks = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(fd, min(1024, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            return None, "heartbeat %s stream oversized" % path
        raw = b"".join(chunks).decode("utf-8", errors="replace")
    except FileNotFoundError:
        return None, "heartbeat %s missing" % path
    except OSError as exc:
        return None, "heartbeat %s unreadable: %s" % (path, exc)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    try:
        data = json.loads(raw)
    except (ValueError, TypeError) as exc:
        return None, "heartbeat %s invalid json: %s" % (path, exc)

    if not isinstance(data, dict):
        return None, "heartbeat %s root must be object" % path
    ts = data.get("ts")
    pid = data.get("pid")
    if (
        not isinstance(ts, (int, float))
        or isinstance(ts, bool)
        or not math.isfinite(ts)
        or ts < 0
    ):
        return None, "heartbeat %s invalid ts" % path
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None, "heartbeat %s invalid pid" % path
    return data, ""


def sleep_with_heartbeat(
    daemon_name,
    seconds,
    interval=30.0,
    stop_check=None,
    hb_dir=None,
    expected_uid=None,
):
    """Sleep for `seconds` in chunks of at most `interval`, refreshing heartbeat between chunks."""
    remaining = max(0.0, float(seconds))
    step = max(1.0, float(interval))
    while remaining > 0.0:
        if stop_check is not None and stop_check():
            return
        chunk = min(remaining, step)
        time.sleep(chunk)
        remaining -= chunk
        if remaining > 0.0:
            if stop_check is not None and stop_check():
                return
            touch_heartbeat(daemon_name, hb_dir=hb_dir, expected_uid=expected_uid)
