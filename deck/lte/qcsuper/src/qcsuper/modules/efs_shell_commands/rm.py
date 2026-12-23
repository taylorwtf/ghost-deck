#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-

from argparse import ArgumentParser, _SubParsersAction, Namespace
from os.path import basename, dirname, expanduser, exists, isdir
from struct import pack, unpack, calcsize
from typing import List, Dict, Optional
from os import strerror, getcwd
from datetime import datetime

from ._base_efs_shell_command import BaseEfsShellCommand
from ...inputs._base_input import message_id_to_name
from ...protocol.subsystems import *
from ...protocol.messages import *
from ...protocol.efs2 import *


class RmCommand(BaseEfsShellCommand):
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
            'rm',
            description='This will delete/unlink a file, link or empty directory present on the remote EFS. It will not remove a non-empty directory.',
        )

        argument_parser.add_argument('path')

        return argument_parser

    def execute_command(self, diag_input, args: Namespace):
        # First, emit an lstat() (EFS2_DIAG_LSTAT) call in order to understand
        # whether the remote path input by the user is a directory or not

        is_directory: bool = False
        encoded_path = (
            args.path.encode('latin1')
            .decode('unicode_escape')
            .encode('latin1')
            + b'\x00'
        )

        lstat_result = self.send_efs2_request(
            diag_input,
            EFS2_DIAG_LSTAT,
            '<BH5i',
            'LSTAT',
            req_body=encoded_path,
        )
        if lstat_result is None:
            return

        (
            cmd_subsystem_id,
            subcommand_code,
            errno,
            file_mode,
            atime,
            mtime,
            ctime,
        ), _ = lstat_result

        if errno:
            print(
                'Error executing LSTAT: %s'
                % (EFS2_ERROR_CODES.get(errno) or strerror(errno))
            )
            return

        if file_mode & 0o170000 == 0o040000:  # S_IFDIR
            is_directory = True

        op_name = 'RMDIR' if is_directory else 'UNLINK'
        remove_result = self.send_efs2_request(
            diag_input,
            EFS2_DIAG_RMDIR if is_directory else EFS2_DIAG_UNLINK,
            '<BHi',
            op_name,
            req_body=encoded_path,
        )
        if remove_result is None:
            return

        (cmd_subsystem_id, subcommand_code, errno), _ = remove_result

        if errno:
            print(
                'Error executing %s: %s'
                % (
                    op_name,
                    EFS2_ERROR_CODES.get(errno) or strerror(errno),
                )
            )
            return
