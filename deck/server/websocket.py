"""RFC 6455 WebSocket upgrade and live telemetry streaming for Ghost Deck."""

import base64
import hashlib
import json
import select

from .logging_util import RateLimitedLogger
from .telemetry import s2_bundle

_LOG = RateLimitedLogger("deck.websocket", interval=60.0)
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def handle_ws(handler):
    if not handler._check_origin_and_host():
        return
    if not handler._require_auth(allow_query_token=True):
        return
    key = handler.headers.get("Sec-WebSocket-Key")
    if not key:
        handler._send(400, "{}")
        return
    accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
    handler.send_response(101)
    handler.send_header("Upgrade", "websocket")
    handler.send_header("Connection", "Upgrade")
    handler.send_header("Sec-WebSocket-Accept", accept)
    handler.end_headers()
    handler.wfile.flush()
    sock = handler.connection
    while True:
        try:
            msg = json.dumps(s2_bundle()).encode()
        except Exception as exc:
            _LOG.warning("ws.s2_bundle", exc)
            msg = b"{}"
        n = len(msg)
        if n < 126:
            hdr = b"\x81" + bytes([n])
        elif n < 65536:
            hdr = b"\x81\x7e" + n.to_bytes(2, "big")
        else:
            hdr = b"\x81\x7f" + n.to_bytes(8, "big")
        try:
            sock.sendall(hdr + msg)
        except OSError as exc:
            _LOG.debug("ws.sendall", exc)
            return
        r, _, _ = select.select([sock], [], [], 2.0)
        if r:
            try:
                data = sock.recv(1024)
            except OSError as exc:
                _LOG.debug("ws.recv", exc)
                return
            if not data or (len(data) >= 2 and (data[1] & 0x0F) == 8):
                return
