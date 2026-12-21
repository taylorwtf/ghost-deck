#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from datetime import datetime, timezone
from logging import warning
from struct import unpack
import gzip

from ._base_input import BaseInput

TIMESTAMP_OFFSET = datetime(1980, 1, 6, tzinfo=timezone.utc).timestamp()
TIMESTAMP_MIN = datetime(2010, 1, 1, tzinfo=timezone.utc).timestamp()
TIMESTAMP_MAX = datetime(2050, 1, 1, tzinfo=timezone.utc).timestamp()

"""
    This class implements reading Qualcomm DIAG data from a DLF file.
    
    DLF files are simply files containing inner payloads for DIAG_LOG_F
    records (excluding the number of pending messages and first length).
    
    The default export format for recent versions of QXDM is ISF, but an
    ISF file can be converted to DLF using an internal QXDM tool. This
    format is implemented here for interoperability purposes.
"""


class DlfReader(BaseInput):
    def __init__(self, dlf_file):

        self.dlf_file = dlf_file

        # We keep track of the timestamp of the latest read packet, in the case
        # where the next packet we'll read happens to use an uncommon format

        self.timestamp = 0

        super().__init__()

    def read_loop(self):

        while True:
            """
                Parse the inner header and payload.
            """

            log_header = self.dlf_file.read(12)
            if not log_header:
                exit(0)
            if len(log_header) < 12:
                warning(
                    'Truncated DLF record header: read %d bytes (expected 12), stopping'
                    % len(log_header)
                )
                return

            log_length, log_type, log_time = unpack('<HHQ', log_header)
            if log_length < 12:
                warning(
                    'Invalid DLF record length %d (< 12) for log type 0x%04x, stopping'
                    % (log_length, log_type)
                )
                return

            expected_payload_len = log_length - 12
            log_data = self.dlf_file.read(expected_payload_len)
            if len(log_data) != expected_payload_len:
                warning(
                    'Truncated DLF record payload for log type 0x%04x: read %d bytes (expected %d), stopping'
                    % (log_type, len(log_data), expected_payload_len)
                )
                return

            """
                You can encounter multiple formats for the timestamps used
                in Diag LOG frames, but the most common uses a QWORD where
                the upper bits are units of 20 ms, and the 20 lower bits
                are the mantissa.
            """

            log_time = (
                (log_time >> 20) / 50
                + TIMESTAMP_OFFSET
                + ((log_time & 0xFFFFF) / (0x100000 * 50.0))
            )

            if TIMESTAMP_MIN <= log_time <= TIMESTAMP_MAX:
                self.timestamp = log_time
            """
                Dispatch the log frame to modules.
            """

            self.dispatch_diag_log(
                log_type, log_data, log_header, self.timestamp
            )
