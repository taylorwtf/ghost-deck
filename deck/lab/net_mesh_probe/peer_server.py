#!/usr/bin/env python3
"""Ephemeral TOS-marked peer HTTP server for Stage 2B loopback verification.

Runs inside the ephemeral ``wg-lab-peer-<pid>`` network namespace bound to
``10.99.77.2:8400`` (by default) during local loopback mode so Stage 2B can
measure real HTTP control-plane RTT and concurrent bulk downloads over
``wg-lab0`` without modifying production ``deck/deck_server.py``.

Per-route ``IP_TOS`` contract (same port ``:8400``):
- ``/api/meta``: sets ``IP_TOS = 0x10`` (``CONTROL_IP_TOS`` / ``IPTOS_LOWDELAY``)
  on the response socket so server replies match HTB priority class ``1:10``.
- ``/ring/bench.bin`` (and any ``/ring/*`` path): sets ``IP_TOS = 0x00``
  (``BULK_IP_TOS``) so bulk replies fall through to HTB default class ``1:20``.

Stdlib-only, offline-first, zero external network calls.
"""

from __future__ import annotations

import argparse
import errno
import http.server
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Sequence

if __package__ in (None, ""):  # pragma: no cover - direct netns script execution
    _pkg_dir = os.path.dirname(os.path.abspath(__file__))
    _lab_dir = os.path.dirname(_pkg_dir)
    _repo_root = os.path.dirname(os.path.dirname(_lab_dir))
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

CONTROL_IP_TOS = 0x10  # IPTOS_LOWDELAY
BULK_IP_TOS = 0x00
DEFAULT_CONTROL_PATH = "/api/meta"
DEFAULT_BULK_PATH = "/ring/bench.bin"
DEFAULT_BULK_BYTES = 1024 * 1024  # 1 MiB deterministic payload per GET
_CHUNK_SIZE = 65536


def _set_socket_tos(sock: socket.socket, tos: int) -> bool:
    """Apply ``IP_TOS`` on an IPv4 socket; return True on success."""
    try:
        if sock.family == socket.AF_INET:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, int(tos))
            return True
    except OSError:
        return False
    return False


class PeerHTTPServer(http.server.ThreadingHTTPServer):
    """Threaded stdlib HTTP server carrying bulk payload configuration."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[http.server.BaseHTTPRequestHandler],
        *,
        bulk_bytes: int = DEFAULT_BULK_BYTES,
    ) -> None:
        self.bulk_bytes = max(1, int(bulk_bytes))
        self.last_route_tos: Dict[str, int] = {}
        super().__init__(server_address, handler_cls)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(
            exc,
            (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError),
        ):
            return
        if isinstance(exc, OSError) and exc.errno in (
            errno.EPIPE,
            errno.ECONNRESET,
            errno.ECONNABORTED,
            errno.ENOTCONN,
            errno.ESHUTDOWN,
        ):
            return
        super().handle_error(request, client_address)


class PeerHTTPHandler(http.server.BaseHTTPRequestHandler):
    """Serves TOS-marked ``/api/meta`` (0x10) and unmarked ``/ring/bench.bin`` (0x00)."""

    protocol_version = "HTTP/1.1"

    def _apply_tos(self, route_key: str, tos: int) -> None:
        _set_socket_tos(self.connection, tos)
        if isinstance(self.server, PeerHTTPServer):
            self.server.last_route_tos[route_key] = tos

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path or "/"

        if path == DEFAULT_CONTROL_PATH:
            self._apply_tos(path, CONTROL_IP_TOS)
            body = json.dumps(
                {
                    "ok": True,
                    "peer": "wg-lab-peer",
                    "route": path,
                    "ip_tos": hex(CONTROL_IP_TOS),
                },
                sort_keys=True,
            ).encode("utf-8")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            return

        if path == DEFAULT_BULK_PATH or path.startswith("/ring/"):
            self._apply_tos(path, BULK_IP_TOS)
            total_bytes = (
                self.server.bulk_bytes
                if isinstance(self.server, PeerHTTPServer)
                else DEFAULT_BULK_BYTES
            )
            chunk = b"G" * min(_CHUNK_SIZE, total_bytes)
            try:
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(total_bytes))
                self.send_header("Connection", "close")
                self.end_headers()
                remaining = total_bytes
                while remaining > 0:
                    to_send = chunk if remaining >= len(chunk) else chunk[:remaining]
                    self.wfile.write(to_send)
                    remaining -= len(to_send)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return
            return

        self._apply_tos(path, BULK_IP_TOS)
        not_found = b'{"error":"not_found"}'
        try:
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(not_found)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(not_found)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def log_message(self, _fmt: str, *_args: Any) -> None:
        return


def create_peer_http_server(
    host: str,
    port: int,
    *,
    bulk_bytes: int = DEFAULT_BULK_BYTES,
) -> PeerHTTPServer:
    """Create and bind a ``PeerHTTPServer`` on ``(host, port)``."""
    return PeerHTTPServer((host, int(port)), PeerHTTPHandler, bulk_bytes=bulk_bytes)


def build_peer_server_command(
    *,
    ip_path: str,
    peer_netns: str,
    bind_host: str,
    port: int,
    ready_file: Optional[str] = None,
    bulk_bytes: int = DEFAULT_BULK_BYTES,
    run_token: Optional[str] = None,
    python_exe: str = sys.executable,
    script_path: Optional[str] = None,
) -> List[str]:
    """Build the ``ip netns exec`` command to launch the peer HTTP server."""
    script = script_path or os.path.abspath(__file__)
    cmd: List[str] = [
        ip_path,
        "netns",
        "exec",
        peer_netns,
        python_exe,
        script,
        "--bind",
        bind_host,
        "--port",
        str(int(port)),
        "--bulk-bytes",
        str(int(bulk_bytes)),
    ]
    if ready_file:
        cmd.extend(["--ready-file", ready_file])
    if run_token:
        cmd.extend(["--run-token", str(run_token)])
    return cmd


def _redirect_stderr_to_devnull() -> None:
    """Redirect fd 2 (stderr) to ``os.devnull`` so closing the startup pipe never raises EPIPE."""
    try:
        sys.stderr.flush()
    except Exception:
        pass
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    try:
        os.dup2(devnull_fd, 2)
    finally:
        if devnull_fd != 2:
            os.close(devnull_fd)


def _write_ready_file_atomic(path: str, payload: Dict[str, Any]) -> None:
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp_path = f"{abs_path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, sort_keys=True)
        fh.flush()
    os.replace(tmp_path, abs_path)


def start_peer_http_server(
    *,
    ip_path: str,
    peer_netns: str,
    bind_host: str,
    port: int,
    runtime_dir: str,
    bulk_bytes: int = DEFAULT_BULK_BYTES,
    startup_timeout_s: float = 5.0,
    registered_pids: Optional[List[int]] = None,
    registered_files: Optional[List[str]] = None,
    run_token: Optional[str] = None,
    sync_plan: Optional[Callable[[], Any]] = None,
    python_exe: str = sys.executable,
) -> Dict[str, Any]:
    """Spawn the TOS-marked peer HTTP server inside ``peer_netns`` and wait for readiness."""
    os.makedirs(runtime_dir, mode=0o700, exist_ok=True)
    tag = f"{os.getpid()}_{int(time.time() * 1000)}"
    ready_file = os.path.join(runtime_dir, f".peer_server_ready_{tag}.json")
    if registered_files is not None and ready_file not in registered_files:
        registered_files.append(ready_file)

    effective_run_token = (
        str(run_token).strip()
        if run_token is not None and str(run_token).strip()
        else f"netmesh-{os.getpid()}-{secrets.token_hex(8)}"
    )

    cmd = build_peer_server_command(
        ip_path=ip_path,
        peer_netns=peer_netns,
        bind_host=bind_host,
        port=port,
        ready_file=ready_file,
        bulk_bytes=bulk_bytes,
        run_token=effective_run_token,
        python_exe=python_exe,
    )

    def _sync() -> None:
        if sync_plan is not None:
            try:
                sync_plan()
            except Exception:
                pass

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        return {
            "ok": False,
            "pid": None,
            "bind_host": bind_host,
            "port": int(port),
            "peer_netns": peer_netns,
            "ready_file": ready_file,
            "run_token": effective_run_token,
            "cmd": cmd,
            "error": str(exc),
        }

    def _track_pid(pid: int) -> None:
        if pid > 0 and registered_pids is not None and pid not in registered_pids:
            registered_pids.append(pid)

    def _untrack_pid(pid: int) -> None:
        if registered_pids is not None:
            while pid in registered_pids:
                registered_pids.remove(pid)

    _track_pid(proc.pid)
    _sync()

    deadline = time.monotonic() + max(0.2, float(startup_timeout_s))
    while time.monotonic() < deadline:
        if os.path.exists(ready_file):
            try:
                with open(ready_file, "r", encoding="utf-8") as fh:
                    ready_data = json.load(fh)
            except (OSError, ValueError):
                time.sleep(0.02)
                continue
            ready_pid = int(ready_data.get("pid") or proc.pid)
            _track_pid(ready_pid)
            _sync()
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except OSError:
                    pass
            return {
                "ok": True,
                "pid": ready_pid,
                "spawned_pid": proc.pid,
                "bind_host": str(ready_data.get("host") or bind_host),
                "port": int(ready_data.get("port") or port),
                "peer_netns": peer_netns,
                "ready_file": ready_file,
                "run_token": effective_run_token,
                "cmd": cmd,
                "error": None,
            }

        rc = proc.poll()
        if rc is not None:
            stderr_text = ""
            if proc.stderr is not None:
                try:
                    stderr_text = (proc.stderr.read() or "").strip()
                    proc.stderr.close()
                except OSError:
                    pass
            _untrack_pid(proc.pid)
            _sync()
            return {
                "ok": False,
                "pid": None,
                "bind_host": bind_host,
                "port": int(port),
                "peer_netns": peer_netns,
                "ready_file": ready_file,
                "run_token": effective_run_token,
                "cmd": cmd,
                "error": stderr_text or f"peer server exited early (rc={rc})",
            }
        time.sleep(0.02)

    # Timed out waiting for readiness — terminate session process group cleanly.
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = proc.pid

    try:
        if pgid > 0 and pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGTERM)
        else:
            proc.terminate()
    except ProcessLookupError:
        pass
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass

    reaped = False
    try:
        proc.wait(timeout=1.0)
        reaped = True
    except subprocess.TimeoutExpired:
        try:
            if pgid > 0 and pgid != os.getpgrp():
                os.killpg(pgid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=1.0)
            reaped = True
        except subprocess.TimeoutExpired:
            pass

    if proc.stderr is not None:
        try:
            proc.stderr.close()
        except OSError:
            pass
    if reaped or proc.poll() is not None:
        _untrack_pid(proc.pid)
        _sync()
    return {
        "ok": False,
        "pid": None,
        "bind_host": bind_host,
        "port": int(port),
        "peer_netns": peer_netns,
        "ready_file": ready_file,
        "run_token": effective_run_token,
        "cmd": cmd,
        "error": f"peer server did not become ready within {startup_timeout_s}s",
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ephemeral TOS-marked loopback peer HTTP server for net_mesh_probe."
    )
    parser.add_argument("--bind", default="10.99.77.2", help="IP address to bind (default: 10.99.77.2).")
    parser.add_argument("--port", type=int, default=8400, help="TCP port to bind (default: 8400).")
    parser.add_argument(
        "--bulk-bytes",
        type=int,
        default=DEFAULT_BULK_BYTES,
        help=f"Payload size in bytes for {DEFAULT_BULK_PATH} (default: {DEFAULT_BULK_BYTES}).",
    )
    parser.add_argument(
        "--ready-file",
        default=None,
        help="Optional JSON file path written atomically once the server socket is listening.",
    )
    parser.add_argument(
        "--run-token",
        default=None,
        help="Optional per-run token embedded in argv for process identity verification during teardown.",
    )
    args = parser.parse_args(argv)

    server = create_peer_http_server(args.bind, args.port, bulk_bytes=args.bulk_bytes)
    bound_host, bound_port = server.server_address[:2]

    shutdown_started = threading.Event()

    def _handle_stop(_signum: int, _frame: Any) -> None:
        if not shutdown_started.is_set():
            shutdown_started.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _handle_stop)
        except ValueError:
            pass

    if args.ready_file:
        _redirect_stderr_to_devnull()
        ready_payload: Dict[str, Any] = {
            "pid": os.getpid(),
            "host": str(bound_host),
            "port": int(bound_port),
        }
        if args.run_token:
            ready_payload["run_token"] = str(args.run_token)
        _write_ready_file_atomic(args.ready_file, ready_payload)

    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover - spawned inside peer netns
    sys.exit(main())
