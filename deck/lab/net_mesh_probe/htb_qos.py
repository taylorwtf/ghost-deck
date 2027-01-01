"""Stage 2B ephemeral HTB QoS verification and real latency/throughput benchmark.

Safety guardrails:
- Target interface defaults to ``wg-lab0``.
- Strictly forbids mutating ``wlan*``, ``rmnet_data*``, and ``rmnet*``.
- Refuses to touch ``rndis0`` unless the explicit ``--allow-rndis-qdisc`` flag
  is provided.
- Snapshots the existing root qdisc before any mutation so deterministic
  teardown can remove HTB and restore the pre-test state.
- Uses only ``tc`` HTB + ``u32`` filters (never ``nftables``, ``veth``,
  ``vxlan``, or loadable kernel modules).
- ZERO-MOCK: Measures real HTTP control-plane RTT (``:8400``) and concurrent
  bulk throughput; reports ``STANDBY`` with ``null`` metrics if the target
  endpoint is unreachable or ``tc`` fails.
"""

from __future__ import annotations

import http.client
import ipaddress
import math
import re
import shutil
import socket
import threading
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import (
    DEFAULT_WG_IFACE,
    DEFAULT_WG_PEER_CIDR,
    EXPECTED_BULK_PORT,
    EXPECTED_DECK_PORT,
    EXPECTED_RNDIS_IFACE,
    EXPECTED_SSH_PORT,
    FORBIDDEN_QDISC_PREFIXES,
    STANDBY_BENCHMARK_ROUTE_MISMATCH,
    STANDBY_BENCHMARK_TARGET_UNREACHABLE,
    STANDBY_BINARY_MISSING,
    STANDBY_BULK_PORT_CONFLICT,
    STANDBY_HTB_COUNTERS_ZERO,
    STANDBY_HTB_SETUP_FAILED,
    STANDBY_INTERFACE_PROTECTED,
    STANDBY_PERMISSION_DENIED,
)
from .capabilities import CommandRunner, default_run_command, parse_tc_qdiscs

# IP_TOS value used by control-plane probes so u32 filter separates :8400
# control requests from unprioritized bulk /ring/ or /api/export/ transfers.
CONTROL_IP_TOS = 0x10  # IPTOS_LOWDELAY

_CLASS_HDR_RE = re.compile(r"^class\s+(\S+)\s+(\S+)\b(?:.*?\bdev\s+(\S+))?")
_SENT_RE = re.compile(
    r"Sent\s+(\d+)\s+bytes\s+(\d+)\s+pkt\s+\(dropped\s+(\d+),\s+overlimits\s+(\d+)\s+requeues\s+(\d+)\)"
)
_ROUTE_DEV_RE = re.compile(r"\bdev\s+(\S+)")
_DEFAULT_WG_PEER_IP = DEFAULT_WG_PEER_CIDR.split("/", 1)[0].strip()


def validate_htb_target_interface(
    iface: str,
    *,
    allow_rndis_qdisc: bool = False,
) -> Tuple[bool, str]:
    """Validate whether ``iface`` is permitted for temporary HTB qdisc attachment."""
    name = (iface or "").strip()
    if not name or not re.match(r"^[A-Za-z0-9_.-]+$", name):
        return False, f"{STANDBY_INTERFACE_PROTECTED}:invalid_interface_name"

    for prefix in FORBIDDEN_QDISC_PREFIXES:
        if name.startswith(prefix):
            return False, f"{STANDBY_INTERFACE_PROTECTED}:{name}"

    if name == EXPECTED_RNDIS_IFACE and not allow_rndis_qdisc:
        return False, f"{STANDBY_INTERFACE_PROTECTED}:rndis0_requires_allow_rndis_qdisc"

    return True, "OK"


def _is_loopback_host(host: str) -> bool:
    low = host.strip().lower()
    if low in ("localhost", "localhost."):
        return True
    try:
        return ipaddress.ip_address(low).is_loopback
    except ValueError:
        return False


def validate_benchmark_url_route(
    url: str,
    target_iface: str,
    *,
    ip_path: Optional[str] = None,
    run_cmd: CommandRunner = default_run_command,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Verify that ``url`` egresses over ``target_iface`` rather than bypassing it (e.g. ``lo``)."""
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").strip()
    if not host:
        return (
            False,
            f"{STANDBY_BENCHMARK_ROUTE_MISMATCH}:missing_host",
            {
                "url": url,
                "host": None,
                "target_iface": target_iface,
                "resolved_dev": None,
                "raw": None,
            },
        )

    if _is_loopback_host(host) and target_iface != "lo":
        return (
            False,
            f"{STANDBY_BENCHMARK_ROUTE_MISMATCH}:loopback_bypasses_{target_iface}",
            {
                "url": url,
                "host": host,
                "target_iface": target_iface,
                "resolved_dev": "lo",
                "raw": None,
            },
        )

    if not ip_path:
        return (
            False,
            f"{STANDBY_BINARY_MISSING}:ip",
            {
                "url": url,
                "host": host,
                "target_iface": target_iface,
                "resolved_dev": None,
                "raw": None,
            },
        )

    rc, out, err = run_cmd([ip_path, "route", "get", host], 5.0)
    if rc != 0:
        return (
            False,
            f"{STANDBY_BENCHMARK_ROUTE_MISMATCH}:route_lookup_failed",
            {
                "url": url,
                "host": host,
                "target_iface": target_iface,
                "resolved_dev": None,
                "raw": out.strip() or None,
                "error": err.strip() or f"ip route get failed (rc={rc})",
            },
        )

    match = _ROUTE_DEV_RE.search(out)
    resolved_dev = match.group(1) if match else None
    if resolved_dev != target_iface:
        return (
            False,
            f"{STANDBY_BENCHMARK_ROUTE_MISMATCH}:resolved_{resolved_dev or 'unknown'}_expected_{target_iface}",
            {
                "url": url,
                "host": host,
                "target_iface": target_iface,
                "resolved_dev": resolved_dev,
                "raw": out.strip(),
            },
        )

    return (
        True,
        "OK",
        {
            "url": url,
            "host": host,
            "target_iface": target_iface,
            "resolved_dev": resolved_dev,
            "raw": out.strip(),
        },
    )


def _extract_url_port(url: str) -> Optional[int]:
    try:
        parsed = urllib.parse.urlsplit(url)
        if parsed.port is not None:
            return int(parsed.port)
        scheme = (parsed.scheme or "").lower()
        if scheme == "https":
            return 443
        if scheme == "http":
            return 80
        return None
    except ValueError:
        return None


def validate_bulk_port_separation(
    control_url: str,
    bulk_url: Optional[str],
) -> Tuple[bool, str, Dict[str, Any]]:
    """Reject ``bulk_url`` values that share ``control_url``'s TCP port.

    With port-based server egress classification (``sport <control_port> -> 1:10``),
    any bulk download sharing ``control_port`` (e.g. ``:8400``) would be
    misclassified into priority class ``1:10`` instead of default bulk class ``1:20``.
    """
    control_port = _extract_url_port(control_url)
    if not bulk_url:
        return (
            True,
            "OK",
            {
                "control_port": control_port,
                "bulk_port": None,
                "separated": True,
            },
        )
    bulk_port = _extract_url_port(bulk_url)
    if control_port is None or bulk_port is None:
        return (
            False,
            f"{STANDBY_BULK_PORT_CONFLICT}:invalid_port",
            {
                "control_port": control_port,
                "bulk_port": bulk_port,
                "separated": False,
            },
        )
    if bulk_port == control_port:
        return (
            False,
            f"{STANDBY_BULK_PORT_CONFLICT}:bulk_port_{bulk_port}_matches_control_port_{control_port}",
            {
                "control_port": control_port,
                "bulk_port": bulk_port,
                "separated": False,
            },
        )
    return (
        True,
        "OK",
        {
            "control_port": control_port,
            "bulk_port": bulk_port,
            "separated": True,
        },
    )


def _with_netns(
    cmd: List[str],
    *,
    netns: Optional[str] = None,
    ip_path: str = "ip",
) -> List[str]:
    """Prefix ``cmd`` with ``ip netns exec <netns>`` when ``netns`` is provided."""
    ns = (netns or "").strip()
    if not ns:
        return cmd
    return [ip_path or "ip", "netns", "exec", ns, *cmd]


def snapshot_interface_qdisc(
    iface: str,
    *,
    tc_path: str,
    run_cmd: CommandRunner = default_run_command,
    netns: Optional[str] = None,
    ip_path: str = "ip",
) -> Dict[str, Any]:
    """Capture the existing root qdisc on ``iface`` before attaching HTB."""
    cmd = _with_netns(
        [tc_path, "qdisc", "show", "dev", iface],
        netns=netns,
        ip_path=ip_path,
    )
    rc, out, err = run_cmd(cmd, 5.0)
    if rc != 0:
        return {
            "ok": False,
            "interface": iface,
            "root_kind": None,
            "root_handle": None,
            "qdiscs": [],
            "raw": None,
            "error": err.strip() or f"tc qdisc show failed (rc={rc})",
        }

    qdiscs = parse_tc_qdiscs(out)
    root_q = next((q for q in qdiscs if q.get("root")), qdiscs[0] if qdiscs else None)
    return {
        "ok": True,
        "interface": iface,
        "root_kind": root_q["kind"] if root_q else None,
        "root_handle": root_q["handle"] if root_q else None,
        "qdiscs": qdiscs,
        "raw": out.strip(),
        "error": None,
    }


def build_htb_setup_commands(
    iface: str,
    *,
    tc_path: str = "tc",
    total_rate: str = "10mbit",
    control_rate: str = "4mbit",
    control_ceil: str = "10mbit",
    bulk_rate: str = "2mbit",
    bulk_ceil: str = "6mbit",
    control_port: int = EXPECTED_DECK_PORT,
    ssh_port: int = EXPECTED_SSH_PORT,
    netns: Optional[str] = None,
    ip_path: str = "ip",
) -> List[List[str]]:
    """Build ``tc`` HTB + ``u32`` filter commands isolating control from bulk traffic.

    Hierarchy:
    - Root qdisc ``1:`` HTB, default class ``20`` (bulk).
    - Root class ``1:1`` capped at ``total_rate``.
    - High-priority class ``1:10`` (prio 1): SSH (``:2222``) and low-delay
      TOS-marked ``:8400`` control requests.
    - Lower-priority class ``1:20`` (prio 3): default class for bulk ``/ring/``
      and ``/api/export/`` downloads.
    """
    raw_cmds = [
        [tc_path, "qdisc", "replace", "dev", iface, "root", "handle", "1:", "htb", "default", "20"],
        [
            tc_path,
            "class",
            "replace",
            "dev",
            iface,
            "parent",
            "1:",
            "classid",
            "1:1",
            "htb",
            "rate",
            total_rate,
            "ceil",
            total_rate,
        ],
        [
            tc_path,
            "class",
            "replace",
            "dev",
            iface,
            "parent",
            "1:1",
            "classid",
            "1:10",
            "htb",
            "rate",
            control_rate,
            "ceil",
            control_ceil,
            "prio",
            "1",
        ],
        [
            tc_path,
            "class",
            "replace",
            "dev",
            iface,
            "parent",
            "1:1",
            "classid",
            "1:20",
            "htb",
            "rate",
            bulk_rate,
            "ceil",
            bulk_ceil,
            "prio",
            "3",
        ],
        # Prioritize SSH (:2222) both directions.
        [
            tc_path,
            "filter",
            "replace",
            "dev",
            iface,
            "protocol",
            "ip",
            "parent",
            "1:0",
            "prio",
            "1",
            "u32",
            "match",
            "ip",
            "dport",
            str(ssh_port),
            "0xffff",
            "flowid",
            "1:10",
        ],
        [
            tc_path,
            "filter",
            "replace",
            "dev",
            iface,
            "protocol",
            "ip",
            "parent",
            "1:0",
            "prio",
            "1",
            "u32",
            "match",
            "ip",
            "sport",
            str(ssh_port),
            "0xffff",
            "flowid",
            "1:10",
        ],
        # Prioritize low-delay TOS-marked :8400 control plane traffic.
        [
            tc_path,
            "filter",
            "replace",
            "dev",
            iface,
            "protocol",
            "ip",
            "parent",
            "1:0",
            "prio",
            "1",
            "u32",
            "match",
            "ip",
            "tos",
            hex(CONTROL_IP_TOS),
            "0xfc",
            "match",
            "ip",
            "dport",
            str(control_port),
            "0xffff",
            "flowid",
            "1:10",
        ],
        # Prioritize server replies from :8400 by TCP port so no server-side IP_TOS
        # socket marking is required; bulk traffic on :8401 falls through to 1:20.
        [
            tc_path,
            "filter",
            "replace",
            "dev",
            iface,
            "protocol",
            "ip",
            "parent",
            "1:0",
            "prio",
            "1",
            "u32",
            "match",
            "ip",
            "sport",
            str(control_port),
            "0xffff",
            "flowid",
            "1:10",
        ],
    ]
    return [_with_netns(cmd, netns=netns, ip_path=ip_path) for cmd in raw_cmds]


def parse_tc_class_stats(stdout: str) -> List[Dict[str, Any]]:
    """Parse ``tc -s class show dev <iface>`` output into structured counters."""
    stats: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        hdr = _CLASS_HDR_RE.match(line)
        if hdr:
            current = {
                "kind": hdr.group(1),
                "classid": hdr.group(2),
                "dev": hdr.group(3),
                "sent_bytes": None,
                "sent_packets": None,
                "dropped": None,
                "overlimits": None,
                "requeues": None,
            }
            stats.append(current)
            continue
        if current is not None:
            m = _SENT_RE.search(line)
            if m:
                current["sent_bytes"] = int(m.group(1))
                current["sent_packets"] = int(m.group(2))
                current["dropped"] = int(m.group(3))
                current["overlimits"] = int(m.group(4))
                current["requeues"] = int(m.group(5))

    return stats


def verify_htb_class_counters(
    class_stats: Sequence[Dict[str, Any]],
    *,
    min_bulk_bytes: int = 0,
) -> Tuple[bool, str, Dict[str, Any]]:
    """Assert non-zero packet counters for both priority (1:10) and bulk (1:20) classes,
    and optionally require class ``1:20`` ``sent_bytes`` to meet ``min_bulk_bytes``.
    """
    by_class = {
        str(entry["classid"]): entry
        for entry in class_stats
        if entry.get("classid") is not None
    }
    pkt_10 = int(by_class["1:10"]["sent_packets"]) if (
        "1:10" in by_class and by_class["1:10"].get("sent_packets") is not None
    ) else 0
    pkt_20 = int(by_class["1:20"]["sent_packets"]) if (
        "1:20" in by_class and by_class["1:20"].get("sent_packets") is not None
    ) else 0
    bytes_10 = int(by_class["1:10"]["sent_bytes"]) if (
        "1:10" in by_class and by_class["1:10"].get("sent_bytes") is not None
    ) else 0
    bytes_20 = int(by_class["1:20"]["sent_bytes"]) if (
        "1:20" in by_class and by_class["1:20"].get("sent_bytes") is not None
    ) else 0

    min_bulk = max(0, int(min_bulk_bytes))
    zero_classes: List[str] = []
    if pkt_10 <= 0:
        zero_classes.append("1:10")
    if pkt_20 <= 0:
        zero_classes.append("1:20")
    bulk_bytes_ok = bytes_20 >= min_bulk

    summary: Dict[str, Any] = {
        "class_1_10_packets": pkt_10,
        "class_1_20_packets": pkt_20,
        "class_1_10_bytes": bytes_10,
        "class_1_20_bytes": bytes_20,
        "min_bulk_bytes": min_bulk,
        "bulk_bytes_ok": bulk_bytes_ok,
        "zero_classes": zero_classes,
    }
    if zero_classes:
        return False, f"{STANDBY_HTB_COUNTERS_ZERO}:{','.join(zero_classes)}", summary
    if not bulk_bytes_ok:
        return (
            False,
            f"{STANDBY_HTB_COUNTERS_ZERO}:1:20_bytes_{bytes_20}_lt_{min_bulk}",
            summary,
        )
    return True, "OK", summary


def _percentile(sorted_vals: Sequence[float], pct: float) -> Optional[float]:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 3)
    idx = int(math.ceil((pct / 100.0) * len(sorted_vals))) - 1
    idx = max(0, min(len(sorted_vals) - 1, idx))
    return round(sorted_vals[idx], 3)


class _TosHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection subclass that applies ``IP_TOS`` before ``connect()`` sends TCP SYN."""

    def __init__(
        self,
        host: str,
        port: Optional[int] = None,
        timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
        source_address: Optional[Tuple[str, int]] = None,
        ip_tos: Optional[int] = None,
        _on_socket: Optional[Callable[[Optional[socket.socket]], None]] = None,
    ) -> None:
        super().__init__(host, port=port, timeout=timeout, source_address=source_address)
        self.ip_tos = ip_tos
        self._on_socket = _on_socket

    def connect(self) -> None:
        err: Optional[OSError] = None
        for res in socket.getaddrinfo(self.host, self.port, 0, socket.SOCK_STREAM):
            af, socktype, proto, _canonname, sa = res
            sock: Optional[socket.socket] = None
            try:
                sock = socket.socket(af, socktype, proto)
                if self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                    sock.settimeout(self.timeout)
                if self.ip_tos is not None and af == socket.AF_INET:
                    try:
                        sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, self.ip_tos)
                    except OSError:
                        pass
                if self.source_address:
                    sock.bind(self.source_address)
                if self._on_socket is not None:
                    self._on_socket(sock)
                sock.connect(sa)
                self.sock = sock
                if self._tunnel_host:
                    self._tunnel()
                return
            except OSError as exc:
                err = exc
                if self._on_socket is not None:
                    self._on_socket(None)
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
        if err is not None:
            raise err
        raise OSError(f"getaddrinfo returns an empty list for {self.host}:{self.port}")


def _measure_single_http_get(
    url: str,
    *,
    timeout: float = 2.0,
    ip_tos: Optional[int] = None,
    max_read_bytes: int = 65536,
    stop_event: Optional[threading.Event] = None,
    _on_socket: Optional[Callable[[Optional[socket.socket]], None]] = None,
) -> Tuple[Optional[float], Optional[int], int, Optional[str]]:
    """Perform a single local HTTP GET and return (rtt_ms, status, bytes_read, error)."""
    if stop_event is not None and stop_event.is_set():
        return None, None, 0, None

    conn: Optional[http.client.HTTPConnection] = None
    resp: Optional[http.client.HTTPResponse] = None
    t0 = time.monotonic()
    resp_status: Optional[int] = None
    total = 0
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        conn = _TosHTTPConnection(
            host,
            port,
            timeout=timeout,
            ip_tos=ip_tos,
            _on_socket=_on_socket,
        )
        conn.connect()
        active_sock = conn.sock
        if stop_event is not None and stop_event.is_set():
            return None, None, 0, None
        conn.request("GET", path)
        resp = conn.getresponse()
        resp_status = resp.status
        if stop_event is not None and stop_event.is_set():
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            return elapsed_ms, resp_status, 0, None

        if stop_event is not None and active_sock is not None:
            read_slice = max(0.01, min(float(timeout), 0.1))
            try:
                active_sock.settimeout(read_slice)
            except OSError:
                pass

        last_read_t = time.monotonic()
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            try:
                chunk = resp.read1(16384) if stop_event is not None else resp.read(16384)
            except socket.timeout:
                if stop_event is not None and stop_event.is_set():
                    break
                if (time.monotonic() - last_read_t) >= timeout:
                    raise
                continue
            if not chunk:
                break
            last_read_t = time.monotonic()
            total += len(chunk)
            if max_read_bytes > 0 and total >= max_read_bytes:
                break
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        return elapsed_ms, resp_status, total, None
    except (OSError, http.client.HTTPException, ValueError) as exc:
        if stop_event is not None and stop_event.is_set():
            if resp_status is not None:
                elapsed_ms = (time.monotonic() - t0) * 1000.0
                return elapsed_ms, resp_status, total, None
            return None, None, 0, None
        err = str(exc).strip() or type(exc).__name__
        return None, None, 0, err
    finally:
        if _on_socket is not None:
            _on_socket(None)
        if resp is not None:
            try:
                resp.close()
            except OSError:
                pass
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def measure_control_and_bulk_phase(
    *,
    control_url: str,
    bulk_url: Optional[str],
    samples: int = 10,
    timeout: float = 2.0,
    control_tos: Optional[int] = CONTROL_IP_TOS,
) -> Dict[str, Any]:
    """Measure real control-plane HTTP RTT concurrently with optional bulk download."""
    stop_bulk = threading.Event()
    bulk_lock = threading.Lock()
    active_sock_lock = threading.Lock()
    active_bulk_sock: List[Optional[socket.socket]] = [None]
    bulk_stats: Dict[str, Any] = {
        "url": bulk_url,
        "requests": 0,
        "bytes_transferred": 0,
        "elapsed_s": 0.0,
        "throughput_bps": None,
        "errors": 0,
    }

    def _set_active_bulk_socket(sock: Optional[socket.socket]) -> None:
        with active_sock_lock:
            active_bulk_sock[0] = sock
        if sock is not None and stop_bulk.is_set():
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _abort_active_bulk_socket() -> None:
        with active_sock_lock:
            sock = active_bulk_sock[0]
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _bulk_worker() -> None:
        if not bulk_url:
            return
        t_start = time.monotonic()
        while not stop_bulk.is_set():
            _, status, nbytes, err = _measure_single_http_get(
                bulk_url,
                timeout=timeout,
                ip_tos=None,
                max_read_bytes=4 * 1024 * 1024,
                stop_event=stop_bulk,
                _on_socket=_set_active_bulk_socket,
            )
            if stop_bulk.is_set() and status is None and nbytes == 0 and err is None:
                break
            with bulk_lock:
                bulk_stats["requests"] += 1
                if err is None and status is not None:
                    bulk_stats["bytes_transferred"] += nbytes
                elif not stop_bulk.is_set():
                    bulk_stats["errors"] += 1
            if err is not None and not stop_bulk.is_set():
                stop_bulk.wait(0.05)
        elapsed = max(0.001, time.monotonic() - t_start)
        with bulk_lock:
            bulk_stats["elapsed_s"] = round(elapsed, 3)
            if bulk_stats["bytes_transferred"] > 0:
                bulk_stats["throughput_bps"] = round(
                    (bulk_stats["bytes_transferred"] * 8.0) / elapsed, 1
                )

    worker: Optional[threading.Thread] = None
    if bulk_url:
        worker = threading.Thread(target=_bulk_worker, daemon=True)
        worker.start()

    rtts_ms: List[float] = []
    http_statuses: List[int] = []
    errors: List[str] = []
    worker_stopped = True
    try:
        for _ in range(max(1, int(samples))):
            rtt, status, _, err = _measure_single_http_get(
                control_url,
                timeout=timeout,
                ip_tos=control_tos,
            )
            if err is None and rtt is not None and status is not None:
                rtts_ms.append(rtt)
                http_statuses.append(status)
            elif err is not None:
                errors.append(err)
    finally:
        stop_bulk.set()
        _abort_active_bulk_socket()
        if worker is not None:
            worker.join(timeout=timeout + 1.0)
            worker_stopped = not worker.is_alive()

    with bulk_lock:
        bulk_snapshot = dict(bulk_stats)
    bulk_snapshot["worker_stopped"] = worker_stopped

    rtts_sorted = sorted(rtts_ms)
    if not rtts_sorted:
        return {
            "status": "STANDBY",
            "reason": STANDBY_BENCHMARK_TARGET_UNREACHABLE,
            "control_url": control_url,
            "samples_requested": samples,
            "samples_ok": 0,
            "rtt_ms": {"min": None, "p50": None, "p95": None, "max": None},
            "http_statuses": http_statuses,
            "errors": errors[:5],
            "bulk": bulk_snapshot,
        }

    return {
        "status": "OK",
        "reason": "OK",
        "control_url": control_url,
        "samples_requested": samples,
        "samples_ok": len(rtts_sorted),
        "rtt_ms": {
            "min": round(rtts_sorted[0], 3),
            "p50": _percentile(rtts_sorted, 50.0),
            "p95": _percentile(rtts_sorted, 95.0),
            "max": round(rtts_sorted[-1], 3),
        },
        "http_statuses": sorted(set(http_statuses)),
        "errors": errors[:5],
        "bulk": bulk_snapshot,
    }


def run_htb_stage2(
    *,
    target_iface: str = DEFAULT_WG_IFACE,
    allow_rndis_qdisc: bool = False,
    control_url: str = f"http://{_DEFAULT_WG_PEER_IP}:{EXPECTED_DECK_PORT}/api/meta",
    bulk_url: Optional[str] = None,
    samples: int = 10,
    peer_iface: Optional[str] = None,
    peer_netns: Optional[str] = None,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    run_cmd: CommandRunner = default_run_command,
    phase_runner: Callable[..., Dict[str, Any]] = measure_control_and_bulk_phase,
    on_pre_qdisc: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Attach temporary HTB hierarchy on ``target_iface`` (and optional loopback
    ``peer_iface`` inside ``peer_netns``) and run real latency benchmark.
    """
    allowed, reason = validate_htb_target_interface(
        target_iface,
        allow_rndis_qdisc=allow_rndis_qdisc,
    )
    if not allowed:
        return {
            "status": "STANDBY",
            "reason": reason,
            "interface": target_iface,
            "qdisc_attached": False,
            "pre_qdisc": None,
            "route_validation": None,
            "unshaped": None,
            "shaped": None,
            "tc_class_stats": [],
            "class_counter_verification": None,
            "peer_tc_class_stats": [],
            "peer_class_counter_verification": None,
        }

    if peer_iface is not None:
        peer_allowed, peer_reason = validate_htb_target_interface(
            peer_iface,
            allow_rndis_qdisc=allow_rndis_qdisc,
        )
        if not peer_allowed:
            return {
                "status": "STANDBY",
                "reason": peer_reason,
                "interface": target_iface,
                "qdisc_attached": False,
                "pre_qdisc": None,
                "route_validation": None,
                "unshaped": None,
                "shaped": None,
                "tc_class_stats": [],
                "class_counter_verification": None,
                "peer_tc_class_stats": [],
                "peer_class_counter_verification": None,
            }

    # Validate that benchmark URLs route over target_iface (rejecting lo bypasses).
    ip_path = which_fn("ip")
    ctrl_route_ok, ctrl_route_reason, ctrl_route_info = validate_benchmark_url_route(
        control_url,
        target_iface,
        ip_path=ip_path,
        run_cmd=run_cmd,
    )
    route_validation: Dict[str, Any] = {"control": ctrl_route_info, "bulk": None}
    if not ctrl_route_ok:
        return {
            "status": "STANDBY",
            "reason": ctrl_route_reason,
            "interface": target_iface,
            "qdisc_attached": False,
            "pre_qdisc": None,
            "route_validation": route_validation,
            "unshaped": None,
            "shaped": None,
            "tc_class_stats": [],
            "class_counter_verification": None,
            "peer_tc_class_stats": [],
            "peer_class_counter_verification": None,
        }

    if bulk_url:
        bulk_route_ok, bulk_route_reason, bulk_route_info = validate_benchmark_url_route(
            bulk_url,
            target_iface,
            ip_path=ip_path,
            run_cmd=run_cmd,
        )
        route_validation["bulk"] = bulk_route_info
        if not bulk_route_ok:
            return {
                "status": "STANDBY",
                "reason": bulk_route_reason,
                "interface": target_iface,
                "qdisc_attached": False,
                "pre_qdisc": None,
                "route_validation": route_validation,
                "unshaped": None,
                "shaped": None,
                "tc_class_stats": [],
                "class_counter_verification": None,
                "peer_tc_class_stats": [],
                "peer_class_counter_verification": None,
            }

    port_ok, port_reason, port_info = validate_bulk_port_separation(control_url, bulk_url)
    if not port_ok:
        return {
            "status": "STANDBY",
            "reason": port_reason,
            "detail": (
                f"bulk_url ({bulk_url}) cannot share control_port ({port_info['control_port']}) "
                f"when port-based HTB classification is active; serve bulk traffic on a separate "
                f"port such as :{EXPECTED_BULK_PORT}"
            ),
            "interface": target_iface,
            "qdisc_attached": False,
            "pre_qdisc": None,
            "route_validation": route_validation,
            "port_validation": port_info,
            "unshaped": None,
            "shaped": None,
            "tc_class_stats": [],
            "class_counter_verification": None,
            "peer_tc_class_stats": [],
            "peer_class_counter_verification": None,
        }

    tc_path = which_fn("tc")
    if not tc_path:
        return {
            "status": "STANDBY",
            "reason": f"{STANDBY_BINARY_MISSING}:tc",
            "interface": target_iface,
            "qdisc_attached": False,
            "pre_qdisc": None,
            "route_validation": route_validation,
            "unshaped": None,
            "shaped": None,
            "tc_class_stats": [],
            "class_counter_verification": None,
            "peer_tc_class_stats": [],
            "peer_class_counter_verification": None,
        }

    # 1. Snapshot pre-test root qdisc.
    pre_qdisc = snapshot_interface_qdisc(target_iface, tc_path=tc_path, run_cmd=run_cmd)
    if not pre_qdisc["ok"]:
        return {
            "status": "STANDBY",
            "reason": STANDBY_HTB_SETUP_FAILED,
            "detail": pre_qdisc["error"],
            "interface": target_iface,
            "qdisc_attached": False,
            "pre_qdisc": pre_qdisc,
            "route_validation": route_validation,
            "unshaped": None,
            "shaped": None,
            "tc_class_stats": [],
            "class_counter_verification": None,
            "peer_tc_class_stats": [],
            "peer_class_counter_verification": None,
        }

    # Notify caller immediately after pre_qdisc is captured and BEFORE replacing root qdisc.
    if on_pre_qdisc is not None:
        on_pre_qdisc(pre_qdisc)

    # 2. Measure unshaped baseline before attaching HTB.
    unshaped = phase_runner(
        control_url=control_url,
        bulk_url=bulk_url,
        samples=samples,
    )

    # 3. Attach temporary HTB hierarchy on target_iface (and peer_iface if provided).
    parsed_ctrl = urllib.parse.urlsplit(control_url)
    control_port = parsed_ctrl.port or EXPECTED_DECK_PORT
    htb_cmds = build_htb_setup_commands(
        target_iface,
        tc_path=tc_path,
        control_port=control_port,
    )
    for idx, cmd in enumerate(htb_cmds):
        rc, _, stderr = run_cmd(cmd, 5.0)
        if rc != 0:
            low = stderr.lower()
            fail_reason = (
                STANDBY_PERMISSION_DENIED
                if ("operation not permitted" in low or "permission denied" in low)
                else STANDBY_HTB_SETUP_FAILED
            )
            return {
                "status": "STANDBY",
                "reason": fail_reason,
                "detail": f"tc command #{idx} failed (rc={rc}): {stderr.strip()[:256]}",
                "interface": target_iface,
                "qdisc_attached": idx > 0,
                "pre_qdisc": pre_qdisc,
                "route_validation": route_validation,
                "unshaped": unshaped,
                "shaped": None,
                "tc_class_stats": [],
                "class_counter_verification": None,
                "peer_tc_class_stats": [],
                "peer_class_counter_verification": None,
            }

    if peer_iface is not None:
        peer_htb_cmds = build_htb_setup_commands(
            peer_iface,
            tc_path=tc_path,
            control_port=control_port,
            netns=peer_netns,
            ip_path=ip_path or "ip",
        )
        for idx, cmd in enumerate(peer_htb_cmds):
            rc, _, stderr = run_cmd(cmd, 5.0)
            if rc != 0:
                low = stderr.lower()
                fail_reason = (
                    STANDBY_PERMISSION_DENIED
                    if ("operation not permitted" in low or "permission denied" in low)
                    else STANDBY_HTB_SETUP_FAILED
                )
                return {
                    "status": "STANDBY",
                    "reason": fail_reason,
                    "detail": (
                        f"peer ({peer_iface}) tc command #{idx} failed (rc={rc}): "
                        f"{stderr.strip()[:256]}"
                    ),
                    "interface": target_iface,
                    "qdisc_attached": True,
                    "pre_qdisc": pre_qdisc,
                    "route_validation": route_validation,
                    "unshaped": unshaped,
                    "shaped": None,
                    "tc_class_stats": [],
                    "class_counter_verification": None,
                    "peer_tc_class_stats": [],
                    "peer_class_counter_verification": None,
                }

    # 4. Measure shaped latency & bulk throughput with HTB active.
    shaped = phase_runner(
        control_url=control_url,
        bulk_url=bulk_url,
        samples=samples,
    )

    # 5. Collect real tc class stats and verify non-zero 1:10 and 1:20 packet counters.
    stat_rc, stat_out, _ = run_cmd([tc_path, "-s", "class", "show", "dev", target_iface], 5.0)
    class_stats = parse_tc_class_stats(stat_out) if stat_rc == 0 else []
    counters_ok, counters_reason, counter_summary = verify_htb_class_counters(class_stats)

    peer_class_stats: List[Dict[str, Any]] = []
    peer_counters_ok = True
    peer_counters_reason = "OK"
    peer_counter_summary: Optional[Dict[str, Any]] = None
    if peer_iface is not None:
        peer_stat_cmd = _with_netns(
            [tc_path, "-s", "class", "show", "dev", peer_iface],
            netns=peer_netns,
            ip_path=ip_path or "ip",
        )
        peer_stat_rc, peer_stat_out, _ = run_cmd(peer_stat_cmd, 5.0)
        peer_class_stats = parse_tc_class_stats(peer_stat_out) if peer_stat_rc == 0 else []
        min_bulk_bytes = 0
        if bulk_url and isinstance(shaped, dict) and isinstance(shaped.get("bulk"), dict):
            min_bulk_bytes = max(0, int(shaped["bulk"].get("bytes_transferred") or 0))
        peer_counters_ok, peer_counters_reason, peer_counter_summary = (
            verify_htb_class_counters(peer_class_stats, min_bulk_bytes=min_bulk_bytes)
        )

    if shaped.get("status") != "OK":
        overall_status = "STANDBY"
        overall_reason = shaped.get("reason", "STANDBY")
    elif not counters_ok:
        overall_status = "STANDBY"
        overall_reason = counters_reason
    elif peer_iface is not None and not peer_counters_ok:
        overall_status = "STANDBY"
        overall_reason = peer_counters_reason
    else:
        overall_status = "VERIFIED"
        overall_reason = "OK"

    return {
        "status": overall_status,
        "reason": overall_reason,
        "interface": target_iface,
        "qdisc_attached": True,
        "pre_qdisc": pre_qdisc,
        "route_validation": route_validation,
        "unshaped": unshaped,
        "shaped": shaped,
        "tc_class_stats": class_stats,
        "class_counter_verification": counter_summary,
        "peer_tc_class_stats": peer_class_stats,
        "peer_class_counter_verification": peer_counter_summary,
    }
