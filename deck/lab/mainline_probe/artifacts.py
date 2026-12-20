"""Offline Python 3 stdlib validators for TB-X704V DTS draft and NT51021B manifest.

Validates DTS syntax, node structure, local/alias phandle resolution, required
MSM8953 subsystem bindings (reserved-memory, &mpss, panel backlight, &usb_hs_phy,
extcon, &sdhc_2, negative-rail VSN modeling, zap-shader firmware format), and
optional ``dtc`` diagnostics when installed. Also validates the NT51021B panel
manifest across both ``UNVERIFIED`` (strict ZERO-MOCK) and ``VERIFIED``
(extracted downstream DTB with SHA-256 provenance) lifecycle states.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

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
)

REQUIRED_RESERVED_MEM_LABELS = (
    "gpu_mem",
    "mpss_mem",
    "wcnss_mem",
)

REQUIRED_TIMING_KEYS = (
    "hfront_porch",
    "hsync_len",
    "hback_porch",
    "vfront_porch",
    "vsync_len",
    "vback_porch",
    "clock_khz",
)

# SoC-level controllers provided by included msm8953/pm8953/pmi8950 .dtsi files
# that may legitimately be referenced by phandle without a board-level override block.
EXTERNAL_SOC_PHANDLES: Set[str] = {
    "tlmm",
}

_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_PHANDLE_REF_RE = re.compile(r"&([A-Za-z_][A-Za-z0-9_]*)")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_ISO_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}")
_NODE_HEADER_RE = re.compile(
    r"^(?:(?P<label>[A-Za-z_][A-Za-z0-9_]*)\s*:\s*)?(?P<name>/|&[A-Za-z_][A-Za-z0-9_]*|[A-Za-z0-9_,.-]+(?:@[0-9a-fA-F,]+)?)$"
)


@dataclass
class DtsNode:
    """Lightweight AST node for a Device Tree block."""

    name: str
    label: Optional[str] = None
    is_override: bool = False
    properties: Dict[str, str] = field(default_factory=dict)
    children: List["DtsNode"] = field(default_factory=list)


def _strip_dts_comments(text: str) -> str:
    without_block = _BLOCK_COMMENT_RE.sub(
        lambda m: "\n" * m.group(0).count("\n"),
        text,
    )
    return _LINE_COMMENT_RE.sub("", without_block)


def _strip_preprocessor_lines(text: str) -> str:
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#include") or s.startswith("#define") or s == "/dts-v1/;":
            continue
        lines.append(line)
    return "\n".join(lines)


def _parse_dts_block(text: str, start: int = 0) -> Tuple[List[DtsNode], Dict[str, str], int]:
    """Parse child nodes and properties inside a DTS scope starting at ``start``."""
    nodes: List[DtsNode] = []
    props: Dict[str, str] = {}
    n = len(text)
    i = start
    token_start = start
    in_string = False

    while i < n:
        ch = text[i]
        if ch == '"' and (i == 0 or text[i - 1] != "\\"):
            in_string = not in_string
            i += 1
            continue
        if in_string:
            i += 1
            continue

        if ch == "{":
            header = text[token_start:i].strip()
            children, child_props, next_pos = _parse_dts_block(text, i + 1)
            m = _NODE_HEADER_RE.match(header)
            if m:
                label = m.group("label")
                name = m.group("name")
                is_override = name.startswith("&")
                if is_override:
                    label = name[1:]
                nodes.append(
                    DtsNode(
                        name=name,
                        label=label,
                        is_override=is_override,
                        properties=child_props,
                        children=children,
                    )
                )
            elif header:
                nodes.append(
                    DtsNode(
                        name=header,
                        label=header[1:] if header.startswith("&") else None,
                        is_override=header.startswith("&"),
                        properties=child_props,
                        children=children,
                    )
                )
            # Advance past trailing semicolon after '}'
            i = next_pos
            while i < n and text[i].isspace():
                i += 1
            if i < n and text[i] == ";":
                i += 1
            token_start = i
            continue

        if ch == "}":
            return nodes, props, i + 1

        if ch == ";":
            stmt = text[token_start:i].strip()
            if stmt:
                if "=" in stmt:
                    key, val = stmt.split("=", 1)
                    props[key.strip()] = val.strip()
                else:
                    props[stmt] = ""
            i += 1
            token_start = i
            continue

        i += 1

    return nodes, props, n


def parse_dts_tree(raw_text: str) -> List[DtsNode]:
    """Parse top-level DTS nodes (``/`` and ``&override`` blocks) using Python stdlib."""
    stripped = _strip_dts_comments(raw_text)
    cleaned = _strip_preprocessor_lines(stripped)
    nodes, _, _ = _parse_dts_block(cleaned, 0)
    return nodes


def _collect_dts_index(
    nodes: List[DtsNode],
) -> Tuple[
    Dict[str, DtsNode],
    Dict[str, DtsNode],
    Dict[str, List[DtsNode]],
    List[Tuple[str, str, str]],
]:
    """Walk parsed DTS tree and collect labels, overrides, nodes by name, and phandle refs."""
    defined_labels: Dict[str, DtsNode] = {}
    node_overrides: Dict[str, DtsNode] = {}
    nodes_by_name: Dict[str, List[DtsNode]] = {}
    phandle_refs: List[Tuple[str, str, str]] = []  # (owner_node, prop_name, target_label)

    def _walk(node: DtsNode, path_prefix: str) -> None:
        node_path = f"{path_prefix}/{node.name}" if path_prefix else node.name
        nodes_by_name.setdefault(node.name, []).append(node)
        if node.is_override and node.label:
            node_overrides[node.label] = node
        elif node.label:
            defined_labels[node.label] = node

        for prop_name, prop_val in node.properties.items():
            # Strip quoted strings so "&" inside string literals isn't treated as a phandle
            val_no_strings = re.sub(r'"[^"]*"', "", prop_val)
            for ref in _PHANDLE_REF_RE.findall(val_no_strings):
                phandle_refs.append((node_path, prop_name, ref))

        for child in node.children:
            _walk(child, node_path)

    for top in nodes:
        _walk(top, "")

    return defined_labels, node_overrides, nodes_by_name, phandle_refs


def _extract_quoted_strings(prop_value: str) -> List[str]:
    return re.findall(r'"([^"]*)"', prop_value)


def _extract_first_phandle(prop_value: str) -> Optional[str]:
    m = _PHANDLE_REF_RE.search(re.sub(r'"[^"]*"', "", prop_value))
    return m.group(1) if m else None


def _run_optional_dtc_check(
    dts_path: Path,
    *,
    dtc_bin: str = "dtc",
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Optionally invoke ``dtc`` if available in PATH; never fail when absent."""
    dtc_path = shutil.which(dtc_bin)
    if not dtc_path:
        return {"checked": False, "warnings": [], "returncode": None}

    exec_fn = runner if runner is not None else subprocess.run
    try:
        proc = exec_fn(
            [dtc_path, "-I", "dts", "-O", "dtb", "-o", "/dev/null", str(dts_path)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "checked": True,
            "warnings": [f"dtc invocation failed: {exc}"],
            "returncode": -1,
        }

    dtc_warnings: List[str] = []
    stderr = (proc.stderr or "").strip()
    if stderr:
        for line in stderr.splitlines():
            clean = line.strip()
            if clean:
                dtc_warnings.append(f"dtc: {clean}")
    return {
        "checked": True,
        "warnings": dtc_warnings,
        "returncode": proc.returncode,
    }


def validate_dts_draft(
    dts_path: Optional[Union[str, Path]] = None,
    *,
    run_dtc: bool = True,
    dtc_bin: str = "dtc",
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Perform offline syntax and semantic validation of the TB-X704V DTS draft."""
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

    verified_count = len(re.findall(r"\bVERIFIED\b", raw_text))
    if verified_count < 2:
        warnings.append(
            f"Expected explicit VERIFIED evidence markers (>=2), found {verified_count}"
        )

    # Semantic AST analysis
    tree = parse_dts_tree(raw_text)
    defined_labels, node_overrides, nodes_by_name, phandle_refs = _collect_dts_index(tree)
    resolvable = set(defined_labels.keys()) | set(node_overrides.keys()) | EXTERNAL_SOC_PHANDLES

    unresolved_phandles: List[str] = []
    seen_unresolved: Set[Tuple[str, str]] = set()
    for owner_path, prop_name, ref in phandle_refs:
        if ref not in resolvable:
            key = (owner_path, ref)
            if key not in seen_unresolved:
                seen_unresolved.add(key)
                unresolved_phandles.append(ref)
                errors.append(
                    f"Unresolved phandle reference '&{ref}' in {owner_path}.{prop_name}"
                )

    # 1. reserved-memory regions: gpu_mem, mpss_mem, wcnss_mem
    res_mem_nodes = nodes_by_name.get("reserved-memory", [])
    if not res_mem_nodes:
        errors.append("Missing required 'reserved-memory' node")
    else:
        res_mem_labels: Dict[str, DtsNode] = {}
        for rm in res_mem_nodes:
            for child in rm.children:
                if child.label:
                    res_mem_labels[child.label] = child
        for req_label in REQUIRED_RESERVED_MEM_LABELS:
            if req_label not in res_mem_labels:
                errors.append(
                    f"Missing required reserved-memory region '{req_label}'"
                )
            elif "reg" not in res_mem_labels[req_label].properties:
                errors.append(
                    f"reserved-memory region '{req_label}' is missing 'reg' property"
                )

    # 2. &gpu zap-shader memory-region and firmware-name format
    gpu_node = node_overrides.get("gpu")
    zap_node = None
    if gpu_node is not None:
        for child in gpu_node.children:
            if child.name == "zap-shader":
                zap_node = child
                break
    if zap_node is None:
        errors.append("Missing required '&gpu { zap-shader { ... }; }' binding")
    else:
        mem_ref = _extract_first_phandle(zap_node.properties.get("memory-region", ""))
        if mem_ref != "gpu_mem":
            errors.append(
                f"zap-shader must reference memory-region = <&gpu_mem>, found '{mem_ref}'"
            )
        fw_names = _extract_quoted_strings(zap_node.properties.get("firmware-name", ""))
        if not fw_names:
            errors.append("zap-shader is missing 'firmware-name' property")
        else:
            fw_path = fw_names[0]
            if "a506_zap" not in fw_path or not fw_path.endswith((".mbn", ".mdt")):
                errors.append(
                    f"Invalid zap-shader firmware-name '{fw_path}': expected a506_zap .mbn or .mdt path"
                )

    # 3. &mpss modem remoteproc binding
    mpss_node = node_overrides.get("mpss")
    if mpss_node is None:
        errors.append(
            "Missing required '&mpss' modem remoteproc node (required for LTE QMI parity gate)"
        )
    else:
        mpss_mem_ref = _extract_first_phandle(mpss_node.properties.get("memory-region", ""))
        if mpss_mem_ref != "mpss_mem":
            errors.append(
                f"&mpss must reference memory-region = <&mpss_mem>, found '{mpss_mem_ref}'"
            )
        if not _extract_quoted_strings(mpss_node.properties.get("firmware-name", "")):
            errors.append("&mpss is missing 'firmware-name' property")

    # 4. panel@0 backlight and negative-rail VSN checks
    panel_nodes = nodes_by_name.get("panel@0", [])
    if not panel_nodes:
        errors.append("Missing required 'panel@0' display node under &mdss_dsi0")
    else:
        panel_node = panel_nodes[0]
        if "backlight" not in panel_node.properties or not _extract_first_phandle(
            panel_node.properties.get("backlight", "")
        ):
            errors.append("panel@0 is missing required 'backlight' phandle reference")

        vsn_ref = _extract_first_phandle(panel_node.properties.get("vsn-supply", ""))
        if not vsn_ref:
            errors.append("panel@0 is missing required 'vsn-supply' negative-rail reference")
        elif vsn_ref in defined_labels:
            vsn_node = defined_labels[vsn_ref]
            vsn_compats = _extract_quoted_strings(vsn_node.properties.get("compatible", ""))
            if "regulator-fixed" in vsn_compats:
                errors.append(
                    f"Invalid negative-rail binding: '{vsn_ref}' models -5.5V VSN as a positive "
                    "'regulator-fixed'; use PMI8950 IBB (&pmi8950_ibb) or an inverting regulator"
                )

    # Also catch any standalone reg_lcd_vsn / regulator-lcd-vsn modeled as positive regulator-fixed
    vsn_candidates: List[DtsNode] = []
    if "reg_lcd_vsn" in defined_labels:
        vsn_candidates.append(defined_labels["reg_lcd_vsn"])
    vsn_candidates.extend(nodes_by_name.get("regulator-lcd-vsn", []))
    reported_vsn_fixed = any("regulator-fixed" in e for e in errors)
    for vsn_node in vsn_candidates:
        compats = _extract_quoted_strings(vsn_node.properties.get("compatible", ""))
        if "regulator-fixed" in compats and not reported_vsn_fixed:
            errors.append(
                "Invalid negative-rail binding: reg_lcd_vsn models -5.5V VSN as a positive "
                "'regulator-fixed'; use PMI8950 IBB (&pmi8950_ibb) or an inverting regulator"
            )
            reported_vsn_fixed = True

    # 5. &usb3 extcon and &usb_hs_phy supplies
    usb3_node = node_overrides.get("usb3")
    if usb3_node is None:
        errors.append("Missing required '&usb3' node")
    elif "extcon" not in usb3_node.properties or not _extract_first_phandle(
        usb3_node.properties.get("extcon", "")
    ):
        errors.append("&usb3 is missing required 'extcon' phandle reference")

    usb_phy_node = node_overrides.get("usb_hs_phy")
    if usb_phy_node is None:
        errors.append("Missing required '&usb_hs_phy' node with PHY power supplies")
    else:
        for supply_prop in ("vdd-supply", "vdda-pll-supply", "vdda-phy-dpdm-supply"):
            if supply_prop not in usb_phy_node.properties:
                errors.append(f"&usb_hs_phy is missing required '{supply_prop}' property")

    # Optional dtc syntax check when installed in PATH
    dtc_res = (
        _run_optional_dtc_check(path, dtc_bin=dtc_bin, runner=runner)
        if run_dtc
        else {"checked": False, "warnings": [], "returncode": None}
    )
    if dtc_res["warnings"]:
        warnings.extend(dtc_res["warnings"])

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
            "defined_labels": sorted(defined_labels.keys()),
            "node_overrides": sorted(node_overrides.keys()),
            "phandle_reference_count": len(phandle_refs),
            "unresolved_phandles": sorted(set(unresolved_phandles)),
            "dtc_checked": dtc_res["checked"],
            "dtc_returncode": dtc_res["returncode"],
        },
    }


def _is_positive_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0


def validate_panel_manifest(
    manifest_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Perform offline schema and lifecycle validation of the NT51021B panel manifest.

    Supports two lifecycle states based on ``panel.verification_status``:
    - ``UNVERIFIED``: enforces strict ZERO-MOCK rules (``verified: false``,
      ``null`` porch/clock timings, empty ``on_commands`` / ``off_commands``).
    - ``VERIFIED``: requires populated positive timing porches/clock, non-empty
      DCS ``on_commands`` / ``off_commands``, and a ``provenance`` object with
      ``source_dtb_sha256`` (64-hex) and ``extracted_at`` (ISO-8601).
    """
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

    lifecycle_state = "UNKNOWN"
    panel = data.get("panel")
    if isinstance(panel, dict):
        if panel.get("controller") != "NT51021B":
            errors.append("panel.controller must be 'NT51021B'")
        status_str = str(panel.get("verification_status", "")).upper()
        if "UNVERIFIED" in status_str:
            lifecycle_state = "UNVERIFIED"
        elif "VERIFIED" in status_str:
            lifecycle_state = "VERIFIED"
        else:
            errors.append(
                "panel.verification_status must explicitly indicate 'UNVERIFIED' or 'VERIFIED'"
            )
    elif "panel" in data:
        errors.append("panel section must be a JSON object")

    timings = data.get("timings")
    if isinstance(timings, dict):
        if timings.get("hactive") != 1920 or timings.get("vactive") != 1200:
            errors.append("timings must specify 1920x1200 active resolution")
        for timing_key in REQUIRED_TIMING_KEYS:
            if timing_key not in timings:
                errors.append(f"timings missing required key '{timing_key}'")

        if lifecycle_state == "UNVERIFIED":
            if timings.get("verified") is not False:
                errors.append(
                    "timings.verified must be false until downstream DTB extraction"
                )
            for timing_key in REQUIRED_TIMING_KEYS:
                if timing_key in timings and timings[timing_key] is not None:
                    errors.append(
                        f"ZERO-MOCK violation: unverified timings.{timing_key} must remain null"
                    )
        elif lifecycle_state == "VERIFIED":
            if timings.get("verified") is not True:
                errors.append("timings.verified must be true in VERIFIED manifest")
            for timing_key in REQUIRED_TIMING_KEYS:
                if timing_key in timings and not _is_positive_number(timings[timing_key]):
                    errors.append(
                        f"VERIFIED manifest requires positive numeric timings.{timing_key}"
                    )
    elif "timings" in data:
        errors.append("timings section must be a JSON object")

    init_seq = data.get("init_sequence_placeholders")
    if isinstance(init_seq, dict):
        if lifecycle_state == "UNVERIFIED":
            if init_seq.get("verified") is not False:
                errors.append(
                    "init_sequence_placeholders.verified must be false until downstream DTB extraction"
                )
            if init_seq.get("on_commands") != [] or init_seq.get("off_commands") != []:
                errors.append(
                    "ZERO-MOCK violation: unverified init_sequence_placeholders commands must remain empty lists"
                )
        elif lifecycle_state == "VERIFIED":
            if init_seq.get("verified") is not True:
                errors.append(
                    "init_sequence_placeholders.verified must be true in VERIFIED manifest"
                )
            on_cmds = init_seq.get("on_commands")
            off_cmds = init_seq.get("off_commands")
            if not isinstance(on_cmds, list) or len(on_cmds) == 0:
                errors.append(
                    "VERIFIED manifest requires non-empty init_sequence_placeholders.on_commands"
                )
            if not isinstance(off_cmds, list) or len(off_cmds) == 0:
                errors.append(
                    "VERIFIED manifest requires non-empty init_sequence_placeholders.off_commands"
                )
    elif "init_sequence_placeholders" in data:
        errors.append("init_sequence_placeholders must be a JSON object")

    if lifecycle_state == "VERIFIED":
        provenance = data.get("provenance")
        if not isinstance(provenance, dict):
            errors.append(
                "VERIFIED manifest requires a 'provenance' object with source_dtb_sha256 and extracted_at"
            )
        else:
            sha = str(provenance.get("source_dtb_sha256", ""))
            if not _SHA256_HEX_RE.match(sha):
                errors.append(
                    "provenance.source_dtb_sha256 must be a valid 64-character hex SHA-256 digest"
                )
            extracted_at = str(provenance.get("extracted_at", ""))
            if not _ISO_TS_RE.match(extracted_at):
                errors.append(
                    "provenance.extracted_at must be a valid ISO-8601 timestamp"
                )

    assumptions = data.get("unverified_hardware_assumptions")
    if lifecycle_state == "UNVERIFIED":
        if not isinstance(assumptions, list) or len(assumptions) < 2:
            errors.append(
                "unverified_hardware_assumptions must list at least 2 explicit assumptions"
            )
    elif not isinstance(assumptions, list):
        errors.append("unverified_hardware_assumptions must be a list")

    return {
        "valid": len(errors) == 0,
        "path": str(path),
        "errors": errors,
        "warnings": warnings,
        "metrics": {
            "controller": panel.get("controller") if isinstance(panel, dict) else None,
            "lifecycle_state": lifecycle_state,
            "assumption_count": len(assumptions) if isinstance(assumptions, list) else 0,
        },
    }


def validate_all_offline_artifacts(
    *,
    dts_path: Optional[Union[str, Path]] = None,
    manifest_path: Optional[Union[str, Path]] = None,
    run_dtc: bool = True,
    dtc_bin: str = "dtc",
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Run both offline DTS and NT51021B panel manifest validators."""
    dts_result = validate_dts_draft(
        dts_path=dts_path,
        run_dtc=run_dtc,
        dtc_bin=dtc_bin,
        runner=runner,
    )
    manifest_result = validate_panel_manifest(manifest_path=manifest_path)
    return {
        "valid": bool(dts_result["valid"] and manifest_result["valid"]),
        "dts": dts_result,
        "panel_manifest": manifest_result,
    }
