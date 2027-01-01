#!/usr/bin/env python3
"""Two-stage isolated WireGuard, TUN, and HTB QoS lab probe orchestrator & CLI.

Stage 1 (default, strictly read-only):
- Inspects ``/dev/net/tun`` node presence, device numbers, and permissions.
- Queries Linux Generic Netlink for the ``wireguard`` family.
- Checks availability of ``ip``, ``tc``, ``wg``, and ``bridge``.
- Snapshots Android ``netd`` ``ip rule`` / ``ip route`` tables, ``tc qdisc show``,
  and Linux bridge visibility without modifying any live network state.

Stage 2 (active, gated by BOTH ``DECK_LAB_NET_MESH_PROBE=1`` AND
``--stage2-active`` with mandatory bounded deadman duration 1..300s):
- Acquires ``LabInstanceLock`` (exiting cleanly with ``STANDBY`` on contention).
- Captures pre-test non-interference snapshot (``rndis0`` ``10.77.77.2/24``,
  ``127.0.0.1:8400``, ``/dev/diag``).
- Arms ``TeardownManager`` (``atexit`` + ``SIGINT``/``SIGTERM`` + detached
  deadman watchdog subprocess).
- Brings up ephemeral ``wg-lab0`` on ``10.99.77.1/30`` and verifies a real
  WireGuard handshake with non-zero kernel RX/TX counters.
- Attaches a temporary HTB hierarchy on the opt-in target interface
  (``wg-lab0`` by default; ``wlan*``/``rmnet*`` forbidden; ``rndis0`` blocked
  unless ``--allow-rndis-qdisc``) and measures real control-plane ``:8400`` RTT
  and bulk throughput.
- Tears down all ephemeral interfaces, HTB qdiscs, and ``0600`` keys, verifies
  zero stale artifacts remain, and runs post-test non-interference checks.
- Persists structured JSON report and size-capped JSONL logs (default 10 MiB)
  via ``RotatingJsonlWriter`` under ``/data/local/lab/net_mesh_probe/``.
"""

from __future__ import annotations

import argparse
import dataclasses
import inspect
import json
import math
import os
import shutil
import sys
import time
import urllib.parse
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

if __package__ in (None, ""):  # pragma: no cover - direct chroot script execution
    _pkg_dir = os.path.dirname(os.path.abspath(__file__))
    _lab_dir = os.path.dirname(_pkg_dir)
    _repo_root = os.path.dirname(os.path.dirname(_lab_dir))
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from deck.lab.net_mesh_probe import (
        DEFAULT_DURATION_S,
        DEFAULT_JSONL_CAP_BYTES,
        DEFAULT_JSONL_PATH,
        DEFAULT_KEY_DIR,
        DEFAULT_LOCKFILE,
        DEFAULT_REPORT_PATH,
        DEFAULT_TUN_PATH,
        DEFAULT_WG_HANDSHAKE_TIMEOUT_S,
        DEFAULT_WG_IFACE,
        DEFAULT_WG_LOCAL_CIDR,
        DEFAULT_WG_LOCAL_PORT,
        DEFAULT_WG_PEER_CIDR,
        DEFAULT_WG_PEER_IFACE,
        DEFAULT_WG_PEER_PORT,
        DEFAULT_WG_REMOTE_HANDSHAKE_TIMEOUT_S,
        ENV_OPT_IN,
        EXPECTED_DECK_HOST,
        EXPECTED_DECK_PORT,
        EXPECTED_DIAG_PATH,
        EXPECTED_RNDIS_CIDR,
        EXPECTED_RNDIS_IFACE,
        GRADUATION_CRITERIA,
        LabInstanceLock,
        MAX_DURATION_S,
        MIN_DURATION_S,
        MODULE_NAME,
        RotatingJsonlWriter,
        STANDBY_INVALID_DURATION,
        STANDBY_INVALID_PEER_CONFIG,
        STANDBY_OPT_IN_REQUIRED,
        STANDBY_STAGE2_FLAG_REQUIRED,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        lab_runtime_dir,
        lab_runtime_path,
    )
    from deck.lab.net_mesh_probe.capabilities import (
        CommandRunner,
        default_run_command,
        probe_wireguard_netlink,
        run_stage1_capabilities,
    )
    from deck.lab.net_mesh_probe.htb_qos import (
        measure_control_and_bulk_phase,
        run_htb_stage2,
        validate_htb_target_interface,
    )
    from deck.lab.net_mesh_probe.non_interference import (
        capture_non_interference_snapshot,
        compare_non_interference,
        snapshot_deck_server,
    )
    from deck.lab.net_mesh_probe.peer_server import (
        DEFAULT_BULK_PATH,
        start_peer_http_server,
    )
    from deck.lab.net_mesh_probe.teardown import TeardownManager, TeardownPlan
    from deck.lab.net_mesh_probe.wireguard import (
        default_peer_netns_name,
        run_wireguard_stage2,
        validate_remote_peer_config,
    )
else:
    from . import (
        DEFAULT_DURATION_S,
        DEFAULT_JSONL_CAP_BYTES,
        DEFAULT_JSONL_PATH,
        DEFAULT_KEY_DIR,
        DEFAULT_LOCKFILE,
        DEFAULT_REPORT_PATH,
        DEFAULT_TUN_PATH,
        DEFAULT_WG_HANDSHAKE_TIMEOUT_S,
        DEFAULT_WG_IFACE,
        DEFAULT_WG_LOCAL_CIDR,
        DEFAULT_WG_LOCAL_PORT,
        DEFAULT_WG_PEER_CIDR,
        DEFAULT_WG_PEER_IFACE,
        DEFAULT_WG_PEER_PORT,
        DEFAULT_WG_REMOTE_HANDSHAKE_TIMEOUT_S,
        ENV_OPT_IN,
        EXPECTED_DECK_HOST,
        EXPECTED_DECK_PORT,
        EXPECTED_DIAG_PATH,
        EXPECTED_RNDIS_CIDR,
        EXPECTED_RNDIS_IFACE,
        GRADUATION_CRITERIA,
        LabInstanceLock,
        MAX_DURATION_S,
        MIN_DURATION_S,
        MODULE_NAME,
        RotatingJsonlWriter,
        STANDBY_INVALID_DURATION,
        STANDBY_INVALID_PEER_CONFIG,
        STANDBY_OPT_IN_REQUIRED,
        STANDBY_STAGE2_FLAG_REQUIRED,
        UNVERIFIED_HARDWARE_ASSUMPTIONS,
        lab_runtime_dir,
        lab_runtime_path,
    )
    from .capabilities import (
        CommandRunner,
        default_run_command,
        probe_wireguard_netlink,
        run_stage1_capabilities,
    )
    from .htb_qos import (
        measure_control_and_bulk_phase,
        run_htb_stage2,
        validate_htb_target_interface,
    )
    from .non_interference import (
        capture_non_interference_snapshot,
        compare_non_interference,
        snapshot_deck_server,
    )
    from .peer_server import DEFAULT_BULK_PATH, start_peer_http_server
    from .teardown import TeardownManager, TeardownPlan
    from .wireguard import (
        default_peer_netns_name,
        run_wireguard_stage2,
        validate_remote_peer_config,
    )


def _utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def is_env_opt_in_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    """Return True only when ``DECK_LAB_NET_MESH_PROBE`` is explicitly set to ``'1'``."""
    source = os.environ if env is None else env
    return source.get(ENV_OPT_IN, "").strip() == "1"


def validate_duration(duration_s: float) -> Tuple[bool, str]:
    """Validate deadman duration is strictly within 1..300 seconds."""
    try:
        val = float(duration_s)
    except (TypeError, ValueError):
        return False, f"{STANDBY_INVALID_DURATION}:non_numeric"
    if val < MIN_DURATION_S or val > MAX_DURATION_S:
        return (
            False,
            f"{STANDBY_INVALID_DURATION}:must_be_between_{MIN_DURATION_S}_and_{MAX_DURATION_S}s",
        )
    return True, "OK"


@dataclasses.dataclass
class ProbeConfig:
    stage2_active: bool = False
    duration_s: int = DEFAULT_DURATION_S
    wg_iface: str = DEFAULT_WG_IFACE
    wg_peer_iface: str = DEFAULT_WG_PEER_IFACE
    wg_local_cidr: str = DEFAULT_WG_LOCAL_CIDR
    wg_peer_cidr: str = DEFAULT_WG_PEER_CIDR
    wg_local_port: int = DEFAULT_WG_LOCAL_PORT
    wg_peer_port: int = DEFAULT_WG_PEER_PORT
    peer_endpoint: Optional[str] = None
    peer_public_key: Optional[str] = None
    wg_private_key_file: Optional[str] = None
    wg_handshake_timeout_s: Optional[float] = None
    htb_iface: Optional[str] = None
    allow_rndis_qdisc: bool = False
    control_url: Optional[str] = None
    bulk_url: Optional[str] = None
    benchmark_samples: int = 10
    tun_path: str = DEFAULT_TUN_PATH
    diag_path: str = EXPECTED_DIAG_PATH
    rndis_iface: str = EXPECTED_RNDIS_IFACE
    rndis_cidr: str = EXPECTED_RNDIS_CIDR
    deck_host: str = EXPECTED_DECK_HOST
    deck_port: int = EXPECTED_DECK_PORT
    lockfile: Optional[str] = None
    report_path: Optional[str] = None
    jsonl_path: Optional[str] = None
    key_dir: Optional[str] = None
    jsonl_max_total_bytes: int = DEFAULT_JSONL_CAP_BYTES
    install_signals: bool = True
    enable_watchdog: bool = True

    def resolved_paths(self, env: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
        return {
            "runtime_dir": str(lab_runtime_dir(MODULE_NAME, env=env)),
            "lockfile": self.lockfile
            or str(lab_runtime_path(MODULE_NAME, "net_mesh_probe.lock", env=env)),
            "report_path": self.report_path
            or str(lab_runtime_path(MODULE_NAME, "net_mesh_probe_report.json", env=env)),
            "jsonl_path": self.jsonl_path
            or str(lab_runtime_path(MODULE_NAME, "net_mesh_probe.jsonl", env=env)),
            "key_dir": self.key_dir
            or str(lab_runtime_path(MODULE_NAME, "keys", env=env)),
        }


def resolve_control_url(config: ProbeConfig) -> str:
    """Resolve effective Stage 2B control-plane URL for the target interface.

    When ``config.control_url`` is omitted and HTB targets the WireGuard
    interface, default to the peer tunnel IP (e.g. ``10.99.77.2:8400``) so
    control traffic traverses ``wg-lab0`` rather than bypassing it via ``lo``.
    """
    if config.control_url:
        return config.control_url
    htb_target = config.htb_iface or config.wg_iface
    if htb_target == config.wg_iface:
        peer_ip = config.wg_peer_cidr.split("/", 1)[0].strip()
        return f"http://{peer_ip}:{config.deck_port}/api/meta"
    return f"http://{config.deck_host}:{config.deck_port}/api/meta"


def resolve_handshake_timeout_s(
    config: ProbeConfig,
    *,
    loopback_mode: bool,
) -> float:
    """Resolve effective Stage 2A handshake timeout bounded to ``1..duration_s``."""
    default_timeout = (
        DEFAULT_WG_HANDSHAKE_TIMEOUT_S
        if loopback_mode
        else DEFAULT_WG_REMOTE_HANDSHAKE_TIMEOUT_S
    )
    requested = default_timeout
    if config.wg_handshake_timeout_s is not None:
        try:
            candidate = float(config.wg_handshake_timeout_s)
        except (TypeError, ValueError):
            candidate = default_timeout
        if math.isfinite(candidate):
            requested = candidate
    upper = max(float(MIN_DURATION_S), float(config.duration_s))
    return max(float(MIN_DURATION_S), min(requested, upper))


def resolve_tunnel_tcp_probe_target(config: ProbeConfig) -> Optional[Tuple[str, int]]:
    """Derive a ``(host, port)`` TCP probe target from ``resolve_control_url``.

    Returns a target only when the resolved control URL host matches the peer
    tunnel IP so active probing stays strictly on the WireGuard tunnel.
    """
    control_url = resolve_control_url(config)
    parsed = urllib.parse.urlsplit(control_url)
    host = parsed.hostname
    if not host:
        return None
    peer_ip = config.wg_peer_cidr.split("/", 1)[0].strip()
    if host != peer_ip:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        if parsed.scheme == "http":
            port = 80
        elif parsed.scheme == "https":
            port = 443
        else:
            return None
    if port < 1 or port > 65535:
        return None
    return host, int(port)


def _norm_optional_str(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    stripped = str(value).strip()
    return stripped or None


def resolve_bulk_url(config: ProbeConfig) -> Optional[str]:
    """Resolve effective Stage 2B bulk download URL for the target interface.

    When ``config.bulk_url`` is omitted in local loopback mode targeting
    ``config.wg_iface``, default to ``http://<wg-peer-ip>:<deck_port>/ring/bench.bin``
    served by the ephemeral loopback peer HTTP server inside ``wg-lab-peer-<pid>``.
    """
    if config.bulk_url is not None:
        return config.bulk_url or None
    loopback_mode = not any(
        _norm_optional_str(v)
        for v in (config.peer_endpoint, config.peer_public_key, config.wg_private_key_file)
    )
    htb_target = config.htb_iface or config.wg_iface
    if loopback_mode and htb_target == config.wg_iface:
        peer_ip = config.wg_peer_cidr.split("/", 1)[0].strip()
        return f"http://{peer_ip}:{config.deck_port}{DEFAULT_BULK_PATH}"
    return None


def _runner_accepts_kwarg(fn: Callable[..., Any], kwarg: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg:
            return True
    return False


def _write_json_atomic(path: str, payload: Dict[str, Any]) -> None:
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{abs_path}.tmp.{os.getpid()}"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp_path, abs_path)


def _append_jsonl_safe(
    jsonl_path: str,
    record: Dict[str, Any],
    max_total_bytes: int = DEFAULT_JSONL_CAP_BYTES,
) -> Optional[int]:
    try:
        writer = RotatingJsonlWriter(jsonl_path, max_total_bytes=max_total_bytes)
        return writer.append(record)
    except OSError:
        return None


def run_probe(
    config: ProbeConfig,
    *,
    env: Optional[Mapping[str, str]] = None,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    run_cmd: CommandRunner = default_run_command,
    netlink_probe_fn: Callable[[], Dict[str, Any]] = probe_wireguard_netlink,
    deck_probe_fn: Callable[..., Dict[str, Any]] = snapshot_deck_server,
    htb_phase_runner: Callable[..., Dict[str, Any]] = measure_control_and_bulk_phase,
    wg_runner: Callable[..., Dict[str, Any]] = run_wireguard_stage2,
    htb_runner: Callable[..., Dict[str, Any]] = run_htb_stage2,
    peer_server_starter: Callable[..., Dict[str, Any]] = start_peer_http_server,
) -> Dict[str, Any]:
    """Execute Stage 1 (always read-only) and optionally gated Stage 2."""
    paths = config.resolved_paths(env=env)
    env_opt_in = is_env_opt_in_enabled(env=env)
    htb_target = config.htb_iface or config.wg_iface

    base_report: Dict[str, Any] = {
        "module": MODULE_NAME,
        "timestamp_utc": _utc_iso(),
        "status": "STANDBY",
        "reason": "INIT",
        "env_opt_in": env_opt_in,
        "stage2_flag": config.stage2_active,
        "duration_s": config.duration_s,
        "runtime_paths": paths,
        "unverified_hardware_assumptions": [dict(a) for a in UNVERIFIED_HARDWARE_ASSUMPTIONS],
        "graduation_criteria": dict(GRADUATION_CRITERIA),
        "stage1": None,
        "stage2": None,
        "non_interference": None,
        "teardown": None,
    }

    # Validate duration bounds and remote peer flags upfront whenever Stage 2 is requested.
    if config.stage2_active:
        dur_ok, dur_reason = validate_duration(config.duration_s)
        if not dur_ok:
            base_report["status"] = "STANDBY"
            base_report["reason"] = dur_reason
            base_report["stage2"] = {
                "status": "STANDBY",
                "reason": dur_reason,
                "executed": False,
            }
            return base_report

        peer_ok, peer_reason, peer_detail = validate_remote_peer_config(
            config.peer_endpoint,
            config.peer_public_key,
            config.wg_private_key_file,
        )
        if not peer_ok:
            base_report["status"] = "STANDBY"
            base_report["reason"] = peer_reason
            base_report["stage2"] = {
                "status": "STANDBY",
                "reason": peer_reason,
                "detail": peer_detail,
                "executed": False,
            }
            return base_report

    # Acquire LabInstanceLock before running probe stages.
    lock = LabInstanceLock(paths["lockfile"])
    lock_res = lock.try_acquire()
    if not lock_res.acquired:
        base_report["status"] = "STANDBY"
        base_report["reason"] = lock_res.reason
        base_report["lock"] = lock_res.to_dict()
        base_report["stage2"] = {
            "status": "STANDBY",
            "reason": lock_res.reason,
            "executed": False,
        }
        return base_report

    try:
        base_report["lock"] = lock_res.to_dict()

        # Stage 1: Always run strictly read-only capability probe.
        stage1 = run_stage1_capabilities(
            tun_path=config.tun_path,
            which_fn=which_fn,
            run_cmd=run_cmd,
            netlink_probe_fn=netlink_probe_fn,
        )
        base_report["stage1"] = stage1

        # Stage 2 dual opt-in gate check.
        if not config.stage2_active:
            base_report["stage2"] = {
                "status": "STANDBY",
                "reason": STANDBY_STAGE2_FLAG_REQUIRED,
                "executed": False,
            }
            base_report["status"] = stage1["status"]
            base_report["reason"] = (
                "OK"
                if stage1["status"] == "OK"
                else (stage1["standby_reasons"][0] if stage1["standby_reasons"] else "STANDBY")
            )
            if config.report_path:
                _write_json_atomic(paths["report_path"], base_report)
            _append_jsonl_safe(
                paths["jsonl_path"],
                base_report,
                max_total_bytes=config.jsonl_max_total_bytes,
            )
            return base_report

        if not env_opt_in:
            base_report["stage2"] = {
                "status": "STANDBY",
                "reason": STANDBY_OPT_IN_REQUIRED,
                "executed": False,
            }
            base_report["status"] = "STANDBY"
            base_report["reason"] = STANDBY_OPT_IN_REQUIRED
            if config.report_path:
                _write_json_atomic(paths["report_path"], base_report)
            _append_jsonl_safe(
                paths["jsonl_path"],
                base_report,
                max_total_bytes=config.jsonl_max_total_bytes,
            )
            return base_report

        # Pre-test non-interference snapshot before any active mutation.
        ip_path = stage1["binaries"]["tools"]["ip"]["path"]
        tc_path = stage1["binaries"]["tools"]["tc"]["path"]
        pre_ni = capture_non_interference_snapshot(
            rndis_iface=config.rndis_iface,
            rndis_cidr=config.rndis_cidr,
            deck_host=config.deck_host,
            deck_port=config.deck_port,
            diag_path=config.diag_path,
            ip_path=ip_path,
            run_cmd=run_cmd,
            deck_probe_fn=deck_probe_fn,
        )

        # Build pre-armed teardown plan so even crash/SIGKILL cleans up everything.
        peer_endpoint = _norm_optional_str(config.peer_endpoint)
        peer_public_key = _norm_optional_str(config.peer_public_key)
        wg_private_key_file = _norm_optional_str(config.wg_private_key_file)
        loopback_mode = not (peer_endpoint and peer_public_key and wg_private_key_file)
        planned_ifaces: List[str] = [config.wg_iface]
        planned_netns: List[str] = []
        planned_peer_netns: Optional[str] = None
        planned_files: List[str] = []
        if not wg_private_key_file:
            planned_files.append(os.path.join(paths["key_dir"], f"{config.wg_iface}.key"))
        if loopback_mode:
            planned_peer_netns = default_peer_netns_name()
            planned_netns.append(planned_peer_netns)
            planned_ifaces.append(config.wg_peer_iface)
            planned_files.append(os.path.join(paths["key_dir"], f"{config.wg_peer_iface}.key"))

        htb_allowed, _ = validate_htb_target_interface(
            htb_target,
            allow_rndis_qdisc=config.allow_rndis_qdisc,
        )
        teardown_plan = TeardownPlan(
            wg_interfaces=planned_ifaces,
            wg_netns=planned_netns,
            htb_interface=None,
            htb_restore_kind=None,
            ephemeral_files=planned_files,
            ip_path=ip_path or "ip",
            tc_path=tc_path or "tc",
        )
        teardown_mgr = TeardownManager(
            teardown_plan,
            duration_s=config.duration_s,
            runtime_dir=paths["runtime_dir"],
            run_cmd=run_cmd,
            install_signals=config.install_signals,
            enable_watchdog=config.enable_watchdog,
        )

        wg_result: Optional[Dict[str, Any]] = None
        peer_server_result: Optional[Dict[str, Any]] = None
        htb_result: Optional[Dict[str, Any]] = None
        watchdog_pid: Optional[int] = None

        try:
            watchdog_pid = teardown_mgr.arm()

            # Stage 2A: WireGuard verification.
            effective_handshake_timeout_s = resolve_handshake_timeout_s(
                config,
                loopback_mode=loopback_mode,
            )
            tcp_probe_target = (
                None if loopback_mode else resolve_tunnel_tcp_probe_target(config)
            )
            wg_kwargs: Dict[str, Any] = {
                "wg_iface": config.wg_iface,
                "peer_iface": config.wg_peer_iface,
                "local_cidr": config.wg_local_cidr,
                "peer_cidr": config.wg_peer_cidr,
                "local_port": config.wg_local_port,
                "peer_port": config.wg_peer_port,
                "peer_endpoint": peer_endpoint,
                "peer_public_key": peer_public_key,
                "peer_netns": planned_peer_netns,
                "key_dir": paths["key_dir"],
                "handshake_timeout_s": effective_handshake_timeout_s,
                "which_fn": which_fn,
                "run_cmd": run_cmd,
                "registered_interfaces": teardown_plan.wg_interfaces,
                "registered_netns": teardown_plan.wg_netns,
                "registered_files": teardown_plan.ephemeral_files,
            }
            if _runner_accepts_kwarg(wg_runner, "local_private_key_file"):
                wg_kwargs["local_private_key_file"] = wg_private_key_file
            if _runner_accepts_kwarg(wg_runner, "tcp_probe_target"):
                wg_kwargs["tcp_probe_target"] = tcp_probe_target
            wg_result = wg_runner(**wg_kwargs)
            teardown_mgr.sync_plan()

            wg_verified = isinstance(wg_result, dict) and wg_result.get("status") == "VERIFIED"

            # In local loopback mode, start the ephemeral TOS-marked peer HTTP server
            # inside wg-lab-peer-<pid> so Stage 2B has a real :8400 control + bulk target.
            if (
                loopback_mode
                and wg_verified
                and wg_result.get("peer_netns")
            ):
                peer_ip = config.wg_peer_cidr.split("/", 1)[0].strip()
                peer_server_result = peer_server_starter(
                    ip_path=ip_path or "ip",
                    peer_netns=str(wg_result["peer_netns"]),
                    bind_host=peer_ip,
                    port=config.deck_port,
                    runtime_dir=paths["runtime_dir"],
                    registered_pids=teardown_plan.ephemeral_pids,
                    registered_files=teardown_plan.ephemeral_files,
                )
                teardown_mgr.sync_plan()

            # Stage 2B: HTB QoS verification (only when Stage 2A WireGuard succeeded).
            if wg_verified:
                if htb_allowed:
                    teardown_plan.htb_interface = htb_target
                    teardown_mgr.sync_plan()

                effective_control_url = resolve_control_url(config)
                effective_bulk_url = resolve_bulk_url(config)

                def _on_pre_qdisc(pre_qdisc: Dict[str, Any]) -> None:
                    teardown_plan.htb_restore_kind = pre_qdisc.get("root_kind")
                    teardown_mgr.sync_plan()

                htb_kwargs: Dict[str, Any] = {
                    "target_iface": htb_target,
                    "allow_rndis_qdisc": config.allow_rndis_qdisc,
                    "control_url": effective_control_url,
                    "bulk_url": effective_bulk_url,
                    "samples": config.benchmark_samples,
                    "which_fn": which_fn,
                    "run_cmd": run_cmd,
                    "phase_runner": htb_phase_runner,
                }
                if _runner_accepts_kwarg(htb_runner, "on_pre_qdisc"):
                    htb_kwargs["on_pre_qdisc"] = _on_pre_qdisc
                if (
                    loopback_mode
                    and htb_target == config.wg_iface
                    and isinstance(wg_result, dict)
                    and wg_result.get("peer_netns")
                ):
                    if _runner_accepts_kwarg(htb_runner, "peer_iface"):
                        htb_kwargs["peer_iface"] = config.wg_peer_iface
                    if _runner_accepts_kwarg(htb_runner, "peer_netns"):
                        htb_kwargs["peer_netns"] = str(wg_result["peer_netns"])

                htb_result = htb_runner(**htb_kwargs)
                if isinstance(htb_result, dict) and isinstance(htb_result.get("pre_qdisc"), dict):
                    root_kind = htb_result["pre_qdisc"].get("root_kind")
                    if root_kind != teardown_plan.htb_restore_kind:
                        teardown_plan.htb_restore_kind = root_kind
                        teardown_mgr.sync_plan()
            else:
                wg_reason = (
                    str(wg_result.get("reason") or "STANDBY")
                    if isinstance(wg_result, dict)
                    else "STANDBY"
                )
                htb_result = {
                    "status": "STANDBY",
                    "reason": wg_reason,
                    "skipped": True,
                    "detail": (
                        "Stage 2B HTB skipped because Stage 2A WireGuard did not verify "
                        f"({wg_reason})"
                    ),
                    "interface": htb_target,
                    "qdisc_attached": False,
                    "pre_qdisc": None,
                    "route_validation": None,
                    "unshaped": None,
                    "shaped": None,
                    "tc_class_stats": [],
                    "class_counter_verification": None,
                }
        finally:
            teardown_res = teardown_mgr.teardown()

        # Post-test non-interference snapshot.
        post_ni = capture_non_interference_snapshot(
            rndis_iface=config.rndis_iface,
            rndis_cidr=config.rndis_cidr,
            deck_host=config.deck_host,
            deck_port=config.deck_port,
            diag_path=config.diag_path,
            ip_path=ip_path,
            run_cmd=run_cmd,
            deck_probe_fn=deck_probe_fn,
        )
        ni_report = compare_non_interference(pre_ni, post_ni)

        wg_ok = bool(wg_result and wg_result.get("status") == "VERIFIED")
        htb_ok = bool(htb_result and htb_result.get("status") == "VERIFIED")
        teardown_clean = bool(
            teardown_res.get("verification", {}).get("clean", False)
        )
        ni_ok = not ni_report["interference_detected"]

        if wg_ok and htb_ok and teardown_clean and ni_ok:
            s2_status = "VERIFIED"
            s2_reason = "OK"
        else:
            s2_status = "STANDBY"
            if not ni_ok:
                s2_reason = "INTERFERENCE_DETECTED"
            elif not teardown_clean:
                s2_reason = "TEARDOWN_INCOMPLETE"
            elif wg_result and wg_result.get("status") != "VERIFIED":
                s2_reason = str(wg_result.get("reason") or "STANDBY")
            elif htb_result and htb_result.get("status") != "VERIFIED":
                s2_reason = str(htb_result.get("reason") or "STANDBY")
            else:
                s2_reason = "STANDBY"

        base_report["stage2"] = {
            "status": s2_status,
            "reason": s2_reason,
            "executed": True,
            "watchdog_pid": watchdog_pid,
            "wireguard": wg_result,
            "peer_server": peer_server_result,
            "htb_qos": htb_result,
        }
        base_report["non_interference"] = ni_report
        base_report["teardown"] = teardown_res
        base_report["status"] = s2_status
        base_report["reason"] = s2_reason

        _write_json_atomic(paths["report_path"], base_report)
        _append_jsonl_safe(
            paths["jsonl_path"],
            base_report,
            max_total_bytes=config.jsonl_max_total_bytes,
        )
        return base_report
    finally:
        lock.release()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="net_mesh_probe",
        description=(
            "Two-stage isolated WireGuard, /dev/net/tun, Linux bridge, and tc HTB "
            "capability & QoS lab probe for TB-X704V."
        ),
    )
    parser.add_argument(
        "--stage2-active",
        action="store_true",
        help=(
            f"Enable Stage 2 active WireGuard & HTB testing (also requires "
            f"{ENV_OPT_IN}=1 in the environment)."
        ),
    )
    parser.add_argument(
        "--duration",
        type=int,
        default=DEFAULT_DURATION_S,
        help=(
            f"Mandatory bounded deadman teardown duration in seconds "
            f"(default: {DEFAULT_DURATION_S}, max: {MAX_DURATION_S})."
        ),
    )
    parser.add_argument(
        "--wg-iface",
        default=DEFAULT_WG_IFACE,
        help=f"Ephemeral WireGuard interface name (default: {DEFAULT_WG_IFACE}).",
    )
    parser.add_argument(
        "--wg-local-cidr",
        default=DEFAULT_WG_LOCAL_CIDR,
        help=f"Dedicated non-conflicting local WireGuard CIDR (default: {DEFAULT_WG_LOCAL_CIDR}).",
    )
    parser.add_argument(
        "--wg-peer-cidr",
        default=DEFAULT_WG_PEER_CIDR,
        help=f"Dedicated peer WireGuard CIDR (default: {DEFAULT_WG_PEER_CIDR}).",
    )
    parser.add_argument(
        "--peer-endpoint",
        default=None,
        help="Optional LAN/Scout peer WireGuard endpoint (host:port). Defaults to local loopback peer.",
    )
    parser.add_argument(
        "--peer-public-key",
        default=None,
        help=(
            "Optional LAN/Scout peer WireGuard public key "
            "(paired with --peer-endpoint and --wg-private-key-file)."
        ),
    )
    parser.add_argument(
        "--wg-private-key-file",
        default=None,
        help=(
            "Path to a pre-registered 0600 WireGuard private key file for remote peer mode "
            "(paired with --peer-endpoint and --peer-public-key; never deleted on teardown)."
        ),
    )
    parser.add_argument(
        "--wg-handshake-timeout",
        type=float,
        default=None,
        help=(
            f"Optional Stage 2A WireGuard handshake timeout in seconds "
            f"(default: {DEFAULT_WG_HANDSHAKE_TIMEOUT_S:g}s local loopback, "
            f"{DEFAULT_WG_REMOTE_HANDSHAKE_TIMEOUT_S:g}s remote peer; clamped to 1..--duration)."
        ),
    )
    parser.add_argument(
        "--htb-iface",
        default=None,
        help=(
            "Target interface for temporary HTB qdisc attachment (default: --wg-iface). "
            "wlan*/rmnet* are always forbidden; rndis0 requires --allow-rndis-qdisc."
        ),
    )
    parser.add_argument(
        "--allow-rndis-qdisc",
        action="store_true",
        help="Explicitly permit temporary HTB attachment on rndis0 (disabled by default).",
    )
    parser.add_argument(
        "--control-url",
        default=None,
        help=(
            "Control-plane URL for RTT benchmarking. Defaults to the peer tunnel IP "
            "(http://<wg-peer-ip>:8400/api/meta) when targeting --wg-iface so traffic "
            "traverses the target interface instead of lo."
        ),
    )
    parser.add_argument(
        "--bulk-url",
        default=None,
        help=(
            "Optional bulk download URL routed over the target interface. "
            "Defaults to http://<wg-peer-ip>:8400/ring/bench.bin in local loopback "
            "mode (served unmarked with IP_TOS=0x00 so bulk traffic stays in class 1:20)."
        ),
    )
    parser.add_argument(
        "--samples",
        type=int,
        default=10,
        help="Number of control-plane HTTP RTT samples per benchmark phase (default: 10).",
    )
    parser.add_argument("--lockfile", default=None, help=f"Override lockfile (default: {DEFAULT_LOCKFILE}).")
    parser.add_argument("--report", default=None, help=f"Override JSON report path (default: {DEFAULT_REPORT_PATH}).")
    parser.add_argument("--jsonl", default=None, help=f"Override JSONL log path (default: {DEFAULT_JSONL_PATH}).")
    parser.add_argument("--key-dir", default=None, help=f"Override ephemeral key dir (default: {DEFAULT_KEY_DIR}).")
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print full structured JSON report to stdout.",
    )
    return parser


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    cfg = ProbeConfig(
        stage2_active=bool(args.stage2_active),
        duration_s=int(args.duration),
        wg_iface=str(args.wg_iface),
        wg_local_cidr=str(args.wg_local_cidr),
        wg_peer_cidr=str(args.wg_peer_cidr),
        peer_endpoint=args.peer_endpoint,
        peer_public_key=args.peer_public_key,
        wg_private_key_file=args.wg_private_key_file,
        wg_handshake_timeout_s=args.wg_handshake_timeout,
        htb_iface=args.htb_iface,
        allow_rndis_qdisc=bool(args.allow_rndis_qdisc),
        control_url=args.control_url,
        bulk_url=args.bulk_url,
        benchmark_samples=max(1, int(args.samples)),
        lockfile=args.lockfile,
        report_path=args.report,
        jsonl_path=args.jsonl,
        key_dir=args.key_dir,
    )

    report = run_probe(cfg, env=env)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(
            f"[net_mesh_probe] status={report['status']} reason={report['reason']} "
            f"stage2_executed={bool((report.get('stage2') or {}).get('executed'))}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
