"""Shared stdlib-only graduation gate primitives for Ghost Deck lab modules.

Centralizes:
- Parameterized 20-minute soak evaluation (``evaluate_soak_gate``) enforcing
  duration, combined pipeline RSS budget, OOM-free execution, and optional CPU
  overhead and tracepoint teardown checks.
- Gate 4 production promotion readiness assembly (``assemble_gate_report``).
- Reusable ``--out-dir`` / ``--json`` CLI runner (``run_gates_cli``) with
  optional package-specific CLI arguments.

Guardrails:
- OFFLINE-FIRST: Python 3 standard library only; zero external dependencies and
  zero network calls.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

try:
    from deck.lab.runtime import load_json_opt, load_jsonl
except ImportError:  # pragma: no cover - direct script execution inside chroot
    _lab_dir = os.path.dirname(os.path.abspath(__file__))
    if _lab_dir not in sys.path:
        sys.path.append(_lab_dir)
    from runtime import load_json_opt, load_jsonl  # type: ignore

DEFAULT_MIN_SOAK_DURATION_SEC = 20 * 60.0  # 1200 seconds
DEFAULT_RSS_BUDGET_MB = 350.0
DEFAULT_MAX_SCAN_AGE_S = 60.0
DEFAULT_MAX_PROBE_LATENCY_MS = 5000.0
DEFAULT_MAX_DROP_RATE_PCT = 5.0

REQUIRED_PRIMA_FIELDS: Tuple[str, ...] = (
    "noise",
    "snr",
    "age",
    "tsf",
    "width",
    "ie",
    "ftm_responder",
    "ftm_initiator",
)


def evaluate_soak_gate(
    out_dir: Union[str, Path],
    *,
    gate_number: int,
    gate_name: str,
    soak_filename: str = "latest_soak.json",
    min_duration_sec: float = DEFAULT_MIN_SOAK_DURATION_SEC,
    rss_budget_mb: float = DEFAULT_RSS_BUDGET_MB,
    use_nominal_duration: bool = True,
    max_cpu_pct: Optional[float] = None,
    require_zero_tracepoints: bool = False,
) -> Dict[str, Any]:
    """Evaluate a recorded soak report against duration, RSS, OOM, and optional budgets."""
    soak_path = Path(out_dir) / soak_filename
    soak = load_json_opt(soak_path)
    if not soak:
        return {
            "gate": gate_number,
            "name": gate_name,
            "status": "PENDING",
            "reason": f"no soak report found at {soak_path}",
        }

    elapsed = float(soak.get("elapsed_sec") or 0.0)
    duration = (
        max(float(soak.get("duration_nominal_sec") or 0.0), elapsed)
        if use_nominal_duration
        else elapsed
    )
    peak_rss = float(soak.get("peak_total_rss_mb") or 0.0)
    oom_events = soak.get("new_oom_events") or []

    failures: List[str] = []
    if soak.get("status") != "PASS":
        failures.append(f"soak status={soak.get('status')}")
    if duration < min_duration_sec:
        failures.append(
            f"soak duration {duration}s < required {min_duration_sec}s (20 min)"
        )

    cpu_pct: Optional[float] = None
    if max_cpu_pct is not None:
        cpu_pct = float(soak.get("lab_cpu_pct") or 0.0)
        if cpu_pct >= max_cpu_pct:
            failures.append(
                f"lab CPU overhead {cpu_pct}% >= {max_cpu_pct}% budget"
            )

    if peak_rss >= rss_budget_mb:
        failures.append(f"peak total RSS {peak_rss} MB >= {rss_budget_mb} MB budget")

    remaining_tp: Optional[int] = None
    if require_zero_tracepoints:
        remaining_tp = int(soak.get("enabled_after_teardown") or 0)
        if remaining_tp != 0:
            failures.append(
                f"{remaining_tp} tracepoint(s) still enabled after teardown"
            )

    if oom_events:
        failures.append(f"{len(oom_events)} OOM event(s) detected")

    extended = max_cpu_pct is not None or require_zero_tracepoints
    metrics: Dict[str, Any]
    if extended:
        metrics = {
            "elapsed_sec": duration,
            "lab_cpu_pct": cpu_pct if cpu_pct is not None else float(soak.get("lab_cpu_pct") or 0.0),
            "peak_total_rss_mb": peak_rss,
            "enabled_after_teardown": (
                remaining_tp
                if remaining_tp is not None
                else int(soak.get("enabled_after_teardown") or 0)
            ),
        }
    else:
        metrics = {
            "peak_total_rss_mb": peak_rss,
            "duration_sec": duration,
        }

    if failures:
        return {
            "gate": gate_number,
            "name": gate_name,
            "status": "FAIL",
            "reason": "; ".join(failures),
            **metrics,
        }

    if extended:
        parts = [f"{duration}s"]
        if max_cpu_pct is not None and cpu_pct is not None:
            parts.append(f"CPU {cpu_pct}% < {max_cpu_pct}%")
        parts.append(f"RSS {peak_rss} MB < {rss_budget_mb} MB")
        if require_zero_tracepoints:
            parts.append("0 tracepoints left enabled")
        reason = f"soak passed ({', '.join(parts)})"
    else:
        reason = (
            f"soak passed ({duration}s, peak RSS {peak_rss} MB "
            f"< {rss_budget_mb} MB, 0 OOM)"
        )

    return {
        "gate": gate_number,
        "name": gate_name,
        "status": "PASS",
        "reason": reason,
        **metrics,
    }


def assemble_gate_report(
    out_dir: Union[str, Path],
    gates: Sequence[Dict[str, Any]],
    *,
    gate4_name: str = "production_promotion",
    ready_reason: str,
    targets: Sequence[str],
    blocked_reason: str = "blocked until Gates 1, 2, and 3 all PASS",
) -> Dict[str, Any]:
    """Assemble Gates 1-3 with Gate 4 production promotion readiness status."""
    gate_list = list(gates)
    ready = all(g.get("status") == "PASS" for g in gate_list)
    g4 = {
        "gate": len(gate_list) + 1,
        "name": gate4_name,
        "status": "READY" if ready else "BLOCKED",
        "reason": ready_reason if ready else blocked_reason,
        "targets": list(targets),
    }
    return {
        "out_dir": str(out_dir),
        "graduation_ready": ready,
        "gates": [*gate_list, g4],
    }


def run_gates_cli(
    *,
    description: str,
    banner: str,
    default_out_dir: Path,
    evaluate_fn: Callable[[argparse.Namespace], Dict[str, Any]],
    extra_args_fn: Optional[Callable[[argparse.ArgumentParser], None]] = None,
    argv: Optional[Sequence[str]] = None,
) -> int:
    """Parse standard ``--out-dir`` / ``--json`` flags, evaluate gates, and print output."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=default_out_dir,
        help="Lab output directory to inspect.",
    )
    if extra_args_fn is not None:
        extra_args_fn(parser)
    parser.add_argument("--json", action="store_true", help="Emit JSON report.")
    args = parser.parse_args(argv)

    result = evaluate_fn(args)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"[{banner}] graduation_ready={result['graduation_ready']}")
        for g in result["gates"]:
            print(f"  Gate {g['gate']} ({g['name']}): {g['status']} — {g['reason']}")
    return 0 if result["graduation_ready"] else 1


def _has_valid_hw_capabilities(hw_caps: Any) -> bool:
    """Return True if hw_caps contains a complete read-only hardware capability inventory."""
    if not isinstance(hw_caps, dict):
        return False
    con_mode = hw_caps.get("prima_con_mode")
    interfaces = hw_caps.get("interfaces")
    iw_phy = hw_caps.get("iw_phy")
    if not isinstance(con_mode, dict) or "exists" not in con_mode:
        return False
    if not isinstance(interfaces, dict) or "dual_radio_available" not in interfaces:
        return False
    if not isinstance(iw_phy, dict) or "status" not in iw_phy:
        return False
    return True


def _extract_hw_caps(obj: Any) -> Optional[Dict[str, Any]]:
    """Unwrap a hardware capability dict directly or from a wrapper record."""
    if not isinstance(obj, dict):
        return None
    if _has_valid_hw_capabilities(obj):
        return obj
    nested = obj.get("hw_capabilities")
    if _has_valid_hw_capabilities(nested):
        return nested
    return None


def _load_wifi_phy_artifacts(
    out_dir: Path,
    *,
    jsonl_filename: str = "wifi_phy.jsonl",
    db_filename: str = "wifi_phy.db",
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, str], Optional[str]]:
    """Load wifi_phy_probe cycles, hw_capabilities, and live prima field verdicts."""
    cycles: List[Dict[str, Any]] = []
    hw_caps_list: List[Dict[str, Any]] = []
    field_verdicts: Dict[str, str] = {}

    jsonl_path = out_dir / jsonl_filename
    if jsonl_path.is_file():
        records = load_jsonl(jsonl_path, skip_invalid=True)
        for rec in records:
            if not isinstance(rec, dict):
                continue
            if rec.get("record_type") == "hw_capabilities":
                caps = _extract_hw_caps(rec)
                if caps is not None:
                    hw_caps_list.append(caps)
                continue
            if "status" in rec and ("signal_poll" in rec or "bss_count" in rec):
                cycles.append(rec)
                caps = _extract_hw_caps(rec)
                if caps is not None:
                    hw_caps_list.append(caps)
                if rec.get("status") == "LIVE":
                    evidence = rec.get("prima_field_evidence")
                    if isinstance(evidence, dict):
                        for field in REQUIRED_PRIMA_FIELDS:
                            val = evidence.get(field)
                            if isinstance(val, dict):
                                val = val.get("status")
                            if val == "observed":
                                field_verdicts[field] = "observed"
                            elif val == "absent" and field_verdicts.get(field) != "observed":
                                field_verdicts[field] = "absent"
        return cycles, hw_caps_list, field_verdicts, str(jsonl_path)

    db_path = out_dir / db_filename
    if db_path.is_file():
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "probe_cycles" in tables:
                bss_ages_by_ts: Dict[float, List[int]] = {}
                if "bss_phy" in tables:
                    for ts_val, age_val in conn.execute("SELECT ts, age FROM bss_phy").fetchall():
                        if age_val is not None:
                            bss_ages_by_ts.setdefault(float(ts_val), []).append(int(age_val))
                for ts_val, status_val, lat_val, bss_cnt in conn.execute(
                    "SELECT ts, status, latency_ms, bss_count FROM probe_cycles"
                ).fetchall():
                    cycles.append(
                        {
                            "ts": ts_val,
                            "status": status_val,
                            "reason": "OK" if status_val == "LIVE" else "STANDBY",
                            "sock_path": "sqlite_recorded" if status_val == "LIVE" else None,
                            "latency_ms": lat_val,
                            "bss_count": bss_cnt,
                            "bss": [
                                {"age": a} for a in bss_ages_by_ts.get(float(ts_val), [])
                            ],
                        }
                    )
            if "hw_capabilities" in tables:
                for (caps_json,) in conn.execute(
                    "SELECT capabilities_json FROM hw_capabilities"
                ).fetchall():
                    try:
                        parsed = json.loads(caps_json)
                    except (TypeError, ValueError):
                        continue
                    caps = _extract_hw_caps(parsed)
                    if caps is not None:
                        hw_caps_list.append(caps)
            if "prima_field_evidence" in tables and "probe_cycles" in tables:
                live_ts = {
                    float(row[0])
                    for row in conn.execute(
                        "SELECT ts FROM probe_cycles WHERE status = 'LIVE'"
                    ).fetchall()
                }
                for ts_val, field_name, st_val in conn.execute(
                    "SELECT ts, field, status FROM prima_field_evidence"
                ).fetchall():
                    if float(ts_val) not in live_ts:
                        continue
                    if field_name not in REQUIRED_PRIMA_FIELDS:
                        continue
                    if st_val == "observed":
                        field_verdicts[field_name] = "observed"
                    elif st_val == "absent" and field_verdicts.get(field_name) != "observed":
                        field_verdicts[field_name] = "absent"
        except sqlite3.Error:
            return [], [], {}, None
        finally:
            if conn is not None:
                conn.close()
        return cycles, hw_caps_list, field_verdicts, str(db_path)

    return [], [], {}, None


def evaluate_wifi_phy_probe_gates(
    out_dir: Union[str, Path],
    *,
    jsonl_filename: str = "wifi_phy.jsonl",
    db_filename: str = "wifi_phy.db",
    soak_filename: str = "latest_soak.json",
    min_live_cycles: int = 1,
    max_scan_age_s: float = DEFAULT_MAX_SCAN_AGE_S,
    max_latency_ms: float = DEFAULT_MAX_PROBE_LATENCY_MS,
    min_observed_fields: int = 1,
    min_soak_duration_sec: float = DEFAULT_MIN_SOAK_DURATION_SEC,
    rss_budget_mb: float = DEFAULT_RSS_BUDGET_MB,
) -> Dict[str, Any]:
    """Evaluate graduation gates (Gates 1-4) for ``deck/lab/wifi_phy_probe.py``."""
    out_path = Path(out_dir)
    cycles, hw_caps_list, field_verdicts, artifact_source = _load_wifi_phy_artifacts(
        out_path,
        jsonl_filename=jsonl_filename,
        db_filename=db_filename,
    )

    # Gate 1: Verified socket health and bounded scan freshness
    if not cycles:
        g1: Dict[str, Any] = {
            "gate": 1,
            "name": "socket_health_and_scan_freshness",
            "status": "PENDING",
            "reason": f"no wifi_phy_probe artifacts found in {out_path}",
        }
    else:
        live_cycles = [
            c
            for c in cycles
            if c.get("status") == "LIVE"
            and c.get("reason", "OK") == "OK"
            and bool(c.get("sock_path"))
        ]
        latencies = [
            float(c["latency_ms"])
            for c in live_cycles
            if isinstance(c.get("latency_ms"), (int, float))
        ]
        max_lat = max(latencies) if latencies else None
        bss_ages: List[float] = []
        for c in live_cycles:
            for rec in c.get("bss") or []:
                if isinstance(rec, dict) and isinstance(rec.get("age"), (int, float)):
                    bss_ages.append(float(rec["age"]))
        max_age = max(bss_ages) if bss_ages else None

        g1_failures: List[str] = []
        if len(live_cycles) < min_live_cycles:
            g1_failures.append(
                f"live socket cycles {len(live_cycles)} < required {min_live_cycles}"
            )
        if max_lat is not None and max_lat > max_latency_ms:
            g1_failures.append(
                f"probe latency {max_lat}ms > budget {max_latency_ms}ms"
            )
        if max_age is not None and max_age > max_scan_age_s:
            g1_failures.append(
                f"BSS scan age {max_age}s > freshness budget {max_scan_age_s}s"
            )

        if g1_failures:
            g1 = {
                "gate": 1,
                "name": "socket_health_and_scan_freshness",
                "status": "FAIL",
                "reason": "; ".join(g1_failures),
                "live_cycles": len(live_cycles),
                "total_cycles": len(cycles),
                "max_latency_ms": max_lat,
                "max_bss_age_s": max_age,
                "artifact_source": artifact_source,
            }
        else:
            g1 = {
                "gate": 1,
                "name": "socket_health_and_scan_freshness",
                "status": "PASS",
                "reason": (
                    f"verified {len(live_cycles)} live socket cycle(s) "
                    f"(max_latency_ms={max_lat}, max_bss_age_s={max_age})"
                ),
                "live_cycles": len(live_cycles),
                "total_cycles": len(cycles),
                "max_latency_ms": max_lat,
                "max_bss_age_s": max_age,
                "artifact_source": artifact_source,
            }

    # Gate 2: Hardware capability inventory & UNVERIFIED_PRIMA_FIELDS empirical evidence
    if not cycles and not hw_caps_list:
        g2: Dict[str, Any] = {
            "gate": 2,
            "name": "hw_capabilities_and_prima_fields",
            "status": "PENDING",
            "reason": f"no hardware capability or field evidence found in {out_path}",
        }
    else:
        observed_fields = sorted(
            f for f, v in field_verdicts.items() if v == "observed"
        )
        absent_fields = sorted(
            f for f, v in field_verdicts.items() if v == "absent"
        )
        missing_fields = sorted(
            f for f in REQUIRED_PRIMA_FIELDS if f not in field_verdicts
        )

        g2_failures: List[str] = []
        if not hw_caps_list:
            g2_failures.append("missing recorded hw_capabilities inventory")
        if missing_fields:
            g2_failures.append(
                f"unverified prima fields lacking live evidence: {', '.join(missing_fields)}"
            )
        if len(observed_fields) < min_observed_fields:
            g2_failures.append(
                f"observed prima fields {len(observed_fields)} < required {min_observed_fields}"
            )

        latest_caps = hw_caps_list[-1] if hw_caps_list else {}
        con_mode = latest_caps.get("prima_con_mode") or {}
        iw_phy = latest_caps.get("iw_phy") or {}

        g2_metrics: Dict[str, Any] = {
            "observed_fields": observed_fields,
            "absent_fields": absent_fields,
            "missing_fields": missing_fields,
            "con_mode_exists": con_mode.get("exists"),
            "con_mode_value": con_mode.get("value"),
            "con_mode_root_writable": con_mode.get("root_writable"),
            "dual_radio_available": latest_caps.get("dual_radio_available"),
            "iw_available": iw_phy.get("available"),
        }
        if g2_failures:
            g2 = {
                "gate": 2,
                "name": "hw_capabilities_and_prima_fields",
                "status": "FAIL",
                "reason": "; ".join(g2_failures),
                **g2_metrics,
            }
        else:
            g2 = {
                "gate": 2,
                "name": "hw_capabilities_and_prima_fields",
                "status": "PASS",
                "reason": (
                    f"recorded hw_capabilities and live verdicts for all "
                    f"{len(REQUIRED_PRIMA_FIELDS)} prima fields "
                    f"(observed={len(observed_fields)}, absent={len(absent_fields)})"
                ),
                **g2_metrics,
            }

    g3 = evaluate_soak_gate(
        out_path,
        gate_number=3,
        gate_name="soak_20m_rss_under_350mb",
        soak_filename=soak_filename,
        min_duration_sec=min_soak_duration_sec,
        rss_budget_mb=rss_budget_mb,
        use_nominal_duration=True,
    )

    return assemble_gate_report(
        out_path,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; wifi_phy_probe is eligible for production promotion "
            "into deck/rf_collector.py and deck/deck_server.py"
        ),
        targets=["deck/rf_collector.py", "deck/deck_server.py"],
    )


def evaluate_wifi_motion_lab_gates(
    out_dir: Union[str, Path],
    *,
    state_filename: str = "wifi_motion_state.json",
    hw_caps_filename: str = "hw_capabilities.json",
    phy_out_dir: Optional[Union[str, Path]] = None,
    soak_filename: str = "latest_soak.json",
    max_scan_age_s: float = DEFAULT_MAX_SCAN_AGE_S,
    max_drop_rate_pct: float = DEFAULT_MAX_DROP_RATE_PCT,
    now: Optional[float] = None,
    min_soak_duration_sec: float = DEFAULT_MIN_SOAK_DURATION_SEC,
    rss_budget_mb: float = DEFAULT_RSS_BUDGET_MB,
) -> Dict[str, Any]:
    """Evaluate graduation gates (Gates 1-4) for ``deck/lab/wifi_motion_lab.py``."""
    out_path = Path(out_dir)
    state_path = out_path / state_filename
    state = load_json_opt(state_path)

    # Gate 1: Verified socket health and bounded scan freshness
    if not state:
        g1: Dict[str, Any] = {
            "gate": 1,
            "name": "socket_health_and_scan_freshness",
            "status": "PENDING",
            "reason": f"no wifi_motion_lab state file found at {state_path}",
        }
    else:
        link_status = state.get("link_status")
        source = state.get("source")
        samples_live = int(state.get("samples_live") or 0)
        drop_rate_pct = state.get("drop_rate_pct")
        scan_age_s = state.get("scan_age_s")
        ts_epoch = state.get("ts_epoch")
        stale_flag = state.get("stale") is True

        computed_age_s: Optional[float] = None
        if now is not None and isinstance(ts_epoch, (int, float)):
            computed_age_s = round(max(0.0, float(now) - float(ts_epoch)), 2)

        g1_failures: List[str] = []
        if link_status != "LIVE":
            g1_failures.append(f"link_status={link_status} (expected LIVE)")
        if not source or source == "none":
            g1_failures.append(f"source={source!r} (no live Wi-Fi source)")
        if samples_live < 1:
            g1_failures.append(f"samples_live={samples_live} < 1")
        if isinstance(drop_rate_pct, (int, float)) and float(drop_rate_pct) > max_drop_rate_pct:
            g1_failures.append(
                f"drop_rate_pct={drop_rate_pct}% > budget {max_drop_rate_pct}%"
            )
        if stale_flag:
            g1_failures.append("state marked stale=True")
        if isinstance(scan_age_s, (int, float)) and float(scan_age_s) > max_scan_age_s:
            g1_failures.append(
                f"scan_age_s={scan_age_s}s > freshness budget {max_scan_age_s}s"
            )
        if computed_age_s is not None and computed_age_s > max_scan_age_s:
            g1_failures.append(
                f"state age {computed_age_s}s > freshness budget {max_scan_age_s}s"
            )

        g1_metrics: Dict[str, Any] = {
            "link_status": link_status,
            "source": source,
            "samples_live": samples_live,
            "drop_rate_pct": drop_rate_pct,
            "scan_age_s": scan_age_s if scan_age_s is not None else computed_age_s,
        }
        if g1_failures:
            g1 = {
                "gate": 1,
                "name": "socket_health_and_scan_freshness",
                "status": "FAIL",
                "reason": "; ".join(g1_failures),
                **g1_metrics,
            }
        else:
            g1 = {
                "gate": 1,
                "name": "socket_health_and_scan_freshness",
                "status": "PASS",
                "reason": (
                    f"verified LIVE socket health via {source} "
                    f"(samples_live={samples_live}, drop_rate_pct={drop_rate_pct})"
                ),
                **g1_metrics,
            }

    # Gate 2: Recorded hardware capability evidence
    hw_caps = _extract_hw_caps(state) if state else None
    if hw_caps is None:
        hw_caps = _extract_hw_caps(load_json_opt(out_path / hw_caps_filename))
    if hw_caps is None:
        search_dirs: List[Path] = []
        if phy_out_dir is not None:
            search_dirs.append(Path(phy_out_dir))
        search_dirs.extend([out_path, out_path.parent / "wifi_phy_probe"])
        for candidate_dir in search_dirs:
            _, caps_list, _, _ = _load_wifi_phy_artifacts(candidate_dir)
            if caps_list:
                hw_caps = caps_list[-1]
                break

    if hw_caps is None:
        g2: Dict[str, Any] = {
            "gate": 2,
            "name": "hw_capabilities_evidence",
            "status": "PENDING" if not state else "FAIL",
            "reason": (
                f"no hardware capability inventory found in {out_path} "
                f"(expected {hw_caps_filename} or wifi_phy_probe artifacts)"
            ),
        }
    else:
        con_mode = hw_caps.get("prima_con_mode") or {}
        iw_phy = hw_caps.get("iw_phy") or {}
        g2 = {
            "gate": 2,
            "name": "hw_capabilities_evidence",
            "status": "PASS",
            "reason": (
                f"recorded hw_capabilities (con_mode_exists={con_mode.get('exists')}, "
                f"dual_radio={hw_caps.get('dual_radio_available')}, "
                f"iw_available={iw_phy.get('available')})"
            ),
            "con_mode_exists": con_mode.get("exists"),
            "con_mode_value": con_mode.get("value"),
            "con_mode_root_writable": con_mode.get("root_writable"),
            "dual_radio_available": hw_caps.get("dual_radio_available"),
            "iw_available": iw_phy.get("available"),
        }

    g3 = evaluate_soak_gate(
        out_path,
        gate_number=3,
        gate_name="soak_20m_rss_under_350mb",
        soak_filename=soak_filename,
        min_duration_sec=min_soak_duration_sec,
        rss_budget_mb=rss_budget_mb,
        use_nominal_duration=True,
    )

    return assemble_gate_report(
        out_path,
        [g1, g2, g3],
        gate4_name="production_promotion",
        ready_reason=(
            "Gates 1-3 passed; wifi_motion_lab is eligible for production promotion "
            "into deck/rf_collector.py and deck/deck_server.py"
        ),
        targets=["deck/rf_collector.py", "deck/deck_server.py"],
    )


LAB_GATE_REGISTRY: Dict[str, Dict[str, Any]] = {
    "wifi_phy_probe": {
        "evaluator": evaluate_wifi_phy_probe_gates,
        "criteria": (
            "verified_socket_health",
            "bounded_scan_freshness",
            "recorded_hw_capabilities",
            "unverified_prima_fields_evidence",
            "soak_20m_rss_under_350mb",
        ),
        "targets": ("deck/rf_collector.py", "deck/deck_server.py"),
    },
    "wifi_motion_lab": {
        "evaluator": evaluate_wifi_motion_lab_gates,
        "criteria": (
            "verified_socket_health",
            "bounded_scan_freshness",
            "recorded_hw_capabilities",
            "soak_20m_rss_under_350mb",
        ),
        "targets": ("deck/rf_collector.py", "deck/deck_server.py"),
    },
}


def list_registered_lab_gates() -> List[str]:
    """Return sorted names of lab modules registered in ``LAB_GATE_REGISTRY``."""
    return sorted(LAB_GATE_REGISTRY.keys())


def get_lab_gate_evaluator(module_name: str) -> Callable[..., Dict[str, Any]]:
    """Look up the registered graduation gate evaluator for ``module_name``."""
    entry = LAB_GATE_REGISTRY.get(module_name)
    if entry is None:
        raise KeyError(f"No graduation gate registered for lab module: {module_name!r}")
    return entry["evaluator"]


def evaluate_registered_lab_gates(
    module_name: str,
    out_dir: Union[str, Path],
    **kwargs: Any,
) -> Dict[str, Any]:
    """Evaluate graduation gates for a registered lab module."""
    evaluator = get_lab_gate_evaluator(module_name)
    return evaluator(out_dir, **kwargs)


__all__ = [
    "DEFAULT_MAX_DROP_RATE_PCT",
    "DEFAULT_MAX_PROBE_LATENCY_MS",
    "DEFAULT_MAX_SCAN_AGE_S",
    "DEFAULT_MIN_SOAK_DURATION_SEC",
    "DEFAULT_RSS_BUDGET_MB",
    "LAB_GATE_REGISTRY",
    "REQUIRED_PRIMA_FIELDS",
    "assemble_gate_report",
    "evaluate_registered_lab_gates",
    "evaluate_soak_gate",
    "evaluate_wifi_motion_lab_gates",
    "evaluate_wifi_phy_probe_gates",
    "get_lab_gate_evaluator",
    "list_registered_lab_gates",
    "run_gates_cli",
]
