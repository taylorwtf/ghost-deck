"""HTTP request handler and route dispatch for Ghost Deck."""

from http.server import BaseHTTPRequestHandler
import json
import mimetypes
import os
import time
from urllib.parse import parse_qs, unquote, urlparse

from . import actions, auth, config, exports, ha_proxy, telemetry, websocket
from .logging_util import RateLimitedLogger

_LOG = RateLimitedLogger("deck.handler", interval=60.0)

_STATIC_MIME = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".woff2": "font/woff2",
    ".html": "text/html; charset=utf-8",
}


class H(BaseHTTPRequestHandler):
    def _is_ha_authorized(self):
        return ha_proxy.is_ha_authorized(self)

    def _client_is_loopback(self):
        return auth.client_is_loopback(self)

    def _allowed_hostnames(self):
        return auth.allowed_hostnames(self)

    def _parse_host_header(self, host_hdr):
        return auth.parse_host_header(host_hdr)

    def _check_host(self):
        return auth.check_host(self)

    def _check_origin_and_host(self):
        return auth.check_origin_and_host(self)

    def _extract_auth_token(self, allow_query_token=False):
        return auth.extract_auth_token(self, allow_query_token=allow_query_token)

    def _require_auth(self, allow_query_token=False):
        return auth.require_auth(self, allow_query_token=allow_query_token)

    @staticmethod
    def _is_protected_path(path_only):
        return auth.is_protected_path(path_only)

    def ha_proxy(self, body=None):
        ha_proxy.handle_ha_proxy(self, body=body)

    def log_message(self, *args):
        pass

    def _ws(self):
        websocket.handle_ws(self)

    def _send(self, code, body, ctype="application/json", extra_headers=None):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _send_file_range(self, fp):
        if not os.path.isfile(fp):
            self._send(404, b"not found", "text/plain")
            return
        sz = os.path.getsize(fp)
        ext = os.path.splitext(fp)[1].lower()
        ctype = (
            {
                ".mp4": "video/mp4",
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".webp": "image/webp",
                ".json": "application/json",
            }.get(ext)
            or mimetypes.guess_type(fp)[0]
            or "application/octet-stream"
        )
        rng = self.headers.get("Range")
        start, end = 0, sz - 1
        status = 200
        if rng and rng.startswith("bytes="):
            try:
                spec = rng.split("=", 1)[1].split(",")[0].strip()
                a, b = spec.split("-", 1)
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
            except ValueError as exc:
                _LOG.debug("send_file_range.parse", exc, context=rng)
                start, end, status = 0, sz - 1, 200
        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "public, max-age=3600")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{sz}")
        self.send_header("Content-Length", str(length))
        self.end_headers()
        with open(fp, "rb") as f:
            f.seek(start)
            rem = length
            while rem > 0:
                chunk = f.read(min(65536, rem))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except BrokenPipeError:
                    break
                rem -= len(chunk)

    def _send_static(self, path_only):
        rel = unquote(path_only[len("/static/"):])
        if not rel or "\x00" in rel or rel.startswith("/") or "\\" in rel:
            self._send(403, b"forbidden", "text/plain")
            return
        parts = rel.split("/")
        if any(part in ("", ".", "..") for part in parts):
            self._send(403, b"forbidden", "text/plain")
            return
        static_root = os.path.realpath(config.STATIC_DIR)
        candidate = os.path.realpath(os.path.join(static_root, *parts))
        try:
            in_root = os.path.commonpath([static_root, candidate]) == static_root and candidate != static_root
        except ValueError:
            in_root = False
        if not in_root:
            self._send(403, b"forbidden", "text/plain")
            return
        if not os.path.isfile(candidate):
            self._send(404, b"not found", "text/plain")
            return
        ext = os.path.splitext(candidate)[1].lower()
        ctype = _STATIC_MIME.get(ext) or mimetypes.guess_type(candidate)[0] or "application/octet-stream"
        try:
            with open(candidate, "rb") as fh:
                self._send(200, fh.read(), ctype)
        except OSError as exc:
            _LOG.warning("send_static.read", exc, context=candidate)
            self._send(404, b"not found", "text/plain")

    def _track_kiosk_ua(self):
        ua = self.headers.get("User-Agent", "") or ""
        if "wv" in ua or "deckkiosk" in ua:
            config.LAST_KIOSK_TS[0] = time.time()
        if ua and ua not in dict(config.STATE.get("_uas", {})):
            config.STATE.setdefault("_uas", {})[ua] = 1
            print("WEBVIEW-UA:", ua, flush=True)

    def do_GET(self):
        path_only = self.path.split("?", 1)[0]
        if not self._check_host():
            return
        if path_only == "/ws":
            self._ws()
            return
        authed_tok = None
        if self._is_protected_path(path_only):
            authed_tok = self._require_auth(allow_query_token=False)
            if not authed_tok:
                return
        self._track_kiosk_ua()

        if path_only in ("/", "/index.html"):
            try:
                with open(f"{config.DECK_DIR}/index.html", "rb") as fh:
                    body = fh.read()
                extra = {}
                tok = self._extract_auth_token(allow_query_token=False)
                if not tok and self._client_is_loopback():
                    tok = auth.get_active_auth_token()
                if tok:
                    body = auth._inject_deck_token_meta(body, tok)
                    extra["Set-Cookie"] = f"deck_token={tok}; Path=/; SameSite=Strict"
                self._send(200, body, "text/html", extra_headers=extra)
            except OSError as exc:
                _LOG.warning("do_GET.index", exc)
                self._send(500, b"index.html missing")
        elif path_only.startswith("/static/"):
            self._send_static(path_only)
        elif path_only == "/api/telemetry":
            self._send(200, json.dumps(telemetry.telemetry()))
        elif path_only.startswith("/assets/"):
            name = os.path.basename(path_only)
            self._send_file_range(os.path.join(config.DECK_DIR, "assets", name))
        elif path_only == "/api/operator/list":
            self._send(200, json.dumps(actions.op_list()))
        elif path_only == "/map":
            ha_proxy.handle_map_redirect(self, authed_tok)
        elif path_only == "/api/wifi":
            self._send(200, json.dumps(telemetry.wifi_rows(40)))
        elif path_only == "/api/ring":
            self._send(200, json.dumps(telemetry.ring_files()))
        elif path_only == "/api/estate":
            self._send(200, json.dumps(telemetry.estate()))
        elif path_only == "/api/heat":
            self._send(200, json.dumps(telemetry.heat()))
        elif path_only == "/api/atlas":
            self._send(200, json.dumps(telemetry.atlas()))
        elif path_only == "/api/lte_truth":
            self._send(200, json.dumps(telemetry.lte_truth()))
        elif path_only == "/api/acks":
            self._send(200, json.dumps(telemetry.acks_get()))
        elif path_only == "/api/vault":
            self._send(200, json.dumps(exports.vault()))
        elif path_only == "/api/alerts_export":
            self._send(200, json.dumps(exports.alerts_export()))
        elif path_only == "/api/actlog":
            self._send(200, json.dumps(telemetry.actlog_tail()))
        elif path_only == "/api/field_prov":
            self._send(200, json.dumps(telemetry.field_prov()))
        elif path_only.startswith("/ring/"):
            name = os.path.basename(path_only)
            if name.startswith("usb__"):
                fp = os.path.join(config.USB_RING, name[5:])
            else:
                fp = os.path.join(config.RING_DIR, name)
            try:
                with open(fp, "rb") as fh:
                    self._send(200, fh.read(), "application/octet-stream")
            except OSError as exc:
                _LOG.debug("do_GET.ring", exc, context=fp)
                self._send(404, b"{}")
        elif path_only.startswith("/api/export/"):
            kind = path_only.split("/")[-1]
            if kind == "geojson":
                self._send(200, exports.geojson_export(), "application/geo+json")
            elif kind in ("wifi", "cells", "events", "gnss"):
                self._send(200, exports.csv_export(kind), "text/csv")
            else:
                self._send(404, b"{}")
        elif path_only.startswith("/fonts/"):
            name = os.path.basename(path_only)
            try:
                with open(f"{config.DECK_DIR}/fonts/{name}", "rb") as fh:
                    self._send(200, fh.read(), "font/woff2")
            except OSError as exc:
                _LOG.debug("do_GET.fonts", exc, context=name)
                self._send(404, b"")
        elif path_only == "/api/stage2":
            try:
                self._send(200, json.dumps(telemetry.s2_bundle()))
            except Exception as e:
                _LOG.warning("do_GET.stage2", e)
                self._send(200, '{"error": "%s"}' % e)
        elif path_only == "/api/exports":
            try:
                self._send(200, json.dumps(exports.list_exports()))
            except Exception as e:
                _LOG.warning("do_GET.exports", e)
                self._send(200, '{"error": "%s"}' % e)
        elif path_only.startswith("/api/exportfile"):
            try:
                q = parse_qs(urlparse(self.path).query)
                d = q.get("dir", [""])[0]
                t = q.get("table", [""])[0]
                data = exports.read_export_file(d, t)
                if data is None:
                    self._send(404, b"")
                    return
                self._send(200, data, "text/csv; charset=utf-8")
            except OSError as exc:
                _LOG.debug("do_GET.exportfile", exc)
                self._send(404, b"")
        elif path_only.startswith("/api/contact"):
            self.contact_api()
        elif path_only.startswith("/api/hists"):
            self.hists_api()
        elif path_only == "/api/field":
            try:
                self._send(200, json.dumps(telemetry.field_bundle()))
            except Exception as e:
                _LOG.warning("do_GET.field", e)
                self._send(200, '{"error": "%s"}' % e)
        elif path_only == "/api/insights":
            try:
                self._send(200, json.dumps(telemetry.insights_bundle()))
            except Exception as e:
                _LOG.warning("do_GET.insights", e)
                self._send(200, '{"error": "%s"}' % e)
        elif path_only == "/api/meta":
            self.meta_api()
        elif path_only.startswith("/api/hist"):
            try:
                self._send(200, json.dumps(telemetry.hist_bundle()))
            except Exception as e:
                _LOG.warning("do_GET.hist", e)
                self._send(200, '{"error": "%s"}' % e)
        elif path_only == "/api/logs":
            self._send(200, json.dumps({"lines": telemetry.tail_logs()}))
        elif path_only.startswith("/map/"):
            ha_proxy.handle_map_route(self, path_only, authed_tok)
        elif path_only.startswith("/ham/"):
            if not self._is_ha_authorized():
                self._send(403, json.dumps({"ok": False, "err": "forbidden"}))
                return
            self.ha_proxy()
        else:
            self._send(404, b"{}")

    def contact_api(self):
        q = parse_qs(urlparse(self.path).query)
        key = (q.get("key") or [""])[0]
        if not key:
            self._send(400, '{"err":"key"}')
            return
        self._send(200, json.dumps(telemetry.contact_data(key)))

    def hists_api(self, mins=40):
        q = parse_qs(urlparse(self.path).query)
        try:
            mins = max(40, min(1440, int((q.get("mins") or [40])[0])))
        except ValueError:
            mins = 40
        self._send(200, json.dumps(telemetry.hists_data(mins=mins)))

    def meta_api(self):
        self._send(200, json.dumps(telemetry.meta_data()))

    def do_POST(self):
        if not self._check_origin_and_host():
            return
        authed_tok = self._require_auth(allow_query_token=False)
        if not authed_tok:
            return
        n = int(self.headers.get("Content-Length", 0))
        path_only = self.path.split("?", 1)[0]
        if path_only.startswith("/ham/"):
            if not self._is_ha_authorized():
                self._send(403, json.dumps({"ok": False, "err": "forbidden"}))
                return
            self.ha_proxy(body=self.rfile.read(n) if n else None)
            return
        if path_only == "/api/operator/select":
            try:
                p = json.loads(self.rfile.read(n) if n else b"{}")
                self._send(200, json.dumps(actions.op_select(p)))
            except Exception as e:
                _LOG.warning("do_POST.operator_select", e)
                self._send(400, json.dumps({"ok": False, "err": str(e)}))
            return
        if path_only == "/api/operator/generate":
            try:
                p = json.loads(self.rfile.read(n) if n else b"{}")
                self._send(200, json.dumps(actions.op_generate(p)))
            except Exception as e:
                _LOG.warning("do_POST.operator_generate", e)
                self._send(500, json.dumps({"ok": False, "err": str(e)}))
            return
        if path_only == "/api/ack":
            try:
                p = json.loads(self.rfile.read(n) if n else b"{}")
                self._send(200, json.dumps(actions.ack_set(p)))
            except Exception as e:
                _LOG.warning("do_POST.ack", e)
                self._send(400, json.dumps({"ok": False, "err": str(e)}))
            return
        if path_only == "/api/verify":
            try:
                p = json.loads(self.rfile.read(n) if n else b"{}")
                self._send(200, json.dumps(exports.vault_verify(str(p.get("name", "")), str(p.get("sha", "")))))
            except Exception as e:
                _LOG.warning("do_POST.verify", e)
                self._send(400, json.dumps({"ok": False, "err": str(e)}))
            return
        try:
            p = json.loads(self.rfile.read(n))
            res = actions.do_action(p, auth_token=authed_tok)
            actions.append_actlog(p, res)
            self._send(200, json.dumps(res))
        except Exception as e:
            _LOG.warning("do_POST.action", e)
            self._send(400, json.dumps({"ok": False, "err": str(e)}))
