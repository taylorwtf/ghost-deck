#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from ..protocol.gsmtap import build_gsmtap_ip
from ..protocol.log_types import *
from struct import pack, unpack
from base64 import b64encode
from subprocess import run
from threading import Event, Lock, Thread, current_thread
from json import dumps
from logging import warning
from time import monotonic, time

from ._enable_log_mixin import EnableLogMixin, TYPES_FOR_RAW_PACKET_LOGGING

"""
    This module registers various diag LOG events, and generates a JSON file
    with both GPS location from the Android ADB, and raw LOG diag frames.
    
    It produces raw output deemed for off-line reuse by another module.
    
    Format:
    {"lat": 49.52531, "lng": 2.17493, "timestamp": 1521834122.2525692}
    {"log_type": 0xb0e2, "log_frame": "[base64 encoded]", "timestamp": 1521834122.2525692}
    
    This module is meant to be used with the "ADB" input.
"""

DELAY_CHECK_GEOLOCATION = 10  # Check GPS location every 10 seconds


class JsonGeoDumper(EnableLogMixin):
    FLUSH_RECORD_INTERVAL = 16
    FLUSH_TIME_INTERVAL_S = 1.0
    GPS_WORKER_JOIN_TIMEOUT_S = 0.05

    def __init__(self, diag_input, json_geo_file):

        self._gps_stop_event = Event()
        self._gps_lock = Lock()
        self._gps_thread = None

        self._file_lock = Lock()
        self._closed = False
        self._records_since_flush = 0
        self._last_flush = 0.0

        self.json_geo_file = json_geo_file

        self.diag_input = diag_input

        self.limit_registered_logs = TYPES_FOR_RAW_PACKET_LOGGING

        self.last_time_geolocation_was_checked = None
        self.lat, self.lng = None, None

    def _start_gps_worker(self):
        if (
            not hasattr(self.diag_input, 'get_gps_location')
            or self._closed
            or self._gps_stop_event.is_set()
        ):
            return

        with self._gps_lock:
            if self._closed or self._gps_stop_event.is_set():
                return
            if self._gps_thread is not None and self._gps_thread.is_alive():
                return
            self._gps_thread = Thread(
                target=self._gps_worker_loop,
                name='qcsuper-gps-poller',
                daemon=True,
            )
            self._gps_thread.start()

    def _stop_gps_worker(self, join_timeout=None):
        self._gps_stop_event.set()
        with self._gps_lock:
            thread = self._gps_thread
        if thread is not None and thread is not current_thread():
            timeout = (
                self.GPS_WORKER_JOIN_TIMEOUT_S
                if join_timeout is None
                else join_timeout
            )
            thread.join(timeout=timeout)

    def _poll_gps_once(self):
        if self._closed or self._gps_stop_event.is_set():
            return False
        if not hasattr(self.diag_input, 'get_gps_location'):
            return False

        try:
            lat, lng = self.diag_input.get_gps_location()
        except Exception as exc:
            warning(
                'Warning: failed to query GPS location: %s: %s'
                % (type(exc).__name__, exc)
            )
            return False

        if self._closed or self._gps_stop_event.is_set():
            return False

        if (
            lat is not None
            and lng is not None
            and (lat, lng) != (self.lat, self.lng)
        ):
            json_record = dumps(
                {'lat': lat, 'lng': lng, 'timestamp': time()},
                sort_keys=True,
            )

            self._write_record(json_record + '\n')
            self.lat, self.lng = lat, lng
            return True

        return False

    def _gps_worker_loop(self):
        while not self._gps_stop_event.is_set() and not self._closed:
            now = monotonic()
            if self.last_time_geolocation_was_checked is None:
                delay = 0.0
            else:
                delay = (
                    self.last_time_geolocation_was_checked
                    + DELAY_CHECK_GEOLOCATION
                    - now
                )

            if delay > 0:
                if self._gps_stop_event.wait(timeout=delay):
                    break
                continue

            self._poll_gps_once()
            self.last_time_geolocation_was_checked = monotonic()

    def on_init(self):
        super().on_init()
        self._start_gps_worker()

    def on_deinit(self):
        self._stop_gps_worker()
        super().on_deinit()

    def _flush_locked(self, now=None):
        json_geo_file = getattr(self, 'json_geo_file', None)
        if json_geo_file is None or getattr(json_geo_file, 'closed', False):
            return
        if hasattr(json_geo_file, 'flush'):
            json_geo_file.flush()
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

    def _write_record(self, line):
        with self._file_lock:
            if self._closed:
                return
            self.json_geo_file.write(line)
            self._maybe_flush_locked()

    def on_log(self, log_type, log_payload, log_header, timestamp=0):

        if (
            self._gps_thread is None
            and not self._closed
            and hasattr(self.diag_input, 'get_gps_location')
        ):
            self._start_gps_worker()

        if log_type in TYPES_FOR_RAW_PACKET_LOGGING:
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

            json_record = dumps(
                {
                    'log_type': log_type,
                    'log_frame': b64encode(log_header + log_payload).decode(
                        'ascii'
                    ),
                    'timestamp': timestamp if timestamp else time(),
                },
                sort_keys=True,
            )

            self._write_record(json_record + '\n')

    def flush(self):
        with self._file_lock:
            if self._closed:
                return
            self._flush_locked()

    def close(self):
        self._gps_stop_event.set()
        with self._file_lock:
            if not self._closed:
                self._closed = True
                json_geo_file = getattr(self, 'json_geo_file', None)
                if json_geo_file is not None and not getattr(
                    json_geo_file, 'closed', False
                ):
                    try:
                        if hasattr(json_geo_file, 'flush'):
                            json_geo_file.flush()
                    finally:
                        json_geo_file.close()
        self._stop_gps_worker()

    def __del__(self):

        if hasattr(self, '_file_lock'):
            self.close()
