#!/usr/bin/env python3
# -*- encoding: utf-8 -*-
from struct import pack, unpack
from logging import debug, warning, error

from ._hdlc_framer import (
    ESCAPE_CHAR,
    MIN_UNESCAPED_FRAME_LEN,
    TRAILER_CHAR,
    HdlcStreamFramer,
    ccitt_crc16 as _ccitt_crc16,
    hdlc_escape_and_frame,
    hdlc_unescape,
)
from ..protocol.messages import *

"""
    This class implements the pseudo-HDLC framing using for the Qualcomm Diag
    protocol.
"""


class HdlcMixin:
    ESCAPE_CHAR = ESCAPE_CHAR
    TRAILER_CHAR = TRAILER_CHAR

    ccitt_crc16 = staticmethod(_ccitt_crc16)

    """
        Utility function to add CRC + escape the message + add the trailer
        
        :param payload: A raw payload to be encapsulated
    """

    def hdlc_encapsulate(self, payload) -> bytes:

        debug(
            '[>] Sending request %s of length %d: %s'
            % (
                message_id_to_name.get(payload[0], payload[0]),
                len(payload[1:]),
                payload[1:],
            )
        )

        return hdlc_escape_and_frame(payload, crc_fn=self.ccitt_crc16)

    """
        Utility function to decode the reverse way
        
        :param payload: An encapsulated payload to be made raw
        :raises InvalidFrameError: Used to signal to the caller through
            an Exception that a packet that is too short or with an invalid
            CRC-16 was received, along with a warning
    """

    def hdlc_decapsulate(self, payload) -> bytes:

        if not payload or payload[-1:] != self.TRAILER_CHAR:
            error('Invalid Diag frame: missing 0x7e trailer')
            raise self.InvalidFrameError

        # Remove the trailer and unescape in a single pass before length check.

        unescaped = hdlc_unescape(payload[:-1])
        if unescaped is None:
            warning('Ignoring Diag frame with dangling escape byte')
            raise self.InvalidFrameError

        if len(unescaped) < MIN_UNESCAPED_FRAME_LEN:
            error('Too short Diag frame received')
            raise self.InvalidFrameError

        # Check the CRC16

        body = unescaped[:-2]
        received_crc = unpack('<H', unescaped[-2:])[0]
        expected_crc = self.ccitt_crc16(body)
        if received_crc != expected_crc:
            warning(
                'Ignoring (partial?) frame: Wrong CRC: %s (is: %04x, should be: %04x)'
                % (
                    repr(body),
                    received_crc,
                    expected_crc,
                )
            )

            raise self.InvalidFrameError

        return body

    class InvalidFrameError(Exception):
        pass


from ..protocol import messages

message_id_to_name = {
    value: key
    for key, value in messages.__dict__.items()
    if key.startswith('DIAG_')
}
