#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from base64 import b64decode
from logging import warning
from struct import unpack
from json import loads
from time import time
import gzip

from ._base_input import BaseInput

"""
    This class implements reading JSON files produced with the json_geo_dump.py
    module.
"""


class JsonGeoReader(BaseInput):
    def __init__(self, json_file):

        self.json_file = json_file

        super().__init__()

    def read_loop(self):

        while True:
            row = next(self.json_file, None)

            if not row:
                exit(0)

            if not row.strip():
                continue

            try:
                row = loads(row)
            except (ValueError, TypeError) as exc:
                warning('Dismissing malformed JSON-geo line: %s' % exc)
                continue

            if not isinstance(row, dict):
                warning(
                    'Dismissing non-object JSON-geo row of type %s'
                    % type(row).__name__
                )
                continue

            if 'log_frame' in row:
                if 'log_type' not in row or 'timestamp' not in row:
                    warning(
                        'Dismissing JSON-geo log_frame row missing required keys'
                    )
                    continue

                raw_log_frame = row['log_frame']
                if not isinstance(raw_log_frame, str):
                    warning(
                        'Dismissing JSON-geo log_frame with non-string payload (%s)'
                        % type(raw_log_frame).__name__
                    )
                    continue

                try:
                    log_frame = b64decode(raw_log_frame, validate=True)
                except (ValueError, TypeError) as exc:
                    warning(
                        'Dismissing JSON-geo log_frame with invalid base64: %s'
                        % exc
                    )
                    continue

                if len(log_frame) < 12:
                    warning(
                        'Dismissing JSON-geo log_frame with invalid length %d (expected >= 12)'
                        % len(log_frame)
                    )
                    continue

                expected_length = unpack('<H', log_frame[:2])[0]
                if expected_length != len(log_frame):
                    warning(
                        'Dismissing JSON-geo log_frame indicating size %d instead of %d'
                        % (expected_length, len(log_frame))
                    )
                    continue

                log_type, timestamp = row['log_type'], row['timestamp']

                self.dispatch_diag_log(
                    log_type, log_frame[12:], log_frame[:12], timestamp
                )

            elif 'lat' in row or 'lng' in row:
                if 'lat' not in row or 'lng' not in row:
                    warning(
                        'Dismissing JSON-geo location row missing lat or lng'
                    )
                    continue

                self.latitude = row['lat']
                self.longitude = row['lng']
