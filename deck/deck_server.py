#!/usr/bin/env python3
"""Thin executable compatibility entrypoint for Ghost Deck server."""

from http.server import ThreadingHTTPServer
import os
import sys
import threading
import types

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from server import actions, auth, config, exports, ha_proxy, handler, logging_util, telemetry, websocket  # noqa: E402

H = handler.H
do_action = actions.do_action
kiosk_watch_loop = actions.kiosk_watch_loop
heartbeat_loop = telemetry.heartbeat_loop
get_bind_host = auth.get_bind_host
get_bind_port = auth.get_bind_port
init_auth_token = auth.init_auth_token
get_active_auth_token = auth.get_active_auth_token
verify_auth_token = auth.verify_auth_token
is_loopback_host = auth.is_loopback_host
s2_bundle = telemetry.s2_bundle

_CONFIG_EXPORTS = frozenset(
    {
        "RFDB",
        "RING_DIR",
        "USB_RING",
        "ACKS_FILE",
        "AUTH_TOKEN",
        "DECK_TOKEN_FILE",
        "HA_TOKEN_FILE",
        "HA_URL",
        "HA_MAP_PATH",
        "DECK_DIR",
        "STATIC_DIR",
        "MAP_CORE",
        "STATE",
        "LAST_KIOSK_TS",
        "WEBHOOK_URL",
        "HEARTBEAT_TARGET",
        "SENT",
    }
)


class _DeckServerModule(types.ModuleType):
    """Synchronizes mutable config symbol reads/writes with server.config for test compatibility."""

    def __getattribute__(self, name):
        if name in _CONFIG_EXPORTS:
            return getattr(config, name)
        return super().__getattribute__(name)

    def __setattr__(self, name, value):
        if name in _CONFIG_EXPORTS:
            setattr(config, name, value)
            return
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _DeckServerModule
_LOG = logging_util.RateLimitedLogger("deck.server", interval=60.0)


def main():
    try:
        with open("/proc/self/oom_score_adj", "w", encoding="utf-8") as f:
            f.write("-16")
    except OSError as exc:
        _LOG.debug("oom_score_adj", exc)
    bind_host = get_bind_host()
    bind_port = get_bind_port()
    try:
        init_auth_token(bind_host=bind_host)
    except Exception as e:
        print(f"DECK SERVER AUTH INIT FAILED: {e}", file=sys.stderr, flush=True)
        sys.exit(1)
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    threading.Thread(target=kiosk_watch_loop, daemon=True).start()
    print(f"DECK SERVER LISTENING ON {bind_host}:{bind_port}", flush=True)
    ThreadingHTTPServer((bind_host, bind_port), H).serve_forever()


if __name__ == "__main__":
    main()
