"""Offline downstream DTS ingester for TB-X704V NT51021B panel bringup.

Parses a ``dtc -I fs -O dts`` dump of the live downstream device tree
(``/sys/firmware/devicetree/base``) completely offline using Python 3 stdlib
only. Extracts ``qcom,mdss_dsi_*`` panel porch timings, pixel clock, physical
dimensions, ``qcom,mdss-dsi-on-command`` / ``qcom,mdss-dsi-off-command`` DCS
arrays, ``qcom,mdss-dsi-reset-sequence``, and reset/backlight/regulator GPIOs.

Guardrails:
- ZERO-MOCK: Missing properties stay ``null`` / empty and ``UNVERIFIED``
  instead of being guessed or fabricated.
- PROVENANCE-STAMPED: Records the input DTS SHA-256, byte size, and matched
  node paths in ``extraction_provenance``.
- NO SYMLINKS: Refuses symlinked input or output files.
- OFFLINE-FIRST: Python 3 standard library only; zero network or subprocess calls.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from . import (
    FAIL_DTS_INGEST,
    FAIL_UNSAFE_INPUT_PATH,
    PANEL_MANIFEST_PATH,
    STANDBY_DTS_DUMP_MISSING,
    STATUS_FAIL,
    STATUS_OK,
    STATUS_STANDBY,
)

_HASH_CHUNK_BYTES = 65536
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_HEX_BYTE_RE = re.compile(r"\b[0-9a-fA-F]{2}\b")
_INT_TOKEN_RE = re.compile(r"0x[0-9a-fA-F]+|\d+")

# Mapping of downstream qcom,mdss-dsi-* timing properties to manifest timing keys.
TIMING_PROPERTY_MAP: Dict[str, Tuple[str, ...]] = {
    "hactive": ("qcom,mdss-dsi-panel-width",),
    "vactive": ("qcom,mdss-dsi-panel-height",),
    "hfront_porch": ("qcom,mdss-dsi-h-front-porch", "qcom,mdss-dsi-panel-h-front-porch"),
    "hsync_len": (
        "qcom,mdss-dsi-h-pulse-width",
        "qcom,mdss-dsi-h-sync-pulse",
        "qcom,mdss-dsi-panel-h-pulse-width",
    ),
    "hback_porch": ("qcom,mdss-dsi-h-back-porch", "qcom,mdss-dsi-panel-h-back-porch"),
    "vfront_porch": ("qcom,mdss-dsi-v-front-porch", "qcom,mdss-dsi-panel-v-front-porch"),
    "vsync_len": (
        "qcom,mdss-dsi-v-pulse-width",
        "qcom,mdss-dsi-v-sync-pulse",
        "qcom,mdss-dsi-panel-v-pulse-width",
    ),
    "vback_porch": ("qcom,mdss-dsi-v-back-porch", "qcom,mdss-dsi-panel-v-back-porch"),
    "clock_khz": ("qcom,mdss-dsi-panel-clockrate",),
    "refresh_hz": ("qcom,mdss-dsi-panel-framerate",),
}

REQUIRED_TIMING_KEYS: Tuple[str, ...] = (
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

PHYSICAL_PROPERTY_MAP: Dict[str, Tuple[str, ...]] = {
    "width_mm": ("qcom,mdss-pan-physical-width-dimension",),
    "height_mm": ("qcom,mdss-pan-physical-height-dimension",),
}

GPIO_PROPERTY_MAP: Dict[str, Tuple[str, ...]] = {
    "reset": ("qcom,platform-reset-gpio", "reset-gpios", "qcom,mdss-dsi-reset-gpio"),
    "backlight_enable": (
        "qcom,platform-bklight-en-gpio",
        "qcom,platform-bklight-enable-gpio",
        "enable-gpios",
    ),
    "vsp_enable": (
        "qcom,platform-vsp-gpio",
        "qcom,vsp-en-gpio",
        "vsp-en-gpio",
        "qcom,lab-en-gpio",
        "qcom,platform-enable-gpio",
    ),
    "vsn_enable": (
        "qcom,platform-vsn-gpio",
        "qcom,vsn-en-gpio",
        "vsn-en-gpio",
        "qcom,ibb-en-gpio",
    ),
    "te": ("qcom,platform-te-gpio", "te-gpios"),
}


def _strip_comments(text: str) -> str:
    return _LINE_COMMENT_RE.sub("", _BLOCK_COMMENT_RE.sub("", text))


def _compute_sha256_and_size(path: Path) -> Tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_HASH_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest().lower(), size


def _parse_int_cells(raw_value: str) -> List[int]:
    """Extract integer cell values from DTS ``<...>`` cells (hex or decimal)."""
    groups = re.findall(r"<([^>]*)>", raw_value)
    if not groups:
        return []
    values: List[int] = []
    for grp in groups:
        for tok in _INT_TOKEN_RE.findall(grp):
            values.append(int(tok, 0))
    return values


def _parse_hex_byte_array(raw_value: str) -> List[int]:
    """Extract hex byte values from DTS ``[aa bb cc ...]`` byte-string syntax."""
    groups = re.findall(r"\[([^\]]*)\]", raw_value)
    if not groups:
        return []
    out: List[int] = []
    for grp in groups:
        for tok in _HEX_BYTE_RE.findall(grp):
            out.append(int(tok, 16))
    return out


def decode_mdss_dsi_commands(raw_bytes: Sequence[int]) -> Dict[str, Any]:
    """Decode Qualcomm MDSS 7-byte-header DSI command stream into structured packets.

    Each MDSS DSI packet uses the layout:
    ``[dtype, last, vc, ack, wait_ms, dlen_hi, dlen_lo, payload_0, ..., payload_{dlen-1}]``.
    If framing does not align cleanly, preserves ``raw_bytes`` and sets
    ``framing_complete=False`` instead of discarding data.
    """
    data = [int(b) & 0xFF for b in raw_bytes]
    packets: List[Dict[str, Any]] = []
    idx = 0
    framing_complete = True

    while idx < len(data):
        if idx + 7 > len(data):
            framing_complete = False
            break
        dtype = data[idx]
        last = data[idx + 1]
        vc = data[idx + 2]
        ack = data[idx + 3]
        wait_ms = data[idx + 4]
        dlen = (data[idx + 5] << 8) | data[idx + 6]
        payload_start = idx + 7
        payload_end = payload_start + dlen
        if payload_end > len(data):
            framing_complete = False
            break
        payload = data[payload_start:payload_end]
        packets.append(
            {
                "dtype": f"0x{dtype:02x}",
                "last": bool(last),
                "vc": vc,
                "ack": bool(ack),
                "wait_ms": wait_ms,
                "payload_len": dlen,
                "payload": [f"0x{b:02x}" for b in payload],
            }
        )
        idx = payload_end

    return {
        "packet_count": len(packets),
        "raw_byte_count": len(data),
        "framing_complete": framing_complete and len(data) > 0,
        "packets": packets,
        "raw_bytes": [f"0x{b:02x}" for b in data],
    }


def _parse_gpio_spec(
    raw_value: str,
    phandle_map: Mapping[int, str],
) -> Optional[Dict[str, Any]]:
    """Parse a DTS GPIO specifier from symbolic or numeric phandle cells.

    Handles both symbolic (``<&tlmm 61 0>``, ``<&tlmm 61 GPIO_ACTIVE_LOW>``)
    and ``dtc -I fs -O dts`` numeric phandle forms (``<0x3f 0x3d 0x0>``).
    """
    match = re.search(r"<([^>]+)>", raw_value)
    if not match:
        return None
    tokens = match.group(1).strip().split()
    if len(tokens) < 2:
        return None

    controller_tok = tokens[0]
    pin_tok = tokens[1]
    flags_tok = tokens[2] if len(tokens) >= 3 else None

    controller: str
    controller_phandle: Optional[int] = None
    if controller_tok.startswith("&"):
        controller = controller_tok[1:]
    else:
        try:
            controller_phandle = int(controller_tok, 0)
            controller = phandle_map.get(controller_phandle, f"phandle(0x{controller_phandle:x})")
        except ValueError:
            controller = controller_tok

    try:
        pin = int(pin_tok, 0)
    except ValueError:
        return None

    flags_int: Optional[int] = None
    flags_label: Optional[str] = None
    if flags_tok is not None:
        try:
            flags_int = int(flags_tok, 0)
            flags_label = "GPIO_ACTIVE_LOW" if (flags_int & 1) else "GPIO_ACTIVE_HIGH"
        except ValueError:
            flags_label = flags_tok
            if "ACTIVE_LOW" in flags_tok.upper():
                flags_int = 1
            elif "ACTIVE_HIGH" in flags_tok.upper():
                flags_int = 0

    result: Dict[str, Any] = {
        "controller": controller,
        "pin": pin,
        "flags": flags_int,
        "flags_label": flags_label,
        "raw": raw_value.strip(),
    }
    if controller_phandle is not None:
        result["controller_phandle"] = f"0x{controller_phandle:x}"
    return result


class _DtsNode:
    """Lightweight representation of a parsed DTS node."""

    def __init__(self, name: str, path: str, label: Optional[str] = None) -> None:
        self.name = name
        self.path = path
        self.label = label
        self.properties: Dict[str, str] = {}
        self.children: List[_DtsNode] = []


def _parse_dts_tree(text: str) -> List[_DtsNode]:
    """Parse DTS text into a flat list of nodes with their properties and paths.

    Handles standard ``dtc -I fs -O dts`` output including nested nodes,
    labels (``label: node@addr { ... };``), multi-line byte arrays ``[...]``,
    and multi-line cell arrays ``<...>``.
    """
    stripped = _strip_comments(text)
    nodes: List[_DtsNode] = []
    n = len(stripped)

    def _parse_block(start: int, parent: Optional[_DtsNode]) -> int:
        i = start
        buf_chars: List[str] = []
        in_string = False

        while i < n:
            ch = stripped[i]
            if in_string:
                buf_chars.append(ch)
                if ch == "\\" and i + 1 < n:
                    i += 1
                    buf_chars.append(stripped[i])
                elif ch == '"':
                    in_string = False
                i += 1
                continue

            if ch == '"':
                in_string = True
                buf_chars.append(ch)
                i += 1
                continue

            if ch == "{":
                header = "".join(buf_chars).strip()
                buf_chars.clear()
                # Ignore preprocessor directives or /dts-v1/ prefixes stuck in header
                lines = [ln.strip() for ln in header.splitlines() if ln.strip() and not ln.strip().startswith("#")]
                header_clean = lines[-1] if lines else ""

                label: Optional[str] = None
                node_name = header_clean
                if ":" in header_clean and not header_clean.startswith("/"):
                    parts = header_clean.split(":", 1)
                    label = parts[0].strip()
                    node_name = parts[1].strip()

                if node_name == "/":
                    node_path = "/"
                elif parent is None or parent.path == "/":
                    node_path = f"/{node_name}"
                else:
                    node_path = f"{parent.path}/{node_name}"

                node = _DtsNode(name=node_name, path=node_path, label=label)
                nodes.append(node)
                if parent is not None:
                    parent.children.append(node)
                i = _parse_block(i + 1, node)
                continue

            if ch == "}":
                buf_chars.clear()
                # Advance past closing '}' and optional trailing ';'
                i += 1
                while i < n and stripped[i] in " \t\r\n":
                    i += 1
                if i < n and stripped[i] == ";":
                    i += 1
                return i

            if ch == ";":
                stmt = "".join(buf_chars).strip()
                buf_chars.clear()
                if stmt and parent is not None:
                    # Drop leading preprocessor lines if any
                    stmt_lines = [
                        ln for ln in stmt.splitlines() if not ln.lstrip().startswith("#")
                    ]
                    stmt_clean = "\n".join(stmt_lines).strip()
                    if stmt_clean and not stmt_clean.startswith("/"):
                        if "=" in stmt_clean:
                            prop_name, prop_val = stmt_clean.split("=", 1)
                            parent.properties[prop_name.strip()] = prop_val.strip()
                        else:
                            # Boolean DTS property (presence = true)
                            parent.properties[stmt_clean] = ""
                i += 1
                continue

            buf_chars.append(ch)
            i += 1

        return i

    _parse_block(0, None)
    return nodes


def _build_phandle_map(nodes: Sequence[_DtsNode]) -> Dict[int, str]:
    phandle_map: Dict[int, str] = {}
    for node in nodes:
        for key in ("phandle", "linux,phandle"):
            if key in node.properties:
                cells = _parse_int_cells(node.properties[key])
                if cells:
                    phandle_map[cells[0]] = node.label or node.name
    return phandle_map


def _is_mdss_dsi_node(node: _DtsNode) -> bool:
    low_name = node.name.lower()
    low_path = node.path.lower()
    if "mdss_dsi" in low_name or "mdss-dsi" in low_name:
        return True
    if "qcom,mdss_dsi" in low_path:
        return True
    return any(k.startswith("qcom,mdss-dsi-") for k in node.properties)


def _select_panel_node(mdss_nodes: Sequence[_DtsNode]) -> Optional[_DtsNode]:
    """Select the primary NT51021B panel node among matched MDSS DSI nodes."""
    panel_candidates: List[Tuple[int, _DtsNode]] = []
    for node in mdss_nodes:
        score = 0
        low_name = node.name.lower()
        panel_name = node.properties.get("qcom,mdss-dsi-panel-name", "").lower()
        if "nt51021b" in low_name or "nt51021b" in panel_name:
            score += 100
        if "qcom,mdss-dsi-on-command" in node.properties:
            score += 20
        if "qcom,mdss-dsi-panel-width" in node.properties:
            score += 10
        if "qcom,mdss-dsi-h-front-porch" in node.properties:
            score += 10
        if score > 0:
            panel_candidates.append((score, node))

    if not panel_candidates:
        return mdss_nodes[0] if mdss_nodes else None
    panel_candidates.sort(key=lambda item: item[0], reverse=True)
    return panel_candidates[0][1]


def _extract_first_int_prop(
    nodes: Sequence[_DtsNode],
    prop_names: Sequence[str],
) -> Optional[Tuple[int, str, str]]:
    for node in nodes:
        for prop in prop_names:
            if prop in node.properties:
                cells = _parse_int_cells(node.properties[prop])
                if cells:
                    return cells[0], prop, node.path
    return None


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing to overwrite symlink output path: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".dtb_ingest_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def ingest_downstream_dts(
    dts_dump_path: Optional[Union[str, Path]] = None,
    *,
    panel_manifest_path: Optional[Union[str, Path]] = None,
    output_path: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """Parse a downstream ``dtc``-dumped DTS file and produce a provenance-stamped manifest/patch.

    Returns a structured dictionary with ``status``, ``reason``, ``extraction_provenance``,
    ``extracted_patch``, ``updated_manifest``, ``verified_fields``, and ``unverified_fields``.
    Missing properties remain ``null``/empty and ``UNVERIFIED`` (ZERO-MOCK).
    """
    if dts_dump_path is None or not str(dts_dump_path).strip():
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_DTS_DUMP_MISSING,
            "complete": False,
            "extraction_provenance": None,
            "extracted_patch": None,
            "updated_manifest": None,
            "verified_fields": [],
            "unverified_fields": [],
            "detail": (
                "No downstream DTS dump provided (ZERO-MOCK). Capture "
                "/sys/firmware/devicetree/base via dtc during a maintenance window "
                "and pass --dts-dump <path>."
            ),
        }

    src_path = Path(dts_dump_path)
    if src_path.is_symlink():
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_UNSAFE_INPUT_PATH,
            "complete": False,
            "detail": f"Refusing symlinked DTS dump path: {src_path}",
        }
    if not src_path.is_file():
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_DTS_DUMP_MISSING,
            "complete": False,
            "detail": f"Downstream DTS dump file not found: {src_path}",
        }

    base_manifest_path = Path(panel_manifest_path) if panel_manifest_path is not None else PANEL_MANIFEST_PATH
    if base_manifest_path.is_symlink():
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_UNSAFE_INPUT_PATH,
            "complete": False,
            "detail": f"Refusing symlinked panel manifest path: {base_manifest_path}",
        }
    if not base_manifest_path.is_file():
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_DTS_INGEST,
            "complete": False,
            "detail": f"Base panel manifest file not found: {base_manifest_path}",
        }

    try:
        base_manifest = json.loads(base_manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_DTS_INGEST,
            "complete": False,
            "detail": f"Failed to load base panel manifest: {exc}",
        }

    source_sha256, source_size = _compute_sha256_and_size(src_path)
    raw_text = src_path.read_text(encoding="utf-8", errors="replace")

    all_nodes = _parse_dts_tree(raw_text)
    phandle_map = _build_phandle_map(all_nodes)
    mdss_nodes = [node for node in all_nodes if _is_mdss_dsi_node(node)]

    if not mdss_nodes:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_DTS_INGEST,
            "complete": False,
            "extraction_provenance": {
                "source_file": str(src_path),
                "source_sha256": source_sha256,
                "source_size_bytes": source_size,
                "matched_nodes": [],
                "primary_panel_node": None,
            },
            "detail": (
                "No qcom,mdss_dsi_* nodes or qcom,mdss-dsi-* properties found in DTS dump."
            ),
        }

    panel_node = _select_panel_node(mdss_nodes)
    # Search order: primary panel node first, then remaining mdss_dsi nodes (e.g. ctrl0 for GPIOs)
    ordered_nodes: List[_DtsNode] = []
    if panel_node is not None:
        ordered_nodes.append(panel_node)
    for node in mdss_nodes:
        if node is not panel_node:
            ordered_nodes.append(node)

    panel_only = [panel_node] if panel_node is not None else ordered_nodes

    verified_fields: List[str] = []
    unverified_fields: List[str] = []

    # 1. Extract timings
    extracted_timings: Dict[str, Any] = {}
    timing_sources: Dict[str, Dict[str, str]] = {}
    for key, prop_names in TIMING_PROPERTY_MAP.items():
        found = _extract_first_int_prop(panel_only, prop_names)
        if found is None:
            extracted_timings[key] = None
            if key in REQUIRED_TIMING_KEYS:
                unverified_fields.append(f"timings.{key}")
            continue

        raw_val, prop_used, node_path = found
        if key == "clock_khz" and raw_val >= 1_000_000:
            extracted_timings["clock_khz"] = round(raw_val / 1000)
            extracted_timings["clockrate_hz"] = raw_val
        else:
            extracted_timings[key] = raw_val
        timing_sources[key] = {"property": prop_used, "node": node_path}
        verified_fields.append(f"timings.{key}")

    timings_verified = all(extracted_timings.get(k) is not None for k in REQUIRED_TIMING_KEYS)

    # 2. Extract physical dimensions
    extracted_physical: Dict[str, Any] = {}
    for key, prop_names in PHYSICAL_PROPERTY_MAP.items():
        found = _extract_first_int_prop(panel_only, prop_names)
        if found is None:
            extracted_physical[key] = None
            unverified_fields.append(f"physical.{key}")
        else:
            extracted_physical[key] = found[0]
            verified_fields.append(f"physical.{key}")
    physical_verified = all(extracted_physical.get(k) is not None for k in PHYSICAL_PROPERTY_MAP)

    # 3. Extract DCS on/off command arrays and reset sequence
    on_cmd_decoded: Optional[Dict[str, Any]] = None
    off_cmd_decoded: Optional[Dict[str, Any]] = None
    reset_seq: List[int] = []

    for node in panel_only:
        if on_cmd_decoded is None and "qcom,mdss-dsi-on-command" in node.properties:
            raw_on = _parse_hex_byte_array(node.properties["qcom,mdss-dsi-on-command"])
            if raw_on:
                on_cmd_decoded = decode_mdss_dsi_commands(raw_on)
        if off_cmd_decoded is None and "qcom,mdss-dsi-off-command" in node.properties:
            raw_off = _parse_hex_byte_array(node.properties["qcom,mdss-dsi-off-command"])
            if raw_off:
                off_cmd_decoded = decode_mdss_dsi_commands(raw_off)
        if not reset_seq and "qcom,mdss-dsi-reset-sequence" in node.properties:
            reset_seq = _parse_int_cells(node.properties["qcom,mdss-dsi-reset-sequence"])

    if on_cmd_decoded is not None:
        verified_fields.append("init_sequence.on_commands")
    else:
        unverified_fields.append("init_sequence.on_commands")

    if off_cmd_decoded is not None:
        verified_fields.append("init_sequence.off_commands")
    else:
        unverified_fields.append("init_sequence.off_commands")

    if reset_seq:
        verified_fields.append("init_sequence.reset_sequence")
    else:
        unverified_fields.append("init_sequence.reset_sequence")

    init_seq_verified = on_cmd_decoded is not None and off_cmd_decoded is not None

    # 4. Extract reset / backlight / regulator GPIOs (scan panel + controller nodes)
    extracted_gpios: Dict[str, Any] = {}
    for gpio_role, prop_names in GPIO_PROPERTY_MAP.items():
        spec: Optional[Dict[str, Any]] = None
        matched_prop: Optional[str] = None
        matched_node: Optional[str] = None
        for node in ordered_nodes:
            for prop in prop_names:
                if prop in node.properties:
                    parsed = _parse_gpio_spec(node.properties[prop], phandle_map)
                    if parsed is not None:
                        spec = parsed
                        matched_prop = prop
                        matched_node = node.path
                        break
            if spec is not None:
                break

        if spec is not None:
            extracted_gpios[gpio_role] = {
                "property": matched_prop,
                "node": matched_node,
                "verified": True,
                "status": "VERIFIED",
                **spec,
            }
            verified_fields.append(f"gpios.{gpio_role}")
        else:
            extracted_gpios[gpio_role] = {
                "property": prop_names[0],
                "verified": False,
                "status": "UNVERIFIED",
                "controller": None,
                "pin": None,
                "flags": None,
            }
            if gpio_role in ("reset", "backlight_enable", "vsp_enable", "vsn_enable"):
                unverified_fields.append(f"gpios.{gpio_role}")

    reset_gpio_verified = bool(extracted_gpios["reset"]["verified"])

    # Determine overall completeness
    complete = bool(timings_verified and init_seq_verified and reset_gpio_verified)
    if complete and not unverified_fields:
        verification_status = "VERIFIED_FROM_DOWNSTREAM_DTB"
    elif verified_fields:
        verification_status = "PARTIAL_UNVERIFIED_FIELDS_REMAINING"
    else:
        verification_status = "UNVERIFIED_REQUIRES_DOWNSTREAM_DTB_EXTRACTION"

    provenance: Dict[str, Any] = {
        "source_file": str(src_path),
        "source_sha256": source_sha256,
        "source_size_bytes": source_size,
        "matched_nodes": [node.path for node in mdss_nodes],
        "primary_panel_node": panel_node.path if panel_node is not None else None,
        "panel_name_property": (
            panel_node.properties.get("qcom,mdss-dsi-panel-name", "").strip('"')
            if panel_node is not None and "qcom,mdss-dsi-panel-name" in panel_node.properties
            else None
        ),
    }

    # Build updated manifest without mutating base_manifest on disk
    updated_manifest = copy.deepcopy(base_manifest)
    updated_manifest["extraction_provenance"] = provenance
    updated_manifest.setdefault("panel", {})["verification_status"] = verification_status

    manifest_timings = updated_manifest.setdefault("timings", {})
    for key in REQUIRED_TIMING_KEYS:
        if extracted_timings.get(key) is not None:
            manifest_timings[key] = extracted_timings[key]
        elif key not in ("hactive", "vactive"):
            manifest_timings[key] = None
    if extracted_timings.get("refresh_hz") is not None:
        manifest_timings["refresh_hz"] = extracted_timings["refresh_hz"]
    if "clockrate_hz" in extracted_timings:
        manifest_timings["clockrate_hz"] = extracted_timings["clockrate_hz"]
    manifest_timings["verified"] = timings_verified
    if not timings_verified:
        manifest_timings["status"] = "UNVERIFIED"
    else:
        manifest_timings["status"] = "VERIFIED"

    manifest_physical = updated_manifest.setdefault("physical", {})
    for key in PHYSICAL_PROPERTY_MAP:
        if extracted_physical.get(key) is not None:
            manifest_physical[key] = extracted_physical[key]
    manifest_physical["verified"] = physical_verified
    manifest_physical["status"] = "VERIFIED" if physical_verified else "UNVERIFIED"

    manifest_gpios = updated_manifest.setdefault("gpios", {})
    for role, info in extracted_gpios.items():
        if info["verified"]:
            manifest_gpios[role] = info
        elif role in manifest_gpios and isinstance(manifest_gpios[role], dict):
            manifest_gpios[role]["verified"] = False
            manifest_gpios[role]["status"] = "UNVERIFIED"

    manifest_init = updated_manifest.setdefault("init_sequence_placeholders", {})
    manifest_init["on_commands"] = on_cmd_decoded["packets"] if on_cmd_decoded is not None else []
    manifest_init["off_commands"] = off_cmd_decoded["packets"] if off_cmd_decoded is not None else []
    manifest_init["on_command_raw_bytes"] = on_cmd_decoded["raw_bytes"] if on_cmd_decoded is not None else []
    manifest_init["off_command_raw_bytes"] = off_cmd_decoded["raw_bytes"] if off_cmd_decoded is not None else []
    manifest_init["reset_sequence"] = reset_seq
    manifest_init["verified"] = init_seq_verified
    manifest_init["status"] = "VERIFIED" if init_seq_verified else "UNVERIFIED"

    extracted_patch: Dict[str, Any] = {
        "timings": extracted_timings,
        "timing_sources": timing_sources,
        "physical": extracted_physical,
        "on_command": on_cmd_decoded,
        "off_command": off_cmd_decoded,
        "reset_sequence": reset_seq,
        "gpios": extracted_gpios,
    }

    written_output: Optional[str] = None
    if output_path is not None and str(output_path).strip():
        out_p = Path(output_path)
        if out_p.is_symlink():
            return {
                "status": STATUS_FAIL,
                "reason": FAIL_UNSAFE_INPUT_PATH,
                "complete": complete,
                "extraction_provenance": provenance,
                "detail": f"Refusing symlinked output path: {out_p}",
            }
        _atomic_write_json(out_p, updated_manifest)
        written_output = str(out_p)

    return {
        "status": STATUS_OK,
        "reason": "DTS_INGEST_COMPLETE" if complete else "DTS_INGEST_PARTIAL_UNVERIFIED",
        "complete": complete,
        "verification_status": verification_status,
        "extraction_provenance": provenance,
        "verified_fields": verified_fields,
        "unverified_fields": unverified_fields,
        "extracted_patch": extracted_patch,
        "updated_manifest": updated_manifest,
        "output_path": written_output,
        "detail": (
            "Extracted all required NT51021B timings, DCS commands, and reset GPIO from downstream DTS."
            if complete
            else (
                f"Extracted {len(verified_fields)} field(s) from downstream DTS; "
                f"{len(unverified_fields)} field(s) remain UNVERIFIED."
            )
        ),
    }
