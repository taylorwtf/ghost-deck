#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from subprocess import (
    Popen,
    run,
    PIPE,
    DEVNULL,
    STDOUT,
    SubprocessError,
    TimeoutExpired,
    list2cmdline,
)
from socket import socket, AF_INET, SOCK_STREAM
from logging import debug, error, info, warning
from os.path import realpath, dirname, exists
from os import getenv
from sys import stderr, platform
import sys
from traceback import print_exc
from functools import partial
from typing import Optional
from shutil import which
from math import isfinite
from time import sleep
from re import finditer, search

try:
    from os import (
        setpgrp,
        setresgid,
        setresuid,
        setgroups,
        getgrouplist,
    )
    from pwd import getpwuid

    IS_UNIX = True

except Exception:
    IS_UNIX = False

from .usb_modem_pyusb_devfinder import PyusbDevInterface
from ._hdlc_mixin import HdlcMixin
from ._base_input import BaseInput

INPUTS_DIR = dirname(realpath(__file__))
ADB_BRIDGE_DIR = realpath(INPUTS_DIR + '/adb_bridge')
ADB_BIN_DIR = realpath(INPUTS_DIR + '/external/adb')

ANDROID_TMP_DIR = '/data/local/tmp'

_LOCATION_COORDS_RE = (
    r'Location\[\s*([A-Za-z0-9_.\-]+)\s+([^\s,\]]+),\s*([^\s,\]]+)'
)


def _parse_location_coords(line: str):
    for loc_match in finditer(_LOCATION_COORDS_RE, line):
        try:
            lat = float(loc_match.group(2))
            lng = float(loc_match.group(3))
        except ValueError:
            continue
        if (
            isfinite(lat)
            and isfinite(lng)
            and -90.0 <= lat <= 90.0
            and -180.0 <= lng <= 180.0
        ):
            return lat, lng
    return None


def _parse_dumpsys_location(gps_text: str):
    last_known_fix = None
    provider_fix = None
    fallback_fix = None

    section = None
    section_indent = None

    for line in gps_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue

        expanded = line.expandtabs()
        indent = len(expanded) - len(expanded.lstrip(' '))
        if section is not None and indent <= section_indent:
            section = None
            section_indent = None

        if stripped.startswith('Last Known Locations:'):
            section = 'last_known'
            section_indent = indent
            continue
        if stripped.startswith('Last Known Locations Coarse'):
            section = 'coarse'
            section_indent = indent
            continue
        if stripped.startswith('Location Providers:'):
            section = 'providers'
            section_indent = indent
            continue

        if section == 'coarse':
            continue

        lowered = stripped.lower()
        if 'last coarse location=' in lowered:
            continue

        if 'Location[' not in stripped:
            continue

        coords = _parse_location_coords(stripped)
        if coords is None:
            continue

        if section == 'last_known':
            if last_known_fix is None:
                last_known_fix = coords
        elif section == 'providers':
            if lowered.startswith('last location=') and provider_fix is None:
                provider_fix = coords
        elif fallback_fix is None:
            fallback_fix = coords

    if last_known_fix is not None:
        return last_known_fix
    if provider_fix is not None:
        return provider_fix
    if fallback_fix is not None:
        return fallback_fix
    return None, None


def drop_privileges(detach_process=False):

    try:
        # Don't be hit by CTRL+C

        if detach_process:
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


if not IS_UNIX:
    drop_privileges = None

# Print adb output to stdout when "-v" is passed to QCSuper


def run_safe(args, **kwargs):
    debug('[>] Running adb command: ' + list2cmdline(args))
    result = run(args, preexec_fn=drop_privileges, **kwargs)
    result_string = (result.stdout or b'') + (result.stderr or b'')
    if result and result_string:
        debug(
            '[<] Obtained result for running "%s": %s'
            % (list2cmdline(args), result_string)
        )
    return result


"""
    This class implements reading Qualcomm DIAG data from a the /dev/diag
    character device, on a remote Android device connected through ADB.
    
    For this, it uploads the C program located in "./adb_bridge/" which
    creates a TCP socket acting as a proxy to /dev/diag.
"""

QCSUPER_TCP_PORT = 43555


class AdbConnector(HdlcMixin, BaseInput):
    def __init__(self, adb_exe=None, adb_host='localhost'):
        self._disposed = False
        self.socket = None
        self.adb_proc = None

        if not adb_exe:
            if platform in ('cygwin', 'win32'):
                self.adb_exe = ADB_BIN_DIR + '/adb_windows.exe'
            elif platform == 'darwin':
                self.adb_exe = which('adb') or ADB_BIN_DIR + '/adb_macos'
            else:
                self.adb_exe = which('adb') or ADB_BIN_DIR + '/adb_linux'
        else:
            self.adb_exe = adb_exe

        self.adb_host = adb_host

        self.su_command = '%s'

        # Whether we can use "adb exec-out" instead
        # of "adb shell" (we should do it if the
        # remote phone supports it)
        self.can_use_exec_out = None  # (boolean, None = unknown)

        self.ADB_TIMEOUT = 10

        # Use Diag-over-ADB if available for the device.

        self.usb_modem: Optional[PyusbDevInterface] = (
            self._check_for_usb_diag_interface()
        )
        if self.usb_modem:
            return

        if platform in ('cygwin', 'win32'):
            self.usb_modem = PyusbDevInterface.auto_find()
            if not self.usb_modem.not_found_reason:
                return

        # Send batch commands to check for the existence and writability of
        # /dev/diag through adb before attempting root escalation

        bash_output = self.adb_shell(
            'test -w /dev/diag; echo DIAG_NOT_WRITEABLE=$?; '
            + 'test -e /dev/diag; echo DIAG_NOT_EXISTS=$?; '
            + 'test -r /dev; echo DEV_NOT_READABLE=$?; '
            + 'test -e /dev/ffs-diag; echo FFS_DIAG_NOT_HERE=$?'
        )

        # Check for the presence of /dev/diag

        if not search('DIAG_NOT_WRITEABLE=[01]', bash_output):
            error(
                'Could not run a bash command your phone, is adb functional?'
            )

            error('ADB output: ' + bash_output)
            sys.exit(1)

        # If writable, continue

        elif 'DIAG_NOT_WRITEABLE=0' in bash_output:
            pass

        # If not present and "/dev/ffs-diag" is not here, raise an error

        elif (
            'DEV_NOT_READABLE=0' in bash_output
            and 'DIAG_NOT_EXISTS=1' in bash_output
            and 'FFS_DIAG_NOT_HERE=1' in bash_output
        ):
            error(
                'Could not find /dev/diag, does your phone have a Qualcomm chip?'
            )
            sys.exit(1)

        # If maybe present but not writable, check for root

        elif 'uid=0' in self.adb_shell('su -c id', check_returncode=False):
            self.su_command = "su -c '%s'"

        elif 'uid=0' in self.adb_shell(
            "su 0,0 sh -c 'id'", check_returncode=False
        ):
            self.su_command = "su 0,0 sh -c '%s'"

        else:
            # "adb shell su" didn't work, try "adb root"

            adb = run_safe(
                [self.adb_exe, 'root'],
                stdout=PIPE,
                stderr=STDOUT,
                stdin=DEVNULL,
            )

            adb_stdout = adb.stdout or b''
            if adb.returncode != 0 or b'cannot run as root' in adb_stdout.lower():
                error('Could not get root to adb, is your phone rooted?')
                if adb_stdout:
                    error(
                        'adb output: '
                        + adb_stdout.decode('utf8', errors='replace').strip()
                    )
                sys.exit(1)

            run_safe(
                [self.adb_exe, 'wait-for-device'], stdin=DEVNULL, check=True
            )

        # Once root has been obtained, send batch commands to check
        # for the presence of /dev/diag through adb

        bash_output = self.adb_shell(
            'test -e /dev/diag; echo DIAG_NOT_EXISTS=$?; '
            + 'test -e /dev/ffs-diag; echo FFS_DIAG_NOT_HERE=$?'
        )

        # If not present, raise an error

        if (
            'DIAG_NOT_EXISTS=1' in bash_output
            and 'FFS_DIAG_NOT_HERE=1' in bash_output
        ):
            error(
                'Could not find /dev/diag, does your phone have a Qualcomm chip?'
            )
            sys.exit(1)

        if (
            'DIAG_NOT_EXISTS=1' in bash_output
            and 'FFS_DIAG_NOT_HERE=0' in bash_output
        ):
            # Mode-switch the device

            for command in [
                'setprop sys.usb.config diag,adb'
            ]:  # , 'setprop sys.usb.config diag,diag_mdm,adb'
                adb = run_safe(
                    [
                        self.adb_exe,
                        'exec-out' if self.can_use_exec_out else 'shell',
                        self.su_command % command,
                    ],
                    stdin=DEVNULL,
                    stdout=PIPE,
                    stderr=STDOUT,
                    timeout=self.ADB_TIMEOUT,
                )

                sleep(2)

                self.usb_modem: Optional[PyusbDevInterface] = (
                    self._check_for_usb_diag_interface()
                )
                if self.usb_modem:
                    return

                if platform in ('cygwin', 'win32'):
                    self.usb_modem = PyusbDevInterface.auto_find()
                    if not self.usb_modem.not_found_reason:
                        return

                for i in range(3):
                    sleep(4)

                    self.usb_modem: Optional[PyusbDevInterface] = (
                        self._check_for_usb_diag_interface()
                    )
                    if self.usb_modem:
                        return

                    self.usb_modem = PyusbDevInterface.auto_find()
                    if not self.usb_modem.not_found_reason:
                        return

            error(
                'Could not automatically mode-switch your device to enable '
                + 'Diag-over-USB. Please read the QCSuper README for more background over this.'
            )
            if platform in ('cygwin', 'win32'):
                error(
                    'As you are on Windows, you may need to add a libusb-win32 filter '
                    + 'using the utility accessible through the Start Menu now.'
                )
            sys.exit(1)

        else:
            # Upload the adb_bridge

            adb = run_safe(
                [
                    self.adb_exe,
                    'push',
                    ADB_BRIDGE_DIR + '/adb_bridge',
                    ANDROID_TMP_DIR,
                ],
                stdin=DEVNULL,
                stdout=PIPE,
                stderr=STDOUT,
            )

            if b'error' in adb.stdout or adb.returncode != 0:
                error(
                    'Could not transfer "adb_bridge" onto the device: '
                    + adb.stdout.decode('utf8')
                )
                sys.exit(1)

            # Launch the adb_bridge

            self._relaunch_adb_bridge()

            self.packet_buffer = b''

            super().__init__()

    def _check_for_usb_diag_interface(self) -> Optional[PyusbDevInterface]:

        devices_list = (
            run_safe(
                [self.adb_exe, 'devices', '-l'],
                stdin=DEVNULL,
                stdout=PIPE,
                stderr=STDOUT,
            ).stdout
            or b''
        ).decode('utf8', errors='replace')

        authorized_devices = []
        for raw_line in devices_list.splitlines():
            line = raw_line.strip()
            if (
                not line
                or line.startswith('List of devices')
                or line.startswith('*')
            ):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            serial, state, tokens = parts[0], parts[1], parts[2:]
            if state != 'device':
                continue
            authorized_devices.append((serial, state, tokens))

        target_serial = getenv('ANDROID_SERIAL')
        if target_serial:
            matching = [
                entry
                for entry in authorized_devices
                if entry[0] == target_serial
            ]
            if len(matching) != 1:
                return None
            selected = matching[0]
        else:
            if len(authorized_devices) != 1:
                return None
            selected = authorized_devices[0]

        if not exists('/sys/bus/usb/devices'):
            return None

        for token in selected[2]:
            device_num = search(r'^usb:(\d+)-(\d+(?:\.\d+)*)$', token)
            if device_num:
                bus_idx = int(device_num.group(1), 10)
                port_str = device_num.group(2)
                port_idx = (
                    int(port_str, 10) if port_str.isdigit() else port_str
                )

                dev_intf = PyusbDevInterface.from_bus_port(bus_idx, port_idx)
                if not dev_intf.not_found_reason:
                    return dev_intf
                break

        return None

    def _relaunch_adb_bridge(self):

        self._close_socket()
        self._terminate_adb_proc()

        self.adb_shell(
            'killall -q adb_bridge; '
            + 'chmod 755 '
            + ANDROID_TMP_DIR
            + '/adb_bridge'
        )

        run_safe(
            [
                self.adb_exe,
                'forward',
                'tcp:' + str(QCSUPER_TCP_PORT),
                'tcp:' + str(QCSUPER_TCP_PORT),
            ],
            check=True,
            stdout=DEVNULL,
            stdin=DEVNULL,
        )

        self.adb_proc = Popen(
            [
                self.adb_exe,
                'exec-out' if self.can_use_exec_out else 'shell',
                self.su_command % (ANDROID_TMP_DIR + '/adb_bridge'),
            ],
            stdin=DEVNULL,
            stdout=PIPE,
            stderr=STDOUT,
            preexec_fn=partial(drop_privileges, True)
            if drop_privileges
            else None,
            bufsize=0,
            universal_newlines=True,
        )

        for line in self.adb_proc.stdout:
            if 'Connection to Diag established' in line:
                break

            else:
                warning('Unexpected adb_bridge output: ' + line)

        self.socket = socket(AF_INET, SOCK_STREAM)

        try:
            self.socket.connect((self.adb_host, QCSUPER_TCP_PORT))

        except Exception:
            self._close_socket()
            self._terminate_adb_proc()

            error('Could not communicate with the adb_bridge through TCP')
            sys.exit(1)

        self.received_first_packet = False

    """
        This utility function tries to run a command to adb,
        raising an exception when it is unreachable.
        
        :param command: A shell command (string)
        
        :returns The combined stderr and stdout from "adb shell" (string)
    """

    def adb_shell(self, command, check_returncode=True):

        try:
            # Can we use "adb exec-out"?

            if self.can_use_exec_out is None:
                adb = run_safe(
                    [self.adb_exe, 'exec-out', 'id'],
                    stdin=DEVNULL,
                    stdout=PIPE,
                    stderr=STDOUT,
                    timeout=self.ADB_TIMEOUT,
                )

                self.can_use_exec_out = adb.returncode == 0

            # Can we execute commands?

            adb = run_safe(
                [
                    self.adb_exe,
                    'exec-out' if self.can_use_exec_out else 'shell',
                    self.su_command % command,
                ],
                stdin=DEVNULL,
                stdout=PIPE,
                stderr=STDOUT,
                timeout=self.ADB_TIMEOUT,
            )

        except TimeoutExpired:
            error(
                'Communication with adb timed out, is your phone displaying '
                + 'a confirmation dialog?'
            )
            sys.exit(1)

        stdout = adb.stdout or b''

        if b'device not found' in stdout or b'no devices' in stdout:
            error(
                'Could not connect to the adb, is your phone plugged with USB '
                + 'debugging enabled?'
            )
            sys.exit(1)

        if b'confirmation dialog on your device' in stdout:
            error(
                'Could not connect to the adb, is your phone displaying '
                + 'a confirmation dialog?'
            )
            sys.exit(1)

        has_adb_transport_error = any(
            line.lstrip().startswith((b'error:', b'adb: error:'))
            for line in stdout.splitlines()
        )

        if has_adb_transport_error or (
            check_returncode and adb.returncode != 0
        ):
            error('Could not connect to your device through adb')

            error('adb output: ' + stdout.decode('utf8', errors='replace'))
            sys.exit(1)

        return stdout.decode('utf8', errors='replace').strip()

    def send_request(self, packet_type, packet_payload):

        raw_payload = self.hdlc_encapsulate(
            bytes([packet_type]) + packet_payload
        )

        self.socket.send(raw_payload)

    def get_gps_location(self):

        try:
            gps_info = run_safe(
                [
                    self.adb_exe,
                    'exec-out' if self.can_use_exec_out else 'shell',
                    'dumpsys',
                    'location',
                ],
                stdin=DEVNULL,
                stdout=PIPE,
                timeout=self.ADB_TIMEOUT,
            )
        except TimeoutExpired:
            warning(
                'Warning: adb dumpsys location timed out after %ss'
                % self.ADB_TIMEOUT
            )
            return None, None
        except (SubprocessError, OSError) as exc:
            warning('Warning: adb dumpsys location failed: %s' % exc)
            return None, None

        if gps_info.returncode != 0:
            warning(
                'Warning: adb dumpsys location exited with status %s'
                % gps_info.returncode
            )
            return None, None

        raw_stdout = gps_info.stdout or b''
        try:
            gps_text = raw_stdout.decode('utf8')
        except UnicodeDecodeError as exc:
            warning(
                'Warning: adb dumpsys location returned invalid UTF-8 output: %s'
                % exc
            )
            gps_text = raw_stdout.decode('utf8', errors='replace')

        return _parse_dumpsys_location(gps_text)

    def read_loop(self):

        while True:
            while self.TRAILER_CHAR not in self.packet_buffer:
                # Read message from the TCP socket

                socket_read = self.socket.recv(1024 * 1024 * 10)

                if not socket_read and platform in ('cygwin', 'win32'):
                    # Windows user hit Ctrl+C from the terminal, which
                    # subsequently propagated to adb_bridge and killed it.
                    # Try to restart the subprocess in order to perform
                    # the deinitialization sequence well.

                    self._relaunch_adb_bridge()

                    # If restarting adb succeeded, this confirms the idea
                    # than the user did Ctrl+C, so we propagate the actual
                    # Ctrl+C to the main thread.

                    if not self.program_is_terminating:
                        with self.shutdown_event:
                            self.shutdown_event.notify()

                    socket_read = self.socket.recv(1024 * 1024 * 10)

                if not socket_read:
                    error(
                        '\nThe connection to the adb bridge was closed, or '
                        + 'preempted by another QCSuper instance'
                    )

                    return

                self.packet_buffer += socket_read

            while self.TRAILER_CHAR in self.packet_buffer:
                # TODO: Add better auto-reconnect?

                # Parse frame

                raw_payload, self.packet_buffer = self.packet_buffer.split(
                    self.TRAILER_CHAR, 1
                )

                # Decapsulate and dispatch

                try:
                    unframed_message = self.hdlc_decapsulate(
                        payload=raw_payload + self.TRAILER_CHAR
                    )

                except self.InvalidFrameError:
                    # The first packet that we receive over the Diag input may
                    # be partial

                    continue

                finally:
                    self.received_first_packet = True

                self.dispatch_received_diag_packet(unframed_message)

    def _close_socket(self):
        sock = getattr(self, 'socket', None)
        if sock is not None:
            self.socket = None
            try:
                sock.close()
            except Exception:
                pass

    def _terminate_adb_proc(self, timeout=2.0):
        proc = getattr(self, 'adb_proc', None)
        if proc is None:
            return
        self.adb_proc = None
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=timeout)
                except TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=timeout)
            else:
                proc.wait(timeout=timeout)
        except Exception:
            pass
        finally:
            stdout = getattr(proc, 'stdout', None)
            if stdout is not None:
                try:
                    stdout.close()
                except Exception:
                    pass

    def dispose(self, disposing=True):
        if getattr(self, '_disposed', False):
            return
        self._disposed = True

        self._close_socket()
        self._terminate_adb_proc()
