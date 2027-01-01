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
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from . import (
    FILE_READ_MISSING,
    FILE_READ_OK,
    FILE_READ_UNSAFE_PATH,
    STANDBY_NO_LIVE_QMI_OBSERVATION,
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
from . import diag_hdlc, qrtr_qmi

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
DEFAULT_RPMSG_IPCRTR_GLOBS: Tuple[str, ...] = (
    "/sys/bus/rpmsg/devices/*IPCRTR*",
)
DEFAULT_REMOTEPROC_GLOBS: Tuple[str, ...] = (
    "/sys/class/remoteproc/remoteproc*",
)
DEFAULT_DIAG_DEVICE = "/dev/diag"


def scan_local_lte_endpoints(
    *,
    qmi_globs: Sequence[str] = DEFAULT_MAINLINE_QMI_GLOBS,
    rpmsg_globs: Sequence[str] = DEFAULT_RPMSG_IPCRTR_GLOBS,
    remoteproc_globs: Sequence[str] = DEFAULT_REMOTEPROC_GLOBS,
    diag_path: str = DEFAULT_DIAG_DEVICE,
    qrtr_probe: Optional[Callable[[], Tuple[bool, Optional[str]]]] = None,
) -> Dict[str, Any]:
    """Passively inspect local filesystem for mainline QMI/QRTR, remoteproc, and ``/dev/diag`` nodes."""
    qmi_nodes: List[str] = []
    for pattern in qmi_globs:
        qmi_nodes.extend(sorted(glob.glob(pattern)))
    rpmsg_nodes: List[str] = []
    for pattern in rpmsg_globs:
        rpmsg_nodes.extend(sorted(glob.glob(pattern)))
    remoteproc_nodes: List[str] = []
    for pattern in remoteproc_globs:
        remoteproc_nodes.extend(sorted(glob.glob(pattern)))

    qmi_unique = sorted(set(qmi_nodes))
    rpmsg_unique = sorted(set(rpmsg_nodes))
    remoteproc_unique = sorted(set(remoteproc_nodes))

    probe_fn = qrtr_qmi.probe_qrtr_support if qrtr_probe is None else qrtr_probe
    qrtr_available, qrtr_error = probe_fn()
    diag_present = Path(diag_path).exists()

    return {
        "qmi_endpoints": qmi_unique,
        "rpmsg_ipcrtr_endpoints": rpmsg_unique,
        "remoteproc_nodes": remoteproc_unique,
        "qrtr_available": bool(qrtr_available),
        "qrtr_error": qrtr_error,
        "diag_present": diag_present,
        "diag_path": diag_path,
    }


def collect_live_lte_observation(
    *,
    diag_path: str = DEFAULT_DIAG_DEVICE,
    qrtr_timeout_s: float = qrtr_qmi.DEFAULT_QRTR_TIMEOUT_S,
    diag_timeout_s: float = diag_hdlc.DEFAULT_DIAG_TIMEOUT_S,
    diag_max_bytes: int = diag_hdlc.DEFAULT_DIAG_MAX_BYTES,
    socket_factory: Optional[Callable[[int, int], Any]] = None,
    diag_stream: Optional[Any] = None,
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """Collect live LTE serving-cell fields over ``AF_QIPCRTR`` and ``/dev/diag`` HDLC.

    Returns ``(observation, metadata)``. When ``AF_QIPCRTR`` is unsupported or no
    QMI NAS server responds, ``observation`` is ``None`` (ZERO-MOCK).
    """
    qmi_res = qrtr_qmi.collect_qmi_nas_serving_cell(
        timeout_s=qrtr_timeout_s,
        socket_factory=socket_factory,
    )
    if qmi_res["status"] != STATUS_OK:
        return None, {
            "qmi": qmi_res,
            "diag": None,
        }

    diag_res = diag_hdlc.collect_diag_log_counts(
        diag_path=diag_path,
        timeout_s=diag_timeout_s,
        max_bytes=diag_max_bytes,
        stream=diag_stream,
    )
    diag_frames = diag_res.get("diag_frames", {}) if diag_res.get("status") == STATUS_OK else {}
    observation: Dict[str, Any] = {
        "qmi_fields": dict(qmi_res.get("qmi_fields", {})),
        "diag_frames": dict(diag_frames),
    }
    return observation, {
        "qmi": qmi_res,
        "diag": diag_res,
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
    live_collector: Optional[Callable[[], Tuple[Optional[Dict[str, Any]], Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """Evaluate mainline QMI telemetry parity against Ghost Deck ``/dev/diag`` requirements.

    ``observation`` is an operator-captured JSON dictionary from a live mainline
    boot containing keys such as:
    - ``qmi_fields``: mapping of observed fields (``pci``, ``earfcn``, ``tac``/``cell_id``,
      ``band``, ``rsrp``, ``rsrq``, ``rssi``)
    - ``diag_frames``: mapping or list indicating verified ``0xB0C0`` and ``0xB112``
      capture availability (e.g. ``{"0xB0C0": 12, "0xB112": 45}`` or ``{"0xB0C0": True}``)

    When ``observation`` is ``None`` and ``AF_QIPCRTR`` is available (or
    ``live_collector`` is supplied), attempts native QRTR QMI-NAS + ``/dev/diag``
    collection before grading; degrades to ``STATUS_STANDBY`` with zero
    fabricated telemetry if QRTR is unsupported or no NAS server responds.
    """
    scan = dict(endpoint_scan) if endpoint_scan is not None else scan_local_lte_endpoints()
    live_collection_meta: Optional[Dict[str, Any]] = None

    if observation is None:
        if live_collector is not None:
            observation, live_collection_meta = live_collector()
        elif scan.get("qrtr_available"):
            observation, live_collection_meta = collect_live_lte_observation(
                diag_path=str(scan.get("diag_path", DEFAULT_DIAG_DEVICE)),
            )

    if observation is None:
        res_standby: Dict[str, Any] = {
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
        if live_collection_meta is not None:
            res_standby["live_collection"] = live_collection_meta
        return res_standby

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

    def _attach_live_meta(result: Dict[str, Any]) -> Dict[str, Any]:
        if live_collection_meta is not None:
            result["live_collection"] = live_collection_meta
        return result

    if missing_qmi:
        return _attach_live_meta({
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
        })

    if missing_diag_codes:
        if allow_qmi_only_waiver:
            return _attach_live_meta({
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
            })
        return _attach_live_meta({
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
        })

    return _attach_live_meta({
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
    })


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
