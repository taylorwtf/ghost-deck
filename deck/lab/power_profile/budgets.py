#!/usr/bin/env python3
"""Shared power, thermal, voltage, and delta-savings budget evaluator.

Supports both inline evaluation (from Stage 1 ``probe.py`` and Stage 2
``profiles.py``) and offline verification of saved Stage 1
(``baseline_benchmark.jsonl``) and Stage 2 (``profile_session.jsonl``) logs.

Strictly Python 3 standard library only, offline-first, self-healing, and
ZERO-MOCK: missing or unreadable telemetry is never defaulted to 0 and
produces an explicit ``INSUFFICIENT_DATA`` verdict.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

if __package__ in (None, ""):
    sys.path.insert(
        0,
        str(Path(__file__).resolve().parent.parent.parent.parent),
    )

from deck.lab.power_profile import (
    EXIT_CODE_FAIL,
    EXIT_CODE_INSUFFICIENT_DATA,
    EXIT_CODE_INVALID_ARGS,
    EXIT_CODE_PASS,
    VERDICT_FAIL,
    VERDICT_INSUFFICIENT_DATA,
    VERDICT_PASS,
)
from deck.lab.power_profile.io_utils import utc_iso

BUDGET_SCHEMA_VERSION = 1

_ALLOWED_TOP_LEVEL_KEYS = frozenset({"schema_version", "name", "description", "limits"})

_FLOAT_LIMIT_KEYS = frozenset(
    {
        "max_mean_mw",
        "max_peak_mw",
        "max_mean_temp_c",
        "max_peak_temp_c",
        "min_voltage_now",
        "max_mean_delta_mw",
        "max_mean_delta_max_temp_c",
    }
)

_INT_SAMPLE_LIMIT_KEYS = frozenset(
    {
        "min_samples",
        "min_valid_mw_samples",
        "min_valid_temp_samples",
        "min_valid_voltage_samples",
    }
)

_ALLOWED_LIMIT_KEYS = _FLOAT_LIMIT_KEYS | _INT_SAMPLE_LIMIT_KEYS

# Deterministic rule evaluation order:
# (limit_key, metric_key, operator, insufficient_on_breach, label)
_RULE_SPECS: Tuple[Tuple[str, str, str, bool, str], ...] = (
    ("min_samples", "samples", ">=", True, "total samples"),
    ("min_valid_mw_samples", "valid_mw_samples", ">=", True, "valid mW samples"),
    ("min_valid_temp_samples", "valid_temp_samples", ">=", True, "valid temp samples"),
    (
        "min_valid_voltage_samples",
        "valid_voltage_samples",
        ">=",
        True,
        "valid voltage_now samples",
    ),
    ("max_mean_mw", "mean_mw", "<=", False, "mean mW"),
    ("max_peak_mw", "peak_mw", "<=", False, "peak mW"),
    ("max_mean_temp_c", "mean_max_temp_c", "<=", False, "mean max_temp_c"),
    ("max_peak_temp_c", "peak_max_temp_c", "<=", False, "peak max_temp_c"),
    ("min_voltage_now", "min_voltage_now", ">=", False, "min voltage_now"),
    ("max_mean_delta_mw", "mean_delta_mW", "<=", False, "mean delta_mW"),
    (
        "max_mean_delta_max_temp_c",
        "mean_delta_max_temp_c",
        "<=",
        False,
        "mean delta_max_temp_c",
    ),
)


class BudgetValidationError(ValueError):
    """Raised when a budget file or dictionary fails schema validation."""


def _reject_nonfinite_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant not allowed: {token}")


def _as_finite_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        fval = float(value)
        return fval if math.isfinite(fval) else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            fval = float(text)
        except ValueError:
            return None
        return fval if math.isfinite(fval) else None
    return None


def parse_voltage_now(value: Any) -> Optional[int]:
    """Parse sysfs/JSON ``voltage_now`` (microvolts) to int, or ``None`` if unreadable."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return None
    return None


def verdict_to_exit_code(verdict: str) -> int:
    """Map a budget verdict string to its canonical CLI exit code."""
    if verdict == VERDICT_PASS:
        return EXIT_CODE_PASS
    if verdict == VERDICT_FAIL:
        return EXIT_CODE_FAIL
    if verdict == VERDICT_INSUFFICIENT_DATA:
        return EXIT_CODE_INSUFFICIENT_DATA
    raise ValueError(f"Unknown verdict: {verdict!r}")


def validate_budget(raw: Any) -> Dict[str, Any]:
    """Validate and normalize a budget configuration mapping."""
    if not isinstance(raw, Mapping):
        raise BudgetValidationError("Budget configuration must be a JSON object.")

    unknown_top = sorted(set(raw.keys()) - _ALLOWED_TOP_LEVEL_KEYS)
    if unknown_top:
        raise BudgetValidationError(
            f"Unknown top-level budget key(s): {', '.join(unknown_top)}"
        )

    version = raw.get("schema_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise BudgetValidationError(
            f"schema_version must be integer {BUDGET_SCHEMA_VERSION}."
        )
    if version != BUDGET_SCHEMA_VERSION:
        raise BudgetValidationError(
            f"Unsupported budget schema_version {version}; expected {BUDGET_SCHEMA_VERSION}."
        )

    name = raw.get("name")
    if name is not None and not isinstance(name, str):
        raise BudgetValidationError("Budget 'name' must be a string if provided.")

    description = raw.get("description")
    if description is not None and not isinstance(description, str):
        raise BudgetValidationError("Budget 'description' must be a string if provided.")

    raw_limits = raw.get("limits")
    if not isinstance(raw_limits, Mapping) or not raw_limits:
        raise BudgetValidationError(
            "Budget 'limits' must be a non-empty JSON object."
        )

    unknown_limits = sorted(set(raw_limits.keys()) - _ALLOWED_LIMIT_KEYS)
    if unknown_limits:
        raise BudgetValidationError(
            f"Unknown budget limit key(s): {', '.join(unknown_limits)}"
        )

    limits: Dict[str, Union[int, float]] = {}
    for key, val in raw_limits.items():
        if key in _INT_SAMPLE_LIMIT_KEYS:
            if isinstance(val, bool) or not isinstance(val, int) or val < 1:
                raise BudgetValidationError(
                    f"Budget limit '{key}' must be an integer >= 1."
                )
            limits[key] = val
        else:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise BudgetValidationError(
                    f"Budget limit '{key}' must be a finite number."
                )
            fval = float(val)
            if not math.isfinite(fval):
                raise BudgetValidationError(
                    f"Budget limit '{key}' must be a finite number."
                )
            limits[key] = fval

    normalized: Dict[str, Any] = {
        "schema_version": BUDGET_SCHEMA_VERSION,
        "limits": limits,
    }
    if name is not None:
        normalized["name"] = name
    if description is not None:
        normalized["description"] = description
    return normalized


def load_budget(
    source: Union[str, os.PathLike[str], Mapping[str, Any]],
) -> Dict[str, Any]:
    """Load and validate a budget from a JSON file path or mapping."""
    if isinstance(source, Mapping):
        return validate_budget(source)

    path_str = os.fspath(source)
    try:
        with open(path_str, "r", encoding="utf-8") as handle:
            raw = json.load(handle, parse_constant=_reject_nonfinite_json_constant)
    except OSError as exc:
        raise BudgetValidationError(
            f"Unable to read budget file {path_str!r}: {exc}"
        ) from exc
    except (json.JSONDecodeError, ValueError) as exc:
        raise BudgetValidationError(
            f"Invalid JSON in budget file {path_str!r}: {exc}"
        ) from exc

    return validate_budget(raw)


def _extract_voltage_now(record: Mapping[str, Any]) -> Optional[int]:
    if "voltage_now" in record:
        return parse_voltage_now(record.get("voltage_now"))
    battery = record.get("battery")
    if isinstance(battery, Mapping):
        return parse_voltage_now(battery.get("voltage_now"))
    return None


def summarize_samples(samples: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Aggregate Stage 1 or Stage 2 sample records into evaluation metrics.

    Never fabricates or defaults missing values to 0.
    """
    mw_values: List[float] = []
    temp_values: List[float] = []
    voltage_values: List[int] = []
    delta_mw_values: List[float] = []
    delta_temp_values: List[float] = []

    for rec in samples:
        mw = _as_finite_float(rec.get("mW"))
        if mw is not None:
            mw_values.append(mw)

        temp = _as_finite_float(rec.get("max_temp_c"))
        if temp is not None:
            temp_values.append(temp)

        voltage = _extract_voltage_now(rec)
        if voltage is not None:
            voltage_values.append(voltage)

        delta_mw = _as_finite_float(rec.get("delta_mW"))
        if delta_mw is not None:
            delta_mw_values.append(delta_mw)

        delta_temp = _as_finite_float(rec.get("delta_max_temp_c"))
        if delta_temp is not None:
            delta_temp_values.append(delta_temp)

    return {
        "samples": len(samples),
        "valid_mw_samples": len(mw_values),
        "min_mw": round(min(mw_values), 2) if mw_values else None,
        "peak_mw": round(max(mw_values), 2) if mw_values else None,
        "mean_mw": (
            round(sum(mw_values) / len(mw_values), 2) if mw_values else None
        ),
        "valid_temp_samples": len(temp_values),
        "min_max_temp_c": round(min(temp_values), 2) if temp_values else None,
        "peak_max_temp_c": round(max(temp_values), 2) if temp_values else None,
        "mean_max_temp_c": (
            round(sum(temp_values) / len(temp_values), 2) if temp_values else None
        ),
        "valid_voltage_samples": len(voltage_values),
        "min_voltage_now": min(voltage_values) if voltage_values else None,
        "max_voltage_now": max(voltage_values) if voltage_values else None,
        "mean_voltage_now": (
            round(sum(voltage_values) / len(voltage_values), 2)
            if voltage_values
            else None
        ),
        "valid_delta_mw_samples": len(delta_mw_values),
        "mean_delta_mW": (
            round(sum(delta_mw_values) / len(delta_mw_values), 2)
            if delta_mw_values
            else None
        ),
        "valid_delta_temp_samples": len(delta_temp_values),
        "mean_delta_max_temp_c": (
            round(sum(delta_temp_values) / len(delta_temp_values), 2)
            if delta_temp_values
            else None
        ),
    }


def evaluate_metrics(
    metrics: Mapping[str, Any],
    budget: Union[str, os.PathLike[str], Mapping[str, Any]],
) -> Dict[str, Any]:
    """Evaluate aggregated metrics against a validated budget configuration."""
    validated = load_budget(budget)
    limits = validated["limits"]

    rules: List[Dict[str, Any]] = []
    passed_count = 0
    failed_count = 0
    insufficient_count = 0

    for limit_key, metric_key, operator, insufficient_on_breach, label in _RULE_SPECS:
        if limit_key not in limits:
            continue
        threshold = limits[limit_key]
        actual = metrics.get(metric_key)

        if actual is None:
            rule_verdict = VERDICT_INSUFFICIENT_DATA
            detail = f"{label} unavailable (missing or zero valid samples)"
            insufficient_count += 1
        else:
            if operator == "<=":
                ok = actual <= threshold
            else:
                ok = actual >= threshold

            if ok:
                rule_verdict = VERDICT_PASS
                detail = f"{label} {actual} {operator} {threshold}"
                passed_count += 1
            elif insufficient_on_breach:
                rule_verdict = VERDICT_INSUFFICIENT_DATA
                detail = (
                    f"{label} {actual} < required minimum {threshold}"
                )
                insufficient_count += 1
            else:
                rule_verdict = VERDICT_FAIL
                detail = (
                    f"{label} {actual} breached limit ({operator} {threshold})"
                )
                failed_count += 1

        rules.append(
            {
                "rule": limit_key,
                "metric": metric_key,
                "operator": operator,
                "threshold": threshold,
                "actual": actual,
                "verdict": rule_verdict,
                "detail": detail,
            }
        )

    if failed_count > 0:
        overall = VERDICT_FAIL
    elif insufficient_count > 0:
        overall = VERDICT_INSUFFICIENT_DATA
    else:
        overall = VERDICT_PASS

    payload: Dict[str, Any] = {
        "schema_version": validated["schema_version"],
        "verdict": overall,
        "exit_code": verdict_to_exit_code(overall),
        "passed_rules": passed_count,
        "failed_rules": failed_count,
        "insufficient_data_rules": insufficient_count,
        "total_rules": len(rules),
        "metrics": dict(metrics),
        "rules": rules,
    }
    if "name" in validated:
        payload["budget_name"] = validated["name"]
    return payload


def evaluate_samples(
    samples: Sequence[Mapping[str, Any]],
    budget: Union[str, os.PathLike[str], Mapping[str, Any]],
) -> Dict[str, Any]:
    """Summarize raw telemetry sample records and evaluate them against a budget."""
    metrics = summarize_samples(samples)
    return evaluate_metrics(metrics, budget)


def read_jsonl_samples(
    path: Union[str, os.PathLike[str]],
    *,
    event_filter: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    """Read sample records from a Stage 1 or Stage 2 JSONL log file.

    Malformed JSON lines are counted and skipped cleanly without crashing.
    Raises ``OSError`` if the file cannot be opened or read.
    """
    path_str = os.fspath(path)
    allowed_events = set(event_filter) if event_filter is not None else None
    stage1_samples: List[Dict[str, Any]] = []
    stage2_samples: List[Dict[str, Any]] = []
    total_lines = 0
    malformed_lines = 0

    with open(path_str, "r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            text = line.strip()
            if not text:
                continue
            total_lines += 1
            try:
                rec = json.loads(text, parse_constant=_reject_nonfinite_json_constant)
            except (json.JSONDecodeError, ValueError):
                malformed_lines += 1
                continue
            if not isinstance(rec, dict):
                malformed_lines += 1
                continue
            event = rec.get("event")
            if allowed_events is not None and event not in allowed_events:
                continue
            if event == "baseline_sample":
                stage1_samples.append(rec)
            elif event == "profile_sample":
                stage2_samples.append(rec)

    return {
        "path": path_str,
        "total_lines": total_lines,
        "malformed_lines": malformed_lines,
        "stage1_samples": stage1_samples,
        "stage2_samples": stage2_samples,
    }


def evaluate_jsonl_logs(
    budget: Union[str, os.PathLike[str], Mapping[str, Any]],
    *,
    stage1_log: Optional[Union[str, os.PathLike[str]]] = None,
    stage2_log: Optional[Union[str, os.PathLike[str]]] = None,
    logs: Optional[Sequence[Union[str, os.PathLike[str]]]] = None,
) -> Dict[str, Any]:
    """Evaluate saved Stage 1 and/or Stage 2 JSONL logs against a budget."""
    validated_budget = load_budget(budget)

    stage1_samples: List[Dict[str, Any]] = []
    stage2_samples: List[Dict[str, Any]] = []
    sources: List[Dict[str, Any]] = []

    if stage1_log is not None:
        info = read_jsonl_samples(stage1_log, event_filter=("baseline_sample",))
        stage1_samples.extend(info["stage1_samples"])
        sources.append(
            {
                "role": "stage1",
                "path": info["path"],
                "total_lines": info["total_lines"],
                "malformed_lines": info["malformed_lines"],
                "samples_loaded": len(info["stage1_samples"]),
            }
        )

    if stage2_log is not None:
        info = read_jsonl_samples(stage2_log, event_filter=("profile_sample",))
        stage2_samples.extend(info["stage2_samples"])
        sources.append(
            {
                "role": "stage2",
                "path": info["path"],
                "total_lines": info["total_lines"],
                "malformed_lines": info["malformed_lines"],
                "samples_loaded": len(info["stage2_samples"]),
            }
        )

    if logs:
        for log_path in logs:
            info = read_jsonl_samples(log_path)
            stage1_samples.extend(info["stage1_samples"])
            stage2_samples.extend(info["stage2_samples"])
            sources.append(
                {
                    "role": "auto",
                    "path": info["path"],
                    "total_lines": info["total_lines"],
                    "malformed_lines": info["malformed_lines"],
                    "stage1_samples_loaded": len(info["stage1_samples"]),
                    "stage2_samples_loaded": len(info["stage2_samples"]),
                }
            )

    if not sources:
        raise ValueError("At least one log path (--stage1-log, --stage2-log, or --log) is required.")

    stage1_metrics: Optional[Dict[str, Any]] = (
        summarize_samples(stage1_samples) if stage1_samples else None
    )

    # When Stage 2 samples are present, evaluate the active profile session.
    # If Stage 2 records lack inline delta_mW / delta_max_temp_c and Stage 1
    # baseline samples are available, compute cross-log mean deltas.
    if stage2_samples or stage2_log is not None:
        target_metrics = summarize_samples(stage2_samples)
        if stage1_metrics is not None:
            if (
                target_metrics["mean_delta_mW"] is None
                and target_metrics["mean_mw"] is not None
                and stage1_metrics["mean_mw"] is not None
            ):
                target_metrics["mean_delta_mW"] = round(
                    target_metrics["mean_mw"] - stage1_metrics["mean_mw"], 2
                )
            if (
                target_metrics["mean_delta_max_temp_c"] is None
                and target_metrics["mean_max_temp_c"] is not None
                and stage1_metrics["mean_max_temp_c"] is not None
            ):
                target_metrics["mean_delta_max_temp_c"] = round(
                    target_metrics["mean_max_temp_c"] - stage1_metrics["mean_max_temp_c"],
                    2,
                )
    else:
        target_metrics = summarize_samples(stage1_samples)

    budget_verdict = evaluate_metrics(target_metrics, validated_budget)
    result: Dict[str, Any] = {
        "stage": "budget_evaluation",
        "utc": utc_iso(),
        "verdict": budget_verdict["verdict"],
        "exit_code": budget_verdict["exit_code"],
        "sources": sources,
        "budget_verdict": budget_verdict,
    }
    if stage1_metrics is not None and (stage2_samples or stage2_log is not None):
        result["stage1_baseline_metrics"] = stage1_metrics
    return result


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Offline power, thermal, voltage, and delta-savings budget evaluator "
            "for Stage 1 (baseline_benchmark.jsonl) and Stage 2 "
            "(profile_session.jsonl) logs."
        )
    )
    parser.add_argument(
        "--budget",
        required=True,
        help="Path to versioned JSON budget file (schema_version=1).",
    )
    parser.add_argument(
        "--stage1-log",
        default=None,
        help="Path to Stage 1 baseline_benchmark.jsonl log file.",
    )
    parser.add_argument(
        "--stage2-log",
        default=None,
        help="Path to Stage 2 profile_session.jsonl log file.",
    )
    parser.add_argument(
        "--log",
        action="append",
        default=None,
        help="Path to a Stage 1 or Stage 2 JSONL log file (auto-detected, repeatable).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    if not (args.stage1_log or args.stage2_log or args.log):
        print(
            json.dumps(
                {
                    "stage": "budget_evaluation",
                    "utc": utc_iso(),
                    "reason": "missing_log_argument",
                    "message": "Provide at least one of --stage1-log, --stage2-log, or --log.",
                },
                indent=2,
                sort_keys=True,
            )
        )
        return EXIT_CODE_INVALID_ARGS

    try:
        validated_budget = load_budget(args.budget)
    except BudgetValidationError as exc:
        print(
            json.dumps(
                {
                    "stage": "budget_evaluation",
                    "utc": utc_iso(),
                    "reason": "invalid_budget",
                    "budget_path": args.budget,
                    "message": str(exc),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return EXIT_CODE_INVALID_ARGS

    try:
        result = evaluate_jsonl_logs(
            validated_budget,
            stage1_log=args.stage1_log,
            stage2_log=args.stage2_log,
            logs=args.log,
        )
    except (OSError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "stage": "budget_evaluation",
                    "utc": utc_iso(),
                    "reason": "log_read_error",
                    "message": str(exc),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return EXIT_CODE_INVALID_ARGS

    result["budget_path"] = args.budget
    print(json.dumps(result, indent=2, sort_keys=True))
    return int(result["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "BUDGET_SCHEMA_VERSION",
    "BudgetValidationError",
    "evaluate_jsonl_logs",
    "evaluate_metrics",
    "evaluate_samples",
    "load_budget",
    "main",
    "parse_voltage_now",
    "read_jsonl_samples",
    "summarize_samples",
    "validate_budget",
    "verdict_to_exit_code",
]
