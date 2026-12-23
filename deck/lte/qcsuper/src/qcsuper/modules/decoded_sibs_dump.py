#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from pycrate_core.utils import pack_val, TYPE_UINT
from collections import defaultdict, namedtuple
from pycrate_asn1dir import RRC3G
from ..protocol.log_types import *
from traceback import format_exc
from struct import pack, unpack
from logging import warning
from time import time

RRC3G.ASN1Obj._SILENT = True

from ..modules._enable_log_mixin import (
    EnableLogMixin,
    TYPES_FOR_RAW_PACKET_LOGGING,
)

"""
    This module decodes SIBs from 3G RRC frames, independantly of the input
    format.
    
    It implements reassembly logic from "TS 25.331: Radio Resource Control
    (RRC); Protocol specification § 8.1.1 Broadcast of system information":
    ftp://ftp.3gpp.org/Specs/archive/25_series/25.331/25331-bi0.zip
"""

SIB_NAME_TO_CLASS = {
    'masterInformationBlock': RRC3G.InformationElements.MasterInformationBlock,
    'systemInformationBlockType1': RRC3G.InformationElements.SysInfoType1,
    'systemInformationBlockType2': RRC3G.InformationElements.SysInfoType2,
    'systemInformationBlockType3': RRC3G.InformationElements.SysInfoType3,
    'systemInformationBlockType4': RRC3G.InformationElements.SysInfoType4,
    'systemInformationBlockType5': RRC3G.InformationElements.SysInfoType5,
    'systemInformationBlockType6': RRC3G.InformationElements.SysInfoType6,
    'systemInformationBlockType7': RRC3G.InformationElements.SysInfoType7,
    'systemInformationBlockType11': RRC3G.InformationElements.SysInfoType11,
    'systemInformationBlockType12': RRC3G.InformationElements.SysInfoType12,
    'systemInformationBlockType13': RRC3G.InformationElements.SysInfoType13,
    'systemInformationBlockType13-1': RRC3G.InformationElements.SysInfoType13_1,
    'systemInformationBlockType13-2': RRC3G.InformationElements.SysInfoType13_2,
    'systemInformationBlockType13-3': RRC3G.InformationElements.SysInfoType13_3,
    'systemInformationBlockType13-4': RRC3G.InformationElements.SysInfoType13_4,
    'systemInformationBlockType14': RRC3G.InformationElements.SysInfoType14,
    'systemInformationBlockType15': RRC3G.InformationElements.SysInfoType15,
    'systemInformationBlockType15-1': RRC3G.InformationElements.SysInfoType15_1,
    'systemInformationBlockType15-2': RRC3G.InformationElements.SysInfoType15_2,
    'systemInformationBlockType15-3': RRC3G.InformationElements.SysInfoType15_3,
    'systemInformationBlockType16': RRC3G.InformationElements.SysInfoType16,
    'systemInformationBlockType17': RRC3G.InformationElements.SysInfoType17,
    'systemInformationBlockType15-4': RRC3G.InformationElements.SysInfoType15_4,
    'systemInformationBlockType18': RRC3G.InformationElements.SysInfoType18,
    'schedulingBlock1': RRC3G.InformationElements.SysInfoTypeSB1,
    'schedulingBlock2': RRC3G.InformationElements.SysInfoTypeSB2,
    'systemInformationBlockType15-5': RRC3G.InformationElements.SysInfoType15_5,
    'systemInformationBlockType5bis': RRC3G.InformationElements.SysInfoType5bis,
    # Extensions
    'systemInfoType11bis': RRC3G.InformationElements.SysInfoType11bis,
    'systemInfoType15bis': RRC3G.InformationElements.SysInfoType15bis,
    'systemInfoType15-1bis': RRC3G.InformationElements.SysInfoType15_1bis,
    'systemInfoType15-2bis': RRC3G.InformationElements.SysInfoType15_2bis,
    'systemInfoType15-3bis': RRC3G.InformationElements.SysInfoType15_3bis,
    'systemInfoType15-6': RRC3G.InformationElements.SysInfoType15_6,
    'systemInfoType15-7': RRC3G.InformationElements.SysInfoType15_7,
    'systemInfoType15-8': RRC3G.InformationElements.SysInfoType15_8,
    'systemInfoType19': RRC3G.InformationElements.SysInfoType19,
    'systemInfoType15-2ter': RRC3G.InformationElements.SysInfoType15_2ter,
    'systemInfoType20': RRC3G.InformationElements.SysInfoType20,
    'systemInfoType21': RRC3G.InformationElements.SysInfoType21,
    'systemInfoType22': RRC3G.InformationElements.SysInfoType22,
}

"""
    Named tuple holding scheduling information from a MIB or SB, regarding
    extension SIBs only because their type can't be known from their own frame
    otherwise (they're specified with the "extensionType" type)
"""

SIBSchedule = namedtuple(
    'SIBSchedule', ['sib_period', 'sib_position', 'num_segments']
)


def _reset_asn1_obj(asn1_obj):
    reset_val = getattr(asn1_obj, 'reset_val', None)
    if callable(reset_val):
        reset_val()

"""
    Class holding state about a specified SIB pending reassembly
"""


class SIB:
    def __init__(self):

        self.segment_bitstrings = []  # A list of bit sequences tuples consumable by Pycrate's pack_val module

        self.first_sfn = (
            None  # First SFN for the RRC frame containing this SIB
        )

        self.last_sfn = None  # Lastest received SFN
        self.sib_type = None

    """
        Add a SIB segment and maybe return the whole SIB if complete.
    """

    def add_segment_and_decode(
        self,
        radio_bearer,
        sfn_prime,
        sib_type,
        segment_index,
        is_final,
        segment_data_int,
        segment_data_bitlen,
        on_sib_decoding_error,
        bearer_to_sib_schedule_to_sib_type=None,
    ):

        sfn_delta = (
            (sfn_prime - self.last_sfn) % 2048
            if self.last_sfn is not None
            else None
        )
        if (sfn_delta is not None and not (1 <= sfn_delta <= 16)) or (
            len(self.segment_bitstrings) != segment_index
        ):
            on_sib_decoding_error(
                'DEBUG: Uncomplete %s reassembly: SFN jump from %s to %s (%d), index expected to be %d but is %d'
                % (
                    self.sib_type or sib_type,
                    self.last_sfn,
                    sfn_prime,
                    sfn_delta if sfn_delta is not None else sfn_prime,
                    len(self.segment_bitstrings),
                    segment_index,
                )
            )
            self.__init__()  # Reset state

        if len(self.segment_bitstrings) != segment_index:
            return

        if not segment_index:
            self.first_sfn = sfn_prime
        self.last_sfn = sfn_prime

        self.segment_bitstrings.append(
            [TYPE_UINT, segment_data_int, segment_data_bitlen]
        )

        if is_final:
            # Convert segments bitstrings to bytes

            sib_byte_string = pack_val(*self.segment_bitstrings)[0]

            """
                From spec: "If the value "Extension Type" is signalled,
                    the UE shall use the scheduling information in
                    the MIB and, if present, in the SB1 and SB2 to
                    identify the specific type of system information
                    block."
            """

            if (
                sib_type == 'extensionType'
                and bearer_to_sib_schedule_to_sib_type is not None
            ):
                for (
                    sib_schedule,
                    sib_ext_type,
                ) in bearer_to_sib_schedule_to_sib_type.get(
                    radio_bearer, {}
                ).items():
                    if (
                        self.first_sfn % sib_schedule.sib_period
                        == sib_schedule.sib_position
                        and len(self.segment_bitstrings)
                        == sib_schedule.num_segments
                    ):
                        self.sib_type = sib_type = sib_ext_type

            if sib_type == 'extensionType':
                on_sib_decoding_error(
                    'DEBUG: Received an extensionType SIB with SFN %d for which no scheduling information is known from MIB/SBs'
                    % sfn_prime
                )
                self.__init__()
                return

            sib_object = SIB_NAME_TO_CLASS.get(sib_type)
            if sib_object is None:
                on_sib_decoding_error(
                    'ERROR: Unknown SIB type %s with SFN %d'
                    % (sib_type, sfn_prime)
                )
                self.__init__()
                return

            _reset_asn1_obj(sib_object)
            try:
                sib_object.from_uper(sib_byte_string)
            except Exception:
                _reset_asn1_obj(sib_object)
                on_sib_decoding_error(
                    'ERROR: SIB decoding failed for %s (%s): %s'
                    % (sib_type, repr(sib_byte_string), format_exc())
                )
                self.__init__()
                return

            sib_dict = sib_object()

            # Reset state

            self.__init__()

            return sib_type, sib_dict, sib_byte_string


"""
    Default callbacks when a SIB is decoded
"""


def print_decoded_sib(sib_type, sib_dict, sib_bytes, rrc_sfn, timestamp):

    print()
    print(sib_type, '=>', sib_dict)


def print_sib_decoding_error(decoding_error):

    print()
    print(decoding_error)


class DecodedSibsDumper(EnableLogMixin):
    def __init__(
        self,
        diag_input,
        on_decoded_sib=print_decoded_sib,
        on_sib_decoding_error=print_sib_decoding_error,
    ):

        self.diag_input = diag_input
        self.on_decoded_sib = on_decoded_sib
        self.on_sib_decoding_error = on_sib_decoding_error

        self.limit_registered_logs = TYPES_FOR_RAW_PACKET_LOGGING
        self._init_sib_state()

    def _init_sib_state(self):
        self.bearer_to_sib_schedule_to_sib_type = defaultdict(dict)
        self.bearer_to_sib_type_to_sib = defaultdict(lambda: defaultdict(SIB))

    def on_log(self, log_type, log_payload, log_header, timestamp=0):

        if log_type == WCDMA_SIGNALLING_MESSAGE:  # 0x412f
            if len(log_payload) < 4:
                warning(
                    'Truncated WCDMA_SIGNALLING_MESSAGE header (%d bytes)'
                    % len(log_payload)
                )
                return

            (channel_type, radio_bearer, length), signalling_message = (
                unpack('<BBH', log_payload[:4]),
                log_payload[4:],
            )

            if channel_type in (
                254,
                255,
                0x89,
                0xF0,
                RRCLOG_EXTENSION_SIB,
                RRCLOG_SIB_CONTAINER,
            ):
                return  # Frames containing only a MIB, extension SIB, or unimplemented container

            if (
                channel_type >= 0x80
            ):  # We are in presence of an explicit ARFCN/PSC
                if len(signalling_message) < 4:
                    warning(
                        'Truncated WCDMA_SIGNALLING_MESSAGE ARFCN/PSC header (%d bytes)'
                        % len(log_payload)
                    )
                    return
                channel_type -= 0x80
                signalling_message = signalling_message[4:]

            if channel_type in (
                RRCLOG_EXTENSION_SIB,
                RRCLOG_SIB_CONTAINER,
            ):
                return

            if len(signalling_message) < length:
                warning(
                    'Truncated WCDMA_SIGNALLING_MESSAGE payload (declared %d bytes, got %d)'
                    % (length, len(signalling_message))
                )
                return

            packet = signalling_message[:length]

            if channel_type in (
                RRCLOG_SIG_UL_CCCH,
                RRCLOG_SIG_UL_DCCH,
                RRCLOG_SIG_DL_CCCH,
                RRCLOG_SIG_DL_DCCH,
                RRCLOG_SIG_DL_BCCH_FACH,
                RRCLOG_SIG_DL_PCCH,
                RRCLOG_SIG_DL_MCCH,
                RRCLOG_SIG_DL_MSCH,
            ):
                return

            if channel_type != RRCLOG_SIG_DL_BCCH_BCH:
                warning(
                    'Unknown log type received for WCDMA_SIGNALLING_MESSAGE: %d'
                    % channel_type
                )
                return

            """
                Decode the PER-encoded RRC object
            """

            rrc_object = RRC3G.Class_definitions.BCCH_BCH_Message
            _reset_asn1_obj(rrc_object)
            try:
                rrc_object.from_uper(packet)
            except Exception:
                _reset_asn1_obj(rrc_object)
                self.on_sib_decoding_error(
                    'ERROR: RRC decoding failed (%s): %s'
                    % (repr(packet), format_exc())
                )
                return

            message = rrc_object()['message']

            if type(message) == dict:
                """
                    Deal with firstSegment, subsequentSegment, lastSegmentShort, etc.
                """

                rrc_payload_type, rrc_payload = message['payload']

                # Normalize payload into a dict of segment kind -> segment data
                if 'And' in rrc_payload_type:
                    payload_items = rrc_payload
                else:
                    payload_items = {rrc_payload_type: rrc_payload}

                # Order segments in 3GPP TS 25.331 wire order while preserving
                # completeSIB-List sequence order.
                segment_order = (
                    'lastSegment',
                    'lastSegmentShort',
                    'completeSIB',
                    'completeSIB-List',
                    'firstSegment',
                    'subsequentSegment',
                )
                ordered_segments = []
                for seg_key in segment_order:
                    if seg_key not in payload_items:
                        continue
                    seg_val = payload_items[seg_key]
                    if not seg_val:
                        continue
                    if seg_key == 'completeSIB-List':
                        for list_item in seg_val:
                            if list_item:
                                ordered_segments.append(
                                    ('completeSIB', list_item)
                                )
                    else:
                        ordered_segments.append((seg_key, seg_val))

                for seg_key, seg_val in payload_items.items():
                    if seg_key in segment_order or not seg_val:
                        continue
                    if '-List' in seg_key:
                        item_type = seg_key.replace('-List', '')
                        for list_item in seg_val:
                            if list_item:
                                ordered_segments.append((item_type, list_item))
                    else:
                        ordered_segments.append((seg_key, seg_val))

                # Iterate over each segment

                for rrc_item_type, rrc_item in ordered_segments:

                    is_final = False  # Is this the last segment?
                    segment_index = 0
                    segment_data_int, segment_data_bitlen = (
                        rrc_item.get('sib-Data-fixed')
                        or rrc_item['sib-Data-variable']
                    )

                    if rrc_item_type == 'firstSegment':
                        segment_index = 0

                    elif rrc_item_type == 'subsequentSegment':
                        segment_index = rrc_item['segmentIndex']

                    elif rrc_item_type in ('lastSegment', 'lastSegmentShort'):
                        segment_index = rrc_item['segmentIndex']
                        is_final = True

                    elif 'completeSIB' in rrc_item_type:
                        segment_index = 0
                        is_final = True

                    else:
                        raise NotImplementedError

                    sib_type = rrc_item['sib-Type']
                    sib_py_class = self.bearer_to_sib_type_to_sib[
                        radio_bearer
                    ][sib_type]
                    decoded_sib = sib_py_class.add_segment_and_decode(
                        radio_bearer,
                        message['sfn-Prime'],
                        sib_type,
                        segment_index,
                        is_final,
                        segment_data_int,
                        segment_data_bitlen,
                        self.on_sib_decoding_error,
                        self.bearer_to_sib_schedule_to_sib_type,
                    )

                    if decoded_sib:
                        sib_type, sib_dict, sib_bytes = decoded_sib

                        self.on_decoded_sib(
                            sib_type,
                            sib_dict,
                            sib_bytes,
                            message['sfn-Prime'],
                            timestamp,
                        )

                        """
                            Deal with extensions schedule information contained in MIBs and SBs
                        """

                        message_exts = dict(sib_dict)

                        for extension_level in [
                            'v690NonCriticalExtensions',
                            'v6b0NonCriticalExtensions',
                            'masterInformationBlock-v6b0ext',
                            'sysInfoTypeSB1-v6b0ext',
                            'sysInfoTypeSB2-v6b0ext',
                            'v860NonCriticalExtensions',
                            'masterInformationBlock-v860ext',
                            'sysInfoTypeSB1-v860ext',
                            'sysInfoTypeSB2-v860ext',
                        ]:
                            if extension_level in message_exts:
                                message_exts.update(
                                    message_exts[extension_level]
                                )

                                extension_sibs = message_exts[
                                    extension_level
                                ].get('extSIBTypeInfoSchedulingInfo-List')
                                if extension_sibs:
                                    for extension_sib in extension_sibs:
                                        sib_type = (
                                            extension_sib.get(
                                                'extensionSIB-Type'
                                            )
                                            or extension_sib[
                                                'extensionSIB-Type2'
                                            ]
                                        )
                                        sib_type = sib_type[0]

                                        sib_period, sib_position = (
                                            extension_sib['schedulingInfo'][
                                                'scheduling'
                                            ]['sib-Pos']
                                        )
                                        sib_period = (
                                            int(sib_period.replace('rep', ''))
                                            // 2
                                        )

                                        num_segments = extension_sib[
                                            'schedulingInfo'
                                        ]['scheduling'].get('segCount', 1)

                                        sib_schedule = SIBSchedule(
                                            sib_period,
                                            sib_position,
                                            num_segments,
                                        )

                                        self.bearer_to_sib_schedule_to_sib_type[
                                            radio_bearer
                                        ][sib_schedule] = sib_type
