#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from socket import socket, AF_INET, AF_UNIX, SOCK_STREAM
from logging import debug, error, info, warning
from ._hdlc_mixin import HdlcMixin
from ._base_input import BaseInput

"""
    This class implements reading Qualcomm DIAG data from a remote TCP or local
    Unix domain socket service.
"""


class TcpConnector(HdlcMixin, BaseInput):
    def __init__(self, args):
        self.socket = None

        if args.startswith('unix:'):
            unix_path = args[len('unix:'):]
            if not unix_path:
                error('Invalid Unix socket target: path is empty')
                exit()
            self.socket = socket(AF_UNIX, SOCK_STREAM)
            try:
                self.socket.connect(unix_path)
            except Exception:
                error('Could not communicate with the DIAG device through Unix socket')
                exit()
        else:
            address, port = args.split(':')
            self.socket = socket(AF_INET, SOCK_STREAM)

            try:
                self.socket.connect((address, int(port)))

            except Exception:
                error('Could not communicate with the DIAG device through TCP')
                exit()

        self.received_first_packet = False

        self.packet_buffer = b''

        super().__init__()

    def send_request(self, packet_type, packet_payload):
        raw_payload = self.hdlc_encapsulate(
            bytes([packet_type]) + packet_payload
        )

        self.socket.sendall(raw_payload)

    def read_loop(self):
        while True:
            while self.TRAILER_CHAR not in self.packet_buffer:
                # Read message from the socket

                socket_read = self.socket.recv(1024 * 1024 * 10)
                if not socket_read:
                    return

                self.packet_buffer += socket_read

            while self.TRAILER_CHAR in self.packet_buffer:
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

                except Exception as exc:
                    warning('Ignoring malformed HDLC frame: %s' % exc)

                    continue

                finally:
                    self.received_first_packet = True

                try:
                    self.dispatch_received_diag_packet(unframed_message)

                except Exception as exc:
                    warning('Ignoring malformed Diag packet: %s' % exc)

    def __del__(self):
        sock = getattr(self, 'socket', None)
        if sock is not None:
            sock.close()
