#!/usr/bin/env python3
# -*- encoding: utf-8 -*-
from struct import pack, unpack, unpack_from, calcsize
from logging import debug, info, warning, error
from crcmod import mkCrcFun
from time import time

from ..protocol.messages import *

"""
    This class implements the pseudo-HDLC framing using for the Qualcomm Diag
    protocol.
"""


class HdlcMixin:
    ESCAPE_CHAR = b'\x7d'
    TRAILER_CHAR = b'\x7e'

    ccitt_crc16 = staticmethod(mkCrcFun(0x11021, initCrc=0, xorOut=0xFFFF))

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

        # Add the CRC16

        payload += pack('<H', self.ccitt_crc16(payload))

        # Escape the message

        payload = payload.replace(
            self.ESCAPE_CHAR,
            bytes([self.ESCAPE_CHAR[0], self.ESCAPE_CHAR[0] ^ 0x20]),
        )
        payload = payload.replace(
            self.TRAILER_CHAR,
            bytes([self.ESCAPE_CHAR[0], self.TRAILER_CHAR[0] ^ 0x20]),
        )

        # Add the trailer

        payload += self.TRAILER_CHAR

        return payload

    """
        Utility function to decode the reverse way
        
        :param payload: An encapsulated payload to be made raw
        :raises InvalidFrameError: Used to signal to the caller through
            an Exception that a packet that is too short or with an invalid
            CRC-16 was received, along with a warning
    """

    def hdlc_decapsulate(self, payload) -> bytes:

        # Require and strip the trailing 0x7e delimiter

        if not payload or payload[-1:] != self.TRAILER_CHAR:
            warning(
                'Ignoring malformed Diag frame: missing trailing 0x7e delimiter'
            )

            raise self.InvalidFrameError

        payload = payload[:-1]

        # Unescape 0x7d sequences in a single pass before checking frame length

        if self.ESCAPE_CHAR in payload:
            unescaped = bytearray()
            escape_byte = self.ESCAPE_CHAR[0]
            i = 0
            n = len(payload)
            while i < n:
                byte = payload[i]
                if byte == escape_byte:
                    if i + 1 >= n:
                        warning(
                            'Ignoring malformed Diag frame: truncated HDLC escape sequence'
                        )

                        raise self.InvalidFrameError

                    unescaped.append(payload[i + 1] ^ 0x20)
                    i += 2
                else:
                    unescaped.append(byte)
                    i += 1
            payload = bytes(unescaped)

        # Require at least 1 opcode byte and 2 CRC-16 bytes after unescaping

        if len(payload) < 3:
            error('Too short Diag frame received')

            raise self.InvalidFrameError

        # Check the CRC16

        body = payload[:-2]
        crc_bytes = payload[-2:]
        expected_crc = self.ccitt_crc16(body)

        if crc_bytes != pack('<H', expected_crc):
            if len(crc_bytes) == 2:
                warning(
                    'Ignoring (partial?) frame: Wrong CRC: %s (is: %02x, should be: %02x)'
                    % (
                        repr(body),
                        unpack('<H', crc_bytes)[0],
                        expected_crc,
                    )
                )
            else:
                warning(
                    'Ignoring (partial?) frame: Missing CRC bytes: %s'
                    % repr(payload)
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
