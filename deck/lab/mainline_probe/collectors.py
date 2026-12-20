"""Injectable CLI collector adapters for mainline QMI (QRTR) and optional DIAG capture.

Guardrails:
- ZERO-MOCK: Never fabricates QMI fields or DIAG frame counts. When ``qmicli``,
  ``qrtr-ns``, ``/dev/diag``, or an operator-configured DIAG capture tool are
  absent or fail, returns explicit ``STATUS_STANDBY`` with a specific reason code.
- OFFLINE-FIRST: Python 3 standard library only; zero network calls.
- INJECTABLE: Accepts ``runner`` and ``which_fn`` callables for deterministic
  offline unit testing without live hardware.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from . import (
    STANDBY_DIAG_DEVICE_MISSING,
    STANDBY_DIAG_TOOL_MISSING,
    STANDBY_DIAG_TOOL_UNCONFIGURED,
    STANDBY_QMICLI_MISSING,
    STANDBY_QMI_ENDPOINT_UNAVAILABLE,
    STANDBY_QRTR_NS_MISSING,
    STATUS_OK,
    STATUS_STANDBY,
)
from .lte_parity_gate import (
    DEFAULT_DIAG_DEVICE,
    REQUIRED_DIAG_LOG_CODES,
    scan_local_lte_endpoints,
)

DEFAULT_QMI_DEVICE = "qrtr://0"
DEFAULT_QMICLI_BIN = "qmicli"
DEFAULT_QRTR_NS_BIN = "qrtr-ns"
DEFAULT_QMI_TIMEOUT_SEC = 10.0
DEFAULT_DIAG_TIMEOUT_SEC = 15.0

# qmicli NAS subcommands queried to assemble serving-cell identity, band, and signal fields.
QMICLI_NAS_SUBCOMMANDS: Tuple[str, ...] = (
    "--nas-get-cell-location-info",
    "--nas-get-signal-info",
    "--nas-get-rf-band-info",
)

_PCI_RE = re.compile(r"(?:Physical Cell ID|Serving Cell ID)\s*:\s*'?(\d+)'?", re.IGNORECASE)
_EARFCN_RE = re.compile(
    r"(?:EUTRA Absolute RF Channel Number|EARFCN|Active Channel)\s*:\s*'?(\d+)'?",
    re.IGNORECASE,
)
_TAC_RE = re.compile(r"Tracking Area Code\s*:\s*'?(\d+)'?", re.IGNORECASE)
_CELL_ID_RE = re.compile(
    r"(?:^|\n)\s*(?:Global\s+|LTE\s+)?Cell ID\s*:\s*'?(\d+)'?",
    re.IGNORECASE,
)
_ENODEB_RE = re.compile(r"eNodeB(?:\s+ID)?\s*:\s*'?(\d+)'?", re.IGNORECASE)
_ACTIVE_BAND_RE = re.compile(r"Active Band Class\s*:\s*'?([^'\r\n]+)'?", re.IGNORECASE)
_EUTRA_BAND_RE = re.compile(r"E-UTRA\s+band\s+(\d+)", re.IGNORECASE)
_GENERIC_BAND_RE = re.compile(r"(?:^|\n)\s*Band\s*:\s*'?([^'\r\n]+)'?", re.IGNORECASE)
_EUTRAN_TOKEN_RE = re.compile(r"^eutran[-_\s]?(\d+)$", re.IGNORECASE)
_RSRP_RE = re.compile(r"RSRP\s*:\s*'?(-?\d+(?:\.\d+)?)\s*(?:dBm)?'?", re.IGNORECASE)
_RSRQ_RE = re.compile(r"RSRQ\s*:\s*'?(-?\d+(?:\.\d+)?)\s*(?:dB)?'?", re.IGNORECASE)
_RSSI_RE = re.compile(r"RSSI\s*:\s*'?(-?\d+(?:\.\d+)?)\s*(?:dBm)?'?", re.IGNORECASE)


def _parse_number(raw: str) -> Union[int, float]:
    val = float(raw)
    if val.is_integer() and "." not in raw:
        return int(raw)
    return val


def _normalize_band(raw: str) -> Optional[str]:
    cleaned = raw.strip().strip("'\"")
    if not cleaned or cleaned.lower() in ("none", "unknown", "n/a", "invalid"):
        return None
    m_eutran = _EUTRAN_TOKEN_RE.match(cleaned)
    if m_eutran:
        return f"B{m_eutran.group(1)}"
    m_eutra = _EUTRA_BAND_RE.search(cleaned)
    if m_eutra:
        return f"B{m_eutra.group(1)}"
    return cleaned


def parse_qmicli_nas_output(text: str) -> Dict[str, Any]:
    """Parse real ``qmicli`` NAS command output into ``evaluate_lte_parity()`` fields.

    Extracts ``pci``, ``earfcn``, ``tac``, ``cell_id``, ``enodeb``, ``band``,
    ``rsrp``, ``rsrq``, and ``rssi`` when present. Takes the first match for each
    field so neighbor cells in cell-location dumps do not overwrite serving-cell
    values. Never fabricates missing fields.
    """
    if not text:
        return {}

    fields: Dict[str, Any] = {}

    m_pci = _PCI_RE.search(text)
    if m_pci:
        fields["pci"] = int(m_pci.group(1))

    m_earfcn = _EARFCN_RE.search(text)
    if m_earfcn:
        fields["earfcn"] = int(m_earfcn.group(1))

    m_tac = _TAC_RE.search(text)
    if m_tac:
        fields["tac"] = int(m_tac.group(1))

    m_cell_id = _CELL_ID_RE.search(text)
    if m_cell_id:
        fields["cell_id"] = int(m_cell_id.group(1))

    m_enodeb = _ENODEB_RE.search(text)
    if m_enodeb:
        fields["enodeb"] = int(m_enodeb.group(1))

    band_val: Optional[str] = None
    for pattern in (_ACTIVE_BAND_RE, _EUTRA_BAND_RE, _GENERIC_BAND_RE):
        m_band = pattern.search(text)
        if m_band:
            if pattern is _EUTRA_BAND_RE:
                band_val = f"B{m_band.group(1)}"
            else:
                band_val = _normalize_band(m_band.group(1))
            if band_val:
                break
    if band_val:
        fields["band"] = band_val

    m_rsrp = _RSRP_RE.search(text)
    if m_rsrp:
        fields["rsrp"] = _parse_number(m_rsrp.group(1))

    m_rsrq = _RSRQ_RE.search(text)
    if m_rsrq:
        fields["rsrq"] = _parse_number(m_rsrq.group(1))

    m_rssi = _RSSI_RE.search(text)
    if m_rssi:
        fields["rssi"] = _parse_number(m_rssi.group(1))

    return fields


def _resolve_binary(
    binary: str,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[str]:
    if not binary or not binary.strip():
        return None
    resolver = shutil.which if which_fn is None else which_fn
    resolved = resolver(binary)
    if resolved:
        return resolved
    candidate = Path(binary)
    if candidate.is_file():
        return str(candidate)
    return None


def collect_qmi_serving_cell(
    *,
    device: str = DEFAULT_QMI_DEVICE,
    qmicli_bin: str = DEFAULT_QMICLI_BIN,
    qrtr_ns_bin: str = DEFAULT_QRTR_NS_BIN,
    check_qrtr_ns: bool = True,
    timeout: float = DEFAULT_QMI_TIMEOUT_SEC,
    runner: Optional[Callable[..., Any]] = None,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Dict[str, Any]:
    """Run ``qmicli`` against ``device`` (default ``qrtr://0``) and parse LTE NAS fields."""
    resolved_qmicli = _resolve_binary(qmicli_bin, which_fn=which_fn)
    if not resolved_qmicli:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_QMICLI_MISSING,
            "device": device,
            "qmi_fields": {},
            "commands": [],
            "errors": [],
            "detail": (
                f"qmicli binary '{qmicli_bin}' not found in PATH; returning STANDBY "
                "with zero fabricated telemetry (ZERO-MOCK)."
            ),
        }

    if device.startswith("qrtr://") and check_qrtr_ns:
        resolved_qrtr_ns = _resolve_binary(qrtr_ns_bin, which_fn=which_fn)
        if not resolved_qrtr_ns:
            return {
                "status": STATUS_STANDBY,
                "reason": STANDBY_QRTR_NS_MISSING,
                "device": device,
                "qmi_fields": {},
                "commands": [],
                "errors": [],
                "detail": (
                    f"qrtr-ns binary '{qrtr_ns_bin}' not found in PATH for QRTR device "
                    f"'{device}'; returning STANDBY with zero fabricated telemetry (ZERO-MOCK)."
                ),
            }

    exec_fn = subprocess.run if runner is None else runner
    merged_fields: Dict[str, Any] = {}
    commands_run: List[List[str]] = []
    errors: List[str] = []
    succeeded_count = 0

    for subcmd in QMICLI_NAS_SUBCOMMANDS:
        argv = [resolved_qmicli, "-d", device, subcmd]
        commands_run.append(argv)
        try:
            proc = exec_fn(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            errors.append(f"{subcmd}: {exc}")
            continue

        stdout = getattr(proc, "stdout", "") or ""
        stderr = getattr(proc, "stderr", "") or ""
        rc = getattr(proc, "returncode", 1)

        if rc == 0:
            succeeded_count += 1
            parsed = parse_qmicli_nas_output(stdout)
            for key, val in parsed.items():
                merged_fields.setdefault(key, val)
        else:
            err_msg = stderr.strip() or stdout.strip() or f"exit code {rc}"
            errors.append(f"{subcmd}: {err_msg}")

    if succeeded_count == 0:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_QMI_ENDPOINT_UNAVAILABLE,
            "device": device,
            "qmi_fields": {},
            "commands": commands_run,
            "errors": errors,
            "detail": (
                f"qmicli could not read NAS telemetry from '{device}'; "
                "returning STANDBY with zero fabricated telemetry (ZERO-MOCK)."
            ),
        }

    return {
        "status": STATUS_OK,
        "reason": "OK",
        "device": device,
        "qmi_fields": merged_fields,
        "commands": commands_run,
        "errors": errors,
        "detail": f"Collected {len(merged_fields)} QMI serving-cell field(s) from '{device}'.",
    }


def parse_diag_capture_output(text: str) -> Dict[str, int]:
    """Parse live ``0xB0C0`` and ``0xB112`` DIAG frame counts from capture tool output.

    Supports:
    - JSON objects such as ``{"0xB0C0": 12, "0xB112": 45}`` or
      ``{"diag_frames": {"0xB0C0": 12, "0xB112": 45}}``.
    - Key-value text lines such as ``0xB0C0: 12`` or ``0xB112=45``.
    - Frame-per-line event logs mentioning ``0xB0C0`` or ``0xB112`` when no
      explicit integer counts are present.

    Never fabricates counts for absent codes.
    """
    if not text or not text.strip():
        return {}

    stripped = text.strip()
    counts: Dict[str, int] = {}

    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, Mapping):
            source = data.get("diag_frames") if isinstance(data.get("diag_frames"), Mapping) else data
            lowered_map = {str(k).upper(): v for k, v in source.items()}
            for code in REQUIRED_DIAG_LOG_CODES:
                val = lowered_map.get(code.upper())
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    counts[code] = val
            return counts

    for code in REQUIRED_DIAG_LOG_CODES:
        explicit_re = re.compile(
            rf"\b{re.escape(code)}\b\s*(?:[:=]|count\s*[:=]?)\s*(\d+)\b",
            re.IGNORECASE,
        )
        matches = explicit_re.findall(text)
        if matches:
            counts[code] = int(matches[-1])
            continue

        line_re = re.compile(rf"\b{re.escape(code)}\b", re.IGNORECASE)
        line_hits = sum(1 for line in text.splitlines() if line_re.search(line))
        if line_hits > 0:
            counts[code] = line_hits

    return counts


def collect_diag_frames(
    *,
    diag_command: Optional[Sequence[str]] = None,
    diag_path: str = DEFAULT_DIAG_DEVICE,
    timeout: float = DEFAULT_DIAG_TIMEOUT_SEC,
    runner: Optional[Callable[..., Any]] = None,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
) -> Dict[str, Any]:
    """Check ``/dev/diag`` presence and parse ``0xB0C0``/``0xB112`` counts from a capture tool."""
    diag_present = Path(diag_path).exists()
    if not diag_present:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_DIAG_DEVICE_MISSING,
            "diag_path": diag_path,
            "diag_present": False,
            "diag_frames": {},
            "command": list(diag_command) if diag_command else None,
            "detail": (
                f"DIAG device '{diag_path}' is absent; returning STANDBY with "
                "zero fabricated frame counts (ZERO-MOCK)."
            ),
        }

    if not diag_command:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_DIAG_TOOL_UNCONFIGURED,
            "diag_path": diag_path,
            "diag_present": True,
            "diag_frames": {},
            "command": None,
            "detail": (
                f"DIAG device '{diag_path}' is present but no capture command was configured; "
                "returning STANDBY with zero fabricated frame counts (ZERO-MOCK)."
            ),
        }

    cmd_list = [str(part) for part in diag_command]
    resolved_bin = _resolve_binary(cmd_list[0], which_fn=which_fn)
    if not resolved_bin:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_DIAG_TOOL_MISSING,
            "diag_path": diag_path,
            "diag_present": True,
            "diag_frames": {},
            "command": cmd_list,
            "detail": (
                f"Configured DIAG capture tool '{cmd_list[0]}' not found; "
                "returning STANDBY with zero fabricated frame counts (ZERO-MOCK)."
            ),
        }

    argv = [resolved_bin, *cmd_list[1:]]
    exec_fn = subprocess.run if runner is None else runner
    try:
        proc = exec_fn(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_DIAG_TOOL_MISSING,
            "diag_path": diag_path,
            "diag_present": True,
            "diag_frames": {},
            "command": argv,
            "detail": f"DIAG capture command failed: {exc}",
        }

    stdout = getattr(proc, "stdout", "") or ""
    stderr = getattr(proc, "stderr", "") or ""
    rc = getattr(proc, "returncode", 1)
    parsed_counts = parse_diag_capture_output(stdout)

    if rc != 0 and not parsed_counts:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_DIAG_TOOL_MISSING,
            "diag_path": diag_path,
            "diag_present": True,
            "diag_frames": {},
            "command": argv,
            "detail": (
                f"DIAG capture command exited with {rc}: "
                f"{stderr.strip() or stdout.strip() or 'no output'}"
            ),
        }

    return {
        "status": STATUS_OK,
        "reason": "OK",
        "diag_path": diag_path,
        "diag_present": True,
        "diag_frames": parsed_counts,
        "command": argv,
        "detail": f"Parsed DIAG frame counts from capture tool: {parsed_counts}",
    }


def collect_live_lte_observation(
    *,
    device: str = DEFAULT_QMI_DEVICE,
    qmicli_bin: str = DEFAULT_QMICLI_BIN,
    qrtr_ns_bin: str = DEFAULT_QRTR_NS_BIN,
    check_qrtr_ns: bool = True,
    diag_command: Optional[Sequence[str]] = None,
    diag_path: str = DEFAULT_DIAG_DEVICE,
    qmi_runner: Optional[Callable[..., Any]] = None,
    diag_runner: Optional[Callable[..., Any]] = None,
    which_fn: Optional[Callable[[str], Optional[str]]] = None,
    endpoint_scan: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Collect live QMI serving-cell fields and optional DIAG frame counts without mocking."""
    scan = (
        dict(endpoint_scan)
        if endpoint_scan is not None
        else scan_local_lte_endpoints(diag_path=diag_path)
    )
    qmi_res = collect_qmi_serving_cell(
        device=device,
        qmicli_bin=qmicli_bin,
        qrtr_ns_bin=qrtr_ns_bin,
        check_qrtr_ns=check_qrtr_ns,
        runner=qmi_runner,
        which_fn=which_fn,
    )
    diag_res = collect_diag_frames(
        diag_command=diag_command,
        diag_path=diag_path,
        runner=diag_runner,
        which_fn=which_fn,
    )

    if qmi_res["status"] != STATUS_OK:
        return {
            "status": STATUS_STANDBY,
            "reason": qmi_res["reason"],
            "endpoints": scan,
            "qmi_collector": qmi_res,
            "diag_collector": diag_res,
            "observation": None,
            "detail": qmi_res["detail"],
        }

    observation = {
        "qmi_fields": dict(qmi_res["qmi_fields"]),
        "diag_frames": dict(diag_res["diag_frames"]),
    }
    return {
        "status": STATUS_OK,
        "reason": "OK",
        "endpoints": scan,
        "qmi_collector": qmi_res,
        "diag_collector": diag_res,
        "observation": observation,
        "detail": (
            f"Live LTE observation collected from '{device}' "
            f"(diag_status={diag_res['status']})."
        ),
    }
