#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from os import (
    access,
    R_OK,
    W_OK,
    X_OK,
    getenv,
    listdir,
    kill,
    makedirs,
    remove,
)
from subprocess import run, DEVNULL, PIPE, STDOUT, CalledProcessError
from logging import error, warning, info, debug
from os.path import exists, realpath, basename
import sys
from sys import platform, argv
from subprocess import Popen
from signal import SIGTERM
from serial import Serial
from shutil import which
from time import sleep

try:
    from os import setpgrp
except ImportError:
    setpgrp = None


try:
    from os import geteuid, execlp
except ImportError:
    geteuid = None

from ._hdlc_mixin import HdlcMixin
from ._base_input import BaseInput
from ..protocol.messages import *

"""
    This class implements reading Qualcomm DIAG data from an USB modem
    exposing a pseudo-serial port.
"""


class UsbModemPyserialConnector(HdlcMixin, BaseInput):
    """
    The constructor of the UsbModemPyserialConnector class checks
    that no process interferes with the serial port we're trying to
    connect to, then creates the serial port.

    It may create a temporary udev rule and restart ModemManager
    to prevent this interference.

    :param device (str): Name of the serial device (like "/dev/ttyHS2" on
        UNIX, or "COM1" on Windows)
    """

    MAX_FRAME_SIZE = 65536
    READ_CHUNK_SIZE = 4096

    @staticmethod
    def _is_potentially_interfering_process(proc_name: str) -> bool:
        proc_lower = proc_name.lower()
        return (
            'modemmanager' in proc_lower
            or 'qcsuper' in proc_lower
            or 'qcdm' in proc_lower
        )

    @staticmethod
    def _stdin_is_interactive() -> bool:
        stdin = sys.stdin
        if stdin is None or not hasattr(stdin, 'isatty'):
            return False
        try:
            return bool(stdin.isatty())
        except (OSError, ValueError):
            return False

    def _try_escalate(self):
        # Use root if non-root

        if geteuid and geteuid() != 0:
            for cmd in ['pkexec', 'sudo'] if getenv('DISPLAY') else ['sudo']:
                if which(cmd) and access(which(cmd), X_OK):
                    try:
                        execlp(cmd, cmd, *argv)
                    except OSError:
                        continue
                    exit()

    def __init__(self, device):
        self._disposed = False
        self.serial = None

        if platform not in ('win32', 'cygwin'):
            # Try to access the device

            if not exists(device):
                error('The device "%s" does not exist' % device)
                sys.exit(1)

            elif not access(device, W_OK):
                self._try_escalate()

                error(
                    'Could not open "%s" for write, have you sufficient privileges?'
                    % device
                )
                sys.exit(1)

            self.device = device = realpath(device)

            self.detect_diag_interference()

        # Initialize the serial device

        self.serial = Serial(
            port=device, baudrate=115200, rtscts=True, dsrdtr=True
        )

        self.device = device

        self.received_first_packet = False

        super().__init__()

    def detect_diag_interference(self, try_handle_modemmanager=True):

        # Try to detect another process which may interfere with the Diag port,
        # propose to terminate it when it is present

        if exists('/proc'):
            for pid in filter(str.isdigit, listdir('/proc')):
                cmdline_path = '/proc/%s/cmdline' % pid
                fds_dir = '/proc/%s/fd' % pid

                try:
                    with open(cmdline_path) as cmdline_fd:
                        proc_name = (
                            cmdline_fd.read().replace('\x00', ' ').strip()
                        )

                    if not self._is_potentially_interfering_process(proc_name):
                        continue

                    if not access(fds_dir, R_OK):
                        if access(self.device, W_OK):
                            warning(
                                'The process "%s" may possibly be interfering with '
                                'QCSuper, however "%s" cannot be inspected without '
                                'root privileges. Continuing because "%s" is writable.',
                                proc_name,
                                fds_dir,
                                self.device,
                            )
                            continue

                        self._try_escalate()

                        error(
                            (
                                'The process "%s" may possibly be interfering with '
                                + "QCSuper, however it can't be confirmed because "
                                + "you're not root. Please re-run with sudo to "
                                + 'take appropriate action.'
                            )
                            % proc_name
                        )

                        sys.exit(1)

                    for fd in listdir(fds_dir):
                        if realpath(fds_dir + '/' + fd) == self.device:
                            if (
                                'modemmanager' in proc_name.lower()
                                and try_handle_modemmanager
                            ):
                                self.handle_modemmanager_interference()

                                self.detect_diag_interference(
                                    try_handle_modemmanager=False
                                )

                                return

                            if not self._stdin_is_interactive():
                                error(
                                    'The process "%s" is already connected to "%s" '
                                    'and stdin is not interactive; cannot prompt to '
                                    'terminate it.',
                                    proc_name,
                                    self.device,
                                )
                                sys.exit(1)

                            try:
                                answer = input(
                                    (
                                        'The process "%s" is already connected to "%s", do '
                                        + 'you want to kill it? [y/n] '
                                    )
                                    % (proc_name, self.device)
                                )
                            except EOFError:
                                error(
                                    'The process "%s" is already connected to "%s" '
                                    'and stdin reached EOF; cannot prompt to '
                                    'terminate it.',
                                    proc_name,
                                    self.device,
                                )
                                sys.exit(1)

                            if 'y' in answer.lower():
                                kill(int(pid), SIGTERM)

                                sleep(0.2)
                                break

                            else:
                                error(
                                    'Cannot connect on the Diag port at the same time'
                                )
                                sys.exit(1)

                except (FileNotFoundError, PermissionError):
                    pass

    def handle_modemmanager_interference(self):

        # Try to handle ModemManager interference by adding an udev rule

        if which('udevadm') and which('systemctl') and which('ModemManager'):
            try:
                makedirs('/run/udev/rules.d', exist_ok=True)

                self.udev_rule_file_path = (
                    '/run/udev/rules.d/99-qcsuper-blacklist-%s.rules'
                    % basename(self.device)
                )

                with open(self.udev_rule_file_path, 'w') as udev_rule:
                    udev_rule.write(
                        'KERNEL=="%s", ENV{ID_MM_PORT_IGNORE}="1"\n'
                        % basename(self.device)
                    )

                run(['udevadm', 'control', '--reload-rules'], check=True)
                run(
                    ['udevadm', 'trigger', '--name-match=' + self.device],
                    check=True,
                )

                try:
                    if (
                        run(
                            [
                                'systemctl',
                                '--quiet',
                                'is-active',
                                'ModemManager',
                            ]
                        ).returncode
                        == 0
                    ):
                        run(
                            ['systemctl', 'restart', 'ModemManager'],
                            check=True,
                        )

                except CalledProcessError:
                    warning(
                        'Note: cannot restart the ModemManager daemon '
                        + 'through systemd'
                    )

                warning(
                    'Note: cooperation with ModemManager was enabled '
                    + 'through adding a temporary udev rule. This udev '
                    + 'rule will be automatically removed when quitting '
                    + 'QCSuper.'
                )

            except (OSError, CalledProcessError) as exc:
                if geteuid and geteuid() != 0:
                    self._try_escalate()

                    error(
                        'ModemManager is running on this system, and '
                        + 'QCSuper needs to add a temporary udev rule to '
                        + 'enable cooperation with it on the Diag port.\n\n'
                        + 'Please either: \n'
                        + '- Run this command as root so that QCSuper can '
                        + 'add the temporary udev rule.\n'
                        + '- Alternatively, stop ModemManager.'
                    )

                    sys.exit(1)

                else:
                    warning(
                        'Cannot dynamically create an udev rule for preventing '
                        + 'ModemManager to access the Diag port: %s',
                        exc,
                    )

    def dispose(self, disposing=True):
        if getattr(self, '_disposed', False):
            return
        self._disposed = True

        serial_port = getattr(self, 'serial', None)
        if serial_port is not None:
            self.serial = None
            try:
                serial_port.close()
            except Exception:
                pass

        try:
            udev_rule_path = getattr(self, 'udev_rule_file_path', None)
            if udev_rule_path:
                self.udev_rule_file_path = None
                if exists(udev_rule_path):
                    remove(udev_rule_path)

                    run(['udevadm', 'control', '--reload-rules'], check=True)
                    run(
                        ['udevadm', 'trigger', '--name-match=' + self.device],
                        check=True,
                    )

                    if (
                        run(
                            [
                                'systemctl',
                                '--quiet',
                                'is-active',
                                'ModemManager',
                            ]
                        ).returncode
                        == 0
                    ):
                        Popen(
                            ['systemctl', 'restart', 'ModemManager'],
                            preexec_fn=setpgrp,
                        )

        except Exception:
            pass

    def send_request(self, packet_type, packet_payload):

        raw_payload = self.hdlc_encapsulate(
            bytes([packet_type]) + packet_payload
        )

        self.serial.write(raw_payload)

    def read_loop(self):

        raw_payload = bytearray()
        discarding_oversized = False

        while True:
            # Read available bytes (at least 1) without blocking on large buffers
            try:
                waiting = getattr(self.serial, 'in_waiting', 0)
                if isinstance(waiting, int) and waiting > 0:
                    read_size = min(waiting, self.READ_CHUNK_SIZE)
                else:
                    read_size = 1

                chunk = self.serial.read(read_size)
                assert chunk

            except Exception:
                error(
                    '\nThe serial port was closed or preempted by another process.'
                )
                self.exit_code = 1

                sys.exit(1)

            offset = 0
            chunk_len = len(chunk)

            while offset < chunk_len:
                trailer_pos = chunk.find(self.TRAILER_CHAR, offset)

                if discarding_oversized:
                    if trailer_pos == -1:
                        break
                    discarding_oversized = False
                    offset = trailer_pos + 1
                    continue

                if trailer_pos == -1:
                    remaining_len = chunk_len - offset
                    if len(raw_payload) + remaining_len > self.MAX_FRAME_SIZE:
                        warning(
                            'Diag frame exceeded maximum size of %d bytes '
                            'without trailer; discarding oversized data '
                            'until next 0x7e.',
                            self.MAX_FRAME_SIZE,
                        )
                        raw_payload.clear()
                        discarding_oversized = True
                        break

                    raw_payload.extend(chunk[offset:])
                    break

                segment_len = trailer_pos + 1 - offset
                if len(raw_payload) + segment_len > self.MAX_FRAME_SIZE:
                    warning(
                        'Diag frame exceeded maximum size of %d bytes '
                        'without trailer; discarding oversized data '
                        'until next 0x7e.',
                        self.MAX_FRAME_SIZE,
                    )
                    raw_payload.clear()
                    offset = trailer_pos + 1
                    continue

                raw_payload.extend(chunk[offset : trailer_pos + 1])
                frame = bytes(raw_payload)
                raw_payload.clear()
                offset = trailer_pos + 1

                # Decapsulate and dispatch

                if frame == self.TRAILER_CHAR:
                    warning('(Received an empty diag frame)')

                    continue

                try:
                    unframed_message = self.hdlc_decapsulate(payload=frame)

                except self.InvalidFrameError:
                    # The first packet that we receive over the Diag input may
                    # be partial

                    continue

                finally:
                    self.received_first_packet = True

                self.dispatch_received_diag_packet(unframed_message)
