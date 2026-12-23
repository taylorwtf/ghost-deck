#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-

from os.path import basename, realpath, dirname, expanduser, exists, isdir
from argparse import ArgumentParser, _SubParsersAction, Namespace
from struct import pack, unpack, calcsize
from typing import List, Dict, Optional
from os import strerror, getcwd
from datetime import datetime

from ._base_efs_shell_command import BaseEfsShellCommand
from ...inputs._base_input import message_id_to_name
from ...protocol.subsystems import *
from ...protocol.messages import *
from ...protocol.efs2 import *


class GetCommand(BaseEfsShellCommand):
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
            'get',
            description="Read a file in the EFS, and download it to the disk to the specified location (to the shell's current directory if not specified.",
        )

        argument_parser.add_argument('remote_src')
        argument_parser.add_argument('local_dst', nargs='?')

        return argument_parser

    def execute_command(self, diag_input, args: Namespace):
        self.get_subsys_code()
        remote_src: str = args.remote_src
        local_dst: str = expanduser(
            args.local_dst or (getcwd() + '/' + basename(remote_src))
        )

        if exists(local_dst) and isdir(local_dst):
            local_dst += '/' + basename(remote_src)

        if not exists(realpath(dirname(local_dst))):
            print('Error: "%s": No such file or directory' % local_dst)
            return

        result = self.send_efs2_request(
            diag_input,
            EFS2_DIAG_OPEN,
            '<BHIi',
            'OPEN',
            req_body=pack(
                '<ii',
                0x0,  # oflag - "O_RDONLY"
                0,  # mode (ignored)
            )
            + remote_src.encode('latin1')
            .decode('unicode_escape')
            .encode('latin1')
            + b'\x00',
        )
        if result is None:
            return

        (cmd_subsystem_id, subcommand_code, file_fd, errno), _ = result

        if errno:
            print(
                'Error executing OPEN: %s'
                % (EFS2_ERROR_CODES.get(errno) or strerror(errno))
            )
            return

        try:  # try/finally block for remotely closing the file opened with the "EFS2_DIAG_OPEN" command in all cases:
            BYTES_TO_READ = 1024

            with open(local_dst, 'wb') as output_file:
                while True:
                    result = self.send_efs2_request(
                        diag_input,
                        EFS2_DIAG_READ,
                        '<BHiIii',
                        'READ',
                        req_body=pack(
                            '<iII',
                            file_fd,  # File descriptor to read from
                            BYTES_TO_READ,  # Bytes to read at once
                            output_file.tell(),  # Offset where to read
                        ),
                    )
                    if result is None:
                        return

                    (
                        cmd_subsystem_id,
                        subcommand_code,
                        file_fd,
                        offset,
                        num_bytes_read,
                        errno,
                    ), trailing = result

                    if errno:
                        print(
                            'Error executing READ: %s'
                            % (EFS2_ERROR_CODES.get(errno) or strerror(errno))
                        )
                        return

                    if num_bytes_read < 0:
                        print(
                            'Error executing READ: invalid byte count %d'
                            % num_bytes_read
                        )
                        return

                    read_data: bytes = trailing[:num_bytes_read]

                    if num_bytes_read == 0 or len(read_data) == 0:
                        break  # EOF was reached

                    output_file.write(read_data)

        finally:
            self.close_efs2_handle(diag_input, file_fd)
