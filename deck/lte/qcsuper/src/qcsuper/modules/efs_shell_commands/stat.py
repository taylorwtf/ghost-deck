#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-

from argparse import ArgumentParser, _SubParsersAction, Namespace
from struct import pack, unpack, calcsize
from typing import List, Dict, Optional
from datetime import datetime

from ._base_efs_shell_command import BaseEfsShellCommand
from ...inputs._base_input import message_id_to_name
from ...protocol.subsystems import *
from ...protocol.messages import *
from ...protocol.efs2 import *
from os import strerror


class StatCommand(BaseEfsShellCommand):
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
            'stat',
            description='View meta-information about a given file or directory in the remote EFS filesystem.',
        )

        argument_parser.add_argument('path', nargs='?', default='/')

        return argument_parser

    def execute_command(self, diag_input, args: Namespace):
        encoded_path: bytes = (
            args.path.encode('latin1')
            .decode('unicode_escape')
            .encode('latin1')
            + b'\x00'
        )

        stat_result = self.send_efs2_request(
            diag_input,
            EFS2_DIAG_STAT,
            '<BH7i',
            'STAT',
            req_body=encoded_path,
        )
        if stat_result is None:
            return

        (
            cmd_subsystem_id,
            subcommand_code,
            errno,
            mode,
            size,
            num_links,
            atime,
            mtime,
            ctime,
        ), _ = stat_result

        if errno:
            print(
                'Error executing STAT: %s'
                % (EFS2_ERROR_CODES.get(errno) or strerror(errno))
            )
            return

        special_flags: List[str] = []
        if mode & 0o4000:
            special_flags.append('(setuid)')  # S_ISUID - Set UID on execution.
        if mode & 0o2000:
            special_flags.append('(setgid)')  # S_ISGID - Set GID on execution.
        if mode & 0o1000:
            special_flags.append(
                '(sticky)'
            )  # S_ISVTX - Sticky (HIDDEN attribute in HFAT)

        file_rights = ''
        for shift in range(8, -1, -1):  # (1<<8) == 0o400, ...
            file_rights += (
                'rwx'[(8 - shift) % 3] if (mode & (1 << shift)) else '-'
            )

        # Resolve the symbolic file of the concerned file if needed

        real_path: Optional[str] = None

        if mode & 0o170000 == 0o120000:  # S_IFLNK
            readlink_result = self.send_efs2_request(
                diag_input,
                EFS2_DIAG_READLINK,
                '<BHI',
                'READLINK',
                req_body=encoded_path,
            )
            if readlink_result is None:
                return

            (cmd_subsystem_id, subcommand_code, errno), raw_real_path = (
                readlink_result
            )

            if errno:
                print(
                    'Error executing READLINK: %s'
                    % (EFS2_ERROR_CODES.get(errno) or strerror(errno))
                )
                return

            real_path = raw_real_path.rstrip(b'\x00').decode('latin1')

        print()

        for row, value in {
            'File type': EFS2_FILE_TYPES.get(mode & 0o170000, 'Unknown'),
            'Special flags': ' '.join(special_flags),
            'File rights': file_rights,
            'File name': repr(args.path)
            + ((' -> ' + repr(real_path)) if real_path else ''),
            'Number of entries'
            if mode & 0o170000 == 0o040000
            else 'File size': str(size),  # Directory (S_IFDIR)
            'Number of links on the filesystem': str(num_links),
            'Modification time': datetime.fromtimestamp(mtime).strftime(
                '%Y-%m-%d %H:%M:%S'
            ),
            'Access time': datetime.fromtimestamp(atime).strftime(
                '%Y-%m-%d %H:%M:%S'
            ),  # Was taking too much horizontal space
            'Creation time': datetime.fromtimestamp(ctime).strftime(
                '%Y-%m-%d %H:%M:%S'
            ),
        }.items():
            if value:
                print(' - %s: %s' % (row, value))

        print()
