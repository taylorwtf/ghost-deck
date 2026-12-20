"""Offline Python 3 stdlib validators for TB-X704V DTS draft and NT51021B manifest.

Validates syntax, required verified bindings (a506_zap PIL firmware, goodix-ts),
explicit UNVERIFIED hardware markers, and ZERO-MOCK compliance completely
offline without requiring ``dtc`` or network access.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from . import DTS_DRAFT_PATH, PANEL_MANIFEST_PATH

REQUIRED_DTS_INCLUDES = (
    "msm8953.dtsi",
    "pm8953.dtsi",
    "pmi8950.dtsi",
)

REQUIRED_DTS_BINDINGS = (
    "a506_zap",
    "goodix",
    "nt51021b",
    "wcn3680",
    "lenovo,tb-x704v",
    "&mpss",
    "mpss_mem",
)

_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")


def _strip_dts_comments(text: str) -> str:
    without_block = _BLOCK_COMMENT_RE.sub("", text)
    return _LINE_COMMENT_RE.sub("", without_block)


def validate_dts_draft(
    dts_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Perform offline syntax and structural validation of the TB-X704V DTS draft."""
    path = Path(dts_path) if dts_path is not None else DTS_DRAFT_PATH
    errors: List[str] = []
    warnings: List[str] = []

    if path.is_symlink():
        return {
            "valid": False,
            "path": str(path),
            "errors": ["DTS path must not be a symlink"],
            "warnings": [],
        }
    if not path.is_file():
        return {
            "valid": False,
            "path": str(path),
            "errors": [f"DTS draft file missing: {path}"],
            "warnings": [],
        }

    raw_text = path.read_text(encoding="utf-8")
    stripped = _strip_dts_comments(raw_text)

    if "/dts-v1/;" not in stripped:
        errors.append("Missing required '/dts-v1/;' header")

    # Brace balance check
    depth = 0
    for idx, ch in enumerate(stripped):
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                errors.append(f"Unmatched closing brace '}}' at offset {idx}")
                break
    if depth > 0:
        errors.append(f"Unclosed '{{' brace(s) remaining: depth={depth}")

    # Closing node braces in DTS must terminate with '};'
    for match in re.finditer(r"\}\s*([^;\s])", stripped):
        errors.append(f"Node closing brace not followed by ';' near '{match.group(0)}'")

    # Required includes
    for inc in REQUIRED_DTS_INCLUDES:
        if f'#include "{inc}"' not in stripped:
            errors.append(f"Missing required DTS include: {inc}")

    # Required verified and tracked bindings
    lowered = stripped.lower()
    for binding in REQUIRED_DTS_BINDINGS:
        if binding.lower() not in lowered:
            errors.append(f"Missing required DTS binding/token: {binding}")

    # Explicit UNVERIFIED markers must be present in comments
    unverified_count = len(re.findall(r"\bUNVERIFIED\b", raw_text))
    if unverified_count < 3:
        errors.append(
            f"Expected explicit UNVERIFIED hardware markers (>=3), found {unverified_count}"
        )

    # Ensure &mpss and mpss_mem placeholders carry explicit UNVERIFIED markers nearby
    for modem_token in ("&mpss", "mpss_mem"):
        idx = raw_text.lower().find(modem_token)
        if idx != -1:
            window = raw_text[max(0, idx - 400) : min(len(raw_text), idx + 400)]
            if not re.search(r"\bUNVERIFIED\b", window):
                errors.append(
                    f"Modem placeholder '{modem_token}' must include an explicit UNVERIFIED marker"
                )

    verified_count = len(re.findall(r"\bVERIFIED\b", raw_text))
    if verified_count < 2:
        warnings.append(
            f"Expected explicit VERIFIED evidence markers (>=2), found {verified_count}"
        )

    return {
        "valid": len(errors) == 0,
        "path": str(path),
        "errors": errors,
        "warnings": warnings,
        "metrics": {
            "lines": len(raw_text.splitlines()),
            "bytes": len(raw_text.encode("utf-8")),
            "unverified_markers": unverified_count,
            "verified_markers": verified_count,
        },
    }


def validate_panel_manifest(
    manifest_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Perform offline schema and ZERO-MOCK validation of the NT51021B panel manifest."""
    path = Path(manifest_path) if manifest_path is not None else PANEL_MANIFEST_PATH
    errors: List[str] = []
    warnings: List[str] = []

    if path.is_symlink():
        return {
            "valid": False,
            "path": str(path),
            "errors": ["Panel manifest path must not be a symlink"],
            "warnings": [],
        }
    if not path.is_file():
        return {
            "valid": False,
            "path": str(path),
            "errors": [f"Panel manifest file missing: {path}"],
            "warnings": [],
        }

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return {
            "valid": False,
            "path": str(path),
            "errors": [f"Invalid JSON in panel manifest: {exc}"],
            "warnings": [],
        }

    if not isinstance(data, dict):
        return {
            "valid": False,
            "path": str(path),
            "errors": ["Panel manifest root must be a JSON object"],
            "warnings": [],
        }

    if data.get("generator") != "linux-mdss-dsi-panel-driver-generator":
        errors.append("Manifest 'generator' must be 'linux-mdss-dsi-panel-driver-generator'")

    required_sections = (
        "panel",
        "physical",
        "dsi",
        "timings",
        "regulators",
        "gpios",
        "init_sequence_placeholders",
        "downstream_dtb_extraction",
        "unverified_hardware_assumptions",
    )
    for sec in required_sections:
        if sec not in data:
            errors.append(f"Missing required manifest section: '{sec}'")

    panel = data.get("panel")
    if isinstance(panel, dict):
        if panel.get("controller") != "NT51021B":
            errors.append("panel.controller must be 'NT51021B'")
        if "UNVERIFIED" not in str(panel.get("verification_status", "")):
            errors.append("panel.verification_status must explicitly contain 'UNVERIFIED'")
    elif "panel" in data:
        errors.append("panel section must be a JSON object")

    timings = data.get("timings")
    if isinstance(timings, dict):
        if timings.get("hactive") != 1920 or timings.get("vactive") != 1200:
            errors.append("timings must specify 1920x1200 active resolution")
        if timings.get("verified") is not False:
            errors.append("timings.verified must be false until downstream DTB extraction")
        for timing_key in (
            "hfront_porch",
            "hsync_len",
            "hback_porch",
            "vfront_porch",
            "vsync_len",
            "vback_porch",
            "clock_khz",
        ):
            if timing_key not in timings:
                errors.append(f"timings missing required placeholder key '{timing_key}'")
    elif "timings" in data:
        errors.append("timings section must be a JSON object")

    init_seq = data.get("init_sequence_placeholders")
    if isinstance(init_seq, dict):
        if init_seq.get("verified") is not False:
            errors.append(
                "init_sequence_placeholders.verified must be false until downstream DTB extraction"
            )
        if init_seq.get("on_commands") != [] or init_seq.get("off_commands") != []:
            errors.append(
                "ZERO-MOCK violation: unverified init_sequence_placeholders commands must remain empty lists"
            )
    elif "init_sequence_placeholders" in data:
        errors.append("init_sequence_placeholders must be a JSON object")

    assumptions = data.get("unverified_hardware_assumptions")
    if not isinstance(assumptions, list) or len(assumptions) < 2:
        errors.append("unverified_hardware_assumptions must list at least 2 explicit assumptions")

    return {
        "valid": len(errors) == 0,
        "path": str(path),
        "errors": errors,
        "warnings": warnings,
        "metrics": {
            "controller": panel.get("controller") if isinstance(panel, dict) else None,
            "assumption_count": len(assumptions) if isinstance(assumptions, list) else 0,
        },
    }


def validate_all_offline_artifacts(
    *,
    dts_path: Optional[Union[str, Path]] = None,
    manifest_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Run both offline DTS and NT51021B panel manifest validators."""
    dts_result = validate_dts_draft(dts_path=dts_path)
    manifest_result = validate_panel_manifest(manifest_path=manifest_path)
    return {
        "valid": bool(dts_result["valid"] and manifest_result["valid"]),
        "dts": dts_result,
        "panel_manifest": manifest_result,
    }
