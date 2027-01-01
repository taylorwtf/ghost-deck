"""``dtc``-backed downstream binary DTB extractor for ``nt51021b_panel_manifest.json``.

Decompiles a binary downstream ``.dtb`` pulled from TB-X704V using
``dtc -I dtb -O dts``, parses Qualcomm MDSS DSI panel timings, physical
dimensions, lane/mode flags, and DCS init/off/reset sequences, populates
cryptographic ``extraction_provenance``, writes the updated manifest atomically,
and validates the output with ``validate_panel_manifest()``.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union

if __package__ in (None, ""):  # pragma: no cover - direct script execution
    _pkg_parent = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    )
    if _pkg_parent not in sys.path:
        sys.path.append(_pkg_parent)
    from deck.lab.mainline_probe import (
        FILE_READ_MISSING,
        FILE_READ_OK,
        FILE_READ_UNSAFE_PATH,
        PANEL_MANIFEST_PATH,
        STANDBY_DTC_MISSING,
        STATUS_FAIL,
        STATUS_OK,
        STATUS_STANDBY,
        read_regular_file_bytes_with_status,
        read_regular_file_text_with_status,
        write_json_atomic,
    )
    from deck.lab.mainline_probe.artifacts import (
        DtsNode,
        _iter_nodes,
        _parse_string_list,
        _parse_u32_cells,
        parse_decompiled_dts,
        validate_panel_manifest,
    )
else:
    from . import (
        FILE_READ_MISSING,
        FILE_READ_OK,
        FILE_READ_UNSAFE_PATH,
        PANEL_MANIFEST_PATH,
        STANDBY_DTC_MISSING,
        STATUS_FAIL,
        STATUS_OK,
        STATUS_STANDBY,
        read_regular_file_bytes_with_status,
        read_regular_file_text_with_status,
        write_json_atomic,
    )
    from .artifacts import (
        DtsNode,
        _iter_nodes,
        _parse_string_list,
        _parse_u32_cells,
        parse_decompiled_dts,
        validate_panel_manifest,
    )

DEFAULT_MAX_DTB_BYTES = 16 * 1024 * 1024  # 16 MiB bounded DTB read cap
DEFAULT_DEVICE_MODEL = "Lenovo Tab 4 10 Plus (TB-X704V)"
_BYTE_ARRAY_RE = re.compile(r"\[([^\]]*)\]")


def _utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _first_u32(node: DtsNode, prop: str) -> Optional[int]:
    cells = _parse_u32_cells(node.properties.get(prop))
    return cells[0] if cells else None


def _parse_byte_array(raw_value: Optional[str]) -> List[int]:
    if not raw_value:
        return []
    out: List[int] = []
    for block in _BYTE_ARRAY_RE.findall(raw_value):
        for tok in block.split():
            try:
                out.append(int(tok, 16))
            except ValueError:
                continue
    return out


def _parse_mdss_dcs_commands(raw_value: Optional[str]) -> List[str]:
    """Parse Qualcomm MDSS ``qcom,mdss-dsi-{on,off}-command`` byte stream into packet strings."""
    data = _parse_byte_array(raw_value)
    if not data:
        return []

    packets: List[str] = []
    idx = 0
    total = len(data)
    while idx + 7 <= total:
        dlen = (data[idx + 5] << 8) | data[idx + 6]
        pkt_end = idx + 7 + dlen
        if pkt_end > total:
            # Fallback: emit remaining raw hex bytes if framing doesn't match 7-byte header
            packets = [" ".join(f"{b:02x}" for b in data)]
            break
        pkt_bytes = data[idx:pkt_end]
        packets.append(" ".join(f"{b:02x}" for b in pkt_bytes))
        idx = pkt_end

    if idx < total and packets:
        # Unframed trailing bytes: keep entire stream as single hex command
        return [" ".join(f"{b:02x}" for b in data)]
    if not packets:
        return [" ".join(f"{b:02x}" for b in data)]
    return packets


def _parse_reset_sequence(raw_value: Optional[str]) -> List[str]:
    """Parse ``qcom,mdss-dsi-reset-sequence`` cells into ``'<level> <delay_ms>'`` strings."""
    cells = _parse_u32_cells(raw_value)
    if len(cells) < 2:
        return []
    pairs: List[str] = []
    for i in range(0, len(cells) - 1, 2):
        pairs.append(f"{cells[i]} {cells[i + 1]}")
    return pairs


def _find_panel_node(root: DtsNode, panel_node_filter: Optional[str] = None) -> Optional[DtsNode]:
    candidates: List[DtsNode] = []
    for node in _iter_nodes(root):
        has_panel_props = (
            "qcom,mdss-dsi-panel-width" in node.properties
            or "qcom,mdss-dsi-on-command" in node.properties
        )
        if not has_panel_props:
            continue
        if panel_node_filter:
            if panel_node_filter.lower() in node.name.lower() or panel_node_filter.lower() in node.path.lower():
                return node
            continue
        candidates.append(node)

    if panel_node_filter:
        return None

    # Prefer NT51021B-named panel node if multiple panels are present in downstream DTB
    for cand in candidates:
        if "nt51021b" in cand.name.lower():
            return cand
    return candidates[0] if candidates else None


def extract_panel_manifest_from_dtb(
    dtb_path: Union[str, Path],
    *,
    template_manifest_path: Optional[Union[str, Path]] = None,
    output_path: Optional[Union[str, Path]] = None,
    device_model: str = DEFAULT_DEVICE_MODEL,
    panel_node: Optional[str] = None,
    dtc_bin: str = "dtc",
) -> Dict[str, Any]:
    """Extract NT51021B panel properties from a binary downstream ``.dtb`` via ``dtc``."""
    dtb = Path(dtb_path)
    template_path = (
        Path(template_manifest_path)
        if template_manifest_path is not None
        else PANEL_MANIFEST_PATH
    )
    out_path = Path(output_path) if output_path is not None else template_path

    dtb_read = read_regular_file_bytes_with_status(dtb, max_bytes=DEFAULT_MAX_DTB_BYTES)
    if dtb_read.status == FILE_READ_MISSING:
        return {
            "status": STATUS_FAIL,
            "reason": "FAIL_DTB_MISSING",
            "detail": f"Downstream DTB file missing: {dtb}",
            "dtb_path": str(dtb),
        }
    if dtb_read.status == FILE_READ_UNSAFE_PATH:
        return {
            "status": STATUS_FAIL,
            "reason": "FAIL_DTB_UNSAFE_PATH",
            "detail": f"Unsafe DTB path: {dtb_read.reason}",
            "dtb_path": str(dtb),
        }
    if dtb_read.status != FILE_READ_OK or dtb_read.data is None:
        return {
            "status": STATUS_FAIL,
            "reason": "FAIL_DTB_READ_ERROR",
            "detail": f"Unable to read downstream DTB: {dtb_read.reason}",
            "dtb_path": str(dtb),
        }

    source_sha256 = hashlib.sha256(dtb_read.data).hexdigest()

    resolved_dtc = shutil.which(dtc_bin)
    if not resolved_dtc:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_DTC_MISSING,
            "detail": (
                f"Required Device Tree Compiler '{dtc_bin}' not found in PATH; "
                "install device-tree-compiler to extract panel data from binary DTB."
            ),
            "dtb_path": str(dtb),
            "source_dtb_sha256": source_sha256,
        }

    template_read = read_regular_file_text_with_status(template_path)
    if template_read.status != FILE_READ_OK or template_read.text is None:
        return {
            "status": STATUS_FAIL,
            "reason": "FAIL_TEMPLATE_MANIFEST_READ",
            "detail": f"Unable to read template panel manifest {template_path}: {template_read.reason}",
            "dtb_path": str(dtb),
        }
    try:
        manifest = copy.deepcopy(json.loads(template_read.text))
    except json.JSONDecodeError as exc:
        return {
            "status": STATUS_FAIL,
            "reason": "FAIL_TEMPLATE_MANIFEST_JSON",
            "detail": f"Invalid JSON in template manifest {template_path}: {exc}",
            "dtb_path": str(dtb),
        }

    # Decompile binary DTB via dtc -I dtb -O dts
    try:
        proc = subprocess.run(
            [resolved_dtc, "-I", "dtb", "-O", "dts", str(dtb)],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "status": STATUS_FAIL,
            "reason": "FAIL_DTC_EXECUTION",
            "detail": f"Failed to execute dtc: {exc}",
            "dtb_path": str(dtb),
        }

    if proc.returncode != 0:
        diag = (proc.stderr or proc.stdout or "").strip()
        return {
            "status": STATUS_FAIL,
            "reason": "FAIL_DTC_DECOMPILE",
            "detail": f"dtc failed to decompile {dtb} (rc={proc.returncode}): {diag}",
            "dtb_path": str(dtb),
        }

    root = parse_decompiled_dts(proc.stdout)
    pnode = _find_panel_node(root, panel_node_filter=panel_node)
    if pnode is None:
        return {
            "status": STATUS_FAIL,
            "reason": "FAIL_PANEL_NODE_NOT_FOUND",
            "detail": (
                "No Qualcomm MDSS DSI panel node (qcom,mdss-dsi-panel-width / "
                "qcom,mdss-dsi-on-command) found in decompiled DTB"
            ),
            "dtb_path": str(dtb),
        }

    extracted_sections: List[str] = []

    # 1. Physical dimensions
    width_mm = _first_u32(pnode, "qcom,mdss-pan-physical-width-dimension")
    height_mm = _first_u32(pnode, "qcom,mdss-pan-physical-height-dimension")
    if width_mm and height_mm and width_mm > 0 and height_mm > 0:
        manifest["physical"]["width_mm"] = width_mm
        manifest["physical"]["height_mm"] = height_mm
        manifest["physical"]["verified"] = True
        manifest["physical"]["note"] = f"Extracted from downstream DTB node {pnode.path}."
        extracted_sections.append("physical")

    # 2. DSI lane count and mode flags
    lane_states = [
        f"qcom,mdss-dsi-lane-{idx}-state"
        for idx in range(4)
        if f"qcom,mdss-dsi-lane-{idx}-state" in pnode.properties
    ]
    panel_type_vals = _parse_string_list(pnode.properties.get("qcom,mdss-dsi-panel-type"))
    if lane_states or panel_type_vals:
        if lane_states:
            manifest["dsi"]["lanes"] = len(lane_states)
        bpp = _first_u32(pnode, "qcom,mdss-dsi-bpp")
        if bpp == 24:
            manifest["dsi"]["format"] = "MIPI_DSI_FMT_RGB888"
        elif bpp == 18:
            manifest["dsi"]["format"] = "MIPI_DSI_FMT_RGB666"

        mode_flags: List[str] = []
        if panel_type_vals and "video" in panel_type_vals[0]:
            mode_flags.append("MIPI_DSI_MODE_VIDEO")
        traffic_vals = _parse_string_list(pnode.properties.get("qcom,mdss-dsi-traffic-mode"))
        if traffic_vals and "burst" in traffic_vals[0]:
            mode_flags.append("MIPI_DSI_MODE_VIDEO_BURST")
        if "qcom,mdss-dsi-h-sync-pulse" in pnode.properties:
            mode_flags.append("MIPI_DSI_MODE_VIDEO_HSE")
        if "qcom,mdss-dsi-eot-disable" in pnode.properties:
            mode_flags.append("MIPI_DSI_MODE_NO_EOT_PACKET")
        if mode_flags:
            manifest["dsi"]["mode_flags"] = mode_flags
        manifest["dsi"]["verified"] = True
        manifest["dsi"]["note"] = f"Extracted from downstream DTB node {pnode.path}."
        extracted_sections.append("dsi")

    # 3. Timings
    hactive = _first_u32(pnode, "qcom,mdss-dsi-panel-width")
    vactive = _first_u32(pnode, "qcom,mdss-dsi-panel-height")
    hfp = _first_u32(pnode, "qcom,mdss-dsi-h-front-porch")
    hsync = _first_u32(pnode, "qcom,mdss-dsi-h-pulse-width")
    hbp = _first_u32(pnode, "qcom,mdss-dsi-h-back-porch")
    vfp = _first_u32(pnode, "qcom,mdss-dsi-v-front-porch")
    vsync = _first_u32(pnode, "qcom,mdss-dsi-v-pulse-width")
    vbp = _first_u32(pnode, "qcom,mdss-dsi-v-back-porch")
    fps = _first_u32(pnode, "qcom,mdss-dsi-panel-framerate") or manifest["timings"].get(
        "refresh_hz", 60
    )
    raw_clk = _first_u32(pnode, "qcom,mdss-dsi-panel-clockrate")
    clock_khz: Optional[int] = None
    if raw_clk and raw_clk > 0:
        clock_khz = raw_clk // 1000 if raw_clk >= 1_000_000 else raw_clk
    elif all(
        v is not None and v > 0
        for v in (hactive, vactive, hfp, hsync, hbp, vfp, vsync, vbp, fps)
    ):
        htotal = int(hactive) + int(hfp) + int(hsync) + int(hbp)  # type: ignore[arg-type]
        vtotal = int(vactive) + int(vfp) + int(vsync) + int(vbp)  # type: ignore[arg-type]
        clock_khz = (htotal * vtotal * int(fps)) // 1000

    if all(
        v is not None and v > 0
        for v in (hactive, vactive, hfp, hsync, hbp, vfp, vsync, vbp, clock_khz)
    ):
        manifest["timings"].update(
            {
                "hactive": hactive,
                "vactive": vactive,
                "hfront_porch": hfp,
                "hsync_len": hsync,
                "hback_porch": hbp,
                "vfront_porch": vfp,
                "vsync_len": vsync,
                "vback_porch": vbp,
                "clock_khz": clock_khz,
                "refresh_hz": fps,
                "verified": True,
                "note": f"Extracted from downstream DTB node {pnode.path}.",
            }
        )
        extracted_sections.append("timings")

    # 4. DCS init/off commands and reset sequence
    on_cmds = _parse_mdss_dcs_commands(pnode.properties.get("qcom,mdss-dsi-on-command"))
    off_cmds = _parse_mdss_dcs_commands(pnode.properties.get("qcom,mdss-dsi-off-command"))
    reset_seq = _parse_reset_sequence(pnode.properties.get("qcom,mdss-dsi-reset-sequence"))
    if on_cmds and off_cmds and reset_seq:
        manifest["init_sequence_placeholders"].update(
            {
                "on_commands": on_cmds,
                "off_commands": off_cmds,
                "reset_sequence": reset_seq,
                "verified": True,
                "note": f"Extracted from downstream DTB node {pnode.path}.",
            }
        )
        extracted_sections.append("init_sequence_placeholders")

    if not extracted_sections:
        return {
            "status": STATUS_FAIL,
            "reason": "FAIL_NO_PANEL_PROPERTIES_EXTRACTED",
            "detail": f"Matched panel node {pnode.path} did not contain complete timings or init sequences",
            "dtb_path": str(dtb),
            "source_panel_node": pnode.path,
        }

    # Populate cryptographic extraction_provenance
    provenance = {
        "source_dtb_sha256": source_sha256,
        "extracted_at_utc": _utc_iso(),
        "device_model": device_model,
        "source_panel_node": pnode.path,
        "extractor": "deck.lab.mainline_probe.dtb_panel_extractor",
    }
    manifest["extraction_provenance"] = provenance

    # Update verification status accurately based on whether ALL sections are verified
    all_verified = (
        bool(manifest["physical"].get("verified"))
        and bool(manifest["dsi"].get("verified"))
        and bool(manifest["timings"].get("verified"))
        and bool(manifest["init_sequence_placeholders"].get("verified"))
        and all(bool(r.get("verified")) for r in manifest.get("regulators", []))
        and all(bool(g.get("verified")) for g in manifest.get("gpios", {}).values())
    )
    if all_verified:
        manifest["panel"]["verification_status"] = "VERIFIED"
        manifest["unverified_hardware_assumptions"] = []
    else:
        manifest["panel"]["verification_status"] = (
            "UNVERIFIED_PARTIAL_DOWNSTREAM_DTB_EXTRACTION"
        )
        if (
            not isinstance(manifest.get("unverified_hardware_assumptions"), list)
            or len(manifest["unverified_hardware_assumptions"]) < 2
        ):
            manifest["unverified_hardware_assumptions"] = [
                "Panel regulator rails and GPIO assignments require on-device verification.",
                "Mainline msm DRM panel probe and framebuffer bringup require on-device RAM-boot dmesg.",
            ]

    write_json_atomic(out_path, manifest)
    validation = validate_panel_manifest(out_path)
    return {
        "status": STATUS_OK if validation["valid"] else STATUS_FAIL,
        "reason": "OK" if validation["valid"] else "FAIL_EXTRACTED_MANIFEST_INVALID",
        "dtb_path": str(dtb),
        "output_path": str(out_path),
        "source_panel_node": pnode.path,
        "extracted_sections": extracted_sections,
        "extraction_provenance": provenance,
        "validation": validation,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m deck.lab.mainline_probe.dtb_panel_extractor",
        description=(
            "Decompile a downstream TB-X704V binary .dtb via dtc and populate "
            "nt51021b_panel_manifest.json with verified timings, DCS sequences, "
            "and extraction_provenance."
        ),
    )
    parser.add_argument("--dtb", required=True, help="Path to binary downstream .dtb file.")
    parser.add_argument(
        "--output",
        default=str(PANEL_MANIFEST_PATH),
        help="Destination path for updated panel manifest JSON.",
    )
    parser.add_argument(
        "--template-manifest",
        default=str(PANEL_MANIFEST_PATH),
        help="Template panel manifest JSON path.",
    )
    parser.add_argument(
        "--device-model",
        default=DEFAULT_DEVICE_MODEL,
        help="Device model recorded in extraction_provenance.",
    )
    parser.add_argument(
        "--panel-node",
        default=None,
        help="Optional substring filter to select a specific MDSS panel node.",
    )
    parser.add_argument(
        "--dtc-bin",
        default="dtc",
        help="Path or binary name for dtc (default: dtc).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    result = extract_panel_manifest_from_dtb(
        args.dtb,
        template_manifest_path=args.template_manifest,
        output_path=args.output,
        device_model=args.device_model,
        panel_node=args.panel_node,
        dtc_bin=args.dtc_bin,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["status"] in (STATUS_OK, STATUS_STANDBY) else 1


if __name__ == "__main__":
    sys.exit(main())
