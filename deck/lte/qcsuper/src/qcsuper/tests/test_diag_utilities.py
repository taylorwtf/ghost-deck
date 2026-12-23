#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from argparse import Namespace
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from os.path import dirname, join, realpath
from struct import pack, unpack
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import MagicMock, patch

TESTS_DIR = dirname(realpath(__file__))
MODULE_DIR = dirname(TESTS_DIR)
SRC_DIR = dirname(MODULE_DIR)

if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from qcsuper.modules._utils import FileOrHexStringType, FileType
from qcsuper.modules.efs_shell_commands.cat import CatCommand
from qcsuper.modules.efs_shell_commands.get import GetCommand
from qcsuper.modules.efs_shell_commands.ln import LnCommand
from qcsuper.modules.efs_shell_commands.ls import LsCommand
from qcsuper.modules.efs_shell_commands.put import PutCommand
from qcsuper.modules.efs_shell_commands.stat import StatCommand
from qcsuper.modules.info import InfoRetriever
from qcsuper.modules.memory_dump import MemoryDumper
from qcsuper.protocol.efs2 import (
    EFS2_DIAG_CLOSE,
    EFS2_DIAG_CLOSEDIR,
    EFS2_DIAG_OPEN,
    EFS2_DIAG_OPENDIR,
    EFS2_DIAG_READ,
    EFS2_DIAG_READDIR,
    EFS2_DIAG_READLINK,
    EFS2_DIAG_STAT,
    EFS2_DIAG_SYMLINK,
    EFS2_DIAG_WRITE,
)
from qcsuper.protocol.messages import (
    DIAG_BAD_CMD_F,
    DIAG_BAD_PARM_F,
    DIAG_DIAG_VER_F,
    DIAG_ESN_F,
    DIAG_EXT_BUILD_ID_F,
    DIAG_PEEKB_F,
    DIAG_SUBSYS_CMD_F,
    DIAG_VERNO_F,
)
from qcsuper.protocol.subsystems import (
    DIAG_SUBSYS_FS,
    DIAG_SUBSYS_FS_ALTERNATE,
)


class EfsShellCommandTests(TestCase):
    def test_get_short_reads_assemble_full_file(self):
        remote_content = bytes([i % 251 for i in range(1536)])
        closed_fds = []

        def fake_send_recv(opcode, payload, accept_error=False):
            subsys, subcmd = unpack('<BH', payload[:3])
            if subcmd == EFS2_DIAG_OPEN:
                return DIAG_SUBSYS_CMD_F, pack('<BHIi', subsys, subcmd, 7, 0)
            if subcmd == EFS2_DIAG_READ:
                _, _, fd, _, offset = unpack('<BHiII', payload)
                chunk = remote_content[offset : offset + 512]
                # Append extra padding to ensure slicing to num_bytes_read.
                return (
                    DIAG_SUBSYS_CMD_F,
                    pack('<BHiIii', subsys, subcmd, fd, offset, len(chunk), 0)
                    + chunk
                    + b'TRAILING',
                )
            if subcmd == EFS2_DIAG_CLOSE:
                _, _, fd = unpack('<BHi', payload)
                closed_fds.append(fd)
                return DIAG_SUBSYS_CMD_F, pack('<BHi', subsys, subcmd, 0)
            raise AssertionError('Unexpected subcmd %r' % subcmd)

        diag_input = MagicMock()
        diag_input.send_recv.side_effect = fake_send_recv

        with TemporaryDirectory() as tmpdir:
            local_dst = join(tmpdir, 'out.bin')
            args = Namespace(remote_src='/nv/test.bin', local_dst=local_dst)
            GetCommand(efs_type='efs').execute_command(diag_input, args)
            with open(local_dst, 'rb') as fh:
                self.assertEqual(fh.read(), remote_content)

        self.assertEqual(closed_fds, [7])

    def test_get_nonzero_errno_writes_zero_bytes(self):
        closed_fds = []

        def fake_send_recv(opcode, payload, accept_error=False):
            subsys, subcmd = unpack('<BH', payload[:3])
            if subcmd == EFS2_DIAG_OPEN:
                return DIAG_SUBSYS_CMD_F, pack('<BHIi', subsys, subcmd, 9, 0)
            if subcmd == EFS2_DIAG_READ:
                _, _, fd, _, offset = unpack('<BHiII', payload)
                return (
                    DIAG_SUBSYS_CMD_F,
                    pack('<BHiIii', subsys, subcmd, fd, offset, 4, 5)
                    + b'DATA',
                )
            if subcmd == EFS2_DIAG_CLOSE:
                _, _, fd = unpack('<BHi', payload)
                closed_fds.append(fd)
                return DIAG_SUBSYS_CMD_F, pack('<BHi', subsys, subcmd, 0)
            raise AssertionError('Unexpected subcmd %r' % subcmd)

        diag_input = MagicMock()
        diag_input.send_recv.side_effect = fake_send_recv

        with TemporaryDirectory() as tmpdir:
            local_dst = join(tmpdir, 'err.bin')
            args = Namespace(remote_src='/nv/err.bin', local_dst=local_dst)
            buf = StringIO()
            with redirect_stdout(buf):
                GetCommand(efs_type='efs').execute_command(diag_input, args)
            with open(local_dst, 'rb') as fh:
                self.assertEqual(fh.read(), b'')
            self.assertIn('Error executing READ', buf.getvalue())

        self.assertEqual(closed_fds, [9])

    def test_get_bad_opcode_and_truncated_payload(self):
        for bad_resp in [(DIAG_BAD_CMD_F, b''), (DIAG_SUBSYS_CMD_F, b'\x01')]:
            closed_fds = []

            def fake_send_recv(
                opcode, payload, accept_error=False, resp=bad_resp
            ):
                subsys, subcmd = unpack('<BH', payload[:3])
                if subcmd == EFS2_DIAG_OPEN:
                    return (
                        DIAG_SUBSYS_CMD_F,
                        pack('<BHIi', subsys, subcmd, 4, 0),
                    )
                if subcmd == EFS2_DIAG_READ:
                    return resp
                if subcmd == EFS2_DIAG_CLOSE:
                    _, _, fd = unpack('<BHi', payload)
                    closed_fds.append(fd)
                    return DIAG_SUBSYS_CMD_F, pack('<BHi', subsys, subcmd, 0)
                raise AssertionError('Unexpected subcmd %r' % subcmd)

            diag_input = MagicMock()
            diag_input.send_recv.side_effect = fake_send_recv

            with TemporaryDirectory() as tmpdir:
                local_dst = join(tmpdir, 'bad.bin')
                args = Namespace(remote_src='/nv/bad', local_dst=local_dst)
                buf = StringIO()
                with redirect_stdout(buf):
                    GetCommand(efs_type='efs').execute_command(
                        diag_input, args
                    )
                with open(local_dst, 'rb') as fh:
                    self.assertEqual(fh.read(), b'')
                self.assertIn('Error executing READ', buf.getvalue())

            self.assertEqual(closed_fds, [4])

    def test_cat_short_reads_assemble_full_file(self):
        remote_content = (b'A' * 512) + (b'B' * 512) + (b'C' * 512)

        def fake_send_recv(opcode, payload, accept_error=False):
            subsys, subcmd = unpack('<BH', payload[:3])
            if subcmd == EFS2_DIAG_OPEN:
                return DIAG_SUBSYS_CMD_F, pack('<BHIi', subsys, subcmd, 3, 0)
            if subcmd == EFS2_DIAG_READ:
                _, _, fd, _, offset = unpack('<BHiII', payload)
                chunk = remote_content[offset : offset + 512]
                return (
                    DIAG_SUBSYS_CMD_F,
                    pack('<BHiIii', subsys, subcmd, fd, offset, len(chunk), 0)
                    + chunk
                    + b'EXTRA',
                )
            if subcmd == EFS2_DIAG_CLOSE:
                return DIAG_SUBSYS_CMD_F, pack('<BHi', subsys, subcmd, 0)
            raise AssertionError('Unexpected subcmd %r' % subcmd)

        diag_input = MagicMock()
        diag_input.send_recv.side_effect = fake_send_recv

        buf = StringIO()
        with redirect_stdout(buf):
            CatCommand(efs_type='efs').execute_command(
                diag_input, Namespace(path='/nv/text.txt')
            )
        self.assertEqual(buf.getvalue().strip(), remote_content.decode('utf8'))

    def test_cat_nonzero_errno_and_bad_opcode(self):
        for bad_read in [
            (
                DIAG_SUBSYS_CMD_F,
                pack('<BHiIii', DIAG_SUBSYS_FS, EFS2_DIAG_READ, 3, 0, 4, 5)
                + b'ABCD',
            ),
            (DIAG_BAD_CMD_F, b''),
            (DIAG_SUBSYS_CMD_F, b'\x00\x01'),
        ]:

            def fake_send_recv(
                opcode, payload, accept_error=False, resp=bad_read
            ):
                subsys, subcmd = unpack('<BH', payload[:3])
                if subcmd == EFS2_DIAG_OPEN:
                    return (
                        DIAG_SUBSYS_CMD_F,
                        pack('<BHIi', subsys, subcmd, 3, 0),
                    )
                if subcmd == EFS2_DIAG_READ:
                    return resp
                if subcmd == EFS2_DIAG_CLOSE:
                    return DIAG_SUBSYS_CMD_F, pack('<BHi', subsys, subcmd, 0)
                raise AssertionError('Unexpected subcmd %r' % subcmd)

            diag_input = MagicMock()
            diag_input.send_recv.side_effect = fake_send_recv

            buf = StringIO()
            with redirect_stdout(buf):
                CatCommand(efs_type='efs').execute_command(
                    diag_input, Namespace(path='/nv/text.txt')
                )
            output = buf.getvalue()
            self.assertIn('Error executing READ', output)
            self.assertNotIn('ABCD', output)

    def test_put_partial_writes_transfer_all_bytes(self):
        source_data = bytes([(i * 7) % 256 for i in range(1500)])
        remote_buf = bytearray()
        closed_fds = []

        def fake_send_recv(opcode, payload, accept_error=False):
            subsys, subcmd = unpack('<BH', payload[:3])
            if subcmd == EFS2_DIAG_STAT:
                return (
                    DIAG_SUBSYS_CMD_F,
                    pack('<BH7i', subsys, subcmd, 2, 0, 0, 0, 0, 0, 0),
                )
            if subcmd == EFS2_DIAG_OPEN:
                return DIAG_SUBSYS_CMD_F, pack('<BHIi', subsys, subcmd, 11, 0)
            if subcmd == EFS2_DIAG_WRITE:
                _, _, fd, offset = unpack('<BHiI', payload[:11])
                data = payload[11:]
                accepted = data[:512]
                if len(remote_buf) < offset + len(accepted):
                    remote_buf.extend(
                        b'\x00' * (offset + len(accepted) - len(remote_buf))
                    )
                remote_buf[offset : offset + len(accepted)] = accepted
                return (
                    DIAG_SUBSYS_CMD_F,
                    pack(
                        '<BHiIii',
                        subsys,
                        subcmd,
                        fd,
                        offset,
                        len(accepted),
                        0,
                    ),
                )
            if subcmd == EFS2_DIAG_CLOSE:
                _, _, fd = unpack('<BHi', payload)
                closed_fds.append(fd)
                return DIAG_SUBSYS_CMD_F, pack('<BHi', subsys, subcmd, 0)
            raise AssertionError('Unexpected subcmd %r' % subcmd)

        diag_input = MagicMock()
        diag_input.send_recv.side_effect = fake_send_recv

        with TemporaryDirectory() as tmpdir:
            local_src = join(tmpdir, 'in.bin')
            with open(local_src, 'wb') as fh:
                fh.write(source_data)
            args = Namespace(local_src=local_src, remote_dst='/nv/in.bin')
            PutCommand(efs_type='efs').execute_command(diag_input, args)

        self.assertEqual(bytes(remote_buf), source_data)
        self.assertEqual(closed_fds, [11])

    def test_put_aborts_on_zero_or_oversized_write_count(self):
        for bad_count in (0, -1, 2048):
            closed_fds = []
            write_calls = 0

            def fake_send_recv(
                opcode, payload, accept_error=False, count=bad_count
            ):
                nonlocal write_calls
                subsys, subcmd = unpack('<BH', payload[:3])
                if subcmd == EFS2_DIAG_STAT:
                    return (
                        DIAG_SUBSYS_CMD_F,
                        pack('<BH7i', subsys, subcmd, 2, 0, 0, 0, 0, 0, 0),
                    )
                if subcmd == EFS2_DIAG_OPEN:
                    return (
                        DIAG_SUBSYS_CMD_F,
                        pack('<BHIi', subsys, subcmd, 12, 0),
                    )
                if subcmd == EFS2_DIAG_WRITE:
                    write_calls += 1
                    _, _, fd, offset = unpack('<BHiI', payload[:11])
                    return (
                        DIAG_SUBSYS_CMD_F,
                        pack('<BHiIii', subsys, subcmd, fd, offset, count, 0),
                    )
                if subcmd == EFS2_DIAG_CLOSE:
                    _, _, fd = unpack('<BHi', payload)
                    closed_fds.append(fd)
                    return DIAG_SUBSYS_CMD_F, pack('<BHi', subsys, subcmd, 0)
                raise AssertionError('Unexpected subcmd %r' % subcmd)

            diag_input = MagicMock()
            diag_input.send_recv.side_effect = fake_send_recv

            with TemporaryDirectory() as tmpdir:
                local_src = join(tmpdir, 'in.bin')
                with open(local_src, 'wb') as fh:
                    fh.write(b'x' * 128)
                args = Namespace(local_src=local_src, remote_dst='/nv/in.bin')
                buf = StringIO()
                with redirect_stdout(buf):
                    PutCommand(efs_type='efs').execute_command(
                        diag_input, args
                    )
                self.assertIn('Error executing WRITE', buf.getvalue())

            self.assertEqual(write_calls, 1)
            self.assertEqual(closed_fds, [12])

    def test_ln_packs_valid_symlink_packet(self):
        for efs_type, expected_subsys in (
            ('efs', DIAG_SUBSYS_FS),
            ('efs2', DIAG_SUBSYS_FS_ALTERNATE),
        ):
            sent = []

            def fake_send_recv(opcode, payload, accept_error=False):
                sent.append((opcode, payload))
                subsys, subcmd = unpack('<BH', payload[:3])
                return DIAG_SUBSYS_CMD_F, pack('<BHi', subsys, subcmd, 0)

            diag_input = MagicMock()
            diag_input.send_recv.side_effect = fake_send_recv

            args = Namespace(
                remote_target='/nv/target', remote_newlink='/nv/link'
            )
            LnCommand(efs_type=efs_type).execute_command(diag_input, args)

            self.assertEqual(len(sent), 1)
            opcode, payload = sent[0]
            self.assertEqual(opcode, DIAG_SUBSYS_CMD_F)
            self.assertEqual(
                payload,
                pack('<BH', expected_subsys, EFS2_DIAG_SYMLINK)
                + b'/nv/target\x00/nv/link\x00',
            )

    def test_ls_joins_directory_path_for_readlink(self):
        readlink_paths = []

        def fake_send_recv(opcode, payload, accept_error=False):
            subsys, subcmd = unpack('<BH', payload[:3])
            if subcmd == EFS2_DIAG_OPENDIR:
                return DIAG_SUBSYS_CMD_F, pack('<BHIi', subsys, subcmd, 5, 0)
            if subcmd == EFS2_DIAG_READDIR:
                _, _, dir_fd, seq = unpack('<BHIi', payload)
                if seq == 1:
                    return (
                        DIAG_SUBSYS_CMD_F,
                        pack(
                            '<BHI8i',
                            subsys,
                            subcmd,
                            dir_fd,
                            seq,
                            0,
                            0,
                            0o120777,
                            0,
                            0,
                            0,
                            0,
                        )
                        + b'mylink\x00',
                    )
                return (
                    DIAG_SUBSYS_CMD_F,
                    pack(
                        '<BHI8i',
                        subsys,
                        subcmd,
                        dir_fd,
                        seq,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                        0,
                    )
                    + b'\x00',
                )
            if subcmd == EFS2_DIAG_READLINK:
                readlink_paths.append(payload[3:])
                return (
                    DIAG_SUBSYS_CMD_F,
                    pack('<BHI', subsys, subcmd, 0) + b'/nv/real_target\x00',
                )
            if subcmd == EFS2_DIAG_CLOSEDIR:
                return DIAG_SUBSYS_CMD_F, pack('<BHi', subsys, subcmd, 0)
            raise AssertionError('Unexpected subcmd %r' % subcmd)

        diag_input = MagicMock()
        diag_input.send_recv.side_effect = fake_send_recv

        buf = StringIO()
        with redirect_stdout(buf):
            LsCommand(efs_type='efs').execute_command(
                diag_input, Namespace(path='/nv/item_files')
            )

        self.assertEqual(readlink_paths, [b'/nv/item_files/mylink\x00'])
        self.assertIn('/nv/real_target', buf.getvalue())

    def test_stat_handles_bad_cmd_and_truncated_payload(self):
        for resp in [(DIAG_BAD_CMD_F, b'\x00'), (DIAG_SUBSYS_CMD_F, b'\x01')]:
            diag_input = MagicMock()
            diag_input.send_recv.return_value = resp

            buf = StringIO()
            with redirect_stdout(buf):
                StatCommand(efs_type='efs').execute_command(
                    diag_input, Namespace(path='/nv/item')
                )
            self.assertIn('Error executing STAT', buf.getvalue())


class CliHelperTests(TestCase):
    def test_filetype_preserves_append_mode_after_dev_stdout(self):
        ft = FileType('ab')

        with patch('builtins.open', return_value=BytesIO()) as mock_open:
            stdout_fh = ft('/dev/stdout')
            stdout_fh.close()
            mock_open.assert_called_once_with('/dev/stdout', 'wb')

        self.assertEqual(ft.mode, 'ab')

        with TemporaryDirectory() as tmpdir:
            capture_path = join(tmpdir, 'capture.pcap')
            with open(capture_path, 'wb') as fh:
                fh.write(b'HEADER')

            fh = ft(capture_path)
            try:
                self.assertTrue(fh.appending_to_file)
                fh.write(b'TAIL')
            finally:
                fh.close()

            with open(capture_path, 'rb') as fh:
                self.assertEqual(fh.read(), b'HEADERTAIL')

    def test_file_or_hex_string_type_rejects_non_hex_filename(self):
        parser_type = FileOrHexStringType()

        with self.assertRaises(FileNotFoundError):
            parser_type('ab_missing.dlf')

        with self.assertRaises(FileNotFoundError):
            parser_type('   ')

        bio = parser_type('de ad be ef')
        self.assertEqual(bio.read(), b'\xde\xad\xbe\xef')


class MemoryDumperTests(TestCase):
    def test_backward_scan_clamps_at_zero_without_underflow(self):
        seen_addresses = []
        first_zero_failed = False

        def fake_send_recv(opcode, payload, accept_error=False):
            nonlocal first_zero_failed
            self.assertEqual(opcode, DIAG_PEEKB_F)
            addr, length = unpack('<IH', payload)
            self.assertEqual(length, 16)
            seen_addresses.append(addr)

            # Fail first probe at 0x0 to enter LOOKING_FORWARD_1000_BY_1000,
            # then make 0x0..0x1010 readable so backward scan reaches 0x0.
            if addr == 0x0 and not first_zero_failed:
                first_zero_failed = True
                return DIAG_BAD_PARM_F, b''
            if 0x0 <= addr < 0x1020:
                return DIAG_PEEKB_F, pack('<IH16s', addr, 16, b'\xaa' * 16)
            return DIAG_BAD_PARM_F, b''

        diag_input = MagicMock()
        diag_input.send_recv.side_effect = fake_send_recv

        with TemporaryDirectory() as tmpdir:
            dumper = MemoryDumper(diag_input, tmpdir, 0x0, 0x1020)
            with redirect_stdout(StringIO()):
                dumper.on_init()

            chunk_path = join(tmpdir, 'chunk_00000000')
            with open(chunk_path, 'rb') as fh:
                self.assertEqual(len(fh.read()), 0x1020)

        self.assertTrue(all(addr >= 0 for addr in seen_addresses))

    def test_malformed_peek_payload_exits_cleanly(self):
        for bad_payload in [
            b'\x00\x01\x02',
            pack('<IH16s', 0xDEAD, 16, b'\x00' * 16),
            pack('<IH16s', 0x0, 8, b'\x00' * 16),
        ]:
            diag_input = MagicMock()
            diag_input.send_recv.return_value = (DIAG_PEEKB_F, bad_payload)

            with TemporaryDirectory() as tmpdir:
                dumper = MemoryDumper(diag_input, tmpdir, 0x0, 0x20)
                buf = StringIO()
                with redirect_stdout(buf):
                    dumper.on_init()
                self.assertIn('Unexpected DIAG_PEEKB_F', buf.getvalue())


class InfoRetrieverTests(TestCase):
    def test_handles_truncated_and_single_nul_payloads(self):
        ext_build_single_nul = (
            pack('<B2xII', 2, 0x20001000, 0x1234) + b'BUILD_ID\xff\x00'
        )
        responses = {
            DIAG_VERNO_F: (DIAG_VERNO_F, b'SHORT'),
            DIAG_EXT_BUILD_ID_F: (DIAG_EXT_BUILD_ID_F, ext_build_single_nul),
            DIAG_DIAG_VER_F: (DIAG_DIAG_VER_F, b'\x01'),
            DIAG_ESN_F: (DIAG_ESN_F, b'\x01\x02'),
        }

        diag_input = MagicMock()
        diag_input.send_recv.side_effect = lambda op, pl, accept_error=False: (
            responses[op]
        )

        buf = StringIO()
        with redirect_stdout(buf):
            InfoRetriever(diag_input).on_init()

        output = buf.getvalue()
        self.assertIn('Firmware build ID', output)
        self.assertIn('BUILD_ID', output)

    def test_handles_zero_nul_and_truncated_ext_build_id(self):
        responses = {
            DIAG_VERNO_F: (DIAG_VERNO_F, b'\x80' * 54),
            DIAG_EXT_BUILD_ID_F: (
                DIAG_EXT_BUILD_ID_F,
                pack('<B2xII', 1, 0x00010002, 10) + b'NO_NUL_BUILD',
            ),
            DIAG_DIAG_VER_F: (DIAG_DIAG_VER_F, pack('<H', 8)),
            DIAG_ESN_F: (DIAG_ESN_F, pack('<I', 123456)),
        }

        diag_input = MagicMock()
        diag_input.send_recv.side_effect = lambda op, pl, accept_error=False: (
            responses[op]
        )

        buf = StringIO()
        with redirect_stdout(buf):
            InfoRetriever(diag_input).on_init()

        output = buf.getvalue()
        self.assertIn('NO_NUL_BUILD', output)
        self.assertIn('Diag version', output)
        self.assertIn('123456', output)
