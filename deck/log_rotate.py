#!/usr/bin/env python3
"""Canonical locked, symlink-safe, copy-before-truncate log rotator for deck.log.

Shared by deck_supervisor.py and invoked via CLI by host boot scripts (inside
the chroot) and deck_watchdog.sh. Shares the ``<log>.rotate.lock`` directory
locking protocol (4-field ``<pid> <monotonic_sec> <token> <boot_id>`` owner
record) with the early-boot shell fallback in ``boot/99-deck.sh``.
"""
import argparse
import math
import os
import shutil
import stat
import sys
import time

DECK = os.environ.get("DECK_DIR", "/root/deck")
LOG_DIR = os.environ.get("DECK_LOG_DIR", os.path.join(DECK, "logs"))
LOG = os.environ.get("DECK_LOG_FILE", os.path.join(LOG_DIR, "deck.log"))
LOG_MAX_BYTES = int(os.environ.get("DECK_LOG_MAX_BYTES", str(2 * 1024 * 1024)))
LOG_MAX_BACKUPS = int(os.environ.get("DECK_LOG_MAX_BACKUPS", "3"))
LOG_ROTATE_LOCK_STALE_SECS = int(os.environ.get("LOG_ROTATE_LOCK_STALE_SECS", "30"))
LOG_ROTATE_LOCK_WAIT_SECS = float(os.environ.get("LOG_ROTATE_LOCK_WAIT_SECS", "5"))

PROC_UPTIME_PATH = os.environ.get("LOG_ROTATE_PROC_UPTIME", "/proc/uptime")
PROC_BOOT_ID_PATH = os.environ.get(
    "LOG_ROTATE_PROC_BOOT_ID", "/proc/sys/kernel/random/boot_id"
)
PROC_ROOT = os.environ.get("LOG_ROTATE_PROC_ROOT", "/proc")


def _is_valid_boot_id(val):
    """Return True if val is a non-empty ASCII boot ID token other than '-'."""
    return (
        bool(val)
        and val != "-"
        and all(ch.isascii() and (ch.isalnum() or ch in "._-") for ch in val)
    )


def _read_boot_id(proc_boot_id_path=None):
    """Read kernel boot ID from PROC_BOOT_ID_PATH; return None if unavailable."""
    target = PROC_BOOT_ID_PATH if proc_boot_id_path is None else proc_boot_id_path
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as fh:
            val = fh.read(128).strip()
        if _is_valid_boot_id(val):
            return val
    except OSError:
        pass
    return None


def _read_monotonic_uptime(proc_uptime_path=None):
    """Read monotonic uptime seconds from /proc/uptime; fall back to time.monotonic()."""
    target = PROC_UPTIME_PATH if proc_uptime_path is None else proc_uptime_path
    try:
        with open(target, "r", encoding="utf-8") as fh:
            parts = fh.read().strip().split()
        if parts:
            val = float(parts[0])
            if math.isfinite(val) and val >= 0.0:
                return val
    except (OSError, ValueError):
        pass
    return time.monotonic()


def _pid_is_alive(pid, proc_root=None):
    """Return True if pid is live and non-zombie, False if dead/zombie, None if indeterminate."""
    if not isinstance(pid, int) or pid <= 0:
        return None
    root = PROC_ROOT if proc_root is None else proc_root
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return None
    # Check /proc/<pid>/stat to avoid treating a zombie/dead process as live
    try:
        with open(
            os.path.join(root, str(pid), "stat"),
            "r",
            encoding="utf-8",
            errors="replace",
        ) as fh:
            stat_txt = fh.read()
        rparen = stat_txt.rfind(")")
        if rparen != -1:
            fields = stat_txt[rparen + 1 :].split()
            if fields and fields[0] in ("Z", "X"):
                return False
    except OSError:
        pass
    return True


def _generate_rotate_lock_token():
    """Return a unique whitespace-free ownership token for a lock acquisition."""
    try:
        return os.urandom(8).hex()
    except OSError:
        return "%d.%d" % (os.getpid(), time.monotonic_ns())


def _read_owner_parts(owner_path):
    """Read whitespace-separated fields from owner_path with O_NOFOLLOW; return None on failure."""
    if os.path.islink(owner_path):
        return None
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    fd = -1
    try:
        fd = os.open(owner_path, os.O_RDONLY | nofollow)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return None
        chunks = []
        total = 0
        while total < 4096:
            data = os.read(fd, 512)
            if not data:
                break
            chunks.append(data)
            total += len(data)
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        return raw.split() if raw else []
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _rotate_lock_is_stale(
    lock_dir,
    stale_secs,
    now=None,
    proc_uptime_path=None,
    proc_boot_id_path=None,
    proc_root=None,
):
    """Return True if lock_dir is from a prior boot, owner is dead/zombie, or lock age exceeds stale_secs."""
    cur_mono = (
        _read_monotonic_uptime(proc_uptime_path=proc_uptime_path)
        if now is None
        else float(now)
    )
    owner_path = os.path.join(lock_dir, "owner")
    parts = _read_owner_parts(owner_path)
    pid_alive = None

    if parts:
        # 4-field format: "<pid> <monotonic_sec> <token> <boot_id>"
        if len(parts) >= 4 and _is_valid_boot_id(parts[3]):
            cur_boot_id = _read_boot_id(proc_boot_id_path=proc_boot_id_path)
            if cur_boot_id is not None and parts[3] != cur_boot_id:
                return True

        try:
            owner_pid = int(parts[0])
        except ValueError:
            owner_pid = 0
        if owner_pid > 0:
            pid_alive = _pid_is_alive(owner_pid, proc_root=proc_root)
            if pid_alive is False:
                return True

        # 3- or 4-field format: "<pid> <monotonic_sec> <token> [<boot_id>]"
        if len(parts) >= 3:
            try:
                owner_mono = float(parts[1])
                if math.isfinite(owner_mono) and owner_mono >= 0.0:
                    if owner_mono > (cur_mono + 1.0):
                        return True
                    return (cur_mono - owner_mono) >= stale_secs
            except ValueError:
                pass
            if pid_alive is True:
                return False
        elif len(parts) == 2 and pid_alive is True:
            # Legacy 2-field "<pid> <epoch_sec>": live PID is respected; only fall back
            # to directory age when PID liveness cannot be determined.
            return False

    # Fallback for missing/corrupt owner file or indeterminate PID liveness: directory age
    try:
        st = os.lstat(lock_dir)
        if (time.time() - st.st_mtime) >= stale_secs:
            return True
    except OSError:
        return False
    return False


def _acquire_rotate_lock(
    log_path,
    stale_secs=None,
    wait_secs=None,
    proc_uptime_path=None,
    proc_boot_id_path=None,
    proc_root=None,
):
    """Acquire cross-process atomic mkdir lock beside log_path; recover stale locks safely."""
    stale = LOG_ROTATE_LOCK_STALE_SECS if stale_secs is None else float(stale_secs)
    wait = LOG_ROTATE_LOCK_WAIT_SECS if wait_secs is None else float(wait_secs)
    if stale <= 0:
        stale = 30.0
    if wait < 0:
        wait = 0.0

    lock_dir = "%s.rotate.lock" % log_path
    if os.path.islink(lock_dir):
        return None

    deadline = time.monotonic() + wait
    attempt = 0
    while True:
        if os.path.islink(lock_dir):
            return None
        try:
            os.mkdir(lock_dir, 0o700)
            try:
                os.chmod(lock_dir, 0o700)
            except OSError:
                pass
            owner_path = os.path.join(lock_dir, "owner")
            token = _generate_rotate_lock_token()
            mono_sec = int(_read_monotonic_uptime(proc_uptime_path=proc_uptime_path))
            boot_id = _read_boot_id(proc_boot_id_path=proc_boot_id_path) or "-"
            try:
                fd = os.open(
                    owner_path,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                try:
                    os.fchmod(fd, 0o600)
                    os.write(
                        fd,
                        ("%d %d %s %s\n" % (os.getpid(), mono_sec, token, boot_id)).encode(
                            "ascii"
                        ),
                    )
                finally:
                    os.close(fd)
            except OSError:
                pass
            return (lock_dir, token)
        except FileExistsError:
            if os.path.islink(lock_dir) or not os.path.isdir(lock_dir):
                return None
            if _rotate_lock_is_stale(
                lock_dir,
                stale,
                proc_uptime_path=proc_uptime_path,
                proc_boot_id_path=proc_boot_id_path,
                proc_root=proc_root,
            ):
                attempt += 1
                reclaim = "%s.reclaim.%d.%d" % (lock_dir, os.getpid(), attempt)
                try:
                    os.rename(lock_dir, reclaim)
                except OSError:
                    pass
                else:
                    shutil.rmtree(reclaim, ignore_errors=True)
                    continue
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.05)
        except OSError:
            return None


def _release_rotate_lock(lock_dir, expected_pid=None, expected_token=None):
    """Release lock_dir only if owner file is not a symlink and matches pid + token."""
    if not lock_dir or os.path.islink(lock_dir) or not os.path.isdir(lock_dir):
        return False
    if expected_pid is None:
        expected_pid = os.getpid()
    if not expected_token:
        return False

    owner_path = os.path.join(lock_dir, "owner")
    parts = _read_owner_parts(owner_path)
    if not parts or len(parts) < 3:
        return False
    if parts[0] != str(expected_pid) or parts[2] != str(expected_token):
        return False

    release_path = "%s.release.%s.%s" % (lock_dir, expected_pid, expected_token)
    if os.path.islink(release_path):
        return False
    try:
        os.rename(lock_dir, release_path)
    except OSError:
        return False
    shutil.rmtree(release_path, ignore_errors=True)
    return True


def _copy_file_nofollow_0600(src_path, dst_path):
    """Copy regular file src_path to a new 0600 dst_path with O_NOFOLLOW and fstat checks."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    nonblock = getattr(os, "O_NONBLOCK", 0)
    src_fd = os.open(src_path, os.O_RDONLY | nofollow | nonblock)
    dst_fd = -1
    try:
        st_src = os.fstat(src_fd)
        if not stat.S_ISREG(st_src.st_mode):
            raise OSError("source is not a regular file: %s" % src_path)

        dst_fd = os.open(
            dst_path,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow,
            0o600,
        )
        st_dst = os.fstat(dst_fd)
        if not stat.S_ISREG(st_dst.st_mode):
            raise OSError("staging destination is not a regular file: %s" % dst_path)

        while True:
            chunk = os.read(src_fd, 65536)
            if not chunk:
                break
            view = memoryview(chunk)
            written = 0
            while written < len(view):
                n = os.write(dst_fd, view[written:])
                if n <= 0:
                    raise OSError("short write copying %s to %s" % (src_path, dst_path))
                written += n
        os.fchmod(dst_fd, 0o600)
    except OSError:
        if dst_fd >= 0:
            try:
                os.close(dst_fd)
            except OSError:
                pass
            dst_fd = -1
        try:
            if not os.path.islink(dst_path) and os.path.lexists(dst_path):
                os.unlink(dst_path)
        except OSError:
            pass
        raise
    finally:
        if dst_fd >= 0:
            os.close(dst_fd)
        os.close(src_fd)


def rotate_log_result(
    log_path=None,
    max_bytes=None,
    max_backups=None,
    lock_stale_secs=None,
    lock_wait_secs=None,
    copy_fn=None,
    proc_uptime_path=None,
    proc_boot_id_path=None,
    proc_root=None,
):
    """Copy-truncate rotation guarded by a shared cross-process mkdir lock.

    Returns ``"rotated"`` if rotation completed, ``"skipped"`` if rotation was
    not needed or the lock could not be acquired, or ``"error"`` if a copy,
    symlink, backup shift, replace, or truncate error aborted rotation.
    """
    path = log_path or LOG
    limit = LOG_MAX_BYTES if max_bytes is None else max_bytes
    backups = LOG_MAX_BACKUPS if max_backups is None else max_backups
    copier = _copy_file_nofollow_0600 if copy_fn is None else copy_fn

    if limit <= 0 or os.path.islink(path) or not os.path.isfile(path):
        return "skipped"

    try:
        size = os.path.getsize(path)
    except OSError:
        return "skipped"

    if size < limit:
        return "skipped"

    lock_handle = _acquire_rotate_lock(
        path,
        stale_secs=lock_stale_secs,
        wait_secs=lock_wait_secs,
        proc_uptime_path=proc_uptime_path,
        proc_boot_id_path=proc_boot_id_path,
        proc_root=proc_root,
    )
    if lock_handle is None:
        return "skipped"
    lock_dir, lock_token = lock_handle

    try:
        # Re-verify target and re-check size under the lock
        if os.path.islink(path) or not os.path.isfile(path):
            return "skipped"
        try:
            size = os.path.getsize(path)
        except OSError:
            return "skipped"
        if size < limit:
            return "skipped"

        if backups > 0:
            first = "%s.1" % path
            if os.path.islink(first):
                return "error"

            tmp_path = "%s.1.tmp.%d.%d" % (path, os.getpid(), time.monotonic_ns())
            try:
                copier(path, tmp_path)
            except OSError:
                return "error"

            try:
                if os.path.islink(first):
                    os.unlink(tmp_path)
                    return "error"

                oldest = "%s.%d" % (path, backups)
                if os.path.lexists(oldest) and not os.path.islink(oldest):
                    os.unlink(oldest)
                for i in range(backups - 1, 0, -1):
                    src = "%s.%d" % (path, i)
                    dst = "%s.%d" % (path, i + 1)
                    if os.path.isfile(src) and not os.path.islink(src):
                        if os.path.islink(dst):
                            continue
                        os.replace(src, dst)
                os.replace(tmp_path, first)
            except OSError:
                try:
                    if not os.path.islink(tmp_path) and os.path.lexists(tmp_path):
                        os.unlink(tmp_path)
                except OSError:
                    pass
                return "error"

        try:
            os.truncate(path, 0)
        except OSError:
            return "error"
        return "rotated"
    finally:
        _release_rotate_lock(lock_dir, expected_pid=os.getpid(), expected_token=lock_token)


def rotate_log(
    log_path=None,
    max_bytes=None,
    max_backups=None,
    lock_stale_secs=None,
    lock_wait_secs=None,
    copy_fn=None,
    proc_uptime_path=None,
    proc_boot_id_path=None,
    proc_root=None,
):
    """Copy-truncate rotation guarded by a shared cross-process mkdir lock.

    Returns True if rotation occurred, False if skipped or aborted on error.
    """
    return (
        rotate_log_result(
            log_path=log_path,
            max_bytes=max_bytes,
            max_backups=max_backups,
            lock_stale_secs=lock_stale_secs,
            lock_wait_secs=lock_wait_secs,
            copy_fn=copy_fn,
            proc_uptime_path=proc_uptime_path,
            proc_boot_id_path=proc_boot_id_path,
            proc_root=proc_root,
        )
        == "rotated"
    )


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Locked, symlink-safe copy-truncate log rotator for deck.log."
    )
    parser.add_argument(
        "log_path",
        nargs="?",
        default=None,
        help="Path to the log file to rotate (defaults to DECK_LOG_FILE or /root/deck/logs/deck.log).",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=None,
        help="Minimum file size in bytes before rotating.",
    )
    parser.add_argument(
        "--max-backups",
        type=int,
        default=None,
        help="Maximum number of rotated backups to retain.",
    )
    parser.add_argument(
        "--lock-stale-secs",
        type=float,
        default=None,
        help="Seconds before an inactive rotation lock is considered stale.",
    )
    parser.add_argument(
        "--lock-wait-secs",
        type=float,
        default=None,
        help="Maximum seconds to wait for an active rotation lock.",
    )
    args = parser.parse_args(argv)
    status = rotate_log_result(
        log_path=args.log_path,
        max_bytes=args.max_bytes,
        max_backups=args.max_backups,
        lock_stale_secs=args.lock_stale_secs,
        lock_wait_secs=args.lock_wait_secs,
    )
    return 1 if status == "error" else 0


if __name__ == "__main__":
    sys.exit(main())
