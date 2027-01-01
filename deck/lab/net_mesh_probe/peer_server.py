#!/usr/bin/env python3
"""Ephemeral dual-port peer HTTP server for Stage 2B loopback verification.

Runs inside the ephemeral ``wg-lab-peer-<pid>`` network namespace bound to
``10.99.77.2:8400`` (control) and ``10.99.77.2:8401`` (bulk) by default during
local loopback mode so Stage 2B can measure real HTTP control-plane RTT and
concurrent bulk downloads over ``wg-lab0`` without modifying production
``deck/deck_server.py`` or relying on server-side ``IP_TOS`` socket marking.

Dual-port separation contract:
- Control port (default ``:8400``): serves ``GET /api/meta`` (200 JSON) so HTB
  ``sport 8400`` rules classify control replies into priority class ``1:10``
  without requiring server-side ``IP_TOS`` socket options.
- Bulk port (default ``:8401``): serves ``GET /bulk`` (and ``/ring/*``) with
  unmarked sockets so bulk downloads fall through to HTB default class ``1:20``.

Stdlib-only, offline-first, zero external network calls.
"""

from __future__ import annotations

import argparse
import http.server
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Sequence

if __package__ in (None, ""):  # pragma: no cover - direct netns script execution
    _pkg_dir = os.path.dirname(os.path.abspath(__file__))
    _lab_dir = os.path.dirname(_pkg_dir)
    _repo_root = os.path.dirname(os.path.dirname(_lab_dir))
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

CONTROL_IP_TOS = 0x10  # IPTOS_LOWDELAY
BULK_IP_TOS = 0x00
DEFAULT_CONTROL_PORT = 8400
DEFAULT_BULK_PORT = 8401
DEFAULT_CONTROL_PATH = "/api/meta"
DEFAULT_BULK_PATH = "/bulk"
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
    """Threaded stdlib HTTP server carrying route mode and bulk payload configuration."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[http.server.BaseHTTPRequestHandler],
        *,
        bulk_bytes: int = DEFAULT_BULK_BYTES,
        role: str = "both",
    ) -> None:
        self.bulk_bytes = max(1, int(bulk_bytes))
        self.role = role  # "control", "bulk", or "both"
        self.last_route_tos: Dict[str, int] = {}
        super().__init__(server_address, handler_cls)


class PeerHTTPHandler(http.server.BaseHTTPRequestHandler):
    """Serves ``/api/meta`` on the control listener and ``/bulk`` (and ``/ring/*``) on the bulk listener."""

    protocol_version = "HTTP/1.1"

    def _role(self) -> str:
        if isinstance(self.server, PeerHTTPServer):
            return self.server.role
        return "both"

    def _bound_port(self) -> int:
        try:
            return int(self.server.server_address[1])
        except (AttributeError, IndexError, TypeError, ValueError):
            return 0

    def _apply_tos(self, route_key: str, tos: int) -> None:
        _set_socket_tos(self.connection, tos)
        if isinstance(self.server, PeerHTTPServer):
            self.server.last_route_tos[route_key] = tos

    def do_GET(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path or "/"
        role = self._role()

        if path == DEFAULT_CONTROL_PATH and role in ("control", "both"):
            if role == "both":
                self._apply_tos(path, CONTROL_IP_TOS)
            body = json.dumps(
                {
                    "ok": True,
                    "peer": "wg-lab-peer",
                    "route": path,
                    "port": self._bound_port(),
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

        if (path == DEFAULT_BULK_PATH or path.startswith("/ring/")) and role in ("bulk", "both"):
            if role == "both":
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

        if role == "both":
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


class DualPortPeerHTTPServer:
    """Coordinated dual-port HTTP server binding control (:8400) and bulk (:8401) in one process."""

    def __init__(
        self,
        host: str,
        control_port: int = DEFAULT_CONTROL_PORT,
        bulk_port: int = DEFAULT_BULK_PORT,
        *,
        bulk_bytes: int = DEFAULT_BULK_BYTES,
    ) -> None:
        c_port = int(control_port)
        b_port = int(bulk_port)
        if c_port != 0 and c_port == b_port:
            raise ValueError(f"control_port and bulk_port must be distinct (got {c_port})")

        self.control_server = PeerHTTPServer(
            (host, c_port),
            PeerHTTPHandler,
            bulk_bytes=bulk_bytes,
            role="control",
        )
        try:
            self.bulk_server = PeerHTTPServer(
                (host, b_port),
                PeerHTTPHandler,
                bulk_bytes=bulk_bytes,
                role="bulk",
            )
        except BaseException:
            self.control_server.server_close()
            raise

        self.bind_host: str = str(self.control_server.server_address[0])
        self.control_port: int = int(self.control_server.server_address[1])
        self.bulk_port: int = int(self.bulk_server.server_address[1])
        self._bulk_thread: Optional[threading.Thread] = None

    def serve_forever(self, poll_interval: float = 0.2) -> None:
        """Serve both control and bulk listeners until ``shutdown()`` is called."""
        self._bulk_thread = threading.Thread(
            target=self.bulk_server.serve_forever,
            kwargs={"poll_interval": poll_interval},
            daemon=True,
        )
        self._bulk_thread.start()
        try:
            self.control_server.serve_forever(poll_interval=poll_interval)
        finally:
            self.bulk_server.shutdown()
            if self._bulk_thread is not None:
                self._bulk_thread.join(timeout=2.0)

    def shutdown(self) -> None:
        """Stop both listeners cleanly."""
        self.control_server.shutdown()
        self.bulk_server.shutdown()
        if self._bulk_thread is not None:
            self._bulk_thread.join(timeout=2.0)

    def server_close(self) -> None:
        """Close both listening sockets."""
        try:
            self.control_server.server_close()
        finally:
            self.bulk_server.server_close()


def create_peer_http_server(
    host: str,
    port: int,
    *,
    bulk_bytes: int = DEFAULT_BULK_BYTES,
    role: str = "both",
) -> PeerHTTPServer:
    """Create and bind a single-port ``PeerHTTPServer`` on ``(host, port)``."""
    return PeerHTTPServer((host, int(port)), PeerHTTPHandler, bulk_bytes=bulk_bytes, role=role)


def create_dual_port_peer_http_server(
    host: str,
    control_port: int = DEFAULT_CONTROL_PORT,
    bulk_port: int = DEFAULT_BULK_PORT,
    *,
    bulk_bytes: int = DEFAULT_BULK_BYTES,
) -> DualPortPeerHTTPServer:
    """Create and bind a ``DualPortPeerHTTPServer`` on ``control_port`` and ``bulk_port``."""
    return DualPortPeerHTTPServer(
        host,
        control_port=control_port,
        bulk_port=bulk_port,
        bulk_bytes=bulk_bytes,
    )


def build_peer_server_command(
    *,
    ip_path: str,
    peer_netns: str,
    bind_host: str,
    port: int = DEFAULT_CONTROL_PORT,
    bulk_port: int = DEFAULT_BULK_PORT,
    ready_file: Optional[str] = None,
    bulk_bytes: int = DEFAULT_BULK_BYTES,
    python_exe: str = sys.executable,
    script_path: Optional[str] = None,
) -> List[str]:
    """Build the ``ip netns exec`` command to launch the dual-port peer HTTP server."""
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
        "--bulk-port",
        str(int(bulk_port)),
        "--bulk-bytes",
        str(int(bulk_bytes)),
    ]
    if ready_file:
        cmd.extend(["--ready-file", ready_file])
    return cmd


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
    port: int = DEFAULT_CONTROL_PORT,
    bulk_port: int = DEFAULT_BULK_PORT,
    runtime_dir: str,
    bulk_bytes: int = DEFAULT_BULK_BYTES,
    startup_timeout_s: float = 5.0,
    registered_pids: Optional[List[int]] = None,
    registered_files: Optional[List[str]] = None,
    python_exe: str = sys.executable,
) -> Dict[str, Any]:
    """Spawn the dual-port peer HTTP server inside ``peer_netns`` and wait for readiness."""
    os.makedirs(runtime_dir, mode=0o700, exist_ok=True)
    tag = f"{os.getpid()}_{int(time.time() * 1000)}"
    ready_file = os.path.join(runtime_dir, f".peer_server_ready_{tag}.json")
    if registered_files is not None and ready_file not in registered_files:
        registered_files.append(ready_file)

    cmd = build_peer_server_command(
        ip_path=ip_path,
        peer_netns=peer_netns,
        bind_host=bind_host,
        port=port,
        bulk_port=bulk_port,
        ready_file=ready_file,
        bulk_bytes=bulk_bytes,
        python_exe=python_exe,
    )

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
            "control_port": int(port),
            "bulk_port": int(bulk_port),
            "peer_netns": peer_netns,
            "ready_file": ready_file,
            "cmd": cmd,
            "error": str(exc),
        }

    def _track_pid(pid: int) -> None:
        if pid > 0 and registered_pids is not None and pid not in registered_pids:
            registered_pids.append(pid)

    _track_pid(proc.pid)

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
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except OSError:
                    pass
            resolved_ctrl_port = int(ready_data.get("control_port") or ready_data.get("port") or port)
            resolved_bulk_port = int(ready_data.get("bulk_port") or bulk_port)
            return {
                "ok": True,
                "pid": ready_pid,
                "spawned_pid": proc.pid,
                "bind_host": str(ready_data.get("host") or bind_host),
                "port": resolved_ctrl_port,
                "control_port": resolved_ctrl_port,
                "bulk_port": resolved_bulk_port,
                "peer_netns": peer_netns,
                "ready_file": ready_file,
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
            return {
                "ok": False,
                "pid": None,
                "bind_host": bind_host,
                "port": int(port),
                "control_port": int(port),
                "bulk_port": int(bulk_port),
                "peer_netns": peer_netns,
                "ready_file": ready_file,
                "cmd": cmd,
                "error": stderr_text or f"peer server exited early (rc={rc})",
            }
        time.sleep(0.02)

    # Timed out waiting for readiness — terminate spawned process cleanly.
    try:
        proc.terminate()
        proc.wait(timeout=1.0)
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except (OSError, subprocess.TimeoutExpired):
            pass
    if proc.stderr is not None:
        try:
            proc.stderr.close()
        except OSError:
            pass
    return {
        "ok": False,
        "pid": None,
        "bind_host": bind_host,
        "port": int(port),
        "control_port": int(port),
        "bulk_port": int(bulk_port),
        "peer_netns": peer_netns,
        "ready_file": ready_file,
        "cmd": cmd,
        "error": f"peer server did not become ready within {startup_timeout_s}s",
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Ephemeral dual-port loopback peer HTTP server for net_mesh_probe."
    )
    parser.add_argument("--bind", default="10.99.77.2", help="IP address to bind (default: 10.99.77.2).")
    parser.add_argument(
        "--port",
        "--control-port",
        dest="control_port",
        type=int,
        default=DEFAULT_CONTROL_PORT,
        help=f"Control TCP port to bind for {DEFAULT_CONTROL_PATH} (default: {DEFAULT_CONTROL_PORT}).",
    )
    parser.add_argument(
        "--bulk-port",
        type=int,
        default=DEFAULT_BULK_PORT,
        help=f"Bulk TCP port to bind for {DEFAULT_BULK_PATH} (default: {DEFAULT_BULK_PORT}).",
    )
    parser.add_argument(
        "--bulk-bytes",
        type=int,
        default=DEFAULT_BULK_BYTES,
        help=f"Payload size in bytes for {DEFAULT_BULK_PATH} (default: {DEFAULT_BULK_BYTES}).",
    )
    parser.add_argument(
        "--ready-file",
        default=None,
        help="Optional JSON file path written atomically once both server sockets are listening.",
    )
    args = parser.parse_args(argv)

    server = create_dual_port_peer_http_server(
        args.bind,
        control_port=args.control_port,
        bulk_port=args.bulk_port,
        bulk_bytes=args.bulk_bytes,
    )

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
        _write_ready_file_atomic(
            args.ready_file,
            {
                "pid": os.getpid(),
                "host": server.bind_host,
                "port": server.control_port,
                "control_port": server.control_port,
                "bulk_port": server.bulk_port,
            },
        )

    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":  # pragma: no cover - spawned inside peer netns
    sys.exit(main())
