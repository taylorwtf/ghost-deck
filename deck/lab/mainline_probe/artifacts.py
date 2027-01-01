"""Offline Python 3 stdlib validators for TB-X704V DTS draft and NT51021B manifest.

Validates syntax, node/label structure, phandle and alias resolution, required
MSM8953 subsystem bindings (GPU, MPSS, panel backlight, USB HS PHY, reserved
memory, negative AVEE regulator polarity), optional ``cpp`` + ``dtc``
compilation against a local kernel DTS include tree, explicit UNVERIFIED
hardware markers, and ZERO-MOCK compliance completely offline without requiring
``dtc`` or network access by default.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple, Union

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

# Explicit allowlist of upstream labels defined in msm8953.dtsi, pm8953.dtsi,
# and pmi8950.dtsi. Board-specific reserved-memory labels (gpu_mem, mpss_mem,
# wcnss_mem) and board RPM regulator labels (pm8953_l*, pm8953_s*) are
# intentionally excluded so they must be declared locally in the board DTS.
UPSTREAM_MSM8953_LABELS: FrozenSet[str] = frozenset(
    {
        # msm8953.dtsi SoC nodes
        "adreno_smmu",
        "adsp",
        "apcs",
        "bam_dmux",
        "blsp1_uart0",
        "blsp1_uart1",
        "blsp2_uart0",
        "blsp2_uart1",
        "blsp_i2c1",
        "blsp_i2c2",
        "blsp_i2c3",
        "blsp_i2c4",
        "blsp_i2c5",
        "blsp_i2c6",
        "blsp_i2c7",
        "blsp_i2c8",
        "blsp_spi1",
        "blsp_spi2",
        "blsp_spi3",
        "blsp_spi4",
        "blsp_spi5",
        "blsp_spi6",
        "blsp_spi7",
        "blsp_spi8",
        "camss",
        "gcc",
        "gpu",
        "intc",
        "ipa",
        "mdss",
        "mdss_dsi0",
        "mdss_dsi0_out",
        "mdss_dsi0_phy",
        "mdss_dsi1",
        "mdss_dsi1_out",
        "mdss_dsi1_phy",
        "mmcc",
        "modem",
        "mpss",
        "prng",
        "q6afedai",
        "q6asmdai",
        "q6routing",
        "qfprom",
        "rpm_requests",
        "rpmcc",
        "sdhc_1",
        "sdhc_2",
        "smd_rpm",
        "smem",
        "smsm",
        "soc",
        "sound",
        "spmi_bus",
        "timer",
        "tlmm",
        "tsens",
        "usb3",
        "usb3_dwc3",
        "usb_hs_phy",
        "venus",
        "wcnss",
        "wcnss_ctrl",
        "wcnss_iris",
        # pm8953.dtsi PMIC nodes
        "pm8953_adc_tm",
        "pm8953_gpios",
        "pm8953_mpps",
        "pm8953_pon",
        "pm8953_resin",
        "pm8953_rtc",
        "pm8953_spmi_regulators",
        "pm8953_temp_alarm",
        "pm8953_vadc",
        # pmi8950.dtsi PMIC nodes
        "pmi8950_fg",
        "pmi8950_flash",
        "pmi8950_gpios",
        "pmi8950_haptics",
        "pmi8950_ibb",
        "pmi8950_lab",
        "pmi8950_labibb",
        "pmi8950_mpps",
        "pmi8950_pwm",
        "pmi8950_rradc",
        "pmi8950_smbcharger",
        "pmi8950_usbin",
        "pmi8950_wled",
    }
)

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_LABEL_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PHANDLE_REF_RE = re.compile(r"&([A-Za-z_][A-Za-z0-9_]*)")
_CELL_GROUP_RE = re.compile(r"<([^>]*)>")
_INT_LITERAL_RE = re.compile(r"0[xX][0-9a-fA-F]+|-?\d+")


@dataclass
class DtsNode:
    """Parsed Device Tree node (root, child, or top-level &overlay)."""

    name: str
    path: str
    labels: List[str] = field(default_factory=list)
    properties: Dict[str, str] = field(default_factory=dict)
    children: List["DtsNode"] = field(default_factory=list)


@dataclass
class ParsedDts:
    """Structured result of offline Python stdlib DTS parsing."""

    root: Optional[DtsNode] = None
    overlays: Dict[str, DtsNode] = field(default_factory=dict)
    local_labels: Dict[str, DtsNode] = field(default_factory=dict)
    nodes_by_path: Dict[str, DtsNode] = field(default_factory=dict)
    all_nodes: List[DtsNode] = field(default_factory=list)
    phandle_refs: List[Tuple[str, str, str]] = field(default_factory=list)
    aliases: Dict[str, str] = field(default_factory=dict)
    parse_errors: List[str] = field(default_factory=list)


def _is_valid_utc_timestamp(value: str) -> bool:
    normalized = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0)


def _strip_dts_comments(text: str) -> str:
    """Strip /* ... */ and // ... comments while preserving string literals."""
    out: List[str] = []
    i = 0
    n = len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                if text[i] == "\n":
                    out.append("\n")
                i += 1
            i = min(i + 2, n)
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _mask_string_literals(text: str) -> str:
    """Replace contents of double-quoted string literals with spaces for structural scans."""
    out: List[str] = []
    i = 0
    n = len(text)
    in_string = False
    while i < n:
        ch = text[i]
        if in_string:
            if ch == "\\" and i + 1 < n:
                out.append("  ")
                i += 2
                continue
            if ch == '"':
                in_string = False
                out.append('"')
            else:
                out.append("\n" if ch == "\n" else " ")
            i += 1
            continue
        if ch == '"':
            in_string = True
            out.append('"')
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_preprocessor_lines(text: str) -> str:
    """Remove C preprocessor lines (#include, #define, etc.) preserving newlines."""
    lines = text.splitlines(keepends=True)
    cleaned: List[str] = []
    for line in lines:
        if line.lstrip().startswith("#"):
            cleaned.append("\n" if line.endswith("\n") else "")
        else:
            cleaned.append(line)
    return "".join(cleaned)


def parse_dts_document(text: str) -> ParsedDts:
    """Parse a Device Tree Source string using pure Python stdlib."""
    stripped = _strip_preprocessor_lines(_strip_dts_comments(text))
    result = ParsedDts()
    n = len(stripped)
    pos = 0

    def skip_ws() -> None:
        nonlocal pos
        while pos < n and stripped[pos].isspace():
            pos += 1

    def read_until_semicolon() -> str:
        nonlocal pos
        start = pos
        in_str = False
        while pos < n:
            ch = stripped[pos]
            if in_str:
                if ch == "\\" and pos + 1 < n:
                    pos += 2
                    continue
                if ch == '"':
                    in_str = False
                pos += 1
                continue
            if ch == '"':
                in_str = True
                pos += 1
                continue
            if ch == ";":
                val = stripped[start:pos].strip()
                pos += 1
                return val
            pos += 1
        return stripped[start:pos].strip()

    def read_ident(extra_chars: str) -> str:
        nonlocal pos
        start = pos
        while pos < n and (stripped[pos].isalnum() or stripped[pos] in extra_chars):
            pos += 1
        return stripped[start:pos]

    def register_node(node: DtsNode) -> None:
        result.all_nodes.append(node)
        result.nodes_by_path[node.path] = node
        for lbl in node.labels:
            result.local_labels[lbl] = node

    def parse_node_body(node: DtsNode) -> None:
        nonlocal pos
        while pos < n:
            skip_ws()
            if pos >= n:
                return
            if stripped[pos] == "}":
                pos += 1
                skip_ws()
                if pos < n and stripped[pos] == ";":
                    pos += 1
                return
            if stripped[pos] == ";":
                pos += 1
                continue

            # Directives like /delete-node/ or /delete-property/
            if stripped[pos] == "/":
                read_until_semicolon()
                continue

            labels: List[str] = []
            while True:
                skip_ws()
                saved = pos
                cand = read_ident("_")
                skip_ws()
                if cand and _LABEL_RE.fullmatch(cand) and pos < n and stripped[pos] == ":":
                    labels.append(cand)
                    pos += 1
                    continue
                pos = saved
                break

            skip_ws()
            name = read_ident("_-,+@.#")
            if not name:
                # Avoid infinite loop on unexpected character
                pos += 1
                continue
            skip_ws()
            if pos >= n:
                return

            if stripped[pos] == "{":
                pos += 1
                child_path = f"/{name}" if node.path == "/" else f"{node.path}/{name}"
                child = DtsNode(name=name, path=child_path, labels=labels)
                node.children.append(child)
                register_node(child)
                parse_node_body(child)
            elif stripped[pos] == "=":
                pos += 1
                val = read_until_semicolon()
                node.properties[name] = val
            elif stripped[pos] == ";":
                pos += 1
                node.properties[name] = ""
            else:
                # Unexpected token in statement; advance past semicolon if possible
                read_until_semicolon()

    while pos < n:
        skip_ws()
        if pos >= n:
            break
        if stripped[pos] == ";":
            pos += 1
            continue
        if stripped[pos] == "/":
            # Could be /dts-v1/;, /memreserve/ ...;, /plugin/;, or root node / { ... };
            saved = pos
            pos += 1
            skip_ws()
            if pos < n and stripped[pos] == "{":
                pos += 1
                root_node = DtsNode(name="/", path="/")
                if result.root is None:
                    result.root = root_node
                register_node(root_node)
                parse_node_body(root_node)
            else:
                pos = saved
                read_until_semicolon()
            continue
        if stripped[pos] == "&":
            pos += 1
            target = read_ident("_")
            skip_ws()
            if target and pos < n and stripped[pos] == "{":
                pos += 1
                overlay_node = DtsNode(name=f"&{target}", path=f"&{target}")
                result.overlays[target] = overlay_node
                register_node(overlay_node)
                parse_node_body(overlay_node)
            else:
                read_until_semicolon()
            continue
        # Unexpected top-level token; skip to next semicolon or brace
        pos += 1

    # Extract phandle references and aliases from all parsed nodes
    for node in result.all_nodes:
        is_aliases = node.path == "/aliases" or node.name == "aliases"
        for prop_name, raw_val in node.properties.items():
            if not raw_val:
                continue
            masked = _mask_string_literals(raw_val)
            if is_aliases:
                alias_match = _PHANDLE_REF_RE.search(masked)
                if alias_match:
                    result.aliases[prop_name] = alias_match.group(1)
            for cell_match in _CELL_GROUP_RE.finditer(masked):
                cell_body = cell_match.group(1)
                for ref_match in _PHANDLE_REF_RE.finditer(cell_body):
                    result.phandle_refs.append((node.path, prop_name, ref_match.group(1)))

    return result


def _parse_first_int_in_prop(prop_val: str) -> Optional[int]:
    masked = _mask_string_literals(prop_val)
    cell_match = _CELL_GROUP_RE.search(masked)
    target = cell_match.group(1) if cell_match else masked
    num_match = _INT_LITERAL_RE.search(target)
    if not num_match:
        return None
    try:
        return int(num_match.group(0), 0)
    except ValueError:
        return None


def _run_optional_dtc_check(
    dts_path: Path,
    kernel_dts_dir: Union[str, Path],
    *,
    cpp_bin: str = "cpp",
    dtc_bin: str = "dtc",
    runner: Optional[Callable[..., Any]] = None,
) -> Tuple[bool, Dict[str, Any], List[str], List[str]]:
    """Run optional cpp + dtc compilation against a local kernel DTS include tree."""
    errors: List[str] = []
    warnings: List[str] = []
    kdir = Path(kernel_dts_dir)
    if not kdir.is_dir():
        err = f"Kernel DTS include directory does not exist: {kdir}"
        return (
            False,
            {"checked": False, "kernel_dts_dir": str(kdir), "reason": "missing_kernel_dts_dir"},
            [err],
            [],
        )

    include_dirs: List[Path] = [kdir, dts_path.parent]
    for candidate in (
        kdir / "include",
        kdir / "arch" / "arm64" / "boot" / "dts" / "qcom",
        kdir / "arch" / "arm64" / "boot" / "dts",
    ):
        if candidate.is_dir() and candidate not in include_dirs:
            include_dirs.append(candidate)

    cpp_cmd: List[str] = [
        cpp_bin,
        "-nostdinc",
        "-undef",
        "-D__DTS__",
        "-x",
        "assembler-with-cpp",
    ]
    for inc_dir in include_dirs:
        cpp_cmd.extend(["-I", str(inc_dir)])
    cpp_cmd.append(str(dts_path))

    exec_fn = runner if runner is not None else subprocess.run

    try:
        cpp_proc = exec_fn(
            cpp_cmd,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        err = f"cpp binary not found: {cpp_bin}"
        return (
            False,
            {"checked": False, "kernel_dts_dir": str(kdir), "reason": "cpp_not_found"},
            [err],
            [],
        )
    except OSError as exc:
        err = f"Failed to execute cpp ({cpp_bin}): {exc}"
        return (
            False,
            {"checked": False, "kernel_dts_dir": str(kdir), "reason": "cpp_os_error"},
            [err],
            [],
        )

    if cpp_proc.returncode != 0:
        detail = (cpp_proc.stderr or cpp_proc.stdout or "").strip()
        errors.append(f"cpp preprocessing failed (rc={cpp_proc.returncode}): {detail}")
        return (
            False,
            {
                "checked": False,
                "kernel_dts_dir": str(kdir),
                "cpp_returncode": cpp_proc.returncode,
                "reason": "cpp_failed",
            },
            errors,
            warnings,
        )

    dtc_cmd = [dtc_bin, "-I", "dts", "-O", "dtb", "-o", "/dev/null", "-"]
    try:
        dtc_proc = exec_fn(
            dtc_cmd,
            input=cpp_proc.stdout,
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        err = f"dtc binary not found: {dtc_bin}"
        return (
            False,
            {"checked": False, "kernel_dts_dir": str(kdir), "reason": "dtc_not_found"},
            [err],
            [],
        )
    except OSError as exc:
        err = f"Failed to execute dtc ({dtc_bin}): {exc}"
        return (
            False,
            {"checked": False, "kernel_dts_dir": str(kdir), "reason": "dtc_os_error"},
            [err],
            [],
        )

    dtc_stderr = (dtc_proc.stderr or "").strip()
    if dtc_proc.returncode != 0:
        errors.append(f"dtc compilation failed (rc={dtc_proc.returncode}): {dtc_stderr}")
    elif dtc_stderr:
        for line in dtc_stderr.splitlines():
            if line.strip():
                warnings.append(f"dtc warning: {line.strip()}")

    return (
        True,
        {
            "checked": True,
            "kernel_dts_dir": str(kdir),
            "cpp_returncode": cpp_proc.returncode,
            "dtc_returncode": dtc_proc.returncode,
        },
        errors,
        warnings,
    )


def validate_dts_draft(
    dts_path: Optional[Union[str, Path]] = None,
    *,
    kernel_dts_dir: Optional[Union[str, Path]] = None,
    cpp_bin: str = "cpp",
    dtc_bin: str = "dtc",
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Perform offline syntax, semantic, and optional dtc validation of the TB-X704V DTS draft."""
    path = Path(dts_path) if dts_path is not None else DTS_DRAFT_PATH
    errors: List[str] = []
    warnings: List[str] = []

    read_res = read_regular_file_text_with_status(path)
    if read_res.status == FILE_READ_MISSING:
        return {
            "valid": False,
            "path": str(path),
            "dtc_checked": False,
            "errors": [f"DTS draft file missing: {path}"],
            "warnings": [],
        }
    if read_res.status == FILE_READ_UNSAFE_PATH:
        return {
            "valid": False,
            "path": str(path),
            "dtc_checked": False,
            "errors": [f"Unsafe DTS path: {read_res.reason}"],
            "warnings": [],
        }
    if read_res.status != FILE_READ_OK or read_res.text is None:
        return {
            "valid": False,
            "path": str(path),
            "dtc_checked": False,
            "errors": [f"Unable to read DTS draft: {read_res.reason}"],
            "warnings": [],
        }
    raw_text = read_res.text
    stripped = _strip_dts_comments(raw_text)
    structural = _mask_string_literals(stripped)

    if "/dts-v1/;" not in structural:
        errors.append("Missing required '/dts-v1/;' header")

    # Brace balance check (ignoring comments and string literals)
    depth = 0
    for idx, ch in enumerate(structural):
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
    for match in re.finditer(r"\}\s*([^;\s])", structural):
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

    # Semantic AST parse: labels, phandles, aliases, subsystems, regulator polarity
    parsed = parse_dts_document(raw_text)
    errors.extend(parsed.parse_errors)

    known_labels = set(parsed.local_labels.keys()) | UPSTREAM_MSM8953_LABELS

    # Resolve top-level overlay targets (&label { ... };)
    for overlay_label in sorted(parsed.overlays.keys()):
        if overlay_label not in known_labels:
            errors.append(
                f"Unresolved overlay target '&{overlay_label}': not defined locally "
                "or in upstream MSM8953/PM8953/PMI8950 allowlist"
            )

    # Resolve every <&label> phandle reference
    for node_path, prop_name, target_label in parsed.phandle_refs:
        if target_label not in known_labels:
            errors.append(
                f"Unresolved phandle reference '<&{target_label}>' in "
                f"{node_path}.{prop_name}"
            )

    # Resolve every /aliases entry: target must be known AND configured in this DTS
    for alias_name, target_label in sorted(parsed.aliases.items()):
        if target_label not in known_labels:
            errors.append(
                f"Unresolved alias '{alias_name} = &{target_label}': target label "
                "is not defined locally or in upstream MSM8953 allowlist"
            )
        elif target_label not in parsed.local_labels and target_label not in parsed.overlays:
            errors.append(
                f"Dangling alias '{alias_name} = &{target_label}': no local node "
                f"or '&{target_label}' overlay block present in DTS"
            )

    # Subsystem check 1: reserved-memory must define gpu_mem, mpss_mem, wcnss_mem
    reserved_mem = parsed.nodes_by_path.get("/reserved-memory")
    if reserved_mem is None:
        errors.append("Missing required '/reserved-memory' node")
    else:
        for req_mem_label in ("gpu_mem", "mpss_mem", "wcnss_mem"):
            mem_node = parsed.local_labels.get(req_mem_label)
            if mem_node is None or not mem_node.path.startswith("/reserved-memory/"):
                errors.append(
                    f"Missing required reserved-memory region label '{req_mem_label}' "
                    "under /reserved-memory"
                )
            elif "reg" not in mem_node.properties:
                errors.append(
                    f"Reserved-memory node '{req_mem_label}' ({mem_node.path}) missing 'reg' property"
                )

    # Subsystem check 2: &gpu with zap-shader memory-region = <&gpu_mem>
    gpu_node = parsed.overlays.get("gpu")
    if gpu_node is None:
        errors.append("Missing required '&gpu' node")
    else:
        zap_node = next((c for c in gpu_node.children if c.name == "zap-shader"), None)
        if zap_node is None:
            errors.append("Missing required 'zap-shader' child node under '&gpu'")
        else:
            mem_reg = zap_node.properties.get("memory-region", "")
            if "&gpu_mem" not in _mask_string_literals(mem_reg):
                errors.append("&gpu/zap-shader must reference 'memory-region = <&gpu_mem>'")
            if "firmware-name" not in zap_node.properties:
                errors.append("&gpu/zap-shader missing 'firmware-name' property")

    # Subsystem check 3: &mpss remoteproc with memory-region = <&mpss_mem>
    mpss_node = parsed.overlays.get("mpss")
    if mpss_node is None:
        errors.append("Missing required '&mpss' modem remoteproc node (needed for LTE QMI parity)")
    else:
        mpss_mem_prop = mpss_node.properties.get("memory-region", "")
        if "&mpss_mem" not in _mask_string_literals(mpss_mem_prop):
            errors.append("&mpss must reference 'memory-region = <&mpss_mem>'")

    # Subsystem check 4: panel@0 with backlight phandle
    panel_node = next(
        (node for node in parsed.all_nodes if node.name == "panel@0"),
        None,
    )
    if panel_node is None:
        errors.append("Missing required 'panel@0' DSI panel node")
    else:
        backlight_prop = panel_node.properties.get("backlight", "")
        if not backlight_prop or not _PHANDLE_REF_RE.search(_mask_string_literals(backlight_prop)):
            errors.append("panel@0 missing required 'backlight' phandle reference")

    # Subsystem check 5: &usb_hs_phy supplies and extcon on &usb3 / &usb3_dwc3
    usb_phy_node = parsed.overlays.get("usb_hs_phy")
    if usb_phy_node is None:
        errors.append("Missing required '&usb_hs_phy' USB HS PHY node")
    else:
        for supply_prop in ("vdd-supply", "vdda-pll-supply", "vdda-phy-dpdm-supply"):
            if supply_prop not in usb_phy_node.properties:
                errors.append(f"&usb_hs_phy missing required supply property '{supply_prop}'")

    usb3_node = parsed.overlays.get("usb3")
    usb3_dwc3_node = parsed.overlays.get("usb3_dwc3")
    has_extcon = (
        (usb3_node is not None and "extcon" in usb3_node.properties)
        or (usb3_dwc3_node is not None and "extcon" in usb3_dwc3_node.properties)
    )
    if not has_extcon:
        errors.append("Missing required 'extcon' phandle on '&usb3' or '&usb3_dwc3'")

    # Regulator polarity check: VSN / AVEE is a negative rail (-5.5V) and must NOT
    # be modeled as a positive fixed regulator.
    for node in parsed.all_nodes:
        is_vsn_node = (
            "reg_lcd_vsn" in node.labels
            or "vsn" in node.name.lower()
            or "avee" in node.name.lower()
        )
        if not is_vsn_node:
            continue
        compat = node.properties.get("compatible", "").lower()
        if "regulator-fixed" in compat:
            min_uv = _parse_first_int_in_prop(node.properties.get("regulator-min-microvolt", ""))
            max_uv = _parse_first_int_in_prop(node.properties.get("regulator-max-microvolt", ""))
            if (min_uv is not None and min_uv > 0) or (max_uv is not None and max_uv > 0):
                errors.append(
                    f"Invalid regulator polarity on '{node.path}': negative AVEE/VSN rail "
                    "must not be modeled as a positive 'regulator-fixed' supply "
                    "(use PMI8950 LAB/IBB or inverting negative bias binding)"
                )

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

    # Optional cpp + dtc compilation check when kernel_dts_dir is supplied
    dtc_checked = False
    dtc_info: Dict[str, Any] = {
        "checked": False,
        "reason": "offline_no_kernel_dts_dir",
    }
    if kernel_dts_dir is not None:
        dtc_checked, dtc_info, dtc_errors, dtc_warnings = _run_optional_dtc_check(
            path,
            kernel_dts_dir,
            cpp_bin=cpp_bin,
            dtc_bin=dtc_bin,
            runner=runner,
        )
        errors.extend(dtc_errors)
        warnings.extend(dtc_warnings)

    return {
        "valid": len(errors) == 0,
        "path": str(path),
        "dtc_checked": dtc_checked,
        "dtc": dtc_info,
        "errors": errors,
        "warnings": warnings,
        "metrics": {
            "lines": len(raw_text.splitlines()),
            "bytes": len(raw_text.encode("utf-8")),
            "unverified_markers": unverified_count,
            "verified_markers": verified_count,
            "local_labels": len(parsed.local_labels),
            "overlays": len(parsed.overlays),
            "phandle_refs": len(parsed.phandle_refs),
            "aliases": len(parsed.aliases),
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
    kernel_dts_dir: Optional[Union[str, Path]] = None,
    cpp_bin: str = "cpp",
    dtc_bin: str = "dtc",
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Run both offline DTS (with optional dtc check) and NT51021B panel manifest validators."""
    dts_result = validate_dts_draft(
        dts_path=dts_path,
        kernel_dts_dir=kernel_dts_dir,
        cpp_bin=cpp_bin,
        dtc_bin=dtc_bin,
        runner=runner,
    )
    manifest_result = validate_panel_manifest(manifest_path=manifest_path)
    return {
        "valid": bool(dts_result["valid"] and manifest_result["valid"]),
        "dts": dts_result,
        "panel_manifest": manifest_result,
    }
