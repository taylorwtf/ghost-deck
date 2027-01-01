#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from subprocess import Popen, PIPE
from os.path import expandvars, dirname, realpath
from os import makedirs, getenv, listdir
from traceback import print_exc
from shutil import copy2, which
from logging import warning
from sys import platform

from ..modules._enable_log_mixin import (
    EnableLogMixin,
    TYPES_FOR_RAW_PACKET_LOGGING,
    TYPES_FOR_IP_TRAFFIC_LOGGING,
)
from ..modules.decoded_sibs_dump import SibReassembler

MODULES_DIR = realpath(dirname(__file__))
SRC_WIRESHARK_PLUGIN_DIR = realpath(MODULES_DIR + '/wireshark_plugin')


try:
    from os import (
        setpgrp,
        getenv,
        setresgid,
        setresuid,
        setgroups,
        getgrouplist,
    )
    from pwd import getpwuid

    IS_UNIX = True

except Exception:
    IS_UNIX = False

from ..protocol.framing import (
    DPL_LOG_TYPES,
    DplReassembler,
    FramingError,
    PCAP_SNAPLEN,
    PcapRecordWriter,
    parse_gprs_mac_signalling,
    parse_gsm_rr_signalling,
    parse_lte_nas_ota,
    parse_lte_rrc_ota,
    parse_umts_nas_ota,
    parse_wcdma_signalling,
)
from ..protocol.log_types import *
from ..protocol.gsmtap import *

"""
    This module registers various diag LOG events, and tries to generate a
    PCAP of GSMTAP 2G, 3G, 4G or 5G frames from it.
    
    5G frames shall be decoded from a .PCAP or .DLF file only if
    the QCSuper Wireshark plugin is installed or loaded.
"""

_DPL_LOG_TYPES = DPL_LOG_TYPES

_WCDMA_GSMTAP_CHANNEL_MAP = {
    RRCLOG_SIG_UL_CCCH: GSMTAP_RRC_SUB_UL_CCCH_Message,
    RRCLOG_SIG_UL_DCCH: GSMTAP_RRC_SUB_UL_DCCH_Message,
    RRCLOG_SIG_DL_CCCH: GSMTAP_RRC_SUB_DL_CCCH_Message,
    RRCLOG_SIG_DL_DCCH: GSMTAP_RRC_SUB_DL_DCCH_Message,
    RRCLOG_SIG_DL_BCCH_BCH: GSMTAP_RRC_SUB_BCCH_BCH_Message,
    RRCLOG_SIG_DL_BCCH_FACH: GSMTAP_RRC_SUB_BCCH_FACH_Message,
    RRCLOG_SIG_DL_PCCH: GSMTAP_RRC_SUB_PCCH_Message,
    RRCLOG_SIG_DL_MCCH: GSMTAP_RRC_SUB_MCCH_Message,
    RRCLOG_SIG_DL_MSCH: GSMTAP_RRC_SUB_MSCH_Message,
}


class PcapDumper(EnableLogMixin):
    SNAPLEN = PCAP_SNAPLEN
    FLUSH_RECORD_INTERVAL = 16
    FLUSH_TIME_INTERVAL_S = 1.0

    def __init__(
        self,
        diag_input,
        pcap_file,
        reassemble_sibs,
        decrypt_nas,
        include_ip_traffic,
    ):
        self.pcap_file = pcap_file
        self._writer = PcapRecordWriter(
            pcap_file,
            snaplen=self.SNAPLEN,
            flush_record_interval=self.FLUSH_RECORD_INTERVAL,
            flush_time_interval_s=self.FLUSH_TIME_INTERVAL_S,
        )

        """
            Write a PCAP file header - https://wiki.wireshark.org/Development/LibpcapFileFormat#File_Format
        """

        if not self.pcap_file.appending_to_file:
            self._writer.write_global_header()

        self.diag_input = diag_input

        self.limit_registered_logs = list(TYPES_FOR_RAW_PACKET_LOGGING)
        if include_ip_traffic:
            self.limit_registered_logs += TYPES_FOR_IP_TRAFFIC_LOGGING

        self.current_rat = (
            None  # Radio access technology: "2g", "3g", "4g", "5g"
        )

        # Compose isolated per-instance DPL and optional WCDMA SIB reassemblers.
        self._dpl_reassembler = DplReassembler()
        self._dpl_reassembly = self._dpl_reassembler.buffers
        self._sib_reassembler = (
            SibReassembler(
                on_decoded_sib=self.on_decoded_sib,
                on_sib_decoding_error=self.on_sib_decoding_error,
            )
            if reassemble_sibs
            else None
        )

        self.reassemble_sibs = reassemble_sibs
        self.decrypt_nas = decrypt_nas
        self.include_ip_traffic = include_ip_traffic

        # Install the QCSuper Lua Wireshark plug-in, except if the
        # corresponding environment variable is set.

        self.install_wireshark_plugin()

    def install_wireshark_plugin(self):  # WIP

        # See: https://www.wireshark.org/docs/wsug_html_chunked/ChPluginFolders.html
        # See: https://docs.python.org/3/library/os.path.html#os.path.expandvars
        # See: https://docs.python.org/3/library/sys.html#sys.platform

        if getenv('DONT_INSTALL_WIRESHARK_PLUGIN'):
            return

        if platform in ('win32', 'cygwin'):
            DST_WIRESHARK_PLUGIN_DIR = expandvars(
                '%APPDATA%\\Wireshark\\plugins'
            )

        else:
            DST_WIRESHARK_PLUGIN_DIR = expandvars(
                '$HOME/.local/lib/wireshark/plugins'
            )

        if '%' in DST_WIRESHARK_PLUGIN_DIR or '$' in DST_WIRESHARK_PLUGIN_DIR:
            return  # Variable expansion did not work

        try:
            makedirs(DST_WIRESHARK_PLUGIN_DIR, exist_ok=True)

            for file_name in listdir(SRC_WIRESHARK_PLUGIN_DIR):
                copy2(
                    SRC_WIRESHARK_PLUGIN_DIR + '/' + file_name,
                    DST_WIRESHARK_PLUGIN_DIR + '/' + file_name,
                )

        except OSError:
            return  # Could not create or write to the Wireshark plug-in directory, non-fatal

    """
        Process a single log packet containing raw signalling or data traffic,
        to be encapsulated into GSMTAP and append to the PCAP
    """

    def on_log(self, log_type, log_payload, log_header, timestamp=0):

        if self._writer.closed:
            return

        packet = None
        wcdma_frame = None

        if log_type == WCDMA_SIGNALLING_MESSAGE:  # 0x412f
            try:
                wcdma_frame = parse_wcdma_signalling(log_payload)
            except FramingError as exc:
                warning(str(exc))
                return

            self.current_rat = '3g'
            if wcdma_frame is None:
                return

            gsmtap_channel_type = _WCDMA_GSMTAP_CHANNEL_MAP.get(
                wcdma_frame.channel_type
            )
            if gsmtap_channel_type is None:
                warning(
                    'Unknown log type received for WCDMA_SIGNALLING_MESSAGE: %d'
                    % wcdma_frame.channel_type
                )
                return

            packet = self._build_gsmtap_ip(
                GSMTAP_TYPE_UMTS_RRC,
                gsmtap_channel_type,
                wcdma_frame.payload,
                wcdma_frame.is_uplink,
            )

        elif log_type == LOG_GSM_RR_SIGNALING_MESSAGE_C:  # 0x512f
            try:
                frame = parse_gsm_rr_signalling(log_payload)
            except FramingError as exc:
                warning(str(exc))
                return

            self.current_rat = '2g'
            packet = self._build_gsmtap_ip(
                frame.interface_type,
                frame.gsmtap_channel_type,
                frame.payload,
                frame.is_uplink,
            )

        elif log_type == LOG_GPRS_MAC_SIGNALLING_MESSAGE_C:  # 0x5226
            try:
                frame = parse_gprs_mac_signalling(log_payload)
            except FramingError as exc:
                warning(str(exc))
                return

            self.current_rat = '2g'
            if frame is None:
                return

            packet = self._build_gsmtap_ip(
                GSMTAP_TYPE_UM,
                frame.gsmtap_channel_type,
                frame.payload,
                frame.is_uplink,
            )

        elif log_type == LOG_LTE_RRC_OTA_MSG_LOG_C:  # 0xb0c0
            try:
                frame = parse_lte_rrc_ota(log_payload)
            except FramingError as exc:
                warning(str(exc))
                return

            self.current_rat = '4g'
            if frame is None:
                return

            packet = self._build_gsmtap_ip(
                GSMTAP_TYPE_LTE_RRC,
                frame.gsmtap_channel_type,
                frame.payload,
                frame.is_uplink,
            )

        elif self.decrypt_nas and log_type in (
            LOG_LTE_NAS_ESM_OTA_IN_MSG_LOG_C,
            LOG_LTE_NAS_ESM_OTA_OUT_MSG_LOG_C,
            LOG_LTE_NAS_EMM_OTA_IN_MSG_LOG_C,
            LOG_LTE_NAS_EMM_OTA_OUT_MSG_LOG_C,
        ):  # 4G unencrypted NAS
            try:
                frame = parse_lte_nas_ota(log_type, log_payload)
            except FramingError as exc:
                warning(str(exc))
                return

            self.current_rat = '4g'
            packet = self._build_gsmtap_ip(
                GSMTAP_TYPE_LTE_NAS,
                GSMTAP_LTE_NAS_PLAIN,
                frame.payload,
                frame.is_uplink,
            )

        elif (
            self.include_ip_traffic and log_type in _DPL_LOG_TYPES
        ):  # DPL user-plane data
            reassembled = self._dpl_reassembler.process_fragment(
                log_payload, timestamp=timestamp
            )
            if reassembled is None:
                return
            timestamp, packet = reassembled

        elif (
            log_type == LOG_UMTS_NAS_OTA_MESSAGE_LOG_PACKET_C
        ):  # 0x713a - 2G/3G DTAP from NAS
            if (
                self.current_rat != '2g'
            ):  # Not needed in 3G, where this is already embedded in RRC
                return

            try:
                frame = parse_umts_nas_ota(log_payload)
            except FramingError as exc:
                warning(str(exc))
                return

            packet = self._build_gsmtap_ip(
                GSMTAP_TYPE_ABIS,
                GSMTAP_CHANNEL_SDCCH,
                frame.payload,
                frame.is_uplink,
            )

        elif (
            log_type == LOG_NR_RRC_OTA_MSG_LOG_C
        ):  # LOG_NR_RRC_OTA_MSG_LOG_C = 0xb821
            # WIP

            self.current_rat = '5g'

            packet = self._build_nr_rrc_log_ip(log_payload)

        if packet:
            self._write_pcap_record(timestamp, packet)

        # Also write a reassembled 3G SIB if present

        if self._sib_reassembler is not None and wcdma_frame is not None:
            self._sib_reassembler.process_wcdma_frame(
                wcdma_frame.channel_type,
                wcdma_frame.radio_bearer,
                wcdma_frame.payload,
                timestamp=timestamp,
                warn=warning,
            )

    """
        Callback to the be called by the inherited "DecodedSibsDumper" class
        if the user has passed the --reassemble-sibs argument.
        
        The --reassemble-sibs argument will reassemble SIBs into individual
        GSMTAP packets so that Wireshark can process them (it currently
        can't when embedded into RRC frames).
    """

    def on_decoded_sib(
        self, sib_type, sib_dict, sib_bytes, rrc_sfn, timestamp
    ):

        packet = sib_bytes

        is_uplink = False

        gsmtap_channel_type = {
            'masterInformationBlock': GSMTAP_RRC_SUB_MasterInformationBlock,
            'systemInformationBlockType1': GSMTAP_RRC_SUB_SysInfoType1,
            'systemInformationBlockType2': GSMTAP_RRC_SUB_SysInfoType2,
            'systemInformationBlockType3': GSMTAP_RRC_SUB_SysInfoType3,
            'systemInformationBlockType4': GSMTAP_RRC_SUB_SysInfoType4,
            'systemInformationBlockType5': GSMTAP_RRC_SUB_SysInfoType5,
            'systemInformationBlockType6': GSMTAP_RRC_SUB_SysInfoType6,
            'systemInformationBlockType7': GSMTAP_RRC_SUB_SysInfoType7,
            'systemInformationBlockType11': GSMTAP_RRC_SUB_SysInfoType11,
            'systemInformationBlockType12': GSMTAP_RRC_SUB_SysInfoType12,
            'systemInformationBlockType13': GSMTAP_RRC_SUB_SysInfoType13,
            'systemInformationBlockType13-1': GSMTAP_RRC_SUB_SysInfoType13_1,
            'systemInformationBlockType13-2': GSMTAP_RRC_SUB_SysInfoType13_2,
            'systemInformationBlockType13-3': GSMTAP_RRC_SUB_SysInfoType13_3,
            'systemInformationBlockType13-4': GSMTAP_RRC_SUB_SysInfoType13_4,
            'systemInformationBlockType14': GSMTAP_RRC_SUB_SysInfoType14,
            'systemInformationBlockType15': GSMTAP_RRC_SUB_SysInfoType15,
            'systemInformationBlockType15-1': GSMTAP_RRC_SUB_SysInfoType15_1,
            'systemInformationBlockType15-2': GSMTAP_RRC_SUB_SysInfoType15_2,
            'systemInformationBlockType15-3': GSMTAP_RRC_SUB_SysInfoType15_3,
            'systemInformationBlockType16': GSMTAP_RRC_SUB_SysInfoType16,
            'systemInformationBlockType17': GSMTAP_RRC_SUB_SysInfoType17,
            'systemInformationBlockType15-4': GSMTAP_RRC_SUB_SysInfoType15_4,
            'systemInformationBlockType18': GSMTAP_RRC_SUB_SysInfoType18,
            'schedulingBlock1': GSMTAP_RRC_SUB_SysInfoTypeSB1,
            'schedulingBlock2': GSMTAP_RRC_SUB_SysInfoTypeSB2,
            'systemInformationBlockType15-5': GSMTAP_RRC_SUB_SysInfoType15_5,
            'systemInformationBlockType5bis': GSMTAP_RRC_SUB_SysInfoType5bis,
            'systemInfoType11bis': GSMTAP_RRC_SUB_SysInfoType11bis,
            'systemInfoType15bis': GSMTAP_RRC_SUB_SysInfoType15bis,
            'systemInfoType15-1bis': GSMTAP_RRC_SUB_SysInfoType15_1bis,
            'systemInfoType15-2bis': GSMTAP_RRC_SUB_SysInfoType15_2bis,
            'systemInfoType15-3bis': GSMTAP_RRC_SUB_SysInfoType15_3bis,
            'systemInfoType15-6': GSMTAP_RRC_SUB_SysInfoType15_6,
            'systemInfoType15-7': GSMTAP_RRC_SUB_SysInfoType15_7,
            'systemInfoType15-8': GSMTAP_RRC_SUB_SysInfoType15_8,
            'systemInfoType19': GSMTAP_RRC_SUB_SysInfoType19,
            'systemInfoType15-2ter': GSMTAP_RRC_SUB_SysInfoType15_2ter,
            'systemInfoType20': GSMTAP_RRC_SUB_SysInfoType20,
            'systemInfoType21': GSMTAP_RRC_SUB_SysInfoType21,
            'systemInfoType22': GSMTAP_RRC_SUB_SysInfoType22,
        }[sib_type]

        packet = self._build_gsmtap_ip(
            GSMTAP_TYPE_UMTS_RRC, gsmtap_channel_type, packet, is_uplink
        )
        if packet is None:
            return

        self._write_pcap_record(timestamp, packet)

    def _build_gsmtap_ip(
        self, gsmtap_protocol, gsmtap_channel_type, payload, is_uplink
    ):
        try:
            return build_gsmtap_ip(
                gsmtap_protocol, gsmtap_channel_type, payload, is_uplink
            )
        except ValueError as exc:
            warning('Skipping oversized GSMTAP payload: %s' % exc)
            return None

    def _build_nr_rrc_log_ip(self, log_payload):
        try:
            return build_nr_rrc_log_ip(log_payload)
        except ValueError as exc:
            warning('Skipping oversized NR RRC payload: %s' % exc)
            return None

    def _write_pcap_record(self, timestamp, packet):
        if not self._writer.write_record(timestamp, packet):
            self.diag_input.remove_module(self)

    def on_sib_decoding_error(self, decoding_error):

        pass

    def flush(self):
        self._writer.flush()

    def close(self):
        self._writer.close()

    def __del__(self):

        if getattr(self, '_writer', None) is not None:
            self.close()


"""
    This is the same module, except that il will launch directly a FIFO to
    Wireshark rather than write the PCAP to a file
"""


class WiresharkLive(PcapDumper):
    def __init__(
        self, diag_input, reassemble_sibs, decrypt_nas, include_ip_traffic
    ):

        wireshark = (
            which('C:\\Program Files\\Wireshark\\Wireshark.exe')
            or which('C:\\Program Files (x86)\\Wireshark\\Wireshark.exe')
            or which('wireshark')
            or which('wireshark-gtk')
        )

        if not wireshark:
            raise Exception('Could not find Wireshark in $PATH')

        if not IS_UNIX:
            self.detach_process = None

        wireshark_pipe = Popen(
            [wireshark, '-k', '-i', '-'],
            stdin=PIPE,
            # stdout=DEVNULL,
            # stderr=STDOUT,
            preexec_fn=self.detach_process,
            bufsize=0,
        ).stdin

        wireshark_pipe.appending_to_file = False

        super().__init__(
            diag_input,
            wireshark_pipe,
            reassemble_sibs,
            decrypt_nas,
            include_ip_traffic,
        )

    """
        Executed when we launch a Wireshark process, after fork()
    """

    def detach_process(self):

        try:
            # Don't be hit by CTRL+C

            setpgrp()

            # Drop privileges if needed

            uid, gid = getenv('SUDO_UID'), getenv('SUDO_GID')

            if uid and gid:
                uid, gid = int(uid), int(gid)

                setgroups(getgrouplist(getpwuid(uid).pw_name, gid))

                setresgid(gid, gid, -1)

                setresuid(uid, uid, -1)

        except Exception:
            print_exc()
