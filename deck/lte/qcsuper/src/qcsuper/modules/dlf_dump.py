#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from ..modules._enable_log_mixin import EnableLogMixin
from ..modules._utils import FileType, format_rotated_path, is_rotatable_path
from ..protocol.gsmtap import build_gsmtap_ip
from ..protocol.log_types import *
from struct import pack, unpack
from threading import Lock
from time import monotonic
from logging import warning, error

"""
    This module registers various diag LOG events, and generated a raw DLF
    dump openable with QCSuper or QXDM (for interoperability purposes).
"""


class DlfDumper(EnableLogMixin):
    FLUSH_RECORD_INTERVAL = 16
    FLUSH_TIME_INTERVAL_S = 1.0

    def __init__(self, diag_input, dlf_file, path_template=None, current_path=None):

        super().__init__()

        self._file_lock = Lock()
        self._closed = False
        self._records_since_flush = 0
        self._last_flush = 0.0

        self.dlf_file = dlf_file
        self.path_template = (
            path_template if is_rotatable_path(path_template) else None
        )
        self.current_path = current_path

        self.diag_input = diag_input

    def can_rotate(self):
        return self.path_template is not None and not self._closed

    def next_rotation_path(self, tm=None, suffix=0):
        if self.path_template is None:
            return None
        return format_rotated_path(self.path_template, tm=tm, suffix=suffix)

    def rotate(self, new_path):
        with self._file_lock:
            if self._closed:
                return None
            old_file = getattr(self, 'dlf_file', None)
            if old_file is not None and not getattr(old_file, 'closed', False):
                try:
                    if hasattr(old_file, 'flush'):
                        old_file.flush()
                finally:
                    old_file.close()
            try:
                new_file = FileType('ab')(new_path)
            except Exception:
                self._closed = True
                self.dlf_file = None
                raise
            self.dlf_file = new_file
            self.current_path = new_path
            self._records_since_flush = 0
            self._last_flush = 0.0
            return new_path

    def _flush_locked(self, now=None):
        dlf_file = getattr(self, 'dlf_file', None)
        if dlf_file is None or getattr(dlf_file, 'closed', False):
            return
        if hasattr(dlf_file, 'flush'):
            dlf_file.flush()
        self._records_since_flush = 0
        self._last_flush = monotonic() if now is None else now

    def _maybe_flush_locked(self):
        self._records_since_flush += 1
        now = monotonic()
        if (
            self._records_since_flush >= self.FLUSH_RECORD_INTERVAL
            or (now - self._last_flush) >= self.FLUSH_TIME_INTERVAL_S
        ):
            self._flush_locked(now)

    def on_log(self, log_type, log_payload, log_header, timestamp=0):

        # print('X', hex(log_type), log_payload, log_header, timestamp)
        if len(log_header) != 12:
            warning(
                'Dismissing log type 0x%04x, invalid header size %d (expected 12)'
                % (log_type, len(log_header))
            )
            return

        expected_length = unpack('<H', log_header[:2])[0]
        actual_length = len(log_header) + len(log_payload)
        if expected_length != actual_length:
            warning(
                'Dismissing log type 0x%04x, indicating size %d instead of %d'
                % (
                    log_type,
                    expected_length,
                    actual_length,
                )
            )
            return

        record = log_header + log_payload
        with self._file_lock:
            if self._closed:
                return
            self.dlf_file.write(record)
            self._maybe_flush_locked()

    def flush(self):
        with self._file_lock:
            if self._closed:
                return
            self._flush_locked()

    def close(self):
        with self._file_lock:
            if self._closed:
                return
            self._closed = True
            dlf_file = getattr(self, 'dlf_file', None)
            if dlf_file is None or getattr(dlf_file, 'closed', False):
                return
            try:
                if hasattr(dlf_file, 'flush'):
                    dlf_file.flush()
            finally:
                dlf_file.close()

    def __del__(self):

        if hasattr(self, '_file_lock'):
            self.close()
