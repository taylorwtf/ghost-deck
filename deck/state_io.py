#!/usr/bin/env python3
"""Stdlib-only atomic JSON state I/O and bounded rotating JSONL logging."""

import fcntl
import json
import os
import threading


def _canonical_json(data, ignore_keys=None):
    if ignore_keys and isinstance(data, dict):
        ignore_set = set(ignore_keys)
        data = {k: v for k, v in data.items() if k not in ignore_set}
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def atomic_write_json(path, data, skip_if_unchanged=False, ignore_keys=None, **dump_kwargs):
    """Atomically write JSON data to path using a PID-qualified temp file, fsync, and os.replace.

    When skip_if_unchanged is True, skips temp-file creation, fsync, and os.replace if the
    existing JSON file already matches the semantic payload (ignoring any keys in ignore_keys).
    Returns True if the file was written, False if skipped.
    """
    abs_path = os.path.abspath(path)
    if skip_if_unchanged:
        try:
            with open(abs_path, "r", encoding="utf-8") as fh:
                existing = json.load(fh)
            if _canonical_json(existing, ignore_keys) == _canonical_json(data, ignore_keys):
                return False
        except Exception:
            pass
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    base = os.path.basename(abs_path)
    tmp_path = os.path.join(
        parent,
        ".%s.%d.%d.tmp" % (base, os.getpid(), threading.get_ident()),
    )
    try:
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, **dump_kwargs)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, abs_path)
        return True
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def atomic_update_json(
    path,
    updater,
    default=None,
    lock_path=None,
    skip_if_unchanged=False,
    ignore_keys=None,
    **dump_kwargs,
):
    """Perform a locked read-modify-write cycle on a JSON file using fcntl.flock(LOCK_EX).

    When skip_if_unchanged is True and the file already existed as valid JSON, skips temp-file
    creation, fsync, and os.replace if the updated payload matches the prior semantic payload
    (ignoring any keys in ignore_keys).
    """
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    lk = lock_path if lock_path is not None else abs_path + ".lock"
    lk_parent = os.path.dirname(os.path.abspath(lk))
    if lk_parent:
        os.makedirs(lk_parent, exist_ok=True)

    with open(lk, "a+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            current = None
            loaded = False
            before_sig = None
            try:
                with open(abs_path, "r", encoding="utf-8") as fh:
                    current = json.load(fh)
                    loaded = True
            except Exception:
                loaded = False
            if loaded and skip_if_unchanged:
                before_sig = _canonical_json(current, ignore_keys)
            if not loaded:
                if callable(default):
                    current = default()
                elif default is not None:
                    current = json.loads(json.dumps(default))
                else:
                    current = {}

            updated = updater(current)
            if updated is None:
                updated = current
            if loaded and skip_if_unchanged:
                if _canonical_json(updated, ignore_keys) == before_sig:
                    return updated
            atomic_write_json(abs_path, updated, **dump_kwargs)
            return updated
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


class RotatingJsonlWriter:
    """Append-only JSONL writer with a byte-size cap and rotated backup files."""

    def __init__(self, path, max_bytes=10 * 1024 * 1024, backup_count=1):
        if max_bytes <= 0:
            raise ValueError("max_bytes must be positive")
        if backup_count < 0:
            raise ValueError("backup_count must be non-negative")
        self.path = path
        self.max_bytes = int(max_bytes)
        self.backup_count = int(backup_count)
        self._fh = None

    def _ensure_open(self):
        if self._fh is None or self._fh.closed:
            parent = os.path.dirname(os.path.abspath(self.path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            self._fh = open(self.path, "a", encoding="utf-8")

    def _current_size(self):
        if self._fh is not None and not self._fh.closed:
            try:
                self._fh.flush()
                return os.fstat(self._fh.fileno()).st_size
            except OSError:
                pass
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0

    def _rotate(self):
        self.close()
        if self.backup_count == 0:
            try:
                os.unlink(self.path)
            except OSError:
                pass
            return
        for idx in range(self.backup_count - 1, 0, -1):
            src = "%s.%d" % (self.path, idx)
            dst = "%s.%d" % (self.path, idx + 1)
            if os.path.exists(src):
                os.replace(src, dst)
        if os.path.exists(self.path):
            os.replace(self.path, "%s.1" % self.path)

    def write(self, text):
        if not isinstance(text, str):
            text = str(text)
        encoded_len = len(text.encode("utf-8"))
        self._ensure_open()
        cur_size = self._current_size()
        if cur_size > 0 and cur_size + encoded_len > self.max_bytes:
            self._rotate()
            self._ensure_open()
        self._fh.write(text)
        self._fh.flush()
        return len(text)

    def write_record(self, rec):
        line = json.dumps(rec, sort_keys=True) + "\n"
        self.write(line)

    def flush(self):
        if self._fh is not None and not self._fh.closed:
            self._fh.flush()

    def close(self):
        if self._fh is not None and not self._fh.closed:
            try:
                self._fh.flush()
            finally:
                self._fh.close()
        self._fh = None

    def __enter__(self):
        self._ensure_open()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False
