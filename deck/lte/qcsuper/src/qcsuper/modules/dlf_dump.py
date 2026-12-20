#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from ..modules._enable_log_mixin import EnableLogMixin
from ..protocol.gsmtap import build_gsmtap_ip
from ..protocol.log_types import *
from struct import pack, unpack
from logging import warning

"""
    This module registers various diag LOG events, and generated a raw DLF
    dump openable with QCSuper or QXDM (for interoperability purposes).
"""


class DlfDumper(EnableLogMixin):
    def __init__(self, diag_input, dlf_file):

        super().__init__()

        self.dlf_file = dlf_file

        self.diag_input = diag_input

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

        self.dlf_file.write(log_header + log_payload)

    def __del__(self):

        self.dlf_file.close()
