#!/usr/bin/env python3
"""Standard-library atomic file write helpers with fsync for Ghost Deck daemons."""

import errno
import json
import os
import stat
import tempfile


def _fsync_dir(dir_path):
    """Best-effort fsync of a parent directory, ignoring unsupported-fs errors."""
    try:
        dfd = os.open(dir_path, os.O_RDONLY)
    except OSError as e:
        if e.errno in (errno.EINVAL, errno.EBADF, errno.EACCES, errno.EPERM):
            return
        raise
    try:
        os.fsync(dfd)
    except OSError as e:
        if e.errno not in (errno.EINVAL, errno.EBADF):
            raise
    finally:
        os.close(dfd)


def atomic_write_bytes(path, data, mode=None):
    """Atomically write bytes to path using a unique temp file, flush, fsync, and replace."""
    target = os.fspath(path)
    parent = os.path.dirname(os.path.abspath(target))
    os.makedirs(parent, exist_ok=True)

    target_mode = mode
    if target_mode is None:
        try:
            target_mode = stat.S_IMODE(os.stat(target).st_mode)
        except OSError:
            target_mode = 0o644

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=parent,
            prefix=f".{os.path.basename(target)}.",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, target_mode)
        os.replace(tmp_path, target)
        tmp_path = None
    except BaseException:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise

    _fsync_dir(parent)


def atomic_write_text(path, text, encoding="utf-8", mode=None):
    """Atomically write text to path."""
    atomic_write_bytes(path, text.encode(encoding), mode=mode)


def atomic_write_json(path, obj, mode=None, **json_kwargs):
    """Serialize obj to JSON and atomically write it to path."""
    payload = json.dumps(obj, **json_kwargs)
    atomic_write_text(path, payload, encoding="utf-8", mode=mode)
