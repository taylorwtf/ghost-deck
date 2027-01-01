"""Offline Python 3 stdlib validators for TB-X704V DTS draft and NT51021B manifest.

Validates syntax, required verified bindings (a506_zap PIL firmware, goodix-ts),
explicit UNVERIFIED hardware markers, and ZERO-MOCK compliance completely
offline without requiring ``dtc`` or network access.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from . import (
    DTS_DRAFT_PATH,
    FILE_READ_MISSING,
    FILE_READ_OK,
    FILE_READ_UNSAFE_PATH,
    PANEL_MANIFEST_PATH,
    read_regular_file_text_with_status,
)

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
)

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _is_valid_utc_timestamp(value: str) -> bool:
    normalized = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0)


def _scan_dts_text(text: str) -> Tuple[str, str, List[str]]:
    """Single-pass lexical scanner for DTS comments and double-quoted strings.

    Returns ``(stripped, masked, lex_errors)`` where:
    - ``stripped`` has ``//`` and ``/* ... */`` comments removed (preserving
      newlines and replacing block comments with a space so adjacent tokens
      cannot merge) while keeping string literals intact for include and
      binding checks.
    - ``masked`` is identical to ``stripped`` except characters inside
      double-quoted strings are replaced with spaces (preserving newlines) so
      structural checks ignore braces and delimiters inside string literals.
    - ``lex_errors`` lists unclosed ``/*``, stray ``*/``, or unterminated
      string literal errors.
    """
    stripped_chars: List[str] = []
    masked_chars: List[str] = []
    lex_errors: List[str] = []

    state = "NORMAL"
    line = 1
    block_start_line = 0
    string_start_line = 0
    i = 0
    n = len(text)

    while i < n:
        ch = text[i]
        if state == "NORMAL":
            if ch == "/" and i + 1 < n and text[i + 1] == "/":
                state = "LINE_COMMENT"
                i += 2
            elif ch == "/" and i + 1 < n and text[i + 1] == "*":
                state = "BLOCK_COMMENT"
                block_start_line = line
                stripped_chars.append(" ")
                masked_chars.append(" ")
                i += 2
            elif ch == "*" and i + 1 < n and text[i + 1] == "/":
                lex_errors.append(f"Stray closing block comment '*/' at line {line}")
                stripped_chars.append(" ")
                masked_chars.append(" ")
                i += 2
            elif ch == '"':
                state = "STRING"
                string_start_line = line
                stripped_chars.append(ch)
                masked_chars.append(ch)
                i += 1
            else:
                stripped_chars.append(ch)
                masked_chars.append(ch)
                if ch == "\n":
                    line += 1
                i += 1
        elif state == "LINE_COMMENT":
            if ch == "\n":
                stripped_chars.append(ch)
                masked_chars.append(ch)
                line += 1
                state = "NORMAL"
            i += 1
        elif state == "BLOCK_COMMENT":
            if ch == "*" and i + 1 < n and text[i + 1] == "/":
                state = "NORMAL"
                i += 2
            else:
                if ch == "\n":
                    stripped_chars.append(ch)
                    masked_chars.append(ch)
                    line += 1
                i += 1
        else:  # STRING
            if ch == "\\":
                stripped_chars.append(ch)
                masked_chars.append(" ")
                if i + 1 < n:
                    nxt = text[i + 1]
                    stripped_chars.append(nxt)
                    masked_chars.append("\n" if nxt == "\n" else " ")
                    if nxt == "\n":
                        line += 1
                    i += 2
                else:
                    i += 1
            elif ch == '"':
                stripped_chars.append(ch)
                masked_chars.append(ch)
                state = "NORMAL"
                i += 1
            else:
                stripped_chars.append(ch)
                masked_chars.append("\n" if ch == "\n" else " ")
                if ch == "\n":
                    line += 1
                i += 1

    if state == "BLOCK_COMMENT":
        lex_errors.append(
            f"Unclosed block comment '/*' starting at line {block_start_line}"
        )
    elif state == "STRING":
        lex_errors.append(
            f"Unterminated string literal starting at line {string_start_line}"
        )

    return "".join(stripped_chars), "".join(masked_chars), lex_errors


def validate_dts_draft(
    dts_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Perform offline syntax and structural validation of the TB-X704V DTS draft."""
    path = Path(dts_path) if dts_path is not None else DTS_DRAFT_PATH
    errors: List[str] = []
    warnings: List[str] = []

    read_res = read_regular_file_text_with_status(path)
    if read_res.status == FILE_READ_MISSING:
        return {
            "valid": False,
            "path": str(path),
            "errors": [f"DTS draft file missing: {path}"],
            "warnings": [],
        }
    if read_res.status == FILE_READ_UNSAFE_PATH:
        return {
            "valid": False,
            "path": str(path),
            "errors": [f"Unsafe DTS path: {read_res.reason}"],
            "warnings": [],
        }
    if read_res.status != FILE_READ_OK or read_res.text is None:
        return {
            "valid": False,
            "path": str(path),
            "errors": [f"Unable to read DTS draft: {read_res.reason}"],
            "warnings": [],
        }
    raw_text = read_res.text
    stripped, masked, lex_errors = _scan_dts_text(raw_text)
    errors.extend(lex_errors)

    if "/dts-v1/;" not in masked:
        errors.append("Missing required '/dts-v1/;' header")

    # Brace balance, node block presence, and top-level root '/ {' node check
    depth = 0
    node_blocks = 0
    has_root_node = False
    for idx, ch in enumerate(masked):
        if ch == "{":
            if depth == 0:
                prefix = masked[:idx].rstrip()
                if prefix.endswith("/") and (
                    len(prefix) == 1 or prefix[-2].isspace() or prefix[-2] == ";"
                ):
                    has_root_node = True
            depth += 1
            node_blocks += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                errors.append(f"Unmatched closing brace '}}' at offset {idx}")
                break
    if depth > 0:
        errors.append(f"Unclosed '{{' brace(s) remaining: depth={depth}")
    if node_blocks == 0:
        errors.append("DTS draft contains no node blocks")
    if not has_root_node:
        errors.append("Missing required root '/ {' node at top level")

    # Closing node braces in DTS must terminate with '};' (including at EOF)
    for match in re.finditer(r"\}(?!\s*;)", masked):
        snippet = masked[match.start() : match.start() + 16].strip()
        errors.append(
            f"Node closing brace not followed by ';' at offset {match.start()} near '{snippet}'"
        )

    # Required includes
    for inc in REQUIRED_DTS_INCLUDES:
        if f'#include "{inc}"' not in stripped:
            errors.append(f"Missing required DTS include: {inc}")

    # Required verified and tracked bindings
    lowered = stripped.lower()
    for binding in REQUIRED_DTS_BINDINGS:
        if binding.lower() not in lowered:
            errors.append(f"Missing required DTS binding/token: {binding}")

    # Track explicit UNVERIFIED and VERIFIED hardware markers in comments
    unverified_count = len(re.findall(r"\bUNVERIFIED\b", raw_text))
    if unverified_count > 0:
        warnings.append(
            f"DTS still contains {unverified_count} UNVERIFIED hardware marker(s)"
        )

    verified_count = len(re.findall(r"\bVERIFIED\b", raw_text))
    if verified_count < 2:
        errors.append(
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

    read_res = read_regular_file_text_with_status(path)
    if read_res.status == FILE_READ_MISSING:
        return {
            "valid": False,
            "path": str(path),
            "errors": [f"Panel manifest file missing: {path}"],
            "warnings": [],
        }
    if read_res.status == FILE_READ_UNSAFE_PATH:
        return {
            "valid": False,
            "path": str(path),
            "errors": [f"Unsafe panel manifest path: {read_res.reason}"],
            "warnings": [],
        }
    if read_res.status != FILE_READ_OK or read_res.text is None:
        return {
            "valid": False,
            "path": str(path),
            "errors": [f"Unable to read panel manifest: {read_res.reason}"],
            "warnings": [],
        }

    try:
        data = json.loads(read_res.text)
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

    physical = data.get("physical")
    physical_verified = False
    if isinstance(physical, dict):
        raw_physical_verified = physical.get("verified")
        if not isinstance(raw_physical_verified, bool):
            errors.append("physical.verified must be a boolean")
        else:
            physical_verified = raw_physical_verified
    elif "physical" in data:
        errors.append("physical section must be a JSON object")

    dsi = data.get("dsi")
    dsi_verified = False
    if isinstance(dsi, dict):
        raw_dsi_verified = dsi.get("verified")
        if not isinstance(raw_dsi_verified, bool):
            errors.append("dsi.verified must be a boolean")
        else:
            dsi_verified = raw_dsi_verified
    elif "dsi" in data:
        errors.append("dsi section must be a JSON object")

    timings = data.get("timings")
    timings_verified = False
    timing_keys = (
        "hfront_porch",
        "hsync_len",
        "hback_porch",
        "vfront_porch",
        "vsync_len",
        "vback_porch",
        "clock_khz",
    )
    if isinstance(timings, dict):
        if timings.get("hactive") != 1920 or timings.get("vactive") != 1200:
            errors.append("timings must specify 1920x1200 active resolution")
        raw_timings_verified = timings.get("verified")
        if not isinstance(raw_timings_verified, bool):
            errors.append("timings.verified must be a boolean")
        else:
            timings_verified = raw_timings_verified
        for timing_key in timing_keys:
            if timing_key not in timings:
                errors.append(f"timings missing required placeholder key '{timing_key}'")
            elif timings_verified:
                val = timings[timing_key]
                if not isinstance(val, int) or isinstance(val, bool) or val <= 0:
                    errors.append(
                        f"Verified timings.{timing_key} must be a positive integer"
                    )
            else:
                if timings[timing_key] is not None:
                    errors.append(
                        f"ZERO-MOCK violation: unverified timings.{timing_key} must remain null"
                    )
    elif "timings" in data:
        errors.append("timings section must be a JSON object")

    regulators = data.get("regulators")
    regulators_flags: List[bool] = []
    if isinstance(regulators, list):
        if len(regulators) == 0:
            errors.append("regulators must be a non-empty list")
        else:
            for idx, entry in enumerate(regulators):
                if not isinstance(entry, dict):
                    errors.append(f"regulators[{idx}] must be a JSON object")
                    regulators_flags.append(False)
                    continue
                raw_reg_verified = entry.get("verified")
                if not isinstance(raw_reg_verified, bool):
                    errors.append(f"regulators[{idx}].verified must be a boolean")
                    regulators_flags.append(False)
                else:
                    regulators_flags.append(raw_reg_verified)
    elif "regulators" in data:
        errors.append("regulators section must be a non-empty list")

    gpios = data.get("gpios")
    gpios_flags: List[bool] = []
    if isinstance(gpios, dict):
        if len(gpios) == 0:
            errors.append("gpios must be a non-empty JSON object")
        else:
            for gpio_name, entry in gpios.items():
                if not isinstance(entry, dict):
                    errors.append(f"gpios.{gpio_name} must be a JSON object")
                    gpios_flags.append(False)
                    continue
                raw_gpio_verified = entry.get("verified")
                if not isinstance(raw_gpio_verified, bool):
                    errors.append(f"gpios.{gpio_name}.verified must be a boolean")
                    gpios_flags.append(False)
                else:
                    gpios_flags.append(raw_gpio_verified)
    elif "gpios" in data:
        errors.append("gpios section must be a non-empty JSON object")

    init_seq = data.get("init_sequence_placeholders")
    init_verified = False
    if isinstance(init_seq, dict):
        raw_init_verified = init_seq.get("verified")
        if not isinstance(raw_init_verified, bool):
            errors.append("init_sequence_placeholders.verified must be a boolean")
        else:
            init_verified = raw_init_verified

        if init_verified:
            on_cmds = init_seq.get("on_commands")
            off_cmds = init_seq.get("off_commands")
            reset_seq = init_seq.get("reset_sequence")
            if not isinstance(on_cmds, list) or len(on_cmds) == 0:
                errors.append(
                    "Verified init_sequence_placeholders.on_commands must be a non-empty list"
                )
            elif any(not isinstance(cmd, str) or not cmd.strip() for cmd in on_cmds):
                errors.append(
                    "Verified init_sequence_placeholders.on_commands entries must be non-empty strings"
                )
            if not isinstance(off_cmds, list) or len(off_cmds) == 0:
                errors.append(
                    "Verified init_sequence_placeholders.off_commands must be a non-empty list"
                )
            elif any(not isinstance(cmd, str) or not cmd.strip() for cmd in off_cmds):
                errors.append(
                    "Verified init_sequence_placeholders.off_commands entries must be non-empty strings"
                )
            if not isinstance(reset_seq, list) or len(reset_seq) == 0:
                errors.append(
                    "Verified init_sequence_placeholders.reset_sequence must be a non-empty list"
                )
            elif any(
                item is None or (isinstance(item, str) and not item.strip())
                for item in reset_seq
            ):
                errors.append(
                    "Verified init_sequence_placeholders.reset_sequence must not contain empty strings or null values"
                )
        else:
            if (
                init_seq.get("on_commands") != []
                or init_seq.get("off_commands") != []
                or init_seq.get("reset_sequence") != []
            ):
                errors.append(
                    "ZERO-MOCK violation: unverified init_sequence_placeholders commands "
                    "and reset_sequence must remain empty lists"
                )
    elif "init_sequence_placeholders" in data:
        errors.append("init_sequence_placeholders must be a JSON object")

    any_verified = (
        physical_verified
        or dsi_verified
        or timings_verified
        or init_verified
        or any(regulators_flags)
        or any(gpios_flags)
    )
    all_verified = (
        physical_verified
        and dsi_verified
        and timings_verified
        and init_verified
        and bool(regulators_flags)
        and all(regulators_flags)
        and bool(gpios_flags)
        and all(gpios_flags)
    )

    has_valid_provenance = False
    if any_verified:
        if "extraction_provenance" in data:
            provenance = data.get("extraction_provenance")
        elif isinstance(data.get("downstream_dtb_extraction"), dict):
            provenance = data["downstream_dtb_extraction"].get("extraction_provenance")
        else:
            provenance = None

        required_provenance_keys = (
            "source_dtb_sha256",
            "extracted_at_utc",
            "device_model",
        )
        if not isinstance(provenance, dict) or not provenance:
            errors.append(
                "Verified panel manifest requires a non-empty 'extraction_provenance' object "
                "(source_dtb_sha256, extracted_at_utc, device_model)"
            )
        else:
            prov_errors: List[str] = []
            missing_prov = [
                key
                for key in required_provenance_keys
                if not isinstance(provenance.get(key), str) or not provenance[key].strip()
            ]
            if missing_prov:
                prov_errors.append(
                    "extraction_provenance missing required non-empty string field(s): "
                    + ", ".join(missing_prov)
                )
            raw_sha = provenance.get("source_dtb_sha256")
            if isinstance(raw_sha, str) and raw_sha.strip():
                if not _SHA256_RE.fullmatch(raw_sha):
                    prov_errors.append(
                        "extraction_provenance.source_dtb_sha256 must be a 64-character hex SHA-256 digest"
                    )
            raw_ts = provenance.get("extracted_at_utc")
            if isinstance(raw_ts, str) and raw_ts.strip():
                if not _is_valid_utc_timestamp(raw_ts):
                    prov_errors.append(
                        "extraction_provenance.extracted_at_utc must be a valid ISO-8601 UTC timestamp"
                    )
            if prov_errors:
                errors.extend(prov_errors)
            else:
                has_valid_provenance = True

    panel = data.get("panel")
    if isinstance(panel, dict):
        if panel.get("controller") != "NT51021B":
            errors.append("panel.controller must be 'NT51021B'")
        verification_status = str(panel.get("verification_status", ""))
        if all_verified:
            if verification_status == "VERIFIED":
                if not has_valid_provenance:
                    errors.append(
                        "panel.verification_status 'VERIFIED' requires valid extraction_provenance"
                    )
            elif "UNVERIFIED" not in verification_status:
                errors.append(
                    "panel.verification_status must be 'VERIFIED' (with provenance) "
                    "or explicitly contain 'UNVERIFIED'"
                )
        else:
            if "UNVERIFIED" not in verification_status:
                errors.append(
                    "panel.verification_status must explicitly contain 'UNVERIFIED' "
                    "while any section is unverified"
                )
    elif "panel" in data:
        errors.append("panel section must be a JSON object")

    assumptions = data.get("unverified_hardware_assumptions")
    if all_verified:
        if not isinstance(assumptions, list):
            errors.append("unverified_hardware_assumptions must be a list")
    elif not isinstance(assumptions, list) or len(assumptions) < 2:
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
