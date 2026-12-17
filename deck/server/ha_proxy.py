"""Home Assistant reverse proxy and /map route helpers for Ghost Deck."""

import hmac
import json
import os
import urllib.error
import urllib.request

from . import auth, config
from .logging_util import RateLimitedLogger

_LOG = RateLimitedLogger("deck.ha_proxy", interval=60.0)


def _read_ha_token():
    try:
        with open(config.HA_TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError as exc:
        _LOG.debug("read_ha_token", exc)
        return ""


def is_ha_authorized(handler):
    peer = handler.client_address[0] if handler.client_address else ""
    if auth._is_loopback(peer):
        return True
    expected = os.environ.get("DECK_KIOSK_TOKEN", "").strip()
    if expected:
        presented = (handler.headers.get("X-Deck-Kiosk-Token") or "").strip()
        if presented and hmac.compare_digest(presented, expected):
            return True
    return False


def handle_ha_proxy(handler, body=None):
    """Same-origin bridge: /ham/<ha-path> -> HA REST (no CORS from the WebView)."""
    if not handler._is_ha_authorized():
        handler._send(403, json.dumps({"ok": False, "err": "forbidden"}))
        return
    tok = _read_ha_token()
    if not tok:
        handler._send(503, json.dumps({"ok": False, "err": "Home Assistant token unavailable"}))
        return
    url = config.HA_URL + handler.path[4:]
    # Always inject the server-side Home Assistant bearer token; never forward client Authorization headers
    hdrs = {"Authorization": f"Bearer {tok}"}
    if handler.headers.get("Content-Type"):
        hdrs["Content-Type"] = handler.headers["Content-Type"]
    req = urllib.request.Request(url, data=body, headers=hdrs, method=handler.command)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            handler._send(r.status, r.read(), r.headers.get("Content-Type", "application/json"))
    except urllib.error.HTTPError as e:
        handler._send(e.code, e.read(), e.headers.get("Content-Type", "application/json"))
    except Exception as e:
        _LOG.warning("ha_proxy.upstream", e, context=url)
        handler._send(502, json.dumps({"ok": False, "err": str(e)}))


def handle_map_redirect(handler, authed_tok):
    if not handler._is_ha_authorized():
        handler._send(403, json.dumps({"ok": False, "err": "forbidden"}))
        return
    handler.send_response(302)
    handler.send_header("Cache-Control", "no-store")
    if authed_tok:
        handler.send_header("Set-Cookie", f"deck_token={authed_tok}; Path=/; SameSite=Strict")
    handler.send_header("Location", config.HA_MAP_PATH)
    handler.end_headers()


def handle_map_route(handler, path_only, authed_tok):
    if not handler._is_ha_authorized():
        handler._send(403, json.dumps({"ok": False, "err": "forbidden"}))
        return
    if path_only == "/map/apartment-map.js":
        try:
            with open(config.MAP_CORE, "rb") as fh:
                handler._send(200, fh.read(), "text/javascript")
        except OSError as local_exc:
            _LOG.debug("map.local_core", local_exc, context=config.MAP_CORE)
            try:
                with urllib.request.urlopen(
                    config.HA_URL + "/local/apartment-map/apartment-map.js", timeout=10
                ) as r:
                    handler._send(200, r.read(), "text/javascript")
            except Exception as e:
                _LOG.warning("map.upstream_core", e)
                handler._send(502, str(e).encode())
    else:
        try:
            with open(f"{config.DECK_DIR}/map_es56.html", "rb") as fh:
                body = fh.read()
            body = auth._inject_deck_token_meta(body, authed_tok)
            extra = (
                {"Set-Cookie": f"deck_token={authed_tok}; Path=/; SameSite=Strict"}
                if authed_tok
                else None
            )
            handler._send(200, body, "text/html", extra_headers=extra)
        except OSError as exc:
            _LOG.warning("map.html_missing", exc)
            handler._send(500, b"map_es56.html missing")
