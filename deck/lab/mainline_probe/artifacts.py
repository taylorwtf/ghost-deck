"""Offline Python 3 stdlib validators for TB-X704V DTS draft and NT51021B manifest.

Validates the TB-X704V DTS draft via ``cpp`` preprocessing and ``dtc -I dts -O dtb``
compilation against vendored minimal MSM8953/PM8953/PMI8950 stubs (or an
operator-supplied ``kernel_dts_dir``), followed by deterministic post-compile
subsystem and regulator polarity checks on the compiled tree. Returns explicit
``STANDBY`` (never false-green ``valid: True``) when ``cpp`` or ``dtc`` is absent.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from . import (
    DTS_DRAFT_PATH,
    DTS_STUBS_DIR,
    FILE_READ_MISSING,
    FILE_READ_OK,
    FILE_READ_UNSAFE_PATH,
    PANEL_MANIFEST_PATH,
    STANDBY_CPP_MISSING,
    STANDBY_DTC_MISSING,
    STATUS_FAIL,
    STATUS_OK,
    STATUS_STANDBY,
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

_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CELL_GROUP_RE = re.compile(r"<([^>]*)>")
_STRING_LITERAL_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')


@dataclass
class DtsNode:
    """Minimal representation of a decompiled Device Tree node."""

    name: str
    path: str
    properties: Dict[str, str] = field(default_factory=dict)
    children: Dict[str, "DtsNode"] = field(default_factory=dict)


def _is_valid_utc_timestamp(value: str) -> bool:
    normalized = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() == timedelta(0)


def _strip_dts_comments(text: str) -> str:
    without_block = _BLOCK_COMMENT_RE.sub("", text)
    return _LINE_COMMENT_RE.sub("", without_block)


def parse_decompiled_dts(dts_text: str) -> DtsNode:
    """Parse canonical ``dtc -I dtb -O dts`` output into a tree of ``DtsNode``."""
    stripped = _strip_dts_comments(dts_text)
    root = DtsNode(name="/", path="/")
    stack: List[DtsNode] = []
    pos = 0
    length = len(stripped)

    while pos < length:
        # Skip whitespace
        while pos < length and stripped[pos].isspace():
            pos += 1
        if pos >= length:
            break

        # Skip header directives like /dts-v1/; or /memreserve/ ...;
        if stripped.startswith("/dts-v1/", pos) or stripped.startswith("/memreserve/", pos):
            semi = stripped.find(";", pos)
            if semi == -1:
                break
            pos = semi + 1
            continue

        ch = stripped[pos]
        if ch == "}":
            pos += 1
            while pos < length and stripped[pos].isspace():
                pos += 1
            if pos < length and stripped[pos] == ";":
                pos += 1
            if stack:
                stack.pop()
            continue

        # Scan next statement up to '{' or ';' respecting quoted strings
        start = pos
        in_str = False
        esc = False
        delim = ""
        while pos < length:
            c = stripped[pos]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
            else:
                if c == '"':
                    in_str = True
                elif c in ("{", ";"):
                    delim = c
                    break
            pos += 1

        token = stripped[start:pos].strip()
        if delim == "{":
            pos += 1
            if not stack and token == "/":
                stack.append(root)
            elif stack:
                node_name = token.split(":")[-1].strip() if ":" in token else token
                parent = stack[-1]
                node_path = (
                    f"/{node_name}"
                    if parent.path == "/"
                    else f"{parent.path}/{node_name}"
                )
                child = parent.children.get(node_name)
                if child is None:
                    child = DtsNode(name=node_name, path=node_path)
                    parent.children[node_name] = child
                stack.append(child)
        elif delim == ";":
            pos += 1
            if stack and token:
                current = stack[-1]
                if "=" in token:
                    prop_name, prop_val = token.split("=", 1)
                    current.properties[prop_name.strip()] = prop_val.strip()
                else:
                    current.properties[token] = ""
        else:
            break

    return root


def _iter_nodes(node: DtsNode) -> List[DtsNode]:
    out: List[DtsNode] = [node]
    for child in node.children.values():
        out.extend(_iter_nodes(child))
    return out


def _get_node_by_path(root: DtsNode, node_path: str) -> Optional[DtsNode]:
    cleaned = node_path.strip().strip("/")
    if not cleaned:
        return root
    cur = root
    for part in cleaned.split("/"):
        cur = cur.children.get(part)
        if cur is None:
            return None
    return cur


def _parse_u32_cells(raw_value: Optional[str]) -> List[int]:
    if not raw_value:
        return []
    values: List[int] = []
    for group in _CELL_GROUP_RE.findall(raw_value):
        for tok in group.split():
            try:
                values.append(int(tok, 0))
            except ValueError:
                continue
    return values


def _parse_string_list(raw_value: Optional[str]) -> List[str]:
    if not raw_value:
        return []
    out: List[str] = []
    for match in _STRING_LITERAL_RE.findall(raw_value):
        # dtc emits NUL-separated string lists as "a\0b" or "a", "b"
        parts = match.split("\\0")
        out.extend(parts)
    return out


def _is_node_enabled(node: DtsNode) -> bool:
    status_vals = _parse_string_list(node.properties.get("status"))
    if not status_vals:
        return True
    return status_vals[0] in ("okay", "ok")


def _build_phandle_map(root: DtsNode) -> Dict[int, DtsNode]:
    phandle_map: Dict[int, DtsNode] = {}
    for node in _iter_nodes(root):
        for key in ("phandle", "linux,phandle"):
            cells = _parse_u32_cells(node.properties.get(key))
            if cells:
                phandle_map[cells[0]] = node
                break
    return phandle_map


def _find_nodes_by_compatible(root: DtsNode, token: str) -> List[DtsNode]:
    low = token.lower()
    matches: List[DtsNode] = []
    for node in _iter_nodes(root):
        compats = _parse_string_list(node.properties.get("compatible"))
        if any(low in c.lower() for c in compats):
            matches.append(node)
    return matches


def _resolve_include_dirs(
    dts_path: Path,
    kernel_dts_dir: Optional[Union[str, Path]],
) -> Tuple[List[Path], Optional[str]]:
    if kernel_dts_dir is not None:
        base = Path(kernel_dts_dir)
        if not base.is_dir():
            return [], f"Kernel DTS directory does not exist or is not a directory: {base}"
        candidates = [
            base,
            base / "include",
            base / "arch" / "arm64" / "boot" / "dts" / "qcom",
            dts_path.parent,
        ]
        dirs: List[Path] = []
        for cand in candidates:
            if cand.is_dir() and cand not in dirs:
                dirs.append(cand)
        return dirs, None

    if not DTS_STUBS_DIR.is_dir():
        return [], f"Vendored DTS stubs directory missing: {DTS_STUBS_DIR}"
    dirs = [DTS_STUBS_DIR]
    if dts_path.parent.is_dir() and dts_path.parent not in dirs:
        dirs.append(dts_path.parent)
    return dirs, None


def _run_post_compile_checks(
    root: DtsNode,
    decompiled_text: str,
) -> List[str]:
    """Run deterministic subsystem, alias, and regulator polarity checks on compiled DTB tree."""
    errors: List[str] = []
    phandles = _build_phandle_map(root)

    # 1. Required root compatible / bindings in compiled tree
    root_compats = [c.lower() for c in _parse_string_list(root.properties.get("compatible"))]
    if "lenovo,tb-x704v" not in root_compats:
        errors.append("Compiled DTB missing required root compatible 'lenovo,tb-x704v'")

    decompiled_lower = decompiled_text.lower()
    for binding in REQUIRED_DTS_BINDINGS:
        if binding.lower() not in decompiled_lower:
            errors.append(f"Compiled DTB missing required binding/token: {binding}")

    # 2. reserved-memory checks
    res_mem = root.children.get("reserved-memory")
    if res_mem is None:
        errors.append("Compiled DTB missing required '/reserved-memory' node")
        res_mem_paths = set()
    else:
        res_mem_paths = {child.path for child in res_mem.children.values()}
        for prefix in ("gpu@", "mpss@", "wcnss@"):
            if not any(name.startswith(prefix) for name in res_mem.children):
                errors.append(
                    f"Compiled DTB '/reserved-memory' missing required '{prefix}*' region"
                )

    # 3. &gpu + zap-shader checks
    gpu_nodes = [
        n for n in _find_nodes_by_compatible(root, "adreno") if _is_node_enabled(n)
    ]
    if not gpu_nodes:
        errors.append("Compiled DTB missing enabled Adreno GPU node (&gpu)")
    else:
        gpu_node = gpu_nodes[0]
        zap = gpu_node.children.get("zap-shader")
        if zap is None:
            errors.append("Compiled DTB '&gpu' missing 'zap-shader' child node")
        else:
            mem_cells = _parse_u32_cells(zap.properties.get("memory-region"))
            if not mem_cells or mem_cells[0] not in phandles:
                errors.append("Compiled DTB '&gpu/zap-shader' missing valid 'memory-region' phandle")
            elif phandles[mem_cells[0]].path not in res_mem_paths:
                errors.append(
                    "Compiled DTB '&gpu/zap-shader' memory-region does not target '/reserved-memory'"
                )
            fw_names = _parse_string_list(zap.properties.get("firmware-name"))
            if not any("a506_zap" in fw for fw in fw_names):
                errors.append(
                    "Compiled DTB '&gpu/zap-shader' missing 'a506_zap' in firmware-name"
                )

    # 4. &mpss modem remoteproc check (required for LTE QMI parity gate)
    mpss_nodes = [
        n for n in _find_nodes_by_compatible(root, "mss-pil") if _is_node_enabled(n)
    ]
    if not mpss_nodes:
        errors.append("Compiled DTB missing enabled '&mpss' modem remoteproc node (required for LTE QMI parity)")
    else:
        mpss_node = mpss_nodes[0]
        mpss_mem_cells = _parse_u32_cells(mpss_node.properties.get("memory-region"))
        if not mpss_mem_cells or mpss_mem_cells[0] not in phandles:
            errors.append("Compiled DTB '&mpss' missing valid 'memory-region' phandle")
        elif phandles[mpss_mem_cells[0]].path not in res_mem_paths:
            errors.append(
                "Compiled DTB '&mpss' memory-region does not target '/reserved-memory'"
            )

    # 5. panel@0 + backlight + negative LCD VSN regulator polarity check
    panel_nodes = [
        n for n in _iter_nodes(root) if n.name == "panel@0"
    ]
    if not panel_nodes:
        errors.append("Compiled DTB missing 'panel@0' DSI panel node")
    else:
        panel = panel_nodes[0]
        panel_compats = _parse_string_list(panel.properties.get("compatible"))
        if not any("nt51021b" in c.lower() for c in panel_compats):
            errors.append("Compiled DTB 'panel@0' missing 'nt51021b' compatible")

        bl_cells = _parse_u32_cells(panel.properties.get("backlight"))
        if not bl_cells or bl_cells[0] not in phandles:
            errors.append("Compiled DTB 'panel@0' missing valid 'backlight' phandle")
        else:
            bl_node = phandles[bl_cells[0]]
            if not _is_node_enabled(bl_node):
                errors.append(
                    f"Compiled DTB 'panel@0' backlight target '{bl_node.path}' is disabled"
                )

        vsn_cells = _parse_u32_cells(panel.properties.get("vsn-supply"))
        if not vsn_cells or vsn_cells[0] not in phandles:
            errors.append("Compiled DTB 'panel@0' missing valid 'vsn-supply' phandle")
        else:
            vsn_node = phandles[vsn_cells[0]]
            vsn_compats = _parse_string_list(vsn_node.properties.get("compatible"))
            if "regulator-fixed" in vsn_compats:
                min_uv = _parse_u32_cells(vsn_node.properties.get("regulator-min-microvolt"))
                max_uv = _parse_u32_cells(vsn_node.properties.get("regulator-max-microvolt"))
                if (min_uv and min_uv[0] > 0) or (max_uv and max_uv[0] > 0):
                    errors.append(
                        f"Regulator polarity error: '{vsn_node.path}' models negative -5.5V AVEE "
                        "rail with positive regulator-*-microvolt bounds on 'regulator-fixed'"
                    )

    # 6. &usb3 extcon + &usb_hs_phy supplies
    usb3_nodes = [
        n for n in _find_nodes_by_compatible(root, "msm8953-dwc3") if _is_node_enabled(n)
    ]
    if not usb3_nodes:
        errors.append("Compiled DTB missing enabled '&usb3' USB controller node")
    else:
        usb3_node = usb3_nodes[0]
        extcon_cells = _parse_u32_cells(usb3_node.properties.get("extcon"))
        if not extcon_cells or extcon_cells[0] not in phandles:
            errors.append("Compiled DTB '&usb3' missing valid 'extcon' phandle")
        elif not _is_node_enabled(phandles[extcon_cells[0]]):
            errors.append(
                f"Compiled DTB '&usb3' extcon target '{phandles[extcon_cells[0]].path}' is disabled"
            )

    usb_phy_nodes = [
        n for n in _find_nodes_by_compatible(root, "usb-hs-phy") if _is_node_enabled(n)
    ]
    if not usb_phy_nodes:
        errors.append("Compiled DTB missing enabled '&usb_hs_phy' USB HS PHY node")
    else:
        phy_node = usb_phy_nodes[0]
        for supply_prop in ("vdd-supply", "vdda-pll-supply", "vdda-phy-dpdm-supply"):
            sup_cells = _parse_u32_cells(phy_node.properties.get(supply_prop))
            if not sup_cells or sup_cells[0] not in phandles:
                errors.append(
                    f"Compiled DTB '&usb_hs_phy' missing valid '{supply_prop}' phandle"
                )

    # 7. Aliases integrity (including mmc0 / mmc1 -> &sdhc_1 / &sdhc_2)
    aliases = root.children.get("aliases")
    if aliases is not None:
        for alias_name, raw_target in aliases.properties.items():
            targets = _parse_string_list(raw_target)
            if not targets:
                errors.append(f"Compiled DTB '/aliases/{alias_name}' has empty target path")
                continue
            target_node = _get_node_by_path(root, targets[0])
            if target_node is None:
                errors.append(
                    f"Compiled DTB '/aliases/{alias_name}' targets missing node '{targets[0]}'"
                )
            elif alias_name.startswith("mmc") and not _is_node_enabled(target_node):
                errors.append(
                    f"Compiled DTB '/aliases/{alias_name}' targets disabled node '{targets[0]}'"
                )

    return errors


def validate_dts_draft(
    dts_path: Optional[Union[str, Path]] = None,
    *,
    kernel_dts_dir: Optional[Union[str, Path]] = None,
    cpp_bin: str = "cpp",
    dtc_bin: str = "dtc",
) -> Dict[str, Any]:
    """Validate the TB-X704V DTS draft via ``cpp`` + ``dtc`` and post-compile tree checks."""
    path = Path(dts_path) if dts_path is not None else DTS_DRAFT_PATH
    errors: List[str] = []
    warnings: List[str] = []

    read_res = read_regular_file_text_with_status(path)
    if read_res.status == FILE_READ_MISSING:
        return {
            "valid": False,
            "status": STATUS_FAIL,
            "path": str(path),
            "errors": [f"DTS draft file missing: {path}"],
            "warnings": [],
        }
    if read_res.status == FILE_READ_UNSAFE_PATH:
        return {
            "valid": False,
            "status": STATUS_FAIL,
            "path": str(path),
            "errors": [f"Unsafe DTS path: {read_res.reason}"],
            "warnings": [],
        }
    if read_res.status != FILE_READ_OK or read_res.text is None:
        return {
            "valid": False,
            "status": STATUS_FAIL,
            "path": str(path),
            "errors": [f"Unable to read DTS draft: {read_res.reason}"],
            "warnings": [],
        }
    raw_text = read_res.text
    stripped = _strip_dts_comments(raw_text)

    # Track explicit UNVERIFIED and VERIFIED hardware markers in comments
    unverified_count = len(re.findall(r"\bUNVERIFIED\b", raw_text))
    if unverified_count > 0:
        warnings.append(
            f"DTS still contains {unverified_count} UNVERIFIED hardware marker(s)"
        )

    verified_count = len(re.findall(r"\bVERIFIED\b", raw_text))

    metrics: Dict[str, Any] = {
        "lines": len(raw_text.splitlines()),
        "bytes": len(raw_text.encode("utf-8")),
        "unverified_markers": unverified_count,
        "verified_markers": verified_count,
        "compiled_dtb_bytes": 0,
    }

    # Check host compiler toolchain availability; never return false-green valid: True
    resolved_cpp = shutil.which(cpp_bin)
    if not resolved_cpp:
        return {
            "valid": False,
            "status": STATUS_STANDBY,
            "reason": STANDBY_CPP_MISSING,
            "path": str(path),
            "errors": [
                f"Required C preprocessor '{cpp_bin}' not found in PATH; "
                "install cpp/gcc to run compiler-grade DTS validation"
            ],
            "warnings": warnings,
            "metrics": metrics,
        }

    resolved_dtc = shutil.which(dtc_bin)
    if not resolved_dtc:
        return {
            "valid": False,
            "status": STATUS_STANDBY,
            "reason": STANDBY_DTC_MISSING,
            "path": str(path),
            "errors": [
                f"Required Device Tree Compiler '{dtc_bin}' not found in PATH; "
                "install device-tree-compiler to run compiler-grade DTS validation"
            ],
            "warnings": warnings,
            "metrics": metrics,
        }

    # Static source checks (header, required includes, VERIFIED markers)
    if "/dts-v1/;" not in stripped:
        errors.append("Missing required '/dts-v1/;' header")

    for inc in REQUIRED_DTS_INCLUDES:
        if f'#include "{inc}"' not in stripped:
            errors.append(f"Missing required DTS include: {inc}")

    if verified_count < 2:
        errors.append(
            f"Expected explicit VERIFIED evidence markers (>=2), found {verified_count}"
        )

    include_dirs, inc_err = _resolve_include_dirs(path, kernel_dts_dir)
    if inc_err is not None:
        errors.append(inc_err)
        return {
            "valid": False,
            "status": STATUS_FAIL,
            "path": str(path),
            "errors": errors,
            "warnings": warnings,
            "metrics": metrics,
        }

    include_flags: List[str] = []
    for inc_dir in include_dirs:
        include_flags.extend(["-I", str(inc_dir)])

    # Step 1: Preprocess with cpp
    cpp_cmd = [
        resolved_cpp,
        "-nostdinc",
        "-undef",
        "-D__DTS__",
        "-x",
        "assembler-with-cpp",
        *include_flags,
        str(path),
    ]
    try:
        cpp_proc = subprocess.run(
            cpp_cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        errors.append(f"cpp execution failed: {exc}")
        return {
            "valid": False,
            "status": STATUS_FAIL,
            "path": str(path),
            "errors": errors,
            "warnings": warnings,
            "metrics": metrics,
        }

    if cpp_proc.returncode != 0:
        diag = (cpp_proc.stderr or cpp_proc.stdout or "").strip()
        errors.append(f"cpp preprocessing failed (rc={cpp_proc.returncode}): {diag}")
        return {
            "valid": False,
            "status": STATUS_FAIL,
            "path": str(path),
            "errors": errors,
            "warnings": warnings,
            "metrics": metrics,
        }

    # Step 2: Compile preprocessed DTS to binary DTB with dtc
    with tempfile.TemporaryDirectory(prefix="mainline_dts_dtc_") as tmp_dir:
        dtb_out = Path(tmp_dir) / "compiled.dtb"
        dtc_cmd = [resolved_dtc, "-I", "dts", "-O", "dtb", "-o", str(dtb_out), "-"]
        try:
            dtc_proc = subprocess.run(
                dtc_cmd,
                input=cpp_proc.stdout,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"dtc compilation failed to execute: {exc}")
            return {
                "valid": False,
                "status": STATUS_FAIL,
                "path": str(path),
                "errors": errors,
                "warnings": warnings,
                "metrics": metrics,
            }

        if dtc_proc.returncode != 0 or not dtb_out.is_file():
            diag = (dtc_proc.stderr or dtc_proc.stdout or "").strip()
            errors.append(f"dtc compilation failed (rc={dtc_proc.returncode}): {diag}")
            return {
                "valid": False,
                "status": STATUS_FAIL,
                "path": str(path),
                "errors": errors,
                "warnings": warnings,
                "metrics": metrics,
            }

        metrics["compiled_dtb_bytes"] = dtb_out.stat().st_size

        # Step 3: Decompile binary DTB back to canonical DTS for deterministic checks
        decompile_cmd = [resolved_dtc, "-I", "dtb", "-O", "dts", str(dtb_out)]
        try:
            dec_proc = subprocess.run(
                decompile_cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"dtc decompilation failed to execute: {exc}")
            return {
                "valid": False,
                "status": STATUS_FAIL,
                "path": str(path),
                "errors": errors,
                "warnings": warnings,
                "metrics": metrics,
            }

        if dec_proc.returncode != 0:
            diag = (dec_proc.stderr or dec_proc.stdout or "").strip()
            errors.append(f"dtc decompilation failed (rc={dec_proc.returncode}): {diag}")
            return {
                "valid": False,
                "status": STATUS_FAIL,
                "path": str(path),
                "errors": errors,
                "warnings": warnings,
                "metrics": metrics,
            }

        compiled_root = parse_decompiled_dts(dec_proc.stdout)
        errors.extend(_run_post_compile_checks(compiled_root, dec_proc.stdout))

    is_valid = len(errors) == 0
    return {
        "valid": is_valid,
        "status": STATUS_OK if is_valid else STATUS_FAIL,
        "path": str(path),
        "errors": errors,
        "warnings": warnings,
        "metrics": metrics,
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
) -> Dict[str, Any]:
    """Run both offline DTS (cpp+dtc) and NT51021B panel manifest validators."""
    dts_result = validate_dts_draft(
        dts_path=dts_path,
        kernel_dts_dir=kernel_dts_dir,
        cpp_bin=cpp_bin,
        dtc_bin=dtc_bin,
    )
    manifest_result = validate_panel_manifest(manifest_path=manifest_path)

    if dts_result["valid"] and manifest_result["valid"]:
        status = STATUS_OK
        reason = "OK"
    elif dts_result.get("status") == STATUS_STANDBY and manifest_result["valid"]:
        status = STATUS_STANDBY
        reason = str(dts_result.get("reason") or STANDBY_DTC_MISSING)
    else:
        status = STATUS_FAIL
        reason = "FAIL_ARTIFACT_VALIDATION"

    return {
        "valid": bool(dts_result["valid"] and manifest_result["valid"]),
        "status": status,
        "reason": reason,
        "dts": dts_result,
        "panel_manifest": manifest_result,
    }
