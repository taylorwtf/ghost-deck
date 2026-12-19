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
    EXPECTED_DECK_PORT,
    EXPECTED_RNDIS_IFACE,
    EXPECTED_SSH_PORT,
    FORBIDDEN_QDISC_PREFIXES,
    STANDBY_BENCHMARK_TARGET_UNREACHABLE,
    STANDBY_BINARY_MISSING,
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


def snapshot_interface_qdisc(
    iface: str,
    *,
    tc_path: str,
    run_cmd: CommandRunner = default_run_command,
) -> Dict[str, Any]:
    """Capture the existing root qdisc on ``iface`` before attaching HTB."""
    rc, out, err = run_cmd([tc_path, "qdisc", "show", "dev", iface], 5.0)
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
    return [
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
            "sport",
            str(control_port),
            "0xffff",
            "flowid",
            "1:10",
        ],
    ]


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


def _percentile(sorted_vals: Sequence[float], pct: float) -> Optional[float]:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 3)
    idx = int(math.ceil((pct / 100.0) * len(sorted_vals))) - 1
    idx = max(0, min(len(sorted_vals) - 1, idx))
    return round(sorted_vals[idx], 3)


def _measure_single_http_get(
    url: str,
    *,
    timeout: float = 2.0,
    ip_tos: Optional[int] = None,
    max_read_bytes: int = 65536,
) -> Tuple[Optional[float], Optional[int], int, Optional[str]]:
    """Perform a single local HTTP GET and return (rtt_ms, status, bytes_read, error)."""
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    conn: Optional[http.client.HTTPConnection] = None
    t0 = time.monotonic()
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.connect()
        if ip_tos is not None and conn.sock is not None:
            try:
                conn.sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, ip_tos)
            except OSError:
                pass
        conn.request("GET", path)
        resp = conn.getresponse()
        total = 0
        while True:
            chunk = resp.read(16384)
            if not chunk:
                break
            total += len(chunk)
            if max_read_bytes > 0 and total >= max_read_bytes:
                break
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        return elapsed_ms, resp.status, total, None
    except OSError as exc:
        return None, None, 0, str(exc)
    finally:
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
    bulk_stats: Dict[str, Any] = {
        "url": bulk_url,
        "requests": 0,
        "bytes_transferred": 0,
        "elapsed_s": 0.0,
        "throughput_bps": None,
        "errors": 0,
    }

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
            )
            bulk_stats["requests"] += 1
            if err is None and status is not None:
                bulk_stats["bytes_transferred"] += nbytes
            else:
                bulk_stats["errors"] += 1
                time.sleep(0.05)
        elapsed = max(0.001, time.monotonic() - t_start)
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
        if worker is not None:
            worker.join(timeout=timeout + 1.0)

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
            "bulk": bulk_stats,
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
        "bulk": bulk_stats,
    }


def run_htb_stage2(
    *,
    target_iface: str = DEFAULT_WG_IFACE,
    allow_rndis_qdisc: bool = False,
    control_url: str = f"http://127.0.0.1:{EXPECTED_DECK_PORT}/api/meta",
    bulk_url: Optional[str] = None,
    samples: int = 10,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    run_cmd: CommandRunner = default_run_command,
    phase_runner: Callable[..., Dict[str, Any]] = measure_control_and_bulk_phase,
) -> Dict[str, Any]:
    """Attach temporary HTB hierarchy on ``target_iface`` and run real latency benchmark."""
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
            "unshaped": None,
            "shaped": None,
            "tc_class_stats": [],
        }

    tc_path = which_fn("tc")
    if not tc_path:
        return {
            "status": "STANDBY",
            "reason": f"{STANDBY_BINARY_MISSING}:tc",
            "interface": target_iface,
            "qdisc_attached": False,
            "pre_qdisc": None,
            "unshaped": None,
            "shaped": None,
            "tc_class_stats": [],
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
            "unshaped": None,
            "shaped": None,
            "tc_class_stats": [],
        }

    # 2. Measure unshaped baseline before attaching HTB.
    unshaped = phase_runner(
        control_url=control_url,
        bulk_url=bulk_url,
        samples=samples,
    )

    # 3. Attach temporary HTB hierarchy.
    htb_cmds = build_htb_setup_commands(target_iface, tc_path=tc_path)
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
                "unshaped": unshaped,
                "shaped": None,
                "tc_class_stats": [],
            }

    # 4. Measure shaped latency & bulk throughput with HTB active.
    shaped = phase_runner(
        control_url=control_url,
        bulk_url=bulk_url,
        samples=samples,
    )

    # 5. Collect real tc class stats.
    stat_rc, stat_out, _ = run_cmd([tc_path, "-s", "class", "show", "dev", target_iface], 5.0)
    class_stats = parse_tc_class_stats(stat_out) if stat_rc == 0 else []

    overall_status = "VERIFIED" if shaped.get("status") == "OK" else "STANDBY"
    overall_reason = "OK" if overall_status == "VERIFIED" else shaped.get("reason", "STANDBY")
    return {
        "status": overall_status,
        "reason": overall_reason,
        "interface": target_iface,
        "qdisc_attached": True,
        "pre_qdisc": pre_qdisc,
        "unshaped": unshaped,
        "shaped": shaped,
        "tc_class_stats": class_stats,
    }
