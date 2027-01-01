#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from socket import socket, AF_INET, AF_UNIX, SOCK_STREAM
from logging import debug, error, info, warning
from ._hdlc_framer import HdlcStreamFramer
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

        self.hdlc_framer = HdlcStreamFramer(
            warn_fn=lambda *a, **kw: warning(*a, **kw)
        )

        super().__init__()

    def send_request(self, packet_type, packet_payload):
        raw_payload = self.hdlc_encapsulate(
            bytes([packet_type]) + packet_payload
        )

        self.socket.sendall(raw_payload)

    def read_loop(self):
        framer = getattr(self, 'hdlc_framer', None)
        if framer is None:
            framer = HdlcStreamFramer(
                warn_fn=lambda *a, **kw: warning(*a, **kw)
            )
            self.hdlc_framer = framer

        while True:
            # Read message from the socket
            socket_read = self.socket.recv(1024 * 1024 * 10)
            if not socket_read:
                return

            for unframed_message in framer.feed(socket_read):
                self.received_first_packet = True
                self.dispatch_received_diag_packet(unframed_message)

            if framer.valid_frames or framer.dropped_frames:
                self.received_first_packet = True

    def __del__(self):
        sock = getattr(self, 'socket', None)
        if sock is not None:
            sock.close()
