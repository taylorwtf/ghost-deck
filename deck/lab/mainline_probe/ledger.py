"""Bounded local verification artifact ledger for ``deck/lab/mainline_probe/``.

Persists per-stage verification results (Steps 1 to 4 of the TB-X704V Linux
7.3.0 real-signal verification plan) under ``lab_runtime_dir("mainline_probe")``
using atomic JSON writes so operators can iterate on individual boot stages
without losing prior recorded stage evidence.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Union

from deck.lab.runtime import load_json_opt, utc_iso, write_json_atomic

from . import MODULE_NAME
from .ram_boot import has_symlink_in_path

LEDGER_FILENAME = "verification_ledger.json"
LEDGER_SCHEMA_VERSION = 1

_MAX_STR_LEN = 240
_MAX_LIST_ITEMS = 20
_MAX_DICT_KEYS = 32


def _bound_value(value: Any, *, depth: int = 0) -> Any:
    """Keep persisted ledger evidence strictly bounded for internal flash safety."""
    if depth >= 4:
        return str(value)[:_MAX_STR_LEN]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:_MAX_STR_LEN]
    if isinstance(value, (list, tuple)):
        return [_bound_value(item, depth=depth + 1) for item in list(value)[:_MAX_LIST_ITEMS]]
    if isinstance(value, Mapping):
        out: Dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= _MAX_DICT_KEYS:
                break
            out[str(k)[:64]] = _bound_value(v, depth=depth + 1)
        return out
    return str(value)[:_MAX_STR_LEN]


def ledger_path(runtime_dir: Union[str, Path]) -> Path:
    return Path(runtime_dir) / LEDGER_FILENAME


def empty_ledger() -> Dict[str, Any]:
    return {
        "schema_version": LEDGER_SCHEMA_VERSION,
        "module": MODULE_NAME,
        "updated_at": None,
        "steps": {},
    }


def load_verification_ledger(runtime_dir: Union[str, Path]) -> Dict[str, Any]:
    """Load the local verification ledger if present, non-symlink, and valid."""
    target = ledger_path(runtime_dir)
    if has_symlink_in_path(target):
        return empty_ledger()
    data = load_json_opt(target)
    if not isinstance(data, dict) or not isinstance(data.get("steps"), dict):
        return empty_ledger()
    return {
        "schema_version": int(data.get("schema_version", LEDGER_SCHEMA_VERSION)),
        "module": str(data.get("module", MODULE_NAME)),
        "updated_at": data.get("updated_at"),
        "steps": dict(data.get("steps", {})),
    }


def update_ledger_step(
    runtime_dir: Union[str, Path],
    step: Union[int, str],
    *,
    name: str,
    status: str,
    ready: bool,
    reason: str,
    evidence: Optional[Mapping[str, Any]] = None,
    updated_at: Optional[str] = None,
) -> Dict[str, Any]:
    """Atomically update a single step entry in the local verification ledger.

    Preserves all other recorded step entries so iterating on one stage (e.g.
    retrying Stage 2 with a rebuilt kernel image) never clobbers prior stages.
    """
    target = ledger_path(runtime_dir)
    if has_symlink_in_path(target):
        raise ValueError(f"Refusing symlinked verification ledger path: {target}")

    ledger = load_verification_ledger(runtime_dir)
    ts = updated_at or utc_iso()
    step_key = str(step).strip()

    steps = dict(ledger.get("steps", {}))
    steps[step_key] = {
        "step": step_key,
        "name": name,
        "status": status,
        "ready": bool(ready),
        "reason": reason,
        "updated_at": ts,
        "evidence": _bound_value(evidence or {}),
    }

    ledger["schema_version"] = LEDGER_SCHEMA_VERSION
    ledger["module"] = MODULE_NAME
    ledger["updated_at"] = ts
    ledger["steps"] = steps

    write_json_atomic(target, ledger, mode=0o600)
    return ledger
