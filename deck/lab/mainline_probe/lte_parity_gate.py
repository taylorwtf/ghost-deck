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
import socket
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from . import (
    STANDBY_NO_LIVE_QMI_OBSERVATION,
    STATUS_FAIL,
    STATUS_OK,
    STATUS_STANDBY,
    VERDICT_FAIL_DIAG_GAP_BLOCKING,
    VERDICT_FAIL_QMI_FIELDS_INCOMPLETE,
    VERDICT_PASS_QMI_AND_DIAG_PARITY,
    VERDICT_PASS_QMI_ONLY_WAIVED,
    VERDICT_STANDBY,
)

# Minimum cell identity, band, and signal strength fields required by Ghost Deck.
REQUIRED_QMI_CELL_IDENTITY_FIELDS: Tuple[str, ...] = ("pci", "earfcn")
REQUIRED_QMI_AREA_IDENTITY_ANY_OF: Tuple[str, ...] = ("tac", "cell_id", "enodeb")
REQUIRED_QMI_BAND_FIELDS: Tuple[str, ...] = ("band",)
REQUIRED_QMI_SIGNAL_FIELDS: Tuple[str, ...] = ("rsrp", "rsrq", "rssi")

# /dev/diag frame types currently required by Ghost Deck LTE pipelines
# (deck/lab/README.md:L56-L57 and deck/STAGE2_REPORT.md:L39-L51).
REQUIRED_DIAG_LOG_CODES: Dict[str, str] = {
    "0xB0C0": "LTE RRC OTA / MIB / SIB1 broadcast decode (SIM-less cell discovery)",
    "0xB112": "LTE PHY RSSI frames (valid dBm range -140..-20)",
}

DEFAULT_RPMSG_IPCRTR_GLOB = "/sys/bus/rpmsg/devices/*IPCRTR*"
DEFAULT_MAINLINE_QMI_GLOBS: Tuple[str, ...] = (
    "/dev/cdc-wdm*",
    "/dev/wwan*qmi*",
    "/sys/bus/rpmsg/devices/*qmi*",
    DEFAULT_RPMSG_IPCRTR_GLOB,
)
DEFAULT_DIAG_DEVICE = "/dev/diag"
AF_QIPCRTR_FAMILY: int = getattr(socket, "AF_QIPCRTR", 42)


def check_af_qipcrtr_available(
    socket_factory: Optional[Callable[..., Any]] = None,
) -> bool:
    """Return True if the running kernel supports ``AF_QIPCRTR`` datagram sockets."""
    factory = socket.socket if socket_factory is None else socket_factory
    sock = None
    try:
        sock = factory(AF_QIPCRTR_FAMILY, socket.SOCK_DGRAM)
        return True
    except OSError:
        return False
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def scan_local_lte_endpoints(
    *,
    qmi_globs: Sequence[str] = DEFAULT_MAINLINE_QMI_GLOBS,
    diag_path: str = DEFAULT_DIAG_DEVICE,
    socket_factory: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Passively inspect local filesystem and kernel sockets for mainline QMI/QRTR and ``/dev/diag``."""
    qmi_nodes_set = set()
    for pattern in qmi_globs:
        for match in glob.glob(pattern):
            qmi_nodes_set.add(match)
    qmi_nodes: List[str] = sorted(qmi_nodes_set)
    rpmsg_ipcrtr_nodes: List[str] = [
        p for p in qmi_nodes if "ipcrtr" in Path(p).name.lower()
    ]
    af_qipcrtr_available = check_af_qipcrtr_available(socket_factory=socket_factory)
    diag_present = Path(diag_path).exists()
    return {
        "qmi_endpoints": qmi_nodes,
        "rpmsg_ipcrtr_endpoints": rpmsg_ipcrtr_nodes,
        "af_qipcrtr_available": af_qipcrtr_available,
        "diag_present": diag_present,
        "diag_path": diag_path,
    }


def _has_real_value(mapping: Mapping[str, Any], key: str) -> bool:
    if key not in mapping:
        return False
    val = mapping[key]
    if val is None:
        return False
    if isinstance(val, str) and not val.strip():
        return False
    if isinstance(val, bool):
        return val
    return True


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
        if _has_real_value(qmi_fields, field):
            present_qmi.append(field)
        else:
            missing_qmi.append(field)

    area_present = [f for f in REQUIRED_QMI_AREA_IDENTITY_ANY_OF if _has_real_value(qmi_fields, f)]
    if area_present:
        present_qmi.extend(area_present)
    else:
        missing_qmi.append("tac|cell_id|enodeb")

    # Evaluate /dev/diag 0xB0C0 (RRC OTA) and 0xB112 (PHY RSSI) parity
    raw_diag = observation.get("diag_frames")
    diag_present_codes: List[str] = []
    missing_diag_codes: List[str] = []

    for code in REQUIRED_DIAG_LOG_CODES:
        satisfied = False
        if isinstance(raw_diag, Mapping):
            val = raw_diag.get(code)
            if val is None:
                val = raw_diag.get(code.lower())
            if isinstance(val, bool):
                satisfied = val
            elif isinstance(val, (int, float)):
                satisfied = val > 0
        elif isinstance(raw_diag, (list, tuple, set)):
            normalized = {str(x).upper() for x in raw_diag}
            satisfied = code.upper() in normalized

        if satisfied:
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
    if target.is_symlink():
        raise ValueError(f"Refusing symlinked observation file: {target}")
    if not target.is_file():
        raise FileNotFoundError(f"Observation file not found: {target}")
    data = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Observation JSON root must be an object")
    return data
