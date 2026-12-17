"""Authentication, bearer token lifecycle, and Host/Origin validation for Ghost Deck."""

from http.cookies import SimpleCookie
import hmac
import html
import ipaddress
import json
import os
import secrets
from urllib.parse import parse_qs, urlparse

from . import config
from .logging_util import RateLimitedLogger

_LOG = RateLimitedLogger("deck.auth", interval=60.0)


def _is_loopback(addr):
    try:
        ip = ipaddress.ip_address(addr)
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        return ip.is_loopback
    except ValueError:
        return False


def is_loopback_host(host):
    if not host:
        return False
    h = host.strip().lower()
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if h == "localhost":
        return True
    if h.startswith("::ffff:"):
        h = h[7:]
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def get_bind_host():
    return (os.environ.get("DECK_BIND_HOST") or config.DEFAULT_BIND_HOST).strip() or config.DEFAULT_BIND_HOST


def get_bind_port():
    try:
        return int(os.environ.get("DECK_PORT", str(config.DEFAULT_PORT)))
    except ValueError:
        return config.DEFAULT_PORT


def init_auth_token(bind_host=None, token_file=None):
    """Load or provision the shared bearer token. Fails closed on non-loopback if missing/unreadable."""
    host = bind_host if bind_host is not None else get_bind_host()
    tf = token_file if token_file is not None else os.environ.get("DECK_TOKEN_FILE", config.DECK_TOKEN_FILE)
    with config.AUTH_LOCK:
        env_tok = os.environ.get("DECK_AUTH_TOKEN", "").strip()
        if env_tok:
            config.AUTH_TOKEN = env_tok
            return config.AUTH_TOKEN
        if os.path.exists(tf):
            try:
                with open(tf, "r", encoding="utf-8") as fh:
                    tok = fh.read().strip()
            except OSError as e:
                raise RuntimeError(f"Deck auth token file {tf} is unreadable: {e}") from e
            if not tok:
                raise RuntimeError(f"Deck auth token file {tf} is empty")
            config.AUTH_TOKEN = tok
            return config.AUTH_TOKEN
        if not is_loopback_host(host):
            raise RuntimeError(
                f"Refusing to bind non-loopback host {host!r} without DECK_AUTH_TOKEN or readable token file {tf}"
            )
        tok = secrets.token_urlsafe(32)
        parent = os.path.dirname(tf)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(tf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (tok + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        try:
            os.chmod(tf, 0o600)
        except OSError as exc:
            _LOG.warning("init_auth_token.chmod", exc, context=tf)
        config.AUTH_TOKEN = tok
        return config.AUTH_TOKEN


def get_active_auth_token():
    if config.AUTH_TOKEN:
        return config.AUTH_TOKEN
    env_tok = os.environ.get("DECK_AUTH_TOKEN", "").strip()
    if env_tok:
        return env_tok
    tf = os.environ.get("DECK_TOKEN_FILE", config.DECK_TOKEN_FILE)
    if os.path.isfile(tf):
        try:
            with open(tf, "r", encoding="utf-8") as fh:
                tok = fh.read().strip()
            if tok:
                return tok
        except OSError as exc:
            _LOG.warning("get_active_auth_token", exc, context=tf)
            return None
    return None


def verify_auth_token(candidate):
    expected = get_active_auth_token()
    if not expected or not candidate or not isinstance(candidate, str):
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def _inject_deck_token_meta(raw_html, token):
    if not token:
        return raw_html
    meta = ('<meta name="deck-token" content="' + html.escape(token, quote=True) + '">').encode("utf-8")
    idx = raw_html.lower().find(b"</head>")
    if idx != -1:
        return raw_html[:idx] + meta + b"\n" + raw_html[idx:]
    return meta + b"\n" + raw_html


def client_is_loopback(handler):
    try:
        return is_loopback_host(handler.client_address[0])
    except (AttributeError, IndexError, TypeError) as exc:
        _LOG.debug("client_is_loopback", exc)
        return False


def allowed_hostnames(handler):
    allowed = set()
    try:
        local_ip = handler.connection.getsockname()[0]
        if local_ip.startswith("::ffff:"):
            local_ip = local_ip[7:]
        allowed.add(local_ip.lower())
        if is_loopback_host(local_ip):
            allowed.update(("127.0.0.1", "localhost", "::1"))
    except (AttributeError, OSError) as exc:
        _LOG.debug("allowed_hostnames.getsockname", exc)
        allowed.update(("127.0.0.1", "localhost", "::1"))
    try:
        srv_host = handler.server.server_address[0]
        if srv_host and srv_host not in ("0.0.0.0", "::"):
            allowed.add(srv_host.lower())
        if is_loopback_host(srv_host):
            allowed.update(("127.0.0.1", "localhost", "::1"))
    except (AttributeError, IndexError, TypeError) as exc:
        _LOG.debug("allowed_hostnames.server_address", exc)
    extra = os.environ.get("DECK_ALLOWED_HOSTS", "")
    for item in extra.split(","):
        item = item.strip().lower()
        if item:
            allowed.add(item)
    return allowed


def parse_host_header(host_hdr):
    if not host_hdr:
        return None, None
    h = host_hdr.strip()
    if h.startswith("["):
        end = h.find("]")
        if end == -1:
            return None, None
        hostname = h[1:end].lower()
        rest = h[end + 1:]
        if not rest:
            return hostname, None
        if rest.startswith(":") and rest[1:].isdigit():
            return hostname, int(rest[1:])
        return None, None
    if ":" in h:
        hostname, port_s = h.rsplit(":", 1)
        if not port_s.isdigit():
            return None, None
        return hostname.lower(), int(port_s)
    return h.lower(), None


def check_host(handler):
    host_hdr = handler.headers.get("Host")
    hostname, port = parse_host_header(host_hdr)
    if not hostname:
        handler._send(403, json.dumps({"ok": False, "err": "forbidden host"}))
        return False
    try:
        srv_port = handler.server.server_address[1]
    except (AttributeError, IndexError, TypeError):
        srv_port = config.DEFAULT_PORT
    if port is not None and port != srv_port:
        handler._send(403, json.dumps({"ok": False, "err": "forbidden host"}))
        return False
    if hostname not in allowed_hostnames(handler):
        handler._send(403, json.dumps({"ok": False, "err": "forbidden host"}))
        return False
    return True


def check_origin_and_host(handler):
    if not check_host(handler):
        return False
    sec_site = (handler.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_site == "cross-site":
        handler._send(403, json.dumps({"ok": False, "err": "forbidden origin"}))
        return False
    origin = handler.headers.get("Origin")
    if origin is not None:
        o = origin.strip()
        if not o or o.lower() == "null":
            handler._send(403, json.dumps({"ok": False, "err": "forbidden origin"}))
            return False
        parsed = urlparse(o)
        host_hdr = (handler.headers.get("Host") or "").strip().lower()
        if parsed.scheme.lower() not in ("http", "https") or parsed.netloc.lower() != host_hdr:
            handler._send(403, json.dumps({"ok": False, "err": "forbidden origin"}))
            return False
    return True


def extract_auth_token(handler, allow_query_token=False):
    auth = handler.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        tok = auth[7:].strip()
        if tok and verify_auth_token(tok):
            return tok
    hdr_tok = (handler.headers.get("X-Deck-Token") or "").strip()
    if hdr_tok and verify_auth_token(hdr_tok):
        return hdr_tok
    cookie_hdr = handler.headers.get("Cookie")
    if cookie_hdr:
        try:
            c = SimpleCookie()
            c.load(cookie_hdr)
            morsel = c.get("deck_token")
            if morsel and verify_auth_token(morsel.value.strip()):
                return morsel.value.strip()
        except Exception as exc:
            _LOG.debug("extract_auth_token.cookie", exc)
    q = parse_qs(urlparse(handler.path).query)
    for qk in ("deck_token", "token") if allow_query_token else ("deck_token",):
        vals = q.get(qk)
        if vals and verify_auth_token(vals[0].strip()):
            return vals[0].strip()
    return None


def require_auth(handler, allow_query_token=False):
    tok = extract_auth_token(handler, allow_query_token=allow_query_token)
    if tok:
        return tok
    handler._send(
        401,
        json.dumps({"ok": False, "err": "unauthorized"}),
        extra_headers={"WWW-Authenticate": 'Bearer realm="ghost-deck"'},
    )
    return None


def is_protected_path(path_only):
    return (
        path_only.startswith("/api/")
        or path_only == "/ws"
        or path_only.startswith("/ring/")
        or path_only == "/map"
        or path_only.startswith("/map/")
        or path_only.startswith("/ham/")
    )
