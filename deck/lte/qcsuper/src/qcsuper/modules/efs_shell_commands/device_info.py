#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-

from argparse import ArgumentParser, _SubParsersAction, Namespace
from os.path import basename, dirname, expanduser, exists, isdir
from struct import pack, unpack, calcsize
from typing import List, Dict, Optional
from os import strerror, getcwd
from random import randint

from ._base_efs_shell_command import BaseEfsShellCommand
from ...inputs._base_input import message_id_to_name
from ...protocol.subsystems import *
from ...protocol.messages import *
from ...protocol.efs2 import *


class DeviceInfoCommand(BaseEfsShellCommand):
    # Add new parameter efs_type to the initialization method
    def __init__(self, efs_type=None):
        # Save efs_type for use by other methods of the class
        self.efs_type = efs_type
        # Call the parent class's initialization method, if necessary
        super().__init__(fs_type=efs_type)

    def get_argument_parser(
        self, subparsers_object: _SubParsersAction
    ) -> ArgumentParser:

        argument_parser = subparsers_object.add_parser(
            'device_info',
            description='Obtain information about the NOR/NAND device information underlying the EFS filesystem of the baseband.',
        )

        return argument_parser

    def execute_command(self, diag_input, args: Namespace):
        # Obtain the EFS underlying flash device information

        result = self.send_efs2_request(
            diag_input,
            EFS2_DIAG_DEV_INFO,
            '<BH7iB',
            'DEV_INFO',
        )
        if result is None:
            return

        (
            cmd_subsystem_id,
            subcommand_code,
            errno,
            num_blocks,
            pages_per_block,
            page_size,
            total_page_size,
            maker_id,
            device_id,
            device_type,
        ), raw_device_name = result

        if errno:
            print(
                'Error executing DEV_INFO: %s'
                % (EFS2_ERROR_CODES.get(errno) or strerror(errno))
            )
            return

        device_name: str = raw_device_name.rstrip(b'\x00').decode('utf8')

        print()
        print('Device information:')
        print('- Number of blocks: %d' % num_blocks)
        print('- Number of pages per block: %d' % pages_per_block)
        print('- Page size in bytes: %d' % page_size)
        print('- Total page size: %d' % total_page_size)
        print('- Device marker ID: %d' % maker_id)
        print('- Device ID: %d' % device_id)
        print('- Device type: ' + ('NAND' if device_type else 'NOR'))
        print('- Device name: %s' % device_name)
        print()
