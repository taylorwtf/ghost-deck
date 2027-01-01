#!/usr/bin/env python3
# -*- encoding: utf-8 -*-
"""Typed, bounds-checked Qualcomm DIAG packet parser."""

from dataclasses import dataclass
from struct import calcsize, unpack_from
from typing import Dict, Optional, Union

from . import messages
from .messages import (
    DIAG_BAD_CMD_F,
    DIAG_BAD_LEN_F,
    DIAG_BAD_MODE_F,
    DIAG_BAD_PARM_F,
    DIAG_BAD_SEC_MODE_F,
    DIAG_BAD_SPC_MODE_F,
    DIAG_BAD_TRANS_F,
    DIAG_EVENT_REPORT_F,
    DIAG_EXT_MSG_F,
    DIAG_EXT_MSG_TERSE_F,
    DIAG_LOG_F,
    DIAG_MSG_F,
    DIAG_MSG_SMALL_F,
    DIAG_MULTI_RADIO_CMD_F,
    DIAG_QSH_TRACE_PAYLOAD_F,
    DIAG_QSR4_EXT_MSG_TERSE_F,
    DIAG_QSR_EXT_MSG_TERSE_F,
    DIAG_TRACE_EVENT_REPORT_F,
)

LOG_OUTER_HDR_FMT = '<BH'
LOG_OUTER_HDR_SIZE = calcsize(LOG_OUTER_HDR_FMT)  # 3 bytes

LOG_INNER_HDR_FMT = '<HHQ'
LOG_INNER_HDR_SIZE = calcsize(LOG_INNER_HDR_FMT)  # 12 bytes

MULTI_RADIO_HDR_SIZE = 7
DEFAULT_MAX_NESTING_DEPTH = 4

DIAG_OPCODE_ERRORS = (
    DIAG_BAD_CMD_F,
    DIAG_BAD_PARM_F,
    DIAG_BAD_LEN_F,
    DIAG_BAD_MODE_F,
    DIAG_BAD_SPC_MODE_F,
    DIAG_BAD_SEC_MODE_F,
    DIAG_BAD_TRANS_F,
)

DIAG_MESSAGE_OPCODES = frozenset(
    (
        DIAG_MSG_F,
        DIAG_EXT_MSG_F,
        DIAG_EXT_MSG_TERSE_F,
        DIAG_QSR_EXT_MSG_TERSE_F,
        DIAG_QSR4_EXT_MSG_TERSE_F,
        DIAG_MSG_SMALL_F,
    )
)

# Minimum payload lengths (after the 1-byte DIAG opcode) for DIAG_MSG_* packets.
DIAG_MESSAGE_MIN_PAYLOAD_LEN = {
    DIAG_MSG_F: 1,
    DIAG_EXT_MSG_F: 19,  # ts_type(1) + num_args(1) + drop_cnt(1) + ts(8) + line(2) + ss_id(2) + ss_mask(4)
    DIAG_EXT_MSG_TERSE_F: 19,
    DIAG_QSR_EXT_MSG_TERSE_F: 19,
    DIAG_QSR4_EXT_MSG_TERSE_F: 11,  # ts_type(1) + num_args(1) + drop_cnt(1) + ts(8)
    DIAG_MSG_SMALL_F: 1,
}

DIAG_ASYNC_EVENT_OPCODES = frozenset(
    (
        DIAG_EVENT_REPORT_F,
        DIAG_TRACE_EVENT_REPORT_F,
        DIAG_QSH_TRACE_PAYLOAD_F,
    )
)

MESSAGE_ID_TO_NAME = {
    value: key
    for key, value in messages.__dict__.items()
    if key.startswith('DIAG_')
}


class DiagParseError(ValueError):
    """Raised when an unframed DIAG packet fails length or structural checks."""

    def __init__(
        self,
        message: str,
        reason: str = 'malformed',
        opcode: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.opcode = opcode


@dataclass(frozen=True)
class DiagLogPacket:
    opcode: int
    pending_msgs: int
    log_outer_length: int
    log_inner_length: int
    log_type: int
    log_time: int
    log_header: bytes
    log_payload: bytes


@dataclass(frozen=True)
class DiagMessagePacket:
    opcode: int
    payload: bytes


@dataclass(frozen=True)
class DiagAsyncEventPacket:
    opcode: int
    payload: bytes
    raw_packet: bytes


@dataclass(frozen=True)
class DiagResponsePacket:
    opcode: int
    payload: bytes
    raw_packet: bytes


DiagPacket = Union[
    DiagLogPacket,
    DiagMessagePacket,
    DiagAsyncEventPacket,
    DiagResponsePacket,
]


class DiagPacketParser:
    """Bounds-checked decoder for unframed Qualcomm DIAG packets."""

    def __init__(
        self, max_nesting_depth: int = DEFAULT_MAX_NESTING_DEPTH
    ) -> None:
        if max_nesting_depth < 0:
            raise ValueError('max_nesting_depth must be >= 0')
        self.max_nesting_depth = max_nesting_depth
        self.parsed_packets = 0
        self.dropped_packets = 0
        self.async_events_parsed = 0
        self.drop_reasons: Dict[str, int] = {}

    @property
    def stats(self) -> Dict[str, int]:
        return {
            'parsed_packets': self.parsed_packets,
            'dropped_packets': self.dropped_packets,
            'async_events_parsed': self.async_events_parsed,
        }

    def _reject(
        self,
        message: str,
        reason: str,
        opcode: Optional[int] = None,
    ) -> None:
        self.dropped_packets += 1
        self.drop_reasons[reason] = self.drop_reasons.get(reason, 0) + 1
        raise DiagParseError(message, reason=reason, opcode=opcode)

    def parse(self, unframed_diag_packet: bytes) -> DiagPacket:
        """Validate and decode an unframed DIAG packet into a typed record."""
        current = unframed_diag_packet
        depth = 0

        while True:
            if not current:
                self._reject(
                    'Dismissing empty DIAG packet',
                    reason='empty_packet',
                )

            opcode = current[0]
            payload = current[1:]

            if opcode == DIAG_MULTI_RADIO_CMD_F:
                if depth >= self.max_nesting_depth:
                    self._reject(
                        'Dismissing DIAG_MULTI_RADIO_CMD_F packet exceeding max nesting depth %d'
                        % self.max_nesting_depth,
                        reason='multi_radio_max_depth',
                        opcode=opcode,
                    )
                if len(payload) <= MULTI_RADIO_HDR_SIZE:
                    self._reject(
                        'Dismissing truncated DIAG_MULTI_RADIO_CMD_F packet of payload size %d (minimum %d)'
                        % (len(payload), MULTI_RADIO_HDR_SIZE + 1),
                        reason='multi_radio_truncated',
                        opcode=opcode,
                    )
                current = payload[MULTI_RADIO_HDR_SIZE:]
                depth += 1
                continue

            if opcode == DIAG_LOG_F:
                packet = self._parse_log_packet(opcode, payload)
                self.parsed_packets += 1
                return packet

            if opcode in DIAG_MESSAGE_OPCODES:
                min_len = DIAG_MESSAGE_MIN_PAYLOAD_LEN.get(opcode, 1)
                if len(payload) < min_len:
                    self._reject(
                        'Dismissing truncated %s message packet of payload size %d (minimum %d)'
                        % (
                            MESSAGE_ID_TO_NAME.get(opcode, opcode),
                            len(payload),
                            min_len,
                        ),
                        reason='msg_truncated',
                        opcode=opcode,
                    )
                self.parsed_packets += 1
                return DiagMessagePacket(opcode=opcode, payload=payload)

            if opcode in DIAG_ASYNC_EVENT_OPCODES:
                self.parsed_packets += 1
                self.async_events_parsed += 1
                return DiagAsyncEventPacket(
                    opcode=opcode,
                    payload=payload,
                    raw_packet=current,
                )

            self.parsed_packets += 1
            return DiagResponsePacket(
                opcode=opcode,
                payload=payload,
                raw_packet=current,
            )

    def _parse_log_packet(self, opcode: int, payload: bytes) -> DiagLogPacket:
        min_payload = LOG_OUTER_HDR_SIZE + LOG_INNER_HDR_SIZE
        if len(payload) < min_payload:
            self._reject(
                'Dismissing truncated DIAG_LOG_F packet of payload size %d (minimum %d)'
                % (len(payload), min_payload),
                reason='log_truncated_header',
                opcode=opcode,
            )

        pending_msgs, log_outer_length = unpack_from(LOG_OUTER_HDR_FMT, payload)
        inner_log_packet = payload[LOG_OUTER_HDR_SIZE:]

        log_inner_length, log_type, log_time = unpack_from(
            LOG_INNER_HDR_FMT, inner_log_packet
        )

        if log_inner_length < LOG_INNER_HDR_SIZE:
            self._reject(
                'Dismissing DIAG_LOG_F log type 0x%04x with invalid inner length %d (< %d)'
                % (log_type, log_inner_length, LOG_INNER_HDR_SIZE),
                reason='log_invalid_inner_length',
                opcode=opcode,
            )

        if len(inner_log_packet) < log_inner_length:
            self._reject(
                'Dismissing truncated DIAG_LOG_F log type 0x%04x: inner length %d exceeds available %d bytes'
                % (log_type, log_inner_length, len(inner_log_packet)),
                reason='log_truncated_payload',
                opcode=opcode,
            )

        log_header = inner_log_packet[:LOG_INNER_HDR_SIZE]
        log_payload = inner_log_packet[LOG_INNER_HDR_SIZE:log_inner_length]

        return DiagLogPacket(
            opcode=opcode,
            pending_msgs=pending_msgs,
            log_outer_length=log_outer_length,
            log_inner_length=log_inner_length,
            log_type=log_type,
            log_time=log_time,
            log_header=log_header,
            log_payload=log_payload,
        )
