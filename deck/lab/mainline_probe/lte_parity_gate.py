"""LTE telemetry parity gate: mainline QMI vs downstream ``/dev/diag``.

Compares observed mainline QMI capabilities against Ghost Deck's minimum LTE
monitoring requirements documented in ``deck/STAGE2_REPORT.md`` and
``deck/lab/README.md``:
- Minimum QMI serving-cell fields:
  - Cell identity: ``pci``, ``earfcn``, ``tac`` (or ``cell_id`` / ``enodeb``)
  - Band: ``band``
  - Signal strength: ``rsrp``, ``rsrq``, ``rssi``
- Current ``/dev/diag`` broadcast & PHY requirements (``deck/lab/README.md:L56-L57``):
  - ``0xB0C0``: LTE RRC OTA / MIB / SIB1 frames (enables SIM-less cell discovery)
  - ``0xB112``: LTE PHY RSSI frames (valid dBm range ``-140..-20``)

Guardrails:
- ZERO-MOCK: Never fabricates QMI responses or DIAG frames. When no live
  endpoints or observation JSON file exist, returns explicit ``STANDBY``.
- OFFLINE-FIRST: Python 3 standard library only; zero network calls.
"""

from __future__ import annotations

import glob
import json
import math
import os
import re
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from . import (
    FAIL_DIAG_COLLECTOR_ERROR,
    FAIL_QMICLI_ERROR,
    FILE_READ_MISSING,
    FILE_READ_OK,
    FILE_READ_UNSAFE_PATH,
    STANDBY_DIAG_COLLECTOR_MISSING,
    STANDBY_DIAG_DEVICE_MISSING,
    STANDBY_NO_LIVE_QMI_OBSERVATION,
    STANDBY_NO_QMI_ENDPOINT,
    STANDBY_QMICLI_MISSING,
    STATUS_FAIL,
    STATUS_OK,
    STATUS_STANDBY,
    VERDICT_FAIL_DIAG_GAP_BLOCKING,
    VERDICT_FAIL_QMI_FIELDS_INCOMPLETE,
    VERDICT_PASS_QMI_AND_DIAG_PARITY,
    VERDICT_PASS_QMI_ONLY_WAIVED,
    VERDICT_STANDBY,
    read_regular_file_text_with_status,
)

# Minimum cell identity, band, and signal strength fields required by Ghost Deck.
REQUIRED_QMI_CELL_IDENTITY_FIELDS: Tuple[str, ...] = ("pci", "earfcn")
REQUIRED_QMI_AREA_IDENTITY_ANY_OF: Tuple[str, ...] = ("tac", "cell_id", "enodeb")
REQUIRED_QMI_BAND_FIELDS: Tuple[str, ...] = ("band",)
REQUIRED_QMI_SIGNAL_FIELDS: Tuple[str, ...] = ("rsrp", "rsrq", "rssi")

# 3GPP LTE per-field validation bounds (aligned with deck/scout_ingest.py:L352-L384
# and deck/lab/mainline_probe/lte_parity_gate.py:L12).
QMI_INT_FIELD_BOUNDS: Dict[str, Tuple[int, int]] = {
    "pci": (0, 503),
    "earfcn": (0, 262143),
    "tac": (0, 65535),
    "cell_id": (0, 268435455),
    "enodeb": (0, 1048575),
}
QMI_SIGNAL_FIELD_BOUNDS: Dict[str, Tuple[float, float]] = {
    "rsrp": (-140.0, -43.0),
    "rsrq": (-34.0, 3.0),
    "rssi": (-140.0, -20.0),
}
QMI_BAND_NUMBER_BOUNDS: Tuple[int, int] = (1, 256)
_LTE_BAND_STRING_RE = re.compile(r"^(?:B|LTE_BC|BAND\s+)([0-9]{1,3})$", re.IGNORECASE)

# /dev/diag frame types currently required by Ghost Deck LTE pipelines
# (deck/lab/README.md:L56-L57 and deck/STAGE2_REPORT.md:L39-L51).
REQUIRED_DIAG_LOG_CODES: Dict[str, str] = {
    "0xB0C0": "LTE RRC OTA / MIB / SIB1 broadcast decode (SIM-less cell discovery)",
    "0xB112": "LTE PHY RSSI frames (valid dBm range -140..-20)",
}

DEFAULT_MAINLINE_QMI_GLOBS: Tuple[str, ...] = (
    "/dev/cdc-wdm*",
    "/dev/wwan*qmi*",
    "/sys/bus/rpmsg/devices/*qmi*",
    "/sys/bus/rpmsg/devices/*IPCRTR*",
)
DEFAULT_QRTR_RPMSG_GLOBS: Tuple[str, ...] = (
    "/sys/bus/rpmsg/devices/*IPCRTR*",
)
DEFAULT_REMOTEPROC_GLOBS: Tuple[str, ...] = (
    "/sys/class/remoteproc/remoteproc*",
)
DEFAULT_DIAG_DEVICE = "/dev/diag"
DEFAULT_QMICLI_BIN = "qmicli"
DEFAULT_DIAG_COLLECTOR_BIN = "qcsuper"
DEFAULT_QRTR_DEVICE = "qrtr://0"

# Linux kernel AF_QIPCRTR address family number (42).
AF_QIPCRTR = getattr(socket, "AF_QIPCRTR", 42)

_QMICLI_PCI_RE = re.compile(
    r"^\s*(?:Physical\s+Cell\s+ID|Serving\s+Cell\s+ID|PCI)\s*:\s*['\"]?(-?[0-9]+)['\"]?",
    re.IGNORECASE | re.MULTILINE,
)
_QMICLI_EARFCN_RE = re.compile(
    r"^\s*(?:EUTRA\s+Absolute\s+RF\s+Channel\s+Number|EARFCN|Active\s+Channel)\s*:\s*['\"]?(-?[0-9]+)['\"]?",
    re.IGNORECASE | re.MULTILINE,
)
_QMICLI_TAC_RE = re.compile(
    r"^\s*(?:Tracking\s+Area\s+Code|TAC)\s*:\s*['\"]?(-?[0-9]+)['\"]?",
    re.IGNORECASE | re.MULTILINE,
)
_QMICLI_CELL_ID_RE = re.compile(
    r"^\s*(?:Global\s+Cell\s+ID|Cell\s+ID)\s*:\s*['\"]?(-?[0-9]+)['\"]?",
    re.IGNORECASE | re.MULTILINE,
)
_QMICLI_ENODEB_RE = re.compile(
    r"^\s*eNodeB(?:\s+ID)?\s*:\s*['\"]?(-?[0-9]+)['\"]?",
    re.IGNORECASE | re.MULTILINE,
)
_QMICLI_BAND_RE = re.compile(
    r"(?:Active\s+Band\s+Class\s*:\s*['\"]?(?:eutran-|lte_bc|b|band\s*)([0-9]{1,3})['\"]?"
    r"|E-UTRA\s+band\s+([0-9]{1,3})\b"
    r"|^\s*(?:LTE\s+)?Band(?:\s+Class)?\s*:\s*['\"]?(?:eutran-|lte_bc|b|band\s*)?([0-9]{1,3})['\"]?)",
    re.IGNORECASE | re.MULTILINE,
)
_QMICLI_RSRP_RE = re.compile(
    r"^\s*RSRP\s*:\s*['\"]?(-?[0-9]+(?:\.[0-9]+)?)(?:\s*dBm)?['\"]?",
    re.IGNORECASE | re.MULTILINE,
)
_QMICLI_RSRQ_RE = re.compile(
    r"^\s*RSRQ\s*:\s*['\"]?(-?[0-9]+(?:\.[0-9]+)?)(?:\s*dB)?['\"]?",
    re.IGNORECASE | re.MULTILINE,
)
_QMICLI_RSSI_RE = re.compile(
    r"^\s*RSSI\s*:\s*['\"]?(-?[0-9]+(?:\.[0-9]+)?)(?:\s*dBm)?['\"]?",
    re.IGNORECASE | re.MULTILINE,
)


def _check_af_qipcrtr_available() -> bool:
    """Passively check whether the running kernel supports ``AF_QIPCRTR`` sockets."""
    sock = None
    try:
        sock = socket.socket(AF_QIPCRTR, socket.SOCK_DGRAM)
        return True
    except OSError:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def _resolve_binary(binary: str) -> Optional[str]:
    if not binary or not binary.strip():
        return None
    if os.sep in binary:
        return binary if os.path.isfile(binary) and os.access(binary, os.X_OK) else None
    return shutil.which(binary)


def scan_local_lte_endpoints(
    *,
    qmi_globs: Sequence[str] = DEFAULT_MAINLINE_QMI_GLOBS,
    rpmsg_ipcrtr_globs: Sequence[str] = DEFAULT_QRTR_RPMSG_GLOBS,
    remoteproc_globs: Sequence[str] = DEFAULT_REMOTEPROC_GLOBS,
    diag_path: str = DEFAULT_DIAG_DEVICE,
    qrtr_probe: Optional[Callable[[], bool]] = None,
) -> Dict[str, Any]:
    """Passively inspect local filesystem and kernel sockets for QMI, QRTR, and ``/dev/diag``."""
    qmi_nodes: List[str] = []
    seen_qmi: set[str] = set()
    for pattern in qmi_globs:
        for match in sorted(glob.glob(pattern)):
            if match not in seen_qmi:
                seen_qmi.add(match)
                qmi_nodes.append(match)

    rpmsg_ipcrtr_nodes: List[str] = []
    seen_rpmsg: set[str] = set()
    for pattern in rpmsg_ipcrtr_globs:
        for match in sorted(glob.glob(pattern)):
            if match not in seen_rpmsg:
                seen_rpmsg.add(match)
                rpmsg_ipcrtr_nodes.append(match)

    remoteproc_nodes: List[str] = []
    seen_rproc: set[str] = set()
    for pattern in remoteproc_globs:
        for match in sorted(glob.glob(pattern)):
            if match not in seen_rproc:
                seen_rproc.add(match)
                remoteproc_nodes.append(match)

    qrtr_available = bool(qrtr_probe()) if qrtr_probe is not None else _check_af_qipcrtr_available()
    diag_present = Path(diag_path).exists()
    return {
        "qmi_endpoints": qmi_nodes,
        "rpmsg_ipcrtr_endpoints": rpmsg_ipcrtr_nodes,
        "remoteproc_nodes": remoteproc_nodes,
        "qrtr_available": qrtr_available,
        "diag_present": diag_present,
        "diag_path": diag_path,
    }


def _parse_number(raw: str) -> Union[int, float]:
    return float(raw) if "." in raw else int(raw)


def parse_qmicli_lte_output(stdout: str) -> Dict[str, Any]:
    """Parse real ``qmicli`` NAS stdout into Ghost Deck's LTE serving-cell schema.

    Never fabricates missing fields; omitted or unparseable fields are excluded.
    """
    fields: Dict[str, Any] = {}
    if not stdout:
        return fields

    for key, pattern in (
        ("pci", _QMICLI_PCI_RE),
        ("earfcn", _QMICLI_EARFCN_RE),
        ("tac", _QMICLI_TAC_RE),
        ("cell_id", _QMICLI_CELL_ID_RE),
        ("enodeb", _QMICLI_ENODEB_RE),
    ):
        match = pattern.search(stdout)
        if match:
            fields[key] = int(match.group(1))

    band_match = _QMICLI_BAND_RE.search(stdout)
    if band_match:
        band_num = band_match.group(1) or band_match.group(2) or band_match.group(3)
        if band_num:
            fields["band"] = f"B{int(band_num)}"

    for key, pattern in (
        ("rsrp", _QMICLI_RSRP_RE),
        ("rsrq", _QMICLI_RSRQ_RE),
        ("rssi", _QMICLI_RSSI_RE),
    ):
        match = pattern.search(stdout)
        if match:
            fields[key] = _parse_number(match.group(1))

    return fields


def _select_qmi_device(endpoint_scan: Mapping[str, Any]) -> Optional[str]:
    if endpoint_scan.get("qrtr_available") or endpoint_scan.get("rpmsg_ipcrtr_endpoints"):
        return DEFAULT_QRTR_DEVICE
    for ep in endpoint_scan.get("qmi_endpoints", ()):
        if isinstance(ep, str) and ep.startswith("/dev/"):
            return ep
    return None


def collect_live_qmi_observation(
    *,
    device: Optional[str] = None,
    qmicli_bin: str = DEFAULT_QMICLI_BIN,
    timeout_s: float = 10.0,
    endpoint_scan: Optional[Mapping[str, Any]] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Invoke ``qmicli`` against ``qrtr://0`` or a discovered QMI endpoint.

    Returns ``STATUS_STANDBY`` when ``qmicli`` or live endpoints are missing
    (ZERO-MOCK) and ``STATUS_FAIL`` on subprocess error or timeout.
    """
    scan = dict(endpoint_scan) if endpoint_scan is not None else scan_local_lte_endpoints()
    resolved_bin = _resolve_binary(qmicli_bin)
    if not resolved_bin:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_QMICLI_MISSING,
            "qmicli_bin": None,
            "device": device,
            "commands": [],
            "qmi_fields": {},
            "detail": f"qmicli binary not found: {qmicli_bin}",
        }

    target_device = device.strip() if isinstance(device, str) and device.strip() else _select_qmi_device(scan)
    if not target_device:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_NO_QMI_ENDPOINT,
            "qmicli_bin": resolved_bin,
            "device": None,
            "commands": [],
            "qmi_fields": {},
            "detail": (
                "No live MSM8953 QRTR or QMI endpoint detected (ZERO-MOCK). "
                "Verify &mpss remoteproc, RPMSG IPCRTR, or /dev/cdc-wdm*."
            ),
        }

    exec_fn = subprocess.run if runner is None else runner
    queries: Tuple[List[str], ...] = (
        [resolved_bin, "-d", target_device, "--nas-get-cell-location-info"],
        [resolved_bin, "-d", target_device, "--nas-get-signal-info"],
        [resolved_bin, "-d", target_device, "--nas-get-rf-band-info"],
    )

    qmi_fields: Dict[str, Any] = {}
    executed_commands: List[List[str]] = []
    for argv in queries:
        executed_commands.append(argv)
        try:
            proc = exec_fn(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return {
                "status": STATUS_FAIL,
                "reason": FAIL_QMICLI_ERROR,
                "qmicli_bin": resolved_bin,
                "device": target_device,
                "commands": executed_commands,
                "qmi_fields": {},
                "detail": f"qmicli execution failed: {exc}",
            }

        if proc.returncode != 0:
            stdout_text = (proc.stdout or "").strip()
            stderr_text = (proc.stderr or "").strip()
            detail = f"qmicli exited with code {proc.returncode}"
            if stderr_text:
                detail = f"{detail}: {stderr_text}"
            return {
                "status": STATUS_FAIL,
                "reason": FAIL_QMICLI_ERROR,
                "qmicli_bin": resolved_bin,
                "device": target_device,
                "commands": executed_commands,
                "returncode": proc.returncode,
                "stdout": stdout_text,
                "stderr": stderr_text,
                "qmi_fields": {},
                "detail": detail,
            }

        parsed = parse_qmicli_lte_output(proc.stdout or "")
        for key, val in parsed.items():
            if key not in qmi_fields:
                qmi_fields[key] = val

    return {
        "status": STATUS_OK,
        "reason": "OK",
        "qmicli_bin": resolved_bin,
        "device": target_device,
        "commands": executed_commands,
        "qmi_fields": qmi_fields,
        "detail": f"Collected {len(qmi_fields)} LTE QMI field(s) from {target_device}",
    }


def parse_diag_collector_output(stdout: str) -> Dict[str, int]:
    """Parse real QCSuper or ``/dev/diag`` probe output for ``0xB0C0`` and ``0xB112`` counts.

    Never fabricates counts; codes absent or zero are omitted.
    """
    counts: Dict[str, int] = {}
    text = (stdout or "").strip()
    if not text:
        return counts

    if text.startswith("{"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, Mapping):
            source = data.get("diag_frames") if isinstance(data.get("diag_frames"), Mapping) else data
            code_map = {code.upper(): code for code in REQUIRED_DIAG_LOG_CODES}
            for raw_key, raw_val in source.items():
                norm_key = str(raw_key).strip().upper()
                if norm_key in code_map and _diag_value_satisfied(raw_val):
                    canonical = code_map[norm_key]
                    if isinstance(raw_val, bool):
                        counts[canonical] = counts.get(canonical, 0) + 1
                    else:
                        counts[canonical] = counts.get(canonical, 0) + int(raw_val)
            return counts

    for code in REQUIRED_DIAG_LOG_CODES:
        explicit_matches = re.findall(
            rf"\b{re.escape(code)}\b(?:\s*[:=]\s*|\s+count\s*[:=]\s*)([0-9]+)",
            text,
            re.IGNORECASE,
        )
        if explicit_matches:
            total = sum(int(m) for m in explicit_matches)
            if total > 0:
                counts[code] = total
            continue

        occurrences = len(re.findall(rf"\b{re.escape(code)}\b", text, re.IGNORECASE))
        if occurrences > 0:
            counts[code] = occurrences

    return counts


def collect_live_diag_observation(
    *,
    diag_collector_bin: str = DEFAULT_DIAG_COLLECTOR_BIN,
    diag_path: str = DEFAULT_DIAG_DEVICE,
    timeout_s: float = 10.0,
    endpoint_scan: Optional[Mapping[str, Any]] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Invoke an optional QCSuper or ``/dev/diag`` probe to count ``0xB0C0`` and ``0xB112`` frames.

    Returns ``STATUS_STANDBY`` when ``/dev/diag`` or the collector binary is absent (ZERO-MOCK)
    and ``STATUS_FAIL`` on subprocess error or timeout.
    """
    scan = dict(endpoint_scan) if endpoint_scan is not None else scan_local_lte_endpoints(diag_path=diag_path)
    if not scan.get("diag_present", False):
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_DIAG_DEVICE_MISSING,
            "diag_collector_bin": None,
            "diag_path": diag_path,
            "command": None,
            "diag_frames": {},
            "detail": f"DIAG device not present: {diag_path}",
        }

    resolved_bin = _resolve_binary(diag_collector_bin)
    if not resolved_bin:
        return {
            "status": STATUS_STANDBY,
            "reason": STANDBY_DIAG_COLLECTOR_MISSING,
            "diag_collector_bin": None,
            "diag_path": diag_path,
            "command": None,
            "diag_frames": {},
            "detail": f"DIAG collector binary not found: {diag_collector_bin}",
        }

    argv = [resolved_bin, "--diag-device", diag_path]
    exec_fn = subprocess.run if runner is None else runner
    try:
        proc = exec_fn(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_DIAG_COLLECTOR_ERROR,
            "diag_collector_bin": resolved_bin,
            "diag_path": diag_path,
            "command": argv,
            "diag_frames": {},
            "detail": f"DIAG collector execution failed: {exc}",
        }

    if proc.returncode != 0:
        stdout_text = (proc.stdout or "").strip()
        stderr_text = (proc.stderr or "").strip()
        detail = f"DIAG collector exited with code {proc.returncode}"
        if stderr_text:
            detail = f"{detail}: {stderr_text}"
        return {
            "status": STATUS_FAIL,
            "reason": FAIL_DIAG_COLLECTOR_ERROR,
            "diag_collector_bin": resolved_bin,
            "diag_path": diag_path,
            "command": argv,
            "returncode": proc.returncode,
            "stdout": stdout_text,
            "stderr": stderr_text,
            "diag_frames": {},
            "detail": detail,
        }

    diag_frames = parse_diag_collector_output(proc.stdout or "")
    return {
        "status": STATUS_OK,
        "reason": "OK",
        "diag_collector_bin": resolved_bin,
        "diag_path": diag_path,
        "command": argv,
        "diag_frames": diag_frames,
        "detail": f"Collected DIAG frame counts for {len(diag_frames)} required log code(s)",
    }


def collect_live_lte_observation(
    *,
    qmi_device: Optional[str] = None,
    qmicli_bin: str = DEFAULT_QMICLI_BIN,
    diag_collector_bin: str = DEFAULT_DIAG_COLLECTOR_BIN,
    diag_path: str = DEFAULT_DIAG_DEVICE,
    timeout_s: float = 10.0,
    endpoint_scan: Optional[Mapping[str, Any]] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Collect a live LTE observation from ``qmicli`` and optional ``/dev/diag`` probe."""
    scan = (
        dict(endpoint_scan)
        if endpoint_scan is not None
        else scan_local_lte_endpoints(diag_path=diag_path)
    )
    qmi_res = collect_live_qmi_observation(
        device=qmi_device,
        qmicli_bin=qmicli_bin,
        timeout_s=timeout_s,
        endpoint_scan=scan,
        runner=runner,
    )
    if qmi_res["status"] != STATUS_OK:
        return {
            "status": qmi_res["status"],
            "reason": qmi_res["reason"],
            "observation": None,
            "endpoints": scan,
            "qmi_collection": qmi_res,
            "diag_collection": None,
            "detail": qmi_res["detail"],
        }

    diag_res = collect_live_diag_observation(
        diag_collector_bin=diag_collector_bin,
        diag_path=diag_path,
        timeout_s=timeout_s,
        endpoint_scan=scan,
        runner=runner,
    )
    if diag_res["status"] == STATUS_FAIL:
        return {
            "status": STATUS_FAIL,
            "reason": diag_res["reason"],
            "observation": None,
            "endpoints": scan,
            "qmi_collection": qmi_res,
            "diag_collection": diag_res,
            "detail": diag_res["detail"],
        }

    observation: Dict[str, Any] = {
        "qmi_fields": dict(qmi_res["qmi_fields"]),
        "diag_frames": dict(diag_res["diag_frames"]),
    }
    return {
        "status": STATUS_OK,
        "reason": "OK",
        "observation": observation,
        "endpoints": scan,
        "qmi_collection": qmi_res,
        "diag_collection": diag_res,
        "detail": "Collected live LTE telemetry observation",
    }


def _is_valid_qmi_int(val: Any, low: int, high: int) -> bool:
    if isinstance(val, bool) or not isinstance(val, int):
        return False
    return low <= val <= high


def _is_valid_qmi_signal(val: Any, low: float, high: float) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(val) and low <= val <= high


def _is_valid_qmi_band(val: Any) -> bool:
    low, high = QMI_BAND_NUMBER_BOUNDS
    if isinstance(val, bool):
        return False
    if isinstance(val, int):
        return low <= val <= high
    if isinstance(val, str):
        match = _LTE_BAND_STRING_RE.fullmatch(val.strip())
        if match is None:
            return False
        band_num = int(match.group(1))
        return low <= band_num <= high
    return False


def _is_valid_qmi_field(mapping: Mapping[str, Any], key: str) -> bool:
    if key not in mapping:
        return False
    val = mapping[key]
    if val is None or isinstance(val, bool):
        return False
    if isinstance(val, (Mapping, list, tuple, set)):
        return False
    if key in QMI_INT_FIELD_BOUNDS:
        low, high = QMI_INT_FIELD_BOUNDS[key]
        return _is_valid_qmi_int(val, low, high)
    if key in QMI_SIGNAL_FIELD_BOUNDS:
        low, high = QMI_SIGNAL_FIELD_BOUNDS[key]
        return _is_valid_qmi_signal(val, low, high)
    if key == "band":
        return _is_valid_qmi_band(val)
    return False


def _diag_value_satisfied(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, int):
        return val > 0
    if isinstance(val, float):
        return math.isfinite(val) and val > 0
    return False


def evaluate_lte_parity(
    observation: Optional[Mapping[str, Any]] = None,
    *,
    allow_qmi_only_waiver: bool = False,
    endpoint_scan: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate mainline QMI telemetry parity against Ghost Deck ``/dev/diag`` requirements.

    ``observation`` is an operator-captured JSON dictionary from a live mainline
    boot containing keys such as:
    - ``qmi_fields``: mapping of observed fields (``pci``, ``earfcn``, ``tac``/``cell_id``,
      ``band``, ``rsrp``, ``rsrq``, ``rssi``)
    - ``diag_frames``: mapping or list indicating verified ``0xB0C0`` and ``0xB112``
      capture availability (e.g. ``{"0xB0C0": 12, "0xB112": 45}`` or ``{"0xB0C0": True}``)
    """
    scan = dict(endpoint_scan) if endpoint_scan is not None else scan_local_lte_endpoints()

    if observation is None:
        return {
            "status": STATUS_STANDBY,
            "verdict": VERDICT_STANDBY,
            "reason": STANDBY_NO_LIVE_QMI_OBSERVATION,
            "graduation_allowed": False,
            "diag_backport_required": None,
            "endpoints": scan,
            "required_qmi_fields": {
                "cell_identity": list(REQUIRED_QMI_CELL_IDENTITY_FIELDS),
                "area_identity_any_of": list(REQUIRED_QMI_AREA_IDENTITY_ANY_OF),
                "band": list(REQUIRED_QMI_BAND_FIELDS),
                "signal_strength": list(REQUIRED_QMI_SIGNAL_FIELDS),
            },
            "required_diag_frames": dict(REQUIRED_DIAG_LOG_CODES),
            "missing_qmi_fields": [],
            "missing_diag_frames": list(REQUIRED_DIAG_LOG_CODES.keys()),
            "detail": (
                "No live mainline QMI observation provided and no synthetic telemetry "
                "generated (ZERO-MOCK). Capture QMI fields on Linux 7.3.0 and pass "
                "--qmi-observation <path> to run the parity gate."
            ),
        }

    qmi_fields = observation.get("qmi_fields")
    if not isinstance(qmi_fields, Mapping):
        qmi_fields = {}

    missing_qmi: List[str] = []
    present_qmi: List[str] = []

    for field in (
        *REQUIRED_QMI_CELL_IDENTITY_FIELDS,
        *REQUIRED_QMI_BAND_FIELDS,
        *REQUIRED_QMI_SIGNAL_FIELDS,
    ):
        if _is_valid_qmi_field(qmi_fields, field):
            present_qmi.append(field)
        else:
            missing_qmi.append(field)

    area_present = [f for f in REQUIRED_QMI_AREA_IDENTITY_ANY_OF if _is_valid_qmi_field(qmi_fields, f)]
    if area_present:
        present_qmi.extend(area_present)
    else:
        missing_qmi.append("tac|cell_id|enodeb")

    # Evaluate /dev/diag 0xB0C0 (RRC OTA) and 0xB112 (PHY RSSI) parity
    raw_diag = observation.get("diag_frames")
    diag_present_codes: List[str] = []
    missing_diag_codes: List[str] = []

    satisfied_diag_keys: set[str] = set()
    if isinstance(raw_diag, Mapping):
        for k, val in raw_diag.items():
            if _diag_value_satisfied(val):
                satisfied_diag_keys.add(str(k).strip().upper())
    elif isinstance(raw_diag, (list, tuple, set)):
        satisfied_diag_keys = {str(x).strip().upper() for x in raw_diag}

    for code in REQUIRED_DIAG_LOG_CODES:
        if code.upper() in satisfied_diag_keys:
            diag_present_codes.append(code)
        else:
            missing_diag_codes.append(code)

    if missing_qmi:
        return {
            "status": STATUS_FAIL,
            "verdict": VERDICT_FAIL_QMI_FIELDS_INCOMPLETE,
            "reason": VERDICT_FAIL_QMI_FIELDS_INCOMPLETE,
            "graduation_allowed": False,
            "diag_backport_required": len(missing_diag_codes) > 0,
            "endpoints": scan,
            "present_qmi_fields": sorted(set(present_qmi)),
            "missing_qmi_fields": missing_qmi,
            "present_diag_frames": diag_present_codes,
            "missing_diag_frames": missing_diag_codes,
            "diag_gap_details": {
                code: REQUIRED_DIAG_LOG_CODES[code] for code in missing_diag_codes
            },
            "detail": (
                f"Mainline QMI observation missing required LTE fields: {', '.join(missing_qmi)}"
            ),
        }

    if missing_diag_codes:
        if allow_qmi_only_waiver:
            return {
                "status": STATUS_OK,
                "verdict": VERDICT_PASS_QMI_ONLY_WAIVED,
                "reason": VERDICT_PASS_QMI_ONLY_WAIVED,
                "graduation_allowed": True,
                "diag_backport_required": False,
                "diag_gap_acknowledged": True,
                "endpoints": scan,
                "present_qmi_fields": sorted(set(present_qmi)),
                "missing_qmi_fields": [],
                "present_diag_frames": diag_present_codes,
                "missing_diag_frames": missing_diag_codes,
                "diag_gap_details": {
                    code: REQUIRED_DIAG_LOG_CODES[code] for code in missing_diag_codes
                },
                "detail": (
                    "QMI serving-cell fields satisfied and operator explicitly waived "
                    f"the /dev/diag gap ({', '.join(missing_diag_codes)})."
                ),
            }
        return {
            "status": STATUS_FAIL,
            "verdict": VERDICT_FAIL_DIAG_GAP_BLOCKING,
            "reason": VERDICT_FAIL_DIAG_GAP_BLOCKING,
            "graduation_allowed": False,
            "diag_backport_required": True,
            "endpoints": scan,
            "present_qmi_fields": sorted(set(present_qmi)),
            "missing_qmi_fields": [],
            "present_diag_frames": diag_present_codes,
            "missing_diag_frames": missing_diag_codes,
            "diag_gap_details": {
                code: REQUIRED_DIAG_LOG_CODES[code] for code in missing_diag_codes
            },
            "detail": (
                "Blocking /dev/diag parity gap: mainline QMI lacks "
                f"{', '.join(missing_diag_codes)} ({'; '.join(REQUIRED_DIAG_LOG_CODES[c] for c in missing_diag_codes)}). "
                "Requires drivers/char/diag backport or explicit operator sign-off for QMI-only mode."
            ),
        }

    return {
        "status": STATUS_OK,
        "verdict": VERDICT_PASS_QMI_AND_DIAG_PARITY,
        "reason": VERDICT_PASS_QMI_AND_DIAG_PARITY,
        "graduation_allowed": True,
        "diag_backport_required": False,
        "endpoints": scan,
        "present_qmi_fields": sorted(set(present_qmi)),
        "missing_qmi_fields": [],
        "present_diag_frames": diag_present_codes,
        "missing_diag_frames": [],
        "diag_gap_details": {},
        "detail": (
            "All required LTE cell identity, band, signal strength, and "
            "0xB0C0/0xB112 broadcast/PHY telemetry requirements are satisfied."
        ),
    }


def load_qmi_observation_file(path: Union[str, Path]) -> Dict[str, Any]:
    """Load an operator-captured QMI/DIAG observation JSON file offline."""
    target = Path(path)
    read_res = read_regular_file_text_with_status(target)
    if read_res.status == FILE_READ_MISSING:
        raise FileNotFoundError(f"Observation file not found: {target}")
    if read_res.status == FILE_READ_UNSAFE_PATH:
        raise ValueError(f"Unsafe observation file path: {read_res.reason}")
    if read_res.status != FILE_READ_OK or read_res.text is None:
        raise ValueError(f"Unable to read observation file {target}: {read_res.reason}")
    data = json.loads(read_res.text)
    if not isinstance(data, dict):
        raise ValueError("Observation JSON root must be an object")
    return data
