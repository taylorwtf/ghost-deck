"""Downstream Qualcomm MDSS DSI DTS parser for NT51021B panel extraction.

Parses decompiled Device Tree Source (``dtc -I fs -O dts /sys/firmware/devicetree/base``)
completely offline using Python 3 standard library only. Extracts verified
NT51021B timings, physical dimensions, DSI lane configuration, DCS init/off
command arrays, reset sequence, GPIOs, and regulator supplies without ever
fabricating missing values (ZERO-MOCK).
"""

from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from . import (
    FAIL_DTB_PARSE_ERROR,
    FILE_READ_MISSING,
    FILE_READ_OK,
    FILE_READ_UNSAFE_PATH,
    STATUS_FAIL,
    STATUS_OK,
    read_regular_file_text_with_status,
)

DEFAULT_MAX_DTS_BYTES = 16 * 1024 * 1024  # 16 MiB bounded ceiling for full downstream DTS

_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_NODE_HEADER_RE = re.compile(
    r"(?:^|[\n;{}])\s*(?:(?P<label>[A-Za-z0-9_]+)\s*:\s*)?(?P<name>[A-Za-z0-9_,@.\-+]+)\s*\{"
)
_PROP_STMT_RE = re.compile(
    r"^\s*(?P<key>[A-Za-z0-9_,#.\-+]+)(?:\s*=\s*(?P<val>.+?))?\s*$",
    re.DOTALL,
)
_INT_TOKEN_RE = re.compile(r"0x[0-9a-fA-F]+|\d+")
_HEX_BYTE_RE = re.compile(r"\b[0-9a-fA-F]{2}\b")
_QUOTED_STR_RE = re.compile(r'"([^"]*)"')


def _utc_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _strip_comments(text: str) -> str:
    return _LINE_COMMENT_RE.sub("", _BLOCK_COMMENT_RE.sub("", text))


def _find_matching_brace(text: str, open_idx: int) -> int:
    """Return index of '}' matching '{' at ``open_idx``, or -1 if unbalanced."""
    depth = 0
    in_string = False
    escaped = False
    for idx in range(open_idx, len(text)):
        ch = text[idx]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return idx
    return -1


def _extract_named_nodes(stripped: str) -> List[Tuple[str, str]]:
    """Return ``[(node_name, body_text), ...]`` for all nodes in stripped DTS."""
    nodes: List[Tuple[str, str]] = []
    for match in _NODE_HEADER_RE.finditer(stripped):
        name = match.group("name").strip()
        open_idx = match.end() - 1
        close_idx = _find_matching_brace(stripped, open_idx)
        if close_idx != -1:
            nodes.append((name, stripped[open_idx + 1 : close_idx]))
    return nodes


def _strip_child_blocks(body: str) -> str:
    """Remove nested child node ``{ ... };`` blocks to isolate direct properties."""
    out: List[str] = []
    depth = 0
    in_string = False
    escaped = False
    for ch in body:
        if in_string:
            if depth == 0:
                out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            if depth == 0:
                out.append(ch)
        elif ch == "{":
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0:
                    out.append(";")
        elif depth == 0:
            out.append(ch)
    return "".join(out)


def _split_statements(flat: str) -> List[str]:
    """Split a flattened DTS node body on ';' outside double-quoted strings."""
    stmts: List[str] = []
    cur: List[str] = []
    in_string = False
    escaped = False
    for ch in flat:
        if in_string:
            cur.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            cur.append(ch)
        elif ch == ";":
            stmt = "".join(cur).strip()
            if stmt:
                stmts.append(stmt)
            cur = []
        else:
            cur.append(ch)
    return stmts


def _parse_direct_properties(body: str) -> Dict[str, Optional[str]]:
    """Parse direct ``key = value;`` and boolean ``key;`` properties in a DTS node body."""
    flat = _strip_child_blocks(body)
    props: Dict[str, Optional[str]] = {}
    for stmt in _split_statements(flat):
        match = _PROP_STMT_RE.match(stmt)
        if not match:
            continue
        key = match.group("key").strip()
        val = match.group("val")
        props[key] = val.strip() if val is not None else ""
    return props


def _parse_cell_ints(raw: Optional[str]) -> List[int]:
    """Parse integer values from DTS cell arrays like ``<1920>`` or ``<0x01 0x0a>``."""
    if not raw:
        return []
    angles = re.findall(r"<([^>]+)>", raw)
    target = " ".join(angles) if angles else raw
    result: List[int] = []
    for tok in _INT_TOKEN_RE.findall(target):
        try:
            result.append(int(tok, 0))
        except ValueError:
            continue
    return result


def _parse_first_int(raw: Optional[str]) -> Optional[int]:
    vals = _parse_cell_ints(raw)
    return vals[0] if vals else None


def _parse_string_prop(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    matches = _QUOTED_STR_RE.findall(raw)
    if not matches:
        return None
    return ", ".join(m for m in matches if m)


def _parse_dcs_byte_stream(raw: Optional[str]) -> List[str]:
    """Parse Qualcomm ``qcom,mdss-dsi-on-command`` / ``off-command`` byte array.

    Qualcomm MDSS DSI command streams are encoded as ``[ type last vc ack wait dlen_hi dlen_lo payload... ]``.
    Returns formatted hex packet strings (one per DCS packet when header lengths match,
    or a single normalized hex byte string if raw bytes do not conform to MDSS framing).
    """
    if not raw:
        return []
    brackets = re.findall(r"\[([^\]]+)\]", raw)
    target = " ".join(brackets) if brackets else raw
    hex_bytes = [b.lower() for b in _HEX_BYTE_RE.findall(target)]
    if not hex_bytes:
        return []

    packets: List[str] = []
    idx = 0
    total = len(hex_bytes)
    while idx + 7 <= total:
        dlen = (int(hex_bytes[idx + 5], 16) << 8) | int(hex_bytes[idx + 6], 16)
        pkt_end = idx + 7 + dlen
        if pkt_end > total:
            # Fallback to raw flat hex string when framing doesn't match cleanly
            return [" ".join(f"0x{b}" for b in hex_bytes)]
        pkt = hex_bytes[idx:pkt_end]
        packets.append(" ".join(f"0x{b}" for b in pkt))
        idx = pkt_end

    if idx != total:
        return [" ".join(f"0x{b}" for b in hex_bytes)]
    return packets


def _parse_reset_sequence(raw: Optional[str]) -> List[str]:
    """Parse ``qcom,mdss-dsi-reset-sequence = <1 10>, <0 10>, <1 20>;`` into ``['1 10', ...]``."""
    if not raw:
        return []
    groups = re.findall(r"<([^>]+)>", raw)
    if groups:
        out: List[str] = []
        for grp in groups:
            vals = [str(int(tok, 0)) for tok in _INT_TOKEN_RE.findall(grp)]
            if vals:
                out.append(" ".join(vals))
        if out:
            return out
    flat_ints = _parse_cell_ints(raw)
    if len(flat_ints) >= 2 and len(flat_ints) % 2 == 0:
        return [f"{flat_ints[i]} {flat_ints[i + 1]}" for i in range(0, len(flat_ints), 2)]
    return [str(v) for v in flat_ints]


def _select_panel_node(nodes: List[Tuple[str, str]]) -> Tuple[Optional[str], Optional[str]]:
    """Select the best matching NT51021B or MDSS DSI panel node from DTS nodes."""
    best_score = -1
    best_node: Tuple[Optional[str], Optional[str]] = (None, None)

    for name, body in nodes:
        low_name = name.lower()
        low_direct = _strip_child_blocks(body).lower()
        score = 0
        if "nt51021b" in low_name or "nt51021b" in low_direct:
            score += 100
        if "mdss_dsi" in low_name or "qcom,mdss-dsi-panel-width" in low_direct:
            score += 50
        if "qcom,mdss-dsi-on-command" in low_direct:
            score += 30
        if "qcom,mdss-dsi-h-front-porch" in low_direct:
            score += 20
        if score > best_score and score >= 50:
            best_score = score
            best_node = (name, body)

    return best_node


def _extract_dsi_gpios_and_regulators(
    panel_props: Dict[str, Optional[str]],
    nodes: List[Tuple[str, str]],
) -> Tuple[Dict[str, Optional[str]], List[Dict[str, Any]]]:
    """Extract panel reset/backlight/vsp/vsn GPIOs and regulator supplies from DTS nodes."""
    # Gather properties from both panel node and DSI controller / regulator nodes
    combined_props: Dict[str, Optional[str]] = dict(panel_props)
    regulators: List[Dict[str, Any]] = []
    seen_regs: set[str] = set()

    for name, body in nodes:
        low_name = name.lower()
        if (
            "mdss_dsi" in low_name
            or "panel" in low_name
            or "regulator-lcd" in low_name
            or "lcd_vsp" in low_name
            or "lcd_vsn" in low_name
        ):
            props = _parse_direct_properties(body)
            for k, v in props.items():
                if k not in combined_props:
                    combined_props[k] = v
                if k.endswith("-supply") and v:
                    reg_name = k[: -len("-supply")]
                    if reg_name not in seen_regs:
                        seen_regs.add(reg_name)
                        regulators.append(
                            {
                                "name": reg_name,
                                "property": k,
                                "raw": v,
                            }
                        )
            if "qcom,supply-name" in props:
                sname = _parse_string_prop(props.get("qcom,supply-name"))
                if sname and sname not in seen_regs:
                    seen_regs.add(sname)
                    regulators.append(
                        {
                            "name": sname,
                            "min_voltage_uv": _parse_first_int(props.get("qcom,supply-min-voltage")),
                            "max_voltage_uv": _parse_first_int(props.get("qcom,supply-max-voltage")),
                        }
                    )

    def _first_prop(*keys: str) -> Optional[str]:
        for key in keys:
            val = combined_props.get(key)
            if val is not None and val.strip():
                return val.strip()
        return None

    gpios: Dict[str, Optional[str]] = {
        "reset": _first_prop("qcom,platform-reset-gpio", "reset-gpios"),
        "backlight_enable": _first_prop(
            "qcom,platform-bklight-en-gpio",
            "qcom,platform-bklight-enable-gpio",
            "enable-gpios",
        ),
        "vsp_enable": _first_prop(
            "qcom,platform-vsp-gpio",
            "qcom,platform-enable-gpio",
            "vsp-enable-gpios",
        ),
        "vsn_enable": _first_prop(
            "qcom,platform-vsn-gpio",
            "vsn-enable-gpios",
        ),
        "te": _first_prop("qcom,platform-te-gpio", "te-gpios"),
    }
    return gpios, regulators


def parse_downstream_dts(dts_text: str) -> Dict[str, Any]:
    """Parse decompiled downstream DTS text to extract NT51021B panel parameters.

    Follows ZERO-MOCK strictly: any property absent from the DTS is returned as
    ``None`` or ``[]`` and recorded in ``missing_fields``.
    """
    if not dts_text or not dts_text.strip():
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_DTB_PARSE_ERROR,
            "panel_found": False,
            "panel_node": None,
            "complete": False,
            "missing_fields": ["panel_node"],
            "detail": "Empty DTS content",
        }

    stripped = _strip_comments(dts_text)
    nodes = _extract_named_nodes(stripped)
    node_name, node_body = _select_panel_node(nodes)
    if node_name is None or node_body is None:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_DTB_PARSE_ERROR,
            "panel_found": False,
            "panel_node": None,
            "complete": False,
            "missing_fields": ["panel_node"],
            "detail": "No Qualcomm MDSS DSI / NT51021B panel node found in DTS",
        }

    props = _parse_direct_properties(node_body)
    panel_name = _parse_string_prop(props.get("qcom,mdss-dsi-panel-name")) or node_name
    compatible = _parse_string_prop(props.get("compatible"))

    # Physical dimensions
    width_mm = _parse_first_int(props.get("qcom,mdss-pan-physical-width-dimension"))
    height_mm = _parse_first_int(props.get("qcom,mdss-pan-physical-height-dimension"))

    # Timings
    hactive = _parse_first_int(props.get("qcom,mdss-dsi-panel-width"))
    vactive = _parse_first_int(props.get("qcom,mdss-dsi-panel-height"))
    hfront_porch = _parse_first_int(props.get("qcom,mdss-dsi-h-front-porch"))
    hsync_len = _parse_first_int(props.get("qcom,mdss-dsi-h-pulse-width"))
    hback_porch = _parse_first_int(props.get("qcom,mdss-dsi-h-back-porch"))
    vfront_porch = _parse_first_int(props.get("qcom,mdss-dsi-v-front-porch"))
    vsync_len = _parse_first_int(props.get("qcom,mdss-dsi-v-pulse-width"))
    vback_porch = _parse_first_int(props.get("qcom,mdss-dsi-v-back-porch"))
    refresh_hz = _parse_first_int(props.get("qcom,mdss-dsi-panel-framerate"))

    clockrate_hz = _parse_first_int(props.get("qcom,mdss-dsi-panel-clockrate"))
    clock_khz: Optional[int] = None
    if clockrate_hz is not None and clockrate_hz > 0:
        clock_khz = clockrate_hz // 1000 if clockrate_hz >= 1_000_000 else clockrate_hz
    elif all(
        v is not None and v > 0
        for v in (
            hactive,
            hfront_porch,
            hsync_len,
            hback_porch,
            vactive,
            vfront_porch,
            vsync_len,
            vback_porch,
            refresh_hz,
        )
    ):
        htotal = int(hactive) + int(hfront_porch) + int(hsync_len) + int(hback_porch)  # type: ignore[arg-type]
        vtotal = int(vactive) + int(vfront_porch) + int(vsync_len) + int(vback_porch)  # type: ignore[arg-type]
        clock_khz = (htotal * vtotal * int(refresh_hz)) // 1000  # type: ignore[arg-type]

    # DSI configuration
    lane_keys = (
        "qcom,mdss-dsi-lane-0-state",
        "qcom,mdss-dsi-lane-1-state",
        "qcom,mdss-dsi-lane-2-state",
        "qcom,mdss-dsi-lane-3-state",
    )
    lanes = sum(1 for k in lane_keys if k in props) or None
    bpp = _parse_first_int(props.get("qcom,mdss-dsi-bpp"))
    panel_type = _parse_string_prop(props.get("qcom,mdss-dsi-panel-type"))
    traffic_mode = _parse_string_prop(props.get("qcom,mdss-dsi-traffic-mode"))

    # DCS init/off commands & reset sequence
    on_commands = _parse_dcs_byte_stream(props.get("qcom,mdss-dsi-on-command"))
    off_commands = _parse_dcs_byte_stream(props.get("qcom,mdss-dsi-off-command"))
    reset_sequence = _parse_reset_sequence(props.get("qcom,mdss-dsi-reset-sequence"))

    # GPIOs & regulators
    gpios, regulators = _extract_dsi_gpios_and_regulators(props, nodes)

    timings: Dict[str, Optional[int]] = {
        "hactive": hactive,
        "vactive": vactive,
        "hfront_porch": hfront_porch,
        "hsync_len": hsync_len,
        "hback_porch": hback_porch,
        "vfront_porch": vfront_porch,
        "vsync_len": vsync_len,
        "vback_porch": vback_porch,
        "clock_khz": clock_khz,
        "refresh_hz": refresh_hz,
    }

    missing_fields: List[str] = []
    for key in (
        "hactive",
        "vactive",
        "hfront_porch",
        "hsync_len",
        "hback_porch",
        "vfront_porch",
        "vsync_len",
        "vback_porch",
        "clock_khz",
    ):
        if timings[key] is None:
            missing_fields.append(f"timings.{key}")
    if not on_commands:
        missing_fields.append("init_sequence.on_commands")
    if not off_commands:
        missing_fields.append("init_sequence.off_commands")
    if not reset_sequence:
        missing_fields.append("init_sequence.reset_sequence")
    if gpios["reset"] is None:
        missing_fields.append("gpios.reset")

    complete = len(missing_fields) == 0
    return {
        "status": STATUS_OK,
        "reason": "OK" if complete else "PARTIAL_EXTRACTION",
        "panel_found": True,
        "panel_node": node_name,
        "panel_name": panel_name,
        "compatible": compatible,
        "complete": complete,
        "missing_fields": missing_fields,
        "physical": {
            "width_mm": width_mm,
            "height_mm": height_mm,
        },
        "dsi": {
            "lanes": lanes,
            "bpp": bpp,
            "panel_type": panel_type,
            "traffic_mode": traffic_mode,
        },
        "timings": timings,
        "init_sequence": {
            "on_commands": on_commands,
            "off_commands": off_commands,
            "reset_sequence": reset_sequence,
        },
        "gpios": gpios,
        "regulators": regulators,
        "detail": (
            f"Extracted NT51021B panel properties from node '{node_name}'"
            if complete
            else f"Partially extracted panel node '{node_name}'; missing: {', '.join(missing_fields)}"
        ),
    }


def parse_downstream_dts_file(
    dts_path: Union[str, Path],
    *,
    device_model: str = "Lenovo Tab 4 10 Plus (TB-X704V)",
    max_bytes: int = DEFAULT_MAX_DTS_BYTES,
) -> Dict[str, Any]:
    """Read a regular, non-symlink DTS dump file safely and parse NT51021B properties."""
    path = Path(dts_path)
    read_res = read_regular_file_text_with_status(path, max_bytes=max_bytes)
    if read_res.status == FILE_READ_MISSING:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_DTB_PARSE_ERROR,
            "panel_found": False,
            "complete": False,
            "path": str(path),
            "missing_fields": ["dts_file"],
            "detail": f"Downstream DTS file missing: {path}",
        }
    if read_res.status == FILE_READ_UNSAFE_PATH:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_DTB_PARSE_ERROR,
            "panel_found": False,
            "complete": False,
            "path": str(path),
            "missing_fields": ["dts_file"],
            "detail": f"Unsafe DTS file path: {read_res.reason}",
        }
    if read_res.status != FILE_READ_OK or read_res.text is None:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_DTB_PARSE_ERROR,
            "panel_found": False,
            "complete": False,
            "path": str(path),
            "missing_fields": ["dts_file"],
            "detail": f"Unable to read downstream DTS file {path}: {read_res.reason}",
        }

    sha256_hex = hashlib.sha256(read_res.text.encode("utf-8")).hexdigest().lower()
    parsed = parse_downstream_dts(read_res.text)
    parsed["path"] = str(path)
    parsed["extraction_provenance"] = {
        "source_dtb_sha256": sha256_hex,
        "extracted_at_utc": _utc_iso(),
        "device_model": device_model,
    }
    return parsed
