#!/usr/bin/env python3
"""Isolated offline chronometer and opt-in LAN NTPv4 probe CLI.

Usage:
  DECK_LAB_CHRONOMETER=1 python3 -m deck.lab.chronometer.probe --once
  DECK_LAB_CHRONOMETER=1 DECK_LAB_CHRONOMETER_NTP_PORT=1123 \\
      python3 -m deck.lab.chronometer.probe --interval 2.0

Safety & isolation:
- Requires ``DECK_LAB_CHRONOMETER=1``; otherwise writes ``STANDBY_OPT_IN_DISABLED``
  and exits cleanly.
- Acquires non-blocking ``flock`` on ``out/chronometer.lock``; exits cleanly with
  ``STANDBY_LOCK_CONTENTION`` if another instance is active.
- System clock discipline is read-only unless ``DECK_LAB_CHRONOMETER_APPLY=1`` is
  explicitly set AND the capability probe confirms ``CAP_SYS_TIME`` +
  ``adjtimex(2)``/``clock_adjtime(2)``.
- Zero outbound WAN traffic; optional LAN NTP binds only to loopback or explicit
  local LAN IP addresses.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Union

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

try:
    from deck.lab.runtime import LabInstanceLock, RotatingJsonlWriter, lab_runtime_dir
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = Path(__file__).resolve().parent.parent
    if str(_lab_dir) not in sys.path:
        sys.path.append(str(_lab_dir))
    from runtime import LabInstanceLock, RotatingJsonlWriter, lab_runtime_dir  # type: ignore

from deck.lab.chronometer import (
    DEFAULT_CAPABILITIES_PATH,
    DEFAULT_DECODE_STATE_PATH,
    DEFAULT_GNSS_JSONL_PATH,
    DEFAULT_GNSS_STATUS_PATH,
    DEFAULT_JSONL_MAX_BACKUPS,
    DEFAULT_JSONL_MAX_BYTES,
    DEFAULT_JSONL_PATH,
    DEFAULT_LOCK_PATH,
    DEFAULT_MAX_DECODE_STATE_AGE_S,
    DEFAULT_MAX_GNSS_AGE_S,
    DEFAULT_NTP_BIND,
    DEFAULT_NTP_PORT,
    DEFAULT_OUT_DIR,
    DEFAULT_RTC_PATH,
    DEFAULT_STATUS_PATH,
    ENV_NTP_BIND,
    ENV_NTP_ENABLE,
    ENV_NTP_PORT,
    ENV_OPT_IN,
    STATE_STANDBY_LOCK_CONTENTION,
    STATE_STANDBY_OPT_IN_DISABLED,
)
from deck.lab.chronometer.capabilities import run_capability_probe
from deck.lab.chronometer.discipline import ClockDiscipliner
from deck.lab.chronometer.io_utils import (
    is_apply_enabled,
    is_opt_in_enabled,
    measure_self_rss_mb,
    utc_iso,
    write_json_atomic,
)
from deck.lab.chronometer.ntp_server import LanNtpServer
from deck.lab.chronometer.sources import ChronometerFusion


def _resolve_ntp_config(
    args: argparse.Namespace,
    env: Mapping[str, str],
) -> tuple[bool, str, int]:
    env_port_raw = str(env.get(ENV_NTP_PORT, "")).strip()
    env_enable = str(env.get(ENV_NTP_ENABLE, "")).strip() == "1"
    env_bind = str(env.get(ENV_NTP_BIND, "")).strip()

    enabled = bool(args.ntp or env_enable or args.ntp_port is not None or bool(env_port_raw))
    bind_addr = args.ntp_bind or env_bind or DEFAULT_NTP_BIND

    if args.ntp_port is not None:
        port = int(args.ntp_port)
    elif env_port_raw:
        port = int(env_port_raw)
    else:
        port = DEFAULT_NTP_PORT

    return enabled, bind_addr, port


def _build_standby_status(state: str, reason: str) -> Dict[str, Any]:
    return {
        "ts": round(time.time(), 3),
        "utc_time": utc_iso(),
        "state": state,
        "reason": reason,
        "active_source": None,
        "stratum": 16,
        "ref_id": "INIT",
        "offset_s": None,
        "discipline": {"mode": "readonly", "apply_enabled": False},
        "rtc": None,
        "capabilities": None,
        "ntp": {"enabled": False, "running": False},
        "rss_mb": measure_self_rss_mb(),
        "synthetic_rows": 0,
    }


def _build_cycle_status(
    fusion_result: Dict[str, Any],
    discipline_status: Dict[str, Any],
    capabilities: Dict[str, Any],
    ntp_status: Dict[str, Any],
) -> Dict[str, Any]:
    sample = fusion_result.get("sample")
    return {
        "ts": fusion_result["ts"],
        "utc_time": fusion_result["utc_time"],
        "state": fusion_result["state"],
        "reason": fusion_result["reason"],
        "active_source": fusion_result["active_source"],
        "stratum": fusion_result["stratum"],
        "ref_id": fusion_result["ref_id"],
        "offset_s": fusion_result["offset_s"],
        "sample": sample.to_dict() if sample is not None else None,
        "discipline": discipline_status,
        "rtc": fusion_result["rtc"],
        "capabilities": capabilities,
        "ntp": ntp_status,
        "rss_mb": measure_self_rss_mb(),
        "synthetic_rows": 0,
    }


def run_chronometer(
    *,
    out_dir: Optional[Union[str, Path]] = None,
    gnss_status_path: Optional[Union[str, Path]] = None,
    gnss_jsonl_path: Optional[Union[str, Path]] = None,
    decode_state_path: Path = DEFAULT_DECODE_STATE_PATH,
    rtc_path: Path = DEFAULT_RTC_PATH,
    max_gnss_age_s: float = DEFAULT_MAX_GNSS_AGE_S,
    max_decode_state_age_s: float = DEFAULT_MAX_DECODE_STATE_AGE_S,
    interval_s: float = 2.0,
    max_iterations: Optional[int] = None,
    ntp_enabled: bool = False,
    ntp_bind: str = DEFAULT_NTP_BIND,
    ntp_port: int = DEFAULT_NTP_PORT,
    jsonl_max_bytes: int = DEFAULT_JSONL_MAX_BYTES,
    jsonl_max_backups: int = DEFAULT_JSONL_MAX_BACKUPS,
    env: Optional[Mapping[str, str]] = None,
    stop_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """Run the isolated chronometer probe (single pass or continuous loop)."""
    env_map = os.environ if env is None else env
    out_path = (
        Path(out_dir)
        if out_dir is not None
        else lab_runtime_dir("chronometer", env=env_map)
    )
    resolved_gnss_status = (
        Path(gnss_status_path)
        if gnss_status_path is not None
        else lab_runtime_dir("gnss_probe", env=env_map) / DEFAULT_GNSS_STATUS_PATH.name
    )
    resolved_gnss_jsonl = (
        Path(gnss_jsonl_path)
        if gnss_jsonl_path is not None
        else lab_runtime_dir("gnss_probe", env=env_map) / DEFAULT_GNSS_JSONL_PATH.name
    )
    status_path = out_path / DEFAULT_STATUS_PATH.name
    jsonl_path = out_path / DEFAULT_JSONL_PATH.name
    caps_path = out_path / DEFAULT_CAPABILITIES_PATH.name
    lock_path = out_path / DEFAULT_LOCK_PATH.name

    # 1. Explicit opt-in guard
    if not is_opt_in_enabled(env_map):
        snap = _build_standby_status(
            STATE_STANDBY_OPT_IN_DISABLED,
            f"opt-in disabled; set {ENV_OPT_IN}=1 to run chronometer lab probe",
        )
        write_json_atomic(status_path, snap)
        return snap

    # 2. Non-blocking flock lockfile guard via shared LabInstanceLock
    instance_lock = LabInstanceLock(lock_path)
    lock_res = instance_lock.try_acquire()
    if not lock_res.acquired:
        snap = _build_standby_status(
            STATE_STANDBY_LOCK_CONTENTION,
            f"exclusive lock held on {lock_path} ({lock_res.reason})",
        )
        write_json_atomic(status_path, snap)
        return snap

    ntp_server: Optional[LanNtpServer] = None
    stopper = stop_event or threading.Event()
    last_snapshot: Dict[str, Any] = {}
    jsonl_writer = RotatingJsonlWriter(
        jsonl_path,
        max_file_bytes=jsonl_max_bytes,
        backup_count=jsonl_max_backups,
    )

    try:
        # 3. Startup non-destructive capability probe
        capabilities = run_capability_probe(rtc_path=rtc_path)
        write_json_atomic(caps_path, capabilities)

        # 4. Initialize fusion & discipline
        fusion = ChronometerFusion(
            gnss_status_path=resolved_gnss_status,
            gnss_jsonl_path=resolved_gnss_jsonl,
            decode_state_path=decode_state_path,
            rtc_path=rtc_path,
            max_gnss_age_s=max_gnss_age_s,
            max_decode_state_age_s=max_decode_state_age_s,
            env=env_map,
        )
        discipliner = ClockDiscipliner(
            apply_enabled=is_apply_enabled(env_map),
            capabilities=capabilities,
        )

        # 5. Optional local LAN NTPv4 responder
        ntp_disabled_status: Dict[str, Any] = {"enabled": False, "running": False}
        if ntp_enabled:
            try:
                ntp_server = LanNtpServer(bind_addr=ntp_bind, port=ntp_port)
                ntp_server.start()
            except ValueError as exc:
                ntp_disabled_status = {
                    "enabled": True,
                    "running": False,
                    "bind": ntp_bind,
                    "port": ntp_port,
                    "last_error": str(exc),
                }

        iteration = 0
        while not stopper.is_set():
            fusion_res = fusion.poll()
            if ntp_server is not None:
                ntp_server.update_reference(fusion_res)
            disc_status = discipliner.apply(fusion_res.get("sample"))
            ntp_status = ntp_server.status() if ntp_server is not None else ntp_disabled_status

            last_snapshot = _build_cycle_status(
                fusion_result=fusion_res,
                discipline_status=disc_status,
                capabilities=capabilities,
                ntp_status=ntp_status,
            )
            write_json_atomic(status_path, last_snapshot)

            jsonl_record = {
                "ts": last_snapshot["ts"],
                "utc_time": last_snapshot["utc_time"],
                "state": last_snapshot["state"],
                "active_source": last_snapshot["active_source"],
                "stratum": last_snapshot["stratum"],
                "offset_s": last_snapshot["offset_s"],
                "discipline_mode": disc_status["mode"],
                "discipline_action": disc_status["last_action"],
                "discipline_errno": disc_status["last_errno"],
                "rtc_offset_s": (last_snapshot["rtc"] or {}).get("rtc_offset_s"),
                "rtc_drift_ppm": (last_snapshot["rtc"] or {}).get("rtc_drift_ppm"),
                "ntp_queries_total": ntp_status.get("queries_total", 0),
                "rss_mb": last_snapshot["rss_mb"],
            }
            jsonl_writer.append(jsonl_record)

            iteration += 1
            if max_iterations is not None and iteration >= max_iterations:
                break
            stopper.wait(timeout=max(0.05, float(interval_s)))

        return last_snapshot
    finally:
        if ntp_server is not None:
            ntp_server.stop()
        instance_lock.release()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Isolated offline chronometer and opt-in LAN NTPv4 probe."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help=(
            f"Output directory for status.json, capabilities.json, and "
            f"chronometer_lab.jsonl (default {DEFAULT_OUT_DIR}, honors DECK_LAB_RUNTIME_ROOT)."
        ),
    )
    parser.add_argument(
        "--gnss-status",
        type=Path,
        default=None,
        help=f"Path to gnss_probe status.json (default {DEFAULT_GNSS_STATUS_PATH}).",
    )
    parser.add_argument(
        "--gnss-jsonl",
        type=Path,
        default=None,
        help=f"Path to gnss_probe gnss_lab.jsonl (default {DEFAULT_GNSS_JSONL_PATH}).",
    )
    parser.add_argument(
        "--decode-state",
        type=Path,
        default=DEFAULT_DECODE_STATE_PATH,
        help="Path to lte_decode.py decode_state.json.",
    )
    parser.add_argument(
        "--rtc",
        type=Path,
        default=DEFAULT_RTC_PATH,
        help="Path to RTC device (default /dev/rtc0).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=2.0,
        help="Polling interval in seconds (default 2.0).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single capability + source fusion pass and exit.",
    )
    parser.add_argument(
        "--ntp",
        action="store_true",
        help="Enable opt-in local LAN NTPv4 UDP responder.",
    )
    parser.add_argument(
        "--ntp-bind",
        type=str,
        default=None,
        help=f"Loopback or local LAN IP to bind NTP server (default {DEFAULT_NTP_BIND}).",
    )
    parser.add_argument(
        "--ntp-port",
        type=int,
        default=None,
        help=f"UDP port for opt-in LAN NTP server (default {DEFAULT_NTP_PORT}).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print final status snapshot as JSON to stdout.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    ntp_enabled, ntp_bind, ntp_port = _resolve_ntp_config(args, os.environ)
    stop_event = threading.Event()

    def _handle_sig(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    result = run_chronometer(
        out_dir=args.out_dir,
        gnss_status_path=args.gnss_status,
        gnss_jsonl_path=args.gnss_jsonl,
        decode_state_path=args.decode_state,
        rtc_path=args.rtc,
        interval_s=args.interval,
        max_iterations=1 if args.once else None,
        ntp_enabled=ntp_enabled,
        ntp_bind=ntp_bind,
        ntp_port=ntp_port,
        stop_event=stop_event,
    )

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(
            f"[CHRONOMETER-LAB] state={result.get('state')} "
            f"source={result.get('active_source')} "
            f"stratum={result.get('stratum')} "
            f"offset_s={result.get('offset_s')} "
            f"mode={(result.get('discipline') or {}).get('mode')}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
