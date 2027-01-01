#!/usr/bin/env python3
# deck_server.py - native-chroot telemetry server for TB-X704V deck
# Serves /index.html on :8400 and /api/telemetry + /api/action. All values real sysfs/procfs.
import base64, contextlib, csv, datetime, errno, glob, hashlib, hmac, html, io, ipaddress, json, logging, math, os, re, secrets, select, shutil, signal, socket, sqlite3, stat, subprocess, sys, tempfile, threading, time
from collections import OrderedDict, deque
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlparse

LOGGER = logging.getLogger("deck_server")

B = "/sys/class/power_supply/battery"
Z = "/sys/block/zram0"
SENT = "/data/adb/edge-core"
READF_BASE_DIR = "/data/adb"
READF_MAX_CHARS = 900
READF_MAX_BYTES = 4096
READF_ALLOWED_FILENAMES = (
    "lte_state.json",
    "decoded_cells.json",
    "decode_state.json",
    "watchdog_state.json",
    "usb_pull_state.json",
)
DECK_DIR = os.path.dirname(os.path.abspath(__file__))
if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)
try:
    from brand import add_banner_args, print_banner
except ImportError:  # pragma: no cover - package import path
    from deck.brand import add_banner_args, print_banner
try:
    from rfdb_fleet import (
        DEFAULT_NODE_ID,
        MAX_FLEET_META_BYTES,
        MAX_FLEET_NODES,
        TELEMETRY_TABLES,
        USB_DIAG_NODE_ID,
        get_local_node_id,
        get_local_ring_node_ids,
        get_reserved_node_ids,
        is_reserved_node_id,
        migrate_rfdb_node_provenance,
        table_exists,
        table_has_column,
        upsert_fleet_node,
        validate_node_id,
    )
except ImportError:  # pragma: no cover - package import path
    from deck.rfdb_fleet import (
        DEFAULT_NODE_ID,
        MAX_FLEET_META_BYTES,
        MAX_FLEET_NODES,
        TELEMETRY_TABLES,
        USB_DIAG_NODE_ID,
        get_local_node_id,
        get_local_ring_node_ids,
        get_reserved_node_ids,
        is_reserved_node_id,
        migrate_rfdb_node_provenance,
        table_exists,
        table_has_column,
        upsert_fleet_node,
        validate_node_id,
    )
try:
    from rf_collector import freq_to_chan, is_valid_wifi_row
except ImportError:  # pragma: no cover - package import path
    from deck.rf_collector import freq_to_chan, is_valid_wifi_row
try:
    from state_io import RotatingJsonlWriter
except ImportError:  # pragma: no cover - package import path
    from deck.state_io import RotatingJsonlWriter
GUARD_SCRIPT = os.path.join(DECK_DIR, "lab", "power_profile", "battery_guard.py")
GUARD_EXTRA_ARGS = ()
GUARD_READY_TIMEOUT = 1.5
GUARD_READY_POLL_INTERVAL = 0.02
GUARD_ABORT_TERM_TIMEOUT = 1.0
GUARD_ABORT_KILL_TIMEOUT = 1.0
LOGTAIL = [f"{SENT}/guard.log", "/root/deck/logs/deck.log"]
def parse_heartbeat_target(raw=None):
    """Parse DECK_HEARTBEAT_TARGET ('host:port' or '[ipv6]:port') into (host, port) or None."""
    if raw is None:
        raw = os.environ.get("DECK_HEARTBEAT_TARGET")
    if raw is None:
        return None
    if not isinstance(raw, str):
        LOGGER.warning("Ignoring invalid DECK_HEARTBEAT_TARGET=%r: expected host:port string", raw)
        return None
    val = raw.strip()
    if not val:
        return None
    if val.startswith("["):
        close = val.find("]")
        if close == -1 or close + 1 >= len(val) or val[close + 1] != ":":
            LOGGER.warning("Ignoring malformed DECK_HEARTBEAT_TARGET=%r: expected [host]:port", raw)
            return None
        host = val[1:close].strip()
        port_str = val[close + 2:].strip()
    else:
        if val.count(":") != 1:
            LOGGER.warning("Ignoring malformed DECK_HEARTBEAT_TARGET=%r: expected host:port", raw)
            return None
        host, port_str = val.split(":", 1)
        host = host.strip()
        port_str = port_str.strip()
    if not host or any(c.isspace() for c in host) or "[" in host or "]" in host:
        LOGGER.warning("Ignoring malformed DECK_HEARTBEAT_TARGET=%r: invalid host", raw)
        return None
    if not port_str or not all("0" <= c <= "9" for c in port_str):
        LOGGER.warning("Ignoring malformed DECK_HEARTBEAT_TARGET=%r: invalid port", raw)
        return None
    port = int(port_str)
    if port < 1 or port > 65535:
        LOGGER.warning("Ignoring malformed DECK_HEARTBEAT_TARGET=%r: port %d out of range 1-65535", raw, port)
        return None
    return (host, port)


HEARTBEAT_TARGET = parse_heartbeat_target()
HEARTBEAT_INTERVAL = 10.0
HEARTBEAT_TIMEOUT = 2.0
WEBHOOK_URL = os.environ.get("DECK_WEBHOOK_URL", "")
HA_URL = "http://192.168.137.1:8123"  # operator-authoritative; old HA IPs are banned, do not reintroduce
HA_MAP_PATH = "/map/?kiosk=1"
HA_TOKEN_FILE = f"{DECK_DIR}/ha_token"
MAP_CORE = f"{DECK_DIR}/amap_es56.js"  # apt-map core transpiled to chrome56 (esbuild); redeploy on HA core updates

def _is_loopback(addr):
    try:
        ip = ipaddress.ip_address(addr)
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        return ip.is_loopback
    except ValueError:
        return False


def _read_ha_token():
    try:
        with open(HA_TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


MAP_STATE_PREFIXES = ("light.", "switch.", "person.")
MAP_STATE_EXACT = frozenset((
    "sun.sun",
    "weather.home",
    "sensor.sun_next_dusk",
    "todo.shopping_list",
))
MAP_STATE_ATTRS = frozenset((
    "friendly_name",
    "brightness",
    "color_temp_kelvin",
    "color_temp",
    "supported_color_modes",
    "hs_color",
    "rgb_color",
    "hs",
    "reachable",
    "available",
    "suggested_area",
    "area_id",
    "temperature",
    "temperature_unit",
    "humidity",
    "wind_speed",
    "wind_speed_unit",
))


MAP_WEATHER_NUMERIC_ATTRS = frozenset((
    "temperature",
    "humidity",
    "wind_speed",
))


def _is_finite_weather_number(val):
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, (int, float)):
        return math.isfinite(val)
    if isinstance(val, str):
        stripped = val.strip()
        if not stripped:
            return False
        try:
            return math.isfinite(float(stripped))
        except ValueError:
            return False
    return False


def project_map_states(raw_states):
    """Filter upstream HA states to map-relevant entities and read attributes."""
    projected = []
    for item in raw_states:
        if not isinstance(item, dict):
            continue
        eid = item.get("entity_id")
        if not isinstance(eid, str):
            continue
        if eid not in MAP_STATE_EXACT and not eid.startswith(MAP_STATE_PREFIXES):
            continue
        raw_attrs = item.get("attributes")
        attrs = {}
        if isinstance(raw_attrs, dict):
            for k in MAP_STATE_ATTRS:
                if k in raw_attrs:
                    val = raw_attrs[k]
                    if eid == "weather.home" and k in MAP_WEATHER_NUMERIC_ATTRS:
                        if not _is_finite_weather_number(val):
                            continue
                    attrs[k] = val
        projected.append({
            "entity_id": eid,
            "state": item.get("state"),
            "attributes": attrs,
        })
    projected.sort(key=lambda x: x["entity_id"])
    return projected


def serialize_map_states(projected):
    """Return deterministic compact JSON bytes and strong ETag for projected states."""
    payload = json.dumps(projected, sort_keys=True, separators=(",", ":")).encode("utf-8")
    etag = f'"{hashlib.sha256(payload).hexdigest()}"'
    return payload, etag


def _etag_matches(if_none_match, etag):
    if not if_none_match or not etag:
        return False
    norm_target = etag.strip()
    if norm_target.startswith("W/"):
        norm_target = norm_target[2:].strip()
    for part in if_none_match.split(","):
        tag = part.strip()
        if not tag:
            continue
        if tag == "*":
            return True
        if tag.startswith("W/"):
            tag = tag[2:].strip()
        if tag == norm_target:
            return True
    return False


HA_PROXY_ALLOWED_SERVICE_DOMAINS = frozenset(("light", "switch", "script"))
HA_PROXY_MAX_BYTES = 1024 * 1024
HA_PROXY_MAX_ERROR_BYTES = 64 * 1024
WEBHOOK_MAX_RESPONSE_BYTES = 64 * 1024
_HA_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_HA_ENTITY_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}\.[a-z0-9_]{1,128}$")


def _validate_http_url(raw_url):
    """Validate that raw_url is an http/https URL with a non-empty host."""
    if not isinstance(raw_url, str):
        return None
    url = raw_url.strip()
    if not url:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch.isspace() for ch in url):
        return None
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        _ = parsed.port
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    if not parsed.netloc or not host:
        return None
    return url


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Disable automatic HTTP 3xx redirect following to prevent token leakage."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_HA_PROXY_OPENER = urllib.request.build_opener(_NoRedirectHandler())


class _UpstreamResponseTooLarge(Exception):
    pass


def _read_bounded(stream, max_bytes):
    """Read at most max_bytes + 1 bytes from stream; raise if limit exceeded."""
    data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise _UpstreamResponseTooLarge(f"upstream response exceeded {max_bytes} bytes")
    return data


def _validate_ha_proxy_request(method, raw_target):
    """Validate and canonicalize a /ham/ proxy request.

    Returns (upstream_path, is_map_scope, error_status, error_message).
    """
    if not isinstance(raw_target, str) or not raw_target:
        return None, False, 400, "invalid Home Assistant proxy path"
    for ch in raw_target:
        code = ord(ch)
        if code < 0x20 or code == 0x7F or ch.isspace() or ch in ("\\", "#"):
            return None, False, 400, "invalid Home Assistant proxy path"
    parsed = urlparse(raw_target)
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/ham/"):
        return None, False, 400, "invalid Home Assistant proxy path"
    raw_path = parsed.path
    if "%" in raw_path:
        return None, False, 400, "invalid Home Assistant proxy path"
    ha_path = raw_path[4:]
    segments = ha_path.split("/")
    if not ha_path.startswith("/") or any(seg in ("", ".", "..") for seg in segments[1:]):
        return None, False, 400, "invalid Home Assistant proxy path"
    parts = segments[1:]
    if method == "GET":
        if parts == ["api", "states"]:
            qs = parse_qs(parsed.query)
            is_map_scope = "map" in qs.get("scope", [])
            return "/api/states", is_map_scope, None, None
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "states":
            entity_id = parts[2]
            if not _HA_ENTITY_ID_RE.match(entity_id):
                return None, False, 400, "invalid Home Assistant entity id"
            return f"/api/states/{entity_id}", False, None, None
        return None, False, 403, "forbidden Home Assistant proxy endpoint"
    if method == "POST":
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "services":
            domain, service = parts[2], parts[3]
            if domain not in HA_PROXY_ALLOWED_SERVICE_DOMAINS:
                return None, False, 403, "forbidden Home Assistant service domain"
            if not _HA_IDENT_RE.match(service):
                return None, False, 400, "invalid Home Assistant service name"
            return f"/api/services/{domain}/{service}", False, None, None
        return None, False, 403, "forbidden Home Assistant proxy endpoint"
    return None, False, 403, "forbidden Home Assistant proxy method"


DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_PORT = 8400
DEFAULT_REQUEST_TIMEOUT = 15.0
DEFAULT_MAX_CONCURRENT_REQUESTS = 32
DEFAULT_MAX_WS_CLIENTS = 32
DECK_TOKEN_FILE = os.environ.get("DECK_TOKEN_FILE", os.path.join(DECK_DIR, "deck_token"))
AUTH_TOKEN = None
_AUTH_LOCK = threading.Lock()
_DECODE_LOCK = threading.Lock()

ALLOWED_OP_IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
ALLOWED_OP_VIDEO_EXTS = (".mp4", ".webm")
ALLOWED_OP_SOURCES = ("local", "grok")
OP_IMAGE_MAX_BYTES = 10 * 1024 * 1024
OP_API_MAX_BYTES = 16 * 1024 * 1024
OP_API_MAX_ERROR_BYTES = 64 * 1024
_OP_GEN_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _detect_op_image_ext(raw):
    """Return canonical extension from ALLOWED_OP_IMAGE_EXTS matching image magic bytes, or None."""
    if not isinstance(raw, (bytes, bytearray)):
        return None
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if raw.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return ".webp"
    return None


def _validate_op_asset(path, kind, assets_dir=None):
    if not isinstance(path, str):
        raise ValueError(f"invalid {kind} path")
    if kind == "video" and path == "":
        return ""
    if not path or "\x00" in path or "?" in path or "#" in path or ":" in path or "\\" in path:
        raise ValueError(f"invalid {kind} path")
    if not path.startswith("/assets/"):
        raise ValueError(f"{kind} path must start with /assets/")
    rel = path[len("/assets/"):]
    parts = rel.split("/")
    if not rel or any(seg in ("", ".", "..") for seg in parts):
        raise ValueError(f"invalid {kind} path segments")
    exts = ALLOWED_OP_IMAGE_EXTS if kind == "image" else ALLOWED_OP_VIDEO_EXTS
    _, ext = os.path.splitext(parts[-1])
    if ext.lower() not in exts:
        raise ValueError(f"unsupported {kind} extension")
    adir = os.path.realpath(assets_dir or os.path.join(DECK_DIR, "assets"))
    candidate = os.path.realpath(os.path.join(adir, *parts))
    if os.path.commonpath([adir, candidate]) != adir or candidate == adir:
        raise ValueError(f"{kind} path escapes assets directory")
    if not os.path.isfile(candidate):
        raise ValueError(f"{kind} asset does not exist")
    return "/assets/" + "/".join(parts)


_OP_ROSTER_LOCK = threading.Lock()
_OP_GEN_LOCK = threading.Lock()


def _op_state_dir(adir=None):
    if adir:
        parent = os.path.dirname(os.path.normpath(adir))
        if parent:
            return parent
    return DECK_DIR


def _op_active_path(adir=None):
    return os.path.join(_op_state_dir(adir), "operator_active.json")


def _op_roster_path(adir=None):
    return os.path.join(_op_state_dir(adir), "operator_roster.json")


def _write_json_private_atomic(target_path, data, prefix):
    parent = os.path.dirname(target_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = os.path.join(
        parent or ".",
        f".{prefix}.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp",
    )
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            fh.write(json.dumps(data))
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, target_path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json_no_symlink(path):
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            raise ValueError("not a regular file")
        fh = os.fdopen(fd, "r", encoding="utf-8")
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    with fh:
        return json.loads(fh.read())


def _write_op_active(adir, data):
    ap = _op_active_path(adir)
    _write_json_private_atomic(ap, data, "operator_active")
    if adir:
        legacy_ap = os.path.join(adir, "active.json")
        try:
            if os.path.lexists(legacy_ap):
                os.unlink(legacy_ap)
        except OSError:
            pass


def _read_op_roster(adir):
    rp = _op_roster_path(adir)
    try:
        data = _read_json_no_symlink(rp)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        pass
    except Exception:
        return {}
    if adir:
        legacy_rp = os.path.join(adir, "roster.json")
        try:
            if os.path.islink(legacy_rp) or not os.path.isfile(legacy_rp):
                return {}
            data = _read_json_no_symlink(legacy_rp)
            if not isinstance(data, dict):
                return {}
            try:
                _write_op_roster(adir, data)
            except OSError as exc:
                LOGGER.warning("Failed to migrate legacy operator roster state: %s", exc)
            return data
        except Exception:
            return {}
    return {}


def _write_op_roster(adir, data):
    rp = _op_roster_path(adir)
    _write_json_private_atomic(rp, data, "operator_roster")
    if adir:
        legacy_rp = os.path.join(adir, "roster.json")
        try:
            if os.path.lexists(legacy_rp):
                os.unlink(legacy_rp)
        except OSError:
            pass


def _upsert_op_roster(adir, entry):
    if not isinstance(entry, dict):
        return
    portrait = entry.get("portrait")
    if not isinstance(portrait, str) or not portrait.startswith("/assets/"):
        return
    with _OP_ROSTER_LOCK:
        roster = _read_op_roster(adir)
        existing = roster.get(portrait)
        rec = dict(existing) if isinstance(existing, dict) else {}
        name = entry.get("name")
        if isinstance(name, str) and name.strip():
            rec["name"] = name.strip()
        if "video" in entry and isinstance(entry.get("video"), str):
            rec["video"] = entry["video"]
        src = entry.get("source")
        if isinstance(src, str) and src in ALLOWED_OP_SOURCES:
            rec["source"] = src
        prompt = entry.get("prompt")
        if isinstance(prompt, str) and prompt.strip():
            rec["prompt"] = prompt.strip()
        roster[portrait] = rec
        _write_op_roster(adir, roster)


def _preserve_op_roster(adir, prev, next_portrait=None):
    if not isinstance(prev, dict):
        return
    prev_portrait = prev.get("portrait")
    if not isinstance(prev_portrait, str) or not prev_portrait:
        return
    if next_portrait and prev_portrait == next_portrait:
        return
    try:
        validated_portrait = _validate_op_asset(prev_portrait, "image", adir)
    except ValueError:
        return
    entry = dict(prev)
    entry["portrait"] = validated_portrait
    if "video" in entry and isinstance(entry.get("video"), str):
        try:
            entry["video"] = _validate_op_asset(entry["video"], "video", adir)
        except ValueError:
            entry["video"] = ""
    with _OP_ROSTER_LOCK:
        roster = _read_op_roster(adir)
        if validated_portrait in roster:
            return
        rec = {}
        name = entry.get("name")
        if isinstance(name, str) and name.strip():
            rec["name"] = name.strip()
        if "video" in entry and isinstance(entry.get("video"), str):
            rec["video"] = entry["video"]
        src = entry.get("source")
        if isinstance(src, str) and src in ALLOWED_OP_SOURCES:
            rec["source"] = src
        prompt = entry.get("prompt")
        if isinstance(prompt, str) and prompt.strip():
            rec["prompt"] = prompt.strip()
        roster[validated_portrait] = rec
        _write_op_roster(adir, roster)


def _write_op_key(key_file, api_key):
    parent = os.path.dirname(key_file)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = os.path.join(
        parent or ".",
        f".xai.key.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp",
    )
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        try:
            kf = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with kf:
            kf.write(api_key + "\n")
            kf.flush()
            os.fsync(kf.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, key_file)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_op_file_atomic(fp, raw_bytes, mode=None):
    parent = os.path.dirname(fp)
    os.makedirs(parent, exist_ok=True)
    tmp = os.path.join(parent, f".opimg.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "wb") as out:
            out.write(raw_bytes)
            out.flush()
            os.fsync(out.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, fp)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_op_image(adir, fn, raw):
    _write_op_file_atomic(os.path.join(adir, fn), raw)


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
    return (os.environ.get("DECK_BIND_HOST") or DEFAULT_BIND_HOST).strip() or DEFAULT_BIND_HOST


def is_insecure_lan_allowed():
    return os.environ.get("DECK_ALLOW_INSECURE_LAN", "").strip() == "1"


def validate_bind_host(bind_host=None, allow_insecure_lan=None):
    """Fail closed on non-loopback binds unless DECK_ALLOW_INSECURE_LAN=1 is explicitly set."""
    host = bind_host if bind_host is not None else get_bind_host()
    if is_loopback_host(host):
        return host
    allow = is_insecure_lan_allowed() if allow_insecure_lan is None else bool(allow_insecure_lan)
    if not allow:
        raise RuntimeError(
            f"Refusing plaintext non-loopback bind to {host!r}. "
            "Keep DECK_BIND_HOST on loopback (127.0.0.1) and access remotely via SSH local port forwarding "
            "(ssh -p 2222 -L 8400:127.0.0.1:8400 root@<tablet-ip>), "
            "or set DECK_ALLOW_INSECURE_LAN=1 to explicitly allow cleartext LAN binding."
        )
    LOGGER.warning(
        "DECK_ALLOW_INSECURE_LAN=1 is set; binding plaintext HTTP server to non-loopback host %r",
        host,
    )
    return host


def get_bind_port():
    try:
        return int(os.environ.get("DECK_PORT", str(DEFAULT_PORT)))
    except ValueError:
        return DEFAULT_PORT


def get_request_timeout():
    raw = os.environ.get("DECK_HTTP_TIMEOUT")
    if raw is None:
        return DEFAULT_REQUEST_TIMEOUT
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_REQUEST_TIMEOUT
    if not math.isfinite(val) or val <= 0:
        return DEFAULT_REQUEST_TIMEOUT
    return val


def get_max_concurrent_requests():
    raw = os.environ.get("DECK_MAX_CONCURRENT_REQUESTS")
    if raw is None:
        return DEFAULT_MAX_CONCURRENT_REQUESTS
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_CONCURRENT_REQUESTS
    if val <= 0:
        return DEFAULT_MAX_CONCURRENT_REQUESTS
    return val


def get_max_ws_clients():
    raw = os.environ.get("DECK_MAX_WS_CLIENTS")
    if raw is None:
        return DEFAULT_MAX_WS_CLIENTS
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_WS_CLIENTS
    if val <= 0:
        return DEFAULT_MAX_WS_CLIENTS
    return val


def init_auth_token(bind_host=None, token_file=None):
    """Load or provision the shared bearer token. Fails closed on non-loopback if missing/unreadable."""
    global AUTH_TOKEN
    host = bind_host if bind_host is not None else get_bind_host()
    tf = token_file if token_file is not None else os.environ.get("DECK_TOKEN_FILE", DECK_TOKEN_FILE)
    with _AUTH_LOCK:
        env_tok = os.environ.get("DECK_AUTH_TOKEN", "").strip()
        if env_tok:
            AUTH_TOKEN = env_tok
            return AUTH_TOKEN
        if os.path.exists(tf):
            try:
                with open(tf, "r", encoding="utf-8") as fh:
                    tok = fh.read().strip()
            except OSError as e:
                raise RuntimeError(f"Deck auth token file {tf} is unreadable: {e}") from e
            if not tok:
                raise RuntimeError(f"Deck auth token file {tf} is empty")
            AUTH_TOKEN = tok
            return AUTH_TOKEN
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
        except OSError:
            pass
        AUTH_TOKEN = tok
        return AUTH_TOKEN


def get_active_auth_token():
    if AUTH_TOKEN:
        return AUTH_TOKEN
    env_tok = os.environ.get("DECK_AUTH_TOKEN", "").strip()
    if env_tok:
        return env_tok
    tf = os.environ.get("DECK_TOKEN_FILE", DECK_TOKEN_FILE)
    if os.path.isfile(tf):
        try:
            with open(tf, "r", encoding="utf-8") as fh:
                tok = fh.read().strip()
            if tok:
                return tok
        except OSError:
            return None
    return None


def verify_auth_token(candidate):
    expected = get_active_auth_token()
    if not expected or not candidate or not isinstance(candidate, str):
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))


def load_fleet_tokens():
    """Load per-node fleet ingest token map from DECK_FLEET_TOKENS (JSON map or 0600 file)."""
    raw = os.environ.get("DECK_FLEET_TOKENS", "").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            LOGGER.warning("Ignoring malformed JSON in DECK_FLEET_TOKENS")
            return {}
    else:
        try:
            if os.path.islink(raw):
                LOGGER.warning("Ignoring symlink DECK_FLEET_TOKENS file %s", raw)
                return {}
            st = os.stat(raw)
            if not stat.S_ISREG(st.st_mode):
                LOGGER.warning("Ignoring non-regular DECK_FLEET_TOKENS path %s", raw)
                return {}
            if stat.S_IMODE(st.st_mode) & 0o077:
                LOGGER.warning("Ignoring DECK_FLEET_TOKENS file with permissive mode %o", stat.S_IMODE(st.st_mode))
                return {}
            with open(raw, "r", encoding="utf-8") as fh:
                parsed = json.load(fh)
        except (OSError, TypeError, ValueError) as exc:
            LOGGER.warning("Failed to load DECK_FLEET_TOKENS file %s: %s", raw, exc)
            return {}
    if not isinstance(parsed, dict):
        LOGGER.warning("Ignoring non-object DECK_FLEET_TOKENS configuration")
        return {}
    out = {}
    for k, v in parsed.items():
        nid = validate_node_id(k)
        if not nid or is_reserved_node_id(nid):
            continue
        if not isinstance(v, str):
            continue
        tok = v.strip()
        if not tok:
            continue
        out[nid] = tok
    return out


def get_fleet_ingest_token():
    """Return optional shared fleet ingest token from DECK_FLEET_INGEST_TOKEN."""
    tok = os.environ.get("DECK_FLEET_INGEST_TOKEN", "").strip()
    return tok or None


def verify_fleet_ingest_token(candidate):
    """Verify a token for POST /api/fleet/ingest.

    Returns (is_valid, bound_node_id). When matched against DECK_FLEET_TOKENS,
    bound_node_id is the node_id bound to that credential; otherwise None.
    """
    if not candidate or not isinstance(candidate, str):
        return False, None
    cand_bytes = candidate.encode("utf-8")
    fleet_map = load_fleet_tokens()
    matched_nid = None
    for nid, expected_tok in fleet_map.items():
        if hmac.compare_digest(cand_bytes, expected_tok.encode("utf-8")):
            if matched_nid is None:
                matched_nid = nid
    if matched_nid is not None:
        return True, matched_nid
    shared_tok = get_fleet_ingest_token()
    if shared_tok and hmac.compare_digest(cand_bytes, shared_tok.encode("utf-8")):
        return True, None
    if verify_auth_token(candidate):
        return True, None
    return False, None


def _inject_deck_token_meta(raw_html, token):
    if not token:
        return raw_html
    meta = ('<meta name="deck-token" content="' + html.escape(token, quote=True) + '">').encode("utf-8")
    idx = raw_html.lower().find(b"</head>")
    if idx != -1:
        return raw_html[:idx] + meta + b"\n" + raw_html[idx:]
    return meta + b"\n" + raw_html


_INLINE_SCRIPT_OPEN_RE = re.compile(rb"<script(?=(?:\s|>))(?![^>]*\bnonce\s*=)", re.IGNORECASE)


def _generate_csp_nonce():
    return secrets.token_urlsafe(24)


def _inject_script_nonce(raw_html, nonce):
    if not nonce:
        return raw_html
    attr = (' nonce="' + html.escape(nonce, quote=True) + '"').encode("ascii")
    return _INLINE_SCRIPT_OPEN_RE.sub(lambda m: m.group(0) + attr, raw_html)


def _build_html_csp(nonce, allow_blob_script=False):
    script_src = f"'self' 'nonce-{nonce}'"
    if allow_blob_script:
        script_src += " blob:"
    return (
        "default-src 'self'; "
        f"script-src {script_src}; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "font-src 'self' data:; "
        "media-src 'self' blob:; "
        "connect-src 'self' ws: wss:; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'self'; "
        "form-action 'self'"
    )

STATE = {"gov": "interactive", "guard": "unknown", "hb_ms": None, "hb_ok": False,
         "last_evt": deque(maxlen=12)}
LOCK = threading.Lock()

def rd(p, default=None):
    try:
        with open(p) as f:
            val = f.read().strip()
        return val if val else default
    except Exception:
        return default

def cpu_snapshot():
    cores = []
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("cpu"):
                parts = line.split()
                vals = list(map(int, parts[1:]))
                cores.append((parts[0], vals[3] + vals[4], sum(vals)))   # idle+iowait, total
    return cores

def thermal_zones():
    out = []
    for z in sorted(glob.glob("/sys/class/thermal/thermal_zone*")):
        t = rd(f"{z}/temp")
        typ = rd(f"{z}/type", os.path.basename(z))
        if not (t and t.lstrip("-").isdigit()):
            continue
        v = int(t)
        if typ.startswith("tsens"):
            v /= 10.0            # msm tsens: deci-degrees
        elif typ in ("xo_therm", "xo_therm_buf", "case_therm"):
            v /= 1.0             # whole degrees
        elif typ.startswith("pa_therm"):
            continue             # unconnected on this board
        else:
            v /= 1000.0          # bms/pmu/charger: milli-degrees
        if 0 < v < 90:
            out.append({"zone": typ, "c": round(v, 1)})
    return out

def zram_stats():
    mm = rd(f"{Z}/mm_stat")
    if not mm:
        return None
    parts = mm.split()
    if len(parts) < 5:
        return None
    try:
        orig, compr, same, mem_used, max_used = map(int, parts[:5])
    except ValueError:
        return None
    return {"orig_mb": orig >> 20, "compr_mb": compr >> 20, "same_pages": same,
            "used_mb": mem_used >> 20, "ratio": round(orig / max(compr + same, 1), 2)}

DEFAULT_POWER_PROFILE_STATE_DIR = os.environ.get(
    "DECK_POWER_PROFILE_STATE_DIR", "/data/local/lab/power_profile"
)


def _read_shared_host_guard_state(state_dir=None):
    """Read host-generated guard.state strictly read-only without touching /sys."""
    target_dir = DEFAULT_POWER_PROFILE_STATE_DIR if state_dir is None else state_dir
    if not target_dir:
        return None
    try:
        from deck.lab.power_profile.state_contract import read_guard_state
    except ImportError:
        try:
            from lab.power_profile.state_contract import read_guard_state
        except ImportError:
            return None
    status, data, _err = read_guard_state(target_dir)
    if status == "OK" and isinstance(data, dict):
        return data.get("token")
    return None


def battery():
    d = {k: rd(f"{B}/{k}") for k in
         ("capacity", "voltage_now", "current_now", "temp", "status", "charge_full")}
    try:
        d["mW"] = int(int(d["current_now"]) * int(d["voltage_now"]) / 1e9)  # uV*uA -> mW
    except Exception: d["mW"] = None
    from_local_sent = False
    try:
        with open(f"{SENT}/guard.state") as f:
            d["guard"] = f.read().split()[0]
            from_local_sent = True
    except Exception:
        shared_token = _read_shared_host_guard_state()
        d["guard"] = shared_token if shared_token is not None else STATE["guard"]
    if from_local_sent and d["guard"] in ("charging", "paused"):
        pid = _parse_guard_pid(rd(f"{SENT}/guard-daemon.pid"))
        if pid is None or not _is_guard_pid_alive(pid):
            d["guard"] = "standby"
    return d

def _wifi_from_proc(proc_path="/proc/net/wireless"):
    try:
        with open(proc_path) as f:
            for line in f:
                stripped = line.lstrip()
                if not stripped.startswith("wlan") or ":" not in stripped:
                    continue
                nums = stripped.split(":", 1)[1].split()
                if len(nums) < 3:
                    continue
                try:
                    res = {"link": float(nums[1]), "rssi": float(nums[2])}
                except ValueError:
                    continue
                if len(nums) >= 4:
                    try:
                        res["noise"] = float(nums[3])
                    except ValueError:
                        pass
                return res
    except Exception:
        pass
    return None

def _wifi_from_dumpsys():
    # ns fallback: binder path works everywhere
    try:
        out = subprocess.run(["/system/bin/dumpsys", "wifi"], capture_output=True, text=True, timeout=4).stdout
        m = re.search(r"rssi\[(-?\d+)\]", out) or re.search(r"\blevel:\s*(-?\d+),", out) or re.search(r"Level:\s*(-?\d+)", out)
        if m: return {"link": None, "rssi": int(m.group(1))}
    except Exception: pass
    return {}

def wifi(proc_path="/proc/net/wireless"):
    live = _wifi_from_proc(proc_path=proc_path)
    if live is not None:
        return live
    return _wifi_from_dumpsys()

def ips():
    try:
        out = subprocess.run(["ip", "-4", "addr", "show", "wlan0"], capture_output=True, text=True, timeout=4).stdout
        return re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out)
    except Exception: return []

def _scan_proc_telemetry(proc_root="/proc"):
    nproc = 0
    sshd = False
    try:
        entries = os.listdir(proc_root)
    except Exception:
        return 0, False
    for p in entries:
        if not p.isdigit():
            continue
        nproc += 1
        if not sshd:
            try:
                with open(f"{proc_root}/{p}/cmdline", "rb") as f:
                    if b"sshd" in f.read():
                        sshd = True
            except (FileNotFoundError, ProcessLookupError, PermissionError, OSError):
                pass
            except Exception:
                pass
    return nproc, sshd

def sshd_up():
    _, sshd = _scan_proc_telemetry()
    return sshd

PREV = {"cores": cpu_snapshot()}
_TELEMETRY_COLLECT_LOCK = threading.Lock()
_TELEMETRY_SNAPSHOT = None
TELEMETRY_INTERVAL = 2.0
TELEMETRY_ACTIVE_WINDOW = 30.0
TELEMETRY_SUBPROC_TTL = 20.0
_TELEMETRY_SUBPROC_CACHE = {
    "ips": None,
    "ips_ts": None,
    "wifi_fallback": None,
    "wifi_fallback_ts": None,
}
_TELEMETRY_LAST_REQUEST_TS = None
_TELEMETRY_WAKE = threading.Event()
_HEARTBEAT_WAKE = threading.Event()


def _reset_telemetry_subproc_cache():
    with _TELEMETRY_COLLECT_LOCK:
        _TELEMETRY_SUBPROC_CACHE["ips"] = None
        _TELEMETRY_SUBPROC_CACHE["ips_ts"] = None
        _TELEMETRY_SUBPROC_CACHE["wifi_fallback"] = None
        _TELEMETRY_SUBPROC_CACHE["wifi_fallback_ts"] = None


def _collect_cached_ips(now):
    cached_ts = _TELEMETRY_SUBPROC_CACHE["ips_ts"]
    if (
        cached_ts is not None
        and (now - cached_ts) < TELEMETRY_SUBPROC_TTL
        and _TELEMETRY_SUBPROC_CACHE["ips"] is not None
    ):
        return list(_TELEMETRY_SUBPROC_CACHE["ips"])
    val = ips()
    _TELEMETRY_SUBPROC_CACHE["ips"] = list(val)
    _TELEMETRY_SUBPROC_CACHE["ips_ts"] = now
    return val


def _collect_wifi_with_cached_fallback(now):
    live = _wifi_from_proc()
    if live is not None:
        _TELEMETRY_SUBPROC_CACHE["wifi_fallback"] = None
        _TELEMETRY_SUBPROC_CACHE["wifi_fallback_ts"] = None
        return live
    cached_ts = _TELEMETRY_SUBPROC_CACHE["wifi_fallback_ts"]
    if (
        cached_ts is not None
        and (now - cached_ts) < TELEMETRY_SUBPROC_TTL
        and _TELEMETRY_SUBPROC_CACHE["wifi_fallback"] is not None
    ):
        return dict(_TELEMETRY_SUBPROC_CACHE["wifi_fallback"])
    val = _wifi_from_dumpsys()
    _TELEMETRY_SUBPROC_CACHE["wifi_fallback"] = dict(val)
    _TELEMETRY_SUBPROC_CACHE["wifi_fallback_ts"] = now
    return val

ACKS_FILE = "/data/local/acks.json"
_ACKS_LOCK = threading.Lock()
MAX_POST_BYTES = 1_048_576
ACKS_MAX_BODY_BYTES = 4096
ACKS_MAX_ID_LEN = 128
ACKS_MAX_ENTRIES = 1000
ACKS_ALLOWED_STATES = frozenset(("ACK", "DIS"))
GNSS_JSONL = "/data/local/gnss.jsonl"
ALERTS_JSONL = "/data/local/alerts.jsonl"
ACTLOG_JSONL = "/data/local/actlog.jsonl"
ACTLOG_MAX_BYTES = int(os.environ.get("DECK_ACTLOG_MAX_BYTES", str(5 * 1024 * 1024)))
ACTLOG_BACKUPS = int(os.environ.get("DECK_ACTLOG_BACKUPS", "1"))
_ACTLOG_LOCK = threading.Lock()
RING_MANIFEST = "/data/local/linux/root/deck/lte/ring_manifest.txt"
TALK_DIR = "/data/local/talk"
ESTATE_MAC_FILE = "/data/local/estate_mac.json"


def append_actlog(record, path=None, max_bytes=None, backup_count=None):
    """Append one action record to actlog.jsonl with bounded rotation."""
    import sys
    for _p in (os.path.dirname(os.path.abspath(__file__)), "/root/deck"):
        if _p and _p not in sys.path:
            sys.path.insert(0, _p)
    from state_io import RotatingJsonlWriter

    target = ACTLOG_JSONL if path is None else path
    limit = ACTLOG_MAX_BYTES if max_bytes is None else max_bytes
    backups = ACTLOG_BACKUPS if backup_count is None else backup_count
    with _ACTLOG_LOCK:
        writer = RotatingJsonlWriter(
            target,
            max_bytes=limit,
            backup_count=backups,
            keep_open=False,
        )
        writer.write_record(record)

def _acks_read_unlocked():
    try:
        with open(ACKS_FILE, "r", encoding="utf-8") as f:
            data = json.loads(f.read())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}

def _acks_write_unlocked(data):
    parent = os.path.dirname(os.path.abspath(ACKS_FILE))
    os.makedirs(parent, exist_ok=True)
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent,
            prefix=".acks.",
            suffix=".tmp",
            delete=False,
        ) as af:
            tmp_path = af.name
            af.write(json.dumps(data))
            af.flush()
            os.fsync(af.fileno())
        os.replace(tmp_path, ACKS_FILE)
        tmp_path = None
    except Exception:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise

def acks_get():
    with _ACKS_LOCK:
        return _acks_read_unlocked()

def acks_set(aid, st):
    with _ACKS_LOCK:
        d = _acks_read_unlocked()
        if aid not in d and len(d) >= ACKS_MAX_ENTRIES:
            raise ValueError("ack_limit_exceeded")
        d[aid] = st
        _acks_write_unlocked(d)
        return d


class _JsonlTailer:
    """Thread-safe incremental JSONL byte-offset tailer with inode/truncation detection."""

    def __init__(self, on_reset, on_line):
        self._lock = threading.Lock()
        self._on_reset = on_reset
        self._on_line = on_line
        self._path = None
        self._dev = None
        self._ino = None
        self._offset = 0
        self._exists = False
        self._version = 0

    def reset(self):
        with self._lock:
            self._path = None
            self._dev = None
            self._ino = None
            self._offset = 0
            self._exists = False
            self._version += 1
            self._on_reset()

    def sync(self, path, reader):
        """Sync up to the latest complete newline-terminated line and invoke reader(exists, version) under lock."""
        with self._lock:
            if path != self._path:
                self._path = path
                self._dev = None
                self._ino = None
                self._offset = 0
                self._exists = False
                self._version += 1
                self._on_reset()
            try:
                st = os.stat(path)
            except OSError:
                if self._exists or self._offset != 0 or self._ino is not None:
                    self._dev = None
                    self._ino = None
                    self._offset = 0
                    self._exists = False
                    self._version += 1
                    self._on_reset()
                return reader(False, self._version)

            if (not self._exists) or (st.st_dev != self._dev) or (st.st_ino != self._ino) or (st.st_size < self._offset):
                self._dev = st.st_dev
                self._ino = st.st_ino
                self._offset = 0
                self._exists = True
                self._version += 1
                self._on_reset()

            if st.st_size > self._offset:
                try:
                    with open(path, "rb") as f:
                        f.seek(self._offset)
                        chunk = f.read()
                except OSError:
                    return reader(self._exists, self._version)
                if chunk:
                    last_nl = chunk.rfind(b"\n")
                    if last_nl != -1:
                        complete = chunk[:last_nl + 1]
                        self._offset += last_nl + 1
                        self._version += 1
                        for raw_line in complete.splitlines():
                            self._on_line(raw_line.decode("utf-8", "replace"))

            return reader(self._exists, self._version)


_GNSS_STATE = {"fix_n": 0, "nofix_n": 0, "streak": 0, "last_fix_ts": None}

def _gnss_reset():
    _GNSS_STATE["fix_n"] = 0
    _GNSS_STATE["nofix_n"] = 0
    _GNSS_STATE["streak"] = 0
    _GNSS_STATE["last_fix_ts"] = None

def _gnss_line(line):
    s = line.strip()
    if not s:
        return
    try:
        j = json.loads(s)
    except Exception:
        return
    if not isinstance(j, dict):
        return
    rec_type = j.get("type")
    if rec_type == "init":
        return
    has_fix_key = "fix" in j
    if not has_fix_key and rec_type not in ("fix", "nofix"):
        return
    if rec_type == "fix" or (has_fix_key and bool(j.get("fix"))):
        _GNSS_STATE["fix_n"] += 1
        _GNSS_STATE["streak"] = 0
        ts = j.get("ts")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts):
            _GNSS_STATE["last_fix_ts"] = ts
    elif rec_type == "nofix" or (has_fix_key and not j.get("fix")):
        _GNSS_STATE["nofix_n"] += 1
        _GNSS_STATE["streak"] += 1

_GNSS_TAILER = _JsonlTailer(_gnss_reset, _gnss_line)


_ALERTS_STATE = {"line_count": 0, "alerts": []}
_ALERTS_EXPORT_CACHE = {"version": None, "wd_sig": None, "acks_json": None, "sha256": None}
_ALERTS_EXPORT_LOCK = threading.Lock()
_WATCHDOG_ALERTS_CACHE = {"key": None, "alerts": []}
_WATCHDOG_ALERTS_LOCK = threading.Lock()

def _normalize_watchdog_alert(alert):
    rec = {
        k: v
        for k, v in alert.items()
        if not (isinstance(k, str) and k.startswith("_"))
    }
    rec["source"] = "watchdog"
    ts_val = "" if rec.get("ts") is None else rec.get("ts")
    rule_val = "" if rec.get("rule") is None else rec.get("rule")
    rec["ack_id"] = f"{ts_val}|{rule_val}"
    return rec

def _watchdog_alerts_read():
    path = f"{SENT}/watchdog_state.json"
    with _WATCHDOG_ALERTS_LOCK:
        sig = _stat_sig(path)
        key = (path, sig)
        if _WATCHDOG_ALERTS_CACHE["key"] == key:
            return list(_WATCHDOG_ALERTS_CACHE["alerts"]), key
        if sig is None:
            _WATCHDOG_ALERTS_CACHE["key"] = key
            _WATCHDOG_ALERTS_CACHE["alerts"] = []
            return [], key
        normalized = []
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.loads(f.read())
            if isinstance(data, dict):
                raw_alerts = data.get("alerts")
                if isinstance(raw_alerts, list):
                    for item in raw_alerts:
                        if isinstance(item, dict):
                            normalized.append(_normalize_watchdog_alert(item))
        except Exception:
            normalized = []
        _WATCHDOG_ALERTS_CACHE["key"] = key
        _WATCHDOG_ALERTS_CACHE["alerts"] = normalized
        return list(normalized), key

def _alerts_reset():
    _ALERTS_STATE["line_count"] = 0
    _ALERTS_STATE["alerts"].clear()

def _alerts_line(line):
    _ALERTS_STATE["line_count"] += 1
    s = line.strip()
    if not s:
        return
    try:
        _ALERTS_STATE["alerts"].append(json.loads(s))
    except Exception:
        pass

_ALERTS_TAILER = _JsonlTailer(_alerts_reset, _alerts_line)


_ACTLOG_STATE = deque(maxlen=30)

def _actlog_reset():
    _ACTLOG_STATE.clear()

def _actlog_line(line):
    s = line.strip()
    if not s:
        return
    try:
        _ACTLOG_STATE.append(json.loads(s))
    except Exception:
        pass

_ACTLOG_TAILER = _JsonlTailer(_actlog_reset, _actlog_line)


def alerts_count():
    jsonl_n = _ALERTS_TAILER.sync(
        ALERTS_JSONL,
        lambda exists, _ver: _ALERTS_STATE["line_count"] if exists else 0,
    )
    wd_alerts, _wd_sig = _watchdog_alerts_read()
    return jsonl_n + len(wd_alerts)


def actlog_recent():
    return _ACTLOG_TAILER.sync(
        ACTLOG_JSONL,
        lambda _exists, _ver: list(_ACTLOG_STATE),
    )


DAEMON_NAMES = {
    "deck_server": "deck_server.py", "rf_collector": "rf_collector.py",
    "rf_watchdog": "rf_watchdog.py",
    "lte_watch": "lte/lte_watch.py", "lte_decode": "lte_decode.py",
    "usb_pull": "usb_pull.py", "gnss_log": "gnss_log.py",
    "talk_ptt": "talk_ptt.py", "watchdog": "deck_supervisor.py",
    "ble_poll": "ble_poll.sh",
    "rndis_keep": "rndis_keep.py",
}
OPTIONAL_DAEMON_NAMES = {
    "sensor_daemon": "sensor_daemon.py",
}
RNDIS_STATUS_FILE = os.environ.get(
    "RNDIS_KEEP_STATUS_PATH", "/root/deck/run/rndis_keep.status.json"
)


def _read_rndis_status(path=None):
    target = RNDIS_STATUS_FILE if path is None else path
    if not target:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(target, flags)
    except OSError:
        return None
    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 65536:
            return None
        fh = os.fdopen(fd, "rb")
        fd_owned = False
        with fh:
            raw = fh.read(65537)
    except OSError:
        return None
    finally:
        if fd_owned:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(raw) > 65536:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    rec_count = data.get("recovery_count")
    if isinstance(rec_count, bool) or not isinstance(rec_count, int):
        rec_count = 0
    reconcile_ts = data.get("last_reconcile_ts")
    if (
        isinstance(reconcile_ts, bool)
        or not isinstance(reconcile_ts, (int, float))
        or not math.isfinite(reconcile_ts)
    ):
        reconcile_ts = None
    return {
        "iface": data.get("iface") if isinstance(data.get("iface"), str) else "rndis0",
        "cidr": data.get("cidr") if isinstance(data.get("cidr"), str) else "10.77.77.2/24",
        "state": data.get("state") if isinstance(data.get("state"), str) else None,
        "mode": data.get("mode") if isinstance(data.get("mode"), str) else None,
        "has_ip": bool(data.get("has_ip", False)),
        "recovery_count": rec_count,
        "last_reconcile_ts": reconcile_ts,
        "last_error": data.get("last_error") if isinstance(data.get("last_error"), str) else None,
    }
INPUT_DEVICES_PATH = os.environ.get("DECK_INPUT_DEVICES_PATH", "/proc/bus/input/devices")
SENSOR_NAME_PATTERNS = (
    "accel", "gyro", "light", "als", "magn", "compass", "prox", "prs",
)
DAEMON_SCAN_TTL = 5.0
_DAEMON_CACHE_LOCK = threading.Lock()
_DAEMON_CACHE = {"ts": 0.0, "alive": None}

def _sensor_hardware_available(input_devices_path=None):
    target = INPUT_DEVICES_PATH if input_devices_path is None else input_devices_path
    if not target:
        return False
    cur = None
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    cur = None
                elif line.startswith("N: Name="):
                    cur = line[8:].strip('"').lower()
                elif line.startswith("H: Handlers=") and cur:
                    handlers = line.split("=", 1)[1].split()
                    if any(tok.startswith("event") for tok in handlers):
                        if any(pat in cur for pat in SENSOR_NAME_PATTERNS):
                            return True
                    cur = None
    except OSError:
        return False
    return False

def _sensor_daemon_status(alive, input_devices_path=None, deck_dir=None):
    hw_available = _sensor_hardware_available(input_devices_path=input_devices_path)
    env_raw = os.environ.get("DECK_ENABLE_SENSOR_DAEMON")
    base_deck = DECK_DIR if deck_dir is None else deck_dir
    flag_path = os.path.join(base_deck, ".enable_sensor_daemon") if base_deck else ""
    flag_enabled = bool(flag_path and not os.path.islink(flag_path) and os.path.isfile(flag_path))
    if env_raw == "1":
        expected = True
    elif env_raw == "0":
        expected = False
    else:
        expected = hw_available or flag_enabled
    procs = int(alive.get("sensor_daemon", 0) or 0)
    if procs > 0:
        state = "running"
    elif expected:
        state = "down"
    elif env_raw == "0":
        state = "disabled"
    else:
        state = "unsupported"
    return {
        "running": procs > 0,
        "procs": procs,
        "hardware_available": hw_available,
        "expected": expected,
        "state": state,
    }

def _scan_daemons():
    all_names = dict(DAEMON_NAMES)
    all_names.update(OPTIONAL_DAEMON_NAMES)
    alive = dict((k, 0) for k in all_names)
    try:
        for p in os.listdir("/proc"):
            if not p.isdigit():
                continue
            try:
                with open("/proc/" + p + "/cmdline", "rb") as f:
                    c = f.read().replace(b"\x00", b" ").decode("utf-8", "ignore")
            except Exception:
                continue
            for k, v in all_names.items():
                if v in c:
                    alive[k] += 1
    except Exception:
        pass
    return alive

def _get_daemons():
    now = time.monotonic()
    with _DAEMON_CACHE_LOCK:
        if _DAEMON_CACHE["alive"] is not None and (now - _DAEMON_CACHE["ts"]) < DAEMON_SCAN_TTL:
            return dict(_DAEMON_CACHE["alive"])
        alive = _scan_daemons()
        _DAEMON_CACHE["alive"] = alive
        _DAEMON_CACHE["ts"] = time.monotonic()
        return dict(alive)

def vault(n=40):
    out = []
    try:
        with contextlib.closing(s2_db()) as c:
            if table_has_column(c, "ring_manifest", "node_id"):
                ring_nodes = get_local_ring_node_ids()
                placeholders = ",".join("?" for _ in ring_nodes)
                rows = c.execute(
                    f"select path,size,sha,ts from ring_manifest where node_id in ({placeholders}) order by ts desc limit ?",
                    (*ring_nodes, n),
                )
            else:
                rows = c.execute(
                    "select path,size,sha,ts from ring_manifest order by ts desc limit ?",
                    (n,),
                )
            for path, size, sha, ts in rows:
                fp, _ = _resolve_vault_path(path)
                out.append({"name": path, "size": size, "sha": sha, "ts": ts, "present": fp is not None})
    except Exception:
        pass
    return out

VAULT_VERIFY_CHUNK_SIZE = 65536
VAULT_VERIFY_MAX_BYTES = 256 * 1024 * 1024  # 256 MiB upper cap for ring segment verification

ALLOWED_ASSET_EXTS = ALLOWED_OP_IMAGE_EXTS + ALLOWED_OP_VIDEO_EXTS
ALLOWED_RING_EXTS = (".pcap", ".dlf")
ALLOWED_FONT_EXTS = (".woff2",)
ALLOWED_EXPORT_EXTS = (".csv",)

FILE_STREAM_CHUNK_SIZE = VAULT_VERIFY_CHUNK_SIZE
RING_FILE_MAX_BYTES = VAULT_VERIFY_MAX_BYTES
ASSET_FILE_MAX_BYTES = 32 * 1024 * 1024
FONT_FILE_MAX_BYTES = 8 * 1024 * 1024
EXPORT_FILE_MAX_BYTES = 64 * 1024 * 1024

_STATIC_ASSET_MIME = {
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def _is_valid_vault_name(name):
    if not isinstance(name, str) or not name or name in (".", ".."):
        return False
    if "\x00" in name or "/" in name or "\\" in name:
        return False
    return os.path.basename(name) == name


def _open_confined_file(root_dir, rel_segments, allowed_exts, max_bytes):
    """Open a regular file strictly confined under root_dir without following symlinks.

    Returns (file_obj, stat_result, err_status, err_code).
    """
    if not isinstance(root_dir, str) or not root_dir or not os.path.isdir(root_dir):
        return None, None, 404, "missing_root"
    if not isinstance(rel_segments, (tuple, list)) or not rel_segments:
        return None, None, 400, "invalid_path"
    for seg in rel_segments:
        if not _is_valid_vault_name(seg):
            return None, None, 400, "invalid_path"
    _, ext = os.path.splitext(rel_segments[-1])
    if allowed_exts is not None and ext.lower() not in allowed_exts:
        return None, None, 404, "disallowed_extension"

    base_real = os.path.realpath(root_dir)
    cur = base_real
    for seg in rel_segments:
        cur = os.path.join(cur, seg)
        if os.path.islink(cur):
            return None, None, 404, "invalid_path"

    cand_real = os.path.realpath(cur)
    try:
        if os.path.commonpath([base_real, cand_real]) != base_real or cand_real == base_real:
            return None, None, 404, "invalid_path"
    except ValueError:
        return None, None, 404, "invalid_path"

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(cand_real, flags)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return None, None, 404, "missing"
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR):
            return None, None, 404, "invalid_path"
        return None, None, 404, "io_error"

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None, None, 404, "invalid_path"
        if max_bytes is not None and st.st_size > max_bytes:
            os.close(fd)
            return None, None, 413, "too_large"
        fh = os.fdopen(fd, "rb")
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None, None, 404, "io_error"
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return fh, st, None, None


def _resolve_vault_path(name):
    if not _is_valid_vault_name(name):
        return None, "invalid_name"
    if name.startswith("usb__"):
        target_name = name[5:]
        if not _is_valid_vault_name(target_name):
            return None, "invalid_name"
        search_dirs = (USB_RING,)
    else:
        target_name = name
        search_dirs = (RING_DIR, USB_RING)
    for d in search_dirs:
        if not d or not os.path.isdir(d):
            continue
        base_real = os.path.realpath(d)
        cand = os.path.join(base_real, target_name)
        if os.path.islink(cand):
            return None, "invalid_path"
        cand_real = os.path.realpath(cand)
        try:
            if os.path.commonpath([base_real, cand_real]) != base_real:
                return None, "invalid_path"
        except ValueError:
            continue
        if os.path.isfile(cand_real):
            return cand_real, None
    return None, "missing"


def vault_verify(name, expect):
    fp, err = _resolve_vault_path(name)
    if err:
        return {"ok": False, "err": err, "name": name}
    try:
        fd = os.open(fp, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as e:
        if e.errno == errno.ELOOP:
            return {"ok": False, "err": "invalid_path", "name": name}
        if e.errno == errno.ENOENT:
            return {"ok": False, "err": "missing", "name": name}
        return {"ok": False, "err": "io_error", "name": name}
    try:
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode):
                return {"ok": False, "err": "invalid_path", "name": name}
            if st.st_size > VAULT_VERIFY_MAX_BYTES:
                return {"ok": False, "err": "too_large", "name": name}
            sha256 = hashlib.sha256()
            md5 = hashlib.md5()
            total = 0
            while True:
                chunk = f.read(VAULT_VERIFY_CHUNK_SIZE)
                if not chunk:
                    break
                total += len(chunk)
                if total > VAULT_VERIFY_MAX_BYTES:
                    return {"ok": False, "err": "too_large", "name": name}
                sha256.update(chunk)
                md5.update(chunk)
    except OSError:
        return {"ok": False, "err": "io_error", "name": name}
    h = sha256.hexdigest()
    m = md5.hexdigest()
    ok = (expect == h) or (expect == h[:32]) or (expect == m)
    return {"ok": ok, "sha": h, "name": name}

def alerts_export():
    jsonl_alerts, ver = _ALERTS_TAILER.sync(
        ALERTS_JSONL,
        lambda _exists, version: (list(_ALERTS_STATE["alerts"]), version),
    )
    wd_alerts, wd_sig = _watchdog_alerts_read()
    alerts = []
    for a in jsonl_alerts:
        if isinstance(a, dict):
            rec = dict(a)
            if not rec.get("source"):
                rec["source"] = "talk_ptt"
            alerts.append(rec)
        else:
            alerts.append(a)
    alerts.extend(dict(a) for a in wd_alerts)
    acks = acks_get()
    acks_json = json.dumps(acks, sort_keys=True)
    out = {"alerts": alerts, "acks": acks}
    with _ALERTS_EXPORT_LOCK:
        if (
            _ALERTS_EXPORT_CACHE["version"] == ver
            and _ALERTS_EXPORT_CACHE["wd_sig"] == wd_sig
            and _ALERTS_EXPORT_CACHE["acks_json"] == acks_json
        ):
            sha = _ALERTS_EXPORT_CACHE["sha256"]
        else:
            sha = hashlib.sha256(json.dumps(out, sort_keys=True).encode()).hexdigest()
            _ALERTS_EXPORT_CACHE["version"] = ver
            _ALERTS_EXPORT_CACHE["wd_sig"] = wd_sig
            _ALERTS_EXPORT_CACHE["acks_json"] = acks_json
            _ALERTS_EXPORT_CACHE["sha256"] = sha
    out["sha256"] = sha
    return out

def field_prov():
    d = _GNSS_TAILER.sync(
        GNSS_JSONL,
        lambda _exists, _ver: {
            "fix_n": _GNSS_STATE["fix_n"],
            "nofix_n": _GNSS_STATE["nofix_n"],
            "streak": _GNSS_STATE["streak"],
            "last_fix_ts": _GNSS_STATE["last_fix_ts"],
        },
    )
    try:
        with open(RING_MANIFEST) as f:
            d["ring_n"] = sum(1 for _ in f)
    except Exception:
        try:
            with contextlib.closing(s2_db()) as c:
                if table_has_column(c, "ring_manifest", "node_id"):
                    ring_nodes = get_local_ring_node_ids()
                    placeholders = ",".join("?" for _ in ring_nodes)
                    d["ring_n"] = c.execute(
                        f"select count(*) from ring_manifest where node_id in ({placeholders})",
                        ring_nodes,
                    ).fetchone()[0]
                else:
                    d["ring_n"] = c.execute("select count(*) from ring_manifest").fetchone()[0]
        except Exception:
            d["ring_n"] = -1
    try:
        d["talk_n"] = len([f for f in os.listdir(TALK_DIR) if f.endswith(".wav")])
    except Exception:
        d["talk_n"] = -1
    d["alerts_n"] = alerts_count()
    return d

def estate():
    d = {"ts": time.time()}
    d["battery_pct"] = None
    try:
        raw_batt = rd("/sys/class/power_supply/battery/capacity")
        if raw_batt is not None and not isinstance(raw_batt, bool):
            pct = int(raw_batt)
            if 0 <= pct <= 100:
                d["battery_pct"] = pct
    except Exception:
        d["battery_pct"] = None
    try: d["usb_online"] = rd("/sys/class/power_supply/usb/online", "0").strip()
    except Exception: d["usb_online"] = "0"
    alive = _get_daemons()
    sensor_status = _sensor_daemon_status(alive)
    d["daemons"] = alive
    d["sensor_daemon"] = sensor_status
    d["rndis_keep"] = _read_rndis_status()
    expected_keys = list(DAEMON_NAMES.keys())
    if sensor_status["expected"]:
        expected_keys.append("sensor_daemon")
    d["daemons_up"] = sum(1 for k in expected_keys if alive.get(k, 0) > 0)
    d["daemons_total"] = len(expected_keys)
    try: d["rfdb_bytes"] = os.path.getsize(RFDB)
    except Exception: d["rfdb_bytes"] = 0
    try:
        st = os.statvfs("/data")
        d["data_free_mb"] = (st.f_bavail * st.f_frsize) // 1048576
    except Exception: pass
    try:
        with open("/proc/uptime") as f:
            d["uptime_s"] = float(f.read().split()[0])
    except Exception: pass
    d["alerts_n"] = alerts_count()
    try:
        with open(ESTATE_MAC_FILE) as f:
            mac = json.loads(f.read())
        if isinstance(mac, dict):
            mac_ts = mac.get("ts")
            if isinstance(mac_ts, bool) or not isinstance(mac_ts, (int, float)) or not math.isfinite(mac_ts):
                mac["ts"] = None
            d["mac"] = mac
        else:
            d["mac"] = None
    except Exception:
        d["mac"] = None
    return d

_HEAT_FLEET_SQL = """
WITH hist AS (
    SELECT DISTINCT
        r.node_id AS node_id,
        MIN(? - 1, MAX(0, CAST((r.ts - ?) / ? AS INTEGER))) AS bkt,
        LOWER(substr(r.key, 3)) AS bssid_lc
    FROM rssi_hist r
    WHERE r.ts > ? AND r.key LIKE 'w:%'
),
wifi_dedup AS (
    SELECT node_id, bssid_lc, chan
    FROM (
        SELECT
            node_id,
            LOWER(bssid) AS bssid_lc,
            chan,
            ROW_NUMBER() OVER (
                PARTITION BY node_id, LOWER(bssid)
                ORDER BY COALESCE(last, 0) DESC, bssid DESC
            ) AS rn
        FROM wifi
        WHERE chan IS NOT NULL
    )
    WHERE rn = 1
)
SELECT w.chan, h.bkt, COUNT(DISTINCT h.bssid_lc)
FROM hist h
JOIN wifi_dedup w
  ON w.node_id = h.node_id AND w.bssid_lc = h.bssid_lc
GROUP BY w.chan, h.bkt
ORDER BY w.chan, h.bkt
"""

_HEAT_FLEET_NODE_SQL = """
WITH hist AS (
    SELECT DISTINCT
        r.node_id AS node_id,
        MIN(? - 1, MAX(0, CAST((r.ts - ?) / ? AS INTEGER))) AS bkt,
        LOWER(substr(r.key, 3)) AS bssid_lc
    FROM rssi_hist r
    WHERE r.ts > ? AND r.key LIKE 'w:%' AND r.node_id = ?
),
wifi_dedup AS (
    SELECT node_id, bssid_lc, chan
    FROM (
        SELECT
            node_id,
            LOWER(bssid) AS bssid_lc,
            chan,
            ROW_NUMBER() OVER (
                PARTITION BY node_id, LOWER(bssid)
                ORDER BY COALESCE(last, 0) DESC, bssid DESC
            ) AS rn
        FROM wifi
        WHERE chan IS NOT NULL AND node_id = ?
    )
    WHERE rn = 1
)
SELECT w.chan, h.bkt, COUNT(DISTINCT h.bssid_lc)
FROM hist h
JOIN wifi_dedup w
  ON w.node_id = h.node_id AND w.bssid_lc = h.bssid_lc
GROUP BY w.chan, h.bkt
ORDER BY w.chan, h.bkt
"""

_HEAT_LEGACY_SQL = """
WITH hist AS (
    SELECT DISTINCT
        MIN(? - 1, MAX(0, CAST((r.ts - ?) / ? AS INTEGER))) AS bkt,
        LOWER(substr(r.key, 3)) AS bssid_lc
    FROM rssi_hist r
    WHERE r.ts > ? AND r.key LIKE 'w:%'
),
wifi_dedup AS (
    SELECT bssid_lc, chan
    FROM (
        SELECT
            LOWER(bssid) AS bssid_lc,
            chan,
            ROW_NUMBER() OVER (
                PARTITION BY LOWER(bssid)
                ORDER BY COALESCE(last, 0) DESC, bssid DESC
            ) AS rn
        FROM wifi
        WHERE chan IS NOT NULL
    )
    WHERE rn = 1
)
SELECT w.chan, h.bkt, COUNT(DISTINCT h.bssid_lc)
FROM hist h
JOIN wifi_dedup w
  ON w.bssid_lc = h.bssid_lc
GROUP BY w.chan, h.bkt
ORDER BY w.chan, h.bkt
"""


def _heat_query_spec(t0, bucket, nb, *, has_node, node_id=None):
    """Return (sql, params) for SQLite pre-bucketed /api/heat aggregation."""
    t0_f = float(t0)
    bucket_f = float(bucket)
    if has_node:
        if node_id is not None:
            return _HEAT_FLEET_NODE_SQL, (nb, t0_f, bucket_f, t0_f, node_id, node_id)
        return _HEAT_FLEET_SQL, (nb, t0_f, bucket_f, t0_f)
    return _HEAT_LEGACY_SQL, (nb, t0_f, bucket_f, t0_f)


def heat(hours=6, bucket=300, node_id=None):
    now = time.time()
    t0 = now - hours * 3600
    nb = max(1, int(hours * 3600 / bucket))
    rows = []
    try:
        with contextlib.closing(s2_db()) as c:
            has_node = (
                table_has_column(c, "rssi_hist", "node_id")
                and table_has_column(c, "wifi", "node_id")
            )
            if not has_node and node_id is not None and node_id != get_local_node_id():
                return {"ts": now, "t0": t0, "bucket": bucket, "chans": [], "grid": {}}
            sql, params = _heat_query_spec(t0, bucket, nb, has_node=has_node, node_id=node_id)
            rows = c.execute(sql, params).fetchall()
    except Exception:
        rows = []
    grid = {}
    for chan, bkt, cnt in rows:
        if chan is None:
            continue
        row = grid.get(chan)
        if row is None:
            row = [0] * nb
            grid[chan] = row
        if 0 <= bkt < nb:
            row[bkt] = cnt
    chans = sorted(grid.keys())
    return {"ts": now, "t0": t0, "bucket": bucket, "chans": chans, "grid": grid}


_PRESENCE_HEAT_SQL = """
SELECT
    strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime') AS day_str,
    CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INTEGER) AS hr,
    COUNT(*) AS cnt
FROM rssi_hist
WHERE ts >= ? AND ts <= ?
GROUP BY day_str, hr
"""

_PRESENCE_HEAT_NODE_SQL = """
SELECT
    strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime') AS day_str,
    CAST(strftime('%H', ts, 'unixepoch', 'localtime') AS INTEGER) AS hr,
    COUNT(*) AS cnt
FROM rssi_hist
WHERE ts >= ? AND ts <= ? AND node_id = ?
GROUP BY day_str, hr
"""


def _presence_heat_query_spec(t0, now_ts, *, has_node=False, node_id=None):
    """Return (sql, params) for a single indexed 7-day x 24-hour presence query."""
    t0_f = float(t0)
    now_f = float(now_ts)
    if has_node and node_id is not None:
        return _PRESENCE_HEAT_NODE_SQL, (t0_f, now_f, node_id)
    return _PRESENCE_HEAT_SQL, (t0_f, now_f)


def presence_heat(now=None, node_id=None):
    """Aggregate rssi_hist detections into a 7-day x 24-hour local-time matrix."""
    now_ts = time.time() if now is None else float(now)
    now_lt = time.localtime(now_ts)
    y, m, d = now_lt.tm_year, now_lt.tm_mon, now_lt.tm_mday
    day_map = {}
    for dd in range(7):
        mid_ts = time.mktime((y, m, d - dd, 12, 0, 0, 0, 0, -1))
        day_map[time.strftime("%Y-%m-%d", time.localtime(mid_ts))] = dd
    t0 = time.mktime((y, m, d - 6, 0, 0, 0, 0, 0, -1))
    days = [[0] * 24 for _ in range(7)]
    rows = []
    with contextlib.closing(s2_db()) as c:
        effective_node = node_id
        has_node = False
        if node_id is not None:
            has_node = table_has_column(c, "rssi_hist", "node_id")
            if not has_node:
                if node_id != get_local_node_id():
                    return {"ts": round(now_ts), "t0": round(t0), "days": days, "peak": 0, "total": 0}
                effective_node = None
        sql, params = _presence_heat_query_spec(t0, now_ts, has_node=has_node, node_id=effective_node)
        rows = c.execute(sql, params).fetchall()
    peak = 0
    total = 0
    for day_str, hr, cnt in rows:
        dd = day_map.get(day_str)
        if dd is None or hr is None or not (0 <= hr < 24):
            continue
        val = int(cnt)
        days[dd][hr] = val
        total += val
        if val > peak:
            peak = val
    return {"ts": round(now_ts), "t0": round(t0), "days": days, "peak": peak, "total": total}

_ATLAS_IN_CHUNK = 500

_ATLAS_FLEET_SQL = """
WITH ranked AS (
    SELECT
        bssid, ssid, chan, mhz, rssi, node_id,
        LOWER(bssid) AS bssid_lc,
        ROW_NUMBER() OVER (
            PARTITION BY LOWER(bssid)
            ORDER BY COALESCE(last, 0) DESC, bssid DESC
        ) AS rn
    FROM wifi
),
counts AS (
    SELECT
        LOWER(bssid) AS bssid_lc,
        COUNT(DISTINCT node_id) AS node_count,
        COALESCE(MIN(CASE WHEN first > 0 THEN first END), MIN(first)) AS min_first,
        MAX(last) AS max_last
    FROM wifi
    GROUP BY LOWER(bssid)
)
SELECT
    r.bssid, r.ssid, r.chan, r.mhz, r.rssi, c.min_first AS first, c.max_last AS last, r.node_id,
    c.node_count
FROM ranked r
JOIN counts c ON c.bssid_lc = r.bssid_lc
WHERE r.rn = 1
ORDER BY c.max_last DESC, r.bssid DESC
LIMIT ?
"""

_ATLAS_FLEET_NODE_SQL = """
SELECT
    bssid, ssid, chan, mhz, rssi,
    COALESCE(min_pos_first, min_first) AS first,
    max_last AS last,
    node_id,
    1 AS node_count
FROM (
    SELECT
        bssid, ssid, chan, mhz, rssi, node_id,
        MIN(CASE WHEN first > 0 THEN first END) OVER (PARTITION BY LOWER(bssid)) AS min_pos_first,
        MIN(first) OVER (PARTITION BY LOWER(bssid)) AS min_first,
        MAX(last) OVER (PARTITION BY LOWER(bssid)) AS max_last,
        ROW_NUMBER() OVER (
            PARTITION BY LOWER(bssid)
            ORDER BY COALESCE(last, 0) DESC, bssid DESC
        ) AS rn
    FROM wifi
    WHERE node_id = ?
)
WHERE rn = 1
ORDER BY last DESC, bssid DESC
LIMIT ?
"""

_ATLAS_LEGACY_SQL = """
SELECT
    bssid, ssid, chan, mhz, rssi,
    COALESCE(min_pos_first, min_first) AS first,
    max_last AS last
FROM (
    SELECT
        bssid, ssid, chan, mhz, rssi,
        MIN(CASE WHEN first > 0 THEN first END) OVER (PARTITION BY LOWER(bssid)) AS min_pos_first,
        MIN(first) OVER (PARTITION BY LOWER(bssid)) AS min_first,
        MAX(last) OVER (PARTITION BY LOWER(bssid)) AS max_last,
        ROW_NUMBER() OVER (
            PARTITION BY LOWER(bssid)
            ORDER BY COALESCE(last, 0) DESC, bssid DESC
        ) AS rn
    FROM wifi
)
WHERE rn = 1
ORDER BY last DESC, bssid DESC
LIMIT ?
"""


def atlas(n=24, node_id=None):
    out = []
    try:
        if not n or n <= 0:
            return out
        with contextlib.closing(s2_db()) as c:
            has_wifi_node = table_has_column(c, "wifi", "node_id")
            if has_wifi_node:
                if node_id is not None:
                    rows = c.execute(_ATLAS_FLEET_NODE_SQL, (node_id, n)).fetchall()
                else:
                    rows = c.execute(_ATLAS_FLEET_SQL, (n,)).fetchall()
            else:
                local_nid = get_local_node_id()
                if node_id is not None and node_id != local_nid:
                    return out
                raw_rows = c.execute(_ATLAS_LEGACY_SQL, (n,)).fetchall()
                rows = [tuple(r) + (local_nid, 1) for r in raw_rows]
            if not rows:
                return out
            keys = list(dict.fromkeys("w:" + r[0].lower() for r in rows))
            selected = set(r[0].lower() for r in rows)
            labels = {}
            hist = {}
            scope_hist_node = (
                node_id is not None and table_has_column(c, "rssi_hist", "node_id")
            )
            chunk_size = max(1, int(_ATLAS_IN_CHUNK))
            for i in range(0, len(keys), chunk_size):
                chunk = keys[i:i + chunk_size]
                ph = ",".join("?" * len(chunk))
                for k, t in c.execute(f"select key,txt from notes where key in ({ph})", chunk):
                    labels[k] = t
                if scope_hist_node:
                    hist_cur = c.execute(
                        f"select key,count(*) from rssi_hist where node_id=? and key in ({ph}) group by key",
                        [node_id] + chunk,
                    )
                else:
                    hist_cur = c.execute(
                        f"select key,count(*) from rssi_hist where key in ({ph}) group by key",
                        chunk,
                    )
                for k, cnt in hist_cur:
                    hist[k] = cnt
            sight = {}
            scope_events_node = (
                node_id is not None and table_has_column(c, "events", "node_id")
            )
            if scope_events_node:
                ev_cur = c.execute(
                    "select data from events where kind='NEW_BSSID' and node_id=?",
                    (node_id,),
                )
            else:
                ev_cur = c.execute("select data from events where kind='NEW_BSSID'")
            for (mac,) in ev_cur:
                if not mac:
                    continue
                parts = str(mac).split()
                if not parts:
                    continue
                key = parts[0].lower()
                if key in selected:
                    sight[key] = sight.get(key, 0) + 1
            for r in rows:
                b = r[0]
                b_lo = b.lower()
                first, last = r[5], r[6]
                dwell_s = max(0, int(last - first)) if (first is not None and last is not None) else 0
                out.append({"bssid": b, "oui": b[:8].upper(), "ssid": r[1], "chan": r[2],
                            "mhz": r[3], "rssi": r[4], "first": first, "last": last,
                            "dwell_s": dwell_s, "hist_n": hist.get("w:" + b_lo, 0),
                            "sight_n": sight.get(b_lo, 0), "label": labels.get("w:" + b_lo, ""),
                            "node_id": r[7], "node_count": int(r[8])})
    except Exception:
        pass
    return out

def _is_cell_dict(item):
    return isinstance(item, dict) and (
        item.get("pci") is not None or item.get("earfcn") is not None
    )

def _parse_cells_payload(data):
    if not isinstance(data, (str, bytes, bytearray)):
        return []
    try:
        parsed = json.loads(data)
    except Exception:
        return []
    if isinstance(parsed, list):
        return [item for item in parsed if _is_cell_dict(item)]
    if isinstance(parsed, dict):
        cells = parsed.get("cells")
        if isinstance(cells, list):
            return [item for item in cells if _is_cell_dict(item)]
        if _is_cell_dict(parsed):
            return [parsed]
    return []

def _parse_lte_pci(raw):
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 <= raw <= 503 else None
    if isinstance(raw, str) and raw.isascii() and raw.isdigit():
        val = int(raw)
        return val if 0 <= val <= 503 else None
    return None

def _parse_lte_earfcn(raw):
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if cleaned and cleaned.isascii() and cleaned.isdigit():
            return int(cleaned)
    return None

def _parse_lte_dbm(raw):
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not math.isfinite(raw):
        return None
    if -140 <= raw <= -20:
        return raw
    return None

_LTE_CONTACT_CELLS_WINDOW_S = 86400
_LTE_CONTACT_CELLS_SCAN_LIMIT = 50000
_LTE_CONTACT_CELLS_BACKFILL_MATCH_LIMIT = 20
_LTE_CONTACT_CELLS_BACKFILL_ROW_LIMIT = 200
_LTE_HIST_CELLS_WINDOW_S = 7 * 86400
_LTE_HIST_CELLS_SCAN_LIMIT = 50000
_LTE_HIST_DAY_PROBE_LIMIT = 200

def _valid_finite_ts(ts):
    return isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts)

def _lookup_lte_contact_facts(conn, pci, earfcn=None):
    req_earfcn = _parse_lte_earfcn(earfcn) if earfcn is not None else None
    target_earfcn = req_earfcn
    found = False
    first_ts = None
    last_ts = None
    rsrp = None
    rssi = None
    fields = {
        "earfcn": None,
        "cell_id": None,
        "tac": None,
        "mcc": None,
        "mnc": None,
    }
    field_ts = {}

    def _note_ts(ts):
        nonlocal first_ts, last_ts
        if _valid_finite_ts(ts):
            if first_ts is None or ts < first_ts:
                first_ts = ts
            if last_ts is None or ts > last_ts:
                last_ts = ts

    try:
        max_ts_row = conn.execute("SELECT MAX(ts) FROM cells").fetchone()
        max_ts = max_ts_row[0] if max_ts_row else None
        if _valid_finite_ts(max_ts):
            min_ts = max_ts - _LTE_CONTACT_CELLS_WINDOW_S
            if req_earfcn is not None:
                cells_sql = (
                    "SELECT ts, data FROM cells "
                    "WHERE ts >= ? AND data LIKE ? AND data LIKE ? "
                    "ORDER BY ts DESC LIMIT ?"
                )
                cells_params = (
                    min_ts,
                    f"%{pci}%",
                    f"%{req_earfcn}%",
                    _LTE_CONTACT_CELLS_SCAN_LIMIT,
                )
            else:
                cells_sql = (
                    "SELECT ts, data FROM cells "
                    "WHERE ts >= ? AND data LIKE ? "
                    "ORDER BY ts DESC LIMIT ?"
                )
                cells_params = (
                    min_ts,
                    f"%{pci}%",
                    _LTE_CONTACT_CELLS_SCAN_LIMIT,
                )
            desc_early_exit = False
            matched_rows = 0
            rows_since_first_match = 0
            desc_cur = conn.execute(cells_sql, cells_params)
            try:
                for ts, data in desc_cur:
                    if found:
                        rows_since_first_match += 1
                    row_ts = ts if _valid_finite_ts(ts) else None
                    row_matched = False
                    for cell in reversed(_parse_cells_payload(data)):
                        if _parse_lte_pci(cell.get("pci")) != pci:
                            continue
                        ce = _parse_lte_earfcn(cell.get("earfcn"))
                        if target_earfcn is not None:
                            if ce != target_earfcn:
                                continue
                        elif ce is not None:
                            target_earfcn = ce
                        found = True
                        row_matched = True
                        if row_ts is not None:
                            _note_ts(row_ts)
                        if fields["earfcn"] is None and ce is not None:
                            fields["earfcn"] = ce
                            if row_ts is not None:
                                field_ts["earfcn"] = row_ts
                        if rsrp is None:
                            c_rsrp = _parse_lte_dbm(cell.get("rsrp"))
                            if c_rsrp is not None:
                                rsrp = c_rsrp
                        if rssi is None:
                            c_rssi = _parse_lte_dbm(cell.get("rssi"))
                            if c_rssi is not None:
                                rssi = c_rssi
                        if fields["cell_id"] is None:
                            c_cid = cell.get("cell_id") if cell.get("cell_id") is not None else cell.get("ci")
                            if c_cid is not None:
                                fields["cell_id"] = c_cid
                                if row_ts is not None:
                                    field_ts["cell_id"] = row_ts
                        for fk in ("tac", "mcc", "mnc"):
                            if fields[fk] is None and cell.get(fk) is not None:
                                fields[fk] = cell.get(fk)
                                if row_ts is not None:
                                    field_ts[fk] = row_ts
                    if row_matched:
                        matched_rows += 1
                    if found:
                        all_populated = (
                            fields["earfcn"] is not None
                            and rsrp is not None
                            and rssi is not None
                            and fields["cell_id"] is not None
                            and fields["tac"] is not None
                            and fields["mcc"] is not None
                            and fields["mnc"] is not None
                        )
                        if (
                            all_populated
                            or matched_rows >= _LTE_CONTACT_CELLS_BACKFILL_MATCH_LIMIT
                            or rows_since_first_match >= _LTE_CONTACT_CELLS_BACKFILL_ROW_LIMIT
                        ):
                            desc_early_exit = True
                            break
            finally:
                desc_cur.close()

            if found and desc_early_exit and (first_ts is None or first_ts > min_ts):
                if first_ts is not None:
                    if target_earfcn is not None:
                        asc_sql = (
                            "SELECT ts, data FROM cells "
                            "WHERE ts >= ? AND ts < ? AND data LIKE ? AND data LIKE ? "
                            "ORDER BY ts ASC LIMIT ?"
                        )
                        asc_params = (
                            min_ts,
                            first_ts,
                            f"%{pci}%",
                            f"%{target_earfcn}%",
                            _LTE_CONTACT_CELLS_SCAN_LIMIT,
                        )
                    else:
                        asc_sql = (
                            "SELECT ts, data FROM cells "
                            "WHERE ts >= ? AND ts < ? AND data LIKE ? "
                            "ORDER BY ts ASC LIMIT ?"
                        )
                        asc_params = (
                            min_ts,
                            first_ts,
                            f"%{pci}%",
                            _LTE_CONTACT_CELLS_SCAN_LIMIT,
                        )
                else:
                    if target_earfcn is not None:
                        asc_sql = (
                            "SELECT ts, data FROM cells "
                            "WHERE ts >= ? AND data LIKE ? AND data LIKE ? "
                            "ORDER BY ts ASC LIMIT ?"
                        )
                        asc_params = (
                            min_ts,
                            f"%{pci}%",
                            f"%{target_earfcn}%",
                            _LTE_CONTACT_CELLS_SCAN_LIMIT,
                        )
                    else:
                        asc_sql = (
                            "SELECT ts, data FROM cells "
                            "WHERE ts >= ? AND data LIKE ? "
                            "ORDER BY ts ASC LIMIT ?"
                        )
                        asc_params = (
                            min_ts,
                            f"%{pci}%",
                            _LTE_CONTACT_CELLS_SCAN_LIMIT,
                        )
                asc_cur = conn.execute(asc_sql, asc_params)
                try:
                    for ts, data in asc_cur:
                        row_ts = ts if _valid_finite_ts(ts) else None
                        if row_ts is None:
                            continue
                        matched_asc = False
                        for cell in _parse_cells_payload(data):
                            if _parse_lte_pci(cell.get("pci")) != pci:
                                continue
                            if target_earfcn is not None:
                                if _parse_lte_earfcn(cell.get("earfcn")) != target_earfcn:
                                    continue
                            matched_asc = True
                            break
                        if matched_asc:
                            _note_ts(row_ts)
                            break
                finally:
                    asc_cur.close()
    except sqlite3.OperationalError:
        pass

    try:
        has_sib1_earfcn = table_has_column(conn, "sib1", "earfcn")
        if has_sib1_earfcn:
            if target_earfcn is not None:
                sib_sql = (
                    "SELECT ts, earfcn, data FROM sib1 "
                    "WHERE pci=? AND (earfcn IS NULL OR TRIM(CAST(earfcn AS TEXT)) = '' "
                    "OR earfcn = ? OR TRIM(CAST(earfcn AS TEXT)) = ?) "
                    "ORDER BY ts DESC LIMIT 20"
                )
                sib_params = (pci, target_earfcn, str(target_earfcn))
            else:
                sib_sql = "SELECT ts, earfcn, data FROM sib1 WHERE pci=? ORDER BY ts DESC LIMIT 20"
                sib_params = (pci,)
        else:
            if target_earfcn is not None:
                sib_sql = (
                    "SELECT ts, NULL, data FROM sib1 "
                    "WHERE pci=? AND (data IS NULL OR data NOT LIKE '%\"earfcn\"%' "
                    "OR data LIKE '%\"earfcn\":null%' OR data LIKE '%\"earfcn\": null%' "
                    "OR data LIKE ?) "
                    "ORDER BY ts DESC LIMIT 20"
                )
                sib_params = (pci, f"%{target_earfcn}%")
            else:
                sib_sql = "SELECT ts, NULL, data FROM sib1 WHERE pci=? ORDER BY ts DESC LIMIT 20"
                sib_params = (pci,)
        sib_seen = set()
        sib_matched = False

        def _apply_sib_field(fk, val, sib_ts):
            if val is None or fk in sib_seen:
                return
            sib_seen.add(fk)
            if fields[fk] is None or (
                sib_ts is not None and (fk not in field_ts or sib_ts >= field_ts[fk])
            ):
                fields[fk] = val
                if sib_ts is not None:
                    field_ts[fk] = sib_ts

        for ts, sib_earfcn, data in conn.execute(sib_sql, sib_params):
            se = _parse_lte_earfcn(sib_earfcn)
            try:
                j = json.loads(data) if isinstance(data, (str, bytes, bytearray)) else None
            except Exception:
                j = None
            if se is None and isinstance(j, dict):
                se = _parse_lte_earfcn(j.get("earfcn"))
            if target_earfcn is not None:
                if se is not None and se != target_earfcn:
                    continue
            elif se is not None:
                target_earfcn = se
            found = True
            sib_matched = True
            row_ts = ts if _valid_finite_ts(ts) else None
            if row_ts is not None:
                _note_ts(row_ts)
            _apply_sib_field("earfcn", se, row_ts)
            if not isinstance(j, dict):
                continue
            for fk in ("cell_id", "tac", "mcc", "mnc"):
                _apply_sib_field(fk, j.get(fk), row_ts)

        if sib_matched:
            if target_earfcn is not None:
                if has_sib1_earfcn:
                    bounds_sql = (
                        "SELECT MIN(ts), MAX(ts) FROM sib1 "
                        "WHERE pci=? AND (earfcn = ? OR TRIM(CAST(earfcn AS TEXT)) = ? "
                        "OR ((earfcn IS NULL OR TRIM(CAST(earfcn AS TEXT)) = '') "
                        "AND (data IS NULL OR data NOT LIKE '%\"earfcn\"%' "
                        "OR data LIKE '%\"earfcn\":null%' OR data LIKE '%\"earfcn\": null%' "
                        "OR data LIKE ?)))"
                    )
                    bounds_params = (pci, target_earfcn, str(target_earfcn), f"%{target_earfcn}%")
                else:
                    bounds_sql = (
                        "SELECT MIN(ts), MAX(ts) FROM sib1 "
                        "WHERE pci=? AND (data IS NULL OR data NOT LIKE '%\"earfcn\"%' "
                        "OR data LIKE '%\"earfcn\":null%' OR data LIKE '%\"earfcn\": null%' "
                        "OR data LIKE ?)"
                    )
                    bounds_params = (pci, f"%{target_earfcn}%")
            else:
                bounds_sql = "SELECT MIN(ts), MAX(ts) FROM sib1 WHERE pci=?"
                bounds_params = (pci,)
            bounds = conn.execute(bounds_sql, bounds_params).fetchone()
            if bounds:
                _note_ts(bounds[0])
                _note_ts(bounds[1])
    except sqlite3.OperationalError:
        pass

    try:
        with open(SENT + "/decoded_cells.json") as fh:
            dec_cells = json.load(fh)
        if isinstance(dec_cells, list):
            for entry in dec_cells:
                if not isinstance(entry, dict):
                    continue
                if _parse_lte_pci(entry.get("pci")) != pci:
                    continue
                ce = _parse_lte_earfcn(entry.get("earfcn"))
                if target_earfcn is not None:
                    if ce != target_earfcn:
                        continue
                elif ce is not None:
                    target_earfcn = ce
                found = True
                for tk in ("ts", "mib_t", "first", "last"):
                    if _valid_finite_ts(entry.get(tk)):
                        _note_ts(entry.get(tk))
                if fields["earfcn"] is None and ce is not None:
                    fields["earfcn"] = ce
                if rsrp is None:
                    c_rsrp = _parse_lte_dbm(entry.get("rsrp"))
                    if c_rsrp is not None:
                        rsrp = c_rsrp
                if rssi is None:
                    c_rssi = _parse_lte_dbm(entry.get("rssi"))
                    if c_rssi is not None:
                        rssi = c_rssi
                if fields["cell_id"] is None:
                    c_cid = entry.get("cell_id") if entry.get("cell_id") is not None else entry.get("ci")
                    if c_cid is not None:
                        fields["cell_id"] = c_cid
                for fk in ("tac", "mcc", "mnc"):
                    if fields[fk] is None and entry.get(fk) is not None:
                        fields[fk] = entry.get(fk)
    except Exception:
        pass

    if not found:
        return None

    if req_earfcn is None:
        try:
            hist_bounds = conn.execute(
                "SELECT MIN(ts), MAX(ts) FROM rssi_hist WHERE key=?",
                (f"c:{pci}",),
            ).fetchone()
            if hist_bounds:
                _note_ts(hist_bounds[0])
                _note_ts(hist_bounds[1])
        except sqlite3.OperationalError:
            pass

    earfcn = fields["earfcn"]
    return {
        "pci": pci,
        "earfcn": earfcn,
        "mhz": earfcn_mhz(earfcn),
        "rsrp": rsrp,
        "rssi": rssi if rssi is not None else rsrp,
        "cell_id": fields["cell_id"],
        "tac": fields["tac"],
        "mcc": fields["mcc"],
        "mnc": fields["mnc"],
        "first": first_ts,
        "last": last_ts,
    }

def _compress_bucket_runs(buckets):
    if not buckets:
        return []
    ordered = sorted(buckets)
    runs = []
    start = ordered[0]
    end = ordered[0]
    for b in ordered[1:]:
        if b == end + 1:
            end = b
        else:
            runs.append([start, end])
            start = b
            end = b
    runs.append([start, end])
    return runs


def lte_truth(hours=24):
    bucket_s = 600
    win_s = max(bucket_s, hours * 3600)
    bucket_count = max(1, int(round(win_s / bucket_s)))
    out = {"hours": hours, "bucket_s": bucket_s, "bucket_count": bucket_count}
    try:
        with contextlib.closing(s2_db()) as c:
            now = time.time()
            t0 = now - win_s
            out["window_start"] = t0
            out["window_end"] = now
            rows = c.execute("select ts,sim,data from cells where ts>? order by ts", (t0,)).fetchall()
            per = {}
            sim = None
            sim_ts = None
            for ts, s_, data in rows:
                ts_f = float(ts)
                if s_:
                    sim = s_
                    sim_ts = ts_f
                b = int((ts_f - t0) // bucket_s)
                if b < 0:
                    b = 0
                elif b >= bucket_count:
                    b = bucket_count - 1
                for r in _parse_cells_payload(data):
                    pci = r.get("pci")
                    earfcn = r.get("earfcn")
                    k = (pci, earfcn)
                    e = per.get(k)
                    if e is None:
                        e = {"pci": pci, "earfcn": earfcn, "hits": [], "buckets": set()}
                        per[k] = e
                    e["hits"].append(ts_f)
                    e["buckets"].add(b)
            cells = []
            ordered = sorted(
                per.items(),
                key=lambda kv: (
                    -len(kv[1]["hits"]),
                    -kv[1]["hits"][-1],
                    kv[1]["pci"] is None,
                    str(kv[1]["pci"]),
                    kv[1]["earfcn"] is None,
                    str(kv[1]["earfcn"]),
                ),
            )
            for _, e in ordered[:10]:
                runs = _compress_bucket_runs(e["buckets"])
                cells.append({
                    "pci": e["pci"],
                    "earfcn": e["earfcn"],
                    "n": len(e["hits"]),
                    "first": e["hits"][0],
                    "last": e["hits"][-1],
                    "bucket_runs": runs,
                    "active_buckets": len(e["buckets"]),
                })
            out["cells"] = cells
            out["total_cells"] = len(per)
            out["sim"] = sim
            out["sim_ts"] = sim_ts
            mib = c.execute("select ts,json from mib order by ts desc limit 1").fetchone()
            out["mib"] = json.loads(mib[1]) if mib else None
            out["mib_ts"] = mib[0] if mib else None
    except Exception:
        pass
    return out

def _read_sysfs_int(path):
    raw = rd(path)
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _sync_telemetry_snapshot_fields(gov=None, brightness=None, max_brightness=None, guard=None):
    global _TELEMETRY_SNAPSHOT
    with LOCK:
        if _TELEMETRY_SNAPSHOT is not None:
            snap = dict(_TELEMETRY_SNAPSHOT)
            if gov is not None:
                snap["gov"] = gov
            if brightness is not None:
                snap["brightness"] = brightness
            if max_brightness is not None:
                snap["max_brightness"] = max_brightness
            if guard is not None:
                bat = dict(snap.get("battery") or {})
                bat["guard"] = guard
                snap["battery"] = bat
            _TELEMETRY_SNAPSHOT = snap
    _TELEMETRY_WAKE.set()


def _empty_telemetry_snapshot():
    return {
        "ts": time.time(),
        "utc": time.strftime("%H:%M:%S", time.gmtime()),
        "tz": time.strftime("%H:%M:%S %Z", time.localtime()),
        "cpu": [],
        "gov": None,
        "brightness": None,
        "max_brightness": None,
        "load": None,
        "mem": {},
        "zram": None,
        "thermal": [],
        "battery": {},
        "wifi": {},
        "ips": [],
        "minfree": None,
        "nproc": 0,
        "uptime": None,
        "sshd": False,
    }


def collect_telemetry_once():
    global _TELEMETRY_SNAPSHOT

    def _safe_subsys(name, fn, default):
        try:
            return fn()
        except Exception:
            LOGGER.warning("telemetry subsystem %s failed", name, exc_info=True)
            return default

    with _TELEMETRY_COLLECT_LOCK:
        per = []
        try:
            cur = cpu_snapshot()
        except Exception:
            LOGGER.warning("telemetry subsystem cpu_snapshot failed", exc_info=True)
            cur = None
        if cur is not None:
            prev_by_name = {
                name: (idle, tot)
                for name, idle, tot in (PREV.get("cores") or ())
                if name != "cpu"
            }
            for name, idle, tot in cur:
                if name == "cpu" or not name.startswith("cpu"):
                    continue
                try:
                    n = int(name[3:])
                except ValueError:
                    continue
                prev = prev_by_name.get(name)
                if prev is not None:
                    p_idle, p_tot = prev
                    dt = tot - p_tot
                    di = idle - p_idle
                    if dt > 0:
                        load = round(max(0.0, min(100.0, 100.0 * (1.0 - di / dt))), 1)
                    else:
                        load = 0.0
                else:
                    load = 0.0
                raw_freq = rd(f"/sys/devices/system/cpu/cpu{n}/cpufreq/scaling_cur_freq", 0)
                try:
                    mhz = int(raw_freq) // 1000
                except (TypeError, ValueError):
                    mhz = 0
                per.append({"core": n, "load": load, "mhz": mhz})
            PREV["cores"] = cur
        mem = {}
        try:
            with open("/proc/meminfo") as f:
                for line in f:
                    k, v = line.split(":")[0], int(line.split()[1])
                    if k in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                        mem[k] = v >> 10
        except Exception:
            pass
        try:
            with open("/proc/uptime") as f:
                u = float(f.read().split()[0])
            uptime_str = f"{int(u)//3600}h{int(u)%3600//60}m"
        except Exception:
            uptime_str = None
        nproc, sshd = _safe_subsys("proc_telemetry", _scan_proc_telemetry, (0, False))
        now_mono = time.monotonic()
        snap = {
            "ts": time.time(),
            "utc": time.strftime("%H:%M:%S", time.gmtime()),
            "tz": time.strftime("%H:%M:%S %Z", time.localtime()),
            "cpu": per,
            "gov": _safe_subsys("gov", lambda: rd("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"), None),
            "brightness": _safe_subsys("brightness", lambda: _read_sysfs_int(BACKLIGHT_BRIGHTNESS_PATH), None),
            "max_brightness": _safe_subsys("max_brightness", lambda: _read_sysfs_int(BACKLIGHT_MAX_BRIGHTNESS_PATH), None),
            "load": _safe_subsys("load", lambda: rd("/proc/loadavg"), None),
            "mem": mem,
            "zram": _safe_subsys("zram", zram_stats, None),
            "thermal": _safe_subsys("thermal", thermal_zones, []),
            "battery": _safe_subsys("battery", battery, {}),
            "wifi": _safe_subsys("wifi", lambda: _collect_wifi_with_cached_fallback(now_mono), {}),
            "ips": _safe_subsys("ips", lambda: _collect_cached_ips(now_mono), []),
            "minfree": _safe_subsys("minfree", lambda: rd("/sys/module/lowmemorykiller/parameters/minfree"), None),
            "nproc": nproc,
            "uptime": uptime_str,
            "sshd": sshd,
        }
    with LOCK:
        _TELEMETRY_SNAPSHOT = snap
    return snap


def _telemetry_is_active(active_window):
    with LOCK:
        last_req = _TELEMETRY_LAST_REQUEST_TS
    if last_req is None:
        return False
    return (time.monotonic() - last_req) < active_window


def telemetry_loop(interval=TELEMETRY_INTERVAL, stop_event=None, active_window=None):
    win = TELEMETRY_ACTIVE_WINDOW if active_window is None else active_window
    wait_slice = min(interval, 0.05) if interval > 0 else 0.05
    while True:
        if stop_event is not None and stop_event.is_set():
            return
        if not _telemetry_is_active(win):
            _TELEMETRY_WAKE.clear()
            if _telemetry_is_active(win):
                continue
            if stop_event is not None:
                while not stop_event.is_set():
                    if _TELEMETRY_WAKE.wait(timeout=wait_slice):
                        break
                if stop_event.is_set():
                    return
            else:
                _TELEMETRY_WAKE.wait()
            continue
        try:
            collect_telemetry_once()
        except Exception:
            LOGGER.exception("telemetry_loop collection failed")
        if stop_event is not None:
            if stop_event.wait(interval):
                return
        else:
            time.sleep(interval)


def telemetry():
    global _TELEMETRY_LAST_REQUEST_TS
    now = time.monotonic()
    with LOCK:
        _TELEMETRY_LAST_REQUEST_TS = now
        snap = _TELEMETRY_SNAPSHOT
        hb_ok = STATE["hb_ok"]
        hb_ms = STATE["hb_ms"]
        events = list(STATE["last_evt"])
    _TELEMETRY_WAKE.set()
    _HEARTBEAT_WAKE.set()
    if snap is None:
        out = _empty_telemetry_snapshot()
    else:
        out = dict(snap)
    out["hb_ok"] = hb_ok
    out["hb_ms"] = hb_ms
    out["events"] = events
    return out

def evt(src, msg):
    with LOCK:
        STATE["last_evt"].append({"t": time.strftime("%H:%M:%S", time.gmtime()), "src": src, "msg": msg})

def heartbeat_loop(interval=HEARTBEAT_INTERVAL, stop_event=None, target=None, active_window=None):
    hb_target = HEARTBEAT_TARGET if target is None else target
    if not hb_target:
        return
    win = TELEMETRY_ACTIVE_WINDOW if active_window is None else active_window
    wait_slice = min(interval, 0.05) if interval > 0 else 0.05
    while True:
        if stop_event is not None and stop_event.is_set():
            return
        if not _telemetry_is_active(win):
            _HEARTBEAT_WAKE.clear()
            if _telemetry_is_active(win):
                continue
            if stop_event is not None:
                while not stop_event.is_set():
                    if _HEARTBEAT_WAKE.wait(timeout=wait_slice):
                        break
                if stop_event.is_set():
                    return
            else:
                _HEARTBEAT_WAKE.wait()
            continue
        try:
            t0 = time.monotonic()
            with socket.create_connection(hb_target, timeout=HEARTBEAT_TIMEOUT):
                hb_ms = round((time.monotonic() - t0) * 1000, 1)
            with LOCK:
                STATE["hb_ms"] = hb_ms
                STATE["hb_ok"] = True
        except Exception:
            with LOCK:
                STATE["hb_ok"] = False
                STATE["hb_ms"] = None
        if stop_event is not None:
            if stop_event.wait(interval):
                return
        else:
            time.sleep(interval)

def tail_logs():
    lines = []
    for f in LOGTAIL:
        try:
            with open(f) as fh:
                lines += fh.readlines()[-30:]
        except Exception: pass
    return lines[-60:]

def _readf_allowlist_map(base_dir=None):
    root = READF_BASE_DIR if base_dir is None else base_dir
    mapping = {}
    for name in READF_ALLOWED_FILENAMES:
        target = os.path.join(root, "edge-core", name)
        mapping[f"edge-core/{name}"] = target
        mapping[f"/data/adb/edge-core/{name}"] = target
    return mapping


def _read_allowed_state_file(requested_file, base_dir=None):
    if not isinstance(requested_file, str):
        return {"ok": False, "err": "not whitelisted"}
    root = READF_BASE_DIR if base_dir is None else base_dir
    target = _readf_allowlist_map(root).get(requested_file)
    if target is None:
        return {"ok": False, "err": "not whitelisted"}
    real_root = os.path.realpath(root)
    real_base = os.path.realpath(os.path.join(root, "edge-core"))
    real_target = os.path.realpath(target)
    try:
        if (
            os.path.commonpath([real_root, real_base]) != real_root
            or os.path.commonpath([real_base, real_target]) != real_base
            or real_target == real_base
        ):
            return {"ok": False, "err": "not whitelisted"}
    except ValueError:
        return {"ok": False, "err": "not whitelisted"}

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = None
    try:
        fd = os.open(target, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return {"ok": False, "err": "not whitelisted"}
        with os.fdopen(fd, "rb") as fh:
            fd = None
            raw = fh.read(READF_MAX_BYTES)
    except OSError as e:
        if e.errno == errno.ELOOP:
            return {"ok": False, "err": "not whitelisted"}
        return {"ok": False, "err": str(e)}
    except Exception as e:
        return {"ok": False, "err": str(e)}
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    text = raw.decode("utf-8", errors="replace")
    total_len = len(text) if st.st_size <= READF_MAX_BYTES else st.st_size
    return {"ok": True, "len": total_len, "head": text[:READF_MAX_CHARS]}


_GUARD_TOGGLE_LOCK = threading.Lock()
GUARD_STOP_TIMEOUT = 3.0
GUARD_STOP_POLL_INTERVAL = 0.05


def _parse_guard_pid(raw):
    if not raw:
        return None
    text = str(raw).strip()
    if not text.isdigit():
        return None
    pid = int(text)
    return pid if pid > 0 else None


def _is_guard_cmdline(raw_cmdline):
    if not raw_cmdline:
        return False
    if isinstance(raw_cmdline, bytes):
        raw_cmdline = raw_cmdline.decode("utf-8", errors="replace")
    args = [arg for arg in raw_cmdline.split("\x00") if arg]
    if not args:
        return False
    targets = {"battery_guard.py", os.path.basename(GUARD_SCRIPT)}
    for arg in args:
        if arg == GUARD_SCRIPT or os.path.basename(arg) in targets:
            return True
    return False


def _is_guard_pid_alive(pid):
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    # Non-blocking reap in case the guard was spawned by this process and already exited
    try:
        waited_pid, _ = os.waitpid(pid, os.WNOHANG)
        if waited_pid == pid:
            return False
    except ChildProcessError:
        pass
    except OSError:
        pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    # Check /proc/<pid>/stat to avoid treating a zombie process as live
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
            stat_txt = fh.read()
        rparen = stat_txt.rfind(")")
        if rparen != -1:
            fields = stat_txt[rparen + 1:].split()
            if fields and fields[0] in ("Z", "X"):
                return False
    except OSError:
        return False
    # Verify /proc/<pid>/cmdline references battery_guard.py to prevent PID-reuse hazards
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            raw_cmdline = fh.read()
    except OSError:
        return False
    return _is_guard_cmdline(raw_cmdline)


def _wait_for_guard_exit(pid, timeout=None, poll_interval=None):
    timeout_s = GUARD_STOP_TIMEOUT if timeout is None else float(timeout)
    poll_s = GUARD_STOP_POLL_INTERVAL if poll_interval is None else float(poll_interval)
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        if not _is_guard_pid_alive(pid):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(poll_s, remaining))


def _read_guard_state_token(statef):
    try:
        with open(statef, "r", encoding="utf-8") as fh:
            parts = fh.read().split()
            return parts[0] if parts else None
    except OSError:
        return None


def _import_write_guard_state():
    try:
        from deck.lab.power_profile.battery_guard import write_guard_state
        return write_guard_state
    except ImportError:
        parent = os.path.dirname(DECK_DIR)
        if parent not in sys.path:
            sys.path.insert(0, parent)
        from deck.lab.power_profile.battery_guard import write_guard_state
        return write_guard_state


def _import_restore_paused_pmic_charging():
    try:
        from deck.lab.power_profile.battery_guard import restore_paused_pmic_charging
        return restore_paused_pmic_charging
    except ImportError:
        parent = os.path.dirname(DECK_DIR)
        if parent not in sys.path:
            sys.path.insert(0, parent)
        from deck.lab.power_profile.battery_guard import restore_paused_pmic_charging
        return restore_paused_pmic_charging


def _resolve_guard_restore_paths():
    sys_root = None
    lock_path = None
    out_dir = None
    args = list(GUARD_EXTRA_ARGS)
    i = 0
    while i < len(args):
        tok = str(args[i])
        if tok == "--sys-root" and i + 1 < len(args):
            sys_root = str(args[i + 1])
            i += 2
            continue
        if tok.startswith("--sys-root="):
            sys_root = tok.split("=", 1)[1]
            i += 1
            continue
        if tok == "--lock-path" and i + 1 < len(args):
            lock_path = str(args[i + 1])
            i += 2
            continue
        if tok.startswith("--lock-path="):
            lock_path = tok.split("=", 1)[1]
            i += 1
            continue
        if tok == "--out-dir" and i + 1 < len(args):
            out_dir = str(args[i + 1])
            i += 2
            continue
        if tok.startswith("--out-dir="):
            out_dir = tok.split("=", 1)[1]
            i += 1
            continue
        i += 1

    if not sys_root:
        b_norm = os.path.normpath(B)
        ps_dir = os.path.dirname(b_norm)
        cls_dir = os.path.dirname(ps_dir)
        sys_candidate = os.path.dirname(cls_dir)
        if (
            os.path.basename(b_norm) == "battery"
            and os.path.basename(ps_dir) == "power_supply"
            and os.path.basename(cls_dir) == "class"
            and sys_candidate
        ):
            sys_root = sys_candidate
        else:
            sys_root = "/sys"

    return sys_root, lock_path, out_dir


def _read_battery_capacity():
    raw = rd(f"{B}/capacity")
    if raw is None:
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _read_guard_ready_file(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _clear_guard_pid_file(pidf):
    try:
        _write_op_file_atomic(pidf, b"")
    except OSError as exc:
        LOGGER.warning("failed to clear %s: %s", pidf, exc)


def _reap_failed_guard_proc(proc, *, grace_timeout=0.0, term_timeout=None, kill_timeout=None):
    """Ensure a failed or timed-out guard child is terminated and reaped."""
    if proc.poll() is not None:
        return
    term_s = GUARD_ABORT_TERM_TIMEOUT if term_timeout is None else max(0.0, float(term_timeout))
    kill_s = GUARD_ABORT_KILL_TIMEOUT if kill_timeout is None else max(0.0, float(kill_timeout))
    if grace_timeout > 0:
        try:
            proc.wait(timeout=float(grace_timeout))
            return
        except subprocess.TimeoutExpired:
            pass
        except OSError:
            return
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=term_s)
        return
    except subprocess.TimeoutExpired:
        pass
    except OSError:
        return
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=kill_s)
    except (subprocess.TimeoutExpired, OSError):
        LOGGER.warning("guard child pid %s did not exit after SIGKILL", getattr(proc, "pid", "?"))


def _handle_guard_toggle(value):
    if value not in ("on", "off"):
        if value is None or value == "":
            return {"ok": False, "err": "missing guard_toggle value (expected 'on' or 'off')"}
        return {"ok": False, "err": "invalid guard_toggle value (expected 'on' or 'off')"}
    with _GUARD_TOGGLE_LOCK:
        pidf = f"{SENT}/guard-daemon.pid"
        statef = f"{SENT}/guard.state"
        pid = _parse_guard_pid(rd(pidf))

        if value == "off":
            stopped_live = False
            if pid is not None and _is_guard_pid_alive(pid):
                try:
                    os.kill(pid, signal.SIGTERM)
                    stopped_live = True
                except ProcessLookupError:
                    try:
                        os.waitpid(pid, os.WNOHANG)
                    except OSError:
                        pass
                    stopped_live = False
                except PermissionError as exc:
                    return {"ok": False, "err": f"permission denied stopping guard pid {pid}: {exc}"}
                if stopped_live and not _wait_for_guard_exit(pid):
                    return {
                        "ok": False,
                        "err": f"timed out waiting for guard pid {pid} to exit",
                        "pid": pid,
                    }
            try:
                _write_op_file_atomic(pidf, b"")
            except OSError as exc:
                LOGGER.warning("failed to clear %s: %s", pidf, exc)
            if stopped_live:
                current_state = _read_guard_state_token(statef)
                if current_state not in ("off", "standby"):
                    write_guard_state = _import_write_guard_state()
                    ok, err = write_guard_state(statef, "off", _read_battery_capacity())
                    if not ok:
                        return {"ok": False, "err": err or "failed to write guard.state"}
            else:
                write_guard_state = _import_write_guard_state()
                cap = _read_battery_capacity()
                restore_paused_pmic_charging = _import_restore_paused_pmic_charging()
                sys_root, lock_path, out_dir = _resolve_guard_restore_paths()
                restore_res = restore_paused_pmic_charging(
                    sys_root=sys_root,
                    lock_path=lock_path,
                    out_dir=out_dir,
                )
                if not restore_res.get("ok"):
                    state_ok, state_err = write_guard_state(statef, "standby", cap)
                    if not state_ok:
                        LOGGER.warning("failed to write standby to %s: %s", statef, state_err)
                    return {
                        "ok": False,
                        "err": restore_res.get("error") or "failed to restore PMIC charging",
                    }
                ok, err = write_guard_state(statef, "off", cap)
                if not ok:
                    return {"ok": False, "err": err or "failed to write guard.state"}
            evt("CTRL", "guard OFF")
            _sync_telemetry_snapshot_fields(guard=_read_guard_state_token(statef) or "off")
            return {"ok": True}

        if pid is not None and _is_guard_pid_alive(pid):
            evt("CTRL", f"guard already running (pid {pid})")
            _sync_telemetry_snapshot_fields(guard=_read_guard_state_token(statef))
            return {"ok": True, "pid": pid, "already_running": True}

        child_env = os.environ.copy()
        child_env["DECK_LAB_POWER_PROFILE"] = "1"
        ready_path = os.path.join(
            SENT,
            f".guard-ready-{os.getpid()}-{secrets.token_hex(6)}.json",
        )
        cmd = [
            sys.executable or "/usr/bin/python3",
            GUARD_SCRIPT,
            "--guard-state-path",
            statef,
            *GUARD_EXTRA_ARGS,
            "--ready-file",
            ready_path,
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                close_fds=True,
            )
        except OSError as exc:
            return {"ok": False, "err": str(exc)}

        handled_proc = False
        try:
            deadline = time.monotonic() + GUARD_READY_TIMEOUT
            ready_payload = None
            exit_code = None
            while True:
                ready_payload = _read_guard_ready_file(ready_path)
                if ready_payload is not None:
                    break
                exit_code = proc.poll()
                if exit_code is not None:
                    ready_payload = _read_guard_ready_file(ready_path)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(GUARD_READY_POLL_INTERVAL, remaining))

            status = (
                str(ready_payload.get("status", "")).strip().lower()
                if isinstance(ready_payload, dict)
                else ""
            )
            if status == "ok":
                if proc.poll() is None and _is_guard_pid_alive(proc.pid):
                    try:
                        _write_op_file_atomic(pidf, f"{proc.pid}\n".encode("utf-8"))
                    except OSError as exc:
                        LOGGER.warning("failed to record guard pid in %s: %s", pidf, exc)
                    handled_proc = True
                    evt("CTRL", f"guard ON (pid {proc.pid})")
                    _sync_telemetry_snapshot_fields(guard=_read_guard_state_token(statef))
                    return {"ok": True, "pid": proc.pid}
                rc = proc.poll()
                _reap_failed_guard_proc(proc)
                handled_proc = True
                reason = f"guard exited immediately after ready (rc={rc})"
            elif isinstance(ready_payload, dict):
                reason = str(ready_payload.get("reason") or status or "standby")
                _reap_failed_guard_proc(proc, grace_timeout=0.2)
                handled_proc = True
            elif exit_code is not None:
                _reap_failed_guard_proc(proc)
                handled_proc = True
                reason = f"guard exited during startup (rc={exit_code})"
            else:
                _reap_failed_guard_proc(proc)
                handled_proc = True
                reason = f"guard startup timed out after {GUARD_READY_TIMEOUT:.1f}s"

            _clear_guard_pid_file(pidf)
            LOGGER.warning("guard startup standby/failure: %s", reason)
            evt("CTRL", f"guard standby: {reason}")
            return {"ok": False, "err": f"guard entered standby: {reason}"}
        finally:
            if not handled_proc and proc.poll() is None:
                _reap_failed_guard_proc(proc)
            try:
                os.unlink(ready_path)
            except OSError:
                pass


def _lte_pci_from_canonical_key(key):
    if isinstance(key, str) and key.startswith("c:"):
        return _parse_lte_pci(key[2:])
    return None


def _parse_lte_contact_key(key):
    if not isinstance(key, str):
        return (None, None)
    k = key.strip()
    if k.startswith("L:"):
        parts = k.split(":")
        if len(parts) == 3 and parts[2].strip():
            pci = _parse_lte_pci(parts[1].strip())
            if pci is not None:
                return (pci, _parse_lte_earfcn(parts[2].strip()))
    elif k.startswith("c:"):
        pci = _parse_lte_pci(k[2:].strip())
        if pci is not None:
            return (pci, None)
    return (None, None)


def _norm_contact_key(key):
    if not isinstance(key, str):
        return key
    k = key.strip()
    if k.startswith("w:"):
        return "w:" + k[2:].strip().lower()
    if k.startswith("L:"):
        parts = k.split(":")
        if len(parts) == 3 and parts[2].strip():
            pci = _parse_lte_pci(parts[1].strip())
            if pci is not None:
                return f"c:{pci}"
    elif k.startswith("c:"):
        pci = _parse_lte_pci(k[2:].strip())
        if pci is not None:
            return f"c:{pci}"
    return k


def _norm_watch_key(key):
    return _norm_contact_key(key)


_WIFI_KEY_NORM_SQL_PREDICATE = (
    "(SUBSTR(TRIM(key), 1, 2) = 'w:' AND ('w:' || LOWER(TRIM(SUBSTR(TRIM(key), 3)))) = ?)"
)


def do_action(p, auth_token=None):
    if not verify_auth_token(auth_token):
        return {"ok": False, "err": "unauthorized"}
    if p.get("action") == "watch_add" and p.get("key"):
        raw_key = str(p["key"])
        wkey = _norm_watch_key(raw_key)
        if not wkey:
            return {"ok": False}
        lte_pci = _lte_pci_from_canonical_key(wkey)
        with contextlib.closing(wr_db()) as c:
            if lte_pci is not None:
                c.execute(
                    "DELETE FROM watch WHERE key=? OR TRIM(key)=? "
                    "OR (TRIM(key) GLOB ? AND TRIM(key) NOT GLOB ?)",
                    (raw_key, wkey, f"L:{lte_pci}:*", f"L:{lte_pci}:*:*"),
                )
            elif wkey.startswith("w:"):
                c.execute(
                    f"DELETE FROM watch WHERE key=? OR key=? OR {_WIFI_KEY_NORM_SQL_PREDICATE}",
                    (wkey, raw_key, wkey),
                )
            c.execute("INSERT OR REPLACE INTO watch VALUES(?,?)", (wkey, time.time()))
            c.commit()
        invalidate_field_cache()
        invalidate_graph_snapshot_cache()
        evt("CTRL", "watch " + wkey); return {"ok": True}
    if p.get("action") == "watch_del" and p.get("key"):
        raw_key = str(p["key"])
        wkey = _norm_watch_key(raw_key)
        lte_pci = _lte_pci_from_canonical_key(wkey)
        with contextlib.closing(wr_db()) as c:
            if wkey.startswith("w:"):
                c.execute(
                    f"DELETE FROM watch WHERE key=? OR key=? OR {_WIFI_KEY_NORM_SQL_PREDICATE}",
                    (wkey, raw_key, wkey),
                )
            elif lte_pci is not None:
                c.execute(
                    "DELETE FROM watch WHERE key=? OR key=? OR TRIM(key)=? "
                    "OR (TRIM(key) GLOB ? AND TRIM(key) NOT GLOB ?)",
                    (wkey, raw_key, wkey, f"L:{lte_pci}:*", f"L:{lte_pci}:*:*"),
                )
            else:
                c.execute("DELETE FROM watch WHERE key=? OR key=?", (wkey, raw_key))
            c.commit()
        invalidate_field_cache()
        invalidate_graph_snapshot_cache()
        evt("CTRL", "unwatch " + wkey); return {"ok": True}
    if p.get("action") == "note_set" and p.get("key") is not None:
        raw_key = str(p["key"])
        nkey = _norm_contact_key(raw_key)
        lte_pci = _lte_pci_from_canonical_key(nkey)
        with contextlib.closing(wr_db()) as c:
            if lte_pci is not None:
                c.execute(
                    "DELETE FROM notes WHERE key=? OR TRIM(key)=? "
                    "OR (TRIM(key) GLOB ? AND TRIM(key) NOT GLOB ?)",
                    (raw_key, nkey, f"L:{lte_pci}:*", f"L:{lte_pci}:*:*"),
                )
            elif nkey.startswith("w:"):
                c.execute(
                    f"DELETE FROM notes WHERE key=? OR key=? OR {_WIFI_KEY_NORM_SQL_PREDICATE}",
                    (nkey, raw_key, nkey),
                )
            if p.get("txt"):
                c.execute("INSERT OR REPLACE INTO notes VALUES(?,?)", (nkey, str(p["txt"])[:200]))
            else:
                c.execute("DELETE FROM notes WHERE key=? OR key=?", (nkey, raw_key))
            c.commit()
        invalidate_graph_snapshot_cache(("contact", "insights"))
        return {"ok": True}
    a = p.get("action")
    if a == "governor":
        g = p.get("value")
        if g not in ("powersave", "interactive", "performance"):
            if g is None or g == "":
                return {
                    "ok": False,
                    "err": "missing governor value (expected powersave, interactive, or performance)",
                }
            return {
                "ok": False,
                "err": "invalid governor value (expected powersave, interactive, or performance)",
            }
        written = []
        try:
            paths = sorted(glob.glob("/sys/devices/system/cpu/cpu*/cpufreq/scaling_governor"))
            if not paths:
                return {"ok": False, "err": "no cpufreq scaling_governor nodes found"}
            for c in paths:
                prev = None
                try:
                    with open(c, "r") as rf:
                        prev = rf.read().strip()
                except OSError:
                    prev = None
                with open(c, "w") as f:
                    f.write(g)
                if prev:
                    written.append((c, prev))
            evt("CTRL", f"governor -> {g}")
            _sync_telemetry_snapshot_fields(gov=g)
            return {"ok": True, "gov": g, "updated": len(paths)}
        except OSError as e:
            rolled_back = 0
            for prev_path, prev_gov in reversed(written):
                try:
                    with open(prev_path, "w") as rf:
                        rf.write(prev_gov)
                    rolled_back += 1
                except OSError:
                    pass
            return {"ok": False, "err": str(e), "rolled_back": rolled_back}
        except Exception as e:
            return {"ok": False, "err": str(e)}
    if a == "brightness":
        if "value" not in p or p.get("value") is None:
            return {"ok": False, "err": "missing brightness value"}
        try:
            raw_val = p.get("value")
            if isinstance(raw_val, bool):
                raise ValueError("invalid brightness value")
            v = int(raw_val)
            mx = int(rd(BACKLIGHT_MAX_BRIGHTNESS_PATH, 255))
            v = max(10, min(mx, v))
            with open(BACKLIGHT_BRIGHTNESS_PATH, "w") as f:
                f.write(str(v))
            evt("CTRL", f"brightness -> {v}/{mx}")
            _sync_telemetry_snapshot_fields(brightness=v, max_brightness=mx)
            return {"ok": True, "v": v}
        except (OSError, ValueError, TypeError) as e:
            return {"ok": False, "err": str(e)}
        except Exception as e:
            return {"ok": False, "err": str(e)}
    if a == "guard_toggle":
        return _handle_guard_toggle(p.get("value"))
    if a == "restart_chroot":
        try:
            req_path = os.path.join(DECK_DIR, "restart_chroot.req")
            payload = f"{time.time():.3f}\n".encode("utf-8")
            _write_op_file_atomic(req_path, payload, mode=0o600)
            evt("CTRL", "chroot+sshd restart queued")
            return {"ok": True, "queued": True, "scope": "chroot+sshd"}
        except Exception as e:
            return {"ok": False, "err": str(e)}
    if a == "reload_kiosk":
        try:
            env = _android_cmd_env()
            try:
                subprocess.run(
                    ["/system/bin/am", "force-stop", "com.local.deckkiosk"],
                    env=env,
                    timeout=5,
                )
            except Exception:
                pass
            subprocess.Popen(
                ["sh", "-c", "sleep 2; /system/bin/am start -n com.local.deckkiosk/.MainActivity"],
                env=env,
                start_new_session=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            evt("CTRL", "kiosk reloaded"); return {"ok": True}
        except Exception as e:
            return {"ok": False, "err": str(e)}
    if a == "baseline":
        try:
            import sys
            for _p in (os.path.dirname(os.path.abspath(__file__)), "/root/deck"):
                if _p and _p not in sys.path:
                    sys.path.insert(0, _p)
            from state_io import atomic_write_text
            atomic_write_text(f"{SENT}/wd_reset", str(time.time()))
            evt("WATCHDOG", "baseline reset requested"); return {"ok": True}
        except Exception as e:
            return {"ok": False, "err": str(e)}
    if a == "decode":
        if not _DECODE_LOCK.acquire(blocking=False):
            evt("LTE", "dlf decode skipped: already in progress")
            return {"ok": False, "busy": True, "err": "decode already in progress"}
        try:
            out = subprocess.run(
                ["/usr/bin/python3", "-u", "/root/deck/lte_decode.py", "--once"],
                capture_output=True, text=True, timeout=300)
            stdout_txt = out.stdout or ""
            stderr_txt = out.stderr or ""
            if out.returncode == 2:
                evt("LTE", "dlf decode skipped: already in progress")
                return {"ok": False, "busy": True, "err": "decode already in progress"}
            evt("LTE", "dlf decode: " + (stdout_txt or stderr_txt).strip()[:200])
            if out.returncode == 0:
                return {"ok": True, "out": stdout_txt[:500], "err": stderr_txt[:300]}
            err_msg = stderr_txt.strip()[:300] or f"decode failed (exit {out.returncode})"
            return {"ok": False, "returncode": out.returncode, "out": stdout_txt[:500], "err": err_msg}
        except Exception as e:
            return {"ok": False, "err": str(e)}
        finally:
            _DECODE_LOCK.release()
    if a == "export":
        stage_dir = None
        errors = {}
        try:
            import hashlib, csv as _csv
            os.makedirs(EXPORT_DIR, exist_ok=True)
            _cleanup_stale_export_staging(EXPORT_DIR)
            base_name = time.strftime("%Y%m%d_%H%M%S")
            stage_dir = tempfile.mkdtemp(prefix=_EXPORT_STAGING_PREFIX, dir=EXPORT_DIR)
            try:
                os.chmod(stage_dir, 0o755)
            except OSError:
                pass
            man = {}
            with contextlib.closing(s2_db()) as c:
                for t in ("cells", "phy", "mib", "paging", "events", "wifi", "gnss"):
                    fp = os.path.join(stage_dir, t + ".csv")
                    try:
                        cols = [r[1] for r in c.execute("PRAGMA table_info(%s)" % t)]
                        cur = c.execute("select * from %s" % t)
                        row_count = 0
                        with open(fp, "w", newline="") as fh:
                            w = _csv.writer(fh)
                            w.writerow(cols)
                            while True:
                                batch = cur.fetchmany(EXPORT_BATCH_ROWS)
                                if not batch:
                                    break
                                w.writerows(
                                    [_sanitize_csv_cell(cell) for cell in row]
                                    for row in batch
                                )
                                row_count += len(batch)
                        hasher = hashlib.sha256()
                        with open(fp, "rb") as fh:
                            while True:
                                chunk = fh.read(EXPORT_HASH_CHUNK_BYTES)
                                if not chunk:
                                    break
                                hasher.update(chunk)
                        digest = hasher.hexdigest()[:32]
                        man[t] = [row_count, digest]
                    except Exception as te:
                        errors[t] = str(te)
                        try:
                            if os.path.exists(fp):
                                os.unlink(fp)
                        except OSError:
                            pass
            if not man:
                if errors:
                    err_summary = ", ".join("%s=%s" % (k, v) for k, v in errors.items())
                    evt("EXPORT", ("export %s errors: %s" % (base_name, err_summary))[:200])
                return {
                    "ok": False,
                    "tables": 0,
                    "errors": errors,
                    "complete": False,
                    "partial": False,
                    "err": "no tables exported",
                }
            man_path = os.path.join(stage_dir, "manifest.json")
            tmp_path = os.path.join(stage_dir, ".manifest.json.tmp.%d.%d" % (os.getpid(), threading.get_ident()))
            try:
                with open(tmp_path, "w") as mf:
                    json.dump(man, mf)
                os.replace(tmp_path, man_path)
            except Exception:
                try:
                    if os.path.exists(tmp_path):
                        os.unlink(tmp_path)
                except OSError:
                    pass
                raise
            d = None
            for seq in range(1, 1000):
                name = base_name if seq == 1 else "%s_%d" % (base_name, seq)
                cand = os.path.join(EXPORT_DIR, name)
                if os.path.lexists(cand):
                    continue
                try:
                    os.rename(stage_dir, cand)
                    d = cand
                    stage_dir = None
                    break
                except OSError as re_err:
                    if re_err.errno in (errno.EEXIST, errno.ENOTEMPTY, errno.EISDIR, errno.ENOTDIR):
                        continue
                    raise
            if d is None:
                evt("EXPORT", "export failed: could not allocate unique export directory")
                return {"ok": False, "errors": errors, "err": "could not allocate unique export directory"}
            if errors:
                err_summary = ", ".join("%s=%s" % (k, v) for k, v in errors.items())
                evt("EXPORT", ("export %s errors: %s" % (os.path.basename(d), err_summary))[:200])
            pruned = 0
            try:
                prune_res = _prune_exports(EXPORT_DIR, keep_dir=d)
                pruned = prune_res["pruned"]
                if pruned:
                    evt("EXPORT", ("pruned %d old export bundle%s (%d bytes)" % (
                        pruned, "" if pruned == 1 else "s", prune_res["freed_bytes"]
                    ))[:200])
                if prune_res["errors"]:
                    prune_err = ", ".join("%s=%s" % (k, v) for k, v in prune_res["errors"])
                    evt("EXPORT", ("export prune errors: %s" % prune_err)[:200])
            except OSError as pe:
                evt("EXPORT", ("export prune error: %s" % pe)[:200])
            return {
                "ok": True,
                "dir": d,
                "tables": len(man),
                "errors": errors,
                "complete": len(errors) == 0,
                "partial": bool(errors),
                "pruned": pruned,
            }
        except Exception as e:
            evt("EXPORT", ("export failed: %s" % e)[:200])
            return {"ok": False, "errors": errors, "err": str(e)}
        finally:
            if stage_dir is not None:
                shutil.rmtree(stage_dir, ignore_errors=True)
    if a == "persist_decode":
        return {
            "ok": False,
            "err": "persist_decode is removed: deck_supervisor.py already supervises lte_decode.py",
        }
    if a == "selfpull":
        files = ("lte_decode.py", "deck_server.py", "usb_pull.py",
                 "rf_collector.py", "rf_watchdog.py", "lte_watch.py",
                 "index.html")
        out = []
        succeeded = 0
        failed = 0
        for name in files:
            try:
                with urllib.request.urlopen(
                    "http://127.0.0.1:8099/" + name, timeout=20
                ) as resp:
                    d = resp.read()
                with open(os.path.join(DECK_DIR, name), "wb") as fh:
                    fh.write(d)
                out.append([name, len(d)])
                succeeded += 1
            except Exception as e:
                out.append([name, str(e)[:80]])
                failed += 1
        total = len(files)
        evt("CTRL", f"selfpull: {succeeded}/{total} ok, {failed} failed " + str(out)[:140])
        if failed > 0:
            msg = f"{failed}/{total} files failed ({succeeded} pulled)"
            return {
                "ok": False,
                "failed": failed,
                "succeeded": succeeded,
                "total": total,
                "msg": msg,
                "err": msg,
                "pulled": out,
            }
        msg = f"pulled {succeeded}/{total} files"
        return {
            "ok": True,
            "failed": 0,
            "succeeded": succeeded,
            "total": total,
            "msg": msg,
            "pulled": out,
        }
    if a == "readf":
        # diagnostics: return first 900 chars of a whitelisted state file
        return _read_allowed_state_file(p.get("file"))
    if a == "webhook":
        raw_webhook = WEBHOOK_URL.strip() if isinstance(WEBHOOK_URL, str) else ""
        if raw_webhook:
            webhook_url = _validate_http_url(raw_webhook)
            if not webhook_url:
                return {"ok": False, "err": "invalid webhook URL (must be http or https)"}
            req = urllib.request.Request(
                webhook_url,
                data=json.dumps({"tablet": "TB-X704V", "ts": time.time()}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with _HA_PROXY_OPENER.open(req, timeout=5) as resp:
                    status = getattr(resp, "status", None)
                    if status is None and hasattr(resp, "getcode"):
                        status = resp.getcode()
                    if status is None:
                        status = 200
                    if 300 <= status < 400:
                        return {"ok": False, "err": "webhook redirect blocked"}
                    _read_bounded(resp, WEBHOOK_MAX_RESPONSE_BYTES)
                evt("CTRL", "webhook fired")
                return {"ok": True}
            except urllib.error.HTTPError as e:
                try:
                    if 300 <= e.code < 400:
                        return {"ok": False, "err": "webhook redirect blocked"}
                    return {"ok": False, "err": f"webhook HTTP {e.code}"}
                finally:
                    try:
                        e.close()
                    except Exception:
                        pass
            except _UpstreamResponseTooLarge:
                return {"ok": False, "err": "webhook response too large"}
            except urllib.error.URLError:
                return {"ok": False, "err": "webhook network error"}
            except Exception:
                return {"ok": False, "err": "webhook request failed"}

        ha_base = _validate_http_url(HA_URL)
        if not ha_base:
            return {"ok": False, "err": "invalid Home Assistant URL (must be http or https)"}
        tok = _read_ha_token()
        if not tok:
            return {"ok": False, "err": "Home Assistant token unavailable"}
        ha_api_url = ha_base.rstrip("/") + "/api/"
        req = urllib.request.Request(
            ha_api_url,
            headers={"Authorization": f"Bearer {tok}"},
            method="GET",
        )
        try:
            with _HA_PROXY_OPENER.open(req, timeout=5) as resp:
                status = getattr(resp, "status", None)
                if status is None and hasattr(resp, "getcode"):
                    status = resp.getcode()
                if status is None:
                    status = 200
                if 300 <= status < 400:
                    return {"ok": False, "err": "HA API redirect blocked"}
                _read_bounded(resp, WEBHOOK_MAX_RESPONSE_BYTES)
                if status != 200:
                    return {"ok": False, "err": f"HA API HTTP {status}"}
            evt("CTRL", "HA API link verified")
            return {"ok": True, "msg": "HA API ok", "target": "ha_api"}
        except urllib.error.HTTPError as e:
            try:
                if 300 <= e.code < 400:
                    return {"ok": False, "err": "HA API redirect blocked"}
                return {"ok": False, "err": f"HA API HTTP {e.code}"}
            finally:
                try:
                    e.close()
                except Exception:
                    pass
        except _UpstreamResponseTooLarge:
            return {"ok": False, "err": "HA API response too large"}
        except urllib.error.URLError:
            return {"ok": False, "err": "HA API network error"}
        except Exception:
            return {"ok": False, "err": "HA API request failed"}
    return {"ok": False}


RFDB = "/root/deck/rf.db"
RING_DIR = "/root/deck/lte/ring"
USB_RING = "/root/deck/lte/usb_ring"
EXPORT_DIR = "/data/adb/edge-core/export"
_DEFAULT_EXPORT_MAX_BUNDLES = 20
_DEFAULT_EXPORT_MAX_BYTES = 200 * 1024 * 1024
EXPORT_BATCH_ROWS = 1000
EXPORT_HASH_CHUNK_BYTES = 65536
_EXPORT_BUNDLE_RE = re.compile(r"^(\d{8})_(\d{6})(?:_(\d+))?$")
_EXPORT_STAGING_PREFIX = ".export_staging_"
_EXPORT_STAGING_MAX_AGE_SEC = 3600


def _cleanup_stale_export_staging(base_dir, max_age_sec=_EXPORT_STAGING_MAX_AGE_SEC, now=None):
    cutoff = (time.time() if now is None else now) - max_age_sec
    removed = 0
    try:
        with os.scandir(base_dir) as it:
            for entry in it:
                if not entry.name.startswith(_EXPORT_STAGING_PREFIX):
                    continue
                try:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    if st.st_mtime <= cutoff:
                        shutil.rmtree(entry.path)
                        removed += 1
                except OSError:
                    continue
    except OSError:
        return removed
    return removed


def _coerce_positive_int(val, default):
    if val is None or isinstance(val, bool):
        return default
    try:
        parsed = int(str(val).strip()) if isinstance(val, str) else int(val)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def _parse_positive_int_env(name, default):
    return _coerce_positive_int(os.environ.get(name), default)


EXPORT_MAX_BUNDLES = _parse_positive_int_env("DECK_EXPORT_MAX_BUNDLES", _DEFAULT_EXPORT_MAX_BUNDLES)
EXPORT_MAX_BYTES = _parse_positive_int_env("DECK_EXPORT_MAX_BYTES", _DEFAULT_EXPORT_MAX_BYTES)


def _dir_size_bytes(path):
    total = 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        total += _dir_size_bytes(entry.path)
                    elif entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                except OSError:
                    continue
    except OSError:
        return total
    return total


def _prune_exports(base_dir, keep_dir=None, max_bundles=None, max_bytes=None):
    cap_bundles = _coerce_positive_int(
        EXPORT_MAX_BUNDLES if max_bundles is None else max_bundles,
        _DEFAULT_EXPORT_MAX_BUNDLES,
    )
    cap_bytes = _coerce_positive_int(
        EXPORT_MAX_BYTES if max_bytes is None else max_bytes,
        _DEFAULT_EXPORT_MAX_BYTES,
    )

    keep_abs = None
    keep_name = None
    if keep_dir:
        if os.path.sep in keep_dir or (os.path.altsep and os.path.altsep in keep_dir):
            keep_abs = os.path.normpath(os.path.abspath(keep_dir))
        else:
            keep_name = keep_dir

    bundles = []
    errors = []
    try:
        with os.scandir(base_dir) as it:
            for entry in it:
                m = _EXPORT_BUNDLE_RE.match(entry.name)
                if not m:
                    continue
                try:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError as exc:
                    errors.append((entry.name, str(exc)))
                    continue
                seq = int(m.group(3)) if m.group(3) is not None else 1
                sort_key = (m.group(1), m.group(2), seq)
                entry_path = entry.path
                is_keep = (
                    (keep_abs is not None and os.path.normpath(os.path.abspath(entry_path)) == keep_abs)
                    or (keep_name is not None and entry.name == keep_name)
                )
                bundles.append({
                    "name": entry.name,
                    "path": entry_path,
                    "sort_key": sort_key,
                    "size": _dir_size_bytes(entry_path),
                    "is_keep": is_keep,
                })
    except FileNotFoundError:
        return {"pruned": 0, "freed_bytes": 0, "errors": []}
    except OSError as exc:
        return {"pruned": 0, "freed_bytes": 0, "errors": [(base_dir, str(exc))]}

    bundles.sort(key=lambda b: b["sort_key"])
    total_count = len(bundles)
    total_bytes = sum(b["size"] for b in bundles)
    pruned = 0
    freed_bytes = 0

    for bundle in bundles:
        if total_count <= cap_bundles and total_bytes <= cap_bytes:
            break
        if bundle["is_keep"]:
            continue
        try:
            shutil.rmtree(bundle["path"])
            pruned += 1
            freed_bytes += bundle["size"]
            total_count -= 1
            total_bytes -= bundle["size"]
        except OSError as exc:
            errors.append((bundle["name"], str(exc)))

    return {"pruned": pruned, "freed_bytes": freed_bytes, "errors": errors}

def s2_db():
    return sqlite3.connect("file:%s?mode=ro" % RFDB, uri=True)

def wr_db():
    return sqlite3.connect(RFDB, timeout=15)


_HISTS_FULL_NODE_SQL = """
WITH top_keys AS (
    SELECT key
    FROM rssi_hist
    WHERE node_id = ? AND ts >= ?
    GROUP BY +key
    ORDER BY MAX(ts) DESC
    LIMIT ?
)
SELECT r.key, r.ts, r.v
FROM top_keys tk
JOIN rssi_hist r ON r.key = tk.key AND r.node_id = ? AND r.ts >= ?
ORDER BY r.key, r.ts
"""

_HISTS_BUCKETED_NODE_SQL = """
WITH top_keys AS (
    SELECT key
    FROM rssi_hist_keys
    WHERE node_id = ? AND last_ts >= ?
    ORDER BY last_ts DESC
    LIMIT ?
)
SELECT key, ? + (bkt * ?) AS ts, v FROM (
    SELECT
        r.key AS key,
        MIN(?, CAST(r.ts - ? AS INTEGER) / ?) AS bkt,
        ROUND(AVG(r.v), 1) AS v
    FROM top_keys tk
    CROSS JOIN rssi_hist r ON r.key = tk.key AND r.ts >= ? AND +r.node_id = ?
    GROUP BY r.key, bkt
    ORDER BY r.key, bkt
)
"""

_HISTS_BUCKETED_NODE_LEGACY_SQL = """
WITH top_keys AS (
    SELECT key
    FROM rssi_hist
    WHERE node_id = ? AND ts >= ?
    GROUP BY +key
    ORDER BY MAX(ts) DESC
    LIMIT ?
)
SELECT key, ? + (bkt * ?) AS ts, v FROM (
    SELECT
        r.key AS key,
        MIN(?, CAST(r.ts - ? AS INTEGER) / ?) AS bkt,
        ROUND(AVG(r.v), 1) AS v
    FROM top_keys tk
    CROSS JOIN rssi_hist r ON r.key = tk.key AND r.ts >= ? AND +r.node_id = ?
    GROUP BY r.key, bkt
    ORDER BY r.key, bkt
)
"""


HISTS_KEY_LIMIT = 60
HISTS_FULL_RES_MINS = 40
HISTS_MAX_BUCKETS = 288
HISTS_MAX_BUCKET_S = 300
HISTS_ROLLUP_BUCKET_S = 300

_HISTS_ROLLUP_READY_EXPR = """(
    (SELECT MIN(bucket) FROM rssi_hist_5m WHERE bucket >= ?) IS NOT NULL
    AND (
        (SELECT MIN(ts) FROM rssi_hist WHERE ts >= ?) IS NULL
        OR (SELECT MIN(bucket) FROM rssi_hist_5m WHERE bucket >= ?)
           <= CAST((SELECT MIN(ts) FROM rssi_hist WHERE ts >= ?) / 300 AS INTEGER) * 300
    )
    AND (
        (SELECT MAX(ts) FROM rssi_hist WHERE ts >= ?) IS NULL
        OR (SELECT MAX(bucket) FROM rssi_hist_5m WHERE bucket >= ?)
           >= CAST((SELECT MAX(ts) FROM rssi_hist WHERE ts >= ?) / 300 AS INTEGER) * 300
    )
)"""

_HISTS_ROLLUP_OR_BUCKETED_SQL = f"""
WITH rollup_keys AS (
    SELECT key
    FROM rssi_hist_5m
    WHERE {_HISTS_ROLLUP_READY_EXPR} AND bucket >= ? AND bucket <= ?
    GROUP BY +key
    ORDER BY MAX(bucket) DESC
    LIMIT ?
),
fallback_keys AS (
    SELECT key
    FROM rssi_hist_keys
    WHERE NOT {_HISTS_ROLLUP_READY_EXPR} AND last_ts >= ?
    GROUP BY key
    ORDER BY MAX(last_ts) DESC
    LIMIT ?
)
SELECT m.key, m.bucket AS ts, ROUND(m.v_sum / m.v_cnt, 1) AS v
FROM rollup_keys rk
JOIN rssi_hist_5m m ON m.key = rk.key AND m.bucket >= ? AND m.bucket <= ? AND m.v_cnt > 0
UNION ALL
SELECT key, ? + (bkt * ?) AS ts, v FROM (
    SELECT
        r.key AS key,
        MIN(?, CAST(r.ts - ? AS INTEGER) / ?) AS bkt,
        ROUND(AVG(r.v), 1) AS v
    FROM fallback_keys fk
    CROSS JOIN rssi_hist r ON r.key = fk.key AND r.ts >= ?
    GROUP BY r.key, bkt
)
ORDER BY 1, 2
"""

_HISTS_FULL_SQL = """
WITH top_keys AS (
    SELECT key
    FROM rssi_hist
    WHERE ts >= ?
    GROUP BY +key
    ORDER BY MAX(ts) DESC
    LIMIT ?
)
SELECT r.key, r.ts, r.v
FROM top_keys tk
JOIN rssi_hist r ON r.key = tk.key AND r.ts >= ?
ORDER BY r.key, r.ts
"""

_HISTS_BUCKETED_SQL = """
WITH top_keys AS (
    SELECT key
    FROM rssi_hist_keys
    WHERE last_ts >= ?
    GROUP BY key
    ORDER BY MAX(last_ts) DESC
    LIMIT ?
)
SELECT key, ? + (bkt * ?) AS ts, v FROM (
    SELECT
        r.key AS key,
        MIN(?, CAST(r.ts - ? AS INTEGER) / ?) AS bkt,
        ROUND(AVG(r.v), 1) AS v
    FROM top_keys tk
    CROSS JOIN rssi_hist r ON r.key = tk.key AND r.ts >= ?
    GROUP BY r.key, bkt
    ORDER BY r.key, bkt
)
"""

_HISTS_BUCKETED_LEGACY_SQL = """
WITH top_keys AS (
    SELECT key
    FROM rssi_hist
    WHERE ts >= ?
    GROUP BY +key
    ORDER BY MAX(ts) DESC
    LIMIT ?
)
SELECT key, ? + (bkt * ?) AS ts, v FROM (
    SELECT
        r.key AS key,
        MIN(?, CAST(r.ts - ? AS INTEGER) / ?) AS bkt,
        ROUND(AVG(r.v), 1) AS v
    FROM top_keys tk
    CROSS JOIN rssi_hist r ON r.key = tk.key AND r.ts >= ?
    GROUP BY r.key, bkt
    ORDER BY r.key, bkt
)
"""


def _hists_bucket_params(mins):
    """Return (bucket_s, max_buckets) for a clamped history window in minutes."""
    if mins <= HISTS_FULL_RES_MINS:
        return 0, 0
    window_s = mins * 60
    bucket_s = min(HISTS_MAX_BUCKET_S, max(60, int(math.ceil(window_s / float(HISTS_MAX_BUCKETS)))))
    max_buckets = min(HISTS_MAX_BUCKETS, max(1, int(math.ceil(window_s / float(bucket_s)))))
    return bucket_s, max_buckets


def _hists_rollup_bounds(mins, t0):
    """Return (min_bkt, now_bkt) covering at most HISTS_MAX_BUCKETS 5-minute rollup buckets."""
    now_ts = float(t0) + mins * 60.0
    now_bkt = int(math.floor(now_ts / float(HISTS_ROLLUP_BUCKET_S))) * HISTS_ROLLUP_BUCKET_S
    max_rollup_buckets = min(
        HISTS_MAX_BUCKETS,
        max(1, int(math.ceil((mins * 60.0) / float(HISTS_ROLLUP_BUCKET_S)))),
    )
    min_bkt = now_bkt - (max_rollup_buckets - 1) * HISTS_ROLLUP_BUCKET_S
    return min_bkt, now_bkt


def _hists_query_spec(mins, t0, node_id=None, *, legacy=False, use_rollup=True):
    """Return (sql, params) for a single indexed /api/hists query."""
    bucket_s, max_buckets = _hists_bucket_params(mins)
    if node_id is not None:
        if bucket_s <= 0:
            return _HISTS_FULL_NODE_SQL, (node_id, t0, HISTS_KEY_LIMIT, node_id, t0)
        sql = _HISTS_BUCKETED_NODE_LEGACY_SQL if legacy else _HISTS_BUCKETED_NODE_SQL
        return sql, (node_id, t0, HISTS_KEY_LIMIT, t0, bucket_s, max_buckets - 1, t0, bucket_s, t0, node_id)
    if bucket_s <= 0:
        return _HISTS_FULL_SQL, (t0, HISTS_KEY_LIMIT, t0)
    if not legacy and use_rollup:
        min_bkt, now_bkt = _hists_rollup_bounds(mins, t0)
        ready_params = (min_bkt,) * 7
        params = (
            ready_params
            + (min_bkt, now_bkt, HISTS_KEY_LIMIT)
            + ready_params
            + (t0, HISTS_KEY_LIMIT, min_bkt, now_bkt, t0, bucket_s, max_buckets - 1, t0, bucket_s, t0)
        )
        return _HISTS_ROLLUP_OR_BUCKETED_SQL, params
    sql = _HISTS_BUCKETED_LEGACY_SQL if legacy else _HISTS_BUCKETED_SQL
    return sql, (t0, HISTS_KEY_LIMIT, t0, bucket_s, max_buckets - 1, t0, bucket_s, t0)


def query_hists(conn, mins=40, now=None, node_id=None):
    """Fetch up to 60 active keys' ordered [ts, v] history in a single SQLite query."""
    mins = max(HISTS_FULL_RES_MINS, min(1440, int(mins)))
    t0 = (time.time() if now is None else float(now)) - mins * 60
    effective_node = node_id
    if node_id is not None and not table_has_column(conn, "rssi_hist", "node_id"):
        if node_id != get_local_node_id():
            return {}
        effective_node = None
    sql, params = _hists_query_spec(mins, t0, node_id=effective_node)
    try:
        cur = conn.execute(sql, params)
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "no such table" in msg and "rssi_hist_5m" in msg:
            sql, params = _hists_query_spec(mins, t0, node_id=effective_node, use_rollup=False)
            try:
                cur = conn.execute(sql, params)
            except sqlite3.OperationalError as exc2:
                msg2 = str(exc2).lower()
                if "no such table" in msg2 and "rssi_hist_keys" in msg2:
                    sql, params = _hists_query_spec(mins, t0, node_id=effective_node, legacy=True)
                    cur = conn.execute(sql, params)
                else:
                    raise
        elif "no such table" in msg and "rssi_hist_keys" in msg:
            sql, params = _hists_query_spec(mins, t0, node_id=effective_node, legacy=True)
            cur = conn.execute(sql, params)
        else:
            raise
    out = {}
    for k, ts, v in cur:
        pts = out.get(k)
        if pts is None:
            out[k] = [[round(ts), v]]
        else:
            pts.append([round(ts), v])
    return out


HIST_ROWS_CACHE_TTL = 300.0
_HIST_ROWS_CACHE_LOCK = threading.Lock()
_HIST_ROWS_CACHE = {}


def _local_day_windows_7d(now=None):
    """Return local calendar-day (lo, hi, strict_lo) bounds for the last 7 local calendar days (today-6d through today)."""
    now_ts = time.time() if now is None else float(now)
    now_lt = time.localtime(now_ts)
    today = datetime.date(now_lt.tm_year, now_lt.tm_mon, now_lt.tm_mday)
    start_day = today - datetime.timedelta(days=6)
    midnights = [
        time.mktime((day.year, day.month, day.day, 0, 0, 0, 0, 0, -1))
        for day in (start_day + datetime.timedelta(days=offset) for offset in range(8))
    ]
    return [(midnights[i], midnights[i + 1], False) for i in range(7)]


def _synthesize_lte_cells_history(conn, pci, now=None, limit=720):
    """Synthesize chronological [round(ts), dBm] history from cells within 7 days."""
    if now is None:
        now = time.time()
    min_ts = now - _LTE_HIST_CELLS_WINDOW_S
    hist = []
    matched_ts = []
    try:
        cur = conn.execute(
            "SELECT ts, data FROM cells "
            "WHERE ts >= ? AND data LIKE ? "
            "ORDER BY ts DESC LIMIT ?",
            (min_ts, f"%{pci}%", _LTE_HIST_CELLS_SCAN_LIMIT),
        )
        try:
            for ts, data in cur:
                if not _valid_finite_ts(ts):
                    continue
                row_matched = False
                best_sig = None
                for cell in _parse_cells_payload(data):
                    if _parse_lte_pci(cell.get("pci")) != pci:
                        continue
                    row_matched = True
                    sig = _parse_lte_dbm(cell.get("rsrp"))
                    if sig is None:
                        sig = _parse_lte_dbm(cell.get("rssi"))
                    if sig is not None and (best_sig is None or sig > best_sig):
                        best_sig = sig
                if row_matched:
                    matched_ts.append(ts)
                    if best_sig is not None:
                        hist.append([round(ts), best_sig])
                        if len(hist) >= limit:
                            break
        finally:
            cur.close()
    except sqlite3.OperationalError:
        pass
    hist.reverse()
    return hist, matched_ts


def _count_lte_cells_active_days_7d(conn, pci, now=None, known_ts=None):
    """Count distinct local calendar days with matching cells rows over the last 7 days."""
    windows = _local_day_windows_7d(now=now)
    known = known_ts or ()
    active = 0
    for lo, hi, strict_lo in windows:
        if any((ts > lo if strict_lo else ts >= lo) and ts < hi for ts in known):
            active += 1
            continue
        try:
            if strict_lo:
                sql = (
                    "SELECT data FROM cells "
                    "WHERE ts > ? AND ts < ? AND data LIKE ? "
                    "ORDER BY ts DESC LIMIT ?"
                )
            else:
                sql = (
                    "SELECT data FROM cells "
                    "WHERE ts >= ? AND ts < ? AND data LIKE ? "
                    "ORDER BY ts DESC LIMIT ?"
                )
            cur = conn.execute(sql, (lo, hi, f"%{pci}%", _LTE_HIST_DAY_PROBE_LIMIT))
            try:
                day_hit = False
                for (data,) in cur:
                    for cell in _parse_cells_payload(data):
                        if _parse_lte_pci(cell.get("pci")) == pci:
                            day_hit = True
                            break
                    if day_hit:
                        break
                if day_hit:
                    active += 1
            finally:
                cur.close()
        except sqlite3.OperationalError:
            pass
    return active


def _count_active_days_7d(conn, key, now=None):
    """Count distinct local calendar days with rssi_hist rows over the last 7 days via indexed EXISTS probes."""
    active = 0
    for lo, hi, strict_lo in _local_day_windows_7d(now=now):
        if strict_lo:
            hit = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM rssi_hist WHERE key=? AND ts>? AND ts<?)",
                (key, lo, hi),
            ).fetchone()[0]
        else:
            hit = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM rssi_hist WHERE key=? AND ts>=? AND ts<?)",
                (key, lo, hi),
            ).fetchone()[0]
        if hit:
            active += 1
    return active


def _query_presence_1h(conn, since_ts):
    """Count distinct keys seen since since_ts using rssi_hist_keys, with legacy fallback to rssi_hist."""
    try:
        pres = conn.execute(
            "SELECT COUNT(DISTINCT key) FROM rssi_hist_keys WHERE last_ts > ?",
            (since_ts,),
        ).fetchone()[0]
        if pres > 0:
            return pres
        if conn.execute("SELECT 1 FROM rssi_hist_keys LIMIT 1").fetchone() is not None:
            return 0
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if not ("no such table" in msg and "rssi_hist_keys" in msg):
            raise
    return conn.execute(
        "SELECT COUNT(DISTINCT key) FROM rssi_hist WHERE ts > ?",
        (since_ts,),
    ).fetchone()[0]


def _get_hist_rows(conn, db_path=None, ttl=None):
    """Return cached rssi_hist row count keyed by RFDB path."""
    cache_key = RFDB if db_path is None else db_path
    cache_ttl = HIST_ROWS_CACHE_TTL if ttl is None else float(ttl)
    now = time.monotonic()
    with _HIST_ROWS_CACHE_LOCK:
        entry = _HIST_ROWS_CACHE.get(cache_key)
        if entry is not None and (now - entry[0]) < cache_ttl:
            return entry[1]
    count = conn.execute("SELECT COUNT(*) FROM rssi_hist").fetchone()[0]
    with _HIST_ROWS_CACHE_LOCK:
        if len(_HIST_ROWS_CACHE) >= 32 and cache_key not in _HIST_ROWS_CACHE:
            _HIST_ROWS_CACHE.clear()
        _HIST_ROWS_CACHE[cache_key] = (time.monotonic(), count)
    return count

_WIFI_ROWS_COLS = (
    "bssid",
    "ssid",
    "chan",
    "mhz",
    "rssi",
    "cipher",
    "vendor",
    "first",
    "last",
    "node_id",
    "node_count",
)

_WIFI_ROWS_FLEET_SQL = """
WITH ranked AS (
    SELECT
        bssid, ssid, chan, mhz, rssi, cipher, vendor, node_id,
        LOWER(bssid) AS bssid_lc,
        ROW_NUMBER() OVER (
            PARTITION BY LOWER(bssid)
            ORDER BY COALESCE(last, 0) DESC, bssid DESC
        ) AS rn
    FROM wifi
),
counts AS (
    SELECT
        LOWER(bssid) AS bssid_lc,
        COUNT(DISTINCT node_id) AS node_count,
        COALESCE(MIN(CASE WHEN first > 0 THEN first END), MIN(first)) AS min_first,
        MAX(last) AS max_last
    FROM wifi
    GROUP BY LOWER(bssid)
)
SELECT
    r.bssid, r.ssid, r.chan, r.mhz, r.rssi, r.cipher, r.vendor,
    c.min_first AS first, c.max_last AS last, r.node_id,
    c.node_count
FROM ranked r
JOIN counts c ON c.bssid_lc = r.bssid_lc
WHERE r.rn = 1
ORDER BY c.max_last DESC, r.bssid DESC
LIMIT ?
"""

_WIFI_ROWS_FLEET_NODE_SQL = """
SELECT
    bssid, ssid, chan, mhz, rssi, cipher, vendor,
    COALESCE(min_pos_first, min_first) AS first,
    max_last AS last,
    node_id,
    1 AS node_count
FROM (
    SELECT
        bssid, ssid, chan, mhz, rssi, cipher, vendor, node_id,
        MIN(CASE WHEN first > 0 THEN first END) OVER (PARTITION BY LOWER(bssid)) AS min_pos_first,
        MIN(first) OVER (PARTITION BY LOWER(bssid)) AS min_first,
        MAX(last) OVER (PARTITION BY LOWER(bssid)) AS max_last,
        ROW_NUMBER() OVER (
            PARTITION BY LOWER(bssid)
            ORDER BY COALESCE(last, 0) DESC, bssid DESC
        ) AS rn
    FROM wifi
    WHERE node_id = ?
)
WHERE rn = 1
ORDER BY last DESC, bssid DESC
LIMIT ?
"""

_WIFI_ROWS_LEGACY_SQL = """
SELECT
    bssid, ssid, chan, mhz, rssi, cipher, vendor,
    COALESCE(min_pos_first, min_first) AS first,
    max_last AS last
FROM (
    SELECT
        bssid, ssid, chan, mhz, rssi, cipher, vendor,
        MIN(CASE WHEN first > 0 THEN first END) OVER (PARTITION BY LOWER(bssid)) AS min_pos_first,
        MIN(first) OVER (PARTITION BY LOWER(bssid)) AS min_first,
        MAX(last) OVER (PARTITION BY LOWER(bssid)) AS max_last,
        ROW_NUMBER() OVER (
            PARTITION BY LOWER(bssid)
            ORDER BY COALESCE(last, 0) DESC, bssid DESC
        ) AS rn
    FROM wifi
)
WHERE rn = 1
ORDER BY last DESC, bssid DESC
LIMIT ?
"""


def wifi_rows(n=24, conn=None, node_id=None):
    own = conn is None
    c = conn
    try:
        if own:
            c = s2_db()
        has_node = table_has_column(c, "wifi", "node_id")
        if has_node:
            if node_id is not None:
                cur = c.execute(_WIFI_ROWS_FLEET_NODE_SQL, (node_id, n))
            else:
                cur = c.execute(_WIFI_ROWS_FLEET_SQL, (n,))
            return [dict(zip(_WIFI_ROWS_COLS, r)) for r in cur]
        local_nid = get_local_node_id()
        if node_id is not None and node_id != local_nid:
            return []
        return [
            dict(zip(_WIFI_ROWS_COLS, tuple(r) + (local_nid, 1)))
            for r in c.execute(_WIFI_ROWS_LEGACY_SQL, (n,))
        ]
    except Exception:
        return []
    finally:
        if own and c is not None:
            try:
                c.close()
            except Exception:
                pass

USB_FRESH_WINDOW = 900.0
CAPTURE_EXTS = (".pcap", ".dlf")


def _scan_dir_entries(d):
    entries = []
    try:
        with os.scandir(d) as it:
            for entry in it:
                name = entry.name
                if name.startswith(".") or not name.endswith(CAPTURE_EXTS):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                entries.append((name, st))
    except OSError:
        return []
    return entries


def ring_files(usb_entries=None):
    out = []
    ring_entries = _scan_dir_entries(RING_DIR)
    if usb_entries is None:
        usb_entries = _scan_dir_entries(USB_RING)
    for entries, pre in ((ring_entries, ""), (usb_entries, "usb__")):
        for name, st in entries:
            if name.endswith(CAPTURE_EXTS):
                out.append((st.st_mtime, pre + name, st.st_size))
    out.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [{"name": name, "size": size} for _mtime, name, size in out[:40]]

HIST_PHY_MAX_POINTS = 400
_VALID_PHY_SQL = (
    "ts IS NOT NULL AND rssi IS NOT NULL "
    "AND typeof(ts) IN ('integer','real') AND typeof(rssi) IN ('integer','real') "
    "AND ABS(ts) < 1e308 AND ABS(rssi) < 1e308"
)


def _is_finite_number(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _query_hist_phy(conn, cutoff_ts, node_id=None, local_nid=None, max_points=HIST_PHY_MAX_POINTS):
    """Fetch up to max_points 24h phy [int(ts), rssi] points using SQLite time-bucketed decimation."""
    max_points = max(2, int(max_points))
    if node_id is not None and table_has_column(conn, "phy", "node_id"):
        where_sql = f"node_id=? AND ts>? AND {_VALID_PHY_SQL}"
        base_params = (node_id, cutoff_ts)
    elif node_id is not None:
        if local_nid is None:
            local_nid = get_local_node_id()
        if node_id != local_nid:
            return []
        where_sql = f"ts>? AND {_VALID_PHY_SQL}"
        base_params = (cutoff_ts,)
    else:
        where_sql = f"ts>? AND {_VALID_PHY_SQL}"
        base_params = (cutoff_ts,)

    count_row = conn.execute(
        f"SELECT COUNT(*) FROM phy WHERE {where_sql}",
        base_params,
    ).fetchone()
    n = int(count_row[0]) if count_row else 0
    if n <= 0:
        return []

    if n <= max_points:
        return [
            [int(ts), rssi]
            for ts, rssi in conn.execute(
                f"SELECT ts, rssi FROM phy WHERE {where_sql} ORDER BY ts ASC, rowid ASC",
                base_params,
            )
            if _is_finite_number(ts) and _is_finite_number(rssi)
        ]

    first_row = conn.execute(
        f"SELECT rowid, ts, rssi FROM phy WHERE {where_sql} ORDER BY ts ASC, rowid ASC LIMIT 1",
        base_params,
    ).fetchone()
    last_row = conn.execute(
        f"SELECT rowid, ts, rssi FROM phy WHERE {where_sql} ORDER BY ts DESC, rowid DESC LIMIT 1",
        base_params,
    ).fetchone()
    if first_row is None or last_row is None:
        return []

    first_rowid, t_min, first_rssi = first_row
    last_rowid, t_max, last_rssi = last_row
    if not (
        _is_finite_number(t_min)
        and _is_finite_number(first_rssi)
        and _is_finite_number(t_max)
        and _is_finite_number(last_rssi)
    ):
        return []
    if first_rowid == last_rowid:
        return [[int(t_min), first_rssi]]

    interior_buckets = max_points - 2
    span = float(t_max) - float(t_min)
    if span <= 0.0:
        interior = [
            [int(ts), rssi]
            for ts, rssi in conn.execute(
                f"SELECT ts, rssi FROM phy "
                f"WHERE {where_sql} AND rowid NOT IN (?, ?) AND ts >= ? AND ts <= ? "
                f"ORDER BY ts ASC, rowid ASC LIMIT ?",
                base_params + (first_rowid, last_rowid, t_min, t_max, interior_buckets),
            )
            if _is_finite_number(ts) and _is_finite_number(rssi)
        ]
    else:
        interior = [
            [int(ts), rssi]
            for _bkt, ts, rssi in conn.execute(
                f"SELECT "
                f"MIN(?, MAX(0, CAST(((ts - ?) * ?) / ? AS INTEGER))) AS bkt, "
                f"ts, MIN(rssi) AS rssi "
                f"FROM phy "
                f"WHERE {where_sql} AND rowid NOT IN (?, ?) AND ts >= ? AND ts <= ? "
                f"GROUP BY bkt "
                f"ORDER BY bkt ASC",
                (interior_buckets - 1, float(t_min), float(interior_buckets), span)
                + base_params
                + (first_rowid, last_rowid, t_min, t_max),
            )
            if _is_finite_number(ts) and _is_finite_number(rssi)
        ]

    out = [[int(t_min), first_rssi]]
    out.extend(interior)
    out.append([int(t_max), last_rssi])
    return out


def hist_bundle(node_id=None, raise_db_errors=False):
    import collections, time as _t
    nowS = _t.time()
    out = {"phy": [], "cellcounts": [], "events": []}
    if node_id is not None:
        out["node_id"] = node_id
    try:
        with contextlib.closing(s2_db()) as c:
            local_nid = get_local_node_id()
            out["phy"] = _query_hist_phy(c, nowS - 86400, node_id=node_id, local_nid=local_nid)
            seen_hours = collections.defaultdict(set)
            if node_id is not None and table_has_column(c, "cells", "node_id"):
                cell_cur = c.execute(
                    "select ts,sim,data from cells where node_id=? and ts>?",
                    (node_id, nowS - 86400),
                )
            elif node_id is not None and node_id != local_nid:
                cell_cur = ()
            else:
                cell_cur = c.execute(
                    "select ts,sim,data from cells where ts>?",
                    (nowS - 86400,),
                )
            for (ts, sim, data) in cell_cur:
                lst = _parse_cells_payload(data)
                if not lst:
                    continue
                hb = int(ts // 3600) * 3600
                for r in lst:
                    seen_hours[hb].add((r.get("pci"), r.get("earfcn")))
            out["cellcounts"] = [[h, len(v)] for h, v in sorted(seen_hours.items())]
    except sqlite3.DatabaseError as exc:
        if raise_db_errors:
            is_missing_schema = (
                isinstance(exc, sqlite3.OperationalError)
                and "no such table" in str(exc).lower()
            )
            if os.path.exists(RFDB) and not is_missing_schema:
                raise
    except Exception:
        pass
    return out


_FLEET_MIN_EPOCH = 1577836800.0  # 2020-01-01T00:00:00Z
_FLEET_MAX_FUTURE_S = 300.0
FLEET_INGEST_MAX_PAST_S = 7 * 86400.0
FLEET_INGEST_MAX_ROWS = 2000
FLEET_INGEST_MAX_SAMPLES = 500
FLEET_INGEST_MAX_CELLS_PER_SAMPLE = 64
FLEET_INGEST_MAX_DEDUP_ROWS = 10000
FLEET_INGEST_LOG = os.environ.get("DECK_FLEET_INGEST_LOG", "/data/local/fleet_ingest.jsonl")
FLEET_INGEST_LOG_MAX_BYTES = 10 * 1024 * 1024
FLEET_INGEST_LOG_BACKUPS = 1
FLEET_INGEST_SRC = "fleet_ingest"
_ANDROID_UNAVAILABLE_SENTINELS = frozenset((2147483647, -2147483648))
_SURVEY_SAMPLE_KEYS = frozenset(("ts", "sample_id", "sim", "cells", "gnss"))
_SURVEY_CELL_KEYS = frozenset((
    "pci", "earfcn", "ci", "tac", "mcc", "mnc",
    "rsrp", "rsrq", "rssi", "band", "dl_mhz", "registered",
))
_SURVEY_GNSS_KEYS = frozenset((
    "lat", "lon", "alt_m", "accuracy_m", "speed_mps", "provider", "reported_time",
))
_SURVEY_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")
_PLMN_MCC_RE = re.compile(r"^[0-9]{3}$")
_PLMN_MNC_RE = re.compile(r"^[0-9]{2,3}$")
FLEET_INGEST_DEDUP_DDL = (
    "CREATE TABLE IF NOT EXISTS fleet_ingest_dedup("
    "node_id TEXT NOT NULL,"
    "dedup_key TEXT NOT NULL,"
    "sample_ts REAL NOT NULL,"
    "recv_ts REAL NOT NULL,"
    "PRIMARY KEY(node_id, dedup_key))"
)
FLEET_INGEST_DEDUP_IDX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_fleet_ingest_dedup_node_recv "
    "ON fleet_ingest_dedup(node_id, recv_ts)"
)
FLEET_INGEST_MAX_META_BYTES = MAX_FLEET_META_BYTES
FLEET_MAX_SSID_LEN = 128
FLEET_MAX_EVENT_SRC_LEN = 64
FLEET_MAX_EVENT_KIND_LEN = 64
FLEET_MAX_EVENT_DATA_LEN = 4096
FLEET_MAX_RSSI_KEY_LEN = 128
FLEET_MAX_RING_PATH_LEN = 256
FLEET_MAX_RING_SHA_LEN = 128
FLEET_MAX_CELLS_DATA_LEN = 16384
FLEET_MAX_SIB1_DATA_LEN = 8192
FLEET_MAX_MIB_JSON_LEN = 4096

_FLEET_ENSURE_DDL = {
    "wifi": (
        f"CREATE TABLE IF NOT EXISTS wifi(bssid TEXT,ssid TEXT,chan INTEGER,mhz INTEGER,rssi INTEGER,"
        f"cipher TEXT,vendor TEXT,first REAL,last REAL,node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}',"
        f"PRIMARY KEY(node_id,bssid))"
    ),
    "events": (
        f"CREATE TABLE IF NOT EXISTS events(ts REAL,src TEXT,kind TEXT,data TEXT,"
        f"node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}')"
    ),
    "cells": (
        f"CREATE TABLE IF NOT EXISTS cells(ts REAL,sim TEXT,data TEXT,"
        f"node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}')"
    ),
    "rssi_hist": (
        f"CREATE TABLE IF NOT EXISTS rssi_hist(key TEXT,ts REAL,v REAL,"
        f"node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}')"
    ),
    "gnss": (
        f"CREATE TABLE IF NOT EXISTS gnss(ts REAL,lat REAL,lon REAL,alt REAL,sats INTEGER,cn0 REAL,"
        f"node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}')"
    ),
    "sib1": (
        f"CREATE TABLE IF NOT EXISTS sib1(ts REAL,pci INTEGER,earfcn INTEGER,data TEXT,"
        f"node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}')"
    ),
    "ring_manifest": (
        f"CREATE TABLE IF NOT EXISTS ring_manifest(path TEXT,size INTEGER,sha TEXT,ts REAL,"
        f"node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}',PRIMARY KEY(node_id,path))"
    ),
    "phy": (
        f"CREATE TABLE IF NOT EXISTS phy(ts REAL,rssi INTEGER,"
        f"node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}')"
    ),
    "mib": (
        f"CREATE TABLE IF NOT EXISTS mib(ts REAL,json TEXT,"
        f"node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}')"
    ),
    "paging": (
        f"CREATE TABLE IF NOT EXISTS paging(ts REAL,n INTEGER,recs INTEGER,"
        f"node_id TEXT NOT NULL DEFAULT '{DEFAULT_NODE_ID}')"
    ),
}


def _parse_node_id_query(raw_path):
    """Parse optional ?node_id= query param. Returns (node_id_or_None, is_valid)."""
    q = parse_qs(urlparse(raw_path).query)
    vals = q.get("node_id")
    if not vals:
        return None, True
    raw = vals[0]
    if raw == "":
        return None, True
    nid = validate_node_id(raw)
    if nid is None:
        return None, False
    return nid, True


def _reject_non_finite_json(constant):
    raise ValueError(f"non_finite_json:{constant}")


def _valid_ingest_ts(val, now, max_past_s=None):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    min_epoch = _FLEET_MIN_EPOCH
    if max_past_s is not None:
        min_epoch = max(min_epoch, now - float(max_past_s))
    if not math.isfinite(f) or f < min_epoch or f > now + _FLEET_MAX_FUTURE_S:
        return None
    return f


def _valid_ingest_int(val, min_v=None, max_v=None):
    if isinstance(val, bool) or not isinstance(val, int):
        return None
    if min_v is not None and val < min_v:
        return None
    if max_v is not None and val > max_v:
        return None
    return val


def _valid_ingest_float(val, min_v=None, max_v=None):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    if not math.isfinite(f):
        return None
    if min_v is not None and f < min_v:
        return None
    if max_v is not None and f > max_v:
        return None
    return f


def _serialize_ingest_json_field(val, field_name, max_len=None):
    if isinstance(val, str):
        if not val.strip():
            raise ValueError(f"invalid_{field_name}")
        if max_len is not None and len(val) > max_len:
            raise ValueError(f"{field_name}_too_large")
        try:
            parsed = json.loads(val)
        except (TypeError, ValueError):
            raise ValueError(f"invalid_{field_name}")
        if not isinstance(parsed, (dict, list)):
            raise ValueError(f"invalid_{field_name}")
        out = json.dumps(parsed, separators=(",", ":"))
        if max_len is not None and len(out) > max_len:
            raise ValueError(f"{field_name}_too_large")
        return out
    if isinstance(val, (dict, list)):
        try:
            out = json.dumps(val, separators=(",", ":"))
        except (TypeError, ValueError):
            raise ValueError(f"invalid_{field_name}")
        if max_len is not None and len(out) > max_len:
            raise ValueError(f"{field_name}_too_large")
        return out
    raise ValueError(f"invalid_{field_name}")


def fleet_status(usb_entries=None, state=None, conn=None, now=None):
    """Build per-node fleet status map with heartbeat age, DIAG state, and record counts."""
    now_ts = time.time() if now is None else float(now)
    local_nid = get_local_node_id()
    nodes = {}

    def _ensure_node(nid, role="sensor"):
        ent = nodes.get(nid)
        if ent is None:
            ent = {
                "node_id": nid,
                "role": role,
                "last_seen": None,
                "heartbeat_age_s": None,
                "diag_state": "UNKNOWN",
                "diag_bytes": 0,
                "meta": {},
                "counts": {},
                "total_rows": 0,
            }
            nodes[nid] = ent
        return ent

    # 1. Local node state
    local_state = state
    state_mtime = None
    if local_state is None:
        try:
            st_path = f"{SENT}/deck_state.json"
            state_mtime = os.path.getmtime(st_path)
            with open(st_path) as fh:
                local_state = json.load(fh)
        except Exception:
            local_state = None
    else:
        try:
            state_mtime = os.path.getmtime(f"{SENT}/deck_state.json")
        except Exception:
            state_mtime = None

    local_ent = _ensure_node(local_nid, role="local")
    if isinstance(local_state, dict):
        local_ent["diag_state"] = str(local_state.get("lte") or "UNKNOWN")
        try:
            local_ent["diag_bytes"] = int(local_state.get("lte_diag_bytes") or 0)
        except (TypeError, ValueError):
            local_ent["diag_bytes"] = 0
        if state_mtime is not None:
            local_ent["last_seen"] = state_mtime

    # 2. USB DIAG node (i9-com3) from USB_RING freshness
    if usb_entries is None:
        usb_entries = _scan_dir_entries(USB_RING)
    fresh_bytes = 0
    has_fresh = False
    newest_usb_mtime = None
    for name, st in usb_entries:
        if not name or name.startswith(".") or not name.endswith(CAPTURE_EXTS):
            continue
        if newest_usb_mtime is None or st.st_mtime > newest_usb_mtime:
            newest_usb_mtime = st.st_mtime
        if now_ts - st.st_mtime < USB_FRESH_WINDOW:
            has_fresh = True
            fresh_bytes += st.st_size
    if newest_usb_mtime is not None:
        usb_ent = _ensure_node(USB_DIAG_NODE_ID, role="usb_diag")
        usb_ent["last_seen"] = newest_usb_mtime
        usb_ent["diag_state"] = "DIAG_LIVE_VIA_USB" if has_fresh else "DIAG_STALE"
        usb_ent["diag_bytes"] = fresh_bytes

    # 3. fleet_nodes table + per-table record counts from rf.db
    own = conn is None
    c = conn
    try:
        if own:
            try:
                c = s2_db()
            except Exception:
                c = None
        if c is not None:
            reserved_nids = get_reserved_node_ids()
            if table_exists(c, "fleet_nodes"):
                for nid, role, last_seen, diag_state, diag_bytes, meta_raw in c.execute(
                    "SELECT node_id,role,last_seen,diag_state,diag_bytes,meta "
                    "FROM fleet_nodes ORDER BY last_seen DESC LIMIT ?",
                    (MAX_FLEET_NODES,),
                ):
                    if nid in reserved_nids:
                        continue
                    ent = _ensure_node(nid, role=role or "sensor")
                    if role:
                        ent["role"] = role
                    if last_seen is not None:
                        if ent["last_seen"] is None or float(last_seen) >= float(ent["last_seen"]):
                            ent["last_seen"] = float(last_seen)
                            if diag_state:
                                ent["diag_state"] = diag_state
                            ent["diag_bytes"] = int(diag_bytes or 0)
                    if meta_raw:
                        try:
                            parsed_meta = json.loads(meta_raw)
                            if isinstance(parsed_meta, dict):
                                ent["meta"] = parsed_meta
                        except Exception:
                            pass
            existing_tables = {
                r[0]
                for r in c.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            for tbl in TELEMETRY_TABLES:
                if tbl not in existing_tables:
                    continue
                if table_has_column(c, tbl, "node_id"):
                    for nid, cnt in c.execute(
                        f"SELECT node_id, COUNT(*) FROM {tbl} GROUP BY node_id"
                    ):
                        if not nid:
                            nid = local_nid
                        ent = _ensure_node(nid)
                        ent["counts"][tbl] = cnt
                else:
                    cnt = c.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                    if cnt:
                        ent = _ensure_node(local_nid, role="local")
                        ent["counts"][tbl] = cnt
    except Exception:
        pass
    finally:
        if own and c is not None:
            try:
                c.close()
            except Exception:
                pass

    for ent in nodes.values():
        if ent["last_seen"] is not None:
            ent["heartbeat_age_s"] = round(max(0.0, now_ts - float(ent["last_seen"])), 1)
        ent["total_rows"] = sum(ent["counts"].values())
    return nodes


def _append_fleet_survey_log(records):
    """Append validated survey records to the size-bounded rotating JSONL log."""
    if not records:
        return
    log_path = FLEET_INGEST_LOG
    if not log_path:
        return
    try:
        writer = RotatingJsonlWriter(
            log_path,
            max_bytes=FLEET_INGEST_LOG_MAX_BYTES,
            backup_count=FLEET_INGEST_LOG_BACKUPS,
            keep_open=False,
            compact=True,
            file_lock=True,
        )
        for rec in records:
            writer.write_record(rec)
    except OSError as exc:
        LOGGER.warning("fleet_ingest survey log write skipped (%s): %s", log_path, exc)


def _validate_survey_id(raw, field_name):
    if not isinstance(raw, str):
        raise ValueError(f"invalid_{field_name}")
    cleaned = raw.strip()
    if not cleaned or not _SURVEY_ID_RE.match(cleaned):
        raise ValueError(f"invalid_{field_name}")
    return cleaned


def _validate_fleet_survey_cell(cell, node_id, sample_ts, recv_ts):
    if not isinstance(cell, dict):
        raise ValueError("invalid_survey_cell")
    unknown = set(cell.keys()) - _SURVEY_CELL_KEYS
    if unknown:
        raise ValueError(f"unknown_cell_field:{sorted(unknown)[0]}")

    def _opt_int(key, lo, hi):
        raw = cell.get(key)
        if raw is None:
            return None
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise ValueError(f"invalid_cell_{key}")
        if raw in _ANDROID_UNAVAILABLE_SENTINELS or raw < lo or raw > hi:
            raise ValueError(f"invalid_cell_{key}")
        return raw

    def _opt_num(key, lo, hi):
        raw = cell.get(key)
        if raw is None:
            return None
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ValueError(f"invalid_cell_{key}")
        f = float(raw)
        if not math.isfinite(f) or raw in _ANDROID_UNAVAILABLE_SENTINELS or f < lo or f > hi:
            raise ValueError(f"invalid_cell_{key}")
        return int(raw) if isinstance(raw, int) else f

    pci = _opt_int("pci", 0, 503)
    earfcn = _opt_int("earfcn", 0, 262143)
    ci = _opt_int("ci", 0, 268435455)
    tac = _opt_int("tac", 0, 65535)
    rsrp = _opt_num("rsrp", -140.0, -43.0)
    rsrq = _opt_num("rsrq", -34.0, 3.0)
    rssi = _opt_num("rssi", -140.0, -20.0)
    dl_mhz = _opt_num("dl_mhz", 100.0, 10000.0)

    mcc_raw = cell.get("mcc")
    if mcc_raw is None:
        mcc = None
    elif isinstance(mcc_raw, str) and _PLMN_MCC_RE.match(mcc_raw.strip()):
        mcc = mcc_raw.strip()
    else:
        raise ValueError("invalid_cell_mcc")

    mnc_raw = cell.get("mnc")
    if mnc_raw is None:
        mnc = None
    elif isinstance(mnc_raw, str) and _PLMN_MNC_RE.match(mnc_raw.strip()):
        mnc = mnc_raw.strip()
    else:
        raise ValueError("invalid_cell_mnc")

    band_raw = cell.get("band")
    if band_raw is None:
        band = None
    elif isinstance(band_raw, str) and 1 <= len(band_raw.strip()) <= 16:
        band = band_raw.strip()
    else:
        raise ValueError("invalid_cell_band")

    reg_raw = cell.get("registered")
    if reg_raw is None:
        registered = None
    elif isinstance(reg_raw, bool):
        registered = reg_raw
    else:
        raise ValueError("invalid_cell_registered")

    if pci is None and earfcn is None:
        raise ValueError("empty_survey_cell")

    return {
        "pci": pci,
        "earfcn": earfcn,
        "ci": ci,
        "tac": tac,
        "mcc": mcc,
        "mnc": mnc,
        "rsrp": rsrp,
        "rsrq": rsrq,
        "rssi": rssi,
        "band": band,
        "dl_mhz": dl_mhz,
        "registered": registered,
        "node_id": node_id,
        "src": FLEET_INGEST_SRC,
        "sample_ts": sample_ts,
        "recv_ts": recv_ts,
    }


def _validate_fleet_survey_gnss(gnss):
    if gnss is None:
        return None
    if not isinstance(gnss, dict):
        raise ValueError("invalid_survey_gnss")
    unknown = set(gnss.keys()) - _SURVEY_GNSS_KEYS
    if unknown:
        raise ValueError(f"unknown_gnss_field:{sorted(unknown)[0]}")
    lat = _valid_ingest_float(gnss.get("lat"), min_v=-90.0, max_v=90.0)
    lon = _valid_ingest_float(gnss.get("lon"), min_v=-180.0, max_v=180.0)
    if lat is None or lon is None:
        raise ValueError("invalid_survey_gnss_coords")

    alt_m = gnss.get("alt_m")
    if alt_m is not None:
        alt_m = _valid_ingest_float(alt_m, min_v=-1000.0, max_v=100000.0)
        if alt_m is None:
            raise ValueError("invalid_survey_gnss_alt")

    accuracy_m = gnss.get("accuracy_m")
    if accuracy_m is not None:
        accuracy_m = _valid_ingest_float(accuracy_m, min_v=0.0, max_v=100000.0)
        if accuracy_m is None:
            raise ValueError("invalid_survey_gnss_accuracy")

    speed_mps = gnss.get("speed_mps")
    if speed_mps is not None:
        speed_mps = _valid_ingest_float(speed_mps, min_v=0.0, max_v=1000.0)
        if speed_mps is None:
            raise ValueError("invalid_survey_gnss_speed")

    provider = gnss.get("provider")
    if provider is not None:
        if not isinstance(provider, str) or not provider.strip() or len(provider.strip()) > 32:
            raise ValueError("invalid_survey_gnss_provider")
        provider = provider.strip()

    reported_time = gnss.get("reported_time")
    if reported_time is not None:
        if not isinstance(reported_time, str) or not reported_time.strip() or len(reported_time.strip()) > 64:
            raise ValueError("invalid_survey_gnss_reported_time")
        reported_time = reported_time.strip()

    return {
        "lat": lat,
        "lon": lon,
        "alt_m": alt_m,
        "accuracy_m": accuracy_m,
        "speed_mps": speed_mps,
        "provider": provider,
        "reported_time": reported_time,
    }


def _extract_survey_cell_rssi_hist(cells, sample_ts, node_id):
    dedup = {}
    order = []
    for cell in cells:
        pci = cell.get("pci")
        if pci is None:
            continue
        sig = cell.get("rsrp") if cell.get("rsrp") is not None else cell.get("rssi")
        if sig is None:
            continue
        key = "c:" + str(pci)
        prev = dedup.get(key)
        if prev is None:
            dedup[key] = float(sig)
            order.append(key)
        elif float(sig) > prev:
            dedup[key] = float(sig)
    return [(k, sample_ts, dedup[k], node_id) for k in order]


def _ingest_fleet_survey_batch(
    payload,
    node_id,
    now_ts,
    role=None,
    diag_state=None,
    diag_bytes=None,
    meta_json=None,
):
    """Validate and atomically ingest a Scout/fleet survey batch (`samples`)."""
    raw_batch_id = payload.get("batch_id")
    batch_id = None
    if raw_batch_id is not None:
        batch_id = _validate_survey_id(raw_batch_id, "batch_id")

    raw_samples = payload.get("samples")
    if not isinstance(raw_samples, list) or not raw_samples:
        raise ValueError("invalid_samples")
    if len(raw_samples) > FLEET_INGEST_MAX_SAMPLES:
        raise ValueError("too_many_samples")

    validated_samples = []
    for raw_sample in raw_samples:
        if not isinstance(raw_sample, dict):
            raise ValueError("invalid_sample")
        unknown = set(raw_sample.keys()) - _SURVEY_SAMPLE_KEYS
        if unknown:
            raise ValueError(f"unknown_sample_field:{sorted(unknown)[0]}")
        sample_ts = _valid_ingest_ts(
            raw_sample.get("ts"), now_ts, max_past_s=FLEET_INGEST_MAX_PAST_S
        )
        if sample_ts is None:
            raise ValueError("invalid_sample_timestamp")

        raw_sid = raw_sample.get("sample_id")
        sample_id = _validate_survey_id(raw_sid, "sample_id") if raw_sid is not None else None

        raw_cells = raw_sample.get("cells")
        norm_cells = []
        if raw_cells is not None:
            if not isinstance(raw_cells, list):
                raise ValueError("invalid_sample_cells")
            if len(raw_cells) > FLEET_INGEST_MAX_CELLS_PER_SAMPLE:
                raise ValueError("too_many_cells")
            for cell in raw_cells:
                norm_cells.append(
                    _validate_fleet_survey_cell(cell, node_id, sample_ts, now_ts)
                )

        norm_gnss = _validate_fleet_survey_gnss(raw_sample.get("gnss"))

        if not norm_cells and norm_gnss is None:
            raise ValueError("empty_sample")

        raw_sim = raw_sample.get("sim")
        if raw_sim is None:
            sim = "READY" if any(c.get("registered") for c in norm_cells) else "UNKNOWN"
        elif isinstance(raw_sim, str) and raw_sim.strip() and len(raw_sim.strip()) <= 32:
            sim = raw_sim.strip()
        else:
            raise ValueError("invalid_sample_sim")

        if sample_id is not None:
            dedup_key = "sid:" + sample_id
        else:
            canon = json.dumps(
                {
                    "ts": sample_ts,
                    "sim": sim,
                    "cells": [
                        {k: v for k, v in c.items() if k not in ("recv_ts",)}
                        for c in norm_cells
                    ],
                    "gnss": norm_gnss,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            dedup_key = "h:" + hashlib.sha256(canon).hexdigest()[:32]

        cells_json = (
            json.dumps(norm_cells, sort_keys=True, separators=(",", ":"))
            if norm_cells
            else None
        )
        if cells_json is not None and len(cells_json) > FLEET_MAX_CELLS_DATA_LEN:
            raise ValueError("cells_data_too_large")

        validated_samples.append({
            "sample_ts": sample_ts,
            "sample_id": sample_id,
            "dedup_key": dedup_key,
            "sim": sim,
            "cells": norm_cells,
            "cells_json": cells_json,
            "gnss": norm_gnss,
        })

    latest_sample_ts = max(s["sample_ts"] for s in validated_samples)
    accepted_samples = []
    duplicates = 0
    cells_rows_written = 0
    gnss_rows_written = 0
    rssi_hist_rows_written = 0
    events_rows_written = 0

    c = wr_db()
    try:
        c.execute("PRAGMA busy_timeout=15000")
        c.execute("PRAGMA journal_mode=WAL")
        if MAX_FLEET_NODES > 0 and table_exists(c, "fleet_nodes"):
            exists = c.execute(
                "SELECT 1 FROM fleet_nodes WHERE node_id=?",
                (node_id,),
            ).fetchone()
            if exists is None:
                cur_count = c.execute("SELECT COUNT(*) FROM fleet_nodes").fetchone()[0]
                if cur_count >= MAX_FLEET_NODES:
                    raise ValueError("fleet_node_limit_exceeded")
        c.execute("BEGIN IMMEDIATE")
        for tbl in ("cells", "gnss", "events", "rssi_hist"):
            c.execute(_FLEET_ENSURE_DDL[tbl])
        c.execute(FLEET_INGEST_DEDUP_DDL)
        c.execute(FLEET_INGEST_DEDUP_IDX_DDL)
        migrate_rfdb_node_provenance(c)

        for sample in validated_samples:
            cur = c.execute(
                "INSERT OR IGNORE INTO fleet_ingest_dedup(node_id, dedup_key, sample_ts, recv_ts) "
                "VALUES(?,?,?,?)",
                (node_id, sample["dedup_key"], sample["sample_ts"], now_ts),
            )
            if cur.rowcount == 0:
                duplicates += 1
                continue

            accepted_samples.append(sample)
            gnss = sample["gnss"]
            if gnss is not None:
                c.execute(
                    "INSERT INTO gnss(ts,lat,lon,alt,sats,cn0,node_id) VALUES(?,?,?,?,?,?,?)",
                    (
                        sample["sample_ts"],
                        gnss["lat"],
                        gnss["lon"],
                        gnss["alt_m"],
                        None,
                        None,
                        node_id,
                    ),
                )
                gnss_rows_written += 1

            if sample["cells_json"] is not None:
                c.execute(
                    "INSERT INTO cells(ts,sim,data,node_id) VALUES(?,?,?,?)",
                    (sample["sample_ts"], sample["sim"], sample["cells_json"], node_id),
                )
                cells_rows_written += 1
                hist_rows = _extract_survey_cell_rssi_hist(
                    sample["cells"], sample["sample_ts"], node_id
                )
                if hist_rows:
                    c.executemany(
                        "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES(?,?,?,?)",
                        hist_rows,
                    )
                    rssi_hist_rows_written += len(hist_rows)

        if accepted_samples:
            evt_payload = json.dumps(
                {
                    "node_id": node_id,
                    "batch_id": batch_id,
                    "accepted": len(accepted_samples),
                    "duplicates": duplicates,
                    "cells_rows": cells_rows_written,
                    "gnss_rows": gnss_rows_written,
                    "sample_ts_min": min(s["sample_ts"] for s in accepted_samples),
                    "sample_ts_max": max(s["sample_ts"] for s in accepted_samples),
                    "recv_ts": now_ts,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            c.execute(
                "INSERT INTO events(ts,src,kind,data,node_id) VALUES(?,?,?,?,?)",
                (now_ts, FLEET_INGEST_SRC, "fleet_survey_batch", evt_payload, node_id),
            )
            events_rows_written = 1

            # Keep dedup table bounded per node
            dedup_count = c.execute(
                "SELECT COUNT(*) FROM fleet_ingest_dedup WHERE node_id=?",
                (node_id,),
            ).fetchone()[0]
            if dedup_count > FLEET_INGEST_MAX_DEDUP_ROWS:
                excess = dedup_count - FLEET_INGEST_MAX_DEDUP_ROWS
                c.execute(
                    "DELETE FROM fleet_ingest_dedup WHERE rowid IN ("
                    "SELECT rowid FROM fleet_ingest_dedup WHERE node_id=? "
                    "ORDER BY recv_ts ASC, rowid ASC LIMIT ?)",
                    (node_id, excess),
                )

        upsert_fleet_node(
            c,
            node_id=node_id,
            role=role or "scout",
            last_seen=latest_sample_ts,
            diag_state=diag_state,
            diag_bytes=diag_bytes,
            meta=meta_json,
            max_nodes=MAX_FLEET_NODES,
        )
        c.execute("COMMIT")
    except Exception:
        if c.in_transaction:
            try:
                c.execute("ROLLBACK")
            except Exception:
                pass
        raise
    finally:
        c.close()

    if accepted_samples:
        log_records = [
            {
                "type": "survey_sample",
                "src": FLEET_INGEST_SRC,
                "node_id": node_id,
                "batch_id": batch_id,
                "sample_id": s["sample_id"],
                "sample_ts": s["sample_ts"],
                "recv_ts": now_ts,
                "sim": s["sim"],
                "cells": s["cells"],
                "gnss": s["gnss"],
            }
            for s in accepted_samples
        ]
        _append_fleet_survey_log(log_records)
        invalidate_s2_cache()
        invalidate_field_cache()
        invalidate_graph_snapshot_cache()

    counts = {}
    if cells_rows_written:
        counts["cells"] = cells_rows_written
    if gnss_rows_written:
        counts["gnss"] = gnss_rows_written
    if rssi_hist_rows_written:
        counts["rssi_hist"] = rssi_hist_rows_written
    if events_rows_written:
        counts["events"] = events_rows_written

    return {
        "ok": True,
        "node_id": node_id,
        "batch_id": batch_id,
        "recv_ts": now_ts,
        "last_seen": latest_sample_ts,
        "accepted": len(accepted_samples),
        "duplicates": duplicates,
        "ingested": counts,
        "total": sum(counts.values()),
    }


def fleet_ingest(payload, now=None, authenticated_node_id=None):
    """Validate and atomically ingest a remote node's telemetry batch into rf.db."""
    if not isinstance(payload, dict):
        raise ValueError("invalid_payload")
    now_ts = time.time() if now is None else float(now)

    node_id = validate_node_id(payload.get("node_id"))
    if not node_id:
        raise ValueError("invalid_node_id")
    if is_reserved_node_id(node_id):
        raise ValueError("reserved_node_id")
    if authenticated_node_id is not None and node_id != authenticated_node_id:
        raise PermissionError("forbidden_node_id")

    raw_ts = payload.get("last_seen", payload.get("ts"))
    if raw_ts is None:
        node_ts = now_ts
    else:
        node_ts = _valid_ingest_ts(raw_ts, now_ts)
        if node_ts is None:
            raise ValueError("invalid_timestamp")

    if "role" in payload:
        role = payload["role"]
        if not isinstance(role, str) or not role.strip() or len(role.strip()) > 32:
            raise ValueError("invalid_role")
        role = role.strip()
    else:
        role = None

    if "diag_state" in payload:
        diag_state = payload["diag_state"]
        if not isinstance(diag_state, str) or not diag_state.strip() or len(diag_state.strip()) > 64:
            raise ValueError("invalid_diag_state")
        diag_state = diag_state.strip()
    else:
        diag_state = None

    if "diag_bytes" in payload:
        diag_bytes = _valid_ingest_int(payload["diag_bytes"], min_v=0)
        if diag_bytes is None:
            raise ValueError("invalid_diag_bytes")
    else:
        diag_bytes = None

    if "meta" in payload:
        meta = payload["meta"]
        if meta is None:
            meta_json = None
        else:
            if not isinstance(meta, dict):
                raise ValueError("invalid_meta")
            try:
                meta_json = json.dumps(meta, sort_keys=True, separators=(",", ":"))
            except (TypeError, ValueError):
                raise ValueError("invalid_meta")
            if len(meta_json.encode("utf-8")) > FLEET_INGEST_MAX_META_BYTES:
                raise ValueError("meta_too_large")
    else:
        meta_json = None

    # Support strict survey batch schema (`samples` + optional `batch_id`)
    if "samples" in payload or "batch_id" in payload:
        survey_meta_keys = {
            "node_id", "role", "ts", "last_seen", "diag_state",
            "diag_bytes", "meta", "samples", "batch_id",
        }
        extra_keys = set(payload.keys()) - survey_meta_keys
        if extra_keys:
            if any(k in TELEMETRY_TABLES or k == "tables" for k in extra_keys):
                raise ValueError("mixed_ingest_schema")
            raise ValueError(f"unknown_field:{sorted(extra_keys)[0]}")
        return _ingest_fleet_survey_batch(
            payload,
            node_id=node_id,
            now_ts=now_ts,
            role=role,
            diag_state=diag_state,
            diag_bytes=diag_bytes,
            meta_json=meta_json,
        )

    # Collect table batches from top-level keys and/or nested "tables" dict
    meta_keys = {"node_id", "role", "ts", "last_seen", "diag_state", "diag_bytes", "meta", "tables"}
    raw_tables = {}
    for k, v in payload.items():
        if k in meta_keys:
            continue
        if k not in TELEMETRY_TABLES:
            raise ValueError(f"unknown_table:{k}")
        raw_tables[k] = v
    if "tables" in payload:
        nested = payload["tables"]
        if not isinstance(nested, dict):
            raise ValueError("invalid_tables")
        for k, v in nested.items():
            if k not in TELEMETRY_TABLES:
                raise ValueError(f"unknown_table:{k}")
            if k in raw_tables:
                raise ValueError(f"duplicate_table:{k}")
            raw_tables[k] = v

    total_rows = 0
    for tbl, rows in raw_tables.items():
        if not isinstance(rows, list):
            raise ValueError(f"invalid_table_rows:{tbl}")
        total_rows += len(rows)
        if total_rows > FLEET_INGEST_MAX_ROWS:
            raise ValueError("too_many_rows")

    validated = {}
    for tbl, rows in raw_tables.items():
        out_rows = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError(f"invalid_row:{tbl}")
            if tbl == "wifi":
                bssid_raw = row.get("bssid")
                mhz_raw = row.get("mhz")
                rssi_raw = row.get("rssi")
                ssid_raw = row.get("ssid", "<hidden>")
                if isinstance(mhz_raw, bool) or isinstance(rssi_raw, bool):
                    raise ValueError("invalid_wifi_row")
                if not is_valid_wifi_row(bssid_raw, mhz_raw, rssi_raw, ssid=ssid_raw):
                    raise ValueError("invalid_wifi_row")
                bssid = bssid_raw.strip().lower()
                mhz = int(mhz_raw)
                rssi = int(rssi_raw)
                ssid = (str(ssid_raw).strip() if ssid_raw is not None else "") or "<hidden>"
                if len(ssid) > FLEET_MAX_SSID_LEN:
                    raise ValueError("wifi_ssid_too_large")
                chan_raw = row.get("chan")
                if chan_raw is None:
                    chan = freq_to_chan(mhz)
                else:
                    chan = _valid_ingest_int(chan_raw, min_v=0, max_v=300)
                    if chan is None:
                        raise ValueError("invalid_wifi_chan")
                cipher = str(row.get("cipher") or "?")[:64]
                vendor = str(row.get("vendor") or "")[:128]
                first_ts = _valid_ingest_ts(row.get("first", node_ts), now_ts)
                last_ts = _valid_ingest_ts(row.get("last", node_ts), now_ts)
                if first_ts is None or last_ts is None:
                    raise ValueError("invalid_wifi_ts")
                out_rows.append((bssid, ssid, chan, mhz, rssi, cipher, vendor, first_ts, last_ts, node_id))
            elif tbl == "events":
                ts_v = _valid_ingest_ts(row.get("ts", node_ts), now_ts)
                src = row.get("src")
                kind = row.get("kind")
                if ts_v is None or not isinstance(src, str) or not src.strip() or not isinstance(kind, str) or not kind.strip():
                    raise ValueError("invalid_event_row")
                src_s = src.strip()
                kind_s = kind.strip()
                if len(src_s) > FLEET_MAX_EVENT_SRC_LEN:
                    raise ValueError("event_src_too_large")
                if len(kind_s) > FLEET_MAX_EVENT_KIND_LEN:
                    raise ValueError("event_kind_too_large")
                data_raw = row.get("data", "")
                try:
                    data_v = data_raw if isinstance(data_raw, str) else json.dumps(data_raw, separators=(",", ":"))
                except (TypeError, ValueError):
                    raise ValueError("invalid_event_row")
                if len(data_v) > FLEET_MAX_EVENT_DATA_LEN:
                    raise ValueError("event_data_too_large")
                out_rows.append((ts_v, src_s, kind_s, data_v, node_id))
            elif tbl == "cells":
                ts_v = _valid_ingest_ts(row.get("ts", node_ts), now_ts)
                if ts_v is None:
                    raise ValueError("invalid_cells_ts")
                sim = str(row.get("sim") or "UNKNOWN")[:32]
                data_v = _serialize_ingest_json_field(
                    row.get("data"), "cells_data", max_len=FLEET_MAX_CELLS_DATA_LEN
                )
                out_rows.append((ts_v, sim, data_v, node_id))
            elif tbl == "rssi_hist":
                key = row.get("key")
                ts_v = _valid_ingest_ts(row.get("ts", node_ts), now_ts)
                val_v = _valid_ingest_float(row.get("v"))
                if not isinstance(key, str) or not key.strip() or ts_v is None or val_v is None:
                    raise ValueError("invalid_rssi_hist_row")
                key_s = key.strip()
                if len(key_s) > FLEET_MAX_RSSI_KEY_LEN:
                    raise ValueError("rssi_hist_key_too_large")
                key_s = _norm_contact_key(key_s)
                if key_s in ("", "w:", "c:", "L:"):
                    raise ValueError("invalid_rssi_hist_row")
                out_rows.append((key_s, ts_v, val_v, node_id))
            elif tbl == "gnss":
                ts_v = _valid_ingest_ts(row.get("ts", node_ts), now_ts)
                lat = _valid_ingest_float(row.get("lat"), min_v=-90.0, max_v=90.0)
                lon = _valid_ingest_float(row.get("lon"), min_v=-180.0, max_v=180.0)
                if ts_v is None or lat is None or lon is None:
                    raise ValueError("invalid_gnss_row")
                alt = row.get("alt")
                if alt is not None:
                    alt = _valid_ingest_float(alt)
                    if alt is None:
                        raise ValueError("invalid_gnss_alt")
                sats = row.get("sats")
                if sats is not None:
                    sats = _valid_ingest_int(sats, min_v=0, max_v=200)
                    if sats is None:
                        raise ValueError("invalid_gnss_sats")
                cn0 = row.get("cn0")
                if cn0 is not None:
                    cn0 = _valid_ingest_float(cn0, min_v=0.0, max_v=100.0)
                    if cn0 is None:
                        raise ValueError("invalid_gnss_cn0")
                out_rows.append((ts_v, lat, lon, alt, sats, cn0, node_id))
            elif tbl == "sib1":
                ts_v = _valid_ingest_ts(row.get("ts", node_ts), now_ts)
                pci = _valid_ingest_int(row.get("pci"), min_v=0, max_v=503)
                earfcn = _valid_ingest_int(row.get("earfcn"), min_v=0)
                if ts_v is None or pci is None or earfcn is None:
                    raise ValueError("invalid_sib1_row")
                data_v = _serialize_ingest_json_field(
                    row.get("data"), "sib1_data", max_len=FLEET_MAX_SIB1_DATA_LEN
                )
                out_rows.append((ts_v, pci, earfcn, data_v, node_id))
            elif tbl == "ring_manifest":
                path = row.get("path")
                size = _valid_ingest_int(row.get("size"), min_v=0)
                sha = row.get("sha")
                ts_v = _valid_ingest_ts(row.get("ts", node_ts), now_ts)
                if (
                    not isinstance(path, str)
                    or not path.strip()
                    or size is None
                    or not isinstance(sha, str)
                    or not sha.strip()
                    or ts_v is None
                ):
                    raise ValueError("invalid_ring_manifest_row")
                path_s = path.strip()
                sha_s = sha.strip()
                if len(path_s) > FLEET_MAX_RING_PATH_LEN:
                    raise ValueError("ring_manifest_path_too_large")
                if len(sha_s) > FLEET_MAX_RING_SHA_LEN:
                    raise ValueError("ring_manifest_sha_too_large")
                out_rows.append((path_s, size, sha_s, ts_v, node_id))
            elif tbl == "phy":
                ts_v = _valid_ingest_ts(row.get("ts", node_ts), now_ts)
                rssi = _valid_ingest_int(row.get("rssi"), min_v=-140, max_v=-20)
                if ts_v is None or rssi is None:
                    raise ValueError("invalid_phy_row")
                out_rows.append((ts_v, rssi, node_id))
            elif tbl == "mib":
                ts_v = _valid_ingest_ts(row.get("ts", node_ts), now_ts)
                if ts_v is None:
                    raise ValueError("invalid_mib_ts")
                json_v = _serialize_ingest_json_field(
                    row.get("json"), "mib_json", max_len=FLEET_MAX_MIB_JSON_LEN
                )
                out_rows.append((ts_v, json_v, node_id))
            elif tbl == "paging":
                ts_v = _valid_ingest_ts(row.get("ts", node_ts), now_ts)
                n_val = _valid_ingest_int(row.get("n"), min_v=0)
                recs = _valid_ingest_int(row.get("recs"), min_v=0)
                if ts_v is None or n_val is None or recs is None:
                    raise ValueError("invalid_paging_row")
                out_rows.append((ts_v, n_val, recs, node_id))
        if out_rows:
            validated[tbl] = out_rows

    _INSERT_SQL = {
        "wifi": (
            "INSERT INTO wifi(bssid,ssid,chan,mhz,rssi,cipher,vendor,first,last,node_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(node_id,bssid) DO UPDATE SET "
            "ssid=CASE WHEN wifi.last IS NULL OR excluded.last >= wifi.last THEN excluded.ssid ELSE wifi.ssid END,"
            "chan=CASE WHEN wifi.last IS NULL OR excluded.last >= wifi.last THEN excluded.chan ELSE wifi.chan END,"
            "mhz=CASE WHEN wifi.last IS NULL OR excluded.last >= wifi.last THEN excluded.mhz ELSE wifi.mhz END,"
            "rssi=CASE WHEN wifi.last IS NULL OR excluded.last >= wifi.last THEN excluded.rssi ELSE wifi.rssi END,"
            "cipher=CASE WHEN wifi.last IS NULL OR excluded.last >= wifi.last THEN excluded.cipher ELSE wifi.cipher END,"
            "vendor=CASE WHEN wifi.last IS NULL OR excluded.last >= wifi.last THEN excluded.vendor ELSE wifi.vendor END,"
            "first=MIN(wifi.first,excluded.first),last=MAX(wifi.last,excluded.last)"
        ),
        "events": "INSERT INTO events(ts,src,kind,data,node_id) VALUES(?,?,?,?,?)",
        "cells": "INSERT INTO cells(ts,sim,data,node_id) VALUES(?,?,?,?)",
        "rssi_hist": "INSERT INTO rssi_hist(key,ts,v,node_id) VALUES(?,?,?,?)",
        "gnss": "INSERT INTO gnss(ts,lat,lon,alt,sats,cn0,node_id) VALUES(?,?,?,?,?,?,?)",
        "sib1": "INSERT INTO sib1(ts,pci,earfcn,data,node_id) VALUES(?,?,?,?,?)",
        "ring_manifest": "INSERT OR REPLACE INTO ring_manifest(path,size,sha,ts,node_id) VALUES(?,?,?,?,?)",
        "phy": "INSERT INTO phy(ts,rssi,node_id) VALUES(?,?,?)",
        "mib": "INSERT INTO mib(ts,json,node_id) VALUES(?,?,?)",
        "paging": "INSERT INTO paging(ts,n,recs,node_id) VALUES(?,?,?,?)",
    }

    c = wr_db()
    try:
        c.execute("PRAGMA busy_timeout=15000")
        c.execute("PRAGMA journal_mode=WAL")
        if MAX_FLEET_NODES > 0 and table_exists(c, "fleet_nodes"):
            exists = c.execute(
                "SELECT 1 FROM fleet_nodes WHERE node_id=?",
                (node_id,),
            ).fetchone()
            if exists is None:
                cur_count = c.execute("SELECT COUNT(*) FROM fleet_nodes").fetchone()[0]
                if cur_count >= MAX_FLEET_NODES:
                    raise ValueError("fleet_node_limit_exceeded")
        c.execute("BEGIN IMMEDIATE")
        for tbl in validated:
            c.execute(_FLEET_ENSURE_DDL[tbl])
        migrate_rfdb_node_provenance(c)
        for tbl, rows in validated.items():
            c.executemany(_INSERT_SQL[tbl], rows)
        upsert_fleet_node(
            c,
            node_id=node_id,
            role=role,
            last_seen=node_ts,
            diag_state=diag_state,
            diag_bytes=diag_bytes,
            meta=meta_json,
            max_nodes=MAX_FLEET_NODES,
        )
        c.execute("COMMIT")
    except Exception:
        if c.in_transaction:
            try:
                c.execute("ROLLBACK")
            except Exception:
                pass
        raise
    finally:
        c.close()

    invalidate_s2_cache()
    invalidate_field_cache()
    invalidate_graph_snapshot_cache()
    counts = {tbl: len(rows) for tbl, rows in validated.items()}
    return {
        "ok": True,
        "node_id": node_id,
        "last_seen": node_ts,
        "ingested": counts,
        "total": sum(counts.values()),
    }


def s2_bundle(node_id=None):
    b = {"ts": time.time()}
    if node_id is not None:
        b["node_id"] = node_id
    for k, f in (("state", f"{SENT}/deck_state.json"), ("watchdog", f"{SENT}/watchdog_state.json")):
        try:
            with open(f) as fh:
                b[k] = json.load(fh)
        except Exception:
            b[k] = None
    # honest LTE: scan USB-diag ring entries for per-node fleet status and backward-compatible state.lte
    usb_entries = _scan_dir_entries(USB_RING)
    # HUD: merge decoded-cell cache so contacts persist across state churn
    try:
        with open(SENT + "/decoded_cells.json") as fh:
            dec = json.load(fh)
        if isinstance(dec, list):
            cur = b.get("state") or {}
            have = set((c.get("pci"), c.get("earfcn")) for c in (cur.get("lte_cells") or []))
            by_key = {}
            lst = cur.setdefault("lte_cells", [])
            for c in lst:
                by_key[(c.get("pci"), c.get("earfcn"))] = c
            for c in dec:
                k = (c.get("pci"), c.get("earfcn"))
                if k not in have:
                    lst.append(c)
                else:
                    tgt = by_key[k]
                    for fld in ("mib", "mib_t", "paging_win", "paging_recs",
                                "tac", "cell_id", "mcc", "mnc"):
                        if fld in c and c[fld] is not None:
                            tgt[fld] = c[fld]
            b["state"] = cur
    except Exception:
        pass
    try:
        with open(f"{SENT}/phy_rssi.json") as fh:
            b["phy"] = json.load(fh)
    except Exception as e:
        b["phy"] = None
        b["phy_err"] = repr(e)
    try:
        with open(f"{SENT}/mib_obs.json") as fh:
            b["mib"] = json.load(fh)
    except Exception:
        b["mib"] = None
    try:
        with open(f"{SENT}/paging_obs.json") as fh:
            b["paging"] = json.load(fh)
    except Exception:
        b["paging"] = None
    try:
        b["ha_ts"] = os.path.getmtime(f"{SENT}/ha_ok")
    except Exception:
        b["ha_ts"] = None
    c = None
    try:
        try:
            c = s2_db()
        except Exception:
            c = None
        fleet_map = fleet_status(usb_entries=usb_entries, state=b.get("state"), conn=c)
        b["fleet"] = fleet_map
        usb_node = fleet_map.get(USB_DIAG_NODE_ID)
        if usb_node and usb_node.get("diag_state") == "DIAG_LIVE_VIA_USB" and isinstance(b.get("state"), dict):
            b["state"]["lte"] = "DIAG_LIVE_VIA_USB"
            b["state"]["lte_diag_bytes"] = usb_node.get("diag_bytes", 0)
        local_nid = get_local_node_id()
        if c is not None:
            try:  # SIB1 identity per PCI (ECI/TAC/PLMN) if decoded
                sibs = {}
                if node_id is not None and table_has_column(c, "sib1", "node_id"):
                    sib_cur = c.execute(
                        "SELECT pci, data FROM (SELECT pci,data FROM sib1 WHERE node_id=? ORDER BY ts DESC LIMIT 40)",
                        (node_id,),
                    )
                elif node_id is not None and node_id != local_nid:
                    sib_cur = ()
                else:
                    sib_cur = c.execute(
                        "SELECT pci, data FROM (SELECT pci,data FROM sib1 ORDER BY ts DESC LIMIT 40)"
                    )
                for pci, data in sib_cur:
                    j = json.loads(data)
                    if pci not in sibs and (j.get("cell_id") is not None or j.get("tac") is not None):
                        sibs[pci] = j
                for cc in ((b.get("state") or {}).get("lte_cells") or []):
                    j = sibs.get(cc.get("pci"))
                    if j:
                        cc.update({k: v for k, v in j.items() if v is not None})
            except Exception:
                pass
            b["wifi"] = wifi_rows(conn=c, node_id=node_id)
        else:
            b["wifi"] = []
        b["ring"] = ring_files(usb_entries=usb_entries)
        if c is not None:
            try:
                if node_id is not None and table_has_column(c, "cells", "node_id"):
                    b["cells_n"] = c.execute("select count(*) from cells where node_id=?", (node_id,)).fetchone()[0]
                elif node_id is not None and node_id != local_nid:
                    b["cells_n"] = 0
                else:
                    b["cells_n"] = c.execute("select count(*) from cells").fetchone()[0]
                if node_id is not None and table_has_column(c, "gnss", "node_id"):
                    b["gnss_n"] = c.execute("select count(*) from gnss where node_id=?", (node_id,)).fetchone()[0]
                elif node_id is not None and node_id != local_nid:
                    b["gnss_n"] = 0
                else:
                    b["gnss_n"] = c.execute("select count(*) from gnss").fetchone()[0]
            except Exception:
                b["cells_n"] = 0; b["gnss_n"] = 0
        else:
            b["cells_n"] = 0; b["gnss_n"] = 0
    finally:
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
    return b


S2_CACHE_TTL = 2.0
WS_POLL_INTERVAL = 2.0
WS_HEARTBEAT_INTERVAL = 10.0
_S2_CACHE_LOCK = threading.Lock()
_S2_CACHE = {
    "built_at": 0.0,
    "key": None,
    "payload_bytes": None,
    "content_hash": None,
    "fingerprint": None,
    "usb_fresh_until": None,
    "generation": 0,
    "inflight": {},
    "refreshing": {},
}


def _stat_sig(path):
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _dir_sig(path, fresh_window=None, now_wall=None):
    entries = []
    next_expiry = None
    try:
        with os.scandir(path) as it:
            for entry in it:
                name = entry.name
                if name[0] == "." or not name.endswith(CAPTURE_EXTS):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                entries.append((name, st.st_mtime_ns, st.st_size, st.st_ino))
                if fresh_window is not None and now_wall - st.st_mtime < fresh_window:
                    exp = st.st_mtime + fresh_window
                    if next_expiry is None or exp < next_expiry:
                        next_expiry = exp
    except OSError:
        return None, next_expiry
    if len(entries) > 1:
        entries.sort()
    return tuple(entries), next_expiry


def _s2_source_fingerprint(cache_key, compute_usb_expiry=True):
    rfdb, sent, ring_dir, usb_dir = cache_key
    file_sigs = (
        _stat_sig(f"{sent}/deck_state.json"),
        _stat_sig(f"{sent}/watchdog_state.json"),
        _stat_sig(f"{sent}/decoded_cells.json"),
        _stat_sig(f"{sent}/phy_rssi.json"),
        _stat_sig(f"{sent}/mib_obs.json"),
        _stat_sig(f"{sent}/paging_obs.json"),
        _stat_sig(f"{sent}/ha_ok"),
        _stat_sig(rfdb),
        _stat_sig(f"{rfdb}-wal"),
        _stat_sig(f"{rfdb}-shm"),
    )
    ring_sig, _ = _dir_sig(ring_dir)
    if compute_usb_expiry:
        usb_sig, usb_fresh_until = _dir_sig(
            usb_dir, fresh_window=USB_FRESH_WINDOW, now_wall=time.time()
        )
    else:
        usb_sig, usb_fresh_until = _dir_sig(usb_dir)
    return (file_sigs, ring_sig, usb_sig), usb_fresh_until


def invalidate_s2_cache():
    with _S2_CACHE_LOCK:
        _S2_CACHE["built_at"] = 0.0
        _S2_CACHE["key"] = None
        _S2_CACHE["payload_bytes"] = None
        _S2_CACHE["content_hash"] = None
        _S2_CACHE["fingerprint"] = None
        _S2_CACHE["usb_fresh_until"] = None
        _S2_CACHE["generation"] += 1
        _S2_CACHE["inflight"].clear()
        _S2_CACHE["refreshing"].clear()


def _format_json_ts(ts_val):
    if ts_val is None:
        return b"null"
    if isinstance(ts_val, bool):
        return b"true" if ts_val else b"false"
    if isinstance(ts_val, int):
        return str(ts_val).encode("ascii")
    if isinstance(ts_val, float):
        if math.isfinite(ts_val):
            return repr(ts_val).encode("ascii")
        if math.isnan(ts_val):
            return b"NaN"
        return b"Infinity" if ts_val > 0 else b"-Infinity"
    return json.encoder.encode_basestring(str(ts_val)).encode("utf-8")


def _serialize_s2_bundle(bundle):
    has_ts = "ts" in bundle
    stable = {k: v for k, v in bundle.items() if k != "ts"} if has_ts else bundle
    stable_bytes = json.dumps(stable, sort_keys=True, separators=(",", ":")).encode("utf-8")
    content_hash = hashlib.sha256(stable_bytes).hexdigest()
    if not has_ts:
        return stable_bytes, content_hash
    ts_bytes = _format_json_ts(bundle["ts"])
    if stable_bytes == b"{}":
        payload_bytes = b'{"ts":' + ts_bytes + b"}"
    else:
        payload_bytes = b'{"ts":' + ts_bytes + b"," + stable_bytes[1:]
    return payload_bytes, content_hash


def _s2_content_hash(bundle):
    _, content_hash = _serialize_s2_bundle(bundle)
    return content_hash


def _build_s2_snapshot():
    return _serialize_s2_bundle(s2_bundle())


def _s2_only_self_wal_touch(fp_before, fp_after):
    if fp_before[1] != fp_after[1] or fp_before[2] != fp_after[2]:
        return False
    files_before, files_after = fp_before[0], fp_after[0]
    if files_before[:8] != files_after[:8]:
        return False
    wal_before, wal_after = files_before[8], files_after[8]
    if wal_before != wal_after:
        if not (wal_before is None and wal_after is not None and wal_after[1] == 0):
            return False
    return True


def _build_s2_snapshot_with_fp(cache_key):
    fp_before, usb_before = _s2_source_fingerprint(cache_key)
    payload_bytes, content_hash = _build_s2_snapshot()
    fp_after, usb_after = _s2_source_fingerprint(cache_key)
    if _s2_only_self_wal_touch(fp_before, fp_after):
        return payload_bytes, content_hash, fp_after, usb_after
    return payload_bytes, content_hash, fp_before, usb_before


def _refresh_s2_snapshot_bg(cache_key, gen, token):
    try:
        payload_bytes, content_hash, fingerprint, usb_fresh_until = (
            _build_s2_snapshot_with_fp(cache_key)
        )
    except Exception:
        LOGGER.exception("Background s2_bundle refresh failed")
        with _S2_CACHE_LOCK:
            if _S2_CACHE["refreshing"].get(cache_key) is token:
                del _S2_CACHE["refreshing"][cache_key]
        return
    with _S2_CACHE_LOCK:
        if _S2_CACHE["refreshing"].get(cache_key) is token:
            del _S2_CACHE["refreshing"][cache_key]
        if _S2_CACHE["generation"] == gen and (RFDB, SENT, RING_DIR, USB_RING) == cache_key:
            _S2_CACHE["built_at"] = time.monotonic()
            _S2_CACHE["key"] = cache_key
            _S2_CACHE["payload_bytes"] = payload_bytes
            _S2_CACHE["content_hash"] = content_hash
            _S2_CACHE["fingerprint"] = fingerprint
            _S2_CACHE["usb_fresh_until"] = usb_fresh_until


def get_s2_snapshot():
    cache_key = (RFDB, SENT, RING_DIR, USB_RING)
    flight = None
    is_leader = False
    stale_snapshot = None
    need_stat_check = False
    cached_fp = None
    cached_usb_until = None
    cached_gen = None
    refresh_args = None

    with _S2_CACHE_LOCK:
        now_mono = time.monotonic()
        if _S2_CACHE["payload_bytes"] is not None and _S2_CACHE["key"] == cache_key:
            stale_snapshot = (_S2_CACHE["payload_bytes"], _S2_CACHE["content_hash"])
            if (now_mono - _S2_CACHE["built_at"]) < S2_CACHE_TTL:
                return stale_snapshot
            if cache_key not in _S2_CACHE["refreshing"]:
                token = object()
                _S2_CACHE["refreshing"][cache_key] = token
                need_stat_check = True
                cached_fp = _S2_CACHE["fingerprint"]
                cached_usb_until = _S2_CACHE["usb_fresh_until"]
                cached_gen = _S2_CACHE["generation"]
                refresh_args = (cache_key, cached_gen, token)
        else:
            flight = _S2_CACHE["inflight"].get(cache_key)
            if flight is None:
                flight = {
                    "event": threading.Event(),
                    "generation": _S2_CACHE["generation"],
                    "result": None,
                    "error": None,
                }
                _S2_CACHE["inflight"][cache_key] = flight
                is_leader = True

    if stale_snapshot is not None:
        if need_stat_check:
            spawn_refresh = False
            try:
                current_fp, _ = _s2_source_fingerprint(
                    cache_key, compute_usb_expiry=False
                )
                usb_expired = (
                    cached_usb_until is not None and time.time() >= cached_usb_until
                )
                if not usb_expired and cached_fp is not None and current_fp == cached_fp:
                    with _S2_CACHE_LOCK:
                        if _S2_CACHE["refreshing"].get(cache_key) is refresh_args[2]:
                            del _S2_CACHE["refreshing"][cache_key]
                        if (
                            _S2_CACHE["generation"] == cached_gen
                            and _S2_CACHE["key"] == cache_key
                            and _S2_CACHE["fingerprint"] == current_fp
                        ):
                            _S2_CACHE["built_at"] = time.monotonic()
                    return stale_snapshot
                spawn_refresh = True
            except Exception:
                with _S2_CACHE_LOCK:
                    if _S2_CACHE["refreshing"].get(cache_key) is refresh_args[2]:
                        del _S2_CACHE["refreshing"][cache_key]
                raise
            if spawn_refresh:
                try:
                    t = threading.Thread(
                        target=_refresh_s2_snapshot_bg,
                        args=refresh_args,
                        daemon=True,
                        name="s2-snapshot-refresh",
                    )
                    t.start()
                except Exception:
                    with _S2_CACHE_LOCK:
                        if _S2_CACHE["refreshing"].get(cache_key) is refresh_args[2]:
                            del _S2_CACHE["refreshing"][cache_key]
        return stale_snapshot

    if not is_leader:
        flight["event"].wait()
        if flight["error"] is not None:
            raise flight["error"]
        return flight["result"]

    try:
        payload_bytes, content_hash, fingerprint, usb_fresh_until = (
            _build_s2_snapshot_with_fp(cache_key)
        )
        result = (payload_bytes, content_hash)
        flight["result"] = result
        with _S2_CACHE_LOCK:
            if (
                _S2_CACHE["generation"] == flight["generation"]
                and (RFDB, SENT, RING_DIR, USB_RING) == cache_key
            ):
                _S2_CACHE["built_at"] = time.monotonic()
                _S2_CACHE["key"] = cache_key
                _S2_CACHE["payload_bytes"] = payload_bytes
                _S2_CACHE["content_hash"] = content_hash
                _S2_CACHE["fingerprint"] = fingerprint
                _S2_CACHE["usb_fresh_until"] = usb_fresh_until
            if _S2_CACHE["inflight"].get(cache_key) is flight:
                del _S2_CACHE["inflight"][cache_key]
        return result
    except BaseException as exc:
        flight["error"] = exc
        with _S2_CACHE_LOCK:
            if _S2_CACHE["inflight"].get(cache_key) is flight:
                del _S2_CACHE["inflight"][cache_key]
        raise
    finally:
        flight["event"].set()

CSV_EXPORT_TABLES = ("wifi", "cells", "events", "gnss")
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _sanitize_csv_cell(value):
    if not isinstance(value, str) or not value:
        return value
    if value[0] in _CSV_FORMULA_PREFIXES:
        return "'" + value
    stripped = value.lstrip()
    if stripped and stripped[0] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def _format_csv_rows(rows):
    buf = io.StringIO()
    writer = csv.writer(buf)
    for row in rows:
        writer.writerow([_sanitize_csv_cell(cell) for cell in row])
    return buf.getvalue()


def _iter_csv_export_rows(table, limit, node_id=None):
    try:
        with contextlib.closing(s2_db()) as c:
            has_node = table_has_column(c, table, "node_id")
            if node_id is not None and has_node:
                cur = c.execute("select * from %s where node_id=?" % table, (node_id,))
            elif node_id is not None and node_id != get_local_node_id():
                cur = c.execute("select * from %s where 1=0" % table)
            else:
                cur = c.execute("select * from %s" % table)
            cols = [d[0] for d in cur.description]
            buf = io.StringIO()
            csv.writer(buf).writerow(cols)
            yield buf.getvalue()
            while True:
                batch = cur.fetchmany(limit)
                if not batch:
                    break
                yield _format_csv_rows(batch)
    except Exception:
        LOGGER.exception("CSV export failed for table %s", table)
        raise


def iter_csv_export(table, batch_size=None, node_id=None):
    if table not in CSV_EXPORT_TABLES:
        raise ValueError("unsupported export table")
    limit = max(1, int(EXPORT_BATCH_ROWS if batch_size is None else batch_size))
    return _iter_csv_export_rows(table, limit, node_id=node_id)


def csv_export(table, node_id=None):
    return "".join(iter_csv_export(table, node_id=node_id))


def iter_geojson_export(batch_size=None, node_id=None):
    limit = max(1, int(EXPORT_BATCH_ROWS if batch_size is None else batch_size))
    try:
        with contextlib.closing(s2_db()) as c:
            has_node = table_has_column(c, "gnss", "node_id")
            local_nid = get_local_node_id()
            if has_node:
                if node_id is not None:
                    cur = c.execute(
                        "select ts,lat,lon,alt,sats,cn0,node_id from gnss where node_id=?",
                        (node_id,),
                    )
                else:
                    cur = c.execute("select ts,lat,lon,alt,sats,cn0,node_id from gnss")
            elif node_id is not None and node_id != local_nid:
                cur = c.execute("select ts,lat,lon,alt,sats,cn0 from gnss where 1=0")
            else:
                cur = c.execute("select ts,lat,lon,alt,sats,cn0 from gnss")

            def _fmt_feature(row):
                if has_node:
                    ts, lat, lon, alt, sats, cn0, rnid = row
                else:
                    ts, lat, lon, alt, sats, cn0 = row
                    rnid = local_nid
                return json.dumps(
                    {
                        "type": "Feature",
                        "geometry": {"type": "Point", "coordinates": [lon, lat]},
                        "properties": {
                            "ts": ts,
                            "alt": alt,
                            "sats": sats,
                            "cn0": cn0,
                            "node_id": rnid,
                        },
                    }
                )

            first_batch = cur.fetchmany(limit)
            first_parts = [_fmt_feature(r) for r in first_batch]
            yield '{"type": "FeatureCollection", "features": ['
            first = True
            if first_parts:
                yield ", ".join(first_parts)
                first = False
            while first_batch:
                batch = cur.fetchmany(limit)
                if not batch:
                    break
                parts = []
                for row in batch:
                    feat = _fmt_feature(row)
                    if first:
                        parts.append(feat)
                        first = False
                    else:
                        parts.append(", " + feat)
                if parts:
                    yield "".join(parts)
            yield '], "meta": {"note": "coordinates only from live GNSS fixes; empty until fix feed exists"}}'
    except Exception as e:
        yield json.dumps({"type": "FeatureCollection", "features": [], "meta": {"err": str(e)}})


def geojson_export(node_id=None):
    return "".join(iter_geojson_export(node_id=node_id))



if DECK_DIR not in sys.path:
    sys.path.insert(0, DECK_DIR)
from lte_bands import LTE_BANDS as _LTE_BANDS, earfcn_mhz  # noqa: E402

_LTE_EARFCN_BANDS = tuple((lo, hi, f_low) for _b, lo, hi, f_low, _d in _LTE_BANDS)

def mib_fp(mib):
    if not mib:
        return ""
    return ",".join(str(mib.get(k, "")) for k in ("dl_bw", "phich", "sched_br", "part_earfcn"))

INSIGHTS_MIN_SAMPLES = 5
INSIGHTS_MIN_SPAN_S = 300.0
INSIGHTS_MAX_SLOPE = 20.0
_FIRST_SEEN_LOCK = threading.Lock()
_FIRST_SEEN_DB_ID = None
_FIRST_SEEN_CACHE = {}
_FIRST_SEEN_MAX_ENTRIES = 4096


def _rfdb_identity():
    try:
        st = os.stat(RFDB)
        return (RFDB, st.st_dev, st.st_ino)
    except OSError:
        return None


_INSIGHTS_AGG_SELECT = """
    r.key,
    MIN(23, MAX(0, CAST(r.ts / 3600 AS INTEGER) - ?)) AS h,
    COUNT(*) AS cnt,
    MIN(r.ts) AS min_ts,
    MAX(r.ts) AS max_ts,
    MAX(printf('%023.9f|%020.9f|%.17g', r.ts, r.v + 100000.0, r.v)) AS last_pack,
    MIN(printf('%020.9f|%023.9f|%.17g|%.17g', 100000.0 - r.v, r.ts, r.v, r.ts)) AS peak_pack,
    SUM(CASE WHEN r.ts >= ? THEN 1 ELSE 0 END) AS m60,
    MIN(CASE WHEN r.ts >= ? THEN r.ts END) AS first60,
    MAX(CASE WHEN r.ts >= ? THEN r.ts END) AS last60,
    COALESCE(SUM(CASE WHEN r.ts >= ? THEN (r.ts - ?) / 3600.0 ELSE 0.0 END), 0.0) AS sx,
    COALESCE(SUM(CASE WHEN r.ts >= ? THEN r.v ELSE 0.0 END), 0.0) AS sy,
    COALESCE(SUM(CASE WHEN r.ts >= ? THEN ((r.ts - ?) / 3600.0) * ((r.ts - ?) / 3600.0) ELSE 0.0 END), 0.0) AS sxx,
    COALESCE(SUM(CASE WHEN r.ts >= ? THEN ((r.ts - ?) / 3600.0) * r.v ELSE 0.0 END), 0.0) AS sxy
"""

_INSIGHTS_AGG_SQL = (
    "WITH active_keys AS (\n"
    "    SELECT DISTINCT key\n"
    "    FROM rssi_hist_keys\n"
    "    WHERE last_ts >= ?\n"
    ")\n"
    "SELECT" + _INSIGHTS_AGG_SELECT +
    "FROM active_keys ak\n"
    "CROSS JOIN rssi_hist r ON r.key = ak.key AND r.ts >= ?\n"
    "    AND r.ts IS NOT NULL AND typeof(r.ts) IN ('integer', 'real')\n"
    "    AND r.v IS NOT NULL AND typeof(r.v) IN ('integer', 'real')\n"
    "GROUP BY r.key, h\n"
)

_INSIGHTS_AGG_LEGACY_SQL = (
    "SELECT" + _INSIGHTS_AGG_SELECT +
    "FROM rssi_hist r\n"
    "WHERE r.ts >= ?\n"
    "    AND r.ts IS NOT NULL AND typeof(r.ts) IN ('integer', 'real')\n"
    "    AND r.v IS NOT NULL AND typeof(r.v) IN ('integer', 'real')\n"
    "GROUP BY +r.key, h\n"
)


def _insights_agg_query_spec(now, cur_h, *, legacy=False):
    """Return (sql, params) for a single indexed 24-hour insights aggregation query."""
    base_h = cur_h - 23
    t24 = base_h * 3600
    t60 = now - 3600.0
    common = (base_h, t60, t60, t60, t60, now, t60, t60, now, now, t60, now, t24)
    if legacy:
        return _INSIGHTS_AGG_LEGACY_SQL, common
    return _INSIGHTS_AGG_SQL, (t24,) + common


def insights_bundle():
    now = time.time()
    cur_h = int(now // 3600)
    t24 = (cur_h - 23) * 3600
    with contextlib.closing(s2_db()) as c:
        sql, params = _insights_agg_query_spec(now, cur_h)
        try:
            cur = c.execute(sql, params)
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if "no such table" in msg and "rssi_hist_keys" in msg:
                sql, params = _insights_agg_query_spec(now, cur_h, legacy=True)
                cur = c.execute(sql, params)
            else:
                raise
        agg = {}
        for (
            key, h, cnt, min_ts, max_ts, last_pack, peak_pack,
            m60, first60, last60, sx, sy, sxx, sxy,
        ) in cur:
            if (
                key is None
                or h is None
                or cnt is None
                or cnt <= 0
                or min_ts is None
                or max_ts is None
                or not isinstance(last_pack, str)
                or not isinstance(peak_pack, str)
            ):
                continue
            try:
                h_i = int(h)
                min_ts_f = float(min_ts)
                max_ts_f = float(max_ts)
            except (TypeError, ValueError):
                continue
            if not (0 <= h_i <= 23 and math.isfinite(min_ts_f) and math.isfinite(max_ts_f)):
                continue
            row_m60 = 0
            row_first60 = None
            row_last60 = None
            row_sx = 0.0
            row_sy = 0.0
            row_sxx = 0.0
            row_sxy = 0.0
            if (
                m60
                and first60 is not None
                and last60 is not None
                and sx is not None
                and sy is not None
                and sxx is not None
                and sxy is not None
            ):
                try:
                    f60 = float(first60)
                    l60 = float(last60)
                    fsx = float(sx)
                    fsy = float(sy)
                    fsxx = float(sxx)
                    fsxy = float(sxy)
                except (TypeError, ValueError):
                    f60 = l60 = fsx = fsy = fsxx = fsxy = float("nan")
                if (
                    math.isfinite(f60)
                    and math.isfinite(l60)
                    and math.isfinite(fsx)
                    and math.isfinite(fsy)
                    and math.isfinite(fsxx)
                    and math.isfinite(fsxy)
                ):
                    row_m60 = int(m60)
                    row_first60 = f60
                    row_last60 = l60
                    row_sx = fsx
                    row_sy = fsy
                    row_sxx = fsxx
                    row_sxy = fsxy
            st = agg.get(key)
            if st is None:
                hours = [0] * 24
                hours[h_i] = cnt
                agg[key] = [
                    cnt, min_ts_f, max_ts_f, last_pack, peak_pack,
                    hours, row_m60, row_first60, row_last60,
                    row_sx, row_sy, row_sxx, row_sxy,
                ]
            else:
                st[0] += cnt
                if min_ts_f < st[1]:
                    st[1] = min_ts_f
                if max_ts_f > st[2]:
                    st[2] = max_ts_f
                if last_pack > st[3]:
                    st[3] = last_pack
                if peak_pack < st[4]:
                    st[4] = peak_pack
                st[5][h_i] += cnt
                if row_m60:
                    st[6] += row_m60
                    if st[7] is None or row_first60 < st[7]:
                        st[7] = row_first60
                    if st[8] is None or row_last60 > st[8]:
                        st[8] = row_last60
                    st[9] += row_sx
                    st[10] += row_sy
                    st[11] += row_sxx
                    st[12] += row_sxy
        names = {}
        try:
            for b, nm, m in c.execute("SELECT bssid,ssid,mhz FROM wifi"):
                names["w:" + b] = nm or "<hidden>"
        except Exception:
            pass
        notes = {}
        try:
            for k, t in c.execute("SELECT key, txt FROM notes ORDER BY rowid ASC"):
                nk = _norm_contact_key(k)
                txt = (t or "").strip()
                if nk and (nk not in notes or k == nk or not notes[nk]):
                    notes[nk] = txt
        except Exception:
            pass
        out = {"now": now, "contacts": {}}
        arrival_candidates = []
        for key, st in agg.items():
            (
                n, first24, last, last_pack, peak_pack,
                hours, m60, first60, last60, sx, sy, sxx, sxy,
            ) = st
            if n < INSIGHTS_MIN_SAMPLES:
                continue
            if not isinstance(last_pack, str) or not isinstance(peak_pack, str):
                continue
            try:
                last_parts = last_pack.rsplit("|", 1)
                peak_parts = peak_pack.split("|")
                if len(last_parts) != 2 or len(peak_parts) < 4:
                    continue
                last_rssi = float(last_parts[1])
                close_v = float(peak_parts[2])
                close_ts = float(peak_parts[3])
            except (TypeError, ValueError):
                continue
            if not (
                math.isfinite(last_rssi)
                and math.isfinite(close_v)
                and math.isfinite(close_ts)
            ):
                continue
            slope = 0.0
            if (
                m60 >= INSIGHTS_MIN_SAMPLES
                and first60 is not None
                and last60 is not None
                and sx is not None
                and sy is not None
                and sxx is not None
                and sxy is not None
                and (last60 - first60) >= INSIGHTS_MIN_SPAN_S
            ):
                denom = m60 * sxx - sx * sx
                if denom != 0 and math.isfinite(denom):
                    raw_slope = (m60 * sxy - sx * sy) / denom
                    if math.isfinite(raw_slope) and abs(round(raw_slope, 2)) <= INSIGHTS_MAX_SLOPE:
                        slope = raw_slope
            note = notes.get(key, "")
            out["contacts"][key] = {
                "n": n, "last_ago": int(now - last),
                "last_rssi": last_rssi,
                "slope": round(slope, 2),
                "dwell_h": sum(1 for h in hours if h > 0),
                "hours": hours,
                "close": close_v, "close_ago": int(now - close_ts),
                "note": note,
                "labeled": bool(note),
                "label": note or names.get(key, key[:16]),
            }
            if first24 and now - first24 < 900:
                arrival_candidates.append((key, first24))
        arr = []
        if arrival_candidates:
            db_id = _rfdb_identity()
            global _FIRST_SEEN_DB_ID
            for key, first24 in arrival_candidates:
                cached_mn = None
                if db_id is not None:
                    with _FIRST_SEEN_LOCK:
                        if _FIRST_SEEN_DB_ID != db_id:
                            _FIRST_SEEN_CACHE.clear()
                            _FIRST_SEEN_DB_ID = db_id
                        cached_mn = _FIRST_SEEN_CACHE.get(key)
                if cached_mn is None:
                    has_older = c.execute(
                        "SELECT 1 FROM rssi_hist WHERE key=? AND ts<? LIMIT 1",
                        (key, t24),
                    ).fetchone()
                    cached_mn = (t24 - 1.0) if has_older is not None else first24
                    if db_id is not None:
                        with _FIRST_SEEN_LOCK:
                            if _FIRST_SEEN_DB_ID == db_id:
                                if len(_FIRST_SEEN_CACHE) >= _FIRST_SEEN_MAX_ENTRIES:
                                    _FIRST_SEEN_CACHE.clear()
                                _FIRST_SEEN_CACHE[key] = cached_mn
                if cached_mn and now - cached_mn < 900:
                    arr.append(key)
                    if len(arr) >= 50:
                        break
        out["arrivals"] = arr
        out["approaching"] = sorted(
            [k for k, d in out["contacts"].items() if d["slope"] >= 0.4],
            key=lambda k: -out["contacts"][k]["slope"])[:50]
        out["receding"] = sorted(
            [k for k, d in out["contacts"].items() if d["slope"] <= -0.4],
            key=lambda k: out["contacts"][k]["slope"])[:50]
        return out

_FIELD_MAC_RE = re.compile(r"([0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}")
_FIELD_LTE_KEY_RE = re.compile(r"(?:^|\b)L:(\d+):(\d+)(?:\b|$)")
_FIELD_EARFCN_TEXT_RE = re.compile(r"(?<![A-Za-z0-9_])(?:earfcn|EARFCN)[^0-9]{0,3}([0-9]{1,5})\b")
_FIELD_LTE_PCI_KEY_RE = re.compile(r"^c:(\d+)$")
_FIELD_LEGACY_CELL_RE = re.compile(r"^(\d+):(?:\d+|\?)$")


_FIELD_EVENT_DETAIL_MAX = 120
_FIELD_EVENT_CAP = 400
_FIELD_HIGH_RULES = frozenset(("EVIL_TWIN", "CELL_RECONFIG", "WATCHLIST_SEEN"))


def _field_event_tier(rule):
    if rule in _FIELD_HIGH_RULES:
        return 0
    if isinstance(rule, str) and rule.startswith("CIPHER_"):
        return 1
    return 2


def _format_event_detail(kind, data, max_len=_FIELD_EVENT_DETAIL_MAX):
    if data is None:
        return ""
    s = " ".join(str(data).strip().split())
    if not s:
        return ""
    if s.startswith("{"):
        try:
            obj = json.loads(s)
        except Exception:
            obj = None
        if isinstance(obj, dict):
            parts = []
            if obj.get("pci") is not None:
                parts.append("PCI %s" % obj["pci"])
            if obj.get("earfcn") is not None:
                parts.append("EARFCN %s" % obj["earfcn"])
            if obj.get("dl_bw"):
                parts.append(str(obj["dl_bw"]))
            if obj.get("phich"):
                parts.append("phich=%s" % obj["phich"])
            if parts:
                s = " ".join(parts)
    if len(s) > max_len:
        s = s[: max(1, max_len - 3)].rstrip() + "..."
    return s


def _resolve_event_meta(kind, data, mhz_map, pci_mhz, all_lte_mhz, pci_keys=None, all_lte_keys=None):
    if not data:
        return None, None, None
    s = str(data).strip()
    if not s:
        return None, None, None
    for m in _FIELD_MAC_RE.finditer(s):
        wkey = "w:" + m.group(0).lower()
        mhz = mhz_map.get(wkey)
        if mhz is not None:
            return mhz, wkey, "wifi"
    m_lte = _FIELD_LTE_KEY_RE.search(s)
    if m_lte:
        tok = "L:%s:%s" % (m_lte.group(1), m_lte.group(2))
        mhz = mhz_map.get(tok)
        if mhz is not None:
            return mhz, tok, "lte"
        mhz = earfcn_mhz(int(m_lte.group(2)))
        return (mhz, None, "lte") if mhz is not None else (None, None, None)
    if s.startswith("{"):
        try:
            obj = json.loads(s)
        except Exception:
            obj = None
        if isinstance(obj, dict):
            if "earfcn" in obj and obj["earfcn"] is not None:
                ev = obj["earfcn"]
                if isinstance(ev, str) and ev.strip().isdigit():
                    ev = int(ev.strip())
                mhz = earfcn_mhz(ev)
                if mhz is None:
                    return None, None, None
                lkey = None
                if obj.get("pci") is not None:
                    cand_k = "L:%s:%s" % (obj["pci"], ev)
                    if cand_k in mhz_map:
                        lkey = cand_k
                return mhz, lkey, "lte"
            if "pci" in obj and obj["pci"] is not None:
                pci_s = str(obj["pci"])
                cand = pci_mhz.get(pci_s)
                if cand and len(cand) == 1:
                    k_cand = pci_keys.get(pci_s) if pci_keys else None
                    lkey = next(iter(k_cand)) if k_cand and len(k_cand) == 1 else None
                    return next(iter(cand)), lkey, "lte"
                return None, None, None
            if kind == "CELL_RECONFIG" and len(all_lte_mhz) == 1:
                lkey = next(iter(all_lte_keys)) if all_lte_keys and len(all_lte_keys) == 1 else None
                return next(iter(all_lte_mhz)), lkey, "lte"
            return None, None, None
    m_earfcn = _FIELD_EARFCN_TEXT_RE.search(s)
    if m_earfcn:
        mhz = earfcn_mhz(int(m_earfcn.group(1)))
        return (mhz, None, "lte") if mhz is not None else (None, None, None)
    m_pci = _FIELD_LTE_PCI_KEY_RE.match(s) or _FIELD_LEGACY_CELL_RE.match(s)
    if m_pci:
        pci_s = m_pci.group(1)
        cand = pci_mhz.get(pci_s)
        if cand and len(cand) == 1:
            k_cand = pci_keys.get(pci_s) if pci_keys else None
            lkey = next(iter(k_cand)) if k_cand and len(k_cand) == 1 else None
            return next(iter(cand)), lkey, "lte"
        return None, None, None
    return None, None, None


def _resolve_event_target(kind, data, mhz_map, pci_mhz, all_lte_mhz, pci_keys=None, all_lte_keys=None):
    mhz, key, _ = _resolve_event_meta(kind, data, mhz_map, pci_mhz, all_lte_mhz, pci_keys, all_lte_keys)
    return mhz, key


def _resolve_event_mhz_and_layer(kind, data, mhz_map, pci_mhz, all_lte_mhz, pci_keys=None, all_lte_keys=None):
    mhz, _, layer = _resolve_event_meta(kind, data, mhz_map, pci_mhz, all_lte_mhz, pci_keys, all_lte_keys)
    return mhz, layer


def _resolve_event_mhz(kind, data, mhz_map, pci_mhz, all_lte_mhz, pci_keys=None, all_lte_keys=None):
    mhz, _, _ = _resolve_event_meta(kind, data, mhz_map, pci_mhz, all_lte_mhz, pci_keys, all_lte_keys)
    return mhz


def field_bundle():
    import time as _t
    now = _t.time()
    mins = 1440
    t0 = now - mins * 60
    mhz_map = {}
    ck_map = {}
    pci_mhz = {}
    pci_keys = {}
    all_lte_mhz = set()
    all_lte_keys = set()
    labels = {}
    rows = {}
    evts = []
    prev_fp = {}
    try:
        conn = s2_db()
        with contextlib.closing(conn) as c:
            for b, mhz, ssid in c.execute(
                "SELECT bssid, mhz, ssid FROM wifi ORDER BY COALESCE(last, 0) DESC, bssid DESC"
            ):
                if not b:
                    continue
                b_norm = str(b).strip().lower()
                if not b_norm:
                    continue
                wkey = "w:" + b_norm
                if mhz and wkey not in mhz_map:
                    mhz_map[wkey] = float(mhz)
                if ssid and wkey not in labels:
                    labels[wkey] = ssid
            for wkey in mhz_map:
                if wkey.startswith("w:") and wkey not in labels:
                    labels[wkey] = wkey[2:]
            for k, mi, v in c.execute(
                "SELECT key, CAST((ts - ?) / 60 AS INTEGER) AS mi, MAX(v) "
                "FROM rssi_hist "
                "WHERE ts >= ? AND ts < ? AND v IS NOT NULL AND typeof(v) IN ('integer', 'real') "
                "GROUP BY key, mi",
                (t0, t0, now),
            ):
                if not isinstance(k, str):
                    continue
                if k.startswith("w:"):
                    k = "w:" + k[2:].strip().lower()
                if k not in mhz_map and not k.startswith("c:"):
                    continue
                if v is None or isinstance(v, bool) or mi is None:
                    continue
                try:
                    val = float(v)
                    mi_i = int(mi)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(val):
                    continue
                if 0 <= mi_i < mins:
                    d = rows.setdefault(k, {})
                    cur = d.get(mi_i)
                    if cur is None or val > cur:
                        d[mi_i] = val
            for ts, data in c.execute("select ts,data from cells where ts>=? order by ts", (t0,)):
                for cell in _parse_cells_payload(data):
                    pci = cell.get("pci")
                    e = cell.get("earfcn")
                    if pci is None or e is None:
                        continue
                    mhz = earfcn_mhz(e)
                    if mhz is None:
                        continue
                    k = "L:%s:%s" % (pci, e)
                    pci_val = _parse_lte_pci(pci)
                    ck = f"c:{pci_val}" if pci_val is not None else None
                    if ck is not None:
                        ck_map[k] = ck
                    mhz_map[k] = mhz
                    pci_mhz.setdefault(str(pci), set()).add(mhz)
                    pci_keys.setdefault(str(pci), set()).add(k)
                    all_lte_mhz.add(mhz)
                    all_lte_keys.add(k)
                    labels.setdefault(k, "PCI " + str(pci))
                    mi = int((ts - t0) // 60)
                    if 0 <= mi < mins:
                        sig = _parse_lte_dbm(cell.get("rsrp"))
                        if sig is None:
                            sig = _parse_lte_dbm(cell.get("rssi"))
                        if sig is None and ck is not None:
                            hist_d = rows.get(ck)
                            if hist_d is not None and mi in hist_d:
                                sig = _parse_lte_dbm(hist_d[mi])
                        d = rows.setdefault(k, {})
                        if sig is not None:
                            cur = d.get(mi)
                            if cur is None or sig > cur:
                                d[mi] = sig
                        else:
                            d.setdefault(mi, None)
                    fp = mib_fp(cell.get("mib"))
                    if fp:
                        if k in prev_fp and prev_fp[k] != fp:
                            evts.append({"t": ts, "mhz": mhz, "rule": "CELL_RECONFIG", "layer": "lte",
                                         "k": k, "detail": "PCI %s EARFCN %s MIB change" % (pci, e)})
                        prev_fp[k] = fp
            for ts, kind, data in c.execute(
                    "select ts,kind,data from events where ts>=? and ("
                    "kind in ('NEW_BSSID','NEW_CELL','CELL_RECONFIG','WATCHLIST_SEEN','EVIL_TWIN') "
                    "or kind like 'CIPHER_%') order by ts", (t0,)):
                mhz, ekey, layer = _resolve_event_meta(kind, data, mhz_map, pci_mhz, all_lte_mhz, pci_keys, all_lte_keys)
                if mhz is None:
                    continue
                item = {"t": ts, "mhz": mhz, "rule": kind, "layer": layer}
                if ekey:
                    item["k"] = ekey
                detail = _format_event_detail(kind, data)
                if detail:
                    item["detail"] = detail
                evts.append(item)
            watch = []
            seen_watch = set()
            for r in c.execute("select key from watch"):
                wk = _norm_watch_key(r[0])
                if wk and wk not in seen_watch:
                    seen_watch.add(wk)
                    watch.append(wk)
    except sqlite3.DatabaseError as exc:
        if getattr(_FIELD_SNAPSHOT_CTX, "raise_db_errors", False):
            is_missing_schema = (
                isinstance(exc, sqlite3.OperationalError)
                and "no such table" in str(exc).lower()
            )
            if os.path.exists(RFDB) and not is_missing_schema:
                raise
        return {"t0": t0, "t1": now, "mins": mins, "keys": [], "evts": [], "watch": []}
    keys_out = []
    for k, d in rows.items():
        if len(d) < 3 or k not in mhz_map:
            continue
        row = "".join(
            " " if m not in d else (chr(33) if d[m] is None else chr(max(33, min(126, int(d[m]) + 143))))
            for m in range(mins)
        )
        entry = {"k": k, "mhz": mhz_map[k], "label": labels.get(k, k),
                 "kind": "lte" if k.startswith("L:") else "wifi", "row": row}
        if k in ck_map:
            entry["ck"] = ck_map[k]
        keys_out.append(entry)
    for entry in keys_out:
        ek = entry["k"]
        ck = entry.get("ck")
        if ek.startswith("L:") and ck in seen_watch and ek not in seen_watch:
            seen_watch.add(ek)
            watch.append(ek)
    evts.sort(key=lambda x: x["t"])
    dedup = []
    seen_sig = {}
    for e in evts:
        sig = (e["rule"], round(e["mhz"]), e.get("k") or "")
        if sig in seen_sig and e["t"] - seen_sig[sig] < 180:
            continue
        seen_sig[sig] = e["t"]
        dedup.append(e)
    high_evts = []
    cipher_evts = []
    info_evts = []
    for e in dedup:
        tier = _field_event_tier(e["rule"])
        if tier == 0:
            high_evts.append(e)
        elif tier == 1:
            cipher_evts.append(e)
        else:
            info_evts.append(e)
    selected = []
    for bucket in (high_evts, cipher_evts, info_evts):
        rem = _FIELD_EVENT_CAP - len(selected)
        if rem <= 0:
            break
        selected.extend(bucket[-rem:])
    selected.sort(key=lambda x: x["t"])
    evts = selected
    evts_out = []
    for e in evts:
        out_e = {"t": e["t"], "mhz": e["mhz"], "rule": e["rule"], "layer": e["layer"]}
        if e.get("k"):
            out_e["k"] = e["k"]
        if e.get("detail"):
            out_e["detail"] = e["detail"]
        evts_out.append(out_e)
    return {"t0": t0, "t1": now, "mins": mins, "keys": keys_out,
            "evts": evts_out,
            "watch": watch}


FIELD_CACHE_TTL = 15.0
FIELD_WINDOW_MAX_AGE = 60.0
_FIELD_SNAPSHOT_CTX = threading.local()
_FIELD_CACHE_LOCK = threading.Lock()
_FIELD_CACHE = {
    "built_at": 0.0,
    "window_built_at": 0.0,
    "origin_mono": 0.0,
    "key": None,
    "payload_bytes": None,
    "etag": None,
    "fingerprint": None,
    "generation": 0,
    "inflight": {},
    "refreshing": {},
}


def _field_source_fingerprint(rfdb):
    return (
        _stat_sig(rfdb),
        _stat_sig(f"{rfdb}-wal"),
        _stat_sig(f"{rfdb}-shm"),
    )


def _field_only_self_wal_touch(fp_before, fp_after):
    if fp_before[0] != fp_after[0]:
        return False
    wal_before, wal_after = fp_before[1], fp_after[1]
    if wal_before != wal_after:
        if not (wal_before is None and wal_after is not None and wal_after[1] == 0):
            return False
    return True


def invalidate_field_cache():
    with _FIELD_CACHE_LOCK:
        _FIELD_CACHE["built_at"] = 0.0
        _FIELD_CACHE["window_built_at"] = 0.0
        _FIELD_CACHE["origin_mono"] = 0.0
        _FIELD_CACHE["key"] = None
        _FIELD_CACHE["payload_bytes"] = None
        _FIELD_CACHE["etag"] = None
        _FIELD_CACHE["fingerprint"] = None
        _FIELD_CACHE["generation"] += 1
        _FIELD_CACHE["inflight"].clear()
        _FIELD_CACHE["refreshing"].clear()


def _serialize_field_bundle(bundle):
    payload_bytes = json.dumps(bundle, sort_keys=True, separators=(",", ":")).encode("utf-8")
    etag = f'"{hashlib.sha256(payload_bytes).hexdigest()}"'
    return payload_bytes, etag


def _build_field_snapshot():
    prev = getattr(_FIELD_SNAPSHOT_CTX, "raise_db_errors", False)
    _FIELD_SNAPSHOT_CTX.raise_db_errors = True
    try:
        return _serialize_field_bundle(field_bundle())
    finally:
        _FIELD_SNAPSHOT_CTX.raise_db_errors = prev


def _build_field_snapshot_with_fp(cache_key):
    fp_before = _field_source_fingerprint(cache_key)
    payload_bytes, etag = _build_field_snapshot()
    fp_after = _field_source_fingerprint(cache_key)
    if _field_only_self_wal_touch(fp_before, fp_after):
        return payload_bytes, etag, fp_after
    return payload_bytes, etag, fp_before


def _execute_field_refresh(cache_key, gen, refresh_flight):
    try:
        payload_bytes, etag, fingerprint = _build_field_snapshot_with_fp(cache_key)
    except Exception:
        LOGGER.exception("Field snapshot refresh failed")
        with _FIELD_CACHE_LOCK:
            if _FIELD_CACHE["refreshing"].get(cache_key) is refresh_flight:
                del _FIELD_CACHE["refreshing"][cache_key]
        refresh_flight["event"].set()
        return None
    except BaseException:
        with _FIELD_CACHE_LOCK:
            if _FIELD_CACHE["refreshing"].get(cache_key) is refresh_flight:
                del _FIELD_CACHE["refreshing"][cache_key]
        refresh_flight["event"].set()
        raise
    result = (payload_bytes, etag)
    refresh_flight["result"] = result
    with _FIELD_CACHE_LOCK:
        if _FIELD_CACHE["refreshing"].get(cache_key) is refresh_flight:
            del _FIELD_CACHE["refreshing"][cache_key]
        if _FIELD_CACHE["generation"] == gen and RFDB == cache_key:
            now_mono = time.monotonic()
            _FIELD_CACHE["built_at"] = now_mono
            _FIELD_CACHE["origin_mono"] = now_mono
            _FIELD_CACHE["window_built_at"] = time.time()
            _FIELD_CACHE["key"] = cache_key
            _FIELD_CACHE["payload_bytes"] = payload_bytes
            _FIELD_CACHE["etag"] = etag
            _FIELD_CACHE["fingerprint"] = fingerprint
    refresh_flight["event"].set()
    return result


def _refresh_field_snapshot_bg(cache_key, gen, refresh_flight):
    _execute_field_refresh(cache_key, gen, refresh_flight)


def get_field_snapshot(if_none_match=None):
    cache_key = RFDB
    flight = None
    is_leader = False
    stale_snapshot = None
    sync_revalidate = False
    is_refresh_leader = False
    refresh_flight = None
    cached_fp = None
    cached_window_built_at = 0.0
    cached_origin_mono = 0.0
    cached_gen = None

    with _FIELD_CACHE_LOCK:
        now_mono = time.monotonic()
        if _FIELD_CACHE["payload_bytes"] is not None and _FIELD_CACHE["key"] == cache_key:
            stale_snapshot = (_FIELD_CACHE["payload_bytes"], _FIELD_CACHE["etag"])
            if (now_mono - _FIELD_CACHE["built_at"]) < FIELD_CACHE_TTL:
                return stale_snapshot
            sync_revalidate = _etag_matches(if_none_match, stale_snapshot[1])
            refresh_flight = _FIELD_CACHE["refreshing"].get(cache_key)
            if refresh_flight is None:
                refresh_flight = {
                    "event": threading.Event(),
                    "result": None,
                }
                _FIELD_CACHE["refreshing"][cache_key] = refresh_flight
                is_refresh_leader = True
                cached_fp = _FIELD_CACHE["fingerprint"]
                cached_window_built_at = _FIELD_CACHE["window_built_at"]
                cached_origin_mono = _FIELD_CACHE["origin_mono"]
                cached_gen = _FIELD_CACHE["generation"]
        else:
            flight = _FIELD_CACHE["inflight"].get(cache_key)
            if flight is None:
                flight = {
                    "event": threading.Event(),
                    "generation": _FIELD_CACHE["generation"],
                    "result": None,
                    "error": None,
                }
                _FIELD_CACHE["inflight"][cache_key] = flight
                is_leader = True

    if stale_snapshot is not None:
        if not is_refresh_leader:
            if sync_revalidate and refresh_flight is not None:
                refresh_flight["event"].wait()
                if refresh_flight["result"] is not None:
                    return refresh_flight["result"]
            return stale_snapshot

        handed_to_bg = False
        try:
            current_fp = _field_source_fingerprint(cache_key)
            window_expired = (
                abs(time.time() - cached_window_built_at) >= FIELD_WINDOW_MAX_AGE
                or (time.monotonic() - cached_origin_mono) >= FIELD_WINDOW_MAX_AGE
            )
            if not window_expired and cached_fp is not None and current_fp == cached_fp:
                with _FIELD_CACHE_LOCK:
                    if _FIELD_CACHE["refreshing"].get(cache_key) is refresh_flight:
                        del _FIELD_CACHE["refreshing"][cache_key]
                    if (
                        _FIELD_CACHE["generation"] == cached_gen
                        and _FIELD_CACHE["key"] == cache_key
                        and _FIELD_CACHE["fingerprint"] == current_fp
                    ):
                        _FIELD_CACHE["built_at"] = time.monotonic()
                refresh_flight["result"] = stale_snapshot
                refresh_flight["event"].set()
                return stale_snapshot

            if sync_revalidate:
                refreshed = _execute_field_refresh(cache_key, cached_gen, refresh_flight)
                if refreshed is not None:
                    return refreshed
                return stale_snapshot

            try:
                t = threading.Thread(
                    target=_refresh_field_snapshot_bg,
                    args=(cache_key, cached_gen, refresh_flight),
                    daemon=True,
                    name="field-snapshot-refresh",
                )
                t.start()
                handed_to_bg = True
            except Exception:
                with _FIELD_CACHE_LOCK:
                    if _FIELD_CACHE["refreshing"].get(cache_key) is refresh_flight:
                        del _FIELD_CACHE["refreshing"][cache_key]
                refresh_flight["event"].set()
            return stale_snapshot
        except BaseException:
            if not handed_to_bg:
                with _FIELD_CACHE_LOCK:
                    if _FIELD_CACHE["refreshing"].get(cache_key) is refresh_flight:
                        del _FIELD_CACHE["refreshing"][cache_key]
                refresh_flight["event"].set()
            raise

    if not is_leader:
        flight["event"].wait()
        if flight["error"] is not None:
            raise flight["error"]
        return flight["result"]

    try:
        payload_bytes, etag, fingerprint = _build_field_snapshot_with_fp(cache_key)
        result = (payload_bytes, etag)
        flight["result"] = result
        with _FIELD_CACHE_LOCK:
            if _FIELD_CACHE["generation"] == flight["generation"] and RFDB == cache_key:
                now_mono = time.monotonic()
                _FIELD_CACHE["built_at"] = now_mono
                _FIELD_CACHE["origin_mono"] = now_mono
                _FIELD_CACHE["window_built_at"] = time.time()
                _FIELD_CACHE["key"] = cache_key
                _FIELD_CACHE["payload_bytes"] = payload_bytes
                _FIELD_CACHE["etag"] = etag
                _FIELD_CACHE["fingerprint"] = fingerprint
            if _FIELD_CACHE["inflight"].get(cache_key) is flight:
                del _FIELD_CACHE["inflight"][cache_key]
        return result
    except BaseException as exc:
        flight["error"] = exc
        with _FIELD_CACHE_LOCK:
            if _FIELD_CACHE["inflight"].get(cache_key) is flight:
                del _FIELD_CACHE["inflight"][cache_key]
        raise
    finally:
        flight["event"].set()


GRAPH_SNAPSHOT_MAX_AGE = FIELD_WINDOW_MAX_AGE
GRAPH_SNAPSHOT_CACHE_LIMITS = {
    "contact": 64,
    "hists": 16,
    "hist": 16,
    "insights": 4,
    "meta": 4,
}


def _serialize_json_snapshot(payload_obj):
    payload_bytes = json.dumps(payload_obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    etag = f'"{hashlib.sha256(payload_bytes).hexdigest()}"'
    return payload_bytes, etag


def _graph_db_fingerprint(rfdb):
    fp = _field_source_fingerprint(rfdb)
    db_sig, wal_sig = fp[0], fp[1]
    if wal_sig is not None and wal_sig[1] == 0:
        wal_sig = None
    return (db_sig, wal_sig)


class _GraphSnapshotCache:
    """Thread-safe bounded LRU snapshot cache keyed by endpoint and normalized query parameters."""

    def __init__(self, limits=None, max_age=GRAPH_SNAPSHOT_MAX_AGE):
        self._limits = dict(limits or GRAPH_SNAPSHOT_CACHE_LIMITS)
        self._max_age = float(max_age)
        self._lock = threading.Lock()
        self._entries = {ep: OrderedDict() for ep in self._limits}
        self._inflight = {ep: {} for ep in self._limits}
        self._generations = {ep: 0 for ep in self._limits}

    def _ensure_endpoint_locked(self, endpoint):
        if endpoint not in self._entries:
            self._entries[endpoint] = OrderedDict()
            self._inflight[endpoint] = {}
            self._generations[endpoint] = 0
            self._limits.setdefault(endpoint, 16)

    def invalidate(self, endpoints=None):
        with self._lock:
            targets = list(self._entries.keys()) if endpoints is None else list(endpoints)
            for ep in targets:
                self._ensure_endpoint_locked(ep)
                self._entries[ep].clear()
                self._generations[ep] += 1
                self._inflight[ep].clear()

    def stats(self, endpoint=None):
        with self._lock:
            if endpoint is not None:
                return len(self._entries.get(endpoint, ()))
            return {ep: len(od) for ep, od in self._entries.items()}

    def get_or_build(self, endpoint, key, builder, rfdb=None, max_age=None):
        db_path = RFDB if rfdb is None else rfdb
        window_max = self._max_age if max_age is None else float(max_age)
        current_fp = _graph_db_fingerprint(db_path)
        now_wall = time.time()
        now_mono = time.monotonic()

        flight = None
        is_leader = False
        with self._lock:
            self._ensure_endpoint_locked(endpoint)
            ep_entries = self._entries[endpoint]
            entry = ep_entries.get(key)
            if entry is not None:
                window_expired = (
                    abs(now_wall - entry["window_built_at"]) >= window_max
                    or (now_mono - entry["origin_mono"]) >= window_max
                )
                if not window_expired and entry["fingerprint"] == current_fp:
                    ep_entries.move_to_end(key)
                    return entry["payload_bytes"], entry["etag"]
                del ep_entries[key]

            ep_inflight = self._inflight[endpoint]
            flight = ep_inflight.get(key)
            if flight is None:
                flight = {
                    "event": threading.Event(),
                    "generation": self._generations[endpoint],
                    "result": None,
                    "error": None,
                }
                ep_inflight[key] = flight
                is_leader = True

        if not is_leader:
            flight["event"].wait()
            if flight["error"] is not None:
                raise flight["error"]
            return flight["result"]

        try:
            fp_before_raw = _field_source_fingerprint(db_path)
            payload_bytes, etag = _serialize_json_snapshot(builder())
            fp_after_raw = _field_source_fingerprint(db_path)
            if _field_only_self_wal_touch(fp_before_raw, fp_after_raw):
                stored_fp = _graph_db_fingerprint(db_path)
            else:
                db_sig, wal_sig = fp_before_raw[0], fp_before_raw[1]
                if wal_sig is not None and wal_sig[1] == 0:
                    wal_sig = None
                stored_fp = (db_sig, wal_sig)
            result = (payload_bytes, etag)
            flight["result"] = result
            with self._lock:
                self._ensure_endpoint_locked(endpoint)
                if self._generations[endpoint] == flight["generation"] and (rfdb is not None or RFDB == db_path):
                    ep_entries = self._entries[endpoint]
                    ep_entries[key] = {
                        "payload_bytes": payload_bytes,
                        "etag": etag,
                        "fingerprint": stored_fp,
                        "origin_mono": time.monotonic(),
                        "window_built_at": time.time(),
                    }
                    ep_entries.move_to_end(key)
                    limit = self._limits.get(endpoint, 16)
                    while len(ep_entries) > limit:
                        ep_entries.popitem(last=False)
                if self._inflight[endpoint].get(key) is flight:
                    del self._inflight[endpoint][key]
            return result
        except BaseException as exc:
            flight["error"] = exc
            with self._lock:
                if self._inflight.get(endpoint, {}).get(key) is flight:
                    del self._inflight[endpoint][key]
            raise
        finally:
            flight["event"].set()


_GRAPH_SNAPSHOT_CACHE = _GraphSnapshotCache()


HISTS_CACHE_TTL_SHORT = 20.0
HISTS_CACHE_TTL_LONG = 60.0
HISTS_CACHE_MAX_ENTRIES = 16
HISTS_WINDOW_MAX_AGE = FIELD_WINDOW_MAX_AGE
_HISTS_CACHE_LOCK = threading.Lock()
_HISTS_CACHE = {
    "entries": OrderedDict(),
    "inflight": {},
    "refreshing": {},
    "generation": 0,
}


def _hists_cache_ttl(mins):
    return HISTS_CACHE_TTL_SHORT if mins <= HISTS_FULL_RES_MINS else HISTS_CACHE_TTL_LONG


def invalidate_hists_cache():
    with _HISTS_CACHE_LOCK:
        _HISTS_CACHE["entries"].clear()
        _HISTS_CACHE["inflight"].clear()
        _HISTS_CACHE["refreshing"].clear()
        _HISTS_CACHE["generation"] += 1


def _build_hists_snapshot(mins, node_id=None):
    with contextlib.closing(s2_db()) as c:
        payload_obj = query_hists(c, mins, node_id=node_id)
    return _serialize_json_snapshot(payload_obj)


def _build_hists_snapshot_with_fp(db_path, mins, node_id=None):
    fp_before_raw = _field_source_fingerprint(db_path)
    payload_bytes, etag = _build_hists_snapshot(mins, node_id=node_id)
    fp_after_raw = _field_source_fingerprint(db_path)
    if _field_only_self_wal_touch(fp_before_raw, fp_after_raw):
        stored_fp = _graph_db_fingerprint(db_path)
    else:
        db_sig, wal_sig = fp_before_raw[0], fp_before_raw[1]
        if wal_sig is not None and wal_sig[1] == 0:
            wal_sig = None
        stored_fp = (db_sig, wal_sig)
    return payload_bytes, etag, stored_fp


def _store_hists_entry_locked(cache_key, payload_bytes, etag, fingerprint):
    now_mono = time.monotonic()
    entries = _HISTS_CACHE["entries"]
    entries[cache_key] = {
        "payload_bytes": payload_bytes,
        "etag": etag,
        "fingerprint": fingerprint,
        "built_at": now_mono,
        "origin_mono": now_mono,
        "window_built_at": time.time(),
    }
    entries.move_to_end(cache_key)
    while len(entries) > HISTS_CACHE_MAX_ENTRIES:
        entries.popitem(last=False)


def _execute_hists_refresh(cache_key, db_path, mins, node_id, gen, refresh_flight):
    try:
        payload_bytes, etag, fingerprint = _build_hists_snapshot_with_fp(
            db_path, mins, node_id=node_id
        )
    except Exception:
        LOGGER.exception("Background hists snapshot refresh failed")
        with _HISTS_CACHE_LOCK:
            if _HISTS_CACHE["refreshing"].get(cache_key) is refresh_flight:
                del _HISTS_CACHE["refreshing"][cache_key]
        refresh_flight["event"].set()
        return None
    except BaseException:
        with _HISTS_CACHE_LOCK:
            if _HISTS_CACHE["refreshing"].get(cache_key) is refresh_flight:
                del _HISTS_CACHE["refreshing"][cache_key]
        refresh_flight["event"].set()
        raise
    result = (payload_bytes, etag)
    refresh_flight["result"] = result
    with _HISTS_CACHE_LOCK:
        if _HISTS_CACHE["refreshing"].get(cache_key) is refresh_flight:
            del _HISTS_CACHE["refreshing"][cache_key]
        if _HISTS_CACHE["generation"] == gen and RFDB == db_path:
            _store_hists_entry_locked(cache_key, payload_bytes, etag, fingerprint)
    refresh_flight["event"].set()
    return result


def _refresh_hists_snapshot_bg(cache_key, db_path, mins, node_id, gen, refresh_flight):
    _execute_hists_refresh(cache_key, db_path, mins, node_id, gen, refresh_flight)


def get_hists_snapshot(mins=40, node_id=None, if_none_match=None):
    """Return cached compact JSON bytes and ETag for /api/hists using TTL + background SWR."""
    norm_mins = max(HISTS_FULL_RES_MINS, min(1440, int(mins)))
    ttl = _hists_cache_ttl(norm_mins)
    db_path = RFDB
    cache_key = (db_path, norm_mins, node_id)

    flight = None
    is_leader = False
    stale_snapshot = None
    sync_revalidate = False
    is_refresh_leader = False
    refresh_flight = None
    cached_fp = None
    cached_window_built_at = 0.0
    cached_origin_mono = 0.0
    cached_gen = None
    cached_fresh = False

    with _HISTS_CACHE_LOCK:
        now_mono = time.monotonic()
        entries = _HISTS_CACHE["entries"]
        entry = entries.get(cache_key)
        if entry is not None:
            entries.move_to_end(cache_key)
            stale_snapshot = (entry["payload_bytes"], entry["etag"])
            cached_fresh = (now_mono - entry["built_at"]) < ttl
            sync_revalidate = _etag_matches(if_none_match, entry["etag"])
            if cached_fresh and not sync_revalidate:
                return stale_snapshot
            refresh_flight = _HISTS_CACHE["refreshing"].get(cache_key)
            if refresh_flight is None:
                refresh_flight = {
                    "event": threading.Event(),
                    "result": None,
                }
                _HISTS_CACHE["refreshing"][cache_key] = refresh_flight
                is_refresh_leader = True
                cached_fp = entry["fingerprint"]
                cached_window_built_at = entry["window_built_at"]
                cached_origin_mono = entry["origin_mono"]
                cached_gen = _HISTS_CACHE["generation"]
        else:
            flight = _HISTS_CACHE["inflight"].get(cache_key)
            if flight is None:
                flight = {
                    "event": threading.Event(),
                    "generation": _HISTS_CACHE["generation"],
                    "result": None,
                    "error": None,
                }
                _HISTS_CACHE["inflight"][cache_key] = flight
                is_leader = True

    if stale_snapshot is not None:
        if not is_refresh_leader:
            if sync_revalidate and refresh_flight is not None:
                refresh_flight["event"].wait()
                if refresh_flight["result"] is not None:
                    return refresh_flight["result"]
            return stale_snapshot

        handed_to_bg = False
        try:
            current_fp = _graph_db_fingerprint(db_path)
            window_max = max(ttl, HISTS_WINDOW_MAX_AGE)
            window_expired = (
                abs(time.time() - cached_window_built_at) >= window_max
                or (time.monotonic() - cached_origin_mono) >= window_max
            )
            if (cached_fresh and current_fp == cached_fp) or (
                not window_expired and cached_fp is not None and current_fp == cached_fp
            ):
                with _HISTS_CACHE_LOCK:
                    if _HISTS_CACHE["refreshing"].get(cache_key) is refresh_flight:
                        del _HISTS_CACHE["refreshing"][cache_key]
                    cur_entry = _HISTS_CACHE["entries"].get(cache_key)
                    if (
                        not cached_fresh
                        and cur_entry is not None
                        and _HISTS_CACHE["generation"] == cached_gen
                        and cur_entry["fingerprint"] == current_fp
                    ):
                        cur_entry["built_at"] = time.monotonic()
                refresh_flight["result"] = stale_snapshot
                refresh_flight["event"].set()
                return stale_snapshot

            if sync_revalidate:
                refreshed = _execute_hists_refresh(
                    cache_key, db_path, norm_mins, node_id, cached_gen, refresh_flight
                )
                if refreshed is not None:
                    return refreshed
                return stale_snapshot

            try:
                t = threading.Thread(
                    target=_refresh_hists_snapshot_bg,
                    args=(cache_key, db_path, norm_mins, node_id, cached_gen, refresh_flight),
                    daemon=True,
                    name="hists-snapshot-refresh",
                )
                t.start()
                handed_to_bg = True
            except Exception:
                with _HISTS_CACHE_LOCK:
                    if _HISTS_CACHE["refreshing"].get(cache_key) is refresh_flight:
                        del _HISTS_CACHE["refreshing"][cache_key]
                refresh_flight["event"].set()
            return stale_snapshot
        except BaseException:
            if not handed_to_bg:
                with _HISTS_CACHE_LOCK:
                    if _HISTS_CACHE["refreshing"].get(cache_key) is refresh_flight:
                        del _HISTS_CACHE["refreshing"][cache_key]
                refresh_flight["event"].set()
            raise

    if not is_leader:
        flight["event"].wait()
        if flight["error"] is not None:
            raise flight["error"]
        return flight["result"]

    try:
        payload_bytes, etag, fingerprint = _build_hists_snapshot_with_fp(
            db_path, norm_mins, node_id=node_id
        )
        result = (payload_bytes, etag)
        flight["result"] = result
        with _HISTS_CACHE_LOCK:
            if _HISTS_CACHE["generation"] == flight["generation"] and RFDB == db_path:
                _store_hists_entry_locked(cache_key, payload_bytes, etag, fingerprint)
            if _HISTS_CACHE["inflight"].get(cache_key) is flight:
                del _HISTS_CACHE["inflight"][cache_key]
        return result
    except BaseException as exc:
        flight["error"] = exc
        with _HISTS_CACHE_LOCK:
            if _HISTS_CACHE["inflight"].get(cache_key) is flight:
                del _HISTS_CACHE["inflight"][cache_key]
        raise
    finally:
        flight["event"].set()


def invalidate_graph_snapshot_cache(endpoints=None):
    _GRAPH_SNAPSHOT_CACHE.invalidate(endpoints=endpoints)
    if endpoints is None or "hists" in endpoints:
        invalidate_hists_cache()


def get_graph_snapshot(endpoint, key, builder, rfdb=None, max_age=None):
    return _GRAPH_SNAPSHOT_CACHE.get_or_build(endpoint, key, builder, rfdb=rfdb, max_age=max_age)


# --- BEGIN READ-ONLY /api/rfmap STATUS ---
RFMAP_OUT_DIR = None
RFMAP_MAX_STALE_S = 30.0
RFMAP_FUTURE_SKEW_S = 5.0
RFMAP_CACHE_TTL_S = 5.0
RFMAP_MAX_STATE_BYTES = 512 * 1024

_RFMAP_DEFAULT_ROOMS = (
    ("closet", "Closet"),
    ("bathroom", "Bathroom"),
    ("kitchen", "Kitchen"),
    ("dining_room", "Dining Room"),
    ("hallway", "Hallway"),
    ("bedroom", "Bedroom"),
    ("living_room", "Living Room"),
    ("patio", "Enclosed Patio"),
)

_RFMAP_CACHE_LOCK = threading.Lock()
_RFMAP_CACHE = {
    "key": None,
    "built_at": 0.0,
    "gate_report": None,
    "state_raw": None,
    "state_err": None,
}


def invalidate_rfmap_cache():
    with _RFMAP_CACHE_LOCK:
        _RFMAP_CACHE["key"] = None
        _RFMAP_CACHE["built_at"] = 0.0
        _RFMAP_CACHE["gate_report"] = None
        _RFMAP_CACHE["state_raw"] = None
        _RFMAP_CACHE["state_err"] = None


def _rfmap_import_modules():
    """Import rfmap gates and floorplan modules offline using stdlib-only paths."""
    repo_root = os.path.dirname(DECK_DIR)
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from deck.lab.rfmap import gates as rfmap_gates
    from deck.lab.rfmap import floorplan as rfmap_floorplan
    return rfmap_gates, rfmap_floorplan


def _rfmap_resolve_out_dir():
    from pathlib import Path
    if RFMAP_OUT_DIR is not None:
        return Path(RFMAP_OUT_DIR)
    env_root = os.environ.get("DECK_LAB_RUNTIME_ROOT", "").strip()
    if env_root:
        return Path(env_root) / "rfmap"
    return Path("/data/local/lab/rfmap")


def _rfmap_stat_sig(path):
    try:
        st = os.lstat(str(path))
        return (st.st_mode, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _rfmap_read_state_file(path):
    """Read and parse occupancy_state.json safely (non-symlink, bounded bytes)."""
    try:
        st = os.lstat(str(path))
    except FileNotFoundError:
        return None, "MISSING"
    except OSError:
        return None, "UNREADABLE"
    import stat as _stat
    if not _stat.S_ISREG(st.st_mode) or st.st_size > RFMAP_MAX_STATE_BYTES:
        return None, "UNREADABLE"
    try:
        with open(str(path), "rb") as fh:
            raw = fh.read(RFMAP_MAX_STATE_BYTES + 1)
        if len(raw) > RFMAP_MAX_STATE_BYTES:
            return None, "UNREADABLE"
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:
        return None, "MALFORMED"
    if not isinstance(parsed, dict):
        return None, "MALFORMED"
    return parsed, None


def _rfmap_finite_float(value):
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    return v if math.isfinite(v) else None


def _rfmap_standby_rooms(canonical_rooms, reason):
    out = []
    for rid, name in canonical_rooms:
        out.append(
            {
                "room_id": rid,
                "name": name,
                "state": "STANDBY",
                "reason": reason,
                "probability": None,
                "volume_confidence": None,
            }
        )
    return out


def get_rfmap_snapshot(now=None, out_dir=None, max_stale_s=None):
    """Return normalized, zero-mock read-only RFMap gate and occupancy snapshot.

    Uses mtime + TTL caching so HTTP worker threads never block or blow the
    350 MB combined RSS budget. Strictly enforces STANDBY with null room
    probabilities and 3D volume confidences whenever uncalibrated, stale,
    malformed, or Gate 4 is blocked.
    """
    ts_now = time.time() if now is None else float(now)
    stale_limit = RFMAP_MAX_STALE_S if max_stale_s is None else float(max_stale_s)
    from pathlib import Path
    resolved_dir = Path(out_dir) if out_dir is not None else _rfmap_resolve_out_dir()
    cal_path = resolved_dir / "room_calibration.json"
    state_path = resolved_dir / "occupancy_state.json"
    soak_path = resolved_dir / "latest_soak.json"

    sig = (
        str(resolved_dir),
        _rfmap_stat_sig(cal_path),
        _rfmap_stat_sig(state_path),
        _rfmap_stat_sig(soak_path),
    )

    canonical_rooms = _RFMAP_DEFAULT_ROOMS
    gate_report = None
    state_raw = None
    state_err = None

    with _RFMAP_CACHE_LOCK:
        cache_hit = (
            _RFMAP_CACHE["key"] == sig
            and _RFMAP_CACHE["gate_report"] is not None
            and abs(ts_now - _RFMAP_CACHE["built_at"]) < RFMAP_CACHE_TTL_S
        )
        if cache_hit:
            gate_report = _RFMAP_CACHE["gate_report"]
            state_raw = _RFMAP_CACHE["state_raw"]
            state_err = _RFMAP_CACHE["state_err"]

    if gate_report is None:
        state_raw, state_err = _rfmap_read_state_file(state_path)
        try:
            rfmap_gates, rfmap_floorplan = _rfmap_import_modules()
            canonical_rooms = tuple(
                (str(r["id"]), str(r["name"]))
                for r in rfmap_floorplan.DEFAULT_AMAP_ROOMS
            )
            gate_report = rfmap_gates.evaluate_all_gates(
                resolved_dir,
                now=ts_now,
                max_state_age_s=stale_limit,
            )
        except Exception:
            LOGGER.exception("rfmap gate evaluation failed; falling back to STANDBY")
            gate_report = {
                "graduation_ready": False,
                "gates": [
                    {"gate": 1, "name": "offline_model_standby_and_isolation", "status": "FAIL", "reason": "gate evaluator unavailable"},
                    {"gate": 2, "name": "on_device_calibration_and_zero_mock", "status": "PENDING", "reason": "unavailable", "calibrated_rooms": 0},
                    {"gate": 3, "name": "soak_20m_rss_under_350mb", "status": "PENDING", "reason": "unavailable"},
                    {"gate": 4, "name": "production_promotion", "status": "BLOCKED", "reason": "blocked until Gates 1, 2, and 3 all PASS"},
                ],
            }
        with _RFMAP_CACHE_LOCK:
            _RFMAP_CACHE["key"] = sig
            _RFMAP_CACHE["built_at"] = ts_now
            _RFMAP_CACHE["gate_report"] = gate_report
            _RFMAP_CACHE["state_raw"] = state_raw
            _RFMAP_CACHE["state_err"] = state_err

    graduation_ready = bool(gate_report.get("graduation_ready", False))
    raw_gates = gate_report.get("gates") if isinstance(gate_report.get("gates"), list) else []
    gates_out = []
    calibrated_rooms = 0
    for g in raw_gates:
        if not isinstance(g, dict):
            continue
        g_num = g.get("gate")
        entry = {
            "gate": g_num,
            "name": str(g.get("name", "")),
            "status": str(g.get("status", "PENDING")),
            "reason": str(g.get("reason", "")),
        }
        if g_num == 2:
            cal_val = g.get("calibrated_rooms", 0)
            if isinstance(cal_val, int) and not isinstance(cal_val, bool):
                calibrated_rooms = max(0, min(len(canonical_rooms), cal_val))
            entry["calibrated_rooms"] = calibrated_rooms
        gates_out.append(entry)

    sample_age_s = None
    sample_ts = None
    if isinstance(state_raw, dict):
        sample_ts = _rfmap_finite_float(state_raw.get("sample_ts"))
        if sample_ts is not None:
            age = ts_now - sample_ts
            if age >= -RFMAP_FUTURE_SKEW_S:
                sample_age_s = round(max(0.0, age), 2)

    is_stale = (
        sample_ts is None
        or (ts_now - sample_ts) > stale_limit
        or (ts_now - sample_ts) < -RFMAP_FUTURE_SKEW_S
    )

    if state_err == "MISSING":
        reason = "UNCALIBRATED" if calibrated_rooms == 0 else ("GATE_BLOCKED" if not graduation_ready else "NO_RF_INPUT")
        return {
            "ok": True,
            "ts": round(ts_now, 3),
            "overall_state": "STANDBY",
            "reason": reason,
            "graduation_ready": graduation_ready,
            "calibrated_rooms": calibrated_rooms,
            "total_rooms": len(canonical_rooms),
            "sample_age_s": None,
            "active_room": None,
            "gates": gates_out,
            "rooms": _rfmap_standby_rooms(canonical_rooms, "UNCALIBRATED" if calibrated_rooms == 0 else reason),
        }

    if state_err is not None or not isinstance(state_raw, dict):
        return {
            "ok": True,
            "ts": round(ts_now, 3),
            "overall_state": "STANDBY",
            "reason": "MALFORMED_STATE",
            "graduation_ready": graduation_ready,
            "calibrated_rooms": calibrated_rooms,
            "total_rooms": len(canonical_rooms),
            "sample_age_s": None,
            "active_room": None,
            "gates": gates_out,
            "rooms": _rfmap_standby_rooms(canonical_rooms, "MALFORMED_STATE"),
        }

    if is_stale:
        return {
            "ok": True,
            "ts": round(ts_now, 3),
            "overall_state": "STANDBY",
            "reason": "STALE_RF_INPUT",
            "graduation_ready": graduation_ready,
            "calibrated_rooms": calibrated_rooms,
            "total_rooms": len(canonical_rooms),
            "sample_age_s": sample_age_s,
            "active_room": None,
            "gates": gates_out,
            "rooms": _rfmap_standby_rooms(canonical_rooms, "STALE_RF_INPUT"),
        }

    if not graduation_ready:
        reason = "UNCALIBRATED" if calibrated_rooms == 0 else "GATE_BLOCKED"
        return {
            "ok": True,
            "ts": round(ts_now, 3),
            "overall_state": "STANDBY",
            "reason": reason,
            "graduation_ready": False,
            "calibrated_rooms": calibrated_rooms,
            "total_rooms": len(canonical_rooms),
            "sample_age_s": sample_age_s,
            "active_room": None,
            "gates": gates_out,
            "rooms": _rfmap_standby_rooms(canonical_rooms, reason),
        }

    raw_rooms = state_raw.get("rooms")
    by_id = {}
    if isinstance(raw_rooms, list):
        for item in raw_rooms:
            if isinstance(item, dict) and isinstance(item.get("room_id"), str):
                by_id[item["room_id"]] = item

    rooms_out = []
    occupied_best_id = None
    occupied_best_prob = -1.0
    any_quiet = False

    for rid, name in canonical_rooms:
        src = by_id.get(rid)
        if not isinstance(src, dict):
            rooms_out.append(
                {
                    "room_id": rid,
                    "name": name,
                    "state": "STANDBY",
                    "reason": "UNCALIBRATED",
                    "probability": None,
                    "volume_confidence": None,
                }
            )
            continue
        r_state = src.get("state")
        r_prob = _rfmap_finite_float(src.get("probability"))
        r_vc = _rfmap_finite_float(src.get("volume_confidence"))
        if (
            r_state in ("OCCUPIED", "QUIET")
            and r_prob is not None
            and 0.0 <= r_prob <= 1.0
        ):
            safe_vc = round(r_vc, 4) if (r_vc is not None and 0.0 <= r_vc <= 1.0) else None
            safe_prob = round(r_prob, 4)
            rooms_out.append(
                {
                    "room_id": rid,
                    "name": name,
                    "state": r_state,
                    "reason": str(src.get("reason") or "OK"),
                    "probability": safe_prob,
                    "volume_confidence": safe_vc,
                }
            )
            if r_state == "OCCUPIED":
                if safe_prob > occupied_best_prob:
                    occupied_best_prob = safe_prob
                    occupied_best_id = rid
            else:
                any_quiet = True
        else:
            r_reason = str(src.get("reason") or "UNCALIBRATED")
            rooms_out.append(
                {
                    "room_id": rid,
                    "name": name,
                    "state": "STANDBY",
                    "reason": r_reason,
                    "probability": None,
                    "volume_confidence": None,
                }
            )

    if occupied_best_id is not None:
        overall_state = "OCCUPIED"
        overall_reason = "OK"
        active_room = occupied_best_id
    elif any_quiet:
        overall_state = "QUIET"
        overall_reason = "OK"
        active_room = None
    else:
        overall_state = "STANDBY"
        overall_reason = str(state_raw.get("reason") or "UNCALIBRATED")
        active_room = None

    return {
        "ok": True,
        "ts": round(ts_now, 3),
        "overall_state": overall_state,
        "reason": overall_reason,
        "graduation_ready": True,
        "calibrated_rooms": calibrated_rooms,
        "total_rooms": len(canonical_rooms),
        "sample_age_s": sample_age_s,
        "active_room": active_room,
        "gates": gates_out,
        "rooms": rooms_out,
    }
# --- END READ-ONLY /api/rfmap STATUS ---


CONTROL_IP_TOS = 0x10  # IPTOS_LOWDELAY for control-plane HTB class 1:10
BULK_IP_TOS = 0x00     # Default TOS for bulk export/ring HTB class 1:20


def _set_socket_tos(sock, tos):
    """Apply IP_TOS on an IPv4 socket; return True on success."""
    if sock is None:
        return False
    try:
        if getattr(sock, "family", None) == socket.AF_INET:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, int(tos))
            return True
    except (OSError, AttributeError):
        return False
    return False


def _route_response_tos(path_only):
    """Return IP_TOS value to apply to response sockets for control/bulk routes."""
    if path_only in ("/api/meta", "/api/health"):
        return CONTROL_IP_TOS
    if (
        path_only.startswith("/api/export/")
        or path_only.startswith("/api/exportfile")
        or path_only.startswith("/ring/")
    ):
        return BULK_IP_TOS
    return None


class H(BaseHTTPRequestHandler):
    timeout = DEFAULT_REQUEST_TIMEOUT

    def setup(self):
        if self.timeout == DEFAULT_REQUEST_TIMEOUT or "DECK_HTTP_TIMEOUT" in os.environ:
            self.timeout = get_request_timeout()
        super().setup()

    def _apply_response_tos(self, path_only):
        tos = _route_response_tos(path_only)
        if tos is not None:
            return _set_socket_tos(getattr(self, "connection", None), tos)
        return False

    def _is_ha_authorized(self, authed_tok=None):
        if self._client_is_loopback():
            return True
        expected = os.environ.get("DECK_KIOSK_TOKEN", "").strip()
        if expected:
            presented = (self.headers.get("X-Deck-Kiosk-Token") or "").strip()
            return bool(presented and hmac.compare_digest(presented, expected))
        if authed_tok is not None:
            return bool(verify_auth_token(authed_tok))
        return bool(self._extract_auth_token(allow_query_token=False))

    def _client_is_loopback(self):
        try:
            return is_loopback_host(self.client_address[0])
        except Exception:
            return False

    def _allowed_hostnames(self):
        allowed = set()
        try:
            local_ip = self.connection.getsockname()[0]
            if local_ip.startswith("::ffff:"):
                local_ip = local_ip[7:]
            allowed.add(local_ip.lower())
            if is_loopback_host(local_ip):
                allowed.update(("127.0.0.1", "localhost", "::1"))
        except Exception:
            allowed.update(("127.0.0.1", "localhost", "::1"))
        try:
            srv_host = self.server.server_address[0]
            if srv_host and srv_host not in ("0.0.0.0", "::"):
                allowed.add(srv_host.lower())
            if is_loopback_host(srv_host):
                allowed.update(("127.0.0.1", "localhost", "::1"))
        except Exception:
            pass
        extra = os.environ.get("DECK_ALLOWED_HOSTS", "")
        for item in extra.split(","):
            item = item.strip().lower()
            if item:
                allowed.add(item)
        return allowed

    def _parse_host_header(self, host_hdr):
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

    def _check_host(self):
        host_hdr = self.headers.get("Host")
        hostname, port = self._parse_host_header(host_hdr)
        if not hostname:
            self._send(403, json.dumps({"ok": False, "err": "forbidden host"}))
            return False
        try:
            srv_port = self.server.server_address[1]
        except Exception:
            srv_port = DEFAULT_PORT
        if port is not None and port != srv_port:
            self._send(403, json.dumps({"ok": False, "err": "forbidden host"}))
            return False
        if hostname not in self._allowed_hostnames():
            self._send(403, json.dumps({"ok": False, "err": "forbidden host"}))
            return False
        return True

    def _check_origin_and_host(self):
        if not self._check_host():
            return False
        sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_site == "cross-site":
            self._send(403, json.dumps({"ok": False, "err": "forbidden origin"}))
            return False
        origin = self.headers.get("Origin")
        if origin is not None:
            o = origin.strip()
            if not o or o.lower() == "null":
                self._send(403, json.dumps({"ok": False, "err": "forbidden origin"}))
                return False
            parsed = urlparse(o)
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            if parsed.scheme.lower() not in ("http", "https") or parsed.netloc.lower() != host_hdr:
                self._send(403, json.dumps({"ok": False, "err": "forbidden origin"}))
                return False
        return True

    def _extract_candidate_tokens(self, allow_query_token=False):
        candidates = []
        auth = self.headers.get("Authorization") or ""
        if auth.lower().startswith("bearer "):
            tok = auth[7:].strip()
            if tok:
                candidates.append(tok)
        hdr_tok = (self.headers.get("X-Deck-Token") or "").strip()
        if hdr_tok:
            candidates.append(hdr_tok)
        cookie_hdr = self.headers.get("Cookie")
        if cookie_hdr:
            try:
                c = SimpleCookie()
                c.load(cookie_hdr)
                morsel = c.get("deck_token")
                if morsel and morsel.value.strip():
                    candidates.append(morsel.value.strip())
            except Exception:
                pass
        if allow_query_token:
            q = parse_qs(urlparse(self.path).query)
            for qk in ("deck_token", "token"):
                vals = q.get(qk)
                if vals and vals[0].strip():
                    candidates.append(vals[0].strip())
        return candidates

    def _extract_auth_token(self, allow_query_token=False):
        for tok in self._extract_candidate_tokens(allow_query_token=allow_query_token):
            if verify_auth_token(tok):
                return tok
        return None

    def _require_fleet_ingest_auth(self):
        for tok in self._extract_candidate_tokens(allow_query_token=False):
            ok, bound_node_id = verify_fleet_ingest_token(tok)
            if ok:
                return tok, bound_node_id
        self._send(
            401,
            json.dumps({"ok": False, "err": "unauthorized"}),
            extra_headers={"WWW-Authenticate": 'Bearer realm="ghost-deck"'},
        )
        return None, None

    def _require_auth(self, allow_query_token=False):
        tok = self._extract_auth_token(allow_query_token=allow_query_token)
        if tok:
            return tok
        self._send(
            401,
            json.dumps({"ok": False, "err": "unauthorized"}),
            extra_headers={"WWW-Authenticate": 'Bearer realm="ghost-deck"'},
        )
        return None

    @staticmethod
    def _is_protected_path(path_only):
        return (
            path_only.startswith("/api/")
            or path_only == "/ws"
            or path_only.startswith("/ring/")
            or path_only == "/map"
            or path_only.startswith("/map/")
            or path_only.startswith("/ham/")
        )
    def ha_proxy(self, body=None, authed_tok=None):
        """Same-origin bridge: /ham/<ha-path> -> HA REST (no CORS from the WebView)."""
        if not self._is_ha_authorized(authed_tok=authed_tok):
            self._send(403, json.dumps({"ok": False, "err": "forbidden"}))
            return
        upstream_path, is_map_scope, err_status, err_msg = _validate_ha_proxy_request(
            self.command, self.path
        )
        if err_status is not None:
            self._send(err_status, json.dumps({"ok": False, "err": err_msg}))
            return
        tok = _read_ha_token()
        if not tok:
            self._send(
                503,
                json.dumps({
                    "ok": False,
                    "reason": "ha_token_missing",
                    "err": "Home Assistant token unavailable",
                }),
            )
            return
        url = HA_URL + upstream_path
        # Always inject the server-side Home Assistant bearer token; never forward client Authorization headers
        hdrs = {"Authorization": f"Bearer {tok}"}
        if self.headers.get("Content-Type"): hdrs["Content-Type"] = self.headers["Content-Type"]
        req = urllib.request.Request(url, data=body, headers=hdrs, method=self.command)
        try:
            with _HA_PROXY_OPENER.open(req, timeout=10) as r:
                if 300 <= r.status < 400:
                    self._send(
                        502,
                        json.dumps({
                            "ok": False,
                            "reason": "ha_http_error",
                            "err": "upstream redirect blocked",
                            "upstream_status": r.status,
                        }),
                    )
                    return
                raw = _read_bounded(r, HA_PROXY_MAX_BYTES)
                ctype = r.headers.get("Content-Type", "application/json")
                if is_map_scope and r.status == 200:
                    try:
                        data = json.loads(raw.decode("utf-8"))
                    except Exception:
                        data = None
                    if isinstance(data, list):
                        projected = project_map_states(data)
                        payload, etag = serialize_map_states(projected)
                        inm = self.headers.get("If-None-Match")
                        hdrs = {"ETag": etag, "Cache-Control": "no-cache"}
                        if _etag_matches(inm, etag):
                            self._send(304, b"", ctype, extra_headers=hdrs)
                            return
                        self._send(200, payload, "application/json", extra_headers=hdrs)
                        return
                self._send(r.status, raw, ctype)
        except urllib.error.HTTPError as e:
            try:
                if 300 <= e.code < 400:
                    self._send(
                        502,
                        json.dumps({
                            "ok": False,
                            "reason": "ha_http_error",
                            "err": "upstream redirect blocked",
                            "upstream_status": e.code,
                        }),
                    )
                    return
                if e.code in (401, 403):
                    self._send(
                        502,
                        json.dumps({
                            "ok": False,
                            "reason": "ha_auth_rejected",
                            "err": "Home Assistant authentication failed",
                            "upstream_status": e.code,
                        }),
                    )
                    return
                if e.code in (502, 503):
                    self._send(
                        e.code,
                        json.dumps({
                            "ok": False,
                            "reason": "ha_http_error",
                            "err": f"Home Assistant returned HTTP {e.code}",
                            "upstream_status": e.code,
                        }),
                    )
                    return
                err_body = _read_bounded(e, HA_PROXY_MAX_ERROR_BYTES)
                ctype = e.headers.get("Content-Type", "application/json") if e.headers else "application/json"
                self._send(e.code, err_body, ctype)
            except _UpstreamResponseTooLarge:
                self._send(
                    502,
                    json.dumps({
                        "ok": False,
                        "reason": "ha_http_error",
                        "err": "upstream response too large",
                    }),
                )
            finally:
                try:
                    e.close()
                except Exception:
                    pass
        except _UpstreamResponseTooLarge:
            self._send(
                502,
                json.dumps({
                    "ok": False,
                    "reason": "ha_http_error",
                    "err": "upstream response too large",
                }),
            )
        except Exception as e:
            LOGGER.warning("HA proxy request failed: %s", type(e).__name__)
            self._send(
                502,
                json.dumps({
                    "ok": False,
                    "reason": "ha_unreachable",
                    "err": "Home Assistant unreachable",
                }),
            )

    def ha_health(self, authed_tok=None):
        """Lightweight Home Assistant reachability check gated by _is_ha_authorized."""
        if not self._is_ha_authorized(authed_tok=authed_tok):
            self._send(403, json.dumps({"ok": False, "err": "forbidden"}))
            return
        no_store = {"Cache-Control": "no-store"}
        tok = _read_ha_token()
        if not tok:
            self._send(
                503,
                json.dumps({
                    "ok": False,
                    "reachable": False,
                    "reason": "ha_token_missing",
                    "err": "Home Assistant token unavailable",
                }),
                extra_headers=no_store,
            )
            return
        req = urllib.request.Request(
            HA_URL + "/api/",
            headers={"Authorization": f"Bearer {tok}"},
            method="GET",
        )
        try:
            with _HA_PROXY_OPENER.open(req, timeout=5) as r:
                if 300 <= r.status < 400:
                    self._send(
                        502,
                        json.dumps({
                            "ok": False,
                            "reachable": False,
                            "reason": "ha_http_error",
                            "err": "upstream redirect blocked",
                            "upstream_status": r.status,
                        }),
                        extra_headers=no_store,
                    )
                    return
                _read_bounded(r, HA_PROXY_MAX_ERROR_BYTES)
                if 200 <= r.status < 300:
                    self._send(
                        200,
                        json.dumps({
                            "ok": True,
                            "reachable": True,
                            "reason": "ok",
                            "upstream_status": r.status,
                        }),
                        extra_headers=no_store,
                    )
                    return
                self._send(
                    502,
                    json.dumps({
                        "ok": False,
                        "reachable": False,
                        "reason": "ha_http_error",
                        "err": f"Home Assistant returned HTTP {r.status}",
                        "upstream_status": r.status,
                    }),
                    extra_headers=no_store,
                )
        except urllib.error.HTTPError as e:
            try:
                if 300 <= e.code < 400:
                    self._send(
                        502,
                        json.dumps({
                            "ok": False,
                            "reachable": False,
                            "reason": "ha_http_error",
                            "err": "upstream redirect blocked",
                            "upstream_status": e.code,
                        }),
                        extra_headers=no_store,
                    )
                    return
                if e.code in (401, 403):
                    self._send(
                        502,
                        json.dumps({
                            "ok": False,
                            "reachable": False,
                            "reason": "ha_auth_rejected",
                            "err": "Home Assistant authentication failed",
                            "upstream_status": e.code,
                        }),
                        extra_headers=no_store,
                    )
                    return
                self._send(
                    502,
                    json.dumps({
                        "ok": False,
                        "reachable": False,
                        "reason": "ha_http_error",
                        "err": f"Home Assistant returned HTTP {e.code}",
                        "upstream_status": e.code,
                    }),
                    extra_headers=no_store,
                )
            finally:
                try:
                    e.close()
                except Exception:
                    pass
        except _UpstreamResponseTooLarge:
            self._send(
                502,
                json.dumps({
                    "ok": False,
                    "reachable": False,
                    "reason": "ha_http_error",
                    "err": "upstream response too large",
                }),
                extra_headers=no_store,
            )
        except Exception as e:
            LOGGER.warning("HA health probe failed: %s", type(e).__name__)
            self._send(
                502,
                json.dumps({
                    "ok": False,
                    "reachable": False,
                    "reason": "ha_unreachable",
                    "err": "Home Assistant unreachable",
                }),
                extra_headers=no_store,
            )
    def log_message(self, *a): pass
    def _touch_kiosk_liveness(self):
        try:
            return touch_kiosk_liveness(self.headers.get("User-Agent", ""))
        except Exception:
            return False

    def _configure_ws_keepalive(self, sock):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except (AttributeError, OSError):
            pass
        for opt_name, val in (
            ("TCP_KEEPIDLE", 30),
            ("TCP_KEEPINTVL", 10),
            ("TCP_KEEPCNT", 3),
            ("TCP_USER_TIMEOUT", 30000),
        ):
            opt = getattr(socket, opt_name, None)
            if opt is not None:
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, opt, val)
                except (AttributeError, OSError):
                    pass

    def _ws(self):
        if not self._check_origin_and_host():
            return
        if not self._require_auth(allow_query_token=True):
            return
        key = self.headers.get("Sec-WebSocket-Key")
        if not key:
            self._send(400, "{}"); return
        ws_sem = getattr(self.server, "_ws_sem", None)
        ws_acquired = False
        if ws_sem is not None:
            if not ws_sem.acquire(blocking=False):
                self.close_connection = True
                self._send(
                    503,
                    json.dumps({"ok": False, "err": "ws_busy"}),
                    extra_headers={"Connection": "close"},
                )
                return
            ws_acquired = True
        try:
            accept = base64.b64encode(hashlib.sha1(
                (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
            self.send_response(101)
            self.send_header("Upgrade", "websocket"); self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", accept); self.end_headers()
            try:
                self.wfile.flush()
            except OSError:
                return
            is_kiosk = self._touch_kiosk_liveness()
            self.close_connection = True
            release_slot = getattr(self.server, "release_http_slot", None)
            if callable(release_slot):
                release_slot()
            sock = self.connection
            self._configure_ws_keepalive(sock)
            last_hash = None
            last_sent_at = 0.0
            while True:
                now_mono = time.monotonic()
                msg = None
                try:
                    payload_bytes, content_hash = get_s2_snapshot()
                    if content_hash != last_hash:
                        msg = payload_bytes
                        last_hash = content_hash
                        last_sent_at = now_mono
                    elif now_mono - last_sent_at >= WS_HEARTBEAT_INTERVAL:
                        msg = json.dumps({"hb": True, "ts": time.time()}).encode("utf-8")
                        last_sent_at = now_mono
                except Exception:
                    msg = json.dumps({"hb": True, "ts": time.time()}).encode("utf-8")
                    last_sent_at = now_mono
                if msg is not None:
                    n = len(msg)
                    if n < 126: hdr = b"\x81" + bytes([n])
                    elif n < 65536: hdr = b"\x81\x7e" + n.to_bytes(2, "big")
                    else: hdr = b"\x81\x7f" + n.to_bytes(8, "big")
                    try:
                        sock.sendall(hdr + msg)
                    except Exception:
                        return
                    if is_kiosk:
                        self._touch_kiosk_liveness()
                r, _, _ = select.select([sock], [], [], WS_POLL_INTERVAL)
                if r:
                    try:
                        data = sock.recv(1024)
                    except Exception:
                        return
                    if not data or (len(data) >= 2 and ((data[0] & 0x0f) == 8 or (data[1] & 0x0f) == 8)):
                        return
        finally:
            if ws_acquired:
                ws_sem.release()
    def _send(self, code, body, ctype="application/json", extra_headers=None, csp_nonce=None):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        if code != 304:
            self.send_header("Content-Type", ctype)
        has_cc = bool(extra_headers) and any(k.lower() == "cache-control" for k in extra_headers)
        if not has_cc:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        has_csp = bool(extra_headers) and any(k.lower() == "content-security-policy" for k in extra_headers)
        if not has_csp and csp_nonce:
            self.send_header("Content-Security-Policy", _build_html_csp(csp_nonce))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        if code == 304:
            self.end_headers()
            return
        self.send_header("Content-Length", str(len(b)))
        self.end_headers(); self.wfile.write(b)
    def _send_cached_json(self, payload_bytes, etag):
        hdrs = {"ETag": etag, "Cache-Control": "no-cache"}
        if _etag_matches(self.headers.get("If-None-Match"), etag):
            self._send(304, b"", "application/json", extra_headers=hdrs)
            return
        self._send(200, payload_bytes, "application/json", extra_headers=hdrs)
    def _send_stream(self, code, chunks, ctype="application/octet-stream", extra_headers=None):
        self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        has_cc = bool(extra_headers) and any(k.lower() == "cache-control" for k in extra_headers)
        if not has_cc:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Connection", "close")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            for chunk in chunks:
                if not chunk:
                    continue
                data = chunk.encode("utf-8") if isinstance(chunk, str) else chunk
                try:
                    self.wfile.write(data)
                except (BrokenPipeError, ConnectionResetError):
                    break
        finally:
            close_fn = getattr(chunks, "close", None)
            if callable(close_fn):
                close_fn()
    def _send_json_error(self, code, message, key="error"):
        self._send(code, json.dumps({key: message}))
    def _send_confined_file(
        self,
        root_dir,
        rel_segments,
        allowed_exts,
        max_bytes,
        ctype=None,
        extra_headers=None,
        support_range=False,
        not_found_body=b"",
        not_found_ctype="application/json",
    ):
        fh, st, err_status, _ = _open_confined_file(
            root_dir, rel_segments, allowed_exts, max_bytes
        )
        if err_status is not None:
            if err_status == 413:
                self._send(413, b"payload too large", "text/plain")
            else:
                self._send(err_status, not_found_body, not_found_ctype)
            return
        with fh:
            sz = st.st_size
            ext = os.path.splitext(rel_segments[-1])[1].lower()
            content_type = ctype or _STATIC_ASSET_MIME.get(ext, "application/octet-stream")
            if support_range:
                etag = f'"{st.st_mtime_ns:x}-{sz:x}"'
                rng = self.headers.get('Range')
                if not rng and self.headers.get('If-None-Match') == etag:
                    self.send_response(304)
                    self.send_header('ETag', etag)
                    self.send_header('Cache-Control', 'public, max-age=86400')
                    self.send_header('X-Content-Type-Options', 'nosniff')
                    self.end_headers()
                    return
                start, end = 0, sz - 1
                status = 200
                if rng and rng.startswith('bytes='):
                    try:
                        spec = rng.split('=', 1)[1].split(',')[0].strip()
                        a, b = spec.split('-', 1)
                        if a:
                            start = int(a)
                        if b:
                            end = int(b)
                        if start < 0:
                            start = 0
                        if end >= sz:
                            end = sz - 1
                        if start <= end:
                            status = 206
                    except Exception:
                        start, end, status = 0, sz - 1, 200
                length = max(0, end - start + 1)
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('ETag', etag)
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Cache-Control', 'public, max-age=86400')
                if status == 206:
                    self.send_header('Content-Range', f'bytes {start}-{end}/{sz}')
                self.send_header('Content-Length', str(length))
                self.end_headers()
                if start > 0:
                    fh.seek(start)
            else:
                length = sz
                self.send_response(200)
                self.send_header('Content-Type', content_type)
                has_cc = bool(extra_headers) and any(
                    k.lower() == 'cache-control' for k in extra_headers
                )
                if not has_cc:
                    self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                self.send_header('X-Frame-Options', 'SAMEORIGIN')
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.send_header('Content-Length', str(length))
                self.end_headers()
            rem = length
            while rem > 0:
                chunk = fh.read(min(FILE_STREAM_CHUNK_SIZE, rem))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                    self.close_connection = True
                    break
                rem -= len(chunk)

    def _send_file_range(self, fp):
        assets_root = os.path.join(DECK_DIR, 'assets')
        try:
            rel = os.path.relpath(fp, assets_root)
        except ValueError:
            self._send(404, b'not found', 'text/plain')
            return
        parts = tuple(rel.split(os.sep)) if rel and rel != '.' else ()
        self._send_confined_file(
            assets_root,
            parts,
            ALLOWED_ASSET_EXTS,
            ASSET_FILE_MAX_BYTES,
            support_range=True,
            not_found_body=b'not found',
            not_found_ctype='text/plain',
        )

    def _op_active(self):
        adir = os.path.join(DECK_DIR, 'assets')
        os.makedirs(adir, exist_ok=True)
        ap = _op_active_path(adir)
        legacy_ap = os.path.join(adir, 'active.json')
        default = {'id':'default','name':'RECON01','video':'/assets/operator_splash.mp4','portrait':'/assets/operator_hud.webp','source':'local'}

        def _validate_active_dict(d):
            if not isinstance(d, dict):
                return None
            merged = dict(default)
            merged.update(d)
            portrait = merged.get('portrait')
            if isinstance(portrait, str):
                p_path = portrait.split('?', 1)[0]
                if p_path in ('/assets/operator_hud.png', '/assets/operator_rig.png'):
                    old_fn = os.path.basename(p_path)
                    new_fn = os.path.splitext(old_fn)[0] + '.webp'
                    if not os.path.isfile(os.path.join(adir, old_fn)) and os.path.isfile(os.path.join(adir, new_fn)):
                        p_path = '/assets/' + new_fn
                merged['portrait'] = p_path
            video = merged.get('video')
            if isinstance(video, str):
                merged['video'] = video.split('?', 1)[0]
            merged['portrait'] = _validate_op_asset(merged.get('portrait', ''), 'image', adir)
            merged['video'] = _validate_op_asset(merged.get('video', ''), 'video', adir)
            if not isinstance(merged.get('source'), str) or merged['source'] not in ALLOWED_OP_SOURCES:
                return None
            if not isinstance(merged.get('name'), str) or not merged['name'].strip():
                merged['name'] = default['name']
            return merged

        try:
            d = _read_json_no_symlink(ap)
            validated = _validate_active_dict(d)
            return validated if validated is not None else default
        except FileNotFoundError:
            pass
        except Exception:
            return default

        try:
            if os.path.islink(legacy_ap) or not os.path.isfile(legacy_ap):
                return default
            d = _read_json_no_symlink(legacy_ap)
            validated = _validate_active_dict(d)
            if validated is None:
                return default
            try:
                _write_op_active(adir, validated)
            except OSError as exc:
                LOGGER.warning("Failed to migrate legacy operator active state: %s", exc)
            return validated
        except Exception:
            return default
    def _op_list(self):
        adir = os.path.join(DECK_DIR, 'assets')
        os.makedirs(adir, exist_ok=True)
        active = self._op_active()
        roster = _read_op_roster(adir)
        has_splash = os.path.isfile(os.path.join(adir, 'operator_splash.mp4'))
        items = []
        for fn in sorted(os.listdir(adir)):
            if fn.lower().endswith(ALLOWED_OP_IMAGE_EXTS) and os.path.isfile(os.path.join(adir, fn)):
                portrait = '/assets/' + fn
                is_default_hud = fn in ('operator_hud.webp', 'operator_hud.png')
                name = 'RECON01' if is_default_hud else os.path.splitext(fn)[0].upper()
                video = '/assets/operator_splash.mp4' if (has_splash and is_default_hud) else ''
                source = 'grok' if fn.lower().startswith('grok_') else 'local'
                prompt = None
                meta = roster.get(portrait)
                if isinstance(meta, dict):
                    if isinstance(meta.get('name'), str) and meta['name'].strip():
                        name = meta['name'].strip()
                    if 'video' in meta and isinstance(meta.get('video'), str):
                        try:
                            video = _validate_op_asset(meta['video'], 'video', adir)
                        except ValueError:
                            pass
                    if isinstance(meta.get('source'), str) and meta['source'] in ALLOWED_OP_SOURCES:
                        source = meta['source']
                    if isinstance(meta.get('prompt'), str) and meta['prompt'].strip():
                        prompt = meta['prompt'].strip()
                if isinstance(active, dict) and active.get('portrait') == portrait:
                    if isinstance(active.get('name'), str) and active['name'].strip():
                        name = active['name'].strip()
                    if 'video' in active and isinstance(active.get('video'), str):
                        try:
                            video = _validate_op_asset(active['video'], 'video', adir)
                        except ValueError:
                            pass
                    if isinstance(active.get('source'), str) and active['source'] in ALLOWED_OP_SOURCES:
                        source = active['source']
                    if isinstance(active.get('prompt'), str) and active['prompt'].strip():
                        prompt = active['prompt'].strip()
                item = {
                    'name': name,
                    'portrait': portrait,
                    'video': video,
                    'source': source,
                }
                if prompt is not None:
                    item['prompt'] = prompt
                items.append(item)
        key_file = os.path.join(DECK_DIR, 'xai.key')
        key_text = ''
        if os.path.isfile(key_file):
            with open(key_file, 'r', encoding='utf-8') as kf:
                key_text = kf.read().strip()
        grok_ready = bool(os.environ.get('XAI_API_KEY') or key_text)
        return {'active': active, 'items': items, 'grok_ready': grok_ready}
    def _op_generate(self, p):
        if not _OP_GEN_LOCK.acquire(blocking=False):
            return {'ok': False, 'err': 'generation already in progress'}
        try:
            raw_prompt = p.get('prompt')
            prompt = raw_prompt.strip() if isinstance(raw_prompt, str) else ''
            if not prompt:
                return {'ok': False, 'err': 'prompt required'}
            key_file = os.path.join(DECK_DIR, 'xai.key')
            raw_key = p.get('api_key')
            submitted_key = raw_key.strip() if isinstance(raw_key, str) else ''
            should_save_key = bool(submitted_key and p.get('save_key', True))
            api_key = submitted_key
            if not api_key:
                api_key = os.environ.get('XAI_API_KEY', '').strip()
            if not api_key and os.path.isfile(key_file):
                with open(key_file, 'r', encoding='utf-8') as kf:
                    api_key = kf.read().strip()
            if not api_key:
                return {'ok': False, 'needs_key': True, 'err': 'XAI_API_KEY not configured (enter key below or write /root/deck/xai.key)'}
            styled = (
                'High-budget cel-shaded cyberpunk anime operator portrait, waist-up centered, '
                + prompt +
                ', pure #000000 pitch black background with clean dark edges, electric cyan #2dccd3 and magenta #e21b79 rim lighting, '
                'tactical glossy black techwear bodysuit, NO text, NO HUD overlays, NO watermarks, NO letters'
            )
            model = p.get('model') or 'grok-2-image'
            body = json.dumps({'model': model, 'prompt': styled, 'n': 1, 'response_format': 'b64_json'}).encode()
            req = urllib.request.Request(
                'https://api.x.ai/v1/images/generations',
                data=body,
                headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + api_key},
                method='POST'
            )
            try:
                with _OP_GEN_OPENER.open(req, timeout=60) as r:
                    status = getattr(r, 'status', None)
                    if isinstance(status, int) and 300 <= status < 400:
                        return {'ok': False, 'err': 'upstream redirect blocked'}
                    raw_api = _read_bounded(r, OP_API_MAX_BYTES)
                    res = json.loads(raw_api.decode('utf-8'))
            except _UpstreamResponseTooLarge:
                return {'ok': False, 'err': 'xAI response exceeds maximum allowed size'}
            except urllib.error.HTTPError as e:
                if isinstance(e.code, int) and 300 <= e.code < 400:
                    return {'ok': False, 'err': 'upstream redirect blocked'}
                try:
                    err_snippet = e.read(OP_API_MAX_ERROR_BYTES).decode('utf-8', 'ignore')[:220]
                except Exception:
                    err_snippet = ''
                return {'ok': False, 'err': f'xAI HTTP {e.code}: ' + err_snippet}
            except Exception as e:
                return {'ok': False, 'err': f'xAI request failed: {e}'}
            if not isinstance(res, dict):
                return {'ok': False, 'err': 'empty image response from xAI'}
            data_list = res.get('data') or []
            if not data_list or not isinstance(data_list[0], dict):
                return {'ok': False, 'err': 'empty image response from xAI'}
            item = data_list[0]
            raw = None
            if item.get('b64_json'):
                try:
                    raw = base64.b64decode(item['b64_json'])
                except Exception:
                    return {'ok': False, 'err': 'invalid image data'}
                if len(raw) > OP_IMAGE_MAX_BYTES:
                    return {'ok': False, 'err': 'image exceeds maximum allowed size'}
            elif item.get('url'):
                img_url = item['url']
                if not isinstance(img_url, str):
                    return {'ok': False, 'err': 'invalid image url'}
                parsed_url = urlparse(img_url)
                if parsed_url.scheme.lower() != 'https' or not parsed_url.netloc:
                    return {'ok': False, 'err': 'invalid image url'}
                try:
                    with _OP_GEN_OPENER.open(img_url, timeout=30) as ir:
                        status = getattr(ir, 'status', None)
                        if isinstance(status, int) and 300 <= status < 400:
                            return {'ok': False, 'err': 'upstream redirect blocked'}
                        final_url = ir.geturl() if hasattr(ir, 'geturl') else None
                        if isinstance(final_url, str) and final_url and urlparse(final_url).scheme.lower() != 'https':
                            return {'ok': False, 'err': 'invalid image url'}
                        raw = _read_bounded(ir, OP_IMAGE_MAX_BYTES)
                except _UpstreamResponseTooLarge:
                    return {'ok': False, 'err': 'image exceeds maximum allowed size'}
                except urllib.error.HTTPError as e:
                    if isinstance(e.code, int) and 300 <= e.code < 400:
                        return {'ok': False, 'err': 'upstream redirect blocked'}
                    return {'ok': False, 'err': 'failed to download generated image'}
                except Exception:
                    return {'ok': False, 'err': 'failed to download generated image'}
            if not raw:
                return {'ok': False, 'err': 'no image bytes returned'}
            img_ext = _detect_op_image_ext(raw)
            if not img_ext:
                return {'ok': False, 'err': 'unsupported or invalid image data'}
            adir = os.path.join(DECK_DIR, 'assets')
            os.makedirs(adir, exist_ok=True)
            prev = dict(self._op_active())
            ts = int(time.time())
            op_id = f'grok_{ts}_{secrets.token_hex(4)}'
            fn = f'{op_id}{img_ext}'
            _write_op_image(adir, fn, raw)
            raw_name = p.get('name')
            op_name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else f'GROK-{str(ts)[-4:]}'
            active = {'id': op_id, 'name': op_name.upper(), 'video': '', 'portrait': '/assets/' + fn, 'source': 'grok', 'prompt': prompt}
            _write_op_active(adir, active)
            _preserve_op_roster(adir, prev, next_portrait=active['portrait'])
            _upsert_op_roster(adir, active)
            if should_save_key:
                try:
                    _write_op_key(key_file, submitted_key)
                except Exception:
                    pass
            return {'ok': True, 'active': active, 'grok_ready': True}
        finally:
            _OP_GEN_LOCK.release()
    def do_GET(self):
        path_only = self.path.split("?", 1)[0]
        if path_only == "/map" or path_only.startswith("/map/") or path_only.startswith("/ham/"):
            if not self._check_origin_and_host():
                return
        elif not self._check_host():
            return
        self._apply_response_tos(path_only)
        if path_only == "/ws":
            self._ws()
            return
        is_loopback_map_doc = path_only in ("/map", "/map/") and self._client_is_loopback()
        authed_tok = None
        if self._is_protected_path(path_only):
            if is_loopback_map_doc:
                authed_tok = self._extract_auth_token(allow_query_token=False) or get_active_auth_token()
                if not authed_tok:
                    self._send(
                        401,
                        json.dumps({"ok": False, "err": "unauthorized"}),
                        extra_headers={"WWW-Authenticate": 'Bearer realm="ghost-deck"'},
                    )
                    return
            else:
                authed_tok = self._require_auth(allow_query_token=False)
                if not authed_tok:
                    return
        self._touch_kiosk_liveness()
        if path_only in ("/", "/index.html"):
            try:
                with open(f"{DECK_DIR}/index.html", "rb") as fh:
                    body = fh.read()
                extra = {}
                tok = self._extract_auth_token(allow_query_token=False)
                if not tok and self._client_is_loopback():
                    tok = get_active_auth_token()
                if tok:
                    body = _inject_deck_token_meta(body, tok)
                    extra["Set-Cookie"] = f"deck_token={tok}; Path=/; SameSite=Strict"
                csp_nonce = _generate_csp_nonce()
                body = _inject_script_nonce(body, csp_nonce)
                extra["Content-Security-Policy"] = _build_html_csp(csp_nonce, allow_blob_script=False)
                self._send(200, body, "text/html", extra_headers=extra)
            except Exception: self._send(500, b"index.html missing")
        elif path_only == "/api/telemetry":
            self._send(200, json.dumps(telemetry()))
        elif path_only == "/api/version":
            try: v=open(os.path.join(DECK_DIR,'VERSION')).read().strip()
            except Exception: v='unknown'
            self._send(200, json.dumps({'version': v}))
        elif path_only.startswith('/assets/'):
            rel = path_only[len('/assets/'):]
            parts = tuple(rel.split('/')) if rel else ()
            self._send_confined_file(
                os.path.join(DECK_DIR, 'assets'),
                parts,
                ALLOWED_ASSET_EXTS,
                ASSET_FILE_MAX_BYTES,
                support_range=True,
                not_found_body=b'not found',
                not_found_ctype='text/plain',
            )
        elif path_only == '/api/operator/list':
            self._send(200, json.dumps(self._op_list()))
        elif path_only == "/map":
            if not self._is_ha_authorized(authed_tok=authed_tok):
                self._send(403, json.dumps({"ok": False, "err": "forbidden"}))
                return
            self.send_response(302)
            self.send_header("Cache-Control", "no-store")
            if authed_tok:
                self.send_header("Set-Cookie", f"deck_token={authed_tok}; Path=/; SameSite=Strict")
            self.send_header("Location", HA_MAP_PATH)
            self.end_headers()
        elif path_only == "/api/wifi":
            node_id, ok_nid = _parse_node_id_query(self.path)
            if not ok_nid:
                self._send(400, json.dumps({"ok": False, "err": "invalid_node_id"}))
                return
            self._send(200, json.dumps(wifi_rows(40, node_id=node_id)))
        elif path_only == "/api/fleet":
            try:
                nodes = fleet_status()
                self._send(
                    200,
                    json.dumps(
                        {
                            "ok": True,
                            "ts": time.time(),
                            "local_node_id": get_local_node_id(),
                            "nodes": nodes,
                        }
                    ),
                )
            except Exception:
                LOGGER.exception("API error on %s", path_only)
                self._send_json_error(500, "internal server error")
        elif path_only == "/api/ring":
            self._send(200, json.dumps(ring_files()))
        elif path_only == "/api/estate":
            self._send(200, json.dumps(estate()))
        elif path_only == "/api/heat":
            node_id, ok_nid = _parse_node_id_query(self.path)
            if not ok_nid:
                self._send(400, json.dumps({"ok": False, "err": "invalid_node_id"}))
                return
            self._send(200, json.dumps(heat(node_id=node_id)))
        elif path_only == "/api/presence_heat":
            node_id, ok_nid = _parse_node_id_query(self.path)
            if not ok_nid:
                self._send(400, json.dumps({"ok": False, "err": "invalid_node_id"}))
                return
            try:
                self._send(200, json.dumps(presence_heat(node_id=node_id), separators=(",", ":")))
            except Exception:
                LOGGER.exception("API error on %s", path_only)
                self._send_json_error(500, "internal server error")
        elif path_only == "/api/atlas":
            node_id, ok_nid = _parse_node_id_query(self.path)
            if not ok_nid:
                self._send(400, json.dumps({"ok": False, "err": "invalid_node_id"}))
                return
            self._send(200, json.dumps(atlas(node_id=node_id)))
        elif path_only == "/api/lte_truth":
            self._send(200, json.dumps(lte_truth()))
        elif path_only == "/api/acks":
            self._send(200, json.dumps(acks_get()))
        elif path_only == "/api/vault":
            self._send(200, json.dumps(vault()))
        elif path_only == "/api/alerts_export":
            self._send(200, json.dumps(alerts_export()))
        elif path_only == "/api/actlog":
            self._send(200, json.dumps(actlog_recent()))
        elif path_only == "/api/field_prov":
            try:
                self._send(200, json.dumps(field_prov()))
            except Exception:
                LOGGER.exception("API error on %s", path_only)
                self._send_json_error(500, "internal server error")
        elif path_only.startswith("/ring/"):
            rel = path_only[len("/ring/"):]
            if rel.startswith("usb__"):
                root_dir = USB_RING
                seg = rel[5:]
            else:
                root_dir = RING_DIR
                seg = rel
            self._send_confined_file(
                root_dir,
                (seg,) if seg else (),
                ALLOWED_RING_EXTS,
                RING_FILE_MAX_BYTES,
                ctype="application/octet-stream",
                not_found_body=b"{}",
            )
        elif path_only.startswith("/api/export/"):
            node_id, ok_nid = _parse_node_id_query(self.path)
            if not ok_nid:
                self._send(400, json.dumps({"ok": False, "err": "invalid_node_id"}))
                return
            kind = path_only.split("/")[-1]
            if kind == "geojson":
                self._send_stream(200, iter_geojson_export(node_id=node_id), "application/geo+json")
            elif kind in CSV_EXPORT_TABLES:
                try:
                    stream = iter_csv_export(kind, node_id=node_id)
                    first_chunk = next(stream, None)
                except Exception:
                    LOGGER.exception("API error on %s", path_only)
                    self._send_json_error(500, "internal server error")
                    return

                def _csv_stream(first=first_chunk, rest=stream):
                    try:
                        if first is not None:
                            yield first
                        yield from rest
                    finally:
                        rest.close()

                self._send_stream(
                    200,
                    _csv_stream(),
                    "text/csv; charset=utf-8",
                    extra_headers={"Content-Disposition": 'attachment; filename="%s.csv"' % kind},
                )
            else:
                self._send(404, b"{}")
        elif path_only.startswith("/fonts/"):
            rel = path_only[len("/fonts/"):]
            self._send_confined_file(
                os.path.join(DECK_DIR, "fonts"),
                (rel,) if rel else (),
                ALLOWED_FONT_EXTS,
                FONT_FILE_MAX_BYTES,
                ctype="font/woff2",
                extra_headers={"Cache-Control": "public, max-age=86400, immutable"},
                not_found_body=b"",
            )
        elif path_only == "/api/stage2":
            node_id, ok_nid = _parse_node_id_query(self.path)
            if not ok_nid:
                self._send(400, json.dumps({"ok": False, "err": "invalid_node_id"}))
                return
            try:
                if node_id is None:
                    payload_bytes, _ = get_s2_snapshot()
                else:
                    payload_bytes, _ = _serialize_s2_bundle(s2_bundle(node_id=node_id))
                self._send(200, payload_bytes)
            except Exception:
                LOGGER.exception("API error on %s", path_only)
                self._send_json_error(500, "internal server error")
        elif path_only == "/api/rfmap":
            try:
                self._send(200, json.dumps(get_rfmap_snapshot()))
            except Exception:
                LOGGER.exception("API error on %s", path_only)
                self._send_json_error(500, "internal server error")
        elif path_only == "/api/exports":
            try:
                base = EXPORT_DIR
                try:
                    entries = os.listdir(base)
                except FileNotFoundError:
                    entries = []
                out = []
                for d in sorted(entries, reverse=True):
                    if d.startswith("."):
                        continue
                    if not os.path.isdir(os.path.join(base, d)):
                        continue
                    m = {}
                    try:
                        with open(os.path.join(base, d, "manifest.json")) as mf:
                            m = json.load(mf)
                    except Exception:
                        pass
                    if not isinstance(m, dict) or not m:
                        continue
                    out.append({"dir": d, "tables": m})
                shown = out[:20]
                self._send(200, json.dumps({
                    "exports": shown,
                    "total": len(out),
                    "returned": len(shown),
                }))
            except Exception:
                LOGGER.exception("API error on %s", path_only)
                self._send_json_error(500, "internal server error")
        elif path_only.startswith("/api/exportfile"):
            try:
                q = parse_qs(urlparse(self.path).query)
                d = q.get("dir", [""])[0]
                t = q.get("table", [""])[0]
                okd = d and all(c.isalnum() or c in "_-" for c in d)
                okt = t and all(c.isalnum() or c in "_-" for c in t)
                if not (okd and okt):
                    self._send(404, b"")
                    return
                self._send_confined_file(
                    EXPORT_DIR,
                    (d, "%s.csv" % t),
                    ALLOWED_EXPORT_EXTS,
                    EXPORT_FILE_MAX_BYTES,
                    ctype="text/csv; charset=utf-8",
                    not_found_body=b"",
                )
            except Exception:
                self._send(404, b"")
        elif path_only.startswith("/api/contact"):
            try:
                self.contact_api()
            except Exception:
                LOGGER.exception("API error on %s", path_only)
                self._send_json_error(500, "internal server error")
        elif path_only.startswith("/api/hists"):
            try:
                self.hists_api()
            except Exception:
                LOGGER.exception("API error on %s", path_only)
                self._send_json_error(500, "internal server error")
        elif path_only == "/api/field":
            try:
                inm = self.headers.get("If-None-Match")
                payload_bytes, etag = get_field_snapshot(if_none_match=inm)
                hdrs = {"ETag": etag, "Cache-Control": "no-cache"}
                if _etag_matches(inm, etag):
                    self._send(304, b"", "application/json", extra_headers=hdrs)
                    return
                self._send(200, payload_bytes, "application/json", extra_headers=hdrs)
            except sqlite3.DatabaseError as exc:
                LOGGER.warning("Database error on %s: %s", path_only, exc)
                self._send_json_error(503, "field database temporarily unavailable")
            except Exception:
                LOGGER.exception("API error on %s", path_only)
                self._send_json_error(500, "internal server error")
        elif path_only == "/api/insights":
            try:
                payload_bytes, etag = get_graph_snapshot("insights", (RFDB,), insights_bundle)
                self._send_cached_json(payload_bytes, etag)
            except Exception:
                LOGGER.exception("API error on %s", path_only)
                self._send_json_error(500, "internal server error")
        elif path_only == "/api/meta":
            try:
                self.meta_api()
            except Exception:
                LOGGER.exception("API error on %s", path_only)
                self._send_json_error(500, "internal server error")
        elif path_only.startswith("/api/hist"):
            node_id, ok_nid = _parse_node_id_query(self.path)
            if not ok_nid:
                self._send(400, json.dumps({"ok": False, "err": "invalid_node_id"}))
                return
            try:
                payload_bytes, etag = get_graph_snapshot(
                    "hist",
                    (RFDB, node_id),
                    lambda: hist_bundle(node_id=node_id, raise_db_errors=True),
                )
                self._send_cached_json(payload_bytes, etag)
            except sqlite3.DatabaseError as exc:
                LOGGER.warning("Database error on %s: %s", path_only, exc)
                self._send_json_error(503, "history database temporarily unavailable")
            except Exception:
                LOGGER.exception("API error on %s", path_only)
                self._send_json_error(500, "internal server error")
        elif path_only == "/api/logs":
            self._send(200, json.dumps({"lines": tail_logs()}))
        elif path_only.startswith("/map/"):
            if not self._is_ha_authorized(authed_tok=authed_tok):
                self._send(403, json.dumps({"ok": False, "err": "forbidden"}))
                return
            if path_only == "/map/apartment-map.js":
                try:
                    with open(MAP_CORE, "rb") as fh:
                        body = fh.read()
                except FileNotFoundError:
                    self._send(404, b"apartment-map.js not found", "text/plain; charset=utf-8")
                except OSError:
                    LOGGER.exception("Failed to read MAP_CORE")
                    self._send(500, b"failed to read apartment-map.js", "text/plain; charset=utf-8")
                else:
                    self._send(200, body, "text/javascript; charset=utf-8")
            else:
                try:
                    with open(f"{DECK_DIR}/map_es56.html", "rb") as fh:
                        body = fh.read()
                    body = _inject_deck_token_meta(body, authed_tok)
                    csp_nonce = _generate_csp_nonce()
                    body = _inject_script_nonce(body, csp_nonce)
                    extra = {"Content-Security-Policy": _build_html_csp(csp_nonce, allow_blob_script=True)}
                    if authed_tok:
                        extra["Set-Cookie"] = f"deck_token={authed_tok}; Path=/; SameSite=Strict"
                    self._send(200, body, "text/html", extra_headers=extra)
                except Exception: self._send(500, b"map_es56.html missing")
        elif path_only.startswith("/ham/"):
            if not self._is_ha_authorized(authed_tok=authed_tok):
                self._send(403, json.dumps({"ok": False, "err": "forbidden"}))
                return
            if path_only == "/ham/health":
                self.ha_health(authed_tok=authed_tok)
            else:
                self.ha_proxy(authed_tok=authed_tok)
        else: self._send(404, b"{}")
    def contact_api(self):
        import urllib.parse
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        raw_key = (q.get("key") or [""])[0]
        if not raw_key:
            self._send_json_error(400, "key", key="err"); return
        key = _norm_contact_key(raw_key)
        lte_pci, lte_earfcn = _parse_lte_contact_key(raw_key)
        if lte_pci is None:
            lte_pci = _lte_pci_from_canonical_key(key)
        def _build_contact():
            out = {"key": key, "hist": [], "facts": None, "note": "", "watch": False}
            with contextlib.closing(s2_db()) as c:
                if key.startswith("w:"):
                    r = c.execute(
                        """
                        SELECT
                            bssid, ssid, chan, mhz, rssi, cipher, vendor,
                            COALESCE(min_pos_first, min_first) AS first,
                            max_last AS last
                        FROM (
                            SELECT
                                bssid, ssid, chan, mhz, rssi, cipher, vendor,
                                MIN(CASE WHEN first > 0 THEN first END) OVER () AS min_pos_first,
                                MIN(first) OVER () AS min_first,
                                MAX(last) OVER () AS max_last,
                                ROW_NUMBER() OVER (
                                    ORDER BY COALESCE(last, 0) DESC, bssid DESC
                                ) AS rn
                            FROM wifi
                            WHERE LOWER(bssid) = ?
                        )
                        WHERE rn = 1
                        """,
                        (key[2:].lower(),),
                    ).fetchone()
                    if r:
                        out["facts"] = dict(zip(("bssid", "ssid", "chan", "mhz", "rssi", "cipher", "vendor", "first", "last"), r))
                elif lte_pci is not None:
                    out["facts"] = _lookup_lte_contact_facts(c, lte_pci, earfcn=lte_earfcn)
                for ts, v in c.execute(
                    "SELECT ts,v FROM rssi_hist WHERE key=? AND ts IS NOT NULL AND v IS NOT NULL "
                    "AND typeof(ts) IN ('integer','real') AND typeof(v) IN ('integer','real') "
                    "AND ABS(ts) < 1e308 AND ABS(v) < 1e308 "
                    "ORDER BY ts DESC LIMIT 720",
                    (key,),
                ):
                    if _is_finite_number(ts) and _is_finite_number(v):
                        out["hist"].append([round(ts), v])
                out["hist"].reverse()
                now_ts = time.time()
                lte_cell_ts = None
                if lte_pci is not None and not out["hist"]:
                    out["hist"], lte_cell_ts = _synthesize_lte_cells_history(c, lte_pci, now=now_ts, limit=720)
                if lte_pci is not None:
                    n = c.execute(
                        "SELECT txt FROM notes "
                        "WHERE key=? OR TRIM(key)=? OR (TRIM(key) GLOB ? AND TRIM(key) NOT GLOB ?) "
                        "ORDER BY CASE WHEN key=? THEN 0 ELSE 1 END, rowid DESC LIMIT 1",
                        (key, key, f"L:{lte_pci}:*", f"L:{lte_pci}:*:*", key),
                    ).fetchone()
                    w = c.execute(
                        "SELECT ts FROM watch "
                        "WHERE key=? OR TRIM(key)=? OR (TRIM(key) GLOB ? AND TRIM(key) NOT GLOB ?) "
                        "LIMIT 1",
                        (key, key, f"L:{lte_pci}:*", f"L:{lte_pci}:*:*"),
                    ).fetchone()
                elif key.startswith("w:"):
                    n = c.execute(
                        f"SELECT txt FROM notes "
                        f"WHERE key=? OR {_WIFI_KEY_NORM_SQL_PREDICATE} "
                        "ORDER BY CASE WHEN key=? THEN 0 ELSE 1 END, rowid DESC LIMIT 1",
                        (key, key, key),
                    ).fetchone()
                    w = c.execute(
                        f"SELECT ts FROM watch "
                        f"WHERE key=? OR {_WIFI_KEY_NORM_SQL_PREDICATE} "
                        "LIMIT 1",
                        (key, key),
                    ).fetchone()
                else:
                    n = c.execute("SELECT txt FROM notes WHERE key=?", (key,)).fetchone()
                    w = c.execute("SELECT ts FROM watch WHERE key=?", (key,)).fetchone()
                if n: out["note"] = n[0]
                if w: out["watch"] = True
                active_days = _count_active_days_7d(c, key, now=now_ts)
                if lte_pci is not None and active_days == 0:
                    active_days = _count_lte_cells_active_days_7d(c, lte_pci, now=now_ts, known_ts=lte_cell_ts)
                out["active_days_7d"] = active_days
            return out
        dec_sig = _stat_sig(f"{SENT}/decoded_cells.json") if lte_pci is not None else None
        payload_bytes, etag = get_graph_snapshot(
            "contact",
            (RFDB, key, lte_pci, lte_earfcn, dec_sig),
            _build_contact,
        )
        self._send_cached_json(payload_bytes, etag)

    def hists_api(self, mins=40):
        import urllib.parse
        node_id, ok_nid = _parse_node_id_query(self.path)
        if not ok_nid:
            self._send(400, json.dumps({"ok": False, "err": "invalid_node_id"}))
            return
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        try:
            mins = max(40, min(1440, int((q.get("mins") or [40])[0])))
        except Exception:
            mins = 40
        payload_bytes, etag = get_hists_snapshot(
            mins=mins,
            node_id=node_id,
            if_none_match=self.headers.get("If-None-Match"),
        )
        self._send_cached_json(payload_bytes, etag)

    def meta_api(self):
        def _build_meta():
            with contextlib.closing(s2_db()) as c:
                watch = []
                seen_watch = set()
                for r in c.execute("SELECT key FROM watch"):
                    wk = _norm_watch_key(r[0])
                    if wk and wk not in seen_watch:
                        seen_watch.add(wk)
                        watch.append(wk)
                occ = {}
                for b, nn in c.execute(
                    "SELECT CASE WHEN CAST(mhz AS INTEGER) > 4900 THEN '5G' "
                    "WHEN CAST(mhz AS INTEGER) > 2485 THEN 'SUB5' ELSE '2.4G' END, "
                    "COUNT(DISTINCT LOWER(bssid)) FROM wifi "
                    "WHERE mhz IS NOT NULL AND CAST(mhz AS INTEGER) > 0 GROUP BY 1"
                ):
                    occ[b] = nn
                pres = _query_presence_1h(c, time.time() - 3600)
                hist_n = _get_hist_rows(c, db_path=RFDB)
            return {"watch": watch, "occ": occ, "presence_1h": pres, "hist_rows": hist_n}
        payload_bytes, etag = get_graph_snapshot("meta", (RFDB,), _build_meta)
        self._send_cached_json(payload_bytes, etag)

    def do_POST(self):
        if not self._check_origin_and_host():
            return
        path_only = self.path.split("?", 1)[0]
        fleet_bound_node_id = None
        if path_only == "/api/fleet/ingest":
            authed_tok, fleet_bound_node_id = self._require_fleet_ingest_auth()
            if not authed_tok:
                return
        else:
            authed_tok = self._require_auth(allow_query_token=False)
            if not authed_tok:
                return
        self._touch_kiosk_liveness()
        raw_cl = self.headers.get("Content-Length")
        if raw_cl is None:
            n = 0
        else:
            try:
                n = int(raw_cl)
            except (TypeError, ValueError):
                self._send(400, json.dumps({"ok": False, "err": "invalid content-length"}))
                return
            if n < 0:
                self._send(400, json.dumps({"ok": False, "err": "invalid content-length"}))
                return
        if n > MAX_POST_BYTES:
            self._send(413, json.dumps({"ok": False, "err": "payload_too_large"}))
            return
        if path_only.startswith("/ham/"):
            if not self._is_ha_authorized(authed_tok=authed_tok):
                self._send(403, json.dumps({"ok": False, "err": "forbidden"}))
                return
            self.ha_proxy(body=self.rfile.read(n) if n else None, authed_tok=authed_tok)
            return
        if path_only == "/api/fleet/ingest":
            try:
                raw = self.rfile.read(n) if n else b"{}"
                p = json.loads(raw, parse_constant=_reject_non_finite_json)
            except (ValueError, UnicodeDecodeError):
                self._send(400, json.dumps({"ok": False, "err": "invalid_json"}))
                return
            try:
                res = fleet_ingest(p, authenticated_node_id=fleet_bound_node_id)
                self._send(200, json.dumps(res))
            except PermissionError as e:
                self._send(403, json.dumps({"ok": False, "err": str(e)}))
            except ValueError as e:
                self._send(400, json.dumps({"ok": False, "err": str(e)}))
            except Exception:
                LOGGER.exception("POST /api/fleet/ingest failed")
                self._send(500, json.dumps({"ok": False, "err": "fleet_ingest_failed"}))
            return
        if path_only == '/api/operator/select':
            try:
                p = json.loads(self.rfile.read(n) if n else b'{}')
                if not isinstance(p, dict):
                    raise ValueError('invalid payload')
                adir = os.path.join(DECK_DIR, 'assets')
                os.makedirs(adir, exist_ok=True)
                cur = self._op_active()
                prev = dict(cur)
                prev_portrait = cur.get('portrait', '')
                if 'portrait' in p:
                    cur['portrait'] = _validate_op_asset(p['portrait'], 'image', adir)
                else:
                    cur['portrait'] = _validate_op_asset(cur.get('portrait', ''), 'image', adir)
                if cur['portrait'] != prev_portrait:
                    cur.pop('prompt', None)
                if 'video' in p:
                    cur['video'] = _validate_op_asset(p['video'], 'video', adir)
                else:
                    cur['video'] = _validate_op_asset(cur.get('video', ''), 'video', adir)
                if 'id' in p:
                    if not isinstance(p['id'], str) or not p['id'].strip():
                        raise ValueError('invalid id')
                    cur['id'] = p['id'].strip()
                elif cur['portrait'] != prev_portrait:
                    portrait_fn = os.path.basename(cur['portrait'])
                    if portrait_fn in ('operator_hud.webp', 'operator_hud.png'):
                        cur['id'] = 'default'
                    else:
                        cur['id'] = os.path.splitext(portrait_fn)[0]
                if 'name' in p:
                    if not isinstance(p['name'], str) or not p['name'].strip():
                        raise ValueError('invalid name')
                    cur['name'] = p['name']
                src = p.get('source', cur.get('source', 'local'))
                if not isinstance(src, str) or src not in ALLOWED_OP_SOURCES:
                    raise ValueError('invalid source')
                cur['source'] = src
                _write_op_active(adir, cur)
                if cur['portrait'] != prev_portrait:
                    _preserve_op_roster(adir, prev, next_portrait=cur['portrait'])
                _upsert_op_roster(adir, cur)
                self._send(200, json.dumps({'ok': True, 'active': cur}))
            except Exception as e:
                self._send(400, json.dumps({'ok': False, 'err': str(e)}))
            return
        if path_only == '/api/operator/generate':
            try:
                p = json.loads(self.rfile.read(n) if n else b'{}')
            except (ValueError, UnicodeDecodeError):
                self._send(400, json.dumps({'ok': False, 'err': 'invalid payload'}))
                return
            if not isinstance(p, dict):
                self._send(400, json.dumps({'ok': False, 'err': 'invalid payload'}))
                return
            try:
                res = self._op_generate(p)
                status = 409 if (isinstance(res, dict) and not res.get('ok') and res.get('err') == 'generation already in progress') else 200
                self._send(status, json.dumps(res))
            except Exception:
                LOGGER.exception("POST /api/operator/generate failed")
                self._send(500, json.dumps({'ok': False, 'err': 'operator generation failed'}))
            return
        if path_only == '/api/ack':
            if n < 0:
                self._send(400, json.dumps({'ok': False, 'err': 'invalid_payload'}))
                return
            if n > ACKS_MAX_BODY_BYTES:
                self._send(413, json.dumps({'ok': False, 'err': 'payload_too_large'}))
                return
            try:
                raw = self.rfile.read(n) if n else b'{}'
                p = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                self._send(400, json.dumps({'ok': False, 'err': 'invalid_json'}))
                return
            if not isinstance(p, dict):
                self._send(400, json.dumps({'ok': False, 'err': 'invalid_payload'}))
                return
            aid = p.get('id')
            if not isinstance(aid, str) or not aid.strip() or len(aid) > ACKS_MAX_ID_LEN:
                self._send(400, json.dumps({'ok': False, 'err': 'invalid_id'}))
                return
            st = p.get('state', 'ACK')
            if not isinstance(st, str) or st not in ACKS_ALLOWED_STATES:
                self._send(400, json.dumps({'ok': False, 'err': 'invalid_state'}))
                return
            try:
                d = acks_set(aid, st)
                self._send(200, json.dumps({'ok': True, 'acks': d}))
            except ValueError as e:
                if str(e) == 'ack_limit_exceeded':
                    self._send(400, json.dumps({'ok': False, 'err': 'ack_limit_exceeded'}))
                else:
                    self._send(400, json.dumps({'ok': False, 'err': 'invalid_payload'}))
            except Exception:
                LOGGER.exception("POST /api/ack failed")
                self._send(500, json.dumps({'ok': False, 'err': 'ack_write_failed'}))
            return
        if path_only == '/api/verify':
            try:
                p = json.loads(self.rfile.read(n) if n else b'{}')
                if not isinstance(p, dict):
                    self._send(400, json.dumps({'ok': False, 'err': 'invalid_payload'}))
                    return
                res = vault_verify(p.get('name', ''), '' if p.get('sha') is None else str(p.get('sha')))
                err = res.get('err')
                if err in ('invalid_name', 'invalid_path'):
                    status = 400
                elif err == 'too_large':
                    status = 413
                else:
                    status = 200
                self._send(status, json.dumps(res))
            except Exception as e:
                self._send(400, json.dumps({'ok': False, 'err': str(e)}))
            return
        if path_only == "/api/action":
            try:
                p = json.loads(self.rfile.read(n) if n else b"{}")
                if not isinstance(p, dict):
                    self._send(400, json.dumps({"ok": False, "err": "invalid payload"}))
                    return
                res = do_action(p, auth_token=authed_tok)
                try:
                    append_actlog({"ts": time.time(),
                                   "action": p.get("action"),
                                   "params": dict((k, str(v)[:80]) for k, v in p.items() if k != "action"),
                                   "result": res})
                except Exception:
                    pass
                self._send(200, json.dumps(res))
            except Exception as e:
                self._send(400, json.dumps({"ok": False, "err": str(e)}))
            return
        self._send(404, json.dumps({"ok": False, "err": "not found"}))

LAST_KIOSK_TS = [0.0]
LAST_KIOSK_MONO = [0.0]
KIOSK_SILENCE_TIMEOUT = 300
KIOSK_WAKE_GRACE_TIMEOUT = 60
KIOSK_WAKE_GRACE_SECONDS = KIOSK_WAKE_GRACE_TIMEOUT
KIOSK_CMD_TIMEOUT = 10
BACKLIGHT_BRIGHTNESS_PATH = "/sys/class/leds/lcd-backlight/brightness"
BACKLIGHT_MAX_BRIGHTNESS_PATH = "/sys/class/leds/lcd-backlight/max_brightness"


def new_kiosk_watch_state():
    return {
        "last_awake": None,
        "asleep": False,
        "asleep_kiosk_ts": 0.0,
        "wake_grace_until": None,
        "wake_grace_base_ts": None,
    }


KIOSK_WATCH_STATE = new_kiosk_watch_state()


def is_kiosk_user_agent(ua):
    if not isinstance(ua, str) or not ua:
        return False
    return "wv" in ua or "deckkiosk" in ua


def touch_kiosk_liveness(ua, now=None):
    if not is_kiosk_user_agent(ua):
        return False
    LAST_KIOSK_TS[0] = time.time() if now is None else now
    LAST_KIOSK_MONO[0] = time.monotonic()
    return True


def parse_display_awake(output):
    """Return True if Android dumpsys power reports an awake display, False if asleep/off, None if unknown."""
    if not isinstance(output, str) or not output.strip():
        return None
    wake_state = None
    disp_state = None
    m_wake = re.search(r"\bmWakefulness\s*=\s*([A-Za-z0-9_]+)", output, re.IGNORECASE)
    if m_wake:
        val = m_wake.group(1).lower()
        if val == "awake":
            wake_state = True
        elif val in ("asleep", "dozing", "dreaming"):
            wake_state = False
    m_disp = re.search(r"Display\s+Power:\s*state\s*=\s*([A-Za-z0-9_]+)", output, re.IGNORECASE)
    if m_disp:
        val = m_disp.group(1).lower()
        if val == "on":
            disp_state = True
        elif val in ("off", "doze", "doze_suspend", "on_suspend"):
            disp_state = False
    if disp_state is False or wake_state is False:
        return False
    if disp_state is True or wake_state is True:
        return True
    m_inter = re.search(r"\bm(?:Interactive|ScreenOn)\s*=\s*(true|false)\b", output, re.IGNORECASE)
    if m_inter:
        return m_inter.group(1).lower() == "true"
    return None


def is_display_awake(env=None, timeout=KIOSK_CMD_TIMEOUT, backlight_path=None):
    """Query Android display wakefulness via sysfs backlight fast path, falling back to dumpsys power."""
    path = BACKLIGHT_BRIGHTNESS_PATH if backlight_path is None else backlight_path
    if path:
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = fh.read().strip()
            val = int(raw)
        except (OSError, ValueError):
            pass
        else:
            if val == 0:
                return False
            if val > 0:
                return True
    try:
        res = subprocess.run(
            ["/system/bin/dumpsys", "power"],
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        evt("KIOSK", f"display check timeout ({timeout}s)")
        LOGGER.warning("dumpsys power timed out after %ss", timeout)
        return None
    except OSError:
        return None
    if res.returncode != 0:
        return None
    return parse_display_awake(res.stdout or "")


def _run_kiosk_cmd(cmd, env, timeout=KIOSK_CMD_TIMEOUT):
    try:
        return subprocess.run(cmd, env=env, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        evt("KIOSK", f"cmd timeout ({timeout}s): {' '.join(cmd)}")
        LOGGER.warning("kiosk command timed out after %ss: %s (%s)", timeout, cmd, e)
        return None


def kiosk_watch_step(
    last_mtime,
    env,
    idx_path=None,
    now=None,
    sleep_fn=time.sleep,
    state=None,
    wake_grace_timeout=None,
    watch_state=None,
    wake_grace=None,
):
    if idx_path is None:
        idx_path = f"{DECK_DIR}/index.html"
    legacy_watch_state = state is None and watch_state is not None
    if state is None:
        state = watch_state if watch_state is not None else new_kiosk_watch_state()
    if wake_grace_timeout is not None:
        grace_timeout = wake_grace_timeout
    elif wake_grace is not None:
        grace_timeout = wake_grace
    else:
        grace_timeout = KIOSK_WAKE_GRACE_TIMEOUT
    clear_grace_val = 0.0 if legacy_watch_state else None
    m = last_mtime
    try:
        m = os.path.getmtime(idx_path)
        hot_reload = last_mtime is not None and m != last_mtime
        if now is None:
            cur_now = time.monotonic()
            kiosk_ts = LAST_KIOSK_MONO[0]
        else:
            cur_now = now
            kiosk_ts = LAST_KIOSK_TS[0]
        elapsed = (cur_now - kiosk_ts) if kiosk_ts else 0.0
        silent = bool(kiosk_ts and elapsed > KIOSK_SILENCE_TIMEOUT)
        effective_grace = grace_timeout if (grace_timeout and grace_timeout > 0) else 0
        near_silence = bool(
            not legacy_watch_state
            and kiosk_ts
            and elapsed >= max(0, KIOSK_SILENCE_TIMEOUT - effective_grace)
        )

        if legacy_watch_state and not silent:
            state["asleep"] = False
            state["last_awake"] = None
            state["wake_grace_until"] = clear_grace_val
            state["wake_grace_base_ts"] = None

        if state.get("wake_grace_until"):
            base_ts = state.get("wake_grace_base_ts")
            if (base_ts is not None and kiosk_ts > base_ts) or cur_now >= state["wake_grace_until"]:
                state["wake_grace_until"] = clear_grace_val
                state["wake_grace_base_ts"] = None

        awake = None
        if (
            hot_reload
            or silent
            or bool(state.get("asleep"))
            or state.get("last_awake") is False
            or near_silence
        ):
            awake = is_display_awake(env=env)

        prev_awake = state.get("last_awake")
        if prev_awake is None and state.get("asleep"):
            prev_awake = False

        if awake is False:
            state["wake_grace_until"] = clear_grace_val
            state["wake_grace_base_ts"] = None
            state["last_awake"] = False
            state["asleep"] = True
            state["asleep_kiosk_ts"] = kiosk_ts
        elif awake is True:
            if prev_awake is False:
                if grace_timeout and grace_timeout > 0:
                    state["wake_grace_until"] = cur_now + grace_timeout
                    state["wake_grace_base_ts"] = kiosk_ts
                    evt("KIOSK", f"display awake (grace {int(grace_timeout)}s)")
                else:
                    state["wake_grace_until"] = clear_grace_val
                    state["wake_grace_base_ts"] = None
            state["last_awake"] = True
            state["asleep"] = False

        grace_until = state.get("wake_grace_until")
        in_wake_grace = bool(grace_until) and cur_now < grace_until

        need_restart = False
        wake_screen = False
        if hot_reload:
            need_restart = True
            wake_screen = awake is True
            evt("KIOSK", "hot-reload (index changed)")
        elif silent and awake is True and not in_wake_grace:
            need_restart = True
            wake_screen = True
            evt("KIOSK", "auto-restart (silent 5m)")

        if need_restart:
            _run_kiosk_cmd(["/system/bin/am", "force-stop", "com.local.deckkiosk"], env=env)
            LAST_KIOSK_TS[0] = time.time() if now is None else now
            LAST_KIOSK_MONO[0] = time.monotonic()
            state["asleep"] = False
            state["wake_grace_until"] = clear_grace_val
            state["wake_grace_base_ts"] = None
            sleep_fn(2)
            if wake_screen:
                _run_kiosk_cmd(["/system/bin/input", "keyevent", "224"], env=env)
                _run_kiosk_cmd(["/system/bin/wm", "dismiss-keyguard"], env=env)
            _run_kiosk_cmd(
                ["/system/bin/am", "start", "-n", "com.local.deckkiosk/.MainActivity"],
                env=env,
            )
    except Exception as e:
        evt("KIOSK", f"watch err: {e}")
    return m


def _android_cmd_env(base_env=None):
    """Build subprocess environment with /system/bin on PATH for Android wrappers."""
    env = dict(os.environ if base_env is None else base_env)
    path_val = env.get("PATH", "")
    path_parts = [p for p in path_val.split(os.pathsep) if p]
    if "/system/bin" not in path_parts:
        env["PATH"] = (
            "/system/bin" + os.pathsep + path_val if path_val else "/system/bin"
        )
    return env


def kiosk_watch_loop():
    # fixed: PATH for /system/bin tools; hot-reload on index change; freeze detect
    env = _android_cmd_env()
    idx = f"{DECK_DIR}/index.html"
    last = None
    state = new_kiosk_watch_state()
    while True:
        last = kiosk_watch_step(last, env, idx_path=idx, state=state)
        time.sleep(20)

class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    request_queue_size = 16
    _overload_write_timeout = 1.0
    _OVERLOAD_BODY = b'{"ok":false,"err":"server_busy"}'
    _OVERLOAD_RESPONSE = (
        b"HTTP/1.1 503 Service Unavailable\r\n"
        b"Content-Type: application/json\r\n"
        b"Cache-Control: no-store\r\n"
        b"Connection: close\r\n"
        + f"Content-Length: {len(_OVERLOAD_BODY)}\r\n\r\n".encode("ascii")
        + _OVERLOAD_BODY
    )

    def __init__(self, server_address, RequestHandlerClass, bind_and_activate=True, max_workers=None, max_ws_clients=None):
        if max_workers is None:
            max_workers = get_max_concurrent_requests()
        elif not isinstance(max_workers, int) or isinstance(max_workers, bool) or max_workers <= 0:
            raise ValueError("max_workers must be a positive integer")
        if max_ws_clients is None:
            max_ws_clients = get_max_ws_clients()
        elif not isinstance(max_ws_clients, int) or isinstance(max_ws_clients, bool) or max_ws_clients <= 0:
            raise ValueError("max_ws_clients must be a positive integer")
        self.max_workers = max_workers
        self.max_ws_clients = max_ws_clients
        self._sem = threading.BoundedSemaphore(max_workers)
        self._ws_sem = threading.BoundedSemaphore(max_ws_clients)
        self._thread_local = threading.local()
        super().__init__(server_address, RequestHandlerClass, bind_and_activate=bind_and_activate)

    def release_http_slot(self):
        if getattr(self._thread_local, "holds_http_slot", False):
            self._thread_local.holds_http_slot = False
            self._sem.release()
            return True
        return False

    def process_request(self, request, client_address):
        if not self._sem.acquire(blocking=False):
            try:
                request.settimeout(self._overload_write_timeout)
                request.sendall(self._OVERLOAD_RESPONSE)
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._sem.release()
            raise

    def process_request_thread(self, request, client_address):
        self._thread_local.holds_http_slot = True
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.release_http_slot()


def build_arg_parser():
    import argparse
    parser = argparse.ArgumentParser(
        description="Ghost Deck native-chroot telemetry server."
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Suppress interactive banner output (machine-readable mode).",
    )
    add_banner_args(parser)
    return parser


def emit_startup_banner(
    bind_host,
    bind_port,
    *,
    json_mode=False,
    quiet=False,
    no_banner=False,
    stream=None,
):
    print_banner(
        "deck-server",
        f"listening on {bind_host}:{bind_port}",
        stream=stream,
        json_mode=json_mode,
        quiet=quiet,
        no_banner=no_banner,
    )
    if not quiet:
        target = sys.stdout if stream is None else stream
        print(f"DECK SERVER LISTENING ON {bind_host}:{bind_port}", file=target, flush=True)


if __name__ == "__main__":
    args = build_arg_parser().parse_args()
    try:
        with open("/proc/self/oom_score_adj", "w") as f: f.write("-16")
    except Exception: pass
    bind_host = get_bind_host()
    bind_port = get_bind_port()
    try:
        init_auth_token(bind_host=bind_host)
    except Exception as e:
        print(f"DECK SERVER AUTH INIT FAILED: {e}", file=sys.stderr, flush=True)
        sys.exit(1)
    try:
        validate_bind_host(bind_host=bind_host)
    except Exception as e:
        print(f"DECK SERVER BIND REFUSED: {e}", file=sys.stderr, flush=True)
        sys.exit(1)
    threading.Thread(target=telemetry_loop, daemon=True).start()
    if HEARTBEAT_TARGET is not None:
        threading.Thread(target=heartbeat_loop, daemon=True).start()
    threading.Thread(target=kiosk_watch_loop, daemon=True).start()
    emit_startup_banner(
        bind_host,
        bind_port,
        json_mode=args.json,
        quiet=args.quiet,
        no_banner=args.no_banner,
    )
    BoundedThreadingHTTPServer((bind_host, bind_port), H).serve_forever()
