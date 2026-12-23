from argparse import ArgumentParser, _SubParsersAction, Namespace
from os import strerror
from struct import calcsize, pack, unpack
from typing import Optional, Tuple

from ...inputs._base_input import message_id_to_name
from ...protocol.efs2 import (
    EFS2_DIAG_CLOSE,
    EFS2_DIAG_CLOSEDIR,
    EFS2_ERROR_CODES,
)
from ...protocol.messages import DIAG_SUBSYS_CMD_F
from ...protocol.subsystems import (
    DIAG_SUBSYS_FS,
    DIAG_SUBSYS_FS_ALTERNATE,
)


def resolve_efs_subsys_code(fs_type: str) -> int:
    if fs_type == 'efs':
        return DIAG_SUBSYS_FS
    if fs_type == 'efs2':
        return DIAG_SUBSYS_FS_ALTERNATE
    raise ValueError('Invalid filesystem type specified.')


def send_efs2_request(
    diag_input,
    fs_type: str,
    subcommand: int,
    resp_struct_fmt: str,
    op_name: str,
    req_body: bytes = b'',
    print_errors: bool = True,
) -> Optional[Tuple[Tuple, bytes]]:
    subsys_code = resolve_efs_subsys_code(fs_type)
    opcode, payload = diag_input.send_recv(
        DIAG_SUBSYS_CMD_F,
        pack('<BH', subsys_code, subcommand) + req_body,
        accept_error=True,
    )

    if opcode != DIAG_SUBSYS_CMD_F:
        if print_errors:
            print(
                'Error executing %s: %s received with payload "%s"'
                % (
                    op_name,
                    message_id_to_name.get(opcode, opcode),
                    repr(payload),
                )
            )
        return None

    resp_struct_size = calcsize(resp_struct_fmt)
    if len(payload) < resp_struct_size:
        if print_errors:
            print(
                'Error executing %s: truncated response payload "%s"'
                % (op_name, repr(payload))
            )
        return None

    unpacked = unpack(resp_struct_fmt, payload[:resp_struct_size])
    return unpacked, payload[resp_struct_size:]


def close_efs2_handle(
    diag_input,
    fs_type: str,
    handle_fd: int,
    is_dir: bool = False,
) -> bool:
    subcommand = EFS2_DIAG_CLOSEDIR if is_dir else EFS2_DIAG_CLOSE
    op_name = 'CLOSEDIR' if is_dir else 'CLOSE'
    result = send_efs2_request(
        diag_input,
        fs_type,
        subcommand,
        '<BHi',
        op_name,
        req_body=pack('<i', handle_fd),
    )
    if result is None:
        return False

    (cmd_subsystem_id, subcommand_code, errno), _ = result
    if errno:
        print(
            'Error executing %s: %s'
            % (op_name, EFS2_ERROR_CODES.get(errno) or strerror(errno))
        )
        return False

    return True


class BaseEfsShellCommand:
    # Initialization method, add an attribute used to store the file system type
    def __init__(self, fs_type='efs'):
        self.fs_type = fs_type

    def get_subsys_code(self) -> int:
        return resolve_efs_subsys_code(self.fs_type)

    def send_efs2_request(
        self,
        diag_input,
        subcommand: int,
        resp_struct_fmt: str,
        op_name: str,
        req_body: bytes = b'',
        print_errors: bool = True,
    ) -> Optional[Tuple[Tuple, bytes]]:
        return send_efs2_request(
            diag_input,
            self.fs_type,
            subcommand,
            resp_struct_fmt,
            op_name,
            req_body=req_body,
            print_errors=print_errors,
        )

    def close_efs2_handle(
        self,
        diag_input,
        handle_fd: int,
        is_dir: bool = False,
    ) -> bool:
        return close_efs2_handle(
            diag_input,
            self.fs_type,
            handle_fd,
            is_dir=is_dir,
        )

    def get_argument_parser(
        self, subparsers_object: _SubParsersAction
    ) -> ArgumentParser:

        pass

    def execute_command(self, diag_input, args: Namespace):
        pass
