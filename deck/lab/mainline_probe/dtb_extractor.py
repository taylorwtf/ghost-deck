"""Pure-Python stdlib downstream DTS/DTB extractor for TB-X704V bring-up.

Parses Qualcomm MDSS DSI panel properties (``qcom,mdss-dsi-*``,
``qcom,mdss-pan-*``) from an operator-provided decompiled downstream ``.dts``
file (or decompiles a ``.dtb`` in memory via ``dtc -I dtb -O dts`` when
``dtc`` is installed), populates ``nt51021b_panel_manifest.json`` with
SHA-256 provenance, and emits a structured gap report for ``UNVERIFIED``
markers in ``msm8953-lenovo-tb-x704v.dts``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from . import (
    DTS_DRAFT_PATH,
    FAIL_EXTRACTION_ERROR,
    PANEL_MANIFEST_PATH,
    STANDBY_DTC_MISSING,
    STATUS_FAIL,
    STATUS_OK,
    STATUS_STANDBY,
)
from .artifacts import DtsNode, parse_dts_tree, validate_panel_manifest

_CELL_INT_RE = re.compile(r"0x[0-9a-fA-F]+|\d+")
_HEX_BYTE_RE = re.compile(r"\b([0-9a-fA-F]{2})\b")
_QUOTED_STR_RE = re.compile(r'"([^"]*)"')


def _utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _parse_u32_cell(raw_val: str) -> Optional[int]:
    m = _CELL_INT_RE.search(raw_val)
    if not m:
        return None
    return int(m.group(0), 0)


def _parse_u32_cells(raw_val: str) -> List[int]:
    return [int(tok, 0) for tok in _CELL_INT_RE.findall(raw_val)]


def _parse_quoted_str(raw_val: str) -> Optional[str]:
    m = _QUOTED_STR_RE.search(raw_val)
    return m.group(1) if m else None


def _parse_mdss_dcs_commands(raw_val: str) -> List[Dict[str, Any]]:
    """Parse Qualcomm MDSS ``[ ... ]`` DCS command byte arrays into structured packets.

    Each Qualcomm MDSS DCS packet uses a 7-byte header:
    ``[dtype, last, vc, ack, wait_ms, dlen_hi, dlen_lo, payload...]``.
    """
    brackets = re.findall(r"\[([^\]]*)\]", raw_val, flags=re.DOTALL)
    byte_source = " ".join(brackets) if brackets else raw_val
    raw_bytes = [int(tok, 16) for tok in _HEX_BYTE_RE.findall(byte_source)]
    if not raw_bytes:
        return []

    packets: List[Dict[str, Any]] = []
    idx = 0
    total = len(raw_bytes)
    while idx + 7 <= total:
        dtype = raw_bytes[idx]
        last = raw_bytes[idx + 1]
        vc = raw_bytes[idx + 2]
        ack = raw_bytes[idx + 3]
        wait_ms = raw_bytes[idx + 4]
        dlen = (raw_bytes[idx + 5] << 8) | raw_bytes[idx + 6]
        idx += 7
        if idx + dlen > total:
            # Truncated trailing packet; keep remaining bytes explicitly rather than dropping
            payload = raw_bytes[idx:total]
            packets.append(
                {
                    "type": f"0x{dtype:02x}",
                    "last": last,
                    "vc": vc,
                    "ack": ack,
                    "wait_ms": wait_ms,
                    "payload": [f"0x{b:02x}" for b in payload],
                }
            )
            break
        payload = raw_bytes[idx : idx + dlen]
        idx += dlen
        packets.append(
            {
                "type": f"0x{dtype:02x}",
                "last": last,
                "vc": vc,
                "ack": ack,
                "wait_ms": wait_ms,
                "payload": [f"0x{b:02x}" for b in payload],
            }
        )
    return packets


def _parse_reset_sequence(raw_val: str) -> List[Dict[str, int]]:
    """Parse ``qcom,mdss-dsi-reset-sequence = <level delay_ms>, ...;`` into pairs."""
    vals = _parse_u32_cells(raw_val)
    seq: List[Dict[str, int]] = []
    for i in range(0, len(vals) - 1, 2):
        seq.append({"level": vals[i], "delay_ms": vals[i + 1]})
    return seq


def _walk_nodes(nodes: List[DtsNode]) -> List[DtsNode]:
    result: List[DtsNode] = []

    def _visit(node: DtsNode) -> None:
        result.append(node)
        for child in node.children:
            _visit(child)

    for top in nodes:
        _visit(top)
    return result


def _find_panel_node(
    all_nodes: List[DtsNode],
    panel_node_filter: Optional[str] = None,
) -> Optional[DtsNode]:
    """Locate the Qualcomm MDSS DSI panel node in a parsed downstream DTS."""
    candidates: List[Tuple[int, DtsNode]] = []
    for node in all_nodes:
        props = node.properties
        has_mdss = any(k.startswith("qcom,mdss-dsi-") for k in props)
        if not has_mdss:
            continue
        if panel_node_filter and panel_node_filter.lower() not in node.name.lower():
            continue
        score = 0
        if "nt51021" in node.name.lower():
            score += 50
        if "qcom,mdss-dsi-panel-width" in props:
            score += 20
        if "qcom,mdss-dsi-on-command" in props:
            score += 20
        if "qcom,mdss-dsi-off-command" in props:
            score += 10
        candidates.append((score, node))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _load_downstream_dts_text(
    input_path: Path,
    *,
    dtc_bin: str = "dtc",
    runner: Optional[Callable[..., Any]] = None,
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """Load downstream DTS text directly or decompile a ``.dtb`` via ``dtc``."""
    if input_path.is_symlink():
        return None, {
            "status": STATUS_FAIL,
            "reason": FAIL_EXTRACTION_ERROR,
            "detail": f"Downstream input path must not be a symlink: {input_path}",
        }
    if not input_path.is_file():
        return None, {
            "status": STATUS_FAIL,
            "reason": FAIL_EXTRACTION_ERROR,
            "detail": f"Downstream input file not found: {input_path}",
        }

    if input_path.suffix.lower() == ".dtb":
        dtc_path = shutil.which(dtc_bin)
        if not dtc_path:
            return None, {
                "status": STATUS_STANDBY,
                "reason": STANDBY_DTC_MISSING,
                "detail": (
                    f"Cannot decompile binary DTB '{input_path}' because '{dtc_bin}' "
                    "is not installed in PATH. Install device-tree-compiler or provide "
                    "a decompiled .dts file."
                ),
            }
        exec_fn = runner if runner is not None else subprocess.run
        try:
            proc = exec_fn(
                [dtc_path, "-I", "dtb", "-O", "dts", str(input_path)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return None, {
                "status": STATUS_FAIL,
                "reason": FAIL_EXTRACTION_ERROR,
                "detail": f"Failed to run {dtc_bin} on {input_path}: {exc}",
            }
        if proc.returncode != 0:
            return None, {
                "status": STATUS_FAIL,
                "reason": FAIL_EXTRACTION_ERROR,
                "detail": f"{dtc_bin} failed (rc={proc.returncode}): {(proc.stderr or '').strip()}",
            }
        return proc.stdout, None

    try:
        return input_path.read_text(encoding="utf-8"), None
    except (OSError, UnicodeDecodeError) as exc:
        return None, {
            "status": STATUS_FAIL,
            "reason": FAIL_EXTRACTION_ERROR,
            "detail": f"Failed to read downstream DTS {input_path}: {exc}",
        }


def build_dts_gap_report(
    draft_dts_path: Path,
    downstream_nodes: List[DtsNode],
    extracted_summary: Dict[str, Any],
) -> Dict[str, Any]:
    """Generate a structured diff/gap report for ``UNVERIFIED`` markers in the draft DTS."""
    raw_lines = draft_dts_path.read_text(encoding="utf-8").splitlines()

    # Index candidate hints from downstream DTS
    res_mem_hints: Dict[str, str] = {}
    for node in downstream_nodes:
        lower_name = node.name.lower()
        if "reg" in node.properties:
            if "gpu" in lower_name or "zap" in lower_name:
                res_mem_hints["gpu_mem"] = f"{node.name}: reg = {node.properties['reg']}"
            elif "mpss" in lower_name or "modem" in lower_name:
                res_mem_hints["mpss_mem"] = f"{node.name}: reg = {node.properties['reg']}"
            elif "wcnss" in lower_name:
                res_mem_hints["wcnss_mem"] = f"{node.name}: reg = {node.properties['reg']}"

    markers: List[Dict[str, Any]] = []
    current_context = "/"
    node_hdr_re = re.compile(r"^\s*(?:[A-Za-z_]\w*\s*:\s*)?(&?[A-Za-z0-9_,.-]+(?:@[0-9a-fA-F,]+)?)\s*\{")

    for lineno, line in enumerate(raw_lines, start=1):
        m = node_hdr_re.match(line)
        if m:
            current_context = m.group(1)

        if "UNVERIFIED" not in line:
            continue

        candidate: Optional[str] = None
        low_line = line.lower()
        if "gpu" in low_line and "gpu_mem" in res_mem_hints:
            candidate = res_mem_hints["gpu_mem"]
        elif ("mpss" in low_line or "modem" in low_line) and "mpss_mem" in res_mem_hints:
            candidate = res_mem_hints["mpss_mem"]
        elif "wcnss" in low_line and "wcnss_mem" in res_mem_hints:
            candidate = res_mem_hints["wcnss_mem"]
        elif "data-lanes" in low_line and extracted_summary.get("dsi_lanes"):
            lanes = list(range(int(extracted_summary["dsi_lanes"])))
            candidate = f"data-lanes = <{' '.join(str(x) for x in lanes)}>;"
        elif "reset-gpios" in low_line and extracted_summary.get("reset_gpio"):
            candidate = f"reset-gpios = {extracted_summary['reset_gpio']};"

        markers.append(
            {
                "line": lineno,
                "context": current_context,
                "marker_text": line.strip(),
                "status": "CANDIDATE_FOUND" if candidate else "UNVERIFIED_REMAINING",
                "candidate": candidate,
            }
        )

    matched = sum(1 for item in markers if item["status"] == "CANDIDATE_FOUND")
    return {
        "draft_dts_path": str(draft_dts_path),
        "total_unverified_markers": len(markers),
        "matched_candidates_count": matched,
        "remaining_unverified_count": len(markers) - matched,
        "markers": markers,
    }


def extract_from_downstream_dts(
    input_path: Union[str, Path],
    *,
    output_manifest_path: Optional[Union[str, Path]] = None,
    base_manifest_path: Optional[Union[str, Path]] = None,
    draft_dts_path: Optional[Union[str, Path]] = None,
    panel_node_filter: Optional[str] = None,
    dtc_bin: str = "dtc",
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Extract downstream MDSS DSI panel parameters into a manifest and DTS gap report."""
    src_path = Path(input_path)
    base_path = Path(base_manifest_path) if base_manifest_path is not None else PANEL_MANIFEST_PATH
    dts_path = Path(draft_dts_path) if draft_dts_path is not None else DTS_DRAFT_PATH

    dts_text, load_err = _load_downstream_dts_text(src_path, dtc_bin=dtc_bin, runner=runner)
    if load_err is not None or dts_text is None:
        return load_err or {
            "status": STATUS_FAIL,
            "reason": FAIL_EXTRACTION_ERROR,
            "detail": "Unknown error loading downstream DTS",
        }

    source_sha256 = _sha256_file(src_path)
    extracted_at = _utc_iso()

    tree = parse_dts_tree(dts_text)
    all_nodes = _walk_nodes(tree)
    panel_node = _find_panel_node(all_nodes, panel_node_filter=panel_node_filter)
    if panel_node is None:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_EXTRACTION_ERROR,
            "detail": (
                f"No Qualcomm MDSS DSI panel node (qcom,mdss-dsi-*) found in {src_path}"
            ),
        }

    manifest = copy.deepcopy(json.loads(base_path.read_text(encoding="utf-8")))
    props = panel_node.properties
    extracted_sections: List[str] = []
    extracted_summary: Dict[str, Any] = {}

    # 1. Physical dimensions
    width_mm = _parse_u32_cell(props.get("qcom,mdss-pan-physical-width-dimension", ""))
    height_mm = _parse_u32_cell(props.get("qcom,mdss-pan-physical-height-dimension", ""))
    if width_mm and height_mm:
        manifest["physical"]["width_mm"] = width_mm
        manifest["physical"]["height_mm"] = height_mm
        manifest["physical"]["verified"] = True
        manifest["physical"]["note"] = "Extracted from downstream DTB."
        extracted_sections.append("physical")

    # 2. DSI configuration
    lane_count = sum(
        1
        for lane_idx in range(4)
        if f"qcom,mdss-dsi-lane-{lane_idx}-state" in props
    )
    if lane_count > 0:
        manifest["dsi"]["lanes"] = lane_count
        extracted_summary["dsi_lanes"] = lane_count
    bpp = _parse_u32_cell(props.get("qcom,mdss-dsi-bpp", ""))
    if bpp == 24:
        manifest["dsi"]["format"] = "MIPI_DSI_FMT_RGB888"
    elif bpp == 18:
        manifest["dsi"]["format"] = "MIPI_DSI_FMT_RGB666"
    elif bpp == 16:
        manifest["dsi"]["format"] = "MIPI_DSI_FMT_RGB565"

    mode_flags: List[str] = []
    panel_type = _parse_quoted_str(props.get("qcom,mdss-dsi-panel-type", ""))
    if panel_type == "dsi_video_mode":
        mode_flags.append("MIPI_DSI_MODE_VIDEO")
    traffic_mode = _parse_quoted_str(props.get("qcom,mdss-dsi-traffic-mode", ""))
    if traffic_mode == "burst_mode":
        mode_flags.append("MIPI_DSI_MODE_VIDEO_BURST")
    if "qcom,mdss-dsi-h-sync-pulse" in props:
        mode_flags.append("MIPI_DSI_MODE_VIDEO_HSE")
    if "qcom,mdss-dsi-eot-packet-disabled" in props:
        mode_flags.append("MIPI_DSI_MODE_NO_EOT_PACKET")
    if mode_flags:
        manifest["dsi"]["mode_flags"] = mode_flags
    if lane_count > 0 or bpp is not None or mode_flags:
        manifest["dsi"]["verified"] = True
        manifest["dsi"]["note"] = "Extracted from downstream DTB."
        extracted_sections.append("dsi")

    # 3. Timings
    timing_map = {
        "hactive": "qcom,mdss-dsi-panel-width",
        "vactive": "qcom,mdss-dsi-panel-height",
        "hfront_porch": "qcom,mdss-dsi-h-front-porch",
        "hsync_len": "qcom,mdss-dsi-h-pulse-width",
        "hback_porch": "qcom,mdss-dsi-h-back-porch",
        "vfront_porch": "qcom,mdss-dsi-v-front-porch",
        "vsync_len": "qcom,mdss-dsi-v-pulse-width",
        "vback_porch": "qcom,mdss-dsi-v-back-porch",
        "refresh_hz": "qcom,mdss-dsi-panel-framerate",
    }
    for key, dt_prop in timing_map.items():
        val = _parse_u32_cell(props.get(dt_prop, ""))
        if val is not None:
            manifest["timings"][key] = val

    clockrate_hz = _parse_u32_cell(props.get("qcom,mdss-dsi-panel-clockrate", ""))
    if clockrate_hz and clockrate_hz > 0:
        manifest["timings"]["clock_khz"] = max(1, clockrate_hz // 1000)
    else:
        # Derive pixel clock kHz only if all porch/active/refresh fields were extracted
        t = manifest["timings"]
        req_vals = [
            t.get("hactive"),
            t.get("hfront_porch"),
            t.get("hsync_len"),
            t.get("hback_porch"),
            t.get("vactive"),
            t.get("vfront_porch"),
            t.get("vsync_len"),
            t.get("vback_porch"),
            t.get("refresh_hz"),
        ]
        if all(isinstance(v, int) and v > 0 for v in req_vals):
            htotal = t["hactive"] + t["hfront_porch"] + t["hsync_len"] + t["hback_porch"]
            vtotal = t["vactive"] + t["vfront_porch"] + t["vsync_len"] + t["vback_porch"]
            manifest["timings"]["clock_khz"] = max(1, (htotal * vtotal * t["refresh_hz"]) // 1000)

    all_timings_present = all(
        isinstance(manifest["timings"].get(k), int) and manifest["timings"][k] > 0
        for k in (
            "hactive",
            "vactive",
            "hfront_porch",
            "hsync_len",
            "hback_porch",
            "vfront_porch",
            "vsync_len",
            "vback_porch",
            "clock_khz",
        )
    )
    if all_timings_present:
        manifest["timings"]["verified"] = True
        manifest["timings"]["note"] = "Extracted from downstream DTB."
        extracted_sections.append("timings")

    # 4. DCS init/off commands and reset sequence
    on_cmds = _parse_mdss_dcs_commands(props.get("qcom,mdss-dsi-on-command", ""))
    off_cmds = _parse_mdss_dcs_commands(props.get("qcom,mdss-dsi-off-command", ""))
    reset_seq = _parse_reset_sequence(props.get("qcom,mdss-dsi-reset-sequence", ""))
    if on_cmds:
        manifest["init_sequence_placeholders"]["on_commands"] = on_cmds
    if off_cmds:
        manifest["init_sequence_placeholders"]["off_commands"] = off_cmds
    if reset_seq:
        manifest["init_sequence_placeholders"]["reset_sequence"] = reset_seq
    if on_cmds and off_cmds:
        manifest["init_sequence_placeholders"]["verified"] = True
        manifest["init_sequence_placeholders"]["note"] = "Extracted from downstream DTB."
        extracted_sections.append("init_sequence_placeholders")

    # 5. GPIOs (optional if present on panel or controller node)
    reset_gpio = props.get("qcom,platform-reset-gpio") or props.get("reset-gpios")
    if reset_gpio:
        manifest["gpios"]["reset"]["placeholder"] = reset_gpio
        manifest["gpios"]["reset"]["verified"] = True
        extracted_summary["reset_gpio"] = reset_gpio
        extracted_sections.append("gpios.reset")
    bklt_gpio = props.get("qcom,platform-bklight-en-gpio") or props.get("enable-gpios")
    if bklt_gpio:
        manifest["gpios"]["backlight_enable"]["placeholder"] = bklt_gpio
        manifest["gpios"]["backlight_enable"]["verified"] = True
        extracted_sections.append("gpios.backlight_enable")

    # 6. Provenance & lifecycle promotion
    manifest["provenance"] = {
        "source_dtb_sha256": source_sha256,
        "extracted_at": extracted_at,
        "source_file": src_path.name,
        "panel_node": panel_node.name,
    }
    if all_timings_present and on_cmds and off_cmds:
        manifest["panel"]["verification_status"] = "VERIFIED_FROM_DOWNSTREAM_DTB"

    # Optionally write populated manifest to output path
    written_path: Optional[Path] = None
    validation_result: Optional[Dict[str, Any]] = None
    if output_manifest_path is not None:
        out_path = Path(output_manifest_path)
        if out_path.is_symlink():
            return {
                "status": STATUS_FAIL,
                "reason": FAIL_EXTRACTION_ERROR,
                "detail": f"Output manifest path must not be a symlink: {out_path}",
            }
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        written_path = out_path
        validation_result = validate_panel_manifest(out_path)

    gap_report = (
        build_dts_gap_report(dts_path, all_nodes, extracted_summary)
        if dts_path.is_file()
        else None
    )

    ok = validation_result["valid"] if validation_result is not None else True
    return {
        "status": STATUS_OK if ok else STATUS_FAIL,
        "reason": "EXTRACTION_COMPLETE" if ok else FAIL_EXTRACTION_ERROR,
        "source_path": str(src_path),
        "source_dtb_sha256": source_sha256,
        "extracted_at": extracted_at,
        "panel_node": panel_node.name,
        "extracted_sections": extracted_sections,
        "output_manifest_path": str(written_path) if written_path else None,
        "manifest_validation": validation_result,
        "manifest": manifest,
        "dts_gap_report": gap_report,
    }
