#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from struct import pack, unpack_from, calcsize
from logging import warning, info
from ..protocol.log_types import *
from ..protocol.messages import *
from time import sleep

"""
    This module exposes a class from which a module may inherit in order to
    enable logging packets.
"""

"""
    Definitions:

    * A "log" is a packet containing debugging information sent asynchronously
      through Diag by the baseband, as a raw binary structure, at the condition
      that the user has registered interest for this log or category of logs.

    * A "log code" is a 16-bit value referencing a specific binary structure
      that may be send through a log. Example: WCDMA_SIGNALLING_MESSAGE (0x412f)
      contains raw 3G signalling packets, with a small proprietary header.
    
    * A "log type" is the made up of the high 4-bits of the "log code", and
      encompass a broad range of logs. Example: WCDMA (0x4) for 3G-related logs.
    
    The user may register interest in log codes using a large bit mask, that
    is what this module does.
"""

LOG_CONFIG_RETRIEVE_ID_RANGES_OP = 1
LOG_CONFIG_SET_MASK_OP = 3

LOG_CONFIG_SUCCESS_S = 0

"""
    The following list enumerate log types used by the --pcap-dump and
    --json-geo-dump modules, and is used to restrict the quantity of logs
    that QCSuper registers to the baseband device (otherwise the volume of
    logs could be huge and it would be good to avoid potential performance
    impact on untested environment).

    Before you add a new start using a new log type in this module, be sure
    to add it to the list below.
"""

TYPES_FOR_RAW_PACKET_LOGGING = [
    # Layer 2:
    LOG_GPRS_MAC_SIGNALLING_MESSAGE_C,  # 0x5226
    # Layer 3:
    LOG_GSM_RR_SIGNALING_MESSAGE_C,  # 0x512f
    WCDMA_SIGNALLING_MESSAGE,  # 0x412f
    LOG_LTE_RRC_OTA_MSG_LOG_C,  # 0xb0c0
    LOG_NR_RRC_OTA_MSG_LOG_C,  # 0xb821
    # NAS:
    LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C,  # 0x713a
    LOG_LTE_NAS_ESM_OTA_IN_MSG_LOG_C,  # 0xb0e2
    LOG_LTE_NAS_ESM_OTA_OUT_MSG_LOG_C,  # 0xb0e3
    LOG_LTE_NAS_EMM_OTA_IN_MSG_LOG_C,  # 0xb0ec
    LOG_LTE_NAS_EMM_OTA_OUT_MSG_LOG_C,  # 0xb0ed
]

# User IP traffic (DPL):
# Data arrives on 0x11EB, but registering the extended Network IP codes
# is required to trigger DPL delivery on some basebands.
TYPES_FOR_IP_TRAFFIC_LOGGING = [
    LOG_DATA_PROTOCOL_LOGGING_C,  # 0x11eb
    LOG_DATA_PROTOCOL_LOGGING_NETWORK_IP_RM_TX_FULL_C,  # 0x1574
    LOG_DATA_PROTOCOL_LOGGING_NETWORK_IP_RM_RX_FULL_C,  # 0x1575
]


LOG_TYPE_NAMES = {
    0x1: '1X',
    0x4: 'WCDMA',
    0x5: 'GSM',
    0x6: 'LBS',
    0x7: 'UMTS',
    0x8: 'TDMA',
    0xA: 'DTV',
    0xB: 'APPS/LTE/WIMAX',
    0xC: 'DSP',
    0xD: 'TDSCDMA',
    0xF: 'TOOLS',
}


def build_log_mask(log_type, num_bits, allowed_codes=None, bit_value=1):
    """
    Build a Qualcomm Diag log bitmask for a single equipment ID (log_type).

    :param log_type: 4-bit equipment ID (0x0..0xF).
    :param num_bits: Highest valid item count reported by the baseband.
    :param allowed_codes: Iterable of 16-bit log codes to enable, or None for
        unrestricted logging (all bits set when bit_value=1).
    :param bit_value: 1 to enable matching bits, 0 to produce an all-zero mask.
    """
    num_bytes = (num_bits + 7) // 8
    if not bit_value or num_bits <= 0:
        return bytes(num_bytes)

    if allowed_codes is None:
        full_bytes, rem_bits = divmod(num_bits, 8)
        mask = bytearray(b'\xff' * full_bytes)
        if rem_bits:
            mask.append((1 << rem_bits) - 1)
        return bytes(mask)

    mask = bytearray(num_bytes)
    for code in allowed_codes:
        if (code >> 12) == log_type:
            bit_idx = code & 0x0FFF
            if bit_idx < num_bits:
                mask[bit_idx >> 3] |= 1 << (bit_idx & 7)
    return bytes(mask)


class EnableLogMixin:
    # When None, the module requests unrestricted logging across all supported
    # equipment IDs. Subclasses may override this with an iterable of 16-bit
    # log codes to restrict their requested mask.
    limit_registered_logs = None

    def on_init(self):
        # Log mask configuration is owned centrally by BaseInput.
        pass

    def _fill_log_mask(self, log_type, num_bits, bit_value=1):
        return build_log_mask(
            log_type,
            num_bits,
            allowed_codes=getattr(self, 'limit_registered_logs', None),
            bit_value=bit_value,
        )

    def on_deinit(self):
        # Log mask teardown/recomputation is owned centrally by BaseInput.
        pass
