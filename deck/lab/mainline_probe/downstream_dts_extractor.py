"""Offline Python 3 stdlib extractor for downstream Qualcomm MDSS DSI DTS dumps.

Parses ``dtc -I fs -O dts /sys/firmware/devicetree/base`` text output from a
live TB-X704V maintenance window, populates ``nt51021b_panel_manifest.json``
with SHA-256 ``extraction_provenance`` compatible with ``validate_panel_manifest()``,
and audits remaining ``UNVERIFIED`` markers in ``msm8953-lenovo-tb-x704v.dts``.

Zero network calls, zero third-party packages, and strict ZERO-MOCK discipline:
sections are only marked ``verified: true`` when actually extracted from the
input downstream DTS.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

if __package__ in (None, ""):  # pragma: no cover - direct script execution
    _pkg_parent = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    )
    if _pkg_parent not in sys.path:
        sys.path.append(_pkg_parent)
    from deck.lab.mainline_probe import (
        DTS_DRAFT_PATH,
        FILE_READ_OK,
        PANEL_MANIFEST_PATH,
        read_regular_file_bytes_with_status,
        read_regular_file_text_with_status,
    )
    from deck.lab.mainline_probe.artifacts import (
        DtsNode,
        ParsedDts,
        parse_dts_document,
        validate_panel_manifest,
    )
    from deck.lab.runtime import write_json_atomic
else:
    from . import (
        DTS_DRAFT_PATH,
        FILE_READ_OK,
        PANEL_MANIFEST_PATH,
        read_regular_file_bytes_with_status,
        read_regular_file_text_with_status,
    )
    from .artifacts import (
        DtsNode,
        ParsedDts,
        parse_dts_document,
        validate_panel_manifest,
    )
    from ..runtime import write_json_atomic

MAX_DOWNSTREAM_DTS_BYTES = 8 * 1024 * 1024  # 8 MiB cap for full dtc -I fs -O dts dumps
DEFAULT_DEVICE_MODEL = "Lenovo Tab 4 10 Plus (TB-X704V)"

_CELL_RE = re.compile(r"<([^>]*)>")
_INT_RE = re.compile(r"0[xX][0-9a-fA-F]+|\d+")
_BYTE_BLOCK_RE = re.compile(r"\[([^\]]*)\]")
_HEX_BYTE_RE = re.compile(r"[0-9a-fA-F]{2}")
_QUOTED_STR_RE = re.compile(r'"([^"]*)"')
_NODE_HEADER_RE = re.compile(r"^\s*(?:[A-Za-z_][A-Za-z0-9_]*\s*:\s*)?([&/A-Za-z0-9_,.\-+@]+)\s*\{")


def _utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _extract_first_int(prop_val: Optional[str]) -> Optional[int]:
    if not prop_val:
        return None
    cell = _CELL_RE.search(prop_val)
    target = cell.group(1) if cell else prop_val
    match = _INT_RE.search(target)
    if not match:
        return None
    try:
        return int(match.group(0), 0)
    except ValueError:
        return None


def _extract_all_ints(prop_val: Optional[str]) -> List[int]:
    if not prop_val:
        return []
    values: List[int] = []
    cells = _CELL_RE.findall(prop_val)
    targets = cells if cells else [prop_val]
    for target in targets:
        for match in _INT_RE.finditer(target):
            try:
                values.append(int(match.group(0), 0))
            except ValueError:
                continue
    return values


def _extract_first_string(prop_val: Optional[str]) -> Optional[str]:
    if not prop_val:
        return None
    match = _QUOTED_STR_RE.search(prop_val)
    return match.group(1) if match else None


def _parse_dsi_command_packets(prop_val: Optional[str]) -> List[str]:
    """Parse Qualcomm MDSS ``qcom,mdss-dsi-{on,off}-command`` byte arrays into DCS command strings."""
    if not prop_val:
        return []
    blocks = _BYTE_BLOCK_RE.findall(prop_val)
    if not blocks:
        return []
    raw_bytes: List[int] = []
    for block in blocks:
        for tok in _HEX_BYTE_RE.findall(block):
            raw_bytes.append(int(tok, 16))
    if not raw_bytes:
        return []

    # Try decoding standard 7-byte Qualcomm MDSS DSI command headers:
    # [dtype, last, vc, ack, wait_ms, dlen_hi, dlen_lo, payload...]
    packets: List[str] = []
    idx = 0
    total = len(raw_bytes)
    clean_decode = True
    while idx < total:
        if idx + 7 > total:
            clean_decode = False
            break
        dlen = (raw_bytes[idx + 5] << 8) | raw_bytes[idx + 6]
        end = idx + 7 + dlen
        if end > total:
            clean_decode = False
            break
        pkt = raw_bytes[idx:end]
        packets.append(" ".join(f"0x{b:02x}" for b in pkt))
        idx = end

    if clean_decode and packets:
        return packets

    # Fallback: preserve each [...] block as a non-empty hex byte string
    fallback: List[str] = []
    for block in blocks:
        toks = _HEX_BYTE_RE.findall(block)
        if toks:
            fallback.append(" ".join(f"0x{t.lower()}" for t in toks))
    return fallback


def _parse_reset_sequence(prop_val: Optional[str]) -> List[str]:
    """Parse ``qcom,mdss-dsi-reset-sequence = <1 10>, <0 10>, <1 20>;`` into ``['1 10', ...]``."""
    ints = _extract_all_ints(prop_val)
    if len(ints) < 2:
        return []
    pairs: List[str] = []
    for i in range(0, len(ints) - 1, 2):
        pairs.append(f"{ints[i]} {ints[i + 1]}")
    return pairs


def _find_mdss_dsi_panel_node(
    parsed: ParsedDts,
    panel_node_filter: Optional[str] = None,
) -> Optional[DtsNode]:
    """Locate the primary ``qcom,mdss-dsi-*`` panel node in a parsed downstream DTS."""
    candidates: List[DtsNode] = []
    for node in parsed.all_nodes:
        has_dsi_props = any(
            k.startswith("qcom,mdss-dsi-") or k.startswith("qcom,mdss-pan-")
            for k in node.properties
        )
        if not has_dsi_props:
            continue
        if panel_node_filter:
            if (
                panel_node_filter.lower() in node.path.lower()
                or panel_node_filter.lower() in node.name.lower()
            ):
                return node
        candidates.append(node)

    if not candidates:
        return None

    # Prefer NT51021B panel node if multiple panels exist in downstream DTB
    for cand in candidates:
        panel_name = (_extract_first_string(cand.properties.get("qcom,mdss-dsi-panel-name")) or "").lower()
        if "nt51021b" in cand.name.lower() or "nt51021b" in panel_name:
            return cand

    # Otherwise prefer a node with timing/command properties
    for cand in candidates:
        if "qcom,mdss-dsi-panel-width" in cand.properties or "qcom,mdss-dsi-on-command" in cand.properties:
            return cand

    return candidates[0]


def _collect_regulator_info(parsed: ParsedDts, panel_node: DtsNode) -> Dict[str, str]:
    """Extract panel regulator hints (vsp, vsn, vddio) from downstream DTS nodes."""
    found: Dict[str, str] = {}

    def _inspect_supply_node(node: DtsNode) -> None:
        raw_name = _extract_first_string(node.properties.get("qcom,supply-name"))
        if not raw_name:
            return
        key = raw_name.strip().lower()
        min_v = _extract_first_int(node.properties.get("qcom,supply-min-voltage"))
        max_v = _extract_first_int(node.properties.get("qcom,supply-max-voltage"))
        if min_v is not None and max_v is not None:
            hint = f"{raw_name} ({min_v}..{max_v} uV)"
        elif min_v is not None:
            hint = f"{raw_name} ({min_v} uV)"
        else:
            hint = raw_name
        found[key] = hint

    for node in parsed.all_nodes:
        if "qcom,supply-name" in node.properties:
            _inspect_supply_node(node)
        for reg_name in ("vsp", "vsn", "vddio"):
            prop = f"{reg_name}-supply"
            if prop in node.properties and reg_name not in found:
                val = node.properties[prop].strip()
                if val:
                    found[reg_name] = f"{prop} = {val}"

    # Also check direct properties on panel_node
    for reg_name in ("vsp", "vsn", "vddio"):
        prop = f"{reg_name}-supply"
        if prop in panel_node.properties:
            val = panel_node.properties[prop].strip()
            if val:
                found[reg_name] = f"{prop} = {val}"

    return found


def _collect_gpio_info(parsed: ParsedDts, panel_node: DtsNode) -> Dict[str, str]:
    """Extract panel GPIO assignments (reset, backlight_enable, vsp_enable, vsn_enable)."""
    prop_map = {
        "reset": ("qcom,platform-reset-gpio", "reset-gpios", "qcom,mdss-dsi-reset-gpio"),
        "backlight_enable": (
            "qcom,platform-bklight-en-gpio",
            "qcom,platform-enable-gpio",
            "qcom,mdss-dsi-bklight-en-gpio",
            "enable-gpios",
        ),
        "vsp_enable": ("qcom,mdss-dsi-vsp-gpio", "qcom,platform-vsp-gpio", "vsp-gpios"),
        "vsn_enable": ("qcom,mdss-dsi-vsn-gpio", "qcom,platform-vsn-gpio", "vsn-gpios"),
    }
    found: Dict[str, str] = {}

    # Search panel_node first, then DSI controller / soc nodes
    search_nodes = [panel_node] + [
        n
        for n in parsed.all_nodes
        if n is not panel_node
        and ("mdss_dsi" in n.name.lower() or "dsi" in n.name.lower() or "panel" in n.name.lower())
    ]

    for target_key, prop_names in prop_map.items():
        for node in search_nodes:
            for pname in prop_names:
                if pname in node.properties and node.properties[pname].strip():
                    found[target_key] = node.properties[pname].strip()
                    break
            if target_key in found:
                break

    return found


def extract_panel_manifest_from_dts_text(
    downstream_dts_text: str,
    *,
    source_dtb_sha256: str,
    base_manifest: Dict[str, Any],
    device_model: str = DEFAULT_DEVICE_MODEL,
    extracted_at_utc: Optional[str] = None,
    panel_node_filter: Optional[str] = None,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Populate a panel manifest dict from decompiled downstream DTS text.

    Returns ``(updated_manifest, extraction_summary)``.
    """
    parsed = parse_dts_document(downstream_dts_text)
    panel_node = _find_mdss_dsi_panel_node(parsed, panel_node_filter=panel_node_filter)
    if panel_node is None:
        raise ValueError(
            "No Qualcomm MDSS DSI panel node (qcom,mdss-dsi-*) found in downstream DTS"
        )

    manifest = copy.deepcopy(base_manifest)
    props = panel_node.properties
    timestamp = extracted_at_utc or _utc_iso()

    extracted_sections: List[str] = []
    unverified_sections: List[str] = []

    # 1. Physical dimensions
    width_mm = _extract_first_int(props.get("qcom,mdss-pan-physical-width-dimension"))
    height_mm = _extract_first_int(props.get("qcom,mdss-pan-physical-height-dimension"))
    if width_mm and width_mm > 0 and height_mm and height_mm > 0:
        manifest["physical"]["width_mm"] = width_mm
        manifest["physical"]["height_mm"] = height_mm
        manifest["physical"]["verified"] = True
        manifest["physical"]["note"] = f"Extracted from {panel_node.path}"
        extracted_sections.append("physical")
    else:
        manifest["physical"]["verified"] = False
        unverified_sections.append("physical")

    # 2. DSI configuration
    lane_props = [
        f"qcom,mdss-dsi-lane-{idx}-state"
        for idx in range(4)
        if f"qcom,mdss-dsi-lane-{idx}-state" in props
    ]
    lanes = len(lane_props) if lane_props else (_extract_first_int(props.get("qcom,mdss-dsi-lane-count")) or 0)
    bpp = _extract_first_int(props.get("qcom,mdss-dsi-bpp"))
    panel_type = _extract_first_string(props.get("qcom,mdss-dsi-panel-type"))
    traffic_mode = _extract_first_string(props.get("qcom,mdss-dsi-traffic-mode"))

    if lanes > 0 and bpp in (16, 18, 24) and panel_type:
        bpp_format_map = {
            24: "MIPI_DSI_FMT_RGB888",
            18: "MIPI_DSI_FMT_RGB666",
            16: "MIPI_DSI_FMT_RGB565",
        }
        mode_flags: List[str] = []
        if "video" in panel_type.lower():
            mode_flags.append("MIPI_DSI_MODE_VIDEO")
        if traffic_mode and "burst" in traffic_mode.lower():
            mode_flags.append("MIPI_DSI_MODE_VIDEO_BURST")
        if "qcom,mdss-dsi-h-sync-pulse" in props or "qcom,mdss-dsi-hfp-power-mode" in props:
            mode_flags.append("MIPI_DSI_MODE_VIDEO_HSE")
        if (
            "qcom,mdss-dsi-eot-packet-disable" in props
            or "qcom,mdss-dsi-tx-eot-append" in props
        ):
            mode_flags.append("MIPI_DSI_MODE_NO_EOT_PACKET")

        manifest["dsi"]["lanes"] = lanes
        manifest["dsi"]["format"] = bpp_format_map[bpp]
        manifest["dsi"]["mode_flags"] = mode_flags
        manifest["dsi"]["verified"] = True
        manifest["dsi"]["note"] = f"Extracted from {panel_node.path}"
        extracted_sections.append("dsi")
    else:
        manifest["dsi"]["verified"] = False
        unverified_sections.append("dsi")

    # 3. Timings
    hactive = _extract_first_int(props.get("qcom,mdss-dsi-panel-width"))
    vactive = _extract_first_int(props.get("qcom,mdss-dsi-panel-height"))
    hfp = _extract_first_int(props.get("qcom,mdss-dsi-h-front-porch"))
    hsync = _extract_first_int(props.get("qcom,mdss-dsi-h-pulse-width"))
    hbp = _extract_first_int(props.get("qcom,mdss-dsi-h-back-porch"))
    vfp = _extract_first_int(props.get("qcom,mdss-dsi-v-front-porch"))
    vsync = _extract_first_int(props.get("qcom,mdss-dsi-v-pulse-width"))
    vbp = _extract_first_int(props.get("qcom,mdss-dsi-v-back-porch"))
    fps = _extract_first_int(props.get("qcom,mdss-dsi-panel-framerate"))
    clockrate_hz = _extract_first_int(props.get("qcom,mdss-dsi-panel-clockrate"))
    if clockrate_hz is None:
        clockrate_hz = _extract_first_int(props.get("clock-frequency"))

    clock_khz: Optional[int] = None
    if clockrate_hz and clockrate_hz > 0:
        clock_khz = max(1, clockrate_hz // 1000)
    elif (
        hactive and vactive and hfp and hsync and hbp and vfp and vsync and vbp and fps and fps > 0
    ):
        clock_khz = ((hactive + hfp + hsync + hbp) * (vactive + vfp + vsync + vbp) * fps) // 1000

    if hactive and hactive > 0:
        manifest["timings"]["hactive"] = hactive
    if vactive and vactive > 0:
        manifest["timings"]["vactive"] = vactive
    if fps and fps > 0:
        manifest["timings"]["refresh_hz"] = fps

    timing_values = {
        "hfront_porch": hfp,
        "hsync_len": hsync,
        "hback_porch": hbp,
        "vfront_porch": vfp,
        "vsync_len": vsync,
        "vback_porch": vbp,
        "clock_khz": clock_khz,
    }
    if all(isinstance(v, int) and v > 0 for v in timing_values.values()):
        manifest["timings"].update(timing_values)
        manifest["timings"]["verified"] = True
        manifest["timings"]["note"] = f"Extracted from {panel_node.path}"
        extracted_sections.append("timings")
    else:
        for k in timing_values:
            manifest["timings"][k] = None
        manifest["timings"]["verified"] = False
        unverified_sections.append("timings")

    # 4. Init/off DCS commands and reset sequence
    on_cmds = _parse_dsi_command_packets(props.get("qcom,mdss-dsi-on-command"))
    off_cmds = _parse_dsi_command_packets(props.get("qcom,mdss-dsi-off-command"))
    reset_seq = _parse_reset_sequence(props.get("qcom,mdss-dsi-reset-sequence"))
    if on_cmds and off_cmds and reset_seq:
        manifest["init_sequence_placeholders"]["on_commands"] = on_cmds
        manifest["init_sequence_placeholders"]["off_commands"] = off_cmds
        manifest["init_sequence_placeholders"]["reset_sequence"] = reset_seq
        manifest["init_sequence_placeholders"]["verified"] = True
        manifest["init_sequence_placeholders"]["note"] = f"Extracted from {panel_node.path}"
        extracted_sections.append("init_sequence_placeholders")
    else:
        manifest["init_sequence_placeholders"]["on_commands"] = []
        manifest["init_sequence_placeholders"]["off_commands"] = []
        manifest["init_sequence_placeholders"]["reset_sequence"] = []
        manifest["init_sequence_placeholders"]["verified"] = False
        unverified_sections.append("init_sequence_placeholders")

    # 5. Regulators
    reg_info = _collect_regulator_info(parsed, panel_node)
    for entry in manifest.get("regulators", []):
        rname = str(entry.get("name", "")).lower()
        if rname in reg_info:
            entry["supply_hint"] = reg_info[rname]
            entry["verified"] = True
            extracted_sections.append(f"regulators.{rname}")
        else:
            entry["verified"] = False
            unverified_sections.append(f"regulators.{rname}")

    # 6. GPIOs
    gpio_info = _collect_gpio_info(parsed, panel_node)
    for gname, gentry in manifest.get("gpios", {}).items():
        if gname in gpio_info:
            gentry["placeholder"] = gpio_info[gname]
            gentry["verified"] = True
            extracted_sections.append(f"gpios.{gname}")
        else:
            gentry["verified"] = False
            unverified_sections.append(f"gpios.{gname}")

    # 7. Extraction provenance (PR #491 compatible)
    manifest["extraction_provenance"] = {
        "source_dtb_sha256": source_dtb_sha256,
        "extracted_at_utc": timestamp,
        "device_model": device_model,
        "source_panel_node": panel_node.path,
        "extractor": "deck.lab.mainline_probe.downstream_dts_extractor",
    }

    # 8. Overall verification status
    all_verified = len(unverified_sections) == 0 and len(extracted_sections) > 0
    if all_verified:
        manifest["panel"]["verification_status"] = "VERIFIED"
        manifest["unverified_hardware_assumptions"] = []
    else:
        manifest["panel"]["verification_status"] = "UNVERIFIED_PARTIAL_DOWNSTREAM_DTB_EXTRACTION"
        assumptions = [
            f"Remaining unverified panel manifest section(s): {', '.join(unverified_sections)}.",
            "On-device Linux 7.3.0 RAM-boot dmesg verification of msm DRM panel probe is still required.",
        ]
        manifest["unverified_hardware_assumptions"] = assumptions

    summary = {
        "source_panel_node": panel_node.path,
        "source_dtb_sha256": source_dtb_sha256,
        "extracted_at_utc": timestamp,
        "verification_status": manifest["panel"]["verification_status"],
        "all_sections_verified": all_verified,
        "extracted_sections": extracted_sections,
        "unverified_sections": unverified_sections,
    }
    return manifest, summary


def audit_unverified_dts_markers(
    dts_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Scan the TB-X704V DTS draft and return a checklist of remaining UNVERIFIED markers."""
    path = Path(dts_path) if dts_path is not None else DTS_DRAFT_PATH
    read_res = read_regular_file_text_with_status(path)
    if read_res.status != FILE_READ_OK or read_res.text is None:
        return {
            "ok": False,
            "path": str(path),
            "error": read_res.reason or f"Unable to read {path}",
            "total_unverified_markers": 0,
            "markers": [],
        }

    markers: List[Dict[str, Any]] = []
    current_context = "<file-header>"
    for lineno, line in enumerate(read_res.text.splitlines(), start=1):
        node_match = _NODE_HEADER_RE.match(line)
        if node_match:
            current_context = node_match.group(1)
        if re.search(r"\bUNVERIFIED\b", line):
            markers.append(
                {
                    "line": lineno,
                    "context": current_context,
                    "text": line.strip(),
                }
            )

    return {
        "ok": True,
        "path": str(path),
        "total_unverified_markers": len(markers),
        "markers": markers,
    }


def extract_from_downstream_dts(
    downstream_dts_path: Union[str, Path],
    *,
    panel_manifest_path: Optional[Union[str, Path]] = None,
    output_manifest_path: Optional[Union[str, Path]] = None,
    board_dts_path: Optional[Union[str, Path]] = None,
    device_model: str = DEFAULT_DEVICE_MODEL,
    extracted_at_utc: Optional[str] = None,
    panel_node_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """Read a downstream DTS dump, extract panel manifest data, and audit DTS markers."""
    src_path = Path(downstream_dts_path)
    bytes_res = read_regular_file_bytes_with_status(src_path, max_bytes=MAX_DOWNSTREAM_DTS_BYTES)
    if bytes_res.status != FILE_READ_OK or bytes_res.data is None:
        return {
            "ok": False,
            "error": f"Unable to read downstream DTS '{src_path}': {bytes_res.reason}",
            "source_dts": str(src_path),
        }

    try:
        dts_text = bytes_res.data.decode("utf-8")
    except UnicodeDecodeError as exc:
        return {
            "ok": False,
            "error": f"Downstream DTS '{src_path}' is not valid UTF-8: {exc}",
            "source_dts": str(src_path),
        }

    source_sha256 = hashlib.sha256(bytes_res.data).hexdigest()

    base_path = Path(panel_manifest_path) if panel_manifest_path is not None else PANEL_MANIFEST_PATH
    base_res = read_regular_file_text_with_status(base_path)
    if base_res.status != FILE_READ_OK or base_res.text is None:
        return {
            "ok": False,
            "error": f"Unable to read base panel manifest '{base_path}': {base_res.reason}",
            "source_dts": str(src_path),
        }

    try:
        base_manifest = json.loads(base_res.text)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "error": f"Invalid JSON in base panel manifest '{base_path}': {exc}",
            "source_dts": str(src_path),
        }

    try:
        updated_manifest, summary = extract_panel_manifest_from_dts_text(
            dts_text,
            source_dtb_sha256=source_sha256,
            base_manifest=base_manifest,
            device_model=device_model,
            extracted_at_utc=extracted_at_utc,
            panel_node_filter=panel_node_filter,
        )
    except ValueError as exc:
        return {
            "ok": False,
            "error": str(exc),
            "source_dts": str(src_path),
        }

    written_path: Optional[str] = None
    validation: Optional[Dict[str, Any]] = None
    if output_manifest_path is not None:
        out_path = Path(output_manifest_path)
        write_json_atomic(out_path, updated_manifest, indent=2, sort_keys=False)
        written_path = str(out_path)
        validation = validate_panel_manifest(out_path)

    dts_audit = audit_unverified_dts_markers(board_dts_path)

    return {
        "ok": True if (validation is None or validation["valid"]) else False,
        "source_dts": str(src_path),
        "output_manifest": written_path,
        "summary": summary,
        "manifest": updated_manifest,
        "manifest_validation": validation,
        "dts_unverified_audit": dts_audit,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m deck.lab.mainline_probe.downstream_dts_extractor",
        description=(
            "Offline stdlib extractor that parses 'dtc -I fs -O dts' output to "
            "populate nt51021b_panel_manifest.json with SHA-256 extraction_provenance "
            "and reports remaining UNVERIFIED markers in msm8953-lenovo-tb-x704v.dts."
        ),
    )
    parser.add_argument(
        "--downstream-dts",
        required=True,
        help="Path to decompiled downstream DTS text file (from dtc -I fs -O dts).",
    )
    parser.add_argument(
        "--panel-manifest",
        default=None,
        help="Optional base panel manifest JSON path (defaults to repo nt51021b_panel_manifest.json).",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Optional output JSON path to write the populated panel manifest atomically.",
    )
    parser.add_argument(
        "--dts",
        default=None,
        help="Optional board DTS path to audit for remaining UNVERIFIED markers.",
    )
    parser.add_argument(
        "--device-model",
        default=DEFAULT_DEVICE_MODEL,
        help="Device model string recorded in extraction_provenance.",
    )
    parser.add_argument(
        "--panel-node-filter",
        default=None,
        help="Optional substring filter to select a specific MDSS DSI panel node.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    result = extract_from_downstream_dts(
        args.downstream_dts,
        panel_manifest_path=args.panel_manifest,
        output_manifest_path=args.output,
        board_dts_path=args.dts,
        device_model=args.device_model,
        panel_node_filter=args.panel_node_filter,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
